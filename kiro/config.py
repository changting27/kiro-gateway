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
Kiro Gateway Configuration.

Centralized storage for all settings, constants, and mappings.
Loads environment variables and provides typed access to them.
"""

import os
import re
from pathlib import Path
from typing import Dict, List, MutableMapping, Optional
from dotenv import load_dotenv

# Load environment variables
load_dotenv()


def _get_raw_env_value(var_name: str, env_file: str = ".env") -> Optional[str]:
    """
    Read variable value from .env file without processing escape sequences.
    
    This is necessary for correct handling of Windows paths where backslashes
    (e.g., D:\\Projects\\file.json) may be incorrectly interpreted
    as escape sequences (\\a -> bell, \\n -> newline, etc.).
    
    Args:
        var_name: Environment variable name
        env_file: Path to .env file (default ".env")
    
    Returns:
        Raw variable value or None if not found
    """
    env_path = Path(env_file)
    if not env_path.exists():
        return None
    
    try:
        # Read file as-is, without interpretation
        content = env_path.read_text(encoding="utf-8")
        
        # Search for variable considering different formats:
        # VAR="value" or VAR='value' or VAR=value
        # Pattern captures value with or without quotes
        pattern = rf'^{re.escape(var_name)}=(["\']?)(.+?)\1\s*$'
        
        for line in content.splitlines():
            line = line.strip()
            if line.startswith("#") or not line:
                continue
            
            match = re.match(pattern, line)
            if match:
                # Return value as-is, without processing escape sequences
                return match.group(2)
    except Exception:
        pass
    
    return None

# ==================================================================================================
# Server Settings
# ==================================================================================================

# Server host (default: 0.0.0.0 - listen on all interfaces)
# Use "127.0.0.1" to only allow local connections
DEFAULT_SERVER_HOST: str = "0.0.0.0"
SERVER_HOST: str = os.getenv("SERVER_HOST", DEFAULT_SERVER_HOST)

# Server port (default: 8000)
# Can be overridden by CLI: python main.py --port 9000
# Or by uvicorn directly: uvicorn main:app --port 9000
DEFAULT_SERVER_PORT: int = 8000
SERVER_PORT: int = int(os.getenv("SERVER_PORT", str(DEFAULT_SERVER_PORT)))

# ==================================================================================================
# Proxy Server Settings
# ==================================================================================================

# API key for proxy access (clients must pass it in Authorization header)
DEFAULT_PROXY_API_KEY: str = "my-super-secret-password-123"
PROXY_API_KEY: str = os.getenv("PROXY_API_KEY", DEFAULT_PROXY_API_KEY)

# ==================================================================================================
# VPN/Proxy Settings for Kiro API Access
# ==================================================================================================

# VPN/Proxy URL for accessing Kiro API through a proxy server.
# Leave empty to connect directly (default).
#
# Use cases:
#   - China: GFW (Great Firewall) blocks AWS endpoints
#   - Corporate networks: Often require mandatory proxy
#   - Privacy: Hide your IP address from AWS
#
# Supports HTTP and SOCKS5 protocols.
# Authentication can be embedded in the URL.
#
# Examples:
#   VPN_PROXY_URL=http://127.0.0.1:7890
#   VPN_PROXY_URL=socks5://127.0.0.1:1080
#   VPN_PROXY_URL=http://user:password@proxy.company.com:8080
#   VPN_PROXY_URL=192.168.1.100:8080  (defaults to http://)
VPN_PROXY_URL: str = os.getenv("VPN_PROXY_URL", "")


# Hosts that must never go through the VPN proxy (the gateway's own address).
_PROXY_BYPASS_LOCAL_HOSTS = ("127.0.0.1", "localhost")


def apply_vpn_proxy_environment(
    proxy_url: str, environ: Optional[MutableMapping[str, str]] = None
) -> Optional[str]:
    """
    Route outbound httpx traffic through VPN_PROXY_URL via proxy environment variables.

    httpx reads proxies from the environment through urllib's ``getproxies()``,
    which prefers lowercase variables (``https_proxy``) over uppercase ones. Both
    spellings are therefore set, so a proxy variable already present (for example
    one Docker Desktop injects) cannot replace VPN_PROXY_URL. The no-proxy list
    keeps every host from ``NO_PROXY`` and ``no_proxy`` and adds localhost.

    Must run before any httpx client is created.

    Args:
        proxy_url: VPN_PROXY_URL value; a missing scheme means ``http://``.
        environ: Environment to update (default ``os.environ``).

    Returns:
        The proxy URL that was applied, or None when ``proxy_url`` is empty (the
        environment is then left untouched).
    """
    if not proxy_url:
        return None
    env = os.environ if environ is None else environ
    url = proxy_url if "://" in proxy_url else f"http://{proxy_url}"

    no_proxy_hosts: List[str] = []
    for key in ("NO_PROXY", "no_proxy"):
        for host in env.get(key, "").split(","):
            host = host.strip()
            if host and host not in no_proxy_hosts:
                no_proxy_hosts.append(host)
    for host in _PROXY_BYPASS_LOCAL_HOSTS:
        if host not in no_proxy_hosts:
            no_proxy_hosts.append(host)
    no_proxy = ",".join(no_proxy_hosts)

    # On Windows os.environ keys are case-insensitive, so each pair is one variable.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[name] = url
        env[name.lower()] = url
    env["NO_PROXY"] = no_proxy
    env["no_proxy"] = no_proxy
    return url

# ==================================================================================================
# TLS / Extra CA trust (process-scoped)
# ==================================================================================================
# Path to an additional root CA certificate (PEM) that ONLY this gateway process
# should trust — e.g. a TLS-inspecting proxy's private root CA.
#
# This exists so you can satisfy such a TLS-inspecting proxy WITHOUT installing that
# root CA into the operating system trust store. Installing it system-wide would
# let the proxy silently intercept EVERY app's HTTPS traffic; here the trust is
# limited to this gateway's own outbound connections to the Kiro API. Every other
# program on the machine keeps using the clean system trust store.
#
# The extra CA is ADDED on top of the normal default CAs (certifi), so public
# endpoints still validate normally.
EXTRA_CA_CERTS: str = os.getenv("KIRO_EXTRA_CA_CERTS", "")


def get_ssl_verify():
    """Build the TLS verification setting for httpx clients.

    Returns an ``ssl.SSLContext`` preloaded with the default trusted CAs plus the
    extra CA from ``KIRO_EXTRA_CA_CERTS`` when that variable points to a readable
    PEM file. Otherwise returns ``True`` (default verification, unchanged).

    The returned context is scoped to whichever httpx client uses it — it never
    touches the OS trust store.
    """
    if not EXTRA_CA_CERTS:
        return True

    ca_path = Path(EXTRA_CA_CERTS).expanduser()
    if not ca_path.is_file():
        raise FileNotFoundError(
            f"KIRO_EXTRA_CA_CERTS is set to '{EXTRA_CA_CERTS}' but no readable "
            f"certificate file was found there."
        )

    import httpx  # local import: keeps config import light and avoids cycles

    # create_ssl_context() starts from the default (certifi) trust store, then we
    # append the extra CA — additive, so normal public TLS still verifies.
    ctx = httpx.create_ssl_context()
    ctx.load_verify_locations(cafile=str(ca_path))
    return ctx


# Built once at import; passed as ``verify=`` to every httpx client in this process.
SSL_VERIFY = get_ssl_verify()

# ==================================================================================================
# Kiro API Credentials
# ==================================================================================================

# Refresh token for updating access token
REFRESH_TOKEN: str = os.getenv("REFRESH_TOKEN", "")

# Profile ARN for AWS CodeWhisperer
PROFILE_ARN: str = os.getenv("PROFILE_ARN", "")

# AWS SSO/auth region (default us-east-1)
# This region is used for OIDC token refresh endpoint: https://oidc.{region}.amazonaws.com/token
#
# IMPORTANT: SSO region may differ from Q API region!
# - SSO region: Where your AWS SSO/IAM Identity Center is configured
# - API region: Where Q Developer API endpoints are available (q.{region}.amazonaws.com)
#
# The gateway automatically detects the correct API region from your credentials:
# - SQLite (kiro-cli): Extracts from profile ARN in state table
# - JSON (Kiro IDE): Uses region field from credentials file
# - Environment variables: Falls back to this SSO region
#
# For manual override of API region, use KIRO_API_REGION environment variable.
# See: https://github.com/jwadow/kiro-gateway/issues/132
REGION: str = os.getenv("KIRO_REGION", "us-east-1")

# Path to credentials file (optional, alternative to .env)
# Read directly from .env to avoid escape sequence issues on Windows
# (e.g., \a in path D:\Projects\adolf is interpreted as bell character)
_raw_creds_file = _get_raw_env_value("KIRO_CREDS_FILE") or os.getenv("KIRO_CREDS_FILE", "")
# Normalize path for cross-platform compatibility
KIRO_CREDS_FILE: str = str(Path(_raw_creds_file)) if _raw_creds_file else ""

# Path to kiro-cli SQLite database (optional, for AWS SSO OIDC authentication)
# Default location: ~/.local/share/kiro-cli/data.sqlite3 (Linux/macOS),
# %LOCALAPPDATA%\kiro-cli\data.sqlite3 (Windows),
# or ~/.local/share/amazon-q/data.sqlite3 (amazon-q-developer-cli)
_raw_cli_db_file = _get_raw_env_value("KIRO_CLI_DB_FILE") or os.getenv("KIRO_CLI_DB_FILE", "")
KIRO_CLI_DB_FILE: str = str(Path(_raw_cli_db_file)) if _raw_cli_db_file else ""

# Disable SQLite write-back (read-only mode)
# When enabled, gateway will only read from kiro-cli database without modifying it.
# Useful when kiro-cli is actively managing tokens and you don't want gateway to interfere.
# Default: false (write-back enabled)
SQLITE_READONLY: bool = os.getenv("SQLITE_READONLY", "false").lower() in ("true", "1", "yes")

# ==================================================================================================
# Kiro API URL Templates
# ==================================================================================================

# URL for token refresh (Kiro Desktop Auth)
KIRO_REFRESH_URL_TEMPLATE: str = "https://prod.{region}.auth.desktop.kiro.dev/refreshToken"

# URL for token refresh (AWS SSO OIDC - used by kiro-cli)
AWS_SSO_OIDC_URL_TEMPLATE: str = "https://oidc.{region}.amazonaws.com/token"

# Host for main API (generateAssistantResponse)
# Universal endpoint for all regions (us-east-1, eu-central-1, etc.)
# See: https://docs.aws.amazon.com/amazonq/latest/qdeveloper-ug/security-data-perimeter.html
# Fixed in issue #58 - codewhisperer.{region}.amazonaws.com doesn't exist for non-us-east-1 regions
KIRO_API_HOST_TEMPLATE: str = "https://runtime.{region}.kiro.dev"

# Host for the Kiro-backed MCP tools endpoint (/mcp, used by web_search).
# This is the runtime host; it is NOT the host that serves ListAvailableModels
# (see KIRO_MODELS_HOST_TEMPLATE below).
KIRO_Q_HOST_TEMPLATE: str = "https://runtime.{region}.kiro.dev"

# Host for the model catalog operation (ListAvailableModels).
#
# IMPORTANT: ListAvailableModels lives on the AWS Q Developer host
# (q.{region}.amazonaws.com), NOT on runtime.{region}.kiro.dev — the runtime host
# answers ListAvailableModels with 404 UnknownOperationException. Keeping this host
# separate from KIRO_API_HOST_TEMPLATE (generation) and KIRO_Q_HOST_TEMPLATE (/mcp)
# lets the gateway fetch the real, live model catalog (Opus 5, Sonnet 5, GPT-5.6, …)
# without changing where generation or web_search are routed. If this host is not
# reachable in a given region, the model fetch falls back to FALLBACK_MODELS.
KIRO_MODELS_HOST_TEMPLATE: str = "https://q.{region}.amazonaws.com"

# Request path for the GenerateAssistantResponse operation on the runtime host.
#
# The runtime service speaks the AWS JSON 1.0 protocol: the operation is selected
# by the ``x-amz-target`` header, so the canonical request is ``POST /``. This is
# what the official Kiro clients send. The legacy REST-style alias
# ``/generateAssistantResponse`` is still accepted by AWS itself, but some network
# paths (for example, reverse proxies that allow-list request paths in front of
# runtime.{region}.kiro.dev) reject it with a non-AWS HTML 404, which clients such
# as Claude Code misreport as "model does not exist". Override only if a specific
# network path requires the legacy alias.
DEFAULT_GENERATE_ASSISTANT_RESPONSE_PATH: str = "/"

# Characters that must never appear in the configured request path: anything that
# would inject a query, fragment, or backslash, plus whitespace and ASCII control
# characters (which httpx rejects only at request time with InvalidURL, turning a
# config typo into an opaque 500 on every request instead of a startup error).
_FORBIDDEN_PATH_PATTERN = re.compile(r"[\s\x00-\x1f\x7f?#\\]")


def _normalize_generate_assistant_response_path(raw_path: Optional[str]) -> str:
    """Normalize and validate the configured GenerateAssistantResponse path.

    Args:
        raw_path: Raw value from the environment. ``None`` or blank selects the
            default canonical path ``/``. A missing leading slash is added.

    Returns:
        A path that starts with exactly one ``/`` and is safe to append to a host.

    Raises:
        ValueError: If the value contains a scheme/authority (``://`` or a leading
            ``//``), whitespace or control characters, a query string, a
            fragment, or a backslash.
    """
    if raw_path is None or not raw_path.strip():
        return DEFAULT_GENERATE_ASSISTANT_RESPONSE_PATH

    path = raw_path.strip()
    if "://" in path or path.startswith("//") or _FORBIDDEN_PATH_PATTERN.search(path):
        raise ValueError(
            "Invalid KIRO_GENERATE_ASSISTANT_RESPONSE_PATH: expected a URL path such "
            "as '/' or '/generateAssistantResponse' without scheme, host, query, "
            "fragment, whitespace, or control characters."
        )
    if not path.startswith("/"):
        path = f"/{path}"
    return path


KIRO_GENERATE_ASSISTANT_RESPONSE_PATH: str = _normalize_generate_assistant_response_path(
    os.getenv("KIRO_GENERATE_ASSISTANT_RESPONSE_PATH")
)


def describe_generate_assistant_response_path_override(
    path: Optional[str] = None,
) -> Optional[str]:
    """Describe a non-default generation request path for startup logging.

    An overridden path changes where every generation request goes, so it is
    surfaced once at startup to make the configuration obvious when diagnosing
    upstream 404s or "model does not exist" reports.

    Args:
        path: Path to describe. Defaults to the effective
            ``KIRO_GENERATE_ASSISTANT_RESPONSE_PATH``.

    Returns:
        A log message when the path differs from the canonical default ``/``,
        otherwise ``None``.
    """
    effective = KIRO_GENERATE_ASSISTANT_RESPONSE_PATH if path is None else path
    if effective == DEFAULT_GENERATE_ASSISTANT_RESPONSE_PATH:
        return None
    return (
        f"Generation request path overridden: KIRO_GENERATE_ASSISTANT_RESPONSE_PATH="
        f"{effective!r} (default {DEFAULT_GENERATE_ASSISTANT_RESPONSE_PATH!r})"
    )

# ==================================================================================================
# Token Settings
# ==================================================================================================

# Time before token expiration when refresh is needed (in seconds)
# Default 10 minutes - refresh token in advance to avoid errors
TOKEN_REFRESH_THRESHOLD: int = 600

# Total attempts for one token refresh when the connection to the auth endpoint
# fails before the request is sent (DNS, TCP or TLS handshake errors, connect
# timeouts). Read errors and read timeouts are not retried: the server may have
# processed the refresh already.
# Some networks drop a share of new TLS handshakes to the OIDC endpoint; a single
# attempt then leaves the account uninitialized at startup. HTTP error responses
# (400, 401, 5xx) are never retried here. Backoff: 0.5s, 1s, 2s ... (capped at 4s).
TOKEN_REFRESH_MAX_ATTEMPTS: int = max(1, int(os.getenv("TOKEN_REFRESH_MAX_ATTEMPTS", "4")))
TOKEN_REFRESH_RETRY_BASE_DELAY: float = 0.5
TOKEN_REFRESH_RETRY_MAX_DELAY: float = 4.0

# ==================================================================================================
# Retry Configuration
# ==================================================================================================

# Maximum number of retry attempts on errors
MAX_RETRIES: int = 3

# Base delay between attempts (seconds)
# Uses exponential backoff: delay * (2 ** attempt)
BASE_RETRY_DELAY: float = 1.0

# Kiro occasionally returns HTTP 400 + INVALID_MODEL_ID for a valid model during
# transient upstream availability windows. Retry only that exact structured error;
# all other 400 responses still return immediately.
#
# This is the TOTAL number of attempts, including the initial request. Four attempts
# wait roughly 1s, 2s, and 4s before retries. Bounded jitter prevents concurrent
# gateway requests from retrying in lockstep.
INVALID_MODEL_MAX_RETRIES: int = max(
    1, int(os.getenv("INVALID_MODEL_MAX_RETRIES", "4"))
)
INVALID_MODEL_BASE_RETRY_DELAY: float = max(
    0.0, float(os.getenv("INVALID_MODEL_BASE_RETRY_DELAY", "1.0"))
)
INVALID_MODEL_MAX_RETRY_DELAY: float = max(
    INVALID_MODEL_BASE_RETRY_DELAY,
    float(os.getenv("INVALID_MODEL_MAX_RETRY_DELAY", "8.0")),
)
INVALID_MODEL_RETRY_JITTER_RATIO: float = max(
    0.0,
    min(1.0, float(os.getenv("INVALID_MODEL_RETRY_JITTER_RATIO", "0.25"))),
)

# Ordered model chains to try when Kiro's content filter refuses a response
# before the model produced any output (stopReason CONTENT_FILTERED). Chains are
# separated by ";", models within a chain by ",", names normalized like client
# model names. A request falls back along the chain that contains its model;
# models in no chain are unchanged. Empty (default) disables the fallback and
# keeps native Kiro behaviour: the refusal is passed on to the client.
# Example: "claude-opus-5.5,claude-opus-5,claude-opus-4.8;claude-sonnet-5.5,claude-sonnet-5,claude-sonnet-4.6"
REFUSAL_FALLBACK_MODELS_RAW: str = os.getenv("REFUSAL_FALLBACK_MODELS", "")

# ==================================================================================================
# Hidden Models Configuration
# ==================================================================================================

# Hidden models - not returned by Kiro /ListAvailableModels API but still functional.
# These ARE shown in our /v1/models endpoint!
# Use dot format for consistency with API models.
#
# Format: "display_name" → "internal_kiro_id"
# Display names use dots (e.g., "claude-3.7-sonnet") for consistency with Kiro API.
#
# Why "hidden"? These models work but are not advertised by Kiro's /ListAvailableModels.
# We expose them to our users because they're useful.
HIDDEN_MODELS: Dict[str, str] = {
    # Claude 3.7 Sonnet - legacy model, maps to "auto" on new runtime endpoint
    # "claude-3.7-sonnet": "auto",
}

# ==================================================================================================
# Model Aliases Configuration
# ==================================================================================================

# Model aliases - custom names that map to real model IDs.
# This feature allows creating alternative names for models to avoid namespace conflicts
# with IDE-specific model names (e.g., Cursor's "auto" model).
#
# Format: {"alias_name": "real_model_id"}
# - alias_name: The name that will appear in /v1/models and can be used in requests
# - real_model_id: The actual model ID that will be sent to Kiro API
#
# Use cases:
# - Avoid conflicts with IDE-specific model names (e.g., Cursor's "auto")
# - Create user-friendly shortcuts (e.g., "my-opus" → "claude-opus-4.5")
# - Support legacy model names from other providers
#
# Example:
#   MODEL_ALIASES = {
#       "auto-kiro": "auto",
#       "my-opus": "claude-opus-4.5",
#       "gpt-5": "claude-sonnet-4.5"
#   }
#
# Default: {"auto-kiro": "auto", "claude-auto": "auto"}
MODEL_ALIASES: Dict[str, str] = {
    "auto-kiro": "auto",  # Default alias to avoid Cursor's "auto" model conflict
    # Claude Desktop's third-party gateway mode only lists model ids that look
    # like Anthropic models, so it accepts neither "auto" nor "auto-kiro".
    "claude-auto": "auto",
}

# Models to hide from /v1/models endpoint.
# These models still work when requested directly, but are not shown in the model list.
# This is useful when you want to show only aliases instead of original model names.
#
# Use case: Hide "auto" from list to show only "auto-kiro" alias, avoiding confusion.
#
# Example:
#   HIDDEN_FROM_LIST = ["auto", "claude-old-model"]
#
# Default: ["auto"] to show only "auto-kiro" alias
HIDDEN_FROM_LIST: List[str] = ["auto"]

# ==================================================================================================
# Fallback Models Configuration (DNS Failure Recovery)
# ==================================================================================================

# Fallback model list - used when /ListAvailableModels API is unreachable.
# This ensures basic functionality even with DNS/network issues.
#
# IMPORTANT: This list is an offline snapshot of the live catalog served by
# q.{region}.amazonaws.com/ListAvailableModels. It is ONLY used when the dynamic
# fetch fails (e.g. the model host is not reachable in the current region). When the
# fetch succeeds, the real catalog replaces this list.
# - Availability still depends on your Kiro plan / rollout (Kiro is the final arbiter)
# - New models released after this version won't appear here until the list is updated
# - Update the gateway regularly to keep this snapshot current
FALLBACK_MODELS: List[Dict[str, str]] = [
    {"modelId": "auto"},
    {"modelId": "claude-opus-5.5"},
    {"modelId": "claude-sonnet-5.5"},
    {"modelId": "claude-opus-5"},
    {"modelId": "claude-sonnet-5"},
    {"modelId": "claude-opus-4.8"},
    {"modelId": "gpt-5.6-sol"},
    {"modelId": "gpt-5.6-terra"},
    {"modelId": "gpt-5.6-luna"},
    {"modelId": "claude-opus-4.7"},
    {"modelId": "claude-opus-4.6"},
    {"modelId": "claude-sonnet-4.6"},
    {"modelId": "claude-opus-4.5"},
    {"modelId": "claude-sonnet-4.5"},
    {"modelId": "claude-sonnet-4"},
    {"modelId": "claude-haiku-4.5"},
    {"modelId": "deepseek-3.2"},
    {"modelId": "minimax-m2.5"},
    {"modelId": "minimax-m2.1"},
    {"modelId": "glm-5"},
    {"modelId": "qwen3-coder-next"},
]

# ==================================================================================================
# Model Cache Settings
# ==================================================================================================

# Model cache TTL in seconds (1 hour)
MODEL_CACHE_TTL: int = 3600

# Default maximum number of input tokens
DEFAULT_MAX_INPUT_TOKENS: int = 200000

# ==================================================================================================
# Tool Description Handling (Kiro API Limitations)
# ==================================================================================================

# Kiro API returns 400 "Improperly formed request" error when tool descriptions
# in toolSpecification.description are too long.
#
# Solution: Tool Documentation Reference Pattern
# - If description ≤ limit → keep as is
# - If description > limit:
#   * In toolSpecification.description → reference to system prompt:
#     "[Full documentation in system prompt under '## Tool: {name}']"
#   * In system prompt, a section "## Tool: {name}" with full description is added
#
# The model sees an explicit reference and knows exactly where to find full documentation.

# Maximum length of tool description in characters.
# Descriptions longer than this limit will be moved to system prompt.
# Set to 0 to disable (not recommended - will cause Kiro API errors).
TOOL_DESCRIPTION_MAX_LENGTH: int = int(os.getenv("TOOL_DESCRIPTION_MAX_LENGTH", "10000"))

# ==================================================================================================
# Truncation Recovery Settings
# ==================================================================================================

# Enable automatic truncation recovery (synthetic message injection)
# When enabled, gateway will inject synthetic messages ONLY when truncation is detected:
# - For tool calls: synthetic tool_result with error message
# - For content: synthetic user message notifying about truncation
# This helps the model understand and adapt to Kiro API limitations
# Default: true (enabled)
TRUNCATION_RECOVERY: bool = os.getenv("TRUNCATION_RECOVERY", "true").lower() in ("true", "1", "yes")

# ==================================================================================================
# Logging Settings
# ==================================================================================================

# Log level for the application
# Available levels: TRACE, DEBUG, INFO, WARNING, ERROR, CRITICAL
# Default: INFO (recommended for production)
# Set to DEBUG for detailed troubleshooting
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

# ==================================================================================================
# First Token Timeout Settings (Streaming Retry)
# ==================================================================================================

# Timeout for waiting for the first token from the model (in seconds).
# If the model doesn't respond within this time, the request will be cancelled and retried.
# This helps handle "stuck" requests when the model takes too long to think.
# Default: 30 seconds (recommended for production)
# Set a lower value (e.g., 10-15) for more aggressive retry.
FIRST_TOKEN_TIMEOUT: float = float(os.getenv("FIRST_TOKEN_TIMEOUT", "15"))

# Read timeout for streaming responses (in seconds).
# This is the maximum time to wait for data between chunks during streaming.
# Should be longer than FIRST_TOKEN_TIMEOUT since the model may pause between chunks
# while "thinking" (especially for tool calls or complex reasoning).
# Default: 300 seconds (5 minutes) - generous timeout to avoid premature disconnects.
STREAMING_READ_TIMEOUT: float = float(os.getenv("STREAMING_READ_TIMEOUT", "300"))

# Seconds without any SSE output after which a streaming response gets a keepalive
# frame (Anthropic: ``event: ping``; OpenAI Chat/Responses: an SSE comment line).
# Kiro can stay silent towards the client for minutes while it streams a large
# tool-call argument, which the gateway must buffer until the call is complete;
# clients with a stream idle timeout (Claude Code: CLAUDE_STREAM_IDLE_TIMEOUT_MS)
# then abort and fall back to a much slower non-streaming retry.
# 0 disables keepalives. Negative or non-numeric values fall back to the default.
# Default: 15 seconds.
STREAMING_KEEPALIVE_INTERVAL_DEFAULT: float = 15.0


def _parse_keepalive_interval(raw_value: Optional[str]) -> float:
    """
    Parse STREAMING_KEEPALIVE_INTERVAL.

    Args:
        raw_value: Raw environment value, or None when unset.

    Returns:
        The interval in seconds; 0 disables keepalives. Invalid, negative or
        non-finite values return the default.
    """
    if raw_value is None or not raw_value.strip():
        return STREAMING_KEEPALIVE_INTERVAL_DEFAULT
    try:
        value = float(raw_value)
    except ValueError:
        return STREAMING_KEEPALIVE_INTERVAL_DEFAULT
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        return STREAMING_KEEPALIVE_INTERVAL_DEFAULT
    return value


STREAMING_KEEPALIVE_INTERVAL: float = _parse_keepalive_interval(
    os.getenv("STREAMING_KEEPALIVE_INTERVAL")
)

# Maximum number of attempts on first token timeout.
# After exhausting all attempts, an error will be returned.
# Default: 3 attempts
FIRST_TOKEN_MAX_RETRIES: int = int(os.getenv("FIRST_TOKEN_MAX_RETRIES", "3"))

# Maximum number of attempts for a NON-STREAMING request when the upstream closes
# the connection mid-response (httpx.ReadError -> UpstreamStreamError). Non-streaming
# responses are buffered and only sent to the client after the upstream stream is
# fully collected, so a mid-response disconnect leaves the client untouched and the
# request can be safely re-issued from scratch. Streaming requests are NOT retried
# this way because their bytes are already in flight.
# Set to 1 to disable this recovery. Default: 2 (one retry after the initial attempt).
NONSTREAM_INTERRUPT_MAX_ATTEMPTS: int = int(os.getenv("NONSTREAM_INTERRUPT_MAX_ATTEMPTS", "2"))


# ==================================================================================================
# Observability Settings
# ==================================================================================================

# Master switch for the full-link observability layer (request-id propagation,
# per-request summary metrics, in-memory registry, optional JSONL sink). When
# disabled, ObservabilityMiddleware becomes a passthrough and nothing is recorded.
OBSERVABILITY_ENABLED: bool = os.getenv("OBSERVABILITY_ENABLED", "true").lower() in ("1", "true", "yes", "on")

# Write one JSON line per request to a rolling daily file for offline analysis.
OBSERVABILITY_JSONL_ENABLED: bool = os.getenv("OBSERVABILITY_JSONL_ENABLED", "true").lower() in ("1", "true", "yes", "on")

# Directory for the rolling JSONL request log (created on first write). The file
# name is requests-YYYYMMDD.jsonl, rotated by calendar day (UTC).
OBSERVABILITY_LOG_DIR: str = os.getenv("OBSERVABILITY_LOG_DIR", "observability")

# ==================================================================================================
# Debug Settings
# ==================================================================================================

# Debug logging mode:
# - off: disabled (default)
# - errors: save logs only for failed requests (4xx, 5xx)
# - all: save logs for every request (overwrites on each request)
_DEBUG_MODE_RAW: str = os.getenv("DEBUG_MODE", "").lower()

if _DEBUG_MODE_RAW in ("off", "errors", "all"):
    DEBUG_MODE: str = _DEBUG_MODE_RAW
else:
    DEBUG_MODE: str = "off"

# Directory for debug log files
DEBUG_DIR: str = os.getenv("DEBUG_DIR", "debug_logs")


def _warn_timeout_configuration():
    """
    Print warning if timeout configuration is suboptimal.
    Called at application startup.
    
    FIRST_TOKEN_TIMEOUT should be less than STREAMING_READ_TIMEOUT:
    - FIRST_TOKEN_TIMEOUT: time to wait for model to START responding
    - STREAMING_READ_TIMEOUT: time to wait BETWEEN chunks during streaming
    """
    if FIRST_TOKEN_TIMEOUT >= STREAMING_READ_TIMEOUT:
        import sys
        YELLOW = "\033[93m"
        RESET = "\033[0m"
        
        warning_text = f"""
{YELLOW}⚠️  WARNING: Suboptimal timeout configuration detected.
    
    FIRST_TOKEN_TIMEOUT ({FIRST_TOKEN_TIMEOUT}s) >= STREAMING_READ_TIMEOUT ({STREAMING_READ_TIMEOUT}s)
    
    These timeouts serve different purposes:
      - FIRST_TOKEN_TIMEOUT: time to wait for model to START responding (default: 15s)
      - STREAMING_READ_TIMEOUT: time to wait BETWEEN chunks during streaming (default: 300s)
    
    Recommendation: FIRST_TOKEN_TIMEOUT should be LESS than STREAMING_READ_TIMEOUT.
    
    Example configuration:
      FIRST_TOKEN_TIMEOUT=15
      STREAMING_READ_TIMEOUT=300{RESET}
"""
        print(warning_text, file=sys.stderr)

# ==================================================================================================
# Fake Reasoning Settings (Extended Thinking via Tag Injection)
# ==================================================================================================

# Enable fake reasoning - injects special tags into requests to enable model reasoning.
# When enabled, the model will include its reasoning process in the response wrapped in tags.
# The response is then parsed and converted to OpenAI-compatible reasoning_content format.
#
# WHY "FAKE"? This is NOT native extended thinking API support. Instead, we inject
# <thinking_mode>enabled</thinking_mode> tags into the prompt, and the model responds
# with <thinking>...</thinking> blocks that we parse and convert to reasoning_content.
# It works great, but it's a hack - hence "fake" reasoning.
#
# Default: true (enabled) - provides premium experience out of the box
_FAKE_REASONING_RAW: str = os.getenv("FAKE_REASONING", "").lower()
# Default is True - if env var is not set or empty, enable fake reasoning
FAKE_REASONING_ENABLED: bool = _FAKE_REASONING_RAW not in ("false", "0", "no", "disabled", "off")

# Maximum thinking length in tokens (default budget when client doesn't specify).
# This value is injected into the request as <max_thinking_length>{value}</max_thinking_length>
# Higher values allow for more detailed reasoning but increase response time and token usage.
# Default: 4000 tokens
FAKE_REASONING_MAX_TOKENS: int = int(os.getenv("FAKE_REASONING_MAX_TOKENS", "4000"))

# Maximum budget cap for fake reasoning when client sends thinking budget.
#
# WHY CAP? Fake reasoning uses output tokens (not separate thinking tokens like native API).
# Large budgets can cause the model to spend ALL output tokens on reasoning with NOTHING
# left for actual content. This cap prevents that.
#
# Default: 10000 tokens (2.5x default budget of 4000)
# - Allows deeper reasoning than default
# - Prevents excessive token consumption
# - Still leaves room for actual response
#
# Set to 0 to disable capping (not recommended for production).
FAKE_REASONING_BUDGET_CAP: int = int(os.getenv("FAKE_REASONING_BUDGET_CAP", "10000"))

# How to handle the thinking block in responses:
# - "as_reasoning_content": Extract to reasoning_content field (OpenAI-compatible, recommended)
# - "remove": Remove thinking block completely, return only final answer
# - "pass": Pass through as-is with original tags in content
# - "strip_tags": Remove tags but keep thinking content in regular content
#
# Default: "as_reasoning_content"
_FAKE_REASONING_HANDLING_RAW: str = os.getenv("FAKE_REASONING_HANDLING", "as_reasoning_content").lower()
if _FAKE_REASONING_HANDLING_RAW in ("as_reasoning_content", "remove", "pass", "strip_tags"):
    FAKE_REASONING_HANDLING: str = _FAKE_REASONING_HANDLING_RAW
else:
    FAKE_REASONING_HANDLING: str = "as_reasoning_content"

# List of opening tags to detect thinking blocks.
# The parser will look for any of these tags at the start of the response.
# Order matters - first match wins.
FAKE_REASONING_OPEN_TAGS: List[str] = ["<thinking>", "<think>", "<reasoning>", "<thought>"]

# Maximum size of initial buffer for tag detection (characters).
# If no thinking tag is found within this limit, content is treated as regular response.
# Lower values = faster first token, but may miss tags with leading whitespace.
# Default: 30 characters (enough for longest tag + some whitespace)
FAKE_REASONING_INITIAL_BUFFER_SIZE: int = int(os.getenv("FAKE_REASONING_INITIAL_BUFFER_SIZE", "20"))


# ==================================================================================================
# Payload Size Guard Settings
# ==================================================================================================

# Payload size limit in bytes (Kiro API rejects > ~615KB with cryptic 400 error)
# Default 600KB provides safety margin below the ~615KB hard limit
KIRO_MAX_PAYLOAD_BYTES: int = int(os.getenv("KIRO_MAX_PAYLOAD_BYTES", "600000"))

# Auto-trim payload when over limit (default: false - disabled)
# Enable this if you use many tools (30+) and hit "Improperly formed request" errors
# When false, returns a clear error instead of trimming
AUTO_TRIM_PAYLOAD: bool = os.getenv("AUTO_TRIM_PAYLOAD", "false").lower() in ("true", "1", "yes")

# Replay Kiro's reasoning into history (default: false).
# When true, thinking blocks that Anthropic clients send back with Kiro's real
# signature are put into the Kiro history as reasoningContent, so the model keeps
# its earlier reasoning across tool-call turns. A signature error from Kiro makes
# the gateway drop the reasoning and retry the request once.
REASONING_REPLAY: bool = os.getenv("REASONING_REPLAY", "false").lower() in ("true", "1", "yes")

# Replayed reasoning is dropped, oldest first, when the payload would exceed this
# size, or when the reasoning would add more than REASONING_REPLAY_MAX_GROWTH of the
# payload's size without it. Requests up to ~2.9 MB are accepted by Kiro today.
REASONING_REPLAY_MAX_PAYLOAD_BYTES: int = int(os.getenv("REASONING_REPLAY_MAX_PAYLOAD_BYTES", "2500000"))
REASONING_REPLAY_MAX_GROWTH: float = max(0.0, float(os.getenv("REASONING_REPLAY_MAX_GROWTH", "0.25")))

# ==================================================================================================
# Client Profile (generation request wire format)
# ==================================================================================================

# Which official Kiro client the gateway's generation requests look like:
#   cli (default) - kiro-cli wire format (headers, origin, envState, effort field,
#                   empty tool-turn content, system prompt as its own exchange)
#   ide           - previous Kiro IDE shape (AI_EDITOR origin, placeholder text)
# See kiro/client_profile.py. Unknown values fall back to "cli".
KIRO_CLIENT_PROFILE: str = os.getenv("KIRO_CLIENT_PROFILE", "cli").strip().lower()
if KIRO_CLIENT_PROFILE not in ("cli", "ide"):
    KIRO_CLIENT_PROFILE = "cli"

# kiro-cli version reported in the cli profile's user agent.
KIRO_CLI_VERSION: str = os.getenv("KIRO_CLI_VERSION", "2.32.0").strip() or "2.32.0"

# Claude Code prepends a line such as
#   x-anthropic-billing-header: cc_version=...; cc_entrypoint=...;
# to the system prompt. It is client metadata for Anthropic's billing, not an
# instruction, and its values differ between Claude Code versions and between
# the main agent and subagents. When enabled (default), the gateway removes that
# leading line before the system prompt is sent to Kiro, on every API surface.
STRIP_BILLING_HEADER: bool = os.getenv("STRIP_BILLING_HEADER", "true").strip().lower() in ("true", "1", "yes")

# ==================================================================================================
# WebSearch Settings (MCP Tool Emulation)
# ==================================================================================================

# Enable web_search tool auto-injection (default: true)
# When enabled, the shared executor adds a web_search tool to the Kiro payload
# (Path B, kiro/web_search.py). The gateway runs the search when the model calls
# it and continues the response with the results.
#
# Note: Native Anthropic server-side tools (Path A) work ALWAYS, regardless of this setting
WEB_SEARCH_ENABLED: bool = os.getenv("WEB_SEARCH_ENABLED", "true").lower() in ("true", "1", "yes")

# Maximum number of server-side continuation rounds per client request (default: 5).
# When the model calls the injected web_search tool, the gateway runs the search,
# feeds the results back to Kiro as a tool result, and streams the model's
# continuation in the same client response. Each round costs one extra upstream
# request. After this many rounds, further searches are refused with a
# "max uses exceeded" result and the model is asked to answer with what it has.
# 0 disables searching inside a turn (every call is refused). Clamped to 0..20.
WEB_SEARCH_MAX_CONTINUATIONS: int = min(
    20, max(0, int(os.getenv("WEB_SEARCH_MAX_CONTINUATIONS", "5")))
)

# ==================================================================================================
# Account System Settings
# ==================================================================================================

# Enable account system with failover (default: false)
# When false: uses first account without failover (legacy mode)
# When true: enables full failover loop with Circuit Breaker
ACCOUNT_SYSTEM: bool = os.getenv("ACCOUNT_SYSTEM", "false").lower() in ("true", "1", "yes")

# Path to credentials configuration file
ACCOUNTS_CONFIG_FILE: str = os.getenv("ACCOUNTS_CONFIG_FILE", "credentials.json")

# Path to runtime state file
ACCOUNTS_STATE_FILE: str = os.getenv("ACCOUNTS_STATE_FILE", "state.json")

# ==================================================================================================
# Circuit Breaker Settings
# ==================================================================================================

# Base recovery timeout in seconds (for exponential backoff)
# Actual timeout = BASE * 2^(failures - 1), capped at BASE * MAX_MULTIPLIER
# Examples with BASE=60s, MAX=1440x:
#   1 failure: 1m, 2: 2m, 3: 4m, 4: 8m, 5: 16m, 6: 32m, 7: 1h, 8: 2h, 9: 4h, 10: 8.5h, 11: 17h, 12+: 1d (cap)
ACCOUNT_RECOVERY_TIMEOUT: int = int(os.getenv("ACCOUNT_RECOVERY_TIMEOUT", "60"))

# Maximum backoff multiplier (cap for exponential backoff)
# With BASE=60s and MAX=1440, maximum cooldown is 60 * 1440 = 86400s = 1 day
ACCOUNT_MAX_BACKOFF_MULTIPLIER: float = float(os.getenv("ACCOUNT_MAX_BACKOFF_MULTIPLIER", "1440.0"))

# Probabilistic retry chance for "broken" accounts (0.0 - 1.0)
# Even if account is broken and timeout hasn't passed, try with this probability
# Default: 0.1 (10% chance) - prevents permanent "stuck" state
ACCOUNT_PROBABILISTIC_RETRY_CHANCE: float = float(os.getenv("ACCOUNT_PROBABILISTIC_RETRY_CHANCE", "0.1"))

# ==================================================================================================
# Account Cache Settings
# ==================================================================================================

# Model cache TTL in seconds (12 hours)
# Cache is refreshed only when account is used (not in background)
ACCOUNT_CACHE_TTL: int = int(os.getenv("ACCOUNT_CACHE_TTL", "43200"))

# ==================================================================================================
# Account Quota Settings
# ==================================================================================================

# Interval in seconds for background usage polling of every account (0 disables polling)
ACCOUNT_USAGE_POLL_INTERVAL: int = max(
    0, int(os.getenv("ACCOUNT_USAGE_POLL_INTERVAL", "21600"))
)

# Random spread in seconds added to each poll interval (+/-), capped at half the interval
ACCOUNT_USAGE_POLL_JITTER: int = max(
    0, int(os.getenv("ACCOUNT_USAGE_POLL_JITTER", "3600"))
)

# Minimum seconds between real-request probes of a "blocked" account
# (quota error but monthly cap not confirmed reached, e.g. a stage limit)
ACCOUNT_QUOTA_PROBE_INTERVAL: int = max(
    60, int(os.getenv("ACCOUNT_QUOTA_PROBE_INTERVAL", "3600"))
)

# Extra seconds an "exhausted" account stays parked after its reported reset time
ACCOUNT_QUOTA_RESET_GRACE: int = max(
    0, int(os.getenv("ACCOUNT_QUOTA_RESET_GRACE", "300"))
)

# How the account pool picks an account for a request:
#   sticky (default) - every request goes to the current account until it fails
#   balanced         - each conversation is assigned to the account with the lowest
#                      credit utilization and stays on it (prompt cache, consistency)
# Failover, circuit breaker and quota parking work the same in both modes.
ACCOUNT_SCHEDULING: str = os.getenv("ACCOUNT_SCHEDULING", "sticky").strip().lower()
if ACCOUNT_SCHEDULING not in ("sticky", "balanced"):
    ACCOUNT_SCHEDULING = "sticky"

# Seconds a conversation stays bound to its account after its last request (balanced mode)
ACCOUNT_SESSION_TTL: int = max(
    60, int(os.getenv("ACCOUNT_SESSION_TTL", "21600"))
)

# Upper bound in seconds for one request's multi-account failover loop
ACCOUNT_FAILOVER_MAX_SECONDS: int = max(
    10, int(os.getenv("ACCOUNT_FAILOVER_MAX_SECONDS", "120"))
)

# ==================================================================================================
# Team Platform Settings
# ==================================================================================================

# Master switch for the team account platform (members, keys, allowances, web UI).
# Requires ACCOUNT_SYSTEM=true.
PLATFORM_ENABLED: bool = os.getenv("PLATFORM_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Secret that unlocks the admin pages (at least 16 characters, differs from PROXY_API_KEY)
PLATFORM_ADMIN_SECRET: str = os.getenv("PLATFORM_ADMIN_SECRET", "")


def _default_platform_data_dir() -> str:
    """
    Build the default platform data directory.

    Returns:
        $LOCALAPPDATA/kiro-gateway/platform when LOCALAPPDATA is set,
        otherwise ~/.local/state/kiro-gateway/platform.
    """
    local_app_data = os.getenv("LOCALAPPDATA", "")
    if local_app_data:
        return str(Path(local_app_data) / "kiro-gateway" / "platform")
    return str(Path.home() / ".local" / "state" / "kiro-gateway" / "platform")


# Directory holding platform.db and its daily snapshots
PLATFORM_DATA_DIR: str = os.getenv("PLATFORM_DATA_DIR", "") or _default_platform_data_dir()

# IAM Identity Center settings for the "add an account" device login (all three or none)
PLATFORM_SSO_START_URL: str = os.getenv("PLATFORM_SSO_START_URL", "")
PLATFORM_SSO_REGION: str = os.getenv("PLATFORM_SSO_REGION", "")
PLATFORM_PROFILE_ARN: str = os.getenv("PLATFORM_PROFILE_ARN", "")

# Allow the web UI on a non-loopback address without TLS
PLATFORM_TEAM_MODE: bool = os.getenv("PLATFORM_TEAM_MODE", "false").lower() in (
    "true",
    "1",
    "yes",
)
PLATFORM_ALLOW_PLAIN_HTTP: bool = os.getenv(
    "PLATFORM_ALLOW_PLAIN_HTTP", "false"
).lower() in ("true", "1", "yes")

# Host names the web UI and /metrics answer to, comma-separated (localhost,
# 127.0.0.1 and [::1] are always allowed; outside team mode so is a loopback
# SERVER_HOST). Empty in team mode: not checked.
PLATFORM_ALLOWED_HOSTS: List[str] = [
    entry.strip() for entry in os.getenv("PLATFORM_ALLOWED_HOSTS", "").split(",") if entry.strip()
]

# Concurrent requests allowed per member unless the member overrides it, kept
# within 1..64 (64 is kiro.platform.members.MAX_CONCURRENCY). The value as set
# is kept too: with the platform on, startup rejects a value above 64.
_PLATFORM_DEFAULT_CONCURRENCY_RAW: int = int(os.getenv("PLATFORM_DEFAULT_CONCURRENCY", "24"))
PLATFORM_DEFAULT_CONCURRENCY: int = min(64, max(1, _PLATFORM_DEFAULT_CONCURRENCY_RAW))

# Days of per-request usage rows to keep
PLATFORM_USAGE_RETENTION_DAYS: int = max(
    1, int(os.getenv("PLATFORM_USAGE_RETENTION_DAYS", "90"))
)

# Daily database snapshots to keep (0 = no snapshots)
PLATFORM_SNAPSHOT_KEEP: int = max(0, int(os.getenv("PLATFORM_SNAPSHOT_KEEP", "7")))

# TLS certificate and key for serving HTTPS directly
SSL_CERTFILE: str = os.getenv("SSL_CERTFILE", "")
SSL_KEYFILE: str = os.getenv("SSL_KEYFILE", "")

# ==================================================================================================
# State Persistence Settings
# ==================================================================================================

# Interval for periodic state.json saving in seconds
STATE_SAVE_INTERVAL_SECONDS: int = int(os.getenv("STATE_SAVE_INTERVAL_SECONDS", "10"))

# ==================================================================================================
# Application Version
# ==================================================================================================

APP_VERSION: str = "2.4.dev.13"
APP_TITLE: str = "Kiro Gateway"
APP_DESCRIPTION: str = "Proxy gateway for Kiro API (Amazon Q Developer / AWS CodeWhisperer). OpenAI and Anthropic compatible. Made by @jwadow"


# ==================================================================================================
# Health-Check HTTP Methods
# ==================================================================================================
# Single source of truth for the HTTP methods that liveness / health-check
# endpoints (e.g. GET / and GET /health) must accept.
#
# Why HEAD is required:
#   FastAPI's APIRoute - unlike Starlette's base Route - does NOT automatically
#   add HEAD to a GET route. A bare ``@router.get("/")`` therefore answers HEAD
#   probes with ``405 Method Not Allowed``. Uptime monitors, load balancers, and
#   container health checks routinely probe with HEAD (RFC 7231 sec. 4.3.2: HEAD is
#   identical to GET but the response carries no body). Registering both methods
#   keeps these probes working while preserving correct HEAD semantics (Starlette
#   strips the response body for HEAD automatically).
#
# Defining this once keeps every health-check endpoint consistent and lets new
# ones opt in without re-deriving the method list.
HEALTH_CHECK_METHODS: List[str] = ["GET", "HEAD"]


def get_kiro_refresh_url(region: str) -> str:
    """Return Kiro Desktop Auth token refresh URL for the specified region."""
    return KIRO_REFRESH_URL_TEMPLATE.format(region=region)


def get_aws_sso_oidc_url(region: str) -> str:
    """Return AWS SSO OIDC token URL for the specified region."""
    return AWS_SSO_OIDC_URL_TEMPLATE.format(region=region)


def get_kiro_api_host(region: str) -> str:
    """Return API host for the specified region."""
    return KIRO_API_HOST_TEMPLATE.format(region=region)


def get_kiro_generate_assistant_response_url(api_host: str) -> str:
    """Return the fully-qualified GenerateAssistantResponse URL for an API host.

    Every generation call (OpenAI Chat, OpenAI Responses, Anthropic Messages, in
    both streaming and non-streaming modes) must build its URL here so the
    request path stays consistent across API surfaces.

    Args:
        api_host: Runtime API host such as ``https://runtime.us-east-1.kiro.dev``.
            A trailing slash is tolerated.

    Returns:
        The host joined with ``KIRO_GENERATE_ASSISTANT_RESPONSE_PATH`` (``/`` by
        default), e.g. ``https://runtime.us-east-1.kiro.dev/``.
    """
    return f"{api_host.rstrip('/')}{KIRO_GENERATE_ASSISTANT_RESPONSE_PATH}"


def get_kiro_q_host(region: str) -> str:
    """Return Q API host for the specified region."""
    return KIRO_Q_HOST_TEMPLATE.format(region=region)


def get_kiro_models_host(region: str) -> str:
    """Return the ListAvailableModels host (q.{region}.amazonaws.com) for the region.

    This is deliberately separate from :func:`get_kiro_api_host` (generation) and
    :func:`get_kiro_q_host` (/mcp): the model catalog operation is only served by the
    AWS Q Developer host, while generation and MCP stay on the runtime host.
    """
    return KIRO_MODELS_HOST_TEMPLATE.format(region=region)

