# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.members and kiro.platform.audit.
"""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, AsyncIterator, Callable, List, Optional, Tuple

import pytest
import pytest_asyncio

from kiro.platform.audit import list_audit
from kiro.platform.errors import PlatformInputError
from kiro.platform.members import UNSET, Member, MemberService
from kiro.platform.store import PlatformStore

pytestmark = pytest.mark.asyncio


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
async def service(store: PlatformStore) -> MemberService:
    """
    Args:
        store: The open store.

    Returns:
        A MemberService on it.
    """
    return await MemberService.create(store)


async def _member(service: MemberService, name: str = "Alice") -> Member:
    """
    Create a plain member (allowance 100, concurrency 3).

    Args:
        service: The member service.
        name: Member name.

    Returns:
        The new member.
    """
    return await service.create_member(
        name, allowance_credits=100.0, concurrency=3, actor="admin"
    )


async def _active_key_ids(store: PlatformStore, member_id: int) -> List[int]:
    """Ids of the member's non-revoked key rows, ascending."""
    return await store.run(
        lambda conn: [
            r[0] for r in conn.execute(
                "SELECT id FROM member_keys WHERE member_id = ? AND revoked_at IS NULL "
                "ORDER BY id",
                (member_id,),
            )
        ]
    )


def _resume_second_caller_first(store: PlatformStore, monkeypatch: Any) -> None:
    """
    Make the first of two concurrent store.run calls resume after the second.

    The worker thread still commits them in call order; only the callers'
    post-commit steps (the in-memory index updates) run in reverse order.
    """
    real_run = store.run
    second_returned = asyncio.Event()
    calls: List[int] = []

    async def run(fn: Callable[[sqlite3.Connection], Any]) -> Any:
        order = len(calls)
        calls.append(order)
        result = await real_run(fn)
        if order == 0:
            await second_returned.wait()
        else:
            second_returned.set()
        return result

    monkeypatch.setattr(store, "run", run)


class TestKeysSuccess:
    """Issuing and resolving keys."""

    async def test_issue_key_format_and_resolve(self, service) -> None:
        """
        What it does: Issues a key.
        Purpose: Prefix, length and last4 match the spec and the key resolves.
        """
        member = await _member(service)
        key = await service.issue_key(member.id, actor="admin")
        assert key.startswith("sk-kg-")
        assert len(key) == 49
        assert service.resolve(key).member.id == member.id
        assert service.key_info(member.id).last4 == key[-4:]

    async def test_db_stores_only_hash(self, service, store) -> None:
        """
        What it does: Reads every member_keys column.
        Purpose: The plaintext key is never stored.
        """
        member = await _member(service)
        key = await service.issue_key(member.id, actor="admin")

        def dump(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
            """Read every member_keys row."""
            return [tuple(r) for r in conn.execute("SELECT * FROM member_keys")]

        rows = await store.run(dump)
        assert rows
        assert not any(key in str(value) for row in rows for value in row)

    async def test_issue_key_revokes_previous(self, service) -> None:
        """
        What it does: Issues two keys for one member.
        Purpose: Only the newest resolves.
        """
        member = await _member(service)
        first = await service.issue_key(member.id, actor="admin")
        second = await service.issue_key(member.id, actor="admin")
        assert service.resolve(first) is None
        assert service.resolve(second) is not None

    async def test_pepper_persists_across_reopen(self, tmp_path) -> None:
        """
        What it does: Reopens the store and builds a new service.
        Purpose: Keys issued earlier still resolve (same pepper).
        """
        path = tmp_path / "data" / "platform.db"
        first = PlatformStore(path)
        await first.open()
        try:
            svc = await MemberService.create(first)
            member = await _member(svc)
            key = await svc.issue_key(member.id, actor="admin")
        finally:
            await first.close()
        second = PlatformStore(path)
        await second.open()
        try:
            svc2 = await MemberService.create(second)
            assert svc2.resolve(key).member.id == member.id
        finally:
            await second.close()


class TestKeysConcurrency:
    """The in-memory index follows the newest active key whatever the resume order."""

    async def test_concurrent_issue_key_indexes_the_newest_active_key(
        self, service, store, monkeypatch
    ) -> None:
        """
        What it does: Issues two keys for one member at once; the first commit's
            caller updates the index last.
        Purpose: The index keeps the higher key id, which is the one active in the
            database; the older key, revoked by the newer, does not resolve.
        """
        member = await _member(service)
        _resume_second_caller_first(store, monkeypatch)

        older, newer = await asyncio.gather(
            service.issue_key(member.id, actor="admin"),
            service.issue_key(member.id, actor="admin"),
        )

        active = await _active_key_ids(store, member.id)
        assert len(active) == 1
        assert service.key_info(member.id).id == active[0]
        assert service.key_info(member.id).last4 == newer[-4:]
        assert service.resolve(newer).key_id == active[0]
        assert service.resolve(older) is None

    @pytest.mark.parametrize("first", ["revoke", "issue"])
    @pytest.mark.parametrize("reverse_resume", [False, True], ids=["in-order", "reversed"])
    async def test_revoke_racing_issue_key_indexes_only_the_active_key(
        self, service, store, monkeypatch, first, reverse_resume
    ) -> None:
        """
        What it does: Revokes a member's keys and issues a new key at once, with
            either one committing first, and the callers' post-commit steps run in
            commit order or reversed.
        Purpose: The index ends up matching the database in all four cases. When
            the revoke commits first the new key stays active and resolves. When
            the issue commits first the revoke also revokes the new key, so
            nothing resolves (a revoke that resumes first must not let the issue
            index the key it revoked).
        """
        member = await _member(service)
        old = await service.issue_key(member.id, actor="admin")
        if reverse_resume:
            _resume_second_caller_first(store, monkeypatch)

        if first == "revoke":
            revoked, new = await asyncio.gather(
                service.revoke_keys(member.id, actor="admin"),
                service.issue_key(member.id, actor="admin"),
            )
        else:
            new, revoked = await asyncio.gather(
                service.issue_key(member.id, actor="admin"),
                service.revoke_keys(member.id, actor="admin"),
            )

        active = await _active_key_ids(store, member.id)
        assert revoked == 1
        assert service.resolve(old) is None
        if first == "revoke":
            assert len(active) == 1
            assert service.resolve(new).key_id == active[0]
            assert service.key_info(member.id).id == active[0]
        else:
            assert active == []
            assert service.resolve(new) is None
            assert service.key_info(member.id) is None


class TestKeysErrors:
    """Rejected keys."""

    @pytest.mark.parametrize(
        "bad", ["", " ", "x" * 257, "sk-kg-unknown", "ключ", "\ud800", None, 123]
    )
    async def test_resolve_rejects_bad_input(self, service, bad) -> None:
        """
        What it does: Resolves malformed values.
        Purpose: Always None, never an exception.
        """
        assert service.resolve(bad) is None

    async def test_disabled_member_key_rejected(self, service) -> None:
        """
        What it does: Disables and re-enables a member.
        Purpose: The key follows the member's state.
        """
        member = await _member(service)
        key = await service.issue_key(member.id, actor="admin")
        await service.set_disabled(member.id, True, actor="admin")
        assert service.resolve(key) is None
        await service.set_disabled(member.id, False, actor="admin")
        assert service.resolve(key) is not None

    async def test_revoke_keys(self, service) -> None:
        """
        What it does: Revokes a member's keys.
        Purpose: Returns the count and the key stops resolving.
        """
        member = await _member(service)
        key = await service.issue_key(member.id, actor="admin")
        assert await service.revoke_keys(member.id, actor="admin") == 1
        assert service.resolve(key) is None
        assert service.key_info(member.id) is None

    async def test_revoke_audits_last4_of_the_revoked_database_row(
        self, service, store
    ) -> None:
        """
        What it does: Changes the active key's last4 in the database only, so the
            in-memory key facts are stale, then revokes.
        Purpose: The audit row names the key that was revoked in the database.
        """
        member = await _member(service)
        await service.issue_key(member.id, actor="admin")
        await store.run(
            lambda conn: conn.execute(
                "UPDATE member_keys SET last4 = 'WXYZ' WHERE member_id = ? "
                "AND revoked_at IS NULL",
                (member.id,),
            )
        )

        await service.revoke_keys(member.id, actor="admin")

        latest = (await list_audit(store, limit=1))[0]
        assert latest.action == "key.revoke"
        assert latest.detail == {"last4": "WXYZ"}

    async def test_issue_key_for_missing_member(self, service) -> None:
        """
        What it does: Issues a key for an unknown id.
        Purpose: PlatformInputError, nothing stored.
        """
        with pytest.raises(PlatformInputError):
            await service.issue_key(999, actor="admin")

    async def test_note_key_used_ignores_unknown_and_revoked_keys(self, service) -> None:
        """
        What it does: Notes use of the active key, an unknown key and a revoked key.
        Purpose: Only the active key's in-memory last use changes; nothing raises.
        """
        member = await _member(service)
        await service.issue_key(member.id, actor="admin")
        old_id = service.key_info(member.id).id
        await service.issue_key(member.id, actor="admin")
        active = service.key_info(member.id)

        service.note_key_used(999, 50.0)
        service.note_key_used(old_id, 60.0)
        assert service.key_info(member.id) == active
        service.note_key_used(active.id, 70.0)
        assert service.key_info(member.id).last_used_at == 70.0


class TestMembersErrors:
    """Field validation."""

    @pytest.mark.parametrize(
        "name,allowance,concurrency",
        [
            ("", 1.0, 3),
            ("   ", 1.0, 3),
            ("n" * 65, 1.0, 3),
            ("ALICE", 1.0, 3),
            ("Bob", -1, 3),
            ("Bob", float("nan"), 3),
            ("Bob", float("inf"), 3),
            ("Bob", True, 3),
            ("Bob", 1.0, 0),
            ("Bob", 1.0, 65),
            ("Bob", 1.0, True),
        ],
    )
    async def test_invalid_member_fields(self, service, name, allowance, concurrency) -> None:
        """
        What it does: Creates members with bad fields.
        Purpose: Each raises PlatformInputError.
        """
        await _member(service, "Alice")
        with pytest.raises(PlatformInputError):
            await service.create_member(
                name, allowance_credits=allowance, concurrency=concurrency, actor="admin"
            )

    async def test_invalid_role(self, service) -> None:
        """
        What it does: Creates a member with an unknown role.
        Purpose: PlatformInputError.
        """
        with pytest.raises(PlatformInputError):
            await service.create_member(
                "Bob", role="root", allowance_credits=None, concurrency=1, actor="admin"
            )

    async def test_duplicate_name_includes_disabled(self, service) -> None:
        """
        What it does: Reuses the name of a disabled member.
        Purpose: Still rejected.
        """
        member = await _member(service, "Alice")
        await service.set_disabled(member.id, True, actor="admin")
        with pytest.raises(PlatformInputError):
            await _member(service, "alice")

    async def test_rename_to_taken_name_fails_and_keeps_state(self, service) -> None:
        """
        What it does: Renames a member to another member's name.
        Purpose: Rejected; the in-memory member is unchanged.
        """
        await _member(service, "Alice")
        bob = await _member(service, "Bob")
        with pytest.raises(PlatformInputError):
            await service.update_member(bob.id, name="alice", actor="admin")
        assert service.get(bob.id).name == "Bob"

    async def test_update_missing_member(self, service) -> None:
        """
        What it does: Updates an unknown id.
        Purpose: PlatformInputError.
        """
        with pytest.raises(PlatformInputError):
            await service.update_member(42, name="X", actor="admin")


class TestMembersSuccess:
    """Updates and persistence."""

    async def test_update_member_allowance_to_unlimited(self, service) -> None:
        """
        What it does: Sets the allowance to None, then leaves it UNSET.
        Purpose: None means unlimited; UNSET keeps the value.
        """
        member = await _member(service)
        updated = await service.update_member(
            member.id, allowance_credits=None, actor="admin"
        )
        assert updated.allowance_credits is None
        kept = await service.update_member(
            member.id, concurrency=5, allowance_credits=UNSET, actor="admin"
        )
        assert kept.allowance_credits is None
        assert kept.concurrency == 5
        assert service.get(member.id) == kept

    async def test_members_reload_after_reopen(self, tmp_path) -> None:
        """
        What it does: Creates a member, reopens, lists members.
        Purpose: Members survive a restart.
        """
        path = tmp_path / "data" / "platform.db"
        first = PlatformStore(path)
        await first.open()
        try:
            await _member(await MemberService.create(first), "  Alice  ")
        finally:
            await first.close()
        second = PlatformStore(path)
        await second.open()
        try:
            names = [m.name for m in (await MemberService.create(second)).list_members()]
        finally:
            await second.close()
        assert names == ["Alice"]


class TestBootstrap:
    """Bootstrap admin from PROXY_API_KEY."""

    async def test_bootstrap_imports_proxy_key_once(self, service) -> None:
        """
        What it does: Runs the bootstrap twice.
        Purpose: First creates an unlimited admin whose key resolves; second does nothing.
        """
        first = await service.ensure_bootstrap_admin("my-proxy-password", 3)
        assert first.role == "admin"
        assert first.allowance_credits is None
        assert service.resolve("my-proxy-password").member.id == first.id
        assert await service.ensure_bootstrap_admin("my-proxy-password", 3) is None
        assert len(service.list_members()) == 1

    @pytest.mark.parametrize(
        "taken,expected",
        [
            (["Admin"], "admin-2"),
            (["admin", "ADMIN-2"], "admin-3"),
            (["admin-2"], "admin"),
        ],
    )
    async def test_bootstrap_picks_the_first_free_admin_name(
        self, service, store, taken, expected
    ) -> None:
        """
        What it does: Plain members already hold some of admin, admin-2, ... (any
            case), then the bootstrap runs.
        Purpose: The admin member gets the first free name instead of failing, its
            key resolves, and the audit row records that name.
        """
        for name in taken:
            await _member(service, name)

        created = await service.ensure_bootstrap_admin("my-proxy-password", 3)

        assert created is not None
        assert created.name == expected and created.role == "admin"
        assert service.resolve("my-proxy-password").member.id == created.id
        create_events = [e for e in await list_audit(store) if e.action == "member.create"]
        assert create_events[0].detail["name"] == expected


class TestAudit:
    """Audit rows."""

    async def test_changes_write_audit_rows_without_secrets(self, service, store) -> None:
        """
        What it does: Creates, updates, issues and revokes.
        Purpose: Rows exist and no detail holds the key.
        """
        member = await _member(service)
        await service.update_member(member.id, name="Alicia", actor="admin")
        key = await service.issue_key(member.id, actor="admin")
        await service.revoke_keys(member.id, actor="admin")

        events = await list_audit(store)
        assert [e.action for e in events] == [
            "key.revoke", "key.issue", "member.update", "member.create"
        ]
        assert events[1].detail == {"last4": key[-4:]}
        assert events[2].detail == {"name": "Alicia"}

        def raw(conn: sqlite3.Connection) -> List[Optional[str]]:
            """Read the stored audit details as text."""
            return [r[0] for r in conn.execute("SELECT detail_json FROM audit")]

        assert not any(key in (d or "") for d in await store.run(raw))

    async def test_list_audit_paging(self, service, store) -> None:
        """
        What it does: Pages the audit list with before_id.
        Purpose: Newest first; before_id excludes newer rows.
        """
        member = await _member(service)
        await service.set_disabled(member.id, True, actor="admin")
        all_events = await list_audit(store, limit=10)
        older = await list_audit(store, limit=10, before_id=all_events[0].id)
        assert [e.action for e in older] == ["member.create"]
