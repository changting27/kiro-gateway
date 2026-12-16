# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.sessions: web sessions, the login throttle and
the request helpers.
"""

import ast
import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
import pytest_asyncio
from loguru import logger
from starlette.requests import Request

from kiro.platform import sessions as sessions_module
from kiro.platform.members import Member, MemberService
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import (
    ADMIN_SECRET_FINGERPRINT_KEY,
    LOGIN_FAILURE_LIMIT,
    LOGIN_WINDOW_SECONDS,
    SESSION_ABSOLUTE_SECONDS,
    SESSION_IDLE_SECONDS,
    SESSION_TOUCH_SECONDS,
    THROTTLE_ADMIN,
    THROTTLE_MAX_IPS,
    THROTTLE_MEMBER,
    LoginThrottle,
    SessionService,
    admin_secret_fingerprint_matches,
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
        """
        Args:
            start: Initial Unix time.
        """
        self.now = start

    def __call__(self) -> float:
        """
        Returns:
            The current fake time.
        """
        return self.now


@pytest.fixture
def clock() -> _Clock:
    """A clock starting at a fixed time."""
    return _Clock()


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[PlatformStore]:
    """
    An open store on tmp_path, closed after the test.

    Args:
        tmp_path: The test's directory.

    Yields:
        The open store.
    """
    opened = PlatformStore(tmp_path / "data" / "platform.db")
    await opened.open()
    yield opened
    await opened.close()


@pytest_asyncio.fixture
async def members(store: PlatformStore, clock: _Clock) -> MemberService:
    """
    Args:
        store: The open store.
        clock: The fake clock.

    Returns:
        A MemberService on the store.
    """
    return await MemberService.create(store, clock)


@pytest_asyncio.fixture
async def sessions(store: PlatformStore, members: MemberService, clock: _Clock) -> SessionService:
    """
    Args:
        store: The open store.
        members: The member service.
        clock: The fake clock.

    Returns:
        A SessionService on the store.
    """
    return SessionService(store, members, clock)


async def _member(members: MemberService, name: str = "Alice") -> Member:
    """
    Create a plain member (allowance 10, concurrency 3).

    Args:
        members: The member service.
        name: Member name.

    Returns:
        The new member.
    """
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
            """Connection wrapper that records every executed statement."""

            def __init__(self, conn: sqlite3.Connection) -> None:
                """Wrap the store's connection."""
                self._conn = conn

            def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
                """Record the statement, then run it."""
                statements.append(sql)
                return self._conn.execute(sql, *args)

            def __getattr__(self, name: str) -> Any:
                """Pass every other attribute to the real connection."""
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

    async def test_revoke_session_ends_only_that_session(self, sessions, members) -> None:
        """
        What it does: Ends one of a member's two sessions by its record, then ends it again.
        Purpose: Only that session stops resolving; ending it twice is a no-op.
        """
        alice = await _member(members, "Alice")
        a1, first = await sessions.create(member_id=alice.id, is_admin=False)
        a2, _ = await sessions.create(member_id=alice.id, is_admin=False)

        await sessions.revoke_session(first)
        await sessions.revoke_session(first)

        assert await sessions.resolve(a1) is None
        assert await sessions.resolve(a2) is not None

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


async def _fingerprint_row(store: PlatformStore) -> Optional[str]:
    """The stored admin secret fingerprint, or None."""

    def read(conn: sqlite3.Connection) -> Optional[str]:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'admin_secret_fingerprint'"
        ).fetchone()
        return row[0] if row is not None else None

    return await store.run(read)


# The stored admin-secret fingerprint: scrypt$n$r$p$<16-byte salt hex>$<32-byte hash hex>
_SCRYPT_FORM = re.compile(r"^scrypt\$(\d+)\$(\d+)\$(\d+)\$([0-9a-f]{32})\$([0-9a-f]{64})$")
_PRODUCTION_SCRYPT_N = 2**14
# The cost tests/conftest.py sets for the whole session
_TEST_SCRYPT_N = 2**4
# INFO line when the stored value is not a fingerprint this version can check
_OUTDATED_LOG = (
    "Admin secret fingerprint missing, unreadable or outdated; signed out {count} "
    "admin session(s) and stored a new one"
)


def _scrypt_guess(secret: bytes, salt: bytes, n: int) -> bytes:
    """The scrypt hash an attacker must compute for one guess."""
    return hashlib.scrypt(secret, salt=salt, n=n, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


async def _setting(store: PlatformStore, key: str) -> Optional[str]:
    """One settings value, or None."""

    def read(conn: sqlite3.Connection) -> Optional[str]:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row is not None else None

    return await store.run(read)


async def _set_fingerprint_row(store: PlatformStore, value: str) -> None:
    """Store a raw admin secret fingerprint value."""
    await store.run(
        lambda conn: conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            (ADMIN_SECRET_FINGERPRINT_KEY, value),
        )
    )


def _spy_scrypt(monkeypatch: Any) -> List[Dict[str, Any]]:
    """
    Record every hashlib.scrypt call (its cost n and the calling thread's name).

    Returns:
        The list the calls are appended to.
    """
    calls: List[Dict[str, Any]] = []
    real_scrypt = hashlib.scrypt

    def spy(password: bytes, **kwargs: Any) -> bytes:
        calls.append({"n": kwargs.get("n"), "thread": threading.current_thread().name})
        return real_scrypt(password, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", spy)
    return calls


@contextlib.contextmanager
def _capture_logs() -> Iterator[List[str]]:
    """Capture loguru messages."""
    messages: List[str] = []
    sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    try:
        yield messages
    finally:
        logger.remove(sink_id)


@pytest.mark.asyncio
class TestAdminSecretChange:
    """Admin sessions are tied to PLATFORM_ADMIN_SECRET across restarts."""

    async def _start(self, settings: PlatformSettings, clock: _Clock) -> PlatformRuntime:
        """Open a runtime on the settings' data dir."""
        return await PlatformRuntime.create(settings, clock)

    async def test_same_secret_keeps_admin_session_across_reopen(self, tmp_path, clock) -> None:
        """
        What it does: Signs the admin in, restarts with the same admin secret.
        Purpose: An unchanged secret keeps the admin session (sessions survive restarts).
        """
        settings = PlatformSettings.for_tests(tmp_path / "platform")
        runtime = await self._start(settings, clock)
        raw, created = await runtime.sessions.create(member_id=None, is_admin=True)
        await runtime.close()

        with _capture_logs() as logs:
            again = await self._start(settings, clock)
        try:
            assert await again.sessions.resolve(raw) == created
            assert not any("signed out" in m for m in logs)
        finally:
            await again.close()

    async def test_changed_secret_signs_out_admins_and_keeps_members(self, tmp_path, clock) -> None:
        """
        What it does: Signs in the admin twice and a member once, restarts with a new secret.
        Purpose: Every admin session is deleted, the member session is kept, one INFO line
        gives the count, and no log line or settings row holds either secret.
        """
        old = PlatformSettings.for_tests(tmp_path / "platform")
        runtime = await self._start(old, clock)
        admin1, _ = await runtime.sessions.create(member_id=None, is_admin=True)
        admin2, _ = await runtime.sessions.create(member_id=None, is_admin=True)
        alice = await _member(runtime.members)
        member_raw, member_session = await runtime.sessions.create(member_id=alice.id, is_admin=False)
        old_fingerprint = await _fingerprint_row(runtime.store)
        await runtime.close()
        new = dataclasses.replace(old, admin_secret="rotated-admin-secret-EXAMPLE-9876")

        with _capture_logs() as logs:
            again = await self._start(new, clock)
        try:
            assert await again.sessions.resolve(admin1) is None
            assert await again.sessions.resolve(admin2) is None
            assert await again.sessions.resolve(member_raw) == member_session
            signed_out = [m for m in logs if "signed out" in m]
            assert signed_out == ["Admin secret changed; signed out 2 admin session(s)"]
            new_fingerprint = await _fingerprint_row(again.store)
            assert new_fingerprint not in (None, old_fingerprint)
            assert admin_secret_fingerprint_matches(new.admin_secret, new_fingerprint)
            assert not admin_secret_fingerprint_matches(old.admin_secret, new_fingerprint)
            for value in (old.admin_secret, new.admin_secret, old_fingerprint, new_fingerprint):
                assert not any(value in m for m in logs)
            assert old.admin_secret not in (old_fingerprint, new_fingerprint)
            assert new.admin_secret not in (old_fingerprint, new_fingerprint)
        finally:
            await again.close()

        with _capture_logs() as logs:
            third = await self._start(new, clock)
        try:
            assert not any("signed out" in m for m in logs)
            assert len([r for r in await _rows(third.store) if r[2] == 0]) == 1
        finally:
            await third.close()

    async def test_missing_fingerprint_signs_out_existing_admin_sessions(
        self, store, members, sessions
    ) -> None:
        """
        What it does: A database from before the check (admin session, no fingerprint row).
        Purpose: Fail closed: the admin signs in again once; member sessions are kept.
        """
        admin_raw, _ = await sessions.create(member_id=None, is_admin=True)
        alice = await _member(members)
        member_raw, _ = await sessions.create(member_id=alice.id, is_admin=False)
        assert await _fingerprint_row(store) is None

        ended = await sessions.sign_out_admins_on_secret_change("s" * 32)

        assert ended == 1
        assert await sessions.resolve(admin_raw) is None
        assert await sessions.resolve(member_raw) is not None
        assert admin_secret_fingerprint_matches("s" * 32, await _fingerprint_row(store))
        assert await sessions.sign_out_admins_on_secret_change("s" * 32) == 0

    async def test_stored_fingerprint_is_salted_scrypt_not_a_fast_hash(
        self, tmp_path, clock
    ) -> None:
        """
        What it does: Starts a runtime, parses the stored fingerprint and tries to
            reproduce it with fast hashes of the secret and with scrypt.
        Purpose: The value has the scrypt$16384$8$1$<salt>$<hash> form; no fast
            hash (HMAC with the install pepper, as stored before, or SHA-256 with
            or without the salt) of the secret appears in it, so checking a guess
            costs one scrypt call; a second install salts the same secret apart.
        """
        settings = PlatformSettings.for_tests(tmp_path / "one")
        runtime = await self._start(settings, clock)
        try:
            stored = await _fingerprint_row(runtime.store)
            pepper = bytes.fromhex(await _setting(runtime.store, "key_pepper"))
        finally:
            await runtime.close()
        other = await self._start(PlatformSettings.for_tests(tmp_path / "two"), clock)
        try:
            other_stored = await _fingerprint_row(other.store)
        finally:
            await other.close()

        match = _SCRYPT_FORM.match(stored)
        assert match is not None, stored
        n, r, p = (int(match.group(i)) for i in (1, 2, 3))
        assert (n, r, p) == (sessions_module.FINGERPRINT_SCRYPT_N, 8, 1)
        salt, digest = bytes.fromhex(match.group(4)), bytes.fromhex(match.group(5))
        secret = settings.admin_secret.encode("utf-8")
        fast_forms = [
            hmac.new(pepper, secret, hashlib.sha256).hexdigest(),
            hashlib.sha256(secret).hexdigest(),
            hashlib.sha256(salt + secret).hexdigest(),
            hashlib.sha256(secret + salt).hexdigest(),
            hmac.new(salt, secret, hashlib.sha256).hexdigest(),
        ]
        assert not any(form in stored for form in fast_forms)
        assert _scrypt_guess(secret, salt, n) == digest
        assert _scrypt_guess(b"wrong-guess-EXAMPLE", salt, n) != digest
        assert other_stored != stored
        assert admin_secret_fingerprint_matches(settings.admin_secret, other_stored)

    async def test_old_hmac_fingerprint_counts_as_changed_once(
        self, store, members, sessions
    ) -> None:
        """
        What it does: A database from before the scrypt change stores the HMAC form
            of the unchanged secret, with an admin and a member session.
        Purpose: The old form counts as changed: admin sessions are signed out once,
            member sessions kept, the scrypt form replaces it, and the next start
            keeps a new admin session. No log line holds the secret or either value.
        """
        secret = "s" * 32
        legacy = hmac.new(members._pepper, secret.encode("utf-8"), hashlib.sha256).hexdigest()
        await _set_fingerprint_row(store, legacy)
        admin_raw, _ = await sessions.create(member_id=None, is_admin=True)
        alice = await _member(members)
        member_raw, _ = await sessions.create(member_id=alice.id, is_admin=False)

        with _capture_logs() as logs:
            ended = await sessions.sign_out_admins_on_secret_change(secret)
        stored = await _fingerprint_row(store)
        fresh_raw, _ = await sessions.create(member_id=None, is_admin=True)
        again = await sessions.sign_out_admins_on_secret_change(secret)

        assert ended == 1
        assert await sessions.resolve(admin_raw) is None
        assert await sessions.resolve(member_raw) is not None
        assert _SCRYPT_FORM.match(stored) and admin_secret_fingerprint_matches(secret, stored)
        assert again == 0 and await sessions.resolve(fresh_raw) is not None
        assert [m for m in logs if "signed out" in m] == [_OUTDATED_LOG.format(count=1)]
        for value in (secret, legacy, stored):
            assert not any(value in m for m in logs)

    @pytest.mark.parametrize(
        "stored,outcome",
        [
            ("", "outdated"),
            ("not-a-fingerprint", "outdated"),
            ("scrypt$16384$8$1$zz$zz", "outdated"),
            ("scrypt$16384$8$1$" + "00" * 16 + "$" + "00" * 31, "outdated"),
            ("pbkdf2$16384$8$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$016$8$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$1000$8$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$8$8$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$65536$8$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$1048576$8$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$16384$16$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$16384$8$2$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$16384$1$1$" + "00" * 16 + "$" + "00" * 32, "outdated"),
            ("scrypt$1024$8$1$" + "00" * 16 + "$" + "00" * 32, "changed"),
        ],
        ids=[
            "empty", "garbage", "bad-hex", "short-hash", "other-scheme", "leading-zero",
            "n-not-a-power-of-two", "n-below-2-pow-4", "n-above-2-pow-15", "n-over-maxmem",
            "other-r", "other-p", "lower-r", "other-secret",
        ],
    )
    async def test_unreadable_or_foreign_fingerprint_is_replaced(
        self, store, sessions, monkeypatch, stored, outcome
    ) -> None:
        """
        What it does: Stores values that are not this format, that carry an n
            outside 2**4..2**15 or an r or p this version does not write, or that
            another secret gave, then checks the unchanged secret.
        Purpose: Each ends the admin sessions and is replaced by a fingerprint at
            the current cost, without an error. Values with other parameters are
            outdated: scrypt never runs with them (only the new value is derived).
            A value of another secret is checked and counts as changed. Each
            outcome logs its own line.
        """
        await _set_fingerprint_row(store, stored)
        admin_raw, _ = await sessions.create(member_id=None, is_admin=True)
        calls = _spy_scrypt(monkeypatch)

        with _capture_logs() as logs:
            ended = await sessions.sign_out_admins_on_secret_change("s" * 32)
        scrypt_n = [call["n"] for call in calls]

        replaced = await _fingerprint_row(store)
        current_n = sessions_module.FINGERPRINT_SCRYPT_N
        assert ended == 1 and await sessions.resolve(admin_raw) is None
        assert int(_SCRYPT_FORM.match(replaced).group(1)) == current_n
        assert admin_secret_fingerprint_matches("s" * 32, replaced)
        signed_out = [m for m in logs if "signed out" in m]
        if outcome == "outdated":
            assert scrypt_n == [current_n]
            assert signed_out == [_OUTDATED_LOG.format(count=1)]
        else:
            assert scrypt_n == [1024, current_n]
            assert signed_out == ["Admin secret changed; signed out 1 admin session(s)"]

    @pytest.mark.parametrize("n", [2**4, 2**15], ids=["2-pow-4", "2-pow-15"])
    async def test_fingerprint_at_the_cost_bounds_verifies(self, monkeypatch, n) -> None:
        """
        What it does: Derives fingerprints with n at the lowest and highest
            accepted cost and checks them against the right and a wrong secret.
        Purpose: Both bounds are accepted with r = 8, p = 1, and still tell secrets apart.
        """
        monkeypatch.setattr(sessions_module, "FINGERPRINT_SCRYPT_N", n)

        stored = sessions_module.derive_admin_secret_fingerprint("s" * 32)

        assert stored.startswith(f"scrypt${n}$8$1$")
        assert admin_secret_fingerprint_matches("s" * 32, stored)
        assert not admin_secret_fingerprint_matches("t" * 32, stored)

    async def test_production_scrypt_cost_is_2_pow_14(self) -> None:
        """
        What it does: Reads the FINGERPRINT_SCRYPT_N assignment from the module
            source (the attribute is lowered for the test session).
        Purpose: Production fingerprints keep n = 2**14; the test session runs at
            2**4 only because tests/conftest.py patches the attribute.
        """
        tree = ast.parse(Path(sessions_module.__file__).read_text(encoding="utf-8"))
        values = [
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(getattr(t, "id", None) == "FINGERPRINT_SCRYPT_N" for t in node.targets)
        ]

        assert len(values) == 1
        expression = compile(ast.Expression(values[0]), "<n>", "eval")
        source_value = eval(expression, {"__builtins__": {}})
        assert source_value == _PRODUCTION_SCRYPT_N
        assert sessions_module.FINGERPRINT_SCRYPT_N == _TEST_SCRYPT_N

    async def test_value_stored_at_low_cost_still_verifies_after_the_cost_changes(
        self, store, sessions, monkeypatch
    ) -> None:
        """
        What it does: Stores a fingerprint derived with n = 2**4, raises the module
            cost to 2**14, then checks the same secret.
        Purpose: Verification uses the n, r and p stored in the value, not the
            current constant: the value still matches, scrypt runs with n = 2**4,
            the admin session is kept and the value is not rewritten. A value
            derived now records the new cost.
        """
        monkeypatch.setattr(sessions_module, "FINGERPRINT_SCRYPT_N", _TEST_SCRYPT_N)
        assert await sessions.sign_out_admins_on_secret_change("s" * 32) == 0
        stored = await _fingerprint_row(store)
        assert int(_SCRYPT_FORM.match(stored).group(1)) == _TEST_SCRYPT_N
        admin_raw, admin_session = await sessions.create(member_id=None, is_admin=True)
        monkeypatch.setattr(sessions_module, "FINGERPRINT_SCRYPT_N", _PRODUCTION_SCRYPT_N)
        calls = _spy_scrypt(monkeypatch)

        matched = admin_secret_fingerprint_matches("s" * 32, stored)
        ended = await sessions.sign_out_admins_on_secret_change("s" * 32)

        assert matched is True
        assert ended == 0
        assert [call["n"] for call in calls] == [_TEST_SCRYPT_N, _TEST_SCRYPT_N]
        assert await _fingerprint_row(store) == stored
        assert await sessions.resolve(admin_raw) == admin_session
        assert not admin_secret_fingerprint_matches("t" * 32, stored)
        fresh = sessions_module.derive_admin_secret_fingerprint("s" * 32)
        assert int(_SCRYPT_FORM.match(fresh).group(1)) == _PRODUCTION_SCRYPT_N

    async def test_check_runs_once_per_start_off_the_event_loop(
        self, tmp_path, clock, monkeypatch
    ) -> None:
        """
        What it does: Starts with a new, the same, then a changed secret, counting
            asyncio.to_thread calls and noting the thread of each scrypt call.
        Purpose: Each start runs one fingerprint check in a worker thread, never on
            the event loop or the store's thread; scrypt runs once per start
            (derive, or verify) and twice when the secret changed (verify, derive).
        """
        settings = PlatformSettings.for_tests(tmp_path / "platform")
        changed = dataclasses.replace(settings, admin_secret="rotated-admin-secret-EXAMPLE-9876")
        to_thread_calls: List[str] = []
        real_to_thread = asyncio.to_thread

        async def counting_to_thread(fn: Callable[..., Any], *args: Any) -> Any:
            to_thread_calls.append(fn.__name__)
            return await real_to_thread(fn, *args)

        monkeypatch.setattr(sessions_module.asyncio, "to_thread", counting_to_thread)
        calls = _spy_scrypt(monkeypatch)
        scrypt_counts: List[int] = []
        for current in (settings, settings, changed):
            before = len(calls)
            runtime = await self._start(current, clock)
            await runtime.close()
            scrypt_counts.append(len(calls) - before)

        loop_thread = threading.current_thread().name
        assert to_thread_calls == ["_check_admin_secret"] * 3
        assert scrypt_counts == [1, 1, 2]
        assert all(call["thread"] != loop_thread for call in calls)
        assert not any(call["thread"].startswith("platform-db") for call in calls)

    async def test_missing_scrypt_fails_startup_without_falling_back(
        self, tmp_path, clock, monkeypatch
    ) -> None:
        """
        What it does: Starts once normally with an admin session, then starts again
            on a Python without hashlib.scrypt.
        Purpose: Startup fails with an error naming scrypt; nothing is written (no
            HMAC fallback), so the stored value and the admin session are unchanged.
        """
        settings = PlatformSettings.for_tests(tmp_path / "platform")
        runtime = await self._start(settings, clock)
        admin_raw, admin_session = await runtime.sessions.create(member_id=None, is_admin=True)
        stored = await _fingerprint_row(runtime.store)
        await runtime.close()

        with monkeypatch.context() as patch:
            patch.delattr(hashlib, "scrypt")
            with pytest.raises(RuntimeError, match="hashlib.scrypt"):
                await self._start(settings, clock)

        again = await self._start(settings, clock)
        try:
            assert await _fingerprint_row(again.store) == stored
            assert await again.sessions.resolve(admin_raw) == admin_session
        finally:
            await again.close()


class TestLoginThrottle:
    """Per-(kind, IP) login failure limit."""

    def test_sixth_failure_blocked_with_retry_after(self, clock) -> None:
        """
        What it does: Records five admin failures 2 s apart, then checks the IP.
        Purpose: Blocked until the oldest failure leaves the 60 s window.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is None
            throttle.record_failure("192.0.2.1", THROTTLE_ADMIN)
            clock.now += 2

        retry = throttle.retry_after("192.0.2.1", THROTTLE_ADMIN)
        assert retry == LOGIN_WINDOW_SECONDS - 2 * LOGIN_FAILURE_LIMIT
        assert isinstance(retry, int)
        clock.now = _START + LOGIN_WINDOW_SECONDS - 0.5
        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) == 1
        clock.now = _START + LOGIN_WINDOW_SECONDS
        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is None

    def test_window_slides(self, clock) -> None:
        """
        What it does: Lets the oldest failure expire, then fails once more.
        Purpose: The window slides; the count never resets wholesale.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)
            clock.now += 1
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is not None

        clock.now = _START + LOGIN_WINDOW_SECONDS
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is None
        throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) == 1

    def test_success_clears(self, clock) -> None:
        """
        What it does: Records a success after five failures of the same kind.
        Purpose: The IP's failures of that kind are forgotten.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1", THROTTLE_ADMIN)
        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is not None

        throttle.record_success("192.0.2.1", THROTTLE_ADMIN)

        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is None
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            throttle.record_failure("192.0.2.1", THROTTLE_ADMIN)
        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is None
        throttle.record_success("198.51.100.9", THROTTLE_ADMIN)

    def test_success_clears_only_its_own_kind(self, clock) -> None:
        """
        What it does: Fails five admin and five member logins, then succeeds as a member.
        Purpose: A member success leaves the admin count intact, and the reverse.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1", THROTTLE_ADMIN)
            throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)

        throttle.record_success("192.0.2.1", THROTTLE_MEMBER)

        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is not None
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is None
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)
        throttle.record_success("192.0.2.1", THROTTLE_ADMIN)
        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is None
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is not None

    def test_kinds_count_separately(self, clock) -> None:
        """
        What it does: Fails five member logins, then checks the admin kind, and the reverse.
        Purpose: One kind's failures never block the other kind.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)
            throttle.record_failure("192.0.2.2", THROTTLE_ADMIN)

        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is None
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is not None
        assert throttle.retry_after("192.0.2.2", THROTTLE_MEMBER) is None
        assert throttle.retry_after("192.0.2.2", THROTTLE_ADMIN) is not None

    @pytest.mark.parametrize("kind", ["", "Admin", "invite", None])
    def test_unknown_kind_rejected(self, clock, kind) -> None:
        """
        What it does: Calls every method with a kind that is not a throttle kind.
        Purpose: ValueError, so a typo cannot create an unthrottled bucket.
        """
        throttle = LoginThrottle(clock)
        for call in (throttle.retry_after, throttle.record_failure, throttle.record_success):
            with pytest.raises(ValueError):
                call("192.0.2.1", kind)
        assert len(throttle) == 0

    def test_ips_are_independent(self, clock) -> None:
        """
        What it does: Blocks one IP and checks two others.
        Purpose: Failures count per IP.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("192.0.2.1", THROTTLE_ADMIN)
        throttle.record_failure("198.51.100.7", THROTTLE_ADMIN)

        assert throttle.retry_after("192.0.2.1", THROTTLE_ADMIN) is not None
        assert throttle.retry_after("192.0.2.2", THROTTLE_ADMIN) is None
        assert throttle.retry_after("198.51.100.7", THROTTLE_ADMIN) is None

    def test_forget_failure_undoes_only_that_attempt(self, clock) -> None:
        """
        What it does: Counts five attempts (two at the same time), forgets one, then
                      forgets an unknown time, an expired attempt and a dropped entry.
        Purpose: Exactly one counted attempt is removed, the others stay; forgetting
                 something no longer counted is a no-op and never raises.
        """
        throttle = LoginThrottle(clock)
        times = []
        for step in range(LOGIN_FAILURE_LIMIT):
            times.append(throttle.record_failure("192.0.2.1", THROTTLE_MEMBER))
            if step != 1:
                clock.now += 1
        assert times[1] == times[2] and times[0] == _START
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is not None

        throttle.forget_failure("192.0.2.1", THROTTLE_MEMBER, times[1])

        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is None
        throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is not None
        throttle.forget_failure("192.0.2.1", THROTTLE_MEMBER, _START - 999)
        throttle.forget_failure("198.51.100.1", THROTTLE_MEMBER, _START)
        throttle.forget_failure("192.0.2.1", THROTTLE_ADMIN, _START)
        assert throttle.retry_after("192.0.2.1", THROTTLE_MEMBER) is not None

    def test_forget_the_only_failure_drops_the_entry(self, clock) -> None:
        """
        What it does: Counts one attempt and forgets it.
        Purpose: The (kind, IP) entry is removed, so forgotten attempts take no space.
        """
        throttle = LoginThrottle(clock)
        recorded = throttle.record_failure("192.0.2.1", THROTTLE_MEMBER)

        throttle.forget_failure("192.0.2.1", THROTTLE_MEMBER, recorded)

        assert len(throttle) == 0
        with pytest.raises(ValueError):
            throttle.forget_failure("192.0.2.1", "invite", recorded)

    def test_tracking_is_bounded(self, clock) -> None:
        """
        What it does: Blocks one IP, then fails once from THROTTLE_MAX_IPS other (kind, IP) entries.
        Purpose: At most THROTTLE_MAX_IPS entries are tracked; the oldest go first.
        """
        throttle = LoginThrottle(clock)
        for _ in range(LOGIN_FAILURE_LIMIT):
            throttle.record_failure("203.0.113.9", THROTTLE_ADMIN)
        for index in range(THROTTLE_MAX_IPS // 2):
            ip = f"10.{index // 65536}.{index // 256 % 256}.{index % 256}"
            throttle.record_failure(ip, THROTTLE_ADMIN)
            throttle.record_failure(ip, THROTTLE_MEMBER)

        assert len(throttle) == THROTTLE_MAX_IPS
        assert throttle.retry_after("203.0.113.9", THROTTLE_ADMIN) is None
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            throttle.record_failure("10.0.0.0", THROTTLE_MEMBER)
        assert throttle.retry_after("10.0.0.0", THROTTLE_MEMBER) is not None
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

    @pytest.mark.parametrize("allow_plain_http", [False, True], ids=["direct", "proxied"])
    def test_client_ip_is_the_asgi_client(self, tmp_path, allow_plain_http) -> None:
        """
        What it does: Sends X-Forwarded-For with allow_plain_http off and on.
        Purpose: client_ip never parses the header; uvicorn alone applies it
                 (main.uvicorn_options), so forged values cannot pick the throttle key.
        """
        settings = PlatformSettings.for_tests(tmp_path, allow_plain_http=allow_plain_http)
        forwarded = _request([("X-Forwarded-For", "203.0.113.5, 198.51.100.2")])
        loopback = _request(
            [("X-Forwarded-For", "203.0.113.5")], client=("127.0.0.1", 50000)
        )

        assert client_ip(forwarded, settings) == "192.0.2.10"
        assert client_ip(loopback, settings) == "127.0.0.1"
        assert client_ip(_request(client=None), settings) == "unknown"

    @pytest.mark.parametrize("allow_plain_http", [False, True], ids=["direct", "proxied"])
    def test_is_secure_request_is_the_asgi_scheme(self, tmp_path, allow_plain_http) -> None:
        """
        What it does: Checks https, http and http with X-Forwarded-Proto: https.
        Purpose: Only the request scheme counts; uvicorn alone applies X-Forwarded-Proto.
        """
        settings = PlatformSettings.for_tests(tmp_path, allow_plain_http=allow_plain_http)
        forwarded = _request([("X-Forwarded-Proto", "https")], client=("127.0.0.1", 50000))

        assert is_secure_request(_request(scheme="https"), settings) is True
        assert is_secure_request(_request(), settings) is False
        assert is_secure_request(forwarded, settings) is False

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

    def test_route_label_is_shared_and_dependency_free(self) -> None:
        """
        What it does: Compares the route_label used by sessions and kiro.exceptions,
                      and lists the imports of kiro.platform.labels.
        Purpose: One label function exists, and its module imports nothing from the
                 gateway, so kiro.exceptions cannot pull the platform into an import cycle.
        """
        import kiro.exceptions as exceptions_module
        from kiro.platform import labels

        tree = ast.parse(Path(labels.__file__).read_text(encoding="utf-8"))
        imported = [
            node.module if isinstance(node, ast.ImportFrom) else alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        ]

        assert sessions_module.route_label is labels.route_label
        assert exceptions_module.route_label is labels.route_label
        assert imported and not [name for name in imported if name.split(".")[0] == "kiro"]

    def test_route_label_uses_the_template_not_the_path(self) -> None:
        """
        What it does: Labels a request with a matched route and one without.
        Purpose: The route template is used, never the raw path (which may hold a
                 token); an unmatched request gets a fixed label.
        """
        from kiro.platform.labels import route_label

        class _Route:
            path = "/invite/{token}"

        matched = _request()
        matched.scope["path"] = "/invite/secret-token-value"
        matched.scope["route"] = _Route()

        assert route_label(matched) == "GET /invite/{token}"
        assert route_label(_request()) == "GET a platform route"
