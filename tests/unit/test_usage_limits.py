# -*- coding: utf-8 -*-

"""
Unit tests for the read-only getUsageLimits client (kiro/usage_limits.py).

Covers parsing of the usage body into UsageSnapshot, snapshot
serialization for state.json, and fetch_usage_limits error mapping.
All HTTP traffic is mocked.
"""

import copy
import hashlib
import math
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from loguru import logger

from kiro.http_client import KiroHttpClient
from kiro.usage_limits import (
    UsageLimitsError,
    UsageSnapshot,
    fetch_usage_limits,
    parse_usage_limits,
)


NOW = 1_790_000_000.0

SAMPLE_USAGE: Dict[str, Any] = {
    "daysUntilReset": 0,
    "limits": [],
    "nextDateReset": 1.8E9,
    "overageConfiguration": {"overageLimit": None, "overageStatus": "ENABLED"},
    "subscriptionInfo": {
        "overageCapability": "OVERAGE_CAPABLE",
        "subscriptionManagementTarget": "MANAGE",
        "subscriptionTitle": "TEST PLAN",
        "type": "TEST_PLAN_TYPE",
        "upgradeCapability": "UPGRADE_INCAPABLE",
    },
    "totalUsage": None,
    "usageBreakdown": None,
    "usageBreakdownList": [
        {
            "addOnMetadata": None,
            "bonuses": [],
            "currency": "USD",
            "currentOverages": 1203,
            "currentOveragesWithPrecision": 1203.5,
            "currentUsage": 2003,
            "currentUsageWithPrecision": 2003.5,
            "dimensionType": None,
            "displayName": "Credit",
            "displayNamePlural": "Credits",
            "freeTrialInfo": None,
            "nextDateReset": 1.8E9,
            "overageCap": 1200,
            "overageCapWithPrecision": 1200.0,
            "overageCharges": 123.456789,
            "overageCredits": [],
            "overageRate": 0.01,
            "resourceType": "CREDIT",
            "unit": "INVOCATIONS",
            "usageLimit": 800,
            "usageLimitWithPrecision": 800.0,
        }
    ],
    "userInfo": {"email": None, "userId": "d-test.user-0001"},
}


def _sample() -> Dict[str, Any]:
    """Return a deep copy of SAMPLE_USAGE that tests may mutate."""
    return copy.deepcopy(SAMPLE_USAGE)


def _entry(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return the first usageBreakdownList entry of a body."""
    return data["usageBreakdownList"][0]


def _make_auth(profile_arn: Any = "arn:aws:codewhisperer:us-east-1:123:profile/SECRET") -> MagicMock:
    """Build a mock auth manager with models_host and profile_arn."""
    auth = MagicMock()
    auth.models_host = "https://q.us-east-1.amazonaws.com"
    auth.profile_arn = profile_arn
    return auth


class TestParseUsageLimitsSuccess:
    """Happy-path parsing of the usage body."""

    def test_parse_sample_is_exhausted(self) -> None:
        """
        What it does: Parses a fully-used account body.
        Purpose: Verify overage-enabled cap math, reset time and user hash.
        """
        snap = parse_usage_limits(_sample(), now=NOW)

        assert snap.total_cap == 2000.0
        assert snap.is_exhausted is True
        assert snap.next_reset_at == 1800000000.0
        assert snap.user_id_hash is not None
        assert len(snap.user_id_hash) == 12
        assert snap.user_id_hash == hashlib.sha256(b"d-test.user-0001").hexdigest()[:12]
        assert snap.fetched_at == NOW
        assert snap.overage_enabled is True

    def test_parse_below_cap_not_exhausted(self) -> None:
        """
        What it does: Usage below limit + overage cap.
        Purpose: Verify an account with remaining overage is not exhausted.
        """
        data = _sample()
        e = _entry(data)
        e["currentUsageWithPrecision"] = 1234.56
        e["usageLimit"] = 500
        e["usageLimitWithPrecision"] = None
        e["overageCap"] = 1500
        e["overageCapWithPrecision"] = None

        snap = parse_usage_limits(data, now=NOW)

        assert snap.total_cap == 2000.0
        assert snap.is_exhausted is False

    def test_parse_overage_disabled_uses_usage_limit(self) -> None:
        """
        What it does: Overage disabled, usage equals limit.
        Purpose: Verify total_cap ignores overage cap and boundary is exhausted.
        """
        data = _sample()
        data["overageConfiguration"]["overageStatus"] = "DISABLED"
        e = _entry(data)
        e["currentUsageWithPrecision"] = 600
        e["usageLimitWithPrecision"] = 600

        snap = parse_usage_limits(data, now=NOW)

        assert snap.overage_enabled is False
        assert snap.total_cap == 600.0
        assert snap.is_exhausted is True

    def test_parse_prefers_precision_fields(self) -> None:
        """
        What it does: Integer and precision fields disagree.
        Purpose: Verify *WithPrecision wins.
        """
        data = _sample()
        e = _entry(data)
        e["currentUsage"] = 1
        e["usageLimit"] = 2
        e["overageCap"] = 3

        snap = parse_usage_limits(data, now=NOW)

        assert snap.current_usage == 2003.5
        assert snap.usage_limit == 800.0
        assert snap.overage_cap == 1200.0

    def test_parse_falls_back_to_integer_fields(self) -> None:
        """
        What it does: Precision fields absent or null.
        Purpose: Verify integer fields are used as floats.
        """
        data = _sample()
        e = _entry(data)
        del e["currentUsageWithPrecision"]
        e["usageLimitWithPrecision"] = None
        e["overageCapWithPrecision"] = "n/a"

        snap = parse_usage_limits(data, now=NOW)

        assert snap.current_usage == 2003.0
        assert snap.usage_limit == 800.0
        assert snap.overage_cap == 1200.0
        assert isinstance(snap.current_usage, float)

    def test_parse_picks_credit_entry(self) -> None:
        """
        What it does: CREDIT entry is not first in the list.
        Purpose: Verify selection by resourceType.
        """
        data = _sample()
        other = {
            "resourceType": "OTHER",
            "currentUsageWithPrecision": 1.0,
            "usageLimitWithPrecision": 999.0,
        }
        data["usageBreakdownList"].insert(0, other)

        snap = parse_usage_limits(data, now=NOW)

        assert snap.current_usage == 2003.5
        assert snap.usage_limit == 800.0

    def test_parse_takes_first_entry_without_credit(self) -> None:
        """
        What it does: No CREDIT entry in the list.
        Purpose: Verify the first entry is used.
        """
        data = _sample()
        data["usageBreakdownList"] = [
            {"resourceType": "A", "currentUsage": 7, "usageLimit": 70},
            {"resourceType": "B", "currentUsage": 8, "usageLimit": 80},
        ]

        snap = parse_usage_limits(data, now=NOW)

        assert snap.current_usage == 7.0
        assert snap.usage_limit == 70.0

    def test_parse_missing_overage_cap_counts_as_zero(self) -> None:
        """
        What it does: No overageCap fields at all, overage enabled.
        Purpose: Verify total_cap equals usage_limit.
        """
        data = _sample()
        e = _entry(data)
        del e["overageCap"]
        del e["overageCapWithPrecision"]

        snap = parse_usage_limits(data, now=NOW)

        assert snap.overage_cap == 0.0
        assert snap.total_cap == 800.0

    def test_parse_reset_falls_back_to_entry(self) -> None:
        """
        What it does: Top-level nextDateReset missing.
        Purpose: Verify the entry's nextDateReset is used.
        """
        data = _sample()
        del data["nextDateReset"]
        _entry(data)["nextDateReset"] = 1793000000

        snap = parse_usage_limits(data, now=NOW)

        assert snap.next_reset_at == 1793000000.0


class TestParseUsageLimitsErrors:
    """Unusable bodies raise UsageLimitsError."""

    def test_empty_breakdown_list_raises(self) -> None:
        """
        What it does: usageBreakdownList is empty.
        Purpose: Verify there is nothing to parse.
        """
        data = _sample()
        data["usageBreakdownList"] = []

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    @pytest.mark.parametrize("value", [None, "x", {"a": 1}])
    def test_missing_or_bad_breakdown_list_raises(self, value: Any) -> None:
        """
        What it does: usageBreakdownList missing or not a list.
        Purpose: Verify shape errors raise.
        """
        data = _sample()
        data["usageBreakdownList"] = value

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    def test_missing_usage_limit_raises(self) -> None:
        """
        What it does: Both usageLimit fields removed.
        Purpose: Verify a missing limit raises.
        """
        data = _sample()
        e = _entry(data)
        del e["usageLimit"]
        del e["usageLimitWithPrecision"]

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    def test_missing_current_usage_raises(self) -> None:
        """
        What it does: Both currentUsage fields null.
        Purpose: Verify a missing current usage raises.
        """
        data = _sample()
        e = _entry(data)
        e["currentUsage"] = None
        e["currentUsageWithPrecision"] = None

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    def test_bool_numbers_rejected(self) -> None:
        """
        What it does: Number fields are booleans.
        Purpose: Verify True is not treated as 1.
        """
        data = _sample()
        e = _entry(data)
        e["usageLimit"] = True
        e["usageLimitWithPrecision"] = True

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    def test_non_dict_entry_raises(self) -> None:
        """
        What it does: The only entry is a string.
        Purpose: Verify shape errors raise.
        """
        data = _sample()
        data["usageBreakdownList"] = ["CREDIT"]

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    @pytest.mark.parametrize("body", [None, [], "text", 42])
    def test_non_dict_body_raises(self, body: Any) -> None:
        """
        What it does: Top-level body is not an object.
        Purpose: Verify shape errors raise rather than AttributeError.
        """
        with pytest.raises(UsageLimitsError):
            parse_usage_limits(body, now=NOW)  # type: ignore[arg-type]


class TestParseUsageLimitsEdgeCases:
    """Edge cases for reset time, overage status and user hash."""

    @pytest.mark.parametrize(
        "value", [None, 0, "abc", -5, math.nan, math.inf, True, "1800000000"]
    )
    def test_next_reset_invalid_is_none(self, value: Any) -> None:
        """
        What it does: Invalid nextDateReset at both levels.
        Purpose: Verify only positive finite numbers are accepted.
        """
        data = _sample()
        data["nextDateReset"] = value
        _entry(data)["nextDateReset"] = value

        snap = parse_usage_limits(data, now=NOW)

        assert snap.next_reset_at is None

    @pytest.mark.parametrize(
        "config",
        [None, "ENABLED", [], {}, {"overageStatus": "enabled"}, {"overageStatus": True}],
    )
    def test_overage_not_enabled_variants(self, config: Any) -> None:
        """
        What it does: overageConfiguration missing, malformed or not ENABLED.
        Purpose: Verify overage_enabled is False.
        """
        data = _sample()
        data["overageConfiguration"] = config

        snap = parse_usage_limits(data, now=NOW)

        assert snap.overage_enabled is False
        assert snap.total_cap == 800.0

    def test_overage_configuration_absent(self) -> None:
        """
        What it does: overageConfiguration key removed.
        Purpose: Verify overage_enabled is False.
        """
        data = _sample()
        del data["overageConfiguration"]

        assert parse_usage_limits(data, now=NOW).overage_enabled is False

    @pytest.mark.parametrize("user_info", [None, {}, {"userId": ""}, {"userId": 5}, "x"])
    def test_user_id_hash_none(self, user_info: Any) -> None:
        """
        What it does: userInfo missing or userId unusable.
        Purpose: Verify user_id_hash is None.
        """
        data = _sample()
        data["userInfo"] = user_info

        assert parse_usage_limits(data, now=NOW).user_id_hash is None


class TestUsageSnapshotSerialization:
    """to_dict/from_dict for state.json."""

    def test_snapshot_round_trip(self) -> None:
        """
        What it does: Serializes and deserializes a parsed snapshot.
        Purpose: Verify exact round-trip.
        """
        s = parse_usage_limits(_sample(), now=NOW)

        assert UsageSnapshot.from_dict(s.to_dict()) == s

    def test_round_trip_with_none_fields(self) -> None:
        """
        What it does: Snapshot with None reset and hash.
        Purpose: Verify optional fields round-trip.
        """
        s = UsageSnapshot(1.0, 2.0, 0.0, False, None, None, NOW)

        assert UsageSnapshot.from_dict(s.to_dict()) == s

    def test_to_dict_has_no_raw_user_id(self) -> None:
        """
        What it does: Inspects the serialized dict.
        Purpose: Verify only the hash is persisted.
        """
        d = parse_usage_limits(_sample(), now=NOW).to_dict()

        assert "d-test.user-0001" not in repr(d)

    def test_from_dict_bad_type_returns_none(self) -> None:
        """
        What it does: Wrongly typed / incomplete dict.
        Purpose: Verify None instead of an exception.
        """
        assert UsageSnapshot.from_dict({"current": "x"}) is None

    @pytest.mark.parametrize(
        "key,value",
        [
            ("current", True),
            ("limit", None),
            ("overage_cap", "0"),
            ("overage_enabled", 1),
            ("next_reset_at", "soon"),
            ("user_id_hash", 123),
            ("fetched_at", None),
        ],
    )
    def test_from_dict_each_bad_field_returns_none(self, key: str, value: Any) -> None:
        """
        What it does: Corrupts one field at a time.
        Purpose: Verify every field is type-checked.
        """
        d = parse_usage_limits(_sample(), now=NOW).to_dict()
        d[key] = value

        assert UsageSnapshot.from_dict(d) is None

    def test_from_dict_missing_key_returns_none(self) -> None:
        """
        What it does: Removes one key.
        Purpose: Verify missing fields give None.
        """
        d = parse_usage_limits(_sample(), now=NOW).to_dict()
        del d["fetched_at"]

        assert UsageSnapshot.from_dict(d) is None

    @pytest.mark.parametrize("data", [None, [], "x"])
    def test_from_dict_non_dict_returns_none(self, data: Any) -> None:
        """
        What it does: Non-dict input.
        Purpose: Verify None instead of an exception.
        """
        assert UsageSnapshot.from_dict(data) is None  # type: ignore[arg-type]


class TestFetchUsageLimits:
    """fetch_usage_limits with request_with_retry patched."""

    @pytest.mark.asyncio
    async def test_fetch_success(self) -> None:
        """
        What it does: 200 with SAMPLE_USAGE.
        Purpose: Verify URL, params, snapshot and close.
        """
        auth = _make_auth()
        response = httpx.Response(200, json=_sample())
        with patch.object(KiroHttpClient, "request_with_retry", new=AsyncMock(return_value=response)) as req, \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            snap = await fetch_usage_limits(auth)

        assert snap.is_exhausted is True
        kwargs = req.await_args.kwargs
        assert kwargs["method"] == "GET"
        assert kwargs["url"] == "https://q.us-east-1.amazonaws.com/getUsageLimits"
        assert kwargs["json_data"] is None
        assert kwargs["stream"] is False
        assert kwargs["params"] == {
            "origin": "AI_EDITOR",
            "resourceType": "AGENTIC_REQUEST",
            "profileArn": "arn:aws:codewhisperer:us-east-1:123:profile/SECRET",
        }
        close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_omits_profile_arn_when_unset(self) -> None:
        """
        What it does: auth_manager.profile_arn is None.
        Purpose: Verify profileArn is not sent.
        """
        auth = _make_auth(profile_arn=None)
        response = httpx.Response(200, json=_sample())
        with patch.object(KiroHttpClient, "request_with_retry", new=AsyncMock(return_value=response)) as req, \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            await fetch_usage_limits(auth)

        assert "profileArn" not in req.await_args.kwargs["params"]
        close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_404_raises(self) -> None:
        """
        What it does: Non-200 response.
        Purpose: Verify UsageLimitsError with status, no body leak.
        """
        auth = _make_auth()
        response = httpx.Response(404, text="secret-body arn:aws:codewhisperer")
        with patch.object(KiroHttpClient, "request_with_retry", new=AsyncMock(return_value=response)), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            with pytest.raises(UsageLimitsError) as exc_info:
                await fetch_usage_limits(auth)

        msg = str(exc_info.value)
        assert "404" in msg
        assert "secret-body" not in msg
        assert "SECRET" not in msg
        close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_html_body_raises(self) -> None:
        """
        What it does: 200 with an HTML body.
        Purpose: Verify JSON decode errors map to UsageLimitsError.
        """
        auth = _make_auth()
        response = httpx.Response(200, text="<html>captive portal</html>")
        with patch.object(KiroHttpClient, "request_with_retry", new=AsyncMock(return_value=response)), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            with pytest.raises(UsageLimitsError) as exc_info:
                await fetch_usage_limits(auth)

        assert "captive" not in str(exc_info.value)
        close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_json_list_body_raises(self) -> None:
        """
        What it does: 200 with a JSON array body.
        Purpose: Verify shape errors map to UsageLimitsError.
        """
        auth = _make_auth()
        response = httpx.Response(200, json=[1, 2])
        with patch.object(KiroHttpClient, "request_with_retry", new=AsyncMock(return_value=response)), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            with pytest.raises(UsageLimitsError):
                await fetch_usage_limits(auth)

        close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_connect_timeout_raises(self) -> None:
        """
        What it does: request_with_retry raises httpx.ConnectTimeout.
        Purpose: Verify network errors map to UsageLimitsError.
        """
        auth = _make_auth()
        with patch.object(KiroHttpClient, "request_with_retry",
                          new=AsyncMock(side_effect=httpx.ConnectTimeout("boom"))), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            with pytest.raises(UsageLimitsError) as exc_info:
                await fetch_usage_limits(auth)

        assert "ConnectTimeout" in str(exc_info.value)
        close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_http_exception_raises(self) -> None:
        """
        What it does: request_with_retry raises HTTPException(504).
        Purpose: Verify exhausted-retry errors map to UsageLimitsError.
        """
        auth = _make_auth()
        with patch.object(KiroHttpClient, "request_with_retry",
                          new=AsyncMock(side_effect=HTTPException(status_code=504, detail="timeout"))), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            with pytest.raises(UsageLimitsError) as exc_info:
                await fetch_usage_limits(auth)

        assert "504" in str(exc_info.value)
        close.assert_awaited_once()


    @pytest.mark.asyncio
    async def test_fetch_token_value_error_raises(self) -> None:
        """
        What it does: request_with_retry raises ValueError from token acquisition.
        Purpose: Verify it maps to UsageLimitsError without leaking or chaining the message.
        """
        auth = _make_auth()
        error = ValueError(
            "Response does not contain accessToken: {'accessToken': None, 'secret': 'SECRET-123'}"
        )
        with patch.object(KiroHttpClient, "request_with_retry", new=AsyncMock(side_effect=error)), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()) as close:
            with pytest.raises(UsageLimitsError) as exc_info:
                await fetch_usage_limits(auth)

        exc = exc_info.value
        assert "SECRET-123" not in str(exc)
        assert exc.__cause__ is None
        assert exc.__suppress_context__ is True
        close.assert_awaited_once()


class TestParseUsageLimitsNonFinite:
    """NaN/inf usage numbers are treated as missing (ruling 8)."""

    @pytest.mark.parametrize("bad", [math.nan, math.inf])
    @pytest.mark.parametrize("name", ["currentUsage", "usageLimit"])
    def test_non_finite_without_fallback_raises(self, name: str, bad: float) -> None:
        """
        What it does: Both precision and integer fields are NaN/inf.
        Purpose: Verify the field counts as missing and parsing raises.
        """
        data = _sample()
        e = _entry(data)
        e[f"{name}WithPrecision"] = bad
        e[name] = bad

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    @pytest.mark.parametrize(
        "name,attr,expected",
        [
            ("currentUsage", "current_usage", 2003.0),
            ("usageLimit", "usage_limit", 800.0),
            ("overageCap", "overage_cap", 1200.0),
        ],
    )
    def test_non_finite_precision_falls_back_to_integer(
        self, name: str, attr: str, expected: float, bad: float
    ) -> None:
        """
        What it does: Only the precision field is NaN/inf; the integer field is valid.
        Purpose: Verify the integer value is used.
        """
        data = _sample()
        _entry(data)[f"{name}WithPrecision"] = bad

        snap = parse_usage_limits(data, now=NOW)

        assert getattr(snap, attr) == expected

    @pytest.mark.parametrize("bad", [math.nan, math.inf])
    def test_non_finite_overage_cap_is_zero(self, bad: float) -> None:
        """
        What it does: Both overageCap fields are NaN/inf.
        Purpose: Verify the cap counts as 0, not infinite.
        """
        data = _sample()
        e = _entry(data)
        e["overageCapWithPrecision"] = bad
        e["overageCap"] = bad

        snap = parse_usage_limits(data, now=NOW)

        assert snap.overage_cap == 0.0
        assert snap.total_cap == 800.0
        assert snap.is_exhausted is True


class TestParseUsageLimitsOversizedNumbers:
    """Integers too large for float are unusable, never an OverflowError."""

    HUGE = 10 ** 400

    @pytest.mark.parametrize("name", ["currentUsage", "usageLimit"])
    def test_oversized_without_precision_raises_usage_error(self, name: str) -> None:
        """
        What it does: Required field is a 400-digit integer, precision field absent.
        Purpose: Verify parsing raises UsageLimitsError, not OverflowError.
        """
        data = _sample()
        e = _entry(data)
        del e[f"{name}WithPrecision"]
        e[name] = self.HUGE

        with pytest.raises(UsageLimitsError):
            parse_usage_limits(data, now=NOW)

    def test_oversized_reset_time_is_unknown(self) -> None:
        """
        What it does: nextDateReset is a 400-digit integer in body and entry.
        Purpose: Verify the reset time counts as unknown.
        """
        data = _sample()
        data["nextDateReset"] = self.HUGE
        _entry(data)["nextDateReset"] = self.HUGE

        assert parse_usage_limits(data, now=NOW).next_reset_at is None

    @pytest.mark.parametrize(
        "key", ["current", "limit", "overage_cap", "next_reset_at", "fetched_at"]
    )
    def test_from_dict_oversized_field_returns_none(self, key: str) -> None:
        """
        What it does: One serialized number is a 400-digit integer.
        Purpose: Verify from_dict returns None instead of raising.
        """
        d = parse_usage_limits(_sample(), now=NOW).to_dict()
        d[key] = self.HUGE

        assert UsageSnapshot.from_dict(d) is None


TOKEN = "TOKEN-SECRET-abc123"
PROFILE_ARN = "arn:aws:codewhisperer:us-east-1:123:profile/SECRET"
RAW_USER_ID = "d-test.user-0001"
BODY_MARKER = "captive-portal-body-MARKER"


class TestFetchUsageLimitsLogging:
    """Log output never carries secrets (ruling 5)."""

    @staticmethod
    def _auth() -> MagicMock:
        """Build a mock auth manager that also exposes a token."""
        auth = _make_auth(profile_arn=PROFILE_ARN)
        auth.get_access_token = AsyncMock(return_value=TOKEN)
        return auth

    @staticmethod
    async def _run_and_capture(request_mock: AsyncMock) -> list:
        """
        Run fetch_usage_limits with a patched request and capture log records.

        Args:
            request_mock: Replacement for KiroHttpClient.request_with_retry.

        Returns:
            List of (level_name, message) tuples emitted while fetching.
        """
        records: list = []
        sink_id = logger.add(
            lambda m: records.append((m.record["level"].name, m.record["message"])),
            level="DEBUG",
        )
        try:
            with patch.object(KiroHttpClient, "request_with_retry", new=request_mock), \
                 patch.object(KiroHttpClient, "close", new=AsyncMock()):
                try:
                    await fetch_usage_limits(TestFetchUsageLimitsLogging._auth())
                except UsageLimitsError:
                    pass
        finally:
            logger.remove(sink_id)
        return records

    @staticmethod
    def _assert_no_secrets(records: list) -> None:
        """Assert that no captured message contains secret material."""
        text = "\n".join(message for _, message in records)
        for secret in (TOKEN, PROFILE_ARN, "SECRET", RAW_USER_ID, BODY_MARKER, "TEST PLAN"):
            assert secret not in text

    @pytest.mark.asyncio
    async def test_success_logs_one_debug_line_without_secrets(self) -> None:
        """
        What it does: Captures logs for a successful fetch.
        Purpose: Verify one DEBUG line with current/total_cap and no secrets.
        """
        response = httpx.Response(200, json=_sample())

        records = await self._run_and_capture(AsyncMock(return_value=response))

        debug_lines = [msg for level, msg in records if level == "DEBUG"]
        assert len(debug_lines) == 1
        assert "2003.5/2000.0" in debug_lines[0]
        assert "exhausted=True" in debug_lines[0]
        assert not [msg for level, msg in records if level == "WARNING"]
        self._assert_no_secrets(records)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "request_mock",
        [
            pytest.param(
                lambda: AsyncMock(return_value=httpx.Response(
                    404, text=f"<html>{BODY_MARKER} {PROFILE_ARN}</html>")),
                id="non200-html",
            ),
            pytest.param(
                lambda: AsyncMock(return_value=httpx.Response(
                    200, text=f"<html>{BODY_MARKER}</html>")),
                id="200-html",
            ),
            pytest.param(
                lambda: AsyncMock(side_effect=HTTPException(
                    status_code=502, detail=f"{BODY_MARKER} {TOKEN}")),
                id="http-exception",
            ),
            pytest.param(
                lambda: AsyncMock(side_effect=httpx.ConnectTimeout(
                    f"{BODY_MARKER} {PROFILE_ARN}")),
                id="connect-timeout",
            ),
            pytest.param(
                lambda: AsyncMock(side_effect=ValueError(
                    f"Response does not contain accessToken: {{'t': '{TOKEN}', 'b': '{BODY_MARKER}'}}")),
                id="value-error",
            ),
        ],
    )
    async def test_failure_logs_one_warning_without_secrets(self, request_mock: Any) -> None:
        """
        What it does: Captures logs for each failure path.
        Purpose: Verify exactly one WARNING and no secrets in any line.
        """
        records = await self._run_and_capture(request_mock())

        warnings = [msg for level, msg in records if level == "WARNING"]
        assert len(warnings) == 1
        assert not [msg for level, msg in records if level == "DEBUG"]
        self._assert_no_secrets(records)
