# -*- coding: utf-8 -*-

"""
Unit tests for kiro.upstream_diagnostics.

Covers the send-time registry, the data-arrival tracker, open tool-call
detection and the client-facing message for a broken upstream response.
"""

import gc
import weakref
from typing import Optional
from unittest.mock import MagicMock

import pytest

from kiro.upstream_diagnostics import (
    FLUSH_SECONDS,
    LONG_SILENCE_SECONDS,
    MAX_TOOL_NAME_CHARS,
    OpenToolCall,
    StreamActivity,
    StreamInterruption,
    describe_interruption,
    open_tool_call,
    record_request_sent,
    request_sent_at,
)

BASE_MESSAGE = (
    "The server closed the connection before the response was complete. "
    "This is usually a temporary upstream issue - please retry the request."
)


class FakeClock:
    """Monotonic clock driven by the test."""

    def __init__(self, start: float = 1000.0) -> None:
        """
        Args:
            start: Initial clock value in seconds.
        """
        self.now = start

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """
        Move the clock forward.

        Args:
            seconds: Seconds to add.
        """
        self.now += seconds


class _Response:
    """Plain object standing in for an httpx.Response (hashable, weakref-able)."""


def _interruption(
    silence: float,
    *,
    elapsed: float = 130.0,
    received: int = 1200,
    from_request: bool = True,
    tool: Optional[OpenToolCall] = None,
) -> StreamInterruption:
    """Build an interruption summary for message tests."""
    return StreamInterruption(
        elapsed_seconds=elapsed,
        closing_silence_seconds=silence,
        bytes_received=received,
        measured_from_request=from_request,
        open_tool=tool,
    )


class TestRequestSentRegistry:
    """Tests for record_request_sent() and request_sent_at()."""

    def test_recorded_send_time_is_returned(self) -> None:
        """
        What it does: A recorded send time is returned for the same response.
        Purpose: The parser measures silence from the moment the request was sent.
        """
        response = _Response()

        record_request_sent(response, 42.5)

        assert request_sent_at(response) == 42.5

    def test_unknown_response_returns_none(self) -> None:
        """
        What it does: A response without a record has no send time.
        Purpose: Callers fall back to measuring from the start of parsing.
        """
        assert request_sent_at(_Response()) is None

    def test_unhashable_response_is_ignored(self) -> None:
        """
        What it does: An unhashable object neither raises on record nor on lookup.
        Purpose: Diagnostics must never break a request.
        """
        unhashable = {"not": "hashable"}

        record_request_sent(unhashable, 1.0)

        assert request_sent_at(unhashable) is None

    def test_object_without_weakref_support_is_ignored(self) -> None:
        """
        What it does: An object that cannot be weakly referenced is ignored.
        Purpose: Same guarantee for hashable but non-weakref-able values.
        """
        record_request_sent(12345, 1.0)

        assert request_sent_at(12345) is None

    def test_entry_does_not_keep_response_alive(self) -> None:
        """
        What it does: A recorded response can still be garbage collected.
        Purpose: The registry must not leak one entry per upstream request.
        """
        response = _Response()
        record_request_sent(response, 7.0)
        alive = weakref.ref(response)

        del response
        gc.collect()

        assert alive() is None

    def test_mock_response_is_supported(self) -> None:
        """
        What it does: Mock responses (as used across the test suite) can be recorded.
        Purpose: Integration tests drive the real send path with mocked responses.
        """
        response = MagicMock()

        record_request_sent(response, 3.0)

        assert request_sent_at(response) == 3.0


class TestStreamActivity:
    """Tests for the data-arrival tracker."""

    def test_wait_before_first_chunk_counts_as_silence(self) -> None:
        """
        What it does: The wait from the send time to the first chunk is a silence.
        Purpose: A buffering proxy can hold everything and release it right before
                 closing; only the wait before that burst shows the real silence.
        """
        clock = FakeClock()
        response = _Response()
        record_request_sent(response, clock.now)
        activity = StreamActivity.for_response(response, clock=clock)

        clock.advance(124.7)
        activity.record_chunk(133)
        activity.record_chunk(935)
        clock.advance(0.005)
        result = activity.interruption(None)

        assert result.measured_from_request is True
        assert result.closing_silence_seconds == pytest.approx(124.7)
        assert result.elapsed_seconds == pytest.approx(124.705)
        assert result.bytes_received == 1068
        assert result.long_silence is True

    def test_silence_before_final_flush_mid_stream_counts(self) -> None:
        """
        What it does: Mid-stream, a long silence ended by a flush right before the
                      break is the closing silence.
        Purpose: Production case - reasoning streamed normally, then the model
                 wrote a large tool call; the proxy flushed and closed.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(20)
        activity.record_chunk(10)
        clock.advance(5)
        activity.record_chunk(10)
        clock.advance(121)
        activity.record_chunk(10)
        activity.record_chunk(10)
        clock.advance(0.005)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(121)
        assert result.elapsed_seconds == pytest.approx(146.005)

    def test_earlier_silence_followed_by_streaming_is_not_blamed(self) -> None:
        """
        What it does: A long silence that ended long before the break, followed by
                      steady data, is not reported as the cause.
        Purpose: Regression - a 70 s tool call that completed, then 300 s of normal
                 streaming, then an unrelated cut was blamed on the 70 s silence.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(70)
        activity.record_chunk(100)
        for _ in range(600):
            clock.advance(0.5)
            activity.record_chunk(10)
        clock.advance(0.2)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(0.2)
        assert result.long_silence is False

    def test_earlier_silence_followed_by_periodic_flushes_is_not_blamed(self) -> None:
        """
        What it does: With a proxy that flushes every few seconds, a cut right after
                      a flush reports that flush's short gap, not an older silence.
        Purpose: Buffering proxies deliver data in bursts; only the last gap matters.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(70)
        activity.record_chunk(100)
        for _ in range(20):
            clock.advance(5.5)
            activity.record_chunk(200)
        clock.advance(0.01)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(5.5)
        assert result.long_silence is False

    def test_chunks_within_flush_window_form_one_flush(self) -> None:
        """
        What it does: Chunks exactly FLUSH_SECONDS apart belong to one flush, so a
                      break right after them reports the silence before the flush.
        Purpose: Pins the inclusive grouping boundary.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(100)
        activity.record_chunk(10)
        clock.advance(FLUSH_SECONDS)
        activity.record_chunk(10)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(100)

    def test_chunk_just_past_flush_window_starts_new_flush(self) -> None:
        """
        What it does: A chunk just over FLUSH_SECONDS after the previous one starts
                      a new flush, whose short gap is then the closing silence.
        Purpose: Pins the other side of the grouping boundary.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(100)
        activity.record_chunk(10)
        clock.advance(FLUSH_SECONDS + 0.01)
        activity.record_chunk(10)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(FLUSH_SECONDS + 0.01)

    def test_break_after_flush_window_uses_trailing_silence(self) -> None:
        """
        What it does: When the break comes later than FLUSH_SECONDS after the last
                      flush started, only the time since the last data counts.
        Purpose: Data that arrived and then sat idle is not a flush-and-close.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(121)
        activity.record_chunk(10)
        clock.advance(FLUSH_SECONDS + 0.5)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(FLUSH_SECONDS + 0.5)

    def test_silence_after_last_chunk_counts(self) -> None:
        """
        What it does: The time from the last chunk to the break is a silence too.
        Purpose: Covers a proxy (or read timeout) that closes without flushing.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)

        clock.advance(2)
        activity.record_chunk(100)
        clock.advance(300)
        result = activity.interruption(None)

        assert result.closing_silence_seconds == pytest.approx(300)

    def test_no_chunks_measures_from_start(self) -> None:
        """
        What it does: With no data at all, the whole wait is the silence.
        Purpose: A break on the very first read still gets a diagnosis.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=False, clock=clock)

        clock.advance(65)
        result = activity.interruption(None)

        assert result.bytes_received == 0
        assert result.closing_silence_seconds == pytest.approx(65)
        assert result.measured_from_request is False

    def test_unrecorded_response_starts_at_clock(self) -> None:
        """
        What it does: Without a recorded send time, measuring starts at creation.
        Purpose: Responses from paths that do not record a send time still work.
        """
        clock = FakeClock(500.0)
        activity = StreamActivity.for_response(_Response(), clock=clock)

        clock.advance(3)
        result = activity.interruption(None)

        assert result.measured_from_request is False
        assert result.elapsed_seconds == pytest.approx(3)

    def test_open_tool_is_attached(self) -> None:
        """
        What it does: The open tool call passed in is kept in the summary.
        Purpose: The message names the tool the model was writing.
        """
        clock = FakeClock()
        activity = StreamActivity(clock.now, measured_from_request=True, clock=clock)
        tool = OpenToolCall(name="Write", argument_bytes=35)

        assert activity.interruption(tool).open_tool == tool


class TestLongSilenceBoundary:
    """Boundary tests for StreamInterruption.long_silence."""

    def test_exactly_threshold_is_long(self) -> None:
        """
        What it does: A silence equal to the threshold counts as long.
        Purpose: Pins the inclusive boundary.
        """
        assert _interruption(LONG_SILENCE_SECONDS).long_silence is True

    def test_just_below_threshold_is_not_long(self) -> None:
        """
        What it does: A silence just under the threshold does not count.
        Purpose: Ordinary first-byte waits keep the generic message.
        """
        assert _interruption(LONG_SILENCE_SECONDS - 0.01).long_silence is False


class TestOpenToolCall:
    """Tests for open_tool_call()."""

    def test_reads_name_and_argument_size(self) -> None:
        """
        What it does: Returns the tool name and the UTF-8 size of its arguments.
        Purpose: Multibyte argument text must be counted in bytes, not characters.
        """
        parser = MagicMock()
        parser.current_tool_call = {
            "id": "tooluse_1",
            "type": "function",
            "function": {"name": "Write", "arguments": '{"content": "计划"}'},
        }

        result = open_tool_call(parser)

        assert result == OpenToolCall(name="Write", argument_bytes=len('{"content": "计划"}'.encode("utf-8")))

    def test_no_open_call_returns_none(self) -> None:
        """
        What it does: A parser with no open call yields None.
        Purpose: Text-only streams get no tool clause.
        """
        parser = MagicMock()
        parser.current_tool_call = None

        assert open_tool_call(parser) is None

    def test_parser_without_attribute_returns_none(self) -> None:
        """
        What it does: An object without current_tool_call yields None.
        Purpose: Any parser stand-in is tolerated.
        """
        assert open_tool_call(object()) is None

    def test_mock_attribute_is_not_mistaken_for_a_call(self) -> None:
        """
        What it does: A non-dict current_tool_call (e.g. a Mock) yields None.
        Purpose: Mocked parsers in other tests must not produce fake tool names.
        """
        assert open_tool_call(MagicMock()) is None

    @pytest.mark.parametrize(
        "current",
        [
            {"function": "not a dict"},
            {"id": "x"},
        ],
        ids=["function-not-dict", "function-missing"],
    )
    def test_malformed_call_returns_none(self, current: dict) -> None:
        """
        What it does: A call without a function mapping yields None.
        Purpose: Malformed parser state never raises.
        """
        parser = MagicMock()
        parser.current_tool_call = current

        assert open_tool_call(parser) is None

    def test_lone_surrogate_in_arguments_is_counted(self) -> None:
        """
        What it does: Arguments ending in a lone surrogate are measured without raising.
        Purpose: A cut can split an escaped surrogate pair across two Kiro events;
                 strict UTF-8 encoding raised inside the error handler and masked
                 the original disconnect.
        """
        parser = MagicMock()
        parser.current_tool_call = {"function": {"name": "Write", "arguments": '{"content": "\ud83d'}}

        result = open_tool_call(parser)

        assert result == OpenToolCall(name="Write", argument_bytes=len('{"content": "'.encode()) + 3)

    def test_non_string_fields_are_tolerated(self) -> None:
        """
        What it does: Non-string name and arguments become "" and 0 bytes.
        Purpose: Unexpected upstream values never break the error path.
        """
        parser = MagicMock()
        parser.current_tool_call = {"function": {"name": None, "arguments": {"a": 1}}}

        assert open_tool_call(parser) == OpenToolCall(name="", argument_bytes=0)


class TestDescribeInterruption:
    """Tests for describe_interruption()."""

    def test_long_silence_with_tool_names_tool_and_advice(self) -> None:
        """
        What it does: A long silence with an open tool call names the tool, the
                      silence and the elapsed time, and advises smaller tool calls.
        Purpose: The production case - a whole file written in one tool call.
        """
        tool = OpenToolCall(name="Write", argument_bytes=35)

        message = describe_interruption(BASE_MESSAGE, _interruption(124.7, elapsed=124.7, tool=tool))

        assert "closed 125s after the request was sent." in message
        assert "no data arrived for 125s, while the model" in message
        assert "tool 'Write' (35 bytes received)" in message
        assert "smaller tool calls" in message
        assert "temporary upstream issue" not in message

    def test_long_silence_without_tool_names_likely_cause_only(self) -> None:
        """
        What it does: A long silence without an open call explains the silence and
                      names a large tool call only as a common cause.
        Purpose: Without an open tool call the gateway cannot know the cause, so
                 it must not claim one or say that a retry will fail.
        """
        message = describe_interruption(BASE_MESSAGE, _interruption(130.0))

        assert "no data arrived for 130s." in message
        assert "while the model was writing" not in message
        assert "A common cause is one large tool call" in message
        assert "several parts" in message
        assert "retrying the same request usually fails" not in message

    def test_short_silence_keeps_base_message_and_adds_details(self) -> None:
        """
        What it does: A short silence keeps the classifier's message and appends
                      the connection details.
        Purpose: An ordinary disconnect is still reported as possibly transient.
        """
        message = describe_interruption(BASE_MESSAGE, _interruption(2.3, elapsed=30.25, received=2048))

        assert message.startswith(BASE_MESSAGE)
        assert "closed 30.2s after the request was sent" in message
        assert "no data for 2.3s before the break" in message
        assert "2.0 KB received." in message

    def test_short_silence_with_tool_mentions_tool(self) -> None:
        """
        What it does: The tool clause is added to the details as well.
        Purpose: The open tool call is useful even when the silence was short.
        """
        tool = OpenToolCall(name="Bash", argument_bytes=12)

        message = describe_interruption(BASE_MESSAGE, _interruption(1.0, tool=tool))

        assert "tool 'Bash' (12 bytes received)." in message

    def test_unknown_send_time_says_response_started(self) -> None:
        """
        What it does: Without a send time, the reference is the response start.
        Purpose: The message never claims a measurement it did not make.
        """
        long_message = describe_interruption(BASE_MESSAGE, _interruption(90.0, from_request=False))
        short_message = describe_interruption(BASE_MESSAGE, _interruption(1.0, from_request=False))

        assert "after the response started" in long_message
        assert "after the response started" in short_message
        assert "request was sent" not in long_message + short_message

    def test_empty_tool_name_is_described_generically(self) -> None:
        """
        What it does: An open call without a name is called "a tool call".
        Purpose: No empty quotes in the message.
        """
        tool = OpenToolCall(name="", argument_bytes=0)

        message = describe_interruption(BASE_MESSAGE, _interruption(90.0, tool=tool))

        assert "arguments of a tool call (0 bytes received)" in message
        assert "''" not in message

    def test_long_tool_name_is_truncated(self) -> None:
        """
        What it does: Tool names are capped at MAX_TOOL_NAME_CHARS.
        Purpose: Client-supplied names cannot blow up the error message.
        """
        tool = OpenToolCall(name="x" * (MAX_TOOL_NAME_CHARS + 50), argument_bytes=1)

        message = describe_interruption(BASE_MESSAGE, _interruption(90.0, tool=tool))

        assert f"tool '{'x' * MAX_TOOL_NAME_CHARS}'" in message
        assert "x" * (MAX_TOOL_NAME_CHARS + 1) not in message

    @pytest.mark.parametrize(
        "name",
        ["Wri\nte", "Write\r\nINFO forged line", "\x1b[31mWrite", "Write\ud83d", "Wri\x00te"],
        ids=["newline", "crlf-log-forgery", "ansi-escape", "lone-surrogate", "nul"],
    )
    def test_unprintable_tool_name_characters_are_replaced(self, name: str) -> None:
        """
        What it does: Control characters, line breaks and lone surrogates in the
                      tool name become "?" in the message.
        Purpose: The name is client-supplied and ends up in log lines and error
                 bodies; it must not forge log lines or break encoders.
        """
        tool = OpenToolCall(name=name, argument_bytes=1)

        message = describe_interruption(BASE_MESSAGE, _interruption(90.0, tool=tool))

        assert message.isprintable()
        message.encode("utf-8")  # must not raise
        assert "?" in message

    @pytest.mark.parametrize(
        ("received", "expected"),
        [
            (0, "0 bytes"),
            (1023, "1023 bytes"),
            (1024, "1.0 KB"),
            (1024 * 1024 - 1, "1024.0 KB"),
            (1024 * 1024, "1.0 MB"),
            (5 * 1024 * 1024 + 512 * 1024, "5.5 MB"),
        ],
    )
    def test_byte_counts_are_formatted(self, received: int, expected: str) -> None:
        """
        What it does: Byte counts are formatted as bytes, KB or MB.
        Purpose: Pins the unit boundaries.
        """
        message = describe_interruption(BASE_MESSAGE, _interruption(1.0, received=received))

        assert f"{expected} received." in message
