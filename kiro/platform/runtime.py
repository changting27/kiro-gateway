# -*- coding: utf-8 -*-

"""
Platform runtime: builds and owns the platform services.

No service created here may hold a loop-bound object (asyncio.Lock, Event or
Task) after create(); those are created lazily on the running loop.
"""

import time
from dataclasses import dataclass
from typing import Callable

from loguru import logger

from kiro.platform.active import get_active_runtime, set_active_runtime
from kiro.platform.invites import InviteService
from kiro.platform.members import MemberService
from kiro.platform.settings import PlatformSettings
from kiro.platform.store import PlatformStore

__all__ = [
    "PlatformRuntime",
    "get_active_runtime",
    "set_active_runtime",
    "start_platform",
]


@dataclass
class PlatformRuntime:
    """The platform services of one process."""

    settings: PlatformSettings
    store: PlatformStore
    members: MemberService
    invites: InviteService

    @classmethod
    async def create(
        cls, settings: PlatformSettings, clock: Callable[[], float] = time.time
    ) -> "PlatformRuntime":
        """
        Open the store, build the services and create the bootstrap admin.

        Args:
            settings: Platform settings.
            clock: Time source.

        Returns:
            A ready runtime.
        """
        store = PlatformStore(settings.data_dir / "platform.db")
        await store.open()
        try:
            members = await MemberService.create(store, clock)
            invites = InviteService(store, clock)
            await members.ensure_bootstrap_admin(
                settings.proxy_api_key, settings.default_concurrency
            )
        except BaseException:
            await store.close()
            raise
        return cls(settings=settings, store=store, members=members, invites=invites)

    async def close(self) -> None:
        """Close the store."""
        await self.store.close()


async def start_platform(settings: PlatformSettings) -> PlatformRuntime:
    """
    Create the runtime, activate it and warn about a stale proxy key.

    Args:
        settings: Validated platform settings.

    Returns:
        The active runtime.
    """
    runtime = await PlatformRuntime.create(settings)
    set_active_runtime(runtime)
    if runtime.members.resolve(settings.proxy_api_key) is None and any(
        m.role == "admin" for m in runtime.members.list_members()
    ):
        logger.warning(
            "PROXY_API_KEY does not resolve to a member key; clients still using it "
            "will get 401. Issue member keys or re-import the key."
        )
    logger.info("Platform runtime started")
    return runtime
