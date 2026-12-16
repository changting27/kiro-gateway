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
Admin JSON API of the team account platform (/api/admin/...).

Every route needs an admin-secret session: GET routes depend on
require_admin, every other method on require_admin_write (Origin check and
CSRF token, Ruling R23). Routes map HTTP to the platform services and
never return entry_json, db_path, tokens, key hashes or client secrets.

Error mapping: PlatformInputError -> 400 invalid_input; unknown member,
account or flow -> 404 not_found; no account pool attached -> 503
pool_unavailable; DeviceAuthError while starting a login -> 502
login_unavailable.

This module holds the overview, audit and settings routes and assembles the
admin router: the member, account (with device logins) and usage routes live
in routes_admin_members, routes_admin_accounts and routes_admin_usage, whose
routers are included here under the /api/admin prefix and require_platform.
Include only this module's router in the app.
"""

import math
import re
import sqlite3
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field

from kiro import config
from kiro.platform import routes_admin_accounts, routes_admin_members, routes_admin_usage
from kiro.platform.accounts import STATUS_HEALTHY, AccountRecord, account_status
from kiro.platform.audit import AuditEvent, list_audit, record_audit
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.route_helpers import ADMIN_ACTOR, MAX_QUERY_ID, StrictBody
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import (
    is_secure_request,
    require_admin,
    require_admin_write,
    require_platform,
)
from kiro.platform.usage import member_totals

AUDIT_DEFAULT_LIMIT = 50
AUDIT_MAX_LIMIT = 200

_MEMBER_ACTOR_RE = re.compile(r"member:([0-9]{1,18})")

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_platform)])


# --- Request bodies ---


class SettingsBody(StrictBody):
    """Body of PATCH /settings."""

    debug_logging: bool = Field(strict=True)


# --- Errors and lookups ---


def _debug_logging(runtime: PlatformRuntime) -> bool:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        Whether debug logging is on now (the runtime switch).
    """
    return runtime.debug_mode.current() != "off"


# --- Response views ---


def _audit_view(runtime: PlatformRuntime, event: AuditEvent) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.
        event: One audit event.

    Returns:
        The event; actor_name is the member's name for a "member:<id>" actor
        ("#<id>" when that member is unknown), else None.
    """
    actor_name = None
    match = _MEMBER_ACTOR_RE.fullmatch(event.actor)
    if match is not None:
        member = runtime.members.get(int(match.group(1)))
        actor_name = member.name if member is not None else f"#{match.group(1)}"
    return {
        "id": event.id,
        "ts": event.ts,
        "actor": event.actor,
        "actor_name": actor_name,
        "action": event.action,
        "target": event.target,
        "detail": event.detail,
    }


def _settings_view(runtime: PlatformRuntime, request: Request) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.
        request: The request; its scheme tells whether the browser reached the
            gateway over TLS (directly, or through a declared TLS proxy).

    Returns:
        The settings object of the admin API; team_mode is the effective value
        (team_mode_active()); default_concurrency is PLATFORM_DEFAULT_CONCURRENCY,
        which the new-member form starts with.
    """
    return {
        "debug_logging": _debug_logging(runtime),
        "data_dir": str(runtime.settings.data_dir),
        "version": config.APP_VERSION,
        "team_mode": runtime.team_mode,
        "tls": is_secure_request(request, runtime.settings),
        "default_concurrency": runtime.settings.default_concurrency,
    }


# --- Overview ---


@router.get("/overview", dependencies=[Depends(require_admin)])
async def get_overview(runtime: PlatformRuntime = Depends(require_platform)) -> Dict[str, Any]:
    """
    Summarize the pool and this month's use. Works without an account pool
    (zero accounts).

    Args:
        runtime: The platform runtime.

    Returns:
        accounts_available (healthy), accounts_total (live), credits_this_month,
        active_members (with a request this month), debug_logging,
        device_login_configured, period and resets_at.
    """
    now = runtime.clock()
    period = period_of(now)
    totals = await member_totals(runtime.store, period)
    records: List[AccountRecord] = []
    healthy = 0
    if runtime.registry is not None:
        registry = runtime.registry
        records = registry.list_records()
        healthy = sum(
            1 for record in records
            if account_status(record, registry.manager.get_account(record.pool_id), now)
            == STATUS_HEALTHY
        )
    return {
        "accounts_available": healthy,
        "accounts_total": len(records),
        "credits_this_month": math.fsum(credits for _, credits in totals.values()),
        "active_members": len(totals),
        "debug_logging": _debug_logging(runtime),
        "device_login_configured": runtime.settings.device_login_configured,
        "period": period,
        "resets_at": next_reset_at(now),
    }


# --- Members, accounts and usage ---


# Included between the overview and the audit routes, so the admin router
# lists its routes in the same order as the admin API table
router.include_router(routes_admin_members.router)
router.include_router(routes_admin_accounts.router)
router.include_router(routes_admin_usage.router)


# --- Audit and settings ---


@router.get("/audit", dependencies=[Depends(require_admin)])
async def get_audit(
    before_id: Optional[int] = Query(default=None, ge=1, le=MAX_QUERY_ID),
    limit: int = Query(default=AUDIT_DEFAULT_LIMIT, ge=1, le=AUDIT_MAX_LIMIT),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Audit events, newest first; page with the last item's id as `before_id`.

    Args:
        before_id: Only events with a smaller id.
        limit: Page size, 1 to AUDIT_MAX_LIMIT.
        runtime: The platform runtime.

    Returns:
        {"items": [{"id","ts","actor","actor_name","action","target","detail"}]}.
    """
    events = await list_audit(runtime.store, limit=limit, before_id=before_id)
    return {"items": [_audit_view(runtime, event) for event in events]}


@router.get("/settings", dependencies=[Depends(require_admin)])
async def get_settings(
    request: Request, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Args:
        request: The request.
        runtime: The platform runtime.

    Returns:
        {"debug_logging", "data_dir", "version", "team_mode", "tls",
        "default_concurrency"}.
    """
    return _settings_view(runtime, request)


@router.patch("/settings", dependencies=[Depends(require_admin_write)])
async def update_settings(
    body: SettingsBody, request: Request, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Turn debug logging on ("errors") or off until the next restart.

    The audit row is written first, so the switch never changes unrecorded.

    Args:
        body: {"debug_logging": bool}.
        request: The request.
        runtime: The platform runtime.

    Returns:
        The settings object.

    Raises:
        sqlite3.Error: If the audit row cannot be written; the switch is unchanged.
    """
    enabled = body.debug_logging
    now = runtime.clock()

    def write(conn: sqlite3.Connection) -> None:
        record_audit(conn, now, ADMIN_ACTOR, "settings.debug_mode", None, {"enabled": enabled})

    await runtime.store.run(write)
    runtime.debug_mode.set(enabled, actor=ADMIN_ACTOR)
    return _settings_view(runtime, request)
