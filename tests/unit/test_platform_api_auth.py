# -*- coding: utf-8 -*-

"""Tests for kiro.platform.api_auth: the key check shared by both API surfaces."""

import dataclasses
from typing import Any, List

import pytest
from loguru import logger

import kiro.config
from kiro.platform.active import get_active_runtime, set_active_runtime
from kiro.platform.api_auth import (
    ApiCaller,
    authenticate_api_key,
    bearer_token,
    current_api_caller,
    set_api_caller,
)
from kiro.platform.runtime import PlatformRuntime, start_platform
from kiro.platform.settings import PlatformSettings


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

    def test_platform_off_empty_proxy_key_rejects_empty_bearer(self, monkeypatch) -> None:
        """
        What it does: PROXY_API_KEY="" with the platform off; the client sends "Bearer "
        (an empty key) or no key.
        Purpose: Documented upgrade note: an empty key used to match an empty
        PROXY_API_KEY and now gets 401.
        """
        monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
        monkeypatch.setattr(kiro.config, "PROXY_API_KEY", "")

        assert authenticate_api_key(bearer_token("Bearer ")) is None
        assert authenticate_api_key("") is None
        assert authenticate_api_key(None) is None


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


class TestStaleProxyKeyWarning:
    """start_platform() warns when PROXY_API_KEY no longer resolves to a member key."""

    @pytest.mark.asyncio
    async def test_warning_names_a_fix_that_exists(self, tmp_path) -> None:
        """
        What it does: Creates the admin member with one PROXY_API_KEY, then starts the
        platform with another (as after changing .env).
        Purpose: One WARNING says clients using PROXY_API_KEY get 401 and how to get the
        admin member a new key with what the pages offer (re-invite on the Members page,
        or reset on its usage page); it never suggests re-importing the key, and never
        prints either key.
        """
        old = PlatformSettings.for_tests(tmp_path / "platform")
        first = await PlatformRuntime.create(old)
        await first.close()
        new = dataclasses.replace(old, proxy_api_key="changed-proxy-key-EXAMPLE-0002")
        messages: List[str] = []
        sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
        runtime = None
        try:
            runtime = await start_platform(new)
        finally:
            logger.remove(sink_id)
            set_active_runtime(None)
            if runtime is not None:
                await runtime.close()

        (warning,) = [m for m in messages if "PROXY_API_KEY" in m]
        assert "401" in warning
        assert "Members page" in warning and "re-invite" in warning
        assert "reset" in warning
        assert "re-import" not in warning
        assert old.proxy_api_key not in warning and new.proxy_api_key not in warning

    @pytest.mark.asyncio
    async def test_no_warning_while_the_proxy_key_resolves(self, tmp_path) -> None:
        """What it does: A restart with the same PROXY_API_KEY logs no stale-key warning."""
        settings = PlatformSettings.for_tests(tmp_path / "platform")
        first = await PlatformRuntime.create(settings)
        await first.close()
        messages: List[str] = []
        sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
        runtime = None
        try:
            runtime = await start_platform(settings)
        finally:
            logger.remove(sink_id)
            set_active_runtime(None)
            if runtime is not None:
                await runtime.close()

        assert not any("PROXY_API_KEY" in m for m in messages)


class TestStartPlatformErrors:
    """start_platform() leaves nothing behind when it fails after activation."""

    @pytest.mark.asyncio
    async def test_failure_after_activation_deactivates_and_closes(
        self, tmp_path, monkeypatch
    ) -> None:
        """
        What it does: The stale-key check raises after the runtime was activated.
        Purpose: start_platform deactivates the runtime and closes its store before
        the error propagates, so no caller is left with an active, half-started runtime.
        """
        from kiro.platform.members import MemberService

        created: List[PlatformRuntime] = []
        real_create = PlatformRuntime.create

        async def recording_create(*args: Any, **kwargs: Any) -> PlatformRuntime:
            """Keep the runtime start_platform builds."""
            runtime = await real_create(*args, **kwargs)
            created.append(runtime)
            return runtime

        def failing_resolve(self: MemberService, presented: str) -> None:
            """Fail like an unexpected bug in the stale-key check."""
            raise RuntimeError("forced resolve failure")

        monkeypatch.setattr(PlatformRuntime, "create", recording_create)
        monkeypatch.setattr(MemberService, "resolve", failing_resolve)
        settings = PlatformSettings.for_tests(tmp_path / "platform")
        try:
            with pytest.raises(RuntimeError, match="forced resolve failure"):
                await start_platform(settings)
            active = get_active_runtime()
        finally:
            set_active_runtime(None)
            for runtime in created:
                await runtime.close()

        assert active is None
        assert len(created) == 1
        assert created[0].store._executor is None  # store closed by start_platform


class TestCallerContext:
    """The per-request caller ContextVar."""

    def test_set_and_read_caller(self) -> None:
        """
        What it does: Sets a caller in a fresh context.
        Purpose: current_api_caller returns what set_api_caller stored.
        """
        import contextvars

        def inner() -> bool:
            """Set a caller in the fresh context and read it back."""
            assert current_api_caller() is None
            caller = ApiCaller(member=None, key_id=None)
            set_api_caller(caller)
            return current_api_caller() is caller

        assert contextvars.Context().run(inner)
