# -*- coding: utf-8 -*-

"""
Tests for main.py lifespan() function - Account System initialization.

Tests cover:
- Legacy fallback: .env → credentials.json migration
- AccountManager initialization
- Initialization of every account at startup
- Background task management
"""

import asyncio
import json
import pytest
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, Mock, patch, call
from contextlib import asynccontextmanager


@pytest.fixture(autouse=True)
def startup_pause(monkeypatch):
    """
    Replace the random pause between startup account initializations.

    The real pause waits 8-16 s; tests must not take real seconds.

    Returns:
        AsyncMock standing in for main._startup_init_pause, with the real
        function kept on its ``original`` attribute.
    """
    import main

    pause = AsyncMock()
    pause.original = main._startup_init_pause
    monkeypatch.setattr(main, "_startup_init_pause", pause)
    return pause


async def _run_startup(monkeypatch, tmp_path, accounts, start_index=0, failing=()):
    """
    Run lifespan in account-system mode with mocked accounts.

    Args:
        monkeypatch: pytest monkeypatch fixture.
        tmp_path: pytest temporary directory.
        accounts: Account IDs in credentials order.
        start_index: Sticky index restored from state.json.
        failing: Account IDs whose initialization fails.

    Returns:
        Account IDs in the order initialization was attempted.
    """
    monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
    monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
    monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
    monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
    monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(tmp_path / "credentials.json"))
    monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(tmp_path / "state.json"))

    attempts = []

    async def track_initialize(account_id):
        attempts.append(account_id)
        return account_id not in failing

    mock_manager = AsyncMock()
    mock_manager._accounts = {account_id: MagicMock() for account_id in accounts}
    mock_manager._current_account_index = start_index
    mock_manager._initialize_account = track_initialize
    mock_manager._save_state = AsyncMock()
    mock_manager.save_state_periodically = AsyncMock()

    with patch("main.AccountManager", return_value=mock_manager):
        with patch("main.httpx.AsyncClient") as mock_client_class:
            mock_client_class.return_value = AsyncMock()
            from main import lifespan, app

            async with lifespan(app):
                pass

    return attempts


# =============================================================================
# Test Class: Legacy Fallback (Migration)
# =============================================================================

class TestLifespanLegacyFallback:
    """
    Tests for legacy .env → credentials.json migration.
    
    What it does: Verifies automatic migration from .env to credentials.json
    Purpose: Ensure backward compatibility with existing .env configurations
    """
    
    @pytest.mark.asyncio
    async def test_lifespan_legacy_mode_recreate_credentials(self, tmp_path, monkeypatch):
        """
        Test 92: ACCOUNT_SYSTEM=false всегда пересоздаёт credentials.json
        
        What it does: Verifies that legacy mode recreates credentials.json on every startup
        Purpose: Ensure .env changes are always reflected in legacy mode
        """
        print("\n=== Test 92: Legacy mode recreates credentials.json ===")
        
        # Arrange: Patch constants directly in main module (not os.environ)
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", False)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_refresh_token")
        monkeypatch.setattr("main.PROFILE_ARN", "arn:aws:codewhisperer:us-east-1:123456789:profile/test")
        monkeypatch.setattr("main.REGION", "us-east-1")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        # Create old credentials.json
        old_creds = [{"type": "json", "path": "/old/path.json"}]
        creds_file.write_text(json.dumps(old_creds))
        print(f"Created old credentials.json: {old_creds}")
        
        # Mock config paths
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        # Mock AccountManager to prevent actual initialization
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                # Import and run lifespan
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert: credentials.json was recreated
        assert creds_file.exists()
        new_creds = json.loads(creds_file.read_text())
        print(f"New credentials.json: {new_creds}")
        
        assert len(new_creds) == 1
        assert new_creds[0]["type"] == "refresh_token"
        assert new_creds[0]["refresh_token"] == "test_refresh_token"
        print("✓ credentials.json was recreated from .env in legacy mode")
    
    @pytest.mark.asyncio
    async def test_lifespan_account_system_one_time_migration(self, tmp_path, monkeypatch):
        """
        Test 93: ACCOUNT_SYSTEM=true создаёт credentials.json только раз
        
        What it does: Verifies one-time migration in account system mode
        Purpose: Ensure credentials.json is not overwritten after initial migration
        """
        print("\n=== Test 93: Account system one-time migration ===")
        
        # Arrange: Patch constants directly
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_refresh_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        # First run: no credentials.json
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                # First run
                async with lifespan(app):
                    pass
        
        assert creds_file.exists()
        first_content = creds_file.read_text()
        print(f"First run created: {first_content}")
        
        # Modify credentials.json manually
        manual_creds = [{"type": "json", "path": "/manual/path.json"}]
        creds_file.write_text(json.dumps(manual_creds))
        print(f"Manually modified to: {manual_creds}")
        
        # Second run: credentials.json exists
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                async with lifespan(app):
                    pass
        
        # Assert: credentials.json was NOT overwritten
        second_content = json.loads(creds_file.read_text())
        print(f"Second run kept: {second_content}")
        
        assert second_content == manual_creds
        print("✓ credentials.json was not overwritten on second run")
    
    @pytest.mark.asyncio
    async def test_lifespan_migration_priority_sqlite(self, tmp_path, monkeypatch):
        """
        Test 94: Приоритет SQLite > JSON > refresh_token
        
        What it does: Verifies credential source priority during migration
        Purpose: Ensure correct priority order matches KiroAuthManager
        """
        print("\n=== Test 94: Migration priority SQLite > JSON > refresh_token ===")
        
        # Arrange: all three sources present
        # Create SQLite DB
        import sqlite3
        sqlite_db = tmp_path / "data.sqlite3"
        conn = sqlite3.connect(str(sqlite_db))
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
        cursor.execute(
            "INSERT INTO auth_kv VALUES (?, ?)",
            ("codewhisperer:odic:token", json.dumps({"access_token": "sqlite_token"}))
        )
        conn.commit()
        conn.close()
        
        # Create JSON file
        json_file = tmp_path / "kiro-auth.json"
        json_file.write_text(json.dumps({"accessToken": "json_token"}))
        
        # Patch constants directly
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_refresh_token")
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", str(sqlite_db))
        monkeypatch.setattr("main.KIRO_CREDS_FILE", str(json_file))
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert: SQLite was chosen (highest priority)
        creds = json.loads(creds_file.read_text())
        print(f"Created credentials: {creds}")
        
        assert len(creds) == 1
        assert creds[0]["type"] == "sqlite"
        assert creds[0]["path"] == str(sqlite_db)
        print("✓ SQLite was chosen (highest priority)")
    
    @pytest.mark.asyncio
    async def test_lifespan_migration_add_env_overrides(self, tmp_path, monkeypatch):
        """
        Test 95: Добавление profile_arn, region, api_region из .env
        
        What it does: Verifies that env var overrides are added to migrated credentials
        Purpose: Ensure per-account parameters are preserved during migration
        """
        print("\n=== Test 95: Add env overrides during migration ===")
        
        # Arrange: Patch constants and also patch os.getenv for _add_env_overrides
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_refresh_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        # Patch os.getenv for the helper function
        monkeypatch.setenv("PROFILE_ARN", "arn:aws:codewhisperer:eu-central-1:123456789:profile/test")
        monkeypatch.setenv("KIRO_REGION", "eu-west-1")
        monkeypatch.setenv("KIRO_API_REGION", "eu-central-1")
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert: overrides were added
        creds = json.loads(creds_file.read_text())
        print(f"Created credentials with overrides: {creds}")
        
        assert creds[0]["profile_arn"] == "arn:aws:codewhisperer:eu-central-1:123456789:profile/test"
        assert creds[0]["region"] == "eu-west-1"
        assert creds[0]["api_region"] == "eu-central-1"
        print("✓ Env overrides were added to credentials.json")
    
    @pytest.mark.asyncio
    async def test_lifespan_skip_migration_if_exists(self, tmp_path, monkeypatch):
        """
        Test 96: Пропуск миграции если credentials.json существует
        
        What it does: Verifies migration is skipped when credentials.json already exists
        Purpose: Prevent overwriting user-managed credentials
        """
        print("\n=== Test 96: Skip migration if credentials.json exists ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_refresh_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        # Pre-create credentials.json
        existing_creds = [{"type": "json", "path": "/existing/path.json"}]
        creds_file.write_text(json.dumps(existing_creds))
        print(f"Pre-existing credentials.json: {existing_creds}")
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert: credentials.json was not modified
        final_creds = json.loads(creds_file.read_text())
        print(f"Final credentials.json: {final_creds}")
        
        assert final_creds == existing_creds
        print("✓ Migration was skipped, existing credentials.json preserved")


# =============================================================================
# Test Class: AccountManager Initialization
# =============================================================================

class TestLifespanAccountManagerInit:
    """
    Tests for AccountManager initialization and lifecycle.
    
    What it does: Verifies AccountManager creation, account initialization, and background tasks
    Purpose: Ensure proper startup and shutdown of Account System
    """
    
    @pytest.mark.asyncio
    async def test_lifespan_create_account_manager(self, tmp_path, monkeypatch):
        """
        Test 97: Создание AccountManager с правильными путями
        
        What it does: Verifies AccountManager is created with correct file paths
        Purpose: Ensure AccountManager receives proper configuration
        """
        print("\n=== Test 97: Create AccountManager with correct paths ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        # Track AccountManager creation
        manager_created_with = {}
        
        class MockAccountManager:
            def __init__(self, credentials_file, state_file):
                manager_created_with["credentials_file"] = credentials_file
                manager_created_with["state_file"] = state_file
                self._accounts = {"test": MagicMock()}
                self._current_account_index = 0
            
            async def load_credentials(self):
                pass
            
            async def load_state(self):
                pass
            
            async def _initialize_account(self, account_id):
                return True
            
            async def _save_state(self):
                pass
            
            async def save_state_periodically(self):
                await asyncio.sleep(1000)

            async def poll_usage_periodically(self):
                return

        with patch("main.AccountManager", MockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert
        print(f"AccountManager created with: {manager_created_with}")
        assert manager_created_with["credentials_file"] == str(creds_file)
        assert manager_created_with["state_file"] == str(state_file)
        print("✓ AccountManager created with correct paths")
    
    @pytest.mark.asyncio
    async def test_lifespan_load_credentials_and_state(self, tmp_path, monkeypatch):
        """
        Test 98: Вызов load_credentials() и load_state()
        
        What it does: Verifies that load methods are called during startup
        Purpose: Ensure credentials and state are loaded before initialization
        """
        print("\n=== Test 98: Call load_credentials() and load_state() ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        load_calls = {"credentials": False, "state": False}
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        
        async def track_load_credentials():
            load_calls["credentials"] = True
        
        async def track_load_state():
            load_calls["state"] = True
        
        mock_manager.load_credentials = track_load_credentials
        mock_manager.load_state = track_load_state
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert
        print(f"Load calls: {load_calls}")
        assert load_calls["credentials"] is True
        assert load_calls["state"] is True
        print("✓ load_credentials() and load_state() were called")
    
    @pytest.mark.asyncio
    async def test_lifespan_set_account_system_flag(self, tmp_path, monkeypatch):
        """
        Test 99: Установка app.state.account_system
        
        What it does: Verifies account_system flag is set in app.state
        Purpose: Ensure routes can check if account system is enabled
        """
        print("\n=== Test 99: Set app.state.account_system flag ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    # Check flag during lifespan
                    assert hasattr(app.state, "account_system")
                    assert app.state.account_system is True
                    print(f"✓ app.state.account_system = {app.state.account_system}")
    
    @pytest.mark.asyncio
    async def test_lifespan_initializes_every_account(self, tmp_path, monkeypatch, startup_pause):
        """
        What it does: Starts with three healthy accounts.
        Purpose: Every account is initialized, not only the first working one,
        with one random pause between consecutive attempts.
        """
        attempts = await _run_startup(
            monkeypatch, tmp_path, ["account1", "account2", "account3"]
        )

        assert attempts == ["account1", "account2", "account3"]
        assert startup_pause.await_count == 2

    @pytest.mark.asyncio
    async def test_lifespan_initializes_from_sticky_index(self, tmp_path, monkeypatch):
        """
        What it does: Starts with the sticky index pointing at the second account.
        Purpose: The current account is initialized first, then the rest in order.
        """
        attempts = await _run_startup(
            monkeypatch, tmp_path, ["account1", "account2", "account3"], start_index=1
        )

        assert attempts == ["account2", "account3", "account1"]

    @pytest.mark.asyncio
    async def test_lifespan_continues_past_failed_account(self, tmp_path, monkeypatch, startup_pause):
        """
        What it does: The middle account fails to initialize.
        Purpose: Startup still tries the remaining accounts and succeeds.
        """
        attempts = await _run_startup(
            monkeypatch, tmp_path, ["account1", "account2", "account3"], failing={"account2"}
        )

        assert attempts == ["account1", "account2", "account3"]
        assert startup_pause.await_count == 2

    @pytest.mark.asyncio
    async def test_lifespan_single_account_has_no_pause(self, tmp_path, monkeypatch, startup_pause):
        """
        What it does: Starts with one account.
        Purpose: No pause is added when there is nothing to space out.
        """
        attempts = await _run_startup(monkeypatch, tmp_path, ["account1"])

        assert attempts == ["account1"]
        startup_pause.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_startup_init_pause_is_random_within_range(self, startup_pause):
        """
        What it does: Calls the real startup pause many times with sleep patched.
        Purpose: Each pause lies in 8-16 s and the pauses are not all equal.
        """
        sleep = AsyncMock()
        with patch("main.asyncio.sleep", sleep):
            for _ in range(50):
                await startup_pause.original()

        delays = [c.args[0] for c in sleep.await_args_list]
        assert len(delays) == 50
        assert all(8 <= d <= 16 for d in delays)
        assert len(set(delays)) > 1
    
    @pytest.mark.asyncio
    async def test_lifespan_full_circle_initialization(self, tmp_path, monkeypatch):
        """
        Test 101: Попытка инициализации всех аккаунтов по кругу
        
        What it does: Verifies full circle attempt if first accounts fail
        Purpose: Ensure all accounts are tried before giving up
        """
        print("\n=== Test 101: Full circle initialization attempt ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        initialized_attempts = []
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {
            "account1": MagicMock(),
            "account2": MagicMock(),
            "account3": MagicMock()
        }
        mock_manager._current_account_index = 0
        
        async def track_initialize(account_id):
            initialized_attempts.append(account_id)
            # First two fail, third succeeds
            if account_id == "account3":
                return True
            return False
        
        mock_manager._initialize_account = track_initialize
        mock_manager._save_state = AsyncMock()
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert: all three accounts were tried
        print(f"Initialization attempts: {initialized_attempts}")
        assert initialized_attempts == ["account1", "account2", "account3"]
        print("✓ Full circle initialization was attempted")
    
    @pytest.mark.asyncio
    async def test_lifespan_exit_if_no_accounts(self, tmp_path, monkeypatch):
        """
        Test 102: RuntimeError если нет аккаунтов в credentials.json
        
        What it does: Verifies application raises RuntimeError if no accounts configured
        Purpose: Prevent startup with empty configuration
        """
        print("\n=== Test 102: RuntimeError if no accounts configured ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {}  # Empty accounts dict
        mock_manager._current_account_index = 0
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                # Assert: RuntimeError is raised
                with pytest.raises(RuntimeError, match="No accounts configured"):
                    async with lifespan(app):
                        pass
                
                print("✓ RuntimeError was raised for empty accounts")
    
    @pytest.mark.asyncio
    async def test_lifespan_exit_if_all_failed(self, tmp_path, monkeypatch):
        """
        Test 103: RuntimeError если все аккаунты не инициализировались
        
        What it does: Verifies application raises RuntimeError if all accounts fail to initialize
        Purpose: Prevent startup without any working accounts
        """
        print("\n=== Test 103: RuntimeError if all accounts failed ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {
            "account1": MagicMock(),
            "account2": MagicMock()
        }
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=False)  # All fail
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                # Assert: RuntimeError is raised
                with pytest.raises(RuntimeError, match="Failed to initialize any account"):
                    async with lifespan(app):
                        pass
                
                print("✓ RuntimeError was raised when all accounts failed")
    
    @pytest.mark.asyncio
    async def test_lifespan_save_initial_state(self, tmp_path, monkeypatch):
        """
        Test 104: Сохранение начального state.json
        
        What it does: Verifies initial state is saved after first account initialization
        Purpose: Ensure state persistence starts immediately
        """
        print("\n=== Test 104: Save initial state ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        save_state_called = False
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        
        async def track_save_state():
            nonlocal save_state_called
            save_state_called = True
        
        mock_manager._save_state = track_save_state
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert
        print(f"_save_state called: {save_state_called}")
        assert save_state_called is True
        print("✓ Initial state was saved")
    
    @pytest.mark.asyncio
    async def test_lifespan_start_background_task(self, tmp_path, monkeypatch):
        """
        Test 105: Запуск save_state_periodically()
        
        What it does: Verifies background task is started for periodic state saving
        Purpose: Ensure state is saved periodically during runtime
        """
        print("\n=== Test 105: Start background task ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        periodic_task_started = False
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        
        async def track_periodic_save():
            nonlocal periodic_task_started
            periodic_task_started = True
            await asyncio.sleep(1000)  # Long sleep to keep task alive
        
        mock_manager.save_state_periodically = track_periodic_save
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    # Give task time to start
                    await asyncio.sleep(0.1)
                    assert periodic_task_started is True
                    print("✓ Background task was started")
    
    @pytest.mark.asyncio
    async def test_lifespan_shutdown_cancel_task(self, tmp_path, monkeypatch):
        """
        Test 106: Отмена background task при shutdown
        
        What it does: Verifies background task is cancelled during shutdown
        Purpose: Ensure clean shutdown without hanging tasks
        """
        print("\n=== Test 106: Cancel background task on shutdown ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        task_cancelled = False
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        mock_manager._save_state = AsyncMock()
        
        async def periodic_save_with_cancel_check():
            try:
                await asyncio.sleep(1000)
            except asyncio.CancelledError:
                nonlocal task_cancelled
                task_cancelled = True
                raise
        
        mock_manager.save_state_periodically = periodic_save_with_cancel_check
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    await asyncio.sleep(0.1)
                
                # After context exit, task should be cancelled
                await asyncio.sleep(0.1)
        
        # Assert
        print(f"Task cancelled: {task_cancelled}")
        assert task_cancelled is True
        print("✓ Background task was cancelled on shutdown")
    
    @pytest.mark.asyncio
    async def test_lifespan_shutdown_final_save(self, tmp_path, monkeypatch):
        """
        Test 107: Финальное сохранение state.json при shutdown
        
        What it does: Verifies final state save happens during shutdown
        Purpose: Ensure no state is lost on graceful shutdown
        """
        print("\n=== Test 107: Final save on shutdown ===")
        
        # Arrange: Patch constants
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", True)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        
        creds_file = tmp_path / "credentials.json"
        state_file = tmp_path / "state.json"
        
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(creds_file))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(state_file))
        
        save_calls = []
        
        mock_manager = AsyncMock()
        mock_manager._accounts = {"test": MagicMock()}
        mock_manager._current_account_index = 0
        mock_manager._initialize_account = AsyncMock(return_value=True)
        
        async def track_save_state():
            save_calls.append("save")
        
        mock_manager._save_state = track_save_state
        mock_manager.save_state_periodically = AsyncMock()
        
        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value = mock_client
                
                from main import lifespan, app
                
                async with lifespan(app):
                    pass
        
        # Assert: at least 2 saves (initial + final)
        print(f"Save calls: {len(save_calls)}")
        assert len(save_calls) >= 2
        print("✓ Final state save was performed on shutdown")


# =============================================================================
# Test Class: Generation path override startup log
# =============================================================================

class TestLifespanGenerationPathLog:
    """
    Tests for the startup INFO line describing a non-default generation path.

    What it does: Runs the real lifespan through TestClient with the description
    helper patched.
    Purpose: An overridden KIRO_GENERATE_ASSISTANT_RESPONSE_PATH changes where
    every generation request goes, so it must be visible in startup logs.
    """

    @staticmethod
    def _startup_logs(clean_app, message):
        """Run lifespan startup/shutdown and collect INFO+ log messages.

        Args:
            clean_app: FastAPI application fixture.
            message: Value returned by the patched description helper.

        Returns:
            List of logged message strings.
        """
        from fastapi.testclient import TestClient
        from loguru import logger

        captured = []
        sink_id = logger.add(lambda m: captured.append(m.record["message"]), level="INFO")
        try:
            with patch(
                "main.describe_generate_assistant_response_path_override",
                return_value=message,
            ):
                with TestClient(clean_app):
                    pass
        finally:
            logger.remove(sink_id)
        return captured

    def test_override_is_logged_at_startup(self, clean_app):
        """What it does: a non-default path produces exactly one INFO line."""
        message = "Generation request path overridden: test"

        logs = self._startup_logs(clean_app, message)

        assert logs.count(message) == 1

    def test_default_path_logs_nothing(self, clean_app):
        """What it does: the default path adds no override line."""
        logs = self._startup_logs(clean_app, None)

        assert not any("Generation request path overridden" in m for m in logs)


# =============================================================================
# Test Class: Background usage poller
# =============================================================================

def _poller_manager():
    """
    Build a mocked AccountManager for poller lifespan tests.

    Returns:
        AsyncMock manager with one initialized account.
    """
    mock_manager = AsyncMock()
    mock_manager._accounts = {"test": MagicMock()}
    mock_manager._current_account_index = 0
    mock_manager._initialize_account = AsyncMock(return_value=True)
    mock_manager._save_state = AsyncMock()
    mock_manager.save_state_periodically = AsyncMock()
    return mock_manager


def _patch_lifespan_paths(monkeypatch, tmp_path, account_system: bool) -> None:
    """
    Patch main config constants so lifespan runs against tmp_path.

    Args:
        monkeypatch: pytest monkeypatch fixture.
        tmp_path: pytest temporary directory.
        account_system: Value for main.ACCOUNT_SYSTEM.
    """
    monkeypatch.setattr("main.ACCOUNT_SYSTEM", account_system)
    monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
    monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
    monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
    monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(tmp_path / "credentials.json"))
    monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(tmp_path / "state.json"))


class TestLifespanUsagePoller:
    """
    Tests for starting and stopping the background usage poller.
    """

    @pytest.mark.asyncio
    async def test_poller_started_and_cancelled_in_account_system_mode(self, tmp_path, monkeypatch):
        """
        What it does: Runs lifespan with ACCOUNT_SYSTEM=true.
        Purpose: The poller task starts, and shutdown cancels it cleanly before the final save.
        """
        _patch_lifespan_paths(monkeypatch, tmp_path, account_system=True)
        events = []
        mock_manager = _poller_manager()

        async def poller():
            events.append("started")
            try:
                await asyncio.sleep(1000)
            except asyncio.CancelledError:
                events.append("cancelled")
                raise

        async def save_state():
            events.append("save")

        mock_manager.poll_usage_periodically = poller
        mock_manager._save_state = save_state

        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    await asyncio.sleep(0)
                    assert "started" in events

        assert events.count("cancelled") == 1
        assert events.index("cancelled") < len(events) - 1
        assert events[-1] == "save"

    @pytest.mark.asyncio
    async def test_poller_not_started_in_legacy_mode(self, tmp_path, monkeypatch):
        """
        What it does: Runs lifespan with ACCOUNT_SYSTEM=false.
        Purpose: Legacy single-account mode never starts the usage poller.
        """
        _patch_lifespan_paths(monkeypatch, tmp_path, account_system=False)
        monkeypatch.setattr("main.PROFILE_ARN", None)
        monkeypatch.setattr("main.REGION", "us-east-1")
        mock_manager = _poller_manager()
        mock_manager.poll_usage_periodically = MagicMock()

        with patch("main.AccountManager", return_value=mock_manager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    await asyncio.sleep(0)

        mock_manager.poll_usage_periodically.assert_not_called()


# =============================================================================
# Test Class: Platform runtime
# =============================================================================

class _PlatformMockAccountManager:
    """
    Minimal AccountManager stand-in for platform lifespan tests.

    Attributes:
        _accounts: Account id -> account double (one account, "test").
        _current_account_index: Sticky index the lifespan starts from.
        selection_policy: The policy the registry installed, or None.
    """

    def __init__(self, credentials_file: str, state_file: str) -> None:
        """
        Args:
            credentials_file: Ignored (the lifespan passes credentials.json).
            state_file: Ignored (the lifespan passes state.json).
        """
        self._accounts: Dict[str, Any] = {"test": MagicMock()}
        self._current_account_index = 0
        self.selection_policy: Optional[Callable[[Any], bool]] = None

    async def load_credentials(self) -> None:
        """Load nothing; the account is already in place."""

    def account_ids(self) -> List[str]:
        """
        Returns:
            The account ids in pool order.
        """
        return list(self._accounts)

    def get_account(self, account_id: str) -> Any:
        """
        Args:
            account_id: Account id.

        Returns:
            The account double, or None.
        """
        return self._accounts.get(account_id)

    def get_credentials_entry(self, account_id: str) -> Dict[str, str]:
        """
        Args:
            account_id: Account id.

        Returns:
            A fictional refresh-token credentials entry.
        """
        return {"type": "refresh_token", "refresh_token": "test-refresh-EXAMPLE"}

    def set_selection_policy(self, policy: Optional[Callable[[Any], bool]]) -> None:
        """
        Args:
            policy: The registry's eligibility check (kept for assertions).
        """
        self.selection_policy = policy

    def set_auth_failure_listener(
        self, listener: Optional[Callable[[str, Optional[str]], None]]
    ) -> None:
        """
        Args:
            listener: Ignored.
        """

    async def load_state(self) -> None:
        """Load no state."""

    async def _initialize_account(self, account_id: str) -> bool:
        """
        Args:
            account_id: Account id.

        Returns:
            True (every account initializes).
        """
        return True

    async def _save_state(self) -> None:
        """Save nothing."""

    async def save_state_periodically(self) -> None:
        """Wait until the lifespan cancels this task."""
        await asyncio.sleep(1000)

    async def poll_usage_periodically(self, *, min_accounts: int = 2) -> None:
        """
        Args:
            min_accounts: Ignored.
        """


class TestLifespanPlatform:
    """
    Tests for the platform runtime in lifespan().

    What it does: Verifies validation, activation and shutdown of the runtime
    Purpose: Platform on starts the runtime; platform off leaves no trace
    """

    @staticmethod
    def _patch(monkeypatch, tmp_path, *, platform: bool, account_system: bool) -> Path:
        import kiro.config

        data_dir = tmp_path / "platform"
        monkeypatch.setattr("main.PLATFORM_ENABLED", platform)
        monkeypatch.setattr("main.ACCOUNT_SYSTEM", account_system)
        monkeypatch.setattr("main.REFRESH_TOKEN", "test_token")
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        monkeypatch.setattr("main.ACCOUNTS_CONFIG_FILE", str(tmp_path / "credentials.json"))
        monkeypatch.setattr("main.ACCOUNTS_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.setattr(kiro.config, "PLATFORM_DATA_DIR", str(data_dir))
        monkeypatch.setattr(kiro.config, "PLATFORM_ADMIN_SECRET", "test-admin-secret-0123456789")
        monkeypatch.setattr(kiro.config, "PROXY_API_KEY", "test_proxy_key_12345")
        return data_dir

    @pytest.mark.asyncio
    async def test_platform_requires_account_system(self, tmp_path, monkeypatch):
        """
        What it does: Starts with the platform on and the account system off.
        Purpose: Startup fails with a clear message.
        """
        from loguru import logger

        self._patch(monkeypatch, tmp_path, platform=True, account_system=False)
        messages = []
        sink_id = logger.add(lambda m: messages.append(str(m)), level="ERROR")
        try:
            with patch("main.AccountManager", _PlatformMockAccountManager):
                with patch("main.httpx.AsyncClient") as mock_client_class:
                    mock_client_class.return_value = AsyncMock()
                    from main import lifespan, app

                    with pytest.raises(RuntimeError, match="Platform configuration is invalid"):
                        async with lifespan(app):
                            pass
        finally:
            logger.remove(sink_id)
        assert any("requires ACCOUNT_SYSTEM=true" in m for m in messages)

    @pytest.mark.asyncio
    async def test_platform_runtime_active_during_lifespan(self, tmp_path, monkeypatch):
        """
        What it does: Runs a lifespan with the platform on.
        Purpose: The runtime is active inside, PROXY_API_KEY resolves to an admin, and
        the runtime is cleared after exit.
        """
        from kiro.platform.active import get_active_runtime, set_active_runtime

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        with patch("main.AccountManager", _PlatformMockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                try:
                    async with lifespan(app):
                        runtime = get_active_runtime()
                        assert runtime is not None
                        resolved = runtime.members.resolve("test_proxy_key_12345")
                        assert resolved is not None and resolved.member.role == "admin"
                        assert [r.pool_id for r in runtime.registry.list_records()] == ["test"]
                        assert (
                            app.state.account_manager.selection_policy
                            == runtime.registry.is_eligible
                        )
                    assert get_active_runtime() is None
                finally:
                    # A failed assertion inside the lifespan skips its shutdown, so
                    # clear and close whatever runtime is still active
                    leaked = get_active_runtime()
                    if leaked is not None:
                        set_active_runtime(None)
                        await leaked.close()

    @pytest.mark.asyncio
    async def test_platform_off_creates_no_runtime_and_no_data_dir(self, tmp_path, monkeypatch):
        """
        What it does: Runs a lifespan with the platform off.
        Purpose: No runtime and no platform data directory (sandbox or patched).
        """
        import kiro.config
        from kiro.platform.active import get_active_runtime

        sandbox_dir = Path(kiro.config.PLATFORM_DATA_DIR)
        data_dir = self._patch(monkeypatch, tmp_path, platform=False, account_system=True)
        with patch("main.AccountManager", _PlatformMockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    assert get_active_runtime() is None
        assert not data_dir.exists()
        assert not sandbox_dir.exists()

    @staticmethod
    def _capture(level: str = "WARNING"):
        """Capture loguru messages at ``level`` or above."""
        from loguru import logger

        messages = []
        sink_id = logger.add(lambda m: messages.append(str(m)), level=level)
        return messages, sink_id

    def test_validate_configuration_allows_no_credentials_with_platform(self, tmp_path, monkeypatch):
        """
        What it does: validate_configuration() with no credentials.json and no .env source.
        Purpose: With the platform on, a WARNING says to add an account on the Accounts
        page; with it off, the configuration error still raises.
        """
        import kiro.config
        import main
        from loguru import logger

        monkeypatch.setattr(kiro.config, "ACCOUNTS_CONFIG_FILE", str(tmp_path / "credentials.json"))
        monkeypatch.setattr("main.REFRESH_TOKEN", None)
        monkeypatch.setattr("main.KIRO_CREDS_FILE", None)
        monkeypatch.setattr("main.KIRO_CLI_DB_FILE", None)
        monkeypatch.setattr("main.PLATFORM_ENABLED", True)
        messages, sink_id = self._capture()
        try:
            main.validate_configuration()
        finally:
            logger.remove(sink_id)
        assert any(
            "WARNING" in m and "no Kiro account configured yet; add one on the Accounts page" in m
            for m in messages
        )
        assert not any("ERROR" in m for m in messages)

        monkeypatch.setattr("main.PLATFORM_ENABLED", False)
        with pytest.raises(RuntimeError, match="Configuration validation failed"):
            main.validate_configuration()

    @pytest.mark.asyncio
    async def test_attach_pool_runs_between_credentials_and_state(self, tmp_path, monkeypatch):
        """
        What it does: Records the startup call order with the platform on.
        Purpose: The registry decides the pool (attach_pool) after credentials load
        and before state.json is applied and accounts are initialized.
        """
        from kiro.platform.runtime import PlatformRuntime

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        calls = []

        class Recording(_PlatformMockAccountManager):
            async def load_credentials(self):
                calls.append("load_credentials")

            async def load_state(self):
                calls.append("load_state")

            async def _initialize_account(self, account_id):
                calls.append("initialize")
                return True

        async def attach(runtime, manager):
            calls.append("attach_pool")

        monkeypatch.setattr(PlatformRuntime, "attach_pool", attach)
        with patch("main.AccountManager", Recording):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    pass
        assert calls == ["load_credentials", "attach_pool", "load_state", "initialize"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["empty_pool", "no_account_initialized"])
    async def test_platform_allows_empty_pool(self, tmp_path, monkeypatch, case):
        """
        What it does: Starts with the platform on and no usable account.
        Purpose: Decision 9: startup logs a WARNING instead of failing, so the
        admin can add the first account on the Accounts page.
        """
        from loguru import logger

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)

        class NoAccounts(_PlatformMockAccountManager):
            def __init__(self, credentials_file, state_file):
                super().__init__(credentials_file, state_file)
                if case == "empty_pool":
                    self._accounts = {}

            async def _initialize_account(self, account_id):
                return False

        messages, sink_id = self._capture()
        try:
            with patch("main.AccountManager", NoAccounts):
                with patch("main.httpx.AsyncClient") as mock_client_class:
                    mock_client_class.return_value = AsyncMock()
                    from main import lifespan, app

                    async with lifespan(app):
                        pass
        finally:
            logger.remove(sink_id)
        expected = (
            "No Kiro accounts in the pool yet" if case == "empty_pool"
            else "No Kiro account could be initialized at startup"
        )
        assert any("WARNING" in m and expected in m for m in messages)
        assert not any("ERROR" in m for m in messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["load_state", "start_platform"])
    async def test_startup_failure_closes_platform_and_http_client(self, tmp_path, monkeypatch, failure):
        """
        What it does: Startup raises after (or inside) start_platform.
        Purpose: The runtime is deactivated, its store closed, the shared HTTP
        client closed, and the original exception propagates.
        """
        import main
        from kiro.platform.active import get_active_runtime

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        started = []
        real_start = main.start_platform

        async def start(settings, **kwargs):
            if failure == "start_platform":
                raise RuntimeError("forced start_platform failure")
            runtime = await real_start(settings, **kwargs)
            started.append(runtime)
            return runtime

        class FailingState(_PlatformMockAccountManager):
            async def load_state(self):
                raise RuntimeError("forced load_state failure")

        monkeypatch.setattr(main, "start_platform", start)
        http_client = AsyncMock()
        with patch("main.AccountManager", FailingState):
            with patch("main.httpx.AsyncClient", return_value=http_client):
                with pytest.raises(RuntimeError, match=f"forced {failure} failure"):
                    async with main.lifespan(main.app):
                        pass

        assert get_active_runtime() is None
        http_client.aclose.assert_awaited_once()
        if failure == "load_state":
            assert len(started) == 1
            assert started[0].store._executor is None  # store closed

    @pytest.mark.asyncio
    async def test_platform_off_still_requires_an_account(self, tmp_path, monkeypatch):
        """What it does: platform off, empty pool: startup still fails and closes the HTTP client."""
        self._patch(monkeypatch, tmp_path, platform=False, account_system=True)

        class NoAccounts(_PlatformMockAccountManager):
            def __init__(self, credentials_file, state_file):
                super().__init__(credentials_file, state_file)
                self._accounts = {}

        http_client = AsyncMock()
        with patch("main.AccountManager", NoAccounts):
            with patch("main.httpx.AsyncClient", return_value=http_client):
                from main import lifespan, app

                with pytest.raises(RuntimeError, match="No accounts configured"):
                    async with lifespan(app):
                        pass
        http_client.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("platform", [True, False], ids=["platform-on", "platform-off"])
    async def test_usage_poller_min_accounts(self, tmp_path, monkeypatch, platform):
        """
        What it does: Ruling R16 (amended): records how lifespan starts the usage poller.
        Purpose: With the platform on, the poller runs for any pool size, even an
        empty one (min_accounts=0); with it off, the call is unchanged (no arguments).
        """
        self._patch(monkeypatch, tmp_path, platform=platform, account_system=True)
        calls = []

        class Recording(_PlatformMockAccountManager):
            def poll_usage_periodically(self, **kwargs):
                calls.append(kwargs)
                return asyncio.sleep(0)

        with patch("main.AccountManager", Recording):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    pass

        assert calls == ([{"min_accounts": 0}] if platform else [{}])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("platform", [True, False], ids=["platform-on", "platform-off"])
    async def test_startup_refreshes_usage_of_overage_disallowed_accounts(
        self, tmp_path, monkeypatch, startup_pause, platform
    ):
        """
        What it does: Ruling R39: three accounts, "a" with overage disallowed, "b" allowed,
        "c" disallowed but failing initialization.
        Purpose: With the platform on, after every account is initialized and before
        serving, usage is refreshed once for "a" only (usage_query_failed is not persisted,
        so a stale "off" snapshot must not decide eligibility after a restart). With the
        platform off, no usage query runs at startup.
        """
        from dataclasses import replace

        from kiro.platform.runtime import PlatformRuntime

        self._patch(monkeypatch, tmp_path, platform=platform, account_system=True)
        calls = []
        real_attach = PlatformRuntime.attach_pool

        async def attach(runtime, manager):
            await real_attach(runtime, manager)
            for record in runtime.registry.list_records():
                if record.pool_id in ("a", "c"):
                    runtime.registry._remember(replace(record, overage_allowed=False))

        class Recording(_PlatformMockAccountManager):
            def __init__(self, credentials_file, state_file):
                super().__init__(credentials_file, state_file)
                self._accounts = {name: MagicMock() for name in ("a", "b", "c")}

            def get_credentials_entry(self, account_id):
                return {"type": "refresh_token", "refresh_token": f"test-refresh-{account_id}-EXAMPLE"}

            async def _initialize_account(self, account_id):
                calls.append(f"initialize:{account_id}")
                if account_id == "c":
                    self._accounts[account_id].auth_manager = None
                    return False
                return True

            async def refresh_usage(self, account_id):
                calls.append(f"refresh:{account_id}")
                return None

        monkeypatch.setattr(PlatformRuntime, "attach_pool", attach)
        with patch("main.AccountManager", Recording):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    calls.append("serving")

        initialized = ["initialize:a", "initialize:b", "initialize:c"]
        if platform:
            assert calls == initialized + ["refresh:a", "serving"]
        else:
            assert calls == initialized + ["serving"]

    @pytest.mark.asyncio
    async def test_maintenance_started_and_stopped(self, tmp_path, monkeypatch):
        """
        What it does: Records the maintenance and shutdown calls of a platform lifespan.
        Purpose: Maintenance starts after the pool is attached (before accounts are
        initialized) and stops before the runtime is closed.
        """
        from kiro.platform.runtime import PlatformRuntime

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        calls = []
        real_attach = PlatformRuntime.attach_pool
        real_close = PlatformRuntime.close

        async def attach(runtime, manager):
            await real_attach(runtime, manager)
            calls.append("attach_pool")

        def start(runtime):
            calls.append("start_maintenance")

        async def stop(runtime):
            calls.append("stop_maintenance")

        async def close(runtime):
            calls.append("close")
            await real_close(runtime)

        class Recording(_PlatformMockAccountManager):
            async def _initialize_account(self, account_id):
                calls.append("initialize")
                return True

        monkeypatch.setattr(PlatformRuntime, "attach_pool", attach)
        monkeypatch.setattr(PlatformRuntime, "start_maintenance", start)
        monkeypatch.setattr(PlatformRuntime, "stop_maintenance", stop)
        monkeypatch.setattr(PlatformRuntime, "close", close)
        with patch("main.AccountManager", Recording):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    calls.append("serving")

        # close() stops maintenance again itself (idempotent), hence the last entry
        assert calls == [
            "attach_pool", "start_maintenance", "initialize", "serving",
            "stop_maintenance", "close", "stop_maintenance",
        ]

    @pytest.mark.asyncio
    async def test_startup_sweep_runs_after_attach_pool_before_initialization(
        self, tmp_path, monkeypatch
    ):
        """
        What it does: Starts the platform with a leftover account directory (32 hex
        characters, no row) under <data_dir>/accounts/, recording the startup order.
        Purpose: The registry's sweep runs once, after attach_pool and before state.json
        is applied and accounts are initialized, and the leftover is gone while serving.
        """
        from kiro.platform.accounts import AccountRegistry
        from kiro.platform.runtime import PlatformRuntime

        data_dir = self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        leftover = data_dir / "accounts" / ("0" * 32)
        leftover.mkdir(parents=True)
        (leftover / "data.sqlite3").write_bytes(b"left by a removal")
        calls = []
        real_attach = PlatformRuntime.attach_pool
        real_sweep = AccountRegistry.sweep_accounts_dir

        async def attach(runtime, manager):
            await real_attach(runtime, manager)
            calls.append("attach_pool")

        async def sweep(registry):
            calls.append("sweep")
            return await real_sweep(registry)

        class Recording(_PlatformMockAccountManager):
            async def load_state(self):
                calls.append("load_state")

            async def _initialize_account(self, account_id):
                calls.append("initialize")
                return True

        monkeypatch.setattr(PlatformRuntime, "attach_pool", attach)
        monkeypatch.setattr(AccountRegistry, "sweep_accounts_dir", sweep)
        with patch("main.AccountManager", Recording):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    assert not leftover.exists()

        assert calls == ["attach_pool", "sweep", "load_state", "initialize"]

    @pytest.mark.asyncio
    async def test_platform_off_runs_no_sweep(self, tmp_path, monkeypatch):
        """
        What it does: Starts with the platform off and an accounts directory under the
        (unused) platform data directory.
        Purpose: Nothing there is swept: the leftover directory is untouched.
        """
        data_dir = self._patch(monkeypatch, tmp_path, platform=False, account_system=True)
        leftover = data_dir / "accounts" / ("0" * 32)
        leftover.mkdir(parents=True)

        with patch("main.AccountManager", _PlatformMockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    pass

        assert leftover.is_dir()

    @pytest.mark.asyncio
    async def test_maintenance_runs_during_a_real_lifespan(self, tmp_path, monkeypatch):
        """
        What it does: Runs a platform lifespan with the real maintenance task.
        Purpose: The first round writes today's snapshot while serving, and the task
        is gone (cancelled) after shutdown.
        """
        from kiro.platform.active import get_active_runtime
        from kiro.platform.runtime import PlatformRuntime

        data_dir = self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        first_round = asyncio.Event()
        real_round = PlatformRuntime.run_maintenance

        async def run_maintenance(runtime):
            await real_round(runtime)
            first_round.set()

        monkeypatch.setattr(PlatformRuntime, "run_maintenance", run_maintenance)
        with patch("main.AccountManager", _PlatformMockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    runtime = get_active_runtime()
                    task = runtime._maintenance_task
                    await asyncio.wait_for(first_round.wait(), timeout=10)

        assert len(list((data_dir / "snapshots").glob("platform-*.db"))) == 1
        assert task is not None and task.done()
        assert runtime._maintenance_task is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("host", "team_mode", "plain_http", "expected"),
        [
            ("127.0.0.1", False, False, False),
            ("0.0.0.0", False, False, True),
            ("127.0.0.1", True, False, True),
            ("127.0.0.1", False, True, True),
        ],
        ids=["loopback", "beyond-loopback", "forced", "same-host-proxy"],
    )
    async def test_runtime_gets_effective_team_mode(
        self, tmp_path, monkeypatch, host, team_mode, plain_http, expected
    ):
        """
        What it does: Starts the platform with different bind hosts, PLATFORM_TEAM_MODE and
        PLATFORM_ALLOW_PLAIN_HTTP, and DEBUG_MODE=all configured.
        Purpose: The runtime's team_mode field and its debug switch get
        team_mode_active(settings, SERVER_HOST): in team mode (including a same-host
        TLS proxy, Ruling R38) debug logging starts off whatever DEBUG_MODE says.
        """
        import kiro.config
        from kiro.platform.active import get_active_runtime

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        monkeypatch.setattr("main.SERVER_HOST", host)
        monkeypatch.setattr(kiro.config, "PLATFORM_TEAM_MODE", team_mode)
        monkeypatch.setattr(kiro.config, "PLATFORM_ALLOW_PLAIN_HTTP", plain_http)
        monkeypatch.setattr(kiro.config, "DEBUG_MODE", "all")
        with patch("main.AccountManager", _PlatformMockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    runtime = get_active_runtime()
                    control = runtime.debug_mode

        assert runtime.team_mode is expected
        assert control.team_mode is expected
        assert control.current() == ("off" if expected else "all")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("host", "team_mode", "configured", "expected"),
        [
            ("127.0.0.1", False, [], set()),
            ("127.0.0.2", False, ["gw.example.com"], {"127.0.0.2", "gw.example.com"}),
            ("0.0.0.0", False, ["GW.example.com:443"], {"gw.example.com"}),
            ("127.0.0.1", True, [], None),
        ],
        ids=["loopback", "loopback-adds-list", "team-mode-list", "team-mode-empty"],
    )
    async def test_runtime_gets_the_host_allow_list(
        self, tmp_path, monkeypatch, host, team_mode, configured, expected
    ):
        """
        What it does: Starts the platform with different bind hosts, team modes and
        PLATFORM_ALLOWED_HOSTS values.
        Purpose: The runtime's allowed_hosts is team_mode.allowed_hosts(settings,
        SERVER_HOST, team mode): loopback names plus a loopback bind address and the
        configured list outside team mode (0.0.0.0 is team mode by itself), the
        configured list plus loopback
        names in team mode, and None (no Host check) in team mode with an empty list.
        """
        import kiro.config
        from kiro.platform.active import get_active_runtime

        self._patch(monkeypatch, tmp_path, platform=True, account_system=True)
        monkeypatch.setattr("main.SERVER_HOST", host)
        monkeypatch.setattr(kiro.config, "PLATFORM_TEAM_MODE", team_mode)
        monkeypatch.setattr(kiro.config, "PLATFORM_ALLOWED_HOSTS", configured)
        with patch("main.AccountManager", _PlatformMockAccountManager):
            with patch("main.httpx.AsyncClient") as mock_client_class:
                mock_client_class.return_value = AsyncMock()
                from main import lifespan, app

                async with lifespan(app):
                    runtime = get_active_runtime()

        loopback = {"localhost", "127.0.0.1", "[::1]"}
        assert runtime.allowed_hosts == (loopback | expected if expected is not None else None)


# =============================================================================
# Test Class: Docs, OpenAPI schema and CORS with the platform on and off
# =============================================================================

# Runs in a clean interpreter: imports main with PLATFORM_ENABLED=true (decided at
# import time) and probes the app without starting its lifespan.
_PLATFORM_ON_PROBE = r"""
import json
from fastapi.testclient import TestClient
import main

client = TestClient(main.app)
health = client.get("/health")
simple = client.get("/health", headers={"Origin": "https://app.example.com"})
preflight = client.options(
    "/v1/messages",
    headers={
        "Origin": "https://app.example.com",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-api-key",
    },
)
print("PROBE=" + json.dumps({
    "docs": client.get("/docs").status_code,
    "redoc": client.get("/redoc").status_code,
    "openapi": client.get("/openapi.json").status_code,
    "health_status": health.status_code,
    "health_keys": sorted(health.json()),
    "simple_headers": {k.lower(): v for k, v in simple.headers.items()},
    "preflight_status": preflight.status_code,
    "preflight_headers": {k.lower(): v for k, v in preflight.headers.items()},
}))
"""


@pytest.fixture(scope="module")
def platform_on_probe(tmp_path_factory):
    """
    Import main with the platform on in a sandboxed subprocess and probe it.

    The environment has no real credentials or config: dotenv is off and every
    platform and account path points into a temp directory.

    Returns:
        The probe results (status codes and response headers).
    """
    import json
    import os
    import subprocess

    sandbox = tmp_path_factory.mktemp("platform-on")
    repo_root = Path(__file__).resolve().parents[2]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(repo_root),
        "PYTHON_DOTENV_DISABLED": "1",
        "PROXY_API_KEY": "test_proxy_key_12345",
        "PLATFORM_ENABLED": "true",
        "PLATFORM_DATA_DIR": str(sandbox / "platform"),
        "ACCOUNTS_CONFIG_FILE": str(sandbox / "credentials.json"),
        "ACCOUNTS_STATE_FILE": str(sandbox / "state.json"),
        "OBSERVABILITY_JSONL_ENABLED": "false",
        "HOME": str(sandbox),
        "USERPROFILE": str(sandbox),
    }
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")

    result = subprocess.run(
        [sys.executable, "-c", _PLATFORM_ON_PROBE], cwd=sandbox, env=env,
        capture_output=True, text=True, timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    (line,) = [l for l in result.stdout.splitlines() if l.startswith("PROBE=")]
    assert not (sandbox / "platform").exists()
    return json.loads(line[len("PROBE="):])


def _openapi(client):
    """
    GET /openapi.json and return the schema.

    FastAPI warns about duplicate operation ids for the GET+HEAD routes (/ and
    /health) when it first builds the schema; that warning is pre-existing and
    unrelated, so it is silenced here only.

    Args:
        client: TestClient of the app.

    Returns:
        The parsed schema.
    """
    import warnings

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Duplicate Operation ID", category=UserWarning)
        response = client.get("/openapi.json")
    assert response.status_code == 200
    return response.json()


class TestLifespanPlatformDocsAndCors:
    """
    What it does: /docs, /redoc, /openapi.json and CORS credentials by platform state
    Purpose: With the platform on the docs are off and browsers cannot send the
    session cookie cross-origin; with it off nothing changes except that platform
    routes stay out of the schema (Ruling R28)
    """

    def test_docs_disabled_when_platform_on(self, platform_on_probe):
        """
        What it does: Probes the docs routes and /health of an app imported with the
        platform on.
        Purpose: /docs, /redoc and /openapi.json are 404; /health is 200 and returns
        only status, timestamp and version.
        """
        probe = platform_on_probe

        assert (probe["docs"], probe["redoc"], probe["openapi"]) == (404, 404, 404)
        assert probe["health_status"] == 200
        assert probe["health_keys"] == ["status", "timestamp", "version"]

    def test_cors_credentials_off_when_platform_on(self, platform_on_probe):
        """
        What it does: A simple request and a preflight with an Origin header, platform on.
        Purpose: Decision 10: no Access-Control-Allow-Credentials on either; any origin
        is still allowed for API clients (header-borne keys are unaffected).
        """
        simple = platform_on_probe["simple_headers"]
        preflight = platform_on_probe["preflight_headers"]

        assert "access-control-allow-credentials" not in simple
        assert simple.get("access-control-allow-origin") == "*"
        assert platform_on_probe["preflight_status"] == 200
        assert "access-control-allow-credentials" not in preflight
        assert preflight.get("access-control-allow-origin") == "*"

    def test_platform_off_keeps_docs_and_cors_credentials(self, test_client):
        """
        What it does: The in-process app (imported with the platform off).
        Purpose: /docs and /openapi.json still work and CORS still allows credentials,
        exactly as before the platform.
        """
        origin = {"Origin": "https://app.example.com"}

        docs = test_client.get("/docs")
        schema = _openapi(test_client)
        simple = test_client.get("/health", headers=origin)

        assert docs.status_code == 200 and "paths" in schema
        assert simple.headers.get("access-control-allow-credentials") == "true"

    def test_platform_routes_not_in_schema_when_platform_off(self, test_client):
        """
        What it does: Ruling R28: reads /openapi.json with the platform off.
        Purpose: No path starts with /api/ (web, admin, member and public platform
        routers are all excluded), while the gateway's own API is still listed.
        """
        paths = list(_openapi(test_client)["paths"])

        assert not [path for path in paths if path.startswith("/api/")]
        assert "/v1/messages" in paths and "/v1/chat/completions" in paths
