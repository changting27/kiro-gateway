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
kiro-cli database writer for a finished device-code login.

``write_kiro_cli_db`` writes a login's client registration and tokens as a
kiro-cli SQLite database, the format ``KiroAuthManager`` loads and refreshes.

No log line, exception message or repr in this module contains a token,
client id or client secret.
"""

import datetime
import json
import math
import os
import secrets
import sqlite3
from pathlib import Path

from loguru import logger

from kiro.platform.oidc import OIDC_SCOPES, ClientRegistration, TokenSet

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_OAUTH_FLOW = "DeviceCode"
_TOKEN_KEY = "kirocli:odic:token"
_REGISTRATION_KEY = "kirocli:odic:device-registration"
_PROFILE_STATE_KEY = "api.codewhisperer.profile"


def _format_timestamp(value: float) -> str:
    """
    Args:
        value: Unix time.

    Returns:
        "YYYY-MM-DDTHH:MM:SSZ" in UTC (fractions are dropped, never rounded up).
    """
    moment = datetime.datetime.fromtimestamp(math.floor(value), datetime.timezone.utc)
    return moment.strftime(_TIMESTAMP_FORMAT)


def _make_private_dirs(directory: Path) -> None:
    """
    Create a directory and its missing parents; each one created gets mode 0700.

    Args:
        directory: Directory to create.

    Raises:
        OSError: If a directory cannot be created.
    """
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for path in reversed(missing):
        path.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)  # mkdir's mode is reduced by the umask; best effort on Windows


def _fill_kiro_cli_db(
    conn: sqlite3.Connection,
    *,
    registration: ClientRegistration,
    tokens: TokenSet,
    region: str,
    start_url: str,
    profile_arn: str,
) -> None:
    """
    Create the kiro-cli tables and rows in an empty database.

    Args:
        conn: Connection to the new database.
        registration: The login's client.
        tokens: The login's tokens.
        region: IAM Identity Center region.
        start_url: IAM Identity Center start URL.
        profile_arn: CodeWhisperer profile ARN.
    """
    token = {
        "access_token": tokens.access_token,
        "refresh_token": tokens.refresh_token,
        "expires_at": _format_timestamp(tokens.expires_at),
        "region": region,
        "start_url": start_url,
        "oauth_flow": _OAUTH_FLOW,
        "scopes": list(OIDC_SCOPES),
    }
    device_registration = {
        "client_id": registration.client_id,
        "client_secret": registration.client_secret,
        "client_secret_expires_at": _format_timestamp(registration.expires_at),
        "region": region,
        "oauth_flow": _OAUTH_FLOW,
        "scopes": list(OIDC_SCOPES),
    }
    with conn:
        conn.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value BLOB)")
        conn.executemany(
            "INSERT INTO auth_kv (key, value) VALUES (?, ?)",
            [
                (_TOKEN_KEY, json.dumps(token)),
                (_REGISTRATION_KEY, json.dumps(device_registration)),
            ],
        )
        conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?)",
            (_PROFILE_STATE_KEY, json.dumps({"arn": profile_arn})),
        )


def write_kiro_cli_db(
    path: Path,
    *,
    registration: ClientRegistration,
    tokens: TokenSet,
    region: str,
    start_url: str,
    profile_arn: str,
) -> None:
    """
    Write a login as a kiro-cli database, replacing any file at ``path``.

    The database is built in ``<path>.tmp-<random>`` in the same directory
    (created with mode 0700 when missing), made mode 0600, and moved over
    ``path`` with os.replace, so a reader sees the old file or the new one,
    never a partial one. No temp file remains on success or failure.

    Args:
        path: Database file to write.
        registration: The login's client.
        tokens: The login's tokens.
        region: IAM Identity Center region.
        start_url: IAM Identity Center start URL.
        profile_arn: CodeWhisperer profile ARN.

    Raises:
        OSError: If a directory or file cannot be written.
        sqlite3.Error: If SQLite cannot build the database.
    """
    path = Path(path)
    _make_private_dirs(path.parent)
    temp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    done = False
    try:
        # Created 0600 before any secret is written into it
        os.close(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.chmod(temp, 0o600)
        conn = sqlite3.connect(str(temp))
        try:
            _fill_kiro_cli_db(
                conn, registration=registration, tokens=tokens, region=region,
                start_url=start_url, profile_arn=profile_arn,
            )
        finally:
            conn.close()
        os.replace(temp, path)
        done = True
    finally:
        if not done:
            for leftover in (temp, Path(f"{temp}-journal")):
                try:
                    leftover.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.warning(
                        f"Could not delete the temporary file {leftover.name}: {type(e).__name__}"
                    )
