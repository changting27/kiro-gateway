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
Device-code login: add a Kiro account to the pool, or re-authorize one,
through AWS IAM Identity Center run by the gateway itself.

``DeviceFlowManager`` runs one flow per login: it registers a client, starts
the device authorization, polls for the token in a task, then writes the
database and adds the account through the ``AccountRegistry``.

The AWS SSO OIDC client lives in ``kiro.platform.oidc`` and the kiro-cli
database writer in ``kiro.platform.kiro_cli_db``. Their public names are
re-exported here, so imports from this module keep working.

No log line, exception message or repr in this module contains a user code,
device code, token, client id, client secret or invite token. Log lines name
an exception by its type only, never by its text.
"""

import asyncio
import functools
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from loguru import logger

from kiro.auth import KiroAuthManager
from kiro.platform.accounts import (
    SOURCE_ADMIN_LOGIN,
    SOURCE_OWNER_LOGIN,
    AccountRegistry,
    validate_account_name,
)
from kiro.platform.errors import (
    AccountAlreadyInPoolError,
    InviteUsedError,
    OwnerMissingError,
    PlatformInputError,
)
from kiro.platform.invites import InviteService

# Moved out of this module; every public name is re-exported so existing
# imports from kiro.platform.device_auth keep working
from kiro.platform.kiro_cli_db import write_kiro_cli_db
from kiro.platform.oidc import (
    CLIENT_NAME,
    CODE_ACCESS_DENIED,
    CODE_EXPIRED_TOKEN,
    CODE_INVALID_GRANT,
    CODE_INVALID_RESPONSE,
    CODE_NETWORK,
    CODE_SERVER_ERROR,
    DEFAULT_POLL_INTERVAL,
    DEVICE_GRANT_TYPE,
    OIDC_SCOPES,
    AuthorizationPending,
    ClientRegistration,
    DeviceAuthError,
    DeviceAuthorization,
    OidcClient,
    PostJson,
    SlowDown,
    TokenSet,
)
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStoreError, wait_done

__all__ = [
    # Defined here
    "ACCOUNT_DB_NAME",
    "ERROR_ACCOUNT_REMOVED",
    "ERROR_ADD_FAILED",
    "ERROR_ALREADY_IN_POOL",
    "ERROR_INTERNAL",
    "ERROR_INVITE_USED",
    "ERROR_OWNER_MISSING",
    "ERROR_WRITE_FAILED",
    "FINISHED_FLOW_TTL_SECONDS",
    "FINISHING_CLOSE_WAIT_SECONDS",
    "INVALID_GRANT_EXPIRY_MARGIN_SECONDS",
    "INVITE_INVALID",
    "MAX_PENDING_FLOWS",
    "NOT_CONFIGURED_MESSAGE",
    "PURPOSE_ADMIN_ADD",
    "PURPOSE_OWNER_JOIN",
    "PURPOSE_REAUTH",
    "SLOW_DOWN_STEP_SECONDS",
    "STATE_CANCELLED",
    "STATE_EXPIRED",
    "STATE_FAILED",
    "STATE_PENDING",
    "STATE_SUCCEEDED",
    "DeviceFlow",
    "DeviceFlowManager",
    # Re-exported from kiro.platform.oidc
    "CLIENT_NAME",
    "CODE_ACCESS_DENIED",
    "CODE_EXPIRED_TOKEN",
    "CODE_INVALID_GRANT",
    "CODE_INVALID_RESPONSE",
    "CODE_NETWORK",
    "CODE_SERVER_ERROR",
    "DEFAULT_POLL_INTERVAL",
    "DEVICE_GRANT_TYPE",
    "OIDC_SCOPES",
    "AuthorizationPending",
    "ClientRegistration",
    "DeviceAuthError",
    "DeviceAuthorization",
    "OidcClient",
    "PostJson",
    "SlowDown",
    "TokenSet",
    # Re-exported from kiro.platform.kiro_cli_db
    "write_kiro_cli_db",
]

SLOW_DOWN_STEP_SECONDS = 5
MAX_PENDING_FLOWS = 10
FINISHED_FLOW_TTL_SECONDS = 3600
# close() waits this long for flows that are adding their account, then cancels them
FINISHING_CLOSE_WAIT_SECONDS = 15.0
# A reauth takes the account's current auth manager's lock at most this many
# times when the pool keeps swapping the auth manager while it waits
_REAUTH_LOCK_ATTEMPTS = 3
# A reauth cancelled after its write (not by close()) gives up reinitializing
# the account after this long; the next request rebuilds it instead
_REAUTH_REINITIALIZE_TIMEOUT_SECONDS = 10.0

NOT_CONFIGURED_MESSAGE = (
    "Device login is not configured: set PLATFORM_SSO_START_URL, "
    "PLATFORM_SSO_REGION and PLATFORM_PROFILE_ARN."
)
# Invite problems are reported with this fixed text; it never names the token
INVITE_INVALID = "invite_invalid"

PURPOSE_ADMIN_ADD = "admin_add"
PURPOSE_OWNER_JOIN = "owner_join"
PURPOSE_REAUTH = "reauth"
_PURPOSES = (PURPOSE_ADMIN_ADD, PURPOSE_OWNER_JOIN, PURPOSE_REAUTH)

STATE_PENDING = "pending"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_EXPIRED = "expired"
STATE_CANCELLED = "cancelled"

# DeviceFlow.error values set by the manager (besides OIDC error codes)
ERROR_INVITE_USED = "invite_used"
ERROR_ALREADY_IN_POOL = "already_in_pool"
ERROR_OWNER_MISSING = "owner_missing"
ERROR_ADD_FAILED = "add_failed"
ERROR_ACCOUNT_REMOVED = "account_removed"
ERROR_WRITE_FAILED = "write_failed"
ERROR_INTERNAL = "internal_error"

# CreateToken failures the poll loop retries until the device code expires
_RETRIED_POLL_CODES = (CODE_NETWORK, CODE_SERVER_ERROR)
# An invalid_grant this close to expiry (plus one interval) means the code expired
INVALID_GRANT_EXPIRY_MARGIN_SECONDS = 5

# Name of the token database inside each <data_dir>/accounts/<id>/ directory
ACCOUNT_DB_NAME = "data.sqlite3"


@dataclass
class DeviceFlow:
    """
    One device-code login run by the gateway.

    Attributes:
        id: Random flow id.
        purpose: "admin_add", "owner_join" or "reauth".
        actor: Audit actor who started it.
        owner_member_id: Member joining an account (owner_join).
        account_id: Account being re-authorized (reauth).
        name: Label for a new account, or None.
        user_code: Code the user confirms (hidden from repr).
        verification_uri: Page where the user signs in.
        verification_uri_complete: That page with the code filled in (hidden from repr).
        expires_at: Unix time when the device code expires.
        interval: Current seconds between CreateToken calls.
        state: "pending", "succeeded", "failed", "expired" or "cancelled".
        error: Why it failed, or None.
        result_account_id: The added or re-authorized account, on success.
        finished_at: When it left "pending", or None.
    """

    id: str
    purpose: str
    actor: str
    owner_member_id: Optional[int]
    account_id: Optional[int]
    name: Optional[str]
    user_code: str = field(repr=False)
    verification_uri: str
    verification_uri_complete: Optional[str] = field(repr=False)
    expires_at: float
    interval: int
    state: str = STATE_PENDING
    error: Optional[str] = None
    result_account_id: Optional[int] = None
    finished_at: Optional[float] = None
    _invite_token: Optional[str] = field(default=None, repr=False)
    _device_code: str = field(default="", repr=False)

    def public_dict(self) -> Dict[str, Any]:
        """
        Returns:
            What the browser may see: id, state, user_code, verification_uri,
            verification_uri_complete, expires_at and error.
        """
        return {
            "id": self.id,
            "state": self.state,
            "user_code": self.user_code,
            "verification_uri": self.verification_uri,
            "verification_uri_complete": self.verification_uri_complete,
            "expires_at": self.expires_at,
            "error": self.error,
        }


def _flow_key(
    purpose: str, actor: str, owner_member_id: Optional[int], account_id: Optional[int]
) -> Tuple[str, Any]:
    """
    Args:
        purpose: Flow purpose.
        actor: Audit actor.
        owner_member_id: Joining member (owner_join).
        account_id: Account being re-authorized (reauth).

    Returns:
        What must be unique among pending flows: the actor for admin_add,
        the member for owner_join, the account for reauth.
    """
    if purpose == PURPOSE_OWNER_JOIN:
        return (purpose, owner_member_id)
    if purpose == PURPOSE_REAUTH:
        return (purpose, account_id)
    return (purpose, actor)


def _is_id(value: object) -> bool:
    """
    Args:
        value: Candidate row id.

    Returns:
        True for an int that is not a bool.
    """
    return isinstance(value, int) and not isinstance(value, bool)


class DeviceFlowManager:
    """
    Runs device-code logins: one poll task per pending flow.

    Tasks are created in start() on the running loop, never in __init__.
    Once a login has its tokens, the flow is finishing: cancel() no longer
    stops it, and close() waits for it for at most
    FINISHING_CLOSE_WAIT_SECONDS before cancelling it. A cancelled add still
    cleans up, so a written account is never left half added.
    """

    def __init__(
        self,
        settings: PlatformSettings,
        registry: AccountRegistry,
        invites: InviteService,
        *,
        oidc_factory: Callable[[str], OidcClient] = OidcClient,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """
        Args:
            settings: Platform settings (device login configuration).
            registry: Account registry that adds and re-authorizes accounts; its
                accounts_dir is where new token files are written.
            invites: Invite service for owner joins.
            oidc_factory: Builds the OIDC client for a region.
            clock: Time source.
            sleep: Waits between CreateToken calls.
        """
        self._settings = settings
        self._registry = registry
        self._invites = invites
        self._oidc_factory = oidc_factory
        self._clock = clock
        self._sleep = sleep
        self._accounts_dir = registry.accounts_dir
        self._flows: Dict[str, DeviceFlow] = {}
        self._tasks: Dict[str, "asyncio.Task[None]"] = {}
        # Uniqueness keys of start() calls still talking to AWS
        self._reserved: Set[Tuple[str, Any]] = set()
        # Flow ids that have their tokens and are writing the account
        self._finishing: Set[str] = set()
        self._closed = False

    # ------------------------------------------------------------------
    # Starting and looking up flows
    # ------------------------------------------------------------------

    def _prune(self) -> None:
        """Forget flows that finished FINISHED_FLOW_TTL_SECONDS ago or earlier."""
        now = self._clock()
        for flow_id in [
            flow_id for flow_id, flow in self._flows.items()
            if flow.finished_at is not None and now - flow.finished_at >= FINISHED_FLOW_TTL_SECONDS
        ]:
            del self._flows[flow_id]

    def get(self, flow_id: str) -> Optional[DeviceFlow]:
        """
        Args:
            flow_id: Flow id.

        Returns:
            The flow, or None when unknown or finished too long ago.
        """
        self._prune()
        return self._flows.get(flow_id) if isinstance(flow_id, str) else None

    def _pending_keys(self) -> Set[Tuple[str, Any]]:
        """
        Returns:
            Uniqueness keys of pending flows and of starts in progress.
        """
        keys = set(self._reserved)
        for flow in self._flows.values():
            if flow.state == STATE_PENDING:
                keys.add(_flow_key(flow.purpose, flow.actor, flow.owner_member_id, flow.account_id))
        return keys

    def _check_start(
        self,
        purpose: str,
        actor: str,
        owner_member_id: Optional[int],
        account_id: Optional[int],
        name: Optional[str],
    ) -> Optional[str]:
        """
        Check start() arguments that need no I/O.

        Args:
            purpose: Flow purpose.
            actor: Audit actor.
            owner_member_id: Joining member (owner_join).
            account_id: Account to re-authorize (reauth).
            name: Label for a new account.

        Returns:
            The validated label.

        Raises:
            PlatformInputError: For the first failed check.
        """
        if self._closed:
            raise PlatformInputError("Device login is shutting down")
        if purpose not in _PURPOSES:
            raise PlatformInputError("Unknown device login purpose")
        if not isinstance(actor, str) or not actor:
            raise PlatformInputError("A device login needs an actor")
        if not self._settings.device_login_configured:
            raise PlatformInputError(NOT_CONFIGURED_MESSAGE)
        label = validate_account_name(name)
        if purpose == PURPOSE_OWNER_JOIN and not _is_id(owner_member_id):
            raise PlatformInputError("An owner login needs its member")
        if purpose == PURPOSE_REAUTH:
            if not _is_id(account_id):
                raise PlatformInputError("Re-authorization needs an account")
            record = self._registry.get(account_id)
            if record is None:
                raise PlatformInputError("Account not found")
            if not record.gateway_owned:
                raise PlatformInputError(
                    "Only accounts the gateway logged in can be re-authorized here"
                )
        return label

    def _reserve(self, key: Tuple[str, Any]) -> None:
        """
        Reserve a pending-flow slot (synchronously, so concurrent starts cannot both pass).

        Args:
            key: Uniqueness key of the new flow.

        Raises:
            PlatformInputError: Same flow already pending, or too many pending flows.
        """
        self._prune()
        keys = self._pending_keys()
        if key in keys:
            raise PlatformInputError("A login for this is already in progress; finish or cancel it first")
        pending = len(self._reserved) + sum(
            1 for flow in self._flows.values() if flow.state == STATE_PENDING
        )
        if pending >= MAX_PENDING_FLOWS:
            raise PlatformInputError("Too many logins in progress; try again in a few minutes")
        self._reserved.add(key)

    async def _check_invite(self, invite_token: Optional[str], owner_member_id: int) -> None:
        """
        Check an owner's account invite without using it.

        Args:
            invite_token: Plaintext invite token.
            owner_member_id: Member who is joining.

        Raises:
            PlatformInputError: "invite_invalid", or the invite is for another member.
        """
        invite = None
        if isinstance(invite_token, str) and invite_token:
            invite = await self._invites.peek(invite_token, "account")
        if invite is None:
            raise PlatformInputError(INVITE_INVALID)
        if invite.target_member_id != owner_member_id:
            raise PlatformInputError("This invite is for another member")

    async def start(
        self,
        *,
        purpose: str,
        actor: str,
        owner_member_id: Optional[int] = None,
        account_id: Optional[int] = None,
        invite_token: Optional[str] = None,
        name: Optional[str] = None,
    ) -> DeviceFlow:
        """
        Start a device-code login and its poll task.

        Registers one client for this login, starts the device authorization
        and returns the pending flow with the code the user confirms. An owner
        join's invite is checked now and used only when the login succeeds.

        Args:
            purpose: "admin_add", "owner_join" or "reauth".
            actor: Audit actor ("admin" or "member:<id>").
            owner_member_id: Joining member (owner_join).
            account_id: Gateway-owned account to re-authorize (reauth).
            invite_token: Account invite (owner_join).
            name: Label for a new account.

        Returns:
            The pending flow.

        Raises:
            PlatformInputError: Not configured, bad arguments, invalid invite,
                a not gateway-owned account, or a pending-flow limit.
            DeviceAuthError: When AWS refuses or cannot be reached.
        """
        label = self._check_start(purpose, actor, owner_member_id, account_id, name)
        key = _flow_key(purpose, actor, owner_member_id, account_id)
        self._reserve(key)
        try:
            if purpose == PURPOSE_OWNER_JOIN:
                await self._check_invite(invite_token, owner_member_id)
            oidc = self._oidc_factory(self._settings.sso_region)
            try:
                registration = await oidc.register_client()
                authorization = await oidc.start_device_authorization(
                    registration, self._settings.sso_start_url
                )
            except DeviceAuthError as e:
                logger.warning(f"Device login ({purpose}) could not start: {e.code}")
                raise
            if self._closed:
                raise PlatformInputError("Device login is shutting down")
            flow = DeviceFlow(
                id=secrets.token_urlsafe(16),
                purpose=purpose,
                actor=actor,
                owner_member_id=owner_member_id if purpose == PURPOSE_OWNER_JOIN else None,
                account_id=account_id if purpose == PURPOSE_REAUTH else None,
                name=label,
                user_code=authorization.user_code,
                verification_uri=authorization.verification_uri,
                verification_uri_complete=authorization.verification_uri_complete,
                expires_at=authorization.expires_at,
                interval=authorization.interval,
                _invite_token=invite_token if purpose == PURPOSE_OWNER_JOIN else None,
                _device_code=authorization.device_code,
            )
            self._flows[flow.id] = flow
            task = asyncio.get_running_loop().create_task(self._poll(flow, oidc, registration))
            self._tasks[flow.id] = task
            task.add_done_callback(lambda done, flow=flow: self._task_done(flow, done))
        finally:
            self._reserved.discard(key)
        logger.info(f"Device flow {flow.id} ({purpose}) started")
        return flow

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _finish(
        self,
        flow: DeviceFlow,
        state: str,
        error: Optional[str] = None,
        account_id: Optional[int] = None,
    ) -> None:
        """
        End a pending flow and drop its secrets.

        Args:
            flow: The flow.
            state: Final state.
            error: Failure code, or None.
            account_id: The added or re-authorized account, on success.
        """
        if flow.state != STATE_PENDING:
            return
        flow.state = state
        flow.error = error
        flow.result_account_id = account_id
        flow.finished_at = self._clock()
        flow._device_code = ""
        flow._invite_token = None
        outcome = state if error is None else f"{state} ({error})"
        account = f", account {account_id}" if account_id is not None else ""
        logger.info(f"Device flow {flow.id} ({flow.purpose}) {outcome}{account}")

    async def _poll(self, flow: DeviceFlow, oidc: OidcClient, registration: ClientRegistration) -> None:
        """
        Poll CreateToken until the login succeeds, fails or expires.

        A network error or a 5xx answer is retried at the same interval until
        the device code expires. AWS answers invalid_grant, not expired_token,
        for a device code that has just run out (Ruling R41), so an
        invalid_grant at or after ``expires_at - interval -
        INVALID_GRANT_EXPIRY_MARGIN_SECONDS`` ends the flow as expired; an
        earlier one fails it with invalid_grant.

        Args:
            flow: The pending flow.
            oidc: Client for this flow's region.
            registration: The flow's client.
        """
        while flow.state == STATE_PENDING:
            await self._sleep(flow.interval)
            if flow.state != STATE_PENDING:
                return
            if self._clock() >= flow.expires_at:
                self._finish(flow, STATE_EXPIRED)
                return
            try:
                tokens = await oidc.create_token(
                    registration, flow._device_code, expires_at=flow.expires_at
                )
            except AuthorizationPending:
                continue
            except SlowDown:
                flow.interval += SLOW_DOWN_STEP_SECONDS
                logger.debug(f"Device flow {flow.id} ({flow.purpose}): slowing down to {flow.interval}s")
                continue
            except DeviceAuthError as e:
                if e.code in _RETRIED_POLL_CODES:
                    reason = "could not be reached" if e.code == CODE_NETWORK else "had a server error"
                    logger.warning(
                        f"Device flow {flow.id} ({flow.purpose}): AWS {reason}; polling continues"
                    )
                    continue
                expiring = self._clock() >= (
                    flow.expires_at - flow.interval - INVALID_GRANT_EXPIRY_MARGIN_SECONDS
                )
                if e.code == CODE_EXPIRED_TOKEN or (e.code == CODE_INVALID_GRANT and expiring):
                    self._finish(flow, STATE_EXPIRED)
                else:
                    self._finish(flow, STATE_FAILED, e.code)
                return
            if flow.state != STATE_PENDING:
                return
            self._finishing.add(flow.id)
            try:
                await self._complete(flow, registration, tokens)
            finally:
                self._finishing.discard(flow.id)
            return

    async def _complete(
        self, flow: DeviceFlow, registration: ClientRegistration, tokens: TokenSet
    ) -> None:
        """
        Store a finished login: a new account, or new tokens for an existing one.

        Args:
            flow: The flow, still pending.
            registration: The flow's client.
            tokens: The login's tokens.
        """
        if flow.purpose == PURPOSE_REAUTH:
            await self._complete_reauth(flow, registration, tokens)
        else:
            await self._complete_add(flow, registration, tokens)

    async def _write_db(self, path: Path, registration: ClientRegistration, tokens: TokenSet) -> bool:
        """
        Write a token database off the event loop.

        The write thread cannot be stopped, so a cancellation does not end the
        wait: it is held until the thread has ended and then raised, so the
        caller can delete what the thread wrote.

        Args:
            path: Database file.
            registration: The login's client.
            tokens: The login's tokens.

        Returns:
            True when written, False when the file could not be written.

        Raises:
            asyncio.CancelledError: When cancelled, once the write thread has ended.
        """
        written, cancelled = await self._write_db_settled(path, registration, tokens)
        if cancelled:
            raise asyncio.CancelledError()
        return written

    async def _write_db_settled(
        self, path: Path, registration: ClientRegistration, tokens: TokenSet
    ) -> Tuple[bool, bool]:
        """
        Write a token database off the event loop, reporting a cancellation instead of raising it.

        Like _write_db, a cancellation is held until the write thread has
        ended; the caller then settles what the write did and raises
        asyncio.CancelledError itself.

        Args:
            path: Database file.
            registration: The login's client.
            tokens: The login's tokens.

        Returns:
            (written, cancelled): written is True when the file was replaced
            (it holds the new tokens); cancelled is True when the caller was
            cancelled during the write.

        Raises:
            Exception: An unexpected error of the write (not OSError or
                sqlite3.Error), when not cancelled.
        """
        job = asyncio.get_running_loop().run_in_executor(None, functools.partial(
            write_kiro_cli_db, path, registration=registration, tokens=tokens,
            region=self._settings.sso_region, start_url=self._settings.sso_start_url,
            profile_arn=self._settings.profile_arn,
        ))
        cancelled = await wait_done(job)
        if job.cancelled():
            return False, True
        error = job.exception()
        if cancelled:
            return error is None, True
        if isinstance(error, (OSError, sqlite3.Error)):
            logger.error(
                f"Could not write the account database {path.parent.name}/{path.name}: "
                f"{type(error).__name__}"
            )
            return False, False
        if error is not None:
            raise error
        return True, False

    async def _complete_add(
        self, flow: DeviceFlow, registration: ClientRegistration, tokens: TokenSet
    ) -> None:
        """
        Write a new account under <data_dir>/accounts/<uuid>/ and add it to the pool.

        An owner join's invite is used inside the transaction that writes the
        account row, so it is used exactly when the account is added. On any
        failure the new directory is deleted and the flow fails. A refused add
        fails it with invite_used, already_in_pool (a duplicate),
        owner_missing (no such member) or add_failed (any other refusal). A
        cancelled add deletes the directory unless the row was already
        written (see _settle_cancelled_add).

        Args:
            flow: An admin_add or owner_join flow.
            registration: The flow's client.
            tokens: The login's tokens.

        Raises:
            asyncio.CancelledError: When cancelled while adding, after cleaning up.
        """
        directory = self._accounts_dir / uuid.uuid4().hex
        try:
            written = await self._write_db(directory / ACCOUNT_DB_NAME, registration, tokens)
        except asyncio.CancelledError:
            self._settle_cancelled_add(flow, directory)
            raise
        if not written:
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_WRITE_FAILED)
            return
        owner_join = flow.purpose == PURPOSE_OWNER_JOIN
        try:
            record = await self._registry.add_gateway_account(
                directory / ACCOUNT_DB_NAME,
                source=SOURCE_OWNER_LOGIN if owner_join else SOURCE_ADMIN_LOGIN,
                owner_member_id=flow.owner_member_id if owner_join else None,
                name=flow.name,
                reauth_due_at=registration.expires_at,
                actor=flow.actor,
                claim=self._invite_claim(flow) if owner_join else None,
            )
        except asyncio.CancelledError:
            self._settle_cancelled_add(flow, directory)
            raise
        except InviteUsedError:
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_INVITE_USED)
            return
        except AccountAlreadyInPoolError:
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_ALREADY_IN_POOL)
            return
        except OwnerMissingError:
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_OWNER_MISSING)
            return
        except PlatformInputError as e:
            logger.warning(
                f"Device flow {flow.id} ({flow.purpose}): the account was refused ({type(e).__name__})"
            )
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_ADD_FAILED)
            return
        except (sqlite3.Error, PlatformStoreError) as e:
            logger.error(
                f"Device flow {flow.id} ({flow.purpose}): the platform database failed "
                f"({type(e).__name__})"
            )
            self._remove_flow_directory(directory)
            self._finish(flow, STATE_FAILED, ERROR_INTERNAL)
            return
        self._finish(flow, STATE_SUCCEEDED, account_id=record.id)

    def _invite_claim(self, flow: DeviceFlow) -> Callable[[sqlite3.Connection, float], bool]:
        """
        Build the claim that uses an owner join's invite inside the account row's transaction.

        Args:
            flow: An owner_join flow.

        Returns:
            A claim for add_gateway_account that uses the flow's invite inside
            the account row's transaction. It returns True only when the invite
            was usable and names the joining member; on False the transaction
            rolls back, so the invite stays unused.
        """
        token = flow._invite_token or ""
        member_id = flow.owner_member_id
        invites = self._invites

        def claim(conn: sqlite3.Connection, now: float) -> bool:
            invite = invites.claim_in(conn, token, "account", now)
            return invite is not None and invite.target_member_id == member_id

        return claim

    def _settle_cancelled_add(self, flow: DeviceFlow, directory: Path) -> None:
        """
        Settle a new account whose write or add was cancelled.

        The write and the account row's transaction both end before the
        cancellation reaches here (they cannot be stopped midway), so the
        registry's memory is current. When it holds a row for the directory,
        the account was added: it stays and the flow succeeds. Otherwise no row
        was committed, so the invite is still unused, and the directory is
        deleted.

        Args:
            flow: The flow, still pending.
            directory: The flow's new <data_dir>/accounts/<uuid hex>/ directory.
        """
        for record in self._registry.list_records():
            if record.gateway_owned and record.db_path and Path(record.db_path).parent.name == directory.name:
                logger.info(
                    f"Device flow {flow.id} ({flow.purpose}): stopped after account {record.id} was "
                    f"added; the account stays"
                )
                self._finish(flow, STATE_SUCCEEDED, account_id=record.id)
                return
        logger.info(
            f"Device flow {flow.id} ({flow.purpose}): stopped before its account was added; "
            f"deleting the new token file"
        )
        self._remove_flow_directory(directory)
        self._finish(flow, STATE_CANCELLED)

    async def _complete_reauth(
        self, flow: DeviceFlow, registration: ClientRegistration, tokens: TokenSet
    ) -> None:
        """
        Replace a gateway-owned account's token file in place and reinitialize it.

        The file is written only when it resolves inside <data_dir>/accounts/.
        The account can be removed while the file is being written (removal
        then cannot delete the directory, which still holds the temp file);
        in that case the new file is deleted here, so no live token stays on
        disk for an account that is gone. That holds when the task is
        cancelled during the write too (the write ends first). A reauth of a
        live account cancelled after the file was replaced still retires the
        old auth manager and reinitializes the account.

        While the file is written and replaced, the account's current auth
        manager (if initialized) has its lock held, so a refresh it has in
        flight saves to the old file first and cannot overwrite the new one.
        After a successful write that auth manager is retired before the lock
        is released: a token request or refresh waiting for the lock, or
        arriving before reinitialization, raises ValueError (the request fails
        over) and saves nothing. When the pool swaps the auth manager while
        its lock is awaited, the new one's lock is taken instead (see
        _lock_current_auth_manager); every auth manager seen, and one created
        during the write, is retired. The account is reinitialized from the new
        file after the lock is released: by replace_gateway_tokens, or here
        when that fails, is cancelled or raises, so the pool never keeps the
        retired auth manager.

        Args:
            flow: A reauth flow.
            registration: The flow's client.
            tokens: The login's tokens.

        Raises:
            asyncio.CancelledError: When cancelled, after the write has ended.
        """
        account_id = flow.account_id
        record = self._registry.get(account_id) if account_id is not None else None
        if (
            record is None
            or not record.gateway_owned
            or not record.db_path
            or not Path(record.db_path).parent.is_dir()
        ):
            self._finish(flow, STATE_FAILED, ERROR_ACCOUNT_REMOVED)
            return
        db_path = Path(record.db_path)
        if not self._registry.in_accounts_dir(db_path):
            logger.error(
                f"Device flow {flow.id} ({flow.purpose}): account {record.id}'s token file is "
                f"outside the gateway's accounts directory; not writing it"
            )
            self._finish(flow, STATE_FAILED, ERROR_WRITE_FAILED)
            return
        # Hold the old auth manager's lock while the file is replaced: a refresh
        # in flight would otherwise save the old tokens over the new file. Only
        # the write runs under it, and the write never takes that lock. Once the
        # file holds the new login, the old auth manager is retired before the
        # lock is released, so a refresh waiting for it (e.g. a force_refresh
        # after a 403) raises instead of saving the old tokens. Every other auth
        # manager seen for the account (the pool swapped it while the lock was
        # awaited, or created one during the write) is retired too.
        try:
            held, seen = await self._lock_current_auth_manager(flow, record.pool_id)
        except asyncio.CancelledError:
            # Cancelled while waiting for the lock, so nothing was written; a
            # removed account must not keep its token file
            if self._registry.get(record.id) is None:
                self._discard_reauth_write(flow, record.id, db_path)
            raise
        try:
            written, cancelled = await self._write_db_settled(db_path, registration, tokens)
            if written:
                self._retire_auth_managers(flow, record.pool_id, seen)
        finally:
            if held is not None:
                held._lock.release()
        removed = self._registry.get(record.id) is None
        if cancelled:
            # The write has ended. A removed account must not keep the new
            # file; a live one is reinitialized from it (the old auth manager
            # was retired above).
            if removed:
                self._discard_reauth_write(flow, record.id, db_path)
            elif written:
                logger.info(
                    f"Device flow {flow.id} ({flow.purpose}): stopped after account {record.id}'s "
                    f"new token file was written"
                )
                await self._reinitialize_after_reauth(
                    flow, record.id, record.pool_id, cancelled=True
                )
            raise asyncio.CancelledError()
        if removed:
            self._discard_reauth_write(flow, record.id, db_path)
            return
        if not written:
            self._finish(flow, STATE_FAILED, ERROR_WRITE_FAILED)
            return
        # From here the file holds the new login and the old auth manager is
        # retired. Unless replace_gateway_tokens reinitializes the account or
        # the account is gone, it is reinitialized here on every exit (a
        # database error, a cancellation or an unexpected error), so the pool
        # does not keep the retired auth manager. A cancellation bounds that
        # (see _reinitialize_after_reauth).
        settled = False
        stopped = False
        try:
            await self._registry.replace_gateway_tokens(
                record.id, reauth_due_at=registration.expires_at, actor=flow.actor
            )
            settled = True
        except asyncio.CancelledError:
            stopped = True
            raise
        except PlatformInputError:
            settled = True
            self._discard_reauth_write(flow, record.id, db_path)
            return
        except (sqlite3.Error, PlatformStoreError) as e:
            logger.error(
                f"Device flow {flow.id} ({flow.purpose}): the platform database failed "
                f"({type(e).__name__})"
            )
            self._finish(flow, STATE_FAILED, ERROR_INTERNAL)
            return
        finally:
            if not settled and self._registry.get(record.id) is not None:
                await self._reinitialize_after_reauth(
                    flow, record.id, record.pool_id, cancelled=stopped
                )
        self._finish(flow, STATE_SUCCEEDED, account_id=record.id)

    def _current_auth_manager(self, pool_id: str) -> Optional[KiroAuthManager]:
        """
        Get the auth manager an account has in the pool right now.

        Args:
            pool_id: The account's id in the pool.

        Returns:
            The auth manager, or None when the account is not initialized or not in the pool.
        """
        account = self._registry.manager.get_account(pool_id)
        return account.auth_manager if account is not None else None

    async def _lock_current_auth_manager(
        self, flow: DeviceFlow, pool_id: str
    ) -> Tuple[Optional[KiroAuthManager], List[KiroAuthManager]]:
        """
        Take the lock of an account's current auth manager, for a reauth's write.

        The pool can swap the auth manager while the lock is awaited. After
        each acquisition the current one is read again; when it changed, the
        lock is released and the new one's lock is taken instead, at most
        _REAUTH_LOCK_ATTEMPTS times. After the last attempt the reauth goes on
        under the lock it holds (the caller retires every auth manager seen).

        Args:
            flow: The reauth flow.
            pool_id: The account's id in the pool.

        Returns:
            (held, seen): the auth manager whose lock is now held (None when
            the account had none, so no lock is held), and every auth manager
            seen for the account, oldest first.

        Raises:
            asyncio.CancelledError: When cancelled while waiting; no lock is held then.
        """
        seen: List[KiroAuthManager] = []
        while True:
            auth_manager = self._current_auth_manager(pool_id)
            if auth_manager is None:
                return None, seen
            seen.append(auth_manager)
            await auth_manager._lock.acquire()
            if (
                self._current_auth_manager(pool_id) is auth_manager
                or len(seen) >= _REAUTH_LOCK_ATTEMPTS
            ):
                return auth_manager, seen
            auth_manager._lock.release()
            logger.debug(
                f"Device flow {flow.id} ({flow.purpose}): the account's auth manager changed "
                f"while its lock was awaited; taking the new one's lock"
            )

    def _retire_auth_managers(
        self, flow: DeviceFlow, pool_id: str, seen: List[KiroAuthManager]
    ) -> None:
        """
        Retire every auth manager a reauth saw for an account, and the current one.

        Called once the account's token file holds the new login. The current
        auth manager can differ from every one seen: the pool may have created
        it (from the old file) during the write.

        Args:
            flow: The reauth flow.
            pool_id: The account's id in the pool.
            seen: The auth managers seen while taking the lock.
        """
        current = self._current_auth_manager(pool_id)
        retiring = list(seen)
        if current is not None and all(current is not auth_manager for auth_manager in seen):
            logger.info(
                f"Device flow {flow.id} ({flow.purpose}): the account got a new auth manager "
                f"during the write; retiring it too"
            )
            retiring.append(current)
        for auth_manager in retiring:
            auth_manager.retire()

    async def _reinitialize_after_reauth(
        self, flow: DeviceFlow, account_id: int, pool_id: str, *, cancelled: bool = False
    ) -> None:
        """
        Initialize an account again from its new token file, best effort.

        For a reauth that replaced the file (retiring the old auth manager) but
        did not finish through replace_gateway_tokens, which would otherwise
        reinitialize the account. The pool's next request also rebuilds a
        retired auth manager (AccountManager._ensure_initialized), so this only
        saves that request the wait. A failure is logged with the exception
        type only, never raised.

        Reinitializing can make network calls (a token refresh, the model
        list), so a cancelled reauth bounds it: during close() it is skipped,
        keeping shutdown within FINISHING_CLOSE_WAIT_SECONDS, and otherwise it
        is given up after _REAUTH_REINITIALIZE_TIMEOUT_SECONDS.

        Args:
            flow: The reauth flow.
            account_id: The account's row id.
            pool_id: The account's id in the pool.
            cancelled: True when the reauth's task was cancelled.
        """
        if cancelled and self._closed:
            logger.info(
                f"Device flow {flow.id} ({flow.purpose}): stopped by shutdown; account "
                f"{account_id} is rebuilt from its new token file on its next request"
            )
            return
        failed = f"Device flow {flow.id} ({flow.purpose}): account {account_id} could not be reinitialized"
        timeout = _REAUTH_REINITIALIZE_TIMEOUT_SECONDS if cancelled else None
        try:
            initialized = await asyncio.wait_for(
                self._registry.manager.reinitialize_account(pool_id), timeout
            )
        except asyncio.TimeoutError as e:
            logger.warning(f"{failed} in time ({type(e).__name__}); its next request rebuilds it")
            return
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"{failed} from its new token file ({type(e).__name__})")
            return
        if not initialized:
            logger.warning(f"{failed} from its new token file")

    def _discard_reauth_write(self, flow: DeviceFlow, account_id: int, db_path: Path) -> None:
        """
        End a reauth flow whose account was removed during or after the write:
        delete what the write left (through the registry's confined deleter)
        and fail the flow with account_removed.

        Args:
            flow: The reauth flow.
            account_id: The removed account.
            db_path: The token file the flow wrote.
        """
        logger.info(
            f"Device flow {flow.id} ({flow.purpose}): account {account_id} was removed "
            f"while its tokens were written; deleting the new token file"
        )
        self._registry.delete_gateway_files(db_path, account_id=account_id)
        self._finish(flow, STATE_FAILED, ERROR_ACCOUNT_REMOVED)

    def _remove_flow_directory(self, directory: Path) -> None:
        """
        Delete a directory this flow created under <data_dir>/accounts/: its files, then itself.

        Anything else (a path outside that directory, a symlinked directory,
        subdirectories) is left alone.

        Args:
            directory: <data_dir>/accounts/<uuid hex>.
        """
        if directory.parent != self._accounts_dir or directory.is_symlink() or not directory.is_dir():
            return
        try:
            for entry in directory.iterdir():
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
            directory.rmdir()
        except OSError as e:
            logger.warning(f"Could not delete the account directory {directory.name}: {type(e).__name__}")

    def _task_done(self, flow: DeviceFlow, task: "asyncio.Task[None]") -> None:
        """
        Forget a finished poll task; a flow whose task died is marked failed.

        Args:
            flow: The task's flow.
            task: The finished task.
        """
        if self._tasks.get(flow.id) is task:
            del self._tasks[flow.id]
        if task.cancelled():
            self._finish(flow, STATE_CANCELLED)
            return
        error = task.exception()
        if error is not None:
            logger.error(
                f"Device flow {flow.id} ({flow.purpose}) stopped unexpectedly: "
                f"{type(error).__name__}"
            )
            self._finish(flow, STATE_FAILED, ERROR_INTERNAL)

    # ------------------------------------------------------------------
    # Cancelling
    # ------------------------------------------------------------------

    async def cancel(self, flow_id: str) -> bool:
        """
        Cancel one pending flow (not one that is already writing its account).

        Args:
            flow_id: Flow id.

        Returns:
            True if the flow was pending and is now cancelled.
        """
        flow = self._flows.get(flow_id) if isinstance(flow_id, str) else None
        if flow is None or flow.state != STATE_PENDING or flow_id in self._finishing:
            return False
        self._finish(flow, STATE_CANCELLED)
        task = self._tasks.pop(flow_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def close(self) -> None:
        """
        Cancel every pending flow and wait for every poll task. Safe to call twice.

        A flow already adding its account is waited for up to
        FINISHING_CLOSE_WAIT_SECONDS, then cancelled. Its cleanup still runs,
        so no token directory or used invite is left without an account. A
        reauth cancelled here after writing its new token file does not
        reinitialize the account (that can take network calls); its old auth
        manager is retired, so the next request rebuilds it.
        """
        self._closed = True
        tasks = list(self._tasks.values())
        finishing = []
        for flow_id, task in list(self._tasks.items()):
            if flow_id in self._finishing:
                finishing.append(task)
                continue
            flow = self._flows.get(flow_id)
            if flow is not None:
                self._finish(flow, STATE_CANCELLED)
            task.cancel()
        if finishing:
            wait = FINISHING_CLOSE_WAIT_SECONDS
            _, late = await asyncio.wait(finishing, timeout=wait)
            if late:
                logger.warning(
                    f"{len(late)} device login(s) still adding an account after {wait:g}s; cancelling"
                )
                for task in late:
                    task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
