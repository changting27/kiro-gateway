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
Read-only usage queries for the admin and member pages, and the usage purge.

Each query is one PlatformStore.run callback that only reads; purge_usage is
the one function that writes. Days are UTC days and periods UTC months, the
same as the allowance month (kiro.platform.periods).
"""

import datetime
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from kiro.platform.store import PlatformStore

SECONDS_PER_DAY = 86400


@dataclass(frozen=True)
class UsageRow:
    """
    One recorded request, as the usage pages show it (never any content).

    Attributes:
        id: Usage row id; with ts, the paging cursor of recent_usage.
        ts: Unix time the request was recorded.
        member_id: Member who made it.
        member_name: That member's name ("#<id>" if the member row is gone).
        account_id: Platform account that served most of its credits, or None.
        api: "chat", "responses" or "messages", or None.
        model: Client-requested model, or None.
        stream: Whether the client asked for streaming, or None.
        status: First response status sent, or None.
        outcome: Request outcome label, or None.
        credits: Credits Kiro metered for it.
    """

    id: int
    ts: float
    member_id: int
    member_name: str
    account_id: Optional[int]
    api: Optional[str]
    model: Optional[str]
    stream: Optional[bool]
    status: Optional[int]
    outcome: Optional[str]
    credits: float


def _utc_midnight(ts: float) -> float:
    """
    Args:
        ts: Unix time.

    Returns:
        Unix time of 00:00 UTC on the UTC day containing ts.
    """
    moment = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return datetime.datetime(
        moment.year, moment.month, moment.day, tzinfo=datetime.timezone.utc
    ).timestamp()


def _utc_date(ts: float) -> str:
    """
    Args:
        ts: Unix time.

    Returns:
        The UTC date as "YYYY-MM-DD".
    """
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")


async def recent_usage(
    store: PlatformStore,
    *,
    member_id: Optional[int] = None,
    account_id: Optional[int] = None,
    limit: int = 50,
    before_ts: Optional[float] = None,
    before_id: Optional[int] = None,
) -> List[UsageRow]:
    """
    Read the most recent usage rows, ordered by ts DESC, id DESC.

    To page, pass the last row's ts and id as before_ts and before_id: the
    next page starts right after that row, so rows sharing its ts are neither
    skipped nor repeated. before_ts alone returns only rows recorded strictly
    earlier (rows sharing the last ts are skipped).

    Args:
        store: Open platform store.
        member_id: Only this member's requests.
        account_id: Only requests served by this account.
        limit: Maximum number of rows (a value below 1 gives none).
        before_ts: Only rows recorded before this time (paging).
        before_id: With before_ts, also rows recorded at before_ts whose id
            is smaller.

    Returns:
        Rows ordered newest first.

    Raises:
        ValueError: If before_id is given without before_ts.
    """
    if before_id is not None and before_ts is None:
        raise ValueError("before_id needs before_ts: pass the last row's ts and id")
    clauses: List[str] = []
    params: List[Any] = []
    if member_id is not None:
        clauses.append("u.member_id = ?")
        params.append(member_id)
    if account_id is not None:
        clauses.append("u.account_id = ?")
        params.append(account_id)
    if before_ts is not None and before_id is not None:
        clauses.append("(u.ts < ? OR (u.ts = ? AND u.id < ?))")
        params.extend([before_ts, before_ts, before_id])
    elif before_ts is not None:
        clauses.append("u.ts < ?")
        params.append(before_ts)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT u.id, u.ts, u.member_id, m.name, u.account_id, u.api, u.model, u.stream, "
        "u.status, u.outcome, u.credits FROM usage u "
        f"LEFT JOIN members m ON m.id = u.member_id{where} "
        "ORDER BY u.ts DESC, u.id DESC LIMIT ?"
    )
    params.append(max(0, limit))

    def read(conn: sqlite3.Connection) -> List[UsageRow]:
        return [
            UsageRow(
                id=row[0],
                ts=row[1],
                member_id=row[2],
                member_name=row[3] if row[3] is not None else f"#{row[2]}",
                account_id=row[4],
                api=row[5],
                model=row[6],
                stream=None if row[7] is None else bool(row[7]),
                status=row[8],
                outcome=row[9],
                credits=float(row[10]),
            )
            for row in conn.execute(sql, params)
        ]

    return await store.run(read)


async def daily_credits(
    store: PlatformStore, *, member_id: Optional[int], days: int, now: float
) -> List[Tuple[str, float]]:
    """
    Sum credits per UTC day for the `days` days ending today.

    Args:
        store: Open platform store.
        member_id: Only this member's requests, or None for everyone.
        days: Number of days, today included (a value below 1 gives none).
        now: Current Unix time; its UTC day is the last entry.

    Returns:
        Exactly `days` ("YYYY-MM-DD", credits) pairs, oldest first, with 0.0
        for days without usage.
    """
    if days < 1:
        return []
    start = _utc_midnight(now) - (days - 1) * SECONDS_PER_DAY
    end = start + days * SECONDS_PER_DAY
    # Bucket by whole days since the window start (exact for UTC midnights)
    sql = (
        "SELECT CAST((ts - ?) / ? AS INTEGER) AS day, SUM(credits) FROM usage "
        "WHERE ts >= ? AND ts < ?"
    )
    params: List[Any] = [start, SECONDS_PER_DAY, start, end]
    if member_id is not None:
        sql += " AND member_id = ?"
        params.append(member_id)
    sql += " GROUP BY day"

    def read(conn: sqlite3.Connection) -> Dict[int, float]:
        return {day: float(total) for day, total in conn.execute(sql, params)}

    totals = await store.run(read)
    return [
        (_utc_date(start + index * SECONDS_PER_DAY), totals.get(index, 0.0))
        for index in range(days)
    ]


async def member_totals(store: PlatformStore, period: str) -> Dict[int, Tuple[int, float]]:
    """
    Count requests and sum credits per member for one month.

    Args:
        store: Open platform store.
        period: Month as "YYYY-MM".

    Returns:
        Member id -> (request count, credits), for members with at least one
        recorded request that month.
    """

    def read(conn: sqlite3.Connection) -> Dict[int, Tuple[int, float]]:
        return {
            member_id: (int(count), float(total))
            for member_id, count, total in conn.execute(
                "SELECT member_id, COUNT(*), SUM(credits) FROM usage "
                "WHERE period = ? GROUP BY member_id",
                (period,),
            )
        }

    return await store.run(read)


async def account_totals(store: PlatformStore, period: str) -> Dict[int, float]:
    """
    Sum credits per account for one month, from every member's use of it.

    Args:
        store: Open platform store.
        period: Month as "YYYY-MM".

    Returns:
        Account id -> credits, for accounts used that month.
    """

    def read(conn: sqlite3.Connection) -> Dict[int, float]:
        return {
            account_id: float(total)
            for account_id, total in conn.execute(
                "SELECT account_id, SUM(credits) FROM account_usage "
                "WHERE period = ? GROUP BY account_id",
                (period,),
            )
        }

    return await store.run(read)


async def purge_usage(store: PlatformStore, *, older_than: float) -> int:
    """
    Delete usage rows recorded before a cutoff (the ledger and account
    totals are kept).

    Args:
        store: Open platform store.
        older_than: Unix time; rows with an earlier ts are deleted.

    Returns:
        Number of rows deleted.
    """

    def write(conn: sqlite3.Connection) -> int:
        return conn.execute("DELETE FROM usage WHERE ts < ?", (older_than,)).rowcount

    removed = await store.run(write)
    if removed:
        logger.info(f"Purged {removed} usage row(s) recorded before {_utc_date(older_than)}")
    return removed
