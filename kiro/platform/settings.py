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
Settings for the team account platform.

PlatformSettings is a frozen snapshot of the PLATFORM_* values in kiro.config,
and validate_platform_settings() checks them at startup.
"""

import ipaddress
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, List, Optional, Tuple
from urllib.parse import urlparse

from kiro.platform.members import MAX_CONCURRENCY

_MIN_ADMIN_SECRET_LENGTH = 16
_BUILDER_ID_HOST = "view.awsapps.com"
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
_PROFILE_ARN_RE = re.compile(
    r"^arn:aws:codewhisperer:[a-z0-9-]+:\d{12}:profile/[A-Za-z0-9]+$"
)
# A DNS name or IPv4 address as it appears in a Host header (lowercase)
_HOST_NAME_RE = re.compile(r"^[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?$")
# A port: ASCII digits only (str.isdigit() also accepts "²" and other digits)
_PORT_RE = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class PlatformSettings:
    """
    Immutable platform configuration.

    Attributes:
        data_dir: Directory holding platform.db and snapshots.
        admin_secret: Secret that unlocks the admin pages.
        proxy_api_key: The gateway's PROXY_API_KEY.
        sso_start_url: IAM Identity Center start URL for device login.
        sso_region: IAM Identity Center region.
        profile_arn: CodeWhisperer profile ARN used by joined accounts.
        team_mode: Allow serving the UI on a non-loopback address.
        allow_plain_http: Allow team mode without TLS.
        default_concurrency: Concurrent requests per member by default (1..64).
        requested_default_concurrency: PLATFORM_DEFAULT_CONCURRENCY as set, before
            kiro.config kept it within 1..64; validated at startup.
        usage_retention_days: Days of usage rows to keep.
        snapshot_keep: Daily database snapshots to keep (0 = none).
        allowed_hosts: PLATFORM_ALLOWED_HOSTS entries as set (added to the
            Host allow-list in and outside team mode); validated at startup.
    """

    data_dir: Path
    admin_secret: str
    proxy_api_key: str
    sso_start_url: str
    sso_region: str
    profile_arn: str
    team_mode: bool
    allow_plain_http: bool
    default_concurrency: int
    requested_default_concurrency: int
    usage_retention_days: int
    snapshot_keep: int
    allowed_hosts: Tuple[str, ...] = ()

    @classmethod
    def from_config(cls) -> "PlatformSettings":
        """
        Build settings from kiro.config, read at call time.

        Returns:
            PlatformSettings with "~" expanded in the data directory.
        """
        from kiro import config

        return cls(
            data_dir=Path(config.PLATFORM_DATA_DIR).expanduser(),
            admin_secret=config.PLATFORM_ADMIN_SECRET,
            proxy_api_key=config.PROXY_API_KEY,
            sso_start_url=config.PLATFORM_SSO_START_URL,
            sso_region=config.PLATFORM_SSO_REGION,
            profile_arn=config.PLATFORM_PROFILE_ARN,
            team_mode=config.PLATFORM_TEAM_MODE,
            allow_plain_http=config.PLATFORM_ALLOW_PLAIN_HTTP,
            default_concurrency=config.PLATFORM_DEFAULT_CONCURRENCY,
            requested_default_concurrency=config._PLATFORM_DEFAULT_CONCURRENCY_RAW,
            usage_retention_days=config.PLATFORM_USAGE_RETENTION_DAYS,
            snapshot_keep=config.PLATFORM_SNAPSHOT_KEEP,
            allowed_hosts=tuple(config.PLATFORM_ALLOWED_HOSTS),
        )

    @classmethod
    def for_tests(cls, data_dir: Path, **overrides: Any) -> "PlatformSettings":
        """
        Build settings with fictional values for tests.

        Args:
            data_dir: Directory for the test database.
            **overrides: Field values replacing the defaults.

        Returns:
            PlatformSettings with device login configured.
        """
        base = cls(
            data_dir=data_dir,
            admin_secret="test-admin-secret-0123456789",
            proxy_api_key="test_proxy_key_12345",
            sso_start_url="https://example-org.awsapps.com/start",
            sso_region="us-east-1",
            profile_arn="arn:aws:codewhisperer:us-east-1:111122223333:profile/EXAMPLE",
            team_mode=False,
            allow_plain_http=False,
            default_concurrency=24,
            requested_default_concurrency=24,
            usage_retention_days=90,
            snapshot_keep=7,
        )
        return replace(base, **overrides)

    @property
    def device_login_configured(self) -> bool:
        """
        Whether "add an account" device login can run.

        Returns:
            True when the start URL, region and profile ARN are all set.
        """
        return bool(self.sso_start_url and self.sso_region and self.profile_arn)


def host_name(value: str) -> Optional[str]:
    """
    Reduce a Host header value, or a configured host, to its host name.

    The name is lowercased and the port dropped. An IPv6 literal keeps its
    brackets in canonical form ("[::1]:8000" and "[0::1]" give "[::1]"); a
    bare IPv6 address (a configured "::1") gets them added.

    Args:
        value: Untrusted Host header value or PLATFORM_ALLOWED_HOSTS entry.

    Returns:
        The host name, or None when the value is not a host name with an
        optional numeric port.
    """
    text = value.strip().lower()
    if text.startswith("["):
        end = text.find("]")
        rest = text[end + 1:] if end != -1 else ""
        if end == -1 or (rest and not (rest.startswith(":") and _PORT_RE.fullmatch(rest[1:]))):
            return None
        literal = text[1:end]
    elif text.count(":") > 1:
        literal = text
    else:
        name, separator, port = text.partition(":")
        if separator and not _PORT_RE.fullmatch(port):
            return None
        return name if _HOST_NAME_RE.match(name) else None
    try:
        return f"[{ipaddress.IPv6Address(literal).compressed}]"
    except ValueError:
        return None


def _allowed_host_errors(entries: Tuple[str, ...]) -> List[str]:
    """
    Check the PLATFORM_ALLOWED_HOSTS entries.

    Args:
        entries: The entries as set.

    Returns:
        One error per entry that is not a host name (with an optional port).
    """
    return [
        f"PLATFORM_ALLOWED_HOSTS: {entry[:80]!r} is not a host name; list names such as "
        "gateway.example.com, without a scheme or path."
        for entry in entries
        if host_name(entry) is None
    ]


def _start_url_errors(start_url: str) -> List[str]:
    """
    Check an IAM Identity Center start URL.

    Args:
        start_url: Non-empty start URL.

    Returns:
        Error messages (empty when valid).
    """
    parsed = urlparse(start_url)
    host = (parsed.hostname or "").lower()
    if host == _BUILDER_ID_HOST:
        return [
            "PLATFORM_SSO_START_URL: AWS Builder ID is not supported; "
            "use your organization's IAM Identity Center start URL."
        ]
    if parsed.scheme != "https" or not host.endswith(".awsapps.com"):
        return [
            "PLATFORM_SSO_START_URL must be an https IAM Identity Center start URL "
            "(https://<name>.awsapps.com/start)."
        ]
    return []


def validate_platform_settings(
    settings: PlatformSettings, *, account_system: bool
) -> List[str]:
    """
    Check the platform configuration at startup.

    Args:
        settings: Settings to check.
        account_system: Whether ACCOUNT_SYSTEM is enabled.

    Returns:
        Error messages; empty when the configuration is valid.
    """
    errors: List[str] = []
    if not account_system:
        errors.append("PLATFORM_ENABLED requires ACCOUNT_SYSTEM=true.")

    if len(settings.admin_secret) < _MIN_ADMIN_SECRET_LENGTH:
        errors.append(
            f"PLATFORM_ADMIN_SECRET must be at least {_MIN_ADMIN_SECRET_LENGTH} characters."
        )
    elif settings.admin_secret == settings.proxy_api_key:
        errors.append("PLATFORM_ADMIN_SECRET must differ from PROXY_API_KEY.")

    from kiro.config import DEFAULT_PROXY_API_KEY

    if settings.proxy_api_key == DEFAULT_PROXY_API_KEY:
        errors.append("Set PROXY_API_KEY to your own value; the built-in default is public.")

    if settings.requested_default_concurrency > MAX_CONCURRENCY:
        errors.append(
            f"PLATFORM_DEFAULT_CONCURRENCY must be at most {MAX_CONCURRENCY}, the highest "
            f"concurrency a member can have (it is set to "
            f"{settings.requested_default_concurrency})."
        )

    sso_values = (settings.sso_start_url, settings.sso_region, settings.profile_arn)
    if any(sso_values):
        if not all(sso_values):
            errors.append(
                "PLATFORM_SSO_START_URL, PLATFORM_SSO_REGION and PLATFORM_PROFILE_ARN "
                "must be set together."
            )
        if settings.sso_start_url:
            errors.extend(_start_url_errors(settings.sso_start_url))
        if settings.sso_region and not _REGION_RE.match(settings.sso_region):
            errors.append("PLATFORM_SSO_REGION is not a valid AWS region (e.g. us-east-1).")
        if settings.profile_arn and not _PROFILE_ARN_RE.match(settings.profile_arn):
            errors.append(
                "PLATFORM_PROFILE_ARN is not a CodeWhisperer profile ARN "
                "(arn:aws:codewhisperer:<region>:<account>:profile/<id>)."
            )
    errors.extend(_allowed_host_errors(settings.allowed_hosts))
    return errors
