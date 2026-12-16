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
Usage routes of the admin JSON API (/api/admin/usage...).

Part of the admin router: kiro.platform.routes_admin includes this router
under its /api/admin prefix and require_platform dependency, so include it
only through routes_admin.router. Every route here is a GET and depends on
require_admin (Ruling R23).
"""

import re
from dataclasses import asdict
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query

from kiro.platform.periods import period_of
from kiro.platform.route_helpers import MAX_QUERY_ID
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import PlatformApiError, require_admin, require_platform
from kiro.platform.usage import account_totals, daily_credits, member_totals, recent_usage

USAGE_DAILY_DAYS = 30
RECENT_DEFAULT_LIMIT = 50
RECENT_MAX_LIMIT = 200

# "YYYY-MM" with ASCII digits only (fullmatch, so no trailing newline)
_PERIOD_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")

# Included by routes_admin.router, which adds the /api/admin prefix and
# require_platform
router = APIRouter()


# --- Errors and lookups ---


def _parse_period(period: Optional[str], now: float) -> str:
    """
    Args:
        period: "YYYY-MM" from the query string, or None for the current month.
        now: Current Unix time.

    Returns:
        The month to report.

    Raises:
        PlatformApiError: 400 invalid_input for any other format (the value is not echoed).
    """
    if period is None:
        return period_of(now)
    if _PERIOD_RE.fullmatch(period) is None:
        raise PlatformApiError(400, "invalid_input", "period: Use the format YYYY-MM")
    return period


# --- Usage ---


@router.get("/usage", dependencies=[Depends(require_admin)])
async def get_usage(
    period: Optional[str] = Query(default=None, max_length=16),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Usage per member and per account for one month, and daily credits.

    Args:
        period: "YYYY-MM"; the current month when omitted.
        runtime: The platform runtime.

    Returns:
        {"period", "members": [{"id","name","requests","credits"}] (every
        member, most credits first), "accounts": [{"id","name","credits",
        "removed"}] (live accounts and removed ones with usage, most credits
        first; removed is true for an account with no live record, which is
        every account while no pool is attached, and its name is null),
        "daily": [[date, credits]] for the 30 UTC days ending today}.

    Raises:
        PlatformApiError: 400 invalid_input for a malformed period.
    """
    now = runtime.clock()
    month = _parse_period(period, now)
    members = await member_totals(runtime.store, month)
    accounts = await account_totals(runtime.store, month)
    daily = await daily_credits(runtime.store, member_id=None, days=USAGE_DAILY_DAYS, now=now)
    member_rows = [
        {
            "id": member.id,
            "name": member.name,
            "requests": members.get(member.id, (0, 0.0))[0],
            "credits": members.get(member.id, (0, 0.0))[1],
        }
        for member in runtime.members.list_members()
    ]
    names: Dict[int, Optional[str]] = {}
    if runtime.registry is not None:
        names = {record.id: record.name for record in runtime.registry.list_records()}
    account_rows = [
        {
            "id": account_id,
            "name": names.get(account_id),
            "credits": accounts.get(account_id, 0.0),
            "removed": account_id not in names,
        }
        for account_id in sorted(set(names) | set(accounts))
    ]
    return {
        "period": month,
        "members": sorted(member_rows, key=lambda row: (-row["credits"], row["id"])),
        "accounts": sorted(account_rows, key=lambda row: (-row["credits"], row["id"])),
        "daily": [[day, credits] for day, credits in daily],
    }


@router.get("/usage/recent", dependencies=[Depends(require_admin)])
async def get_recent_usage(
    member_id: Optional[int] = Query(default=None, ge=1, le=MAX_QUERY_ID),
    account_id: Optional[int] = Query(default=None, ge=1, le=MAX_QUERY_ID),
    before: Optional[float] = Query(default=None, allow_inf_nan=False),
    before_id: Optional[int] = Query(default=None, ge=1, le=MAX_QUERY_ID),
    limit: int = Query(default=RECENT_DEFAULT_LIMIT, ge=1, le=RECENT_MAX_LIMIT),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Recent requests, newest first by (ts, id); page with the last item's ts
    as `before` and its id as `before_id`.

    Args:
        member_id: Only this member's requests.
        account_id: Only requests served by this account.
        before: Only requests recorded before this Unix time (alone, rows
            recorded at exactly this time are skipped).
        before_id: With before, also requests recorded at that time whose id
            is smaller.
        limit: Page size, 1 to RECENT_MAX_LIMIT.
        runtime: The platform runtime.

    Returns:
        {"items": UsageRow fields, id included}.

    Raises:
        PlatformApiError: 400 invalid_input for before_id without before.
    """
    if before_id is not None and before is None:
        raise PlatformApiError(400, "invalid_input", "before_id: Send it together with before")
    rows = await recent_usage(
        runtime.store, member_id=member_id, account_id=account_id, limit=limit,
        before_ts=before, before_id=before_id,
    )
    return {"items": [asdict(row) for row in rows]}
