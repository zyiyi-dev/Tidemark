from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar


T = TypeVar("T")


async def await_cancellation_safe(awaitable: Awaitable[T]) -> T:
    """Delay task cancellation until the wrapped operation has actually finished."""
    task = asyncio.ensure_future(awaitable)
    loop = asyncio.get_running_loop()
    completion = loop.create_future()

    def mark_completed(_: asyncio.Future[T]) -> None:
        if not completion.done():
            completion.set_result(None)

    task.add_done_callback(mark_completed)
    cancelled = False
    cancelled_error: asyncio.CancelledError | None = None
    while True:
        try:
            await asyncio.shield(completion)
            break
        except asyncio.CancelledError as exc:
            if not cancelled:
                cancelled = True
                cancelled_error = exc
    try:
        result = task.result()
    except BaseException as exc:
        if cancelled:
            raise cancelled_error from exc
        raise
    if cancelled:
        raise cancelled_error
    return result


async def to_thread_cancellation_safe(
    function: Callable[..., T], *args: Any, **kwargs: Any
) -> T:
    """Run a thread operation without letting cancellation orphan its side effects."""
    return await await_cancellation_safe(asyncio.to_thread(function, *args, **kwargs))


async def acquire_with_busy_notice(
    semaphore: asyncio.Semaphore,
    notify: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Acquire `semaphore`, notifying only when the caller actually has to wait."""
    if notify is not None and semaphore.locked():
        await notify()
    await semaphore.acquire()
