# -*- coding: utf-8 -*-

"""Cross-surface integration tests for the prompt-token count reported to clients.

Regression context: Anthropic streaming put a local tiktoken estimate in
``message_start`` and never sent Kiro's real prompt size, so Claude Code (which
takes a non-zero ``message_delta.input_tokens`` over ``message_start``) saw
about two thirds of the real context and never auto-compacted. A long session
then ran into Kiro's context limit.

These tests drive the full FastAPI app (routes, shared executor, real
``KiroHttpClient.request_with_retry``, real AWS event-stream parser, and every
formatter) with only the HTTP transport mocked. For OpenAI Chat, OpenAI
Responses and Anthropic Messages, streaming and non-streaming, they assert that
the final usage reports the prompt size derived from Kiro's
``contextUsagePercentage`` and the model's context window.

No real network or credentials are used.
"""

import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient


_MODEL = "claude-sonnet-4-5"
_WINDOW = 200_000
_PERCENT = 66.0
_TOTAL = int(_PERCENT / 100 * _WINDOW)

_CHUNKS = [
    json.dumps({"content": "Hello there"}).encode(),
    b'{"usage":0.5}',
    json.dumps({"contextUsagePercentage": _PERCENT}).encode(),
]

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


def _body(endpoint: str, stream: bool) -> Dict[str, Any]:
    """Build a minimal request body for an endpoint."""
    if endpoint == "/v1/responses":
        return {"model": _MODEL, "input": "Hello", "stream": stream}
    if endpoint == "/v1/messages":
        return {"model": _MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "Hello"}], "stream": stream}
    return {"model": _MODEL, "messages": [{"role": "user", "content": "Hello"}], "stream": stream}


@contextmanager
def _kiro_transport() -> Iterator[None]:
    """Mock the Kiro transport with one stream that reports context usage."""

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


def _sse(text: str) -> List[Dict[str, Any]]:
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def _final_prompt_tokens(endpoint: str, stream: bool, response: httpx.Response) -> int:
    """Return the prompt-token count the client ends up with for this response.

    For Anthropic streaming this follows Claude Code's rule: a non-zero
    ``message_delta.input_tokens`` replaces the ``message_start`` value.
    """
    if endpoint == "/v1/messages":
        if not stream:
            return response.json()["usage"]["input_tokens"]
        events = _sse(response.text)
        value = [e["message"]["usage"]["input_tokens"] for e in events if e.get("type") == "message_start"][0]
        for event in events:
            if event.get("type") == "message_delta" and event["usage"].get("input_tokens"):
                value = event["usage"]["input_tokens"]
        return value
    if endpoint == "/v1/responses":
        if stream:
            data = [e["response"] for e in _sse(response.text) if e.get("type") == "response.completed"][0]
        else:
            data = response.json()
        return data["usage"]["input_tokens"]
    if stream:
        return [e["usage"]["prompt_tokens"] for e in _sse(response.text) if e.get("usage")][-1]
    return response.json()["usage"]["prompt_tokens"]


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
def test_client_sees_real_prompt_size_on_every_surface(
    test_client, valid_proxy_api_key, endpoint, stream
) -> None:
    """
    What it does: Kiro reports 66% of a 200k window; every surface reports ~132k prompt tokens.
    Purpose: Clients that compact on the reported size (Claude Code) must see the
             real context, not a local estimate that is far smaller.
    """
    with _kiro_transport():
        response = test_client.post(
            endpoint, headers={"Authorization": f"Bearer {valid_proxy_api_key}"}, json=_body(endpoint, stream)
        )

    assert response.status_code == 200, response.text
    prompt_tokens = _final_prompt_tokens(endpoint, stream, response)
    # total = prompt + completion; completion is a few tokens for "Hello there".
    assert _TOTAL - 50 <= prompt_tokens <= _TOTAL
