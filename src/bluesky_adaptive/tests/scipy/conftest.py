from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from scipy.optimize import OptimizeResult, rosen

from bluesky_adaptive.protocols import ID_KEY, AcquisitionPlan, EvaluationFunction
from bluesky_adaptive.scipy.configs import SCP, Objective, RangeDOF, ScipyCFG
from bluesky_adaptive.scipy.inverter import InteractiveOptimizer
from bluesky_adaptive.scipy.normalizers import InnerOptimizer, Minimize, ScipyResult
from bluesky_adaptive.scipy.scipy import Scipy

from ..conftest import MovableSignal, ReadableSignal


@pytest.fixture(scope="function")
def mock_evaluation_function():
    return MagicMock(spec=EvaluationFunction)


@pytest.fixture(scope="function")
def mock_acquisition_plan():
    return MagicMock(spec=AcquisitionPlan)


@pytest.fixture(scope="function")
def system_components():
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    readable = ReadableSignal(name="test_readable")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)
    return ([movable1, movable2], [readable], [dof1, dof2], objective)


@pytest.fixture(scope="function")
def optimizer_prep(system_components):
    movables, readables, dofs, objective = system_components
    config = ScipyCFG(dofs=dofs, objective=objective, rescale=[2.0, 3.0], eps=0.05)
    inner = Minimize(config)
    return InteractiveOptimizer(inner, timeout=1)


@pytest.fixture(scope="function")
def agent_prep(system_components, mock_evaluation_function, mock_acquisition_plan):
    movables, readables, dofs, objective = system_components
    config = ScipyCFG(dofs=dofs, objective=objective, eps=0.05)
    agent = Scipy(
        sensors=readables,
        config=config,
        evaluation_function=mock_evaluation_function,
        acquisition_plan=mock_acquisition_plan,
        name="test_experiment",
        timeout=5,
    )
    return agent


@pytest.fixture(scope="function")
def secoundary_agent_prep(system_components, mock_evaluation_function, mock_acquisition_plan):
    movables, readables, dofs, objective = system_components
    config = ScipyCFG(dofs=dofs[:1], objective=objective, eps=0.05, max_iter=2)
    agent = Scipy(
        sensors=readables,
        config=config,
        evaluation_function=mock_evaluation_function,
        acquisition_plan=mock_acquisition_plan,
        timeout=5,
    )
    return agent


@pytest.fixture(scope="function")
def fake_optimizer(system_components):
    movables, readables, dofs, objective = system_components
    config = ScipyCFG(
        dofs=dofs,
        objective=objective,
        rescale=[2.0, 3.0],
        max_iter=10,
    )

    first = ScipyResult([1, 1], 1, nit=97)
    best = ScipyResult([1, 2], 0, nit=98)
    worst = ScipyResult([1, 3], 2, nit=99)

    class CallbackFun(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult | OptimizeResult:
            callback(first)
            if kws and (workers := kws.get("workers")):
                workers(cost, [[9 + x, 9 * x] for x in range(3)])
            else:
                cost([9, 9])
            callback(best)
            cost([9, 8])
            callback(worst)
            cost([9, 8])
            return worst

    return CallbackFun(config), (first, best, worst)


def _parabola(suggestion):
    return 1 + 0.05 * (suggestion.get("test_movable1", 0) - 2) ** 2 + (suggestion.get("test_movable2", 0) - 1) ** 2


def _drive_until_finished(opt, fun: Callable[[dict[str, Any]], float] = _parabola):
    for _ in range(100):
        if opt.should_stop()[0]:
            break
        suggestions = opt.suggest()
        opt.ingest([{ID_KEY: sugg[ID_KEY], "test_objective": fun(sugg)} for sugg in suggestions])


def _rosenbrock_optimizer(optimizer: SCP, max_iter: int) -> InteractiveOptimizer:
    dofs = [RangeDOF(actuator=MovableSignal(name=name), bounds=(-5, 5), parameter_type="float") for name in ("x1", "x2")]
    objective = Objective(name="rosenbrock", minimize=True)
    config = ScipyCFG(dofs=dofs, objective=objective, optimizer=optimizer, initial=[-1.2, 1.0], max_iter=max_iter)
    return InteractiveOptimizer(Minimize(config), timeout=5)


def _measure_until_scipy_stops(opt: InteractiveOptimizer) -> None:
    """Ingest the Rosenbrock value of every point scipy requests until it stops."""
    with opt, pytest.raises(RuntimeError, match="reached convergence"):
        for _ in range(2_000):
            for point in opt.suggest(1):
                x = np.array([point["x1"], point["x2"]])
                opt.ingest([{ID_KEY: point[ID_KEY], "rosenbrock": rosen(x)}])
