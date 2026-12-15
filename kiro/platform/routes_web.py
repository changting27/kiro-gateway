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
Web UI routes of the team account platform: sign-in, sign-out and the
current session.

Every route depends on require_platform, so with the platform off each one
is a plain 404.
"""

from typing import Any, Dict

from fastapi import APIRouter, Depends, Request, Response
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from kiro.platform.route_helpers import check_throttle, member_view, start_session
from kiro.platform.runtime import PlatformRuntime
from kiro.platform.sessions import (
    THROTTLE_ADMIN,
    THROTTLE_MEMBER,
    PlatformApiError,
    WebSession,
    clear_session_cookie,
    client_ip,
    cookie_name,
    is_secure_request,
    require_platform,
    require_same_origin,
    require_session,
    require_session_write,
    verify_admin_secret,
)

MAX_LOGIN_FIELD_LENGTH = 256

router = APIRouter(dependencies=[Depends(require_platform)])


class AdminLoginBody(BaseModel):
    """Body of POST /api/login/admin."""

    model_config = ConfigDict(extra="forbid")

    secret: str = Field(max_length=MAX_LOGIN_FIELD_LENGTH)


class MemberLoginBody(BaseModel):
    """Body of POST /api/login/member."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(max_length=MAX_LOGIN_FIELD_LENGTH)


def _login_failed(runtime: PlatformRuntime, ip: str, kind: str) -> PlatformApiError:
    """
    Count and log a failed login. The presented value is never logged.

    Args:
        runtime: The platform runtime.
        ip: Client IP.
        kind: THROTTLE_ADMIN or THROTTLE_MEMBER (also used in the log line).

    Returns:
        The 401 invalid_credentials error to raise.
    """
    runtime.throttle.record_failure(ip, kind)
    logger.warning(f"Failed {kind} login from {ip}")
    message = "Wrong admin secret." if kind == THROTTLE_ADMIN else "Unknown or revoked key."
    return PlatformApiError(401, "invalid_credentials", message)


@router.post("/api/login/admin", dependencies=[Depends(require_same_origin)])
async def login_admin(
    body: AdminLoginBody,
    request: Request,
    response: Response,
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Sign in with the admin secret.

    Args:
        body: The presented secret.
        request: The request.
        response: Receives the session cookie.
        runtime: The platform runtime.

    Returns:
        {"role": "admin", "csrf_token": ...}.

    Raises:
        PlatformApiError: 429 too_many_attempts or 401 invalid_credentials.
    """
    ip = client_ip(request, runtime.settings)
    check_throttle(runtime, ip, THROTTLE_ADMIN)
    if not verify_admin_secret(body.secret, runtime.settings):
        raise _login_failed(runtime, ip, THROTTLE_ADMIN)
    runtime.throttle.record_success(ip, THROTTLE_ADMIN)
    session = await start_session(request, response, runtime, member_id=None, is_admin=True)
    logger.info(f"Admin signed in from {ip}")
    return {"role": "admin", "csrf_token": session.csrf_token}


@router.post("/api/login/member", dependencies=[Depends(require_same_origin)])
async def login_member(
    body: MemberLoginBody,
    request: Request,
    response: Response,
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Sign in with a member API key.

    Args:
        body: The presented key.
        request: The request.
        response: Receives the session cookie.
        runtime: The platform runtime.

    Returns:
        {"role": "member", "member": {"id", "name"}, "csrf_token": ...}.

    Raises:
        PlatformApiError: 429 too_many_attempts or 401 invalid_credentials.
    """
    ip = client_ip(request, runtime.settings)
    check_throttle(runtime, ip, THROTTLE_MEMBER)
    resolved = runtime.members.resolve(body.key)
    if resolved is None:
        raise _login_failed(runtime, ip, THROTTLE_MEMBER)
    runtime.throttle.record_success(ip, THROTTLE_MEMBER)
    member = resolved.member
    session = await start_session(
        request, response, runtime, member_id=member.id, is_admin=False
    )
    logger.info(f"Member '{member.name}' signed in from {ip}")
    return {"role": "member", "member": member_view(member), "csrf_token": session.csrf_token}


@router.post("/api/logout", status_code=204)
async def logout(
    request: Request,
    session: WebSession = Depends(require_session_write),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Response:
    """
    Sign out: end the session and clear the cookie.

    Args:
        request: The request.
        session: The session being ended.
        runtime: The platform runtime.

    Returns:
        204 with a cookie-clearing header.
    """
    secure = is_secure_request(request, runtime.settings)
    raw_id = request.cookies.get(cookie_name(secure), "")
    await runtime.sessions.revoke(raw_id)
    response = Response(status_code=204)
    clear_session_cookie(response, secure=secure)
    member = runtime.members.get(session.member_id) if session.member_id is not None else None
    who = f"Member '{member.name}'" if member is not None else "Admin"
    logger.info(f"{who} signed out")
    return response


@router.get("/api/session")
async def get_session(
    session: WebSession = Depends(require_session),
    runtime: PlatformRuntime = Depends(require_platform),
) -> Dict[str, Any]:
    """
    Describe the signed-in user.

    Args:
        session: The session.
        runtime: The platform runtime.

    Returns:
        {"role", "member": {"id", "name", "is_owner"} or None, "csrf_token"}.

    Raises:
        PlatformApiError: 401 login_required when not signed in.
    """
    if session.is_admin:
        return {"role": "admin", "member": None, "csrf_token": session.csrf_token}
    member = runtime.members.get(session.member_id) if session.member_id is not None else None
    if member is None:
        raise PlatformApiError(401, "login_required", "Sign in first.")
    registry = runtime.registry
    view = member_view(member)
    view["is_owner"] = bool(registry.owned_by(member.id)) if registry is not None else False
    return {"role": "member", "member": view, "csrf_token": session.csrf_token}
