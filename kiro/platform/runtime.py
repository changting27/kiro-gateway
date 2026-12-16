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
Platform runtime: builds and owns the platform services, and runs the daily
maintenance (database snapshot, usage-row and web-session purges).

No service created here may hold a loop-bound object (asyncio.Lock, Event or
Task) after create(); those are created lazily on the running loop.
"""

import asyncio
import datetime
import math
import sqlite3
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Awaitable, Callable, Dict, FrozenSet, Optional, Set

from loguru import logger

from kiro import config
from kiro.observability import get_request_id
from kiro.platform.accounts import AccountRegistry
from kiro.platform.active import get_active_runtime, set_active_runtime
from kiro.platform.allowance import ConcurrencyLimiter, Ledger, format_credits, record_debit
from kiro.platform.api_auth import current_api_caller
from kiro.platform.device_auth import DeviceFlowManager
from kiro.platform.invites import InviteService
from kiro.platform.members import MAX_CONCURRENCY, MemberService, mark_key_used
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.sessions import LoginThrottle, SessionService
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStore, PlatformStoreError
from kiro.platform.team_mode import DebugModeControl
from kiro.platform.ticket import RequestTicket, bind_ticket, ticket_tracking_available
from kiro.platform.usage import purge_usage

if TYPE_CHECKING:
    from kiro.account_manager import AccountManager

__all__ = [
    "MAINTENANCE_INTERVAL_SECONDS",
    "PlatformRuntime",
    "Rejection",
    "get_active_runtime",
    "set_active_runtime",
    "start_platform",
]

# Usage-row API label for each generation endpoint.
_API_LABELS: Dict[str, str] = {
    "/v1/chat/completions": "chat",
    "/v1/responses": "responses",
    "/v1/messages": "messages",
}

TRACKING_UNAVAILABLE_MESSAGE = "Platform request tracking is unavailable."

# OIDC error code that means the account's login was revoked or expired
REAUTH_ERROR_CODE = "invalid_grant"

# Seconds between two maintenance rounds; the first runs at startup. The
# snapshot is written once per UTC day, so hourly rounds catch a new day soon.
MAINTENANCE_INTERVAL_SECONDS = 3600

SECONDS_PER_DAY = 86400

# Errors one maintenance step logs and survives
_MAINTENANCE_ERRORS = (sqlite3.Error, OSError, PlatformStoreError)


@dataclass(frozen=True)
class Rejection:
    """
    Why a member request was not admitted.

    Attributes:
        status: HTTP status to return.
        message: Message for the client.
        retry_after: Seconds for the Retry-After header.
    """

    status: int
    message: str
    retry_after: int


@dataclass
class PlatformRuntime:
    """
    The platform services of one process.

    ``team_mode`` is the effective team mode (team_mode_active()), fixed at
    start. ``allowed_hosts`` holds the host names the web UI and /metrics
    answer to (team_mode.allowed_hosts()); None turns that Host check off.
    ``registry`` and ``device_flows`` are None until attach_pool()
    connects the account pool. ``maintenance_sleep`` waits between maintenance
    rounds (tests replace it).
    """

    settings: PlatformSettings
    store: PlatformStore
    members: MemberService
    invites: InviteService
    ledger: Ledger
    limiter: ConcurrencyLimiter
    sessions: SessionService
    throttle: LoginThrottle
    debug_mode: DebugModeControl
    team_mode: bool = False
    allowed_hosts: Optional[FrozenSet[str]] = None
    clock: Callable[[], float] = field(default=time.time)
    maintenance_sleep: Callable[[float], Awaitable[None]] = field(
        default=asyncio.sleep, repr=False
    )
    registry: Optional[AccountRegistry] = None
    device_flows: Optional[DeviceFlowManager] = None
    # mark_reauth_needed tasks started by the auth-failure listener, until done
    _auth_tasks: Set["asyncio.Task[None]"] = field(default_factory=set, repr=False)
    # The maintenance loop, from start_maintenance() until stop_maintenance()
    _maintenance_task: Optional["asyncio.Task[None]"] = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    @classmethod
    async def create(
        cls,
        settings: PlatformSettings,
        clock: Callable[[], float] = time.time,
        *,
        team_mode: bool = False,
        allowed_hosts: Optional[FrozenSet[str]] = None,
    ) -> "PlatformRuntime":
        """
        Open the store, build the services and create the bootstrap admin.

        Admin web sessions are signed out when PLATFORM_ADMIN_SECRET changed
        since the last start (checked against its scrypt fingerprint). On any
        error after the store opened, the store is closed before it propagates.

        Args:
            settings: Platform settings.
            clock: Time source.
            team_mode: Whether team mode is active (team_mode_active()); in
                team mode debug logging starts off whatever DEBUG_MODE says.
            allowed_hosts: Host allow-list of the web UI and /metrics
                (team_mode.allowed_hosts()), or None for no Host check.

        Returns:
            A ready runtime.

        Raises:
            PlatformStoreError: If the database was written by a newer gateway version.
            PlatformInputError: If PROXY_API_KEY cannot become the bootstrap admin's key.
            OSError: If the data directory or database file cannot be created.
            sqlite3.Error: If SQLite cannot open or write the database.
            RuntimeError: If this Python has no hashlib.scrypt.
        """
        store = PlatformStore(settings.data_dir / "platform.db")
        await store.open()
        try:
            members = await MemberService.create(store, clock)
            invites = InviteService(store, clock)
            # The migrated PROXY_API_KEY often serves several clients at once,
            # so the bootstrap admin gets the highest limit, not the member default
            await members.ensure_bootstrap_admin(settings.proxy_api_key, MAX_CONCURRENCY)
            ledger = await Ledger.create(store, clock)
            sessions = SessionService(store, members, clock)
            await sessions.sign_out_admins_on_secret_change(settings.admin_secret)
        except BaseException:
            await store.close()
            raise
        return cls(
            settings=settings,
            store=store,
            members=members,
            invites=invites,
            ledger=ledger,
            limiter=ConcurrencyLimiter(),
            sessions=sessions,
            throttle=LoginThrottle(clock),
            debug_mode=DebugModeControl(config.DEBUG_MODE, team_mode),
            team_mode=team_mode,
            allowed_hosts=allowed_hosts,
            clock=clock,
        )

    async def attach_pool(self, manager: "AccountManager") -> None:
        """
        Connect the account pool: build the registry, sync it with the manager,
        install the selection policy and the auth-failure listener, and build
        the device-flow manager (it starts no task until a flow starts).

        Args:
            manager: The AccountManager, after load_credentials().
        """
        registry = await AccountRegistry.create(self.store, manager, self.clock)
        await registry.sync()
        self.registry = registry
        self.device_flows = DeviceFlowManager(
            self.settings, registry, self.invites, clock=self.clock
        )
        manager.set_selection_policy(registry.is_eligible)
        manager.set_auth_failure_listener(self._on_auth_failure)
        logger.info(f"Account registry attached ({len(registry.list_records())} account(s))")

    def _on_auth_failure(self, pool_id: str, error_code: Optional[str]) -> None:
        """
        Auth-failure listener: an invalid_grant marks the account as needing
        re-authorization, in a task on the running loop.

        Args:
            pool_id: Pool account whose credentials failed.
            error_code: OIDC error code, or None.

        Raises:
            RuntimeError: When called outside a running event loop (the
                manager logs and swallows it).
        """
        registry = self.registry
        if error_code != REAUTH_ERROR_CODE or registry is None or self._closed:
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(registry.mark_reauth_needed(pool_id))
        self._auth_tasks.add(task)
        task.add_done_callback(self._auth_task_done)

    def _auth_task_done(self, task: "asyncio.Task[None]") -> None:
        """
        Forget a finished listener task and log its failure, if any.

        Args:
            task: The finished task.
        """
        self._auth_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(f"Could not mark an account as needing re-authorization: {error}")

    def pending_auth_tasks(self) -> int:
        """
        Returns:
            Listener tasks that have not finished yet.
        """
        return len(self._auth_tasks)

    # --- Daily maintenance ---

    def start_maintenance(self) -> None:
        """
        Start the maintenance loop on the running event loop: one round now,
        then one every MAINTENANCE_INTERVAL_SECONDS. Does nothing while the
        loop runs or after close().

        Raises:
            RuntimeError: When called outside a running event loop.
        """
        if self._closed or (
            self._maintenance_task is not None and not self._maintenance_task.done()
        ):
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._maintenance_loop(), name="platform-maintenance")
        task.add_done_callback(self._maintenance_task_done)
        self._maintenance_task = task
        logger.info(
            f"Platform maintenance started (every {MAINTENANCE_INTERVAL_SECONDS} s: "
            f"snapshot, usage purge, session purge)"
        )

    async def stop_maintenance(self) -> None:
        """
        Cancel the maintenance loop and wait for it to end. Safe to call twice.
        """
        task, self._maintenance_task = self._maintenance_task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        logger.debug("Platform maintenance stopped")

    def _maintenance_task_done(self, task: "asyncio.Task[None]") -> None:
        """
        Log a maintenance loop that ended with an unexpected error.

        Args:
            task: The finished task.
        """
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(f"Platform maintenance stopped after an unexpected error: {error!r}")

    async def _maintenance_loop(self) -> None:
        """
        Run maintenance rounds until cancelled.
        """
        while True:
            await self.run_maintenance()
            await self.maintenance_sleep(MAINTENANCE_INTERVAL_SECONDS)

    async def run_maintenance(self) -> None:
        """
        One maintenance round: snapshot the database (once per UTC day), delete
        usage rows older than usage_retention_days and delete expired web
        sessions. Each step logs its own database or file error and the next
        step still runs; any other exception propagates.
        """
        now = self.clock()
        day = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
        try:
            path = await self.store.snapshot(
                self.settings.data_dir / "snapshots", self.settings.snapshot_keep, day
            )
        except _MAINTENANCE_ERRORS as exc:
            logger.error(f"Platform maintenance: database snapshot failed: {exc}")
        else:
            if path is not None:
                logger.info(f"Platform database snapshot written: {path.name}")

        cutoff = now - self.settings.usage_retention_days * SECONDS_PER_DAY
        try:
            await purge_usage(self.store, older_than=cutoff)
        except _MAINTENANCE_ERRORS as exc:
            logger.error(f"Platform maintenance: usage purge failed: {exc}")

        try:
            await self.sessions.purge_expired()
        except _MAINTENANCE_ERRORS as exc:
            logger.error(f"Platform maintenance: web session purge failed: {exc}")

    async def close(self) -> None:
        """
        Stop the maintenance loop, close the device flows, cancel pending
        listener tasks and close the store. Safe to call twice.
        """
        self._closed = True
        await self.stop_maintenance()
        if self.device_flows is not None:
            await self.device_flows.close()
        tasks = list(self._auth_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.store.close()

    def admit(self, *, model: str, stream: bool, endpoint: str) -> Optional[Rejection]:
        """
        Admit a member request: take a concurrency slot and check the allowance.

        Runs synchronously on the event loop, so the check and the slot it
        takes cannot interleave with another request. Requests without a
        member caller (platform off) are not checked.

        Args:
            model: Client-requested model.
            stream: Whether the client asked for streaming.
            endpoint: Request path, e.g. "/v1/messages".

        Returns:
            None when admitted (a ticket is bound) or not a member request;
            otherwise why the request is rejected.
        """
        caller = current_api_caller()
        if caller is None or caller.member is None:
            return None
        member = self.members.get(caller.member.id) or caller.member
        if not ticket_tracking_available():
            logger.error(
                f"Rejecting request of member '{member.name}': PlatformMiddleware is not "
                f"installed, so its usage could not be recorded"
            )
            return Rejection(503, TRACKING_UNAVAILABLE_MESSAGE, 1)

        if not self.limiter.try_acquire(member.id, member.concurrency):
            logger.info(
                f"Member '{member.name}' is at its concurrency limit "
                f"({member.concurrency}); returning 429"
            )
            return Rejection(
                429,
                f"Too many concurrent requests for this key (limit {member.concurrency}). "
                f"Retry when one finishes.",
                1,
            )

        now = self.clock()
        balance = self.ledger.balance(member, now=now)
        if balance.exhausted:
            self.limiter.release(member.id, member.name)
            used = format_credits(balance.used)
            limit = format_credits((balance.allowance or 0.0) + balance.extra)
            reset_at = next_reset_at(now)
            reset_day = datetime.datetime.fromtimestamp(
                reset_at, datetime.timezone.utc
            ).strftime("%Y-%m-%d")
            logger.info(
                f"Member '{member.name}' has used its monthly allowance "
                f"({used}/{limit} credits); returning 429"
            )
            return Rejection(
                429,
                f"Monthly credit allowance used up ({used}/{limit} credits). "
                f"It resets on {reset_day} 00:00 UTC.",
                max(1, math.ceil(reset_at - now)),
            )

        bind_ticket(
            RequestTicket(
                member_id=member.id,
                member_name=member.name,
                key_id=caller.key_id,
                period=period_of(now),
                started_at=now,
                api=_API_LABELS.get(endpoint),
                model=model,
                stream=stream,
                slot_held=True,
            )
        )
        return None

    async def settle(
        self, ticket: RequestTicket, status: Optional[int], outcome: Optional[str]
    ) -> None:
        """
        Record a finished request and free its slot. A second call is a no-op.

        The in-memory ledger is debited and the slot released first, on the
        event loop before the store write, so a request arriving during the
        write sees the new balance and can take the slot. Then one transaction
        adds the credits to the ledger and to account_usage (for pool accounts
        known to the registry), writes one usage row and stamps the key's last
        use. After the commit the registry's in-memory per-account usage is
        updated. A failed write is logged; the in-memory debit stays.

        Args:
            ticket: The request's ticket.
            status: First response status sent, or None.
            outcome: Request outcome (OUTCOME_* value).
        """
        if ticket.settled:
            return
        ticket.settled = True
        total = math.fsum(ticket.credits_by_account.values())
        now = self.clock()
        request_id = get_request_id()
        self.ledger.apply_debit(ticket.member_id, ticket.period, total)
        if ticket.slot_held:
            ticket.slot_held = False
            self.limiter.release(ticket.member_id, ticket.member_name)

        def write(conn: sqlite3.Connection) -> None:
            pool_ids = [pool_id for pool_id in ticket.credits_by_account if pool_id is not None]
            known: Dict[str, int] = {}
            if pool_ids:
                marks = ", ".join("?" for _ in pool_ids)
                known = dict(
                    conn.execute(
                        f"SELECT pool_id, id FROM accounts WHERE pool_id IN ({marks})", pool_ids
                    ).fetchall()
                )
            record_debit(conn, ticket.member_id, ticket.period, total)
            account_id: Optional[int] = None
            top_credits = 0.0
            for pool_id, credits in ticket.credits_by_account.items():
                row_id = known.get(pool_id) if pool_id is not None else None
                if row_id is None:
                    continue
                conn.execute(
                    "INSERT INTO account_usage (account_id, period, member_id, credits) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (account_id, period, member_id) "
                    "DO UPDATE SET credits = credits + excluded.credits",
                    (row_id, ticket.period, ticket.member_id, credits),
                )
                if credits > top_credits:
                    account_id, top_credits = row_id, credits
            conn.execute(
                "INSERT INTO usage (ts, period, member_id, account_id, api, model, stream, "
                "status, outcome, credits, request_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now, ticket.period, ticket.member_id, account_id, ticket.api, ticket.model,
                    None if ticket.stream is None else int(ticket.stream),
                    status, outcome, total, request_id,
                ),
            )
            mark_key_used(conn, ticket.key_id, now)

        try:
            await self.store.run(write)
        except (sqlite3.Error, PlatformStoreError) as exc:
            logger.error(
                f"Could not record usage of member '{ticket.member_name}' "
                f"({total:g} credits, status {status}): {exc}"
            )
        else:
            self.members.note_key_used(ticket.key_id, now)
            if self.registry is not None:
                for pool_id, credits in ticket.credits_by_account.items():
                    if pool_id is not None:
                        self.registry.apply_usage(pool_id, ticket.period, ticket.member_id, credits)


async def start_platform(
    settings: PlatformSettings,
    *,
    team_mode: bool = False,
    allowed_hosts: Optional[FrozenSet[str]] = None,
) -> PlatformRuntime:
    """
    Create the runtime, activate it and warn about a stale proxy key.

    If anything after activation raises, the runtime is deactivated and closed
    before the error propagates.

    Args:
        settings: Validated platform settings.
        team_mode: Whether team mode is active (team_mode_active()).
        allowed_hosts: Host allow-list of the web UI and /metrics
            (team_mode.allowed_hosts()), or None for no Host check.

    Returns:
        The active runtime.

    Raises:
        PlatformStoreError: If the database was written by a newer gateway version.
        PlatformInputError: If PROXY_API_KEY cannot become the bootstrap admin's key.
        OSError: If the data directory or database file cannot be created.
        sqlite3.Error: If SQLite cannot open or write the database.
        RuntimeError: If this Python has no hashlib.scrypt.
    """
    runtime = await PlatformRuntime.create(
        settings, team_mode=team_mode, allowed_hosts=allowed_hosts
    )
    set_active_runtime(runtime)
    try:
        if runtime.members.resolve(settings.proxy_api_key) is None and any(
            m.role == "admin" for m in runtime.members.list_members()
        ):
            logger.warning(
                "PROXY_API_KEY does not resolve to a member key, so clients using it will get "
                "401. Get the admin member a new key (re-invite it on the Members page and "
                "open the link, or reset the key on its usage page) and update those clients."
            )
        logger.info("Platform runtime started")
    except BaseException:
        set_active_runtime(None)
        await runtime.close()
        raise
    return runtime
