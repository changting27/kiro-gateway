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
Streaming logic for converting Kiro stream to Anthropic Messages API format.

This module formats Kiro events into Anthropic SSE format:
- event: message_start
- event: content_block_start
- event: content_block_delta
- event: content_block_stop
- event: message_delta
- event: message_stop

Reference: https://docs.anthropic.com/en/api/messages-streaming
"""

import json
import time
import uuid
from typing import TYPE_CHECKING, AsyncGenerator, Dict, List, Optional, Any

import httpx
from loguru import logger

from kiro.tool_names import build_tool_name_restore_map, restore_tool_name
from kiro.streaming_core import (
    parse_kiro_stream,
    collect_stream_to_result,
    FirstTokenTimeoutError,
    KiroEvent,
    calculate_tokens_from_context_usage,
    format_refusal_message,
    stream_with_first_token_retry,
)
from kiro.tokenizer import count_tokens, estimate_request_tokens, serialize_tool_calls_for_tokens
from kiro.observability import add_token_usage
from kiro.parsers import parse_bracket_tool_calls, deduplicate_tool_calls
from kiro.config import FIRST_TOKEN_TIMEOUT, FIRST_TOKEN_MAX_RETRIES, FAKE_REASONING_HANDLING
from kiro.web_search import (
    WebSearchCall,
    group_web_searches,
    iter_kiro_events,
    split_text_at_offsets,
)

if TYPE_CHECKING:
    from kiro.auth import KiroAuthManager
    from kiro.cache import ModelInfoCache
    from kiro.web_search import WebSearchSession

# Import debug_logger for logging
try:
    from kiro.debug_logger import debug_logger
except ImportError:
    debug_logger = None


def generate_message_id() -> str:
    """Generate unique message ID in Anthropic format."""
    return f"msg_{uuid.uuid4().hex[:24]}"


def format_sse_event(event_type: str, data: Dict[str, Any]) -> str:
    """
    Format data as Anthropic SSE event.
    
    Anthropic SSE format:
    event: {event_type}
    data: {json_data}
    
    Args:
        event_type: Event type (message_start, content_block_delta, etc.)
        data: Event data dictionary
    
    Returns:
        Formatted SSE string
    """
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def generate_thinking_signature() -> str:
    """
    Generate a placeholder signature for thinking content blocks.
    
    In real Anthropic API, this is a cryptographic signature for verification.
    Since we're using fake reasoning via tag injection, we generate a placeholder.
    
    Returns:
        Placeholder signature string
    """
    return f"sig_{uuid.uuid4().hex[:32]}"


def _block_signature(native: bool, kiro_signature: Optional[str]) -> Optional[str]:
    """
    Choose the signature sent when a streamed thinking block closes.

    Args:
        native: Whether the block holds Kiro's native reasoning.
        kiro_signature: Signature Kiro sent for the block, if any.

    Returns:
        Kiro's signature, a placeholder for a native block Kiro sent none for,
        or None for fake reasoning (its placeholder went out at block start).
    """
    if not native:
        return None
    return kiro_signature or generate_thinking_signature()


def _close_thinking_block(index: int, signature: Optional[str]) -> List[str]:
    """
    Build the SSE events that end a streamed thinking block.

    A block of Kiro's native reasoning starts with an empty signature; Kiro's
    signature arrives after the reasoning text, so it is sent here as a
    ``signature_delta`` just before ``content_block_stop``.

    Args:
        index: Content block index of the thinking block.
        signature: Kiro's reasoning signature, or None (fake reasoning, whose
            placeholder signature was already sent at block start).

    Returns:
        SSE event strings to yield, in order.
    """
    events = []
    if signature:
        events.append(format_sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "signature_delta", "signature": signature},
        }))
    events.append(format_sse_event("content_block_stop", {
        "type": "content_block_stop",
        "index": index,
    }))
    return events


def _extract_cache_usage_fields(usage: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """
    Extract cache token fields from upstream usage (if present).

    Args:
        usage: Usage data from Kiro stream event

    Returns:
        Dict containing only available cache fields; missing fields are omitted
    """
    if not isinstance(usage, dict):
        return {}

    extracted: Dict[str, int] = {}
    key_map = {
        "cache_read_input_tokens": "cache_read_input_tokens",
        "cacheReadInputTokens": "cache_read_input_tokens",
        "cache_creation_input_tokens": "cache_creation_input_tokens",
        "cacheCreationInputTokens": "cache_creation_input_tokens",
    }
    for source_key, target_key in key_map.items():
        value = usage.get(source_key)
        if isinstance(value, (int, float)):
            extracted[target_key] = int(value)

    return extracted


def _web_search_result_content(call: WebSearchCall) -> Any:
    """
    Build the ``content`` of a ``web_search_tool_result`` block.

    Args:
        call: Executed gateway search.

    Returns:
        A list of ``web_search_result`` items on success, or a
        ``web_search_tool_result_error`` object on failure.
    """
    if not call.succeeded:
        return {"type": "web_search_tool_result_error", "error_code": call.error_code}
    return [
        {
            "type": "web_search_result",
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            # Real Anthropic results carry an opaque encrypted blob here; the gateway
            # has only the snippet, which is the most useful stand-in.
            "encrypted_content": item.get("snippet", ""),
            "page_age": None,
        }
        for item in call.result_items()
    ]


def _web_search_blocks(call: WebSearchCall) -> List[Dict[str, Any]]:
    """
    Build the complete server_tool_use + web_search_tool_result content blocks.

    Args:
        call: Executed gateway search.

    Returns:
        The two content blocks (non-streaming shape).
    """
    return [
        {
            "type": "server_tool_use",
            "id": call.server_tool_use_id,
            "name": "web_search",
            "input": {"query": call.query},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": call.server_tool_use_id,
            "content": _web_search_result_content(call),
        },
    ]


def _stream_web_search_blocks(call: WebSearchCall, start_index: int) -> List[str]:
    """
    Build the SSE events that show one gateway search (two content blocks).

    Args:
        call: Executed gateway search.
        start_index: Content block index of the server_tool_use block.

    Returns:
        SSE event strings for both blocks, in order.
    """
    result_index = start_index + 1
    return [
        format_sse_event("content_block_start", {
            "type": "content_block_start",
            "index": start_index,
            "content_block": {
                "type": "server_tool_use",
                "id": call.server_tool_use_id,
                "name": "web_search",
                "input": {},
            },
        }),
        format_sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": start_index,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps({"query": call.query}, ensure_ascii=False),
            },
        }),
        format_sse_event("content_block_stop", {"type": "content_block_stop", "index": start_index}),
        format_sse_event("content_block_start", {
            "type": "content_block_start",
            "index": result_index,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": call.server_tool_use_id,
                "content": _web_search_result_content(call),
            },
        }),
        format_sse_event("content_block_stop", {"type": "content_block_stop", "index": result_index}),
    ]


async def stream_kiro_to_anthropic(
    response: httpx.Response,
    model: str,
    model_cache: "ModelInfoCache",
    auth_manager: "KiroAuthManager",
    first_token_timeout: float = FIRST_TOKEN_TIMEOUT,
    request_messages: Optional[list] = None,
    request_tools: Optional[list] = None,
    request_system: Optional[Any] = None,
    conversation_id: Optional[str] = None,
    web_search: Optional["WebSearchSession"] = None,
) -> AsyncGenerator[str, None]:
    """
    Generator for converting Kiro stream to Anthropic SSE format.
    
    Parses Kiro AWS SSE stream and converts events to Anthropic format.
    Supports thinking content blocks when FAKE_REASONING_HANDLING=as_reasoning_content.
    
    Args:
        response: HTTP response with data stream
        model: Model name to include in response
        model_cache: Model cache for getting token limits
        auth_manager: Authentication manager
        first_token_timeout: First token wait timeout (seconds)
        request_messages: Original request messages (for token counting)
        request_tools: Original request tools (for token counting)
        request_system: Original system prompt (for token counting)
        conversation_id: Stable conversation ID for truncation recovery (optional)
        web_search: Gateway web_search session; when set, searches run
            server-side and the model's continuation is streamed in this response
    
    Yields:
        Strings in Anthropic SSE format
    
    Raises:
        FirstTokenTimeoutError: If first token not received within timeout
    """
    message_id = generate_message_id()
    input_tokens = 0
    output_tokens = 0
    full_content = ""
    full_thinking_content = ""
    
    # Per-request reverse map to restore tool names normalized for Kiro's 64-char limit.
    tool_name_restore_map = build_tool_name_restore_map(request_tools)
    
    # NOTE: Anthropic streaming spec requires input_tokens in message_start (beginning),
    # but Kiro API provides accurate context_usage at the end of stream.
    # This creates a fundamental limitation: we must use fallback estimation in message_start.
    # Accuracy: ~85-90% (acceptable trade-off for maintaining streaming capability).
    # See: https://docs.anthropic.com/en/api/messages-streaming
    
    # Fallback estimation must cover messages/tools/system to avoid significant undercount
    if request_messages or request_tools or request_system:
        request_token_stats = estimate_request_tokens(
            messages=request_messages or [],
            tools=request_tools,
            system_prompt=request_system,
            apply_claude_correction=False
        )
        input_tokens = request_token_stats["total_tokens"]
    
    # Track content blocks - thinking block is index 0, text block is index 1 (when thinking enabled)
    current_block_index = 0
    thinking_block_started = False
    thinking_block_index: Optional[int] = None
    text_block_started = False
    text_block_index: Optional[int] = None
    tool_blocks: List[Dict[str, Any]] = []
    tool_input_buffers: Dict[int, str] = {}  # index -> accumulated JSON
    
    # Generate signature for thinking block (used if thinking is present)
    thinking_signature = generate_thinking_signature()
    # Kiro's signature for the open native thinking block (sent when it closes)
    native_signature: Optional[str] = None
    # Whether the open thinking block holds native reasoning (needs a signature at close)
    thinking_block_native = False
    
    # Track context usage for token calculation
    context_usage_percentage: Optional[float] = None
    upstream_cache_usage: Dict[str, int] = {}
    # Content-filter refusal metadata (set if upstream blocks the conversation)
    refusal_info: Optional[Dict[str, Any]] = None
    
    # Track truncated tool calls for recovery
    truncated_tools: List[Dict[str, Any]] = []
    # Gateway web searches executed in this response (reported in usage)
    web_search_requests = 0
    
    def message_start_event() -> str:
        """Build the message_start event that opens the stream."""
        return format_sse_event("message_start", {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": 0
                }
            }
        })

    # message_start is sent with the first Kiro event, not before waiting for it:
    # a first-token timeout makes the caller retry the request, and the retried
    # stream would otherwise open with a second message_start.
    message_started = False

    try:
        async for event in iter_kiro_events(
            response, web_search, first_token_timeout, parse=parse_kiro_stream
        ):
            if not message_started:
                message_started = True
                yield message_start_event()

            if event.type == "web_search" and event.web_search is not None:
                # Gateway-executed search (Path B): close open blocks, then show the
                # search as native server_tool_use + web_search_tool_result blocks.
                # The model's continuation follows in new blocks.
                if thinking_block_started and thinking_block_index is not None:
                    for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                        yield sse_event
                    native_signature = None
                    thinking_block_started = False
                    current_block_index += 1
                if text_block_started and text_block_index is not None:
                    yield format_sse_event("content_block_stop", {
                        "type": "content_block_stop",
                        "index": text_block_index
                    })
                    text_block_started = False
                    current_block_index += 1
                for sse_event in _stream_web_search_blocks(event.web_search, current_block_index):
                    yield sse_event
                current_block_index += 2
                web_search_requests += 1
                continue

            if event.type == "content":
                content = event.content or ""
                full_content += content
                
                # Close thinking block if it was open and we're now getting regular content
                if thinking_block_started and thinking_block_index is not None:
                    for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                        yield sse_event
                    native_signature = None
                    thinking_block_started = False
                    current_block_index += 1
                
                # Start text block if not started
                if not text_block_started:
                    text_block_index = current_block_index
                    yield format_sse_event("content_block_start", {
                        "type": "content_block_start",
                        "index": text_block_index,
                        "content_block": {
                            "type": "text",
                            "text": ""
                        }
                    })
                    text_block_started = True
                
                # Send content delta
                if content:
                    yield format_sse_event("content_block_delta", {
                        "type": "content_block_delta",
                        "index": text_block_index,
                        "delta": {
                            "type": "text_delta",
                            "text": content
                        }
                    })
            
            elif event.type == "thinking":
                thinking_content = event.thinking_content or ""
                full_thinking_content += thinking_content

                if event.signature:
                    # Kiro's signature for its native reasoning: attach it to the
                    # open thinking block (last one wins); never opens a block.
                    if thinking_block_started:
                        native_signature = event.signature
                    continue
                
                # Handle thinking content based on mode
                if FAKE_REASONING_HANDLING == "as_reasoning_content":
                    # Use native Anthropic thinking content blocks
                    if not thinking_block_started:
                        # Reasoning after text: the text block ends before the
                        # thinking block starts, so each block keeps its own index.
                        if text_block_started and text_block_index is not None:
                            yield format_sse_event("content_block_stop", {
                                "type": "content_block_stop",
                                "index": text_block_index
                            })
                            text_block_started = False
                            current_block_index += 1
                        thinking_block_index = current_block_index
                        thinking_block_native = event.native
                        yield format_sse_event("content_block_start", {
                            "type": "content_block_start",
                            "index": thinking_block_index,
                            "content_block": {
                                "type": "thinking",
                                "thinking": "",
                                # Native reasoning gets its signature at block end
                                "signature": "" if event.native else thinking_signature
                            }
                        })
                        thinking_block_started = True
                    
                    if thinking_content:
                        yield format_sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": thinking_block_index,
                            "delta": {
                                "type": "thinking_delta",
                                "thinking": thinking_content
                            }
                        })
                
                elif FAKE_REASONING_HANDLING == "include_as_text":
                    # Include thinking as regular text content
                    # Close thinking block if it was open (shouldn't happen in this mode)
                    if thinking_block_started and thinking_block_index is not None:
                        for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                            yield sse_event
                        native_signature = None
                        thinking_block_started = False
                        current_block_index += 1
                    
                    # Start text block if not started
                    if not text_block_started:
                        text_block_index = current_block_index
                        yield format_sse_event("content_block_start", {
                            "type": "content_block_start",
                            "index": text_block_index,
                            "content_block": {
                                "type": "text",
                                "text": ""
                            }
                        })
                        text_block_started = True
                    
                    if thinking_content:
                        yield format_sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": text_block_index,
                            "delta": {
                                "type": "text_delta",
                                "text": thinking_content
                            }
                        })
                # For "strip" mode, we just skip the thinking content
            
            elif event.type == "tool_use" and event.tool_use:
                # Close thinking block if open
                if thinking_block_started and thinking_block_index is not None:
                    for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                        yield sse_event
                    native_signature = None
                    thinking_block_started = False
                    current_block_index += 1
                
                # Close text block if open
                if text_block_started and text_block_index is not None:
                    yield format_sse_event("content_block_stop", {
                        "type": "content_block_stop",
                        "index": text_block_index
                    })
                    text_block_started = False
                    current_block_index += 1
                
                tool = event.tool_use
                tool_id = tool.get("id") or f"toolu_{uuid.uuid4().hex[:24]}"
                tool_name = tool.get("function", {}).get("name", "") or tool.get("name", "")
                # Restore the original tool name (reverse the Kiro 64-char normalization)
                tool_name = restore_tool_name(tool_name, tool_name_restore_map)
                tool_input = tool.get("function", {}).get("arguments", {}) or tool.get("input", {})
                
                # Check if this tool was truncated
                if tool.get('_truncation_detected'):
                    truncated_tools.append({
                        "id": tool_id,
                        "name": tool_name,
                        "truncation_info": tool.get('_truncation_info', {})
                    })
                
                # Parse arguments if string
                if isinstance(tool_input, str):
                    try:
                        tool_input = json.loads(tool_input)
                    except json.JSONDecodeError:
                        tool_input = {}
                
                # Send tool_use block start
                yield format_sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": current_block_index,
                    "content_block": {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": tool_name,
                        "input": {}
                    }
                })
                
                # Send tool input as delta
                input_json = json.dumps(tool_input, ensure_ascii=False)
                yield format_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": current_block_index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": input_json
                    }
                })
                
                # Close tool block
                yield format_sse_event("content_block_stop", {
                    "type": "content_block_stop",
                    "index": current_block_index
                })
                
                tool_blocks.append({
                    "id": tool_id,
                    "name": tool_name,
                    "input": tool_input
                })
                current_block_index += 1
            
            elif event.type == "context_usage" and event.context_usage_percentage is not None:
                context_usage_percentage = event.context_usage_percentage
            elif event.type == "usage" and event.usage:
                upstream_cache_usage.update(_extract_cache_usage_fields(event.usage))
            elif event.type == "refusal" and event.refusal is not None:
                # Surface the upstream content-filter refusal as visible text so the
                # client shows WHY generation stopped. stop_reason is set to "refusal"
                # when the stream is finalised below.
                refusal_info = event.refusal
                refusal_text = format_refusal_message(refusal_info)
                full_content += refusal_text

                # Close an open thinking block before opening the text block.
                if thinking_block_started and thinking_block_index is not None:
                    for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                        yield sse_event
                    native_signature = None
                    thinking_block_started = False
                    current_block_index += 1

                if not text_block_started:
                    text_block_index = current_block_index
                    yield format_sse_event("content_block_start", {
                        "type": "content_block_start",
                        "index": text_block_index,
                        "content_block": {"type": "text", "text": ""}
                    })
                    text_block_started = True

                yield format_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": text_block_index,
                    "delta": {"type": "text_delta", "text": refusal_text}
                })
        
        # A stream that ended without any Kiro event still needs its opening frame
        # before any block, message_delta or message_stop below.
        if not message_started:
            message_started = True
            yield message_start_event()

        # Track completion signals for truncation detection
        stream_completed_normally = context_usage_percentage is not None
        
        # Check for bracket-style tool calls in full content
        bracket_tool_calls = parse_bracket_tool_calls(full_content)
        if bracket_tool_calls:
            # Close thinking block if open
            if thinking_block_started and thinking_block_index is not None:
                for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                    yield sse_event
                native_signature = None
                thinking_block_started = False
                current_block_index += 1
            
            # Close text block if open
            if text_block_started and text_block_index is not None:
                yield format_sse_event("content_block_stop", {
                    "type": "content_block_stop",
                    "index": text_block_index
                })
                text_block_started = False
                current_block_index += 1
            
            for tc in bracket_tool_calls:
                tool_id = tc.get("id") or f"toolu_{uuid.uuid4().hex[:24]}"
                tool_name = tc.get("function", {}).get("name", "")
                tool_input = tc.get("function", {}).get("arguments", {})
                
                if isinstance(tool_input, str):
                    try:
                        tool_input = json.loads(tool_input)
                    except json.JSONDecodeError:
                        tool_input = {}
                
                yield format_sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": current_block_index,
                    "content_block": {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": tool_name,
                        "input": {}
                    }
                })
                
                input_json = json.dumps(tool_input, ensure_ascii=False)
                yield format_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": current_block_index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": input_json
                    }
                })
                
                yield format_sse_event("content_block_stop", {
                    "type": "content_block_stop",
                    "index": current_block_index
                })
                
                tool_blocks.append({
                    "id": tool_id,
                    "name": tool_name,
                    "input": tool_input
                })
                current_block_index += 1
        
        # Close thinking block if still open
        if thinking_block_started and thinking_block_index is not None:
            for sse_event in _close_thinking_block(thinking_block_index, _block_signature(thinking_block_native, native_signature)):
                yield sse_event
            native_signature = None
            current_block_index += 1
        
        # Close text block if still open
        if text_block_started and text_block_index is not None:
            yield format_sse_event("content_block_stop", {
                "type": "content_block_stop",
                "index": text_block_index
            })
        
        # Detect content truncation (missing completion signals)
        content_was_truncated = (
            not stream_completed_normally and
            len(full_content) > 0 and
            not tool_blocks  # Don't confuse with tool call truncation
        )
        
        if content_was_truncated:
            from kiro.config import TRUNCATION_RECOVERY
            logger.error(
                f"Content truncated by Kiro API: stream ended without completion signals, "
                f"length={len(full_content)} chars. "
                f"{'Model will be notified automatically about truncation.' if TRUNCATION_RECOVERY else 'Set TRUNCATION_RECOVERY=true in .env to auto-notify model about truncation.'}"
            )
        
        # Calculate output tokens (include tool-call name+arguments so tool-heavy
        # responses are not undercounted).
        output_tokens = count_tokens(
            full_content + full_thinking_content + serialize_tool_calls_for_tokens(tool_blocks)
        )
        
        # Calculate total tokens from context usage if available
        if context_usage_percentage is not None:
            prompt_tokens, _, prompt_source, _ = calculate_tokens_from_context_usage(
                context_usage_percentage, output_tokens, model_cache, model
            )
            # Don't override fallback when context_usage=0% (returns source="unknown")
            # Only override local estimate when upstream context usage is available
            if prompt_source != "unknown":
                input_tokens = prompt_tokens
        
        # Determine stop reason (refusal first, then truncation, then tools)
        if refusal_info is not None:
            stop_reason = "refusal"
        elif content_was_truncated:
            stop_reason = "max_tokens"
        elif tool_blocks:
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"
        
        # Send message_delta with stop_reason and usage.
        # input_tokens is repeated here because message_start had to carry a
        # local estimate (it is sent before Kiro answers). Kiro's
        # contextUsagePercentage, available only now, gives the real prompt
        # size; clients such as Claude Code take a non-zero message_delta
        # input_tokens over the message_start value and base auto-compaction
        # on it. Without it they under-count the context and never compact.
        usage_payload = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens
        }
        usage_payload.update(upstream_cache_usage)
        if web_search_requests:
            usage_payload["server_tool_use"] = {"web_search_requests": web_search_requests}

        yield format_sse_event("message_delta", {
            "type": "message_delta",
            "delta": {
                "stop_reason": stop_reason,
                "stop_sequence": None
            },
            "usage": usage_payload
        })
        
        # Send message_stop
        yield format_sse_event("message_stop", {
            "type": "message_stop"
        })
        
        # Save truncation info for recovery (tracked by stable identifiers)
        from kiro.truncation_recovery import should_inject_recovery
        from kiro.truncation_state import save_tool_truncation, save_content_truncation
        
        if should_inject_recovery():
            # Save tool truncations (tracked by tool_call_id)
            if truncated_tools:
                for truncated_tool in truncated_tools:
                    save_tool_truncation(
                        tool_call_id=truncated_tool["id"],
                        tool_name=truncated_tool["name"],
                        truncation_info=truncated_tool["truncation_info"]
                    )
            
            # Save content truncation (tracked by content hash)
            if content_was_truncated:
                save_content_truncation(full_content)
            
            if truncated_tools or content_was_truncated:
                logger.info(
                    f"Truncation detected: {len(truncated_tools)} tool(s), "
                    f"content={content_was_truncated}. Will be handled when client sends next request."
                )
        
        logger.debug(
            f"[Anthropic Streaming] Completed: "
            f"input_tokens={input_tokens}, output_tokens={output_tokens}, "
            f"tool_blocks={len(tool_blocks)}, stop_reason={stop_reason}"
        )
        # Observability: record final token usage for Anthropic streaming (no-op if disabled).
        add_token_usage(input_tokens, output_tokens)
        
    except FirstTokenTimeoutError:
        raise
    except GeneratorExit:
        logger.debug("Client disconnected (GeneratorExit)")
        raise
    except Exception as e:
        error_type = type(e).__name__
        error_msg = str(e) if str(e) else "(empty message)"
        logger.error(f"Error during Anthropic streaming: [{error_type}] {error_msg}", exc_info=True)
        
        # Send error event
        yield format_sse_event("error", {
            "type": "error",
            "error": {
                "type": "api_error",
                "message": f"Internal error: {error_msg}"
            }
        })
        raise
    finally:
        try:
            await response.aclose()
        except Exception as close_error:
            logger.debug(f"Error closing response: {close_error}")


async def collect_anthropic_response(
    response: httpx.Response,
    model: str,
    model_cache: "ModelInfoCache",
    auth_manager: "KiroAuthManager",
    request_messages: Optional[list] = None,
    request_tools: Optional[list] = None,
    request_system: Optional[Any] = None,
    web_search: Optional["WebSearchSession"] = None,
) -> dict:
    """
    Collect full response from Kiro stream in Anthropic format.
    
    Used for non-streaming mode.
    
    Args:
        response: HTTP response with stream
        model: Model name
        model_cache: Model cache
        auth_manager: Authentication manager
        request_messages: Original request messages (for token counting)
        request_tools: Original request tools (for token counting)
        request_system: Original system prompt (for token counting)
        web_search: Gateway web_search session; when set, searches run
            server-side and the model's continuation is collected here
    
    Returns:
        Dictionary with full response in Anthropic Messages format
    """
    message_id = generate_message_id()
    
    # Non-streaming uses the same full-request estimation as streaming
    input_tokens = 0
    if request_messages or request_tools or request_system:
        request_token_stats = estimate_request_tokens(
            messages=request_messages or [],
            tools=request_tools,
            system_prompt=request_system,
            apply_claude_correction=False
        )
        input_tokens = request_token_stats["total_tokens"]
    
    # Collect stream result
    result = await collect_stream_to_result(response, web_search=web_search)
    
    # Per-request reverse map to restore tool names normalized for Kiro's 64-char limit.
    tool_name_restore_map = build_tool_name_restore_map(request_tools)
    upstream_cache_usage = _extract_cache_usage_fields(result.usage)
    
    # Build content blocks
    content_blocks = []
    
    # With gateway web searches, Kiro's native reasoning goes before the output of
    # its own round (as in streaming), so each block keeps its own signature.
    rounds_by_index: Dict[int, List[Dict[str, Any]]] = {}
    per_round = bool(
        result.web_searches and result.native_rounds
        and FAKE_REASONING_HANDLING == "as_reasoning_content"
    )
    if per_round:
        for native_round in result.native_rounds:
            rounds_by_index.setdefault(native_round["round"], []).append({
                "type": "thinking",
                "thinking": native_round["text"],
                "signature": native_round["signature"] or generate_thinking_signature(),
            })

    # Add thinking block FIRST if there's thinking content and mode is as_reasoning_content
    if result.thinking_content and FAKE_REASONING_HANDLING == "as_reasoning_content" and not per_round:
        content_blocks.append({
            "type": "thinking",
            "thinking": result.thinking_content,
            "signature": result.thinking_signature or generate_thinking_signature()
        })
    
    # Add text block if there's content
    # For include_as_text mode, prepend thinking content to regular content
    text_content = result.content
    if result.thinking_content and FAKE_REASONING_HANDLING == "include_as_text":
        text_content = result.thinking_content + text_content
    
    if per_round:
        # Round k: its reasoning, the text written in it, then the k-th search.
        prefix_length = len(text_content) - len(result.content)
        segments = split_text_at_offsets(
            text_content, [offset + prefix_length for offset, _ in result.web_searches]
        )
        calls = [call for _, call in result.web_searches]
        for index, segment in enumerate(segments):
            content_blocks.extend(rounds_by_index.get(index, []))
            if segment:
                content_blocks.append({"type": "text", "text": segment})
            if index < len(calls):
                content_blocks.extend(_web_search_blocks(calls[index]))
    elif result.web_searches:
        # Interleave gateway searches with the text written before and after them.
        offsets, groups = group_web_searches(result.web_searches)
        prefix_length = len(text_content) - len(result.content)
        segments = split_text_at_offsets(
            text_content, [offset + prefix_length for offset in offsets]
        )
        for segment, group in zip(segments, groups):
            if segment:
                content_blocks.append({"type": "text", "text": segment})
            for call in group:
                content_blocks.extend(_web_search_blocks(call))
        if segments[-1]:
            content_blocks.append({"type": "text", "text": segments[-1]})
    elif text_content:
        content_blocks.append({
            "type": "text",
            "text": text_content
        })
    
    # Add tool use blocks
    for tc in result.tool_calls:
        tool_id = tc.get("id") or f"toolu_{uuid.uuid4().hex[:24]}"
        tool_name = tc.get("function", {}).get("name", "") or tc.get("name", "")
        # Restore the original tool name (reverse the Kiro 64-char normalization)
        tool_name = restore_tool_name(tool_name, tool_name_restore_map)
        tool_input = tc.get("function", {}).get("arguments", {}) or tc.get("input", {})
        
        if isinstance(tool_input, str):
            try:
                tool_input = json.loads(tool_input)
            except json.JSONDecodeError:
                tool_input = {}
        
        content_blocks.append({
            "type": "tool_use",
            "id": tool_id,
            "name": tool_name,
            "input": tool_input
        })
    
    # Calculate output tokens (include tool-call name+arguments so tool-heavy
    # responses are not undercounted).
    output_tokens = count_tokens(
        result.content + result.thinking_content + serialize_tool_calls_for_tokens(result.tool_calls)
    )
    
    # Calculate from context usage if available
    if result.context_usage_percentage is not None:
        prompt_tokens, _, prompt_source, _ = calculate_tokens_from_context_usage(
            result.context_usage_percentage, output_tokens, model_cache, model
        )
        # Don't override fallback when context_usage=0% (returns source="unknown")
        if prompt_source != "unknown":
            input_tokens = prompt_tokens
    
    # Detect content truncation (missing completion signals)
    stream_completed_normally = result.context_usage_percentage is not None
    content_was_truncated = (
        not stream_completed_normally and
        len(result.content) > 0 and
        not result.tool_calls  # Don't confuse with tool call truncation
    )
    
    if content_was_truncated:
        from kiro.config import TRUNCATION_RECOVERY
        logger.error(
            f"Content truncated by Kiro API (non-streaming): stream ended without completion signals, "
            f"length={len(result.content)} chars. "
            f"{'Model will be notified automatically about truncation.' if TRUNCATION_RECOVERY else 'Set TRUNCATION_RECOVERY=true in .env to auto-notify model about truncation.'}"
        )
    
    # Surface an upstream content-filter refusal as a visible text block so the
    # client sees WHY generation stopped instead of an empty message.
    if result.refusal is not None:
        content_blocks.append({
            "type": "text",
            "text": format_refusal_message(result.refusal)
        })

    # Determine stop reason (refusal first, then truncation, then tools)
    if result.refusal is not None:
        stop_reason = "refusal"
    elif content_was_truncated:
        stop_reason = "max_tokens"
    elif result.tool_calls:
        stop_reason = "tool_use"
    else:
        stop_reason = "end_turn"
    
    logger.debug(
        f"[Anthropic Non-Streaming] Completed: "
        f"input_tokens={input_tokens}, output_tokens={output_tokens}, "
        f"tool_calls={len(result.tool_calls)}, stop_reason={stop_reason}"
    )
    # Observability: record final token usage for Anthropic non-streaming (no-op if disabled).
    add_token_usage(input_tokens, output_tokens)
    
    usage_payload: Dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens
    }
    usage_payload.update(upstream_cache_usage)
    if result.web_searches:
        usage_payload["server_tool_use"] = {"web_search_requests": len(result.web_searches)}

    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "content": content_blocks,
        "model": model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage_payload
    }


async def stream_with_first_token_retry_anthropic(
    make_request,
    model: str,
    model_cache: "ModelInfoCache",
    auth_manager: "KiroAuthManager",
    initial_response: Optional[httpx.Response] = None,
    max_retries: int = FIRST_TOKEN_MAX_RETRIES,
    first_token_timeout: float = FIRST_TOKEN_TIMEOUT,
    request_messages: Optional[list] = None,
    request_tools: Optional[list] = None,
    request_system: Optional[Any] = None,
    web_search: Optional["WebSearchSession"] = None,
) -> AsyncGenerator[str, None]:
    """
    Streaming with automatic retry on first token timeout for Anthropic API.
    
    If model doesn't respond within first_token_timeout seconds,
    request is cancelled and a new one is made. Maximum max_retries attempts.
    
    This is seamless for user - they just see a delay,
    but eventually get a response (or error after all attempts).
    
    Args:
        make_request: Function to create new HTTP request
        model: Model name
        model_cache: Model cache
        auth_manager: Authentication manager
        initial_response: Optional pre-validated response to use on first attempt.
                         If provided, make_request is only called on retries.
        max_retries: Maximum number of attempts
        first_token_timeout: First token wait timeout (seconds)
        request_messages: Original request messages (for fallback token counting)
        request_tools: Original request tools (for fallback token counting)
        request_system: Original system prompt (for fallback token counting)
        web_search: Gateway web_search session (server-side search continuation)
    
    Yields:
        Strings in Anthropic SSE format
    
    Raises:
        Exception with Anthropic error format after exhausting all attempts
    """
    def create_http_error(status_code: int, error_text: str) -> Exception:
        """Create exception for HTTP errors in Anthropic format."""
        return Exception(json.dumps({
            "type": "error",
            "error": {
                "type": "api_error",
                "message": f"Upstream API error: {error_text}"
            }
        }))
    
    def create_timeout_error(retries: int, timeout: float) -> Exception:
        """Create exception for timeout errors in Anthropic format."""
        return Exception(json.dumps({
            "type": "error",
            "error": {
                "type": "timeout_error",
                "message": f"Model did not respond within {timeout}s after {retries} attempts. Please try again."
            }
        }))
    
    async def stream_processor(response: httpx.Response) -> AsyncGenerator[str, None]:
        """Process response and yield Anthropic SSE chunks."""
        async for chunk in stream_kiro_to_anthropic(
            response,
            model,
            model_cache,
            auth_manager,
            first_token_timeout=first_token_timeout,
            request_messages=request_messages,
            request_tools=request_tools,
            request_system=request_system,
            web_search=web_search,
        ):
            yield chunk
    
    async for chunk in stream_with_first_token_retry(
        make_request=make_request,
        stream_processor=stream_processor,
        initial_response=initial_response,
        max_retries=max_retries,
        first_token_timeout=first_token_timeout,
        on_http_error=create_http_error,
        on_all_retries_failed=create_timeout_error,
    ):
        yield chunk
