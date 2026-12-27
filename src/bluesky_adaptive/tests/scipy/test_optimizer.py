from unittest.mock import MagicMock

import numpy as np
import pytest
from scipy.optimize import OptimizeResult, rosen

from bluesky_adaptive.ax import Objective, RangeDOF
from bluesky_adaptive.protocols import ID_KEY, AcquisitionPlan, EvaluationFunction
from bluesky_adaptive.scipy.configs import SCP, ScipyCFG
from bluesky_adaptive.scipy.inverter import InteractiveOptimizer
from bluesky_adaptive.scipy.normalizers import SHGO, DualAnnealing, InnerOptimizer, Minimize, ScipyResult

from ..conftest import MovableSignal


@pytest.fixture(scope="function")
def mock_evaluation_function():
    return MagicMock(spec=EvaluationFunction)


@pytest.fixture(scope="function")
def mock_acquisition_plan():
    return MagicMock(spec=AcquisitionPlan)


@pytest.fixture(scope="function")
def optimizer_prep():
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)
    config = ScipyCFG(dofs=[dof1, dof2], objective=objective, threads=4, rescale=[2.0, 3.0], eps=0.5)
    inner = Minimize(config)
    return InteractiveOptimizer(inner, timeout=1)


# ============================================================================
# PHASE 2: Optimizer Algorithm Variations Tests
# ============================================================================


@pytest.mark.parametrize("optimizer", list(SCP)[:10])
def test_scipy_optimizer_algorithms(mock_evaluation_function, mock_acquisition_plan, optimizer):
    """Test ScipyOptimizer with different SCP algorithms."""
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof1, dof2],
        objective=objective,
        optimizer=optimizer,
        max_iter=10,
    )

    inner = Minimize(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    assert opt._active is not None
    opt.close()


def test_scipy_optimizer_bfgs_specific(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer explicitly with BFGS."""
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof1, dof2],
        objective=objective,
        optimizer=SCP.BFGS,
        max_iter=10,
    )

    inner = Minimize(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    assert opt.final is None  # No optimization run yet
    opt.close()


def test_scipy_optimizer_dual_annealing_specific(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer explicitly with Dual_Annealing."""
    movable = MovableSignal(name="test_movable")
    dof = RangeDOF(actuator=movable, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof],
        objective=objective,
        optimizer=SCP.DUAL_ANNEALING,
    )

    inner = DualAnnealing(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    assert opt.final is None  # No optimization run yet
    opt.close()


def test_scipy_optimizer_SHGO_specific(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer explicitly with Dual_Annealing."""
    movable = MovableSignal(name="test_movable")
    dof = RangeDOF(actuator=movable, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof],
        objective=objective,
        optimizer=SCP.SHGO,
    )

    inner = SHGO(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    assert opt.final is None  # No optimization run yet
    opt.close()


def test_scipy_optimizer_threads_none(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer with threads=None (no parallelization)."""
    movable = MovableSignal(name="test_movable")
    dof = RangeDOF(actuator=movable, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof],
        objective=objective,
        threads=None,
    )

    inner = Minimize(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    assert opt._thread_pool is None  # No thread pool when threads=None
    opt.close()


def test_scipy_optimizer_threads_multiple(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer with multiple threads."""
    movable = MovableSignal(name="test_movable")
    dof = RangeDOF(actuator=movable, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof],
        objective=objective,
        threads=2,
    )

    inner = Minimize(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    # Configuration accepted
    opt.close()


def _rosenbrock_optimizer(optimizer: SCP, max_iter: int) -> InteractiveOptimizer:
    dofs = [RangeDOF(actuator=MovableSignal(name=name), bounds=(-5, 5), parameter_type="float") for name in ("x1", "x2")]
    objective = Objective(name="rosenbrock", minimize=True)
    config = ScipyCFG(dofs=dofs, objective=objective, optimizer=optimizer, initial=[-1.2, 1.0], max_iter=max_iter)
    return InteractiveOptimizer(Minimize(config), timeout=5)


def _measure_until_scipy_stops(opt: InteractiveOptimizer) -> None:
    """Ingest the Rosenbrock value of every point scipy requests until it stops."""
    try:
        with pytest.raises(RuntimeError, match="reached convergence"):
            for _ in range(2_000):
                for point in opt.suggest(1):
                    x = np.array([point["x1"], point["x2"]])
                    opt.ingest([{ID_KEY: point[ID_KEY], "rosenbrock": rosen(x)}])
    finally:
        opt.close()


@pytest.mark.parametrize("optimizer", [SCP.NELDER_MEAD, SCP.LBFGS, SCP.TRUST_CONSTR])
def test_max_iter_stops_scipy_after_that_many_iterations(optimizer):
    """Each method needs over 30 iterations to minimize Rosenbrock from (-1.2, 1), so max_iter stops it first."""
    opt = _rosenbrock_optimizer(optimizer, max_iter=3)
    _measure_until_scipy_stops(opt)
    assert opt.final.nit == 3


# ============================================================================
# PHASE 3: Rescaling & Parameter Handling Tests
# ============================================================================


def test_rescaling_suggest_output(optimizer_prep):
    """Test suggest() respects rescaling (scaled input → unscaled output)."""
    suggestions = optimizer_prep.suggest(1)
    assert len(suggestions) == 1

    # Suggested values should be in original (unscaled) space
    # Bounds are (0, 10), so suggestions should be in [0, 10]
    assert 0 <= suggestions[0]["test_movable1"] <= 10
    assert 0 <= suggestions[0]["test_movable2"] <= 10
    optimizer_prep.close()


def test_rescaling_ingest_parameters(optimizer_prep):
    """Test ingest() processes scaled parameters correctly."""
    # Suggest first
    optimizer_prep.suggest(1)
    # Ingest with outcome
    optimizer_prep.ingest([{"test_movable1": 2.5, "test_movable2": 5.0, "test_objective": 0.8, ID_KEY: 0}])
    optimizer_prep.close()


def test_get_best_points_scaling(optimizer_prep):
    """Test get_best_points() with scaling works (verify basic structure)."""
    # Set final result manually (simulate completed optimization)
    optimizer_prep.final = ScipyResult(
        x=[2.5, 3.0],  # Scaled values
        fun=0.85,
        nit=15,
        status=0,
    )

    best = optimizer_prep.get_best_points()
    assert isinstance(best, list)
    assert len(best) == 3  # (trial_idx, params_dict, metrics_dict)
    assert best[0] == 14  # nit - 1
    assert "test_movable1" in best[1]
    assert "test_movable2" in best[1]
    optimizer_prep.close()


# ============================================================================
# PHASE 4: Error Handling & Validation Tests
# ============================================================================


def test_scipy_optimizer_internal_startup_error(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer passes error from scipy internal (optimizer not defined)"""
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof1, dof2],
        objective=objective,
        max_iter=10,
    )
    inner = InnerOptimizer(config)
    with pytest.raises(NotImplementedError):
        InteractiveOptimizer(inner, timeout=1)


def test_scipy_optimizer_internal_runtime_error(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer passes error from scipy internal (optimizer raises operational error)"""
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof1, dof2],
        objective=objective,
        max_iter=10,
    )

    class ErrFun(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult | OptimizeResult:
            cost([1, 2])
            raise RuntimeError("This should be caught by main thread")

    inner = ErrFun(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    with pytest.raises(RuntimeError):
        sg = opt.suggest()
        opt.ingest([sg[0] | {objective.name: -1}])
        opt.suggest()


def test_ingest_raises_on_unknown_id(optimizer_prep):
    """Test ingest() raises ValueError when ID not in _active requests."""
    # Try to ingest with unknown ID
    with pytest.raises(ValueError, match="optimizer did not expect to receive an update"):
        optimizer_prep.ingest([{"test_movable1": 5.0, "test_movable2": 5.0, "test_objective": 0.5, ID_KEY: 999}])

    optimizer_prep.close()


def test_ingest_force_resiliance_skips_unknown_id(optimizer_prep):
    """Test ingest() with force_resiliance=True skips unknown IDs."""
    # Enable resiliance
    optimizer_prep.force_resiliance = True

    # This should NOT raise (unknown IDs are skipped)
    optimizer_prep.ingest([{"test_movable1": 5.0, "test_movable2": 5.0, "test_objective": 0.5, ID_KEY: 999}])

    optimizer_prep.close()


def test_ingest_missing_objective_name(optimizer_prep):
    """Test ingest() raises ValueError if objective name missing from data."""
    # Suggest first to create an active request
    optimizer_prep.suggest(1)

    # Try to ingest without objective value
    with pytest.raises(KeyError):
        optimizer_prep.ingest([{"test_movable1": 5.0, "test_movable2": 5.0, ID_KEY: 0}])  # Missing "test_objective"

    optimizer_prep.close()


def test_optimizer_close_cancels_futures(optimizer_prep):
    """Test ScipyOptimizer.close() cancels all active futures."""
    # Suggest to create active futures
    optimizer_prep.suggest(2)
    active_count = len(optimizer_prep._active)
    assert active_count > 0

    # Close should cancel all futures
    optimizer_prep.close()
    # All futures should now have exceptions set
    for future_wrapper in optimizer_prep._active.values():
        assert future_wrapper.future.done()


def test_suggest_before_optimization(optimizer_prep):
    """Test suggest() before any optimization returns expected state."""
    # Suggest before any ingest
    suggestions = optimizer_prep.suggest(1)
    assert len(suggestions) == 1
    assert "_id" in suggestions[0]
    optimizer_prep.close()


# ============================================================================
# PHASE 6: State Management & Context Manager Tests
# ============================================================================


def test_scipy_optimizer_context_manager(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer context manager protocol (__enter__/__exit__)."""
    movable = MovableSignal(name="test_movable")
    dof = RangeDOF(actuator=movable, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(dofs=[dof], objective=objective)

    inner = Minimize(config)
    with InteractiveOptimizer(inner, timeout=1) as opt:
        assert opt is not None
        suggestions = opt.suggest(1)
        assert len(suggestions) == 1


def test_scipy_optimizer_session_reinit(mock_evaluation_function, mock_acquisition_plan):
    """Test ScipyOptimizer.session() reinitializes state."""
    movable = MovableSignal(name="test_movable")
    dof = RangeDOF(actuator=movable, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(dofs=[dof], objective=objective)

    inner = Minimize(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    opt.suggest(1)

    # Call session to reinitialize
    opt.session(config, timeout=1)
    # State should be reset
    assert opt._increment == 1
    assert len(opt._active) == 1
    opt.close()


def test_get_best_points_intermediate_only(optimizer_prep):
    """Test get_best_points() with only intermediate results (final=None)."""
    # Set intermediate result manually (simulate partway through optimization)
    optimizer_prep.intermediate = ScipyResult(
        x=[5.0, -5.0],
        fun=0.7,
        nit=5,
        status=0,
    )

    best = optimizer_prep.get_best_points()
    assert len(best) == 3
    assert best[0] == 4  # nit - 1
    optimizer_prep.close()


def test_get_best_points_final_preferred(optimizer_prep):
    """Test get_best_points() prefers final over intermediate."""
    # Set both intermediate and final
    optimizer_prep.intermediate = ScipyResult(
        x=[5.0, -5.0],
        fun=0.7,
        nit=5,
        status=0,
    )
    optimizer_prep.final = ScipyResult(
        x=[7.0, -5.0],
        fun=-0.9,  # SciPy minimizes the negated objective
        nit=10,
        status=0,
    )

    best = optimizer_prep.get_best_points()
    # best[2] is a dict with objective as key; get the first (only) value
    objective_value = list(best[2].values())[0]
    assert objective_value == 0.9  # Uses final result
    optimizer_prep.close()


def test_get_best_points_no_optimization_raises(optimizer_prep):
    """Test get_best_points() raises ValueError if no optimization run."""
    # No optimization run: both intermediate and final are None
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        optimizer_prep.get_best_points()

    optimizer_prep.close()


def test_callback_updates():
    """Test ScipyOptimizer recovers optimization reporting from optimizer"""
    movable1 = MovableSignal(name="test_movable1")
    movable2 = MovableSignal(name="test_movable2")
    dof1 = RangeDOF(actuator=movable1, bounds=(0, 10), parameter_type="float")
    dof2 = RangeDOF(actuator=movable2, bounds=(0, 10), parameter_type="float")
    objective = Objective(name="test_objective", minimize=False)

    config = ScipyCFG(
        dofs=[dof1, dof2],
        objective=objective,
        max_iter=10,
    )

    first = ScipyResult([1, 1], 1, nit=99)
    best = ScipyResult([1, 1], 0, nit=99)
    worst = ScipyResult([1, 1], 2, nit=99)

    class CallbackFun(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult | OptimizeResult:
            callback(first)
            cost([1, 1])
            callback(best)
            cost([1, 1])
            callback(worst)
            cost([1, 1])

    inner = CallbackFun(config)
    opt = InteractiveOptimizer(inner, timeout=1)
    assert opt.intermediate is first
    opt.ingest([opt.suggest()[0] | {objective.name: -1}])
    opt.ingest([opt.suggest()[0] | {objective.name: -1}])
    opt.ingest([opt.suggest()[0] | {objective.name: -1}])
    assert opt.intermediate is best  # make sure it only keeps the best
    opt.close()


@pytest.mark.parametrize("minimize, sign", [(True, 1), (False, -1)])
@pytest.mark.parametrize("wrapper, algorithm", [(Minimize, SCP.NELDER_MEAD), (SHGO, SCP.Default)])
def test_scipy_optimizer_follows_objective_direction(minimize, sign, wrapper, algorithm):
    """The optimum at x=3 is found, and reported with its own sign, in both directions."""
    dof = RangeDOF(actuator=MovableSignal(name="x"), bounds=(0, 10), parameter_type="float")
    config = ScipyCFG(
        dofs=[dof],
        objective=Objective(name="y", minimize=minimize),
        optimizer=algorithm,
        initial=[5.0],
        max_iter=100,
    )
    with InteractiveOptimizer(wrapper(config), timeout=5) as opt:
        for _ in range(500):
            try:
                points = opt.suggest(1)
            except RuntimeError:  # raised once SciPy has converged
                break
            opt.ingest([{ID_KEY: p[ID_KEY], "y": sign * ((p["x"] - 3) ** 2 + 1)} for p in points])
        _, parameters, outcomes = opt.get_best_points()

    assert parameters["x"] == pytest.approx(3, abs=1e-2)
    assert outcomes["y"] == pytest.approx(sign, abs=1e-3)
