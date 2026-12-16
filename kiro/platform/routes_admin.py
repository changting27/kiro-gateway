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
"""

import math
import re
import sqlite3
from dataclasses import asdict
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Query, Request, Response
from loguru import logger
from pydantic import BaseModel, Field

from kiro import config
from kiro.account_manager import QUOTA_EXHAUSTED
from kiro.platform.accounts import (
    MAX_ACCOUNT_NAME_LENGTH,
    MAX_PATH_LENGTH,
    STATUS_HEALTHY,
    AccountRecord,
    AccountRegistry,
    account_status,
)
from kiro.platform.audit import AuditEvent, list_audit, record_audit
from kiro.platform.device_auth import (
    PURPOSE_ADMIN_ADD,
    PURPOSE_REAUTH,
    DeviceAuthError,
    DeviceFlow,
    DeviceFlowManager,
)
from kiro.platform.errors import PlatformInputError
from kiro.platform.invites import CreatedInvite
from kiro.platform.members import MAX_CONCURRENCY, MAX_NAME_LENGTH, UNSET, Member
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.route_helpers import (
    StrictBody,
    device_flows_of,
    input_errors,
    registry_of,
)
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import (
    PlatformApiError,
    is_secure_request,
    require_admin,
    require_admin_write,
    require_platform,
)
from kiro.platform.usage import account_totals, daily_credits, member_totals, recent_usage

# Audit actor of every admin action
ADMIN_ACTOR = "admin"

USAGE_DAILY_DAYS = 30
RECENT_DEFAULT_LIMIT = 50
RECENT_MAX_LIMIT = 200
AUDIT_DEFAULT_LIMIT = 50
AUDIT_MAX_LIMIT = 200

# Largest id a query string may name (SQLite INTEGER range)
MAX_QUERY_ID = 2**63 - 1

MEMBER_INVITE_PATH = "/invite/"
OWNER_INVITE_PATH = "/join/"

# "YYYY-MM" with ASCII digits only (fullmatch, so no trailing newline)
_PERIOD_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_MEMBER_ACTOR_RE = re.compile(r"member:([0-9]{1,18})")

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_platform)])


# --- Request bodies ---


class CreateMemberBody(StrictBody):
    """Body of POST /members. allowance null means unlimited."""

    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    allowance: Optional[float] = Field(ge=0, allow_inf_nan=False, strict=True)
    concurrency: Optional[int] = Field(default=None, ge=1, le=MAX_CONCURRENCY, strict=True)


class UpdateMemberBody(StrictBody):
    """Body of PATCH /members/{id}: only the fields sent change."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_NAME_LENGTH)
    allowance: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    concurrency: Optional[int] = Field(default=None, ge=1, le=MAX_CONCURRENCY, strict=True)


class ExtraCreditsBody(StrictBody):
    """Body of POST /members/{id}/extra."""

    credits: float = Field(gt=0, allow_inf_nan=False, strict=True)


class AddPathBody(StrictBody):
    """Body of POST /accounts/path."""

    path: str = Field(min_length=1, max_length=MAX_PATH_LENGTH)
    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_ACCOUNT_NAME_LENGTH)


class LoginBody(StrictBody):
    """Body of POST /accounts/login."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_ACCOUNT_NAME_LENGTH)


class OwnerInviteBody(StrictBody):
    """Body of POST /accounts/owner-invite."""

    member_id: int = Field(ge=1, strict=True)


class UpdateAccountBody(StrictBody):
    """Body of PATCH /accounts/{id}: name and share_cap accept null (clear)."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_ACCOUNT_NAME_LENGTH)
    share_cap: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    overage_allowed: Optional[bool] = Field(default=None, strict=True)
    paused: Optional[bool] = Field(default=None, strict=True)


class SettingsBody(StrictBody):
    """Body of PATCH /settings."""

    debug_logging: bool = Field(strict=True)


# --- Errors and lookups ---


def _reject_nulls(body: BaseModel, fields: Tuple[str, ...]) -> None:
    """
    Refuse an explicit null for fields that cannot be cleared.

    Args:
        body: The parsed body.
        fields: Field names that must not be null when sent.

    Raises:
        PlatformApiError: 400 invalid_input naming the first such field.
    """
    for name in fields:
        if name in body.model_fields_set and getattr(body, name) is None:
            raise PlatformApiError(400, "invalid_input", f"{name}: Must not be null")


def _member_or_404(runtime: PlatformRuntime, member_id: int) -> Member:
    """
    Args:
        runtime: The platform runtime.
        member_id: Member id from the request.

    Returns:
        The member.

    Raises:
        PlatformApiError: 404 not_found.
    """
    member = runtime.members.get(member_id)
    if member is None:
        raise PlatformApiError(404, "not_found", "Member not found.")
    return member


def _enabled_member_or_error(runtime: PlatformRuntime, member_id: int) -> Member:
    """
    Args:
        runtime: The platform runtime.
        member_id: Member id from the request.

    Returns:
        The member, which is enabled.

    Raises:
        PlatformApiError: 404 not_found, or 400 invalid_input for a disabled member.
    """
    member = _member_or_404(runtime, member_id)
    if member.disabled_at is not None:
        raise PlatformApiError(
            400, "invalid_input", "This member is disabled. Enable the member first."
        )
    return member


def _record_or_404(registry: AccountRegistry, account_id: int) -> AccountRecord:
    """
    Args:
        registry: The account registry.
        account_id: Account id from the request.

    Returns:
        The live record.

    Raises:
        PlatformApiError: 404 not_found (unknown or removed).
    """
    record = registry.get(account_id)
    if record is None:
        raise PlatformApiError(404, "not_found", "Account not found.")
    return record


def _admin_flow_or_404(flows: DeviceFlowManager, flow_id: str) -> DeviceFlow:
    """
    Find a device flow the admin started; members' flows stay hidden.

    Args:
        flows: The device-flow manager.
        flow_id: Flow id from the request.

    Returns:
        The flow.

    Raises:
        PlatformApiError: 404 not_found (unknown, expired from memory, or a member's flow).
    """
    flow = flows.get(flow_id)
    if flow is None or flow.actor != ADMIN_ACTOR:
        raise PlatformApiError(404, "not_found", "Login not found.")
    return flow


async def _start_flow(
    flows: DeviceFlowManager,
    *,
    purpose: str,
    account_id: Optional[int] = None,
    name: Optional[str] = None,
) -> DeviceFlow:
    """
    Start a device-code login as the admin.

    Args:
        flows: The device-flow manager.
        purpose: PURPOSE_ADMIN_ADD or PURPOSE_REAUTH.
        account_id: Account to re-authorize (reauth).
        name: Label for a new account (admin_add).

    Returns:
        The pending flow.

    Raises:
        PlatformApiError: 400 invalid_input, or 502 login_unavailable when AWS
            refuses or cannot be reached.
    """
    try:
        return await flows.start(
            purpose=purpose, actor=ADMIN_ACTOR, account_id=account_id, name=name
        )
    except PlatformInputError as e:
        raise PlatformApiError(400, "invalid_input", str(e)) from None
    except DeviceAuthError as e:
        raise PlatformApiError(502, "login_unavailable", str(e)) from None


def _debug_logging(runtime: PlatformRuntime) -> bool:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        Whether debug logging is on now (the runtime switch).
    """
    return runtime.debug_mode.current() != "off"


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


# --- Response views ---


async def _requests_this_month(runtime: PlatformRuntime) -> Dict[int, Tuple[int, float]]:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        member_totals() for the current month.
    """
    return await member_totals(runtime.store, period_of(runtime.clock()))


def _member_row(
    runtime: PlatformRuntime, member: Member, totals: Dict[int, Tuple[int, float]]
) -> Dict[str, Any]:
    """
    Build one member row (no key hash and never a key).

    Args:
        runtime: The platform runtime.
        member: The member.
        totals: member_totals() for the current month.

    Returns:
        The member row of the admin API.
    """
    balance = runtime.ledger.balance(member)
    key = runtime.members.key_info(member.id)
    return {
        "id": member.id,
        "name": member.name,
        "role": member.role,
        "allowance": member.allowance_credits,
        "extra": balance.extra,
        "used": balance.used,
        "remaining": balance.remaining,
        "concurrency": member.concurrency,
        "in_flight": runtime.limiter.in_flight(member.id),
        "disabled": member.disabled_at is not None,
        "key_last4": key.last4 if key is not None else None,
        "key_last_used_at": key.last_used_at if key is not None else None,
        "requests_this_month": totals.get(member.id, (0, 0.0))[0],
    }


async def _one_member_row(runtime: PlatformRuntime, member: Member) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.
        member: The member.

    Returns:
        The member row, with this month's request count.
    """
    return _member_row(runtime, member, await _requests_this_month(runtime))


def _account_row(
    runtime: PlatformRuntime, registry: AccountRegistry, record: AccountRecord, now: float
) -> Dict[str, Any]:
    """
    Build one account row (no entry_json, db_path, pool id or token).

    Args:
        runtime: The platform runtime.
        registry: The account registry.
        record: The account's record.
        now: Current Unix time.

    Returns:
        The account row of the admin API. usage.limit is the snapshot's
        total_cap (Ruling R5); recovers_at is set while the pool parks the
        account as exhausted.
    """
    account = registry.manager.get_account(record.pool_id)
    snapshot = account.usage_snapshot if account is not None else None
    owner = None
    if record.owner_member_id is not None:
        member = runtime.members.get(record.owner_member_id)
        owner = {
            "id": record.owner_member_id,
            "name": member.name if member is not None else f"#{record.owner_member_id}",
        }
    usage = None
    if snapshot is not None:
        usage = {
            "current": snapshot.current_usage,
            "limit": snapshot.total_cap,
            "overage_enabled": snapshot.overage_enabled,
            "fetched_at": snapshot.fetched_at,
        }
    exhausted = account is not None and account.quota_state == QUOTA_EXHAUSTED
    return {
        "id": record.id,
        "name": record.name,
        "source": record.source,
        "owner": owner,
        "status": account_status(record, account, now),
        "usage": usage,
        "metered_since_poll": account.metered_credits if account is not None else 0.0,
        "recovers_at": account.quota_until if exhausted else None,
        "share_cap": record.share_cap_credits,
        "shared_this_month": registry.shared_credits(record.pool_id, period_of(now)),
        "overage_allowed": record.overage_allowed,
        "paused": record.paused,
        "reauth_needed": record.reauth_needed,
        "reauth_prompt": registry.reauth_prompt(record),
        "created_at": record.created_at,
    }


def _one_account_row(
    runtime: PlatformRuntime, registry: AccountRegistry, record: AccountRecord
) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.
        registry: The account registry.
        record: The record a service returned.

    Returns:
        The account row, from the registry's current record when it is live.
    """
    current = registry.get(record.id) or record
    return _account_row(runtime, registry, current, runtime.clock())


def _invite_view(path: str, invite: CreatedInvite) -> Dict[str, Any]:
    """
    Args:
        path: MEMBER_INVITE_PATH or OWNER_INVITE_PATH.
        invite: The new invite; its token is shown only in this response.

    Returns:
        {"invite_url": relative link, "expires_at"}.
    """
    return {"invite_url": f"{path}{invite.token}", "expires_at": invite.expires_at}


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


# --- Members ---


@router.get("/members", dependencies=[Depends(require_admin)])
async def list_members(runtime: PlatformRuntime = Depends(require_platform)) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        {"items": member rows, by id}.
    """
    totals = await _requests_this_month(runtime)
    return {
        "items": [
            _member_row(runtime, member, totals) for member in runtime.members.list_members()
        ]
    }


@router.post("/members", status_code=201, dependencies=[Depends(require_admin_write)])
async def create_member(
    body: CreateMemberBody, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Create a member and a member invite for it. If the invite cannot be
    created, the member stays (the admin can re-invite).

    Args:
        body: Name, allowance (null for unlimited) and optional concurrency.
        runtime: The platform runtime.

    Returns:
        201 {"member": row, "invite_url": "/invite/<token>", "expires_at"}.

    Raises:
        PlatformApiError: 400 invalid_input (invalid field or name taken).
    """
    concurrency = (
        body.concurrency if body.concurrency is not None else runtime.settings.default_concurrency
    )
    with input_errors():
        member = await runtime.members.create_member(
            body.name, allowance_credits=body.allowance, concurrency=concurrency,
            actor=ADMIN_ACTOR,
        )
    with input_errors():
        invite = await runtime.invites.create("member", member.id, actor=ADMIN_ACTOR)
    return {
        "member": await _one_member_row(runtime, member),
        **_invite_view(MEMBER_INVITE_PATH, invite),
    }


@router.patch("/members/{member_id}", dependencies=[Depends(require_admin_write)])
async def update_member(
    member_id: int, body: UpdateMemberBody, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Change the fields sent: name, allowance (null for unlimited), concurrency.

    Args:
        member_id: Member id.
        body: The fields to change.
        runtime: The platform runtime.

    Returns:
        The member row.

    Raises:
        PlatformApiError: 404 not_found, or 400 invalid_input.
    """
    _member_or_404(runtime, member_id)
    _reject_nulls(body, ("name", "concurrency"))
    sent = body.model_fields_set
    with input_errors():
        member = await runtime.members.update_member(
            member_id,
            actor=ADMIN_ACTOR,
            name=body.name,
            allowance_credits=body.allowance if "allowance" in sent else UNSET,
            concurrency=body.concurrency,
        )
    return await _one_member_row(runtime, member)


@router.post("/members/{member_id}/extra", dependencies=[Depends(require_admin_write)])
async def add_extra_credits(
    member_id: int, body: ExtraCreditsBody, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Grant extra credits for the current month.

    Args:
        member_id: Member id.
        body: Credits to add (> 0).
        runtime: The platform runtime.

    Returns:
        {"extra", "remaining"} for this month (remaining null when unlimited).

    Raises:
        PlatformApiError: 404 not_found, or 400 invalid_input.
    """
    _member_or_404(runtime, member_id)
    with input_errors():
        balance = await runtime.ledger.add_extra(member_id, body.credits, actor=ADMIN_ACTOR)
    return {"extra": balance.extra, "remaining": balance.remaining}


@router.post("/members/{member_id}/disable", dependencies=[Depends(require_admin_write)])
async def disable_member(
    member_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Disable a member: its key stops working and its web sessions end.

    Args:
        member_id: Member id.
        runtime: The platform runtime.

    Returns:
        The member row.

    Raises:
        PlatformApiError: 404 not_found.
    """
    _member_or_404(runtime, member_id)
    with input_errors():
        member = await runtime.members.set_disabled(member_id, True, actor=ADMIN_ACTOR)
    await runtime.sessions.revoke_member(member_id)
    return await _one_member_row(runtime, member)


@router.post("/members/{member_id}/enable", dependencies=[Depends(require_admin_write)])
async def enable_member(
    member_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Enable a member again (ended web sessions stay ended).

    Args:
        member_id: Member id.
        runtime: The platform runtime.

    Returns:
        The member row.

    Raises:
        PlatformApiError: 404 not_found.
    """
    _member_or_404(runtime, member_id)
    with input_errors():
        member = await runtime.members.set_disabled(member_id, False, actor=ADMIN_ACTOR)
    return await _one_member_row(runtime, member)


@router.post("/members/{member_id}/revoke-keys", dependencies=[Depends(require_admin_write)])
async def revoke_member_keys(
    member_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Revoke a member's keys and end its web sessions, so a browser signed in
    with a leaked key cannot reset itself a new one.

    Args:
        member_id: Member id.
        runtime: The platform runtime.

    Returns:
        {"revoked": number of keys revoked}.

    Raises:
        PlatformApiError: 404 not_found.
    """
    member = _member_or_404(runtime, member_id)
    revoked = await runtime.members.revoke_keys(member_id, actor=ADMIN_ACTOR)
    await runtime.sessions.revoke_member(member_id)
    logger.info(f"Admin revoked {revoked} key(s) of member '{member.name}'")
    return {"revoked": revoked}


@router.post("/members/{member_id}/invite", dependencies=[Depends(require_admin_write)])
async def reinvite_member(
    member_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Create a new member invite for an existing, enabled member (earlier
    unused member invites for it stop working).

    Args:
        member_id: Member id.
        runtime: The platform runtime.

    Returns:
        {"invite_url": "/invite/<token>", "expires_at"}.

    Raises:
        PlatformApiError: 404 not_found, or 400 invalid_input for a disabled member.
    """
    _enabled_member_or_error(runtime, member_id)
    with input_errors():
        invite = await runtime.invites.create("member", member_id, actor=ADMIN_ACTOR)
    return _invite_view(MEMBER_INVITE_PATH, invite)


# --- Accounts and device logins ---


@router.get("/accounts", dependencies=[Depends(require_admin)])
async def list_accounts(runtime: PlatformRuntime = Depends(require_platform)) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        {"items": account rows, by id}.

    Raises:
        PlatformApiError: 503 pool_unavailable.
    """
    registry = registry_of(runtime)
    now = runtime.clock()
    return {
        "items": [
            _account_row(runtime, registry, record, now) for record in registry.list_records()
        ]
    }


@router.post("/accounts/path", status_code=201, dependencies=[Depends(require_admin_write)])
async def add_path_account(
    body: AddPathBody, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Add an existing kiro-cli database on the gateway host (used in place).

    Args:
        body: Database path and optional name.
        runtime: The platform runtime.

    Returns:
        201 with the account row.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 400 invalid_input.
    """
    registry = registry_of(runtime)
    with input_errors():
        record = await registry.add_admin_path(body.path, name=body.name, actor=ADMIN_ACTOR)
    return _one_account_row(runtime, registry, record)


@router.post("/accounts/login", status_code=201, dependencies=[Depends(require_admin_write)])
async def start_login(
    body: Optional[LoginBody] = None, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Start an AWS device-code login that adds a new account.

    Args:
        body: Optional name for the new account (the body may be omitted).
        runtime: The platform runtime.

    Returns:
        201 with the flow's public view.

    Raises:
        PlatformApiError: 503 pool_unavailable, 400 invalid_input or 502 login_unavailable.
    """
    flows = device_flows_of(runtime)
    flow = await _start_flow(
        flows, purpose=PURPOSE_ADMIN_ADD, name=body.name if body is not None else None
    )
    return flow.public_dict()


@router.get("/flows/{flow_id}", dependencies=[Depends(require_admin)])
async def get_flow(
    flow_id: str, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Poll a device-code login the admin started.

    Args:
        flow_id: Flow id.
        runtime: The platform runtime.

    Returns:
        The flow's public view.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    return _admin_flow_or_404(device_flows_of(runtime), flow_id).public_dict()


@router.post(
    "/flows/{flow_id}/cancel", status_code=204, dependencies=[Depends(require_admin_write)]
)
async def cancel_flow(
    flow_id: str, runtime: PlatformRuntime = Depends(require_platform)
) -> Response:
    """
    Cancel a pending login the admin started (a finished one stays as it is).

    Args:
        flow_id: Flow id.
        runtime: The platform runtime.

    Returns:
        204.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    flows = device_flows_of(runtime)
    flow = _admin_flow_or_404(flows, flow_id)
    await flows.cancel(flow.id)
    return Response(status_code=204)


@router.post("/accounts/owner-invite", dependencies=[Depends(require_admin_write)])
async def create_owner_invite(
    body: OwnerInviteBody, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Create an account invite: the member logs in with AWS and the new
    account joins the pool as theirs.

    Args:
        body: The member who will own the account.
        runtime: The platform runtime.

    Returns:
        {"invite_url": "/join/<token>", "expires_at"}.

    Raises:
        PlatformApiError: 503 pool_unavailable, 404 not_found, or 400
            invalid_input for a disabled member.
    """
    registry_of(runtime)
    _enabled_member_or_error(runtime, body.member_id)
    with input_errors():
        invite = await runtime.invites.create("account", body.member_id, actor=ADMIN_ACTOR)
    return _invite_view(OWNER_INVITE_PATH, invite)


@router.patch("/accounts/{account_id}", dependencies=[Depends(require_admin_write)])
async def update_account(
    account_id: int, body: UpdateAccountBody, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Apply the fields sent, in the order name, share cap, overage, paused.
    The first invalid field stops the update; earlier fields stay applied.

    Args:
        account_id: Account id.
        body: name (null clears), share_cap (null removes the cap),
            overage_allowed, paused.
        runtime: The platform runtime.

    Returns:
        The account row.

    Raises:
        PlatformApiError: 503 pool_unavailable, 404 not_found, or 400 invalid_input.
    """
    registry = registry_of(runtime)
    record = _record_or_404(registry, account_id)
    _reject_nulls(body, ("overage_allowed", "paused"))
    sent = body.model_fields_set
    with input_errors():
        if "name" in sent:
            record = await registry.rename(account_id, body.name, actor=ADMIN_ACTOR)
        if "share_cap" in sent:
            record = await registry.set_share_cap(account_id, body.share_cap, actor=ADMIN_ACTOR)
        if "overage_allowed" in sent:
            record = await registry.set_overage_allowed(
                account_id, bool(body.overage_allowed), actor=ADMIN_ACTOR
            )
        if "paused" in sent:
            record = await registry.set_paused(account_id, bool(body.paused), actor=ADMIN_ACTOR)
    if sent:
        logger.info(f"Admin updated account {account_id}: {', '.join(sorted(sent))}")
    return _one_account_row(runtime, registry, record)


@router.post(
    "/accounts/{account_id}/reauth", status_code=201, dependencies=[Depends(require_admin_write)]
)
async def start_reauth(
    account_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Start an AWS device-code login that renews a gateway-owned account's tokens.

    Args:
        account_id: Account id.
        runtime: The platform runtime.

    Returns:
        201 with the flow's public view.

    Raises:
        PlatformApiError: 503 pool_unavailable, 404 not_found, 400
            not_gateway_owned, 400 invalid_input or 502 login_unavailable.
    """
    registry = registry_of(runtime)
    flows = device_flows_of(runtime)
    record = _record_or_404(registry, account_id)
    if not record.gateway_owned:
        raise PlatformApiError(
            400, "not_gateway_owned",
            "This account uses a kiro-cli database on the gateway host: log in again "
            "with kiro-cli there, then press re-check.",
        )
    flow = await _start_flow(flows, purpose=PURPOSE_REAUTH, account_id=account_id)
    return flow.public_dict()


@router.post("/accounts/{account_id}/recheck", dependencies=[Depends(require_admin_write)])
async def recheck_account(
    account_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Initialize an account again (e.g. after a kiro-cli login on the host).

    Args:
        account_id: Account id.
        runtime: The platform runtime.

    Returns:
        The account row.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    registry = registry_of(runtime)
    _record_or_404(registry, account_id)
    with input_errors():
        record = await registry.recheck(account_id, actor=ADMIN_ACTOR)
    return _one_account_row(runtime, registry, record)


@router.delete(
    "/accounts/{account_id}", status_code=204, dependencies=[Depends(require_admin_write)]
)
async def remove_account(
    account_id: int, runtime: PlatformRuntime = Depends(require_platform)
) -> Response:
    """
    Remove an account from the pool; for a gateway-owned account its stored
    tokens are deleted too (a file the gateway did not create never is).

    Args:
        account_id: Account id.
        runtime: The platform runtime.

    Returns:
        204.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    registry = registry_of(runtime)
    _record_or_404(registry, account_id)
    with input_errors():
        await registry.remove(account_id, actor=ADMIN_ACTOR)
    return Response(status_code=204)


# --- Usage, audit and settings ---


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
