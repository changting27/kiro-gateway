# -*- coding: utf-8 -*-

"""Unit tests for kiro.reasoning_replay (replaying Kiro reasoning into history)."""

import json

import pytest

from kiro.models_anthropic import TextContentBlock, ThinkingContentBlock
from kiro.reasoning_replay import (
    cap_reasoning,
    is_real_signature,
    reasoning_from_anthropic_content,
    strip_reasoning,
)


_REAL = "EtQBCkYICxgCKkCfakeSignatureForTests0001"
_PLACEHOLDER = "sig_" + "0123456789abcdef" * 2


def _payload(entries: list) -> dict:
    """Wrap history entries in a minimal Kiro payload."""
    return {"conversationState": {"history": entries, "currentMessage": {"userInputMessage": {"content": "next"}}}}


def _assistant(text: str, reasoning: dict = None) -> dict:
    """Build an assistantResponseMessage history entry, optionally with reasoningContent."""
    message = {"content": text}
    if reasoning is not None:
        message["reasoningContent"] = {"reasoningText": reasoning}
    return {"assistantResponseMessage": message}


def _user(text: str) -> dict:
    return {"userInputMessage": {"content": text}}


class TestIsRealSignature:
    """is_real_signature tells Kiro signatures from gateway placeholders."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (_REAL, True),
            ("", False),
            (None, False),
            (_PLACEHOLDER, False),
            ("sig_" + "a" * 31, True),
            ("sig_" + "A" * 32, True),
            (123, False),
        ],
        ids=["real", "empty", "none", "placeholder", "short-sig-prefix", "uppercase-hex", "non-string"],
    )
    def test_classification(self, value, expected):
        """What it does: only non-empty strings that are not the placeholder count as real."""
        assert is_real_signature(value) is expected


class TestReasoningFromAnthropicContent:
    """reasoning_from_anthropic_content extracts replayable reasoning from one assistant message."""

    def test_single_thinking_block(self):
        """What it does: one signed thinking block becomes text + signature."""
        content = [
            {"type": "thinking", "thinking": "plan the fix", "signature": _REAL},
            {"type": "text", "text": "Done."},
        ]

        assert reasoning_from_anthropic_content(content) == {"text": "plan the fix", "signature": _REAL}

    def test_two_blocks_join_text_and_keep_last_signature(self):
        """What it does: texts join in order; the last block's signature is used."""
        content = [
            {"type": "thinking", "thinking": "first ", "signature": "sig-one-real"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            {"type": "thinking", "thinking": "second", "signature": "sig-two-real"},
        ]

        assert reasoning_from_anthropic_content(content) == {"text": "first second", "signature": "sig-two-real"}

    def test_placeholder_signature_is_not_replayed(self):
        """What it does: a block signed by the gateway placeholder is not Kiro's reasoning."""
        content = [{"type": "thinking", "thinking": "x", "signature": _PLACEHOLDER}]

        assert reasoning_from_anthropic_content(content) is None

    def test_any_unsigned_block_disables_replay_for_the_message(self):
        """What it does: one signed and one unsigned block in the same message."""
        content = [
            {"type": "thinking", "thinking": "a", "signature": _REAL},
            {"type": "thinking", "thinking": "b", "signature": ""},
        ]

        assert reasoning_from_anthropic_content(content) is None

    def test_empty_text_with_real_signature_is_not_replayed(self):
        """What it does: an omitted-display block (empty text) carries nothing to replay."""
        content = [{"type": "thinking", "thinking": "", "signature": _REAL}]

        assert reasoning_from_anthropic_content(content) is None

    @pytest.mark.parametrize("content", ["plain text", None, [], [{"type": "text", "text": "hi"}]],
                             ids=["string", "none", "empty-list", "no-thinking"])
    def test_no_thinking_blocks(self, content):
        """What it does: content without thinking blocks gives None."""
        assert reasoning_from_anthropic_content(content) is None

    def test_pydantic_blocks(self):
        """What it does: parsed request models (not dicts) are read the same way."""
        content = [ThinkingContentBlock(thinking="model obj", signature=_REAL), TextContentBlock(text="ok")]

        assert reasoning_from_anthropic_content(content) == {"text": "model obj", "signature": _REAL}


class TestStripReasoning:
    """strip_reasoning removes every reasoningContent from history."""

    def test_removes_all_and_counts(self):
        """What it does: two entries with reasoning lose it; other fields stay."""
        payload = _payload([
            _user("q1"), _assistant("a1", {"text": "r1", "signature": "s1"}),
            _user("q2"), _assistant("a2", {"text": "r2", "signature": "s2"}),
        ])

        removed = strip_reasoning(payload)

        assert removed == 2
        assert payload["conversationState"]["history"][1] == {"assistantResponseMessage": {"content": "a1"}}
        assert "reasoningContent" not in json.dumps(payload)

    @pytest.mark.parametrize("payload", [{}, {"conversationState": {}}, _payload([])], ids=["empty", "no-history", "empty-history"])
    def test_payload_without_history(self, payload):
        """What it does: nothing to strip gives 0 and no error."""
        assert strip_reasoning(payload) == 0


class TestCapReasoning:
    """cap_reasoning drops the oldest reasoning first until the payload fits."""

    def _three(self) -> dict:
        return _payload([
            _user("q1"), _assistant("a1", {"text": "x" * 1000, "signature": "s1"}),
            _user("q2"), _assistant("a2", {"text": "y" * 1000, "signature": "s2"}),
            _user("q3"), _assistant("a3", {"text": "z" * 1000, "signature": "s3"}),
        ])

    def test_under_cap_keeps_everything(self):
        """What it does: a payload already under the cap is left unchanged."""
        payload = self._three()

        assert cap_reasoning(payload, 10_000_000) == 0
        assert json.dumps(payload).count("reasoningContent") == 3

    def test_oldest_dropped_first(self):
        """What it does: a cap that fits two of three entries removes only the oldest."""
        payload = self._three()
        from kiro.payload_guards import check_payload_size
        full = check_payload_size(payload)

        removed = cap_reasoning(payload, full - 500)

        history = payload["conversationState"]["history"]
        assert removed == 1
        assert "reasoningContent" not in history[1]["assistantResponseMessage"]
        assert "reasoningContent" in history[3]["assistantResponseMessage"]
        assert "reasoningContent" in history[5]["assistantResponseMessage"]

    def test_stops_when_nothing_left(self):
        """What it does: a cap below the payload without any reasoning strips all and stops."""
        payload = self._three()

        removed = cap_reasoning(payload, 10)

        assert removed == 3
        assert "reasoningContent" not in json.dumps(payload)
        assert payload["conversationState"]["history"][5]["assistantResponseMessage"]["content"] == "a3"


class TestCapReasoningGrowth:
    """cap_reasoning also bounds how much replayed reasoning adds to the payload."""

    def test_growth_limit_drops_oldest_until_within_ratio(self):
        """
        What it does: A large payload whose reasoning adds far more than the allowed share.
        Purpose: Oldest reasoning goes first until the reasoning adds at most max_growth of the
                 payload without it; the absolute limit (far above) does not interfere.
        """
        from kiro.payload_guards import check_payload_size

        entries = [_user("x" * 10_000)]
        for i in range(5):
            entries += [_assistant(f"a{i}", {"text": str(i) * 1000, "signature": "s"}), _user(f"q{i}")]
        payload = _payload(entries)
        base = check_payload_size(_payload([dict(e) if "userInputMessage" in e else
                                            {"assistantResponseMessage": {"content": e["assistantResponseMessage"]["content"]}}
                                            for e in entries]))

        removed = cap_reasoning(payload, 10_000_000, max_growth=0.25)

        kept = [e for e in payload["conversationState"]["history"] if "reasoningContent" in e.get("assistantResponseMessage", {})]
        assert check_payload_size(payload) <= base * 1.25
        assert removed >= 1 and kept, "oldest dropped, newest kept"
        assert kept[-1]["assistantResponseMessage"]["reasoningContent"]["reasoningText"]["text"] == "4" * 1000

    def test_large_payload_keeps_reasoning_within_growth(self):
        """
        What it does: A 1.5 MB payload (above the old fixed 900 KB cap) with modest reasoning.
        Purpose: Reasoning is kept as long as it adds less than max_growth and stays under max_bytes.
        """
        payload = _payload([_user("x" * 1_500_000), _assistant("a", {"text": "r" * 1000, "signature": "s"}), _user("q")])

        assert cap_reasoning(payload, 2_000_000, max_growth=0.15) == 0
        assert "reasoningContent" in json.dumps(payload)


class TestCapReasoningScale:
    """cap_reasoning stays fast on long Claude Code style histories."""

    def _long(self, turns: int) -> dict:
        entries = []
        for i in range(turns):
            entries.append(_user("u" * 4000))
            entries.append(_assistant("a" * 2000, {"text": "r" * 3000, "signature": "s" * 1500}))
        return _payload(entries)

    def test_many_drops_are_fast(self):
        """
        What it does: 400 turns (~4 MB) with a cap that forces most reasoning out.
        Purpose: Dropping is linear in the payload, not one full re-serialization per drop.
        """
        import time

        payload = self._long(400)
        started = time.perf_counter()
        removed = cap_reasoning(payload, 2_000_000, max_growth=0.25)
        elapsed = time.perf_counter() - started

        assert removed > 100
        assert elapsed < 0.2, f"cap took {elapsed:.2f}s"

    def test_result_matches_measured_size(self):
        """
        What it does: Same long history with both budgets.
        Purpose: The incremental size bookkeeping agrees with a real serialization afterwards.
        """
        from kiro.payload_guards import check_payload_size

        payload = self._long(120)
        cap_reasoning(payload, 1_100_000, max_growth=0.10)
        after = check_payload_size(payload)
        kept = sum(1 for e in payload["conversationState"]["history"] if "reasoningContent" in e.get("assistantResponseMessage", {}))
        without = check_payload_size({"conversationState": {
            "history": [{"assistantResponseMessage": {k: v for k, v in e["assistantResponseMessage"].items() if k != "reasoningContent"}}
                        if "assistantResponseMessage" in e else e for e in payload["conversationState"]["history"]],
            "currentMessage": payload["conversationState"]["currentMessage"]}})

        assert after <= 1_100_000
        assert after - without <= without * 0.10
        assert kept > 0

    def test_non_string_thinking_text_is_not_replayed(self):
        """
        What it does: A signed thinking block whose text is not a string.
        Purpose: The message is skipped instead of raising (a 500 for the client).
        """
        content = [{"type": "thinking", "thinking": ["not", "text"], "signature": _REAL}]

        assert reasoning_from_anthropic_content(content) is None
