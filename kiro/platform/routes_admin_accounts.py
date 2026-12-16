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
Account and device-login routes of the admin JSON API
(/api/admin/accounts/... and /api/admin/flows/...).

Part of the admin router: kiro.platform.routes_admin includes this router
under its /api/admin prefix and require_platform dependency, so include it
only through routes_admin.router. GET routes depend on require_admin, every
other method on require_admin_write (Ruling R23). Error mapping as in
routes_admin.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Response
from loguru import logger
from pydantic import Field

from kiro.account_manager import QUOTA_EXHAUSTED
from kiro.platform.accounts import (
    MAX_ACCOUNT_NAME_LENGTH,
    MAX_PATH_LENGTH,
    AccountRecord,
    AccountRegistry,
    account_status,
)
from kiro.platform.device_auth import (
    PURPOSE_ADMIN_ADD,
    PURPOSE_REAUTH,
    DeviceAuthError,
    DeviceFlow,
    DeviceFlowManager,
)
from kiro.platform.errors import PlatformInputError
from kiro.platform.periods import period_of
from kiro.platform.route_helpers import (
    ADMIN_ACTOR,
    StrictBody,
    device_flows_of,
    enabled_member_or_error,
    input_errors,
    invite_view,
    registry_of,
    reject_nulls,
)
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import (
    PlatformApiError,
    require_admin,
    require_admin_write,
    require_platform,
)

OWNER_INVITE_PATH = "/join/"

# Included by routes_admin.router, which adds the /api/admin prefix and
# require_platform
router = APIRouter()


# --- Request bodies ---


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


# --- Errors and lookups ---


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


# --- Response views ---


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
    enabled_member_or_error(runtime, body.member_id)
    with input_errors():
        invite = await runtime.invites.create("account", body.member_id, actor=ADMIN_ACTOR)
    return invite_view(OWNER_INVITE_PATH, invite)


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
    reject_nulls(body, ("overage_allowed", "paused"))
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
