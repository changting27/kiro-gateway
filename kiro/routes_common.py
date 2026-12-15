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
Shared request-execution machinery for every generation endpoint.

``/v1/chat/completions``, ``/v1/responses`` and ``/v1/messages`` translate a client request
into a single Kiro ``generateAssistantResponse`` call and then re-stream (or
collect) the Kiro event stream back to the client. The surrounding plumbing is
identical for all endpoints:

* Account-System failover loop (try each account, classify errors as FATAL vs
  RECOVERABLE, honour Circuit Breaker) **or** the legacy single-account path.
* Per-request ``KiroHttpClient`` selection (per-request client for streaming to
  avoid CLOSE_WAIT leaks, shared pooled client for non-streaming).
* Uniform error shaping (Kiro error → enhanced error → endpoint-specific body)
  and debug-log flushing.
* The streaming wrapper that owns client-disconnect handling, upstream cleanup,
  access logging, and debug-buffer flushing.

Only the endpoint-specific concerns differ: how the Kiro payload is built, how
the Kiro stream is formatted for the client (SSE), how a non-streaming response
is collected, and how error bodies and terminal stream frames are shaped. Those
are injected as callables so this
module stays endpoint-agnostic. This is the single source of truth for the
failover/error behaviour — endpoints must not re-implement it.
"""

import asyncio
import functools
import json
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncGenerator, Awaitable, Callable, Dict, Optional, Tuple

import anyio
import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from loguru import logger
from starlette.types import Message, Receive

from kiro.config import (
    ACCOUNT_FAILOVER_MAX_SECONDS,
    PROFILE_ARN,
    get_kiro_generate_assistant_response_url,
)
from kiro import config as kiro_config
from kiro.http_client import KiroHttpClient
from kiro.refusal_fallback import (
    RefusalFallbackSession,
    bind_refusal_fallback,
    fallback_models_for,
    parse_fallback_chains,
    replace_model_id,
)
from kiro.account_errors import (
    ACCOUNT_AUTH_FAILURE_CLIENT_STATUS,
    ACCOUNT_AUTH_FAILURE_REASON,
    ACCOUNT_AUTH_FAILURE_STATUS,
    AccountAuthError,
)
from kiro.observability import OUTCOME_CLIENT_DISCONNECTED, OUTCOME_ERROR, enrich_current_metrics
from kiro.streaming_core import UpstreamStreamError, collect_nonstreaming_with_retry
from kiro.web_search import WebSearchSession, inject_web_search_tool
from kiro.account_scheduling import bind_credit_sink
from kiro.platform.active import get_active_runtime
from kiro.platform.ticket import record_ticket_credits
from kiro.utils import generate_conversation_id
from kiro.kiro_errors import (
    KiroErrorInfo,
    build_all_accounts_unavailable_message,
    parse_upstream_error,
)

if TYPE_CHECKING:
    from kiro.platform.runtime import Rejection

# Import debug_logger (optional — may be unavailable in minimal deployments)
try:
    from kiro.debug_logger import debug_logger
except ImportError:  # pragma: no cover - debug logger is always present in practice
    debug_logger = None


# ==================================================================================================
# Callback type aliases
# ==================================================================================================

# (conversation_id, profile_arn) -> Kiro payload dict. May raise ValueError for
# unrecoverable request-shape problems (surfaced to the client as HTTP 400).
PayloadBuilder = Callable[[str, str], Dict[str, Any]]

# Produces the client-facing SSE chunk stream for one Kiro response. Owns
# first-token-retry and API-specific formatting. Called with keyword arguments:
#   http_client, initial_response, make_retry_request, auth_manager, model_cache
StreamFactory = Callable[..., AsyncGenerator[str, None]]

# Collects a single (already status-checked) Kiro response into the final
# client JSON body. Called with (http_client, response, auth_manager, model_cache).
# Wrapped by the executor in collect_nonstreaming_with_retry for mid-stream recovery.
ResponseCollector = Callable[..., Awaitable[Dict[str, Any]]]

# (error_info, status_code, context_limit) -> (http_status, error_body_dict).
# Lets each endpoint attach its own token estimate / max-output value while
# sharing the executor's context-limit lookup.
ErrorResponseBuilder = Callable[[Any, int, int], Tuple[int, Dict[str, Any]]]

# (http_status, message, *, invalid_request[, rate_limited]) -> client error
# body for gateway-generated errors (no account, bad payload, internal error,
# all accounts failed, member admission). ``invalid_request`` is True only for a
# payload-conversion failure; a forwarded upstream status (e.g. a single-account
# 400 after exhaustion) is not a client request error. ``rate_limited=True`` is
# passed only for a member's own concurrency or allowance 429. When omitted the
# executor raises HTTPException instead (OpenAI behaviour).
ClientErrorBuilder = Callable[..., Dict[str, Any]]

# Exception -> terminal SSE text emitted when a stream fails mid-way. When
# omitted the stream wrapper emits ``data: [DONE]``.
StreamErrorChunk = Callable[[Exception], str]


@dataclass(frozen=True)
class StreamKeepalive:
    """
    Keepalive frame an endpoint emits while its stream has nothing to forward.

    Attributes:
        chunk: SSE text sent as keepalive.
        after_first_chunk: Only send keepalives once the stream has produced
            its first real chunk. Needed when the frame is a protocol event that
            must not precede the stream's opening event (Anthropic ``ping``
            before ``message_start``); SSE comments may be sent at any time.
    """

    chunk: str
    after_first_chunk: bool = False


# SSE comment line: ignored by every SSE parser, so it is valid on any surface.
SSE_COMMENT_KEEPALIVE = StreamKeepalive(chunk=": keepalive\n\n")

# Seconds the stream wrapper waits for upstream cleanup after the client left.
STREAM_CLEANUP_TIMEOUT_SECONDS: float = 5.0

# Status recorded for a request whose client disconnected before the response
# was sent (nginx convention; never actually delivered to anyone).
CLIENT_CLOSED_REQUEST_STATUS_CODE: int = 499


class ClientDisconnectedError(Exception):
    """Raised when the client disconnects while a non-streaming response is collected."""


class _ClosingStreamingResponse(StreamingResponse):
    """
    StreamingResponse that finalizes its body generator before returning.

    On a client disconnect Starlette cancels the response task. When the
    cancellation lands while the task waits in ``send()`` (the client stopped
    reading), the body generator stays suspended at a ``yield`` and is only
    finalized later by the event loop - after the request has been recorded as
    completed, and with the upstream response still open until then. Closing it
    here runs the stream wrapper's cleanup and outcome recording in time.
    """

    async def __call__(self, scope: Any, receive: Receive, send: Any) -> None:
        """
        Send the response, then close the body generator.

        Args:
            scope: ASGI connection scope.
            receive: ASGI receive callable.
            send: ASGI send callable.
        """
        try:
            await super().__call__(scope, receive, send)
        finally:
            closer = getattr(self.body_iterator, "aclose", None)
            if closer is not None:
                with anyio.CancelScope(shield=True):
                    with anyio.move_on_after(STREAM_CLEANUP_TIMEOUT_SECONDS):
                        await closer()


def _upstream_error_response(
    *,
    error_info: KiroErrorInfo,
    status_code: int,
    endpoint: str,
    context_limit: int,
    build_error_response: ErrorResponseBuilder,
) -> JSONResponse:
    """
    Forward a parsed upstream error to the client in the endpoint's error shape.

    Logs the failure, flushes the debug artifacts, and renders the body with the
    endpoint's builder (which also handles context-overflow reshaping).

    Args:
        error_info: Parsed upstream error.
        status_code: Upstream HTTP status code.
        endpoint: Endpoint label used in log lines.
        context_limit: Model input-token limit for the overflow message.
        build_error_response: Endpoint-specific upstream error body builder.

    Returns:
        A JSONResponse carrying the endpoint-specific error body.
    """
    logger.warning(
        f"HTTP {status_code} - POST {endpoint} - {error_info.user_message[:100]}"
    )
    if debug_logger:
        debug_logger.flush_on_error(status_code, error_info.user_message)

    client_status, error_body = build_error_response(
        error_info, status_code, context_limit
    )
    return JSONResponse(status_code=client_status, content=error_body)


# Returned when the account pool has no accounts (possible with the platform on)
EMPTY_POOL_MESSAGE = "No Kiro accounts are in the pool. An admin can add one on the Accounts page."


def _gateway_error(
    build_client_error: Optional[ClientErrorBuilder],
    status_code: int,
    message: str,
    *,
    invalid_request: bool = False,
    rate_limited: bool = False,
    headers: Optional[Dict[str, str]] = None,
) -> JSONResponse:
    """
    Produce the client response for a gateway-generated error.

    Args:
        build_client_error: Endpoint-specific error body builder, or ``None``.
        status_code: HTTP status to return.
        message: Human-readable error message.
        invalid_request: True only when the client request itself could not be
            converted (payload ``ValueError``). The status alone cannot tell
            this apart from a forwarded upstream 400.
        rate_limited: True for a member's own concurrency or allowance 429;
            passed to the builder only when True, so builders that predate it
            keep working.
        headers: Extra response headers (e.g. ``Retry-After``), or ``None``.

    Returns:
        A JSONResponse carrying the endpoint-specific error body.

    Raises:
        HTTPException: When ``build_client_error`` is ``None`` (OpenAI behaviour).
    """
    if build_client_error is None:
        raise HTTPException(status_code=status_code, detail=message, headers=headers)
    extra: Dict[str, bool] = {"rate_limited": True} if rate_limited else {}
    return JSONResponse(
        status_code=status_code,
        content=build_client_error(
            status_code, message, invalid_request=invalid_request, **extra
        ),
        headers=headers,
    )


def _admission_error(
    rejection: "Rejection", build_client_error: Optional[ClientErrorBuilder]
) -> JSONResponse:
    """
    Produce the client response for a member request that was not admitted.

    Args:
        rejection: Why the platform rejected the request.
        build_client_error: Endpoint-specific error body builder, or ``None``.

    Returns:
        A JSONResponse in the surface's error envelope with ``Retry-After``.

    Raises:
        HTTPException: When ``build_client_error`` is ``None`` (OpenAI behaviour).
    """
    return _gateway_error(
        build_client_error,
        rejection.status,
        rejection.message,
        rate_limited=rejection.status == 429,
        headers={"Retry-After": str(rejection.retry_after)},
    )


def admit_member_request(
    *,
    model: str,
    stream: bool,
    endpoint: str,
    build_client_error: Optional[ClientErrorBuilder] = None,
) -> Optional[JSONResponse]:
    """
    Run platform admission for a generation request.

    The single entry point for every path that sends a member's request to
    Kiro (``execute_kiro_request`` and Anthropic native web search), so the
    concurrency slot, allowance check and ticket are the same everywhere. A
    no-op while the platform is off or for a request without a member.

    Args:
        model: Client-requested model.
        stream: Whether the client asked for streaming.
        endpoint: Request path, e.g. ``/v1/messages``.
        build_client_error: Endpoint-specific error body builder, or ``None``.

    Returns:
        ``None`` when the request may proceed (a ticket is bound for members),
        else the rejection response in the surface's error envelope.

    Raises:
        HTTPException: For a rejection when ``build_client_error`` is ``None``
            (OpenAI behaviour).
    """
    runtime = get_active_runtime()
    if runtime is None:
        return None
    rejection = runtime.admit(model=model, stream=stream, endpoint=endpoint)
    if rejection is None:
        return None
    return _admission_error(rejection, build_client_error)


def _record_account_credits(account_manager: Any, account_id: str, credits: float) -> None:
    """
    Credit sink for the account-system path: one metered amount reaches the
    account pool's usage estimate and the member's request ticket.

    Args:
        account_manager: The AccountManager.
        account_id: Account that served the response.
        credits: Validated positive credit amount.
    """
    record_ticket_credits(account_id, credits)
    account_manager.record_credits(account_id, credits)


def _monotonic_now() -> float:
    """
    Read the monotonic clock (patch point for failover-deadline tests).

    Returns:
        ``time.monotonic()``.
    """
    return time.monotonic()


def _wall_now() -> float:
    """
    Read the wall clock (patch point for quota-recovery tests).

    Returns:
        ``time.time()``.
    """
    return time.time()


def _pool_unavailable_error(
    account_manager: Any,
    build_client_error: Optional[ClientErrorBuilder],
) -> JSONResponse:
    """
    Produce the 429 for a multi-account pool where every account is quota-limited.

    Args:
        account_manager: The AccountManager (provides the earliest recovery time).
        build_client_error: Endpoint-specific error body builder, or ``None``.

    Returns:
        A 429 JSONResponse with ``Retry-After`` when the recovery time is known.

    Raises:
        HTTPException: When ``build_client_error`` is ``None`` (OpenAI behaviour).
    """
    now = _wall_now()
    retry_at = account_manager.get_earliest_recovery(now)
    message = build_all_accounts_unavailable_message(retry_at, now)
    headers: Optional[Dict[str, str]] = None
    if retry_at is not None:
        try:
            headers = {"Retry-After": str(max(1, math.ceil(retry_at - now)))}
        except (OverflowError, ValueError):
            headers = None
    logger.warning(
        f"All accounts quota-limited; returning 429 "
        f"(Retry-After: {headers['Retry-After'] if headers else 'unknown'})"
    )
    return _gateway_error(build_client_error, 429, message, headers=headers)


def _build_kiro_url(auth_manager: Any) -> str:
    """
    Build the Kiro GenerateAssistantResponse URL for an account's auth manager.

    Delegates to :func:`kiro.config.get_kiro_generate_assistant_response_url` so
    every API surface uses the same configured request path.

    Args:
        auth_manager: The account's KiroAuthManager (provides ``api_host``).

    Returns:
        Fully-qualified endpoint URL.
    """
    return get_kiro_generate_assistant_response_url(auth_manager.api_host)


async def _read_error_text(response: httpx.Response) -> str:
    """
    Read an upstream error body defensively.

    Args:
        response: The non-200 upstream response.

    Returns:
        Decoded error text, or a placeholder if the body could not be read.
    """
    try:
        error_content = await response.aread()
    except (httpx.HTTPError, httpx.StreamError, RuntimeError):
        error_content = b"Unknown error"
    return error_content.decode("utf-8", errors="replace")


# Status reported when the upstream closes the connection mid-response. The
# gateway itself did not fail, so this is a Bad Gateway, not an Internal Server Error.
UPSTREAM_DISCONNECT_STATUS_CODE: int = 502


def _account_auth_message(account_id: Optional[str], error: AccountAuthError) -> str:
    """
    Build the client-facing message for an account whose credentials failed.

    Args:
        account_id: The account that failed, or None in single-account mode.
        error: The authentication failure (its message carries no secrets).

    Returns:
        A message telling the operator which credentials to renew.
    """
    subject = f"Kiro account {account_id}" if account_id else "The Kiro account"
    return f"{subject} could not authenticate: {error}"


def _stream_error_status(error: Optional[Exception]) -> int:
    """
    Choose the status logged for a failed streaming response.

    Args:
        error: The exception that ended the stream, or None.

    Returns:
        502 for an upstream mid-response disconnect, otherwise 500.
    """
    if isinstance(error, UpstreamStreamError):
        return UPSTREAM_DISCONNECT_STATUS_CODE
    return 500


def _upstream_disconnect_response(
    *,
    endpoint: str,
    error: UpstreamStreamError,
    build_client_error: Optional[ClientErrorBuilder],
) -> Any:
    """
    Build the client response for an upstream disconnect in a non-streaming request.

    Args:
        endpoint: Endpoint label for logging.
        error: The upstream disconnect, after the collector's own retry.
        build_client_error: Endpoint-specific error body builder, or None.

    Returns:
        A 502 JSONResponse (Anthropic).

    Raises:
        HTTPException: 502 when build_client_error is None (OpenAI).
    """
    message = str(error) or "Upstream closed the connection before the response was complete."
    logger.error(f"HTTP {UPSTREAM_DISCONNECT_STATUS_CODE} - POST {endpoint} - {message[:100]}")
    if debug_logger:
        debug_logger.flush_on_error(UPSTREAM_DISCONNECT_STATUS_CODE, message)
    return _gateway_error(build_client_error, UPSTREAM_DISCONNECT_STATUS_CODE, message)


async def _pump_stream(
    source: AsyncGenerator[str, None], queue: "asyncio.Queue[str]"
) -> None:
    """
    Move every chunk of ``source`` into ``queue`` (producer side of the keepalive wrapper).

    Runs as a single task for the whole stream, so the API generator always
    executes in one task and one context. An exception raised by ``source`` ends
    this task and is re-raised by the consumer when it reads the task result.

    Args:
        source: The API-specific SSE generator.
        queue: Bounded queue the consumer reads from (keeps backpressure).
    """
    try:
        async for chunk in source:
            await queue.put(chunk)
    finally:
        # Cancelled while waiting on the queue: the generator is still suspended
        # and must be finalized here so its own cleanup (response close) runs.
        await source.aclose()


async def _iter_with_keepalive(
    source: AsyncGenerator[str, None],
    interval: float,
    keepalive: StreamKeepalive,
) -> AsyncGenerator[str, None]:
    """
    Yield ``source`` chunks, inserting a keepalive frame after ``interval`` idle seconds.

    Kiro can keep streaming for minutes without the gateway forwarding anything,
    e.g. while it sends a large tool-call argument that is buffered until the call
    is complete. Without output, clients with a stream idle timeout abort.

    Args:
        source: The API-specific SSE generator.
        interval: Idle seconds before a keepalive; ``<= 0`` passes chunks through.
        keepalive: The endpoint's keepalive frame.

    Yields:
        Source chunks and keepalive frames.

    Raises:
        Exception: Whatever ``source`` raised, unchanged.
    """
    if interval <= 0:
        try:
            async for chunk in source:
                yield chunk
        finally:
            await source.aclose()
        return

    queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=1)
    producer = asyncio.ensure_future(_pump_stream(source, queue))
    getter: Optional["asyncio.Future[str]"] = None
    started = False
    try:
        while True:
            if getter is None:
                getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait(
                {getter, producer}, timeout=interval, return_when=asyncio.FIRST_COMPLETED
            )
            if getter in done:
                chunk = getter.result()
                getter = None
                started = True
                yield chunk
                continue
            if producer in done:
                # The producer's final put completed, so any remaining chunk is
                # already queued. Stop the getter without losing it, drain, then
                # surface the producer's outcome (re-raises its exception).
                getter.cancel()
                try:
                    await getter
                except asyncio.CancelledError:
                    pass
                else:
                    queue.put_nowait(getter.result())
                getter = None
                while not queue.empty():
                    yield queue.get_nowait()
                producer.result()
                return
            if started or not keepalive.after_first_chunk:
                logger.debug(f"Stream idle for {interval:g}s; sending keepalive")
                yield keepalive.chunk
    finally:
        pending = [task for task in (getter, producer) if task is not None and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            # The host task may itself be cancelled (client disconnect); shield so
            # the generator cleanup actually runs, but never wait unboundedly.
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(STREAM_CLEANUP_TIMEOUT_SECONDS):
                    await asyncio.gather(*pending, return_exceptions=True)


def _make_stream_wrapper(
    *,
    endpoint: str,
    http_client: KiroHttpClient,
    stream_source: AsyncGenerator[str, None],
    stream_error_chunk: Optional[StreamErrorChunk] = None,
    stream_keepalive: StreamKeepalive = SSE_COMMENT_KEEPALIVE,
) -> Callable[[], AsyncGenerator[str, None]]:
    """
    Wrap a client-facing SSE generator with the shared lifecycle handling.

    The wrapper is responsible for the concerns that are identical across every
    streaming endpoint: keepalive frames while nothing is forwarded, recognising
    client disconnects (GeneratorExit when the server closes the generator,
    CancelledError when it cancels the response task), emitting a terminal frame
    (``data: [DONE]`` by default) on error so clients do not hang, always closing
    the per-request HTTP client, recording the outcome, writing the access log
    line, and flushing or discarding debug buffers.

    Args:
        endpoint: Endpoint label for log lines (e.g. ``/v1/responses``).
        http_client: The per-request Kiro HTTP client to close when done.
        stream_source: The already-constructed API-specific SSE generator.
        stream_error_chunk: Builds the terminal SSE text from the failure;
            ``None`` emits ``data: [DONE]``.
        stream_keepalive: Frame sent after ``STREAMING_KEEPALIVE_INTERVAL`` idle
            seconds (default: an SSE comment).

    Returns:
        A zero-argument async generator function suitable for StreamingResponse.
    """

    async def stream_wrapper() -> AsyncGenerator[str, None]:
        streaming_error: Optional[Exception] = None
        client_disconnected = False
        chunks = _iter_with_keepalive(
            stream_source, kiro_config.STREAMING_KEEPALIVE_INTERVAL, stream_keepalive
        )
        try:
            async for chunk in chunks:
                yield chunk
        except GeneratorExit:
            # Client disconnected - normal, not an error.
            client_disconnected = True
            logger.debug(f"Client disconnected during streaming (GeneratorExit, {endpoint})")
        except asyncio.CancelledError:
            # Starlette cancels the response task when the client disconnects
            # (ASGI spec < 2.4, as served by uvicorn). Record it, then let the
            # cancellation propagate.
            client_disconnected = True
            logger.debug(f"Client disconnected during streaming (cancelled, {endpoint})")
            raise
        except (
            httpx.HTTPError, HTTPException, ValueError, RuntimeError, UpstreamStreamError
        ) as e:
            # UpstreamStreamError (upstream closed mid-response) subclasses
            # Exception directly, so it must be listed explicitly.
            streaming_error = e
            # The response has already started, so the terminal frame is the only
            # way to report the failure. The error is not re-raised: an exception
            # escaping the ASGI app after the response started makes the server
            # drop the connection without the final chunk, and the client then
            # sees a truncated body instead of this frame. The request is
            # recorded as an error here because the middleware no longer sees it.
            enrich_current_metrics(outcome=OUTCOME_ERROR)
            try:
                if stream_error_chunk is None:
                    yield "data: [DONE]\n\n"
                else:
                    yield stream_error_chunk(e)
            except (GeneratorExit, RuntimeError):
                pass
        finally:
            # Shielded: after a disconnect the task is cancelled, and an unshielded
            # await would abort the cleanup and leak the per-request client.
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(STREAM_CLEANUP_TIMEOUT_SECONDS):
                    await chunks.aclose()
                    await http_client.close()
            error_status = _stream_error_status(streaming_error)
            if streaming_error:
                error_type = type(streaming_error).__name__
                error_msg = str(streaming_error) if str(streaming_error) else "(empty message)"
                logger.error(
                    f"HTTP {error_status} - POST {endpoint} (streaming) - [{error_type}] {error_msg[:100]}"
                )
            elif client_disconnected:
                enrich_current_metrics(outcome=OUTCOME_CLIENT_DISCONNECTED)
                logger.info(f"HTTP 200 - POST {endpoint} (streaming) - client disconnected")
            else:
                logger.info(f"HTTP 200 - POST {endpoint} (streaming) - completed")
            if debug_logger:
                if streaming_error:
                    debug_logger.flush_on_error(error_status, str(streaming_error))
                else:
                    debug_logger.discard_buffers()

    return stream_wrapper


async def _wait_for_client_disconnect(receive: Receive) -> None:
    """
    Return once the ASGI server reports that the client disconnected.

    Only valid after the request body has been read: from then on the server
    sends nothing but ``http.disconnect``.

    Args:
        receive: The request's ASGI receive callable.
    """
    while True:
        message: Message = await receive()
        if message.get("type") == "http.disconnect":
            return


async def _collect_unless_client_disconnects(
    collect: Awaitable[Any], receive: Optional[Receive]
) -> Any:
    """
    Await a non-streaming collection, cancelling it if the client disconnects.

    A non-streaming response is only written after the whole upstream response
    has been collected, which can take many minutes. When the client gives up
    first (e.g. its own request timeout), finishing the upstream generation only
    burns credits for an answer nobody receives.

    Args:
        collect: The collection coroutine.
        receive: The request's ASGI receive callable, or None to skip watching.

    Returns:
        The collection result.

    Raises:
        ClientDisconnectedError: The client disconnected; the collection was cancelled.
    """
    if receive is None:
        return await collect

    collect_task = asyncio.ensure_future(collect)
    watch_task = asyncio.ensure_future(_wait_for_client_disconnect(receive))
    try:
        done, _ = await asyncio.wait(
            {collect_task, watch_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if collect_task in done:
            return collect_task.result()
        if watch_task.exception() is not None:
            # The watcher itself failed (unexpected receive error): stop watching,
            # but keep serving the request.
            logger.debug(f"Client disconnect watcher stopped: {watch_task.exception()!r}")
            return await collect_task
        raise ClientDisconnectedError("Client disconnected before the response was complete.")
    finally:
        pending = [task for task in (collect_task, watch_task) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(STREAM_CLEANUP_TIMEOUT_SECONDS):
                    await asyncio.gather(*pending, return_exceptions=True)


async def _dispatch_success(
    *,
    endpoint: str,
    stream: bool,
    http_client: KiroHttpClient,
    response: httpx.Response,
    make_retry_request: Callable[[], Awaitable[httpx.Response]],
    auth_manager: Any,
    model_cache: Any,
    make_stream: StreamFactory,
    collect_response: ResponseCollector,
    stream_error_chunk: Optional[StreamErrorChunk] = None,
    stream_headers: Optional[Dict[str, str]] = None,
    web_search: Optional[WebSearchSession] = None,
    stream_keepalive: StreamKeepalive = SSE_COMMENT_KEEPALIVE,
    receive: Optional[Receive] = None,
) -> Any:
    """
    Turn a successful (HTTP 200) Kiro response into a client response.

    Streaming returns a StreamingResponse wrapping the API-specific SSE
    generator; non-streaming collects the full response (with mid-stream retry)
    and returns a JSONResponse. The per-request HTTP client is closed by the
    stream wrapper (streaming) or inline (non-streaming).

    Args:
        endpoint: Endpoint label for logging.
        stream: Whether the client requested streaming.
        http_client: The per-request Kiro HTTP client.
        response: The already-validated HTTP 200 upstream response.
        make_retry_request: Factory that re-issues the upstream POST for retries.
        auth_manager: Account auth manager (passed through to callbacks).
        model_cache: Account model cache (passed through to callbacks).
        make_stream: API-specific SSE stream factory.
        collect_response: API-specific single-response collector.
        stream_error_chunk: Terminal SSE text builder for mid-stream failures.
        stream_headers: Extra headers for the StreamingResponse.
        web_search: Gateway web_search session when the tool was injected; passed
            to the stream factory and collector so they continue the response
            after a search.
        stream_keepalive: Keepalive frame for streaming responses.
        receive: The request's ASGI receive callable. For non-streaming
            requests it is watched for a client disconnect, which cancels the
            upstream collection; ``None`` disables the watch.

    Returns:
        A StreamingResponse (streaming), a JSONResponse (non-streaming), or an
        empty 499 Response when the client disconnected before the
        non-streaming response was ready.
    """
    if stream:
        stream_source = make_stream(
            http_client=http_client,
            initial_response=response,
            make_retry_request=make_retry_request,
            auth_manager=auth_manager,
            model_cache=model_cache,
            web_search=web_search,
        )
        wrapper = _make_stream_wrapper(
            endpoint=endpoint,
            http_client=http_client,
            stream_source=stream_source,
            stream_error_chunk=stream_error_chunk,
            stream_keepalive=stream_keepalive,
        )
        return _ClosingStreamingResponse(
            wrapper(), media_type="text/event-stream", headers=stream_headers
        )

    # Non-streaming: collect the whole response. A mid-response disconnect
    # (UpstreamStreamError) is safe to retry here because no bytes have reached
    # the client yet - the JSONResponse below is only built after full collection.
    try:
        client_body = await _collect_unless_client_disconnects(
            collect_nonstreaming_with_retry(
                initial_response=response,
                make_request=make_retry_request,
                collect=lambda _resp: collect_response(
                    http_client=http_client,
                    response=_resp,
                    auth_manager=auth_manager,
                    model_cache=model_cache,
                    web_search=web_search,
                ),
            ),
            receive,
        )
    except ClientDisconnectedError:
        await http_client.close()
        enrich_current_metrics(outcome=OUTCOME_CLIENT_DISCONNECTED)
        logger.info(
            f"HTTP {CLIENT_CLOSED_REQUEST_STATUS_CODE} - POST {endpoint} (non-streaming) - "
            f"client disconnected; upstream request cancelled"
        )
        if debug_logger:
            debug_logger.discard_buffers()
        return Response(status_code=CLIENT_CLOSED_REQUEST_STATUS_CODE)
    await http_client.close()
    logger.info(f"HTTP 200 - POST {endpoint} (non-streaming) - completed")
    if debug_logger:
        debug_logger.discard_buffers()
    return JSONResponse(content=client_body)


async def execute_kiro_request(
    *,
    request: Request,
    model: str,
    stream: bool,
    endpoint: str,
    build_payload: PayloadBuilder,
    make_stream: StreamFactory,
    collect_response: ResponseCollector,
    build_error_response: ErrorResponseBuilder,
    build_client_error: Optional[ClientErrorBuilder] = None,
    stream_error_chunk: Optional[StreamErrorChunk] = None,
    stream_keepalive: StreamKeepalive = SSE_COMMENT_KEEPALIVE,
    stream_headers: Optional[Dict[str, str]] = None,
    session_key: Optional[str] = None,
) -> Any:
    """
    Execute a Kiro generateAssistantResponse call with full failover + error handling.

    This is the shared engine behind ``/v1/chat/completions``,
    ``/v1/responses`` and ``/v1/messages``. It reproduces the Account-System failover loop and the
    legacy single-account path exactly, delegating only the three
    endpoint-specific concerns (payload build, SSE formatting, response
    collection) plus error-body shaping to the injected callables.

    Args:
        request: FastAPI request (for ``app.state`` — account manager, http client).
        model: Resolved client model name (used for account selection + limits).
        stream: Whether the client requested a streaming response.
        endpoint: Endpoint label used in every log line (e.g. ``/v1/responses``).
        build_payload: ``(conversation_id, profile_arn) -> kiro_payload``. Raising
            ``ValueError`` maps to HTTP 400.
        make_stream: API-specific SSE stream factory (owns first-token-retry).
        collect_response: API-specific single-response collector (wrapped in
            mid-stream retry by this executor).
        build_error_response: ``(error_info, status, context_limit) -> (status, body)``
            producing the endpoint-specific error payload for the client.
        build_client_error: ``(status, message) -> body`` for gateway-generated
            errors (bad payload, no account, internal error, all accounts
            failed). ``None`` raises ``HTTPException`` instead.
        stream_error_chunk: ``exception -> SSE text`` emitted when a stream
            fails mid-way. ``None`` emits ``data: [DONE]``.
        stream_keepalive: Frame sent while a stream has nothing to forward
            (default: an SSE comment; Anthropic uses ``event: ping``).
        stream_headers: Extra headers for streaming responses.
        session_key: Conversation key for balanced account scheduling
            (``account_scheduling.derive_session_key``); ignored in legacy mode.

    Returns:
        A FastAPI ``StreamingResponse`` or ``JSONResponse``.

    Raises:
        HTTPException: For non-network upstream HTTP exceptions, and, when
            ``build_client_error`` is ``None``, for 400 (bad request shape),
            availability failures and internal errors.
    """
    rejected = admit_member_request(
        model=model, stream=stream, endpoint=endpoint, build_client_error=build_client_error
    )
    if rejected is not None:
        return rejected

    if request.app.state.account_system:
        return await _execute_with_account_system(
            request=request,
            model=model,
            stream=stream,
            endpoint=endpoint,
            build_payload=build_payload,
            make_stream=make_stream,
            collect_response=collect_response,
            build_error_response=build_error_response,
            build_client_error=build_client_error,
            stream_error_chunk=stream_error_chunk,
            stream_keepalive=stream_keepalive,
            stream_headers=stream_headers,
            session_key=session_key,
        )
    return await _execute_legacy(
        request=request,
        model=model,
        stream=stream,
        endpoint=endpoint,
        build_payload=build_payload,
        make_stream=make_stream,
        collect_response=collect_response,
        build_error_response=build_error_response,
        build_client_error=build_client_error,
        stream_error_chunk=stream_error_chunk,
        stream_keepalive=stream_keepalive,
        stream_headers=stream_headers,
    )


async def _execute_with_account_system(
    *,
    request: Request,
    model: str,
    stream: bool,
    endpoint: str,
    build_payload: PayloadBuilder,
    make_stream: StreamFactory,
    collect_response: ResponseCollector,
    build_error_response: ErrorResponseBuilder,
    build_client_error: Optional[ClientErrorBuilder] = None,
    stream_error_chunk: Optional[StreamErrorChunk] = None,
    stream_keepalive: StreamKeepalive = SSE_COMMENT_KEEPALIVE,
    stream_headers: Optional[Dict[str, str]] = None,
    session_key: Optional[str] = None,
) -> Any:
    """
    Account-System failover path: try each available account until one succeeds.

    See ``execute_kiro_request`` for argument semantics. This mirrors the
    original ``chat_completions`` failover loop verbatim, including error
    classification (FATAL vs RECOVERABLE), Circuit Breaker success/failure
    reporting, and single-vs-multi-account terminal behaviour.
    """
    from kiro.account_errors import classify_error, ErrorType

    account_manager = request.app.state.account_manager
    all_accounts = list(account_manager._accounts.keys())
    if not all_accounts:
        # Platform on (decision 9): the pool may start empty
        logger.warning(f"No Kiro accounts are in the pool; returning 503 for {endpoint}")
        return _gateway_error(build_client_error, 503, EMPTY_POOL_MESSAGE)
    max_attempts = len(all_accounts) * 2  # Full circle with margin

    last_error_message: Optional[str] = None
    last_error_status: Optional[int] = None
    tried_accounts = set()
    started_at = _monotonic_now()

    for attempt in range(max_attempts):
        if attempt > 0:
            elapsed = _monotonic_now() - started_at
            if elapsed >= ACCOUNT_FAILOVER_MAX_SECONDS:
                logger.warning(
                    f"Account failover deadline reached after {elapsed:.1f}s "
                    f"({len(tried_accounts)} account(s) tried, "
                    f"limit {ACCOUNT_FAILOVER_MAX_SECONDS}s)"
                )
                break

        account = await account_manager.get_next_account(
            model, exclude_accounts=tried_accounts, session_key=session_key
        )

        if account is None:
            # All accounts unavailable in this loop.
            if len(all_accounts) == 1:
                return _gateway_error(
                    build_client_error,
                    last_error_status or 503,
                    last_error_message or "Account unavailable",
                )
            if account_manager.has_quota_limited_accounts():
                return _pool_unavailable_error(account_manager, build_client_error)
            detail = "No available accounts for this model."
            if last_error_message:
                detail += f" Error from last account: {last_error_message}"
            return _gateway_error(build_client_error, 503, detail)

        tried_accounts.add(account.id)
        auth_manager = account.auth_manager
        # Credits metered from this attempt's responses count against this account
        # and the member's request ticket
        bind_credit_sink(functools.partial(_record_account_credits, account_manager, account.id))
        model_cache = account.model_cache

        conversation_id = generate_conversation_id()
        profile_arn_for_payload = auth_manager.profile_arn or PROFILE_ARN or ""

        try:
            kiro_payload = build_payload(conversation_id, profile_arn_for_payload)
        except ValueError as e:
            return _gateway_error(build_client_error, 400, str(e), invalid_request=True)

        web_search_injected = kiro_config.WEB_SEARCH_ENABLED and inject_web_search_tool(kiro_payload)
        _log_kiro_payload(kiro_payload)

        url = _build_kiro_url(auth_manager)
        logger.debug(f"Kiro API URL: {url} (account: {account.id})")

        if stream:
            http_client = KiroHttpClient(auth_manager, shared_client=None)
        else:
            http_client = KiroHttpClient(
                auth_manager, shared_client=request.app.state.http_client
            )

        make_retry_request = functools.partial(
            http_client.request_with_retry, "POST", url, kiro_payload, stream=True
        )
        web_search = _make_web_search_session(
            web_search_injected, kiro_payload, http_client, url, auth_manager
        )
        bind_refusal_fallback(_make_refusal_fallback_session(kiro_payload, http_client, url))

        try:
            response = await http_client.request_with_retry(
                "POST", url, kiro_payload, stream=True
            )

            if response.status_code == 200:
                await account_manager.report_success(account.id, model, session_key=session_key)
                return await _dispatch_success(
                    endpoint=endpoint,
                    stream=stream,
                    http_client=http_client,
                    response=response,
                    make_retry_request=make_retry_request,
                    auth_manager=auth_manager,
                    model_cache=model_cache,
                    make_stream=make_stream,
                    collect_response=collect_response,
                    stream_error_chunk=stream_error_chunk,
                    stream_keepalive=stream_keepalive,
                    receive=request.receive,
                    stream_headers=stream_headers,
                    web_search=web_search,
                )

            # Non-200: classify and decide failover vs. return.
            error_text = await _read_error_text(response)
            await http_client.close()

            error_info = parse_upstream_error(
                response.status_code, response.headers, error_text
            )
            error_reason = error_info.reason
            last_error_message = error_info.user_message
            last_error_status = response.status_code
            logger.debug(
                f"Original Kiro error: {error_info.original_message} "
                f"(reason: {error_info.reason})"
            )

            error_type = classify_error(
                response.status_code,
                error_reason,
                is_quota_exceeded=error_info.is_quota_exceeded,
            )

            if error_type == ErrorType.FATAL:
                await account_manager.report_failure(
                    account.id,
                    model,
                    error_type,
                    response.status_code,
                    error_reason,
                    is_quota_exceeded=error_info.is_quota_exceeded,
                )
                return _upstream_error_response(
                    error_info=error_info,
                    status_code=response.status_code,
                    endpoint=endpoint,
                    context_limit=account_manager.get_model_max_input_tokens(model),
                    build_error_response=build_error_response,
                )

            # RECOVERABLE - try next account.
            await account_manager.report_failure(
                account.id,
                model,
                error_type,
                response.status_code,
                error_reason,
                is_quota_exceeded=error_info.is_quota_exceeded,
            )
            if len(all_accounts) == 1:
                if error_info.is_quota_exceeded:
                    # Nothing to fail over to: forward the upstream error in the
                    # same shape the FATAL branch uses, as before quota became
                    # RECOVERABLE.
                    return _upstream_error_response(
                        error_info=error_info,
                        status_code=response.status_code,
                        endpoint=endpoint,
                        context_limit=account_manager.get_model_max_input_tokens(model),
                        build_error_response=build_error_response,
                    )
                break
            if error_info.is_quota_exceeded:
                await account_manager.handle_quota_exceeded(account.id)
            continue

        except AccountAuthError as e:
            # The account's credentials cannot produce a token (e.g. revoked
            # refresh token). That is an account failure: penalize it in the
            # Circuit Breaker and try the next account.
            await http_client.close()
            account_manager.notify_auth_failure(account.id, e.error_code)
            await account_manager.report_failure(
                account.id,
                model,
                ErrorType.RECOVERABLE,
                ACCOUNT_AUTH_FAILURE_STATUS,
                ACCOUNT_AUTH_FAILURE_REASON,
            )
            last_error_message = _account_auth_message(account.id, e)
            last_error_status = ACCOUNT_AUTH_FAILURE_CLIENT_STATUS
            logger.error(f"Account {account.id} cannot authenticate: {e}")
            if len(all_accounts) == 1:
                break
            logger.warning(f"Authentication failed on account {account.id}, trying next account")
            continue
        except HTTPException as e:
            await http_client.close()
            if e.status_code in (502, 504):
                await account_manager.report_failure(
                    account.id, model, ErrorType.RECOVERABLE, e.status_code, None
                )
                last_error_message = str(e.detail)
                last_error_status = e.status_code
                if len(all_accounts) == 1:
                    break
                logger.warning(f"Network error on account {account.id}, trying next account")
                continue
            logger.error(f"HTTP {e.status_code} - POST {endpoint} - {e.detail}")
            if debug_logger:
                debug_logger.flush_on_error(e.status_code, str(e.detail))
            raise
        except UpstreamStreamError as e:
            await http_client.close()
            return _upstream_disconnect_response(
                endpoint=endpoint, error=e, build_client_error=build_client_error
            )
        except Exception as e:
            await http_client.close()
            logger.error(f"Internal error: {e}", exc_info=True)
            logger.error(f"HTTP 500 - POST {endpoint} - {str(e)[:100]}")
            if debug_logger:
                debug_logger.flush_on_error(500, str(e))
            return _gateway_error(
                build_client_error, 500, f"Internal Server Error: {str(e)}"
            )

    # All attempts exhausted.
    if len(all_accounts) == 1:
        return _gateway_error(build_client_error, last_error_status, last_error_message)
    detail = "All accounts failed after full circle."
    if last_error_message:
        detail += f" Error from last account: {last_error_message}"
    return _gateway_error(build_client_error, 503, detail)


async def _execute_legacy(
    *,
    request: Request,
    model: str,
    stream: bool,
    endpoint: str,
    build_payload: PayloadBuilder,
    make_stream: StreamFactory,
    collect_response: ResponseCollector,
    build_error_response: ErrorResponseBuilder,
    build_client_error: Optional[ClientErrorBuilder] = None,
    stream_error_chunk: Optional[StreamErrorChunk] = None,
    stream_keepalive: StreamKeepalive = SSE_COMMENT_KEEPALIVE,
    stream_headers: Optional[Dict[str, str]] = None,
) -> Any:
    """
    Legacy single-account path (Account System disabled): no failover.

    See ``execute_kiro_request`` for argument semantics. Mirrors the original
    ``chat_completions`` legacy branch, including error shaping and debug-log
    flushing.
    """
    account = request.app.state.account_manager.get_first_account()
    if not account.auth_manager:
        logger.error("No initialized accounts available (legacy mode)")
        return _gateway_error(build_client_error, 503, "No initialized accounts available")

    auth_manager = account.auth_manager
    model_cache = account.model_cache
    # No account pool here: metered credits only reach the member's request ticket
    bind_credit_sink(functools.partial(record_ticket_credits, None))

    conversation_id = generate_conversation_id()
    profile_arn_for_payload = auth_manager.profile_arn or PROFILE_ARN or ""

    try:
        kiro_payload = build_payload(conversation_id, profile_arn_for_payload)
    except ValueError as e:
        return _gateway_error(build_client_error, 400, str(e), invalid_request=True)

    web_search_injected = kiro_config.WEB_SEARCH_ENABLED and inject_web_search_tool(kiro_payload)
    _log_kiro_payload(kiro_payload)

    url = _build_kiro_url(auth_manager)
    logger.debug(f"Kiro API URL: {url}")

    if stream:
        http_client = KiroHttpClient(auth_manager, shared_client=None)
    else:
        http_client = KiroHttpClient(
            auth_manager, shared_client=request.app.state.http_client
        )

    make_retry_request = functools.partial(
        http_client.request_with_retry, "POST", url, kiro_payload, stream=True
    )
    web_search = _make_web_search_session(
        web_search_injected, kiro_payload, http_client, url, auth_manager
    )
    bind_refusal_fallback(_make_refusal_fallback_session(kiro_payload, http_client, url))

    try:
        response = await http_client.request_with_retry(
            "POST", url, kiro_payload, stream=True
        )

        if response.status_code != 200:
            error_text = await _read_error_text(response)
            await http_client.close()

            error_info = parse_upstream_error(
                response.status_code, response.headers, error_text
            )
            error_message = error_info.user_message
            logger.debug(
                f"Original Kiro error: {error_info.original_message} "
                f"(reason: {error_info.reason})"
            )
            logger.warning(
                f"HTTP {response.status_code} - POST {endpoint} - {error_message[:100]}"
            )
            if debug_logger:
                debug_logger.flush_on_error(response.status_code, error_message)

            context_limit = request.app.state.account_manager.get_model_max_input_tokens(model)
            overflow_status, error_body = build_error_response(
                error_info, response.status_code, context_limit
            )
            return JSONResponse(status_code=overflow_status, content=error_body)

        return await _dispatch_success(
            endpoint=endpoint,
            stream=stream,
            http_client=http_client,
            response=response,
            make_retry_request=make_retry_request,
            auth_manager=auth_manager,
            model_cache=model_cache,
            make_stream=make_stream,
            collect_response=collect_response,
            stream_error_chunk=stream_error_chunk,
            stream_keepalive=stream_keepalive,
            receive=request.receive,
            stream_headers=stream_headers,
            web_search=web_search,
        )

    except AccountAuthError as e:
        await http_client.close()
        message = _account_auth_message(None, e)
        logger.error(f"HTTP {ACCOUNT_AUTH_FAILURE_CLIENT_STATUS} - POST {endpoint} - {message}")
        if debug_logger:
            debug_logger.flush_on_error(ACCOUNT_AUTH_FAILURE_CLIENT_STATUS, message)
        return _gateway_error(build_client_error, ACCOUNT_AUTH_FAILURE_CLIENT_STATUS, message)
    except HTTPException as e:
        await http_client.close()
        if e.status_code in (502, 504):
            logger.warning("Network error (legacy mode, no failover available)")
        logger.error(f"HTTP {e.status_code} - POST {endpoint} - {e.detail}")
        if debug_logger:
            debug_logger.flush_on_error(e.status_code, str(e.detail))
        raise
    except UpstreamStreamError as e:
        await http_client.close()
        return _upstream_disconnect_response(
            endpoint=endpoint, error=e, build_client_error=build_client_error
        )
    except Exception as e:
        await http_client.close()
        logger.error(f"Internal error: {e}", exc_info=True)
        logger.error(f"HTTP 500 - POST {endpoint} - {str(e)[:100]}")
        if debug_logger:
            debug_logger.flush_on_error(500, str(e))
        return _gateway_error(
            build_client_error, 500, f"Internal Server Error: {str(e)}"
        )


def _make_web_search_session(
    injected: bool,
    kiro_payload: Dict[str, Any],
    http_client: KiroHttpClient,
    url: str,
    auth_manager: Any,
) -> Optional[WebSearchSession]:
    """
    Create the web_search continuation session for one upstream attempt.

    Args:
        injected: Whether the gateway web_search tool was added to the payload.
        kiro_payload: Payload sent for the initial request.
        http_client: Per-request Kiro HTTP client (continuations reuse it).
        url: Generation URL.
        auth_manager: Account auth manager (for MCP search calls).

    Returns:
        A WebSearchSession, or None when the tool was not injected.
    """
    if not injected:
        return None

    async def send_request(payload: Dict[str, Any]) -> httpx.Response:
        """POST a continuation payload through the same client and retry policy."""
        return await http_client.request_with_retry("POST", url, payload, stream=True)

    return WebSearchSession(
        payload=kiro_payload, send_request=send_request, auth_manager=auth_manager
    )


def _make_refusal_fallback_session(
    kiro_payload: Dict[str, Any],
    http_client: KiroHttpClient,
    url: str,
) -> Optional[RefusalFallbackSession]:
    """
    Create the refusal-fallback session for one upstream attempt.

    Fallback requests go through the same per-request client, URL and retry
    policy as the original request; only the model changes.

    Args:
        kiro_payload: Payload sent for the initial request.
        http_client: Per-request Kiro HTTP client.
        url: Generation URL.

    Returns:
        A RefusalFallbackSession, or None when ``REFUSAL_FALLBACK_MODELS`` is
        empty, the request's model is in no chain (or last in its chain), or
        the payload has no model to swap.
    """
    chains = parse_fallback_chains(kiro_config.REFUSAL_FALLBACK_MODELS_RAW)
    if not chains:
        return None
    state = kiro_payload.get("conversationState")
    current = state.get("currentMessage") if isinstance(state, dict) else None
    message = current.get("userInputMessage") if isinstance(current, dict) else None
    primary_model = message.get("modelId") if isinstance(message, dict) else None
    if not isinstance(primary_model, str) or not primary_model:
        logger.warning("Refusal fallback disabled for this request: payload has no modelId")
        return None
    chain = fallback_models_for(primary_model, chains)
    if not chain:
        return None

    async def request_with_model(model_id: str) -> httpx.Response:
        """POST the original payload with another model through the same client."""
        return await http_client.request_with_retry(
            "POST", url, replace_model_id(kiro_payload, model_id), stream=True
        )

    session = RefusalFallbackSession(
        primary_model=primary_model, chain=chain, request_with_model=request_with_model
    )
    if not session.chain:
        return None
    return session


def _log_kiro_payload(kiro_payload: Dict[str, Any]) -> None:
    """
    Log the outgoing Kiro payload to the debug logger (best-effort).

    Args:
        kiro_payload: The assembled Kiro request payload.
    """
    try:
        kiro_request_body = json.dumps(
            kiro_payload, ensure_ascii=False, indent=2
        ).encode("utf-8")
        if debug_logger:
            debug_logger.log_kiro_request_body(kiro_request_body)
    except (TypeError, ValueError) as e:
        logger.warning(f"Failed to log Kiro request: {e}")
