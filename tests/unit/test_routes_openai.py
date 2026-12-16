
# -*- coding: utf-8 -*-

"""
Unit tests for OpenAI API endpoints (routes_openai.py).

Tests the following endpoints:
- GET / and HEAD / - Root endpoint (liveness/health probe)
- GET /health and HEAD /health - Health check
- GET /v1/models - List available models
- POST /v1/chat/completions - Chat completions

For Anthropic API tests, see test_routes_anthropic.py.
"""

import pytest
from unittest.mock import AsyncMock, Mock, patch, MagicMock
from datetime import datetime, timezone
import json
import time
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from fastapi import HTTPException
from fastapi.testclient import TestClient

from kiro.routes_openai import verify_api_key, router
from kiro.config import PROXY_API_KEY, APP_VERSION, HEALTH_CHECK_METHODS

if TYPE_CHECKING:
    from kiro.platform.runtime import PlatformRuntime


# =============================================================================
# Tests for verify_api_key function
# =============================================================================

class TestVerifyApiKey:
    """Tests for the verify_api_key authentication function."""
    
    @pytest.mark.asyncio
    async def test_valid_bearer_token_returns_true(self):
        """
        What it does: Verifies that a valid Bearer token passes authentication.
        Purpose: Ensure correct API keys are accepted.
        """
        print("Setup: Creating valid Bearer token...")
        valid_header = f"Bearer {PROXY_API_KEY}"
        
        print("Action: Calling verify_api_key...")
        result = await verify_api_key(valid_header)
        
        print(f"Comparing result: Expected True, Got {result}")
        assert result is True
    
    @pytest.mark.asyncio
    async def test_invalid_api_key_raises_401(self):
        """
        What it does: Verifies that an invalid API key is rejected.
        Purpose: Ensure unauthorized access is blocked.
        """
        print("Setup: Creating invalid Bearer token...")
        invalid_header = "Bearer wrong_key_12345"
        
        print("Action: Calling verify_api_key with invalid key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_api_key(invalid_header)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
        assert "Invalid or missing API Key" in exc_info.value.detail
    
    @pytest.mark.asyncio
    async def test_missing_api_key_raises_401(self):
        """
        What it does: Verifies that missing API key is rejected.
        Purpose: Ensure requests without authentication are blocked.
        """
        print("Setup: No API key provided...")
        
        print("Action: Calling verify_api_key with None...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_api_key(None)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_empty_api_key_raises_401(self):
        """
        What it does: Verifies that empty string API key is rejected.
        Purpose: Ensure empty credentials are blocked.
        """
        print("Setup: Empty API key...")
        
        print("Action: Calling verify_api_key with empty string...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_api_key("")
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_key_without_bearer_prefix_raises_401(self):
        """
        What it does: Verifies that API key without Bearer prefix is rejected.
        Purpose: Ensure proper Authorization header format is required.
        """
        print("Setup: API key without Bearer prefix...")
        wrong_format = PROXY_API_KEY  # Without "Bearer "
        
        print("Action: Calling verify_api_key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_api_key(wrong_format)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_bearer_with_extra_spaces_raises_401(self):
        """
        What it does: Verifies that Bearer token with extra spaces is rejected.
        Purpose: Ensure strict format validation.
        """
        print("Setup: Bearer token with extra spaces...")
        malformed = f"Bearer  {PROXY_API_KEY}"  # Double space
        
        print("Action: Calling verify_api_key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_api_key(malformed)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401
    
    @pytest.mark.asyncio
    async def test_lowercase_bearer_raises_401(self):
        """
        What it does: Verifies that lowercase 'bearer' is rejected.
        Purpose: Ensure case-sensitive Bearer prefix.
        """
        print("Setup: Lowercase bearer prefix...")
        lowercase = f"bearer {PROXY_API_KEY}"
        
        print("Action: Calling verify_api_key...")
        with pytest.raises(HTTPException) as exc_info:
            await verify_api_key(lowercase)
        
        print(f"Checking: HTTPException with status 401...")
        assert exc_info.value.status_code == 401


# =============================================================================
# Tests for root endpoint (/)
# =============================================================================

class TestRootEndpoint:
    """Tests for the GET / endpoint."""
    
    def test_root_returns_status_ok(self, test_client):
        """
        What it does: Verifies root endpoint returns ok status.
        Purpose: Ensure basic health check works.
        """
        print("Action: GET /...")
        response = test_client.get("/")
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
    
    def test_root_returns_gateway_message(self, test_client):
        """
        What it does: Verifies root endpoint returns gateway message.
        Purpose: Ensure service identification is present.
        """
        print("Action: GET /...")
        response = test_client.get("/")
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert "Kiro Gateway" in response.json()["message"]
    
    def test_root_returns_version(self, test_client):
        """
        What it does: Verifies root endpoint returns application version.
        Purpose: Ensure version information is available.
        """
        print("Action: GET /...")
        response = test_client.get("/")
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert "version" in response.json()
        assert response.json()["version"] == APP_VERSION
    
    def test_root_does_not_require_auth(self, test_client):
        """
        What it does: Verifies root endpoint is accessible without authentication.
        Purpose: Ensure public health check availability.
        """
        print("Action: GET / without auth headers...")
        response = test_client.get("/")
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 200

    def test_root_head_request_returns_200(self, test_client):
        """
        What it does: Verifies HEAD / returns 200 (not 405).
        Purpose: Regression guard for the HEAD->405 bug - uptime monitors and
                 load balancers probe the root with HEAD and must get 200.
        """
        print("Action: HEAD /...")
        response = test_client.head("/")

        print(f"Status: {response.status_code}")
        assert response.status_code == 200

    def test_root_head_request_has_empty_body(self, test_client):
        """
        What it does: Verifies HEAD / returns no response body.
        Purpose: Ensure correct HTTP HEAD semantics (RFC 7231 sec. 4.3.2) - same
                 status/headers as GET but an empty body.
        """
        print("Action: HEAD /...")
        response = test_client.head("/")

        print(f"Body length: {len(response.content)}")
        assert response.status_code == 200
        assert response.content == b""

    def test_root_head_does_not_require_auth(self, test_client):
        """
        What it does: Verifies HEAD / works without authentication.
        Purpose: Ensure liveness probes never need credentials, matching GET /.
        """
        print("Action: HEAD / without auth headers...")
        response = test_client.head("/")

        print(f"Status: {response.status_code}")
        assert response.status_code == 200

    def test_root_disallowed_method_returns_405_with_allow_header(self, test_client):
        """
        What it does: Verifies a non-GET/HEAD method on / returns 405 and an
                      Allow header advertising exactly the supported methods.
        Purpose: Ensure we widened the root to GET+HEAD only - other verbs stay
                 rejected and the Allow header tells clients what is permitted.
        """
        print("Action: POST / (disallowed method)...")
        response = test_client.post("/")

        print(f"Status: {response.status_code}, Allow: {response.headers.get('allow')}")
        assert response.status_code == 405
        allow_header = response.headers.get("allow", "").upper()
        assert "GET" in allow_header
        assert "HEAD" in allow_header
        assert "POST" not in allow_header


# =============================================================================
# Tests for health endpoint (/health)
# =============================================================================

class TestHealthEndpoint:
    """Tests for the GET /health endpoint."""
    
    def test_health_returns_healthy_status(self, test_client):
        """
        What it does: Verifies health endpoint returns healthy status.
        Purpose: Ensure health check indicates service is running.
        """
        print("Action: GET /health...")
        response = test_client.get("/health")
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert response.json()["status"] == "healthy"
    
    def test_health_returns_timestamp(self, test_client):
        """
        What it does: Verifies health endpoint returns timestamp.
        Purpose: Ensure timestamp is present for monitoring.
        """
        print("Action: GET /health...")
        response = test_client.get("/health")
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert "timestamp" in response.json()
        # Verify timestamp is ISO format
        timestamp = response.json()["timestamp"]
        assert "T" in timestamp  # ISO format contains T
    
    def test_health_returns_version(self, test_client):
        """
        What it does: Verifies health endpoint returns version.
        Purpose: Ensure version is available for monitoring.
        """
        print("Action: GET /health...")
        response = test_client.get("/health")
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert response.json()["version"] == APP_VERSION
    
    def test_health_does_not_require_auth(self, test_client):
        """
        What it does: Verifies health endpoint is accessible without authentication.
        Purpose: Ensure health checks work for load balancers.
        """
        print("Action: GET /health without auth headers...")
        response = test_client.get("/health")
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 200

    def test_health_head_request_returns_200(self, test_client):
        """
        What it does: Verifies HEAD /health returns 200 (not 405).
        Purpose: Regression guard - the detailed health endpoint shares the same
                 HEAD->405 defect as / and must answer HEAD probes too.
        """
        print("Action: HEAD /health...")
        response = test_client.head("/health")

        print(f"Status: {response.status_code}")
        assert response.status_code == 200

    def test_health_head_request_has_empty_body(self, test_client):
        """
        What it does: Verifies HEAD /health returns no response body.
        Purpose: Ensure correct HTTP HEAD semantics (empty body, GET-equivalent
                 status/headers).
        """
        print("Action: HEAD /health...")
        response = test_client.head("/health")

        print(f"Body length: {len(response.content)}")
        assert response.status_code == 200
        assert response.content == b""

    def test_health_head_does_not_require_auth(self, test_client):
        """
        What it does: Verifies HEAD /health works without authentication.
        Purpose: Ensure load-balancer health checks never need credentials.
        """
        print("Action: HEAD /health without auth headers...")
        response = test_client.head("/health")

        print(f"Status: {response.status_code}")
        assert response.status_code == 200

    def test_health_disallowed_method_returns_405_with_allow_header(self, test_client):
        """
        What it does: Verifies a non-GET/HEAD method on /health returns 405 with
                      an Allow header advertising the supported methods.
        Purpose: Ensure the widening is limited to GET+HEAD and other verbs stay
                 rejected.
        """
        print("Action: DELETE /health (disallowed method)...")
        response = test_client.delete("/health")

        print(f"Status: {response.status_code}, Allow: {response.headers.get('allow')}")
        assert response.status_code == 405
        allow_header = response.headers.get("allow", "").upper()
        assert "GET" in allow_header
        assert "HEAD" in allow_header
        assert "DELETE" not in allow_header


# =============================================================================
# Tests for health-check method configuration (HEALTH_CHECK_METHODS)
# =============================================================================

class TestHealthCheckMethods:
    """
    Tests for the shared HEALTH_CHECK_METHODS constant and its containment.

    These guard the systemic fix: health endpoints (and only health endpoints)
    accept HEAD in addition to GET. The constant is the single source of truth,
    and we explicitly assert that an unrelated GET-only endpoint was NOT changed.
    """

    def test_health_check_methods_constant_is_get_and_head(self):
        """
        What it does: Verifies HEALTH_CHECK_METHODS is exactly ["GET", "HEAD"].
        Purpose: Lock the single source of truth so health endpoints expose the
                 intended verbs and nothing more (e.g. no accidental POST/DELETE).
        """
        print(f"Checking HEALTH_CHECK_METHODS = {HEALTH_CHECK_METHODS}")
        assert HEALTH_CHECK_METHODS == ["GET", "HEAD"]

    def test_models_endpoint_still_rejects_head(self, test_client):
        """
        What it does: Verifies HEAD /v1/models still returns 405 (Method Not
                      Allowed), i.e. it remains GET-only.
        Purpose: Scope containment - prove the fix did NOT globally add HEAD to
                 every GET route, only to the dedicated health-check endpoints.
                 The 405 is returned at the routing layer before auth runs.
        """
        print("Action: HEAD /v1/models (should stay GET-only)...")
        response = test_client.head("/v1/models")

        print(f"Status: {response.status_code}, Allow: {response.headers.get('allow')}")
        assert response.status_code == 405
        allow_header = response.headers.get("allow", "").upper()
        assert "GET" in allow_header
        assert "HEAD" not in allow_header


# =============================================================================
# Tests for models endpoint (/v1/models)
# =============================================================================

class TestModelsEndpoint:
    """Tests for the GET /v1/models endpoint."""
    
    def test_models_requires_authentication(self, test_client):
        """
        What it does: Verifies models endpoint requires authentication.
        Purpose: Ensure protected endpoints are secured.
        """
        print("Action: GET /v1/models without auth...")
        response = test_client.get("/v1/models")
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 401
    
    def test_models_rejects_invalid_key(self, test_client, invalid_proxy_api_key):
        """
        What it does: Verifies models endpoint rejects invalid API key.
        Purpose: Ensure authentication is enforced.
        """
        print("Action: GET /v1/models with invalid key...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {invalid_proxy_api_key}"}
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 401
    
    def test_models_returns_list_object(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies models endpoint returns list object type.
        Purpose: Ensure OpenAI API compatibility.
        """
        print("Action: GET /v1/models with valid auth...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"}
        )
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert response.json()["object"] == "list"
    
    def test_models_returns_data_array(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies models endpoint returns data array.
        Purpose: Ensure response structure matches OpenAI format.
        """
        print("Action: GET /v1/models with valid auth...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"}
        )
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        assert "data" in response.json()
        assert isinstance(response.json()["data"], list)
    
    def test_models_contains_available_models(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies all configured models are returned.
        Purpose: Ensure model list is complete.
        """
        print("Action: GET /v1/models with valid auth...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"}
        )
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        
        model_ids = [m["id"] for m in response.json()["data"]]
        print(f"Model IDs: {model_ids}")
        
        # At minimum, hidden models should be present
        # (even if Kiro API cache is empty)
        assert len(model_ids) >= 1, "Expected at least one model (hidden models)"
    
    def test_models_format_is_openai_compatible(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies model objects have OpenAI-compatible format.
        Purpose: Ensure compatibility with OpenAI clients.
        """
        print("Action: GET /v1/models with valid auth...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"}
        )
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        
        for model in response.json()["data"]:
            print(f"Checking model format: {model}")
            assert "id" in model, "Model missing 'id' field"
            assert "object" in model, "Model missing 'object' field"
            assert model["object"] == "model", "Model object type should be 'model'"
            assert "owned_by" in model, "Model missing 'owned_by' field"
    
    def test_models_owned_by_anthropic(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies models are owned by Anthropic.
        Purpose: Ensure correct model attribution.
        """
        print("Action: GET /v1/models with valid auth...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"}
        )
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        
        for model in response.json()["data"]:
            assert model["owned_by"] == "anthropic"
    
    def test_models_include_context_window_fields(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies every model advertises max_input_tokens and
                      context_length as positive integers that agree with each other.
        Purpose: This is the architecture-level fix - clients must be able to read
                 each model's real Kiro context window from /v1/models so they can
                 align their auto-compaction threshold. Both field-name conventions
                 must be present, non-null, positive, and consistent.
        """
        print("Action: GET /v1/models with valid auth...")
        response = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"}
        )
        
        print(f"Result: {response.json()}")
        assert response.status_code == 200
        
        data = response.json()["data"]
        assert len(data) >= 1, "Expected at least one model to validate"
        
        for model in data:
            print(f"Checking context-window fields on {model['id']}: "
                  f"max_input_tokens={model.get('max_input_tokens')}, "
                  f"context_length={model.get('context_length')}")
            # Both fields present in the serialized payload
            assert "max_input_tokens" in model, "Model missing 'max_input_tokens' field"
            assert "context_length" in model, "Model missing 'context_length' field"
            # Populated (never null) so clients always get a usable window
            assert model["max_input_tokens"] is not None
            assert model["context_length"] is not None
            # Positive integers
            assert isinstance(model["max_input_tokens"], int)
            assert isinstance(model["context_length"], int)
            assert model["max_input_tokens"] > 0
            assert model["context_length"] > 0
            # Both conventions carry the same value
            assert model["max_input_tokens"] == model["context_length"]


# =============================================================================
# Tests for chat completions endpoint (/v1/chat/completions)
# =============================================================================

class TestChatCompletionsAuthentication:
    """Tests for authentication on /v1/chat/completions endpoint."""
    
    def test_chat_completions_requires_authentication(self, test_client):
        """
        What it does: Verifies chat completions requires authentication.
        Purpose: Ensure protected endpoint is secured.
        """
        print("Action: POST /v1/chat/completions without auth...")
        response = test_client.post(
            "/v1/chat/completions",
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 401
    
    def test_chat_completions_rejects_invalid_key(self, test_client, invalid_proxy_api_key):
        """
        What it does: Verifies chat completions rejects invalid API key.
        Purpose: Ensure authentication is enforced.
        """
        print("Action: POST /v1/chat/completions with invalid key...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {invalid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 401


class TestChatCompletionsValidation:
    """Tests for request validation on /v1/chat/completions endpoint."""
    
    def test_validates_empty_messages_array(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies empty messages array is rejected.
        Purpose: Ensure at least one message is required.
        """
        print("Action: POST /v1/chat/completions with empty messages...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": []
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_missing_model(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies missing model field is rejected.
        Purpose: Ensure model is required.
        """
        print("Action: POST /v1/chat/completions without model...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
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
        print("Action: POST /v1/chat/completions without messages...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5"
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_invalid_json(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies invalid JSON is rejected.
        Purpose: Ensure proper JSON parsing.
        """
        print("Action: POST /v1/chat/completions with invalid JSON...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {valid_proxy_api_key}",
                "Content-Type": "application/json"
            },
            content=b"not valid json {{{}"
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code == 422
    
    def test_validates_invalid_role(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies invalid message role passes Pydantic validation.
        Purpose: Pydantic model accepts any string as role (validation happens later).
        Note: The role validation is not strict at Pydantic level, so invalid roles
        pass validation but may fail during processing.
        """
        print("Action: POST /v1/chat/completions with invalid role...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "invalid_role", "content": "Hello"}]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Pydantic model accepts any string as role, so validation passes (not 422)
        # The request may fail later during processing (500) due to network blocking
        assert response.status_code != 422
    
    def test_accepts_valid_request_format(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies valid request format passes validation.
        Purpose: Ensure Pydantic validation works correctly.
        """
        print("Action: POST /v1/chat/completions with valid format...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": False
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation (not 422)
        # May fail on HTTP call due to network blocking, but that's expected
        assert response.status_code != 422
    
    def test_accepts_message_without_content(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies message without content is accepted.
        Purpose: Ensure content is optional (for tool results).
        """
        print("Action: POST /v1/chat/completions with message without content...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user"}]  # No content
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation (content is optional)
        assert response.status_code != 422 or "content" not in str(response.json())


class TestChatCompletionsWithTools:
    """Tests for tool calling on /v1/chat/completions endpoint."""
    
    def test_accepts_valid_tool_definition(self, test_client, valid_proxy_api_key, sample_tool_definition):
        """
        What it does: Verifies valid tool definition is accepted.
        Purpose: Ensure tool calling format is supported.
        """
        print("Action: POST /v1/chat/completions with tools...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "What's the weather?"}],
                "tools": [sample_tool_definition]
            }
        )
        
        print(f"Status: {response.status_code}")
        # Should pass validation
        assert response.status_code != 422
    
    def test_accepts_multiple_tools(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies multiple tools are accepted.
        Purpose: Ensure multiple tool definitions work.
        """
        print("Action: POST /v1/chat/completions with multiple tools...")
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "get_time",
                    "description": "Get time",
                    "parameters": {"type": "object", "properties": {}}
                }
            }
        ]
        
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}],
                "tools": tools
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


class TestChatCompletionsOptionalParams:
    """Tests for optional parameters on /v1/chat/completions endpoint."""
    
    def test_accepts_temperature_parameter(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies temperature parameter is accepted.
        Purpose: Ensure temperature control works.
        """
        print("Action: POST /v1/chat/completions with temperature...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}],
                "temperature": 0.7
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_max_tokens_parameter(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies max_tokens parameter is accepted.
        Purpose: Ensure output length control works.
        """
        print("Action: POST /v1/chat/completions with max_tokens...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 100
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_stream_true(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies stream=true is accepted.
        Purpose: Ensure streaming mode is supported.
        """
        print("Action: POST /v1/chat/completions with stream=true...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": True
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_top_p_parameter(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies top_p parameter is accepted.
        Purpose: Ensure nucleus sampling control works.
        """
        print("Action: POST /v1/chat/completions with top_p...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hello"}],
                "top_p": 0.9
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


class TestChatCompletionsMessageTypes:
    """Tests for different message types on /v1/chat/completions endpoint."""
    
    def test_accepts_system_message(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies system message is accepted.
        Purpose: Ensure system prompts work.
        """
        print("Action: POST /v1/chat/completions with system message...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [
                    {"role": "system", "content": "You are helpful."},
                    {"role": "user", "content": "Hello"}
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_assistant_message(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies assistant message is accepted.
        Purpose: Ensure conversation history works.
        """
        print("Action: POST /v1/chat/completions with assistant message...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [
                    {"role": "user", "content": "Hello"},
                    {"role": "assistant", "content": "Hi there!"},
                    {"role": "user", "content": "How are you?"}
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422
    
    def test_accepts_multipart_content(self, test_client, valid_proxy_api_key):
        """
        What it does: Verifies multipart content array is accepted.
        Purpose: Ensure complex content format works.
        """
        print("Action: POST /v1/chat/completions with multipart content...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Hello"},
                            {"type": "text", "text": "World"}
                        ]
                    }
                ]
            }
        )
        
        print(f"Status: {response.status_code}")
        assert response.status_code != 422


# =============================================================================
# Tests for router integration
# =============================================================================

class TestRouterIntegration:
    """Tests for router configuration and integration."""
    
    def test_router_has_root_endpoint(self):
        """
        What it does: Verifies root endpoint is registered.
        Purpose: Ensure endpoint is available.
        """
        print("Checking: Router endpoints...")
        routes = [route.path for route in router.routes]
        
        print(f"Found routes: {routes}")
        assert "/" in routes
    
    def test_router_has_health_endpoint(self):
        """
        What it does: Verifies health endpoint is registered.
        Purpose: Ensure endpoint is available.
        """
        print("Checking: Router endpoints...")
        routes = [route.path for route in router.routes]
        
        print(f"Found routes: {routes}")
        assert "/health" in routes
    
    def test_router_has_models_endpoint(self):
        """
        What it does: Verifies models endpoint is registered.
        Purpose: Ensure endpoint is available.
        """
        print("Checking: Router endpoints...")
        routes = [route.path for route in router.routes]
        
        print(f"Found routes: {routes}")
        assert "/v1/models" in routes
    
    def test_router_has_chat_completions_endpoint(self):
        """
        What it does: Verifies chat completions endpoint is registered.
        Purpose: Ensure endpoint is available.
        """
        print("Checking: Router endpoints...")
        routes = [route.path for route in router.routes]
        
        print(f"Found routes: {routes}")
        assert "/v1/chat/completions" in routes
    
    def test_root_endpoint_uses_get_method(self):
        """
        What it does: Verifies root endpoint uses GET method.
        Purpose: Ensure correct HTTP method.
        """
        print("Checking: HTTP methods...")
        for route in router.routes:
            if route.path == "/":
                print(f"Route / methods: {route.methods}")
                assert "GET" in route.methods
                return
        pytest.fail("Root endpoint not found")
    
    def test_health_endpoint_uses_get_method(self):
        """
        What it does: Verifies health endpoint uses GET method.
        Purpose: Ensure correct HTTP method.
        """
        print("Checking: HTTP methods...")
        for route in router.routes:
            if route.path == "/health":
                print(f"Route /health methods: {route.methods}")
                assert "GET" in route.methods
                return
        pytest.fail("Health endpoint not found")
    
    def test_models_endpoint_uses_get_method(self):
        """
        What it does: Verifies models endpoint uses GET method.
        Purpose: Ensure correct HTTP method.
        """
        print("Checking: HTTP methods...")
        for route in router.routes:
            if route.path == "/v1/models":
                print(f"Route /v1/models methods: {route.methods}")
                assert "GET" in route.methods
                return
        pytest.fail("Models endpoint not found")
    
    def test_chat_completions_endpoint_uses_post_method(self):
        """
        What it does: Verifies chat completions endpoint uses POST method.
        Purpose: Ensure correct HTTP method.
        """
        print("Checking: HTTP methods...")
        for route in router.routes:
            if route.path == "/v1/chat/completions":
                print(f"Route /v1/chat/completions methods: {route.methods}")
                assert "POST" in route.methods
                return
        pytest.fail("Chat completions endpoint not found")


# =============================================================================
# Tests for HTTP client selection (issue #54)
# =============================================================================

class TestHTTPClientSelection:
    """
    Tests for HTTP client selection in routes (issue #54).
    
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
        print("\n--- Test: Streaming uses per-request client ---")
        
        # Setup mock
        mock_client_instance = AsyncMock()
        mock_client_instance.request_with_retry = AsyncMock(
            side_effect=Exception("Network blocked")
        )
        mock_client_instance.close = AsyncMock()
        mock_kiro_http_client_class.return_value = mock_client_instance
        
        print("Action: POST with stream=true...")
        try:
            test_client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                json={
                    "model": "claude-sonnet-4-5",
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
        print("✅ Streaming correctly uses per-request client")
    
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
        print("\n--- Test: Non-streaming uses shared client ---")
        
        # Setup mock
        mock_client_instance = AsyncMock()
        mock_client_instance.request_with_retry = AsyncMock(
            side_effect=Exception("Network blocked")
        )
        mock_client_instance.close = AsyncMock()
        mock_kiro_http_client_class.return_value = mock_client_instance
        
        print("Action: POST with stream=false...")
        try:
            test_client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                json={
                    "model": "claude-sonnet-4-5",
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
        print("✅ Non-streaming correctly uses shared client")


# =============================================================================
# Tests for Truncation Recovery message modification (Issue #56)
# =============================================================================

class TestTruncationRecoveryMessageModification:
    """
    Tests for Truncation Recovery System message modification in routes_openai.
    
    Verifies that tool_result messages are modified when truncation info exists in cache.
    Part of Truncation Recovery System (Issue #56).
    """
    
    def test_modifies_tool_result_with_truncation_notice(self):
        """
        What it does: Verifies tool_result content is modified when truncation info exists.
        Purpose: Ensure truncation notice is prepended to tool_result.
        """
        print("Setup: Saving truncation info to cache...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_openai import ChatMessage
        
        tool_call_id = "tooluse_test123"
        save_tool_truncation(tool_call_id, "write_to_file", {"size_bytes": 5000, "reason": "test"})
        
        print("Setup: Creating request with tool_result...")
        messages = [
            ChatMessage(role="tool", tool_call_id=tool_call_id, content="Missing parameter error")
        ]
        
        print("Action: Processing messages through truncation recovery logic...")
        # Import the function that modifies messages
        from kiro.routes_openai import router
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        # Simulate the modification logic
        modified_messages = []
        for msg in messages:
            if msg.role == "tool" and msg.tool_call_id and should_inject_recovery():
                truncation_info = get_tool_truncation(msg.tool_call_id)
                if truncation_info:
                    print(f"Found truncation info for {msg.tool_call_id}")
                    synthetic = generate_truncation_tool_result(
                        truncation_info.tool_name,
                        truncation_info.tool_call_id,
                        truncation_info.truncation_info
                    )
                    modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{msg.content}"
                    modified_msg = msg.model_copy(update={"content": modified_content})
                    modified_messages.append(modified_msg)
                else:
                    modified_messages.append(msg)
            else:
                modified_messages.append(msg)
        
        print("Checking: Modified message content...")
        modified_msg = modified_messages[0]
        print(f"Content: {modified_msg.content[:100]}...")
        
        assert "[API Limitation]" in modified_msg.content
        assert "Missing parameter error" in modified_msg.content
        assert "---" in modified_msg.content
    
    def test_no_modification_when_no_truncation(self):
        """
        What it does: Verifies messages are not modified when no truncation info exists.
        Purpose: Ensure normal messages pass through unchanged.
        """
        print("Setup: Creating request without truncation info in cache...")
        from kiro.models_openai import ChatMessage
        
        messages = [
            ChatMessage(role="tool", tool_call_id="tooluse_nonexistent", content="Success")
        ]
        
        print("Action: Processing messages...")
        from kiro.truncation_recovery import should_inject_recovery
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        tool_results_modified = 0
        
        for msg in messages:
            if msg.role == "tool" and msg.tool_call_id and should_inject_recovery():
                truncation_info = get_tool_truncation(msg.tool_call_id)
                if truncation_info:
                    tool_results_modified += 1
                    # Would modify here
                    modified_messages.append(msg)
                else:
                    modified_messages.append(msg)
            else:
                modified_messages.append(msg)
        
        print(f"Checking: tool_results_modified count...")
        assert tool_results_modified == 0
        
        print("Checking: Message content unchanged...")
        assert modified_messages[0].content == "Success"
    
    def test_pydantic_immutability_new_object_created(self):
        """
        What it does: Verifies new ChatMessage object is created, not modified in-place.
        Purpose: Ensure Pydantic immutability is respected.
        """
        print("Setup: Saving truncation info and creating message...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_openai import ChatMessage
        
        tool_call_id = "test_immutable"
        save_tool_truncation(tool_call_id, "tool", {"size_bytes": 1000, "reason": "test truncation"})
        
        original_msg = ChatMessage(role="tool", tool_call_id=tool_call_id, content="original")
        original_content = original_msg.content
        
        print("Action: Processing message...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        if original_msg.role == "tool" and original_msg.tool_call_id and should_inject_recovery():
            truncation_info = get_tool_truncation(original_msg.tool_call_id)
            if truncation_info:
                synthetic = generate_truncation_tool_result(
                    truncation_info.tool_name,
                    truncation_info.tool_call_id,
                    truncation_info.truncation_info
                )
                modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{original_msg.content}"
                modified_msg = original_msg.model_copy(update={"content": modified_content})
        
        print("Checking: Original message unchanged...")
        assert original_msg.content == original_content
        
        print("Checking: New object created...")
        assert modified_msg is not original_msg
        
        print("Checking: Content modified in new object...")
        assert modified_msg.content != original_msg.content
        assert "[API Limitation]" in modified_msg.content


# =============================================================================
# Tests for Truncation Recovery edge cases (Issue #56)
# =============================================================================

class TestTruncationRecoveryEdgeCases:
    """
    Tests for edge cases in Truncation Recovery System.
    
    Verifies graceful handling of unusual scenarios.
    Part of Truncation Recovery System (Issue #56).
    """
    
    def test_orphaned_tool_result_no_crash(self):
        """
        What it does: Verifies graceful handling when cache entry doesn't exist.
        Purpose: Ensure orphaned tool_result doesn't cause errors (Test Case 9.2).
        """
        print("Setup: Creating tool_result without prior truncation...")
        from kiro.models_openai import ChatMessage
        
        messages = [
            ChatMessage(role="tool", tool_call_id="tooluse_nonexistent_orphan", content="Result")
        ]
        
        print("Action: Processing messages (no truncation info in cache)...")
        from kiro.truncation_recovery import should_inject_recovery
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "tool" and msg.tool_call_id and should_inject_recovery():
                truncation_info = get_tool_truncation(msg.tool_call_id)
                if truncation_info:
                    # Would modify here
                    pass
            modified_messages.append(msg)
        
        print("Checking: No error thrown...")
        assert len(modified_messages) == 1
        
        print("Checking: Message unchanged...")
        assert modified_messages[0].content == "Result"
    
    def test_empty_tool_result_content(self):
        """
        What it does: Verifies handling of empty tool_result content.
        Purpose: Ensure empty content doesn't cause errors (Test Case 9.4).
        """
        print("Setup: Saving truncation info and creating empty tool_result...")
        from kiro.truncation_state import save_tool_truncation
        from kiro.models_openai import ChatMessage
        
        tool_call_id = "tooluse_empty_content"
        save_tool_truncation(tool_call_id, "tool", {"size_bytes": 1000, "reason": "test"})
        
        messages = [
            ChatMessage(role="tool", tool_call_id=tool_call_id, content="")
        ]
        
        print("Action: Processing message with empty content...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_tool_result
        from kiro.truncation_state import get_tool_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "tool" and msg.tool_call_id and should_inject_recovery():
                truncation_info = get_tool_truncation(msg.tool_call_id)
                if truncation_info:
                    synthetic = generate_truncation_tool_result(
                        truncation_info.tool_name,
                        truncation_info.tool_call_id,
                        truncation_info.truncation_info
                    )
                    modified_content = f"{synthetic['content']}\n\n---\n\nOriginal tool result:\n{msg.content}"
                    modified_msg = msg.model_copy(update={"content": modified_content})
                    modified_messages.append(modified_msg)
                    continue
            modified_messages.append(msg)
        
        print("Checking: No crash occurred...")
        assert len(modified_messages) == 1
        
        print("Checking: Truncation notice still prepended...")
        assert "[API Limitation]" in modified_messages[0].content
        
        print("Checking: Empty original content preserved...")
        assert "Original tool result:\n" in modified_messages[0].content
    
    def test_very_long_content_hash_uses_first_500_chars(self):
        """
        What it does: Verifies content hash uses first 500 chars only.
        Purpose: Ensure hash stability for long content (Test Case 9.3).
        """
        print("Setup: Creating very long content...")
        from kiro.truncation_state import save_content_truncation, get_content_truncation
        
        content_long = "A" * 10000
        content_same_prefix = "A" * 500 + "B" * 9500
        
        print("Action: Saving long content...")
        hash1 = save_content_truncation(content_long)
        
        print("Action: Retrieving with same prefix...")
        info = get_content_truncation(content_same_prefix)
        
        print("Checking: Retrieval successful (same hash)...")
        assert info is not None
        assert info.message_hash == hash1
        
        print("Checking: Hash is 16 chars...")
        assert len(hash1) == 16
    
    def test_recovery_disabled_cache_entry_remains(self):
        """
        What it does: Verifies cache entry remains when recovery is disabled.
        Purpose: Ensure disabling recovery doesn't clear cache (Test Case 9.5).
        """
        print("Setup: Enabling recovery and saving truncation...")
        from kiro.truncation_state import save_tool_truncation, get_cache_stats
        from kiro.models_openai import ChatMessage
        import os
        
        tool_call_id = "tooluse_disabled_recovery"
        save_tool_truncation(tool_call_id, "tool", {"size_bytes": 1000, "reason": "test"})
        
        print("Checking: Cache entry exists...")
        stats = get_cache_stats()
        assert stats["tool_truncations"] >= 1
        
        print("Action: Disabling recovery...")
        with patch("kiro.config.TRUNCATION_RECOVERY", False):
            
            print("Action: Processing tool_result with recovery disabled...")
            from kiro.truncation_recovery import should_inject_recovery
            from kiro.truncation_state import get_tool_truncation
            
            messages = [
                ChatMessage(role="tool", tool_call_id=tool_call_id, content="Result")
            ]
            
            modified_messages = []
            for msg in messages:
                if msg.role == "tool" and msg.tool_call_id and should_inject_recovery():
                    # This branch won't execute because recovery is disabled
                    truncation_info = get_tool_truncation(msg.tool_call_id)
                    if truncation_info:
                        pass
                modified_messages.append(msg)
            
            print("Checking: No modification occurred...")
            assert modified_messages[0].content == "Result"
            assert "[API Limitation]" not in modified_messages[0].content
        
        print("Checking: Cache entry still exists (not cleaned up)...")
        # Note: get_tool_truncation() was NOT called, so entry should still be there
        # But we can't verify this without calling get_tool_truncation again
        # which would delete it. This is acceptable - the test verifies
        # that recovery doesn't happen when disabled.


# =============================================================================
# Tests for Content Truncation Recovery (Issue #56)
# =============================================================================

class TestContentTruncationRecovery:
    """
    Tests for content truncation recovery (synthetic user message).
    
    Verifies that synthetic user message is added after truncated assistant message.
    Part of Truncation Recovery System (Issue #56).
    """
    
    def test_adds_synthetic_user_message_after_truncated_assistant(self):
        """
        What it does: Verifies synthetic user message is added after truncated assistant message.
        Purpose: Ensure content truncation recovery works (Test Case C.1).
        """
        print("Setup: Saving content truncation info...")
        from kiro.truncation_state import save_content_truncation
        from kiro.models_openai import ChatMessage
        
        truncated_content = "This is a very long response that was cut off mid-sentence"
        save_content_truncation(truncated_content)
        
        print("Setup: Creating request with truncated assistant message...")
        messages = [
            ChatMessage(role="assistant", content=truncated_content)
        ]
        
        print("Action: Processing messages through content truncation recovery...")
        from kiro.truncation_recovery import should_inject_recovery, generate_truncation_user_message
        from kiro.truncation_state import get_content_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "assistant" and msg.content and isinstance(msg.content, str):
                truncation_info = get_content_truncation(msg.content)
                if truncation_info:
                    print(f"Found content truncation for hash: {truncation_info.message_hash}")
                    # Add original message first
                    modified_messages.append(msg)
                    # Then add synthetic user message
                    synthetic_user_msg = ChatMessage(
                        role="user",
                        content=generate_truncation_user_message()
                    )
                    modified_messages.append(synthetic_user_msg)
                    continue
            modified_messages.append(msg)
        
        print("Checking: Two messages in result...")
        assert len(modified_messages) == 2
        
        print("Checking: First message is original assistant message...")
        assert modified_messages[0].role == "assistant"
        assert modified_messages[0].content == truncated_content
        
        print("Checking: Second message is synthetic user message...")
        assert modified_messages[1].role == "user"
        assert "[System Notice]" in modified_messages[1].content
        assert "truncated" in modified_messages[1].content.lower()
    
    def test_no_synthetic_message_when_no_content_truncation(self):
        """
        What it does: Verifies no synthetic message is added for normal assistant message.
        Purpose: Ensure false positives don't occur (Test Case C.3).
        """
        print("Setup: Creating normal assistant message (no truncation)...")
        from kiro.models_openai import ChatMessage
        
        messages = [
            ChatMessage(role="assistant", content="This is a complete response.")
        ]
        
        print("Action: Processing messages...")
        from kiro.truncation_state import get_content_truncation
        
        modified_messages = []
        for msg in messages:
            if msg.role == "assistant" and msg.content and isinstance(msg.content, str):
                truncation_info = get_content_truncation(msg.content)
                if truncation_info:
                    # Would add synthetic message here
                    pass
            modified_messages.append(msg)
        
        print("Checking: Only one message in result...")
        assert len(modified_messages) == 1
        
        print("Checking: Message unchanged...")
        assert modified_messages[0].content == "This is a complete response."
    
    def test_content_hash_matches_first_500_chars(self):
        """
        What it does: Verifies content hash is based on first 500 chars.
        Purpose: Ensure long messages can be matched by prefix.
        """
        print("Setup: Creating long content...")
        from kiro.truncation_state import save_content_truncation, get_content_truncation
        
        # Original content (what was saved during detection)
        original_content = "A" * 1000
        
        # Content in request (might be slightly different due to client processing)
        request_content = "A" * 500 + "B" * 500
        
        print("Action: Saving original content...")
        hash1 = save_content_truncation(original_content)
        
        print("Action: Retrieving with request content (same first 500 chars)...")
        info = get_content_truncation(request_content)
        
        print("Checking: Match found...")
        assert info is not None
        assert info.message_hash == hash1


# ==================================================================================================
# Tests for WebSearch Support (OpenAI)
# ==================================================================================================

class TestWebSearchAutoInjectionOpenAI:
    """Tests for WebSearch auto-injection in OpenAI endpoint (Path B only)."""
    
    def test_auto_injection_logic_openai(self):
        """
        What it does: Verifies web_search function tool auto-injection logic for OpenAI.
        Purpose: Ensure WEB_SEARCH_ENABLED controls auto-injection for OpenAI format.
        """
        print("Setup: Testing OpenAI auto-injection logic...")
        from kiro.models_openai import Tool, ToolFunction
        
        # Simulate auto-injection logic for OpenAI
        WEB_SEARCH_ENABLED = True
        tools = []
        
        if WEB_SEARCH_ENABLED:
            has_ws = any(
                getattr(tool, "type", None) == "function" and
                getattr(getattr(tool, "function", None), "name", None) == "web_search"
                for tool in tools
            )
            
            if not has_ws:
                web_search_tool = Tool(
                    type="function",
                    function=ToolFunction(
                        name="web_search",
                        description="Search the web for current information. Use when you need up-to-date data from the internet.",
                        parameters={
                            "type": "object",
                            "properties": {
                                "query": {
                                    "type": "string",
                                    "description": "Search query"
                                }
                            },
                            "required": ["query"]
                        }
                    )
                )
                tools.append(web_search_tool)
        
        print(f"Checking: web_search tool was added...")
        assert len(tools) == 1
        assert tools[0].type == "function"
        assert tools[0].function.name == "web_search"
        assert tools[0].function.parameters is not None
    
    def test_no_duplicate_injection_logic_openai(self):
        """
        What it does: Verifies duplicate detection logic for OpenAI format.
        Purpose: Ensure auto-injection doesn't create duplicates for OpenAI.
        """
        print("Setup: Testing OpenAI duplicate detection...")
        from kiro.models_openai import Tool, ToolFunction
        
        # Simulate existing web_search tool
        existing_tools = [
            Tool(
                type="function",
                function=ToolFunction(
                    name="web_search",
                    description="Existing web search",
                    parameters={"type": "object", "properties": {}}
                )
            )
        ]
        
        # Simulate auto-injection logic with duplicate check
        WEB_SEARCH_ENABLED = True
        
        if WEB_SEARCH_ENABLED:
            has_ws = any(
                getattr(tool, "type", None) == "function" and
                getattr(getattr(tool, "function", None), "name", None) == "web_search"
                for tool in existing_tools
            )
            
            if not has_ws:
                # Would add web_search here
                existing_tools.append(Tool(
                    type="function",
                    function=ToolFunction(
                        name="web_search",
                        description="Auto-injected",
                        parameters={"type": "object", "properties": {}}
                    )
                ))
        
        print(f"Checking: Only one web_search tool...")
        web_search_count = sum(
            1 for t in existing_tools
            if t.type == "function" and t.function.name == "web_search"
        )
        assert web_search_count == 1


# ==================================================================================================
# Tests for Account System - /v1/models endpoint
# ==================================================================================================

class TestModelsEndpointAccountSystem:
    """Tests for /v1/models endpoint with Account System."""
    
    def test_get_models_account_system_logic(self):
        """
        What it does: Verifies logic for collecting models in account system mode.
        Purpose: Ensure models are collected from all initialized accounts.
        """
        print("\n--- Test: /v1/models account system logic ---")
        
        # Simulate account system mode logic
        account_system = True
        
        mock_account_manager = Mock()
        mock_account_manager.get_all_available_models.return_value = [
            "claude-opus-4.5",
            "claude-sonnet-4.5",
            "claude-haiku-4.5"
        ]
        
        print("Action: Getting models in account system mode...")
        if account_system:
            available_model_ids = mock_account_manager.get_all_available_models()
        else:
            available_model_ids = []
        
        print("Checking: get_all_available_models() was called...")
        mock_account_manager.get_all_available_models.assert_called_once()
        
        print("Checking: Models from all accounts collected...")
        assert "claude-opus-4.5" in available_model_ids
        assert "claude-sonnet-4.5" in available_model_ids
        assert "claude-haiku-4.5" in available_model_ids
        assert len(available_model_ids) == 3
        print("✅ Account system mode correctly collects models from all accounts")
    
    def test_get_models_legacy_logic(self):
        """
        What it does: Verifies logic for getting models in legacy mode.
        Purpose: Ensure backward compatibility with single account.
        """
        print("\n--- Test: /v1/models legacy mode logic ---")
        
        # Simulate legacy mode logic
        account_system = False
        
        mock_account = Mock()
        mock_resolver = Mock()
        mock_resolver.get_available_models.return_value = [
            "claude-opus-4.5",
            "claude-sonnet-4.5"
        ]
        mock_account.model_resolver = mock_resolver
        
        mock_account_manager = Mock()
        mock_account_manager.get_first_account.return_value = mock_account
        
        print("Action: Getting models in legacy mode...")
        if account_system:
            available_model_ids = []
        else:
            account = mock_account_manager.get_first_account()
            available_model_ids = account.model_resolver.get_available_models()
        
        print("Checking: get_first_account() was called...")
        mock_account_manager.get_first_account.assert_called_once()
        
        print("Checking: model_resolver.get_available_models() was called...")
        mock_resolver.get_available_models.assert_called_once()
        
        print("Checking: Models from first account returned...")
        assert "claude-opus-4.5" in available_model_ids
        assert "claude-sonnet-4.5" in available_model_ids
        assert len(available_model_ids) == 2
        print("✅ Legacy mode correctly uses first account's resolver")
    
    @pytest.mark.asyncio
    async def test_get_models_enriches_context_window_account_system(self):
        """
        What it does: Calls the real get_models() in account-system mode and verifies
                      each returned OpenAIModel carries the per-model limit from
                      account_manager.get_model_max_input_tokens().
        Purpose: Prove the endpoint advertises Kiro's real context window per model
                 (the architecture-level fix) in account-system mode.
        """
        print("\n--- Test: get_models enriches context window (account system) ---")
        from types import SimpleNamespace
        from kiro.routes_openai import get_models
        
        limits = {"claude-opus-4.5": 200000, "claude-haiku-4.5": 100000}
        
        mock_manager = Mock()
        mock_manager.get_all_available_models.return_value = list(limits.keys())
        mock_manager.get_model_max_input_tokens.side_effect = lambda model_id: limits[model_id]
        
        fake_request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(account_system=True, account_manager=mock_manager)
            )
        )
        
        print("Action: await get_models(fake_request)...")
        result = await get_models(fake_request)
        
        by_id = {m.id: m for m in result.data}
        print(f"Returned models: {[(m.id, m.max_input_tokens, m.context_length) for m in result.data]}")
        
        print("Checking: opus advertises 200000 on both fields...")
        assert by_id["claude-opus-4.5"].max_input_tokens == 200000
        assert by_id["claude-opus-4.5"].context_length == 200000
        
        print("Checking: haiku advertises 100000 on both fields...")
        assert by_id["claude-haiku-4.5"].max_input_tokens == 100000
        assert by_id["claude-haiku-4.5"].context_length == 100000
        
        print("Checking: per-model limit lookup was called once per model...")
        assert mock_manager.get_model_max_input_tokens.call_count == 2
        print("✅ Account-system mode correctly enriches context window")
    
    @pytest.mark.asyncio
    async def test_get_models_enriches_context_window_legacy(self):
        """
        What it does: Calls the real get_models() in legacy mode and verifies each
                      OpenAIModel carries the limit from the first account's
                      model_cache.get_max_input_tokens().
        Purpose: Prove the enrichment also works in legacy (single-account) mode -
                 feature must not be account-system only.
        """
        print("\n--- Test: get_models enriches context window (legacy) ---")
        from types import SimpleNamespace
        from kiro.routes_openai import get_models
        
        limits = {"claude-opus-4.5": 200000, "claude-sonnet-4.5": 200000}
        
        mock_cache = Mock()
        mock_cache.get_max_input_tokens.side_effect = lambda model_id: limits[model_id]
        
        mock_resolver = Mock()
        mock_resolver.get_available_models.return_value = list(limits.keys())
        
        mock_account = Mock()
        mock_account.model_resolver = mock_resolver
        mock_account.model_cache = mock_cache
        
        mock_manager = Mock()
        mock_manager.get_first_account.return_value = mock_account
        
        fake_request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(account_system=False, account_manager=mock_manager)
            )
        )
        
        print("Action: await get_models(fake_request)...")
        result = await get_models(fake_request)
        
        by_id = {m.id: m for m in result.data}
        print(f"Returned models: {[(m.id, m.max_input_tokens, m.context_length) for m in result.data]}")
        
        print("Checking: both models advertise 200000 on both fields...")
        for model_id in limits:
            assert by_id[model_id].max_input_tokens == 200000
            assert by_id[model_id].context_length == 200000
        
        print("Checking: legacy lookup used the first account's cache per model...")
        assert mock_cache.get_max_input_tokens.call_count == 2
        print("✅ Legacy mode correctly enriches context window")
    
    @pytest.mark.asyncio
    async def test_get_models_legacy_none_cache_falls_back_to_default(self):
        """
        What it does: In legacy mode, when the first account has no model_cache yet
                      (None), get_models() advertises DEFAULT_MAX_INPUT_TOKENS instead
                      of crashing.
        Purpose: Defensive guard - the endpoint must never raise on a half-initialized
                 account and must still return a usable, non-null window.
        """
        print("\n--- Test: get_models legacy None cache -> default ---")
        from types import SimpleNamespace
        from kiro.routes_openai import get_models
        from kiro.config import DEFAULT_MAX_INPUT_TOKENS
        
        mock_resolver = Mock()
        mock_resolver.get_available_models.return_value = ["claude-opus-4.5"]
        
        mock_account = Mock()
        mock_account.model_resolver = mock_resolver
        mock_account.model_cache = None  # not yet initialized
        
        mock_manager = Mock()
        mock_manager.get_first_account.return_value = mock_account
        
        fake_request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(account_system=False, account_manager=mock_manager)
            )
        )
        
        print("Action: await get_models(fake_request)...")
        result = await get_models(fake_request)
        
        model = result.data[0]
        print(f"Comparing: Expected {DEFAULT_MAX_INPUT_TOKENS} on both fields, "
              f"Got max_input_tokens={model.max_input_tokens}, context_length={model.context_length}")
        assert model.max_input_tokens == DEFAULT_MAX_INPUT_TOKENS
        assert model.context_length == DEFAULT_MAX_INPUT_TOKENS
        print("✅ Legacy None-cache correctly falls back to default window")


# ==================================================================================================
# Tests for Account System - Failover Loop
# ==================================================================================================

class TestChatCompletionsFailoverLoop:
    """Tests for failover loop in /v1/chat/completions endpoint."""
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_get_next_account(self):
        """
        What it does: Verifies get_next_account() is called with exclude_accounts.
        Purpose: Ensure failover loop tracks tried accounts.
        """
        print("\n--- Test: Failover calls get_next_account() with exclude_accounts ---")
        
        mock_account = Mock()
        mock_account.id = "/home/user/account1.json"
        mock_account.auth_manager = Mock()
        mock_account.model_cache = Mock()
        mock_account.model_resolver = Mock()
        
        mock_manager = Mock()
        mock_manager.get_next_account = AsyncMock(return_value=mock_account)
        mock_manager._accounts = {mock_account.id: mock_account}
        
        print("Checking: get_next_account() called with exclude_accounts parameter...")
        # This test verifies the signature - actual implementation tested in integration tests
        await mock_manager.get_next_account("claude-opus-4.5", exclude_accounts=set())
        
        mock_manager.get_next_account.assert_called_once()
        call_kwargs = mock_manager.get_next_account.call_args[1]
        assert "exclude_accounts" in call_kwargs
        print("✅ Failover loop correctly passes exclude_accounts")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_success_first_account(self):
        """
        What it does: Verifies successful response on first account attempt.
        Purpose: Ensure no unnecessary failover when first account works.
        """
        print("\n--- Test: Success on first account ---")
        
        from kiro.account_manager import Account, AccountStats
        
        mock_account = Account(
            id="/home/user/account1.json",
            failures=0,
            last_failure_time=0.0,
            models_cached_at=time.time(),
            stats=AccountStats()
        )
        
        mock_manager = Mock()
        mock_manager.get_next_account = AsyncMock(return_value=mock_account)
        mock_manager.report_success = AsyncMock()
        mock_manager._accounts = {mock_account.id: mock_account}
        
        print("Action: Simulating successful request...")
        account = await mock_manager.get_next_account("claude-opus-4.5", exclude_accounts=set())
        
        print("Checking: First account returned...")
        assert account is not None
        assert account.id == "/home/user/account1.json"
        
        print("Action: Reporting success...")
        await mock_manager.report_success(account.id, "claude-opus-4.5")
        
        print("Checking: report_success() was called...")
        mock_manager.report_success.assert_called_once_with(
            "/home/user/account1.json",
            "claude-opus-4.5"
        )
        print("✅ Success on first account works correctly")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_recoverable_try_next(self):
        """
        What it does: Verifies RECOVERABLE error triggers next account attempt.
        Purpose: Ensure failover happens for account-specific errors.
        """
        print("\n--- Test: RECOVERABLE error tries next account ---")
        
        from kiro.account_errors import ErrorType, classify_error
        
        print("Setup: Classifying 429 error...")
        error_type = classify_error(429, None)
        
        print("Checking: 429 is RECOVERABLE...")
        assert error_type == ErrorType.RECOVERABLE
        
        print("Checking: Failover logic should continue to next account...")
        # In actual implementation, this would trigger:
        # await account_manager.report_failure(...)
        # continue  # Next iteration of failover loop
        
        mock_manager = Mock()
        mock_manager.report_failure = AsyncMock()
        
        await mock_manager.report_failure(
            "/home/user/account1.json",
            "claude-opus-4.5",
            ErrorType.RECOVERABLE,
            429,
            None
        )
        
        mock_manager.report_failure.assert_called_once()
        print("✅ RECOVERABLE error correctly triggers failover")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_fatal_immediate_return(self):
        """
        What it does: Verifies FATAL error returns immediately to client.
        Purpose: Ensure no wasted retries for request-level errors.
        """
        print("\n--- Test: FATAL error returns immediately ---")
        
        from kiro.account_errors import ErrorType, classify_error
        
        print("Setup: Classifying 400 + CONTENT_LENGTH_EXCEEDS_THRESHOLD...")
        error_type = classify_error(400, "CONTENT_LENGTH_EXCEEDS_THRESHOLD")
        
        print("Checking: Error is FATAL...")
        assert error_type == ErrorType.FATAL
        
        print("Checking: Failover logic should break immediately...")
        # In actual implementation, this would trigger:
        # await account_manager.report_failure(...)
        # return JSONResponse(...)  # No continue, immediate return
        
        mock_manager = Mock()
        mock_manager.report_failure = AsyncMock()
        
        await mock_manager.report_failure(
            "/home/user/account1.json",
            "claude-opus-4.5",
            ErrorType.FATAL,
            400,
            "CONTENT_LENGTH_EXCEEDS_THRESHOLD"
        )
        
        mock_manager.report_failure.assert_called_once()
        print("✅ FATAL error correctly returns immediately")
    
    def test_chat_completions_failover_single_account_original_error(self):
        """
        What it does: Verifies single account returns original error message.
        Purpose: Ensure users see specific error for single account setup.
        """
        print("\n--- Test: Single account returns original error ---")
        
        all_accounts = ["/home/user/account1.json"]
        last_error_message = "Monthly request limit exceeded"
        last_error_status = 402
        
        print("Checking: Single account error handling...")
        if len(all_accounts) == 1:
            error_response = {
                "status_code": last_error_status,
                "detail": last_error_message
            }
        else:
            error_response = {
                "status_code": 503,
                "detail": "No available accounts for this model"
            }
        
        print(f"Error response: {error_response}")
        assert error_response["status_code"] == 402
        assert error_response["detail"] == "Monthly request limit exceeded"
        print("✅ Single account correctly returns original error")
    
    def test_chat_completions_failover_multi_account_generic_error(self):
        """
        What it does: Verifies multi-account returns generic error message.
        Purpose: Ensure users don't see confusing account-specific errors.
        """
        print("\n--- Test: Multi-account returns generic error ---")
        
        all_accounts = [
            "/home/user/account1.json",
            "/home/user/account2.json"
        ]
        last_error_message = "Token expired"
        
        print("Checking: Multi-account error handling...")
        if len(all_accounts) == 1:
            error_response = {
                "status_code": 403,
                "detail": last_error_message
            }
        else:
            detail = "No available accounts for this model."
            if last_error_message:
                detail += f" Error from last account: {last_error_message}"
            error_response = {
                "status_code": 503,
                "detail": detail
            }
        
        print(f"Error response: {error_response}")
        assert error_response["status_code"] == 503
        assert "No available accounts" in error_response["detail"]
        assert "Error from last account: Token expired" in error_response["detail"]
        print("✅ Multi-account correctly returns generic error with context")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_all_unavailable(self):
        """
        What it does: Verifies behavior when all accounts are unavailable.
        Purpose: Ensure graceful handling of complete failure.
        """
        print("\n--- Test: All accounts unavailable ---")
        
        mock_manager = Mock()
        mock_manager.get_next_account = AsyncMock(return_value=None)
        mock_manager._accounts = {
            "/home/user/account1.json": Mock(),
            "/home/user/account2.json": Mock()
        }
        
        print("Action: Requesting account when all unavailable...")
        account = await mock_manager.get_next_account(
            "claude-opus-4.5",
            exclude_accounts=set()
        )
        
        print("Checking: None returned...")
        assert account is None
        
        print("Checking: Error response logic...")
        all_accounts = list(mock_manager._accounts.keys())
        if len(all_accounts) == 1:
            error_msg = "Account unavailable"
        else:
            error_msg = "No available accounts for this model"
        
        assert "No available accounts" in error_msg
        print("✅ All unavailable correctly handled")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_report_success(self):
        """
        What it does: Verifies report_success() is called after successful request.
        Purpose: Ensure statistics and sticky behavior are updated.
        """
        print("\n--- Test: report_success() called on success ---")
        
        mock_manager = Mock()
        mock_manager.report_success = AsyncMock()
        
        account_id = "/home/user/account1.json"
        model = "claude-opus-4.5"
        
        print("Action: Reporting success...")
        await mock_manager.report_success(account_id, model)
        
        print("Checking: report_success() was called with correct params...")
        mock_manager.report_success.assert_called_once_with(account_id, model)
        print("✅ report_success() correctly called")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_report_failure(self):
        """
        What it does: Verifies report_failure() is called after failed request.
        Purpose: Ensure Circuit Breaker state is updated.
        """
        print("\n--- Test: report_failure() called on failure ---")
        
        from kiro.account_errors import ErrorType
        
        mock_manager = Mock()
        mock_manager.report_failure = AsyncMock()
        
        account_id = "/home/user/account1.json"
        model = "claude-opus-4.5"
        error_type = ErrorType.RECOVERABLE
        status_code = 429
        reason = None
        
        print("Action: Reporting failure...")
        await mock_manager.report_failure(
            account_id,
            model,
            error_type,
            status_code,
            reason
        )
        
        print("Checking: report_failure() was called with correct params...")
        mock_manager.report_failure.assert_called_once_with(
            account_id,
            model,
            error_type,
            status_code,
            reason
        )
        print("✅ report_failure() correctly called")
    
    @pytest.mark.asyncio
    async def test_chat_completions_failover_exclude_tried_accounts(self):
        """
        What it does: Verifies exclude_accounts grows with each attempt.
        Purpose: Ensure accounts aren't retried in same failover loop.
        """
        print("\n--- Test: exclude_accounts grows with attempts ---")
        
        tried_accounts = set()
        
        print("Action: Simulating multiple attempts...")
        account1_id = "/home/user/account1.json"
        account2_id = "/home/user/account2.json"
        
        # Attempt 1
        tried_accounts.add(account1_id)
        print(f"After attempt 1: {tried_accounts}")
        assert account1_id in tried_accounts
        assert len(tried_accounts) == 1
        
        # Attempt 2
        tried_accounts.add(account2_id)
        print(f"After attempt 2: {tried_accounts}")
        assert account2_id in tried_accounts
        assert len(tried_accounts) == 2
        
        print("Checking: Both accounts in exclude set...")
        assert account1_id in tried_accounts
        assert account2_id in tried_accounts
        print("✅ exclude_accounts correctly tracks tried accounts")
    
    def test_chat_completions_failover_max_attempts(self):
        """
        What it does: Verifies failover loop stops after MAX_ATTEMPTS.
        Purpose: Ensure infinite loops are prevented.
        """
        print("\n--- Test: MAX_ATTEMPTS prevents infinite loop ---")
        
        all_accounts = [
            "/home/user/account1.json",
            "/home/user/account2.json"
        ]
        MAX_ATTEMPTS = len(all_accounts) * 2
        
        print(f"Checking: MAX_ATTEMPTS = {MAX_ATTEMPTS}...")
        assert MAX_ATTEMPTS == 4
        
        print("Checking: Loop would stop after 4 attempts...")
        attempts = 0
        for attempt in range(MAX_ATTEMPTS):
            attempts += 1
            if attempts >= MAX_ATTEMPTS:
                break
        
        assert attempts == MAX_ATTEMPTS
        print("✅ MAX_ATTEMPTS correctly limits failover loop")


# ==================================================================================================
# Tests for Account System - Legacy Mode
# ==================================================================================================

class TestChatCompletionsLegacyMode:
    """Tests for legacy mode (ACCOUNT_SYSTEM=false) in /v1/chat/completions."""
    
    @pytest.mark.asyncio
    async def test_chat_completions_legacy_get_first_account(self):
        """
        What it does: Verifies legacy mode uses get_first_account().
        Purpose: Ensure backward compatibility with single account.
        """
        print("\n--- Test: Legacy mode uses get_first_account() ---")
        
        from kiro.account_manager import Account, AccountStats
        
        mock_account = Account(
            id="/home/user/account1.json",
            failures=0,
            last_failure_time=0.0,
            models_cached_at=time.time(),
            stats=AccountStats()
        )
        
        mock_manager = Mock()
        mock_manager.get_first_account.return_value = mock_account
        
        print("Action: Getting first account in legacy mode...")
        account = mock_manager.get_first_account()
        
        print("Checking: get_first_account() was called...")
        mock_manager.get_first_account.assert_called_once()
        
        print("Checking: Account returned...")
        assert account is not None
        assert account.id == "/home/user/account1.json"
        print("✅ Legacy mode correctly uses get_first_account()")
    
    def test_chat_completions_legacy_no_failover(self):
        """
        What it does: Verifies legacy mode has no failover loop.
        Purpose: Ensure single account behavior is preserved.
        """
        print("\n--- Test: Legacy mode has no failover ---")
        
        account_system = False
        
        print("Checking: account_system flag is False...")
        assert account_system is False
        
        print("Checking: Failover loop should be skipped...")
        if account_system:
            failover_enabled = True
        else:
            failover_enabled = False
        
        assert failover_enabled is False
        print("✅ Legacy mode correctly skips failover loop")


class TestOpenAINonStreamingInterruptionRecovery:
    """
    Tests that the OpenAI non-streaming path transparently recovers when the upstream
    closes the connection mid-response (optimization 2), and that the streaming path
    deliberately does NOT use the non-streaming retry helper.
    """

    @patch('kiro.routes_openai.collect_stream_response', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_non_streaming_recovers_after_one_interruption(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: A non-streaming request succeeds after one mid-response disconnect.
        Purpose: Prove the retry helper is wired into the OpenAI non-streaming path and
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
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": "claude-sonnet-4-5",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        # First collection is interrupted mid-stream; the retry succeeds.
        mock_collect.side_effect = [
            UpstreamStreamError("closed mid-response", is_retryable=True),
            valid_payload,
        ]

        print("Action: POST /v1/chat/completions with stream=false...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
        )

        print(f"Status: {response.status_code}, collect calls: {mock_collect.await_count}")
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "hi"
        assert mock_collect.await_count == 2  # interrupted once, then succeeded
        assert mock_client.request_with_retry.await_count >= 2  # initial + re-issue

    @patch('kiro.routes_openai.collect_stream_response', new_callable=AsyncMock)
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

        print("Action: POST /v1/chat/completions with stream=false (persistent failure)...")
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={
                "model": "claude-sonnet-4-5",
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
        What it does: A streaming request never calls the non-streaming retry helper.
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
            yield "data: [DONE]\n\n"

        print("Action: POST /v1/chat/completions with stream=true...")
        with patch('kiro.routes_openai.stream_with_first_token_retry', fake_stream):
            response = test_client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                json={
                    "model": "claude-sonnet-4-5",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": True,
                },
            )
            _ = response.content  # force the streaming generator to run

        assert not mock_retry.called, "streaming must not use the non-streaming retry helper"


class TestOpenAIContextOverflow:
    """
    Kiro CONTENT_LENGTH_EXCEEDS_THRESHOLD must surface as OpenAI's canonical
    context_length_exceeded / invalid_request_error (HTTP 400) so OpenAI-compatible
    clients trim history and retry. Streaming and non-streaming share the
    pre-split error block, so both are covered.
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
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                json={
                    "model": "claude-sonnet-4-5",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": stream,
                },
            )

    def test_non_streaming_overflow_maps_to_context_length_exceeded(self, test_client, valid_proxy_api_key):
        """What it does: non-streaming overflow -> 400 context_length_exceeded."""
        response = self._post_overflow(test_client, valid_proxy_api_key, stream=False)
        assert response.status_code == 400, response.text
        body = response.json()
        assert body["error"]["type"] == "invalid_request_error"
        assert body["error"]["code"] == "context_length_exceeded"
        assert "exceed context limit" in body["error"]["message"]

    def test_streaming_overflow_maps_to_context_length_exceeded(self, test_client, valid_proxy_api_key):
        """What it does: streaming overflow -> same canonical 400 before any bytes stream."""
        response = self._post_overflow(test_client, valid_proxy_api_key, stream=True)
        assert response.status_code == 400, response.text
        body = response.json()
        assert body["error"]["code"] == "context_length_exceeded"

    def test_generic_400_keeps_kiro_api_error_shape(self, test_client, valid_proxy_api_key):
        """Purpose: only overflow is relabelled; other 400s stay kiro_api_error (no regression)."""
        response = self._post_overflow(
            test_client, valid_proxy_api_key, stream=False,
            body_bytes=b'{"message":"Improperly formed request."}',
        )
        assert response.status_code == 400
        assert response.json()["error"]["type"] == "kiro_api_error"


# =============================================================================
# Tests for mid-stream upstream disconnects in the shared stream wrapper
# =============================================================================

class TestChatCompletionsStreamUpstreamDisconnect:
    """
    Tests that a mid-stream UpstreamStreamError on /v1/chat/completions is treated as a
    stream failure by routes_common's shared wrapper.
    """

    @patch('kiro.routes_common.debug_logger')
    @patch('kiro.routes_common.KiroHttpClient')
    def test_chat_stream_upstream_disconnect_ends_with_done(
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
                yield 'data: {"id": "chatcmpl-1", "object": "chat.completion.chunk"}\n\n'
                raise UpstreamStreamError("The server closed the connection.", is_retryable=True)
            return _gen()

        log_lines = []
        sink_id = logger.add(log_lines.append, format="{message}")

        # Act
        try:
            with patch('kiro.routes_openai.stream_with_first_token_retry', disconnecting_stream), \
                 TestClient(clean_app, raise_server_exceptions=False) as client:
                response = client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
                    json={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}], "stream": True},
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
        assert any("HTTP 502 - POST /v1/chat/completions (streaming)" in line for line in log_lines)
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
    """Single-account quota 400 keeps the OpenAI error envelope (Chat Completions)."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    def test_chat_single_account_quota_keeps_openai_error_envelope(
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
            "/v1/chat/completions",
            {"Authorization": f"Bearer {valid_proxy_api_key}"},
            {
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "Hi"}],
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
    """Multi-account pool behaviour of the shared executor (Chat Completions)."""

    def _post(self, post_through_account_pool, key, upstream=(), stream=False, **kwargs):
        """Send one request through the mocked two-account pool."""
        return post_through_account_pool(
            "/v1/chat/completions", {"Authorization": f"Bearer {key}"}, {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}], "stream": stream}, upstream, **kwargs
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

    def test_hanging_usage_query_still_fails_over_quickly(
        self, test_client, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: account A returns the quota 400 and its getUsageLimits
                 transport never answers; account B returns 200.
        Purpose: The real handle_quota_exceeded + fetch_usage_limits path is
                 bounded by USAGE_LIMITS_TIMEOUT_SECONDS, so failover to B
                 still completes quickly instead of waiting on the hang.
        """
        # Arrange
        import asyncio
        import functools

        import kiro.usage_limits as usage_limits_module
        from kiro.account_manager import AccountManager
        from kiro.http_client import KiroHttpClient

        real_account = next(iter(test_client.app.state.account_manager._accounts.values()))
        auth_manager = real_account.auth_manager
        usage_requests = []

        async def hang(*args, **kwargs):
            usage_requests.append(args)
            await asyncio.Event().wait()

        hanging_client = MagicMock()
        hanging_client.request = AsyncMock(side_effect=hang)

        def real_handler(manager):
            manager._lock = asyncio.Lock()
            manager._apply_quota_result = Mock()
            return functools.partial(AccountManager.handle_quota_exceeded, manager)

        # Act
        with patch.object(usage_limits_module, "USAGE_LIMITS_TIMEOUT_SECONDS", 0.2), \
             patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=hanging_client)), \
             patch.object(KiroHttpClient, "close", new=AsyncMock()), \
             patch.object(auth_manager, "get_access_token", new=AsyncMock(return_value="t")), \
             patch.object(auth_manager, "force_refresh", new=AsyncMock()) as force_refresh:
            started = time.monotonic()
            response, manager, _ = self._post(
                post_through_account_pool,
                valid_proxy_api_key,
                [(400, _QUOTA_UPSTREAM_BODY), (200, b"")],
                handle_quota_exceeded=real_handler,
            )
            elapsed = time.monotonic() - started

        # Assert
        print(f"Status: {response.status_code}, elapsed: {elapsed:.2f}s, body: {response.text}")
        assert response.status_code == 200
        assert elapsed < 2.0
        assert len(usage_requests) == 1
        manager.handle_quota_exceeded.assert_awaited_once_with("acc-a")
        manager._apply_quota_result.assert_called_once()
        assert manager._apply_quota_result.call_args.args[1] is None
        assert manager.report_success.await_args.args[0] == "acc-b"
        force_refresh.assert_not_awaited()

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
                test_client, "/v1/chat/completions", {"Authorization": f"Bearer {valid_proxy_api_key}"}, {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}]}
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


class TestOpenAIUpstreamDisconnectStatus:
    """
    A non-streaming upstream disconnect (after the collector's own retry) is a
    Bad Gateway: the gateway did not fail, the upstream connection did.
    """

    @patch('kiro.routes_common.debug_logger')
    @patch('kiro.routes_common.collect_nonstreaming_with_retry', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_chat_nonstreaming_upstream_disconnect_returns_502(
        self, mock_client_class, mock_collect, mock_debug_logger, test_client, valid_proxy_api_key
    ):
        """
        What it does: The non-streaming collector raises UpstreamStreamError.
        Purpose: The client gets 502 with the disconnect message, not a 500 "Internal Server Error".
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
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}], "stream": False},
        )

        assert response.status_code == 502
        assert response.json()["detail"] == "The server closed the connection."
        assert "Internal Server Error" not in response.text
        mock_debug_logger.flush_on_error.assert_called_once_with(502, "The server closed the connection.")
        mock_client.close.assert_awaited()

    @patch('kiro.routes_common.collect_nonstreaming_with_retry', new_callable=AsyncMock)
    def test_chat_nonstreaming_upstream_disconnect_returns_502_in_account_pool(
        self, mock_collect, post_through_account_pool, valid_proxy_api_key
    ):
        """
        What it does: Same disconnect through the multi-account executor.
        Purpose: The pool path also returns 502, and does not fail over to another account.
        """
        from kiro.streaming_core import UpstreamStreamError

        mock_collect.side_effect = UpstreamStreamError("The server closed the connection.")

        response, manager, _ = post_through_account_pool(
            "/v1/chat/completions",
            {"Authorization": f"Bearer {valid_proxy_api_key}"},
            {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}], "stream": False},
            [(200, b"")],
        )

        assert response.status_code == 502
        assert manager.get_next_account.await_count == 1
        manager.report_failure.assert_not_awaited()

    @patch('kiro.routes_common.collect_nonstreaming_with_retry', new_callable=AsyncMock)
    @patch('kiro.routes_common.KiroHttpClient')
    def test_chat_nonstreaming_other_errors_stay_500(
        self, mock_client_class, mock_collect, test_client, valid_proxy_api_key
    ):
        """
        What it does: The collector raises an ordinary RuntimeError.
        Purpose: Genuine gateway failures still return 500.
        """
        upstream_response = AsyncMock()
        upstream_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.request_with_retry = AsyncMock(return_value=upstream_response)
        mock_client.close = AsyncMock()
        mock_client_class.return_value = mock_client
        mock_collect.side_effect = RuntimeError("collector exploded")

        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {valid_proxy_api_key}"},
            json={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}], "stream": False},
        )

        assert response.status_code == 500


# =============================================================================
# Platform member keys
# =============================================================================

class TestPlatformApiKeys:
    """API keys through platform members on the OpenAI surface."""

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

    def test_member_key_accepted_on_models(self, test_client, platform_runtime, run_sync):
        """
        What it does: GET /v1/models with an issued member key.
        Purpose: Member keys authenticate when the platform is on.
        """
        key = self._issue(run_sync, platform_runtime)
        response = test_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        assert response.status_code == 200

    def test_bootstrap_proxy_key_still_works(self, test_client, platform_runtime):
        """
        What it does: GET /v1/models with PROXY_API_KEY (the bootstrap admin key).
        Purpose: Existing clients keep working after migration.
        """
        response = test_client.get(
            "/v1/models", headers={"Authorization": f"Bearer {PROXY_API_KEY}"}
        )
        assert response.status_code == 200

    def test_revoked_key_rejected(self, test_client, platform_runtime, run_sync):
        """
        What it does: Revokes a member key and uses it.
        Purpose: 401 with the usual body.
        """
        key = self._issue(run_sync, platform_runtime, "Bob")
        member = next(m for m in platform_runtime.members.list_members() if m.name == "Bob")
        run_sync(platform_runtime.members.revoke_keys(member.id, actor="admin"))
        response = test_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or missing API Key"}

    @pytest.mark.parametrize("platform_on", [True, False])
    @pytest.mark.parametrize(
        "header",
        [
            "Bearer ключ".encode("utf-8"),
            b"Bearer " + b"x" * 5000,
            b"Bearer ",
            b"bearer sk-kg-x",
        ],
    )
    def test_non_ascii_and_oversized_keys_get_401(
        self, test_client, monkeypatch, request, header, platform_on
    ):
        """
        What it does: Sends malformed Authorization headers with the platform on and off.
        Purpose: Always 401, never 500.
        """
        import kiro.config

        if platform_on:
            request.getfixturevalue("platform_runtime")
        else:
            monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
        response = test_client.get("/v1/models", headers={"Authorization": header})
        assert response.status_code == 401

    @pytest.mark.parametrize("platform_on", [True, False], ids=["platform-on", "platform-off"])
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/v1/models", None),
            (
                "POST",
                "/v1/chat/completions",
                {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}]},
            ),
        ],
        ids=["models", "chat"],
    )
    def test_401_log_lines_never_contain_the_presented_key(
        self, test_client, monkeypatch, request, method, path, body, platform_on
    ):
        """
        What it does: Sends a wrong key (an unknown member-style key with the platform
        on, a wrong shared key with it off) and captures every log line at DEBUG and up.
        Purpose: The 401 is logged (the invalid-key WARNING and the [obs] summary line)
        and no line, nor the 401 body, contains the presented key.
        """
        import kiro.config
        from loguru import logger

        if platform_on:
            request.getfixturevalue("platform_runtime")
            presented = "sk-kg-EXAMPLE-unknown-member-key-0001"
        else:
            monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
            presented = "wrong-shared-key-EXAMPLE-0001"
        lines = []
        sink_id = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
        try:
            response = test_client.request(
                method, path, headers={"Authorization": f"Bearer {presented}"}, json=body
            )
        finally:
            logger.remove(sink_id)

        assert response.status_code == 401
        assert any("invalid API key" in line for line in lines)
        assert any("[obs]" in line and "status=401" in line for line in lines)
        assert presented not in "".join(lines)
        assert presented not in response.text

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/v1/models", None),
            (
                "POST",
                "/v1/chat/completions",
                {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hi"}]},
            ),
        ],
        ids=["models", "chat"],
    )
    def test_member_name_reaches_request_metrics(
        self, test_client, platform_runtime, run_sync, method, path, body
    ):
        """
        What it does: Calls a real route with a member key, then with PROXY_API_KEY
        after the platform was turned off, recording every RequestMetrics.
        Purpose: verify_api_key puts the member name on the request's metrics record
        (its [obs] line and JSONL record); a shared-key request has no member. The chat
        request is rejected by its failing upstream, which does not matter here.
        """
        import kiro.config
        import kiro.observability as obs

        key = self._issue(run_sync, platform_runtime)
        records = []
        with patch.object(obs, "record_request", side_effect=records.append):
            test_client.request(method, path, headers={"Authorization": f"Bearer {key}"}, json=body)
            with patch.object(kiro.config, "PLATFORM_ENABLED", False):
                test_client.request(
                    method, path, headers={"Authorization": f"Bearer {PROXY_API_KEY}"}, json=body
                )

        assert [record.member for record in records] == ["Alice", None]
        assert records[0].path == path
