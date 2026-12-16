# -*- coding: utf-8 -*-

"""
Unit tests for kiro.log_redaction: one-time invite and join tokens are cut
out of request paths before any log sink sees them (Ruling R29).
"""

import pytest

from kiro.log_redaction import REDACTED, redact_path, redact_text

TOKEN = "tok-EXAMPLE-0123456789abcdef"


class TestRedactPathSuccess:
    """Paths with a one-time token segment."""

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            (f"/invite/{TOKEN}", "/invite/<redacted>"),
            (f"/join/{TOKEN}", "/join/<redacted>"),
            (f"/api/invite/{TOKEN}", "/api/invite/<redacted>"),
            (f"/api/join/{TOKEN}", "/api/join/<redacted>"),
            (f"/api/invite/{TOKEN}/redeem", "/api/invite/<redacted>/redeem"),
            (f"/api/join/{TOKEN}/flows/abc", "/api/join/<redacted>/flows/abc"),
            (f"/invite/{TOKEN}/", "/invite/<redacted>/"),
            (f"/invite/{TOKEN}?lang=zh", "/invite/<redacted>?lang=zh"),
            (f"/api/join/{TOKEN}/flows?x=1", "/api/join/<redacted>/flows?x=1"),
            (f"/join/{TOKEN}#step2", "/join/<redacted>#step2"),
        ],
    )
    def test_token_segment_is_replaced(self, path: str, expected: str) -> None:
        """
        What it does: Redacts the segment after each one-time-token prefix.
        Purpose: Further segments, a trailing slash, the query string and a fragment
        stay; the token never does.
        """
        result = redact_path(path)

        assert result == expected
        assert TOKEN not in result
        assert REDACTED == "<redacted>"

    def test_percent_encoded_token_is_redacted(self) -> None:
        """
        What it does: A token containing characters uvicorn percent-encodes.
        Purpose: Uvicorn's access line quotes the path; the encoded form is redacted too.
        """
        assert redact_path("/invite/a%2Fb%20c/x") == "/invite/<redacted>/x"


class TestRedactPathEdgeCases:
    """Paths that must come back unchanged."""

    @pytest.mark.parametrize(
        "path",
        [
            "", "/", "/health", "/v1/messages", "/v1/chat/completions?stream=true",
            "/invite", "/invite/", "/join/", "/api/invite", "/api/join/",
            "/invite?token=x", "/admin/invite/abc", "/v1/join/abc", "/static/invite.js",
            "/api/admin/accounts/owner-invite", "/invites/abc", "/joined/abc",
            "/api/invites/abc", "/x/api/join/abc", "invite/abc",
        ],
    )
    def test_other_paths_are_unchanged(self, path: str) -> None:
        """
        What it does: Paths without a token segment right after a known prefix.
        Purpose: Only /invite/, /join/, /api/invite/ and /api/join/ at the start of
        the path are redacted; lookalike prefixes and empty segments are left alone.
        """
        assert redact_path(path) == path

    def test_prefix_match_is_case_sensitive(self) -> None:
        """
        What it does: An upper-case prefix.
        Purpose: Routes are case-sensitive, so /Invite/x is not an invite route (404).
        """
        assert redact_path("/Invite/abc") == "/Invite/abc"

    def test_double_slash_after_prefix_is_unchanged(self) -> None:
        """
        What it does: An empty segment after the prefix.
        Purpose: Nothing to redact; the later segments are not mistaken for the token.
        """
        assert redact_path("/invite//abc") == "/invite//abc"


class TestRedactTextSuccess:
    """Free text holding one or more invite or join token paths."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (f"/invite/{TOKEN}", "/invite/<redacted>"),
            (
                f'127.0.0.1:5 - "GET /api/join/{TOKEN}/flows/abc?x=1 HTTP/1.1" 200',
                '127.0.0.1:5 - "GET /api/join/<redacted>/flows/abc?x=1 HTTP/1.1" 200',
            ),
            (
                f"Open https://gw.example.com/invite/{TOKEN} to join",
                "Open https://gw.example.com/invite/<redacted> to join",
            ),
            (f"bad path '/api/invite/{TOKEN}'", "bad path '/api/invite/<redacted>'"),
            (f'url="/join/{TOKEN}"', 'url="/join/<redacted>"'),
            (f"(/join/{TOKEN})", "(/join/<redacted>)"),
            (f"/join/{TOKEN}#step2", "/join/<redacted>#step2"),
            (f"/invite/{TOKEN}\nnext line", "/invite/<redacted>\nnext line"),
            (
                f"/invite/{TOKEN} and /api/join/{TOKEN}-2/start",
                "/invite/<redacted> and /api/join/<redacted>/start",
            ),
            ("/invite/a%2Fb%20c/x", "/invite/<redacted>/x"),
        ],
        ids=[
            "bare-path", "access-line", "full-url", "single-quotes", "double-quotes",
            "parentheses", "fragment", "newline", "two-tokens", "percent-encoded",
        ],
    )
    def test_every_token_segment_is_replaced(self, text: str, expected: str) -> None:
        """
        What it does: Redacts token segments found anywhere in a message.
        Purpose: A token in a URL, a quoted path or a second path of the same line is
        replaced; the text around it is kept.
        """
        result = redact_text(text)

        assert result == expected
        assert TOKEN not in result


class TestRedactTextEdgeCases:
    """Text that must come back unchanged, and repeated redaction."""

    @pytest.mark.parametrize(
        "text",
        [
            "", "plain message", "/health", "/v1/messages",
            "/invite", "/invite/", "/join/ next", "/invite//abc", "/invite?token=x",
            "/invites/abc", "/joined/abc", "/api/invites/abc", "invite/abc",
            "/Invite/abc", "/api/admin/members/5/invite HTTP/1.1",
            "/static/invite.js", "/api/admin/accounts/owner-invite",
        ],
    )
    def test_text_without_a_token_segment_is_unchanged(self, text: str) -> None:
        """
        What it does: Messages without a segment right after /invite/ or /join/.
        Purpose: Only real token segments are replaced; lookalikes and empty segments stay.
        """
        assert redact_text(text) == text

    def test_redaction_is_idempotent(self) -> None:
        """
        What it does: Redacts a message twice.
        Purpose: The placeholder itself is never treated as a token.
        """
        once = redact_text(f"/invite/{TOKEN} /join/{TOKEN}")

        assert redact_text(once) == once == "/invite/<redacted> /join/<redacted>"

    def test_redact_path_still_redacts_only_at_the_start(self) -> None:
        """
        What it does: Runs redact_path on a path whose token prefix is not at the start.
        Purpose: redact_path keeps its path-only contract; redact_text is the free-text form.
        """
        assert redact_path(f"/x/join/{TOKEN}") == f"/x/join/{TOKEN}"
        assert redact_text(f"/x/join/{TOKEN}") == "/x/join/<redacted>"
