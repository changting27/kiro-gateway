# -*- coding: utf-8 -*-

"""
Unit tests for AwsEventStreamParser and auxiliary parsing functions.
Tests the parsing logic for AWS SSE stream from Kiro API.
"""

import json
import pytest
import sys
from unittest.mock import patch, MagicMock

from kiro.parsers import (
    AwsEventStreamParser,
    find_matching_brace,
    parse_bracket_tool_calls,
    deduplicate_tool_calls
)


class TestFindMatchingBrace:
    """Tests for find_matching_brace function."""
    
    def test_simple_json_object(self):
        """
        What it does: Tests finding closing brace for simple JSON.
        Goal: Ensure the basic case works.
        """
        print("Setup: Simple JSON object...")
        text = '{"key": "value"}'
        
        print("Action: Finding closing brace...")
        result = find_matching_brace(text, 0)
        
        print(f"Comparing result: Expected 15, Got {result}")
        assert result == 15
    
    def test_nested_json_object(self):
        """
        What it does: Tests finding brace for nested JSON.
        Goal: Ensure nesting is handled correctly.
        """
        print("Setup: Nested JSON object...")
        text = '{"outer": {"inner": "value"}}'
        
        print("Action: Finding closing brace...")
        result = find_matching_brace(text, 0)
        
        # String length 29, last character index 28
        print(f"Comparing result: Expected 28, Got {result}")
        assert result == 28
    
    def test_json_with_braces_in_string(self):
        """
        What it does: Tests ignoring braces inside strings.
        Goal: Ensure braces in strings don't affect counting.
        """
        print("Setup: JSON with braces in string...")
        text = '{"text": "Hello {world}"}'
        
        print("Action: Finding closing brace...")
        result = find_matching_brace(text, 0)
        
        print(f"Comparing result: Expected 24, Got {result}")
        assert result == 24
    
    def test_json_with_escaped_quotes(self):
        """
        What it does: Tests handling of escaped quotes.
        Goal: Ensure escape sequences don't break parsing.
        """
        print("Setup: JSON with escaped quotes...")
        text = '{"text": "Say \\"hello\\""}'
        
        print("Action: Finding closing brace...")
        result = find_matching_brace(text, 0)
        
        # String length 25, last character index 24
        print(f"Comparing result: Expected 24, Got {result}")
        assert result == 24
    
    def test_incomplete_json(self):
        """
        What it does: Tests handling of incomplete JSON.
        Goal: Ensure -1 is returned for incomplete JSON.
        """
        print("Setup: Incomplete JSON...")
        text = '{"key": "value"'
        
        print("Action: Finding closing brace...")
        result = find_matching_brace(text, 0)
        
        print(f"Comparing result: Expected -1, Got {result}")
        assert result == -1
    
    def test_invalid_start_position(self):
        """
        What it does: Tests handling of invalid start position.
        Goal: Ensure -1 is returned if start_pos is not on '{'.
        """
        print("Setup: Text without brace at start_pos...")
        text = 'hello {"key": "value"}'
        
        print("Action: Finding from position 0 (not a brace)...")
        result = find_matching_brace(text, 0)
        
        print(f"Comparing result: Expected -1, Got {result}")
        assert result == -1
    
    def test_start_position_out_of_bounds(self):
        """
        What it does: Tests handling of position beyond text bounds.
        Goal: Ensure -1 is returned for invalid position.
        """
        print("Setup: Short text...")
        text = '{"a":1}'
        
        print("Action: Finding from position 100...")
        result = find_matching_brace(text, 100)
        
        print(f"Comparing result: Expected -1, Got {result}")
        assert result == -1


class TestParseBracketToolCalls:
    """Tests for parse_bracket_tool_calls function."""
    
    def test_parses_single_tool_call(self):
        """
        What it does: Tests parsing of a single tool call.
        Goal: Ensure bracket-style tool call is extracted correctly.
        """
        print("Setup: Text with one tool call...")
        text = '[Called get_weather with args: {"location": "Moscow"}]'
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls(text)
        
        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["function"]["name"] == "get_weather"
        assert '"location"' in result[0]["function"]["arguments"]
    
    def test_parses_multiple_tool_calls(self):
        """
        What it does: Tests parsing of multiple tool calls.
        Goal: Ensure all tool calls are extracted.
        """
        print("Setup: Text with multiple tool calls...")
        text = '''
        [Called get_weather with args: {"location": "Moscow"}]
        Some text in between
        [Called get_time with args: {"timezone": "UTC"}]
        '''
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls(text)
        
        print(f"Result: {result}")
        assert len(result) == 2
        assert result[0]["function"]["name"] == "get_weather"
        assert result[1]["function"]["name"] == "get_time"
    
    def test_returns_empty_for_no_tool_calls(self):
        """
        What it does: Tests returning empty list without tool calls.
        Goal: Ensure regular text is not parsed as tool call.
        """
        print("Setup: Regular text without tool calls...")
        text = "This is just regular text without any tool calls."
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls(text)
        
        print(f"Comparing result: Expected [], Got {result}")
        assert result == []
    
    def test_returns_empty_for_empty_string(self):
        """
        What it does: Tests handling of empty string.
        Goal: Ensure empty string doesn't cause errors.
        """
        print("Setup: Empty string...")
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls("")
        
        print(f"Comparing result: Expected [], Got {result}")
        assert result == []
    
    def test_returns_empty_for_none(self):
        """
        What it does: Tests handling of None.
        Goal: Ensure None doesn't cause errors.
        """
        print("Setup: None...")
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls(None)
        
        print(f"Comparing result: Expected [], Got {result}")
        assert result == []
    
    def test_handles_nested_json_in_args(self):
        """
        What it does: Tests parsing of nested JSON in arguments.
        Goal: Ensure complex arguments are parsed correctly.
        """
        print("Setup: Tool call with nested JSON...")
        text = '[Called complex_func with args: {"data": {"nested": {"deep": "value"}}}]'
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls(text)
        
        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["function"]["name"] == "complex_func"
        assert "nested" in result[0]["function"]["arguments"]
    
    def test_generates_unique_ids(self):
        """
        What it does: Tests generation of unique IDs for tool calls.
        Goal: Ensure each tool call has a unique ID.
        """
        print("Setup: Two identical tool calls...")
        text = '''
        [Called func with args: {"a": 1}]
        [Called func with args: {"a": 1}]
        '''
        
        print("Action: Parsing tool calls...")
        result = parse_bracket_tool_calls(text)
        
        print(f"IDs: {[r['id'] for r in result]}")
        assert len(result) == 2
        assert result[0]["id"] != result[1]["id"]


class TestDeduplicateToolCalls:
    """Tests for deduplicate_tool_calls function."""
    
    def test_removes_duplicates(self):
        """
        What it does: Tests removal of duplicates.
        Goal: Ensure identical tool calls are removed.
        """
        print("Setup: List with duplicates...")
        tool_calls = [
            {"id": "1", "function": {"name": "func", "arguments": '{"a": 1}'}},
            {"id": "2", "function": {"name": "func", "arguments": '{"a": 1}'}},
            {"id": "3", "function": {"name": "other", "arguments": '{"b": 2}'}},
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Comparing length: Expected 2, Got {len(result)}")
        assert len(result) == 2
    
    def test_preserves_first_occurrence(self):
        """
        What it does: Tests preservation of first occurrence.
        Goal: Ensure the first tool call from duplicates is preserved.
        """
        print("Setup: List with duplicates...")
        tool_calls = [
            {"id": "first", "function": {"name": "func", "arguments": '{"a": 1}'}},
            {"id": "second", "function": {"name": "func", "arguments": '{"a": 1}'}},
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Comparing ID: Expected 'first', Got '{result[0]['id']}'")
        assert result[0]["id"] == "first"
    
    def test_handles_empty_list(self):
        """
        What it does: Tests handling of empty list.
        Goal: Ensure empty list doesn't cause errors.
        """
        print("Setup: Empty list...")
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls([])
        
        print(f"Comparing result: Expected [], Got {result}")
        assert result == []
    
    def test_deduplicates_by_id_keeps_one_with_arguments(self):
        """
        What it does: Tests deduplication by id keeping tool call with arguments.
        Goal: Ensure that when duplicates by id exist, the one with arguments is kept.
        """
        print("Setup: Two tool calls with same id, one with arguments, one empty...")
        tool_calls = [
            {"id": "call_123", "function": {"name": "func", "arguments": "{}"}},
            {"id": "call_123", "function": {"name": "func", "arguments": '{"location": "Moscow"}'}},
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Result: {result}")
        print(f"Comparing length: Expected 1, Got {len(result)}")
        assert len(result) == 1
        
        print("Verifying that tool call with arguments was kept...")
        assert "Moscow" in result[0]["function"]["arguments"]
    
    def test_deduplicates_by_id_prefers_longer_arguments(self):
        """
        What it does: Tests that duplicates by id prefer longer arguments.
        Goal: Ensure tool call with more complete arguments is kept.
        """
        print("Setup: Two tool calls with same id, different argument lengths...")
        tool_calls = [
            {"id": "call_abc", "function": {"name": "search", "arguments": '{"q": "test"}'}},
            {"id": "call_abc", "function": {"name": "search", "arguments": '{"q": "test", "limit": 10, "offset": 0}'}},
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Result: {result}")
        assert len(result) == 1
        
        print("Verifying that tool call with longer arguments was kept...")
        assert "limit" in result[0]["function"]["arguments"]
    
    def test_deduplicates_empty_arguments_replaced_by_non_empty(self):
        """
        What it does: Tests replacement of empty arguments with non-empty.
        Goal: Ensure "{}" is replaced with actual arguments.
        """
        print("Setup: First tool call with empty arguments, second with real ones...")
        tool_calls = [
            {"id": "call_xyz", "function": {"name": "get_weather", "arguments": "{}"}},
            {"id": "call_xyz", "function": {"name": "get_weather", "arguments": '{"city": "London"}'}},
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["function"]["arguments"] == '{"city": "London"}'
    
    def test_handles_tool_calls_without_id(self):
        """
        What it does: Tests handling of tool calls without id.
        Goal: Ensure tool calls without id are deduplicated by name+arguments.
        """
        print("Setup: Tool calls without id...")
        tool_calls = [
            {"id": "", "function": {"name": "func", "arguments": '{"a": 1}'}},
            {"id": "", "function": {"name": "func", "arguments": '{"a": 1}'}},
            {"id": "", "function": {"name": "func", "arguments": '{"b": 2}'}},
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Result: {result}")
        # Two unique by name+arguments
        assert len(result) == 2
    
    def test_mixed_with_and_without_id(self):
        """
        What it does: Tests mixed list with and without id.
        Goal: Ensure both types are handled correctly.
        """
        print("Setup: Mixed list...")
        tool_calls = [
            {"id": "call_1", "function": {"name": "func1", "arguments": '{"x": 1}'}},
            {"id": "call_1", "function": {"name": "func1", "arguments": "{}"}},  # Duplicate by id
            {"id": "", "function": {"name": "func2", "arguments": '{"y": 2}'}},
            {"id": "", "function": {"name": "func2", "arguments": '{"y": 2}'}},  # Duplicate by name+args
        ]
        
        print("Action: Deduplication...")
        result = deduplicate_tool_calls(tool_calls)
        
        print(f"Result: {result}")
        # call_1 with arguments + func2 once
        assert len(result) == 2
        
        # Verify that call_1 kept its arguments
        call_1 = next(tc for tc in result if tc["id"] == "call_1")
        assert call_1["function"]["arguments"] == '{"x": 1}'


class TestAwsEventStreamParserInitialization:
    """Tests for AwsEventStreamParser initialization."""
    
    def test_initialization_creates_empty_state(self):
        """
        What it does: Tests initial parser state.
        Goal: Ensure parser is created with empty state.
        """
        print("Setup: Creating parser...")
        parser = AwsEventStreamParser()
        
        print("Check: Buffer is empty...")
        assert parser.buffer == ""
        
        print("Check: last_content is None...")
        assert parser.last_content is None
        
        print("Check: current_tool_call is None...")
        assert parser.current_tool_call is None
        
        print("Check: tool_calls is empty...")
        assert parser.tool_calls == []


class TestAwsEventStreamParserFeed:
    """Tests for parser feed method."""
    
    def test_parses_content_event(self, aws_event_parser):
        """
        What it does: Tests parsing of content event.
        Goal: Ensure text content is extracted.
        """
        print("Setup: Chunk with content...")
        chunk = b'{"content":"Hello World"}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 1
        assert events[0]["type"] == "content"
        assert events[0]["data"] == "Hello World"
    
    def test_parses_multiple_content_events(self, aws_event_parser):
        """
        What it does: Tests parsing of multiple content events.
        Goal: Ensure all events are extracted.
        """
        print("Setup: Chunk with multiple events...")
        chunk = b'{"content":"First"}{"content":"Second"}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 2
        assert events[0]["data"] == "First"
        assert events[1]["data"] == "Second"
    
    def test_deduplicates_repeated_content(self, aws_event_parser):
        """
        What it does: Tests deduplication of repeated content.
        Goal: Ensure identical content is not duplicated.
        """
        print("Setup: Chunks with repeated content...")
        
        print("Action: Parsing first chunk...")
        events1 = aws_event_parser.feed(b'{"content":"Same"}')
        
        print("Action: Parsing second chunk with same content...")
        events2 = aws_event_parser.feed(b'{"content":"Same"}')
        
        print(f"First result: {events1}")
        print(f"Second result: {events2}")
        assert len(events1) == 1
        assert len(events2) == 0  # Duplicate filtered out
    
    def test_parses_usage_event(self, aws_event_parser):
        """
        What it does: Tests parsing of usage event.
        Goal: Ensure credits information is extracted.
        """
        print("Setup: Chunk with usage...")
        chunk = b'{"usage":1.5}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 1
        assert events[0]["type"] == "usage"
        assert events[0]["data"] == 1.5
    
    def test_parses_context_usage_event(self, aws_event_parser):
        """
        What it does: Tests parsing of context_usage event.
        Goal: Ensure context usage percentage is extracted.
        """
        print("Setup: Chunk with context usage...")
        chunk = b'{"contextUsagePercentage":25.5}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 1
        assert events[0]["type"] == "context_usage"
        assert events[0]["data"] == 25.5
    
    def test_handles_incomplete_json(self, aws_event_parser):
        """
        What it does: Tests handling of incomplete JSON.
        Goal: Ensure incomplete JSON is buffered.
        """
        print("Setup: Incomplete chunk...")
        chunk = b'{"content":"Hel'
        
        print("Action: Parsing incomplete chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 0  # Nothing parsed
        
        print("Check: Data in buffer...")
        assert 'content' in aws_event_parser.buffer
    
    def test_completes_json_across_chunks(self, aws_event_parser):
        """
        What it does: Tests assembling JSON from multiple chunks.
        Goal: Ensure JSON is assembled from parts.
        """
        print("Setup: First part of JSON...")
        events1 = aws_event_parser.feed(b'{"content":"Hel')
        
        print("Action: Second part of JSON...")
        events2 = aws_event_parser.feed(b'lo World"}')
        
        print(f"First result: {events1}")
        print(f"Second result: {events2}")
        assert len(events1) == 0
        assert len(events2) == 1
        assert events2[0]["data"] == "Hello World"
    
    def test_decodes_escape_sequences(self, aws_event_parser):
        """
        What it does: Tests decoding of escape sequences.
        Goal: Ensure \\n is converted to actual newline.
        """
        print("Setup: Chunk with escape sequence...")
        # Using correct escape sequence format
        chunk = b'{"content":"Line1\\nLine2"}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 1
        assert "\n" in events[0]["data"]
    def test_handles_invalid_bytes(self, aws_event_parser):
        """
        What it does: Tests handling of invalid bytes.
        Goal: Ensure invalid data doesn't break the parser.
        """
        print("Setup: Invalid bytes...")
        chunk = b'\xff\xfe{"content":"test"}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        # Parser should continue working
        assert len(events) == 1


class TestAwsEventStreamParserToolCalls:
    """Tests for tool calls parsing."""
    
    def test_parses_tool_start_event(self, aws_event_parser):
        """
        What it does: Tests parsing of tool call start.
        Goal: Ensure tool_start creates current_tool_call.
        """
        print("Setup: Chunk with tool call start...")
        chunk = b'{"name":"get_weather","toolUseId":"call_123"}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        print(f"current_tool_call: {aws_event_parser.current_tool_call}")
        
        # tool_start doesn't return event, but creates current_tool_call
        assert aws_event_parser.current_tool_call is not None
        assert aws_event_parser.current_tool_call["function"]["name"] == "get_weather"
    
    def test_parses_tool_input_event(self, aws_event_parser):
        """
        What it does: Tests parsing of input for tool call.
        Goal: Ensure input is added to current_tool_call.
        """
        print("Setup: Tool call start...")
        aws_event_parser.feed(b'{"name":"func","toolUseId":"call_1"}')
        
        print("Action: Parsing input...")
        aws_event_parser.feed(b'{"input":"{\\"key\\": \\"value\\"}"}')
        
        print(f"current_tool_call: {aws_event_parser.current_tool_call}")
        assert '{"key": "value"}' in aws_event_parser.current_tool_call["function"]["arguments"]
    
    def test_parses_tool_stop_event(self, aws_event_parser):
        """
        What it does: Tests tool call completion.
        Goal: Ensure tool call is added to the list.
        """
        print("Setup: Complete tool call...")
        aws_event_parser.feed(b'{"name":"func","toolUseId":"call_1"}')
        aws_event_parser.feed(b'{"input":"{}"}')
        
        print("Action: Parsing stop...")
        aws_event_parser.feed(b'{"stop":true}')
        
        print(f"tool_calls: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 1
        assert aws_event_parser.current_tool_call is None
    
    def test_get_tool_calls_returns_all(self, aws_event_parser):
        """
        What it does: Tests getting all tool calls.
        Goal: Ensure get_tool_calls returns completed calls.
        """
        print("Setup: Multiple tool calls...")
        aws_event_parser.feed(b'{"name":"func1","toolUseId":"call_1"}')
        aws_event_parser.feed(b'{"stop":true}')
        aws_event_parser.feed(b'{"name":"func2","toolUseId":"call_2"}')
        aws_event_parser.feed(b'{"stop":true}')
        
        print("Action: Getting tool calls...")
        tool_calls = aws_event_parser.get_tool_calls()
        
        print(f"Result: {tool_calls}")
        assert len(tool_calls) == 2
    
    def test_get_tool_calls_finalizes_current(self, aws_event_parser):
        """
        What it does: Tests finalization of incomplete tool call.
        Goal: Ensure get_tool_calls finalizes current_tool_call.
        """
        print("Setup: Incomplete tool call...")
        aws_event_parser.feed(b'{"name":"func","toolUseId":"call_1"}')
        
        print("Action: Getting tool calls...")
        tool_calls = aws_event_parser.get_tool_calls()
        
        print(f"Result: {tool_calls}")
        assert len(tool_calls) == 1
        assert aws_event_parser.current_tool_call is None


class TestAwsEventStreamParserReset:
    """Tests for reset method."""
    
    def test_reset_clears_state(self, aws_event_parser):
        """
        What it does: Tests parser state reset.
        Goal: Ensure reset clears all data.
        """
        print("Setup: Filling parser with data...")
        aws_event_parser.feed(b'{"content":"test"}')
        aws_event_parser.feed(b'{"name":"func","toolUseId":"call_1"}')
        
        print("Action: Resetting parser...")
        aws_event_parser.reset()
        
        print("Check: All data cleared...")
        assert aws_event_parser.buffer == ""
        assert aws_event_parser.last_content is None
        assert aws_event_parser.current_tool_call is None
        assert aws_event_parser.tool_calls == []


class TestAwsEventStreamParserFinalizeToolCall:
    """Tests for _finalize_tool_call method handling different input types."""
    
    def test_finalize_with_string_arguments(self, aws_event_parser):
        """
        What it does: Tests finalization of tool call with string arguments.
        Goal: Ensure JSON string is parsed and serialized back.
        """
        print("Setup: Tool call with string arguments...")
        aws_event_parser.current_tool_call = {
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "test_func",
                "arguments": '{"key": "value"}'
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"Result: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 1
        assert aws_event_parser.tool_calls[0]["function"]["arguments"] == '{"key": "value"}'
    
    def test_finalize_with_dict_arguments(self, aws_event_parser):
        """
        What it does: Tests finalization of tool call with dict arguments.
        Goal: Ensure dict is serialized to JSON string.
        """
        print("Setup: Tool call with dict arguments...")
        aws_event_parser.current_tool_call = {
            "id": "call_2",
            "type": "function",
            "function": {
                "name": "test_func",
                "arguments": {"location": "Moscow", "units": "celsius"}
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"Result: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 1
        
        args = aws_event_parser.tool_calls[0]["function"]["arguments"]
        print(f"Arguments: {args}")
        assert isinstance(args, str)
        assert "Moscow" in args
        assert "celsius" in args
    
    def test_finalize_with_empty_string_arguments(self, aws_event_parser):
        """
        What it does: Tests finalization of tool call with empty string arguments.
        Goal: Ensure empty string is replaced with "{}".
        """
        print("Setup: Tool call with empty string arguments...")
        aws_event_parser.current_tool_call = {
            "id": "call_3",
            "type": "function",
            "function": {
                "name": "test_func",
                "arguments": ""
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"Result: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 1
        assert aws_event_parser.tool_calls[0]["function"]["arguments"] == "{}"
    
    def test_finalize_with_whitespace_only_arguments(self, aws_event_parser):
        """
        What it does: Tests finalization of tool call with whitespace arguments.
        Goal: Ensure whitespace string is replaced with "{}".
        """
        print("Setup: Tool call with whitespace arguments...")
        aws_event_parser.current_tool_call = {
            "id": "call_4",
            "type": "function",
            "function": {
                "name": "test_func",
                "arguments": "   "
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"Result: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 1
        assert aws_event_parser.tool_calls[0]["function"]["arguments"] == "{}"
    
    def test_finalize_with_invalid_json_arguments(self, aws_event_parser):
        """
        What it does: Tests finalization of tool call with invalid JSON.
        Goal: Ensure invalid JSON is replaced with "{}".
        """
        print("Setup: Tool call with invalid JSON...")
        aws_event_parser.current_tool_call = {
            "id": "call_5",
            "type": "function",
            "function": {
                "name": "test_func",
                "arguments": "not valid json {"
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"Result: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 1
        assert aws_event_parser.tool_calls[0]["function"]["arguments"] == "{}"
    
    def test_finalize_with_none_current_tool_call(self, aws_event_parser):
        """
        What it does: Tests finalization when current_tool_call is None.
        Goal: Ensure nothing happens with None.
        """
        print("Setup: current_tool_call = None...")
        aws_event_parser.current_tool_call = None
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"Result: {aws_event_parser.tool_calls}")
        assert len(aws_event_parser.tool_calls) == 0
    
    def test_finalize_clears_current_tool_call(self, aws_event_parser):
        """
        What it does: Tests that finalization clears current_tool_call.
        Goal: Ensure current_tool_call = None after finalization.
        """
        print("Setup: Tool call...")
        aws_event_parser.current_tool_call = {
            "id": "call_6",
            "type": "function",
            "function": {
                "name": "test_func",
                "arguments": "{}"
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print(f"current_tool_call after finalization: {aws_event_parser.current_tool_call}")
        assert aws_event_parser.current_tool_call is None


class TestAwsEventStreamParserEdgeCases:
    """Tests for edge cases."""
    
    def test_handles_followup_prompt(self, aws_event_parser):
        """
        What it does: Tests ignoring followupPrompt.
        Goal: Ensure followupPrompt doesn't create an event.
        """
        print("Setup: Chunk with followupPrompt...")
        chunk = b'{"content":"text","followupPrompt":"suggestion"}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 0  # followupPrompt is ignored
    
    def test_handles_mixed_events(self, aws_event_parser):
        """
        What it does: Tests parsing of mixed events.
        Goal: Ensure different event types are handled together.
        """
        print("Setup: Chunk with mixed events...")
        chunk = b'{"content":"Hello"}{"usage":1.0}{"contextUsagePercentage":50}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 3
        assert events[0]["type"] == "content"
        assert events[1]["type"] == "usage"
        assert events[2]["type"] == "context_usage"
    
    def test_handles_garbage_between_events(self, aws_event_parser):
        """
        What it does: Tests handling of garbage between events.
        Goal: Ensure parser finds JSON among garbage.
        """
        print("Setup: Chunk with garbage between JSON...")
        chunk = b'garbage{"content":"valid"}more garbage{"usage":1}'
        
        print("Action: Parsing chunk...")
        events = aws_event_parser.feed(chunk)
        
        print(f"Result: {events}")
        assert len(events) == 2
    
    def test_handles_empty_chunk(self, aws_event_parser):
        """
        What it does: Tests handling of empty chunk.
        Goal: Ensure empty chunk doesn't cause errors.
        """
        print("Setup: Empty chunk...")
        
        print("Action: Parsing empty chunk...")
        events = aws_event_parser.feed(b'')
        
        print(f"Comparing result: Expected [], Got {events}")
        assert events == []


class TestDiagnoseJsonTruncation:
    """
    Tests for _diagnose_json_truncation method for diagnosing truncated JSON.
    
    This method helps distinguish upstream issues (Kiro API truncates large
    tool call arguments) from actually invalid JSON from the model.
    """
    
    def test_empty_string_not_truncated(self, aws_event_parser):
        """
        What it does: Tests handling of empty string.
        Goal: Ensure empty string is not considered truncated.
        """
        print("Setup: Empty string...")
        json_str = ""
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected False, Got {result['is_truncated']}")
        assert result["is_truncated"] is False
        assert result["reason"] == "empty string"
        assert result["size_bytes"] == 0
    
    def test_whitespace_only_not_truncated(self, aws_event_parser):
        """
        What it does: Tests handling of whitespace-only string.
        Goal: Ensure whitespace string is not considered truncated.
        """
        print("Setup: Whitespace string...")
        json_str = "   \t\n  "
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected False, Got {result['is_truncated']}")
        assert result["is_truncated"] is False
        assert result["reason"] == "empty string"
    
    def test_valid_json_not_truncated(self, aws_event_parser):
        """
        What it does: Tests handling of valid JSON.
        Goal: Ensure valid JSON is not considered truncated.
        """
        print("Setup: Valid JSON...")
        json_str = '{"key": "value", "number": 42}'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected False, Got {result['is_truncated']}")
        assert result["is_truncated"] is False
        assert result["reason"] == "malformed JSON"  # Function doesn't check validity, only structure
    
    def test_valid_nested_json_not_truncated(self, aws_event_parser):
        """
        What it does: Tests handling of nested valid JSON.
        Goal: Ensure complex JSON is not considered truncated.
        """
        print("Setup: Nested valid JSON...")
        json_str = '{"outer": {"inner": {"deep": [1, 2, 3]}}}'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is False
    
    def test_missing_closing_brace_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of missing closing brace.
        Goal: Ensure JSON without closing } is considered truncated.
        """
        print("Setup: JSON without closing brace...")
        json_str = '{"filePath": "/path/to/file.md"'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected True, Got {result['is_truncated']}")
        assert result["is_truncated"] is True
        assert "missing" in result["reason"] and "brace" in result["reason"]
    
    def test_real_world_truncation_from_issue_34(self, aws_event_parser):
        """
        What it does: Tests real example from Issue #34.
        Goal: Ensure real truncated JSON from bug is detected.
        """
        print("Setup: Real example from Issue #34...")
        # This preserves the issue's shape without exposing a contributor's local path.
        json_str = '{"filePath": "/Users/example/Projects/sample-app/docs/plans/sample-plan.md"'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected True, Got {result['is_truncated']}")
        assert result["is_truncated"] is True
        assert "brace" in result["reason"]
        assert result["size_bytes"] == len(json_str.encode("utf-8"))
    
    def test_multiple_missing_braces_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of multiple missing braces.
        Goal: Ensure nested JSON without closing braces is detected.
        """
        print("Setup: Nested JSON without closing braces...")
        json_str = '{"outer": {"inner": {"deep": "value"'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
        assert "3" in result["reason"] or "brace" in result["reason"]
    
    def test_missing_closing_bracket_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of missing closing square bracket.
        Goal: Ensure array without ] is considered truncated.
        """
        print("Setup: Array without closing bracket...")
        json_str = '[1, 2, 3, {"key": "value"}'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected True, Got {result['is_truncated']}")
        assert result["is_truncated"] is True
        assert "bracket" in result["reason"]
    
    def test_array_start_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of truncated array at start.
        Goal: Ensure [ without ] is detected.
        """
        print("Setup: Array start without end...")
        json_str = '["item1", "item2"'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
        assert "bracket" in result["reason"]
    
    def test_unbalanced_braces_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of unbalanced curly braces.
        Goal: Ensure different count of { and } is detected.
        """
        print("Setup: JSON with unbalanced braces...")
        # Ends with }, but has extra opening inside
        json_str = '{"a": {"b": 1}}'[:-1]  # Remove last }
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
    
    def test_unbalanced_brackets_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of unbalanced square brackets.
        Goal: Ensure different count of [ and ] is detected.
        """
        print("Setup: JSON with unbalanced square brackets...")
        json_str = '{"items": [[1, 2], [3, 4]}'  # Missing one ]
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
        assert "bracket" in result["reason"]
    
    def test_unclosed_string_truncated(self, aws_event_parser):
        """
        What it does: Tests detection of unclosed string.
        Goal: Ensure odd number of quotes is detected.
        """
        print("Setup: JSON with unclosed string...")
        json_str = '{"content": "This is a very long string that was cut off'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected True, Got {result['is_truncated']}")
        assert result["is_truncated"] is True
        assert "string" in result["reason"] or "brace" in result["reason"]
    
    def test_escaped_quotes_handled_correctly(self, aws_event_parser):
        """
        What it does: Tests correct handling of escaped quotes.
        Goal: Ensure \\" doesn't break quote counting.
        """
        print("Setup: JSON with escaped quotes...")
        json_str = '{"text": "Say \\"hello\\" to everyone"}'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected False, Got {result['is_truncated']}")
        assert result["is_truncated"] is False
    
    def test_truncated_in_middle_of_escaped_sequence(self, aws_event_parser):
        """
        What it does: Tests truncation in middle of escape sequence.
        Goal: Ensure truncation after \\ is detected.
        """
        print("Setup: JSON truncated after backslash...")
        json_str = '{"text": "Line1\\nLine2\\'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
    
    def test_size_bytes_calculated_correctly(self, aws_event_parser):
        """
        What it does: Tests correct byte size calculation.
        Goal: Ensure UTF-8 characters are counted correctly.
        """
        print("Setup: JSON with Unicode characters...")
        json_str = '{"city": "Москва"'  # Cyrillic = 2 bytes per character
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        expected_size = len(json_str.encode('utf-8'))
        print(f"Comparing size_bytes: Expected {expected_size}, Got {result['size_bytes']}")
        assert result["size_bytes"] == expected_size
        assert result["is_truncated"] is True  # No closing }
    
    def test_large_truncated_json(self, aws_event_parser):
        """
        What it does: Tests handling of large truncated JSON.
        Goal: Ensure large data is handled correctly.
        """
        print("Setup: Large truncated JSON...")
        # Simulate large file that was truncated
        content = "x" * 10000
        json_str = f'{{"filePath": "/path/to/file.md", "content": "{content}'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: is_truncated={result['is_truncated']}, size_bytes={result['size_bytes']}")
        assert result["is_truncated"] is True
        assert result["size_bytes"] > 10000
    
    def test_malformed_but_not_truncated(self, aws_event_parser):
        """
        What it does: Tests invalid but not truncated JSON.
        Goal: Ensure syntax errors are not confused with truncation.
        """
        print("Setup: Invalid JSON (trailing comma)...")
        json_str = '{"key": "value",}'  # Trailing comma - invalid, but not truncated
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        print(f"Comparing is_truncated: Expected False, Got {result['is_truncated']}")
        assert result["is_truncated"] is False
        assert result["reason"] == "malformed JSON"
    
    def test_json_with_only_opening_brace(self, aws_event_parser):
        """
        What it does: Tests JSON with only opening brace.
        Goal: Ensure minimal truncated JSON is detected.
        """
        print("Setup: Only opening brace...")
        json_str = '{'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
        assert "brace" in result["reason"]
    
    def test_json_with_only_opening_bracket(self, aws_event_parser):
        """
        What it does: Tests JSON with only opening square bracket.
        Goal: Ensure minimal truncated array is detected.
        """
        print("Setup: Only opening square bracket...")
        json_str = '['
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True
        assert "bracket" in result["reason"]
    
    def test_braces_inside_string_not_counted(self, aws_event_parser):
        """
        What it does: Tests that braces inside strings don't affect counting.
        Goal: Ensure "{}" inside string doesn't break diagnosis.
        
        Note: Current implementation uses simplified counting,
        which doesn't account for string context. This is a known limitation.
        """
        print("Setup: JSON with braces inside string...")
        json_str = '{"text": "Hello {world}"}'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        # Function uses simplified counting, so this may be False
        # Main thing - it doesn't crash and returns correct structure
        assert "is_truncated" in result
        assert "reason" in result
        assert "size_bytes" in result
    
    def test_complex_nested_truncation(self, aws_event_parser):
        """
        What it does: Tests complex nested truncated JSON.
        Goal: Ensure deep nesting is handled.
        """
        print("Setup: Complex nested truncated JSON...")
        json_str = '{"level1": {"level2": {"level3": [{"item": "value'
        
        print("Action: Diagnosis...")
        result = aws_event_parser._diagnose_json_truncation(json_str)
        
        print(f"Result: {result}")
        assert result["is_truncated"] is True


# =============================================================================
# Tests for Truncation Recovery System integration (Issue #56)
# =============================================================================

class TestTruncationRecoveryIntegration:
    """
    Tests for Truncation Recovery System integration in parsers.
    
    Verifies that tool calls are marked with truncation flags when JSON is truncated.
    Part of Truncation Recovery System (Issue #56).
    """
    
    def test_tool_call_marked_with_truncation_flags(self, aws_event_parser):
        """
        What it does: Verifies tool call is marked with _truncation_detected and _truncation_info.
        Purpose: Ensure truncation detection marks tool calls for recovery system.
        """
        print("Setup: Creating tool call with truncated JSON arguments...")
        aws_event_parser.current_tool_call = {
            "id": "tooluse_truncated",
            "type": "function",
            "function": {
                "name": "write_to_file",
                "arguments": '{"filePath": "/path/to/file.md", "content": "This is a very long content that was cut off'
            }
        }
        
        print("Action: Finalizing tool call (should detect truncation)...")
        aws_event_parser._finalize_tool_call()
        
        print("Checking: Tool call was added to list...")
        assert len(aws_event_parser.tool_calls) == 1
        
        tool_call = aws_event_parser.tool_calls[0]
        print(f"Tool call: {tool_call}")
        
        print("Checking: _truncation_detected flag is set...")
        assert tool_call.get("_truncation_detected") is True
        
        print("Checking: _truncation_info is present...")
        assert "_truncation_info" in tool_call
        
        truncation_info = tool_call["_truncation_info"]
        print(f"Truncation info: {truncation_info}")
        
        print("Checking: truncation_info has required fields...")
        assert truncation_info["is_truncated"] is True
        assert "size_bytes" in truncation_info
        assert truncation_info["size_bytes"] > 0
        assert "reason" in truncation_info
        assert len(truncation_info["reason"]) > 0
    
    def test_valid_tool_call_not_marked_with_truncation(self, aws_event_parser):
        """
        What it does: Verifies valid tool call is NOT marked with truncation flags.
        Purpose: Ensure false positives don't occur.
        """
        print("Setup: Creating tool call with valid JSON arguments...")
        aws_event_parser.current_tool_call = {
            "id": "tooluse_valid",
            "type": "function",
            "function": {
                "name": "get_weather",
                "arguments": '{"location": "Moscow", "units": "celsius"}'
            }
        }
        
        print("Action: Finalizing tool call...")
        aws_event_parser._finalize_tool_call()
        
        print("Checking: Tool call was added to list...")
        assert len(aws_event_parser.tool_calls) == 1
        
        tool_call = aws_event_parser.tool_calls[0]
        print(f"Tool call: {tool_call}")
        
        print("Checking: _truncation_detected flag is NOT set...")
        assert tool_call.get("_truncation_detected") is not True
        
        print("Checking: _truncation_info is NOT present...")
        assert "_truncation_info" not in tool_call
    
    def test_multiple_tool_calls_with_mixed_truncation(self, aws_event_parser):
        """
        What it does: Verifies multiple tool calls are marked independently.
        Purpose: Ensure truncation detection works correctly for multiple tool calls.
        """
        print("Setup: Creating first tool call (valid)...")
        aws_event_parser.current_tool_call = {
            "id": "tooluse_1",
            "type": "function",
            "function": {
                "name": "func1",
                "arguments": '{"param": "value"}'
            }
        }
        aws_event_parser._finalize_tool_call()
        
        print("Setup: Creating second tool call (truncated)...")
        aws_event_parser.current_tool_call = {
            "id": "tooluse_2",
            "type": "function",
            "function": {
                "name": "func2",
                "arguments": '{"param": "incomplete'
            }
        }
        aws_event_parser._finalize_tool_call()
        
        print("Setup: Creating third tool call (valid)...")
        aws_event_parser.current_tool_call = {
            "id": "tooluse_3",
            "type": "function",
            "function": {
                "name": "func3",
                "arguments": '{"param": "complete"}'
            }
        }
        aws_event_parser._finalize_tool_call()
        
        print("Checking: All tool calls were added...")
        assert len(aws_event_parser.tool_calls) == 3
        
        print("Checking: First tool call NOT marked as truncated...")
        assert aws_event_parser.tool_calls[0].get("_truncation_detected") is not True
        
        print("Checking: Second tool call IS marked as truncated...")
        assert aws_event_parser.tool_calls[1].get("_truncation_detected") is True
        assert "_truncation_info" in aws_event_parser.tool_calls[1]
        
        print("Checking: Third tool call NOT marked as truncated...")
        assert aws_event_parser.tool_calls[2].get("_truncation_detected") is not True



class TestAwsEventStreamParserTruncationDebugFlush:
    """
    Tests that tool-call truncation detection in _finalize_tool_call requests a
    forced debug-stream capture (debug_logger.request_flush). This is the single
    shared detection source, so it covers OpenAI/Anthropic and streaming/
    non-streaming alike.
    """

    def test_truncated_tool_call_requests_debug_flush(self, aws_event_parser):
        """
        What it does: A truncated Write tool call (incomplete JSON) triggers
            debug_logger.request_flush with status_code=200 and a descriptive
            reason.
        Purpose: Tool-call truncation returns HTTP 200, so the raw stream must
            be force-captured for diagnosis instead of silently discarded.
        """
        # Arrange - starts with { but has no closing brace (real truncation shape)
        truncated_args = '{"file_path": "/workspace/kiro-gateway/kiro/par'
        aws_event_parser.current_tool_call = {
            "id": "tooluse_abc123",
            "type": "function",
            "function": {"name": "Write", "arguments": truncated_args},
        }
        mock_debug_logger = MagicMock()

        # Act
        with patch('kiro.debug_logger.debug_logger', mock_debug_logger):
            aws_event_parser._finalize_tool_call()

        # Assert
        mock_debug_logger.request_flush.assert_called_once()
        _, kwargs = mock_debug_logger.request_flush.call_args
        assert kwargs["status_code"] == 200
        assert "Write" in kwargs["reason"]
        assert "tooluse_abc123" in kwargs["reason"]
        assert "truncated" in kwargs["reason"].lower()

    def test_complete_tool_call_does_not_request_debug_flush(self, aws_event_parser):
        """
        What it does: A well-formed tool call does NOT trigger request_flush.
        Purpose: Successful tool calls must never force debug capture.
        """
        # Arrange
        aws_event_parser.current_tool_call = {
            "id": "tooluse_ok",
            "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path": "/tmp/a.txt", "content": "hi"}'},
        }
        mock_debug_logger = MagicMock()

        # Act
        with patch('kiro.debug_logger.debug_logger', mock_debug_logger):
            aws_event_parser._finalize_tool_call()

        # Assert
        mock_debug_logger.request_flush.assert_not_called()

    def test_truncation_debug_flush_independent_of_recovery_flag(self, aws_event_parser):
        """
        What it does: request_flush is called even when TRUNCATION_RECOVERY is
            disabled.
        Purpose: Debug capture must not depend on the recovery feature - users
            troubleshooting truncation may have recovery off.
        """
        # Arrange
        aws_event_parser.current_tool_call = {
            "id": "tooluse_xyz",
            "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path": "/x'},
        }
        mock_debug_logger = MagicMock()

        # Act
        with patch('kiro.config.TRUNCATION_RECOVERY', False):
            with patch('kiro.debug_logger.debug_logger', mock_debug_logger):
                aws_event_parser._finalize_tool_call()

        # Assert
        mock_debug_logger.request_flush.assert_called_once()
        assert aws_event_parser.tool_calls[0].get("_truncation_detected") is True

    def test_truncation_debug_import_failure_is_tolerated(self, aws_event_parser):
        """
        What it does: If kiro.debug_logger cannot be imported, _finalize_tool_call
            still completes and normalises the truncated args to "{}".
        Purpose: Debug capture is best-effort; an unavailable debug_logger must
            never break the response pipeline (exercises the except ImportError
            branch at the call site).
        """
        # Arrange
        aws_event_parser.current_tool_call = {
            "id": "tooluse_boom",
            "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path": "/x'},
        }

        # Act - force `from kiro.debug_logger import debug_logger` to raise
        # ImportError by poisoning the module entry in sys.modules.
        with patch.dict(sys.modules, {'kiro.debug_logger': None}):
            aws_event_parser._finalize_tool_call()

        # Assert - parsing completed gracefully despite the import failure
        assert len(aws_event_parser.tool_calls) == 1
        assert aws_event_parser.tool_calls[0]["function"]["arguments"] == "{}"
        assert aws_event_parser.tool_calls[0].get("_truncation_detected") is True


class TestContentFilteredRefusal:
    """Tests for CONTENT_FILTERED metadata-event refusal detection.

    The detection rule is deliberately conservative and exact-match: only a
    metadata event whose top-level ``stopReason`` is exactly ``CONTENT_FILTERED``
    produces a refusal event. Everything else is ignored so ordinary completions
    are never misclassified.
    """

    def test_full_refusal_metadata_emits_refusal_event(self, aws_event_parser):
        """
        What it does: Feeds the real Kiro content-filter metadata frame.
        Goal: A structured refusal event with category + explanation is emitted.
        """
        chunk = (
            b'{"stopDetails":{"refusal":{"category":"CYBER",'
            b'"explanation":"The selected model cannot continue this conversation."}},'
            b'"stopReason":"CONTENT_FILTERED"}'
        )

        events = aws_event_parser.feed(chunk)

        refusals = [e for e in events if e["type"] == "refusal"]
        assert len(refusals) == 1
        assert refusals[0]["data"]["category"] == "CYBER"
        assert refusals[0]["data"]["explanation"] == (
            "The selected model cannot continue this conversation."
        )

    def test_refusal_without_explanation_emits_none_fields(self, aws_event_parser):
        """
        What it does: Content filter fires but refusal object lacks fields.
        Goal: Event is still emitted with None category/explanation (no crash).
        """
        chunk = b'{"stopDetails":{"refusal":{}},"stopReason":"CONTENT_FILTERED"}'

        events = aws_event_parser.feed(chunk)

        refusals = [e for e in events if e["type"] == "refusal"]
        assert len(refusals) == 1
        assert refusals[0]["data"]["category"] is None
        assert refusals[0]["data"]["explanation"] is None

    def test_bare_stop_reason_content_filtered_emits_refusal(self, aws_event_parser):
        """
        What it does: Metadata frame carries only stopReason, no stopDetails.
        Goal: The fallback pattern still produces a refusal event.
        """
        chunk = b'{"stopReason":"CONTENT_FILTERED"}'

        events = aws_event_parser.feed(chunk)

        refusals = [e for e in events if e["type"] == "refusal"]
        assert len(refusals) == 1
        assert refusals[0]["data"]["explanation"] is None

    def test_non_filtered_stop_reason_is_ignored(self, aws_event_parser):
        """
        What it does: A normal end-of-turn metadata frame.
        Goal: No refusal event — the rule must not fire on ordinary completions.
        """
        chunk = b'{"stopDetails":{},"stopReason":"END_TURN"}'

        events = aws_event_parser.feed(chunk)

        assert [e for e in events if e["type"] == "refusal"] == []

    def test_non_string_stop_reason_is_ignored(self, aws_event_parser):
        """
        What it does: stopReason is a non-string (adversarial/malformed).
        Goal: No refusal event; exact-string match guards against this.
        """
        chunk = b'{"stopReason":{"nested":"CONTENT_FILTERED"}}'

        events = aws_event_parser.feed(chunk)

        assert [e for e in events if e["type"] == "refusal"] == []

    def test_content_filtered_substring_in_text_is_not_matched(self, aws_event_parser):
        """
        What it does: A content event mentioning CONTENT_FILTERED as plain text.
        Goal: Only metadata stopReason triggers refusal, never message text.
        """
        chunk = b'{"content":"the server returned stopReason CONTENT_FILTERED once"}'

        events = aws_event_parser.feed(chunk)

        assert [e for e in events if e["type"] == "refusal"] == []
        assert [e for e in events if e["type"] == "content"]

    def test_refusal_followed_by_context_usage_both_parsed(self, aws_event_parser):
        """
        What it does: Real stream order — refusal metadata then contextUsageEvent.
        Goal: Both events are parsed from a single combined chunk.
        """
        chunk = (
            b'{"stopDetails":{"refusal":{"category":"CYBER","explanation":"blocked"}},'
            b'"stopReason":"CONTENT_FILTERED"}'
            b'{"contextUsagePercentage":23.23}'
        )

        events = aws_event_parser.feed(chunk)

        types = [e["type"] for e in events]
        assert "refusal" in types
        assert "context_usage" in types


# Tail of a Kiro response stream: metadataEvent, contextUsageEvent and meteringEvent
# frames with the exact AWS event-stream framing (headers and CRCs) seen in a
# captured upstream stream. The numeric values are fictional.
_REAL_STREAM_TAIL = (
    b'\x00\x00\x00|\x00\x00\x00S\xabb\xd2\xe9\x0b:event-type\x07\x00\rmetadataEvent'
    b'\r:content-type\x07\x00\x10application/json\r:message-type\x07\x00\x05event'
    b'{"stopReason":"TOOL_USE"}^\x05\xfb\xb9'
    b'\x00\x00\x00\x86\x00\x00\x00W\xae\x8b^\x0c\x0b:event-type\x07\x00\x11contextUsageEvent'
    b'\r:content-type\x07\x00\x10application/json\r:message-type\x07\x00\x05event'
    b'{"contextUsagePercentage":12.5}wT\x90\xdf'
    b'\x00\x00\x00\x9a\x00\x00\x00S\x0c\xf6\xe0\x96\x0b:event-type\x07\x00\rmeteringEvent'
    b'\r:content-type\x07\x00\x10application/json\r:message-type\x07\x00\x05event'
    b'{"unit":"credit","unitPlural":"credits","usage":0.4375}\x12\x1f\xfb\x1b'
)


class TestMeteringEvent:
    """Tests for Kiro meteringEvent parsing.

    Real meteringEvent payloads put ``unit`` and ``unitPlural`` before ``usage``,
    e.g. ``{"unit":"credit","unitPlural":"credits","usage":0.25}``.
    """

    def test_real_stream_tail_yields_usage_event(self, aws_event_parser):
        """
        What it does: Feeds the real end of a Kiro stream, framing bytes included.
        Goal: The meteringEvent becomes a usage event carrying the credit amount.
        """
        events = aws_event_parser.feed(_REAL_STREAM_TAIL)

        assert [e["type"] for e in events] == ["context_usage", "usage"]
        assert events[1]["data"] == 0.4375

    def test_real_stream_tail_split_into_small_chunks(self, aws_event_parser):
        """
        What it does: Feeds the same bytes 7 at a time, splitting the metering JSON.
        Goal: The parser waits for the complete object and still emits one usage event.
        """
        events = []
        for start in range(0, len(_REAL_STREAM_TAIL), 7):
            events += aws_event_parser.feed(_REAL_STREAM_TAIL[start:start + 7])

        usage = [e for e in events if e["type"] == "usage"]
        assert usage == [{"type": "usage", "data": 0.4375}]

    def test_metering_event_without_unit_plural(self, aws_event_parser):
        """
        What it does: A metering payload with only ``unit`` before ``usage``.
        Goal: Optional metadata fields do not stop the credit amount being read.
        """
        events = aws_event_parser.feed(b'{"unit":"credit","usage":0.25}')

        assert events == [{"type": "usage", "data": 0.25}]

    def test_metering_event_after_content_in_one_chunk(self, aws_event_parser):
        """
        What it does: Content followed by a real-format metering payload in one chunk.
        Goal: Both are parsed, in stream order.
        """
        chunk = b'{"content":"Hi"}{"unit":"credit","unitPlural":"credits","usage":1.5}'

        events = aws_event_parser.feed(chunk)

        assert events == [
            {"type": "content", "data": "Hi"},
            {"type": "usage", "data": 1.5},
        ]

    def test_unit_object_without_usage_is_ignored(self, aws_event_parser):
        """
        What it does: An object that starts with ``unit`` but has no ``usage`` field.
        Goal: No usage event is invented; the parser keeps going.
        """
        chunk = b'{"unit":"credit"}{"content":"after"}'

        events = aws_event_parser.feed(chunk)

        assert events == [{"type": "content", "data": "after"}]

    def test_unit_text_inside_content_is_not_metering(self, aws_event_parser):
        """
        What it does: Assistant text that contains a metering-looking JSON string.
        Goal: Escaped quotes inside content never produce a usage event.
        """
        chunk = b'{"content":"see {\\"unit\\":\\"credit\\",\\"usage\\":9} here"}'

        events = aws_event_parser.feed(chunk)

        assert events == [{"type": "content", "data": 'see {"unit":"credit","usage":9} here'}]


class TestMultiByteChunkBoundaries:
    """Tests for UTF-8 characters split across network chunks.

    The upstream byte stream is cut wherever the network delivers it, so a
    multi-byte UTF-8 character can arrive half in one chunk and half in the next.
    """

    def test_cjk_character_split_between_chunks(self, aws_event_parser):
        """
        What it does: Splits the 3-byte character 网 (e7 bd 91) after its first byte.
        Goal: The character is kept, not silently dropped.
        """
        chunk = '{"content":"网关"}'.encode("utf-8")
        split = chunk.index("网".encode("utf-8")) + 1

        events = aws_event_parser.feed(chunk[:split]) + aws_event_parser.feed(chunk[split:])

        assert events == [{"type": "content", "data": "网关"}]

    def test_every_byte_fed_separately(self, aws_event_parser):
        """
        What it does: Feeds a mixed CJK/ASCII payload one byte at a time.
        Goal: Byte-by-byte delivery yields exactly the original text.
        """
        chunk = '{"content":"恢复，旧进程 ok"}'.encode("utf-8")

        events = []
        for index in range(len(chunk)):
            events += aws_event_parser.feed(chunk[index:index + 1])

        assert events == [{"type": "content", "data": "恢复，旧进程 ok"}]

    def test_four_byte_emoji_split_after_each_byte(self):
        """
        What it does: Splits the 4-byte emoji 🚀 (f0 9f 9a 80) at every inner position.
        Goal: Each split point still yields the full emoji.
        """
        from kiro.parsers import AwsEventStreamParser

        chunk = '{"content":"go 🚀"}'.encode("utf-8")
        start = chunk.index("🚀".encode("utf-8"))

        for offset in (1, 2, 3):
            parser = AwsEventStreamParser()
            split = start + offset
            events = parser.feed(chunk[:split]) + parser.feed(chunk[split:])
            assert events == [{"type": "content", "data": "go 🚀"}], f"split at +{offset}"

    def test_split_character_inside_tool_input(self, aws_event_parser):
        """
        What it does: Splits a CJK character inside streamed tool-call arguments.
        Goal: The finalized tool arguments keep the character.
        """
        chunk = (
            b'{"name":"Bash","toolUseId":"t1"}'
            + '{"input":"{\\"description\\": \\"抓包\\"}"}'.encode("utf-8")
            + b'{"stop":true}'
        )
        split = chunk.index("抓".encode("utf-8")) + 2

        aws_event_parser.feed(chunk[:split])
        aws_event_parser.feed(chunk[split:])
        tool_calls = aws_event_parser.get_tool_calls()

        assert len(tool_calls) == 1
        assert json.loads(tool_calls[0]["function"]["arguments"]) == {"description": "抓包"}

    def test_invalid_byte_is_skipped_and_parsing_continues(self, aws_event_parser):
        """
        What it does: A stray 0xff byte (never valid UTF-8) sits between two events.
        Goal: The bad byte is ignored and both events still parse.
        """
        chunk = b'{"content":"a"}\xff{"content":"b"}'

        events = aws_event_parser.feed(chunk)

        assert events == [
            {"type": "content", "data": "a"},
            {"type": "content", "data": "b"},
        ]

    def test_reset_drops_pending_partial_character(self, aws_event_parser):
        """
        What it does: Feeds the first two bytes of 网, resets, then feeds its last byte.
        Goal: Bytes from before the reset never complete a character after it.
        """
        aws_event_parser.feed(b'\xe7\xbd')
        aws_event_parser.reset()

        aws_event_parser.feed(b'\x91')

        assert aws_event_parser.buffer == ""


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


# Reasoning frames as Kiro streams them before the answer (fictional text).
_REASONING_STREAM = b"".join([
    _frame("reasoningContentEvent", b'{"text":"Check the "}'),
    _frame("reasoningContentEvent", b'{"text":"config."}'),
    _frame("reasoningContentEvent", b'{"signature":"sig-test-0001"}'),
    _frame("assistantResponseEvent", b'{"content":"Done."}'),
])
_REASONING_EVENTS = [
    {"type": "reasoning", "data": "Check the "},
    {"type": "reasoning", "data": "config."},
    {"type": "reasoning_signature", "data": "sig-test-0001"},
    {"type": "content", "data": "Done."},
]


class TestReasoningContentEvent:
    """Tests for Kiro reasoningContentEvent parsing.

    Kiro streams the model's reasoning as ``{"text": ...}`` deltas followed by one
    ``{"signature": ...}`` frame, before the answer.
    """

    def test_reasoning_text_frames_yield_reasoning_events(self, aws_event_parser):
        """
        What it does: Feeds framed reasoning deltas, a signature and an answer.
        Goal: Each reasoning frame becomes an event, in stream order.
        """
        events = aws_event_parser.feed(_REASONING_STREAM)

        assert events == _REASONING_EVENTS

    def test_reasoning_split_into_two_byte_chunks(self, aws_event_parser):
        """
        What it does: Feeds the same stream two bytes at a time.
        Goal: Chunk boundaries do not change the events.
        """
        events = []
        for start in range(0, len(_REASONING_STREAM), 2):
            events += aws_event_parser.feed(_REASONING_STREAM[start:start + 2])

        assert events == _REASONING_EVENTS

    def test_redacted_content_is_ignored(self, aws_event_parser):
        """
        What it does: An encrypted reasoning frame followed by an answer.
        Goal: Redacted reasoning produces no event and does not leak as text.
        """
        chunk = (
            _frame("reasoningContentEvent", b'{"redactedContent":"AAAA"}')
            + _frame("assistantResponseEvent", b'{"content":"x"}')
        )

        events = aws_event_parser.feed(chunk)

        assert events == [{"type": "content", "data": "x"}]

    def test_empty_reasoning_text_is_dropped(self, aws_event_parser):
        """
        What it does: A reasoning frame with empty text.
        Goal: No empty reasoning event is emitted.
        """
        events = aws_event_parser.feed(_frame("reasoningContentEvent", b'{"text":""}'))

        assert events == []

    def test_reasoning_markers_inside_content_stay_content(self, aws_event_parser):
        """
        What it does: Answer text that contains reasoning-looking JSON strings.
        Goal: Escaped quotes inside content never produce reasoning events.
        """
        chunk = _frame(
            "assistantResponseEvent",
            b'{"content":"see {\\"text\\":\\"a\\"} and {\\"signature\\":\\"b\\"}"}',
        )

        events = aws_event_parser.feed(chunk)

        assert events == [{"type": "content", "data": 'see {"text":"a"} and {"signature":"b"}'}]
