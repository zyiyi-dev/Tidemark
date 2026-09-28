from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from app.async_utils import (
    acquire_with_busy_notice,
    await_cancellation_safe,
    to_thread_cancellation_safe,
)


@pytest.mark.asyncio
async def test_cancellation_waits_for_inner_success() -> None:
    inner_started = asyncio.Event()
    allow_inner = asyncio.Event()

    async def inner() -> str:
        inner_started.set()
        await allow_inner.wait()
        return "done"

    outer = asyncio.create_task(await_cancellation_safe(inner()))
    await inner_started.wait()
    outer.cancel()
    await asyncio.sleep(0)
    outer.cancel()
    await asyncio.sleep(0)

    assert not outer.done()
    allow_inner.set()
    with pytest.raises(asyncio.CancelledError):
        await outer


@pytest.mark.asyncio
async def test_cancelled_inner_failure_is_consumed_without_loop_warning() -> None:
    loop = asyncio.get_running_loop()
    contexts: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: contexts.append(context))
    inner_started = asyncio.Event()
    allow_inner = asyncio.Event()

    async def inner() -> None:
        inner_started.set()
        await allow_inner.wait()
        raise RuntimeError("thread side effect failed")

    try:
        outer = asyncio.create_task(await_cancellation_safe(inner()))
        await inner_started.wait()
        outer.cancel()
        await asyncio.sleep(0)
        outer.cancel()
        await asyncio.sleep(0)

        assert not outer.done()
        allow_inner.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await outer
        assert isinstance(caught.value.__cause__, RuntimeError)
        await asyncio.sleep(0)
        assert contexts == []
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_cancel_storm_preserves_first_cancelled_error_message() -> None:
    inner_started = asyncio.Event()
    allow_inner = asyncio.Event()

    async def inner() -> str:
        inner_started.set()
        await allow_inner.wait()
        return "done"

    outer = asyncio.create_task(await_cancellation_safe(inner()))
    await inner_started.wait()
    outer.cancel("第一次取消")
    await asyncio.sleep(0)
    outer.cancel()
    await asyncio.sleep(0)
    outer.cancel()
    await asyncio.sleep(0)

    assert not outer.done()
    allow_inner.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await outer
    assert "第一次取消" in str(caught.value)


@pytest.mark.asyncio
async def test_await_cancellation_safe_returns_result_without_cancellation() -> None:
    async def inner() -> int:
        return 42

    assert await await_cancellation_safe(inner()) == 42


@pytest.mark.asyncio
async def test_await_cancellation_safe_propagates_inner_exception_without_cancellation() -> None:
    async def inner() -> None:
        raise ValueError("坏")

    with pytest.raises(ValueError, match="坏") as caught:
        await await_cancellation_safe(inner())
    assert not isinstance(caught.value, asyncio.CancelledError)


@pytest.mark.asyncio
async def test_await_cancellation_safe_never_cancels_inner_task() -> None:
    inner_started = asyncio.Event()
    allow_inner = asyncio.Event()
    cancellations_seen: list[asyncio.CancelledError] = []

    async def inner() -> str:
        inner_started.set()
        try:
            await allow_inner.wait()
        except asyncio.CancelledError as exc:
            cancellations_seen.append(exc)
            raise
        return "done"

    outer = asyncio.create_task(await_cancellation_safe(inner()))
    await inner_started.wait()
    outer.cancel()
    await asyncio.sleep(0)

    assert not outer.done()
    allow_inner.set()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert cancellations_seen == []


@pytest.mark.asyncio
async def test_to_thread_cancellation_safe_returns_result() -> None:
    def sync_function() -> int:
        return 7

    assert await to_thread_cancellation_safe(sync_function) == 7


@pytest.mark.asyncio
async def test_to_thread_cancellation_safe_finishes_side_effect_before_cancellation(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()
    marker = tmp_path / "marker.txt"

    def side_effect() -> None:
        started.set()
        release.wait()
        marker.write_text("done", encoding="utf-8")

    outer = asyncio.create_task(to_thread_cancellation_safe(side_effect))
    await asyncio.to_thread(started.wait)
    outer.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await outer
    assert marker.exists()


@pytest.mark.asyncio
async def test_acquire_with_busy_notice_notifies_only_when_waiting() -> None:
    semaphore = asyncio.Semaphore(1)
    notices: list[str] = []

    async def notify() -> None:
        notices.append("waited")

    await acquire_with_busy_notice(semaphore, notify)
    assert notices == []
    waiter = asyncio.create_task(acquire_with_busy_notice(semaphore, notify))
    await asyncio.sleep(0)
    assert notices == ["waited"]
    semaphore.release()
    await waiter
    semaphore.release()
