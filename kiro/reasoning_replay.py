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
Helpers for replaying Kiro's reasoning into history (``REASONING_REPLAY``).

Anthropic clients send thinking blocks back with the signature Kiro produced.
Kiro accepts them in an assistant history entry as
``reasoningContent: {"reasoningText": {"text": ..., "signature": ...}}`` (the
format kiro-cli uses), so the model keeps its earlier reasoning across turns.

These helpers are pure: they read Anthropic content blocks and edit Kiro
payload dicts in place. Callers decide when to use them.
"""

import json
import re
from typing import Any, Dict, List, Optional

from kiro.payload_guards import check_payload_size


# Placeholder the gateway signs fake (tag-extracted) thinking with
# (``streaming_anthropic.generate_thinking_signature``). Kiro cannot verify it.
_PLACEHOLDER_SIGNATURE = re.compile(r"^sig_[0-9a-f]{32}$")


def is_real_signature(signature: Any) -> bool:
    """
    Whether a thinking block signature came from Kiro.

    Args:
        signature: The block's ``signature`` value.

    Returns:
        True for a non-empty string that is not the gateway placeholder.
    """
    return isinstance(signature, str) and bool(signature) and not _PLACEHOLDER_SIGNATURE.match(signature)


def _block_field(block: Any, name: str) -> Any:
    """Read a field from a content block given as a dict or a model object."""
    if isinstance(block, dict):
        return block.get(name)
    return getattr(block, name, None)


def reasoning_from_anthropic_content(content: Any) -> Optional[Dict[str, str]]:
    """
    Extract replayable reasoning from one Anthropic assistant message.

    kiro-cli keeps one reasoning record per assistant message, so several
    thinking blocks are joined in order and the last signature is used. The
    message is not replayed when any of its thinking blocks lacks a real
    signature, or when the joined text is empty.

    Args:
        content: The message ``content`` (string or list of content blocks).

    Returns:
        ``{"text": ..., "signature": ...}``, or None when nothing can be replayed.
    """
    if not isinstance(content, list):
        return None
    texts: List[str] = []
    signature: Optional[str] = None
    for block in content:
        if _block_field(block, "type") != "thinking":
            continue
        block_signature = _block_field(block, "signature")
        block_text = _block_field(block, "thinking")
        if not is_real_signature(block_signature) or not isinstance(block_text, (str, type(None))):
            return None
        texts.append(block_text or "")
        signature = block_signature
    text = "".join(texts)
    if signature is None or not text:
        return None
    return {"text": text, "signature": signature}


def _assistant_messages(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the history's assistantResponseMessage dicts, oldest first."""
    state = payload.get("conversationState")
    history = state.get("history") if isinstance(state, dict) else None
    if not isinstance(history, list):
        return []
    return [
        entry["assistantResponseMessage"]
        for entry in history
        if isinstance(entry, dict) and isinstance(entry.get("assistantResponseMessage"), dict)
    ]


def strip_reasoning(payload: Dict[str, Any]) -> int:
    """
    Remove every ``reasoningContent`` from the payload's history, in place.

    Args:
        payload: Kiro generation payload.

    Returns:
        Number of entries the reasoning was removed from.
    """
    removed = 0
    for message in _assistant_messages(payload):
        if message.pop("reasoningContent", None) is not None:
            removed += 1
    return removed


def _reasoning_bytes(reasoning: Any) -> int:
    """
    Bytes one ``reasoningContent`` adds to the compact serialized payload.

    ``check_payload_size`` uses compact separators, so removing the key from a
    dict that has other keys shrinks the payload by exactly the separator, the
    quoted key and the value.

    Args:
        reasoning: The ``reasoningContent`` value.

    Returns:
        Size in bytes of ``,"reasoningContent":<value>``.
    """
    value = json.dumps(reasoning, separators=(",", ":")).encode("utf-8")
    return len(',"reasoningContent":') + len(value)


def cap_reasoning(payload: Dict[str, Any], max_bytes: int, max_growth: Optional[float] = None) -> int:
    """
    Drop replayed reasoning, oldest first, until the payload is within budget.

    Two budgets apply: the serialized payload must not exceed ``max_bytes``, and
    the replayed reasoning must not add more than ``max_growth`` (a fraction) of
    the payload's size without it. Removing a leading run of reasoning keeps the
    later signatures valid, so the newest reasoning is kept as long as possible.
    Other history is never touched. The payload is serialized once; each drop
    subtracts that entry's measured size.

    Args:
        payload: Kiro generation payload, edited in place.
        max_bytes: Size limit for the serialized payload.
        max_growth: Largest share the reasoning may add (e.g. 0.25), or None for
            no growth limit.

    Returns:
        Number of entries the reasoning was removed from.
    """
    messages = [m for m in _assistant_messages(payload) if "reasoningContent" in m]
    if not messages:
        return 0
    sizes = [_reasoning_bytes(m["reasoningContent"]) for m in messages]
    size = check_payload_size(payload)
    reasoning_total = sum(sizes)
    base = size - reasoning_total
    removed = 0
    for message, reasoning_size in zip(messages, sizes):
        over_growth = max_growth is not None and reasoning_total > base * max_growth
        if size <= max_bytes and not over_growth:
            break
        del message["reasoningContent"]
        removed += 1
        size -= reasoning_size
        reasoning_total -= reasoning_size
    return removed
