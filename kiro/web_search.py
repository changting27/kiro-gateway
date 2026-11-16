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
Gateway-executed ``web_search`` tool with server-side continuation (Path B).

When ``WEB_SEARCH_ENABLED`` is on, the gateway adds a ``web_search`` function tool
to the Kiro payload. Kiro cannot run that tool itself: when the model calls it,
Kiro ends its response and waits for a tool result. The gateway therefore:

1. Executes the search through the Kiro MCP endpoint (``mcp_tools.call_kiro_mcp_api``).
2. Emits a ``web_search`` :class:`~kiro.streaming_core.KiroEvent` so each API
   formatter can show the search in its native shape.
3. Sends a continuation request to Kiro with the model's tool call in history and
   the search results as the tool result.
4. Streams the continuation events into the same client response.

The client never sees the injected tool as a ``tool_use`` it must fulfil, so the
final stop reason reflects how the model actually finished (``end_turn``, a client
tool call, ...). Without step 3 the client received ``end_turn`` right after the
search and agent loops such as Claude Code stopped.

Everything here works on the API-agnostic Kiro payload and event stream, so OpenAI
Chat, OpenAI Responses and Anthropic Messages share one implementation in both
streaming and non-streaming modes.
"""

import asyncio
import copy
import json
import uuid
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx
from loguru import logger

import kiro.config as config
from kiro import mcp_tools
from kiro import streaming_core
from kiro import client_profile
from kiro.converters_core import (
    EMPTY_CONTENT_PLACEHOLDER,
    assistant_fallback_content,
    user_fallback_content,
)
from kiro.kiro_errors import parse_upstream_error
from kiro.payload_guards import check_payload_size, trim_payload_to_limit
from kiro.refusal_fallback import (
    current_refusal_fallback,
    iter_with_refusal_fallback,
    replace_model_id,
)
from kiro.streaming_core import FirstTokenTimeoutError, KiroEvent, UpstreamStreamError


# ==================================================================================================
# Constants
# ==================================================================================================

WEB_SEARCH_TOOL_NAME: str = "web_search"

WEB_SEARCH_TOOL_DESCRIPTION: str = (
    "Search the web for current information. Use when you need up-to-date data "
    "from the internet."
)

WEB_SEARCH_INPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Search query"},
    },
    "required": ["query"],
}

# Error codes follow the Anthropic ``web_search_tool_result_error`` vocabulary so the
# Anthropic formatter can surface them verbatim.
ERROR_INVALID_INPUT: str = "invalid_tool_input"
ERROR_UNAVAILABLE: str = "unavailable"
ERROR_MAX_USES: str = "max_uses_exceeded"

# Placeholder content Kiro requires for an otherwise empty message (shared with the
# converters).
EMPTY_PLACEHOLDER: str = EMPTY_CONTENT_PLACEHOLDER

# Signature of the stream parser (``streaming_core.parse_kiro_stream``). Injected so
# formatters can pass their module-local reference (keeps test patches effective).
StreamParser = Callable[..., AsyncGenerator[KiroEvent, None]]


# ==================================================================================================
# Data
# ==================================================================================================

@dataclass
class WebSearchCall:
    """
    One executed (or refused) gateway web search.

    Attributes:
        tool_use_id: Kiro tool-use id of the model's call; reused as ``toolUseId``
            of the tool result in the continuation request.
        server_tool_use_id: Client-facing id (``srvtoolu_...``) for API formats that
            expose server tool use blocks.
        query: Search query ("" when the model sent none).
        results: Parsed MCP result dict (``{"results": [...], ...}``) on success,
            else None.
        error_code: None on success, else one of ``ERROR_*``.
        summary: Text given to the model as the tool result; OpenAI Chat also shows
            it to the client as assistant content.
    """

    tool_use_id: str
    server_tool_use_id: str
    query: str
    results: Optional[Dict[str, Any]]
    error_code: Optional[str]
    summary: str

    @property
    def succeeded(self) -> bool:
        """Whether the search returned results."""
        return self.error_code is None

    def result_items(self) -> List[Dict[str, Any]]:
        """
        Return the raw search result items.

        Returns:
            List of MCP result dicts (title, url, snippet, ...); empty on failure.
        """
        if not self.results:
            return []
        items = self.results.get("results")
        return items if isinstance(items, list) else []


class WebSearchSession:
    """
    Per-request context needed to continue a Kiro response after a web search.

    Created by the shared executor only when the gateway injected the
    ``web_search`` tool. Holds immutable configuration; the per-response round
    state lives inside :func:`iter_kiro_events`, so first-token retries and
    non-streaming re-collection always start from the original payload.
    """

    def __init__(
        self,
        *,
        payload: Dict[str, Any],
        send_request: Callable[[Dict[str, Any]], Awaitable[httpx.Response]],
        auth_manager: Any,
        max_continuations: Optional[int] = None,
        first_token_max_retries: Optional[int] = None,
    ) -> None:
        """
        Initialize the session.

        Args:
            payload: The Kiro payload sent for the initial request (with the
                injected tool).
            send_request: Coroutine that POSTs a Kiro payload and returns the
                streaming HTTP response (typically ``KiroHttpClient.request_with_retry``).
            auth_manager: Account auth manager used for MCP calls.
            max_continuations: Maximum search rounds per response; defaults to
                ``WEB_SEARCH_MAX_CONTINUATIONS``.
            first_token_max_retries: Attempts per continuation request when the
                model does not start answering in time; defaults to
                ``FIRST_TOKEN_MAX_RETRIES``.
        """
        self.payload = payload
        self.send_request = send_request
        self.auth_manager = auth_manager
        self.max_continuations = (
            config.WEB_SEARCH_MAX_CONTINUATIONS if max_continuations is None else max(0, max_continuations)
        )
        self.first_token_max_retries = max(
            1,
            config.FIRST_TOKEN_MAX_RETRIES if first_token_max_retries is None else first_token_max_retries,
        )


# ==================================================================================================
# Tool injection
# ==================================================================================================

def _current_user_message(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Return ``conversationState.currentMessage.userInputMessage`` if present.

    Args:
        payload: Kiro payload.

    Returns:
        The current user input message dict, or None for malformed payloads.
    """
    state = payload.get("conversationState")
    if not isinstance(state, dict):
        return None
    current = state.get("currentMessage")
    if not isinstance(current, dict):
        return None
    message = current.get("userInputMessage")
    return message if isinstance(message, dict) else None


def inject_web_search_tool(payload: Dict[str, Any]) -> bool:
    """
    Add the gateway ``web_search`` tool to a Kiro payload.

    The tool is not added when the client already defines a tool named
    ``web_search``: that tool belongs to the client and is passed through
    untouched.

    Args:
        payload: Kiro payload, modified in place.

    Returns:
        True if the gateway tool was injected (the request should then get a
        :class:`WebSearchSession`), False otherwise.
    """
    message = _current_user_message(payload)
    if message is None:
        logger.warning("web_search injection skipped: payload has no current user message")
        return False

    context = message.setdefault("userInputMessageContext", {})
    tools = context.setdefault("tools", [])
    for tool in tools:
        spec = tool.get("toolSpecification", {}) if isinstance(tool, dict) else {}
        if spec.get("name") == WEB_SEARCH_TOOL_NAME:
            logger.debug("Client defines its own web_search tool; gateway search not injected")
            return False

    tools.append({
        "toolSpecification": {
            "name": WEB_SEARCH_TOOL_NAME,
            "description": WEB_SEARCH_TOOL_DESCRIPTION,
            "inputSchema": {"json": copy.deepcopy(WEB_SEARCH_INPUT_SCHEMA)},
        }
    })
    logger.debug("Injected gateway web_search tool into Kiro payload")
    return True


# ==================================================================================================
# Tool-call helpers
# ==================================================================================================

def _tool_name(tool_call: Dict[str, Any]) -> str:
    """
    Return the tool name from a raw Kiro tool call.

    Args:
        tool_call: Tool call dict from the parser.

    Returns:
        Tool name or "".
    """
    function = tool_call.get("function") or {}
    return function.get("name") or tool_call.get("name") or ""


def _tool_arguments(tool_call: Dict[str, Any]) -> Dict[str, Any]:
    """
    Return the parsed arguments of a raw Kiro tool call.

    Args:
        tool_call: Tool call dict from the parser.

    Returns:
        Arguments dict; {} when absent or not valid JSON.
    """
    function = tool_call.get("function") or {}
    arguments = function.get("arguments")
    if arguments is None:
        arguments = tool_call.get("input")
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _ensure_tool_use_id(tool_call: Dict[str, Any]) -> str:
    """
    Return the tool-use id of a call, assigning one if Kiro sent none.

    Args:
        tool_call: Tool call dict, updated in place when an id is assigned.

    Returns:
        The tool-use id.
    """
    tool_use_id = tool_call.get("id")
    if not tool_use_id:
        tool_use_id = f"tooluse_{uuid.uuid4().hex[:22]}"
        tool_call["id"] = tool_use_id
    return tool_use_id


# Explanations given to the model for each error code, also used when a past search
# is replayed from client history.
ERROR_MESSAGES: Dict[str, str] = {
    ERROR_INVALID_INPUT: "the 'query' argument was missing or empty. Call web_search again with a non-empty query.",
    ERROR_UNAVAILABLE: (
        "the search service is unavailable right now. Answer from your own knowledge "
        "and tell the user that the web search could not be performed."
    ),
    ERROR_MAX_USES: (
        "the per-response web search limit was reached. Do not call web_search again; "
        "answer with the information you already have."
    ),
}


def is_gateway_web_search(tool_call: Dict[str, Any]) -> bool:
    """
    Whether a raw Kiro tool call targets the gateway ``web_search`` tool.

    Args:
        tool_call: Tool call dict from the parser.

    Returns:
        True for ``web_search`` calls.
    """
    return _tool_name(tool_call) == WEB_SEARCH_TOOL_NAME


# ==================================================================================================
# Search execution
# ==================================================================================================

def format_error_summary(query: str, message: str) -> str:
    """
    Build the tool-result text for a failed or refused search.

    Args:
        query: Search query.
        message: Explanation for the model.

    Returns:
        Text wrapped in ``<web_search>`` tags like successful summaries.
    """
    return f'\n<web_search>\nSearch for "{query}" was not performed: {message}\n</web_search>\n'


def _refused_call(tool_call: Dict[str, Any], query: str, error_code: str, message: str) -> WebSearchCall:
    """
    Build a :class:`WebSearchCall` for a search that was not executed.

    Args:
        tool_call: The model's raw tool call.
        query: Search query.
        error_code: One of ``ERROR_*``.
        message: Explanation for the model.

    Returns:
        A failed WebSearchCall.
    """
    return WebSearchCall(
        tool_use_id=_ensure_tool_use_id(tool_call),
        server_tool_use_id=f"srvtoolu_{uuid.uuid4().hex[:32]}",
        query=query,
        results=None,
        error_code=error_code,
        summary=format_error_summary(query, message),
    )


async def _execute_one(tool_call: Dict[str, Any], auth_manager: Any) -> WebSearchCall:
    """
    Execute one web_search tool call through the Kiro MCP endpoint.

    Args:
        tool_call: The model's raw tool call.
        auth_manager: Account auth manager for the MCP request.

    Returns:
        A WebSearchCall; failures are reported through ``error_code`` (never raised)
        so the model can react to them.
    """
    raw_query = _tool_arguments(tool_call).get("query")
    query = raw_query.strip() if isinstance(raw_query, str) else ""
    if not query or tool_call.get("_truncation_detected"):
        logger.warning("web_search called without a usable query; returning an error result to the model")
        return _refused_call(tool_call, query, ERROR_INVALID_INPUT, ERROR_MESSAGES[ERROR_INVALID_INPUT])

    logger.info(f"web_search: executing query: {query[:200]}")
    server_tool_use_id, results = await mcp_tools.call_kiro_mcp_api(query, auth_manager)
    if results is None:
        logger.error("web_search: MCP search failed; returning an error result to the model")
        return _refused_call(tool_call, query, ERROR_UNAVAILABLE, ERROR_MESSAGES[ERROR_UNAVAILABLE])

    return WebSearchCall(
        tool_use_id=_ensure_tool_use_id(tool_call),
        server_tool_use_id=server_tool_use_id or f"srvtoolu_{uuid.uuid4().hex[:32]}",
        query=query,
        results=results,
        error_code=None,
        summary=mcp_tools.generate_search_summary(query, results),
    )


async def execute_web_searches(
    tool_calls: List[Dict[str, Any]], auth_manager: Any
) -> List[WebSearchCall]:
    """
    Execute web_search tool calls concurrently.

    Args:
        tool_calls: Raw ``web_search`` tool calls from one model response.
        auth_manager: Account auth manager for the MCP requests.

    Returns:
        One WebSearchCall per tool call, in the same order.
    """
    return list(await asyncio.gather(*(_execute_one(tc, auth_manager) for tc in tool_calls)))


def refuse_web_searches(tool_calls: List[Dict[str, Any]], max_continuations: int) -> List[WebSearchCall]:
    """
    Build "max uses exceeded" results for searches beyond the per-response limit.

    Args:
        tool_calls: Raw ``web_search`` tool calls.
        max_continuations: The configured limit (for the message).

    Returns:
        One refused WebSearchCall per tool call.
    """
    message = (
        f"the limit of {max_continuations} web search round(s) per response was reached. "
        "Do not call web_search again; answer with the information you already have."
    )
    return [
        _refused_call(tc, _tool_arguments(tc).get("query") or "", ERROR_MAX_USES, message)
        for tc in tool_calls
    ]


# ==================================================================================================
# Continuation payload
# ==================================================================================================

def build_continuation_payload(
    payload: Dict[str, Any],
    assistant_text: str,
    tool_calls: List[Dict[str, Any]],
    calls: List[WebSearchCall],
) -> Dict[str, Any]:
    """
    Build the Kiro payload that continues a response after web searches.

    The previous current message moves into history (without its tool list, the
    same shape ``build_kiro_history`` produces), followed by the model's response
    with its ``web_search`` tool uses. The new current message carries the same
    tool list and one tool result per search.

    Args:
        payload: Payload of the request that produced the tool calls (not modified).
        assistant_text: Text the model wrote before calling the tool.
        tool_calls: The model's raw ``web_search`` tool calls.
        calls: Executed searches, aligned with ``tool_calls``.

    Returns:
        A new Kiro payload.

    Raises:
        ValueError: If ``payload`` has no current user message.
    """
    new_payload = copy.deepcopy(payload)
    previous = _current_user_message(new_payload)
    if previous is None:
        raise ValueError("Cannot continue after web_search: payload has no current user message")

    previous_context = previous.get("userInputMessageContext") or {}
    tools = previous_context.get("tools") or []

    cli_profile = client_profile.is_cli_profile()
    # History user entries carry neither the tool list nor (cli profile, like
    # kiro-cli) modelId and envState; those belong to the current message only.
    history_user = {
        key: value for key, value in previous.items()
        if key != "userInputMessageContext" and not (cli_profile and key == "modelId")
    }
    history_context = {
        key: value for key, value in previous_context.items()
        if key != "tools" and not (cli_profile and key == "envState")
    }
    if history_context:
        history_user["userInputMessageContext"] = history_context

    tool_uses = [
        {
            "name": WEB_SEARCH_TOOL_NAME,
            "input": _tool_arguments(tool_call),
            "toolUseId": call.tool_use_id,
        }
        for tool_call, call in zip(tool_calls, calls)
    ]
    tool_results = [
        {
            "content": [{"text": call.summary}],
            "status": "success" if call.succeeded else "error",
            "toolUseId": call.tool_use_id,
        }
        for call in calls
    ]

    state = new_payload["conversationState"]
    history = state.setdefault("history", [])
    history.append({"userInputMessage": history_user})
    assistant: Dict[str, Any] = {}
    if cli_profile:
        assistant["messageId"] = client_profile.new_message_id()
    assistant["content"] = assistant_text if assistant_text.strip() else assistant_fallback_content(True)
    assistant["toolUses"] = tool_uses
    history.append({"assistantResponseMessage": assistant})

    current_context: Dict[str, Any] = {}
    if "envState" in previous_context:
        current_context["envState"] = previous_context["envState"]
    current_context["tools"] = tools
    current_context["toolResults"] = tool_results
    current: Dict[str, Any] = {
        "content": user_fallback_content(True),
        "modelId": previous.get("modelId"),
        "origin": previous.get("origin", client_profile.origin()),
        "userInputMessageContext": current_context,
    }
    state["currentMessage"] = {"userInputMessage": current}

    if config.AUTO_TRIM_PAYLOAD and check_payload_size(new_payload) > config.KIRO_MAX_PAYLOAD_BYTES:
        stats = trim_payload_to_limit(new_payload, config.KIRO_MAX_PAYLOAD_BYTES)
        logger.info(
            f"web_search continuation: trimmed history {stats.original_entries} -> "
            f"{stats.final_entries} messages ({stats.original_bytes} -> {stats.final_bytes} bytes)"
        )
    return new_payload


# ==================================================================================================
# Event iteration with continuation
# ==================================================================================================

async def _close_quietly(response: httpx.Response) -> None:
    """
    Close an upstream response, ignoring errors from an already-broken stream.

    Args:
        response: Response to close.
    """
    try:
        await response.aclose()
    except (httpx.HTTPError, httpx.StreamError, RuntimeError) as error:
        logger.debug(f"Error closing web_search continuation response: {error}")


async def _continuation_events(
    session: WebSearchSession,
    payload: Dict[str, Any],
    parse: StreamParser,
    first_token_timeout: float,
    enable_thinking_parser: bool,
) -> AsyncGenerator[KiroEvent, None]:
    """
    Send one continuation request and yield its events.

    A first-token timeout is retried here because no event of this round has been
    produced yet; the outer first-token retry must not restart the whole response,
    which may already have been partly sent to the client.

    Args:
        session: The web search session.
        payload: Continuation payload.
        parse: Stream parser.
        first_token_timeout: First-token timeout in seconds.
        enable_thinking_parser: Whether to parse ``<thinking>`` blocks.

    Yields:
        KiroEvent objects of the continuation response.

    Raises:
        UpstreamStreamError: (not retryable) when the continuation request fails or
            never starts answering.
    """
    for attempt in range(1, session.first_token_max_retries + 1):
        response = await session.send_request(payload)
        if response.status_code != 200:
            try:
                error_text = (await response.aread()).decode("utf-8", errors="replace")
            except (httpx.HTTPError, httpx.StreamError) as error:
                error_text = f"(unreadable error body: {type(error).__name__})"
            await _close_quietly(response)
            error_info = parse_upstream_error(response.status_code, response.headers, error_text)
            logger.error(
                f"web_search continuation failed: HTTP {response.status_code} - "
                f"{error_info.original_message[:300]}"
            )
            raise UpstreamStreamError(
                f"The model could not continue after the web search "
                f"(upstream HTTP {response.status_code}): {error_info.user_message}",
                is_retryable=False,
            )
        try:
            async for event in parse(response, first_token_timeout, enable_thinking_parser):
                yield event
            return
        except FirstTokenTimeoutError:
            logger.warning(
                f"web_search continuation: no first token within {first_token_timeout}s "
                f"(attempt {attempt}/{session.first_token_max_retries})"
            )
        finally:
            await _close_quietly(response)

    raise UpstreamStreamError(
        f"The model did not continue after the web search within {first_token_timeout}s "
        f"({session.first_token_max_retries} attempts). Please try again.",
        is_retryable=False,
    )


async def iter_kiro_events(
    response: httpx.Response,
    web_search: Optional[WebSearchSession],
    first_token_timeout: float = config.FIRST_TOKEN_TIMEOUT,
    enable_thinking_parser: bool = True,
    parse: Optional[StreamParser] = None,
) -> AsyncGenerator[KiroEvent, None]:
    """
    Yield Kiro events, executing gateway web searches and continuing the response.

    Without a session this is exactly ``parse(response, ...)``. With a session,
    ``tool_use`` events are held until each upstream response ends. If the model
    called ``web_search``:

    * the searches run and a ``web_search`` event is yielded for each;
    * if the model also called client tools, those ``tool_use`` events are yielded
      and the response ends (the client must answer them first);
    * otherwise a continuation request is sent and its events follow.

    After ``max_continuations`` search rounds, further searches are refused with a
    ``max_uses_exceeded`` result and one more continuation asks the model to
    answer. If it still calls ``web_search``, those calls are dropped and the
    response ends.

    The caller owns ``response`` (the initial one); continuation responses are
    closed here.

    Args:
        response: Initial upstream HTTP 200 response.
        web_search: Session, or None when the gateway tool was not injected.
        first_token_timeout: First-token timeout in seconds.
        enable_thinking_parser: Whether to parse ``<thinking>`` blocks.
        parse: Stream parser; defaults to ``streaming_core.parse_kiro_stream``.

    Yields:
        KiroEvent objects, including ``web_search`` events.

    Raises:
        FirstTokenTimeoutError: From the initial response only (outer retry applies).
        UpstreamStreamError: When a continuation request fails.
    """
    fallback = current_refusal_fallback()
    if fallback is None:
        events = _iter_kiro_events_once(
            response, web_search, first_token_timeout, enable_thinking_parser, parse
        )
    else:

        def iterate(current: httpx.Response) -> AsyncGenerator[KiroEvent, None]:
            """Iterate one upstream response (initial or fallback model)."""
            return _iter_kiro_events_once(
                current,
                _web_search_for_model(web_search, fallback.active_model),
                first_token_timeout,
                enable_thinking_parser,
                parse,
            )

        events = iter_with_refusal_fallback(response, fallback, iterate)

    try:
        async for event in events:
            yield event
    finally:
        # Close the inner generator promptly on early exit (client disconnect) so
        # it releases continuation and fallback responses instead of waiting for GC.
        await events.aclose()


def _web_search_for_model(
    web_search: Optional[WebSearchSession], model_id: str
) -> Optional[WebSearchSession]:
    """
    Return the web_search session to use for a response from ``model_id``.

    Continuation requests copy the current message's ``modelId`` from the
    session payload, so a response from a fallback model needs a session whose
    payload targets that model.

    Args:
        web_search: Session of the original request, or None.
        model_id: Kiro model id of the response being iterated.

    Returns:
        The original session when it already targets ``model_id`` (or is None),
        otherwise a copy whose payload targets ``model_id``.
    """
    if web_search is None:
        return None
    current = _current_user_message(web_search.payload)
    if current is None or current.get("modelId") == model_id:
        return web_search
    return WebSearchSession(
        payload=replace_model_id(web_search.payload, model_id),
        send_request=web_search.send_request,
        auth_manager=web_search.auth_manager,
        max_continuations=web_search.max_continuations,
        first_token_max_retries=web_search.first_token_max_retries,
    )


async def _iter_kiro_events_once(
    response: httpx.Response,
    web_search: Optional[WebSearchSession],
    first_token_timeout: float,
    enable_thinking_parser: bool,
    parse: Optional[StreamParser],
) -> AsyncGenerator[KiroEvent, None]:
    """
    Yield the Kiro events of one upstream response, with web_search continuation.

    See :func:`iter_kiro_events` for the continuation rules; this is the same
    logic without refusal fallback.

    Args:
        response: Upstream HTTP 200 response.
        web_search: Session, or None when the gateway tool was not injected.
        first_token_timeout: First-token timeout in seconds.
        enable_thinking_parser: Whether to parse ``<thinking>`` blocks.
        parse: Stream parser; defaults to ``streaming_core.parse_kiro_stream``.

    Yields:
        KiroEvent objects, including ``web_search`` events.

    Raises:
        FirstTokenTimeoutError: From the initial response only (outer retry applies).
        UpstreamStreamError: When a continuation request fails.
    """
    parser = parse or streaming_core.parse_kiro_stream
    if web_search is None:
        async for event in parser(response, first_token_timeout, enable_thinking_parser):
            yield event
        return

    payload = web_search.payload
    events: AsyncGenerator[KiroEvent, None] = parser(response, first_token_timeout, enable_thinking_parser)
    search_rounds = 0
    limit_notice_sent = False

    try:
        while True:
            held_tool_calls: List[Dict[str, Any]] = []
            round_text = ""
            async for event in events:
                if event.type == "tool_use" and event.tool_use:
                    held_tool_calls.append(event.tool_use)
                    continue
                if event.type == "content" and event.content:
                    round_text += event.content
                yield event

            search_calls = [tc for tc in held_tool_calls if is_gateway_web_search(tc)]
            client_calls = [tc for tc in held_tool_calls if not is_gateway_web_search(tc)]

            if not search_calls:
                for tool_call in client_calls:
                    yield KiroEvent(type="tool_use", tool_use=tool_call)
                return

            if limit_notice_sent:
                logger.warning(
                    f"web_search: model called web_search {len(search_calls)} more time(s) after the "
                    f"limit notice; dropping the calls and ending the response"
                )
                for tool_call in client_calls:
                    yield KiroEvent(type="tool_use", tool_use=tool_call)
                return

            if search_rounds >= web_search.max_continuations:
                logger.warning(
                    f"web_search: limit of {web_search.max_continuations} search round(s) reached; "
                    f"refusing {len(search_calls)} search(es)"
                )
                calls = refuse_web_searches(search_calls, web_search.max_continuations)
                limit_notice_sent = True
            else:
                calls = await execute_web_searches(search_calls, web_search.auth_manager)
                search_rounds += 1

            for call in calls:
                yield KiroEvent(type="web_search", web_search=call)

            if client_calls:
                logger.info(
                    f"web_search: model also called {len(client_calls)} client tool(s); "
                    f"returning them instead of continuing"
                )
                for tool_call in client_calls:
                    yield KiroEvent(type="tool_use", tool_use=tool_call)
                return

            payload = build_continuation_payload(payload, round_text, search_calls, calls)
            logger.info(
                f"web_search: continuing response with {len(calls)} search result(s) "
                f"(round {search_rounds}/{web_search.max_continuations})"
            )
            events = _continuation_events(
                web_search, payload, parser, first_token_timeout, enable_thinking_parser
            )
    finally:
        # Continuation generators own their responses; close them promptly when the
        # consumer stops early (client disconnect) instead of waiting for GC.
        aclose = getattr(events, "aclose", None)
        if aclose is not None:
            await aclose()


def split_text_at_offsets(text: str, offsets: List[int]) -> List[str]:
    """
    Split text at character offsets (used to interleave search blocks with text).

    Args:
        text: Full text.
        offsets: Non-decreasing offsets into ``text``.

    Returns:
        ``len(offsets) + 1`` segments; segment ``i`` precedes offset ``i``.
    """
    segments: List[str] = []
    start = 0
    for offset in offsets:
        end = min(max(offset, start), len(text))
        segments.append(text[start:end])
        start = end
    segments.append(text[start:])
    return segments


def group_web_searches(
    web_searches: List[Tuple[int, WebSearchCall]],
) -> Tuple[List[int], List[List[WebSearchCall]]]:
    """
    Group searches that ran at the same content offset.

    Args:
        web_searches: ``(content_offset, call)`` pairs in execution order.

    Returns:
        ``(offsets, groups)`` where ``groups[i]`` holds the calls at ``offsets[i]``.
    """
    offsets: List[int] = []
    groups: List[List[WebSearchCall]] = []
    for offset, call in web_searches:
        if offsets and offsets[-1] == offset:
            groups[-1].append(call)
        else:
            offsets.append(offset)
            groups.append([call])
    return offsets, groups
