# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.periods and kiro.platform.allowance.
"""

import math
import sqlite3
from pathlib import Path
from typing import AsyncIterator, List, Optional

import pytest
import pytest_asyncio
from loguru import logger

from kiro.platform.allowance import (
    Balance,
    ConcurrencyLimiter,
    Ledger,
    format_credits,
    record_debit,
)
from kiro.platform.audit import list_audit
from kiro.platform.errors import PlatformInputError
from kiro.platform.members import Member, MemberService
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.store import PlatformStore

NOV_15 = 1794700800.0  # 2026-11-15 00:00 UTC
DEC_01 = 1796083200.0  # 2026-12-01 00:00 UTC
JAN_01 = 1798761600.0  # 2027-01-01 00:00 UTC


class _Clock:
    """A settable time source."""

    def __init__(self, now: float) -> None:
        """
        Args:
            now: Initial Unix time.
        """
        self.now = now

    def __call__(self) -> float:
        """
        Returns:
            The current fake time.
        """
        return self.now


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


@pytest.fixture
def clock() -> _Clock:
    """A clock set to the middle of November 2026."""
    return _Clock(NOV_15)


async def _member(
    store: PlatformStore, allowance: Optional[float], name: str = "Alice"
) -> Member:
    """
    Create a member in the store.

    Args:
        store: Open store.
        allowance: Monthly allowance, or None for unlimited.
        name: Member name.

    Returns:
        The new member (concurrency 3).
    """
    service = await MemberService.create(store)
    return await service.create_member(
        name, allowance_credits=allowance, concurrency=3, actor="admin"
    )


class TestPeriods:
    """UTC calendar-month helpers."""

    def test_period_of_and_next_reset(self) -> None:
        """
        What it does: Checks the month label and next reset around boundaries.
        Purpose: The month is the UTC calendar month and resets on the 1st 00:00 UTC.
        """
        assert period_of(1796083199.0) == "2026-11"
        assert period_of(DEC_01) == "2026-12"
        assert next_reset_at(1796083199.0) == DEC_01
        assert next_reset_at(DEC_01) == JAN_01
        assert next_reset_at(NOV_15) == DEC_01

    def test_december_rolls_the_year(self) -> None:
        """
        What it does: Checks the last second of December and the first of January.
        Purpose: December's reset is January 1st of the next year.
        """
        assert period_of(JAN_01 - 1) == "2026-12"
        assert next_reset_at(JAN_01 - 1) == JAN_01
        assert period_of(JAN_01) == "2027-01"
        assert next_reset_at(JAN_01) == 1801440000.0  # 2027-02-01 00:00 UTC

    def test_reset_is_strictly_after(self) -> None:
        """
        What it does: Asks for the reset at exactly a month boundary.
        Purpose: At 00:00 on the 1st the reset is the next month, never "now".
        """
        assert next_reset_at(DEC_01) > DEC_01
        assert next_reset_at(DEC_01 + 0.5) == JAN_01


class TestFormatCredits:
    """Credit amounts in messages."""

    @pytest.mark.parametrize(
        "value, expected",
        [(10, "10"), (1.5, "1.5"), (1234567.25, "1234567.25"), (0.333, "0.33")],
    )
    def test_format_credits_examples(self, value, expected) -> None:
        """
        What it does: Formats the ruling's four examples.
        Purpose: At most 2 decimals, trailing zeros trimmed, never an exponent.
        """
        assert format_credits(value) == expected

    @pytest.mark.parametrize(
        "value, expected",
        [(0.0, "0"), (0.001, "0"), (-0.001, "0"), (100.0, "100"), (1e20, "100000000000000000000")],
    )
    def test_format_credits_edges(self, value, expected) -> None:
        """
        What it does: Formats zero, amounts that round to zero, round hundreds and 1e20.
        Purpose: Integer zeros are kept, "-0" never appears and huge values stay plain.
        """
        text = format_credits(value)
        assert text == expected
        assert "e" not in text


class TestBalance:
    """The Balance value."""

    def test_remaining(self) -> None:
        """
        What it does: Computes remaining for limited, overdrawn and unlimited balances.
        Purpose: remaining is allowance + extra - used, floored at 0; None if unlimited.
        """
        assert Balance("2026-11", 4.0, 2.0, 10.0).remaining == 8.0
        assert Balance("2026-11", 15.0, 0.0, 10.0).remaining == 0.0
        assert Balance("2026-11", 1e9, 0.0, None).remaining is None

    def test_exhausted(self) -> None:
        """
        What it does: Checks exhausted below, at and above allowance + extra, and unlimited.
        Purpose: A balance is exhausted exactly when used >= allowance + extra.
        """
        assert Balance("2026-11", 11.9, 2.0, 10.0).exhausted is False
        assert Balance("2026-11", 12.0, 2.0, 10.0).exhausted is True
        assert Balance("2026-11", 0.0, 0.0, 0.0).exhausted is True
        assert Balance("2026-11", 1e9, 0.0, None).exhausted is False


@pytest.mark.asyncio
class TestLedgerSuccess:
    """Monthly used and extra credits."""

    async def test_unlimited_member_never_exhausted(self, store, clock) -> None:
        """
        What it does: Debits 1e9 credits from a member with no allowance.
        Purpose: Unlimited members are never exhausted and have no remaining value.
        """
        member = await _member(store, None)
        ledger = await Ledger.create(store, clock)
        ledger.apply_debit(member.id, "2026-11", 1e9)

        assert ledger.is_exhausted(member) is False
        balance = ledger.balance(member)
        assert balance.used == 1e9
        assert balance.remaining is None

    async def test_extra_raises_the_limit(self, store, clock) -> None:
        """
        What it does: Uses up an allowance, adds extra credits, uses those up too.
        Purpose: A member is exhausted exactly when used >= allowance + extra.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        ledger.apply_debit(member.id, "2026-11", 10.0)
        assert ledger.is_exhausted(member) is True
        assert ledger.balance(member).remaining == 0.0

        balance = await ledger.add_extra(member.id, 5, actor="admin")
        assert balance == Balance("2026-11", 10.0, 5.0, 10.0)
        assert ledger.is_exhausted(member) is False
        assert ledger.balance(member).remaining == 5.0

        ledger.apply_debit(member.id, "2026-11", 4.5)
        assert ledger.is_exhausted(member) is False
        ledger.apply_debit(member.id, "2026-11", 0.5)
        assert ledger.balance(member).used == 15.0
        assert ledger.is_exhausted(member) is True

    async def test_zero_allowance_is_exhausted_at_once(self, store, clock) -> None:
        """
        What it does: Checks a member whose allowance is 0.
        Purpose: 0 >= 0, so the member cannot start a request until given extra.
        """
        member = await _member(store, 0.0)
        ledger = await Ledger.create(store, clock)
        assert ledger.is_exhausted(member) is True

    async def test_extra_is_per_period(self, store, clock) -> None:
        """
        What it does: Adds extra in November, then moves the clock into December.
        Purpose: Extra credits and usage do not carry into the next month.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        ledger.apply_debit(member.id, "2026-11", 10.0)
        await ledger.add_extra(member.id, 5.0, actor="admin")
        assert ledger.balance(member).extra == 5.0

        clock.now = DEC_01
        assert ledger.balance(member) == Balance("2026-12", 0.0, 0.0, 10.0)
        assert ledger.is_exhausted(member) is False

    async def test_debit_for_a_past_period_does_not_touch_current(self, store, clock) -> None:
        """
        What it does: Debits November after the clock moved to December.
        Purpose: A stream that started in November is charged to November.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        clock.now = DEC_01
        ledger.apply_debit(member.id, "2026-11", 7.0)
        assert ledger.balance(member).used == 0.0
        clock.now = NOV_15
        assert ledger.balance(member).used == 7.0

    async def test_given_time_wins_over_the_clock(self, store, clock) -> None:
        """
        What it does: Reads a November-exhausted member's balance with the clock in
        December, passing a November time, then a December time.
        Purpose: balance(now=...) and is_exhausted(now=...) read the month of the given
        time, so a caller that already read the clock checks the same month.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        ledger.apply_debit(member.id, "2026-11", 10.0)
        clock.now = DEC_01

        assert ledger.balance(member, now=NOV_15) == Balance("2026-11", 10.0, 0.0, 10.0)
        assert ledger.is_exhausted(member, now=NOV_15) is True
        assert ledger.is_exhausted(member, now=DEC_01) is False
        assert ledger.is_exhausted(member) is False

    async def test_add_extra_audits(self, store, clock) -> None:
        """
        What it does: Adds extra credits and reads the audit trail.
        Purpose: Every extra grant is recorded with its period and amount.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        await ledger.add_extra(member.id, 2.5, actor="admin")

        events = [e for e in await list_audit(store) if e.action == "allowance.extra"]
        assert len(events) == 1
        assert events[0].actor == "admin"
        assert events[0].target == f"member:{member.id}"
        assert events[0].detail == {"period": "2026-11", "credits": 2.5}
        assert events[0].ts == NOV_15

    async def test_ledger_survives_store_reopen(self, tmp_path, clock) -> None:
        """
        What it does: Debits and adds extra, closes the store, reopens it.
        Purpose: Review Focus 4: a restart mid-month keeps used and extra credits.
        """
        db_path = tmp_path / "data" / "platform.db"
        first = PlatformStore(db_path)
        await first.open()
        try:
            member = await _member(first, 10.0)
            ledger = await Ledger.create(first, clock)
            for credits in (1.25, 2.0):
                await first.run(
                    lambda conn, c=credits: record_debit(conn, member.id, "2026-11", c)
                )
                ledger.apply_debit(member.id, "2026-11", credits)
            await ledger.add_extra(member.id, 4.0, actor="admin")
            before = ledger.balance(member)
        finally:
            await first.close()

        second = PlatformStore(db_path)
        await second.open()
        try:
            reloaded = await Ledger.create(second, clock)
            assert reloaded.balance(member) == before
            assert before == Balance("2026-11", 3.25, 4.0, 10.0)
        finally:
            await second.close()


@pytest.mark.asyncio
class TestLedgerErrors:
    """Rejected ledger input."""

    @pytest.mark.parametrize(
        "credits", [0, -1, math.nan, math.inf, -math.inf, True, "5", None, 10**400]
    )
    async def test_add_extra_rejects_bad_values(self, store, clock, credits) -> None:
        """
        What it does: Adds zero, negative, non-finite, boolean, non-numeric and
        float-overflowing extra.
        Purpose: Only finite positive amounts are accepted; nothing is written.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        with pytest.raises(PlatformInputError):
            await ledger.add_extra(member.id, credits, actor="admin")

        rows = await store.run(lambda conn: conn.execute("SELECT * FROM ledger").fetchall())
        assert rows == []
        assert ledger.balance(member).extra == 0.0

    async def test_add_extra_unknown_member(self, store, clock) -> None:
        """
        What it does: Adds extra for a member id that does not exist.
        Purpose: The caller gets a clear error and no ledger row is created.
        """
        ledger = await Ledger.create(store, clock)
        with pytest.raises(PlatformInputError, match="Member not found"):
            await ledger.add_extra(999, 5.0, actor="admin")
        rows = await store.run(lambda conn: conn.execute("SELECT * FROM ledger").fetchall())
        assert rows == []

    @pytest.mark.parametrize("credits", [0.0, -2.0, math.nan, math.inf])
    async def test_apply_debit_ignores_bad_values(self, store, clock, credits) -> None:
        """
        What it does: Applies invalid debits.
        Purpose: A bad metering value can never reduce or poison the balance.
        """
        member = await _member(store, 10.0)
        ledger = await Ledger.create(store, clock)
        ledger.apply_debit(member.id, "2026-11", 1.0)
        ledger.apply_debit(member.id, "2026-11", credits)
        assert ledger.balance(member).used == 1.0

    async def test_record_debit_ignores_bad_values(self, store, clock) -> None:
        """
        What it does: Writes invalid debits inside a transaction.
        Purpose: The stored row never receives a non-finite or negative amount.
        """
        member = await _member(store, 10.0)

        def write(conn: sqlite3.Connection) -> None:
            """Debit two invalid amounts and one valid amount in one transaction."""
            record_debit(conn, member.id, "2026-11", math.nan)
            record_debit(conn, member.id, "2026-11", -1.0)
            record_debit(conn, member.id, "2026-11", 2.0)

        await store.run(write)
        rows = await store.run(
            lambda conn: conn.execute("SELECT used_credits FROM ledger").fetchall()
        )
        assert rows == [(2.0,)]


class TestConcurrencyLimiterSuccess:
    """Per-member in-flight request counts."""

    def test_limiter_counts_and_floors(self) -> None:
        """
        What it does: Acquires to the limit, releases, and over-releases.
        Purpose: The limit holds, a release frees one slot, counts never go negative.
        """
        limiter = ConcurrencyLimiter()
        assert limiter.try_acquire(1, 2) is True
        assert limiter.try_acquire(1, 2) is True
        assert limiter.try_acquire(1, 2) is False
        assert limiter.in_flight(1) == 2

        limiter.release(1, "Alice")
        assert limiter.try_acquire(1, 2) is True
        assert limiter.try_acquire(1, 2) is False

        for _ in range(5):
            limiter.release(1, "Alice")
        assert limiter.in_flight(1) == 0
        assert limiter.try_acquire(1, 2) is True
        assert limiter.in_flight(1) == 1

    def test_limiter_isolates_members(self) -> None:
        """
        What it does: Fills one member's slots and acquires for another.
        Purpose: One member's load never blocks a different member.
        """
        limiter = ConcurrencyLimiter()
        assert limiter.try_acquire(1, 1) is True
        assert limiter.try_acquire(1, 1) is False
        assert limiter.try_acquire(2, 1) is True
        assert limiter.in_flight(2) == 1
        assert limiter.in_flight(3) == 0


class TestConcurrencyLimiterEdgeCases:
    """Over-release and a limit lowered while requests run."""

    def test_over_release_warning_names_the_member(self) -> None:
        """
        What it does: Releases a slot for a member that holds none.
        Purpose: The WARNING names the member as people know it, not its database id.
        """
        limiter = ConcurrencyLimiter()
        messages: List[str] = []
        sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
        try:
            limiter.release(42, "Alice")
        finally:
            logger.remove(sink_id)

        assert messages == ["Concurrency slot released for member 'Alice' with none held"]
        assert limiter.in_flight(42) == 0

    def test_lowered_limit_applies_to_new_requests(self) -> None:
        """
        What it does: Acquires 3 slots, then asks with a limit of 2.
        Purpose: Lowering a member's limit blocks new requests until load drops.
        """
        limiter = ConcurrencyLimiter()
        for _ in range(3):
            assert limiter.try_acquire(1, 3) is True
        assert limiter.try_acquire(1, 2) is False
        limiter.release(1, "Alice")
        limiter.release(1, "Alice")
        assert limiter.try_acquire(1, 2) is True
