from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from unittest.mock import MagicMock

import bluesky.plan_stubs as bps
import pytest
from bluesky.run_engine import RunEngine
from bluesky.utils import plan

from bluesky_adaptive.protocols import AcquisitionPlan, EvaluationFunction
from bluesky_adaptive.scipy import SCP, InteractiveOptimizer, Minimize, Objective, RangeDOF, Scipy, ScipyCFG

from ..conftest import MovableSignal, ReadableSignal


@plan
def noop_acquire(suggestions: Sequence[Mapping], actuators, sensors, **kwargs):
    yield from bps.null()
    return "acq-uid"


def collect_docs(agent: Scipy) -> list[tuple[str, dict]]:
    agent.callbacks.clear()
    docs: list[tuple[str, dict]] = []
    agent.subscribe(lambda name, doc: docs.append((name, dict(doc))))
    return docs


@contextmanager
def closing(agent: Scipy):
    try:
        yield agent
    finally:
        agent.optimizer.close()


def make_dofs(*specs: tuple[str, float, float], step_size: float | None = None) -> list[RangeDOF]:
    return [
        RangeDOF(actuator=MovableSignal(name=n), bounds=(lo, hi), parameter_type="float", step_size=step_size)
        for n, lo, hi in specs
    ]


def make_cfg(
    n_dofs: int = 1,
    *,
    specs: Sequence[tuple[str, float, float]] | None = None,
    bounds: tuple[float, float] = (0.0, 10.0),
    step_size: float | None = None,
    objective: str = "test_objective",
    minimize: bool = False,
    optimizer: SCP = SCP.Default,
    initial: list[float] | None = None,
    rescale: list[float] | float | None = None,
    max_iter: int | None = 15,
    eps: float | None = None,
) -> ScipyCFG:
    if specs is None:
        names = ["test_movable"] if n_dofs == 1 else [f"test_movable{i + 1}" for i in range(n_dofs)]
        specs = [(n, bounds[0], bounds[1]) for n in names]
    return ScipyCFG(
        dofs=make_dofs(*specs, step_size=step_size),
        objective=Objective(name=objective, minimize=minimize),
        optimizer=optimizer,
        initial=initial,
        rescale=rescale,
        max_iter=max_iter,
        eps=eps,
    )


def drive(opt: InteractiveOptimizer, fn, *, max_steps: int = 40) -> list[Mapping]:
    history: list[Mapping] = []
    while not opt.should_stop()[0] and len(history) < max_steps:
        batch = opt.suggest()
        history.extend(batch)
        opt.ingest([s | {opt.config.objective.name: fn(s)} for s in batch])
    return history


@pytest.fixture
def RE():
    return RunEngine({})


@pytest.fixture
def mock_evaluation_function():
    return MagicMock(spec=EvaluationFunction)


@pytest.fixture
def mock_acquisition_plan():
    return MagicMock(spec=AcquisitionPlan)


@pytest.fixture
def optimizer_prep():
    with InteractiveOptimizer(Minimize(make_cfg(2, rescale=[2.0, 3.0], eps=0.5)), timeout=1) as opt:
        yield opt


@pytest.fixture
def agent_prep(mock_evaluation_function, mock_acquisition_plan):
    with closing(Scipy([ReadableSignal("r")], make_cfg(2), mock_evaluation_function, mock_acquisition_plan, timeout=2)) as a:
        yield a


@pytest.fixture
def secoundary_agent_prep(mock_evaluation_function, mock_acquisition_plan):
    with closing(Scipy([ReadableSignal("r")], make_cfg(1), mock_evaluation_function, mock_acquisition_plan, timeout=2)) as a:
        yield a
