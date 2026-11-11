# -*- coding: utf-8 -*-

"""Cross-surface integration tests for the content of tool-result turns.

Regression context: in agent loops (Claude Code), every user turn that only carries
tool results was sent to Kiro with the text "(empty placeholder)". Models read it
as an empty user message, answered "empty placeholder message, no new instruction",
and sometimes ended the loop. Tool-result turns now carry the neutral label
"(tool results attached)"; plain empty turns keep the placeholder, which newer
Kiro models require.

These tests drive the full app for OpenAI Chat, OpenAI Responses and Anthropic
Messages in streaming and non-streaming modes and inspect the payload sent to Kiro.
Only the HTTP transport is mocked; no real network or credentials are used.
"""

import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient

_LABEL = "(tool results attached)"
_PLACEHOLDER = "(empty placeholder)"


@contextmanager
def _capture_payloads() -> Iterator[List[Dict[str, Any]]]:
    """Mock the Kiro transport with a short successful reply; yield sent payloads."""
    sent: List[Dict[str, Any]] = []

    def build_request(method: str, url: str, **kwargs: Any) -> Mock:
        sent.append(json.loads(kwargs["content"]))
        return Mock()

    def make_response(*_args: Any, **_kwargs: Any) -> AsyncMock:
        response = AsyncMock(spec=httpx.Response)
        response.status_code = 200

        async def iter_bytes() -> AsyncIterator[bytes]:
            yield b'{"content":"Next step."}'
            yield b'{"contextUsagePercentage":1.0}'

        response.aiter_bytes = iter_bytes
        response.aclose = AsyncMock()
        return response

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=build_request)
    transport.send = AsyncMock(side_effect=make_response)
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        yield sent


_CHAT_TOOL = {"type": "function", "function": {
    "name": "read_file", "description": "Read a file",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}
_RESP_TOOL = {"type": "function", "name": "read_file", "description": "Read a file",
              "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}
_ANTH_TOOL = {"name": "read_file", "description": "Read a file",
              "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}


def _body(endpoint: str, stream: bool) -> Dict[str, Any]:
    """Two agent-loop rounds: ask, tool call, result, tool call, result (current)."""
    if endpoint == "/v1/chat/completions":
        def call(i: str) -> Dict[str, Any]:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": i, "type": "function", "function": {"name": "read_file", "arguments": '{"path": "/a"}'}}]}
        return {"model": "claude-sonnet-4-5", "stream": stream, "tools": [_CHAT_TOOL], "messages": [
            {"role": "user", "content": "Read /a then /b"},
            call("t1"), {"role": "tool", "tool_call_id": "t1", "content": "alpha"},
            call("t2"), {"role": "tool", "tool_call_id": "t2", "content": "bravo"},
        ]}
    if endpoint == "/v1/responses":
        def call(i: str) -> Dict[str, Any]:
            return {"type": "function_call", "call_id": i, "name": "read_file", "arguments": '{"path": "/a"}'}
        return {"model": "claude-sonnet-4-5", "stream": stream, "tools": [_RESP_TOOL], "input": [
            {"role": "user", "content": "Read /a then /b"},
            call("t1"), {"type": "function_call_output", "call_id": "t1", "output": "alpha"},
            call("t2"), {"type": "function_call_output", "call_id": "t2", "output": "bravo"},
        ]}

    def call(i: str) -> Dict[str, Any]:
        return {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "read_file",
                                                  "input": {"path": "/a"}}]}

    def result(i: str, text: str) -> Dict[str, Any]:
        return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": text}]}
    return {"model": "claude-sonnet-4-5", "max_tokens": 64, "stream": stream, "tools": [_ANTH_TOOL],
            "messages": [{"role": "user", "content": "Read /a then /b"},
                         call("t1"), result("t1", "alpha"), call("t2"), result("t2", "bravo")]}


_SURFACES = [
    ("/v1/chat/completions", False), ("/v1/chat/completions", True),
    ("/v1/responses", False), ("/v1/responses", True),
    ("/v1/messages", False), ("/v1/messages", True),
]
_IDS = ["chat-nonstreaming", "chat-streaming", "responses-nonstreaming", "responses-streaming",
        "messages-nonstreaming", "messages-streaming"]


@pytest.mark.usefixtures("ide_client_profile")
@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_tool_result_turns_are_labelled_on_every_surface(test_client, valid_proxy_api_key, endpoint, stream):
    """What it does: current and historical tool-result turns carry the label, not the placeholder.

    Purpose: the same agent-loop conversation must reach Kiro identically from all
    API surfaces and modes.
    """
    with _capture_payloads() as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=_body(endpoint, stream))

    assert response.status_code == 200, response.text
    assert len(sent) == 1
    state = sent[0]["conversationState"]

    current = state["currentMessage"]["userInputMessage"]
    assert current["content"].endswith(_LABEL)
    assert _PLACEHOLDER not in current["content"]
    assert current["userInputMessageContext"]["toolResults"][0]["toolUseId"] == "t2"

    history_users = [h["userInputMessage"] for h in state["history"] if "userInputMessage" in h]
    tool_turns = [u for u in history_users if u.get("userInputMessageContext", {}).get("toolResults")]
    assert [u["content"] for u in tool_turns] == [_LABEL]

    # Assistant tool-call turns stay non-empty (empty content can trigger a Kiro refusal).
    assistants = [h["assistantResponseMessage"] for h in state["history"] if "assistantResponseMessage" in h]
    assert [a["content"] for a in assistants] == [_PLACEHOLDER, _PLACEHOLDER]
    assert all(a.get("toolUses") for a in assistants)


@pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
@pytest.mark.parametrize("profile", ["ide", "cli"])
def test_plain_empty_user_turn_keeps_placeholder(test_client, valid_proxy_api_key, stream, profile, monkeypatch):
    """What it does: an empty user turn without tool results still uses the placeholder (both profiles)."""
    monkeypatch.setattr("kiro.config.KIRO_CLIENT_PROFILE", profile)
    body = {"model": "claude-sonnet-4-5", "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                         {"role": "user", "content": [{"type": "text", "text": ""}]}]}
    with _capture_payloads() as sent:
        response = test_client.post("/v1/messages", headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=body)

    assert response.status_code == 200, response.text
    content = sent[0]["conversationState"]["currentMessage"]["userInputMessage"]["content"]
    assert content.endswith(_PLACEHOLDER)
    assert _LABEL not in content
