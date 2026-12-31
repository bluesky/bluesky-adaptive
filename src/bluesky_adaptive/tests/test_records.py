import logging

import numpy as np
import pytest
from bluesky.utils import RequestAbort, RequestStop

from bluesky_adaptive._records import ACQUISITION_UID_FIELD, ITERATION_FIELD, SUGGESTION_ID_FIELD, RunRecorder


def _collector():
    documents: list[tuple[str, dict]] = []

    def callback(name, doc):
        documents.append((name, dict(doc)))

    return callback, documents


def _first(documents, name):
    return next(doc for doc_name, doc in documents if doc_name == name)


def test_run_recorder_records_one_event_per_suggestion():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={"plan_name": "test"})

    recorder.record(
        0,
        "acquisition-uid",
        [{"_id": 1, "x": 0.5}, {"_id": 2, "x": 0.7}],
        [{"_id": 2, "y": 2.0}, {"_id": 1, "y": 1.0}],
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


def _number_key() -> dict:
    return {"source": "test", "dtype": "number", "shape": [], "limits": {}}


_PARAMETER_KEYS = {"x": _number_key()}
_OUTCOME_KEYS = {name: _number_key() for name in ("y", "y_sem")}
_DATA_KEYS = (_PARAMETER_KEYS, _OUTCOME_KEYS)


def test_run_recorder_records_points_with_the_set_data_keys():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    recorder.data_keys = _DATA_KEYS

    recorder.record_points(
        0, "acquisition-uid", [(1, {"x": 0.1}, {"y": 1.0, "y_sem": 0.1}), (2, {"x": 0.2}, {"y": 4.0, "y_sem": 0.2})]
    )

    descriptor = _first(documents, "descriptor")
    assert {key: descriptor["data_keys"][key] for key in ("x", "y", "y_sem")} == {**_PARAMETER_KEYS, **_OUTCOME_KEYS}
    assert descriptor["object_keys"] == {"parameters": ["x"], "outcomes": ["y", "y_sem"]}
    assert [doc["data"] for name, doc in documents if name == "event"] == [
        {
            SUGGESTION_ID_FIELD: "1",
            ITERATION_FIELD: 0,
            ACQUISITION_UID_FIELD: "acquisition-uid",
            "x": 0.1,
            "y": 1.0,
            "y_sem": 0.1,
        },
        {
            SUGGESTION_ID_FIELD: "2",
            ITERATION_FIELD: 0,
            ACQUISITION_UID_FIELD: "acquisition-uid",
            "x": 0.2,
            "y": 4.0,
            "y_sem": 0.2,
        },
    ]


def test_run_recorder_warns_once_about_stored_fields_not_in_its_data_keys(caplog):
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    recorder.data_keys = _DATA_KEYS

    with caplog.at_level(logging.WARNING, logger="bluesky_adaptive._records"):
        for point_id in (1, 2):
            recorder.record_points(point_id, "acquisition-uid", [(point_id, {"x": 0.1}, {"y": 1.0, "y_sem": 0.1, "w": 3.0})])

    undescribed_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "'w'" in r.getMessage()]
    assert len(undescribed_warnings) == 1
    assert all("w" not in doc["data"] for name, doc in documents if name == "event")


@pytest.mark.parametrize("earlier_steps", [0, 1], ids=["first-step", "later-step"])
def test_run_recorder_rejects_a_step_with_a_point_missing_a_described_field_before_sending_it(earlier_steps):
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    recorder.data_keys = _DATA_KEYS
    for point_id in range(earlier_steps):
        recorder.record_points(0, "acquisition-uid", [(point_id, {"x": 0.1}, {"y": 1.0, "y_sem": 0.1})])
    sent = list(documents)

    with pytest.raises(ValueError, match=r"Point 'missing' .*\['x', 'y_sem'\]"):
        recorder.record_points(
            1, "acquisition-uid", [("complete", {"x": 0.2}, {"y": 4.0, "y_sem": 0.2}), ("missing", {}, {"y": 9.0})]
        )
    recorder.stop("fail")

    assert documents[:-1] == sent
    assert sum(name == "event" for name, _ in documents) == earlier_steps
    assert sum(_first(documents, "stop")["num_events"].values()) == earlier_steps


def test_run_recorder_records_parameter_fields_from_parameters_only(caplog):
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    recorder.data_keys = ({"x": _number_key()}, {"y": _number_key()})

    with caplog.at_level(logging.WARNING, logger="bluesky_adaptive._records"):
        recorder.record_points(0, "acquisition-uid", [(1, {"x": 0.5}, {"x": 99.0, "y": 1.0})])

    assert _first(documents, "event")["data"]["x"] == 0.5
    assert any("outcome 'x'" in record.getMessage() for record in caplog.records)


def test_run_recorder_rejects_a_field_described_as_parameter_and_outcome():
    recorder = RunRecorder(callbacks=[], metadata={})

    with pytest.raises(ValueError, match="'x'"):
        recorder.data_keys = ({"x": _number_key()}, {"x": _number_key(), "y": _number_key()})

    assert recorder.data_keys is None


def test_run_recorder_records_reported_numpy_values_as_python_values():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    recorder.data_keys = _DATA_KEYS

    recorder.record_points(0, "acquisition-uid", [(1, {"x": np.float32(0.5)}, {"y": np.array([1.5]), "y_sem": np.int64(0)})])

    data = _first(documents, "event")["data"]
    assert [(data[key], type(data[key])) for key in ("x", "y", "y_sem")] == [(0.5, float), (1.5, float), (0, int)]


def test_run_recorder_empty_points_send_nothing():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    recorder.data_keys = _DATA_KEYS

    recorder.record_points(0, "acquisition-uid", [])

    assert [name for name, _ in documents] == ["start"]


def test_run_recorder_rejects_data_keys_with_the_reserved_prefix():
    recorder = RunRecorder(callbacks=[], metadata={})

    with pytest.raises(ValueError, match="adaptive_"):
        recorder.data_keys = ({"x": _number_key()}, {"adaptive_y": _number_key()})

    assert recorder.data_keys is None


def test_run_recorder_empty_step_sends_nothing():
    callback, documents = _collector()
    RunRecorder(callbacks=[callback], metadata={}).record(0, "acquisition-uid", [], [])

    assert [name for name, _ in documents] == ["start"]


@pytest.mark.parametrize(
    ("acquisition_uid", "recorded"),
    [("run-uid", "run-uid"), (("near", "far"), "('near', 'far')"), (7, "7"), (None, "None")],
    ids=["string", "tuple", "int", "none"],
)
def test_run_recorder_records_acquisition_uid_as_string(acquisition_uid, recorded):
    callback, documents = _collector()
    RunRecorder(callbacks=[callback], metadata={}).record(0, acquisition_uid, [{"_id": 1, "x": 0.5}], [{"_id": 1, "y": 1.0}])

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
    RunRecorder(callbacks=[callback], metadata={}).record(
        0, "acquisition-uid", [{"_id": 1, "x": 0.5}], [{"_id": 1, "y": value}]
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
    recorder = RunRecorder(callbacks=[callback], metadata={})

    with pytest.raises(ValueError):
        recorder.record(0, "acquisition-uid", suggestions, outcomes)

    assert [name for name, _ in documents] == ["start"]


@pytest.mark.parametrize("recorded_before", [False, True], ids=["first-step", "later-step"])
def test_run_recorder_step_with_different_fields_sends_nothing(recorded_before):
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})
    if recorded_before:
        recorder.record(0, "acquisition-0", [{"_id": 1, "x": 0.5}], [{"_id": 1, "y": 1.0}])
    sent = len(documents)

    with pytest.raises(ValueError, match="must have the fields"):
        recorder.record(
            1,
            "acquisition-1",
            [{"_id": 2, "x": 0.6}, {"_id": 3, "x": 0.7, "z": 0.8}],
            [{"_id": 2, "y": 2.0}, {"_id": 3, "y": 3.0}],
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
        RunRecorder(callbacks=[first, failing, later], metadata={})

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
        RunRecorder(callbacks=[fails_on_stop, fails_on_start], metadata={})


def test_run_recorder_sends_every_document_to_every_callback_when_one_raises():
    later, documents = _collector()

    def failing(name, doc):
        if name != "start":
            raise RuntimeError(f"callback failed on {name}")

    recorder = RunRecorder(callbacks=[failing, later], metadata={})
    with pytest.raises(RuntimeError, match="failed on descriptor"):
        recorder.record(
            0,
            "acquisition-uid",
            [{"_id": 1, "x": 0.5}, {"_id": 2, "x": 0.7}],
            [{"_id": 1, "y": 1.0}, {"_id": 2, "y": 2.0}],
        )
    with pytest.raises(RuntimeError, match="failed on stop"):
        recorder.stop()

    assert [name for name, _ in documents] == ["start", "descriptor", "event", "event", "stop"]


def test_run_recorder_sends_one_stop():
    callback, documents = _collector()
    recorder = RunRecorder(callbacks=[callback], metadata={})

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

    RunRecorder(callbacks=[callback], metadata={}).stop_for(error, 3, [{"_id": 1}, {"_id": 2}])

    stop = _first(documents, "stop")
    assert (stop["exit_status"], stop["reason"]) == (exit_status, reason)
