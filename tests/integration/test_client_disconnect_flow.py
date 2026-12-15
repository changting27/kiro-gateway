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
  request is still recorded as an error;
- streaming and non-streaming: when Kiro's connection is cut after a long
  silence while a tool call is open, the gateway logs and returns a diagnosis
  that names the silence and the tool (Anthropic streams carry it in their
  error frame; the gateway ends OpenAI streams with ``[DONE]`` and no error
  text, so there it is logged only).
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


@contextmanager
def _short_first_token_timeout(seconds: float) -> Iterator[None]:
    """
    Shorten the first-token timeout for one test.

    The retry functions bind FIRST_TOKEN_TIMEOUT as a default argument when they
    are defined, so patching the config constant has no effect; this swaps the
    defaults instead and restores them afterwards.
    """
    import inspect

    import kiro.streaming_anthropic as streaming_anthropic
    import kiro.streaming_core as streaming_core
    import kiro.streaming_openai as streaming_openai
    import kiro.streaming_responses as streaming_responses

    targets = [streaming_core.stream_with_first_token_retry,
               streaming_openai.stream_with_first_token_retry,
               streaming_responses.stream_kiro_to_responses_with_retry,
               streaming_anthropic.stream_with_first_token_retry_anthropic]
    saved = [fn.__defaults__ for fn in targets]
    try:
        for fn in targets:
            names = [p.name for p in inspect.signature(fn).parameters.values() if p.default is not inspect.Parameter.empty]
            defaults = list(fn.__defaults__)
            defaults[names.index("first_token_timeout")] = seconds
            fn.__defaults__ = tuple(defaults)
        yield
    finally:
        for fn, value in zip(targets, saved):
            fn.__defaults__ = value


class _SilentThenAnswering:
    """Kiro transport: the first attempt stays silent past the first-token timeout, the next answers."""

    def __init__(self) -> None:
        self.attempts = 0

    def response(self, *_args: Any, **_kwargs: Any) -> AsyncMock:
        self.attempts += 1
        silent = self.attempts == 1
        response = AsyncMock(spec=httpx.Response)
        response.status_code = 200
        response.aclose = AsyncMock()

        async def iter_bytes() -> AsyncIterator[bytes]:
            if silent:
                await asyncio.sleep(TEST_TIMEOUT_SECONDS)
            yield b'{"content":"Hello"}'
            yield b'{"usage":1.0}'

        response.aiter_bytes = iter_bytes
        return response


@pytest.mark.parametrize(
    ("path", "body", "opening_frame"),
    [
        (*SURFACES[1], '"type": "response.created"'),
        (*SURFACES[2], "event: message_start\n"),
    ],
    ids=SURFACE_IDS[1:],
)
def test_first_token_retry_sends_the_opening_frame_once(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any], opening_frame: str
) -> None:
    """What it does: after a first-token timeout and retry, the stream opens exactly once.

    Purpose: Anthropic Messages sent message_start before waiting for Kiro's
    first event, so the retry sent a second message_start and clients saw two
    messages in one stream. OpenAI Responses already deferred its opening frames.
    """
    upstream = _SilentThenAnswering()
    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=lambda *args, **kwargs: Mock())
    transport.send = AsyncMock(side_effect=upstream.response)
    call = _AsgiCall(path, {**body, "stream": True}, valid_proxy_api_key)

    async def scenario() -> None:
        await asyncio.wait_for(
            test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
        )

    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)), \
         _short_first_token_timeout(0.2), \
         patch("kiro.routes_common.kiro_config.STREAMING_KEEPALIVE_INTERVAL", 0), \
         _recorded_metrics():
        _run(test_client, scenario)

    assert upstream.attempts == 2
    assert call.status == 200
    assert call.text.count(opening_frame) == 1, call.text
    assert "Hello" in call.text


# Diagnosis fragments every surface must report for a silent tool-call cut.
SILENT_CUT_DIAGNOSIS = ("tool 'Write'", "no data arrived for", "smaller tool calls")
SILENT_CUT_SECONDS = 125.0


class _SilentToolCutUpstream(_Upstream):
    """Mock Kiro response: the start of a Write call, then a dropped connection.

    Mirrors the production failure: a proxy held the response for about two
    minutes, released the start of the tool call and closed the connection.
    """

    def __init__(self) -> None:
        super().__init__(stall=0)

    async def _iter_bytes(self) -> AsyncIterator[bytes]:
        """Yield the Write start and its file_path, then fail like a cut connection."""
        yield b'{"name":"Write","toolUseId":"tooluse_1","input":""}'
        yield b'{"input":"{\\"file_path\\": \\"/workspace/project/plan.md\\""}'
        self.first_chunk_sent.set()
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body (incomplete chunked read)"
        )


@contextmanager
def _requests_sent_seconds_ago(seconds: float) -> Iterator[None]:
    """Make every upstream request look as if it had been sent ``seconds`` earlier.

    Only the recorded send time is shifted; the real send path, parser and
    diagnosis run unchanged.
    """
    import kiro.http_client as http_client_module
    from kiro.upstream_diagnostics import record_request_sent

    def shifted(response: Any, sent_at: float) -> None:
        record_request_sent(response, sent_at - seconds)

    with patch.object(http_client_module, "record_request_sent", side_effect=shifted):
        yield


@contextmanager
def _captured_error_logs() -> Iterator[List[str]]:
    """Capture ERROR log messages written while the block runs."""
    from loguru import logger

    lines: List[str] = []
    sink_id = logger.add(lines.append, format="{message}", level="ERROR")
    try:
        yield lines
    finally:
        logger.remove(sink_id)


@pytest.mark.parametrize(
    ("path", "body", "terminal_frame", "frame_carries_diagnosis"),
    [
        (*SURFACES[0], "data: [DONE]\n\n", False),
        (*SURFACES[1], "data: [DONE]\n\n", False),
        (*SURFACES[2], "event: error\n", True),
    ],
    ids=SURFACE_IDS,
)
def test_streaming_silent_tool_cut_is_diagnosed(
    test_client,
    valid_proxy_api_key: str,
    path: str,
    body: Dict[str, Any],
    terminal_frame: str,
    frame_carries_diagnosis: bool,
) -> None:
    """What it does: a stream cut after a long silence during a tool call is
    logged with the diagnosis on every surface, and Anthropic's error frame
    carries it to the client.

    Purpose: the generic "temporary upstream issue - please retry" message hid
    the real cause (one large tool call kept the connection silent until a
    proxy closed it). On an upstream cut the gateway currently ends OpenAI Chat
    and Responses streams with ``[DONE]`` and sends no error text there, so for
    them the diagnosis is in the gateway log only.
    """
    upstream = _SilentToolCutUpstream()
    call = _AsgiCall(path, {**body, "stream": True}, valid_proxy_api_key)

    async def scenario() -> None:
        await asyncio.wait_for(
            test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
        )

    with _mock_kiro(upstream), _requests_sent_seconds_ago(SILENT_CUT_SECONDS), \
         _recorded_metrics() as records, _captured_error_logs() as logs:
        _run(test_client, scenario)

    interrupted = [line for line in logs if "Upstream stream interrupted" in line]
    assert len(interrupted) == 1, logs
    for fragment in SILENT_CUT_DIAGNOSIS:
        assert fragment in interrupted[0]
    assert call.status == 200
    assert terminal_frame in call.text
    if frame_carries_diagnosis:
        for fragment in SILENT_CUT_DIAGNOSIS:
            assert fragment in call.text, call.text
        assert "temporary upstream issue" not in call.text
    assert [r.outcome for r in records] == ["error"]
    upstream.response.aclose.assert_awaited()


@pytest.mark.parametrize(("path", "body"), SURFACES, ids=SURFACE_IDS)
def test_nonstreaming_silent_tool_cut_returns_diagnosis(
    test_client, valid_proxy_api_key: str, path: str, body: Dict[str, Any]
) -> None:
    """What it does: a non-streaming request whose upstream is cut after a long
    silence during a tool call (on the retry too) returns a 502 that explains
    the silence, names the tool and advises smaller tool calls.

    Purpose: every non-streaming surface must give the actionable diagnosis
    instead of only suggesting a retry.
    """
    upstream = _SilentToolCutUpstream()
    call = _AsgiCall(path, {**body, "stream": False}, valid_proxy_api_key)

    async def scenario() -> None:
        await asyncio.wait_for(
            test_client.app(call.scope, call.receive, call.send), TEST_TIMEOUT_SECONDS
        )

    with _mock_kiro(upstream), _requests_sent_seconds_ago(SILENT_CUT_SECONDS), \
         _recorded_metrics() as records, _captured_error_logs() as logs:
        _run(test_client, scenario)

    assert call.status == 502, call.text
    for fragment in SILENT_CUT_DIAGNOSIS:
        assert fragment in call.text, call.text
    assert "temporary upstream issue" not in call.text
    # The collector re-issues once; both attempts are diagnosed in the log.
    assert len([line for line in logs if "Upstream stream interrupted" in line]) == 2
    assert [r.status_code for r in records] == [502]
