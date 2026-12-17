# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.routes_admin: the admin JSON API.

Requests go through the real app (test_client) with an active platform
runtime. The admin signs in with the admin secret and sends the session's CSRF
token on every write. The account pool is a real AccountManager on tmp files
with account initialization and usage queries stubbed, and device logins talk
to a scripted fake OIDC ``post``, so no test makes a network call.
"""

import asyncio
import contextlib
import functools
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest.mock import MagicMock, patch

import fastapi.routing
import httpx
import pytest
from fastapi.testclient import TestClient

from kiro import config
from kiro.account_manager import QUOTA_EXHAUSTED, AccountManager
from kiro.platform.audit import list_audit, record_audit
from kiro.platform.device_auth import DeviceFlowManager, OidcClient
from kiro.platform.invites import INVITE_TTL_SECONDS, redeem_member_invite
from kiro.platform.members import MAX_CONCURRENCY
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.routes_admin import router as admin_router
from kiro.platform.sessions import (
    CSRF_HEADER,
    require_admin,
    require_admin_write,
    require_platform,
)
from kiro.usage_limits import UsageLimitsError, UsageSnapshot

DAY = 86400.0
CLIENT_SECRET = "client-secret-EXAMPLE-0001"
DEVICE_CODE = "device-code-EXAMPLE-0001"
USER_CODE = "ABCD-EFGH"
VERIFICATION_URI = "https://device.sso.us-east-1.amazonaws.com/"
REFRESH_A = "refresh-token-EXAMPLE-a"
REFRESH_B = "refresh-token-EXAMPLE-b"
REFRESH_OWNED = "refresh-token-EXAMPLE-owned"
REGISTRATION_SECRET = "registration-secret-EXAMPLE"


def _assert_error(response: Any, status: int, code: str) -> None:
    """The response is the platform error shape with this status and code."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == code
    assert isinstance(body["message"], str) and body["message"]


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


def _snapshot(*, current: float = 10.0, overage_enabled: bool = True) -> UsageSnapshot:
    """A usage snapshot: 1000 included credits plus a 500-credit overage cap."""
    return UsageSnapshot(
        current_usage=current,
        usage_limit=1000.0,
        overage_cap=500.0,
        overage_enabled=overage_enabled,
        next_reset_at=time.time() + 20 * DAY,
        user_id_hash=None,
        fetched_at=time.time(),
    )


class _Network:
    """Stubs for account initialization and usage queries on one manager."""

    def __init__(self, manager: AccountManager) -> None:
        """
        Args:
            manager: The manager whose network calls are stubbed.
        """
        self.manager = manager
        self.snapshot: Optional[UsageSnapshot] = None
        self.fetches = 0

    async def initialize(self, account_id: str) -> bool:
        """Stand-in for AccountManager._initialize_account."""
        self.manager.get_account(account_id).auth_manager = MagicMock()
        return True

    async def fetch(self, auth_manager: Any) -> UsageSnapshot:
        """Stand-in for fetch_usage_limits."""
        self.fetches += 1
        if self.snapshot is None:
            raise UsageLimitsError("usage query failed (test)")
        return self.snapshot


class _FakeOidc:
    """A fake AWS OIDC endpoint: registration and device authorization succeed,
    CreateToken always answers authorization_pending."""

    def __init__(self) -> None:
        """Start with a working endpoint."""
        self.fail_register = False
        # Every endpoint URL called, in order: no URL means AWS was not called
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
            if self.fail_register:
                return httpx.Response(503, content=b"unavailable", request=request)
            return httpx.Response(200, json={
                "clientId": "client-EXAMPLE",
                "clientSecret": CLIENT_SECRET,
                "clientSecretExpiresAt": int(time.time() + 90 * DAY),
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
        return httpx.Response(400, json={"error": "authorization_pending"}, request=request)


async def _sleep_forever(delay: float) -> None:
    """A poll sleep that only ends by cancellation, so flows stay pending."""
    await asyncio.get_running_loop().create_future()


class _Admin:
    """A signed-in admin browser, the platform runtime and the stubbed pool."""

    def __init__(
        self,
        client: TestClient,
        runtime: Any,
        run_sync: Any,
        tmp_path: Path,
    ) -> None:
        """
        Args:
            client: The signed-in client.
            runtime: The active platform runtime.
            run_sync: The run_in_thread helper.
            tmp_path: Per-test directory.
        """
        self.client = client
        self.runtime = runtime
        self.run_sync = run_sync
        self.tmp_path = tmp_path
        self.csrf = ""
        self.manager: Optional[AccountManager] = None
        self.network: Optional[_Network] = None
        self.oidc = _FakeOidc()
        self.flows: Optional[DeviceFlowManager] = None

    @property
    def now(self) -> float:
        """The runtime's current time (frozen by platform_clock)."""
        return self.runtime.clock()

    # --- requests ---

    def login(self) -> None:
        """Sign in with the admin secret and keep the CSRF token."""
        response = self.client.post(
            "/api/login/admin", json={"secret": self.runtime.settings.admin_secret}
        )
        assert response.status_code == 200, response.text
        self.csrf = response.json()["csrf_token"]

    def get(self, path: str, **kwargs: Any) -> Any:
        """GET /api/admin<path>."""
        return self.client.get(f"/api/admin{path}", **kwargs)

    def send(self, method: str, path: str, body: Any = None, *, csrf: bool = True) -> Any:
        """A write to /api/admin<path>, with the CSRF token unless csrf=False."""
        headers = {CSRF_HEADER: self.csrf} if csrf else {}
        return self.client.request(method, f"/api/admin{path}", json=body, headers=headers)

    # --- state helpers ---

    def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Run an async function on the app's event loop (where the pool runs)."""
        return self.client.portal.call(functools.partial(fn, *args, **kwargs))

    def member(
        self, name: str, *, allowance: Optional[float] = 100.0, concurrency: int = 2
    ) -> Any:
        """Create a member through the service."""
        return self.run_sync(self.runtime.members.create_member(
            name, allowance_credits=allowance, concurrency=concurrency, actor="admin"
        ))

    def usage_row(
        self, member_id: int, credits: float, *, ts: Optional[float] = None,
        account_id: Optional[int] = None, period: Optional[str] = None,
    ) -> None:
        """Insert one usage row, as the settle step writes it."""
        now = self.now if ts is None else ts

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO usage (ts, period, member_id, account_id, api, model, stream, "
                "status, outcome, credits) VALUES (?, ?, ?, ?, 'chat', 'claude-sonnet-4.5', 1, "
                "200, 'success', ?)",
                (now, period or period_of(now), member_id, account_id, credits),
            )

        self.run_sync(self.runtime.store.run(write))

    def account_usage(self, account_id: int, member_id: int, credits: float) -> None:
        """Insert one account_usage row for the current period."""

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO account_usage (account_id, period, member_id, credits) "
                "VALUES (?, ?, ?, ?)",
                (account_id, period_of(self.now), member_id, credits),
            )

        self.run_sync(self.runtime.store.run(write))

    def redeem(self, token: str) -> Optional[Tuple[Any, str]]:
        """Redeem a member invite token the way the invite page does."""
        return self.run_sync(
            redeem_member_invite(self.runtime.invites, self.runtime.members, token)
        )

    def audit_actions(self) -> List[str]:
        """Every audit action, oldest first."""
        events = self.run_sync(list_audit(self.runtime.store, limit=1000))
        return [event.action for event in reversed(events)]

    def pool_id(self, db: Path) -> str:
        """The pool id of a database file (its resolved path)."""
        return str(db.resolve())

    def record_for(self, db: Path) -> Any:
        """The registry record of a database file."""
        return self.runtime.registry.by_pool_id(self.pool_id(db))

    def owned_account(self, owner_id: int, name: str = "owned") -> Any:
        """Add a gateway-owned owner_login account written under <data_dir>/accounts/."""
        db = _kiro_db(
            self.runtime.settings.data_dir / "accounts" / name / "data.sqlite3",
            f"{REFRESH_OWNED}-{name}",
        )
        return self.call(
            self.runtime.registry.add_gateway_account, db, source="owner_login",
            owner_member_id=owner_id, name=None, reauth_due_at=None, actor=f"member:{owner_id}",
        )


@pytest.fixture
def platform_clock() -> Callable[[], float]:
    """
    Freeze the platform runtime's clock at the time the test starts.

    The test reads the same clock (env.now) as the server, so periods, reset
    times and invite expiries always agree, even when a UTC month starts while
    the test runs. The frozen time is the real time, so the account pool's
    own time.time() checks stay consistent with it.

    Returns:
        A clock that always returns the same time.
    """
    frozen = time.time()
    return lambda: frozen


@pytest.fixture
def admin_session(
    test_client: TestClient, platform_runtime: Any, run_sync: Any, tmp_path: Path
) -> Iterator[_Admin]:
    """
    A signed-in admin without an account pool (registry and device flows None).

    Args:
        test_client: The app's TestClient.
        platform_runtime: The active runtime.
        run_sync: The run_sync fixture.
        tmp_path: The test's directory.

    Yields:
        The _Admin helper.
    """
    env = _Admin(test_client, platform_runtime, run_sync, tmp_path)
    env.login()
    yield env


@pytest.fixture
def admin(
    test_client: TestClient, platform_runtime: Any, run_sync: Any, tmp_path: Path
) -> Iterator[_Admin]:
    """
    A signed-in admin with a pool of two kiro-cli accounts (A and B, imported
    from credentials.json as admin_path) and device flows on the fake OIDC.

    Args:
        test_client: The app's TestClient.
        platform_runtime: The active runtime.
        run_sync: The run_sync fixture.
        tmp_path: The test's directory.

    Yields:
        The _Admin helper; env.db_a and env.db_b are the two database files.
    """
    env = _Admin(test_client, platform_runtime, run_sync, tmp_path)
    env.db_a = _kiro_db(tmp_path / "kiro" / "a.sqlite3", REFRESH_A)
    env.db_b = _kiro_db(tmp_path / "kiro" / "b.sqlite3", REFRESH_B)
    credentials = tmp_path / "credentials.json"
    credentials.write_text(json.dumps([
        {"type": "sqlite", "path": str(env.db_a)}, {"type": "sqlite", "path": str(env.db_b)},
    ]))
    manager = AccountManager(str(credentials), str(tmp_path / "state.json"))
    network = _Network(manager)
    env.manager, env.network = manager, network

    async def attach() -> None:
        await manager.load_credentials()
        await platform_runtime.attach_pool(manager)

    with patch.object(manager, "_initialize_account", side_effect=network.initialize), \
            patch("kiro.account_manager.fetch_usage_limits", side_effect=network.fetch):
        test_client.portal.call(attach)
        env.flows = DeviceFlowManager(
            platform_runtime.settings, platform_runtime.registry, platform_runtime.invites,
            oidc_factory=lambda region: OidcClient(region, post=env.oidc.post),
            clock=platform_runtime.clock, sleep=_sleep_forever,
        )
        platform_runtime.device_flows = env.flows
        env.login()
        try:
            yield env
        finally:
            # Poll tasks run on the app's loop: end them there, before it closes
            test_client.portal.call(env.flows.close)


PUBLIC_FLOW_KEYS = {
    "id", "state", "user_code", "verification_uri", "verification_uri_complete",
    "expires_at", "error",
}
MEMBER_ROW_KEYS = {
    "id", "name", "role", "allowance", "extra", "used", "remaining", "concurrency",
    "in_flight", "disabled", "key_last4", "key_last_used_at", "requests_this_month",
}
ACCOUNT_ROW_KEYS = {
    "id", "name", "source", "owner", "status", "usage", "metered_since_poll", "recovers_at",
    "share_cap", "shared_this_month", "overage_allowed", "paused", "reauth_needed",
    "reauth_prompt", "created_at",
}

# Every admin route with a sample path (the table of the admin API)
ADMIN_ROUTES: List[Tuple[str, str]] = [
    ("GET", "/overview"),
    ("GET", "/members"),
    ("POST", "/members"),
    ("PATCH", "/members/1"),
    ("POST", "/members/1/extra"),
    ("POST", "/members/1/disable"),
    ("POST", "/members/1/enable"),
    ("POST", "/members/1/revoke-keys"),
    ("POST", "/members/1/invite"),
    ("GET", "/accounts"),
    ("POST", "/accounts/path"),
    ("POST", "/accounts/login"),
    ("GET", "/flows/flow-EXAMPLE"),
    ("POST", "/flows/flow-EXAMPLE/cancel"),
    ("POST", "/accounts/owner-invite"),
    ("PATCH", "/accounts/1"),
    ("POST", "/accounts/1/reauth"),
    ("POST", "/accounts/1/recheck"),
    ("DELETE", "/accounts/1"),
    ("GET", "/usage"),
    ("GET", "/usage/recent"),
    ("GET", "/audit"),
    ("GET", "/settings"),
    ("PATCH", "/settings"),
]
_ROUTE_IDS = [f"{method} {path}" for method, path in ADMIN_ROUTES]

# Every admin route template and the dependency it carries after the
# router-wide require_platform (Ruling R23)
ADMIN_ROUTE_DEPENDENCIES: Dict[Tuple[str, str], Any] = {
    ("GET", "/api/admin/overview"): require_admin,
    ("GET", "/api/admin/members"): require_admin,
    ("POST", "/api/admin/members"): require_admin_write,
    ("PATCH", "/api/admin/members/{member_id}"): require_admin_write,
    ("POST", "/api/admin/members/{member_id}/extra"): require_admin_write,
    ("POST", "/api/admin/members/{member_id}/disable"): require_admin_write,
    ("POST", "/api/admin/members/{member_id}/enable"): require_admin_write,
    ("POST", "/api/admin/members/{member_id}/revoke-keys"): require_admin_write,
    ("POST", "/api/admin/members/{member_id}/invite"): require_admin_write,
    ("GET", "/api/admin/accounts"): require_admin,
    ("POST", "/api/admin/accounts/path"): require_admin_write,
    ("POST", "/api/admin/accounts/login"): require_admin_write,
    ("GET", "/api/admin/flows/{flow_id}"): require_admin,
    ("POST", "/api/admin/flows/{flow_id}/cancel"): require_admin_write,
    ("POST", "/api/admin/accounts/owner-invite"): require_admin_write,
    ("PATCH", "/api/admin/accounts/{account_id}"): require_admin_write,
    ("POST", "/api/admin/accounts/{account_id}/reauth"): require_admin_write,
    ("POST", "/api/admin/accounts/{account_id}/recheck"): require_admin_write,
    ("DELETE", "/api/admin/accounts/{account_id}"): require_admin_write,
    ("GET", "/api/admin/usage"): require_admin,
    ("GET", "/api/admin/usage/recent"): require_admin,
    ("GET", "/api/admin/audit"): require_admin,
    ("GET", "/api/admin/settings"): require_admin,
    ("PATCH", "/api/admin/settings"): require_admin_write,
}


def _effective_routes(routes: Sequence[Any]) -> Iterator[Any]:
    """
    Yield every effective route of a route list, with included routers expanded.

    FastAPI releases that include routers lazily keep each included router in
    ``routes`` as a placeholder and expand it through the public
    ``fastapi.routing.iter_route_contexts``. Older releases copy the included
    routes into the list, so the list itself is the effective routes.

    Args:
        routes: ``router.routes`` or ``app.routes``.

    Yields:
        Route objects with path, methods, endpoint and dependencies.
    """
    iter_contexts = getattr(fastapi.routing, "iter_route_contexts", None)
    if iter_contexts is None:
        yield from routes
    else:
        yield from iter_contexts(routes)


def _route_dependencies(router: Any) -> Dict[Tuple[str, str], Tuple[Any, ...]]:
    """
    Args:
        router: An APIRouter.

    Returns:
        (method, path template) -> the route's dependencies, in order.
    """
    table: Dict[Tuple[str, str], Tuple[Any, ...]] = {}
    for route in _effective_routes(router.routes):
        for method in route.methods:
            assert (method, route.path) not in table, f"{method} {route.path} twice"
            table[(method, route.path)] = tuple(d.dependency for d in route.dependencies)
    return table


@contextlib.contextmanager
def _member_client(app: Any, runtime: Any, run_sync: Any) -> Iterator[Tuple[TestClient, str]]:
    """
    A separate browser signed in with a member key, closed on exit.

    The client is never entered, so the app's lifespan does not run a second
    time; each of its requests runs on a portal of its own.

    Args:
        app: The ASGI app.
        runtime: The platform runtime.
        run_sync: The run_in_thread helper.

    Yields:
        (client, the member session's CSRF token).
    """

    async def make() -> str:
        member = await runtime.members.create_member(
            "Mallory", allowance_credits=10.0, concurrency=2, actor="admin"
        )
        return await runtime.members.issue_key(member.id, actor="admin")

    key = run_sync(make())
    with contextlib.closing(TestClient(app)) as client:
        response = client.post("/api/login/member", json={"key": key})
        assert response.status_code == 200, response.text
        yield client, response.json()["csrf_token"]


class TestAdminAccessErrors:
    """Every admin route needs an admin session; every write needs the CSRF token."""

    @pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES, ids=_ROUTE_IDS)
    def test_requires_admin_session(
        self, clean_app, platform_runtime, run_sync, method, path
    ) -> None:
        """
        What it does: Calls each route without a cookie, then with a member session
        (writes with that session's own CSRF token).
        Purpose: 401 login_required, then 403 admin_only, before the body is read.
        """
        with contextlib.closing(TestClient(clean_app)) as anonymous, \
                _member_client(clean_app, platform_runtime, run_sync) as (member, csrf):
            no_cookie = anonymous.request(method, f"/api/admin{path}", json={})
            as_member = member.request(
                method, f"/api/admin{path}", json={}, headers={CSRF_HEADER: csrf}
            )

        _assert_error(no_cookie, 401, "login_required")
        _assert_error(as_member, 403, "admin_only")

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("POST", "/members", {"name": "Alice", "allowance": 10}),
            ("PATCH", "/members/1", {"name": "Renamed"}),
            ("DELETE", "/accounts/1", None),
        ],
        ids=["post", "patch", "delete"],
    )
    def test_writes_require_csrf(self, admin_session, method, path, body) -> None:
        """
        What it does: Sends writes with the admin cookie but without, or with a wrong,
        X-CSRF-Token.
        Purpose: 403 bad_csrf and nothing changes.
        """
        before = admin_session.audit_actions()

        missing = admin_session.send(method, path, body, csrf=False)
        wrong = admin_session.client.request(
            method, f"/api/admin{path}", json=body, headers={CSRF_HEADER: "wrong-EXAMPLE"}
        )

        _assert_error(missing, 403, "bad_csrf")
        _assert_error(wrong, 403, "bad_csrf")
        assert admin_session.audit_actions() == before

    def test_cross_origin_write_rejected(self, admin_session) -> None:
        """
        What it does: A write with the right token from another Origin.
        Purpose: 403 bad_origin.
        """
        response = admin_session.client.post(
            "/api/admin/members", json={"name": "Eve", "allowance": 1},
            headers={CSRF_HEADER: admin_session.csrf, "Origin": "https://evil.example.com"},
        )

        _assert_error(response, 403, "bad_origin")

    def test_platform_off_is_404(self, test_client) -> None:
        """
        What it does: Calls an admin route with no active platform runtime.
        Purpose: Plain 404 not_found, as for every platform route.
        """
        response = test_client.get("/api/admin/overview")

        _assert_error(response, 404, "not_found")

    def test_every_route_has_its_admin_dependency(self) -> None:
        """
        What it does: Maps every (method, path) of the router to its dependencies
        (Ruling R23).
        Purpose: Each route carries exactly require_platform, then require_admin for
        GET or require_admin_write for every other method; the router has no route
        the table lacks or vice versa.
        """
        expected = {
            key: (require_platform, dependency)
            for key, dependency in ADMIN_ROUTE_DEPENDENCIES.items()
        }

        assert _route_dependencies(admin_router) == expected
        assert len(ADMIN_ROUTE_DEPENDENCIES) == len(ADMIN_ROUTES)
        assert all(
            (dependency is require_admin) == (method == "GET")
            for (method, _), dependency in ADMIN_ROUTE_DEPENDENCIES.items()
        )

    def test_app_mounts_only_the_combined_admin_router(self, clean_app) -> None:
        """
        What it does: Collects every app route whose endpoint lives in an admin
        route module (routes_admin or one of its part modules).
        Purpose: main.py mounts only routes_admin.router. The part routers have
        no prefix and no require_platform of their own, so mounting one directly
        would add an unguarded copy of its routes; each admin route appears
        exactly once, under /api/admin, with the admin router's dependencies.
        """
        admin_modules = {
            "kiro.platform.routes_admin",
            "kiro.platform.routes_admin_members",
            "kiro.platform.routes_admin_accounts",
            "kiro.platform.routes_admin_usage",
        }
        mounted: List[Tuple[str, str]] = []
        dependencies: Dict[Tuple[str, str], Tuple[Any, ...]] = {}
        for route in _effective_routes(clean_app.routes):
            endpoint = getattr(route, "endpoint", None)
            if getattr(endpoint, "__module__", None) not in admin_modules:
                continue
            for method in route.methods:
                mounted.append((method, route.path))
                dependencies[(method, route.path)] = tuple(
                    d.dependency for d in route.dependencies
                )

        assert sorted(mounted) == sorted(ADMIN_ROUTE_DEPENDENCIES)
        assert dependencies == _route_dependencies(admin_router)


class TestMembersSuccess:
    """Creating, listing and changing members."""

    def test_create_member_returns_invite_and_redeem_works(self, admin_session) -> None:
        """
        What it does: Creates a member with and without a concurrency, then redeems the invite.
        Purpose: 201 with the member row, a relative /invite/ URL and its expiry; the
        settings default applies; the token redeems once for a key; no key in the response.
        """
        env = admin_session

        response = env.send(
            "POST", "/members", {"name": "Alice", "allowance": 50, "concurrency": 2}
        )
        default = env.send("POST", "/members", {"name": "Bob", "allowance": None})

        assert response.status_code == 201, response.text
        body = response.json()
        assert set(body) == {"member", "invite_url", "expires_at"}
        assert set(body["member"]) == MEMBER_ROW_KEYS
        assert body["member"]["name"] == "Alice" and body["member"]["allowance"] == 50
        assert body["member"]["concurrency"] == 2 and body["member"]["key_last4"] is None
        assert body["invite_url"].startswith("/invite/")
        assert body["expires_at"] == env.now + INVITE_TTL_SECONDS
        stored = env.run_sync(
            env.runtime.invites.peek(body["invite_url"][len("/invite/"):], "member")
        )
        assert stored is not None and body["expires_at"] == stored.expires_at
        assert "sk-kg-" not in response.text
        assert default.status_code == 201
        assert default.json()["member"]["concurrency"] == env.runtime.settings.default_concurrency
        assert default.json()["member"]["allowance"] is None

        token = body["invite_url"][len("/invite/"):]
        redeemed = env.redeem(token)
        again = env.redeem(token)
        assert redeemed is not None and redeemed[0].id == body["member"]["id"]
        assert redeemed[1].startswith("sk-kg-")
        assert again is None
        events = env.run_sync(list_audit(env.runtime.store, limit=1000))
        assert sum(1 for e in events if (e.actor, e.action) == ("admin", "member.create")) == 2
        assert sum(1 for e in events if (e.actor, e.action) == ("admin", "invite.create")) == 2

    def test_member_list_reflects_ledger_and_limiter(self, admin_session) -> None:
        """
        What it does: Gives a member used and extra credits, a slot in flight, a key and
        two requests this month (one last month), then lists members.
        Purpose: Every field comes from the ledger, limiter, key index and usage rows;
        the bootstrap admin is listed as unlimited; no key hash appears.
        """
        env = admin_session
        runtime = env.runtime
        member = env.member("Alice", allowance=100.0, concurrency=2)
        period = period_of(env.now)
        runtime.ledger.apply_debit(member.id, period, 30.0)
        env.run_sync(runtime.ledger.add_extra(member.id, 20.0, actor="admin"))
        assert runtime.limiter.try_acquire(member.id, 2)
        key = env.run_sync(runtime.members.issue_key(member.id, actor="admin"))
        env.usage_row(member.id, 10.0)
        env.usage_row(member.id, 20.0)
        env.usage_row(member.id, 5.0, ts=env.now - 40 * DAY)

        try:
            response = env.get("/members")
        finally:
            runtime.limiter.release(member.id, member.name)

        assert response.status_code == 200
        items = response.json()["items"]
        row = next(item for item in items if item["id"] == member.id)
        assert row == {
            "id": member.id, "name": "Alice", "role": "member", "allowance": 100.0,
            "extra": 20.0, "used": 30.0, "remaining": 90.0, "concurrency": 2, "in_flight": 1,
            "disabled": False, "key_last4": key[-4:], "key_last_used_at": None,
            "requests_this_month": 2,
        }
        admin_row = next(item for item in items if item["role"] == "admin")
        assert admin_row["allowance"] is None and admin_row["remaining"] is None
        assert [item["id"] for item in items] == sorted(item["id"] for item in items)
        assert key not in response.text and "key_hash" not in response.text

    def test_patch_member_fields(self, admin_session) -> None:
        """
        What it does: Renames, changes concurrency, sets unlimited, then an empty patch.
        Purpose: Only the fields sent change; allowance null means unlimited.
        """
        env = admin_session
        member = env.member("Alice", allowance=100.0, concurrency=2)

        renamed = env.send("PATCH", f"/members/{member.id}", {"name": "Alicia", "concurrency": 5})
        unlimited = env.send("PATCH", f"/members/{member.id}", {"allowance": None})
        unchanged = env.send("PATCH", f"/members/{member.id}", {})

        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Alicia" and renamed.json()["concurrency"] == 5
        assert renamed.json()["allowance"] == 100.0
        assert unlimited.json()["allowance"] is None and unlimited.json()["remaining"] is None
        assert unchanged.json()["name"] == "Alicia" and unchanged.json()["concurrency"] == 5
        assert env.runtime.members.get(member.id).allowance_credits is None

    def test_extra_credits_endpoint(self, admin_session) -> None:
        """
        What it does: Grants extra credits twice to a limited and once to an unlimited member.
        Purpose: Extra adds up for this period and remaining follows; audit rows written.
        """
        env = admin_session
        member = env.member("Alice", allowance=100.0)
        unlimited = env.member("Bob", allowance=None)

        first = env.send("POST", f"/members/{member.id}/extra", {"credits": 25})
        second = env.send("POST", f"/members/{member.id}/extra", {"credits": 5.5})
        other = env.send("POST", f"/members/{unlimited.id}/extra", {"credits": 1})

        assert first.status_code == 200, first.text
        assert first.json() == {"extra": 25.0, "remaining": 125.0}
        assert second.json() == {"extra": 30.5, "remaining": 130.5}
        assert other.json() == {"extra": 1.0, "remaining": None}
        assert env.audit_actions().count("allowance.extra") == 3

    def test_disable_member_revokes_sessions(self, admin_session, clean_app) -> None:
        """
        What it does: A member signs in from another browser; the admin disables, then enables it.
        Purpose: Disabling ends the member's web sessions and stops its key; enabling
        does not bring the session back.
        """
        env = admin_session
        with _member_client(clean_app, env.runtime, env.run_sync) as (browser, _):
            member = next(m for m in env.runtime.members.list_members() if m.name == "Mallory")
            assert browser.get("/api/session").status_code == 200

            disabled = env.send("POST", f"/members/{member.id}/disable")
            session_after = browser.get("/api/session")
            enabled = env.send("POST", f"/members/{member.id}/enable")
            session_enabled = browser.get("/api/session")

        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["disabled"] is True
        _assert_error(session_after, 401, "login_required")
        assert enabled.json()["disabled"] is False
        _assert_error(session_enabled, 401, "login_required")
        assert env.audit_actions()[-2:] == ["member.disable", "member.enable"]

    def test_revoke_keys_and_reinvite(self, admin_session, clean_app) -> None:
        """
        What it does: A member signs in with its key in another browser; the admin revokes
        its keys twice, then creates a new member invite.
        Purpose: The count of revoked keys; the key stops resolving and the browser signed
        in with it is signed out (it cannot reset itself a new key); the re-invite is a
        new /invite/ link that issues a new key.
        """
        env = admin_session
        with _member_client(clean_app, env.runtime, env.run_sync) as (browser, _):
            member = next(m for m in env.runtime.members.list_members() if m.name == "Mallory")
            key = env.run_sync(env.runtime.members.issue_key(member.id, actor="admin"))

            first = env.send("POST", f"/members/{member.id}/revoke-keys")
            session_after = browser.get("/api/session")
            second = env.send("POST", f"/members/{member.id}/revoke-keys")
            invite = env.send("POST", f"/members/{member.id}/invite")

        assert first.json() == {"revoked": 1}
        assert second.json() == {"revoked": 0}
        assert env.runtime.members.resolve(key) is None
        _assert_error(session_after, 401, "login_required")
        assert invite.status_code == 200, invite.text
        assert set(invite.json()) == {"invite_url", "expires_at"}
        token = invite.json()["invite_url"][len("/invite/"):]
        stored = env.run_sync(env.runtime.invites.peek(token, "member"))
        assert stored is not None and invite.json()["expires_at"] == stored.expires_at
        redeemed = env.redeem(token)
        assert redeemed is not None and redeemed[0].id == member.id


class TestMembersErrors:
    """Invalid member input and unknown members."""

    @pytest.mark.parametrize(
        "body",
        [
            {"allowance": -1},
            {"concurrency": 0},
            {"concurrency": 65},
            {"concurrency": 2.5},
            {"concurrency": True},
            {"concurrency": None},
            {"name": ""},
            {"name": "   "},
            {"name": "x" * 65},
            {"name": None},
            {"name": 7},
            {"allowance": "5"},
            {"allowance": True},
            {"nickname": "Al"},
        ],
        ids=[
            "negative-allowance", "zero-concurrency", "too-much-concurrency", "float-concurrency",
            "bool-concurrency", "null-concurrency", "empty-name", "blank-name", "long-name",
            "null-name", "number-name", "text-allowance", "bool-allowance", "unknown-field",
        ],
    )
    def test_patch_member_validation(self, admin_session, body) -> None:
        """
        What it does: PATCHes a member with one invalid field.
        Purpose: 400 invalid_input; the member is unchanged.
        """
        env = admin_session
        member = env.member("Alice", allowance=100.0, concurrency=2)

        response = env.send("PATCH", f"/members/{member.id}", body)

        _assert_error(response, 400, "invalid_input")
        assert env.runtime.members.get(member.id) == member

    @pytest.mark.parametrize("raw", [b'{"allowance": Infinity}', b'{"allowance": NaN}', b"{"])
    def test_non_finite_and_malformed_json(self, admin_session, raw) -> None:
        """
        What it does: Sends Infinity, NaN and broken JSON as the body.
        Purpose: 400 invalid_input, never a stored infinite allowance.
        """
        env = admin_session
        member = env.member("Alice", allowance=100.0)

        response = env.client.patch(
            f"/api/admin/members/{member.id}", content=raw,
            headers={CSRF_HEADER: env.csrf, "Content-Type": "application/json"},
        )

        _assert_error(response, 400, "invalid_input")
        assert env.runtime.members.get(member.id).allowance_credits == 100.0

    @pytest.mark.parametrize(
        "body",
        [
            {"name": "Alice"},
            {"name": "Bob", "allowance": -0.5},
            {"name": "Bob", "allowance": 1, "concurrency": 0},
            {"name": "", "allowance": 1},
            {"name": "Bob", "allowance": 1, "role": "admin"},
            {"name": "alice", "allowance": 1},
        ],
        ids=["missing-allowance", "negative", "zero-concurrency", "empty-name", "role", "taken"],
    )
    def test_create_member_validation(self, admin_session, body) -> None:
        """
        What it does: Creates members with invalid bodies (including a name taken ignoring case).
        Purpose: 400 invalid_input and no member or invite is created.
        """
        env = admin_session
        env.member("Alice")
        count = len(env.runtime.members.list_members())

        response = env.send("POST", "/members", body)

        _assert_error(response, 400, "invalid_input")
        assert len(env.runtime.members.list_members()) == count
        assert "invite.create" not in env.audit_actions()

    @pytest.mark.parametrize("credits", [0, -1, None, "5", True])
    def test_extra_credits_validation(self, admin_session, credits) -> None:
        """
        What it does: Grants zero, negative, null, text and boolean extra credits.
        Purpose: 400 invalid_input; the ledger is unchanged.
        """
        env = admin_session
        member = env.member("Alice")

        response = env.send("POST", f"/members/{member.id}/extra", {"credits": credits})

        _assert_error(response, 400, "invalid_input")
        assert env.runtime.ledger.balance(member).extra == 0.0

    @pytest.mark.parametrize(
        ("method", "suffix", "body"),
        [
            ("PATCH", "", {"name": "X"}),
            ("POST", "/extra", {"credits": 1}),
            ("POST", "/disable", None),
            ("POST", "/enable", None),
            ("POST", "/revoke-keys", None),
            ("POST", "/invite", None),
        ],
        ids=["patch", "extra", "disable", "enable", "revoke-keys", "invite"],
    )
    def test_unknown_member_is_404(self, admin_session, method, suffix, body) -> None:
        """
        What it does: Calls every member route for an id that does not exist.
        Purpose: 404 not_found and no audit row.
        """
        env = admin_session
        before = env.audit_actions()

        response = env.send(method, f"/members/9999{suffix}", body)

        _assert_error(response, 404, "not_found")
        assert env.audit_actions() == before

    def test_invite_for_disabled_member_rejected(self, admin_session) -> None:
        """
        What it does: Asks for a member invite for a disabled member.
        Purpose: 400 invalid_input instead of a link that could never be redeemed.
        """
        env = admin_session
        member = env.member("Alice")
        env.run_sync(env.runtime.members.set_disabled(member.id, True, actor="admin"))

        response = env.send("POST", f"/members/{member.id}/invite")

        _assert_error(response, 400, "invalid_input")
        assert "invite.create" not in env.audit_actions()


def _ready(env: _Admin) -> Tuple[Any, Any]:
    """
    Give pool accounts A and B mocked auth (healthy) and return their records.

    Args:
        env: The admin helper with a pool.

    Returns:
        (record A, record B).
    """
    for db in (env.db_a, env.db_b):
        env.manager.get_account(env.pool_id(db)).auth_manager = MagicMock()
    return env.record_for(env.db_a), env.record_for(env.db_b)


def _item(response: Any, account_id: int) -> Dict[str, Any]:
    """The account row with this id from a GET /accounts response."""
    return next(item for item in response.json()["items"] if item["id"] == account_id)


class TestAccountsSuccess:
    """The account list and account changes."""

    def test_accounts_list_shows_status_and_hides_nothing_secret(self, admin) -> None:
        """
        What it does: A has a snapshot and metered credits, B is parked exhausted, and an
        owner's gateway account was used by another member.
        Purpose: Each row has exactly the documented fields (limit = total_cap, Ruling R5;
        recovers_at only while exhausted; shared credits for non-owners); no token,
        client secret, entry_json, db_path or file path appears.
        """
        env = admin
        record_a, record_b = _ready(env)
        owner = env.member("Olivia")
        other = env.member("Bob")
        owned = env.owned_account(owner.id)
        account_a = env.manager.get_account(record_a.pool_id)
        account_a.usage_snapshot = _snapshot(current=200.0, overage_enabled=True)
        account_a.metered_credits = 3.5
        account_b = env.manager.get_account(record_b.pool_id)
        account_b.quota_state = QUOTA_EXHAUSTED
        account_b.quota_until = time.time() + 3600
        period = period_of(env.now)
        env.runtime.registry.apply_usage(owned.pool_id, period, other.id, 4.0)
        env.runtime.registry.apply_usage(owned.pool_id, period, owner.id, 9.0)

        response = env.get("/accounts")

        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert [item["id"] for item in items] == [record_a.id, record_b.id, owned.id]
        assert all(set(item) == ACCOUNT_ROW_KEYS for item in items)
        row_a, row_b, row_owned = items
        assert row_a["status"] == "healthy" and row_a["source"] == "admin_path"
        assert row_a["usage"] == {
            "current": 200.0, "limit": 1500.0, "overage_enabled": True,
            "fetched_at": account_a.usage_snapshot.fetched_at,
        }
        assert row_a["metered_since_poll"] == 3.5 and row_a["recovers_at"] is None
        assert row_a["owner"] is None and row_a["overage_allowed"] is True
        assert row_b["status"] == "exhausted"
        assert row_b["recovers_at"] == account_b.quota_until and row_b["usage"] is None
        assert row_owned["owner"] == {"id": owner.id, "name": "Olivia"}
        assert row_owned["source"] == "owner_login" and row_owned["shared_this_month"] == 4.0
        for secret in (
            REFRESH_A, REFRESH_B, REFRESH_OWNED, REGISTRATION_SECRET, "access-EXAMPLE",
            "entry_json", "db_path", "pool_id", "data.sqlite3", str(env.db_a.resolve()),
            str(env.tmp_path),
        ):
            assert secret not in response.text

    def test_snapshot_limit_without_overage(self, admin) -> None:
        """
        What it does: A's snapshot says Kiro-side overage is off.
        Purpose: usage.limit is the included limit only (total_cap, Ruling R5).
        """
        env = admin
        record_a, _ = _ready(env)
        env.manager.get_account(record_a.pool_id).usage_snapshot = _snapshot(overage_enabled=False)

        row = _item(env.get("/accounts"), record_a.id)

        assert row["usage"]["limit"] == 1000.0 and row["usage"]["overage_enabled"] is False

    def test_add_path_account(self, admin) -> None:
        """
        What it does: Adds a third kiro-cli database by path with a name.
        Purpose: 201 with the account row; it is in the pool and listed; audit account.add.
        """
        env = admin
        db_c = _kiro_db(env.tmp_path / "kiro" / "c.sqlite3", "refresh-token-EXAMPLE-c")

        response = env.send("POST", "/accounts/path", {"path": str(db_c), "name": "Laptop"})

        assert response.status_code == 201, response.text
        row = response.json()
        assert set(row) == ACCOUNT_ROW_KEYS
        assert row["name"] == "Laptop" and row["source"] == "admin_path"
        assert row["status"] == "healthy"
        assert env.manager.get_account(env.pool_id(db_c)) is not None
        assert row["id"] in [item["id"] for item in env.get("/accounts").json()["items"]]
        assert env.audit_actions()[-1] == "account.add"
        assert str(db_c) not in response.text

    @pytest.mark.parametrize(
        ("body", "fragment"),
        [
            ({"path": "{missing}"}, "not found"),
            ({"path": "{a}"}, "already in the pool"),
            ({"path": ""}, "path"),
            ({"path": "x" * 4097}, "path"),
            ({"path": "{c}", "name": ""}, "name"),
            ({"path": "{c}", "name": "x" * 65}, "name"),
            ({"path": "{c}", "label": "Laptop"}, "(unknown field): not allowed"),
            ({}, "path"),
        ],
        ids=[
            "missing", "duplicate", "empty", "too-long", "empty-name", "long-name", "extra",
            "no-path",
        ],
    )
    def test_add_path_errors(self, admin, body, fragment) -> None:
        """
        What it does: Adds by path with a missing file, a pool file and invalid fields.
        Purpose: 400 invalid_input with a message naming the problem; nothing is added.
        """
        env = admin
        db_c = _kiro_db(env.tmp_path / "kiro" / "c.sqlite3", "refresh-token-EXAMPLE-c")
        paths = {
            "{missing}": str(env.tmp_path / "missing.sqlite3"),
            "{a}": str(env.db_a), "{c}": str(db_c),
        }
        body = {k: paths.get(v, v) if isinstance(v, str) else v for k, v in body.items()}
        count = len(env.manager.account_ids())

        response = env.send("POST", "/accounts/path", body)

        _assert_error(response, 400, "invalid_input")
        assert fragment in response.json()["message"].lower()
        assert len(env.manager.account_ids()) == count

    def test_add_path_with_unexpandable_home_is_400(self, admin) -> None:
        """
        What it does: #97: adds "~nosuchuser-EXAMPLE/x" by path; expanding ~user raises RuntimeError.
        Purpose: 400 invalid_input naming the ~user expansion instead of a 500; nothing added.
        """
        env = admin
        count = len(env.manager.account_ids())

        def expanduser(path: Path) -> Path:
            raise RuntimeError("Could not determine home directory.")

        with patch.object(Path, "expanduser", expanduser):
            response = env.send("POST", "/accounts/path", {"path": "~nosuchuser-EXAMPLE/x"})

        _assert_error(response, 400, "invalid_input")
        assert "expand ~user" in response.json()["message"]
        assert len(env.manager.account_ids()) == count

    def test_add_path_rejects_gateway_dir(self, admin) -> None:
        """
        What it does: Adds a database inside <data_dir>/accounts/ by path.
        Purpose: 400 invalid_input naming the gateway's accounts directory; nothing added.
        """
        env = admin
        inside = _kiro_db(
            env.runtime.settings.data_dir / "accounts" / "x" / "data.sqlite3",
            "refresh-token-EXAMPLE-x",
        )

        response = env.send("POST", "/accounts/path", {"path": str(inside)})

        _assert_error(response, 400, "invalid_input")
        assert "accounts directory" in response.json()["message"]
        assert env.manager.get_account(env.pool_id(inside)) is None


class TestDeviceLogin:
    """Device-code logins started by the admin."""

    def test_login_flow_start_poll_cancel(self, admin) -> None:
        """
        What it does: Starts an AWS login, polls it, cancels it, polls again.
        Purpose: 201 with exactly the public flow fields; the poll returns the same flow;
        cancel is 204 and the flow then reads cancelled; no client secret or device code leaks.
        """
        env = admin

        started = env.send("POST", "/accounts/login", {"name": "Team laptop"})
        flow_id = started.json()["id"]
        polled = env.get(f"/flows/{flow_id}")
        cancelled = env.send("POST", f"/flows/{flow_id}/cancel")
        after = env.get(f"/flows/{flow_id}")

        assert started.status_code == 201, started.text
        assert set(started.json()) == PUBLIC_FLOW_KEYS
        assert started.json()["state"] == "pending" and started.json()["user_code"] == USER_CODE
        assert polled.json() == started.json()
        assert cancelled.status_code == 204 and cancelled.content == b""
        assert after.json()["state"] == "cancelled"
        for text in (started.text, polled.text, after.text):
            assert CLIENT_SECRET not in text and DEVICE_CODE not in text
        assert env.runtime.device_flows.get(flow_id).name == "Team laptop"
        no_body = env.client.post("/api/admin/accounts/login", headers={CSRF_HEADER: env.csrf})
        assert no_body.status_code == 201, no_body.text
        assert env.runtime.device_flows.get(no_body.json()["id"]).name is None

    def test_unknown_flow_is_404(self, admin) -> None:
        """
        What it does: Polls and cancels a flow id that does not exist.
        Purpose: 404 not_found for both.
        """
        _assert_error(admin.get("/flows/no-such-flow"), 404, "not_found")
        _assert_error(admin.send("POST", "/flows/no-such-flow/cancel"), 404, "not_found")

    def test_member_join_flow_is_hidden_from_admin_routes(self, admin) -> None:
        """
        What it does: A member starts an owner join; the admin polls and cancels its id.
        Purpose: The admin routes see only flows the admin started (404), so a member's
        user code never shows on the admin page and the admin cannot cancel it.
        """
        env = admin
        member = env.member("Olivia")
        token = env.run_sync(env.runtime.invites.create("account", member.id, actor="admin")).token
        flow = env.call(
            env.flows.start, purpose="owner_join", actor=f"member:{member.id}",
            owner_member_id=member.id, invite_token=token,
        )

        polled = env.get(f"/flows/{flow.id}")
        cancelled = env.send("POST", f"/flows/{flow.id}/cancel")

        _assert_error(polled, 404, "not_found")
        _assert_error(cancelled, 404, "not_found")
        assert env.flows.get(flow.id).state == "pending"

    def test_aws_failure_is_502(self, admin) -> None:
        """
        What it does: AWS RegisterClient answers 503 when the admin starts a login.
        Purpose: 502 login_unavailable with the safe message; no flow stays pending.
        """
        env = admin
        env.oidc.fail_register = True

        response = env.send("POST", "/accounts/login", {})

        _assert_error(response, 502, "login_unavailable")
        assert "RegisterClient" in response.json()["message"]
        assert CLIENT_SECRET not in response.text
        # No flow stays pending: a new admin login is not "already in progress"
        env.oidc.fail_register = False
        assert env.send("POST", "/accounts/login", {}).status_code == 201

    def test_login_not_configured_and_second_login(self, admin) -> None:
        """
        What it does: Starts a second login while one is pending, then starts one with
        device login not configured.
        Purpose: Both are 400 invalid_input with the service's message.
        """
        env = admin
        assert env.send("POST", "/accounts/login", {}).status_code == 201

        second = env.send("POST", "/accounts/login", {})
        env.runtime.device_flows = DeviceFlowManager(
            replace(env.runtime.settings, sso_start_url=""), env.runtime.registry,
            env.runtime.invites, oidc_factory=lambda region: OidcClient(region, post=env.oidc.post),
            sleep=_sleep_forever,
        )
        unconfigured = env.send("POST", "/accounts/login", {})

        _assert_error(second, 400, "invalid_input")
        assert "already in progress" in second.json()["message"]
        _assert_error(unconfigured, 400, "invalid_input")
        assert "PLATFORM_SSO_START_URL" in unconfigured.json()["message"]

    @pytest.mark.parametrize("body", [{"name": ""}, {"name": 5}, {"purpose": "reauth"}])
    def test_login_body_validation(self, admin, body) -> None:
        """
        What it does: Starts a login with an empty name, a number name and an unknown field.
        Purpose: 400 invalid_input; AWS is not called.
        """
        env = admin

        response = env.send("POST", "/accounts/login", body)

        _assert_error(response, 400, "invalid_input")
        assert env.oidc.urls == []


class TestOwnerInvite:
    """Account owner invites."""

    def test_owner_invite_requires_enabled_member(self, admin) -> None:
        """
        What it does: Creates an owner invite for an enabled member, then for an unknown
        and a disabled member.
        Purpose: A relative /join/ link valid only as an account invite for that member
        (a member-invite redemption refuses it); unknown → 404, disabled → 400.
        """
        env = admin
        member = env.member("Olivia")
        disabled = env.member("Dan")
        env.run_sync(env.runtime.members.set_disabled(disabled.id, True, actor="admin"))

        response = env.send("POST", "/accounts/owner-invite", {"member_id": member.id})
        unknown = env.send("POST", "/accounts/owner-invite", {"member_id": 9999})
        refused = env.send("POST", "/accounts/owner-invite", {"member_id": disabled.id})

        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"invite_url", "expires_at"}
        assert body["invite_url"].startswith("/join/")
        assert body["expires_at"] == env.now + INVITE_TTL_SECONDS
        token = body["invite_url"][len("/join/"):]
        invite = env.run_sync(env.runtime.invites.peek(token, "account"))
        assert invite is not None and invite.target_member_id == member.id
        assert body["expires_at"] == invite.expires_at
        assert env.run_sync(env.runtime.invites.peek(token, "member")) is None
        assert env.redeem(token) is None
        _assert_error(unknown, 404, "not_found")
        _assert_error(refused, 400, "invalid_input")

    @pytest.mark.parametrize(
        "body", [{}, {"member_id": "1"}, {"member_id": True}, {"member_id": 1, "x": 1}]
    )
    def test_owner_invite_body_validation(self, admin, body) -> None:
        """
        What it does: Sends a missing, text, boolean member id and an unknown field.
        Purpose: 400 invalid_input; no invite is created.
        """
        env = admin

        response = env.send("POST", "/accounts/owner-invite", body)

        _assert_error(response, 400, "invalid_input")
        assert "invite.create" not in env.audit_actions()


class TestAccountChanges:
    """PATCH, re-authorization, re-check and removal of accounts."""

    def test_patch_account_overage_and_share_cap(self, admin) -> None:
        """
        What it does: Sets a share cap and disallows overage in one PATCH, then allows it again.
        Purpose: Both apply in order with their audit rows; disallowing fetches usage
        once (and the confirmed-off snapshot keeps the account healthy); allowing does not.
        """
        env = admin
        record_a, _ = _ready(env)
        env.network.snapshot = _snapshot(overage_enabled=False)
        fetches = env.network.fetches

        disallowed = env.send(
            "PATCH", f"/accounts/{record_a.id}", {"share_cap": 50, "overage_allowed": False}
        )
        fetched = env.network.fetches - fetches
        allowed = env.send("PATCH", f"/accounts/{record_a.id}", {"overage_allowed": True})

        assert disallowed.status_code == 200, disallowed.text
        row = disallowed.json()
        assert set(row) == ACCOUNT_ROW_KEYS
        assert row["share_cap"] == 50.0 and row["overage_allowed"] is False
        assert row["status"] == "healthy" and row["usage"]["overage_enabled"] is False
        assert fetched == 1
        assert allowed.json()["overage_allowed"] is True
        assert env.network.fetches - fetches == 1
        assert env.audit_actions()[-3:] == [
            "account.share_cap", "account.overage", "account.overage",
        ]

    def test_patch_account_name_and_pause(self, admin) -> None:
        """
        What it does: Renames, clears the name, clears the cap, pauses and resumes.
        Purpose: null clears the name and the cap; paused shows as status "paused"
        and makes the account ineligible.
        """
        env = admin
        record_a, _ = _ready(env)
        account = env.manager.get_account(record_a.pool_id)

        named = env.send("PATCH", f"/accounts/{record_a.id}", {"name": "Team A", "share_cap": 5})
        cleared = env.send("PATCH", f"/accounts/{record_a.id}", {"name": None, "share_cap": None})
        paused = env.send("PATCH", f"/accounts/{record_a.id}", {"paused": True})
        eligible_while_paused = env.runtime.registry.is_eligible(account)
        resumed = env.send("PATCH", f"/accounts/{record_a.id}", {"paused": False})

        assert named.json()["name"] == "Team A" and named.json()["share_cap"] == 5.0
        assert cleared.json()["name"] is None and cleared.json()["share_cap"] is None
        assert paused.json()["paused"] is True and paused.json()["status"] == "paused"
        assert eligible_while_paused is False
        assert resumed.json()["status"] == "healthy"
        assert env.audit_actions()[-4:] == [
            "account.rename", "account.share_cap", "account.pause", "account.resume",
        ]

    def test_patch_stops_at_first_invalid_field(self, admin) -> None:
        """
        What it does: A PATCH whose name is blank (rejected by the registry) with a pause.
        Purpose: 400 invalid_input; fields after the name are not applied.
        """
        env = admin
        record_a, _ = _ready(env)

        response = env.send("PATCH", f"/accounts/{record_a.id}", {"name": "   ", "paused": True})

        _assert_error(response, 400, "invalid_input")
        assert env.runtime.registry.get(record_a.id).paused is False

    @pytest.mark.parametrize(
        "body",
        [
            {"share_cap": -1}, {"share_cap": True}, {"share_cap": "5"}, {"paused": None},
            {"paused": "yes"}, {"overage_allowed": None}, {"overage_allowed": 0},
            {"name": ""}, {"owner": 1},
        ],
        ids=[
            "negative-cap", "bool-cap", "text-cap", "null-paused", "text-paused",
            "null-overage", "int-overage", "empty-name", "unknown-field",
        ],
    )
    def test_patch_account_validation(self, admin, body) -> None:
        """
        What it does: PATCHes an account with one invalid field.
        Purpose: 400 invalid_input; the record is unchanged.
        """
        env = admin
        record_a, _ = _ready(env)

        response = env.send("PATCH", f"/accounts/{record_a.id}", body)

        _assert_error(response, 400, "invalid_input")
        assert env.runtime.registry.get(record_a.id) == record_a

    @pytest.mark.parametrize(
        ("method", "suffix", "body"),
        [
            ("PATCH", "", {"paused": True}),
            ("POST", "/reauth", None),
            ("POST", "/recheck", None),
            ("DELETE", "", None),
        ],
        ids=["patch", "reauth", "recheck", "delete"],
    )
    def test_unknown_account_is_404(self, admin, method, suffix, body) -> None:
        """
        What it does: Calls each account route for an id that does not exist.
        Purpose: 404 not_found.
        """
        _assert_error(admin.send(method, f"/accounts/9999{suffix}", body), 404, "not_found")

    def test_reauth_rejected_for_admin_path(self, admin) -> None:
        """
        What it does: Asks to re-authorize an admin-path account, then a gateway-owned one twice.
        Purpose: 400 not_gateway_owned for the admin path; 201 with a pending flow for the
        gateway account; a second start while it is pending is 400 invalid_input.
        """
        env = admin
        record_a, _ = _ready(env)
        owner = env.member("Olivia")
        owned = env.owned_account(owner.id)

        refused = env.send("POST", f"/accounts/{record_a.id}/reauth")
        started = env.send("POST", f"/accounts/{owned.id}/reauth")
        again = env.send("POST", f"/accounts/{owned.id}/reauth")

        _assert_error(refused, 400, "not_gateway_owned")
        assert started.status_code == 201, started.text
        assert set(started.json()) == PUBLIC_FLOW_KEYS and started.json()["state"] == "pending"
        flow = env.flows.get(started.json()["id"])
        assert flow.purpose == "reauth" and flow.account_id == owned.id and flow.actor == "admin"
        _assert_error(again, 400, "invalid_input")

    def test_recheck_clears_reauth_needed(self, admin) -> None:
        """
        What it does: Marks A as needing re-authorization, then re-checks it.
        Purpose: The row shows reauth_needed and the prompt, then healthy after the re-check.
        """
        env = admin
        record_a, _ = _ready(env)
        env.call(env.runtime.registry.mark_reauth_needed, record_a.pool_id)
        flagged = _item(env.get("/accounts"), record_a.id)

        response = env.send("POST", f"/accounts/{record_a.id}/recheck")

        assert flagged["status"] == "reauth_needed" and flagged["reauth_prompt"] is True
        assert response.status_code == 200, response.text
        assert response.json()["reauth_needed"] is False
        assert response.json()["status"] == "healthy"
        assert env.audit_actions()[-1] == "account.recheck"

    def test_delete_account(self, admin) -> None:
        """
        What it does: Removes an admin-path account twice and a gateway-owned account once.
        Purpose: 204; the account leaves the pool and the list; the admin's own file is
        kept while the gateway's token file is deleted; a second delete is 404.
        """
        env = admin
        record_a, record_b = _ready(env)
        owner = env.member("Olivia")
        owned = env.owned_account(owner.id)

        removed = env.send("DELETE", f"/accounts/{record_a.id}")
        again = env.send("DELETE", f"/accounts/{record_a.id}")
        removed_owned = env.send("DELETE", f"/accounts/{owned.id}")

        assert removed.status_code == 204 and removed.content == b""
        _assert_error(again, 404, "not_found")
        assert removed_owned.status_code == 204
        assert [item["id"] for item in env.get("/accounts").json()["items"]] == [record_b.id]
        assert env.manager.get_account(record_a.pool_id) is None
        assert env.db_a.exists()
        assert not Path(owned.db_path).exists()
        assert env.audit_actions().count("account.remove") == 2


class TestPoolUnavailable:
    """Account routes without an attached account pool."""

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/accounts", None),
            ("POST", "/accounts/path", {"path": "/workspace/project/a.sqlite3"}),
            ("POST", "/accounts/login", {}),
            ("GET", "/flows/flow-EXAMPLE", None),
            ("POST", "/flows/flow-EXAMPLE/cancel", None),
            ("POST", "/accounts/owner-invite", {"member_id": 1}),
            ("PATCH", "/accounts/1", {"paused": True}),
            ("POST", "/accounts/1/reauth", None),
            ("POST", "/accounts/1/recheck", None),
            ("DELETE", "/accounts/1", None),
        ],
        ids=lambda value: value if isinstance(value, str) else None,
    )
    def test_account_routes_need_the_pool(self, admin_session, method, path, body) -> None:
        """
        What it does: Calls every account and flow route while registry/device_flows are None.
        Purpose: 503 pool_unavailable.
        """
        response = admin_session.send(method, path, body)

        _assert_error(response, 503, "pool_unavailable")


class TestUsage:
    """GET /usage and GET /usage/recent."""

    @pytest.mark.parametrize(
        "period",
        ["2026-13", "26-12", "abc", "2026-00", "2026-1", "2026-12-01", "2026-12\n", "２０２６-12", ""],
        ids=["month-13", "short-year", "text", "month-00", "one-digit", "date", "newline",
             "full-width", "empty"],
    )
    def test_usage_period_validation(self, admin_session, period) -> None:
        """
        What it does: Asks for usage with malformed periods.
        Purpose: 400 invalid_input.
        """
        response = admin_session.get("/usage", params={"period": period})

        _assert_error(response, 400, "invalid_input")

    @pytest.mark.parametrize("period", ["2026-01", "2026-12", "1999-10"])
    def test_usage_valid_period(self, admin_session, period) -> None:
        """
        What it does: Asks for usage with well-formed periods, past ones included.
        Purpose: 200 with that period and 30 daily entries, even without an account pool.
        """
        response = admin_session.get("/usage", params={"period": period})

        assert response.status_code == 200, response.text
        assert response.json()["period"] == period
        assert len(response.json()["daily"]) == 30
        assert response.json()["accounts"] == []

    def test_usage_page_numbers(self, admin) -> None:
        """
        What it does: Usage rows and per-account usage this month and last month, then
        reads this month, last month and the default period.
        Purpose: Members (all, zeros included, most credits first) and accounts (live
        ones plus a removed one that has usage) for the chosen period; removed tells
        the removed account from the unnamed live one, though both names are null;
        daily always covers the 30 UTC days ending today.
        """
        env = admin
        record_a, record_b = _ready(env)
        alice = env.member("Alice")
        bob = env.member("Bob")
        now = env.now
        this_month = period_of(now)
        env.usage_row(alice.id, 2.0, account_id=record_a.id)
        env.usage_row(alice.id, 3.0, account_id=record_a.id)
        env.usage_row(bob.id, 7.0, account_id=record_b.id)
        env.usage_row(bob.id, 11.0, ts=now - 40 * DAY)
        env.account_usage(record_a.id, alice.id, 5.0)
        env.account_usage(record_b.id, bob.id, 7.0)
        env.send("DELETE", f"/accounts/{record_b.id}")

        current = env.get("/usage", params={"period": this_month})
        default = env.get("/usage")
        earlier = env.get("/usage", params={"period": period_of(now - 40 * DAY)})

        assert current.status_code == 200, current.text
        body = current.json()
        assert set(body) == {"period", "members", "accounts", "daily"}
        assert body["period"] == this_month and default.json() == body
        members = {row["id"]: row for row in body["members"]}
        assert members[bob.id] == {"id": bob.id, "name": "Bob", "requests": 1, "credits": 7.0}
        assert members[alice.id] == {"id": alice.id, "name": "Alice", "requests": 2, "credits": 5.0}
        assert [row["id"] for row in body["members"]][:2] == [bob.id, alice.id]
        assert all(row["credits"] == 0.0 for row in body["members"][2:])
        assert body["accounts"] == [
            {"id": record_b.id, "name": None, "credits": 7.0, "removed": True},
            {"id": record_a.id, "name": None, "credits": 5.0, "removed": False},
        ]
        assert len(body["daily"]) == 30
        assert sum(credits for _, credits in body["daily"]) == pytest.approx(12.0)
        assert earlier.json()["period"] == period_of(now - 40 * DAY)
        assert {row["id"]: row["credits"] for row in earlier.json()["members"]}[bob.id] == 11.0
        assert earlier.json()["daily"] == body["daily"]

    def test_usage_named_live_account_is_not_removed(self, admin) -> None:
        """
        What it does: Names one account and gives the other no usage, then reads usage.
        Purpose: A live account is removed false with its name, also with zero credits.
        """
        env = admin
        record_a, record_b = _ready(env)
        env.send("PATCH", f"/accounts/{record_a.id}", {"name": "Team A"})
        env.account_usage(record_a.id, env.member("Alice").id, 2.0)

        accounts = env.get("/usage").json()["accounts"]

        assert accounts == [
            {"id": record_a.id, "name": "Team A", "credits": 2.0, "removed": False},
            {"id": record_b.id, "name": None, "credits": 0.0, "removed": False},
        ]

    def test_usage_without_a_pool_marks_used_accounts_removed(self, admin_session) -> None:
        """
        What it does: Per-account usage while no account pool is attached.
        Purpose: No account is live, so each used account is removed true (name null),
        the same as the admin page shows it today.
        """
        env = admin_session
        env.account_usage(4, env.member("Alice").id, 3.0)

        accounts = env.get("/usage").json()["accounts"]

        assert accounts == [{"id": 4, "name": None, "credits": 3.0, "removed": True}]

    def test_recent_usage_endpoint(self, admin_session) -> None:
        """
        What it does: Three rows of two members, read with filters and a before cursor.
        Purpose: Items are UsageRow fields, newest first, filtered and paged.
        """
        env = admin_session
        alice = env.member("Alice")
        bob = env.member("Bob")
        now = env.now
        env.usage_row(alice.id, 1.0, ts=now - 30, account_id=3)
        env.usage_row(bob.id, 2.0, ts=now - 20)
        env.usage_row(alice.id, 3.0, ts=now - 10, account_id=3)

        everything = env.get("/usage/recent")
        page = env.get("/usage/recent", params={"limit": 1, "before": now - 15})
        own = env.get("/usage/recent", params={"member_id": alice.id})
        by_account = env.get("/usage/recent", params={"account_id": 3, "limit": 200})

        items = everything.json()["items"]
        assert [item["credits"] for item in items] == [3.0, 2.0, 1.0]
        assert set(items[0]) == {
            "id", "ts", "member_id", "member_name", "account_id", "api", "model", "stream",
            "status", "outcome", "credits",
        }
        assert [item["id"] for item in items] == [3, 2, 1]
        assert items[0]["member_name"] == "Alice" and items[0]["stream"] is True
        assert [item["credits"] for item in page.json()["items"]] == [2.0]
        assert [item["credits"] for item in own.json()["items"]] == [3.0, 1.0]
        assert [item["credits"] for item in by_account.json()["items"]] == [3.0, 1.0]

    def test_recent_usage_cursor_keeps_same_ts_rows_at_a_page_boundary(
        self, admin_session
    ) -> None:
        """
        What it does: Three rows share one ts; pages of 2 are read the way the admin
        page does, passing the last item's ts as before and its id as before_id.
        Purpose: Every row comes back exactly once, newest first by (ts, id); the same
        page read with before alone (older clients) still returns only older rows.
        """
        env = admin_session
        alice = env.member("Alice")
        now = env.now
        env.usage_row(alice.id, 1.0, ts=now - 20)
        for credits in (2.0, 3.0, 4.0):
            env.usage_row(alice.id, credits, ts=now - 10)

        first = env.get("/usage/recent", params={"limit": 2}).json()["items"]
        cursor = {"before": first[-1]["ts"], "before_id": first[-1]["id"]}
        second = env.get("/usage/recent", params={"limit": 2, **cursor}).json()["items"]
        ts_only = env.get("/usage/recent", params={"limit": 2, "before": first[-1]["ts"]})

        seen = [item["id"] for item in first + second]
        assert seen == [4, 3, 2, 1]
        assert [item["credits"] for item in second] == [2.0, 1.0]
        assert [item["id"] for item in ts_only.json()["items"]] == [1]

    @pytest.mark.parametrize(
        "params",
        [{"before_id": 3}, {"before_id": 0, "before": 1.0}, {"before_id": 2**63, "before": 1.0},
         {"before_id": "x", "before": 1.0}],
        ids=["id-without-ts", "id-0", "id-too-big", "id-text"],
    )
    def test_recent_usage_cursor_validation(self, admin_session, params) -> None:
        """
        What it does: before_id without before, and out-of-range or malformed ids.
        Purpose: 400 invalid_input; an id alone is no position in (ts, id) order.
        """
        _assert_error(admin_session.get("/usage/recent", params=params), 400, "invalid_input")

    @pytest.mark.parametrize(
        "params",
        [{"limit": 0}, {"limit": 201}, {"limit": "x"}, {"before": "nan"}, {"before": "inf"},
         {"member_id": "abc"}, {"account_id": 1.5}, {"member_id": 2**63},
         {"account_id": 10**30}],
        ids=["limit-0", "limit-201", "limit-text", "before-nan", "before-inf", "member-text",
             "account-float", "member-too-big", "account-too-big"],
    )
    def test_recent_usage_query_validation(self, admin_session, params) -> None:
        """
        What it does: Out-of-range and malformed query values.
        Purpose: 400 invalid_input.
        """
        _assert_error(admin_session.get("/usage/recent", params=params), 400, "invalid_input")


class TestOverviewAuditSettings:
    """GET /overview, GET /audit and the settings routes."""

    def test_overview_numbers(self, admin, monkeypatch) -> None:
        """
        What it does: One healthy and one exhausted account, two members with requests this
        month and one with a request only last month.
        Purpose: Available/total accounts, this month's credits and active members, period,
        reset time, device login and debug flags.
        """
        env = admin
        _, record_b = _ready(env)
        account_b = env.manager.get_account(record_b.pool_id)
        account_b.quota_state = QUOTA_EXHAUSTED
        account_b.quota_until = time.time() + 3600
        alice, bob, carol = env.member("Alice"), env.member("Bob"), env.member("Carol")
        env.usage_row(alice.id, 1.25)
        env.usage_row(bob.id, 2.5)
        env.usage_row(carol.id, 9.0, ts=env.now - 40 * DAY)
        monkeypatch.setattr(config, "DEBUG_MODE", "all")  # ignored: the runtime decides
        env.runtime.debug_mode.set(False, actor="admin")
        before = env.now

        body = env.get("/overview").json()

        assert body == {
            "accounts_available": 1, "accounts_total": 2, "credits_this_month": 3.75,
            "active_members": 2, "debug_logging": False, "device_login_configured": True,
            "period": period_of(before), "resets_at": next_reset_at(before),
        }

    def test_overview_without_pool(self, admin_session, monkeypatch) -> None:
        """
        What it does: Reads the overview with no account pool and debug logging on.
        Purpose: 200 with zero accounts (not 503) and debug_logging true (the runtime
        switch, not kiro.config.DEBUG_MODE).
        """
        monkeypatch.setattr(config, "DEBUG_MODE", "off")
        admin_session.runtime.debug_mode.set(True, actor="admin")

        body = admin_session.get("/overview").json()

        assert body["accounts_available"] == 0 and body["accounts_total"] == 0
        assert body["debug_logging"] is True and body["active_members"] == 0

    def test_audit_lists_newest_first_with_member_names(self, admin_session) -> None:
        """
        What it does: Admin, member and system audit rows, read in pages.
        Purpose: Newest first; member actors carry the member's name in actor_name;
        detail is an object; before_id pages; detail_json never appears.
        """
        env = admin_session
        alice = env.member("Alice")

        def write(conn: sqlite3.Connection) -> None:
            now = time.time()
            record_audit(conn, now, f"member:{alice.id}", "account.pause", "account:3")
            record_audit(conn, now, "system", "account.reauth_needed", "account:3")
            record_audit(conn, now, "member:9999", "account.leave", "account:4")

        env.run_sync(env.runtime.store.run(write))

        everything = env.get("/audit").json()["items"]
        first = env.get("/audit", params={"limit": 2}).json()["items"]
        rest = env.get("/audit", params={"before_id": first[-1]["id"]}).json()["items"]

        assert [e["id"] for e in everything] == sorted((e["id"] for e in everything), reverse=True)
        assert set(everything[0]) == {
            "id", "ts", "actor", "actor_name", "action", "target", "detail",
        }
        assert (everything[0]["actor"], everything[0]["actor_name"]) == ("member:9999", "#9999")
        assert (everything[1]["actor"], everything[1]["actor_name"]) == ("system", None)
        member_row = everything[2]
        assert (
            member_row["actor"], member_row["actor_name"], member_row["action"],
            member_row["target"], member_row["detail"],
        ) == (f"member:{alice.id}", "Alice", "account.pause", "account:3", {})
        create = next(
            e for e in everything if (e["actor"], e["action"]) == ("admin", "member.create")
        )
        assert create["actor_name"] is None and create["detail"]["name"] == "Alice"
        assert first + rest == everything
        assert "detail_json" not in json.dumps(everything)

    @pytest.mark.parametrize(
        "params", [{"limit": 0}, {"limit": 201}, {"before_id": "x"}, {"before_id": 2**63}]
    )
    def test_audit_query_validation(self, admin_session, params) -> None:
        """
        What it does: Out-of-range and malformed audit paging values.
        Purpose: 400 invalid_input.
        """
        _assert_error(admin_session.get("/audit", params=params), 400, "invalid_input")

    def test_settings_reports_data_dir_and_version(self, admin_session, monkeypatch) -> None:
        """
        What it does: Reads settings with the runtime debug switch off and on.
        Purpose: Data dir, version, team mode and TLS reported; debug_logging follows
        the runtime switch, not kiro.config.DEBUG_MODE; tls is false over plain http.
        """
        env = admin_session
        monkeypatch.setattr(config, "DEBUG_MODE", "all")
        env.runtime.debug_mode.set(False, actor="admin")
        off = env.get("/settings").json()
        env.runtime.debug_mode.set(True, actor="admin")
        on = env.get("/settings").json()

        assert off == {
            "debug_logging": False, "data_dir": str(env.runtime.settings.data_dir),
            "version": config.APP_VERSION, "team_mode": False, "tls": False,
            "default_concurrency": env.runtime.settings.default_concurrency,
        }
        assert on["debug_logging"] is True
        assert on["default_concurrency"] == 24

    def test_bootstrap_admin_gets_max_concurrency(self, admin_session) -> None:
        """
        What it does: Lists members of a fresh runtime (only the migrated PROXY_API_KEY admin).
        Purpose: Owner decision: the bootstrap admin is created with MAX_CONCURRENCY (64),
        not the member default (24), so existing PROXY_API_KEY clients are not throttled.
        """
        env = admin_session
        items = env.get("/members").json()["items"]

        (admin,) = [item for item in items if item["role"] == "admin"]
        assert admin["concurrency"] == MAX_CONCURRENCY == 64
        assert env.runtime.settings.default_concurrency == 24

    def test_settings_reports_tls_and_effective_team_mode(
        self, clean_app, platform_runtime, test_client, monkeypatch
    ) -> None:
        """
        What it does: Reads settings over https while team mode is active through the
        bind address (PLATFORM_TEAM_MODE itself is off).
        Purpose: tls reflects the request scheme (direct TLS, or a declared TLS proxy
        once uvicorn rewrote the scheme) and team_mode is the runtime's effective
        team_mode field (Task 10 minor: not read through the debug-mode control).
        """
        monkeypatch.setattr(platform_runtime, "team_mode", True)
        with TestClient(clean_app, base_url="https://testserver") as client:
            login = client.post(
                "/api/login/admin", json={"secret": platform_runtime.settings.admin_secret}
            )
            body = client.get("/api/admin/settings").json()

        assert login.status_code == 200, login.text
        assert platform_runtime.settings.team_mode is False
        assert (body["tls"], body["team_mode"]) == (True, True)

    def test_patch_settings_toggles_debug_logging_with_audit(self, admin_session, monkeypatch) -> None:
        """
        What it does: Turns debug logging on, then off, through PATCH /settings.
        Purpose: The runtime switch selects "errors" then "off"; each response is the
        settings object; each change writes a settings.debug_mode audit row with
        {"enabled": bool}; GET /overview follows; kiro.config.DEBUG_MODE is untouched.
        """
        env = admin_session
        monkeypatch.setattr(config, "DEBUG_MODE", "off")

        on = env.send("PATCH", "/settings", {"debug_logging": True})
        on_mode = env.runtime.debug_mode.current()
        overview_on = env.get("/overview").json()["debug_logging"]
        off = env.send("PATCH", "/settings", {"debug_logging": False})
        off_mode = env.runtime.debug_mode.current()
        events = env.run_sync(list_audit(env.runtime.store, limit=10))

        assert on.status_code == 200, on.text
        assert on.json() == {
            "debug_logging": True, "data_dir": str(env.runtime.settings.data_dir),
            "version": config.APP_VERSION, "team_mode": False, "tls": False,
            "default_concurrency": 24,
        }
        assert (on_mode, overview_on) == ("errors", True)
        assert off.status_code == 200 and off.json()["debug_logging"] is False
        assert off_mode == "off"
        toggles = [e for e in events if e.action == "settings.debug_mode"]
        assert [(e.actor, e.detail) for e in reversed(toggles)] == [
            ("admin", {"enabled": True}), ("admin", {"enabled": False}),
        ]
        assert config.DEBUG_MODE == "off"

    @pytest.mark.parametrize(
        "body",
        [{"debug_logging": "on"}, {"debug_logging": 1}, {"debug_logging": None}, {"tls": True},
         {}, {"debug_logging": True, "tls": True}],
        ids=["text", "int", "null", "unknown-field", "empty", "extra-field"],
    )
    def test_patch_settings_rejects_invalid_bodies(self, admin_session, body) -> None:
        """
        What it does: Sends malformed settings bodies.
        Purpose: 400 invalid_input; the switch is unchanged and no audit row is written.
        """
        env = admin_session
        env.runtime.debug_mode.set(False, actor="admin")

        response = env.send("PATCH", "/settings", body)

        _assert_error(response, 400, "invalid_input")
        assert env.runtime.debug_mode.current() == "off"
        assert "settings.debug_mode" not in env.audit_actions()

    def test_patch_settings_without_csrf_changes_nothing(self, admin_session) -> None:
        """
        What it does: A valid body without the CSRF header.
        Purpose: Refused before the switch changes; no audit row.
        """
        env = admin_session
        env.runtime.debug_mode.set(False, actor="admin")

        response = env.send("PATCH", "/settings", {"debug_logging": True}, csrf=False)

        assert response.status_code == 403
        assert env.runtime.debug_mode.current() == "off"
        assert "settings.debug_mode" not in env.audit_actions()

    def test_patch_settings_audit_failure_leaves_switch_unchanged(
        self, admin_session, monkeypatch
    ) -> None:
        """
        What it does: The audit write fails (the store raises sqlite3.Error).
        Purpose: No unaudited change: the switch stays off and the request fails.
        """
        env = admin_session
        env.runtime.debug_mode.set(False, actor="admin")

        async def failing_run(fn: Any) -> Any:
            raise sqlite3.OperationalError("database is locked (test)")

        monkeypatch.setattr(env.runtime.store, "run", failing_run)
        with pytest.raises(sqlite3.OperationalError):
            env.send("PATCH", "/settings", {"debug_logging": True})

        assert env.runtime.debug_mode.current() == "off"
