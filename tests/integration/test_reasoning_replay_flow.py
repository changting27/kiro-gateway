# -*- coding: utf-8 -*-

"""Cross-surface integration tests for replaying Kiro reasoning into history.

Context: since the gateway passes Kiro's native reasoning to clients with Kiro's
signature, Anthropic clients (Claude Code) send those thinking blocks back in the
conversation. With ``REASONING_REPLAY`` on, the gateway puts them into the Kiro
history as ``reasoningContent.reasoningText`` (kiro-cli's format), so the model
keeps its earlier reasoning across tool-call turns. When Kiro rejects a signature
(``THINKING_SIGNATURE_INVALID``) the gateway retries once without the reasoning.

These tests drive the full FastAPI app (routes, shared executor, real
``KiroHttpClient.request_with_retry``, real converters, parser and formatters).
Only the HTTP transport is mocked. For OpenAI Chat, OpenAI Responses and Anthropic
Messages in streaming and non-streaming modes, they assert that:

* with the flag on, only Anthropic requests carry reasoningContent upstream;
* with the flag off, no request does;
* a signature rejection leads to one retry without reasoning and a normal 200.

No real network or credentials are used.
"""

import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient


_MODEL = "claude-opus-5.5"
_SIGNATURE = "EtQBCkYICxgCKkCfakeSignatureForTests0001"
_ANSWER = "Build fixed."
_OK = [json.dumps({"content": _ANSWER}).encode(), b'{"contextUsagePercentage":4.0}']
_SIGNATURE_ERROR = json.dumps({"message": "Invalid signature", "reason": "THINKING_SIGNATURE_INVALID"}).encode()

_SURFACES = [
    ("/v1/chat/completions", False),
    ("/v1/chat/completions", True),
    ("/v1/responses", False),
    ("/v1/responses", True),
    ("/v1/messages", False),
    ("/v1/messages", True),
]
_SURFACE_IDS = [
    "openai-chat-nonstreaming",
    "openai-chat-streaming",
    "openai-responses-nonstreaming",
    "openai-responses-streaming",
    "anthropic-messages-nonstreaming",
    "anthropic-messages-streaming",
]
_TOOL_DEF = {"name": "Bash", "description": "Run a command",
             "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}


def _body(endpoint: str, stream: bool) -> Dict[str, Any]:
    """A request whose history has an assistant turn that reasoned and called a tool."""
    if endpoint == "/v1/messages":
        return {
            "model": _MODEL, "max_tokens": 64, "stream": stream, "tools": [_TOOL_DEF],
            "messages": [
                {"role": "user", "content": "Fix the build."},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "Run make to see the error.", "signature": _SIGNATURE},
                    {"type": "tool_use", "id": "toolu_t1", "name": "Bash", "input": {"command": "make"}},
                ]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_t1", "content": "ok"}]},
            ],
        }
    if endpoint == "/v1/responses":
        return {
            "model": _MODEL, "stream": stream,
            "tools": [{"type": "function", "name": "Bash", "parameters": _TOOL_DEF["input_schema"]}],
            "input": [
                {"role": "user", "content": "Fix the build."},
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Run make."}],
                 "encrypted_content": _SIGNATURE},
                {"type": "function_call", "call_id": "call_t1", "name": "Bash", "arguments": '{"command": "make"}'},
                {"type": "function_call_output", "call_id": "call_t1", "output": "ok"},
            ],
        }
    return {
        "model": _MODEL, "stream": stream,
        "tools": [{"type": "function", "function": {"name": "Bash", "parameters": _TOOL_DEF["input_schema"]}}],
        "messages": [
            {"role": "user", "content": "Fix the build."},
            {"role": "assistant", "content": None, "reasoning_content": "Run make.",
             "tool_calls": [{"id": "call_t1", "type": "function",
                             "function": {"name": "Bash", "arguments": '{"command": "make"}'}}]},
            {"role": "tool", "tool_call_id": "call_t1", "content": "ok"},
        ],
    }


@contextmanager
def _kiro_transport(responses: List[tuple]) -> Iterator[List[Dict[str, Any]]]:
    """
    Mock the HTTP transport under the real KiroHttpClient.

    Args:
        responses: ``(status, body_or_chunks)`` answered in request order.

    Yields:
        The Kiro generation payloads sent upstream.
    """
    sent: List[Dict[str, Any]] = []
    remaining = list(responses)

    def build_request(method: str, url: str, **kwargs: Any) -> Mock:
        sent.append(json.loads(kwargs["content"]))
        return Mock()

    def make_response(*args: Any, **kwargs: Any) -> AsyncMock:
        status, data = remaining.pop(0)
        response = AsyncMock(spec=httpx.Response)
        response.status_code = status
        response.headers = httpx.Headers({"content-type": "application/json"})
        chunks = data if isinstance(data, list) else []

        async def iter_bytes() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        response.aiter_bytes = iter_bytes
        response.aread = AsyncMock(return_value=data if isinstance(data, bytes) else b"")
        response.aclose = AsyncMock()
        return response

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=build_request)
    transport.send = AsyncMock(side_effect=make_response)
    transport.request = AsyncMock(side_effect=lambda method, url, **kwargs: (build_request(method, url, **kwargs), make_response())[1])
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)), \
         patch("kiro.http_client.asyncio.sleep", new_callable=AsyncMock):
        yield sent


def _reasoning_entries(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """reasoningContent objects in a Kiro payload's history."""
    return [
        entry["assistantResponseMessage"]["reasoningContent"]
        for entry in payload["conversationState"].get("history", [])
        if "reasoningContent" in entry.get("assistantResponseMessage", {})
    ]


def _answer(endpoint: str, stream: bool, response: httpx.Response) -> str:
    """The answer text the client assembles."""
    if endpoint == "/v1/messages":
        if not stream:
            return "".join(b["text"] for b in response.json()["content"] if b["type"] == "text")
        events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
        return "".join(e["delta"].get("text", "") for e in events if e.get("type") == "content_block_delta")
    if endpoint == "/v1/responses":
        if stream:
            events = [json.loads(line[5:]) for line in response.text.splitlines()
                      if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]")]
            data = [e["response"] for e in events if e.get("type") == "response.completed"][0]
        else:
            data = response.json()
        return data.get("output_text", "")
    if stream:
        events = [json.loads(line[5:]) for line in response.text.splitlines()
                  if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]")]
        return "".join(c["delta"].get("content") or "" for e in events for c in e.get("choices", []))
    return response.json()["choices"][0]["message"]["content"] or ""


def _post(test_client, api_key: str, endpoint: str, stream: bool, replay: bool,
          responses: List[tuple]) -> tuple:
    """Send one request with the flag set; return (response, sent payloads, answer)."""
    with patch("kiro.config.REASONING_REPLAY", replay), _kiro_transport(responses) as sent:
        response = test_client.post(endpoint, headers={"Authorization": f"Bearer {api_key}"},
                                    json=_body(endpoint, stream))
        assert response.status_code == 200, response.text
        answer = _answer(endpoint, stream, response)
    return response, sent, answer


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_only_anthropic_replays_reasoning(test_client, valid_proxy_api_key, endpoint, stream) -> None:
    """
    What it does: Flag on; a history turn reasoned (with Kiro's signature) and called a tool.
    Purpose: Anthropic requests carry the reasoning upstream; OpenAI surfaces have no
             signature to replay and send none.
    """
    _, sent, answer = _post(test_client, valid_proxy_api_key, endpoint, stream, True, [(200, _OK)])

    assert answer == _ANSWER
    if endpoint == "/v1/messages":
        assert _reasoning_entries(sent[0]) == [
            {"reasoningText": {"text": "Run make to see the error.", "signature": _SIGNATURE}}
        ]
    else:
        assert _reasoning_entries(sent[0]) == []


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_flag_off_replays_nothing(test_client, valid_proxy_api_key, endpoint, stream) -> None:
    """What it does: with the flag off (default) no request carries reasoningContent."""
    _, sent, answer = _post(test_client, valid_proxy_api_key, endpoint, stream, False, [(200, _OK)])

    assert answer == _ANSWER
    assert "reasoningContent" not in json.dumps(sent[0])


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_signature_rejection_retries_without_reasoning(test_client, valid_proxy_api_key, endpoint, stream) -> None:
    """
    What it does: Kiro answers the first request with THINKING_SIGNATURE_INVALID.
    Purpose: Anthropic retries once without reasoning and the client gets the answer.
             Surfaces that sent no reasoning return the 400 as before (nothing to strip).
    """
    if endpoint != "/v1/messages":
        with patch("kiro.config.REASONING_REPLAY", True), \
             _kiro_transport([(400, _SIGNATURE_ERROR)]) as sent:
            response = test_client.post(endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                                        json=_body(endpoint, stream))
        assert len(sent) == 1
        assert response.status_code == 400
        return

    _, sent, answer = _post(test_client, valid_proxy_api_key, endpoint, stream, True,
                            [(400, _SIGNATURE_ERROR), (200, _OK)])

    assert answer == _ANSWER
    assert len(sent) == 2
    assert _reasoning_entries(sent[0]) and not _reasoning_entries(sent[1])
