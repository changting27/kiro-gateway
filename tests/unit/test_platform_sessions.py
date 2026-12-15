# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.sessions: web sessions, the login throttle and
the request helpers.
"""

import hashlib
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pytest
import pytest_asyncio
from starlette.requests import Request

from kiro.platform.members import MemberService
from kiro.platform.sessions import (
    LOGIN_FAILURE_LIMIT,
    LOGIN_WINDOW_SECONDS,
    SESSION_ABSOLUTE_SECONDS,
    SESSION_IDLE_SECONDS,
    SESSION_TOUCH_SECONDS,
    THROTTLE_MAX_IPS,
    LoginThrottle,
    SessionService,
    client_ip,
    is_secure_request,
    verify_admin_secret,
)
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStore

_START = 1_800_000_000.0


class _Clock:
    """Manually advanced time source."""

    def __init__(self, start: float = _START) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    """A clock starting at a fixed time."""
    return _Clock()


@pytest_asyncio.fixture
async def store(tmp_path):
    """An open store on tmp_path, closed after the test."""
    opened = PlatformStore(tmp_path / "data" / "platform.db")
    await opened.open()
    yield opened
    await opened.close()


@pytest_asyncio.fixture
async def members(store, clock):
    """A MemberService on the open store."""
    return await MemberService.create(store, clock)


@pytest_asyncio.fixture
async def sessions(store, members, clock):
    """A SessionService on the open store."""
    return SessionService(store, members, clock)


async def _member(members: MemberService, name: str = "Alice"):
    """Create a plain member."""
    return await members.create_member(
        name, allowance_credits=10.0, concurrency=3, actor="admin"
    )


async def _rows(store: PlatformStore) -> List[Tuple[Any, ...]]:
    """Every web_sessions row."""

    def read(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
        return [tuple(r) for r in conn.execute("SELECT * FROM web_sessions")]

    return await store.run(read)


@pytest.mark.asyncio
class TestSessionService:
    """Creating, resolving, expiring and revoking web sessions."""

    async def test_create_and_resolve(self, sessions, members) -> None:
        """
        What it does: Creates a member session and an admin session and resolves them.
        Purpose: The raw id resolves to the stored session; ids and CSRF tokens differ.
        """
        member = await _member(members)
        raw, created = await sessions.create(member_id=member.id, is_admin=False)
        raw_admin, admin = await sessions.create(member_id=None, is_admin=True)

        assert len(raw) >= 43
        assert created.id_hash == hashlib.sha256(raw.encode("utf-8")).hexdigest()
        assert created.member_id == member.id and created.is_admin is False
        assert created.csrf_token and created.csrf_token != raw
        assert created.created_at == created.last_seen_at == _START
        assert await sessions.resolve(raw) == created
        resolved_admin = await sessions.resolve(raw_admin)
        assert resolved_admin == admin and resolved_admin.is_admin is True
        assert resolved_admin.member_id is None
        assert raw_admin != raw and admin.csrf_token != created.csrf_token

    @pytest.mark.parametrize(
        "raw", [None, "", "not-a-session", "x" * 5000, "ключ", "\ud800", 12345]
    )
    async def test_resolve_bad_ids_return_none(self, sessions, raw) -> None:
        """
        What it does: Resolves missing, unknown, oversized, non-ASCII and non-text ids.
        Purpose: Never raises; always None.
        """
        await sessions.create(member_id=None, is_admin=True)
        assert await sessions.resolve(raw) is None

    @pytest.mark.parametrize(
        "member_id, is_admin", [(None, False), (1, True)], ids=["neither", "both"]
    )
    async def test_create_requires_exactly_one_role(
        self, sessions, member_id, is_admin
    ) -> None:
        """
        What it does: Creates a session that is both or neither admin and member.
        Purpose: Rejected before anything is stored.
        """
        with pytest.raises(ValueError):
            await sessions.create(member_id=member_id, is_admin=is_admin)

    async def test_idle_expiry(self, sessions, clock) -> None:
        """
        What it does: Resolves one session exactly 12 h after creation and another 12 h + 1 s after.
        Purpose: The idle limit is inclusive; activity extends it.
        """
        raw_a, _ = await sessions.create(member_id=None, is_admin=True)
        raw_b, _ = await sessions.create(member_id=None, is_admin=True)

        clock.now = _START + SESSION_IDLE_SECONDS
        assert await sessions.resolve(raw_a) is not None
        clock.now = _START + SESSION_IDLE_SECONDS + 1
        assert await sessions.resolve(raw_b) is None
        assert await sessions.resolve(raw_a) is not None

    async def test_absolute_expiry_even_when_active(self, sessions, clock) -> None:
        """
        What it does: Uses a session every hour for 7 days, then once more.
        Purpose: Activity never extends a session past the absolute limit.
        """
        raw, _ = await sessions.create(member_id=None, is_admin=True)
        while clock.now + 3600 <= _START + SESSION_ABSOLUTE_SECONDS:
            clock.now += 3600
            assert await sessions.resolve(raw) is not None

        assert clock.now == _START + SESSION_ABSOLUTE_SECONDS
        clock.now += 1
        assert await sessions.resolve(raw) is None

    async def test_touch_writes_at_most_once_per_minute(
        self, sessions, store, clock, monkeypatch
    ) -> None:
        """
        What it does: Resolves a session many times while counting UPDATE statements.
        Purpose: last_seen_at is written at most once per SESSION_TOUCH_SECONDS.
        """
        statements: List[str] = []
        real_run = store.run

        class _Recorder:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn

            def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
                statements.append(sql)
                return self._conn.execute(sql, *args)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._conn, name)

        async def recording_run(fn: Callable[[Any], Any]) -> Any:
            return await real_run(lambda conn: fn(_Recorder(conn)))

        monkeypatch.setattr(store, "run", recording_run)

        def updates() -> int:
            return sum(1 for s in statements if s.lstrip().upper().startswith("UPDATE"))

        raw, _ = await sessions.create(member_id=None, is_admin=True)
        for _ in range(11):
            clock.now += 5
            assert await sessions.resolve(raw) is not None
        assert updates() == 0

        clock.now = _START + SESSION_TOUCH_SECONDS
        touched = await sessions.resolve(raw)
        assert updates() == 1
        assert touched.last_seen_at == clock.now
        assert await sessions.resolve(raw) is not None
        assert updates() == 1

        clock.now += SESSION_TOUCH_SECONDS - 1
        assert await sessions.resolve(raw) is not None
        assert updates() == 1
        clock.now += 1
        assert await sessions.resolve(raw) is not None
        assert updates() == 2
        monkeypatch.undo()
        assert (await _rows(store))[0][5] == clock.now

    async def test_disabled_member_session_rejected(self, sessions, members) -> None:
        """
        What it does: Disables a signed-in member; resolves a session of a missing member.
        Purpose: Neither session resolves.
        """
        member = await _member(members)
        raw, _ = await sessions.create(member_id=member.id, is_admin=False)
        raw_ghost, _ = await sessions.create(member_id=9999, is_admin=False)
        assert await sessions.resolve(raw) is not None

        await members.set_disabled(member.id, True, actor="admin")

        assert await sessions.resolve(raw) is None
        assert await sessions.resolve(raw_ghost) is None

    async def test_revoke_and_revoke_member(self, sessions, members) -> None:
        """
        What it does: Revokes one session, then all of a member's sessions.
        Purpose: Only the targeted sessions stop resolving; bad ids are a no-op.
        """
        alice = await _member(members, "Alice")
        bob = await _member(members, "Bob")
        a1, _ = await sessions.create(member_id=alice.id, is_admin=False)
        a2, _ = await sessions.create(member_id=alice.id, is_admin=False)
        b1, _ = await sessions.create(member_id=bob.id, is_admin=False)
        admin, _ = await sessions.create(member_id=None, is_admin=True)

        await sessions.revoke(a1)
        assert await sessions.resolve(a1) is None
        assert await sessions.resolve(a2) is not None

        assert await sessions.revoke_member(alice.id) == 1
        assert await sessions.resolve(a2) is None
        assert await sessions.resolve(b1) is not None
        assert await sessions.resolve(admin) is not None
        assert await sessions.revoke_member(alice.id) == 0
        await sessions.revoke("unknown-session-id")
        await sessions.revoke("\ud800")
        await sessions.revoke("")

    async def test_sessions_survive_reopen(self, sessions, store, clock) -> None:
        """
        What it does: Closes and reopens the store, then resolves an earlier session.
        Purpose: Sessions survive a gateway restart.
        """
        raw, created = await sessions.create(member_id=None, is_admin=True)
        await store.close()

        reopened = PlatformStore(store.db_path)
        await reopened.open()
        try:
            again = SessionService(reopened, await MemberService.create(reopened, clock), clock)
            assert await again.resolve(raw) == created
        finally:
            await reopened.close()

    async def test_db_stores_only_hash(self, sessions, store) -> None:
        """
        What it does: Reads every web_sessions column.
        Purpose: The raw session id is never stored, only its SHA-256 hex.
        """
        raw, _ = await sessions.create(member_id=None, is_admin=True)

        rows = await _rows(store)

        assert len(rows) == 1
        assert rows[0][0] == hashlib.sha256(raw.encode("utf-8")).hexdigest()
        assert not any(raw in str(value) for value in rows[0])

    async def test_purge_expired_removes_only_expired(self, sessions, store, clock) -> None:
        """
        What it does: Purges an idle-expired, an absolute-expired and a fresh session.
        Purpose: Only the expired rows are deleted.
        """
        clock.now = _START - SESSION_IDLE_SECONDS - 1
        idle, _ = await sessions.create(member_id=None, is_admin=True)
        clock.now = _START - SESSION_ABSOLUTE_SECONDS - 1
        old, old_session = await sessions.create(member_id=None, is_admin=True)

        def touch(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE web_sessions SET last_seen_at = ? WHERE id_hash = ?",
                (_START, old_session.id_hash),
            )

        await store.run(touch)
        clock.now = _START
        fresh, _ = await sessions.create(member_id=None, is_admin=True)

        assert await sessions.purge_expired() == 2
        assert len(await _rows(store)) == 1
        assert await sessions.resolve(fresh) is not None
        assert await sessions.purge_expired() == 0


class TestLoginThrottle:
    """Per-IP login failure limit."""

    def test_sixth_failure_blocked_with_retry_after(self, clock) -> None:
        """
        What it does: Records five failures 2 s apart, then checks the IP.
        Purpose: Blocked until the oldest failure leaves the 60 s window.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            assert throttle.retry_after("192.0.2.1") is None
            throttle.record_failure("192.0.2.1")
            clock.now += 2

        retry = throttle.retry_after("192.0.2.1")
        assert retry == LOGIN_WINDOW_SECONDS - 2 * LOGIN_FAILURE_LIMIT
        assert isinstance(retry, int)
        clock.now = _START + LOGIN_WINDOW_SECONDS - 0.5
        assert throttle.retry_after("192.0.2.1") == 1
        clock.now = _START + LOGIN_WINDOW_SECONDS
        assert throttle.retry_after("192.0.2.1") is None

    def test_window_slides(self, clock) -> None:
        """
        What it does: Lets the oldest failure expire, then fails once more.
        Purpose: The window slides; the count never resets wholesale.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1")
            clock.now += 1
        assert throttle.retry_after("192.0.2.1") is not None

        clock.now = _START + LOGIN_WINDOW_SECONDS
        assert throttle.retry_after("192.0.2.1") is None
        throttle.record_failure("192.0.2.1")
        assert throttle.retry_after("192.0.2.1") == 1

    def test_success_clears(self, clock) -> None:
        """
        What it does: Records a success after five failures.
        Purpose: The IP's failures are forgotten.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1")
        assert throttle.retry_after("192.0.2.1") is not None

        throttle.record_success("192.0.2.1")

        assert throttle.retry_after("192.0.2.1") is None
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            throttle.record_failure("192.0.2.1")
        assert throttle.retry_after("192.0.2.1") is None
        throttle.record_success("198.51.100.9")

    def test_ips_are_independent(self, clock) -> None:
        """
        What it does: Blocks one IP and checks two others.
        Purpose: Failures count per IP.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1")
        throttle.record_failure("198.51.100.7")

        assert throttle.retry_after("192.0.2.1") is not None
        assert throttle.retry_after("192.0.2.2") is None
        assert throttle.retry_after("198.51.100.7") is None

    def test_tracking_is_bounded(self, clock) -> None:
        """
        What it does: Blocks one IP, then fails once from THROTTLE_MAX_IPS other IPs.
        Purpose: At most THROTTLE_MAX_IPS IPs are tracked; the oldest go first.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("203.0.113.9")
        for index in range(THROTTLE_MAX_IPS):
            throttle.record_failure(f"10.{index // 65536}.{index // 256 % 256}.{index % 256}")

        assert len(throttle) == THROTTLE_MAX_IPS
        assert throttle.retry_after("203.0.113.9") is None
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            throttle.record_failure("10.0.0.0")
        assert throttle.retry_after("10.0.0.0") is not None
        assert len(throttle) == THROTTLE_MAX_IPS


def _request(
    headers: Sequence[Tuple[str, str]] = (),
    *,
    client: Optional[Tuple[str, int]] = ("192.0.2.10", 50000),
    scheme: str = "http",
) -> Request:
    """
    Build a Starlette request from raw parts.

    Args:
        headers: (name, value) pairs; a name may repeat.
        client: Peer address, or None.
        scheme: "http" or "https".

    Returns:
        The request.
    """
    scope: Dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "raw_path": b"/",
        "root_path": "",
        "query_string": b"",
        "scheme": scheme,
        "server": ("testserver", 443 if scheme == "https" else 80),
        "client": client,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers],
    }
    return Request(scope)


class TestHelpers:
    """client_ip, is_secure_request and verify_admin_secret."""

    def test_client_ip_ignores_forwarded_for_unless_behind_proxy(self, tmp_path) -> None:
        """
        What it does: Sends X-Forwarded-For with allow_plain_http off and on.
        Purpose: The header is trusted only behind a TLS proxy, right-most entry.
        """
        direct = PlatformSettings.for_tests(tmp_path)
        proxied = PlatformSettings.for_tests(tmp_path, allow_plain_http=True)
        forwarded = _request([("X-Forwarded-For", "203.0.113.5, 198.51.100.2")])

        assert client_ip(forwarded, direct) == "192.0.2.10"
        assert client_ip(forwarded, proxied) == "198.51.100.2"
        repeated = _request(
            [("X-Forwarded-For", "203.0.113.5"), ("X-Forwarded-For", " 198.51.100.3 , ")]
        )
        assert client_ip(repeated, proxied) == "198.51.100.3"
        assert client_ip(_request([("X-Forwarded-For", " , ")]), proxied) == "192.0.2.10"
        assert client_ip(_request(), proxied) == "192.0.2.10"
        assert client_ip(_request(client=None), direct) == "unknown"
        assert client_ip(_request(client=None), proxied) == "unknown"

    def test_is_secure_request_trusts_forwarded_proto_only_behind_proxy(
        self, tmp_path
    ) -> None:
        """
        What it does: Checks https, http and X-Forwarded-Proto with allow_plain_http off and on.
        Purpose: The forwarded scheme counts only behind a TLS proxy.
        """
        direct = PlatformSettings.for_tests(tmp_path)
        proxied = PlatformSettings.for_tests(tmp_path, allow_plain_http=True)
        forwarded = _request([("X-Forwarded-Proto", "https")])

        assert is_secure_request(_request(scheme="https"), direct) is True
        assert is_secure_request(_request(), direct) is False
        assert is_secure_request(forwarded, direct) is False
        assert is_secure_request(forwarded, proxied) is True
        assert is_secure_request(_request([("X-Forwarded-Proto", "http")]), proxied) is False

    def test_verify_admin_secret_cases(self, tmp_path) -> None:
        """
        What it does: Checks right, wrong, missing, empty-configured and non-ASCII secrets.
        Purpose: Only the exact configured secret matches; nothing raises.
        """
        settings = PlatformSettings.for_tests(tmp_path)
        empty = PlatformSettings.for_tests(tmp_path, admin_secret="")
        unicode = PlatformSettings.for_tests(tmp_path, admin_secret="пароль-администратора")

        assert verify_admin_secret(settings.admin_secret, settings) is True
        assert verify_admin_secret(settings.admin_secret + "x", settings) is False
        assert verify_admin_secret(settings.admin_secret[:-1], settings) is False
        assert verify_admin_secret("", settings) is False
        assert verify_admin_secret(None, settings) is False
        assert verify_admin_secret("", empty) is False
        assert verify_admin_secret("anything", empty) is False
        assert verify_admin_secret("секрет-администратора", settings) is False
        assert verify_admin_secret("\ud800", settings) is False
        assert verify_admin_secret("пароль-администратора", unicode) is True
