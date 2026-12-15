from dataclasses import dataclass
from functools import partial
from threading import Event, get_ident
from typing import cast
from unittest.mock import MagicMock, patch

import bluesky.plan_stubs as bps
import pytest
from bluesky.run_engine import RunEngine
from bluesky.utils import PlanHalt, RequestAbort, RequestStop, RunEngineInterrupted, plan

from bluesky_adaptive.evaluation import per_suggestion
from bluesky_adaptive.evaluation.documents import RunEventBuffer
from bluesky_adaptive.plan_stubs import list_scan_in_run
from bluesky_adaptive.plans import (
    acquire_baseline,
    default_acquire,
    optimize,
    optimize_in_run,
    sample_suggestions,
)
from bluesky_adaptive.protocols import (
    AcquisitionPlan,
    CanRegisterSuggestions,
    EvaluationFunction,
    OptimizationProblem,
    Optimizer,
    ReportsPoints,
    SupportsStoppingCriteria,
    TrialFaultAware,
)
from bluesky_adaptive.utils import route_suggestions

from .conftest import AlwaysSuccessfulStatus, CheckpointableOptimizer, MovableSignal, ReadableSignal


@plan
def _test_acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
    """Acquisition plan that returns a predictable uid for testing."""
    yield from bps.null()
    return "test-uid-123"


@plan
def _tuple_acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
    """Acquisition plan that returns a tuple acquisition identifier."""
    yield from bps.null()
    return ("event-a", "event-b")


class _CustomAcquisitionIdentifier:
    def __hash__(self):
        return 1

    def __repr__(self):
        return "CustomAcquisitionIdentifier()"


_CUSTOM_ACQUISITION_IDENTIFIER = _CustomAcquisitionIdentifier()


@plan
def _custom_identifier_acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
    """Acquisition plan that returns a custom hashable acquisition identifier."""
    yield from bps.null()
    return _CUSTOM_ACQUISITION_IDENTIFIER


@dataclass
class _DataclassAcquisitionUID:
    run_uid: str
    item_uid: str | None
    plan_name: str
    metadata: dict[str, object]


_DATACLASS_ACQUISITION_UID = _DataclassAcquisitionUID(
    run_uid="run-123",
    item_uid=None,
    plan_name="count",
    metadata={"stream": "primary"},
)


@plan
def _dataclass_uid_acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
    """Acquisition plan that returns a dataclass UID."""
    yield from bps.null()
    return _DATACLASS_ACQUISITION_UID


class _ArrayRejectingAcquisitionUID:
    def __array__(self, dtype=None, copy=None):
        raise TypeError("Not array-like")

    def __repr__(self):
        return "ArrayRejectingAcquisitionUID()"


_ARRAY_REJECTING_ACQUISITION_UID = _ArrayRejectingAcquisitionUID()


@plan
def _array_rejecting_uid_acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
    """Acquisition plan that returns a UID that rejects NumPy coercion."""
    yield from bps.null()
    return _ARRAY_REJECTING_ACQUISITION_UID


class _UnhashableAcquisitionReference:
    __hash__ = None

    def __repr__(self):
        return "UnhashableAcquisitionReference()"


_UNHASHABLE_ACQUISITION_REFERENCE = _UnhashableAcquisitionReference()


@plan
def _unhashable_reference_acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
    """Acquisition plan that returns an unhashable acquisition UID."""
    yield from bps.null()
    return _UNHASHABLE_ACQUISITION_REFERENCE


class StageableReadable(ReadableSignal):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.stage_count = 0
        self.unstage_count = 0

    def stage(self):
        self.stage_count += 1
        return [self]

    def unstage(self):
        self.unstage_count += 1
        return [self]


def _collect_documents():
    """Return a callback and list that collect documents."""
    documents = []

    def callback(name, doc):
        documents.append((name, dict(doc)))

    return callback, documents


def _events_by_stream(documents):
    """Group event documents by descriptor stream name."""
    descriptors = {doc["uid"]: doc["name"] for name, doc in documents if name == "descriptor"}
    events = {}
    for name, doc in documents:
        if name == "event":
            events.setdefault(descriptors[doc["descriptor"]], []).append(doc)
    return events


def _as_list(value):
    return list(value) if hasattr(value, "__iter__") and not isinstance(value, str) else [value]


@pytest.fixture(scope="function")
def RE():
    return RunEngine({})


@pytest.mark.parametrize("plan_name", ["optimize", "sample_suggestions", "acquire_baseline"])
@pytest.mark.parametrize("suspend", [False, True], ids=["immediate_pause", "suspension"])
@pytest.mark.parametrize("custom_acquisition", [False, True], ids=["builtin_acquisition", "custom_acquisition"])
def test_resume_during_evaluation_does_not_replay_closed_acquisition(RE, plan_name, suspend, custom_acquisition):
    release = Event()
    buffer = RunEventBuffer()
    evaluate_data = per_suggestion(lambda data: {"objective": 2 * data["x"]}, buffer.pop)

    async def release_suspension():
        release.set()

    def evaluate(uid, suggestions):
        if suspend:
            RE.request_suspend(release_suspension)
        else:
            RE.request_pause(defer=False)
        assert release.wait(5), "evaluation was not released"
        return evaluate_data(uid, suggestions)

    def custom_acquire(*args, **kwargs):
        return (yield from default_acquire(*args, **kwargs))

    optimizer = MagicMock(spec=Optimizer)
    suggestions = [{"x": 1.0, "_id": "first"}, {"x": 3.0, "_id": "second"}]
    optimizer.suggest.return_value = suggestions
    evaluation_function = MagicMock(side_effect=evaluate)
    problem = OptimizationProblem(
        optimizer,
        [MovableSignal("x")],
        [],
        evaluation_function,
        acquisition_plan=custom_acquire if custom_acquisition else None,
    )

    callback, documents = _collect_documents()
    RE.subscribe(buffer)
    RE.subscribe(callback)
    if plan_name == "optimize":
        acquisition_and_evaluation = optimize(problem, n_points=2)
    elif plan_name == "sample_suggestions":
        acquisition_and_evaluation = sample_suggestions(problem, suggestions)
    else:
        acquisition_and_evaluation = acquire_baseline(problem, {"x": 1.0})

    try:
        if suspend:
            RE(acquisition_and_evaluation)
        else:
            with pytest.raises(RunEngineInterrupted):
                RE(acquisition_and_evaluation)
            assert documents[-1][0] == "stop"
            assert documents[-1][1]["exit_status"] == "success"
            optimizer.ingest.assert_not_called()
            release.set()
            RE.resume()
    finally:
        release.set()

    evaluation_function.assert_called_once()
    expected = (
        [{"objective": 2.0, "_id": "baseline", "x": 1.0}]
        if plan_name == "acquire_baseline"
        else [{"objective": 2.0, "_id": "first"}, {"objective": 6.0, "_id": "second"}]
    )
    optimizer.ingest.assert_called_once_with(expected)
    assert [doc["seq_num"] for name, doc in documents if name == "event"] == list(range(1, len(expected) + 1))
    assert [doc["exit_status"] for name, doc in documents if name == "stop"] == ["success"]


def test_optimize_honors_deferred_pause_after_default_acquisition(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x": 1.0, "_id": "first"}, {"x": 3.0, "_id": "second"}]
    buffer = RunEventBuffer()
    evaluate = MagicMock(side_effect=per_suggestion(lambda data: {"objective": data["x"]}, buffer.pop))
    problem = OptimizationProblem(optimizer, [MovableSignal("x")], [], evaluate)
    callback, documents = _collect_documents()
    RE.subscribe(buffer)
    RE.subscribe(callback)
    steps = 0

    def per_step(detectors, step, pos_cache):
        nonlocal steps
        if steps == 0:
            yield from bps.deferred_pause()
        steps += 1
        yield from bps.one_nd_step(detectors, step, pos_cache)

    with pytest.raises(RunEngineInterrupted):
        RE(optimize(problem, n_points=2, acquisition_plan_kwargs={"per_step": per_step}))
    try:
        assert [name for name, _ in documents] == ["start", "descriptor", "event", "event", "stop"]
        assert documents[-1][1]["exit_status"] == "success"
        evaluate.assert_not_called()
        optimizer.ingest.assert_not_called()
    finally:
        RE.resume()

    evaluate.assert_called_once()
    optimizer.ingest.assert_called_once_with([{"objective": 1.0, "_id": "first"}, {"objective": 3.0, "_id": "second"}])


def test_optimize(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    optimizer.suggest.assert_called_once_with(1)
    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": 0}])
    assert evaluation_function.call_count == 1

    assert [name for name, _ in documents] == ["start", "descriptor", "event", "stop"]
    start = documents[0][1]
    assert (start["plan_name"], start["iterations"], start["n_points"]) == ("optimize", 1, 1)
    assert documents[-1][1]["exit_status"] == "success"
    data = _events_by_stream(documents)["primary"][0]["data"]
    assert "adaptive_suggestion_id" in data
    assert "adaptive_acquisition_uid" in data
    assert "x1" in data
    assert "objective" in data
    assert data["x1"] == 0.0
    assert data["objective"] == 0.0
    assert data["adaptive_acquisition_uid"] and isinstance(data["adaptive_acquisition_uid"], str)


@pytest.mark.parametrize("optimization_plan", [optimize, optimize_in_run])
def test_optimization_plans_record_what_a_points_reporting_optimizer_reports(RE, optimization_plan):
    class PointsOptimizer(Optimizer, ReportsPoints): ...

    optimizer = MagicMock(spec=PointsOptimizer)
    optimizer.suggest.side_effect = [[{"x1": 0.0, "_id": 0}], [{"x1": 1.0, "_id": 1}]]
    optimizer.describe_points.return_value = tuple(
        {name: {"source": "test", "dtype": "number", "shape": []}} for name in ("x1", "objective")
    )
    optimizer.report_points.side_effect = lambda suggestions, outcomes: [
        (s["_id"], {"x1": 10.0 * s["_id"]}, {"objective": 100.0 * s["_id"]}) for s in suggestions
    ]

    def evaluation_function(uid, suggestions):
        return [{"objective": 0.5, "_id": suggestion["_id"]} for suggestion in suggestions]

    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    callback, documents = _collect_documents()
    RE(optimization_plan(problem, iterations=2, callbacks=[callback]))

    assert [name for name, *_ in optimizer.mock_calls] == [
        "suggest",
        "ingest",
        "describe_points",
        "report_points",
        "suggest",
        "ingest",
        "report_points",
    ]
    events = _events_by_stream(documents)["primary"]
    assert [(event["data"]["x1"], event["data"]["objective"]) for event in events] == [(0.0, 0.0), (10.0, 100.0)]


def test_optimize_keeps_run_engine_responsive_during_evaluation(RE):
    responded = Event()

    def evaluate(uid, suggestions):
        RE.loop.call_soon_threadsafe(responded.set)
        assert responded.wait(2), "evaluation blocked the RunEngine loop"
        return [{"objective": 1.0, "_id": suggestions[0]["_id"]}]

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluate,
    )
    RE(optimize(problem))
    optimizer.ingest.assert_called_once_with([{"objective": 1.0, "_id": 0}])


def test_optimize_accepts_unhashable_acquisition_reference(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    captured = []

    def evaluation_function(uid: _UnhashableAcquisitionReference, suggestions: list[dict]) -> list[dict]:
        captured.append(uid)
        return [{"objective": 1.0, "_id": suggestions[0]["_id"]}]

    typed_evaluation_function = cast(EvaluationFunction[_UnhashableAcquisitionReference], evaluation_function)
    typed_acquisition_plan = cast(AcquisitionPlan[_UnhashableAcquisitionReference], _unhashable_reference_acquisition_plan)
    optimization_problem: OptimizationProblem[_UnhashableAcquisitionReference] = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=typed_evaluation_function,
        acquisition_plan=typed_acquisition_plan,
    )

    with pytest.raises(TypeError):
        hash(_UNHASHABLE_ACQUISITION_REFERENCE)

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    assert captured == [_UNHASHABLE_ACQUISITION_REFERENCE]
    optimizer.ingest.assert_called_once_with([{"objective": 1.0, "_id": 0}])
    events = _events_by_stream(documents)["primary"]
    assert events[0]["data"]["adaptive_acquisition_uid"] == repr(_UNHASHABLE_ACQUISITION_REFERENCE)


def test_optimization_failure(RE):
    class Alpha(Optimizer, TrialFaultAware): ...

    suggestion = [{"x1": 0.0, "_id": 0}]
    optimizer = MagicMock(spec=Alpha)
    optimizer.suggest.return_value = suggestion
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    aquisition_function = MagicMock(spec=AcquisitionPlan, side_effect=RuntimeError())
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=aquisition_function,
    )

    callback, documents = _collect_documents()
    with pytest.raises(RuntimeError):
        RE(optimize(optimization_problem, callbacks=[callback]))

    optimizer.register_failures.assert_called_once_with(suggestion)
    assert evaluation_function.call_count == 0
    assert documents[-1][0] == "stop"
    assert documents[-1][1]["exit_status"] == "fail"


def test_evaluation_failure_registers_suggestions(RE):
    class Alpha(Optimizer, TrialFaultAware): ...

    suggestions = [{"x1": 0.0, "_id": 0}]
    optimizer = MagicMock(spec=Alpha)
    optimizer.suggest.return_value = suggestions
    evaluation_function = MagicMock(spec=EvaluationFunction, side_effect=RuntimeError("evaluation failed"))
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_test_acquisition_plan,
    )

    with pytest.raises(RuntimeError, match="evaluation failed"):
        RE(optimize(optimization_problem))

    optimizer.register_failures.assert_called_once_with(suggestions)
    optimizer.ingest.assert_not_called()


def test_optimize_multiple(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, iterations=5, callbacks=[callback]))

    optimizer.suggest.assert_called_with(1)
    optimizer.ingest.assert_called_with([{"objective": 0.0, "_id": 0}])
    assert optimizer.suggest.call_count == 5
    assert optimizer.ingest.call_count == 5
    assert evaluation_function.call_count == 5

    events = _events_by_stream(documents)["primary"]
    assert len(events) == 5
    for event in events:
        data = event["data"]
        assert "adaptive_suggestion_id" in data
        assert "adaptive_acquisition_uid" in data
        assert "x1" in data
        assert "objective" in data
        assert data["x1"] == 0.0
        assert data["objective"] == 0.0


def test_optimize_multiple_with_n_points(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [
        {"x1": 0.0, "externally_controlled": 300.0, "_id": 0},
        {"x1": 0.1, "externally_controlled": 310.0, "_id": 1},
    ]
    evaluation_function = MagicMock(
        spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}, {"objective": 0.1, "_id": 1}]
    )
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )
    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, iterations=5, n_points=2, callbacks=[callback]))
    optimizer.suggest.assert_called_with(2)
    optimizer.ingest.assert_called_with([{"objective": 0.0, "_id": 0}, {"objective": 0.1, "_id": 1}])
    assert optimizer.suggest.call_count == 5
    assert optimizer.ingest.call_count == 5
    assert evaluation_function.call_count == 5

    events = _events_by_stream(documents)["primary"]
    assert len(events) == 10
    for ind, event in enumerate(events):
        ard = ind % 2
        data = event["data"]
        assert "adaptive_suggestion_id" in data
        assert "adaptive_acquisition_uid" in data
        assert "x1" in data
        assert "objective" in data

        assert data["adaptive_suggestion_id"] == ["0", "1"][ard]
        assert data["x1"] == [0.0, 0.1][ard]
        assert data["objective"] == [0.0, 0.1][ard]


def test_optimize_complex_case(RE):
    """Test with multi-suggest, multi-parameter, multi-objective, multi-readable case."""

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [
        {"x1": 0.0, "x2": 0.0, "x3": 0.0, "_id": 0},
        {"x1": 0.1, "x2": 0.2, "x3": 0.3, "_id": 1},
    ]
    evaluation_function = MagicMock(
        spec=EvaluationFunction,
        return_value=[
            {"objective1": 0.0, "objective2": 0.1, "_id": 0},
            {"objective1": 0.1, "objective2": 0.2, "_id": 1},
        ],
    )
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[
            MovableSignal("x1", initial_value=-1.0),
            MovableSignal("x2", initial_value=-1.0),
            MovableSignal("x3", initial_value=-1.0),
        ],
        sensors=[ReadableSignal("readable1"), ReadableSignal("readable2")],
        evaluation_function=evaluation_function,
    )

    callback, documents = _collect_documents()
    uids = RE(optimize(optimization_problem, iterations=2, n_points=2, callbacks=[callback]))

    optimizer.suggest.assert_called_with(2)
    optimizer.ingest.assert_called_with(
        [
            {"objective1": 0.0, "objective2": 0.1, "_id": 0},
            {"objective1": 0.1, "objective2": 0.2, "_id": 1},
        ]
    )
    assert optimizer.suggest.call_count == 2
    assert optimizer.ingest.call_count == 2
    assert evaluation_function.call_count == 2

    events = _events_by_stream(documents)["primary"]
    assert len(events) == 4
    for ind, event in enumerate(events):
        ard = ind % 2
        data = event["data"]
        assert "adaptive_suggestion_id" in data
        assert "adaptive_acquisition_uid" in data
        assert "x1" in data
        assert "x2" in data
        assert "x3" in data
        assert "objective1" in data
        assert "objective2" in data
        assert data["x1"] == [0.0, 0.1][ard]
        assert data["x2"] == [0.0, 0.2][ard]
        assert data["x3"] == [0.0, 0.3][ard]
        assert data["objective1"] == [0.0, 0.1][ard]
        assert data["objective2"] == [0.1, 0.2][ard]
        assert data["adaptive_suggestion_id"] == ["0", "1"][ard]
        assert data["adaptive_acquisition_uid"] in uids  # uids not ordered


@pytest.mark.parametrize("checkpoint_interval", [0, 1, 2, 3])
def test_optimize_with_checkpoint_every_iteration(RE, checkpoint_interval):
    optimizer = MagicMock(spec=CheckpointableOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    with patch.object(optimizer, "checkpoint", wraps=optimizer.checkpoint) as mock_checkpoint:
        RE(optimize(optimization_problem, iterations=5, n_points=2, checkpoint_interval=checkpoint_interval))
        if checkpoint_interval == 0:
            assert mock_checkpoint.call_count == 0
        else:
            assert mock_checkpoint.call_count == 5 // checkpoint_interval


def test_optimize_with_non_checkpointable_optimizer(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )
    with pytest.raises(ValueError, match="optimizer is not checkpointable"):
        RE(optimize(optimization_problem, iterations=5, n_points=2, checkpoint_interval=1))


def test_optimize_in_run_defaults_to_ordered_suggestion_ids(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 10.0, "_id": "far"}, {"x1": 1.0, "_id": "near"}]
    movable = MovableSignal("x1", initial_value=0.0)
    readable = ReadableSignal("objective")
    captured = []

    callback, documents = _collect_documents()
    RE.subscribe(callback)

    def evaluation_function(uid: tuple[str, ...], suggestions: list[dict]) -> list[dict]:
        captured.append((uid, suggestions))
        events_by_stream = _events_by_stream(documents)
        primary_values = [event["data"]["x1"] for event in events_by_stream["primary"]]
        assert uid == ("near", "far")
        assert suggestions == [{"x1": 10.0, "_id": "far"}, {"x1": 1.0, "_id": "near"}]
        assert primary_values == [1.0, 10.0]
        return [{"objective": float(index), "_id": suggestion_id} for index, suggestion_id in enumerate(uid)]

    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[movable],
        sensors=[readable],
        evaluation_function=evaluation_function,
    )

    try:
        RE(optimize_in_run(optimization_problem, n_points=2))
    finally:
        RE.unsubscribe(callback)

    assert captured == [(("near", "far"), [{"x1": 10.0, "_id": "far"}, {"x1": 1.0, "_id": "near"}])]
    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": "near"}, {"objective": 1.0, "_id": "far"}])
    start_docs = [doc for name, doc in documents if name == "start"]
    assert len(start_docs) == 1
    assert start_docs[0]["run_key"] == "optimize_in_run"
    assert len(_events_by_stream(documents)["primary"]) == 2


def test_optimize_in_run_sends_an_optimization_run_linked_to_its_run(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 10.0, "_id": "far"}, {"x1": 1.0, "_id": "near"}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=0.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=lambda uid, suggestions: [{"y": 2 * s["x1"], "_id": s["_id"]} for s in suggestions],
    )
    run_callback, run_documents = _collect_documents()
    callback, documents = _collect_documents()
    RE.subscribe(run_callback)

    RE(optimize_in_run(problem, n_points=2, callbacks=[callback]))

    (run_start,) = [doc for name, doc in run_documents if name == "start"]
    assert run_start["run_key"] == "optimize_in_run"
    # Only the optimization run is found by the optimization UID.
    assert "optimization_uid" not in run_start.get("bluesky-adaptive", {})
    assert set(_events_by_stream(run_documents)) == {"primary"}
    assert [name for name, _ in documents] == ["start", "descriptor", "event", "event", "stop"]
    start = documents[0][1]
    assert start["bluesky-adaptive"]["acquisition_run_uid"] == run_start["uid"]
    assert start["bluesky-adaptive"]["optimization_uid"] == problem.optimization_uid
    rows = [event["data"] for event in _events_by_stream(documents)["primary"]]
    assert [(row["adaptive_suggestion_id"], row["x1"], row["y"]) for row in rows] == [
        ("far", 10.0, 20.0),
        ("near", 1.0, 2.0),
    ]
    assert {row["adaptive_acquisition_uid"] for row in rows} == {repr(("near", "far"))}
    assert documents[-1][1]["exit_status"] == "success"


def test_list_scan_in_run_allows_custom_per_step_streams(RE):
    def per_step(detectors, step, pos_cache):
        yield from bps.one_nd_step(detectors, step, pos_cache)
        yield from bps.trigger_and_read(detectors, name="monitor")
        yield from bps.trigger_and_read(detectors, name="monitor")

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}, {"x1": 1.0, "_id": 1}]
    readable = ReadableSignal("objective")

    def evaluation_function(uid: tuple[int, ...], suggestions: list[dict]) -> list[dict]:
        assert uid == (0, 1)
        assert suggestions == [{"x1": 0.0, "_id": 0}, {"x1": 1.0, "_id": 1}]
        return [{"objective": 0.0, "_id": 0}, {"objective": 1.0, "_id": 1}]

    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[readable],
        evaluation_function=evaluation_function,
        acquisition_plan=partial(list_scan_in_run, per_step=per_step),
    )
    callback, documents = _collect_documents()
    RE.subscribe(callback)
    try:
        RE(optimize_in_run(optimization_problem, n_points=2))
    finally:
        RE.unsubscribe(callback)

    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": 0}, {"objective": 1.0, "_id": 1}])
    events_by_stream = _events_by_stream(documents)
    assert len(events_by_stream["primary"]) == 2
    assert len(events_by_stream["monitor"]) == 4


def test_list_scan_in_run_accepts_no_sensors(RE):
    movable = MovableSignal("x1", initial_value=-1.0)
    acquisition_ids = []

    @plan
    def in_run():
        yield from bps.open_run()
        acquisition_ids.append((yield from list_scan_in_run([{"x1": 0.0, "_id": "point"}], [movable], sensors=None)))
        yield from bps.close_run()

    RE(in_run())

    assert acquisition_ids == [("point",)]
    assert movable._value == 0.0


def test_list_scan_in_run_ignores_non_readable_sensors(RE, caplog):
    class NamedOnlySensor:
        name = "not-readable"

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[NamedOnlySensor()],
        evaluation_function=evaluation_function,
    )

    RE(optimize_in_run(optimization_problem))

    assert "Some sensors are not readable and will be ignored" in caplog.text
    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": 0}])


def test_list_scan_in_run_routes_without_actuator_readback(RE):
    class MoveOnlySignal:
        def __init__(self, name, initial_value):
            self.name = name
            self.value = initial_value

        @property
        def parent(self):
            return None

        def set(self, value):
            self.value = value
            return AlwaysSuccessfulStatus()

    def per_step(detectors, step, pos_cache):
        yield from bps.move_per_step(step, pos_cache)

    physical_suggestions = [
        {"x1": 0.0, "_id": 0},
        {"x1": 100.0, "_id": 1},
        {"x1": 1.0, "_id": 2},
        {"x1": 99.0, "_id": 3},
    ]
    suggestions = [
        {**suggestion, "externally_controlled": index * 1_000.0} for index, suggestion in enumerate(physical_suggestions)
    ]
    movable = MoveOnlySignal("x1", initial_value=0.0)
    acquisition_ids = []

    @plan
    def in_run():
        yield from bps.open_run()
        acquisition_ids.append((yield from list_scan_in_run(suggestions, [movable], [], per_step=per_step)))
        yield from bps.close_run()

    RE(in_run())

    assert acquisition_ids[0] == tuple(point["_id"] for point in route_suggestions(physical_suggestions))
    suggestion_by_id = {suggestion["_id"]: suggestion for suggestion in suggestions}
    assert movable.value == suggestion_by_id[acquisition_ids[0][-1]]["x1"]


def test_list_scan_in_run_preserves_stage_lifecycle(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    readable = StageableReadable("objective")
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[readable],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": 0}]),
    )

    RE(optimize_in_run(optimization_problem))

    assert readable.stage_count == 1
    assert readable.unstage_count == 1


def test_optimize_in_run_rejects_child_run_control(RE):
    @plan
    def acquisition_plan(suggestions, actuators, sensors, *args, **kwargs):
        yield from bps.open_run(md={"run_key": "child"})
        yield from bps.trigger_and_read(sensors or [])
        yield from bps.close_run()
        return "child-run"

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=acquisition_plan,
    )

    with pytest.raises(ValueError, match="must not issue 'open_run'"):
        RE(optimize_in_run(optimization_problem))

    evaluation_function.assert_not_called()
    optimizer.ingest.assert_not_called()


def test_optimize_in_run_rejects_unhashable_suggestion_ids(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": ["not-hashable"]}]
    evaluation_function = MagicMock(return_value=[{"objective": 0.0, "_id": ["not-hashable"]}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    with pytest.raises(TypeError, match="hashable '_id'"):
        RE(optimize_in_run(optimization_problem))

    evaluation_function.assert_not_called()
    optimizer.ingest.assert_not_called()


def test_optimize_in_run_rejects_duplicate_suggestion_ids(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": "same"}, {"x1": 1.0, "_id": "same"}]
    evaluation_function = MagicMock(return_value=[{"objective": 0.0, "_id": "same"}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    with pytest.raises(ValueError, match="unique '_id'"):
        RE(optimize_in_run(optimization_problem, n_points=2))

    evaluation_function.assert_not_called()
    optimizer.ingest.assert_not_called()


def test_optimize_in_run_registers_failures(RE):
    class FaultAwareOptimizer(Optimizer, TrialFaultAware): ...

    suggestions = [{"x1": 0.0, "_id": 0}]
    optimizer = MagicMock(spec=FaultAwareOptimizer)
    optimizer.suggest.return_value = suggestions
    evaluation_function = MagicMock(side_effect=RuntimeError("evaluation failed"))
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_test_acquisition_plan,
    )

    with pytest.raises(RuntimeError, match="evaluation failed"):
        RE(optimize_in_run(optimization_problem))

    optimizer.register_failures.assert_called_once_with(suggestions)
    optimizer.ingest.assert_not_called()


def test_optimize_rejects_suggestion_without_id(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0}]
    evaluation_function = MagicMock(return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_test_acquisition_plan,
    )

    with pytest.raises(ValueError, match="All suggestions must contain an '_id' key"):
        RE(optimize(optimization_problem))

    evaluation_function.assert_not_called()
    optimizer.ingest.assert_not_called()


@pytest.mark.parametrize(
    ("outcomes", "error_type", "message"),
    [
        ([{"objective": 0.0}, {"objective": 1.0, "_id": "b"}], ValueError, "All outcomes must contain an '_id' key"),
        (
            [{"objective": 0.0, "_id": []}, {"objective": 1.0, "_id": "b"}],
            TypeError,
            "hashable '_id'",
        ),
        (
            [{"objective": 0.0, "_id": "a"}, {"objective": 1.0, "_id": "a"}],
            ValueError,
            "unique '_id'",
        ),
        (
            [{"objective": 0.0, "_id": "a"}, {"objective": 1.0, "_id": "c"}],
            ValueError,
            "same IDs",
        ),
    ],
)
def test_optimize_rejects_invalid_outcome_ids(RE, outcomes, error_type, message):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": "a"}, {"x1": 1.0, "_id": "b"}]
    evaluation_function = MagicMock(return_value=outcomes)
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_test_acquisition_plan,
    )

    with pytest.raises(error_type, match=message):
        RE(optimize(optimization_problem, n_points=2))

    evaluation_function.assert_called_once()
    optimizer.ingest.assert_not_called()


def test_optimize_in_run_checkpoints(RE):
    optimizer = MagicMock(spec=CheckpointableOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": 0}]),
        acquisition_plan=_test_acquisition_plan,
    )

    RE(optimize_in_run(optimization_problem, iterations=3, checkpoint_interval=2))

    assert optimizer.checkpoint.call_count == 1


def test_optimize_event_document_structure(RE):
    """Validate an optimization-run event document in detail."""
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.5, "_id": 0}]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 1.25, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_test_acquisition_plan,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    events = _events_by_stream(documents)["primary"]
    assert len(events) == 1
    data = events[0]["data"]
    assert "adaptive_suggestion_id" in data
    assert "adaptive_acquisition_uid" in data
    assert "x1" in data
    assert "objective" in data

    # Validate predictable values from custom acquisition plan
    assert data["adaptive_acquisition_uid"] == "test-uid-123"
    assert data["adaptive_iteration"] == 0
    assert data["x1"] == 0.5
    assert data["objective"] == 1.25
    assert data["adaptive_suggestion_id"] == "0"


def test_optimize_with_tuple_acquisition_identifier(RE):
    """Pass tuple acquisition identifiers unchanged to evaluation and record them as their repr."""
    suggestion = {"x1": 0.5, "_id": 0}
    outcome = {"objective": 1.25, "_id": 0}
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [suggestion]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[outcome])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_tuple_acquisition_plan,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    acquisition_identifier = ("event-a", "event-b")
    evaluation_function.assert_called_once_with(acquisition_identifier, [suggestion])
    events = _events_by_stream(documents)["primary"]
    assert len(events) == 1
    assert events[0]["data"]["adaptive_acquisition_uid"] == repr(acquisition_identifier)


def test_optimize_with_custom_hashable_acquisition_identifier_uses_repr(RE):
    """Store repr for hashable acquisition identifiers that are not native array-like values."""
    suggestion = {"x1": 0.5, "_id": 0}
    outcome = {"objective": 1.25, "_id": 0}
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [suggestion]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[outcome])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_custom_identifier_acquisition_plan,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    evaluation_function.assert_called_once_with(_CUSTOM_ACQUISITION_IDENTIFIER, [suggestion])
    events = _events_by_stream(documents)["primary"]
    assert len(events) == 1
    assert events[0]["data"]["adaptive_acquisition_uid"] == repr(_CUSTOM_ACQUISITION_IDENTIFIER)


def test_optimize_with_dataclass_acquisition_uid_uses_repr(RE):
    """Store a dataclass acquisition UID via its repr."""
    suggestion = {"x1": 0.5, "_id": 0}
    outcome = {"objective": 1.25, "_id": 0}
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [suggestion]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[outcome])
    typed_evaluation_function = cast(EvaluationFunction[_DataclassAcquisitionUID], evaluation_function)
    typed_acquisition_plan = cast(AcquisitionPlan[_DataclassAcquisitionUID], _dataclass_uid_acquisition_plan)
    optimization_problem: OptimizationProblem[_DataclassAcquisitionUID] = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=typed_evaluation_function,
        acquisition_plan=typed_acquisition_plan,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    evaluation_function.assert_called_once_with(_DATACLASS_ACQUISITION_UID, [suggestion])
    events = _events_by_stream(documents)["primary"]
    assert len(events) == 1
    assert events[0]["data"]["adaptive_acquisition_uid"] == repr(_DATACLASS_ACQUISITION_UID)


def test_optimize_with_array_rejecting_uid_uses_repr(RE):
    """Fall back to repr when a UID rejects NumPy array coercion."""
    suggestion = {"x1": 0.5, "_id": 0}
    outcome = {"objective": 1.25, "_id": 0}
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [suggestion]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[outcome])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_array_rejecting_uid_acquisition_plan,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, callbacks=[callback]))

    evaluation_function.assert_called_once_with(_ARRAY_REJECTING_ACQUISITION_UID, [suggestion])
    events = _events_by_stream(documents)["primary"]
    assert events[0]["data"]["adaptive_acquisition_uid"] == "ArrayRejectingAcquisitionUID()"


def test_optimize_custom_acquisition_plan(RE):
    acquisition_plan = MagicMock(spec=AcquisitionPlan)
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    movable = MovableSignal("x1", initial_value=-1.0)
    readable = ReadableSignal("objective")
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[movable],
        sensors=[readable],
        evaluation_function=evaluation_function,
        acquisition_plan=acquisition_plan,
    )

    RE(optimize(optimization_problem))
    optimizer.suggest.assert_called_once_with(1)
    acquisition_plan.assert_called_once_with(
        [{"x1": 0.0, "_id": 0}],
        [movable],
        [readable],
    )
    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": 0}])
    assert evaluation_function.call_count == 1


def test_default_acquire_single_movable_readable(RE):
    """Test with single movable, position, and readable."""
    movable = MovableSignal("x1", initial_value=-1.0)
    readable = ReadableSignal("objective")
    with patch.object(readable, "read", wraps=readable.read) as mock_read:
        RE(
            default_acquire(
                [{"x1": 0.0, "_id": 0}],
                [movable],
                [readable],
            )
        )
        assert mock_read.call_count == 1

    assert movable.read()["x1"]["value"] == 0.0


def test_default_acquire_merges_metadata(RE):
    """Test with additional run metadata."""
    movable = MovableSignal("x1", initial_value=-1.0)
    readable = ReadableSignal("objective")
    suggestions = [{"x1": 0.0, "_id": 0}]
    start_docs = []

    def callback(name, doc):
        if name == "start":
            start_docs.append(doc)

    RE.subscribe(callback)
    try:
        RE(
            default_acquire(
                suggestions,
                [movable],
                [readable],
                md={"sample": "test-sample"},
            )
        )
    finally:
        RE.unsubscribe(callback)

    assert len(start_docs) == 1
    assert start_docs[0]["sample"] == "test-sample"
    assert start_docs[0]["blop_suggestions"] == suggestions
    assert start_docs[0]["run_key"] == "default_acquire"


def test_default_acquire_records_acquisition_order(RE):
    """Record IDs in scan order rather than incoming suggestion order."""
    movable = MovableSignal("x1", initial_value=-1.0)
    readable = ReadableSignal("objective")
    suggestions = [
        {"x1": 10.0, "externally_controlled": 300.0, "_id": "far"},
        {"x1": 0.0, "externally_controlled": 310.0, "_id": "near"},
    ]
    start_docs = []

    def callback(name, doc):
        if name == "start":
            start_docs.append(doc)

    RE.subscribe(callback)
    try:
        # Caller metadata under "bluesky-adaptive" must be kept alongside the acquisition order.
        RE(default_acquire(suggestions, [movable], [readable], md={"bluesky-adaptive": {"optimization_uid": "abc"}}))
    finally:
        RE.unsubscribe(callback)

    assert len(start_docs) == 1
    assert start_docs[0]["blop_suggestions"] == [suggestions[1], suggestions[0]]
    assert start_docs[0]["blop_acquisition_order"] == ["near", "far"]
    assert start_docs[0]["bluesky-adaptive"] == {"optimization_uid": "abc", "acquisition_order": ["near", "far"]}


def test_default_acquire_multiple_movables_readables(RE):
    """Test with multiple movables, positions, and readables."""
    movable1 = MovableSignal("x1", initial_value=-1.0)
    movable2 = MovableSignal("x2", initial_value=-1.0)
    readable1 = ReadableSignal("objective1")
    readable2 = ReadableSignal("objective2")

    with (
        patch.object(movable1, "set", wraps=movable1.set) as mock_set1,
        patch.object(movable2, "set", wraps=movable2.set) as mock_set2,
        patch.object(readable1, "read", wraps=readable1.read) as mock_read1,
        patch.object(readable2, "read", wraps=readable2.read) as mock_read2,
    ):
        RE(
            default_acquire(
                [{"x1": 0.0, "x2": 0.0, "_id": 0}, {"x1": 0.1, "x2": 0.1, "_id": 1}],
                [movable1, movable2],
                [readable1, readable2],
            )
        )

        # Verify movables were set in correct order
        assert mock_set1.call_count == 2
        assert mock_set2.call_count == 2
        assert mock_set1.call_args_list[0][0][0] == 0.0  # First call
        assert mock_set2.call_args_list[0][0][0] == 0.0
        assert mock_set1.call_args_list[1][0][0] == 0.1  # Second call
        assert mock_set2.call_args_list[1][0][0] == 0.1

        # Verify reads happened twice
        assert mock_read1.call_count == 2
        assert mock_read2.call_count == 2

    # Verify final positions
    assert movable1.read()["x1"]["value"] == 0.1
    assert movable2.read()["x2"]["value"] == 0.1


def test_default_acquire_checkpoint_removal(RE):
    movable = MovableSignal("x1", initial_value=-1.0)
    readable = ReadableSignal("objective")
    commands = []

    RE.msg_hook = lambda msg: commands.append(msg.command)
    RE(default_acquire([{"x1": 0.0, "_id": 0}, {"x1": 0.1, "_id": 1}], [movable], [readable]))

    assert "checkpoint" not in commands


def test_acquire_baseline(RE):
    """Test acquiring a baseline reading from suggested parameterizations."""
    optimizer = MagicMock(spec=Optimizer)
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": "baseline"}])

    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=-1.0)],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    callback, documents = _collect_documents()
    RE(acquire_baseline(optimization_problem, parameterization={"x1": 0.0}, callbacks=[callback]))

    # No suggestions are made since this is a baseline reading
    assert optimizer.suggest.call_count == 0

    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": "baseline", "x1": 0.0}])
    assert evaluation_function.call_count == 1
    assert documents[0][1]["plan_name"] == "acquire_baseline"
    (event,) = _events_by_stream(documents)["primary"]
    assert {key: event["data"][key] for key in ("adaptive_suggestion_id", "adaptive_iteration", "x1", "objective")} == {
        "adaptive_suggestion_id": "baseline",
        "adaptive_iteration": -1,
        "x1": 0.0,
        "objective": 0.0,
    }


def test_acquire_baseline_from_current(RE):
    """Test acquiring a baseline reading from the current movable positions."""
    optimizer = MagicMock(spec=Optimizer)
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": "baseline"}])
    movable = MovableSignal("x1", initial_value=-1.0)

    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[movable],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    with (
        patch.object(movable, "set", wraps=movable.set) as mock_set,
        patch.object(movable, "read", wraps=movable.read) as mock_read,
    ):
        RE(acquire_baseline(optimization_problem))

        # Ensure the movable was read twice (once for the baseline, once during the acquisition)
        assert mock_read.call_count == 2
        # Ensure the movable was set once to the current value
        assert mock_set.call_count == 1
        assert mock_set.call_args_list[0][0][0] == -1.0

    # No suggestions are made since this is a baseline reading from the current movable positions
    assert optimizer.suggest.call_count == 0

    optimizer.ingest.assert_called_once_with([{"objective": 0.0, "_id": "baseline", "x1": -1.0}])
    assert evaluation_function.call_count == 1


def test_optimize_without_iteration_limit_stops_at_criterion(RE):
    """Run until the configured stopping criterion is met when no iteration limit is set."""

    class StoppingOptimizer(Optimizer, SupportsStoppingCriteria): ...

    optimizer = MagicMock(spec=StoppingOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    optimizer.should_stop.side_effect = [
        (False, None),
        (False, None),
        (True, "converged"),
    ]
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}]),
    )

    RE(optimize(optimization_problem, iterations=None))

    assert optimizer.suggest.call_count == 3
    assert optimizer.should_stop.call_count == 3


def test_optimize_without_iteration_limit_requires_stopping_criteria(RE):
    """Reject an unbounded optimization that has no stopping criterion."""
    optimizer = MagicMock(spec=Optimizer)
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(spec=EvaluationFunction),
    )

    with pytest.raises(ValueError, match="iterations=None requires an optimizer that implements SupportsStoppingCriteria"):
        RE(optimize(optimization_problem, iterations=None))

    optimizer.suggest.assert_not_called()


def test_optimize_max_number_of_iterations_before_stop(RE):
    """Tests that the optimization stops at a set number of iterations"""

    class StoppingOptimizer(Optimizer, SupportsStoppingCriteria): ...

    optimizer = MagicMock(spec=StoppingOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]

    # Set up the optimizer to stop after 2 iterations
    optimizer.should_stop.side_effect = [
        (False, None),
        (True, "converged"),
    ]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    RE(optimize(optimization_problem, iterations=5))

    assert optimizer.suggest.call_count == 2
    assert optimizer.should_stop.call_count == 2


def test_optimize_stop_condition_not_hit(RE):
    """Tests that optimization stops before stop condition is met"""

    class StoppingOptimizer(Optimizer, SupportsStoppingCriteria): ...

    optimizer = MagicMock(spec=StoppingOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]

    # Allow for 3 iterations
    optimizer.should_stop.side_effect = [(False, None), (False, None), (False, None)]
    evaluation_function = MagicMock(spec=EvaluationFunction, return_value=[{"objective": 0.0, "_id": 0}])
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    # We only are running for 2 iterations, so stop condition should not be met
    RE(optimize(optimization_problem, iterations=2))

    assert optimizer.suggest.call_count == 2
    assert optimizer.should_stop.call_count == 2


def test_optimize_stops_when_change_is_within_tolerance(RE):
    """Tests that the optimization stops when the change in objective value is within a specified tolerance."""

    class ToleranceStopOptimizer(Optimizer, SupportsStoppingCriteria):
        def __init__(self, tolerance: float):
            self.tolerance = tolerance
            self._last_value: float | None = None
            self._previous_value: float | None = None

        def suggest(self, num_points: int | None = None) -> list[dict]:
            return [{"x1": 0.0, "_id": 0}]

        def ingest(self, points: list[dict]) -> None:
            self._previous_value = self._last_value
            self._last_value = points[0]["objective"]

        def should_stop(self) -> tuple[bool, str | None]:
            if self._previous_value is None or self._last_value is None:
                return (False, None)

            if abs(self._last_value - self._previous_value) <= self.tolerance:
                return (True, "objective change within tolerance")

            return (False, None)

    # Stop optimization when the change is within 0.1
    optimizer = ToleranceStopOptimizer(tolerance=0.1)
    evaluation_function = MagicMock(
        spec=EvaluationFunction,
        side_effect=[
            [{"objective": 0.5, "_id": 0}],
            [{"objective": 0.55, "_id": 0}],
        ],
    )
    optimization_problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
    )

    callback, documents = _collect_documents()
    RE(optimize(optimization_problem, iterations=5, callbacks=[callback]))

    assert evaluation_function.call_count == 2
    assert len(_events_by_stream(documents)["primary"]) == 2


def test_optimize_emits_checkpoints_per_iteration(RE):
    optimization_problem = OptimizationProblem(
        MagicMock(spec=Optimizer),
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(spec=EvaluationFunction),
    )
    commands = []

    RE.msg_hook = lambda msg: commands.append(msg.command)
    RE(optimize(optimization_problem, iterations=5))

    boundaries = [command for command in commands if command in {"close_run", "checkpoint"}]
    assert boundaries == ["close_run", "checkpoint", "checkpoint"] * 5


@pytest.mark.parametrize(
    ("run_plan", "plan_name"),
    [
        (lambda problem, callback: optimize(problem, callbacks=[callback]), "optimize"),
        (lambda problem, callback: optimize_in_run(problem, callbacks=[callback]), "optimize_in_run"),
        (
            lambda problem, callback: sample_suggestions(problem, [{"x1": 1.0, "_id": 0}], callbacks=[callback]),
            "sample_suggestions",
        ),
        (lambda problem, callback: acquire_baseline(problem, {"x1": 1.0}, callbacks=[callback]), "acquire_baseline"),
    ],
    ids=["optimize", "optimize_in_run", "sample_suggestions", "acquire_baseline"],
)
def test_optimization_runs_record_the_problem_optimization_uid_and_entry_point(RE, run_plan, plan_name):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(
            side_effect=lambda uid, suggestions: [{"objective": 0.0, "_id": s["_id"]} for s in suggestions]
        ),
    )
    callback, documents = _collect_documents()

    RE(run_plan(problem, callback))

    start = next(doc for name, doc in documents if name == "start" and doc["plan_name"] == plan_name)
    assert start["bluesky-adaptive"]["optimization_uid"] == problem.optimization_uid
    assert start["bluesky-adaptive"]["entry_point"] == plan_name


@pytest.mark.parametrize(
    ("run_plan", "plan_name"),
    [
        (lambda problem, callback, md: optimize(problem, callbacks=[callback], metadata=md), "optimize"),
        (
            lambda problem, callback, md: optimize_in_run(problem, callbacks=[callback], metadata=md),
            "optimize_in_run",
        ),
        (
            lambda problem, callback, md: sample_suggestions(
                problem, [{"x1": 1.0, "_id": 0}], callbacks=[callback], metadata=md
            ),
            "sample_suggestions",
        ),
        (
            lambda problem, callback, md: acquire_baseline(problem, {"x1": 1.0}, callbacks=[callback], metadata=md),
            "acquire_baseline",
        ),
    ],
    ids=["optimize", "optimize_in_run", "sample_suggestions", "acquire_baseline"],
)
def test_optimization_runs_add_caller_metadata_to_start(RE, run_plan, plan_name):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(
            side_effect=lambda uid, suggestions: [{"objective": 0.0, "_id": s["_id"]} for s in suggestions]
        ),
    )
    callback, documents = _collect_documents()

    RE(run_plan(problem, callback, {"tiled_access_tags": ["proposal-1"], "plan_name": "user"}))

    start = next(doc for name, doc in documents if name == "start")
    assert start["tiled_access_tags"] == ["proposal-1"]
    assert start["plan_name"] == plan_name


@pytest.mark.parametrize(
    ("run_plan", "acquisitions"),
    [
        (lambda problem, kwargs: optimize(problem, iterations=2, acquisition_plan_kwargs=kwargs), 2),
        (lambda problem, kwargs: optimize_in_run(problem, iterations=2, acquisition_plan_kwargs=kwargs), 2),
        (
            lambda problem, kwargs: sample_suggestions(problem, [{"x1": 1.0, "_id": 0}], acquisition_plan_kwargs=kwargs),
            1,
        ),
        (lambda problem, kwargs: acquire_baseline(problem, {"x1": 1.0}, acquisition_plan_kwargs=kwargs), 1),
    ],
    ids=["optimize", "optimize_in_run", "sample_suggestions", "acquire_baseline"],
)
def test_acquisition_plan_kwargs_reach_every_acquisition_of_the_call(RE, run_plan, acquisitions):
    received = []

    @plan
    def acquisition_plan(suggestions, actuators, sensors=None, *, md=None, resolution=1e-3):
        received.append(resolution)
        yield from bps.null()
        return "uid"

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(
            side_effect=lambda uid, suggestions: [{"objective": 0.0, "_id": s["_id"]} for s in suggestions]
        ),
        acquisition_plan=acquisition_plan,
    )

    RE(run_plan(problem, {"resolution": 1e-5}))

    assert received == [1e-5] * acquisitions


@pytest.mark.parametrize(
    ("run_plan", "expected_calls"),
    [
        (optimize, ["suggest", "ingest"]),
        (optimize_in_run, ["suggest", "ingest"]),
        (partial(sample_suggestions, suggestions=[{"x1": 1.0, "_id": 0}]), ["ingest"]),
        (partial(acquire_baseline, parameterization={"x1": 1.0}), ["ingest"]),
    ],
    ids=["optimize", "optimize_in_run", "sample_suggestions", "acquire_baseline"],
)
def test_optimizer_suggest_and_ingest_run_off_the_plan_thread(RE, run_plan, expected_calls):
    plan_threads = []
    optimizer_calls = []

    @plan
    def acquisition_plan(suggestions, actuators, sensors=None, *, md=None):
        plan_threads.append(get_ident())
        yield from bps.null()
        return "uid"

    def suggest(n_points):
        optimizer_calls.append(("suggest", get_ident()))
        return [{"x1": 0.0, "_id": 0}]

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.side_effect = suggest
    optimizer.ingest.side_effect = lambda outcomes: optimizer_calls.append(("ingest", get_ident()))
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=lambda uid, suggestions: [{"objective": 0.0, "_id": s["_id"]} for s in suggestions],
        acquisition_plan=acquisition_plan,
    )

    RE(run_plan(problem))

    assert [name for name, _ in optimizer_calls] == expected_calls
    assert plan_threads and all(thread not in plan_threads for _, thread in optimizer_calls)


def test_optimization_runs_duplicate_released_metadata_at_top_level(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": 0}]),
    )
    callback, documents = _collect_documents()

    RE(optimize(problem, iterations=1, callbacks=[callback]))

    start = next(doc for name, doc in documents if name == "start" and doc["plan_name"] == "optimize")
    assert start["sensors"] == ["objective"]
    assert start["actuators"] == ["x1"]
    for key in ("evaluation_function", "acquisition_plan", "optimizer", "sensors", "actuators"):
        assert start["bluesky-adaptive"][key] == start[key]


class FaultAwareOptimizer(Optimizer, TrialFaultAware): ...


@pytest.mark.parametrize("run_plan", [optimize, optimize_in_run])
def test_failed_acquisition_stops_the_optimization_run(RE, run_plan):
    calls = 0

    @plan
    def acquisition_plan(suggestions, actuators, sensors, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("detector offline")
        yield from bps.null()
        return "acquisition-uid"

    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.side_effect = lambda _: [{"x1": 0.0, "_id": optimizer.suggest.call_count - 1}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(
            side_effect=lambda uid, suggestions: [{"objective": 0.0, "_id": suggestions[0]["_id"]}]
        ),
        acquisition_plan=acquisition_plan,
    )
    callback, documents = _collect_documents()

    with pytest.raises(RuntimeError, match="detector offline"):
        RE(run_plan(problem, iterations=3, callbacks=[callback]))

    stop = documents[-1][1]
    assert stop["exit_status"] == "fail"
    assert stop["reason"] == "Iteration 1 with suggestion IDs [1] failed: RuntimeError: detector offline"
    assert len(_events_by_stream(documents)["primary"]) == 1
    optimizer.ingest.assert_called_once()


def test_optimize_invalid_outcomes_mark_trials_failed(RE):
    suggestions = [{"x1": 0.0, "_id": 0}]
    optimizer = MagicMock(spec=FaultAwareOptimizer)
    optimizer.suggest.return_value = suggestions
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": 1}]),
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()

    with pytest.raises(ValueError, match="same IDs"):
        RE(optimize(problem, callbacks=[callback]))

    optimizer.register_failures.assert_called_once_with(suggestions)
    optimizer.ingest.assert_not_called()
    assert [name for name, _ in documents] == ["start", "stop"]


@pytest.mark.parametrize(
    "run_plan",
    [
        lambda problem, callbacks: optimize(problem, callbacks=callbacks),
        lambda problem, callbacks: optimize_in_run(problem, callbacks=callbacks),
        lambda problem, callbacks: sample_suggestions(problem, [{"x1": 0.0, "_id": 0}], callbacks=callbacks),
        lambda problem, callbacks: acquire_baseline(problem, {"x1": 0.0}, callbacks=callbacks),
    ],
    ids=["optimize", "optimize_in_run", "sample_suggestions", "acquire_baseline"],
)
def test_failing_callback_keeps_the_evaluated_step(RE, run_plan):
    optimizer = MagicMock(spec=FaultAwareOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=lambda uid, suggestions: [{"objective": 0.0, "_id": s["_id"]} for s in suggestions],
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()

    def failing(name, doc):
        if name == "event":
            raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        RE(run_plan(problem, [failing, callback]))

    optimizer.ingest.assert_called_once()
    optimizer.register_failures.assert_not_called()
    assert [name for name, _ in documents] == ["start", "descriptor", "event", "stop"]
    assert documents[-1][1]["exit_status"] == "fail"


def test_optimize_failure_is_raised_when_a_callback_also_fails_on_stop(RE):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(side_effect=RuntimeError("evaluation failed")),
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()

    def fails_on_stop(name, doc):
        if name == "stop":
            raise ConnectionError("notifier down")

    with pytest.raises(RuntimeError, match="evaluation failed"):
        RE(optimize(problem, callbacks=[fails_on_stop, callback]))

    assert [name for name, _ in documents] == ["start", "stop"]
    assert documents[-1][1]["exit_status"] == "fail"


@pytest.mark.parametrize("run_plan", [optimize, optimize_in_run])
def test_stopping_criterion_records_stopping_step(RE, run_plan):
    class StoppingOptimizer(Optimizer, SupportsStoppingCriteria): ...

    optimizer = MagicMock(spec=StoppingOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    optimizer.should_stop.side_effect = [(False, None), (True, "converged")]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": 0}]),
    )
    callback, documents = _collect_documents()

    RE(run_plan(problem, iterations=5, callbacks=[callback]))

    stop = documents[-1][1]
    assert stop["exit_status"] == "success"
    assert stop["reason"] == "Stopping criterion met at iteration 1: converged"
    assert len(_events_by_stream(documents)["primary"]) == 2


@pytest.mark.parametrize(
    ("exception", "exit_status", "reason"),
    [
        (RequestStop(), "success", "Stop requested"),
        (RequestAbort(), "abort", "Aborted: RequestAbort"),
        # PlanHalt is a GeneratorExit subclass: `yield from` closes the delegated plan, so optimize sees GeneratorExit.
        (PlanHalt(), "abort", "Aborted: GeneratorExit"),
    ],
    ids=["stop", "abort", "halt"],
)
def test_optimize_interrupts_stop_the_optimization_run(exception, exit_status, reason):
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": 0}]),
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()
    generator = iter(optimize(problem, iterations=2, callbacks=[callback]))

    next(generator)
    with pytest.raises(type(exception)):
        generator.throw(exception)

    stop = documents[-1][1]
    assert (stop["exit_status"], stop["reason"]) == (exit_status, reason)
    optimizer.ingest.assert_not_called()


class _PausingCall:
    """Side effect that pauses the RunEngine, then returns once released."""

    def __init__(self, RE, return_value=None):
        self.RE = RE
        self.return_value = return_value
        self.release = Event()
        self.returned = Event()

    def __call__(self, *args):
        self.RE.request_pause(defer=False)
        assert self.release.wait(5), "the call was not released"
        self.returned.set()
        return self.return_value


def _interrupt_during(RE, call, plan, interrupt):
    """Run ``plan`` until ``call`` pauses it, interrupt it, and return whether ``call`` returned before that did."""
    try:
        with pytest.raises(RunEngineInterrupted):
            RE(plan)
        # Release the call once the RunEngine handles a wait_for message: the plan waiting for it again.
        RE.msg_hook = lambda msg: call.release.set() if msg.command == "wait_for" else None
        getattr(RE, interrupt)()
        return call.returned.is_set()
    finally:
        call.release.set()


class PointsReportingOptimizer(FaultAwareOptimizer, ReportsPoints): ...


_INTERRUPTS = pytest.mark.parametrize(
    ("interrupt", "exit_status", "reason"),
    [("stop", "success", "Stop requested"), ("abort", "abort", "Aborted: RequestAbort")],
    ids=["stop", "abort"],
)


@pytest.mark.parametrize("reports_points", [False, True], ids=["record", "record_points"])
@_INTERRUPTS
@pytest.mark.parametrize(
    "run_plan",
    [
        lambda problem, callbacks: optimize(problem, iterations=2, callbacks=callbacks),
        lambda problem, callbacks: optimize_in_run(problem, iterations=2, callbacks=callbacks),
        lambda problem, callbacks: sample_suggestions(problem, [{"x1": 0.0, "_id": 0}], callbacks=callbacks),
        lambda problem, callbacks: acquire_baseline(problem, {"x1": 0.0, "_id": 0}, callbacks=callbacks),
    ],
    ids=["optimize", "optimize_in_run", "sample_suggestions", "acquire_baseline"],
)
def test_interrupted_ingest_records_the_ingested_step(RE, run_plan, interrupt, exit_status, reason, reports_points):
    optimizer = MagicMock(spec=PointsReportingOptimizer if reports_points else FaultAwareOptimizer)
    optimizer.suggest.return_value = [{"x1": 0.0, "_id": 0}]
    if reports_points:
        optimizer.describe_points.return_value = tuple(
            {name: {"source": "test", "dtype": "number", "shape": []}} for name in ("x1", "reported")
        )
        optimizer.report_points.side_effect = lambda suggestions, outcomes: [
            (s["_id"], {"x1": s["x1"]}, {"reported": 2.0}) for s in suggestions
        ]
    ingest = _PausingCall(RE)
    optimizer.ingest.side_effect = ingest
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=lambda uid, suggestions: [{"objective": 1.0, "_id": s["_id"]} for s in suggestions],
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()

    assert _interrupt_during(RE, ingest, run_plan(problem, [callback]), interrupt)

    optimizer.ingest.assert_called_once()
    optimizer.register_failures.assert_not_called()
    assert [name for name, _ in documents] == ["start", "descriptor", "event", "stop"]
    data = _events_by_stream(documents)["primary"][0]["data"]
    assert data["adaptive_suggestion_id"] == "0"
    assert data["reported" if reports_points else "objective"] == (2.0 if reports_points else 1.0)
    assert (documents[-1][1]["exit_status"], documents[-1][1]["reason"]) == (exit_status, reason)


@_INTERRUPTS
@pytest.mark.parametrize("run_plan", [optimize, optimize_in_run])
def test_interrupted_suggest_fails_the_suggested_trials(RE, run_plan, interrupt, exit_status, reason):
    suggestions = [{"x1": 0.0, "_id": 0}]
    optimizer = MagicMock(spec=FaultAwareOptimizer)
    suggest = _PausingCall(RE, suggestions)
    optimizer.suggest.side_effect = suggest
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(),
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()

    assert _interrupt_during(RE, suggest, run_plan(problem, iterations=2, callbacks=[callback]), interrupt)

    optimizer.register_failures.assert_called_once_with(suggestions)
    optimizer.ingest.assert_not_called()
    assert [name for name, _ in documents] == ["start", "stop"]
    assert (documents[-1][1]["exit_status"], documents[-1][1]["reason"]) == (exit_status, reason)


def test_sample_suggestions_fails_registered_trials_when_its_run_cannot_start(RE):
    class RegisteringOptimizer(FaultAwareOptimizer, CanRegisterSuggestions): ...

    registered = [{"x1": 0.0, "_id": "t0"}]
    optimizer = MagicMock(spec=RegisteringOptimizer)
    optimizer.register_suggestions.return_value = registered
    evaluation_function = MagicMock()
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=evaluation_function,
        acquisition_plan=_test_acquisition_plan,
    )

    def fails_on_start(name, doc):
        if name == "start":
            raise ConnectionError("Tiled is down")

    with pytest.raises(ConnectionError, match="Tiled is down"):
        RE(sample_suggestions(problem, [{"x1": 0.0}], callbacks=[fails_on_start]))

    optimizer.register_failures.assert_called_once_with(registered)
    evaluation_function.assert_not_called()
    optimizer.ingest.assert_not_called()


@pytest.mark.parametrize("stopping", [False, True], ids=["iterations", "stopping_criterion"])
@pytest.mark.parametrize("run_plan", [optimize, optimize_in_run])
def test_callback_failing_on_the_optimization_stop_keeps_acquisitions_successful(RE, run_plan, stopping):
    class StoppingOptimizer(Optimizer, SupportsStoppingCriteria): ...

    optimizer = MagicMock(spec=StoppingOptimizer if stopping else Optimizer)
    optimizer.suggest.side_effect = lambda n_points: [{"x1": 0.0, "_id": optimizer.suggest.call_count}]
    if stopping:
        optimizer.should_stop.side_effect = [(False, None), (True, "converged")]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=lambda uid, suggestions: [{"objective": 0.0, "_id": s["_id"]} for s in suggestions],
    )
    callback, documents = _collect_documents()
    run_engine_callback, run_engine_documents = _collect_documents()
    RE.subscribe(run_engine_callback)

    def fails_on_stop(name, doc):
        if name == "stop":
            raise ConnectionError("notifier down")

    with pytest.raises(ConnectionError, match="notifier down"):
        RE(run_plan(problem, iterations=5 if stopping else 2, callbacks=[fails_on_stop, callback]))

    assert len(_events_by_stream(documents)["primary"]) == 2
    assert documents[-1][1]["exit_status"] == "success"
    run_engine_stops = [doc["exit_status"] for name, doc in run_engine_documents if name == "stop"]
    assert run_engine_stops and set(run_engine_stops) == {"success"}


def test_sample_suggestions_records_points(RE):
    optimizer = MagicMock(spec=Optimizer)
    suggestions = [{"x1": 0.0, "_id": 0}, {"x1": 1.0, "_id": 1}]
    outcomes = [{"objective": 0.0, "_id": 0}, {"objective": 1.0, "_id": 1}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=outcomes),
        acquisition_plan=_test_acquisition_plan,
    )
    callback, documents = _collect_documents()

    RE(sample_suggestions(problem, suggestions, callbacks=[callback]))

    assert [name for name, _ in documents] == ["start", "descriptor", "event", "event", "stop"]
    assert documents[0][1]["plan_name"] == "sample_suggestions"
    assert [event["data"]["adaptive_iteration"] for event in _events_by_stream(documents)["primary"]] == [-1, -1]
    optimizer.ingest.assert_called_once_with(outcomes)


def test_sample_suggestions_failure_registers_failures(RE):
    suggestions = [{"x1": 0.0, "_id": 0}]
    optimizer = MagicMock(spec=FaultAwareOptimizer)
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(side_effect=RuntimeError("evaluation failed")),
        acquisition_plan=_test_acquisition_plan,
    )

    with pytest.raises(RuntimeError, match="evaluation failed"):
        RE(sample_suggestions(problem, suggestions))

    optimizer.register_failures.assert_called_once_with(suggestions)
    optimizer.ingest.assert_not_called()


@pytest.mark.parametrize(
    ("suggestions", "outcomes", "message"),
    [
        ([{"x1": 0.0, "_id": 0}, {"x1": 1.0, "_id": 0}], [{"objective": 0.0, "_id": 0}], "unique '_id'"),
        ([{"x1": 0.0, "_id": 0}], [{"objective": 0.0, "_id": 1}], "same IDs"),
    ],
    ids=["duplicate-suggestion-ids", "mismatched-outcome-ids"],
)
def test_sample_suggestions_validates_suggestions_and_outcomes(RE, suggestions, outcomes, message):
    optimizer = MagicMock(spec=Optimizer)
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=outcomes),
        acquisition_plan=_test_acquisition_plan,
    )

    with pytest.raises(ValueError, match=message):
        RE(sample_suggestions(problem, suggestions))

    optimizer.ingest.assert_not_called()


def test_acquire_baseline_rejects_mismatched_outcomes(RE):
    optimizer = MagicMock(spec=Optimizer)
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(return_value=[{"objective": 0.0, "_id": "other"}]),
    )

    with pytest.raises(ValueError, match="same IDs"):
        RE(acquire_baseline(problem, {"x1": 0.0}))

    optimizer.ingest.assert_not_called()


def test_acquire_baseline_failure_does_not_register_failures(RE):
    optimizer = MagicMock(spec=FaultAwareOptimizer)
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1")],
        sensors=[ReadableSignal("objective")],
        evaluation_function=MagicMock(side_effect=RuntimeError("evaluation failed")),
    )
    callback, documents = _collect_documents()

    with pytest.raises(RuntimeError, match="evaluation failed"):
        RE(acquire_baseline(problem, {"x1": 0.0}, callbacks=[callback]))

    optimizer.register_failures.assert_not_called()
    assert [name for name, _ in documents] == ["start", "stop"]
    assert documents[-1][1]["exit_status"] == "fail"
