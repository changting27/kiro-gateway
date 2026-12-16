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
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
SQLite store for the team account platform.

One worker thread owns the connection, so every database access is serialized
and the event loop never blocks on disk. Callers pass a function to
PlatformStore.run(); it executes inside a transaction on that thread.
"""

import asyncio
import datetime
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple, TypeVar

from loguru import logger

T = TypeVar("T")

_SNAPSHOT_RE = re.compile(r"^platform-\d{8}\.db$")
# A snapshot being written; it is renamed to platform-YYYYMMDD.db when complete
_PARTIAL_RE = re.compile(r"^platform-\d{8}\.db\.tmp$")
_PARTIAL_SUFFIX = ".tmp"
# A partial file older than this is left over from a crash and is deleted
STALE_PARTIAL_SECONDS = 86400

# Version 1 schema, one DDL statement per entry
_SCHEMA_V1: Tuple[str, ...] = (
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE members (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
    "role TEXT NOT NULL CHECK (role IN ('admin','member')), allowance_credits REAL, "
    "concurrency INTEGER NOT NULL, created_at REAL NOT NULL, disabled_at REAL)",
    "CREATE TABLE member_keys (id INTEGER PRIMARY KEY, "
    "member_id INTEGER NOT NULL REFERENCES members(id), "
    "key_hash TEXT NOT NULL UNIQUE, last4 TEXT NOT NULL, created_at REAL NOT NULL, "
    "last_used_at REAL, revoked_at REAL)",
    "CREATE TABLE invites (id INTEGER PRIMARY KEY, "
    "kind TEXT NOT NULL CHECK (kind IN ('member','account')), "
    "token_hash TEXT NOT NULL UNIQUE, created_by TEXT NOT NULL, "
    "target_member_id INTEGER NOT NULL REFERENCES members(id), expires_at REAL NOT NULL, "
    "used_at REAL)",
    "CREATE TABLE accounts (id INTEGER PRIMARY KEY, pool_id TEXT NOT NULL UNIQUE, name TEXT, "
    "source TEXT NOT NULL CHECK (source IN ('admin_path','admin_login','owner_login')), "
    "owner_member_id INTEGER REFERENCES members(id), entry_json TEXT NOT NULL, db_path TEXT, "
    "gateway_owned INTEGER NOT NULL DEFAULT 0, share_cap_credits REAL, "
    "overage_allowed INTEGER NOT NULL DEFAULT 1, paused INTEGER NOT NULL DEFAULT 0, "
    "reauth_needed INTEGER NOT NULL DEFAULT 0, reauth_due_at REAL, "
    "created_at REAL NOT NULL, removed_at REAL)",
    "CREATE TABLE usage (id INTEGER PRIMARY KEY, ts REAL NOT NULL, period TEXT NOT NULL, "
    "member_id INTEGER NOT NULL, account_id INTEGER, api TEXT, model TEXT, stream INTEGER, "
    "status INTEGER, outcome TEXT, credits REAL NOT NULL DEFAULT 0, request_id TEXT)",
    "CREATE INDEX usage_member_ts ON usage(member_id, ts)",
    "CREATE INDEX usage_ts ON usage(ts)",
    "CREATE TABLE ledger (member_id INTEGER NOT NULL, period TEXT NOT NULL, "
    "used_credits REAL NOT NULL DEFAULT 0, extra_credits REAL NOT NULL DEFAULT 0, "
    "PRIMARY KEY (member_id, period))",
    "CREATE TABLE account_usage (account_id INTEGER NOT NULL, period TEXT NOT NULL, "
    "member_id INTEGER NOT NULL, credits REAL NOT NULL DEFAULT 0, "
    "PRIMARY KEY (account_id, period, member_id))",
    "CREATE TABLE audit (id INTEGER PRIMARY KEY, ts REAL NOT NULL, actor TEXT NOT NULL, "
    "action TEXT NOT NULL, target TEXT, detail_json TEXT)",
    "CREATE TABLE web_sessions (id_hash TEXT PRIMARY KEY, member_id INTEGER, "
    "is_admin INTEGER NOT NULL, "
    "csrf_token TEXT NOT NULL, created_at REAL NOT NULL, last_seen_at REAL NOT NULL)",
)

# Ordered (target version, DDL statements) pairs, numbered 1..N. Each migration
# runs in its own explicit transaction, so a failure leaves the database at the
# previous version.
_MIGRATIONS: List[Tuple[int, Tuple[str, ...]]] = [(1, _SCHEMA_V1)]


def _schema_version(migrations: Sequence[Tuple[int, Tuple[str, ...]]]) -> int:
    """
    Derive the schema version from the migration list.

    Args:
        migrations: (target version, statements) pairs.

    Returns:
        The newest target version.

    Raises:
        RuntimeError: Unless the versions are consecutive from 1, in order.
    """
    versions = [version for version, _ in migrations]
    if not versions or versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(
            f"Platform schema migrations must be numbered with consecutive versions "
            f"1..N in order; got {versions}"
        )
    return versions[-1]


SCHEMA_VERSION = _schema_version(_MIGRATIONS)


async def wait_done(future: "asyncio.Future[Any]") -> bool:
    """
    Wait until a worker-thread job's future is done, through cancellation.

    A thread cannot be stopped, so a caller that is cancelled while its job
    runs would otherwise go on while the job still writes. Here the future is
    never cancelled and the wait does not end early: each cancellation of the
    caller is held until the future is done. The caller then reads the
    future's outcome, settles it, and raises asyncio.CancelledError when this
    returns True.

    Args:
        future: The job's future, e.g. from PlatformStore.submit() or
            loop.run_in_executor().

    Returns:
        True if the caller was cancelled while waiting.
    """
    cancelled = False
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


class PlatformStoreError(RuntimeError):
    """Raised when the platform database cannot be opened or used."""


class PlatformStore:
    """
    SQLite database owned by one worker thread.

    Attributes:
        db_path: Location of platform.db.
    """

    def __init__(self, db_path: Path) -> None:
        """
        Create a closed store.

        Args:
            db_path: Location of the database file; its directory is created on open.
        """
        self.db_path = Path(db_path)
        self._executor: Optional[ThreadPoolExecutor] = None
        self._conn: Optional[sqlite3.Connection] = None

    async def open(self) -> None:
        """
        Create the data directory, connect and migrate the schema.

        Raises:
            PlatformStoreError: If the database was written by a newer gateway version.
            OSError: If the directory or file cannot be created.
            sqlite3.Error: If SQLite cannot open the database.
        """
        if self._executor is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.db_path.parent, 0o700)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="platform-db")
        try:
            await self._call(self._connect_and_migrate)
        except (PlatformStoreError, OSError, sqlite3.Error):
            await self.close()
            raise
        logger.info(f"Platform store open (schema v{SCHEMA_VERSION})")

    def _connect_and_migrate(self) -> None:
        """
        Connect and apply migrations on the worker thread.

        Raises:
            PlatformStoreError: If the database schema is newer than this gateway.
        """
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn = conn
        os.chmod(self.db_path, 0o600)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise PlatformStoreError(
                f"Platform database schema v{version} was written by a newer gateway "
                f"version (this one supports v{SCHEMA_VERSION}). Upgrade the gateway."
            )
        for target, statements in _MIGRATIONS:
            if version < target:
                self._apply_migration(conn, target, statements)

    @staticmethod
    def _apply_migration(
        conn: sqlite3.Connection, target: int, statements: Tuple[str, ...]
    ) -> None:
        """
        Apply one migration in a single transaction.

        sqlite3 does not open a transaction before DDL, so BEGIN is explicit;
        user_version changes inside the same transaction.

        Args:
            conn: Connection on the worker thread.
            target: Schema version this migration produces.
            statements: DDL statements, each executed as written.

        Raises:
            sqlite3.Error: If a statement fails. Any exception, of this type or
                another, rolls the migration back before it propagates.
        """
        conn.execute("BEGIN")
        committed = False
        try:
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {int(target)}")
            conn.commit()
            committed = True
        finally:
            if not committed:
                conn.rollback()

    async def _call(self, fn: Callable[[], T]) -> T:
        """
        Run a function on the worker thread.

        Args:
            fn: Zero-argument callable.

        Returns:
            The callable's result.

        Raises:
            PlatformStoreError: If the store is not open.
        """
        if self._executor is None:
            raise PlatformStoreError("Platform store is not open")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn)

    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """
        Run a function inside one transaction on the worker thread.

        The transaction commits when the function returns and rolls back when
        it raises; the exception propagates to the caller.

        Args:
            fn: Callable receiving the connection.

        Returns:
            The callable's result.

        Raises:
            PlatformStoreError: If the store is not open.
        """
        return await self.submit(fn)

    def submit(self, fn: Callable[[sqlite3.Connection], T]) -> "asyncio.Future[T]":
        """
        Start run()'s transaction on the worker thread without waiting for it.

        For a caller that must learn how a transaction ended even when it is
        cancelled: pass the future to wait_done(). Cancelling the future
        itself is not supported (a queued job would then be dropped).

        Args:
            fn: Callable receiving the connection.

        Returns:
            The job's future; it resolves to the callable's result or its exception.

        Raises:
            PlatformStoreError: If the store is not open.
        """
        if self._executor is None:
            raise PlatformStoreError("Platform store is not open")

        def job() -> T:
            conn = self._conn
            if conn is None:
                raise PlatformStoreError("Platform store is not open")
            with conn:
                return fn(conn)

        return asyncio.get_running_loop().run_in_executor(self._executor, job)

    async def snapshot(
        self, snapshot_dir: Path, keep: int, day: datetime.date
    ) -> Optional[Path]:
        """
        Write a consistent copy of the database and prune old copies.

        The copy is written to platform-YYYYMMDD.db.tmp and renamed into
        place only when complete, so a failed or interrupted backup never
        leaves a truncated platform-YYYYMMDD.db that would skip the day's
        retry. A failure removes the partial file; one left by a crash is
        overwritten by the next try or pruned once it is a day old.

        Args:
            snapshot_dir: Directory for platform-YYYYMMDD.db files.
            keep: Number of newest snapshots to keep; 0 disables snapshots.
            day: Date used in the file name.

        Returns:
            The new snapshot path, or None if snapshots are off or one for
            this day already exists.

        Raises:
            PlatformStoreError: If the store is not open.
            OSError: If the directory or file cannot be written.
            sqlite3.Error: If SQLite cannot write the copy.
        """
        if keep <= 0:
            return None
        target = Path(snapshot_dir) / f"platform-{day:%Y%m%d}.db"

        def job() -> Optional[Path]:
            conn = self._conn
            if conn is None:
                raise PlatformStoreError("Platform store is not open")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(target.parent, 0o700)
            if target.exists():
                return None
            partial = target.with_name(target.name + _PARTIAL_SUFFIX)
            moved = False
            try:
                # A crash on an earlier try of this day can leave a partial file
                partial.unlink(missing_ok=True)
                copy = sqlite3.connect(str(partial))
                try:
                    conn.backup(copy)
                finally:
                    copy.close()
                os.chmod(partial, 0o600)
                os.replace(partial, target)
                moved = True
            finally:
                if not moved:
                    self._discard_partial(partial)
            self._prune(target.parent, keep)
            return target

        return await self._call(job)

    @staticmethod
    def _discard_partial(partial: Path) -> None:
        """
        Remove the partial file of a snapshot that failed.

        A file that cannot be removed is only logged: the snapshot error is
        the one that propagates, and the next try overwrites the file.

        Args:
            partial: The platform-YYYYMMDD.db.tmp file.
        """
        try:
            partial.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"Could not remove the partial snapshot {partial.name}: {exc}")

    @staticmethod
    def _prune(snapshot_dir: Path, keep: int) -> None:
        """
        Delete all but the newest snapshots and partial files older than
        STALE_PARTIAL_SECONDS; other files are left alone.

        Partial files never count as snapshots.

        Args:
            snapshot_dir: Directory holding snapshots.
            keep: Number of newest snapshots to keep.
        """
        snapshots: List[Path] = []
        partials: List[Path] = []
        for path in snapshot_dir.iterdir():
            if _SNAPSHOT_RE.match(path.name):
                snapshots.append(path)
            elif _PARTIAL_RE.match(path.name):
                partials.append(path)
        snapshots.sort()
        for old in snapshots[: max(0, len(snapshots) - keep)]:
            old.unlink()
            logger.debug(f"Removed old platform snapshot {old.name}")
        cutoff = time.time() - STALE_PARTIAL_SECONDS
        for partial in partials:
            if partial.stat().st_mtime < cutoff:
                partial.unlink()
                logger.debug(f"Removed stale partial platform snapshot {partial.name}")

    async def close(self) -> None:
        """
        Close the connection and stop the worker thread. Safe to call twice.
        """
        executor, self._executor = self._executor, None
        if executor is None:
            return

        def shutdown() -> None:
            conn, self._conn = self._conn, None
            if conn is not None:
                conn.close()

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(executor, shutdown)
        executor.shutdown(wait=True)
