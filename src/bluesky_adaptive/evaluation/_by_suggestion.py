"""Split the "primary" events of acquisition runs by suggestion ID."""

from collections.abc import Hashable, Mapping, Sequence
from typing import Any

from numpy.typing import NDArray

from ..plans import ACQUISITION_ORDER_KEY


def validate_events_per_suggestion(events_per_suggestion: int | None) -> None:
    """Check that ``events_per_suggestion`` is a positive integer or None.

    Parameters
    ----------
    events_per_suggestion : int | None
        Number of consecutive ``"primary"`` events that belong to each suggestion, or None for one event per
        suggestion with each value a single reading.

    Raises
    ------
    TypeError
        If ``events_per_suggestion`` is not an integer, e.g. a float or bool.
    ValueError
        If ``events_per_suggestion`` is less than 1.
    """
    if events_per_suggestion is None:
        return
    message = f"events_per_suggestion must be a positive integer or None, got {events_per_suggestion!r}."
    # bool is an int subclass; reject it so True isn't read as a count of 1.
    if isinstance(events_per_suggestion, bool) or not isinstance(events_per_suggestion, int):
        raise TypeError(message)
    if events_per_suggestion < 1:
        raise ValueError(message)


def check_event_count(
    uid: str,
    acquisition_order: Sequence[Hashable],
    n_events: int,
    events_per_suggestion: int | None,
    *,
    data_key: str | None = None,
) -> None:
    """Check that a run recorded the expected number of ``"primary"`` events for its suggestion IDs.

    Parameters
    ----------
    uid : str
        UID of the run.
    acquisition_order : Sequence[Hashable]
        The run's suggestion IDs in acquisition order.
    n_events : int
        Number of ``"primary"`` events the run recorded.
    events_per_suggestion : int | None
        Number of consecutive ``"primary"`` events that belong to each suggestion, or None for one.
    data_key : str | None, optional
        Data key whose events ``n_events`` counts, named in the error message. Default is None: all of the run's
        events.

    Raises
    ------
    ValueError
        If ``n_events`` differs from the number of suggestion IDs times ``events_per_suggestion`` (1 when None).
    """
    per_suggestion = 1 if events_per_suggestion is None else events_per_suggestion
    expected = len(acquisition_order) * per_suggestion
    if n_events == expected:
        return
    found = f"{n_events} 'primary' events" if data_key is None else f"{n_events} 'primary' events for data key {data_key!r}"
    message = (
        f"Run {uid!r} recorded {found}, but expected {expected}: {per_suggestion} per suggestion for the "
        f"{len(acquisition_order)} suggestion IDs in start['bluesky-adaptive'][{ACQUISITION_ORDER_KEY!r}]."
    )
    if events_per_suggestion is None:
        message += " To read runs with several events per suggestion, pass events_per_suggestion."
    raise ValueError(message)


def stack_by_suggestion(
    acquisition_order: Sequence[Hashable], columns: Mapping[str, NDArray[Any]], events_per_suggestion: int
) -> dict[Hashable, dict[str, NDArray[Any]]]:
    """Split each data key's values into consecutive blocks of ``events_per_suggestion`` events, one per suggestion.

    Parameters
    ----------
    acquisition_order : Sequence[Hashable]
        The run's suggestion IDs in acquisition order.
    columns : Mapping[str, NDArray[Any]]
        Each data key's values for all of the run's ``"primary"`` events, in event order. Each has
        ``len(acquisition_order) * events_per_suggestion`` rows, as :func:`check_event_count` checks.
    events_per_suggestion : int
        Number of consecutive events that belong to each suggestion.

    Returns
    -------
    dict[Hashable, dict[str, NDArray[Any]]]
        Each suggestion's events as a mapping of data key to an array of shape ``(events_per_suggestion, *shape)``,
        where ``shape`` is the data key's shape, keyed by suggestion ID in acquisition order.
    """
    # Reshaping a contiguous column returns a view, so no event data is copied.
    blocks = {
        key: column.reshape(len(acquisition_order), events_per_suggestion, *column.shape[1:])
        for key, column in columns.items()
    }
    return {
        suggestion_id: {key: block[index] for key, block in blocks.items()}
        for index, suggestion_id in enumerate(acquisition_order)
    }
