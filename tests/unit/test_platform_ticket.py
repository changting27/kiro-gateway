# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.ticket and the runtime's admit/settle steps.
"""

import asyncio
import contextlib
import math
import sqlite3
import time
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
)
from unittest.mock import AsyncMock, patch

import pytest
from loguru import logger

import kiro.observability as obs
from kiro.observability import ObservabilityMiddleware, enrich_current_metrics
from kiro.platform.api_auth import ApiCaller, set_api_caller
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.runtime import Rejection
from kiro.platform.ticket import (
    PlatformMiddleware,
    RequestTicket,
    bind_ticket,
    current_ticket,
    record_ticket_credits,
    ticket_holder,
    ticket_tracking_available,
)

if TYPE_CHECKING:
    from kiro.platform.members import Member
    from kiro.platform.runtime import PlatformRuntime

pytestmark = pytest.mark.asyncio

# ASGI callables, as the middleware tests use them
Scope = Dict[str, Any]
Receive = Callable[[], Awaitable[Dict[str, Any]]]
Send = Callable[[Dict[str, Any]], Awaitable[None]]


@contextlib.contextmanager
def _capture_logs() -> Iterator[List[Tuple[str, str]]]:
    """
    Capture loguru records as (level, message) tuples.

    Yields:
        List receiving (level name, message) for every record at DEBUG or above.
    """
    records: List[Tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


async def _member_with_key(
    runtime: "PlatformRuntime",
    allowance: Optional[float] = 10.0,
    concurrency: int = 3,
    name: str = "Alice",
) -> Tuple["Member", int]:
    """
    Create a member with a key.

    Args:
        runtime: The runtime whose member service creates the member.
        allowance: Monthly allowance, or None for unlimited.
        concurrency: Concurrency limit.
        name: Member name.

    Returns:
        (member, key_id).
    """
    member = await runtime.members.create_member(
        name, allowance_credits=allowance, concurrency=concurrency, actor="admin"
    )
    key = await runtime.members.issue_key(member.id, actor="admin")
    return member, runtime.members.resolve(key).key_id


def _ticket(member: "Member", key_id: int, **fields: Any) -> RequestTicket:
    """
    Build a ticket for the current month.

    Args:
        member: The ticket's member.
        key_id: The key it authenticated with.
        **fields: RequestTicket fields replacing the defaults.

    Returns:
        The ticket (a streaming chat request unless overridden).
    """
    now = time.time()
    defaults: Dict[str, Any] = dict(
        member_id=member.id,
        member_name=member.name,
        key_id=key_id,
        period=period_of(now),
        started_at=now,
        api="chat",
        model="claude-sonnet-4-5",
        stream=True,
    )
    defaults.update(fields)
    return RequestTicket(**defaults)


async def _add_account_row(runtime: "PlatformRuntime", pool_id: str) -> int:
    """
    Insert an accounts row.

    Args:
        runtime: The runtime whose store to write.
        pool_id: Pool account id of the row.

    Returns:
        The new row's id.
    """

    def write(conn: sqlite3.Connection) -> int:
        """Insert the row in the store's transaction."""
        return conn.execute(
            "INSERT INTO accounts (pool_id, source, entry_json, created_at) "
            "VALUES (?, 'admin_path', '{}', ?)",
            (pool_id, time.time()),
        ).lastrowid

    return await runtime.store.run(write)


class TestRecordTicketCreditsSuccess:
    """Metered credits reaching the ticket."""

    async def test_record_credits_sums_per_account(self) -> None:
        """
        What it does: Records events on two accounts plus invalid values.
        Purpose: Credits are summed per account; bad values are ignored.
        """
        ticket = RequestTicket(
            member_id=1, member_name="Alice", key_id=1, period="2026-11", started_at=0.0
        )
        with ticket_holder():
            bind_ticket(ticket)
            assert current_ticket() is ticket
            record_ticket_credits("acc-a", 1.0)
            record_ticket_credits("acc-a", 2.0)
            record_ticket_credits("acc-b", 1.0)
            for bad in (math.nan, math.inf, -1.0, 0.0, True, "1", None):
                record_ticket_credits("acc-a", bad)
        assert ticket.credits_by_account == {"acc-a": 3.0, "acc-b": 1.0}
        assert current_ticket() is None

    async def test_legacy_account_key_is_none(self) -> None:
        """
        What it does: Records credits without a pool id.
        Purpose: The legacy path's sink records under the None key.
        """
        ticket = RequestTicket(
            member_id=1, member_name="Alice", key_id=1, period="2026-11", started_at=0.0
        )
        with ticket_holder():
            bind_ticket(ticket)
            record_ticket_credits(None, 0.25)
        assert ticket.credits_by_account == {None: 0.25}


class TestRecordTicketCreditsErrors:
    """A ticket nobody would settle is refused."""

    async def test_bind_ticket_without_holder_raises(self) -> None:
        """
        What it does: Binds a ticket with no middleware holder in the context.
        Purpose: A ticket that nobody would settle is a programming error, not silent.
        """
        ticket = RequestTicket(
            member_id=1, member_name="Alice", key_id=1, period="2026-11", started_at=0.0
        )
        with pytest.raises(RuntimeError):
            bind_ticket(ticket)


class TestRecordTicketCreditsEdgeCases:
    """Credits outside an admitted request are ignored."""

    async def test_record_credits_without_ticket_is_noop(self) -> None:
        """
        What it does: Records credits with no holder, then with an empty holder.
        Purpose: Requests outside the platform (platform off, /v1/models) never fail.
        """
        assert ticket_tracking_available() is False
        record_ticket_credits("acc-a", 1.0)
        assert current_ticket() is None
        with ticket_holder():
            assert ticket_tracking_available() is True
            record_ticket_credits("acc-a", 1.0)
            assert current_ticket() is None


class TestSettleSuccess:
    """Writing a finished request's usage."""

    async def test_settle_writes_usage_ledger_and_key_use(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Settles a ticket with credits on a known and an unknown account.
        Purpose: One usage row, the ledger, account_usage and last_used_at are written
        in one go, the in-memory balance follows and the slot is released.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        account_row = await _add_account_row(runtime, "acc-a")
        assert runtime.limiter.try_acquire(member.id, member.concurrency)
        ticket = _ticket(member, key_id, slot_held=True)
        ticket.credits_by_account.update({"acc-a": 1.0, "acc-unknown": 0.5})
        token = obs.request_id_var.set("rid-settle01")
        try:
            before = time.time()
            await runtime.settle(ticket, 200, "completed")
        finally:
            obs.request_id_var.reset(token)

        usage = platform_rows(
            "SELECT period, member_id, account_id, api, model, stream, status, outcome, "
            "credits, request_id, ts FROM usage",
        )
        assert len(usage) == 1
        assert usage[0][:10] == (
            ticket.period, member.id, account_row, "chat", "claude-sonnet-4-5", 1, 200,
            "completed", 1.5, "rid-settle01",
        )
        assert usage[0][10] >= before
        assert platform_rows(
            "SELECT member_id, period, used_credits, extra_credits FROM ledger"
        ) == [(member.id, ticket.period, 1.5, 0.0)]
        assert platform_rows(
            "SELECT account_id, period, member_id, credits FROM account_usage"
        ) == [(account_row, ticket.period, member.id, 1.0)]
        last_used = platform_rows(f"SELECT last_used_at FROM member_keys WHERE id = {key_id}")
        assert last_used[0][0] >= before
        assert runtime.members.key_info(member.id).last_used_at == last_used[0][0]
        assert runtime.ledger.balance(member).used == 1.5
        assert runtime.limiter.in_flight(member.id) == 0
        assert ticket.settled is True

    async def test_settle_accumulates_across_requests(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Settles two tickets for one member.
        Purpose: The ledger row is upserted (summed), never replaced.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        for credits in (1.0, 2.5):
            ticket = _ticket(member, key_id)
            ticket.credits_by_account["acc-a"] = credits
            await runtime.settle(ticket, 200, "completed")
        assert platform_rows("SELECT used_credits FROM ledger") == [(3.5,)]
        assert len(platform_rows("SELECT id FROM usage")) == 2
        assert runtime.ledger.balance(member).used == 3.5

    async def test_settle_without_credits_records_zero(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Settles a ticket that metered nothing (an upstream error).
        Purpose: The request still appears in usage, with 0 credits.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        await runtime.settle(_ticket(member, key_id, stream=False), 502, "error")
        assert platform_rows("SELECT stream, status, outcome, credits FROM usage") == [
            (0, 502, "error", 0.0)
        ]
        assert runtime.ledger.balance(member).used == 0.0


class TestSettleErrors:
    """A failed usage write never leaks the slot or forgives the credits."""

    async def test_settle_store_failure_still_releases_slot(
        self, platform_runtime, monkeypatch
    ) -> None:
        """
        What it does: Settles while the store raises sqlite3.OperationalError.
        Purpose: A failed write must not leak the slot or forgive the credits.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        assert runtime.limiter.try_acquire(member.id, member.concurrency)
        ticket = _ticket(member, key_id, slot_held=True)
        ticket.credits_by_account["acc-a"] = 2.0
        monkeypatch.setattr(
            runtime.store, "run", AsyncMock(side_effect=sqlite3.OperationalError("disk I/O error"))
        )

        with _capture_logs() as logs:
            await runtime.settle(ticket, 200, "completed")

        assert runtime.limiter.in_flight(member.id) == 0
        assert runtime.ledger.balance(member).used == 2.0
        assert ticket.settled is True
        errors = [msg for level, msg in logs if level == "ERROR"]
        assert len(errors) == 1
        assert "Alice" in errors[0]


class TestSettleEdgeCases:
    """Settling twice, and requests arriving while a settle write is slow."""

    async def test_settle_twice_is_noop(self, platform_runtime, platform_rows) -> None:
        """
        What it does: Settles the same ticket twice.
        Purpose: A second call writes nothing and releases no second slot.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        assert runtime.limiter.try_acquire(member.id, 3)
        assert runtime.limiter.try_acquire(member.id, 3)
        ticket = _ticket(member, key_id, slot_held=True)
        ticket.credits_by_account["acc-a"] = 1.0

        await runtime.settle(ticket, 200, "completed")
        await runtime.settle(ticket, 200, "completed")

        assert len(platform_rows("SELECT id FROM usage")) == 1
        assert runtime.ledger.balance(member).used == 1.0
        assert runtime.limiter.in_flight(member.id) == 1

    async def test_request_during_slow_settle_write_is_admitted(
        self, platform_runtime, platform_rows, monkeypatch
    ) -> None:
        """
        What it does: A member with one slot finishes a request whose settle write is
        slow; a second request arrives while the write runs.
        Purpose: The slot is freed before the store write, so the second request is
        admitted instead of getting a concurrency 429; the first write still lands.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime, concurrency=1)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            assert runtime.admit(model="m", stream=True, endpoint="/v1/messages") is None
            first = current_ticket()
        first.credits_by_account["acc-a"] = 1.0
        write_started = asyncio.Event()
        finish_write = asyncio.Event()
        real_run = runtime.store.run

        async def slow_run(fn: Callable[[sqlite3.Connection], Any]) -> Any:
            """Hold the settle write until the test lets it run."""
            write_started.set()
            await finish_write.wait()
            return await real_run(fn)

        monkeypatch.setattr(runtime.store, "run", slow_run)
        settle_task = asyncio.ensure_future(runtime.settle(first, 200, "completed"))
        await asyncio.wait_for(write_started.wait(), 5)
        with ticket_holder():
            rejection = runtime.admit(model="m", stream=True, endpoint="/v1/messages")
            second = current_ticket()
        in_flight_during_write = runtime.limiter.in_flight(member.id)
        finish_write.set()
        await asyncio.wait_for(settle_task, 5)

        assert rejection is None
        assert second is not None and second.slot_held is True
        assert in_flight_during_write == 1
        assert platform_rows("SELECT credits FROM usage") == [(1.0,)]
        monkeypatch.setattr(runtime.store, "run", real_run)
        await runtime.settle(second, 200, "completed")
        assert runtime.limiter.in_flight(member.id) == 0

    async def test_debit_applies_before_slow_settle_write(
        self, platform_runtime, platform_rows, monkeypatch
    ) -> None:
        """
        What it does: A request uses up the member's last credit; another request
        arrives while its settle write is slow (the member has a free slot).
        Purpose: The in-memory debit lands before the store write, so the second
        request gets the allowance 429 instead of running on a stale balance.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime, allowance=1.0, concurrency=2)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            assert runtime.admit(model="m", stream=False, endpoint="/v1/messages") is None
            first = current_ticket()
        first.credits_by_account["acc-a"] = 1.0
        write_started = asyncio.Event()
        finish_write = asyncio.Event()
        real_run = runtime.store.run

        async def slow_run(fn: Callable[[sqlite3.Connection], Any]) -> Any:
            """Hold the settle write until the test lets it run."""
            write_started.set()
            await finish_write.wait()
            return await real_run(fn)

        monkeypatch.setattr(runtime.store, "run", slow_run)
        settle_task = asyncio.ensure_future(runtime.settle(first, 200, "completed"))
        await asyncio.wait_for(write_started.wait(), 5)
        with ticket_holder():
            rejection = runtime.admit(model="m", stream=False, endpoint="/v1/messages")
            assert current_ticket() is None
        finish_write.set()
        await asyncio.wait_for(settle_task, 5)

        assert rejection is not None and rejection.status == 429
        assert "Monthly credit allowance used up (1/1 credits)" in rejection.message
        assert runtime.ledger.balance(member).used == 1.0
        assert platform_rows("SELECT used_credits FROM ledger") == [(1.0,)]
        assert runtime.limiter.in_flight(member.id) == 0


class TestAdmitSuccess:
    """Admission of member requests before they reach Kiro."""

    async def test_admit_skips_without_member_caller(self, platform_runtime) -> None:
        """
        What it does: Admits with no caller, then with a member-less caller.
        Purpose: Admission only applies to member requests.
        """
        with ticket_holder():
            assert platform_runtime.admit(
                model="m", stream=False, endpoint="/v1/chat/completions"
            ) is None
            set_api_caller(ApiCaller(member=None, key_id=None))
            assert platform_runtime.admit(
                model="m", stream=False, endpoint="/v1/chat/completions"
            ) is None
            assert current_ticket() is None

    @pytest.mark.parametrize(
        "endpoint, api",
        [
            ("/v1/chat/completions", "chat"),
            ("/v1/responses", "responses"),
            ("/v1/messages", "messages"),
        ],
    )
    async def test_admit_binds_ticket(self, platform_runtime, endpoint, api) -> None:
        """
        What it does: Admits a member request on each generation endpoint.
        Purpose: The ticket carries the member, key, month, API label and a held slot.
        """
        member, key_id = await _member_with_key(platform_runtime)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            before = time.time()
            assert platform_runtime.admit(model="claude-x", stream=True, endpoint=endpoint) is None
            ticket = current_ticket()
        assert ticket is not None
        assert (ticket.member_id, ticket.member_name, ticket.key_id) == (member.id, "Alice", key_id)
        assert (ticket.api, ticket.model, ticket.stream) == (api, "claude-x", True)
        assert ticket.period == period_of(before)
        assert ticket.started_at >= before
        assert ticket.slot_held is True
        assert platform_runtime.limiter.in_flight(member.id) == 1

    async def test_admit_uses_the_current_member_record(self, platform_runtime) -> None:
        """
        What it does: Raises a member's allowance after the key was resolved.
        Purpose: Admission reads the live member, so an admin's change applies at once.
        """
        member, key_id = await _member_with_key(platform_runtime, allowance=1.0)
        platform_runtime.ledger.apply_debit(member.id, period_of(time.time()), 1.0)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        await platform_runtime.members.update_member(
            member.id, actor="admin", allowance_credits=50.0
        )
        with ticket_holder():
            assert platform_runtime.admit(model="m", stream=False, endpoint="/v1/messages") is None


class TestAdmitErrors:
    """Rejected admissions: no tracking, concurrency limit, allowance used up."""

    async def test_admit_without_holder_fails_closed(self, platform_runtime) -> None:
        """
        What it does: Admits a member request with no PlatformMiddleware holder.
        Purpose: Ruling R8: without settle tracking a slot would leak, so reject with 503.
        """
        member, key_id = await _member_with_key(platform_runtime)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with _capture_logs() as logs:
            rejection = platform_runtime.admit(
                model="m", stream=False, endpoint="/v1/chat/completions"
            )
        assert rejection == Rejection(503, "Platform request tracking is unavailable.", 1)
        assert platform_runtime.limiter.in_flight(member.id) == 0
        assert any(level == "ERROR" for level, _ in logs)

    async def test_admit_concurrency_rejection(self, platform_runtime) -> None:
        """
        What it does: Admits twice for a member whose limit is 1.
        Purpose: The second request gets the concurrency 429 with Retry-After 1.
        """
        member, key_id = await _member_with_key(platform_runtime, concurrency=1)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            assert platform_runtime.admit(model="m", stream=True, endpoint="/v1/messages") is None
        with ticket_holder():
            rejection = platform_runtime.admit(model="m", stream=True, endpoint="/v1/messages")
            assert current_ticket() is None
        assert rejection == Rejection(
            429,
            "Too many concurrent requests for this key (limit 1). Retry when one finishes.",
            1,
        )
        assert platform_runtime.limiter.in_flight(member.id) == 1

    async def test_admit_exhausted_rejection_releases_slot(self, platform_runtime) -> None:
        """
        What it does: Admits a member whose allowance is used up.
        Purpose: 429 with the reset date and seconds until reset; the slot is returned.
        """
        member, key_id = await _member_with_key(platform_runtime, allowance=10.0)
        now = time.time()
        platform_runtime.ledger.apply_debit(member.id, period_of(now), 10.0)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            rejection = platform_runtime.admit(model="m", stream=False, endpoint="/v1/responses")
            assert current_ticket() is None

        reset = next_reset_at(now)
        reset_day = time.strftime("%Y-%m-%d", time.gmtime(reset))
        assert rejection.status == 429
        assert rejection.message == (
            f"Monthly credit allowance used up (10/10 credits). It resets on {reset_day} 00:00 UTC."
        )
        assert abs(rejection.retry_after - math.ceil(reset - now)) <= 2
        assert platform_runtime.limiter.in_flight(member.id) == 0

    async def test_admit_exhausted_message_includes_extra(self, platform_runtime) -> None:
        """
        What it does: Uses up allowance plus extra credits.
        Purpose: The message shows used against allowance + extra.
        """
        member, key_id = await _member_with_key(platform_runtime, allowance=10.0)
        await platform_runtime.ledger.add_extra(member.id, 2.5, actor="admin")
        platform_runtime.ledger.apply_debit(member.id, period_of(time.time()), 12.75)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            rejection = platform_runtime.admit(model="m", stream=False, endpoint="/v1/responses")
        assert "(12.75/12.5 credits)" in rejection.message

    async def test_admit_exhausted_message_formats_large_amounts(self, platform_runtime) -> None:
        """
        What it does: Uses up a million-credit allowance with a fractional extra.
        Purpose: Ruling R13: amounts show at most 2 decimals and never an exponent.
        """
        member, key_id = await _member_with_key(platform_runtime, allowance=1000000.0)
        await platform_runtime.ledger.add_extra(member.id, 0.333, actor="admin")
        platform_runtime.ledger.apply_debit(member.id, period_of(time.time()), 1234567.25)
        set_api_caller(ApiCaller(member=member, key_id=key_id))
        with ticket_holder():
            rejection = platform_runtime.admit(model="m", stream=False, endpoint="/v1/messages")
        assert "(1234567.25/1000000.33 credits)" in rejection.message
        assert "e+" not in rejection.message


class _StepClock:
    """
    A fake clock: returns queued readings in order, then repeats the last one.

    Attributes:
        readings: Values still to return.
        reads: How many times the clock was read.
    """

    def __init__(self, start: float) -> None:
        """
        Args:
            start: The value returned until readings are queued.
        """
        self._last = start
        self.readings: List[float] = []
        self.reads = 0

    def __call__(self) -> float:
        """
        Returns:
            The next queued reading, or the last value returned.
        """
        self.reads += 1
        if self.readings:
            self._last = self.readings.pop(0)
        return self._last


# 2026-12-31 23:59:59.5 UTC and 2027-01-01 00:00:00.5 UTC
_DEC_END = 1798761599.5
_JAN_START = 1798761600.5


class TestAdmitClockEdgeCases:
    """admit() reads the clock once, so a month boundary cannot split its checks."""

    @staticmethod
    async def _runtime(tmp_path: Path, clock: _StepClock) -> "PlatformRuntime":
        """
        Build a runtime on tmp_path whose services share ``clock``.

        Args:
            tmp_path: Test directory.
            clock: The fake clock.

        Returns:
            The runtime (not activated); the caller closes it.
        """
        from kiro.platform.runtime import PlatformRuntime
        from kiro.platform.settings import PlatformSettings

        return await PlatformRuntime.create(
            PlatformSettings.for_tests(tmp_path / "platform"), clock=clock
        )

    async def test_exhausted_member_at_month_end_is_rejected(self, tmp_path) -> None:
        """
        What it does: A member used up December's allowance; the clock moves into
        January between two readings during admission.
        Purpose: The exhaustion check, the reset date and Retry-After all use the one
        reading taken at admission (December), so the request gets the allowance 429
        with Retry-After 1 instead of being admitted and charged to December.
        """
        clock = _StepClock(_DEC_END)
        runtime = await self._runtime(tmp_path, clock)
        try:
            member, key_id = await _member_with_key(runtime, allowance=10.0)
            runtime.ledger.apply_debit(member.id, period_of(_DEC_END), 10.0)
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            clock.readings = [_DEC_END, _JAN_START]
            clock.reads = 0
            with ticket_holder():
                rejection = runtime.admit(model="m", stream=False, endpoint="/v1/messages")
                assert current_ticket() is None
        finally:
            await runtime.close()

        assert clock.reads == 1
        assert rejection == Rejection(
            429,
            "Monthly credit allowance used up (10/10 credits). "
            "It resets on 2027-01-01 00:00 UTC.",
            1,
        )
        assert runtime.limiter.in_flight(member.id) == 0

    async def test_admitted_ticket_uses_the_admission_reading(self, tmp_path) -> None:
        """
        What it does: Admits a member with credits left while the clock moves into
        January between two readings.
        Purpose: The ticket's period and start time come from the single reading the
        allowance check used.
        """
        clock = _StepClock(_DEC_END)
        runtime = await self._runtime(tmp_path, clock)
        try:
            member, key_id = await _member_with_key(runtime, allowance=10.0)
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            clock.readings = [_DEC_END, _JAN_START]
            clock.reads = 0
            with ticket_holder():
                assert runtime.admit(model="m", stream=True, endpoint="/v1/messages") is None
                ticket = current_ticket()
        finally:
            await runtime.close()

        assert clock.reads == 1
        assert (ticket.period, ticket.started_at) == ("2026-12", _DEC_END)


def _scope(path: str = "/v1/chat/completions") -> Dict[str, Any]:
    """A minimal HTTP scope."""
    return {"type": "http", "method": "POST", "path": path, "headers": []}


async def _receive() -> Dict[str, Any]:
    """An empty request body."""
    return {"type": "http.request", "body": b"", "more_body": False}


class _Sent:
    """
    Collects ASGI messages.

    Attributes:
        messages: Every message sent, in order.
    """

    def __init__(self) -> None:
        """Start with no messages."""
        self.messages: List[Dict[str, Any]] = []

    async def __call__(self, message: Dict[str, Any]) -> None:
        """
        Args:
            message: An ASGI message the app sent.
        """
        self.messages.append(message)


async def _respond(send: Send, status: int) -> None:
    """
    Send a complete response with an empty JSON body.

    Args:
        send: The ASGI send callable.
        status: Response status.
    """
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


class TestPlatformMiddlewareSuccess:
    """The middleware binds a holder and settles finished requests."""

    async def test_passes_through_without_runtime(self) -> None:
        """
        What it does: Calls the middleware with no active runtime.
        Purpose: Platform off leaves requests untouched (no holder bound).
        """
        seen: List[bool] = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            seen.append(ticket_tracking_available())
            await _respond(send, 200)

        sent = _Sent()
        await PlatformMiddleware(app)(_scope(), _receive, sent)
        assert seen == [False]
        assert sent.messages[0]["status"] == 200

    async def test_non_http_scope_passes_through(self, platform_runtime) -> None:
        """
        What it does: Sends a lifespan scope through the middleware.
        Purpose: Only HTTP requests get a ticket holder.
        """
        seen: List[bool] = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            seen.append(ticket_tracking_available())

        await PlatformMiddleware(app)({"type": "lifespan"}, _receive, _Sent())
        assert seen == [False]

    async def test_request_without_ticket_writes_nothing(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Runs a request that never binds a ticket (like /v1/models).
        Purpose: Nothing is settled or written.
        """

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            assert ticket_tracking_available() is True
            await _respond(send, 200)

        await PlatformMiddleware(app)(_scope("/v1/models"), _receive, _Sent())
        assert platform_rows("SELECT id FROM usage") == []

    async def test_settles_on_completion_with_metrics_outcome(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Runs Observability -> Platform -> app; the app admits, meters
        credits and marks the metrics outcome.
        Purpose: Ruling R10: the metrics outcome wins; the request id is recorded.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            assert runtime.admit(model="m", stream=True, endpoint="/v1/chat/completions") is None
            record_ticket_credits("acc-a", 1.5)
            await _respond(send, 200)
            enrich_current_metrics(outcome="client_disconnected")

        records: List[Any] = []
        stack = ObservabilityMiddleware(PlatformMiddleware(app))
        with patch.object(obs, "record_request", side_effect=records.append):
            await stack(_scope(), _receive, _Sent())

        rows = platform_rows("SELECT status, outcome, credits, request_id FROM usage")
        assert rows == [(200, "client_disconnected", 1.5, records[0].request_id)]
        assert runtime.limiter.in_flight(member.id) == 0

    async def test_settles_with_status_outcome_without_metrics(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Runs the middleware without Observability; the app answers 429.
        Purpose: Without a metrics record the outcome comes from the status.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            assert runtime.admit(model="m", stream=False, endpoint="/v1/messages") is None
            await _respond(send, 503)

        await PlatformMiddleware(app)(_scope("/v1/messages"), _receive, _Sent())
        assert platform_rows("SELECT api, status, outcome, request_id FROM usage") == [
            ("messages", 503, "error", "-")
        ]


class TestPlatformMiddlewareErrors:
    """Settle still runs when the app raises."""

    async def test_settles_when_app_raises(self, platform_runtime, platform_rows) -> None:
        """
        What it does: The app binds a ticket and raises.
        Purpose: The error propagates, but the request is settled and the slot freed.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            assert runtime.admit(model="m", stream=False, endpoint="/v1/responses") is None
            record_ticket_credits("acc-a", 0.5)
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await PlatformMiddleware(app)(_scope("/v1/responses"), _receive, _Sent())

        assert platform_rows("SELECT status, outcome, credits FROM usage") == [
            (None, "error", 0.5)
        ]
        assert runtime.limiter.in_flight(member.id) == 0


class TestPlatformMiddlewareEdgeCases:
    """Cancellation and misbehaving apps cannot skip or skew settle."""

    async def test_settles_when_cancelled(self, platform_runtime, platform_rows) -> None:
        """
        What it does: Cancels the request task while the app is waiting.
        Purpose: Cancellation cannot skip settle: credits are debited, the slot freed.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        waiting = asyncio.Event()

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            assert runtime.admit(model="m", stream=True, endpoint="/v1/messages") is None
            record_ticket_credits("acc-a", 2.0)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            waiting.set()
            await asyncio.Event().wait()

        task = asyncio.ensure_future(PlatformMiddleware(app)(_scope(), _receive, _Sent()))
        await asyncio.wait_for(waiting.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert platform_rows("SELECT status, outcome, credits FROM usage") == [
            (200, "client_disconnected", 2.0)
        ]
        assert runtime.ledger.balance(member).used == 2.0
        assert runtime.limiter.in_flight(member.id) == 0

    async def test_settle_is_shielded_from_cancel_scope(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: Cancels an anyio task group around the request (Starlette's
        way of cancelling); anyio keeps re-delivering the cancellation at every await.
        Purpose: The shielded settle still writes the usage row and the ledger.
        """
        import anyio

        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)
        waiting = asyncio.Event()

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            assert runtime.admit(model="m", stream=True, endpoint="/v1/messages") is None
            record_ticket_credits("acc-a", 1.0)
            waiting.set()
            await asyncio.Event().wait()

        async with anyio.create_task_group() as group:
            group.start_soon(PlatformMiddleware(app), _scope(), _receive, _Sent())
            await asyncio.wait_for(waiting.wait(), 5)
            group.cancel_scope.cancel()

        assert platform_rows("SELECT outcome, credits FROM usage") == [
            ("client_disconnected", 1.0)
        ]
        assert platform_rows("SELECT used_credits FROM ledger") == [(1.0,)]
        assert runtime.limiter.in_flight(member.id) == 0

    async def test_status_is_the_first_response_start(
        self, platform_runtime, platform_rows
    ) -> None:
        """
        What it does: The app sends a response start twice (a misbehaving app).
        Purpose: The recorded status is the one the client saw first.
        """
        runtime = platform_runtime
        member, key_id = await _member_with_key(runtime)

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            """The app under the middleware for this test."""
            set_api_caller(ApiCaller(member=member, key_id=key_id))
            assert runtime.admit(model="m", stream=False, endpoint="/v1/messages") is None
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.start", "status": 500, "headers": []})

        await PlatformMiddleware(app)(_scope(), _receive, _Sent())
        assert platform_rows("SELECT status FROM usage") == [(200,)]
