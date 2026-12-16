# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.settings.

Covers the config-backed PlatformSettings object and the startup validation
that rejects an unsafe or incomplete platform configuration.
"""

import dataclasses
from pathlib import Path

import pytest

from kiro.config import DEFAULT_PROXY_API_KEY
from kiro.platform.settings import PlatformSettings, host_name, validate_platform_settings


def _errors(tmp_path: Path, *, account_system: bool = True, **overrides) -> list:
    """Validate test settings with overrides and return the error list."""
    settings = PlatformSettings.for_tests(tmp_path, **overrides)
    return validate_platform_settings(settings, account_system=account_system)


class TestPlatformSettingsSuccess:
    """PlatformSettings construction."""

    def test_for_tests_configures_device_login(self, tmp_path) -> None:
        """
        What it does: Builds settings with for_tests.
        Purpose: Fixtures use fictional values and device login is configured.
        """
        settings = PlatformSettings.for_tests(tmp_path)

        assert settings.data_dir == tmp_path
        assert settings.device_login_configured is True
        assert settings.default_concurrency == 24  # the PLATFORM_DEFAULT_CONCURRENCY default
        assert settings.proxy_api_key == "test_proxy_key_12345"

    def test_for_tests_applies_overrides(self, tmp_path) -> None:
        """
        What it does: Passes overrides to for_tests.
        Purpose: Tests can vary a single field.
        """
        settings = PlatformSettings.for_tests(tmp_path, default_concurrency=9)

        assert settings.default_concurrency == 9

    def test_settings_are_frozen(self, tmp_path) -> None:
        """
        What it does: Tries to assign to a field.
        Purpose: Settings cannot change after startup validation.
        """
        settings = PlatformSettings.for_tests(tmp_path)

        with pytest.raises(dataclasses.FrozenInstanceError):
            settings.team_mode = True  # type: ignore[misc]

    def test_from_config_reads_config_at_call_time(self, monkeypatch, tmp_path) -> None:
        """
        What it does: Patches kiro.config attributes, then calls from_config.
        Purpose: Tests that patch kiro.config see their values.
        """
        import kiro.config as config

        monkeypatch.setattr(config, "PLATFORM_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(config, "PLATFORM_ADMIN_SECRET", "x" * 20)
        monkeypatch.setattr(config, "PLATFORM_DEFAULT_CONCURRENCY", 5)
        monkeypatch.setattr(config, "PLATFORM_TEAM_MODE", True)

        settings = PlatformSettings.from_config()

        assert settings.data_dir == tmp_path / "data"
        assert settings.admin_secret == "x" * 20
        assert settings.default_concurrency == 5
        assert settings.team_mode is True

    def test_from_config_expands_home(self, monkeypatch) -> None:
        """
        What it does: Sets a data dir starting with ~.
        Purpose: The user home is expanded.
        """
        import kiro.config as config

        monkeypatch.setattr(config, "PLATFORM_DATA_DIR", "~/kg-platform")

        assert "~" not in str(PlatformSettings.from_config().data_dir)

    @pytest.mark.parametrize(
        "values, expected",
        [
            (("", "", ""), False),
            (("https://example-org.awsapps.com/start", "us-east-1", ""), False),
            (("https://example-org.awsapps.com/start", "us-east-1", "arn"), True),
        ],
    )
    def test_device_login_configured(self, tmp_path, values, expected) -> None:
        """
        What it does: Varies the three SSO values.
        Purpose: Device login needs all three.
        """
        start, region, arn = values
        settings = PlatformSettings.for_tests(
            tmp_path, sso_start_url=start, sso_region=region, profile_arn=arn
        )

        assert settings.device_login_configured is expected


class TestValidatePlatformSettings:
    """Startup validation messages."""

    def test_valid_settings_have_no_errors(self, tmp_path) -> None:
        """
        What it does: Validates the fictional test settings.
        Purpose: A complete configuration passes.
        """
        assert _errors(tmp_path) == []

    def test_account_system_off(self, tmp_path) -> None:
        """
        What it does: Validates with the account system off.
        Purpose: The platform requires ACCOUNT_SYSTEM=true.
        """
        errors = _errors(tmp_path, account_system=False)

        assert any("requires ACCOUNT_SYSTEM=true" in e for e in errors)

    def test_short_admin_secret(self, tmp_path) -> None:
        """
        What it does: Uses a 15 character admin secret.
        Purpose: Weak admin secrets are rejected.
        """
        errors = _errors(tmp_path, admin_secret="a" * 15)

        assert any("at least 16 characters" in e for e in errors)

    def test_sixteen_character_admin_secret_is_accepted(self, tmp_path) -> None:
        """
        What it does: Uses a 16 character admin secret.
        Purpose: The minimum length is inclusive.
        """
        assert _errors(tmp_path, admin_secret="a" * 16) == []

    def test_empty_admin_secret(self, tmp_path) -> None:
        """
        What it does: Uses an empty admin secret.
        Purpose: The admin secret is always required.
        """
        errors = _errors(tmp_path, admin_secret="")

        assert any("at least 16 characters" in e for e in errors)

    def test_admin_secret_equal_to_proxy_key(self, tmp_path) -> None:
        """
        What it does: Reuses the proxy key as the admin secret.
        Purpose: The two credentials must be independent.
        """
        key = "k" * 20
        errors = _errors(tmp_path, admin_secret=key, proxy_api_key=key)

        assert any("must differ from PROXY_API_KEY" in e for e in errors)

    def test_default_proxy_key(self, tmp_path) -> None:
        """
        What it does: Uses the built-in fallback proxy key.
        Purpose: A team platform must not run on the published default.
        """
        errors = _errors(tmp_path, proxy_api_key=DEFAULT_PROXY_API_KEY)

        assert any("Set PROXY_API_KEY" in e for e in errors)

    def test_builder_id_start_url(self, tmp_path) -> None:
        """
        What it does: Uses the Builder ID start URL.
        Purpose: Builder ID is not an IAM Identity Center directory.
        """
        errors = _errors(tmp_path, sso_start_url="https://view.awsapps.com/start")

        assert any("Builder ID is not supported" in e for e in errors)

    @pytest.mark.parametrize(
        "url",
        ["http://example-org.awsapps.com/start", "https://example.com/start"],
    )
    def test_bad_start_url(self, tmp_path, url: str) -> None:
        """
        What it does: Uses a non-https or non-awsapps start URL.
        Purpose: Only IAM Identity Center start URLs are accepted.
        """
        errors = _errors(tmp_path, sso_start_url=url)

        assert any("IAM Identity Center start URL" in e for e in errors)

    def test_only_start_url_set(self, tmp_path) -> None:
        """
        What it does: Sets the start URL but not region or ARN.
        Purpose: The SSO trio must be set together.
        """
        errors = _errors(tmp_path, sso_region="", profile_arn="")

        assert len([e for e in errors if "together" in e]) == 1

    def test_all_sso_values_empty_is_valid(self, tmp_path) -> None:
        """
        What it does: Clears the whole SSO trio.
        Purpose: Device login is optional.
        """
        assert _errors(tmp_path, sso_start_url="", sso_region="", profile_arn="") == []

    def test_bad_region(self, tmp_path) -> None:
        """
        What it does: Uses the malformed region useast1.
        Purpose: Typos in the region are caught at startup.
        """
        errors = _errors(tmp_path, sso_region="useast1")

        assert any("PLATFORM_SSO_REGION" in e for e in errors)

    def test_bad_profile_arn(self, tmp_path) -> None:
        """
        What it does: Uses an IAM role ARN as the profile ARN.
        Purpose: Only CodeWhisperer profile ARNs are accepted.
        """
        errors = _errors(tmp_path, profile_arn="arn:aws:iam::111122223333:role/x")

        assert any("PLATFORM_PROFILE_ARN" in e for e in errors)

    def test_default_concurrency_above_the_member_maximum(self, tmp_path) -> None:
        """
        What it does: PLATFORM_DEFAULT_CONCURRENCY was set to 65 (kiro.config clamps the
        value it uses to 64).
        Purpose: Phase 2: startup names the setting, the limit and the value set
        instead of silently running with a different default.
        """
        errors = _errors(tmp_path, requested_default_concurrency=65, default_concurrency=64)

        assert errors == [
            "PLATFORM_DEFAULT_CONCURRENCY must be at most 64, the highest concurrency a "
            "member can have (it is set to 65)."
        ]

    @pytest.mark.parametrize("value", [64, 1, 0, -3])
    def test_default_concurrency_up_to_the_maximum_is_accepted(self, tmp_path, value) -> None:
        """
        What it does: PLATFORM_DEFAULT_CONCURRENCY set to 64, 1, 0 and -3.
        Purpose: 64 is inclusive; values below 1 keep their old behaviour (kiro.config
        raises them to 1 without an error).
        """
        assert _errors(tmp_path, requested_default_concurrency=value) == []

    def test_from_config_reads_the_concurrency_as_set(self, monkeypatch, tmp_path) -> None:
        """
        What it does: Patches the clamped and the as-set concurrency in kiro.config.
        Purpose: PlatformSettings keeps both: the clamped value members get and the
        value the startup check validates.
        """
        import kiro.config as config

        monkeypatch.setattr(config, "PLATFORM_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(config, "PLATFORM_DEFAULT_CONCURRENCY", 64)
        monkeypatch.setattr(config, "_PLATFORM_DEFAULT_CONCURRENCY_RAW", 200)

        settings = PlatformSettings.from_config()

        assert (settings.default_concurrency, settings.requested_default_concurrency) == (64, 200)


class TestHostName:
    """host_name(): a Host header value or configured host reduced to its name."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("localhost", "localhost"),
            ("LocalHost:8000", "localhost"),
            ("127.0.0.1:8000", "127.0.0.1"),
            ("Gateway.Example.COM", "gateway.example.com"),
            ("gateway.example.com:443", "gateway.example.com"),
            ("[::1]", "[::1]"),
            ("[::1]:8000", "[::1]"),
            ("[0:0::1]:8000", "[::1]"),
            ("::1", "[::1]"),
            ("[2001:DB8::1]", "[2001:db8::1]"),
            (" gateway.example.com ", "gateway.example.com"),
        ],
    )
    def test_names_are_lowercased_without_port(self, value: str, expected: str) -> None:
        """
        What it does: Reduces names, IPv4 and IPv6 literals with and without ports.
        Purpose: Case and port never matter; an IPv6 literal compares in canonical form.
        """
        assert host_name(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "", ":8000", "https://gateway.example.com", "gateway.example.com/admin",
            "gateway.example.com:", "gateway.example.com:https", "a:b:c:zz", "[::1",
            "[::1]x", "[::1]:", "[::1]:port", "[not-ipv6]", "gateway.example.com.",
            "-gateway.example.com", "user@gateway.example.com", "gate way.example.com",
            "localhost:\u00b2", "localhost:\u0663", "[::1]:\u00b2", "localhost:\uff18\uff10",
        ],
    )
    def test_malformed_values_are_none(self, value: str) -> None:
        """
        What it does: Reduces values that are not a host name with an optional port,
                      including ports of non-ASCII digits (superscript two, Arabic-Indic
                      three, fullwidth digits), which str.isdigit() accepts.
        Purpose: None, so a malformed Host never matches and a malformed setting is reported.
        """
        assert host_name(value) is None


class TestAllowedHostsSetting:
    """PLATFORM_ALLOWED_HOSTS in kiro.config, PlatformSettings and the startup check."""

    def test_from_config_reads_the_list(self, monkeypatch, tmp_path) -> None:
        """
        What it does: Patches kiro.config.PLATFORM_ALLOWED_HOSTS, then calls from_config.
        Purpose: The entries reach PlatformSettings as a tuple, as set; the default is empty.
        """
        import kiro.config as config

        monkeypatch.setattr(config, "PLATFORM_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(config, "PLATFORM_ALLOWED_HOSTS", ["gw.example.com", "[::1]:8000"])

        settings = PlatformSettings.from_config()

        assert settings.allowed_hosts == ("gw.example.com", "[::1]:8000")
        assert PlatformSettings.for_tests(tmp_path).allowed_hosts == ()

    def test_valid_entries_are_accepted(self, tmp_path) -> None:
        """
        What it does: Validates names, a port, an IPv4 and an IPv6 entry.
        Purpose: No error.
        """
        hosts = ("gw.example.com", "GW2.example.com:8443", "192.0.2.10", "[2001:db8::1]", "::1")

        assert _errors(tmp_path, allowed_hosts=hosts) == []

    def test_each_malformed_entry_is_reported(self, tmp_path) -> None:
        """
        What it does: Validates a URL, a path and a valid entry together.
        Purpose: One error per malformed entry, naming the setting; the valid one is not named.
        """
        errors = _errors(
            tmp_path, allowed_hosts=("https://gw.example.com", "gw.example.com/x", "ok.example")
        )

        assert len(errors) == 2
        assert all(e.startswith("PLATFORM_ALLOWED_HOSTS: ") for e in errors)
        assert not any("ok.example" in e for e in errors)
