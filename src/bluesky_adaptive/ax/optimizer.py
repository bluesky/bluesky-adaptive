"""An optimizer protocol implementation for Ax."""

import logging
import math
from collections.abc import Hashable, Iterable, Mapping, Sequence
from typing import Any, Literal

from ax import ChoiceParameterConfig, Client, RangeParameterConfig, TOutcome, TParameterization
from ax.core import MultiObjectiveOptimizationConfig

# Ax's parser of one metric's outcome, reused so that reported outcomes match what Ax ingests.
from ax.core.evaluations_to_data import _validate_and_extract_single_metric_data  # noqa: PLC2701
from ax.core.parameter import ChoiceParameter, Parameter, ParameterType, RangeParameter
from ax.core.trial_status import TrialStatus
from ax.core.types import TParamValue
from ax.global_stopping.strategies.base import BaseGlobalStoppingStrategy
from event_model import DataKey

from ..protocols import (
    ID_KEY,
    CanRegisterSuggestions,
    Checkpointable,
    HasMetadata,
    Optimizer,
    ReportsPoints,
    SupportsStoppingCriteria,
    TrialFaultAware,
)

logger = logging.getLogger(__name__)

_SOURCE = "ax"
_SEM_SUFFIX = "_sem"
_NUMERIC_DTYPES: dict[ParameterType, tuple[Literal["boolean", "integer", "number"], str]] = {
    ParameterType.BOOL: ("boolean", "|b1"),
    ParameterType.INT: ("integer", "<i8"),
    ParameterType.FLOAT: ("number", "<f8"),
}


def _float_data_key() -> DataKey:
    """Return the data key of a scalar float field."""
    return DataKey(source=_SOURCE, dtype="number", shape=[], dtype_numpy="<f8")


def _parameter_data_key(parameter: Parameter, *, can_be_inactive: bool) -> DataKey:
    """
    Return the data key of a parameter, with a range's bounds as control limits and a string choice's choices.

    A parameter that can be inactive, a dependent of a hierarchical parameter, is a float field that is NaN in the
    trials where it is inactive, as in Ax's summary.

    Raises
    ------
    ValueError
        If a string or boolean parameter can be inactive, since its missing value cannot be recorded.
    """
    if can_be_inactive and parameter.parameter_type in (ParameterType.STRING, ParameterType.BOOL):
        raise ValueError(
            f"Parameter {parameter.name!r} is a {parameter.parameter_type.name.lower()} dependent of a hierarchical "
            "parameter, so it is inactive in some trials. Only numeric dependents can be recorded, as NaN when "
            "inactive: a missing string or boolean value does not round-trip through Tiled."
        )
    if parameter.parameter_type is ParameterType.STRING:
        data_key = DataKey(source=_SOURCE, dtype="string", shape=[])
        if isinstance(parameter, ChoiceParameter):
            choices = [str(value) for value in parameter.values]
            data_key["choices"] = choices
            data_key["dtype_numpy"] = f"<U{max(map(len, choices))}"
        return data_key
    if can_be_inactive:
        data_key = _float_data_key()
    else:
        dtype, dtype_numpy = _NUMERIC_DTYPES[parameter.parameter_type]
        data_key = DataKey(source=_SOURCE, dtype=dtype, shape=[], dtype_numpy=dtype_numpy)
    if isinstance(parameter, RangeParameter):
        data_key["limits"] = {"control": {"low": parameter.lower, "high": parameter.upper}}
    return data_key


def _outcome_fields(metrics: Iterable[str]) -> dict[str, tuple[str, bool]]:
    """
    Return the outcome fields of the metrics: each field's metric, and whether it is that metric's standard error.

    A metric ``m`` has the fields ``m``, its mean, and ``m_sem``, its standard error, unless a metric is named
    ``m_sem``: that metric's mean then takes the field, as Ax keeps it as an ordinary metric.
    """
    metric_names = list(dict.fromkeys(metrics))
    fields = {metric: (metric, False) for metric in metric_names}
    for metric in metric_names:
        fields.setdefault(f"{metric}{_SEM_SUFFIX}", (metric, True))
    return fields


class AxOptimizer(
    Optimizer,
    Checkpointable,
    CanRegisterSuggestions,
    TrialFaultAware,
    SupportsStoppingCriteria,
    ReportsPoints,
    HasMetadata,
):
    """
    An optimizer that uses Ax as the backend for optimization and experiment tracking.

    This is the built-in implementation of the :class:`bluesky_adaptive.protocols.Optimizer` protocol.

    Parameters
    ----------
    parameters : Sequence[RangeParameterConfig | ChoiceParameterConfig]
        The parameters to optimize.
    objective : str
        The objective to optimize.
    parameter_constraints : Sequence[str] | None, optional
        The parameter constraints to apply to the optimization.
    outcome_constraints : Sequence[str] | None, optional
        The outcome constraints to apply to the optimization.
    checkpoint_path : str | None, optional
        The path to the checkpoint file to save the optimizer's state to.
    stopping_strategy : BaseGlobalStoppingStrategy | None, optional
        A stopping strategy that decides when/if optimization should halt early.
    client_kwargs : dict[str, Any] | None, optional
        Additional keyword arguments to configure the Ax client.
    **kwargs : Any
        Additional keyword arguments to configure the Ax experiment.

    See Also
    --------
    bluesky_adaptive.ax.Agent : High-level interface that uses AxOptimizer internally.
    bluesky_adaptive.protocols.Optimizer : The protocol this class implements.
    """

    def __init__(
        self,
        parameters: Sequence[RangeParameterConfig | ChoiceParameterConfig],
        objective: str,
        parameter_constraints: Sequence[str] | None = None,
        outcome_constraints: Sequence[str] | None = None,
        checkpoint_path: str | None = None,
        stopping_strategy: BaseGlobalStoppingStrategy | None = None,
        client_kwargs: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        self._parameter_names = [parameter.name for parameter in parameters]
        self._checkpoint_path = checkpoint_path
        self._stopping_strategy = stopping_strategy
        self._client = Client(**(client_kwargs or {}))
        self._client.configure_experiment(
            parameters=parameters,
            parameter_constraints=parameter_constraints,
            **kwargs,
        )
        self._client.configure_optimization(
            objective=objective,
            outcome_constraints=outcome_constraints,
        )
        self._fixed_parameters = None

    def should_stop(self) -> tuple[bool, str | None]:
        """
        Evaluate whether optimization should terminate early.

        Returns ``(False, None)`` as default when no stopping strategy was provided.

        Returns
        -------
        tuple[bool, str | None]
            ``(stop_now, reason)``. If ``stop_now`` is ``True``, optimization halts.
            ``reason`` is logged when provided.
        """
        if self._stopping_strategy is None:
            return False, None
        if isinstance(self._stopping_strategy, BaseGlobalStoppingStrategy):
            return self._stopping_strategy.should_stop_optimization(experiment=self._client._experiment)
        return self._stopping_strategy()

    @classmethod
    def from_checkpoint(cls, checkpoint_path: str) -> "AxOptimizer":
        """
        Load an optimizer from a checkpoint file.

        Parameters
        ----------
        checkpoint_path : str
            The path to the checkpoint file to load the optimizer from.

        Returns
        -------
        AxOptimizer
            An instance of the optimizer class, initialized from the checkpoint.
        """
        client = Client.load_from_json_file(checkpoint_path)
        instance = object.__new__(cls)
        instance._parameter_names = list(client._experiment.parameters.keys())
        instance._fixed_parameters = None
        instance._checkpoint_path = checkpoint_path
        instance._client = client

        return instance

    @property
    def checkpoint_path(self) -> str | None:
        """The file path for saving and restoring optimizer state, or ``None`` if disabled."""
        return self._checkpoint_path

    @checkpoint_path.setter
    def checkpoint_path(self, value: str) -> None:
        """Set file path for saving and restoring optimizer state, or ``None`` if disabled."""
        self._checkpoint_path = value

    @property
    def ax_client(self) -> Client:
        """The underlying Ax ``Client`` used for experiment management."""
        return self._client

    def describe_points(self) -> tuple[dict[str, DataKey], dict[str, DataKey]]:
        """
        Describe the fields that :meth:`report_points` reports, as Ax's summary of the experiment shows them.

        The parameter fields are the parameters of the search space. Range parameters carry their bounds as control
        limits, and string choice parameters their choices. A dependent of a hierarchical parameter, inactive in
        some trials, is a float field that is NaN where it is inactive.

        The outcome fields are ``m``, the mean, and ``m_sem``, the standard error, of each metric ``m``. A metric
        named like a parameter is not described, as the parameter takes its name. A parameter or a metric named
        ``m_sem`` takes the field of ``m``'s standard error, which is then not described, with a warning.

        Returns
        -------
        tuple[dict[str, DataKey], dict[str, DataKey]]
            The data keys of the parameter fields and of the outcome fields.

        Raises
        ------
        ValueError
            If a string or boolean parameter is a dependent of a hierarchical parameter, since its missing value
            cannot be recorded.
        """
        experiment = self._client._experiment
        parameters = experiment.search_space.parameters
        dependents = {
            name
            for parameter in parameters.values()
            if parameter.is_hierarchical
            for names in parameter.dependents.values()
            for name in names
        }
        parameter_keys = {
            name: _parameter_data_key(parameter, can_be_inactive=name in dependents)
            for name, parameter in parameters.items()
        }
        metrics = [metric for metric in experiment.metrics if metric not in parameter_keys]
        fields = _outcome_fields(metrics)
        outcome_keys = {field: _float_data_key() for field in fields if field not in parameter_keys}
        undescribed_sems = [
            metric
            for metric in metrics
            if fields[sem := f"{metric}{_SEM_SUFFIX}"] != (metric, True) or sem in parameter_keys
        ]
        if undescribed_sems:
            logger.warning(
                "The standard errors of the metrics %r are not described, since a parameter or a metric has the name "
                "of their %r field.",
                undescribed_sems,
                _SEM_SUFFIX,
            )
        return parameter_keys, outcome_keys

    def report_points(
        self, suggestions: Sequence[Mapping], outcomes: Sequence[Mapping]
    ) -> list[tuple[Hashable, dict[str, Any], dict[str, float]]]:
        """
        Report points with their parameters as Ax stores them and each outcome parsed as Ax ingests it.

        The parameters are those of the trial whose index is the point's ID, or of the baseline arm for the
        ``"baseline"`` ID, or else the suggestion's own. Every parameter of the search space is reported, NaN where
        it is inactive. The outcomes hold the mean ``m`` and standard error ``m_sem`` of each metric of the
        experiment and each outcome, NaN for a metric that the outcome lacks or a standard error it does not give.
        A metric named ``m_sem`` takes the field of ``m``'s standard error.

        Parameters
        ----------
        suggestions : Sequence[Mapping]
            The evaluated suggestions.
        outcomes : Sequence[Mapping]
            Their outcomes, matched by ``"_id"``.

        Returns
        -------
        list[tuple[Hashable, dict[str, Any], dict[str, float]]]
            For each suggestion, in order, a tuple of its ID, its parameters, and its outcomes.

        Raises
        ------
        ax.exceptions.core.UserInputError
            If an outcome value is neither a number nor a ``(mean, sem)`` pair.
        """
        experiment = self._client._experiment
        outcome_by_id = {outcome[ID_KEY]: outcome for outcome in outcomes}
        points: list[tuple[Hashable, dict[str, Any], dict[str, float]]] = []
        for suggestion in suggestions:
            point_id = suggestion[ID_KEY]
            trial = experiment.trials.get(point_id)
            stored: Mapping[str, Any]
            if trial is not None and trial.arms:
                stored = trial.arms[0].parameters
            elif point_id == "baseline" and experiment.status_quo is not None:
                stored = experiment.status_quo.parameters
            else:
                stored = suggestion
            parameters = {name: stored.get(name, math.nan) for name in experiment.search_space.parameters}

            outcome = {key: value for key, value in outcome_by_id[point_id].items() if key != ID_KEY}
            fields = _outcome_fields([*experiment.metrics, *outcome])
            reported = dict.fromkeys(fields, math.nan)
            for metric, value in outcome.items():
                mean, sem = _validate_and_extract_single_metric_data(value)
                reported[metric] = mean
                sem_field = f"{metric}{_SEM_SUFFIX}"
                if sem is not None and fields[sem_field] == (metric, True):
                    reported[sem_field] = sem
            points.append((point_id, parameters, reported))
        return points

    @property
    def metadata(self) -> dict[str, Any]:
        """The parameter constraints and, if the experiment has them, the objective and outcome constraints."""
        experiment = self._client._experiment
        metadata: dict[str, Any] = {
            "parameter_constraints": [
                {"weights": dict(constraint.constraint_dict), "bound": constraint.bound, "equality": constraint.is_equality}
                for constraint in experiment.search_space.parameter_constraints
            ]
        }
        if (optimization_config := experiment.optimization_config) is not None:
            outcome_constraints = [*optimization_config.outcome_constraints, *optimization_config.objective_thresholds]
            metadata["objective"] = optimization_config.objective.expression
            metadata["outcome_constraints"] = [constraint.expression for constraint in outcome_constraints]
        return metadata

    @property
    def fixed_parameters(self) -> dict[str, Any] | None:
        """Parameters held fixed during optimization, or ``None`` if all parameters are free."""
        return self._fixed_parameters

    @fixed_parameters.setter
    def fixed_parameters(self, fixed_parameters: dict[str, Any] | None) -> None:
        if not fixed_parameters:
            self._fixed_parameters = None
            return

        unknown_parameter_names = fixed_parameters.keys() - set(self._parameter_names)
        if unknown_parameter_names:
            raise KeyError(
                f"Unknown parameter(s): {sorted(unknown_parameter_names)}, expected: {sorted(self._parameter_names)}"
            )
        self._fixed_parameters = dict(fixed_parameters)

    def suggest(self, num_points: int | None = None) -> Sequence[Mapping]:
        """
        Get the next point(s) to evaluate in the search space.

        Uses Ax's Bayesian optimization to suggest promising points based on the
        current model and acquisition function.

        Parameters
        ----------
        num_points : int | None, optional
            The number of points to suggest. If not provided, will default to 1.

        Returns
        -------
        Sequence[Mapping]
            A sequence of mappings, each containing a parameterization of a point to
            evaluate next. Each mapping includes an "_id" key for tracking.
        """
        if num_points is None:
            num_points = 1
        next_trials = self._client.get_next_trials(max_trials=num_points, fixed_parameters=self._fixed_parameters)
        return [
            {
                ID_KEY: trial_index,
                **parameterization,
            }
            for trial_index, parameterization in next_trials.items()
        ]

    def get_best_points(self) -> Sequence[tuple[int, TParameterization, TOutcome]]:
        """
        Get a list of the optimal points found during optimization.

        For single-objective optimization, returns a single best point.
        For multi-objective optimization, returns the Pareto-optimal set.

        Returns
        -------
        Sequence[tuple[int, TParameterization, TOutcome]]
            Each element in the list is a tuple of:
              - trial index (int)
              - parameter values (dict)
              - metric values (dict, where values may be (value, sem) tuples)

        Raises
        ------
        ValueError
            If the Ax client's optimization has not been configured yet.
        """
        opt_config = self._client._experiment.optimization_config
        if opt_config is None:
            raise ValueError("Somehow your optimization has not been configured yet...check `ax_client`.")
        is_multi_objective = isinstance(opt_config, MultiObjectiveOptimizationConfig)

        if is_multi_objective:
            frontier = self._client.get_pareto_frontier(use_model_predictions=False)
            return [(trial_index, params, metrics) for params, metrics, trial_index, _ in frontier]
        else:
            params, metrics, trial_index, _ = self._client.get_best_parameterization(use_model_predictions=False)
            return [(trial_index, params, metrics)]

    def _split_point(self, point: Mapping) -> tuple[dict, dict]:
        """Split a point into parameters and outcomes."""
        parameters = {}
        outcomes = {}
        for k, v in point.items():
            if k == ID_KEY:
                continue
            elif k in self._parameter_names:
                parameters[k] = v
            else:
                outcomes[k] = v
        return parameters, outcomes

    def ingest(self, points: Sequence[Mapping]) -> None:
        """
        Ingest evaluation results into the optimizer.

        Updates Ax's experiment with new data, which will be used to train the model
        for future suggestions. Handles both suggested points and external data.

        Parameters
        ----------
        points : Sequence[Mapping]
            A sequence of mappings containing outcomes for a trial. For suggested points
            (from :meth:`suggest`), include the "_id" key. For external data, include
            parameter names and objective values, and omit "_id".

        Notes
        -----
        Points with ``"_id": "baseline"`` are treated as baseline trials for reference.
        """
        for point in points:
            trial_idx = point.get(ID_KEY, None)
            parameters, outcomes = self._split_point(point)
            if trial_idx is None:
                trial_idx = self._client.attach_trial(parameters=parameters)
            elif trial_idx == "baseline":
                trial_idx = self._client.attach_baseline(parameters=parameters)
            self._client.complete_trial(trial_index=trial_idx, raw_data=outcomes)

    def register_suggestions(self, suggestions: Sequence[Mapping]) -> Sequence[Mapping]:
        """
        Register manual suggestions with the Ax experiment.

        Attaches a trial for each suggestion without an "_id". A suggestion with an "_id" must be a running
        trial with the same parameters and is returned unchanged.

        Parameters
        ----------
        suggestions : Sequence[Mapping]
            Parameter combinations to register.

        Returns
        -------
        Sequence[Mapping]
            The suggestions, each with an "_id" key.

        Raises
        ------
        ValueError
            If an "_id" is not a running trial with the same parameters. No trials are attached.
        """
        # Validate before attaching so a rejected batch attaches no trials.
        for suggestion in suggestions:
            if ID_KEY not in suggestion:
                continue
            trial_idx = suggestion[ID_KEY]
            trial = self._client._experiment.trials.get(trial_idx)
            if trial is None:
                raise ValueError(
                    f"Suggestion {suggestion} has '{ID_KEY}' {trial_idx!r}, which is not a trial of this experiment. "
                    f"Remove '{ID_KEY}' to register it as a new trial."
                )
            if trial.status != TrialStatus.RUNNING:
                raise ValueError(
                    f"Suggestion {suggestion} references trial {trial_idx}, which is {trial.status.name} and no longer "
                    f"awaiting results. Remove '{ID_KEY}' to register it as a new trial."
                )
            parameters = {k: v for k, v in suggestion.items() if k != ID_KEY}
            trial_parameters = [arm.parameters for arm in trial.arms]
            if trial_parameters != [parameters]:
                raise ValueError(
                    f"Suggestion {suggestion} does not match the parameters of trial {trial_idx}: {trial_parameters}. "
                    f"Remove '{ID_KEY}' to register it as a new trial."
                )

        registered = []
        for suggestion in suggestions:
            if ID_KEY in suggestion:
                registered.append(suggestion)
                continue
            trial_idx = self._client.attach_trial(parameters=dict(suggestion))
            registered.append({ID_KEY: trial_idx, **suggestion})
        return registered

    def register_failures(self, suggestions: Sequence[Mapping]) -> None:
        """
        Register suggestions as failures.

        Inherited from the trialfaultaware class to make sure either the Ax optimizer knows to
        either retry the trial or end the optimization context

        Parameters
        ----------
        suggestions : Sequence[Mapping]
            the trial id key must be present to pass back to the optimizer
        """
        for s in suggestions:
            self._client.mark_trial_failed(s[ID_KEY])

    def checkpoint(self) -> None:
        """Save the optimizer's state to JSON file."""
        if not self.checkpoint_path:
            raise ValueError("Checkpoint path is not set. Please set a checkpoint path when initializing the optimizer.")
        self._client.save_to_json_file(self.checkpoint_path)

    def _apply_parameter_update(
        self,
        parameter_name: str,
        value: tuple[float, float] | list[TParamValue],
        original_range_values: dict[str, tuple[float, float]],
        original_choice_values: dict[str, list[TParamValue]],
    ) -> None:
        """
        Validate and apply a single parameter update, storing the original value for rollback in case of failure.

        Raises
        ------
        TypeError
            If the provided value does not match the expected type for the parameter.
        """
        parameter = self._client._experiment.parameters[parameter_name]
        if isinstance(parameter, RangeParameter):
            if not isinstance(value, tuple):
                raise TypeError(f"{RangeParameter.__name__} only accepts tuples of length 2, but got: {value}")
            original_range_values[parameter_name] = (parameter.lower, parameter.upper)
            parameter.update_range(*value)
        elif isinstance(parameter, ChoiceParameter):
            if not isinstance(value, list):
                raise TypeError(f"{ChoiceParameter.__name__} only accepts list of items, but got: {value}")
            original_choice_values[parameter_name] = parameter.values
            parameter.set_values(value)
        else:
            raise TypeError(f"Expected RangeParameter or ChoiceParameter, but got {parameter}")

    def _rollback_parameter_updates(
        self,
        original_range_values: dict[str, tuple[float, float]],
        original_choice_values: dict[str, list[TParamValue]],
    ) -> None:
        """Rollback original parameter state after a failed update."""
        for parameter_name, value in original_range_values.items():
            parameter = self._client._experiment.parameters[parameter_name]
            if isinstance(parameter, RangeParameter):
                parameter.update_range(*value)
        for parameter_name, value in original_choice_values.items():
            parameter = self._client._experiment.parameters[parameter_name]
            if isinstance(parameter, ChoiceParameter):
                parameter.set_values(value)

    def reconfigure_search_space(self, parameter_mappings: dict[str, tuple[float, float] | list[TParamValue]]) -> None:
        """
        Update the bounds or values of existing parameters in the underlying experiment.

        Parameters
        ----------
        parameter_mappings : dict[str, tuple[float, float] | list[TParamValue]]
            Mapping of parameter names to (lower, upper) bounds or a list of values depending on the parameter type.
        """
        original_range_values = {}
        original_choice_values = {}
        try:
            for parameter_name, value in parameter_mappings.items():
                self._apply_parameter_update(parameter_name, value, original_range_values, original_choice_values)
        except Exception as e:
            self._rollback_parameter_updates(original_range_values, original_choice_values)
            raise e
