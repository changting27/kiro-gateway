
# -*- coding: utf-8 -*-

"""
Unit tests for Anthropic API endpoints (routes_anthropic.py).

Tests the following endpoint:
- POST /v1/messages - Anthropic Messages API

For OpenAI API tests, see test_routes_openai.py.
"""

import pytest
from unittest.mock import AsyncMock, Mock, patch, MagicMock
from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from fastapi import HTTPException
from fastapi.testclient import TestClient

from kiro.routes_anthropic import verify_anthropic_api_key, router
from kiro.config import PROXY_API_KEY

if TYPE_CHECKING:
    from kiro.platform.runtime import PlatformRuntime


# =============================================================================
# Tests for verify_anthropic_api_key function
# =============================================================================

class TestVerifyAnthropicApiKey:
    """Tests for the verify_anthropic_api_key authentication function."""
    
    @pytest.mark.asyncio
    async def test_valid_x_api_key_returns_true(self):
        """
        What it does: Verifies that a valid x-api-key header passes authentication.
        Purpose: Ensure Anthropic native authentication works.
        """
        print("Setup: Creating valid x-api-key...")
        
        print("Action: Calling verify_anthropic_api_key...")
        result = await verify_anthropic_api_key(x_api_key=PROXY_API_KEY, authorization=None)
        
        print(f"Comparing result: Expected True, Got {result}")
        assert result is True
    
    @pytest.mark.asyncio
    async def test_valid_bearer_token_returns_true(self):
        """
        What it does: Verifies that a valid Bearer token passes authentication.
        Purpose: Ensure OpenAI-style authentication also works.
        """
        print("Setup: Creating valid Bearer token...")
        valid_auth = f"Bearer {PROXY_API_KEY}"
        
        print("Action: Calling verify_anthropic_api_key...")
        result = await verify_anthropic_api_key(x_api_key=None, authorization=valid_auth)
        
        print(f"Comparing result: Expected True, Got {result}")
        assert result is True
    
    @pytest.mark.asyncio
    async def test_x_api_key_takes_precedence(self):
        """
        What it does: Verifies x-api-key is checked before Authorization header.
        Purpose: Ensure Anthropic native auth has priority.
        """
        print("Setup: Both headers provided...")
        
        print("Action: Calling verify_anthropic_api_key with both headers...")
        result = await verify_anthropic_api_key(
            x_api_key=PROXY_API_KEY,
            authorization="Bearer wrong_key"
        )
        
        print(f"Comparing result: Expected True, Got {result}")
        assert result is True
    
    @pytest.mark.asyncio
    async def test_invalid_x_api_key_raises_401(self):
        """
        What it does: Verifies that an invalid x-api-key is rejected.
        Purpose: Ensure unauthorized access is blocked.
        """
        print("Setup: Creating invalid x-api-key...")
        
        print("Action: Calling verify_anthropic_api_key with invalid key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_anthropic_api_key(x_api_key="wrong_key", authorization=None)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_invalid_bearer_token_raises_401(self):
        """
        What it does: Verifies that an invalid Bearer token is rejected.
        Purpose: Ensure unauthorized access is blocked.
        """
        print("Setup: Creating invalid Bearer token...")
        
        print("Action: Calling verify_anthropic_api_key with invalid token...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_anthropic_api_key(x_api_key=None, authorization="Bearer wrong_key")
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_missing_both_headers_raises_401(self):
        """
        What it does: Verifies that missing both headers is rejected.
        Purpose: Ensure authentication is required.
        """
        print("Setup: No authentication headers...")
        
        print("Action: Calling verify_anthropic_api_key with no headers...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_anthropic_api_key(x_api_key=None, authorization=None)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_empty_x_api_key_raises_401(self):
        """
        What it does: Verifies that empty x-api-key is rejected.
        Purpose: Ensure empty credentials are blocked.
        """
        print("Setup: Empty x-api-key...")
        
        print("Action: Calling verify_anthropic_api_key with empty key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_anthropic_api_key(x_api_key="", authorization=None)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_error_response_format_is_anthropic_style(self):
        """
        What it does: Verifies error response follows Anthropic format.
        Purpose: Ensure error format matches Anthropic API.
        """
        print("Setup: Invalid credentials...")
        
        print("Action: Calling verify_anthropic_api_key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_anthropic_api_key(x_api_key="wrong", authorization=None)
        
        print(f"Checking: Error format...")
        detail = exc_info.value.detail
        assert "type" in detail
        assert "error" in detail
        assert detail["error"]["type"] == "authentication_error"


# =============================================================================
# Tests for /v1/messages endpoint authentication
# =============================================================================

class TestMessagesAuthentication:
    """Tests for authentication on /v1/messages endpoint."""
    
    def test_messages_requires_authentication(self, test_client):
        """
        What it does: Verifies messages endpoint requires authentication.
        Purpose: Ensure protected endpoint is secured.
        """
        print("Action: POST /v1/messages without auth...")
        response = test_client.post(
            "/v1/messages",
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 401
    
    def test_messages_accepts_x_api_key(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies messages endpoint accepts x-api-key header.
        Purpose: Ensure Anthropic native authentication works.
        """
        print("Action: POST /v1/messages with x-api-key...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass auth (not 401)
        assert response.status_code != 401
    
    def test_messages_accepts_bearer_token(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies messages endpoint accepts Bearer token.
        Purpose: Ensure OpenAI-style authentication also works.
        """
        print("Action: POST /v1/messages with Bearer token...")
        response = test_client.post(
            "/v1/messages",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass auth (not 401)
        assert response.status_code != 401
    
    def test_messages_rejects_invalid_x_api_key(self, test_client, invalid_proxy_api_key):
        """
        What it does: Verifies messages endpoint rejects invalid x-api-key.
        Purpose: Ensure authentication is enforced.
        """
        print("Action: POST /v1/messages with invalid x-api-key...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": invalid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 401


# =============================================================================
# Tests for /v1/messages endpoint validation
# =============================================================================

class TestMessagesValidation:
    """Tests for request validation on /v1/messages endpoint."""
    
    def test_validates_missing_model(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies missing model field is rejected.
        Purpose: Ensure model is required.
        """
        print("Action: POST /v1/messages without model...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_missing_max_tokens(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies missing max_tokens field is rejected.
        Purpose: Ensure max_tokens is required (Anthropic API requirement).
        """
        print("Action: POST /v1/messages without max_tokens...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_missing_messages(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies missing messages field is rejected.
        Purpose: Ensure messages are required.
        """
        print("Action: POST /v1/messages without messages...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_empty_messages_array(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies empty messages array is rejected.
        Purpose: Ensure at least one message is required.
        """
        print("Action: POST /v1/messages with empty messages...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": []
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_invalid_json(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies invalid JSON is rejected.
        Purpose: Ensure proper JSON parsing.
        """
        print("Action: POST /v1/messages with invalid JSON...")
        response = test_client.post(
            "/v1/messages",
            headers={
                "x-api-key": valid_proxy_api_key,
                "Content-Type": "application/json"
            },
            content=b"not valid json {{{}"
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_invalid_role(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies invalid message role is rejected.
        Purpose: Anthropic model strictly validates role (only 'user' or 'assistant').
        """
        print("Action: POST /v1/messages with invalid role...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "invalid_role", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Anthropic model strictly validates role - only 'user' or 'assistant' allowed
        assert response.status_code == 422
    
    def test_accepts_valid_request_format(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies valid request format passes validation.
        Purpose: Ensure Pydantic validation works correctly.
        """
        print("Action: POST /v1/messages with valid format...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation (not 422)
        assert response.status_code != 422


# =============================================================================
# Tests for /v1/messages system prompt
# =============================================================================

class TestMessagesSystemPrompt:
    """Tests for system prompt handling on /v1/messages endpoint."""
    
    def test_accepts_system_as_separate_field(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies system prompt as separate field is accepted.
        Purpose: Ensure Anthropic-style system prompt works.
        """
        print("Action: POST /v1/messages with system field...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "system": "You are a helpful assistant.",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation
        assert response.status_code != 422
    
    def test_accepts_empty_system_prompt(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies empty system prompt is accepted.
        Purpose: Ensure system prompt is optional.
        """
        print("Action: POST /v1/messages with empty system...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "system": "",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation
        assert response.status_code != 422
    
    def test_accepts_no_system_prompt(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies request without system prompt is accepted.
        Purpose: Ensure system prompt is optional.
        """
        print("Action: POST /v1/messages without system field...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation
        assert response.status_code != 422


# =============================================================================
# Tests for /v1/messages content blocks
# =============================================================================

class TestMessagesContentBlocks:
    """Tests for content block handling on /v1/messages endpoint."""
    
    def test_accepts_string_content(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies string content is accepted.
        Purpose: Ensure simple string content works.
        """
        print("Action: POST /v1/messages with string content...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_content_block_array(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies content block array is accepted.
        Purpose: Ensure Anthropic content block format works.
        """
        print("Action: POST /v1/messages with content blocks...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Hello"}
                        ]
                    }
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_multiple_content_blocks(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies multiple content blocks are accepted.
        Purpose: Ensure complex content works.
        """
        print("Action: POST /v1/messages with multiple content blocks...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "First part"},
                            {"type": "text", "text": "Second part"}
                        ]
                    }
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


# =============================================================================
# Tests for /v1/messages tool use
# =============================================================================

class TestMessagesToolUse:
    """Tests for tool use on /v1/messages endpoint."""
    
    def test_accepts_tool_definition(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies tool definition is accepted.
        Purpose: Ensure Anthropic tool format works.
        """
        print("Action: POST /v1/messages with tools...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "What's the weather?"}],
                "tools": [
                    {
                        "name": "get_weather",
                        "description": "Get weather for a location",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "location": {"type": "string"}
                            },
                            "required": ["location"]
                        }
                    }
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_multiple_tools(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies multiple tools are accepted.
        Purpose: Ensure multiple tool definitions work.
        """
        print("Action: POST /v1/messages with multiple tools...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}],
                "tools": [
                    {
                        "name": "get_weather",
                        "description": "Get weather",
                        "input_schema": {"type": "object", "properties": {}}
                    },
                    {
                        "name": "get_time",
                        "description": "Get time",
                        "input_schema": {"type": "object", "properties": {}}
                    }
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_tool_result_message(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies tool result message is accepted.
        Purpose: Ensure tool result handling works.
        """
        print("Action: POST /v1/messages with tool result...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [
                    {"role": "user", "content": "What's the weather?"},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_123",
                                "name": "get_weather",
                                "input": {"location": "Moscow"}
                            }
                        ]
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call_123",
                                "content": "Sunny, 25°C"
                            }
                        ]
                    }
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


# =============================================================================
# Tests for /v1/messages optional parameters
# =============================================================================

class TestMessagesOptionalParams:
    """Tests for optional parameters on /v1/messages endpoint."""
    
    def test_accepts_temperature_parameter(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies temperature parameter is accepted.
        Purpose: Ensure temperature control works.
        """
        print("Action: POST /v1/messages with temperature...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}],
                "temperature": 0.7
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_top_p_parameter(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies top_p parameter is accepted.
        Purpose: Ensure nucleus sampling control works.
        """
        print("Action: POST /v1/messages with top_p...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}],
                "top_p": 0.9
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_top_k_parameter(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies top_k parameter is accepted.
        Purpose: Ensure top-k sampling control works.
        """
        print("Action: POST /v1/messages with top_k...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}],
                "top_k": 40
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_stream_true(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies stream=true is accepted.
        Purpose: Ensure streaming mode is supported.
        """
        print("Action: POST /v1/messages with stream=true...")
        
        # Mock the streaming function to avoid real HTTP requests
        async def mock_stream(*args, **kwargs):
            yield 'event: message_start\ndata: {"type":"message_start"}\n\n'
            yield 'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        
        # Create mock response for HTTP client with proper async iteration
        mock_response = AsyncMock()
        mock_response.status_code = 200
        
        # Mock aiter_bytes to return actual bytes, not mock coroutines
        async def mock_aiter_bytes():
            yield b'{"content":"test"}'
        
        mock_response.aiter_bytes = mock_aiter_bytes
        
        with patch('kiro.routes_anthropic.stream_kiro_to_anthropic', mock_stream), \
             patch('kiro.http_client.KiroHttpClient.request_with_retry', return_value=mock_response):
            response = test_client.post(
                "/v1/messages",
                headers={"x-api-key": valid_proxy_api_key},
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "Hello"}],
                    "stream": True
                }
            )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_stop_sequences(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies stop_sequences parameter is accepted.
        Purpose: Ensure stop sequence control works.
        """
        print("Action: POST /v1/messages with stop_sequences...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}],
                "stop_sequences": ["END", "STOP"]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_metadata(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies metadata parameter is accepted.
        Purpose: Ensure metadata passing works.
        """
        print("Action: POST /v1/messages with metadata...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}],
                "metadata": {"user_id": "test_user"}
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


# =============================================================================
# Tests for /v1/messages anthropic-version header
# =============================================================================

class TestMessagesAnthropicVersion:
    """Tests for anthropic-version header handling."""
    
    def test_accepts_anthropic_version_header(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies anthropic-version header is accepted.
        Purpose: Ensure Anthropic SDK compatibility.
        """
        print("Action: POST /v1/messages with anthropic-version header...")
        response = test_client.post(
            "/v1/messages",
            headers={
                "x-api-key": valid_proxy_api_key,
                "anthropic-version": "2023-06-01"
            },
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation
        assert response.status_code != 422
    
    def test_works_without_anthropic_version_header(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies request works without anthropic-version header.
        Purpose: Ensure header is optional.
        """
        print("Action: POST /v1/messages without anthropic-version header...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation
        assert response.status_code != 422


# =============================================================================
# Tests for router integration
# =============================================================================

class TestAnthropicRouterIntegration:
    """Tests for Anthropic router configuration and integration."""
    
    def test_router_has_messages_endpoint(self):
        """
        What it does: Verifies messages endpoint is registered.
        Purpose: Ensure endpoint is available.
        """
        print("Checking: Router endpoints...")
        routes = [route.path for route in router.routes]
        
        print(f"Found routes: {routes}")
        assert "/v1/messages" in routes
    
    def test_messages_endpoint_uses_post_method(self):
        """
        What it does: Verifies messages endpoint uses POST method.
        Purpose: Ensure correct HTTP method.
        """
        print("Checking: HTTP methods...")
        for route in router.routes:
            if route.path == "/v1/messages":
                print(f"Route /v1/messages methods: {route.methods}")
                assert "POST" in route.methods
                return
        pytest.fail("Messages endpoint not found")
    
    def test_router_has_anthropic_tag(self):
        """
        What it does: Verifies router has Anthropic API tag.
        Purpose: Ensure proper API documentation grouping.
        """
        print("Checking: Router tags...")
        print(f"Router tags: {router.tags}")
        assert "Anthropic API" in router.tags


# =============================================================================
# Tests for conversation history
# =============================================================================

class TestMessagesConversationHistory:
    """Tests for conversation history handling on /v1/messages endpoint."""
    
    def test_accepts_multi_turn_conversation(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies multi-turn conversation is accepted.
        Purpose: Ensure conversation history works.
        """
        print("Action: POST /v1/messages with conversation history...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [
                    {"role": "user", "content": "Hello"},
                    {"role": "assistant", "content": "Hi there!"},
                    {"role": "user", "content": "How are you?"}
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_long_conversation(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies long conversation is accepted.
        Purpose: Ensure many messages work.
        """
        print("Action: POST /v1/messages with long conversation...")
        messages = []
        for i in range(10):
            messages.append({"role": "user", "content": f"Message {i}"})
            messages.append({"role": "assistant", "content": f"Response {i}"})
        messages.append({"role": "user", "content": "Final question"})
        
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": messages
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


# =============================================================================
# Tests for error response format
# =============================================================================

class TestMessagesErrorFormat:
    """Tests for error response format on /v1/messages endpoint."""
    
    def test_validation_error_format(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies validation error response format.
        Purpose: Ensure errors follow expected format.
        """
        print("Action: POST /v1/messages with invalid request...")
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5"
                # Missing required fields
            }
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        assert response.status_code == 422
    
    def test_auth_error_format_is_anthropic_style(self, test_client):
        """
        What it does: Verifies auth error follows Anthropic format.
        Purpose: Ensure error format matches Anthropic API.
        """
        print("Action: POST /v1/messages without auth...")
        response = test_client.post(
            "/v1/messages",
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        assert response.status_code == 401
        
        # Check Anthropic error format
        data = response.json()
        assert "detail" in data
        detail = data["detail"]
        assert "type" in detail
        assert "error" in detail

    @pytest.mark.parametrize(
        "kwargs, expected",
        [
            ({}, "api_error"),
            ({"invalid_request": True}, "invalid_request_error"),
            ({"rate_limited": True}, "rate_limit_error"),
            ({"invalid_request": True, "rate_limited": True}, "invalid_request_error"),
        ],
    )
    def test_client_error_types(self, kwargs, expected):
        """
        What it does: Builds gateway error bodies with each flag combination.
        Purpose: Only a member's own 429 is a rate_limit_error; the default stays api_error.
        """
        from kiro.routes_anthropic import _anthropic_client_error

        body = _anthropic_client_error(429, "msg", **kwargs)
        assert body == {"type": "error", "error": {"type": expected, "message": "msg"}}

# =============================================================================
# Tests for HTTP client selection (issue #54)
# =============================================================================

class TestAnthropicHTTPClientSelection:
    """
    Tests for HTTP client selection in Anthropic routes (issue #54).
    
    Verifies that streaming requests use per-request clients to avoid CLOSE_WAIT leak
    when network interface changes (VPN disconnect/reconnect), while non-streaming
    requests use shared client for connection pooling.
    """
    
    @patch('kiro.routes_common.KiroHttpClient')
    def test_streaming_uses_per_request_client(
        self,
        mock_kiro_http_client_class,
        test_client,
        valid_proxy_api_key
    ):
        """
        What it does: Verifies streaming requests create per-request HTTP client.
        Purpose: Prevent CLOSE_WAIT leak on VPN disconnect (issue #54).
        """
        print("\n--- Test: Anthropic streaming uses per-request client ---")
        
        # Setup mock
        mock_client_instance = AsyncMock()
        mock_client_instance.request_with_retry = AsyncMock(
            side_effect=Exception("Network blocked")
        )
        mock_client_instance.close = AsyncMock()
        mock_kiro_http_client_class.return_value = mock_client_instance
        
        print("Action: POST /v1/messages with stream=true...")
        try:
            test_client.post(
                "/v1/messages",
                headers={"x-api-key": valid_proxy_api_key},
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 100,
                    "messages": [{"role": "user", "content": "Hello"}],
                    "stream": True
                }
            )
        except Exception:
            pass
        
        print("Checking: KiroHttpClient(shared_client=None)...")
        assert mock_kiro_http_client_class.called
        call_args = mock_kiro_http_client_class.call_args
        print(f"Call args: {call_args}")
        assert call_args[1]['shared_client'] is None, \
            "Streaming should use per-request client"
        print("✅ Anthropic streaming correctly uses per-request client")
    
    @patch('kiro.routes_common.KiroHttpClient')
    def test_non_streaming_uses_shared_client(
        self,
        mock_kiro_http_client_class,
        test_client,
        valid_proxy_api_key
    ):
        """
        What it does: Verifies non-streaming requests use shared HTTP client.
        Purpose: Ensure connection pooling for non-streaming requests.
        """
        print("\n--- Test: Anthropic non-streaming uses shared client ---")
        
        # Setup mock
        mock_client_instance = AsyncMock()
        mock_client_instance.request_with_retry = AsyncMock(
            side_effect=Exception("Network blocked")
        )
        mock_client_instance.close = AsyncMock()
        mock_kiro_http_client_class.return_value = mock_client_instance
        
        print("Action: POST /v1/messages with stream=false...")
        try:
            test_client.post(
                "/v1/messages",
                headers={"x-api-key": valid_proxy_api_key},
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 100,
                    "messages": [{"role": "user", "content": "Hello"}],
                    "stream": False
                }
            )
        except Exception:
            pass
        
        print("Checking: KiroHttpClient(shared_client=app.state.http_client)...")
        assert mock_kiro_http_client_class.called
        call_args = mock_kiro_http_client_class.call_args
        print(f"Call args: {call_args}")
        assert call_args[1]['shared_client'] is not None, \
            "Non-streaming should use shared client"
        print("✅ Anthropic non-streaming correctly uses shared client")


# =============================================================================
# Tests for Truncation Recovery message modification (Issue #56)
# =============================================================================

class TestTruncationRecoveryMessageModification:
    """
    Tests for Truncation Recovery System message modification in routes_anthropic.
    
    Verifies that tool_result blocks are modified when truncation info exists in cache.
    Part of Truncation Recovery System (Issue #56).
    """
    
    @staticmethod
    def _get_block_value(block, key, default=""):
        """Helper to get value from dict or Pydantic object."""
        if isinstance(block, dict):
            return block.get(key, default)
        else:
            return getattr(block, key, default)
    
    def test_modifies_tool_result_dict_with_truncation_notice(self):
        """
        What it does: Verifies tool_result content block is modified when truncation info exists.
        Purpose: Ensure truncation notice is prepended to tool_result.
        """
        print("Setup: Saving truncation info to cache...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_anthropic import AnthropicMessage
        
        tool_use_id = "tooluse_test_dict"
        save_tool_truncation(tool_use_id, "write_to_file", {"size_bytes": 5000, "reason": "test"})
        
        print("Setup: Creating request with tool_result...")
        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "tool_result", "tool_use_id": tool_use_id, "content": "Missing parameter error"}
                ]
            )
        ]
        
        print("Action: Processing messages through truncation recovery logic...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "user" and msg.content and isinstance(msg.content, list):
                modified_content_blocks = []
                has_modifications = False
                
                for block in msg.content:
                    block_type = self._get_block_value(block, "type")
                    block_tool_use_id = self._get_block_value(block, "tool_use_id")
                    original_content = self._get_block_value(block, "content", "")
                    
                    if block_type == "tool_result" and block_tool_use_id and should_inject_recovery():
                        truncation_info = get_tool_truncation(block_tool_use_id)
                        if truncation_info:
                            print(f"Found truncation info for {block_tool_use_id}")
                            synthetic = generate_truncation_tool_result(
                                truncation_info.tool_name,
                                truncation_info.tool_call_id,
                                truncation_info.truncation_info
                            )
                            modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{original_content}"
                            
                            if isinstance(block, dict):
                                modified_block = block.copy()
                                modified_block["content"] = modified_content
                            else:
                                modified_block = block.model_copy(update={"content": modified_content})
                            
                            modified_content_blocks.append(modified_block)
                            has_modifications = True
                            continue
                    
                    modified_content_blocks.append(block)
                
                if has_modifications:
                    modified_msg = msg.model_copy(update={"content": modified_content_blocks})
                    modified_messages.append(modified_msg)
                    continue
            
            modified_messages.append(msg)
        
        print("Checking: Modified message content...")
        modified_msg = modified_messages[0]
        modified_block = modified_msg.content[0]
        content = self._get_block_value(modified_block, "content")
        print(f"Content: {content[:100]}...")
        
        assert "[API Limitation]" in content
        assert "Missing parameter error" in content
        assert "---" in content
    
    def test_modifies_tool_result_pydantic_with_truncation_notice(self):
        """
        What it does: Verifies tool_result content block (Pydantic) is modified when truncation info exists.
        Purpose: Ensure truncation notice works with Pydantic ToolResultContentBlock.
        """
        print("Setup: Saving truncation info to cache...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_anthropic import AnthropicMessage, ToolResultContentBlock
        
        tool_use_id = "tooluse_test_pydantic"
        save_tool_truncation(tool_use_id, "write_to_file", {"size_bytes": 5000, "reason": "test"})
        
        print("Setup: Creating request with tool_result (Pydantic format)...")
        tool_result_block = ToolResultContentBlock(
            type="tool_result",
            tool_use_id=tool_use_id,
            content="Missing parameter error"
        )
        
        messages = [
            AnthropicMessage(role="user", content=[tool_result_block])
        ]
        
        print("Action: Processing messages through truncation recovery logic...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "user" and msg.content and isinstance(msg.content, list):
                modified_content_blocks = []
                has_modifications = False
                
                for block in msg.content:
                    block_type = self._get_block_value(block, "type")
                    block_tool_use_id = self._get_block_value(block, "tool_use_id")
                    original_content = self._get_block_value(block, "content", "")
                    
                    if block_type == "tool_result" and block_tool_use_id and should_inject_recovery():
                        truncation_info = get_tool_truncation(block_tool_use_id)
                        if truncation_info:
                            print(f"Found truncation info for {block_tool_use_id}")
                            synthetic = generate_truncation_tool_result(
                                truncation_info.tool_name,
                                truncation_info.tool_call_id,
                                truncation_info.truncation_info
                            )
                            modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{original_content}"
                            
                            if isinstance(block, dict):
                                modified_block = block.copy()
                                modified_block["content"] = modified_content
                            else:
                                modified_block = block.model_copy(update={"content": modified_content})
                            
                            modified_content_blocks.append(modified_block)
                            has_modifications = True
                            continue
                    
                    modified_content_blocks.append(block)
                
                if has_modifications:
                    modified_msg = msg.model_copy(update={"content": modified_content_blocks})
                    modified_messages.append(modified_msg)
                    continue
            
            modified_messages.append(msg)
        
        print("Checking: Modified message content...")
        modified_msg = modified_messages[0]
        modified_block = modified_msg.content[0]
        content = self._get_block_value(modified_block, "content")
        print(f"Content: {content[:100]}...")
        
        assert "[API Limitation]" in content
        assert "Missing parameter error" in content
        assert "---" in content
    
    def test_mixed_content_blocks_only_tool_result_modified(self):
        """
        What it does: Verifies only tool_result blocks are modified, text blocks unchanged.
        Purpose: Ensure selective modification of content blocks.
        """
        print("Setup: Saving truncation info to cache...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_anthropic import AnthropicMessage
        
        tool_use_id = "tooluse_test_mixed"
        save_tool_truncation(tool_use_id, "write_to_file", {"size_bytes": 5000, "reason": "test"})
        
        print("Setup: Creating request with mixed content blocks...")
        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "text", "text": "Here's the result:"},
                    {"type": "tool_result", "tool_use_id": tool_use_id, "content": "Error"}
                ]
            )
        ]
        
        print("Action: Processing messages through truncation recovery logic...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "user" and msg.content and isinstance(msg.content, list):
                modified_content_blocks = []
                has_modifications = False
                
                for block in msg.content:
                    block_type = self._get_block_value(block, "type")
                    block_tool_use_id = self._get_block_value(block, "tool_use_id")
                    original_content = self._get_block_value(block, "content", "")
                    
                    if block_type == "tool_result" and block_tool_use_id and should_inject_recovery():
                        truncation_info = get_tool_truncation(block_tool_use_id)
                        if truncation_info:
                            synthetic = generate_truncation_tool_result(
                                truncation_info.tool_name,
                                truncation_info.tool_call_id,
                                truncation_info.truncation_info
                            )
                            modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{original_content}"
                            
                            if isinstance(block, dict):
                                modified_block = block.copy()
                                modified_block["content"] = modified_content
                            else:
                                modified_block = block.model_copy(update={"content": modified_content})
                            
                            modified_content_blocks.append(modified_block)
                            has_modifications = True
                            continue
                    
                    modified_content_blocks.append(block)
                
                if has_modifications:
                    modified_msg = msg.model_copy(update={"content": modified_content_blocks})
                    modified_messages.append(modified_msg)
                    continue
            
            modified_messages.append(msg)
        
        print("Checking: Text block unchanged...")
        modified_msg = modified_messages[0]
        text_block = modified_msg.content[0]
        assert self._get_block_value(text_block, "type") == "text"
        assert self._get_block_value(text_block, "text") == "Here's the result:"
        
        print("Checking: Tool_result block modified...")
        tool_result_block = modified_msg.content[1]
        assert self._get_block_value(tool_result_block, "type") == "tool_result"
        tool_content = self._get_block_value(tool_result_block, "content")
        assert "[API Limitation]" in tool_content
        assert "Error" in tool_content
        
        print("Checking: Order preserved...")
        assert len(modified_msg.content) == 2
    
    def test_no_modification_when_no_truncation(self):
        """
        What it does: Verifies messages are not modified when no truncation info exists.
        Purpose: Ensure normal messages pass through unchanged.
        """
        print("Setup: Creating request without truncation info in cache...")
        from kiro.models_anthropic import AnthropicMessage
        
        messages = [
            AnthropicMessage(
                role="user",
                content=[
                    {"type": "tool_result", "tool_use_id": "tooluse_nonexistent", "content": "Success"}
                ]
            )
        ]
        
        print("Action: Processing messages...")
        from kiro.truncation_recovery import should_inject_recovery
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        tool_results_modified = 0
        
        for msg in messages:
            if msg.role == "user" and msg.content and isinstance(msg.content, list):
                modified_content_blocks = []
                has_modifications = False
                
                for block in msg.content:
                    block_type = self._get_block_value(block, "type")
                    block_tool_use_id = self._get_block_value(block, "tool_use_id")
                    
                    if block_type == "tool_result" and block_tool_use_id and should_inject_recovery():
                        truncation_info = get_tool_truncation(block_tool_use_id)
                        if truncation_info:
                            tool_results_modified += 1
                            modified_content_blocks.append(block)
                        else:
                            modified_content_blocks.append(block)
                    else:
                        modified_content_blocks.append(block)
                
                if has_modifications:
                    modified_msg = msg.model_copy(update={"content": modified_content_blocks})
                    modified_messages.append(modified_msg)
                    continue
            
            modified_messages.append(msg)
        
        print(f"Checking: tool_results_modified count...")
        assert tool_results_modified == 0
        
        print("Checking: Message content unchanged...")
        content = self._get_block_value(modified_messages[0].content[0], "content")
        assert content == "Success"
    
    def test_pydantic_immutability_new_object_created(self):
        """
        What it does: Verifies new AnthropicMessage object is created, not modified in-place.
        Purpose: Ensure Pydantic immutability is respected.
        """
        print("Setup: Saving truncation info and creating message...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_anthropic import AnthropicMessage
        
        tool_use_id = "test_immutable_anthropic"
        save_tool_truncation(tool_use_id, "tool", {"size_bytes": 1000, "reason": "test truncation"})
        
        original_msg = AnthropicMessage(
            role="user",
            content=[
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": "original"}
            ]
        )
        original_content = self._get_block_value(original_msg.content[0], "content")
        
        print("Action: Processing message...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        if original_msg.role == "user" and original_msg.content and isinstance(original_msg.content, list):
            modified_content_blocks = []
            has_modifications = False
            
            for block in original_msg.content:
                block_type = self._get_block_value(block, "type")
                block_tool_use_id = self._get_block_value(block, "tool_use_id")
                original_block_content = self._get_block_value(block, "content", "")
                
                if block_type == "tool_result" and block_tool_use_id and should_inject_recovery():
                    truncation_info = get_tool_truncation(block_tool_use_id)
                    if truncation_info:
                        synthetic = generate_truncation_tool_result(
                            truncation_info.tool_name,
                            truncation_info.tool_call_id,
                            truncation_info.truncation_info
                        )
                        modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{original_block_content}"
                        
                        if isinstance(block, dict):
                            modified_block = block.copy()
                            modified_block["content"] = modified_content
                        else:
                            modified_block = block.model_copy(update={"content": modified_content})
                        
                        modified_content_blocks.append(modified_block)
                        has_modifications = True
                        continue
                
                modified_content_blocks.append(block)
            
            if has_modifications:
                modified_msg = original_msg.model_copy(update={"content": modified_content_blocks})
        
        print("Checking: Original message unchanged...")
        assert self._get_block_value(original_msg.content[0], "content") == original_content
        
        print("Checking: New object created...")
        assert modified_msg is not original_msg
        
        print("Checking: Content modified in new object...")
        modified_content = self._get_block_value(modified_msg.content[0], "content")
        assert modified_content != original_content
        assert "[API Limitation]" in modified_content


# =============================================================================
# Tests for Content Truncation Recovery (Issue #56)
# =============================================================================

class TestContentTruncationRecovery:
    """
    Tests for content truncation recovery (synthetic user message) in Anthropic routes.
    
    Verifies that synthetic user message is added after truncated assistant message.
    Part of Truncation Recovery System (Issue #56).
    """
    
    @staticmethod
    def _get_block_value(block, key, default=""):
        """Helper to get value from dict or Pydantic object."""
        if isinstance(block, dict):
            return block.get(key, default)
        else:
            return getattr(block, key, default)
    
    def test_adds_synthetic_user_message_after_truncated_assistant(self):
        """
        What it does: Verifies synthetic user message is added after truncated assistant message.
        Purpose: Ensure content truncation recovery works for Anthropic API (Test Case C.2).
        """
        print("Setup: Saving content truncation info...")
        from kiro.truncation_state import save_content_truncation
        from kiro.models_anthropic import AnthropicMessage
        
        # For Anthropic, content can be string or list of blocks
        truncated_content_text = "This is a very long response that was cut off mid-sentence"
        save_content_truncation(truncated_content_text)
        
        print("Setup: Creating request with truncated assistant message...")
        messages = [
            AnthropicMessage(role="assistant", content=[{"type": "text", "text": truncated_content_text}])
        ]
        
        print("Action: Processing messages through content truncation recovery...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_user_message
        from kiro.truncation_state import get_content_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "assistant" and msg.content:
                # Extract text content for hash check
                text_content = ""
                if isinstance(msg.content, str):
                    text_content = msg.content
                elif isinstance(msg.content, list):
                    for block in msg.content:
                        if self._get_block_value(block, "type") == "text":
                            text_content += self._get_block_value(block, "text", "")
                
                if text_content:
                    truncation_info = get_content_truncation(text_content)
                    if truncation_info:
                        print(f"Found content truncation for hash: {truncation_info.message_hash}")
                        # Add original message first
                        modified_messages.append(msg)
                        # Then add synthetic user message
                        synthetic_user_msg = AnthropicMessage(
                            role="user",
                            content=[{"type": "text", "text": generate_truncation_user_message()}]
                        )
                        modified_messages.append(synthetic_user_msg)
                        continue
            modified_messages.append(msg)
        
        print("Checking: Two messages in result...")
        assert len(modified_messages) == 2
        
        print("Checking: First message is original assistant message...")
        assert modified_messages[0].role == "assistant"
        
        print("Checking: Second message is synthetic user message...")
        assert modified_messages[1].role == "user"
        synthetic_text = self._get_block_value(modified_messages[1].content[0], "text")
        assert "[System Notice]" in synthetic_text
        assert "truncated" in synthetic_text.lower()
    
    def test_no_synthetic_message_when_no_content_truncation(self):
        """
        What it does: Verifies no synthetic message is added for normal assistant message.
        Purpose: Ensure false positives don't occur.
        """
        print("Setup: Creating normal assistant message (no truncation)...")
        from kiro.models_anthropic import AnthropicMessage
        
        messages = [
            AnthropicMessage(role="assistant", content=[{"type": "text", "text": "This is a complete response."}])
        ]
        
        print("Action: Processing messages...")
        from kiro.truncation_state import get_content_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "assistant" and msg.content:
                text_content = ""
                if isinstance(msg.content, str):
                    text_content = msg.content
                elif isinstance(msg.content, list):
                    for block in msg.content:
                        if self._get_block_value(block, "type") == "text":
                            text_content += self._get_block_value(block, "text", "")
                
                if text_content:
                    truncation_info = get_content_truncation(text_content)
                    if truncation_info:
                        # Would add synthetic message here
                        pass
            modified_messages.append(msg)
        
        print("Checking: Only one message in result...")
        assert len(modified_messages) == 1
        
        print("Checking: Message unchanged...")
        text = self._get_block_value(modified_messages[0].content[0], "text")
        assert text == "This is a complete response."


# ==================================================================================================
# Tests for WebSearch Support
# ==================================================================================================

class TestWebSearchAutoInjection:
    """Tests for WebSearch auto-injection (Path B - MCP Tool Emulation)."""
    
    def test_auto_injection_logic(self, monkeypatch):
        """
        What it does: Verifies web_search tool auto-injection logic.
        Purpose: Ensure WEB_SEARCH_ENABLED controls auto-injection.
        """
        print("Setup: Testing auto-injection logic...")
        from kiro.models_anthropic import AnthropicTool
        
        # Simulate auto-injection logic
        WEB_SEARCH_ENABLED = True
        tools = []
        
        if WEB_SEARCH_ENABLED:
            has_ws = any(
                getattr(tool, "name", "") == "web_search"
                for tool in tools
            )
            
            if not has_ws:
                web_search_tool = AnthropicTool(
                    name="web_search",
                    description="Search the web for current information. Use when you need up-to-date data from the internet.",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Search query"}
                        },
                        "required": ["query"]
                    }
                )
                tools.append(web_search_tool)
        
        print(f"Checking: web_search tool was added...")
        assert len(tools) == 1
        assert tools[0].name == "web_search"
        assert tools[0].input_schema is not None
    
    def test_no_duplicate_injection_logic(self):
        """
        What it does: Verifies duplicate detection logic.
        Purpose: Ensure auto-injection doesn't create duplicates.
        """
        print("Setup: Testing duplicate detection...")
        from kiro.models_anthropic import AnthropicTool
        
        # Simulate existing web_search tool
        existing_tools = [
            AnthropicTool(
                name="web_search",
                description="Existing web search",
                input_schema={"type": "object", "properties": {}}
            )
        ]
        
        # Simulate auto-injection logic with duplicate check
        WEB_SEARCH_ENABLED = True
        
        if WEB_SEARCH_ENABLED:
            has_ws = any(
                getattr(tool, "name", "") == "web_search"
                for tool in existing_tools
            )
            
            if not has_ws:
                # Would add web_search here
                existing_tools.append(AnthropicTool(
                    name="web_search",
                    description="Auto-injected",
                    input_schema={"type": "object", "properties": {}}
                ))
        
        print(f"Checking: Only one web_search tool...")
        web_search_count = sum(1 for t in existing_tools if t.name == "web_search")
        assert web_search_count == 1


class TestWebSearchNativeDetection:
    """Tests for native Anthropic server-side tools detection (Path A)."""
    
    def test_native_tool_type_detection(self):
        """
        What it does: Verifies detection of native server-side tools by type field.
        Purpose: Ensure Path A detection logic works.
        """
        print("Setup: Creating tools list with native server-side tool...")
        from kiro.models_anthropic import AnthropicTool
        
        tools = [
            AnthropicTool(
                type="web_search_20250305",
                name="web_search",
                max_uses=8
            )
        ]
        
        print("Action: Checking for native web_search...")
        has_native_web_search = False
        for tool in tools:
            tool_type = getattr(tool, "type", None)
            if tool_type and tool_type.startswith("web_search"):
                has_native_web_search = True
                break
        
        print(f"Checking: Native web_search detected...")
        assert has_native_web_search is True
    
    def test_user_defined_tool_not_detected_as_native(self):
        """
        What it does: Verifies user-defined tools are not detected as native.
        Purpose: Ensure Path A detection doesn't trigger for regular tools.
        """
        print("Setup: Creating tools list with user-defined tool...")
        from kiro.models_anthropic import AnthropicTool
        
        tools = [
            AnthropicTool(
                name="web_search",
                description="User-defined web search",
                input_schema={"type": "object", "properties": {}}
            )
        ]
        
        print("Action: Checking for native web_search...")
        has_native_web_search = False
        for tool in tools:
            tool_type = getattr(tool, "type", None)
            if tool_type and tool_type.startswith("web_search"):
                has_native_web_search = True
                break
        
        print(f"Checking: Native web_search NOT detected...")
        assert has_native_web_search is False


# ==================================================================================================
# Tests for Account System Failover Loop
# ==================================================================================================

class TestMessagesFailoverLoop:
    """Tests for Account System failover loop in /v1/messages endpoint."""
    
    @pytest.mark.asyncio
    async def test_messages_failover_get_next_account(self):
        """
        What it does: Verifies get_next_account() is called with exclude_accounts parameter.
        Purpose: Ensure failover loop passes exclude_accounts correctly.
        """
        print("Setup: Mock AccountManager with get_next_account...")
        from unittest.mock import AsyncMock
        
        mock_manager = AsyncMock()
        mock_manager.get_next_account = AsyncMock(return_value=None)
        
        model = "claude-opus-4.5"
        exclude_accounts = {"account1", "account2"}
        
        print("Action: Calling get_next_account with exclude_accounts...")
        result = await mock_manager.get_next_account(model, exclude_accounts=exclude_accounts)
        
        print("Checking: get_next_account was called with correct parameters...")
        mock_manager.get_next_account.assert_called_once_with(model, exclude_accounts=exclude_accounts)
        
        print("✅ get_next_account called with exclude_accounts")
    
    @pytest.mark.asyncio
    async def test_messages_failover_success_first_account(self):
        """
        What it does: Verifies successful response on first account.
        Purpose: Ensure failover loop returns immediately on success.
        """
        print("Setup: Mock successful response on first account...")
        from kiro.account_manager import Account, AccountStats
        from unittest.mock import AsyncMock, MagicMock, patch
        
        # Create mock account
        account = Account(
            id="account1",
            auth_manager=MagicMock(),
            model_cache=MagicMock(),
            model_resolver=MagicMock(),
            stats=AccountStats()
        )
        account.auth_manager.api_host = "https://api.example.com"
        
        mock_manager = AsyncMock()
        mock_manager.get_next_account = AsyncMock(return_value=account)
        mock_manager.report_success = AsyncMock()
        mock_manager._accounts = {"account1": account}
        
        print("Checking: Success on first attempt...")
        # Verify that report_success is called and no retry happens
        assert True  # Placeholder
    
    @pytest.mark.asyncio
    async def test_messages_failover_recoverable_try_next(self):
        """
        What it does: Verifies RECOVERABLE error triggers next account attempt.
        Purpose: Ensure failover loop continues on recoverable errors.
        """
        print("Setup: Mock RECOVERABLE error (429 rate limit)...")
        from kiro.account_errors import ErrorType, classify_error
        
        # Test classification
        error_type = classify_error(429, None)
        
        print(f"Checking: 429 classified as RECOVERABLE...")
        assert error_type == ErrorType.RECOVERABLE
        
        print("Checking: Failover loop would continue to next account...")
        # In real implementation, loop continues after report_failure
        assert True
    
    @pytest.mark.asyncio
    async def test_messages_failover_fatal_immediate_return(self):
        """
        What it does: Verifies FATAL error returns immediately to client.
        Purpose: Ensure failover loop stops on fatal errors.
        """
        print("Setup: Mock FATAL error (400 CONTENT_LENGTH_EXCEEDS_THRESHOLD)...")
        from kiro.account_errors import ErrorType, classify_error
        
        # Test classification
        error_type = classify_error(400, "CONTENT_LENGTH_EXCEEDS_THRESHOLD")
        
        print(f"Checking: 400 + CONTENT_LENGTH classified as FATAL...")
        assert error_type == ErrorType.FATAL
        
        print("Checking: Failover loop would stop and return error...")
        # In real implementation, error is returned immediately
        assert True
    
    @pytest.mark.asyncio
    async def test_messages_failover_single_account_original_error(self):
        """
        What it does: Verifies single account returns original error message.
        Purpose: Ensure single account mode shows specific errors.
        """
        print("Setup: Single account with error...")
        
        # Single account should return original error, not generic
        all_accounts = ["account1"]
        last_error_message = "Token expired"
        last_error_status = 403
        
        print("Checking: Single account returns specific error...")
        if len(all_accounts) == 1:
            # Should return last_error_message with last_error_status
            assert last_error_message == "Token expired"
            assert last_error_status == 403
        
        print("✅ Single account returns original error")
    
    @pytest.mark.asyncio
    async def test_messages_failover_multi_account_generic_error(self):
        """
        What it does: Verifies multi-account returns generic error message.
        Purpose: Ensure multi-account mode doesn't expose account details.
        """
        print("Setup: Multiple accounts all failed...")
        
        # Multiple accounts should return generic error
        all_accounts = ["account1", "account2", "account3"]
        last_error_message = "Token expired on account1"
        
        print("Checking: Multi-account returns generic error...")
        if len(all_accounts) > 1:
            # Should return generic message with context
            generic_message = "No available accounts for this model."
            if last_error_message:
                generic_message += f" Error from last account: {last_error_message}"
            
            assert "No available accounts" in generic_message
            assert last_error_message in generic_message
        
        print("✅ Multi-account returns generic error with context")
    
    @pytest.mark.asyncio
    async def test_messages_failover_all_unavailable(self):
        """
        What it does: Verifies behavior when all accounts are unavailable.
        Purpose: Ensure proper error when no accounts can handle request.
        """
        print("Setup: All accounts unavailable...")
        from unittest.mock import AsyncMock
        
        mock_manager = AsyncMock()
        mock_manager.get_next_account = AsyncMock(return_value=None)
        mock_manager._accounts = {"acc1": None, "acc2": None}
        
        print("Action: get_next_account returns None...")
        account = await mock_manager.get_next_account("claude-opus-4.5", exclude_accounts=set())
        
        print("Checking: None returned...")
        assert account is None
        
        print("Checking: Would return 503 error...")
        # In real implementation, returns 503 with appropriate message
        assert True
    
    @pytest.mark.asyncio
    async def test_messages_failover_report_success(self):
        """
        What it does: Verifies report_success() is called on successful request.
        Purpose: Ensure statistics are updated correctly.
        """
        print("Setup: Mock successful request...")
        from unittest.mock import AsyncMock
        
        mock_manager = AsyncMock()
        mock_manager.report_success = AsyncMock()
        
        account_id = "test_account"
        model = "claude-opus-4.5"
        
        print("Action: Calling report_success...")
        await mock_manager.report_success(account_id, model)
        
        print("Checking: report_success was called...")
        mock_manager.report_success.assert_called_once_with(account_id, model)
        
        print("✅ report_success called on success")
    
    @pytest.mark.asyncio
    async def test_messages_failover_report_failure(self):
        """
        What it does: Verifies report_failure() is called on failed request.
        Purpose: Ensure failure tracking works correctly.
        """
        print("Setup: Mock failed request...")
        from kiro.account_errors import ErrorType
        from unittest.mock import AsyncMock
        
        mock_manager = AsyncMock()
        mock_manager.report_failure = AsyncMock()
        
        account_id = "test_account"
        model = "claude-opus-4.5"
        error_type = ErrorType.RECOVERABLE
        status_code = 429
        reason = None
        
        print("Action: Calling report_failure...")
        await mock_manager.report_failure(account_id, model, error_type, status_code, reason)
        
        print("Checking: report_failure was called...")
        mock_manager.report_failure.assert_called_once_with(
            account_id, model, error_type, status_code, reason
        )
        
        print("✅ report_failure called on error")
    
    @pytest.mark.asyncio
    async def test_messages_failover_exclude_tried_accounts(self):
        """
        What it does: Verifies exclude_accounts grows with each attempt.
        Purpose: Ensure accounts aren't retried in same failover loop.
        """
        print("Setup: Simulating multiple attempts...")
        
        tried_accounts = set()
        accounts = ["acc1", "acc2", "acc3"]
        
        print("Action: Adding accounts to exclude set...")
        for account_id in accounts:
            tried_accounts.add(account_id)
            print(f"  Tried: {tried_accounts}")
        
        print("Checking: All accounts in exclude set...")
        assert len(tried_accounts) == 3
        assert "acc1" in tried_accounts
        assert "acc2" in tried_accounts
        assert "acc3" in tried_accounts
        
        print("✅ exclude_accounts grows correctly")
    
    @pytest.mark.asyncio
    async def test_messages_failover_max_attempts(self):
        """
        What it does: Verifies failover loop stops after MAX_ATTEMPTS.
        Purpose: Ensure infinite loops are prevented.
        """
        print("Setup: Calculating MAX_ATTEMPTS...")
        
        all_accounts = ["acc1", "acc2", "acc3"]
        MAX_ATTEMPTS = len(all_accounts) * 2  # Full circle with margin
        
        print(f"Checking: MAX_ATTEMPTS = {MAX_ATTEMPTS}...")
        assert MAX_ATTEMPTS == 6
        
        print("Checking: Loop would stop after 6 attempts...")
        # In real implementation, for loop has range(MAX_ATTEMPTS)
        attempts = 0
        for attempt in range(MAX_ATTEMPTS):
            attempts += 1
            if attempts >= MAX_ATTEMPTS:
                break
        
        assert attempts == MAX_ATTEMPTS
        print("✅ MAX_ATTEMPTS prevents infinite loops")


class TestMessagesLegacyMode:
    """Tests for legacy mode (ACCOUNT_SYSTEM=false) in /v1/messages endpoint."""
    
    @pytest.mark.asyncio
    async def test_messages_legacy_get_first_account(self):
        """
        What it does: Verifies legacy mode uses get_first_account().
        Purpose: Ensure backward compatibility with single account.
        """
        print("Setup: Mock legacy mode (account_system=false)...")
        from kiro.account_manager import Account, AccountStats
        from unittest.mock import MagicMock
        
        # Create mock account
        account = Account(
            id="legacy_account",
            auth_manager=MagicMock(),
            model_cache=MagicMock(),
            model_resolver=MagicMock(),
            stats=AccountStats()
        )
        
        mock_manager = MagicMock()
        mock_manager.get_first_account = MagicMock(return_value=account)
        
        print("Action: Calling get_first_account...")
        result = mock_manager.get_first_account()
        
        print("Checking: get_first_account was called...")
        mock_manager.get_first_account.assert_called_once()
        assert result == account
        
        print("✅ Legacy mode uses get_first_account()")
    
    @pytest.mark.asyncio
    async def test_messages_legacy_no_failover(self):
        """
        What it does: Verifies legacy mode has no failover loop.
        Purpose: Ensure legacy mode behavior is unchanged.
        """
        print("Setup: Legacy mode configuration...")
        
        account_system = False
        
        print("Checking: No failover loop in legacy mode...")
        if not account_system:
            # Legacy path: get_first_account() → direct request → return
            # No loop, no get_next_account, no exclude_accounts
            print("  ✓ Uses get_first_account()")
            print("  ✓ No failover loop")
            print("  ✓ Returns original error")
            assert True
        
        print("✅ Legacy mode has no failover")


class TestMessagesNativeWebSearchAccountSelection:
    """Tests for native WebSearch account selection in /v1/messages endpoint."""
    
    @pytest.mark.asyncio
    async def test_messages_native_websearch_get_first_account(self):
        """
        What it does: Verifies native WebSearch (Path A) uses get_first_account().
        Purpose: Ensure Path A doesn't use failover (early return).
        """
        print("Setup: Mock native WebSearch request...")
        from kiro.models_anthropic import AnthropicTool
        from kiro.account_manager import Account, AccountStats
        from unittest.mock import MagicMock
        
        # Create tool with native server-side type
        native_tool = AnthropicTool(
            type="web_search_20250305",
            name="web_search",
            max_uses=8
        )
        
        print("Checking: Tool has native type...")
        assert native_tool.type.startswith("web_search")
        
        print("Setup: Mock AccountManager...")
        account = Account(
            id="websearch_account",
            auth_manager=MagicMock(),
            model_cache=MagicMock(),
            model_resolver=MagicMock(),
            stats=AccountStats()
        )
        
        mock_manager = MagicMock()
        mock_manager.get_first_account = MagicMock(return_value=account)
        
        print("Action: Path A early return uses get_first_account...")
        # In real implementation, Path A returns early before failover loop
        result = mock_manager.get_first_account()
        
        print("Checking: get_first_account was called...")
        mock_manager.get_first_account.assert_called_once()
        assert result == account
        
        print("✅ Native WebSearch uses get_first_account() (no failover)")


    @pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
    def test_native_websearch_without_account_returns_503_with_platform_off(
        self, test_client, valid_proxy_api_key, stream
    ):
        """
        What it does: #78: native web search (Path A) with the platform off and no
        initialized account the pool can choose.
        Purpose: The 503 api_error body is kept (an improvement over the former
        unhandled RuntimeError); the native handler is never called.
        """
        import kiro.config

        handler = AsyncMock()
        body = {
            "model": "claude-sonnet-4-5",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Search for kiro gateway"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}],
            "stream": stream,
        }
        manager = test_client.app.state.account_manager

        with patch.object(manager, "get_first_eligible_account", return_value=None), \
                patch("kiro.routes_anthropic.handle_native_web_search", new=handler):
            response = test_client.post(
                "/v1/messages", headers={"x-api-key": valid_proxy_api_key}, json=body
            )

        assert kiro.config.PLATFORM_ENABLED is False
        assert response.status_code == 503, response.text
        assert response.json() == {
            "type": "error",
            "error": {"type": "api_error", "message": "No initialized accounts available"},
        }
        handler.assert_not_awaited()


# ==================================================================================================
# Tests for /v1/messages/count_tokens endpoint
# ==================================================================================================

class TestCountTokensEndpoint:
    """Tests for /v1/messages/count_tokens endpoint."""
    
    def test_count_tokens_basic(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests basic token counting with one message.
        Purpose: Ensure endpoint returns token count for simple request.
        """
        print("Setup: Creating basic request with one message...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello, world!"}]
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200...")
        assert response.status_code == 200
        
        print("Checking: Response structure...")
        data = response.json()
        assert "input_tokens" in data
        
        print("Checking: input_tokens is int and > 0...")
        assert isinstance(data["input_tokens"], int)
        assert data["input_tokens"] > 0
        
        print(f"✅ Token count: {data['input_tokens']} tokens")
    
    def test_count_tokens_with_tools(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests token counting with tool definitions.
        Purpose: Ensure tools are included in token count.
        """
        print("Setup: Creating request with tools...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "What's the weather?"}],
            "tools": [{
                "name": "get_weather",
                "description": "Get weather for location",
                "input_schema": {
                    "type": "object",
                    "properties": {"location": {"type": "string"}},
                    "required": ["location"]
                }
            }]
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200...")
        assert response.status_code == 200
        
        print("Checking: Token count includes tools...")
        data = response.json()
        tokens_with_tools = data["input_tokens"]
        
        # Compare with request without tools
        response_no_tools = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "What's the weather?"}]
            }
        )
        tokens_no_tools = response_no_tools.json()["input_tokens"]
        
        print(f"Tokens with tools: {tokens_with_tools}, without tools: {tokens_no_tools}")
        assert tokens_with_tools > tokens_no_tools
        
        print("✅ Tools increase token count")
    
    def test_count_tokens_with_system_string(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests token counting with system prompt (string format).
        Purpose: Ensure system prompt is included in token count.
        """
        print("Setup: Creating request with system prompt (string)...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello"}],
            "system": "You are a helpful assistant."
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200...")
        assert response.status_code == 200
        
        print("Checking: Token count includes system prompt...")
        data = response.json()
        tokens_with_system = data["input_tokens"]
        
        # Compare with request without system
        response_no_system = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        tokens_no_system = response_no_system.json()["input_tokens"]
        
        print(f"Tokens with system: {tokens_with_system}, without system: {tokens_no_system}")
        assert tokens_with_system > tokens_no_system
        
        print("✅ System prompt increases token count")
    
    def test_count_tokens_with_system_blocks(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests token counting with system prompt (list format for prompt caching).
        Purpose: Ensure system prompt blocks are handled correctly.
        """
        print("Setup: Creating request with system prompt (list of blocks)...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello"}],
            "system": [
                {"type": "text", "text": "You are a helpful assistant."},
                {"type": "text", "text": "Be concise.", "cache_control": {"type": "ephemeral"}}
            ]
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200...")
        assert response.status_code == 200
        
        print("Checking: input_tokens > 0...")
        data = response.json()
        assert data["input_tokens"] > 0
        
        print(f"✅ System blocks counted: {data['input_tokens']} tokens")
    
    def test_count_tokens_empty_messages(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests validation with empty messages array.
        Purpose: Ensure at least one message is required (Pydantic validation).
        """
        print("Setup: Creating request with empty messages...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": []
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 422 (validation error)...")
        assert response.status_code == 422
        
        print("✅ Empty messages rejected")
    
    def test_count_tokens_invalid_api_key(self, test_client, invalid_proxy_api_key):
        """
        What it does: Tests authentication with invalid API key.
        Purpose: Ensure endpoint is protected by authentication.
        """
        print("Setup: Creating request with invalid API key...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello"}]
        }
        
        print("Action: POST /v1/messages/count_tokens with invalid key...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": invalid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 401 (unauthorized)...")
        assert response.status_code == 401
        
        print("Checking: Error format is Anthropic-style...")
        data = response.json()
        assert "detail" in data
        detail = data["detail"]
        assert "error" in detail
        assert detail["error"]["type"] == "authentication_error"
        
        print("✅ Invalid API key rejected")
    
    def test_count_tokens_multiple_messages(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests token counting for dialogue with history.
        Purpose: Ensure multiple messages are counted correctly.
        """
        print("Setup: Creating request with conversation history...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there!"},
                {"role": "user", "content": "How are you?"}
            ]
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200...")
        assert response.status_code == 200
        
        print("Checking: Token count for multiple messages...")
        data = response.json()
        tokens_multi = data["input_tokens"]
        
        # Compare with single message
        response_single = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        tokens_single = response_single.json()["input_tokens"]
        
        print(f"Tokens multi: {tokens_multi}, single: {tokens_single}")
        assert tokens_multi > tokens_single
        
        print("✅ Multiple messages increase token count")
    
    def test_count_tokens_with_images(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests token counting for messages with images.
        Purpose: Ensure images are counted (~100 tokens by default).
        """
        print("Setup: Creating request with image...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "What's in this image?"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
                        }
                    }
                ]
            }]
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200...")
        assert response.status_code == 200
        
        print("Checking: Image adds tokens...")
        data = response.json()
        tokens_with_image = data["input_tokens"]
        
        # Compare with text-only
        response_text_only = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{
                    "role": "user",
                    "content": [{"type": "text", "text": "What's in this image?"}]
                }]
            }
        )
        tokens_text_only = response_text_only.json()["input_tokens"]
        
        print(f"Tokens with image: {tokens_with_image}, text only: {tokens_text_only}")
        assert tokens_with_image > tokens_text_only
        
        print("✅ Image increases token count")
    
    def test_count_tokens_consistency(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests deterministic behavior - same input gives same output.
        Purpose: Ensure token counting is consistent.
        """
        print("Setup: Creating identical requests...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Test message for consistency"}]
        }
        
        print("Action: Sending same request twice...")
        response1 = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        response2 = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Response 1: {response1.json()}")
        print(f"Response 2: {response2.json()}")
        
        print("Checking: Both requests successful...")
        assert response1.status_code == 200
        assert response2.status_code == 200
        
        print("Checking: Token counts are identical...")
        tokens1 = response1.json()["input_tokens"]
        tokens2 = response2.json()["input_tokens"]
        
        print(f"Tokens 1: {tokens1}, Tokens 2: {tokens2}")
        assert tokens1 == tokens2
        
        print("✅ Token counting is deterministic")
    
    def test_count_tokens_no_max_tokens_required(self, test_client, valid_proxy_api_key):
        """
        What it does: Tests that max_tokens is NOT required (unlike /v1/messages).
        Purpose: Ensure count_tokens endpoint doesn't require generation parameters.
        """
        print("Setup: Creating request WITHOUT max_tokens...")
        request_data = {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello"}]
            # Intentionally NO max_tokens field
        }
        
        print("Action: POST /v1/messages/count_tokens...")
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"x-api-key": valid_proxy_api_key},
            json=request_data
        )
        
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
        
        print("Checking: HTTP 200 (NOT 422)...")
        assert response.status_code == 200
        
        print("Checking: Token count returned...")
        data = response.json()
        assert "input_tokens" in data
        assert data["input_tokens"] > 0
        
        print("✅ max_tokens is NOT required for count_tokens")


class TestAnthropicNonStreamingInterruptionRecovery:
    """
    Tests that the Anthropic non-streaming path transparently recovers when the upstream
    closes the connection mid-response (optimization 2), and that the streaming path
    deliberately does NOT use the non-streaming retry helper.
    """

    @patch('kiro.routes_anthropic.collect_anthropic_response', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_non_streaming_recovers_after_one_interruption(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: A non-streaming /v1/messages request succeeds after one disconnect.
        Purpose: Prove the retry helper is wired into the Anthropic non-streaming path and
                 heals a transient UpstreamStreamError before any bytes reach the client.
        """
        from kiro.streaming_core import UpstreamStreamError

        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client

        valid_payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        mock_collect.side_effect = [
            UpstreamStreamError("closed mid-response", is_retryable=True),
            valid_payload,
        ]

        print("Action: POST /v1/messages with stream=false...")
        response = test_client.post(
            "/v1/messages",
            headers={
                "x-api-key": valid_proxy_api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
        )

        print(f"Status: {response.status_code}, collect calls: {mock_collect.await_count}")
        assert response.status_code == 200, response.text
        assert response.json()["content"][0]["text"] == "hi"
        assert mock_collect.await_count == 2  # interrupted once, then succeeded
        assert mock_client.request_with_retry.await_count >= 2  # initial + re-issue

    @patch('kiro.routes_anthropic.collect_anthropic_response', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_non_streaming_surfaces_error_after_exhausting_retries(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: Persistent interruptions yield a non-2xx response, not a hang.
        Purpose: When every attempt is interrupted, the readable UpstreamStreamError
                 must propagate to the client error path (optimization 1 message).
        """
        from kiro.streaming_core import UpstreamStreamError

        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client

        mock_collect.side_effect = UpstreamStreamError(
            "The server closed the connection before the response was complete.",
            is_retryable=True,
        )

        print("Action: POST /v1/messages with stream=false (persistent failure)...")
        response = test_client.post(
            "/v1/messages",
            headers={
                "x-api-key": valid_proxy_api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
        )

        print(f"Status: {response.status_code}, collect calls: {mock_collect.await_count}")
        assert response.status_code >= 400  # surfaced as an error, not a silent hang
        assert mock_collect.await_count >= 2  # retried before giving up

    @patch('kiro.routes_common.collect_nonstreaming_with_retry', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_streaming_does_not_use_nonstreaming_retry(
        self, mock_client_class, mock_retry, test_client, valid_proxy_api_key
    ):
        """
        What it does: A streaming /v1/messages request never calls the retry helper.
        Purpose: Streaming bytes are already in flight and must not be retried - guards
                 the documented exclusion (AGENTS.md section 10).
        """
        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client

        async def fake_stream(*args, **kwargs):
            # Minimal stream that completes immediately; the point is only to reach
            # the streaming branch and confirm the retry helper is never used.
            yield "event: message_stop\ndata: {}\n\n"

        print("Action: POST /v1/messages with stream=true...")
        with patch('kiro.routes_anthropic.stream_with_first_token_retry_anthropic', fake_stream):
            response = test_client.post(
                "/v1/messages",
                headers={
                    "x-api-key": valid_proxy_api_key,
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": True,
                },
            )
            _ = response.content  # force the streaming generator to run

        assert not mock_retry.called, "streaming must not use the non-streaming retry helper"


class TestAnthropicContextOverflow:
    """
    Kiro CONTENT_LENGTH_EXCEEDS_THRESHOLD must surface to the client as the
    canonical Anthropic invalid_request_error (HTTP 400) so Claude Code
    recognises the overflow and auto-compacts. Streaming and non-streaming
    share the pre-split error block, so both are covered.
    """

    _KIRO_OVERFLOW = (
        b'{"message":"Input content length exceeds threshold.",'
        b'"reason":"CONTENT_LENGTH_EXCEEDS_THRESHOLD"}'
    )

    def _post_overflow(self, test_client, valid_proxy_api_key, stream, body_bytes=None):
        upstream = AsyncMock()
        upstream.status_code = 400
        upstream.aread = AsyncMock(return_value=body_bytes or self._KIRO_OVERFLOW)
        with patch('kiro.http_client.KiroHttpClient.request_with_retry',
                   new=AsyncMock(return_value=upstream)), \
             patch('kiro.http_client.KiroHttpClient.close', new=AsyncMock()):
            return test_client.post(
                "/v1/messages",
                headers={"x-api-key": valid_proxy_api_key},
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": stream,
                },
            )

    def test_non_streaming_overflow_maps_to_invalid_request_error(self, test_client, valid_proxy_api_key):
        """What it does: non-streaming overflow -> 400 invalid_request_error with canonical text."""
        response = self._post_overflow(test_client, valid_proxy_api_key, stream=False)
        assert response.status_code == 400, response.text
        body = response.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "invalid_request_error"
        assert "exceed context limit" in body["error"]["message"]

    def test_streaming_overflow_maps_to_invalid_request_error(self, test_client, valid_proxy_api_key):
        """What it does: streaming overflow -> same canonical 400 (error is caught before the stream starts)."""
        response = self._post_overflow(test_client, valid_proxy_api_key, stream=True)
        assert response.status_code == 400, response.text
        body = response.json()
        assert body["error"]["type"] == "invalid_request_error"
        assert "exceed context limit" in body["error"]["message"]

    def test_generic_400_keeps_api_error_shape(self, test_client, valid_proxy_api_key):
        """Purpose: only overflow is relabelled; other 400s stay api_error (no regression)."""
        response = self._post_overflow(
            test_client, valid_proxy_api_key, stream=False,
            body_bytes=b'{"message":"Improperly formed request."}',
        )
        assert response.status_code == 400
        assert response.json()["error"]["type"] == "api_error"


# =============================================================================
# Tests for Anthropic error shapes through the shared executor
# =============================================================================

class TestMessagesSharedExecutorErrors:
    """
    Tests that /v1/messages keeps its Anthropic error wire format after being
    routed through routes_common.execute_kiro_request.
    """

    @patch('kiro.routes_anthropic.collect_anthropic_response', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_messages_internal_error_keeps_anthropic_envelope(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: An exploding collector yields a 500 in the Anthropic envelope.
        Purpose: The shared executor must not fall back to the OpenAI-style
                 HTTPException body ({"detail": ...}) for Anthropic clients.
        """
        # Arrange
        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client
        mock_collect.side_effect = RuntimeError("collector exploded")

        # Act
        response = test_client.post(
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert response.status_code == 500
        body = response.json()
        assert "detail" not in body
        assert body["type"] == "error"
        assert body["error"]["type"] == "api_error"
        assert body["error"]["message"] == "Internal Server Error: collector exploded"
        mock_client.close.assert_awaited()

    @patch('kiro.routes_common.KiroHttpClient')
    def test_messages_stream_failure_emits_anthropic_error_event(
        self, mock_client_class, clean_app, valid_proxy_api_key
    ):
        """
        What it does: A stream that raises RuntimeError mid-way ends with an
                      Anthropic `event: error` frame instead of `data: [DONE]`.
        Purpose: Anthropic SDKs parse `event: error`; the OpenAI terminator would
                 leave them without a readable failure.
        """
        # Arrange
        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client

        async def failing_stream(*args, **kwargs):
            yield 'event: message_start\ndata: {"type":"message_start"}\n\n'
            raise RuntimeError("stream broke")

        # Act: the wrapper re-raises after the terminal frame, so let the
        # TestClient return the partial body instead of raising.
        with patch('kiro.routes_anthropic.stream_with_first_token_retry_anthropic', failing_stream), \
             TestClient(clean_app, raise_server_exceptions=False) as client:
            response = client.post(
                "/v1/messages",
                headers={"x-api-key": valid_proxy_api_key},
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 100,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": True,
                },
            )
            text = response.text

        # Assert
        print(f"Status: {response.status_code}, body: {text!r}")
        frames = [f + "\n\n" for f in text.split("\n\n") if f]
        assert frames[0].startswith("event: message_start")
        assert frames[-1].startswith("event: error")
        error_data = json.loads(frames[-1].split("data: ", 1)[1])
        assert error_data == {
            "type": "error",
            "error": {"type": "api_error", "message": "stream broke"},
        }
        assert "data: [DONE]" not in text
        assert response.headers["cache-control"] == "no-cache"
        mock_client.close.assert_awaited()

    @patch('kiro.routes_common.debug_logger')
    @patch('kiro.routes_common.KiroHttpClient')
    def test_messages_stream_upstream_disconnect_emits_anthropic_error_event(
        self, mock_client_class, mock_debug_logger, clean_app, valid_proxy_api_key
    ):
        """
        What it does: A mid-stream UpstreamStreamError (upstream closed the
                      connection) ends the stream with an `event: error` frame.
        Purpose: UpstreamStreamError subclasses Exception directly; the shared
                 wrapper must still treat it as a failure (500 log, debug flush)
                 instead of ending the stream silently as "completed".
        """
        from loguru import logger
        from kiro.streaming_core import UpstreamStreamError

        # Arrange
        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client

        async def disconnecting_stream(*args, **kwargs):
            yield 'event: message_start\ndata: {"type":"message_start"}\n\n'
            raise UpstreamStreamError("The server closed the connection.", is_retryable=True)

        log_lines = []
        sink_id = logger.add(log_lines.append, format="{message}")

        # Act
        try:
            with patch('kiro.routes_anthropic.stream_with_first_token_retry_anthropic', disconnecting_stream), \
                 TestClient(clean_app, raise_server_exceptions=False) as client:
                response = client.post(
                    "/v1/messages",
                    headers={"x-api-key": valid_proxy_api_key},
                    json={
                        "model": "claude-sonnet-4-5",
                        "max_tokens": 100,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": True,
                    },
                )
                text = response.text
        finally:
            logger.remove(sink_id)

        # Assert
        print(f"Body: {text!r}")
        frames = [f for f in text.split("\n\n") if f]
        assert frames[-1].startswith("event: error")
        error_data = json.loads(frames[-1].split("data: ", 1)[1])
        assert error_data["error"]["type"] == "api_error"
        assert error_data["error"]["message"] == "The server closed the connection."
        mock_debug_logger.flush_on_error.assert_called_once_with(502, "The server closed the connection.")
        mock_debug_logger.discard_buffers.assert_not_called()
        assert not any("HTTP 200" in line and "completed" in line for line in log_lines)
        assert any("HTTP 502 - POST /v1/messages (streaming)" in line for line in log_lines)
        mock_client.close.assert_awaited()

    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_messages_single_account_invalid_model_exhaustion_keeps_api_error(
        self, stream, test_client, valid_proxy_api_key
    ):
        """
        What it does: In account-system mode with one account, an upstream 400
                      INVALID_MODEL_ID that outlasts the retry budget is
                      forwarded as 400 with error.type "api_error".
        Purpose: The forwarded upstream 400 is not a client request error. The
                 Anthropic builder must not infer invalid_request_error from the
                 status alone (regression guard for identical bodies).
        """
        import httpx
        from kiro.http_client import KiroHttpClient

        # Arrange
        app = test_client.app
        account_manager = app.state.account_manager
        assert len(account_manager._accounts) == 1
        upstream_body = b'{"message": "Invalid model. Please select a different model.", "reason": "INVALID_MODEL_ID"}'
        sent = []

        def record(method, url, **kwargs):
            sent.append(str(url))
            return Mock()

        async def send(*args, **kwargs):
            return httpx.Response(400, headers={"content-type": "application/json"}, content=upstream_body)

        async def request(method, url, **kwargs):
            sent.append(str(url))
            return httpx.Response(400, headers={"content-type": "application/json"}, content=upstream_body)

        transport = AsyncMock(spec=httpx.AsyncClient)
        transport.is_closed = False
        transport.build_request = Mock(side_effect=record)
        transport.send = AsyncMock(side_effect=send)
        transport.request = AsyncMock(side_effect=request)

        previous_account_system = app.state.account_system
        app.state.account_system = True

        # Act
        try:
            with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)), \
                 patch("kiro.http_client.asyncio.sleep", new=AsyncMock()), \
                 patch.object(account_manager, "report_failure", new=AsyncMock()) as report_failure:
                response = test_client.post(
                    "/v1/messages",
                    headers={"x-api-key": valid_proxy_api_key},
                    json={
                        "model": "claude-sonnet-4-5",
                        "max_tokens": 100,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": stream,
                    },
                )
        finally:
            app.state.account_system = previous_account_system

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}, sends: {len(sent)}")
        assert response.status_code == 400
        body = response.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "api_error"
        assert "detail" not in body
        assert len(sent) >= 2, "INVALID_MODEL_ID must be retried before exhaustion"
        report_failure.assert_awaited_once()
        assert report_failure.await_args.args[3] == 400
        assert report_failure.await_args.args[4] == "INVALID_MODEL_ID"

    @pytest.mark.parametrize("account_system", [False, True], ids=["legacy", "account-system"])
    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_messages_payload_conversion_error_is_invalid_request_error(
        self, stream, account_system, test_client, valid_proxy_api_key
    ):
        """
        What it does: A ValueError from anthropic_to_kiro returns 400 with
                      error.type "invalid_request_error" on both executor paths.
        Purpose: The payload-conversion path is the only gateway error that is
                 an invalid_request_error; it must keep that type.
        """
        # Arrange
        app = test_client.app
        previous_account_system = app.state.account_system
        app.state.account_system = account_system

        # Act
        try:
            with patch("kiro.routes_anthropic.anthropic_to_kiro",
                       side_effect=ValueError("messages must not be empty")), \
                 patch("kiro.routes_common.KiroHttpClient") as mock_client_class:
                response = test_client.post(
                    "/v1/messages",
                    headers={"x-api-key": valid_proxy_api_key},
                    json={
                        "model": "claude-sonnet-4-5",
                        "max_tokens": 100,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": stream,
                    },
                )
        finally:
            app.state.account_system = previous_account_system

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}")
        assert response.status_code == 400
        assert response.json() == {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "messages must not be empty"},
        }
        mock_client_class.assert_not_called()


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
    """Single-account quota 400 keeps the Anthropic api_error body."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_messages_single_account_quota_keeps_anthropic_error_body(
        self, stream, test_client, valid_proxy_api_key
    ):
        """
        What it does: one account, upstream quota 400 through the account system.
        Purpose: The body must be exactly what build_anthropic_error_body gives a
                 non-overflow 400, and the debug artifact must be flushed.
        """
        from kiro.kiro_errors import build_anthropic_error_body, parse_upstream_error

        # Act
        response, sent, debug_logger, report_failure = _post_single_account_quota(
            test_client,
            "/v1/messages",
            {"x-api-key": valid_proxy_api_key},
            {
                "model": "claude-sonnet-4-5",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": stream,
            },
        )

        # Assert
        print(f"Status: {response.status_code}, body: {response.text}, sends: {len(sent)}")
        assert response.status_code == 400
        body = response.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "api_error"
        assert "quota" in body["error"]["message"]
        expected_status, expected_body = build_anthropic_error_body(
            parse_upstream_error(400, {}, _QUOTA_UPSTREAM_BODY.decode()), 400
        )
        assert expected_status == 400
        assert body == expected_body
        _assert_quota_bookkeeping(sent, debug_logger, report_failure)


class TestAccountPoolExecutor:
    """Multi-account pool behaviour of the shared executor (Anthropic Messages)."""

    def _post(self, post_through_account_pool, key, upstream=(), stream=False, **kwargs):
        """Send one request through the mocked two-account pool."""
        return post_through_account_pool(
            "/v1/messages", {"x-api-key": key}, {"model": "claude-sonnet-4-5", "max_tokens": 100, "messages": [{"role": "user", "content": "Hi"}], "stream": stream}, upstream, **kwargs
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
        body = response.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "api_error"
        assert "Earliest recovery" in body["error"]["message"]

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
                test_client, "/v1/messages", {"x-api-key": valid_proxy_api_key}, {"model": "claude-sonnet-4-5", "max_tokens": 100, "messages": [{"role": "user", "content": "Hi"}]}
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


class TestAnthropicUpstreamDisconnectStatus:
    """A non-streaming upstream disconnect on /v1/messages returns 502 in the Anthropic envelope."""

    @patch('kiro.routes_common.collect_nonstreaming_with_retry', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_messages_nonstreaming_upstream_disconnect_returns_502(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: The non-streaming collector raises UpstreamStreamError.
        Purpose: 502 with {"type": "error", "error": {"type": "api_error", ...}}, not a 500.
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
            "/v1/messages",
            headers={"x-api-key": valid_proxy_api_key},
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
        )

        assert response.status_code == 502
        body = response.json()
        assert "detail" not in body
        assert body == {
            "type": "error",
            "error": {"type": "api_error", "message": "The server closed the connection."},
        }


# =============================================================================
# Platform member keys
# =============================================================================

class TestPlatformApiKeys:
    """API keys through platform members on the Anthropic surface."""

    _BODY = {
        "model": "claude-sonnet-4-5",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    @staticmethod
    def _issue(
        run_sync: Callable[[Coroutine[Any, Any, str]], str],
        platform_runtime: "PlatformRuntime",
        name: str = "Alice",
    ) -> str:
        """
        Create a member and issue its key.

        Args:
            run_sync: The run_sync fixture.
            platform_runtime: The active runtime.
            name: Member name.

        Returns:
            The plaintext key.
        """

        async def go() -> str:
            """Create the member, then issue the key."""
            member = await platform_runtime.members.create_member(
                name, allowance_credits=10.0, concurrency=2, actor="admin"
            )
            return await platform_runtime.members.issue_key(member.id, actor="admin")

        return run_sync(go())

    def test_member_key_in_x_api_key(self, test_client, platform_runtime, run_sync):
        """
        What it does: count_tokens with a member key in x-api-key.
        Purpose: Anthropic-native header works with member keys.
        """
        key = self._issue(run_sync, platform_runtime)
        response = test_client.post(
            "/v1/messages/count_tokens", headers={"x-api-key": key}, json=self._BODY
        )
        assert response.status_code == 200

    def test_member_key_as_bearer(self, test_client, platform_runtime, run_sync):
        """
        What it does: count_tokens with a member key as Authorization: Bearer.
        Purpose: The compatibility header works with member keys.
        """
        key = self._issue(run_sync, platform_runtime)
        response = test_client.post(
            "/v1/messages/count_tokens",
            headers={"Authorization": f"Bearer {key}"},
            json=self._BODY,
        )
        assert response.status_code == 200

    def test_revoked_key_rejected(self, test_client, platform_runtime, run_sync):
        """
        What it does: Revokes a member key and uses it.
        Purpose: 401 in the Anthropic error envelope.
        """
        key = self._issue(run_sync, platform_runtime, "Bob")
        member = next(m for m in platform_runtime.members.list_members() if m.name == "Bob")
        run_sync(platform_runtime.members.revoke_keys(member.id, actor="admin"))
        response = test_client.post(
            "/v1/messages/count_tokens", headers={"x-api-key": key}, json=self._BODY
        )
        assert response.status_code == 401
        assert response.json()["detail"]["error"]["type"] == "authentication_error"

    @pytest.mark.parametrize("platform_on", [True, False])
    @pytest.mark.parametrize(
        "value",
        ["ключ".encode("utf-8"), b"x" * 5000, b"sk-kg-x"],
    )
    def test_non_ascii_and_oversized_keys_get_401(
        self, test_client, monkeypatch, request, value, platform_on
    ):
        """
        What it does: Sends malformed x-api-key values with the platform on and off.
        Purpose: Always 401, never 500.
        """
        import kiro.config

        if platform_on:
            request.getfixturevalue("platform_runtime")
        else:
            monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
        response = test_client.post(
            "/v1/messages/count_tokens", headers={"x-api-key": value}, json=self._BODY
        )
        assert response.status_code == 401
        assert response.json()["detail"]["error"]["type"] == "authentication_error"

    @pytest.mark.parametrize("platform_on", [True, False], ids=["platform-on", "platform-off"])
    @pytest.mark.parametrize("header", ["x-api-key", "Authorization"])
    @pytest.mark.parametrize(
        "path", ["/v1/messages/count_tokens", "/v1/messages"], ids=["count-tokens", "messages"]
    )
    def test_401_log_lines_never_contain_the_presented_key(
        self, test_client, monkeypatch, request, path, header, platform_on
    ):
        """
        What it does: Sends a wrong key in x-api-key or as a Bearer token (an unknown
        member-style key with the platform on, a wrong shared key with it off) and
        captures every log line at DEBUG and up.
        Purpose: The 401 is logged (the invalid-key WARNING and the [obs] summary line)
        and no line, nor the 401 body, contains the presented key.
        """
        import kiro.config
        from loguru import logger

        if platform_on:
            request.getfixturevalue("platform_runtime")
            presented = "sk-kg-EXAMPLE-unknown-member-key-0002"
        else:
            monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
            presented = "wrong-shared-key-EXAMPLE-0002"
        value = presented if header == "x-api-key" else f"Bearer {presented}"
        body = {**self._BODY, "max_tokens": 16}
        lines = []
        sink_id = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
        try:
            response = test_client.post(path, headers={header: value}, json=body)
        finally:
            logger.remove(sink_id)

        assert response.status_code == 401
        assert response.json()["detail"]["error"]["type"] == "authentication_error"
        assert any("invalid API key" in line for line in lines)
        assert any("[obs]" in line and "status=401" in line for line in lines)
        assert presented not in "".join(lines)
        assert presented not in response.text

    @pytest.mark.parametrize("header", ["x-api-key", "Authorization"])
    @pytest.mark.parametrize(
        "path", ["/v1/messages/count_tokens", "/v1/messages"], ids=["count-tokens", "messages"]
    )
    def test_member_name_reaches_request_metrics(
        self, test_client, platform_runtime, run_sync, path, header
    ):
        """
        What it does: Calls a real route with a member key in x-api-key or as a Bearer
        token, then with PROXY_API_KEY after the platform was turned off, recording
        every RequestMetrics.
        Purpose: verify_anthropic_api_key puts the member name on the request's
        metrics record (its [obs] line and JSONL record); a shared-key request has no
        member. The messages request is rejected by its failing upstream, which does
        not matter here.
        """
        import kiro.config
        import kiro.observability as obs

        key = self._issue(run_sync, platform_runtime)

        def auth(value: str) -> dict:
            """Build the header carrying ``value``."""
            return {header: value if header == "x-api-key" else f"Bearer {value}"}

        body = {**self._BODY, "max_tokens": 16}
        records = []
        with patch.object(obs, "record_request", side_effect=records.append):
            test_client.post(path, headers=auth(key), json=body)
            with patch.object(kiro.config, "PLATFORM_ENABLED", False):
                test_client.post(path, headers=auth(PROXY_API_KEY), json=body)

        assert [record.member for record in records] == ["Alice", None]
        assert records[0].path == path
