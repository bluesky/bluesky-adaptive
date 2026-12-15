"""Bluesky plans for optimization."""

import logging
from collections.abc import Iterable, Mapping, Sequence
from itertools import count
from typing import Any, Literal, cast

import bluesky.plan_stubs as bps
import bluesky.plans as bp
import bluesky.preprocessors as bpp
from bluesky.protocols import Readable
from bluesky.utils import Msg, MsgGenerator, RequestAbort, RequestStop, plan

from ._compat import call_in_thread, finish_in_thread
from ._records import RunRecorder
from .plan_stubs import list_scan_in_run, seq_read
from .protocols import (
    ID_KEY,
    AcquisitionPlan,
    Actuator,
    CanRegisterSuggestions,
    DocumentCallback,
    OptimizationProblem,
    Optimizer,
    ReportsPoints,
    Sensor,
    SupportsStoppingCriteria,
    TrialFaultAware,
    TUid,
)
from .utils import (
    _maybe_checkpoint,
    _reject_child_run_messages,
    _unpack_for_list_scan,
    _validate_outcomes,
    _validate_suggestions,
    collect_optimization_metadata,
    route_suggestions,
)

logger = logging.getLogger(__name__)

_DEFAULT_ACQUIRE_RUN_KEY: Literal["default_acquire"] = "default_acquire"
OPTIMIZE_IN_RUN_KEY: Literal["optimize_in_run"] = "optimize_in_run"
# Key under ``start["bluesky-adaptive"]`` of the suggestion IDs in scan order.
ACQUISITION_ORDER_KEY: Literal["acquisition_order"] = "acquisition_order"
# Key under the optimization run's ``start["bluesky-adaptive"]`` of the UID of the run ``optimize_in_run`` acquires in.
ACQUISITION_RUN_UID_KEY: Literal["acquisition_run_uid"] = "acquisition_run_uid"


@plan
def default_acquire(
    suggestions: Sequence[Mapping],
    actuators: Sequence[Actuator],
    sensors: Sequence[Sensor] | None = None,
    md: Mapping[str, Any] | None = None,
    *,
    per_step: bp.PerStep | None = None,
    **kwargs: Any,
) -> MsgGenerator[str]:
    """
    Acquire data for optimization. Simply a list scan.

    Records the suggestion IDs in actual scan order as ``start["bluesky-adaptive"]["acquisition_order"]``.
    Use those IDs, rather than positions in ``suggestions``, to associate acquired rows. For backwards
    compatibility, ``"blop_acquisition_order"`` duplicates them and ``"blop_suggestions"`` holds the routed suggestions.

    Parameters
    ----------
    suggestions: Sequence[Mapping]
        A sequence of mappings, each containing the parameterization of a point to evaluate.
        Each mapping must contain a unique ``"_id"`` key used to associate the acquired
        data with its suggestion.
    actuators: Sequence[Actuator]
        The actuators to move and the inputs to move them to.
    sensors: Sequence[Sensor]
        The sensors that produce data to evaluate.
    md : Mapping[str, Any] | None, optional
        Metadata to attach to the start document.
    per_step: bp.PerStep | None, optional
        The plan to execute for each step of the scan.
    **kwargs: Any
        Additional keyword arguments to pass to the list_scan plan.

    Returns
    -------
    str
        The UID of the Bluesky run.

    See Also
    --------
    bluesky.plans.list_scan : The Bluesky plan to acquire data.
    """
    if sensors is None:
        sensors = []
    readables = [s for s in sensors if isinstance(s, Readable)]
    if len(readables) != len(sensors):
        logger.warning(f"Some sensors are not readable and will be ignored. Using only the readable sensors: {readables}")

    if len(suggestions) > 1:
        if all(isinstance(actuator, Readable) for actuator in actuators):
            current_position = yield from seq_read(cast(Sequence[Readable], actuators))
        else:
            current_position = None
        suggestions = route_suggestions(
            suggestions, starting_position=current_position, dimensions=[actuator.name for actuator in actuators]
        )

    acquisition_order = [suggestion[ID_KEY] for suggestion in suggestions]
    run_md = dict(md or {})
    run_md.update(
        {
            # Top-level "blop_" keys are kept for back-compat; new keys go under "bluesky-adaptive".
            "blop_suggestions": suggestions,
            "blop_acquisition_order": acquisition_order,
            "bluesky-adaptive": {**run_md.get("bluesky-adaptive", {}), ACQUISITION_ORDER_KEY: acquisition_order},
            "run_key": _DEFAULT_ACQUIRE_RUN_KEY,
        }
    )
    plan_args = _unpack_for_list_scan(suggestions, actuators)
    return (
        # TODO: fix argument type in bluesky.plans.list_scan
        yield from bpp.msg_mutator(
            bpp.set_run_key_wrapper(
                bp.list_scan(
                    readables,
                    *plan_args,  # type: ignore[arg-type]
                    per_step=per_step,
                    md=run_md,
                    **kwargs,
                ),
                _DEFAULT_ACQUIRE_RUN_KEY,
            ),
            lambda msg: None if msg.command == "checkpoint" else msg,
        )
    )


def _acquire_and_evaluate(
    optimization_problem: OptimizationProblem[TUid],
    suggestions: Sequence[Mapping],
    acquisition_plan_kwargs: Mapping[str, Any],
) -> MsgGenerator[tuple[TUid, Sequence[Mapping]]]:
    """Acquire and evaluate suggestions, then validate the outcomes.

    Any failure marks the suggestions failed on a ``TrialFaultAware`` optimizer before it is re-raised.
    """
    if optimization_problem.acquisition_plan is None:
        acquisition_plan = cast(AcquisitionPlan[TUid], default_acquire)
    else:
        acquisition_plan = optimization_problem.acquisition_plan
    optimizer = optimization_problem.optimizer
    try:
        uid = yield from acquisition_plan(
            suggestions, optimization_problem.actuators, optimization_problem.sensors, **acquisition_plan_kwargs
        )
        # A checkpoint here keeps the closed acquisition out of the replay window of the evaluation,
        # whichever plan ran it; resuming evaluation then cannot replay its messages.
        yield Msg("checkpoint")
        outcomes = yield from call_in_thread(optimization_problem.evaluation_function, uid, suggestions)
        _validate_outcomes(outcomes, suggestions)
    except Exception:
        if isinstance(optimizer, TrialFaultAware):
            optimizer.register_failures(suggestions)
        raise
    return uid, outcomes


def _suggest(optimizer: Optimizer, n_points: int) -> MsgGenerator[Sequence[Mapping]]:
    """Get suggestions in a worker thread, marking them failed on a ``TrialFaultAware`` optimizer if interrupted."""
    suggestions, interruption = yield from finish_in_thread(optimizer.suggest, n_points)
    if interruption is not None:
        # The plan ends without acquiring them, so they would otherwise stay pending.
        if isinstance(optimizer, TrialFaultAware):
            optimizer.register_failures(suggestions)
        raise interruption
    return suggestions


def _ingest_and_record(
    optimizer: Optimizer,
    recorder: RunRecorder,
    iteration: int,
    uid: Any,
    suggestions: Sequence[Mapping],
    outcomes: Sequence[Mapping],
    ingested: Sequence[Mapping] | None = None,
) -> MsgGenerator[None]:
    """
    Ingest a step's outcomes in a worker thread, then record the step.

    The step is recorded after it is ingested, so that a failing callback cannot cost the optimizer an evaluated
    step. An exception the RunEngine throws in meanwhile, such as the ``RequestStop`` of ``RE.stop()``, is raised
    once an ingested step is recorded. ``ingested`` replaces ``outcomes`` as what the optimizer ingests.
    """
    _, interruption = yield from finish_in_thread(optimizer.ingest, outcomes if ingested is None else ingested)
    if isinstance(optimizer, ReportsPoints):
        # The last interruption decides the exit status, as a later RE.abort() overrides RE.stop().
        if recorder.data_keys is None:
            data_keys, later = yield from finish_in_thread(optimizer.describe_points)
            recorder.data_keys = data_keys
            interruption = later or interruption
        points, later = yield from finish_in_thread(optimizer.report_points, suggestions, outcomes)
        interruption = later or interruption
        recorder.record_points(iteration, uid, points)
    else:
        recorder.record(iteration, uid, suggestions, outcomes)
    if interruption is not None:
        raise interruption


@plan
def optimize(
    optimization_problem: OptimizationProblem[TUid],
    iterations: int | None = 1,
    n_points: int = 1,
    checkpoint_interval: int | None = None,
    *,
    callbacks: Iterable[DocumentCallback] = (),
    metadata: Mapping[str, Any] | None = None,
    acquisition_plan_kwargs: Mapping[str, Any] | None = None,
) -> MsgGenerator[None]:
    """
    Solve the optimization problem.

    Parameters
    ----------
    optimization_problem : OptimizationProblem
        The optimization problem to solve.
    iterations : int | None, optional
        The maximum number of optimization iterations to run. If None, run until
        the optimizer's stopping criterion is met. An optimizer implementing
        :class:`bluesky_adaptive.protocols.SupportsStoppingCriteria` is required when None.
    n_points : int, optional
        The number of points to suggest per iteration.
    checkpoint_interval : int | None, optional
        The number of iterations between optimizer checkpoints. If None, checkpoints
        will not be saved. Optimizer must implement the
        :class:`bluesky_adaptive.protocols.Checkpointable` protocol.
    callbacks : Iterable[DocumentCallback], optional
        Callbacks that receive the optimization run's documents.
    metadata : Mapping[str, Any] | None, optional
        Extra start document metadata for the optimization run. Keys the plan records take precedence.
    acquisition_plan_kwargs : Mapping[str, Any] | None, optional
        Keyword arguments passed to the acquisition plan on every acquisition of this call.

    Raises
    ------
    ValueError
        If ``iterations`` is None and the optimizer does not implement
        :class:`bluesky_adaptive.protocols.SupportsStoppingCriteria`.

    See Also
    --------
    bluesky_adaptive.protocols.OptimizationProblem : The problem to solve.
    bluesky_adaptive.protocols.Checkpointable : The protocol for checkpointable objects.
    """
    optimizer = optimization_problem.optimizer
    if iterations is None and not isinstance(optimizer, SupportsStoppingCriteria):
        raise ValueError("iterations=None requires an optimizer that implements SupportsStoppingCriteria")
    recorder = RunRecorder(
        callbacks=callbacks,
        metadata={
            **(metadata or {}),
            **collect_optimization_metadata(optimization_problem, "optimize"),
            "plan_name": "optimize",
            "iterations": iterations,
            "n_points": n_points,
            "checkpoint_interval": checkpoint_interval,
        },
    )
    iteration = 0
    suggestions: Sequence[Mapping] = []
    try:
        for iteration in count() if iterations is None else range(iterations):
            suggestions = []  # a failing suggest() must not report the previous iteration's IDs
            suggestions = yield from _suggest(optimizer, n_points)
            _validate_suggestions(suggestions)
            uid, outcomes = yield from _acquire_and_evaluate(
                optimization_problem, suggestions, acquisition_plan_kwargs or {}
            )
            yield from _ingest_and_record(optimizer, recorder, iteration, uid, suggestions, outcomes)

            if isinstance(optimizer, SupportsStoppingCriteria):
                stop_now, stop_reason = optimizer.should_stop()
                if stop_now:
                    reason = f"Stopping criterion met at iteration {iteration}: {stop_reason or 'No reason provided'}"
                    logger.info(reason)
                    recorder.stop("success", reason)
                    return

            # Possibly take a checkpoint of the optimizer state
            _maybe_checkpoint(optimizer, checkpoint_interval, iteration)

            # Bluesky checkpoint for mid-optimization pauses
            yield Msg("checkpoint")
    except BaseException as error:
        recorder.stop_for(error, iteration, suggestions)
        raise
    recorder.stop()


def _close_run_for(error: Exception) -> MsgGenerator[None]:
    """Close the open run with the exit status that :func:`bluesky.preprocessors.run_wrapper` gives ``error``."""
    if isinstance(error, RequestStop | RequestAbort):
        yield from bps.close_run(exit_status=error.exit_status)
    else:
        yield from bps.close_run(exit_status="fail", reason=str(error))


@plan
def optimize_in_run(
    optimization_problem: OptimizationProblem[TUid],
    iterations: int = 1,
    n_points: int = 1,
    checkpoint_interval: int | None = None,
    *,
    callbacks: Iterable[DocumentCallback] = (),
    metadata: Mapping[str, Any] | None = None,
    acquisition_plan_kwargs: Mapping[str, Any] | None = None,
) -> MsgGenerator[None]:
    """Solve an optimization problem by acquiring every suggestion inside one Bluesky run.

    .. warning::

        This plan is **experimental**. Its API is not yet stable and may change in
        future releases without a deprecation period.

    Parameters
    ----------
    optimization_problem : OptimizationProblem
        The optimization problem to solve.
    iterations : int, optional
        The number of optimization iterations to run.
    n_points : int, optional
        The number of points to suggest per iteration.
    checkpoint_interval : int | None, optional
        The number of iterations between optimizer checkpoints. If None, checkpoints
        will not be saved. Optimizer must implement the
        :class:`bluesky_adaptive.protocols.Checkpointable` protocol.
    callbacks : Iterable[DocumentCallback], optional
        Callbacks that receive the optimization run's documents.
    metadata : Mapping[str, Any] | None, optional
        Extra start document metadata for the optimization run. Keys the plan records take precedence.
    acquisition_plan_kwargs : Mapping[str, Any] | None, optional
        Keyword arguments passed to the acquisition plan on every acquisition of this call.
    """
    optimization_md = {
        **collect_optimization_metadata(optimization_problem, "optimize_in_run"),
        "plan_name": "optimize_in_run",
        "iterations": iterations,
        "n_points": n_points,
        "checkpoint_interval": checkpoint_interval,
    }
    plan_kwargs = acquisition_plan_kwargs or {}

    optimizer = optimization_problem.optimizer
    actuators = optimization_problem.actuators
    acquisition_plan = (
        cast(AcquisitionPlan[TUid], list_scan_in_run)
        if optimization_problem.acquisition_plan is None
        else optimization_problem.acquisition_plan
    )

    def _optimize(acquisition_run_uid: str) -> MsgGenerator[tuple[RunRecorder, str]]:
        """Run the loop, returning the recorder and the reason to stop its run with once the RunEngine run closes."""
        recorder = RunRecorder(
            callbacks=callbacks,
            metadata={
                **(metadata or {}),
                **optimization_md,
                "bluesky-adaptive": {
                    **optimization_md["bluesky-adaptive"],
                    ACQUISITION_RUN_UID_KEY: acquisition_run_uid,
                },
            },
        )
        iteration = 0
        suggestions: Sequence[Mapping] = []
        try:
            for iteration in range(iterations):
                suggestions = []  # a failing suggest() must not report the previous iteration's IDs
                suggestions = yield from _suggest(optimizer, n_points)
                _validate_suggestions(suggestions)
                try:
                    uid = yield from _reject_child_run_messages(
                        acquisition_plan(suggestions, actuators, optimization_problem.sensors, **plan_kwargs)
                    )
                    outcomes = yield from call_in_thread(optimization_problem.evaluation_function, uid, suggestions)
                    _validate_outcomes(outcomes, suggestions)
                except Exception:
                    if isinstance(optimizer, TrialFaultAware):
                        # TODO: Is it possible to be more fine-grained than this?
                        # Some suggestions may have been acquired/evaluated without issue.
                        optimizer.register_failures(suggestions)
                    raise

                yield from _ingest_and_record(optimizer, recorder, iteration, uid, suggestions, outcomes)

                if isinstance(optimizer, SupportsStoppingCriteria):
                    stop_now, stop_reason = optimizer.should_stop()
                    if stop_now:
                        reason = f"Stopping criterion met at iteration {iteration}: {stop_reason or 'No reason provided'}"
                        logger.info(reason)
                        return recorder, reason

                _maybe_checkpoint(optimizer, checkpoint_interval, iteration)
        except BaseException as error:
            recorder.stop_for(error, iteration, suggestions)
            raise
        return recorder, ""

    @bpp.set_run_key_decorator(OPTIMIZE_IN_RUN_KEY)
    def _optimize_in_run() -> MsgGenerator[None]:
        # Not run_wrapper: the wrapped plan could not see the run UID, which the optimization run records.
        acquisition_run_uid = yield from bps.open_run({"plan_name": "optimize_in_run", "run_key": OPTIMIZE_IN_RUN_KEY})
        recorder, reason = yield from bpp.contingency_wrapper(
            _optimize(acquisition_run_uid), except_plan=_close_run_for, else_plan=bps.close_run
        )
        # Stopped after the RunEngine run closes, so that a callback failing on the stop document does not fail a
        # run that acquired every point. The callback's exception is raised after both runs close.
        recorder.stop("success", reason)

    return (yield from _optimize_in_run())


@plan
def sample_suggestions(
    optimization_problem: OptimizationProblem[TUid],
    suggestions: Sequence[Mapping],
    *,
    callbacks: Iterable[DocumentCallback] = (),
    metadata: Mapping[str, Any] | None = None,
    acquisition_plan_kwargs: Mapping[str, Any] | None = None,
) -> MsgGenerator[tuple[TUid, Sequence[Mapping], Sequence[Mapping]]]:
    """
    Evaluate specific parameter combinations.

    This plan acquires data for given suggestions and ingests results into the optimizer.
    Supports both optimizer-generated suggestions (with "_id") and manual points
    (without "_id", if optimizer implements CanRegisterSuggestions).

    Parameters
    ----------
    optimization_problem : OptimizationProblem
        The optimization problem.
    suggestions : Sequence[Mapping]
        Parameter combinations to evaluate. Can be:

        - Optimizer suggestions (with "_id" keys from suggest())
        - Manual points (without "_id", requires CanRegisterSuggestions protocol)

    callbacks : Iterable[DocumentCallback], optional
        Callbacks that receive the optimization run's documents.
    metadata : Mapping[str, Any] | None, optional
        Extra start document metadata for the optimization run. Keys the plan records take precedence.
    acquisition_plan_kwargs : Mapping[str, Any] | None, optional
        Keyword arguments passed to the acquisition plan.

    Returns
    -------
    uid : TUid
        The acquisition UID returned by the acquisition plan.
    suggestions : Sequence[Mapping]
        Suggestions with "_id" keys.
    outcomes : Sequence[Mapping]
        Evaluated outcomes.

    Raises
    ------
    ValueError
        If suggestions lack "_id" and optimizer doesn't implement CanRegisterSuggestions, if their "_id" values are
        not unique and hashable, or if the outcomes do not carry the same "_id" values.

    See Also
    --------
    optimize : Standard optimizer-driven loop.
    bluesky_adaptive.protocols.CanRegisterSuggestions : Protocol for manual suggestions.
    """
    optimizer = optimization_problem.optimizer
    # Ensure the suggestions have an ID_KEY or register them with the optimizer
    if not isinstance(optimizer, CanRegisterSuggestions) and any(ID_KEY not in suggestion for suggestion in suggestions):
        raise ValueError(
            f"All suggestions must contain an '{ID_KEY}' key to later match with the outcomes or your optimizer must "
            "implement the `bluesky_adaptive.protocols.CanRegisterSuggestions` protocol. Please review your optimizer "
            f"implementation. Got suggestions: {suggestions}"
        )
    elif isinstance(optimizer, CanRegisterSuggestions):
        suggestions = optimizer.register_suggestions(suggestions)
    _validate_suggestions(suggestions)

    try:
        recorder = RunRecorder(
            callbacks=callbacks,
            metadata={
                **(metadata or {}),
                **collect_optimization_metadata(optimization_problem, "sample_suggestions"),
                "plan_name": "sample_suggestions",
                "suggestions": suggestions,
            },
        )
    except BaseException:
        # Registered before the start document, which records them, so a run that cannot start fails its trials.
        if isinstance(optimizer, TrialFaultAware):
            optimizer.register_failures(suggestions)
        raise
    try:
        uid, outcomes = yield from _acquire_and_evaluate(optimization_problem, suggestions, acquisition_plan_kwargs or {})
        yield from _ingest_and_record(optimizer, recorder, -1, uid, suggestions, outcomes)
    except BaseException as error:
        recorder.stop_for(error, -1, suggestions)
        raise
    recorder.stop()
    return uid, suggestions, outcomes


def acquire_baseline(
    optimization_problem: OptimizationProblem[TUid],
    parameterization: Mapping[str, Any] | None = None,
    *,
    callbacks: Iterable[DocumentCallback] = (),
    metadata: Mapping[str, Any] | None = None,
    acquisition_plan_kwargs: Mapping[str, Any] | None = None,
) -> MsgGenerator[None]:
    """
    Acquire a baseline reading. Useful for relative outcome constraints.

    Parameters
    ----------
    optimization_problem : OptimizationProblem
        The optimization problem to solve.
    parameterization : dict[str, Any] | None = None
        Move the DOFs to the given parameterization, if provided.
    callbacks : Iterable[DocumentCallback], optional
        Callbacks that receive the optimization run's documents.
    metadata : Mapping[str, Any] | None, optional
        Extra start document metadata for the optimization run. Keys the plan records take precedence.
    acquisition_plan_kwargs : Mapping[str, Any] | None, optional
        Keyword arguments passed to the acquisition plan.

    See Also
    --------
    default_acquire : The default plan to acquire data.
    """
    actuators = optimization_problem.actuators
    if parameterization is None:
        if all(isinstance(actuator, Readable) for actuator in actuators):
            parameterization = yield from seq_read(cast(Sequence[Readable], actuators))
        else:
            raise ValueError(
                "All actuators must also implement the Readable protocol to acquire a baseline from current positions."
            )
    parameterization_copy = dict(parameterization)
    if ID_KEY not in parameterization:
        parameterization_copy[ID_KEY] = "baseline"
    optimizer = optimization_problem.optimizer
    if optimization_problem.acquisition_plan is None:
        acquisition_plan = cast(AcquisitionPlan[TUid], default_acquire)
    else:
        acquisition_plan = optimization_problem.acquisition_plan
    points = [parameterization_copy]
    recorder = RunRecorder(
        callbacks=callbacks,
        metadata={
            **(metadata or {}),
            **collect_optimization_metadata(optimization_problem, "acquire_baseline"),
            "plan_name": "acquire_baseline",
            "suggestions": points,
        },
    )
    # The baseline becomes a trial only when it is ingested, so no failures are registered.
    try:
        uid = yield from acquisition_plan(points, actuators, optimization_problem.sensors, **(acquisition_plan_kwargs or {}))
        # A checkpoint here keeps the closed acquisition out of the replay window of the evaluation,
        # whichever plan ran it; resuming evaluation then cannot replay its messages.
        yield Msg("checkpoint")
        outcomes = yield from call_in_thread(optimization_problem.evaluation_function, uid, points)
        _validate_outcomes(outcomes, points)
        yield from _ingest_and_record(
            optimizer, recorder, -1, uid, points, outcomes, ingested=[{**outcomes[0], **parameterization_copy}]
        )
    except BaseException as error:
        recorder.stop_for(error, -1, points)
        raise
    recorder.stop()
