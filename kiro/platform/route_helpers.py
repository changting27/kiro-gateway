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
session for a browser.
"""

import contextlib
from typing import Any, Dict, Iterator, Optional

from fastapi import Request, Response
from loguru import logger
from pydantic import BaseModel, ConfigDict

from kiro.platform.accounts import AccountRegistry
from kiro.platform.device_auth import DeviceFlowManager
from kiro.platform.errors import PlatformInputError
from kiro.platform.members import Member
from kiro.platform.runtime import PlatformRuntime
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


def member_view(member: Member) -> Dict[str, Any]:
    """
    Args:
        member: The member.

    Returns:
        The member's id and name.
    """
    return {"id": member.id, "name": member.name}
