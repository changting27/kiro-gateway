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
Per-request ticket for an admitted member request, and the middleware that
settles it.

PlatformMiddleware binds a mutable holder in a ContextVar before calling the
app. Admission (deep inside the endpoint) stores the ticket in that holder, and
the credit sink adds metered credits to it. Code running in a copied context
(BaseHTTPMiddleware's inner task, the streaming body, the stream pump) sees the
same holder object, so whatever it records is visible to the middleware's
``finally``, which settles the ticket. A value set with ContextVar.set inside
the endpoint would not be visible there.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Tuple

import anyio
from fastapi.responses import JSONResponse
from loguru import logger

from kiro.account_scheduling import positive_credits
from kiro.observability import (
    OUTCOME_CLIENT_DISCONNECTED,
    OUTCOME_ERROR,
    current_metrics,
    outcome_from_status,
)
from kiro.platform.active import get_active_runtime
from kiro.platform.sessions import is_ui_path, security_headers
from kiro.platform.settings import host_name

# Paths besides the web UI that only an allowed Host may reach (DNS rebinding)
_HOST_CHECKED_PATHS = ("/metrics",)
# Longest Host header value quoted in the rejection log line
_MAX_LOGGED_HOST_LENGTH = 100


@dataclass
class RequestTicket:
    """
    An admitted member request, settled once when it ends.

    Attributes:
        member_id: Member id.
        member_name: Member name (for log lines).
        key_id: Key the request authenticated with.
        period: Month the request started in ("YYYY-MM"); it is charged there.
        started_at: Unix time of admission.
        api: "chat", "responses" or "messages".
        model: Client-requested model.
        stream: Whether the client asked for streaming.
        credits_by_account: Metered credits per pool account id (None on the
            legacy single-account path).
        slot_held: True while the request holds a concurrency slot.
        settled: True once settle ran.
    """

    member_id: int
    member_name: str
    key_id: int
    period: str
    started_at: float
    api: Optional[str] = None
    model: Optional[str] = None
    stream: Optional[bool] = None
    credits_by_account: Dict[Optional[str], float] = field(default_factory=dict)
    slot_held: bool = False
    settled: bool = False


class _TicketHolder:
    """Mutable slot shared by every context copied from one request."""

    __slots__ = ("ticket",)

    def __init__(self) -> None:
        """Start empty."""
        self.ticket: Optional[RequestTicket] = None


_holder_var: ContextVar[Optional[_TicketHolder]] = ContextVar(
    "kiro_platform_ticket_holder", default=None
)


@contextmanager
def ticket_holder() -> Iterator[_TicketHolder]:
    """
    Bind a fresh, empty ticket holder for the duration of a request.

    Yields:
        The holder.
    """
    holder = _TicketHolder()
    token = _holder_var.set(holder)
    try:
        yield holder
    finally:
        _holder_var.reset(token)


def ticket_tracking_available() -> bool:
    """
    Returns:
        True when a holder is bound (PlatformMiddleware runs for this request).
    """
    return _holder_var.get() is not None


def current_ticket() -> Optional[RequestTicket]:
    """
    Returns:
        The ticket bound for the current request, or None.
    """
    holder = _holder_var.get()
    return holder.ticket if holder is not None else None


def bind_ticket(ticket: RequestTicket) -> None:
    """
    Store the ticket in the current request's holder.

    Args:
        ticket: The admitted request's ticket.

    Raises:
        RuntimeError: If no holder is bound (PlatformMiddleware is not installed),
            because nothing would settle the ticket.
    """
    holder = _holder_var.get()
    if holder is None:
        raise RuntimeError("No ticket holder is bound; PlatformMiddleware is not installed")
    holder.ticket = ticket


def record_ticket_credits(pool_id: Optional[str], credits: Any) -> None:
    """
    Add metered credits to the current request's ticket.

    No-op without a ticket and for values that are not finite numbers above 0.

    Args:
        pool_id: Pool account that served the response, or None (legacy path).
        credits: Metered amount.
    """
    ticket = current_ticket()
    if ticket is None:
        return
    amount = positive_credits(credits)
    if amount is None:
        return
    if ticket.settled:
        logger.warning(
            f"{amount:g} credits metered after the request of member "
            f"'{ticket.member_name}' was settled; not charged"
        )
        return
    ticket.credits_by_account[pool_id] = ticket.credits_by_account.get(pool_id, 0.0) + amount


def _settle_outcome(status: Optional[int], *, cancelled: bool, completed: bool) -> str:
    """
    Classify a finished request (Ruling R10).

    Args:
        status: First response status sent, or None.
        cancelled: The request task was cancelled.
        completed: The app returned without raising.

    Returns:
        client_disconnected when cancelled; else the metrics record's outcome
        when set; else error when the app raised; else the status-derived outcome.
    """
    if cancelled:
        return OUTCOME_CLIENT_DISCONNECTED
    metrics = current_metrics()
    if metrics is not None and metrics.outcome:
        return metrics.outcome
    if not completed:
        return OUTCOME_ERROR
    return outcome_from_status(status)


def _host_checked(path: str) -> bool:
    """
    Args:
        path: Request path.

    Returns:
        True for web UI paths and /metrics, whose Host must be allowed; False
        for the /v1 API, /health and everything else.
    """
    if is_ui_path(path):
        return True
    return any(path == p or path.startswith(p + "/") for p in _HOST_CHECKED_PATHS)


def _request_host(scope: Dict[str, Any]) -> Optional[str]:
    """
    Args:
        scope: ASGI HTTP scope.

    Returns:
        The single Host header value, or None when it is missing or repeated.
    """
    values = [value for name, value in scope.get("headers") or () if name.lower() == b"host"]
    if len(values) != 1:
        return None
    return values[0].decode("latin-1")


def _host_rejected(scope: Dict[str, Any], allowed: FrozenSet[str]) -> Optional[str]:
    """
    Check a request's Host header against the allow-list.

    Args:
        scope: ASGI HTTP scope.
        allowed: Allowed host names (host_name() forms).

    Returns:
        None when the Host is allowed; otherwise what was presented, for the
        log line ("Host 'attacker.example'" or "no single Host header").
    """
    raw = _request_host(scope)
    if raw is not None and host_name(raw) in allowed:
        return None
    if raw is None:
        return "no single Host header"
    return f"Host {raw[:_MAX_LOGGED_HOST_LENGTH]!r}"


def _bad_host_response() -> JSONResponse:
    """
    Returns:
        421 bad_host in the platform error shape.
    """
    return JSONResponse(
        {
            "error": "bad_host",
            "message": "This host name is not allowed. Open the gateway by one of its "
            "allowed host names (PLATFORM_ALLOWED_HOSTS).",
        },
        status_code=421,
    )


def _with_security_headers(headers: Any) -> List[Tuple[bytes, bytes]]:
    """
    Replace any security headers the app set with the platform's values.

    Args:
        headers: The response's raw (name, value) header pairs.

    Returns:
        The headers without same-named entries, plus security_headers().
    """
    added = security_headers()
    names = {name for name, _ in added}
    kept = [(name, value) for name, value in headers or () if name.lower() not in names]
    return kept + added


class PlatformMiddleware:
    """
    Pure-ASGI middleware that settles every admitted member request and adds
    the security headers to web UI responses (paths is_ui_path accepts).

    Before anything else (routing, session lookup), a web UI or /metrics
    request whose Host is not in runtime.allowed_hosts gets 421 bad_host,
    which stops DNS rebinding. The /v1 API and /health are never checked.

    Install it inside ObservabilityMiddleware, so the request id and metrics
    record are bound when settle runs.
    """

    def __init__(self, app: Any) -> None:
        """
        Args:
            app: The next ASGI application.
        """
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        """
        Run one request with a ticket holder bound, then settle its ticket.

        Settle runs on completion, error, client disconnect and cancellation,
        shielded so a cancellation cannot skip it. Responses on UI paths get
        the security headers; /v1 API responses never do. A request refused
        for its Host never reaches the app.

        Args:
            scope: ASGI scope.
            receive: ASGI receive callable.
            send: ASGI send callable.
        """
        runtime = get_active_runtime()
        if scope.get("type") != "http" or runtime is None:
            await self.app(scope, receive, send)
            return

        status: Optional[int] = None
        path = str(scope.get("path", ""))
        ui_path = is_ui_path(path)

        async def send_wrapper(message: Dict[str, Any]) -> None:
            """Remember the first response status; add UI security headers."""
            nonlocal status
            if message.get("type") == "http.response.start":
                if status is None:
                    status = message.get("status")
                if ui_path:
                    message = {**message, "headers": _with_security_headers(message.get("headers"))}
            await send(message)

        if runtime.allowed_hosts is not None and _host_checked(path):
            rejected = _host_rejected(scope, runtime.allowed_hosts)
            if rejected is not None:
                logger.warning(
                    f"Refused a web UI or /metrics request with {rejected}: not an "
                    "allowed host name (PLATFORM_ALLOWED_HOSTS)"
                )
                await _bad_host_response()(scope, receive, send_wrapper)
                return

        cancelled = False
        completed = False
        with ticket_holder() as holder:
            try:
                await self.app(scope, receive, send_wrapper)
                completed = True
            except anyio.get_cancelled_exc_class():
                cancelled = True
                raise
            finally:
                ticket = holder.ticket
                if ticket is not None and not ticket.settled:
                    outcome = _settle_outcome(status, cancelled=cancelled, completed=completed)
                    with anyio.CancelScope(shield=True):
                        await runtime.settle(ticket, status, outcome)
