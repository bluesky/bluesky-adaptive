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
    """
    Call a blocking function in a worker thread, without blocking the RunEngine loop, and return its result.

    Waits for ``func`` like :func:`finish_in_thread`, then raises the exception that interrupted the wait, if any,
    instead of returning the result.
    """
    # Older @plan implementations reserve the keyword "f" for the plan itself.
    return _call_in_thread(partial(func, *args, **kwargs))


def finish_in_thread(func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> MsgGenerator[tuple[T, Exception | None]]:
    """
    Call a blocking function in a worker thread and return its result with the exception that interrupted the wait.

    ``func`` is called once, without blocking the RunEngine loop. If the RunEngine pauses the plan while ``func``
    runs, the plan waits for the same call on resume. If it throws an exception into the plan while ``func`` runs,
    such as the :class:`bluesky.utils.RequestStop` of ``RE.stop()`` or the :class:`bluesky.utils.RequestAbort` of
    ``RE.abort()``, the plan keeps waiting for ``func`` to return, so that the caller can act on its result before
    raising that exception.

    ``RE.halt()`` closes the plan, which then cannot wait for ``func``: ``func`` runs to completion in the background
    and an exception it raises is logged. The plan does not block the RunEngine loop to wait instead, since ``func``
    may need that loop, for example to call ``RE.request_pause``.

    Parameters
    ----------
    func : Callable[P, T]
        The blocking function.
    *args : P.args
        Positional arguments for ``func``.
    **kwargs : P.kwargs
        Keyword arguments for ``func``.

    Returns
    -------
    tuple[T, Exception | None]
        The result of ``func``, and the last exception the RunEngine threw into the plan while ``func`` ran, or
        ``None``. If no RunEngine runs the plan, ``func`` is not called and this is ``(None, None)``.

    Raises
    ------
    Exception
        The exception that ``func`` raised. If the RunEngine also interrupted the wait, the exception of ``func`` is
        logged and the interruption is raised instead.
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
        # Wait for the same call after a pause, and until func returns after a stop or abort: the RunEngine still
        # processes the messages of a plan that handles them, and the caller acts on what func did.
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
