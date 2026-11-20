# -*- coding: utf-8 -*-

"""
Unit tests for converters_anthropic module.

Tests for Anthropic Messages API to Kiro format conversion:
- Content extraction from Anthropic format
- Tool results extraction
- Tool uses extraction
- Message conversion to unified format
- Tool conversion to unified format
- Full Anthropic → Kiro payload conversion
"""

import json
import re
import pytest
from unittest.mock import patch, MagicMock

from kiro.converters_anthropic import (
    convert_anthropic_content_to_text,
    extract_system_prompt,
    extract_tool_results_from_anthropic_content,
    extract_images_from_tool_results,
    extract_tool_uses_from_anthropic_content,
    convert_anthropic_messages,
    convert_anthropic_tools,
    anthropic_to_kiro,
    extract_thinking_config_from_anthropic,
)
from kiro.converters_core import UnifiedMessage, UnifiedTool
from kiro.models_anthropic import (
    AnthropicMessagesRequest,
    AnthropicMessage,
    AnthropicTool,
    TextContentBlock,
    ToolUseContentBlock,
    ToolResultContentBlock,
    SystemContentBlock,
)


# ==================================================================================================
# Tests for convert_anthropic_content_to_text
# ==================================================================================================


class TestConvertAnthropicContentToText:
    """Tests for convert_anthropic_content_to_text function."""

    def test_extracts_from_string(self):
        """
        What it does: Verifies text extraction from a string.
        Purpose: Ensure string is returned as-is.
        """
        print("Setup: Simple string content...")
        content = "Hello, World!"

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(content)

        print(f"Comparing result: Expected 'Hello, World!', Got '{result}'")
        assert result == "Hello, World!"

    def test_extracts_from_list_with_text_blocks(self):
        """
        What it does: Verifies extraction from list of text content blocks.
        Purpose: Ensure Anthropic multimodal format is handled.
        """
        print("Setup: List with text content blocks...")
        content = [
            {"type": "text", "text": "Hello"},
            {"type": "text", "text": " World"},
        ]

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(content)

        print(f"Comparing result: Expected 'Hello World', Got '{result}'")
        assert result == "Hello World"

    def test_extracts_from_pydantic_text_blocks(self):
        """
        What it does: Verifies extraction from Pydantic TextContentBlock objects.
        Purpose: Ensure Pydantic models are handled correctly.
        """
        print("Setup: List with Pydantic TextContentBlock objects...")
        content = [
            TextContentBlock(type="text", text="Part 1"),
            TextContentBlock(type="text", text=" Part 2"),
        ]

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(content)

        print(f"Comparing result: Expected 'Part 1 Part 2', Got '{result}'")
        assert result == "Part 1 Part 2"

    def test_ignores_non_text_blocks(self):
        """
        What it does: Verifies that non-text blocks are ignored.
        Purpose: Ensure tool_use and tool_result blocks don't contribute to text.
        """
        print("Setup: List with mixed content blocks...")
        content = [
            {"type": "text", "text": "Hello"},
            {"type": "tool_use", "id": "call_123", "name": "test", "input": {}},
            {"type": "text", "text": " World"},
        ]

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(content)

        print(f"Comparing result: Expected 'Hello World', Got '{result}'")
        assert result == "Hello World"

    def test_handles_none(self):
        """
        What it does: Verifies None handling.
        Purpose: Ensure None returns empty string.
        """
        print("Setup: None content...")

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(None)

        print(f"Comparing result: Expected '', Got '{result}'")
        assert result == ""

    def test_handles_empty_list(self):
        """
        What it does: Verifies empty list handling.
        Purpose: Ensure empty list returns empty string.
        """
        print("Setup: Empty list...")
        content = []

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(content)

        print(f"Comparing result: Expected '', Got '{result}'")
        assert result == ""

    def test_converts_other_types_to_string(self):
        """
        What it does: Verifies conversion of other types to string.
        Purpose: Ensure numbers and other types are converted.
        """
        print("Setup: Number content...")
        content = 42

        print("Action: Extracting text...")
        result = convert_anthropic_content_to_text(content)

        print(f"Comparing result: Expected '42', Got '{result}'")
        assert result == "42"


# ==================================================================================================
# Tests for extract_system_prompt
# ==================================================================================================


class TestExtractSystemPrompt:
    """Tests for extract_system_prompt function (Support System commit)."""

    def test_extracts_from_string(self):
        """
        What it does: Verifies extraction from simple string.
        Purpose: Ensure string system prompt is returned as-is.
        """
        print("Setup: Simple string system prompt...")
        system = "You are a helpful assistant."

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(
            f"Comparing result: Expected 'You are a helpful assistant.', Got '{result}'"
        )
        assert result == "You are a helpful assistant."

    def test_extracts_from_list_with_text_blocks(self):
        """
        What it does: Verifies extraction from list of content blocks.
        Purpose: Ensure Anthropic prompt caching format is handled.
        """
        print("Setup: List with text content blocks (prompt caching format)...")
        system = [
            {"type": "text", "text": "You are helpful."},
            {"type": "text", "text": "Be concise."},
        ]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(
            f"Comparing result: Expected 'You are helpful.\\nBe concise.', Got '{result}'"
        )
        assert result == "You are helpful.\nBe concise."

    def test_extracts_from_list_with_cache_control(self):
        """
        What it does: Verifies extraction ignores cache_control field.
        Purpose: Ensure cache_control is stripped (not supported by Kiro).
        """
        print("Setup: List with cache_control (prompt caching format)...")
        system = [
            {
                "type": "text",
                "text": "You are a helpful assistant.",
                "cache_control": {"type": "ephemeral"},
            }
        ]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(
            f"Comparing result: Expected 'You are a helpful assistant.', Got '{result}'"
        )
        assert result == "You are a helpful assistant."

    def test_extracts_from_pydantic_system_content_blocks(self):
        """
        What it does: Verifies extraction from Pydantic SystemContentBlock objects.
        Purpose: Ensure Pydantic models are handled correctly.
        """
        print("Setup: List with Pydantic SystemContentBlock objects...")
        system = [
            SystemContentBlock(type="text", text="Part 1"),
            SystemContentBlock(type="text", text="Part 2"),
        ]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected 'Part 1\\nPart 2', Got '{result}'")
        assert result == "Part 1\nPart 2"

    def test_handles_none(self):
        """
        What it does: Verifies None handling.
        Purpose: Ensure None returns empty string.
        """
        print("Setup: None system prompt...")

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(None)

        print(f"Comparing result: Expected '', Got '{result}'")
        assert result == ""

    def test_handles_empty_list(self):
        """
        What it does: Verifies empty list handling.
        Purpose: Ensure empty list returns empty string.
        """
        print("Setup: Empty list...")
        system = []

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected '', Got '{result}'")
        assert result == ""

    def test_handles_mixed_content_blocks(self):
        """
        What it does: Verifies handling of list with non-text blocks.
        Purpose: Ensure only text blocks are extracted.
        """
        print("Setup: List with mixed content blocks...")
        system = [
            {"type": "text", "text": "Hello"},
            {"type": "image", "source": {"type": "base64", "data": "..."}},
            {"type": "text", "text": "World"},
        ]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected 'Hello\\nWorld', Got '{result}'")
        assert result == "Hello\nWorld"

    def test_converts_other_types_to_string(self):
        """
        What it does: Verifies conversion of other types to string.
        Purpose: Ensure numbers and other types are converted.
        """
        print("Setup: Number as system prompt...")
        system = 42

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected '42', Got '{result}'")
        assert result == "42"

    def test_handles_single_text_block(self):
        """
        What it does: Verifies extraction from single text block in list.
        Purpose: Ensure single block list works correctly.
        """
        print("Setup: Single text block in list...")
        system = [{"type": "text", "text": "Single block"}]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected 'Single block', Got '{result}'")
        assert result == "Single block"

    def test_handles_empty_text_in_block(self):
        """
        What it does: Verifies handling of empty text in content block.
        Purpose: Ensure empty text doesn't cause errors.
        """
        print("Setup: Content block with empty text...")
        system = [{"type": "text", "text": ""}]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected '', Got '{result}'")
        assert result == ""

    def test_handles_missing_text_key(self):
        """
        What it does: Verifies handling of content block without text key.
        Purpose: Ensure missing text key doesn't cause errors.
        """
        print("Setup: Content block without text key...")
        system = [{"type": "text"}]

        print("Action: Extracting system prompt...")
        result = extract_system_prompt(system)

        print(f"Comparing result: Expected '', Got '{result}'")
        assert result == ""


# ==================================================================================================
# Tests for extract_tool_results_from_anthropic_content
# ==================================================================================================


class TestExtractToolResultsFromAnthropicContent:
    """Tests for extract_tool_results_from_anthropic_content function."""

    def test_extracts_tool_result_from_dict(self):
        """
        What it does: Verifies extraction of tool result from dict content block.
        Purpose: Ensure tool_result blocks are extracted correctly.
        """
        print("Setup: Content with tool_result block...")
        content = [
            {"type": "tool_result", "tool_use_id": "call_123", "content": "Result text"}
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["type"] == "tool_result"
        assert result[0]["tool_use_id"] == "call_123"
        assert result[0]["content"] == "Result text"

    def test_extracts_tool_result_from_pydantic_model(self):
        """
        What it does: Verifies extraction from Pydantic ToolResultContentBlock.
        Purpose: Ensure Pydantic models are handled correctly.
        """
        print("Setup: Content with Pydantic ToolResultContentBlock...")
        content = [
            ToolResultContentBlock(
                type="tool_result", tool_use_id="call_456", content="Pydantic result"
            )
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["tool_use_id"] == "call_456"
        assert result[0]["content"] == "Pydantic result"

    def test_extracts_multiple_tool_results(self):
        """
        What it does: Verifies extraction of multiple tool results.
        Purpose: Ensure all tool_result blocks are extracted.
        """
        print("Setup: Content with multiple tool_results...")
        content = [
            {"type": "tool_result", "tool_use_id": "call_1", "content": "Result 1"},
            {"type": "text", "text": "Some text"},
            {"type": "tool_result", "tool_use_id": "call_2", "content": "Result 2"},
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 2
        assert result[0]["tool_use_id"] == "call_1"
        assert result[1]["tool_use_id"] == "call_2"

    def test_returns_empty_for_string_content(self):
        """
        What it does: Verifies empty list return for string content.
        Purpose: Ensure string doesn't contain tool results.
        """
        print("Setup: String content...")
        content = "Just a string"

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    def test_returns_empty_for_list_without_tool_results(self):
        """
        What it does: Verifies empty list return without tool_result blocks.
        Purpose: Ensure regular elements are not extracted.
        """
        print("Setup: List without tool_result...")
        content = [{"type": "text", "text": "Hello"}]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    def test_handles_empty_content_in_tool_result(self):
        """
        What it does: Verifies handling of empty content in tool_result.
        Purpose: Ensure empty content is replaced with "(empty result)".
        """
        print("Setup: Tool result with empty content...")
        content = [{"type": "tool_result", "tool_use_id": "call_123", "content": ""}]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert result[0]["content"] == "(empty result)"

    def test_handles_none_content_in_tool_result(self):
        """
        What it does: Verifies handling of None content in tool_result.
        Purpose: Ensure None content is replaced with "(empty result)".
        """
        print("Setup: Tool result with None content...")
        content = [{"type": "tool_result", "tool_use_id": "call_123", "content": None}]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert result[0]["content"] == "(empty result)"

    def test_handles_list_content_in_tool_result(self):
        """
        What it does: Verifies handling of list content in tool_result.
        Purpose: Ensure list content is converted to text.
        """
        print("Setup: Tool result with list content...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_123",
                "content": [{"type": "text", "text": "List result"}],
            }
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert result[0]["content"] == "List result"

    def test_skips_tool_result_without_tool_use_id(self):
        """
        What it does: Verifies that tool_result without tool_use_id is skipped.
        Purpose: Ensure invalid tool_result blocks are ignored.
        """
        print("Setup: Tool result without tool_use_id...")
        content = [{"type": "tool_result", "content": "Result without ID"}]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    def test_handles_image_in_tool_result(self):
        """
        What it does: Verifies handling of images in tool_result content.
        Purpose: Images in tool results are extracted separately, text content becomes empty.
        """
        print("Setup: Tool result with image content...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_123",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
                        },
                    }
                ],
            }
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["tool_use_id"] == "call_123"
        # Images are extracted separately, so text content is empty
        assert result[0]["content"] == "(empty result)"

    def test_handles_multiple_images_in_tool_result(self):
        """
        What it does: Verifies handling of multiple images in tool_result content.
        Purpose: Images are extracted separately, text content becomes empty.
        """
        print("Setup: Tool result with multiple images...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_456",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "abc123",
                        },
                    },
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": "def456",
                        },
                    },
                ],
            }
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        # Images are extracted separately, so text content is empty
        assert result[0]["content"] == "(empty result)"

    def test_handles_text_and_image_in_tool_result(self):
        """
        What it does: Verifies handling of mixed text and image content in tool_result.
        Purpose: Text is preserved, images are extracted separately.
        """
        print("Setup: Tool result with text and image...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_789",
                "content": [
                    {"type": "text", "text": "Screenshot captured"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "xyz789",
                        },
                    },
                ],
            }
        ]

        print("Action: Extracting tool results...")
        result = extract_tool_results_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        # Text is preserved, images are extracted separately
        assert result[0]["content"] == "Screenshot captured"


# ==================================================================================================
# Tests for extract_images_from_tool_results
# ==================================================================================================


class TestExtractImagesFromToolResults:
    """Tests for extract_images_from_tool_results function."""

    def test_extracts_single_image_from_tool_result(self):
        """
        What it does: Verifies extraction of a single image from tool_result content.
        Purpose: Ensure images inside tool_results are properly extracted.
        """
        print("Setup: Tool result with single image...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_123",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "iVBORw0KGgoAAAANSUhEUg==",
                        },
                    }
                ],
            }
        ]

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["media_type"] == "image/png"
        assert result[0]["data"] == "iVBORw0KGgoAAAANSUhEUg=="

    def test_extracts_multiple_images_from_tool_result(self):
        """
        What it does: Verifies extraction of multiple images from tool_result content.
        Purpose: Ensure all images are extracted from a single tool_result.
        """
        print("Setup: Tool result with multiple images...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_456",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "png_data_here",
                        },
                    },
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": "jpeg_data_here",
                        },
                    },
                ],
            }
        ]

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert len(result) == 2
        assert result[0]["media_type"] == "image/png"
        assert result[1]["media_type"] == "image/jpeg"

    def test_extracts_images_from_multiple_tool_results(self):
        """
        What it does: Verifies extraction of images from multiple tool_results.
        Purpose: Ensure images from all tool_results are collected.
        """
        print("Setup: Multiple tool results with images...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_1",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "first_image",
                        },
                    }
                ],
            },
            {
                "type": "tool_result",
                "tool_use_id": "call_2",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": "second_image",
                        },
                    }
                ],
            },
        ]

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert len(result) == 2
        assert result[0]["data"] == "first_image"
        assert result[1]["data"] == "second_image"

    def test_returns_empty_for_tool_result_without_images(self):
        """
        What it does: Verifies empty list returned when tool_result has no images.
        Purpose: Ensure text-only tool_results don't produce spurious images.
        """
        print("Setup: Tool result with text only...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_123",
                "content": [{"type": "text", "text": "Just text, no images"}],
            }
        ]

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert result == []

    def test_returns_empty_for_string_content(self):
        """
        What it does: Verifies empty list returned for non-list content.
        Purpose: Ensure string content doesn't cause errors.
        """
        print("Setup: String content...")
        content = "Just a string"

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert result == []

    def test_returns_empty_for_tool_result_with_string_content(self):
        """
        What it does: Verifies empty list when tool_result content is a string.
        Purpose: Ensure string tool_result content doesn't cause errors.
        """
        print("Setup: Tool result with string content...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_123",
                "content": "String result, not a list",
            }
        ]

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert result == []

    def test_extracts_images_mixed_with_text(self):
        """
        What it does: Verifies images are extracted when mixed with text content.
        Purpose: Ensure images are found even when text blocks are present.
        """
        print("Setup: Tool result with text and image...")
        content = [
            {
                "type": "tool_result",
                "tool_use_id": "call_123",
                "content": [
                    {"type": "text", "text": "Screenshot captured"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "screenshot_data",
                        },
                    },
                ],
            }
        ]

        print("Action: Extracting images from tool results...")
        result = extract_images_from_tool_results(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["data"] == "screenshot_data"


# ==================================================================================================
# Tests for extract_tool_uses_from_anthropic_content
# ==================================================================================================


class TestExtractToolUsesFromAnthropicContent:
    """Tests for extract_tool_uses_from_anthropic_content function."""

    def test_extracts_tool_use_from_dict(self):
        """
        What it does: Verifies extraction of tool use from dict content block.
        Purpose: Ensure tool_use blocks are extracted correctly.
        """
        print("Setup: Content with tool_use block...")
        content = [
            {
                "type": "tool_use",
                "id": "call_123",
                "name": "get_weather",
                "input": {"location": "Moscow"},
            }
        ]

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["id"] == "call_123"
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "get_weather"
        assert result[0]["function"]["arguments"] == {"location": "Moscow"}

    def test_extracts_tool_use_from_pydantic_model(self):
        """
        What it does: Verifies extraction from Pydantic ToolUseContentBlock.
        Purpose: Ensure Pydantic models are handled correctly.
        """
        print("Setup: Content with Pydantic ToolUseContentBlock...")
        content = [
            ToolUseContentBlock(
                type="tool_use", id="call_456", name="search", input={"query": "test"}
            )
        ]

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0]["id"] == "call_456"
        assert result[0]["function"]["name"] == "search"

    def test_extracts_multiple_tool_uses(self):
        """
        What it does: Verifies extraction of multiple tool uses.
        Purpose: Ensure all tool_use blocks are extracted.
        """
        print("Setup: Content with multiple tool_uses...")
        content = [
            {"type": "tool_use", "id": "call_1", "name": "tool1", "input": {}},
            {"type": "text", "text": "Some text"},
            {"type": "tool_use", "id": "call_2", "name": "tool2", "input": {}},
        ]

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Result: {result}")
        assert len(result) == 2
        assert result[0]["id"] == "call_1"
        assert result[1]["id"] == "call_2"

    def test_returns_empty_for_string_content(self):
        """
        What it does: Verifies empty list return for string content.
        Purpose: Ensure string doesn't contain tool uses.
        """
        print("Setup: String content...")
        content = "Just a string"

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    def test_returns_empty_for_list_without_tool_uses(self):
        """
        What it does: Verifies empty list return without tool_use blocks.
        Purpose: Ensure regular elements are not extracted.
        """
        print("Setup: List without tool_use...")
        content = [{"type": "text", "text": "Hello"}]

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    def test_skips_tool_use_without_id(self):
        """
        What it does: Verifies that tool_use without id is skipped.
        Purpose: Ensure invalid tool_use blocks are ignored.
        """
        print("Setup: Tool use without id...")
        content = [{"type": "tool_use", "name": "test", "input": {}}]

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    def test_skips_tool_use_without_name(self):
        """
        What it does: Verifies that tool_use without name is skipped.
        Purpose: Ensure invalid tool_use blocks are ignored.
        """
        print("Setup: Tool use without name...")
        content = [{"type": "tool_use", "id": "call_123", "input": {}}]

        print("Action: Extracting tool uses...")
        result = extract_tool_uses_from_anthropic_content(content)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []


# ==================================================================================================
# Tests for convert_anthropic_messages
# ==================================================================================================


class TestConvertAnthropicMessages:
    """Tests for convert_anthropic_messages function."""

    def test_converts_simple_user_message(self):
        """
        What it does: Verifies conversion of simple user message.
        Purpose: Ensure basic user message is converted to UnifiedMessage.
        """
        print("Setup: Simple user message...")
        messages = [AnthropicMessage(role="user", content="Hello!")]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0].role == "user"
        assert result[0].content == "Hello!"
        assert result[0].tool_calls is None
        assert result[0].tool_results is None

    def test_converts_simple_assistant_message(self):
        """
        What it does: Verifies conversion of simple assistant message.
        Purpose: Ensure basic assistant message is converted to UnifiedMessage.
        """
        print("Setup: Simple assistant message...")
        messages = [AnthropicMessage(role="assistant", content="Hi there!")]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0].role == "assistant"
        assert result[0].content == "Hi there!"

    def test_converts_user_message_with_content_blocks(self):
        """
        What it does: Verifies conversion of user message with content blocks.
        Purpose: Ensure multimodal content is handled.
        """
        print("Setup: User message with content blocks...")
        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "text", "text": "Part 1"},
                    {"type": "text", "text": " Part 2"},
                ],
            )
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0].content == "Part 1 Part 2"

    def test_converts_assistant_message_with_tool_use(self):
        """
        What it does: Verifies conversion of assistant message with tool_use.
        Purpose: Ensure tool_use blocks are extracted as tool_calls.
        """
        print("Setup: Assistant message with tool_use...")
        messages = [
            AnthropicMessage(
                role="assistant",
                content=[
                    {"type": "text", "text": "I'll check the weather"},
                    {
                        "type": "tool_use",
                        "id": "call_123",
                        "name": "get_weather",
                        "input": {"location": "Moscow"},
                    },
                ],
            )
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0].role == "assistant"
        assert result[0].content == "I'll check the weather"
        assert result[0].tool_calls is not None
        assert len(result[0].tool_calls) == 1
        assert result[0].tool_calls[0]["function"]["name"] == "get_weather"

    def test_converts_user_message_with_tool_result(self):
        """
        What it does: Verifies conversion of user message with tool_result.
        Purpose: Ensure tool_result blocks are extracted as tool_results.
        """
        print("Setup: User message with tool_result...")
        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_123",
                        "content": "Weather: Sunny, 25°C",
                    }
                ],
            )
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        assert len(result) == 1
        assert result[0].role == "user"
        assert result[0].tool_results is not None
        assert len(result[0].tool_results) == 1
        assert result[0].tool_results[0]["tool_use_id"] == "call_123"

    def test_converts_full_conversation(self):
        """
        What it does: Verifies conversion of full conversation.
        Purpose: Ensure multi-turn conversation is converted correctly.
        """
        print("Setup: Full conversation...")
        messages = [
            AnthropicMessage(role="user", content="Hello"),
            AnthropicMessage(role="assistant", content="Hi! How can I help?"),
            AnthropicMessage(role="user", content="What's the weather?"),
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        assert len(result) == 3
        assert result[0].role == "user"
        assert result[1].role == "assistant"
        assert result[2].role == "user"

    def test_handles_empty_messages_list(self):
        """
        What it does: Verifies handling of empty messages list.
        Purpose: Ensure empty list returns empty list.
        """
        print("Setup: Empty messages list...")
        messages = []

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Comparing result: Expected [], Got {result}")
        assert result == []

    # ==================================================================================
    # Image extraction tests (Issue #30 fix)
    # ==================================================================================

    def test_extracts_images_from_user_message(self):
        """
        What it does: Verifies that images are extracted from user messages.
        Purpose: Ensure Anthropic image content blocks are converted to unified format.

        This test verifies the fix for Issue #30 - 422 Validation Error for image content.
        """
        print("Setup: User message with image content block...")
        # Base64 1x1 pixel JPEG
        test_image_base64 = "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="

        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "text", "text": "What's in this image?"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": test_image_base64,
                        },
                    },
                ],
            )
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")
        print(f"Images: {result[0].images}")

        assert len(result) == 1
        assert result[0].role == "user"
        assert result[0].content == "What's in this image?"

        print("Checking images field...")
        assert result[0].images is not None, "images field should not be None"
        assert len(result[0].images) == 1, (
            f"Expected 1 image, got {len(result[0].images)}"
        )

        image = result[0].images[0]
        print(
            f"Comparing image: Expected media_type='image/jpeg', Got '{image.get('media_type')}'"
        )
        assert image["media_type"] == "image/jpeg"

        print(
            f"Comparing image data: Expected {test_image_base64[:20]}..., Got {image.get('data', '')[:20]}..."
        )
        assert image["data"] == test_image_base64

    def test_images_only_extracted_from_user_role(self):
        """
        What it does: Verifies that images are only extracted from user messages.
        Purpose: Ensure assistant messages don't have images extracted (they shouldn't contain images).
        """
        print("Setup: Conversation with image in user message only...")
        test_image_base64 = "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="

        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "text", "text": "Describe this image"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": test_image_base64,
                        },
                    },
                ],
            ),
            AnthropicMessage(role="assistant", content="I can see a small image."),
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(f"Result: {result}")

        print("Checking user message has images...")
        assert result[0].images is not None
        assert len(result[0].images) == 1

        print("Checking assistant message has no images...")
        assert result[1].images is None, (
            "Assistant messages should not have images extracted"
        )

    def test_extracts_multiple_images_from_user_message(self):
        """
        What it does: Verifies extraction of multiple images from a single user message.
        Purpose: Ensure all images in a message are extracted.
        """
        print("Setup: User message with multiple images...")
        test_image_base64 = "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="

        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "text", "text": "Compare these images"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": test_image_base64,
                        },
                    },
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": test_image_base64,
                        },
                    },
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/webp",
                            "data": test_image_base64,
                        },
                    },
                ],
            )
        ]

        print("Action: Converting messages...")
        result = convert_anthropic_messages(messages)

        print(
            f"Result images count: {len(result[0].images) if result[0].images else 0}"
        )

        assert result[0].images is not None
        assert len(result[0].images) == 3, (
            f"Expected 3 images, got {len(result[0].images)}"
        )

        print("Checking image media types...")
        media_types = [img["media_type"] for img in result[0].images]
        print(f"Media types: {media_types}")
        assert "image/jpeg" in media_types
        assert "image/png" in media_types
        assert "image/webp" in media_types

    def test_counts_images_in_debug_log(self, caplog):
        """
        What it does: Verifies that image count is logged in debug message.
        Purpose: Ensure logging includes image statistics for debugging.
        """
        import logging

        print("Setup: User message with images for logging test...")
        test_image_base64 = "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="

        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "text", "text": "Analyze this"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": test_image_base64,
                        },
                    },
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": test_image_base64,
                        },
                    },
                ],
            )
        ]

        print("Action: Converting messages with logging enabled...")
        with caplog.at_level(logging.DEBUG):
            result = convert_anthropic_messages(messages)

        print(f"Log records: {[r.message for r in caplog.records]}")

        # Check that images were extracted
        assert result[0].images is not None
        assert len(result[0].images) == 2

        # Note: loguru doesn't integrate with caplog by default
        # The function logs "Converted X Anthropic messages: Y tool_calls, Z tool_results, W images"
        # We verify the images are extracted correctly, which proves the counting works
        print("Images extracted successfully - logging verification complete")


# ==================================================================================================
# Tests for convert_anthropic_tools
# ==================================================================================================


class TestConvertAnthropicTools:
    """Tests for convert_anthropic_tools function."""

    def test_returns_none_for_none(self):
        """
        What it does: Verifies handling of None.
        Purpose: Ensure None returns None.
        """
        print("Setup: None tools...")

        print("Action: Converting tools...")
        result = convert_anthropic_tools(None)

        print(f"Comparing result: Expected None, Got {result}")
        assert result is None

    def test_returns_none_for_empty_list(self):
        """
        What it does: Verifies handling of empty list.
        Purpose: Ensure empty list returns None.
        """
        print("Setup: Empty tools list...")

        print("Action: Converting tools...")
        result = convert_anthropic_tools([])

        print(f"Comparing result: Expected None, Got {result}")
        assert result is None

    def test_converts_tool_from_pydantic_model(self):
        """
        What it does: Verifies conversion of Pydantic AnthropicTool.
        Purpose: Ensure Pydantic models are converted to UnifiedTool.
        """
        print("Setup: Pydantic AnthropicTool...")
        tools = [
            AnthropicTool(
                name="get_weather",
                description="Get weather for a location",
                input_schema={
                    "type": "object",
                    "properties": {"location": {"type": "string"}},
                },
            )
        ]

        print("Action: Converting tools...")
        result = convert_anthropic_tools(tools)

        print(f"Result: {result}")
        assert result is not None
        assert len(result) == 1
        assert isinstance(result[0], UnifiedTool)
        assert result[0].name == "get_weather"
        assert result[0].description == "Get weather for a location"
        assert result[0].input_schema == {
            "type": "object",
            "properties": {"location": {"type": "string"}},
        }

    def test_converts_tool_from_dict(self):
        """
        What it does: Verifies conversion of dict tool.
        Purpose: Ensure dict tools are converted to UnifiedTool.
        """
        print("Setup: Dict tool...")
        tools = [
            {
                "name": "search",
                "description": "Search the web",
                "input_schema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                },
            }
        ]

        print("Action: Converting tools...")
        result = convert_anthropic_tools(tools)

        print(f"Result: {result}")
        assert result is not None
        assert len(result) == 1
        assert result[0].name == "search"
        assert result[0].description == "Search the web"

    def test_converts_multiple_tools(self):
        """
        What it does: Verifies conversion of multiple tools.
        Purpose: Ensure all tools are converted.
        """
        print("Setup: Multiple tools...")
        tools = [
            AnthropicTool(name="tool1", description="Tool 1", input_schema={}),
            AnthropicTool(name="tool2", description="Tool 2", input_schema={}),
        ]

        print("Action: Converting tools...")
        result = convert_anthropic_tools(tools)

        print(f"Result: {result}")
        assert result is not None
        assert len(result) == 2
        assert result[0].name == "tool1"
        assert result[1].name == "tool2"

    def test_handles_tool_without_description(self):
        """
        What it does: Verifies handling of tool without description.
        Purpose: Ensure None description is preserved.
        """
        print("Setup: Tool without description...")
        tools = [AnthropicTool(name="test_tool", input_schema={})]

        print("Action: Converting tools...")
        result = convert_anthropic_tools(tools)

        print(f"Result: {result}")
        assert result is not None
        assert result[0].description is None


# ==================================================================================================
# Tests for anthropic_to_kiro
# ==================================================================================================


class TestAnthropicToKiro:
    """Tests for anthropic_to_kiro function - main entry point."""

    def test_builds_simple_payload(self):
        """
        What it does: Verifies building of simple Kiro payload.
        Purpose: Ensure basic request is converted correctly.
        """
        print("Setup: Simple Anthropic request...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[AnthropicMessage(role="user", content="Hello!")],
            max_tokens=1024,
        )

        print("Action: Converting to Kiro payload...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", False):
                result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")
        assert "conversationState" in result
        assert result["conversationState"]["conversationId"] == "conv-123"
        assert "currentMessage" in result["conversationState"]
        assert "userInputMessage" in result["conversationState"]["currentMessage"]
        assert result["profileArn"] == "arn:aws:test"

    @pytest.mark.usefixtures("ide_client_profile")
    def test_includes_system_prompt(self):
        """
        What it does: Verifies that system prompt is included.
        Purpose: Ensure Anthropic's separate system field is handled.
        """
        print("Setup: Request with system prompt...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[AnthropicMessage(role="user", content="Hello!")],
            max_tokens=1024,
            system="You are a helpful assistant.",
        )

        print("Action: Converting to Kiro payload...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", False):
                result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")
        current_content = result["conversationState"]["currentMessage"][
            "userInputMessage"
        ]["content"]
        print(f"Current content: {current_content}")
        assert "You are a helpful assistant." in current_content

    def test_includes_tools(self):
        """
        What it does: Verifies that tools are included in payload.
        Purpose: Ensure Anthropic tools are converted to Kiro format.
        """
        print("Setup: Request with tools...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[AnthropicMessage(role="user", content="What's the weather?")],
            max_tokens=1024,
            tools=[
                AnthropicTool(
                    name="get_weather",
                    description="Get weather for a location",
                    input_schema={
                        "type": "object",
                        "properties": {"location": {"type": "string"}},
                    },
                )
            ],
        )

        print("Action: Converting to Kiro payload...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", False):
                result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")
        context = result["conversationState"]["currentMessage"]["userInputMessage"].get(
            "userInputMessageContext", {}
        )
        tools = context.get("tools", [])
        print(f"Tools in payload: {tools}")
        assert len(tools) == 1
        assert tools[0]["toolSpecification"]["name"] == "get_weather"

    @pytest.mark.usefixtures("ide_client_profile")
    def test_builds_history_for_multi_turn(self):
        """
        What it does: Verifies building of history for multi-turn conversation.
        Purpose: Ensure conversation history is included in payload.
        """
        print("Setup: Multi-turn conversation...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[
                AnthropicMessage(role="user", content="Hello"),
                AnthropicMessage(role="assistant", content="Hi! How can I help?"),
                AnthropicMessage(role="user", content="What's the weather?"),
            ],
            max_tokens=1024,
        )

        print("Action: Converting to Kiro payload...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", False):
                result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")
        history = result["conversationState"].get("history", [])
        print(f"History length: {len(history)}")
        assert len(history) == 2  # First user + assistant
        assert "userInputMessage" in history[0]
        assert "assistantResponseMessage" in history[1]

    def test_handles_tool_use_and_result_flow(self):
        """
        What it does: Verifies handling of tool use and result flow.
        Purpose: Ensure full tool flow is converted correctly.
        """
        print("Setup: Tool use and result flow...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[
                AnthropicMessage(role="user", content="What's the weather in Moscow?"),
                AnthropicMessage(
                    role="assistant",
                    content=[
                        {"type": "text", "text": "I'll check the weather"},
                        {
                            "type": "tool_use",
                            "id": "call_123",
                            "name": "get_weather",
                            "input": {"location": "Moscow"},
                        },
                    ],
                ),
                AnthropicMessage(
                    role="user",
                    content=[
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_123",
                            "content": "Weather: Sunny, 25°C",
                        }
                    ],
                ),
            ],
            max_tokens=1024,
            # Tools must be defined for tool_results to be preserved
            tools=[
                AnthropicTool(
                    name="get_weather",
                    description="Get weather for a location",
                    input_schema={
                        "type": "object",
                        "properties": {"location": {"type": "string"}},
                    },
                )
            ],
        )

        print("Action: Converting to Kiro payload...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", False):
                result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")

        # Check history contains tool use
        history = result["conversationState"].get("history", [])
        print(f"History: {history}")

        # Check current message contains tool result
        current_msg = result["conversationState"]["currentMessage"]["userInputMessage"]
        context = current_msg.get("userInputMessageContext", {})
        tool_results = context.get("toolResults", [])
        print(f"Tool results: {tool_results}")
        assert len(tool_results) == 1

    def test_raises_for_empty_messages(self):
        """
        What it does: Verifies that empty messages raise Pydantic ValidationError.
        Purpose: Ensure Pydantic validation works correctly (min_length=1).

        Note: AnthropicMessagesRequest has min_length=1 validation on messages field,
        so empty messages are rejected at the Pydantic level, not at anthropic_to_kiro.
        """
        from pydantic import ValidationError

        print("Setup: Attempting to create request with empty messages...")

        print(
            "Action: Creating AnthropicMessagesRequest (should raise ValidationError)..."
        )
        with pytest.raises(ValidationError):
            AnthropicMessagesRequest(
                model="claude-sonnet-4-5", messages=[], max_tokens=1024
            )

        print("ValidationError raised as expected - Pydantic rejects empty messages")

    def test_injects_thinking_tags_when_enabled(self):
        """
        What it does: Verifies that thinking tags are injected when enabled.
        Purpose: Ensure fake reasoning feature works with Anthropic API.
        """
        print("Setup: Request with fake reasoning enabled...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[AnthropicMessage(role="user", content="What is 2+2?")],
            max_tokens=1024,
        )

        print("Action: Converting to Kiro payload with fake reasoning...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", True):
                with patch("kiro.converters_core.FAKE_REASONING_MAX_TOKENS", 4000):
                    result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")
        current_content = result["conversationState"]["currentMessage"][
            "userInputMessage"
        ]["content"]
        print(f"Current content (first 200 chars): {current_content[:200]}...")

        print("Checking that thinking tags are present...")
        assert "<thinking_mode>enabled</thinking_mode>" in current_content
        assert "What is 2+2?" in current_content

    def test_injects_thinking_tags_even_when_tool_results_present(self):
        """
        What it does: Verifies that thinking tags ARE injected even when tool results are present.
        Purpose: Extended thinking should work in all scenarios including tool use flows.
        """
        print("Setup: Request with tool results and fake reasoning enabled...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5",
            messages=[
                AnthropicMessage(
                    role="user",
                    content=[
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_123",
                            "content": "Result",
                        }
                    ],
                )
            ],
            max_tokens=1024,
            # Tools must be defined for tool_results to be preserved
            tools=[
                AnthropicTool(
                    name="test_tool",
                    description="A test tool",
                    input_schema={"type": "object", "properties": {}},
                )
            ],
        )

        print("Action: Converting to Kiro payload...")
        with patch(
            "kiro.converters_anthropic.get_model_id_for_kiro",
            return_value="claude-sonnet-4.5",
        ):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", True):
                with patch("kiro.converters_core.FAKE_REASONING_MAX_TOKENS", 4000):
                    result = anthropic_to_kiro(request, "conv-123", "arn:aws:test")

        print(f"Result: {result}")
        current_content = result["conversationState"]["currentMessage"][
            "userInputMessage"
        ]["content"]
        print(f"Current content (first 100 chars): {current_content[:100]}...")

        print("Checking that thinking tags ARE present...")
        assert "<thinking_mode>enabled</thinking_mode>" in current_content, (
            "thinking tags SHOULD be injected even with tool results"
        )

        print("Checking that <max_thinking_length> tag IS present...")
        assert "<max_thinking_length>4000</max_thinking_length>" in current_content, (
            "max_thinking_length tag SHOULD be present even with tool results"
        )


# ==================================================================================================
# Tests for Client Thinking Budget Support (Issue #111)
# ==================================================================================================

class TestExtractThinkingConfigFromAnthropic:
    """Tests for extract_thinking_config_from_anthropic function."""
    
    def test_no_thinking(self):
        """
        What it does: Verifies ThinkingConfig(enabled=True, budget_tokens=None) when thinking=None
        Purpose: Ensure default configuration when thinking not specified
        """
        print("Creating request without thinking parameter...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="test")],
            max_tokens=1024
        )
        
        print("Extracting thinking config...")
        config = extract_thinking_config_from_anthropic(request)
        
        print(f"Comparing: enabled={config.enabled}, budget_tokens={config.budget_tokens}")
        assert config.enabled is True
        assert config.budget_tokens is None
    
    def test_thinking_enabled_with_budget(self):
        """
        What it does: Verifies correct extraction of thinking.budget_tokens
        Purpose: Ensure budget is extracted from official Anthropic parameter
        """
        print("Creating request with thinking={'type': 'enabled', 'budget_tokens': 8000}...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="test")],
            max_tokens=1024,
            thinking={"type": "enabled", "budget_tokens": 8000}
        )
        
        print("Extracting thinking config...")
        config = extract_thinking_config_from_anthropic(request)
        
        print(f"Comparing: enabled={config.enabled}, budget_tokens={config.budget_tokens}")
        assert config.enabled is True
        assert config.budget_tokens == 8000
    
    def test_thinking_enabled_without_budget(self):
        """
        What it does: Verifies ThinkingConfig when thinking.type="enabled" but no budget_tokens
        Purpose: Ensure thinking can be enabled without explicit budget
        """
        print("Creating request with thinking={'type': 'enabled'} (no budget)...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="test")],
            max_tokens=1024,
            thinking={"type": "enabled"}
        )
        
        print("Extracting thinking config...")
        config = extract_thinking_config_from_anthropic(request)
        
        print(f"Comparing: enabled={config.enabled}, budget_tokens={config.budget_tokens}")
        assert config.enabled is True
        assert config.budget_tokens is None
    
    def test_thinking_disabled(self):
        """
        What it does: Verifies ThinkingConfig(enabled=False) when thinking.type="disabled"
        Purpose: Ensure client can explicitly disable thinking
        """
        print("Creating request with thinking={'type': 'disabled'}...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="test")],
            max_tokens=1024,
            thinking={"type": "disabled"}
        )
        
        print("Extracting thinking config...")
        config = extract_thinking_config_from_anthropic(request)
        
        print(f"Comparing: enabled={config.enabled}, budget_tokens={config.budget_tokens}")
        assert config.enabled is False
        assert config.budget_tokens is None
    
    def test_thinking_invalid_type(self):
        """
        What it does: Verifies default config when thinking.type is unknown
        Purpose: Ensure graceful fallback for invalid thinking type
        """
        print("Creating request with thinking={'type': 'unknown'}...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="test")],
            max_tokens=1024,
            thinking={"type": "unknown"}
        )
        
        print("Extracting thinking config...")
        config = extract_thinking_config_from_anthropic(request)
        
        print(f"Comparing: enabled={config.enabled}, budget_tokens={config.budget_tokens}")
        assert config.enabled is True
        assert config.budget_tokens is None
    


class TestAnthropicToKiroIntegration:
    """Integration tests for anthropic_to_kiro with thinking config."""
    
    def test_extracts_and_passes_thinking_config(self):
        """
        What it does: Verifies anthropic_to_kiro extracts thinking_config and passes to core
        Purpose: Ensure end-to-end thinking configuration flow works
        """
        print("Creating request with thinking budget...")
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4.5",
            messages=[AnthropicMessage(role="user", content="Test message")],
            max_tokens=1024,
            thinking={"type": "enabled", "budget_tokens": 6000}
        )
        
        print("Calling anthropic_to_kiro...")
        with patch("kiro.converters_anthropic.get_model_id_for_kiro", return_value="claude-sonnet-4.5"):
            with patch("kiro.converters_core.FAKE_REASONING_ENABLED", True):
                with patch("kiro.converters_core.FAKE_REASONING_BUDGET_CAP", 10000):
                    payload = anthropic_to_kiro(request, "test-conv-123", "arn:aws:test")
        
        print("Extracting userInputMessage content...")
        user_input = payload["conversationState"]["currentMessage"]["userInputMessage"]
        content = user_input["content"]
        
        print(f"Checking for <max_thinking_length>6000</max_thinking_length>...")
        assert "<max_thinking_length>6000</max_thinking_length>" in content
        assert "<thinking_mode>enabled</thinking_mode>" in content


class TestForwardCompatibleContentBlockConversion:
    """
    Tests that text extraction tolerates unmodelled/generic content blocks (and a
    text block lacking its text field) without crashing, preserving real text.
    """

    def test_extract_text_skips_generic_blocks_and_preserves_text(self):
        """
        What it does: extract_text_content returns the real text and skips
                      document/redacted_thinking/malformed-text blocks.
        Purpose: A PDF or future block in the conversation must not break conversion
                 (only text is forwarded; unmodelled blocks are ignored, not fatal).
        """
        from kiro.converters_anthropic import extract_text_content
        from kiro.models_anthropic import AnthropicMessagesRequest

        msg = AnthropicMessagesRequest(
            model="m", max_tokens=1,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "hello"},
                {"type": "document", "source": {
                    "type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}},
                {"type": "text"},  # malformed -> generic, no text attr
                {"type": "redacted_thinking", "data": "x"},
            ]}],
        ).messages[0]

        assert extract_text_content(msg.content) == "hello"


# ==================================================================================================
# Gateway web_search history replay
# ==================================================================================================

class TestExpandWebSearchHistory:
    """Past gateway searches are replayed to Kiro as tool use + tool result.

    Regression: Claude Code sends back server_tool_use / web_search_tool_result
    blocks; they were dropped, so the model lost its results and searched again
    on every turn.
    """

    @staticmethod
    def _assistant_with_search(result_content=None):
        from kiro.models_anthropic import AnthropicMessage
        if result_content is None:
            result_content = [{"type": "web_search_result", "title": "Py 3.14",
                               "url": "https://example.com/py", "encrypted_content": "Free threading.",
                               "page_age": None}]
        return AnthropicMessage(role="assistant", content=[
            {"type": "text", "text": "Let me search."},
            {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "py 3.14"}},
            {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": result_content},
            {"type": "text", "text": "Now writing."},
            {"type": "tool_use", "id": "toolu_w", "name": "Write", "input": {"path": "a"}},
        ])

    def test_splits_assistant_message_at_search(self):
        """What it does: one assistant message becomes assistant/user/assistant."""
        from kiro.converters_anthropic import expand_web_search_history
        from kiro.models_anthropic import AnthropicMessage

        messages = [AnthropicMessage(role="user", content="q"), self._assistant_with_search()]
        out = expand_web_search_history(messages)

        assert [m.role for m in out] == ["user", "assistant", "user", "assistant"]
        first = [b.model_dump() for b in out[1].content]
        assert first[1] == {"type": "tool_use", "id": "srvtoolu_1", "name": "web_search",
                            "input": {"query": "py 3.14"}}
        result = out[2].content[0]
        assert result.type == "tool_result" and result.tool_use_id == "srvtoolu_1"
        assert "Py 3.14" in result.content and "https://example.com/py" in result.content
        assert "Free threading." in result.content
        assert [b.model_dump().get("type") for b in out[3].content] == ["text", "tool_use"]

    def test_error_result_is_replayed_as_error_text(self):
        """What it does: an error result is replayed with its explanation."""
        from kiro.converters_anthropic import expand_web_search_history
        out = expand_web_search_history([self._assistant_with_search(
            {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"})])
        assert "limit was reached" in out[1].content[0].content

    def test_messages_without_search_are_unchanged(self):
        """What it does: returns the same message objects when nothing matches."""
        from kiro.converters_anthropic import expand_web_search_history
        from kiro.models_anthropic import AnthropicMessage
        messages = [
            AnthropicMessage(role="user", content="q"),
            AnthropicMessage(role="assistant", content=[
                {"type": "server_tool_use", "id": "x", "name": "web_search", "input": {"query": "q"}}]),
            AnthropicMessage(role="assistant", content="plain"),
        ]
        out = expand_web_search_history(messages)
        assert out == messages and all(a is b for a, b in zip(out, messages))

    def test_other_server_tools_are_not_replayed(self):
        """What it does: only web_search server tool uses are replayed."""
        from kiro.converters_anthropic import expand_web_search_history
        from kiro.models_anthropic import AnthropicMessage
        msg = AnthropicMessage(role="assistant", content=[
            {"type": "server_tool_use", "id": "c1", "name": "code_execution", "input": {}},
            {"type": "web_search_tool_result", "tool_use_id": "c1", "content": []},
        ])
        assert expand_web_search_history([msg]) == [msg]

    def test_search_as_first_block_gets_placeholder_text(self):
        """What it does: a leading search still yields a valid assistant segment."""
        from kiro.converters_anthropic import expand_web_search_history
        from kiro.models_anthropic import AnthropicMessage
        msg = AnthropicMessage(role="assistant", content=[
            {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {"query": "q"}},
            {"type": "web_search_tool_result", "tool_use_id": "s", "content": []},
        ])
        out = expand_web_search_history([msg])
        assert [m.role for m in out] == ["assistant", "user"]
        assert [b.model_dump()["type"] for b in out[0].content] == ["tool_use"]
        assert "No results found." in out[1].content[0].content

    @pytest.mark.usefixtures("ide_client_profile")
    def test_kiro_payload_contains_tool_use_and_result(self, monkeypatch):
        """What it does: anthropic_to_kiro sends the search as toolUses + toolResults."""
        from kiro.converters_anthropic import anthropic_to_kiro
        from kiro.models_anthropic import AnthropicMessagesRequest
        monkeypatch.setattr("kiro.config.WEB_SEARCH_ENABLED", True)
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=64,
            tools=[{"name": "Write", "description": "Write", "input_schema": {"type": "object"}}],
            messages=[
                {"role": "user", "content": "q"},
                self._assistant_with_search().model_dump(),
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_w", "content": "ok"}]},
            ],
        )
        payload = anthropic_to_kiro(request, "conv", "")
        history = payload["conversationState"]["history"]
        tool_uses = [h["assistantResponseMessage"].get("toolUses") for h in history if "assistantResponseMessage" in h]
        assert tool_uses == [[{"name": "web_search", "input": {"query": "py 3.14"}, "toolUseId": "srvtoolu_1"}],
                             [{"name": "Write", "input": {"path": "a"}, "toolUseId": "toolu_w"}]]
        results = [h["userInputMessage"]["userInputMessageContext"]["toolResults"][0]["toolUseId"]
                   for h in history if "userInputMessageContext" in h.get("userInputMessage", {})]
        assert results == ["srvtoolu_1"]

    def test_disabled_web_search_keeps_old_behaviour(self, monkeypatch):
        """What it does: with WEB_SEARCH_ENABLED=false nothing is replayed (no web_search tool exists)."""
        from kiro.converters_anthropic import anthropic_to_kiro
        from kiro.models_anthropic import AnthropicMessagesRequest
        monkeypatch.setattr("kiro.config.WEB_SEARCH_ENABLED", False)
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=64,
            tools=[{"name": "Write", "description": "Write", "input_schema": {"type": "object"}}],
            messages=[{"role": "user", "content": "q"}, self._assistant_with_search().model_dump(),
                      {"role": "user", "content": "next"}],
        )
        payload = anthropic_to_kiro(request, "conv", "")
        dumped = json.dumps(payload)
        assert "srvtoolu_1" not in dumped


# ==================================================================================================
# Reasoning replay (REASONING_REPLAY)
# ==================================================================================================

_REAL_SIG = "EtQBCkYICxgCKkCfakeSignatureForTests0001"


_BASH_TOOL = {"name": "Bash", "description": "Run a command",
              "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}


def _replay_request(assistant_content, tools: bool = True) -> AnthropicMessagesRequest:
    """A three-message conversation whose assistant turn has the given content."""
    return AnthropicMessagesRequest(
        model="claude-sonnet-4-5",
        max_tokens=1024,
        tools=[_BASH_TOOL] if tools else None,
        messages=[
            AnthropicMessage(role="user", content="Fix the build."),
            AnthropicMessage(role="assistant", content=assistant_content),
            AnthropicMessage(role="user", content=[
                {"type": "tool_result", "tool_use_id": "toolu_t1", "content": "ok"},
            ]),
        ],
    )


def _to_kiro(request: AnthropicMessagesRequest, replay: bool, max_bytes: int = 2500000,
             max_growth: float = 10.0) -> dict:
    """Convert with fake reasoning off and the replay flag set as given."""
    with patch("kiro.converters_anthropic.get_model_id_for_kiro", return_value="claude-sonnet-4.5"), \
         patch("kiro.converters_core.FAKE_REASONING_ENABLED", False), \
         patch("kiro.config.REASONING_REPLAY", replay), \
         patch("kiro.config.REASONING_REPLAY_MAX_PAYLOAD_BYTES", max_bytes), \
         patch("kiro.config.REASONING_REPLAY_MAX_GROWTH", max_growth):
        return anthropic_to_kiro(request, "conv-1", "")


def _assistant_entries(payload: dict) -> list:
    return [
        entry["assistantResponseMessage"]
        for entry in payload["conversationState"].get("history", [])
        if "assistantResponseMessage" in entry
    ]


class TestReasoningReplay:
    """Thinking blocks with Kiro's signature go back into Kiro history when enabled."""

    _CONTENT = [
        {"type": "thinking", "thinking": "Check the config first.", "signature": _REAL_SIG},
        {"type": "text", "text": "Running the build."},
        {"type": "tool_use", "id": "toolu_t1", "name": "Bash", "input": {"command": "make"}},
    ]

    def test_enabled_adds_reasoning_content(self):
        """
        What it does: Assistant turn with a signed thinking block, text and a tool call.
        Purpose: The history entry carries reasoningContent; text and tool use are unchanged.
        """
        payload = _to_kiro(_replay_request(self._CONTENT), replay=True)

        message = _assistant_entries(payload)[-1]
        assert message["reasoningContent"] == {
            "reasoningText": {"text": "Check the config first.", "signature": _REAL_SIG}
        }
        assert message["content"] == "Running the build."
        assert [tool["toolUseId"] for tool in message["toolUses"]] == ["toolu_t1"]

    def test_disabled_payload_is_unchanged(self):
        """
        What it does: Same request with the flag off.
        Purpose: No reasoningContent, and the payload equals the one built without thinking blocks.
        """
        with_thinking = _to_kiro(_replay_request(self._CONTENT), replay=False)
        without_thinking = _to_kiro(_replay_request(self._CONTENT[1:]), replay=False)

        assert "reasoningContent" not in json.dumps(with_thinking)
        strip_ids = lambda p: json.loads(re.sub(r'"messageId": "[^"]+"', '"messageId": "x"', json.dumps(p)))
        assert strip_ids(with_thinking) == strip_ids(without_thinking)

    def test_no_tools_defined_drops_reasoning(self):
        """
        What it does: Same conversation without tool definitions.
        Purpose: Tool calls are rewritten as text, so the turn no longer matches what Kiro
                 signed; its reasoning is not replayed.
        """
        payload = _to_kiro(_replay_request(self._CONTENT, tools=False), replay=True)

        assert "reasoningContent" not in json.dumps(payload)

    def test_placeholder_signature_is_not_replayed(self):
        """What it does: a gateway placeholder signature (fake reasoning) is never sent to Kiro."""
        content = [{"type": "thinking", "thinking": "x", "signature": "sig_" + "ab" * 16},
                   {"type": "text", "text": "ok"}]

        payload = _to_kiro(_replay_request(content), replay=True)

        assert "reasoningContent" not in json.dumps(payload)

    def test_reasoning_only_turn_stays_valid(self):
        """
        What it does: An assistant turn with only a thinking block (no text, no tool).
        Purpose: The entry keeps its fallback content and carries the reasoning.
        """
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=1024,
            messages=[
                AnthropicMessage(role="user", content="Hi"),
                AnthropicMessage(role="assistant", content=[
                    {"type": "thinking", "thinking": "Nothing to do.", "signature": _REAL_SIG},
                ]),
                AnthropicMessage(role="user", content="Go on"),
            ],
        )

        message = _assistant_entries(_to_kiro(request, replay=True))[-1]

        assert message["content"]
        assert message["reasoningContent"]["reasoningText"]["text"] == "Nothing to do."

    def test_size_cap_drops_oldest_reasoning_first(self):
        """
        What it does: Two assistant turns with reasoning and a cap that fits only one.
        Purpose: The older turn loses its reasoning; the newer keeps it.
        """
        def turn(text: str) -> list:
            return [{"type": "thinking", "thinking": text * 400, "signature": _REAL_SIG},
                    {"type": "text", "text": "step"}]

        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=1024,
            messages=[
                AnthropicMessage(role="user", content="q1"),
                AnthropicMessage(role="assistant", content=turn("a")),
                AnthropicMessage(role="user", content="q2"),
                AnthropicMessage(role="assistant", content=turn("b")),
                AnthropicMessage(role="user", content="q3"),
            ],
        )
        full = len(json.dumps(_to_kiro(request, replay=True), separators=(",", ":")).encode())

        payload = _to_kiro(request, replay=True, max_bytes=full - 100)

        older, newer = _assistant_entries(payload)[-2:]
        assert "reasoningContent" not in older
        assert newer["reasoningContent"]["reasoningText"]["text"] == "b" * 400

    def test_growth_cap_applies_through_the_converter(self):
        """
        What it does: Reasoning far larger than the rest of a short conversation, default growth 25%.
        Purpose: The converter passes REASONING_REPLAY_MAX_GROWTH to the cap; the newest turn keeps
                 its reasoning only if it fits.
        """
        request = _replay_request([
            {"type": "thinking", "thinking": "r" * 50_000, "signature": _REAL_SIG},
            {"type": "text", "text": "step"},
        ])

        payload = _to_kiro(request, replay=True, max_growth=0.25)

        assert "reasoningContent" not in json.dumps(payload)

    def test_adjacent_assistant_messages_keep_reasoning(self):
        """
        What it does: Two consecutive assistant messages (merged before sending), the second signed.
        Purpose: The merged history entry still carries the reasoning.
        """
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=1024, tools=[_BASH_TOOL],
            messages=[
                AnthropicMessage(role="user", content="q"),
                AnthropicMessage(role="assistant", content="Looking."),
                AnthropicMessage(role="assistant", content=[
                    {"type": "thinking", "thinking": "Then run it.", "signature": _REAL_SIG},
                    {"type": "text", "text": "Running."},
                ]),
                AnthropicMessage(role="user", content="go"),
            ],
        )

        message = _assistant_entries(_to_kiro(request, replay=True))[-1]

        assert message["reasoningContent"]["reasoningText"]["text"] == "Then run it."

    def test_auto_trim_caps_reasoning_at_its_limit(self):
        """
        What it does: AUTO_TRIM_PAYLOAD on with a payload limit the conversation fits only without reasoning.
        Purpose: Reasoning is dropped before any conversation turn is trimmed.
        """
        def turn(i: int) -> list:
            return [{"type": "thinking", "thinking": f"r{i}" * 2000, "signature": _REAL_SIG},
                    {"type": "text", "text": f"answer {i}"}]

        messages = []
        for i in range(4):
            messages += [AnthropicMessage(role="user", content=f"question {i} " + "q" * 3000),
                         AnthropicMessage(role="assistant", content=turn(i))]
        messages.append(AnthropicMessage(role="user", content="last"))
        request = AnthropicMessagesRequest(model="claude-sonnet-4-5", max_tokens=1024, messages=messages)
        plain = _to_kiro(request, replay=False)
        limit = len(json.dumps(plain, separators=(",", ":")).encode()) + 500

        with patch("kiro.converters_core.AUTO_TRIM_PAYLOAD", True), \
             patch("kiro.converters_core.KIRO_MAX_PAYLOAD_BYTES", limit), \
             patch("kiro.config.KIRO_MAX_PAYLOAD_BYTES", limit):
            payload = _to_kiro(request, replay=True)

        users = [e["userInputMessage"]["content"] for e in payload["conversationState"]["history"]
                 if "userInputMessage" in e]
        assert any(u.startswith("question 0") for u in users), "no conversation turn trimmed"

    def test_web_search_rounds_replay_their_own_reasoning(self):
        """
        What it does: An assistant turn as the gateway returns it after a web search (both modes):
                      thinking t0, text, server_tool_use + result, thinking t1, text.
        Purpose: Each history segment carries its own round's reasoning and signature.
        """
        content = [
            {"type": "thinking", "thinking": "search first", "signature": "sig-round-zero"},
            {"type": "text", "text": "Let me check. "},
            {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "q"}},
            {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
             "content": [{"type": "web_search_result", "url": "https://example.com", "title": "t",
                          "encrypted_content": "x", "page_age": None}]},
            {"type": "thinking", "thinking": "now answer", "signature": "sig-round-one"},
            {"type": "text", "text": "Answer."},
        ]
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=1024, tools=[_BASH_TOOL],
            messages=[
                AnthropicMessage(role="user", content="question"),
                AnthropicMessage(role="assistant", content=content),
                AnthropicMessage(role="user", content="thanks"),
            ],
        )

        with patch("kiro.config.WEB_SEARCH_ENABLED", True):
            entries = _assistant_entries(_to_kiro(request, replay=True))

        reasoning = [e.get("reasoningContent", {}).get("reasoningText") for e in entries]
        assert {"text": "search first", "signature": "sig-round-zero"} in reasoning
        assert {"text": "now answer", "signature": "sig-round-one"} in reasoning

    def test_trailing_assistant_message_reasoning_is_not_replayed(self):
        """
        What it does: The request ends with an assistant message that has signed thinking.
        Purpose: Only history turns Kiro produced earlier are replayed; the trailing turn is not.
        """
        request = AnthropicMessagesRequest(
            model="claude-sonnet-4-5", max_tokens=1024, tools=[_BASH_TOOL],
            messages=[
                AnthropicMessage(role="user", content="q"),
                AnthropicMessage(role="assistant", content=[
                    {"type": "thinking", "thinking": "draft", "signature": _REAL_SIG},
                    {"type": "text", "text": "Partial"},
                ]),
            ],
        )

        payload = _to_kiro(request, replay=True)

        assert "reasoningContent" not in json.dumps(payload)

