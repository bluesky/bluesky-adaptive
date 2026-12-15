"""Record optimization runs as Bluesky runs composed with event-model, outside the RunEngine."""

import copy
import logging
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, cast

import numpy as np
from bluesky.utils import RequestAbort, RequestStop
from event_model import ComposeEvent, DataKey, compose_run

from .protocols import ID_KEY, DocumentCallback

logger = logging.getLogger(__name__)

SUGGESTION_ID_FIELD: Literal["adaptive_suggestion_id"] = "adaptive_suggestion_id"
ITERATION_FIELD: Literal["adaptive_iteration"] = "adaptive_iteration"
ACQUISITION_UID_FIELD: Literal["adaptive_acquisition_uid"] = "adaptive_acquisition_uid"
PARAMETERS_OBJECT_KEY: Literal["parameters"] = "parameters"
OUTCOMES_OBJECT_KEY: Literal["outcomes"] = "outcomes"
_RESERVED_PREFIX = "adaptive_"
_BOOKKEEPING_FIELDS = (SUGGESTION_ID_FIELD, ITERATION_FIELD, ACQUISITION_UID_FIELD)


def _bookkeeping(point_id: Any, iteration: int, acquisition_uid: Any) -> dict[str, Any]:
    """Return the record fields of a point: its suggestion ID, iteration, and acquisition UID as strings or ints."""
    return {
        SUGGESTION_ID_FIELD: str(point_id),
        ITERATION_FIELD: iteration,
        ACQUISITION_UID_FIELD: acquisition_uid if isinstance(acquisition_uid, str) else repr(acquisition_uid),
    }


def _event_value(value: Any) -> Any:
    """Return ``value`` as a plain Python value, with a one-element sequence replaced by its element."""
    if isinstance(value, np.ndarray | np.generic):
        value = value.tolist()
    if isinstance(value, list | tuple) and len(value) == 1:
        return value[0]
    return value


def _infer_data_key(value: Any) -> DataKey:
    """Infer the data key of an event value."""
    array = np.asarray(value)
    # The first recorded value defines the descriptor, so reserve enough string space for UUIDs.
    dtype_numpy = np.promote_types(array.dtype, np.dtype("<U36")).str if array.dtype.kind == "U" else array.dtype.str
    if array.ndim > 0:
        return DataKey(source="bluesky_adaptive", dtype="array", shape=list(array.shape), dtype_numpy=dtype_numpy)
    dtype = "number" if isinstance(array.item(), int | float) else "string"
    return DataKey(source="bluesky_adaptive", dtype=dtype, shape=[], dtype_numpy=dtype_numpy)


def _inferred_values(suggestion: Mapping, outcome: Mapping) -> dict[str, Any]:
    """Return the parameter and outcome values of a point, raising if a name is reserved or shared."""
    parameters = {k: _event_value(v) for k, v in suggestion.items() if k != ID_KEY}
    results = {k: _event_value(v) for k, v in outcome.items() if k != ID_KEY}
    reserved = sorted(k for k in (*parameters, *results) if k.startswith(_RESERVED_PREFIX))
    if reserved:
        raise ValueError(
            f"Parameter and outcome names must not start with {_RESERVED_PREFIX!r}, which is reserved for "
            f"record fields. Got {reserved!r}."
        )
    shared = sorted(parameters.keys() & results.keys())
    if shared:
        raise ValueError(f"A parameter and an outcome must not share a name. Got {shared!r}.")
    return {**parameters, **results}


class RunRecorder:
    """
    Records one optimization run as a Bluesky run composed with event-model, without a RunEngine.

    The start document is sent to the callbacks on construction. Each evaluated point becomes one
    ``primary`` event holding its suggestion ID, iteration, and acquisition UID, followed by its
    parameters and outcomes. The descriptor's ``object_keys`` name the parameter fields under
    ``"parameters"`` and the outcome fields under ``"outcomes"``.

    :meth:`record` infers the fields from the first recorded step. :meth:`record_points` records the points an
    optimizer reported with the parameter and outcome fields of :attr:`data_keys`.

    Every callback receives every later document even if another callback raises: the first exception
    is raised once the documents have reached all callbacks, and later ones are logged. If a callback
    raises on the start document, the callbacks that already received it get a ``"fail"`` stop document
    and the exception propagates.

    Parameters
    ----------
    callbacks : Iterable[DocumentCallback]
        The callbacks that receive the documents.
    metadata : Mapping[str, Any]
        Start document metadata, deep-copied.
    """

    def __init__(self, *, callbacks: Iterable[DocumentCallback], metadata: Mapping[str, Any]) -> None:
        self._data_keys: tuple[dict[str, DataKey], dict[str, DataKey]] | None = None
        self._undescribed: set[str] = set()

        bundle = compose_run(metadata=copy.deepcopy(dict(metadata)))
        self._compose_descriptor = bundle.compose_descriptor
        self._compose_stop = bundle.compose_stop
        self._compose_event: ComposeEvent | None = None
        self._fields: set[str] = set()
        self._stopped = False
        self._callbacks: list[DocumentCallback] = []
        start = cast(dict[str, Any], bundle.start_doc)
        for callback in callbacks:
            try:
                callback("start", start)
            except BaseException:
                self._stop_after_error("fail", f"Callback {callback!r} failed on the start document")
                raise
            self._callbacks.append(callback)

    def _emit(self, *documents: tuple[str, Mapping[str, Any]]) -> None:
        """Send the documents to every callback, then raise the first callback exception, if any."""
        first_error: Exception | None = None
        for name, doc in documents:
            document = cast(dict[str, Any], doc)
            for callback in self._callbacks:
                try:
                    callback(name, document)
                except Exception as error:
                    # Keep going, so that one failing callback does not keep documents from the others, such
                    # as a TiledWriter that only writes its rows when it receives the stop document.
                    if first_error is None:
                        first_error = error
                    else:
                        logger.error("Callback %r also failed on a %s document", callback, name, exc_info=error)
        if first_error is not None:
            raise first_error

    @property
    def data_keys(self) -> tuple[dict[str, DataKey], dict[str, DataKey]] | None:
        """
        The parameter and outcome data keys that :meth:`record_points` records, or ``None`` until they are set.

        Set them to the ``(parameters, outcomes)`` that ``ReportsPoints.describe_points`` returns.

        Raises
        ------
        ValueError
            On setting, if a field name starts with ``"adaptive_"`` or is both a parameter and an outcome.
        """
        return self._data_keys

    @data_keys.setter
    def data_keys(self, data_keys: tuple[Mapping[str, DataKey], Mapping[str, DataKey]]) -> None:
        parameter_keys, outcome_keys = data_keys
        reserved = sorted(key for key in (*parameter_keys, *outcome_keys) if key.startswith(_RESERVED_PREFIX))
        if reserved:
            raise ValueError(
                f"Optimizer fields must not start with {_RESERVED_PREFIX!r}, which is reserved for record fields. "
                f"Got {reserved!r}."
            )
        shared = sorted(parameter_keys.keys() & outcome_keys.keys())
        if shared:
            raise ValueError(f"A parameter and an outcome field must not share a name. Got {shared!r}.")
        self._data_keys = (dict(parameter_keys), dict(outcome_keys))

    def record(
        self, iteration: int, acquisition_uid: Any, suggestions: Sequence[Mapping], outcomes: Sequence[Mapping]
    ) -> None:
        """
        Record one evaluated step as one event per suggestion, in suggestion order.

        The first recorded step defines the fields and sends the descriptor. A step that does not
        match those fields raises before any of its documents are sent. The outcomes must already be
        validated against the suggestions with ``utils._validate_outcomes``.

        Parameters
        ----------
        iteration : int
            The loop iteration, or ``-1`` outside an iterating loop.
        acquisition_uid : Any
            The value returned by the acquisition plan. Recorded as is if it is a string, otherwise as
            its ``repr``.
        suggestions : Sequence[Mapping]
            The evaluated suggestions.
        outcomes : Sequence[Mapping]
            The outcomes, matched to suggestions by ``"_id"``.

        Raises
        ------
        ValueError
            If a parameter or outcome name starts with ``"adaptive_"``, a parameter and an outcome share
            a name, or a point's fields differ from the fields of the first recorded step.
        """
        outcome_by_id = {outcome[ID_KEY]: outcome for outcome in outcomes}
        rows = [
            {
                **_bookkeeping(suggestion[ID_KEY], iteration, acquisition_uid),
                **_inferred_values(suggestion, outcome_by_id[suggestion[ID_KEY]]),
            }
            for suggestion in suggestions
        ]
        if not rows:
            return

        fields = self._fields or set(rows[0])
        for row in rows:
            if set(row) != fields:
                raise ValueError(
                    f"Every recorded point must have the fields {sorted(fields)!r}. "
                    f"Suggestion {row[SUGGESTION_ID_FIELD]!r} has {sorted(row)!r}."
                )
        data_keys = None if self._compose_event else {key: _infer_data_key(value) for key, value in rows[0].items()}
        self._send(rows, data_keys, suggestions[0].keys())
        self._fields = fields

    def record_points(self, iteration: int, acquisition_uid: Any, points: Sequence[tuple[Any, Mapping, Mapping]]) -> None:
        """
        Record the points an optimizer reported, one event per point, with the fields of :attr:`data_keys`.

        Parameter fields take their values from the reported parameters and outcome fields from the reported
        outcomes. Every point is checked before any document is composed. A reported field that :attr:`data_keys`
        does not describe in its group is not recorded, with a warning the first time.

        Parameters
        ----------
        iteration : int
            The loop iteration, or ``-1`` outside an iterating loop.
        acquisition_uid : Any
            The value returned by the acquisition plan. Recorded as is if it is a string, otherwise as
            its ``repr``.
        points : Sequence[tuple[Any, Mapping, Mapping]]
            The ``(id, parameters, outcomes)`` of each point, as ``ReportsPoints.report_points`` returns them.

        Raises
        ------
        ValueError
            If a point does not report every field of :attr:`data_keys`. Nothing of the step is recorded.
        """
        # The loop sets data_keys from describe_points() before recording a run's first points.
        parameter_keys, outcome_keys = cast(tuple[dict[str, DataKey], dict[str, DataKey]], self._data_keys)
        for point_id, parameters, outcomes in points:
            missing = sorted(parameter_keys.keys() - parameters.keys()) + sorted(outcome_keys.keys() - outcomes.keys())
            if missing:
                raise ValueError(
                    f"Point {point_id!r} does not report the described fields {missing!r}. Every reported point must "
                    "report every parameter and outcome field that describe_points() describes."
                )

        rows: list[dict[str, Any]] = []
        for point_id, parameters, outcomes in points:
            undescribed = {
                *(f"parameter {key!r}" for key in parameters.keys() - parameter_keys.keys()),
                *(f"outcome {key!r}" for key in outcomes.keys() - outcome_keys.keys()),
            }
            new = sorted(undescribed - self._undescribed)
            if new:
                self._undescribed.update(new)
                logger.warning(
                    "The optimizer reported %s, which this run's data keys do not describe, so this run does not "
                    "record them. Describe them before a run's first step is ingested to record them.",
                    ", ".join(new),
                )
            rows.append(
                {
                    **_bookkeeping(point_id, iteration, acquisition_uid),
                    **{key: _event_value(parameters[key]) for key in parameter_keys},
                    **{key: _event_value(outcomes[key]) for key in outcome_keys},
                }
            )
        if not rows:
            return

        descriptor_keys = None
        if self._compose_event is None:
            descriptor_keys = {field: _infer_data_key(rows[0][field]) for field in _BOOKKEEPING_FIELDS}
            descriptor_keys.update(parameter_keys)
            descriptor_keys.update(outcome_keys)
        self._send(rows, descriptor_keys, parameter_keys.keys())

    def _send(
        self, rows: Sequence[dict[str, Any]], data_keys: dict[str, DataKey] | None, parameter_keys: Collection[str]
    ) -> None:
        """Send the rows as events, preceded on the first step by the descriptor of ``data_keys``."""
        documents: list[tuple[str, Mapping[str, Any]]] = []
        compose_event = self._compose_event
        if compose_event is None:
            data_keys = cast(dict[str, DataKey], data_keys)
            value_keys = [key for key in data_keys if key not in _BOOKKEEPING_FIELDS]
            bundle = self._compose_descriptor(
                name="primary",
                data_keys=data_keys,
                object_keys={
                    PARAMETERS_OBJECT_KEY: [key for key in value_keys if key in parameter_keys],
                    OUTCOMES_OBJECT_KEY: [key for key in value_keys if key not in parameter_keys],
                },
            )
            compose_event = bundle.compose_event
            # The event composer validates later events against this descriptor, and consumers such as
            # TiledWriter modify the descriptor they receive.
            documents.append(("descriptor", copy.deepcopy(bundle.descriptor_doc)))
        now = time.time()
        events = [compose_event(data=row, timestamps=dict.fromkeys(row, now), time=now) for row in rows]
        # Kept once the step's events compose, since the descriptor is sent with them.
        self._compose_event = compose_event
        documents.extend(("event", event) for event in events)
        self._emit(*documents)

    def stop(self, exit_status: Literal["success", "abort", "fail"] = "success", reason: str = "") -> None:
        """
        Send the stop document. Later calls do nothing.

        Parameters
        ----------
        exit_status : {"success", "abort", "fail"}, optional
            The run's exit status.
        reason : str, optional
            Why the run stopped.
        """
        if self._stopped:
            return
        self._stopped = True
        self._emit(("stop", self._compose_stop(exit_status=exit_status, reason=reason)))

    def _stop_after_error(self, exit_status: Literal["success", "abort", "fail"], reason: str) -> None:
        """Send the stop document of a run that an exception ends, logging callback exceptions instead."""
        try:
            self.stop(exit_status, reason)
        except Exception:
            # The caller re-raises the exception that ended the run; a callback failing on the stop document
            # must not replace it.
            logger.exception("A callback failed on the stop document")

    def stop_for(self, error: BaseException, iteration: int, suggestions: Sequence[Mapping]) -> None:
        """
        Send the stop document for the exception that ends the optimization loop.

        :class:`bluesky.utils.RequestStop` stops with ``"success"``. :class:`bluesky.utils.RequestAbort` and
        exceptions that are not an :class:`Exception` (``GeneratorExit``, ``KeyboardInterrupt``) stop with
        ``"abort"``. Any other exception stops with ``"fail"``, with a reason naming the iteration and the
        suggestion IDs. Callback exceptions are logged instead of raised, so that the caller re-raises
        ``error`` rather than a callback's exception.

        Parameters
        ----------
        error : BaseException
            The exception that ends the loop.
        iteration : int
            The iteration that raised, or ``-1`` outside an iterating loop.
        suggestions : Sequence[Mapping]
            The suggestions of that iteration.
        """
        if isinstance(error, RequestStop):
            self._stop_after_error("success", "Stop requested")
        elif isinstance(error, RequestAbort) or not isinstance(error, Exception):
            self._stop_after_error("abort", f"Aborted: {type(error).__name__}")
        else:
            suggestion_ids = [suggestion.get(ID_KEY) for suggestion in suggestions]
            self._stop_after_error(
                "fail",
                f"Iteration {iteration} with suggestion IDs {suggestion_ids!r} failed: {type(error).__name__}: {error}",
            )
