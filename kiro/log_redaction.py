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
Redaction of one-time tokens in request paths before they reach a log sink.

Invite and join links carry a one-time token as a path segment
(/invite/<token>, /join/<token>, /api/invite/<token>, /api/join/<token>/...).
Whoever reads a log line holding that path could use the token, so every
place that logs a request path passes it through redact_path() first, and
main's stdlib log interception passes every formatted message through
redact_text(), which also finds percent-encoded paths (%2Fjoin%2F<token>).

This module has no dependencies on the rest of the gateway, so any module
(observability, main's log interception) can import it.
"""

import re

# Replaces the token segment
REDACTED = "<redacted>"

# A token-carrying prefix at the start of the path, then the token segment
# (up to the next "/", "?" or "#"). An empty segment is not a token.
_TOKEN_PATH_RE = re.compile(r"^(/(?:api/)?(?:invite|join)/)[^/?#]+")

# In free text, a gateway path starts where the text starts, after one of
# these characters (":" as in "Location:/join/<token>"), or right after
# scheme://host. Any other character before the prefix (a letter, a digit,
# "/", ".") puts it inside a longer path such as /srv/app/join/views.py,
# which is left alone.
_TEXT_PATH_START = r"(?<![^\s'\"`(\[{<=,;:])"
# scheme://host, plain or percent-encoded (https%3A%2F%2Fhost). The scheme
# must start a word, so a long run of letters is scanned once, not once per
# position (which would make the search quadratic).
_TEXT_URL_AUTHORITY = (
    r"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]*(?:://|(?i:%3a%2f%2f))[^/%\s'\"<>]*"
)
# A plain token segment ends at "/", "?", "#", whitespace, a quote, a bracket,
# "," or ";" (none appear in a real token), so REDACTED is never matched again.
_TEXT_PLAIN = r"(?P<plain>/(?:api/)?(?:invite|join)/)[^/?#\s'\"<>()\[\]{},;]+"
# A percent-encoded one (%2Fjoin%2F<token>, either hex case) also ends at
# the next %2F or "&".
_TEXT_ENCODED = (
    r"(?P<encoded>(?i:%2f)(?:api(?i:%2f))?(?:invite|join)(?i:%2f))"
    r"(?:[^%/?#&\s'\"<>()\[\]{},;]|%(?!(?i:2f)))+"
)
_TOKEN_TEXT_RE = re.compile(
    rf"(?P<lead>{_TEXT_URL_AUTHORITY}|{_TEXT_PATH_START})(?:{_TEXT_PLAIN}|{_TEXT_ENCODED})"
)


def redact_path(path: str) -> str:
    """
    Replace the one-time token segment of an invite or join path.

    Only the segment directly after /invite/, /join/, /api/invite/ or
    /api/join/ at the start of the path is replaced; later segments, the
    query string and a fragment are kept. Every other path is returned
    unchanged.

    Args:
        path: Request path, optionally with a query string.

    Returns:
        The path with the token segment replaced by REDACTED.
    """
    return _TOKEN_PATH_RE.sub(lambda match: match.group(1) + REDACTED, path, count=1)


def redact_text(text: str) -> str:
    """
    Replace the token segment of every gateway invite or join path in a text.

    Unlike redact_path, the path need not start the text: a full URL, a
    quoted path in an error message, a second path on the same line, and
    percent-encoded forms (%2Fjoin%2F<token>, as in a login redirect's next
    parameter) are redacted too. Only the gateway's own routes count: the
    prefix must start a path (see _TEXT_PATH_START) or follow scheme://host,
    so a file path such as /srv/app/join/views.py is unchanged. Text without
    such a segment is returned unchanged.

    Exception tracebacks are not passed through this function. The gateway's
    log sinks use diagnose=False, so a traceback shows source lines and the
    exception message but no frame variable values.

    Args:
        text: A formatted log message.

    Returns:
        The text with each token segment replaced by REDACTED.
    """

    def replace(match: "re.Match[str]") -> str:
        """Keep what precedes the token and the prefix; drop the token."""
        return match.group("lead") + (match.group("plain") or match.group("encoded")) + REDACTED

    return _TOKEN_TEXT_RE.sub(replace, text)
