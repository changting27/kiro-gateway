# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.team_mode (loopback detection, startup serving
checks, the runtime debug-mode switch) and the runtime's daily maintenance
task.

Maintenance runs against a real store on tmp_path; the sleep between rounds
and the clock are injected, so no test waits in real time.
"""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, AsyncIterator, List

import pytest
import pytest_asyncio
from loguru import logger

import kiro.platform.runtime as runtime_module
from kiro.platform.active import set_active_runtime
from kiro.platform.runtime import (
    MAINTENANCE_INTERVAL_SECONDS,
    PlatformRuntime,
)
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStoreError
from kiro.platform.team_mode import (
    LOOPBACK_HOST_NAMES,
    NO_ALLOWED_HOSTS_MESSAGE,
    DebugModeControl,
    allowed_hosts,
    check_serving,
    effective_debug_mode,
    is_loopback_host,
    team_mode_active,
)

DAY = 86400.0
DEC_04 = 1796342400.0  # 2026-12-04 00:00 UTC
DEC_04_2330 = DEC_04 + 23.5 * 3600
TLS_ERROR = (
    "The platform is serving beyond this machine on {host} without TLS. Set SSL_CERTFILE "
    "and SSL_KEYFILE, or set PLATFORM_ALLOW_PLAIN_HTTP=true when a TLS reverse proxy sits "
    "in front."
)


def _capture(level: str = "DEBUG") -> "tuple[List[str], int]":
    """Capture loguru messages at ``level`` or above; returns (messages, sink id)."""
    messages: List[str] = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level=level)
    return messages, sink_id


@pytest.fixture(autouse=True)
def _no_forwarded_allow_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without FORWARDED_ALLOW_IPS from the developer's shell."""
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)


@pytest.fixture
def settings(tmp_path: Path) -> PlatformSettings:
    """Fictional platform settings on tmp_path (team mode off, no plain HTTP)."""
    return PlatformSettings.for_tests(tmp_path / "platform")


@pytest.fixture
def tls_files(tmp_path: Path) -> "tuple[str, str]":
    """A fictional certificate and key file (content is never parsed)."""
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("EXAMPLE CERTIFICATE\n", encoding="utf-8")
    key.write_text("EXAMPLE KEY\n", encoding="utf-8")
    return str(cert), str(key)


# =============================================================================
# Loopback detection and team mode
# =============================================================================


class TestLoopbackHost:
    """is_loopback_host() and team_mode_active()."""

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("127.0.0.1", True), ("127.1.2.3", True), ("::1", True), ("LOCALHOST", True),
            ("localhost", True), ("127.255.255.254", True),
            ("0.0.0.0", False), ("::", False), ("192.0.2.10", False), ("example.com", False),
            ("", False), ("128.0.0.1", False), ("localhost.example.com", False),
            ("::ffff:127.0.0.1", False), ("127.0.0.1:8000", False), ("[::1]", False),
        ],
    )
    def test_is_loopback_host(self, host: str, expected: bool) -> None:
        """
        What it does: Classifies bind addresses.
        Purpose: Only 127.0.0.0/8, ::1 and localhost count as this machine; the
        wildcard addresses and every other value serve beyond it. An IPv4-mapped
        loopback is treated as beyond (stricter, and the same on every Python).
        """
        assert is_loopback_host(host) is expected

    def test_team_mode_active(self, settings: PlatformSettings) -> None:
        """
        What it does: Combines PLATFORM_TEAM_MODE and PLATFORM_ALLOW_PLAIN_HTTP with the
        bind address.
        Purpose: A non-loopback host implies team mode; the setting forces it on loopback;
        Ruling R38: a declared TLS reverse proxy (allow_plain_http) also means team mode,
        even on loopback, since a same-host proxy serves the platform beyond this machine.
        """
        forced = PlatformSettings.for_tests(settings.data_dir, team_mode=True)
        proxied = PlatformSettings.for_tests(settings.data_dir, allow_plain_http=True)

        assert team_mode_active(settings, "127.0.0.1") is False
        assert team_mode_active(settings, "::1") is False
        assert team_mode_active(settings, "0.0.0.0") is True
        assert team_mode_active(forced, "127.0.0.1") is True
        assert team_mode_active(proxied, "127.0.0.1") is True
        assert team_mode_active(proxied, "localhost") is True
        assert team_mode_active(proxied, "0.0.0.0") is True


class TestAllowedHosts:
    """allowed_hosts(): the Host allow-list of the web UI and /metrics."""

    @pytest.mark.parametrize(
        ("host", "extra"),
        [
            ("127.0.0.1", set()),
            ("localhost", set()),
            ("::1", set()),
            ("127.0.0.2", {"127.0.0.2"}),
            ("LOCALHOST", set()),
            ("0.0.0.0", set()),
            ("::", set()),
        ],
    )
    def test_outside_team_mode_loopback_names_and_bind_address(
        self, settings: PlatformSettings, host: str, extra: set
    ) -> None:
        """
        What it does: Builds the list outside team mode for loopback and wildcard binds,
                      with PLATFORM_ALLOWED_HOSTS empty.
        Purpose: localhost, 127.0.0.1 and [::1] plus the bind address (never a wildcard);
                 the check stays on and nothing is logged.
        """
        messages, sink_id = _capture("WARNING")
        try:
            result = allowed_hosts(settings, host, False)
        finally:
            logger.remove(sink_id)

        assert result == LOOPBACK_HOST_NAMES | extra
        assert LOOPBACK_HOST_NAMES == {"localhost", "127.0.0.1", "[::1]"}
        assert messages == []

    @pytest.mark.parametrize(
        ("host", "extra"),
        [("127.0.0.1", set()), ("127.0.0.2", {"127.0.0.2"}), ("0.0.0.0", set())],
    )
    def test_outside_team_mode_adds_the_configured_names(
        self, settings: PlatformSettings, host: str, extra: set
    ) -> None:
        """
        What it does: Builds the list outside team mode with PLATFORM_ALLOWED_HOSTS set
                      (mixed case, a port, IPv6).
        Purpose: The setting means the same as in team mode: its names (normalized) are
                 added to the loopback names and the bind address; nothing is logged.
        """
        configured = PlatformSettings.for_tests(
            settings.data_dir, allowed_hosts=("GW.example.test:8443", "2001:db8::1")
        )
        messages, sink_id = _capture("WARNING")
        try:
            result = allowed_hosts(configured, host, False)
        finally:
            logger.remove(sink_id)

        assert result == LOOPBACK_HOST_NAMES | extra | {"gw.example.test", "[2001:db8::1]"}
        assert "attacker.example" not in result
        assert messages == []

    def test_team_mode_uses_the_configured_list(self, settings: PlatformSettings) -> None:
        """
        What it does: Builds the list in team mode with mixed-case names, a port and IPv6.
        Purpose: The configured names (normalized) plus the loopback names; the bind
                 address is not added.
        """
        configured = PlatformSettings.for_tests(
            settings.data_dir, allowed_hosts=("GW.example.com:443", "2001:db8::1", "192.0.2.10")
        )

        result = allowed_hosts(configured, "0.0.0.0", True)

        assert result == LOOPBACK_HOST_NAMES | {"gw.example.com", "[2001:db8::1]", "192.0.2.10"}

    @pytest.mark.parametrize("entries", [(), ("https://bad.example/",)], ids=["empty", "unusable"])
    def test_team_mode_without_a_usable_list_turns_the_check_off(
        self, settings: PlatformSettings, entries: tuple
    ) -> None:
        """
        What it does: Builds the list in team mode with no entries (or only unusable ones,
                      which startup validation rejects first).
        Purpose: None (no Host check), with one WARNING recommending PLATFORM_ALLOWED_HOSTS.
        """
        configured = PlatformSettings.for_tests(settings.data_dir, allowed_hosts=entries)
        messages, sink_id = _capture("WARNING")
        try:
            result = allowed_hosts(configured, "192.0.2.10", True)
        finally:
            logger.remove(sink_id)

        assert result is None
        assert len(messages) == 1
        assert NO_ALLOWED_HOSTS_MESSAGE in messages[0] and "WARNING" in messages[0]
        assert "PLATFORM_ALLOWED_HOSTS" in NO_ALLOWED_HOSTS_MESSAGE


# =============================================================================
# Serving checks
# =============================================================================


class TestCheckServing:
    """check_serving(): TLS beyond this machine, and forwarding-header trust."""

    def test_check_serving_cases(
        self, settings: PlatformSettings, tls_files: "tuple[str, str]", tmp_path: Path
    ) -> None:
        """
        What it does: Runs the checks over the brief's cases.
        Purpose: Plain HTTP beyond loopback is refused unless a TLS proxy is declared;
        half-configured or missing TLS files are named; loopback needs nothing.
        """
        cert, key = tls_files
        plain_ok = PlatformSettings.for_tests(settings.data_dir, allow_plain_http=True)
        forced = PlatformSettings.for_tests(settings.data_dir, team_mode=True)
        missing = str(tmp_path / "missing-key.pem")

        assert check_serving(settings, "0.0.0.0", "", "") == [TLS_ERROR.format(host="0.0.0.0")]
        assert check_serving(plain_ok, "0.0.0.0", "", "") == []
        assert check_serving(settings, "0.0.0.0", cert, "") == [
            "Set both SSL_CERTFILE and SSL_KEYFILE."
        ]
        assert check_serving(settings, "0.0.0.0", "", key) == [
            "Set both SSL_CERTFILE and SSL_KEYFILE."
        ]
        key_errors = check_serving(settings, "0.0.0.0", cert, missing)
        assert len(key_errors) == 1 and "SSL_KEYFILE" in key_errors[0]
        assert "SSL_CERTFILE" not in key_errors[0]
        assert check_serving(settings, "0.0.0.0", cert, key) == []
        assert check_serving(settings, "127.0.0.1", "", "") == []
        assert check_serving(forced, "127.0.0.1", "", "") == [
            TLS_ERROR.format(host="127.0.0.1")
        ]
        # Ruling R38: a same-host TLS proxy is team mode and passes without gateway TLS
        assert check_serving(plain_ok, "127.0.0.1", "", "") == []
        assert check_serving(plain_ok, "127.0.0.1", cert, "") == [
            "Set both SSL_CERTFILE and SSL_KEYFILE."
        ]

    def test_missing_cert_and_key_are_both_named(
        self, settings: PlatformSettings, tmp_path: Path
    ) -> None:
        """
        What it does: Both TLS paths point at nothing; then at a directory.
        Purpose: One error per setting, so the operator fixes both at once; a
        directory is not a certificate file.
        """
        errors = check_serving(
            settings, "192.0.2.10", str(tmp_path / "nope.crt"), str(tmp_path / "nope.key")
        )
        as_dirs = check_serving(settings, "192.0.2.10", str(tmp_path), str(tmp_path))

        assert len(errors) == 2
        assert "SSL_CERTFILE" in errors[0] and "SSL_KEYFILE" in errors[1]
        assert len(as_dirs) == 2

    @pytest.mark.parametrize("value", ["*", " * ", "192.0.2.1,*"])
    @pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
    def test_wildcard_forwarded_allow_ips_refused_behind_tls_proxy(
        self, settings: PlatformSettings, monkeypatch: pytest.MonkeyPatch, value: str, host: str
    ) -> None:
        """
        What it does: Ruling R26: FORWARDED_ALLOW_IPS trusts every peer while a TLS
        proxy is declared (uvicorn then applies X-Forwarded-For).
        Purpose: Startup is refused, also on loopback, with an error naming the fix
        (the proxy's address); the variable is read at call time.
        """
        plain_ok = PlatformSettings.for_tests(settings.data_dir, allow_plain_http=True)
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)

        errors = check_serving(plain_ok, host, "", "")

        assert len(errors) == 1
        assert "FORWARDED_ALLOW_IPS" in errors[0] and "proxy's address" in errors[0]

    @pytest.mark.parametrize("value", ["127.0.0.1", "192.0.2.1, 198.51.100.7", ""])
    def test_specific_forwarded_allow_ips_accepted(
        self, settings: PlatformSettings, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """
        What it does: FORWARDED_ALLOW_IPS names specific proxies (or is empty).
        Purpose: Only the trust-everyone value is refused.
        """
        plain_ok = PlatformSettings.for_tests(settings.data_dir, allow_plain_http=True)
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)

        assert check_serving(plain_ok, "0.0.0.0", "", "") == []

    def test_wildcard_forwarded_allow_ips_ignored_without_tls_proxy(
        self, settings: PlatformSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        What it does: FORWARDED_ALLOW_IPS=* with allow_plain_http off on loopback.
        Purpose: uvicorn then ignores forwarding headers (proxy_headers off), so
        there is nothing to refuse.
        """
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")

        assert check_serving(settings, "127.0.0.1", "", "") == []


# =============================================================================
# Runtime debug-mode switch
# =============================================================================


class TestDebugModeControl:
    """DebugModeControl: the team-mode start value, the toggle and the banner."""

    def test_debug_mode_control(self) -> None:
        """
        What it does: Decision 8: builds the switch in team mode with DEBUG_MODE=all,
        toggles it on and off, then builds one outside team mode.
        Purpose: Team mode starts "off" with a WARNING that the configured value was
        ignored; set(True) selects "errors" with the banner on; set(False) selects
        "off"; outside team mode the configured value is kept and no banner shows.
        """
        messages, sink_id = _capture()
        try:
            team = DebugModeControl("all", team_mode=True)
            start = team.current()
            start_banner = team.banner
            on = team.set(True, actor="admin")
            on_banner = team.banner
            off = team.set(False, actor="admin")
            off_banner = team.banner
            local = DebugModeControl("errors", team_mode=False)
        finally:
            logger.remove(sink_id)

        assert (start, start_banner) == ("off", False)
        assert (on, on_banner) == ("errors", True)
        assert (off, off_banner) == ("off", False)
        assert (local.current(), local.banner) == ("errors", False)
        warnings = [m for m in messages if "WARNING" in m]
        assert len(warnings) == 1
        assert "DEBUG_MODE" in warnings[0] and "'all'" in warnings[0] and "ignored" in warnings[0]
        changes = [m for m in messages if "INFO" in m and "Debug logging" in m]
        assert len(changes) == 2 and all("admin" in m for m in changes)

    def test_team_mode_with_debug_off_logs_no_warning(self) -> None:
        """
        What it does: Team mode with DEBUG_MODE=off.
        Purpose: Nothing was ignored, so there is nothing to warn about.
        """
        messages, sink_id = _capture("WARNING")
        try:
            control = DebugModeControl("off", team_mode=True)
        finally:
            logger.remove(sink_id)

        assert control.current() == "off"
        assert messages == []

    def test_set_outside_team_mode_never_shows_the_banner(self) -> None:
        """
        What it does: Toggles the switch outside team mode, starting from "all".
        Purpose: The toggle works everywhere; set(True) selects "errors" (the
        brief's value); the banner is a team-mode warning only.
        """
        control = DebugModeControl("all", team_mode=False)

        assert control.set(True, actor="admin") == "errors"
        assert control.banner is False
        assert control.set(False, actor="admin") == "off"
        assert control.current() == "off"

    @pytest.mark.parametrize("configured", ["", "ALL", "verbose"])
    def test_unknown_configured_value_starts_off(self, configured: str) -> None:
        """
        What it does: A configured value that is not off/errors/all.
        Purpose: Fail closed: the switch starts "off" (kiro.config already
        normalizes DEBUG_MODE, so this only guards direct callers).
        """
        assert DebugModeControl(configured, team_mode=False).current() == "off"


class TestEffectiveDebugMode:
    """effective_debug_mode(): the active runtime's value, else the fallback."""

    def test_effective_debug_mode_falls_back_without_runtime(self) -> None:
        """
        What it does: Reads the mode with no active runtime.
        Purpose: The platform-off path uses the debug module's own DEBUG_MODE.
        """
        set_active_runtime(None)

        assert effective_debug_mode("all") == "all"
        assert effective_debug_mode("off") == "off"

    def test_active_runtime_value_wins(self, platform_runtime: PlatformRuntime) -> None:
        """
        What it does: Reads the mode while a runtime is active, before and after a toggle.
        Purpose: The runtime switch, not the module value, decides.
        """
        platform_runtime.debug_mode.set(False, actor="admin")
        assert effective_debug_mode("all") == "off"

        platform_runtime.debug_mode.set(True, actor="admin")
        assert effective_debug_mode("off") == "errors"


# =============================================================================
# Daily maintenance
# =============================================================================


class _Clock:
    """A settable clock."""

    def __init__(self, now: float) -> None:
        """
        Args:
            now: Starting Unix time.
        """
        self.now = now

    def __call__(self) -> float:
        """Returns the current fake time."""
        return self.now


@pytest_asyncio.fixture
async def maint(tmp_path: Path) -> AsyncIterator[PlatformRuntime]:
    """A runtime on tmp_path with a fake clock at 2026-12-04 23:30 UTC and 2 snapshots kept."""
    clock = _Clock(DEC_04_2330)
    runtime = await PlatformRuntime.create(
        PlatformSettings.for_tests(tmp_path / "platform", snapshot_keep=2), clock=clock
    )
    try:
        yield runtime
    finally:
        await runtime.close()


def _snapshots(runtime: PlatformRuntime) -> List[str]:
    """Names of the snapshot files, sorted."""
    directory = runtime.settings.data_dir / "snapshots"
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


class _Spies:
    """Counts calls to the three maintenance steps and optionally fails one."""

    def __init__(self, runtime: PlatformRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Args:
            runtime: Runtime whose steps are wrapped (the real steps still run).
            monkeypatch: pytest monkeypatch fixture.
        """
        self.calls: List[str] = []
        self.older_than: List[float] = []
        self.fail: "dict[str, BaseException]" = {}
        real_snapshot = runtime.store.snapshot
        real_purge_usage = runtime_module.purge_usage
        real_purge_expired = runtime.sessions.purge_expired

        async def snapshot(*args: Any, **kwargs: Any) -> Any:
            self.calls.append("snapshot")
            if "snapshot" in self.fail:
                raise self.fail["snapshot"]
            return await real_snapshot(*args, **kwargs)

        async def purge_usage(store: Any, *, older_than: float) -> int:
            self.calls.append("usage")
            self.older_than.append(older_than)
            if "usage" in self.fail:
                raise self.fail["usage"]
            return await real_purge_usage(store, older_than=older_than)

        async def purge_expired() -> int:
            self.calls.append("sessions")
            if "sessions" in self.fail:
                raise self.fail["sessions"]
            return await real_purge_expired()

        monkeypatch.setattr(runtime.store, "snapshot", snapshot)
        monkeypatch.setattr(runtime_module, "purge_usage", purge_usage)
        monkeypatch.setattr(runtime.sessions, "purge_expired", purge_expired)


class TestMaintenance:
    """PlatformRuntime.start_maintenance()/stop_maintenance()/run_maintenance()."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [OSError("disk full (test)"), sqlite3.OperationalError("database is locked (test)"),
         PlatformStoreError("Platform store is not open")],
        ids=["oserror", "sqlite", "store"],
    )
    async def test_maintenance_runs_each_step_and_survives_errors(
        self, maint: PlatformRuntime, monkeypatch: pytest.MonkeyPatch, error: BaseException
    ) -> None:
        """
        What it does: Starts the task with the snapshot failing every time; the fake
        sleep blocks on its second call, so two rounds run.
        Purpose: The usage and session purges still run each round, the failure is
        logged at ERROR, the loop sleeps MAINTENANCE_INTERVAL_SECONDS between rounds,
        and stop_maintenance() cancels it cleanly.
        """
        spies = _Spies(maint, monkeypatch)
        spies.fail["snapshot"] = error
        sleeps: List[float] = []
        second_sleep = asyncio.Event()

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                second_sleep.set()
                await asyncio.Event().wait()

        maint.maintenance_sleep = fake_sleep
        messages, sink_id = _capture("ERROR")
        try:
            maint.start_maintenance()
            await asyncio.wait_for(second_sleep.wait(), timeout=5)
            task = maint._maintenance_task
            await maint.stop_maintenance()
        finally:
            logger.remove(sink_id)

        assert spies.calls == ["snapshot", "usage", "sessions"] * 2
        assert sleeps == [MAINTENANCE_INTERVAL_SECONDS] * 2 == [3600, 3600]
        assert task is not None and task.cancelled()
        assert maint._maintenance_task is None
        assert len(messages) == 2
        assert all("snapshot" in m and str(error) in m for m in messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["snapshot", "usage", "sessions"])
    async def test_one_failing_step_does_not_skip_the_others(
        self, maint: PlatformRuntime, monkeypatch: pytest.MonkeyPatch, step: str
    ) -> None:
        """
        What it does: One round with one step raising sqlite3.Error.
        Purpose: Every step runs, in order, and only the failed one logs an ERROR.
        """
        spies = _Spies(maint, monkeypatch)
        spies.fail[step] = sqlite3.OperationalError(f"{step} failed (test)")
        messages, sink_id = _capture("ERROR")
        try:
            await maint.run_maintenance()
        finally:
            logger.remove(sink_id)

        assert spies.calls == ["snapshot", "usage", "sessions"]
        assert len(messages) == 1 and f"{step} failed (test)" in messages[0]

    @pytest.mark.asyncio
    async def test_unexpected_error_is_not_swallowed(
        self, maint: PlatformRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        What it does: A step raises an exception type the loop does not expect.
        Purpose: Only sqlite3.Error/OSError/PlatformStoreError are absorbed; a bug
        still surfaces instead of being hidden by a broad handler.
        """
        spies = _Spies(maint, monkeypatch)
        spies.fail["usage"] = KeyError("bug (test)")

        with pytest.raises(KeyError):
            await maint.run_maintenance()

    @pytest.mark.asyncio
    async def test_snapshot_once_per_utc_day_and_old_ones_pruned(
        self, maint: PlatformRuntime
    ) -> None:
        """
        What it does: Rounds at 23:30 and 23:45 UTC on Dec 4, then on Dec 5 and Dec 6.
        Purpose: One snapshot per UTC day named by that day (hourly rounds do not add
        more), and only snapshot_keep (2) are kept.
        """
        clock = maint.clock
        await maint.run_maintenance()
        clock.now = DEC_04_2330 + 900
        await maint.run_maintenance()
        first_day = _snapshots(maint)
        clock.now = DEC_04 + DAY + 1800
        await maint.run_maintenance()
        two_days = _snapshots(maint)
        clock.now = DEC_04 + 2 * DAY + 1800
        await maint.run_maintenance()

        assert first_day == ["platform-20261204.db"]
        assert two_days == ["platform-20261204.db", "platform-20261205.db"]
        assert _snapshots(maint) == ["platform-20261205.db", "platform-20261206.db"]

    @pytest.mark.asyncio
    async def test_purges_usage_past_retention_and_expired_sessions(
        self, maint: PlatformRuntime
    ) -> None:
        """
        What it does: Usage rows just past and just inside the 90-day retention, and
        one expired and one live web session, then one round.
        Purpose: The cutoff is now - usage_retention_days * 86400; only the old row
        and the expired session are deleted.
        """
        member = await maint.members.create_member(
            "Alice", allowance_credits=None, concurrency=3, actor="admin"
        )
        now = maint.clock()
        cutoff = now - 90 * DAY

        def seed(conn: sqlite3.Connection) -> None:
            for ts in (cutoff - 1, cutoff + 1):
                conn.execute(
                    "INSERT INTO usage (ts, period, member_id, credits) VALUES (?, '2026-09', ?, 1)",
                    (ts, member.id),
                )
            conn.execute(
                "INSERT INTO web_sessions VALUES ('old-EXAMPLE', NULL, 1, 'csrf-a', ?, ?)",
                (now - 8 * DAY, now - 8 * DAY),
            )
            conn.execute(
                "INSERT INTO web_sessions VALUES ('live-EXAMPLE', NULL, 1, 'csrf-b', ?, ?)",
                (now - 60, now - 60),
            )

        def read(conn: sqlite3.Connection) -> "tuple[list, list]":
            usage = [row[0] for row in conn.execute("SELECT ts FROM usage")]
            sessions = [row[0] for row in conn.execute("SELECT id_hash FROM web_sessions")]
            return usage, sessions

        await maint.store.run(seed)
        await maint.run_maintenance()
        usage, sessions = await maint.store.run(read)

        assert usage == [cutoff + 1]
        assert sessions == ["live-EXAMPLE"]

    @pytest.mark.asyncio
    async def test_task_lifecycle(self, maint: PlatformRuntime, monkeypatch) -> None:
        """
        What it does: Checks the task before start, after two starts, after two stops,
        and across close().
        Purpose: create() makes no task; start is idempotent and runs on the running
        loop; stop is idempotent; close() stops the task before the store closes;
        no task starts after close().
        """
        blocked = asyncio.Event()

        async def fake_sleep(seconds: float) -> None:
            blocked.set()
            await asyncio.Event().wait()

        maint.maintenance_sleep = fake_sleep
        assert maint._maintenance_task is None

        maint.start_maintenance()
        task = maint._maintenance_task
        maint.start_maintenance()
        assert maint._maintenance_task is task
        await asyncio.wait_for(blocked.wait(), timeout=5)
        await maint.stop_maintenance()
        await maint.stop_maintenance()
        assert task.cancelled() and maint._maintenance_task is None

        maint.start_maintenance()
        restarted = maint._maintenance_task
        seen_at_close: List[bool] = []
        real_close = maint.store.close

        async def close_store() -> None:
            seen_at_close.append(restarted.done())
            await real_close()

        monkeypatch.setattr(maint.store, "close", close_store)
        await maint.close()
        maint.start_maintenance()

        assert seen_at_close == [True]
        assert maint._maintenance_task is None

    def test_start_outside_a_running_loop_raises(self, maint_sync: PlatformRuntime) -> None:
        """
        What it does: Calls start_maintenance() with no running event loop.
        Purpose: The task is created on the running loop only (never in create()).
        """
        with pytest.raises(RuntimeError):
            maint_sync.start_maintenance()
        assert maint_sync._maintenance_task is None


@pytest.fixture
def maint_sync(tmp_path: Path, run_sync: Any) -> Any:
    """A runtime built and closed on a helper thread's loop (for sync tests)."""
    runtime = run_sync(PlatformRuntime.create(PlatformSettings.for_tests(tmp_path / "platform")))
    try:
        yield runtime
    finally:
        run_sync(runtime.close())


# =============================================================================
# Import rules
# =============================================================================


class TestImportRules:
    """Ruling R1: the debug modules reach the runtime only through kiro.platform.active."""

    @pytest.mark.parametrize(
        "module_file",
        ["kiro/platform/team_mode.py", "kiro/debug_logger.py", "kiro/debug_middleware.py"],
    )
    def test_no_module_level_runtime_import(self, module_file: str) -> None:
        """
        What it does: Parses the module's top-level imports.
        Purpose: None imports kiro.platform.runtime at module level (an import cycle
        through routes_common and the debug logger otherwise).
        """
        import ast

        source = (Path(__file__).resolve().parents[2] / module_file).read_text(encoding="utf-8")
        imported: List[str] = []
        for node in ast.parse(source).body:
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
                imported.extend(f"{node.module}.{alias.name}" for alias in node.names)

        assert not [name for name in imported if name.startswith("kiro.platform.runtime")]
        allowed = ("active", "settings", "team_mode")
        platform_parts = [
            name.split(".")[2:] for name in imported if name.split(".")[:2] == ["kiro", "platform"]
        ]
        assert not [parts for parts in platform_parts if not parts or parts[0] not in allowed]
