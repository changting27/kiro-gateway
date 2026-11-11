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
Client profile for GenerateAssistantResponse requests.

The gateway can shape generation requests like one of two official Kiro clients:

* ``cli`` (default): the kiro-cli wire format, captured from kiro-cli 2.32.0
  (2026-11-11). Rust SDK user agent, ``origin: KIRO_CLI``, ``agentTaskType: vibe``,
  ``envState`` on the current message, ``messageId`` on assistant history
  entries, no ``modelId`` on history user messages, empty ``content`` on tool
  turns, the system prompt as its own history exchange, and reasoning effort in
  ``additionalModelRequestFields.output_config.effort``.
* ``ide``: the previous Kiro IDE shape (``origin: AI_EDITOR``, JS SDK user agent,
  placeholder text on tool turns, system prompt merged into the first user
  message, no effort field).

Select with ``KIRO_CLIENT_PROFILE``. Only generation requests use the profile;
the ``/mcp`` endpoint keeps the IDE identity it requires.
"""

import re
import uuid
from typing import Any, Dict, Optional

import kiro.config as config


PROFILE_CLI: str = "cli"
PROFILE_IDE: str = "ide"

ORIGIN_CLI: str = "KIRO_CLI"
ORIGIN_IDE: str = "AI_EDITOR"

GENERATE_TARGET: str = "AmazonCodeWhispererStreamingService.GenerateAssistantResponse"

# Assistant reply that closes the system-prompt exchange in the cli profile
# (kiro-cli sends its context the same way: a user entry followed by an ack).
SYSTEM_PROMPT_ACK: str = "I will follow these instructions."

# Retry budget kiro-cli reports in x-kiro-attempt / amz-sdk-request.
KIRO_CLI_MAX_ATTEMPTS: int = 3

# Effort levels accepted by Kiro (kiro-cli --effort; other values return HTTP 400).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

# OpenAI reasoning_effort values that have no Kiro level of their own.
_EFFORT_ALIASES: Dict[str, str] = {"minimal": "low"}

# Claude models that accept additionalModelRequestFields (verified live 2026-11-11):
# 4.6 and later. Older Claude models and non-Claude models reject the field with
# HTTP 400, so it is only sent when this pattern matches.
_EFFORT_MODEL_PATTERN = re.compile(r"^claude-(?:opus|sonnet|haiku)-(\d+)(?:\.(\d+))?$")
_EFFORT_MIN_VERSION = (4, 6)


def active_profile() -> str:
    """
    Return the configured client profile.

    Returns:
        ``PROFILE_CLI`` or ``PROFILE_IDE``.
    """
    return PROFILE_IDE if config.KIRO_CLIENT_PROFILE == PROFILE_IDE else PROFILE_CLI


def is_cli_profile() -> bool:
    """
    Whether generation requests use the kiro-cli wire format.

    Returns:
        True for the ``cli`` profile.
    """
    return active_profile() == PROFILE_CLI


def origin() -> str:
    """
    Return the ``origin`` value for user messages.

    Returns:
        ``KIRO_CLI`` (cli profile) or ``AI_EDITOR`` (ide profile).
    """
    return ORIGIN_CLI if is_cli_profile() else ORIGIN_IDE


def new_message_id() -> str:
    """
    Generate a ``messageId`` for an assistant history entry (cli profile).

    Returns:
        A random UUID string.
    """
    return str(uuid.uuid4())


def cli_user_agent() -> str:
    """
    Return the kiro-cli ``User-Agent`` header value.

    Returns:
        Rust SDK user agent string for ``KIRO_CLI_VERSION``.
    """
    version = config.KIRO_CLI_VERSION
    return (
        "aws-sdk-rust/1.3.15 ua/2.1 api/codewhispererstreaming/0.1.17975 os/linux "
        f"lang/rust/1.94.1 exec-env/AmazonQ-For-CLI Version/{version} acp-client/kiro-tui "
        f"md/appVersion-{version} app/AmazonQ-For-CLI"
    )


def cli_amz_user_agent() -> str:
    """
    Return the kiro-cli ``x-amz-user-agent`` header value.

    Returns:
        Rust SDK x-amz-user-agent string for ``KIRO_CLI_VERSION``.
    """
    version = config.KIRO_CLI_VERSION
    return (
        "aws-sdk-rust/1.3.15 ua/2.1 api/codewhispererstreaming/0.1.17975 os/linux "
        f"lang/rust/1.94.1 exec-env/AmazonQ-For-CLI Version/{version} acp-client/kiro-tui "
        "m/F app/AmazonQ-For-CLI"
    )


def cli_generation_headers(token: str, attempt: int, max_attempts: int) -> Dict[str, str]:
    """
    Build kiro-cli style headers for a GenerateAssistantResponse request.

    Args:
        token: Access token.
        attempt: 1-based attempt number.
        max_attempts: Total attempts allowed.

    Returns:
        Header dict matching the captured kiro-cli request.
    """
    # kiro-cli's SDK retry policy is 3 attempts; the gateway may allow more
    # (INVALID_MODEL_ID budget), so report 3 until an attempt exceeds it.
    max_attempts = max(KIRO_CLI_MAX_ATTEMPTS, attempt)
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/x-amz-json-1.0",
        "x-amz-target": GENERATE_TARGET,
        "User-Agent": cli_user_agent(),
        "x-amz-user-agent": cli_amz_user_agent(),
        "x-amzn-codewhisperer-optout": "false",
        "x-kiro-attempt": f"{attempt};max={max_attempts}",
        "amz-sdk-request": f"attempt={attempt}; max={max_attempts}",
        "amz-sdk-invocation-id": str(uuid.uuid4()),
    }


def normalize_effort(value: Any) -> Optional[str]:
    """
    Map a client effort value to a Kiro effort level.

    Args:
        value: Effort from the client (Anthropic ``output_config.effort``, OpenAI
            ``reasoning_effort`` or Responses ``reasoning.effort``).

    Returns:
        One of ``EFFORT_LEVELS``, or None when the value is missing, ``none``
        (reasoning disabled) or unknown.
    """
    if not isinstance(value, str):
        return None
    level = value.strip().lower()
    level = _EFFORT_ALIASES.get(level, level)
    return level if level in EFFORT_LEVELS else None


def model_supports_effort(model_id: str) -> bool:
    """
    Whether Kiro accepts ``additionalModelRequestFields`` for a model.

    Args:
        model_id: Kiro model id (normalized, e.g. ``claude-opus-4.8``).

    Returns:
        True for Claude opus/sonnet/haiku 4.6 and later.
    """
    match = _EFFORT_MODEL_PATTERN.match(model_id or "")
    if not match:
        return False
    version = (int(match.group(1)), int(match.group(2) or 0))
    return version >= _EFFORT_MIN_VERSION


def effort_request_fields(model_id: str, effort: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Build ``additionalModelRequestFields`` for a reasoning effort, if applicable.

    Args:
        model_id: Kiro model id.
        effort: Normalized effort level, or None.

    Returns:
        ``{"output_config": {"effort": effort}}`` in the cli profile for models
        that accept it; otherwise None.
    """
    if effort is None or not is_cli_profile() or not model_supports_effort(model_id):
        return None
    return {"output_config": {"effort": effort}}
