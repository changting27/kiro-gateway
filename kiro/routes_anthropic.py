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
FastAPI routes for Anthropic Messages API.

Contains the /v1/messages endpoint compatible with Anthropic's Messages API.

Reference: https://docs.anthropic.com/en/api/messages
"""

import json
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Security, Header
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from loguru import logger

from kiro.models_anthropic import (
    AnthropicMessagesRequest,
    AnthropicCountTokensRequest,
    AnthropicMessagesResponse,
    AnthropicErrorResponse,
    AnthropicErrorDetail,
)
from kiro.auth import KiroAuthManager, AuthType
from kiro.cache import ModelInfoCache
from kiro.converters_anthropic import anthropic_to_kiro
from kiro.streaming_anthropic import (
    stream_kiro_to_anthropic,
    collect_anthropic_response,
    stream_with_first_token_retry_anthropic,
)
from kiro.observability import enrich_current_metrics
from kiro.platform.api_auth import authenticate_api_key, bearer_token, set_api_caller
from kiro.http_client import KiroHttpClient
from kiro.routes_common import StreamKeepalive, admit_member_request, execute_kiro_request
from kiro.account_scheduling import derive_session_key
from kiro.tokenizer import estimate_request_tokens
from kiro.web_search import WebSearchSession
from kiro.mcp_tools import handle_native_web_search
from kiro.kiro_errors import KiroErrorInfo, build_anthropic_error_body

# Import debug_logger
try:
    from kiro.debug_logger import debug_logger
except ImportError:
    debug_logger = None


def _estimate_anthropic_input_tokens(request_data) -> Optional[int]:
    """
    Best-effort input-token estimate for the context-overflow error message.

    Mirrors the /v1/messages/count_tokens estimation so the numbers reported in
    the canonical overflow error are realistic. This is strictly cosmetic — the
    error builder clamps to a self-consistent value when this returns None — so
    any estimation failure is swallowed rather than masking the real API error.

    Args:
        request_data: The incoming AnthropicMessagesRequest.

    Returns:
        Estimated total input tokens, or None if estimation failed.
    """
    try:
        messages_for_tokenizer = [msg.model_dump() for msg in request_data.messages]
        tools_for_tokenizer = (
            [tool.model_dump() for tool in request_data.tools]
            if request_data.tools else None
        )
        if isinstance(request_data.system, list):
            system_for_tokenizer = [
                b.model_dump() if hasattr(b, "model_dump") else b
                for b in request_data.system
            ]
        else:
            system_for_tokenizer = request_data.system
        stats = estimate_request_tokens(
            messages=messages_for_tokenizer,
            tools=tools_for_tokenizer,
            system_prompt=system_for_tokenizer,
            apply_claude_correction=True,
        )
        return stats["total_tokens"]
    except Exception as exc:  # best-effort estimate; must never mask the real error
        logger.debug(
            f"Anthropic input-token estimate failed, using clamp fallback: {exc}"
        )
        return None


def _anthropic_client_error(
    status_code: int,
    message: str,
    *,
    invalid_request: bool = False,
    rate_limited: bool = False,
) -> Dict[str, Any]:
    """
    Build the Anthropic error body for a gateway-generated error.

    Only a payload-conversion failure is an ``invalid_request_error``, and only
    a member's own concurrency or allowance 429 is a ``rate_limit_error``. Every
    other gateway error (no account, internal error, all accounts failed,
    including the pool-exhausted 429) is an ``api_error``, including a forwarded
    upstream 400 such as single-account ``INVALID_MODEL_ID`` exhaustion.

    Args:
        status_code: HTTP status the executor will return (not used to pick
            the type; kept for the builder contract).
        message: Human-readable error message.
        invalid_request: True for a payload-conversion failure.
        rate_limited: True for a member's concurrency or allowance rejection.

    Returns:
        Anthropic-format error body.
    """
    if invalid_request:
        error_type = "invalid_request_error"
    elif rate_limited:
        error_type = "rate_limit_error"
    else:
        error_type = "api_error"
    return {"type": "error", "error": {"type": error_type, "message": message}}


def _anthropic_stream_error_chunk(error: Exception) -> str:
    """
    Build the terminal ``event: error`` SSE frame for a mid-stream failure.

    Args:
        error: The exception that ended the stream.

    Returns:
        SSE text for an Anthropic ``error`` event.
    """
    payload = {"type": "error", "error": {"type": "api_error", "message": str(error)}}
    return f"event: error\ndata: {json.dumps(payload)}\n\n"


# Anthropic's API sends ``ping`` events while a response is in progress; clients
# such as Claude Code rely on them to tell a slow response from a dead stream.
# A ping must follow ``message_start``.
_ANTHROPIC_STREAM_KEEPALIVE = StreamKeepalive(
    chunk=f"event: ping\ndata: {json.dumps({'type': 'ping'})}\n\n",
    after_first_chunk=True,
)


# --- Security scheme ---
# Anthropic uses x-api-key header instead of Authorization: Bearer
anthropic_api_key_header = APIKeyHeader(name="x-api-key", auto_error=False)
# Also support Authorization: Bearer for compatibility
auth_header = APIKeyHeader(name="Authorization", auto_error=False)


async def verify_anthropic_api_key(
    x_api_key: Optional[str] = Security(anthropic_api_key_header),
    authorization: Optional[str] = Security(auth_header)
) -> bool:
    """
    Verify API key for Anthropic API.
    
    Supports two authentication methods:
    1. x-api-key header (Anthropic native)
    2. Authorization: Bearer header (for compatibility)
    
    Args:
        x_api_key: Value from x-api-key header
        authorization: Value from Authorization header
    
    Returns:
        True if key is valid
    
    Raises:
        HTTPException: 401 if key is invalid or missing
    """
    # Check x-api-key first (Anthropic native)
    caller = authenticate_api_key(x_api_key)
    
    # Fall back to Authorization: Bearer
    if caller is None:
        caller = authenticate_api_key(bearer_token(authorization))

    if caller is not None:
        set_api_caller(caller)
        if caller.member is not None:
            enrich_current_metrics(member=caller.member.name)
        return True
    
    logger.warning("Access attempt with invalid API key (Anthropic endpoint)")
    raise HTTPException(
        status_code=401,
        detail={
            "type": "error",
            "error": {
                "type": "authentication_error",
                "message": "Invalid or missing API key. Use x-api-key header or Authorization: Bearer."
            }
        }
    )


# --- Router ---
router = APIRouter(tags=["Anthropic API"])


@router.post("/v1/messages", dependencies=[Depends(verify_anthropic_api_key)])
async def messages(
    request: Request,
    request_data: AnthropicMessagesRequest,
    anthropic_version: Optional[str] = Header(None, alias="anthropic-version")
):
    """
    Anthropic Messages API endpoint.
    
    Compatible with Anthropic's /v1/messages endpoint.
    Accepts requests in Anthropic format and translates them to Kiro API.
    
    Required headers:
    - x-api-key: Your API key (or Authorization: Bearer)
    - anthropic-version: API version (optional, for compatibility)
    - Content-Type: application/json
    
    Args:
        request: FastAPI Request for accessing app.state
        request_data: Request in Anthropic MessagesRequest format
        anthropic_version: Anthropic API version header (optional)
    
    Returns:
        StreamingResponse for streaming mode (SSE)
        JSONResponse for non-streaming mode
    
    Raises:
        HTTPException: On validation or API errors
    """
    logger.info(f"Request to /v1/messages (model={request_data.model}, stream={request_data.stream})")
    # Observability: attach request semantics to the per-request metrics (no-op if disabled).
    enrich_current_metrics(
        api="anthropic",
        model=request_data.model,
        stream=bool(request_data.stream),
        message_count=len(request_data.messages) if request_data.messages else 0,
        tool_count=len(request_data.tools) if request_data.tools else 0,
    )
    
    if anthropic_version:
        logger.debug(f"Anthropic-Version header: {anthropic_version}")
    
    # Note: prepare_new_request() and log_request_body() are now called by DebugLoggerMiddleware
    # This ensures debug logging works even for requests that fail Pydantic validation (422 errors)
    
    # Check for truncation recovery opportunities
    from kiro.truncation_state import get_tool_truncation, get_content_truncation
    from kiro.truncation_recovery import generate_truncation_tool_result, generate_truncation_user_message
    from kiro.models_anthropic import AnthropicMessage
    
    modified_messages = []
    tool_results_modified = 0
    content_notices_added = 0
    
    for msg in request_data.messages:
        # Check if this is a user message with tool_result blocks
        if msg.role == "user" and msg.content and isinstance(msg.content, list):
            modified_content_blocks = []
            has_modifications = False
            
            for block in msg.content:
                # Handle both dict and Pydantic objects (ToolResultContentBlock)
                if isinstance(block, dict):
                    block_type = block.get("type")
                    tool_use_id = block.get("tool_use_id")
                    original_content = block.get("content", "")
                elif hasattr(block, "type"):
                    block_type = block.type
                    tool_use_id = getattr(block, "tool_use_id", None)
                    original_content = getattr(block, "content", "")
                else:
                    modified_content_blocks.append(block)
                    continue
                
                if block_type == "tool_result" and tool_use_id:
                    truncation_info = get_tool_truncation(tool_use_id)
                    if truncation_info:
                        # Modify tool_result content to include truncation notice
                        synthetic = generate_truncation_tool_result(
                            tool_name=truncation_info.tool_name,
                            tool_use_id=tool_use_id,
                            truncation_info=truncation_info.truncation_info
                        )
                        # Prepend truncation notice to original content
                        modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{original_content}"
                        
                        # Create modified block (handle both dict and Pydantic)
                        if isinstance(block, dict):
                            modified_block = block.copy()
                            modified_block["content"] = modified_content
                        else:
                            # Pydantic object - use model_copy
                            modified_block = block.model_copy(update={"content": modified_content})
                        
                        modified_content_blocks.append(modified_block)
                        tool_results_modified += 1
                        has_modifications = True
                        logger.debug(f"Modified tool_result for {tool_use_id} to include truncation notice")
                        continue
                
                modified_content_blocks.append(block)
            
            # Create NEW AnthropicMessage object if modifications were made (Pydantic immutability)
            if has_modifications:
                modified_msg = msg.model_copy(update={"content": modified_content_blocks})
                modified_messages.append(modified_msg)
                continue  # Skip normal append since we already added modified version
        
        # Check if this is an assistant message with truncated content
        if msg.role == "assistant" and msg.content:
            # Extract text content for hash check
            text_content = ""
            if isinstance(msg.content, str):
                text_content = msg.content
            elif isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_content += block.get("text", "")
            
            if text_content:
                truncation_info = get_content_truncation(text_content)
                if truncation_info:
                    # Add this message first
                    modified_messages.append(msg)
                    # Then add synthetic user message about truncation
                    synthetic_user_msg = AnthropicMessage(
                        role="user",
                        content=[{"type": "text", "text": generate_truncation_user_message()}]
                    )
                    modified_messages.append(synthetic_user_msg)
                    content_notices_added += 1
                    logger.debug(f"Added truncation notice after assistant message (hash: {truncation_info.message_hash})")
                    continue  # Skip normal append since we already added it
        
        modified_messages.append(msg)
    
    if tool_results_modified > 0 or content_notices_added > 0:
        request_data.messages = modified_messages
        logger.info(f"Truncation recovery: modified {tool_results_modified} tool_result(s), added {content_notices_added} content notice(s)")
    
    # WebSearch Path B (gateway-executed web_search with continuation) is injected
    # into the Kiro payload by the shared executor (routes_common / kiro.web_search).

    # ==============================================================================
    # WebSearch Support - Path A: Native Anthropic (Early Return)
    # ==============================================================================
    
    # Check for native Anthropic server-side tool (Path A)
    # This works ALWAYS, regardless of WEB_SEARCH_ENABLED setting
    if request_data.tools:
        for tool in request_data.tools:
            tool_type = getattr(tool, "type", None)
            if tool_type and tool_type.startswith("web_search"):
                # Path A: Early return, direct MCP call. Member admission
                # (slot, allowance, ticket) runs first, exactly as in the
                # shared executor; PlatformMiddleware settles the request.
                rejected = admit_member_request(
                    model=request_data.model,
                    stream=request_data.stream,
                    endpoint="/v1/messages",
                    build_client_error=_anthropic_client_error,
                )
                if rejected is not None:
                    return rejected
                # Get auth_manager from the first initialized account the pool's
                # selection policy accepts (no failover needed for early return)
                account = request.app.state.account_manager.get_first_eligible_account()
                if account is None or not account.auth_manager:
                    logger.error("No initialized accounts available for native web_search")
                    return JSONResponse(
                        status_code=503,
                        content={
                            "type": "error",
                            "error": {
                                "type": "api_error",
                                "message": "No initialized accounts available"
                            }
                        }
                    )
                auth_manager = account.auth_manager
                
                logger.info("Detected native Anthropic web_search (Path A), routing to MCP API")
                return await handle_native_web_search(request, request_data, auth_manager, api_format="anthropic")
    
    # ------------------------------------------------------------------------------
    # Delegate to the shared Kiro request executor (routes_common.execute_kiro_request).
    # Only the payload builder, SSE formatter, response collector, and error-body
    # shapers are Anthropic-specific; the account-failover / legacy / error-handling
    # machinery is shared with the OpenAI endpoints (single source of truth).
    # ------------------------------------------------------------------------------
    messages_for_tokenizer = [msg.model_dump() for msg in request_data.messages]
    tools_for_tokenizer = [tool.model_dump() for tool in request_data.tools] if request_data.tools else None
    if isinstance(request_data.system, list):
        system_for_tokenizer = [b.model_dump() if hasattr(b, "model_dump") else b for b in request_data.system]
    else:
        system_for_tokenizer = request_data.system

    def _build_payload(conversation_id: str, profile_arn: str) -> Dict[str, Any]:
        """Build the Kiro payload from the Anthropic Messages request."""
        try:
            return anthropic_to_kiro(request_data, conversation_id, profile_arn)
        except ValueError as e:
            logger.error(f"Conversion error: {e}")
            raise

    def _make_stream(
        *,
        http_client: KiroHttpClient,
        initial_response: httpx.Response,
        make_retry_request: Callable[[], Awaitable[httpx.Response]],
        auth_manager: KiroAuthManager,
        model_cache: ModelInfoCache,
        web_search: Optional[WebSearchSession] = None,
    ) -> AsyncGenerator[str, None]:
        """Produce the Anthropic SSE stream (with first-token retry)."""
        return stream_with_first_token_retry_anthropic(
            make_request=make_retry_request,
            web_search=web_search,
            model=request_data.model,
            model_cache=model_cache,
            auth_manager=auth_manager,
            initial_response=initial_response,
            request_messages=messages_for_tokenizer,
            request_tools=tools_for_tokenizer,
            request_system=system_for_tokenizer,
        )

    async def _collect(
        *,
        http_client: KiroHttpClient,
        response: httpx.Response,
        auth_manager: KiroAuthManager,
        model_cache: ModelInfoCache,
        web_search: Optional[WebSearchSession] = None,
    ) -> Dict[str, Any]:
        """Collect a full non-streaming Anthropic response."""
        return await collect_anthropic_response(
            response,
            request_data.model,
            model_cache,
            auth_manager,
            web_search=web_search,
            request_messages=messages_for_tokenizer,
            request_tools=tools_for_tokenizer,
            request_system=system_for_tokenizer,
        )

    def _build_error(
        error_info: KiroErrorInfo, status_code: int, context_limit: int
    ) -> Tuple[int, Dict[str, Any]]:
        """Shape a Kiro error into an Anthropic error body (canonical overflow included)."""
        return build_anthropic_error_body(
            error_info,
            status_code,
            context_limit=context_limit,
            max_tokens=request_data.max_tokens or 0,
            estimated_input_tokens=_estimate_anthropic_input_tokens(request_data),
        )

    return await execute_kiro_request(
        request=request,
        model=request_data.model,
        stream=request_data.stream,
        session_key=derive_session_key(
            request_data.metadata, messages_for_tokenizer, system_for_tokenizer
        ),
        endpoint="/v1/messages",
        build_payload=_build_payload,
        make_stream=_make_stream,
        collect_response=_collect,
        build_error_response=_build_error,
        build_client_error=_anthropic_client_error,
        stream_error_chunk=_anthropic_stream_error_chunk,
        stream_keepalive=_ANTHROPIC_STREAM_KEEPALIVE,
        stream_headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.post("/v1/messages/count_tokens", dependencies=[Depends(verify_anthropic_api_key)])
async def count_tokens_endpoint(
    request: Request,
    request_data: AnthropicCountTokensRequest,
):
    """
    Anthropic Count Tokens API endpoint.
    
    Returns estimated token count for the given request payload.
    Used by Claude Code to decide when to trigger conversation compaction.
    
    Uses the same fallback estimation as Anthropic streaming (message_start event),
    since Kiro API only provides accurate token counts after request completion.
    This endpoint is called BEFORE the actual request, so we cannot use Kiro's
    contextUsagePercentage (which is only available after generation completes).
    
    Args:
        request: FastAPI Request for accessing app.state
        request_data: Request in Anthropic MessagesRequest format
    
    Returns:
        JSONResponse with {"input_tokens": int}
    
    Raises:
        HTTPException: 401 if authentication fails (handled by dependency)
    """
    logger.info(f"Request to /v1/messages/count_tokens (model={request_data.model}, messages={len(request_data.messages)})")
    
    # Prepare data for tokenizer (same format as streaming message_start)
    messages_for_tokenizer = [msg.model_dump() for msg in request_data.messages]
    tools_for_tokenizer = [tool.model_dump() for tool in request_data.tools] if request_data.tools else None
    
    # Handle system prompt (can be string or list of content blocks)
    if isinstance(request_data.system, list):
        system_for_tokenizer = [b.model_dump() if hasattr(b, "model_dump") else b for b in request_data.system]
    else:
        system_for_tokenizer = request_data.system
    
    # Use the SAME estimation logic as Anthropic streaming message_start
    request_token_stats = estimate_request_tokens(
        messages=messages_for_tokenizer,
        tools=tools_for_tokenizer,
        system_prompt=system_for_tokenizer,
        apply_claude_correction=True  # CRITICAL: Enable correction for Claude models
    )
    
    input_tokens = request_token_stats["total_tokens"]
    
    logger.info(f"Token count estimate: {input_tokens} tokens")
    
    return JSONResponse(content={"input_tokens": input_tokens})
