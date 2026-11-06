# -*- coding: utf-8 -*-

"""
Endpoint tests for the OpenAI Responses API (POST /v1/responses).

Fully network-isolated (see tests/conftest.py). Upstream Kiro responses are
mocked by patching ``kiro.routes_common.KiroHttpClient`` (where the executor
instantiates the client). Covers all four capability combinations required by
the feature — streaming/non-streaming × text/tool — plus reasoning, auth,
validation, upstream-error shaping, response-field echoes, and edge cases.
"""

import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest


# ---- Mock Kiro byte streams -------------------------------------------------

_CONTENT_CHUNKS = [b'{"content":"Hello"}', b'{"content":" World"}', b'{"usage":1.0}']
_TOOL_CHUNKS = [
    b'{"name":"get_weather","toolUseId":"call_abc123"}',
    b'{"input":"{\\"location\\": \\"Moscow\\"}"}',
    b'{"stop":true}',
    b'{"usage":1.0}',
]
_REASONING_CHUNKS = [
    b'{"content":"<thinking>let me think</thinking>Final answer"}',
    b'{"usage":1.0}',
]


@contextmanager
def _mock_upstream(chunks, status=200, error_body=b'{"message":"boom"}'):
    """
    Patch the executor's KiroHttpClient to return a mock upstream response.

    Args:
        chunks: Raw Kiro byte chunks to stream for a 200 response.
        status: Upstream HTTP status code.
        error_body: Body returned by aread() for non-200 responses.

    Yields:
        The mock KiroHttpClient instance (for call assertions).
    """
    upstream = AsyncMock()
    upstream.status_code = status

    async def _aiter():
        for chunk in chunks:
            yield chunk

    upstream.aiter_bytes = _aiter
    upstream.aclose = AsyncMock()
    upstream.aread = AsyncMock(return_value=error_body)

    mock_client = AsyncMock()
    mock_client.request_with_retry = AsyncMock(return_value=upstream)
    mock_client.client = AsyncMock()
    mock_client.close = AsyncMock()

    with patch("kiro.routes_common.KiroHttpClient", return_value=mock_client):
        yield mock_client


def _parse_sse(text):
    """Parse an SSE response body into a list of JSON event dicts (excluding [DONE])."""
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def _headers(key):
    return {"Authorization": f"Bearer {key}"}


# =============================================================================
# Authentication
# =============================================================================

class TestResponsesAuth:
    """Authentication on /v1/responses."""

    def test_missing_api_key_rejected(self, test_client):
        """What it does: no key → 401. Purpose: endpoint must require auth."""
        print("Action: POST /v1/responses without auth...")
        resp = test_client.post("/v1/responses", json={"model": "claude-sonnet-4-5", "input": "hi"})
        assert resp.status_code == 401

    def test_invalid_api_key_rejected(self, test_client, auth_headers):
        """What it does: wrong key → 401. Purpose: reject invalid credentials."""
        resp = test_client.post(
            "/v1/responses",
            headers=auth_headers(invalid=True),
            json={"model": "claude-sonnet-4-5", "input": "hi"},
        )
        assert resp.status_code == 401


# =============================================================================
# Validation
# =============================================================================

class TestResponsesValidation:
    """Request-body validation."""

    def test_missing_input_is_422(self, test_client, valid_proxy_api_key):
        """What it does: omit input → 422. Purpose: input is required."""
        resp = test_client.post(
            "/v1/responses", headers=_headers(valid_proxy_api_key),
            json={"model": "claude-sonnet-4-5"},
        )
        assert resp.status_code == 422

    def test_missing_model_is_422(self, test_client, valid_proxy_api_key):
        """What it does: omit model → 422. Purpose: model is required."""
        resp = test_client.post(
            "/v1/responses", headers=_headers(valid_proxy_api_key),
            json={"input": "hi"},
        )
        assert resp.status_code == 422

    def test_empty_input_list_is_400(self, test_client, valid_proxy_api_key):
        """
        What it does: empty input list → 400.
        Purpose: The converter raises ValueError (no messages), mapped to 400.
        """
        with _mock_upstream(_CONTENT_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": []},
            )
        assert resp.status_code == 400


# =============================================================================
# Non-streaming
# =============================================================================

class TestResponsesNonStreaming:
    """Non-streaming (stream=false) responses."""

    def test_text_response_object(self, test_client, valid_proxy_api_key):
        """
        What it does: A text request returns a completed response object with a
                      message output item, usage, and aggregated output_text.
        Purpose: Core non-streaming text path (combination 1).
        """
        with _mock_upstream(_CONTENT_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "Hi", "stream": False},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["object"] == "response"
        assert body["status"] == "completed"
        assert body["model"] == "claude-sonnet-4-5"
        msg = [o for o in body["output"] if o["type"] == "message"]
        assert msg and msg[0]["content"][0]["text"] == "Hello World"
        assert body["output_text"] == "Hello World"
        assert body["usage"]["output_tokens"] > 0
        assert body["id"].startswith("resp_")

    def test_tool_call_response_object(self, test_client, valid_proxy_api_key):
        """
        What it does: A tool request returns a function_call output item.
        Purpose: Core non-streaming tool path (combination 2).
        """
        with _mock_upstream(_TOOL_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={
                    "model": "claude-sonnet-4-5", "input": "weather?", "stream": False,
                    "tools": [{"type": "function", "name": "get_weather",
                               "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}}],
                },
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        fcs = [o for o in body["output"] if o["type"] == "function_call"]
        assert fcs, body["output"]
        assert fcs[0]["name"] == "get_weather"
        assert fcs[0]["call_id"] == "call_abc123"
        assert "Moscow" in fcs[0]["arguments"]

    def test_reasoning_response_object(self, test_client, valid_proxy_api_key):
        """
        What it does: A <thinking> response yields a reasoning output item.
        Purpose: Reasoning event conversion (non-streaming).
        """
        with _mock_upstream(_REASONING_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "think", "stream": False,
                      "reasoning": {"effort": "high"}},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        kinds = [o["type"] for o in body["output"]]
        assert kinds and kinds[0] == "reasoning"
        assert "message" in kinds
        assert body["usage"]["output_tokens_details"]["reasoning_tokens"] > 0

    def test_response_echoes_request_fields(self, test_client, valid_proxy_api_key):
        """
        What it does: instructions/temperature/reasoning are echoed on the response.
        Purpose: OpenAI clients read these back from the response object.
        """
        with _mock_upstream(_CONTENT_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "Hi", "stream": False,
                      "instructions": "be terse", "temperature": 0.5,
                      "reasoning": {"effort": "low"}},
            )
        body = resp.json()
        assert body["instructions"] == "be terse"
        assert body["temperature"] == 0.5
        assert body["reasoning"]["effort"] == "low"


# =============================================================================
# Streaming
# =============================================================================

class TestResponsesStreaming:
    """Streaming (stream=true) responses."""

    def test_text_stream_event_sequence(self, test_client, valid_proxy_api_key):
        """
        What it does: A streaming text request emits the ordered Responses SSE
                      events and a terminal [DONE].
        Purpose: Core streaming text path (combination 3).
        """
        with _mock_upstream(_CONTENT_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "Hi", "stream": True},
            )
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers["content-type"]
        events = _parse_sse(resp.text)
        types = [e["type"] for e in events]
        assert types[0] == "response.created"
        assert "response.output_text.delta" in types
        assert types[-1] == "response.completed"
        assert resp.text.rstrip().endswith("data: [DONE]")
        # sequence numbers monotonic
        seqs = [e["sequence_number"] for e in events]
        assert seqs == list(range(len(seqs)))

    def test_tool_stream_events(self, test_client, valid_proxy_api_key):
        """
        What it does: A streaming tool request emits function_call argument events.
        Purpose: Core streaming tool path (combination 4).
        """
        with _mock_upstream(_TOOL_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={
                    "model": "claude-sonnet-4-5", "input": "weather?", "stream": True,
                    "tools": [{"type": "function", "name": "get_weather",
                               "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}}],
                },
            )
        assert resp.status_code == 200, resp.text
        events = _parse_sse(resp.text)
        types = [e["type"] for e in events]
        assert "response.function_call_arguments.delta" in types
        assert "response.function_call_arguments.done" in types
        done = [e for e in events
                if e["type"] == "response.output_item.done" and e["item"]["type"] == "function_call"]
        assert done and done[0]["item"]["name"] == "get_weather"
        assert "Moscow" in done[0]["item"]["arguments"]

    def test_reasoning_stream_events(self, test_client, valid_proxy_api_key):
        """
        What it does: A streaming <thinking> response emits reasoning summary events
                      before the message text.
        Purpose: Reasoning event conversion (streaming).
        """
        with _mock_upstream(_REASONING_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "think", "stream": True,
                      "reasoning": {"effort": "medium"}},
            )
        assert resp.status_code == 200, resp.text
        events = _parse_sse(resp.text)
        types = [e["type"] for e in events]
        assert "response.reasoning_summary_text.delta" in types
        assert types.index("response.reasoning_summary_text.delta") < types.index("response.output_text.delta")


# =============================================================================
# Upstream error shaping
# =============================================================================

class TestResponsesUpstreamErrors:
    """Non-200 upstream responses are surfaced as client errors, not hangs."""

    def test_upstream_400_surfaces_error(self, test_client, valid_proxy_api_key):
        """
        What it does: An upstream 400 yields a >=400 client response (not 200).
        Purpose: Errors must be surfaced, not swallowed.
        """
        with _mock_upstream([], status=400,
                            error_body=b'{"message":"Improperly formed request."}'):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "hi", "stream": False},
            )
        assert resp.status_code >= 400

    def test_upstream_context_overflow_maps_to_400(self, test_client, valid_proxy_api_key):
        """
        What it does: Kiro CONTENT_LENGTH_EXCEEDS_THRESHOLD maps to a 400 error body.
        Purpose: Shares the OpenAI-style context-overflow shaping via the executor.
        """
        overflow = (b'{"message":"Input content length exceeds threshold.",'
                    b'"reason":"CONTENT_LENGTH_EXCEEDS_THRESHOLD"}')
        with _mock_upstream([], status=400, error_body=overflow):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={"model": "claude-sonnet-4-5", "input": "hi", "stream": False},
            )
        assert resp.status_code == 400
        # OpenAI-style error envelope
        body = resp.json()
        assert "error" in body or "detail" in body


# =============================================================================
# Input shape handling
# =============================================================================

class TestResponsesInputShapes:
    """Different input forms are accepted end-to-end."""

    def test_list_input_with_prior_tool_turn(self, test_client, valid_proxy_api_key):
        """
        What it does: A multi-item input (message + function_call + output) is accepted.
        Purpose: Codex sends prior tool turns as input items on follow-up requests.
        """
        with _mock_upstream(_CONTENT_CHUNKS):
            resp = test_client.post(
                "/v1/responses", headers=_headers(valid_proxy_api_key),
                json={
                    "model": "claude-sonnet-4-5", "stream": False,
                    "instructions": "sys",
                    "input": [
                        {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "weather?"}]},
                        {"type": "function_call", "call_id": "c1", "name": "get_weather",
                         "arguments": "{}"},
                        {"type": "function_call_output", "call_id": "c1", "output": "Sunny"},
                    ],
                    "tools": [{"type": "function", "name": "get_weather", "parameters": {}}],
                },
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "completed"


# =============================================================================
# Tests for mid-stream upstream disconnects in the shared stream wrapper
# =============================================================================

class TestResponsesStreamUpstreamDisconnect:
    """
    Tests that a mid-stream UpstreamStreamError on /v1/responses is treated as a
    stream failure by routes_common's shared wrapper.
    """

    @patch('kiro.routes_common.debug_logger')
    @patch('kiro.routes_common.KiroHttpClient')
    def test_responses_stream_upstream_disconnect_ends_with_done(
        self, mock_client_class, mock_debug_logger, clean_app, valid_proxy_api_key
    ):
        """
        What it does: When the upstream closes the connection mid-stream, the
                      stream ends with `data: [DONE]`, logs a 502 and flushes
                      debug buffers.
        Purpose: UpstreamStreamError subclasses Exception directly; it must not
                 be logged as a completed 200 with debug buffers discarded.
        """
        from fastapi.testclient import TestClient
        from loguru import logger
        from kiro.streaming_core import UpstreamStreamError

        # Arrange
        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.client = AsyncMock()
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client

        def disconnecting_stream(*args, **kwargs):
            async def _gen():
                yield 'event: response.created\ndata: {"type": "response.created"}\n\n'
                raise UpstreamStreamError("The server closed the connection.", is_retryable=True)
            return _gen()

        log_lines = []
        sink_id = logger.add(log_lines.append, format="{message}")

        # Act
        try:
            with patch('kiro.routes_openai.stream_kiro_to_responses_with_retry', disconnecting_stream), \
                 TestClient(clean_app, raise_server_exceptions=False) as client:
                response = client.post(
                    "/v1/responses",
                    headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                    json={"model": "claude-sonnet-4-5", "input": "Hi", "stream": True},
                )
                text = response.text
        finally:
            logger.remove(sink_id)

        # Assert
        print(f"Body: {text!r}")
        assert text.endswith("data: [DONE]\n\n")
        mock_debug_logger.flush_on_error.assert_called_once_with(502, "The server closed the connection.")
        mock_debug_logger.discard_buffers.assert_not_called()
        assert not any("HTTP 200" in line and "completed" in line for line in log_lines)
        assert any("HTTP 502 - POST /v1/responses (streaming)" in line for line in log_lines)
        mock_client.close.assert_awaited()


_QUOTA_UPSTREAM_BODY = (
    b'{"__type":"com.amazon.kiro.runtimeservice#ServiceQuotaExceededException",'
    b'"message":"You have reached the limit for overages.",'
    b'"reason":"OVERAGE_REQUEST_LIMIT_EXCEEDED"}'
)


def _post_single_account_quota(test_client, endpoint, headers, body):
    """
    Send one request through the account-system executor with one account whose
    upstream always answers with the real Kiro quota 400.

    Args:
        test_client: FastAPI TestClient fixture.
        endpoint: Route path to call.
        headers: Request headers (auth).
        body: JSON request body.

    Returns:
        Tuple of (response, upstream sends, debug_logger mock, report_failure mock).
    """
    import httpx
    from unittest.mock import AsyncMock, Mock, patch
    from kiro.http_client import KiroHttpClient

    app = test_client.app
    account_manager = app.state.account_manager
    assert len(account_manager._accounts) == 1
    sent = []

    def record(method, url, **kwargs):
        sent.append(str(url))
        return Mock()

    async def send(*args, **kwargs):
        return httpx.Response(
            400, headers={"content-type": "application/json"}, content=_QUOTA_UPSTREAM_BODY
        )

    async def request(method, url, **kwargs):
        sent.append(str(url))
        return httpx.Response(
            400, headers={"content-type": "application/json"}, content=_QUOTA_UPSTREAM_BODY
        )

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=record)
    transport.send = AsyncMock(side_effect=send)
    transport.request = AsyncMock(side_effect=request)
    debug_logger = Mock()

    previous_account_system = app.state.account_system
    app.state.account_system = True
    try:
        with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)), \
             patch("kiro.http_client.asyncio.sleep", new=AsyncMock()), \
             patch("kiro.routes_common.debug_logger", new=debug_logger), \
             patch.object(account_manager, "report_failure", new=AsyncMock()) as report_failure:
            response = test_client.post(endpoint, headers=headers, json=body)
    finally:
        app.state.account_system = previous_account_system
    return response, sent, debug_logger, report_failure


def _assert_quota_bookkeeping(sent, debug_logger, report_failure):
    """Shared assertions: no retry, debug flush at 400, RECOVERABLE quota report."""
    from kiro.account_errors import ErrorType

    assert len(sent) == 1, "quota errors must not be retried"
    debug_logger.flush_on_error.assert_called_once()
    assert debug_logger.flush_on_error.call_args.args[0] == 400
    report_failure.assert_awaited_once()
    assert report_failure.await_args.args[2] == ErrorType.RECOVERABLE
    assert report_failure.await_args.args[3] == 400
    assert report_failure.await_args.args[4] == "OVERAGE_REQUEST_LIMIT_EXCEEDED"
    assert report_failure.await_args.kwargs["is_quota_exceeded"] is True


class TestSingleAccountQuotaErrorShape:
    """Single-account quota 400 keeps the OpenAI error envelope (Responses API)."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_responses_single_account_quota_keeps_openai_error_envelope(
        self, stream, test_client, valid_proxy_api_key
    ):
        """
        What it does: one account, upstream quota 400 through the account system.
        Purpose: Quota is RECOVERABLE, but with nothing to fail over to the client
                 must still get the OpenAI envelope (not FastAPI's {"detail"}) and
                 the debug artifact must be flushed.
        """
        # Act
        response, sent, debug_logger, report_failure = _post_single_account_quota(
            test_client,
            "/v1/responses",
            {"Authorization": f"Bearer {valid_proxy_api_key}"},
            {
                "model": "claude-sonnet-4-5",
                "input": "Hi",
                "stream": stream,
            },
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}, sends: {len(sent)}")
        assert response.status_code == 400
        body = response.json()
        assert "detail" not in body
        assert body["error"]["type"] == "kiro_api_error"
        assert body["error"]["code"] == 400
        assert "quota" in body["error"]["message"]
        _assert_quota_bookkeeping(sent, debug_logger, report_failure)


class TestAccountPoolExecutor:
    """Multi-account pool behaviour of the shared executor (Responses API)."""

    def _post(self, post_through_account_pool, key, upstream=(), stream=False, **kwargs):
        """Send one request through the mocked two-account pool."""
        return post_through_account_pool(
            "/v1/responses", {"Authorization": f"Bearer {key}"}, {"model": "claude-sonnet-4-5", "input": "Hi", "stream": stream}, upstream, **kwargs
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_quota_error_triggers_usage_check_and_failover(
        self, stream, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: account A returns the quota 400, account B returns 200.
        Purpose: The quota error checks A's usage once and fails over to B.
        """
        # Act
        response, manager, _ = self._post(
            post_through_account_pool,
            valid_proxy_api_key,
            [(400, _QUOTA_UPSTREAM_BODY), (200, b"")],
            stream=stream,
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert response.status_code == 200
        manager.handle_quota_exceeded.assert_awaited_once_with("acc-a")
        manager.report_success.assert_awaited_once()
        assert manager.report_success.await_args.args[0] == "acc-b"

    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_all_accounts_unavailable_returns_429_with_retry_after(
        self, stream, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: no account is available and the pool is quota-limited.
        Purpose: The client gets 429 with Retry-After and the earliest recovery.
        """
        # Arrange
        now = 1_000_000.0

        # Act
        response, _, _ = self._post(
            post_through_account_pool,
            valid_proxy_api_key,
            accounts_available=False,
            quota_limited=True,
            earliest_recovery=now + 7200,
            wall_now=now,
            stream=stream,
        )

        # Assert
        print(f"Status: {response.status_code}, headers: {dict(response.headers)}, body: {response.text}")
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "7200"
        assert "Earliest recovery" in response.text
        assert "(in 2h)" in response.text

    def test_all_accounts_unavailable_without_quota_keeps_503(
        self, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: no account is available and no account is quota-limited.
        Purpose: Non-quota unavailability keeps the existing 503 without Retry-After.
        """
        # Act
        response, _, _ = self._post(
            post_through_account_pool,
            valid_proxy_api_key,
            accounts_available=False,
            quota_limited=False,
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert response.status_code == 503
        assert "Retry-After" not in response.headers
        assert "No available accounts for this model." in response.text

    def test_all_accounts_unavailable_unknown_recovery_omits_retry_after(
        self, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: the pool is quota-limited but the recovery time is unknown.
        Purpose: 429 is still returned, without a guessed Retry-After.
        """
        # Act
        response, _, _ = self._post(
            post_through_account_pool,
            valid_proxy_api_key,
            accounts_available=False,
            quota_limited=True,
            earliest_recovery=None,
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert response.status_code == 429
        assert "Retry-After" not in response.headers
        assert "Earliest recovery" not in response.text
        assert "All accounts have reached their quota" in response.text

    def test_single_account_quota_error_keeps_400(
        self, test_client, valid_proxy_api_key
    ):
        """
        What it does: one account returns the quota 400.
        Purpose: Single-account mode never returns the pool 429 and never runs
                 the usage check.
        """
        # Arrange
        account_manager = test_client.app.state.account_manager

        # Act
        with patch.object(
            account_manager, "handle_quota_exceeded", new=AsyncMock()
        ) as handle_quota_exceeded:
            response, _, _, _ = _post_single_account_quota(
                test_client, "/v1/responses", {"Authorization": f"Bearer {valid_proxy_api_key}"}, {"model": "claude-sonnet-4-5", "input": "Hi"}
            )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert response.status_code == 400
        assert "Retry-After" not in response.headers
        handle_quota_exceeded.assert_not_awaited()

    def test_failover_deadline_stops_loop(
        self, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: the monotonic clock jumps past the failover deadline after
                      the first attempt.
        Purpose: Only one account is tried and its error is returned.
        """
        # Arrange: loop start reads 0, every later read is 200 (> 120s budget).
        readings = iter([0.0])

        def monotonic_now():
            return next(readings, 200.0)

        # Act
        response, _, http_client = self._post(
            post_through_account_pool,
            valid_proxy_api_key,
            [(429, b'{"message":"Too many requests from account A"}'), (200, b"")],
            monotonic_now=monotonic_now,
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert http_client.request_with_retry.await_count == 1
        assert response.status_code == 503
        assert "Too many requests from account A" in response.text


class TestResponsesUpstreamDisconnectStatus:
    """A non-streaming upstream disconnect on /v1/responses returns 502."""

    @patch('kiro.routes_common.collect_nonstreaming_with_retry', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_responses_nonstreaming_upstream_disconnect_returns_502(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: The non-streaming collector raises UpstreamStreamError.
        Purpose: The client gets 502 with the disconnect message.
        """
        from kiro.streaming_core import UpstreamStreamError

        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client
        mock_collect.side_effect = UpstreamStreamError("The server closed the connection.")

        response = test_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={"model": "claude-sonnet-4-5", "input": "Hi", "stream": False},
        )

        assert response.status_code == 502
        assert response.json()["detail"] == "The server closed the connection."
