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
Helpers shared by the platform's JSON routers (web, admin and member).

They map service errors to PlatformApiError, look up the parts of the
runtime that exist only once the account pool is attached, and start a web
session for a browser. The admin routers (routes_admin and its parts) also
share their audit actor, query-id bound, member lookups and invite view here.
"""

import contextlib
import sqlite3
from typing import Any, Dict, Iterator, Optional, Tuple

from fastapi import Request, Response
from loguru import logger
from pydantic import BaseModel, ConfigDict

from kiro.platform.accounts import AccountRegistry
from kiro.platform.device_auth import DeviceFlowManager
from kiro.platform.errors import PlatformInputError
from kiro.platform.invites import CreatedInvite
from kiro.platform.members import Member
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.store import PlatformStoreError
from kiro.platform.sessions import (
    PlatformApiError,
    WebSession,
    cookie_name,
    is_secure_request,
    set_session_cookie,
    too_many_attempts,
)


# What check_throttle refused, as named in its log line.
ATTEMPT_LOGIN = "login"
ATTEMPT_TOKEN_LOOKUP = "token lookup"

# Audit actor of every admin action
ADMIN_ACTOR = "admin"

# Largest id a query string may name (SQLite INTEGER range)
MAX_QUERY_ID = 2**63 - 1


class StrictBody(BaseModel):
    """Base of every platform request body: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")


@contextlib.contextmanager
def input_errors() -> Iterator[None]:
    """
    Turn a service's PlatformInputError into 400 invalid_input.

    Yields:
        Nothing; wraps the service call.

    Raises:
        PlatformApiError: 400 invalid_input with the service's safe message.
    """
    try:
        yield
    except PlatformInputError as e:
        raise PlatformApiError(400, "invalid_input", str(e)) from None


def registry_of(runtime: PlatformRuntime) -> AccountRegistry:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        The account registry.

    Raises:
        PlatformApiError: 503 pool_unavailable before the pool is attached.
    """
    if runtime.registry is None:
        raise PlatformApiError(503, "pool_unavailable", "The account pool is not available.")
    return runtime.registry


def device_flows_of(runtime: PlatformRuntime) -> DeviceFlowManager:
    """
    Args:
        runtime: The platform runtime.

    Returns:
        The device-flow manager.

    Raises:
        PlatformApiError: 503 pool_unavailable before the pool is attached.
    """
    if runtime.device_flows is None:
        raise PlatformApiError(503, "pool_unavailable", "The account pool is not available.")
    return runtime.device_flows


def check_throttle(
    runtime: PlatformRuntime, ip: str, kind: str, attempt: str = ATTEMPT_LOGIN
) -> None:
    """
    Refuse a login or token lookup from an IP with too many recent failures
    of that kind.

    Args:
        runtime: The platform runtime.
        ip: Client IP.
        kind: THROTTLE_ADMIN or THROTTLE_MEMBER.
        attempt: What is refused, for the log line: ATTEMPT_LOGIN or
            ATTEMPT_TOKEN_LOOKUP.

    Raises:
        PlatformApiError: 429 too_many_attempts with Retry-After.
    """
    retry = runtime.throttle.retry_after(ip, kind)
    if retry is not None:
        logger.warning(
            f"Refused a {attempt} from {ip}: too many failed attempts (retry in {retry} s)"
        )
        raise too_many_attempts(retry)


async def start_session(
    request: Request,
    response: Response,
    runtime: PlatformRuntime,
    *,
    member_id: Optional[int],
    is_admin: bool,
) -> WebSession:
    """
    End the browser's previous session, create a new one and set its cookie.

    Args:
        request: The request that signs the browser in.
        response: The response that receives the cookie.
        runtime: The platform runtime.
        member_id: The member, or None for the admin.
        is_admin: True for an admin login.

    Returns:
        The new session.
    """
    secure = is_secure_request(request, runtime.settings)
    previous = request.cookies.get(cookie_name(secure))
    if previous:
        await runtime.sessions.revoke(previous)
    raw_id, session = await runtime.sessions.create(member_id=member_id, is_admin=is_admin)
    set_session_cookie(response, raw_id, secure=secure)
    return session


async def open_session(
    request: Request,
    response: Response,
    runtime: PlatformRuntime,
    *,
    member_id: int,
) -> Tuple[WebSession, Optional[str]]:
    """
    Create a member session and set its cookie, keeping the browser's
    previous session for now.

    For a sign-in that can still fail after the session exists (an invite
    redeem): on failure the caller revokes only the new session, and the
    previous one keeps working; on success it ends the previous one with
    end_previous_session.

    Args:
        request: The request that signs the browser in.
        response: The response that receives the cookie.
        runtime: The platform runtime.
        member_id: The member.

    Returns:
        (the new session, the previous raw session id from the cookie, or None).
    """
    secure = is_secure_request(request, runtime.settings)
    previous = request.cookies.get(cookie_name(secure)) or None
    raw_id, session = await runtime.sessions.create(member_id=member_id, is_admin=False)
    set_session_cookie(response, raw_id, secure=secure)
    return session, previous


async def end_previous_session(runtime: PlatformRuntime, previous: Optional[str]) -> None:
    """
    End the session a browser had before open_session replaced its cookie.

    Runs after the sign-in succeeded, so a store failure is logged and not
    raised: the browser already holds the new cookie, and the old session
    is no longer reachable from it (it expires when idle).

    Args:
        runtime: The platform runtime.
        previous: The previous raw session id, or None.
    """
    if not previous:
        return
    try:
        await runtime.sessions.revoke(previous)
    except (sqlite3.Error, PlatformStoreError) as exc:
        logger.warning(
            f"Could not end the browser's previous web session ({type(exc).__name__}); "
            "it ends when idle"
        )


def member_view(member: Member) -> Dict[str, Any]:
    """
    Args:
        member: The member.

    Returns:
        The member's id and name.
    """
    return {"id": member.id, "name": member.name}


def reject_nulls(body: BaseModel, fields: Tuple[str, ...]) -> None:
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


def member_or_404(runtime: PlatformRuntime, member_id: int) -> Member:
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


def enabled_member_or_error(runtime: PlatformRuntime, member_id: int) -> Member:
    """
    Args:
        runtime: The platform runtime.
        member_id: Member id from the request.

    Returns:
        The member, which is enabled.

    Raises:
        PlatformApiError: 404 not_found, or 400 invalid_input for a disabled member.
    """
    member = member_or_404(runtime, member_id)
    if member.disabled_at is not None:
        raise PlatformApiError(
            400, "invalid_input", "This member is disabled. Enable the member first."
        )
    return member


def invite_view(path: str, invite: CreatedInvite) -> Dict[str, Any]:
    """
    Args:
        path: MEMBER_INVITE_PATH or OWNER_INVITE_PATH.
        invite: The new invite; its token is shown only in this response.

    Returns:
        {"invite_url": relative link, "expires_at"}.
    """
    return {"invite_url": f"{path}{invite.token}", "expires_at": invite.expires_at}
