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

"""
Device-code login: add a Kiro account to the pool, or re-authorize one,
through AWS IAM Identity Center run by the gateway itself.

Three parts:

- ``OidcClient`` calls the AWS SSO OIDC API (RegisterClient,
  StartDeviceAuthorization, CreateToken).
- ``write_kiro_cli_db`` writes the tokens as a kiro-cli database, the format
  ``KiroAuthManager`` loads and refreshes.
- ``DeviceFlowManager`` runs one flow per login: it registers a client, starts
  the device authorization, polls for the token in a task, then writes the
  database and adds the account through the ``AccountRegistry``.

No log line, exception message or repr in this module contains a user code,
device code, token, client id, client secret or invite token.
"""

import asyncio
import datetime
import json
import math
import os
import re
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Set, Tuple

import httpx
from loguru import logger

from kiro import config as kiro_config
from kiro.platform.accounts import (
    SOURCE_ADMIN_LOGIN,
    SOURCE_OWNER_LOGIN,
    AccountRegistry,
    validate_account_name,
)
from kiro.platform.errors import PlatformInputError
from kiro.platform.invites import InviteService
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStoreError

OIDC_SCOPES = (
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
)
CLIENT_NAME = "kiro-gateway"
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
SLOW_DOWN_STEP_SECONDS = 5
MAX_PENDING_FLOWS = 10
FINISHED_FLOW_TTL_SECONDS = 3600

NOT_CONFIGURED_MESSAGE = (
    "Device login is not configured: set PLATFORM_SSO_START_URL, "
    "PLATFORM_SSO_REGION and PLATFORM_PROFILE_ARN."
)
# Invite problems are reported with this fixed text; it never names the token
INVITE_INVALID = "invite_invalid"

PURPOSE_ADMIN_ADD = "admin_add"
PURPOSE_OWNER_JOIN = "owner_join"
PURPOSE_REAUTH = "reauth"
_PURPOSES = (PURPOSE_ADMIN_ADD, PURPOSE_OWNER_JOIN, PURPOSE_REAUTH)

STATE_PENDING = "pending"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_EXPIRED = "expired"
STATE_CANCELLED = "cancelled"

# DeviceFlow.error values set by the manager (besides OIDC error codes)
ERROR_INVITE_USED = "invite_used"
ERROR_ALREADY_IN_POOL = "already_in_pool"
ERROR_ACCOUNT_REMOVED = "account_removed"
ERROR_WRITE_FAILED = "write_failed"
ERROR_INTERNAL = "internal_error"

# DeviceAuthError.code values set by OidcClient (besides OIDC error codes)
CODE_NETWORK = "network"
CODE_SERVER_ERROR = "server_error"
CODE_INVALID_RESPONSE = "invalid_response"
CODE_ACCESS_DENIED = "access_denied"
CODE_EXPIRED_TOKEN = "expired_token"
CODE_INVALID_GRANT = "invalid_grant"
_CODE_PENDING = "authorization_pending"
_CODE_SLOW_DOWN = "slow_down"
# CreateToken failures the poll loop retries until the device code expires
_RETRIED_POLL_CODES = (CODE_NETWORK, CODE_SERVER_ERROR)
# An invalid_grant this close to expiry (plus one interval) means the code expired
INVALID_GRANT_EXPIRY_MARGIN_SECONDS = 5

# Name of the token database inside each <data_dir>/accounts/<id>/ directory
ACCOUNT_DB_NAME = "data.sqlite3"
DEFAULT_POLL_INTERVAL = 5
_HTTP_TIMEOUT_SECONDS = 30
# An OIDC error code is copied into messages and flow state only in this shape
_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
# 9999-12-31T23:59:59Z: the last moment the database timestamp format can hold
_MAX_TIMESTAMP = 253402300799.0
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_OAUTH_FLOW = "DeviceCode"
_TOKEN_KEY = "kirocli:odic:token"
_REGISTRATION_KEY = "kirocli:odic:device-registration"
_PROFILE_STATE_KEY = "api.codewhisperer.profile"


class DeviceAuthError(RuntimeError):
    """
    An AWS sign-in call failed.

    The message names the operation and the code only; it never contains a
    secret, a device code or a token.

    Attributes:
        code: "access_denied", "expired_token", "network", "server_error",
            "invalid_response", or another OIDC ``error`` value.
    """

    def __init__(self, code: str, message: str) -> None:
        """
        Args:
            code: Error code (see the class attributes).
            message: Safe, user-facing description.
        """
        super().__init__(message)
        self.code = code


class AuthorizationPending(Exception):
    """CreateToken: the user has not finished signing in yet."""


class SlowDown(Exception):
    """CreateToken: polling too fast; wait longer between calls."""


@dataclass(frozen=True)
class ClientRegistration:
    """
    An OIDC client registered for one login.

    Attributes:
        client_id: Client id (hidden from repr).
        client_secret: Client secret (hidden from repr).
        expires_at: Unix time when the registration expires.
    """

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    expires_at: float


@dataclass(frozen=True)
class DeviceAuthorization:
    """
    A started device authorization.

    Attributes:
        device_code: Code the gateway polls with (hidden from repr).
        user_code: Code the user confirms in the browser (hidden from repr).
        verification_uri: Page where the user signs in.
        verification_uri_complete: That page with the user code filled in, or None.
        expires_at: Unix time when the device code expires.
        interval: Seconds between CreateToken calls.
    """

    device_code: str = field(repr=False)
    user_code: str = field(repr=False)
    verification_uri: str
    verification_uri_complete: Optional[str] = field(repr=False)
    expires_at: float
    interval: int


@dataclass(frozen=True)
class TokenSet:
    """
    Tokens of a finished login.

    Attributes:
        access_token: Access token (hidden from repr).
        refresh_token: Refresh token (hidden from repr).
        expires_at: Unix time when the access token expires.
    """

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float


PostJson = Callable[[str, Dict[str, Any]], Awaitable[httpx.Response]]


async def _default_post(url: str, body: Dict[str, Any]) -> httpx.Response:
    """
    POST a JSON body with a new client, the same way the token refresh does.

    Args:
        url: Endpoint URL.
        body: JSON body (contains secrets; never logged).

    Returns:
        The HTTP response.

    Raises:
        httpx.TransportError: When no response arrived.
    """
    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT_SECONDS,
        verify=kiro_config.SSL_VERIFY,  # process-scoped extra CA trust (see config.get_ssl_verify)
    ) as client:
        return await client.post(url, json=body, headers={"Content-Type": "application/json"})


def _invalid(operation: str, problem: str) -> DeviceAuthError:
    """
    Args:
        operation: AWS call name, e.g. "CreateToken".
        problem: What was wrong (no response values).

    Returns:
        An invalid_response error.
    """
    return DeviceAuthError(
        CODE_INVALID_RESPONSE, f"AWS {operation} returned an unexpected answer ({problem})"
    )


def _json_object(response: httpx.Response, operation: str) -> Dict[str, Any]:
    """
    Args:
        response: HTTP response.
        operation: AWS call name.

    Returns:
        The body as a JSON object.

    Raises:
        DeviceAuthError: invalid_response when the body is not a JSON object.
    """
    try:
        data = response.json()
    except (ValueError, UnicodeDecodeError):
        raise _invalid(operation, "not JSON") from None
    if not isinstance(data, dict):
        raise _invalid(operation, "not a JSON object")
    return data


def _text(data: Dict[str, Any], key: str, operation: str) -> str:
    """
    Args:
        data: Response object.
        key: Field name.
        operation: AWS call name.

    Returns:
        The field's non-empty text.

    Raises:
        DeviceAuthError: invalid_response when missing, empty or not text.
    """
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise _invalid(operation, f"missing {key}")
    return value


def _seconds(data: Dict[str, Any], key: str, operation: str) -> float:
    """
    Args:
        data: Response object.
        key: Field name of a time value in seconds.
        operation: AWS call name.

    Returns:
        The value (an int or float, not a bool), finite and not negative.

    Raises:
        DeviceAuthError: invalid_response otherwise.
    """
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(operation, f"missing {key}")
    if not math.isfinite(value) or value < 0:
        raise _invalid(operation, f"{key} out of range")
    return float(value)


def _timestamp(value: float, key: str, operation: str) -> float:
    """
    Args:
        value: Unix time computed from a response.
        key: Field it came from.
        operation: AWS call name.

    Returns:
        The value, when the database timestamp format can hold it.

    Raises:
        DeviceAuthError: invalid_response otherwise.
    """
    if value > _MAX_TIMESTAMP:
        raise _invalid(operation, f"{key} out of range")
    return value


def _https_url(value: object) -> Optional[str]:
    """
    Args:
        value: Candidate URL from a response.

    Returns:
        The URL if it is an https URL with a host, else None.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = httpx.URL(value)
    except (httpx.InvalidURL, TypeError, ValueError):
        return None
    return value if parsed.scheme == "https" and parsed.host else None


def _register_body() -> Dict[str, Any]:
    """
    Returns:
        The RegisterClient body (a public client with the device-code scopes).
    """
    return {"clientName": CLIENT_NAME, "clientType": "public", "scopes": list(OIDC_SCOPES)}


def _device_authorization_body(registration: ClientRegistration, start_url: str) -> Dict[str, Any]:
    """
    Args:
        registration: The login's client.
        start_url: IAM Identity Center start URL.

    Returns:
        The StartDeviceAuthorization body.
    """
    return {
        "clientId": registration.client_id,
        "clientSecret": registration.client_secret,
        "startUrl": start_url,
    }


def _device_token_body(registration: ClientRegistration, device_code: str) -> Dict[str, Any]:
    """
    Args:
        registration: The login's client.
        device_code: Device code from StartDeviceAuthorization.

    Returns:
        The CreateToken body for the device-code grant.
    """
    return {
        "clientId": registration.client_id,
        "clientSecret": registration.client_secret,
        "grantType": DEVICE_GRANT_TYPE,
        "deviceCode": device_code,
    }


class OidcClient:
    """Client for the three AWS SSO OIDC calls of a device-code login."""

    def __init__(
        self,
        region: str,
        *,
        post: Optional[PostJson] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        Args:
            region: IAM Identity Center region.
            post: Sends a JSON POST; the default opens one httpx client per call.
            clock: Time source for expiry times.
        """
        self._base_url = f"https://oidc.{region}.amazonaws.com"
        self._post = post or _default_post
        self._clock = clock

    async def _call(self, path: str, body: Dict[str, Any], operation: str) -> Dict[str, Any]:
        """
        POST to one endpoint and return a successful answer.

        Args:
            path: Endpoint path, e.g. "/token".
            body: JSON body.
            operation: AWS call name for messages.

        Returns:
            The JSON object of a 2xx answer.

        Raises:
            DeviceAuthError: network (no answer), server_error (5xx),
                the OIDC ``error`` of a 4xx, or invalid_response.
        """
        try:
            response = await self._post(f"{self._base_url}{path}", body)
        except httpx.TransportError as e:
            raise DeviceAuthError(
                CODE_NETWORK, f"AWS {operation} could not be reached ({type(e).__name__})"
            ) from None
        status = response.status_code
        if status >= 500:
            raise DeviceAuthError(CODE_SERVER_ERROR, f"AWS {operation} failed (HTTP {status})")
        if 400 <= status < 500:
            code = _json_object(response, operation).get("error")
            if not isinstance(code, str) or not _ERROR_CODE_RE.match(code):
                raise _invalid(operation, f"HTTP {status} without an error code")
            raise DeviceAuthError(code, f"AWS {operation} was refused ({code})")
        if not 200 <= status < 300:
            raise _invalid(operation, f"HTTP {status}")
        return _json_object(response, operation)

    async def register_client(self) -> ClientRegistration:
        """
        Register a public client for one login (RegisterClient).

        Returns:
            The registration.

        Raises:
            DeviceAuthError: When the call fails or the answer is unusable.
        """
        operation = "RegisterClient"
        data = await self._call("/client/register", _register_body(), operation)
        expires_at = _timestamp(
            _seconds(data, "clientSecretExpiresAt", operation), "clientSecretExpiresAt", operation
        )
        return ClientRegistration(
            client_id=_text(data, "clientId", operation),
            client_secret=_text(data, "clientSecret", operation),
            expires_at=expires_at,
        )

    async def start_device_authorization(
        self, registration: ClientRegistration, start_url: str
    ) -> DeviceAuthorization:
        """
        Start a device authorization (StartDeviceAuthorization).

        Args:
            registration: The login's client.
            start_url: IAM Identity Center start URL.

        Returns:
            The device and user codes and where the user signs in.

        Raises:
            DeviceAuthError: When the call fails or the answer is unusable
                (including a verificationUri that is not https).
        """
        operation = "StartDeviceAuthorization"
        data = await self._call(
            "/device_authorization", _device_authorization_body(registration, start_url), operation
        )
        verification_uri = _https_url(data.get("verificationUri"))
        if verification_uri is None:
            raise _invalid(operation, "verificationUri is not an https URL")
        interval = data.get("interval", DEFAULT_POLL_INTERVAL)
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
            raise _invalid(operation, "interval out of range")
        expires_in = _seconds(data, "expiresIn", operation)
        return DeviceAuthorization(
            device_code=_text(data, "deviceCode", operation),
            user_code=_text(data, "userCode", operation),
            verification_uri=verification_uri,
            verification_uri_complete=_https_url(data.get("verificationUriComplete")),
            expires_at=_timestamp(self._clock() + expires_in, "expiresIn", operation),
            interval=interval,
        )

    async def create_token(self, registration: ClientRegistration, device_code: str) -> TokenSet:
        """
        Ask for the login's tokens (CreateToken with the device-code grant).

        Args:
            registration: The login's client.
            device_code: Device code from StartDeviceAuthorization.

        Returns:
            The tokens.

        Raises:
            AuthorizationPending: The user has not finished signing in.
            SlowDown: Poll less often.
            DeviceAuthError: Any other failure.
        """
        operation = "CreateToken"
        try:
            data = await self._call("/token", _device_token_body(registration, device_code), operation)
        except DeviceAuthError as e:
            if e.code == _CODE_PENDING:
                raise AuthorizationPending("Sign-in not finished yet") from None
            if e.code == _CODE_SLOW_DOWN:
                raise SlowDown("Polling too fast") from None
            raise
        expires_in = _seconds(data, "expiresIn", operation)
        return TokenSet(
            access_token=_text(data, "accessToken", operation),
            refresh_token=_text(data, "refreshToken", operation),
            expires_at=_timestamp(self._clock() + expires_in, "expiresIn", operation),
        )


def _format_timestamp(value: float) -> str:
    """
    Args:
        value: Unix time.

    Returns:
        "YYYY-MM-DDTHH:MM:SSZ" in UTC (fractions are dropped, never rounded up).
    """
    moment = datetime.datetime.fromtimestamp(math.floor(value), datetime.timezone.utc)
    return moment.strftime(_TIMESTAMP_FORMAT)


def _make_private_dirs(directory: Path) -> None:
    """
    Create a directory and its missing parents; each one created gets mode 0700.

    Args:
        directory: Directory to create.

    Raises:
        OSError: If a directory cannot be created.
    """
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for path in reversed(missing):
        path.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)  # mkdir's mode is reduced by the umask; best effort on Windows


def _fill_kiro_cli_db(
    conn: sqlite3.Connection,
    *,
    registration: ClientRegistration,
    tokens: TokenSet,
    region: str,
    start_url: str,
    profile_arn: str,
) -> None:
    """
    Create the kiro-cli tables and rows in an empty database.

    Args:
        conn: Connection to the new database.
        registration: The login's client.
        tokens: The login's tokens.
        region: IAM Identity Center region.
        start_url: IAM Identity Center start URL.
        profile_arn: CodeWhisperer profile ARN.
    """
    token = {
        "access_token": tokens.access_token,
        "refresh_token": tokens.refresh_token,
        "expires_at": _format_timestamp(tokens.expires_at),
        "region": region,
        "start_url": start_url,
        "oauth_flow": _OAUTH_FLOW,
        "scopes": list(OIDC_SCOPES),
    }
    device_registration = {
        "client_id": registration.client_id,
        "client_secret": registration.client_secret,
        "client_secret_expires_at": _format_timestamp(registration.expires_at),
        "region": region,
        "oauth_flow": _OAUTH_FLOW,
        "scopes": list(OIDC_SCOPES),
    }
    with conn:
        conn.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value BLOB)")
        conn.executemany(
            "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
            [
                (_TOKEN_KEY, json.dumps(token)),
                (_REGISTRATION_KEY, json.dumps(device_registration)),
            ],
        )
        conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?)",
            (_PROFILE_STATE_KEY, json.dumps({"arn": profile_arn})),
        )


def write_kiro_cli_db(
    path: Path,
    *,
    registration: ClientRegistration,
    tokens: TokenSet,
    region: str,
    start_url: str,
    profile_arn: str,
) -> None:
    """
    Write a login as a kiro-cli database, replacing any file at ``path``.

    The database is built in ``<path>.tmp-<random>`` in the same directory
    (created with mode 0700 when missing), made mode 0600, and moved over
    ``path`` with os.replace, so a reader sees the old file or the new one,
    never a partial one. No temp file remains on success or failure.

    Args:
        path: Database file to write.
        registration: The login's client.
        tokens: The login's tokens.
        region: IAM Identity Center region.
        start_url: IAM Identity Center start URL.
        profile_arn: CodeWhisperer profile ARN.

    Raises:
        OSError: If a directory or file cannot be written.
        sqlite3.Error: If SQLite cannot build the database.
    """
    path = Path(path)
    _make_private_dirs(path.parent)
    temp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    done = False
    try:
        # Created 0600 before any secret is written into it
        os.close(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.chmod(temp, 0o600)
        conn = sqlite3.connect(str(temp))
        try:
            _fill_kiro_cli_db(
                conn, registration=registration, tokens=tokens, region=region,
                start_url=start_url, profile_arn=profile_arn,
            )
        finally:
            conn.close()
        os.replace(temp, path)
        done = True
    finally:
        if not done:
            for leftover in (temp, Path(f"{temp}-journal")):
                try:
                    leftover.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.warning(f"Could not delete the temporary file {leftover.name}: {e.strerror}")


@dataclass
class DeviceFlow:
    """
    One device-code login run by the gateway.

    Attributes:
        id: Random flow id.
        purpose: "admin_add", "owner_join" or "reauth".
        actor: Audit actor who started it.
        owner_member_id: Member joining an account (owner_join).
        account_id: Account being re-authorized (reauth).
        name: Label for a new account, or None.
        user_code: Code the user confirms (hidden from repr).
        verification_uri: Page where the user signs in.
        verification_uri_complete: That page with the code filled in (hidden from repr).
        expires_at: Unix time when the device code expires.
        interval: Current seconds between CreateToken calls.
        state: "pending", "succeeded", "failed", "expired" or "cancelled".
        error: Why it failed, or None.
        result_account_id: The added or re-authorized account, on success.
        finished_at: When it left "pending", or None.
    """

    id: str
    purpose: str
    actor: str
    owner_member_id: Optional[int]
    account_id: Optional[int]
    name: Optional[str]
    user_code: str = field(repr=False)
    verification_uri: str
    verification_uri_complete: Optional[str] = field(repr=False)
    expires_at: float
    interval: int
    state: str = STATE_PENDING
    error: Optional[str] = None
    result_account_id: Optional[int] = None
    finished_at: Optional[float] = None
    _invite_token: Optional[str] = field(default=None, repr=False)
    _device_code: str = field(default="", repr=False)

    def public_dict(self) -> Dict[str, Any]:
        """
        Returns:
            What the browser may see: id, state, user_code, verification_uri,
            verification_uri_complete, expires_at and error.
        """
        return {
            "id": self.id,
            "state": self.state,
            "user_code": self.user_code,
            "verification_uri": self.verification_uri,
            "verification_uri_complete": self.verification_uri_complete,
            "expires_at": self.expires_at,
            "error": self.error,
        }


def _flow_key(
    purpose: str, actor: str, owner_member_id: Optional[int], account_id: Optional[int]
) -> Tuple[str, Any]:
    """
    Args:
        purpose: Flow purpose.
        actor: Audit actor.
        owner_member_id: Joining member (owner_join).
        account_id: Account being re-authorized (reauth).

    Returns:
        What must be unique among pending flows: the actor for admin_add,
        the member for owner_join, the account for reauth.
    """
    if purpose == PURPOSE_OWNER_JOIN:
        return (purpose, owner_member_id)
    if purpose == PURPOSE_REAUTH:
        return (purpose, account_id)
    return (purpose, actor)


def _is_id(value: object) -> bool:
    """
    Args:
        value: Candidate row id.

    Returns:
        True for an int that is not a bool.
    """
    return isinstance(value, int) and not isinstance(value, bool)


class DeviceFlowManager:
    """
    Runs device-code logins: one poll task per pending flow.

    Tasks are created in start() on the running loop, never in __init__.
    Once a login has its tokens, the flow is finishing: cancel() no longer
    stops it, and close() waits for it, so a written account is never left
    half added.
    """

    def __init__(
        self,
        settings: PlatformSettings,
        registry: AccountRegistry,
        invites: InviteService,
        *,
        oidc_factory: Callable[[str], OidcClient] = OidcClient,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """
        Args:
            settings: Platform settings (device login configuration).
            registry: Account registry that adds and re-authorizes accounts; its
                accounts_dir is where new token files are written.
            invites: Invite service for owner joins.
            oidc_factory: Builds the OIDC client for a region.
            clock: Time source.
            sleep: Waits between CreateToken calls.
        """
        self._settings = settings
        self._registry = registry
        self._invites = invites
        self._oidc_factory = oidc_factory
        self._clock = clock
        self._sleep = sleep
        self._accounts_dir = registry.accounts_dir
        self._flows: Dict[str, DeviceFlow] = {}
        self._tasks: Dict[str, "asyncio.Task[None]"] = {}
        # Uniqueness keys of start() calls still talking to AWS
        self._reserved: Set[Tuple[str, Any]] = set()
        # Flow ids that have their tokens and are writing the account
        self._finishing: Set[str] = set()
        self._closed = False

    # ------------------------------------------------------------------
    # Starting and looking up flows
    # ------------------------------------------------------------------

    def _prune(self) -> None:
        """Forget flows that finished FINISHED_FLOW_TTL_SECONDS ago or earlier."""
        now = self._clock()
        for flow_id in [
            flow_id for flow_id, flow in self._flows.items()
            if flow.finished_at is not None and now - flow.finished_at >= FINISHED_FLOW_TTL_SECONDS
        ]:
            del self._flows[flow_id]

    def get(self, flow_id: str) -> Optional[DeviceFlow]:
        """
        Args:
            flow_id: Flow id.

        Returns:
            The flow, or None when unknown or finished too long ago.
        """
        self._prune()
        return self._flows.get(flow_id) if isinstance(flow_id, str) else None

    def _pending_keys(self) -> Set[Tuple[str, Any]]:
        """
        Returns:
            Uniqueness keys of pending flows and of starts in progress.
        """
        keys = set(self._reserved)
        for flow in self._flows.values():
            if flow.state == STATE_PENDING:
                keys.add(_flow_key(flow.purpose, flow.actor, flow.owner_member_id, flow.account_id))
        return keys

    def _check_start(
        self,
        purpose: str,
        actor: str,
        owner_member_id: Optional[int],
        account_id: Optional[int],
        name: Optional[str],
    ) -> Optional[str]:
        """
        Check start() arguments that need no I/O.

        Args:
            purpose: Flow purpose.
            actor: Audit actor.
            owner_member_id: Joining member (owner_join).
            account_id: Account to re-authorize (reauth).
            name: Label for a new account.

        Returns:
            The validated label.

        Raises:
            PlatformInputError: For the first failed check.
        """
        if self._closed:
            raise PlatformInputError("Device login is shutting down")
        if purpose not in _PURPOSES:
            raise PlatformInputError("Unknown device login purpose")
        if not isinstance(actor, str) or not actor:
            raise PlatformInputError("A device login needs an actor")
        if not self._settings.device_login_configured:
            raise PlatformInputError(NOT_CONFIGURED_MESSAGE)
        label = validate_account_name(name)
        if purpose == PURPOSE_OWNER_JOIN and not _is_id(owner_member_id):
            raise PlatformInputError("An owner login needs its member")
        if purpose == PURPOSE_REAUTH:
            if not _is_id(account_id):
                raise PlatformInputError("Re-authorization needs an account")
            record = self._registry.get(account_id)
            if record is None:
                raise PlatformInputError("Account not found")
            if not record.gateway_owned:
                raise PlatformInputError(
                    "Only accounts the gateway logged in can be re-authorized here"
                )
        return label

    def _reserve(self, key: Tuple[str, Any]) -> None:
        """
        Reserve a pending-flow slot (synchronously, so concurrent starts cannot both pass).

        Args:
            key: Uniqueness key of the new flow.

        Raises:
            PlatformInputError: Same flow already pending, or too many pending flows.
        """
        self._prune()
        keys = self._pending_keys()
        if key in keys:
            raise PlatformInputError("A login for this is already in progress; finish or cancel it first")
        pending = len(self._reserved) + sum(
            1 for flow in self._flows.values() if flow.state == STATE_PENDING
        )
        if pending >= MAX_PENDING_FLOWS:
            raise PlatformInputError("Too many logins in progress; try again in a few minutes")
        self._reserved.add(key)

    async def _check_invite(self, invite_token: Optional[str], owner_member_id: int) -> None:
        """
        Check an owner's account invite without using it.

        Args:
            invite_token: Plaintext invite token.
            owner_member_id: Member who is joining.

        Raises:
            PlatformInputError: "invite_invalid", or the invite is for another member.
        """
        invite = None
        if isinstance(invite_token, str) and invite_token:
            invite = await self._invites.peek(invite_token, "account")
        if invite is None:
            raise PlatformInputError(INVITE_INVALID)
        if invite.target_member_id != owner_member_id:
            raise PlatformInputError("This invite is for another member")

    async def start(
        self,
        *,
        purpose: str,
        actor: str,
        owner_member_id: Optional[int] = None,
        account_id: Optional[int] = None,
        invite_token: Optional[str] = None,
        name: Optional[str] = None,
    ) -> DeviceFlow:
        """
        Start a device-code login and its poll task.

        Registers one client for this login, starts the device authorization
        and returns the pending flow with the code the user confirms. An owner
        join's invite is checked now and used only when the login succeeds.

        Args:
            purpose: "admin_add", "owner_join" or "reauth".
            actor: Audit actor ("admin" or "member:<id>").
            owner_member_id: Joining member (owner_join).
            account_id: Gateway-owned account to re-authorize (reauth).
            invite_token: Account invite (owner_join).
            name: Label for a new account.

        Returns:
            The pending flow.

        Raises:
            PlatformInputError: Not configured, bad arguments, invalid invite,
                a not gateway-owned account, or a pending-flow limit.
            DeviceAuthError: When AWS refuses or cannot be reached.
        """
        label = self._check_start(purpose, actor, owner_member_id, account_id, name)
        key = _flow_key(purpose, actor, owner_member_id, account_id)
        self._reserve(key)
        try:
            if purpose == PURPOSE_OWNER_JOIN:
                await self._check_invite(invite_token, owner_member_id)
            oidc = self._oidc_factory(self._settings.sso_region)
            try:
                registration = await oidc.register_client()
                authorization = await oidc.start_device_authorization(
                    registration, self._settings.sso_start_url
                )
            except DeviceAuthError as e:
                logger.warning(f"Device login ({purpose}) could not start: {e.code}")
                raise
            if self._closed:
                raise PlatformInputError("Device login is shutting down")
            flow = DeviceFlow(
                id=secrets.token_urlsafe(16),
                purpose=purpose,
                actor=actor,
                owner_member_id=owner_member_id if purpose == PURPOSE_OWNER_JOIN else None,
                account_id=account_id if purpose == PURPOSE_REAUTH else None,
                name=label,
                user_code=authorization.user_code,
                verification_uri=authorization.verification_uri,
                verification_uri_complete=authorization.verification_uri_complete,
                expires_at=authorization.expires_at,
                interval=authorization.interval,
                _invite_token=invite_token if purpose == PURPOSE_OWNER_JOIN else None,
                _device_code=authorization.device_code,
            )
            self._flows[flow.id] = flow
            task = asyncio.get_running_loop().create_task(self._poll(flow, oidc, registration))
            self._tasks[flow.id] = task
            task.add_done_callback(lambda done, flow=flow: self._task_done(flow, done))
        finally:
            self._reserved.discard(key)
        logger.info(f"Device flow {flow.id} ({purpose}) started")
        return flow

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _finish(
        self,
        flow: DeviceFlow,
        state: str,
        error: Optional[str] = None,
        account_id: Optional[int] = None,
    ) -> None:
        """
        End a pending flow and drop its secrets.

        Args:
            flow: The flow.
            state: Final state.
            error: Failure code, or None.
            account_id: The added or re-authorized account, on success.
        """
        if flow.state != STATE_PENDING:
            return
        flow.state = state
        flow.error = error
        flow.result_account_id = account_id
        flow.finished_at = self._clock()
        flow._device_code = ""
        flow._invite_token = None
        outcome = state if error is None else f"{state} ({error})"
        account = f", account {account_id}" if account_id is not None else ""
        logger.info(f"Device flow {flow.id} ({flow.purpose}) {outcome}{account}")

    async def _poll(self, flow: DeviceFlow, oidc: OidcClient, registration: ClientRegistration) -> None:
        """
        Poll CreateToken until the login succeeds, fails or expires.

        A network error or a 5xx answer is retried at the same interval until
        the device code expires. AWS answers invalid_grant, not expired_token,
        for a device code that has just run out (Ruling R41), so an
        invalid_grant at or after ``expires_at - interval -
        INVALID_GRANT_EXPIRY_MARGIN_SECONDS`` ends the flow as expired; an
        earlier one fails it with invalid_grant.

        Args:
            flow: The pending flow.
            oidc: Client for this flow's region.
            registration: The flow's client.
        """
        while flow.state == STATE_PENDING:
            await self._sleep(flow.interval)
            if flow.state != STATE_PENDING:
                return
            if self._clock() >= flow.expires_at:
                self._finish(flow, STATE_EXPIRED)
                return
            try:
                tokens = await oidc.create_token(registration, flow._device_code)
            except AuthorizationPending:
                continue
            except SlowDown:
                flow.interval += SLOW_DOWN_STEP_SECONDS
                logger.debug(f"Device flow {flow.id} ({flow.purpose}): slowing down to {flow.interval}s")
                continue
            except DeviceAuthError as e:
                if e.code in _RETRIED_POLL_CODES:
                    reason = "could not be reached" if e.code == CODE_NETWORK else "had a server error"
                    logger.warning(
                        f"Device flow {flow.id} ({flow.purpose}): AWS {reason}; polling continues"
                    )
                    continue
                expiring = self._clock() >= (
                    flow.expires_at - flow.interval - INVALID_GRANT_EXPIRY_MARGIN_SECONDS
                )
                if e.code == CODE_EXPIRED_TOKEN or (e.code == CODE_INVALID_GRANT and expiring):
                    self._finish(flow, STATE_EXPIRED)
                else:
                    self._finish(flow, STATE_FAILED, e.code)
                return
            if flow.state != STATE_PENDING:
                return
            self._finishing.add(flow.id)
            try:
                await self._complete(flow, registration, tokens)
            finally:
                self._finishing.discard(flow.id)
            return

    async def _complete(
        self, flow: DeviceFlow, registration: ClientRegistration, tokens: TokenSet
    ) -> None:
        """
        Store a finished login: a new account, or new tokens for an existing one.

        Args:
            flow: The flow, still pending.
            registration: The flow's client.
            tokens: The login's tokens.
        """
        if flow.purpose == PURPOSE_REAUTH:
            await self._complete_reauth(flow, registration, tokens)
        else:
            await self._complete_add(flow, registration, tokens)

    async def _write_db(self, path: Path, registration: ClientRegistration, tokens: TokenSet) -> bool:
        """
        Write a token database off the event loop.

        Args:
            path: Database file.
            registration: The login's client.
            tokens: The login's tokens.

        Returns:
            True when written, False when the file could not be written.
        """
        try:
            await asyncio.to_thread(
                write_kiro_cli_db, path, registration=registration, tokens=tokens,
                region=self._settings.sso_region, start_url=self._settings.sso_start_url,
                profile_arn=self._settings.profile_arn,
            )
        except (OSError, sqlite3.Error) as e:
            reason = getattr(e, "strerror", None) or type(e).__name__
            logger.error(f"Could not write the account database {path.parent.name}/{path.name}: {reason}")
            return False
        return True

    async def _complete_add(
        self, flow: DeviceFlow, registration: ClientRegistration, tokens: TokenSet
    ) -> None:
        """
        Write a new account under <data_dir>/accounts/<uuid>/ and add it to the pool.

        On any failure the new directory is deleted and the flow fails.

        Args:
            flow: An admin_add or owner_join flow.
            registration: The flow's client.
            tokens: The login's tokens.
        """
        directory = self._accounts_dir / uuid.uuid4().hex
        if not await self._write_db(directory / ACCOUNT_DB_NAME, registration, tokens):
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_WRITE_FAILED)
            return
        owner_join = flow.purpose == PURPOSE_OWNER_JOIN
        try:
            if owner_join:
                invite = await self._invites.consume(flow._invite_token or "", "account")
                if invite is None or invite.target_member_id != flow.owner_member_id:
                    self._remove_flow_directory(directory)
                    self._finish(flow, STATE_FAILED, ERROR_INVITE_USED)
                    return
            record = await self._registry.add_gateway_account(
                directory / ACCOUNT_DB_NAME,
                source=SOURCE_OWNER_LOGIN if owner_join else SOURCE_ADMIN_LOGIN,
                owner_member_id=flow.owner_member_id if owner_join else None,
                name=flow.name,
                reauth_due_at=registration.expires_at,
                actor=flow.actor,
            )
        except PlatformInputError:
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_ALREADY_IN_POOL)
            return
        except (sqlite3.Error, PlatformStoreError) as e:
            logger.error(f"Device flow {flow.id} ({flow.purpose}): the platform database failed ({e})")
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_INTERNAL)
            return
        self._finish(flow, STATE_SUCCEEDED, account_id=record.id)

    async def _complete_reauth(
        self, flow: DeviceFlow, registration: ClientRegistration, tokens: TokenSet
    ) -> None:
        """
        Replace a gateway-owned account's token file in place and reinitialize it.

        The file is written only when it resolves inside <data_dir>/accounts/.
        The account can be removed while the file is being written (removal
        then cannot delete the directory, which still holds the temp file);
        in that case the new file is deleted here, so no live token stays on
        disk for an account that is gone.

        Args:
            flow: A reauth flow.
            registration: The flow's client.
            tokens: The login's tokens.
        """
        account_id = flow.account_id
        record = self._registry.get(account_id) if account_id is not None else None
        if (
            record is None
            or not record.gateway_owned
            or not record.db_path
            or not Path(record.db_path).parent.is_dir()
        ):
            self._finish(flow, STATE_FAILED, ERROR_ACCOUNT_REMOVED)
            return
        db_path = Path(record.db_path)
        if not self._registry.in_accounts_dir(db_path):
            logger.error(
                f"Device flow {flow.id} ({flow.purpose}): account {record.id}'s token file is "
                f"outside the gateway's accounts directory; not writing it"
            )
            self._finish(flow, STATE_FAILED, ERROR_WRITE_FAILED)
            return
        written = await self._write_db(db_path, registration, tokens)
        if self._registry.get(record.id) is None:
            self._discard_reauth_write(flow, record.id, db_path)
            return
        if not written:
            self._finish(flow, STATE_FAILED, ERROR_WRITE_FAILED)
            return
        try:
            await self._registry.replace_gateway_tokens(
                record.id, reauth_due_at=registration.expires_at, actor=flow.actor
            )
        except PlatformInputError:
            self._discard_reauth_write(flow, record.id, db_path)
            return
        except (sqlite3.Error, PlatformStoreError) as e:
            logger.error(f"Device flow {flow.id} ({flow.purpose}): the platform database failed ({e})")
            self._finish(flow, STATE_FAILED, ERROR_INTERNAL)
            return
        self._finish(flow, STATE_SUCCEEDED, account_id=record.id)

    def _discard_reauth_write(self, flow: DeviceFlow, account_id: int, db_path: Path) -> None:
        """
        End a reauth flow whose account was removed during or after the write:
        delete what the write left (through the registry's confined deleter)
        and fail the flow with account_removed.

        Args:
            flow: The reauth flow.
            account_id: The removed account.
            db_path: The token file the flow wrote.
        """
        logger.info(
            f"Device flow {flow.id} ({flow.purpose}): account {account_id} was removed "
            f"while its tokens were written; deleting the new token file"
        )
        self._registry.delete_gateway_files(db_path, account_id=account_id)
        self._finish(flow, STATE_FAILED, ERROR_ACCOUNT_REMOVED)

    def _remove_flow_directory(self, directory: Path) -> None:
        """
        Delete a directory this flow created under <data_dir>/accounts/: its files, then itself.

        Anything else (a path outside that directory, a symlinked directory,
        subdirectories) is left alone.

        Args:
            directory: <data_dir>/accounts/<uuid hex>.
        """
        if directory.parent != self._accounts_dir or directory.is_symlink() or not directory.is_dir():
            return
        try:
            for entry in directory.iterdir():
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
            directory.rmdir()
        except OSError as e:
            logger.warning(f"Could not delete the account directory {directory.name}: {e.strerror}")

    def _task_done(self, flow: DeviceFlow, task: "asyncio.Task[None]") -> None:
        """
        Forget a finished poll task; a flow whose task died is marked failed.

        Args:
            flow: The task's flow.
            task: The finished task.
        """
        if self._tasks.get(flow.id) is task:
            del self._tasks[flow.id]
        if task.cancelled():
            self._finish(flow, STATE_CANCELLED)
            return
        error = task.exception()
        if error is not None:
            logger.error(
                f"Device flow {flow.id} ({flow.purpose}) stopped unexpectedly: "
                f"{type(error).__name__}"
            )
            self._finish(flow, STATE_FAILED, ERROR_INTERNAL)

    # ------------------------------------------------------------------
    # Cancelling
    # ------------------------------------------------------------------

    async def cancel(self, flow_id: str) -> bool:
        """
        Cancel one pending flow (not one that is already writing its account).

        Args:
            flow_id: Flow id.

        Returns:
            True if the flow was pending and is now cancelled.
        """
        flow = self._flows.get(flow_id) if isinstance(flow_id, str) else None
        if flow is None or flow.state != STATE_PENDING or flow_id in self._finishing:
            return False
        self._finish(flow, STATE_CANCELLED)
        task = self._tasks.pop(flow_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def close(self) -> None:
        """
        Cancel every pending flow and wait for every poll task. Safe to call twice.

        Flows already writing their account are waited for, not cancelled.
        """
        self._closed = True
        tasks = list(self._tasks.values())
        for flow_id, task in list(self._tasks.items()):
            if flow_id in self._finishing:
                continue
            flow = self._flows.get(flow_id)
            if flow is not None:
                self._finish(flow, STATE_CANCELLED)
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
