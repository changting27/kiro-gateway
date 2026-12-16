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

"""Members and their API keys, with an in-memory key index for fast checks."""

import hashlib
import hmac
import math
import secrets
import sqlite3
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from loguru import logger

from kiro.platform.audit import record_audit
from kiro.platform.errors import PlatformInputError
from kiro.platform.store import PlatformStore

KEY_PREFIX = "sk-kg-"
MAX_KEY_LENGTH = 256
MAX_NAME_LENGTH = 64
MAX_CONCURRENCY = 64
BOOTSTRAP_ADMIN_NAME = "admin"
_ROLES = ("admin", "member")


class Unset:
    """Type of the UNSET sentinel (an argument that was not given)."""

    _instance: Optional["Unset"] = None

    def __new__(cls) -> "Unset":
        """
        Returns:
            The singleton instance.
        """
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        """
        Returns:
            Text form for debugging.
        """
        return "UNSET"


UNSET = Unset()


@dataclass(frozen=True)
class Member:
    """A team member; allowance_credits None means unlimited."""

    id: int
    name: str
    role: str
    allowance_credits: Optional[float]
    concurrency: int
    created_at: float
    disabled_at: Optional[float]


@dataclass(frozen=True)
class KeyInfo:
    """Non-secret facts about a member's active key."""

    id: int
    member_id: int
    last4: str
    created_at: float
    last_used_at: Optional[float]


@dataclass(frozen=True)
class ResolvedKey:
    """Result of a successful key check."""

    member: Member
    key_id: int


def mark_key_used(conn: sqlite3.Connection, key_id: int, ts: float) -> None:
    """
    Record that a key was used, inside the caller's transaction.

    Args:
        conn: Connection inside a PlatformStore.run callback.
        key_id: Key row id.
        ts: Unix time of use.
    """
    conn.execute("UPDATE member_keys SET last_used_at = ? WHERE id = ?", (ts, key_id))


def _member_from_row(row: Tuple[Any, ...]) -> Member:
    """
    Args:
        row: (id, name, role, allowance_credits, concurrency, created_at, disabled_at).

    Returns:
        The Member.
    """
    return Member(*row)


_MEMBER_COLS = "id, name, role, allowance_credits, concurrency, created_at, disabled_at"


def _validate_name(name: object) -> str:
    """
    Args:
        name: Candidate name.

    Returns:
        The stripped name.

    Raises:
        PlatformInputError: If it is not 1..MAX_NAME_LENGTH characters.
    """
    if not isinstance(name, str):
        raise PlatformInputError("Name must be text")
    stripped = name.strip()
    if not 1 <= len(stripped) <= MAX_NAME_LENGTH:
        raise PlatformInputError(f"Name must be 1 to {MAX_NAME_LENGTH} characters")
    return stripped


def _validate_allowance(value: object) -> Optional[float]:
    """
    Args:
        value: None (unlimited) or a number of credits.

    Returns:
        The allowance as float, or None.

    Raises:
        PlatformInputError: If it is not None or a finite number >= 0.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlatformInputError("Allowance must be a number or unlimited")
    if not math.isfinite(value) or value < 0:
        raise PlatformInputError("Allowance must be a finite number of at least 0")
    return float(value)


def _validate_concurrency(value: object) -> int:
    """
    Args:
        value: Candidate concurrency limit.

    Returns:
        The limit.

    Raises:
        PlatformInputError: If it is not an integer in 1..MAX_CONCURRENCY.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlatformInputError("Concurrency must be a whole number")
    if not 1 <= value <= MAX_CONCURRENCY:
        raise PlatformInputError(f"Concurrency must be between 1 and {MAX_CONCURRENCY}")
    return value


def _name_taken(conn: sqlite3.Connection, name: str, exclude_id: Optional[int]) -> bool:
    """
    Args:
        conn: Connection inside a transaction.
        name: Candidate name.
        exclude_id: Member id to ignore (the member being renamed).

    Returns:
        True if another member (disabled included) has the name, ignoring case.
    """
    wanted = name.casefold()
    for member_id, existing in conn.execute("SELECT id, name FROM members"):
        if member_id != exclude_id and existing.casefold() == wanted:
            return True
    return False


def _first_free_name(conn: sqlite3.Connection, base: str) -> str:
    """
    Args:
        conn: Connection inside a transaction.
        base: Preferred name.

    Returns:
        base, or the first of base-2, base-3, ... that no member (disabled
        included) holds, ignoring case.
    """
    taken = {name.casefold() for (name,) in conn.execute("SELECT name FROM members")}
    candidate = base
    suffix = 1
    while candidate.casefold() in taken:
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


class MemberService:
    """Members, keys and the in-memory key index."""

    def __init__(
        self,
        store: PlatformStore,
        clock: Callable[[], float],
        pepper: bytes,
        members: List[Member],
        keys: List[Tuple[KeyInfo, str]],
    ) -> None:
        """
        Use MemberService.create() instead.

        Args:
            store: Open platform store.
            clock: Time source.
            pepper: Secret mixed into key hashes.
            members: All members.
            keys: Active (KeyInfo, key hash) pairs.
        """
        self._store = store
        self._clock = clock
        self._pepper = pepper
        self._members: Dict[int, Member] = {m.id: m for m in members}
        self._index: Dict[str, Tuple[int, int]] = {}
        self._key_hash: Dict[int, str] = {}
        self._key_info: Dict[int, KeyInfo] = {}
        # Per member, the highest key id a committed revoke_keys covered; such
        # keys are revoked in the database and are never indexed again
        self._revoked_up_to: Dict[int, int] = {}
        for info, key_hash in keys:
            self._index_key(info, key_hash)

    @classmethod
    async def create(
        cls, store: PlatformStore, clock: Callable[[], float] = time.time
    ) -> "MemberService":
        """
        Load members and active keys; create the pepper on first use.

        Args:
            store: Open platform store.
            clock: Time source.

        Returns:
            A ready service.
        """

        def load(
            conn: sqlite3.Connection,
        ) -> Tuple[bytes, List[Member], List[Tuple[KeyInfo, str]]]:
            row = conn.execute("SELECT value FROM settings WHERE key = 'key_pepper'").fetchone()
            if row is None:
                pepper_hex = secrets.token_bytes(32).hex()
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('key_pepper', ?)", (pepper_hex,)
                )
            else:
                pepper_hex = row[0]
            members = [
                _member_from_row(r)
                for r in conn.execute(f"SELECT {_MEMBER_COLS} FROM members")
            ]
            keys = [
                (KeyInfo(r[0], r[1], r[2], r[3], r[4]), r[5])
                for r in conn.execute(
                    "SELECT id, member_id, last4, created_at, last_used_at, key_hash "
                    "FROM member_keys WHERE revoked_at IS NULL"
                )
            ]
            return bytes.fromhex(pepper_hex), members, keys

        pepper, members, keys = await store.run(load)
        return cls(store, clock, pepper, members, keys)

    def _hash(self, key: str) -> str:
        """
        Args:
            key: Plaintext key.

        Returns:
            HMAC-SHA256 hex digest using the install pepper.
        """
        return hmac.new(self._pepper, key.encode("utf-8"), hashlib.sha256).hexdigest()

    def _index_key(self, info: KeyInfo, key_hash: str) -> None:
        """
        Make a key the member's one active key in memory.

        Key ids grow with every key issued and issuing a key revokes the
        member's older keys, so the highest id is the active one. Callers
        update the index after their commits, in any order, so two keys are
        ignored: one older than the indexed key (two concurrent issues), and
        one a committed revoke_keys already covered (a revoke that committed
        after this key's issue but updated the index first).

        Args:
            info: Key facts.
            key_hash: Hash of the key.
        """
        if info.id <= self._revoked_up_to.get(info.member_id, 0):
            return
        current = self._key_info.get(info.member_id)
        if current is not None and current.id > info.id:
            return
        self._drop_key(info.member_id)
        self._index[key_hash] = (info.member_id, info.id)
        self._key_hash[info.member_id] = key_hash
        self._key_info[info.member_id] = info

    def _drop_key(self, member_id: int, up_to_id: Optional[int] = None) -> None:
        """
        Remove a member's active key from memory.

        Args:
            member_id: Member id.
            up_to_id: Remove the key only if its id is at most this one (keys a
                revoke covered); a newer key, issued after the revoke, stays.
                None removes any key.
        """
        current = self._key_info.get(member_id)
        if current is not None and up_to_id is not None and current.id > up_to_id:
            return
        old = self._key_hash.pop(member_id, None)
        if old is not None:
            self._index.pop(old, None)
        self._key_info.pop(member_id, None)

    def resolve(self, key: str) -> Optional[ResolvedKey]:
        """
        Check a presented key. Never raises.

        Args:
            key: Untrusted value from a request.

        Returns:
            The member and key id, or None for any invalid, unknown or
            revoked key or a disabled member.
        """
        if not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH:
            return None
        try:
            key_hash = self._hash(key)
        except UnicodeEncodeError:
            return None
        hit = self._index.get(key_hash)
        if hit is None:
            return None
        member = self._members.get(hit[0])
        if member is None or member.disabled_at is not None:
            return None
        return ResolvedKey(member, hit[1])

    def get(self, member_id: int) -> Optional[Member]:
        """
        Args:
            member_id: Member id.

        Returns:
            The member, or None.
        """
        return self._members.get(member_id)

    def list_members(self) -> List[Member]:
        """
        Returns:
            All members ordered by id.
        """
        return sorted(self._members.values(), key=lambda m: m.id)

    def key_info(self, member_id: int) -> Optional[KeyInfo]:
        """
        Args:
            member_id: Member id.

        Returns:
            Facts about the active key (last_used_at as refreshed by
            note_key_used), or None.
        """
        return self._key_info.get(member_id)

    def note_key_used(self, key_id: int, ts: float) -> None:
        """
        Refresh an active key's in-memory last use after it was written.

        The write itself happens in the caller's transaction (mark_key_used).
        Unknown and revoked keys are ignored.

        Args:
            key_id: Key row id.
            ts: Unix time of use.
        """
        for member_id, info in self._key_info.items():
            if info.id == key_id:
                self._key_info[member_id] = replace(info, last_used_at=ts)
                return

    @staticmethod
    def _insert_member(
        conn: sqlite3.Connection,
        now: float,
        name: str,
        role: str,
        allowance: Optional[float],
        concurrency: int,
    ) -> Member:
        """
        Insert a validated member row.

        Args:
            conn: Connection inside a transaction.
            now: Creation time.
            name: Validated name.
            role: Validated role.
            allowance: Validated allowance.
            concurrency: Validated concurrency.

        Returns:
            The new member.

        Raises:
            PlatformInputError: If the name is taken.
        """
        if _name_taken(conn, name, None):
            raise PlatformInputError("A member with this name already exists")
        cursor = conn.execute(
            "INSERT INTO members (name, role, allowance_credits, concurrency, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (name, role, allowance, concurrency, now),
        )
        return Member(cursor.lastrowid, name, role, allowance, concurrency, now, None)

    async def create_member(
        self,
        name: str,
        *,
        role: str = "member",
        allowance_credits: Optional[float],
        concurrency: int,
        actor: str,
    ) -> Member:
        """
        Create a member.

        Args:
            name: Display name, unique ignoring case.
            role: "admin" or "member".
            allowance_credits: Monthly credits, or None for unlimited.
            concurrency: Parallel request limit, 1..MAX_CONCURRENCY.
            actor: Audit actor.

        Returns:
            The new member.

        Raises:
            PlatformInputError: If a field is invalid or the name is taken.
        """
        clean = _validate_name(name)
        if role not in _ROLES:
            raise PlatformInputError("Role must be admin or member")
        allowance = _validate_allowance(allowance_credits)
        limit = _validate_concurrency(concurrency)
        now = self._clock()

        def write(conn: sqlite3.Connection) -> Member:
            member = self._insert_member(conn, now, clean, role, allowance, limit)
            record_audit(
                conn,
                now,
                actor,
                "member.create",
                f"member:{member.id}",
                {"name": clean, "allowance_credits": allowance, "concurrency": limit},
            )
            return member

        member = await self._store.run(write)
        self._members[member.id] = member
        logger.info(f"Member '{member.name}' created")
        return member

    async def update_member(
        self,
        member_id: int,
        *,
        actor: str,
        name: Optional[str] = None,
        allowance_credits: Union[float, None, Unset] = UNSET,
        concurrency: Optional[int] = None,
    ) -> Member:
        """
        Change a member's name, allowance or concurrency.

        Args:
            member_id: Member id.
            actor: Audit actor.
            name: New name, or None to keep it.
            allowance_credits: New allowance, None for unlimited, UNSET to keep.
            concurrency: New limit, or None to keep it.

        Returns:
            The updated member.

        Raises:
            PlatformInputError: If the member is missing or a field is invalid.
        """
        changes: Dict[str, Any] = {}
        if name is not None:
            changes["name"] = _validate_name(name)
        if not isinstance(allowance_credits, Unset):
            changes["allowance_credits"] = _validate_allowance(allowance_credits)
        if concurrency is not None:
            changes["concurrency"] = _validate_concurrency(concurrency)
        now = self._clock()

        def write(conn: sqlite3.Connection) -> Member:
            row = conn.execute(
                f"SELECT {_MEMBER_COLS} FROM members WHERE id = ?", (member_id,)
            ).fetchone()
            if row is None:
                raise PlatformInputError("Member not found")
            if "name" in changes and _name_taken(conn, changes["name"], member_id):
                raise PlatformInputError("A member with this name already exists")
            if changes:
                assignments = ", ".join(f"{column} = ?" for column in changes)
                conn.execute(
                    f"UPDATE members SET {assignments} WHERE id = ?",
                    (*changes.values(), member_id),
                )
                record_audit(conn, now, actor, "member.update", f"member:{member_id}", changes)
            return replace(_member_from_row(row), **changes)

        member = await self._store.run(write)
        self._members[member.id] = member
        return member

    async def set_disabled(self, member_id: int, disabled: bool, *, actor: str) -> Member:
        """
        Disable or enable a member; a disabled member's key stops resolving.

        Args:
            member_id: Member id.
            disabled: Target state.
            actor: Audit actor.

        Returns:
            The member in its new state.

        Raises:
            PlatformInputError: If the member is missing.
        """
        now = self._clock()

        def write(conn: sqlite3.Connection) -> Member:
            row = conn.execute(
                f"SELECT {_MEMBER_COLS} FROM members WHERE id = ?", (member_id,)
            ).fetchone()
            if row is None:
                raise PlatformInputError("Member not found")
            member = _member_from_row(row)
            if (member.disabled_at is not None) == disabled:
                return member
            stamp = now if disabled else None
            conn.execute("UPDATE members SET disabled_at = ? WHERE id = ?", (stamp, member_id))
            record_audit(
                conn,
                now,
                actor,
                "member.disable" if disabled else "member.enable",
                f"member:{member_id}",
            )
            return replace(member, disabled_at=stamp)

        member = await self._store.run(write)
        self._members[member.id] = member
        logger.info(f"Member '{member.name}' {'disabled' if disabled else 'enabled'}")
        return member

    @staticmethod
    def _store_key(
        conn: sqlite3.Connection,
        member_id: int,
        key_hash: str,
        last4: str,
        now: float,
        actor: str,
        require_enabled: bool = True,
    ) -> KeyInfo:
        """
        Revoke a member's active keys and insert a new one.

        Args:
            conn: Connection inside a transaction.
            member_id: Member id.
            key_hash: Hash of the new key.
            last4: Last 4 characters of the new key.
            now: Current time.
            actor: Audit actor.
            require_enabled: Refuse a disabled member (checked on the DB row).

        Returns:
            Facts about the new key.

        Raises:
            PlatformInputError: If the member is missing or disabled, or the key is in use.
        """
        row = conn.execute(
            "SELECT disabled_at FROM members WHERE id = ?", (member_id,)
        ).fetchone()
        if row is None:
            raise PlatformInputError("Member not found")
        if require_enabled and row[0] is not None:
            raise PlatformInputError("Member is disabled")
        conn.execute(
            "UPDATE member_keys SET revoked_at = ? WHERE member_id = ? AND revoked_at IS NULL",
            (now, member_id),
        )
        try:
            cursor = conn.execute(
                "INSERT INTO member_keys (member_id, key_hash, last4, created_at) "
                "VALUES (?, ?, ?, ?)",
                (member_id, key_hash, last4, now),
            )
        except sqlite3.IntegrityError as exc:
            raise PlatformInputError("This key is already in use") from exc
        record_audit(conn, now, actor, "key.issue", f"member:{member_id}", {"last4": last4})
        return KeyInfo(cursor.lastrowid, member_id, last4, now, None)

    async def _install_key(self, member_id: int, key: str, actor: str) -> None:
        """
        Store a key for a member and update the index after commit.

        Args:
            member_id: Member id.
            key: Plaintext key.
            actor: Audit actor.

        Raises:
            PlatformInputError: If the member is missing or the key is in use.
        """
        key_hash = self._hash(key)
        now = self._clock()
        info = await self._store.run(
            lambda conn: self._store_key(conn, member_id, key_hash, key[-4:], now, actor)
        )
        self._index_key(info, key_hash)
        member = self._members.get(member_id)
        logger.info(
            f"Key ending {info.last4} issued for member "
            f"'{member.name if member else member_id}'"
        )

    async def issue_key(self, member_id: int, *, actor: str) -> str:
        """
        Issue a new key and revoke the member's other active keys.

        Args:
            member_id: Member id.
            actor: Audit actor.

        Returns:
            The plaintext key; it is not stored and cannot be shown again.

        Raises:
            PlatformInputError: If the member is missing.
        """
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        await self._install_key(member_id, key, actor)
        return key

    async def import_key(self, member_id: int, plaintext: str, *, actor: str) -> None:
        """
        Store an existing key (used once for PROXY_API_KEY).

        Args:
            member_id: Member id.
            plaintext: The key to import.
            actor: Audit actor.

        Raises:
            PlatformInputError: If the key is empty, too long or in use, or the member is missing.
        """
        if not isinstance(plaintext, str) or not 0 < len(plaintext) <= MAX_KEY_LENGTH:
            raise PlatformInputError(f"Key must be 1 to {MAX_KEY_LENGTH} characters")
        await self._install_key(member_id, plaintext, actor)

    async def issue_key_after(
        self, claim: Callable[[sqlite3.Connection, float], Optional[int]]
    ) -> Optional[Tuple[Member, str]]:
        """
        Claim something and issue a key for the resulting member in one transaction.

        If the claim returns None, nothing is written. If the member is
        missing or disabled (checked on the DB row by _store_key), the
        transaction rolls back, so whatever the claim consumed (such as an
        invite) stays unused.

        Args:
            claim: Runs inside the transaction with the connection and the
                current time; returns the member id, or None.

        Returns:
            (member, plaintext key), or None if the claim failed or the member
            is missing or disabled.
        """
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        key_hash = self._hash(key)
        now = self._clock()

        def write(conn: sqlite3.Connection) -> Optional[Tuple[Member, KeyInfo]]:
            member_id = claim(conn, now)
            if member_id is None:
                return None
            info = self._store_key(
                conn,
                member_id,
                key_hash,
                key[-4:],
                now,
                f"member:{member_id}",
            )
            row = conn.execute(
                f"SELECT {_MEMBER_COLS} FROM members WHERE id = ?", (member_id,)
            ).fetchone()
            return _member_from_row(row), info

        try:
            result = await self._store.run(write)
        except PlatformInputError as exc:
            logger.debug(f"No key issued after the claim: {exc}")
            return None
        if result is None:
            return None
        member, info = result
        self._members[member.id] = member
        self._index_key(info, key_hash)
        logger.info(f"Key ending {info.last4} issued for member '{member.name}'")
        return member, key

    async def revoke_keys(self, member_id: int, *, actor: str) -> int:
        """
        Revoke a member's active keys.

        Args:
            member_id: Member id.
            actor: Audit actor.

        Returns:
            Number of keys revoked.
        """
        now = self._clock()

        def write(conn: sqlite3.Connection) -> Tuple[int, Optional[int]]:
            newest = conn.execute(
                "SELECT last4 FROM member_keys WHERE member_id = ? AND revoked_at IS NULL "
                "ORDER BY id DESC LIMIT 1",
                (member_id,),
            ).fetchone()
            last_id = conn.execute(
                "SELECT MAX(id) FROM member_keys WHERE member_id = ?", (member_id,)
            ).fetchone()[0]
            count = conn.execute(
                "UPDATE member_keys SET revoked_at = ? WHERE member_id = ? "
                "AND revoked_at IS NULL",
                (now, member_id),
            ).rowcount
            if count:
                record_audit(
                    conn,
                    now,
                    actor,
                    "key.revoke",
                    f"member:{member_id}",
                    {"last4": newest[0]},
                )
            return count, last_id

        count, last_id = await self._store.run(write)
        # Every key up to last_id is revoked now. The mark keeps a concurrent
        # issue that committed before this revoke from indexing its key later;
        # a key issued after the revoke committed has a higher id and stays
        if last_id is not None:
            self._revoked_up_to[member_id] = max(
                last_id, self._revoked_up_to.get(member_id, 0)
            )
            self._drop_key(member_id, up_to_id=last_id)
        return count

    async def ensure_bootstrap_admin(
        self, proxy_api_key: str, concurrency: int
    ) -> Optional[Member]:
        """
        Create the admin member with the PROXY_API_KEY as its key, once.

        The member is named "admin", or the first free name of "admin-2",
        "admin-3", ... when a plain member already holds the name.

        Args:
            proxy_api_key: The existing gateway key.
            concurrency: Concurrency limit for the admin member.

        Returns:
            The new member, or None if an admin member already exists.

        Raises:
            PlatformInputError: If the key or concurrency is invalid.
        """
        limit = _validate_concurrency(concurrency)
        if not isinstance(proxy_api_key, str) or not 0 < len(proxy_api_key) <= MAX_KEY_LENGTH:
            raise PlatformInputError(f"Key must be 1 to {MAX_KEY_LENGTH} characters")
        key_hash = self._hash(proxy_api_key)
        now = self._clock()

        def write(conn: sqlite3.Connection) -> Optional[Tuple[Member, KeyInfo]]:
            if conn.execute("SELECT 1 FROM members WHERE role = 'admin'").fetchone():
                return None
            name = _first_free_name(conn, BOOTSTRAP_ADMIN_NAME)
            member = self._insert_member(conn, now, name, "admin", None, limit)
            record_audit(
                conn,
                now,
                "system",
                "member.create",
                f"member:{member.id}",
                {"name": name, "allowance_credits": None, "concurrency": limit},
            )
            info = self._store_key(
                conn,
                member.id,
                key_hash,
                proxy_api_key[-4:],
                now,
                "system",
            )
            return member, info

        created = await self._store.run(write)
        if created is None:
            return None
        member, info = created
        self._members[member.id] = member
        self._index_key(info, key_hash)
        logger.info(
            f"Bootstrap admin member '{member.name}' created with key ending {info.last4}"
        )
        return member
