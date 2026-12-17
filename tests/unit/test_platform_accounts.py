# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.accounts: the account registry, the selection
policy, owner usage and registration-expiry parsing.

A real AccountManager runs on tmp files. Accounts are pre-initialized with
mocked auth, and initialization and usage queries are stubbed, so no network
call is made.
"""

import asyncio
import contextlib
import datetime
import importlib
import json
import math
import os
import shutil
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import (
    Any, AsyncIterator, Callable, ContextManager, Dict, Iterator, List, Optional, Tuple,
)
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from loguru import logger

import kiro.account_manager as account_manager_module
from kiro.account_manager import (
    _USAGE_POLL_ACCOUNT_PAUSE_RANGE,
    QUOTA_BLOCKED,
    QUOTA_EXHAUSTED,
    Account,
    AccountManager,
)
from kiro.platform.accounts import (
    REAUTH_PROMPT_SECONDS,
    STARTUP_REFRESH_MESSAGE,
    STATUS_BLOCKED,
    STATUS_EXHAUSTED,
    STATUS_HEALTHY,
    STATUS_OVERAGE_BLOCKED,
    STATUS_OVERAGE_UNKNOWN,
    STATUS_PAUSED,
    STATUS_REAUTH,
    STATUS_UNINITIALIZED,
    AccountRecord,
    AccountRegistry,
    OwnerAccountUsage,
    SweepResult,
    account_status,
    read_registration_expiry,
)
from kiro.platform.audit import list_audit, record_audit
from kiro.platform.errors import (
    AccountAlreadyInPoolError,
    InviteUsedError,
    OwnerMissingError,
    PlatformInputError,
)
from kiro.platform.members import MemberService
from kiro.platform.store import PlatformStore
from kiro.platform.ticket import RequestTicket, bind_ticket, ticket_holder
from kiro.usage_limits import (
    USAGE_LIMITS_TIMEOUT_SECONDS,
    UsageLimitsError,
    UsageSnapshot,
    parse_usage_limits,
)

DEC_04 = 1796342400.0  # 2026-12-04 00:00 UTC
JAN_02 = 1798848000.0  # 2027-01-02 00:00 UTC
EXPIRY_TEXT = "2027-03-01T00:00:00Z"  # fictional registration expiry
EXPIRY = datetime.datetime(2027, 3, 1, tzinfo=datetime.timezone.utc).timestamp()
DAY = 86400.0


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


def _kiro_db(
    path: Path,
    refresh_token: Optional[str],
    *,
    expires_at: Any = EXPIRY_TEXT,
    registration_key: str = "kirocli:odic:device-registration",
    auth_kv: bool = True,
) -> Path:
    """
    Create a fictional kiro-cli database.

    Args:
        path: Database file.
        refresh_token: Token row's refresh token, or None for no token row.
        expires_at: Registration's client_secret_expires_at, or None for no registration row.
        registration_key: auth_kv key of the registration row.
        auth_kv: False creates a database without an auth_kv table.

    Returns:
        The database path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        if not auth_kv:
            conn.execute("CREATE TABLE other (x TEXT)")
        else:
            conn.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
            if refresh_token is not None:
                conn.execute(
                    "INSERT INTO auth_kv VALUES (?, ?)",
                    ("kirocli:odic:token", json.dumps(
                        {"access_token": "access-EXAMPLE", "refresh_token": refresh_token}
                    )),
                )
            if expires_at is not None:
                conn.execute(
                    "INSERT INTO auth_kv VALUES (?, ?)",
                    (registration_key, json.dumps({
                        "client_id": "client-EXAMPLE",
                        "client_secret": "secret-EXAMPLE",
                        "client_secret_expires_at": expires_at,
                    })),
                )
        conn.commit()
    finally:
        conn.close()
    return path


def _snapshot(overage_enabled: bool) -> UsageSnapshot:
    """A usage snapshot with headroom and the given Kiro-side overage flag."""
    return UsageSnapshot(
        current_usage=10.0,
        usage_limit=1000.0,
        overage_cap=500.0,
        overage_enabled=overage_enabled,
        next_reset_at=DEC_04 + 20 * DAY,
        user_id_hash=None,
        fetched_at=DEC_04,
    )


def _initialize(manager: AccountManager) -> None:
    """Give every pool account mocked auth, as two_account_pool does."""
    for account_id in manager.account_ids():
        account = manager.get_account(account_id)
        account.auth_manager = MagicMock()
        account.model_cache = MagicMock()
        account.model_resolver = MagicMock()


class _Network:
    """Stubs for account initialization and usage queries on one manager."""

    def __init__(self, manager: AccountManager) -> None:
        """
        Args:
            manager: The manager whose network calls are stubbed.
        """
        self.manager = manager
        self.init_ok = True
        self.snapshot: Optional[UsageSnapshot] = None
        self.inits: List[str] = []
        self.fetches = 0

    async def initialize(self, account_id: str) -> bool:
        """Stand-in for AccountManager._initialize_account."""
        self.inits.append(account_id)
        if self.init_ok:
            self.manager.get_account(account_id).auth_manager = MagicMock()
        return self.init_ok

    async def fetch(self, auth_manager: Any) -> UsageSnapshot:
        """Stand-in for fetch_usage_limits."""
        self.fetches += 1
        if self.snapshot is None:
            raise UsageLimitsError("usage query failed (test)")
        return self.snapshot


@contextlib.contextmanager
def _stub_network(manager: AccountManager) -> Iterator[_Network]:
    """Patch initialization and usage queries for one manager."""
    network = _Network(manager)
    with patch.object(manager, "_initialize_account", side_effect=network.initialize), \
            patch("kiro.account_manager.fetch_usage_limits", side_effect=network.fetch):
        yield network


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


@contextlib.contextmanager
def _as_member(member_id: Optional[int], period: str = "2026-12") -> Iterator[None]:
    """Run code as if inside an admitted request of a member (None: no ticket)."""
    with ticket_holder():
        if member_id is not None:
            bind_ticket(RequestTicket(
                member_id=member_id, member_name=f"m{member_id}", key_id=1,
                period=period, started_at=DEC_04,
            ))
        yield


class _Env:
    """Paths, store and helpers shared by one test."""

    def __init__(self, tmp_path: Path, store: PlatformStore, clock: _Clock) -> None:
        """
        Args:
            tmp_path: Per-test directory.
            store: Open platform store.
            clock: Fake clock.
        """
        self.tmp_path = tmp_path
        self.store = store
        self.clock = clock
        self.data_dir = store.db_path.parent
        self.accounts_dir = self.data_dir / "accounts"
        self.creds_file = tmp_path / "credentials.json"
        self.state_file = tmp_path / "state.json"

    def write_credentials(self, entries: List[Dict[str, Any]]) -> None:
        """Write credentials.json."""
        self.creds_file.write_text(json.dumps(entries))

    async def manager(self, initialize: bool = True) -> AccountManager:
        """Load a fresh manager from credentials.json (a gateway start)."""
        manager = AccountManager(str(self.creds_file), str(self.state_file))
        await manager.load_credentials()
        if initialize:
            _initialize(manager)
        return manager

    async def registry(self, manager: AccountManager) -> AccountRegistry:
        """Create and sync a registry (what attach_pool does)."""
        registry = await AccountRegistry.create(self.store, manager, self.clock)
        await registry.sync()
        return registry

    def gateway_db(self, name: str, refresh_token: str) -> Path:
        """A gateway-written account database under <data_dir>/accounts/."""
        return _kiro_db(self.accounts_dir / name / "data.sqlite3", refresh_token)

    def rows(self, sql: str, params: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
        """Read rows with a separate connection."""
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            return [tuple(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[_Env]:
    """
    An open store under tmp_path/platform plus helpers.

    Args:
        tmp_path: The test's directory.

    Yields:
        The test environment; its store is closed afterwards.
    """
    store = PlatformStore(tmp_path / "platform" / "platform.db")
    await store.open()
    try:
        yield _Env(tmp_path, store, _Clock(DEC_04))
    finally:
        await store.close()


async def _members(store: PlatformStore, *names: str) -> List[int]:
    """Create members and return their ids."""
    service = await MemberService.create(store)
    ids = []
    for name in names:
        member = await service.create_member(
            name, allowance_credits=None, concurrency=3, actor="admin"
        )
        ids.append(member.id)
    return ids


class TestAccountNameAndDirectory:
    """#89: the public account-name check and the one place the accounts directory comes from."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, None), ("  Team A  ", "Team A"), ("n" * 64, "n" * 64), ("\u56e2\u961f", "\u56e2\u961f")],
        ids=["none", "stripped", "longest", "unicode"],
    )
    def test_validate_account_name_accepts(self, value, expected) -> None:
        """What it does: None and 1..64 characters after stripping are accepted, stripped."""
        from kiro.platform.accounts import validate_account_name

        assert validate_account_name(value) == expected

    @pytest.mark.parametrize(
        ("value", "message"),
        [("", "1 to 64"), ("   ", "1 to 64"), ("n" * 65, "1 to 64"), (5, "text"), (True, "text")],
        ids=["empty", "blank", "too-long", "number", "bool"],
    )
    def test_validate_account_name_rejects(self, value, message) -> None:
        """What it does: empty, blank, too long and non-text names raise PlatformInputError."""
        from kiro.platform.accounts import validate_account_name

        with pytest.raises(PlatformInputError, match=message):
            validate_account_name(value)

    @pytest.mark.asyncio
    async def test_accounts_dir_is_next_to_the_platform_database(self, env) -> None:
        """
        What it does: Reads AccountRegistry.accounts_dir.
        Purpose: It is <data_dir>/accounts/, next to platform.db, and in_accounts_dir
        checks against it.
        """
        registry = await env.registry(await env.manager())

        assert registry.accounts_dir == env.store.db_path.parent / "accounts"
        assert registry.in_accounts_dir(registry.accounts_dir / "x" / "data.sqlite3")
        assert not registry.in_accounts_dir(registry.accounts_dir)


class TestRegistrationExpiry:
    """read_registration_expiry() parses client_secret_expires_at read-only."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2027-03-01T00:00:00Z", EXPIRY),
            ("2027-03-01T00:00:00.123456Z", EXPIRY + 0.123456),
            ("2027-03-01T00:00:00.5Z", EXPIRY + 0.5),
            ("2027-03-01T00:00:00+00:00", None),
            ("2027-03-01 00:00:00", None),
            ("not a date", None),
            ("2027-13-01T00:00:00Z", None),
            (1798848000, None),
        ],
        ids=["z", "fraction", "short-fraction", "offset", "no-z", "text", "bad-month", "number"],
    )
    def test_formats(self, tmp_path, value, expected) -> None:
        """What it does: accepts ...Z with or without fractional seconds, nothing else."""
        db = _kiro_db(tmp_path / "data.sqlite3", "rt-a", expires_at=value)

        result = read_registration_expiry(db)

        if expected is None:
            assert result is None
        else:
            assert result == pytest.approx(expected)

    def test_falls_back_to_legacy_registration_key(self, tmp_path) -> None:
        """What it does: reads codewhisperer:odic:device-registration when kirocli's is absent."""
        db = _kiro_db(
            tmp_path / "data.sqlite3", "rt-a",
            registration_key="codewhisperer:odic:device-registration",
        )

        assert read_registration_expiry(db) == EXPIRY

    def test_problems_give_none(self, tmp_path) -> None:
        """What it does: a missing file, a text file, no table, no row and bad JSON give None."""
        text = tmp_path / "notes.txt"
        text.write_text("not a database")
        no_row = _kiro_db(tmp_path / "no-row.sqlite3", "rt-a", expires_at=None)
        no_table = _kiro_db(tmp_path / "no-table.sqlite3", None, auth_kv=False)
        bad_json = _kiro_db(tmp_path / "bad.sqlite3", "rt-a", expires_at=None)
        conn = sqlite3.connect(str(bad_json))
        conn.execute("INSERT INTO auth_kv VALUES ('kirocli:odic:device-registration', '{oops')")
        conn.commit()
        conn.close()

        for path in (tmp_path / "missing.sqlite3", text, no_row, no_table, bad_json):
            assert read_registration_expiry(path) is None
        assert not (tmp_path / "missing.sqlite3").exists()


class TestSync:
    """First import from credentials.json, then the registry as the source of truth."""

    @pytest.mark.asyncio
    async def test_first_sync_imports_every_account_as_admin_path(self, env) -> None:
        """
        What it does: Imports a file entry, a folder of two DBs and a refresh_token entry.
        Purpose: Every loaded account becomes one admin_path row; folders become one
        row per file; the refresh_token row has no db_path and no stored token.
        """
        single = _kiro_db(env.tmp_path / "single.sqlite3", "rt-single")
        folder = env.tmp_path / "folder"
        in_folder = [_kiro_db(folder / f"{n}.sqlite3", f"rt-{n}", expires_at=None) for n in ("b", "c")]
        env.write_credentials([
            {"type": "sqlite", "path": str(single), "region": "us-east-1", "enabled": True},
            {"type": "sqlite", "path": str(folder)},
            {"type": "refresh_token", "refresh_token": "rt-secret-EXAMPLE"},
        ])
        manager = await env.manager()

        registry = await env.registry(manager)

        records = registry.list_records()
        assert [r.pool_id for r in records] == manager.account_ids()
        assert len(records) == 4
        for record in records:
            assert record.source == "admin_path"
            assert record.gateway_owned is False
            assert record.overage_allowed is True
            assert record.paused is False and record.reauth_needed is False
            assert record.owner_member_id is None and record.removed_at is None
            assert record.created_at == DEC_04
        by_pool = {r.pool_id: r for r in records}
        single_record = by_pool[str(single.resolve())]
        assert single_record.db_path == str(single.resolve())
        assert single_record.reauth_due_at == EXPIRY
        assert by_pool[str(in_folder[0].resolve())].reauth_due_at is None
        token_record = next(r for r in records if r.pool_id.startswith("refresh_token_"))
        assert token_record.db_path is None
        entries = dict(env.rows("SELECT pool_id, entry_json FROM accounts"))
        assert json.loads(entries[str(single.resolve())]) == {
            "type": "sqlite", "path": str(single.resolve()), "region": "us-east-1"
        }
        assert json.loads(entries[str(in_folder[1].resolve())]) == {
            "type": "sqlite", "path": str(in_folder[1].resolve())
        }
        assert json.loads(entries[token_record.pool_id]) == {"type": "refresh_token"}
        assert "rt-secret-EXAMPLE" not in json.dumps(env.rows("SELECT * FROM accounts"))
        assert env.rows("SELECT value FROM settings WHERE key = 'accounts_imported'") == [("1",)]

    @pytest.mark.asyncio
    async def test_first_sync_with_empty_pool_marks_import_done(self, env) -> None:
        """What it does: no credentials.json at the first start; a later entry is still ignored."""
        registry = await env.registry(await env.manager())
        assert registry.list_records() == []
        assert env.rows("SELECT value FROM settings WHERE key = 'accounts_imported'") == [("1",)]

        env.write_credentials([{"type": "sqlite", "path": str(_kiro_db(env.tmp_path / "a.sqlite3", "rt-a"))}])
        manager = await env.manager()
        await env.registry(manager)

        assert manager.account_ids() == []

    @pytest.mark.asyncio
    async def test_later_sync_ignores_new_credentials_entries(self, env) -> None:
        """
        What it does: An entry is added to credentials.json after the import.
        Purpose: It is dropped from the manager with one INFO line; no row is written.
        """
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        b = _kiro_db(env.tmp_path / "b.sqlite3", "rt-b")
        env.write_credentials([{"type": "sqlite", "path": str(a)}])
        await env.registry(await env.manager())
        env.write_credentials([{"type": "sqlite", "path": str(a)}, {"type": "sqlite", "path": str(b)}])
        manager = await env.manager()

        with _capture_logs() as logs:
            registry = await env.registry(manager)

        assert manager.account_ids() == [str(a.resolve())]
        assert [r.pool_id for r in registry.list_records()] == [str(a.resolve())]
        ignored = [m for level, m in logs if level == "INFO" and "credentials.json entry" in m]
        assert len(ignored) == 1
        assert str(b.resolve()) in ignored[0] and "Ignoring" in ignored[0]

    @pytest.mark.asyncio
    async def test_later_sync_restores_ui_added_accounts(self, env) -> None:
        """
        What it does: An account added on the Accounts page, then a restart.
        Purpose: credentials.json does not list it, so sync re-adds it to the manager.
        """
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        added = _kiro_db(env.tmp_path / "added.sqlite3", "rt-added")
        env.write_credentials([{"type": "sqlite", "path": str(a)}])
        manager = await env.manager()
        registry = await env.registry(manager)
        with _stub_network(manager):
            await registry.add_admin_path(str(added), name="Added", actor="admin")
        creds_before = env.creds_file.read_bytes()

        restarted = await env.manager(initialize=False)
        registry = await env.registry(restarted)

        assert restarted.account_ids() == [str(a.resolve()), str(added.resolve())]
        assert restarted.get_credentials_entry(str(added.resolve())) == {
            "type": "sqlite", "path": str(added.resolve())
        }
        assert env.creds_file.read_bytes() == creds_before
        assert registry.by_pool_id(str(added.resolve())).name == "Added"

    @pytest.mark.asyncio
    async def test_later_sync_keeps_unrestorable_rows_uninitialized(self, env) -> None:
        """
        What it does: Ruling R4: a refresh_token row whose entry is gone and a
        sqlite row whose file is gone, at the next start.
        Purpose: Both stay in the registry as uninitialized with a WARNING; sync never raises.
        """
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        env.write_credentials([
            {"type": "sqlite", "path": str(a)},
            {"type": "refresh_token", "refresh_token": "rt-token-EXAMPLE"},
        ])
        await env.registry(await env.manager())
        env.write_credentials([])
        a.unlink()
        manager = await env.manager()

        with _capture_logs() as logs:
            registry = await env.registry(manager)

        assert manager.account_ids() == []
        records = registry.list_records()
        assert len(records) == 2
        for record in records:
            assert account_status(record, manager.get_account(record.pool_id), DEC_04) == STATUS_UNINITIALIZED
        warnings = [m for level, m in logs if level == "WARNING"]
        assert len(warnings) == 2
        assert all("uninitialized" in m for m in warnings)
        assert "rt-token-EXAMPLE" not in "\n".join(m for _, m in logs)

    @pytest.mark.asyncio
    async def test_removed_account_stays_removed_after_restart(self, env) -> None:
        """What it does: an admin removes an account that credentials.json still lists."""
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        b = _kiro_db(env.tmp_path / "b.sqlite3", "rt-b")
        env.write_credentials([{"type": "sqlite", "path": str(a)}, {"type": "sqlite", "path": str(b)}])
        manager = await env.manager()
        registry = await env.registry(manager)
        await registry.remove(registry.by_pool_id(str(b.resolve())).id, actor="admin")

        restarted = await env.manager()
        registry = await env.registry(restarted)

        assert restarted.account_ids() == [str(a.resolve())]
        assert registry.by_pool_id(str(b.resolve())) is None
        assert b.exists()

    @pytest.mark.asyncio
    async def test_removed_account_can_be_added_again(self, env) -> None:
        """
        What it does: remove a paused, named admin-path account, then add the same path again.
        Purpose: pool_id is unique, so the removed row is reused with fresh settings.
        """
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        manager = await env.manager()
        registry = await env.registry(manager)
        with _stub_network(manager):
            first = await registry.add_admin_path(str(a), name="Old", actor="admin")
            await registry.set_paused(first.id, True, actor="admin")
            await registry.set_share_cap(first.id, 3.0, actor="admin")
            await registry.remove(first.id, actor="admin")
            env.clock.now = DEC_04 + DAY
            second = await registry.add_admin_path(str(a), name=None, actor="admin")

        assert second.id == first.id
        assert second.pool_id == str(a.resolve())
        assert (second.name, second.paused, second.share_cap_credits, second.removed_at) == (
            None, False, None, None
        )
        assert second.created_at == DEC_04 + DAY
        assert registry.list_records() == [second]
        assert manager.account_ids() == [str(a.resolve())]

    @pytest.mark.asyncio
    async def test_registry_flags_survive_restart(self, env) -> None:
        """
        What it does: Review Focus 4: set every flag, reopen the store, load again.
        Purpose: name, paused, share cap, overage flag and reauth flag read back the same.
        """
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        env.write_credentials([{"type": "sqlite", "path": str(a)}])
        manager = await env.manager()
        registry = await env.registry(manager)
        record_id = registry.list_records()[0].id
        with _stub_network(manager):
            await registry.rename(record_id, "Team A", actor="admin")
            await registry.set_paused(record_id, True, actor="admin")
            await registry.set_share_cap(record_id, 12.5, actor="admin")
            await registry.set_overage_allowed(record_id, False, actor="admin")
        await registry.mark_reauth_needed(str(a.resolve()))
        before = registry.get(record_id)

        await env.store.close()
        await env.store.open()
        reloaded = await env.registry(await env.manager())

        after = reloaded.get(record_id)
        assert after == before
        assert (after.name, after.paused, after.share_cap_credits, after.overage_allowed,
                after.reauth_needed) == ("Team A", True, 12.5, False, True)


async def _one_account(
    env: _Env, refresh_token: str = "rt-a"
) -> Tuple[AccountManager, AccountRegistry, AccountRecord]:
    """
    Build a pool with one imported, initialized admin-path account.

    Args:
        env: The test environment.
        refresh_token: Fictional refresh token of the account database.

    Returns:
        The manager, the registry and the account's record.
    """
    db = _kiro_db(env.tmp_path / f"{refresh_token}.sqlite3", refresh_token)
    env.write_credentials([{"type": "sqlite", "path": str(db)}])
    manager = await env.manager()
    registry = await env.registry(manager)
    return manager, registry, registry.list_records()[0]


class TestPolicy:
    """is_eligible(): the selection policy."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case", "eligible"),
        [
            ("default", True),
            ("paused", False),
            ("reauth_needed", False),
            ("removed", False),
            ("unknown_id", False),
            ("overage_allowed_kiro_overage_on", True),
            ("overage_disallowed_no_snapshot", False),
            ("overage_disallowed_kiro_overage_on", False),
            ("overage_disallowed_kiro_overage_off", True),
        ],
    )
    async def test_eligibility_table(self, env, case: str, eligible: bool) -> None:
        """What it does: one row per rule; also checked through get_next_account()."""
        manager, registry, record = await _one_account(env)
        account = manager.get_account(record.pool_id)
        with _stub_network(manager) as network:
            if case == "paused":
                await registry.set_paused(record.id, True, actor="admin")
            elif case == "reauth_needed":
                await registry.mark_reauth_needed(record.pool_id)
            elif case == "removed":
                await registry.remove(record.id, actor="admin")
            elif case == "unknown_id":
                account = Account(id="not-in-registry", auth_manager=MagicMock())
            elif case == "overage_allowed_kiro_overage_on":
                account.usage_snapshot = _snapshot(overage_enabled=True)
            elif case.startswith("overage_disallowed"):
                if case.endswith("on"):
                    network.snapshot = _snapshot(overage_enabled=True)
                elif case.endswith("off"):
                    network.snapshot = _snapshot(overage_enabled=False)
                await registry.set_overage_allowed(record.id, False, actor="admin")

        with _capture_logs() as logs:
            assert registry.is_eligible(account) is eligible
        if case in ("removed", "unknown_id"):
            assert any(level == "WARNING" and "no registry record" in m for level, m in logs)
        if case not in ("removed", "unknown_id"):
            manager.set_selection_policy(registry.is_eligible)
            picked = await manager.get_next_account("m")
            assert (picked is not None) is eligible

    @pytest.mark.asyncio
    async def test_share_cap_boundaries(self, env) -> None:
        """
        What it does: cap 10 with 9.9, then 10, non-owner credits this period.
        Purpose: the cap is reached at >= cap; the owner is exempt; a new period resets it.
        """
        owner, other = await _members(env.store, "Owner", "Other")
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        with _stub_network(manager):
            record = await registry.add_gateway_account(
                db, source="owner_login", owner_member_id=owner, name=None,
                reauth_due_at=None, actor=f"member:{owner}",
            )
        await registry.set_share_cap(record.id, 10.0, actor="admin")
        account = manager.get_account(record.pool_id)

        registry.apply_usage(record.pool_id, "2026-12", other, 9.9)
        registry.apply_usage(record.pool_id, "2026-12", owner, 50.0)  # owner usage never counts
        with _as_member(other):
            assert registry.is_eligible(account) is True
        registry.apply_usage(record.pool_id, "2026-12", other, 0.1)
        with _as_member(other):
            assert registry.is_eligible(account) is False
        with _as_member(None):
            assert registry.is_eligible(account) is False
        assert registry.is_eligible(account) is False  # no ticket holder: not the owner
        with _as_member(owner):
            assert registry.is_eligible(account) is True
        env.clock.now = JAN_02
        with _as_member(other, period="2027-01"):
            assert registry.is_eligible(account) is True

    @pytest.mark.asyncio
    async def test_share_cap_credits_load_from_store(self, env) -> None:
        """What it does: non-owner credits in account_usage count after a restart."""
        first, second = await _members(env.store, "First", "Second")
        manager, registry, record = await _one_account(env)
        await registry.set_share_cap(record.id, 5.0, actor="admin")
        conn = sqlite3.connect(str(env.store.db_path))
        conn.executemany(
            "INSERT INTO account_usage (account_id, period, member_id, credits) VALUES (?, ?, ?, ?)",
            [(record.id, "2026-12", first, 3.0), (record.id, "2026-12", second, 2.5),
             (record.id, "2026-11", first, 9.0)],
        )
        conn.commit()
        conn.close()

        reloaded = await env.registry(manager)

        assert reloaded.shared_credits(record.pool_id, "2026-12") == 5.5
        assert reloaded.shared_credits(record.pool_id, "2026-11") == 9.0
        with _as_member(first):
            assert reloaded.is_eligible(manager.get_account(record.pool_id)) is False

    @pytest.mark.asyncio
    async def test_apply_usage_ignores_bad_values_and_unknown_accounts(self, env) -> None:
        """What it does: non-positive, non-finite and unknown pool ids change nothing."""
        manager, registry, record = await _one_account(env)
        await registry.set_share_cap(record.id, 1.0, actor="admin")
        for value in (0.0, -1.0, float("nan"), float("inf")):
            registry.apply_usage(record.pool_id, "2026-12", 7, value)
        registry.apply_usage("unknown-pool-id", "2026-12", 7, 5.0)

        with _as_member(7):
            assert registry.is_eligible(manager.get_account(record.pool_id)) is True


class TestAdminActions:
    """Admin changes to the registry."""

    @pytest.mark.asyncio
    async def test_add_admin_path_initializes_and_fetches_usage(self, env) -> None:
        """
        What it does: Adds a kiro-cli DB path from the Accounts page.
        Purpose: The row is written, the account initialized once and its usage fetched once.
        """
        db = _kiro_db(env.tmp_path / "add.sqlite3", "rt-add")
        manager = await env.manager()
        registry = await env.registry(manager)

        with _stub_network(manager) as network:
            network.snapshot = _snapshot(overage_enabled=False)
            record = await registry.add_admin_path(f"  {db}  ".strip(), name=" Team B ", actor="admin")

        assert (record.source, record.name, record.db_path, record.gateway_owned) == (
            "admin_path", "Team B", str(db.resolve()), False
        )
        assert record.reauth_due_at == EXPIRY and record.overage_allowed is True
        assert network.inits == [str(db.resolve())] and network.fetches == 1
        account = manager.get_account(record.pool_id)
        assert account.usage_snapshot is network.snapshot
        assert account_status(record, account, DEC_04) == STATUS_HEALTHY
        assert registry.by_pool_id(record.pool_id) == record == registry.get(record.id)

    @pytest.mark.asyncio
    async def test_add_admin_path_init_failure_leaves_uninitialized(self, env) -> None:
        """What it does: initialization fails; the row stays, uninitialized, with a WARNING."""
        db = _kiro_db(env.tmp_path / "add.sqlite3", "rt-add")
        manager = await env.manager()
        registry = await env.registry(manager)

        with _stub_network(manager) as network, _capture_logs() as logs:
            network.init_ok = False
            record = await registry.add_admin_path(str(db), name=None, actor="admin")

        assert account_status(record, manager.get_account(record.pool_id), DEC_04) == STATUS_UNINITIALIZED
        assert network.fetches == 0
        assert any(level == "WARNING" and "could not be initialized" in m for level, m in logs)

    @pytest.mark.asyncio
    async def test_add_admin_path_validation(self, env) -> None:
        """
        What it does: Every invalid path, checked in the documented order.
        Purpose: Each raises PlatformInputError and writes no row and no audit event.
        """
        existing = _kiro_db(env.tmp_path / "existing.sqlite3", "rt-existing")
        env.write_credentials([{"type": "sqlite", "path": str(existing)}])
        manager = await env.manager()
        registry = await env.registry(manager)
        text = env.tmp_path / "notes.txt"
        text.write_text("not a database")
        no_table = _kiro_db(env.tmp_path / "no-table.sqlite3", None, auth_kv=False)
        no_token = _kiro_db(env.tmp_path / "no-token.sqlite3", None)
        inside = env.gateway_db("inside", "rt-inside")
        copy = _kiro_db(env.tmp_path / "copy.sqlite3", "rt-existing")
        (env.tmp_path / "sub").mkdir()
        cases = [
            (str(env.tmp_path / "missing.sqlite3"), "not found"),
            (str(env.tmp_path), "not found"),
            ("", "path"),
            ("x" * 4097, "path"),
            (str(text), "not a kiro-cli database"),
            (str(no_table), "not a kiro-cli database"),
            (str(no_token), "no login"),
            (str(inside), "gateway"),
            (str(env.tmp_path / "sub" / ".." / "existing.sqlite3"), "already in the pool"),
            (str(copy), "already in the pool"),
        ]
        rows_before = env.rows("SELECT * FROM accounts")
        audit_before = env.rows("SELECT * FROM audit")

        with _stub_network(manager) as network:
            for path, message in cases:
                with pytest.raises(PlatformInputError, match=f"(?i){message}"):
                    await registry.add_admin_path(path, name=None, actor="admin")
            with pytest.raises(PlatformInputError):
                await registry.add_admin_path(5, name=None, actor="admin")  # type: ignore[arg-type]
            with pytest.raises(PlatformInputError, match="Name"):
                await registry.add_admin_path(
                    str(_kiro_db(env.tmp_path / "ok.sqlite3", "rt-ok")), name="n" * 65, actor="admin"
                )

        assert env.rows("SELECT * FROM accounts") == rows_before
        assert env.rows("SELECT * FROM audit") == audit_before
        assert manager.account_ids() == [str(existing.resolve())]
        assert network.inits == [] and network.fetches == 0

    @pytest.mark.asyncio
    async def test_rename_and_share_cap_validation(self, env) -> None:
        """What it does: names and share caps are checked; unknown ids raise."""
        _, registry, record = await _one_account(env)

        assert (await registry.rename(record.id, "  A  ", actor="admin")).name == "A"
        assert (await registry.rename(record.id, None, actor="admin")).name is None
        assert (await registry.set_share_cap(record.id, 0, actor="admin")).share_cap_credits == 0.0
        assert (await registry.set_share_cap(record.id, None, actor="admin")).share_cap_credits is None
        for bad in (-1, float("nan"), float("inf"), True, "5"):
            with pytest.raises(PlatformInputError):
                await registry.set_share_cap(record.id, bad, actor="admin")  # type: ignore[arg-type]
        for bad_name in ("", "   ", "n" * 65, 7):
            with pytest.raises(PlatformInputError):
                await registry.rename(record.id, bad_name, actor="admin")  # type: ignore[arg-type]
        for call in (
            registry.rename(999, "x", actor="admin"),
            registry.set_paused(999, True, actor="admin"),
            registry.set_share_cap(999, 1.0, actor="admin"),
            registry.set_overage_allowed(999, False, actor="admin"),
            registry.remove(999, actor="admin"),
            registry.recheck(999, actor="admin"),
        ):
            with pytest.raises(PlatformInputError, match="not found"):
                await call

    @pytest.mark.asyncio
    async def test_disallowing_overage_fetches_usage_once(self, env) -> None:
        """
        What it does: Disallows overage, re-allows it, disallows it again.
        Purpose: Each disallow fetches usage exactly once after the commit; allowing never does.
        """
        manager, registry, record = await _one_account(env)
        account = manager.get_account(record.pool_id)

        with _stub_network(manager) as network:
            network.snapshot = _snapshot(overage_enabled=True)
            disallowed = await registry.set_overage_allowed(record.id, False, actor="admin")
            assert network.fetches == 1
            assert account_status(disallowed, account, DEC_04) == STATUS_OVERAGE_BLOCKED
            allowed = await registry.set_overage_allowed(record.id, True, actor="admin")
            assert network.fetches == 1
            assert account_status(allowed, account, DEC_04) == STATUS_HEALTHY
            network.snapshot = _snapshot(overage_enabled=False)
            await registry.set_overage_allowed(record.id, False, actor="admin")
            assert network.fetches == 2

        assert registry.is_eligible(account) is True

    @pytest.mark.asyncio
    async def test_remove_admin_path_keeps_file(self, env) -> None:
        """What it does: removing an admin-path account never deletes its file."""
        manager, registry, record = await _one_account(env)
        db = Path(record.db_path)
        for suffix in ("-wal", "-shm"):
            Path(f"{db}{suffix}").write_bytes(b"")

        await registry.remove(record.id, actor="admin")

        assert db.exists() and Path(f"{db}-wal").exists() and Path(f"{db}-shm").exists()
        assert manager.account_ids() == [] and registry.list_records() == []
        assert env.rows("SELECT removed_at FROM accounts WHERE id = ?", (record.id,)) == [(DEC_04,)]
        with pytest.raises(PlatformInputError, match="not found"):
            await registry.remove(record.id, actor="admin")

    @pytest.mark.asyncio
    async def test_remove_gateway_owned_deletes_its_files(self, env) -> None:
        """
        What it does: Removes a gateway-owned account with -wal and -shm files.
        Purpose: Its files and empty directory are deleted; a sibling directory is untouched.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        sibling = env.gateway_db("acct2", "rt-sibling")
        for suffix in ("-wal", "-shm"):
            Path(f"{db}{suffix}").write_bytes(b"")
        with _stub_network(manager):
            record = await registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=EXPIRY, actor="admin",
            )

        await registry.remove(record.id, actor="admin")

        assert not db.exists() and not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()
        assert not db.parent.exists()
        assert sibling.exists() and env.accounts_dir.is_dir()
        assert manager.account_ids() == []

    @pytest.mark.asyncio
    async def test_remove_never_deletes_outside_accounts_dir(self, env) -> None:
        """
        What it does: A gateway-owned row whose file is a symlink to a file outside
        <data_dir>/accounts/, and a directory that still holds another file.
        Purpose: Resolved paths are compared, so the link target is never deleted,
        and a non-empty directory is kept.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        outside = _kiro_db(env.tmp_path / "outside" / "data.sqlite3", "rt-outside")
        link_dir = env.accounts_dir / "linked"
        link_dir.mkdir(parents=True)
        link = link_dir / "data.sqlite3"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available")
        kept = env.gateway_db("kept", "rt-kept")
        (kept.parent / "notes.txt").write_text("keep me")
        with _stub_network(manager):
            # The link resolves outside <data_dir>/accounts/, so it is refused...
            with pytest.raises(PlatformInputError):
                await registry.add_gateway_account(
                    link, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )
            kept_record = await registry.add_gateway_account(
                kept, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
        # ...and a row pointing at it can only come from a tampered database.
        conn = sqlite3.connect(str(env.store.db_path))
        conn.execute(
            "INSERT INTO accounts (pool_id, source, entry_json, db_path, gateway_owned, created_at) "
            "VALUES (?, 'admin_login', ?, ?, 1, ?)",
            (str(link), json.dumps({"type": "sqlite", "path": str(link)}), str(link), DEC_04),
        )
        conn.commit()
        conn.close()
        registry = await env.registry(manager)
        tampered = registry.by_pool_id(str(link))

        await registry.remove(tampered.id, actor="admin")
        await registry.remove(kept_record.id, actor="admin")

        assert outside.exists()
        assert not kept.exists() and (kept.parent / "notes.txt").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["unlink", "exists", "rmdir"])
    async def test_remove_survives_file_errors(self, env, failing) -> None:
        """
        What it does: #75: deleting the token files raises PermissionError (from
        unlink, from the existence check, or from removing the directory).
        Purpose: remove() still succeeds: the row is removed and audited, the other
        files are still deleted, and one WARNING names the account id only (no file
        name, path or error text); the leftovers stay for the startup sweep.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        Path(f"{db}-wal").write_bytes(b"")
        with _stub_network(manager):
            record = await registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
        denied = PermissionError(13, "Permission denied", str(db))
        real_unlink, real_exists, real_rmdir = Path.unlink, Path.exists, Path.rmdir

        def unlink(path: Path, **kwargs: Any) -> None:
            if failing == "unlink" and path.name == "data.sqlite3":
                raise denied
            real_unlink(path, **kwargs)

        def exists(path: Path, **kwargs: Any) -> bool:
            if failing == "exists" and path.name == "data.sqlite3":
                raise denied
            return real_exists(path, **kwargs)

        def rmdir(path: Path) -> None:
            if failing == "rmdir":
                raise denied
            real_rmdir(path)

        with patch.object(Path, "unlink", unlink), patch.object(Path, "exists", exists), \
                patch.object(Path, "rmdir", rmdir), _capture_logs() as logs:
            await registry.remove(record.id, actor="admin")

        assert registry.get(record.id) is None and manager.account_ids() == []
        assert env.rows(
            "SELECT removed_at IS NOT NULL FROM accounts WHERE id = ?", (record.id,)
        ) == [(1,)]
        assert env.rows("SELECT action FROM audit WHERE action = 'account.remove'") == [
            ("account.remove",)
        ]
        assert not Path(f"{db}-wal").exists()
        assert db.exists() is (failing != "rmdir")
        warnings = [m for level, m in logs if level == "WARNING"]
        assert len(warnings) == 1
        assert f"account {record.id}" in warnings[0] and "startup" in warnings[0]
        for leak in ("data.sqlite3", "acct1", str(env.tmp_path), "Permission denied"):
            assert leak not in warnings[0], warnings[0]

    @pytest.mark.asyncio
    async def test_delete_gateway_files_survives_an_unresolvable_path(self, env) -> None:
        """
        What it does: #75: resolving the token file raises RuntimeError, as Path.resolve()
        does for a symlink loop before Python 3.13 (simulated, so every version runs it).
        Purpose: delete_gateway_files never raises: the file it could not check is kept
        and one WARNING names the account id only.
        """
        db = env.gateway_db(_hex_name("a"), "rt-loop")
        registry = await env.registry(await env.manager())
        real_resolve = Path.resolve

        def resolve(path: Path, *args: Any, **kwargs: Any) -> Path:
            if path.name == "data.sqlite3":
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve), _capture_logs() as logs:
            assert registry.delete_gateway_files(db, account_id=7) is None

        assert db.exists()
        warnings = [m for level, m in logs if level == "WARNING"]
        assert len(warnings) == 1 and "account 7" in warnings[0]
        assert str(env.tmp_path) not in warnings[0] and "Symlink loop" not in warnings[0]

    @pytest.mark.asyncio
    async def test_add_gateway_account_validation(self, env) -> None:
        """What it does: gateway accounts must live under <data_dir>/accounts/ and be unique."""
        owner, = await _members(env.store, "Owner")
        manager = await env.manager()
        registry = await env.registry(manager)
        outside = _kiro_db(env.tmp_path / "outside.sqlite3", "rt-out")
        db = env.gateway_db("acct1", "rt-owned")
        copy = env.gateway_db("acct2", "rt-owned")

        with _stub_network(manager):
            with pytest.raises(PlatformInputError) as outside_error:
                await registry.add_gateway_account(
                    outside, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )
            with pytest.raises(PlatformInputError) as source_error:
                await registry.add_gateway_account(
                    db, source="admin_path", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )
            with pytest.raises(OwnerMissingError):
                await registry.add_gateway_account(
                    db, source="owner_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )
            with pytest.raises(OwnerMissingError, match="Member not found"):
                await registry.add_gateway_account(
                    db, source="owner_login", owner_member_id=999, name=None,
                    reauth_due_at=None, actor="member:999",
                )
            record = await registry.add_gateway_account(
                db, source="owner_login", owner_member_id=owner, name=None,
                reauth_due_at=EXPIRY, actor=f"member:{owner}",
            )
            with pytest.raises(AccountAlreadyInPoolError, match="already in the pool"):
                await registry.add_gateway_account(
                    copy, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )

        # Only the duplicate and the missing owner have their own types
        for caught in (outside_error, source_error):
            assert not isinstance(caught.value, (AccountAlreadyInPoolError, OwnerMissingError))

        assert (record.source, record.owner_member_id, record.gateway_owned) == ("owner_login", owner, True)
        assert manager.account_ids() == [record.pool_id]
        assert len(env.rows("SELECT id FROM accounts")) == 1

    @pytest.mark.asyncio
    async def test_add_gateway_account_claim_commits_only_with_the_row(self, env) -> None:
        """
        What it does: adds a gateway account with a claim that writes a row and refuses,
        then with one that writes and accepts.
        Purpose: a refusing claim raises InviteUsedError, and its write, the account row and
        the manager entry are all rolled back; an accepting claim commits with the row. The
        claim gets the registry's current time.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        times: List[float] = []

        def claim(accept: bool) -> Callable[[sqlite3.Connection, float], bool]:
            def run(conn: sqlite3.Connection, now: float) -> bool:
                times.append(now)
                record_audit(conn, now, "test", "test.claim")
                return accept
            return run

        with _stub_network(manager):
            with pytest.raises(InviteUsedError):
                await registry.add_gateway_account(
                    db, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin", claim=claim(False),
                )
            refused = (env.rows("SELECT id FROM accounts"), manager.account_ids(),
                       env.rows("SELECT id FROM audit WHERE action = 'test.claim'"))
            record = await registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin", claim=claim(True),
            )

        assert refused == ([], [], [])
        assert isinstance(InviteUsedError("x"), PlatformInputError)
        assert manager.account_ids() == [record.pool_id]
        assert len(env.rows("SELECT id FROM audit WHERE action = 'test.claim'")) == 1
        assert times == [env.clock(), env.clock()]

    @pytest.mark.parametrize("accept", [True, False])
    @pytest.mark.asyncio
    async def test_add_cancelled_during_its_row_write_settles_first(self, env, accept) -> None:
        """
        What it does: cancels add_gateway_account while its row's transaction is blocked in
        the worker thread, then lets the transaction commit (claim accepts) or roll back
        (claim refuses).
        Purpose: the cancellation is raised only after the transaction ended. A committed
        row stays remembered and in the manager (uninitialized); a rolled-back one leaves
        the manager. Memory, manager and database never disagree.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        started, release = threading.Event(), threading.Event()

        def claim(conn: sqlite3.Connection, now: float) -> bool:
            started.set()
            release.wait(5)
            return accept

        with _stub_network(manager) as network:
            task = asyncio.ensure_future(registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin", claim=claim,
            ))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5.0)

        rows = env.rows("SELECT id, pool_id FROM accounts WHERE removed_at IS NULL")
        assert ended_early is False
        if accept:
            ((row_id, pool_id),) = rows
            assert registry.get(row_id).pool_id == pool_id
            assert manager.account_ids() == [pool_id]
            assert (network.inits, network.fetches) == ([], 0)
        else:
            assert rows == [] and registry.list_records() == [] and manager.account_ids() == []

    @pytest.mark.asyncio
    async def test_second_cancel_during_the_refused_entry_removal_still_removes_it(self, env) -> None:
        """
        What it does: cancels add_gateway_account while its refusing claim runs in the worker
        thread, then cancels it again while it waits for the manager lock to take the
        refused entry out of the pool.
        Purpose: the second cancellation cannot skip that removal; once the lock is free the
        entry leaves the manager, so a retry of the same login is not refused as a duplicate.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        started, release = threading.Event(), threading.Event()
        removing = asyncio.Event()
        real_remove = manager.remove_account

        def claim(conn: sqlite3.Connection, now: float) -> bool:
            started.set()
            release.wait(5)
            return False

        async def remove(pool_id: str) -> bool:
            removing.set()
            return await real_remove(pool_id)

        with _stub_network(manager), patch.object(manager, "remove_account", new=remove):
            task = asyncio.ensure_future(registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin", claim=claim,
            ))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await manager._lock.acquire()
            try:
                release.set()
                await asyncio.wait_for(removing.wait(), 5.0)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            finally:
                manager._lock.release()
            for _ in range(5):
                await asyncio.sleep(0)

        assert task.cancelled()
        assert manager.account_ids() == [] and registry.list_records() == []
        assert env.rows("SELECT id FROM accounts") == []

    @pytest.mark.asyncio
    async def test_duplicate_joining_meanwhile_is_already_in_pool(self, env) -> None:
        """
        What it does: the same login joins the manager between the in-memory pool check
        and the add (the manager raises DuplicateAccountError).
        Purpose: that race is reported as AccountAlreadyInPoolError, like the checked duplicate.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        copy = env.gateway_db("acct2", "rt-owned")

        with _stub_network(manager):
            await registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
            with patch.object(registry, "_check_in_pool"), \
                    pytest.raises(AccountAlreadyInPoolError, match="already in the pool"):
                await registry.add_gateway_account(
                    copy, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )

        assert len(env.rows("SELECT id FROM accounts")) == 1

    @pytest.mark.asyncio
    async def test_actions_write_audit_rows(self, env) -> None:
        """What it does: every registry change writes one audit row with its actor and target."""
        owner, = await _members(env.store, "Owner")
        manager = await env.manager()
        registry = await env.registry(manager)
        path_db = _kiro_db(env.tmp_path / "path.sqlite3", "rt-path")
        owned_db = env.gateway_db("acct1", "rt-owned")
        login_db = env.gateway_db("acct2", "rt-login")
        with _stub_network(manager):
            path = await registry.add_admin_path(str(path_db), name=None, actor="admin")
            owned = await registry.add_gateway_account(
                owned_db, source="owner_login", owner_member_id=owner, name=None,
                reauth_due_at=None, actor=f"member:{owner}",
            )
            login = await registry.add_gateway_account(
                login_db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
            await registry.rename(path.id, "P", actor="admin")
            await registry.set_paused(path.id, True, actor="admin")
            await registry.set_paused(path.id, False, actor="admin")
            await registry.set_share_cap(path.id, 4.0, actor="admin")
            await registry.set_overage_allowed(path.id, False, actor="admin")
            await registry.mark_reauth_needed(login.pool_id)
            await registry.replace_gateway_tokens(login.id, reauth_due_at=EXPIRY, actor="admin")
            await registry.recheck(path.id, actor="admin")
            await registry.remove(owned.id, actor=f"member:{owner}", owner_member_id=owner)
            await registry.remove(path.id, actor="admin")

        events = [
            (e.actor, e.action, e.target, e.detail)
            for e in reversed(await list_audit(env.store)) if e.action.startswith("account.")
        ]
        assert events == [
            ("system", "account.import", None, {"count": 0}),
            ("admin", "account.add", f"account:{path.id}", {"source": "admin_path"}),
            (f"member:{owner}", "account.join", f"account:{owned.id}", {"source": "owner_login"}),
            ("admin", "account.add", f"account:{login.id}", {"source": "admin_login"}),
            ("admin", "account.rename", f"account:{path.id}", {"name": "P"}),
            ("admin", "account.pause", f"account:{path.id}", {}),
            ("admin", "account.resume", f"account:{path.id}", {}),
            ("admin", "account.share_cap", f"account:{path.id}", {"credits": 4.0}),
            ("admin", "account.overage", f"account:{path.id}", {"allowed": False}),
            ("system", "account.reauth_needed", f"account:{login.id}", {}),
            ("admin", "account.reauth", f"account:{login.id}", {}),
            ("admin", "account.recheck", f"account:{path.id}", {"ok": True}),
            (f"member:{owner}", "account.leave", f"account:{owned.id}", {}),
            ("admin", "account.remove", f"account:{path.id}", {}),
        ]
        dump = json.dumps(env.rows("SELECT * FROM audit"))
        assert "rt-" not in dump and "secret-EXAMPLE" not in dump

    @pytest.mark.asyncio
    async def test_recheck_clears_reauth_after_successful_init(self, env) -> None:
        """
        What it does: An admin-path account flagged reauth_needed is re-checked.
        Purpose: A failed re-check keeps the flag; a successful one clears it and
        reads the new registration expiry from the file.
        """
        manager, registry, record = await _one_account(env)
        await registry.mark_reauth_needed(record.pool_id)
        with _stub_network(manager) as network:
            network.init_ok = False
            failed = await registry.recheck(record.id, actor="admin")
            assert failed.reauth_needed is True
            # The admin logs in again with kiro-cli: a new registration expiry
            conn = sqlite3.connect(record.db_path)
            conn.execute(
                "UPDATE auth_kv SET value = ? WHERE key = 'kirocli:odic:device-registration'",
                (json.dumps({"client_id": "client-EXAMPLE",
                             "client_secret_expires_at": "2027-06-01T00:00:00Z"}),),
            )
            conn.commit()
            conn.close()
            network.init_ok = True
            cleared = await registry.recheck(record.id, actor="admin")

        assert cleared.reauth_needed is False
        assert cleared.reauth_due_at == datetime.datetime(
            2027, 6, 1, tzinfo=datetime.timezone.utc
        ).timestamp()
        assert registry.is_eligible(manager.get_account(record.pool_id)) is True

    @pytest.mark.asyncio
    async def test_recheck_of_account_removed_meanwhile_is_not_found(self, env) -> None:
        """
        What it does: The account is removed while recheck initializes it again.
        Purpose: recheck writes through _update: it raises "Account not found",
        audits no account.recheck for the removed row and leaves that row unchanged.
        """
        manager, registry, record = await _one_account(env)
        await registry.mark_reauth_needed(record.pool_id)

        async def reinitialize(pool_id: str) -> bool:
            await registry.remove(record.id, actor="admin")
            return True

        with _stub_network(manager), \
                patch.object(manager, "reinitialize_account", side_effect=reinitialize):
            with pytest.raises(PlatformInputError, match="Account not found"):
                await registry.recheck(record.id, actor="admin")

        assert env.rows("SELECT id FROM audit WHERE action = 'account.recheck'") == []
        assert env.rows(
            "SELECT reauth_needed, removed_at IS NOT NULL FROM accounts WHERE id = ?", (record.id,)
        ) == [(1, 1)]
        assert registry.get(record.id) is None

    @pytest.mark.asyncio
    async def test_failed_recheck_is_audited_without_changes(self, env) -> None:
        """
        What it does: A re-check whose initialization fails.
        Purpose: One account.recheck audit row with ok false; the row and the
        in-memory record keep reauth_needed and the stored expiry.
        """
        manager, registry, record = await _one_account(env)
        await registry.mark_reauth_needed(record.pool_id)

        with _stub_network(manager) as network:
            network.init_ok = False
            result = await registry.recheck(record.id, actor="admin")

        assert (result.reauth_needed, result.reauth_due_at) == (True, EXPIRY)
        assert registry.get(record.id) == result
        assert env.rows(
            "SELECT actor, detail_json FROM audit WHERE action = 'account.recheck'"
        ) == [("admin", json.dumps({"ok": False}))]
        assert env.rows("SELECT reauth_needed FROM accounts WHERE id = ?", (record.id,)) == [(1,)]

    @pytest.mark.asyncio
    async def test_recheck_restores_account_whose_file_came_back(self, env) -> None:
        """What it does: a row left uninitialized at startup (file gone) is re-checked after the file returns."""
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        env.write_credentials([{"type": "sqlite", "path": str(a)}])
        registry = await env.registry(await env.manager())
        record_id = registry.list_records()[0].id
        moved = a.rename(env.tmp_path / "moved.sqlite3")
        env.write_credentials([])
        manager = await env.manager()
        registry = await env.registry(manager)
        assert manager.account_ids() == []
        moved.rename(a)

        with _stub_network(manager) as network:
            await registry.recheck(record_id, actor="admin")

        assert manager.account_ids() == [str(a.resolve())]
        assert network.inits == [str(a.resolve())]

    @staticmethod
    async def _row_without_pool_account(env: _Env) -> Tuple[AccountManager, AccountRegistry, int, Path]:
        """
        A live row whose file was missing at the last start, so it is not in the
        manager, and whose file is back now.

        Args:
            env: The test environment.

        Returns:
            (manager, registry, row id, database path).
        """
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        env.write_credentials([{"type": "sqlite", "path": str(a)}])
        registry = await env.registry(await env.manager())
        record_id = registry.list_records()[0].id
        moved = a.rename(env.tmp_path / "moved.sqlite3")
        env.write_credentials([])
        manager = await env.manager()
        registry = await env.registry(manager)
        moved.rename(a)
        assert manager.account_ids() == [] and registry.get(record_id) is not None
        return manager, registry, record_id, a

    @pytest.mark.asyncio
    async def test_recheck_drops_account_removed_before_its_restore(self, env) -> None:
        """
        What it does: recheck restores a row that is not in the manager; remove()
        runs in the gap after the stored entry is read and before add_account().
        Purpose: the restored account does not stay in the manager: recheck raises
        "Account not found", the pool is empty and no account.recheck is audited.
        """
        manager, registry, record_id, _ = await self._row_without_pool_account(env)
        real_add = manager.add_account

        async def add_account(entry: Dict[str, Any]) -> str:
            await registry.remove(record_id, actor="admin")
            return await real_add(entry)

        with _stub_network(manager), patch.object(manager, "add_account", side_effect=add_account):
            with pytest.raises(PlatformInputError, match="Account not found"):
                await registry.recheck(record_id, actor="admin")

        assert manager.account_ids() == []
        assert registry.get(record_id) is None
        assert env.rows("SELECT id FROM audit WHERE action = 'account.recheck'") == []

    @pytest.mark.asyncio
    async def test_remove_drops_account_restored_during_its_write(self, env) -> None:
        """
        What it does: a concurrent restore puts the account back into the manager
        right after remove() took it out, before the row is marked removed.
        Purpose: remove() takes it out again after the commit, so a removed row
        never keeps a pool account.
        """
        manager, registry, record = await _one_account(env)
        real_remove = manager.remove_account
        entry = {"type": "sqlite", "path": record.pool_id}
        calls: List[str] = []

        async def remove_account(pool_id: str) -> bool:
            removed = await real_remove(pool_id)
            calls.append(pool_id)
            if len(calls) == 1:
                await manager.add_account(entry)  # the racing restore
            return removed

        with _stub_network(manager), patch.object(
            manager, "remove_account", side_effect=remove_account
        ):
            await registry.remove(record.id, actor="admin")

        assert manager.account_ids() == []
        assert registry.get(record.id) is None
        assert calls == [record.pool_id, record.pool_id]

    @pytest.mark.asyncio
    async def test_replace_gateway_tokens(self, env) -> None:
        """
        What it does: Task 6 replaced the token file after a re-authorization.
        Purpose: the flag clears, the new expiry is stored and the account is reinitialized;
        admin-path accounts are refused.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        db = env.gateway_db("acct1", "rt-owned")
        with _stub_network(manager) as network:
            record = await registry.add_gateway_account(
                db, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=EXPIRY, actor="admin",
            )
            await registry.mark_reauth_needed(record.pool_id)
            network.inits.clear()
            replaced = await registry.replace_gateway_tokens(
                record.id, reauth_due_at=EXPIRY + 90 * DAY, actor="admin"
            )
            path_db = _kiro_db(env.tmp_path / "path.sqlite3", "rt-path")
            path_record = await registry.add_admin_path(str(path_db), name=None, actor="admin")
            with pytest.raises(PlatformInputError):
                await registry.replace_gateway_tokens(path_record.id, reauth_due_at=None, actor="admin")

        assert (replaced.reauth_needed, replaced.reauth_due_at) == (False, EXPIRY + 90 * DAY)
        assert network.inits[0] == record.pool_id


class TestOwner:
    """What an account's owner can do and see."""

    @staticmethod
    async def _owned(
        env: _Env, owner: int
    ) -> Tuple[AccountManager, AccountRegistry, AccountRecord]:
        """
        Build a pool with one owner_login account owned by ``owner``.

        Args:
            env: The test environment.
            owner: Owning member id.

        Returns:
            The manager, the registry and the account's record.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        with _stub_network(manager):
            record = await registry.add_gateway_account(
                env.gateway_db("acct1", "rt-owned"), source="owner_login",
                owner_member_id=owner, name="Hidden name", reauth_due_at=EXPIRY,
                actor=f"member:{owner}",
            )
        return manager, registry, record

    @pytest.mark.asyncio
    async def test_leave_requires_ownership(self, env) -> None:
        """What it does: another member cannot remove the account; the owner can, which deletes its tokens."""
        owner, other = await _members(env.store, "Owner", "Other")
        manager, registry, record = await self._owned(env, owner)

        with pytest.raises(PlatformInputError, match="not found"):
            await registry.remove(record.id, actor=f"member:{other}", owner_member_id=other)
        assert registry.get(record.id) is not None
        path_db = _kiro_db(env.tmp_path / "path.sqlite3", "rt-path")
        with _stub_network(manager):
            path_record = await registry.add_admin_path(str(path_db), name=None, actor="admin")
        with pytest.raises(PlatformInputError, match="not found"):
            await registry.remove(path_record.id, actor=f"member:{owner}", owner_member_id=owner)

        await registry.remove(record.id, actor=f"member:{owner}", owner_member_id=owner)

        assert registry.get(record.id) is None
        assert registry.owned_by(owner) == []
        assert not Path(record.db_path).exists()

    @pytest.mark.asyncio
    async def test_owner_pause_and_resume(self, env) -> None:
        """What it does: the owner pauses and resumes; another member cannot."""
        owner, other = await _members(env.store, "Owner", "Other")
        manager, registry, record = await self._owned(env, owner)
        account = manager.get_account(record.pool_id)

        paused = await registry.set_paused(record.id, True, actor=f"member:{owner}", owner_member_id=owner)
        assert paused.paused is True and registry.is_eligible(account) is False
        assert account_status(paused, account, DEC_04) == STATUS_PAUSED
        with pytest.raises(PlatformInputError, match="not found"):
            await registry.set_paused(record.id, False, actor=f"member:{other}", owner_member_id=other)
        resumed = await registry.set_paused(record.id, False, actor=f"member:{owner}", owner_member_id=owner)
        assert resumed.paused is False and registry.is_eligible(account) is True
        assert registry.owned_by(owner) == [resumed]
        assert registry.owned_by(other) == []

    @pytest.mark.asyncio
    async def test_owner_usage_groups_by_member_without_account_name(self, env) -> None:
        """
        What it does: three members used the owner's account this month, one last month.
        Purpose: the owner sees totals per member (largest first) and the join date,
        but never the account name or the admin's rules (decision 7).
        """
        owner, bob, carol = await _members(env.store, "Owner", "Bob", "Carol")
        _, registry, record = await self._owned(env, owner)
        registry.apply_usage(record.pool_id, "2026-12", bob, 2.0)
        registry.apply_usage(record.pool_id, "2026-12", carol, 5.0)
        registry.apply_usage(record.pool_id, "2026-12", owner, 1.0)
        registry.apply_usage(record.pool_id, "2026-12", bob, 0.5)
        registry.apply_usage(record.pool_id, "2026-11", bob, 9.0)
        names = {owner: "Owner", bob: "Bob", carol: "Carol"}

        usage = registry.owner_usage(owner, "2026-12", names)

        assert usage == [OwnerAccountUsage(
            account_id=record.id, joined_at=DEC_04, paused=False, reauth_prompt=False,
            total_credits=8.5, by_member=[("Carol", 5.0), ("Bob", 2.5), ("Owner", 1.0)],
        )]
        assert "Hidden name" not in repr(usage)
        assert registry.owner_usage(bob, "2026-12", names) == []
        assert registry.shared_credits(record.pool_id, "2026-12") == 7.5
        november = registry.owner_usage(owner, "2026-11", names)
        assert november[0].total_credits == 9.0

    @pytest.mark.asyncio
    async def test_reauth_prompt_window(self, env) -> None:
        """What it does: the prompt shows from 14 days before reauth_due_at, and whenever reauth_needed."""
        owner, = await _members(env.store, "Owner")
        _, registry, record = await self._owned(env, owner)
        assert REAUTH_PROMPT_SECONDS == 14 * 86400

        env.clock.now = EXPIRY - REAUTH_PROMPT_SECONDS - 1
        assert registry.owner_usage(owner, "2027-02", {})[0].reauth_prompt is False
        env.clock.now = EXPIRY - REAUTH_PROMPT_SECONDS
        assert registry.owner_usage(owner, "2027-02", {})[0].reauth_prompt is True
        env.clock.now = DEC_04
        await registry.mark_reauth_needed(record.pool_id)
        assert registry.owner_usage(owner, "2026-12", {})[0].reauth_prompt is True
        assert registry.reauth_prompt(registry.get(record.id)) is True


@pytest.mark.asyncio
async def test_invalid_grant_marks_reauth_needed(tmp_path) -> None:
    """
    What it does: The runtime's auth-failure listener receives OIDC codes.
    Purpose: only invalid_grant flags the account (and makes it ineligible);
    the work runs as a task created at call time and close() cancels pending ones.
    """
    from kiro.platform.runtime import PlatformRuntime
    from kiro.platform.settings import PlatformSettings

    db = _kiro_db(tmp_path / "a.sqlite3", "rt-a")
    (tmp_path / "credentials.json").write_text(json.dumps([{"type": "sqlite", "path": str(db)}]))
    manager = AccountManager(str(tmp_path / "credentials.json"), str(tmp_path / "state.json"))
    await manager.load_credentials()
    _initialize(manager)
    runtime = await PlatformRuntime.create(PlatformSettings.for_tests(tmp_path / "platform"))
    try:
        await runtime.attach_pool(manager)
        registry = runtime.registry
        pool_id = str(db.resolve())
        account = manager.get_account(pool_id)
        assert registry.is_eligible(account) is True

        for code in ("invalid_client", None, "INVALID_GRANT"):
            manager.notify_auth_failure(pool_id, code)
        assert runtime.pending_auth_tasks() == 0
        assert registry.by_pool_id(pool_id).reauth_needed is False

        manager.notify_auth_failure(pool_id, "invalid_grant")
        assert runtime.pending_auth_tasks() == 1
        while runtime.pending_auth_tasks():
            await asyncio.sleep(0)
        assert registry.by_pool_id(pool_id).reauth_needed is True
        assert registry.is_eligible(account) is False
        assert account_status(registry.by_pool_id(pool_id), account, DEC_04) == STATUS_REAUTH

        started = asyncio.Event()

        async def slow_mark(pool: str) -> None:
            started.set()
            await asyncio.sleep(3600)

        with patch.object(registry, "mark_reauth_needed", side_effect=slow_mark):
            manager.notify_auth_failure(pool_id, "invalid_grant")
            await asyncio.wait_for(started.wait(), 1.0)
            await runtime.close()
        assert runtime.pending_auth_tasks() == 0
        manager.notify_auth_failure(pool_id, "invalid_grant")  # after close: no task
        assert runtime.pending_auth_tasks() == 0
    finally:
        await runtime.close()


def test_auth_failure_listener_without_running_loop(tmp_path, run_sync) -> None:
    """What it does: a listener call outside a running loop is logged, not raised."""
    from kiro.platform.runtime import PlatformRuntime
    from kiro.platform.settings import PlatformSettings

    manager = AccountManager(str(tmp_path / "credentials.json"), str(tmp_path / "state.json"))
    runtime = run_sync(PlatformRuntime.create(PlatformSettings.for_tests(tmp_path / "platform")))
    try:
        run_sync(runtime.attach_pool(manager))
        with _capture_logs() as logs:
            manager.notify_auth_failure("some-account", "invalid_grant")
        assert runtime.pending_auth_tasks() == 0
        assert any(level == "WARNING" and "auth-failure listener" in m for level, m in logs)
    finally:
        run_sync(runtime.close())


@pytest.mark.asyncio
async def test_removed_account_bound_to_session_is_not_selected(env, monkeypatch) -> None:
    """
    What it does: Review Focus 3: balanced mode, a conversation bound to A, and a
    request still holding A when the admin removes A.
    Purpose: no KeyError; the next request of that conversation gets B; late
    reports for A are no-ops.
    """
    monkeypatch.setattr("kiro.config.ACCOUNT_SCHEDULING", "balanced")
    a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
    b = _kiro_db(env.tmp_path / "b.sqlite3", "rt-b")
    env.write_credentials([{"type": "sqlite", "path": str(a)}, {"type": "sqlite", "path": str(b)}])
    manager = await env.manager()
    registry = await env.registry(manager)
    manager.set_selection_policy(registry.is_eligible)
    a_id, b_id = str(a.resolve()), str(b.resolve())
    manager._session_accounts["s:conv"] = (a_id, env.clock())
    for account_id in (a_id, b_id):
        manager.get_account(account_id).models_cached_at = 1e18  # skip the model refresh

    held = await manager.get_next_account("m", session_key="s:conv")
    assert held.id == a_id
    await registry.remove(registry.by_pool_id(a_id).id, actor="admin")
    b_credits = manager.get_account(b_id).metered_credits

    following = await manager.get_next_account("m", session_key="s:conv")
    await manager.report_success(held.id, "m", session_key="s:conv")
    manager.record_credits(held.id, 1.0)
    await manager.report_failure(held.id, "m", MagicMock(), 429, None)

    assert following.id == b_id
    assert held.id not in manager.account_ids()
    assert manager.get_account(b_id).metered_credits == b_credits
    assert all(bound != a_id for bound, _ in manager._session_accounts.values())


@pytest.mark.parametrize(
    "expected",
    [STATUS_PAUSED, STATUS_REAUTH, STATUS_OVERAGE_BLOCKED, STATUS_OVERAGE_UNKNOWN,
     STATUS_EXHAUSTED, STATUS_BLOCKED, STATUS_UNINITIALIZED, STATUS_HEALTHY],
)
def test_account_status_priority(expected: str) -> None:
    """
    What it does: one record/account pair per status, each also matching every lower rule.
    Purpose: the first matching rule wins, in the documented order.
    """
    import dataclasses

    order = [STATUS_PAUSED, STATUS_REAUTH, STATUS_OVERAGE_BLOCKED, STATUS_OVERAGE_UNKNOWN,
             STATUS_EXHAUSTED, STATUS_BLOCKED, STATUS_UNINITIALIZED, STATUS_HEALTHY]
    rank = order.index(expected)
    record = AccountRecord(
        id=1, pool_id="p", name=None, source="admin_path", owner_member_id=None, db_path=None,
        gateway_owned=False, share_cap_credits=None, overage_allowed=True, paused=False,
        reauth_needed=False, reauth_due_at=None, created_at=DEC_04, removed_at=None,
    )
    account: Optional[Account] = Account(id="p", auth_manager=MagicMock())
    if rank <= 0:
        record = dataclasses.replace(record, paused=True)
    if rank <= 1:
        record = dataclasses.replace(record, reauth_needed=True)
    if rank <= 3:
        record = dataclasses.replace(record, overage_allowed=False)
    if rank <= 2:
        account.usage_snapshot = _snapshot(overage_enabled=True)
    if rank <= 4:
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = DEC_04 + DAY
    if rank == 5:
        account.quota_state = QUOTA_BLOCKED
    if rank in (5, 6):
        account.auth_manager = None

    assert account_status(record, account, DEC_04) == expected
    if expected == STATUS_UNINITIALIZED:
        assert account_status(record, None, DEC_04) == STATUS_UNINITIALIZED
    if expected == STATUS_EXHAUSTED:
        # Past the reset the manager probes it again: shown as blocked
        assert account_status(record, account, DEC_04 + 2 * DAY) == STATUS_BLOCKED


class TestOverageGuaranteeFailsClosed:
    """Ruling R19: with overage disallowed, only a fresh, explicit "off" keeps an account in."""

    @staticmethod
    def _legacy_snapshot() -> UsageSnapshot:
        """A snapshot loaded from a state.json written before overage_status_known existed."""
        data = _snapshot(overage_enabled=False).to_dict()
        del data["overage_status_known"]
        snapshot = UsageSnapshot.from_dict(data)
        assert snapshot is not None
        return snapshot

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["failed_query", "unknown_status", "legacy_snapshot"])
    @pytest.mark.parametrize("overage_allowed", [False, True], ids=["disallowed", "allowed"])
    async def test_uncertain_overage_status(self, env, case: str, overage_allowed: bool) -> None:
        """
        What it does: an old "off" snapshot whose last query failed, a snapshot whose
        status Kiro did not state, and a legacy snapshot without the flag.
        Purpose: ineligible (overage_unknown) when overage is disallowed; unchanged
        (eligible, healthy) when it is allowed.
        """
        manager, registry, record = await _one_account(env)
        account = manager.get_account(record.pool_id)
        with _stub_network(manager) as network:
            network.snapshot = _snapshot(overage_enabled=False)
            record = await registry.set_overage_allowed(record.id, overage_allowed, actor="admin")
        if overage_allowed:
            # Allowing overage does not query usage; give it the same old "off" snapshot
            account.usage_snapshot = _snapshot(overage_enabled=False)
        assert registry.is_eligible(account) is True  # a fresh "off" snapshot
        if case == "failed_query":
            with _stub_network(manager) as network:
                network.snapshot = None  # the next query fails
                assert await manager.refresh_usage(record.pool_id) is None
            assert account.usage_snapshot is not None and account.usage_query_failed is True
        elif case == "unknown_status":
            account.usage_snapshot = replace(
                _snapshot(overage_enabled=False), overage_status_known=False
            )
        else:
            account.usage_snapshot = self._legacy_snapshot()

        assert registry.is_eligible(account) is overage_allowed
        expected = STATUS_HEALTHY if overage_allowed else STATUS_OVERAGE_UNKNOWN
        assert account_status(record, account, DEC_04) == expected
        manager.set_selection_policy(registry.is_eligible)
        assert (await manager.get_next_account("m") is not None) is overage_allowed

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["enabled", "disabled", "PAUSED"])
    async def test_unrecognised_overage_status_keeps_disallowed_account_out(
        self, env, status: str
    ) -> None:
        """
        What it does: the usage query answers an overageStatus other than exactly
        "ENABLED" or "DISABLED" (for example lowercase "enabled"), parsed by the real parser.
        Purpose: Ruling R37: the status is unknown, so an account with overage disallowed
        is not selected (overage_unknown) instead of failing open as "off".
        """
        manager, registry, record = await _one_account(env)
        account = manager.get_account(record.pool_id)
        body = {
            "overageConfiguration": {"overageLimit": None, "overageStatus": status},
            "usageBreakdownList": [
                {"resourceType": "CREDIT", "currentUsage": 10, "usageLimit": 1000, "overageCap": 500}
            ],
        }
        with _stub_network(manager) as network:
            network.snapshot = parse_usage_limits(body, now=DEC_04)
            record = await registry.set_overage_allowed(record.id, False, actor="admin")

        assert account.usage_snapshot.overage_status_known is False
        assert account.usage_query_failed is False
        assert registry.is_eligible(account) is False
        assert account_status(record, account, DEC_04) == STATUS_OVERAGE_UNKNOWN
        manager.set_selection_policy(registry.is_eligible)
        assert await manager.get_next_account("m") is None

    @pytest.mark.asyncio
    async def test_successful_query_after_failure_restores_eligibility(self, env) -> None:
        """What it does: a failed query, then a successful "off" query."""
        manager, registry, record = await _one_account(env)
        account = manager.get_account(record.pool_id)
        with _stub_network(manager) as network:
            network.snapshot = _snapshot(overage_enabled=False)
            await registry.set_overage_allowed(record.id, False, actor="admin")
            network.snapshot = None
            await manager.refresh_usage(record.pool_id)
            assert registry.is_eligible(account) is False
            network.snapshot = _snapshot(overage_enabled=False)
            await manager.refresh_usage(record.pool_id)

        assert account.usage_query_failed is False
        assert registry.is_eligible(account) is True

    @pytest.mark.asyncio
    async def test_startup_refresh_queries_only_initialized_disallowed_accounts(self, env) -> None:
        """
        What it does: Ruling R39: three accounts (overage disallowed, disallowed but not
        initialized, allowed) each carry an old "off" snapshot loaded from state.json.
        Purpose: refresh_disallowed_overage_usage() queries only the initialized disallowed
        account, sequentially; a failed query sets usage_query_failed and keeps it out
        (usage_query_failed is not persisted, so the stale snapshot alone would let it in).
        """
        dbs = [_kiro_db(env.tmp_path / f"rt-{n}.sqlite3", f"rt-{n}") for n in ("a", "b", "c")]
        env.write_credentials([{"type": "sqlite", "path": str(db)} for db in dbs])
        manager = await env.manager()
        registry = await env.registry(manager)
        disallowed, uninitialized, allowed = registry.list_records()
        with _stub_network(manager) as network:
            network.snapshot = _snapshot(overage_enabled=False)
            for record in (disallowed, uninitialized):
                await registry.set_overage_allowed(record.id, False, actor="admin")
        manager.get_account(uninitialized.pool_id).auth_manager = None
        for record in (disallowed, uninitialized, allowed):
            account = manager.get_account(record.pool_id)
            account.usage_snapshot = _snapshot(overage_enabled=False)
            account.usage_query_failed = False  # a fresh start: the flag is not persisted
        queried: List[str] = []
        real_refresh = manager.refresh_usage

        async def recording_refresh(pool_id: str) -> Optional[UsageSnapshot]:
            """Record the query, then run it."""
            queried.append(pool_id)
            return await real_refresh(pool_id)

        with _stub_network(manager) as network, \
                patch.object(manager, "refresh_usage", side_effect=recording_refresh):
            network.snapshot = None  # every query fails
            refreshed = await registry.refresh_disallowed_overage_usage()

        assert refreshed == 1
        assert queried == [disallowed.pool_id]
        assert manager.get_account(disallowed.pool_id).usage_query_failed is True
        assert registry.is_eligible(manager.get_account(disallowed.pool_id)) is False
        assert registry.is_eligible(manager.get_account(allowed.pool_id)) is True

    @pytest.mark.asyncio
    async def test_startup_refresh_with_no_disallowed_account_queries_nothing(self, env) -> None:
        """What it does: every account allows overage: no usage query runs."""
        manager, registry, record = await _one_account(env)

        with _stub_network(manager) as network, _capture_logs() as logs:
            refreshed = await registry.refresh_disallowed_overage_usage()

        assert refreshed == 0
        assert network.fetches == 0
        assert not [message for _, message in logs if "overage-restricted" in message]

    @staticmethod
    async def _three_disallowed(
        env: _Env, prefix: str
    ) -> Tuple[AccountManager, AccountRegistry, List[AccountRecord]]:
        """
        Load three accounts with overage disallowed and an old "off" snapshot each,
        as after a restart.

        Args:
            env: The test environment.
            prefix: Distinguishes the fictional refresh tokens.

        Returns:
            The manager, the registry and the records in pool order.
        """
        dbs = [_kiro_db(env.tmp_path / f"{prefix}-{n}.sqlite3", f"{prefix}-{n}") for n in "abc"]
        env.write_credentials([{"type": "sqlite", "path": str(db)} for db in dbs])
        manager = await env.manager()
        registry = await env.registry(manager)
        records = registry.list_records()
        with _stub_network(manager) as network:
            network.snapshot = _snapshot(overage_enabled=False)
            for record in records:
                await registry.set_overage_allowed(record.id, False, actor="admin")
        for record in records:
            manager.get_account(record.pool_id).usage_query_failed = False
        return manager, registry, registry.list_records()

    @pytest.mark.asyncio
    async def test_startup_refresh_pauses_between_queries(self, env) -> None:
        """
        What it does: Phase 2 (R42): three overage-disallowed accounts, the middle one
        not initialized.
        Purpose: The startup refresh spreads its getUsageLimits calls like the usage
        poller: one _usage_poll_account_pause() between two queries, none before the
        first and none for the skipped account. Because that makes startup wait, one
        INFO line first names how many accounts are queried and the longest it can
        take: (N - 1) longest pauses plus N query timeouts.
        """
        manager, registry, (a, b, c) = await self._three_disallowed(env, "rp")
        manager.get_account(b.pool_id).auth_manager = None
        events: List[str] = []
        real_refresh = manager.refresh_usage
        bound = math.ceil(_USAGE_POLL_ACCOUNT_PAUSE_RANGE[1] + 2 * USAGE_LIMITS_TIMEOUT_SECONDS)

        def log_line(message: Any) -> None:
            """Record the refresh announcement among the events."""
            if "overage-restricted" in message.record["message"]:
                events.append(f"{message.record['level'].name}:{message.record['message']}")

        async def recording_refresh(pool_id: str) -> Optional[UsageSnapshot]:
            """Record the query, then run it."""
            events.append(f"refresh:{pool_id}")
            return await real_refresh(pool_id)

        def pause() -> float:
            """Record the pause and make it instant."""
            events.append("pause")
            return 0.0

        sink_id = logger.add(log_line, level="DEBUG")
        try:
            with _stub_network(manager) as network, \
                    patch.object(manager, "refresh_usage", side_effect=recording_refresh), \
                    patch("kiro.platform.accounts._usage_poll_account_pause", side_effect=pause):
                network.snapshot = _snapshot(overage_enabled=False)
                refreshed = await registry.refresh_disallowed_overage_usage()
        finally:
            logger.remove(sink_id)

        assert refreshed == 2
        assert events == [
            f"INFO:Refreshing usage of 2 overage-restricted account(s) before serving; "
            f"this takes up to ~{bound} s",
            f"refresh:{a.pool_id}",
            "pause",
            f"refresh:{c.pool_id}",
        ]

    @pytest.mark.parametrize(
        "readme", ["docs/en/team-platform.md", "docs/zh/team-platform.md"]
    )
    def test_readme_quotes_the_startup_refresh_line(self, readme: str) -> None:
        """
        What it does: Builds the startup refresh INFO line from STARTUP_REFRESH_MESSAGE
            with the guide's placeholders (N accounts, S seconds) and looks for it.
        Purpose: Changing the log line fails here until both team-platform guides quote
            the new text.
        """
        root = Path(__file__).resolve().parents[2]
        text = (root / readme).read_text(encoding="utf-8")

        assert STARTUP_REFRESH_MESSAGE.format(count="N", seconds="S") in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [httpx.ConnectError("connect failed"), ValueError("token refresh failed"),
         RuntimeError("database locked")],
        ids=["httpx-error", "value-error", "runtime-error"],
    )
    async def test_startup_refresh_treats_unexpected_errors_as_failed_queries(
        self, env, error: Exception
    ) -> None:
        """
        What it does: Phase 2: the first account's refresh raises httpx.HTTPError,
        ValueError or RuntimeError (not UsageLimitsError); the next two succeed.
        Purpose: Startup does not fail: the account counts as a failed usage query
        (usage_query_failed, so it stays out while overage is disallowed), a WARNING
        names the account and the error class (never the message, which can carry
        upstream data), and the other accounts are still refreshed.
        """
        prefix = f"re-{type(error).__name__}"
        manager, registry, (a, b, c) = await self._three_disallowed(env, prefix)
        real_refresh = manager.refresh_usage

        async def failing_refresh(pool_id: str) -> Optional[UsageSnapshot]:
            """Raise for account A only."""
            if pool_id == a.pool_id:
                raise error
            return await real_refresh(pool_id)

        with _stub_network(manager) as network, _capture_logs() as logs, \
                patch.object(manager, "refresh_usage", side_effect=failing_refresh), \
                patch("kiro.platform.accounts._usage_poll_account_pause", return_value=0.0):
            network.snapshot = _snapshot(overage_enabled=False)
            refreshed = await registry.refresh_disallowed_overage_usage()

        assert refreshed == 3
        assert manager.get_account(a.pool_id).usage_query_failed is True
        assert registry.is_eligible(manager.get_account(a.pool_id)) is False
        for record in (b, c):
            assert registry.is_eligible(manager.get_account(record.pool_id)) is True
        warnings = [message for level, message in logs if level == "WARNING"]
        assert warnings == [
            f"Usage query failed for account {a.pool_id} at startup ({type(error).__name__}); "
            f"it stays out while overage is disallowed"
        ]
        assert str(error) not in "\n".join(message for _, message in logs)

    @pytest.mark.asyncio
    async def test_startup_refresh_failure_skips_an_account_re_added_meanwhile(self, env) -> None:
        """
        What it does: While the startup refresh of account A runs, A is removed from the
        pool and the same database is added again (same pool id, new Account object);
        then the refresh raises RuntimeError.
        Purpose: The failure is recorded only for the Account the query was for, so
        the re-added account is not kept out by a query it never made.
        """
        manager, registry, (a, _, _) = await self._three_disallowed(env, "ra")
        entry = manager.get_credentials_entry(a.pool_id)
        stale = manager.get_account(a.pool_id)
        real_refresh = manager.refresh_usage

        async def swap_then_fail(pool_id: str) -> Optional[UsageSnapshot]:
            """Re-add account A's database under the same id, then fail for it."""
            if pool_id != a.pool_id:
                return await real_refresh(pool_id)
            await manager.remove_account(pool_id)
            assert await manager.add_account(entry) == pool_id
            raise RuntimeError("database locked")

        with _stub_network(manager) as network, \
                patch.object(manager, "refresh_usage", side_effect=swap_then_fail), \
                patch("kiro.platform.accounts._usage_poll_account_pause", return_value=0.0):
            network.snapshot = _snapshot(overage_enabled=False)
            await registry.refresh_disallowed_overage_usage()

        fresh = manager.get_account(a.pool_id)
        assert fresh is not stale
        assert fresh.usage_query_failed is False
        assert stale.usage_query_failed is False

    def test_explicit_overage_on_wins_over_failed_query_in_status(self) -> None:
        """What it does: the last snapshot says overage on and the next query failed: overage_blocked."""
        record = AccountRecord(
            id=1, pool_id="p", name=None, source="admin_path", owner_member_id=None, db_path=None,
            gateway_owned=False, share_cap_credits=None, overage_allowed=False, paused=False,
            reauth_needed=False, reauth_due_at=None, created_at=DEC_04, removed_at=None,
        )
        account = Account(id="p", auth_manager=MagicMock(), usage_snapshot=_snapshot(True))
        account.usage_query_failed = True

        assert account_status(record, account, DEC_04) == STATUS_OVERAGE_BLOCKED


class TestUnreadablePaths:
    """Ruling R20: an unreadable account file never stops startup or leaks OSError."""

    @staticmethod
    def _deny(name: str) -> ContextManager[Any]:
        """
        Patch Path.is_file to raise PermissionError for files called ``name``.

        Args:
            name: File name to deny.

        Returns:
            The patch, to use as a context manager.
        """
        original = Path.is_file

        def is_file(path: Path) -> bool:
            if path.name == name:
                raise PermissionError(13, "Permission denied")
            return original(path)

        return patch.object(Path, "is_file", is_file)

    @pytest.mark.asyncio
    async def test_sync_leaves_unreadable_row_uninitialized(self, env) -> None:
        """What it does: a UI-added account's file is unreadable at the next start."""
        a = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        locked = _kiro_db(env.tmp_path / "locked.sqlite3", "rt-locked")
        env.write_credentials([{"type": "sqlite", "path": str(a)}])
        manager = await env.manager()
        registry = await env.registry(manager)
        with _stub_network(manager):
            await registry.add_admin_path(str(locked), name=None, actor="admin")

        restarted = await env.manager()
        with self._deny("locked.sqlite3"), _capture_logs() as logs:
            registry = await env.registry(restarted)

        assert restarted.account_ids() == [str(a.resolve())]
        record = registry.by_pool_id(str(locked.resolve()))
        assert record is not None
        assert account_status(record, restarted.get_account(record.pool_id), DEC_04) == STATUS_UNINITIALIZED
        assert any(level == "WARNING" and "cannot be read" in m for level, m in logs)

    @pytest.mark.asyncio
    async def test_add_admin_path_with_unexpandable_home_is_input_error(self, env) -> None:
        """
        What it does: #97: expanding "~user" raises RuntimeError (no such user, or no home).
        Purpose: add_admin_path raises PlatformInputError naming the ~user expansion
        (the route answers 400, not 500), and writes no row and no audit event.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        audit_before = env.rows("SELECT * FROM audit")

        def expanduser(path: Path) -> Path:
            raise RuntimeError("Could not determine home directory.")

        with _stub_network(manager), patch.object(Path, "expanduser", expanduser):
            with pytest.raises(PlatformInputError, match=r"(?i)cannot expand ~user in the path"):
                await registry.add_admin_path(
                    "~nosuchuser-EXAMPLE/data.sqlite3", name=None, actor="admin"
                )

        assert manager.account_ids() == [] and registry.list_records() == []
        assert env.rows("SELECT id FROM accounts") == []
        assert env.rows("SELECT * FROM audit") == audit_before

    @staticmethod
    def _refuse_sqlite_open(name: str) -> ContextManager[Any]:
        """
        Patch the read-only SQLite open to raise OperationalError for files called ``name``.

        Args:
            name: File name SQLite cannot open.

        Returns:
            The patch, to use as a context manager.
        """
        original = account_manager_module._open_readonly

        def open_readonly(path: Path) -> sqlite3.Connection:
            if Path(path).name == name:
                raise sqlite3.OperationalError("unable to open database file")
            return original(path)

        return patch.object(account_manager_module, "_open_readonly", open_readonly)

    @pytest.mark.asyncio
    async def test_add_paths_map_sqlite_open_errors(self, env) -> None:
        """
        What it does: #81: SQLite cannot open the file (OperationalError) during the checks.
        Purpose: add_admin_path and add_gateway_account raise "cannot be read" with
        SQLite's reason, as for an OSError, instead of "not a kiro-cli database" or
        "holds no login"; nothing is added.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        locked = _kiro_db(env.tmp_path / "locked.sqlite3", "rt-locked")
        gateway = env.gateway_db("acct1", "rt-gateway")
        unreadable = r"cannot be read \(unable to open database file\)"

        with _stub_network(manager), self._refuse_sqlite_open("locked.sqlite3"):
            with pytest.raises(PlatformInputError, match=unreadable):
                await registry.add_admin_path(str(locked), name=None, actor="admin")
        with _stub_network(manager), self._refuse_sqlite_open("data.sqlite3"):
            with pytest.raises(PlatformInputError, match=unreadable):
                await registry.add_gateway_account(
                    gateway, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )

        assert manager.account_ids() == [] and registry.list_records() == []
        assert env.rows("SELECT id FROM accounts") == []

    @pytest.mark.asyncio
    async def test_add_paths_raise_platform_input_error(self, env) -> None:
        """What it does: add_admin_path and add_gateway_account on unreadable files."""
        manager = await env.manager()
        registry = await env.registry(manager)
        locked = _kiro_db(env.tmp_path / "locked.sqlite3", "rt-locked")
        gateway = env.gateway_db("acct1", "rt-gateway")

        with _stub_network(manager), self._deny("locked.sqlite3"):
            with pytest.raises(PlatformInputError, match="cannot be read"):
                await registry.add_admin_path(str(locked), name=None, actor="admin")
        with _stub_network(manager), self._deny("data.sqlite3"):
            with pytest.raises(PlatformInputError, match="cannot be read"):
                await registry.add_gateway_account(
                    gateway, source="admin_login", owner_member_id=None, name=None,
                    reauth_due_at=None, actor="admin",
                )

        assert manager.account_ids() == [] and registry.list_records() == []
        assert env.rows("SELECT id FROM accounts") == []


def _thread_spy(
    target: str, original: Callable[..., Any], calls: List[Tuple[str, int]]
) -> Callable[..., Any]:
    """
    Wrap a function to record the thread of every call.

    Args:
        target: Dotted name recorded with each call.
        original: The wrapped function.
        calls: Receives (target, thread id) per call.

    Returns:
        The wrapper.
    """

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append((target, threading.get_ident()))
        return original(*args, **kwargs)

    return spy


@contextlib.contextmanager
def _record_threads(*targets: str) -> Iterator[List[Tuple[str, int]]]:
    """
    Patch module-level functions with spies that record which thread calls them.

    Args:
        targets: Dotted names, as patch() takes them.

    Yields:
        (target, thread id) for every call, in call order.
    """
    calls: List[Tuple[str, int]] = []
    with contextlib.ExitStack() as stack:
        for target in targets:
            module_name, attribute = target.rsplit(".", 1)
            original = getattr(importlib.import_module(module_name), attribute)
            stack.enter_context(patch(target, _thread_spy(target, original, calls)))
        yield calls


class TestSqliteChecksOffLoop:
    """#79: the SQLite file checks of import, add and re-check run in a worker thread."""

    CHECKS = (
        "kiro.platform.accounts._has_auth_kv_table",
        "kiro.platform.accounts._identity_key_for_path",
        "kiro.platform.accounts.read_registration_expiry",
        "kiro.account_manager._has_auth_kv_table",
        "kiro.account_manager._identity_key_for_path",
    )

    @pytest.mark.asyncio
    async def test_sqlite_checks_never_run_on_the_event_loop(self, env) -> None:
        """
        What it does: Imports one account, adds one by path and one gateway account,
        then re-checks the path account, recording the thread of every SQLite check.
        Purpose: Every check (auth_kv table, login identity, registration expiry, in
        the registry and in the manager) ran, and none ran on the event loop's thread.
        """
        imported = _kiro_db(env.tmp_path / "imported.sqlite3", "rt-imported")
        env.write_credentials([{"type": "sqlite", "path": str(imported)}])
        manager = await env.manager()
        path_db = _kiro_db(env.tmp_path / "a.sqlite3", "rt-a")
        gateway = env.gateway_db("acct1", "rt-gateway")
        loop_thread = threading.get_ident()

        with _stub_network(manager), _record_threads(*self.CHECKS) as calls:
            registry = await env.registry(manager)
            path = await registry.add_admin_path(str(path_db), name=None, actor="admin")
            await registry.add_gateway_account(
                gateway, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
            await registry.recheck(path.id, actor="admin")

        assert {target for target, _ in calls} == set(self.CHECKS)
        assert [target for target, thread in calls if thread == loop_thread] == []
        assert len(registry.list_records()) == 3


def _hex_name(digit: str) -> str:
    """A gateway account directory name (32 lowercase hex characters) made of one digit."""
    return digit * 32


def _age(path: Path, seconds_before: float) -> Path:
    """
    Set a regular file's modification time ``seconds_before`` DEC_04 (the env clock).

    Args:
        path: File; an empty one is created when it does not exist.
        seconds_before: Age at DEC_04, in seconds.

    Returns:
        The path.
    """
    if not path.exists():
        path.write_bytes(b"")
    moment = DEC_04 - seconds_before
    os.utime(path, (moment, moment))
    return path


def _symlink(link: Path, target: Path) -> None:
    """Create a symlink, or skip the test where symlinks are not available."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available")


class TestStartupSweep:
    """Phase 2: the startup sweep of <data_dir>/accounts/."""

    @pytest.mark.asyncio
    async def test_sweep_deletes_unreferenced_dirs_and_stale_temp_files(self, env) -> None:
        """
        What it does: Sweeps an accounts directory holding a live account, a removed
        account's leftovers, a never-registered directory, a non-hex directory, a file
        with a hex name, and temporary files of different ages.
        Purpose: Only the unreferenced hex directories and the live directory's
        temporary files older than one hour are deleted; one INFO line gives the counts.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        live = env.gateway_db(_hex_name("a"), "rt-live")
        left = env.gateway_db(_hex_name("b"), "rt-left")
        with _stub_network(manager):
            live_record = await registry.add_gateway_account(
                live, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
            left_record = await registry.add_gateway_account(
                left, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
        with patch.object(Path, "unlink", side_effect=PermissionError(13, "Permission denied")):
            await registry.remove(left_record.id, actor="admin")
        assert left.exists()  # #75: left for the sweep
        stale_temp = _age(live.parent / "data.sqlite3.tmp-0123456789abcdef", 2 * 3600)
        stale_journal = _age(live.parent / "data.sqlite3.tmp-0123456789abcdef-journal", 2 * 3600)
        fresh_temp = _age(live.parent / "data.sqlite3.tmp-fedcba9876543210", 600)
        wal = _age(Path(f"{live}-wal"), 2 * 3600)
        orphan = env.accounts_dir / _hex_name("c")
        (orphan / "nested").mkdir(parents=True)
        (orphan / "nested" / "data.sqlite3").write_bytes(b"orphan tokens")
        (orphan / "data.sqlite3.tmp-0000000000000000").write_bytes(b"")
        other = env.accounts_dir / "notes"
        other.mkdir()
        (other / "keep.txt").write_text("keep me")
        # Upper case is not a gateway name ("F": no other directory here differs only by case)
        upper = env.accounts_dir / ("F" * 32)
        upper.mkdir()
        hex_file = env.accounts_dir / _hex_name("d")
        hex_file.write_text("a file, not a directory")

        with _capture_logs() as logs:
            result = await registry.sweep_accounts_dir()

        assert (result.directories, result.temp_files, result.failed) == (2, 2, 0)
        assert not left.parent.exists() and not orphan.exists()
        assert live.exists() and wal.exists() and fresh_temp.exists()
        assert not stale_temp.exists() and not stale_journal.exists()
        assert (other / "keep.txt").exists() and upper.is_dir() and hex_file.is_file()
        assert registry.get(live_record.id) is not None
        assert manager.get_account(live_record.pool_id) is not None
        info = [m for level, m in logs if level == "INFO" and "Startup sweep" in m]
        assert len(info) == 1
        assert "deleted 2 unreferenced account directories and 2 stale temporary file(s)" in info[0]
        assert "0 could not be deleted" in info[0]

    @pytest.mark.asyncio
    async def test_sweep_keeps_the_top_directory_of_a_nested_live_file(self, env) -> None:
        """
        What it does: A live gateway account whose file sits one level deeper
        (<accounts>/<hex>/sub/data.sqlite3), next to an unreferenced hex directory.
        Purpose: The directory under <accounts>/ that holds a live file is never
        deleted, whatever the file's depth; the unreferenced one is.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        nested = env.gateway_db(f"{_hex_name('a')}/sub", "rt-nested")
        with _stub_network(manager):
            record = await registry.add_gateway_account(
                nested, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
        (env.accounts_dir / _hex_name("b")).mkdir()

        result = await registry.sweep_accounts_dir()

        assert (result.directories, result.failed) == (1, 0)
        assert nested.exists() and registry.get(record.id) is not None
        assert not (env.accounts_dir / _hex_name("b")).exists()

    @pytest.mark.asyncio
    async def test_sweep_never_follows_symlinks(self, env) -> None:
        """
        What it does: A hex-named symlink to a directory outside <data_dir>/accounts/, an
        unreferenced directory holding a symlink to an outside file, and an old
        ``*.tmp-*`` symlink in a live directory.
        Purpose: The hex-named link and every link target survive; only the
        unreferenced directory itself (with its link, not the target) is deleted.
        The clock is set a month ahead, so every link counts as old.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        live = env.gateway_db(_hex_name("a"), "rt-live")
        with _stub_network(manager):
            await registry.add_gateway_account(
                live, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
        outside_dir = env.tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "data.sqlite3"
        outside_file.write_bytes(b"outside tokens")
        linked_dir = env.accounts_dir / _hex_name("e")
        _symlink(linked_dir, outside_dir)
        unreferenced = env.accounts_dir / _hex_name("f")
        unreferenced.mkdir()
        _symlink(unreferenced / "data.sqlite3", outside_file)
        temp_link = live.parent / "data.sqlite3.tmp-0123456789abcdef"
        _symlink(temp_link, outside_file)
        env.clock.now = time.time() + 30 * DAY

        result = await registry.sweep_accounts_dir()

        assert (result.directories, result.temp_files, result.failed) == (1, 0, 0)
        assert not unreferenced.exists()
        assert linked_dir.is_symlink() and temp_link.is_symlink()
        assert outside_file.read_bytes() == b"outside tokens"
        assert live.exists()

    @pytest.mark.asyncio
    async def test_sweep_skips_a_symlinked_accounts_dir(self, env) -> None:
        """
        What it does: <data_dir>/accounts is a symlink to a directory elsewhere that
        holds an unreferenced hex directory.
        Purpose: Nothing is deleted through the link; only a WARNING says the sweep
        was skipped (no zero-count INFO line after it).
        """
        elsewhere = env.tmp_path / "elsewhere"
        stale = elsewhere / _hex_name("b")
        stale.mkdir(parents=True)
        (stale / "data.sqlite3").write_bytes(b"tokens")
        _symlink(env.accounts_dir, elsewhere)
        registry = await env.registry(await env.manager())

        with _capture_logs() as logs:
            result = await registry.sweep_accounts_dir()

        assert result == SweepResult(skipped=True)
        assert (stale / "data.sqlite3").exists()
        sweep_lines = [(level, m) for level, m in logs if "sweep" in m.lower()]
        assert len(sweep_lines) == 1
        assert sweep_lines[0][0] == "WARNING" and "sweep skipped" in sweep_lines[0][1]

    @pytest.mark.asyncio
    async def test_sweep_without_accounts_dir_creates_nothing(self, env) -> None:
        """What it does: no <data_dir>/accounts/ yet: zero counts, and the directory is not created."""
        registry = await env.registry(await env.manager())

        result = await registry.sweep_accounts_dir()

        assert result == SweepResult()
        assert not env.accounts_dir.exists()

    @pytest.mark.asyncio
    async def test_sweep_survives_paths_it_cannot_make_absolute(self, env) -> None:
        """
        What it does: Path.absolute() and Path.resolve() raise FileNotFoundError, as for a
        relative data directory after the working directory was deleted.
        Purpose: The sweep never raises: it cannot tell which directories hold live
        files, so it deletes no directory (the unreferenced one is kept), still deletes
        the stale temporary file in the live directory, and logs a WARNING with counts
        only.
        """
        manager = await env.manager()
        registry = await env.registry(manager)
        live = env.gateway_db(_hex_name("a"), "rt-live")
        with _stub_network(manager):
            await registry.add_gateway_account(
                live, source="admin_login", owner_member_id=None, name=None,
                reauth_due_at=None, actor="admin",
            )
        unreferenced = env.accounts_dir / _hex_name("b")
        unreferenced.mkdir()
        stale_temp = _age(live.parent / "data.sqlite3.tmp-0123456789abcdef", 2 * 3600)
        gone = FileNotFoundError(2, "No such file or directory")

        with patch.object(Path, "absolute", side_effect=gone), \
                patch.object(Path, "resolve", side_effect=gone), _capture_logs() as logs:
            result = await registry.sweep_accounts_dir()

        assert (result.directories, result.temp_files, result.failed) == (0, 1, 0)
        assert unreferenced.is_dir() and live.exists() and not stale_temp.exists()
        warnings = [m for level, m in logs if level == "WARNING"]
        assert len(warnings) == 1 and "1 live account file" in warnings[0]
        assert "no account directory was deleted" in warnings[0]
        for _, message in logs:
            assert str(env.tmp_path) not in message and "No such file" not in message

    @pytest.mark.asyncio
    async def test_sweep_counts_what_it_cannot_delete(self, env) -> None:
        """
        What it does: Deleting one unreferenced directory raises PermissionError.
        Purpose: The sweep goes on with the next directory, counts the failure, and
        its log lines carry no path.
        """
        registry = await env.registry(await env.manager())
        for digit in "bc":
            (env.accounts_dir / _hex_name(digit)).mkdir(parents=True)
        real_rmtree = shutil.rmtree

        def rmtree(path: str) -> None:
            if Path(path).name == _hex_name("b"):
                raise PermissionError(13, "Permission denied", path)
            real_rmtree(path)

        with patch.object(shutil, "rmtree", rmtree), _capture_logs() as logs:
            result = await registry.sweep_accounts_dir()

        assert (result.directories, result.failed) == (1, 1)
        assert (env.accounts_dir / _hex_name("b")).is_dir()
        assert not (env.accounts_dir / _hex_name("c")).exists()
        for _, message in logs:
            assert str(env.tmp_path) not in message and "Permission denied" not in message

    @pytest.mark.asyncio
    async def test_sweep_runs_in_a_worker_thread(self, env) -> None:
        """What it does: the blocking sweep never runs on the event loop's thread."""
        registry = await env.registry(await env.manager())
        loop_thread = threading.get_ident()

        with _record_threads("kiro.platform.accounts._sweep_accounts_dir") as calls:
            await registry.sweep_accounts_dir()

        assert len(calls) == 1 and calls[0][1] != loop_thread
