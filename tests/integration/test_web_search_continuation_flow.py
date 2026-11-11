# -*- coding: utf-8 -*-

"""Cross-surface integration tests for gateway web_search continuation (Path B).

Regression context: after the model called the gateway-injected ``web_search`` tool,
the gateway showed the search results and ended the response (``end_turn`` /
``finish_reason=stop``). The model never received the results, and agent clients
such as Claude Code stopped after every search.

These tests drive the full FastAPI app (routes, shared executor, real
``KiroHttpClient.request_with_retry``, real AWS event-stream parser, and every
formatter). Only the HTTP transport and the MCP search call are mocked. For OpenAI
Chat, OpenAI Responses and Anthropic Messages in streaming and non-streaming modes
they assert that:

* the search is executed and shown in the surface's native shape;
* a continuation request carries the model's tool call and the search result;
* the model's continuation is returned in the same response with the right stop signal.

No real network or credentials are used.
"""

import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient


_QUERY = "python 3.14 release"
_SEARCH_RESULTS = {
    "results": [
        {"title": "Python 3.14 released", "url": "https://example.com/py314",
         "snippet": "Python 3.14 ships an official free-threaded build."},
    ],
    "totalResults": 1,
    "query": _QUERY,
}

_BEFORE_TEXT = "Let me look that up."
_ANSWER_TEXT = "Python 3.14 adds an official free-threaded build."

# Round 1: the model writes a sentence, then calls web_search.
_ROUND_ONE = [
    json.dumps({"content": _BEFORE_TEXT}).encode(),
    json.dumps({"name": "web_search", "toolUseId": "tooluse_ws1",
                "input": {"query": _QUERY}, "stop": True}).encode(),
    b'{"contextUsagePercentage":10.0}',
]
# Round 2 (continuation): the model answers from the results.
_ROUND_TWO = [
    json.dumps({"content": _ANSWER_TEXT}).encode(),
    b'{"contextUsagePercentage":12.0}',
]
# Round 2 variant: the model continues with a client tool call.
_ROUND_TWO_CLIENT_TOOL = [
    json.dumps({"content": "Now I will read the file."}).encode(),
    json.dumps({"name": "get_weather", "toolUseId": "tooluse_read1",
                "input": {"location": "London"}, "stop": True}).encode(),
    b'{"contextUsagePercentage":12.0}',
]

_CLIENT_TOOL_OPENAI = {
    "type": "function",
    "function": {"name": "get_weather", "description": "Get weather",
                 "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}},
}
_CLIENT_TOOL_RESPONSES = {
    "type": "function", "name": "get_weather", "description": "Get weather",
    "parameters": {"type": "object", "properties": {"location": {"type": "string"}}},
}
_CLIENT_TOOL_ANTHROPIC = {
    "name": "get_weather", "description": "Get weather",
    "input_schema": {"type": "object", "properties": {"location": {"type": "string"}}},
}


def _stream_response(chunks: List[bytes]) -> AsyncMock:
    """Build a fake HTTP 200 streaming Kiro response."""
    response = AsyncMock(spec=httpx.Response)
    response.status_code = 200

    async def iter_bytes() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    response.aiter_bytes = iter_bytes
    response.aclose = AsyncMock()
    return response


@contextmanager
def _kiro_transport(rounds: List[List[bytes]]) -> Iterator[Tuple[AsyncMock, List[Dict[str, Any]], AsyncMock]]:
    """Mock the Kiro transport and the MCP search.

    Args:
        rounds: Byte chunks for each upstream response, in request order.

    Yields:
        (transport, sent_payloads, mcp_mock)
    """
    sent_payloads: List[Dict[str, Any]] = []
    responses = [_stream_response(chunks) for chunks in rounds]

    def build_request(method: str, url: str, **kwargs: Any) -> Mock:
        sent_payloads.append(json.loads(kwargs["content"]))
        return Mock()

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=build_request)
    transport.send = AsyncMock(side_effect=responses)

    mcp = AsyncMock(return_value=("srvtoolu_test0001", _SEARCH_RESULTS))
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        with patch("kiro.mcp_tools.call_kiro_mcp_api", mcp):
            yield transport, sent_payloads, mcp


def _sse_payloads(text: str) -> List[Dict[str, Any]]:
    """Parse ``data:`` lines of an SSE body (ignores [DONE])."""
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def _assert_continuation_payload(sent: List[Dict[str, Any]]) -> None:
    """The second request must carry the search as tool use + tool result."""
    assert len(sent) == 2
    first_tools = [t["toolSpecification"]["name"] for t in
                   sent[0]["conversationState"]["currentMessage"]["userInputMessage"]
                   ["userInputMessageContext"]["tools"]]
    assert "web_search" in first_tools

    state = sent[1]["conversationState"]
    assistant = state["history"][-1]["assistantResponseMessage"]
    assert assistant["content"] == _BEFORE_TEXT
    assert assistant["toolUses"] == [
        {"name": "web_search", "input": {"query": _QUERY}, "toolUseId": "tooluse_ws1"}]
    current = state["currentMessage"]["userInputMessage"]
    tool_result = current["userInputMessageContext"]["toolResults"][0]
    assert tool_result["toolUseId"] == "tooluse_ws1"
    assert tool_result["status"] == "success"
    assert "Python 3.14 released" in tool_result["content"][0]["text"]
    assert "web_search" in [t["toolSpecification"]["name"] for t in
                            current["userInputMessageContext"]["tools"]]


def _headers(api_key: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


# ==================================================================================================
# Six-case matrix: search, continue, answer
# ==================================================================================================

class TestWebSearchContinuationMatrix:
    """Every API surface and mode continues after a gateway search."""

    def test_anthropic_streaming(self, test_client, valid_proxy_api_key):
        """Anthropic stream: text, server_tool_use, web_search_tool_result, answer, end_turn."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO]) as (_t, sent, mcp):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 256, "stream": True,
                "messages": [{"role": "user", "content": "What is new in Python 3.14?"}]})

        assert response.status_code == 200, response.text
        mcp.assert_awaited_once()
        _assert_continuation_payload(sent)
        events = _sse_payloads(response.text)
        starts = [e["content_block"]["type"] for e in events if e["type"] == "content_block_start"]
        assert starts == ["text", "server_tool_use", "web_search_tool_result", "text"]
        indexes = [e["index"] for e in events if e["type"] == "content_block_start"]
        assert indexes == [0, 1, 2, 3]
        result_block = [e for e in events if e["type"] == "content_block_start"][2]["content_block"]
        assert result_block["tool_use_id"] == "srvtoolu_test0001"
        assert result_block["content"][0]["url"] == "https://example.com/py314"
        text = "".join(e["delta"].get("text", "") for e in events if e["type"] == "content_block_delta")
        assert _BEFORE_TEXT in text and _ANSWER_TEXT in text
        message_delta = [e for e in events if e["type"] == "message_delta"][-1]
        assert message_delta["delta"]["stop_reason"] == "end_turn"
        assert message_delta["usage"]["server_tool_use"] == {"web_search_requests": 1}
        assert events[-1]["type"] == "message_stop"

    def test_anthropic_non_streaming(self, test_client, valid_proxy_api_key):
        """Anthropic JSON: blocks interleaved in order, end_turn, search counted in usage."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO]) as (_t, sent, _mcp):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 256, "stream": False,
                "messages": [{"role": "user", "content": "What is new in Python 3.14?"}]})

        assert response.status_code == 200, response.text
        _assert_continuation_payload(sent)
        body = response.json()
        assert [b["type"] for b in body["content"]] == [
            "text", "server_tool_use", "web_search_tool_result", "text"]
        assert body["content"][0]["text"] == _BEFORE_TEXT
        assert body["content"][1]["input"] == {"query": _QUERY}
        assert body["content"][3]["text"] == _ANSWER_TEXT
        assert body["stop_reason"] == "end_turn"
        assert body["usage"]["server_tool_use"] == {"web_search_requests": 1}

    def test_openai_chat_streaming(self, test_client, valid_proxy_api_key):
        """Chat stream: summary shown as content, then the answer, finish_reason=stop."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO]) as (_t, sent, _mcp):
            response = test_client.post("/v1/chat/completions", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "stream": True,
                "messages": [{"role": "user", "content": "What is new in Python 3.14?"}]})

        assert response.status_code == 200, response.text
        _assert_continuation_payload(sent)
        chunks = _sse_payloads(response.text)
        content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
        assert content.index(_BEFORE_TEXT) < content.index("Python 3.14 released") < content.index(_ANSWER_TEXT)
        assert not any("tool_calls" in c["choices"][0]["delta"] for c in chunks if c.get("choices"))
        finish = [c["choices"][0]["finish_reason"] for c in chunks if c.get("choices") and c["choices"][0]["finish_reason"]]
        assert finish == ["stop"]

    def test_openai_chat_non_streaming(self, test_client, valid_proxy_api_key):
        """Chat JSON: one message containing summary and answer, no tool_calls."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO]) as (_t, sent, _mcp):
            response = test_client.post("/v1/chat/completions", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "stream": False,
                "messages": [{"role": "user", "content": "What is new in Python 3.14?"}]})

        assert response.status_code == 200, response.text
        _assert_continuation_payload(sent)
        choice = response.json()["choices"][0]
        assert choice["finish_reason"] == "stop"
        assert "tool_calls" not in choice["message"]
        assert "Python 3.14 released" in choice["message"]["content"]
        assert choice["message"]["content"].endswith(_ANSWER_TEXT)

    def test_openai_responses_streaming(self, test_client, valid_proxy_api_key):
        """Responses stream: message, web_search_call, message; completed."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO]) as (_t, sent, _mcp):
            response = test_client.post("/v1/responses", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "stream": True, "input": "What is new in Python 3.14?"})

        assert response.status_code == 200, response.text
        _assert_continuation_payload(sent)
        events = _sse_payloads(response.text)
        added = [e["item"]["type"] for e in events if e["type"] == "response.output_item.added"]
        assert added == ["message", "web_search_call", "message"]
        types = [e["type"] for e in events]
        assert types.index("response.web_search_call.searching") < types.index("response.web_search_call.completed")
        sequence = [e["sequence_number"] for e in events]
        assert sequence == sorted(sequence) and len(set(sequence)) == len(sequence)
        completed = [e for e in events if e["type"] == "response.completed"][0]["response"]
        assert completed["status"] == "completed"
        assert [i["type"] for i in completed["output"]] == ["message", "web_search_call", "message"]
        ws_item = completed["output"][1]
        assert ws_item["status"] == "completed"
        assert ws_item["action"] == {"type": "search", "query": _QUERY,
                                     "sources": [{"type": "url", "url": "https://example.com/py314"}]}
        assert completed["output_text"] == _BEFORE_TEXT + _ANSWER_TEXT
        output_indexes = [e["output_index"] for e in events if e["type"] == "response.output_item.added"]
        assert output_indexes == [0, 1, 2]

    def test_openai_responses_non_streaming(self, test_client, valid_proxy_api_key):
        """Responses JSON: message, web_search_call, message."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO]) as (_t, sent, _mcp):
            response = test_client.post("/v1/responses", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "stream": False, "input": "What is new in Python 3.14?"})

        assert response.status_code == 200, response.text
        _assert_continuation_payload(sent)
        body = response.json()
        assert body["status"] == "completed"
        assert [i["type"] for i in body["output"]] == ["message", "web_search_call", "message"]
        assert body["output"][0]["content"][0]["text"] == _BEFORE_TEXT
        assert body["output"][2]["content"][0]["text"] == _ANSWER_TEXT


# ==================================================================================================
# Agent loop keeps going: continuation ends with a client tool call
# ==================================================================================================

class TestContinuationEndsWithClientTool:
    """After a search, a client tool call must reach the client with a tool stop signal."""

    def test_anthropic_streaming_stop_reason_tool_use(self, test_client, valid_proxy_api_key):
        """Regression: Claude Code continues because stop_reason is tool_use, not end_turn."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO_CLIENT_TOOL]) as (_t, _sent, _mcp):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 256, "stream": True,
                "tools": [_CLIENT_TOOL_ANTHROPIC],
                "messages": [{"role": "user", "content": "Weather after checking news?"}]})

        events = _sse_payloads(response.text)
        tool_blocks = [e["content_block"] for e in events
                       if e["type"] == "content_block_start" and e["content_block"]["type"] == "tool_use"]
        assert [b["name"] for b in tool_blocks] == ["get_weather"]
        assert [e for e in events if e["type"] == "message_delta"][-1]["delta"]["stop_reason"] == "tool_use"

    def test_anthropic_non_streaming_stop_reason_tool_use(self, test_client, valid_proxy_api_key):
        """Non-streaming Anthropic returns the client tool and stop_reason tool_use."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO_CLIENT_TOOL]) as (_t, _sent, _mcp):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 256, "stream": False,
                "tools": [_CLIENT_TOOL_ANTHROPIC],
                "messages": [{"role": "user", "content": "Weather after checking news?"}]})

        body = response.json()
        assert body["stop_reason"] == "tool_use"
        assert [b["name"] for b in body["content"] if b["type"] == "tool_use"] == ["get_weather"]

    @pytest.mark.parametrize("stream", [True, False], ids=["streaming", "non-streaming"])
    def test_openai_chat_finish_reason_tool_calls(self, test_client, valid_proxy_api_key, stream):
        """Chat returns only the client tool call with finish_reason tool_calls."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO_CLIENT_TOOL]) as (_t, _sent, _mcp):
            response = test_client.post("/v1/chat/completions", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "stream": stream, "tools": [_CLIENT_TOOL_OPENAI],
                "messages": [{"role": "user", "content": "Weather after checking news?"}]})

        if stream:
            chunks = _sse_payloads(response.text)
            names = [tc["function"]["name"] for c in chunks if c.get("choices")
                     for tc in c["choices"][0]["delta"].get("tool_calls", [])]
            finish = [c["choices"][0]["finish_reason"] for c in chunks
                      if c.get("choices") and c["choices"][0]["finish_reason"]]
        else:
            choice = response.json()["choices"][0]
            names = [tc["function"]["name"] for tc in choice["message"]["tool_calls"]]
            finish = [choice["finish_reason"]]
        assert names == ["get_weather"]
        assert finish == ["tool_calls"]

    @pytest.mark.parametrize("stream", [True, False], ids=["streaming", "non-streaming"])
    def test_openai_responses_function_call(self, test_client, valid_proxy_api_key, stream):
        """Responses returns the client function_call after the web_search_call."""
        with _kiro_transport([_ROUND_ONE, _ROUND_TWO_CLIENT_TOOL]) as (_t, _sent, _mcp):
            response = test_client.post("/v1/responses", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "stream": stream, "tools": [_CLIENT_TOOL_RESPONSES],
                "input": "Weather after checking news?"})

        if stream:
            events = _sse_payloads(response.text)
            output = [e for e in events if e["type"] == "response.completed"][0]["response"]["output"]
        else:
            output = response.json()["output"]
        assert [i["type"] for i in output] == ["message", "web_search_call", "message", "function_call"]
        assert output[-1]["name"] == "get_weather"


# ==================================================================================================
# Configuration and ownership
# ==================================================================================================

class TestWebSearchConfiguration:
    """Injection is configurable and never hijacks a client-owned tool."""

    def test_disabled_does_not_inject(self, test_client, valid_proxy_api_key, monkeypatch):
        """WEB_SEARCH_ENABLED=false sends no web_search tool and makes one request."""
        monkeypatch.setattr("kiro.config.WEB_SEARCH_ENABLED", False)
        with _kiro_transport([_ROUND_TWO]) as (transport, sent, mcp):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 64, "stream": False,
                "messages": [{"role": "user", "content": "hi"}]})

        assert response.status_code == 200, response.text
        context = sent[0]["conversationState"]["currentMessage"]["userInputMessage"].get(
            "userInputMessageContext", {})
        assert "web_search" not in [t["toolSpecification"]["name"] for t in context.get("tools", [])]
        assert transport.send.await_count == 1
        mcp.assert_not_awaited()

    def test_client_owned_web_search_is_passed_through(self, test_client, valid_proxy_api_key):
        """A client tool named web_search is returned to the client, not executed."""
        client_tool = {"name": "web_search", "description": "Client search",
                       "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}}}
        with _kiro_transport([_ROUND_ONE]) as (transport, _sent, mcp):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 64, "stream": False,
                "tools": [client_tool], "messages": [{"role": "user", "content": "search"}]})

        body = response.json()
        assert body["stop_reason"] == "tool_use"
        assert [b["name"] for b in body["content"] if b["type"] == "tool_use"] == ["web_search"]
        mcp.assert_not_awaited()
        assert transport.send.await_count == 1


class TestWebSearchContinuationErrors:
    """Continuation failures surface readable errors on every surface."""

    @staticmethod
    def _failing_transport():
        failed = AsyncMock(spec=httpx.Response)
        failed.status_code = 400
        failed.headers = {"x-amzn-requestid": "req-1"}
        failed.aread = AsyncMock(return_value=b'{"message":"Improperly formed request."}')
        failed.aclose = AsyncMock()
        return failed

    def test_non_streaming_continuation_failure_returns_502(self, test_client, valid_proxy_api_key):
        """Non-streaming: a failed continuation maps to 502 with an explanation."""
        failed = self._failing_transport()
        with _kiro_transport([_ROUND_ONE]) as (transport, _sent, _mcp):
            transport.send.side_effect = [_stream_response(_ROUND_ONE), failed]
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 64, "stream": False,
                "messages": [{"role": "user", "content": "search"}]})

        assert response.status_code == 502
        assert "continue after the web search" in response.text
        failed.aclose.assert_awaited()
        assert transport.send.await_count == 2  # not retried from scratch

    def test_streaming_continuation_failure_emits_error_event(self, clean_app, valid_proxy_api_key):
        """Streaming: the search is shown, then an error event ends the stream."""
        from fastapi.testclient import TestClient

        failed = self._failing_transport()
        with _kiro_transport([_ROUND_ONE]) as (transport, _sent, _mcp), \
                TestClient(clean_app, raise_server_exceptions=False) as client:
            transport.send.side_effect = [_stream_response(_ROUND_ONE), failed]
            response = client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json={
                "model": "claude-sonnet-4-5", "max_tokens": 64, "stream": True,
                "messages": [{"role": "user", "content": "search"}]})

        events = _sse_payloads(response.text)
        assert any(e.get("type") == "web_search_tool_result" for e in
                   (x.get("content_block", {}) for x in events))
        errors = [e for e in events if e.get("type") == "error"]
        assert errors and "continue after the web search" in errors[0]["error"]["message"]
