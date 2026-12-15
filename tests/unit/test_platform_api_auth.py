# -*- coding: utf-8 -*-

"""Tests for kiro.platform.api_auth: the key check shared by both API surfaces."""

import pytest

import kiro.config
from kiro.platform.active import get_active_runtime, set_active_runtime
from kiro.platform.api_auth import (
    ApiCaller,
    authenticate_api_key,
    bearer_token,
    current_api_caller,
    set_api_caller,
)


class TestBearerToken:
    """Parsing the Authorization header."""

    @pytest.mark.parametrize(
        "header, expected",
        [
            ("Bearer abc", "abc"),
            ("Bearer  abc", " abc"),
            (None, None),
            ("", None),
            ("bearer abc", None),
            ("Basic abc", None),
        ],
    )
    def test_bearer_token_parsing(self, header, expected) -> None:
        """
        What it does: Parses assorted header values.
        Purpose: Only the exact "Bearer " prefix is accepted, as before.
        """
        assert bearer_token(header) == expected


class TestPlatformOff:
    """The shared PROXY_API_KEY path."""

    def test_platform_off_uses_proxy_key(self, monkeypatch) -> None:
        """
        What it does: Presents the configured and a wrong key.
        Purpose: The shared key gives a member-less caller; others are rejected.
        """
        monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
        assert authenticate_api_key(kiro.config.PROXY_API_KEY) == ApiCaller(
            member=None, key_id=None
        )
        assert authenticate_api_key("wrong-key") is None

    @pytest.mark.parametrize("key", ["ключ", "\ud800", "x" * 257, "", None])
    def test_platform_off_non_ascii_key_does_not_raise(self, monkeypatch, key) -> None:
        """
        What it does: Presents non-ASCII, lone-surrogate, oversized and empty keys.
        Purpose: compare_digest on str would raise TypeError; no input may raise.
        """
        monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
        assert authenticate_api_key(key) is None

    def test_platform_off_accepts_long_proxy_key(self, monkeypatch) -> None:
        """
        What it does: Configures a 300-character PROXY_API_KEY with the platform off.
        Purpose: The member-key length cap must not lock out an existing long
        shared key; platform off behaves as before.
        """
        long_key = "k" * 300
        monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
        monkeypatch.setattr(kiro.config, "PROXY_API_KEY", long_key)
        assert authenticate_api_key(long_key) == ApiCaller(member=None, key_id=None)
        assert authenticate_api_key(long_key[:-1] + "x") is None

class TestPlatformOn:
    """The member-key path."""

    @pytest.mark.asyncio
    async def test_platform_on_member_key(self, platform_runtime) -> None:
        """
        What it does: Issues a key, authenticates it, revokes it, authenticates again.
        Purpose: An issued key returns its member; a revoked key returns None.
        """
        members = platform_runtime.members
        member = await members.create_member(
            "Alice", allowance_credits=10.0, concurrency=2, actor="admin"
        )
        key = await members.issue_key(member.id, actor="admin")

        caller = authenticate_api_key(key)
        assert caller is not None
        assert caller.member.name == "Alice"
        assert caller.key_id is not None

        await members.revoke_keys(member.id, actor="admin")
        assert authenticate_api_key(key) is None

    @pytest.mark.parametrize("key", ["ключ", "\ud800", "x" * 5000])
    def test_platform_on_malformed_key_does_not_raise(self, platform_runtime, key) -> None:
        """
        What it does: Presents malformed keys with the platform on.
        Purpose: Rejected without raising.
        """
        assert authenticate_api_key(key) is None

    def test_platform_on_without_runtime_rejects(self, monkeypatch) -> None:
        """
        What it does: Turns the platform on with no active runtime.
        Purpose: Fail closed, even for PROXY_API_KEY.
        """
        monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", True)
        previous = get_active_runtime()
        set_active_runtime(None)
        try:
            assert authenticate_api_key(kiro.config.PROXY_API_KEY) is None
        finally:
            set_active_runtime(previous)

    def test_bootstrap_proxy_key_resolves_to_admin(self, platform_runtime) -> None:
        """
        What it does: Authenticates PROXY_API_KEY with the platform on.
        Purpose: The bootstrap admin member keeps existing clients working.
        """
        caller = authenticate_api_key(platform_runtime.settings.proxy_api_key)
        assert caller is not None and caller.member.role == "admin"


class TestCallerContext:
    """The per-request caller ContextVar."""

    def test_set_and_read_caller(self) -> None:
        """
        What it does: Sets a caller in a fresh context.
        Purpose: current_api_caller returns what set_api_caller stored.
        """
        import contextvars

        def inner():
            assert current_api_caller() is None
            caller = ApiCaller(member=None, key_id=None)
            set_api_caller(caller)
            return current_api_caller() is caller

        assert contextvars.Context().run(inner)
