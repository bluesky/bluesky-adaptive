from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from ax import ChoiceParameterConfig, RangeParameterConfig
from ax.exceptions.core import UnsupportedError
from ax.global_stopping.strategies.base import BaseGlobalStoppingStrategy

from bluesky_adaptive.ax.optimizer import AxOptimizer


def test_ax_optimizer_init():
    parameters = [
        RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
        ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
    ]
    optimizer = AxOptimizer(
        parameters=parameters,
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )

    assert optimizer.ax_client is not None
    with pytest.raises(UnsupportedError):
        optimizer.ax_client.configure_experiment(parameters)


def test_ax_fixed_parameters():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    # Unknown parameter name
    with pytest.raises(KeyError):
        optimizer.fixed_parameters = {"x4": 3}

    # Optimizer state should reflect setter call
    optimizer.fixed_parameters = {"x3": 3}
    assert optimizer.fixed_parameters == {"x3": 3}


def test_ax_optimizer_suggest():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    suggestions = optimizer.suggest(num_points=2)
    assert len(suggestions) == 2
    for i, suggestion in enumerate(suggestions):
        assert suggestion["_id"] == i
        assert "x1" in suggestion
        assert "x2" in suggestion
        assert "x3" in suggestion


def test_ax_optimizer_ingest():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    optimizer.ingest(
        [
            {"x1": 0.0, "x2": 0.0, "x3": 0, "y1": 1.0, "y2": 2.0},
            {"x1": 0.1, "x2": 0.2, "x3": 1, "y1": 3.0, "y2": 4.0},
        ]
    )

    optimizer.ax_client.configure_generation_strategy()
    summary_df = optimizer.ax_client.summarize()
    assert len(summary_df) == 2
    assert np.all(summary_df["x1"].values == [0.0, 0.1])
    assert np.all(summary_df["x2"].values == [0.0, 0.2])
    assert np.all(summary_df["x3"].values == [0, 1])
    assert np.all(summary_df["y1"].values == [1.0, 3.0])
    assert np.all(summary_df["y2"].values == [2.0, 4.0])


def test_ax_optimizer_ingest_baseline():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    optimizer.ingest([{"x1": 0.0, "x2": 0.0, "x3": 0, "y1": 1.0, "y2": 2.0, "_id": "baseline"}])
    optimizer.ax_client.configure_generation_strategy()
    summary_df = optimizer.ax_client.summarize()
    assert len(summary_df) == 1
    assert summary_df["arm_name"].values[0] == "baseline"
    assert np.all(summary_df["x1"].values == [0.0])
    assert np.all(summary_df["x2"].values == [0.0])
    assert np.all(summary_df["x3"].values == [0])
    assert np.all(summary_df["y1"].values == [1.0])
    assert np.all(summary_df["y2"].values == [2.0])


def test_ax_optimizer_suggest_ingest():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    suggestions = optimizer.suggest(num_points=2)
    outcomes = [
        {"_id": suggestions[0]["_id"], "y1": 1.0, "y2": 2.0},
        {"_id": suggestions[1]["_id"], "y1": 3.0, "y2": 4.0},
    ]
    optimizer.ingest(outcomes)

    summary_df = optimizer.ax_client.summarize()
    assert len(summary_df) == 2
    assert np.all(summary_df["y1"].values == [1.0, 3.0])
    assert np.all(summary_df["y2"].values == [2.0, 4.0])


def test_ax_optimizer_checkpoint(tmp_path):
    checkpoint_path = tmp_path / "checkpoint.json"

    # Save to checkpoint
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
        checkpoint_path=str(checkpoint_path),
    )
    suggestions = optimizer.suggest(num_points=2)
    outcomes = [
        {"_id": suggestions[0]["_id"], "y1": 1.0},
        {"_id": suggestions[1]["_id"], "y1": 3.0},
    ]
    optimizer.ingest(outcomes)

    assert not checkpoint_path.exists()
    optimizer.checkpoint()
    assert checkpoint_path.exists()

    # Load from checkpoint
    optimizer = AxOptimizer.from_checkpoint(str(checkpoint_path))
    summary_df = optimizer.ax_client.summarize()
    assert "x1" in summary_df.columns
    assert "y1" in summary_df.columns
    assert len(summary_df) == 2
    assert optimizer.checkpoint_path == str(checkpoint_path)


def test_ax_optimizer_set_checkpoint_after_init(tmp_path):
    checkpoint_path = tmp_path / "checkpoint.json"

    # Save to checkpoint
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
    )
    assert optimizer.checkpoint_path is None
    suggestions = optimizer.suggest(num_points=2)
    outcomes = [
        {"_id": suggestions[0]["_id"], "y1": 1.0},
        {"_id": suggestions[1]["_id"], "y1": 3.0},
    ]
    optimizer.ingest(outcomes)

    with pytest.raises(ValueError, match="path is not set"):
        optimizer.checkpoint()

    optimizer.checkpoint_path = str(checkpoint_path)
    assert not checkpoint_path.exists()
    optimizer.checkpoint()
    assert checkpoint_path.exists()

    # Load from checkpoint
    optimizer = AxOptimizer.from_checkpoint(str(checkpoint_path))
    summary_df = optimizer.ax_client.summarize()
    assert "x1" in summary_df.columns
    assert "y1" in summary_df.columns
    assert len(summary_df) == 2
    assert optimizer.checkpoint_path == str(checkpoint_path)


def test_ax_optimizer_register_failures():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    suggestions = optimizer.suggest(num_points=5)
    optimizer.register_failures(suggestions)
    trial_df = optimizer.ax_client.summarize()
    assert 5 == len(trial_df)
    assert trial_df.trial_status.eq("FAILED").all()


def _single_parameter_optimizer() -> AxOptimizer:
    return AxOptimizer(
        parameters=[RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float")],
        objective="y1",
    )


def test_ax_optimizer_register_suggestions_attaches_trials_only_for_suggestions_without_id():
    optimizer = _single_parameter_optimizer()
    suggestions = optimizer.suggest(num_points=2)

    registered = optimizer.register_suggestions([{"x1": -4.0}, suggestions[0], {"x1": 4.0}, suggestions[1]])

    assert registered == [{"_id": 2, "x1": -4.0}, suggestions[0], {"_id": 3, "x1": 4.0}, suggestions[1]]
    assert len(optimizer.ax_client.summarize()) == 4


def _unknown_id(optimizer, suggestion):
    return {**suggestion, "_id": 99}


def _edited_parameters(optimizer, suggestion):
    return {**suggestion, "x1": suggestion["x1"] + 1.0}


def _completed_trial(optimizer, suggestion):
    optimizer.ingest([{**suggestion, "y1": 0.0}])
    return suggestion


def _failed_trial(optimizer, suggestion):
    optimizer.register_failures([suggestion])
    return suggestion


@pytest.mark.parametrize("make_suggestion", [_unknown_id, _edited_parameters, _completed_trial, _failed_trial])
def test_ax_optimizer_register_suggestions_rejects_ids_not_awaiting_results(make_suggestion):
    optimizer = _single_parameter_optimizer()
    suggestion = make_suggestion(optimizer, optimizer.suggest(num_points=1)[0])

    with pytest.raises(ValueError):
        optimizer.register_suggestions([{"x1": 1.0}, suggestion])

    # The valid manual point before the rejected one must not leave a pending trial behind.
    assert len(optimizer.ax_client.summarize()) == 1


def test_ax_optimizer_checkpoint_no_path():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
    )

    with pytest.raises(ValueError):
        optimizer.checkpoint()


def test_ax_optimizer_reconfigurable_search_space():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    # Unknown parameter name
    with pytest.raises(KeyError):
        optimizer.reconfigure_search_space({"x4": (-4, 4)})
    # ChoiceParameter expects a list
    with pytest.raises(TypeError):
        optimizer.reconfigure_search_space({"x3": 3})
    # ChoiceParameter expects a list of types castable to parameter_type
    with pytest.raises(ValueError):
        optimizer.reconfigure_search_space({"x3": ["2", "Hello", 3.6]})
    # RangeParameter expects a tuple
    with pytest.raises(TypeError):
        optimizer.reconfigure_search_space({"x1": 3})

    # Changing the serach space should reflect in parameter state
    optimizer.reconfigure_search_space({"x1": (-4, 4), "x3": [6, 7, 8]})
    param_x1 = optimizer._client._experiment.parameters["x1"]
    param_x3 = optimizer._client._experiment.parameters["x3"]
    assert (param_x1.lower, param_x1.upper) == (-4, 4)
    assert param_x3.values == [6, 7, 8]


def test_ax_optimizer_reconfigurable_search_space_rollback():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
            ChoiceParameterConfig(name="x3", values=[0, 1, 2, 3, 4, 5], parameter_type="int", is_ordered=True),
        ],
        objective="y1,-y2",
        parameter_constraints=["x1 + x2 <= 10"],
        outcome_constraints=["y1 >= 0", "y2 <= 0"],
    )
    p1 = optimizer._client._experiment.parameters["x1"]
    original_p1 = (p1.lower, p1.upper)
    # Make second state change fail after first
    with patch.object(p1, "update_range", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            optimizer.reconfigure_search_space(
                {
                    "x1": (3, 6),
                    "x2": 5,
                }
            )

    # Rollback should restore the original state
    assert (p1.lower, p1.upper) == original_p1


def test_ax_optimizer_get_best_points_single_objective():
    """get_best_points returns the single best trial for single-objective optimization."""
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="x2", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
    )
    # Ingest several points with different objective values
    optimizer.ingest(
        [
            {"x1": 1.0, "x2": 2.0, "y1": 10.0},
            {"x1": 3.0, "x2": 4.0, "y1": 50.0},
            {"x1": -1.0, "x2": -2.0, "y1": 5.0},
        ]
    )
    optimizer.ax_client.configure_generation_strategy()

    best_points = optimizer.get_best_points()
    assert len(best_points) == 1
    trial_id, params, metrics = best_points[0]
    # Best point should be the one with y1=50.0 (maximize by default)
    assert params["x1"] == 3.0
    assert params["x2"] == 4.0
    assert metrics["y1"][0] == 50.0
    assert isinstance(trial_id, int)


def test_ax_optimizer_get_best_points_minimize():
    """get_best_points returns the minimum for a minimization objective."""
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="-y1",
    )
    optimizer.ingest(
        [
            {"x1": 1.0, "y1": 10.0},
            {"x1": 2.0, "y1": 3.0},
            {"x1": 3.0, "y1": 7.0},
        ]
    )
    optimizer.ax_client.configure_generation_strategy()

    best_points = optimizer.get_best_points()
    assert len(best_points) == 1
    _trial_id, params, metrics = best_points[0]
    assert params["x1"] == 2.0
    assert metrics["y1"][0] == 3.0


def test_ax_optimizer_get_best_points_multi_objective():
    """get_best_points returns the Pareto frontier for multi-objective optimization."""
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(0.0, 10.0), parameter_type="float"),
        ],
        objective="y1, y2",
    )
    # Ingest points that form a Pareto frontier
    # Point A: good at y1, bad at y2
    # Point B: bad at y1, good at y2
    # Point C: dominated by both A and B
    optimizer.ingest(
        [
            {"x1": 1.0, "y1": 10.0, "y2": 1.0},  # A
            {"x1": 5.0, "y1": 1.0, "y2": 10.0},  # B
            {"x1": 3.0, "y1": 2.0, "y2": 2.0},  # C (dominated)
        ]
    )
    optimizer.ax_client.configure_generation_strategy()

    best_points = optimizer.get_best_points()
    # Should return at least the two non-dominated points (A and B)
    assert len(best_points) >= 2
    # Each entry should be (trial_id, params, metrics)
    for trial_id, params, metrics in best_points:
        assert isinstance(trial_id, int)
        assert "x1" in params
        assert "y1" in metrics
        assert "y2" in metrics


def test_ax_optimizer_should_stop_no_strategy():
    """should_stop returns (False, None) when no stopping strategy is provided."""
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
    )

    should_stop, reason = optimizer.should_stop()

    assert should_stop is False
    assert reason is None


def test_ax_optimizer_should_stop_with_callable_strategy():
    """should_stop calls a callable stopping strategy and returns its result."""
    stopping_strategy = MagicMock(return_value=(True, "test stop reason"))

    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
        stopping_strategy=stopping_strategy,
    )

    should_stop, reason = optimizer.should_stop()

    assert should_stop is True
    assert reason == "test stop reason"
    stopping_strategy.assert_called_once()


def test_ax_optimizer_should_stop_with_base_global_strategy():
    """should_stop testing if it is an instance of BaseGlobalStoppingStrategy."""

    class TestStoppingStrategy(BaseGlobalStoppingStrategy):
        def __init__(self, min_trials: int = 1, inactive_when_pending_trials: bool = True) -> None:
            super().__init__(min_trials=min_trials, inactive_when_pending_trials=inactive_when_pending_trials)

        def _should_stop_optimization(self, experiment):
            if len(experiment.trials) >= 2:
                return (True, f"Reached {len(experiment.trials)} trials")
            return (False, None)

    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x1", bounds=(-5.0, 5.0), parameter_type="float"),
        ],
        objective="y1",
        stopping_strategy=TestStoppingStrategy(),
    )

    # should not stop
    optimizer.ingest([{"x1": 0.5, "y1": 1.0}])
    should_stop, reason = optimizer.should_stop()
    assert should_stop is False
    assert reason is None

    # should stop
    optimizer.ingest([{"x1": 0.6, "y1": 2.0}])
    should_stop, reason = optimizer.should_stop()
    assert should_stop is True
    assert "2 trials" in reason


def _recorded_optimizer() -> AxOptimizer:
    return AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x", bounds=(-5.0, 5.0), parameter_type="float"),
            RangeParameterConfig(name="n", bounds=(0, 3), parameter_type="int"),
            ChoiceParameterConfig(name="mode", values=["fast", "fine"], parameter_type="str", is_ordered=False),
        ],
        objective="-y",
        outcome_constraints=["c <= 1"],
    )


def test_ax_optimizer_describes_the_current_search_space_and_each_metric_with_its_standard_error():
    optimizer = _recorded_optimizer()
    optimizer.reconfigure_search_space({"x": (-4.0, 4.0)})

    parameter_keys, outcome_keys = optimizer.describe_points()

    assert set(parameter_keys) == {"x", "n", "mode"}
    assert set(outcome_keys) == {"y", "y_sem", "c", "c_sem"}
    assert parameter_keys["x"]["limits"] == {"control": {"low": -4.0, "high": 4.0}}
    assert (parameter_keys["n"]["dtype"], parameter_keys["n"]["limits"]) == ("integer", {"control": {"low": 0, "high": 3}})
    assert (parameter_keys["mode"]["dtype"], parameter_keys["mode"]["choices"]) == ("string", ["fast", "fine"])
    assert {(data_key["dtype"], tuple(data_key["shape"])) for data_key in outcome_keys.values()} == {("number", ())}


def test_ax_optimizer_reports_points_with_outcomes_parsed_as_ax_ingests_them():
    optimizer = _recorded_optimizer()
    first, second = optimizer.suggest(num_points=2)
    outcomes = [{"_id": second["_id"], "y": (3.0, None)}, {"_id": first["_id"], "y": 2.0, "c": (0.5, 0.1), "z": 7}]

    (first_id, first_parameters, first_outcomes), (second_id, _, second_outcomes) = optimizer.report_points(
        [first, second], outcomes
    )

    assert (first_id, second_id) == (first["_id"], second["_id"])
    assert first_parameters == {k: v for k, v in first.items() if k != "_id"}
    assert (first_outcomes["y"], first_outcomes["c"], first_outcomes["c_sem"], first_outcomes["z"]) == (2.0, 0.5, 0.1, 7.0)
    assert np.isnan(first_outcomes["y_sem"])
    assert second_outcomes["y"] == 3.0
    assert all(np.isnan(second_outcomes[field]) for field in ("y_sem", "c", "c_sem"))
    assert "z" not in second_outcomes


def test_ax_optimizer_reports_parameters_as_ax_stores_them():
    optimizer = _recorded_optimizer()
    (suggestion,) = optimizer.register_suggestions([{"x": np.float64(0.5), "n": np.int64(2), "mode": "fast"}])

    ((_, parameters, _),) = optimizer.report_points([suggestion], [{"_id": suggestion["_id"], "y": 1.0}])

    assert parameters == optimizer.ax_client._experiment.trials[suggestion["_id"]].arm.parameters
    assert [type(parameters[name]) for name in ("x", "n", "mode")] == [float, int, str]


def test_ax_optimizer_lets_a_parameter_take_the_name_of_a_metric():
    optimizer = AxOptimizer(
        parameters=[RangeParameterConfig(name="x", bounds=(0.0, 1.0), parameter_type="float")],
        objective="-y",
    )
    ((trial_index, _),) = optimizer.ax_client.get_next_trials(max_trials=1).items()
    # Ax keeps a metric named like a parameter, and its summary shows the parameter under that name.
    optimizer.ax_client.complete_trial(trial_index=trial_index, raw_data={"y": 1.0, "x": 0.99})

    parameter_keys, outcome_keys = optimizer.describe_points()

    assert set(parameter_keys) == {"x"}
    assert set(outcome_keys) == {"y", "y_sem"}


@pytest.mark.parametrize("outcome", [{"y_sem": 0.5, "y": (2.0, 0.1)}, {"y": (2.0, 0.1), "y_sem": 0.5}])
def test_ax_optimizer_lets_a_metric_take_the_standard_error_field_of_another(outcome, caplog):
    optimizer = AxOptimizer(
        parameters=[RangeParameterConfig(name="x", bounds=(0.0, 1.0), parameter_type="float")],
        objective="-y",
        outcome_constraints=["y_sem <= 1"],
    )
    (suggestion,) = optimizer.suggest()

    with caplog.at_level("WARNING", logger="bluesky_adaptive.ax.optimizer"):
        _, outcome_keys = optimizer.describe_points()
    ((_, _, outcomes),) = optimizer.report_points([suggestion], [{"_id": suggestion["_id"], **outcome}])

    assert set(outcome_keys) == {"y", "y_sem", "y_sem_sem"}
    assert "['y']" in caplog.text
    assert (outcomes["y"], outcomes["y_sem"]) == (2.0, 0.5)


def _hierarchical_optimizer(*dependents: RangeParameterConfig | ChoiceParameterConfig) -> AxOptimizer:
    return AxOptimizer(
        parameters=[
            ChoiceParameterConfig(
                name="model",
                values=["lin", "quad"],
                parameter_type="str",
                dependent_parameters={"lin": ["a"], "quad": [dependent.name for dependent in dependents]},
            ),
            RangeParameterConfig(name="a", bounds=(0, 5), parameter_type="int"),
            *dependents,
        ],
        objective="-y",
    )


def test_ax_optimizer_reports_inactive_numeric_parameters_as_nan():
    optimizer = _hierarchical_optimizer(RangeParameterConfig(name="b", bounds=(0.0, 1.0), parameter_type="float"))
    suggestions = optimizer.register_suggestions([{"model": "lin", "a": 3}, {"model": "quad", "b": 0.5}])

    parameter_keys, _ = optimizer.describe_points()
    (_, lin, _), (_, quad, _) = optimizer.report_points(
        suggestions, [{"_id": suggestion["_id"], "y": 1.0} for suggestion in suggestions]
    )

    assert {name: (parameter_keys[name]["dtype"], parameter_keys[name]["dtype_numpy"]) for name in ("a", "b")} == {
        "a": ("number", "<f8"),
        "b": ("number", "<f8"),
    }
    assert parameter_keys["a"]["limits"] == {"control": {"low": 0, "high": 5}}
    assert (lin["model"], lin["a"], quad["model"], quad["b"]) == ("lin", 3, "quad", 0.5)
    assert np.isnan(lin["b"]) and np.isnan(quad["a"])


@pytest.mark.parametrize(
    "dependent",
    [
        ChoiceParameterConfig(name="s", values=["u", "v"], parameter_type="str"),
        ChoiceParameterConfig(name="s", values=[True, False], parameter_type="bool"),
    ],
    ids=["str", "bool"],
)
def test_ax_optimizer_cannot_describe_string_or_boolean_dependents(dependent):
    optimizer = _hierarchical_optimizer(dependent)

    with pytest.raises(ValueError, match="Parameter 's'"):
        optimizer.describe_points()


def test_ax_optimizer_metadata_holds_the_objective_and_constraints_including_objective_thresholds():
    optimizer = AxOptimizer(
        parameters=[
            RangeParameterConfig(name="x", bounds=(0.0, 3.0), parameter_type="float"),
            RangeParameterConfig(name="w", bounds=(0.0, 3.0), parameter_type="float"),
        ],
        objective="-y, z",
        outcome_constraints=["y <= 0.1", "q >= 2"],
        parameter_constraints=["x + 2*w <= 2"],
    )

    metadata = optimizer.metadata

    assert metadata["objective"] == "-y, z"
    assert sorted(metadata["outcome_constraints"]) == ["q >= 2", "y <= 0.1"]
    assert metadata["parameter_constraints"] == [{"weights": {"x": 1.0, "w": 2.0}, "bound": 2.0, "equality": False}]
