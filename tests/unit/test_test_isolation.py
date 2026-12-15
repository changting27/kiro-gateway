# -*- coding: utf-8 -*-

"""
Tests for the test-suite isolation set up in tests/conftest.py.

The suite must never read or write real credentials or real configuration,
whatever order the tests run in. These tests check the environment overrides,
the protected-path guard, and the kiro.config restore fixture.
"""

import importlib
import os
from pathlib import Path

import pytest


class TestIsolationEnvironmentSuccess:
    """The process environment points every credential source at the sandbox."""

    def test_real_credential_sources_are_removed(self) -> None:
        """
        What it does: Checks the credential environment variables.
        Purpose: No real kiro-cli DB, credentials file or refresh token reaches the app.
        """
        # Assert
        for name in ("KIRO_CLI_DB_FILE", "KIRO_CREDS_FILE", "REFRESH_TOKEN"):
            assert name not in os.environ, f"{name} must not be set during tests"
        assert os.environ["ACCOUNT_SYSTEM"] == "false"
        assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"

    def test_account_files_point_into_sandbox(self, isolation_guard) -> None:
        """
        What it does: Checks ACCOUNTS_CONFIG_FILE / ACCOUNTS_STATE_FILE.
        Purpose: Both live inside the per-session sandbox, not the repository.
        """
        # Arrange
        sandbox = isolation_guard["sandbox"]

        # Assert
        for name in ("ACCOUNTS_CONFIG_FILE", "ACCOUNTS_STATE_FILE"):
            assert Path(os.environ[name]).parent == sandbox

    def test_working_directory_is_sandbox(self, isolation_guard) -> None:
        """
        What it does: Checks the working directory.
        Purpose: Relative defaults (.env, credentials.json, debug_logs) resolve inside the sandbox.
        """
        # Assert
        assert Path.cwd().resolve().is_relative_to(isolation_guard["sandbox"])


class TestConfigReloadEdgeCases:
    """Reloading kiro.config must not reach real configuration."""

    def test_reload_keeps_sandbox_paths_and_single_account_mode(self, isolation_guard) -> None:
        """
        What it does: Reloads kiro.config the way several config tests do.
        Purpose: The reload re-reads the environment, not the developer's .env,
                 so it cannot enable the account system or point at real files.
        """
        # Arrange
        import kiro.config as config_module

        # Act
        importlib.reload(config_module)

        # Assert
        print(f"ACCOUNTS_CONFIG_FILE={config_module.ACCOUNTS_CONFIG_FILE}")
        assert config_module.ACCOUNT_SYSTEM is False
        assert config_module.KIRO_CLI_DB_FILE == ""
        assert config_module.KIRO_CREDS_FILE == ""
        assert config_module.REFRESH_TOKEN == ""
        assert Path(config_module.ACCOUNTS_CONFIG_FILE).parent == isolation_guard["sandbox"]
        assert Path(config_module.ACCOUNTS_STATE_FILE).parent == isolation_guard["sandbox"]

    def test_reload_effects_are_undone_after_test_part_one(self) -> None:
        """
        What it does: Reloads kiro.config with a changed setting.
        Purpose: Paired with part two; the restore fixture must undo this.
        """
        # Arrange
        import kiro.config as config_module

        # Act
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("TRUNCATION_RECOVERY", "false")
            importlib.reload(config_module)

        # Assert
        assert config_module.TRUNCATION_RECOVERY is False

    def test_reload_effects_are_undone_after_test_part_two(self) -> None:
        """
        What it does: Reads the setting changed in part one.
        Purpose: When run after part one, the original value is back.
        """
        # Arrange
        import kiro.config as config_module

        # Assert
        assert config_module.TRUNCATION_RECOVERY is True


class TestPlatformIsolation:
    """The team platform data directory never points at real state."""

    def test_platform_data_dir_points_to_sandbox(self) -> None:
        """
        What it does: Reads PLATFORM_DATA_DIR from the loaded kiro.config.
        Purpose: Platform tests write only inside the per-session sandbox.
        """
        # Arrange
        import kiro.config as config_module

        # Assert
        assert config_module.PLATFORM_DATA_DIR.startswith(os.environ["KIRO_TEST_SANDBOX"])

    @pytest.mark.parametrize(
        "relative",
        [
            ".local/state/kiro-gateway/platform/platform.db",
            "AppData/Local/kiro-gateway/platform/platform.db",
        ],
    )
    def test_real_platform_dir_is_protected(self, isolation_guard, relative: str) -> None:
        """
        What it does: Classifies the real platform data locations.
        Purpose: No test can open the owner's real platform database.
        """
        # Arrange
        path = str(Path.home() / relative)

        # Act & Assert
        assert isolation_guard["is_protected_path"](path)


class TestProtectedPathGuardErrors:
    """The audit-hook guard blocks every access to real credentials and configuration."""

    @pytest.mark.parametrize(
        "relative",
        [
            ".local/share/kiro-cli/data.sqlite3",
            "AppData/Local/kiro-cli/data.sqlite3",
            ".kiro-accounts/example/kiro-cli/data.sqlite3",
            ".aws/sso/cache/example.json",
            ".kiro/settings.json",
        ],
    )
    def test_home_credential_paths_are_protected(self, isolation_guard, relative: str) -> None:
        """
        What it does: Classifies credential paths under the home directory.
        Purpose: Every known credential location is protected.
        """
        # Arrange
        path = os.path.realpath(isolation_guard["home"] / relative)

        # Act & Assert
        assert isolation_guard["is_protected_path"](path)

    @pytest.mark.parametrize(
        "name",
        [".env", ".env.bak.20990101000000", "credentials.json", "credentials.json.bak", "state.json"],
    )
    def test_repository_config_files_are_protected(self, isolation_guard, name: str) -> None:
        """
        What it does: Classifies configuration files in the repository root.
        Purpose: The real .env, credentials.json, state.json and their backups are protected.
        """
        # Arrange
        path = str(isolation_guard["repo_root"] / name)

        # Act & Assert
        assert isolation_guard["is_protected_path"](path)

    @pytest.mark.parametrize(
        "name",
        [".env.example", "main.py", "requirements.txt"],
    )
    def test_ordinary_repository_files_are_not_protected(self, isolation_guard, name: str) -> None:
        """
        What it does: Classifies ordinary repository files.
        Purpose: The guard does not block files tests legitimately read.
        """
        # Arrange
        path = str(isolation_guard["repo_root"] / name)

        # Act & Assert
        assert not isolation_guard["is_protected_path"](path)

    def test_similar_names_outside_repository_root_are_not_protected(self, isolation_guard, tmp_path) -> None:
        """
        What it does: Classifies test files named like real config files.
        Purpose: Tests can still create credentials.json / state.json in tmp_path.
        """
        # Act & Assert
        assert not isolation_guard["is_protected_path"](str(tmp_path / "credentials.json"))
        assert not isolation_guard["is_protected_path"](str(tmp_path / "state.json"))
        assert not isolation_guard["is_protected_path"](str(isolation_guard["sandbox"] / "state.json"))

    def test_open_on_protected_path_raises_before_touching_disk(self, isolation_guard) -> None:
        """
        What it does: Opens a non-existent file inside a protected directory.
        Purpose: The audit hook raises PermissionError before the OS sees the call,
                 so nothing is created; the violation is recorded.
        """
        # Arrange
        probe = isolation_guard["home"] / ".kiro-accounts" / "isolation-probe-does-not-exist" / "x.sqlite3"
        violations = isolation_guard["violations"]
        before = len(violations)

        # Act
        try:
            with pytest.raises(PermissionError, match="test isolation"):
                open(probe, "w", encoding="utf-8")
            recorded = violations[before:]
        finally:
            # This violation is intentional; keep it from failing the session.
            del violations[before:]

        # Assert
        assert len(recorded) == 1
        assert str(probe.parent.parent) in recorded[0]

    def test_sqlite_connect_on_protected_path_raises(self, isolation_guard) -> None:
        """
        What it does: Connects sqlite3 to a protected kiro-cli database path.
        Purpose: This is the exact call that wrote fake tokens into a real DB.
        """
        # Arrange
        import sqlite3

        probe = isolation_guard["home"] / ".local" / "share" / "kiro-cli" / "isolation-probe.sqlite3"
        violations = isolation_guard["violations"]
        before = len(violations)

        # Act
        try:
            with pytest.raises(PermissionError, match="test isolation"):
                sqlite3.connect(str(probe))
        finally:
            del violations[before:]

    def test_rename_onto_protected_path_raises(self, isolation_guard, tmp_path) -> None:
        """
        What it does: Renames a temp file onto the real state.json path.
        Purpose: Atomic-save code (write temp, then rename) cannot replace a real file.
        """
        # Arrange
        source = tmp_path / "state.json.tmp"
        source.write_text("{}", encoding="utf-8")
        target = isolation_guard["repo_root"] / "state.json"
        violations = isolation_guard["violations"]
        before = len(violations)

        # Act
        try:
            with pytest.raises(PermissionError, match="test isolation"):
                os.replace(source, target)
        finally:
            del violations[before:]

        # Assert
        assert source.exists()
