# Tests for Kiro Gateway

A comprehensive set of unit and integration tests for Kiro Gateway, providing full coverage of all system components.

## Testing Philosophy: Complete Network Isolation

**The key principle of this test suite is 100% isolation from real network requests.**

This is achieved through a global, automatically applied fixture `block_all_network_calls` in `tests/conftest.py`. It intercepts and blocks any attempts by `httpx.AsyncClient` to establish connections at the application level.

**Benefits:**
1.  **Reliability**: Tests don't depend on external API availability or network state.
2.  **Speed**: Absence of real network delays makes test execution instant.
3.  **Security**: Guarantees that test runs never use real credentials.

Any attempt to make an unauthorized network call will result in immediate test failure with an error, ensuring strict isolation control.

The suite is also isolated from real credentials and configuration. Before any `kiro` module is imported, `tests/conftest.py` removes the credential environment variables (`KIRO_CLI_DB_FILE`, `KIRO_CREDS_FILE`, `REFRESH_TOKEN`, ...), disables `.env` loading, forces `ACCOUNT_SYSTEM=false`, points `ACCOUNTS_CONFIG_FILE` / `ACCOUNTS_STATE_FILE` at a per-session temporary sandbox, and runs the session from an empty working directory. A Python audit hook then raises `PermissionError` on any open, sqlite3 connect, rename or delete of the kiro-cli / AWS SSO credential directories or the repository's `.env`, `credentials.json` and `state.json` (and their backups), and any such attempt fails the session. An autouse fixture restores `kiro.config` after each test, so reloading it in one test cannot change the next test's settings.

## Running Tests

### Supported platforms

The suite must pass on Linux with Python 3.10 and on Windows with Python 3.13. `.github/workflows/tests.yml` runs both on every push and pull request to `main` and `develop`. Keep tests platform-neutral: build paths with `pathlib`, avoid characters Windows forbids in file names (`<>:"|?*`), and set both `HOME` and `USERPROFILE` when a test depends on `~`.

### Installing Dependencies

```bash
# Main project dependencies
pip install -r requirements.txt

# Additional testing dependencies
pip install pytest pytest-asyncio hypothesis
```

### Running All Tests

```bash
# Run the entire test suite
pytest

# Run with verbose output
pytest -v

# Run with verbose output and coverage
pytest -v -s --tb=short

# Run only unit tests
pytest tests/unit/ -v

# Run only integration tests
pytest tests/integration/ -v

# Run a specific file
pytest tests/unit/test_auth_manager.py -v

# Run a specific test
pytest tests/unit/test_auth_manager.py::TestKiroAuthManagerInitialization::test_initialization_stores_credentials -v
```

### pytest Options

```bash
# Stop on first failure
pytest -x

# Show local variables on errors
pytest -l

# Run in parallel mode (requires pytest-xdist)
pip install pytest-xdist
pytest -n auto
```

## Test Structure

```
tests/
├── conftest.py                      # Shared fixtures and utilities
├── unit/                            # Unit tests for individual components
│   ├── test_account_errors.py      # Account System error classification (FATAL vs RECOVERABLE)
│   ├── test_account_manager.py     # AccountManager tests (failover, Circuit Breaker, sticky behavior, state persistence)
│   ├── test_auth_manager.py        # KiroAuthManager tests (including api_region parameter priority)
│   ├── test_cache.py               # ModelInfoCache tests (is_valid_model, add_hidden_model)
│   ├── test_config.py              # Configuration tests (SERVER_HOST, SERVER_PORT, LOG_LEVEL, Account System constants)
│   ├── test_converters_anthropic.py # Anthropic Messages API → Kiro converter tests
│   ├── test_converters_core.py     # Shared conversion logic tests (UnifiedMessage, merging, truncation recovery system prompt)
│   ├── test_converters_openai.py   # OpenAI Chat API → Kiro converter tests
│   ├── test_converters_responses.py # OpenAI Responses API → Kiro converter tests (function calls, developer messages)
│   ├── test_debug_logger.py        # DebugLogger tests (off/errors/all modes)
│   ├── test_debug_middleware.py    # DebugLoggerMiddleware tests (endpoint filtering, mode handling)
│   ├── test_exceptions.py          # Exception handlers tests (validation_exception_handler, sanitize_validation_errors)
│   ├── test_http_client.py         # KiroHttpClient tests (including params parameter for Account System)
│   ├── test_kiro_errors.py         # Kiro API error enhancement tests (CONTENT_LENGTH_EXCEEDS_THRESHOLD, unknown errors)
│   ├── test_main_cli.py            # CLI argument parsing tests (--host, --port)
│   ├── test_main_lifespan.py       # Application lifespan tests (Account System initialization, legacy migration, background tasks)
│   ├── test_mcp_tools.py           # MCP Tools tests (WebSearch: ID generation, MCP API calls, SSE emulation, query extraction)
│   ├── test_web_search.py          # Gateway web_search continuation (injection, continuation payload, loop cap, failures)
│   ├── test_account_scheduling.py  # Balanced scheduling helpers (session keys, credit metering, utilization)
│   ├── test_client_profile.py      # kiro-cli / IDE request profile (headers, effort mapping, model allow rule)
│   ├── test_model_resolver.py      # Dynamic Model Resolution System tests
│   ├── test_models_anthropic.py    # Anthropic Pydantic models tests (all content blocks, tools, streaming, server-side tools)
│   ├── test_models_openai.py       # OpenAI Pydantic models tests (messages, tools, responses, streaming)
│   ├── test_models_responses.py    # OpenAI Responses API Pydantic models tests
│   ├── test_network_errors.py      # Network error handling tests
│   ├── test_observability.py       # Per-request metrics, Prometheus /metrics, JSONL request records
│   ├── test_parsers.py             # AwsEventStreamParser tests (JSON truncation diagnostics, truncation recovery integration, meteringEvent, UTF-8 chunk boundaries, reasoningContentEvent)
│   ├── test_payload_guards.py      # Payload size guard (KIRO_MAX_PAYLOAD_BYTES, AUTO_TRIM_PAYLOAD)
│   ├── test_reasoning_replay.py    # Reasoning replay helpers (real-signature check, extraction from thinking blocks, strip, oldest-first size cap)
│   ├── test_refusal_fallback.py    # Refusal fallback (chain parsing, payload model swap, peek-buffer loop, cleanup)
│   ├── test_routes_anthropic.py    # Anthropic API endpoint tests (/v1/messages, truncation recovery, WebSearch, Account System failover)
│   ├── test_routes_common.py       # Shared stream lifecycle: keepalives, disconnect outcome, non-streaming cancellation
│   ├── test_routes_openai.py       # OpenAI API endpoint tests (/v1/chat/completions, truncation recovery, WebSearch, Account System failover)
│   ├── test_routes_responses.py    # OpenAI Responses API endpoint tests (/v1/responses)
│   ├── test_streaming_anthropic.py # Anthropic streaming response tests (truncation detection, stop_reason priority, initial_response reuse)
│   ├── test_streaming_core.py      # Shared streaming logic tests (first-token retry, initial_response parameter, broken-stream diagnosis)
│   ├── test_streaming_openai.py    # OpenAI streaming response tests (truncation detection, finish_reason priority, initial_response reuse)
│   ├── test_streaming_responses.py # OpenAI Responses streaming and non-streaming collection tests
│   ├── test_test_isolation.py      # Suite isolation: sandboxed env/cwd, protected credential paths, kiro.config restore
│   ├── test_thinking_parser.py     # ThinkingParser tests (FSM for thinking blocks)
│   ├── test_tokenizer.py           # Tokenizer tests (tiktoken)
│   ├── test_tool_names.py          # Tool-name normalization for Kiro's 64-character limit
│   ├── test_truncation_recovery.py # Truncation Recovery System tests (synthetic message generation)
│   ├── test_truncation_state.py    # Truncation state cache tests (save/retrieve, one-time retrieval, thread safety)
│   ├── test_upstream_diagnostics.py # Broken-stream diagnosis (send-time registry, silence tracking, open tool call, client message)
│   ├── test_usage_limits.py        # getUsageLimits client tests (response parsing, snapshot serialization, UsageLimitsError on every failure)
│   └── test_vpn_proxy.py           # VPN/Proxy configuration tests (environment variables, URL normalization, NO_PROXY)
├── integration/                     # Integration tests for full flow
│   ├── test_account_system_flow.py # Account System integration tests (full failover, sticky behavior, Circuit Breaker, state persistence)
│   ├── test_full_flow.py           # End-to-end tests
│   ├── test_generate_assistant_response_url_flow.py # Canonical POST / generation URL across all surfaces/modes/account paths
│   ├── test_upstream_intermediary_error_flow.py # Non-AWS proxy errors → actionable 502 across all surfaces/modes/account paths
│   ├── test_invalid_model_retry_flow.py # INVALID_MODEL_ID retry consistency across all API surfaces/modes
│   ├── test_client_disconnect_flow.py # Client disconnect outcome, upstream cancellation, stream keepalives and silent tool-call cut diagnosis across all surfaces/modes
│   ├── test_account_auth_failover_flow.py # Revoked/invalid account credentials → failover or actionable 503 across all surfaces/modes
│   ├── test_content_filter_refusal_flow.py # CONTENT_FILTERED refusal surfaced (not silent empty 200) across all surfaces/modes
│   ├── test_refusal_fallback_flow.py # REFUSAL_FALLBACK_MODELS: refused request answered by the next model across all surfaces/modes/account paths
│   ├── test_prompt_token_usage_flow.py # Final usage reports Kiro's real prompt size (not the local estimate) across all surfaces/modes
│   ├── test_web_search_continuation_flow.py # web_search continues the response (not end_turn) across all surfaces/modes
│   ├── test_account_scheduling_flow.py # session key + metered credits reach the account pool on all surfaces/modes
│   ├── test_raw_stream_flow.py     # real-format AWS event stream in tiny chunks: intact UTF-8 text + metered credits (account pool and per-request [obs] log) on all surfaces/modes
│   ├── test_reasoning_replay_flow.py # REASONING_REPLAY: only Anthropic sends signed reasoning back to Kiro; THINKING_SIGNATURE_INVALID retries once without it, on all surfaces/modes
│   ├── test_native_reasoning_flow.py # Kiro's native reasoning reaches clients (Anthropic with Kiro's signature) and is not shown for a refused model when the fallback answers, on all surfaces/modes
│   ├── test_kiro_cli_request_format_flow.py # generation requests match the captured kiro-cli format on all surfaces/modes
│   ├── test_tool_result_content_flow.py # tool-result turns sent as "(tool results attached)", not "(empty placeholder)", on all surfaces/modes
│   └── test_quota_failover_flow.py # Quota-error account failover and pool-exhausted 429 across all surfaces/modes
└── README.md                        # This file
```

## Testing Philosophy

### Principles

1. **Isolation**: Each test is completely isolated from external services through mocks
2. **Detail**: Abundant print() for understanding test flow during debugging
3. **Coverage**: Tests cover not only happy path, but also edge cases and errors
4. **Security**: All tests use mock credentials, never real ones

### Test Structure (Arrange-Act-Assert)

Each test follows the pattern:
1. **Arrange** (Setup): Prepare mocks and data
2. **Act** (Action): Execute the tested action
3. **Assert** (Verify): Verify result with explicit comparison

### Test Types

- **Unit tests**: Test individual functions/classes in isolation
- **Integration tests**: Verify component interactions
- **Security tests**: Verify security system
- **Edge case tests**: Paranoid edge case checks

## Adding New Tests

When adding new tests:

1. Follow existing class structure (`Test*Success`, `Test*Errors`, `Test*EdgeCases`)
2. Use descriptive names: `test_<what_it_does>_<expected_result>`
3. Add docstring with "What it does" and "Purpose"
4. Use print() for logging test steps

## Troubleshooting

### Tests fail with ImportError

```bash
# Make sure you're in project root
cd /path/to/kiro-gateway

# pytest.ini already contains pythonpath = .
# Just run pytest
pytest
```

### Tests pass locally but fail in CI

`.github/workflows/tests.yml` installs the newest dependency releases, which can differ from a local virtual environment. Reproduce with a fresh environment (`python -m venv`, `pip install -r requirements.txt`) on the same Python version as the failing job. CI runs Linux with Python 3.10 and Windows with Python 3.13; Python 3.11+ rejects `AsyncMock(spec=<Mock>)` and reports unawaited coroutines that Python 3.10 tolerates.

### Warnings in the test summary

The run is expected to finish with no warnings. `pytest.ini` filters only two deprecation warnings raised inside dependencies (Starlette's TestClient preferring `httpx2`, and `fastapi.telemetry` importing `opentelemetry._logs`). Treat any other warning as a bug: close files and database connections in `finally` blocks or context managers, and close any coroutine a mock receives but does not await. `python -X dev -m pytest -W default` shows `ResourceWarning`s that a normal run can hide.

### Async tests don't work

```bash
# Make sure pytest-asyncio is installed
pip install pytest-asyncio

# Check for @pytest.mark.asyncio decorator
```

## Coverage Metrics

To check code coverage:

```bash
# Install coverage
pip install pytest-cov

# Run with coverage report
pytest --cov=kiro --cov-report=html

# View report
open htmlcov/index.html  # macOS/Linux
start htmlcov/index.html  # Windows
```

## Contacts and Support

If you find bugs or have suggestions for test improvements, create an issue in the project repository.
