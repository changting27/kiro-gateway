# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.store (SQLite store on a worker thread).
"""

import asyncio
import datetime
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, List, Set, Tuple

import pytest
import pytest_asyncio

from kiro.platform import store as store_module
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


class _FailingBackup:
    """Stands in for the store connection; its backup fails after the first page."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """
        Args:
            conn: The store's real connection.
        """
        self._conn = conn

    def backup(self, target: sqlite3.Connection) -> None:
        """Copy one page, then fail like a full disk."""

        def fail(status: int, remaining: int, total: int) -> None:
            raise sqlite3.OperationalError("disk I/O error (test)")

        self._conn.backup(target, pages=1, progress=fail)


class _MigrationBug(Exception):
    """An error that is not a sqlite3.Error, raised in the middle of a migration."""


class _FailingExecute:
    """Wraps a connection; execute raises _MigrationBug for one statement."""

    def __init__(self, conn: sqlite3.Connection, fail_on: str) -> None:
        """
        Args:
            conn: The connection to wrap.
            fail_on: Prefix of the statement that raises.
        """
        self._conn = conn
        self._fail_on = fail_on

    def execute(self, sql: str) -> sqlite3.Cursor:
        """Run the statement, or raise for the chosen one."""
        if sql.startswith(self._fail_on):
            raise _MigrationBug("unexpected failure (test)")
        return self._conn.execute(sql)

    def commit(self) -> None:
        """Commit on the wrapped connection."""
        self._conn.commit()

    def rollback(self) -> None:
        """Roll back on the wrapped connection."""
        self._conn.rollback()


class _OsWithFailingReplace:
    """
    Stands in for the os module inside kiro.platform.store only: replace fails
    like a full or read-only disk, every other attribute is the real one.
    """

    @staticmethod
    def replace(src: object, dst: object) -> None:
        """Fail instead of moving the snapshot into place."""
        raise OSError("cannot move the snapshot into place (test)")

    def __getattr__(self, name: str) -> Any:
        """
        Args:
            name: An os attribute.

        Returns:
            The real os attribute.
        """
        return getattr(os, name)


class TestPlatformStoreSuccess:
    """Opening, running and snapshotting."""

    async def test_open_creates_schema(self, store) -> None:
        """
        What it does: Opens a fresh store.
        Purpose: All ten tables exist and user_version is set.
        """
        def read(conn: sqlite3.Connection) -> Tuple[Set[str], int]:
            """Read the table names and the schema version."""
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

    async def test_schema_version_is_the_newest_migration(self) -> None:
        """
        What it does: Compares SCHEMA_VERSION with the migration list, and derives the
            version of a well-formed list.
        Purpose: Adding a migration raises the schema version without a second edit.
        """
        assert SCHEMA_VERSION == max(version for version, _ in store_module._MIGRATIONS)
        assert store_module._schema_version([(1, ("SELECT 1",)), (2, ("SELECT 2",))]) == 2

    async def test_statement_with_a_semicolon_is_applied_whole(
        self, tmp_path, monkeypatch
    ) -> None:
        """
        What it does: Migrates with a statement whose default value contains ';'.
        Purpose: Each statement runs as written; nothing splits it on ';'.
        """
        path = tmp_path / "platform.db"
        migrations = [
            (1, ("CREATE TABLE notes (body TEXT NOT NULL DEFAULT 'a;b')",
                 "INSERT INTO notes DEFAULT VALUES")),
        ]
        monkeypatch.setattr(store_module, "_MIGRATIONS", migrations)
        opened = PlatformStore(path)
        await opened.open()
        try:
            body = await opened.run(
                lambda c: c.execute("SELECT body FROM notes").fetchone()[0]
            )
        finally:
            await opened.close()

        assert body == "a;b"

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

    async def test_snapshot_replaces_stale_partial_file_of_the_same_day(
        self, store, tmp_path
    ) -> None:
        """
        What it does: Leaves a garbage platform-20261201.db.tmp (a crash mid-backup),
            then snapshots that day.
        Purpose: The stale partial file is overwritten, the snapshot is a readable
            copy, and no .tmp file remains.
        """
        await store.run(lambda c: c.execute("INSERT INTO settings VALUES ('a', 'b')"))
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()
        (snap_dir / "platform-20261201.db.tmp").write_bytes(b"not a database")

        path = await store.snapshot(snap_dir, 7, datetime.date(2026, 12, 1))

        assert path == snap_dir / "platform-20261201.db"
        copy = sqlite3.connect(str(path))
        try:
            assert copy.execute("SELECT value FROM settings").fetchone()[0] == "b"
        finally:
            copy.close()
        assert sorted(p.name for p in snap_dir.iterdir()) == ["platform-20261201.db"]

    async def test_prune_removes_only_stale_partial_files(self, store, tmp_path) -> None:
        """
        What it does: Puts a two-day-old .tmp, a fresh .tmp and an old unrelated
            .tmp in the snapshot dir, then snapshots with keep=1.
        Purpose: Partial files never count as snapshots; only platform-YYYYMMDD.db.tmp
            files older than one day are deleted.
        """
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()
        stale = snap_dir / "platform-20261120.db.tmp"
        fresh = snap_dir / "platform-20261130.db.tmp"
        unrelated = snap_dir / "notes.tmp"
        for path in (stale, fresh, unrelated):
            path.write_bytes(b"partial")
        two_days_ago = time.time() - 2 * 86400
        os.utime(stale, (two_days_ago, two_days_ago))
        os.utime(unrelated, (two_days_ago, two_days_ago))

        await store.snapshot(snap_dir, 1, datetime.date(2026, 12, 1))

        assert sorted(p.name for p in snap_dir.iterdir()) == [
            "notes.tmp", "platform-20261130.db.tmp", "platform-20261201.db",
        ]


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
        broken = [(1, ("CREATE TABLE settings (key TEXT)", "CREATE TABLE nope ("))]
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

    async def test_non_sqlite_error_in_migration_rolls_back(self, tmp_path) -> None:
        """
        What it does: Applies a migration whose second statement raises an error
            that is not a sqlite3.Error, then reads the schema on the same connection.
        Purpose: Any exception rolls the migration back, so the connection holds no
            half-applied schema and no open transaction.
        """
        conn = sqlite3.connect(str(tmp_path / "platform.db"))
        try:
            failing = _FailingExecute(conn, fail_on="CREATE TABLE second")

            with pytest.raises(_MigrationBug):
                PlatformStore._apply_migration(
                    failing, 1, ("CREATE TABLE first (x TEXT)", "CREATE TABLE second (y TEXT)")
                )

            tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            assert tables == []
            assert conn.in_transaction is False
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "versions",
        [[], [2], [1, 3], [2, 1], [1, 1], [0, 1]],
        ids=["empty", "starts-at-2", "gap", "unordered", "duplicate", "starts-at-0"],
    )
    async def test_schema_version_rejects_non_consecutive_migrations(self, versions) -> None:
        """
        What it does: Derives the schema version from malformed migration lists.
        Purpose: Versions must run 1..N in order; anything else fails at import.
        """
        migrations = [(version, ("SELECT 1",)) for version in versions]

        with pytest.raises(RuntimeError, match="consecutive"):
            store_module._schema_version(migrations)

    @pytest.mark.parametrize("failure", ["backup", "replace"])
    async def test_failed_snapshot_leaves_no_file_and_the_day_can_be_retried(
        self, store, tmp_path, monkeypatch, failure
    ) -> None:
        """
        What it does: Fails a snapshot mid-backup (sqlite3.Error after one page) or
            when moving it into place (OSError), then snapshots the same day again.
        Purpose: A failure leaves neither a truncated .db nor a .tmp, so the retry
            writes a readable snapshot instead of skipping the day.
        """
        await store.run(lambda c: c.execute("INSERT INTO settings VALUES ('a', 'b')"))
        snap_dir = tmp_path / "snaps"
        day = datetime.date(2026, 12, 1)
        real_conn = store._conn
        with monkeypatch.context() as patch:
            if failure == "backup":
                patch.setattr(store, "_conn", _FailingBackup(real_conn))
                expected = sqlite3.OperationalError
            else:
                # Only the os name store.py looks up; the process-wide os.replace is untouched
                patch.setattr(store_module, "os", _OsWithFailingReplace())
                assert os.replace is not _OsWithFailingReplace.replace
                expected = OSError
            with pytest.raises(expected, match="test"):
                await store.snapshot(snap_dir, 7, day)

        assert list(snap_dir.iterdir()) == []
        path = await store.snapshot(snap_dir, 7, day)
        assert path == snap_dir / "platform-20261201.db"
        copy = sqlite3.connect(str(path))
        try:
            assert copy.execute("SELECT value FROM settings").fetchone()[0] == "b"
        finally:
            copy.close()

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

    async def test_wait_done_holds_cancellation_until_the_job_ends(self, store) -> None:
        """
        What it does: a caller waits on a submitted transaction blocked in the worker
        thread, is cancelled twice, then the transaction is released.
        Purpose: the caller does not end while the transaction runs; wait_done() then
        reports the cancellation, the future was never cancelled and the row committed.
        Not-open stores refuse submit() like run().
        """
        started, release = threading.Event(), threading.Event()

        def write(conn: sqlite3.Connection) -> str:
            started.set()
            release.wait(5)
            conn.execute("INSERT INTO settings VALUES ('held', '1')")
            return "written"

        job = store.submit(write)
        outcome: List[Any] = []
        entered = asyncio.Event()

        async def caller() -> None:
            entered.set()
            outcome.append(await store_module.wait_done(job))

        task = asyncio.ensure_future(caller())
        assert await asyncio.to_thread(started.wait, 5)
        # Cancel only once the caller is suspended inside wait_done(); a task that
        # has not started yet ends at its first step on Python 3.13.13+.
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(2):
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
        ended_early = task.done()
        release.set()
        await asyncio.wait_for(task, 5.0)
        row = await store.run(lambda c: c.execute("SELECT value FROM settings WHERE key='held'").fetchone())

        assert (ended_early, outcome, job.cancelled(), job.result()) == (False, [True], False, "written")
        assert row == ("1",)
        assert await store_module.wait_done(store.submit(lambda c: None)) is False
        closed = PlatformStore(store.db_path.parent / "other.db")
        with pytest.raises(PlatformStoreError, match="not open"):
            closed.submit(lambda c: None)
