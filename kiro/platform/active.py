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
Process-wide holder for the active platform runtime.

This module has no runtime dependencies on the rest of the platform, so any
module may import it without creating an import cycle. One runtime exists per
process.
"""

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from kiro.platform.runtime import PlatformRuntime

_active_runtime: Optional["PlatformRuntime"] = None


def get_active_runtime() -> Optional["PlatformRuntime"]:
    """
    Return the active platform runtime.

    Returns:
        The runtime, or None when the platform is off or not started.
    """
    return _active_runtime


def set_active_runtime(runtime: Optional["PlatformRuntime"]) -> None:
    """
    Set or clear the active platform runtime.

    Args:
        runtime: The runtime to activate, or None to deactivate.
    """
    global _active_runtime
    _active_runtime = runtime
