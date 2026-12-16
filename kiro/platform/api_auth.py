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
API-key check shared by the OpenAI and Anthropic dependencies.

With the platform off, the shared PROXY_API_KEY is compared in constant time.
With the platform on, the key must resolve to a member.
"""

import hmac
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from kiro import config
from kiro.platform.active import get_active_runtime

if TYPE_CHECKING:
    from kiro.platform.members import Member

MAX_PRESENTED_KEY_LENGTH = 256
_BEARER_PREFIX = "Bearer "


@dataclass(frozen=True)
class ApiCaller:
    """
    The authenticated caller of an API request.

    Attributes:
        member: The member, or None when the platform is off.
        key_id: The member key id, or None when the platform is off.
    """

    member: Optional["Member"]
    key_id: Optional[int]


_current_caller: ContextVar[Optional[ApiCaller]] = ContextVar(
    "kiro_api_caller", default=None
)


def bearer_token(header: Optional[str]) -> Optional[str]:
    """
    Extract the token from an "Authorization: Bearer <token>" value.

    Args:
        header: Header value, or None.

    Returns:
        Everything after the exact "Bearer " prefix, or None.
    """
    if not header or not header.startswith(_BEARER_PREFIX):
        return None
    return header[len(_BEARER_PREFIX):]


def authenticate_api_key(presented: Optional[str]) -> Optional[ApiCaller]:
    """
    Check a presented API key. Never raises.

    The length cap applies only with the platform on; with it off, the shared
    PROXY_API_KEY is compared whatever its length, as before the platform.
    PLATFORM_ENABLED and PROXY_API_KEY are read from kiro.config at call time.

    Args:
        presented: The key the client sent, or None.

    Returns:
        The caller on success, None when the key is missing or invalid.
    """
    if not presented:
        return None
    if not config.PLATFORM_ENABLED:
        try:
            ok = hmac.compare_digest(
                presented.encode("utf-8", "surrogatepass"),
                config.PROXY_API_KEY.encode("utf-8", "surrogatepass"),
            )
        except (UnicodeEncodeError, TypeError, ValueError):
            return None
        return ApiCaller(member=None, key_id=None) if ok else None

    if len(presented) > MAX_PRESENTED_KEY_LENGTH:
        return None
    runtime = get_active_runtime()
    if runtime is None:
        return None
    resolved = runtime.members.resolve(presented)
    if resolved is None:
        return None
    return ApiCaller(member=resolved.member, key_id=resolved.key_id)


def set_api_caller(caller: ApiCaller) -> None:
    """
    Record the caller for the current request task.

    Args:
        caller: The authenticated caller.
    """
    _current_caller.set(caller)


def current_api_caller() -> Optional[ApiCaller]:
    """
    Return the caller recorded for the current request.

    Returns:
        The caller, or None outside an authenticated request.
    """
    return _current_caller.get()
