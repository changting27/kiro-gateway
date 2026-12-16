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
Browser sessions for the platform web UI and the request-security helpers.

The admin signs in with the admin secret and a member with their API key.
Either login creates a server-side session; the browser holds only a random
session id in an HttpOnly cookie, and the database holds only its SHA-256.
Each session has its own CSRF token (synchronizer token) that mutating
requests send in the X-CSRF-Token header, next to an Origin check.

The runtime comes from kiro.platform.active, so this module never imports
kiro.platform.runtime at run time (runtime imports this module).
"""

import asyncio
import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Callable, Deque, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from loguru import logger

from kiro import config
from kiro.platform.active import get_active_runtime
from kiro.platform.api_auth import bearer_token
from kiro.platform.labels import route_label
from kiro.platform.members import Member, MemberService
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStore

if TYPE_CHECKING:
    from kiro.platform.runtime import PlatformRuntime

# settings row holding the scrypt fingerprint of the admin secret
ADMIN_SECRET_FINGERPRINT_KEY = "admin_secret_fingerprint"
# scrypt cost of new fingerprints, stored as scrypt$<n>$<r>$<p>$<salt hex>$<hash hex>.
# A stolen platform.db or snapshot then costs one scrypt call per guessed secret.
# Read at call time (tests/conftest.py lowers n for the test session). A stored
# value is verified with the n it records; r and p must be the ones written here.
FINGERPRINT_SCRYPT_N = 2**14
FINGERPRINT_SCRYPT_R = 8
FINGERPRINT_SCRYPT_P = 1
FINGERPRINT_SCRYPT_MAXMEM = 64 * 1024 * 1024
FINGERPRINT_SALT_BYTES = 16
FINGERPRINT_HASH_BYTES = 32
# n accepted in a stored value (a power of two); at r = 8, 2**15 needs 32 MiB,
# within FINGERPRINT_SCRYPT_MAXMEM, so scrypt never refuses an accepted value
STORED_SCRYPT_N_MIN = 2**4
STORED_SCRYPT_N_MAX = 2**15
# Matched with fullmatch; groups are n, the salt and the hash
_FINGERPRINT_RE = re.compile(
    rf"scrypt\$([1-9][0-9]{{0,4}})\${FINGERPRINT_SCRYPT_R}\${FINGERPRINT_SCRYPT_P}"
    rf"\$([0-9a-f]{{{2 * FINGERPRINT_SALT_BYTES}}})"
    rf"\$([0-9a-f]{{{2 * FINGERPRINT_HASH_BYTES}}})"
)
# Outcomes of checking the admin secret against the stored fingerprint
_FINGERPRINT_UNCHANGED = "unchanged"
_FINGERPRINT_MISSING = "missing"
_FINGERPRINT_OUTDATED = "outdated"
_FINGERPRINT_CHANGED = "changed"
SESSION_IDLE_SECONDS = 43200
SESSION_ABSOLUTE_SECONDS = 604800
SESSION_TOUCH_SECONDS = 60
SECURE_COOKIE_NAME = "__Host-kg_session"
PLAIN_COOKIE_NAME = "kg_session"
CSRF_HEADER = "X-CSRF-Token"
LOGIN_FAILURE_LIMIT = 5
LOGIN_WINDOW_SECONDS = 60
THROTTLE_MAX_IPS = 10000
THROTTLE_ADMIN = "admin"
THROTTLE_MEMBER = "member"
# Page paths match as whole segments (the path itself or the path plus "/...");
# the API and static trees match any path under them.
_UI_PAGE_PATHS = ("/admin", "/me", "/login", "/invite", "/join")
_UI_TREE_PREFIXES = ("/api/", "/static/")
UI_PATH_PREFIXES = _UI_PAGE_PATHS + _UI_TREE_PREFIXES

# token_urlsafe(32) is 43 characters; anything far longer is not a session id.
_MAX_SESSION_ID_LENGTH = 128
_STATE_ATTR = "kg_web_session"
_THROTTLE_KINDS = frozenset({THROTTLE_ADMIN, THROTTLE_MEMBER})

_SECURITY_HEADERS: List[Tuple[bytes, bytes]] = [
    (
        b"content-security-policy",
        b"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        b"connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
]


class PlatformApiError(HTTPException):
    """
    An error from a platform JSON API, rendered as {"error": code, "message": message}.

    Attributes:
        code: Stable machine-readable error code, e.g. "login_required".
        message: Human-readable explanation, safe to show to the caller.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        """
        Args:
            status: HTTP status code.
            code: Machine-readable error code.
            message: Message for the caller (never a secret).
            headers: Extra response headers, e.g. Retry-After.
        """
        super().__init__(status_code=status, detail=message, headers=headers)
        self.code = code
        self.message = message


async def platform_api_error_handler(request: Request, exc: PlatformApiError) -> JSONResponse:
    """
    Render a PlatformApiError in the platform's JSON error shape.

    Args:
        request: The request that failed.
        exc: The error.

    Returns:
        JSON response {"error": code, "message": message} with the error's headers.
    """
    return JSONResponse(
        {"error": exc.code, "message": exc.message},
        status_code=exc.status_code,
        headers=exc.headers,
    )


@dataclass(frozen=True)
class WebSession:
    """
    A signed-in browser.

    Attributes:
        id_hash: SHA-256 hex of the raw session id (the primary key).
        member_id: The member for a key login, None for the admin.
        is_admin: True for an admin-secret login.
        csrf_token: Token mutating requests must send in X-CSRF-Token.
        created_at: Unix time of login.
        last_seen_at: Unix time of the last recorded activity.
    """

    id_hash: str
    member_id: Optional[int]
    is_admin: bool
    csrf_token: str
    created_at: float
    last_seen_at: float


def _hash_session_id(raw_id: object) -> Optional[str]:
    """
    Hash a presented session id.

    Args:
        raw_id: Untrusted value from a cookie.

    Returns:
        The SHA-256 hex digest, or None when the value cannot be a session id.
    """
    if not isinstance(raw_id, str) or not raw_id or len(raw_id) > _MAX_SESSION_ID_LENGTH:
        return None
    try:
        encoded = raw_id.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return hashlib.sha256(encoded).hexdigest()


_SESSION_COLS = "id_hash, member_id, is_admin, csrf_token, created_at, last_seen_at"


class SessionService:
    """Web sessions stored in the web_sessions table."""

    def __init__(
        self,
        store: PlatformStore,
        members: MemberService,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        Args:
            store: Open platform store.
            members: Member service, to reject sessions of disabled members.
            clock: Time source.
        """
        self._store = store
        self._members = members
        self._clock = clock

    async def create(
        self, *, member_id: Optional[int], is_admin: bool
    ) -> Tuple[str, WebSession]:
        """
        Start a session for the admin or for one member.

        Args:
            member_id: The member, or None for the admin.
            is_admin: True for an admin session.

        Returns:
            (raw session id for the cookie, the session).

        Raises:
            ValueError: Unless exactly one of is_admin and member_id is given.
        """
        if is_admin == (member_id is not None):
            raise ValueError("A session is either an admin session or a member session")
        raw_id = secrets.token_urlsafe(32)
        now = self._clock()
        session = WebSession(
            id_hash=hashlib.sha256(raw_id.encode("utf-8")).hexdigest(),
            member_id=member_id,
            is_admin=is_admin,
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            last_seen_at=now,
        )

        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO web_sessions ({_SESSION_COLS}) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session.id_hash, member_id, int(is_admin), session.csrf_token,
                    now, now,
                ),
            )

        await self._store.run(write)
        return raw_id, session

    async def resolve(self, raw_id: Optional[str]) -> Optional[WebSession]:
        """
        Look up a session and record activity at most once per SESSION_TOUCH_SECONDS.

        Args:
            raw_id: Untrusted session id from a cookie, or None.

        Returns:
            The session, or None when it is unknown, idle for more than
            SESSION_IDLE_SECONDS, older than SESSION_ABSOLUTE_SECONDS, or
            belongs to a missing or disabled member.
        """
        id_hash = _hash_session_id(raw_id)
        if id_hash is None:
            return None

        def read(conn: sqlite3.Connection) -> Optional[Tuple[object, ...]]:
            return conn.execute(
                f"SELECT {_SESSION_COLS} FROM web_sessions WHERE id_hash = ?", (id_hash,)
            ).fetchone()

        row = await self._store.run(read)
        if row is None:
            return None
        session = WebSession(
            id_hash=row[0],
            member_id=row[1],
            is_admin=bool(row[2]),
            csrf_token=row[3],
            created_at=row[4],
            last_seen_at=row[5],
        )
        now = self._clock()
        if now - session.last_seen_at > SESSION_IDLE_SECONDS:
            return None
        if now - session.created_at > SESSION_ABSOLUTE_SECONDS:
            return None
        if session.member_id is not None:
            member = self._members.get(session.member_id)
            if member is None or member.disabled_at is not None:
                return None
        if now - session.last_seen_at >= SESSION_TOUCH_SECONDS:

            def touch(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "UPDATE web_sessions SET last_seen_at = ? WHERE id_hash = ?",
                    (now, id_hash),
                )

            await self._store.run(touch)
            session = replace(session, last_seen_at=now)
        return session

    async def revoke(self, raw_id: str) -> None:
        """
        End one session. Unknown or malformed ids are ignored.

        Args:
            raw_id: Raw session id from the cookie.
        """
        id_hash = _hash_session_id(raw_id)
        if id_hash is None:
            return

        def write(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM web_sessions WHERE id_hash = ?", (id_hash,))

        await self._store.run(write)

    async def revoke_session(self, session: WebSession) -> None:
        """
        End one session by its record, e.g. one whose cookie was never sent.

        Args:
            session: The session to end.
        """
        id_hash = session.id_hash

        def write(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM web_sessions WHERE id_hash = ?", (id_hash,))

        await self._store.run(write)

    async def revoke_member(self, member_id: int) -> int:
        """
        End every session of one member.

        Args:
            member_id: Member id.

        Returns:
            Number of sessions ended.
        """

        def write(conn: sqlite3.Connection) -> int:
            return conn.execute(
                "DELETE FROM web_sessions WHERE member_id = ?", (member_id,)
            ).rowcount

        count = await self._store.run(write)
        if count:
            member = self._members.get(member_id)
            who = f"member '{member.name}'" if member is not None else f"member #{member_id}"
            logger.info(f"Ended {count} web session(s) of {who}")
        return count

    async def sign_out_admins_on_secret_change(self, secret: str) -> int:
        """
        End every admin session when the admin secret changed since the last start.

        The scrypt fingerprint of the admin secret is kept in ``settings`` under
        ADMIN_SECRET_FINGERPRINT_KEY. When the stored value is missing (a
        database from before this check), in another format (such as the HMAC
        form of earlier versions) or derived from another secret, every admin
        session is deleted and a new fingerprint is stored, in one
        transaction. Member sessions are kept. The check runs once, in a
        worker thread. Neither the secret nor a fingerprint is logged.

        Args:
            secret: The current admin secret.

        Returns:
            Number of admin sessions ended.

        Raises:
            RuntimeError: If this Python has no hashlib.scrypt; nothing is written.
        """

        def read(conn: sqlite3.Connection) -> Optional[str]:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (ADMIN_SECRET_FINGERPRINT_KEY,)
            ).fetchone()
            return None if row is None else str(row[0])

        stored = await self._store.run(read)
        outcome, fingerprint = await asyncio.to_thread(_check_admin_secret, secret, stored)
        if fingerprint is None:
            return 0

        def write(conn: sqlite3.Connection) -> int:
            count = conn.execute("DELETE FROM web_sessions WHERE is_admin = 1").rowcount
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (ADMIN_SECRET_FINGERPRINT_KEY, fingerprint),
            )
            return count

        count = await self._store.run(write)
        if outcome == _FINGERPRINT_CHANGED:
            logger.info(f"Admin secret changed; signed out {count} admin session(s)")
        elif outcome == _FINGERPRINT_OUTDATED or count:
            # A fresh install (missing, no sessions) starts without this line
            logger.info(
                f"Admin secret fingerprint missing, unreadable or outdated; signed out "
                f"{count} admin session(s) and stored a new one"
            )
        return count

    async def purge_expired(self) -> int:
        """
        Delete sessions past the idle or the absolute limit.

        Returns:
            Number of sessions deleted.
        """
        now = self._clock()

        def write(conn: sqlite3.Connection) -> int:
            return conn.execute(
                "DELETE FROM web_sessions WHERE last_seen_at < ? OR created_at < ?",
                (now - SESSION_IDLE_SECONDS, now - SESSION_ABSOLUTE_SECONDS),
            ).rowcount

        count = await self._store.run(write)
        if count:
            logger.debug(f"Purged {count} expired web session(s)")
        return count


class LoginThrottle:
    """
    Per-IP limit on failed logins: LOGIN_FAILURE_LIMIT per LOGIN_WINDOW_SECONDS.

    Failures are counted per (kind, IP). THROTTLE_ADMIN covers admin login and
    the /metrics bearer; THROTTLE_MEMBER covers member login and token lookups.
    A success clears only its own kind, so a valid member key cannot reset the
    admin-secret count. Only the newest LOGIN_FAILURE_LIMIT failures of an
    entry are kept, and at most THROTTLE_MAX_IPS entries are tracked; the entry
    whose last failure is oldest is dropped first. Runs on the event loop only
    (no locking).
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        """
        Args:
            clock: Time source.
        """
        self._clock = clock
        self._failures: "OrderedDict[Tuple[str, str], Deque[float]]" = OrderedDict()

    def __len__(self) -> int:
        """
        Returns:
            Number of (kind, IP) entries tracked.
        """
        return len(self._failures)

    @staticmethod
    def _key(ip: str, kind: str) -> Tuple[str, str]:
        """
        Args:
            ip: Client IP.
            kind: THROTTLE_ADMIN or THROTTLE_MEMBER.

        Returns:
            The (kind, IP) entry key.

        Raises:
            ValueError: If kind is not one of the throttle kinds.
        """
        if kind not in _THROTTLE_KINDS:
            raise ValueError(f"Unknown login throttle kind {kind!r}")
        return kind, ip

    def _live(self, key: Tuple[str, str], now: float) -> Optional[Deque[float]]:
        """
        Drop an entry's failures that left the window.

        Args:
            key: (kind, IP) entry key.
            now: Current time.

        Returns:
            The entry's remaining failure times, or None when none remain.
        """
        failures = self._failures.get(key)
        if failures is None:
            return None
        while failures and now - failures[0] >= LOGIN_WINDOW_SECONDS:
            failures.popleft()
        if not failures:
            del self._failures[key]
            return None
        return failures

    def retry_after(self, ip: str, kind: str) -> Optional[int]:
        """
        Check whether an IP may try one kind of login.

        Args:
            ip: Client IP.
            kind: THROTTLE_ADMIN or THROTTLE_MEMBER.

        Returns:
            None when allowed; otherwise whole seconds (at least 1) until the
            oldest counted failure leaves the window.

        Raises:
            ValueError: If kind is not one of the throttle kinds.
        """
        key = self._key(ip, kind)
        now = self._clock()
        failures = self._live(key, now)
        if failures is None or len(failures) < LOGIN_FAILURE_LIMIT:
            return None
        return max(1, math.ceil(failures[0] + LOGIN_WINDOW_SECONDS - now))

    def record_failure(self, ip: str, kind: str) -> float:
        """
        Count a failed login.

        A token lookup also calls this before its first await, so concurrent
        lookups from one IP count while they are in flight; a lookup that finds
        a valid token then calls forget_failure with the returned time.

        Args:
            ip: Client IP.
            kind: THROTTLE_ADMIN or THROTTLE_MEMBER.

        Returns:
            The time recorded for this failure.

        Raises:
            ValueError: If kind is not one of the throttle kinds.
        """
        key = self._key(ip, kind)
        now = self._clock()
        failures = self._live(key, now)
        if failures is None:
            failures = deque(maxlen=LOGIN_FAILURE_LIMIT)
            self._failures[key] = failures
        failures.append(now)
        self._failures.move_to_end(key)
        while len(self._failures) > THROTTLE_MAX_IPS:
            self._failures.popitem(last=False)
        return now

    def forget_failure(self, ip: str, kind: str, recorded_at: float) -> None:
        """
        Undo one failure that record_failure counted at recorded_at.

        Only that one failure is removed; the IP's other failures stay, so a
        valid token cannot be replayed to clear the count. Nothing happens
        when the failure already left the window or the entry was dropped.

        Args:
            ip: Client IP.
            kind: THROTTLE_ADMIN or THROTTLE_MEMBER.
            recorded_at: The time record_failure returned.

        Raises:
            ValueError: If kind is not one of the throttle kinds.
        """
        key = self._key(ip, kind)
        failures = self._failures.get(key)
        if failures is None:
            return
        try:
            failures.remove(recorded_at)
        except ValueError:
            return
        if not failures:
            del self._failures[key]

    def record_success(self, ip: str, kind: str) -> None:
        """
        Forget an IP's failures of one kind after a successful login of that kind.

        Args:
            ip: Client IP.
            kind: THROTTLE_ADMIN or THROTTLE_MEMBER.

        Raises:
            ValueError: If kind is not one of the throttle kinds.
        """
        self._failures.pop(self._key(ip, kind), None)


@dataclass(frozen=True)
class _StoredFingerprint:
    """The cost and parts of a stored scrypt$<n>$<r>$<p>$<salt>$<hash> value."""

    n: int
    salt: bytes
    digest: bytes


def _parse_fingerprint(stored: str) -> Optional[_StoredFingerprint]:
    """
    Args:
        stored: The stored fingerprint.

    Returns:
        Its parts, or None when it is not this format (including the HMAC
        form of earlier versions), its r or p differs from
        FINGERPRINT_SCRYPT_R / FINGERPRINT_SCRYPT_P, or n is not a power of
        two from STORED_SCRYPT_N_MIN to STORED_SCRYPT_N_MAX.
    """
    match = _FINGERPRINT_RE.fullmatch(stored)
    if match is None:
        return None
    n = int(match.group(1))
    if not STORED_SCRYPT_N_MIN <= n <= STORED_SCRYPT_N_MAX or n & (n - 1):
        return None
    return _StoredFingerprint(
        n=n, salt=bytes.fromhex(match.group(2)), digest=bytes.fromhex(match.group(3))
    )


def _scrypt(secret: str, salt: bytes, *, n: int, r: int, p: int) -> bytes:
    """
    Derive the scrypt hash of the admin secret.

    Args:
        secret: The admin secret.
        salt: FINGERPRINT_SALT_BYTES random bytes.
        n: CPU and memory cost (a power of two).
        r: Block size.
        p: Parallelism.

    Returns:
        FINGERPRINT_HASH_BYTES bytes.

    Raises:
        RuntimeError: If this Python has no hashlib.scrypt; there is no
            weaker fallback.
    """
    scrypt = getattr(hashlib, "scrypt", None)
    if scrypt is None:
        raise RuntimeError(
            "This Python has no hashlib.scrypt, which the platform needs for the admin "
            "secret fingerprint. Run the gateway on a Python built with OpenSSL 1.1 or newer."
        )
    return scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=FINGERPRINT_SCRYPT_MAXMEM,
        dklen=FINGERPRINT_HASH_BYTES,
    )


def derive_admin_secret_fingerprint(secret: str) -> str:
    """
    Fingerprint the admin secret with a new random salt at the current cost.
    Slow (one scrypt call).

    Args:
        secret: The admin secret.

    Returns:
        scrypt$<n>$<r>$<p>$<salt hex>$<hash hex>.

    Raises:
        RuntimeError: If this Python has no hashlib.scrypt.
    """
    n, r, p = FINGERPRINT_SCRYPT_N, FINGERPRINT_SCRYPT_R, FINGERPRINT_SCRYPT_P
    salt = secrets.token_bytes(FINGERPRINT_SALT_BYTES)
    digest = _scrypt(secret, salt, n=n, r=r, p=p)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def _verify_fingerprint(secret: str, stored: str) -> Optional[bool]:
    """
    Check the admin secret against a stored fingerprint, with the n the value
    records. Slow (one scrypt call).

    Args:
        secret: The admin secret.
        stored: The stored fingerprint.

    Returns:
        True or False, or None when the value is not a fingerprint this
        version checks (another format or parameters it does not write);
        scrypt does not run for such a value.

    Raises:
        RuntimeError: If this Python has no hashlib.scrypt.
    """
    parsed = _parse_fingerprint(stored)
    if parsed is None:
        return None
    digest = _scrypt(
        secret, parsed.salt, n=parsed.n, r=FINGERPRINT_SCRYPT_R, p=FINGERPRINT_SCRYPT_P
    )
    return hmac.compare_digest(digest, parsed.digest)


def admin_secret_fingerprint_matches(secret: str, stored: Optional[str]) -> bool:
    """
    Check the admin secret against a stored fingerprint. Slow (one scrypt call).

    The value is checked with the n it records, so a value written at
    another accepted cost still verifies. Anything else, including the HMAC
    form stored by earlier versions and values with another r, p or an n
    outside STORED_SCRYPT_N_MIN..STORED_SCRYPT_N_MAX, does not match.

    Args:
        secret: The admin secret.
        stored: The stored fingerprint, or None.

    Returns:
        True when the fingerprint is in this format and was derived from
        this secret.

    Raises:
        RuntimeError: If this Python has no hashlib.scrypt.
    """
    return isinstance(stored, str) and _verify_fingerprint(secret, stored) is True


def _check_admin_secret(secret: str, stored: Optional[str]) -> Tuple[str, Optional[str]]:
    """
    Compare the admin secret with the stored fingerprint and derive a new one
    when it must be replaced. Runs in a worker thread (scrypt is slow).

    Args:
        secret: The admin secret.
        stored: The stored fingerprint, or None.

    Returns:
        (outcome, new fingerprint): (_FINGERPRINT_UNCHANGED, None) when the
        stored value matches; otherwise _FINGERPRINT_MISSING,
        _FINGERPRINT_OUTDATED or _FINGERPRINT_CHANGED with a fingerprint to store.

    Raises:
        RuntimeError: If this Python has no hashlib.scrypt.
    """
    if stored is None:
        outcome = _FINGERPRINT_MISSING
    else:
        verified = _verify_fingerprint(secret, stored)
        if verified is True:
            return _FINGERPRINT_UNCHANGED, None
        outcome = _FINGERPRINT_OUTDATED if verified is None else _FINGERPRINT_CHANGED
    return outcome, derive_admin_secret_fingerprint(secret)


def verify_admin_secret(presented: Optional[str], settings: PlatformSettings) -> bool:
    """
    Compare a presented admin secret with the configured one in constant time.

    Args:
        presented: Untrusted value from a request, or None.
        settings: Platform settings holding the admin secret.

    Returns:
        True only for an exact match; an empty configured secret never matches.
    """
    expected = settings.admin_secret
    if not expected or not isinstance(presented, str) or not presented:
        return False
    try:
        return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def client_ip(request: Request, settings: PlatformSettings) -> str:
    """
    The address a request came from, for throttling and log lines.

    This is the ASGI client address as uvicorn left it. With the platform on,
    uvicorn rewrites it from X-Forwarded-For only when allow_plain_http
    declares a TLS proxy in front (main.uvicorn_options), so a client cannot
    pick its own throttle key. This function never reads forwarding headers.

    Args:
        request: The request.
        settings: Platform settings (the proxy decision is uvicorn's).

    Returns:
        The client IP, or "unknown".
    """
    return request.client.host if request.client is not None else "unknown"


def is_secure_request(request: Request, settings: PlatformSettings) -> bool:
    """
    Whether the browser reached the gateway over https.

    This is the ASGI scheme as uvicorn left it. With the platform on, uvicorn
    rewrites it from X-Forwarded-Proto only when allow_plain_http declares a
    TLS proxy in front (main.uvicorn_options). This function never reads
    forwarding headers.

    Args:
        request: The request.
        settings: Platform settings (the proxy decision is uvicorn's).

    Returns:
        True when the request scheme is https.
    """
    return request.url.scheme == "https"


def cookie_name(secure: bool) -> str:
    """
    Args:
        secure: Whether the request is secure.

    Returns:
        SECURE_COOKIE_NAME for secure requests, else PLAIN_COOKIE_NAME.
    """
    return SECURE_COOKIE_NAME if secure else PLAIN_COOKIE_NAME


def set_session_cookie(response: Response, raw_id: str, *, secure: bool) -> None:
    """
    Add the session cookie to a response.

    Args:
        response: The response.
        raw_id: Raw session id.
        secure: Whether the request is secure (selects name and Secure flag).
    """
    response.set_cookie(
        cookie_name(secure),
        raw_id,
        max_age=SESSION_ABSOLUTE_SECONDS,
        path="/",
        secure=secure,
        httponly=True,
        samesite="Strict",
    )


def clear_session_cookie(response: Response, *, secure: bool) -> None:
    """
    Tell the browser to drop the session cookie.

    Args:
        response: The response.
        secure: Whether the request is secure (selects name and Secure flag).
    """
    response.delete_cookie(
        cookie_name(secure), path="/", secure=secure, httponly=True, samesite="Strict"
    )


def security_headers() -> List[Tuple[bytes, bytes]]:
    """
    Returns:
        (name, value) pairs added to every UI response; names are lowercase.
    """
    return list(_SECURITY_HEADERS)


def is_ui_path(path: str) -> bool:
    """
    Tell whether a request path belongs to the web UI.

    Page paths (/admin, /me, /login, /invite, /join) match only as whole
    segments, so /metrics or /memberz are not UI paths; anything under
    /api/ or /static/ is.

    Args:
        path: The request path, without the query string.

    Returns:
        True for a web UI path.
    """
    if path.startswith(_UI_TREE_PREFIXES):
        return True
    return any(path == page or path.startswith(page + "/") for page in _UI_PAGE_PATHS)


def too_many_attempts(retry_after: int) -> PlatformApiError:
    """
    Build the error a throttled login gets.

    Args:
        retry_after: Seconds until the client may try again.

    Returns:
        The 429 too_many_attempts error with a Retry-After header.
    """
    return PlatformApiError(
        429,
        "too_many_attempts",
        f"Too many failed sign-in attempts. Try again in {retry_after} s.",
        {"Retry-After": str(retry_after)},
    )


# --- FastAPI dependencies ---


def require_platform() -> "PlatformRuntime":
    """
    Dependency: the active platform runtime.

    Returns:
        The runtime.

    Raises:
        PlatformApiError: 404 not_found when the platform is off, so every
            platform route is a plain 404 then.
    """
    runtime = get_active_runtime()
    if runtime is None:
        raise PlatformApiError(404, "not_found", "Not found.")
    return runtime


async def current_session(request: Request) -> Optional[WebSession]:
    """
    Resolve the request's session cookie once and cache it on request.state.

    Only the cookie named for the request's security counts; a request
    carrying only the other name is not signed in.

    Args:
        request: The request.

    Returns:
        The session, or None when the request is not signed in.

    Raises:
        PlatformApiError: 404 not_found when the platform is off.
    """
    cached = getattr(request.state, _STATE_ATTR, None)
    if cached is not None:
        return cached[0]
    runtime = require_platform()
    raw_id = request.cookies.get(cookie_name(is_secure_request(request, runtime.settings)))
    session = await runtime.sessions.resolve(raw_id) if raw_id else None
    setattr(request.state, _STATE_ATTR, (session,))
    return session


async def require_session(request: Request) -> WebSession:
    """
    Dependency: a signed-in admin or member.

    Args:
        request: The request.

    Returns:
        The session.

    Raises:
        PlatformApiError: 401 login_required when not signed in.
    """
    session = await current_session(request)
    if session is None:
        raise PlatformApiError(401, "login_required", "Sign in first.")
    return session


async def require_admin(request: Request) -> WebSession:
    """
    Dependency: an admin-secret session.

    Args:
        request: The request.

    Returns:
        The admin session.

    Raises:
        PlatformApiError: 401 login_required, or 403 admin_only for a member session.
    """
    session = await require_session(request)
    if not session.is_admin:
        raise PlatformApiError(403, "admin_only", "Only the admin can do this.")
    return session


async def require_member(request: Request) -> Tuple[WebSession, Member]:
    """
    Dependency: a member session and its member.

    Args:
        request: The request.

    Returns:
        (session, member).

    Raises:
        PlatformApiError: 401 login_required, or 403 member_only for an
            admin-secret session.
    """
    session = await require_session(request)
    if session.is_admin or session.member_id is None:
        raise PlatformApiError(403, "member_only", "Sign in with a member key to do this.")
    # resolve() already refused a session of a missing or disabled member.
    member = require_platform().members.get(session.member_id)
    if member is None:
        raise PlatformApiError(401, "login_required", "Sign in first.")
    return session, member


def check_origin(request: Request) -> None:
    """
    Reject a cross-origin request: a present Origin must be the request's own.

    The expected origin is "<scheme>://<Host header>", with the request
    scheme as uvicorn left it (the same one is_secure_request uses). A missing
    Origin (non-browser client) passes; "Origin: null" does not.

    Args:
        request: The request.

    Raises:
        PlatformApiError: 403 bad_origin on a mismatch.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return
    scheme = request.url.scheme
    host = request.headers.get("host", "")
    if not host or origin.lower() != f"{scheme}://{host}".lower():
        logger.warning(f"Rejected a cross-origin {route_label(request)}")
        raise PlatformApiError(403, "bad_origin", "Request origin does not match this site.")


def require_same_origin(request: Request) -> None:
    """
    Dependency for the login endpoints: the Origin check without a session.

    Args:
        request: The request.

    Raises:
        PlatformApiError: 404 not_found when the platform is off, 403 bad_origin.
    """
    require_platform()
    check_origin(request)


def _check_csrf(request: Request, session: WebSession) -> None:
    """
    Compare the X-CSRF-Token header with the session's token in constant time.

    Args:
        request: The request.
        session: The request's session.

    Raises:
        PlatformApiError: 403 bad_csrf when the header is missing or wrong.
    """
    presented = request.headers.get(CSRF_HEADER, "")
    try:
        ok = bool(presented) and hmac.compare_digest(
            presented.encode("utf-8"), session.csrf_token.encode("utf-8")
        )
    except UnicodeEncodeError:
        ok = False
    if not ok:
        logger.warning(f"Rejected {route_label(request)}: missing or wrong CSRF token")
        raise PlatformApiError(403, "bad_csrf", "Reload the page and try again.")


async def _write_session(request: Request) -> WebSession:
    """
    The Origin check, then the session, then the CSRF token.

    Args:
        request: The request.

    Returns:
        The session.

    Raises:
        PlatformApiError: 403 bad_origin, 401 login_required or 403 bad_csrf.
    """
    require_platform()
    check_origin(request)
    session = await require_session(request)
    _check_csrf(request, session)
    return session


async def require_session_write(request: Request) -> WebSession:
    """
    Dependency for a mutating request by any signed-in user.

    Args:
        request: The request.

    Returns:
        The session.

    Raises:
        PlatformApiError: 403 bad_origin, 401 login_required or 403 bad_csrf.
    """
    return await _write_session(request)


async def require_admin_write(request: Request) -> WebSession:
    """
    Dependency for a mutating admin request.

    Args:
        request: The request.

    Returns:
        The admin session.

    Raises:
        PlatformApiError: 403 bad_origin, 401 login_required, 403 bad_csrf
            or 403 admin_only.
    """
    await _write_session(request)
    return await require_admin(request)


async def require_member_write(request: Request) -> Tuple[WebSession, Member]:
    """
    Dependency for a mutating member request.

    Args:
        request: The request.

    Returns:
        (session, member).

    Raises:
        PlatformApiError: 403 bad_origin, 401 login_required, 403 bad_csrf
            or 403 member_only.
    """
    await _write_session(request)
    return await require_member(request)


async def require_metrics_access(request: Request) -> None:
    """
    Dependency guarding GET /metrics.

    With the platform off it allows every request, as before the platform.
    With it on it allows an admin session or "Authorization: Bearer <admin
    secret>". A wrong bearer value counts as a failed admin login for the
    client IP, so /metrics cannot be used to guess the admin secret faster
    than the login page allows.

    Args:
        request: The request.

    Raises:
        PlatformApiError: 429 too_many_attempts, 403 admin_only for a member
            session, 401 login_required otherwise.
    """
    runtime = get_active_runtime()
    if runtime is None:
        if not config.PLATFORM_ENABLED:
            return
        raise PlatformApiError(
            401, "login_required", "The platform is starting; try again shortly."
        )
    presented = bearer_token(request.headers.get("authorization"))
    if presented is not None:
        ip = client_ip(request, runtime.settings)
        retry = runtime.throttle.retry_after(ip, THROTTLE_ADMIN)
        if retry is not None:
            raise too_many_attempts(retry)
        if verify_admin_secret(presented, runtime.settings):
            runtime.throttle.record_success(ip, THROTTLE_ADMIN)
            return
        runtime.throttle.record_failure(ip, THROTTLE_ADMIN)
        logger.warning(f"Rejected a /metrics request with a wrong bearer token from {ip}")
    session = await current_session(request)
    if session is not None and session.is_admin:
        return
    if session is not None:
        raise PlatformApiError(403, "admin_only", "Only the admin can read the metrics.")
    raise PlatformApiError(
        401, "login_required",
        "Sign in as the admin or send the admin secret as a Bearer token.",
    )
