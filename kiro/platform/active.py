# -*- coding: utf-8 -*-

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
