from unittest.mock import MagicMock

import numpy as np
import pytest
from bluesky import SupplementalData
from bluesky.plan_stubs import one_nd_step, pause
from bluesky.plans import count
from bluesky.run_engine import RunEngine
from bluesky.utils import RunEngineInterrupted

from bluesky_adaptive.evaluation import per_suggestion
from bluesky_adaptive.evaluation.documents import RunEventBuffer
from bluesky_adaptive.plans import default_acquire, optimize
from bluesky_adaptive.protocols import OptimizationProblem, Optimizer

from ..conftest import MovableSignal, ReadableSignal, per_step_reading_at_each


@pytest.fixture()
def RE():
    return RunEngine({})


def test_per_suggestion_scores_each_suggestion_from_its_primary_event(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)
    # Baseline readings add a second stream to every run, interleaved with the primary events.
    RE.preprocessors.append(SupplementalData(baseline=[ReadableSignal("temperature")]))
    optimizer = MagicMock(spec=Optimizer)
    optimizer.suggest.return_value = [{"x1": 5.0, "_id": "far"}, {"x1": 0.5, "_id": "near"}]
    problem = OptimizationProblem(
        optimizer=optimizer,
        actuators=[MovableSignal("x1", initial_value=0.0)],
        sensors=[ReadableSignal("det")],
        evaluation_function=per_suggestion(lambda data: {"objective": 10 * data["x1"]}, buffer.pop),
    )

    RE(optimize(problem, iterations=2, n_points=2))

    # Routing acquires "near" first from x1=0.0, then "far" first from x1=5.0.
    assert [call.args[0] for call in optimizer.ingest.call_args_list] == [
        [{"objective": 5.0, "_id": "near"}, {"objective": 50.0, "_id": "far"}],
        [{"objective": 50.0, "_id": "far"}, {"objective": 5.0, "_id": "near"}],
    ]


def test_run_event_buffer_pop_consumes_the_run(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)
    (uid,) = RE(default_acquire([{"x1": 1.0, "_id": 0}], [MovableSignal("x1")], [ReadableSignal("det")]))

    assert buffer.pop(uid) == {0: {"x1": 1.0, "det": 0.0}}
    with pytest.raises(KeyError):
        buffer.pop(uid)


def test_run_event_buffer_rejects_more_than_one_event_per_suggestion(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)

    def read_twice(detectors, step, pos_cache):
        yield from one_nd_step(detectors, step, pos_cache)
        yield from one_nd_step(detectors, step, pos_cache)

    (uid,) = RE(
        default_acquire([{"x1": 1.0, "_id": 0}], [MovableSignal("x1")], [ReadableSignal("det")], per_step=read_twice)
    )

    with pytest.raises(ValueError, match="recorded 2 'primary' events, but expected 1"):
        buffer.pop(uid)


@pytest.mark.parametrize("energies", [[10.0], [10.0, 20.0]], ids=["one-event", "two-events"])
def test_run_event_buffer_stacks_the_events_of_each_suggestion(RE, energies):
    buffer = RunEventBuffer(events_per_suggestion=len(energies))
    RE.subscribe(buffer)
    per_step = per_step_reading_at_each(MovableSignal("energy"), energies)
    suggestions = [{"x1": 5.0, "_id": "far"}, {"x1": 0.5, "_id": "near"}]
    (uid,) = RE(default_acquire(suggestions, [MovableSignal("x1")], [ReadableSignal("det")], per_step=per_step))

    data = buffer.pop(uid)

    # Routing acquires "near" first from x1=0.0; each of its events reads x1 at one of the energies.
    assert list(data) == ["near", "far"]
    n = len(energies)
    for suggestion_id, x1 in [("near", 0.5), ("far", 5.0)]:
        events = data[suggestion_id]
        assert {key: value.shape for key, value in events.items()} == {"x1": (n,), "det": (n,), "energy": (n,)}
        np.testing.assert_equal(events, {"x1": [x1] * n, "det": [0.0] * n, "energy": energies})


def test_run_event_buffer_rejects_an_event_count_that_does_not_match_events_per_suggestion(RE):
    buffer = RunEventBuffer(events_per_suggestion=3)
    RE.subscribe(buffer)
    per_step = per_step_reading_at_each(MovableSignal("energy"), [10.0, 20.0])
    suggestions = [{"x1": 1.0, "_id": 0}, {"x1": 2.0, "_id": 1}]
    (uid,) = RE(default_acquire(suggestions, [MovableSignal("x1")], [ReadableSignal("det")], per_step=per_step))

    with pytest.raises(ValueError, match="recorded 4 'primary' events, but expected 6"):
        buffer.pop(uid)


@pytest.mark.parametrize(("events_per_suggestion", "error"), [(0, ValueError), (True, TypeError), (2.0, TypeError)])
def test_run_event_buffer_rejects_invalid_events_per_suggestion(events_per_suggestion, error):
    with pytest.raises(error, match="events_per_suggestion"):
        RunEventBuffer(events_per_suggestion=events_per_suggestion)


def test_run_event_buffer_pop_drops_runs_that_started_earlier(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)
    x1, det = MovableSignal("x1"), ReadableSignal("det")
    (first,) = RE(default_acquire([{"x1": 1.0, "_id": "a"}], [x1], [det]))
    (second,) = RE(default_acquire([{"x1": 2.0, "_id": "b"}], [x1], [det]))

    assert buffer.pop(second) == {"b": {"x1": 2.0, "det": 0.0}}
    with pytest.raises(KeyError):
        buffer.pop(first)


def test_run_event_buffer_ignores_runs_without_an_acquisition_order(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)
    # Plans other than default_acquire, e.g. bluesky.plans.count, do not record the acquisition order.
    (uid,) = RE(count([ReadableSignal("det")]))

    with pytest.raises(KeyError):
        buffer.pop(uid)


def test_run_event_buffer_rejects_a_run_that_failed_partway(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)
    uids = []
    RE.subscribe(lambda name, doc: uids.append(doc["uid"]), "start")
    steps = []

    def fail_after_first_event(detectors, step, pos_cache):
        if steps:
            raise OSError("detector timed out")
        steps.append(step)
        yield from one_nd_step(detectors, step, pos_cache)

    suggestions = [{"x1": 1.0, "_id": 0}, {"x1": 2.0, "_id": 1}]
    with pytest.raises(OSError):
        RE(default_acquire(suggestions, [MovableSignal("x1")], [ReadableSignal("det")], per_step=fail_after_first_event))

    with pytest.raises(RuntimeError, match="'fail'"):
        buffer.pop(uids[0])


def test_run_event_buffer_rejects_an_aborted_run(RE):
    buffer = RunEventBuffer()
    RE.subscribe(buffer)
    uids = []
    RE.subscribe(lambda name, doc: uids.append(doc["uid"]), "start")

    def pause_after_reading(detectors, step, pos_cache):
        yield from one_nd_step(detectors, step, pos_cache)
        yield from pause()

    # The run records an event for its only suggestion before it is paused and aborted, so the counts match.
    with pytest.raises(RunEngineInterrupted):
        RE(
            default_acquire(
                [{"x1": 1.0, "_id": 0}], [MovableSignal("x1")], [ReadableSignal("det")], per_step=pause_after_reading
            )
        )
    RE.abort("operator stopped the run")

    with pytest.raises(RuntimeError, match="'abort'"):
        buffer.pop(uids[0])
