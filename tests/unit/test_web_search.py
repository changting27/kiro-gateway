# -*- coding: utf-8 -*-

"""Unit tests for kiro.web_search (gateway web_search with server-side continuation).

Regression context: the gateway injected a ``web_search`` tool, ran the search when
the model called it, and then ended the response with ``end_turn``. The model never
saw the results, so agent clients (Claude Code) stopped after every search. These
tests pin the continuation contract: search, feed the result back to Kiro, and keep
streaming the model's answer in the same response.

All network access is mocked; no credentials are used.
"""

import copy
import json
from typing import Any, AsyncGenerator, Dict, List, Optional
from unittest.mock import AsyncMock, Mock, patch

import pytest

from kiro import web_search as ws
from kiro.streaming_core import FirstTokenTimeoutError, KiroEvent, UpstreamStreamError


# ==================================================================================================
# Helpers
# ==================================================================================================

def _payload(tools: Optional[List[Dict[str, Any]]] = None, with_context: bool = True) -> Dict[str, Any]:
    """Build a minimal Kiro payload with one prior exchange in history."""
    current: Dict[str, Any] = {
        "content": "What is new in Python 3.14?",
        "modelId": "claude-opus-4.8",
        "origin": "AI_EDITOR",
        "images": [{"format": "png", "source": {"bytes": "AAAA"}}],
    }
    if with_context:
        current["userInputMessageContext"] = {
            "tools": tools if tools is not None else [
                {"toolSpecification": {"name": "Read", "description": "Read a file",
                                       "inputSchema": {"json": {"type": "object"}}}}
            ],
            "toolResults": [{"content": [{"text": "file body"}], "status": "success", "toolUseId": "prev"}],
        }
    return {
        "conversationState": {
            "chatTriggerType": "MANUAL",
            "conversationId": "conv-1",
            "currentMessage": {"userInputMessage": current},
            "history": [
                {"userInputMessage": {"content": "hi", "modelId": "claude-opus-4.8", "origin": "AI_EDITOR"}},
                {"assistantResponseMessage": {"content": "hello"}},
            ],
        },
        "profileArn": "arn:aws:codewhisperer:us-east-1:000000000000:profile/TEST",
    }


def _tool_call(name: str = "web_search", query: Any = "python 3.14", tool_id: str = "tu-1",
               raw_arguments: Optional[str] = None) -> Dict[str, Any]:
    """Build a raw Kiro tool call as produced by the parser."""
    arguments = raw_arguments if raw_arguments is not None else json.dumps({"query": query})
    return {"id": tool_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class _FakeResponse:
    """Stand-in for an httpx streaming response."""

    def __init__(self, events: Optional[List[KiroEvent]] = None, status_code: int = 200,
                 body: bytes = b"", timeout: bool = False) -> None:
        self.events = events or []
        self.status_code = status_code
        self.headers: Dict[str, str] = {"x-amzn-requestid": "req-1"}
        self.body = body
        self.timeout = timeout
        self.closed = False

    async def aread(self) -> bytes:
        return self.body

    async def aclose(self) -> None:
        self.closed = True


async def _fake_parse(response: _FakeResponse, first_token_timeout: float = 0,
                      enable_thinking_parser: bool = True) -> AsyncGenerator[KiroEvent, None]:
    """Parser stand-in: replays the response's pre-built events."""
    if response.timeout:
        raise FirstTokenTimeoutError("no first token")
    for event in response.events:
        yield event


def _content(text: str) -> KiroEvent:
    return KiroEvent(type="content", content=text)


def _tool(tc: Dict[str, Any]) -> KiroEvent:
    return KiroEvent(type="tool_use", tool_use=tc)


def _session(responses: List[_FakeResponse], max_continuations: int = 5,
             first_token_max_retries: int = 3) -> ws.WebSearchSession:
    """Build a session whose send_request returns the given responses in order."""
    payload = _payload()
    ws.inject_web_search_tool(payload)
    send = AsyncMock(side_effect=responses)
    return ws.WebSearchSession(
        payload=payload, send_request=send, auth_manager=Mock(),
        max_continuations=max_continuations, first_token_max_retries=first_token_max_retries,
    )


_RESULTS = {"results": [
    {"title": "Python 3.14 released", "url": "https://example.com/py314", "snippet": "Free-threaded build."},
], "totalResults": 1, "query": "python 3.14"}


async def _collect(response: _FakeResponse, session: Optional[ws.WebSearchSession]) -> List[KiroEvent]:
    return [event async for event in ws.iter_kiro_events(response, session, 1.0, parse=_fake_parse)]


# ==================================================================================================
# inject_web_search_tool
# ==================================================================================================

class TestInjectWebSearchTool:
    """Tests for adding the gateway tool to a Kiro payload."""

    def test_injects_tool_next_to_client_tools(self):
        """What it does: appends web_search to the existing tool list. Purpose: tool is offered."""
        payload = _payload()
        assert ws.inject_web_search_tool(payload) is True
        tools = payload["conversationState"]["currentMessage"]["userInputMessage"]["userInputMessageContext"]["tools"]
        assert [t["toolSpecification"]["name"] for t in tools] == ["Read", "web_search"]
        assert tools[1]["toolSpecification"]["inputSchema"]["json"]["required"] == ["query"]

    def test_creates_context_when_request_has_no_tools(self):
        """What it does: injects into a payload without userInputMessageContext."""
        payload = _payload(with_context=False)
        assert ws.inject_web_search_tool(payload) is True
        context = payload["conversationState"]["currentMessage"]["userInputMessage"]["userInputMessageContext"]
        assert [t["toolSpecification"]["name"] for t in context["tools"]] == ["web_search"]

    def test_client_defined_web_search_is_left_alone(self):
        """What it does: skips injection when the client owns a web_search tool.

        Purpose: the client's tool must be passed through, not hijacked.
        """
        client_tool = {"toolSpecification": {"name": "web_search", "description": "mine",
                                             "inputSchema": {"json": {"type": "object"}}}}
        payload = _payload(tools=[client_tool])
        before = copy.deepcopy(payload)
        assert ws.inject_web_search_tool(payload) is False
        assert payload == before

    def test_malformed_payload_is_not_injected(self):
        """What it does: returns False instead of raising on a payload without a current message."""
        assert ws.inject_web_search_tool({"conversationState": {}}) is False
        assert ws.inject_web_search_tool({}) is False

    def test_injected_schema_is_a_copy(self):
        """What it does: mutating the injected schema does not change the module constant."""
        payload = _payload()
        ws.inject_web_search_tool(payload)
        tools = payload["conversationState"]["currentMessage"]["userInputMessage"]["userInputMessageContext"]["tools"]
        tools[-1]["toolSpecification"]["inputSchema"]["json"]["required"].append("x")
        assert ws.WEB_SEARCH_INPUT_SCHEMA["required"] == ["query"]


# ==================================================================================================
# build_continuation_payload
# ==================================================================================================

def _call(tool_use_id: str = "tu-1", error_code: Optional[str] = None) -> ws.WebSearchCall:
    return ws.WebSearchCall(
        tool_use_id=tool_use_id, server_tool_use_id="srvtoolu_1", query="python 3.14",
        results=None if error_code else _RESULTS, error_code=error_code, summary="SUMMARY",
    )


class TestBuildContinuationPayload:
    """Tests for the Kiro payload that continues after a search."""

    @pytest.mark.usefixtures("ide_client_profile")
    def test_moves_current_message_to_history_and_adds_tool_result(self):
        """What it does: builds history + tool result exactly as Kiro expects."""
        payload = _payload()
        ws.inject_web_search_tool(payload)
        tool_call = _tool_call()

        result = ws.build_continuation_payload(payload, "Let me search.", [tool_call], [_call()])

        state = result["conversationState"]
        history = state["history"]
        assert len(history) == 4
        moved = history[2]["userInputMessage"]
        assert moved["content"] == "What is new in Python 3.14?"
        assert moved["images"] == [{"format": "png", "source": {"bytes": "AAAA"}}]
        # History user messages carry tool results but never the tool list.
        assert "tools" not in moved["userInputMessageContext"]
        assert moved["userInputMessageContext"]["toolResults"][0]["toolUseId"] == "prev"

        assistant = history[3]["assistantResponseMessage"]
        assert assistant == {
            "content": "Let me search.",
            "toolUses": [{"name": "web_search", "input": {"query": "python 3.14"}, "toolUseId": "tu-1"}],
        }

        current = state["currentMessage"]["userInputMessage"]
        # Tool-result turns carry a neutral label, never the empty placeholder
        # (models read the placeholder as an empty user message and stopped).
        assert current["content"] == "(tool results attached)"
        assert current["modelId"] == "claude-opus-4.8"
        assert [t["toolSpecification"]["name"] for t in current["userInputMessageContext"]["tools"]] == [
            "Read", "web_search"]
        assert current["userInputMessageContext"]["toolResults"] == [
            {"content": [{"text": "SUMMARY"}], "status": "success", "toolUseId": "tu-1"}]
        assert result["profileArn"] == payload["profileArn"]

    def test_does_not_mutate_input_payload(self):
        """What it does: the source payload stays intact (retries reuse it)."""
        payload = _payload()
        ws.inject_web_search_tool(payload)
        before = copy.deepcopy(payload)
        ws.build_continuation_payload(payload, "x", [_tool_call()], [_call()])
        assert payload == before

    @pytest.mark.usefixtures("ide_client_profile")
    def test_empty_assistant_text_uses_placeholder(self):
        """What it does: Kiro rejects empty content, so whitespace becomes the placeholder."""
        payload = _payload()
        result = ws.build_continuation_payload(payload, "  \n", [_tool_call()], [_call()])
        assert result["conversationState"]["history"][-1]["assistantResponseMessage"]["content"] == ws.EMPTY_PLACEHOLDER

    def test_failed_search_reports_error_status(self):
        """What it does: failed searches are sent with status=error."""
        result = ws.build_continuation_payload(
            _payload(), "", [_tool_call()], [_call(error_code=ws.ERROR_UNAVAILABLE)])
        tool_result = result["conversationState"]["currentMessage"]["userInputMessage"][
            "userInputMessageContext"]["toolResults"][0]
        assert tool_result["status"] == "error"

    def test_history_user_without_other_context_has_no_context_key(self):
        """What it does: a context holding only tools is dropped entirely from the history entry."""
        payload = _payload()
        del payload["conversationState"]["currentMessage"]["userInputMessage"]["userInputMessageContext"]["toolResults"]
        result = ws.build_continuation_payload(payload, "x", [_tool_call()], [_call()])
        assert "userInputMessageContext" not in result["conversationState"]["history"][2]["userInputMessage"]

    def test_creates_history_when_absent(self):
        """What it does: works for a first-turn payload without a history list."""
        payload = _payload()
        del payload["conversationState"]["history"]
        result = ws.build_continuation_payload(payload, "x", [_tool_call()], [_call()])
        assert len(result["conversationState"]["history"]) == 2

    def test_malformed_payload_raises_value_error(self):
        """What it does: refuses to build from a payload without a current message."""
        with pytest.raises(ValueError):
            ws.build_continuation_payload({"conversationState": {}}, "", [], [])

    def test_auto_trim_applies_when_enabled(self, monkeypatch):
        """What it does: oversized continuation payloads are trimmed when AUTO_TRIM_PAYLOAD is on."""
        monkeypatch.setattr(ws.config, "AUTO_TRIM_PAYLOAD", True)
        monkeypatch.setattr(ws.config, "KIRO_MAX_PAYLOAD_BYTES", 10)
        stats = Mock(original_entries=4, final_entries=2, original_bytes=100, final_bytes=10)
        with patch.object(ws, "trim_payload_to_limit", return_value=stats) as trim:
            ws.build_continuation_payload(_payload(), "x", [_tool_call()], [_call()])
        trim.assert_called_once()

    def test_auto_trim_skipped_when_disabled(self, monkeypatch):
        """What it does: no trimming when AUTO_TRIM_PAYLOAD is off."""
        monkeypatch.setattr(ws.config, "AUTO_TRIM_PAYLOAD", False)
        with patch.object(ws, "trim_payload_to_limit") as trim:
            ws.build_continuation_payload(_payload(), "x", [_tool_call()], [_call()])
        trim.assert_not_called()


# ==================================================================================================
# Search execution
# ==================================================================================================

class TestExecuteWebSearches:
    """Tests for running searches through the MCP endpoint."""

    @pytest.mark.asyncio
    async def test_successful_search_builds_summary(self):
        """What it does: maps MCP results to a successful WebSearchCall."""
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api",
                          AsyncMock(return_value=("srvtoolu_abc", _RESULTS))) as mcp:
            calls = await ws.execute_web_searches([_tool_call()], Mock())
        mcp.assert_awaited_once()
        assert mcp.await_args.args[0] == "python 3.14"
        call = calls[0]
        assert call.succeeded and call.tool_use_id == "tu-1" and call.server_tool_use_id == "srvtoolu_abc"
        assert "Python 3.14 released" in call.summary and call.result_items()[0]["url"].endswith("py314")

    @pytest.mark.asyncio
    async def test_mcp_failure_returns_unavailable(self):
        """What it does: an MCP failure becomes an error result instead of an exception."""
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=(None, None))):
            calls = await ws.execute_web_searches([_tool_call()], Mock())
        assert calls[0].error_code == ws.ERROR_UNAVAILABLE
        assert calls[0].result_items() == []
        assert "not performed" in calls[0].summary

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_arguments", ["", "{not json", json.dumps({"query": "   "}),
                                               json.dumps({"query": 42}), json.dumps(["q"])])
    async def test_unusable_query_is_rejected_without_mcp_call(self, raw_arguments):
        """What it does: missing/blank/non-string/malformed queries never reach MCP."""
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock()) as mcp:
            calls = await ws.execute_web_searches([_tool_call(raw_arguments=raw_arguments)], Mock())
        mcp.assert_not_awaited()
        assert calls[0].error_code == ws.ERROR_INVALID_INPUT

    @pytest.mark.asyncio
    async def test_truncated_tool_call_is_rejected(self):
        """What it does: a tool call flagged as truncated is not executed."""
        tool_call = _tool_call()
        tool_call["_truncation_detected"] = True
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock()) as mcp:
            calls = await ws.execute_web_searches([tool_call], Mock())
        mcp.assert_not_awaited()
        assert calls[0].error_code == ws.ERROR_INVALID_INPUT

    @pytest.mark.asyncio
    async def test_missing_tool_use_id_is_assigned(self):
        """What it does: assigns an id when Kiro sent none, so tool use and result still match."""
        tool_call = _tool_call(tool_id="")
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            calls = await ws.execute_web_searches([tool_call], Mock())
        assert calls[0].tool_use_id and tool_call["id"] == calls[0].tool_use_id

    def test_refuse_builds_max_uses_results(self):
        """What it does: refused searches carry max_uses_exceeded and the configured limit."""
        calls = ws.refuse_web_searches([_tool_call(), _tool_call(tool_id="tu-2")], 3)
        assert [c.error_code for c in calls] == [ws.ERROR_MAX_USES] * 2
        assert "3 web search round(s)" in calls[0].summary


# ==================================================================================================
# iter_kiro_events
# ==================================================================================================

class TestIterKiroEventsPassThrough:
    """Behaviour without continuation."""

    @pytest.mark.asyncio
    async def test_without_session_events_pass_through_unchanged(self):
        """What it does: no session means plain parsing, web_search tool_use included."""
        events = [_content("a"), _tool(_tool_call())]
        result = await _collect(_FakeResponse(events), None)
        assert result == events

    @pytest.mark.asyncio
    async def test_client_tool_calls_are_released_after_stream(self):
        """What it does: client tool calls are yielded once the upstream stream ends."""
        session = _session([])
        events = [_tool(_tool_call(name="Read", tool_id="r1")), _content("x")]
        result = await _collect(_FakeResponse(events), session)
        assert [e.type for e in result] == ["content", "tool_use"]
        session.send_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_initial_first_token_timeout_propagates(self):
        """What it does: the outer first-token retry still sees the initial timeout."""
        with pytest.raises(FirstTokenTimeoutError):
            await _collect(_FakeResponse(timeout=True), _session([]))


class TestIterKiroEventsContinuation:
    """Behaviour when the model calls web_search."""

    @pytest.mark.asyncio
    async def test_search_then_continuation_in_one_stream(self):
        """What it does: runs the search and streams the continuation.

        Purpose: core regression; the response must not end right after the search.
        """
        continuation = _FakeResponse([_content("Python 3.14 adds free threading.")])
        session = _session([continuation])
        initial = _FakeResponse([_content("Let me check."), _tool(_tool_call())])

        with patch.object(ws.mcp_tools, "call_kiro_mcp_api",
                          AsyncMock(return_value=("srvtoolu_1", _RESULTS))):
            result = await _collect(initial, session)

        assert [e.type for e in result] == ["content", "web_search", "content"]
        assert result[1].web_search.query == "python 3.14"
        assert result[2].content == "Python 3.14 adds free threading."
        session.send_request.assert_awaited_once()
        sent = session.send_request.await_args.args[0]
        assert sent["conversationState"]["history"][-1]["assistantResponseMessage"]["content"] == "Let me check."
        assert sent["conversationState"]["currentMessage"]["userInputMessage"][
            "userInputMessageContext"]["toolResults"][0]["toolUseId"] == "tu-1"
        assert continuation.closed is True
        assert initial.closed is False  # the caller owns the initial response

    @pytest.mark.asyncio
    async def test_parallel_searches_run_in_one_round(self):
        """What it does: two calls in one response give two events and one continuation."""
        session = _session([_FakeResponse([_content("done")])])
        initial = _FakeResponse([_tool(_tool_call(query="a", tool_id="t1")),
                                 _tool(_tool_call(query="b", tool_id="t2"))])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api",
                          AsyncMock(return_value=("s", _RESULTS))) as mcp:
            result = await _collect(initial, session)
        assert mcp.await_count == 2
        assert [e.web_search.tool_use_id for e in result if e.type == "web_search"] == ["t1", "t2"]
        sent = session.send_request.await_args.args[0]
        results = sent["conversationState"]["currentMessage"]["userInputMessage"]["userInputMessageContext"]["toolResults"]
        assert [r["toolUseId"] for r in results] == ["t1", "t2"]

    @pytest.mark.asyncio
    async def test_continuation_can_end_with_client_tool_call(self):
        """What it does: a client tool call in the continuation reaches the client.

        Purpose: agent loops keep going (stop_reason tool_use) after a search.
        """
        session = _session([_FakeResponse([_content("Reading."), _tool(_tool_call(name="Read", tool_id="r1"))])])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            result = await _collect(_FakeResponse([_tool(_tool_call())]), session)
        assert [e.type for e in result] == ["web_search", "content", "tool_use"]
        assert result[-1].tool_use["function"]["name"] == "Read"

    @pytest.mark.asyncio
    async def test_mixed_round_returns_client_tools_without_continuation(self):
        """What it does: searches run but client tools end the response (client must answer)."""
        session = _session([])
        initial = _FakeResponse([_tool(_tool_call()), _tool(_tool_call(name="Read", tool_id="r1"))])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            result = await _collect(initial, session)
        assert [e.type for e in result] == ["web_search", "tool_use"]
        assert result[1].tool_use["id"] == "r1"
        session.send_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_search_still_continues(self):
        """What it does: an MCP failure is reported to the model, which then answers."""
        session = _session([_FakeResponse([_content("Search failed; from memory...")])])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=(None, None))):
            result = await _collect(_FakeResponse([_tool(_tool_call())]), session)
        assert result[0].web_search.error_code == ws.ERROR_UNAVAILABLE
        assert result[-1].content.startswith("Search failed")
        sent = session.send_request.await_args.args[0]
        assert sent["conversationState"]["currentMessage"]["userInputMessage"][
            "userInputMessageContext"]["toolResults"][0]["status"] == "error"

    @pytest.mark.asyncio
    async def test_multi_round_payload_accumulates_history(self):
        """What it does: a second search round builds on the first continuation payload."""
        session = _session([
            _FakeResponse([_content("More."), _tool(_tool_call(query="b", tool_id="t2"))]),
            _FakeResponse([_content("Final.")]),
        ])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            result = await _collect(_FakeResponse([_tool(_tool_call(tool_id="t1"))]), session)
        assert [e.type for e in result] == ["web_search", "content", "web_search", "content"]
        second = session.send_request.await_args_list[1].args[0]
        tool_uses = [h["assistantResponseMessage"]["toolUses"][0]["toolUseId"]
                     for h in second["conversationState"]["history"] if "assistantResponseMessage" in h
                     and h["assistantResponseMessage"].get("toolUses")]
        assert tool_uses == ["t1", "t2"]

    @pytest.mark.asyncio
    async def test_loop_is_bounded_by_max_continuations(self):
        """What it does: a model that never stops searching is cut off.

        Purpose: 1 executed round, then a refusal notice round, then calls are dropped.
        """
        def always_search(tool_id: str) -> _FakeResponse:
            return _FakeResponse([_tool(_tool_call(tool_id=tool_id))])

        session = _session([always_search("t2"), always_search("t3")], max_continuations=1)
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))) as mcp:
            result = await _collect(always_search("t1"), session)

        assert mcp.await_count == 1
        codes = [e.web_search.error_code for e in result if e.type == "web_search"]
        assert codes == [None, ws.ERROR_MAX_USES]
        assert session.send_request.await_count == 2
        assert not [e for e in result if e.type == "tool_use"]

    @pytest.mark.asyncio
    async def test_zero_continuations_refuses_every_search(self):
        """What it does: max_continuations=0 never runs MCP but still lets the model answer."""
        session = _session([_FakeResponse([_content("answer")])], max_continuations=0)
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock()) as mcp:
            result = await _collect(_FakeResponse([_tool(_tool_call())]), session)
        mcp.assert_not_awaited()
        assert result[0].web_search.error_code == ws.ERROR_MAX_USES
        assert result[-1].content == "answer"

    @pytest.mark.asyncio
    async def test_continuation_http_error_raises_non_retryable(self):
        """What it does: a non-200 continuation becomes a readable, non-retryable error."""
        failed = _FakeResponse(status_code=400, body=b'{"message":"Improperly formed request."}')
        session = _session([failed])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            with pytest.raises(UpstreamStreamError) as excinfo:
                await _collect(_FakeResponse([_tool(_tool_call())]), session)
        assert excinfo.value.is_retryable is False
        assert "HTTP 400" in str(excinfo.value)
        assert failed.closed is True

    @pytest.mark.asyncio
    async def test_continuation_first_token_timeout_is_retried(self):
        """What it does: a continuation that never starts is re-sent, not restarted from scratch."""
        slow = _FakeResponse(timeout=True)
        good = _FakeResponse([_content("ok")])
        session = _session([slow, good])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            result = await _collect(_FakeResponse([_tool(_tool_call())]), session)
        assert result[-1].content == "ok"
        assert session.send_request.await_count == 2
        assert slow.closed and good.closed
        first, second = (c.args[0] for c in session.send_request.await_args_list)
        assert first == second

    @pytest.mark.asyncio
    async def test_continuation_timeout_exhaustion_raises(self):
        """What it does: gives up after first_token_max_retries attempts."""
        session = _session([_FakeResponse(timeout=True), _FakeResponse(timeout=True)],
                           first_token_max_retries=2)
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            with pytest.raises(UpstreamStreamError) as excinfo:
                await _collect(_FakeResponse([_tool(_tool_call())]), session)
        assert excinfo.value.is_retryable is False
        assert session.send_request.await_count == 2

    @pytest.mark.asyncio
    async def test_early_close_closes_continuation_response(self):
        """What it does: a client disconnect mid-continuation releases the upstream response."""
        continuation = _FakeResponse([_content("one"), _content("two")])
        session = _session([continuation])
        with patch.object(ws.mcp_tools, "call_kiro_mcp_api", AsyncMock(return_value=("s", _RESULTS))):
            generator = ws.iter_kiro_events(_FakeResponse([_tool(_tool_call())]), session, 1.0,
                                            parse=_fake_parse)
            seen = []
            async for event in generator:
                seen.append(event.type)
                if event.type == "content":
                    break
            await generator.aclose()
        assert seen == ["web_search", "content"]
        assert continuation.closed is True


# ==================================================================================================
# Session defaults and helpers
# ==================================================================================================

class TestSessionAndHelpers:
    """Tests for configuration defaults and text interleaving helpers."""

    def test_session_uses_config_defaults(self, monkeypatch):
        """What it does: unset limits come from config; retries are at least 1."""
        monkeypatch.setattr(ws.config, "WEB_SEARCH_MAX_CONTINUATIONS", 7)
        monkeypatch.setattr(ws.config, "FIRST_TOKEN_MAX_RETRIES", 0)
        session = ws.WebSearchSession(payload={}, send_request=AsyncMock(), auth_manager=Mock())
        assert session.max_continuations == 7
        assert session.first_token_max_retries == 1

    def test_session_clamps_negative_limit(self):
        """What it does: a negative explicit limit is treated as 0."""
        session = ws.WebSearchSession(payload={}, send_request=AsyncMock(), auth_manager=Mock(),
                                      max_continuations=-3)
        assert session.max_continuations == 0

    @pytest.mark.parametrize(("text", "offsets", "expected"), [
        ("abcdef", [], ["abcdef"]),
        ("abcdef", [2], ["ab", "cdef"]),
        ("abcdef", [0], ["", "abcdef"]),
        ("abcdef", [6], ["abcdef", ""]),
        ("abcdef", [2, 4], ["ab", "cd", "ef"]),
        ("abc", [10], ["abc", ""]),
        ("abcdef", [4, 2], ["abcd", "", "ef"]),
    ])
    def test_split_text_at_offsets(self, text, offsets, expected):
        """What it does: splits at offsets, clamping out-of-range and decreasing offsets."""
        assert ws.split_text_at_offsets(text, offsets) == expected

    def test_group_web_searches_merges_same_offset(self):
        """What it does: searches from one round (same offset) are grouped together."""
        a, b, c = _call("a"), _call("b"), _call("c")
        offsets, groups = ws.group_web_searches([(3, a), (3, b), (9, c)])
        assert offsets == [3, 9]
        assert groups == [[a, b], [c]]
        assert ws.group_web_searches([]) == ([], [])


class TestBuildContinuationPayloadCliProfile:
    """Continuation payloads follow the kiro-cli shape in the cli profile."""

    def test_cli_shape(self, cli_client_profile):
        """What it does: history entry drops modelId/envState; tool turns are empty; envState stays current."""
        payload = _payload()
        message = payload["conversationState"]["currentMessage"]["userInputMessage"]
        message["origin"] = "KIRO_CLI"
        message["userInputMessageContext"]["envState"] = {"operatingSystem": "linux"}
        ws.inject_web_search_tool(payload)

        result = ws.build_continuation_payload(payload, "", [_tool_call()], [_call()])

        history = result["conversationState"]["history"]
        moved = history[-2]["userInputMessage"]
        assert "modelId" not in moved and "envState" not in moved["userInputMessageContext"]
        assistant = history[-1]["assistantResponseMessage"]
        assert assistant["content"] == "" and assistant["messageId"]
        current = result["conversationState"]["currentMessage"]["userInputMessage"]
        assert current["content"] == ""
        assert current["origin"] == "KIRO_CLI" and current["modelId"] == "claude-opus-4.8"
        assert current["userInputMessageContext"]["envState"] == {"operatingSystem": "linux"}
