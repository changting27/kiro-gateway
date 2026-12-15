# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.store (SQLite store on a worker thread).
"""

import asyncio
import datetime
import os
import sqlite3
import stat

import pytest
import pytest_asyncio

from kiro.platform.store import SCHEMA_VERSION, PlatformStore, PlatformStoreError

pytestmark = pytest.mark.asyncio

_TABLES = {
    "settings",
    "members",
    "member_keys",
    "invites",
    "accounts",
    "usage",
    "ledger",
    "account_usage",
    "audit",
    "web_sessions",
}


@pytest_asyncio.fixture
async def store(tmp_path):
    """An open store on tmp_path, closed after the test."""
    opened = PlatformStore(tmp_path / "data" / "platform.db")
    await opened.open()
    yield opened
    await opened.close()


class TestPlatformStoreSuccess:
    """Opening, running and snapshotting."""

    async def test_open_creates_schema(self, store) -> None:
        """
        What it does: Opens a fresh store.
        Purpose: All ten tables exist and user_version is set.
        """
        def read(conn: sqlite3.Connection):
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            return names, conn.execute("PRAGMA user_version").fetchone()[0]

        names, version = await store.run(read)

        assert _TABLES <= names
        assert version == SCHEMA_VERSION == 1

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    async def test_open_sets_private_permissions(self, store, tmp_path) -> None:
        """
        What it does: Checks the data dir and database file modes.
        Purpose: Only the owner can read platform data.
        """
        data_dir = tmp_path / "data"

        assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((data_dir / "platform.db").stat().st_mode) == 0o600

    async def test_reopen_keeps_rows(self, tmp_path) -> None:
        """
        What it does: Writes a row, closes, reopens.
        Purpose: Data survives a gateway restart.
        """
        path = tmp_path / "platform.db"
        first = PlatformStore(path)
        await first.open()
        await first.run(
            lambda c: c.execute("INSERT INTO settings VALUES ('k', 'v')")
        )
        await first.close()

        second = PlatformStore(path)
        await second.open()
        try:
            row = await second.run(
                lambda c: c.execute("SELECT value FROM settings WHERE key='k'").fetchone()
            )
        finally:
            await second.close()

        assert row[0] == "v"

    async def test_run_serializes_concurrent_writes(self, store) -> None:
        """
        What it does: Runs 50 concurrent read-modify-write increments.
        Purpose: The single worker thread prevents lost updates.
        """
        await store.run(lambda c: c.execute("INSERT INTO settings VALUES ('n', '0')"))

        def increment(conn: sqlite3.Connection) -> None:
            value = int(conn.execute("SELECT value FROM settings WHERE key='n'").fetchone()[0])
            conn.execute("UPDATE settings SET value=? WHERE key='n'", (str(value + 1),))

        await asyncio.gather(*(store.run(increment) for _ in range(50)))
        row = await store.run(
            lambda c: c.execute("SELECT value FROM settings WHERE key='n'").fetchone()
        )

        assert row[0] == "50"

    async def test_snapshot_keeps_newest_and_skips_same_day(self, store, tmp_path) -> None:
        """
        What it does: Snapshots for 9 consecutive days with keep=7.
        Purpose: Only the 7 newest remain; a same-day repeat is skipped.
        """
        snap_dir = tmp_path / "snaps"
        start = datetime.date(2026, 12, 1)
        for offset in range(9):
            created = await store.snapshot(
                snap_dir, 7, start + datetime.timedelta(days=offset)
            )
            assert created is not None

        again = await store.snapshot(snap_dir, 7, start + datetime.timedelta(days=8))

        names = sorted(p.name for p in snap_dir.iterdir())
        assert again is None
        assert names == [f"platform-202612{d:02d}.db" for d in range(3, 10)]

    async def test_snapshot_keep_zero_creates_nothing(self, store, tmp_path) -> None:
        """
        What it does: Snapshots with keep=0.
        Purpose: Zero disables snapshots.
        """
        snap_dir = tmp_path / "snaps"

        result = await store.snapshot(snap_dir, 0, datetime.date(2026, 12, 1))

        assert result is None
        assert not snap_dir.exists() or list(snap_dir.iterdir()) == []

    async def test_snapshot_is_a_readable_copy(self, store, tmp_path) -> None:
        """
        What it does: Snapshots a store holding one row, opens the copy.
        Purpose: The snapshot contains the data.
        """
        await store.run(lambda c: c.execute("INSERT INTO settings VALUES ('a', 'b')"))

        path = await store.snapshot(tmp_path / "snaps", 7, datetime.date(2026, 12, 1))

        copy = sqlite3.connect(str(path))
        try:
            assert copy.execute("SELECT value FROM settings").fetchone()[0] == "b"
        finally:
            copy.close()

    async def test_snapshot_leaves_unrelated_files(self, store, tmp_path) -> None:
        """
        What it does: Puts notes.txt in the snapshot dir, then prunes.
        Purpose: Only platform-YYYYMMDD.db files are ever deleted.
        """
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()
        (snap_dir / "notes.txt").write_text("keep me")
        start = datetime.date(2026, 12, 1)
        for offset in range(3):
            await store.snapshot(snap_dir, 1, start + datetime.timedelta(days=offset))

        assert (snap_dir / "notes.txt").read_text() == "keep me"
        assert [p.name for p in snap_dir.glob("platform-*.db")] == ["platform-20261203.db"]


class TestPlatformStoreErrors:
    """Failure paths."""

    async def test_newer_schema_refuses_to_open(self, tmp_path) -> None:
        """
        What it does: Marks the database as schema version 2.
        Purpose: An older gateway never writes into a newer schema.
        """
        path = tmp_path / "platform.db"
        raw = sqlite3.connect(str(path))
        raw.execute("PRAGMA user_version = 2")
        raw.close()
        store = PlatformStore(path)

        with pytest.raises(PlatformStoreError, match="newer gateway version"):
            await store.open()

        await store.close()

    async def test_failed_migration_rolls_back_and_next_open_recovers(
        self, tmp_path, monkeypatch
    ) -> None:
        """
        What it does: Makes the second DDL statement of the migration invalid.
        Purpose: A half-applied schema is rolled back, so the next open succeeds.
        """
        from kiro.platform import store as store_module

        path = tmp_path / "platform.db"
        broken = [(1, "CREATE TABLE settings (key TEXT); CREATE TABLE nope (")]
        with monkeypatch.context() as patch:
            patch.setattr(store_module, "_MIGRATIONS", broken)
            failing = PlatformStore(path)
            with pytest.raises(sqlite3.Error):
                await failing.open()

        raw = sqlite3.connect(str(path))
        try:
            tables = raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            version = raw.execute("PRAGMA user_version").fetchone()[0]
        finally:
            raw.close()
        assert tables == []
        assert version == 0

        healthy = PlatformStore(path)
        await healthy.open()
        try:
            names = await healthy.run(
                lambda c: {r[0] for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
            )
        finally:
            await healthy.close()
        assert _TABLES <= names

    async def test_run_rolls_back_on_exception(self, store) -> None:
        """
        What it does: Inserts a row, then raises ValueError in the callback.
        Purpose: A failed transaction leaves no partial writes.
        """
        def failing(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO settings VALUES ('x', 'y')")
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await store.run(failing)

        count = await store.run(
            lambda c: c.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
        )
        assert count == 0

    async def test_run_before_open_raises(self, tmp_path) -> None:
        """
        What it does: Calls run on a store that was never opened.
        Purpose: A clear error instead of an AttributeError.
        """
        store = PlatformStore(tmp_path / "platform.db")

        with pytest.raises(PlatformStoreError, match="not open"):
            await store.run(lambda c: None)


class TestPlatformStoreEdgeCases:
    """Idempotence."""

    async def test_close_twice_is_harmless(self, tmp_path) -> None:
        """
        What it does: Closes a store twice.
        Purpose: Shutdown paths may overlap.
        """
        store = PlatformStore(tmp_path / "platform.db")
        await store.open()

        await store.close()
        await store.close()
