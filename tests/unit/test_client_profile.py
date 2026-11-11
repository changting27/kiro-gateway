# -*- coding: utf-8 -*-

"""Unit tests for kiro.client_profile (kiro-cli / Kiro IDE request shapes).

The cli profile reproduces the GenerateAssistantResponse request captured from
kiro-cli 2.32.0. These tests pin the header values, the effort mapping, and the
model allow rule verified live (2026-11-11): Claude 4.6+ accept
additionalModelRequestFields; older Claude and non-Claude models return HTTP 400.
"""

import pytest

from kiro import client_profile as cp


class TestProfileSelection:
    """Profile switch and derived values."""

    def test_default_is_cli(self, cli_client_profile):
        """What it does: the cli profile reports KIRO_CLI origin."""
        assert cp.is_cli_profile() is True
        assert cp.origin() == "KIRO_CLI"

    def test_ide_profile(self, ide_client_profile):
        """What it does: the ide profile reports AI_EDITOR origin."""
        assert cp.is_cli_profile() is False
        assert cp.origin() == "AI_EDITOR"

    def test_unknown_value_falls_back_to_cli(self, monkeypatch):
        """What it does: a bad runtime value never selects the ide shape by accident."""
        monkeypatch.setattr("kiro.config.KIRO_CLIENT_PROFILE", "bogus")
        assert cp.active_profile() == cp.PROFILE_CLI


class TestCliHeaders:
    """kiro-cli header set."""

    def test_headers_match_captured_kiro_cli_request(self, monkeypatch):
        """What it does: reproduces the captured kiro-cli 2.32.0 header values."""
        monkeypatch.setattr("kiro.config.KIRO_CLI_VERSION", "2.32.0")
        headers = cp.cli_generation_headers("tok", 1, 3)

        assert headers["Authorization"] == "Bearer tok"
        assert headers["Content-Type"] == "application/x-amz-json-1.0"
        assert headers["x-amz-target"] == "AmazonCodeWhispererStreamingService.GenerateAssistantResponse"
        assert headers["User-Agent"] == (
            "aws-sdk-rust/1.3.15 ua/2.1 api/codewhispererstreaming/0.1.17975 os/linux lang/rust/1.94.1 "
            "exec-env/AmazonQ-For-CLI Version/2.32.0 acp-client/kiro-tui md/appVersion-2.32.0 app/AmazonQ-For-CLI"
        )
        assert headers["x-amz-user-agent"].endswith("acp-client/kiro-tui m/F app/AmazonQ-For-CLI")
        assert headers["x-amzn-codewhisperer-optout"] == "false"
        assert headers["x-kiro-attempt"] == "1;max=3"
        assert headers["amz-sdk-request"] == "attempt=1; max=3"
        assert "x-amzn-kiro-agent-mode" not in headers
        assert "KiroIDE" not in headers["User-Agent"]

    def test_attempt_beyond_cli_budget_is_reported(self):
        """What it does: attempts above kiro-cli's 3 still produce a consistent header."""
        assert cp.cli_generation_headers("t", 2, 9)["x-kiro-attempt"] == "2;max=3"
        assert cp.cli_generation_headers("t", 5, 9)["amz-sdk-request"] == "attempt=5; max=5"

    def test_invocation_id_is_unique(self):
        """What it does: each request gets its own amz-sdk-invocation-id."""
        a = cp.cli_generation_headers("t", 1, 3)["amz-sdk-invocation-id"]
        b = cp.cli_generation_headers("t", 1, 3)["amz-sdk-invocation-id"]
        assert a != b


class TestEffort:
    """Reasoning effort mapping and model allow rule."""

    @pytest.mark.parametrize(("raw", "expected"), [
        ("low", "low"), ("medium", "medium"), ("high", "high"), ("xhigh", "xhigh"), ("max", "max"),
        ("HIGH", "high"), (" max ", "max"), ("minimal", "low"),
        ("none", None), ("bogus", None), ("", None), (None, None), (3, None),
    ])
    def test_normalize_effort(self, raw, expected):
        """What it does: maps client values to Kiro levels; Kiro rejects anything else with 400."""
        assert cp.normalize_effort(raw) == expected

    @pytest.mark.parametrize(("model", "expected"), [
        ("claude-opus-5.5", True), ("claude-opus-5", True), ("claude-sonnet-5.5", True),
        ("claude-sonnet-5", True), ("claude-haiku-5.5", True), ("claude-opus-4.8", True),
        ("claude-opus-4.7", True), ("claude-opus-4.6", True), ("claude-sonnet-4.6", True),
        ("claude-opus-4.5", False), ("claude-sonnet-4.5", False), ("claude-haiku-4.5", False),
        ("claude-sonnet-4", False), ("deepseek-3.2", False), ("glm-5", False),
        ("gpt-5.6-sol", False), ("minimax-m2.5", False), ("qwen3-coder-next", False),
        ("auto", False), ("", False),
    ])
    def test_model_supports_effort(self, model, expected):
        """What it does: matches the live-verified support matrix."""
        assert cp.model_supports_effort(model) is expected

    def test_effort_fields_only_in_cli_profile(self, cli_client_profile):
        """What it does: builds additionalModelRequestFields for supported models."""
        assert cp.effort_request_fields("claude-opus-4.8", "max") == {"output_config": {"effort": "max"}}
        assert cp.effort_request_fields("claude-sonnet-4.5", "max") is None
        assert cp.effort_request_fields("claude-opus-4.8", None) is None

    def test_effort_fields_absent_in_ide_profile(self, ide_client_profile):
        """What it does: the ide profile never sends the field."""
        assert cp.effort_request_fields("claude-opus-4.8", "max") is None
