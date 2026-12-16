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
Log labels for platform requests.

This module depends on nothing else in the gateway, so kiro.exceptions and the
platform route modules can share one label without an import cycle.
"""

from fastapi import Request

# Label used when the request has no matched route (for example a 404).
_NO_ROUTE_LABEL = "a platform route"


def route_label(request: Request) -> str:
    """
    Name a request for log lines by its route template, so path values such
    as invite tokens never reach the log.

    Args:
        request: The request.

    Returns:
        "<METHOD> <route template>", e.g. "POST /api/logout", or
        "<METHOD> a platform route" when no route matched.
    """
    route = request.scope.get("route")
    return f"{request.method} {getattr(route, 'path', _NO_ROUTE_LABEL)}"
