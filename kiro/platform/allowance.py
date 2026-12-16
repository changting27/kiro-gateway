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

"""
Monthly credit ledger and per-member concurrency limits.

Both are plain in-memory structures read and updated synchronously on the
event loop, so a check and the update that follows it cannot interleave with
another request. The ledger is loaded from the store at start and kept in step
with it: the settle step writes a debit in its transaction and then applies it
here.
"""

import math
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from loguru import logger

from kiro.platform.audit import record_audit
from kiro.platform.errors import PlatformInputError
from kiro.platform.members import Member
from kiro.platform.periods import period_of
from kiro.platform.store import PlatformStore


def positive_credits(value: Any) -> Optional[float]:
    """
    Validate a credit amount.

    Args:
        value: Untrusted amount.

    Returns:
        The amount as float when it is a finite number greater than 0, else None
        (booleans and integers too large for a float are rejected).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        credits = float(value)
    except OverflowError:
        return None
    if not math.isfinite(credits) or credits <= 0:
        return None
    return credits


def format_credits(value: float) -> str:
    """
    Format a credit amount for messages shown to people.

    Args:
        value: Credit amount.

    Returns:
        The amount rounded to at most 2 decimals with trailing zeros trimmed,
        never in exponent form (10 -> "10", 0.333 -> "0.33").
    """
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def record_debit(conn: sqlite3.Connection, member_id: int, period: str, credits: float) -> None:
    """
    Add used credits to a member's ledger row, inside the caller's transaction.

    Invalid amounts (see positive_credits) are ignored.

    Args:
        conn: Connection inside a PlatformStore.run callback.
        member_id: Member id.
        period: Month as "YYYY-MM".
        credits: Credits to add.
    """
    amount = positive_credits(credits)
    if amount is None:
        return
    conn.execute(
        "INSERT INTO ledger (member_id, period, used_credits) VALUES (?, ?, ?) "
        "ON CONFLICT (member_id, period) DO UPDATE SET "
        "used_credits = used_credits + excluded.used_credits",
        (member_id, period, amount),
    )


@dataclass(frozen=True)
class Balance:
    """
    A member's credits for one month.

    Attributes:
        period: Month as "YYYY-MM".
        used: Credits used.
        extra: Extra credits granted for this month.
        allowance: Monthly allowance, or None for unlimited.
    """

    period: str
    used: float
    extra: float
    allowance: Optional[float]

    @property
    def remaining(self) -> Optional[float]:
        """
        Returns:
            Credits left this month (never below 0), or None when unlimited.
        """
        if self.allowance is None:
            return None
        return max(0.0, self.allowance + self.extra - self.used)

    @property
    def exhausted(self) -> bool:
        """
        Returns:
            True when the allowance is limited and used >= allowance + extra.
        """
        return self.allowance is not None and self.used >= self.allowance + self.extra


class Ledger:
    """Used and extra credits per member and month, mirrored in memory."""

    def __init__(
        self,
        store: PlatformStore,
        clock: Callable[[], float],
        rows: Dict[Tuple[int, str], Tuple[float, float]],
    ) -> None:
        """
        Use Ledger.create() instead.

        Args:
            store: Open platform store.
            clock: Time source.
            rows: (member id, period) -> (used, extra).
        """
        self._store = store
        self._clock = clock
        self._rows = dict(rows)

    @classmethod
    async def create(
        cls, store: PlatformStore, clock: Callable[[], float] = time.time
    ) -> "Ledger":
        """
        Load every ledger row.

        Args:
            store: Open platform store.
            clock: Time source.

        Returns:
            A ready ledger.
        """

        def load(conn: sqlite3.Connection) -> Dict[Tuple[int, str], Tuple[float, float]]:
            return {
                (member_id, period): (used, extra)
                for member_id, period, used, extra in conn.execute(
                    "SELECT member_id, period, used_credits, extra_credits FROM ledger"
                )
            }

        return cls(store, clock, await store.run(load))

    def _entry(self, member_id: int, period: str) -> Tuple[float, float]:
        """
        Args:
            member_id: Member id.
            period: Month as "YYYY-MM".

        Returns:
            (used, extra), zeros when there is no row.
        """
        return self._rows.get((member_id, period), (0.0, 0.0))

    def balance(self, member: Member, *, now: Optional[float] = None) -> Balance:
        """
        Return the member's balance for the month of ``now``.

        Args:
            member: The member (its allowance is read from here).
            now: Unix time whose month to read; None reads the clock.

        Returns:
            The balance.
        """
        period = period_of(self._clock() if now is None else now)
        used, extra = self._entry(member.id, period)
        return Balance(period, used, extra, member.allowance_credits)

    def is_exhausted(self, member: Member, *, now: Optional[float] = None) -> bool:
        """
        Tell whether the member has used the month's allowance plus extra.

        Args:
            member: The member.
            now: Unix time whose month to check; None reads the clock.

        Returns:
            True when the allowance is limited and used >= allowance + extra.
        """
        return self.balance(member, now=now).exhausted

    async def add_extra(self, member_id: int, credits: float, *, actor: str) -> Balance:
        """
        Grant extra credits for the current month.

        Args:
            member_id: Member id.
            credits: Extra credits; a finite number greater than 0.
            actor: Audit actor.

        Returns:
            The member's balance after the grant.

        Raises:
            PlatformInputError: If the amount is invalid or the member is missing.
        """
        amount = positive_credits(credits)
        if amount is None:
            raise PlatformInputError("Extra credits must be a finite number greater than 0")
        now = self._clock()
        period = period_of(now)

        def write(conn: sqlite3.Connection) -> Tuple[str, Optional[float]]:
            row = conn.execute(
                "SELECT name, allowance_credits FROM members WHERE id = ?", (member_id,)
            ).fetchone()
            if row is None:
                raise PlatformInputError("Member not found")
            conn.execute(
                "INSERT INTO ledger (member_id, period, extra_credits) VALUES (?, ?, ?) "
                "ON CONFLICT (member_id, period) DO UPDATE SET "
                "extra_credits = extra_credits + excluded.extra_credits",
                (member_id, period, amount),
            )
            record_audit(
                conn, now, actor, "allowance.extra", f"member:{member_id}",
                {"period": period, "credits": amount},
            )
            return row[0], row[1]

        name, allowance = await self._store.run(write)
        used, extra = self._entry(member_id, period)
        self._rows[(member_id, period)] = (used, extra + amount)
        logger.info(f"Added {amount:g} extra credits for member '{name}' ({period})")
        return Balance(period, used, extra + amount, allowance)

    def apply_debit(self, member_id: int, period: str, credits: float) -> None:
        """
        Add used credits in memory (after the settle step wrote them).

        Invalid amounts (see positive_credits) are ignored.

        Args:
            member_id: Member id.
            period: Month the request started in.
            credits: Credits used.
        """
        amount = positive_credits(credits)
        if amount is None:
            return
        used, extra = self._entry(member_id, period)
        self._rows[(member_id, period)] = (used + amount, extra)


class ConcurrencyLimiter:
    """In-flight request counts per member."""

    def __init__(self) -> None:
        """Start with no requests in flight."""
        self._in_flight: Dict[int, int] = {}

    def try_acquire(self, member_id: int, limit: int) -> bool:
        """
        Take a slot if the member is below its limit.

        Args:
            member_id: Member id.
            limit: The member's concurrency limit.

        Returns:
            True when a slot was taken.
        """
        current = self._in_flight.get(member_id, 0)
        if current >= limit:
            return False
        self._in_flight[member_id] = current + 1
        return True

    def release(self, member_id: int, member_name: str) -> None:
        """
        Return a slot; the count never goes below zero.

        Args:
            member_id: Member id.
            member_name: Member name, for the warning on a release with no slot held.
        """
        current = self._in_flight.get(member_id, 0)
        if current <= 0:
            logger.warning(f"Concurrency slot released for member '{member_name}' with none held")
            return
        if current == 1:
            del self._in_flight[member_id]
        else:
            self._in_flight[member_id] = current - 1

    def in_flight(self, member_id: int) -> int:
        """
        Args:
            member_id: Member id.

        Returns:
            Number of the member's requests holding a slot.
        """
        return self._in_flight.get(member_id, 0)
