# -*- coding: utf-8 -*-

"""Cross-surface integration tests for client disconnects and stream keepalives.

The full ASGI application (every middleware included) is driven directly with
an ASGI ``receive`` that reports ``http.disconnect`` on demand, using the ASGI
spec version uvicorn advertises (2.3, where Starlette cancels the response task
on disconnect). Only the Kiro transport is mocked.

Covered on OpenAI Chat, OpenAI Responses and Anthropic Messages:
- streaming: a client disconnect is recorded as ``client_disconnected`` and the
  upstream response is closed;
- non-streaming: a client disconnect cancels the upstream collection, closes
  the upstream response and is recorded as ``client_disconnected``;
- streaming: while Kiro sends nothing the client can see, keepalive frames
  are emitted (``event: ping`` for Anthropic, an SSE comment for OpenAI);
- streaming: when Kiro closes the connection mid-response, the client gets the
  surface's terminal error frame, the response ends cleanly (no exception
  escapes the ASGI app, so the server does not cut the chunked body), and the
  request is still recorded as an error.
"""

import asyncio
import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

import kiro.observability as obs
from kiro.http_client import KiroHttpClient
from kiro.observability import OUTCOME_CLIENT_DISCONNECTED, RequestMetrics

SURFACES = [
    (
        "/v1/chat/completions",
        {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hello"}]},
    ),
    ("/v1/responses", {"model": "claude-sonnet-4-5", "input": "Hello"}),
    (
        "/v1/messages",
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Hello"}],
        },
    ),
]
SURFACE_IDS = ["openai-chat", "openai-responses", "anthropic-messages"]

TEST_TIMEOUT_SECONDS = 10.0


class _Upstream:
    """Mock Kiro response: one content chunk, then an optional stall, then the rest."""

    def __init__(self, stall: Optional[float], repeat: int = 1) -> None:
        """
        Args:
            stall: Seconds to stay silent after the first chunk (and between
                repeated chunks); None stalls forever.
            repeat: How many " world" chunks to send after the first chunk.
        """
        self.stall = stall
        self.repeat = repeat
        self.first_chunk_sent = asyncio.Event()
        self.response = AsyncMock(spec=httpx.Response)
        self.response.status_code = 200
        self.response.aiter_bytes = self._iter_bytes
        self.response.aclose = AsyncMock()

    async def _iter_bytes(self) -> AsyncIterator[bytes]:
        """Yield the scripted Kiro event stream."""
        yield b'{"content":"Hello"}'
        self.first_chunk_sent.set()
        if self.stall is None:
            await asyncio.Event().wait()
        for _ in range(self.repeat):
            await asyncio.sleep(self.stall)
            yield b'{"content":" world"}'
        yield b'{"usage":1.0}'


class _CutUpstream(_Upstream):
    """Mock Kiro response that closes the connection after the first chunk."""

    def __init__(self) -> None:
        super().__init__(stall=0)

    async def _iter_bytes(self) -> AsyncIterator[bytes]:
        """Yield one content chunk, then fail like a dropped upstream connection."""
        yield b'{"content":"Hello"}'
        self.first_chunk_sent.set()
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body"
        )


@contextmanager
def _mock_kiro(upstream: _Upstream) -> Iterator[None]:
    """Route every Kiro request to ``upstream``."""
    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=lambda *args, **kwargs: Mock())
    transport.send = AsyncMock(return_value=upstream.response)
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        yield


class _AsgiCall:
    """One HTTP request driven against the ASGI app with a controllable disconnect."""

    def __init__(self, path: str, body: Dict[str, Any], api_key: str) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"test"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode("ascii")),
                (b"authorization", f"Bearer {api_key}".encode("ascii")),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        self._body = raw
        self._body_sent = False
        self.disconnect = asyncio.Event()
        self.messages: List[Dict[str, Any]] = []
        self.body_received = asyncio.Event()

    async def receive(self) -> Dict[str, Any]:
        """Deliver the body once, then block until disconnect is requested."""
        if not self._body_sent:
            self._body_sent = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: Dict[str, Any]) -> None:
        """Record response messages."""
        self.messages.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            self.body_received.set()

    @property
    def status(self) -> Optional[int]:
        """Response status, if a response was started."""
        for message in self.messages:
            if message["type"] == "http.response.start":
                return message["status"]
        return None

    @property
    def text(self) -> str:
        """Concatenated response body."""
        return b"".join(
            m.get("body", b"") for m in self.messages if m["type"] == "http.response.body"
        ).decode("utf-8")


def _run(test_client, coro_fn) -> Any:
    """Run an async function on the TestClient's event loop (lifespan already up)."""
    return test_client.portal.call(coro_fn)


@contextmanager
def _recorded_metrics() -> Iterator[List[RequestMetrics]]:
    """Capture every request record the observability middleware writes."""
    records: List[RequestMetrics] = []
    with patch.object(obs, "record_request", side_effect=records.append):
        yield records


@pytest.mark.parametrize(("path", "body"), SURFACES, ids=SURFACE_IDS)
def test_streaming_client_disconnect_is_recorded_and_upstream_closed(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any]
) -> None:
    """What it does: a client leaving a stream is recorded as client_disconnected.

    Purpose: Starlette cancels the response task on disconnect; the gateway used
    to log and record such streams as 'completed'.
    """
    upstream = _Upstream(stall=None)
    call = _AsgiCall(path, {**body, "stream": True}, valid_proxy_api_key)

    async def scenario() -> None:
        app_task = asyncio.ensure_future(test_client.app(call.scope, call.receive, call.send))
        await asyncio.wait_for(call.body_received.wait(), TEST_TIMEOUT_SECONDS)
        await asyncio.wait_for(upstream.first_chunk_sent.wait(), TEST_TIMEOUT_SECONDS)
        call.disconnect.set()
        await asyncio.wait_for(app_task, TEST_TIMEOUT_SECONDS)

    with _mock_kiro(upstream), _recorded_metrics() as records:
        _run(test_client, scenario)

    assert call.status == 200
    assert [r.outcome for r in records] == [OUTCOME_CLIENT_DISCONNECTED]
    upstream.response.aclose.assert_awaited()


@pytest.mark.parametrize(("path", "body"), SURFACES, ids=SURFACE_IDS)
def test_nonstreaming_client_disconnect_cancels_upstream(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any]
) -> None:
    """What it does: a client leaving a non-streaming request stops the upstream read.

    Purpose: the gateway kept collecting (and Kiro kept billing) a response the
    client had already abandoned after its own request timeout.
    """
    upstream = _Upstream(stall=None)
    call = _AsgiCall(path, {**body, "stream": False}, valid_proxy_api_key)

    async def scenario() -> None:
        app_task = asyncio.ensure_future(test_client.app(call.scope, call.receive, call.send))
        await asyncio.wait_for(upstream.first_chunk_sent.wait(), TEST_TIMEOUT_SECONDS)
        call.disconnect.set()
        await asyncio.wait_for(app_task, TEST_TIMEOUT_SECONDS)

    with _mock_kiro(upstream), _recorded_metrics() as records:
        _run(test_client, scenario)

    assert call.status == 499
    assert [r.outcome for r in records] == [OUTCOME_CLIENT_DISCONNECTED]
    assert [r.status_code for r in records] == [499]
    upstream.response.aclose.assert_awaited()


@pytest.mark.parametrize(("path", "body"), SURFACES, ids=SURFACE_IDS)
def test_nonstreaming_without_disconnect_still_completes(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any]
) -> None:
    """What it does: the disconnect watch does not affect a normal non-streaming call.

    Purpose: regression guard for the success path through the new watcher.
    """
    upstream = _Upstream(stall=0.05)
    call = _AsgiCall(path, {**body, "stream": False}, valid_proxy_api_key)

    async def scenario() -> None:
        await asyncio.wait_for(
            test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
        )

    with _mock_kiro(upstream), _recorded_metrics() as records:
        _run(test_client, scenario)

    assert call.status == 200, call.text
    assert "Hello world" in call.text
    assert [r.outcome for r in records] == ["completed"]


@pytest.mark.parametrize(
    ("path", "body", "keepalive"),
    [
        (*SURFACES[0], ": keepalive\n\n"),
        (*SURFACES[1], ": keepalive\n\n"),
        (*SURFACES[2], 'event: ping\ndata: {"type": "ping"}\n\n'),
    ],
    ids=SURFACE_IDS,
)
def test_streaming_silence_emits_keepalive_and_keeps_content(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any], keepalive: str
) -> None:
    """What it does: a silent upstream gap produces keepalive frames on every surface.

    Purpose: Claude Code aborts a stream after CLAUDE_STREAM_IDLE_TIMEOUT_MS of
    silence and retries non-streaming; Kiro can be silent towards the client for
    minutes while it streams a large tool-call argument.
    """
    upstream = _Upstream(stall=0.3)
    call = _AsgiCall(path, {**body, "stream": True}, valid_proxy_api_key)

    async def scenario() -> None:
        await asyncio.wait_for(
            test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
        )

    with patch("kiro.routes_common.kiro_config.STREAMING_KEEPALIVE_INTERVAL", 0.05):
        with _mock_kiro(upstream), _recorded_metrics() as records:
            _run(test_client, scenario)

    text = call.text
    assert call.status == 200
    assert text.count(keepalive) >= 2
    assert "Hello" in text and " world" in text
    assert text.index(keepalive) > text.index("Hello")
    assert [r.outcome for r in records] == ["completed"]


@pytest.mark.parametrize(("path", "body"), SURFACES, ids=SURFACE_IDS)
def test_streaming_keepalive_disabled_sends_none(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any]
) -> None:
    """What it does: STREAMING_KEEPALIVE_INTERVAL=0 emits no keepalive frames.

    Purpose: operators can restore the previous stream byte-for-byte.
    """
    upstream = _Upstream(stall=0.2)
    call = _AsgiCall(path, {**body, "stream": True}, valid_proxy_api_key)

    async def scenario() -> None:
        await asyncio.wait_for(
            test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
        )

    with patch("kiro.routes_common.kiro_config.STREAMING_KEEPALIVE_INTERVAL", 0):
        with _mock_kiro(upstream), _recorded_metrics():
            _run(test_client, scenario)

    assert call.status == 200
    assert ": keepalive" not in call.text
    assert "event: ping" not in call.text


@pytest.mark.parametrize(
    ("path", "body", "terminal_frame"),
    [
        (*SURFACES[0], "data: [DONE]\n\n"),
        (*SURFACES[1], "data: [DONE]\n\n"),
        (*SURFACES[2], "event: error\n"),
    ],
    ids=SURFACE_IDS,
)
def test_streaming_upstream_cut_ends_response_cleanly(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any], terminal_frame: str
) -> None:
    """What it does: a mid-stream upstream disconnect ends the client stream cleanly.

    Purpose: the stream wrapper re-raised after sending its terminal frame. An
    exception escaping the ASGI app after the response started makes uvicorn log
    "Exception in ASGI application" and drop the connection without the final
    chunk, so clients saw a truncated chunked body instead of the error frame.
    """
    upstream = _CutUpstream()
    call = _AsgiCall(path, {**body, "stream": True}, valid_proxy_api_key)
    escaped: List[BaseException] = []

    async def scenario() -> None:
        try:
            await asyncio.wait_for(
                test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
            )
        except Exception as error:  # the assertion below reports what escaped
            escaped.append(error)

    with _mock_kiro(upstream), _recorded_metrics() as records:
        _run(test_client, scenario)

    body_messages = [m for m in call.messages if m["type"] == "http.response.body"]
    assert escaped == []
    assert call.status == 200
    assert "Hello" in call.text
    assert terminal_frame in call.text
    assert body_messages and body_messages[-1].get("more_body", False) is False
    assert [r.outcome for r in records] == ["error"]
    upstream.response.aclose.assert_awaited()
