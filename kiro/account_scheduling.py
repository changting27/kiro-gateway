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
Helpers for balanced account scheduling (``ACCOUNT_SCHEDULING=balanced``).

* Session keys: a stable id per client conversation, so a conversation stays on
  one account (switching mid-conversation loses the upstream prompt cache).
* Credit metering: Kiro reports the credits each response consumed in its
  ``meteringEvent``. The stream parser records them through a per-request
  meter bound by the shared executor, so the account manager can estimate live
  utilization between usage polls and the team platform can charge the member.
  ``positive_credits`` is the one validator for credit amounts, used here and
  by the platform's ledger and request ticket.
* Utilization: ``(polled usage + credits metered since the poll) / total cap``.
"""

import hashlib
import json
import math
from contextvars import ContextVar
from typing import Any, Callable, Optional

from loguru import logger

from kiro.usage_limits import UsageSnapshot


# Characters of the first user message / system prompt used for a fallback key.
_SESSION_TEXT_PREFIX = 2000

# Per-request sink for metered credits; None until the shared executor binds one.
_credit_sink: ContextVar[Optional[Callable[[float], None]]] = ContextVar(
    "kiro_credit_sink", default=None
)


# ==================================================================================================
# Session keys
# ==================================================================================================

def _session_id_from_metadata(metadata: Any) -> Optional[str]:
    """
    Read a client session id from request metadata.

    Claude Code sends ``metadata.user_id`` as a JSON string containing
    ``session_id``; other clients may send ``session_id`` directly.

    Args:
        metadata: The request ``metadata`` value.

    Returns:
        The session id, or None.
    """
    if not isinstance(metadata, dict):
        return None
    direct = metadata.get("session_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    user_id = metadata.get("user_id")
    if isinstance(user_id, str) and user_id.strip().startswith("{"):
        try:
            parsed = json.loads(user_id)
        except json.JSONDecodeError:
            return None
        session_id = parsed.get("session_id") if isinstance(parsed, dict) else None
        if isinstance(session_id, str) and session_id.strip():
            return session_id.strip()
    return None


def _first_user_text(messages: Any) -> str:
    """
    Return the text of the first user message.

    Args:
        messages: Request messages as dicts (``model_dump`` output).

    Returns:
        Text of the first user message, or "".
    """
    if not isinstance(messages, list):
        return ""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                block.get("text", "") for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            )
        return ""
    return ""


def derive_session_key(
    metadata: Any = None,
    messages: Any = None,
    system: Any = None,
) -> Optional[str]:
    """
    Derive a stable key identifying a client conversation.

    Uses the client's session id when present; otherwise hashes the system
    prompt and the first user message, which do not change as the conversation
    grows.

    Args:
        metadata: Request metadata (Anthropic ``metadata``).
        messages: Request messages as dicts.
        system: System prompt (string or content blocks).

    Returns:
        A short key (``s:...`` for client ids, ``h:...`` for hashes), or None
        when the request carries nothing to key on.
    """
    session_id = _session_id_from_metadata(metadata)
    if session_id:
        return "s:" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]

    first_user = _first_user_text(messages)[:_SESSION_TEXT_PREFIX]
    if isinstance(system, list):
        system_text = "\n".join(
            block.get("text", "") for block in system
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    else:
        system_text = system if isinstance(system, str) else ""
    system_text = system_text[:_SESSION_TEXT_PREFIX]
    if not first_user and not system_text:
        return None
    digest = hashlib.sha256(f"{system_text}\x00{first_user}".encode("utf-8")).hexdigest()
    return "h:" + digest[:24]


# ==================================================================================================
# Credit metering
# ==================================================================================================

def positive_credits(value: Any) -> Optional[float]:
    """
    Validate a credit amount.

    Args:
        value: Untrusted amount (a meteringEvent value, an admin's input).

    Returns:
        The amount as float when it is a finite number greater than 0, else None
        (booleans and integers too large for a float are rejected).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        credits = float(value)
    except OverflowError:
        return None
    if not math.isfinite(credits) or credits <= 0:
        return None
    return credits


def bind_credit_sink(sink: Optional[Callable[[float], None]]) -> None:
    """
    Bind the credit sink for the current request context.

    The binding is inherited by the streaming response that runs after the
    route returns.

    Args:
        sink: Callable receiving each metered credit amount, or None to unbind.
    """
    _credit_sink.set(sink)


def record_credits(value: Any) -> None:
    """
    Record credits reported by a Kiro ``meteringEvent``.

    The shared executor binds a sink for every generation request: on the
    account-system path it feeds the account pool and the member's request
    ticket, on the legacy path only the ticket. No-op when no sink is bound
    and for values positive_credits() rejects.

    Args:
        value: The metered amount (``meteringEvent.usage``).
    """
    sink = _credit_sink.get()
    if sink is None:
        return
    credits = positive_credits(value)
    if credits is None:
        return
    try:
        sink(credits)
    except (ValueError, TypeError, KeyError) as error:
        logger.debug(f"Credit sink rejected {credits}: {error}")


# ==================================================================================================
# Utilization
# ==================================================================================================

def utilization(snapshot: Optional[UsageSnapshot], metered_since_snapshot: float) -> Optional[float]:
    """
    Estimate an account's current credit utilization.

    Args:
        snapshot: Last polled usage snapshot, or None.
        metered_since_snapshot: Credits metered locally after the snapshot.

    Returns:
        ``(usage + metered) / total_cap``, or None when no usable snapshot exists.
    """
    if snapshot is None or snapshot.total_cap <= 0:
        return None
    return (snapshot.current_usage + max(0.0, metered_since_snapshot)) / snapshot.total_cap
