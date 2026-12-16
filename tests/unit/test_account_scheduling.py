# -*- coding: utf-8 -*-

"""Unit tests for kiro.account_scheduling (session keys, credit metering, utilization)."""

import json

import pytest

from kiro import account_scheduling as sched
from kiro.usage_limits import UsageSnapshot


def _snap(current: float, limit: float, overage: float = 0.0, enabled: bool = False) -> UsageSnapshot:
    return UsageSnapshot(current_usage=current, usage_limit=limit, overage_cap=overage,
                         overage_enabled=enabled, next_reset_at=None, user_id_hash=None, fetched_at=0.0)


class TestDeriveSessionKey:
    """Stable conversation keys."""

    def test_claude_code_session_id(self):
        """What it does: uses session_id from Claude Code's metadata.user_id JSON."""
        meta = {"user_id": json.dumps({"device_id": "d", "account_uuid": "", "session_id": "abc"})}
        key = sched.derive_session_key(meta, [{"role": "user", "content": "x"}], "sys")
        assert key.startswith("s:")
        assert key == sched.derive_session_key(meta, [{"role": "user", "content": "other"}], None)
        other = {"user_id": json.dumps({"session_id": "def"})}
        assert sched.derive_session_key(other) != key

    def test_direct_session_id(self):
        """What it does: accepts metadata.session_id as well."""
        assert sched.derive_session_key({"session_id": "abc"}).startswith("s:")

    def test_hash_is_stable_as_conversation_grows(self):
        """What it does: the fallback key ignores later messages."""
        first = [{"role": "user", "content": "Fix the bug in parser.py"}]
        grown = first + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}]
        key = sched.derive_session_key(None, first, "You are helpful")
        assert key.startswith("h:")
        assert key == sched.derive_session_key(None, grown, "You are helpful")
        assert key != sched.derive_session_key(None, first, "Different system")

    def test_content_blocks_and_system_blocks(self):
        """What it does: block-form content and system are hashed by their text."""
        a = sched.derive_session_key(None, [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                                     [{"type": "text", "text": "sys"}])
        b = sched.derive_session_key(None, [{"role": "user", "content": "hi"}], "sys")
        assert a == b

    @pytest.mark.parametrize("meta", [None, "x", {"user_id": "plain"}, {"user_id": "{bad json"},
                                      {"user_id": json.dumps({"session_id": ""})}, {"session_id": "  "}])
    def test_unusable_metadata_falls_back(self, meta):
        """What it does: bad metadata never raises and falls back to the hash."""
        assert sched.derive_session_key(meta, [{"role": "user", "content": "q"}]).startswith("h:")

    def test_nothing_to_key_on(self):
        """What it does: returns None for empty requests."""
        assert sched.derive_session_key(None, [], None) is None
        assert sched.derive_session_key(None, [{"role": "assistant", "content": "x"}], "") is None


class TestRecordCredits:
    """Credit sink binding."""

    def test_no_sink_is_noop(self):
        """What it does: recording outside an account-system request does nothing."""
        sched.bind_credit_sink(None)
        sched.record_credits(1.0)

    def test_valid_values_reach_sink(self):
        """What it does: positive finite numbers are forwarded."""
        seen = []
        sched.bind_credit_sink(seen.append)
        try:
            for value in (0.5, 2, 0, -1, float("nan"), float("inf"), True, "1", None, {"usage": 1}):
                sched.record_credits(value)
        finally:
            sched.bind_credit_sink(None)
        assert seen == [0.5, 2.0]

    def test_sink_error_is_swallowed(self):
        """What it does: a failing sink never breaks the stream."""
        def bad(_value: float) -> None:
            raise ValueError("boom")
        sched.bind_credit_sink(bad)
        try:
            sched.record_credits(1.0)
        finally:
            sched.bind_credit_sink(None)

    def test_integer_too_large_for_a_float_is_ignored(self):
        """
        What it does: a meteringEvent whose usage is an integer beyond float range.
        Purpose: the value is dropped like any other invalid amount; float() would
        raise OverflowError into the stream parser.
        """
        seen = []
        sched.bind_credit_sink(seen.append)
        try:
            sched.record_credits(10**400)
        finally:
            sched.bind_credit_sink(None)
        assert seen == []


class TestPositiveCredits:
    """The one credit-amount validator shared with the team platform."""

    @pytest.mark.parametrize("value, expected", [(0.5, 0.5), (2, 2.0), (1e308, 1e308)])
    def test_finite_positive_numbers_are_floats(self, value, expected):
        """What it does: finite numbers above 0 come back as float."""
        result = sched.positive_credits(value)
        assert result == expected and isinstance(result, float)

    @pytest.mark.parametrize(
        "value",
        [0, 0.0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, False, "1", None,
         {"usage": 1}, 10**400],
    )
    def test_invalid_amounts_are_none(self, value):
        """What it does: zero, negatives, non-finite, booleans, non-numbers, huge ints."""
        assert sched.positive_credits(value) is None

    def test_platform_uses_the_same_validator(self):
        """
        What it does: compares the platform's validator with this module's.
        Purpose: the ledger, the ticket and the stream meter accept exactly the same
        amounts, because there is one implementation.
        """
        from kiro.platform import allowance, ticket

        assert allowance.positive_credits is sched.positive_credits
        assert ticket.positive_credits is sched.positive_credits


class TestUtilization:
    """Utilization estimate."""

    def test_includes_metered_credits(self):
        """What it does: polled usage plus local credits over the base cap."""
        assert sched.utilization(_snap(100, 1000), 50) == pytest.approx(0.15)

    def test_uses_overage_cap_when_enabled(self):
        """What it does: the cap includes overage only when overage is enabled."""
        assert sched.utilization(_snap(1200, 1000, 500, True), 0) == pytest.approx(0.8)
        assert sched.utilization(_snap(1200, 1000, 500, False), 0) == pytest.approx(1.2)

    def test_unknown_or_zero_cap(self):
        """What it does: no snapshot or a zero cap yields None."""
        assert sched.utilization(None, 10) is None
        assert sched.utilization(_snap(0, 0), 0) is None

    def test_negative_metered_ignored(self):
        """What it does: a negative local delta never lowers the estimate."""
        assert sched.utilization(_snap(100, 1000), -50) == pytest.approx(0.1)
