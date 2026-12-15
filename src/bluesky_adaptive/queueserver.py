"""
Queueserver integration for running optimization through a Bluesky queueserver.

.. warning::

    This module is **experimental**. The API is not yet stable and may change
    in future releases without a deprecation period. It is not recommended for
    production use.

This module provides components for running optimization loops remotely through
a queueserver, rather than directly through a RunEngine.
"""

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass, field, replace
from typing import Any

try:
    import bluesky_queueserver_api.http
    import bluesky_queueserver_api.zmq
    from bluesky_queueserver_api import BPlan
except ImportError as e:
    raise ImportError(
        "The queueserver integration requires additional dependencies. "
        "Install them with: pip install bluesky-adaptive[queueserver]"
    ) from e

from ._records import RunRecorder
from .plans import default_acquire
from .protocols import (
    ID_KEY,
    CanRegisterSuggestions,
    DocumentCallback,
    QueueserverOptimizationProblem,
    ReportsPoints,
    TrialFaultAware,
)
from .utils import _maybe_checkpoint, _validate_outcomes, _validate_suggestions, collect_optimization_metadata

logger = logging.getLogger(__name__)


DEFAULT_ACQUIRE_PLAN_NAME: str = default_acquire.__name__

_background_loop_lock = threading.Lock()
_background_loop: asyncio.AbstractEventLoop | None = None


def _get_background_loop() -> asyncio.AbstractEventLoop:
    """Return the event loop that runs optimizations started from synchronous code, starting it on first use."""
    global _background_loop
    with _background_loop_lock:
        if _background_loop is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="qserver-optimization-runner", daemon=True).start()
            _background_loop = loop
        return _background_loop


@dataclass(frozen=True)
class OptimizationResult:
    """
    The result of a completed or stopped optimization run.

    .. warning::

        This class is part of the **experimental** queueserver integration.
        The API may change in future releases without a deprecation period.

    Parameters
    ----------
    iterations_completed : int
        The number of suggest -> acquire -> ingest cycles that finished
        successfully. For a run stopped early via :meth:`QueueserverOptimizationRunner.stop`,
        this reflects however many iterations completed before the stop.
    num_points : int
        The number of points suggested per iteration.
    uids : tuple[str, ...]
        The queue item UIDs of the completed acquisitions, in order. Each item's ``history_get()`` entry
        lists the UIDs of the runs it opened in ``result["run_uids"]``.
    """

    iterations_completed: int
    num_points: int
    uids: tuple[str, ...]


class QueueserverClient:
    """
    Handles communication with a Bluesky queueserver.

    This class encapsulates queueserver communication: plan submission and
    environment checks. The queue must be running or have autostart enabled.

    .. warning::

        This class is part of the **experimental** queueserver integration.
        The API may change in future releases without a deprecation period.

    Parameters
    ----------
    re_manager_api : bluesky_queueserver_api.zmq.REManagerAPI | bluesky_queueserver_api.http.REManagerAPI
        Manager instance for communication with Bluesky Queueserver
    """

    def __init__(
        self,
        re_manager_api: bluesky_queueserver_api.zmq.REManagerAPI | bluesky_queueserver_api.http.REManagerAPI,
    ):
        self._rm = re_manager_api

    def check_environment(self) -> None:
        """
        Verify that the queueserver environment is ready.

        Raises
        ------
        RuntimeError
            If the queueserver environment is not open.
        """
        status = self._rm.status()
        if status is None or not status.get("worker_environment_exists", False):
            raise RuntimeError("The queueserver environment is not open")

    def submit_plan(self, plan: BPlan) -> str:
        """
        Submit a plan to the queueserver queue.

        Parameters
        ----------
        plan : BPlan
            The plan to submit.

        Returns
        -------
        str
            The queue item UID assigned by the RE Manager.
        """
        response = self._rm.item_add(plan)
        logger.debug(f"Submitted plan to queue. Response: {response}")
        return response["item"]["item_uid"]


@dataclass
class _OptimizationState:
    """Internal mutable state for an optimization run."""

    max_iterations: int = 1
    num_points: int = 1
    checkpoint_interval: int | None = None
    manual: bool = False
    current_iteration: int = 0
    # In flight until ingested; registered as failed if the loop fails.
    current_suggestions: Sequence[Mapping] = field(default_factory=list)
    # The current iteration's suggestions, named in the stop reason if the loop fails.
    iteration_suggestions: Sequence[Mapping] = field(default_factory=list)
    uids: list[str] = field(default_factory=list)

    @property
    def record_iteration(self) -> int:
        """Iteration recorded for the in-flight suggestions; -1 for manually submitted ones."""
        return -1 if self.manual else self.current_iteration - 1

    def build_result(self) -> OptimizationResult:
        """Build an :class:`OptimizationResult` from the current state."""
        return OptimizationResult(
            iterations_completed=len(self.uids),
            num_points=self.num_points,
            uids=tuple(self.uids),
        )


class QueueserverOptimizationRunner:
    """
    Runs optimization loops through a Bluesky queueserver.

    This class coordinates the optimization workflow by getting suggestions from
    the optimizer, submitting acquisition plans to the queueserver, and ingesting
    the outcomes the evaluation function returns for each submitted plan.

    The loop is an asyncio coroutine. :meth:`run_async` and :meth:`submit_suggestions_async` run it on the
    caller's event loop; :meth:`run` and :meth:`submit_suggestions` start it on a shared background event loop
    and return a :class:`concurrent.futures.Future`. Queueserver requests, optimizer calls, and the evaluation
    function are synchronous, so they run in worker threads via :func:`asyncio.to_thread` and never block the
    event loop. A runner executes one loop at a time.

    .. warning::

        This class is part of the **experimental** queueserver integration.
        The API may change in future releases without a deprecation period.

    Parameters
    ----------
    optimization_problem : QueueserverOptimizationProblem
        The optimization problem to solve, containing the optimizer, actuators,
        sensors, and evaluation function.
    queueserver_client : QueueserverClient
        Client for communicating with the queueserver.
    callbacks : Sequence[DocumentCallback], optional
        Receive one optimization run per :meth:`run` or :meth:`submit_suggestions` call. Called on the event loop, so
        slow callbacks should buffer, for example with :class:`bluesky.callbacks.buffer.BufferingWrapper`.
    metadata : Mapping[str, Any] | None, optional
        Extra start document metadata for those runs, such as ``tiled_access_tags``. Read when each loop starts.
    """

    def __init__(
        self,
        optimization_problem: QueueserverOptimizationProblem,
        queueserver_client: QueueserverClient,
        *,
        callbacks: Sequence[DocumentCallback] = (),
        metadata: Mapping[str, Any] | None = None,
    ):
        self._problem = optimization_problem
        self._client = queueserver_client
        self._callbacks = callbacks
        self._metadata = metadata
        self._plan_name = optimization_problem.acquisition_plan or DEFAULT_ACQUIRE_PLAN_NAME
        self._state: _OptimizationState | None = None
        self._recorder: RunRecorder | None = None
        self._continuous = True
        self._running = False

    @property
    def optimization_problem(self) -> QueueserverOptimizationProblem:
        """The optimization problem being solved."""
        return self._problem

    @property
    def current_iteration(self) -> int:
        """The current iteration number (0 if not running)."""
        return self._state.current_iteration if self._state else 0

    def run(
        self, iterations: int = 1, num_points: int = 1, checkpoint_interval: int | None = None
    ) -> Future[OptimizationResult]:
        """
        Run the optimization loop.

        Validates the queueserver state and submits the first plan, then returns while the
        suggest -> acquire -> ingest cycle continues on a background event loop that calls the evaluation
        function with each submitted plan's queue item UID. :meth:`run_async` is the coroutine version.

        Parameters
        ----------
        iterations : int
            Number of optimization iterations to run.
        num_points : int
            Number of points to suggest per iteration.
        checkpoint_interval : int | None
            The number of iterations between optimizer checkpoints. If None, checkpoints
            will not be saved. Optimizer must implement the
            :class:`bluesky_adaptive.protocols.Checkpointable` protocol.

        Returns
        -------
        concurrent.futures.Future[OptimizationResult]
            A future that resolves to an :class:`OptimizationResult` when all
            iterations complete, or after :meth:`stop` once the in-flight evaluation
            returns. If the optimization loop raises an unhandled exception the future
            will hold that exception and re-raise it on ``.result()``. Cancelling the
            future cancels the loop like cancelling :meth:`run_async`.

        Raises
        ------
        RuntimeError
            If the queueserver environment is not ready.
        ValueError
            If required devices or plans are not available, or the suggestions are invalid.
        """
        return self._run_in_background(lambda: self._start_run(iterations, num_points, checkpoint_interval))

    async def run_async(
        self, iterations: int = 1, num_points: int = 1, checkpoint_interval: int | None = None
    ) -> OptimizationResult:
        """
        Run the optimization loop on the running event loop and return its result.

        Coroutine version of :meth:`run` for callers with a running event loop, such as Jupyter or a
        service; parameters and errors are the same, and loop errors are raised instead of held in a
        future. Cancelling it abandons the in-flight acquisition: its plan stays queued, its evaluation
        runs to completion in its worker thread, and its outcomes are not ingested.
        """
        return await self._run(lambda: self._start_run(iterations, num_points, checkpoint_interval))

    def submit_suggestions(self, suggestions: Sequence[Mapping]) -> Future[OptimizationResult]:
        """
        Manually submit suggestions to the queue.

        This method returns once the plan is submitted; a background event loop calls the evaluation function
        with the plan's queue item UID and ingests the outcomes. :meth:`submit_suggestions_async` is the coroutine
        version.

        Parameters
        ----------
        suggestions : Sequence[Mapping]
            Parameter combinations to evaluate. Can be:

            - Optimizer suggestions (with "_id" keys from suggest())
            - Manual points (without "_id", requires CanRegisterSuggestions protocol)

        Returns
        -------
        concurrent.futures.Future[OptimizationResult]
            A future that resolves to an :class:`OptimizationResult` when the
            acquisition completes. If an unhandled exception occurs the future
            will hold it and re-raise on ``.result()``.
        """
        return self._run_in_background(lambda: self._start_submit(suggestions))

    async def submit_suggestions_async(self, suggestions: Sequence[Mapping]) -> OptimizationResult:
        """
        Manually submit suggestions to the queue on the running event loop and return the result.

        Coroutine version of :meth:`submit_suggestions` for callers with a running event loop, such as
        Jupyter or a service; parameters and errors are the same.
        """
        return await self._run(lambda: self._start_submit(suggestions))

    def stop(self) -> None:
        """
        Stop the optimization loop gracefully.

        No further plans are submitted, and the in-flight evaluation is not interrupted. After that evaluation
        returns and is ingested, the future returned by :meth:`run` or :meth:`submit_suggestions` resolves (and
        :meth:`run_async` or :meth:`submit_suggestions_async` returns) with a partial :class:`OptimizationResult`,
        or with the evaluation's exception. A loop that is still starting or whose optimizer is suggesting submits
        no further plan and ends; the suggestions it gets are registered as failed on a
        :class:`~bluesky_adaptive.protocols.TrialFaultAware` optimizer. Plans already in the queue are not removed.
        Evaluation functions should bound their waits so that a stop takes effect. This method only sets a flag, so
        it can be called from any thread.
        """
        self._continuous = False
        logger.info("Optimization will stop after the in-flight acquisition is evaluated")

    def _claim(self) -> None:
        """Mark the runner as running, raising if a loop is already running."""
        if self._running:
            raise RuntimeError("Optimization loop is already running.")
        self._running = True

    def _run_in_background(self, start: Callable[[], Awaitable[str | None]]) -> Future[OptimizationResult]:
        """Run a loop on the background event loop, raising here any error before its first plan is submitted."""
        started: Future[None] = Future()
        future = asyncio.run_coroutine_threadsafe(self._run(start, started), _get_background_loop())
        pending: list[Future[Any]] = [started, future]
        try:
            wait(pending, return_when=FIRST_COMPLETED)
        except KeyboardInterrupt:
            future.cancel()  # Interrupted before the first plan was submitted, so abandon the run.
            raise
        if not started.done():
            future.result()  # The run failed before submitting its first plan.
        return future

    async def _run(
        self, start: Callable[[], Awaitable[str | None]], started: Future[None] | None = None
    ) -> OptimizationResult:
        """
        Claim the runner, submit the first plan with ``start``, and run the loop, releasing the runner at the end.

        ``start`` returns the first plan's queue item UID, or ``None`` if :meth:`stop` ended the loop before it.
        """
        self._claim()
        # A rejected second call must not reset the active loop's state, or discard a stop() meant for it.
        self._state = None
        self._recorder = None
        self._continuous = True
        loop_started = False
        try:
            item_uid = await start()
            loop_started = True
            if started is not None:
                started.set_result(None)
            return await self._run_loop(item_uid)
        except BaseException as error:
            if loop_started and isinstance(error, Exception):
                logger.exception("Unhandled exception in the optimization loop. Optimization has been stopped.")
            try:
                # Register failures before re-raising so a caller that observes the failure sees the trials failed.
                if isinstance(error, Exception) and self._state is not None:
                    await asyncio.to_thread(self._try_register_failures, self._state.current_suggestions)
            finally:
                # Even if cancelled while registering failures, stop the run with the error that ended the loop.
                if self._recorder is not None and self._state is not None:
                    self._recorder.stop_for(error, self._state.record_iteration, self._state.iteration_suggestions)
            raise
        finally:
            self._running = False

    async def _start_run(self, iterations: int, num_points: int, checkpoint_interval: int | None) -> str | None:
        """
        Check the environment and submit the first plan of a run.

        Returns the plan's queue item UID, or ``None`` if :meth:`stop` was called before it was submitted.
        """
        await asyncio.to_thread(self._client.check_environment)
        self._state = _OptimizationState(
            max_iterations=iterations, num_points=num_points, checkpoint_interval=checkpoint_interval
        )
        self._start_recording(
            "QueueserverOptimizationRunner.run",
            {"iterations": iterations, "n_points": num_points, "checkpoint_interval": checkpoint_interval},
        )
        if not self._continuous:
            logger.info("Optimization stopped before its first iteration")
            return None
        return await self._submit_next_iteration()

    async def _submit_next_iteration(self) -> str | None:
        """
        Get the next iteration's suggestions and submit their plan.

        Returns the plan's queue item UID, or ``None`` if :meth:`stop` was called while the optimizer suggested, in
        which case the suggestions are registered as failed instead of submitted.
        """
        if self._state is None:
            raise RuntimeError("_submit_next_iteration() called before run()")
        self._state.current_iteration += 1
        self._state.iteration_suggestions = []
        suggestions = await asyncio.to_thread(self._problem.optimizer.suggest, self._state.num_points)
        if not self._continuous:
            self._state.current_iteration -= 1
            logger.info(f"Optimization stopped after {self._state.current_iteration} iterations")
            await asyncio.to_thread(self._try_register_failures, suggestions)
            return None
        plan = self._build_plan(suggestions)
        logger.info(f"Submitting iteration {self._state.current_iteration}/{self._state.max_iterations}")
        return await asyncio.to_thread(self._client.submit_plan, plan)

    async def _start_submit(self, suggestions: Sequence[Mapping]) -> str:
        """Check the environment and submit a plan for manual suggestions, returning its queue item UID."""
        await asyncio.to_thread(self._client.check_environment)
        self._state = _OptimizationState(max_iterations=1, num_points=len(suggestions), manual=True)
        self._continuous = False
        # Ensure all suggestions have an ID_KEY or register them with the optimizer
        if not isinstance(self.optimization_problem.optimizer, CanRegisterSuggestions) and any(
            ID_KEY not in suggestion for suggestion in suggestions
        ):
            raise ValueError(
                f"All suggestions must contain an '{ID_KEY}' key to later match with the outcomes or your optimizer must "
                "implement the `bluesky_adaptive.protocols.CanRegisterSuggestions` protocol. Please review your optimizer "
                f"implementation. Got suggestions: {suggestions}"
            )
        elif isinstance(self.optimization_problem.optimizer, CanRegisterSuggestions):
            suggestions = await asyncio.to_thread(self.optimization_problem.optimizer.register_suggestions, suggestions)

        self._state.current_iteration += 1
        plan = self._build_plan(suggestions)
        self._start_recording("QueueserverOptimizationRunner.submit_suggestions", {"suggestions": suggestions})
        logger.info("Submitting manually specified suggestion(s)")
        return await asyncio.to_thread(self._client.submit_plan, plan)

    def _start_recording(self, entry_point: str, run_metadata: Mapping[str, Any]) -> None:
        """Start this loop's optimization run."""
        problem = replace(self._problem, acquisition_plan=self._plan_name)
        metadata = {**(self._metadata or {}), **collect_optimization_metadata(problem, entry_point), **run_metadata}
        self._recorder = RunRecorder(callbacks=self._callbacks, metadata=metadata)

    def _try_register_failures(self, suggestions: Sequence[Mapping]) -> None:
        """Notify a TrialFaultAware optimizer of failed suggestions, if supported."""
        if suggestions and isinstance(self._problem.optimizer, TrialFaultAware):
            try:
                self._problem.optimizer.register_failures(suggestions)
            except Exception:
                # Logged, not raised: the original error must still propagate to the caller.
                logger.exception("Failed to register trial failures with the optimizer")

    def _build_plan(self, suggestions: Sequence[Mapping]) -> BPlan:
        """Build the plan to submit and update current state."""
        if self._state is None:
            raise RuntimeError("_build_plan() called before run() or submit_suggestions()")
        _validate_suggestions(suggestions)

        self._state.current_suggestions = suggestions
        self._state.iteration_suggestions = suggestions

        return BPlan(
            self._plan_name,
            self._state.current_suggestions,
            list(self._problem.actuators),
            list(self._problem.sensors),
            **(self._problem.acquisition_plan_kwargs or {}),
        )

    async def _run_loop(self, item_uid: str | None) -> OptimizationResult:
        """Evaluate, ingest, and resubmit until done, starting from the plan ``item_uid``, if any."""
        state = self._state
        recorder = self._recorder
        if state is None or recorder is None:
            raise RuntimeError("_run_loop() called before run() or submit_suggestions()")
        next_item_uid = item_uid
        while next_item_uid is not None:
            next_item_uid = await self._process_acquisition(next_item_uid)
        recorder.stop()
        return state.build_result()

    async def _process_acquisition(self, item_uid: str) -> str | None:
        """
        Evaluate and ingest one acquisition.

        Returns the next submitted queue item UID, or ``None`` when the loop is done.
        """
        if self._state is None or self._recorder is None:
            raise RuntimeError("_process_acquisition called before run()")
        suggestions = self._state.current_suggestions

        # Evaluate the results; the evaluation function waits for its data.
        logger.info(f"Evaluating queue item {item_uid}")
        outcomes = await asyncio.to_thread(self._problem.evaluation_function, item_uid, suggestions)
        _validate_outcomes(outcomes, suggestions)
        logger.info(f"Evaluated {len(outcomes)} outcomes")

        # Ingest into optimizer
        optimizer = self._problem.optimizer
        await asyncio.to_thread(optimizer.ingest, outcomes)

        self._state.uids.append(item_uid)
        # Ingested suggestions are no longer in flight.
        self._state.current_suggestions = []
        # Recorded after ingesting, so that a failing callback cannot cost the optimizer an evaluated step.
        if isinstance(optimizer, ReportsPoints):
            if self._recorder.data_keys is None:
                self._recorder.data_keys = await asyncio.to_thread(optimizer.describe_points)
            points = await asyncio.to_thread(optimizer.report_points, suggestions, outcomes)
            self._recorder.record_points(self._state.record_iteration, item_uid, points)
        else:
            self._recorder.record(self._state.record_iteration, item_uid, suggestions, outcomes)
        # Checkpoint optimizer, if applicable; _maybe_checkpoint takes the 0-based iteration, like optimize passes.
        await asyncio.to_thread(
            _maybe_checkpoint,
            self._problem.optimizer,
            self._state.checkpoint_interval,
            iteration=self._state.current_iteration - 1,
        )
        # Check if done
        if not self._continuous or self._state.current_iteration >= self._state.max_iterations:
            logger.info(f"Optimization complete after {self._state.current_iteration} iterations")
            return None

        # Continue: start the next iteration, get its suggestions, and submit
        return await self._submit_next_iteration()
