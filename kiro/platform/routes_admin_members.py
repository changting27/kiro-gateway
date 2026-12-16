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
Member routes of the admin JSON API (/api/admin/members/...).

Part of the admin router: kiro.platform.routes_admin includes this router
under its /api/admin prefix and require_platform dependency, so include it
only through routes_admin.router. GET routes depend on require_admin, every
other method on require_admin_write (Ruling R23). Error mapping as in
routes_admin.
"""

from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends
from loguru import logger
from pydantic import Field

from kiro.platform.members import MAX_CONCURRENCY, MAX_NAME_LENGTH, UNSET, Member
from kiro.platform.periods import period_of
from kiro.platform.route_helpers import (
    ADMIN_ACTOR,
    StrictBody,
    enabled_member_or_error,
    input_errors,
    invite_view,
    member_or_404,
    reject_nulls,
)
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import require_admin, require_admin_write, require_platform
from kiro.platform.usage import member_totals

MEMBER_INVITE_PATH = "/invite/"

# Included by routes_admin.router, which adds the /api/admin prefix and
# require_platform
router = APIRouter()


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
        **invite_view(MEMBER_INVITE_PATH, invite),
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
    member_or_404(runtime, member_id)
    reject_nulls(body, ("name", "concurrency"))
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
    member_or_404(runtime, member_id)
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
    member_or_404(runtime, member_id)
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
    member_or_404(runtime, member_id)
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
    member = member_or_404(runtime, member_id)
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
    enabled_member_or_error(runtime, member_id)
    with input_errors():
        invite = await runtime.invites.create("member", member_id, actor=ADMIN_ACTOR)
    return invite_view(MEMBER_INVITE_PATH, invite)
