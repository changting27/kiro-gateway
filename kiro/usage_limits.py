# -*- coding: utf-8 -*-

# Kiro Gateway
# https://github.com/jwadow/kiro-gateway
# Copyright (C) 2025 Jwadow
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
Read-only client for Kiro's getUsageLimits endpoint.

Fetches an account's credit usage and parses it into a UsageSnapshot,
so the account pool can tell an account that used up its monthly quota
(park it until the reset) from one that is only temporarily blocked.

Nothing here mutates credentials or account state: the query makes one
attempt, never retries, and never forces a token refresh. Errors never
carry the token, the profile ARN, the user identity, or the response body.
"""

import asyncio
import hashlib
import math
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx
from loguru import logger

from kiro.auth import KiroAuthManager
from kiro.http_client import KiroHttpClient
from kiro.utils import get_kiro_headers


USAGE_LIMITS_PATH = "/getUsageLimits"
CREDIT_RESOURCE_TYPE = "CREDIT"
OVERAGE_ENABLED_STATUS = "ENABLED"
OVERAGE_DISABLED_STATUS = "DISABLED"
# The only overageStatus values that count as a stated status (Ruling R37)
_KNOWN_OVERAGE_STATUSES = (OVERAGE_ENABLED_STATUS, OVERAGE_DISABLED_STATUS)
USER_ID_HASH_LENGTH = 12
# Upper bound for the token fetch plus the request, so a hanging
# getUsageLimits call cannot hold a request that is failing over
USAGE_LIMITS_TIMEOUT_SECONDS: float = 10.0


class UsageLimitsError(Exception):
    """
    Raised when usage limits cannot be fetched or parsed.

    The message only carries an HTTP status code, an exception class
    name, or a description of the shape problem. It never contains the
    token, the profile ARN, the user identity, or the response body.
    """


def _as_number(value: Any) -> Optional[float]:
    """
    Convert a JSON number to float, rejecting booleans and non-finite values.

    Args:
        value: Raw JSON value.

    Returns:
        The value as float, or None when it is not a usable number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        # JSON integers can exceed the float range
        return None
    if not math.isfinite(result):
        return None
    return result


def _as_reset_time(value: Any) -> Optional[float]:
    """
    Convert a reset timestamp, accepting only positive finite numbers.

    Args:
        value: Raw JSON value.

    Returns:
        Epoch seconds as float, or None when the value is unusable.
    """
    number = _as_number(value)
    if number is None or number <= 0:
        return None
    return number


def _pick_number(entry: Dict[str, Any], name: str) -> Optional[float]:
    """
    Read ``<name>WithPrecision`` and fall back to ``<name>``.

    Args:
        entry: A usageBreakdownList entry.
        name: Base field name, e.g. ``currentUsage``.

    Returns:
        The first usable number, or None when neither field is usable.
    """
    precise = _as_number(entry.get(f"{name}WithPrecision"))
    if precise is not None:
        return precise
    return _as_number(entry.get(name))


def _hash_user_id(user_info: Any) -> Optional[str]:
    """
    Hash ``userInfo.userId`` so the raw identity is never stored.

    Args:
        user_info: The ``userInfo`` value from the response.

    Returns:
        First 12 hex chars of the sha256 of userId, or None when absent.
    """
    if not isinstance(user_info, dict):
        return None
    user_id = user_info.get("userId")
    if not isinstance(user_id, str) or not user_id:
        return None
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:USER_ID_HASH_LENGTH]


@dataclass(frozen=True)
class UsageSnapshot:
    """
    Point-in-time view of an account's credit usage.

    Attributes:
        current_usage: Credits used in the current period.
        usage_limit: Credits included in the subscription.
        overage_cap: Extra credits allowed when overage is enabled.
        overage_enabled: Whether overage billing is enabled.
        next_reset_at: Epoch seconds of the next quota reset, if known.
        user_id_hash: Short sha256 of the upstream userId, if known.
        fetched_at: Epoch seconds when the snapshot was taken.
        overage_status_known: Whether the response stated the Kiro-side overage
            status (``overageConfiguration.overageStatus`` was exactly "ENABLED"
            or "DISABLED"; any other value, including other casing, is unknown).
            Only the team platform's overage rule reads it: with overage
            disallowed, an unknown status keeps the account out.
    """

    current_usage: float
    usage_limit: float
    overage_cap: float
    overage_enabled: bool
    next_reset_at: Optional[float]
    user_id_hash: Optional[str]
    fetched_at: float
    overage_status_known: bool = True

    @property
    def total_cap(self) -> float:
        """
        Total credits available before the account is blocked.

        Returns:
            ``usage_limit + overage_cap`` when overage is enabled, else ``usage_limit``.
        """
        if self.overage_enabled:
            return self.usage_limit + self.overage_cap
        return self.usage_limit

    @property
    def is_exhausted(self) -> bool:
        """
        Whether the account has used up all available credits.

        Returns:
            True when ``current_usage >= total_cap``.
        """
        return self.current_usage >= self.total_cap

    def to_dict(self) -> Dict[str, Any]:
        """
        Serialize for state.json. Contains only the userId hash.

        Returns:
            A JSON-compatible dict accepted by ``from_dict``.
        """
        return {
            "current": self.current_usage,
            "limit": self.usage_limit,
            "overage_cap": self.overage_cap,
            "overage_enabled": self.overage_enabled,
            "next_reset_at": self.next_reset_at,
            "user_id_hash": self.user_id_hash,
            "fetched_at": self.fetched_at,
            "overage_status_known": self.overage_status_known,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional["UsageSnapshot"]:
        """
        Deserialize a dict produced by ``to_dict``.

        Args:
            data: Dict loaded from state.json.

        Returns:
            The snapshot, or None when any required field is missing or wrongly
            typed. ``overage_status_known`` is optional: a missing or non-bool
            value (snapshots saved before the field existed) loads as False, so
            the overage status counts as unknown until the next query.
        """
        if not isinstance(data, dict):
            return None

        required_keys = (
            "current", "limit", "overage_cap", "overage_enabled",
            "next_reset_at", "user_id_hash", "fetched_at",
        )
        if any(key not in data for key in required_keys):
            return None

        current = _as_number(data["current"])
        limit = _as_number(data["limit"])
        overage_cap = _as_number(data["overage_cap"])
        fetched_at = _as_number(data["fetched_at"])
        if current is None or limit is None or overage_cap is None or fetched_at is None:
            return None

        overage_enabled = data["overage_enabled"]
        if not isinstance(overage_enabled, bool):
            return None

        raw_reset = data["next_reset_at"]
        next_reset_at = _as_reset_time(raw_reset)
        if raw_reset is not None and next_reset_at is None:
            return None

        user_id_hash = data["user_id_hash"]
        if user_id_hash is not None and not isinstance(user_id_hash, str):
            return None

        return cls(
            current_usage=current,
            usage_limit=limit,
            overage_cap=overage_cap,
            overage_enabled=overage_enabled,
            next_reset_at=next_reset_at,
            user_id_hash=user_id_hash,
            fetched_at=fetched_at,
            overage_status_known=data.get("overage_status_known") is True,
        )


def parse_usage_limits(data: Dict[str, Any], now: float) -> UsageSnapshot:
    """
    Parse a getUsageLimits response body into a UsageSnapshot.

    Uses the ``usageBreakdownList`` entry with ``resourceType == "CREDIT"``,
    or the first entry when none matches.

    Args:
        data: Decoded JSON body.
        now: Epoch seconds to record as ``fetched_at``.

    Returns:
        The parsed snapshot.

    Raises:
        UsageLimitsError: If the body has no usable breakdown entry or
            lacks current usage or usage limit.
    """
    if not isinstance(data, dict):
        raise UsageLimitsError("Usage limits body is not a JSON object")

    breakdown = data.get("usageBreakdownList")
    if not isinstance(breakdown, list) or not breakdown:
        raise UsageLimitsError("Usage limits body has no usageBreakdownList entries")

    entry = next(
        (
            item for item in breakdown
            if isinstance(item, dict) and item.get("resourceType") == CREDIT_RESOURCE_TYPE
        ),
        breakdown[0],
    )
    if not isinstance(entry, dict):
        raise UsageLimitsError("Usage breakdown entry is not a JSON object")

    current_usage = _pick_number(entry, "currentUsage")
    if current_usage is None:
        raise UsageLimitsError("Usage breakdown entry has no current usage")

    usage_limit = _pick_number(entry, "usageLimit")
    if usage_limit is None:
        raise UsageLimitsError("Usage breakdown entry has no usage limit")

    overage_cap = _pick_number(entry, "overageCap")
    if overage_cap is None:
        overage_cap = 0.0

    overage_config = data.get("overageConfiguration")
    overage_status = overage_config.get("overageStatus") if isinstance(overage_config, dict) else None
    overage_enabled = overage_status == OVERAGE_ENABLED_STATUS

    next_reset_at = _as_reset_time(data.get("nextDateReset"))
    if next_reset_at is None:
        next_reset_at = _as_reset_time(entry.get("nextDateReset"))

    return UsageSnapshot(
        current_usage=current_usage,
        usage_limit=usage_limit,
        overage_cap=overage_cap,
        overage_enabled=overage_enabled,
        next_reset_at=next_reset_at,
        user_id_hash=_hash_user_id(data.get("userInfo")),
        fetched_at=now,
        overage_status_known=overage_status in _KNOWN_OVERAGE_STATUSES,
    )


async def fetch_usage_limits(auth_manager: KiroAuthManager) -> UsageSnapshot:
    """
    Fetch and parse the account's usage limits from Kiro.

    Issues one ``GET {models_host}/getUsageLimits`` with the gateway's normal
    Kiro headers, on the non-streaming client a KiroHttpClient configures
    (same proxy and TLS settings). It deliberately bypasses
    ``request_with_retry``: there are no retries, and a 403 never triggers
    ``force_refresh()``, which would write credentials. The token fetch and
    the request together are bounded by ``USAGE_LIMITS_TIMEOUT_SECONDS``.

    Args:
        auth_manager: Authentication manager of the account to query.

    Returns:
        The parsed usage snapshot.

    Raises:
        UsageLimitsError: On a non-200 response, a network error, a token
            error, a timeout, or an unparseable body.
    """
    http_client = KiroHttpClient(auth_manager, shared_client=None)

    try:
        params = {"origin": "AI_EDITOR", "resourceType": "AGENTIC_REQUEST"}
        if auth_manager.profile_arn:
            params["profileArn"] = auth_manager.profile_arn
        url = f"{auth_manager.models_host}{USAGE_LIMITS_PATH}"

        async def _send_once() -> httpx.Response:
            """
            Get a token without forcing a refresh and send the request once.

            Returns:
                The raw HTTP response.
            """
            token = await auth_manager.get_access_token()
            headers = get_kiro_headers(auth_manager, token)
            client = await http_client._get_client(stream=False)
            return await client.request("GET", url, params=params, headers=headers)

        try:
            response = await asyncio.wait_for(_send_once(), USAGE_LIMITS_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as e:
            logger.warning(f"Usage limits request timed out: {type(e).__name__}")
            raise UsageLimitsError("Usage limits request timed out") from None
        except httpx.HTTPError as e:
            logger.warning(f"Usage limits request failed: {type(e).__name__}")
            raise UsageLimitsError(f"Usage limits request failed: {type(e).__name__}") from None
        except ValueError as e:
            # Token acquisition/refresh raises ValueError; its message can embed
            # upstream response data, so only the class name is reported.
            logger.warning(f"Usage limits request failed: {type(e).__name__}")
            raise UsageLimitsError(f"Usage limits request failed: {type(e).__name__}") from None

        if response.status_code != 200:
            logger.warning(f"Usage limits request returned HTTP {response.status_code}")
            raise UsageLimitsError(f"Usage limits request returned HTTP {response.status_code}")

        try:
            data = response.json()
        except ValueError as e:
            logger.warning(f"Usage limits response is not valid JSON: {type(e).__name__}")
            raise UsageLimitsError("Usage limits response is not valid JSON") from None

        try:
            snapshot = parse_usage_limits(data, now=_now())
        except UsageLimitsError as e:
            logger.warning(f"Usage limits response has unexpected shape: {e}")
            raise

        logger.debug(
            f"Fetched usage limits: {snapshot.current_usage}/{snapshot.total_cap} "
            f"(exhausted={snapshot.is_exhausted})"
        )
        return snapshot

    finally:
        await http_client.close()


def _now() -> float:
    """
    Current wall-clock time, separated for test patching.

    Returns:
        Epoch seconds.
    """
    return time.time()
