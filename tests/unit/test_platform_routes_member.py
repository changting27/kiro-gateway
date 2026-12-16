# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.routes_member: the member pages API (/api/me/...),
member invite redemption and the account owner's join flow.

Requests go through the real app (test_client) with an active platform
runtime. Each browser is its own TestClient sharing the app's event loop, so
device-flow poll tasks live on that loop. Members sign in through
/api/login/member. The account pool is a real AccountManager on tmp files with
account initialization and usage queries stubbed, and device logins talk to a
scripted fake OIDC ``post``, so no test makes a network call.
"""

import asyncio
import contextlib
import functools
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger

from kiro.account_manager import AccountManager
from kiro.platform.allowance import record_debit
from kiro.platform.audit import list_audit
from kiro.platform.device_auth import DeviceFlowManager, OidcClient
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.routes_member import public_router, router as member_router
from kiro.platform.sessions import (
    CSRF_HEADER,
    LOGIN_FAILURE_LIMIT,
    THROTTLE_MEMBER,
    require_member,
    require_member_write,
    require_platform,
    require_same_origin,
)
from kiro.usage_limits import UsageLimitsError

DAY = 86400.0
CLIENT_SECRET = "client-secret-EXAMPLE-0001"
DEVICE_CODE = "device-code-EXAMPLE-0001"
USER_CODE = "ABCD-EFGH"
VERIFICATION_URI = "https://device.sso.us-east-1.amazonaws.com/"
ACCESS_TOKEN = "access-token-EXAMPLE-0001"
REFRESH_TOKEN = "refresh-token-EXAMPLE-0001"
REFRESH_ADMIN = "refresh-token-EXAMPLE-admin"
REFRESH_OWNED = "refresh-token-EXAMPLE-owned"
REGISTRATION_SECRET = "registration-secret-EXAMPLE"
SECRET_ACCOUNT_NAME = "Secret label EXAMPLE"
OTHER_IP = "203.0.113.9"

PUBLIC_FLOW_KEYS = {
    "id", "state", "user_code", "verification_uri", "verification_uri_complete",
    "expires_at", "error",
}
USAGE_KEYS = {
    "name", "period", "resets_at", "allowance", "extra", "used", "remaining", "percent",
    "requests_this_month", "concurrency", "daily", "recent",
}
RECENT_ROW_KEYS = {"ts", "model", "api", "stream", "credits", "outcome"}
KEY_VIEW_KEYS = {"last4", "created_at", "last_used_at"}
ACCOUNT_ROW_KEYS = {"id", "joined_at", "paused", "reauth_prompt", "total_credits", "by_member"}

# Keys no member response may contain anywhere (decision 7, spec section 4)
FORBIDDEN_KEYS = [
    "account_name", "source", "share_cap", "share_cap_credits", "overage_allowed",
    "reauth_due_at", "reauth_needed", "db_path", "pool_id", "gateway_owned", "owner",
    "owner_member_id", "key_hash", "token_hash", "status", "usage",
]

# Every member route (the table of the member API), as route templates
MEMBER_ROUTES: List[Tuple[str, str]] = [
    ("GET", "/api/me/usage"),
    ("GET", "/api/me/key"),
    ("POST", "/api/me/key/reset"),
    ("GET", "/api/me/accounts"),
    ("POST", "/api/me/accounts/{account_id}/pause"),
    ("POST", "/api/me/accounts/{account_id}/resume"),
    ("POST", "/api/me/accounts/{account_id}/reauth"),
    ("GET", "/api/me/flows/{flow_id}"),
    ("DELETE", "/api/me/accounts/{account_id}"),
]
# Join routes that need a member session
JOIN_MEMBER_ROUTES: List[Tuple[str, str]] = [
    ("POST", "/api/join/{token}/start"),
    ("GET", "/api/join/{token}/flows/{flow_id}"),
]
PUBLIC_ROUTES: List[Tuple[str, str]] = [
    ("GET", "/api/invite/{token}"),
    ("POST", "/api/invite/{token}/redeem"),
    ("GET", "/api/join/{token}"),
    *JOIN_MEMBER_ROUTES,
]

# Each route's dependencies after the router-wide require_platform (Ruling R23)
MEMBER_ROUTE_DEPENDENCIES: Dict[Tuple[str, str], Tuple[Any, ...]] = {
    ("GET", "/api/me/usage"): (require_member,),
    ("GET", "/api/me/key"): (require_member,),
    ("POST", "/api/me/key/reset"): (require_member_write,),
    ("GET", "/api/me/accounts"): (require_member,),
    ("POST", "/api/me/accounts/{account_id}/pause"): (require_member_write,),
    ("POST", "/api/me/accounts/{account_id}/resume"): (require_member_write,),
    ("POST", "/api/me/accounts/{account_id}/reauth"): (require_member_write,),
    ("GET", "/api/me/flows/{flow_id}"): (require_member,),
    ("DELETE", "/api/me/accounts/{account_id}"): (require_member_write,),
}
PUBLIC_ROUTE_DEPENDENCIES: Dict[Tuple[str, str], Tuple[Any, ...]] = {
    ("GET", "/api/invite/{token}"): (),
    ("POST", "/api/invite/{token}/redeem"): (require_same_origin,),
    ("GET", "/api/join/{token}"): (),
    ("POST", "/api/join/{token}/start"): (require_member_write,),
    ("GET", "/api/join/{token}/flows/{flow_id}"): (require_member,),
}


def _route_dependencies(router: Any) -> Dict[Tuple[str, str], Tuple[Any, ...]]:
    """
    Args:
        router: An APIRouter.

    Returns:
        (method, path template) -> the route's dependencies, in order.
    """
    table: Dict[Tuple[str, str], Tuple[Any, ...]] = {}
    for route in router.routes:
        for method in route.methods:
            assert (method, route.path) not in table, f"{method} {route.path} twice"
            table[(method, route.path)] = tuple(d.dependency for d in route.dependencies)
    return table


@pytest.fixture
def platform_clock() -> Callable[[], float]:
    """
    Freeze the platform runtime's clock at the time the test starts.

    The test reads the same clock (env.now) as the server, so periods, reset
    times and day buckets always agree, even when a UTC month starts while
    the test runs. The frozen time is the real time, so the account pool's
    own time.time() checks stay consistent with it.

    Returns:
        A clock that always returns the same time.
    """
    frozen = time.time()
    return lambda: frozen


def _sample(path: str) -> str:
    """A route template with fictional values filled in."""
    return path.format(account_id=1, flow_id="flow-EXAMPLE", token="token-EXAMPLE")


def _assert_error(response: Any, status: int, code: str) -> None:
    """The response is the platform error shape with this status and code."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == code
    assert isinstance(body["message"], str) and body["message"]


def _keys_anywhere(value: Any) -> Set[str]:
    """Every dict key at any depth of a decoded JSON value."""
    found: Set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(key)
            found |= _keys_anywhere(item)
    elif isinstance(value, list):
        for item in value:
            found |= _keys_anywhere(item)
    return found


@contextlib.contextmanager
def _capture_logs() -> Iterator[List[str]]:
    """
    Capture loguru messages at DEBUG and above.

    Yields:
        The list receiving every message.
    """
    messages: List[str] = []
    sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    try:
        yield messages
    finally:
        logger.remove(sink_id)


def _kiro_db(path: Path, refresh_token: str) -> Path:
    """
    Create a fictional kiro-cli database with a token and a registration row.

    Args:
        path: Database file.
        refresh_token: The token row's refresh token.

    Returns:
        The database path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT INTO auth_kv VALUES (?, ?)",
            ("kirocli:odic:token", json.dumps(
                {"access_token": "access-EXAMPLE", "refresh_token": refresh_token}
            )),
        )
        conn.execute(
            "INSERT INTO auth_kv VALUES (?, ?)",
            ("kirocli:odic:device-registration", json.dumps({
                "client_id": "client-EXAMPLE",
                "client_secret": REGISTRATION_SECRET,
                "client_secret_expires_at": "2027-03-01T00:00:00Z",
            })),
        )
        conn.commit()
    finally:
        conn.close()
    return path


class _Network:
    """Stubs for account initialization and usage queries on one manager."""

    def __init__(self, manager: AccountManager) -> None:
        """
        Args:
            manager: The manager whose network calls are stubbed.
        """
        self.manager = manager

    async def initialize(self, account_id: str) -> bool:
        """Stand-in for AccountManager._initialize_account."""
        self.manager.get_account(account_id).auth_manager = MagicMock()
        return True

    async def fetch(self, auth_manager: Any) -> Any:
        """Stand-in for fetch_usage_limits: the usage query always fails."""
        raise UsageLimitsError("usage query failed (test)")


class _FakeOidc:
    """
    A fake AWS OIDC endpoint: registration and device authorization succeed;
    CreateToken answers authorization_pending until ``approve`` is set, then
    returns a fresh token set once per login.
    """

    def __init__(self, clock: Any) -> None:
        """
        Start with no approved login.

        Args:
            clock: The platform runtime's time source (for the registration expiry).
        """
        self.approve = False
        self.logins = 0
        self.clock = clock
        # Every endpoint URL called, in order: no URL means no login was started
        self.urls: List[str] = []

    async def post(self, url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
        """
        The injected PostJson callable.

        Args:
            url: Endpoint URL.
            body: JSON body.
            timeout: HTTP timeout in seconds (ignored).

        Returns:
            The scripted response.
        """
        self.urls.append(url)
        request = httpx.Request("POST", url)
        if url.endswith("/client/register"):
            return httpx.Response(200, json={
                "clientId": "client-EXAMPLE",
                "clientSecret": CLIENT_SECRET,
                "clientSecretExpiresAt": int(self.clock() + 90 * DAY),
            }, request=request)
        if url.endswith("/device_authorization"):
            return httpx.Response(200, json={
                "deviceCode": DEVICE_CODE,
                "userCode": USER_CODE,
                "verificationUri": VERIFICATION_URI,
                "verificationUriComplete": f"{VERIFICATION_URI}?user_code={USER_CODE}",
                "expiresIn": 600,
                "interval": 5,
            }, request=request)
        if not self.approve:
            return httpx.Response(400, json={"error": "authorization_pending"}, request=request)
        self.logins += 1
        return httpx.Response(200, json={
            "accessToken": f"{ACCESS_TOKEN}-{self.logins}",
            "refreshToken": f"{REFRESH_TOKEN}-{self.logins}",
            "expiresIn": 3600,
            "tokenType": "Bearer",
        }, request=request)


async def _yield_sleep(delay: float) -> None:
    """A poll sleep that only yields to the loop, so polling needs no real time."""
    await asyncio.sleep(0)


async def _sleep_forever(delay: float) -> None:
    """A poll sleep that only ends by cancellation, so flows stay pending."""
    await asyncio.get_running_loop().create_future()


class _Browser:
    """One browser: its own cookie jar on the app's event loop, and its CSRF token."""

    def __init__(self, client: TestClient) -> None:
        """
        Args:
            client: A TestClient sharing the app's portal.
        """
        self.client = client
        self.csrf = ""

    def get(self, path: str) -> Any:
        """GET a path."""
        return self.client.get(path)

    def send(self, method: str, path: str, body: Any = None, *, csrf: bool = True) -> Any:
        """A write, with this browser's CSRF token unless csrf=False."""
        headers = {CSRF_HEADER: self.csrf} if csrf else {}
        return self.client.request(method, path, json=body, headers=headers)


class _Env:
    """The app, the platform runtime, browsers and (optionally) the stubbed pool."""

    def __init__(self, app: Any, client: TestClient, runtime: Any, run_sync: Any, tmp_path: Path) -> None:
        """
        Args:
            app: The ASGI app.
            client: The test_client (owns the app's event loop).
            runtime: The active platform runtime.
            run_sync: The run_in_thread helper.
            tmp_path: Per-test directory.
        """
        self.app = app
        self.client = client
        self.runtime = runtime
        self.run_sync = run_sync
        self.tmp_path = tmp_path
        self.browsers: List[TestClient] = []
        self.manager: Optional[AccountManager] = None
        self.oidc = _FakeOidc(runtime.clock)
        self.flows: Optional[DeviceFlowManager] = None
        self.created_flows: List[DeviceFlowManager] = []
        self.admin_db: Optional[Path] = None

    # --- browsers ---

    def browser(self, *, ip: Optional[str] = None) -> _Browser:
        """A new signed-out browser on the app's loop, from ip when given."""
        kwargs: Dict[str, Any] = {"client": (ip, 50000)} if ip else {}
        client = TestClient(self.app, **kwargs)
        client.portal = self.client.portal
        self.browsers.append(client)
        return _Browser(client)

    def member_browser(self, key: str, *, ip: Optional[str] = None) -> _Browser:
        """A browser signed in with a member key."""
        browser = self.browser(ip=ip)
        response = browser.client.post("/api/login/member", json={"key": key})
        assert response.status_code == 200, response.text
        browser.csrf = response.json()["csrf_token"]
        return browser

    def admin_browser(self) -> _Browser:
        """A browser signed in with the admin secret."""
        browser = self.browser()
        response = browser.client.post(
            "/api/login/admin", json={"secret": self.runtime.settings.admin_secret}
        )
        assert response.status_code == 200, response.text
        browser.csrf = response.json()["csrf_token"]
        return browser

    # --- state helpers ---

    def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Run an async function on the app's event loop (where the pool runs)."""
        return self.client.portal.call(functools.partial(fn, *args, **kwargs))

    def member(
        self, name: str, *, allowance: Optional[float] = 100.0, concurrency: int = 3
    ) -> Tuple[Any, str]:
        """Create a member and issue its key; returns (member, plaintext key)."""

        async def make() -> Tuple[Any, str]:
            member = await self.runtime.members.create_member(
                name, allowance_credits=allowance, concurrency=concurrency, actor="admin"
            )
            return member, await self.runtime.members.issue_key(member.id, actor="admin")

        return self.run_sync(make())

    def invite(self, kind: str, member_id: int) -> str:
        """Create an invite ("member" or "account") as the admin; returns the token."""
        return self.run_sync(self.runtime.invites.create(kind, member_id, actor="admin")).token

    @property
    def now(self) -> float:
        """The runtime's current time (frozen by platform_clock)."""
        return self.runtime.clock()

    def debit(self, member_id: int, credits: float) -> None:
        """Record used credits for the current month, in the database and the ledger."""
        period = period_of(self.now)

        self.run_sync(self.runtime.store.run(
            lambda conn: record_debit(conn, member_id, period, credits)
        ))
        self.runtime.ledger.apply_debit(member_id, period, credits)

    def usage_row(
        self, member_id: int, credits: float, *, ts: float, model: str = "claude-sonnet-4.5",
        api: str = "chat", stream: bool = True, account_id: Optional[int] = None,
    ) -> None:
        """Insert one usage row, as the settle step writes it."""

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO usage (ts, period, member_id, account_id, api, model, stream, "
                "status, outcome, credits) VALUES (?, ?, ?, ?, ?, ?, ?, 200, 'completed', ?)",
                (ts, period_of(ts), member_id, account_id, api, model, int(stream), credits),
            )

        self.run_sync(self.runtime.store.run(write))

    def audit(self) -> List[Any]:
        """Every audit event, oldest first."""
        return list(reversed(self.run_sync(list_audit(self.runtime.store, limit=1000))))

    def owned_account(
        self, owner_id: int, name: str = "owned", *, reauth_due_at: Optional[float] = None
    ) -> Any:
        """Add a gateway-owned owner_login account written under <data_dir>/accounts/."""
        db = _kiro_db(
            self.runtime.settings.data_dir / "accounts" / name / "data.sqlite3",
            f"{REFRESH_OWNED}-{name}",
        )
        return self.call(
            self.runtime.registry.add_gateway_account, db, source="owner_login",
            owner_member_id=owner_id, name=None, reauth_due_at=reauth_due_at,
            actor=f"member:{owner_id}",
        )

    def use_flows(self, *, approve: bool, settings: Any = None) -> DeviceFlowManager:
        """
        Install a device-flow manager on the fake OIDC endpoint.

        Args:
            approve: True: every login succeeds at its first poll (polls only
                yield to the loop). False: polls never end, so flows stay pending.
            settings: Platform settings for the manager (default: the runtime's).

        Returns:
            The manager, also set as runtime.device_flows (closed by the fixture).
        """
        self.oidc.approve = approve
        self.flows = DeviceFlowManager(
            settings or self.runtime.settings, self.runtime.registry, self.runtime.invites,
            oidc_factory=lambda region: OidcClient(region, post=self.oidc.post),
            clock=self.runtime.clock, sleep=_yield_sleep if approve else _sleep_forever,
        )
        self.created_flows.append(self.flows)
        self.runtime.device_flows = self.flows
        return self.flows

    def settle(self, flow_id: str) -> None:
        """Wait on the app's loop until a flow has left "pending" (its public state)."""

        async def finished() -> None:
            while True:
                flow = self.flows.get(flow_id)
                if flow is None or flow.public_dict()["state"] != "pending":
                    return
                await asyncio.sleep(0.01)

        async def wait() -> None:
            await asyncio.wait_for(finished(), 5.0)

        self.call(wait)

    def logins_started(self) -> int:
        """How many device logins asked the fake AWS endpoint for a device code."""
        return sum(url.endswith("/device_authorization") for url in self.oidc.urls)

    def close_browsers(self) -> None:
        """Close every browser this environment opened."""
        for client in self.browsers:
            client.portal = None
            client.close()


@pytest.fixture
def env(
    clean_app: Any, test_client: TestClient, platform_runtime: Any, run_sync: Any, tmp_path: Path
) -> Iterator[_Env]:
    """
    The platform runtime without an account pool (registry and device flows None).

    Args:
        clean_app: The app.
        test_client: The app's TestClient.
        platform_runtime: The active runtime.
        run_sync: The run_sync fixture.
        tmp_path: The test's directory.

    Yields:
        The _Env helper.
    """
    helper = _Env(clean_app, test_client, platform_runtime, run_sync, tmp_path)
    try:
        yield helper
    finally:
        helper.close_browsers()


@pytest.fixture
def pool_env(
    clean_app: Any, test_client: TestClient, platform_runtime: Any, run_sync: Any, tmp_path: Path
) -> Iterator[_Env]:
    """
    The platform runtime with a pool of one admin-path kiro-cli account (named
    SECRET_ACCOUNT_NAME) and device flows on the fake OIDC endpoint that stay
    pending (env.use_flows(approve=True) makes logins succeed).

    Args:
        clean_app: The app.
        test_client: The app's TestClient.
        platform_runtime: The active runtime.
        run_sync: The run_sync fixture.
        tmp_path: The test's directory.

    Yields:
        The _Env helper; env.admin_db is the admin account's database.
    """
    helper = _Env(clean_app, test_client, platform_runtime, run_sync, tmp_path)
    helper.admin_db = _kiro_db(tmp_path / "kiro" / "admin.sqlite3", REFRESH_ADMIN)
    credentials = tmp_path / "credentials.json"
    credentials.write_text(json.dumps([{"type": "sqlite", "path": str(helper.admin_db)}]))
    manager = AccountManager(str(credentials), str(tmp_path / "state.json"))
    network = _Network(manager)
    helper.manager = manager

    async def attach() -> None:
        await manager.load_credentials()
        await platform_runtime.attach_pool(manager)

    with patch.object(manager, "_initialize_account", side_effect=network.initialize), \
            patch("kiro.account_manager.fetch_usage_limits", side_effect=network.fetch):
        test_client.portal.call(attach)
        record = platform_runtime.registry.list_records()[0]
        helper.call(
            platform_runtime.registry.rename, record.id, SECRET_ACCOUNT_NAME, actor="admin"
        )
        helper.use_flows(approve=False)
        try:
            yield helper
        finally:
            # Poll tasks run on the app's loop: end them there, before it closes
            for flows in helper.created_flows:
                test_client.portal.call(flows.close)
            helper.close_browsers()


class TestMemberAccessErrors:
    """Member routes need a member session; writes need the CSRF token and Origin."""

    @pytest.mark.parametrize(("method", "path"), MEMBER_ROUTES + JOIN_MEMBER_ROUTES)
    def test_signed_out_gets_401(self, env, method, path) -> None:
        """
        What it does: Calls each member route from a browser with no session.
        Purpose: 401 login_required before anything else is read.
        """
        response = env.browser().send(method, _sample(path), {"consent": True}, csrf=False)

        _assert_error(response, 401, "login_required")

    @pytest.mark.parametrize(("method", "path"), MEMBER_ROUTES + JOIN_MEMBER_ROUTES)
    def test_admin_secret_session_gets_403_member_only(self, env, method, path) -> None:
        """
        What it does: Calls each member route with an admin-secret session (writes
        carry that session's CSRF token).
        Purpose: 403 member_only: the admin has no member pages.
        """
        admin = env.admin_browser()

        response = admin.send(method, _sample(path), {"consent": True})

        _assert_error(response, 403, "member_only")

    @pytest.mark.parametrize(
        ("method", "path"),
        [(m, p) for m, p in MEMBER_ROUTES + JOIN_MEMBER_ROUTES if m != "GET"],
    )
    def test_writes_require_csrf_and_origin(self, env, method, path) -> None:
        """
        What it does: Sends each member write without the CSRF token, with a wrong
        one, and with the right one from another Origin.
        Purpose: 403 bad_csrf, 403 bad_csrf and 403 bad_origin; nothing is audited.
        """
        _, key = env.member("Alice")
        alice = env.member_browser(key)
        path = _sample(path)
        before = len(env.audit())

        missing = alice.send(method, path, {"consent": True}, csrf=False)
        wrong = alice.client.request(
            method, path, json={"consent": True}, headers={CSRF_HEADER: "wrong-EXAMPLE"}
        )
        cross = alice.client.request(
            method, path, json={"consent": True},
            headers={CSRF_HEADER: alice.csrf, "Origin": "https://evil.example.com"},
        )

        _assert_error(missing, 403, "bad_csrf")
        _assert_error(wrong, 403, "bad_csrf")
        _assert_error(cross, 403, "bad_origin")
        assert len(env.audit()) == before

    def test_public_redeem_checks_origin(self, env) -> None:
        """
        What it does: Redeems a valid member invite from another Origin.
        Purpose: 403 bad_origin; the invite stays usable.
        """
        member, _ = env.member("Bob")
        token = env.invite("member", member.id)

        cross = env.browser().client.post(
            f"/api/invite/{token}/redeem", headers={"Origin": "https://evil.example.com"}
        )
        valid = env.browser().get(f"/api/invite/{token}")

        _assert_error(cross, 403, "bad_origin")
        assert valid.json() == {"valid": True, "name": "Bob"}

    @pytest.mark.parametrize(("method", "path"), MEMBER_ROUTES + PUBLIC_ROUTES)
    def test_platform_off_is_404(self, test_client, method, path) -> None:
        """
        What it does: Calls each route with no active platform runtime.
        Purpose: Plain 404 not_found, as for every platform route.
        """
        response = test_client.request(method, _sample(path), json={"consent": True})

        _assert_error(response, 404, "not_found")

    def test_every_route_has_its_dependency(self) -> None:
        """
        What it does: Maps every (method, path) of both routers to its dependencies
        (Ruling R23).
        Purpose: Each route carries exactly require_platform and then its own check:
        member GETs require_member and other member methods require_member_write; the
        public invite redeem checks the Origin, the join start and flow poll need a
        member session, and the two public GETs need nothing more. The tables match
        the routers exactly.
        """
        member = {k: (require_platform, *v) for k, v in MEMBER_ROUTE_DEPENDENCIES.items()}
        public = {k: (require_platform, *v) for k, v in PUBLIC_ROUTE_DEPENDENCIES.items()}

        assert _route_dependencies(member_router) == member
        assert _route_dependencies(public_router) == public
        assert set(MEMBER_ROUTE_DEPENDENCIES) == set(MEMBER_ROUTES)
        assert set(PUBLIC_ROUTE_DEPENDENCIES) == set(PUBLIC_ROUTES)
        assert all(
            v == ((require_member,) if m == "GET" else (require_member_write,))
            for (m, _), v in MEMBER_ROUTE_DEPENDENCIES.items()
        )


class TestMyUsageSuccess:
    """GET /api/me/usage."""

    def test_usage_page_numbers(self, env) -> None:
        """
        What it does: Reads the usage page of a member with allowance 500 and 190
        used, and of an unlimited member.
        Purpose: remaining 310 and percent 38; unlimited gives null remaining and
        percent; resets_at is the next UTC month start; daily has 14 days ending today.
        """
        alice, alice_key = env.member("Alice", allowance=500.0, concurrency=4)
        _, root_key = env.member("Root", allowance=None)
        env.debit(alice.id, 190.0)
        now = env.now
        env.usage_row(alice.id, 190.0, ts=now)

        limited = env.member_browser(alice_key).get("/api/me/usage")
        unlimited = env.member_browser(root_key).get("/api/me/usage")

        assert limited.status_code == 200, limited.text
        body = limited.json()
        assert set(body) == USAGE_KEYS
        assert body["name"] == "Alice"
        assert body["period"] == period_of(now)
        assert body["resets_at"] == next_reset_at(now)
        assert (body["allowance"], body["extra"], body["used"]) == (500.0, 0.0, 190.0)
        assert body["remaining"] == 310.0
        assert body["percent"] == 38
        assert body["requests_this_month"] == 1
        assert body["concurrency"] == 4
        assert len(body["daily"]) == 14
        assert body["daily"][-1] == [time.strftime("%Y-%m-%d", time.gmtime(now)), 190.0]
        other = unlimited.json()
        assert other["allowance"] is None
        assert other["percent"] is None
        assert other["remaining"] is None
        assert other["requests_this_month"] == 0
        assert all(credits == 0.0 for _, credits in other["daily"])

    @pytest.mark.parametrize(
        ("allowance", "extra", "used", "percent", "remaining"),
        [
            (500.0, 100.0, 190.0, 32, 410.0),
            (0.0, 0.0, 0.0, 0, 0.0),
            (0.0, 0.0, 3.0, 0, 0.0),
            (100.0, 0.0, 104.4, 104, 0.0),
            (3.0, 0.0, 1.0, 33, 2.0),
        ],
        ids=["with-extra", "zero-allowance", "zero-allowance-overshoot", "over-100", "rounding"],
    )
    def test_percent_edges(self, env, allowance, extra, used, percent, remaining) -> None:
        """
        What it does: Reads the usage page for extra credits, a zero allowance, use
        above the allowance and a fraction.
        Purpose: percent is round(used / (allowance + extra) * 100), 0 when both are 0,
        and not capped at 100 (the last request can overshoot); remaining stays >= 0.
        """
        member, key = env.member("Alice", allowance=allowance)
        if extra:
            env.run_sync(env.runtime.ledger.add_extra(member.id, extra, actor="admin"))
        if used:
            env.debit(member.id, used)

        body = env.member_browser(key).get("/api/me/usage").json()

        assert body["percent"] == percent
        assert body["remaining"] == pytest.approx(remaining)
        assert body["extra"] == extra

    def test_recent_requests_are_own_only(self, env) -> None:
        """
        What it does: Records 25 requests for Alice and some for Bob, then reads
        Alice's usage page.
        Purpose: recent holds Alice's 20 newest rows only, newest first, with only
        ts/model/api/stream/credits/outcome; requests and daily count hers only.
        """
        alice, alice_key = env.member("Alice")
        bob, _ = env.member("Bob")
        now = env.now
        for index in range(25):
            env.usage_row(alice.id, 1.0, ts=now - 100 + index, model=f"model-{index}")
        env.usage_row(bob.id, 7.0, ts=now, model="bob-model", account_id=1)
        env.usage_row(bob.id, 3.0, ts=now - 1, model="bob-model")

        body = env.member_browser(alice_key).get("/api/me/usage").json()

        recent = body["recent"]
        assert len(recent) == 20
        assert all(set(row) == RECENT_ROW_KEYS for row in recent)
        assert [row["model"] for row in recent] == [f"model-{i}" for i in range(24, 4, -1)]
        assert recent[0] == {
            "ts": now - 76, "model": "model-24", "api": "chat", "stream": True,
            "credits": 1.0, "outcome": "completed",
        }
        assert "bob-model" not in json.dumps(body)
        assert body["requests_this_month"] == 25
        assert sum(credits for _, credits in body["daily"]) == pytest.approx(25.0)


class TestMyKey:
    """GET /api/me/key and POST /api/me/key/reset."""

    def test_key_reset_returns_new_key_once_and_old_key_stops_working(self, env) -> None:
        """
        What it does: Alice resets her key from a signed-in browser.
        Purpose: The response holds only the new key; the old key gets 401 on
        /v1/models and the new one 200; GET /key shows the new last 4 and no
        plaintext; this browser stays signed in; the reset is audited as Alice.
        """
        alice, old_key = env.member("Alice")
        browser = env.member_browser(old_key)
        before = browser.get("/api/me/key").json()

        reset = browser.send("POST", "/api/me/key/reset")

        assert reset.status_code == 200, reset.text
        assert set(reset.json()) == {"key"}
        new_key = reset.json()["key"]
        assert new_key.startswith("sk-kg-") and new_key != old_key
        old_api = env.client.get("/v1/models", headers={"Authorization": f"Bearer {old_key}"})
        new_api = env.client.get("/v1/models", headers={"Authorization": f"Bearer {new_key}"})
        assert old_api.status_code == 401
        assert new_api.status_code == 200
        after = browser.get("/api/me/key")
        assert after.status_code == 200
        assert set(after.json()) == KEY_VIEW_KEYS
        assert after.json()["last4"] == new_key[-4:] != before["last4"]
        assert new_key not in after.text and old_key not in after.text
        assert browser.get("/api/session").json()["member"]["id"] == alice.id
        assert env.audit()[-1].actor == f"member:{alice.id}"

    def test_key_view_without_a_key_is_null(self, env) -> None:
        """
        What it does: Signs Alice in, then the admin revokes her keys without ending
        her session (directly in the service) and she reads GET /key.
        Purpose: All three fields are null.
        """
        alice, key = env.member("Alice")
        browser = env.member_browser(key)
        env.run_sync(env.runtime.members.revoke_keys(alice.id, actor="admin"))

        response = browser.get("/api/me/key")

        assert response.status_code == 200
        assert response.json() == {"last4": None, "created_at": None, "last_used_at": None}

    def test_key_view_reports_last_use(self, env) -> None:
        """
        What it does: Records a use of Alice's key (as the settle step does), then
        she reads GET /key.
        Purpose: last4, created_at and last_used_at describe her key, nothing more.
        """
        alice, key = env.member("Alice")
        browser = env.member_browser(key)
        info = env.runtime.members.key_info(alice.id)
        env.runtime.members.note_key_used(info.id, info.created_at + 5.0)

        view = browser.get("/api/me/key").json()

        assert view == {
            "last4": key[-4:], "created_at": info.created_at,
            "last_used_at": info.created_at + 5.0,
        }

    def test_disabled_member_cannot_reset(self, env) -> None:
        """
        What it does: The admin disables Alice (in the service) and her browser resets.
        Purpose: 401 login_required; she gets no new key.
        """
        alice, key = env.member("Alice")
        browser = env.member_browser(key)
        env.run_sync(env.runtime.members.set_disabled(alice.id, True, actor="admin"))

        response = browser.send("POST", "/api/me/key/reset")

        _assert_error(response, 401, "login_required")
        assert env.runtime.members.key_info(alice.id).last4 == key[-4:]


def _admin_rules(env: _Env, account_id: int) -> None:
    """Give an account every admin-only setting, so a leak would show in a response."""
    registry = env.runtime.registry
    env.call(registry.rename, account_id, "Owned label EXAMPLE", actor="admin")
    env.call(registry.set_share_cap, account_id, 42.0, actor="admin")
    env.call(registry.set_overage_allowed, account_id, False, actor="admin")


class TestConnectedAccounts:
    """GET /api/me/accounts and the owner's pause, resume, re-authorize and leave."""

    @pytest.mark.parametrize("forbidden", FORBIDDEN_KEYS)
    def test_owner_accounts_hide_admin_fields(self, pool_env, forbidden) -> None:
        """
        What it does: Olivia owns an account with a name, share cap, disallowed
        overage and a registration expiry, used by her and Bob; she reads every
        member view and pauses, resumes and re-authorizes it.
        Purpose: No response holds the forbidden key at any depth, the account
        names, the admin's account or Bob's key data; the account view keys are exact.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        bob, bob_key = env.member("Bob")
        record = env.owned_account(olivia.id, reauth_due_at=env.now + 5 * DAY)
        _admin_rules(env, record.id)
        period = period_of(env.now)
        env.runtime.registry.apply_usage(record.pool_id, period, olivia.id, 2.0)
        env.runtime.registry.apply_usage(record.pool_id, period, bob.id, 5.0)
        browser = env.member_browser(olivia_key)

        responses = [
            browser.get("/api/me/accounts"),
            browser.send("POST", f"/api/me/accounts/{record.id}/pause"),
            browser.send("POST", f"/api/me/accounts/{record.id}/resume"),
            browser.get("/api/me/usage"),
            browser.get("/api/me/key"),
        ]
        flow = browser.send("POST", f"/api/me/accounts/{record.id}/reauth")
        responses += [flow, browser.get(f"/api/me/flows/{flow.json()['id']}")]

        listing = responses[0].json()
        assert listing["is_owner"] is True
        assert [set(item) for item in listing["items"]] == [ACCOUNT_ROW_KEYS]
        for response in responses:
            assert response.status_code in (200, 201), response.text
            keys = _keys_anywhere(response.json())
            assert forbidden not in keys
            for value in (SECRET_ACCOUNT_NAME, "Owned label EXAMPLE", bob_key[-8:]):
                assert value not in response.text
        for response in responses[:3]:
            assert "name" not in _keys_anywhere(response.json())

    def test_owner_sees_usage_by_member(self, pool_env) -> None:
        """
        What it does: Olivia's account is used by Bob (5) and by her (2) this month,
        and by Bob last month; she reads GET /accounts.
        Purpose: One row with joined_at, total_credits 7 and by_member listing names,
        hers included, largest first; reauth_prompt follows the registration expiry.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        bob, _ = env.member("Bob")
        record = env.owned_account(olivia.id, reauth_due_at=env.now + 5 * DAY)
        registry = env.runtime.registry
        now = env.now
        registry.apply_usage(record.pool_id, period_of(now), bob.id, 5.0)
        registry.apply_usage(record.pool_id, period_of(now), olivia.id, 2.0)
        registry.apply_usage(record.pool_id, period_of(now - 40 * DAY), bob.id, 100.0)

        body = env.member_browser(olivia_key).get("/api/me/accounts").json()

        assert body == {
            "items": [{
                "id": record.id, "joined_at": record.created_at, "paused": False,
                "reauth_prompt": True, "total_credits": 7.0,
                "by_member": [["Bob", 5.0], ["Olivia", 2.0]],
            }],
            "is_owner": True,
        }

    def test_non_owner_sees_is_owner_false_and_cannot_pause(self, pool_env) -> None:
        """
        What it does: Bob owns nothing; he lists accounts and tries every owner action
        on Olivia's account, on the admin's account and on an unknown id.
        Purpose: Empty list with is_owner false; every action is 404 not_found with the
        same message (existence is not revealed); Olivia's account is unchanged.
        """
        env = pool_env
        olivia, _ = env.member("Olivia")
        _, bob_key = env.member("Bob")
        record = env.owned_account(olivia.id)
        admin_record = env.runtime.registry.by_pool_id(str(env.admin_db.resolve()))
        bob = env.member_browser(bob_key)

        listing = bob.get("/api/me/accounts")
        responses = []
        for account_id in (record.id, admin_record.id, 999999, 2**70):
            for method, suffix in (
                ("POST", "/pause"), ("POST", "/resume"), ("POST", "/reauth"), ("DELETE", ""),
            ):
                responses.append(bob.send(method, f"/api/me/accounts/{account_id}{suffix}"))

        assert listing.json() == {"items": [], "is_owner": False}
        for response in responses:
            _assert_error(response, 404, "not_found")
        assert len({response.json()["message"] for response in responses}) == 1
        current = env.runtime.registry.get(record.id)
        assert current is not None and current.paused is False
        assert env.runtime.registry.get(admin_record.id) is not None
        assert env.logins_started() == 0

    def test_owner_pause_resume_and_leave(self, pool_env) -> None:
        """
        What it does: Olivia pauses, resumes and leaves her account.
        Purpose: Pause and resume return the row and change the registry; leaving is
        204, deletes the gateway-owned DB file, keeps an account.leave audit row by
        her, and the account is gone from her list (a second leave is 404).
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        record = env.owned_account(olivia.id)
        db_path = Path(record.db_path)
        browser = env.member_browser(olivia_key)

        paused = browser.send("POST", f"/api/me/accounts/{record.id}/pause")
        paused_state = env.runtime.registry.get(record.id).paused
        resumed = browser.send("POST", f"/api/me/accounts/{record.id}/resume")
        left = browser.send("DELETE", f"/api/me/accounts/{record.id}")
        again = browser.send("DELETE", f"/api/me/accounts/{record.id}")

        assert paused.status_code == 200 and paused.json()["paused"] is True
        assert paused.json()["id"] == record.id
        assert paused_state is True
        assert resumed.status_code == 200 and resumed.json()["paused"] is False
        assert left.status_code == 204 and left.content == b""
        _assert_error(again, 404, "not_found")
        assert not db_path.exists()
        assert env.runtime.registry.get(record.id) is None
        assert env.manager.get_account(record.pool_id) is None
        events = [(e.actor, e.action) for e in env.audit()]
        actor = f"member:{olivia.id}"
        for action in ("account.pause", "account.resume", "account.leave"):
            assert (actor, action) in events
        assert browser.get("/api/me/accounts").json() == {"items": [], "is_owner": False}

    def test_owner_reauth_flow_polled_by_owner_only(self, pool_env) -> None:
        """
        What it does: Olivia starts a re-authorization of her account and polls it;
        Bob and the join route poll the same id; Olivia polls an admin flow's id.
        Purpose: 201 with the public flow view; only Olivia's /api/me/flows sees it
        (404 for Bob, for the join route and for the admin's flow).
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        _, bob_key = env.member("Bob")
        record = env.owned_account(olivia.id)
        admin_flow = env.call(env.flows.start, purpose="admin_add", actor="admin")
        browser = env.member_browser(olivia_key)

        started = browser.send("POST", f"/api/me/accounts/{record.id}/reauth")
        flow_id = started.json()["id"]
        own = browser.get(f"/api/me/flows/{flow_id}")
        by_bob = env.member_browser(bob_key).get(f"/api/me/flows/{flow_id}")
        via_join = browser.get(f"/api/join/token-EXAMPLE/flows/{flow_id}")
        admins = browser.get(f"/api/me/flows/{admin_flow.id}")

        assert started.status_code == 201, started.text
        assert set(started.json()) == PUBLIC_FLOW_KEYS
        assert started.json()["state"] == "pending"
        assert env.flows.get(flow_id).purpose == "reauth"
        assert env.flows.get(flow_id).account_id == record.id
        assert own.json() == started.json()
        _assert_error(by_bob, 404, "not_found")
        _assert_error(via_join, 404, "not_found")
        _assert_error(admins, 404, "not_found")

    def test_reauth_errors(self, pool_env) -> None:
        """
        What it does: Olivia re-authorizes twice while the first is pending, then with
        device login not configured, then while AWS cannot be reached.
        Purpose: 400 invalid_input (already in progress), 503 login_unavailable, and
        502 login_unavailable; no secret appears in any message.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        record = env.owned_account(olivia.id)
        browser = env.member_browser(olivia_key)
        path = f"/api/me/accounts/{record.id}/reauth"
        assert browser.send("POST", path).status_code == 201

        second = browser.send("POST", path)
        env.call(env.flows.close)
        unconfigured_settings = replace(env.runtime.settings, sso_start_url="")
        with patch.object(env.runtime, "settings", unconfigured_settings):
            env.use_flows(approve=False, settings=unconfigured_settings)
            unconfigured = browser.send("POST", path)
        env.use_flows(approve=False)

        async def unreachable(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            raise httpx.ConnectError("connection failed (test)", request=httpx.Request("POST", url))

        env.oidc.post = unreachable
        aws_down = browser.send("POST", path)

        _assert_error(second, 400, "invalid_input")
        assert "already in progress" in second.json()["message"]
        _assert_error(unconfigured, 503, "login_unavailable")
        _assert_error(aws_down, 502, "login_unavailable")
        assert CLIENT_SECRET not in aws_down.text

    def test_accounts_without_pool_is_503(self, env) -> None:
        """
        What it does: Calls the account routes before the pool is attached.
        Purpose: 503 pool_unavailable.
        """
        _, key = env.member("Olivia")
        browser = env.member_browser(key)

        responses = [
            browser.get("/api/me/accounts"),
            browser.send("POST", "/api/me/accounts/1/pause"),
            browser.send("POST", "/api/me/accounts/1/reauth"),
            browser.send("DELETE", "/api/me/accounts/1"),
            browser.get("/api/me/flows/flow-EXAMPLE"),
        ]

        for response in responses:
            _assert_error(response, 503, "pool_unavailable")

    @pytest.mark.parametrize("account_id", ["abc", "1.5", "-1"])
    def test_malformed_account_id(self, pool_env, account_id) -> None:
        """
        What it does: Pauses an account id that is not a positive integer.
        Purpose: 400 invalid_input or 404 not_found; never 500.
        """
        _, key = pool_env.member("Olivia")

        response = pool_env.member_browser(key).send(
            "POST", f"/api/me/accounts/{account_id}/pause"
        )

        assert response.status_code in (400, 404), response.text
        assert response.json()["error"] in ("invalid_input", "not_found")


async def _asgi_status(app: Any, method: str, path: str, ip: str) -> int:
    """
    Send one request straight to the ASGI app (no TestClient), on the caller's loop.

    Args:
        app: The ASGI app.
        method: HTTP method.
        path: Request path.
        ip: Client address.

    Returns:
        The response status.
    """
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"", "headers": [(b"host", b"testserver")],
        "client": (ip, 50000), "server": ("testserver", 80),
    }
    status: List[int] = []

    async def receive() -> Dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status.append(message["status"])

    await app(scope, receive, send)
    return status[0]


async def _concurrent_lookups(env: "_Env", method: str, paths: List[str], ip: str) -> List[int]:
    """
    Send token lookups at once, holding every invite peek until each request
    has either reached the peek or finished without it.

    The hold makes the race deterministic: no lookup completes before all of
    them passed the throttle check.

    Args:
        env: The test env.
        method: HTTP method of every request.
        paths: One request per path.
        ip: Client address of every request.

    Returns:
        The statuses, in path order.
    """
    invites = env.runtime.invites
    real_peek = invites.peek
    all_in = asyncio.Event()
    counts = {"entered": 0, "done": 0}

    def check_all_in() -> None:
        if counts["entered"] + counts["done"] >= len(paths):
            all_in.set()

    async def held_peek(token: str, kind: str) -> Any:
        counts["entered"] += 1
        check_all_in()
        await asyncio.wait_for(all_in.wait(), timeout=5)
        return await real_peek(token, kind)

    async def one(path: str) -> int:
        try:
            return await _asgi_status(env.app, method, path, ip)
        finally:
            counts["done"] += 1
            check_all_in()

    with patch.object(invites, "peek", side_effect=held_peek):
        return list(await asyncio.gather(*(one(path) for path in paths)))


class TestInvites:
    """GET /api/invite/{token} and POST /api/invite/{token}/redeem."""

    def test_invite_peek_and_redeem_once(self, env) -> None:
        """
        What it does: Bob's browser peeks and redeems his invite, redeems it again,
        and peeks it after use; another IP then peeks bad tokens.
        Purpose: The peek shows only valid and name; the redeem returns the key once,
        the member and a CSRF token and signs the browser in as Bob (the key works);
        the second redeem is 410; the sixth bad token from one IP gets 429.
        """
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        browser = env.browser()

        peek = browser.get(f"/api/invite/{token}")
        redeemed = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        again = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        used_peek = browser.get(f"/api/invite/{token}")
        session = browser.get("/api/session")

        assert peek.json() == {"valid": True, "name": "Bob"}
        assert redeemed.status_code == 200, redeemed.text
        body = redeemed.json()
        assert set(body) == {"key", "member", "csrf_token"}
        assert body["member"] == {"id": bob.id, "name": "Bob"}
        assert body["key"].startswith("sk-kg-")
        assert "httponly" in redeemed.headers["set-cookie"].lower()
        assert session.json()["role"] == "member"
        assert session.json()["member"]["id"] == bob.id
        assert session.json()["csrf_token"] == body["csrf_token"]
        api = env.client.get("/v1/models", headers={"Authorization": f"Bearer {body['key']}"})
        assert api.status_code == 200
        _assert_error(again, 410, "invite_invalid")
        assert used_peek.json() == {"valid": False, "name": None}

        stranger = env.browser(ip=OTHER_IP)
        bad = [stranger.get(f"/api/invite/bad-token-{i}") for i in range(LOGIN_FAILURE_LIMIT)]
        sixth = stranger.get("/api/invite/bad-token-last")
        assert all(r.json() == {"valid": False, "name": None} for r in bad)
        _assert_error(sixth, 429, "too_many_attempts")
        assert int(sixth.headers["retry-after"]) >= 1

    def test_throttle_blocks_valid_tokens_and_member_login(self, env) -> None:
        """
        What it does: One IP fails five token lookups (peeks and redeems), then
        peeks and redeems a valid invite and signs in with a valid key.
        Purpose: All three get 429 (token lookups share the member-login count);
        the valid invite stays unused; another IP is not affected.
        """
        bob, _ = env.member("Bob")
        _, alice_key = env.member("Alice")
        token = env.invite("member", bob.id)
        stranger = env.browser(ip=OTHER_IP)
        for index in range(3):
            stranger.get(f"/api/invite/bad-{index}")
        for index in range(2):
            _assert_error(
                stranger.send("POST", f"/api/invite/bad-{index}/redeem", csrf=False),
                410, "invite_invalid",
            )

        peek = stranger.get(f"/api/invite/{token}")
        redeem = stranger.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        login = stranger.client.post("/api/login/member", json={"key": alice_key})

        _assert_error(peek, 429, "too_many_attempts")
        _assert_error(redeem, 429, "too_many_attempts")
        _assert_error(login, 429, "too_many_attempts")
        assert env.runtime.throttle.retry_after(OTHER_IP, THROTTLE_MEMBER) is not None
        assert env.browser().get(f"/api/invite/{token}").json()["valid"] is True

    @pytest.mark.parametrize(
        "method, suffix", [("GET", ""), ("POST", "/redeem")], ids=["peek", "redeem"]
    )
    def test_concurrent_burst_is_limited_at_the_sixth_lookup(self, env, method, suffix) -> None:
        """
        What it does: Sends seven bad token lookups from one IP at once, every peek
                      held until all seven passed the throttle check or finished.
        Purpose: Each lookup counts before its first await, so only five reach the
                 peek and the sixth and seventh get 429; a later lookup is still 429.
        """
        paths = [f"/api/invite/bad-burst-{i}{suffix}" for i in range(LOGIN_FAILURE_LIMIT + 2)]

        statuses = env.call(_concurrent_lookups, env, method, paths, OTHER_IP)

        bad_status = 200 if method == "GET" else 410
        assert sorted(statuses) == [bad_status] * LOGIN_FAILURE_LIMIT + [429, 429]
        _assert_error(env.browser(ip=OTHER_IP).get("/api/invite/bad-after"), 429,
                      "too_many_attempts")

    def test_concurrent_valid_lookups_are_not_counted_afterwards(self, env) -> None:
        """
        What it does: Three bad lookups, then two concurrent valid peeks, then
                      two more bad lookups from the same IP.
        Purpose: A valid lookup counts only while in flight: once it found the token
                 its attempt is undone, so the next bad lookup is the fourth failure
                 and the sixth failure is the one refused.
        """
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        stranger = env.browser(ip=OTHER_IP)
        for index in range(3):
            stranger.get(f"/api/invite/bad-{index}")

        statuses = env.call(
            _concurrent_lookups, env, "GET", [f"/api/invite/{token}"] * 2, OTHER_IP
        )
        fourth = stranger.get("/api/invite/bad-3")
        fifth = stranger.get("/api/invite/bad-4")
        sixth = stranger.get("/api/invite/bad-5")

        assert statuses == [200, 200]
        assert fourth.json()["valid"] is False and fifth.json()["valid"] is False
        _assert_error(sixth, 429, "too_many_attempts")

    def test_valid_peek_does_not_reset_the_throttle(self, env) -> None:
        """
        What it does: Four bad peeks, one valid peek, one more bad peek, then a sixth.
        Purpose: A valid token never clears the failures (it could be replayed to
        reset them), so the next lookup gets 429.
        """
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        stranger = env.browser(ip=OTHER_IP)
        for index in range(LOGIN_FAILURE_LIMIT - 1):
            stranger.get(f"/api/invite/bad-{index}")

        valid = stranger.get(f"/api/invite/{token}")
        last_bad = stranger.get("/api/invite/bad-last")
        blocked = stranger.get(f"/api/invite/{token}")

        assert valid.json()["valid"] is True
        assert last_bad.json()["valid"] is False
        _assert_error(blocked, 429, "too_many_attempts")

    def test_invite_for_disabled_member_is_invalid(self, env) -> None:
        """
        What it does: The admin disables Bob after inviting him; Bob peeks and redeems.
        Purpose: The peek reports invalid, the redeem is 410 and issues no key.
        """
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        env.run_sync(env.runtime.members.revoke_keys(bob.id, actor="admin"))
        env.run_sync(env.runtime.members.set_disabled(bob.id, True, actor="admin"))
        browser = env.browser()

        peek = browser.get(f"/api/invite/{token}")
        redeem = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)

        assert peek.json() == {"valid": False, "name": None}
        _assert_error(redeem, 410, "invite_invalid")
        assert env.runtime.members.key_info(bob.id) is None
        assert "set-cookie" not in redeem.headers

    def test_log_lines_name_what_was_refused(self, env) -> None:
        """
        What it does: Peeks and redeems an invite of a disabled member, peeks a bad
        token, then gets throttled on a token lookup and on a member login.
        Purpose: A disabled member's invite is logged as such (not as unknown, used or
        expired), and each throttle line says whether it refused a token lookup or a login.
        """
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        env.run_sync(env.runtime.members.set_disabled(bob.id, True, actor="admin"))
        browser = env.browser()
        stranger = env.browser(ip=OTHER_IP)

        with _capture_logs() as disabled_lines:
            browser.get(f"/api/invite/{token}")
            browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        with _capture_logs() as unknown_lines:
            browser.get("/api/invite/bad-token-EXAMPLE")
        for index in range(LOGIN_FAILURE_LIMIT):
            stranger.get(f"/api/invite/bad-{index}")
        with _capture_logs() as lookup_lines:
            _assert_error(stranger.get("/api/invite/bad-last"), 429, "too_many_attempts")
        with _capture_logs() as login_lines:
            refused = stranger.client.post("/api/login/member", json={"key": "sk-kg-EXAMPLE"})
            _assert_error(refused, 429, "too_many_attempts")

        disabled_text = "\n".join(disabled_lines)
        assert disabled_text.count("member invite for a disabled member") == 2
        assert "unknown, used or expired" not in disabled_text
        assert "unknown, used or expired member invite" in "\n".join(unknown_lines)
        assert f"Refused a token lookup from {OTHER_IP}" in "\n".join(lookup_lines)
        assert "Refused a login" not in "\n".join(lookup_lines)
        assert f"Refused a login from {OTHER_IP}" in "\n".join(login_lines)

    def _session_count(self, env: "_Env") -> int:
        """Number of web session rows."""
        return env.run_sync(env.runtime.store.run(
            lambda conn: conn.execute("SELECT COUNT(*) FROM web_sessions").fetchone()[0]
        ))

    def test_session_store_failure_consumes_nothing(self, env) -> None:
        """
        What it does: Redeems Bob's invite while creating the web session fails.
        Purpose: The session comes first, so its failure leaves the invite unused and
                 issues no key (no shown-once key is lost); a retry then succeeds.
        """
        bob, _ = env.member("Bob")
        env.run_sync(env.runtime.members.revoke_keys(bob.id, actor="admin"))
        token = env.invite("member", bob.id)
        browser = env.browser()
        failure = sqlite3.OperationalError("disk I/O error (test)")

        with patch.object(env.runtime.sessions, "create", side_effect=failure):
            with pytest.raises(sqlite3.OperationalError):
                browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)

        assert env.runtime.members.key_info(bob.id) is None
        assert browser.get(f"/api/invite/{token}").json()["valid"] is True
        retry = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        assert retry.status_code == 200, retry.text
        assert env.runtime.members.key_info(bob.id) is not None

    @pytest.mark.parametrize("outcome", ["refused", "raised"])
    def test_redeem_failure_after_the_session_revokes_it(self, env, outcome) -> None:
        """
        What it does: Redeems Bob's invite while the consume step returns None (the
                      invite was used meanwhile) or raises a store error.
        Purpose: The session made for the redeem is revoked, no cookie is set, and no
                 key is issued; a refused redeem is 410 invite_invalid.
        """
        bob, _ = env.member("Bob")
        env.run_sync(env.runtime.members.revoke_keys(bob.id, actor="admin"))
        token = env.invite("member", bob.id)
        browser = env.browser()
        before = self._session_count(env)
        effect: Any = None if outcome == "refused" else sqlite3.OperationalError("locked (test)")
        consume = AsyncMock(return_value=None, side_effect=effect)

        with patch("kiro.platform.routes_member.redeem_member_invite", consume):
            if outcome == "refused":
                response = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
                _assert_error(response, 410, "invite_invalid")
                assert "set-cookie" not in response.headers
            else:
                with pytest.raises(sqlite3.OperationalError):
                    browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)

        consume.assert_awaited_once()
        assert self._session_count(env) == before
        assert env.runtime.members.key_info(bob.id) is None
        _assert_error(browser.get("/api/session"), 401, "login_required")

    def test_account_invite_is_not_a_member_invite(self, env) -> None:
        """
        What it does: Peeks and redeems an account (join) invite on the invite routes.
        Purpose: Invalid and 410; the join invite stays usable.
        """
        olivia, _ = env.member("Olivia")
        token = env.invite("account", olivia.id)
        browser = env.browser()

        peek = browser.get(f"/api/invite/{token}")
        redeem = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)

        assert peek.json() == {"valid": False, "name": None}
        _assert_error(redeem, 410, "invite_invalid")
        assert browser.get(f"/api/join/{token}").json()["valid"] is True

    def test_redeem_replaces_a_previous_session(self, env) -> None:
        """
        What it does: A browser signed in as Alice redeems Bob's invite.
        Purpose: The browser is now Bob; Alice's old session id no longer works.
        """
        _, alice_key = env.member("Alice")
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        browser = env.member_browser(alice_key)
        old_cookie = dict(browser.client.cookies)

        redeemed = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        stale = env.browser()
        stale.client.cookies.update(old_cookie)

        assert redeemed.status_code == 200
        assert browser.get("/api/session").json()["member"]["id"] == bob.id
        _assert_error(stale.get("/api/session"), 401, "login_required")

    @pytest.mark.parametrize("outcome", ["refused", "raised"])
    def test_failed_redeem_keeps_the_previous_session(self, env, outcome) -> None:
        """
        What it does: A browser signed in as Alice redeems Bob's valid invite while the
                      consume step returns None (used meanwhile) or raises.
        Purpose: The browser stays signed in as Alice with the same cookie and CSRF
                 token; only the session made for the redeem is removed.
        """
        _, alice_key = env.member("Alice")
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        browser = env.member_browser(alice_key)
        cookie = dict(browser.client.cookies)
        before = self._session_count(env)
        effect: Any = None if outcome == "refused" else sqlite3.OperationalError("locked (test)")
        consume = AsyncMock(return_value=None, side_effect=effect)

        with patch("kiro.platform.routes_member.redeem_member_invite", consume):
            if outcome == "refused":
                response = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
                _assert_error(response, 410, "invite_invalid")
            else:
                with pytest.raises(sqlite3.OperationalError):
                    browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)

        session = browser.get("/api/session")
        assert session.status_code == 200, session.text
        assert session.json()["member"]["name"] == "Alice"
        assert session.json()["csrf_token"] == browser.csrf
        assert dict(browser.client.cookies) == cookie
        assert self._session_count(env) == before

    def test_previous_session_revoke_failure_still_returns_the_key(self, env) -> None:
        """
        What it does: A signed-in browser redeems an invite while ending its previous
                      session fails in the store.
        Purpose: The key is already issued, so the response still carries it and the
                 new session; the failure is logged, not raised.
        """
        _, alice_key = env.member("Alice")
        bob, _ = env.member("Bob")
        token = env.invite("member", bob.id)
        browser = env.member_browser(alice_key)
        failure = sqlite3.OperationalError("disk I/O error (test)")

        with patch.object(env.runtime.sessions, "revoke", side_effect=failure), \
                _capture_logs() as messages:
            redeemed = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)

        assert redeemed.status_code == 200, redeemed.text
        assert redeemed.json()["key"].startswith("sk-kg-")
        assert browser.get("/api/session").json()["member"]["id"] == bob.id
        assert any("previous web session" in message for message in messages)

    @pytest.mark.parametrize(
        "token", ["x" * 300, "%E2%9C%93" * 3, "a%20b", "%00", "a.b"],
        ids=["oversized", "non-ascii", "space", "nul", "dot"],
    )
    def test_malformed_tokens_are_invalid(self, env, token) -> None:
        """
        What it does: Peeks and redeems odd token values on the invite and join routes.
        Purpose: Invalid and 410, never 500; each counts toward the throttle.
        """
        browser = env.browser(ip=OTHER_IP)

        peek = browser.get(f"/api/invite/{token}")
        redeem = browser.send("POST", f"/api/invite/{token}/redeem", csrf=False)
        join = browser.get(f"/api/join/{token}")

        assert peek.json() == {"valid": False, "name": None}
        _assert_error(redeem, 410, "invite_invalid")
        assert join.json() == {"valid": False, "needs_login": True, "member_matches": False}
        # Exactly three failures counted: one more is allowed, the fifth blocks
        throttle = env.runtime.throttle
        throttle.record_failure(OTHER_IP, THROTTLE_MEMBER)
        assert throttle.retry_after(OTHER_IP, THROTTLE_MEMBER) is None
        throttle.record_failure(OTHER_IP, THROTTLE_MEMBER)
        assert throttle.retry_after(OTHER_IP, THROTTLE_MEMBER) is not None

    def test_tokens_never_reach_the_logs(self, pool_env) -> None:
        """
        What it does: Peeks, redeems, peeks a join invite and starts and polls a join,
        then fails a peek, capturing every log line.
        Purpose: No line holds an invite token; the redeem and join lines name the
        invite id instead.
        """
        env = pool_env
        bob, _ = env.member("Bob")
        olivia, olivia_key = env.member("Olivia")
        member_token = env.invite("member", bob.id)
        join_token = env.invite("account", olivia.id)
        member_invite = env.run_sync(env.runtime.invites.peek(member_token, "member"))
        join_invite = env.run_sync(env.runtime.invites.peek(join_token, "account"))
        olivia_browser = env.member_browser(olivia_key)

        with _capture_logs() as messages:
            browser = env.browser()
            browser.get(f"/api/invite/{member_token}")
            browser.send("POST", f"/api/invite/{member_token}/redeem", csrf=False)
            browser.send("POST", f"/api/invite/{member_token}/redeem", csrf=False)
            olivia_browser.get(f"/api/join/{join_token}")
            started = olivia_browser.send("POST", f"/api/join/{join_token}/start", {"consent": True})
            olivia_browser.get(f"/api/join/{join_token}/flows/{started.json()['id']}")
            browser.get("/api/join/bad-token-EXAMPLE")

        text = "\n".join(messages)
        assert member_token not in text and join_token not in text
        assert "bad-token-EXAMPLE" not in text
        assert f"invite {member_invite.id}" in text
        assert f"invite {join_invite.id}" in text


class TestJoin:
    """The owner's self-service join: /api/join/{token}, start and poll."""

    def test_join_requires_matching_member_and_consent(self, pool_env) -> None:
        """
        What it does: Olivia's join invite is checked with no session, with Bob's
        session and with hers; each start check is hit in turn.
        Purpose: needs_login without a session; member_matches false for Bob and his
        start is 403 wrong_member; consent false, a body without it, or no body at all
        is 400 consent_required;
        unconfigured device login is 503 login_unavailable; AWS is never called.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        _, bob_key = env.member("Bob")
        token = env.invite("account", olivia.id)
        path = f"/api/join/{token}/start"
        bob = env.member_browser(bob_key)
        browser = env.member_browser(olivia_key)
        calls: List[str] = []
        original_post = env.oidc.post

        async def counting_post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            calls.append(url)
            return await original_post(url, body, timeout)

        env.oidc.post = counting_post

        anonymous = env.browser().get(f"/api/join/{token}")
        as_bob = bob.get(f"/api/join/{token}")
        as_olivia = browser.get(f"/api/join/{token}")
        bob_start = bob.send("POST", path, {"consent": True})
        no_consent = browser.send("POST", path, {"consent": False})
        missing = browser.send("POST", path, {})
        no_body = browser.send("POST", path)
        unconfigured_settings = replace(env.runtime.settings, sso_start_url="")
        with patch.object(env.runtime, "settings", unconfigured_settings):
            unconfigured = browser.send("POST", path, {"consent": True})

        assert anonymous.json() == {"valid": True, "needs_login": True, "member_matches": False}
        assert as_bob.json() == {"valid": True, "needs_login": False, "member_matches": False}
        assert as_olivia.json() == {"valid": True, "needs_login": False, "member_matches": True}
        _assert_error(bob_start, 403, "wrong_member")
        _assert_error(no_consent, 400, "consent_required")
        _assert_error(missing, 400, "consent_required")
        _assert_error(no_body, 400, "consent_required")
        _assert_error(unconfigured, 503, "login_unavailable")
        assert calls == []
        assert env.logins_started() == 0
        assert browser.get(f"/api/join/{token}").json()["valid"] is True

    def test_start_checks_run_in_order(self, pool_env) -> None:
        """
        What it does: Starts with every check failing at once: a bad token from the
        wrong member without consent, then a valid token from the wrong member without
        consent, then the right member without consent and device login unconfigured.
        Purpose: 410, then 403, then 400: the first failed check wins.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        _, bob_key = env.member("Bob")
        token = env.invite("account", olivia.id)
        bob = env.member_browser(bob_key)
        browser = env.member_browser(olivia_key)
        unconfigured_settings = replace(env.runtime.settings, sso_start_url="")

        with patch.object(env.runtime, "settings", unconfigured_settings):
            bad_token = bob.send("POST", "/api/join/bad-token-EXAMPLE/start", {"consent": False})
            wrong = bob.send("POST", f"/api/join/{token}/start", {"consent": False})
            consent = browser.send("POST", f"/api/join/{token}/start", {"consent": False})

        _assert_error(bad_token, 410, "invite_invalid")
        _assert_error(wrong, 403, "wrong_member")
        _assert_error(consent, 400, "consent_required")

    @pytest.mark.parametrize(
        "body", [{"consent": "yes"}, {"consent": 1}, {"consent": True, "extra": 1}, [True]],
        ids=["string", "number", "unknown-field", "not-an-object"],
    )
    def test_start_body_validation(self, pool_env, body) -> None:
        """
        What it does: Starts with a consent that is not a JSON boolean, an unknown
        field, and a non-object body.
        Purpose: 400 invalid_input; no flow starts.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        token = env.invite("account", olivia.id)

        response = env.member_browser(olivia_key).send("POST", f"/api/join/{token}/start", body)

        _assert_error(response, 400, "invalid_input")
        assert env.logins_started() == 0

    def test_join_peek_of_bad_token_counts_toward_throttle(self, pool_env) -> None:
        """
        What it does: Five bad join peeks from one IP, then a valid join peek and a
        start with the valid token from a member signed in elsewhere.
        Purpose: The sixth lookup and the start are 429 (bad starts count too).
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        token = env.invite("account", olivia.id)
        browser = env.member_browser(olivia_key, ip=OTHER_IP)
        for index in range(LOGIN_FAILURE_LIMIT - 1):
            assert browser.get(f"/api/join/bad-{index}").json() == {
                "valid": False, "needs_login": False, "member_matches": False,
            }
        _assert_error(
            browser.send("POST", "/api/join/bad-start/start", {"consent": True}),
            410, "invite_invalid",
        )

        peek = browser.get(f"/api/join/{token}")
        start = browser.send("POST", f"/api/join/{token}/start", {"consent": True})

        _assert_error(peek, 429, "too_many_attempts")
        _assert_error(start, 429, "too_many_attempts")
        assert env.logins_started() == 0

    def test_join_flow_success_reports_next_page(self, pool_env) -> None:
        """
        What it does: Olivia consents and starts; the fake AWS login succeeds at the
        first poll; she polls, lists her accounts and starts again with the same link.
        Purpose: 201 with the public flow view; the poll ends succeeded with next
        "/me#accounts"; the new account is hers (gateway-owned, owner_login) and shows
        in GET /api/me/accounts; the invite is used, so a second start is 410.
        """
        env = pool_env
        env.use_flows(approve=True)
        olivia, olivia_key = env.member("Olivia")
        token = env.invite("account", olivia.id)
        browser = env.member_browser(olivia_key)

        started = browser.send("POST", f"/api/join/{token}/start", {"consent": True})
        flow_id = started.json()["id"]
        env.settle(flow_id)
        polled = browser.get(f"/api/join/{token}/flows/{flow_id}")
        accounts = browser.get("/api/me/accounts").json()
        second = browser.send("POST", f"/api/join/{token}/start", {"consent": True})

        assert started.status_code == 201, started.text
        assert set(started.json()) == PUBLIC_FLOW_KEYS
        assert env.logins_started() == 1
        assert polled.status_code == 200
        assert polled.json()["state"] == "succeeded"
        assert polled.json()["next"] == "/me#accounts"
        assert set(polled.json()) == PUBLIC_FLOW_KEYS | {"next"}
        flow = env.flows.get(flow_id)
        assert (flow.purpose, flow.actor, flow.owner_member_id) == (
            "owner_join", f"member:{olivia.id}", olivia.id,
        )
        record = env.runtime.registry.get(flow.result_account_id)
        assert record.owner_member_id == olivia.id and record.source == "owner_login"
        assert accounts["is_owner"] is True
        assert [item["id"] for item in accounts["items"]] == [record.id]
        _assert_error(second, 410, "invite_invalid")
        assert browser.get(f"/api/join/{token}").json()["valid"] is False
        assert browser.get("/api/session").json()["member"]["is_owner"] is True

    def test_pending_flow_has_no_next(self, pool_env) -> None:
        """
        What it does: Olivia starts a join that stays pending and polls it.
        Purpose: state pending and no "next" key; a second start while it is pending
        is 400 invalid_input (one login at a time).
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        token = env.invite("account", olivia.id)
        browser = env.member_browser(olivia_key)

        started = browser.send("POST", f"/api/join/{token}/start", {"consent": True})
        polled = browser.get(f"/api/join/{token}/flows/{started.json()['id']}")
        second = browser.send("POST", f"/api/join/{token}/start", {"consent": True})

        assert polled.json() == started.json()
        assert polled.json()["state"] == "pending"
        _assert_error(second, 400, "invalid_input")

    def test_join_flow_poll_by_other_member_404(self, pool_env) -> None:
        """
        What it does: Olivia starts a join; Bob polls its id on the join route and on
        /api/me/flows; Olivia polls an admin flow and an unknown id on the join route.
        Purpose: 404 not_found for every one of them; her own polls (join route and
        /api/me/flows) work.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        _, bob_key = env.member("Bob")
        token = env.invite("account", olivia.id)
        admin_flow = env.call(env.flows.start, purpose="admin_add", actor="admin")
        browser = env.member_browser(olivia_key)
        bob = env.member_browser(bob_key)

        started = browser.send("POST", f"/api/join/{token}/start", {"consent": True})
        flow_id = started.json()["id"]
        responses = [
            bob.get(f"/api/join/{token}/flows/{flow_id}"),
            bob.get(f"/api/me/flows/{flow_id}"),
            browser.get(f"/api/join/{token}/flows/{admin_flow.id}"),
            browser.get(f"/api/join/{token}/flows/no-such-flow"),
        ]

        assert browser.get(f"/api/join/{token}/flows/{flow_id}").status_code == 200
        assert browser.get(f"/api/me/flows/{flow_id}").json()["id"] == flow_id
        for response in responses:
            _assert_error(response, 404, "not_found")

    def test_join_without_pool_is_503(self, env) -> None:
        """
        What it does: Olivia starts a valid join before the pool is attached.
        Purpose: 503 pool_unavailable, after the token, member and consent checks.
        """
        olivia, olivia_key = env.member("Olivia")
        token = env.invite("account", olivia.id)
        browser = env.member_browser(olivia_key)

        no_consent = browser.send("POST", f"/api/join/{token}/start", {"consent": False})
        response = browser.send("POST", f"/api/join/{token}/start", {"consent": True})

        _assert_error(no_consent, 400, "consent_required")
        _assert_error(response, 503, "pool_unavailable")

    def test_aws_unreachable_is_502(self, pool_env) -> None:
        """
        What it does: AWS cannot be reached when Olivia starts a join.
        Purpose: 502 login_unavailable; the invite stays usable for a retry.
        """
        env = pool_env
        olivia, olivia_key = env.member("Olivia")
        token = env.invite("account", olivia.id)

        async def unreachable(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
            raise httpx.ConnectError("connection failed (test)", request=httpx.Request("POST", url))

        env.oidc.post = unreachable
        browser = env.member_browser(olivia_key)

        response = browser.send("POST", f"/api/join/{token}/start", {"consent": True})

        _assert_error(response, 502, "login_unavailable")
        assert browser.get(f"/api/join/{token}").json()["valid"] is True
