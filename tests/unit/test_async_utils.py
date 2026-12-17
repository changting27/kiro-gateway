# -*- coding: utf-8 -*-

"""
Unit tests for kiro.async_utils.

wait_done(): a cancellation of the caller is held until the future is done and
then reported (True); the future itself is never cancelled.
"""

import asyncio
import threading
from typing import List

import pytest

import kiro.async_utils as async_utils
import kiro.platform.store as store_module
from kiro.async_utils import wait_done


async def _yield(times: int = 5) -> None:
    """
    Let other tasks run a few times.

    Args:
        times: Number of event loop turns.
    """
    for _ in range(times):
        await asyncio.sleep(0)


class TestWaitDoneSuccess:
    """wait_done() without a cancellation."""

    @pytest.mark.asyncio
    async def test_returns_false_once_the_future_is_done(self) -> None:
        """
        What it does: waits for a future that gets its result on a later loop turn,
                      then for one that is already done.
        Purpose: False both times; the result is left on the future for the caller.
        """
        loop = asyncio.get_running_loop()
        future: "asyncio.Future[str]" = loop.create_future()
        loop.call_soon(future.set_result, "written")

        assert await wait_done(future) is False
        assert future.result() == "written"
        assert await wait_done(future) is False

    @pytest.mark.asyncio
    async def test_a_failed_job_is_not_raised(self) -> None:
        """
        What it does: waits for a future that ends with an exception.
        Purpose: wait_done() returns False without raising; the caller settles the exception.
        """
        future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        future.set_exception(OSError(5, "I/O error (test)"))

        assert await wait_done(future) is False
        assert isinstance(future.exception(), OSError)


class TestWaitDoneCancellation:
    """wait_done() when its caller is cancelled."""

    @pytest.mark.asyncio
    async def test_cancellation_is_held_until_the_thread_ends(self) -> None:
        """
        What it does: cancels the caller twice while its run_in_executor job is blocked.
        Purpose: the caller does not end and the future is not cancelled while the thread
                 runs; once it ends, wait_done() returns True after the thread finished.
        """
        loop = asyncio.get_running_loop()
        started, release = threading.Event(), threading.Event()
        events: List[str] = []

        def job() -> str:
            started.set()
            release.wait(5)
            events.append("thread ended")
            return "written"

        future = loop.run_in_executor(None, job)
        entered = asyncio.Event()

        async def caller() -> bool:
            entered.set()
            cancelled = await wait_done(future)
            events.append("wait ended")
            return cancelled

        task = asyncio.create_task(caller())
        assert await asyncio.to_thread(started.wait, 5)
        # Cancel only once the caller is suspended inside wait_done(): a task that
        # has not started yet ends at its first step on Python 3.13.13+ without
        # running its body, which would test asyncio instead of wait_done().
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await _yield()
        task.cancel()
        await _yield()
        ended_early = task.done()
        future_cancelled = future.cancelled()
        release.set()

        assert await task is True
        assert ended_early is False and future_cancelled is False
        assert events == ["thread ended", "wait ended"]
        assert future.result() == "written"


class TestWaitDoneLocation:
    """wait_done() lives in kiro.async_utils; kiro.platform.store re-exports it."""

    def test_platform_store_reexports_the_same_function(self) -> None:
        """What it does: kiro.platform.store.wait_done is kiro.async_utils.wait_done."""
        assert store_module.wait_done is async_utils.wait_done
