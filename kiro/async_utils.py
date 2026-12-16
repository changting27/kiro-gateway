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
Generic asyncio helpers shared by the core and the team platform.

This module depends on the standard library only, so any module can import it.
"""

import asyncio
from typing import Any


async def wait_done(future: "asyncio.Future[Any]") -> bool:
    """
    Wait until a worker-thread job's future is done, through cancellation.

    A thread cannot be stopped, so a caller that is cancelled while its job
    runs would otherwise go on while the job still writes. Here the future is
    never cancelled and the wait does not end early: each cancellation of the
    caller is held until the future is done. The caller then reads the
    future's outcome, settles it, and raises asyncio.CancelledError when this
    returns True.

    Args:
        future: The job's future, e.g. from PlatformStore.submit() or
            loop.run_in_executor().

    Returns:
        True if the caller was cancelled while waiting.
    """
    cancelled = False
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            cancelled = True
    return cancelled
