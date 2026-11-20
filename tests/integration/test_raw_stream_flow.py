# -*- coding: utf-8 -*-

"""Cross-surface integration tests for the raw Kiro byte stream.

Regression context, from a real upstream capture:

* Kiro's ``meteringEvent`` payload is ``{"unit":"credit","unitPlural":"credits",
  "usage":<amount>}``. The parser only matched objects starting with ``{"usage":``, so
  no credits were ever metered and balanced account scheduling never saw usage
  grow between polls.
* Each network chunk was decoded on its own with ``errors='ignore'``, so a
  multi-byte UTF-8 character split across two chunks was silently dropped from
  the text and tool arguments clients received.

These tests drive the full FastAPI app (routes, account-pool executor, real
``KiroHttpClient.request_with_retry``, real AWS event-stream parser and every
formatter) with only the HTTP transport and the account manager mocked. The
upstream body is real AWS event-stream framing: binary prelude, headers and
CRCs, cut into small chunks that split multi-byte characters. For OpenAI Chat,
OpenAI Responses and Anthropic Messages, streaming and non-streaming, they
assert the client text is intact and the credits reach the account that served.

No real network or credentials are used.
"""

import json
import struct
import zlib
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient


_MODEL = "claude-sonnet-4-5"
_TEXT = "服务已恢复，处理完成 42 项 🚀"
_CREDITS = 0.4375
# With 2-byte chunks every 3- and 4-byte character straddles a chunk boundary
# wherever it starts (checked by test_chunking_splits_multibyte_characters).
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


# Event order and payload shapes follow a captured Kiro response stream; values are fictional.
_STREAM = b"".join([
    _frame("initial-response", {"conversationId": ""}),
    _frame("assistantResponseEvent", {"content": _TEXT[:4]}),
    _frame("assistantResponseEvent", {"content": _TEXT[4:]}),
    _frame("metadataEvent", {"stopReason": "END_TURN"}),
    _frame("contextUsageEvent", {"contextUsagePercentage": 12.5}),
    _frame("meteringEvent", {"unit": "credit", "unitPlural": "credits", "usage": _CREDITS}),
])
_CHUNKS = [_STREAM[i:i + _CHUNK_SIZE] for i in range(0, len(_STREAM), _CHUNK_SIZE)]


def _body(endpoint: str, stream: bool) -> Dict[str, Any]:
    """Build a minimal request body for an endpoint."""
    if endpoint == "/v1/responses":
        return {"model": _MODEL, "input": "Status?", "stream": stream}
    if endpoint == "/v1/messages":
        return {"model": _MODEL, "max_tokens": 64, "stream": stream,
                "messages": [{"role": "user", "content": "Status?"}]}
    return {"model": _MODEL, "stream": stream, "messages": [{"role": "user", "content": "Status?"}]}


@contextmanager
def _kiro_transport() -> Iterator[None]:
    """Mock the HTTP transport under the real KiroHttpClient with the chunked stream."""

    def make_response() -> AsyncMock:
        response = AsyncMock(spec=httpx.Response)
        response.status_code = 200

        async def iter_bytes() -> AsyncIterator[bytes]:
            for chunk in _CHUNKS:
                yield chunk

        response.aiter_bytes = iter_bytes
        response.aclose = AsyncMock()
        return response

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(return_value=Mock())
    transport.send = AsyncMock(side_effect=lambda *a, **k: make_response())
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        yield


@contextmanager
def _account_pool(app: Any) -> Iterator[Mock]:
    """
    Route requests through the account-pool executor with one mocked account.

    Args:
        app: The FastAPI app under test.

    Yields:
        The mocked account manager; ``record_credits`` receives metered credits.
    """
    from kiro.account_manager import Account

    real = next(iter(app.state.account_manager._accounts.values()))
    account = Account(
        id="acc-a",
        auth_manager=real.auth_manager,
        model_cache=real.model_cache,
        model_resolver=real.model_resolver,
    )
    manager = Mock()
    manager._accounts = {"acc-a": account}
    manager.get_next_account = AsyncMock(return_value=account)
    manager.report_success = AsyncMock()
    manager.report_failure = AsyncMock()
    manager.get_model_max_input_tokens = Mock(return_value=200000)

    previous = (app.state.account_manager, app.state.account_system)
    app.state.account_manager, app.state.account_system = manager, True
    try:
        yield manager
    finally:
        app.state.account_manager, app.state.account_system = previous


def _sse(text: str) -> List[Dict[str, Any]]:
    """Parse ``data:`` lines of an SSE body into JSON objects."""
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def _client_text(endpoint: str, stream: bool, response: httpx.Response) -> str:
    """Return the assistant text the client assembles from this response."""
    if endpoint == "/v1/messages":
        if not stream:
            return "".join(b["text"] for b in response.json()["content"] if b["type"] == "text")
        return "".join(
            e["delta"]["text"] for e in _sse(response.text)
            if e.get("type") == "content_block_delta" and e["delta"].get("type") == "text_delta"
        )
    if endpoint == "/v1/responses":
        if stream:
            return "".join(e["delta"] for e in _sse(response.text) if e.get("type") == "response.output_text.delta")
        return "".join(
            part["text"] for item in response.json()["output"] if item["type"] == "message"
            for part in item["content"] if part["type"] == "output_text"
        )
    if stream:
        return "".join(
            choice["delta"].get("content") or ""
            for e in _sse(response.text) for choice in e.get("choices", [])
        )
    return response.json()["choices"][0]["message"]["content"]


def test_chunking_splits_multibyte_characters() -> None:
    """
    What it does: Checks the fixture itself.
    Purpose: Every non-ASCII character of _TEXT must straddle a chunk boundary,
             otherwise the surface tests could pass without exercising the bug.
    """
    split_chars = set()
    offset = 0
    for chunk in _CHUNKS:
        offset += len(chunk)
        for char in set(_TEXT):
            encoded = char.encode("utf-8")
            if len(encoded) == 1:
                continue
            position = _STREAM.find(encoded)
            while position != -1:
                if position < offset < position + len(encoded):
                    split_chars.add(char)
                position = _STREAM.find(encoded, position + 1)
    multibyte = {c for c in _TEXT if len(c.encode("utf-8")) > 1}
    assert split_chars == multibyte


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_real_stream_keeps_text_and_meters_credits(
    test_client, valid_proxy_api_key, endpoint, stream
) -> None:
    """
    What it does: Sends a real-format Kiro stream, cut into 2-byte chunks, through the gateway.
    Purpose: The client gets the exact text, and the serving account is credited
             with the amount from Kiro's meteringEvent, on every surface and mode.
    """
    with _kiro_transport(), _account_pool(test_client.app) as manager:
        response = test_client.post(
            endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"}, json=_body(endpoint, stream)
        )
        assert response.status_code == 200, response.text
        text = _client_text(endpoint, stream, response)

    assert text == _TEXT
    manager.record_credits.assert_called_once_with("acc-a", _CREDITS)


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_request_log_records_metered_credits(test_client, valid_proxy_api_key, endpoint, stream) -> None:
    """
    What it does: Sends the real-format stream (meteringEvent 0.4375) through the gateway.
    Purpose: The per-request observability record carries the credits Kiro metered,
             on every surface and mode, so cost per request can be compared.
    """
    import kiro.observability as obs

    recorded = []
    original = obs.record_request

    def capture(metrics):
        recorded.append(metrics)
        original(metrics)

    with _kiro_transport(), patch.object(obs, "record_request", side_effect=capture):
        response = test_client.post(
            endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"}, json=_body(endpoint, stream)
        )
        assert response.status_code == 200, response.text
        _ = response.text

    generation = [m for m in recorded if m.path == endpoint]
    assert len(generation) == 1
    assert generation[0].credits == pytest.approx(_CREDITS)
    assert f"credits={_CREDITS:.4f}" in generation[0].summary_line()
