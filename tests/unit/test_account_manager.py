# -*- coding: utf-8 -*-

"""
Tests for kiro/account_manager.py - Unified Account System.

Tests the AccountManager class that manages multiple Kiro accounts with:
- Lazy initialization
- Sticky behavior (prefer successful account)
- Circuit breaker with exponential backoff
- TTL-based model cache refresh
- State persistence
"""

import asyncio
import contextlib
import hashlib
import json
import pytest
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from loguru import logger

import kiro.account_manager as account_manager_module

from kiro.account_manager import (
    Account,
    AccountStats,
    ModelAccountList,
    AccountManager,
    QUOTA_BLOCKED,
    QUOTA_EXHAUSTED,
    QUOTA_HEALTHY,
    _format_duration
)
from kiro.usage_limits import UsageLimitsError, UsageSnapshot
from kiro.account_errors import ErrorType
from kiro.auth import KiroAuthManager, AuthType
from kiro.cache import ModelInfoCache
from kiro.model_resolver import ModelResolver


class TestAccountDataclass:
    """
    Tests for Account and AccountStats dataclasses.
    """
    
    def test_account_creation_with_defaults(self):
        """
        Test Account creation with default values.
        
        What it does: Verifies Account dataclass initialization
        Purpose: Ensure default values are set correctly
        """
        print("\n=== Test: Account creation with defaults ===")
        
        # Act
        account = Account(id="/test/path.json")
        
        # Assert
        print(f"Account ID: {account.id}")
        print(f"Auth manager: {account.auth_manager}")
        print(f"Failures: {account.failures}")
        print(f"Last failure time: {account.last_failure_time}")
        
        assert account.id == "/test/path.json"
        assert account.auth_manager is None
        assert account.model_cache is None
        assert account.model_resolver is None
        assert account.failures == 0
        assert account.last_failure_time == 0.0
        assert account.models_cached_at == 0.0
        assert isinstance(account.stats, AccountStats)
    
    def test_account_stats_initialization(self):
        """
        Test AccountStats initialization with zeros.
        
        What it does: Verifies AccountStats default values
        Purpose: Ensure statistics start at zero
        """
        print("\n=== Test: AccountStats initialization ===")
        
        # Act
        stats = AccountStats()
        
        # Assert
        print(f"Total requests: {stats.total_requests}")
        print(f"Successful requests: {stats.successful_requests}")
        print(f"Failed requests: {stats.failed_requests}")
        
        assert stats.total_requests == 0
        assert stats.successful_requests == 0
        assert stats.failed_requests == 0


class TestAccountManagerLoadCredentials:
    """
    Tests for AccountManager.load_credentials() method.
    """
    
    @pytest.mark.asyncio
    async def test_load_credentials_json_type(self, tmp_path):
        """
        Test loading credentials with type=json.
        
        What it does: Loads single JSON credential file
        Purpose: Verify JSON type credential loading
        """
        print("\n=== Test: load_credentials with type=json ===")
        
        # Arrange
        creds_file = tmp_path / "credentials.json"
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        credentials = [
            {
                "type": "json",
                "path": str(test_json),
                "enabled": True
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        print(f"Account IDs: {list(manager._accounts.keys())}")
        
        assert len(manager._accounts) == 1
        assert str(test_json.resolve()) in manager._accounts
    
    @pytest.mark.asyncio
    async def test_load_credentials_sqlite_type(self, tmp_path, temp_sqlite_db):
        """
        Test loading credentials with type=sqlite.
        
        What it does: Loads SQLite database credential
        Purpose: Verify SQLite type credential loading
        """
        print("\n=== Test: load_credentials with type=sqlite ===")
        
        # Arrange
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "sqlite",
                "path": temp_sqlite_db,
                "enabled": True
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 1
        assert str(Path(temp_sqlite_db).resolve()) in manager._accounts
    
    @pytest.mark.asyncio
    async def test_load_credentials_refresh_token_type(self, tmp_path):
        """
        Test loading credentials with type=refresh_token.
        
        What it does: Loads refresh token credential
        Purpose: Verify refresh_token type credential loading
        """
        print("\n=== Test: load_credentials with type=refresh_token ===")
        
        # Arrange
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "refresh_token",
                "refresh_token": "test_refresh_token_abc123",
                "profile_arn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
                "region": "us-east-1",
                "enabled": True
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        # Create state file to avoid errors
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({"current_account_index": 0, "model_to_accounts": {}, "accounts": {}}))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(state_file)
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        print(f"Account IDs: {list(manager._accounts.keys())}")
        
        assert len(manager._accounts) == 1
        # refresh_token type uses deterministic hash as ID
        account_id = list(manager._accounts.keys())[0]
        assert account_id.startswith("refresh_token_")
    
    @pytest.mark.asyncio
    async def test_load_credentials_folder_scanning(self, tmp_path):
        """
        Test folder scanning for credential files.
        
        What it does: Scans folder and loads all valid credential files
        Purpose: Verify folder scanning functionality
        """
        print("\n=== Test: load_credentials with folder scanning ===")
        
        # Arrange
        folder = tmp_path / "accounts"
        folder.mkdir()
        
        # Create valid files
        file1 = folder / "account1.json"
        file1.write_text(json.dumps({
            "refreshToken": "token1",
            "accessToken": "access1",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        file2 = folder / "account2.json"
        file2.write_text(json.dumps({
            "refreshToken": "token2",
            "accessToken": "access2",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "json",
                "path": str(folder),
                "enabled": True
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 2
    
    @pytest.mark.asyncio
    async def test_load_credentials_skip_invalid_files(self, tmp_path):
        """
        Test that invalid files are skipped with WARNING.
        
        What it does: Loads folder with invalid files
        Purpose: Verify invalid files are skipped gracefully
        """
        print("\n=== Test: load_credentials skips invalid files ===")
        
        # Arrange
        folder = tmp_path / "accounts"
        folder.mkdir()
        
        # Valid file
        valid_file = folder / "valid.json"
        valid_file.write_text(json.dumps({
            "refreshToken": "token",
            "accessToken": "access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        # Invalid JSON
        invalid_file = folder / "invalid.json"
        invalid_file.write_text("not a valid json {{{")
        
        # Non-JSON file
        text_file = folder / "readme.txt"
        text_file.write_text("This is not a credential file")
        
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "json",
                "path": str(folder),
                "enabled": True
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 1  # Only valid file loaded
    
    @pytest.mark.asyncio
    async def test_load_credentials_skip_disabled(self, tmp_path):
        """
        Test that entries with enabled=false are skipped.
        
        What it does: Loads credentials with disabled entry
        Purpose: Verify enabled flag is respected
        """
        print("\n=== Test: load_credentials skips disabled entries ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "token",
            "accessToken": "access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "json",
                "path": str(test_json),
                "enabled": False  # Disabled
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 0
    
    @pytest.mark.asyncio
    async def test_load_credentials_missing_type(self, tmp_path):
        """
        Test that entries without type are skipped.
        
        What it does: Loads credentials with missing type field
        Purpose: Verify type validation
        """
        print("\n=== Test: load_credentials skips entries without type ===")
        
        # Arrange
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "path": "/some/path.json",
                "enabled": True
                # Missing "type" field
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 0
    
    @pytest.mark.asyncio
    async def test_load_credentials_missing_path(self, tmp_path):
        """
        Test that json/sqlite entries without path are skipped.
        
        What it does: Loads credentials with missing path field
        Purpose: Verify path validation for json/sqlite types
        """
        print("\n=== Test: load_credentials skips json/sqlite without path ===")
        
        # Arrange
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "json",
                "enabled": True
                # Missing "path" field
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 0
    
    @pytest.mark.asyncio
    async def test_load_credentials_missing_refresh_token(self, tmp_path):
        """
        Test that refresh_token entries without refresh_token field are skipped.
        
        What it does: Loads credentials with missing refresh_token field
        Purpose: Verify refresh_token validation
        """
        print("\n=== Test: load_credentials skips refresh_token without token ===")
        
        # Arrange
        creds_file = tmp_path / "credentials.json"
        credentials = [
            {
                "type": "refresh_token",
                "profile_arn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
                "enabled": True
                # Missing "refresh_token" field
            }
        ]
        creds_file.write_text(json.dumps(credentials))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 0
    
    @pytest.mark.asyncio
    async def test_load_credentials_file_not_found(self, tmp_path):
        """
        Test handling of non-existent credentials.json.
        
        What it does: Attempts to load non-existent file
        Purpose: Verify graceful handling of missing file
        """
        print("\n=== Test: load_credentials with missing file ===")
        
        # Arrange
        manager = AccountManager(
            credentials_file=str(tmp_path / "nonexistent.json"),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act
        await manager.load_credentials()
        
        # Assert
        print(f"Loaded accounts: {len(manager._accounts)}")
        
        assert len(manager._accounts) == 0


class TestAccountManagerLoadState:
    """
    Tests for AccountManager.load_state() method.
    """
    
    @pytest.mark.asyncio
    async def test_load_state_success(self, tmp_path, sample_state_with_data):
        """
        Test loading existing state.json.
        
        What it does: Loads state from file
        Purpose: Verify state restoration
        """
        print("\n=== Test: load_state success ===")
        
        # Arrange
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(sample_state_with_data))
        
        # Create accounts first
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({"refreshToken": "token"}))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(state_file)
        )
        
        await manager.load_credentials()
        
        # Act
        await manager.load_state()
        
        # Assert
        print(f"Model mappings: {len(manager._model_to_accounts)}")
        print(f"Current account index: {manager._current_account_index}")
        
        assert len(manager._model_to_accounts) > 0
    
    @pytest.mark.asyncio
    async def test_load_state_restore_current_account_index(self, tmp_path):
        """
        Test restoration of global current_account_index.
        
        What it does: Restores sticky index from state
        Purpose: Verify global sticky behavior persistence
        """
        print("\n=== Test: load_state restores current_account_index ===")
        
        # Arrange
        state_data = {
            "current_account_index": 2,
            "model_to_accounts": {},
            "accounts": {}
        }
        
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(state_data))
        
        manager = AccountManager(
            credentials_file=str(tmp_path / "creds.json"),
            state_file=str(state_file)
        )
        
        # Act
        await manager.load_state()
        
        # Assert
        print(f"Current account index: {manager._current_account_index}")
        
        assert manager._current_account_index == 2
    
    @pytest.mark.asyncio
    async def test_load_state_restore_model_to_accounts(self, tmp_path):
        """
        Test restoration of model_to_accounts mapping.
        
        What it does: Restores model mappings from state
        Purpose: Verify model-to-account mapping persistence
        """
        print("\n=== Test: load_state restores model_to_accounts ===")
        
        # Arrange
        state_data = {
            "current_account_index": 0,
            "model_to_accounts": {
                "claude-opus-4.5": {
                    "accounts": ["/test/account1.json", "/test/account2.json"]
                }
            },
            "accounts": {}
        }
        
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(state_data))
        
        manager = AccountManager(
            credentials_file=str(tmp_path / "creds.json"),
            state_file=str(state_file)
        )
        
        # Act
        await manager.load_state()
        
        # Assert
        print(f"Model mappings: {manager._model_to_accounts}")
        
        assert "claude-opus-4.5" in manager._model_to_accounts
        assert len(manager._model_to_accounts["claude-opus-4.5"].accounts) == 2
    
    @pytest.mark.asyncio
    async def test_load_state_restore_account_runtime_state(self, tmp_path):
        """
        Test restoration of account runtime state (failures, stats, etc).
        
        What it does: Restores account state from file
        Purpose: Verify runtime state persistence
        """
        print("\n=== Test: load_state restores account runtime state ===")
        
        # Arrange
        # Create account first to get correct resolved path
        test_json = tmp_path / "account.json"
        test_json.write_text(json.dumps({"refreshToken": "token"}))
        account_id = str(test_json.resolve())
        
        state_data = {
            "current_account_index": 0,
            "model_to_accounts": {},
            "accounts": {
                account_id: {
                    "failures": 3,
                    "last_failure_time": 1704110400.0,
                    "models_cached_at": 1704106800.0,
                    "stats": {
                        "total_requests": 100,
                        "successful_requests": 97,
                        "failed_requests": 3
                    }
                }
            }
        }
        
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(state_data))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(state_file)
        )
        
        await manager.load_credentials()
        
        # Act
        await manager.load_state()
        
        # Assert
        account = manager._accounts[account_id]
        print(f"Account failures: {account.failures}")
        print(f"Account stats: {account.stats}")
        
        assert account.failures == 3
        assert account.last_failure_time == 1704110400.0
        assert account.models_cached_at == 1704106800.0
        assert account.stats.total_requests == 100
    
    @pytest.mark.asyncio
    async def test_load_state_file_not_found(self, tmp_path):
        """
        Test handling of non-existent state.json (empty state).
        
        What it does: Attempts to load non-existent state file
        Purpose: Verify graceful handling with empty state
        """
        print("\n=== Test: load_state with missing file ===")
        
        # Arrange
        manager = AccountManager(
            credentials_file=str(tmp_path / "creds.json"),
            state_file=str(tmp_path / "nonexistent.json")
        )
        
        # Act
        await manager.load_state()
        
        # Assert
        print(f"Model mappings: {len(manager._model_to_accounts)}")
        print(f"Current account index: {manager._current_account_index}")
        
        assert len(manager._model_to_accounts) == 0
        assert manager._current_account_index == 0
    
    @pytest.mark.asyncio
    async def test_load_state_corrupted_json(self, tmp_path):
        """
        Test handling of corrupted state.json.
        
        What it does: Attempts to load invalid JSON
        Purpose: Verify error handling for corrupted state
        """
        print("\n=== Test: load_state with corrupted JSON ===")
        
        # Arrange
        state_file = tmp_path / "state.json"
        state_file.write_text("not a valid json {{{")
        
        manager = AccountManager(
            credentials_file=str(tmp_path / "creds.json"),
            state_file=str(state_file)
        )
        
        # Act
        await manager.load_state()
        
        # Assert - should handle gracefully
        print(f"Model mappings: {len(manager._model_to_accounts)}")
        
        assert len(manager._model_to_accounts) == 0



    @pytest.mark.asyncio
    async def test_load_legacy_state_defaults_healthy(self, tmp_path):
        """
        What it does: Loads a state.json written before quota tracking existed.
        Purpose: Legacy files load with healthy defaults and keep all other state.
        """
        state_data = {
            "current_account_index": 1,
            "accounts": {
                "acc0": {
                    "failures": 2,
                    "last_failure_time": 1700000000.0,
                    "models_cached_at": 1700000100.0,
                    "stats": {"total_requests": 10, "successful_requests": 8, "failed_requests": 2},
                }
            },
            "model_to_accounts": {"claude-sonnet-4.5": {"accounts": ["acc0"]}},
        }
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps(state_data))
        manager = AccountManager(credentials_file=str(tmp_path / "c.json"), state_file=str(state_file))
        manager._accounts["acc0"] = Account(id="acc0")

        await manager.load_state()

        account = manager._accounts["acc0"]
        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0
        assert account.last_probe_at == 0.0
        assert account.usage_snapshot is None
        assert account.probe_in_flight is False
        assert account.failures == 2
        assert account.stats.total_requests == 10
        assert manager._model_to_accounts["claude-sonnet-4.5"].accounts == ["acc0"]

    @pytest.mark.asyncio
    async def test_quota_fields_round_trip(self, tmp_path):
        """
        What it does: Saves quota fields and loads them into a fresh manager.
        Purpose: Quota state survives restarts; probe_in_flight does not persist.
        """
        state_file = tmp_path / "state.json"
        snap = UsageSnapshot(
            current_usage=700.0, usage_limit=700.0, overage_cap=0.0,
            overage_enabled=False, next_reset_at=1800086400.0,
            user_id_hash="abc123", fetched_at=1800000000.0,
        )
        manager = AccountManager(credentials_file=str(tmp_path / "c.json"), state_file=str(state_file))
        manager._accounts["acc0"] = Account(
            id="acc0", quota_state=QUOTA_EXHAUSTED, quota_until=1800086700.0,
            last_probe_at=1799990000.0, usage_snapshot=snap, probe_in_flight=True,
        )
        manager._accounts["acc1"] = Account(id="acc1")
        await manager._save_state()

        saved = json.loads(state_file.read_text())
        assert saved["accounts"]["acc0"]["quota_state"] == QUOTA_EXHAUSTED
        assert saved["accounts"]["acc0"]["usage_snapshot"] == snap.to_dict()
        assert saved["accounts"]["acc1"]["usage_snapshot"] is None
        assert "probe_in_flight" not in saved["accounts"]["acc0"]

        loaded = AccountManager(credentials_file=str(tmp_path / "c.json"), state_file=str(state_file))
        loaded._accounts["acc0"] = Account(id="acc0")
        loaded._accounts["acc1"] = Account(id="acc1")
        await loaded.load_state()

        account = loaded._accounts["acc0"]
        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == 1800086700.0
        assert account.last_probe_at == 1799990000.0
        assert account.usage_snapshot == snap
        assert account.probe_in_flight is False
        assert loaded._accounts["acc1"].quota_state == QUOTA_HEALTHY
        assert loaded._accounts["acc1"].usage_snapshot is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_state", ["throttled", "", 1, None, ["blocked"]])
    async def test_unknown_quota_state_becomes_healthy(self, tmp_path, bad_state):
        """
        What it does: Loads an unknown or non-string quota_state.
        Purpose: Unknown values fall back to healthy instead of failing the load.
        """
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "current_account_index": 0,
            "accounts": {"acc0": {"quota_state": bad_state}},
            "model_to_accounts": {},
        }))
        manager = AccountManager(credentials_file=str(tmp_path / "c.json"), state_file=str(state_file))
        manager._accounts["acc0"] = Account(id="acc0")

        await manager.load_state()

        assert manager._accounts["acc0"].quota_state == QUOTA_HEALTHY

    @pytest.mark.asyncio
    async def test_bad_quota_field_types_keep_other_state(self, tmp_path):
        """
        What it does: Loads wrongly typed quota fields next to valid legacy state.
        Purpose: One bad field must not drop stats, failures or model mappings.
        """
        huge = 10 ** 400  # json parses this as an int too large for float
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "current_account_index": 1,
            "accounts": {
                "acc_huge": {
                    "quota_state": QUOTA_EXHAUSTED,
                    "quota_until": huge,
                    "last_probe_at": huge,
                    "usage_snapshot": {
                        "current": huge, "limit": 700, "overage_cap": 0,
                        "overage_enabled": False, "next_reset_at": huge,
                        "user_id_hash": None, "fetched_at": huge,
                    },
                },
                "acc0": {
                    "failures": 3,
                    "stats": {"total_requests": 7, "successful_requests": 5, "failed_requests": 2},
                    "quota_state": QUOTA_BLOCKED,
                    "quota_until": "tomorrow",
                    "last_probe_at": True,
                    "usage_snapshot": {"current": "x"},
                },
                "acc1": {
                    "quota_state": QUOTA_EXHAUSTED,
                    "quota_until": -5,
                    "last_probe_at": [1],
                    "usage_snapshot": "not-a-dict",
                },
            },
            "model_to_accounts": {"claude-sonnet-4.5": {"accounts": ["acc0", "acc1"]}},
        }))
        manager = AccountManager(credentials_file=str(tmp_path / "c.json"), state_file=str(state_file))
        manager._accounts["acc_huge"] = Account(id="acc_huge")
        manager._accounts["acc0"] = Account(id="acc0")
        manager._accounts["acc1"] = Account(id="acc1")

        await manager.load_state()

        acc_huge = manager._accounts["acc_huge"]
        assert acc_huge.quota_state == QUOTA_EXHAUSTED
        assert acc_huge.quota_until == 0.0
        assert acc_huge.last_probe_at == 0.0
        assert acc_huge.usage_snapshot is None
        assert manager._current_account_index == 1
        acc0 = manager._accounts["acc0"]
        acc1 = manager._accounts["acc1"]
        assert acc0.failures == 3
        assert acc0.stats.total_requests == 7
        assert acc0.quota_state == QUOTA_BLOCKED
        assert acc0.quota_until == 0.0
        assert acc0.last_probe_at == 0.0
        assert acc0.usage_snapshot is None
        assert acc1.quota_state == QUOTA_EXHAUSTED
        assert acc1.quota_until == 0.0
        assert acc1.last_probe_at == 0.0
        assert acc1.usage_snapshot is None
        assert manager._model_to_accounts["claude-sonnet-4.5"].accounts == ["acc0", "acc1"]


class TestAccountManagerInitializeAccount:
    """
    Tests for AccountManager._initialize_account() method.
    """
    
    @pytest.mark.asyncio
    async def test_initialize_account_json_success(self, tmp_path, mock_list_models_response):
        """
        Test successful account initialization with type=json.
        
        What it does: Initializes account with JSON credentials
        Purpose: Verify complete initialization flow
        """
        print("\n=== Test: initialize_account with JSON ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z",
            "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
            "region": "us-east-1"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Mock HTTP client for ListAvailableModels
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            # Act
            success = await manager._initialize_account(account_id)
        
        # Assert
        print(f"Initialization success: {success}")
        assert success is True
        assert manager._accounts[account_id].auth_manager is not None
        assert manager._accounts[account_id].model_cache is not None
        assert manager._accounts[account_id].model_resolver is not None
    
    @pytest.mark.asyncio
    async def test_initialize_account_fetch_models_fallback(self, tmp_path):
        """
        Test fallback to FALLBACK_MODELS when API fails.
        
        What it does: Initializes account when ListAvailableModels fails
        Purpose: Verify fallback mechanism
        """
        print("\n=== Test: initialize_account with fallback models ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Mock HTTP client to fail
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_client.request_with_retry = AsyncMock(side_effect=Exception("Network error"))
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            # Act
            success = await manager._initialize_account(account_id)
        
        # Assert
        print(f"Initialization success: {success}")
        assert success is True  # Should succeed with fallback
        assert manager._accounts[account_id].model_cache is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retired", [False, True])
    async def test_ensure_initialized_rebuilds_a_retired_auth_manager(self, tmp_path, retired):
        """
        What it does: calls _ensure_initialized for an account whose auth manager is live,
        or retired (its credentials file was replaced by a new login).
        Purpose: a live auth manager counts as initialized and is kept; a retired one counts
        as not initialized, so the account is initialized again and gets a new auth manager.
        """
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({"refreshToken": "refresh_EXAMPLE"}))
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([{"type": "json", "path": str(test_json), "enabled": True}]))
        manager = AccountManager(
            credentials_file=str(creds_file), state_file=str(tmp_path / "state.json")
        )
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        old = KiroAuthManager(creds_file=str(test_json))
        if retired:
            old.retire()
        manager._accounts[account_id].auth_manager = old
        new = KiroAuthManager(creds_file=str(test_json))

        async def initialize(account: str) -> bool:
            manager._accounts[account].auth_manager = new
            return True

        with patch.object(manager, "_initialize_account", side_effect=initialize) as init:
            assert await manager._ensure_initialized(account_id) is True

        assert init.await_count == (1 if retired else 0)
        assert manager._accounts[account_id].auth_manager is (new if retired else old)


class TestAccountManagerGetNextAccount:
    """
    Tests for AccountManager.get_next_account() method.
    """
    
    @pytest.mark.asyncio
    async def test_get_next_account_single_bypass_circuit_breaker(self, tmp_path, mock_list_models_response):
        """
        Test that single account bypasses Circuit Breaker.
        
        What it does: Gets account when only one exists
        Purpose: Verify single account always returns (no cooldown)
        """
        print("\n=== Test: get_next_account single account bypasses Circuit Breaker ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Set failures (should be ignored for single account)
        manager._accounts[account_id].failures = 10
        manager._accounts[account_id].last_failure_time = time.time()
        
        # Act
        account = await manager.get_next_account("claude-opus-4.5")
        
        # Assert
        print(f"Got account: {account is not None}")
        assert account is not None  # Single account always returns


class TestAccountManagerReportSuccess:
    """
    Tests for AccountManager.report_success() method.
    """
    
    @pytest.mark.asyncio
    async def test_report_success_reset_failures(self, tmp_path, mock_list_models_response):
        """
        Test that report_success resets failures to 0.
        
        What it does: Reports success after failures
        Purpose: Verify failure counter reset
        """
        print("\n=== Test: report_success resets failures ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Set failures
        manager._accounts[account_id].failures = 5
        
        # Act
        await manager.report_success(account_id, "claude-opus-4.5")
        
        # Assert
        print(f"Failures after success: {manager._accounts[account_id].failures}")
        assert manager._accounts[account_id].failures == 0
    
    @pytest.mark.asyncio
    async def test_report_success_update_stats(self, tmp_path, mock_list_models_response):
        """
        Test that report_success updates statistics.
        
        What it does: Reports success and checks stats
        Purpose: Verify statistics tracking
        """
        print("\n=== Test: report_success updates stats ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Act
        await manager.report_success(account_id, "claude-opus-4.5")
        
        # Assert
        stats = manager._accounts[account_id].stats
        print(f"Stats: total={stats.total_requests}, successful={stats.successful_requests}")
        assert stats.total_requests == 1
        assert stats.successful_requests == 1


class TestAccountManagerReportFailure:
    """
    Tests for AccountManager.report_failure() method.
    """
    
    @pytest.mark.asyncio
    async def test_report_failure_recoverable_increment_failures(self, tmp_path, mock_list_models_response):
        """
        Test that RECOVERABLE errors increment failures.
        
        What it does: Reports RECOVERABLE failure
        Purpose: Verify failure counter increment
        """
        print("\n=== Test: report_failure RECOVERABLE increments failures ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Act
        await manager.report_failure(
            account_id, "claude-opus-4.5",
            ErrorType.RECOVERABLE, 429, None
        )
        
        # Assert
        print(f"Failures: {manager._accounts[account_id].failures}")
        assert manager._accounts[account_id].failures == 1
    
    @pytest.mark.asyncio
    async def test_report_failure_fatal_no_increment(self, tmp_path, mock_list_models_response):
        """
        Test that FATAL errors do NOT increment failures.
        
        What it does: Reports FATAL failure
        Purpose: Verify failures not incremented for request errors
        """
        print("\n=== Test: report_failure FATAL does not increment failures ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Act
        await manager.report_failure(
            account_id, "claude-opus-4.5",
            ErrorType.FATAL, 400, "CONTENT_LENGTH_EXCEEDS_THRESHOLD"
        )
        
        # Assert
        print(f"Failures: {manager._accounts[account_id].failures}")
        assert manager._accounts[account_id].failures == 0  # Not incremented


class TestAccountManagerSaveState:
    """
    Tests for AccountManager._save_state() and save_state_periodically().
    """
    
    @pytest.mark.asyncio
    async def test_save_state_atomic_write(self, tmp_path):
        """
        Test atomic state saving via tmp file.
        
        What it does: Saves state and checks tmp file usage
        Purpose: Verify atomic write pattern
        """
        print("\n=== Test: save_state atomic write ===")
        
        # Arrange
        state_file = tmp_path / "state.json"
        manager = AccountManager(
            credentials_file=str(tmp_path / "creds.json"),
            state_file=str(state_file)
        )
        
        # Act
        await manager._save_state()
        
        # Assert
        print(f"State file exists: {state_file.exists()}")
        assert state_file.exists()
        
        # Verify tmp file was cleaned up
        tmp_file = tmp_path / "state.json.tmp"
        print(f"Tmp file exists: {tmp_file.exists()}")
        assert not tmp_file.exists()


class TestAccountManagerGetFirstAccount:
    """
    Tests for AccountManager.get_first_account() method.
    """
    
    @pytest.mark.asyncio
    async def test_get_first_account_success(self, tmp_path, mock_list_models_response):
        """
        Test getting first initialized account.
        
        What it does: Gets first account for legacy mode
        Purpose: Verify legacy mode support
        """
        print("\n=== Test: get_first_account success ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Act
        account = manager.get_first_account()
        
        # Assert
        print(f"Got account: {account is not None}")
        assert account is not None
        assert account.auth_manager is not None
    
    def test_get_first_account_no_initialized(self, tmp_path):
        """
        Test RuntimeError when no initialized accounts.
        
        What it does: Attempts to get account when none initialized
        Purpose: Verify error handling
        """
        print("\n=== Test: get_first_account with no initialized accounts ===")
        
        # Arrange
        manager = AccountManager(
            credentials_file=str(tmp_path / "creds.json"),
            state_file=str(tmp_path / "state.json")
        )
        
        # Act & Assert
        with pytest.raises(RuntimeError, match="No initialized accounts available"):
            manager.get_first_account()


class TestAccountManagerGetAllAvailableModels:
    """
    Tests for AccountManager.get_all_available_models() method.
    """
    
    @pytest.mark.asyncio
    async def test_get_all_available_models_collect_from_all(self, tmp_path, mock_list_models_response):
        """
        Test collecting unique models from all accounts.
        
        What it does: Gets models from multiple accounts
        Purpose: Verify model aggregation for /v1/models endpoint
        """
        print("\n=== Test: get_all_available_models collects from all ===")
        
        # Arrange
        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z"
        }))
        
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))
        
        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json")
        )
        
        await manager.load_credentials()
        account_id = str(test_json.resolve())
        
        # Initialize account
        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()  # Response is not async
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client
            
            await manager._initialize_account(account_id)
        
        # Act
        models = manager.get_all_available_models()
        
        # Assert
        print(f"Available models: {len(models)}")
        assert len(models) > 0
        assert isinstance(models, list)
        assert all(isinstance(m, str) for m in models)


class TestAccountManagerGetModelMaxInputTokens:
    """
    Tests for AccountManager.get_model_max_input_tokens() method.
    
    This aggregator backs the /v1/models endpoint's context-window advertisement.
    Accounts are injected directly with populated ModelInfoCache instances so the
    aggregation logic is exercised in isolation (no network, no lazy init).
    """
    
    def _make_manager(self, tmp_path) -> AccountManager:
        """Build a bare AccountManager whose _accounts is populated by the test."""
        return AccountManager(
            credentials_file=str(tmp_path / "credentials.json"),
            state_file=str(tmp_path / "state.json"),
        )
    
    @pytest.mark.asyncio
    async def test_returns_limit_for_model_present_single_account(self, tmp_path):
        """
        What it does: Returns the model's real limit from a single account's cache.
        Purpose: Baseline - the advertised window equals Kiro's maxInputTokens.
        """
        print("\n=== Test: single account, model present ===")
        cache = ModelInfoCache()
        await cache.update([
            {"modelId": "claude-opus-4.5", "tokenLimits": {"maxInputTokens": 200000}}
        ])
        manager = self._make_manager(tmp_path)
        manager._accounts = {"acc1": Account(id="acc1", model_cache=cache)}
        
        result = manager.get_model_max_input_tokens("claude-opus-4.5")
        
        print(f"Comparing: Expected 200000, Got {result}")
        assert result == 200000
    
    @pytest.mark.asyncio
    async def test_returns_default_when_model_absent_everywhere(self, tmp_path):
        """
        What it does: Falls back to DEFAULT_MAX_INPUT_TOKENS for an unknown model.
        Purpose: Ensure the endpoint never advertises a null/zero window for a model
                 that no initialized account knows about.
        """
        print("\n=== Test: model absent in all caches -> default ===")
        from kiro.config import DEFAULT_MAX_INPUT_TOKENS
        
        cache = ModelInfoCache()
        await cache.update([
            {"modelId": "claude-opus-4.5", "tokenLimits": {"maxInputTokens": 200000}}
        ])
        manager = self._make_manager(tmp_path)
        manager._accounts = {"acc1": Account(id="acc1", model_cache=cache)}
        
        result = manager.get_model_max_input_tokens("model-that-does-not-exist")
        
        print(f"Comparing: Expected {DEFAULT_MAX_INPUT_TOKENS}, Got {result}")
        assert result == DEFAULT_MAX_INPUT_TOKENS
    
    @pytest.mark.asyncio
    async def test_returns_max_across_accounts(self, tmp_path):
        """
        What it does: Returns the LARGEST limit when accounts disagree for a model.
        Purpose: A model available on a higher-tier account must not be advertised
                 with a smaller window than that account can actually serve.
        """
        print("\n=== Test: multiple accounts -> max limit wins ===")
        cache_small = ModelInfoCache()
        await cache_small.update([
            {"modelId": "claude-opus-4.5", "tokenLimits": {"maxInputTokens": 200000}}
        ])
        cache_large = ModelInfoCache()
        await cache_large.update([
            {"modelId": "claude-opus-4.5", "tokenLimits": {"maxInputTokens": 1000000}}
        ])
        manager = self._make_manager(tmp_path)
        manager._accounts = {
            "acc_small": Account(id="acc_small", model_cache=cache_small),
            "acc_large": Account(id="acc_large", model_cache=cache_large),
        }
        
        result = manager.get_model_max_input_tokens("claude-opus-4.5")
        
        print(f"Comparing: Expected 1000000 (max), Got {result}")
        assert result == 1000000
    
    @pytest.mark.asyncio
    async def test_skips_uninitialized_account_with_none_cache(self, tmp_path):
        """
        What it does: Ignores accounts whose model_cache is None (not yet lazily
                      initialized) and still returns the limit from a ready account.
        Purpose: Lazy init means some accounts have no cache yet - the aggregator
                 must not crash on None and must still find the real limit.
        """
        print("\n=== Test: uninitialized (None cache) account is skipped ===")
        cache = ModelInfoCache()
        await cache.update([
            {"modelId": "claude-haiku-4.5", "tokenLimits": {"maxInputTokens": 100000}}
        ])
        manager = self._make_manager(tmp_path)
        manager._accounts = {
            "uninit": Account(id="uninit", model_cache=None),
            "ready": Account(id="ready", model_cache=cache),
        }
        
        result = manager.get_model_max_input_tokens("claude-haiku-4.5")
        
        print(f"Comparing: Expected 100000, Got {result}")
        assert result == 100000
    
    @pytest.mark.asyncio
    async def test_ignores_cache_that_lacks_the_model(self, tmp_path):
        """
        What it does: A cache that does NOT contain the model is skipped entirely,
                      so its default-floor never inflates the result.
        Purpose: Critical correctness guard - get_max_input_tokens() returns the
                 default for unknown models, so the aggregator must gate on
                 is_valid_model() to avoid reporting a default that is LARGER than
                 the real limit from the account that actually has the model.
        """
        print("\n=== Test: cache lacking the model is gated out ===")
        # Account A genuinely has the model with a SMALL window (below the default).
        cache_has = ModelInfoCache()
        await cache_has.update([
            {"modelId": "tiny-model", "tokenLimits": {"maxInputTokens": 150000}}
        ])
        # Account B does NOT have the model; its get_max_input_tokens would return the
        # 200000 default, which must NOT leak into the result.
        cache_lacks = ModelInfoCache()
        await cache_lacks.update([
            {"modelId": "other-model", "tokenLimits": {"maxInputTokens": 200000}}
        ])
        manager = self._make_manager(tmp_path)
        manager._accounts = {
            "has": Account(id="has", model_cache=cache_has),
            "lacks": Account(id="lacks", model_cache=cache_lacks),
        }
        
        result = manager.get_model_max_input_tokens("tiny-model")
        
        print(f"Comparing: Expected 150000 (default-floor of 'lacks' must be ignored), "
              f"Got {result}")
        assert result == 150000
    
    def test_returns_default_when_no_accounts(self, tmp_path):
        """
        What it does: Returns DEFAULT_MAX_INPUT_TOKENS when there are no accounts.
        Purpose: Defensive - an empty account map must not raise.
        """
        print("\n=== Test: no accounts -> default ===")
        from kiro.config import DEFAULT_MAX_INPUT_TOKENS
        
        manager = self._make_manager(tmp_path)
        manager._accounts = {}
        
        result = manager.get_model_max_input_tokens("claude-opus-4.5")
        
        print(f"Comparing: Expected {DEFAULT_MAX_INPUT_TOKENS}, Got {result}")
        assert result == DEFAULT_MAX_INPUT_TOKENS


class TestFormatDuration:
    """
    Tests for _format_duration() helper function.
    """
    
    def test_format_duration_seconds(self):
        """Test formatting seconds."""
        assert _format_duration(30) == "30s"
        assert _format_duration(59) == "59s"
    
    def test_format_duration_minutes(self):
        """Test formatting minutes."""
        assert _format_duration(60) == "1m"
        assert _format_duration(300) == "5m"
        assert _format_duration(3599) == "59m"
    
    def test_format_duration_hours(self):
        """Test formatting hours."""
        assert _format_duration(3600) == "1h"
        assert _format_duration(7200) == "2h"
        assert _format_duration(86399) == "23h"
    
    def test_format_duration_days(self):
        """Test formatting days."""
        assert _format_duration(86400) == "1d"
        assert _format_duration(172800) == "2d"


class TestAccountManagerModelsHostFetch:
    """
    Tests that account initialization fetches the live model catalog from the
    dedicated AWS models host (q.{region}.amazonaws.com/ListAvailableModels).
    """

    @pytest.mark.asyncio
    async def test_initialize_fetches_from_models_host_with_profile_arn(
        self, tmp_path, mock_list_models_response
    ):
        """
        What it does: Verifies _initialize_account calls ListAvailableModels on the AWS
                      models host and includes origin + profileArn params, then populates
                      the dynamic catalog into the account's resolver.
        Purpose: This is the core fix - the gateway must discover the real, live catalog
                 (Opus 5, Sonnet 5, GPT-5.6, ...) instead of skipping the fetch and using
                 only the static fallback.
        """
        print("\n=== Test: initialize fetches catalog from models_host ===")

        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z",
            "profileArn": "arn:aws:codewhisperer:us-east-1:123456789:profile/test",
            "region": "us-east-1",
        }))

        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))

        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json"),
        )
        await manager.load_credentials()
        account_id = str(test_json.resolve())

        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client

            success = await manager._initialize_account(account_id)

        assert success is True

        # The request must target the AWS models host, not the runtime host.
        await_kwargs = mock_client.request_with_retry.await_args.kwargs
        print(f"request_with_retry kwargs: {await_kwargs}")
        assert await_kwargs["url"] == "https://q.us-east-1.amazonaws.com/ListAvailableModels"
        assert await_kwargs["params"]["origin"] == "AI_EDITOR"
        assert await_kwargs["params"]["profileArn"] == \
            "arn:aws:codewhisperer:us-east-1:123456789:profile/test"

        # The dynamic catalog from the mocked response must be visible via the resolver.
        available = manager._accounts[account_id].model_resolver.get_available_models()
        print(f"Available models after init: {available}")
        assert "claude-opus-4.5" in available
        assert "claude-sonnet-4.5" in available

    @pytest.mark.asyncio
    async def test_initialize_uses_models_host_even_on_runtime_generation(
        self, tmp_path, mock_list_models_response
    ):
        """
        What it does: Confirms the catalog fetch host is the AWS models host regardless of
                      the generation host being runtime.{region}.kiro.dev.
        Purpose: Regression guard for the old behavior that skipped ListAvailableModels
                 whenever the generation host was the runtime host.
        """
        print("\n=== Test: models_host used even though generation host is runtime ===")

        test_json = tmp_path / "test.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "test_access",
            "expiresAt": "2099-01-01T00:00:00.000Z",
            "region": "us-east-1",
        }))

        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([
            {"type": "json", "path": str(test_json), "enabled": True}
        ]))

        manager = AccountManager(
            credentials_file=str(creds_file),
            state_file=str(tmp_path / "state.json"),
        )
        await manager.load_credentials()
        account_id = str(test_json.resolve())

        with patch('kiro.account_manager.KiroHttpClient') as mock_http_class:
            mock_client = AsyncMock()
            mock_response = Mock()
            mock_response.status_code = 200
            mock_response.json.return_value = mock_list_models_response
            mock_client.request_with_retry = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_http_class.return_value = mock_client

            await manager._initialize_account(account_id)

        auth_manager = manager._accounts[account_id].auth_manager
        # Generation host stays on runtime, catalog fetch went to the AWS host.
        assert "runtime." in auth_manager.api_host
        assert mock_client.request_with_retry.await_args.kwargs["url"].startswith(
            "https://q.us-east-1.amazonaws.com"
        )


# ==================================================================================================
# Quota-aware account state
# ==================================================================================================

QUOTA_NOW = 1_800_000_000.0


def _make_quota_manager(tmp_path, count: int = 2) -> AccountManager:
    """
    Build a manager with pre-initialized fake accounts (no network, no init).

    Args:
        tmp_path: pytest temporary directory.
        count: Number of accounts to create.

    Returns:
        AccountManager whose accounts are named "acc0", "acc1", ...
    """
    manager = AccountManager(
        credentials_file=str(tmp_path / "credentials.json"),
        state_file=str(tmp_path / "state.json"),
    )
    for i in range(count):
        account_id = f"acc{i}"
        manager._accounts[account_id] = Account(id=account_id, auth_manager=MagicMock())
    return manager


def _retired_auth_manager() -> KiroAuthManager:
    """
    A real KiroAuthManager on a fictional refresh token, retired as after a new login.

    Returns:
        The retired auth manager.
    """
    auth_manager = KiroAuthManager(refresh_token="refresh-token-EXAMPLE-retired")
    auth_manager.retire()
    return auth_manager


def _snapshot(current: float, limit: float, next_reset_at, fetched_at: float = QUOTA_NOW) -> UsageSnapshot:
    """
    Build a UsageSnapshot with overage disabled.

    Args:
        current: Credits used.
        limit: Credit limit.
        next_reset_at: Reset epoch seconds or None.
        fetched_at: Fetch time.

    Returns:
        UsageSnapshot instance.
    """
    return UsageSnapshot(
        current_usage=current,
        usage_limit=limit,
        overage_cap=0.0,
        overage_enabled=False,
        next_reset_at=next_reset_at,
        user_id_hash="abc123",
        fetched_at=fetched_at,
    )


def _at(now: float):
    """Patch the account manager clock to a fixed time."""
    return patch("kiro.account_manager.time.time", return_value=now)


class TestAccountManagerQuotaState:
    """
    Tests for quota states (healthy / exhausted / blocked) and probe scheduling.
    """

    @pytest.mark.asyncio
    async def test_quota_exhausted_parks_until_reset(self, tmp_path):
        """
        What it does: Applies an exhausted snapshot with a future reset time.
        Purpose: The account is parked until reset + grace and selection moves on.
        """
        manager = _make_quota_manager(tmp_path)
        snap = _snapshot(700.0, 700.0, QUOTA_NOW + 86400)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits", AsyncMock(return_value=snap)
        ):
            await manager.handle_quota_exceeded("acc0")
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        account = manager._accounts["acc0"]
        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 86400 + 300
        assert account.usage_snapshot == snap
        assert account.probe_in_flight is False
        assert chosen.id == "acc1"

        # Still parked one second before the grace window ends
        with _at(QUOTA_NOW + 86400 + 299):
            chosen = await manager.get_next_account("claude-sonnet-4.5")
        assert chosen.id == "acc1"
        assert manager._accounts["acc0"].quota_state == QUOTA_EXHAUSTED

    @pytest.mark.asyncio
    async def test_quota_below_cap_blocks_and_probes_hourly(self, tmp_path):
        """
        What it does: Applies a snapshot below the cap.
        Purpose: Account becomes blocked and is probed once per probe interval.
        """
        manager = _make_quota_manager(tmp_path)
        snap = _snapshot(400.0, 700.0, QUOTA_NOW + 86400)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits", AsyncMock(return_value=snap)
        ):
            await manager.handle_quota_exceeded("acc0")

        account = manager._accounts["acc0"]
        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW

        with _at(QUOTA_NOW + 3599):
            chosen = await manager.get_next_account("claude-sonnet-4.5")
        assert chosen.id == "acc1"
        assert account.probe_in_flight is False

        with _at(QUOTA_NOW + 3600):
            chosen = await manager.get_next_account("claude-sonnet-4.5")
        assert chosen.id == "acc0"
        assert account.probe_in_flight is True
        assert account.last_probe_at == QUOTA_NOW + 3600

    @pytest.mark.asyncio
    async def test_usage_query_failure_blocks_not_exhausts(self, tmp_path):
        """
        What it does: fetch_usage_limits raises UsageLimitsError.
        Purpose: An unconfirmed cap means blocked, never exhausted.
        """
        manager = _make_quota_manager(tmp_path)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits",
            AsyncMock(side_effect=UsageLimitsError("HTTP 500")),
        ):
            await manager.handle_quota_exceeded("acc0")

        account = manager._accounts["acc0"]
        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW
        assert account.quota_until == 0.0
        assert account.usage_snapshot is None

    @pytest.mark.asyncio
    async def test_usage_query_unexpected_error_propagates(self, tmp_path):
        """
        What it does: fetch_usage_limits raises a non-UsageLimitsError.
        Purpose: Only UsageLimitsError is caught; other errors are not swallowed.
        """
        manager = _make_quota_manager(tmp_path)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits",
            AsyncMock(side_effect=RuntimeError("bug")),
        ):
            with pytest.raises(RuntimeError):
                await manager.handle_quota_exceeded("acc0")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reset_offset", [None, -10.0, 0.0])
    async def test_reset_missing_or_past_falls_back_to_blocked(self, tmp_path, reset_offset):
        """
        What it does: Exhausted snapshot whose reset time is missing, past, or now.
        Purpose: Without a future reset the account is blocked, not parked forever.
        """
        manager = _make_quota_manager(tmp_path)
        reset = None if reset_offset is None else QUOTA_NOW + reset_offset
        snap = _snapshot(700.0, 700.0, reset)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits", AsyncMock(return_value=snap)
        ):
            await manager.handle_quota_exceeded("acc0")

        account = manager._accounts["acc0"]
        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW
        assert account.quota_until == 0.0
        assert account.usage_snapshot == snap

    @pytest.mark.asyncio
    async def test_exhausted_after_reset_becomes_probe_candidate(self, tmp_path):
        """
        What it does: Selects after quota_until has passed.
        Purpose: Exhausted accounts turn into probe candidates after the reset.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 10

        with _at(QUOTA_NOW + 5):
            chosen = await manager.get_next_account("claude-sonnet-4.5")
        assert chosen.id == "acc1"
        assert account.quota_state == QUOTA_EXHAUSTED

        with _at(QUOTA_NOW + 11):
            chosen = await manager.get_next_account("claude-sonnet-4.5")
        assert chosen.id == "acc0"
        assert account.quota_state == QUOTA_BLOCKED
        assert account.probe_in_flight is True
        assert account.last_probe_at == QUOTA_NOW + 11

    @pytest.mark.asyncio
    async def test_all_blocked_single_probe_in_flight(self, tmp_path):
        """
        What it does: Two blocked accounts not yet due, three selections, no reports.
        Purpose: Fallback hands out each blocked account once, then returns None.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].quota_state = QUOTA_BLOCKED
        manager._accounts["acc0"].last_probe_at = QUOTA_NOW - 100
        manager._accounts["acc1"].quota_state = QUOTA_BLOCKED
        manager._accounts["acc1"].last_probe_at = QUOTA_NOW - 200

        with _at(QUOTA_NOW):
            first = await manager.get_next_account("claude-sonnet-4.5")
            second = await manager.get_next_account("claude-sonnet-4.5")
            third = await manager.get_next_account("claude-sonnet-4.5")

        # Smallest last_probe_at first
        assert first.id == "acc1"
        assert second.id == "acc0"
        assert third is None
        assert manager._accounts["acc0"].probe_in_flight is True
        assert manager._accounts["acc1"].probe_in_flight is True

    @pytest.mark.asyncio
    async def test_fallback_respects_exclude_accounts(self, tmp_path):
        """
        What it does: Only blocked account is in exclude_accounts.
        Purpose: Fallback never returns an already-tried account.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].quota_state = QUOTA_BLOCKED
        manager._accounts["acc0"].last_probe_at = QUOTA_NOW
        manager._accounts["acc1"].quota_state = QUOTA_EXHAUSTED
        manager._accounts["acc1"].quota_until = QUOTA_NOW + 1000

        with _at(QUOTA_NOW + 1):
            chosen = await manager.get_next_account("claude-sonnet-4.5", exclude_accounts={"acc0"})

        assert chosen is None
        assert manager._accounts["acc0"].probe_in_flight is False

    @pytest.mark.asyncio
    async def test_stale_probe_slot_is_reclaimed_after_interval(self, tmp_path):
        """
        What it does: Marks a probe and never reports success or failure.
        Purpose: A leaked probe slot frees itself after one probe interval, not before.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.last_probe_at = QUOTA_NOW - 3600

        with _at(QUOTA_NOW):
            chosen = await manager.get_next_account("claude-sonnet-4.5", exclude_accounts={"acc1"})
        assert chosen.id == "acc0"
        assert account.probe_in_flight is True

        with _at(QUOTA_NOW + 3599):
            chosen = await manager.get_next_account("claude-sonnet-4.5", exclude_accounts={"acc1"})
        assert chosen is None

        with _at(QUOTA_NOW + 3600):
            chosen = await manager.get_next_account("claude-sonnet-4.5", exclude_accounts={"acc1"})
        assert chosen.id == "acc0"
        assert account.probe_in_flight is True
        assert account.last_probe_at == QUOTA_NOW + 3600

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error_type,status_code,reason,is_quota",
        [
            (ErrorType.FATAL, 400, "VALIDATION", False),
            (ErrorType.RECOVERABLE, 502, None, False),
            (ErrorType.RECOVERABLE, 429, "MONTHLY_REQUEST_COUNT", True),
            (ErrorType.FATAL, 400, "INVALID_MODEL_ID", False),
        ],
    )
    async def test_probe_slot_released_on_any_failure(
        self, tmp_path, error_type, status_code, reason, is_quota
    ):
        """
        What it does: Reports different failure kinds on a probing account.
        Purpose: Every failure releases the probe slot.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.probe_in_flight = True
        account.last_probe_at = QUOTA_NOW

        with _at(QUOTA_NOW + 1):
            await manager.report_failure(
                "acc0", "claude-sonnet-4.5", error_type, status_code, reason,
                is_quota_exceeded=is_quota,
            )

        assert account.probe_in_flight is False

    @pytest.mark.asyncio
    async def test_quota_error_does_not_touch_circuit_breaker(self, tmp_path):
        """
        What it does: Reports a quota failure.
        Purpose: Quota errors update stats only, never failures/last_failure_time.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]

        with _at(QUOTA_NOW):
            await manager.report_failure(
                "acc0", "claude-sonnet-4.5", ErrorType.RECOVERABLE, 429,
                "MONTHLY_REQUEST_COUNT", is_quota_exceeded=True,
            )

        assert account.failures == 0
        assert account.last_failure_time == 0.0
        assert account.stats.total_requests == 1
        assert account.stats.failed_requests == 1

    @pytest.mark.asyncio
    async def test_quota_failure_premarks_blocked_before_usage_query(self, tmp_path):
        """
        What it does: Selects right after report_failure(is_quota_exceeded=True).
        Purpose: Concurrent requests skip the account before handle_quota_exceeded runs.
        """
        manager = _make_quota_manager(tmp_path)

        with _at(QUOTA_NOW):
            await manager.report_failure(
                "acc0", "claude-sonnet-4.5", ErrorType.RECOVERABLE, 429,
                "MONTHLY_REQUEST_COUNT", is_quota_exceeded=True,
            )
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        account = manager._accounts["acc0"]
        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW
        assert chosen.id == "acc1"

    @pytest.mark.asyncio
    async def test_quota_failure_keeps_active_exhausted_state(self, tmp_path):
        """
        What it does: Quota failure on an account already parked as exhausted.
        Purpose: Pre-marking never downgrades an active exhausted park to blocked.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 5000

        with _at(QUOTA_NOW):
            await manager.report_failure(
                "acc0", "claude-sonnet-4.5", ErrorType.RECOVERABLE, 429,
                "MONTHLY_REQUEST_COUNT", is_quota_exceeded=True,
            )

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 5000

    @pytest.mark.asyncio
    async def test_success_restores_healthy(self, tmp_path):
        """
        What it does: Reports success on a probing blocked account.
        Purpose: Success returns the account to healthy and frees the slot.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 100
        account.probe_in_flight = True

        await manager.report_success("acc0", "claude-sonnet-4.5")

        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0
        assert account.probe_in_flight is False
        assert manager.has_quota_limited_accounts() is False

    def test_get_earliest_recovery(self, tmp_path):
        """
        What it does: Computes the earliest recovery over mixed states.
        Purpose: Task 5 needs a retry hint; None when all accounts are healthy.
        """
        manager = _make_quota_manager(tmp_path, count=3)
        assert manager.get_earliest_recovery(QUOTA_NOW) is None
        assert manager.has_quota_limited_accounts() is False

        manager._accounts["acc0"].quota_state = QUOTA_EXHAUSTED
        manager._accounts["acc0"].quota_until = QUOTA_NOW + 900
        manager._accounts["acc1"].quota_state = QUOTA_BLOCKED
        manager._accounts["acc1"].last_probe_at = QUOTA_NOW - 3000  # due at +600

        assert manager.get_earliest_recovery(QUOTA_NOW) == QUOTA_NOW + 600
        assert manager.has_quota_limited_accounts() is True

        manager._accounts["acc1"].last_probe_at = QUOTA_NOW - 2000  # due at +1600
        assert manager.get_earliest_recovery(QUOTA_NOW) == QUOTA_NOW + 900

    def test_get_earliest_recovery_never_before_now(self, tmp_path):
        """
        What it does: Recovery time already in the past.
        Purpose: The result is clamped to now so callers never compute a negative wait.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].quota_state = QUOTA_BLOCKED
        manager._accounts["acc0"].last_probe_at = QUOTA_NOW - 10_000

        assert manager.get_earliest_recovery(QUOTA_NOW) == QUOTA_NOW

    @pytest.mark.asyncio
    async def test_single_account_ignores_quota_state(self, tmp_path):
        """
        What it does: Single exhausted account.
        Purpose: Single-account mode returns the account regardless of quota state.
        """
        manager = _make_quota_manager(tmp_path, count=1)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 86400

        with _at(QUOTA_NOW):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc0"
        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.probe_in_flight is False

    @pytest.mark.asyncio
    async def test_handle_quota_exceeded_unknown_account(self, tmp_path):
        """
        What it does: Unknown account id.
        Purpose: Returns silently without querying usage.
        """
        manager = _make_quota_manager(tmp_path)
        fetch = AsyncMock()

        with patch("kiro.account_manager.fetch_usage_limits", fetch):
            await manager.handle_quota_exceeded("nope")

        fetch.assert_not_awaited()
        assert manager.has_quota_limited_accounts() is False

    @pytest.mark.asyncio
    async def test_handle_quota_exceeded_without_auth_manager_blocks(self, tmp_path):
        """
        What it does: Account has no auth manager.
        Purpose: No usage query is possible, so the account is blocked.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].auth_manager = None
        fetch = AsyncMock()

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", fetch):
            await manager.handle_quota_exceeded("acc0")

        fetch.assert_not_awaited()
        assert manager._accounts["acc0"].quota_state == QUOTA_BLOCKED
        assert manager._accounts["acc0"].last_probe_at == QUOTA_NOW

    @pytest.mark.asyncio
    async def test_handle_quota_exceeded_fetches_outside_lock(self, tmp_path):
        """
        What it does: Checks the lock state while the usage query runs.
        Purpose: The network call must not hold the manager lock.
        """
        manager = _make_quota_manager(tmp_path)
        lock_states = []

        async def fake_fetch(auth_manager):
            lock_states.append(manager._lock.locked())
            return _snapshot(10.0, 700.0, QUOTA_NOW + 100)

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", fake_fetch):
            await manager.handle_quota_exceeded("acc0")

        assert lock_states == [False]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reset_at,expected",
        [
            (QUOTA_NOW * 1000, QUOTA_BLOCKED),           # millisecond timestamp
            (QUOTA_NOW + 46 * 86400, QUOTA_BLOCKED),     # beyond the horizon
            (QUOTA_NOW + 45 * 86400, QUOTA_EXHAUSTED),   # exactly at the horizon
            (QUOTA_NOW + 30 * 86400, QUOTA_EXHAUSTED),
        ],
    )
    async def test_reset_beyond_horizon_falls_back_to_blocked(self, tmp_path, reset_at, expected):
        """
        What it does: Exhausted snapshot with implausibly distant reset times.
        Purpose: A bad reset time (e.g. milliseconds) cannot park an account for decades.
        """
        manager = _make_quota_manager(tmp_path)
        snap = _snapshot(700.0, 700.0, reset_at)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits", AsyncMock(return_value=snap)
        ):
            await manager.handle_quota_exceeded("acc0")

        account = manager._accounts["acc0"]
        assert account.quota_state == expected
        if expected == QUOTA_BLOCKED:
            assert account.quota_until == 0.0
            assert account.last_probe_at == QUOTA_NOW
        else:
            assert account.quota_until == reset_at + 300

    @pytest.mark.asyncio
    async def test_failed_usage_query_keeps_active_park(self, tmp_path):
        """
        What it does: Usage query fails for an account already parked as exhausted.
        Purpose: An unknown result never shortens an active exhausted park.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 5000
        account.last_probe_at = 123.0
        account.probe_in_flight = True

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits",
            AsyncMock(side_effect=UsageLimitsError("HTTP 500")),
        ):
            await manager.handle_quota_exceeded("acc0")

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 5000
        assert account.last_probe_at == 123.0
        assert account.probe_in_flight is False

    @pytest.mark.asyncio
    async def test_failed_usage_query_after_park_expired_blocks(self, tmp_path):
        """
        What it does: Usage query fails for an exhausted account whose park has ended.
        Purpose: Only an active park is kept; an expired one falls back to blocked.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits",
            AsyncMock(side_effect=UsageLimitsError("HTTP 500")),
        ):
            await manager.handle_quota_exceeded("acc0")

        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW

    @pytest.mark.asyncio
    async def test_concurrent_success_during_fetch_keeps_healthy(self, tmp_path):
        """
        What it does: report_success runs while the usage query is in flight.
        Purpose: A stale exhausted result must not re-block a restored account.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.last_probe_at = QUOTA_NOW - 10

        async def fake_fetch(auth_manager):
            await manager.report_success("acc0", "claude-sonnet-4.5")
            return _snapshot(700.0, 700.0, QUOTA_NOW + 86400)

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", fake_fetch):
            await manager.handle_quota_exceeded("acc0")

        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0
        assert account.usage_snapshot is None

    @pytest.mark.asyncio
    async def test_new_probe_during_fetch_keeps_its_slot(self, tmp_path):
        """
        What it does: Another request marks a new probe while the query runs.
        Purpose: The stale call skips its result and does not clear the slot it no longer owns.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.last_probe_at = QUOTA_NOW - 10

        async def fake_fetch(auth_manager):
            async with manager._lock:
                manager._mark_probe(account, QUOTA_NOW - 5)
            return _snapshot(10.0, 700.0, QUOTA_NOW + 86400)

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", fake_fetch):
            await manager.handle_quota_exceeded("acc0")

        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW - 5
        assert account.probe_in_flight is True

    @pytest.mark.asyncio
    async def test_unchanged_state_applies_result(self, tmp_path):
        """
        What it does: Nothing touches the account while the query runs.
        Purpose: The guard still applies a current result (park and release the slot).
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.last_probe_at = QUOTA_NOW - 10
        account.probe_in_flight = True
        snap = _snapshot(700.0, 700.0, QUOTA_NOW + 86400)

        with _at(QUOTA_NOW), patch(
            "kiro.account_manager.fetch_usage_limits", AsyncMock(return_value=snap)
        ):
            await manager.handle_quota_exceeded("acc0")

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 86400 + 300
        assert account.usage_snapshot == snap
        assert account.probe_in_flight is False


# ==================================================================================================
# Lock scope: network I/O runs outside the manager lock
# ==================================================================================================


def _gated_init(manager: AccountManager, started: asyncio.Event, release: asyncio.Event):
    """
    Build an _initialize_account stand-in that blocks until released.

    Args:
        manager: Manager whose accounts the stand-in initializes.
        started: Set when the stand-in starts.
        release: Awaited before the stand-in finishes.

    Returns:
        Async function with the _initialize_account signature.
    """
    async def fake_init(account_id: str) -> bool:
        started.set()
        await release.wait()
        manager._accounts[account_id].auth_manager = MagicMock()
        return True

    return fake_init


class TestAccountManagerLockScope:
    """
    Tests that initialization and model refresh do not hold the manager lock.
    """

    @pytest.mark.asyncio
    async def test_slow_init_does_not_block_other_accounts(self, tmp_path):
        """
        What it does: Account A's init blocks; a second request excludes A.
        Purpose: The second request gets the initialized B without waiting for A.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].auth_manager = None
        started = asyncio.Event()
        release = asyncio.Event()

        with patch.object(manager, "_initialize_account", side_effect=_gated_init(manager, started, release)):
            slow = asyncio.create_task(manager.get_next_account("claude-sonnet-4.5"))
            await asyncio.wait_for(started.wait(), timeout=0.5)
            try:
                other = await asyncio.wait_for(
                    manager.get_next_account("claude-sonnet-4.5", exclude_accounts={"acc0"}),
                    timeout=0.5,
                )
            finally:
                release.set()
                slow_result = await asyncio.wait_for(slow, timeout=0.5)

        assert other.id == "acc1"
        assert slow_result.id == "acc0"

    @pytest.mark.asyncio
    async def test_init_runs_without_manager_lock(self, tmp_path):
        """
        What it does: Records whether the manager lock is held during init.
        Purpose: get_next_account never calls _initialize_account under self._lock.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].auth_manager = None
        lock_held = []

        async def fake_init(account_id: str) -> bool:
            lock_held.append(manager._lock.locked())
            manager._accounts[account_id].auth_manager = MagicMock()
            return True

        with patch.object(manager, "_initialize_account", side_effect=fake_init):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc0"
        assert lock_held == [False]

    @pytest.mark.asyncio
    async def test_single_account_init_runs_without_manager_lock(self, tmp_path):
        """
        What it does: Single-account mode with an uninitialized account.
        Purpose: Single-account init is also outside self._lock.
        """
        manager = _make_quota_manager(tmp_path, count=1)
        manager._accounts["acc0"].auth_manager = None
        lock_held = []

        async def fake_init(account_id: str) -> bool:
            lock_held.append(manager._lock.locked())
            manager._accounts[account_id].auth_manager = MagicMock()
            return True

        with patch.object(manager, "_initialize_account", side_effect=fake_init):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc0"
        assert lock_held == [False]

    @pytest.mark.asyncio
    async def test_model_refresh_runs_without_manager_lock(self, tmp_path):
        """
        What it does: Selects an account whose model cache is past its TTL.
        Purpose: The TTL refresh runs once and outside self._lock.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].models_cached_at = 1.0
        lock_held = []

        async def fake_refresh(account_id: str) -> None:
            lock_held.append(manager._lock.locked())

        with patch.object(manager, "_refresh_account_models", side_effect=fake_refresh):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc0"
        assert lock_held == [False]

    @pytest.mark.asyncio
    async def test_concurrent_requests_initialize_once(self, tmp_path, mock_list_models_response):
        """
        What it does: Two concurrent requests pick the same uninitialized account.
        Purpose: KiroAuthManager is constructed exactly once for that account.
        """
        creds_json = tmp_path / "acc.json"
        creds_json.write_text(json.dumps({"refreshToken": "test_token"}))
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([{"type": "json", "path": str(creds_json), "enabled": True}]))
        manager = AccountManager(credentials_file=str(creds_file), state_file=str(tmp_path / "state.json"))
        await manager.load_credentials()
        account_id = str(creds_json.resolve())
        manager._accounts["other"] = Account(id="other", auth_manager=MagicMock())

        started = asyncio.Event()
        release = asyncio.Event()

        async def gated_token() -> str:
            started.set()
            await release.wait()
            return "access"

        auth_instance = MagicMock()
        auth_instance.get_access_token = AsyncMock(side_effect=gated_token)
        auth_instance.profile_arn = None
        auth_instance.models_host = "https://q.example.invalid"
        response = Mock()
        response.status_code = 200
        response.json.return_value = mock_list_models_response
        http_client = AsyncMock()
        http_client.request_with_retry = AsyncMock(return_value=response)
        http_client.close = AsyncMock()

        with patch("kiro.account_manager.KiroAuthManager", return_value=auth_instance) as auth_class, \
                patch("kiro.account_manager.KiroHttpClient", return_value=http_client):
            first = asyncio.create_task(manager.get_next_account("claude-opus-4.5"))
            second = asyncio.create_task(manager.get_next_account("claude-opus-4.5"))
            await asyncio.wait_for(started.wait(), timeout=0.5)
            for _ in range(5):
                await asyncio.sleep(0)
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first, second), timeout=0.5)

        assert auth_class.call_count == 1
        assert [account.id for account in results] == [account_id, account_id]
        assert manager._accounts[account_id].auth_manager is auth_instance

    @pytest.mark.asyncio
    async def test_init_failure_falls_through_to_next_account(self, tmp_path):
        """
        What it does: The first candidate's init fails.
        Purpose: Its failure count goes up and the next account is returned.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc0"].auth_manager = None
        init = AsyncMock(return_value=False)

        with patch.object(manager, "_initialize_account", init):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc1"
        assert manager._accounts["acc0"].failures == 1
        assert manager._dirty is True
        init.assert_awaited_once_with("acc0")

    @pytest.mark.asyncio
    async def test_all_inits_fail_returns_none_after_one_try_each(self, tmp_path):
        """
        What it does: Every account's init fails.
        Purpose: The selection loop terminates, trying each account once.
        """
        manager = _make_quota_manager(tmp_path, count=3)
        for account in manager._accounts.values():
            account.auth_manager = None
        init = AsyncMock(return_value=False)

        with patch.object(manager, "_initialize_account", init):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen is None
        assert sorted(call.args[0] for call in init.await_args_list) == ["acc0", "acc1", "acc2"]
        assert all(account.failures == 1 for account in manager._accounts.values())

    @pytest.mark.asyncio
    async def test_single_account_init_failure_returns_none(self, tmp_path):
        """
        What it does: The only account fails to initialize.
        Purpose: Single-account mode still returns None without counting a failure.
        """
        manager = _make_quota_manager(tmp_path, count=1)
        manager._accounts["acc0"].auth_manager = None

        with patch.object(manager, "_initialize_account", AsyncMock(return_value=False)):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen is None
        assert manager._accounts["acc0"].failures == 0

    @pytest.mark.asyncio
    async def test_blocked_candidate_init_failure_releases_probe(self, tmp_path):
        """
        What it does: A blocked account due for a probe fails to initialize.
        Purpose: Its probe slot is released and the next account is returned.
        """
        manager = _make_quota_manager(tmp_path)
        blocked = manager._accounts["acc0"]
        blocked.auth_manager = None
        blocked.quota_state = QUOTA_BLOCKED
        blocked.last_probe_at = 0.0

        with _at(QUOTA_NOW), patch.object(manager, "_initialize_account", AsyncMock(return_value=False)):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc1"
        assert blocked.probe_in_flight is False
        assert blocked.failures == 1

    @pytest.mark.asyncio
    async def test_fallback_probe_init_failure_releases_probe(self, tmp_path):
        """
        What it does: Every account is blocked and the longest-waiting one fails init.
        Purpose: The fallback releases that probe slot and probes the next blocked account.
        """
        manager = _make_quota_manager(tmp_path)
        first = manager._accounts["acc0"]
        second = manager._accounts["acc1"]
        first.auth_manager = None
        for account, probed_at in ((first, QUOTA_NOW - 2), (second, QUOTA_NOW - 1)):
            account.quota_state = QUOTA_BLOCKED
            account.last_probe_at = probed_at
        init = AsyncMock(return_value=False)

        with _at(QUOTA_NOW), patch.object(manager, "_initialize_account", init):
            chosen = await manager.get_next_account("claude-sonnet-4.5")

        assert chosen.id == "acc1"
        assert second.probe_in_flight is True
        assert first.probe_in_flight is False
        assert first.failures == 1
        init.assert_awaited_once_with("acc0")


# ==================================================================================================
# Identity de-duplication and background usage poller
# ==================================================================================================

POLL_INTERVAL = 600


@contextlib.contextmanager
def _capture_logs():
    """
    Capture loguru records as (level, message) tuples.

    Yields:
        List that receives (level name, message) for every record at DEBUG or above.
    """
    records = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


def _make_kiro_db(
    path: Path,
    refresh_token=None,
    token_key: str = "kirocli:social:token",
    client_id=None,
    extra_rows=None,
) -> Path:
    """
    Create a kiro-cli style sqlite database with an auth_kv table.

    Args:
        path: Database file path.
        refresh_token: refresh_token stored in the token row, or None for no token row.
        token_key: auth_kv key that holds the token row.
        client_id: client_id stored in a device-registration row, or None for no such row.
        extra_rows: Additional (key, raw value) rows to insert first.

    Returns:
        The database path.
    """
    rows = list(extra_rows or [])
    if refresh_token is not None:
        rows.append(
            (token_key, json.dumps({"access_token": "access", "refresh_token": refresh_token}))
        )
    if client_id is not None:
        rows.append(
            (
                "kirocli:odic:device-registration",
                json.dumps({"client_id": client_id, "client_secret": "secret"}),
            )
        )
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO auth_kv (key, value) VALUES (?, ?)", rows)
        conn.commit()
    finally:
        conn.close()
    return path


def _expected_key(identity: str) -> str:
    """Return the 12-char sha256 prefix used as identity key."""
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


async def _load(tmp_path: Path, entries: list) -> AccountManager:
    """
    Write credentials.json with the given entries and load it.

    Args:
        tmp_path: pytest temporary directory.
        entries: credentials.json entries.

    Returns:
        Loaded AccountManager.
    """
    creds_file = tmp_path / "credentials.json"
    creds_file.write_text(json.dumps(entries))
    manager = AccountManager(str(creds_file), str(tmp_path / "state.json"))
    await manager.load_credentials()
    return manager


def _duplicate_warnings(logs: list) -> list:
    """Return the duplicate-credentials warnings from captured logs."""
    return [m for level, m in logs if level == "WARNING" and m.startswith("Skipping duplicate credentials")]


class TestAccountManagerIdentityDedup:
    """
    Tests for skipping credentials entries that carry the same refresh token.
    """

    @pytest.mark.asyncio
    async def test_duplicate_sqlite_identity_skipped(self, tmp_path):
        """
        What it does: Loads two sqlite DBs with the same refresh token, then two with different tokens.
        Purpose: A copied DB loads as one account with one warning; distinct logins load as two.
        """
        folder = tmp_path / "kiro #accounts %dir"
        folder.mkdir()
        first = _make_kiro_db(folder / "acc1.sqlite3", refresh_token="rt-shared")
        second = _make_kiro_db(folder / "acc2.sqlite3", refresh_token="rt-shared")
        other = _make_kiro_db(folder / "acc3.sqlite3", refresh_token="rt-other")
        key = _expected_key("rt-shared")

        with _capture_logs() as logs:
            manager = await _load(
                tmp_path,
                [{"type": "sqlite", "path": str(first)}, {"type": "sqlite", "path": str(second)}],
            )

        assert list(manager._accounts) == [str(first.resolve())]
        assert _duplicate_warnings(logs) == [
            f"Skipping duplicate credentials {second.resolve()} "
            f"(same identity as {first.resolve()}, id={key})"
        ]
        assert not any("rt-shared" in m for _, m in logs)
        assert list(manager._init_locks) == [str(first.resolve())]

        with _capture_logs() as logs:
            distinct = await _load(
                tmp_path,
                [{"type": "sqlite", "path": str(first)}, {"type": "sqlite", "path": str(other)}],
            )
        assert len(distinct._accounts) == 2
        assert _duplicate_warnings(logs) == []

    @pytest.mark.asyncio
    async def test_duplicate_sqlite_identity_in_folder_skipped(self, tmp_path):
        """
        What it does: Scans a folder holding two DBs with the same refresh token.
        Purpose: Folder scanning applies the same de-duplication as single entries.
        """
        folder = tmp_path / "accounts"
        folder.mkdir()
        _make_kiro_db(folder / "a.sqlite3", refresh_token="rt-shared")
        _make_kiro_db(folder / "b.sqlite3", refresh_token="rt-shared")

        with _capture_logs() as logs:
            manager = await _load(tmp_path, [{"type": "sqlite", "path": str(folder)}])

        assert len(manager._accounts) == 1
        assert len(_duplicate_warnings(logs)) == 1

    @pytest.mark.asyncio
    async def test_folder_scan_closes_sqlite_when_validation_query_fails(self, tmp_path):
        """
        What it does: Scans a folder whose database fails the auth_kv validation query.
        Purpose: The validation connection is closed even when the query raises, and the
                 file is skipped instead of loaded.
        """
        import sqlite3

        folder = tmp_path / "accounts"
        folder.mkdir()
        _make_kiro_db(folder / "a.sqlite3", refresh_token="rt-1")
        opened = []
        real_connect = sqlite3.connect

        class _FailingConnection:
            """Connection whose cursor queries fail; records close()."""

            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn
                self.closed = False

            def cursor(self) -> object:
                class _Cursor:
                    def execute(self, *args: object, **kwargs: object) -> None:
                        raise sqlite3.DatabaseError("file is not a database")

                return _Cursor()

            def close(self) -> None:
                self.closed = True
                self._conn.close()

        def failing_connect(*args, **kwargs):
            conn = _FailingConnection(real_connect(*args, **kwargs))
            opened.append(conn)
            return conn

        with patch("sqlite3.connect", side_effect=failing_connect):
            manager = await _load(tmp_path, [{"type": "sqlite", "path": str(folder)}])

        assert manager._accounts == {}
        assert opened and all(conn.closed for conn in opened)

    @pytest.mark.asyncio
    async def test_same_client_id_different_refresh_tokens_both_load(self, tmp_path):
        """
        What it does: Two DBs share a device-registration client_id but hold different refresh tokens.
        Purpose: A reused client registration with two different logins is two real accounts, never dropped.
        """
        first = _make_kiro_db(tmp_path / "acc1.sqlite3", refresh_token="rt-user-a", client_id="client-shared")
        second = _make_kiro_db(tmp_path / "acc2.sqlite3", refresh_token="rt-user-b", client_id="client-shared")

        with _capture_logs() as logs:
            manager = await _load(
                tmp_path,
                [{"type": "sqlite", "path": str(first)}, {"type": "sqlite", "path": str(second)}],
            )

        assert list(manager._accounts) == [str(first.resolve()), str(second.resolve())]
        assert _duplicate_warnings(logs) == []

    @pytest.mark.asyncio
    async def test_duplicate_identity_across_token_keys(self, tmp_path):
        """
        What it does: One DB stores the token under the social key, the other under the legacy OIDC key.
        Purpose: Every token key is read, so the same login is still detected.
        """
        first = _make_kiro_db(tmp_path / "a.sqlite3", refresh_token="rt-shared")
        second = _make_kiro_db(
            tmp_path / "b.sqlite3",
            refresh_token="rt-shared",
            token_key="codewhisperer:odic:token",
        )

        manager = await _load(
            tmp_path,
            [{"type": "sqlite", "path": str(first)}, {"type": "sqlite", "path": str(second)}],
        )

        assert list(manager._accounts) == [str(first.resolve())]

    @pytest.mark.asyncio
    async def test_duplicate_json_identity_skipped(self, tmp_path):
        """
        What it does: Loads JSON files sharing a clientId, and JSON files sharing a refreshToken.
        Purpose: Only refreshToken identifies a login; a shared clientId never drops an account.
        """
        same_client_a = tmp_path / "a.json"
        same_client_b = tmp_path / "b.json"
        same_client_a.write_text(json.dumps({"clientId": "cid", "refreshToken": "rt-a"}))
        same_client_b.write_text(json.dumps({"clientId": "cid", "refreshToken": "rt-b"}))
        same_token = tmp_path / "c.json"
        same_token.write_text(json.dumps({"clientId": "cid-other", "refreshToken": "rt-a"}))

        manager = await _load(
            tmp_path,
            [
                {"type": "json", "path": str(same_client_a)},
                {"type": "json", "path": str(same_client_b)},
                {"type": "json", "path": str(same_token)},
            ],
        )

        assert list(manager._accounts) == [
            str(same_client_a.resolve()),
            str(same_client_b.resolve()),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("json_first", [False, True], ids=["entry-first", "json-first"])
    async def test_refresh_token_entry_matches_json_file(self, tmp_path, json_first):
        """
        What it does: A refresh_token entry and a JSON file (with a clientId) carry the same token.
        Purpose: They load as one account in either order; the token is never logged.
        """
        creds = tmp_path / "creds.json"
        creds.write_text(json.dumps({"clientId": "cid", "refreshToken": "rt-shared"}))
        token_entry = {"type": "refresh_token", "refresh_token": "rt-shared"}
        json_entry = {"type": "json", "path": str(creds)}
        entries = [json_entry, token_entry] if json_first else [token_entry, json_entry]

        with _capture_logs() as logs:
            manager = await _load(tmp_path, entries)

        assert len(manager._accounts) == 1
        kept = next(iter(manager._accounts))
        if json_first:
            assert kept == str(creds.resolve())
        else:
            assert kept.startswith("refresh_token_")
        assert len(_duplicate_warnings(logs)) == 1
        assert not any("rt-shared" in m for _, m in logs)

    @pytest.mark.asyncio
    async def test_sqlite_and_json_with_same_token_dedup(self, tmp_path):
        """
        What it does: A sqlite DB and a JSON file hold the same refresh token.
        Purpose: The key does not depend on the credential type.
        """
        db = _make_kiro_db(tmp_path / "a.sqlite3", refresh_token="rt-shared")
        creds = tmp_path / "b.json"
        creds.write_text(json.dumps({"refreshToken": "rt-shared"}))

        manager = await _load(
            tmp_path,
            [{"type": "sqlite", "path": str(db)}, {"type": "json", "path": str(creds)}],
        )

        assert list(manager._accounts) == [str(db.resolve())]

    @pytest.mark.asyncio
    async def test_same_entry_listed_twice_is_not_reported(self, tmp_path):
        """
        What it does: The same file is listed twice.
        Purpose: It maps to one account ID as before, with no duplicate warning.
        """
        db = _make_kiro_db(tmp_path / "a.sqlite3", refresh_token="rt-1")

        with _capture_logs() as logs:
            manager = await _load(
                tmp_path,
                [{"type": "sqlite", "path": str(db)}, {"type": "sqlite", "path": str(db)}],
            )

        assert len(manager._accounts) == 1
        assert _duplicate_warnings(logs) == []

    @pytest.mark.asyncio
    async def test_unreadable_identity_keeps_entry(self, tmp_path):
        """
        What it does: Loads entries whose refresh token cannot be read.
        Purpose: Such entries are always kept, never dropped as duplicates.
        """
        token_key = "kirocli:social:token"
        sqlite_paths = [
            _make_kiro_db(tmp_path / "empty.sqlite3"),
            _make_kiro_db(tmp_path / "reg-a.sqlite3", client_id="client-shared"),
            _make_kiro_db(tmp_path / "reg-b.sqlite3", client_id="client-shared"),
            _make_kiro_db(tmp_path / "bad-json.sqlite3", extra_rows=[(token_key, "{not json")]),
            _make_kiro_db(tmp_path / "not-dict.sqlite3", extra_rows=[(token_key, "[1, 2]")]),
            _make_kiro_db(
                tmp_path / "empty-token.sqlite3",
                extra_rows=[(token_key, json.dumps({"refresh_token": ""}))],
            ),
            _make_kiro_db(
                tmp_path / "int-token.sqlite3",
                extra_rows=[(token_key, json.dumps({"refresh_token": 123}))],
            ),
        ]
        no_table = tmp_path / "no-table.sqlite3"
        sqlite3.connect(str(no_table)).close()
        not_sqlite = tmp_path / "not-sqlite.sqlite3"
        not_sqlite.write_text("this is not a database")
        sqlite_paths += [no_table, not_sqlite]
        json_contents = {
            "garbage.json": "not json {{{",
            "list.json": "[]",
            "client-a.json": json.dumps({"clientId": "cid"}),
            "client-b.json": json.dumps({"clientId": "cid"}),
            "empty-token.json": json.dumps({"refreshToken": ""}),
        }
        json_paths = []
        for name, content in json_contents.items():
            (tmp_path / name).write_text(content)
            json_paths.append(tmp_path / name)
        entries = [{"type": "sqlite", "path": str(p)} for p in sqlite_paths]
        entries += [{"type": "json", "path": str(p)} for p in json_paths]

        with _capture_logs() as logs:
            manager = await _load(tmp_path, entries)

        assert len(manager._accounts) == len(sqlite_paths) + len(json_paths)
        assert _duplicate_warnings(logs) == []

    def test_identity_key_values(self, tmp_path):
        """
        What it does: Reads identity keys directly.
        Purpose: Keys are the 12-char sha256 prefix of the refresh token; client IDs are ignored.
        """
        db = _make_kiro_db(tmp_path / "a.sqlite3", refresh_token="rt-1", client_id="client-1")
        priority = _make_kiro_db(
            tmp_path / "b.sqlite3",
            refresh_token="rt-legacy",
            token_key="codewhisperer:odic:token",
            extra_rows=[("kirocli:social:token", json.dumps({"refresh_token": "rt-social"}))],
        )
        fallthrough = _make_kiro_db(
            tmp_path / "c.sqlite3",
            refresh_token="rt-oidc",
            token_key="kirocli:odic:token",
            extra_rows=[("kirocli:social:token", json.dumps({"access_token": "only-access"}))],
        )
        registration_only = _make_kiro_db(tmp_path / "d.sqlite3", client_id="client-1")
        creds = tmp_path / "a.json"
        creds.write_text(json.dumps({"clientId": "cid-1", "refreshToken": "rt-json"}))
        missing = tmp_path / "missing.sqlite3"

        assert account_manager_module._identity_key_for_path(db, "sqlite") == _expected_key("rt-1")
        assert account_manager_module._identity_key_for_path(priority, "sqlite") == _expected_key("rt-social")
        assert account_manager_module._identity_key_for_path(fallthrough, "sqlite") == _expected_key("rt-oidc")
        assert account_manager_module._identity_key_for_path(registration_only, "sqlite") is None
        assert account_manager_module._identity_key_for_path(creds, "json") == _expected_key("rt-json")
        assert account_manager_module._identity_key_for_path(missing, "sqlite") is None
        assert account_manager_module._identity_key_for_path(tmp_path / "missing.json", "json") is None
        assert account_manager_module._identity_key_for_path(db, "unknown") is None
        assert not missing.exists()

    def test_identity_read_does_not_modify_db(self, tmp_path):
        """
        What it does: Hashes the DB file before and after reading its identity.
        Purpose: The read-only open never writes to the kiro-cli database, even when the
                 path holds characters a file: URI must escape. "?" is left out because
                 Windows forbids it in file names; "&" and "=" test the query part instead.
        """
        folder = tmp_path / "dir with #hash &query=1 %25"
        folder.mkdir()
        db = _make_kiro_db(folder / "data.sqlite3", refresh_token="rt-1")
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        mtime_before = db.stat().st_mtime_ns

        key = account_manager_module._identity_key_for_path(db, "sqlite")

        assert key == _expected_key("rt-1")
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before
        assert db.stat().st_mtime_ns == mtime_before

    def test_open_readonly_reads_but_never_creates_or_writes(self, tmp_path, monkeypatch):
        """
        What it does: Opens an existing, a missing and a relative-path database with _open_readonly.
        Purpose: Reads work (also for a relative path, resolved first), a missing file
                 raises sqlite3.OperationalError without being created, and a write
                 is refused without changing the file.
        """
        db = _make_kiro_db(tmp_path / "a.sqlite3", refresh_token="rt-1")
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        missing = tmp_path / "missing.sqlite3"

        conn = account_manager_module._open_readonly(db)
        try:
            assert conn.execute("SELECT COUNT(*) FROM auth_kv").fetchone() == (1,)
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("DELETE FROM auth_kv")
        finally:
            conn.close()
        with pytest.raises(sqlite3.OperationalError):
            account_manager_module._open_readonly(missing)
        monkeypatch.chdir(tmp_path)
        relative = account_manager_module._open_readonly(Path("a.sqlite3"))
        try:
            assert relative.execute("SELECT COUNT(*) FROM auth_kv").fetchone() == (1,)
        finally:
            relative.close()

        assert not missing.exists()
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before


# Fixed stand-ins for the poller's random delays (distinct from POLL_INTERVAL)
FIRST_POLL_DELAY = 5
ACCOUNT_PAUSE = 1


def _poll_sleep(calls: list, stop_after_passes: int = 1):
    """
    Build a fake asyncio.sleep that records delays and stops the poller.

    Args:
        calls: List that receives every requested delay.
        stop_after_passes: Raise CancelledError on this interval sleep.

    Returns:
        Async function to use as the asyncio.sleep side effect.
    """
    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)
        if seconds == POLL_INTERVAL and calls.count(POLL_INTERVAL) >= stop_after_passes:
            raise asyncio.CancelledError()

    return fake_sleep


async def _run_poller(manager: AccountManager, fetch, now: float = QUOTA_NOW, passes: int = 1) -> list:
    """
    Run the poller for a number of passes with patched sleep, clock and fetch.

    Args:
        manager: Account manager under test.
        fetch: Mock used as fetch_usage_limits.
        now: Fixed clock value.
        passes: Number of passes before the poller is cancelled.

    Returns:
        Recorded sleep delays.
    """
    calls = []
    with _at(now), patch("kiro.account_manager.fetch_usage_limits", fetch), patch(
        "kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", POLL_INTERVAL
    ), patch(
        "kiro.account_manager._usage_poll_first_delay", return_value=FIRST_POLL_DELAY
    ), patch(
        "kiro.account_manager._usage_poll_account_pause", return_value=ACCOUNT_PAUSE
    ), patch(
        "kiro.account_manager._usage_poll_interval_delay", return_value=POLL_INTERVAL
    ), patch("kiro.account_manager.asyncio.sleep", side_effect=_poll_sleep(calls, passes)):
        with pytest.raises(asyncio.CancelledError):
            await manager.poll_usage_periodically()
    return calls


class TestUsagePollTiming:
    """
    Tests for the poller's randomized delays.
    """

    @staticmethod
    def _samples(func, count: int = 200) -> list:
        """
        Call a delay function many times.

        Args:
            func: Zero-argument delay function.
            count: Number of samples.

        Returns:
            List of returned delays.
        """
        return [func() for _ in range(count)]

    def test_interval_delay_stays_within_spread(self):
        """
        What it does: Samples the delay between passes with interval 21600 and jitter 3600.
        Purpose: Every delay lies in 18000-25200 s and the delays are not all equal.
        """
        from kiro import account_manager as am

        with patch.object(am, "ACCOUNT_USAGE_POLL_INTERVAL", 21600), patch.object(
            am, "ACCOUNT_USAGE_POLL_JITTER", 3600
        ):
            delays = self._samples(am._usage_poll_interval_delay)

        assert all(18000 <= d <= 25200 for d in delays)
        assert len(set(delays)) > 1

    def test_interval_spread_capped_at_half_interval(self):
        """
        What it does: Sets a jitter larger than the interval itself.
        Purpose: The spread is capped at half the interval, so a delay is never negative.
        """
        from kiro import account_manager as am

        with patch.object(am, "ACCOUNT_USAGE_POLL_INTERVAL", 600), patch.object(
            am, "ACCOUNT_USAGE_POLL_JITTER", 3600
        ):
            assert am._usage_poll_spread() == 300
            delays = self._samples(am._usage_poll_interval_delay)

        assert all(300 <= d <= 900 for d in delays)

    def test_zero_jitter_gives_exact_interval(self):
        """
        What it does: Sets the jitter to 0.
        Purpose: The delay equals the interval.
        """
        from kiro import account_manager as am

        with patch.object(am, "ACCOUNT_USAGE_POLL_INTERVAL", 21600), patch.object(
            am, "ACCOUNT_USAGE_POLL_JITTER", 0
        ):
            assert self._samples(am._usage_poll_interval_delay, 5) == [21600.0] * 5

    def test_first_delay_and_account_pause_ranges(self):
        """
        What it does: Samples the first-pass delay and the pause between accounts.
        Purpose: They stay within 60-300 s and 8-20 s and vary between calls.
        """
        from kiro import account_manager as am

        first = self._samples(am._usage_poll_first_delay)
        pause = self._samples(am._usage_poll_account_pause)

        assert all(60 <= d <= 300 for d in first) and len(set(first)) > 1
        assert all(8 <= d <= 20 for d in pause) and len(set(pause)) > 1


class TestAccountManagerUsagePoller:
    """
    Tests for the background usage poller.
    """

    @pytest.mark.asyncio
    async def test_poller_marks_exhausted(self, tmp_path):
        """
        What it does: Polls a healthy account whose snapshot is exhausted with a near reset.
        Purpose: The account is parked before a request hits it; probe fields are untouched.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        exhausted = _snapshot(700.0, 700.0, QUOTA_NOW + 86400)
        fine = _snapshot(10.0, 700.0, QUOTA_NOW + 86400)
        fetch = AsyncMock(side_effect=[exhausted, fine])

        calls = await _run_poller(manager, fetch)

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 86400 + 300
        assert account.usage_snapshot == exhausted
        assert account.last_probe_at == 0.0
        assert account.probe_in_flight is False
        assert manager._accounts["acc1"].quota_state == QUOTA_HEALTHY
        assert manager._accounts["acc1"].usage_snapshot == fine
        assert calls == [FIRST_POLL_DELAY, ACCOUNT_PAUSE, POLL_INTERVAL]
        assert fetch.await_count == 2

    @pytest.mark.asyncio
    async def test_poller_marks_blocked_exhausted_without_touching_probe(self, tmp_path):
        """
        What it does: Polls a blocked account whose snapshot confirms the cap with a near reset.
        Purpose: blocked moves to exhausted; probe_in_flight and last_probe_at stay as they were.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.last_probe_at = QUOTA_NOW - 5
        account.probe_in_flight = True
        snap = _snapshot(700.0, 700.0, QUOTA_NOW + 3600)

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 3600 + 300
        assert account.last_probe_at == QUOTA_NOW - 5
        assert account.probe_in_flight is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reset_offset",
        [None, -1.0, 0.0, 45 * 86400 + 1.0],
        ids=["no-reset", "past", "now", "too-far"],
    )
    async def test_poller_ignores_unparkable_exhausted_snapshot(self, tmp_path, reset_offset):
        """
        What it does: Polls a healthy account with an exhausted snapshot whose reset is unusable.
        Purpose: The shared horizon check fails, so the state is unchanged and only the snapshot updates.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        reset_at = None if reset_offset is None else QUOTA_NOW + reset_offset
        snap = _snapshot(700.0, 700.0, reset_at)

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0
        assert account.usage_snapshot == snap

    @pytest.mark.asyncio
    async def test_poller_restores_exhausted_after_reset(self, tmp_path):
        """
        What it does: Polls an exhausted account past quota_until with a non-exhausted snapshot.
        Purpose: The account comes back to healthy after the monthly reset.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW - 1
        snap = _snapshot(0.0, 700.0, QUOTA_NOW + 30 * 86400)

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0
        assert account.usage_snapshot == snap
        assert account.last_probe_at == 0.0

    @pytest.mark.asyncio
    async def test_poller_restores_exhausted_before_quota_until_when_headroom(self, tmp_path):
        """
        What it does: Polls an exhausted account still inside its park with a non-exhausted snapshot.
        Purpose: Fresh headroom ends the park early instead of idling the account until reset.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 100
        snap = _snapshot(0.0, 700.0, QUOTA_NOW + 30 * 86400)

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0
        assert account.usage_snapshot == snap

    @pytest.mark.asyncio
    async def test_poller_restores_park_after_overage_cap_raised(self, tmp_path):
        """
        What it does: Parks an exhausted account, then the owner raises the overage cap.
        Purpose: Regression - the account stayed parked until the monthly reset although a
        fresh usage poll showed headroom and kiro-cli was still served.
        """
        from kiro.usage_limits import UsageSnapshot

        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 20 * 86400
        raised = UsageSnapshot(
            current_usage=1234.5, usage_limit=1000.0, overage_cap=500.0,
            overage_enabled=True, next_reset_at=QUOTA_NOW + 20 * 86400,
            user_id_hash="h", fetched_at=QUOTA_NOW,
        )

        await _run_poller(manager, AsyncMock(return_value=raised))

        assert raised.is_exhausted is False
        assert account.quota_state == QUOTA_HEALTHY
        assert account.quota_until == 0.0

    @pytest.mark.asyncio
    async def test_poller_keeps_park_when_overage_disabled(self, tmp_path):
        """
        What it does: Polls a parked account over its base limit with overage disabled.
        Purpose: The overage cap only counts when overage is enabled; the park stays.
        """
        from kiro.usage_limits import UsageSnapshot

        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW + 100
        snap = UsageSnapshot(
            current_usage=1234.5, usage_limit=1000.0, overage_cap=500.0,
            overage_enabled=False, next_reset_at=QUOTA_NOW + 86400,
            user_id_hash="h", fetched_at=QUOTA_NOW,
        )

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW + 100

    @pytest.mark.asyncio
    async def test_poller_keeps_exhausted_past_until_when_still_exhausted(self, tmp_path):
        """
        What it does: Polls an exhausted account past quota_until whose snapshot is still exhausted.
        Purpose: It is neither restored nor re-parked by the poller.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_EXHAUSTED
        account.quota_until = QUOTA_NOW - 1
        snap = _snapshot(700.0, 700.0, QUOTA_NOW + 86400)

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_EXHAUSTED
        assert account.quota_until == QUOTA_NOW - 1

    @pytest.mark.asyncio
    async def test_poller_never_unblocks_blocked(self, tmp_path):
        """
        What it does: Polls a blocked account whose snapshot is well below the cap.
        Purpose: Only a successful request proves a stage block lifted, so it stays blocked.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        account.quota_state = QUOTA_BLOCKED
        account.last_probe_at = QUOTA_NOW - 5
        snap = _snapshot(1.0, 700.0, QUOTA_NOW + 86400)

        await _run_poller(manager, AsyncMock(return_value=snap))

        assert account.quota_state == QUOTA_BLOCKED
        assert account.last_probe_at == QUOTA_NOW - 5
        assert account.usage_snapshot == snap

    @pytest.mark.asyncio
    async def test_poller_skips_failed_account(self, tmp_path):
        """
        What it does: The first account's usage query fails, the second succeeds.
        Purpose: The failure is logged at DEBUG and skipped; the pass continues.
        """
        manager = _make_quota_manager(tmp_path)
        first = manager._accounts["acc0"]
        second = manager._accounts["acc1"]
        snap = _snapshot(700.0, 700.0, QUOTA_NOW + 86400)
        fetch = AsyncMock(side_effect=[UsageLimitsError("HTTP 500"), snap])

        with _capture_logs() as logs:
            await _run_poller(manager, fetch)

        assert first.quota_state == QUOTA_HEALTHY
        assert first.usage_snapshot is None
        assert second.quota_state == QUOTA_EXHAUSTED
        failures = [(level, m) for level, m in logs if "acc0" in m and "HTTP 500" in m]
        assert failures and all(level == "DEBUG" for level, _ in failures)

    @pytest.mark.asyncio
    async def test_poller_initializes_uninitialized_accounts(self, tmp_path):
        """
        What it does: One account has no auth manager yet (its startup init failed).
        Purpose: The poller initializes it first, then queries its usage like the others.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc1"]
        account.auth_manager = None
        fresh_auth = MagicMock()

        async def initialize(account_id):
            manager._accounts[account_id].auth_manager = fresh_auth
            return True

        fetch = AsyncMock(return_value=_snapshot(1.0, 700.0, QUOTA_NOW + 86400))

        with patch.object(manager, "_initialize_account", AsyncMock(side_effect=initialize)) as init:
            calls = await _run_poller(manager, fetch)

        init.assert_awaited_once_with("acc1")
        assert [c.args[0] for c in fetch.await_args_list] == [
            manager._accounts["acc0"].auth_manager,
            fresh_auth,
        ]
        assert account.usage_snapshot is not None
        assert calls == [FIRST_POLL_DELAY, ACCOUNT_PAUSE, POLL_INTERVAL]

    @pytest.mark.asyncio
    async def test_poller_reinitializes_a_retired_auth_manager(self, tmp_path):
        """
        What it does: acc1's auth manager is a real, retired KiroAuthManager (its token
        file was replaced by a new login).
        Purpose: The poller treats it as not initialized: it initializes the account again
        and queries the usage with the new auth manager, never with the retired one.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc1"]
        retired = _retired_auth_manager()
        account.auth_manager = retired
        fresh_auth = MagicMock()

        async def initialize(account_id):
            manager._accounts[account_id].auth_manager = fresh_auth
            return True

        fetch = AsyncMock(return_value=_snapshot(1.0, 700.0, QUOTA_NOW + 86400))

        with patch.object(manager, "_initialize_account", AsyncMock(side_effect=initialize)) as init:
            await _run_poller(manager, fetch)

        init.assert_awaited_once_with("acc1")
        queried = [c.args[0] for c in fetch.await_args_list]
        assert queried == [manager._accounts["acc0"].auth_manager, fresh_auth]
        assert retired not in queried
        assert account.usage_snapshot is not None

    @pytest.mark.asyncio
    async def test_poller_skips_a_retired_account_whose_reinit_fails(self, tmp_path):
        """
        What it does: acc1's auth manager is retired and its initialization fails.
        Purpose: It is skipped without a usage query (the retired object is never queried),
        and the other account is polled.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc1"].auth_manager = _retired_auth_manager()
        fetch = AsyncMock(return_value=_snapshot(1.0, 700.0, QUOTA_NOW + 86400))

        with patch.object(manager, "_initialize_account", AsyncMock(return_value=False)) as init:
            await _run_poller(manager, fetch)

        init.assert_awaited_once_with("acc1")
        assert [c.args[0] for c in fetch.await_args_list] == [manager._accounts["acc0"].auth_manager]
        assert manager._accounts["acc1"].usage_snapshot is None

    @pytest.mark.asyncio
    async def test_poller_skips_account_whose_init_fails(self, tmp_path):
        """
        What it does: An uninitialized account still cannot be initialized.
        Purpose: It is skipped without a usage query, and the other accounts are polled.
        """
        manager = _make_quota_manager(tmp_path)
        manager._accounts["acc1"].auth_manager = None
        fetch = AsyncMock(return_value=_snapshot(1.0, 700.0, QUOTA_NOW + 86400))

        with patch.object(manager, "_initialize_account", AsyncMock(return_value=False)) as init:
            with _capture_logs() as logs:
                calls = await _run_poller(manager, fetch)

        init.assert_awaited_once_with("acc1")
        fetch.assert_awaited_once_with(manager._accounts["acc0"].auth_manager)
        assert manager._accounts["acc1"].auth_manager is None
        assert manager._accounts["acc1"].quota_state == QUOTA_HEALTHY
        assert any(level == "DEBUG" and "acc1" in m for level, m in logs)
        assert calls == [FIRST_POLL_DELAY, ACCOUNT_PAUSE, POLL_INTERVAL]

    @pytest.mark.asyncio
    async def test_poller_discards_result_when_state_changed(self, tmp_path):
        """
        What it does: A request changes the account's quota state while its usage fetch runs.
        Purpose: The stale poll result is discarded instead of overwriting the newer state.
        """
        manager = _make_quota_manager(tmp_path)
        account = manager._accounts["acc0"]
        snap = _snapshot(700.0, 700.0, QUOTA_NOW + 86400)

        async def fetch_while_blocked(auth_manager):
            if auth_manager is account.auth_manager:
                account.quota_state = QUOTA_BLOCKED
                account.last_probe_at = QUOTA_NOW
            return snap

        with _capture_logs() as logs:
            await _run_poller(manager, AsyncMock(side_effect=fetch_while_blocked))

        assert account.quota_state == QUOTA_BLOCKED
        assert account.usage_snapshot is None
        assert manager._accounts["acc1"].quota_state == QUOTA_EXHAUSTED
        assert any(level == "DEBUG" and "acc0" in m for level, m in logs)

    @pytest.mark.asyncio
    async def test_poller_does_not_hold_lock_during_fetch(self, tmp_path):
        """
        What it does: Checks the manager lock from inside the usage fetch.
        Purpose: Network I/O runs outside self._lock.
        """
        manager = _make_quota_manager(tmp_path)
        lock_states = []

        async def fetch(auth_manager):
            lock_states.append(manager._lock.locked())
            return _snapshot(1.0, 700.0, QUOTA_NOW + 86400)

        await _run_poller(manager, AsyncMock(side_effect=fetch))

        assert lock_states == [False, False]

    @pytest.mark.asyncio
    async def test_poller_runs_every_interval(self, tmp_path):
        """
        What it does: Runs three passes over three accounts.
        Purpose: One first-pass delay, then per pass a pause between accounts and one interval.
        """
        manager = _make_quota_manager(tmp_path, count=3)
        fetch = AsyncMock(return_value=_snapshot(1.0, 700.0, QUOTA_NOW + 86400))

        calls = await _run_poller(manager, fetch, passes=3)

        assert fetch.await_count == 9
        assert calls == [FIRST_POLL_DELAY] + [ACCOUNT_PAUSE, ACCOUNT_PAUSE, POLL_INTERVAL] * 3

    @pytest.mark.asyncio
    async def test_poller_disabled_for_single_account(self, tmp_path):
        """
        What it does: Starts the poller with one account, and with the interval set to 0.
        Purpose: It returns immediately without querying or sleeping.
        """
        fetch = AsyncMock()
        sleep = AsyncMock()
        single = _make_quota_manager(tmp_path, count=1)
        pair = _make_quota_manager(tmp_path, count=2)

        with patch("kiro.account_manager.fetch_usage_limits", fetch), patch(
            "kiro.account_manager.asyncio.sleep", sleep
        ):
            with patch("kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", POLL_INTERVAL):
                await single.poll_usage_periodically()
            with patch("kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", 0):
                await pair.poll_usage_periodically()

        fetch.assert_not_awaited()
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_poller_runs_for_one_account_with_min_accounts_1(self, tmp_path):
        """
        What it does: Ruling R16: one account and min_accounts=1 (the platform on).
        Purpose: The poller runs a pass, so an account added at runtime to a small
        pool still gets periodic snapshots.
        """
        manager = _make_quota_manager(tmp_path, count=1)
        snapshot = _snapshot(10.0, 1000.0, QUOTA_NOW + 86400)
        fetch = AsyncMock(return_value=snapshot)
        calls = []

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", fetch), patch(
            "kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", POLL_INTERVAL
        ), patch(
            "kiro.account_manager._usage_poll_first_delay", return_value=FIRST_POLL_DELAY
        ), patch(
            "kiro.account_manager._usage_poll_interval_delay", return_value=POLL_INTERVAL
        ), patch("kiro.account_manager.asyncio.sleep", side_effect=_poll_sleep(calls)):
            with pytest.raises(asyncio.CancelledError):
                await manager.poll_usage_periodically(min_accounts=1)

        fetch.assert_awaited_once()
        assert manager._accounts["acc0"].usage_snapshot is snapshot
        assert calls == [FIRST_POLL_DELAY, POLL_INTERVAL]

    @pytest.mark.asyncio
    async def test_poller_default_min_accounts_keeps_single_account_off(self, tmp_path):
        """
        What it does: One account with the default min_accounts, and min_accounts=1
        with the interval set to 0.
        Purpose: The platform-off behaviour is unchanged, and interval 0 always disables it.
        """
        fetch = AsyncMock()
        sleep = AsyncMock()
        single = _make_quota_manager(tmp_path, count=1)

        with _capture_logs() as logs, patch("kiro.account_manager.fetch_usage_limits", fetch), \
                patch("kiro.account_manager.asyncio.sleep", sleep):
            with patch("kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", POLL_INTERVAL):
                await single.poll_usage_periodically()
            with patch("kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", 0):
                await single.poll_usage_periodically(min_accounts=1)

        fetch.assert_not_awaited()
        sleep.assert_not_awaited()
        assert [m for level, m in logs if level == "INFO"] == [
            f"Usage poller disabled (1 account(s), interval {POLL_INTERVAL}s)",
            "Usage poller disabled (1 account(s), interval 0s)",
        ]

    @pytest.mark.asyncio
    async def test_poller_with_min_accounts_0_polls_account_added_later(self, tmp_path):
        """
        What it does: Ruling R16 (amended): an empty pool at start with min_accounts=0;
        an account is added at runtime after the first pass.
        Purpose: The poller starts anyway, the empty pass is a no-op, and the
        added account is polled on the next pass.
        """
        manager = _make_quota_manager(tmp_path, count=0)
        db = _make_kiro_db(tmp_path / "added.sqlite3", refresh_token="rt-added")
        snapshot = _snapshot(10.0, 1000.0, QUOTA_NOW + 86400)
        fetch = AsyncMock(return_value=snapshot)
        calls = []
        added = []

        async def fake_sleep(seconds: float) -> None:
            calls.append(seconds)
            if seconds != POLL_INTERVAL:
                return
            if not added:
                # Between passes: the admin adds an account (already initialized)
                assert fetch.await_count == 0
                account_id = await manager.add_account({"type": "sqlite", "path": str(db)})
                manager._accounts[account_id].auth_manager = MagicMock()
                added.append(account_id)
                return
            raise asyncio.CancelledError()

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", fetch), patch(
            "kiro.account_manager.ACCOUNT_USAGE_POLL_INTERVAL", POLL_INTERVAL
        ), patch(
            "kiro.account_manager._usage_poll_first_delay", return_value=FIRST_POLL_DELAY
        ), patch(
            "kiro.account_manager._usage_poll_interval_delay", return_value=POLL_INTERVAL
        ), patch("kiro.account_manager.asyncio.sleep", side_effect=fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await manager.poll_usage_periodically(min_accounts=0)

        assert calls == [FIRST_POLL_DELAY, POLL_INTERVAL, POLL_INTERVAL]
        fetch.assert_awaited_once_with(manager._accounts[added[0]].auth_manager)
        assert manager._accounts[added[0]].usage_snapshot is snapshot

    @pytest.mark.asyncio
    async def test_poll_pass_over_empty_pool_is_noop(self, tmp_path):
        """
        What it does: One poller pass after every account was removed.
        Purpose: No query, no sleep, no error.
        """
        manager = _make_quota_manager(tmp_path, count=1)
        await manager.remove_account("acc0")
        fetch = AsyncMock()
        sleep = AsyncMock()
        warned: set = set()

        with patch("kiro.account_manager.fetch_usage_limits", fetch), \
                patch("kiro.account_manager.asyncio.sleep", sleep):
            await manager._poll_usage_once(warned)

        fetch.assert_not_awaited()
        sleep.assert_not_awaited()
        assert warned == set()
        assert manager._accounts == {}

    @pytest.mark.asyncio
    async def test_poll_pass_skips_account_removed_during_pass(self, tmp_path):
        """
        What it does: The second account is removed while the first one's query runs.
        Purpose: The pass skips it without KeyError.
        """
        manager = _make_quota_manager(tmp_path, count=2)
        snapshot = _snapshot(10.0, 1000.0, QUOTA_NOW + 86400)

        async def fetch(auth_manager):
            await manager.remove_account("acc1")
            return snapshot

        with _at(QUOTA_NOW), patch("kiro.account_manager.fetch_usage_limits", side_effect=fetch), \
                patch("kiro.account_manager.asyncio.sleep", AsyncMock()):
            await manager._poll_usage_once(set())

        assert manager._accounts["acc0"].usage_snapshot is snapshot
        assert list(manager._accounts) == ["acc0"]

    @pytest.mark.asyncio
    async def test_poller_warns_on_shared_user_id(self, tmp_path):
        """
        What it does: Two accounts report the same user_id_hash over two passes.
        Purpose: One WARNING names both accounts; neither account is removed.
        """
        manager = _make_quota_manager(tmp_path, count=3)
        shared = _snapshot(1.0, 700.0, QUOTA_NOW + 86400)
        distinct = UsageSnapshot(
            current_usage=1.0,
            usage_limit=700.0,
            overage_cap=0.0,
            overage_enabled=False,
            next_reset_at=QUOTA_NOW + 86400,
            user_id_hash="def456",
            fetched_at=QUOTA_NOW,
        )
        fetch = AsyncMock(side_effect=[shared, shared, distinct] * 2)

        with _capture_logs() as logs:
            await _run_poller(manager, fetch, passes=2)

        warnings = [m for level, m in logs if level == "WARNING"]
        assert len(warnings) == 1
        assert "acc0" in warnings[0] and "acc1" in warnings[0]
        assert "acc2" not in warnings[0]
        assert "abc123" not in warnings[0]
        assert set(manager._accounts) == {"acc0", "acc1", "acc2"}


# ==================================================================================================
# Balanced scheduling (ACCOUNT_SCHEDULING=balanced)
# ==================================================================================================

def _future_snapshot(current: float, limit: float) -> UsageSnapshot:
    """Usage snapshot with a reset 10 days ahead of now."""
    return _snapshot(current, limit, time.time() + 10 * 86400, fetched_at=time.time())


@pytest.fixture
def balanced(monkeypatch):
    """Enable balanced scheduling for one test."""
    monkeypatch.setattr("kiro.config.ACCOUNT_SCHEDULING", "balanced")


class TestBalancedScheduling:
    """Account order and conversation affinity in balanced mode."""

    @pytest.mark.asyncio
    async def test_sticky_default_keeps_current_account(self, tmp_path):
        """What it does: default mode starts at the global current account regardless of usage."""
        manager = _make_quota_manager(tmp_path, 3)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(900, 1000)
        manager._accounts["acc1"].usage_snapshot = _future_snapshot(10, 1000)
        manager._current_account_index = 0

        account = await manager.get_next_account("claude-opus-4.8", session_key="s:x")

        assert account.id == "acc0"

    @pytest.mark.asyncio
    async def test_new_conversation_goes_to_lowest_utilization(self, tmp_path, balanced):
        """What it does: picks the account with the lowest usage/cap, not the sticky one."""
        manager = _make_quota_manager(tmp_path, 3)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(900, 1000)     # 90%
        manager._accounts["acc1"].usage_snapshot = _future_snapshot(300, 1000)     # 30%
        manager._accounts["acc2"].usage_snapshot = _future_snapshot(1200, 2000)    # 60%
        manager._current_account_index = 0

        account = await manager.get_next_account("claude-opus-4.8", session_key="s:new")

        assert account.id == "acc1"

    @pytest.mark.asyncio
    async def test_conversation_stays_on_bound_account(self, tmp_path, balanced):
        """What it does: after success, the same conversation keeps its account even if another is freer."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(100, 1000)
        manager._accounts["acc1"].usage_snapshot = _future_snapshot(500, 1000)

        first = await manager.get_next_account("m", session_key="s:conv")
        await manager.report_success(first.id, "m", session_key="s:conv")
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(900, 1000)  # acc0 now busier
        second = await manager.get_next_account("m", session_key="s:conv")
        other = await manager.get_next_account("m", session_key="s:other")

        assert first.id == second.id == "acc0"
        assert other.id == "acc1"

    @pytest.mark.asyncio
    async def test_bound_account_unavailable_falls_over_and_rebinds(self, tmp_path, balanced):
        """What it does: a parked bound account is skipped; success rebinds the conversation."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._session_accounts["s:conv"] = ("acc0", time.time())
        manager._accounts["acc0"].quota_state = account_manager_module.QUOTA_EXHAUSTED
        manager._accounts["acc0"].quota_until = time.time() + 3600

        account = await manager.get_next_account("m", session_key="s:conv")
        await manager.report_success(account.id, "m", session_key="s:conv")

        assert account.id == "acc1"
        assert manager._session_accounts["s:conv"][0] == "acc1"

    @pytest.mark.asyncio
    async def test_exclude_list_still_applies(self, tmp_path, balanced):
        """What it does: failover exclusion overrides affinity and utilization order."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._session_accounts["s:conv"] = ("acc0", time.time())

        account = await manager.get_next_account("m", exclude_accounts={"acc0"}, session_key="s:conv")

        assert account.id == "acc1"

    @pytest.mark.asyncio
    async def test_metered_credits_shift_new_conversations(self, tmp_path, balanced):
        """What it does: credits metered since the poll raise utilization before the next poll."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(100, 1000)
        manager._accounts["acc1"].usage_snapshot = _future_snapshot(200, 1000)

        assert (await manager.get_next_account("m", session_key="s:a")).id == "acc0"
        manager.record_credits("acc0", 150.0)
        assert (await manager.get_next_account("m", session_key="s:b")).id == "acc1"

    @pytest.mark.asyncio
    async def test_unknown_snapshot_uses_median(self, tmp_path, balanced):
        """What it does: an account without a snapshot is ranked at the median, not starved or flooded."""
        manager = _make_quota_manager(tmp_path, 3)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(800, 1000)
        manager._accounts["acc2"].usage_snapshot = _future_snapshot(100, 1000)

        async with manager._lock:
            order = manager._candidate_order("s:x")

        assert order == ["acc2", "acc0", "acc1"] or order == ["acc2", "acc1", "acc0"]
        assert order[0] == "acc2"

    @pytest.mark.asyncio
    async def test_ties_prefer_fewer_bound_conversations(self, tmp_path, balanced):
        """What it does: equal utilization spreads conversations across accounts."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._session_accounts["s:old"] = ("acc0", time.time())

        account = await manager.get_next_account("m", session_key="s:new")

        assert account.id == "acc1"

    @pytest.mark.asyncio
    async def test_expired_bindings_are_pruned(self, tmp_path, balanced):
        """What it does: bindings older than ACCOUNT_SESSION_TTL no longer pin a conversation."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(900, 1000)
        manager._accounts["acc1"].usage_snapshot = _future_snapshot(100, 1000)
        manager._session_accounts["s:conv"] = ("acc0", time.time() - 10 * 86400)

        account = await manager.get_next_account("m", session_key="s:conv")

        assert account.id == "acc1"
        assert "s:conv" not in manager._session_accounts

    @pytest.mark.asyncio
    async def test_no_session_key_still_balances(self, tmp_path, balanced):
        """What it does: requests without a key go to the freest account and bind nothing."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._accounts["acc0"].usage_snapshot = _future_snapshot(900, 1000)
        manager._accounts["acc1"].usage_snapshot = _future_snapshot(100, 1000)

        account = await manager.get_next_account("m")
        await manager.report_success(account.id, "m")

        assert account.id == "acc1"
        assert manager._session_accounts == {}

    @pytest.mark.asyncio
    async def test_sticky_mode_does_not_bind_sessions(self, tmp_path):
        """What it does: sticky mode ignores session keys entirely."""
        manager = _make_quota_manager(tmp_path, 2)
        await manager.report_success("acc0", "m", session_key="s:x")
        assert manager._session_accounts == {}


class TestCreditMeteringState:
    """Metered credits and session bindings: accounting and persistence."""

    def test_record_credits_rejects_bad_values(self, tmp_path):
        """What it does: only finite positive credits for known accounts are counted."""
        manager = _make_quota_manager(tmp_path, 1)
        for value in (0.0, -1.0, float("nan"), float("inf")):
            manager.record_credits("acc0", value)
        manager.record_credits("unknown", 5.0)
        manager.record_credits("acc0", 0.5)
        assert manager._accounts["acc0"].metered_credits == 0.5

    @pytest.mark.asyncio
    async def test_new_snapshot_resets_metered_credits(self, tmp_path):
        """What it does: a fresh poll already contains the metered usage, so the local delta restarts."""
        manager = _make_quota_manager(tmp_path, 1)
        account = manager._accounts["acc0"]
        account.metered_credits = 42.0

        manager._apply_poll_result(account, _future_snapshot(100, 1000), time.time())

        assert account.metered_credits == 0.0

    @pytest.mark.asyncio
    async def test_state_round_trip(self, tmp_path):
        """What it does: metered credits and live bindings survive a restart; stale/invalid ones do not."""
        manager = _make_quota_manager(tmp_path, 2)
        manager._accounts["acc0"].metered_credits = 3.5
        now = time.time()
        manager._session_accounts = {
            "s:live": ("acc1", now),
            "s:stale": ("acc0", now - 30 * 86400),
        }
        await manager._save_state()
        state = json.loads((tmp_path / "state.json").read_text())
        state["sessions"]["s:ghost"] = {"account": "missing", "last_used": now}
        state["sessions"]["s:bad"] = "nope"
        state["accounts"]["acc1"]["metered_credits"] = "x"
        (tmp_path / "state.json").write_text(json.dumps(state))

        restored = _make_quota_manager(tmp_path, 2)
        await restored.load_state()

        assert restored._accounts["acc0"].metered_credits == 3.5
        assert restored._accounts["acc1"].metered_credits == 0.0
        assert set(restored._session_accounts) == {"s:live"}


class TestInitializeAccountTokenRefreshNetwork:
    """
    Account initialization when the token refresh hits a flaky network.

    Regression context: an expired account failed startup init when one TLS
    handshake to the OIDC endpoint was dropped, and the log line ended in a
    bare colon because httpx's ConnectError has an empty message.
    """

    @staticmethod
    async def _manager_with_expired_account(tmp_path):
        """Build an AccountManager with one JSON account whose access token expired."""
        test_json = tmp_path / "expired.json"
        test_json.write_text(json.dumps({
            "refreshToken": "test_token",
            "accessToken": "old_access",
            "expiresAt": "2000-01-01T00:00:00.000Z",
            "region": "us-east-1",
        }))
        creds_file = tmp_path / "credentials.json"
        creds_file.write_text(json.dumps([{"type": "json", "path": str(test_json), "enabled": True}]))
        manager = AccountManager(credentials_file=str(creds_file), state_file=str(tmp_path / "state.json"))
        await manager.load_credentials()
        return manager, str(test_json.resolve())

    @staticmethod
    def _refresh_clients(outcomes):
        """Patch target for kiro.auth.httpx.AsyncClient playing outcomes in order."""
        queue = list(outcomes)

        def build(*args, **kwargs):
            outcome = queue.pop(0)
            client = AsyncMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=None)
            if isinstance(outcome, BaseException):
                client.post = AsyncMock(side_effect=outcome)
            else:
                client.post = AsyncMock(return_value=outcome)
            return client

        return Mock(side_effect=build)

    @staticmethod
    def _models_client(mock_list_models_response):
        mock_client = AsyncMock()
        response = Mock()
        response.status_code = 200
        response.json.return_value = mock_list_models_response
        mock_client.request_with_retry = AsyncMock(return_value=response)
        mock_client.close = AsyncMock()
        return mock_client

    @pytest.mark.asyncio
    async def test_init_succeeds_through_one_dropped_handshake(self, tmp_path, mock_list_models_response):
        """
        What it does: The first refresh POST raises ConnectError, the second returns a token.
        Purpose: The account joins the pool at startup instead of waiting for lazy init.
        """
        manager, account_id = await self._manager_with_expired_account(tmp_path)
        token = Mock(status_code=200)
        token.json = Mock(return_value={"accessToken": "fresh_access", "refreshToken": "test_token", "expiresIn": 3600})
        token.raise_for_status = Mock()
        clients = self._refresh_clients([httpx.ConnectError(""), token])

        with patch("kiro.auth.httpx.AsyncClient", clients), \
                patch("kiro.auth.asyncio.sleep", new_callable=AsyncMock), \
                patch("kiro.account_manager.KiroHttpClient", return_value=self._models_client(mock_list_models_response)):
            success = await manager._initialize_account(account_id)

        assert success is True
        assert clients.call_count == 2
        assert manager._accounts[account_id].auth_manager is not None

    @pytest.mark.asyncio
    async def test_failed_init_log_names_the_error(self, tmp_path, mock_list_models_response):
        """
        What it does: Every refresh attempt fails; init returns False.
        Purpose: The ERROR line names the exception chain instead of ending with ': '.
        """
        manager, account_id = await self._manager_with_expired_account(tmp_path)
        import ssl

        def eof():
            error = httpx.ConnectError("")
            error.__cause__ = ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
            return error

        clients = self._refresh_clients([eof() for _ in range(4)])
        with _capture_logs() as records:
            with patch("kiro.auth.httpx.AsyncClient", clients), \
                    patch("kiro.auth.asyncio.sleep", new_callable=AsyncMock), \
                    patch("kiro.account_manager.KiroHttpClient", return_value=self._models_client(mock_list_models_response)):
                success = await manager._initialize_account(account_id)

        assert success is False
        failures = [m for level, m in records if level == "ERROR" and m.startswith("Failed to initialize account")]
        assert len(failures) == 1
        assert failures[0].endswith("ConnectError <- SSLEOFError: EOF occurred in violation of protocol")
        assert "test_token" not in "\n".join(m for _, m in records)


# ==================================================================================================
# Runtime account changes (team account platform)
# ==================================================================================================


async def _sqlite_pool(tmp_path: Path, count: int) -> tuple:
    """
    Load a manager with ``count`` kiro-cli databases (distinct refresh tokens).

    Args:
        tmp_path: pytest temporary directory.
        count: Number of accounts.

    Returns:
        (manager, account ids in load order, database paths).
    """
    paths = [
        _make_kiro_db(tmp_path / f"pool{i}.sqlite3", refresh_token=f"rt-pool-{i}")
        for i in range(count)
    ]
    manager = await _load(tmp_path, [{"type": "sqlite", "path": str(p)} for p in paths])
    return manager, [str(p.resolve()) for p in paths], paths


class TestRuntimeAccountChanges:
    """add_account / remove_account / refresh_usage / reinitialize_account and the selection policy."""

    @pytest.mark.asyncio
    async def test_add_account_registers_sqlite_entry(self, tmp_path):
        """
        What it does: Adds a kiro-cli database to a loaded pool at runtime.
        Purpose: The id is the resolved path (as load_credentials computes it),
        the account gets an init lock, and credentials.json is never written.
        """
        manager, _, _ = await _sqlite_pool(tmp_path, 1)
        creds_before = (tmp_path / "credentials.json").read_bytes()
        (tmp_path / "sub").mkdir()
        new_db = _make_kiro_db(tmp_path / "sub" / ".." / "added.sqlite3", refresh_token="rt-added")
        entry = {
            "type": "sqlite",
            "path": str(new_db),
            "profile_arn": "arn:aws:codewhisperer:us-east-1:111122223333:profile/EXAMPLE",
            "region": "us-east-1",
            "api_region": "us-east-1",
        }

        account_id = await manager.add_account(entry)

        assert account_id == str((tmp_path / "added.sqlite3").resolve())
        assert account_id in manager._accounts
        assert manager.get_account(account_id) is manager._accounts[account_id]
        assert account_id in manager._init_locks
        assert manager.get_credentials_entry(account_id) == entry
        assert manager._dirty is True
        assert (tmp_path / "credentials.json").read_bytes() == creds_before
        assert not (tmp_path / "state.json").exists()

    @pytest.mark.asyncio
    async def test_add_account_rejects_bad_entries(self, tmp_path):
        """
        What it does: Tries every invalid entry kind.
        Purpose: Each raises ValueError and leaves the pool unchanged.
        """
        manager, ids, paths = await _sqlite_pool(tmp_path, 1)
        text_file = tmp_path / "notes.txt"
        text_file.write_text("not a database")
        no_auth_kv = tmp_path / "other.sqlite3"
        conn = sqlite3.connect(str(no_auth_kv))
        try:
            conn.execute("CREATE TABLE something (x TEXT)")
            conn.commit()
        finally:
            conn.close()
        same_token = _make_kiro_db(tmp_path / "copy.sqlite3", refresh_token="rt-pool-0")
        valid = _make_kiro_db(tmp_path / "valid.sqlite3", refresh_token="rt-valid")
        bad_entries = [
            {"type": "sqlite", "path": str(tmp_path / "missing.sqlite3")},
            {"type": "sqlite", "path": str(text_file)},
            {"type": "sqlite", "path": str(no_auth_kv)},
            {"type": "sqlite", "path": str(tmp_path)},
            {"type": "json", "path": str(valid)},
            {"type": "refresh_token", "refresh_token": "rt-x"},
            {"type": "sqlite"},
            {"type": "sqlite", "path": 5},
            {"type": "sqlite", "path": str(valid), "enabled": False},
            {"type": "sqlite", "path": str(valid), "region": 7},
            {"type": "sqlite", "path": str(paths[0])},
            {"type": "sqlite", "path": str(same_token)},
        ]

        for entry in bad_entries:
            with pytest.raises(ValueError):
                await manager.add_account(entry)

        assert list(manager._accounts) == ids
        assert len(manager._credentials_config) == 1
        with pytest.raises(ValueError):
            await manager.add_account(["sqlite", str(valid)])  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_add_account_rejects_second_identity_added_at_runtime(self, tmp_path):
        """
        What it does: Adds a DB, then a copy of it under another name.
        Purpose: Identities added at runtime are de-duplicated too.
        """
        manager, _, _ = await _sqlite_pool(tmp_path, 1)
        first = _make_kiro_db(tmp_path / "first.sqlite3", refresh_token="rt-new")
        copy = _make_kiro_db(tmp_path / "copy.sqlite3", refresh_token="rt-new")

        await manager.add_account({"type": "sqlite", "path": str(first)})
        with pytest.raises(ValueError, match="same Kiro login"):
            await manager.add_account({"type": "sqlite", "path": str(copy)})

    @pytest.mark.asyncio
    async def test_remove_account_cleans_indexes(self, tmp_path):
        """
        What it does: Removes the middle of three accounts.
        Purpose: Model lists, session bindings, init locks, identity index and the
        config entry forget it, and the sticky current account stays the same.
        """
        manager, ids, paths = await _sqlite_pool(tmp_path, 3)
        a, b, c = ids
        manager._model_to_accounts["m"] = ModelAccountList(accounts=[a, b, c])
        manager._model_to_accounts["only-b"] = ModelAccountList(accounts=[b])
        manager._session_accounts = {"s:b": (b, time.time()), "s:a": (a, time.time())}
        manager._current_account_index = 2  # c
        manager._dirty = False

        assert await manager.remove_account(b) is True

        assert list(manager._accounts) == [a, c]
        assert manager._model_to_accounts["m"].accounts == [a, c]
        assert manager._model_to_accounts["only-b"].accounts == []
        assert manager._session_accounts == {"s:a": manager._session_accounts["s:a"]}
        assert b not in manager._init_locks
        assert manager.get_credentials_entry(b) is None
        assert manager.get_account(b) is None
        assert list(manager._accounts)[manager._current_account_index] == c
        assert manager._dirty is True
        # The identity is free again: the same DB can be added back
        assert await manager.add_account({"type": "sqlite", "path": str(paths[1])}) == b
        assert await manager.remove_account("unknown") is False

    @pytest.mark.asyncio
    async def test_remove_current_account_resets_index(self, tmp_path):
        """
        What it does: Removes the sticky current account.
        Purpose: The index falls back to 0 instead of pointing past the end.
        """
        manager, ids, _ = await _sqlite_pool(tmp_path, 2)
        manager._current_account_index = 1

        await manager.remove_account(ids[1])

        assert manager._current_account_index == 0

    @pytest.mark.asyncio
    async def test_remove_folder_account_keeps_folder_entry(self, tmp_path):
        """
        What it does: Removes one file of a folder entry.
        Purpose: The folder entry still serves its other files.
        """
        folder = tmp_path / "accounts"
        folder.mkdir()
        first = _make_kiro_db(folder / "a.sqlite3", refresh_token="rt-a")
        second = _make_kiro_db(folder / "b.sqlite3", refresh_token="rt-b")
        manager = await _load(tmp_path, [{"type": "sqlite", "path": str(folder)}])

        await manager.remove_account(str(first.resolve()))

        assert list(manager._accounts) == [str(second.resolve())]
        assert manager.get_credentials_entry(str(second.resolve()))["path"] == str(folder)

    @pytest.mark.asyncio
    async def test_report_calls_for_removed_account_are_noops(self, tmp_path):
        """
        What it does: Calls every report method for an account removed mid-request.
        Purpose: In-flight requests finish without KeyError (Review Focus 3).
        """
        manager = _make_quota_manager(tmp_path, 2)
        await manager.remove_account("acc0")

        await manager.report_success("acc0", "m", session_key="s:x")
        await manager.report_failure("acc0", "m", ErrorType.RECOVERABLE, 429, None)
        await manager.report_failure("acc0", "m", ErrorType.RECOVERABLE, 400, None, is_quota_exceeded=True)
        await manager.handle_quota_exceeded("acc0")
        manager.record_credits("acc0", 1.0)
        manager.notify_auth_failure("acc0", "invalid_grant")

        assert list(manager._accounts) == ["acc1"]
        assert all(bound != "acc0" for bound, _ in manager._session_accounts.values())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scheduling", ["sticky", "balanced"])
    async def test_empty_pool_selection_returns_none(self, tmp_path, monkeypatch, scheduling):
        """
        What it does: Removes every account, then asks for one.
        Purpose: An empty pool returns None instead of dividing by zero.
        """
        monkeypatch.setattr("kiro.config.ACCOUNT_SCHEDULING", scheduling)
        manager = _make_quota_manager(tmp_path, 2)
        manager._current_account_index = 1
        for account_id in ("acc0", "acc1"):
            await manager.remove_account(account_id)

        assert manager._candidate_order("s:x") == []
        assert await manager.get_next_account("m") is None
        assert await manager.get_next_account("m", session_key="s:x") is None
        assert manager.get_first_eligible_account() is None

    @pytest.mark.asyncio
    async def test_selection_policy_applies_everywhere(self, tmp_path):
        """
        What it does: Installs policies that reject some accounts.
        Purpose: The multi-account loop, the single-account branch and the
        blocked-probe fallback all skip rejected accounts.
        """
        manager = _make_quota_manager(tmp_path, 2)
        manager.set_selection_policy(lambda account: account.id != "acc0")
        assert (await manager.get_next_account("m")).id == "acc1"

        manager.set_selection_policy(None)
        assert (await manager.get_next_account("m")).id == "acc0"

        single = _make_quota_manager(tmp_path, 1)
        single.set_selection_policy(lambda account: False)
        assert await single.get_next_account("m") is None

        blocked = _make_quota_manager(tmp_path, 2)
        now = time.time()
        for account_id, last_probe in (("acc0", now - 20), ("acc1", now - 10)):
            account = blocked._accounts[account_id]
            account.quota_state = QUOTA_BLOCKED
            account.last_probe_at = last_probe  # probe interval not passed
        blocked.set_selection_policy(lambda account: account.id != "acc0")
        picked = await blocked.get_next_account("m")
        assert picked.id == "acc1"
        assert blocked._accounts["acc0"].probe_in_flight is False
        blocked._accounts["acc1"].probe_in_flight = False
        blocked.set_selection_policy(lambda account: False)
        assert await blocked.get_next_account("m") is None
        assert blocked._accounts["acc0"].probe_in_flight is False
        assert blocked._accounts["acc1"].probe_in_flight is False

    @pytest.mark.asyncio
    async def test_selection_policy_runs_under_lock_without_taking_it(self, tmp_path):
        """
        What it does: Records the lock state while the policy runs.
        Purpose: The policy is called inside _select_candidate with the lock held.
        """
        manager = _make_quota_manager(tmp_path, 2)
        seen = []

        def policy(account: Account) -> bool:
            seen.append((account.id, manager._lock.locked()))
            return True

        manager.set_selection_policy(policy)
        await manager.get_next_account("m")

        assert seen == [("acc0", True)]

    @pytest.mark.asyncio
    async def test_get_first_eligible_account(self, tmp_path):
        """
        What it does: Asks for the first initialized account the policy accepts.
        Purpose: Native web search (Path A) honours the selection policy.
        """
        manager = _make_quota_manager(tmp_path, 3)
        manager._accounts["acc0"].auth_manager = None

        assert manager.get_first_eligible_account().id == "acc1"
        manager.set_selection_policy(lambda account: account.id != "acc1")
        assert manager.get_first_eligible_account().id == "acc2"
        manager.set_selection_policy(lambda account: False)
        assert manager.get_first_eligible_account() is None

    @pytest.mark.asyncio
    async def test_get_first_eligible_account_skips_retired_auth_managers(self, tmp_path):
        """
        What it does: acc0's auth manager is a real, retired KiroAuthManager; then acc1's
        is an object whose ``retired`` is True; acc2 keeps a plain Mock auth manager.
        Purpose: Native web search never gets an account whose credentials were replaced
        (its token calls would fail); a Mock's non-bool ``retired`` still counts as ready.
        """
        manager = _make_quota_manager(tmp_path, 3)
        manager._accounts["acc0"].auth_manager = _retired_auth_manager()

        assert manager.get_first_eligible_account().id == "acc1"
        manager._accounts["acc1"].auth_manager = MagicMock(retired=True)
        assert manager.get_first_eligible_account().id == "acc2"
        manager._accounts["acc2"].auth_manager = _retired_auth_manager()
        assert manager.get_first_eligible_account() is None

    @pytest.mark.asyncio
    async def test_refresh_usage_skips_a_retired_auth_manager(self, tmp_path):
        """
        What it does: Refreshes the usage of an account whose auth manager is a real,
        retired KiroAuthManager.
        Purpose: It counts as uninitialized: None, no query, no usage_query_failed flag
        and the snapshot unchanged; a live account is still queried.
        """
        manager = _make_quota_manager(tmp_path, 2)
        retired_account = manager._accounts["acc1"]
        retired_account.auth_manager = _retired_auth_manager()
        snapshot = _future_snapshot(10, 1000)
        fetch = AsyncMock(return_value=snapshot)

        with patch("kiro.account_manager.fetch_usage_limits", fetch):
            assert await manager.refresh_usage("acc1") is None
            assert await manager.refresh_usage("acc0") is snapshot

        fetch.assert_awaited_once_with(manager._accounts["acc0"].auth_manager)
        assert retired_account.usage_snapshot is None
        assert retired_account.usage_query_failed is False

    @pytest.mark.asyncio
    async def test_refresh_usage_applies_snapshot_and_survives_failure(self, tmp_path):
        """
        What it does: Refreshes one account's usage with a patched fetch.
        Purpose: A snapshot is stored; a failed query keeps the old one (balanced
        scheduling uses it) but sets usage_query_failed (Ruling R19); a later
        success clears it; unknown and uninitialized accounts are skipped without
        a query and without the flag.
        """
        manager = _make_quota_manager(tmp_path, 2)
        manager._accounts["acc1"].auth_manager = None
        account = manager._accounts["acc0"]
        snapshot = _future_snapshot(10, 1000)
        fetch = AsyncMock(return_value=snapshot)

        assert account.usage_query_failed is False
        with patch("kiro.account_manager.fetch_usage_limits", fetch):
            assert await manager.refresh_usage("acc0") is snapshot
        assert account.usage_snapshot is snapshot
        assert account.usage_query_failed is False
        fetch.assert_awaited_once_with(account.auth_manager)

        failing = AsyncMock(side_effect=UsageLimitsError("HTTP 403"))
        with patch("kiro.account_manager.fetch_usage_limits", failing):
            assert await manager.refresh_usage("acc0") is None
            assert await manager.refresh_usage("acc1") is None
            assert await manager.refresh_usage("missing") is None
        assert account.usage_snapshot is snapshot
        assert account.usage_query_failed is True
        assert manager._accounts["acc1"].usage_query_failed is False
        assert failing.await_count == 1

        fresh = _future_snapshot(20, 1000)
        with patch("kiro.account_manager.fetch_usage_limits", AsyncMock(return_value=fresh)):
            assert await manager.refresh_usage("acc0") is fresh
        assert account.usage_snapshot is fresh
        assert account.usage_query_failed is False

    @pytest.mark.asyncio
    async def test_usage_query_failed_is_set_by_poller_and_quota_paths(self, tmp_path):
        """
        What it does: Ruling R19: the poller pass and handle_quota_exceeded fail their queries.
        Purpose: Both set usage_query_failed and keep the snapshot; a successful
        query on either path clears it; the flag is never written to state.json.
        """
        manager = _make_quota_manager(tmp_path, 2)
        old = _future_snapshot(10, 1000)
        for account in manager._accounts.values():
            account.usage_snapshot = old
        failing = AsyncMock(side_effect=UsageLimitsError("HTTP 500"))

        with patch("kiro.account_manager.fetch_usage_limits", failing), \
                patch("kiro.account_manager.asyncio.sleep", AsyncMock()):
            await manager._poll_usage_once(set())
            await manager.report_failure("acc1", "m", ErrorType.RECOVERABLE, 400, None,
                                         is_quota_exceeded=True)
            await manager.handle_quota_exceeded("acc1")

        for account in manager._accounts.values():
            assert account.usage_snapshot is old
            assert account.usage_query_failed is True
        assert manager._accounts["acc1"].quota_state == QUOTA_BLOCKED

        fresh = _future_snapshot(20, 1000)
        ok = AsyncMock(return_value=fresh)
        with patch("kiro.account_manager.fetch_usage_limits", ok):
            await manager.report_failure("acc1", "m", ErrorType.RECOVERABLE, 400, None,
                                         is_quota_exceeded=True)
            await manager.handle_quota_exceeded("acc1")
        assert manager._accounts["acc1"].usage_query_failed is False
        with patch("kiro.account_manager.fetch_usage_limits", ok), \
                patch("kiro.account_manager.asyncio.sleep", AsyncMock()):
            await manager._poll_usage_once(set())
        assert manager._accounts["acc0"].usage_query_failed is False

        manager._accounts["acc0"].usage_query_failed = True
        await manager._save_state()
        saved = json.loads((tmp_path / "state.json").read_text())
        assert "usage_query_failed" not in json.dumps(saved)

    @pytest.mark.asyncio
    async def test_add_account_maps_os_errors_to_value_error(self, tmp_path):
        """
        What it does: Ruling R20: the file check raises PermissionError (unreadable path).
        Purpose: add_account raises ValueError with a safe message, never OSError.
        """
        manager, _, _ = await _sqlite_pool(tmp_path, 1)
        target = _make_kiro_db(tmp_path / "locked.sqlite3", refresh_token="rt-locked")
        original = Path.is_file

        def is_file(path):
            if path.name == "locked.sqlite3":
                raise PermissionError(13, "Permission denied")
            return original(path)

        with patch.object(Path, "is_file", is_file):
            with pytest.raises(ValueError, match="cannot be read") as exc_info:
                await manager.add_account({"type": "sqlite", "path": str(target)})

        assert not isinstance(exc_info.value, OSError)
        assert str(target.resolve()) not in manager._accounts

    @pytest.mark.asyncio
    async def test_add_account_cancelled_during_file_check_waits_for_the_thread(self, tmp_path):
        """
        What it does: cancels add_account() while its file check is blocked in a worker thread.
        Purpose: the cancellation is raised only after the thread has ended (so the caller can
        delete the file, which Windows refuses while it is open), and nothing is added.
        """
        manager, _, _ = await _sqlite_pool(tmp_path, 1)
        target = _make_kiro_db(tmp_path / "added.sqlite3", refresh_token="rt-cancelled")
        started, release = threading.Event(), threading.Event()
        events = []
        real_inspect = account_manager_module._inspect_runtime_db

        def blocked_inspect(path):
            started.set()
            release.wait(5)
            try:
                return real_inspect(path)
            finally:
                events.append("check ended")

        with patch("kiro.account_manager._inspect_runtime_db", side_effect=blocked_inspect):
            task = asyncio.create_task(manager.add_account({"type": "sqlite", "path": str(target)}))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            ended_early = task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            events.append("cancellation raised")

        assert ended_early is False
        assert events == ["check ended", "cancellation raised"]
        assert str(target.resolve()) not in manager._accounts

    @pytest.mark.asyncio
    async def test_add_account_maps_sqlite_open_errors_to_value_error(self, tmp_path):
        """
        What it does: SQLite cannot open the database (OperationalError), as for a locked
        or unreadable file.
        Purpose: add_account raises the same "cannot be read" ValueError as for an
        OSError, with SQLite's reason, instead of "not a kiro-cli database".
        """
        manager, _, _ = await _sqlite_pool(tmp_path, 1)
        target = _make_kiro_db(tmp_path / "locked.sqlite3", refresh_token="rt-locked")
        real_open = account_manager_module._open_readonly

        def open_readonly(path):
            if Path(path).name == "locked.sqlite3":
                raise sqlite3.OperationalError("unable to open database file")
            return real_open(path)

        with patch.object(account_manager_module, "_open_readonly", open_readonly):
            with pytest.raises(ValueError, match="cannot be read") as exc_info:
                await manager.add_account({"type": "sqlite", "path": str(target)})

        assert "(unable to open database file)" in str(exc_info.value)
        assert not isinstance(exc_info.value, sqlite3.Error)
        assert str(target.resolve()) not in manager._accounts

    def test_has_auth_kv_table_raises_only_when_sqlite_cannot_read(self, tmp_path):
        """
        What it does: Checks a kiro-cli database, a text file, a database without
        auth_kv and a path SQLite cannot open.
        Purpose: A file that is not a kiro-cli database is False; a file SQLite
        cannot open raises sqlite3.OperationalError (so callers report it as
        unreadable) and is never created.
        """
        db = _make_kiro_db(tmp_path / "a.sqlite3", refresh_token="rt-1")
        text = tmp_path / "notes.txt"
        text.write_text("not a database")
        no_table = tmp_path / "other.sqlite3"
        conn = sqlite3.connect(str(no_table))
        try:
            conn.execute("CREATE TABLE something (x TEXT)")
            conn.commit()
        finally:
            conn.close()
        missing = tmp_path / "missing.sqlite3"

        assert account_manager_module._has_auth_kv_table(db) is True
        assert account_manager_module._has_auth_kv_table(text) is False
        assert account_manager_module._has_auth_kv_table(no_table) is False
        with pytest.raises(sqlite3.OperationalError):
            account_manager_module._has_auth_kv_table(missing)
        assert not missing.exists()

    @pytest.mark.asyncio
    async def test_remove_account_survives_unresolvable_entry(self, tmp_path):
        """
        What it does: Ruling R20: resolving the account's credentials entry raises PermissionError.
        Purpose: The entry counts as not matching (DEBUG), and the removal still
        completes: account, model lists, sessions, init lock and identity are gone.
        """
        manager, ids, paths = await _sqlite_pool(tmp_path, 2)
        a, b = ids
        manager._model_to_accounts["m"] = ModelAccountList(accounts=[a, b])
        manager._session_accounts = {"s:a": (a, time.time())}
        original = Path.resolve

        def resolve(path, *args, **kwargs):
            if path.name == paths[0].name:
                raise PermissionError(13, "Permission denied")
            return original(path, *args, **kwargs)

        with _capture_logs() as logs, patch.object(Path, "resolve", resolve):
            assert await manager.remove_account(a) is True

        assert list(manager._accounts) == [b]
        assert manager._model_to_accounts["m"].accounts == [b]
        assert manager._session_accounts == {}
        assert a not in manager._init_locks
        assert manager.account_with_identity(_expected_key("rt-pool-0")) is None
        assert any(level == "DEBUG" and "could not be checked" in m for level, m in logs)
        assert manager.get_credentials_entry(b)["path"] == str(paths[1])

    @pytest.mark.asyncio
    async def test_refresh_usage_runs_fetch_outside_lock(self, tmp_path):
        """
        What it does: Records the lock state during the usage query.
        Purpose: No network I/O under self._lock.
        """
        manager = _make_quota_manager(tmp_path, 1)
        held = []

        async def fetch(auth_manager):
            held.append(manager._lock.locked())
            return _future_snapshot(1, 10)

        with patch("kiro.account_manager.fetch_usage_limits", side_effect=fetch):
            await manager.refresh_usage("acc0")

        assert held == [False]

    @pytest.mark.asyncio
    async def test_refresh_usage_for_account_removed_during_query(self, tmp_path):
        """
        What it does: The account is removed while its usage query runs.
        Purpose: The result is dropped instead of raising KeyError.
        """
        manager = _make_quota_manager(tmp_path, 2)

        async def fetch(auth_manager):
            await manager.remove_account("acc0")
            return _future_snapshot(1, 10)

        with patch("kiro.account_manager.fetch_usage_limits", side_effect=fetch):
            assert await manager.refresh_usage("acc0") is None

    @pytest.mark.asyncio
    async def test_mark_usage_query_failed_sets_the_flag_under_the_lock(self, tmp_path):
        """
        What it does: Marks one account's usage query as failed, then an account that
        is not in the pool.
        Purpose: The flag is set as a failed poll sets it (snapshot kept, under the
        lock); an account outside the pool is ignored without raising.
        """
        manager = _make_quota_manager(tmp_path, 2)
        account = manager._accounts["acc0"]
        snapshot = _future_snapshot(10, 1000)
        account.usage_snapshot = snapshot
        outsider = Account(id="missing", auth_manager=MagicMock())

        await manager.mark_usage_query_failed(account)
        await manager.mark_usage_query_failed(outsider)

        assert account.usage_query_failed is True
        assert account.usage_snapshot is snapshot
        assert outsider.usage_query_failed is False
        assert manager._accounts["acc1"].usage_query_failed is False
        assert manager._lock.locked() is False

    @pytest.mark.asyncio
    async def test_mark_usage_query_failed_skips_a_re_added_account(self, tmp_path):
        """
        What it does: The account a failed query was for is removed, and an account
        with the same id joins the pool; then the stale failure is recorded.
        Purpose: The flag is guarded by identity, as in refresh_usage, so the new
        account is not kept out by a query it never made.
        """
        manager = _make_quota_manager(tmp_path, 2)
        stale = manager._accounts["acc0"]
        await manager.remove_account("acc0")
        fresh = Account(id="acc0", auth_manager=MagicMock())
        manager._accounts["acc0"] = fresh

        await manager.mark_usage_query_failed(stale)

        assert fresh.usage_query_failed is False
        assert stale.usage_query_failed is False

    @pytest.mark.asyncio
    async def test_reinitialize_account_runs_initialize_again(self, tmp_path):
        """
        What it does: Reinitializes an initialized account with failures.
        Purpose: Auth, cache and resolver are cleared and failures reset before
        _initialize_account runs again, under the account's init lock.
        """
        manager = _make_quota_manager(tmp_path, 2)
        account = manager._accounts["acc0"]
        account.model_cache = MagicMock()
        account.model_resolver = MagicMock()
        account.failures = 3
        seen = []

        async def fake_init(account_id: str) -> bool:
            seen.append((
                account_id, account.auth_manager, account.model_cache, account.model_resolver,
                account.failures, manager._init_locks[account_id].locked(),
            ))
            account.auth_manager = MagicMock()
            return True

        with patch.object(manager, "_initialize_account", side_effect=fake_init):
            assert await manager.reinitialize_account("acc0") is True
            assert await manager.reinitialize_account("missing") is False

        assert seen == [("acc0", None, None, None, 0, True)]
        assert account.auth_manager is not None

    @pytest.mark.asyncio
    async def test_initialize_failure_notifies_listener_with_error_code(self, tmp_path):
        """
        What it does: Initialization fails because the refresh returns invalid_grant.
        Purpose: The auth-failure listener receives the account id and OIDC code;
        a listener error is logged and swallowed.
        """
        test_json = tmp_path / "expired.json"
        test_json.write_text(json.dumps({
            "refreshToken": "revoked-token",
            "accessToken": "old_access",
            "expiresAt": "2000-01-01T00:00:00.000Z",
            "region": "us-east-1",
        }))
        manager = await _load(tmp_path, [{"type": "json", "path": str(test_json)}])
        account_id = str(test_json.resolve())
        request = httpx.Request("POST", "https://prod.us-east-1.auth.desktop.kiro.dev/refreshToken")

        def refresh_client(*args, **kwargs):
            client = AsyncMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=None)
            client.post = AsyncMock(
                return_value=httpx.Response(400, json={"error": "invalid_grant"}, request=request)
            )
            return client

        calls = []
        manager.set_auth_failure_listener(lambda pool_id, code: calls.append((pool_id, code)))
        with patch("kiro.auth.httpx.AsyncClient", side_effect=refresh_client):
            assert await manager._initialize_account(account_id) is False
        assert calls == [(account_id, "invalid_grant")]

        def broken(pool_id, code):
            raise RuntimeError("no running event loop")

        manager.set_auth_failure_listener(broken)
        with _capture_logs() as logs, patch("kiro.auth.httpx.AsyncClient", side_effect=refresh_client):
            assert await manager._initialize_account(account_id) is False
        assert any(level == "WARNING" and "auth-failure listener" in m for level, m in logs)

        manager.set_auth_failure_listener(None)
        manager.notify_auth_failure(account_id, "invalid_grant")  # no listener: no-op

    @pytest.mark.asyncio
    async def test_account_removed_during_initialization_is_discarded(self, tmp_path, mock_list_models_response):
        """
        What it does: The account is removed while its initialization runs.
        Purpose: Initialization does not resurrect it in the model index.
        """
        manager, ids, _ = await _sqlite_pool(tmp_path, 2)
        target = ids[0]

        async def token():
            await manager.remove_account(target)
            return "access"

        auth_manager = MagicMock()
        auth_manager.get_access_token = AsyncMock(side_effect=token)
        auth_manager.profile_arn = None
        auth_manager.models_host = "https://q.us-east-1.amazonaws.com"
        models_client = AsyncMock()
        response = Mock(status_code=200)
        response.json.return_value = mock_list_models_response
        models_client.request_with_retry = AsyncMock(return_value=response)

        with patch("kiro.account_manager.KiroAuthManager", return_value=auth_manager), \
                patch("kiro.account_manager.KiroHttpClient", return_value=models_client):
            assert await manager._initialize_account(target) is False

        assert all(target not in mal.accounts for mal in manager._model_to_accounts.values())
        assert target not in manager._accounts

    @pytest.mark.asyncio
    @pytest.mark.parametrize("readded", [False, True], ids=["removed", "removed-and-readded"])
    async def test_model_refresh_for_removed_account_writes_no_index(self, tmp_path, readded):
        """
        What it does: #76: the account is removed (and, in one case, the same file added
        back as a new Account) while its TTL model refresh fetches the catalog.
        Purpose: The refresh writes nothing for the old Account object: the id is not
        put back into the model index and neither the old nor the new object gets a
        refresh time.
        """
        manager, ids, paths = await _sqlite_pool(tmp_path, 2)
        target, other = ids
        account = manager._accounts[target]
        account.auth_manager = MagicMock(profile_arn=None, models_host="https://q.example.com")
        account.model_cache = MagicMock(update=AsyncMock())
        account.model_resolver = MagicMock(get_available_models=Mock(return_value=["fresh-model"]))
        account.models_cached_at = 1.0
        manager._model_to_accounts["m"] = ModelAccountList(accounts=[target, other])

        async def catalog(**kwargs):
            await manager.remove_account(target)
            if readded:
                await manager.add_account({"type": "sqlite", "path": str(paths[0])})
            response = Mock(status_code=200)
            response.json.return_value = {"models": [{"modelId": "fresh-model"}]}
            return response

        models_client = AsyncMock()
        models_client.request_with_retry = AsyncMock(side_effect=catalog)
        with patch("kiro.account_manager.KiroHttpClient", return_value=models_client):
            await manager._refresh_account_models(target)

        assert all(target not in mal.accounts for mal in manager._model_to_accounts.values())
        assert account.models_cached_at == 1.0
        if readded:
            assert manager._accounts[target] is not account
            assert manager._accounts[target].models_cached_at == 0.0
        else:
            assert target not in manager._accounts
        models_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reinitialize_account_refreshes_identity(self, tmp_path):
        """
        What it does: The account's file gets a new login (kiro-cli re-login), then it is reinitialized.
        Purpose: De-duplication uses the new login, so a copy of the new DB is refused
        and the old login is free again.
        """
        manager, ids, paths = await _sqlite_pool(tmp_path, 1)
        conn = sqlite3.connect(str(paths[0]))
        conn.execute(
            "UPDATE auth_kv SET value = ? WHERE key = 'kirocli:social:token'",
            (json.dumps({"access_token": "access", "refresh_token": "rt-relogin"}),),
        )
        conn.commit()
        conn.close()
        copy = _make_kiro_db(tmp_path / "copy.sqlite3", refresh_token="rt-relogin")
        old_login = _make_kiro_db(tmp_path / "old.sqlite3", refresh_token="rt-pool-0")

        with patch.object(manager, "_initialize_account", AsyncMock(return_value=True)):
            await manager.reinitialize_account(ids[0])

        with pytest.raises(ValueError, match="same Kiro login"):
            await manager.add_account({"type": "sqlite", "path": str(copy)})
        assert await manager.add_account({"type": "sqlite", "path": str(old_login)})
        assert manager.account_with_identity(_expected_key("rt-relogin")) == ids[0]


# Runs in a clean interpreter. kiro/__init__.py imports the OpenAI routes, which
# load kiro.platform, so the package object is stubbed: only account_manager's
# own imports run. Prints the kiro.platform modules loaded by importing
# kiro.account_manager, then (as a control) after importing kiro.platform.store.
_PLATFORM_FREE_PROBE = r"""
import json
import sys
import types
from pathlib import Path

package = types.ModuleType("kiro")
package.__path__ = [str(Path(sys.argv[1]) / "kiro")]
sys.modules["kiro"] = package


def platform_modules():
    return sorted(m for m in sys.modules if m == "kiro.platform" or m.startswith("kiro.platform."))


import kiro.account_manager

after_manager = platform_modules()
helper_loaded = "kiro.async_utils" in sys.modules
import kiro.platform.store

print("PROBE=" + json.dumps({
    "after_manager": after_manager,
    "helper_loaded": helper_loaded,
    "manager_file": kiro.account_manager.__file__,
    "control": platform_modules(),
}))
"""


class TestAccountManagerImports:
    """kiro.account_manager does not depend on the team platform package."""

    def test_import_loads_no_platform_module(self, tmp_path):
        """
        What it does: imports kiro.account_manager in a sandboxed subprocess (no dotenv,
        HOME and every path in a temp directory) and lists the kiro.platform modules loaded.
        Purpose: none are loaded by the account manager's own imports (wait_done comes from
        kiro.async_utils); the control import of kiro.platform.store shows the probe would
        notice one.
        """
        import os
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[2]
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHON_DOTENV_DISABLED": "1",
            "ACCOUNTS_CONFIG_FILE": str(tmp_path / "credentials.json"),
            "ACCOUNTS_STATE_FILE": str(tmp_path / "state.json"),
            "OBSERVABILITY_JSONL_ENABLED": "false",
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
        }
        if os.name == "nt":
            env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")

        result = subprocess.run(
            [sys.executable, "-I", "-c", _PLATFORM_FREE_PROBE, str(repo_root)], cwd=tmp_path,
            env=env, capture_output=True, text=True, timeout=120,
        )

        assert result.returncode == 0, result.stderr[-2000:]
        (line,) = [l for l in result.stdout.splitlines() if l.startswith("PROBE=")]
        probe = json.loads(line[len("PROBE="):])
        assert probe["after_manager"] == []
        assert probe["helper_loaded"] is True
        assert Path(probe["manager_file"]).resolve() == repo_root / "kiro" / "account_manager.py"
        assert probe["control"] == ["kiro.platform", "kiro.platform.store"]
        assert sorted(p.name for p in tmp_path.iterdir()) == []
