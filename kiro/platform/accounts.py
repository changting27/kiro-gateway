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
Account registry: the platform's rows for pool accounts and the pool selection policy.

The ``accounts`` table is the source of truth once the first start has
imported credentials.json. The registry keeps every live row in memory, so
the selection policy (``is_eligible``) runs synchronously under the account
manager's lock without touching the database. Writes go through the store
first and update memory after the commit.
"""

import asyncio
import datetime
import fnmatch
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple, Union

import httpx
from loguru import logger

from kiro.account_manager import (
    QUOTA_BLOCKED,
    QUOTA_EXHAUSTED,
    Account,
    AccountManager,
    DuplicateAccountError,
    _USAGE_POLL_ACCOUNT_PAUSE_RANGE,
    _has_auth_kv_table,
    _identity_key_for_path,
    _open_readonly,
    _unreadable_reason,
    _usage_poll_account_pause,
)
from kiro.auth import SQLITE_REGISTRATION_KEYS
from kiro.platform.audit import record_audit
from kiro.platform.errors import (
    AccountAlreadyInPoolError,
    InviteUsedError,
    OwnerMissingError,
    PlatformInputError,
)
from kiro.platform.periods import period_of
from kiro.platform.store import PlatformStore, PlatformStoreError, wait_done
from kiro.platform.ticket import current_ticket
from kiro.usage_limits import USAGE_LIMITS_TIMEOUT_SECONDS

# The owner's page prompts for re-authorization this long before reauth_due_at
REAUTH_PROMPT_SECONDS = 14 * 86400

# Errors from refresh_usage that the startup refresh treats as a failed query
# (refresh_usage itself maps getUsageLimits failures to UsageLimitsError)
_STARTUP_USAGE_ERRORS = (httpx.HTTPError, ValueError, RuntimeError)

# INFO line before the startup usage refresh (docs/en/team-platform.md and
# docs/zh/team-platform.md quote it with count="N" and seconds="S"; a test
# keeps them in step)
STARTUP_REFRESH_MESSAGE = (
    "Refreshing usage of {count} overage-restricted account(s) before serving; "
    "this takes up to ~{seconds} s"
)


def _startup_refresh_bound(count: int) -> int:
    """
    The longest the startup usage refresh of ``count`` accounts can take.

    Args:
        count: Accounts to query (at least 1).

    Returns:
        Whole seconds: the longest poller pause between two queries, (count - 1)
        times, plus one getUsageLimits timeout per query.
    """
    pauses = (count - 1) * _USAGE_POLL_ACCOUNT_PAUSE_RANGE[1]
    return math.ceil(pauses + count * USAGE_LIMITS_TIMEOUT_SECONDS)

# Account statuses, in the priority order account_status() checks them
STATUS_PAUSED = "paused"
STATUS_REAUTH = "reauth_needed"
STATUS_OVERAGE_BLOCKED = "overage_blocked"
STATUS_OVERAGE_UNKNOWN = "overage_unknown"
STATUS_EXHAUSTED = "exhausted"
STATUS_BLOCKED = "blocked"
STATUS_UNINITIALIZED = "uninitialized"
STATUS_HEALTHY = "healthy"

SOURCE_ADMIN_PATH = "admin_path"
SOURCE_ADMIN_LOGIN = "admin_login"
SOURCE_OWNER_LOGIN = "owner_login"
_GATEWAY_SOURCES = (SOURCE_ADMIN_LOGIN, SOURCE_OWNER_LOGIN)

MAX_ACCOUNT_NAME_LENGTH = 64
MAX_PATH_LENGTH = 4096

# Directory under the platform data directory that holds gateway-written token files
ACCOUNTS_DIR_NAME = "accounts"

# A gateway-written account directory is named uuid4().hex
_ACCOUNT_DIR_PATTERN = re.compile(r"[0-9a-f]{32}")
# write_kiro_cli_db's temporary files: "<name>.tmp-<random>" and its "-journal"
_TEMP_FILE_PATTERN = "*.tmp-*"
# The startup sweep deletes a temporary file only once it is this old
SWEEP_TEMP_MAX_AGE_SECONDS = 3600

# settings row written once the first start imported credentials.json
_IMPORTED_SETTING = "accounts_imported"

# Entry fields kept in entry_json (never a refresh token)
_ENTRY_OVERRIDE_KEYS = ("profile_arn", "region", "api_region")

_NOT_FOUND = "Account not found"

_COLUMNS = (
    "id, pool_id, name, source, owner_member_id, db_path, gateway_owned, share_cap_credits, "
    "overage_allowed, paused, reauth_needed, reauth_due_at, created_at, removed_at"
)


@dataclass(frozen=True)
class AccountRecord:
    """
    One row of the ``accounts`` table.

    Attributes:
        id: Row id (the platform's account id).
        pool_id: AccountManager account id (resolved file path or refresh_token_<hash>).
        name: Admin-given label, or None.
        source: "admin_path", "admin_login" or "owner_login".
        owner_member_id: Member who joined the account, or None.
        db_path: Credentials file, or None for a refresh_token entry.
        gateway_owned: The gateway wrote the file under <data_dir>/accounts/.
        share_cap_credits: Credits other members may use per month, or None.
        overage_allowed: Whether paid overage may be used on this account.
        paused: Paused by the admin or the owner.
        reauth_needed: The login was rejected (invalid_grant).
        reauth_due_at: When the device registration expires, if known.
        created_at: When the account joined the pool.
        removed_at: When it was removed, or None.
    """

    id: int
    pool_id: str
    name: Optional[str]
    source: str
    owner_member_id: Optional[int]
    db_path: Optional[str]
    gateway_owned: bool
    share_cap_credits: Optional[float]
    overage_allowed: bool
    paused: bool
    reauth_needed: bool
    reauth_due_at: Optional[float]
    created_at: float
    removed_at: Optional[float]


@dataclass(frozen=True)
class OwnerAccountUsage:
    """
    What an owner sees about one account they joined (no name: decision 7).

    Attributes:
        account_id: Row id.
        joined_at: When the account joined the pool.
        paused: Whether it is paused.
        reauth_prompt: Whether to show the re-authorize prompt.
        total_credits: Credits used on the account in the period, by everyone.
        by_member: (member name, credits), largest first.
    """

    account_id: int
    joined_at: float
    paused: bool
    reauth_prompt: bool
    total_credits: float
    by_member: List[Tuple[str, float]]


def _record_from_row(row: Tuple[Any, ...]) -> AccountRecord:
    """
    Args:
        row: The ``_COLUMNS`` of one accounts row.

    Returns:
        The record, with integer flags as booleans.
    """
    return AccountRecord(
        id=row[0], pool_id=row[1], name=row[2], source=row[3], owner_member_id=row[4],
        db_path=row[5], gateway_owned=bool(row[6]), share_cap_credits=row[7],
        overage_allowed=bool(row[8]), paused=bool(row[9]), reauth_needed=bool(row[10]),
        reauth_due_at=row[11], created_at=row[12], removed_at=row[13],
    )


def account_status(record: AccountRecord, account: Optional[Account], now: float) -> str:
    """
    Summarize an account's state for the admin's list.

    Args:
        record: The registry row.
        account: The pool account, or None when it is not in the pool.
        now: Current Unix time.

    Returns:
        The first matching STATUS_* constant, in this order: paused,
        reauth_needed, overage_blocked (overage disallowed and the last
        snapshot says Kiro-side overage is on), overage_unknown (overage
        disallowed and no snapshot, the last usage query failed, or the
        snapshot does not state the overage status), exhausted (parked until
        its reset), blocked (quota-blocked, or parked past its reset and about
        to be probed), uninitialized, healthy.
    """
    snapshot = account.usage_snapshot if account is not None else None
    if record.paused:
        return STATUS_PAUSED
    if record.reauth_needed:
        return STATUS_REAUTH
    if not record.overage_allowed and snapshot is not None and snapshot.overage_enabled:
        return STATUS_OVERAGE_BLOCKED
    if not record.overage_allowed and not _overage_confirmed_off(account):
        return STATUS_OVERAGE_UNKNOWN
    if account is not None and account.quota_state == QUOTA_EXHAUSTED:
        return STATUS_EXHAUSTED if now < account.quota_until else STATUS_BLOCKED
    if account is not None and account.quota_state == QUOTA_BLOCKED:
        return STATUS_BLOCKED
    if account is None or account.auth_manager is None:
        return STATUS_UNINITIALIZED
    return STATUS_HEALTHY


def _overage_confirmed_off(account: Optional[Account]) -> bool:
    """
    Whether the latest usage query confirmed that Kiro-side overage is off.

    Args:
        account: Pool account, or None.

    Returns:
        True only with a snapshot that states the overage status, says it is
        off, and whose query was not followed by a failed one.
    """
    if account is None or account.usage_query_failed:
        return False
    snapshot = account.usage_snapshot
    return (
        snapshot is not None
        and snapshot.overage_status_known
        and not snapshot.overage_enabled
    )


def _unreadable(error: Union[OSError, sqlite3.Error]) -> PlatformInputError:
    """
    Args:
        error: Filesystem error, or SQLite error opening or reading, while
            checking a database file.

    Returns:
        A safe, user-facing input error (the reason, never the path).
    """
    return PlatformInputError(f"The database file cannot be read ({_unreadable_reason(error)})")


def _parse_utc_timestamp(value: object) -> Optional[float]:
    """
    Parse "YYYY-MM-DDTHH:MM:SS[.ffffff]Z".

    Args:
        value: Raw value.

    Returns:
        Unix time, or None for any other value.
    """
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            moment = datetime.datetime.strptime(value, fmt)
        except ValueError:
            continue
        return moment.replace(tzinfo=datetime.timezone.utc).timestamp()
    return None


def read_registration_expiry(db_path: Path) -> Optional[float]:
    """
    Read when a kiro-cli database's device registration expires, read-only.

    Checks ``kirocli:odic:device-registration``, then
    ``codewhisperer:odic:device-registration``.

    Args:
        db_path: kiro-cli database.

    Returns:
        ``client_secret_expires_at`` as Unix time, or None on any SQLite,
        JSON or format problem (a missing file is never created).
    """
    try:
        conn = _open_readonly(Path(db_path))
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        values = []
        for key in SQLITE_REGISTRATION_KEYS:
            row = conn.execute("SELECT value FROM auth_kv WHERE key = ?", (key,)).fetchone()
            if row is not None:
                values.append(row[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not values:
        return None
    try:
        registration = json.loads(values[0])
    except (TypeError, ValueError):
        return None
    if not isinstance(registration, dict):
        return None
    return _parse_utc_timestamp(registration.get("client_secret_expires_at"))


def validate_account_name(name: object) -> Optional[str]:
    """
    Check an account label (the registry and the device-login flows use this one check).

    Args:
        name: None (no name) or a label.

    Returns:
        The stripped label, or None.

    Raises:
        PlatformInputError: If it is not None or 1..MAX_ACCOUNT_NAME_LENGTH characters.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        raise PlatformInputError("Name must be text")
    stripped = name.strip()
    if not 1 <= len(stripped) <= MAX_ACCOUNT_NAME_LENGTH:
        raise PlatformInputError(f"Name must be 1 to {MAX_ACCOUNT_NAME_LENGTH} characters")
    return stripped


def _validate_share_cap(credits: object) -> Optional[float]:
    """
    Args:
        credits: None (no cap) or a number of credits.

    Returns:
        The cap as float, or None.

    Raises:
        PlatformInputError: If it is not None or a finite number >= 0.
    """
    if credits is None:
        return None
    if isinstance(credits, bool) or not isinstance(credits, (int, float)):
        raise PlatformInputError("Share cap must be a number of credits or none")
    try:
        value = float(credits)
    except OverflowError:
        raise PlatformInputError("Share cap must be a finite number of at least 0") from None
    if not math.isfinite(value) or value < 0:
        raise PlatformInputError("Share cap must be a finite number of at least 0")
    return value


def _is_inside(path: Path, directory: Path) -> bool:
    """
    Check whether a path lies strictly inside a directory, comparing resolved paths.

    Args:
        path: Candidate path.
        directory: Directory.

    Returns:
        True if the resolved path is below the resolved directory.
    """
    resolved = path.resolve()
    root = directory.resolve()
    return resolved != root and root in resolved.parents


def _stored_entry(entry: Optional[Dict[str, Any]], account_id: str) -> Dict[str, Any]:
    """
    Build the entry_json of an imported account.

    The path is the concrete file (a folder entry becomes one entry per file).
    Refresh tokens are never stored: the manager keeps loading those entries
    from credentials.json.

    Args:
        entry: The credentials.json entry the manager loaded the account from.
        account_id: The account id.

    Returns:
        type, path (file entries) and the per-account overrides that were set.
    """
    entry = entry or {}
    stored: Dict[str, Any] = {"type": entry.get("type", "sqlite")}
    if stored["type"] != "refresh_token":
        stored["path"] = account_id
    for key in _ENTRY_OVERRIDE_KEYS:
        if entry.get(key) is not None:
            stored[key] = entry[key]
    return stored


@dataclass(frozen=True)
class SweepResult:
    """
    What one startup sweep of <data_dir>/accounts/ deleted.

    Attributes:
        directories: Account directories deleted (no live row referenced them).
        temp_files: Stale temporary files deleted inside live account directories.
        failed: Directories or files that could not be deleted (tried again at
            the next start).
        skipped: The accounts directory itself was a link, not a directory or
            unreadable, so nothing was looked at (a WARNING said why).
    """

    directories: int = 0
    temp_files: int = 0
    failed: int = 0
    skipped: bool = False


def _is_plain(info: os.stat_result, kind: Callable[[int], bool]) -> bool:
    """
    Args:
        info: ``lstat`` result (symlinks not followed).
        kind: stat.S_ISDIR or stat.S_ISREG.

    Returns:
        True for that kind of entry that is neither a symlink nor a Windows
        junction or other reparse point.
    """
    return kind(info.st_mode) and not getattr(info, "st_reparse_tag", 0)


def _sweep_temp_files(directory: str, now: float) -> Tuple[int, int]:
    """
    Delete the stale ``*.tmp-*`` regular files directly inside one live account directory.

    Args:
        directory: The account directory.
        now: Current Unix time.

    Returns:
        (files deleted, files that could not be deleted).
    """
    deleted = failed = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if not fnmatch.fnmatchcase(entry.name, _TEMP_FILE_PATTERN):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if (
                    not _is_plain(info, stat.S_ISREG)
                    or now - info.st_mtime <= SWEEP_TEMP_MAX_AGE_SECONDS
                ):
                    continue
                os.unlink(entry.path)
            except OSError as e:
                logger.debug(
                    f"Startup sweep: could not delete a temporary file ({type(e).__name__})"
                )
                failed += 1
            else:
                deleted += 1
    return deleted, failed


def _live_dir_names(accounts_dir: Path, live_paths: List[str]) -> Tuple[Set[str], int]:
    """
    Names of the entries of the accounts directory that hold a live account file.

    Deliberately generous: for each file, its parent directory's name (the
    device-login layout <accounts>/<hex>/data.sqlite3) and, comparing both
    the absolute and the resolved forms, the first path part below the
    accounts directory, whatever the file's depth. Never raises: a path that
    cannot be made absolute or resolved (e.g. a relative data directory after
    the working directory was deleted) is counted as unresolved.

    Args:
        accounts_dir: <data_dir>/accounts/.
        live_paths: db_path of every live account row.

    Returns:
        (directory names the sweep must keep, live files that could not be
        placed below the accounts directory because a path could not be
        resolved). With any unresolved file, the caller must delete no directory.
    """
    roots: Set[Path] = set()
    for make in (Path.absolute, Path.resolve):
        try:
            roots.add(make(accounts_dir))
        except (OSError, RuntimeError):
            # RuntimeError: a symlink loop (Python < 3.13)
            pass
    names: Set[str] = set()
    unresolved = 0
    for raw in live_paths:
        path = Path(raw)
        names.add(path.parent.name)
        candidates: List[Path] = []
        for make in (Path.absolute, Path.resolve):
            try:
                candidates.append(make(path))
            except (OSError, RuntimeError):
                pass
        if not roots or not candidates:
            unresolved += 1
        for candidate in candidates:
            for root in roots:
                try:
                    parts = candidate.relative_to(root).parts
                except ValueError:
                    continue
                if parts:
                    names.add(parts[0])
    return names, unresolved


def _sweep_accounts_dir(accounts_dir: Path, live_paths: List[str], now: float) -> SweepResult:
    """
    Delete what earlier runs left in the accounts directory. Blocking: run it
    in a worker thread.

    Only direct entries named like a gateway account directory (32 lowercase
    hex characters) that are real directories are considered: files,
    symlinks, junctions and other names are left alone, and nothing is
    followed out of the directory (shutil.rmtree removes links, never their
    targets). A directory that holds a live account file (_live_dir_names)
    is kept, and only its ``*.tmp-*`` files older than
    SWEEP_TEMP_MAX_AGE_SECONDS are deleted; every other such directory is
    deleted with its contents, unless a live file's path could not be
    resolved: then no directory is deleted (one WARNING with the count).
    Never raises OSError.

    Args:
        accounts_dir: <data_dir>/accounts/.
        live_paths: db_path of every live account row.
        now: Current Unix time.

    Returns:
        What was deleted.
    """
    try:
        info = os.lstat(accounts_dir)
    except FileNotFoundError:
        return SweepResult()
    except OSError as e:
        logger.warning(
            f"Startup sweep skipped: the accounts directory cannot be read ({type(e).__name__})"
        )
        return SweepResult(failed=1, skipped=True)
    if not _is_plain(info, stat.S_ISDIR):
        logger.warning(
            "Startup sweep skipped: the accounts directory is a link or not a directory"
        )
        return SweepResult(skipped=True)
    live_names, unresolved = _live_dir_names(accounts_dir, live_paths)
    if unresolved:
        logger.warning(
            f"Startup sweep: {unresolved} live account file path(s) could not be resolved; "
            f"no account directory was deleted"
        )
    directories = temp_files = failed = 0
    try:
        with os.scandir(accounts_dir) as entries:
            for entry in entries:
                if not _ACCOUNT_DIR_PATTERN.fullmatch(entry.name):
                    continue
                try:
                    if not _is_plain(entry.stat(follow_symlinks=False), stat.S_ISDIR):
                        continue
                    if entry.name in live_names:
                        deleted, not_deleted = _sweep_temp_files(entry.path, now)
                        temp_files += deleted
                        failed += not_deleted
                        continue
                    if unresolved:
                        continue
                    shutil.rmtree(entry.path)
                except OSError as e:
                    logger.debug(
                        f"Startup sweep: could not clean up account directory {entry.name} "
                        f"({type(e).__name__})"
                    )
                    failed += 1
                else:
                    directories += 1
    except OSError as e:
        logger.warning(
            f"Startup sweep stopped: the accounts directory cannot be read ({type(e).__name__})"
        )
        failed += 1
    return SweepResult(directories=directories, temp_files=temp_files, failed=failed)


def _audit_target(account_id: int) -> str:
    """
    Args:
        account_id: Row id.

    Returns:
        The audit target label.
    """
    return f"account:{account_id}"


class AccountRegistry:
    """Account rows, their sync with the AccountManager, and the selection policy."""

    def __init__(
        self,
        store: PlatformStore,
        manager: AccountManager,
        clock: Callable[[], float],
        records: List[AccountRecord],
        usage_rows: List[Tuple[str, str, int, float]],
    ) -> None:
        """
        Use AccountRegistry.create() instead.

        Args:
            store: Open platform store.
            manager: The account pool.
            clock: Time source.
            records: Live (not removed) rows.
            usage_rows: (pool id, period, member id, credits) from account_usage.
        """
        self._store = store
        self.manager = manager
        self._clock = clock
        self._accounts_dir = store.db_path.parent / ACCOUNTS_DIR_NAME
        self._records: Dict[int, AccountRecord] = {r.id: r for r in records}
        self._by_pool: Dict[str, int] = {r.pool_id: r.id for r in records}
        # Pool ids being added: not selectable until their row is written
        self._pending: Set[str] = set()
        # (pool id, period) -> member id -> credits
        self._usage: Dict[Tuple[str, str], Dict[int, float]] = {}
        # (pool id, period) -> credits used by members other than the owner
        self._shared: Dict[Tuple[str, str], float] = {}
        owners = {r.pool_id: r.owner_member_id for r in records}
        for pool_id, period, member_id, credits in usage_rows:
            self._add_usage(pool_id, period, member_id, credits, owners.get(pool_id))

    @classmethod
    async def create(
        cls,
        store: PlatformStore,
        manager: AccountManager,
        clock: Callable[[], float] = time.time,
    ) -> "AccountRegistry":
        """
        Load the live rows and the per-account usage.

        Args:
            store: Open platform store.
            manager: The account pool.
            clock: Time source.

        Returns:
            A registry; call sync() next.
        """

        def load(
            conn: sqlite3.Connection,
        ) -> Tuple[List[AccountRecord], List[Tuple[str, str, int, float]]]:
            records = [
                _record_from_row(row)
                for row in conn.execute(
                    f"SELECT {_COLUMNS} FROM accounts WHERE removed_at IS NULL ORDER BY id"
                )
            ]
            usage = [
                tuple(row)
                for row in conn.execute(
                    "SELECT a.pool_id, u.period, u.member_id, u.credits FROM account_usage u "
                    "JOIN accounts a ON a.id = u.account_id"
                )
            ]
            return records, usage

        records, usage = await store.run(load)
        return cls(store, manager, clock, records, usage)

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    @property
    def accounts_dir(self) -> Path:
        """
        Returns:
            <data_dir>/accounts/ (next to platform.db): the only directory the
            gateway writes token files to or deletes them from. Every other
            module takes it from here.
        """
        return self._accounts_dir

    def get(self, account_id: int) -> Optional[AccountRecord]:
        """
        Args:
            account_id: Row id.

        Returns:
            The live record, or None (unknown or removed).
        """
        return self._records.get(account_id)

    def by_pool_id(self, pool_id: str) -> Optional[AccountRecord]:
        """
        Args:
            pool_id: AccountManager account id.

        Returns:
            The live record, or None.
        """
        record_id = self._by_pool.get(pool_id)
        return self._records.get(record_id) if record_id is not None else None

    def list_records(self) -> List[AccountRecord]:
        """
        Returns:
            Every live record, by id.
        """
        return [self._records[key] for key in sorted(self._records)]

    def owned_by(self, member_id: int) -> List[AccountRecord]:
        """
        Args:
            member_id: Member id.

        Returns:
            The member's live accounts, by id.
        """
        return [r for r in self.list_records() if r.owner_member_id == member_id]

    def reauth_prompt(self, record: AccountRecord) -> bool:
        """
        Whether the re-authorize prompt shows for an account.

        Args:
            record: The account.

        Returns:
            True when reauth_needed, or from REAUTH_PROMPT_SECONDS before reauth_due_at.
        """
        if record.reauth_needed:
            return True
        due = record.reauth_due_at
        return due is not None and self._clock() >= due - REAUTH_PROMPT_SECONDS

    def status(self, record: AccountRecord) -> str:
        """
        Args:
            record: The account.

        Returns:
            account_status() for the record and its pool account now.
        """
        return account_status(record, self.manager.get_account(record.pool_id), self._clock())

    # ------------------------------------------------------------------
    # Selection policy and usage
    # ------------------------------------------------------------------

    def is_eligible(self, account: Account) -> bool:
        """
        The pool selection policy. Synchronous and in memory: it runs inside
        the manager's _select_candidate with its lock held.

        Args:
            account: Candidate pool account.

        Returns:
            False for an account without a live record (fail closed), paused or
            needing re-authorization, at its share cap for a requester who is not
            its owner, or with overage disallowed unless the latest usage query
            confirmed that Kiro-side overage is off (no snapshot, overage on, a
            failed last query, or an unstated status all keep it out); otherwise True.
        """
        record = self.by_pool_id(account.id)
        if record is None:
            if account.id not in self._pending:
                logger.warning(f"Account {account.id} has no registry record; not selecting it")
            return False
        if record.paused or record.reauth_needed:
            return False
        if record.share_cap_credits is not None:
            ticket = current_ticket()
            requester = ticket.member_id if ticket is not None else None
            if requester is None or requester != record.owner_member_id:
                period = ticket.period if ticket is not None else period_of(self._clock())
                if self._shared.get((record.pool_id, period), 0.0) >= record.share_cap_credits:
                    return False
        if not record.overage_allowed and not _overage_confirmed_off(account):
            return False
        return True

    def _add_usage(
        self, pool_id: str, period: str, member_id: int, credits: float, owner: Optional[int]
    ) -> None:
        """
        Add credits to the in-memory per-account usage.

        Args:
            pool_id: Pool account id.
            period: Month "YYYY-MM".
            member_id: Member who made the request.
            credits: Positive credit amount.
            owner: The account's owner, or None.
        """
        per_member = self._usage.setdefault((pool_id, period), {})
        per_member[member_id] = per_member.get(member_id, 0.0) + credits
        if member_id != owner:
            key = (pool_id, period)
            self._shared[key] = self._shared.get(key, 0.0) + credits

    def apply_usage(self, pool_id: str, period: str, member_id: int, credits: float) -> None:
        """
        Record committed usage in memory (the settle step calls it after commit).

        Args:
            pool_id: Pool account that served the request.
            period: The request's month.
            member_id: Member who made the request.
            credits: Credits metered on that account.
        """
        record = self.by_pool_id(pool_id)
        if record is None or not isinstance(credits, (int, float)) or isinstance(credits, bool):
            return
        if not math.isfinite(credits) or credits <= 0:
            return
        self._add_usage(pool_id, period, member_id, float(credits), record.owner_member_id)

    def shared_credits(self, pool_id: str, period: str) -> float:
        """
        Args:
            pool_id: Pool account id.
            period: Month "YYYY-MM".

        Returns:
            Credits members other than the owner used on the account that month.
        """
        return self._shared.get((pool_id, period), 0.0)

    def owner_usage(
        self, member_id: int, period: str, member_names: Mapping[int, str]
    ) -> List[OwnerAccountUsage]:
        """
        Usage of each account a member joined, for the owner's page.

        Args:
            member_id: The owner.
            period: Month "YYYY-MM".
            member_names: Member id -> name.

        Returns:
            One entry per live account the member owns, by id.
        """
        result = []
        for record in self.owned_by(member_id):
            per_member = self._usage.get((record.pool_id, period), {})
            by_member = sorted(
                ((member_names.get(mid, f"#{mid}"), credits) for mid, credits in per_member.items()),
                key=lambda item: (-item[1], item[0]),
            )
            result.append(OwnerAccountUsage(
                account_id=record.id,
                joined_at=record.created_at,
                paused=record.paused,
                reauth_prompt=self.reauth_prompt(record),
                total_credits=math.fsum(per_member.values()),
                by_member=by_member,
            ))
        return result

    # ------------------------------------------------------------------
    # Sync with the account manager
    # ------------------------------------------------------------------

    async def sync(self) -> None:
        """
        Reconcile the manager's accounts with the registry. Never raises for
        an account that cannot be restored.

        On the first start (settings key ``accounts_imported`` absent), every
        account the manager loaded from credentials.json becomes an
        ``admin_path`` row. Afterwards the registry is the source of truth:
        manager accounts without a live row are dropped, and live rows missing
        from the manager are added back (kiro-cli SQLite entries only, Ruling
        R4); any other missing row stays ``uninitialized`` with a WARNING.
        """
        imported = await self._store.run(
            lambda conn: conn.execute(
                "SELECT value FROM settings WHERE key = ?", (_IMPORTED_SETTING,)
            ).fetchone()
            is not None
        )
        if not imported:
            await self._import_manager_accounts()
            return

        for pool_id in self.manager.account_ids():
            if pool_id not in self._by_pool:
                await self.manager.remove_account(pool_id)
                logger.info(
                    f"Ignoring the credentials.json entry for account {pool_id}: the "
                    f"platform's account registry is the source of truth (add it on the "
                    f"Accounts page to use it)"
                )

        entries = await self._store.run(
            lambda conn: dict(
                conn.execute("SELECT id, entry_json FROM accounts WHERE removed_at IS NULL")
            )
        )
        for record in self.list_records():
            if self.manager.get_account(record.pool_id) is None:
                await self._restore(record, entries.get(record.id))

    async def _import_manager_accounts(self) -> None:
        """Write one admin_path row per manager account and mark the import done."""
        now = self._clock()
        rows = []
        for pool_id in self.manager.account_ids():
            entry = _stored_entry(self.manager.get_credentials_entry(pool_id), pool_id)
            is_file = entry["type"] != "refresh_token"
            expiry = (
                await asyncio.to_thread(read_registration_expiry, Path(pool_id))
                if entry["type"] == "sqlite" else None
            )
            rows.append((pool_id, json.dumps(entry), pool_id if is_file else None, expiry))

        def write(conn: sqlite3.Connection) -> List[AccountRecord]:
            for pool_id, entry_json, db_path, expiry in rows:
                conn.execute(
                    "INSERT INTO accounts (pool_id, source, entry_json, db_path, gateway_owned, "
                    "overage_allowed, reauth_due_at, created_at) VALUES (?, ?, ?, ?, 0, 1, ?, ?)",
                    (pool_id, SOURCE_ADMIN_PATH, entry_json, db_path, expiry, now),
                )
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, '1')", (_IMPORTED_SETTING,)
            )
            record_audit(conn, now, "system", "account.import", None, {"count": len(rows)})
            return [
                _record_from_row(row)
                for row in conn.execute(
                    f"SELECT {_COLUMNS} FROM accounts WHERE removed_at IS NULL ORDER BY id"
                )
            ]

        for record in await self._store.run(write):
            self._remember(record)
        logger.info(f"Imported {len(rows)} account(s) from credentials.json into the registry")

    async def _restore(self, record: AccountRecord, entry_json: Optional[str]) -> bool:
        """
        Add a live row's account back to the manager (Ruling R4).

        Args:
            record: The row.
            entry_json: Its stored entry.

        Returns:
            True if the account is in the manager afterwards.
        """
        try:
            entry = json.loads(entry_json) if entry_json is not None else None
        except ValueError:
            entry = None
        if not isinstance(entry, dict):
            logger.warning(f"Account {record.id} has no usable stored entry; it stays uninitialized")
            return False
        if entry.get("type") != "sqlite":
            logger.warning(
                f"Account {record.id} ({entry.get('type')}) is no longer listed in "
                f"credentials.json; it stays uninitialized until it is listed again or removed"
            )
            return False
        try:
            pool_id = await self.manager.add_account(entry)
        except ValueError as e:
            logger.warning(f"Account {record.id} could not be loaded ({e}); it stays uninitialized")
            return False
        if pool_id != record.pool_id:
            await self.manager.remove_account(pool_id)
            logger.warning(
                f"Account {record.id}: its file now resolves to another path; it stays uninitialized"
            )
            return False
        return True

    def _remember(self, record: AccountRecord) -> None:
        """
        Keep a live record in memory (or forget a removed one).

        Args:
            record: The committed row.
        """
        if record.removed_at is not None:
            self._records.pop(record.id, None)
            if self._by_pool.get(record.pool_id) == record.id:
                del self._by_pool[record.pool_id]
            return
        self._records[record.id] = record
        self._by_pool[record.pool_id] = record.id

    # ------------------------------------------------------------------
    # Adding accounts
    # ------------------------------------------------------------------

    def _check_in_pool(self, resolved: str, identity: Optional[str]) -> None:
        """
        Refuse a database whose file or login is already in the pool (in memory only).

        Args:
            resolved: Candidate kiro-cli database's resolved path.
            identity: Its login identity key, or None.

        Raises:
            AccountAlreadyInPoolError: Same resolved path or same login identity.
        """
        if (
            resolved in self._by_pool
            or self.manager.get_account(resolved) is not None
            or (identity is not None and self.manager.account_with_identity(identity) is not None)
        ):
            raise AccountAlreadyInPoolError("This account is already in the pool")

    def _inspect_admin_path(self, path: str) -> Tuple[Path, str, str]:
        """
        Run add_admin_path()'s file checks, read-only. Blocking: run it in a worker thread.

        Args:
            path: The admin's database path, stripped (``~`` is expanded).

        Returns:
            (expanded path, resolved path, login identity key).

        Raises:
            PlatformInputError: For the first failed check, in add_admin_path()'s
                order, or a ``~user`` that cannot be expanded.
            OSError: If the path cannot be checked.
            sqlite3.Error: If SQLite cannot open or read the database.
        """
        try:
            db_path = Path(path).expanduser()
        except RuntimeError:
            # An unknown user in "~user", or no home directory to expand "~" with
            raise PlatformInputError("Cannot expand ~user in the path") from None
        if not db_path.is_file():
            raise PlatformInputError("Database file not found")
        if not _has_auth_kv_table(db_path):
            raise PlatformInputError("This file is not a kiro-cli database (no auth_kv table)")
        identity = _identity_key_for_path(db_path, "sqlite")
        if identity is None:
            raise PlatformInputError("This database holds no login; log in with kiro-cli first")
        if _is_inside(db_path, self._accounts_dir):
            raise PlatformInputError(
                "This file is in the gateway's own accounts directory and cannot be added by path"
            )
        return db_path, str(db_path.resolve()), identity

    def _inspect_gateway_db(self, db_path: Path) -> Tuple[str, str]:
        """
        Run add_gateway_account()'s file checks, read-only. Blocking: run it in a worker thread.

        Args:
            db_path: The written kiro-cli database.

        Returns:
            (resolved path, login identity key).

        Raises:
            PlatformInputError: The file is outside <data_dir>/accounts/, missing,
                or holds no login.
            OSError: If the path cannot be checked.
            sqlite3.Error: If SQLite cannot open or read the database.
        """
        if not _is_inside(db_path, self._accounts_dir) or not db_path.is_file():
            raise PlatformInputError(
                "Gateway account files must be in the gateway's accounts directory"
            )
        identity = _identity_key_for_path(db_path, "sqlite") if _has_auth_kv_table(db_path) else None
        if identity is None:
            raise PlatformInputError("The written account database holds no login")
        return str(db_path.resolve()), identity

    async def add_admin_path(self, path: str, *, name: Optional[str], actor: str) -> AccountRecord:
        """
        Add an existing kiro-cli database by path (it is used in place, never copied).

        Checks, in order: the file exists; it is a SQLite database with an
        auth_kv table and a token row; it is not inside <data_dir>/accounts/;
        it is not already in the pool (same resolved path or same login). The
        file checks run in a worker thread, off the event loop.

        Args:
            path: Database path on the gateway host.
            name: Label, or None.
            actor: Audit actor.

        Returns:
            The new record (uninitialized if initialization failed).

        Raises:
            PlatformInputError: For the first failed check, an invalid name, a
                ``~user`` that cannot be expanded, or a file that cannot be read.
        """
        if not isinstance(path, str) or not path.strip() or len(path) > MAX_PATH_LENGTH:
            raise PlatformInputError(f"Enter a database file path (at most {MAX_PATH_LENGTH} characters)")
        label = validate_account_name(name)
        try:
            db_path, resolved, identity = await asyncio.to_thread(
                self._inspect_admin_path, path.strip()
            )
        except (OSError, sqlite3.Error) as e:
            raise _unreadable(e) from None
        self._check_in_pool(resolved, identity)
        reauth_due_at = await asyncio.to_thread(read_registration_expiry, db_path)
        return await self._add(
            db_path, source=SOURCE_ADMIN_PATH, owner_member_id=None, name=label,
            reauth_due_at=reauth_due_at, actor=actor,
        )

    async def add_gateway_account(
        self,
        db_path: Path,
        *,
        source: str,
        owner_member_id: Optional[int],
        name: Optional[str],
        reauth_due_at: Optional[float],
        actor: str,
        claim: Optional[Callable[[sqlite3.Connection, float], bool]] = None,
    ) -> AccountRecord:
        """
        Add a database the gateway wrote under <data_dir>/accounts/ (device login).

        Args:
            db_path: The written kiro-cli database.
            source: "admin_login" or "owner_login".
            owner_member_id: Owning member (required for owner_login).
            name: Label, or None.
            reauth_due_at: Registration expiry, or None.
            actor: Audit actor.
            claim: Runs inside the row's transaction with the connection and
                the current time, for example to use an owner's invite; False
                refuses the add. Whatever it wrote commits only with the row.

        Returns:
            The new record (uninitialized if initialization failed).

        Raises:
            asyncio.CancelledError: When cancelled. A cancellation during the
                file check is raised once the check's thread has ended, so the
                file is closed when the caller deletes it.
            AccountAlreadyInPoolError: The account or its login is already in the pool.
            OwnerMissingError: An owner login without its member, or with a
                member that does not exist.
            InviteUsedError: The claim returned False.
            PlatformInputError: For a bad source, a file outside
                <data_dir>/accounts/, unreadable or without a login, or another
                invalid argument.
        """
        if source not in _GATEWAY_SOURCES:
            raise PlatformInputError("Gateway accounts come from an admin or owner login")
        if source == SOURCE_OWNER_LOGIN and owner_member_id is None:
            raise OwnerMissingError("An owner login needs its member")
        if reauth_due_at is not None and not (
            isinstance(reauth_due_at, (int, float)) and math.isfinite(reauth_due_at)
        ):
            raise PlatformInputError("Re-authorization time must be a finite number")
        label = validate_account_name(name)
        db_path = Path(db_path)
        # The check opens the database; a cancellation waits for the thread to
        # end, so the caller can delete the directory (on Windows an open file
        # cannot be deleted)
        job = asyncio.get_running_loop().run_in_executor(None, self._inspect_gateway_db, db_path)
        if await wait_done(job):
            if not job.cancelled():
                job.exception()  # Retrieved, so asyncio does not report it as unhandled
            raise asyncio.CancelledError()
        try:
            resolved, identity = job.result()
        except (OSError, sqlite3.Error) as e:
            raise _unreadable(e) from None
        self._check_in_pool(resolved, identity)
        return await self._add(
            db_path, source=source, owner_member_id=owner_member_id, name=label,
            reauth_due_at=reauth_due_at, actor=actor, claim=claim,
        )

    async def _add(
        self,
        db_path: Path,
        *,
        source: str,
        owner_member_id: Optional[int],
        name: Optional[str],
        reauth_due_at: Optional[float],
        actor: str,
        claim: Optional[Callable[[sqlite3.Connection, float], bool]] = None,
    ) -> AccountRecord:
        """
        Add a checked database to the manager, write its row, then initialize it
        and fetch its usage once.

        A removed row for the same file is reused (pool_id is unique), with
        fresh settings.

        Args:
            db_path: Checked kiro-cli database.
            source: Row source.
            owner_member_id: Owning member, or None.
            name: Validated label, or None.
            reauth_due_at: Registration expiry, or None.
            actor: Audit actor.
            claim: Runs first inside the row's transaction; False refuses the add.

        Returns:
            The committed record.

        Raises:
            AccountAlreadyInPoolError: The account or its login joined the pool meanwhile.
            OwnerMissingError: The owner does not exist.
            InviteUsedError: The claim returned False.
            asyncio.CancelledError: When cancelled. A cancellation during the
                row's transaction is raised once it has ended: a committed row
                is kept (remembered, still in the manager), an uncommitted
                one leaves the manager.
            PlatformInputError: The manager refused the entry, or the file
                cannot be resolved.
        """
        try:
            entry = {"type": "sqlite", "path": str(db_path.resolve())}
        except OSError as e:
            raise _unreadable(e) from None
        try:
            pool_id = await self.manager.add_account(entry)
        except DuplicateAccountError:
            raise AccountAlreadyInPoolError("This account is already in the pool") from None
        except ValueError as e:
            raise PlatformInputError(f"The account could not be added: {e}") from None
        self._pending.add(pool_id)
        now = self._clock()
        gateway_owned = int(source in _GATEWAY_SOURCES)
        action = "account.join" if source == SOURCE_OWNER_LOGIN else "account.add"

        def write(conn: sqlite3.Connection) -> AccountRecord:
            if claim is not None and not claim(conn, now):
                raise InviteUsedError("The invite is no longer usable")
            if owner_member_id is not None and conn.execute(
                "SELECT 1 FROM members WHERE id = ?", (owner_member_id,)
            ).fetchone() is None:
                raise OwnerMissingError("Member not found")
            # The database file is the account id (a resolved path)
            values = (
                name, source, owner_member_id, json.dumps(entry), pool_id, gateway_owned,
                reauth_due_at, now,
            )
            removed = conn.execute(
                "SELECT id FROM accounts WHERE pool_id = ? AND removed_at IS NOT NULL", (pool_id,)
            ).fetchone()
            if removed is not None:
                conn.execute(
                    "UPDATE accounts SET name = ?, source = ?, owner_member_id = ?, entry_json = ?, "
                    "db_path = ?, gateway_owned = ?, share_cap_credits = NULL, overage_allowed = 1, "
                    "paused = 0, reauth_needed = 0, reauth_due_at = ?, created_at = ?, "
                    "removed_at = NULL WHERE id = ?",
                    (*values, removed[0]),
                )
                row_id = removed[0]
            else:
                row_id = conn.execute(
                    "INSERT INTO accounts (name, source, owner_member_id, entry_json, db_path, "
                    "gateway_owned, reauth_due_at, created_at, pool_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*values, pool_id),
                ).lastrowid
            record_audit(conn, now, actor, action, _audit_target(row_id), {"source": source})
            return _record_from_row(
                conn.execute(f"SELECT {_COLUMNS} FROM accounts WHERE id = ?", (row_id,)).fetchone()
            )

        try:
            job = self._store.submit(write)
        except PlatformStoreError:
            self._pending.discard(pool_id)
            # Shielded: a cancellation while it waits for the manager lock cannot skip it
            await asyncio.shield(self.manager.remove_account(pool_id))
            raise
        # The transaction cannot be stopped once queued: a cancellation waits
        # for it, so a committed row is never dropped from memory and the
        # manager, and an uncommitted one never stays in the manager
        cancelled = await wait_done(job)
        self._pending.discard(pool_id)
        error = None if job.cancelled() else job.exception()
        if job.cancelled() or error is not None:
            # Shielded: another cancellation while it waits for the manager lock
            # raises at once but cannot skip the removal
            await asyncio.shield(self.manager.remove_account(pool_id))
            if cancelled or error is None:
                raise asyncio.CancelledError()
            raise error
        record = job.result()
        self._remember(record)
        logger.info(f"Account {record.id} added to the pool ({source})")
        if cancelled:
            raise asyncio.CancelledError()

        if not await self.manager.reinitialize_account(pool_id):
            logger.warning(f"Account {record.id} could not be initialized; it stays uninitialized")
        await self.manager.refresh_usage(pool_id)
        return self._records.get(record.id, record)

    # ------------------------------------------------------------------
    # Changing accounts
    # ------------------------------------------------------------------

    def _live(self, account_id: int, owner_member_id: Optional[int] = None) -> AccountRecord:
        """
        Args:
            account_id: Row id.
            owner_member_id: When set, the record must be owned by this member.

        Returns:
            The live record.

        Raises:
            PlatformInputError: "Account not found" (also for another member's account).
        """
        record = self._records.get(account_id)
        if record is None or (
            owner_member_id is not None and record.owner_member_id != owner_member_id
        ):
            raise PlatformInputError(_NOT_FOUND)
        return record

    async def _update(
        self,
        account_id: int,
        changes: Dict[str, Any],
        *,
        actor: str,
        action: str,
        detail: Optional[Dict[str, Any]] = None,
        owner_member_id: Optional[int] = None,
        always: bool = False,
    ) -> AccountRecord:
        """
        Change columns of a live row in one transaction with its audit row.
        Unless ``always`` is set, nothing is written (and nothing audited)
        when no value changes. With ``always`` and no changes, only the audit
        row is written.

        Args:
            account_id: Row id.
            changes: Column -> new value (may be empty).
            actor: Audit actor.
            action: Audit action.
            detail: Audit detail.
            owner_member_id: When set, the record must be owned by this member.
            always: Write and audit even when the values are unchanged.

        Returns:
            The record after the change.

        Raises:
            PlatformInputError: If the account is not found.
        """
        self._live(account_id, owner_member_id)
        now = self._clock()

        def write(conn: sqlite3.Connection) -> AccountRecord:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM accounts WHERE id = ? AND removed_at IS NULL", (account_id,)
            ).fetchone()
            if row is None:
                raise PlatformInputError(_NOT_FOUND)
            record = _record_from_row(row)
            current = {column: getattr(record, column) for column in changes}
            if not always and all(current[c] == changes[c] for c in changes):
                return record
            if changes:
                assignments = ", ".join(f"{column} = ?" for column in changes)
                values = [int(v) if isinstance(v, bool) else v for v in changes.values()]
                conn.execute(
                    f"UPDATE accounts SET {assignments} WHERE id = ?", (*values, account_id)
                )
            record_audit(conn, now, actor, action, _audit_target(account_id), detail)
            return replace(record, **changes)

        record = await self._store.run(write)
        self._remember(record)
        return record

    async def rename(self, account_id: int, name: Optional[str], *, actor: str) -> AccountRecord:
        """
        Args:
            account_id: Row id.
            name: New label, or None to clear it.
            actor: Audit actor.

        Returns:
            The updated record.

        Raises:
            PlatformInputError: Unknown account or invalid name.
        """
        label = validate_account_name(name)
        return await self._update(
            account_id, {"name": label}, actor=actor, action="account.rename", detail={"name": label}
        )

    async def set_paused(
        self, account_id: int, paused: bool, *, actor: str, owner_member_id: Optional[int] = None
    ) -> AccountRecord:
        """
        Pause or resume an account (the admin, or its owner).

        Args:
            account_id: Row id.
            paused: Target state.
            actor: Audit actor.
            owner_member_id: When set, only this member's own account may change.

        Returns:
            The updated record.

        Raises:
            PlatformInputError: Unknown account, or not owned by owner_member_id.
        """
        record = await self._update(
            account_id, {"paused": bool(paused)}, actor=actor,
            action="account.pause" if paused else "account.resume",
            owner_member_id=owner_member_id,
        )
        logger.info(f"Account {account_id} {'paused' if paused else 'resumed'} by {actor}")
        return record

    async def set_share_cap(
        self, account_id: int, credits: Optional[float], *, actor: str
    ) -> AccountRecord:
        """
        Args:
            account_id: Row id.
            credits: Monthly credits other members may use, or None for no cap.
            actor: Audit actor.

        Returns:
            The updated record.

        Raises:
            PlatformInputError: Unknown account or invalid cap.
        """
        cap = _validate_share_cap(credits)
        return await self._update(
            account_id, {"share_cap_credits": cap}, actor=actor, action="account.share_cap",
            detail={"credits": cap},
        )

    async def set_overage_allowed(self, account_id: int, allowed: bool, *, actor: str) -> AccountRecord:
        """
        Allow or disallow paid overage. Disallowing fetches a usage snapshot
        once after the commit, so the account is usable again as soon as Kiro
        confirms its overage is off.

        Args:
            account_id: Row id.
            allowed: Target state.
            actor: Audit actor.

        Returns:
            The updated record.

        Raises:
            PlatformInputError: Unknown account.
        """
        record = await self._update(
            account_id, {"overage_allowed": bool(allowed)}, actor=actor, action="account.overage",
            detail={"allowed": bool(allowed)},
        )
        if not allowed:
            await self.manager.refresh_usage(record.pool_id)
        return record

    async def refresh_disallowed_overage_usage(self) -> int:
        """
        Query usage once for every initialized account with overage disallowed (Ruling R39).

        Called at startup after the accounts are initialized. ``usage_query_failed``
        is not saved in state.json, so after a restart an old "off" snapshot
        would otherwise keep such an account selectable until the first poll.
        A failed query sets the flag and keeps the account out. Queries run one
        at a time with the usage poller's random pause between two of them;
        refresh_usage holds the manager lock only around its own reads and
        writes, never during the query. An httpx, ValueError or RuntimeError
        escaping refresh_usage counts as a failed query (WARNING) instead of
        stopping startup; it is recorded only for the Account object queried.
        Because startup waits for this, one INFO line first gives the number of
        accounts and the longest it can take.

        Returns:
            Number of accounts queried.
        """
        targets: List[Tuple[AccountRecord, Account]] = []
        for record in self.list_records():
            if record.overage_allowed:
                continue
            account = self.manager.get_account(record.pool_id)
            if account is not None and account.auth_manager is not None:
                targets.append((record, account))
        if not targets:
            return 0
        logger.info(
            STARTUP_REFRESH_MESSAGE.format(
                count=len(targets), seconds=_startup_refresh_bound(len(targets))
            )
        )
        for index, (record, account) in enumerate(targets):
            if index:
                await asyncio.sleep(_usage_poll_account_pause())
            try:
                await self.manager.refresh_usage(record.pool_id)
            except _STARTUP_USAGE_ERRORS as exc:
                logger.warning(
                    f"Usage query failed for account {record.pool_id} at startup "
                    f"({type(exc).__name__}); it stays out while overage is disallowed"
                )
                await self.manager.mark_usage_query_failed(account)
        logger.info(f"Refreshed usage of {len(targets)} account(s) with overage disallowed")
        return len(targets)

    async def mark_reauth_needed(self, pool_id: str) -> None:
        """
        Flag an account whose login was rejected (invalid_grant); it is skipped
        until it is re-authorized or re-checked.

        Args:
            pool_id: Pool account id.
        """
        record = self.by_pool_id(pool_id)
        if record is None or record.reauth_needed:
            return
        await self._update(
            record.id, {"reauth_needed": True}, actor="system", action="account.reauth_needed"
        )
        logger.warning(f"Account {record.id} needs re-authorization: its login was rejected")

    async def recheck(self, account_id: int, *, actor: str) -> AccountRecord:
        """
        Initialize an account again (e.g. after the admin logged in with kiro-cli).

        On success the reauth flag is cleared and the registration expiry is
        read again from the file. Every re-check is audited (account.recheck
        with ok), through _update.

        Args:
            account_id: Row id.
            actor: Audit actor.

        Returns:
            The record after the check.

        Raises:
            PlatformInputError: Unknown account, or one removed during the check
                (its account is then taken out of the manager again).
        """
        record = self._live(account_id)
        ok = await self._ensure_in_manager(record) and await self.manager.reinitialize_account(
            record.pool_id
        )
        changes: Dict[str, Any] = {}
        if ok:
            changes["reauth_needed"] = False
            expiry = (
                await asyncio.to_thread(read_registration_expiry, Path(record.db_path))
                if record.db_path else None
            )
            if expiry is not None:
                changes["reauth_due_at"] = expiry
        try:
            updated = await self._update(
                account_id, changes, actor=actor, action="account.recheck", detail={"ok": ok},
                always=True,
            )
        except PlatformInputError:
            # Removed during the check: a restore may have put it back meanwhile
            await self._drop_if_removed(record)
            raise
        logger.info(f"Account {account_id} re-check {'succeeded' if ok else 'failed'}")
        return updated

    async def replace_gateway_tokens(
        self, account_id: int, *, reauth_due_at: Optional[float], actor: str
    ) -> AccountRecord:
        """
        Finish a re-authorization: the token file was replaced in place.

        Clears the reauth flag, stores the new registration expiry and
        initializes the account again.

        Args:
            account_id: Row id of a gateway-owned account.
            reauth_due_at: New registration expiry, or None.
            actor: Audit actor.

        Returns:
            The updated record.

        Raises:
            PlatformInputError: Unknown or not gateway-owned account.
        """
        if not self._live(account_id).gateway_owned:
            raise PlatformInputError("Only accounts the gateway logged in can be re-authorized here")
        record = await self._update(
            account_id, {"reauth_needed": False, "reauth_due_at": reauth_due_at},
            actor=actor, action="account.reauth", always=True,
        )
        if await self._ensure_in_manager(record) and not await self.manager.reinitialize_account(
            record.pool_id
        ):
            logger.warning(f"Account {account_id} could not be initialized after re-authorization")
        return record

    async def _ensure_in_manager(self, record: AccountRecord) -> bool:
        """
        Args:
            record: A live record.

        Returns:
            True if its account is in the manager (adding it back when possible).
            False when it cannot be restored, or when the row was removed while
            it was being restored (the restored account is taken out again).
        """
        if self.manager.get_account(record.pool_id) is not None:
            return True
        entry_json = await self._store.run(
            lambda conn: (conn.execute(
                "SELECT entry_json FROM accounts WHERE id = ?", (record.id,)
            ).fetchone() or (None,))[0]
        )
        if not await self._restore(record, entry_json):
            return False
        return not await self._drop_if_removed(record)

    async def _drop_if_removed(self, record: AccountRecord) -> bool:
        """
        Take an account out of the manager when no live row holds it any more.

        A restore (recheck, re-authorization) can add an account back to the
        manager while remove() runs; this undoes that. An account being added
        (pending, its row not written yet) is left alone.

        Args:
            record: The account's record, as read before the await.

        Returns:
            True if no live row holds the account (it is not in the manager now).
        """
        if self.by_pool_id(record.pool_id) is not None or record.pool_id in self._pending:
            return False
        if await self.manager.remove_account(record.pool_id):
            logger.info(
                f"Account {record.id} was removed while it was being restored; "
                f"took it out of the pool again"
            )
        return True

    # ------------------------------------------------------------------
    # Removing accounts
    # ------------------------------------------------------------------

    async def remove(
        self, account_id: int, *, actor: str, owner_member_id: Optional[int] = None
    ) -> None:
        """
        Remove an account: from the manager first, then mark the row removed,
        then from the manager again (a concurrent restore may have re-added it).

        Requests already using the account finish normally. For a
        gateway-owned account the token file (and its -wal/-shm files and
        empty directory) under <data_dir>/accounts/ is deleted; nothing
        outside that directory is ever deleted. A file that cannot be
        deleted is logged and left for the startup sweep; the removal stands.

        Args:
            account_id: Row id.
            actor: Audit actor.
            owner_member_id: When set, the owner leaves: the account must be theirs
                (audited as account.leave).

        Raises:
            PlatformInputError: Unknown account, or not owned by owner_member_id.
        """
        record = self._live(account_id, owner_member_id)
        await self.manager.remove_account(record.pool_id)
        now = self._clock()
        action = "account.leave" if owner_member_id is not None else "account.remove"

        def write(conn: sqlite3.Connection) -> AccountRecord:
            conn.execute(
                "UPDATE accounts SET removed_at = ? WHERE id = ? AND removed_at IS NULL",
                (now, account_id),
            )
            record_audit(conn, now, actor, action, _audit_target(account_id))
            return replace(record, removed_at=now)

        self._remember(await self._store.run(write))
        # A restore that ran during the write may have put the account back
        await self._drop_if_removed(record)
        if record.gateway_owned and record.db_path:
            self.delete_gateway_files(Path(record.db_path), account_id=account_id)
        logger.info(f"Account {account_id} removed from the pool by {actor}")

    def in_accounts_dir(self, path: Path) -> bool:
        """
        Args:
            path: Candidate file or directory.

        Returns:
            True if the path resolves strictly inside <data_dir>/accounts/,
            the only place the gateway writes or deletes token files.
        """
        return _is_inside(Path(path), self._accounts_dir)

    def delete_gateway_files(self, db_path: Path, *, account_id: int) -> None:
        """
        Delete a gateway-owned token database, its -wal/-shm files and its
        directory once empty, but only paths that resolve inside
        <data_dir>/accounts/ (a symlink pointing elsewhere is never followed).

        Never raises for a filesystem error: each file is tried on its own, and
        one WARNING naming only the account id says that something is left;
        the startup sweep deletes it later.

        Used by remove(), and by a re-authorization whose write finished after
        its account was removed.

        Args:
            db_path: The account's database file.
            account_id: The account's row id (the only detail logged).
        """
        left = 0
        for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            try:
                if not (candidate.exists() or candidate.is_symlink()):
                    continue
                if not _is_inside(candidate, self._accounts_dir):
                    logger.warning(
                        f"Not deleting a token file of account {account_id}: it is outside "
                        f"the gateway's accounts directory"
                    )
                    continue
                candidate.unlink()
            except (OSError, RuntimeError):
                # RuntimeError: Path.resolve() on a symlink loop (Python < 3.13)
                left += 1
        directory = db_path.parent
        try:
            if (
                not directory.is_symlink()
                and _is_inside(directory, self._accounts_dir)
                and directory.is_dir()
                and not any(directory.iterdir())
            ):
                directory.rmdir()
        except (OSError, RuntimeError):
            left += 1
        if left:
            logger.warning(
                f"Could not delete every token file of account {account_id}; "
                f"the startup sweep deletes what is left"
            )

    async def sweep_accounts_dir(self) -> SweepResult:
        """
        Startup sweep of <data_dir>/accounts/, in a worker thread.

        Deletes every account directory (32 hex characters) that no live row
        references: what a removal could not delete and what an interrupted
        device login wrote. In the directories live rows reference, only
        ``*.tmp-*`` files older than an hour are deleted. Symlinks are never
        followed and nothing outside the accounts directory is touched. Call it
        after sync() and before serving, when no device login can be writing.
        Logs one INFO line with the counts, or only a WARNING when the accounts
        directory is a link, not a directory or unreadable.

        Returns:
            What was deleted.
        """
        # Every live row with a file protects its directory (gateway-owned or
        # not), so the sweep can never delete a pool account's database
        live_paths = [record.db_path for record in self.list_records() if record.db_path]
        result = await asyncio.to_thread(
            _sweep_accounts_dir, self._accounts_dir, live_paths, self._clock()
        )
        if result.skipped:
            return result
        logger.info(
            f"Startup sweep of the accounts directory: deleted {result.directories} "
            f"unreferenced account director{'y' if result.directories == 1 else 'ies'} and "
            f"{result.temp_files} stale temporary file(s); {result.failed} could not be deleted"
        )
        return result
