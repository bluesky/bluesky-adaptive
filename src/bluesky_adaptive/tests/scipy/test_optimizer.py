import pytest
from scipy.optimize import OptimizeResult

from bluesky_adaptive.protocols import ID_KEY
from bluesky_adaptive.scipy.configs import SCP, Objective, RangeDOF, ScipyCFG
from bluesky_adaptive.scipy.inverter import InteractiveOptimizer
from bluesky_adaptive.scipy.normalizers import SHGO, DualAnnealing, InnerOptimizer, Minimize, ScipyResult

from ..conftest import MovableSignal
from .conftest import _drive_until_finished, _measure_until_scipy_stops, _parabola, _rosenbrock_optimizer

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
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        opt.get_best_points()  # No optimization run yet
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
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        opt.get_best_points()  # No optimization run yet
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
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        opt.get_best_points()  # No optimization run yet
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
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        opt.get_best_points()  # No optimization run yet
    opt.close()


@pytest.mark.parametrize("optimizer", [SCP.NELDER_MEAD, SCP.LBFGS, SCP.TRUST_CONSTR])
def test_max_iter_stops_scipy_after_that_many_iterations(optimizer):
    """Each method needs over 30 iterations to minimize Rosenbrock from (-1.2, 1), so max_iter stops it first."""
    opt = _rosenbrock_optimizer(optimizer, max_iter=2)
    _measure_until_scipy_stops(opt)
    assert opt.get_best_points()[0][0] < 15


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
    optimizer_prep.FORCE_RESILIANCE = True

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
    """
    Test ScipyOptimizer.close() cancels all active futures.

    Very important so crosses the _private boundary.
    """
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
        assert len(suggestions) >= 1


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
    # State should not be reset
    assert opt._increment == 1
    assert len(opt._active) == 1
    opt.close()


def test_get_best_points_scaling(system_components, fake_optimizer):
    """Test get_best_points() with scaling works (verify basic structure)."""
    # prepped optimizer uses scaling with vector [2,3]
    movables, readables, dofs, objective = system_components
    inner, callbacks = fake_optimizer
    first, best, worst = callbacks

    with InteractiveOptimizer(inner, timeout=1) as opt:
        b = opt.get_best_points()[0]
        params = b[1]
        print(params)

        assert abs(params[dofs[0].name] - 2 * first.x[0]) < 0.1
        assert abs(params[dofs[1].name] - 3 * first.x[1]) < 0.1

        suggestions = opt.suggest()
        print(suggestions)
        opt.ingest([{objective.name: 10000, ID_KEY: sugg[ID_KEY]} for sugg in suggestions])
        suggestions = opt.suggest()
        print(suggestions)
        b = opt.get_best_points()[0]
        params = b[1]
        print(params)

        assert abs(params[dofs[0].name] - 2 * best.x[0]) < 0.1
        assert abs(params[dofs[1].name] - 3 * best.x[1]) < 0.1


def test_get_best_points_intermediate_only(system_components, fake_optimizer):
    """Test get_best_points() with only intermediate results (final=None)."""
    # Set intermediate result manually (simulate partway through optimization)
    movables, readables, dofs, objective = system_components
    inner, callbacks = fake_optimizer

    with InteractiveOptimizer(inner, timeout=1) as opt:
        curr = opt.get_best_points()[0]
        assert curr[0] == 97
        assert len(curr) == 3


def test_get_best_points_final_preferred(system_components, fake_optimizer):
    """
    Test get_best_points() prefers final over intermediate.

    return value take priority as that is exactly what is reported as optimal, no implicit comparision to inner's tracking
    so worst is whats reported and accepted as optimal."""
    movables, readables, dofs, objective = system_components
    inner, callbacks = fake_optimizer
    first, best, worst = callbacks

    with InteractiveOptimizer(inner, timeout=1) as opt:
        _drive_until_finished(opt, _parabola)
        final = opt.get_best_points()[0]
        objective_value = final[2][objective.name]
        assert abs(objective_value - worst.fun) < 1e-6  # Uses final result


def test_get_best_points_no_optimization_raises(optimizer_prep):
    """Test get_best_points() raises ValueError if no optimization run."""
    # No optimization run: both intermediate and final are None
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        optimizer_prep.get_best_points()

    optimizer_prep.close()


def test_callback_updates(system_components, fake_optimizer):
    """Test ScipyOptimizer recovers optimization reporting from optimizer"""
    movables, readables, dofs, objective = system_components
    inner, callbacks = fake_optimizer
    first, best, worst = callbacks

    with InteractiveOptimizer(inner, timeout=1) as opt:
        for cb in (first, best, best):
            suggestions = opt.suggest()
            curr = opt.get_best_points()[0]
            assert curr[0] == cb.nit
            opt.ingest([sugg | {objective.name: -1} for sugg in suggestions])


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
        _, parameters, outcomes = opt.get_best_points()[0]

    assert parameters["x"] == pytest.approx(3, abs=1e-2)
    assert outcomes["y"] == pytest.approx(sign, abs=1e-3)
