"""Plan stubs that call blocking functions in worker threads."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, ParamSpec, TypeVar, cast

from bluesky import plan_stubs as bps
from bluesky.utils import MsgGenerator, plan

P = ParamSpec("P")
T = TypeVar("T")

logger = logging.getLogger(__name__)


def call_in_thread(func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> MsgGenerator[T]:
    """Call a blocking function like :func:`finish_in_thread`, raising any interruption instead of returning."""
    # Older @plan implementations reserve the keyword "f" for the plan itself.
    return _call_in_thread(partial(func, *args, **kwargs))


def finish_in_thread(func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> MsgGenerator[tuple[T, Exception | None]]:
    """
    Call a blocking function in a worker thread and return its result with any interruption of the wait.

    After a pause, the plan waits for the same call on resume; after ``RE.stop()`` or ``RE.abort()``, it waits for
    the call to return. ``RE.halt()`` closes the plan, so the call finishes in the background and its error is logged.

    Returns
    -------
    tuple[T, Exception | None]
        The result, and the last exception the RunEngine threw into the plan, or ``None``.

    Raises
    ------
    Exception
        The error ``func`` raised, or the interruption if there was one.
    """
    return _finish_in_thread(partial(func, *args, **kwargs))


@plan
def _call_in_thread(func: Callable[[], T], /) -> MsgGenerator[T]:
    result, interruption = yield from _finish_in_thread(func)
    if interruption is not None:
        raise interruption
    return result


@plan
def _finish_in_thread(func: Callable[[], T], /) -> MsgGenerator[tuple[T, Exception | None]]:
    # Adapted from bluesky/bluesky#2115, whose plan stub leaves func running when the plan is stopped or aborted.
    task: asyncio.Task[T] | None = None

    def call() -> T:
        try:
            return func()
        except StopIteration as exc:
            raise RuntimeError(f"{func!r} raised StopIteration") from exc

    def start_or_wait() -> Awaitable[Any]:
        nonlocal task
        if task is None:
            task = asyncio.create_task(asyncio.to_thread(call))
        return asyncio.wait([task])

    def log_failure(done: asyncio.Task[T]) -> None:
        if not done.cancelled() and (exc := done.exception()) is not None:
            logger.error("call_in_thread: %r failed after its plan ended", func, exc_info=exc)

    interruption: Exception | None = None
    try:
        try:
            yield from bps.wait_for([start_or_wait])
        except Exception as exc:
            if task is None:  # The RunEngine never started func.
                raise
            interruption = exc
        if task is None:  # Inspected as a list of messages without a RunEngine.
            return cast(T, None), None
        # Wait for the same call after a pause, and until it returns after a stop or abort.
        while not task.done():
            try:
                yield from bps.wait_for([start_or_wait])
            except Exception as exc:
                interruption = exc
    finally:
        if task is not None and not task.done():  # Closed by RE.halt(), which cannot wait.
            task.add_done_callback(log_failure)
    if interruption is None:
        return task.result(), None
    try:
        return task.result(), interruption
    except Exception:
        logger.exception("call_in_thread: %r failed while its plan was interrupted", func)
        raise interruption from None
