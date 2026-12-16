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
Kiro Gateway - OpenAI-compatible interface for Kiro API.

Application entry point. Creates FastAPI app and connects routes.

Usage:
    # Using default settings (host: 0.0.0.0, port: 8000)
    python main.py
    
    # With CLI arguments (highest priority)
    python main.py --port 9000
    python main.py --host 127.0.0.1 --port 9000
    
    # With environment variables (medium priority)
    SERVER_PORT=9000 python main.py
    
    # Using uvicorn directly (uvicorn handles its own CLI args). Do not use this
    # with PLATFORM_ENABLED=true: it skips the TLS and serving checks.
    uvicorn main:app --host 0.0.0.0 --port 8000

Priority: CLI args > Environment variables > Default values
"""

import argparse
import asyncio
import json
import logging
import sys
import os
import random
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional, TextIO, Tuple

import httpx
from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from kiro.config import (
    APP_TITLE,
    APP_DESCRIPTION,
    APP_VERSION,
    REFRESH_TOKEN,
    PROFILE_ARN,
    REGION,
    KIRO_CREDS_FILE,
    KIRO_CLI_DB_FILE,
    PROXY_API_KEY,
    LOG_LEVEL,
    SERVER_HOST,
    SERVER_PORT,
    DEFAULT_SERVER_HOST,
    DEFAULT_SERVER_PORT,
    STREAMING_READ_TIMEOUT,
    SSL_VERIFY,
    EXTRA_CA_CERTS,
    HIDDEN_MODELS,
    MODEL_ALIASES,
    HIDDEN_FROM_LIST,
    FALLBACK_MODELS,
    VPN_PROXY_URL,
    apply_vpn_proxy_environment,
    ACCOUNT_SYSTEM,
    PLATFORM_ENABLED,
    PLATFORM_ALLOW_PLAIN_HTTP,
    SSL_CERTFILE,
    SSL_KEYFILE,
    ACCOUNTS_CONFIG_FILE,
    ACCOUNTS_STATE_FILE,
    _warn_timeout_configuration,
    describe_generate_assistant_response_path_override,
)
from kiro.auth import KiroAuthManager
from kiro.cache import ModelInfoCache
from kiro.model_resolver import ModelResolver
from kiro.account_manager import AccountManager
from kiro.log_redaction import redact_path
from kiro.platform.routes_admin import router as platform_admin_router
from kiro.platform.routes_member import (
    public_router as platform_public_router,
    router as platform_member_router,
)
from kiro.platform.routes_web import router as platform_web_router
from kiro.platform.runtime import PlatformRuntime, set_active_runtime, start_platform
from kiro.platform.sessions import (
    PlatformApiError,
    platform_api_error_handler,
    require_metrics_access,
)
from kiro.platform.settings import PlatformSettings, validate_platform_settings
from kiro.platform.team_mode import check_serving, team_mode_active
from kiro.platform.ticket import PlatformMiddleware
from kiro.routes_openai import router as openai_router
from kiro.routes_anthropic import router as anthropic_router
from kiro.exceptions import validation_exception_handler
from kiro.debug_middleware import DebugLoggerMiddleware
from kiro.observability import ObservabilityMiddleware, install_request_id_logging, metrics_router


# --- Loguru Configuration ---
# Line format of the gateway's log sink
LOG_FORMAT = "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <magenta>{extra[request_id]}</magenta> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"


def add_log_sink(sink: Any, level: str) -> int:
    """
    Add a loguru sink with the gateway's log format.

    diagnose=False: tracebacks keep their frames but never print variable
    values, which can hold invite tokens, session cookies or API keys
    (Ruling R33).

    Args:
        sink: Stream (or other loguru sink) to write to.
        level: Minimum level.

    Returns:
        The loguru sink id.
    """
    return logger.add(sink, level=level, colorize=True, format=LOG_FORMAT, diagnose=False)


logger.remove()
# Install the request-id patcher and default BEFORE adding the sink, so the
# format's {extra[request_id]} placeholder always resolves (full-link observability).
install_request_id_logging()
add_log_sink(sys.stderr, LOG_LEVEL)


class InterceptHandler(logging.Handler):
    """
    Intercepts logs from standard logging and redirects them to loguru.
    
    This allows capturing logs from uvicorn, FastAPI and other libraries
    that use standard logging instead of loguru.
    
    Also filters out noisy shutdown-related exceptions (CancelledError, KeyboardInterrupt)
    that are normal during Ctrl+C but uvicorn logs as ERROR, and redacts one-time
    invite/join tokens from uvicorn's access lines (kiro.log_redaction).
    """

    # uvicorn's access record: args = (client_addr, method, full_path, http_version, status)
    ACCESS_LOGGER = "uvicorn.access"
    ACCESS_PATH_ARG = 2
    
    # Exceptions that are normal during shutdown and should not be logged as errors
    SHUTDOWN_EXCEPTIONS = (
        "CancelledError",
        "KeyboardInterrupt",
        "asyncio.exceptions.CancelledError",
    )
    
    @classmethod
    def _redact_access_path(cls, record: logging.LogRecord) -> None:
        """
        Redact the request path of a uvicorn access record in place.

        Records of other loggers, and access records whose args are not the
        access-line tuple, are left unchanged.

        Args:
            record: The record about to be formatted.
        """
        args = record.args
        if (
            record.name != cls.ACCESS_LOGGER
            or not isinstance(args, tuple)
            or len(args) <= cls.ACCESS_PATH_ARG
            or not isinstance(args[cls.ACCESS_PATH_ARG], str)
        ):
            return
        index = cls.ACCESS_PATH_ARG
        record.args = args[:index] + (redact_path(args[index]),) + args[index + 1:]

    def emit(self, record: logging.LogRecord) -> None:
        """
        Forward one stdlib record to loguru.

        Args:
            record: The record.
        """
        self._redact_access_path(record)

        # Filter out shutdown-related exceptions that uvicorn logs as ERROR
        # These are normal during Ctrl+C and don't need to spam the console
        if record.exc_info:
            exc_type = record.exc_info[0]
            if exc_type is not None:
                exc_name = exc_type.__name__
                if exc_name in self.SHUTDOWN_EXCEPTIONS:
                    # Suppress the full traceback, just log a simple message
                    logger.info("Server shutdown in progress...")
                    return
        
        # Also filter by message content for cases where exc_info is not set
        msg = record.getMessage()
        if any(exc in msg for exc in self.SHUTDOWN_EXCEPTIONS):
            return
        
        # Get the corresponding loguru level
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        
        # Find the caller frame for correct source display
        frame, depth = logging.currentframe(), 2
        while frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        
        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


def setup_logging_intercept():
    """
    Configures log interception from standard logging to loguru.
    
    Intercepts logs from:
    - uvicorn (access logs, error logs)
    - uvicorn.error
    - uvicorn.access
    - fastapi
    """
    # List of loggers to intercept
    loggers_to_intercept = [
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
        "fastapi",
    ]
    
    for logger_name in loggers_to_intercept:
        logging_logger = logging.getLogger(logger_name)
        logging_logger.handlers = [InterceptHandler()]
        logging_logger.propagate = False


# Configure uvicorn/fastapi log interception
setup_logging_intercept()


# ==================================================================================================
# VPN/Proxy Configuration
# ==================================================================================================
# Must be set BEFORE creating any httpx clients (including in lifespan)
# httpx automatically picks up HTTP_PROXY, HTTPS_PROXY, ALL_PROXY from environment

_applied_proxy_url = apply_vpn_proxy_environment(VPN_PROXY_URL)
if _applied_proxy_url:
    logger.info(f"Proxy configured: {_applied_proxy_url}")
    logger.debug(f"NO_PROXY: {os.environ['NO_PROXY']}")


# --- Configuration Validation ---
def validate_configuration() -> None:
    """
    Validates that required configuration is present.
    
    Priority:
    1. credentials.json (Account System) - if exists, skip legacy validation
    2. Legacy .env variables (REFRESH_TOKEN, KIRO_CREDS_FILE, KIRO_CLI_DB_FILE)
    
    Checks:
    - Either credentials.json exists OR legacy variables are configured
    - Supports both .env file (local) and environment variables (Docker)
    
    Raises:
        SystemExit: If critical configuration is missing
    """
    # Priority 1: Check if credentials.json exists (Account System)
    # If it exists, legacy .env validation is skipped
    from kiro.config import ACCOUNTS_CONFIG_FILE
    creds_json_path = Path(ACCOUNTS_CONFIG_FILE)
    
    if creds_json_path.exists():
        logger.debug(f"Found {ACCOUNTS_CONFIG_FILE}, skipping legacy .env validation")
        return
    
    # Priority 2: credentials.json doesn't exist - validate legacy .env variables
    errors = []
    
    # Check if .env file exists (optional - can use environment variables)
    env_file = Path(".env")
    
    # Check for credentials (from .env or environment variables)
    has_refresh_token = bool(REFRESH_TOKEN)
    has_creds_file = bool(KIRO_CREDS_FILE)
    has_cli_db = bool(KIRO_CLI_DB_FILE)
    
    # Check if creds file actually exists
    if KIRO_CREDS_FILE:
        creds_path = Path(KIRO_CREDS_FILE).expanduser()
        if not creds_path.exists():
            has_creds_file = False
            logger.warning(f"KIRO_CREDS_FILE not found: {KIRO_CREDS_FILE}")
    
    # Check if CLI database file actually exists
    if KIRO_CLI_DB_FILE:
        cli_db_path = Path(KIRO_CLI_DB_FILE).expanduser()
        if not cli_db_path.exists():
            has_cli_db = False
            logger.warning(f"KIRO_CLI_DB_FILE not found: {KIRO_CLI_DB_FILE}")
    
    # If no credentials found, show helpful error
    if not has_refresh_token and not has_creds_file and not has_cli_db:
        if PLATFORM_ENABLED:
            # Decision 9: the admin adds the first account from the UI
            logger.warning("Platform: no Kiro account configured yet; add one on the Accounts page")
            return
        if not env_file.exists():
            # No .env file and no environment variables
            errors.append(
                "No Kiro credentials configured!\n"
                "\n"
                "To get started:\n"
                "1. Create .env file:\n"
                "   cp .env.example .env\n"
                "\n"
                "2. Edit .env and configure your credentials:\n"
                "   2.1. Set you super-secret password as PROXY_API_KEY\n"
                "   2.2. Set your Kiro credentials:\n"
                "      - Option 1: KIRO_CREDS_FILE to your Kiro credentials JSON file\n"
                "      - Option 2: REFRESH_TOKEN from Kiro IDE traffic\n"
                "      - Option 3: KIRO_CLI_DB_FILE to kiro-cli SQLite database\n"
                "\n"
                "Or use environment variables (for Docker):\n"
                "   docker run -e PROXY_API_KEY=\"...\" -e REFRESH_TOKEN=\"...\" ...\n"
                "\n"
                "See README.md for detailed instructions."
            )
        else:
            # .env exists but no credentials configured
            errors.append(
                "No Kiro credentials configured!\n"
                "\n"
                "   Configure one of the following in your .env file:\n"
                "\n"
                "Set you super-secret password as PROXY_API_KEY\n"
                "   PROXY_API_KEY=\"my-super-secret-password-123\"\n"
                "\n"
                "   Option 1 (Recommended): JSON credentials file\n"
                "      KIRO_CREDS_FILE=\"path/to/your/kiro-credentials.json\"\n"
                "\n"
                "   Option 2: Refresh token\n"
                "      REFRESH_TOKEN=\"your_refresh_token_here\"\n"
                "\n"
                "   Option 3: kiro-cli SQLite database (AWS SSO)\n"
                "      KIRO_CLI_DB_FILE=\"~/.local/share/kiro-cli/data.sqlite3\"\n"
                "      Windows: KIRO_CLI_DB_FILE=\"~/AppData/Local/kiro-cli/data.sqlite3\"\n"
                "\n"
                "   See README.md for how to obtain credentials."
            )
    
    # Print errors and exit if any
    if errors:
        logger.error("")
        logger.error("=" * 60)
        logger.error("  CONFIGURATION ERROR")
        logger.error("=" * 60)
        for error in errors:
            for line in error.split('\n'):
                logger.error(f"  {line}")
        logger.error("=" * 60)
        logger.error("")
        raise RuntimeError("Configuration validation failed")
    
    # Note: Credential loading details are logged by KiroAuthManager


# --- Lifespan Manager ---
# Random pause in seconds between two account initializations at startup
_STARTUP_INIT_PAUSE_RANGE = (8.0, 16.0)


async def _startup_init_pause() -> None:
    """
    Wait a random time between two account initializations at startup.

    Spreads the token refresh and model-catalog requests of several accounts
    over time instead of sending them in one burst.
    """
    await asyncio.sleep(random.uniform(*_STARTUP_INIT_PAUSE_RANGE))


async def _start_platform_runtime() -> Optional[PlatformRuntime]:
    """
    Validate the platform settings and start the platform runtime (team account platform).

    Returns:
        The active runtime, or None when PLATFORM_ENABLED is off.

    Raises:
        RuntimeError: If the platform configuration is invalid (each problem is
            logged first), or from start_platform().
        PlatformStoreError: From start_platform() (e.g. a newer database).
        PlatformInputError: From start_platform() (PROXY_API_KEY unusable).
        OSError: From start_platform() (data directory not writable).
        sqlite3.Error: From start_platform() (database not usable).
    """
    if not PLATFORM_ENABLED:
        return None
    platform_settings = PlatformSettings.from_config()
    platform_errors = validate_platform_settings(
        platform_settings, account_system=ACCOUNT_SYSTEM
    )
    if platform_errors:
        for message in platform_errors:
            logger.error(f"Platform configuration: {message}")
        raise RuntimeError("Platform configuration is invalid")
    # A non-loopback bind address implies team mode: debug logging starts off
    return await start_platform(
        platform_settings, team_mode=team_mode_active(platform_settings, SERVER_HOST)
    )


async def _attach_platform_pool(
    platform_runtime: Optional[PlatformRuntime], manager: AccountManager
) -> None:
    """
    With the platform on, let the account registry decide the pool, sweep the
    gateway's accounts directory and start maintenance.

    Runs after load_credentials() and before state.json is applied. The sweep
    deletes account directories no live row references and stale temporary
    token files; no device login can be writing yet.

    Args:
        platform_runtime: The active runtime, or None (platform off: nothing happens).
        manager: The AccountManager, after load_credentials().
    """
    if platform_runtime is None:
        return
    await platform_runtime.attach_pool(manager)
    if platform_runtime.registry is not None:
        await platform_runtime.registry.sweep_accounts_dir()
    # Daily maintenance: DB snapshot, usage purge, web-session purge
    platform_runtime.start_maintenance()


async def _refresh_platform_usage(platform_runtime: Optional[PlatformRuntime]) -> None:
    """
    Query usage again for accounts with overage disallowed, before serving.

    Ruling R39: usage_query_failed is not persisted, so a failure keeps such
    an account out instead of trusting the snapshot from state.json.

    Args:
        platform_runtime: The active runtime, or None (platform off: nothing happens).
    """
    if platform_runtime is not None and platform_runtime.registry is not None:
        await platform_runtime.registry.refresh_disallowed_overage_usage()


async def _close_platform_runtime(platform_runtime: Optional[PlatformRuntime]) -> None:
    """
    At shutdown: stop maintenance, then deactivate and close the platform runtime.

    Args:
        platform_runtime: The active runtime, or None (platform off: nothing happens).
    """
    if platform_runtime is None:
        return
    await platform_runtime.stop_maintenance()
    set_active_runtime(None)
    await platform_runtime.close()


async def _close_after_failed_startup(
    app: FastAPI, platform_runtime: Optional[PlatformRuntime]
) -> None:
    """
    After a startup failure: deactivate and close the platform runtime (if it
    started) and close the shared HTTP client.

    Args:
        app: The FastAPI application (app.state.http_client is closed).
        platform_runtime: The active runtime, or None.
    """
    if platform_runtime is not None:
        set_active_runtime(None)
        await platform_runtime.close()
    await app.state.http_client.aclose()
    logger.info("Startup failed; platform runtime and shared HTTP client closed")


async def _start_account_pool(
    app: FastAPI, platform_runtime: Optional[PlatformRuntime]
) -> Tuple["asyncio.Task[None]", Optional["asyncio.Task[None]"]]:
    """
    Load the account pool, initialize every account and start its background tasks.

    Creates credentials.json from .env when needed (legacy fallback), builds
    app.state.account_manager, lets the platform's account registry decide the
    pool when the platform is on, initializes the accounts one at a time and
    starts the state saver and, in account-system mode, the usage poller.

    Args:
        app: The FastAPI application (app.state gets account_manager and account_system).
        platform_runtime: The active platform runtime, or None with the platform off.

    Returns:
        (state-saving task, usage-poller task or None).

    Raises:
        RuntimeError: With the platform off, when no account is configured or
            none could be initialized.
    """
    # ==============================================================================
    # Legacy Fallback: .env → credentials.json
    # ==============================================================================
    creds_path = Path(ACCOUNTS_CONFIG_FILE)

    # Check if we have legacy .env credentials
    has_refresh_token = bool(REFRESH_TOKEN)
    has_creds_file = bool(KIRO_CREDS_FILE) and Path(KIRO_CREDS_FILE).expanduser().exists()
    has_cli_db = bool(KIRO_CLI_DB_FILE) and Path(KIRO_CLI_DB_FILE).expanduser().exists()

    # Helper function to add optional per-account overrides from .env
    def _add_env_overrides(entry: dict) -> None:
        """Add optional per-account overrides from .env (only if set)"""
        profile_arn = os.getenv("PROFILE_ARN")
        if profile_arn:
            entry["profile_arn"] = profile_arn

        region = os.getenv("KIRO_REGION")
        if region:
            entry["region"] = region

        api_region = os.getenv("KIRO_API_REGION")
        if api_region:
            entry["api_region"] = api_region

    if ACCOUNT_SYSTEM:
        # Account system enabled: create credentials.json ONCE (migration)
        if not creds_path.exists():
            if has_refresh_token or has_creds_file or has_cli_db:
                logger.info("credentials.json not found, creating from .env (one-time migration)")
                credentials = []

                # Priority: SQLite DB > JSON file > environment variables (same as KiroAuthManager)
                if has_cli_db:
                    entry = {
                        "type": "sqlite",
                        "path": KIRO_CLI_DB_FILE
                    }
                    _add_env_overrides(entry)
                    credentials.append(entry)
                elif has_creds_file:
                    entry = {
                        "type": "json",
                        "path": KIRO_CREDS_FILE
                    }
                    _add_env_overrides(entry)
                    credentials.append(entry)
                elif has_refresh_token:
                    entry = {
                        "type": "refresh_token",
                        "refresh_token": REFRESH_TOKEN
                    }
                    _add_env_overrides(entry)
                    credentials.append(entry)

                # Save credentials.json
                with open(creds_path, 'w', encoding='utf-8') as f:
                    json.dump(credentials, f, indent=2, ensure_ascii=False)

                logger.info("Created credentials.json from .env (one-time migration)")
    else:
        # Legacy mode: ALWAYS recreate credentials.json from .env
        if has_refresh_token or has_creds_file or has_cli_db:
            logger.debug("Legacy mode: recreating credentials.json from .env")
            credentials = []

            # Priority: SQLite DB > JSON file > environment variables (same as KiroAuthManager)
            if has_cli_db:
                entry = {
                    "type": "sqlite",
                    "path": KIRO_CLI_DB_FILE
                }
                _add_env_overrides(entry)
                credentials.append(entry)
            elif has_creds_file:
                entry = {
                    "type": "json",
                    "path": KIRO_CREDS_FILE
                }
                _add_env_overrides(entry)
                credentials.append(entry)
            elif has_refresh_token:
                entry = {
                    "type": "refresh_token",
                    "refresh_token": REFRESH_TOKEN
                }
                _add_env_overrides(entry)
                credentials.append(entry)

            # Save credentials.json (overwrite if exists)
            with open(creds_path, 'w', encoding='utf-8') as f:
                json.dump(credentials, f, indent=2, ensure_ascii=False)

            logger.debug("credentials.json recreated from .env (legacy mode)")

    # ==============================================================================
    # Create AccountManager
    # ==============================================================================
    app.state.account_manager = AccountManager(
        credentials_file=ACCOUNTS_CONFIG_FILE,
        state_file=ACCOUNTS_STATE_FILE
    )

    # Load credentials and state. With the platform on, the account registry
    # decides the pool (attach_pool) before state.json is applied.
    await app.state.account_manager.load_credentials()
    await _attach_platform_pool(platform_runtime, app.state.account_manager)
    await app.state.account_manager.load_state()

    # Store account_system flag
    app.state.account_system = ACCOUNT_SYSTEM

    # ==============================================================================
    # Initialize every account (blocking, one at a time)
    # ==============================================================================
    all_accounts = list(app.state.account_manager._accounts.keys())

    if not all_accounts:
        if platform_runtime is None:
            logger.error("No accounts configured in credentials.json")
            raise RuntimeError("No accounts configured in credentials.json")
        # Decision 9: the admin can add the first account from the UI
        logger.warning("No Kiro accounts in the pool yet; add one on the Accounts page")

    # Start from the sticky index in state.json so the current account is ready first
    start_index = app.state.account_manager._current_account_index

    # Initialize all accounts, not just the first working one, so the usage poller
    # can watch every account, including accounts also used on other machines.
    # Attempts are sequential with a random pause in between, never concurrent.
    initialized_count = 0

    for i in range(len(all_accounts)):
        if i > 0:
            await _startup_init_pause()

        current_index = (start_index + i) % len(all_accounts)
        account_id = all_accounts[current_index]

        logger.info(f"Attempting to initialize account: {account_id}")

        success = await app.state.account_manager._initialize_account(account_id)

        if success:
            logger.info(f"Successfully initialized account: {account_id}")
            initialized_count += 1
        else:
            logger.warning(f"Failed to initialize account: {account_id}")

    if initialized_count == 0 and all_accounts:
        if platform_runtime is None:
            logger.error("Failed to initialize any account. Check your credentials.")
            raise RuntimeError("Failed to initialize any account")
        logger.warning(
            "No Kiro account could be initialized at startup; check them on the Accounts page"
        )

    logger.info(f"Initialized {initialized_count}/{len(all_accounts)} account(s) at startup")

    await _refresh_platform_usage(platform_runtime)

    # Save initial state
    await app.state.account_manager._save_state()

    # Start background task for periodic state saving
    save_task = asyncio.create_task(
        app.state.account_manager.save_state_periodically()
    )

    # Start background usage poller (account system only). With the platform
    # on, the pool can start empty and grow at runtime, so the poller runs for
    # any pool size (Ruling R16, amended).
    poll_task = None
    if ACCOUNT_SYSTEM:
        poll_coro = (
            app.state.account_manager.poll_usage_periodically(min_accounts=0)
            if platform_runtime is not None
            else app.state.account_manager.poll_usage_periodically()
        )
        poll_task = asyncio.create_task(poll_coro)

    logger.info("Account system initialized successfully")
    return save_task, poll_task


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manages the application lifecycle.
    
    Creates and initializes:
    - Shared HTTP client with connection pooling
    - KiroAuthManager for token management
    - ModelInfoCache for model caching
    
    The shared HTTP client is used by all requests to reduce memory usage
    and enable connection reuse. This is especially important for handling
    concurrent requests efficiently (fixes issue #24).
    """
    logger.info("Starting application... Creating state managers.")

    path_override_message = describe_generate_assistant_response_path_override()
    if path_override_message:
        logger.info(path_override_message)
    
    # Create shared HTTP client with connection pooling
    # This reduces memory usage and enables connection reuse across requests
    # Limits: max 100 total connections, max 20 keep-alive connections
    limits = httpx.Limits(
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=30.0  # Close idle connections after 30 seconds
    )
    # Timeout configuration for streaming (long read timeout for model "thinking")
    timeout = httpx.Timeout(
        connect=30.0,
        read=STREAMING_READ_TIMEOUT,  # 300 seconds for streaming
        write=30.0,
        pool=30.0
    )
    app.state.http_client = httpx.AsyncClient(
        limits=limits,
        timeout=timeout,
        follow_redirects=True,
        verify=SSL_VERIFY  # process-scoped extra CA trust (see config.get_ssl_verify)
    )
    logger.info("Shared HTTP client created with connection pooling")
    if SSL_VERIFY is not True:
        logger.info(
            f"TLS: trusting extra CA from KIRO_EXTRA_CA_CERTS ({EXTRA_CA_CERTS}) "
            f"for this process only (OS trust store untouched)"
        )
    
    # Startup runs in one try: on any failure the platform runtime is
    # deactivated and closed and the shared HTTP client closed.
    platform_runtime: Optional[PlatformRuntime] = None
    started = False
    try:
        platform_runtime = await _start_platform_runtime()
        save_task, poll_task = await _start_account_pool(app, platform_runtime)
        started = True
    finally:
        if not started:
            await _close_after_failed_startup(app, platform_runtime)
    
    yield
    
    # Graceful shutdown
    logger.info("Shutting down application...")
    
    # Cancel background tasks
    save_task.cancel()
    try:
        await save_task
    except asyncio.CancelledError:
        pass
    
    if poll_task is not None:
        poll_task.cancel()
        try:
            await poll_task
        except asyncio.CancelledError:
            pass
    
    # Final state save
    await app.state.account_manager._save_state()
    logger.info("Final state saved")

    await _close_platform_runtime(platform_runtime)
    
    # Close HTTP client
    try:
        await app.state.http_client.aclose()
        logger.info("Shared HTTP client closed")
    except Exception as e:
        logger.warning(f"Error closing shared HTTP client: {e}")


# --- FastAPI Application ---
# With the team platform on, the interactive docs and the OpenAPI schema are
# off (decided at import time); with it off, FastAPI's defaults apply.
_DOCS_OPTIONS: Dict[str, Any] = (
    {"docs_url": None, "redoc_url": None, "openapi_url": None} if PLATFORM_ENABLED else {}
)

app = FastAPI(
    title=APP_TITLE,
    description=APP_DESCRIPTION,
    version=APP_VERSION,
    lifespan=lifespan,
    **_DOCS_OPTIONS,
)


# --- CORS Middleware ---
# Allow CORS for all origins to support browser clients
# and tools that send preflight OPTIONS requests. With the team platform on,
# credentials are not allowed (decision 10): API clients send keys in headers
# and are unaffected, but no other site can send the session cookie.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow all origins
    allow_credentials=not PLATFORM_ENABLED,
    allow_methods=["*"],  # Allow all methods (GET, POST, OPTIONS, etc.)
    allow_headers=["*"],  # Allow all headers
)


# --- Debug Logger Middleware ---
# Initializes debug logging BEFORE Pydantic validation
# This allows capturing validation errors (422) in debug logs
app.add_middleware(DebugLoggerMiddleware)


# --- Platform Middleware ---
# Runs inside ObservabilityMiddleware (so the request id and metrics record are
# bound) and outside DebugLoggerMiddleware. It binds the per-request ticket
# holder and settles every admitted member request: credits, usage row and the
# member's concurrency slot, also after a client disconnect. A no-op while the
# platform is off.
app.add_middleware(PlatformMiddleware)


# --- Observability Middleware ---
# Added LAST so it is the outermost middleware: it assigns the request id and binds
# the per-request metrics context before anything else runs, times the whole
# request, captures the response status, injects the x-kiro-gateway-request-id
# response header, and records the metrics once the response completes.
app.add_middleware(ObservabilityMiddleware)


# --- Validation Error Handler Registration ---
app.add_exception_handler(RequestValidationError, validation_exception_handler)

# Platform JSON APIs answer errors as {"error": code, "message": message}.
app.add_exception_handler(PlatformApiError, platform_api_error_handler)


# --- Route Registration ---
# OpenAI-compatible API: /v1/models, /v1/chat/completions
app.include_router(openai_router)

# Anthropic-compatible API: /v1/messages
app.include_router(anthropic_router)

# Team account platform routers are never listed in the OpenAPI schema
# (include_in_schema=False), so /docs shows only the gateway API while the
# platform is off; with it on, the docs are off entirely.

# Team account platform: web sign-in and session endpoints (404 while the
# platform is off).
app.include_router(platform_web_router, include_in_schema=False)

# Team account platform: admin JSON API (admin session required; 404 while the
# platform is off).
app.include_router(platform_admin_router, include_in_schema=False)

# Team account platform: member pages API (member session required), member
# invite redemption and the account owner's join flow (404 while the platform
# is off).
app.include_router(platform_member_router, include_in_schema=False)
app.include_router(platform_public_router, include_in_schema=False)

# Observability: Prometheus metrics exposition at GET /metrics. Open while the
# platform is off; with it on, only the admin (session or admin-secret Bearer).
app.include_router(metrics_router, dependencies=[Depends(require_metrics_access)])


# --- Uvicorn log config ---
# Minimal configuration for redirecting uvicorn logs to loguru.
# Uses InterceptHandler which intercepts logs and passes them to loguru.
UVICORN_LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "default": {
            "class": "main.InterceptHandler",
        },
    },
    "loggers": {
        "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"handlers": ["default"], "level": "INFO", "propagate": False},
        "uvicorn.access": {"handlers": ["default"], "level": "INFO", "propagate": False},
    },
}


# Decorative glyphs for the startup banner, plus ASCII equivalents for output
# streams that cannot encode them (legacy Windows codepages such as cp936).
BANNER_GLYPHS_UNICODE: Dict[str, str] = {
    "logo": "\N{GHOST}",
    "arrow": "\N{HEAVY ROUND-TIPPED RIGHTWARDS ARROW}",
    "rule": "\N{BOX DRAWINGS LIGHT HORIZONTAL}",
    "chat": "\N{SPEECH BALLOON}",
}

BANNER_GLYPHS_ASCII: Dict[str, str] = {
    "logo": "*",
    "arrow": ">",
    "rule": "-",
    "chat": "*",
}


def parse_cli_args() -> argparse.Namespace:
    """
    Parse command-line arguments for server configuration.
    
    CLI arguments have the highest priority, overriding both
    environment variables and default values.
    
    Returns:
        Parsed arguments namespace with host and port values
    """
    parser = argparse.ArgumentParser(
        description=f"{APP_TITLE} - {APP_DESCRIPTION}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Configuration Priority (highest to lowest):
  1. CLI arguments (--host, --port)
  2. Environment variables (SERVER_HOST, SERVER_PORT)
  3. Default values (0.0.0.0:8000)

Examples:
  python main.py                          # Use defaults or env vars
  python main.py --port 9000              # Override port only
  python main.py --host 127.0.0.1         # Local connections only
  python main.py -H 0.0.0.0 -p 8080       # Short form
  
  SERVER_PORT=9000 python main.py         # Via environment
  uvicorn main:app --port 9000            # Via uvicorn directly (platform off only:
                                          # with PLATFORM_ENABLED=true it skips the
                                          # TLS and serving checks; use python main.py)
        """
    )
    
    parser.add_argument(
        "-H", "--host",
        type=str,
        default=None,  # None means "use env or default"
        metavar="HOST",
        help=f"Server host address (default: {DEFAULT_SERVER_HOST}, env: SERVER_HOST)"
    )
    
    parser.add_argument(
        "-p", "--port",
        type=int,
        default=None,  # None means "use env or default"
        metavar="PORT",
        help=f"Server port (default: {DEFAULT_SERVER_PORT}, env: SERVER_PORT)"
    )
    
    parser.add_argument(
        "-v", "--version",
        action="version",
        version=f"%(prog)s {APP_VERSION}"
    )
    
    return parser.parse_args()


def resolve_server_config(args: argparse.Namespace) -> tuple[str, int]:
    """
    Resolve final server configuration using priority hierarchy.
    
    Priority (highest to lowest):
    1. CLI arguments (--host, --port)
    2. Environment variables (SERVER_HOST, SERVER_PORT)
    3. Default values (0.0.0.0:8000)
    
    Args:
        args: Parsed CLI arguments
        
    Returns:
        Tuple of (host, port) with resolved values
    """
    # Host resolution: CLI > ENV > Default
    if args.host is not None:
        final_host = args.host
        host_source = "CLI argument"
    elif SERVER_HOST != DEFAULT_SERVER_HOST:
        final_host = SERVER_HOST
        host_source = "environment variable"
    else:
        final_host = DEFAULT_SERVER_HOST
        host_source = "default"
    
    # Port resolution: CLI > ENV > Default
    if args.port is not None:
        final_port = args.port
        port_source = "CLI argument"
    elif SERVER_PORT != DEFAULT_SERVER_PORT:
        final_port = SERVER_PORT
        port_source = "environment variable"
    else:
        final_port = DEFAULT_SERVER_PORT
        port_source = "default"
    
    # Log configuration sources for transparency
    logger.debug(f"Host: {final_host} (from {host_source})")
    logger.debug(f"Port: {final_port} (from {port_source})")
    
    return final_host, final_port


def uvicorn_options(
    host: str,
    port: int,
    *,
    platform_enabled: bool,
    allow_plain_http: bool,
    ssl_certfile: str = "",
    ssl_keyfile: str = "",
) -> Dict[str, Any]:
    """
    Build the keyword arguments for uvicorn.run().

    With the platform on, uvicorn rewrites the client address and scheme from
    X-Forwarded-For / X-Forwarded-Proto only when the operator declared a TLS
    proxy in front (PLATFORM_ALLOW_PLAIN_HTTP). Otherwise a local web page or
    client could forge them and dodge the login throttle or fake https. With
    the platform off, uvicorn keeps its defaults, as before the platform.

    The TLS certificate and key reach uvicorn only as a pair ("~" expanded),
    with the platform on or off.

    Args:
        host: Address to bind.
        port: Port to bind.
        platform_enabled: Whether the team platform is on.
        allow_plain_http: Whether a TLS proxy runs in front (PLATFORM_ALLOW_PLAIN_HTTP).
        ssl_certfile: SSL_CERTFILE, or "".
        ssl_keyfile: SSL_KEYFILE, or "".

    Returns:
        Keyword arguments for uvicorn.run().
    """
    options: Dict[str, Any] = {
        "host": host,
        "port": port,
        "log_config": UVICORN_LOG_CONFIG,
    }
    if platform_enabled:
        options["proxy_headers"] = allow_plain_http
    if ssl_certfile and ssl_keyfile:
        options["ssl_certfile"] = os.path.expanduser(ssl_certfile)
        options["ssl_keyfile"] = os.path.expanduser(ssl_keyfile)
    return options


# Logged when only one TLS setting is set: uvicorn gets neither (uvicorn_options)
HALF_TLS_PAIR_MESSAGE = (
    "Only {only} is set. TLS needs both SSL_CERTFILE and SSL_KEYFILE, "
    "so the server runs on plain HTTP."
)


def validate_serving(host: str, *, platform_enabled: bool, certfile: str, keyfile: str) -> None:
    """
    Refuse to serve the platform beyond this machine without TLS.

    Runs the team-mode serving checks (kiro.platform.team_mode.check_serving)
    when the platform is on; with it off, nothing is checked. Either way, a
    server about to start with only one of SSL_CERTFILE and SSL_KEYFILE set
    logs a WARNING: uvicorn gets neither, so it serves plain HTTP.

    Args:
        host: Resolved bind address.
        platform_enabled: Whether the team platform is on.
        certfile: SSL_CERTFILE, or "".
        keyfile: SSL_KEYFILE, or "".

    Raises:
        SystemExit: With status 1 after logging each error.
    """
    if platform_enabled:
        errors = check_serving(PlatformSettings.from_config(), host, certfile, keyfile)
        if errors:
            for message in errors:
                logger.error(f"Platform serving check: {message}")
            raise SystemExit(1)
    if bool(certfile) != bool(keyfile):
        only = "SSL_CERTFILE" if certfile else "SSL_KEYFILE"
        logger.warning(HALF_TLS_PAIR_MESSAGE.format(only=only))


def _select_banner_glyphs(stream: Optional[TextIO] = None) -> Dict[str, str]:
    """
    Choose banner glyphs the target stream is able to encode.

    The decorative characters are outside every legacy single/double-byte codepage.
    On a Windows console running such a codepage (for example cp936 on Chinese
    Windows) - or when stdout is redirected to a file that inherits it - writing
    them raises UnicodeEncodeError, which used to abort startup before the server
    ever came up. In that situation plain ASCII equivalents are used instead.

    Args:
        stream: Output stream to inspect (defaults to sys.stdout)

    Returns:
        Mapping of glyph name to a character the stream can encode
    """
    target = sys.stdout if stream is None else stream
    encoding = getattr(target, "encoding", None)

    if not encoding:
        # No declared encoding - assume the most restrictive case
        return BANNER_GLYPHS_ASCII

    try:
        "".join(BANNER_GLYPHS_UNICODE.values()).encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return BANNER_GLYPHS_ASCII

    return BANNER_GLYPHS_UNICODE


def print_startup_banner(
    host: str, port: int, *, platform_enabled: bool = False, tls: bool = False
) -> None:
    """
    Print a startup banner with server information.
    
    Decorative glyphs are downgraded to ASCII when the output stream cannot encode
    them, so the banner never prevents the server from starting.

    Args:
        host: Server host address
        port: Server port
        platform_enabled: Whether the team platform is on: the admin and member
            page URLs replace the API docs line (the docs are off).
        tls: Whether uvicorn serves TLS itself (https URLs).
    """
    if sys.stdout is None:
        # pythonw.exe has no console streams. A cosmetic banner must not block
        # the scheduled gateway process from starting.
        return

    # ANSI color codes
    GREEN = "\033[92m"
    CYAN = "\033[96m"
    YELLOW = "\033[93m"
    WHITE = "\033[97m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"
    
    glyphs = _select_banner_glyphs()
    rule = glyphs["rule"] * 48

    # Determine display URL
    display_host = "localhost" if host == "0.0.0.0" else host
    scheme = "https" if tls else "http"
    url = f"{scheme}://{display_host}:{port}"

    if platform_enabled:
        page_lines = [
            f"  {DIM}Admin:         {url}/admin{RESET}",
            f"  {DIM}Member:        {url}/me{RESET}",
        ]
    else:
        page_lines = [f"  {DIM}API Docs:      {url}/docs{RESET}"]

    lines = [
        "",
        f"  {WHITE}{BOLD}{glyphs['logo']} {APP_TITLE} v{APP_VERSION}{RESET}",
        "",
        f"  {WHITE}Server running at:{RESET}",
        f"  {GREEN}{BOLD}{glyphs['arrow']}  {url}{RESET}",
        "",
        *page_lines,
        f"  {DIM}Health Check:  {url}/health{RESET}",
        "",
        f"  {DIM}{rule}{RESET}",
        f"  {WHITE}{glyphs['chat']} Found a bug? Need help? Have questions?{RESET}",
        f"  {YELLOW}{glyphs['arrow']}  https://github.com/jwadow/kiro-gateway/issues{RESET}",
        f"  {DIM}{rule}{RESET}",
        "",
    ]
    banner = "\n".join(lines)

    try:
        print(banner)
    except UnicodeEncodeError:
        # Second layer of defense: some streams misreport their encoding (or are
        # wrapped by tooling that re-encodes), so drop anything non-encodable
        # rather than let a cosmetic banner abort startup.
        print(banner.encode("ascii", "replace").decode("ascii"))


# --- Entry Point ---
if __name__ == "__main__":
    import uvicorn
    
    # Parse CLI arguments first (handles --version, --help without requiring config)
    args = parse_cli_args()
    
    # Run configuration validation before starting server
    validate_configuration()
    
    # Warn about suboptimal timeout configuration
    _warn_timeout_configuration()
    
    # Resolve final configuration with priority hierarchy
    final_host, final_port = resolve_server_config(args)

    # With the platform on, refuse to serve beyond this machine without TLS.
    # With the platform on or off, warn when only one of SSL_CERTFILE and
    # SSL_KEYFILE is set (the server then runs on plain HTTP).
    validate_serving(
        final_host, platform_enabled=PLATFORM_ENABLED, certfile=SSL_CERTFILE, keyfile=SSL_KEYFILE
    )

    # uvicorn imports this file again as the "main" module, whose lifespan reads
    # SERVER_HOST from kiro.config to decide team mode; hand it the resolved host
    # (a --host argument overrides the environment).
    import kiro.config
    kiro.config.SERVER_HOST = final_host

    # Print startup banner
    print_startup_banner(
        final_host,
        final_port,
        platform_enabled=PLATFORM_ENABLED,
        tls=bool(SSL_CERTFILE and SSL_KEYFILE),
    )
    
    logger.info(f"Starting Uvicorn server on {final_host}:{final_port}...")
    
    # Use string reference to avoid double module import
    uvicorn.run(
        "main:app",
        **uvicorn_options(
            final_host,
            final_port,
            platform_enabled=PLATFORM_ENABLED,
            allow_plain_http=PLATFORM_ALLOW_PLAIN_HTTP,
            ssl_certfile=SSL_CERTFILE,
            ssl_keyfile=SSL_KEYFILE,
        ),
    )
