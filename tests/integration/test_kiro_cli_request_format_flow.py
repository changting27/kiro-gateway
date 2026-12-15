# -*- coding: utf-8 -*-

"""Cross-surface integration tests: generation requests match the kiro-cli wire format.

Reference: a GenerateAssistantResponse request captured from kiro-cli 2.32.0
(2026-11-11) for a one-tool conversation. The gateway previously sent the Kiro IDE
shape (AI_EDITOR origin, IDE user agent, modelId on every history entry, the
system prompt merged into the first user message, placeholder text on tool turns,
thinking hints instead of the effort field).

For OpenAI Chat, OpenAI Responses and Anthropic Messages in streaming and
non-streaming modes these tests drive the full app and check the headers and the
payload sent to Kiro. Only the HTTP transport is mocked.
"""

import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient

_SYSTEM = "You are a coding agent."


@contextmanager
def _capture() -> Iterator[List[Tuple[Dict[str, str], Dict[str, Any]]]]:
    """Mock the transport; yield (headers, payload) pairs of generation requests."""
    sent: List[Tuple[Dict[str, str], Dict[str, Any]]] = []

    def build_request(method: str, url: str, **kwargs: Any) -> Mock:
        sent.append((kwargs["headers"], json.loads(kwargs["content"])))
        return Mock()

    def make_response(*_args: Any, **_kwargs: Any) -> AsyncMock:
        response = AsyncMock(spec=httpx.Response)
        response.status_code = 200

        async def iter_bytes() -> AsyncIterator[bytes]:
            yield b'{"content":"Done."}'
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


def _body(endpoint: str, stream: bool, model: str, effort: str) -> Dict[str, Any]:
    """System prompt, user ask, one tool call, its result (current), with an effort setting."""
    if endpoint == "/v1/chat/completions":
        # OpenAI's reasoning_effort has no "max"; xhigh is its top level.
        chat_effort = "xhigh" if effort == "max" else effort
        return {"model": model, "stream": stream, "reasoning_effort": chat_effort,
                "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read",
                                                            "parameters": {"type": "object"}}}],
                "messages": [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": "Read /a"},
                    {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "t1", "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "/a"}'}}]},
                    {"role": "tool", "tool_call_id": "t1", "content": "alpha"}]}
    if endpoint == "/v1/responses":
        return {"model": model, "stream": stream, "instructions": _SYSTEM, "reasoning": {"effort": effort},
                "tools": [{"type": "function", "name": "read_file", "description": "Read",
                           "parameters": {"type": "object"}}],
                "input": [
                    {"role": "user", "content": "Read /a"},
                    {"type": "function_call", "call_id": "t1", "name": "read_file", "arguments": '{"path": "/a"}'},
                    {"type": "function_call_output", "call_id": "t1", "output": "alpha"}]}
    return {"model": model, "max_tokens": 64, "stream": stream, "system": _SYSTEM,
            "output_config": {"effort": effort}, "thinking": {"type": "adaptive"},
            "tools": [{"name": "read_file", "description": "Read", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "Read /a"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "read_file",
                                                   "input": {"path": "/a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "alpha"}]}]}


_SURFACES = [
    ("/v1/chat/completions", False), ("/v1/chat/completions", True),
    ("/v1/responses", False), ("/v1/responses", True),
    ("/v1/messages", False), ("/v1/messages", True),
]
_IDS = ["chat-nonstreaming", "chat-streaming", "responses-nonstreaming", "responses-streaming",
        "messages-nonstreaming", "messages-streaming"]


@pytest.fixture
def native_shape(monkeypatch):
    """cli profile without gateway prompt additions (the configuration that matches kiro-cli)."""
    monkeypatch.setattr("kiro.config.KIRO_CLIENT_PROFILE", "cli")
    monkeypatch.setattr("kiro.converters_core.FAKE_REASONING_ENABLED", False)
    monkeypatch.setattr("kiro.config.WEB_SEARCH_ENABLED", False)


@pytest.mark.usefixtures("native_shape")
@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_request_matches_kiro_cli_shape(test_client, valid_proxy_api_key, endpoint, stream, monkeypatch):
    """What it does: headers and payload skeleton equal the captured kiro-cli request."""
    monkeypatch.setattr("kiro.converters_core.get_truncation_recovery_system_addition", lambda: "")
    with _capture() as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=_body(endpoint, stream, "claude-opus-4.8", "max"))

    assert response.status_code == 200, response.text
    assert len(sent) == 1
    headers, payload = sent[0]

    assert "AmazonQ-For-CLI" in headers["User-Agent"] and "KiroIDE" not in headers["User-Agent"]
    assert headers["x-amzn-codewhisperer-optout"] == "false"
    assert headers["x-kiro-attempt"] == "1;max=3"
    assert "x-amzn-kiro-agent-mode" not in headers

    state = payload["conversationState"]
    assert state["agentTaskType"] == "vibe"
    assert state["chatTriggerType"] == "MANUAL"
    expected_effort = "xhigh" if endpoint == "/v1/chat/completions" else "max"
    assert payload["additionalModelRequestFields"] == {"output_config": {"effort": expected_effort}}

    history = state["history"]
    # System prompt as its own exchange, user text unmodified.
    assert history[0] == {"userInputMessage": {"content": _SYSTEM, "origin": "KIRO_CLI"}}
    assert history[1] == {"assistantResponseMessage": {"content": "I will follow these instructions."}}
    assert history[2] == {"userInputMessage": {"content": "Read /a", "origin": "KIRO_CLI"}}
    tool_turn = history[3]["assistantResponseMessage"]
    assert tool_turn["content"] == ""
    assert tool_turn["messageId"]
    assert tool_turn["toolUses"] == [{"name": "read_file", "input": {"path": "/a"}, "toolUseId": "t1"}]
    assert len(history) == 4

    current = state["currentMessage"]["userInputMessage"]
    assert current["content"] == ""
    assert current["origin"] == "KIRO_CLI"
    assert current["modelId"] == "claude-opus-4.8"
    context = current["userInputMessageContext"]
    assert context["envState"] == {"operatingSystem": "linux"}
    assert context["toolResults"][0]["toolUseId"] == "t1"
    assert [t["toolSpecification"]["name"] for t in context["tools"]] == ["read_file"]
    for entry in history:
        assert "modelId" not in entry.get("userInputMessage", {})


@pytest.mark.usefixtures("native_shape")
@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_effort_not_sent_to_models_that_reject_it(test_client, valid_proxy_api_key, endpoint, stream):
    """What it does: Claude 4.5 and older never get additionalModelRequestFields (Kiro returns 400)."""
    with _capture() as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=_body(endpoint, stream, "claude-sonnet-4.5", "high"))

    assert response.status_code == 200, response.text
    assert "additionalModelRequestFields" not in sent[0][1]


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_ide_profile_keeps_previous_shape(test_client, valid_proxy_api_key, endpoint, stream, monkeypatch):
    """What it does: KIRO_CLIENT_PROFILE=ide restores the Kiro IDE request shape."""
    monkeypatch.setattr("kiro.config.KIRO_CLIENT_PROFILE", "ide")
    monkeypatch.setattr("kiro.config.WEB_SEARCH_ENABLED", False)
    with _capture() as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=_body(endpoint, stream, "claude-opus-4.8", "max"))

    assert response.status_code == 200, response.text
    headers, payload = sent[0]
    assert "KiroIDE" in headers["User-Agent"]
    state = payload["conversationState"]
    assert "agentTaskType" not in state
    assert "additionalModelRequestFields" not in payload
    first_user = state["history"][0]["userInputMessage"]
    assert first_user["origin"] == "AI_EDITOR" and first_user["modelId"] == "claude-opus-4.8"
    assert _SYSTEM in first_user["content"] and "Read /a" in first_user["content"]
    assert state["currentMessage"]["userInputMessage"]["content"].endswith("(tool results attached)")


_BILLING_HEADER = "x-anthropic-billing-header: cc_version=9.9.9.abc; cc_entrypoint=cli; cc_is_subagent=false;"


def _with_billing_header(endpoint: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Put Claude Code's billing attribution line in front of the system prompt."""
    if endpoint == "/v1/chat/completions":
        messages = [dict(m) for m in body["messages"]]
        messages.insert(0, {"role": "system", "content": _BILLING_HEADER})
        return {**body, "messages": messages}
    if endpoint == "/v1/responses":
        return {**body, "instructions": f"{_BILLING_HEADER}\n{_SYSTEM}"}
    return {**body, "system": [{"type": "text", "text": _BILLING_HEADER},
                               {"type": "text", "text": _SYSTEM, "cache_control": {"type": "ephemeral"}}]}


@pytest.mark.usefixtures("native_shape")
@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_billing_attribution_header_is_not_sent_to_kiro(test_client, valid_proxy_api_key, endpoint, stream):
    """What it does: the billing attribution line never reaches Kiro; the real system prompt does.

    Purpose: Claude Code puts "x-anthropic-billing-header: ..." in front of the
    system prompt. It is client metadata for Anthropic's billing, not an
    instruction, and its values change between versions and between the main
    agent and subagents.
    """
    body = _with_billing_header(endpoint, _body(endpoint, stream, "claude-opus-4.8", "high"))
    with _capture() as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=body)

    assert response.status_code == 200, response.text
    payload_text = json.dumps(sent[0][1])
    assert "x-anthropic-billing-header" not in payload_text
    assert _SYSTEM in payload_text


@pytest.mark.usefixtures("native_shape")
@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_billing_attribution_header_kept_when_stripping_is_disabled(
    test_client, valid_proxy_api_key, endpoint, stream, monkeypatch
):
    """What it does: STRIP_BILLING_HEADER=false forwards the system prompt unchanged."""
    monkeypatch.setattr("kiro.converters_core.STRIP_BILLING_HEADER", False)
    body = _with_billing_header(endpoint, _body(endpoint, stream, "claude-opus-4.8", "high"))
    with _capture() as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                    json=body)

    assert response.status_code == 200, response.text
    assert _BILLING_HEADER in json.dumps(sent[0][1])
