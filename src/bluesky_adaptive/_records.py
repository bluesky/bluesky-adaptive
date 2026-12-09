"""Record optimization runs as Bluesky runs composed with event-model, outside the RunEngine."""

import copy
import logging
import time
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from typing import Any, Literal, NamedTuple, TypeVar, cast

import numpy as np
from bluesky.protocols import Configurable
from bluesky.utils import RequestAbort, RequestStop
from event_model import ComposeEvent, Configuration, DataKey, compose_run

from .protocols import ID_KEY, DocumentCallback, Optimizer, StoresPoints

logger = logging.getLogger(__name__)

SUGGESTION_ID_FIELD: Literal["adaptive_suggestion_id"] = "adaptive_suggestion_id"
ITERATION_FIELD: Literal["adaptive_iteration"] = "adaptive_iteration"
ACQUISITION_UID_FIELD: Literal["adaptive_acquisition_uid"] = "adaptive_acquisition_uid"
PARAMETERS_OBJECT_KEY: Literal["parameters"] = "parameters"
OUTCOMES_OBJECT_KEY: Literal["outcomes"] = "outcomes"
OPTIMIZER_OBJECT_KEY: Literal["optimizer"] = "optimizer"
_RESERVED_PREFIX = "adaptive_"
_BOOKKEEPING_FIELDS = (SUGGESTION_ID_FIELD, ITERATION_FIELD, ACQUISITION_UID_FIELD)

_T = TypeVar("_T")


def _synchronous(result: _T | Awaitable[_T], method: str) -> _T:
    """Return the result of an optimizer method that Bluesky's ``Configurable`` allows to be asynchronous."""
    if isinstance(result, Awaitable):
        raise TypeError(
            f"The optimizer's {method}() returned an awaitable. Optimization runs are recorded outside the RunEngine, "
            "so it must return its result directly."
        )
    return result


class StoredStep(NamedTuple):
    """What an optimizer stored for an ingested step, as returned by :func:`ingest_and_get_points`."""

    description: dict[str, DataKey] | None
    """``describe_points()`` after the step was ingested, if requested, else ``None``."""
    points: Sequence[tuple[Any, Mapping, Mapping]]
    """``get_points()`` of the step's IDs; empty if the optimizer does not store points."""


def ingest_and_get_points(optimizer: Optimizer, points: Sequence[Mapping], *, describe: bool) -> StoredStep:
    """
    Ingest evaluated points into the optimizer, then get what a :class:`~.protocols.StoresPoints` optimizer stored.

    Parameters
    ----------
    optimizer : Optimizer
        The optimizer to ingest into.
    points : Sequence[Mapping]
        The evaluated points, each with a ``"_id"``.
    describe : bool
        Whether to also get ``describe_points()`` after ingesting, as :attr:`RunRecorder.needs_description`
        requires for a run's first step.

    Returns
    -------
    StoredStep
        The description, if requested, and the stored points. Empty if the optimizer does not store points.
    """
    optimizer.ingest(points)
    if not isinstance(optimizer, StoresPoints):
        return StoredStep(None, ())
    description = dict(optimizer.describe_points()) if describe else None
    return StoredStep(description, optimizer.get_points([point[ID_KEY] for point in points]))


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

    If the optimizer implements :class:`~bluesky_adaptive.protocols.StoresPoints`, its ``describe_points()``
    after the run's first step is ingested defines the fields and their data keys, and each event holds what
    its ``get_points()`` returns for the point. Otherwise the first recorded step defines the fields, inferred
    from the suggestions and outcomes. If the optimizer is :class:`bluesky.protocols.Configurable`, its
    configuration is the descriptor's ``configuration`` under ``"optimizer"``; it is read synchronously, once,
    before the start document is sent.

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
    optimizer : Optimizer
        The optimizer whose evaluated points are recorded.

    Raises
    ------
    TypeError
        If the optimizer's ``read_configuration()`` or ``describe_configuration()`` returns an awaitable.
    """

    def __init__(self, *, callbacks: Iterable[DocumentCallback], metadata: Mapping[str, Any], optimizer: Optimizer) -> None:
        self._stores_points = isinstance(optimizer, StoresPoints)
        self._described_keys: dict[str, DataKey] | None = None
        self._configuration: dict[str, Configuration] = {}
        if isinstance(optimizer, Configurable):
            readings = _synchronous(optimizer.read_configuration(), "read_configuration")
            self._configuration[OPTIMIZER_OBJECT_KEY] = Configuration(
                data={key: reading["value"] for key, reading in readings.items()},
                timestamps={key: reading["timestamp"] for key, reading in readings.items()},
                data_keys=dict(_synchronous(optimizer.describe_configuration(), "describe_configuration")),
            )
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
    def needs_description(self) -> bool:
        """Whether the next recorded step must carry ``describe_points()``: a first step of a StoresPoints optimizer."""
        return self._stores_points and self._described_keys is None

    def record(
        self,
        iteration: int,
        acquisition_uid: Any,
        suggestions: Sequence[Mapping],
        outcomes: Sequence[Mapping],
        stored: StoredStep,
    ) -> None:
        """
        Record one evaluated step as one event per suggestion, in suggestion order.

        The first recorded step sends the descriptor. If the optimizer stores points, the first step's
        description defines the run's fields, and each event holds the values the optimizer stored for that
        suggestion; a field it stored but did not describe then is not recorded, with a warning the first time.
        Otherwise the first recorded step defines the fields, and a step that does not match them raises before
        any of its documents are sent. The outcomes must already be validated against the suggestions with
        ``utils._validate_outcomes``.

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
            The outcomes, matched to suggestions by ``"_id"``. Recorded if the optimizer does not store points.
        stored : StoredStep
            What :func:`ingest_and_get_points` returned for the step, with the description while
            :attr:`needs_description` is true. Recorded if the optimizer stores points.

        Raises
        ------
        ValueError
            If a field the optimizer describes starts with ``"adaptive_"``, or the optimizer does not store
            points and a parameter or outcome name starts with ``"adaptive_"``, a parameter and an outcome share
            a name, or a point's fields differ from the fields of the first recorded step.
        """
        described_keys = self._described_keys
        if self.needs_description:
            described_keys = cast(dict[str, DataKey], stored.description)
            reserved = sorted(key for key in described_keys if key.startswith(_RESERVED_PREFIX))
            if reserved:
                raise ValueError(
                    f"Optimizer fields must not start with {_RESERVED_PREFIX!r}, which is reserved for record fields. "
                    f"Got {reserved!r}."
                )
            self._described_keys = described_keys

        outcome_by_id = {outcome[ID_KEY]: outcome for outcome in outcomes}
        stored_by_id = {point_id: (parameters, results) for point_id, parameters, results in stored.points}
        acquisition_value = acquisition_uid if isinstance(acquisition_uid, str) else repr(acquisition_uid)
        rows: list[dict[str, Any]] = []
        for suggestion in suggestions:
            if described_keys is None:
                values = _inferred_values(suggestion, outcome_by_id[suggestion[ID_KEY]])
            else:
                parameters, results = stored_by_id[suggestion[ID_KEY]]
                stored_values = {**parameters, **results}
                undescribed = sorted(stored_values.keys() - described_keys.keys() - self._undescribed)
                if undescribed:
                    self._undescribed.update(undescribed)
                    logger.warning(
                        "The optimizer stored %r, which it did not describe after this run's first step, so this run "
                        "does not record them. Declare them before a run's first step is ingested to record them.",
                        undescribed,
                    )
                values = {key: stored_values[key] for key in described_keys if key in stored_values}
            rows.append(
                {
                    SUGGESTION_ID_FIELD: str(suggestion[ID_KEY]),
                    ITERATION_FIELD: iteration,
                    ACQUISITION_UID_FIELD: acquisition_value,
                    **values,
                }
            )
        if not rows:
            return

        fields = self._fields or set(rows[0])
        if described_keys is None:
            for row in rows:
                if set(row) != fields:
                    raise ValueError(
                        f"Every recorded point must have the fields {sorted(fields)!r}. "
                        f"Suggestion {row[SUGGESTION_ID_FIELD]!r} has {sorted(row)!r}."
                    )

        documents: list[tuple[str, Mapping[str, Any]]] = []
        compose_event = self._compose_event
        if compose_event is None:
            first_id = suggestions[0][ID_KEY]
            if described_keys is None:
                data_keys = {key: _infer_data_key(value) for key, value in rows[0].items()}
                parameter_keys = suggestions[0].keys()
            else:
                data_keys = {field: _infer_data_key(rows[0][field]) for field in _BOOKKEEPING_FIELDS}
                data_keys.update(described_keys)
                parameter_keys = stored_by_id[first_id][0].keys()
            value_keys = [key for key in data_keys if key not in _BOOKKEEPING_FIELDS]
            bundle = self._compose_descriptor(
                name="primary",
                data_keys=data_keys,
                object_keys={
                    PARAMETERS_OBJECT_KEY: [key for key in value_keys if key in parameter_keys],
                    OUTCOMES_OBJECT_KEY: [key for key in value_keys if key not in parameter_keys],
                },
                configuration=self._configuration,
            )
            compose_event = bundle.compose_event
            # The event composer validates later events against this descriptor, and consumers such as
            # TiledWriter modify the descriptor they receive.
            documents.append(("descriptor", copy.deepcopy(bundle.descriptor_doc)))
        now = time.time()
        events = [compose_event(data=row, timestamps=dict.fromkeys(row, now), time=now) for row in rows]
        # Kept once the step's events compose, since the descriptor is sent with them.
        self._compose_event = compose_event
        self._fields = fields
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
