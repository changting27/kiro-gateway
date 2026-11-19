# -*- coding: utf-8 -*-

"""Cross-surface integration tests for Kiro's native reasoning.

Regression context: Kiro streams the model's reasoning as ``reasoningContentEvent``
frames (``{"text": ...}`` deltas, then one ``{"signature": ...}``) before the
answer. The parser dropped them, so clients never saw the reasoning, and
Anthropic thinking blocks could only carry a placeholder signature.

These tests drive the full FastAPI app (routes, shared executor, real
``KiroHttpClient.request_with_retry``, real AWS event-stream parser and every
formatter). Only the HTTP transport is mocked. The upstream body is real AWS
event-stream framing cut into 2-byte chunks. For OpenAI Chat, OpenAI Responses
and Anthropic Messages, streaming and non-streaming, they assert that:

* the client receives the reasoning text and the answer intact;
* Anthropic thinking blocks carry Kiro's signature;
* with refusal fallback on, reasoning from a model that then refuses does not
  reach the client when the fallback model answers; the answer does.

No real network or credentials are used.
"""

import json
import struct
import zlib
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient


_MODEL = "claude-opus-5.5"
_CHAIN = "claude-opus-5.5,claude-opus-5"
_REASONING = "先检查配置，再运行测试。"
_ANSWER = "已完成。"
_SIGNATURE = "sig-test-0001"
_SECRET = "refused-model-reasoning"
_CHUNK_SIZE = 2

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


def _frame(event_type: str, payload: Dict[str, Any]) -> bytes:
    """
    Encode one AWS event-stream message the way Kiro sends it.

    Args:
        event_type: Value of the ``:event-type`` header.
        payload: JSON payload of the event.

    Returns:
        The framed message: prelude, prelude CRC, string headers, payload, message CRC.
    """
    headers = b""
    for name, value in (
        (":event-type", event_type),
        (":content-type", "application/json"),
        (":message-type", "event"),
    ):
        encoded = value.encode("utf-8")
        headers += bytes([len(name)]) + name.encode("ascii") + b"\x07"
        headers += struct.pack(">H", len(encoded)) + encoded
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    total = 12 + len(headers) + len(body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude += struct.pack(">I", zlib.crc32(prelude))
    message = prelude + headers + body
    return message + struct.pack(">I", zlib.crc32(message))


def _chunks(frames: List[bytes]) -> List[bytes]:
    """Join frames and cut them into small chunks."""
    stream = b"".join(frames)
    return [stream[i:i + _CHUNK_SIZE] for i in range(0, len(stream), _CHUNK_SIZE)]


# Event order and payload shapes follow a captured Kiro stream; values are fictional.
_ANSWERED = _chunks([
    _frame("initial-response", {"conversationId": ""}),
    _frame("reasoningContentEvent", {"text": _REASONING[:6]}),
    _frame("reasoningContentEvent", {"text": _REASONING[6:]}),
    _frame("reasoningContentEvent", {"signature": _SIGNATURE}),
    _frame("assistantResponseEvent", {"content": _ANSWER}),
    _frame("metadataEvent", {"stopReason": "END_TURN"}),
    _frame("contextUsageEvent", {"contextUsagePercentage": 12.5}),
    _frame("meteringEvent", {"unit": "credit", "unitPlural": "credits", "usage": 0.4375}),
])
_REFUSED_AFTER_REASONING = _chunks([
    _frame("initial-response", {"conversationId": ""}),
    _frame("reasoningContentEvent", {"text": _SECRET}),
    _frame("reasoningContentEvent", {"signature": "sig-refused"}),
    _frame("metadataEvent", {"stopDetails": {"refusal": {"category": None, "explanation": None}},
                             "stopReason": "CONTENT_FILTERED"}),
    _frame("contextUsageEvent", {"contextUsagePercentage": 5.0}),
])
_FALLBACK_ANSWER = _chunks([
    _frame("assistantResponseEvent", {"content": _ANSWER}),
    _frame("contextUsageEvent", {"contextUsagePercentage": 6.0}),
])


def _body(endpoint: str, stream: bool) -> Dict[str, Any]:
    """Build a minimal request body for an endpoint."""
    if endpoint == "/v1/responses":
        return {"model": _MODEL, "input": "Status?", "stream": stream}
    if endpoint == "/v1/messages":
        return {"model": _MODEL, "max_tokens": 64, "stream": stream,
                "messages": [{"role": "user", "content": "Status?"}]}
    return {"model": _MODEL, "stream": stream, "messages": [{"role": "user", "content": "Status?"}]}


@contextmanager
def _kiro_transport(streams: List[List[bytes]]) -> Iterator[List[Dict[str, Any]]]:
    """
    Mock the HTTP transport under the real KiroHttpClient.

    Args:
        streams: Chunk lists answered in request order.

    Yields:
        The Kiro payloads sent upstream.
    """
    sent: List[Dict[str, Any]] = []
    remaining = list(streams)

    def build_request(method: str, url: str, **kwargs: Any) -> Mock:
        sent.append(json.loads(kwargs["content"]))
        return Mock()

    def make_response(*args: Any, **kwargs: Any) -> AsyncMock:
        chunks = remaining.pop(0)
        response = AsyncMock(spec=httpx.Response)
        response.status_code = 200
        response.headers = httpx.Headers({})

        async def iter_bytes() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        response.aiter_bytes = iter_bytes
        response.aclose = AsyncMock()
        return response

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=build_request)
    transport.send = AsyncMock(side_effect=make_response)
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        yield sent


def _sse(text: str) -> List[Dict[str, Any]]:
    """Parse ``data:`` lines of an SSE body into JSON objects."""
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def _client_view(endpoint: str, stream: bool, response: httpx.Response) -> Tuple[str, str, Optional[str]]:
    """
    Return what the client assembles from the response.

    Returns:
        (reasoning text, answer text, thinking signature or None).
    """
    if endpoint == "/v1/messages":
        if not stream:
            blocks = response.json()["content"]
            thinking = [b for b in blocks if b["type"] == "thinking"]
            return (
                "".join(b["thinking"] for b in thinking),
                "".join(b["text"] for b in blocks if b["type"] == "text"),
                thinking[0]["signature"] if thinking else None,
            )
        deltas = [e["delta"] for e in _sse(response.text) if e.get("type") == "content_block_delta"]
        signatures = [d["signature"] for d in deltas if d["type"] == "signature_delta"]
        return (
            "".join(d["thinking"] for d in deltas if d["type"] == "thinking_delta"),
            "".join(d["text"] for d in deltas if d["type"] == "text_delta"),
            signatures[-1] if signatures else None,
        )
    if endpoint == "/v1/responses":
        if stream:
            data = [e["response"] for e in _sse(response.text) if e.get("type") == "response.completed"][0]
        else:
            data = response.json()
        reasoning = "".join(
            part["text"] for item in data["output"] if item["type"] == "reasoning"
            for part in item["summary"]
        )
        answer = "".join(
            part["text"] for item in data["output"] if item["type"] == "message"
            for part in item["content"] if part["type"] == "output_text"
        )
        return reasoning, answer, None
    if stream:
        deltas = [c["delta"] for e in _sse(response.text) for c in e.get("choices", [])]
        return (
            "".join(d.get("reasoning_content") or "" for d in deltas),
            "".join(d.get("content") or "" for d in deltas),
            None,
        )
    message = response.json()["choices"][0]["message"]
    return message.get("reasoning_content") or "", message["content"] or "", None


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_native_reasoning_reaches_the_client(test_client, valid_proxy_api_key, endpoint, stream) -> None:
    """
    What it does: Sends a real-format stream with native reasoning, cut into 2-byte chunks.
    Purpose: Every surface shows the reasoning and the answer; Anthropic carries Kiro's signature.
    """
    with _kiro_transport([_ANSWERED]):
        response = test_client.post(
            endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"}, json=_body(endpoint, stream)
        )
        assert response.status_code == 200, response.text
        reasoning, answer, signature = _client_view(endpoint, stream, response)

    assert reasoning == _REASONING
    assert answer == _ANSWER
    if endpoint == "/v1/messages":
        assert signature == _SIGNATURE


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_refused_model_reasoning_is_not_shown_when_fallback_answers(
    test_client, valid_proxy_api_key, monkeypatch, endpoint, stream
) -> None:
    """
    What it does: The primary model reasons, then the content filter refuses; the fallback answers.
    Purpose: Reasoning does not count as output, so fallback still happens and the refused
             model's reasoning and signature never reach the client.
    """
    monkeypatch.setattr("kiro.config.REFUSAL_FALLBACK_MODELS_RAW", _CHAIN)

    with _kiro_transport([_REFUSED_AFTER_REASONING, _FALLBACK_ANSWER]) as sent:
        response = test_client.post(
            endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"}, json=_body(endpoint, stream)
        )
        assert response.status_code == 200, response.text
        body = response.text
        _, answer, _ = _client_view(endpoint, stream, response)

    assert len(sent) == 2
    assert answer == _ANSWER
    assert _SECRET not in body
    assert "sig-refused" not in body
