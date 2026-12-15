
# -*- coding: utf-8 -*-

"""
Unit tests for streaming_core module.

Tests for:
- KiroEvent dataclass
- StreamResult dataclass
- FirstTokenTimeoutError exception
- parse_kiro_stream() function
- collect_stream_to_result() function
- calculate_tokens_from_context_usage() function
"""

import json
import pytest
import asyncio
import time
import httpx
from unittest.mock import AsyncMock, MagicMock, patch
from dataclasses import asdict


def _close_unawaited(awaitable: object) -> None:
    """
    Close an awaitable that a mocked asyncio.wait_for discards without awaiting.

    parse_kiro_stream passes ``byte_iterator.__anext__()`` to asyncio.wait_for. A
    mock that raises instead of awaiting it leaves the coroutine unawaited, and
    Python 3.13+ reports a RuntimeWarning when it is garbage collected.

    Args:
        awaitable: The awaitable passed to the mocked asyncio.wait_for.
    """
    close = getattr(awaitable, "close", None)
    if callable(close):
        close()

from kiro.streaming_core import (
    KiroEvent,
    StreamResult,
    FirstTokenTimeoutError,
    UpstreamStreamError,
    parse_kiro_stream,
    collect_stream_to_result,
    collect_nonstreaming_with_retry,
    calculate_tokens_from_context_usage,
    format_refusal_message,
    DEFAULT_REFUSAL_MESSAGE,
    stream_with_first_token_retry,
    _process_chunk,
)
from kiro.network_errors import classify_network_error
from kiro.upstream_diagnostics import record_request_sent


# ==================================================================================================
# Fixtures
# ==================================================================================================

@pytest.fixture
def mock_model_cache():
    """Mock for ModelInfoCache."""
    cache = MagicMock()
    cache.get_max_input_tokens.return_value = 200000
    return cache


@pytest.fixture
def mock_response():
    """Mock for httpx.Response."""
    response = AsyncMock()
    response.status_code = 200
    response.aclose = AsyncMock()
    return response


@pytest.fixture
def mock_parser():
    """Mock for AwsEventStreamParser."""
    parser = MagicMock()
    parser.feed.return_value = []
    parser.get_tool_calls.return_value = []
    return parser


# ==================================================================================================
# Tests for KiroEvent dataclass
# ==================================================================================================

class TestKiroEvent:
    """Tests for KiroEvent dataclass."""
    
    def test_creates_content_event(self):
        """
        What it does: Creates a content event with text.
        Goal: Verify KiroEvent can represent content events.
        """
        print("Action: Creating content event...")
        event = KiroEvent(type="content", content="Hello, world!")
        
        print(f"Comparing type: Expected 'content', Got '{event.type}'")
        assert event.type == "content"
        print(f"Comparing content: Expected 'Hello, world!', Got '{event.content}'")
        assert event.content == "Hello, world!"
        assert event.thinking_content is None
        assert event.tool_use is None
        print("✓ Content event created correctly")
    
    def test_creates_thinking_event(self):
        """
        What it does: Creates a thinking event with reasoning content.
        Goal: Verify KiroEvent can represent thinking events.
        """
        print("Action: Creating thinking event...")
        event = KiroEvent(
            type="thinking",
            thinking_content="Let me think...",
            is_first_thinking_chunk=True,
            is_last_thinking_chunk=False
        )
        
        print(f"Comparing type: Expected 'thinking', Got '{event.type}'")
        assert event.type == "thinking"
        print(f"Comparing thinking_content: Expected 'Let me think...', Got '{event.thinking_content}'")
        assert event.thinking_content == "Let me think..."
        assert event.is_first_thinking_chunk is True
        assert event.is_last_thinking_chunk is False
        print("✓ Thinking event created correctly")
    
    def test_creates_tool_use_event(self):
        """
        What it does: Creates a tool_use event with tool data.
        Goal: Verify KiroEvent can represent tool use events.
        """
        print("Action: Creating tool_use event...")
        tool_data = {
            "id": "call_123",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city": "Moscow"}'}
        }
        event = KiroEvent(type="tool_use", tool_use=tool_data)
        
        print(f"Comparing type: Expected 'tool_use', Got '{event.type}'")
        assert event.type == "tool_use"
        print(f"Comparing tool_use: Expected {tool_data}, Got {event.tool_use}")
        assert event.tool_use == tool_data
        print("✓ Tool use event created correctly")
    
    def test_creates_usage_event(self):
        """
        What it does: Creates a usage event with metering data.
        Goal: Verify KiroEvent can represent usage events.
        """
        print("Action: Creating usage event...")
        usage_data = {"credits": 0.001}
        event = KiroEvent(type="usage", usage=usage_data)
        
        print(f"Comparing type: Expected 'usage', Got '{event.type}'")
        assert event.type == "usage"
        print(f"Comparing usage: Expected {usage_data}, Got {event.usage}")
        assert event.usage == usage_data
        print("✓ Usage event created correctly")
    
    def test_creates_context_usage_event(self):
        """
        What it does: Creates a context_usage event with percentage.
        Goal: Verify KiroEvent can represent context usage events.
        """
        print("Action: Creating context_usage event...")
        event = KiroEvent(type="context_usage", context_usage_percentage=5.5)
        
        print(f"Comparing type: Expected 'context_usage', Got '{event.type}'")
        assert event.type == "context_usage"
        print(f"Comparing context_usage_percentage: Expected 5.5, Got {event.context_usage_percentage}")
        assert event.context_usage_percentage == 5.5
        print("✓ Context usage event created correctly")
    
    def test_default_values(self):
        """
        What it does: Verifies default values for optional fields.
        Goal: Ensure all optional fields default to None/False.
        """
        print("Action: Creating minimal event...")
        event = KiroEvent(type="content")
        
        print("Checking default values...")
        assert event.content is None
        assert event.thinking_content is None
        assert event.tool_use is None
        assert event.usage is None
        assert event.context_usage_percentage is None
        assert event.is_first_thinking_chunk is False
        assert event.is_last_thinking_chunk is False
        print("✓ All default values are correct")


# ==================================================================================================
# Tests for StreamResult dataclass
# ==================================================================================================

class TestStreamResult:
    """Tests for StreamResult dataclass."""
    
    def test_creates_empty_result(self):
        """
        What it does: Creates an empty StreamResult.
        Goal: Verify default values are correct.
        """
        print("Action: Creating empty StreamResult...")
        result = StreamResult()
        
        print("Checking default values...")
        assert result.content == ""
        assert result.thinking_content == ""
        assert result.tool_calls == []
        assert result.usage is None
        assert result.context_usage_percentage is None
        print("✓ Empty StreamResult created correctly")
    
    def test_creates_result_with_content(self):
        """
        What it does: Creates StreamResult with content.
        Goal: Verify content is stored correctly.
        """
        print("Action: Creating StreamResult with content...")
        result = StreamResult(content="Hello, world!")
        
        print(f"Comparing content: Expected 'Hello, world!', Got '{result.content}'")
        assert result.content == "Hello, world!"
        print("✓ StreamResult with content created correctly")
    
    def test_creates_result_with_tool_calls(self):
        """
        What it does: Creates StreamResult with tool calls.
        Goal: Verify tool calls are stored correctly.
        """
        print("Action: Creating StreamResult with tool calls...")
        tool_calls = [
            {"id": "call_1", "function": {"name": "func1"}},
            {"id": "call_2", "function": {"name": "func2"}}
        ]
        result = StreamResult(tool_calls=tool_calls)
        
        print(f"Comparing tool_calls count: Expected 2, Got {len(result.tool_calls)}")
        assert len(result.tool_calls) == 2
        assert result.tool_calls[0]["id"] == "call_1"
        print("✓ StreamResult with tool calls created correctly")
    
    def test_creates_result_with_usage(self):
        """
        What it does: Creates StreamResult with usage data.
        Goal: Verify usage is stored correctly.
        """
        print("Action: Creating StreamResult with usage...")
        usage = {"credits": 0.002}
        result = StreamResult(usage=usage)
        
        print(f"Comparing usage: Expected {usage}, Got {result.usage}")
        assert result.usage == usage
        print("✓ StreamResult with usage created correctly")
    
    def test_creates_full_result(self):
        """
        What it does: Creates StreamResult with all fields.
        Goal: Verify all fields work together.
        """
        print("Action: Creating full StreamResult...")
        result = StreamResult(
            content="Response text",
            thinking_content="Thinking...",
            tool_calls=[{"id": "call_1"}],
            usage={"credits": 0.001},
            context_usage_percentage=3.5
        )
        
        print("Checking all fields...")
        assert result.content == "Response text"
        assert result.thinking_content == "Thinking..."
        assert len(result.tool_calls) == 1
        assert result.usage == {"credits": 0.001}
        assert result.context_usage_percentage == 3.5
        print("✓ Full StreamResult created correctly")


# ==================================================================================================
# Tests for FirstTokenTimeoutError
# ==================================================================================================

class TestFirstTokenTimeoutError:
    """Tests for FirstTokenTimeoutError exception."""
    
    def test_creates_exception_with_message(self):
        """
        What it does: Creates exception with custom message.
        Goal: Verify exception message is stored correctly.
        """
        print("Action: Creating FirstTokenTimeoutError...")
        error = FirstTokenTimeoutError("No response within 30 seconds")
        
        print(f"Comparing message: Expected 'No response within 30 seconds', Got '{str(error)}'")
        assert str(error) == "No response within 30 seconds"
        print("✓ Exception created correctly")
    
    def test_exception_is_catchable(self):
        """
        What it does: Verifies exception can be caught.
        Goal: Ensure exception inherits from Exception.
        """
        print("Action: Raising and catching FirstTokenTimeoutError...")
        
        with pytest.raises(FirstTokenTimeoutError) as exc_info:
            raise FirstTokenTimeoutError("Timeout!")
        
        print(f"Caught exception: {exc_info.value}")
        assert "Timeout!" in str(exc_info.value)
        print("✓ Exception is catchable")
    
    def test_exception_inherits_from_exception(self):
        """
        What it does: Verifies inheritance chain.
        Goal: Ensure proper exception hierarchy.
        """
        print("Action: Checking inheritance...")
        error = FirstTokenTimeoutError("Test")
        
        assert isinstance(error, Exception)
        print("✓ FirstTokenTimeoutError inherits from Exception")


# ==================================================================================================
# Tests for parse_kiro_stream()
# ==================================================================================================

class TestParseKiroStream:
    """Tests for parse_kiro_stream() function."""
    
    @pytest.mark.asyncio
    async def test_parses_content_events(self, mock_response, mock_parser):
        """
        What it does: Parses content events from Kiro stream.
        Goal: Verify content events are yielded correctly.
        """
        print("Setup: Mock parser to return content events...")
        mock_parser.feed.return_value = [
            {"type": "content", "data": "Hello"},
            {"type": "content", "data": " World"}
        ]
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                    events.append(event)
        
        print(f"Received {len(events)} events")
        content_events = [e for e in events if e.type == "content"]
        print(f"Content events: {len(content_events)}")
        
        assert len(content_events) == 2
        assert content_events[0].content == "Hello"
        assert content_events[1].content == " World"
        print("✓ Content events parsed correctly")
    
    @pytest.mark.asyncio
    async def test_parses_usage_events(self, mock_response, mock_parser):
        """
        What it does: Parses usage events from Kiro stream.
        Goal: Verify usage events are yielded correctly.
        """
        print("Setup: Mock parser to return usage event...")
        mock_parser.feed.return_value = [
            {"type": "usage", "data": {"credits": 0.001}}
        ]
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                    events.append(event)
        
        print(f"Received {len(events)} events")
        usage_events = [e for e in events if e.type == "usage"]
        
        assert len(usage_events) == 1
        assert usage_events[0].usage == {"credits": 0.001}
        print("✓ Usage events parsed correctly")
    
    @pytest.mark.asyncio
    async def test_parses_context_usage_events(self, mock_response, mock_parser):
        """
        What it does: Parses context_usage events from Kiro stream.
        Goal: Verify context usage percentage is yielded correctly.
        """
        print("Setup: Mock parser to return context_usage event...")
        mock_parser.feed.return_value = [
            {"type": "context_usage", "data": 5.5}
        ]
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                    events.append(event)
        
        print(f"Received {len(events)} events")
        context_events = [e for e in events if e.type == "context_usage"]
        
        assert len(context_events) == 1
        assert context_events[0].context_usage_percentage == 5.5
        print("✓ Context usage events parsed correctly")
    
    @pytest.mark.asyncio
    async def test_yields_tool_calls_at_end(self, mock_response, mock_parser):
        """
        What it does: Yields tool calls collected during parsing.
        Goal: Verify tool calls are yielded as events.
        """
        print("Setup: Mock parser with tool calls...")
        mock_parser.feed.return_value = [{"type": "content", "data": "text"}]
        mock_parser.get_tool_calls.return_value = [
            {"id": "call_1", "function": {"name": "func1", "arguments": "{}"}}
        ]
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                    events.append(event)
        
        print(f"Received {len(events)} events")
        tool_events = [e for e in events if e.type == "tool_use"]
        
        assert len(tool_events) == 1
        assert tool_events[0].tool_use["id"] == "call_1"
        print("✓ Tool calls yielded correctly")
    
    @pytest.mark.asyncio
    async def test_raises_timeout_on_first_token(self, mock_response):
        """
        What it does: Raises FirstTokenTimeoutError on timeout.
        Goal: Verify timeout handling for first token.
        """
        print("Setup: Mock response that times out...")
        
        async def mock_aiter_bytes():
            yield b'chunk'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        async def mock_wait_for_timeout(awaitable, *args, **kwargs):
            _close_unawaited(awaitable)
            raise asyncio.TimeoutError()
        
        print("Action: Parsing stream with timeout...")
        
        with patch('kiro.streaming_core.asyncio.wait_for', side_effect=mock_wait_for_timeout):
            with pytest.raises(FirstTokenTimeoutError) as exc_info:
                async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                    pass
        
        print(f"Caught exception: {exc_info.value}")
        assert "30" in str(exc_info.value)
        print("✓ FirstTokenTimeoutError raised on timeout")
    
    @pytest.mark.asyncio
    async def test_handles_empty_response(self, mock_response):
        """
        What it does: Handles empty response gracefully.
        Goal: Verify no events yielded for empty response.
        """
        print("Setup: Mock empty response...")
        
        async def mock_aiter_bytes():
            return
            yield  # Make it a generator
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        # Mock wait_for to raise StopAsyncIteration (empty response)
        async def mock_wait_for_empty(awaitable, *args, **kwargs):
            _close_unawaited(awaitable)
            raise StopAsyncIteration()
        
        print("Action: Parsing empty stream...")
        events = []
        
        with patch('kiro.streaming_core.asyncio.wait_for', side_effect=mock_wait_for_empty):
            async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                events.append(event)
        
        print(f"Received {len(events)} events")
        assert len(events) == 0
        print("✓ Empty response handled correctly")
    
    @pytest.mark.asyncio
    async def test_handles_generator_exit(self, mock_response, mock_parser):
        """
        What it does: Handles GeneratorExit gracefully.
        Goal: Verify client disconnect is handled.
        """
        print("Setup: Mock response that raises GeneratorExit...")
        
        async def mock_aiter_bytes():
            yield b'chunk1'
            raise GeneratorExit()
        
        mock_response.aiter_bytes = mock_aiter_bytes
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        
        print("Action: Parsing stream with GeneratorExit...")
        events = []
        generator_exit_raised = False
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                try:
                    async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                        events.append(event)
                except GeneratorExit:
                    generator_exit_raised = True
        
        print(f"GeneratorExit raised: {generator_exit_raised}")
        assert generator_exit_raised
        print("✓ GeneratorExit handled correctly")


# ==================================================================================================
# Tests for _process_chunk()
# ==================================================================================================

class TestProcessChunk:
    """Tests for _process_chunk() helper function."""
    
    @pytest.mark.asyncio
    async def test_processes_content_event(self, mock_parser):
        """
        What it does: Processes content event from chunk.
        Goal: Verify content is converted to KiroEvent.
        """
        print("Setup: Mock parser with content event...")
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        
        print("Action: Processing chunk...")
        events = []
        async for event in _process_chunk(mock_parser, b'chunk', None):
            events.append(event)
        
        print(f"Received {len(events)} events")
        assert len(events) == 1
        assert events[0].type == "content"
        assert events[0].content == "Hello"
        print("✓ Content event processed correctly")
    
    @pytest.mark.asyncio
    async def test_processes_usage_event(self, mock_parser):
        """
        What it does: Processes usage event from chunk.
        Goal: Verify usage is converted to KiroEvent.
        """
        print("Setup: Mock parser with usage event...")
        mock_parser.feed.return_value = [{"type": "usage", "data": {"credits": 0.001}}]
        
        print("Action: Processing chunk...")
        events = []
        async for event in _process_chunk(mock_parser, b'chunk', None):
            events.append(event)
        
        print(f"Received {len(events)} events")
        assert len(events) == 1
        assert events[0].type == "usage"
        assert events[0].usage == {"credits": 0.001}
        print("✓ Usage event processed correctly")
    
    @pytest.mark.asyncio
    async def test_processes_context_usage_event(self, mock_parser):
        """
        What it does: Processes context_usage event from chunk.
        Goal: Verify context usage is converted to KiroEvent.
        """
        print("Setup: Mock parser with context_usage event...")
        mock_parser.feed.return_value = [{"type": "context_usage", "data": 7.5}]
        
        print("Action: Processing chunk...")
        events = []
        async for event in _process_chunk(mock_parser, b'chunk', None):
            events.append(event)
        
        print(f"Received {len(events)} events")
        assert len(events) == 1
        assert events[0].type == "context_usage"
        assert events[0].context_usage_percentage == 7.5
        print("✓ Context usage event processed correctly")
    
    @pytest.mark.asyncio
    async def test_processes_multiple_events(self, mock_parser):
        """
        What it does: Processes multiple events from single chunk.
        Goal: Verify all events are yielded.
        """
        print("Setup: Mock parser with multiple events...")
        mock_parser.feed.return_value = [
            {"type": "content", "data": "Hello"},
            {"type": "content", "data": " World"},
            {"type": "usage", "data": {"credits": 0.001}}
        ]
        
        print("Action: Processing chunk...")
        events = []
        async for event in _process_chunk(mock_parser, b'chunk', None):
            events.append(event)
        
        print(f"Received {len(events)} events")
        assert len(events) == 3
        assert events[0].type == "content"
        assert events[1].type == "content"
        assert events[2].type == "usage"
        print("✓ Multiple events processed correctly")
    
    @pytest.mark.asyncio
    async def test_processes_with_thinking_parser(self, mock_parser):
        """
        What it does: Processes content through thinking parser.
        Goal: Verify thinking parser integration.
        """
        print("Setup: Mock parser and thinking parser...")
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        
        mock_thinking_parser = MagicMock()
        mock_thinking_parser.feed.return_value = MagicMock(
            thinking_content=None,
            regular_content="Hello",
            is_first_thinking_chunk=False,
            is_last_thinking_chunk=False
        )
        
        print("Action: Processing chunk with thinking parser...")
        events = []
        async for event in _process_chunk(mock_parser, b'chunk', mock_thinking_parser):
            events.append(event)
        
        print(f"Received {len(events)} events")
        assert len(events) == 1
        assert events[0].type == "content"
        assert events[0].content == "Hello"
        print("✓ Thinking parser integration works correctly")
    
    @pytest.mark.asyncio
    async def test_yields_thinking_content(self, mock_parser):
        """
        What it does: Yields thinking content from thinking parser.
        Goal: Verify thinking events are created.
        """
        print("Setup: Mock parser and thinking parser with thinking content...")
        mock_parser.feed.return_value = [{"type": "content", "data": "<thinking>Let me think</thinking>"}]
        
        mock_thinking_parser = MagicMock()
        mock_thinking_parser.feed.return_value = MagicMock(
            thinking_content="Let me think",
            regular_content=None,
            is_first_thinking_chunk=True,
            is_last_thinking_chunk=True
        )
        mock_thinking_parser.process_for_output.return_value = "Let me think"
        
        print("Action: Processing chunk with thinking content...")
        events = []
        async for event in _process_chunk(mock_parser, b'chunk', mock_thinking_parser):
            events.append(event)
        
        print(f"Received {len(events)} events")
        thinking_events = [e for e in events if e.type == "thinking"]
        assert len(thinking_events) == 1
        assert thinking_events[0].thinking_content == "Let me think"
        print("✓ Thinking content yielded correctly")


# ==================================================================================================
# Tests for collect_stream_to_result()
# ==================================================================================================

class TestCollectStreamToResult:
    """Tests for collect_stream_to_result() function."""
    
    @pytest.mark.asyncio
    async def test_collects_content(self, mock_response, mock_parser):
        """
        What it does: Collects content from stream.
        Goal: Verify content is accumulated correctly.
        """
        print("Setup: Mock parser with content events...")
        mock_parser.feed.return_value = [
            {"type": "content", "data": "Hello"},
            {"type": "content", "data": " World"}
        ]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Collecting stream...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with patch('kiro.streaming_core.parse_bracket_tool_calls', return_value=[]):
                    result = await collect_stream_to_result(mock_response, first_token_timeout=30)
        
        print(f"Collected content: '{result.content}'")
        assert result.content == "Hello World"
        print("✓ Content collected correctly")
    
    @pytest.mark.asyncio
    async def test_collects_tool_calls(self, mock_response, mock_parser):
        """
        What it does: Collects tool calls from stream.
        Goal: Verify tool calls are accumulated correctly.
        """
        print("Setup: Mock parser with tool calls...")
        mock_parser.feed.return_value = [{"type": "content", "data": "text"}]
        mock_parser.get_tool_calls.return_value = [
            {"id": "call_1", "function": {"name": "func1", "arguments": "{}"}}
        ]
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Collecting stream...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with patch('kiro.streaming_core.parse_bracket_tool_calls', return_value=[]):
                    result = await collect_stream_to_result(mock_response, first_token_timeout=30)
        
        print(f"Collected tool calls: {len(result.tool_calls)}")
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0]["id"] == "call_1"
        print("✓ Tool calls collected correctly")
    
    @pytest.mark.asyncio
    async def test_collects_usage(self, mock_response, mock_parser):
        """
        What it does: Collects usage from stream.
        Goal: Verify usage is stored correctly.
        """
        print("Setup: Mock parser with usage event...")
        mock_parser.feed.return_value = [
            {"type": "content", "data": "text"},
            {"type": "usage", "data": {"credits": 0.002}}
        ]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Collecting stream...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with patch('kiro.streaming_core.parse_bracket_tool_calls', return_value=[]):
                    result = await collect_stream_to_result(mock_response, first_token_timeout=30)
        
        print(f"Collected usage: {result.usage}")
        assert result.usage == {"credits": 0.002}
        print("✓ Usage collected correctly")
    
    @pytest.mark.asyncio
    async def test_collects_context_usage_percentage(self, mock_response, mock_parser):
        """
        What it does: Collects context usage percentage from stream.
        Goal: Verify context usage is stored correctly.
        """
        print("Setup: Mock parser with context_usage event...")
        mock_parser.feed.return_value = [
            {"type": "content", "data": "text"},
            {"type": "context_usage", "data": 8.5}
        ]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Collecting stream...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with patch('kiro.streaming_core.parse_bracket_tool_calls', return_value=[]):
                    result = await collect_stream_to_result(mock_response, first_token_timeout=30)
        
        print(f"Collected context_usage_percentage: {result.context_usage_percentage}")
        assert result.context_usage_percentage == 8.5
        print("✓ Context usage percentage collected correctly")
    
    @pytest.mark.asyncio
    async def test_collects_thinking_content(self, mock_response, mock_parser):
        """
        What it does: Collects thinking content from stream.
        Goal: Verify thinking content is accumulated correctly.
        """
        print("Setup: Mock parser with thinking content...")
        # We need to mock the thinking parser behavior
        mock_parser.feed.return_value = [{"type": "content", "data": "thinking text"}]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        # Create mock events that include thinking
        mock_events = [
            KiroEvent(type="thinking", thinking_content="Let me think..."),
            KiroEvent(type="content", content="Here is my answer")
        ]
        
        async def mock_parse_kiro_stream(*args, **kwargs):
            for event in mock_events:
                yield event
        
        print("Action: Collecting stream with thinking...")
        
        with patch('kiro.streaming_core.parse_kiro_stream', mock_parse_kiro_stream):
            with patch('kiro.streaming_core.parse_bracket_tool_calls', return_value=[]):
                result = await collect_stream_to_result(mock_response, first_token_timeout=30)
        
        print(f"Collected thinking_content: '{result.thinking_content}'")
        print(f"Collected content: '{result.content}'")
        assert result.thinking_content == "Let me think..."
        assert result.content == "Here is my answer"
        print("✓ Thinking content collected correctly")
    
    @pytest.mark.asyncio
    async def test_deduplicates_bracket_tool_calls(self, mock_response, mock_parser):
        """
        What it does: Deduplicates bracket-style tool calls.
        Goal: Verify duplicate tool calls are removed.
        """
        print("Setup: Mock parser with tool calls and bracket tool calls...")
        mock_parser.feed.return_value = [{"type": "content", "data": "text"}]
        mock_parser.get_tool_calls.return_value = [
            {"id": "call_1", "function": {"name": "func1", "arguments": "{}"}}
        ]
        
        bracket_tool_calls = [
            {"id": "call_1", "function": {"name": "func1", "arguments": "{}"}},  # Duplicate
            {"id": "call_2", "function": {"name": "func2", "arguments": "{}"}}   # New
        ]
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Collecting stream with duplicates...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with patch('kiro.streaming_core.parse_bracket_tool_calls', return_value=bracket_tool_calls):
                    with patch('kiro.streaming_core.deduplicate_tool_calls') as mock_dedup:
                        mock_dedup.return_value = [
                            {"id": "call_1", "function": {"name": "func1", "arguments": "{}"}},
                            {"id": "call_2", "function": {"name": "func2", "arguments": "{}"}}
                        ]
                        result = await collect_stream_to_result(mock_response, first_token_timeout=30)
        
        print(f"Collected tool calls: {len(result.tool_calls)}")
        assert len(result.tool_calls) == 2
        print("✓ Tool calls deduplicated correctly")


# ==================================================================================================
# Tests for calculate_tokens_from_context_usage()
# ==================================================================================================

class TestCalculateTokensFromContextUsage:
    """Tests for calculate_tokens_from_context_usage() function."""
    
    def test_calculates_tokens_from_percentage(self, mock_model_cache):
        """
        What it does: Calculates tokens from context usage percentage.
        Goal: Verify token calculation is correct.
        """
        print("Setup: Context usage 10% with 200000 max tokens...")
        context_usage_percentage = 10.0
        completion_tokens = 100
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-sonnet-4"
        )
        
        # 10% of 200000 = 20000 total tokens
        # prompt_tokens = 20000 - 100 = 19900
        print(f"Comparing total_tokens: Expected 20000, Got {total_tokens}")
        assert total_tokens == 20000
        print(f"Comparing prompt_tokens: Expected 19900, Got {prompt_tokens}")
        assert prompt_tokens == 19900
        assert prompt_source == "subtraction"
        assert total_source == "API Kiro"
        print("✓ Tokens calculated correctly")
    
    def test_handles_zero_percentage(self, mock_model_cache):
        """
        What it does: Handles zero context usage percentage.
        Goal: Verify fallback behavior for zero percentage.
        """
        print("Setup: Context usage 0%...")
        context_usage_percentage = 0.0
        completion_tokens = 100
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-sonnet-4"
        )
        
        print(f"Comparing prompt_tokens: Expected 0, Got {prompt_tokens}")
        assert prompt_tokens == 0
        print(f"Comparing total_tokens: Expected 100, Got {total_tokens}")
        assert total_tokens == 100
        assert prompt_source == "unknown"
        assert total_source == "tiktoken"
        print("✓ Zero percentage handled correctly")
    
    def test_handles_none_percentage(self, mock_model_cache):
        """
        What it does: Handles None context usage percentage.
        Goal: Verify fallback behavior for None percentage.
        """
        print("Setup: Context usage None...")
        context_usage_percentage = None
        completion_tokens = 100
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-sonnet-4"
        )
        
        print(f"Comparing prompt_tokens: Expected 0, Got {prompt_tokens}")
        assert prompt_tokens == 0
        print(f"Comparing total_tokens: Expected 100, Got {total_tokens}")
        assert total_tokens == 100
        assert prompt_source == "unknown"
        assert total_source == "tiktoken"
        print("✓ None percentage handled correctly")
    
    def test_prevents_negative_prompt_tokens(self, mock_model_cache):
        """
        What it does: Prevents negative prompt tokens.
        Goal: Verify prompt_tokens is never negative.
        """
        print("Setup: Very small context usage with large completion...")
        context_usage_percentage = 0.01  # 0.01% of 200000 = 20 total tokens
        completion_tokens = 100  # More than total!
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-sonnet-4"
        )
        
        print(f"Comparing prompt_tokens: Expected >= 0, Got {prompt_tokens}")
        assert prompt_tokens >= 0
        print("✓ Negative prompt tokens prevented")
    
    def test_uses_model_specific_max_tokens(self, mock_model_cache):
        """
        What it does: Uses model-specific max input tokens.
        Goal: Verify model cache is queried correctly.
        """
        print("Setup: Different max tokens for model...")
        mock_model_cache.get_max_input_tokens.return_value = 100000  # Different from default
        context_usage_percentage = 10.0
        completion_tokens = 100
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-haiku-3"
        )
        
        # 10% of 100000 = 10000 total tokens
        print(f"Comparing total_tokens: Expected 10000, Got {total_tokens}")
        assert total_tokens == 10000
        
        # Verify model cache was called with correct model
        mock_model_cache.get_max_input_tokens.assert_called_with("claude-haiku-3")
        print("✓ Model-specific max tokens used correctly")
    
    def test_small_percentage_calculation(self, mock_model_cache):
        """
        What it does: Calculates tokens for small percentage.
        Goal: Verify precision for small percentages.
        """
        print("Setup: Context usage 0.5%...")
        context_usage_percentage = 0.5
        completion_tokens = 50
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-sonnet-4"
        )
        
        # 0.5% of 200000 = 1000 total tokens
        # prompt_tokens = 1000 - 50 = 950
        print(f"Comparing total_tokens: Expected 1000, Got {total_tokens}")
        assert total_tokens == 1000
        print(f"Comparing prompt_tokens: Expected 950, Got {prompt_tokens}")
        assert prompt_tokens == 950
        print("✓ Small percentage calculated correctly")
    
    def test_large_percentage_calculation(self, mock_model_cache):
        """
        What it does: Calculates tokens for large percentage.
        Goal: Verify calculation for high context usage.
        """
        print("Setup: Context usage 95%...")
        context_usage_percentage = 95.0
        completion_tokens = 1000
        
        print("Action: Calculating tokens...")
        prompt_tokens, total_tokens, prompt_source, total_source = calculate_tokens_from_context_usage(
            context_usage_percentage, completion_tokens, mock_model_cache, "claude-sonnet-4"
        )
        
        # 95% of 200000 = 190000 total tokens
        # prompt_tokens = 190000 - 1000 = 189000
        print(f"Comparing total_tokens: Expected 190000, Got {total_tokens}")
        assert total_tokens == 190000
        print(f"Comparing prompt_tokens: Expected 189000, Got {prompt_tokens}")
        assert prompt_tokens == 189000
        print("✓ Large percentage calculated correctly")


# ==================================================================================================
# Tests for thinking parser integration
# ==================================================================================================

class TestThinkingParserIntegration:
    """Tests for thinking parser integration in streaming."""
    
    @pytest.mark.asyncio
    async def test_thinking_parser_enabled_when_fake_reasoning_on(self, mock_response, mock_parser):
        """
        What it does: Enables thinking parser when FAKE_REASONING_ENABLED is True.
        Goal: Verify thinking parser is created.
        """
        print("Setup: Enable fake reasoning...")
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream with fake reasoning enabled...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', True):
                with patch('kiro.streaming_core.ThinkingParser') as mock_thinking_parser_class:
                    mock_thinking_parser = MagicMock()
                    mock_thinking_parser.feed.return_value = MagicMock(
                        thinking_content=None,
                        regular_content="Hello",
                        is_first_thinking_chunk=False,
                        is_last_thinking_chunk=False
                    )
                    mock_thinking_parser.finalize.return_value = MagicMock(
                        thinking_content=None,
                        regular_content=None,
                        is_first_thinking_chunk=False,
                        is_last_thinking_chunk=False
                    )
                    mock_thinking_parser.found_thinking_block = False
                    mock_thinking_parser_class.return_value = mock_thinking_parser
                    
                    async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                        events.append(event)
                    
                    # Verify ThinkingParser was instantiated
                    mock_thinking_parser_class.assert_called_once()
        
        print("✓ Thinking parser enabled when fake reasoning is on")
    
    @pytest.mark.asyncio
    async def test_thinking_parser_disabled_when_fake_reasoning_off(self, mock_response, mock_parser):
        """
        What it does: Disables thinking parser when FAKE_REASONING_ENABLED is False.
        Goal: Verify thinking parser is not created.
        """
        print("Setup: Disable fake reasoning...")
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream with fake reasoning disabled...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with patch('kiro.streaming_core.ThinkingParser') as mock_thinking_parser_class:
                    async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                        events.append(event)
                    
                    # Verify ThinkingParser was NOT instantiated
                    mock_thinking_parser_class.assert_not_called()
        
        print("✓ Thinking parser disabled when fake reasoning is off")
    
    @pytest.mark.asyncio
    async def test_thinking_parser_can_be_disabled_via_parameter(self, mock_response, mock_parser):
        """
        What it does: Disables thinking parser via enable_thinking_parser parameter.
        Goal: Verify parameter overrides config.
        """
        print("Setup: Enable fake reasoning but disable via parameter...")
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        mock_parser.get_tool_calls.return_value = []
        
        async def mock_aiter_bytes():
            yield b'chunk1'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        print("Action: Parsing stream with thinking parser disabled via parameter...")
        events = []
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', True):
                with patch('kiro.streaming_core.ThinkingParser') as mock_thinking_parser_class:
                    async for event in parse_kiro_stream(
                        mock_response,
                        first_token_timeout=30,
                        enable_thinking_parser=False
                    ):
                        events.append(event)
                    
                    # Verify ThinkingParser was NOT instantiated
                    mock_thinking_parser_class.assert_not_called()
        
        print("✓ Thinking parser disabled via parameter")


# ==================================================================================================
# Tests for error handling
# ==================================================================================================

class TestStreamingCoreErrorHandling:
    """Tests for error handling in streaming_core."""
    
    @pytest.mark.asyncio
    async def test_propagates_first_token_timeout_error(self, mock_response):
        """
        What it does: Propagates FirstTokenTimeoutError.
        Goal: Verify timeout error is not caught internally.
        """
        print("Setup: Mock response that times out...")
        
        async def mock_aiter_bytes():
            yield b'chunk'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        async def mock_wait_for_timeout(awaitable, *args, **kwargs):
            _close_unawaited(awaitable)
            raise asyncio.TimeoutError()
        
        print("Action: Parsing stream with timeout...")
        
        with patch('kiro.streaming_core.asyncio.wait_for', side_effect=mock_wait_for_timeout):
            with pytest.raises(FirstTokenTimeoutError):
                async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                    pass
        
        print("✓ FirstTokenTimeoutError propagated correctly")
    
    @pytest.mark.asyncio
    async def test_propagates_generator_exit(self, mock_response, mock_parser):
        """
        What it does: Propagates GeneratorExit.
        Goal: Verify client disconnect is handled.
        """
        print("Setup: Mock response that raises GeneratorExit...")
        
        async def mock_aiter_bytes():
            yield b'chunk1'
            raise GeneratorExit()
        
        mock_response.aiter_bytes = mock_aiter_bytes
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        
        print("Action: Parsing stream with GeneratorExit...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with pytest.raises(GeneratorExit):
                    async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                        pass
        
        print("✓ GeneratorExit propagated correctly")
    
    @pytest.mark.asyncio
    async def test_propagates_other_exceptions(self, mock_response, mock_parser):
        """
        What it does: Propagates other exceptions.
        Goal: Verify errors are not swallowed.
        """
        print("Setup: Mock response that raises RuntimeError...")
        
        async def mock_aiter_bytes():
            yield b'chunk1'
            raise RuntimeError("Test error")
        
        mock_response.aiter_bytes = mock_aiter_bytes
        mock_parser.feed.return_value = [{"type": "content", "data": "Hello"}]
        
        print("Action: Parsing stream with RuntimeError...")
        
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with pytest.raises(RuntimeError) as exc_info:
                    async for event in parse_kiro_stream(mock_response, first_token_timeout=30):
                        pass
        
        print(f"Caught exception: {exc_info.value}")
        assert "Test error" in str(exc_info.value)
        print("✓ RuntimeError propagated correctly")


# ==================================================================================================
# Tests for stream_with_first_token_retry()
# ==================================================================================================

class TestStreamWithFirstTokenRetryCore:
    """
    Tests for stream_with_first_token_retry() generic function.
    
    This function provides automatic retry logic on first token timeout.
    It is used by both OpenAI and Anthropic streaming implementations.
    """
    
    @pytest.mark.asyncio
    async def test_yields_chunks_on_success(self):
        """
        What it does: Yields chunks on successful streaming.
        Goal: Verify normal operation without retries.
        """
        print("Setup: Mock successful request...")
        
        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.aclose = AsyncMock()
        
        async def mock_make_request():
            return mock_response
        
        async def mock_stream_processor(response):
            yield "chunk1"
            yield "chunk2"
            yield "chunk3"
        
        print("Action: Streaming with retry wrapper...")
        chunks = []
        
        async for chunk in stream_with_first_token_retry(
            make_request=mock_make_request,
            stream_processor=mock_stream_processor,
            max_retries=3,
            first_token_timeout=30
        ):
            chunks.append(chunk)
        
        print(f"Received {len(chunks)} chunks")
        assert len(chunks) == 3
        assert chunks == ["chunk1", "chunk2", "chunk3"]
        print("✓ Chunks yielded on success")
    
    @pytest.mark.asyncio
    async def test_retries_on_first_token_timeout(self):
        """
        What it does: Retries on first token timeout.
        Goal: Verify retry logic is triggered.
        """
        print("Setup: Mock request that times out then succeeds...")
        
        call_count = 0
        
        async def mock_make_request():
            nonlocal call_count
            call_count += 1
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            nonlocal call_count
            if call_count == 1:
                raise FirstTokenTimeoutError("Timeout on first attempt")
            yield "success_chunk"
        
        print("Action: Streaming with retry on timeout...")
        chunks = []
        
        async for chunk in stream_with_first_token_retry(
            make_request=mock_make_request,
            stream_processor=mock_stream_processor,
            max_retries=3,
            first_token_timeout=30
        ):
            chunks.append(chunk)
        
        print(f"Call count: {call_count}")
        print(f"Received {len(chunks)} chunks")
        
        assert call_count == 2  # First timeout, second success
        assert len(chunks) == 1
        assert chunks[0] == "success_chunk"
        print("✓ Retry on timeout works correctly")
    
    @pytest.mark.asyncio
    async def test_raises_exception_after_all_retries(self):
        """
        What it does: Raises exception after all retries exhausted.
        Goal: Verify error handling when all retries fail.
        """
        print("Setup: Mock request that always times out...")
        
        call_count = 0
        
        async def mock_make_request():
            nonlocal call_count
            call_count += 1
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            raise FirstTokenTimeoutError("Timeout!")
            yield  # Make it a generator
        
        print("Action: Streaming with all retries failing...")
        
        with pytest.raises(Exception) as exc_info:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=3,
                first_token_timeout=30
            ):
                pass
        
        print(f"Call count: {call_count}")
        print(f"Exception: {exc_info.value}")
        
        assert call_count == 3  # Should try exactly 3 times
        assert "30" in str(exc_info.value)  # Timeout value in message
        assert "3" in str(exc_info.value)  # Retry count in message
        print("✓ Exception raised after all retries")
    
    @pytest.mark.asyncio
    async def test_uses_custom_error_callbacks(self):
        """
        What it does: Uses custom error callbacks.
        Goal: Verify on_http_error and on_all_retries_failed callbacks.
        """
        print("Setup: Mock request that always times out with custom callbacks...")
        
        async def mock_make_request():
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            raise FirstTokenTimeoutError("Timeout!")
            yield  # Make it a generator
        
        def custom_all_retries_failed(max_retries, timeout):
            return ValueError(f"Custom error: {max_retries} retries, {timeout}s timeout")
        
        print("Action: Streaming with custom callback...")
        
        with pytest.raises(ValueError) as exc_info:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=2,
                first_token_timeout=15,
                on_all_retries_failed=custom_all_retries_failed
            ):
                pass
        
        print(f"Exception: {exc_info.value}")
        assert "Custom error" in str(exc_info.value)
        assert "2 retries" in str(exc_info.value)
        assert "15" in str(exc_info.value)
        print("✓ Custom callback used correctly")
    
    @pytest.mark.asyncio
    async def test_handles_http_error(self):
        """
        What it does: Handles HTTP error from API.
        Goal: Verify HTTP errors are handled correctly.
        """
        print("Setup: Mock request that returns HTTP error...")
        
        async def mock_make_request():
            response = AsyncMock()
            response.status_code = 500
            response.aread = AsyncMock(return_value=b"Internal Server Error")
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            yield "should not reach"
        
        print("Action: Streaming with HTTP error...")
        
        with pytest.raises(Exception) as exc_info:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=3,
                first_token_timeout=30
            ):
                pass
        
        print(f"Exception: {exc_info.value}")
        assert "500" in str(exc_info.value)
        assert "Internal Server Error" in str(exc_info.value)
        print("✓ HTTP error handled correctly")
    
    @pytest.mark.asyncio
    async def test_uses_custom_http_error_callback(self):
        """
        What it does: Uses custom HTTP error callback.
        Goal: Verify on_http_error callback is used.
        """
        print("Setup: Mock request with custom HTTP error callback...")
        
        async def mock_make_request():
            response = AsyncMock()
            response.status_code = 429
            response.aread = AsyncMock(return_value=b"Rate limited")
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            yield "should not reach"
        
        def custom_http_error(status_code, error_text):
            return RuntimeError(f"Custom HTTP error: {status_code} - {error_text}")
        
        print("Action: Streaming with custom HTTP error callback...")
        
        with pytest.raises(RuntimeError) as exc_info:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=3,
                first_token_timeout=30,
                on_http_error=custom_http_error
            ):
                pass
        
        print(f"Exception: {exc_info.value}")
        assert "Custom HTTP error" in str(exc_info.value)
        assert "429" in str(exc_info.value)
        assert "Rate limited" in str(exc_info.value)
        print("✓ Custom HTTP error callback used correctly")
    
    @pytest.mark.asyncio
    async def test_closes_response_on_timeout(self):
        """
        What it does: Closes response on timeout.
        Goal: Verify response is properly closed after timeout.
        """
        print("Setup: Mock request that times out...")
        
        responses = []
        
        async def mock_make_request():
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            responses.append(response)
            return response
        
        async def mock_stream_processor(response):
            raise FirstTokenTimeoutError("Timeout!")
            yield  # Make it a generator
        
        print("Action: Streaming with timeout...")
        
        try:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=2,
                first_token_timeout=30
            ):
                pass
        except Exception:
            pass
        
        print(f"Created {len(responses)} responses")
        
        # All responses should have been closed
        for i, response in enumerate(responses):
            print(f"Response {i} aclose called: {response.aclose.called}")
            response.aclose.assert_called()
        
        print("✓ Responses closed on timeout")
    
    @pytest.mark.asyncio
    async def test_propagates_non_timeout_exceptions(self):
        """
        What it does: Propagates non-timeout exceptions without retry.
        Goal: Verify other exceptions are not retried.
        """
        print("Setup: Mock request that raises RuntimeError...")
        
        call_count = 0
        
        async def mock_make_request():
            nonlocal call_count
            call_count += 1
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            raise RuntimeError("Not a timeout error")
            yield  # Make it a generator
        
        print("Action: Streaming with non-timeout error...")
        
        with pytest.raises(RuntimeError) as exc_info:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=3,
                first_token_timeout=30
            ):
                pass
        
        print(f"Call count: {call_count}")
        print(f"Exception: {exc_info.value}")
        
        assert call_count == 1  # Should NOT retry
        assert "Not a timeout error" in str(exc_info.value)
        print("✓ Non-timeout exceptions propagated without retry")
    
    @pytest.mark.asyncio
    async def test_uses_configured_max_retries(self):
        """
        What it does: Uses configured max_retries value.
        Goal: Verify max_retries parameter is respected.
        """
        print("Setup: Mock request that always times out...")
        
        call_count = 0
        
        async def mock_make_request():
            nonlocal call_count
            call_count += 1
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            raise FirstTokenTimeoutError("Timeout!")
            yield  # Make it a generator
        
        print("Action: Streaming with max_retries=5...")
        
        try:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=5,
                first_token_timeout=30
            ):
                pass
        except Exception:
            pass
        
        print(f"Call count: {call_count}")
        assert call_count == 5  # Should try exactly 5 times
        print("✓ max_retries parameter respected")
    
    @pytest.mark.asyncio
    async def test_multiple_retries_then_success(self):
        """
        What it does: Succeeds after multiple retries.
        Goal: Verify recovery after multiple failures.
        """
        print("Setup: Mock request that fails twice then succeeds...")
        
        call_count = 0
        
        async def mock_make_request():
            nonlocal call_count
            call_count += 1
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            nonlocal call_count
            if call_count < 3:
                raise FirstTokenTimeoutError(f"Timeout on attempt {call_count}")
            yield "finally_success"
        
        print("Action: Streaming with multiple retries...")
        chunks = []
        
        async for chunk in stream_with_first_token_retry(
            make_request=mock_make_request,
            stream_processor=mock_stream_processor,
            max_retries=5,
            first_token_timeout=30
        ):
            chunks.append(chunk)
        
        print(f"Call count: {call_count}")
        print(f"Received {len(chunks)} chunks")
        
        assert call_count == 3  # Failed twice, succeeded on third
        assert len(chunks) == 1
        assert chunks[0] == "finally_success"
        print("✓ Multiple retries then success works correctly")
    
    @pytest.mark.asyncio
    async def test_closes_response_on_http_error(self):
        """
        What it does: Closes response on HTTP error.
        Goal: Verify response is properly closed after HTTP error.
        """
        print("Setup: Mock request that returns HTTP error...")
        
        response = AsyncMock()
        response.status_code = 503
        response.aread = AsyncMock(return_value=b"Service Unavailable")
        response.aclose = AsyncMock()
        
        async def mock_make_request():
            return response
        
        async def mock_stream_processor(resp):
            yield "should not reach"
        
        print("Action: Streaming with HTTP error...")
        
        try:
            async for chunk in stream_with_first_token_retry(
                make_request=mock_make_request,
                stream_processor=mock_stream_processor,
                max_retries=3,
                first_token_timeout=30
            ):
                pass
        except Exception:
            pass
        
        print(f"Response aclose called: {response.aclose.called}")
        response.aclose.assert_called()
        print("✓ Response closed on HTTP error")
    
    @pytest.mark.asyncio
    async def test_reuses_initial_response_on_first_attempt(self):
        """
        What it does: Reuses initial_response on first attempt.
        Goal: Verify initial_response is used instead of calling make_request.
        """
        print("Setup: Mock initial response...")
        
        initial_response = AsyncMock()
        initial_response.status_code = 200
        initial_response.aclose = AsyncMock()
        
        make_request_called = False
        
        async def mock_make_request():
            nonlocal make_request_called
            make_request_called = True
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            # Verify we got the initial response
            assert response is initial_response
            yield "chunk_from_initial"
        
        print("Action: Streaming with initial_response...")
        chunks = []
        
        async for chunk in stream_with_first_token_retry(
            make_request=mock_make_request,
            stream_processor=mock_stream_processor,
            initial_response=initial_response,
            max_retries=3,
            first_token_timeout=30
        ):
            chunks.append(chunk)
        
        print(f"make_request called: {make_request_called}")
        print(f"Received {len(chunks)} chunks")
        
        # make_request should NOT be called on first attempt
        assert not make_request_called
        assert len(chunks) == 1
        assert chunks[0] == "chunk_from_initial"
        print("✓ initial_response reused on first attempt")
    
    @pytest.mark.asyncio
    async def test_calls_make_request_on_retry(self):
        """
        What it does: Calls make_request on retry attempts.
        Goal: Verify make_request is called when retrying after timeout.
        """
        print("Setup: Mock initial response that times out...")
        
        initial_response = AsyncMock()
        initial_response.status_code = 200
        initial_response.aclose = AsyncMock()
        
        make_request_call_count = 0
        
        async def mock_make_request():
            nonlocal make_request_call_count
            make_request_call_count += 1
            print(f"make_request called (retry attempt {make_request_call_count})")
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        attempt_count = 0
        
        async def mock_stream_processor(response):
            nonlocal attempt_count
            attempt_count += 1
            
            if attempt_count == 1:
                # First attempt with initial_response - timeout
                assert response is initial_response
                raise FirstTokenTimeoutError("Timeout on first attempt")
            else:
                # Retry attempts - should get response from make_request
                assert response is not initial_response
                yield "success_chunk"
        
        print("Action: Streaming with initial_response that times out...")
        chunks = []
        
        async for chunk in stream_with_first_token_retry(
            make_request=mock_make_request,
            stream_processor=mock_stream_processor,
            initial_response=initial_response,
            max_retries=3,
            first_token_timeout=30
        ):
            chunks.append(chunk)
        
        print(f"make_request call count: {make_request_call_count}")
        print(f"Total attempts: {attempt_count}")
        print(f"Received {len(chunks)} chunks")
        
        # make_request should be called once (on retry)
        assert make_request_call_count == 1
        assert attempt_count == 2  # First with initial_response, second with make_request
        assert len(chunks) == 1
        print("✓ make_request called on retry")
    
    @pytest.mark.asyncio
    async def test_initial_response_none_calls_make_request_immediately(self):
        """
        What it does: Calls make_request immediately when initial_response is None.
        Goal: Verify backward compatibility (old behavior).
        """
        print("Setup: No initial_response (None)...")
        
        make_request_call_count = 0
        
        async def mock_make_request():
            nonlocal make_request_call_count
            make_request_call_count += 1
            print(f"make_request called (attempt {make_request_call_count})")
            response = AsyncMock()
            response.status_code = 200
            response.aclose = AsyncMock()
            return response
        
        async def mock_stream_processor(response):
            yield "chunk"
        
        print("Action: Streaming without initial_response...")
        chunks = []
        
        async for chunk in stream_with_first_token_retry(
            make_request=mock_make_request,
            stream_processor=mock_stream_processor,
            initial_response=None,  # Explicitly None
            max_retries=3,
            first_token_timeout=30
        ):
            chunks.append(chunk)
        
        print(f"make_request call count: {make_request_call_count}")
        print(f"Received {len(chunks)} chunks")
        
        # make_request should be called immediately (old behavior)
        assert make_request_call_count == 1
        assert len(chunks) == 1
        print("✓ make_request called immediately when initial_response is None")


# ==================================================================================================
# Tests for UpstreamStreamError
# ==================================================================================================

class TestUpstreamStreamError:
    """Tests for the UpstreamStreamError exception."""

    def test_creates_with_message_and_default_retryable(self):
        """
        What it does: Creates the error with a message and default is_retryable.
        Purpose: str() must return the message and is_retryable defaults to True.
        """
        print("Action: Creating UpstreamStreamError...")
        error = UpstreamStreamError("The server closed the connection")

        assert str(error) == "The server closed the connection"
        assert str(error).strip() != ""
        assert error.is_retryable is True

    def test_can_mark_not_retryable(self):
        """
        What it does: Allows is_retryable to be set False.
        Purpose: Some transport failures are not safe to retry; the flag must be honored.
        """
        print("Action: Creating non-retryable UpstreamStreamError...")
        error = UpstreamStreamError("fatal", is_retryable=False)

        assert error.is_retryable is False

    def test_inherits_from_exception(self):
        """
        What it does: Confirms UpstreamStreamError is a normal Exception.
        Purpose: Broad `except Exception` handlers in routes must still catch it.
        """
        assert isinstance(UpstreamStreamError("x"), Exception)


# ==================================================================================================
# Tests for parse_kiro_stream() mid-stream transport-error conversion
# ==================================================================================================

class TestParseKiroStreamUpstreamError:
    """
    Tests that parse_kiro_stream converts transport-level failures into a typed
    UpstreamStreamError carrying a readable message (the core of optimization 1).
    """

    @pytest.mark.asyncio
    async def test_midstream_read_error_becomes_upstream_stream_error(self, mock_response, mock_parser):
        """
        What it does: A ReadError raised AFTER the first token is converted to
                      UpstreamStreamError with a readable, non-empty message.
        Purpose: Exact production case - upstream drops the connection mid-response and
                 str(ReadError) is empty. The client/log must never see "(empty message)".
        """
        print("Setup: first chunk OK, then empty-message ReadError mid-stream...")

        async def mock_aiter_bytes():
            yield b'first-chunk'
            raise httpx.ReadError("")  # empty message, like production

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream and expecting UpstreamStreamError...")
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with pytest.raises(UpstreamStreamError) as exc_info:
                    async for _ in parse_kiro_stream(mock_response, first_token_timeout=30):
                        pass

        err = exc_info.value
        print(f"Raised: {err!r} (retryable={err.is_retryable}, cause={type(err.__cause__).__name__})")
        # Readable, non-empty message - the whole point of the fix.
        assert str(err).strip() != ""
        assert "(empty message)" not in str(err)
        assert "closed the connection" in str(err)
        assert err.is_retryable is True
        # Original transport error preserved for server-side debugging via exc_info.
        assert isinstance(err.__cause__, httpx.ReadError)

    @pytest.mark.asyncio
    async def test_read_error_before_first_token_becomes_upstream_stream_error(self, mock_response, mock_parser):
        """
        What it does: A ReadError raised on the very first read is also converted.
        Purpose: The disconnect can happen before any token arrives; it must not leak
                 as a raw empty-message ReadError nor be mistaken for a timeout.
        """
        print("Setup: ReadError on the first read...")

        async def mock_aiter_bytes():
            raise httpx.ReadError("")
            yield  # pragma: no cover - makes this an async generator

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with pytest.raises(UpstreamStreamError) as exc_info:
                    async for _ in parse_kiro_stream(mock_response, first_token_timeout=30):
                        pass

        assert str(exc_info.value).strip() != ""
        assert isinstance(exc_info.value.__cause__, httpx.ReadError)

    @pytest.mark.asyncio
    async def test_midstream_remote_protocol_error_becomes_upstream_stream_error(self, mock_response, mock_parser):
        """
        What it does: A RemoteProtocolError mid-stream is converted to UpstreamStreamError.
        Purpose: "Server disconnected without sending a response" is the same failure class.
        """
        print("Setup: first chunk OK, then RemoteProtocolError...")

        async def mock_aiter_bytes():
            yield b'first-chunk'
            raise httpx.RemoteProtocolError("peer closed connection without complete message")

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with pytest.raises(UpstreamStreamError) as exc_info:
                    async for _ in parse_kiro_stream(mock_response, first_token_timeout=30):
                        pass

        assert str(exc_info.value).strip() != ""
        assert isinstance(exc_info.value.__cause__, httpx.RemoteProtocolError)

    @pytest.mark.asyncio
    async def test_non_transport_exception_is_not_converted(self, mock_response, mock_parser):
        """
        What it does: A non-httpx exception (ValueError) is NOT converted.
        Purpose: Guard against over-catching - genuine bugs must keep their own type so
                 they are not silently relabeled as connection-closed events.
        """
        print("Setup: first chunk OK, then a ValueError (simulated parsing bug)...")

        async def mock_aiter_bytes():
            yield b'first-chunk'
            raise ValueError("genuine parsing bug")

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream, expecting the original ValueError...")
        with patch('kiro.streaming_core.AwsEventStreamParser', return_value=mock_parser):
            with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
                with pytest.raises(ValueError, match="genuine parsing bug"):
                    async for _ in parse_kiro_stream(mock_response, first_token_timeout=30):
                        pass

    @pytest.mark.asyncio
    async def test_first_token_timeout_still_raised_not_converted(self, mock_response):
        """
        What it does: First-token timeout still raises FirstTokenTimeoutError.
        Purpose: Regression guard - the new httpx.RequestError branch must not interfere
                 with the first-token retry path (which keys off FirstTokenTimeoutError).
        """
        print("Setup: Mock response that times out on first token...")

        async def mock_aiter_bytes():
            yield b'never reached'

        mock_response.aiter_bytes = mock_aiter_bytes

        async def mock_wait_for_timeout(awaitable, *args, **kwargs):
            _close_unawaited(awaitable)
            raise asyncio.TimeoutError()

        print("Action: Parsing stream with a timeout...")
        with patch('kiro.streaming_core.asyncio.wait_for', side_effect=mock_wait_for_timeout):
            with pytest.raises(FirstTokenTimeoutError):
                async for _ in parse_kiro_stream(mock_response, first_token_timeout=30):
                    pass


# Kiro events for a Write call cut off after its file_path (the production case).
_WRITE_START_CHUNK = b'{"name":"Write","toolUseId":"tooluse_1","input":""}'
_WRITE_PATH_CHUNK = b'{"input":"{\\"file_path\\": \\"/workspace/project/plan.md\\""}'
_WRITE_PATH_ARGUMENTS = '{"file_path": "/workspace/project/plan.md"'


async def _parse_until_error(response: AsyncMock) -> UpstreamStreamError:
    """Run parse_kiro_stream (real parser) until it raises UpstreamStreamError."""
    with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False):
        with pytest.raises(UpstreamStreamError) as exc_info:
            async for _ in parse_kiro_stream(response, first_token_timeout=30):
                pass
    return exc_info.value


class TestParseKiroStreamInterruptionDiagnostics:
    """
    Tests that a broken upstream stream reports how long it was silent and which
    tool call was open, measured from the moment the request was sent.
    """

    @pytest.mark.asyncio
    async def test_cut_after_long_silence_names_silence_and_open_tool(self, mock_response):
        """
        What it does: A break 125 s after the request was sent, with a Write call
                      still open, yields a message naming the silence and the tool,
                      plus populated interruption diagnostics.
        Purpose: Production case - a buffering proxy released the start of a Write
                 call after about two minutes without data and closed the connection.
        """
        print("Setup: request sent 125 s ago, Write start + file_path, then a cut...")
        record_request_sent(mock_response, time.monotonic() - 125.0)

        async def mock_aiter_bytes():
            yield _WRITE_START_CHUNK
            yield _WRITE_PATH_CHUNK
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        err = await _parse_until_error(mock_response)

        print(f"Raised: {err}")
        assert err.is_retryable is True
        assert isinstance(err.__cause__, httpx.RemoteProtocolError)
        assert err.interruption is not None
        assert err.interruption.measured_from_request is True
        assert err.interruption.long_silence is True
        assert err.interruption.closing_silence_seconds >= 125.0
        assert err.interruption.bytes_received == len(_WRITE_START_CHUNK) + len(_WRITE_PATH_CHUNK)
        assert err.interruption.open_tool is not None
        assert err.interruption.open_tool.name == "Write"
        assert err.interruption.open_tool.argument_bytes == len(_WRITE_PATH_ARGUMENTS)
        assert "tool 'Write'" in str(err)
        assert "no data arrived for" in str(err)
        assert "smaller tool calls" in str(err)

    @pytest.mark.asyncio
    async def test_quick_cut_keeps_classifier_message_with_details(self, mock_response):
        """
        What it does: A break right after the first chunk keeps the classifier's
                      message and appends the connection details.
        Purpose: An ordinary disconnect is not misreported as a silent tool call.
        """
        print("Setup: no recorded send time, one content chunk, then a cut...")

        content_chunk = b'{"content":"Hello"}'

        async def mock_aiter_bytes():
            yield content_chunk
            raise httpx.ReadError("")

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        err = await _parse_until_error(mock_response)

        print(f"Raised: {err}")
        assert str(err).startswith(classify_network_error(httpx.ReadError("")).user_message)
        assert "Connection details:" in str(err)
        assert "after the response started" in str(err)
        assert f"{len(content_chunk)} bytes received." in str(err)
        assert err.interruption is not None
        assert err.interruption.long_silence is False
        assert err.interruption.open_tool is None

    @pytest.mark.asyncio
    async def test_read_timeout_after_long_silence_is_diagnosed(self, mock_response):
        """
        What it does: The gateway's own read timeout after a long silence gets the
                      silent-connection diagnosis too, with the classifier's retry flag.
        Purpose: A long tool call can hit STREAMING_READ_TIMEOUT instead of a proxy cut.
        """
        print("Setup: request sent 301 s ago, Write start, then ReadTimeout...")
        record_request_sent(mock_response, time.monotonic() - 301.0)

        async def mock_aiter_bytes():
            yield _WRITE_START_CHUNK
            raise httpx.ReadTimeout("")

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        err = await _parse_until_error(mock_response)

        print(f"Raised: {err}")
        assert err.is_retryable is classify_network_error(httpx.ReadTimeout("")).is_retryable
        assert err.interruption.long_silence is True
        assert "tool 'Write' (0 bytes received)" in str(err)
        assert isinstance(err.__cause__, httpx.ReadTimeout)

    @pytest.mark.asyncio
    async def test_cut_on_first_read_measures_wait_since_send(self, mock_response):
        """
        What it does: A break on the very first read reports the whole wait since
                      the request was sent, with no bytes and no tool.
        Purpose: The connection can die before any data reaches the gateway.
        """
        print("Setup: request sent 90 s ago, cut on first read...")
        record_request_sent(mock_response, time.monotonic() - 90.0)

        async def mock_aiter_bytes():
            raise httpx.RemoteProtocolError("peer closed connection")
            yield  # pragma: no cover - makes this an async generator

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        err = await _parse_until_error(mock_response)

        assert err.interruption.bytes_received == 0
        assert err.interruption.open_tool is None
        assert err.interruption.closing_silence_seconds >= 90.0
        assert "while the model was writing" not in str(err)

    @pytest.mark.asyncio
    async def test_cut_inside_split_surrogate_pair_still_raises_upstream_error(self, mock_response):
        """
        What it does: A cut right after half of an escaped surrogate pair still
                      raises UpstreamStreamError with the diagnosis.
        Purpose: Regression - measuring the open tool call's arguments raised
                 UnicodeEncodeError inside the error handler, which replaced the
                 disconnect with an unrelated encoding error.
        """
        print("Setup: Write start, half an emoji escape, then a cut...")
        record_request_sent(mock_response, time.monotonic() - 125.0)

        async def mock_aiter_bytes():
            yield _WRITE_START_CHUNK
            yield b'{"input":"\\ud83d"}'
            raise httpx.RemoteProtocolError("peer closed connection")

        mock_response.aiter_bytes = mock_aiter_bytes

        print("Action: Parsing stream...")
        err = await _parse_until_error(mock_response)

        print(f"Raised: {err}")
        assert isinstance(err.__cause__, httpx.RemoteProtocolError)
        assert err.interruption.open_tool.argument_bytes == 3
        assert "tool 'Write' (3 bytes received)" in str(err)

    @pytest.mark.asyncio
    async def test_interruption_log_line_carries_diagnosis(self, mock_response):
        """
        What it does: The "Upstream stream interrupted" log line carries the same
                      diagnosis as the client message.
        Purpose: Every surface logs the diagnosis, including streaming surfaces
                 whose protocol has no mid-stream error frame.
        """
        print("Setup: capture logs; request sent 125 s ago; Write start then cut...")
        from loguru import logger

        record_request_sent(mock_response, time.monotonic() - 125.0)

        async def mock_aiter_bytes():
            yield _WRITE_START_CHUNK
            raise httpx.RemoteProtocolError("peer closed connection")

        mock_response.aiter_bytes = mock_aiter_bytes
        log_lines = []
        sink_id = logger.add(log_lines.append, format="{message}", level="ERROR")
        try:
            err = await _parse_until_error(mock_response)
        finally:
            logger.remove(sink_id)

        interrupted = [line for line in log_lines if "Upstream stream interrupted" in line]
        print(f"Captured: {interrupted}")
        assert len(interrupted) == 1
        assert "[RemoteProtocolError]" in interrupted[0]
        assert str(err) in interrupted[0]


# ==================================================================================================
# Tests for collect_nonstreaming_with_retry()
# ==================================================================================================

class _FakeResponse:
    """Minimal httpx.Response stand-in that tracks aclose() calls."""

    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class TestCollectNonstreamingWithRetry:
    """
    Tests for collect_nonstreaming_with_retry - the non-streaming recovery path that
    re-issues the upstream request when the stream is interrupted before any bytes
    reach the client (optimization 2).
    """

    @pytest.mark.asyncio
    async def test_returns_payload_without_retry_on_success(self):
        """
        What it does: Returns the collected payload on the first successful attempt.
        Purpose: The happy path must not re-issue the request or touch make_request.
        """
        print("Setup: collect succeeds immediately...")
        initial = _FakeResponse(200)
        make_calls = {"n": 0}

        async def make_request():
            make_calls["n"] += 1
            return _FakeResponse(200)

        async def collect(resp):
            assert resp is initial  # first attempt must reuse the initial response
            return {"ok": True}

        result = await collect_nonstreaming_with_retry(initial, make_request, collect, max_attempts=3)

        assert result == {"ok": True}
        assert make_calls["n"] == 0
        # The final response is always released (no-op once fully consumed).
        assert initial.closed is True

    @pytest.mark.asyncio
    async def test_cancellation_closes_inflight_response(self):
        """
        What it does: Cancelling the collection closes the in-flight upstream response.
        Purpose: A client disconnect must stop the upstream generation on the
        pooled non-streaming client instead of leaving the connection running.
        """
        initial = _FakeResponse(200)
        started = asyncio.Event()

        async def make_request():
            return _FakeResponse(200)

        async def collect(resp):
            started.set()
            await asyncio.Event().wait()

        task = asyncio.ensure_future(
            collect_nonstreaming_with_retry(initial, make_request, collect, max_attempts=3)
        )
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert initial.closed is True

    @pytest.mark.asyncio
    async def test_retries_once_then_succeeds(self):
        """
        What it does: Recovers when the first collection is interrupted and the retry works.
        Purpose: The core win - a transient mid-response disconnect is healed transparently.
        """
        print("Setup: collect fails once (retryable), then succeeds...")
        initial = _FakeResponse(200)
        reissued = _FakeResponse(200)
        collect_calls = {"n": 0}
        make_calls = {"n": 0}

        async def make_request():
            make_calls["n"] += 1
            return reissued

        async def collect(resp):
            collect_calls["n"] += 1
            if collect_calls["n"] == 1:
                assert resp is initial
                raise UpstreamStreamError("closed mid-response", is_retryable=True)
            assert resp is reissued  # second attempt uses the re-issued response
            return {"ok": True}

        result = await collect_nonstreaming_with_retry(initial, make_request, collect, max_attempts=2)

        assert result == {"ok": True}
        assert collect_calls["n"] == 2
        assert make_calls["n"] == 1
        assert initial.closed is True  # broken response is closed before re-issuing

    @pytest.mark.asyncio
    async def test_raises_after_exhausting_attempts(self):
        """
        What it does: Raises UpstreamStreamError when every attempt is interrupted.
        Purpose: On exhaustion the error must propagate (the route turns it into a
                 readable 500), and the request is re-issued exactly max_attempts-1 times.
        """
        print("Setup: collect always fails with a retryable error...")
        make_calls = {"n": 0}

        async def make_request():
            make_calls["n"] += 1
            return _FakeResponse(200)

        async def collect(resp):
            raise UpstreamStreamError("still closed", is_retryable=True)

        with pytest.raises(UpstreamStreamError, match="still closed"):
            await collect_nonstreaming_with_retry(_FakeResponse(200), make_request, collect, max_attempts=3)

        # 3 attempts total => 2 re-issues.
        assert make_calls["n"] == 2

    @pytest.mark.asyncio
    async def test_non_retryable_error_is_not_retried(self):
        """
        What it does: A non-retryable UpstreamStreamError raises immediately.
        Purpose: Respect the is_retryable flag - never re-issue when recovery is pointless.
        """
        print("Setup: collect raises a non-retryable error...")
        make_calls = {"n": 0}

        async def make_request():
            make_calls["n"] += 1
            return _FakeResponse(200)

        async def collect(resp):
            raise UpstreamStreamError("fatal", is_retryable=False)

        with pytest.raises(UpstreamStreamError, match="fatal"):
            await collect_nonstreaming_with_retry(_FakeResponse(200), make_request, collect, max_attempts=3)

        assert make_calls["n"] == 0

    @pytest.mark.asyncio
    async def test_reissued_non_200_surfaces_interruption_and_closes_response(self):
        """
        What it does: When the re-issued request returns non-200, the original
                      interruption is surfaced and the fresh response is closed.
        Purpose: Avoid masking the disconnect with the retry's status body and avoid
                 leaking the freshly opened connection.
        """
        print("Setup: collect fails retryable, re-issue returns 503...")
        bad = _FakeResponse(503)
        collect_calls = {"n": 0}

        async def make_request():
            return bad

        async def collect(resp):
            collect_calls["n"] += 1
            raise UpstreamStreamError("closed", is_retryable=True)

        with pytest.raises(UpstreamStreamError, match="closed"):
            await collect_nonstreaming_with_retry(_FakeResponse(200), make_request, collect, max_attempts=2)

        assert collect_calls["n"] == 1  # never collected the non-200 response
        assert bad.closed is True

    @pytest.mark.asyncio
    async def test_max_attempts_one_disables_retry(self):
        """
        What it does: max_attempts=1 performs no retry even for a retryable error.
        Purpose: Operators can switch the recovery off via configuration.
        """
        print("Setup: retryable failure but max_attempts=1...")
        make_calls = {"n": 0}

        async def make_request():
            make_calls["n"] += 1
            return _FakeResponse(200)

        async def collect(resp):
            raise UpstreamStreamError("closed", is_retryable=True)

        with pytest.raises(UpstreamStreamError):
            await collect_nonstreaming_with_retry(_FakeResponse(200), make_request, collect, max_attempts=1)

        assert make_calls["n"] == 0

    @pytest.mark.asyncio
    async def test_non_upstream_exception_propagates_unchanged(self):
        """
        What it does: A non-UpstreamStreamError from collect propagates without retry.
        Purpose: Genuine bugs (e.g. ValueError) must not be retried or relabeled.
        """
        print("Setup: collect raises ValueError...")
        make_calls = {"n": 0}

        async def make_request():
            make_calls["n"] += 1
            return _FakeResponse(200)

        async def collect(resp):
            raise ValueError("genuine bug")

        with pytest.raises(ValueError, match="genuine bug"):
            await collect_nonstreaming_with_retry(_FakeResponse(200), make_request, collect, max_attempts=3)

        assert make_calls["n"] == 0


# ==================================================================================================
# Tests for content-filter refusal propagation
# ==================================================================================================

class TestRefusalPropagation:
    """Refusal events flow through _process_chunk and collect_stream_to_result."""

    @pytest.mark.asyncio
    async def test_process_chunk_yields_refusal_event(self, mock_parser):
        """
        What it does: Parser returns a refusal event; _process_chunk forwards it.
        Goal: KiroEvent(type='refusal') carries the refusal metadata through.
        """
        mock_parser.feed.return_value = [
            {"type": "refusal", "data": {"category": "CYBER", "explanation": "blocked"}}
        ]

        events = [e async for e in _process_chunk(mock_parser, b"chunk", None)]

        refusals = [e for e in events if e.type == "refusal"]
        assert len(refusals) == 1
        assert refusals[0].refusal == {"category": "CYBER", "explanation": "blocked"}

    @pytest.mark.asyncio
    async def test_collect_stream_captures_refusal(self, mock_response, mock_parser):
        """
        What it does: A stream carrying a refusal event is collected.
        Goal: StreamResult.refusal is populated and content stays empty.
        """
        mock_parser.feed.return_value = [
            {"type": "refusal", "data": {"category": "CYBER", "explanation": "nope"}},
            {"type": "context_usage", "data": 23.2},
        ]

        async def mock_aiter_bytes():
            yield b"chunk1"

        mock_response.aiter_bytes = mock_aiter_bytes

        with patch("kiro.streaming_core.AwsEventStreamParser", return_value=mock_parser):
            with patch("kiro.streaming_core.FAKE_REASONING_ENABLED", False):
                result = await collect_stream_to_result(mock_response, first_token_timeout=30)

        assert result.refusal == {"category": "CYBER", "explanation": "nope"}
        assert result.content == ""
        assert result.context_usage_percentage == 23.2


class TestFormatRefusalMessage:
    """format_refusal_message is the single source of refusal text for all surfaces."""

    def test_uses_upstream_explanation_when_present(self):
        """Goal: Kiro's own explanation is surfaced verbatim (trimmed)."""
        msg = format_refusal_message({"category": "CYBER", "explanation": "  blocked X  "})
        assert msg == "blocked X"

    def test_falls_back_when_explanation_missing(self):
        """Goal: A non-empty, generic message is returned when no explanation."""
        assert format_refusal_message({"category": "CYBER"}) == DEFAULT_REFUSAL_MESSAGE

    def test_falls_back_on_blank_explanation(self):
        """Goal: Whitespace-only explanation falls back to the default."""
        assert format_refusal_message({"explanation": "   "}) == DEFAULT_REFUSAL_MESSAGE

    def test_falls_back_on_none(self):
        """Goal: None refusal yields the default message (never empty)."""
        assert format_refusal_message(None) == DEFAULT_REFUSAL_MESSAGE

    def test_falls_back_on_non_string_explanation(self):
        """Goal: Non-string explanation is rejected and the default is used."""
        assert format_refusal_message({"explanation": 123}) == DEFAULT_REFUSAL_MESSAGE


# ==================================================================================================
# Native reasoning (Kiro reasoningContentEvent)
# ==================================================================================================

def _frame(event_type: str, payload: bytes) -> bytes:
    """
    Encode one AWS event-stream message the way Kiro sends it.

    Args:
        event_type: Value of the ``:event-type`` header.
        payload: JSON payload bytes.

    Returns:
        The framed message: prelude, prelude CRC, string headers, payload, message CRC.
    """
    import struct
    import zlib

    headers = b""
    for name, value in (
        (":event-type", event_type),
        (":content-type", "application/json"),
        (":message-type", "event"),
    ):
        encoded = value.encode("utf-8")
        headers += bytes([len(name)]) + name.encode("ascii") + b"\x07"
        headers += struct.pack(">H", len(encoded)) + encoded
    total = 12 + len(headers) + len(payload) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude += struct.pack(">I", zlib.crc32(prelude))
    message = prelude + headers + payload
    return message + struct.pack(">I", zlib.crc32(message))


_NATIVE_REASONING_STREAM = b"".join([
    _frame("reasoningContentEvent", b'{"text":"Check the "}'),
    _frame("reasoningContentEvent", b'{"text":"config."}'),
    _frame("reasoningContentEvent", b'{"signature":"sig-test-0001"}'),
    _frame("assistantResponseEvent", b'{"content":"Done."}'),
])


class TestNativeReasoning:
    """Kiro's native reasoning becomes ``thinking`` events marked ``native``."""

    @pytest.mark.asyncio
    async def test_reasoning_maps_to_native_thinking_events(self):
        """
        What it does: Runs real parser output for reasoning, signature and answer through _process_chunk.
        Goal: Reasoning text and signature become native thinking events; the answer stays content.
        """
        from kiro.parsers import AwsEventStreamParser

        with patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'as_reasoning_content'):
            events = [e async for e in _process_chunk(AwsEventStreamParser(), _NATIVE_REASONING_STREAM, None)]

        assert events == [
            KiroEvent(type="thinking", thinking_content="Check the ", native=True),
            KiroEvent(type="thinking", thinking_content="config.", native=True),
            KiroEvent(type="thinking", thinking_content="", native=True, signature="sig-test-0001"),
            KiroEvent(type="content", content="Done."),
        ]

    @pytest.mark.asyncio
    async def test_remove_mode_drops_native_reasoning(self):
        """
        What it does: Same stream with FAKE_REASONING_HANDLING=remove.
        Goal: Reasoning and its signature are not passed on; the answer is.
        """
        from kiro.parsers import AwsEventStreamParser

        with patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'remove'):
            events = [e async for e in _process_chunk(AwsEventStreamParser(), _NATIVE_REASONING_STREAM, None)]

        assert events == [KiroEvent(type="content", content="Done.")]

    @pytest.mark.asyncio
    async def test_collect_keeps_reasoning_and_signature(self, mock_response):
        """
        What it does: Collects a stream with reasoning, signature and answer, split into 3-byte chunks.
        Goal: StreamResult holds the joined reasoning text and the signature.
        """
        async def aiter_bytes():
            for start in range(0, len(_NATIVE_REASONING_STREAM), 3):
                yield _NATIVE_REASONING_STREAM[start:start + 3]

        mock_response.aiter_bytes = aiter_bytes

        with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False), \
             patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'as_reasoning_content'):
            result = await collect_stream_to_result(mock_response, first_token_timeout=5)

        assert result.thinking_content == "Check the config."
        assert result.thinking_signature == "sig-test-0001"
        assert result.content == "Done."

    @pytest.mark.asyncio
    async def test_collect_keeps_last_signature(self, mock_response):
        """
        What it does: Two signature frames in one response.
        Goal: The last signature wins.
        """
        stream = (
            _frame("reasoningContentEvent", b'{"text":"a"}')
            + _frame("reasoningContentEvent", b'{"signature":"sig-first"}')
            + _frame("reasoningContentEvent", b'{"text":"b"}')
            + _frame("reasoningContentEvent", b'{"signature":"sig-second"}')
        )

        async def aiter_bytes():
            yield stream

        mock_response.aiter_bytes = aiter_bytes

        with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False), \
             patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'as_reasoning_content'):
            result = await collect_stream_to_result(mock_response, first_token_timeout=5)

        assert result.thinking_content == "ab"
        assert result.thinking_signature == "sig-second"

    @pytest.mark.asyncio
    async def test_reasoning_first_chunk_then_answer(self, mock_response):
        """
        What it does: The first chunk carries only reasoning; the answer comes in a later chunk.
        Goal: parse_kiro_stream yields both, in order, across chunks.
        """
        async def aiter_bytes():
            yield _frame("reasoningContentEvent", b'{"text":"thinking"}')
            yield _frame("assistantResponseEvent", b'{"content":"answer"}')

        mock_response.aiter_bytes = aiter_bytes

        with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False), \
             patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'as_reasoning_content'):
            events = [e async for e in parse_kiro_stream(mock_response, first_token_timeout=5)]

        assert [e.type for e in events] == ["thinking", "content"]


class TestNativeReasoningFixes:
    """Regressions found in review of native reasoning handling."""

    @pytest.mark.asyncio
    async def test_bracket_text_in_reasoning_is_not_a_tool_call(self, mock_response):
        """
        What it does: Native reasoning quotes a bracket-style tool call; the answer does not.
        Goal: Only the model's answer is scanned for bracket tool calls, as in streaming.
        """
        bracket = "[" + 'Called get_weather with args: {"city": "London"}' + "]"
        stream = (
            _frame("reasoningContentEvent", json.dumps({"text": "Do not emit " + bracket}).encode())
            + _frame("assistantResponseEvent", b'{"content":"Done."}')
        )

        async def aiter_bytes():
            yield stream

        mock_response.aiter_bytes = aiter_bytes

        with patch('kiro.streaming_core.FAKE_REASONING_ENABLED', False), \
             patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'as_reasoning_content'):
            result = await collect_stream_to_result(mock_response, first_token_timeout=5)

        assert result.tool_calls == []
        assert bracket in result.thinking_content

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["pass", "strip_tags", "remove"])
    async def test_native_reasoning_shown_only_as_reasoning_content(self, mode):
        """
        What it does: Native reasoning under the modes that put fake thinking into the answer.
        Goal: Native reasoning is never glued into the answer text; it is dropped instead.
        """
        from kiro.parsers import AwsEventStreamParser

        with patch('kiro.streaming_core.FAKE_REASONING_HANDLING', mode):
            events = [e async for e in _process_chunk(AwsEventStreamParser(), _NATIVE_REASONING_STREAM, None)]

        assert events == [KiroEvent(type="content", content="Done.")]

    @pytest.mark.asyncio
    async def test_frame_with_text_and_signature_keeps_both(self):
        """
        What it does: One reasoningContentEvent frame carries both text and signature.
        Goal: Neither the reasoning text nor the signature is lost, in either key order.
        """
        from kiro.parsers import AwsEventStreamParser

        for payload in (b'{"text":"plan","signature":"sig-x"}', b'{"signature":"sig-x","text":"plan"}'):
            with patch('kiro.streaming_core.FAKE_REASONING_HANDLING', 'as_reasoning_content'):
                events = [e async for e in _process_chunk(
                    AwsEventStreamParser(), _frame("reasoningContentEvent", payload), None
                )]

            assert events == [
                KiroEvent(type="thinking", thinking_content="plan", native=True),
                KiroEvent(type="thinking", thinking_content="", native=True, signature="sig-x"),
            ], payload


class TestNativeReasoningRounds:
    """Non-streaming collection keeps native reasoning per web-search round."""

    @pytest.mark.asyncio
    async def test_rounds_split_at_web_searches(self, mock_response):
        """
        What it does: Reasoning, text, a gateway web search, then the continuation reasons and answers.
        Goal: Each round keeps its own reasoning text and signature, as streaming does.
        """
        call = object()
        events = [
            KiroEvent(type="thinking", thinking_content="t0", native=True),
            KiroEvent(type="thinking", thinking_content="", native=True, signature="s0"),
            KiroEvent(type="content", content="A "),
            KiroEvent(type="web_search", web_search=call),
            KiroEvent(type="thinking", thinking_content="t1", native=True),
            KiroEvent(type="thinking", thinking_content="", native=True, signature="s1"),
            KiroEvent(type="content", content="B"),
        ]

        async def fake_iter(*args, **kwargs):
            for event in events:
                yield event

        with patch("kiro.web_search.iter_kiro_events", fake_iter):
            result = await collect_stream_to_result(mock_response, first_token_timeout=5)

        assert result.native_rounds == [
            {"round": 0, "text": "t0", "signature": "s0"},
            {"round": 1, "text": "t1", "signature": "s1"},
        ]
        assert result.thinking_content == "t0t1"
        assert result.thinking_signature == "s1"

    @pytest.mark.asyncio
    async def test_fake_thinking_is_not_a_native_round(self, mock_response):
        """What it does: tag-extracted (fake) thinking does not create native rounds."""
        async def fake_iter(*args, **kwargs):
            yield KiroEvent(type="thinking", thinking_content="fake")
            yield KiroEvent(type="content", content="x")

        with patch("kiro.web_search.iter_kiro_events", fake_iter):
            result = await collect_stream_to_result(mock_response, first_token_timeout=5)

        assert result.native_rounds == []
        assert result.thinking_content == "fake"
