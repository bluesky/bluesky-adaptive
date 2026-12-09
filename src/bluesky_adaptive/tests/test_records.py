import logging
from unittest.mock import MagicMock

import numpy as np
import pytest
from bluesky.utils import RequestAbort, RequestStop

from bluesky_adaptive._records import (
    ACQUISITION_UID_FIELD,
    ITERATION_FIELD,
    SUGGESTION_ID_FIELD,
    RunRecorder,
    StoredStep,
    ingest_and_get_points,
)
from bluesky_adaptive.protocols import Optimizer

_PLAIN_OPTIMIZER = MagicMock(spec=Optimizer)
_NOTHING_STORED = StoredStep(None, ())


def _collector():
    documents: list[tuple[str, dict]] = []

    def callback(name, doc):
        documents.append((name, dict(doc)))

    return callback, documents


def _first(documents, name):
    return next(doc for doc_name, doc in documents if doc_name == name)


def test_run_recorder_records_one_event_per_suggestion():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={"plan_name": "test"}, optimizer=_PLAIN_OPTIMIZER)

    recorder.record(
        0,
        "acquisition-uid",
        [{"_id": 1, "x": 0.5}, {"_id": 2, "x": 0.7}],
        [{"_id": 2, "y": 2.0}, {"_id": 1, "y": 1.0}],
        _NOTHING_STORED,
    )
    recorder.stop()

    assert [name for name, _ in documents] == ["start", "descriptor", "event", "event", "stop"]
    assert _first(documents, "start")["plan_name"] == "test"
    descriptor = _first(documents, "descriptor")
    assert descriptor["name"] == "primary"
    assert descriptor["object_keys"] == {"parameters": ["x"], "outcomes": ["y"]}
    assert descriptor["data_keys"][SUGGESTION_ID_FIELD]["dtype"] == "string"
    assert [doc["data"] for name, doc in documents if name == "event"] == [
        {SUGGESTION_ID_FIELD: "1", ITERATION_FIELD: 0, ACQUISITION_UID_FIELD: "acquisition-uid", "x": 0.5, "y": 1.0},
        {SUGGESTION_ID_FIELD: "2", ITERATION_FIELD: 0, ACQUISITION_UID_FIELD: "acquisition-uid", "x": 0.7, "y": 2.0},
    ]
    stop = _first(documents, "stop")
    assert (stop["exit_status"], stop["num_events"]) == ("success", {"primary": 2})


class _StoringOptimizer:
    """Stores each point's outcomes and a parameter derived from its "_id", and describes the outcomes it has seen."""

    def __init__(self):
        self.ingested: list[list[dict]] = []
        self.describe_calls = 0

    def suggest(self, num_points=None):
        return []

    def get_best_points(self):
        return []

    def ingest(self, points):
        self.ingested.append([dict(point) for point in points])

    def describe_points(self):
        self.describe_calls += 1
        seen = sorted({key for batch in self.ingested for point in batch for key in point if key != "_id"})
        limits = {"control": {"low": 0.0, "high": 10.0}}
        return {name: {"source": "test", "dtype": "number", "shape": [], "limits": limits} for name in ("x", *seen, "y_sem")}

    def get_points(self, ids):
        stored = {point["_id"]: point for batch in self.ingested for point in batch}
        return [
            (point_id, {"x": point_id / 10}, {**{k: v for k, v in stored[point_id].items() if k != "_id"}, "y_sem": 0.1})
            for point_id in ids
        ]

    def describe_configuration(self):
        return {"objective": {"source": "test", "dtype": "string", "shape": []}}

    def read_configuration(self):
        return {"objective": {"value": "-y", "timestamp": 5.0}}


def test_run_recorder_records_what_an_optimizer_stores_as_described_after_the_first_step():
    optimizer = _StoringOptimizer()
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={}, optimizer=optimizer)
    outcomes = [{"_id": 2, "y": 4.0, "z": 0.5}, {"_id": 1, "y": 1.0, "z": 0.25}]

    stored = ingest_and_get_points(optimizer, outcomes, describe=recorder.needs_description)
    recorder.record(0, "acquisition-uid", [{"_id": 1, "x": 0.5}, {"_id": 2, "x": 0.7}], outcomes, stored)

    assert optimizer.ingested == [outcomes]
    descriptor = _first(documents, "descriptor")
    assert {key: descriptor["data_keys"][key] for key in ("x", "y", "z", "y_sem")} == stored.description
    assert descriptor["object_keys"] == {"parameters": ["x"], "outcomes": ["y", "z", "y_sem"]}
    assert descriptor["configuration"] == {
        "optimizer": {
            "data": {"objective": "-y"},
            "timestamps": {"objective": 5.0},
            "data_keys": optimizer.describe_configuration(),
        }
    }
    assert [{key: doc["data"][key] for key in ("x", "y", "z")} for name, doc in documents if name == "event"] == [
        {"x": 0.1, "y": 1.0, "z": 0.25},
        {"x": 0.2, "y": 4.0, "z": 0.5},
    ]


def test_run_recorder_describes_once_and_warns_once_about_fields_first_stored_after_the_first_step(caplog):
    optimizer = _StoringOptimizer()
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={}, optimizer=optimizer)
    steps = [{"_id": 1, "y": 1.0}, {"_id": 2, "y": 2.0, "w": 3.0}, {"_id": 3, "y": 3.0, "w": 4.0}]

    with caplog.at_level(logging.WARNING, logger="bluesky_adaptive._records"):
        for iteration, outcome in enumerate(steps):
            stored = ingest_and_get_points(optimizer, [outcome], describe=recorder.needs_description)
            recorder.record(iteration, "acquisition-uid", [{"_id": outcome["_id"], "x": 0.5}], [outcome], stored)

    assert optimizer.describe_calls == 1
    undescribed_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "'w'" in r.getMessage()]
    assert len(undescribed_warnings) == 1
    assert [doc["data"]["y"] for name, doc in documents if name == "event"] == [1.0, 2.0, 3.0]
    assert all("w" not in doc["data"] for name, doc in documents if name == "event")


def test_run_recorder_rejects_a_described_field_with_the_reserved_prefix_before_sending_the_step():
    optimizer = _StoringOptimizer()
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={}, optimizer=optimizer)
    outcomes = [{"_id": 1, "adaptive_y": 1.0}]
    stored = ingest_and_get_points(optimizer, outcomes, describe=recorder.needs_description)

    with pytest.raises(ValueError, match="adaptive_"):
        recorder.record(0, "acquisition-uid", [{"_id": 1, "x": 0.5}], outcomes, stored)

    assert [name for name, _ in documents] == ["start"]


def test_run_recorder_empty_step_sends_nothing():
    callback, documents = _collector()
    RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER).record(
        0, "acquisition-uid", [], [], _NOTHING_STORED
    )

    assert [name for name, _ in documents] == ["start"]


@pytest.mark.parametrize(
    ("acquisition_uid", "recorded"),
    [("run-uid", "run-uid"), (("near", "far"), "('near', 'far')"), (7, "7"), (None, "None")],
    ids=["string", "tuple", "int", "none"],
)
def test_run_recorder_records_acquisition_uid_as_string(acquisition_uid, recorded):
    callback, documents = _collector()
    RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER).record(
        0, acquisition_uid, [{"_id": 1, "x": 0.5}], [{"_id": 1, "y": 1.0}], _NOTHING_STORED
    )

    assert _first(documents, "event")["data"][ACQUISITION_UID_FIELD] == recorded


@pytest.mark.parametrize(
    ("value", "recorded", "dtype", "shape"),
    [
        (np.array([1.5]), 1.5, "number", []),
        ([2.5], 2.5, "number", []),
        (np.float64(0.5), 0.5, "number", []),
        (np.array([1.0, 2.0]), [1.0, 2.0], "array", [2]),
    ],
    ids=["one-element-array", "one-element-list", "numpy-scalar", "array"],
)
def test_run_recorder_records_plain_values(value, recorded, dtype, shape):
    callback, documents = _collector()
    RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER).record(
        0, "acquisition-uid", [{"_id": 1, "x": 0.5}], [{"_id": 1, "y": value}], _NOTHING_STORED
    )

    data_key = _first(documents, "descriptor")["data_keys"]["y"]
    assert _first(documents, "event")["data"]["y"] == recorded
    assert (data_key["dtype"], data_key["shape"]) == (dtype, shape)


@pytest.mark.parametrize(
    ("suggestions", "outcomes"),
    [
        ([{"_id": 1, "adaptive_x": 0.5}], [{"_id": 1, "y": 1.0}]),
        ([{"_id": 1, "x": 0.5}], [{"_id": 1, "adaptive_y": 1.0}]),
        ([{"_id": 1, "x": 0.5}], [{"_id": 1, "x": 1.0}]),
    ],
    ids=["reserved-parameter", "reserved-outcome", "shared-name"],
)
def test_run_recorder_rejects_reserved_or_shared_field_names(suggestions, outcomes):
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER)

    with pytest.raises(ValueError):
        recorder.record(0, "acquisition-uid", suggestions, outcomes, _NOTHING_STORED)

    assert [name for name, _ in documents] == ["start"]


@pytest.mark.parametrize("recorded_before", [False, True], ids=["first-step", "later-step"])
def test_run_recorder_step_with_different_fields_sends_nothing(recorded_before):
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER)
    if recorded_before:
        recorder.record(0, "acquisition-0", [{"_id": 1, "x": 0.5}], [{"_id": 1, "y": 1.0}], _NOTHING_STORED)
    sent = len(documents)

    with pytest.raises(ValueError, match="must have the fields"):
        recorder.record(
            1,
            "acquisition-1",
            [{"_id": 2, "x": 0.6}, {"_id": 3, "x": 0.7, "z": 0.8}],
            [{"_id": 2, "y": 2.0}, {"_id": 3, "y": 3.0}],
            _NOTHING_STORED,
        )
    recorder.stop("fail")

    assert len(documents) == sent + 1
    assert _first(documents, "stop")["num_events"] == ({"primary": 1} if recorded_before else {})


def test_run_recorder_failing_start_callback_stops_the_run_for_earlier_callbacks():
    first, first_documents = _collector()
    later, later_documents = _collector()

    def failing(name, doc):
        raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        RunRecorder(callbacks=[first, failing, later], metadata={}, optimizer=_PLAIN_OPTIMIZER)

    assert [name for name, _ in first_documents] == ["start", "stop"]
    assert _first(first_documents, "stop")["exit_status"] == "fail"
    assert later_documents == []


def test_run_recorder_start_failure_is_raised_when_an_earlier_callback_fails_on_stop():
    def fails_on_stop(name, doc):
        if name == "stop":
            raise ConnectionError("stop failed")

    def fails_on_start(name, doc):
        raise RuntimeError("start failed")

    with pytest.raises(RuntimeError, match="start failed"):
        RunRecorder(callbacks=[fails_on_stop, fails_on_start], metadata={}, optimizer=_PLAIN_OPTIMIZER)


def test_run_recorder_sends_every_document_to_every_callback_when_one_raises():
    later, documents = _collector()

    def failing(name, doc):
        if name != "start":
            raise RuntimeError(f"callback failed on {name}")

    recorder = RunRecorder(callbacks=[failing, later], metadata={}, optimizer=_PLAIN_OPTIMIZER)
    with pytest.raises(RuntimeError, match="failed on descriptor"):
        recorder.record(
            0,
            "acquisition-uid",
            [{"_id": 1, "x": 0.5}, {"_id": 2, "x": 0.7}],
            [{"_id": 1, "y": 1.0}, {"_id": 2, "y": 2.0}],
            _NOTHING_STORED,
        )
    with pytest.raises(RuntimeError, match="failed on stop"):
        recorder.stop()

    assert [name for name, _ in documents] == ["start", "descriptor", "event", "event", "stop"]


def test_run_recorder_sends_one_stop():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER)

    recorder.stop("abort", "first")
    recorder.stop()

    assert [name for name, _ in documents] == ["start", "stop"]
    assert _first(documents, "stop")["reason"] == "first"


@pytest.mark.parametrize(
    ("error", "exit_status", "reason"),
    [
        (RequestStop(), "success", "Stop requested"),
        (RequestAbort(), "abort", "Aborted: RequestAbort"),
        (GeneratorExit(), "abort", "Aborted: GeneratorExit"),
        (
            RuntimeError("detector offline"),
            "fail",
            "Iteration 3 with suggestion IDs [1, 2] failed: RuntimeError: detector offline",
        ),
    ],
    ids=["stop", "abort", "halt", "failure"],
)
def test_run_recorder_stop_for_maps_the_exception_to_the_exit_status(error, exit_status, reason):
    callback, documents = _collector()

    RunRecorder(callbacks=[callback], metadata={}, optimizer=_PLAIN_OPTIMIZER).stop_for(error, 3, [{"_id": 1}, {"_id": 2}])

    stop = _first(documents, "stop")
    assert (stop["exit_status"], stop["reason"]) == (exit_status, reason)
