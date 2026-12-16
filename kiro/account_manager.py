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
Unified Account System for Kiro Gateway.

Manages multiple Kiro accounts with intelligent failover, sticky behavior,
and circuit breaker pattern for reliability.

Key features:
- Lazy initialization (only first working account at startup)
- Sticky behavior (prefer successful account)
- Circuit breaker with exponential backoff
- Probabilistic retry for "dead" accounts
- TTL-based model cache refresh (only when using account)
- Atomic state persistence
"""

import asyncio
import hashlib
import itertools
import json
import math
import os
import random
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

import httpx
from loguru import logger

from kiro.auth import SQLITE_TOKEN_KEYS, KiroAuthManager
from kiro.cache import ModelInfoCache
from kiro.model_resolver import ModelResolver, normalize_model_name
from kiro.config import (
    HIDDEN_MODELS,
    MODEL_ALIASES,
    HIDDEN_FROM_LIST,
    ACCOUNT_RECOVERY_TIMEOUT,
    ACCOUNT_MAX_BACKOFF_MULTIPLIER,
    ACCOUNT_PROBABILISTIC_RETRY_CHANCE,
    ACCOUNT_CACHE_TTL,
    ACCOUNT_QUOTA_PROBE_INTERVAL,
    ACCOUNT_QUOTA_RESET_GRACE,
    ACCOUNT_USAGE_POLL_INTERVAL,
    ACCOUNT_USAGE_POLL_JITTER,
    ACCOUNT_SESSION_TTL,
    STATE_SAVE_INTERVAL_SECONDS,
    FALLBACK_MODELS,
    DEFAULT_MAX_INPUT_TOKENS,
)
from kiro.utils import get_kiro_headers
from kiro.account_errors import ErrorType, oidc_error_code
from kiro.http_client import KiroHttpClient
from kiro.usage_limits import UsageLimitsError, UsageSnapshot, fetch_usage_limits
from kiro.kiro_errors import format_duration as _format_duration
from kiro.network_errors import describe_exception
from kiro import config as kiro_config
from kiro.account_scheduling import utilization as _utilization
from kiro.platform.store import wait_done


# Account scheduling modes (ACCOUNT_SCHEDULING)
SCHEDULING_STICKY = "sticky"
SCHEDULING_BALANCED = "balanced"

# Upper bound on remembered conversation -> account bindings (balanced mode)
_MAX_SESSION_BINDINGS = 10000

# Keys an entry passed to AccountManager.add_account() may carry
_RUNTIME_ENTRY_KEYS = frozenset({"type", "path", "profile_arn", "region", "api_region"})
_RUNTIME_ENTRY_OPTIONAL_KEYS = ("profile_arn", "region", "api_region")

# Quota states. Independent of the circuit breaker (failures/last_failure_time).
QUOTA_HEALTHY = "healthy"
QUOTA_EXHAUSTED = "exhausted"  # Monthly cap reached, parked until quota_until
QUOTA_BLOCKED = "blocked"  # Quota error, cap not confirmed; probed once per interval
_QUOTA_STATES = (QUOTA_HEALTHY, QUOTA_EXHAUSTED, QUOTA_BLOCKED)

# A reset time further ahead than this is treated as unknown (e.g. milliseconds)
_MAX_RESET_HORIZON_SECONDS = 45 * 86400

# Random delay in seconds before the first poller pass after startup
_USAGE_POLL_FIRST_DELAY_RANGE = (60.0, 300.0)

# Random pause in seconds between per-account usage queries in one poller pass
_USAGE_POLL_ACCOUNT_PAUSE_RANGE = (8.0, 20.0)


def _usage_poll_spread() -> float:
    """
    Get the random spread applied to each poll interval.

    Returns:
        ACCOUNT_USAGE_POLL_JITTER, capped at half of ACCOUNT_USAGE_POLL_INTERVAL
    """
    return min(float(ACCOUNT_USAGE_POLL_JITTER), ACCOUNT_USAGE_POLL_INTERVAL / 2)


def _usage_poll_first_delay() -> float:
    """
    Get a random delay before the first poller pass.

    Returns:
        Seconds within _USAGE_POLL_FIRST_DELAY_RANGE
    """
    return random.uniform(*_USAGE_POLL_FIRST_DELAY_RANGE)


def _usage_poll_account_pause() -> float:
    """
    Get a random pause between two account queries in one poller pass.

    Returns:
        Seconds within _USAGE_POLL_ACCOUNT_PAUSE_RANGE
    """
    return random.uniform(*_USAGE_POLL_ACCOUNT_PAUSE_RANGE)


def _usage_poll_interval_delay() -> float:
    """
    Get a random delay until the next poller pass.

    Returns:
        ACCOUNT_USAGE_POLL_INTERVAL plus or minus up to _usage_poll_spread() seconds
    """
    spread = _usage_poll_spread()
    return ACCOUNT_USAGE_POLL_INTERVAL + random.uniform(-spread, spread)


def _is_parkable(snapshot: Optional[UsageSnapshot], now: float) -> bool:
    """
    Check whether a usage snapshot justifies parking an account until its reset.
    
    Args:
        snapshot: Usage snapshot, or None if the query failed
        now: Current timestamp
    
    Returns:
        True if the snapshot is exhausted and its reset time is in
        (now, now + _MAX_RESET_HORIZON_SECONDS]
    """
    if snapshot is None or not snapshot.is_exhausted:
        return False
    reset_at = snapshot.next_reset_at
    return reset_at is not None and now < reset_at <= now + _MAX_RESET_HORIZON_SECONDS


def _open_readonly(path: Path) -> sqlite3.Connection:
    """
    Open a SQLite database read-only.

    The database is opened through a ``mode=ro`` URI of its resolved path, so
    a missing file is never created and nothing can be written.

    Args:
        path: Database file.

    Returns:
        An open connection; the caller closes it.

    Raises:
        sqlite3.Error: If SQLite cannot open the file.
        OSError: If the path cannot be resolved.
        ValueError: If the path cannot be expressed as a file URI.
    """
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def _unreadable_reason(error: Union[OSError, sqlite3.Error]) -> str:
    """
    Describe why a credentials file could not be read, without its path.

    Args:
        error: The OSError, or the sqlite3.Error SQLite raised opening or reading it.

    Returns:
        The OS error text (e.g. "Permission denied"), SQLite's message, or the
        error's type name when neither is set.
    """
    if isinstance(error, OSError):
        return error.strerror or type(error).__name__
    return str(error) or type(error).__name__


def _hash_identity(identity: str) -> str:
    """
    Hash a login identity into the short key used for de-duplication and logs.
    
    Args:
        identity: Raw identity string (the login's refresh token)
    
    Returns:
        First 12 hex characters of the identity's sha256
    """
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


def _read_sqlite_refresh_token(path: Path) -> Optional[str]:
    """
    Read the login's refresh token from a kiro-cli database, read-only.
    
    Rows are checked in SQLITE_TOKEN_KEYS priority order; the first row whose
    JSON value has a non-empty string refresh_token wins. The database is
    opened with _open_readonly(), so a missing file is never created and nothing is written.
    
    Args:
        path: Path to the kiro-cli sqlite database
    
    Returns:
        The refresh token, or None if it cannot be read
    """
    try:
        conn = _open_readonly(path)
    except (sqlite3.Error, OSError):
        return None
    try:
        rows = []
        for key in SQLITE_TOKEN_KEYS:
            row = conn.execute("SELECT value FROM auth_kv WHERE key = ?", (key,)).fetchone()
            if row:
                rows.append(row[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    
    for value in rows:
        if not isinstance(value, (str, bytes)):
            continue
        try:
            token_data = json.loads(value)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(token_data, dict):
            continue
        refresh_token = token_data.get("refresh_token")
        if isinstance(refresh_token, str) and refresh_token:
            return refresh_token
    return None


def _read_json_refresh_token(path: Path) -> Optional[str]:
    """
    Read the login's refresh token from a JSON credentials file.
    
    Args:
        path: Path to the JSON credentials file
    
    Returns:
        The top-level refreshToken, or None if it cannot be read
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    refresh_token = data.get("refreshToken")
    return refresh_token if isinstance(refresh_token, str) and refresh_token else None


def _identity_key_for_path(path: Path, cred_type: str) -> Optional[str]:
    """
    Get the identity key of a credentials file, to spot two entries for one login.
    
    The key comes from the per-login refresh token. Device-registration client
    IDs are not used: one registration can be reused by different logins.
    
    Args:
        path: Path to the credentials file
        cred_type: "sqlite" or "json"
    
    Returns:
        12-char sha256 prefix of the refresh token, or None when it cannot be read
    """
    if cred_type == "sqlite":
        identity = _read_sqlite_refresh_token(Path(path))
    elif cred_type == "json":
        identity = _read_json_refresh_token(Path(path))
    else:
        identity = None
    return _hash_identity(identity) if identity else None


class DuplicateAccountError(ValueError):
    """Raised by add_account() when the account or its login is already in the pool."""


def _refresh_token_account_id(token: str) -> str:
    """
    Get the account ID of a refresh_token credentials entry.

    Args:
        token: The entry's refresh token.

    Returns:
        "refresh_token_" plus the first 16 hex characters of the token's sha256
        (deterministic across restarts, unlike hash()).
    """
    return f"refresh_token_{hashlib.sha256(token.encode()).hexdigest()[:16]}"


def _has_auth_kv_table(path: Path) -> bool:
    """
    Check, read-only, whether a file is a SQLite database with an auth_kv table.

    Args:
        path: Candidate kiro-cli database (callers check that it is a file first).

    Returns:
        True if the file has an auth_kv table; False if it is not a SQLite
        database (or its path cannot be a file URI) or has no such table.

    Raises:
        sqlite3.OperationalError: If SQLite cannot open or read the file (for
            example it is locked, unreadable or gone), so callers report it like
            an OSError instead of as "not a kiro-cli database".
        OSError: If the path cannot be resolved.
    """
    try:
        conn = _open_readonly(path)
    except ValueError:
        return False
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='auth_kv'"
        ).fetchone()
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        # "file is not a database" and other non-database content
        return False
    finally:
        conn.close()
    return row is not None


def _inspect_runtime_db(path: str) -> Tuple[str, Optional[str]]:
    """
    Run add_account()'s file checks, read-only. Blocking: run it in a worker thread.

    Args:
        path: The entry's database path (``~`` is expanded).

    Returns:
        (account ID: the resolved path, login identity key or None).

    Raises:
        ValueError: If the file is missing or has no auth_kv table.
        OSError: If the path cannot be checked (e.g. an unreadable directory).
        sqlite3.Error: If SQLite cannot open or read the database.
    """
    db_path = Path(path).expanduser()
    if not db_path.is_file():
        raise ValueError(f"Credentials file not found: {path}")
    if not _has_auth_kv_table(db_path):
        raise ValueError(f"Not a kiro-cli database (no auth_kv table): {path}")
    return str(db_path.resolve()), _identity_key_for_path(db_path, "sqlite")


def _entry_is_for_account(entry: Dict[str, Any], account_id: str) -> bool:
    """
    Check whether a credentials entry describes exactly one account.

    Folder entries never match, because they may serve other files.

    Args:
        entry: credentials.json entry
        account_id: Account ID

    Returns:
        True for the account's own file or refresh_token entry
    """
    if entry.get("type") == "refresh_token":
        token = entry.get("refresh_token")
        return isinstance(token, str) and _refresh_token_account_id(token) == account_id
    path = entry.get("path")
    if not isinstance(path, str) or not path:
        return False
    try:
        expanded = Path(path).expanduser()
        return not expanded.is_dir() and str(expanded.resolve()) == account_id
    except OSError as e:
        # An unreadable path cannot be confirmed as this account's entry
        logger.debug(f"Credentials entry {path} could not be checked: {e}")
        return False


def _load_credits(value: object) -> float:
    """
    Validate a metered_credits value read from state.json.

    Args:
        value: Raw value

    Returns:
        A finite, non-negative float; 0.0 for anything else
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else 0.0


def _load_sessions(value: object, account_ids: Set[str], now: float) -> Dict[str, Tuple[str, float]]:
    """
    Validate the session bindings read from state.json.

    Drops malformed entries, unknown accounts and bindings older than
    ACCOUNT_SESSION_TTL, and keeps at most _MAX_SESSION_BINDINGS (newest first).

    Args:
        value: Raw ``sessions`` object
        account_ids: Configured account IDs
        now: Current timestamp

    Returns:
        Session key -> (account id, last used)
    """
    if not isinstance(value, dict):
        return {}
    sessions: Dict[str, Tuple[str, float]] = {}
    for key, entry in value.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        account_id = entry.get("account")
        last_used = _load_timestamp(entry.get("last_used"))
        if account_id in account_ids and now - last_used < ACCOUNT_SESSION_TTL:
            sessions[key] = (account_id, last_used)
    newest = sorted(sessions.items(), key=lambda item: item[1][1], reverse=True)
    return dict(newest[:_MAX_SESSION_BINDINGS])


def _load_quota_state(value: object) -> str:
    """
    Validate a quota_state value read from state.json.
    
    Args:
        value: Raw value from state.json
    
    Returns:
        The value if it is a known quota state, else QUOTA_HEALTHY
    """
    if isinstance(value, str) and value in _QUOTA_STATES:
        return value
    return QUOTA_HEALTHY


def _load_timestamp(value: object) -> float:
    """
    Validate an epoch timestamp read from state.json.
    
    Args:
        value: Raw value from state.json
    
    Returns:
        The value as float if it is a finite non-negative number (bool rejected), else 0.0
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        number = float(value)
    except OverflowError:
        # JSON integers can exceed the float range
        return 0.0
    if not math.isfinite(number) or number < 0:
        return 0.0
    return number


def _format_utc(timestamp: float) -> Optional[str]:
    """
    Format an epoch timestamp as "YYYY-MM-DD HH:MM UTC".
    
    Args:
        timestamp: Epoch seconds
    
    Returns:
        Formatted string, or None if the timestamp is out of range
    """
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (OverflowError, OSError, ValueError):
        return None


@dataclass
class AccountStats:
    """
    Statistics for account usage.
    
    Tracks request counts for monitoring and future web UI.
    """
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0


@dataclass
class Account:
    """
    Complete account entity with all dependencies.
    
    Represents a single Kiro account with its authentication,
    model cache, resolver, and runtime state.
    
    Attributes:
        id: Unique identifier (path to credentials file)
        auth_manager: Authentication manager (lazy initialized)
        model_cache: Model metadata cache (lazy initialized)
        model_resolver: Model resolver (lazy initialized)
        failures: Consecutive failure count (for Circuit Breaker)
        last_failure_time: Timestamp of last failure
        models_cached_at: Timestamp of last model cache update
        stats: Usage statistics
        quota_state: QUOTA_HEALTHY, QUOTA_EXHAUSTED or QUOTA_BLOCKED
        quota_until: End of the exhausted park (reset time + grace)
        last_probe_at: Timestamp of the last probe or quota failure (blocked state)
        usage_snapshot: Last known usage limits snapshot
        metered_credits: Credits metered from responses since usage_snapshot was taken
        probe_in_flight: A probe request is running (runtime only, not persisted)
        usage_query_failed: The last getUsageLimits query failed, so usage_snapshot
            may be stale (runtime only, not persisted; cleared when a snapshot is applied)
    """
    id: str
    auth_manager: Optional[KiroAuthManager] = None
    model_cache: Optional[ModelInfoCache] = None
    model_resolver: Optional[ModelResolver] = None
    failures: int = 0
    last_failure_time: float = 0.0
    models_cached_at: float = 0.0
    stats: AccountStats = field(default_factory=AccountStats)
    quota_state: str = QUOTA_HEALTHY
    quota_until: float = 0.0
    last_probe_at: float = 0.0
    usage_snapshot: Optional[UsageSnapshot] = None
    metered_credits: float = 0.0
    probe_in_flight: bool = False
    usage_query_failed: bool = False


def _auth_ready(account: Account) -> bool:
    """
    Whether an account's auth manager can be used.

    A retired auth manager (its credentials file was replaced by a new login)
    is not ready: its token calls fail, so the account must be initialized
    again from the file. Only ``retired is True`` counts, so test doubles
    whose ``retired`` is not a bool stay ready.

    Args:
        account: The account.

    Returns:
        True when the account has an auth manager that is not retired.
    """
    return account.auth_manager is not None and account.auth_manager.retired is not True


@dataclass
class ModelAccountList:
    """
    List of accounts for a specific model.
    
    Attributes:
        accounts: List of account IDs that have this model
    
    Note: next_index removed - now using global _current_account_index
    """
    accounts: List[str] = field(default_factory=list)


class AccountManager:
    """
    Manages multiple Kiro accounts with intelligent failover.
    
    Responsibilities:
    - Load credentials from credentials.json
    - Lazy initialization of accounts
    - Select next available account (Circuit Breaker + Sticky)
    - Track statistics and failures
    - Persist state to state.json
    
    Example:
        >>> manager = AccountManager("credentials.json", "state.json")
        >>> await manager.load_credentials()
        >>> await manager.load_state()
        >>> account = await manager.get_next_account("claude-opus-4.5")
        >>> await manager.report_success(account.id, "claude-opus-4.5")
    """
    
    def __init__(self, credentials_file: str, state_file: str):
        """
        Initialize AccountManager.
        
        Args:
            credentials_file: Path to credentials.json
            state_file: Path to state.json
        """
        self._credentials_file = credentials_file
        self._state_file = state_file
        self._accounts: Dict[str, Account] = {}
        self._model_to_accounts: Dict[str, ModelAccountList] = {}
        self._lock = asyncio.Lock()
        self._init_locks: Dict[str, asyncio.Lock] = {}
        self._dirty = False
        self._credentials_config: List[Dict] = []
        self._current_account_index: int = 0  # GLOBAL sticky index for all models
        # Balanced mode: session key -> (account id, last used epoch seconds)
        self._session_accounts: Dict[str, Tuple[str, float]] = {}
        # Account ID -> identity key (refresh-token hash), for runtime de-duplication
        self._identity_by_account: Dict[str, str] = {}
        # Extra eligibility rule applied by _select_candidate (team platform)
        self._selection_policy: Optional[Callable[[Account], bool]] = None
        # Called with (account id, OIDC error code) when credentials fail
        self._auth_failure_listener: Optional[Callable[[str, Optional[str]], None]] = None
    
    async def load_credentials(self) -> None:
        """
        Load credentials from credentials.json.
        
        Validates each entry and creates Account objects.
        Invalid entries are skipped with warnings.
        Folders are scanned for credential files.
        Entries for the same Kiro login as an earlier entry are skipped.
        """
        creds_path = Path(self._credentials_file).expanduser()
        
        if not creds_path.exists():
            logger.warning(f"Credentials file not found: {self._credentials_file}")
            return
        
        try:
            with open(creds_path, 'r', encoding='utf-8') as f:
                self._credentials_config = json.load(f)
        except Exception as e:
            logger.error(f"Failed to load credentials: {e}")
            return
        
        # Identity key -> account ID of the first entry with that identity
        first_by_identity: Dict[str, str] = {}
        
        # Process each credential entry
        for entry in self._credentials_config:
            cred_type = entry.get("type")
            path = entry.get("path")
            enabled = entry.get("enabled", True)
            
            if not enabled:
                continue
            
            # Validate required fields based on type
            if not cred_type:
                logger.warning(f"Invalid credential entry (missing type): {entry}")
                continue
            
            # For json/sqlite types, path is required
            if cred_type in ("json", "sqlite") and not path:
                logger.warning(f"Invalid credential entry (type={cred_type} requires path): {entry}")
                continue
            
            # For refresh_token type, refresh_token field is required
            if cred_type == "refresh_token" and not entry.get("refresh_token"):
                logger.warning(f"Invalid credential entry (type=refresh_token requires refresh_token field): {entry}")
                continue
            
            # Handle refresh_token type (no path processing needed)
            if cred_type == "refresh_token":
                # Use deterministic hash for refresh_token (hash() is not deterministic between process restarts)
                token = entry.get('refresh_token', '')
                token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
                account_id = f"refresh_token_{token_hash}"
                if self._register_account(account_id, _hash_identity(token), first_by_identity):
                    logger.debug(f"Added account: {account_id}")
                continue  # Skip path processing for refresh_token
            
            # Handle folder scanning for json/sqlite types
            expanded_path = Path(path).expanduser()
            if expanded_path.is_dir():
                logger.info(f"Scanning folder for credentials: {path}")
                for file_path in expanded_path.iterdir():
                    if not file_path.is_file():
                        continue
                    
                    # Validate file before adding as account
                    account_id = str(file_path.resolve())
                    is_valid = False
                    
                    # Try JSON validation
                    if cred_type == "json":
                        try:
                            with open(file_path, 'r', encoding='utf-8') as f:
                                data = json.load(f)
                                # Valid if has refreshToken or clientId
                                if 'refreshToken' in data or 'clientId' in data:
                                    is_valid = True
                        except Exception as e:
                            logger.warning(f"Invalid JSON credentials file {file_path.name}: {e}")
                    
                    # Try SQLite validation
                    elif cred_type == "sqlite":
                        try:
                            import sqlite3
                            conn = sqlite3.connect(str(file_path))
                            try:
                                cursor = conn.cursor()
                                # Check if auth_kv table exists
                                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='auth_kv'")
                                if cursor.fetchone():
                                    is_valid = True
                            finally:
                                # Close even when the query fails (e.g. a non-database file).
                                conn.close()
                        except Exception as e:
                            logger.warning(f"Invalid SQLite database file {file_path.name}: {e}")
                    
                    if is_valid:
                        identity_key = _identity_key_for_path(file_path, cred_type)
                        if self._register_account(account_id, identity_key, first_by_identity):
                            logger.debug(f"Added account from folder: {account_id}")
                    else:
                        logger.warning(f"Skipping invalid credentials file: {file_path.name}")
            elif expanded_path.is_file() or cred_type == "refresh_token":
                # Single file or refresh_token type
                if cred_type == "refresh_token":
                    # Use deterministic hash for refresh_token (hash() is not deterministic between process restarts)
                    token = entry.get('refresh_token', '')
                    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
                    account_id = f"refresh_token_{token_hash}"
                    identity_key = _hash_identity(token) if token else None
                else:
                    account_id = str(expanded_path.resolve())
                    identity_key = _identity_key_for_path(expanded_path, cred_type)
                if self._register_account(account_id, identity_key, first_by_identity):
                    logger.debug(f"Added account: {account_id}")
            else:
                logger.warning(f"Credential path not found: {path}")

        for account_id in self._accounts:
            self._get_init_lock(account_id)

        logger.info(f"Loaded {len(self._accounts)} account(s) from credentials")

    def _register_account(
        self,
        account_id: str,
        identity_key: Optional[str],
        first_by_identity: Dict[str, str],
    ) -> bool:
        """
        Add an account unless an earlier entry has the same login identity.
        
        The same account ID listed twice maps to one account, as before.
        An entry whose identity cannot be read (key None) is always kept.
        
        Args:
            account_id: Account ID (resolved path or refresh_token_<hash>)
            identity_key: 12-char identity hash, or None if unknown
            first_by_identity: Identity key -> account ID of its first entry (updated)
        
        Returns:
            True if the account was added, False if it was skipped as a duplicate
        """
        if identity_key is not None:
            first_id = first_by_identity.setdefault(identity_key, account_id)
            if first_id != account_id:
                logger.warning(
                    f"Skipping duplicate credentials {account_id} "
                    f"(same identity as {first_id}, id={identity_key})"
                )
                return False
            self._identity_by_account[account_id] = identity_key
        self._accounts[account_id] = Account(id=account_id)
        return True
    
    def _get_init_lock(self, account_id: str) -> asyncio.Lock:
        """
        Get the per-account lock that serializes initialization and model refresh.

        Created on demand, because accounts can be added without load_credentials().

        Args:
            account_id: Account ID

        Returns:
            The account's init lock
        """
        return self._init_locks.setdefault(account_id, asyncio.Lock())

    # ------------------------------------------------------------------
    # Runtime pool changes (team account platform)
    # ------------------------------------------------------------------

    def get_account(self, account_id: str) -> Optional[Account]:
        """
        Get an account in the pool.

        Args:
            account_id: Account ID

        Returns:
            The account, or None if it is not in the pool
        """
        return self._accounts.get(account_id)

    def account_ids(self) -> List[str]:
        """
        List the pool's account IDs in selection (config) order.

        Returns:
            Account IDs
        """
        return list(self._accounts.keys())

    def account_with_identity(self, identity_key: str) -> Optional[str]:
        """
        Find the pool account that holds a login identity.

        Args:
            identity_key: 12-char refresh-token hash (see _identity_key_for_path)

        Returns:
            The account ID, or None if no pool account has that identity
        """
        for account_id, key in self._identity_by_account.items():
            if key == identity_key:
                return account_id
        return None

    async def add_account(self, entry: Dict[str, Any]) -> str:
        """
        Add a kiro-cli SQLite account to the pool at runtime.

        The entry is kept in memory only; credentials.json is never written.
        The account starts uninitialized (lazy initialization applies). The
        file checks run in a worker thread, off the event loop.

        Args:
            entry: {"type": "sqlite", "path": <file>} plus optional
                profile_arn, region and api_region strings

        Returns:
            The account ID: the database's resolved path, as load_credentials() computes it

        Raises:
            ValueError: For any other entry shape, a missing file, a file
                without an auth_kv table, or a file that cannot be read
            DuplicateAccountError: (a ValueError) For an account already in the
                pool, or a database holding the same login (refresh token) as a
                pool account
            asyncio.CancelledError: When cancelled. A cancellation during the
                file check is raised once the check's thread has ended (nothing
                is added), so the caller can delete the file: on Windows an
                open file cannot be deleted.
        """
        if not isinstance(entry, dict):
            raise ValueError("Account entry must be an object")
        unknown = sorted(str(key) for key in entry if key not in _RUNTIME_ENTRY_KEYS)
        if unknown:
            raise ValueError(f"Unsupported account entry keys: {', '.join(unknown)}")
        if entry.get("type") != "sqlite":
            raise ValueError("Only kiro-cli SQLite accounts (type 'sqlite') can be added at runtime")
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError("Account entry needs a database file path")
        for key in _RUNTIME_ENTRY_OPTIONAL_KEYS:
            if entry.get(key) is not None and not isinstance(entry[key], str):
                raise ValueError(f"Account entry field '{key}' must be text")

        # The check opens the database off the event loop; a cancellation waits
        # for the thread to end, so the file is closed when the caller cleans up
        job = asyncio.get_running_loop().run_in_executor(None, _inspect_runtime_db, path)
        if await wait_done(job):
            if not job.cancelled():
                job.exception()  # Retrieved, so asyncio does not report it as unhandled
            raise asyncio.CancelledError()
        try:
            account_id, identity_key = job.result()
        except (OSError, sqlite3.Error) as e:
            # e.g. PermissionError from stat() on an unreadable directory, or a
            # locked or unreadable database SQLite cannot open
            raise ValueError(
                f"Credentials file cannot be read: {path} ({_unreadable_reason(e)})"
            ) from None

        async with self._lock:
            if account_id in self._accounts:
                raise DuplicateAccountError(f"Account is already in the pool: {account_id}")
            if identity_key is not None:
                other_id = self.account_with_identity(identity_key)
                if other_id is not None:
                    raise DuplicateAccountError(
                        f"Account {account_id} is the same Kiro login as {other_id} "
                        f"(id={identity_key})"
                    )
                self._identity_by_account[account_id] = identity_key
            self._accounts[account_id] = Account(id=account_id)
            self._credentials_config.append(dict(entry))
            self._get_init_lock(account_id)
            self._dirty = True
        logger.info(f"Added account {account_id} to the pool")
        return account_id

    async def remove_account(self, account_id: str) -> bool:
        """
        Remove an account from the pool at runtime.

        Requests already holding the Account object finish normally; later
        reports for its ID are no-ops. Folder entries in the credentials config
        stay, because they still serve their other files.

        Args:
            account_id: Account ID

        Returns:
            True if the account was removed, False if it was not in the pool
        """
        async with self._lock:
            if account_id not in self._accounts:
                return False
            # Everything that touches the filesystem runs before any state changes
            kept_entries = [
                entry for entry in self._credentials_config
                if not _entry_is_for_account(entry, account_id)
            ]
            ids = list(self._accounts.keys())
            current_id = ids[self._current_account_index % len(ids)]
            del self._accounts[account_id]
            for model_accounts in self._model_to_accounts.values():
                if account_id in model_accounts.accounts:
                    model_accounts.accounts = [a for a in model_accounts.accounts if a != account_id]
            for key in [k for k, (bound, _) in self._session_accounts.items() if bound == account_id]:
                del self._session_accounts[key]
            self._init_locks.pop(account_id, None)
            self._identity_by_account.pop(account_id, None)
            self._credentials_config = kept_entries
            remaining = list(self._accounts.keys())
            self._current_account_index = (
                remaining.index(current_id) if current_id in self._accounts else 0
            )
            self._dirty = True
        logger.info(f"Removed account {account_id} from the pool")
        return True

    async def refresh_usage(self, account_id: str) -> Optional[UsageSnapshot]:
        """
        Fetch one account's usage limits now and apply them like a poller pass.

        The query runs outside the lock; the result is applied under it unless
        the account left the pool or its quota state changed meanwhile.

        Args:
            account_id: Account ID

        Returns:
            The new snapshot, or None (snapshot unchanged) when the account is
            unknown or uninitialized (no auth manager, or a retired one), the
            query failed, or the result was stale
        """
        async with self._lock:
            account = self._accounts.get(account_id)
            if account is None or not _auth_ready(account):
                return None
            auth_manager = account.auth_manager
            state_before = account.quota_state

        try:
            snapshot = await fetch_usage_limits(auth_manager)
        except UsageLimitsError as e:
            logger.warning(f"Usage query failed for account {account_id}: {e}")
            async with self._lock:
                if self._accounts.get(account_id) is account:
                    account.usage_query_failed = True
            return None

        async with self._lock:
            if self._accounts.get(account_id) is not account:
                return None
            if account.quota_state != state_before:
                logger.debug(
                    f"Discarding usage result for account {account_id} "
                    f"(quota state changed from {state_before} to {account.quota_state})"
                )
                return None
            self._apply_poll_result(account, snapshot, time.time())
        return snapshot

    async def mark_usage_query_failed(self, account: Account) -> None:
        """
        Record that a usage query for an account failed outside refresh_usage().

        Sets usage_query_failed under the lock, as a failed poll does; the
        snapshot is kept. Nothing is set unless ``account`` is still the pool's
        account under its id, so a stale call for an account that was removed
        (and maybe re-added under the same id) changes nothing.

        Args:
            account: The account the failed query was for, as read before it ran
        """
        async with self._lock:
            if self._accounts.get(account.id) is account:
                account.usage_query_failed = True

    async def reinitialize_account(self, account_id: str) -> bool:
        """
        Drop an account's auth, model cache and resolver and initialize it again.

        Runs under the account's init lock; the network part of initialization
        runs without self._lock, and the identity read in a worker thread.

        Args:
            account_id: Account ID

        Returns:
            True if initialization succeeded, False otherwise (or unknown account)
        """
        account = self._accounts.get(account_id)
        if account is None:
            return False
        async with self._get_init_lock(account_id):
            if self._accounts.get(account_id) is not account:
                return False
            # The file may hold a new login now (e.g. after 'kiro-cli login')
            entry = self.get_credentials_entry(account_id)
            cred_type = entry.get("type") if entry is not None else None
            identity_key = (
                await asyncio.to_thread(_identity_key_for_path, Path(account_id), cred_type)
                if cred_type in ("sqlite", "json") else None
            )
            async with self._lock:
                account.auth_manager = None
                account.model_cache = None
                account.model_resolver = None
                account.failures = 0
                if identity_key is not None:
                    self._identity_by_account[account_id] = identity_key
                self._dirty = True
            return await self._initialize_account(account_id)

    def set_selection_policy(self, policy: Optional[Callable[[Account], bool]]) -> None:
        """
        Install an extra eligibility rule for account selection.

        The policy runs inside _select_candidate with self._lock held, so it
        must be fast, synchronous and must not take the lock. Accounts it
        rejects are skipped everywhere, including single-account mode and the
        blocked-probe fallback.

        Args:
            policy: Returns False for accounts that must not be selected, or None to clear
        """
        self._selection_policy = policy

    def set_auth_failure_listener(
        self, listener: Optional[Callable[[str, Optional[str]], None]]
    ) -> None:
        """
        Install the callback told about accounts whose credentials failed.

        Args:
            listener: Called with (account id, OIDC error code or None), or None to clear
        """
        self._auth_failure_listener = listener

    def notify_auth_failure(self, account_id: str, error_code: Optional[str]) -> None:
        """
        Tell the auth-failure listener that an account's credentials failed.

        A listener error is logged and swallowed, so reporting never breaks the caller.

        Args:
            account_id: Account ID
            error_code: OIDC error code (e.g. "invalid_grant"), or None
        """
        listener = self._auth_failure_listener
        if listener is None:
            return
        try:
            listener(account_id, error_code)
        except (RuntimeError, ValueError) as e:
            logger.warning(f"Account auth-failure listener failed for {account_id}: {e}")

    async def load_state(self) -> None:
        """
        Load runtime state from state.json.
        
        Restores model_to_accounts mapping and account runtime state.
        Creates empty state if file doesn't exist.
        """
        state_path = Path(self._state_file)
        
        if not state_path.exists():
            logger.debug("State file not found, starting with empty state")
            return
        
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                state_data = json.load(f)
            # Restore global current_account_index
            self._current_account_index = state_data.get("current_account_index", 0)
            
            # Restore model_to_accounts mapping (without next_index)
            for model, data in state_data.get("model_to_accounts", {}).items():
                self._model_to_accounts[model] = ModelAccountList(
                    accounts=data.get("accounts", [])
                )
            
            # Restore account runtime state
            for account_id, data in state_data.get("accounts", {}).items():
                if account_id in self._accounts:
                    account = self._accounts[account_id]
                    account.failures = data.get("failures", 0)
                    account.last_failure_time = data.get("last_failure_time", 0.0)
                    account.models_cached_at = data.get("models_cached_at", 0.0)
                    
                    stats_data = data.get("stats", {})
                    account.stats = AccountStats(
                        total_requests=stats_data.get("total_requests", 0),
                        successful_requests=stats_data.get("successful_requests", 0),
                        failed_requests=stats_data.get("failed_requests", 0)
                    )
                    
                    # Quota fields are validated one by one so a bad value falls back
                    # to its default instead of dropping the whole state file
                    account.quota_state = _load_quota_state(data.get("quota_state"))
                    account.quota_until = _load_timestamp(data.get("quota_until"))
                    account.last_probe_at = _load_timestamp(data.get("last_probe_at"))
                    snapshot_data = data.get("usage_snapshot")
                    account.usage_snapshot = (
                        UsageSnapshot.from_dict(snapshot_data)
                        if isinstance(snapshot_data, dict) else None
                    )
                    account.metered_credits = _load_credits(data.get("metered_credits"))

            self._session_accounts = _load_sessions(
                state_data.get("sessions"), set(self._accounts), time.time()
            )
            
            logger.info(f"Loaded state: {len(self._model_to_accounts)} model mappings, {len(self._accounts)} accounts")
        
        except Exception as e:
            logger.error(f"Failed to load state: {e}")
    
    async def _save_state(self) -> None:
        """
        Save runtime state to state.json atomically.
        
        Uses tmp file + rename for atomic write.
        """
        state_data = {
            "current_account_index": self._current_account_index,
            "accounts": {
                account_id: {
                    "failures": account.failures,
                    "last_failure_time": account.last_failure_time,
                    "models_cached_at": account.models_cached_at,
                    "stats": {
                        "total_requests": account.stats.total_requests,
                        "successful_requests": account.stats.successful_requests,
                        "failed_requests": account.stats.failed_requests
                    },
                    "quota_state": account.quota_state,
                    "quota_until": account.quota_until,
                    "last_probe_at": account.last_probe_at,
                    "usage_snapshot": (
                        account.usage_snapshot.to_dict() if account.usage_snapshot else None
                    ),
                    "metered_credits": account.metered_credits,
                }
                for account_id, account in self._accounts.items()
            },
            "model_to_accounts": {
                model: {
                    "accounts": mal.accounts
                }
                for model, mal in self._model_to_accounts.items()
            },
            "sessions": {
                key: {"account": account_id, "last_used": last_used}
                for key, (account_id, last_used) in self._session_accounts.items()
            },
        }
        
        state_path = Path(self._state_file)
        tmp_path = state_path.with_suffix('.json.tmp')
        
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(state_data, f, indent=2, ensure_ascii=False)
            
            # Atomic rename
            tmp_path.replace(state_path)
            logger.debug("State saved successfully")
        
        except Exception as e:
            logger.error(f"Failed to save state: {e}")
            if tmp_path.exists():
                tmp_path.unlink()
    
    async def save_state_periodically(self) -> None:
        """
        Background task for periodic state saving.
        
        Saves state every STATE_SAVE_INTERVAL_SECONDS if dirty flag is set.
        """
        while True:
            await asyncio.sleep(STATE_SAVE_INTERVAL_SECONDS)
            
            if self._dirty:
                async with self._lock:
                    await self._save_state()
                    self._dirty = False
    
    async def poll_usage_periodically(self, *, min_accounts: int = 2) -> None:
        """
        Background task that polls usage limits for every account.

        Parks exhausted accounts before a request hits them and restores parked
        accounts after the reset. The first pass runs after a random delay of
        1-5 minutes, then one pass every ACCOUNT_USAGE_POLL_INTERVAL seconds plus
        or minus a random spread, so polls never run on a fixed schedule.
        Each pass reads the current account list, so accounts added or removed
        at runtime are picked up.
        Returns immediately when there are fewer than min_accounts accounts at
        start or the interval is 0.

        Args:
            min_accounts: Fewest accounts at start for the poller to run. The
                default 2 skips single-account pools; the team platform passes 0
                because its pool can start empty and grow at runtime, and the
                overage rule needs fresh snapshots.

        Raises:
            asyncio.CancelledError: When the task is cancelled (propagated)
        """
        if len(self._accounts) < min_accounts or ACCOUNT_USAGE_POLL_INTERVAL <= 0:
            logger.info(
                f"Usage poller disabled ({len(self._accounts)} account(s), "
                f"interval {ACCOUNT_USAGE_POLL_INTERVAL}s)"
            )
            return
        
        logger.info(
            f"Usage poller started (interval {ACCOUNT_USAGE_POLL_INTERVAL}s "
            f"+/- {_usage_poll_spread():.0f}s)"
        )
        warned_pairs: Set[Tuple[str, str]] = set()
        await asyncio.sleep(_usage_poll_first_delay())
        while True:
            await self._poll_usage_once(warned_pairs)
            await asyncio.sleep(_usage_poll_interval_delay())
    
    async def _poll_usage_once(self, warned_pairs: Set[Tuple[str, str]]) -> None:
        """
        Run one poller pass over all accounts.

        Accounts are queried one at a time, outside the lock, with a random pause
        between them. An account that is not initialized yet (for example, its
        startup initialization failed, or its auth manager was retired by a new
        login) is initialized first, so its usage is watched even before a
        request uses it. A result is applied under the lock
        only if the account's quota state did not change while the query ran.

        Args:
            warned_pairs: Account ID pairs already reported as sharing a user (updated)
        """
        async with self._lock:
            account_ids = list(self._accounts.keys())

        for index, account_id in enumerate(account_ids):
            if index > 0:
                await asyncio.sleep(_usage_poll_account_pause())

            pending = self._accounts.get(account_id)
            if pending is None:
                continue
            if not _auth_ready(pending):
                if not await self._ensure_initialized(account_id):
                    logger.debug(
                        f"Usage poll skipped account {account_id}: initialization failed"
                    )
                    continue

            async with self._lock:
                account = self._accounts.get(account_id)
                if account is None or not _auth_ready(account):
                    continue
                auth_manager = account.auth_manager
                state_before = account.quota_state
            
            try:
                snapshot = await fetch_usage_limits(auth_manager)
            except UsageLimitsError as e:
                logger.debug(f"Usage poll failed for account {account_id}: {e}")
                async with self._lock:
                    if self._accounts.get(account_id) is account:
                        account.usage_query_failed = True
                continue
            
            async with self._lock:
                account = self._accounts.get(account_id)
                if account is None:
                    continue
                if account.quota_state != state_before:
                    logger.debug(
                        f"Discarding usage poll result for account {account_id} "
                        f"(quota state changed from {state_before} to {account.quota_state})"
                    )
                    continue
                self._apply_poll_result(account, snapshot, time.time())
        
        async with self._lock:
            self._warn_shared_user_ids(warned_pairs)
    
    def _apply_poll_result(self, account: Account, snapshot: UsageSnapshot, now: float) -> None:
        """
        Apply a poller snapshot to an account (call with the lock held).
        
        Unlike _apply_quota_result, this never touches probe fields and never
        moves a blocked account to healthy: only a successful request proves a
        block lifted.
        
        Transitions:
            healthy/blocked -> exhausted: snapshot passes _is_parkable
            exhausted -> healthy: snapshot not exhausted (after the reset, or
                earlier when the cap was raised, e.g. overage enabled or its cap
                increased mid-month)
            anything else: state unchanged
        
        Args:
            account: Account that was polled
            snapshot: Fresh usage snapshot
            now: Current timestamp
        """
        account.usage_snapshot = snapshot
        account.usage_query_failed = False
        account.metered_credits = 0.0
        self._dirty = True
        
        previous = account.quota_state
        if previous in (QUOTA_HEALTHY, QUOTA_BLOCKED) and _is_parkable(snapshot, now):
            account.quota_state = QUOTA_EXHAUSTED
            account.quota_until = snapshot.next_reset_at + ACCOUNT_QUOTA_RESET_GRACE
        elif previous == QUOTA_EXHAUSTED and not snapshot.is_exhausted:
            # A fresh snapshot with headroom ends the park even before quota_until:
            # the park only mirrors the cap, and Kiro reports the current one.
            account.quota_state = QUOTA_HEALTHY
            account.quota_until = 0.0
        else:
            logger.debug(
                f"Usage poll for account {account.id}: quota state {previous} unchanged "
                f"(usage {snapshot.current_usage:g}/{snapshot.total_cap:g})"
            )
            return
        
        details = [f"usage {snapshot.current_usage:g}/{snapshot.total_cap:g}"]
        reset_text = (
            _format_utc(snapshot.next_reset_at) if snapshot.next_reset_at is not None else None
        )
        if reset_text:
            details.append(f"resets {reset_text}")
        logger.info(
            f"Account {account.id} quota state: {account.quota_state} "
            f"(usage poll, {', '.join(details)})"
        )
    
    def _warn_shared_user_ids(self, warned_pairs: Set[Tuple[str, str]]) -> None:
        """
        Warn once per pair of accounts whose snapshots report the same Kiro user.
        
        Such accounts share one quota. They are not removed at runtime.
        Call with the lock held.
        
        Args:
            warned_pairs: Account ID pairs already reported (updated)
        """
        by_user: Dict[str, List[str]] = {}
        for account_id, account in self._accounts.items():
            snapshot = account.usage_snapshot
            if snapshot is not None and snapshot.user_id_hash:
                by_user.setdefault(snapshot.user_id_hash, []).append(account_id)
        
        for account_ids in by_user.values():
            for pair in itertools.combinations(sorted(account_ids), 2):
                if pair in warned_pairs:
                    continue
                warned_pairs.add(pair)
                logger.warning(
                    f"Accounts {pair[0]} and {pair[1]} report the same Kiro user "
                    f"and share one quota; remove one from credentials"
                )
    
    async def _initialize_account(self, account_id: str) -> bool:
        """
        Initialize account (lazy initialization).
        
        Creates auth_manager, fetches models, creates cache and resolver.
        Network calls run without self._lock; only the final writes take it,
        so this must not be called with self._lock held.

        Args:
            account_id: Account ID to initialize
        
        Returns:
            True if successful, False otherwise
        """
        account = self._accounts.get(account_id)
        if not account:
            return False
        
        try:
            # Find credentials config for this account
            creds_config = self.get_credentials_entry(account_id)
            
            if not creds_config:
                logger.error(f"No credentials config found for account: {account_id}")
                return False
            
            # Create KiroAuthManager based on type
            cred_type = creds_config.get("type")
            if cred_type == "json":
                auth_manager = KiroAuthManager(
                    creds_file=account_id,
                    profile_arn=creds_config.get("profile_arn"),
                    region=creds_config.get("region", "us-east-1"),
                    api_region=creds_config.get("api_region")
                )
            elif cred_type == "sqlite":
                auth_manager = KiroAuthManager(
                    sqlite_db=account_id,
                    profile_arn=creds_config.get("profile_arn"),
                    region=creds_config.get("region", "us-east-1"),
                    api_region=creds_config.get("api_region")
                )
            elif cred_type == "refresh_token":
                auth_manager = KiroAuthManager(
                    refresh_token=creds_config.get("refresh_token"),
                    profile_arn=creds_config.get("profile_arn"),
                    region=creds_config.get("region", "us-east-1"),
                    api_region=creds_config.get("api_region")
                )
            else:
                logger.error(f"Unknown credential type: {cred_type}")
                return False
            
            # Get token to verify credentials
            token = await auth_manager.get_access_token()
            
            # Fetch the live model catalog from the AWS Q host (ListAvailableModels),
            # which serves the real, up-to-date list (e.g. Opus 5, Sonnet 5, GPT-5.6).
            # The runtime generation host does NOT provide this operation (404), so we
            # always target auth_manager.models_host here. On any failure we fall back
            # to the offline FALLBACK_MODELS snapshot so startup never blocks.
            params = {"origin": "AI_EDITOR"}
            if auth_manager.profile_arn:
                params["profileArn"] = auth_manager.profile_arn

            list_models_url = f"{auth_manager.models_host}/ListAvailableModels"

            # Use KiroHttpClient for retry logic (3 attempts with exponential backoff)
            http_client = KiroHttpClient(auth_manager, shared_client=None)

            try:
                response = await http_client.request_with_retry(
                    method="GET",
                    url=list_models_url,
                    json_data=None,
                    params=params,
                    stream=False
                )

                if response.status_code == 200:
                    data = response.json()
                    # Empty catalog is treated as a failure -> fall back to snapshot
                    models_list = data.get("models", []) or FALLBACK_MODELS
                else:
                    # Shouldn't happen (retry handles non-200), but keep for safety
                    raise RuntimeError(f"HTTP {response.status_code}")

            except Exception as e:
                # Broad by design: ANY catalog-fetch failure (network, DNS, non-200,
                # region without a q.{region} host) must degrade gracefully to the
                # offline snapshot rather than fail account initialization.
                logger.warning(
                    f"Failed to fetch live model catalog for {account_id} ({e}); "
                    f"using FALLBACK_MODELS snapshot. Will retry on next TTL cycle."
                )
                models_list = FALLBACK_MODELS

            finally:
                await http_client.close()
            
            # Create model cache and update
            model_cache = ModelInfoCache()
            await model_cache.update(models_list)
            
            # Add hidden models
            for display_name, internal_id in HIDDEN_MODELS.items():
                model_cache.add_hidden_model(display_name, internal_id)
            
            # Create model resolver
            model_resolver = ModelResolver(
                cache=model_cache,
                hidden_models=HIDDEN_MODELS,
                aliases=MODEL_ALIASES,
                hidden_from_list=HIDDEN_FROM_LIST
            )
            
            available_models = model_resolver.get_available_models()

            async with self._lock:
                if self._accounts.get(account_id) is not account:
                    # Removed from the pool while initializing: do not resurrect it
                    logger.info(f"Account {account_id} was removed during initialization")
                    return False
                # Update account
                account.auth_manager = auth_manager
                account.model_cache = model_cache
                account.model_resolver = model_resolver
                account.models_cached_at = time.time()

                # Update model_to_accounts mapping
                self._add_models_for_account(account_id, available_models)
                self._dirty = True

            logger.info(f"Initialized account: {account_id} ({len(available_models)} models)")
            return True
        
        except Exception as e:
            logger.error(f"Failed to initialize account {account_id}: {describe_exception(e)}")
            self.notify_auth_failure(account_id, oidc_error_code(e))
            return False
    
    def get_credentials_entry(self, account_id: str) -> Optional[Dict[str, Any]]:
        """
        Find the credentials entry an account was loaded from.

        Args:
            account_id: Account ID (resolved file path or refresh_token_<hash>)

        Returns:
            The entry (a folder entry for a file found in that folder), or None
        """
        for entry in self._credentials_config:
            path = entry.get("path", "")
            expanded_path = Path(path).expanduser()

            if entry.get("type") == "refresh_token":
                # Match by deterministic hash for refresh_token type
                if account_id == _refresh_token_account_id(entry.get('refresh_token', '')):
                    return entry
                continue
            try:
                if str(expanded_path.resolve()) == account_id or (expanded_path.is_dir() and account_id.startswith(str(expanded_path.resolve()) + os.sep)):
                    return entry
            except OSError as e:
                # An unreadable entry cannot be this account's; check the others
                logger.debug(f"Credentials entry {path} could not be checked: {e}")
        return None

    async def _refresh_account_models(self, account_id: str) -> None:
        """
        Refresh model cache for account (TTL refresh).

        The catalog fetch runs without self._lock; only the final writes take it,
        so this must not be called with self._lock held. The writes are skipped
        when the Account object is no longer the pool's account under its id
        (removed, or removed and added again, during the fetch).

        Args:
            account_id: Account ID to refresh
        """
        account = self._accounts.get(account_id)
        if not account or not account.auth_manager:
            return

        # Refresh the live catalog from the AWS Q host (ListAvailableModels).
        # Use KiroHttpClient for retry logic. On failure we keep the existing
        # (stale) cache rather than downgrading to the offline snapshot.
        http_client = KiroHttpClient(account.auth_manager, shared_client=None)
        
        try:
            params = {"origin": "AI_EDITOR"}
            if account.auth_manager.profile_arn:
                params["profileArn"] = account.auth_manager.profile_arn
            
            list_models_url = f"{account.auth_manager.models_host}/ListAvailableModels"
            
            response = await http_client.request_with_retry(
                method="GET",
                url=list_models_url,
                json_data=None,
                params=params,
                stream=False
            )
            
            if response.status_code == 200:
                data = response.json()
                models_list = data.get("models", []) or FALLBACK_MODELS
                await account.model_cache.update(models_list)
                available_models = account.model_resolver.get_available_models()

                async with self._lock:
                    if self._accounts.get(account_id) is not account:
                        # Removed (and maybe re-added) during the fetch: do not
                        # put the old account back into the model index
                        logger.debug(
                            f"Discarding the model refresh of account {account_id}: "
                            f"it left the pool during the refresh"
                        )
                        return
                    account.models_cached_at = time.time()
                    # Update model_to_accounts mapping (new models may have appeared)
                    self._add_models_for_account(account_id, available_models)
                    self._dirty = True

                logger.debug(f"Refreshed models for {account_id}")
        
        except Exception as e:
            # All retries exhausted - keep using stale cache
            logger.warning(f"Failed to refresh models for {account_id} after retries: {e}")
        
        finally:
            await http_client.close()
    
    async def get_next_account(
        self,
        model: str,
        exclude_accounts: Optional[set] = None,
        session_key: Optional[str] = None,
    ) -> Optional[Account]:
        """
        Get next available account for model (Circuit Breaker + Sticky).
        
        Implements:
        - Sticky behavior (prefer successful account)
        - Circuit Breaker with exponential backoff
        - Probabilistic retry for "dead" accounts (10%)
        - TTL-based model cache refresh
        - Exclusion of already-tried accounts in current failover loop
        
        Args:
            model: Model name (will be normalized)
            exclude_accounts: Set of account IDs to exclude (already tried in current failover loop)
            session_key: Conversation key (balanced scheduling keeps a conversation
                on its account); ignored in sticky mode
        
        Returns:
            Account object or None if no accounts available
        """
        failed: set = set()
        while True:
            async with self._lock:
                selection = self._select_candidate(exclude_accounts, failed, session_key)
            if selection is None:
                return None
            account, probe_marked, single = selection

            if await self._ensure_initialized(account.id):
                await self._refresh_models_if_stale(account.id)
                # A concurrent reinitialize_account() that failed leaves no auth
                if account.auth_manager is not None:
                    return account

            # Single account: report unavailable, no Circuit Breaker bookkeeping
            if single:
                return None

            async with self._lock:
                account.failures += 1
                if probe_marked:
                    account.probe_in_flight = False
                self._dirty = True
            logger.warning(f"Initialization failed for {account.id}, selecting another account")
            failed.add(account.id)

    def _candidate_order(self, session_key: Optional[str]) -> List[str]:
        """
        Return account IDs in the order they should be tried (call with the lock held).

        Sticky mode starts at the global current account. Balanced mode tries the
        conversation's bound account first, then the remaining accounts by lowest
        estimated credit utilization (ties: fewer bound conversations, config order).

        Args:
            session_key: Conversation key, or None

        Returns:
            All account IDs, each exactly once ([] for an empty pool)
        """
        all_account_ids = list(self._accounts.keys())
        if not all_account_ids:
            return []
        if kiro_config.ACCOUNT_SCHEDULING != SCHEDULING_BALANCED:
            start = self._current_account_index % len(all_account_ids)
            return all_account_ids[start:] + all_account_ids[:start]

        now = time.time()
        self._prune_sessions(now)
        bound = self._session_accounts.get(session_key) if session_key else None
        order = sorted(all_account_ids, key=self._balance_key)
        if bound is not None and bound[0] in self._accounts:
            order.remove(bound[0])
            order.insert(0, bound[0])
        return order

    def _balance_key(self, account_id: str) -> Tuple[float, int, int]:
        """
        Sort key for balanced scheduling (call with the lock held).

        Accounts without a usage snapshot use the median utilization of the
        others, so they still get a fair share instead of all or none.

        Args:
            account_id: Account ID

        Returns:
            (estimated utilization, bound conversations, config index)
        """
        known = sorted(
            value for value in (
                _utilization(acc.usage_snapshot, acc.metered_credits)
                for acc in self._accounts.values()
            )
            if value is not None
        )
        default = known[len(known) // 2] if known else 0.0
        account = self._accounts[account_id]
        value = _utilization(account.usage_snapshot, account.metered_credits)
        sessions = sum(1 for bound_id, _ in self._session_accounts.values() if bound_id == account_id)
        index = list(self._accounts.keys()).index(account_id)
        return (default if value is None else value, sessions, index)

    def _prune_sessions(self, now: float) -> None:
        """
        Drop expired conversation bindings and cap their number (call with the lock held).

        Args:
            now: Current timestamp
        """
        expired = [
            key for key, (_, last_used) in self._session_accounts.items()
            if now - last_used >= ACCOUNT_SESSION_TTL
        ]
        for key in expired:
            del self._session_accounts[key]
        overflow = len(self._session_accounts) - _MAX_SESSION_BINDINGS
        if overflow > 0:
            oldest = sorted(self._session_accounts.items(), key=lambda item: item[1][1])[:overflow]
            for key, _ in oldest:
                del self._session_accounts[key]
        if expired or overflow > 0:
            self._dirty = True

    def record_credits(self, account_id: str, credits: float) -> None:
        """
        Add credits metered from a response to the account's live usage estimate.

        Runs on the event loop without awaiting, so it cannot interleave with
        lock-held updates.

        Args:
            account_id: Account that served the response
            credits: Positive credit amount from Kiro's meteringEvent
        """
        account = self._accounts.get(account_id)
        if account is None or not math.isfinite(credits) or credits <= 0:
            return
        account.metered_credits += credits
        self._dirty = True

    def _select_candidate(
        self,
        exclude_accounts: Optional[set],
        failed: set,
        session_key: Optional[str] = None,
    ) -> Optional[Tuple[Account, bool, bool]]:
        """
        Pick the next account by selection rules (call with self._lock held).

        Does no network I/O. A quota-blocked pick has its probe slot marked here.

        Args:
            exclude_accounts: Account IDs already tried in the current failover loop
            failed: Account IDs whose initialization failed during this call
            session_key: Conversation key for balanced scheduling

        Returns:
            (account, probe_marked, single_account_mode), or None if nothing is selectable
        """
        # Special case: single account - bypass Circuit Breaker
        # Circuit Breaker is meaningless for single account - user should see real Kiro API errors
        # instead of generic "Account unavailable" after cooldown kicks in
        if len(self._accounts) == 1:
            account_id = list(self._accounts.keys())[0]
            # Skip if already tried in current failover loop
            if (exclude_accounts and account_id in exclude_accounts) or account_id in failed:
                return None
            # The selection policy (e.g. paused by an admin) still applies
            if not self._policy_accepts(self._accounts[account_id]):
                return None
            # Always return single account (ignore cooldown/failures)
            # No model validation - let Kiro API decide (gateway, not gatekeeper)
            return self._accounts[account_id], False, True

        # Multi-account logic: the scheduling mode only decides the ORDER in which
        # accounts are tried; availability rules below are the same for both modes.
        for account_id in self._candidate_order(session_key):
            account = self._accounts[account_id]

            # Skip accounts already tried in current failover loop or failed to initialize
            if (exclude_accounts and account_id in exclude_accounts) or account_id in failed:
                continue

            # Skip accounts the selection policy rejects (before any state change)
            if not self._policy_accepts(account):
                continue

            # Quota state (independent of the Circuit Breaker)
            now = time.time()
            if account.quota_state == QUOTA_EXHAUSTED:
                if now < account.quota_until:
                    continue
                # Reset time passed: probe it on this pass
                logger.info(f"Quota reset time passed for {account_id}, probing")
                account.quota_state = QUOTA_BLOCKED
                account.last_probe_at = 0.0
                self._dirty = True
            if account.quota_state == QUOTA_BLOCKED and not self._is_probe_due(account, now):
                continue

            # Check Circuit Breaker (Half-Open state with exponential backoff)
            if account.failures > 0:
                time_since_failure = time.time() - account.last_failure_time

                # Exponential backoff: base * 2^(failures - 1), capped at MAX_MULTIPLIER
                # 1 failure: 60s, 2: 120s, 3: 240s, ..., 12+: 86400s (1 day cap)
                backoff_multiplier = min(2 ** (account.failures - 1), ACCOUNT_MAX_BACKOFF_MULTIPLIER)
                effective_timeout = ACCOUNT_RECOVERY_TIMEOUT * backoff_multiplier

                if time_since_failure < effective_timeout:
                    # Probabilistic retry (10% chance)
                    if random.random() > ACCOUNT_PROBABILISTIC_RETRY_CHANCE:
                        continue
                    else:
                        logger.info(f"Probabilistic retry for broken account {account_id}")
                else:
                    # Half-Open: recovery timeout passed
                    logger.info(f"Half-Open state for {account_id} (recovery timeout passed, effective={effective_timeout}s)")

            # No model validation - let Kiro API decide (gateway, not gatekeeper)
            # Account is suitable!
            probe_marked = account.quota_state == QUOTA_BLOCKED
            if probe_marked:
                self._mark_probe(account, now)
            return account, probe_marked, False

        # Nothing selectable: probe the blocked account waiting longest
        now = time.time()
        candidates = sorted(
            (
                account for account in self._accounts.values()
                if account.quota_state == QUOTA_BLOCKED
                and not (exclude_accounts and account.id in exclude_accounts)
                and account.id not in failed
                and not self._is_probe_busy(account, now)
                and self._policy_accepts(account)
            ),
            key=lambda account: account.last_probe_at,
        )
        if candidates:
            self._mark_probe(candidates[0], now)
            return candidates[0], True, False

        # All accounts unavailable
        return None

    def _policy_accepts(self, account: Account) -> bool:
        """
        Apply the selection policy (call with self._lock held; does not take it).

        Args:
            account: Candidate account

        Returns:
            True when no policy is set or the policy accepts the account
        """
        policy = self._selection_policy
        return policy is None or policy(account)

    async def _ensure_initialized(self, account_id: str) -> bool:
        """
        Initialize an account once, outside self._lock.

        Concurrent callers for the same account wait on its init lock, and only
        the first one runs _initialize_account(). A retired auth manager (its
        credentials file was replaced by a new login) counts as not initialized,
        so the account is initialized again from the file. Must not be called
        with self._lock held.

        Args:
            account_id: Account ID to initialize

        Returns:
            True if the account is initialized, False if initialization failed
            or the account is no longer in the pool
        """
        account = self._accounts.get(account_id)
        if account is None:
            return False
        async with self._get_init_lock(account_id):
            if _auth_ready(account):
                return True
            return await self._initialize_account(account_id)

    async def _refresh_models_if_stale(self, account_id: str) -> None:
        """
        Refresh an account's model cache once its TTL passed, outside self._lock.

        Runs under the account's init lock and re-checks the TTL inside it, so
        concurrent callers refresh once. Must not be called with self._lock held.

        Args:
            account_id: Account ID to check
        """
        account = self._accounts.get(account_id)
        if account is None:
            return
        async with self._get_init_lock(account_id):
            if account.models_cached_at <= 0:
                return
            age = time.time() - account.models_cached_at
            if age <= ACCOUNT_CACHE_TTL:
                return
            try:
                await self._refresh_account_models(account_id)
            except Exception as e:
                logger.warning(f"Failed to refresh models for {account_id}: {e}")

    def _add_models_for_account(self, account_id: str, models: List[str]) -> None:
        """
        Add an account to the model-to-accounts mapping (call with self._lock held).

        Args:
            account_id: Account ID
            models: Model names the account serves
        """
        for model in models:
            if model not in self._model_to_accounts:
                self._model_to_accounts[model] = ModelAccountList()
            if account_id not in self._model_to_accounts[model].accounts:
                self._model_to_accounts[model].accounts.append(account_id)

    def _is_probe_busy(self, account: Account, now: float) -> bool:
        """
        Check whether a blocked account's probe slot is taken.
        
        A slot older than ACCOUNT_QUOTA_PROBE_INTERVAL is stale and counts as free,
        so a probe that never reported back cannot park the account forever.
        
        Args:
            account: Account to check
            now: Current timestamp
        
        Returns:
            True if a non-stale probe is in flight
        """
        return account.probe_in_flight and now - account.last_probe_at < ACCOUNT_QUOTA_PROBE_INTERVAL
    
    def _is_probe_due(self, account: Account, now: float) -> bool:
        """
        Check whether a blocked account may be probed in the normal selection pass.
        
        This interval only applies while another account is selectable. When no
        account is selectable, the fallback in get_next_account() probes the
        longest-unprobed blocked account on every request, ignoring the interval.
        
        Args:
            account: Blocked account
            now: Current timestamp
        
        Returns:
            True if no live probe runs and the probe interval has passed
        """
        return (
            not self._is_probe_busy(account, now)
            and now - account.last_probe_at >= ACCOUNT_QUOTA_PROBE_INTERVAL
        )
    
    def _mark_probe(self, account: Account, now: float) -> None:
        """
        Mark a blocked account as probing (call with the lock held).
        
        Args:
            account: Blocked account chosen for a request
            now: Current timestamp
        """
        account.probe_in_flight = True
        account.last_probe_at = now
        self._dirty = True
        logger.info(f"Probing quota-blocked account {account.id}")
    
    async def report_success(
        self, account_id: str, model: str, session_key: Optional[str] = None
    ) -> None:
        """
        Report successful request (reset failures, update stats, sticky, dynamic learning).
        
        Args:
            account_id: Account ID
            model: Model name
            session_key: Conversation key; balanced scheduling binds it to this account
        """
        async with self._lock:
            account = self._accounts.get(account_id)
            if not account:
                return
            
            # Reset failures
            if account.failures > 0:
                account.failures = 0
                self._dirty = True
            
            # A successful request proves the quota is available
            if account.quota_state != QUOTA_HEALTHY:
                logger.info(f"Account {account_id} quota state: {QUOTA_HEALTHY} (request succeeded)")
            account.quota_state = QUOTA_HEALTHY
            account.quota_until = 0.0
            account.probe_in_flight = False
            
            # Update stats
            account.stats.total_requests += 1
            account.stats.successful_requests += 1
            self._dirty = True
            
            # Dynamic learning: add model to mapping if successful
            # This allows system to learn about new models not in FALLBACK_MODELS
            normalized_model = normalize_model_name(model)
            if normalized_model not in self._model_to_accounts:
                self._model_to_accounts[normalized_model] = ModelAccountList()
                logger.debug(f"Dynamic learning: discovered new model '{normalized_model}'")
            if account_id not in self._model_to_accounts[normalized_model].accounts:
                self._model_to_accounts[normalized_model].accounts.append(account_id)
                logger.debug(f"Dynamic learning: model '{normalized_model}' works on account {account_id}")
                self._dirty = True
            
            # Balanced mode: the conversation stays on the account that served it
            if session_key and kiro_config.ACCOUNT_SCHEDULING == SCHEDULING_BALANCED:
                previous = self._session_accounts.get(session_key)
                if previous is None or previous[0] != account_id:
                    logger.info(
                        f"Conversation {session_key[:10]} assigned to account {account_id}"
                        + (f" (was {previous[0]})" if previous else "")
                    )
                self._session_accounts[session_key] = (account_id, time.time())
                self._dirty = True

            # GLOBAL STICKY: Update global current_account_index
            all_account_ids = list(self._accounts.keys())
            try:
                successful_index = all_account_ids.index(account_id)
                if self._current_account_index != successful_index:
                    self._current_account_index = successful_index
                    self._dirty = True
            except ValueError:
                pass
    
    async def report_failure(
        self,
        account_id: str,
        model: str,
        error_type: ErrorType,
        status_code: int,
        reason: Optional[str],
        is_quota_exceeded: bool = False,
    ) -> None:
        """
        Report failed request (update failures, stats, failover).
        
        Args:
            account_id: Account ID
            model: Model name
            error_type: Error classification (FATAL or RECOVERABLE)
            status_code: HTTP status code
            reason: Error reason from Kiro API
            is_quota_exceeded: True when the error means this account's quota
                is exhausted. Only stats are updated and the account is pre-marked
                blocked; the caller runs handle_quota_exceeded() next to refine it.
        """
        async with self._lock:
            account = self._accounts.get(account_id)
            if not account:
                return
            
            # Special case: INVALID_MODEL_ID is discovery process, not account failure
            # Account is healthy, model is just not available on this account
            # Log for user visibility but don't penalize account statistics
            if reason == "INVALID_MODEL_ID":
                account.probe_in_flight = False
                account.stats.total_requests += 1
                self._dirty = True
                logger.warning(
                    f"Model '{model}' not available on account {account_id}: "
                    f"status={status_code}, reason={reason}"
                )
                return
            
            # Any finished request releases the probe slot
            account.probe_in_flight = False
            
            # Quota errors are not Circuit Breaker failures: update stats only
            if is_quota_exceeded:
                account.stats.total_requests += 1
                account.stats.failed_requests += 1
                now = time.time()
                # Pre-mark blocked so concurrent requests skip this account until
                # handle_quota_exceeded() refines the state (keep an active park)
                if not (account.quota_state == QUOTA_EXHAUSTED and account.quota_until > now):
                    account.quota_state = QUOTA_BLOCKED
                    account.last_probe_at = now
                self._dirty = True
                logger.warning(
                    f"Account {account_id} quota exceeded: "
                    f"status={status_code}, reason={reason}"
                )
                return
            
            # Update failure count (only for RECOVERABLE)
            if error_type == ErrorType.RECOVERABLE:
                account.failures += 1
                account.last_failure_time = time.time()
                self._dirty = True
                
                # Calculate backoff for logging
                backoff_multiplier = min(2 ** (account.failures - 1), ACCOUNT_MAX_BACKOFF_MULTIPLIER)
                effective_timeout = ACCOUNT_RECOVERY_TIMEOUT * backoff_multiplier
                logger.warning(
                    f"Account {account_id} failure #{account.failures}: "
                    f"status={status_code}, reason={reason}, "
                    f"cooldown={_format_duration(effective_timeout)}"
                )
            
            # Update stats
            account.stats.total_requests += 1
            account.stats.failed_requests += 1
            self._dirty = True
            
            # GLOBAL STICKY: Do NOT change _current_account_index on failure
            # It only changes on success (GLOBAL sticky behavior)
            # Failover happens through exclude_accounts in get_next_account()
    
    async def handle_quota_exceeded(self, account_id: str) -> None:
        """
        Query usage limits after a quota error and set the account's quota state.
        
        The usage query runs outside the lock; the result is applied under it,
        but only if the account's quota state and last probe time are unchanged
        since the query began. Otherwise another request already moved the
        account on (e.g. a success restored it, or a new probe owns the slot),
        so the stale result is dropped and the probe slot is left alone.

        Args:
            account_id: Account ID that returned a quota error
        """
        async with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                return
            auth_manager = account.auth_manager
            view = (account.quota_state, account.last_probe_at)

        snapshot: Optional[UsageSnapshot] = None
        query_failed = False
        if auth_manager is not None:
            try:
                snapshot = await fetch_usage_limits(auth_manager)
            except UsageLimitsError as e:
                logger.warning(f"Usage limits query failed for account {account_id}: {e}")
                query_failed = True

        async with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                return
            if query_failed:
                # Recorded even for a stale result: the snapshot may be outdated
                account.usage_query_failed = True
            if (account.quota_state, account.last_probe_at) != view:
                logger.debug(
                    f"Skipping stale usage result for account {account_id}: "
                    f"quota state changed during the query"
                )
                return
            self._apply_quota_result(account, snapshot, time.time())
    
    def _apply_quota_result(
        self,
        account: Account,
        snapshot: Optional[UsageSnapshot],
        now: float,
    ) -> None:
        """
        Set quota state from a usage snapshot (call with the lock held).
        
        Exhausted with a reset time in (now, now + _MAX_RESET_HORIZON_SECONDS]
        parks the account until reset + grace. A failed query (snapshot None)
        keeps an active exhausted park. Anything else (below cap, query failed,
        reset unknown, past or implausibly far) blocks it.
        
        Args:
            account: Account that returned a quota error
            snapshot: Usage snapshot, or None if the query failed
            now: Current timestamp
        """
        reset_at = snapshot.next_reset_at if snapshot is not None else None
        if _is_parkable(snapshot, now):
            account.quota_state = QUOTA_EXHAUSTED
            account.quota_until = reset_at + ACCOUNT_QUOTA_RESET_GRACE
        elif (
            snapshot is None
            and account.quota_state == QUOTA_EXHAUSTED
            and account.quota_until > now
        ):
            # Unknown result: keep the active park instead of shortening it
            pass
        else:
            account.quota_state = QUOTA_BLOCKED
            account.last_probe_at = now
        
        account.probe_in_flight = False
        if snapshot is not None:
            account.usage_snapshot = snapshot
            account.usage_query_failed = False
            account.metered_credits = 0.0
        self._dirty = True
        
        details = []
        if snapshot is not None:
            details.append(f"usage {snapshot.current_usage:g}/{snapshot.total_cap:g}")
        reset_text = _format_utc(reset_at) if reset_at is not None else None
        if reset_text:
            details.append(f"resets {reset_text}")
        suffix = f" ({', '.join(details)})" if details else " (usage unknown)"
        logger.info(f"Account {account.id} quota state: {account.quota_state}{suffix}")
    
    def get_earliest_recovery(self, now: float) -> Optional[float]:
        """
        Get the earliest time a quota-limited account may become usable.
        
        Args:
            now: Current timestamp
        
        Returns:
            Earliest of quota_until (exhausted) and last_probe_at + probe interval
            (blocked), never earlier than now. None if all accounts are healthy.
        """
        times = []
        for account in self._accounts.values():
            if account.quota_state == QUOTA_EXHAUSTED:
                times.append(account.quota_until)
            elif account.quota_state == QUOTA_BLOCKED:
                times.append(account.last_probe_at + ACCOUNT_QUOTA_PROBE_INTERVAL)
        if not times:
            return None
        return max(now, min(times))
    
    def has_quota_limited_accounts(self) -> bool:
        """
        Check whether any account is quota-limited.
        
        Returns:
            True if any account is not QUOTA_HEALTHY
        """
        return any(account.quota_state != QUOTA_HEALTHY for account in self._accounts.values())
    
    def get_first_account(self) -> Account:
        """
        Get first initialized account (for legacy mode).
        
        Returns:
            First initialized account
        
        Raises:
            RuntimeError: If no initialized accounts available
        """
        for account in self._accounts.values():
            if account.auth_manager is not None:
                return account
        raise RuntimeError("No initialized accounts available")
    
    def get_first_eligible_account(self) -> Optional[Account]:
        """
        Get the first initialized account the selection policy accepts.

        Used by paths without failover (Anthropic native web search). With no
        policy this is get_first_account() returning None instead of raising.

        Returns:
            The account, or None if no initialized account (one with an auth
            manager that is not retired) is eligible
        """
        for account in self._accounts.values():
            if _auth_ready(account) and self._policy_accepts(account):
                return account
        return None

    def get_all_available_models(self) -> List[str]:
        """
        Collect unique models from all initialized accounts.
        
        Used by /v1/models endpoint in account system to show
        all available models across all accounts.
        
        Returns:
            Sorted list of unique model IDs
        """
        all_models = set()
        for account in self._accounts.values():
            if account.model_resolver:
                all_models.update(account.model_resolver.get_available_models())
        return sorted(all_models)
    
    def get_model_max_input_tokens(self, model_id: str) -> int:
        """
        Return the maximum input-token limit for a model across all initialized accounts.
        
        Used by the /v1/models endpoint to advertise each model's real Kiro context
        window. Only caches that actually contain the model are consulted (via
        ``is_valid_model``), so accounts that merely fall back to the default for an
        absent model do not skew the result. When several accounts expose the same
        model with different limits (e.g. different subscription tiers), the largest
        limit is returned so the advertised window is never smaller than what at least
        one account can genuinely serve.
        
        Args:
            model_id: Model ID in display form, as returned by get_all_available_models()
        
        Returns:
            Maximum input-token limit in tokens, or DEFAULT_MAX_INPUT_TOKENS when the
            model is not present in any initialized account's cache.
        """
        best: Optional[int] = None
        for account in self._accounts.values():
            cache = account.model_cache
            if cache is not None and cache.is_valid_model(model_id):
                value = cache.get_max_input_tokens(model_id)
                if best is None or value > best:
                    best = value
        
        if best is None:
            return DEFAULT_MAX_INPUT_TOKENS
        return best
