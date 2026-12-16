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
Team mode: serving the platform beyond this machine.

Team mode is on when PLATFORM_TEAM_MODE is set, PLATFORM_ALLOW_PLAIN_HTTP
declares a TLS reverse proxy in front, or the gateway binds a non-loopback
address. In team mode the platform needs TLS (or a declared TLS
reverse proxy), and debug logging, which writes request bodies to disk,
starts off whatever DEBUG_MODE says; the admin can turn it on until the next
restart.

This module imports the active runtime only from kiro.platform.active
(Ruling R1), so kiro.debug_logger and kiro.debug_middleware can import it
without an import cycle.
"""

import ipaddress
import os
from pathlib import Path
from typing import FrozenSet, List, Optional

from loguru import logger

from kiro.platform.active import get_active_runtime
from kiro.platform.settings import PlatformSettings, host_name

DEBUG_OFF = "off"
DEBUG_ERRORS = "errors"
DEBUG_ALL = "all"
_DEBUG_MODES = (DEBUG_OFF, DEBUG_ERRORS, DEBUG_ALL)

_LOOPBACK_NETWORK = ipaddress.ip_network("127.0.0.0/8")
_IPV6_LOOPBACK = ipaddress.ip_address("::1")

# Host names the web UI and /metrics always answer to (host_name() forms)
LOOPBACK_HOST_NAMES: FrozenSet[str] = frozenset({"localhost", "127.0.0.1", "[::1]"})
# Bind addresses that name no host a browser could use
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::"})
NO_ALLOWED_HOSTS_MESSAGE = (
    "Team mode is on and PLATFORM_ALLOWED_HOSTS is empty, so the web UI and /metrics "
    "answer to any Host header. Set PLATFORM_ALLOWED_HOSTS to the host names people "
    "use to open the gateway (e.g. gateway.example.com), so a hostile web page cannot "
    "reach it through DNS rebinding."
)

BOTH_TLS_FILES_MESSAGE = "Set both SSL_CERTFILE and SSL_KEYFILE."
NO_TLS_MESSAGE = (
    "The platform is serving beyond this machine on {host} without TLS. Set SSL_CERTFILE "
    "and SSL_KEYFILE, or set PLATFORM_ALLOW_PLAIN_HTTP=true when a TLS reverse proxy sits "
    "in front."
)
TRUST_ALL_PROXIES_MESSAGE = (
    "FORWARDED_ALLOW_IPS=* makes uvicorn trust X-Forwarded-For and X-Forwarded-Proto "
    "from any client while PLATFORM_ALLOW_PLAIN_HTTP is on, so a client could fake its "
    "address and https. Set FORWARDED_ALLOW_IPS to the proxy's address."
)


def is_loopback_host(host: str) -> bool:
    """
    Whether a bind address serves this machine only.

    Args:
        host: Bind address (SERVER_HOST or --host).

    Returns:
        True for 127.0.0.0/8, ::1 and localhost (case-insensitive); False for
        0.0.0.0, :: and every other value, including IPv4-mapped addresses.
    """
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 6:
        return address == _IPV6_LOOPBACK
    return address in _LOOPBACK_NETWORK


def team_mode_active(settings: PlatformSettings, host: str) -> bool:
    """
    Args:
        settings: Platform settings.
        host: Bind address.

    Returns:
        True when PLATFORM_TEAM_MODE is set, PLATFORM_ALLOW_PLAIN_HTTP declares
        a TLS reverse proxy in front (Ruling R38: a proxy on the same host
        serves the platform beyond this machine even on a loopback bind), or
        the host is not loopback.
    """
    return settings.team_mode or settings.allow_plain_http or not is_loopback_host(host)


def allowed_hosts(
    settings: PlatformSettings, host: str, team_mode: bool
) -> Optional[FrozenSet[str]]:
    """
    Build the Host allow-list of the web UI and /metrics (DNS rebinding).

    Outside team mode: the loopback names, the bind address (unless it is a
    wildcard) and the names in PLATFORM_ALLOWED_HOSTS. In team mode:
    PLATFORM_ALLOWED_HOSTS plus the loopback names; when that setting is
    empty the check is off and a WARNING recommends it.

    Args:
        settings: Validated platform settings.
        host: Bind address (SERVER_HOST or --host).
        team_mode: Whether team mode is active (team_mode_active()).

    Returns:
        The allowed host names (host_name() forms), or None when the check is off.
    """
    configured = frozenset(
        name for name in (host_name(entry) for entry in settings.allowed_hosts) if name
    )
    if team_mode:
        if not configured:
            logger.warning(NO_ALLOWED_HOSTS_MESSAGE)
            return None
        return LOOPBACK_HOST_NAMES | configured
    bound = host_name(host) if host not in _WILDCARD_HOSTS else None
    return LOOPBACK_HOST_NAMES | configured | ({bound} if bound else set())


def _trusts_every_proxy(value: str) -> bool:
    """
    Args:
        value: FORWARDED_ALLOW_IPS as set in the environment.

    Returns:
        True when any comma-separated entry is "*".
    """
    return any(entry.strip() == "*" for entry in value.split(","))


def _tls_file_errors(certfile: str, keyfile: str) -> List[str]:
    """
    Check that both TLS settings name existing files.

    Args:
        certfile: SSL_CERTFILE (non-empty).
        keyfile: SSL_KEYFILE (non-empty).

    Returns:
        One error per setting whose file does not exist.
    """
    errors: List[str] = []
    for setting, value in (("SSL_CERTFILE", certfile), ("SSL_KEYFILE", keyfile)):
        if not Path(value).expanduser().is_file():
            errors.append(f"{setting} does not point to a file: {value}")
    return errors


def check_serving(
    settings: PlatformSettings, host: str, certfile: str, keyfile: str
) -> List[str]:
    """
    Check how the platform is served, before uvicorn starts.

    Call only with the platform on. In team mode the platform needs TLS: both
    SSL_CERTFILE and SSL_KEYFILE naming existing files, or
    PLATFORM_ALLOW_PLAIN_HTTP declaring a TLS reverse proxy in front. With
    that proxy declared, FORWARDED_ALLOW_IPS (read now) must not be "*",
    because uvicorn would then take forwarding headers from any client.

    Args:
        settings: Platform settings.
        host: Bind address.
        certfile: SSL_CERTFILE, or "".
        keyfile: SSL_KEYFILE, or "".

    Returns:
        Error messages; empty when the platform may be served.
    """
    errors: List[str] = []
    if settings.allow_plain_http and _trusts_every_proxy(
        os.environ.get("FORWARDED_ALLOW_IPS", "")
    ):
        errors.append(TRUST_ALL_PROXIES_MESSAGE)
    if not team_mode_active(settings, host):
        return errors
    if bool(certfile) != bool(keyfile):
        errors.append(BOTH_TLS_FILES_MESSAGE)
    elif certfile:
        errors.extend(_tls_file_errors(certfile, keyfile))
    elif not settings.allow_plain_http:
        errors.append(NO_TLS_MESSAGE.format(host=host))
    return errors


class DebugModeControl:
    """
    The debug-logging mode while the platform runs.

    In team mode it starts "off" whatever DEBUG_MODE says (decision 8);
    otherwise it starts at the configured value. The admin's Settings toggle
    lasts until the next restart. Runs on the event loop only (no locking).
    """

    def __init__(self, configured: str, team_mode: bool) -> None:
        """
        Args:
            configured: DEBUG_MODE from the configuration ("off", "errors" or
                "all"; any other value counts as "off").
            team_mode: Whether team mode is active.
        """
        self._team_mode = team_mode
        valid = configured if configured in _DEBUG_MODES else DEBUG_OFF
        if team_mode and valid != DEBUG_OFF:
            logger.warning(
                f"Team mode: DEBUG_MODE '{valid}' was ignored; debug logging starts off. "
                f"The admin can turn it on in Settings until the next restart."
            )
            valid = DEBUG_OFF
        self._mode = valid

    @property
    def team_mode(self) -> bool:
        """
        Returns:
            Whether team mode is active.
        """
        return self._team_mode

    @property
    def banner(self) -> bool:
        """
        Returns:
            True while debug logging is on in team mode (the pages show a warning).
        """
        return self._team_mode and self._mode != DEBUG_OFF

    def current(self) -> str:
        """
        Returns:
            The debug mode now: "off", "errors" or "all".
        """
        return self._mode

    def set(self, enabled: bool, *, actor: str) -> str:
        """
        Turn debug logging on ("errors") or off.

        Args:
            enabled: True for "errors", False for "off".
            actor: Who changed it, for the log line.

        Returns:
            The new mode.
        """
        self._mode = DEBUG_ERRORS if enabled else DEBUG_OFF
        state = "on (errors)" if enabled else "off"
        logger.info(f"Debug logging turned {state} by {actor} until the next restart")
        return self._mode


def effective_debug_mode(fallback: str) -> str:
    """
    The debug mode that applies now.

    Args:
        fallback: The caller's DEBUG_MODE, used when no runtime is active.

    Returns:
        The active runtime's debug mode, or fallback.
    """
    runtime = get_active_runtime()
    if runtime is None:
        return fallback
    return runtime.debug_mode.current()
