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
Core streaming logic for parsing Kiro API responses.

This module contains shared logic used by both OpenAI and Anthropic streaming:
- KiroEvent dataclass for unified events
- Kiro SSE stream parsing
- Full response collection
- First token timeout handling

The core layer provides a unified interface that API-specific formatters use
to convert Kiro events to their respective SSE formats.
"""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncGenerator, Callable, Awaitable, Dict, List, Optional, Tuple

import httpx
from loguru import logger

from kiro.account_scheduling import record_credits
from kiro.parsers import AwsEventStreamParser, parse_bracket_tool_calls, deduplicate_tool_calls
from kiro.network_errors import classify_network_error
from kiro.observability import add_credits, mark_first_token, note_retry
from kiro.config import (
    FIRST_TOKEN_TIMEOUT,
    FIRST_TOKEN_MAX_RETRIES,
    NONSTREAM_INTERRUPT_MAX_ATTEMPTS,
    FAKE_REASONING_ENABLED,
    FAKE_REASONING_HANDLING,
)
from kiro.thinking_parser import ThinkingParser
from kiro.upstream_diagnostics import (
    StreamActivity,
    StreamInterruption,
    describe_interruption,
    open_tool_call,
)

if TYPE_CHECKING:
    from kiro.cache import ModelInfoCache

# Import debug_logger for logging
try:
    from kiro.debug_logger import debug_logger
except ImportError:
    debug_logger = None


# ==================================================================================================
# Data Classes
# ==================================================================================================

@dataclass
class KiroEvent:
    """
    Unified event from Kiro API stream.
    
    This format is API-agnostic and can be converted to both OpenAI and Anthropic formats.
    
    Attributes:
        type: Event type (content, thinking, tool_use, usage, context_usage, refusal, error)
        content: Text content (for content events)
        thinking_content: Thinking/reasoning content (for thinking events)
        tool_use: Tool use data (for tool_use events)
        usage: Usage/metering data (for usage events)
        context_usage_percentage: Context usage percentage (for context_usage events)
        refusal: Content-filter refusal metadata (for refusal events), e.g.
            ``{"category": "CYBER", "explanation": "..."}``
        web_search: Executed gateway web search (for ``web_search`` events), a
            ``kiro.web_search.WebSearchCall``. Emitted between continuation rounds.
        is_first_thinking_chunk: Whether this is the first thinking chunk
        is_last_thinking_chunk: Whether this is the last thinking chunk
        native: True for reasoning Kiro streamed itself (``reasoningContentEvent``),
            False for reasoning extracted from ``<thinking>`` tags (fake reasoning)
        signature: Kiro's reasoning signature (native thinking events only; the
            event then carries no text)
    """
    type: str
    content: Optional[str] = None
    thinking_content: Optional[str] = None
    tool_use: Optional[Dict[str, Any]] = None
    usage: Optional[Dict[str, Any]] = None
    context_usage_percentage: Optional[float] = None
    refusal: Optional[Dict[str, Any]] = None
    web_search: Optional[Any] = None
    is_first_thinking_chunk: bool = False
    is_last_thinking_chunk: bool = False
    native: bool = False
    signature: Optional[str] = None


@dataclass
class StreamResult:
    """
    Result of collecting a complete stream response.
    
    Attributes:
        content: Full text content
        thinking_content: Full thinking/reasoning content
        thinking_signature: Last reasoning signature Kiro sent, or None
        native_rounds: Kiro's native reasoning per web-search round, in order:
            ``{"round": <searches before it>, "text": ..., "signature": ... or None}``
        tool_calls: List of tool calls
        usage: Usage information
        context_usage_percentage: Context usage percentage from Kiro API
        refusal: Content-filter refusal metadata when the upstream blocked the
            conversation (``{"category": ..., "explanation": ...}``), else None.
        web_searches: Gateway web searches executed during the response, as
            ``(content_offset, WebSearchCall)`` pairs. ``content_offset`` is the
            length of ``content`` when the search ran, so collectors can place
            search blocks between the text written before and after it.
    """
    content: str = ""
    thinking_content: str = ""
    thinking_signature: Optional[str] = None
    native_rounds: List[Dict[str, Any]] = field(default_factory=list)
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    usage: Optional[Dict[str, Any]] = None
    context_usage_percentage: Optional[float] = None
    refusal: Optional[Dict[str, Any]] = None
    web_searches: List[Tuple[int, Any]] = field(default_factory=list)


class FirstTokenTimeoutError(Exception):
    """Exception raised when first token timeout occurs."""
    pass


class UpstreamStreamError(Exception):
    """
    Raised when the upstream Kiro stream fails mid-response.

    Wraps the original transport-level exception (preserved as ``__cause__``) but
    exposes a readable, client-safe message as its string representation, so that
    downstream handlers and API clients never receive an empty error message. This
    is primarily triggered by ``httpx.ReadError`` / ``httpx.RemoteProtocolError``
    when the upstream closes the connection before the response is complete - the
    classic empty-``str()`` case that previously surfaced as "(empty message)".

    Attributes:
        is_retryable: Whether the underlying failure is safe to retry. Non-streaming
            routes consult this flag to decide whether the request can be re-issued.
        interruption: What the gateway saw on the connection before it broke
            (silence, bytes, open tool call), or None when not measured.
    """

    def __init__(
        self,
        message: str,
        *,
        is_retryable: bool = True,
        interruption: Optional[StreamInterruption] = None,
    ) -> None:
        """
        Initialize the error.

        Args:
            message: Readable, client-safe description of the failure.
            is_retryable: Whether re-issuing the upstream request may succeed.
            interruption: Connection diagnostics behind ``message``, if measured.
        """
        super().__init__(message)
        self.is_retryable = is_retryable
        self.interruption = interruption


# ==================================================================================================
# Non-streaming recovery
# ==================================================================================================

async def collect_nonstreaming_with_retry(
    initial_response: httpx.Response,
    make_request: Callable[[], Awaitable[httpx.Response]],
    collect: Callable[[httpx.Response], Awaitable[Any]],
    max_attempts: int = NONSTREAM_INTERRUPT_MAX_ATTEMPTS,
) -> Any:
    """
    Collect a full non-streaming response, retrying the whole upstream request if the
    upstream interrupts the stream mid-response.

    Non-streaming responses are buffered and only serialized to the client after the
    upstream stream has been fully collected. A mid-response disconnect (surfaced as a
    retryable UpstreamStreamError by parse_kiro_stream) therefore leaves the client
    untouched, which makes it safe to re-issue the request from scratch and collect
    again. This recovery is NON-STREAMING ONLY: streaming responses forward bytes to
    the client as they arrive and cannot be transparently retried mid-flight, so the
    streaming code paths deliberately do not use this helper.

    The first attempt reuses ``initial_response`` (already obtained and status-checked
    by the caller). Each subsequent attempt calls ``make_request`` to issue a fresh
    upstream request. If a re-issued request does not return HTTP 200, the original
    interruption is surfaced so the caller's existing error handling renders a readable
    response rather than masking it with the retry's status body.

    The last upstream response is always closed before returning, including when the
    collection is cancelled (client disconnect), so the upstream generation stops.

    Args:
        initial_response: The already-obtained HTTP 200 response used for attempt 1.
        make_request: Coroutine factory that issues a fresh upstream request (typically
            ``KiroHttpClient.request_with_retry`` with ``stream=True``). Only invoked for
            retry attempts.
        collect: Coroutine that consumes a response stream and returns the aggregated
            client payload (e.g. ``collect_anthropic_response`` / ``collect_stream_response``).
        max_attempts: Maximum total attempts including the first (>= 1). When 1, no retry
            is performed and any UpstreamStreamError propagates immediately.

    Returns:
        The aggregated payload returned by ``collect``.

    Raises:
        UpstreamStreamError: If every attempt is interrupted mid-response, the error is
            not retryable, or a re-issued request does not return HTTP 200.
        Exception: Any other error raised by ``collect`` or ``make_request`` propagates
            unchanged, so genuine (non-transport) failures are never masked.
    """
    response = initial_response
    try:
        for attempt in range(1, max(1, max_attempts) + 1):
            try:
                return await collect(response)
            except UpstreamStreamError as error:
                if not error.is_retryable or attempt >= max_attempts:
                    raise
                logger.warning(
                    f"Upstream stream interrupted during non-streaming collection "
                    f"(attempt {attempt}/{max_attempts}); re-issuing request: {error}"
                )
                # Observability: count this upstream re-issue (no-op if disabled).
                note_retry()
                # Best-effort cleanup of the broken response before re-issuing. Closing
                # must never mask the interruption we are recovering from.
                try:
                    await response.aclose()
                except Exception as close_error:
                    logger.debug(f"Error closing interrupted response: {close_error}")

                response = await make_request()
                if response.status_code != 200:
                    # The retry attempt failed at the request level. Surface the original
                    # interruption (readable via UpstreamStreamError) instead of the retry's
                    # status body; the finally block releases the freshly opened response.
                    raise
    finally:
        # Always release the last upstream response. Non-streaming requests use the
        # pooled client, so an unclosed response would keep the upstream connection
        # (and Kiro's generation) running after a cancellation, e.g. when the client
        # disconnects. Closing an already consumed response is a no-op.
        try:
            await response.aclose()
        except Exception as close_error:
            logger.debug(f"Error closing upstream response: {close_error}")

    # Defensive: the loop always returns a payload or raises on its final attempt.
    raise UpstreamStreamError(
        "Upstream stream collection failed after all retry attempts.",
        is_retryable=False,
    )


# ==================================================================================================
# Kiro Stream Parsing
# ==================================================================================================

async def parse_kiro_stream(
    response: httpx.Response,
    first_token_timeout: float = FIRST_TOKEN_TIMEOUT,
    enable_thinking_parser: bool = True
) -> AsyncGenerator[KiroEvent, None]:
    """
    Parses Kiro SSE stream and yields unified events.
    
    This is the core parsing function that converts Kiro's AWS SSE format
    into unified KiroEvent objects that can be formatted for any API.
    
    Args:
        response: HTTP response with data stream
        first_token_timeout: First token wait timeout (seconds)
        enable_thinking_parser: Whether to enable thinking block parsing
    
    Yields:
        KiroEvent objects representing stream events
    
    Raises:
        FirstTokenTimeoutError: If first token not received within timeout
        UpstreamStreamError: If the connection breaks before the response is
            complete; the message carries the connection diagnostics.
    """
    parser = AwsEventStreamParser()
    first_token_received = False
    # Arrival times of upstream data, for the diagnosis if the connection breaks.
    activity = StreamActivity.for_response(response)
    
    # Initialize thinking parser if fake reasoning is enabled
    thinking_parser: Optional[ThinkingParser] = None
    if FAKE_REASONING_ENABLED and enable_thinking_parser:
        thinking_parser = ThinkingParser(handling_mode=FAKE_REASONING_HANDLING)
        logger.debug(f"Thinking parser initialized with mode: {FAKE_REASONING_HANDLING}")
    
    try:
        # Create iterator for reading bytes
        byte_iterator = response.aiter_bytes()
        
        # Wait for first chunk with timeout
        try:
            logger.debug(f"Waiting for first token (timeout={first_token_timeout}s)...")
            first_byte_chunk = await asyncio.wait_for(
                byte_iterator.__anext__(),
                timeout=first_token_timeout
            )
            activity.record_chunk(len(first_byte_chunk))
            logger.debug("First token received")
            # Observability: record time-to-first-token (idempotent, no-op if disabled).
            mark_first_token()
        except asyncio.TimeoutError:
            logger.warning(f"[FirstTokenTimeout] Model did not respond within {first_token_timeout}s")
            raise FirstTokenTimeoutError(f"No response within {first_token_timeout} seconds")
        except StopAsyncIteration:
            # Empty response - this is normal, just finish
            logger.debug("Empty response from Kiro API")
            return
        
        # Process first chunk
        if debug_logger:
            debug_logger.log_raw_chunk(first_byte_chunk)
        
        async for event in _process_chunk(parser, first_byte_chunk, thinking_parser):
            if event.type == "content" or event.type == "thinking":
                first_token_received = True
            yield event
        
        # Continue reading remaining chunks
        async for chunk in byte_iterator:
            activity.record_chunk(len(chunk))
            if debug_logger:
                debug_logger.log_raw_chunk(chunk)
            
            async for event in _process_chunk(parser, chunk, thinking_parser):
                yield event
        
        # Finalize thinking parser and yield any remaining content
        if thinking_parser:
            final_result = thinking_parser.finalize()
            
            if final_result.thinking_content:
                processed_thinking = thinking_parser.process_for_output(
                    final_result.thinking_content,
                    final_result.is_first_thinking_chunk,
                    final_result.is_last_thinking_chunk,
                )
                if processed_thinking:
                    yield KiroEvent(
                        type="thinking",
                        thinking_content=processed_thinking,
                        is_first_thinking_chunk=final_result.is_first_thinking_chunk,
                        is_last_thinking_chunk=final_result.is_last_thinking_chunk,
                    )
            
            if final_result.regular_content:
                yield KiroEvent(type="content", content=final_result.regular_content)
            
            if thinking_parser.found_thinking_block:
                logger.debug("Thinking block processing completed")
        
        # Check bracket-style tool calls in accumulated content
        all_tool_calls = parser.get_tool_calls()
        # Note: bracket tool calls are checked by the caller using full content
        
        # Yield tool calls if any
        for tc in all_tool_calls:
            yield KiroEvent(type="tool_use", tool_use=tc)
            
    except FirstTokenTimeoutError:
        raise
    except GeneratorExit:
        logger.debug("Client disconnected (GeneratorExit)")
        raise
    except httpx.RequestError as e:
        # Transport-level failure while reading the upstream stream. The most common
        # case is httpx.ReadError raised when the upstream closes the connection
        # mid-response, whose str() is empty and previously surfaced to clients and
        # logs as "(empty message)". Convert it into a typed UpstreamStreamError that
        # carries a readable, client-safe message; the original exception is kept as
        # __cause__ so the full chain remains visible via exc_info. The message also
        # says how long the connection was silent and which tool call was open, since
        # a long silent tool call is a common cause that a retry does not fix.
        error_info = classify_network_error(e)
        interruption = activity.interruption(open_tool_call(parser))
        message = describe_interruption(error_info.user_message, interruption)
        logger.error(
            f"Upstream stream interrupted: [{type(e).__name__}] {message}",
            exc_info=True
        )
        raise UpstreamStreamError(
            message, is_retryable=error_info.is_retryable, interruption=interruption
        ) from e
    except Exception as e:
        error_type = type(e).__name__
        error_msg = str(e) if str(e) else "(empty message)"
        logger.error(f"Error during stream parsing: [{error_type}] {error_msg}", exc_info=True)
        raise


async def _process_chunk(
    parser: AwsEventStreamParser,
    chunk: bytes,
    thinking_parser: Optional[ThinkingParser]
) -> AsyncGenerator[KiroEvent, None]:
    """
    Process a single chunk from Kiro stream.
    
    Args:
        parser: AWS event stream parser
        chunk: Raw bytes chunk
        thinking_parser: Optional thinking parser for fake reasoning
    
    Yields:
        KiroEvent objects
    """
    events = parser.feed(chunk)
    
    for event in events:
        if event["type"] == "content":
            content = event["data"]
            
            # Process through thinking parser if enabled
            if thinking_parser:
                parse_result = thinking_parser.feed(content)
                
                # Yield thinking content if any
                if parse_result.thinking_content:
                    processed_thinking = thinking_parser.process_for_output(
                        parse_result.thinking_content,
                        parse_result.is_first_thinking_chunk,
                        parse_result.is_last_thinking_chunk,
                    )
                    if processed_thinking:
                        yield KiroEvent(
                            type="thinking",
                            thinking_content=processed_thinking,
                            is_first_thinking_chunk=parse_result.is_first_thinking_chunk,
                            is_last_thinking_chunk=parse_result.is_last_thinking_chunk,
                        )
                
                # Yield regular content if any
                if parse_result.regular_content:
                    yield KiroEvent(type="content", content=parse_result.regular_content)
            else:
                # No thinking parser - pass through as-is
                yield KiroEvent(type="content", content=content)
        
        elif event["type"] == "usage":
            # Credits consumed by this response, for balanced account scheduling
            # and the per-request observability record
            record_credits(event["data"])
            add_credits(event["data"])
            yield KiroEvent(type="usage", usage=event["data"])
        
        elif event["type"] == "context_usage":
            yield KiroEvent(type="context_usage", context_usage_percentage=event["data"])

        elif event["type"] == "refusal":
            yield KiroEvent(type="refusal", refusal=event["data"])

        elif event["type"] == "reasoning":
            # Kiro's native reasoning is shown only as a separate reasoning field.
            # The other modes would put it into the answer text, where it has no
            # tags to pass through or strip, so it is dropped there.
            if FAKE_REASONING_HANDLING == "as_reasoning_content":
                yield KiroEvent(type="thinking", thinking_content=event["data"], native=True)

        elif event["type"] == "reasoning_signature":
            if FAKE_REASONING_HANDLING == "as_reasoning_content":
                yield KiroEvent(
                    type="thinking", thinking_content="", native=True, signature=event["data"]
                )


# ==================================================================================================
# Full Response Collection
# ==================================================================================================

async def collect_stream_to_result(
    response: httpx.Response,
    first_token_timeout: float = FIRST_TOKEN_TIMEOUT,
    enable_thinking_parser: bool = True,
    web_search: Optional[Any] = None,
) -> StreamResult:
    """
    Collects full response from Kiro stream.
    
    This function consumes the entire stream and returns a StreamResult
    with all accumulated data.
    
    Args:
        response: HTTP response with stream
        first_token_timeout: First token wait timeout
        enable_thinking_parser: Whether to enable thinking block parsing
        web_search: Optional ``kiro.web_search.WebSearchSession``. When set, the
            gateway web_search tool is executed server-side and the model's
            continuation is collected into the same result.
    
    Returns:
        StreamResult with full content, thinking, tool calls, and usage
    """
    # Imported lazily: kiro.web_search depends on this module.
    from kiro.web_search import iter_kiro_events

    result = StreamResult()
    full_content_for_bracket_tools = ""
    
    async for event in iter_kiro_events(
        response, web_search, first_token_timeout, enable_thinking_parser
    ):
        if event.type == "web_search" and event.web_search is not None:
            result.web_searches.append((len(result.content), event.web_search))
        elif event.type == "content" and event.content:
            result.content += event.content
            full_content_for_bracket_tools += event.content
        elif event.type == "thinking" and event.thinking_content:
            result.thinking_content += event.thinking_content
            # Native reasoning is not the answer: like streaming, bracket tool
            # calls are only taken from text the model wrote as output
            if not event.native:
                full_content_for_bracket_tools += event.thinking_content
            else:
                _add_native_round_text(result, event.thinking_content)
        elif event.type == "thinking" and event.signature:
            result.thinking_signature = event.signature
            if event.native:
                _set_native_round_signature(result, event.signature)
        elif event.type == "tool_use" and event.tool_use:
            result.tool_calls.append(event.tool_use)
        elif event.type == "usage" and event.usage:
            result.usage = event.usage
        elif event.type == "context_usage" and event.context_usage_percentage is not None:
            result.context_usage_percentage = event.context_usage_percentage
        elif event.type == "refusal" and event.refusal is not None:
            result.refusal = event.refusal
    
    # Check for bracket-style tool calls in full content
    bracket_tool_calls = parse_bracket_tool_calls(full_content_for_bracket_tools)
    if bracket_tool_calls:
        result.tool_calls = deduplicate_tool_calls(result.tool_calls + bracket_tool_calls)
    
    return result


def _add_native_round_text(result: StreamResult, text: str) -> None:
    """
    Append native reasoning text to the current web-search round.

    The round is the number of gateway web searches seen so far, so reasoning
    from a continuation response starts a new round.

    Args:
        result: Collection result being built.
        text: Reasoning text delta.
    """
    current = len(result.web_searches)
    if result.native_rounds and result.native_rounds[-1]["round"] == current:
        result.native_rounds[-1]["text"] += text
    else:
        result.native_rounds.append({"round": current, "text": text, "signature": None})


def _set_native_round_signature(result: StreamResult, signature: str) -> None:
    """
    Attach Kiro's signature to the current round's reasoning (last one wins).

    A signature with no reasoning text in the current round is not attached.

    Args:
        result: Collection result being built.
        signature: Reasoning signature.
    """
    if result.native_rounds and result.native_rounds[-1]["round"] == len(result.web_searches):
        result.native_rounds[-1]["signature"] = signature


# ==================================================================================================
# Content-Filter Refusal Formatting
# ==================================================================================================

# Fallback text shown to the client when Kiro blocks a conversation but provides no
# human-readable explanation of its own. Kept generic and actionable without leaking
# gateway internals.
DEFAULT_REFUSAL_MESSAGE: str = (
    "The upstream model declined to continue this conversation due to its content "
    "policy. Try starting a new conversation or rephrasing the request."
)


def format_refusal_message(refusal: Optional[Dict[str, Any]]) -> str:
    """
    Build the client-facing text for an upstream content-filter refusal.

    The gateway surfaces Kiro's own refusal verbatim when available so the user sees
    exactly why generation stopped, instead of a silent empty response. A generic
    fallback is used when the upstream omits an explanation. This is the single source
    of truth for refusal text across all API surfaces (OpenAI Chat, OpenAI Responses,
    Anthropic Messages).

    Args:
        refusal: Refusal metadata captured from the Kiro stream, typically
            ``{"category": "CYBER", "explanation": "..."}``. May be ``None`` or empty.

    Returns:
        A non-empty, human-readable message describing the refusal.
    """
    if isinstance(refusal, dict):
        explanation = refusal.get("explanation")
        if isinstance(explanation, str) and explanation.strip():
            return explanation.strip()
    return DEFAULT_REFUSAL_MESSAGE


# ==================================================================================================
# Token Counting Utilities
# ==================================================================================================

def calculate_tokens_from_context_usage(
    context_usage_percentage: Optional[float],
    completion_tokens: int,
    model_cache: "ModelInfoCache",
    model: str
) -> Tuple[int, int, str, str]:
    """
    Calculate token counts from Kiro's context usage percentage.
    
    Args:
        context_usage_percentage: Context usage percentage from Kiro API
        completion_tokens: Number of completion tokens (counted via tiktoken)
        model_cache: Model cache for getting max input tokens
        model: Model name
    
    Returns:
        Tuple of (prompt_tokens, total_tokens, prompt_source, total_source)
    """
    if context_usage_percentage is not None and context_usage_percentage > 0:
        max_input_tokens = model_cache.get_max_input_tokens(model)
        total_tokens = int((context_usage_percentage / 100) * max_input_tokens)
        prompt_tokens = max(0, total_tokens - completion_tokens)
        return prompt_tokens, total_tokens, "subtraction", "API Kiro"
    
    # Fallback: no context usage data
    return 0, completion_tokens, "unknown", "tiktoken"


# ==================================================================================================
# First Token Retry Logic
# ==================================================================================================

async def stream_with_first_token_retry(
    make_request: Callable[[], Awaitable[httpx.Response]],
    stream_processor: Callable[[httpx.Response], AsyncGenerator[str, None]],
    initial_response: Optional[httpx.Response] = None,
    max_retries: int = FIRST_TOKEN_MAX_RETRIES,
    first_token_timeout: float = FIRST_TOKEN_TIMEOUT,
    on_http_error: Optional[Callable[[int, str], Exception]] = None,
    on_all_retries_failed: Optional[Callable[[int, float], Exception]] = None,
) -> AsyncGenerator[str, None]:
    """
    Generic streaming with automatic retry on first token timeout.
    
    If model doesn't respond within first_token_timeout seconds,
    request is cancelled and a new one is made. Maximum max_retries attempts.
    
    This is seamless for user - they just see a delay,
    but eventually get a response (or error after all attempts).
    
    Args:
        make_request: Function to create new HTTP request (returns httpx.Response)
        stream_processor: Function that processes response and yields SSE strings.
                         Must use parse_kiro_stream internally for timeout handling.
        initial_response: Optional pre-validated response to use on first attempt.
                         If provided, make_request is only called on retries.
                         This allows reusing an already-opened HTTP 200 response.
        max_retries: Maximum number of attempts
        first_token_timeout: First token wait timeout (seconds)
        on_http_error: Optional callback to create exception for HTTP errors.
                      Receives (status_code, error_text), returns Exception.
                      If None, raises generic Exception.
        on_all_retries_failed: Optional callback to create exception when all retries fail.
                              Receives (max_retries, timeout), returns Exception.
                              If None, raises generic Exception.
    
    Yields:
        Strings in SSE format (format depends on stream_processor)
    
    Raises:
        Exception from on_http_error or on_all_retries_failed callbacks
    
    Example:
        >>> async def make_req():
        ...     return await http_client.request_with_retry("POST", url, payload, stream=True)
        >>> async def process(response):
        ...     async for chunk in stream_kiro_to_openai(response, ...):
        ...         yield chunk
        >>> # With initial response (reuse already-validated 200 response)
        >>> response = await make_req()
        >>> async for chunk in stream_with_first_token_retry(make_req, process, initial_response=response):
        ...     print(chunk)
    """
    last_error: Optional[Exception] = None
    
    for attempt in range(max_retries):
        response: Optional[httpx.Response] = None
        try:
            # Make request
            if attempt > 0:
                logger.warning(f"Retry attempt {attempt + 1}/{max_retries} after first token timeout")
            
            # On first attempt, reuse initial_response if provided
            if attempt == 0 and initial_response is not None:
                response = initial_response
                logger.debug("Reusing initial response for first attempt")
            else:
                response = await make_request()
            
            if response.status_code != 200:
                # Error from API - close response and raise exception
                try:
                    error_content = await response.aread()
                    error_text = error_content.decode('utf-8', errors='replace')
                except Exception:
                    error_text = "Unknown error"
                
                try:
                    await response.aclose()
                except Exception:
                    pass
                
                logger.error(f"Error from Kiro API: {response.status_code} - {error_text}")
                
                if on_http_error:
                    raise on_http_error(response.status_code, error_text)
                else:
                    raise Exception(f"Upstream API error ({response.status_code}): {error_text}")
            
            # Try to stream with first token timeout
            async for chunk in stream_processor(response):
                yield chunk
            
            # Successfully completed - exit
            return
            
        except FirstTokenTimeoutError as e:
            last_error = e
            logger.warning(
                f"[FirstTokenTimeout] Attempt {attempt + 1}/{max_retries} failed - "
                f"model did not respond within {first_token_timeout}s"
            )
            
            # Close current response if open
            if response:
                try:
                    await response.aclose()
                except Exception:
                    pass
            
            # Continue to next attempt
            continue
            
        except Exception as e:
            # Other errors - no retry, propagate
            # Use positional argument to avoid loguru interpreting curly braces in error message as format placeholders
            # f-string with repr() doesn't work because loguru still sees {type} inside the string
            error_msg = str(e) if str(e) else "(empty message)"
            logger.error("Unexpected error during streaming: {}", error_msg, exc_info=True)
            if response:
                try:
                    await response.aclose()
                except Exception:
                    pass
            raise
    
    # All attempts exhausted - raise error
    logger.error(
        f"[FirstTokenTimeout] All {max_retries} attempts exhausted - "
        f"model never responded within {first_token_timeout}s per attempt"
    )
    
    if on_all_retries_failed:
        raise on_all_retries_failed(max_retries, first_token_timeout)
    else:
        raise Exception(
            f"Model did not respond within {first_token_timeout}s after {max_retries} attempts. "
            "Please try again."
        )