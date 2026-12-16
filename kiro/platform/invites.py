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

"""One-time invite tokens for member and account onboarding."""

import hashlib
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from loguru import logger

from kiro.platform.audit import record_audit
from kiro.platform.errors import PlatformInputError
from kiro.platform.members import Member, MemberService
from kiro.platform.store import PlatformStore

INVITE_TTL_SECONDS = 86400
_KINDS = ("member", "account")


@dataclass(frozen=True)
class Invite:
    """
    A valid invite.

    Attributes:
        id: Row id.
        kind: "member" or "account".
        target_member_id: Member the invite is for.
        created_by: Actor that created it.
        expires_at: Unix time after which it is invalid.
    """

    id: int
    kind: str
    target_member_id: int
    created_by: str
    expires_at: float


@dataclass(frozen=True)
class CreatedInvite:
    """
    A new invite, as returned to the admin who created it.

    Attributes:
        token: Plaintext token, shown once; only its hash is stored.
        expires_at: Unix time after which it is invalid (the stored value).
    """

    token: str
    expires_at: float


def _hash_token(token: str) -> str:
    """
    Hash an invite token (plain SHA-256; tokens are 256-bit random).

    Args:
        token: Invite token.

    Returns:
        Hex digest.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _safe_hash(token: object) -> Optional[str]:
    """
    Hash a caller-supplied token, or None if it cannot be a valid token.

    Args:
        token: Untrusted value.

    Returns:
        Hex digest, or None.
    """
    if not isinstance(token, str) or not token or len(token) > 256:
        return None
    try:
        return _hash_token(token)
    except UnicodeEncodeError:
        return None


class InviteService:
    """Creates, peeks and consumes one-time invites."""

    def __init__(self, store: PlatformStore, clock: Callable[[], float] = time.time) -> None:
        """
        Args:
            store: Open platform store.
            clock: Time source.
        """
        self._store = store
        self._clock = clock

    async def create(self, kind: str, target_member_id: int, *, actor: str) -> CreatedInvite:
        """
        Create an invite and invalidate earlier unused ones of the same kind.

        Args:
            kind: "member" or "account".
            target_member_id: Member the invite is for.
            actor: Audit actor.

        Returns:
            The plaintext token, shown once, and the stored expiry.

        Raises:
            PlatformInputError: If the kind or member is invalid.
        """
        if kind not in _KINDS:
            raise PlatformInputError("Invalid invite kind")
        token = secrets.token_urlsafe(32)
        now = self._clock()
        expires_at = now + INVITE_TTL_SECONDS

        def write(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT 1 FROM members WHERE id = ?", (target_member_id,)
            ).fetchone()
            if row is None:
                raise PlatformInputError("Member not found")
            conn.execute(
                "UPDATE invites SET used_at = ? WHERE kind = ? AND target_member_id = ? "
                "AND used_at IS NULL",
                (now, kind, target_member_id),
            )
            conn.execute(
                "INSERT INTO invites (kind, token_hash, created_by, target_member_id, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (kind, _hash_token(token), actor, target_member_id, expires_at),
            )
            record_audit(
                conn, now, actor, "invite.create", f"member:{target_member_id}", {"kind": kind}
            )

        await self._store.run(write)
        logger.info(f"Invite ({kind}) created for member id {target_member_id}")
        return CreatedInvite(token=token, expires_at=expires_at)

    async def peek(self, token: str, kind: str) -> Optional[Invite]:
        """
        Look up a valid invite without using it.

        Args:
            token: Plaintext token.
            kind: Expected kind.

        Returns:
            The invite, or None if unknown, used, expired or of another kind.
        """
        token_hash = _safe_hash(token)
        if token_hash is None:
            return None
        now = self._clock()

        def read(conn: sqlite3.Connection) -> Optional[Invite]:
            return self._select(conn, token_hash, kind, now)

        return await self._store.run(read)

    async def consume(self, token: str, kind: str) -> Optional[Invite]:
        """
        Use an invite exactly once.

        Args:
            token: Plaintext token.
            kind: Expected kind.

        Returns:
            The invite, or None if it was not consumable.
        """
        if _safe_hash(token) is None:
            return None
        now = self._clock()
        return await self._store.run(lambda conn: self.claim_in(conn, token, kind, now))

    @staticmethod
    def claim_in(
        conn: sqlite3.Connection, token: str, kind: str, now: float
    ) -> Optional[Invite]:
        """
        Use an invite exactly once, inside the caller's transaction.

        The invite is marked used in that transaction, so it stays usable when
        the transaction rolls back (for example when a later step refuses).

        Args:
            conn: Connection inside a PlatformStore.run callback.
            token: Untrusted plaintext token.
            kind: Expected kind.
            now: Current time; the invite must expire after it.

        Returns:
            The invite, or None if the token is malformed, unknown, used,
            expired or of another kind.
        """
        token_hash = _safe_hash(token)
        if token_hash is None:
            return None
        invite = InviteService._select(conn, token_hash, kind, now)
        if invite is None:
            return None
        cursor = conn.execute(
            "UPDATE invites SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (now, invite.id),
        )
        return invite if cursor.rowcount == 1 else None

    @staticmethod
    def _select(
        conn: sqlite3.Connection, token_hash: str, kind: str, now: float
    ) -> Optional[Invite]:
        """
        Select an unused, unexpired invite row.

        Args:
            conn: Connection inside a transaction.
            token_hash: Hash of the token.
            kind: Expected kind.
            now: Current time.

        Returns:
            The invite, or None.
        """
        row = conn.execute(
            "SELECT id, kind, target_member_id, created_by, expires_at FROM invites "
            "WHERE token_hash = ? AND kind = ? AND used_at IS NULL AND expires_at > ?",
            (token_hash, kind, now),
        ).fetchone()
        return Invite(*row) if row else None


async def redeem_member_invite(
    invites: InviteService, members: MemberService, token: str
) -> Optional[Tuple[Member, str]]:
    """
    Redeem a member invite: consume it and issue the member's key atomically.

    Claiming the invite, checking the member on the DB row and issuing the
    key happen in one transaction. The claim of an invite for a disabled or
    missing member is rolled back, so the invite stays unused.

    Args:
        invites: Invite service.
        members: Member service.
        token: Plaintext invite token.

    Returns:
        (member, plaintext key), or None if the invite is not consumable or
        the member is missing or disabled.
    """

    def claim(conn: sqlite3.Connection, now: float) -> Optional[int]:
        invite = invites.claim_in(conn, token, "member", now)
        return invite.target_member_id if invite is not None else None

    return await members.issue_key_after(claim)
