# -*- coding: utf-8 -*-

"""
Unit tests for the shared stream lifecycle in kiro/routes_common.py.

Covers the endpoint-agnostic pieces that every API surface goes through:
- keepalive frames while a stream has nothing to forward (_iter_with_keepalive)
- client-disconnect recognition and outcome recording (_make_stream_wrapper)
- cancelling a non-streaming collection when the client disconnects
  (_collect_unless_client_disconnects)
"""

import asyncio
from typing import AsyncGenerator, List
from unittest.mock import AsyncMock, Mock, patch

import pytest

import kiro.observability as obs
from kiro.observability import OUTCOME_CLIENT_DISCONNECTED, RequestMetrics
from kiro.routes_common import (
    SSE_COMMENT_KEEPALIVE,
    ClientDisconnectedError,
    StreamKeepalive,
    _collect_unless_client_disconnects,
    _iter_with_keepalive,
    _make_stream_wrapper,
)
from kiro.streaming_core import UpstreamStreamError

PING = StreamKeepalive(chunk="event: ping\n\n", after_first_chunk=True)
INTERVAL = 0.02


def _metrics() -> RequestMetrics:
    """Build a fresh metrics record for context-bound assertions."""
    return RequestMetrics(request_id="rid", ts="t", method="POST", path="/p")


class _Source:
    """Scripted SSE source recording whether its cleanup ran."""

    def __init__(self, steps: List[object]) -> None:
        """
        Args:
            steps: Strings are yielded, floats are slept, exceptions are raised,
                and ``None`` blocks forever.
        """
        self.steps = steps
        self.closed = False
        self.cancelled = False

    async def gen(self) -> AsyncGenerator[str, None]:
        """Run the script."""
        try:
            for step in self.steps:
                if step is None:
                    await asyncio.Event().wait()
                elif isinstance(step, float):
                    await asyncio.sleep(step)
                elif isinstance(step, BaseException):
                    raise step
                else:
                    yield step
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.closed = True


async def _drain(gen: AsyncGenerator[str, None]) -> List[str]:
    """Collect every chunk of a generator."""
    return [chunk async for chunk in gen]


class TestIterWithKeepaliveSuccess:
    """Keepalive insertion and pass-through."""

    @pytest.mark.asyncio
    async def test_idle_gap_inserts_keepalive_between_chunks(self):
        """
        What it does: A pause longer than the interval yields keepalive frames.
        Purpose: The client must receive bytes while Kiro streams buffered tool input.
        """
        source = _Source(["a", INTERVAL * 5, "b"])

        chunks = await _drain(_iter_with_keepalive(source.gen(), INTERVAL, PING))

        assert chunks[0] == "a" and chunks[-1] == "b"
        assert chunks.count(PING.chunk) >= 2
        assert set(chunks[1:-1]) == {PING.chunk}
        assert source.closed

    @pytest.mark.asyncio
    async def test_fast_source_keeps_order_and_never_sends_keepalive(self):
        """
        What it does: Chunks arriving faster than the interval pass unchanged.
        Purpose: The queue hand-off must not reorder, drop or pad chunks.
        """
        items = [str(i) for i in range(200)]
        source = _Source(list(items))

        chunks = await _drain(_iter_with_keepalive(source.gen(), 5.0, SSE_COMMENT_KEEPALIVE))

        assert chunks == items

    @pytest.mark.asyncio
    async def test_comment_keepalive_may_precede_first_chunk(self):
        """
        What it does: An SSE comment keepalive is sent before any real chunk.
        Purpose: Comments are valid anywhere in an SSE stream.
        """
        source = _Source([INTERVAL * 4, "a"])

        chunks = await _drain(_iter_with_keepalive(source.gen(), INTERVAL, SSE_COMMENT_KEEPALIVE))

        assert chunks[0] == SSE_COMMENT_KEEPALIVE.chunk
        assert chunks[-1] == "a"

    @pytest.mark.asyncio
    async def test_after_first_chunk_keepalive_waits_for_first_chunk(self):
        """
        What it does: A ping-style keepalive is never sent before the first chunk.
        Purpose: Anthropic ping must not precede message_start.
        """
        source = _Source([INTERVAL * 4, "message_start"])

        chunks = await _drain(_iter_with_keepalive(source.gen(), INTERVAL, PING))

        assert chunks == ["message_start"]

    @pytest.mark.asyncio
    async def test_zero_interval_passes_through_and_closes_source(self):
        """
        What it does: interval 0 disables keepalives entirely.
        Purpose: Operators can restore the previous byte-for-byte behaviour.
        """
        source = _Source(["a", INTERVAL * 3, "b"])

        chunks = await _drain(_iter_with_keepalive(source.gen(), 0, PING))

        assert chunks == ["a", "b"]
        assert source.closed


class TestIterWithKeepaliveErrors:
    """Error propagation and cleanup."""

    @pytest.mark.asyncio
    async def test_source_error_propagates_after_preceding_chunks(self):
        """
        What it does: An exception in the source reaches the consumer unchanged.
        Purpose: The stream wrapper's error handling must still see upstream failures.
        """
        error = UpstreamStreamError("upstream closed")
        source = _Source(["a", "b", error])
        received: List[str] = []

        with pytest.raises(UpstreamStreamError) as exc_info:
            async for chunk in _iter_with_keepalive(source.gen(), 5.0, PING):
                received.append(chunk)

        assert exc_info.value is error
        assert received == ["a", "b"]

    @pytest.mark.asyncio
    async def test_consumer_cancellation_cancels_source(self):
        """
        What it does: Cancelling the consumer cancels the blocked source.
        Purpose: A client disconnect must stop reading the upstream stream.
        """
        source = _Source(["a", None])
        started = asyncio.Event()

        async def consume() -> None:
            async for _ in _iter_with_keepalive(source.gen(), 5.0, PING):
                started.set()

        task = asyncio.ensure_future(consume())
        await started.wait()
        await asyncio.sleep(0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert source.cancelled and source.closed

    @pytest.mark.asyncio
    async def test_early_aclose_finalizes_source(self):
        """
        What it does: Closing the generator mid-stream finalizes the source.
        Purpose: GeneratorExit from the server must not leave the upstream open.
        """
        source = _Source(["a", None])
        gen = _iter_with_keepalive(source.gen(), 5.0, PING)

        assert await gen.__anext__() == "a"
        await gen.aclose()

        assert source.closed


class TestStreamWrapperOutcome:
    """Disconnect recognition and outcome recording in the stream wrapper."""

    def _wrapper(self, source: _Source, http_client: Mock):
        return _make_stream_wrapper(
            endpoint="/v1/messages",
            http_client=http_client,
            stream_source=source.gen(),
        )()

    @pytest.mark.asyncio
    async def test_cancelled_stream_records_client_disconnected(self):
        """
        What it does: Task cancellation (Starlette disconnect) is a client disconnect.
        Purpose: It was logged and recorded as 'completed', hiding aborted streams.
        """
        metrics = _metrics()
        token = obs._current_metrics.set(metrics)
        http_client = Mock(close=AsyncMock())
        source = _Source(["a", None])
        started = asyncio.Event()

        async def consume() -> None:
            async for _ in self._wrapper(source, http_client):
                started.set()

        try:
            task = asyncio.ensure_future(consume())
            await started.wait()
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            obs._current_metrics.reset(token)

        assert metrics.outcome == OUTCOME_CLIENT_DISCONNECTED
        http_client.close.assert_awaited_once()
        assert source.closed

    @pytest.mark.asyncio
    async def test_generator_exit_records_client_disconnected(self):
        """
        What it does: Closing the wrapper generator records a client disconnect.
        Purpose: Both server disconnect mechanisms must give the same outcome.
        """
        metrics = _metrics()
        token = obs._current_metrics.set(metrics)
        http_client = Mock(close=AsyncMock())
        source = _Source(["a", None])
        try:
            gen = self._wrapper(source, http_client)
            assert await gen.__anext__() == "a"
            await gen.aclose()
        finally:
            obs._current_metrics.reset(token)

        assert metrics.outcome == OUTCOME_CLIENT_DISCONNECTED
        http_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_completed_stream_leaves_outcome_to_middleware(self):
        """
        What it does: A finished stream does not set an outcome itself.
        Purpose: Normal completion keeps the status-derived 'completed' outcome.
        """
        metrics = _metrics()
        token = obs._current_metrics.set(metrics)
        http_client = Mock(close=AsyncMock())
        try:
            chunks = await _drain(self._wrapper(_Source(["a", "b"]), http_client))
        finally:
            obs._current_metrics.reset(token)

        assert chunks == ["a", "b"]
        assert metrics.outcome is None
        http_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_upstream_error_is_not_a_client_disconnect(self):
        """
        What it does: An upstream failure emits the terminal frame, ends the
                      stream without raising, and records the request as an error.
        Purpose: Errors must stay errors, not be mislabelled as disconnects; and
                 an exception escaping after the response started would make the
                 server cut the body before the terminal frame is delivered.
        """
        metrics = _metrics()
        token = obs._current_metrics.set(metrics)
        http_client = Mock(close=AsyncMock())
        received: List[str] = []
        try:
            async for chunk in self._wrapper(
                _Source(["a", UpstreamStreamError("gone")]), http_client
            ):
                received.append(chunk)
        finally:
            obs._current_metrics.reset(token)

        assert received == ["a", "data: [DONE]\n\n"]
        assert metrics.outcome == obs.OUTCOME_ERROR
        http_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_wrapper_uses_configured_interval_and_keepalive(self):
        """
        What it does: The wrapper reads STREAMING_KEEPALIVE_INTERVAL at stream time.
        Purpose: The setting and the endpoint's keepalive frame are honoured.
        """
        http_client = Mock(close=AsyncMock())
        with patch("kiro.routes_common.kiro_config.STREAMING_KEEPALIVE_INTERVAL", INTERVAL):
            chunks = await _drain(
                _make_stream_wrapper(
                    endpoint="/v1/messages",
                    http_client=http_client,
                    stream_source=_Source(["start", INTERVAL * 4, "end"]).gen(),
                    stream_keepalive=PING,
                )()
            )

        assert chunks[0] == "start" and chunks[-1] == "end"
        assert PING.chunk in chunks


class TestCollectUnlessClientDisconnects:
    """Cancelling non-streaming collection on client disconnect."""

    @staticmethod
    def _receive(disconnect: asyncio.Event, extra: List[dict] = ()):
        messages = list(extra)

        async def receive() -> dict:
            if messages:
                return messages.pop(0)
            await disconnect.wait()
            return {"type": "http.disconnect"}

        return receive

    @pytest.mark.asyncio
    async def test_returns_result_when_collection_finishes_first(self):
        """
        What it does: A normal collection returns its result.
        Purpose: Watching for disconnects must not change successful requests.
        """
        async def collect() -> dict:
            await asyncio.sleep(0.01)
            return {"ok": True}

        result = await _collect_unless_client_disconnects(
            collect(), self._receive(asyncio.Event())
        )

        assert result == {"ok": True}

    @pytest.mark.asyncio
    async def test_disconnect_cancels_collection(self):
        """
        What it does: A client disconnect cancels the in-flight collection.
        Purpose: The upstream generation must stop when nobody waits for it.
        """
        cancelled = asyncio.Event()
        started = asyncio.Event()

        async def collect() -> dict:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return {}

        disconnect = asyncio.Event()
        task = asyncio.ensure_future(
            _collect_unless_client_disconnects(collect(), self._receive(disconnect))
        )
        await started.wait()
        disconnect.set()

        with pytest.raises(ClientDisconnectedError):
            await task
        assert cancelled.is_set()

    @pytest.mark.asyncio
    async def test_non_disconnect_messages_are_ignored(self):
        """
        What it does: Messages other than http.disconnect do not stop collection.
        Purpose: Only a real disconnect may cancel the request.
        """
        async def collect() -> str:
            await asyncio.sleep(0.02)
            return "done"

        receive = self._receive(
            asyncio.Event(), extra=[{"type": "http.request", "body": b"", "more_body": False}]
        )

        assert await _collect_unless_client_disconnects(collect(), receive) == "done"

    @pytest.mark.asyncio
    async def test_watcher_failure_falls_back_to_collection(self):
        """
        What it does: A failing receive callable does not fail the request.
        Purpose: The disconnect watch is best effort.
        """
        async def collect() -> str:
            await asyncio.sleep(0.02)
            return "done"

        async def broken_receive() -> dict:
            raise RuntimeError("receive failed")

        assert await _collect_unless_client_disconnects(collect(), broken_receive) == "done"

    @pytest.mark.asyncio
    async def test_collection_error_propagates(self):
        """
        What it does: An exception from the collection reaches the caller.
        Purpose: Existing upstream error handling must keep working.
        """
        async def collect() -> None:
            raise UpstreamStreamError("upstream closed")

        with pytest.raises(UpstreamStreamError):
            await _collect_unless_client_disconnects(collect(), self._receive(asyncio.Event()))

    @pytest.mark.asyncio
    async def test_without_receive_awaits_collection(self):
        """
        What it does: receive=None awaits the collection directly.
        Purpose: Callers without a request context keep the old behaviour.
        """
        async def collect() -> int:
            return 7

        assert await _collect_unless_client_disconnects(collect(), None) == 7


class TestClosingStreamingResponse:
    """The streaming response finalizes its body generator before returning."""

    @pytest.mark.asyncio
    async def test_cancelled_send_finalizes_body_before_return(self):
        """
        What it does: When send() is cancelled, the body generator's cleanup has
        run by the time the response returns.
        Purpose: Live clients that stop reading get the cancellation in send();
        the suspended generator used to be finalized only after the request was
        recorded as 'completed', with the upstream still open until then.
        """
        from kiro.routes_common import _ClosingStreamingResponse

        finalized = asyncio.Event()

        async def body() -> AsyncGenerator[str, None]:
            try:
                while True:
                    yield "chunk"
            finally:
                finalized.set()

        sends = 0

        async def send(message: dict) -> None:
            nonlocal sends
            sends += 1
            if message["type"] == "http.response.body":
                raise asyncio.CancelledError()

        async def receive() -> dict:
            await asyncio.Event().wait()
            return {}

        response = _ClosingStreamingResponse(body(), media_type="text/event-stream")
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}

        with pytest.raises(asyncio.CancelledError):
            await response(scope, receive, send)

        assert finalized.is_set()
        assert sends == 2

    @pytest.mark.asyncio
    async def test_completed_response_closes_body_once(self):
        """
        What it does: A normal response sends every chunk and closes cleanly.
        Purpose: The extra close must be harmless on an exhausted generator.
        """
        from kiro.routes_common import _ClosingStreamingResponse

        async def body() -> AsyncGenerator[str, None]:
            yield "a"
            yield "b"

        bodies: List[bytes] = []

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body":
                bodies.append(message.get("body", b""))

        async def receive() -> dict:
            await asyncio.Event().wait()
            return {}

        response = _ClosingStreamingResponse(body(), media_type="text/event-stream")
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

        assert bodies == [b"a", b"b", b""]


class TestAdmissionErrors:
    """Gateway error shaping for member admission rejections."""

    def test_rate_limited_reaches_builder_only_when_true(self):
        """
        What it does: Calls _gateway_error with and without rate_limited.
        Purpose: A builder written for the old contract (no rate_limited
        argument) keeps working for every other gateway error.
        """
        from kiro.routes_common import _gateway_error

        seen: List[dict] = []

        def old_builder(status_code: int, message: str, *, invalid_request: bool = False) -> dict:
            seen.append({"invalid_request": invalid_request})
            return {"message": message}

        response = _gateway_error(old_builder, 503, "Account unavailable")
        assert response.status_code == 503
        assert seen == [{"invalid_request": False}]

        builder = Mock(return_value={"message": "m"})
        _gateway_error(builder, 429, "m", rate_limited=True)
        builder.assert_called_once_with(429, "m", invalid_request=False, rate_limited=True)

    def test_admission_error_openai_raises_with_retry_after(self):
        """
        What it does: Shapes a concurrency rejection without a builder (OpenAI).
        Purpose: OpenAI clients get {"detail": ...} through HTTPException plus Retry-After.
        """
        from fastapi import HTTPException

        from kiro.platform.runtime import Rejection
        from kiro.routes_common import _admission_error

        with pytest.raises(HTTPException) as caught:
            _admission_error(Rejection(429, "Too many concurrent requests", 1), None)
        assert caught.value.status_code == 429
        assert caught.value.detail == "Too many concurrent requests"
        assert caught.value.headers == {"Retry-After": "1"}

    def test_admission_error_anthropic_envelope(self):
        """
        What it does: Shapes a 429 and the fail-closed 503 with the Anthropic builder.
        Purpose: Only the member 429 is a rate_limit_error; the 503 stays api_error.
        """
        import json

        from kiro.platform.runtime import Rejection
        from kiro.routes_anthropic import _anthropic_client_error
        from kiro.routes_common import _admission_error

        limited = _admission_error(Rejection(429, "used up", 3600), _anthropic_client_error)
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "3600"
        assert json.loads(limited.body) == {
            "type": "error", "error": {"type": "rate_limit_error", "message": "used up"}
        }

        unavailable = _admission_error(
            Rejection(503, "Platform request tracking is unavailable.", 1), _anthropic_client_error
        )
        assert unavailable.status_code == 503
        assert json.loads(unavailable.body)["error"]["type"] == "api_error"


class TestCreditSinks:
    """Where one metered amount goes on each request path."""

    def test_account_sink_feeds_pool_and_ticket(self):
        """
        What it does: Feeds the account-system sink one amount inside a ticket holder.
        Purpose: The account pool estimate and the member ticket both receive it.
        """
        from kiro.platform.ticket import RequestTicket, bind_ticket, ticket_holder
        from kiro.routes_common import _record_account_credits

        manager = Mock()
        ticket = RequestTicket(
            member_id=1, member_name="Alice", key_id=1, period="2026-11", started_at=0.0
        )
        with ticket_holder():
            bind_ticket(ticket)
            _record_account_credits(manager, "acc-a", 1.25)
        manager.record_credits.assert_called_once_with("acc-a", 1.25)
        assert ticket.credits_by_account == {"acc-a": 1.25}

    def test_account_sink_without_ticket_still_feeds_pool(self):
        """
        What it does: Feeds the sink with no ticket (platform off).
        Purpose: Account pool metering is unchanged when there is no member.
        """
        from kiro.routes_common import _record_account_credits

        manager = Mock()
        _record_account_credits(manager, "acc-a", 2.0)
        manager.record_credits.assert_called_once_with("acc-a", 2.0)


class TestAdmitMemberRequest:
    """The one admission entry point shared by every generation path."""

    def test_no_runtime_admits(self):
        """
        What it does: Calls the helper with the platform off (no runtime).
        Purpose: Platform off never rejects and never touches a runtime.
        """
        from kiro.routes_common import admit_member_request

        with patch("kiro.routes_common.get_active_runtime", return_value=None):
            assert admit_member_request(
                model="m", stream=False, endpoint="/v1/messages"
            ) is None

    def test_rejection_uses_the_surface_envelope(self):
        """
        What it does: Lets the runtime reject, with and without a builder.
        Purpose: The helper passes the request facts to admit() and shapes the
        rejection exactly like the executor (builder body, or HTTPException).
        """
        import json

        from fastapi import HTTPException

        from kiro.platform.runtime import Rejection
        from kiro.routes_anthropic import _anthropic_client_error
        from kiro.routes_common import admit_member_request

        runtime = Mock()
        runtime.admit.return_value = Rejection(429, "used up", 60)
        with patch("kiro.routes_common.get_active_runtime", return_value=runtime):
            response = admit_member_request(
                model="m", stream=True, endpoint="/v1/messages",
                build_client_error=_anthropic_client_error,
            )
            with pytest.raises(HTTPException) as caught:
                admit_member_request(model="m", stream=False, endpoint="/v1/chat/completions")

        runtime.admit.assert_any_call(model="m", stream=True, endpoint="/v1/messages")
        assert response.status_code == 429
        assert response.headers["retry-after"] == "60"
        assert json.loads(response.body)["error"]["type"] == "rate_limit_error"
        assert caught.value.status_code == 429
        assert caught.value.headers == {"Retry-After": "60"}
