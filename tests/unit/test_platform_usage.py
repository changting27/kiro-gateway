# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.usage: the read-only usage queries behind the
admin and member pages, and the usage-row purge.

Rows are written straight into a real store on tmp_path, so every query runs
against SQLite exactly as in production.
"""

import sqlite3
from pathlib import Path
from typing import AsyncIterator, List, Optional

import pytest
import pytest_asyncio

from kiro.platform.members import MemberService
from kiro.platform.store import PlatformStore
from kiro.platform.usage import (
    UsageRow,
    account_totals,
    daily_credits,
    member_totals,
    purge_usage,
    recent_usage,
)

DEC_04 = 1796342400.0  # 2026-12-04 00:00 UTC
DAY = 86400.0
NOW = DEC_04 + 12 * 3600  # 2026-12-04 12:00 UTC


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[PlatformStore]:
    """An open platform store under tmp_path/platform."""
    platform_store = PlatformStore(tmp_path / "platform" / "platform.db")
    await platform_store.open()
    try:
        yield platform_store
    finally:
        await platform_store.close()


async def _members(store: PlatformStore, *names: str) -> List[int]:
    """Create members and return their ids."""
    service = await MemberService.create(store)
    ids = []
    for name in names:
        member = await service.create_member(
            name, allowance_credits=None, concurrency=3, actor="admin"
        )
        ids.append(member.id)
    return ids


async def _usage(
    store: PlatformStore,
    ts: float,
    member_id: int,
    credits: float,
    *,
    period: str = "2026-12",
    account_id: Optional[int] = None,
    api: Optional[str] = "chat",
    model: Optional[str] = "claude-sonnet-4.5",
    stream: Optional[int] = 1,
    status: Optional[int] = 200,
    outcome: Optional[str] = "success",
) -> None:
    """Insert one usage row (what the settle step writes)."""

    def write(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO usage (ts, period, member_id, account_id, api, model, stream, "
            "status, outcome, credits, request_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, period, member_id, account_id, api, model, stream, status, outcome, credits,
             "req-EXAMPLE"),
        )

    await store.run(write)


async def _account_usage(
    store: PlatformStore, account_id: int, period: str, member_id: int, credits: float
) -> None:
    """Insert one account_usage row."""

    def write(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO account_usage (account_id, period, member_id, credits) "
            "VALUES (?, ?, ?, ?)",
            (account_id, period, member_id, credits),
        )

    await store.run(write)


def _count(store: PlatformStore) -> int:
    """Count usage rows with a separate connection."""
    conn = sqlite3.connect(str(store.db_path))
    try:
        return conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
    finally:
        conn.close()


class TestDailyCredits:
    """daily_credits(): one entry per UTC day, oldest first, zero-filled."""

    @pytest.mark.asyncio
    async def test_daily_credits_zero_fills_and_uses_utc_days(self, store) -> None:
        """
        What it does: Rows at 23:59:59 and 00:00:00 UTC around midnight, one outside the window.
        Purpose: Each lands on its own UTC day; days without rows are 0; exactly `days` entries.
        """
        alice, bob = await _members(store, "Alice", "Bob")
        await _usage(store, DEC_04 - 1, alice, 1.5)          # 2026-12-03 23:59:59
        await _usage(store, DEC_04, alice, 2.0)              # 2026-12-04 00:00:00
        await _usage(store, DEC_04 + 60, bob, 4.0)           # 2026-12-04, other member
        await _usage(store, DEC_04 - 3 * DAY, alice, 8.0)    # 2026-12-01, outside 3 days
        await _usage(store, DEC_04 + DAY, alice, 16.0)       # tomorrow, after now

        everyone = await daily_credits(store, member_id=None, days=3, now=NOW)
        only_alice = await daily_credits(store, member_id=alice, days=3, now=NOW)

        assert everyone == [("2026-12-02", 0.0), ("2026-12-03", 1.5), ("2026-12-04", 6.0)]
        assert only_alice == [("2026-12-02", 0.0), ("2026-12-03", 1.5), ("2026-12-04", 2.0)]

    @pytest.mark.asyncio
    async def test_month_boundary_and_long_window(self, store) -> None:
        """
        What it does: A 30-day window ending 2027-01-02 with rows on both sides of the new year.
        Purpose: Dates cross months and years correctly; the last entry is today.
        """
        (alice,) = await _members(store, "Alice")
        jan_02 = DEC_04 + 29 * DAY
        await _usage(store, jan_02 - DAY - 1, alice, 3.0, period="2026-12")  # 2026-12-31 23:59:59
        await _usage(store, jan_02 - DAY, alice, 5.0, period="2027-01")      # 2027-01-01 00:00:00

        days = await daily_credits(store, member_id=alice, days=30, now=jan_02 + 10)

        assert len(days) == 30
        assert days[0] == ("2026-12-04", 0.0)
        assert days[-3:] == [("2026-12-31", 3.0), ("2027-01-01", 5.0), ("2027-01-02", 0.0)]

    @pytest.mark.asyncio
    async def test_zero_days_and_empty_store(self, store) -> None:
        """
        What it does: Asks for 0 days, and 2 days with no rows at all.
        Purpose: An empty list, and zero-filled entries, never an error.
        """
        assert await daily_credits(store, member_id=None, days=0, now=NOW) == []
        assert await daily_credits(store, member_id=7, days=2, now=NOW) == [
            ("2026-12-03", 0.0), ("2026-12-04", 0.0),
        ]


class TestRecentUsage:
    """recent_usage(): newest first, filters and paging."""

    @pytest.mark.asyncio
    async def test_recent_usage_pagination_and_filters(self, store) -> None:
        """
        What it does: Five rows of two members on two accounts, read in pages and by filter.
        Purpose: Newest first; limit and before_ts page without overlap; member and
        account filters combine; every field maps (stream as bool, names joined).
        """
        alice, bob = await _members(store, "Alice", "Bob")
        for offset, member, account in [
            (1, alice, 1), (2, bob, 1), (3, alice, 2), (4, bob, None), (5, alice, 1),
        ]:
            await _usage(store, DEC_04 + offset, member, float(offset), account_id=account)

        first = await recent_usage(store, limit=2)
        second = await recent_usage(store, limit=2, before_ts=first[-1].ts)
        last = await recent_usage(store, limit=2, before_ts=second[-1].ts)
        alice_rows = await recent_usage(store, member_id=alice)
        account_one = await recent_usage(store, account_id=1)
        both = await recent_usage(store, member_id=alice, account_id=1)

        assert [r.credits for r in first] == [5.0, 4.0]
        assert [r.credits for r in second] == [3.0, 2.0]
        assert [r.credits for r in last] == [1.0]
        assert [r.credits for r in alice_rows] == [5.0, 3.0, 1.0]
        assert [r.credits for r in account_one] == [5.0, 2.0, 1.0]
        assert [r.credits for r in both] == [5.0, 1.0]
        assert first[0] == UsageRow(
            id=5, ts=DEC_04 + 5, member_id=alice, member_name="Alice", account_id=1, api="chat",
            model="claude-sonnet-4.5", stream=True, status=200, outcome="success", credits=5.0,
        )
        assert first[1].member_name == "Bob" and first[1].account_id is None

    @pytest.mark.asyncio
    async def test_nullable_fields_and_unknown_member(self, store) -> None:
        """
        What it does: A row with NULL api/model/stream/status/outcome, one with stream 0,
        and one for a member id that has no members row.
        Purpose: NULLs stay None, 0 becomes False, an unknown member gets a "#id" name.
        """
        (alice,) = await _members(store, "Alice")
        await _usage(store, DEC_04 + 1, alice, 0.0, api=None, model=None, stream=None,
                     status=None, outcome=None)
        await _usage(store, DEC_04 + 2, alice, 1.0, stream=0)
        await _usage(store, DEC_04 + 3, 99, 1.0)

        rows = await recent_usage(store)

        assert rows[0].member_name == "#99"
        assert rows[1].stream is False
        assert (rows[2].api, rows[2].model, rows[2].stream, rows[2].status, rows[2].outcome) == (
            None, None, None, None, None,
        )

    @pytest.mark.asyncio
    async def test_limit_bounds(self, store) -> None:
        """
        What it does: Reads with limit 0 and a negative limit.
        Purpose: No rows instead of SQLite's "no limit" for negative values.
        """
        (alice,) = await _members(store, "Alice")
        await _usage(store, DEC_04, alice, 1.0)

        assert await recent_usage(store, limit=0) == []
        assert await recent_usage(store, limit=-1) == []

    @pytest.mark.asyncio
    async def test_same_ts_rows_at_a_page_boundary_are_neither_skipped_nor_duplicated(
        self, store
    ) -> None:
        """
        What it does: Three rows share one ts and a page of 2 ends between them; the
                      pages are read with the (before_ts, before_id) cursor.
        Purpose: Paging by ts DESC, id DESC returns every row exactly once, where
                 before_ts alone skips the third same-ts row.
        """
        (alice,) = await _members(store, "Alice")
        await _usage(store, DEC_04 + 1, alice, 1.0)
        for credits in (2.0, 3.0, 4.0):
            await _usage(store, DEC_04 + 2, alice, credits)

        first = await recent_usage(store, limit=2)
        second = await recent_usage(
            store, limit=2, before_ts=first[-1].ts, before_id=first[-1].id
        )
        third = await recent_usage(
            store, limit=2, before_ts=second[-1].ts, before_id=second[-1].id
        )
        ts_only = await recent_usage(store, limit=2, before_ts=first[-1].ts)

        assert [(r.ts, r.id) for r in first] == [(DEC_04 + 2, 4), (DEC_04 + 2, 3)]
        assert [(r.ts, r.id) for r in second] == [(DEC_04 + 2, 2), (DEC_04 + 1, 1)]
        assert third == []
        assert [r.id for r in ts_only] == [1]

    @pytest.mark.asyncio
    async def test_cursor_combines_with_filters(self, store) -> None:
        """
        What it does: Pages one member's rows with the cursor while another member's
                      rows share the same ts.
        Purpose: The member filter still applies after the cursor, so the page holds
                 only that member's older rows.
        """
        alice, bob = await _members(store, "Alice", "Bob")
        await _usage(store, DEC_04 + 2, alice, 1.0)
        await _usage(store, DEC_04 + 2, bob, 2.0)
        await _usage(store, DEC_04 + 2, alice, 3.0)

        page = await recent_usage(store, member_id=alice, before_ts=DEC_04 + 2, before_id=3)

        assert [(r.id, r.member_id) for r in page] == [(1, alice)]

    @pytest.mark.asyncio
    async def test_before_id_without_before_ts_is_refused(self, store) -> None:
        """
        What it does: Passes before_id alone.
        Purpose: An id alone is no position in ts order, so the call raises ValueError
                 instead of returning a page that skips or repeats rows.
        """
        with pytest.raises(ValueError, match="before_id"):
            await recent_usage(store, before_id=3)


class TestTotals:
    """member_totals() and account_totals() for one period."""

    @pytest.mark.asyncio
    async def test_totals_by_period(self, store) -> None:
        """
        What it does: Usage and account_usage rows in two periods.
        Purpose: Only the asked period counts: per member (requests, credits) from usage,
        per account credits from account_usage (every member's share summed).
        """
        alice, bob = await _members(store, "Alice", "Bob")
        await _usage(store, DEC_04, alice, 1.5)
        await _usage(store, DEC_04 + 1, alice, 2.5)
        await _usage(store, DEC_04 + 2, bob, 0.0, status=429, outcome="rejected")
        await _usage(store, DEC_04 - 10 * DAY, bob, 7.0, period="2026-11")
        await _account_usage(store, 1, "2026-12", alice, 3.0)
        await _account_usage(store, 1, "2026-12", bob, 0.5)
        await _account_usage(store, 2, "2026-12", alice, 1.0)
        await _account_usage(store, 2, "2026-11", bob, 7.0)

        members = await member_totals(store, "2026-12")
        november = await member_totals(store, "2026-11")
        accounts = await account_totals(store, "2026-12")

        assert members == {alice: (2, 4.0), bob: (1, 0.0)}
        assert november == {bob: (1, 7.0)}
        assert accounts == {1: 3.5, 2: 1.0}
        assert await member_totals(store, "2025-01") == {}
        assert await account_totals(store, "2025-01") == {}


class TestPurge:
    """purge_usage() deletes rows older than a cutoff."""

    @pytest.mark.asyncio
    async def test_purge_usage_removes_only_old_rows(self, store) -> None:
        """
        What it does: Rows 90 days + 1 s and 90 days - 1 s old; purge with a 90-day cutoff.
        Purpose: Only the older row goes; the count says so; a second purge removes nothing.
        """
        (alice,) = await _members(store, "Alice")
        cutoff = NOW - 90 * DAY
        await _usage(store, cutoff - 1, alice, 1.0, period="2026-09")
        await _usage(store, cutoff + 1, alice, 2.0, period="2026-09")
        await _usage(store, NOW, alice, 3.0)

        removed = await purge_usage(store, older_than=cutoff)
        again = await purge_usage(store, older_than=cutoff)

        assert removed == 1
        assert again == 0
        assert _count(store) == 2
        assert sorted(r.credits for r in await recent_usage(store)) == [2.0, 3.0]
