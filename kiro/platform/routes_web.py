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
Web UI routes of the team account platform: the HTML pages, their static
files, sign-in, sign-out and the current session.

The pages and static files under web/ are read once at import time. Only
names found in web/static/ then are served, so a request can never reach
another file. Every route depends on require_platform, so with the platform
off each one is a plain 404.
"""

from pathlib import Path
from typing import Any, Dict, Tuple

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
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
    current_session,
    is_secure_request,
    require_platform,
    require_same_origin,
    require_session,
    require_session_write,
    verify_admin_secret,
)

MAX_LOGIN_FIELD_LENGTH = 256

WEB_DIR = Path(__file__).resolve().parent / "web"
HTML_MEDIA_TYPE = "text/html"
STATIC_MEDIA_TYPES = {".css": "text/css", ".js": "text/javascript"}
STATIC_CACHE_CONTROL = "no-cache"
LOGIN_PAGE = "/login"


def _load_pages(directory: Path) -> Dict[str, bytes]:
    """
    Read the HTML pages once.

    Args:
        directory: The web/pages directory.

    Returns:
        Page name without ".html" -> file bytes; empty when the directory is missing.
    """
    return {path.stem: path.read_bytes() for path in sorted(directory.glob("*.html"))}


def _load_static(directory: Path) -> Dict[str, Tuple[bytes, str]]:
    """
    Build the static allow-list: every .css and .js file directly in the directory.

    Args:
        directory: The web/static directory.

    Returns:
        File name -> (file bytes, media type); empty when the directory is missing.
    """
    return {
        path.name: (path.read_bytes(), STATIC_MEDIA_TYPES[path.suffix])
        for path in sorted(directory.glob("*"))
        if path.is_file() and path.suffix in STATIC_MEDIA_TYPES
    }


PAGES: Dict[str, bytes] = _load_pages(WEB_DIR / "pages")
STATIC_FILES: Dict[str, Tuple[bytes, str]] = _load_static(WEB_DIR / "static")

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


# --- Pages and static files ---


def _page(name: str) -> Response:
    """
    Args:
        name: Page name, e.g. "admin".

    Returns:
        The page as text/html; charset=utf-8.

    Raises:
        PlatformApiError: 404 not_found when the page did not ship.
    """
    body = PAGES.get(name)
    if body is None:
        logger.error(f"Web page '{name}' is missing from {WEB_DIR}")
        raise PlatformApiError(404, "not_found", "Not found.")
    return Response(content=body, media_type=HTML_MEDIA_TYPE)


def _login_redirect(path: str) -> RedirectResponse:
    """
    Args:
        path: The page to come back to after signing in (a fixed route path).

    Returns:
        303 to the login page with next set to the path.
    """
    return RedirectResponse(f"{LOGIN_PAGE}?next={path}", status_code=303)


@router.get("/admin")
async def admin_page(request: Request) -> Response:
    """
    The admin console. Needs an admin-secret session (decision 5).

    Args:
        request: The request.

    Returns:
        The page, or 303 to /login?next=/admin without an admin session.
    """
    session = await current_session(request)
    if session is None or not session.is_admin:
        return _login_redirect("/admin")
    return _page("admin")


@router.get("/me")
async def member_page(request: Request) -> Response:
    """
    The member pages. Needs a member session; an admin session is not one.

    Args:
        request: The request.

    Returns:
        The page, or 303 to /login?next=/me without a member session.
    """
    session = await current_session(request)
    if session is None or session.is_admin or session.member_id is None:
        return _login_redirect("/me")
    return _page("me")


@router.get(LOGIN_PAGE)
async def login_page() -> Response:
    """
    Returns:
        The sign-in page (always; its script reads ?next).
    """
    return _page("login")


@router.get("/invite/{token}")
async def invite_page(token: str) -> Response:
    """
    The member invite page. The token is read by the page's script from the
    URL; it is not looked up or logged here.

    Args:
        token: Invite token from the link (unused).

    Returns:
        The page (always; an invalid token is reported by the JSON API).
    """
    return _page("invite")


@router.get("/join/{token}")
async def join_page(token: str) -> Response:
    """
    The account owner's join page. The token is read by the page's script
    from the URL; it is not looked up or logged here.

    Args:
        token: Invite token from the link (unused).

    Returns:
        The page (always; an invalid token is reported by the JSON API).
    """
    return _page("join")


@router.get("/static/{name}")
async def static_file(name: str) -> Response:
    """
    Serve one file of the static allow-list built at import time. A name
    holding "/" never reaches this route, and every other name that is not
    on the list (".." included) is a 404.

    Args:
        name: File name from the path.

    Returns:
        The file with its media type and Cache-Control: no-cache.

    Raises:
        PlatformApiError: 404 not_found for any name off the allow-list.
    """
    entry = STATIC_FILES.get(name)
    if entry is None:
        raise PlatformApiError(404, "not_found", "Not found.")
    body, media_type = entry
    return Response(
        content=body, media_type=media_type, headers={"Cache-Control": STATIC_CACHE_CONTROL}
    )
