# -*- coding: utf-8 -*-

# Kiro Gateway
# https://github.com/jwadow/kiro-gateway
# Copyright (C) 2025 Jwadow
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
Diagnostics for upstream Kiro responses that end before they are complete.

When the upstream connection breaks mid-response, the transport error alone
("peer closed connection") does not say why. This module records how data
arrived on the connection and turns that into an actionable message:

- how long after the request was sent the connection broke;
- how long the connection had been silent when it broke. A proxy that buffers
  the response may release everything it holds in one flush just before it
  closes, so when the break follows such a flush, the silence before the flush
  is the one that ended the stream;
- how much data arrived;
- which tool call the model was writing, if one was still open.

Kiro sends nothing while the model writes one long tool-call argument, so a
large single tool call can keep the connection silent for minutes. A proxy
between the gateway and Kiro may close such a connection (one deployment closed
it after about 120 seconds without data). The message then tells the user to
split the work into smaller tool calls instead of only suggesting a retry.

The diagnosis covers breaks after the response started. A connection that
breaks before the response headers arrive fails inside the HTTP client and keeps
its generic error.

The module is shared by every API surface: ``streaming_core.parse_kiro_stream``
builds the message, so OpenAI Chat, OpenAI Responses and Anthropic Messages, in
streaming and non-streaming mode, report the same diagnosis.
"""

import time
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Optional

from kiro.tool_names import MAX_TOOL_NAME_LENGTH

# A disconnect after at least this long without upstream data is treated as a
# silent-connection cut. Waits for the first byte stay well below it for
# normal requests (tens of seconds with a large context), while the cut seen in
# practice happened after about 120 seconds of silence.
LONG_SILENCE_SECONDS: float = 60.0

# Chunks that arrive closer together than this belong to one flush (burst).
# A proxy releasing buffered data writes it within milliseconds.
FLUSH_SECONDS: float = 1.0

# Kiro returns the tool name it was given: the client's name, or the gateway's
# alias for names Kiro rejects (see kiro.tool_names). Cap what goes into messages.
MAX_TOOL_NAME_CHARS: int = MAX_TOOL_NAME_LENGTH

_BYTES_PER_KB: int = 1024

# Send time of each upstream response, keyed weakly so entries vanish with the
# response object. Written by the HTTP layer, read by the stream parser.
_request_sent_at: "weakref.WeakKeyDictionary[Any, float]" = weakref.WeakKeyDictionary()


def record_request_sent(response: Any, sent_at: float) -> None:
    """
    Remember when the request that produced ``response`` was sent.

    Args:
        response: Upstream response object (normally ``httpx.Response``).
        sent_at: ``time.monotonic()`` value taken just before the request was sent.
    """
    try:
        _request_sent_at[response] = sent_at
    except TypeError:
        # Objects that cannot be weakly referenced or hashed simply get no send
        # time; diagnostics then measure from the start of parsing.
        pass


def request_sent_at(response: Any) -> Optional[float]:
    """
    Return when the request that produced ``response`` was sent.

    Args:
        response: Upstream response object.

    Returns:
        The recorded ``time.monotonic()`` value, or None if none was recorded.
    """
    try:
        return _request_sent_at.get(response)
    except TypeError:
        return None


@dataclass(frozen=True)
class OpenToolCall:
    """
    A tool call that was still being written when the stream broke.

    Attributes:
        name: Tool name as sent by Kiro (may be empty, or the gateway's alias for
            a client name that Kiro rejects).
        argument_bytes: UTF-8 size of the argument text received so far.
    """

    name: str
    argument_bytes: int


@dataclass(frozen=True)
class StreamInterruption:
    """
    What the gateway saw on an upstream connection that broke.

    Attributes:
        elapsed_seconds: Time from the reference point to the break.
        closing_silence_seconds: How long the connection had been silent when it
            broke: the time since the last data, or, when the last data arrived
            in one flush right before the break, the silence before that flush.
        bytes_received: Response body bytes received.
        measured_from_request: True when the reference point is the moment the
            request was sent; False when it is the start of parsing.
        open_tool: The tool call still being written, or None.
    """

    elapsed_seconds: float
    closing_silence_seconds: float
    bytes_received: int
    measured_from_request: bool
    open_tool: Optional[OpenToolCall] = None

    @property
    def long_silence(self) -> bool:
        """
        Whether the connection was silent long enough to explain the break.

        Returns:
            True if the closing silence reached ``LONG_SILENCE_SECONDS``.
        """
        return self.closing_silence_seconds >= LONG_SILENCE_SECONDS


class StreamActivity:
    """
    Track when data arrives on one upstream response.

    Times are taken when the gateway reads data. If the client stops reading,
    the gateway reads later too, and that pause counts as upstream silence.

    Args:
        started_at: Reference point (``time.monotonic()``), normally the send time.
        measured_from_request: Whether ``started_at`` is the send time.
        clock: Monotonic clock; injectable for tests.
    """

    def __init__(
        self,
        started_at: float,
        measured_from_request: bool,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Initialize the tracker.

        Args:
            started_at: Reference point (``time.monotonic()``), normally the send time.
            measured_from_request: Whether ``started_at`` is the send time.
            clock: Monotonic clock; injectable for tests.
        """
        self._clock = clock
        self._started_at = started_at
        self._measured_from_request = measured_from_request
        self._last_data_at = started_at
        # Start of the current burst and the silence that preceded it.
        self._burst_started_at: Optional[float] = None
        self._silence_before_burst = 0.0
        self._bytes_received = 0

    @classmethod
    def for_response(
        cls, response: Any, clock: Callable[[], float] = time.monotonic
    ) -> "StreamActivity":
        """
        Create a tracker measured from the response's send time when known.

        Args:
            response: Upstream response about to be read.
            clock: Monotonic clock; injectable for tests.

        Returns:
            A tracker starting at the send time, or at ``clock()`` when the send
            time was not recorded.
        """
        sent_at = request_sent_at(response)
        if sent_at is None:
            return cls(clock(), measured_from_request=False, clock=clock)
        return cls(sent_at, measured_from_request=True, clock=clock)

    def record_chunk(self, size: int) -> None:
        """
        Record that a chunk of ``size`` bytes arrived now.

        Args:
            size: Chunk size in bytes.
        """
        now = self._clock()
        gap = now - self._last_data_at
        if self._burst_started_at is None or gap > FLUSH_SECONDS:
            self._burst_started_at = now
            self._silence_before_burst = gap
        self._last_data_at = now
        self._bytes_received += size

    def interruption(self, open_tool: Optional[OpenToolCall]) -> StreamInterruption:
        """
        Summarize the connection at the moment it broke.

        Args:
            open_tool: The tool call still being written, or None.

        Returns:
            The interruption summary. Only the silence that ended the stream
            counts; an earlier silence followed by normal data does not.
        """
        now = self._clock()
        silence = now - self._last_data_at
        burst_started_at = self._burst_started_at
        if burst_started_at is not None and now - burst_started_at <= FLUSH_SECONDS:
            # Everything since the last silence arrived in one flush right before
            # the break, as when a buffering proxy releases what it held and closes.
            silence = max(silence, self._silence_before_burst)
        return StreamInterruption(
            elapsed_seconds=max(0.0, now - self._started_at),
            closing_silence_seconds=max(0.0, silence),
            bytes_received=self._bytes_received,
            measured_from_request=self._measured_from_request,
            open_tool=open_tool,
        )


def open_tool_call(parser: Any) -> Optional[OpenToolCall]:
    """
    Return the tool call a stream parser was still assembling.

    Args:
        parser: ``AwsEventStreamParser`` (or any object with ``current_tool_call``).

    Returns:
        The open tool call, or None when no well-formed call is open.
    """
    current = getattr(parser, "current_tool_call", None)
    if not isinstance(current, dict):
        return None
    function = current.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    arguments = function.get("arguments")
    return OpenToolCall(
        name=name if isinstance(name, str) else "",
        # surrogatepass: a cut can split an escaped surrogate pair across two
        # Kiro events, leaving a lone surrogate that strict UTF-8 rejects.
        argument_bytes=(
            len(arguments.encode("utf-8", errors="surrogatepass"))
            if isinstance(arguments, str)
            else 0
        ),
    )


def _format_bytes(size: int) -> str:
    """
    Format a byte count for a message.

    Args:
        size: Number of bytes.

    Returns:
        "N bytes", "N.N KB" or "N.N MB".
    """
    if size < _BYTES_PER_KB:
        return f"{size} bytes"
    if size < _BYTES_PER_KB * _BYTES_PER_KB:
        return f"{size / _BYTES_PER_KB:.1f} KB"
    return f"{size / (_BYTES_PER_KB * _BYTES_PER_KB):.1f} MB"


def _printable(text: str) -> str:
    """
    Replace characters that must not reach a log line or an error message.

    Args:
        text: Untrusted text, such as a tool name chosen by the client.

    Returns:
        ``text`` with control characters, line breaks and lone surrogates
        replaced by "?", so it cannot forge log lines or break encoders.
    """
    return "".join(char if char.isprintable() else "?" for char in text)


def _tool_clause(open_tool: Optional[OpenToolCall]) -> str:
    """
    Describe the open tool call as a trailing clause.

    Args:
        open_tool: The tool call still being written, or None.

    Returns:
        A clause starting with ", while ..." or "" when no tool call was open.
    """
    if open_tool is None:
        return ""
    name = _printable(open_tool.name[:MAX_TOOL_NAME_CHARS])
    tool = f"tool '{name}'" if name else "a tool call"
    return (
        f", while the model was writing the arguments of {tool} "
        f"({_format_bytes(open_tool.argument_bytes)} received)"
    )


def describe_interruption(base_message: str, interruption: StreamInterruption) -> str:
    """
    Build the client-safe message for a broken upstream response.

    Args:
        base_message: The network classifier's message for the transport error.
        interruption: What the gateway saw on the connection.

    Returns:
        For a long closing silence, a message that names the silence and the open
        tool call and recommends smaller tool calls (stated as the likely cause
        when no tool call was open); otherwise ``base_message`` followed by the
        connection details.
    """
    reference = "the request was sent" if interruption.measured_from_request else "the response started"
    tool = _tool_clause(interruption.open_tool)
    if not interruption.long_silence:
        return (
            f"{base_message} Connection details: closed {interruption.elapsed_seconds:.1f}s "
            f"after {reference}, no data for {interruption.closing_silence_seconds:.1f}s "
            f"before the break, {_format_bytes(interruption.bytes_received)} received{tool}."
        )
    opening = (
        f"The upstream connection was closed {interruption.elapsed_seconds:.0f}s after "
        f"{reference}. Before that, no data arrived for "
        f"{interruption.closing_silence_seconds:.0f}s{tool}. "
    )
    if interruption.open_tool is not None:
        return opening + (
            "Kiro sends nothing while the model writes a long tool-call argument (for "
            "example a whole file), and a connection that stays silent this long can be "
            "closed by a proxy between the gateway and Kiro or reach a read timeout. Ask "
            "the model to split the work into smaller tool calls, such as writing a large "
            "file in several parts; retrying the same request usually fails the same way."
        )
    return opening + (
        "A connection that stays silent this long can be closed by a proxy between the "
        "gateway and Kiro or reach a read timeout. A common cause is one large tool call, "
        "because Kiro sends nothing while the model writes a long tool-call argument; if "
        "the model was writing a large file, ask it to write the file in several parts."
    )
