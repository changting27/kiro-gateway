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
Member JSON API of the team account platform, member invite redemption and
the account owner's join flow.

``router`` serves the member pages (/api/me/...): GET routes depend on
require_member, every other method on require_member_write (Origin check
and CSRF token, Ruling R23). ``public_router`` serves the invite and join
links: their lookups need no session, the invite redemption checks the
Origin, and the join start and poll need a member session.

Every token lookup counts as a member-kind login failure when the token is
unknown, used or expired (Ruling R25), and a valid token never clears the
count. The count is taken before the lookup's first await and undone for a
valid token, so a concurrent burst from one IP is limited as well. Token
values never reach a log line; logs name the invite id.

Member responses never contain an account name, source, share cap, overage
flag, reauth_due_at, db_path, pool id, key hash, or another member's key
data (decision 7): the owner sees each account by its join date.
"""

from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, Request, Response
from loguru import logger
from pydantic import Field

from kiro.platform.accounts import AccountRecord, AccountRegistry, OwnerAccountUsage
from kiro.platform.device_auth import (
    INVITE_INVALID,
    PURPOSE_OWNER_JOIN,
    PURPOSE_REAUTH,
    STATE_SUCCEEDED,
    DeviceAuthError,
    DeviceFlow,
    DeviceFlowManager,
)
from kiro.platform.errors import PlatformInputError
from kiro.platform.invites import Invite, redeem_member_invite
from kiro.platform.members import Member
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.route_helpers import (
    ATTEMPT_TOKEN_LOOKUP,
    StrictBody,
    check_throttle,
    device_flows_of,
    input_errors,
    end_previous_session,
    member_view,
    open_session,
    registry_of,
)
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import (
    THROTTLE_MEMBER,
    PlatformApiError,
    WebSession,
    client_ip,
    current_session,
    require_member,
    require_member_write,
    require_platform,
    require_same_origin,
)
from kiro.platform.usage import daily_credits, member_totals, recent_usage

USAGE_DAILY_DAYS = 14
USAGE_RECENT_LIMIT = 20

# Where the join page sends the owner once the account is in the pool
JOIN_NEXT_PAGE = "/me#accounts"

_ACCOUNT_NOT_FOUND = "Account not found."
_INVITE_INVALID_MESSAGE = "This invite link is no longer valid. Ask the admin for a new one."

router = APIRouter(prefix="/api/me", dependencies=[Depends(require_platform)])
public_router = APIRouter(dependencies=[Depends(require_platform)])


class JoinStartBody(StrictBody):
    """Body of POST /api/join/{token}/start; consent must be true."""

    consent: bool = Field(default=False, strict=True)


# --- Helpers ---


def _actor(member: Member) -> str:
    """
    Args:
        member: The signed-in member.

    Returns:
        The member's audit actor, "member:<id>".
    """
    return f"member:{member.id}"


def _percent(used: float, allowance: Optional[float], extra: float) -> Optional[int]:
    """
    Args:
        used: Credits used this month.
        allowance: Monthly allowance, or None for unlimited.
        extra: Extra credits this month.

    Returns:
        round(used / (allowance + extra) * 100), not capped at 100 (the last
        request of a month can overshoot); 0 when allowance + extra is 0;
        None when unlimited.
    """
    if allowance is None:
        return None
    total = allowance + extra
    if total <= 0:
        return 0
    return round(used / total * 100)


def _owned_or_404(registry: AccountRegistry, account_id: int, member: Member) -> AccountRecord:
    """
    Find a live account the member owns. Another member's account, an admin
    account and an unknown id give the same 404, so existence is not revealed.

    Args:
        registry: The account registry.
        account_id: Account id from the request.
        member: The signed-in member.

    Returns:
        The record.

    Raises:
        PlatformApiError: 404 not_found.
    """
    record = registry.get(account_id)
    if record is None or record.owner_member_id != member.id:
        raise PlatformApiError(404, "not_found", _ACCOUNT_NOT_FOUND)
    return record


def _member_names(runtime: PlatformRuntime) -> Dict[int, str]:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        Member id -> name, for every member.
    """
    return {member.id: member.name for member in runtime.members.list_members()}


def _account_view(usage: OwnerAccountUsage) -> Dict[str, Any]:
    """
    Args:
        usage: One owned account's usage.

    Returns:
        The owner's account row (no name, rules or expiry: decision 7).
    """
    return {
        "id": usage.account_id,
        "joined_at": usage.joined_at,
        "paused": usage.paused,
        "reauth_prompt": usage.reauth_prompt,
        "total_credits": usage.total_credits,
        "by_member": [[name, credits] for name, credits in usage.by_member],
    }


def _owned_rows(
    runtime: PlatformRuntime, registry: AccountRegistry, member: Member
) -> Dict[int, Dict[str, Any]]:
    """
    Args:
        runtime: The platform runtime.
        registry: The account registry.
        member: The owner.

    Returns:
        Account id -> owner row, for this month, by id.
    """
    period = period_of(runtime.clock())
    return {
        usage.account_id: _account_view(usage)
        for usage in registry.owner_usage(member.id, period, _member_names(runtime))
    }


def _one_owned_row(
    runtime: PlatformRuntime, registry: AccountRegistry, member: Member, account_id: int
) -> Dict[str, Any]:
    """
    Args:
        runtime: The platform runtime.
        registry: The account registry.
        member: The owner.
        account_id: One of the owner's accounts.

    Returns:
        That account's owner row.

    Raises:
        PlatformApiError: 404 not_found when it is no longer the member's.
    """
    row = _owned_rows(runtime, registry, member).get(account_id)
    if row is None:
        raise PlatformApiError(404, "not_found", _ACCOUNT_NOT_FOUND)
    return row


def _require_device_login(runtime: PlatformRuntime) -> DeviceFlowManager:
    """
    Check that a device login can start now.

    Args:
        runtime: The platform runtime.

    Returns:
        The device-flow manager.

    Raises:
        PlatformApiError: 503 login_unavailable when device login is not
            configured, or 503 pool_unavailable before the pool is attached.
    """
    if not runtime.settings.device_login_configured:
        raise PlatformApiError(
            503, "login_unavailable",
            "AWS sign-in is not set up on this gateway. Ask the admin to configure it.",
        )
    return device_flows_of(runtime)


async def _start_member_flow(
    flows: DeviceFlowManager,
    member: Member,
    *,
    purpose: str,
    account_id: Optional[int] = None,
    invite_token: Optional[str] = None,
) -> DeviceFlow:
    """
    Start a device-code login as a member.

    Args:
        flows: The device-flow manager.
        member: The signed-in member.
        purpose: PURPOSE_OWNER_JOIN or PURPOSE_REAUTH.
        account_id: The owned account to re-authorize (reauth).
        invite_token: The account invite (owner_join).

    Returns:
        The pending flow.

    Raises:
        PlatformApiError: 410 invite_invalid when the invite stopped being
            valid meanwhile, 400 invalid_input (for example a login already in
            progress), or 502 login_unavailable when AWS refuses or cannot be
            reached.
    """
    try:
        return await flows.start(
            purpose=purpose,
            actor=_actor(member),
            owner_member_id=member.id if purpose == PURPOSE_OWNER_JOIN else None,
            account_id=account_id,
            invite_token=invite_token,
        )
    except PlatformInputError as e:
        if str(e) == INVITE_INVALID:
            raise PlatformApiError(410, "invite_invalid", _INVITE_INVALID_MESSAGE) from None
        raise PlatformApiError(400, "invalid_input", str(e)) from None
    except DeviceAuthError as e:
        raise PlatformApiError(502, "login_unavailable", str(e)) from None


async def _lookup_invite(
    runtime: PlatformRuntime, request: Request, token: str, kind: str
) -> Tuple[Optional[Invite], Optional[Member]]:
    """
    Look up an invite for a token from the URL, under the member-login throttle.

    The lookup counts as a failed member login for the client IP before its
    first await (_count_token_lookup), so a concurrent burst is limited too.
    A valid token undoes only its own count; it never clears earlier
    failures, so replaying one cannot reset them. An unknown, used or expired
    token, or one for a missing or disabled member, stays counted.

    Args:
        runtime: The platform runtime.
        request: The request (for the client IP).
        token: Untrusted token from the URL (never logged).
        kind: "member" or "account".

    Returns:
        (invite, its member), or (None, None) when the token is not valid.

    Raises:
        PlatformApiError: 429 too_many_attempts with Retry-After.
    """
    ip, counted_at = _count_token_lookup(runtime, request)
    invite = await runtime.invites.peek(token, kind)
    member = runtime.members.get(invite.target_member_id) if invite is not None else None
    problem = _invite_problem(kind, invite, member)
    if problem is not None:
        logger.warning(f"Lookup of {problem} from {ip}")
        return None, None
    runtime.throttle.forget_failure(ip, THROTTLE_MEMBER, counted_at)
    return invite, member


def _count_token_lookup(runtime: PlatformRuntime, request: Request) -> Tuple[str, float]:
    """
    Check the member-login throttle and count this token lookup as a failure.

    Runs without awaiting, so concurrent lookups from one IP see each
    other's counts: the sixth of a burst is refused even while the first
    five are still in flight. The caller undoes the count with
    LoginThrottle.forget_failure once the token proves valid.

    Args:
        runtime: The platform runtime.
        request: The request (for the client IP).

    Returns:
        (client IP, the time the attempt was counted at).

    Raises:
        PlatformApiError: 429 too_many_attempts with Retry-After.
    """
    ip = client_ip(request, runtime.settings)
    check_throttle(runtime, ip, THROTTLE_MEMBER, ATTEMPT_TOKEN_LOOKUP)
    return ip, runtime.throttle.record_failure(ip, THROTTLE_MEMBER)


def _invite_problem(kind: str, invite: Optional[Invite], member: Optional[Member]) -> Optional[str]:
    """
    Name why an invite cannot be used, for a log line.

    Args:
        kind: "member" or "account".
        invite: The invite peek found, or None.
        member: The invite's member, or None.

    Returns:
        None for a usable invite; otherwise a phrase such as "an unknown, used
        or expired member invite" or "a member invite for a disabled member".
    """
    if invite is None:
        return f"an unknown, used or expired {kind} invite"
    if member is None:
        return f"a {kind} invite for a missing member"
    if member.disabled_at is not None:
        return f"a {kind} invite for a disabled member"
    return None


def _invite_invalid() -> PlatformApiError:
    """
    Returns:
        The 410 invite_invalid error.
    """
    return PlatformApiError(410, "invite_invalid", _INVITE_INVALID_MESSAGE)


# --- My usage and my key ---


@router.get("/usage", dependencies=[Depends(require_member)])
async def get_my_usage(
    auth: Tuple[WebSession, Member] = Depends(require_member),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    The member's own use this month.

    Args:
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        {"name", "period", "resets_at", "allowance", "extra", "used",
        "remaining" (null when unlimited), "percent" (null when unlimited),
        "requests_this_month", "concurrency", "daily": [[date, credits]] for
        the 14 UTC days ending today, "recent": the 20 newest requests with
        ts, model, api, stream, credits and outcome}.
    """
    member = auth[1]
    now = runtime.clock()
    period = period_of(now)
    balance = runtime.ledger.balance(member)
    totals = await member_totals(runtime.store, period)
    daily = await daily_credits(
        runtime.store, member_id=member.id, days=USAGE_DAILY_DAYS, now=now
    )
    rows = await recent_usage(runtime.store, member_id=member.id, limit=USAGE_RECENT_LIMIT)
    return {
        "name": member.name,
        "period": period,
        "resets_at": next_reset_at(now),
        "allowance": balance.allowance,
        "extra": balance.extra,
        "used": balance.used,
        "remaining": balance.remaining,
        "percent": _percent(balance.used, balance.allowance, balance.extra),
        "requests_this_month": totals.get(member.id, (0, 0.0))[0],
        "concurrency": member.concurrency,
        "daily": [[day, credits] for day, credits in daily],
        "recent": [
            {
                "ts": row.ts,
                "model": row.model,
                "api": row.api,
                "stream": row.stream,
                "credits": row.credits,
                "outcome": row.outcome,
            }
            for row in rows
        ],
    }


@router.get("/key", dependencies=[Depends(require_member)])
async def get_my_key(
    auth: Tuple[WebSession, Member] = Depends(require_member),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Facts about the member's active key (never the key itself).

    Args:
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        {"last4", "created_at", "last_used_at"}, all null without a key.
    """
    info = runtime.members.key_info(auth[1].id)
    if info is None:
        return {"last4": None, "created_at": None, "last_used_at": None}
    return {"last4": info.last4, "created_at": info.created_at, "last_used_at": info.last_used_at}


@router.post("/key/reset", dependencies=[Depends(require_member_write)])
async def reset_my_key(
    auth: Tuple[WebSession, Member] = Depends(require_member_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Issue a new key and revoke the old one. The member's web sessions stay
    signed in (they belong to the member, not to a key).

    Args:
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        {"key": the new plaintext key, shown only in this response}.

    Raises:
        PlatformApiError: 400 invalid_input if the member is gone meanwhile.
    """
    member = auth[1]
    with input_errors():
        key = await runtime.members.issue_key(member.id, actor=_actor(member))
    logger.info(f"Member '{member.name}' reset their key")
    return {"key": key}


# --- Connected accounts (owners) ---


@router.get("/accounts", dependencies=[Depends(require_member)])
async def list_my_accounts(
    auth: Tuple[WebSession, Member] = Depends(require_member),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    The accounts the member joined, with this month's use by member.

    Args:
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        {"items": [{"id", "joined_at", "paused", "reauth_prompt",
        "total_credits", "by_member": [[name, credits]]}], "is_owner"}.

    Raises:
        PlatformApiError: 503 pool_unavailable.
    """
    member = auth[1]
    rows = _owned_rows(runtime, registry_of(runtime), member)
    return {"items": list(rows.values()), "is_owner": bool(rows)}


async def _set_paused(
    runtime: PlatformRuntime, member: Member, account_id: int, paused: bool
) -> Dict[str, Any]:
    """
    Pause or resume one of the member's accounts.

    Args:
        runtime: The platform runtime.
        member: The owner.
        account_id: Account id from the request.
        paused: Target state.

    Returns:
        The owner's account row.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    registry = registry_of(runtime)
    _owned_or_404(registry, account_id, member)
    try:
        await registry.set_paused(
            account_id, paused, actor=_actor(member), owner_member_id=member.id
        )
    except PlatformInputError:
        raise PlatformApiError(404, "not_found", _ACCOUNT_NOT_FOUND) from None
    return _one_owned_row(runtime, registry, member, account_id)


@router.post("/accounts/{account_id}/pause", dependencies=[Depends(require_member_write)])
async def pause_my_account(
    account_id: int,
    auth: Tuple[WebSession, Member] = Depends(require_member_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Pause one of the member's accounts: the pool stops using it.

    Args:
        account_id: Account id.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        The owner's account row.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    return await _set_paused(runtime, auth[1], account_id, True)


@router.post("/accounts/{account_id}/resume", dependencies=[Depends(require_member_write)])
async def resume_my_account(
    account_id: int,
    auth: Tuple[WebSession, Member] = Depends(require_member_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Resume one of the member's paused accounts.

    Args:
        account_id: Account id.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        The owner's account row.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    return await _set_paused(runtime, auth[1], account_id, False)


@router.post(
    "/accounts/{account_id}/reauth", status_code=201,
    dependencies=[Depends(require_member_write)],
)
async def reauth_my_account(
    account_id: int,
    auth: Tuple[WebSession, Member] = Depends(require_member_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Start an AWS device-code login that renews one of the member's accounts.

    Args:
        account_id: Account id.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        201 with the flow's public view.

    Raises:
        PlatformApiError: 503 pool_unavailable, 404 not_found, 503
            login_unavailable, 400 invalid_input or 502 login_unavailable.
    """
    member = auth[1]
    registry = registry_of(runtime)
    _owned_or_404(registry, account_id, member)
    flows = _require_device_login(runtime)
    flow = await _start_member_flow(flows, member, purpose=PURPOSE_REAUTH, account_id=account_id)
    return flow.public_dict()


@router.get("/flows/{flow_id}", dependencies=[Depends(require_member)])
async def get_my_flow(
    flow_id: str,
    auth: Tuple[WebSession, Member] = Depends(require_member),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Poll a device login the member started (a re-authorization or a join).

    Args:
        flow_id: Flow id.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        The flow's public view.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found (unknown, or
            started by someone else).
    """
    flow = device_flows_of(runtime).get(flow_id)
    if flow is None or flow.actor != _actor(auth[1]):
        raise PlatformApiError(404, "not_found", "Login not found.")
    return flow.public_dict()


@router.delete(
    "/accounts/{account_id}", status_code=204, dependencies=[Depends(require_member_write)]
)
async def leave_my_account(
    account_id: int,
    auth: Tuple[WebSession, Member] = Depends(require_member_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Response:
    """
    Take one of the member's accounts out of the pool (audited as
    account.leave). Only the tokens the gateway stored are deleted; the
    owner's own kiro-cli login is not touched.

    Args:
        account_id: Account id.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        204.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found.
    """
    member = auth[1]
    registry = registry_of(runtime)
    _owned_or_404(registry, account_id, member)
    try:
        await registry.remove(account_id, actor=_actor(member), owner_member_id=member.id)
    except PlatformInputError:
        raise PlatformApiError(404, "not_found", _ACCOUNT_NOT_FOUND) from None
    logger.info(f"Member '{member.name}' took account {account_id} out of the pool")
    return Response(status_code=204)


# --- Member invites (public) ---


@public_router.get("/api/invite/{token}")
async def peek_member_invite(
    token: str, request: Request, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Tell the invite page whether a member invite can still be redeemed.

    Args:
        token: Invite token from the link (never logged).
        request: The request.
        runtime: The platform runtime.

    Returns:
        {"valid": bool, "name": the invited member's name or null}.

    Raises:
        PlatformApiError: 429 too_many_attempts.
    """
    _, member = await _lookup_invite(runtime, request, token, "member")
    return {"valid": member is not None, "name": member.name if member is not None else None}


@public_router.post("/api/invite/{token}/redeem", dependencies=[Depends(require_same_origin)])
async def redeem_invite(
    token: str,
    request: Request,
    response: Response,
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Redeem a member invite: issue the member's key and sign this browser in
    as that member (decision 4). The invite is consumed and the key issued in
    one transaction, so a token redeems at most once.

    The session (for the member peek found) is created before that
    transaction, so a session-store failure consumes nothing, and once the
    key exists nothing can fail before it is returned. The browser's
    previous session is ended only after the redeem succeeded (a failure to
    end it is logged). When the redeem fails (the invite was used or its
    member disabled meanwhile, or the store raised), only the new session
    is revoked: its cookie is never sent, and the previous session keeps
    working.

    Args:
        token: Invite token from the link (never logged).
        request: The request.
        response: Receives the session cookie.
        runtime: The platform runtime.

    Returns:
        {"key": plaintext key shown only here, "member": {"id", "name"},
        "csrf_token"}.

    Raises:
        PlatformApiError: 429 too_many_attempts, or 410 invite_invalid for an
            unknown, used or expired token or a disabled member.
    """
    ip, counted_at = _count_token_lookup(runtime, request)
    invite = await runtime.invites.peek(token, "member")
    invited = runtime.members.get(invite.target_member_id) if invite is not None else None
    problem = _invite_problem("member", invite, invited)
    if invite is None or invited is None or problem is not None:
        logger.warning(f"Refused to redeem {problem} from {ip}")
        raise _invite_invalid()
    session, previous = await open_session(request, response, runtime, member_id=invited.id)
    result: Optional[Tuple[Member, str]] = None
    try:
        result = await redeem_member_invite(runtime.invites, runtime.members, token)
    finally:
        if result is None:
            await runtime.sessions.revoke_session(session)
    if result is None:
        logger.warning(
            f"Refused to redeem invite {invite.id} from {ip}: "
            "it was used, or its member disabled, after the lookup"
        )
        raise _invite_invalid()
    runtime.throttle.forget_failure(ip, THROTTLE_MEMBER, counted_at)
    await end_previous_session(runtime, previous)
    member, key = result
    logger.info(f"Member '{member.name}' redeemed invite {invite.id} from {ip}")
    return {"key": key, "member": member_view(member), "csrf_token": session.csrf_token}


# --- Account owner join (public link, member session) ---


async def _session_member(runtime: PlatformRuntime, request: Request) -> Optional[Member]:
    """
    Args:
        runtime: The platform runtime.
        request: The request.

    Returns:
        The signed-in, enabled member, or None (signed out or an admin session).
    """
    session = await current_session(request)
    if session is None or session.is_admin or session.member_id is None:
        return None
    member = runtime.members.get(session.member_id)
    if member is None or member.disabled_at is not None:
        return None
    return member


@public_router.get("/api/join/{token}")
async def peek_join_invite(
    token: str, request: Request, runtime: PlatformRuntime = Depends(require_platform)
) -> Dict[str, Any]:
    """
    Tell the join page what to show for an account invite.

    Args:
        token: Invite token from the link (never logged).
        request: The request.
        runtime: The platform runtime.

    Returns:
        {"valid", "needs_login" (no member session), "member_matches" (the
        session's member is the invited member)}.

    Raises:
        PlatformApiError: 429 too_many_attempts.
    """
    invite, _ = await _lookup_invite(runtime, request, token, "account")
    member = await _session_member(runtime, request)
    return {
        "valid": invite is not None,
        "needs_login": member is None,
        "member_matches": (
            invite is not None and member is not None
            and member.id == invite.target_member_id
        ),
    }


@public_router.post(
    "/api/join/{token}/start", status_code=201, dependencies=[Depends(require_member_write)]
)
async def start_join(
    token: str,
    request: Request,
    body: Optional[JoinStartBody] = None,
    auth: Tuple[WebSession, Member] = Depends(require_member_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Start the AWS device-code login that joins the member's account to the
    pool. The invite is checked now and used only when the login succeeds.

    Checks, in order: the token is valid, the session's member is the invited
    member, consent is true, device login is configured.

    Args:
        token: Invite token from the link (never logged).
        request: The request.
        body: {"consent": true}; a missing body counts as no consent.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        201 with the flow's public view.

    Raises:
        PlatformApiError: 429 too_many_attempts, 410 invite_invalid, 403
            wrong_member, 400 consent_required, 503 login_unavailable, 503
            pool_unavailable, 400 invalid_input or 502 login_unavailable.
    """
    member = auth[1]
    invite, _ = await _lookup_invite(runtime, request, token, "account")
    if invite is None:
        raise _invite_invalid()
    if invite.target_member_id != member.id:
        logger.warning(f"Member '{member.name}' tried to use invite {invite.id} of another member")
        raise PlatformApiError(
            403, "wrong_member",
            "This invite is for another member. Sign in with the invited member's key.",
        )
    if body is None or body.consent is not True:
        raise PlatformApiError(
            400, "consent_required", "Agree to share this account with the team first."
        )
    flows = _require_device_login(runtime)
    flow = await _start_member_flow(flows, member, purpose=PURPOSE_OWNER_JOIN, invite_token=token)
    logger.info(f"Member '{member.name}' started joining an account with invite {invite.id}")
    return flow.public_dict()


@public_router.get("/api/join/{token}/flows/{flow_id}", dependencies=[Depends(require_member)])
async def get_join_flow(
    token: str,
    flow_id: str,
    auth: Tuple[WebSession, Member] = Depends(require_member),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Poll a join the member started. The token in the path is not looked up:
    the invite is used once the login succeeds, and the flow itself names
    its member.

    Args:
        token: Invite token from the link (ignored, never logged).
        flow_id: Flow id.
        auth: (session, member).
        runtime: The platform runtime.

    Returns:
        The flow's public view, plus "next": "/me#accounts" once it succeeded.

    Raises:
        PlatformApiError: 503 pool_unavailable, or 404 not_found (unknown, or
            not a join this member started).
    """
    flow = device_flows_of(runtime).get(flow_id)
    if flow is None or flow.purpose != PURPOSE_OWNER_JOIN or flow.owner_member_id != auth[1].id:
        raise PlatformApiError(404, "not_found", "Login not found.")
    view = flow.public_dict()
    if flow.state == STATE_SUCCEEDED:
        view["next"] = JOIN_NEXT_PAGE
    return view
