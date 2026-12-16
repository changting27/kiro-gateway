# -*- coding: utf-8 -*-

"""
Common fixtures and utilities for testing Kiro Gateway.

Provides test isolation from external services and global state.
All tests MUST be completely isolated from the network.
"""

import asyncio
import functools
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
import pytest
import time
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    Callable,
    Coroutine,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
    TypeVar,
)
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from datetime import datetime, timezone

if TYPE_CHECKING:
    # Type checkers only: no kiro module may be imported before the isolation below
    from kiro.platform.runtime import PlatformRuntime


# =============================================================================
# Process-wide isolation from real credentials and configuration
# =============================================================================
#
# This block runs when pytest imports conftest.py, before any test module
# imports kiro.config. It must stay above every import of kiro or main.
#
# Without it, kiro.config reads the developer's .env (for example
# ACCOUNT_SYSTEM=true and a real KIRO_CLI_DB_FILE), and any test that reloads
# kiro.config resets ACCOUNTS_CONFIG_FILE / ACCOUNTS_STATE_FILE to the real
# credentials.json / state.json. A later test_client then starts the app on
# real accounts and the mocked token refresh writes fake tokens into the real
# kiro-cli database.

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOME = Path(os.path.expanduser("~")).resolve()

TEST_SANDBOX = Path(tempfile.mkdtemp(prefix="kiro-gateway-tests-")).resolve()
TEST_WORKDIR = TEST_SANDBOX / "work"
TEST_WORKDIR.mkdir()

# Credential sources and paths that must never come from the developer's setup.
_REMOVED_ENV_VARS = (
    "KIRO_CLI_DB_FILE",
    "KIRO_CREDS_FILE",
    "REFRESH_TOKEN",
    "PROFILE_ARN",
    "KIRO_EXTRA_CA_CERTS",
    "VPN_PROXY_URL",
    "DEBUG_MODE",
    "DEBUG_DIR",
    "PLATFORM_ENABLED",
    "PLATFORM_ADMIN_SECRET",
    "PLATFORM_DATA_DIR",
    "PLATFORM_SSO_START_URL",
    "PLATFORM_SSO_REGION",
    "PLATFORM_PROFILE_ARN",
    "PLATFORM_TEAM_MODE",
    "PLATFORM_ALLOW_PLAIN_HTTP",
    "PLATFORM_ALLOWED_HOSTS",
    "PLATFORM_DEFAULT_CONCURRENCY",
    "PLATFORM_USAGE_RETENTION_DAYS",
    "PLATFORM_SNAPSHOT_KEEP",
    "SSL_CERTFILE",
    "SSL_KEYFILE",
)
_TEST_ENV = {
    # python-dotenv >= 1.1 honours this; the file guard below catches older versions.
    "PYTHON_DOTENV_DISABLED": "1",
    "ACCOUNT_SYSTEM": "false",
    "ACCOUNTS_CONFIG_FILE": str(TEST_SANDBOX / "credentials.json"),
    "ACCOUNTS_STATE_FILE": str(TEST_SANDBOX / "state.json"),
    "PROXY_API_KEY": "test_proxy_key_12345",
    "HYPOTHESIS_STORAGE_DIRECTORY": str(TEST_SANDBOX / "hypothesis"),
    "KIRO_TEST_SANDBOX": str(TEST_SANDBOX),
    "PLATFORM_DATA_DIR": str(TEST_SANDBOX / "platform"),
}
for _name in _REMOVED_ENV_VARS:
    os.environ.pop(_name, None)
os.environ.update(_TEST_ENV)

_ORIGINAL_CWD = os.getcwd()

# Paths no test may open, connect to, rename, or delete. The list is the same on
# every OS; a location that does not exist on the current platform is harmless.
_PROTECTED_DIRS = tuple(
    os.path.realpath(str(_HOME / part))
    for part in (
        ".local/share/kiro-cli",
        ".local/share/amazon-q",
        "AppData/Local/kiro-cli",  # kiro-cli on Windows (%LOCALAPPDATA%\kiro-cli)
        ".kiro-accounts",
        ".kiro",
        ".aws/sso",
        ".local/state/kiro-gateway/platform",
        "AppData/Local/kiro-gateway/platform",
    )
)
_PROTECTED_REPO_PREFIXES = (".env", "credentials.json", "state.json")
_ALLOWED_REPO_FILES = (".env.example",)
_GUARDED_EVENTS = {
    "open",
    "sqlite3.connect",
    "os.remove",
    "os.rename",
    "os.truncate",
    "os.chmod",
    "os.chown",
    "os.utime",
    "shutil.copyfile",
    "shutil.move",
}

isolation_violations: List[str] = []
_guard_state = threading.local()


def _normalize_audited_path(raw: Any) -> Optional[str]:
    """
    Turn an audited path argument into an absolute, symlink-free path.

    Args:
        raw: Path argument from an audit event (str, bytes, PathLike, or fd).

    Returns:
        The resolved path, or None if the argument is not a filesystem path.
    """
    if raw is None or isinstance(raw, int):
        return None
    try:
        path = os.fsdecode(os.fspath(raw))
    except TypeError:
        return None
    if path.startswith("file:"):
        path = path[len("file:"):].split("?", 1)[0]
    if not path or path == ":memory:":
        return None
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def is_protected_path(path: str) -> bool:
    """
    Check whether a resolved path holds real credentials or real configuration.

    Args:
        path: Absolute, resolved path.

    Returns:
        True if tests must not touch the path.
    """
    for directory in _PROTECTED_DIRS:
        if path == directory or path.startswith(directory + os.sep):
            return True
    parent, name = os.path.split(path)
    if parent == str(_REPO_ROOT) and name not in _ALLOWED_REPO_FILES:
        return name.startswith(_PROTECTED_REPO_PREFIXES)
    return False


def _protected_path_guard(event: str, args: tuple) -> None:
    """
    Audit hook that blocks file access to real credentials and configuration.

    Args:
        event: Audit event name.
        args: Audit event arguments.

    Raises:
        PermissionError: If the event targets a protected path.
    """
    if event not in _GUARDED_EVENTS or getattr(_guard_state, "active", False):
        return
    _guard_state.active = True
    try:
        candidates = args[:2] if event in ("os.rename", "shutil.copyfile", "shutil.move") else args[:1]
        for raw in candidates:
            path = _normalize_audited_path(raw)
            if path is not None and is_protected_path(path):
                message = f"test isolation: blocked {event} on protected path {path}"
                isolation_violations.append(message)
                raise PermissionError(message)
    finally:
        _guard_state.active = False


sys.addaudithook(_protected_path_guard)


def pytest_sessionstart(session) -> None:
    """
    Switch to an empty working directory before any test module is imported.

    kiro.config reads ".env" relative to the working directory, and the
    defaults credentials.json / state.json / debug_logs are relative too.
    This runs after pytest has resolved testpaths (which are relative to the
    invocation directory) and before collection imports kiro.config.

    Args:
        session: pytest session.
    """
    os.chdir(TEST_WORKDIR)


def pytest_unconfigure(config) -> None:
    """
    Restore the working directory and remove the test sandbox.

    Args:
        config: pytest config object.
    """
    os.chdir(_ORIGINAL_CWD)
    shutil.rmtree(TEST_SANDBOX, ignore_errors=True)


def pytest_sessionfinish(session, exitstatus) -> None:
    """
    Fail the session if any code touched a protected path, even outside a test.

    Args:
        session: pytest session.
        exitstatus: Exit status computed so far.
    """
    if isolation_violations:
        print("\n".join(["", "TEST ISOLATION VIOLATIONS:", *isolation_violations]))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


import httpx
from fastapi.testclient import TestClient


# =============================================================================
# Event Loop Fixtures
# =============================================================================

@pytest.fixture(scope="session")
def event_loop():
    """
    Creates an event loop for the entire test session.
    Required for proper async fixture operation.
    """
    print("Creating event loop for test session...")
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    print("Closing event loop...")
    loop.close()


# =============================================================================
# Environment Fixtures
# =============================================================================

@pytest.fixture(scope="session", autouse=True)
def setup_test_environment(tmp_path_factory):
    """
    CRITICAL FIXTURE: Sets up isolated test environment.
    
    Creates temporary credentials.json and state.json to prevent:
    1. Tests failing when .env doesn't exist
    2. Pollution of working directory with test files
    
    This fixture:
    - Creates temporary directory for test files
    - Creates mock credentials.json with valid test data
    - Creates mock Kiro credentials file
    - Patches config paths to use temporary files
    """
    print("🔧 Setting up isolated test environment...")

    # Use the process-wide sandbox: ACCOUNTS_CONFIG_FILE / ACCOUNTS_STATE_FILE in
    # the environment already point here, so a reload of kiro.config keeps
    # pointing at these test files instead of the real ones.
    tmp_dir = TEST_SANDBOX

    # Create mock Kiro credentials file (JSON format)
    mock_kiro_creds = {
        "accessToken": "mock_access_token_from_fixture",
        "refreshToken": "mock_refresh_token_from_fixture",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/mock",
        "region": "us-east-1"
    }
    mock_creds_file = tmp_dir / "mock_kiro_creds.json"
    mock_creds_file.write_text(json.dumps(mock_kiro_creds, indent=2))
    
    # Create credentials.json pointing to mock file
    credentials_data = [
        {
            "type": "json",
            "path": str(mock_creds_file),
            "enabled": True
        }
    ]
    creds_file = Path(os.environ["ACCOUNTS_CONFIG_FILE"])
    creds_file.write_text(json.dumps(credentials_data, indent=2))

    # Patch config paths to use temporary files
    import kiro.config
    original_creds_file = kiro.config.ACCOUNTS_CONFIG_FILE
    original_state_file = kiro.config.ACCOUNTS_STATE_FILE
    
    kiro.config.ACCOUNTS_CONFIG_FILE = str(creds_file)
    kiro.config.ACCOUNTS_STATE_FILE = str(tmp_dir / "state.json")
    
    print(f"✅ Test credentials: {creds_file}")
    print(f"✅ Test state: {tmp_dir / 'state.json'}")
    
    yield
    
    # Restore original paths
    kiro.config.ACCOUNTS_CONFIG_FILE = original_creds_file
    kiro.config.ACCOUNTS_STATE_FILE = original_state_file
    
    print("🧹 Test environment cleaned up")


@pytest.fixture(autouse=True)
def restore_kiro_config_module():
    """
    Undo any reload or attribute change of kiro.config made by a test.

    Several tests reload kiro.config to exercise environment parsing. A reload
    replaces every setting, so without this the reloaded values would leak into
    every later test and make results depend on test order.

    Yields:
        None
    """
    module = sys.modules.get("kiro.config")
    snapshot = dict(module.__dict__) if module is not None else None
    yield
    if module is None or sys.modules.get("kiro.config") is not module:
        return
    for name in [key for key in module.__dict__ if key not in snapshot]:
        del module.__dict__[name]
    module.__dict__.update(snapshot)


@pytest.fixture
def ide_client_profile(monkeypatch):
    """
    Use the Kiro IDE request shape (KIRO_CLIENT_PROFILE=ide) for one test.

    Tests that assert the IDE wire format (AI_EDITOR origin, modelId on history
    entries, system prompt merged into the first user message, placeholder text
    on tool turns) opt in with this fixture; the default profile is "cli".
    """
    monkeypatch.setattr("kiro.config.KIRO_CLIENT_PROFILE", "ide")


@pytest.fixture
def cli_client_profile(monkeypatch):
    """Use the kiro-cli request shape (KIRO_CLIENT_PROFILE=cli) for one test."""
    monkeypatch.setattr("kiro.config.KIRO_CLIENT_PROFILE", "cli")


@pytest.fixture
def isolation_guard():
    """
    Expose the process-wide isolation guard to tests that verify it.

    Returns:
        Dict with the sandbox path, the repository root, the home directory,
        the is_protected_path() predicate, and the shared violation list.
    """
    return {
        "sandbox": TEST_SANDBOX,
        "repo_root": _REPO_ROOT,
        "home": _HOME,
        "is_protected_path": is_protected_path,
        "violations": isolation_violations,
    }


@pytest.fixture
def mock_env_vars(monkeypatch):
    """
    Mocks environment variables for isolation from real credentials.
    """
    print("Setting up mocked environment variables...")
    monkeypatch.setenv("REFRESH_TOKEN", "test_refresh_token_abcdef")
    monkeypatch.setenv("PROXY_API_KEY", "test_proxy_key_12345")
    monkeypatch.setenv("PROFILE_ARN", "arn:aws:codewhisperer:us-east-1:123456789:profile/test")
    monkeypatch.setenv("KIRO_REGION", "us-east-1")
    return {
        "REFRESH_TOKEN": "test_refresh_token_abcdef",
        "PROXY_API_KEY": "test_proxy_key_12345",
        "PROFILE_ARN": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
        "KIRO_REGION": "us-east-1"
    }


# =============================================================================
# Token and Authentication Fixtures
# =============================================================================

@pytest.fixture
def valid_kiro_token():
    """Returns a valid mock Kiro access token."""
    return "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.test_kiro_access_token"


@pytest.fixture
def mock_kiro_token_response(valid_kiro_token):
    """
    Factory for creating mock Kiro token refresh endpoint responses.
    """
    def _create_response(expires_in: int = 3600, token: str = None):
        return {
            "accessToken": token or valid_kiro_token,
            "refreshToken": "new_refresh_token_xyz",
            "expiresIn": expires_in,
            "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test"
        }
    return _create_response


@pytest.fixture
def valid_proxy_api_key():
    """
    Returns the actual PROXY_API_KEY that the application is using.
    
    This reads the value from kiro.config, which was loaded when the app
    was imported. This ensures tests use the same key the app validates against.
    """
    from kiro.config import PROXY_API_KEY
    return PROXY_API_KEY


@pytest.fixture
def invalid_proxy_api_key():
    """Returns an invalid API key for negative tests."""
    return "invalid_wrong_secret_key"


@pytest.fixture
def auth_headers(valid_proxy_api_key):
    """
    Factory for creating valid and invalid Authorization headers.
    """
    def _create_headers(api_key: str = None, invalid: bool = False):
        if invalid:
            return {"Authorization": "Bearer wrong_key_123"}
        key = api_key or valid_proxy_api_key
        return {"Authorization": f"Bearer {key}"}
    
    return _create_headers


# =============================================================================
# Kiro Models Fixtures
# =============================================================================

@pytest.fixture
def mock_kiro_models_response():
    """
    Mock successful response from Kiro API for ListAvailableModels.
    """
    return {
        "models": [
            {
                "modelId": "claude-sonnet-4.5",
                "displayName": "Claude Sonnet 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            },
            {
                "modelId": "claude-opus-4.5",
                "displayName": "Claude Opus 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            },
            {
                "modelId": "claude-haiku-4.5",
                "displayName": "Claude Haiku 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            }
        ]
    }


# =============================================================================
# Kiro Streaming Response Fixtures
# =============================================================================

@pytest.fixture
def mock_kiro_streaming_chunks():
    """
    Returns a list of mock SSE chunks from Kiro API for streaming response.
    Covers: regular text, tool calls, usage.
    """
    return [
        # Chunk 1: Text start
        b'{"content":"Hello"}',
        # Chunk 2: Text continuation
        b'{"content":" World!"}',
        # Chunk 3: Tool call start
        b'{"name":"get_weather","toolUseId":"call_abc123"}',
        # Chunk 4: Tool call input
        b'{"input":"{\\"location\\": \\"Moscow\\"}"}',
        # Chunk 5: Tool call stop
        b'{"stop":true}',
        # Chunk 6: Usage
        b'{"usage":1.5}',
        # Chunk 7: Context usage
        b'{"contextUsagePercentage":25.5}',
    ]

@pytest.fixture
def mock_kiro_simple_text_chunks():
    """
    Mock simple text response from Kiro (without tool calls).
    """
    return [
        b'{"content":"This is a complete response."}',
        b'{"usage":0.5}',
        b'{"contextUsagePercentage":10.0}',
    ]


@pytest.fixture
def mock_kiro_stream_with_usage():
    """
    Mock Kiro SSE response with usage information.
    """
    return [
        b'{"content":"Final text."}',
        b'{"usage":1.3}',
        b'{"contextUsagePercentage":50.0}',
    ]


# =============================================================================
# OpenAI Request Fixtures
# =============================================================================

@pytest.fixture
def sample_openai_chat_request():
    """
    Factory for creating valid OpenAI chat completion requests.
    """
    def _create_request(
        model: str = "claude-sonnet-4-5",
        messages: list = None,
        stream: bool = False,
        temperature: float = None,
        max_tokens: int = None,
        tools: list = None,
        **kwargs
    ):
        if messages is None:
            messages = [{"role": "user", "content": "Hello, AI!"}]
        
        request = {
            "model": model,
            "messages": messages,
            "stream": stream
        }
        
        if temperature is not None:
            request["temperature"] = temperature
        if max_tokens is not None:
            request["max_tokens"] = max_tokens
        if tools is not None:
            request["tools"] = tools
        
        request.update(kwargs)
        return request
    
    return _create_request


@pytest.fixture
def sample_tool_definition():
    """
    Sample tool definition for testing tool calling.
    """
    return {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather for a location",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "City name"}
                },
                "required": ["location"]
            }
        }
    }


# =============================================================================
# HTTP Client Fixtures
# =============================================================================

@pytest.fixture
async def mock_httpx_client():
    """
    Creates a mocked httpx.AsyncClient for isolation from network requests.
    """
    print("Creating mocked httpx.AsyncClient...")
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    
    # Mock methods
    mock_client.post = AsyncMock()
    mock_client.get = AsyncMock()
    mock_client.aclose = AsyncMock()
    mock_client.build_request = Mock()
    mock_client.send = AsyncMock()
    mock_client.is_closed = False
    
    return mock_client


@pytest.fixture
def mock_httpx_response():
    """
    Factory for creating mocked httpx.Response objects.
    """
    def _create_response(
        status_code: int = 200,
        json_data: Dict[str, Any] = None,
        text: str = None,
        stream_chunks: list = None
    ):
        print(f"Creating mock httpx.Response (status={status_code})...")
        mock_response = AsyncMock(spec=httpx.Response)
        mock_response.status_code = status_code
        
        if json_data is not None:
            mock_response.json = Mock(return_value=json_data)
        
        if text is not None:
            mock_response.text = text
            mock_response.content = text.encode()
        
        if stream_chunks is not None:
            # For streaming responses
            async def mock_aiter_bytes():
                for chunk in stream_chunks:
                    yield chunk
            
            mock_response.aiter_bytes = mock_aiter_bytes
        
        mock_response.raise_for_status = Mock()
        mock_response.aclose = AsyncMock()
        mock_response.aread = AsyncMock(return_value=b'{"error": "mocked error"}')
        
        return mock_response
    
    return _create_response


# =============================================================================
# Global Network Blocking
# =============================================================================

@pytest.fixture(scope="session", autouse=True)
def block_all_network_calls():
    """
    CRITICAL FIXTURE: Globally blocks ALL network calls.
    Ensures that NO test can make a real network request.
    
    Provides mock responses for:
    - Token refresh (Kiro Desktop Auth and AWS SSO OIDC)
    - ListAvailableModels API
    - Streaming responses (for route tests)
    """
    
    # Create a mock that will be used for all AsyncClient instances
    mock_async_client = AsyncMock(spec=httpx.AsyncClient)

    # Mock response for token refresh (Kiro Desktop Auth format)
    # Used by KiroAuthManager._refresh_token_kiro_desktop()
    mock_token_response = AsyncMock(spec=httpx.Response)
    mock_token_response.status_code = 200
    mock_token_response.json.return_value = {
        "accessToken": "mock_access_token_global_fixture",
        "refreshToken": "mock_refresh_token_global_fixture",
        "expiresIn": 3600,
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/mock"
    }
    mock_token_response.raise_for_status = Mock()

    # Mock response for ListAvailableModels
    # Used by AccountManager._initialize_account()
    mock_models_response = AsyncMock(spec=httpx.Response)
    mock_models_response.status_code = 200
    mock_models_response.json.return_value = {
        "models": [
            {
                "modelId": "claude-sonnet-4.5",
                "displayName": "Claude Sonnet 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            },
            {
                "modelId": "claude-opus-4.5",
                "displayName": "Claude Opus 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            }
        ]
    }
    mock_models_response.raise_for_status = Mock()

    # Mock streaming response for route tests
    # Used by test_routes_openai.py and test_routes_anthropic.py
    mock_streaming_response = AsyncMock(spec=httpx.Response)
    mock_streaming_response.status_code = 200
    
    # Create proper bytes chunks for streaming (NOT AsyncMock)
    async def mock_aiter_bytes():
        """Generator that yields real bytes chunks, not AsyncMock objects."""
        chunks = [
            b'{"content":"Hello"}',
            b'{"content":" World"}',
            b'{"usage":1.0}',
        ]
        for chunk in chunks:
            yield chunk
    
    mock_streaming_response.aiter_bytes = mock_aiter_bytes
    mock_streaming_response.raise_for_status = Mock()
    mock_streaming_response.aclose = AsyncMock()

    # Mock HTTP methods to return appropriate responses
    # POST: token refresh or streaming (context-dependent)
    # GET/request: ListAvailableModels
    mock_async_client.post = AsyncMock(return_value=mock_token_response)
    mock_async_client.get = AsyncMock(return_value=mock_models_response)
    mock_async_client.request = AsyncMock(return_value=mock_models_response)
    mock_async_client.send = AsyncMock(return_value=mock_streaming_response)
    
    # Mock stream() method for streaming requests
    # Returns a context manager that yields streaming response
    async def mock_stream(*args, **kwargs):
        """Mock stream() method that returns streaming response."""
        class StreamContextManager:
            async def __aenter__(self):
                return mock_streaming_response
            async def __aexit__(self, *args):
                pass
        return StreamContextManager()
    
    mock_async_client.stream = mock_stream
    
    # Mock context manager
    mock_async_client.__aenter__ = AsyncMock(return_value=mock_async_client)
    mock_async_client.__aexit__ = AsyncMock()
    mock_async_client.aclose = AsyncMock()
    mock_async_client.is_closed = False

    # Every kiro module calls httpx.AsyncClient through the shared httpx module, so
    # this one patch covers all of them. The stand-in is a real subclass rather than
    # a Mock: tests also build AsyncMock(spec=httpx.AsyncClient) while it is active,
    # and Python 3.11+ raises InvalidSpecError when a spec is itself a Mock.
    class _NetworkBlockedAsyncClient(httpx.AsyncClient):
        """httpx.AsyncClient stand-in whose every construction returns the shared mock."""

        def __new__(cls, *args: Any, **kwargs: Any) -> AsyncMock:
            """
            Return the shared mock client instead of a real, network-capable client.

            Args:
                *args: Positional arguments passed to httpx.AsyncClient (ignored).
                **kwargs: Keyword arguments passed to httpx.AsyncClient (ignored).

            Returns:
                The session-wide mock AsyncClient.
            """
            return mock_async_client

    patchers = [patch("httpx.AsyncClient", new=_NetworkBlockedAsyncClient)]
    
    # Start patchers
    for patcher in patchers:
        patcher.start()
    
    print("🛡️ GLOBAL NETWORK BLOCKING ACTIVATED")
    
    yield

    # Stop patchers
    for patcher in patchers:
        patcher.stop()
    
    print("🛡️ GLOBAL NETWORK BLOCKING DEACTIVATED")


# =============================================================================
# Platform Fixtures
# =============================================================================

T = TypeVar("T")


def run_in_thread(coro: Coroutine[Any, Any, T]) -> T:
    """
    Run a coroutine to completion on a fresh event loop in a worker thread.

    Lets sync fixtures drive async setup without touching the test's own loop.

    Args:
        coro: The coroutine to run.

    Returns:
        The coroutine's result.

    Raises:
        BaseException: Whatever the coroutine raised.
    """
    outcome: Dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["value"] = asyncio.run(coro)
        except BaseException as exc:  # re-raised in the caller's thread
            outcome["error"] = exc

    worker = threading.Thread(target=target)
    worker.start()
    worker.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


@pytest.fixture(scope="session", autouse=True)
def low_cost_admin_secret_scrypt():
    """
    Derive admin-secret fingerprints at scrypt n = 2**4 for the whole session.

    Every PlatformRuntime start runs scrypt once, at 2**14 in production
    (about 30 ms), and most platform tests start a runtime. Stored values
    record their own n and verify with it, so the lower cost changes no
    behaviour; test_platform_sessions.py checks the production constant.

    Yields:
        None.
    """
    from kiro.platform import sessions

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sessions, "FINGERPRINT_SCRYPT_N", 2**4)
        yield


@pytest.fixture
def run_sync() -> Callable[[Coroutine[Any, Any, T]], T]:
    """
    Expose run_in_thread to tests (test modules must not import tests.conftest).

    Returns:
        The run_in_thread function.
    """
    return run_in_thread


@pytest.fixture
def platform_clock() -> Callable[[], float]:
    """
    The time source platform_runtime builds its services with.

    A test module overrides this fixture to give the runtime a clock it
    controls, so values the test computes match what the server computes.

    Returns:
        time.time.
    """
    return time.time


@pytest.fixture
def platform_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform_clock: Callable[[], float]
) -> Iterator["PlatformRuntime"]:
    """
    An active PlatformRuntime on tmp_path with PLATFORM_ENABLED on.

    Only kiro.config.PLATFORM_ENABLED (the request-path reader) is patched, so a
    test_client lifespan still starts the way main.PLATFORM_ENABLED says.

    Args:
        tmp_path: The test's temporary directory (the runtime's data lives under it).
        monkeypatch: Patches kiro.config.PLATFORM_ENABLED for the test.
        platform_clock: The runtime's time source (time.time unless overridden).

    Yields:
        The PlatformRuntime.
    """
    import kiro.config
    from kiro.platform.active import set_active_runtime
    from kiro.platform.runtime import PlatformRuntime
    from kiro.platform.settings import PlatformSettings

    settings = PlatformSettings.for_tests(tmp_path / "platform")
    runtime = run_in_thread(PlatformRuntime.create(settings, platform_clock))
    try:
        set_active_runtime(runtime)
        monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", True)
        yield runtime
    finally:
        set_active_runtime(None)
        run_in_thread(runtime.close())


def _platform_db_rows(runtime: "PlatformRuntime", sql: str) -> List[Tuple[Any, ...]]:
    """
    Read rows from a runtime's platform.db with a separate connection.

    The store's worker thread is not involved, so the read works from any
    thread and loop, and sees every committed write.

    Args:
        runtime: The runtime whose database to read.
        sql: A SELECT statement.

    Returns:
        The result rows as tuples.
    """
    import sqlite3

    conn = sqlite3.connect(str(runtime.store.db_path))
    try:
        return [tuple(row) for row in conn.execute(sql)]
    finally:
        conn.close()


@pytest.fixture
def platform_rows(
    platform_runtime: "PlatformRuntime",
) -> Callable[[str], List[Tuple[Any, ...]]]:
    """
    Read rows from the platform_runtime database (usage: ``platform_rows(sql)``).

    Args:
        platform_runtime: The test's active runtime.

    Returns:
        A function running one SELECT on its platform.db with its own connection.
    """
    return functools.partial(_platform_db_rows, platform_runtime)


# =============================================================================
# Application Fixtures
# =============================================================================

@pytest.fixture
def clean_app():
    """
    Returns a "clean" application instance for each test.
    """
    print("Importing application for test...")
    from main import app
    # Reset all dependency overrides before test
    app.dependency_overrides = {}
    return app


@pytest.fixture
def test_client(clean_app):
    """
    Creates a FastAPI TestClient for synchronous endpoint tests,
    properly handling lifespan events.
    """
    print("Creating TestClient with lifespan support...")
    with TestClient(clean_app) as client:
        yield client
    print("Closing TestClient...")


@pytest.fixture
async def async_test_client(clean_app):
    """
    Creates an asynchronous test client for async endpoints.
    """
    print("Creating async test client...")
    from httpx import AsyncClient, ASGITransport
    
    transport = ASGITransport(app=clean_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    
    print("Closing async test client...")


# =============================================================================
# KiroAuthManager Fixtures
# =============================================================================

@pytest.fixture
def mock_auth_manager():
    """
    Creates a mocked KiroAuthManager for tests.
    """
    from kiro.auth import KiroAuthManager
    
    manager = KiroAuthManager(
        refresh_token="test_refresh_token",
        profile_arn="arn:aws:codewhisperer:us-east-1:123456789:profile/test",
        region="us-east-1"
    )
    
    # Set valid token
    manager._access_token = "test_access_token"
    manager._expires_at = datetime.now(timezone.utc).replace(
        year=2099  # Far in the future
    )
    
    return manager


@pytest.fixture
def expired_auth_manager():
    """
    Creates a KiroAuthManager with an expired token.
    """
    from kiro.auth import KiroAuthManager
    
    manager = KiroAuthManager(
        refresh_token="test_refresh_token",
        profile_arn="arn:aws:codewhisperer:us-east-1:123456789:profile/test",
        region="us-east-1"
    )
    
    # Set expired token
    manager._access_token = "expired_token"
    manager._expires_at = datetime.now(timezone.utc).replace(
        year=2020  # In the past
    )
    
    return manager


# =============================================================================
# ModelInfoCache Fixtures
# =============================================================================

@pytest.fixture
def sample_models_data():
    """
    Returns a list of models for testing ModelInfoCache.
    """
    return [
        {
            "modelId": "claude-sonnet-4",
            "displayName": "Claude Sonnet 4",
            "tokenLimits": {
                "maxInputTokens": 200000,
                "maxOutputTokens": 8192
            }
        },
        {
            "modelId": "claude-opus-4.5",
            "displayName": "Claude Opus 4.5",
            "tokenLimits": {
                "maxInputTokens": 200000,
                "maxOutputTokens": 8192
            }
        },
        {
            "modelId": "claude-haiku-4.5",
            "displayName": "Claude Haiku 4.5",
            "tokenLimits": {
                "maxInputTokens": 100000,
                "maxOutputTokens": 4096
            }
        }
    ]


@pytest.fixture
def empty_model_cache():
    """
    Creates an empty ModelInfoCache.
    """
    from kiro.cache import ModelInfoCache
    return ModelInfoCache()


@pytest.fixture
async def populated_model_cache(mock_kiro_models_response):
    """
    Creates a ModelInfoCache with pre-populated data.
    """
    from kiro.cache import ModelInfoCache
    
    cache = ModelInfoCache()
    await cache.update(mock_kiro_models_response["models"])
    return cache


# =============================================================================
# Time Fixtures
# =============================================================================

@pytest.fixture
def mock_time():
    """
    Mocks time.time() for predictable behavior in tests.
    """
    with patch('time.time') as mock:
        # Fixed point in time: 2024-01-01 12:00:00
        mock.return_value = 1704110400.0
        yield mock


@pytest.fixture
def mock_datetime():
    """
    Mocks datetime.now() for predictable behavior.
    """
    fixed_time = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    
    with patch('kiro.auth.datetime') as mock_dt:
        mock_dt.now.return_value = fixed_time
        mock_dt.fromisoformat = datetime.fromisoformat
        mock_dt.fromtimestamp = datetime.fromtimestamp
        yield mock_dt


# =============================================================================
# Temporary File Fixtures
# =============================================================================

@pytest.fixture
def temp_creds_file(tmp_path):
    """
    Creates a temporary credentials file for tests (Kiro Desktop format).
    """
    creds_file = tmp_path / "kiro-auth-token.json"
    creds_data = {
        "accessToken": "file_access_token",
        "refreshToken": "file_refresh_token",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
        "region": "us-east-1"
    }
    creds_file.write_text(json.dumps(creds_data))
    return str(creds_file)


@pytest.fixture
def temp_aws_sso_creds_file(tmp_path):
    """
    Creates a temporary credentials file for tests (AWS SSO OIDC format).
    Contains clientId and clientSecret, indicating AWS SSO OIDC authentication.
    """
    creds_file = tmp_path / "aws-sso-cache.json"
    creds_data = {
        "accessToken": "aws_sso_access_token",
        "refreshToken": "aws_sso_refresh_token",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "region": "us-east-1",
        "clientId": "test_client_id_12345",
        "clientSecret": "test_client_secret_67890"
    }
    creds_file.write_text(json.dumps(creds_data))
    return str(creds_file)


@pytest.fixture
def temp_sqlite_db(tmp_path):
    """
    Creates a temporary SQLite database for tests (kiro-cli format).
    
    Contains auth_kv table with keys:
    - 'codewhisperer:odic:token': JSON with access_token, refresh_token, expires_at, region
    - 'codewhisperer:odic:device-registration': JSON with client_id, client_secret
    """
    import sqlite3
    
    db_file = tmp_path / "data.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    # Create auth_kv table
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert token data
    token_data = {
        "access_token": "sqlite_access_token",
        "refresh_token": "sqlite_refresh_token",
        "expires_at": "2099-01-01T00:00:00Z",
        "region": "eu-west-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    
    # Insert device registration data
    registration_data = {
        "client_id": "sqlite_client_id",
        "client_secret": "sqlite_client_secret",
        "region": "eu-west-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:device-registration", json.dumps(registration_data))
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture
def temp_sqlite_db_token_only(tmp_path):
    """
    Creates a SQLite database with token only (without device-registration).
    Used for testing partial loading.
    """
    import sqlite3
    
    db_file = tmp_path / "data_token_only.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    token_data = {
        "access_token": "partial_access_token",
        "refresh_token": "partial_refresh_token",
        "region": "ap-southeast-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture
def temp_sqlite_db_invalid_json(tmp_path):
    """
    Creates a SQLite database with invalid JSON in value.
    Used for testing error handling.
    """
    import sqlite3
    
    db_file = tmp_path / "data_invalid.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert invalid JSON
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", "not a valid json {{{")
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture
def mock_aws_sso_oidc_token_response():
    """
    Factory for creating mock AWS SSO OIDC token endpoint responses.
    """
    def _create_response(
        access_token: str = "new_aws_sso_access_token",
        refresh_token: str = "new_aws_sso_refresh_token",
        expires_in: int = 3600
    ):
        return {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "expiresIn": expires_in,
            "tokenType": "Bearer"
        }
    return _create_response


@pytest.fixture
def temp_debug_dir(tmp_path):
    """
    Creates a temporary directory for debug files.
    """
    debug_dir = tmp_path / "debug_logs"
    debug_dir.mkdir()
    return debug_dir


# =============================================================================
# Parser Fixtures
# =============================================================================

@pytest.fixture
def aws_event_parser():
    """
    Creates an AwsEventStreamParser instance for tests.
    """
    from kiro.parsers import AwsEventStreamParser
    return AwsEventStreamParser()


# =============================================================================
# Test Utilities
# =============================================================================

def create_kiro_content_chunk(content: str) -> bytes:
    """Utility for creating a Kiro SSE chunk with content."""
    return f'{{"content":"{content}"}}'.encode()


def create_kiro_tool_start_chunk(name: str, tool_id: str) -> bytes:
    """Utility for creating a Kiro SSE chunk with tool call start."""
    return f'{{"name":"{name}","toolUseId":"{tool_id}"}}'.encode()


def create_kiro_tool_input_chunk(input_json: str) -> bytes:
    """Utility for creating a Kiro SSE chunk with tool call input."""
    escaped = input_json.replace('"', '\\"')
    return f'{{"input":"{escaped}"}}'.encode()


def create_kiro_tool_stop_chunk() -> bytes:
    """Utility for creating a Kiro SSE chunk with tool call stop."""
    return b'{"stop":true}'


def create_kiro_usage_chunk(usage: float) -> bytes:
    """Utility for creating a Kiro SSE chunk with usage."""
    return f'{{"usage":{usage}}}'.encode()


def create_kiro_context_usage_chunk(percentage: float) -> bytes:
    """Utility for creating a Kiro SSE chunk with context usage."""
    return f'{{"contextUsagePercentage":{percentage}}}'.encode()


# =============================================================================
# Social Login Fixtures (for new functionality)
# =============================================================================

@pytest.fixture
def temp_sqlite_db_social(tmp_path):
    """
    Creates a temporary SQLite database with social login credentials.
    
    Contains auth_kv table with key:
    - 'kirocli:social:token': JSON with access_token, refresh_token, expires_at, provider
    
    This simulates kiro-cli with Google/GitHub social login (no client_id/client_secret).
    """
    import sqlite3
    
    db_file = tmp_path / "data_social.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    # Create auth_kv table
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert social login token data
    token_data = {
        "access_token": "social_access_token",
        "refresh_token": "social_refresh_token",
        "expires_at": "2099-01-01T00:00:00Z",
        "provider": "google",
        "profile_arn": "arn:aws:codewhisperer:us-east-1:123456789:profile/social",
        "region": "us-east-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("kirocli:social:token", json.dumps(token_data))
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture
def temp_sqlite_db_all_keys(tmp_path):
    """
    Creates a SQLite database with ALL three token keys.
    
    Used for testing key priority:
    1. kirocli:social:token (highest priority)
    2. kirocli:odic:token
    3. codewhisperer:odic:token (lowest priority)
    """
    import sqlite3
    
    db_file = tmp_path / "data_all_keys.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert all three keys with different tokens
    social_data = {
        "access_token": "social_token",
        "refresh_token": "social_refresh",
        "expires_at": "2099-01-01T00:00:00Z",
        "provider": "google"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("kirocli:social:token", json.dumps(social_data))
    )
    
    odic_data = {
        "access_token": "odic_token",
        "refresh_token": "odic_refresh",
        "expires_at": "2099-01-01T00:00:00Z"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("kirocli:odic:token", json.dumps(odic_data))
    )
    
    legacy_data = {
        "access_token": "legacy_token",
        "refresh_token": "legacy_refresh",
        "expires_at": "2099-01-01T00:00:00Z"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(legacy_data))
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


# =============================================================================
# Enterprise Kiro IDE Fixtures (Issue #45)
# =============================================================================

@pytest.fixture
def temp_enterprise_ide_creds_file(tmp_path):
    """
    Creates a temporary credentials file for Enterprise Kiro IDE.
    
    Contains:
    - clientIdHash: Hash used to locate device registration file
    - refreshToken, accessToken, expiresAt, region
    
    This simulates Enterprise Kiro IDE with IdC (AWS IAM Identity Center) login.
    """
    creds_file = tmp_path / "kiro-auth-token.json"
    creds_data = {
        "accessToken": "enterprise_access_token",
        "refreshToken": "enterprise_refresh_token",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/enterprise",
        "region": "us-east-1",
        "clientIdHash": "abc123def456"
    }
    creds_file.write_text(json.dumps(creds_data))
    return str(creds_file)


@pytest.fixture
def temp_enterprise_device_registration(tmp_path):
    """
    Creates a temporary device registration file for Enterprise Kiro IDE.
    
    Located at: ~/.aws/sso/cache/{clientIdHash}.json
    Contains: clientId, clientSecret
    """
    # Create .aws/sso/cache directory structure
    aws_dir = tmp_path / ".aws" / "sso" / "cache"
    aws_dir.mkdir(parents=True, exist_ok=True)
    
    # Create device registration file
    device_reg_file = aws_dir / "abc123def456.json"
    device_reg_data = {
        "clientId": "enterprise_client_id_12345",
        "clientSecret": "enterprise_client_secret_67890",
        "region": "us-east-1"
    }
    device_reg_file.write_text(json.dumps(device_reg_data))
    
    return str(device_reg_file)


@pytest.fixture
def temp_enterprise_ide_complete(tmp_path, monkeypatch):
    """
    Creates a complete Enterprise IDE setup with both credentials and device registration.
    
    Returns tuple: (creds_file_path, device_reg_file_path)
    """
    # Mock Path.home() to return tmp_path
    monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
    
    # Create credentials file
    creds_file = tmp_path / "kiro-auth-token.json"
    creds_data = {
        "accessToken": "enterprise_access_token",
        "refreshToken": "enterprise_refresh_token",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/enterprise",
        "region": "us-east-1",
        "clientIdHash": "abc123def456"
    }
    creds_file.write_text(json.dumps(creds_data))
    
    # Create device registration file
    aws_dir = tmp_path / ".aws" / "sso" / "cache"
    aws_dir.mkdir(parents=True, exist_ok=True)
    
    device_reg_file = aws_dir / "abc123def456.json"
    device_reg_data = {
        "clientId": "enterprise_client_id_12345",
        "clientSecret": "enterprise_client_secret_67890",
        "region": "us-east-1"
    }
    device_reg_file.write_text(json.dumps(device_reg_data))
    
    return (str(creds_file), str(device_reg_file))


# =============================================================================
# API Region Auto-Detection Fixtures
# =============================================================================

@pytest.fixture
def temp_sqlite_db_with_profile_arn(tmp_path):
    """
    Creates SQLite database with state table containing profile ARN.
    
    Tables:
    - auth_kv: token data with SSO region=eu-west-1
    - state: profile ARN with API region=eu-central-1
    
    This simulates kiro-cli with profile ARN that has different API region.
    """
    import sqlite3
    
    db_file = tmp_path / "data_with_arn.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    # Create auth_kv table
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert token data with SSO region
    token_data = {
        "access_token": "arn_access_token",
        "refresh_token": "arn_refresh_token",
        "expires_at": "2099-01-01T00:00:00Z",
        "region": "eu-west-1"  # SSO region
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    
    # Insert device registration
    registration_data = {
        "client_id": "test_client_id",
        "client_secret": "test_client_secret",
        "region": "eu-west-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:device-registration", json.dumps(registration_data))
    )
    
    # Create state table with profile ARN
    cursor.execute("""
        CREATE TABLE state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert profile with ARN containing different API region
    profile_data = {
        "arn": "arn:aws:codewhisperer:eu-central-1:123456789012:profile/test-profile",
        "name": "test-profile"
    }
    cursor.execute(
        "INSERT INTO state (key, value) VALUES (?, ?)",
        ("api.codewhisperer.profile", json.dumps(profile_data))
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture
def temp_sqlite_db_with_empty_state_table(tmp_path):
    """
    Creates SQLite database with empty state table (no profile key).
    
    Used for testing fallback behavior when state table exists but has no profile.
    """
    import sqlite3
    
    db_file = tmp_path / "data_empty_state.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    # Create auth_kv table
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert token data
    token_data = {
        "access_token": "empty_state_access",
        "refresh_token": "empty_state_refresh",
        "expires_at": "2099-01-01T00:00:00Z",
        "region": "us-west-2"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    
    # Create empty state table
    cursor.execute("""
        CREATE TABLE state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture(params=[
    "not-an-arn",
    "arn:aws:codewhisperer",
    "arn:aws:codewhisperer:INVALID_REGION:account:profile",
    "arn:aws:codewhisperer::account:profile",
])
def temp_sqlite_db_with_invalid_arn(tmp_path, request):
    """
    Creates SQLite database with invalid ARN formats.
    
    Parametrized fixture that tests various invalid ARN formats:
    - Not an ARN at all
    - Too short ARN
    - Invalid region format
    - Empty region
    """
    import sqlite3
    
    db_file = tmp_path / f"data_invalid_arn_{request.param_index}.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    # Create auth_kv table
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert token data
    token_data = {
        "access_token": "invalid_arn_access",
        "refresh_token": "invalid_arn_refresh",
        "expires_at": "2099-01-01T00:00:00Z",
        "region": "ap-southeast-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    
    # Create state table with invalid ARN
    cursor.execute("""
        CREATE TABLE state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    profile_data = {
        "arn": request.param,  # Invalid ARN from parametrize
        "name": "test-profile"
    }
    cursor.execute(
        "INSERT INTO state (key, value) VALUES (?, ?)",
        ("api.codewhisperer.profile", json.dumps(profile_data))
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


@pytest.fixture
def temp_sqlite_db_with_malformed_state_json(tmp_path):
    """
    Creates SQLite database with malformed JSON in state table.
    
    Used for testing graceful error handling when state table contains invalid JSON.
    """
    import sqlite3
    
    db_file = tmp_path / "data_malformed_state.sqlite3"
    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    
    # Create auth_kv table
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert token data
    token_data = {
        "access_token": "malformed_state_access",
        "refresh_token": "malformed_state_refresh",
        "expires_at": "2099-01-01T00:00:00Z",
        "region": "ap-south-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    
    # Create state table with malformed JSON
    cursor.execute("""
        CREATE TABLE state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    # Insert malformed JSON
    cursor.execute(
        "INSERT INTO state (key, value) VALUES (?, ?)",
        ("api.codewhisperer.profile", "not a valid json {{{")
    )
    
    conn.commit()
    conn.close()
    
    return str(db_file)


# =============================================================================
# Account System Fixtures
# =============================================================================

@pytest.fixture
def sample_credentials_single_account():
    """
    Sample credentials.json with single account (JSON type).
    """
    return [
        {
            "type": "json",
            "path": "~/.aws/sso/cache/kiro-auth-token.json",
            "enabled": True
        }
    ]


@pytest.fixture
def sample_credentials_multi_account():
    """
    Sample credentials.json with multiple accounts (different types).
    """
    return [
        {
            "type": "json",
            "path": "~/.aws/sso/cache/main.json",
            "enabled": True
        },
        {
            "type": "sqlite",
            "path": "~/.local/share/kiro-cli/data.sqlite3",
            "enabled": True
        },
        {
            "type": "refresh_token",
            "refresh_token": "eyJhbGc...",
            "profile_arn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
            "region": "us-east-1",
            "enabled": True
        }
    ]


@pytest.fixture
def sample_credentials_with_folder():
    """
    Sample credentials.json with folder scanning.
    """
    return [
        {
            "type": "json",
            "path": "/home/user/kiro-accounts/",
            "enabled": True
        }
    ]


@pytest.fixture
def sample_credentials_with_disabled():
    """
    Sample credentials.json with disabled account.
    """
    return [
        {
            "type": "json",
            "path": "~/.aws/sso/cache/main.json",
            "enabled": True
        },
        {
            "type": "json",
            "path": "~/.aws/sso/cache/disabled.json",
            "enabled": False
        }
    ]


@pytest.fixture
def sample_credentials_with_overrides():
    """
    Sample credentials.json with per-account region overrides.
    """
    return [
        {
            "type": "json",
            "path": "~/.aws/sso/cache/eu-account.json",
            "enabled": True,
            "profile_arn": "arn:aws:codewhisperer:eu-central-1:123456789:profile/eu",
            "region": "eu-west-1",
            "api_region": "eu-central-1"
        }
    ]


@pytest.fixture
def sample_state_empty():
    """
    Empty state.json (initial state).
    """
    return {
        "current_account_index": 0,
        "model_to_accounts": {},
        "accounts": {}
    }


@pytest.fixture
def sample_state_with_data():
    """
    Sample state.json with runtime data.
    """
    return {
        "current_account_index": 0,
        "model_to_accounts": {
            "claude-opus-4.5": {
                "accounts": [
                    "/home/user/.aws/sso/cache/main.json",
                    "/home/user/.local/share/kiro-cli/data.sqlite3"
                ]
            },
            "claude-sonnet-4.5": {
                "accounts": ["/home/user/.aws/sso/cache/main.json"]
            }
        },
        "accounts": {
            "/home/user/.aws/sso/cache/main.json": {
                "failures": 0,
                "last_failure_time": 0.0,
                "models_cached_at": 1704110400.0,
                "stats": {
                    "total_requests": 150,
                    "successful_requests": 145,
                    "failed_requests": 5
                }
            },
            "/home/user/.local/share/kiro-cli/data.sqlite3": {
                "failures": 2,
                "last_failure_time": 1704114000.0,
                "models_cached_at": 1704106800.0,
                "stats": {
                    "total_requests": 50,
                    "successful_requests": 48,
                    "failed_requests": 2
                }
            }
        }
    }


@pytest.fixture
def sample_state_with_failures():
    """
    Sample state.json with account failures (Circuit Breaker state).
    """
    return {
        "current_account_index": 0,
        "model_to_accounts": {
            "claude-opus-4.5": {
                "accounts": [
                    "/home/user/.aws/sso/cache/main.json",
                    "/home/user/.aws/sso/cache/backup.json"
                ]
            }
        },
        "accounts": {
            "/home/user/.aws/sso/cache/main.json": {
                "failures": 5,
                "last_failure_time": 1704110400.0,
                "models_cached_at": 1704106800.0,
                "stats": {
                    "total_requests": 100,
                    "successful_requests": 95,
                    "failed_requests": 5
                }
            },
            "/home/user/.aws/sso/cache/backup.json": {
                "failures": 0,
                "last_failure_time": 0.0,
                "models_cached_at": 1704110400.0,
                "stats": {
                    "total_requests": 10,
                    "successful_requests": 10,
                    "failed_requests": 0
                }
            }
        }
    }


@pytest.fixture
def temp_credentials_json(tmp_path, sample_credentials_single_account):
    """
    Creates a temporary credentials.json file.
    
    Factory fixture that accepts credentials data.
    """
    def _create_file(credentials_data=None):
        if credentials_data is None:
            credentials_data = sample_credentials_single_account
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps(credentials_data, indent=2))
        return str(creds_file)
    
    return _create_file


@pytest.fixture
def temp_state_json(tmp_path, sample_state_empty):
    """
    Creates a temporary state.json file.
    
    Factory fixture that accepts state data.
    """
    def _create_file(state_data=None):
        if state_data is None:
            state_data = sample_state_empty
        
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(state_data, indent=2))
        return str(state_file)
    
    return _create_file


@pytest.fixture
def temp_credentials_folder(tmp_path):
    """
    Creates a temporary folder with multiple credential files.
    
    Returns tuple: (folder_path, list_of_created_files)
    """
    folder = tmp_path / "kiro-accounts"
    folder.mkdir()
    
    # Create valid JSON credentials
    valid_file1 = folder / "account1.json"
    valid_file1.write_text(json.dumps({
        "accessToken": "token1",
        "refreshToken": "refresh1",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test1",
        "region": "us-east-1"
    }))
    
    valid_file2 = folder / "account2.json"
    valid_file2.write_text(json.dumps({
        "accessToken": "token2",
        "refreshToken": "refresh2",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test2",
        "region": "us-east-1"
    }))
    
    # Create invalid file (should be skipped)
    invalid_file = folder / "invalid.json"
    invalid_file.write_text("not a valid json {{{")
    
    # Create non-JSON file (should be skipped)
    text_file = folder / "readme.txt"
    text_file.write_text("This is not a credentials file")
    
    return (str(folder), [str(valid_file1), str(valid_file2)])


@pytest.fixture
def mock_account():
    """
    Creates a mock Account object with all dependencies.
    """
    from kiro.account_manager import Account, AccountStats
    from kiro.auth import KiroAuthManager
    from kiro.cache import ModelInfoCache
    from kiro.model_resolver import ModelResolver
    
    # Create mock auth_manager
    auth_manager = KiroAuthManager(
        refresh_token="test_refresh_token",
        profile_arn="arn:aws:codewhisperer:us-east-1:123456789:profile/test",
        region="us-east-1"
    )
    auth_manager._access_token = "test_access_token"
    auth_manager._expires_at = datetime(2099, 1, 1, tzinfo=timezone.utc)
    
    # Create mock model_cache
    model_cache = ModelInfoCache()
    
    # Create mock model_resolver
    model_resolver = ModelResolver(
        cache=model_cache,
        hidden_models={},
        aliases={},
        hidden_from_list=set()
    )
    
    # Create Account
    account = Account(
        id="/home/user/.aws/sso/cache/test.json",
        auth_manager=auth_manager,
        model_cache=model_cache,
        model_resolver=model_resolver,
        failures=0,
        last_failure_time=0.0,
        models_cached_at=time.time(),
        stats=AccountStats()
    )
    
    return account


@pytest.fixture
def mock_account_manager(tmp_path):
    """
    Creates a mock AccountManager with temporary files.
    
    Factory fixture that accepts credentials and state data.
    """
    async def _create_manager(credentials_data=None, state_data=None):
        from kiro.account_manager import AccountManager
        
        # Create temporary files
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        if credentials_data is None:
            credentials_data = [
                {
                    "type": "json",
                    "path": str(tmp_path / "test.json"),
                    "enabled": True
                }
            ]
            # Create the test.json file
            test_creds = tmp_path / "test.json"
            test_creds.write_text(json.dumps({
                "accessToken": "test_token",
                "refreshToken": "test_refresh",
                "expiresAt": "2099-01-01T00:00:00.000Z",
                "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
                "region": "us-east-1"
            }))
        
        creds_file.write_text(json.dumps(credentials_data, indent=2))
        
        if state_data is not None:
            state_file.write_text(json.dumps(state_data, indent=2))
        
        # Create AccountManager
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(state_file)
        )
        
        return manager
    
    return _create_manager


@pytest.fixture
def mock_list_models_response():
    """
    Mock response from Kiro API /ListAvailableModels endpoint.
    
    Returns list of models for account initialization.
    """
    return {
        "models": [
            {
                "modelId": "claude-opus-4.5",
                "displayName": "Claude Opus 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            },
            {
                "modelId": "claude-sonnet-4.5",
                "displayName": "Claude Sonnet 4.5",
                "tokenLimits": {
                    "maxInputTokens": 200000,
                    "maxOutputTokens": 8192
                }
            },
            {
                "modelId": "claude-haiku-4.5",
                "displayName": "Claude Haiku 4.5",
                "tokenLimits": {
                    "maxInputTokens": 100000,
                    "maxOutputTokens": 4096
                }
            }
        ]
    }


@pytest.fixture
def mock_kiro_error_response():
    """
    Factory for creating mock Kiro API error responses.
    """
    def _create_error(status_code: int, reason: str = None, message: str = None):
        error_data = {
            "message": message or "Improperly formed request."
        }
        if reason:
            error_data["reason"] = reason
        
        return {
            "status_code": status_code,
            "json": error_data,
            "text": json.dumps(error_data)
        }
    
    return _create_error


@pytest.fixture
def temp_account_credentials_files(tmp_path):
    """
    Creates multiple temporary credential files for multi-account testing.
    
    Returns dict with account_id -> file_path mapping.
    """
    files = {}
    
    # Account 1: JSON (Kiro Desktop)
    account1 = tmp_path / "account1.json"
    account1.write_text(json.dumps({
        "accessToken": "token1",
        "refreshToken": "refresh1",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test1",
        "region": "us-east-1"
    }))
    files["account1"] = str(account1)
    
    # Account 2: JSON (AWS SSO OIDC)
    account2 = tmp_path / "account2.json"
    account2.write_text(json.dumps({
        "accessToken": "token2",
        "refreshToken": "refresh2",
        "expiresAt": "2099-01-01T00:00:00.000Z",
        "region": "us-east-1",
        "clientId": "client_id_2",
        "clientSecret": "client_secret_2"
    }))
    files["account2"] = str(account2)
    
    # Account 3: SQLite
    import sqlite3
    account3 = tmp_path / "account3.sqlite3"
    conn = sqlite3.connect(str(account3))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE auth_kv (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    token_data = {
        "access_token": "token3",
        "refresh_token": "refresh3",
        "expires_at": "2099-01-01T00:00:00Z",
        "region": "us-east-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:token", json.dumps(token_data))
    )
    registration_data = {
        "client_id": "client_id_3",
        "client_secret": "client_secret_3",
        "region": "us-east-1"
    }
    cursor.execute(
        "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
        ("codewhisperer:odic:device-registration", json.dumps(registration_data))
    )
    conn.commit()
    conn.close()
    files["account3"] = str(account3)
    
    return files


# =============================================================================
# Multi-account pool fixture (shared executor failover tests)
# =============================================================================

# The metering payload uses Kiro's real field order (unit fields before usage)
POOL_SUCCESS_CHUNKS = [
    b'{"content":"Hello"}',
    b'{"unit":"credit","unitPlural":"credits","usage":1.0}',
]


def _pool_upstream(status: int, body: bytes = b"") -> AsyncMock:
    """
    Build one mocked upstream Kiro response.

    Args:
        status: HTTP status code.
        body: Error body for non-200 responses.

    Returns:
        AsyncMock shaped like an httpx.Response.
    """
    upstream = AsyncMock()
    upstream.status_code = status
    upstream.headers = {"content-type": "application/json"}

    async def _aiter():
        for chunk in POOL_SUCCESS_CHUNKS:
            yield chunk

    upstream.aiter_bytes = _aiter
    upstream.aclose = AsyncMock()
    upstream.aread = AsyncMock(return_value=body)
    return upstream


@pytest.fixture
def post_through_account_pool(test_client):
    """
    Send one request through the account-system executor with a mocked
    two-account pool (``acc-a``, ``acc-b``) and scripted upstream responses.

    The returned callable takes ``(endpoint, headers, body, upstream)`` where
    ``upstream`` is a list of ``(status, body_bytes)`` answered in order, plus
    keyword options ``accounts_available``, ``quota_limited``,
    ``earliest_recovery``, ``wall_now``, ``monotonic_now`` (a callable) and
    ``handle_quota_exceeded`` (a callable taking the mock manager and
    returning the coroutine function to use instead of the default AsyncMock).
    It returns ``(response, manager, http_client)``.
    """
    from kiro.account_manager import Account

    app = test_client.app

    def _post(
        endpoint,
        headers,
        body,
        upstream=(),
        *,
        accounts_available=True,
        quota_limited=False,
        earliest_recovery=None,
        wall_now=1_000_000.0,
        monotonic_now=None,
        handle_quota_exceeded=None,
    ):
        real_manager = app.state.account_manager
        real = next(iter(real_manager._accounts.values()))
        accounts = {
            account_id: Account(
                id=account_id,
                auth_manager=real.auth_manager,
                model_cache=real.model_cache,
                model_resolver=real.model_resolver,
            )
            for account_id in ("acc-a", "acc-b")
        }

        async def get_next_account(model, exclude_accounts=None, session_key=None):
            if not accounts_available:
                return None
            for account_id, account in accounts.items():
                if account_id not in (exclude_accounts or set()):
                    return account
            return None

        manager = MagicMock()
        manager._accounts = accounts
        manager.get_next_account = AsyncMock(side_effect=get_next_account)
        manager.report_success = AsyncMock()
        manager.report_failure = AsyncMock()
        manager.handle_quota_exceeded = AsyncMock(
            side_effect=handle_quota_exceeded(manager) if handle_quota_exceeded else None
        )
        manager.has_quota_limited_accounts = Mock(return_value=quota_limited)
        manager.get_earliest_recovery = Mock(return_value=earliest_recovery)
        manager.get_model_max_input_tokens = Mock(return_value=200000)

        http_client = AsyncMock()
        http_client.request_with_retry = AsyncMock(
            side_effect=[_pool_upstream(status, data) for status, data in upstream]
        )
        http_client.client = AsyncMock()
        http_client.close = AsyncMock()

        clock = monotonic_now if monotonic_now is not None else (lambda: 0.0)
        previous_manager = app.state.account_manager
        previous_account_system = app.state.account_system
        app.state.account_manager = manager
        app.state.account_system = True
        try:
            with patch("kiro.routes_common.KiroHttpClient", return_value=http_client), \
                 patch("kiro.routes_common.debug_logger", new=Mock()), \
                 patch("kiro.routes_common.ACCOUNT_FAILOVER_MAX_SECONDS", 120), \
                 patch("kiro.routes_common._wall_now", return_value=wall_now), \
                 patch("kiro.routes_common._monotonic_now", side_effect=clock):
                response = test_client.post(endpoint, headers=headers, json=body)
        finally:
            app.state.account_manager = previous_manager
            app.state.account_system = previous_account_system
        return response, manager, http_client

    return _post
