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
place that logs a request path passes it through redact_path() first.

This module has no dependencies on the rest of the gateway, so any module
(observability, main's log interception) can import it.
"""

import re

# Replaces the token segment
REDACTED = "<redacted>"

# A token-carrying prefix at the start of the path, then the token segment
# (up to the next "/", "?" or "#"). An empty segment is not a token.
_TOKEN_PATH_RE = re.compile(r"^(/(?:api/)?(?:invite|join)/)[^/?#]+")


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
