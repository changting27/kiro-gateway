# -*- coding: utf-8 -*-

"""
Unit tests for device-code login: the AWS OIDC device-code client
(kiro.platform.oidc), the kiro-cli database writer (kiro.platform.kiro_cli_db)
and the device-flow manager (kiro.platform.device_auth).

The OIDC endpoint is a scripted fake ``post`` callable returning real
httpx.Response objects (the session-wide network block replaces
httpx.AsyncClient). A real AccountManager and registry run on tmp files with
account initialization and usage queries stubbed. Sleeps and the clock are
fake, so no test waits for real time.
"""

import asyncio
import contextlib
import dataclasses
import datetime
import gc
import json
import os
import sqlite3
import stat
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterator, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from loguru import logger

import kiro.account_manager as account_manager_module
from kiro.account_manager import AccountManager, _identity_key_for_path
from kiro.auth import AuthType, KiroAuthManager
from kiro.platform.accounts import read_registration_expiry
from kiro.platform.audit import list_audit
from kiro.platform.device_auth import (
    CLIENT_NAME,
    DEVICE_GRANT_TYPE,
    FINISHED_FLOW_TTL_SECONDS,
    MAX_PENDING_FLOWS,
    OIDC_SCOPES,
    SLOW_DOWN_STEP_SECONDS,
    AuthorizationPending,
    ClientRegistration,
    DeviceAuthError,
    DeviceAuthorization,
    DeviceFlow,
    DeviceFlowManager,
    OidcClient,
    SlowDown,
    TokenSet,
    write_kiro_cli_db,
)
from kiro.platform.errors import AccountAlreadyInPoolError, PlatformInputError
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStoreError
from kiro.usage_limits import UsageLimitsError

START = 1796342400.0  # 2026-12-04 00:00 UTC
REGISTRATION_EXPIRY = 1803859200  # 2027-03-01 00:00 UTC
REGION = "us-east-1"
START_URL = "https://example-org.awsapps.com/start"
PROFILE_ARN = "arn:aws:codewhisperer:us-east-1:111122223333:profile/EXAMPLE"
CLIENT_ID = "client-EXAMPLE"
CLIENT_SECRET = "client-secret-EXAMPLE-0001"
DEVICE_CODE = "device-code-EXAMPLE-0001"
USER_CODE = "ABCD-EFGH"
VERIFICATION_URI = "https://device.sso.us-east-1.amazonaws.com/"
VERIFICATION_URI_COMPLETE = f"{VERIFICATION_URI}?user_code={USER_CODE}"
ACCESS_TOKEN = "access-token-EXAMPLE-0001"
REFRESH_TOKEN = "refresh-token-EXAMPLE-0001"
DEVICE_EXPIRES_IN = 600
TOKEN_EXPIRES_IN = 3600
PUBLIC_KEYS = {
    "id", "state", "user_code", "verification_uri", "verification_uri_complete",
    "expires_at", "error",
}


def _response(url: str, status: int, payload: Any = None, *, content: Optional[bytes] = None) -> httpx.Response:
    """
    Build a real httpx.Response for a POST to ``url``.

    Args:
        url: Request URL.
        status: HTTP status.
        payload: JSON body (ignored when ``content`` is given).
        content: Raw body bytes.

    Returns:
        The response.
    """
    request = httpx.Request("POST", url)
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    return httpx.Response(status, json=payload, request=request)


class _Clock:
    """A settable time source."""

    def __init__(self, now: float) -> None:
        """
        Args:
            now: Initial Unix time.
        """
        self.now = now

    def __call__(self) -> float:
        """
        Returns:
            The current fake time.
        """
        return self.now


class _Sleeper:
    """Fake asyncio.sleep: records each delay and advances the clock by it."""

    def __init__(self, clock: _Clock) -> None:
        """
        Args:
            clock: Clock advanced by every sleep.
        """
        self.clock = clock
        self.delays: List[float] = []

    async def __call__(self, delay: float) -> None:
        """
        Args:
            delay: Requested delay in seconds.
        """
        self.delays.append(delay)
        self.clock.now += delay
        await asyncio.sleep(0)


async def _sleep_forever(delay: float) -> None:
    """
    A sleep that only ends by cancellation (for pending-flow tests).

    Args:
        delay: Ignored.
    """
    await asyncio.get_running_loop().create_future()


class _FakeOidc:
    """
    A scripted AWS OIDC endpoint behind the injected ``post`` callable.

    ``token_script`` lists what each CreateToken call returns: "pending",
    "slow_down", "success", "network", "server_error", or any other string,
    which is returned as a 400 with that OIDC ``error``. When the script is
    used up, CreateToken keeps answering "pending".
    """

    def __init__(self, token_script: Optional[List[str]] = None, *, clock: Optional[_Clock] = None) -> None:
        """
        Args:
            token_script: CreateToken outcomes, in order.
            clock: Clock read at each CreateToken call (for expiry tests).
        """
        self.token_script = list(token_script or [])
        self.clock = clock
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.timeouts: List[float] = []
        self.token_times: List[float] = []
        self.logins = 0
        self.register_payload: Dict[str, Any] = {
            "clientId": CLIENT_ID,
            "clientSecret": CLIENT_SECRET,
            "clientSecretExpiresAt": REGISTRATION_EXPIRY,
        }
        self.device_payload: Dict[str, Any] = {
            "deviceCode": DEVICE_CODE,
            "userCode": USER_CODE,
            "verificationUri": VERIFICATION_URI,
            "verificationUriComplete": VERIFICATION_URI_COMPLETE,
            "expiresIn": DEVICE_EXPIRES_IN,
            "interval": 5,
        }

    def urls(self, suffix: str) -> List[str]:
        """
        Args:
            suffix: Endpoint path, e.g. "/token".

        Returns:
            The URLs called that end with ``suffix``.
        """
        return [url for url, _ in self.calls if url.endswith(suffix)]

    async def post(self, url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
        """
        The injected PostJson callable.

        Args:
            url: Endpoint URL.
            body: JSON body.
            timeout: HTTP timeout in seconds (recorded).

        Returns:
            The scripted response.

        Raises:
            httpx.ConnectError: For a scripted "network" outcome.
        """
        self.calls.append((url, dict(body)))
        self.timeouts.append(timeout)
        await asyncio.sleep(0)  # yield like a real request, so concurrent starts interleave
        if url.endswith("/client/register"):
            return _response(url, 200, self.register_payload)
        if url.endswith("/device_authorization"):
            return _response(url, 200, self.device_payload)
        if self.clock is not None:
            self.token_times.append(self.clock())
        step = self.token_script.pop(0) if self.token_script else "pending"
        if step == "pending":
            return _response(url, 400, {"error": "authorization_pending"})
        if step == "slow_down":
            return _response(url, 400, {"error": "slow_down"})
        if step == "network":
            raise httpx.ConnectError("connection failed (test)", request=httpx.Request("POST", url))
        if step == "server_error":
            return _response(url, 503, content=b"unavailable")
        if step == "success":
            self.logins += 1
            return _response(url, 200, {
                "accessToken": f"{ACCESS_TOKEN}-{self.logins}",
                "refreshToken": f"{REFRESH_TOKEN}-{self.logins}",
                "expiresIn": TOKEN_EXPIRES_IN,
                "tokenType": "Bearer",
            })
        return _response(url, 400, {"error": step, "error_description": "scripted (test)"})


def _registration() -> ClientRegistration:
    """A fictional client registration."""
    return ClientRegistration(
        client_id=CLIENT_ID, client_secret=CLIENT_SECRET, expires_at=float(REGISTRATION_EXPIRY)
    )


def _tokens(refresh_token: str = REFRESH_TOKEN, access_token: str = ACCESS_TOKEN) -> TokenSet:
    """A fictional token set."""
    return TokenSet(access_token=access_token, refresh_token=refresh_token, expires_at=START + TOKEN_EXPIRES_IN)


def _write_db(path: Path, refresh_token: str = REFRESH_TOKEN, access_token: str = ACCESS_TOKEN) -> None:
    """Write a kiro-cli database with the fictional registration and tokens."""
    write_kiro_cli_db(
        path, registration=_registration(), tokens=_tokens(refresh_token, access_token),
        region=REGION, start_url=START_URL, profile_arn=PROFILE_ARN,
    )


@contextlib.contextmanager
def _capture_logs() -> Iterator[List[Tuple[str, str]]]:
    """Capture loguru records as (level, message)."""
    records: List[Tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


def _client(fake: _FakeOidc, clock: Optional[_Clock] = None) -> OidcClient:
    """An OidcClient on the fake endpoint."""
    return OidcClient(REGION, post=fake.post, clock=clock or _Clock(START))


def _token_outcome(
    status: int, payload: Any = None, content: Optional[bytes] = None
) -> Callable[[str, Dict[str, Any]], Awaitable[httpx.Response]]:
    """A post callable that answers every call with one response."""

    async def post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
        return _response(url, status, payload, content=content)

    return post


async def _transport_error(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
    """A post callable whose connection always fails."""
    raise httpx.ReadError("connection reset (test)", request=httpx.Request("POST", url))


class TestOidcClient:
    """OidcClient: request bodies, response parsing and error mapping."""

    @pytest.mark.asyncio
    async def test_register_sends_scopes_and_parses_expiry(self) -> None:
        """
        What it does: RegisterClient goes to /client/register with the public-client body.
        Purpose: the scopes are the spec's three; the expiry is clientSecretExpiresAt as given.
        """
        fake = _FakeOidc()

        registration = await _client(fake).register_client()

        ((url, body),) = fake.calls
        assert url == f"https://oidc.{REGION}.amazonaws.com/client/register"
        assert body == {
            "clientName": CLIENT_NAME,
            "clientType": "public",
            "scopes": ["codewhisperer:completions", "codewhisperer:analysis", "codewhisperer:conversations"],
        }
        assert list(OIDC_SCOPES) == body["scopes"]
        assert (registration.client_id, registration.client_secret) == (CLIENT_ID, CLIENT_SECRET)
        assert registration.expires_at == REGISTRATION_EXPIRY

    @pytest.mark.asyncio
    async def test_device_authorization_fields(self) -> None:
        """
        What it does: StartDeviceAuthorization sends the client and start URL and parses the answer.
        Purpose: a missing verificationUriComplete gives None and a missing interval gives 5.
        """
        fake = _FakeOidc()
        clock = _Clock(START)
        client = _client(fake, clock)

        full = await client.start_device_authorization(_registration(), START_URL)
        del fake.device_payload["verificationUriComplete"]
        del fake.device_payload["interval"]
        fake.device_payload["expiresIn"] = 900.5
        bare = await client.start_device_authorization(_registration(), START_URL)

        url, body = fake.calls[0]
        assert url == f"https://oidc.{REGION}.amazonaws.com/device_authorization"
        assert body == {"clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET, "startUrl": START_URL}
        assert (full.device_code, full.user_code) == (DEVICE_CODE, USER_CODE)
        assert full.verification_uri == VERIFICATION_URI
        assert full.verification_uri_complete == VERIFICATION_URI_COMPLETE
        assert (full.expires_at, full.interval) == (START + DEVICE_EXPIRES_IN, 5)
        assert (bare.verification_uri_complete, bare.interval, bare.expires_at) == (None, 5, START + 900.5)

    @pytest.mark.asyncio
    async def test_create_token_success(self) -> None:
        """What it does: CreateToken sends the device grant and computes expires_at from expiresIn."""
        fake = _FakeOidc(["success"])
        clock = _Clock(START)

        tokens = await _client(fake, clock).create_token(_registration(), DEVICE_CODE)

        ((url, body),) = fake.calls
        assert url == f"https://oidc.{REGION}.amazonaws.com/token"
        assert body == {
            "clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET,
            "grantType": DEVICE_GRANT_TYPE, "deviceCode": DEVICE_CODE,
        }
        assert DEVICE_GRANT_TYPE == "urn:ietf:params:oauth:grant-type:device_code"
        assert (tokens.access_token, tokens.refresh_token) == (f"{ACCESS_TOKEN}-1", f"{REFRESH_TOKEN}-1")
        assert tokens.expires_at == START + TOKEN_EXPIRES_IN

    @pytest.mark.parametrize(
        ("remaining", "timeout"),
        [(600.0, 30), (30.0, 30), (12.5, 12.5), (1.0, 1), (0.25, 1), (-5.0, 1)],
        ids=["far", "at-cap", "fraction", "one", "under-one", "past"],
    )
    @pytest.mark.asyncio
    async def test_create_token_timeout_ends_at_expiry(self, remaining, timeout) -> None:
        """
        What it does: CreateToken with the device code's expires_at ``remaining`` seconds away.
        Purpose: the HTTP timeout (applied by httpx to each phase of the call) is
        min(30, max(1, expires_at - now)); RegisterClient and StartDeviceAuthorization keep 30.
        """
        fake = _FakeOidc(["success"])
        client = _client(fake, _Clock(START))

        registration = await client.register_client()
        await client.start_device_authorization(registration, START_URL)
        await client.create_token(registration, DEVICE_CODE, expires_at=START + remaining)

        assert fake.timeouts == [30, 30, timeout]

    @pytest.mark.parametrize(
        ("remaining", "bound"), [(0.1, 0.1), (-5.0, 0.05)], ids=["before-expiry", "past-expiry"]
    )
    @pytest.mark.asyncio
    async def test_create_token_whole_call_ends_at_expiry(self, remaining, bound) -> None:
        """
        What it does: CreateToken whose answer never arrives, with the device code's expires_at
        ``remaining`` (fake) seconds away; the 1-second floor is lowered to 0.05 s.
        Purpose: the whole call is bounded by max(floor, expires_at - now), not only each HTTP
        phase: it ends with a network DeviceAuthError within the bound and cancels the post.
        """
        cancelled = asyncio.Event()

        async def hanging_post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

        client = OidcClient(REGION, post=hanging_post, clock=_Clock(START))
        loop = asyncio.get_running_loop()

        with patch("kiro.platform.oidc._MIN_TOKEN_TIMEOUT_SECONDS", 0.05):
            started = loop.time()
            with pytest.raises(DeviceAuthError) as caught:
                await asyncio.wait_for(  # a safety net, so a missing bound fails instead of hanging
                    client.create_token(_registration(), DEVICE_CODE, expires_at=START + remaining),
                    5.0,
                )
            elapsed = loop.time() - started

        assert caught.value.code == "network"
        assert "CreateToken" in str(caught.value)
        assert cancelled.is_set()
        assert bound * 0.9 <= elapsed < bound + 0.5

    @pytest.mark.asyncio
    async def test_create_token_without_expiry_has_no_whole_call_bound(self) -> None:
        """
        What it does: CreateToken without expires_at whose answer comes after 0.2 s, with the
        1-second floor lowered to 0.05 s.
        Purpose: only a call given the device code's expiry gets the whole-call bound.
        """
        fake = _FakeOidc(["success"])

        async def slow_post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            await asyncio.sleep(0.2)
            return await fake.post(url, body, timeout)

        client = OidcClient(REGION, post=slow_post, clock=_Clock(START))

        with patch("kiro.platform.oidc._MIN_TOKEN_TIMEOUT_SECONDS", 0.05):
            tokens = await client.create_token(_registration(), DEVICE_CODE)

        assert tokens.refresh_token == f"{REFRESH_TOKEN}-1"
        assert fake.timeouts == [30]

    @pytest.mark.parametrize(
        ("post", "expected", "code"),
        [
            (_token_outcome(400, {"error": "authorization_pending"}), AuthorizationPending, None),
            (_token_outcome(400, {"error": "slow_down"}), SlowDown, None),
            (_token_outcome(400, {"error": "access_denied"}), DeviceAuthError, "access_denied"),
            (_token_outcome(400, {"error": "expired_token"}), DeviceAuthError, "expired_token"),
            (_token_outcome(400, {"error": "invalid_grant"}), DeviceAuthError, "invalid_grant"),
            (_token_outcome(500, {"error": "internal"}), DeviceAuthError, "server_error"),
            (_token_outcome(503, content=b"<html>busy</html>"), DeviceAuthError, "server_error"),
            (_token_outcome(200, content=b"not json"), DeviceAuthError, "invalid_response"),
            (_token_outcome(200, {"accessToken": ACCESS_TOKEN}), DeviceAuthError, "invalid_response"),
            (_token_outcome(200, [ACCESS_TOKEN]), DeviceAuthError, "invalid_response"),
            (_token_outcome(400, {"no_error": True}), DeviceAuthError, "invalid_response"),
            (_token_outcome(400, {"error": "bad code <script>"}), DeviceAuthError, "invalid_response"),
            (_transport_error, DeviceAuthError, "network"),
        ],
        ids=[
            "pending", "slow-down", "denied", "expired", "other-error", "5xx-json", "5xx-html",
            "not-json", "missing-fields", "not-object", "400-no-error", "400-odd-error", "transport",
        ],
    )
    @pytest.mark.asyncio
    async def test_create_token_error_mapping(self, post, expected, code) -> None:
        """
        What it does: maps every CreateToken failure to its exception.
        Purpose: pending and slow_down drive the poll loop; everything else carries a code.
        """
        client = OidcClient(REGION, post=post, clock=_Clock(START))

        with pytest.raises(expected) as caught:
            await client.create_token(_registration(), DEVICE_CODE)

        if code is not None:
            assert caught.value.code == code

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("clientSecretExpiresAt", None),
            ("clientSecretExpiresAt", True),
            ("clientSecretExpiresAt", -1),
            ("clientSecretExpiresAt", "1803859200"),
            ("clientSecretExpiresAt", 1e300),
            ("clientId", ""),
            ("clientSecret", 5),
        ],
        ids=[
            "expiry-missing", "expiry-bool", "expiry-negative", "expiry-text", "expiry-huge",
            "id-empty", "secret-number",
        ],
    )
    @pytest.mark.asyncio
    async def test_register_rejects_bad_fields(self, field, value) -> None:
        """What it does: a missing, bool, negative, textual or out-of-range field is invalid_response."""
        fake = _FakeOidc()
        if value is None:
            del fake.register_payload[field]
        else:
            fake.register_payload[field] = value

        with pytest.raises(DeviceAuthError) as caught:
            await _client(fake).register_client()

        assert caught.value.code == "invalid_response"

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("expiresIn", None), ("expiresIn", False), ("expiresIn", -5),
            ("interval", 0), ("interval", True), ("interval", "5"),
            ("deviceCode", None), ("userCode", ""), ("verificationUri", "javascript:alert(1)"),
        ],
        ids=[
            "expires-missing", "expires-bool", "expires-negative", "interval-zero", "interval-bool",
            "interval-text", "device-code-missing", "user-code-empty", "uri-not-https",
        ],
    )
    @pytest.mark.asyncio
    async def test_device_authorization_rejects_bad_fields(self, field, value) -> None:
        """What it does: bad device-authorization fields are invalid_response, not a broken flow."""
        fake = _FakeOidc()
        if value is None:
            del fake.device_payload[field]
        else:
            fake.device_payload[field] = value

        with pytest.raises(DeviceAuthError) as caught:
            await _client(fake).start_device_authorization(_registration(), START_URL)

        assert caught.value.code == "invalid_response"

    @pytest.mark.asyncio
    async def test_non_https_complete_uri_is_dropped(self) -> None:
        """What it does: a verificationUriComplete that is not https is ignored (the UI shows it as a link)."""
        fake = _FakeOidc()
        fake.device_payload["verificationUriComplete"] = "http://device.example.com/?user_code=X"

        authorization = await _client(fake).start_device_authorization(_registration(), START_URL)

        assert authorization.verification_uri_complete is None

    @pytest.mark.parametrize("operation", ["register", "authorize"])
    @pytest.mark.asyncio
    async def test_register_and_authorize_error_mapping(self, operation) -> None:
        """What it does: the first two calls map 4xx errors, 5xx and transport errors like CreateToken."""
        cases = [
            (_token_outcome(400, {"error": "invalid_request"}), "invalid_request"),
            (_token_outcome(400, {"error": "authorization_pending"}), "authorization_pending"),
            (_token_outcome(502, content=b"bad gateway"), "server_error"),
            (_token_outcome(200, content=b"{"), "invalid_response"),
            (_transport_error, "network"),
        ]
        for post, code in cases:
            client = OidcClient(REGION, post=post, clock=_Clock(START))
            with pytest.raises(DeviceAuthError) as caught:
                if operation == "register":
                    await client.register_client()
                else:
                    await client.start_device_authorization(_registration(), START_URL)
            assert caught.value.code == code

    @pytest.mark.parametrize(
        "error_type",
        [httpx.DecodingError, httpx.TooManyRedirects, httpx.UnsupportedProtocol, httpx.ReadTimeout],
        ids=["decoding", "redirects", "protocol", "read-timeout"],
    )
    @pytest.mark.parametrize("operation", ["register", "authorize", "token"])
    @pytest.mark.asyncio
    async def test_every_request_error_maps_to_network(self, operation, error_type) -> None:
        """
        What it does: the post raises an httpx.RequestError that is not a TransportError
        (decoding, redirects) or one that is (protocol, read timeout).
        Purpose: every request failure is code network, named by its type only, so none
        escapes as a crash of start() or of the poll task.
        """

        async def post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            raise error_type(f"failed {DEVICE_CODE} (test)", request=httpx.Request("POST", url))

        client = OidcClient(REGION, post=post, clock=_Clock(START))
        calls = {
            "register": client.register_client,
            "authorize": lambda: client.start_device_authorization(_registration(), START_URL),
            "token": lambda: client.create_token(_registration(), DEVICE_CODE),
        }

        with pytest.raises(DeviceAuthError) as caught:
            await calls[operation]()

        assert caught.value.code == "network"
        assert error_type.__name__ in str(caught.value)
        assert DEVICE_CODE not in str(caught.value)

    @pytest.mark.asyncio
    async def test_errors_and_reprs_hide_secrets(self) -> None:
        """
        What it does: renders every error and dataclass with str() and repr().
        Purpose: no client secret, device code, access token or refresh token leaks
        into a log line, an exception message or a debugger view.
        """
        secrets_ = [CLIENT_SECRET, DEVICE_CODE, ACCESS_TOKEN, REFRESH_TOKEN]
        echo = {"error": "access_denied", "error_description": f"{CLIENT_SECRET} {DEVICE_CODE} {REFRESH_TOKEN}"}
        errors: List[BaseException] = []
        for post in (
            _token_outcome(400, echo),
            _token_outcome(400, {"error": "authorization_pending", "error_description": DEVICE_CODE}),
            _token_outcome(400, {"error": "slow_down", "error_description": DEVICE_CODE}),
            _token_outcome(500, content=f"{CLIENT_SECRET}{DEVICE_CODE}".encode()),
            _token_outcome(200, content=f"{{{ACCESS_TOKEN}".encode()),
            _token_outcome(200, {"accessToken": ACCESS_TOKEN, "expiresIn": 1}),
        ):
            client = OidcClient(REGION, post=post, clock=_Clock(START))
            for call in (
                client.register_client(),
                client.start_device_authorization(_registration(), START_URL),
                client.create_token(_registration(), DEVICE_CODE),
            ):
                try:
                    await call
                except (DeviceAuthError, AuthorizationPending, SlowDown) as e:
                    errors.append(e)

        flow = DeviceFlow(
            id="flow-1", purpose="admin_add", actor="admin", owner_member_id=None, account_id=None,
            name=None, user_code=USER_CODE, verification_uri=VERIFICATION_URI,
            verification_uri_complete=VERIFICATION_URI_COMPLETE, expires_at=START + 600, interval=5,
            _invite_token="invite-token-EXAMPLE", _device_code=DEVICE_CODE,
        )
        objects: List[Any] = [
            *errors, _registration(), _tokens(),
            DeviceAuthorization(
                DEVICE_CODE, USER_CODE, VERIFICATION_URI, VERIFICATION_URI_COMPLETE, START + 600, 5
            ),
            flow,
        ]
        assert len(errors) == 18
        for obj in objects:
            for text in (str(obj), repr(obj)):
                for secret in [*secrets_, CLIENT_ID, USER_CODE, "invite-token-EXAMPLE"]:
                    assert secret not in text, f"{type(obj).__name__} leaks a secret: {text}"
        public = json.dumps(flow.public_dict())
        for secret in [*secrets_, CLIENT_ID, "invite-token-EXAMPLE"]:
            assert secret not in public


class TestKiroCliDb:
    """write_kiro_cli_db(): the file KiroAuthManager and the account pool read."""

    def test_written_db_loads_in_auth_manager(self, tmp_path) -> None:
        """
        What it does: writes a database and loads it with KiroAuthManager(sqlite_db=...).
        Purpose: the layout matches what kiro-cli writes and the gateway reads.
        """
        path = tmp_path / "accounts" / "a1" / "data.sqlite3"

        _write_db(path)
        auth = KiroAuthManager(sqlite_db=str(path))

        assert auth._refresh_token == REFRESH_TOKEN
        assert auth._access_token == ACCESS_TOKEN
        assert (auth._client_id, auth._client_secret) == (CLIENT_ID, CLIENT_SECRET)
        assert auth.auth_type == AuthType.AWS_SSO_OIDC
        assert auth._sso_region == REGION
        assert auth.profile_arn == PROFILE_ARN
        assert auth._scopes == list(OIDC_SCOPES)
        assert auth._expires_at == datetime.datetime.fromtimestamp(START + TOKEN_EXPIRES_IN, datetime.timezone.utc)
        assert _identity_key_for_path(path, "sqlite") is not None

    def test_written_rows_match_the_kiro_cli_layout(self, tmp_path) -> None:
        """What it does: checks the stored JSON field by field (snake_case, ...Z timestamps)."""
        path = tmp_path / "data.sqlite3"

        _write_db(path)

        conn = sqlite3.connect(str(path))
        try:
            kv = dict(conn.execute("SELECT key, value FROM auth_kv"))
            state = dict(conn.execute("SELECT key, value FROM state"))
        finally:
            conn.close()
        assert json.loads(kv["kirocli:odic:token"]) == {
            "access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN,
            "expires_at": "2026-12-04T01:00:00Z", "region": REGION, "start_url": START_URL,
            "oauth_flow": "DeviceCode", "scopes": list(OIDC_SCOPES),
        }
        assert json.loads(kv["kirocli:odic:device-registration"]) == {
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
            "client_secret_expires_at": "2027-03-01T00:00:00Z", "region": REGION,
            "oauth_flow": "DeviceCode", "scopes": list(OIDC_SCOPES),
        }
        assert json.loads(state["api.codewhisperer.profile"]) == {"arn": PROFILE_ARN}
        assert set(kv) == {"kirocli:odic:token", "kirocli:odic:device-registration"}

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_written_db_is_private(self, tmp_path) -> None:
        """What it does: the new directory is 0700 and the file 0600, whatever the umask."""
        path = tmp_path / "accounts" / "a1" / "data.sqlite3"
        old_umask = os.umask(0o022)
        try:
            _write_db(path)
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_rewrite_replaces_tokens_and_leaves_no_temp_files(self, tmp_path) -> None:
        """
        What it does: writes twice to one path.
        Purpose: the second login's tokens replace the first (no merge with old rows),
        and no temp file is left in the directory.
        """
        path = tmp_path / "a1" / "data.sqlite3"
        _write_db(path, "refresh-old", "access-old")

        _write_db(path, "refresh-new", "access-new")

        auth = KiroAuthManager(sqlite_db=str(path))
        assert (auth._refresh_token, auth._access_token) == ("refresh-new", "access-new")
        assert sorted(p.name for p in path.parent.iterdir()) == ["data.sqlite3"]

    def test_failed_write_removes_temp_file_and_keeps_old_db(self, tmp_path) -> None:
        """What it does: a failing os.replace leaves the old file intact and no temp file behind."""
        path = tmp_path / "a1" / "data.sqlite3"
        _write_db(path, "refresh-old")

        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=OSError(28, "No space left")):
            with pytest.raises(OSError):
                _write_db(path, "refresh-new")

        assert sorted(p.name for p in path.parent.iterdir()) == ["data.sqlite3"]
        assert KiroAuthManager(sqlite_db=str(path))._refresh_token == "refresh-old"

    def test_registration_expiry_round_trip(self, tmp_path) -> None:
        """
        What it does: read_registration_expiry (Task 5) reads back the written expiry.
        Purpose: whole seconds round-trip exactly; a fraction is dropped (the format has none).
        """
        whole = tmp_path / "whole.sqlite3"
        fraction = tmp_path / "fraction.sqlite3"

        _write_db(whole)
        write_kiro_cli_db(
            fraction, registration=ClientRegistration(CLIENT_ID, CLIENT_SECRET, REGISTRATION_EXPIRY + 0.75),
            tokens=_tokens(), region=REGION, start_url=START_URL, profile_arn=PROFILE_ARN,
        )

        assert read_registration_expiry(whole) == _registration().expires_at
        assert read_registration_expiry(fraction) == REGISTRATION_EXPIRY


# ---------------------------------------------------------------------------
# Device flows
# ---------------------------------------------------------------------------


class _HookedSleeper(_Sleeper):
    """A _Sleeper that runs a coroutine before sleep number ``index`` (0-based)."""

    def __init__(self, clock: _Clock, hooks: Dict[int, Callable[[], Awaitable[Any]]]) -> None:
        """
        Args:
            clock: Clock advanced by every sleep.
            hooks: Sleep index -> coroutine function to await first.
        """
        super().__init__(clock)
        self.hooks = hooks

    async def __call__(self, delay: float) -> None:
        """
        Args:
            delay: Requested delay in seconds.
        """
        hook = self.hooks.get(len(self.delays))
        if hook is not None:
            await hook()
        await super().__call__(delay)


class _Network:
    """Stubbed account initialization and usage queries for one manager."""

    def __init__(self, manager: AccountManager) -> None:
        """
        Args:
            manager: The manager whose network calls are stubbed.
        """
        self.manager = manager
        self.inits: List[str] = []
        # When True, initialize() builds a real KiroAuthManager from the account's file
        self.real_auth = False

    async def initialize(self, account_id: str) -> bool:
        """Stand-in for AccountManager._initialize_account."""
        self.inits.append(account_id)
        if self.real_auth:
            auth_manager = KiroAuthManager(sqlite_db=account_id)
        else:
            auth_manager = MagicMock()
            # A real KiroAuthManager's refresh lock (MagicMock's own _lock is a thread RLock)
            auth_manager._lock = asyncio.Lock()
        self.manager.get_account(account_id).auth_manager = auth_manager
        return True

    async def fetch(self, auth_manager: Any) -> Any:
        """Stand-in for fetch_usage_limits."""
        raise UsageLimitsError("usage query failed (test)")


class _FlowEnv:
    """A runtime with an attached (empty) pool, a fake OIDC endpoint and fake time."""

    def __init__(
        self,
        runtime: PlatformRuntime,
        manager: AccountManager,
        network: _Network,
        clock: _Clock,
        tmp_path: Path,
    ) -> None:
        """
        Args:
            runtime: Runtime after attach_pool().
            manager: The account pool.
            network: Network stubs of the pool.
            clock: Fake clock shared by everything.
            tmp_path: Per-test directory.
        """
        self.runtime = runtime
        self.registry = runtime.registry
        self.manager = manager
        self.network = network
        self.clock = clock
        self.tmp_path = tmp_path
        self.sleeper = _Sleeper(clock)
        self.fake = _FakeOidc(clock=clock)
        self.accounts_dir = runtime.settings.data_dir / "accounts"
        self.regions: List[str] = []
        self.created: List[DeviceFlowManager] = []

    def flows(
        self,
        *,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
        settings: Optional[PlatformSettings] = None,
    ) -> DeviceFlowManager:
        """A DeviceFlowManager on the fake endpoint (closed by the fixture)."""

        def factory(region: str) -> OidcClient:
            self.regions.append(region)
            return OidcClient(region, post=self.fake.post, clock=self.clock)

        manager = DeviceFlowManager(
            settings or self.runtime.settings, self.registry, self.runtime.invites,
            oidc_factory=factory, clock=self.clock, sleep=sleep or self.sleeper,
        )
        self.created.append(manager)
        return manager

    async def member(self, name: str) -> int:
        """Create a member and return its id."""
        member = await self.runtime.members.create_member(
            name, allowance_credits=0.0, concurrency=3, actor="admin"
        )
        return member.id

    async def actions(self, action: str) -> int:
        """Count audit rows with one action."""
        return sum(1 for event in await list_audit(self.runtime.store, limit=1000) if event.action == action)

    def account_dirs(self) -> List[Path]:
        """Directories under <data_dir>/accounts/ (none when it does not exist)."""
        if not self.accounts_dir.exists():
            return []
        return sorted(self.accounts_dir.iterdir())


@pytest_asyncio.fixture
async def flow_env(tmp_path: Path) -> AsyncIterator[_FlowEnv]:
    """
    A _FlowEnv on an empty pool and a runtime under tmp_path.

    Args:
        tmp_path: The test's directory.

    Yields:
        The _FlowEnv; every DeviceFlowManager it made and the runtime are closed
        afterwards.
    """
    clock = _Clock(START)
    credentials = tmp_path / "credentials.json"
    credentials.write_text("[]")
    manager = AccountManager(str(credentials), str(tmp_path / "state.json"))
    await manager.load_credentials()
    runtime = await PlatformRuntime.create(PlatformSettings.for_tests(tmp_path / "platform"), clock)
    try:
        await runtime.attach_pool(manager)
        network = _Network(manager)
        with patch.object(manager, "_initialize_account", side_effect=network.initialize), \
                patch("kiro.account_manager.fetch_usage_limits", side_effect=network.fetch):
            env = _FlowEnv(runtime, manager, network, clock, tmp_path)
            try:
                yield env
            finally:
                for flows in env.created:
                    await flows.close()
    finally:
        await runtime.close()


async def _settle(flows: DeviceFlowManager, flow: DeviceFlow) -> DeviceFlow:
    """
    Wait until a flow's poll task has finished.

    Args:
        flows: The manager running the flow.
        flow: The flow.

    Returns:
        The flow, in its final state.
    """
    task = flows._tasks.get(flow.id)
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), 5.0)
    return flow


def _flow_secrets(invite_token: str = "") -> List[str]:
    """Values that must never appear in logs or public views."""
    values = [CLIENT_ID, CLIENT_SECRET, DEVICE_CODE, ACCESS_TOKEN, REFRESH_TOKEN, USER_CODE]
    return values + ([invite_token] if invite_token else [])


class TestDeviceFlows:
    """DeviceFlowManager: start rules, the poll loop and what success writes."""

    @pytest.mark.asyncio
    async def test_admin_flow_success_adds_gateway_account(self, flow_env) -> None:
        """
        What it does: pending, pending, then success on CreateToken.
        Purpose: one admin_login, gateway-owned account under <data_dir>/accounts/ with the
        registration expiry as reauth_due_at, one account.add audit row, and logs that name
        the flow but never a code, token or client value.
        """
        env = flow_env
        env.fake.token_script = ["pending", "pending", "success"]
        flows = env.flows()

        with _capture_logs() as logs:
            flow = await flows.start(purpose="admin_add", actor="admin", name="Team A")
            assert flow.state == "pending"
            await _settle(flows, flow)

        assert (flow.state, flow.error, flow.finished_at) == ("succeeded", None, START + 15)
        assert env.sleeper.delays == [5, 5, 5]
        assert env.regions == [REGION]
        assert len(env.fake.urls("/client/register")) == 1
        assert env.fake.urls("/device_authorization") == [
            f"https://oidc.{REGION}.amazonaws.com/device_authorization"
        ]
        (record,) = env.registry.list_records()
        assert flow.result_account_id == record.id
        assert (record.source, record.gateway_owned, record.name) == ("admin_login", True, "Team A")
        assert record.owner_member_id is None
        assert record.reauth_due_at == REGISTRATION_EXPIRY
        db_path = Path(record.db_path)
        assert db_path.name == "data.sqlite3"
        assert db_path.parent.parent == env.accounts_dir.resolve()
        assert len(db_path.parent.name) == 32
        assert KiroAuthManager(sqlite_db=str(db_path))._refresh_token == f"{REFRESH_TOKEN}-1"
        assert env.manager.account_ids() == [record.pool_id]
        assert env.network.inits == [record.pool_id]
        assert await env.actions("account.add") == 1
        assert any(flow.id in message and "succeeded" in message for _, message in logs)
        for _, message in logs:
            for secret in _flow_secrets():
                assert secret not in message, message

    @pytest.mark.asyncio
    async def test_owner_join_consumes_invite_and_sets_owner(self, flow_env) -> None:
        """
        What it does: an owner joins with an account invite.
        Purpose: the invite stays usable while the login is pending and is used up on
        success; the account is owner_login, owned by the member, audited as account.join.
        """
        env = flow_env
        owner = await env.member("Owner")
        token = (await env.runtime.invites.create("account", owner, actor="admin")).token
        seen: List[bool] = []

        async def check_invite() -> None:
            seen.append(await env.runtime.invites.peek(token, "account") is not None)

        env.fake.token_script = ["pending", "success"]
        flows = env.flows(sleep=_HookedSleeper(env.clock, {1: check_invite}))

        with _capture_logs() as logs:
            flow = await flows.start(
                purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
            )
            await _settle(flows, flow)

        assert flow.state == "succeeded"
        assert seen == [True]
        assert await env.runtime.invites.peek(token, "account") is None
        (record,) = env.registry.list_records()
        assert (record.source, record.owner_member_id, record.gateway_owned) == ("owner_login", owner, True)
        assert await env.actions("account.join") == 1
        assert await env.actions("account.add") == 0
        assert all(token not in message for _, message in logs)

    @pytest.mark.asyncio
    async def test_owner_join_with_used_invite_fails_and_cleans_up(self, flow_env) -> None:
        """
        What it does: the invite is used elsewhere while the login is pending.
        Purpose: the flow fails with invite_used, the written directory is deleted and
        nothing joins the pool.
        """
        env = flow_env
        owner = await env.member("Owner")
        token = (await env.runtime.invites.create("account", owner, actor="admin")).token

        async def use_invite() -> None:
            assert await env.runtime.invites.consume(token, "account") is not None

        env.fake.token_script = ["pending", "success"]
        flows = env.flows(sleep=_HookedSleeper(env.clock, {1: use_invite}))

        flow = await flows.start(
            purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
        )
        await _settle(flows, flow)

        assert (flow.state, flow.error, flow.result_account_id) == ("failed", "invite_used", None)
        assert env.fake.logins == 1
        assert env.account_dirs() == []
        assert env.registry.list_records() == []
        assert env.manager.account_ids() == []

    @pytest.mark.asyncio
    async def test_owner_join_start_checks_the_invite(self, flow_env) -> None:
        """
        What it does: starts owner joins with a bad token, another member's invite and no token.
        Purpose: each is refused before any AWS call, and no message contains the token.
        """
        env = flow_env
        owner, other = await env.member("Owner"), await env.member("Other")
        other_token = (await env.runtime.invites.create("account", other, actor="admin")).token
        member_token = (await env.runtime.invites.create("member", owner, actor="admin")).token
        flows = env.flows(sleep=_sleep_forever)

        for token in ("not-a-real-token", member_token, None, other_token):
            with pytest.raises(PlatformInputError) as caught:
                await flows.start(
                    purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
                )
            if token is not None:
                assert token not in str(caught.value)
            if token != other_token:
                assert str(caught.value) == "invite_invalid"

        assert env.fake.calls == []
        assert await env.runtime.invites.peek(other_token, "account") is not None

    @pytest.mark.asyncio
    async def test_slow_down_increases_interval(self, flow_env) -> None:
        """
        What it does: slow_down, pending, then success.
        Purpose: slow_down adds SLOW_DOWN_STEP_SECONDS to the interval for every later poll.
        """
        env = flow_env
        env.fake.token_script = ["slow_down", "pending", "success"]
        flows = env.flows()

        flow = await flows.start(purpose="admin_add", actor="admin")
        await _settle(flows, flow)

        assert SLOW_DOWN_STEP_SECONDS == 5
        assert env.sleeper.delays == [5, 10, 10]
        assert (flow.state, flow.interval) == ("succeeded", 10)

    @pytest.mark.asyncio
    async def test_access_denied_fails_without_writing(self, flow_env) -> None:
        """What it does: the user denies the sign-in; the flow fails and nothing is written."""
        env = flow_env
        env.fake.token_script = ["pending", "access_denied"]
        flows = env.flows()

        flow = await flows.start(purpose="admin_add", actor="admin")
        await _settle(flows, flow)

        assert (flow.state, flow.error) == ("failed", "access_denied")
        assert env.account_dirs() == []
        assert env.registry.list_records() == []
        assert await env.actions("account.add") == 0

    @pytest.mark.parametrize("code", ["invalid_grant", "invalid_client"])
    @pytest.mark.asyncio
    async def test_other_poll_errors_fail_with_their_code(self, flow_env, code) -> None:
        """
        What it does: another OIDC error well before the device code expires.
        Purpose: the flow ends failed with that code (an early invalid_grant included)
        and writes nothing.
        """
        env = flow_env
        env.fake.token_script = ["pending", code, "success"]
        flows = env.flows()

        flow = await flows.start(purpose="admin_add", actor="admin")
        await _settle(flows, flow)

        assert (flow.state, flow.error) == ("failed", code)
        assert env.fake.logins == 0
        assert env.account_dirs() == []

    @pytest.mark.parametrize("cause", ["clock", "clock_jump", "server"])
    @pytest.mark.asyncio
    async def test_flow_after_expiry_reports_expired_and_writes_nothing(self, flow_env, cause) -> None:
        """
        What it does: the device code expires while polling (by the clock, by a clock jump
        during a sleep, or by AWS answering expired_token).
        Purpose (Review Focus 5): the flow reports expired, writes no account, and makes no
        CreateToken call at or after expires_at, even when the next answer would be success.
        """
        env = flow_env
        env.fake.device_payload["expiresIn"] = 30
        env.fake.token_script = ["pending"] * 5 + ["success"]
        sleep: Callable[[float], Awaitable[None]] = env.sleeper
        if cause == "server":
            env.fake.token_script = ["pending", "expired_token", "success"]
        elif cause == "clock_jump":

            async def jump() -> None:
                env.clock.now += 3600

            sleep = _HookedSleeper(env.clock, {2: jump})
        flows = env.flows(sleep=sleep)

        flow = await flows.start(purpose="admin_add", actor="admin")
        await _settle(flows, flow)

        assert (flow.state, flow.error) == ("expired", None)
        assert flow.expires_at == START + 30
        assert env.fake.logins == 0
        assert env.account_dirs() == []
        assert env.registry.list_records() == []
        assert all(t < flow.expires_at for t in env.fake.token_times)
        expected_calls = {"clock": 5, "clock_jump": 2, "server": 2}[cause]
        assert len(env.fake.token_times) == expected_calls

    @pytest.mark.parametrize(
        ("pending_polls", "expected"),
        [(2, ("failed", "invalid_grant")), (3, ("expired", None)), (4, ("expired", None))],
        ids=["before-margin", "at-margin", "after-margin"],
    )
    @pytest.mark.asyncio
    async def test_invalid_grant_near_expiry_reports_expired(
        self, flow_env, pending_polls, expected
    ) -> None:
        """
        What it does: Ruling R41 (live finding L1): AWS answers invalid_grant instead of
        expired_token once the device code has run out. With expiresIn 30 and interval 5
        the polls run at +5, +10, ...; the margin starts at expires_at - interval - 5 = +20.
        Purpose: an invalid_grant at or after the margin (+20, +25) ends the flow expired;
        one before it (+15) stays failed/invalid_grant. Nothing is written either way.
        """
        env = flow_env
        env.fake.device_payload["expiresIn"] = 30
        env.fake.token_script = ["pending"] * pending_polls + ["invalid_grant", "success"]
        flows = env.flows()

        flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert env.fake.token_times[-1] == START + 5 * (pending_polls + 1)
        assert (flow.state, flow.error) == expected
        assert env.fake.logins == 0
        assert env.account_dirs() == []

    @pytest.mark.asyncio
    async def test_invalid_grant_margin_uses_the_current_interval(self, flow_env) -> None:
        """
        What it does: slow_down raises the interval to 10 s, then invalid_grant arrives at
        +25 with expiresIn 40 (margin 40 - 10 - 5 = +25).
        Purpose: the margin follows the interval in use when the answer arrives.
        """
        env = flow_env
        env.fake.device_payload["expiresIn"] = 40
        env.fake.token_script = ["slow_down", "pending", "invalid_grant"]
        flows = env.flows()

        flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert env.fake.token_times == [START + 5, START + 15, START + 25]
        assert (flow.state, flow.error) == ("expired", None)

    @pytest.mark.asyncio
    async def test_server_errors_retry_until_success(self, flow_env) -> None:
        """
        What it does: Ruling R41: two 5xx answers to CreateToken, then success.
        Purpose: a server error is retried like a network error (WARNING, same interval)
        and the login completes.
        """
        env = flow_env
        env.fake.token_script = ["server_error", "pending", "server_error", "success"]
        flows = env.flows()

        with _capture_logs() as logs:
            flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert flow.state == "succeeded"
        assert env.sleeper.delays == [5, 5, 5, 5]
        warnings = [m for level, m in logs if level == "WARNING" and flow.id in m]
        assert len(warnings) == 2 and all("server error" in m for m in warnings)
        assert len(env.registry.list_records()) == 1

    @pytest.mark.asyncio
    async def test_server_errors_until_expiry_report_expired(self, flow_env) -> None:
        """
        What it does: every CreateToken answer is a 5xx until the device code expires.
        Purpose: polling keeps going until expiry, then the flow reports expired and
        writes nothing; no call is made at or after expires_at.
        """
        env = flow_env
        env.fake.device_payload["expiresIn"] = 30
        env.fake.token_script = ["server_error"] * 10
        flows = env.flows()

        flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert (flow.state, flow.error) == ("expired", None)
        assert len(env.fake.token_times) == 5
        assert all(t < flow.expires_at for t in env.fake.token_times)
        assert env.account_dirs() == []

    @pytest.mark.asyncio
    async def test_create_token_timeouts_shrink_toward_expiry(self, flow_env) -> None:
        """
        What it does: polls a device code that expires 47 s after the start.
        Purpose: each CreateToken call's per-phase HTTP timeout is
        min(30, max(1, expires_at - now)): 30 while far away, then the time left.
        """
        env = flow_env
        env.fake.device_payload["expiresIn"] = 47
        env.fake.device_payload["interval"] = 10
        flows = env.flows()

        flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert flow.state == "expired"
        assert env.fake.token_times == [START + 10, START + 20, START + 30, START + 40]
        assert env.fake.timeouts == [30, 30, 30, 27, 17, 7]

    @pytest.mark.asyncio
    async def test_create_token_hanging_past_expiry_ends_the_flow_expired(self, flow_env) -> None:
        """
        What it does: the device code expires 0.1 (fake) seconds after the first poll, and that
        CreateToken never answers; it moves the fake clock past the expiry while it hangs. The
        1-second floor of the whole-call bound is lowered to 0.05 s.
        Purpose: the hanging call is cut off at the expiry as a network error, polling
        continues, sees the expiry and ends the flow expired (no error, no account).
        """
        env = flow_env
        env.fake.device_payload["expiresIn"] = 5.1
        env.fake.device_payload["interval"] = 5
        real_post = env.fake.post
        cancelled = asyncio.Event()

        async def hanging_post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            if not url.endswith("/token"):
                return await real_post(url, body, timeout)
            env.fake.token_times.append(env.clock())
            env.clock.now += 1.0
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

        env.fake.post = hanging_post
        flows = env.flows()

        with patch("kiro.platform.oidc._MIN_TOKEN_TIMEOUT_SECONDS", 0.05), _capture_logs() as logs:
            flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert (flow.state, flow.error) == ("expired", None)
        assert env.fake.token_times == [START + 5]
        assert cancelled.is_set()
        assert any(level == "WARNING" and "could not be reached" in text for level, text in logs)
        assert env.account_dirs() == []

    @pytest.mark.asyncio
    async def test_network_errors_retry_until_success(self, flow_env) -> None:
        """
        What it does: two connection failures, then success.
        Purpose: a network error logs a WARNING and polling continues at the same interval.
        """
        env = flow_env
        env.fake.token_script = ["network", "network", "success"]
        flows = env.flows()

        with _capture_logs() as logs:
            flow = await flows.start(purpose="admin_add", actor="admin")
            await _settle(flows, flow)

        assert flow.state == "succeeded"
        assert env.sleeper.delays == [5, 5, 5]
        warnings = [m for level, m in logs if level == "WARNING" and flow.id in m]
        assert len(warnings) == 2
        assert len(env.registry.list_records()) == 1

    @pytest.mark.parametrize(
        ("failure", "error", "type_names"),
        [
            ("write", "write_failed", ["OSError"]),
            ("temp_unlink", "write_failed", ["OSError", "PermissionError"]),
            ("add_sqlite", "internal_error", ["OperationalError"]),
            ("add_store", "internal_error", ["PlatformStoreError"]),
            ("rmdir", "already_in_pool", ["OSError"]),
            ("reauth_sqlite", "internal_error", ["DatabaseError"]),
        ],
    )
    @pytest.mark.asyncio
    async def test_failure_logs_name_the_exception_type_only(
        self, flow_env, failure, error, type_names
    ) -> None:
        """
        What it does: a step of the finishing flow fails with an exception whose text is a marker.
        Purpose: the log lines name the exception type (or nothing), never its text, which for
        SQLite and store errors can carry paths, SQL or values.
        """
        env = flow_env
        marker = "MARKER-exception-text"
        flows = env.flows()
        purpose, account_id = "admin_add", None
        if failure == "reauth_sqlite":
            env.fake.token_script = ["success"]
            joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
            purpose, account_id = "reauth", joined.result_account_id
        patches = {
            "write": [patch("kiro.platform.kiro_cli_db.os.replace", side_effect=OSError(28, marker))],
            "temp_unlink": [
                patch("kiro.platform.kiro_cli_db.os.replace", side_effect=OSError(28, marker)),
                patch("pathlib.Path.unlink", side_effect=PermissionError(13, marker)),
            ],
            "add_sqlite": [patch.object(
                env.registry, "add_gateway_account", side_effect=sqlite3.OperationalError(marker)
            )],
            "add_store": [patch.object(
                env.registry, "add_gateway_account", side_effect=PlatformStoreError(marker)
            )],
            "rmdir": [
                patch.object(
                    env.registry, "add_gateway_account",
                    side_effect=AccountAlreadyInPoolError("This account is already in the pool"),
                ),
                patch("pathlib.Path.rmdir", side_effect=OSError(39, marker)),
            ],
            "reauth_sqlite": [patch.object(
                env.registry, "replace_gateway_tokens", side_effect=sqlite3.DatabaseError(marker)
            )],
        }[failure]
        env.fake.token_script = ["success"]

        with _capture_logs() as logs, contextlib.ExitStack() as stack:
            for active in patches:
                stack.enter_context(active)
            flow = await _settle(
                flows, await flows.start(purpose=purpose, actor="admin", account_id=account_id)
            )

        assert (flow.state, flow.error) == ("failed", error)
        problems = [m for level, m in logs if level in ("WARNING", "ERROR")]
        for type_name in type_names:
            assert any(type_name in m for m in problems), (type_name, problems)
        for _, message in logs:
            assert marker not in message, message

    @pytest.mark.asyncio
    async def test_duplicate_login_fails_already_in_pool_and_cleans_up(self, flow_env) -> None:
        """
        What it does: the same login (refresh token) joins twice.
        Purpose: the second flow fails with already_in_pool and deletes only its own directory.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        first = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        env.fake.logins = 0  # the next login gets the same tokens
        env.fake.token_script = ["success"]

        second = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert first.state == "succeeded"
        assert (second.state, second.error) == ("failed", "already_in_pool")
        (record,) = env.registry.list_records()
        assert env.account_dirs() == [Path(record.db_path).parent]
        assert Path(record.db_path).is_file()

    @pytest.mark.parametrize(
        ("refusal", "error"),
        [
            ("member_gone", "owner_missing"),
            ("unreadable", "add_failed"),
            ("other_input", "add_failed"),
        ],
    )
    @pytest.mark.asyncio
    async def test_add_refusals_report_their_own_code(self, flow_env, refusal, error) -> None:
        """
        What it does: add_gateway_account refuses a signed-in owner join with a
        PlatformInputError that is not the duplicate: the member row is gone, the written
        file cannot be read, or another input check fails.
        Purpose: only a duplicate reads already_in_pool; a missing member is owner_missing
        and anything else add_failed. The directory is deleted and nothing joins the pool.
        """
        env = flow_env
        owner = await env.member("Owner")
        token = (await env.runtime.invites.create("account", owner, actor="admin")).token
        real_add = env.registry.add_gateway_account

        async def add_for_missing_member(*args: Any, **kwargs: Any) -> Any:
            return await real_add(*args, **{**kwargs, "owner_member_id": owner + 1000})

        refusals = {
            "member_gone": patch.object(
                env.registry, "add_gateway_account", side_effect=add_for_missing_member
            ),
            "unreadable": patch.object(
                env.registry, "_inspect_gateway_db", side_effect=OSError(5, "I/O error (test)")
            ),
            "other_input": patch.object(
                env.registry, "add_gateway_account",
                side_effect=PlatformInputError("Re-authorization time must be a finite number"),
            ),
        }
        env.fake.token_script = ["success"]
        flows = env.flows()

        with refusals[refusal]:
            flow = await _settle(flows, await flows.start(
                purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
            ))

        assert (flow.state, flow.error, flow.result_account_id) == ("failed", error, None)
        assert env.account_dirs() == []
        assert env.registry.list_records() == []
        assert env.manager.account_ids() == []

    @pytest.mark.asyncio
    async def test_write_failure_fails_the_flow_and_cleans_up(self, flow_env) -> None:
        """What it does: the database cannot be written; the flow fails and leaves no directory."""
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()

        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=OSError(28, "No space left")):
            flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))

        assert (flow.state, flow.error) == ("failed", "write_failed")
        assert env.account_dirs() == []
        assert env.registry.list_records() == []

    @pytest.mark.asyncio
    async def test_reauth_replaces_tokens_and_clears_flag(self, flow_env) -> None:
        """
        What it does: re-authorizes a gateway-owned account flagged reauth_needed.
        Purpose: the token file is replaced in place (same path, new login, new registration
        expiry), the flag clears, the account is reinitialized and account.reauth is audited.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        await env.registry.mark_reauth_needed(record.pool_id)
        env.network.inits.clear()
        env.fake.register_payload["clientSecretExpiresAt"] = REGISTRATION_EXPIRY + 86400
        env.fake.token_script = ["pending", "success"]

        flow = await _settle(flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id))

        assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
        updated = env.registry.get(record.id)
        assert (updated.reauth_needed, updated.reauth_due_at) == (False, REGISTRATION_EXPIRY + 86400)
        assert updated.db_path == record.db_path
        assert KiroAuthManager(sqlite_db=record.db_path)._refresh_token == f"{REFRESH_TOKEN}-2"
        assert env.network.inits == [record.pool_id]
        assert await env.actions("account.reauth") == 1
        assert sorted(p.name for p in Path(record.db_path).parent.iterdir()) == ["data.sqlite3"]
        assert len(env.fake.urls("/client/register")) == 2

    @pytest.mark.asyncio
    async def test_reauth_of_removed_account_fails_and_writes_nothing(self, flow_env) -> None:
        """What it does: the account is removed while its re-authorization is pending."""
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        account_id = joined.result_account_id

        async def remove() -> None:
            await env.registry.remove(account_id, actor="admin")

        flows = env.flows(sleep=_HookedSleeper(env.clock, {0: remove}))
        env.fake.token_script = ["success"]
        flow = await _settle(flows, await flows.start(purpose="reauth", actor="admin", account_id=account_id))

        assert (flow.state, flow.error) == ("failed", "account_removed")
        assert env.account_dirs() == []

    @pytest.mark.asyncio
    async def test_reauth_write_racing_removal_leaves_no_token_file(self, flow_env) -> None:
        """
        What it does: the account is removed while the re-authorization is writing its
        database (the temp file is in the account directory, os.replace not yet run).
        Purpose: the flow ends account_removed and deletes the file it wrote, so no live
        refresh token or client secret stays on disk and the account directory is gone.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        account_id = joined.result_account_id
        db_path = Path(env.registry.get(account_id).db_path)
        real_replace = os.replace
        started = threading.Event()
        release = threading.Event()

        def paused_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                started.set()
                release.wait(5)
            real_replace(src, dst)

        env.fake.token_script = ["success"]
        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=paused_replace):
            flow = await flows.start(purpose="reauth", actor="admin", account_id=account_id)
            assert await asyncio.to_thread(started.wait, 5)
            await env.registry.remove(account_id, actor="admin")
            release.set()
            await _settle(flows, flow)

        assert (flow.state, flow.error) == ("failed", "account_removed")
        assert not db_path.exists()
        assert env.account_dirs() == []
        assert env.registry.get(account_id) is None

    @pytest.mark.asyncio
    async def test_reauth_cancelled_while_racing_removal_leaves_no_token_file(self, flow_env) -> None:
        """
        What it does: the account is removed while its re-authorization writes the
        database, and the poll task is cancelled from outside before the write ends.
        Purpose: the task waits for the write, then deletes the new file through the
        registry's confined deleter; the flow reads account_removed, the directory is gone
        and the task ends cancelled.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        account_id = joined.result_account_id
        db_path = Path(env.registry.get(account_id).db_path)
        real_replace = os.replace
        started, release = threading.Event(), threading.Event()

        def paused_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                started.set()
                release.wait(5)
            real_replace(src, dst)

        env.fake.token_script = ["success"]
        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=paused_replace):
            flow = await flows.start(purpose="reauth", actor="admin", account_id=account_id)
            task = flows._tasks[flow.id]
            assert await asyncio.to_thread(started.wait, 5)
            await env.registry.remove(account_id, actor="admin")
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert ended_early is False and task.cancelled()
        assert (flow.state, flow.error) == ("failed", "account_removed")
        assert not db_path.exists() and env.account_dirs() == []

    @pytest.mark.asyncio
    async def test_reauth_waits_for_a_refresh_of_the_old_tokens(self, flow_env) -> None:
        """
        What it does: the account's real auth manager is refreshing its old tokens (it holds
        its lock; the refresh request is blocked) when the re-authorization gets its tokens.
        Purpose: the token file is not replaced until that refresh has saved and released the
        lock, so the old lineage cannot be written over the new file; the final file holds
        the new login's tokens.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)
        old = KiroAuthManager(sqlite_db=str(db_path))
        assert old.auth_type == AuthType.AWS_SSO_OIDC
        env.manager.get_account(record.pool_id).auth_manager = old
        refreshing, release = asyncio.Event(), asyncio.Event()

        async def blocked_refresh(
            url: str, payload: Dict[str, Any], headers: Dict[str, str], label: str
        ) -> httpx.Response:
            refreshing.set()
            await release.wait()
            return _response(url, 200, {
                "accessToken": "access-token-EXAMPLE-OLD",
                "refreshToken": "refresh-token-EXAMPLE-OLD",
                "expiresIn": TOKEN_EXPIRES_IN,
            })

        real_replace = os.replace
        replaced = threading.Event()

        def recording_replace(src: Any, dst: Any) -> None:
            real_replace(src, dst)
            if Path(dst) == db_path:
                replaced.set()

        env.fake.token_script = ["success"]
        with patch.object(old, "_post_refresh_request", new=blocked_refresh), \
                patch("kiro.auth.SQLITE_READONLY", False), \
                patch("kiro.platform.kiro_cli_db.os.replace", side_effect=recording_replace):
            refresh = asyncio.create_task(old.force_refresh())
            await asyncio.wait_for(refreshing.wait(), 5.0)
            flow = await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            for _ in range(200):
                if flow.id in flows._finishing:
                    break
                await asyncio.sleep(0)
            finishing = flow.id in flows._finishing
            replaced_during_refresh = await asyncio.to_thread(replaced.wait, 0.2)
            release.set()
            await asyncio.wait_for(refresh, 5.0)
            await _settle(flows, flow)

        assert KiroAuthManager(sqlite_db=str(db_path))._refresh_token == f"{REFRESH_TOKEN}-2"
        assert finishing is True and replaced_during_refresh is False
        assert replaced.is_set()
        assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
        assert not old._lock.locked()

    @pytest.mark.asyncio
    async def test_reauth_retires_the_old_auth_manager(self, flow_env) -> None:
        """
        What it does: while the re-authorization replaces the token file (holding the old
        auth manager's lock), a force_refresh on the old auth manager (as after a 403) waits
        for that lock. Its refresh request is held until the re-authorization has finished.
        Purpose: the old auth manager is retired before the lock is released, so the waiting
        refresh raises ValueError, sends nothing and saves nothing; the file keeps the new
        login's tokens.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)
        old = KiroAuthManager(sqlite_db=str(db_path))
        env.manager.get_account(record.pool_id).auth_manager = old
        posts: List[str] = []
        refresh_release = asyncio.Event()

        async def held_refresh(
            url: str, payload: Dict[str, Any], headers: Dict[str, str], label: str
        ) -> httpx.Response:
            posts.append(url)
            await refresh_release.wait()
            return _response(url, 200, {
                "accessToken": "access-token-EXAMPLE-OLD",
                "refreshToken": "refresh-token-EXAMPLE-OLD",
                "expiresIn": TOKEN_EXPIRES_IN,
            })

        real_replace = os.replace
        started, write_release = threading.Event(), threading.Event()

        def paused_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                started.set()
                write_release.wait(5)
            real_replace(src, dst)

        env.fake.token_script = ["success"]
        with patch.object(old, "_post_refresh_request", new=held_refresh), \
                patch("kiro.auth.SQLITE_READONLY", False), \
                patch("kiro.platform.kiro_cli_db.os.replace", side_effect=paused_replace):
            flow = await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            assert await asyncio.to_thread(started.wait, 5)
            lock_held_during_write = old._lock.locked()
            refresh = asyncio.create_task(old.force_refresh())
            for _ in range(5):
                await asyncio.sleep(0)
            refresh_waited = not refresh.done()
            write_release.set()
            await _settle(flows, flow)
            refresh_release.set()
            (outcome,) = await asyncio.wait_for(asyncio.gather(refresh, return_exceptions=True), 5.0)

        assert lock_held_during_write is True and refresh_waited is True
        assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
        assert isinstance(outcome, ValueError) and "replaced by a new login" in str(outcome)
        assert posts == []
        assert KiroAuthManager(sqlite_db=str(db_path))._refresh_token == f"{REFRESH_TOKEN}-2"
        assert old._refresh_token is None and not old._lock.locked()
        assert env.manager.get_account(record.pool_id).auth_manager is not old

    @pytest.mark.parametrize("write", ["replaced", "failed"])
    @pytest.mark.asyncio
    async def test_reauth_cancelled_during_the_write_settles_the_old_auth_manager(
        self, flow_env, write
    ) -> None:
        """
        What it does: the poll task is cancelled from outside while the re-authorization
        writes the token file; the write then replaces the file, or fails before replacing it.
        Purpose: the task ends cancelled either way. When the file was replaced, the old auth
        manager is retired (under its lock) and the account is reinitialized from the new
        file; when it was not, the old auth manager stays live and nothing is reinitialized.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)
        old = KiroAuthManager(sqlite_db=str(db_path))
        env.manager.get_account(record.pool_id).auth_manager = old
        env.network.inits.clear()
        env.network.real_auth = True
        real_replace = os.replace
        started, release = threading.Event(), threading.Event()
        lock_held: List[bool] = []

        def paused_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                started.set()
                release.wait(5)
                if write == "failed":
                    raise OSError("disk full (test)")
            real_replace(src, dst)

        real_retire = KiroAuthManager.retire

        def recording_retire(manager: KiroAuthManager) -> None:
            lock_held.append(manager._lock.locked())
            real_retire(manager)

        env.fake.token_script = ["success"]
        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=paused_replace), \
                patch.object(KiroAuthManager, "retire", recording_retire):
            flow = await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            task = flows._tasks[flow.id]
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert ended_early is False and task.cancelled() and flow.state == "cancelled"
        assert not old._lock.locked()
        current = env.manager.get_account(record.pool_id).auth_manager
        if write == "replaced":
            assert old.retired is True and lock_held == [True]
            assert isinstance(current, KiroAuthManager) and current is not old
            assert current.retired is False and current._refresh_token == f"{REFRESH_TOKEN}-2"
            assert env.network.inits == [record.pool_id]
        else:
            assert old.retired is False and lock_held == []
            assert current is old and env.network.inits == []
            assert KiroAuthManager(sqlite_db=str(db_path))._refresh_token == f"{REFRESH_TOKEN}-1"

    @pytest.mark.asyncio
    async def test_reauth_locks_the_auth_manager_that_replaced_the_one_it_waited_for(
        self, flow_env
    ) -> None:
        """
        What it does: the account's auth manager A is busy (its lock held) when the
        re-authorization gets its tokens; while the re-authorization waits for A's lock, the
        pool replaces A with B, then A's lock is released.
        Purpose: the re-authorization notices the swap, releases A's lock and writes the file
        under B's lock instead; after the write both A and B are retired, so neither can save
        the old tokens over the new file.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)
        account = env.manager.get_account(record.pool_id)
        first, second = KiroAuthManager(sqlite_db=str(db_path)), KiroAuthManager(sqlite_db=str(db_path))
        account.auth_manager = first
        real_replace = os.replace
        locks_during_write: List[Tuple[bool, bool]] = []

        def recording_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                locks_during_write.append((first._lock.locked(), second._lock.locked()))
            real_replace(src, dst)

        env.fake.token_script = ["success"]
        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=recording_replace):
            await first._lock.acquire()
            flow = await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            for _ in range(200):
                if flow.id in flows._finishing:
                    break
                await asyncio.sleep(0)
            for _ in range(5):
                await asyncio.sleep(0)
            waiting = flow.id in flows._finishing and not locks_during_write
            account.auth_manager = second
            first._lock.release()
            await _settle(flows, flow)

        assert waiting is True
        assert locks_during_write == [(False, True)]
        assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
        assert first.retired is True and second.retired is True
        assert not first._lock.locked() and not second._lock.locked()

    @pytest.mark.asyncio
    async def test_reauth_gives_up_on_a_lock_that_keeps_changing_after_three_tries(
        self, flow_env
    ) -> None:
        """
        What it does: every time the re-authorization takes the current auth manager's lock,
        the pool has already swapped in another auth manager.
        Purpose: it tries at most three locks, then writes under the third one; after the
        write every auth manager it saw, and the current one, is retired, and every lock
        is released.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        account = env.manager.get_account(record.pool_id)
        fakes: List[MagicMock] = []
        acquired: List[int] = []

        class _SwappingLock(asyncio.Lock):
            """A lock that swaps in the next auth manager whenever it is taken."""

            def __init__(self, index: int) -> None:
                super().__init__()
                self.index = index

            async def acquire(self) -> bool:
                taken = await super().acquire()
                acquired.append(self.index)
                account.auth_manager = fakes[self.index + 1]
                return taken

        for index in range(5):
            fake = MagicMock()
            fake._lock = _SwappingLock(index)
            fakes.append(fake)
        account.auth_manager = fakes[0]
        held_during_write: List[List[bool]] = []
        real_replace = os.replace
        db_path = Path(record.db_path)

        def recording_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                held_during_write.append([fake._lock.locked() for fake in fakes])
            real_replace(src, dst)

        env.fake.token_script = ["success"]
        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=recording_replace):
            flow = await _settle(
                flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            )

        assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
        assert acquired == [0, 1, 2]
        assert held_during_write == [[False, False, True, False, False]]
        assert [fake.retire.call_count for fake in fakes] == [1, 1, 1, 1, 0]
        assert not any(fake._lock.locked() for fake in fakes)

    @pytest.mark.asyncio
    async def test_reauth_retires_an_auth_manager_created_during_the_write(self, flow_env) -> None:
        """
        What it does: the account has no auth manager when the re-authorization starts its
        write, and one is created (from the old file) while the write runs.
        Purpose: the new auth manager is retired after the write and the account is
        reinitialized from the new file, so the old tokens it loaded are never used or saved.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)
        account = env.manager.get_account(record.pool_id)
        account.auth_manager = None
        early = KiroAuthManager(sqlite_db=str(db_path))
        env.network.inits.clear()
        env.network.real_auth = True
        real_replace = os.replace

        def replace_after_init(src: Any, dst: Any) -> None:
            if Path(dst) == db_path:
                account.auth_manager = early
            real_replace(src, dst)

        env.fake.token_script = ["success"]
        with patch("kiro.platform.kiro_cli_db.os.replace", side_effect=replace_after_init):
            flow = await _settle(
                flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            )

        assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
        assert early.retired is True
        current = account.auth_manager
        assert isinstance(current, KiroAuthManager) and current is not early
        assert current.retired is False and current._refresh_token == f"{REFRESH_TOKEN}-2"
        assert env.network.inits == [record.pool_id]

    @pytest.mark.asyncio
    async def test_reauth_whose_row_update_fails_reinitializes_the_account(self, flow_env) -> None:
        """
        What it does: the re-authorization writes the new token file and retires the old
        auth manager, then the platform row update raises sqlite3.DatabaseError.
        Purpose: the flow ends failed/internal_error, but the account is still reinitialized
        from the new file, so the pool holds a new, usable auth manager with the new login
        instead of the retired one.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        old = KiroAuthManager(sqlite_db=record.db_path)
        env.manager.get_account(record.pool_id).auth_manager = old
        env.network.inits.clear()
        env.network.real_auth = True

        env.fake.token_script = ["success"]
        failing_update = patch.object(
            env.registry, "_update", side_effect=sqlite3.DatabaseError("disk I/O error (test)")
        )
        with failing_update:
            flow = await _settle(
                flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            )

        assert (flow.state, flow.error) == ("failed", "internal_error")
        assert old.retired is True
        current = env.manager.get_account(record.pool_id).auth_manager
        assert isinstance(current, KiroAuthManager) and current is not old
        assert current.retired is False
        assert current._refresh_token == f"{REFRESH_TOKEN}-2"
        assert env.network.inits == [record.pool_id]

    @pytest.mark.parametrize("outcome", ["false", "error"])
    @pytest.mark.asyncio
    async def test_reauth_reinitialize_failure_after_row_update_failure_is_logged(
        self, flow_env, outcome
    ) -> None:
        """
        What it does: the platform row update fails after the write, and the best-effort
        reinitialization then returns False or raises OSError.
        Purpose: the flow still ends failed/internal_error, and a WARNING names the
        exception type only, never its text.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        secret_text = "SECRET-TEXT-EXAMPLE"
        reinit = (
            {"return_value": False} if outcome == "false" else {"side_effect": OSError(secret_text)}
        )

        env.fake.token_script = ["success"]
        with _capture_logs() as logs, \
                patch.object(env.registry, "_update", side_effect=sqlite3.DatabaseError(secret_text)), \
                patch.object(env.manager, "reinitialize_account", **reinit) as reinitialize:
            flow = await _settle(
                flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            )

        assert (flow.state, flow.error) == ("failed", "internal_error")
        reinitialize.assert_awaited_once_with(record.pool_id)
        warnings = [message for level, message in logs if level == "WARNING"]
        assert any("could not be reinitialized" in message for message in warnings)
        if outcome == "error":
            assert any("OSError" in message for message in warnings)
        assert all(secret_text not in message for _, message in logs)

    @pytest.mark.asyncio
    async def test_reauth_cancelled_during_the_row_update_reinitializes_the_account(
        self, flow_env
    ) -> None:
        """
        What it does: the poll task is cancelled from outside while replace_gateway_tokens
        runs, after the new file was written and the old auth manager retired.
        Purpose: the task still ends cancelled, and the account is reinitialized from the
        new file, so the pool does not keep the retired auth manager.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        old = KiroAuthManager(sqlite_db=record.db_path)
        env.manager.get_account(record.pool_id).auth_manager = old
        env.network.inits.clear()
        env.network.real_auth = True
        updating = asyncio.Event()

        async def hanging_update(account_id: int, **kwargs: Any) -> None:
            updating.set()
            await asyncio.Event().wait()

        env.fake.token_script = ["success"]
        with patch.object(env.registry, "replace_gateway_tokens", side_effect=hanging_update):
            flow = await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            task = flows._tasks[flow.id]
            await asyncio.wait_for(updating.wait(), 5.0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert task.cancelled() and flow.state == "cancelled"
        assert old.retired is True
        current = env.manager.get_account(record.pool_id).auth_manager
        assert isinstance(current, KiroAuthManager) and current.retired is False
        assert current._refresh_token == f"{REFRESH_TOKEN}-2"
        assert env.network.inits == [record.pool_id]

    @pytest.mark.asyncio
    async def test_reauth_refused_after_write_deletes_the_new_file(self, flow_env) -> None:
        """
        What it does: the write finishes, then replace_gateway_tokens finds the account gone
        (its removal committed in between) and raises PlatformInputError.
        Purpose: the flow ends account_removed and deletes the file it just wrote.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)

        async def removed_meanwhile(account_id: int, **kwargs: Any) -> None:
            env.registry._remember(dataclasses.replace(record, removed_at=env.clock()))
            raise PlatformInputError("Account not found")

        env.fake.token_script = ["success"]
        with patch.object(env.registry, "replace_gateway_tokens", side_effect=removed_meanwhile):
            flow = await _settle(
                flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id)
            )

        assert (flow.state, flow.error) == ("failed", "account_removed")
        assert not db_path.exists()
        assert env.account_dirs() == []

    @pytest.mark.parametrize("where", ["outside", "dot_dot"])
    @pytest.mark.asyncio
    async def test_reauth_of_path_outside_accounts_dir_writes_nothing(self, flow_env, where) -> None:
        """
        What it does: a gateway-owned record whose db_path resolves outside
        <data_dir>/accounts/ (an absolute path elsewhere, or one escaping with "..").
        Purpose: the flow fails write_failed before writing; no file appears at that path.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        elsewhere = env.tmp_path / "elsewhere"
        elsewhere.mkdir()
        target = elsewhere / "data.sqlite3"
        if where == "outside":
            db_path = target
        else:
            db_path = env.accounts_dir / ".." / ".." / "elsewhere" / "data.sqlite3"
        env.registry._remember(dataclasses.replace(record, db_path=str(db_path)))
        env.fake.token_script = ["success"]

        flow = await _settle(flows, await flows.start(purpose="reauth", actor="admin", account_id=record.id))

        assert (flow.state, flow.error) == ("failed", "write_failed")
        assert list(elsewhere.iterdir()) == []
        assert await env.actions("account.reauth") == 0

    @pytest.mark.asyncio
    async def test_reauth_rejected_for_admin_path_account(self, flow_env) -> None:
        """What it does: an admin-path account (a kiro-cli DB the admin owns) cannot be re-authorized here."""
        env = flow_env
        path_db = env.tmp_path / "admin-db" / "data.sqlite3"
        _write_db(path_db, "refresh-admin-path")
        record = await env.registry.add_admin_path(str(path_db), name=None, actor="admin")
        flows = env.flows(sleep=_sleep_forever)

        with pytest.raises(PlatformInputError):
            await flows.start(purpose="reauth", actor="admin", account_id=record.id)
        with pytest.raises(PlatformInputError):
            await flows.start(purpose="reauth", actor="admin", account_id=9999)
        with pytest.raises(PlatformInputError):
            await flows.start(purpose="reauth", actor="admin")

        assert env.fake.calls == []

    @pytest.mark.parametrize("missing", ["sso_start_url", "sso_region", "profile_arn"])
    @pytest.mark.asyncio
    async def test_start_requires_configuration(self, flow_env, missing) -> None:
        """What it does: any missing device-login setting refuses every purpose before an AWS call."""
        env = flow_env
        settings = PlatformSettings.for_tests(env.runtime.settings.data_dir, **{missing: ""})
        flows = env.flows(settings=settings, sleep=_sleep_forever)

        with pytest.raises(PlatformInputError) as caught:
            await flows.start(purpose="admin_add", actor="admin")

        assert str(caught.value) == (
            "Device login is not configured: set PLATFORM_SSO_START_URL, "
            "PLATFORM_SSO_REGION and PLATFORM_PROFILE_ARN."
        )
        assert env.fake.calls == []

    @pytest.mark.asyncio
    async def test_flows_write_into_the_registrys_accounts_dir(self, flow_env) -> None:
        """
        What it does: #89: the flow manager gets settings whose data_dir differs from
        the registry's database directory.
        Purpose: the account is still written under AccountRegistry.accounts_dir (the
        one place it is derived) and joins the pool; nothing is written under the
        other data_dir.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        other = env.tmp_path / "other-data-dir"
        flows = env.flows(settings=PlatformSettings.for_tests(other))

        flow = await flows.start(purpose="admin_add", actor="admin")
        await _settle(flows, flow)

        assert (flow.state, flow.error) == ("succeeded", None)
        (record,) = env.registry.list_records()
        assert Path(record.db_path).parent.parent == env.registry.accounts_dir.resolve()
        assert not (other / "accounts").exists()

    def test_uses_the_registrys_account_name_check(self) -> None:
        """What it does: device_auth checks names with the registry's public validate_account_name."""
        import kiro.platform.accounts as accounts_module
        import kiro.platform.device_auth as device_auth_module

        assert device_auth_module.validate_account_name is accounts_module.validate_account_name
        assert not hasattr(device_auth_module, "_validate_name")

    @pytest.mark.asyncio
    async def test_start_rejects_bad_arguments(self, flow_env) -> None:
        """What it does: an unknown purpose, a missing owner or a bad name is refused before an AWS call."""
        env = flow_env
        flows = env.flows(sleep=_sleep_forever)

        for kwargs in (
            {"purpose": "steal", "actor": "admin"},
            {"purpose": "owner_join", "actor": "admin", "invite_token": "x"},
            {"purpose": "admin_add", "actor": "admin", "name": "x" * 65},
            {"purpose": "admin_add", "actor": "admin", "name": 5},
        ):
            with pytest.raises(PlatformInputError):
                await flows.start(**kwargs)

        assert env.fake.calls == []

    @pytest.mark.asyncio
    async def test_start_propagates_aws_errors_without_keeping_a_flow(self, flow_env) -> None:
        """What it does: RegisterClient fails; start() raises DeviceAuthError and the slot is free again."""
        env = flow_env
        flows = env.flows(sleep=_sleep_forever)
        env.fake.register_payload = {"unexpected": True}

        with pytest.raises(DeviceAuthError) as caught:
            await flows.start(purpose="admin_add", actor="admin")
        env.fake.register_payload = _FakeOidc().register_payload
        flow = await flows.start(purpose="admin_add", actor="admin")

        assert caught.value.code == "invalid_response"
        assert flow.state == "pending"
        assert list(flows._tasks) == [flow.id]

    @pytest.mark.asyncio
    async def test_pending_flow_limits(self, flow_env) -> None:
        """
        What it does: starts flows until each rule refuses one.
        Purpose: one pending admin_add per actor, one owner_join per owner, one reauth per
        account, at most MAX_PENDING_FLOWS in all; concurrent starts cannot both pass.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        seed = env.flows()
        joined = await _settle(seed, await seed.start(purpose="admin_add", actor="seed"))
        owner = await env.member("Owner")
        tokens = [(await env.runtime.invites.create("account", owner, actor="admin")).token]
        flows = env.flows(sleep=_sleep_forever)

        results = await asyncio.gather(
            flows.start(purpose="admin_add", actor="admin"),
            flows.start(purpose="admin_add", actor="admin"),
            return_exceptions=True,
        )
        assert sorted(type(r).__name__ for r in results) == ["DeviceFlow", "PlatformInputError"]
        join = {"purpose": "owner_join", "actor": f"member:{owner}", "owner_member_id": owner}
        await flows.start(**join, invite_token=tokens[0])
        with pytest.raises(PlatformInputError):
            await flows.start(**join, invite_token=tokens[0])
        await flows.start(purpose="reauth", actor="admin", account_id=joined.result_account_id)
        with pytest.raises(PlatformInputError):
            await flows.start(purpose="reauth", actor=f"member:{owner}", account_id=joined.result_account_id)
        for index in range(MAX_PENDING_FLOWS - 3):
            await flows.start(purpose="admin_add", actor=f"admin-{index}")
        with pytest.raises(PlatformInputError):
            await flows.start(purpose="admin_add", actor="one-too-many")

        pending = [task for task in flows._tasks.values() if not task.done()]
        assert MAX_PENDING_FLOWS == 10
        assert len(pending) == MAX_PENDING_FLOWS
        first_admin = next(r for r in results if isinstance(r, DeviceFlow))
        assert await flows.cancel(first_admin.id) is True
        assert (await flows.start(purpose="admin_add", actor="admin")).state == "pending"

    @pytest.mark.asyncio
    async def test_cancel_stops_one_flow(self, flow_env) -> None:
        """What it does: cancel() ends one pending flow; unknown and finished flows return False."""
        env = flow_env
        flows = env.flows(sleep=_sleep_forever)
        first = await flows.start(purpose="admin_add", actor="a")
        second = await flows.start(purpose="admin_add", actor="b")
        task = flows._tasks[first.id]

        assert await flows.cancel(first.id) is True
        assert task.cancelled()
        assert await flows.cancel(first.id) is False
        assert await flows.cancel("no-such-flow") is False

        assert (first.state, first.finished_at) == ("cancelled", START)
        assert flows._tasks.get(first.id) is None
        assert second.state == "pending"
        assert flows.get(first.id) is first

    @pytest.mark.asyncio
    async def test_finished_flows_are_dropped_after_ttl(self, flow_env) -> None:
        """What it does: get() keeps a finished flow for FINISHED_FLOW_TTL_SECONDS, then forgets it."""
        env = flow_env
        env.fake.token_script = ["access_denied"]
        flows = env.flows()
        flow = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        pending = await env.flows(sleep=_sleep_forever).start(purpose="admin_add", actor="other")

        env.clock.now = flow.finished_at + FINISHED_FLOW_TTL_SECONDS - 1
        kept = flows.get(flow.id)
        env.clock.now = flow.finished_at + FINISHED_FLOW_TTL_SECONDS

        assert kept is flow
        assert flows.get(flow.id) is None
        assert flows.get("unknown") is None
        assert pending.state == "pending"

    @pytest.mark.asyncio
    async def test_close_cancels_poll_tasks(self, flow_env, caplog) -> None:
        """
        What it does: closes a manager with three pending flows, twice.
        Purpose: every poll task is done afterwards, the flows read cancelled, later
        starts are refused, and no "Task was destroyed but it is pending" is reported.
        """
        env = flow_env
        sleeping: List[float] = []

        async def sleep_until_cancelled(delay: float) -> None:
            sleeping.append(delay)
            await _sleep_forever(delay)

        flows = env.flows(sleep=sleep_until_cancelled)
        started = [await flows.start(purpose="admin_add", actor=f"admin-{i}") for i in range(3)]
        tasks = list(flows._tasks.values())
        while len(sleeping) < 3:
            await asyncio.sleep(0)

        await asyncio.wait_for(flows.close(), 5.0)
        await asyncio.wait_for(flows.close(), 5.0)

        assert len(tasks) == 3 and all(task.done() for task in tasks)
        assert all(task.cancelled() for task in tasks)
        assert [flow.state for flow in started] == ["cancelled"] * 3
        calls = len(env.fake.calls)
        with pytest.raises(PlatformInputError):
            await flows.start(purpose="admin_add", actor="late")
        assert len(env.fake.calls) == calls
        del tasks
        gc.collect()
        assert "Task was destroyed" not in caplog.text

    @pytest.mark.asyncio
    async def test_close_waits_for_a_flow_that_is_writing_its_account(self, flow_env) -> None:
        """
        What it does: close() and cancel() arrive while a signed-in flow adds its account.
        Purpose: the account is never left half added: cancel() refuses, close() waits,
        and the flow ends succeeded with its account in the pool.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        entered, release = asyncio.Event(), asyncio.Event()
        real_add = env.registry.add_gateway_account

        async def slow_add(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            return await real_add(*args, **kwargs)

        with patch.object(env.registry, "add_gateway_account", side_effect=slow_add):
            flow = await flows.start(purpose="admin_add", actor="admin")
            await asyncio.wait_for(entered.wait(), 5.0)
            refused = await flows.cancel(flow.id)
            closing = asyncio.ensure_future(flows.close())
            for _ in range(5):
                await asyncio.sleep(0)
            closed_early = closing.done()
            release.set()
            await asyncio.wait_for(closing, 5.0)

        assert (refused, closed_early) == (False, False)
        assert flow.state == "succeeded"
        assert [r.id for r in env.registry.list_records()] == [flow.result_account_id]

    @pytest.mark.parametrize("hang", ["before_row", "after_row"])
    @pytest.mark.asyncio
    async def test_close_cancels_a_finishing_flow_after_the_wait(self, flow_env, hang) -> None:
        """
        What it does: a signed-in owner join's add never finishes, either before its row is
        written (the add itself hangs) or after (the first usage query hangs); close() runs
        with the finishing wait lowered to 0.05 s.
        Purpose: close() returns after the wait instead of hanging and cancels the flow, and
        the cleanup still runs: before the row, the flow reads cancelled, its directory is
        gone and the invite is unused; after the row, the account stays with its directory
        and used invite, and the flow reads succeeded. No task is left pending.
        """
        env = flow_env
        owner = await env.member("Owner")
        token = (await env.runtime.invites.create("account", owner, actor="admin")).token
        env.fake.token_script = ["success"]
        flows = env.flows()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hang_forever(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            raise PlatformInputError("released by the test")

        target = (env.registry, "add_gateway_account") if hang == "before_row" else (env.manager, "refresh_usage")
        try:
            with patch.object(*target, side_effect=hang_forever), \
                    patch("kiro.platform.device_auth.FINISHING_CLOSE_WAIT_SECONDS", 0.05):
                flow = await flows.start(
                    purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
                )
                task = flows._tasks[flow.id]
                await asyncio.wait_for(entered.wait(), 5.0)
                written = env.account_dirs()
                await asyncio.wait_for(flows.close(), 5.0)
        finally:
            release.set()

        assert len(written) == 1 and task.cancelled()
        assert flows._tasks == {} and flows._finishing == set()
        invite_unused = await env.runtime.invites.peek(token, "account") is not None
        if hang == "before_row":
            assert (flow.state, flow.result_account_id) == ("cancelled", None)
            assert env.account_dirs() == []
            assert invite_unused
            assert env.registry.list_records() == [] and env.manager.account_ids() == []
        else:
            (record,) = env.registry.list_records()
            assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
            assert env.account_dirs() == written and Path(record.db_path).exists()
            assert not invite_unused

    @pytest.mark.parametrize("where", ["during_write", "after_write"])
    @pytest.mark.parametrize("closing", [True, False], ids=["close", "cancel"])
    @pytest.mark.asyncio
    async def test_cancelling_a_reauth_after_its_write_stays_bounded(
        self, flow_env, where, closing
    ) -> None:
        """
        What it does: a reauth's poll task is cancelled once its new token file is written:
        while the write runs (it then finishes) or while replace_gateway_tokens hangs. The
        cancellation comes from close() (finishing wait lowered to 0.05 s) or from outside.
        reinitialize_account hangs, as on a stalled upstream.
        Purpose: close() returns within its finishing wait plus a small margin and skips the
        reinitialization; an outside cancellation gives it up after the (lowered) timeout and
        logs a WARNING with the exception type. Either way the old auth manager is retired,
        so the next request rebuilds the account from the new file.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        flows = env.flows()
        joined = await _settle(flows, await flows.start(purpose="admin_add", actor="admin"))
        record = env.registry.get(joined.result_account_id)
        db_path = Path(record.db_path)
        account = env.manager.get_account(record.pool_id)
        old = KiroAuthManager(sqlite_db=str(db_path))
        account.auth_manager = old
        loop = asyncio.get_running_loop()
        writing, release_write = threading.Event(), threading.Event()
        updating = asyncio.Event()
        real_replace = os.replace

        def paused_replace(src: Any, dst: Any) -> None:
            if Path(dst) == db_path and where == "during_write":
                writing.set()
                release_write.wait(5)
            real_replace(src, dst)

        async def hanging_update(account_id: int, **kwargs: Any) -> None:
            updating.set()
            await asyncio.Event().wait()

        async def hanging_reinitialize(pool_id: str) -> bool:
            await asyncio.Event().wait()
            return True

        env.fake.token_script = ["success"]
        try:
            with _capture_logs() as logs, \
                    patch("kiro.platform.kiro_cli_db.os.replace", side_effect=paused_replace), \
                    patch.object(env.registry, "replace_gateway_tokens", side_effect=hanging_update), \
                    patch.object(env.manager, "reinitialize_account", side_effect=hanging_reinitialize) as reinit, \
                    patch("kiro.platform.device_auth.FINISHING_CLOSE_WAIT_SECONDS", 0.05), \
                    patch("kiro.platform.device_auth._REAUTH_REINITIALIZE_TIMEOUT_SECONDS", 0.05):
                flow = await flows.start(purpose="reauth", actor="admin", account_id=record.id)
                task = flows._tasks[flow.id]
                if where == "during_write":
                    assert await asyncio.to_thread(writing.wait, 5)
                else:
                    await asyncio.wait_for(updating.wait(), 5.0)
                started = loop.time()
                if closing:
                    if where == "during_write":
                        loop.call_later(0.1, release_write.set)
                    await asyncio.wait_for(flows.close(), 2.0)
                else:
                    task.cancel()
                    release_write.set()
                    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2.0)
                elapsed = loop.time() - started
        finally:
            release_write.set()

        assert task.cancelled() and flow.state == "cancelled"
        assert elapsed < 1.0
        assert old.retired is True and account.auth_manager is old
        warnings = [message for level, message in logs if level == "WARNING"]
        if closing:
            assert reinit.await_count == 0
            assert not any("TimeoutError" in message for message in warnings)
        else:
            reinit.assert_awaited_once_with(record.pool_id)
            assert any("could not be reinitialized" in m and "TimeoutError" in m for m in warnings)
        env.network.real_auth = True
        assert await env.manager._ensure_initialized(record.pool_id) is True
        rebuilt = account.auth_manager
        assert isinstance(rebuilt, KiroAuthManager) and rebuilt is not old
        assert rebuilt._refresh_token == f"{REFRESH_TOKEN}-2"
    async def _owner_join(self, env: _FlowEnv, flows: DeviceFlowManager) -> Tuple[DeviceFlow, str]:
        """Start an owner join with a fresh member and invite; returns the flow and invite token."""
        owner = await env.member("Owner")
        token = (await env.runtime.invites.create("account", owner, actor="admin")).token
        flow = await flows.start(
            purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
        )
        return flow, token

    @staticmethod
    def _pending_tasks() -> List["asyncio.Task[Any]"]:
        """Tasks on the loop that are not done, besides the test's own."""
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]

    @pytest.mark.asyncio
    async def test_cancelled_during_create_token_leaves_nothing(self, flow_env) -> None:
        """
        What it does: cancels an owner join's poll task from outside while CreateToken is
        in flight.
        Purpose: the flow reads cancelled, nothing is written under <data_dir>/accounts/,
        the invite is still unused and no task is left pending.
        """
        env = flow_env
        in_flight = asyncio.Event()
        real_post = env.fake.post

        async def hanging_post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            if url.endswith("/token"):
                in_flight.set()
                await asyncio.get_running_loop().create_future()
            return await real_post(url, body, timeout)

        env.fake.post = hanging_post
        flows = env.flows()
        flow, token = await self._owner_join(env, flows)
        task = flows._tasks[flow.id]
        await asyncio.wait_for(in_flight.wait(), 5.0)

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert task.cancelled() and flow.state == "cancelled"
        assert env.account_dirs() == [] and env.registry.list_records() == []
        assert await env.runtime.invites.peek(token, "account") is not None
        assert flows._tasks == {} and self._pending_tasks() == []

    @pytest.mark.asyncio
    async def test_cancelled_during_the_db_write_deletes_what_it_wrote(self, flow_env) -> None:
        """
        What it does: cancels an owner join's poll task from outside while the token
        database is being written (the writer thread is blocked on an event).
        Purpose: the task does not end while the thread writes; once it has, the new
        directory is deleted, the flow reads cancelled, the invite is unused, nothing
        joins the pool and no task is left pending.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        started, release, done = threading.Event(), threading.Event(), threading.Event()

        def blocked_write(*args: Any, **kwargs: Any) -> None:
            started.set()
            try:
                release.wait(5)
                write_kiro_cli_db(*args, **kwargs)
            finally:
                done.set()

        flows = env.flows()
        with patch("kiro.platform.device_auth.write_kiro_cli_db", side_effect=blocked_write):
            flow, token = await self._owner_join(env, flows)
            task = flows._tasks[flow.id]
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            assert await asyncio.to_thread(done.wait, 5)

        assert ended_early is False
        assert task.cancelled() and (flow.state, flow.result_account_id) == ("cancelled", None)
        assert env.account_dirs() == []
        assert env.registry.list_records() == [] and env.manager.account_ids() == []
        assert await env.runtime.invites.peek(token, "account") is not None
        assert flows._tasks == {} and flows._finishing == set() and self._pending_tasks() == []

    @pytest.mark.asyncio
    async def test_cancelled_during_the_token_file_check_waits_then_deletes(self, flow_env) -> None:
        """
        What it does: cancels an owner join's poll task from outside while add_gateway_account
        checks the written token file in a worker thread (the check is blocked on an event).
        Purpose: the task does not end, and the directory is not deleted, while the check
        still has the file open (on Windows the deletion would fail and leave the token file);
        once the check has ended, the directory is deleted and the flow reads cancelled with
        the invite unused.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        started, release = threading.Event(), threading.Event()
        file_there_after_release: List[bool] = []
        real_inspect = env.registry._inspect_gateway_db

        def blocked_inspect(db_path: Path) -> Tuple[str, str]:
            started.set()
            release.wait(5)
            file_there_after_release.append(db_path.is_file())
            return real_inspect(db_path)

        flows = env.flows()
        with patch.object(env.registry, "_inspect_gateway_db", side_effect=blocked_inspect):
            flow, token = await self._owner_join(env, flows)
            task = flows._tasks[flow.id]
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            dirs_while_checking = len(env.account_dirs())
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert ended_early is False and dirs_while_checking == 1
        assert file_there_after_release == [True]
        assert task.cancelled() and (flow.state, flow.result_account_id) == ("cancelled", None)
        assert env.account_dirs() == []
        assert env.registry.list_records() == [] and env.manager.account_ids() == []
        assert await env.runtime.invites.peek(token, "account") is not None
        assert flows._tasks == {} and flows._finishing == set() and self._pending_tasks() == []

    @pytest.mark.asyncio
    async def test_cancelled_during_the_pool_file_check_waits_then_deletes(self, flow_env) -> None:
        """
        What it does: cancels an owner join's poll task from outside while the pool's
        add_account() checks the token file again in a worker thread (after
        add_gateway_account's own check; this second check is blocked on an event).
        Purpose: the directory is deleted only after that thread has ended (on Windows an
        open file cannot be deleted); the account never reaches the pool or the registry,
        the flow reads cancelled with the invite unused and no task is left pending.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        started, release = threading.Event(), threading.Event()
        events: List[str] = []
        real_inspect = account_manager_module._inspect_runtime_db

        def blocked_inspect(path: str) -> Tuple[str, Optional[str]]:
            started.set()
            release.wait(5)
            try:
                return real_inspect(path)
            finally:
                events.append("check ended")

        flows = env.flows()
        real_remove = flows._remove_flow_directory

        def recorded_remove(directory: Path) -> None:
            events.append("directory removed")
            real_remove(directory)

        with patch("kiro.account_manager._inspect_runtime_db", side_effect=blocked_inspect), \
                patch.object(flows, "_remove_flow_directory", side_effect=recorded_remove):
            flow, token = await self._owner_join(env, flows)
            task = flows._tasks[flow.id]
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            dirs_while_checking = len(env.account_dirs())
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert ended_early is False and dirs_while_checking == 1
        assert events == ["check ended", "directory removed"]
        assert task.cancelled() and (flow.state, flow.result_account_id) == ("cancelled", None)
        assert env.account_dirs() == []
        assert env.registry.list_records() == [] and env.manager.account_ids() == []
        assert await env.runtime.invites.peek(token, "account") is not None
        assert flows._tasks == {} and flows._finishing == set() and self._pending_tasks() == []

    @pytest.mark.parametrize("commits", [True, False])
    @pytest.mark.asyncio
    async def test_cancelled_during_the_account_row_write_settles_both_ways(
        self, flow_env, commits
    ) -> None:
        """
        What it does: cancels an owner join's poll task from outside while the transaction
        that uses the invite and writes the account row is blocked; that transaction then
        commits, or finds the invite gone and rolls back.
        Purpose: the outcome matches the database. Committed: the account stays with its
        directory, the invite is used and the flow reads succeeded. Rolled back: the
        directory is deleted, the invite is unused and the flow reads cancelled. Either
        way the task ends cancelled and no task is left pending.
        """
        env = flow_env
        env.fake.token_script = ["success"]
        started, release = threading.Event(), threading.Event()
        real_claim = env.runtime.invites.claim_in

        def blocked_claim(conn: sqlite3.Connection, token: str, kind: str, now: float) -> Any:
            started.set()
            release.wait(5)
            return real_claim(conn, token, kind, now) if commits else None

        flows = env.flows()
        with patch.object(env.runtime.invites, "claim_in", side_effect=blocked_claim):
            flow, token = await self._owner_join(env, flows)
            task = flows._tasks[flow.id]
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert ended_early is False and task.cancelled()
        invite_unused = await env.runtime.invites.peek(token, "account") is not None
        if commits:
            (record,) = env.registry.list_records()
            assert (flow.state, flow.result_account_id) == ("succeeded", record.id)
            assert env.manager.account_ids() == [record.pool_id]
            assert env.account_dirs() == [Path(record.db_path).parent] and not invite_unused
        else:
            assert (flow.state, flow.result_account_id) == ("cancelled", None)
            assert env.account_dirs() == [] and invite_unused
            assert env.registry.list_records() == [] and env.manager.account_ids() == []
        assert flows._tasks == {} and flows._finishing == set() and self._pending_tasks() == []

    @pytest.mark.asyncio
    async def test_public_dict_has_no_secrets(self, flow_env) -> None:
        """What it does: public_dict() has exactly the seven public keys and no secret value."""
        env = flow_env
        owner = await env.member("Owner")
        token = (await env.runtime.invites.create("account", owner, actor="admin")).token
        flows = env.flows(sleep=_sleep_forever)

        flow = await flows.start(
            purpose="owner_join", actor=f"member:{owner}", owner_member_id=owner, invite_token=token
        )
        public = flow.public_dict()

        assert set(public) == PUBLIC_KEYS
        assert public == {
            "id": flow.id, "state": "pending", "user_code": USER_CODE,
            "verification_uri": VERIFICATION_URI, "verification_uri_complete": VERIFICATION_URI_COMPLETE,
            "expires_at": START + DEVICE_EXPIRES_IN, "error": None,
        }
        text = json.dumps(public) + repr(flow) + str(flow)
        for secret in (CLIENT_ID, CLIENT_SECRET, DEVICE_CODE, token):
            assert secret not in text
        assert USER_CODE not in repr(flow)


class TestDefaultPost:
    """OidcClient without an injected post: one httpx.AsyncClient per call."""

    @pytest.mark.asyncio
    async def test_default_post_uses_one_client_per_call(self) -> None:
        """
        What it does: each call opens a client with SSL_VERIFY and posts JSON.
        Purpose: the client's timeout is 30, or the time left for a CreateToken given expires_at.
        """
        from kiro.config import SSL_VERIFY

        opened: List[Dict[str, Any]] = []
        posts: List[Tuple[str, Dict[str, Any]]] = []
        fake = _FakeOidc(["success"])

        class _Client:
            """httpx.AsyncClient stand-in that records how it was opened and used."""

            def __init__(self, **kwargs: Any) -> None:
                """Record the client options."""
                opened.append(kwargs)
                self.timeout = kwargs["timeout"]

            async def __aenter__(self) -> "_Client":
                """Enter the client context."""
                return self

            async def __aexit__(self, *exc: Any) -> None:
                """Leave the client context."""
                return None

            async def post(
                self, url: str, *, json: Dict[str, Any], headers: Dict[str, str]
            ) -> httpx.Response:
                """Record the request and answer from the fake OIDC endpoint."""
                posts.append((url, headers))
                return await fake.post(url, json, self.timeout)

        fake.token_script.append("success")
        with patch("kiro.platform.oidc.httpx.AsyncClient", _Client):
            client = OidcClient(REGION, clock=_Clock(START))
            registration = await client.register_client()
            await client.create_token(registration, DEVICE_CODE)
            await client.create_token(registration, DEVICE_CODE, expires_at=START + 7.5)

        assert opened == [
            {"timeout": 30, "verify": SSL_VERIFY},
            {"timeout": 30, "verify": SSL_VERIFY},
            {"timeout": 7.5, "verify": SSL_VERIFY},
        ]
        assert [headers for _, headers in posts] == [{"Content-Type": "application/json"}] * 3
        assert fake.calls[1][1]["deviceCode"] == DEVICE_CODE

    @pytest.mark.asyncio
    async def test_default_post_maps_transport_errors(self) -> None:
        """What it does: a connection failure in the default post becomes code network."""

        class _Client:
            """httpx.AsyncClient stand-in whose every post times out."""

            def __init__(self, **kwargs: Any) -> None:
                """Accept any client options."""

            async def __aenter__(self) -> "_Client":
                """Enter the client context."""
                return self

            async def __aexit__(self, *exc: Any) -> None:
                """Leave the client context."""
                return None

            async def post(self, url: str, **kwargs: Any) -> httpx.Response:
                """Fail like a connection that timed out."""
                raise httpx.ConnectTimeout("timed out (test)", request=httpx.Request("POST", url))

        with patch("kiro.platform.oidc.httpx.AsyncClient", _Client):
            with pytest.raises(DeviceAuthError) as caught:
                await OidcClient(REGION).register_client()

        assert caught.value.code == "network"


class TestRuntimeDeviceFlows:
    """PlatformRuntime.device_flows: built by attach_pool(), closed before the store."""

    @pytest.mark.asyncio
    async def test_attach_pool_builds_device_flows_and_close_closes_them_first(self, tmp_path) -> None:
        """
        What it does: attaches an empty pool, then closes the runtime twice.
        Purpose: device_flows exists only after attach_pool; close() closes it before the store.
        """
        credentials = tmp_path / "credentials.json"
        credentials.write_text("[]")
        manager = AccountManager(str(credentials), str(tmp_path / "state.json"))
        await manager.load_credentials()
        runtime = await PlatformRuntime.create(PlatformSettings.for_tests(tmp_path / "platform"))
        order: List[str] = []
        try:
            assert runtime.device_flows is None
            await runtime.attach_pool(manager)
            flows = runtime.device_flows
            assert isinstance(flows, DeviceFlowManager)
            assert flows._registry is runtime.registry and flows._invites is runtime.invites
            real_flows_close, real_store_close = flows.close, runtime.store.close

            async def flows_close() -> None:
                order.append("flows")
                await real_flows_close()

            async def store_close() -> None:
                order.append("store")
                await real_store_close()

            with patch.object(flows, "close", side_effect=flows_close), \
                    patch.object(runtime.store, "close", side_effect=store_close):
                await runtime.close()
                await runtime.close()
        finally:
            await runtime.close()

        assert order[:2] == ["flows", "store"]


# Public names that lived in device_auth before the split, by the module that now defines them
_MOVED_PUBLIC_NAMES = {
    "kiro.platform.oidc": (
        "OIDC_SCOPES", "CLIENT_NAME", "DEVICE_GRANT_TYPE", "DEFAULT_POLL_INTERVAL",
        "CODE_NETWORK", "CODE_SERVER_ERROR", "CODE_INVALID_RESPONSE", "CODE_ACCESS_DENIED",
        "CODE_EXPIRED_TOKEN", "CODE_INVALID_GRANT", "DeviceAuthError", "AuthorizationPending",
        "SlowDown", "ClientRegistration", "DeviceAuthorization", "TokenSet", "PostJson", "OidcClient",
    ),
    "kiro.platform.kiro_cli_db": ("write_kiro_cli_db",),
}


class TestModuleSplit:
    """device_auth keeps exporting what moved to kiro.platform.oidc and kiro.platform.kiro_cli_db."""

    @pytest.mark.parametrize("module_name", sorted(_MOVED_PUBLIC_NAMES))
    def test_reexported_names_are_the_new_modules_objects(self, module_name: str) -> None:
        """
        What it does: compares each moved name in device_auth with the one in its new module.
        Purpose: old imports get the same object, and classes and functions are defined in the new module.
        """
        import importlib
        import inspect

        import kiro.platform.device_auth as device_auth_module

        module = importlib.import_module(module_name)

        for name in _MOVED_PUBLIC_NAMES[module_name]:
            value = getattr(module, name)
            assert getattr(device_auth_module, name) is value, name
            if inspect.isclass(value) or inspect.isfunction(value):
                assert value.__module__ == module_name, name

    def test_moved_private_helpers_are_gone_from_device_auth(self) -> None:
        """What it does: no private helper or constant of the moved code is still defined in device_auth."""
        import kiro.platform.device_auth as device_auth_module

        for name in (
            "_default_post", "_invalid", "_json_object", "_text", "_seconds", "_timestamp",
            "_https_url", "_register_body", "_device_authorization_body", "_device_token_body",
            "_CODE_PENDING", "_CODE_SLOW_DOWN", "_HTTP_TIMEOUT_SECONDS", "_ERROR_CODE_RE",
            "_MAX_TIMESTAMP", "_format_timestamp", "_make_private_dirs", "_fill_kiro_cli_db",
            "_TIMESTAMP_FORMAT", "_OAUTH_FLOW", "_TOKEN_KEY", "_REGISTRATION_KEY", "_PROFILE_STATE_KEY",
        ):
            assert not hasattr(device_auth_module, name), name

    def test_all_lists_own_and_reexported_public_names(self) -> None:
        """
        What it does: compares device_auth.__all__ with the names the module defines and re-exports.
        Purpose: every public flow name and every moved name is declared, and nothing else.
        """
        import ast

        import kiro.platform.device_auth as device_auth_module

        declared = device_auth_module.__all__
        tree = ast.parse(Path(device_auth_module.__file__).read_text(encoding="utf-8"))
        defined: List[str] = []
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                defined.append(node.name)
            elif isinstance(node, ast.Assign):
                defined += [target.id for target in node.targets if isinstance(target, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                defined.append(node.target.id)
        own = {name for name in defined if not name.startswith("_")}
        moved = {name for names in _MOVED_PUBLIC_NAMES.values() for name in names}

        assert len(declared) == len(set(declared))
        assert all(hasattr(device_auth_module, name) for name in declared)
        assert {"DeviceFlow", "DeviceFlowManager", "PURPOSE_REAUTH", "ERROR_ADD_FAILED"} <= own
        assert set(declared) == own | moved
