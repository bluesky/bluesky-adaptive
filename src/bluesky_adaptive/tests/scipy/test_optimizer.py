import time

import numpy as np
import pytest
from scipy.optimize import OptimizeResult, rosen

from bluesky_adaptive.protocols import ID_KEY, Optimizer, SupportsStoppingCriteria
from bluesky_adaptive.scipy import SCP, SHGO, DualAnnealing, InteractiveOptimizer, Minimize
from bluesky_adaptive.scipy.configs import Objective, RangeDOF, ScipyCFG
from bluesky_adaptive.scipy.normalizers import InnerOptimizer, ScipyResult
from bluesky_adaptive.tests.conftest import MovableSignal

from .conftest import make_cfg


@pytest.mark.parametrize("optimizer", list(SCP)[:10])
def test_scipy_optimizer_algorithms(optimizer: SCP):
    with InteractiveOptimizer(Minimize(make_cfg(2, optimizer=optimizer, max_iter=10)), timeout=1) as opt:
        assert isinstance(opt, (Optimizer, SupportsStoppingCriteria))
        assert not opt.should_stop()[0]
        assert len(opt.suggest(1)) == 1


def test_scipy_optimizer_bfgs_specific():
    with InteractiveOptimizer(Minimize(make_cfg(2, optimizer=SCP.BFGS, max_iter=10)), timeout=1) as opt:
        assert not opt.should_stop()[0]
        with pytest.raises(ValueError, match="no optimization epoch"):
            opt.get_best_points()


def test_scipy_optimizer_dual_annealing_specific():
    with InteractiveOptimizer(DualAnnealing(make_cfg(1, optimizer=SCP.DUAL_ANNEALING)), timeout=1) as opt:
        assert not opt.should_stop()[0]
        assert 0.0 <= opt.suggest(1)[0]["test_movable"] <= 10.0


def test_scipy_optimizer_SHGO_specific():
    with InteractiveOptimizer(SHGO(make_cfg(1, optimizer=SCP.SHGO)), timeout=1) as opt:
        assert not opt.should_stop()[0]
        assert 0.0 <= opt.suggest(1)[0]["test_movable"] <= 10.0


def test_rescaling_suggest_output(optimizer_prep: InteractiveOptimizer):
    s0 = optimizer_prep.suggest(1)[0]
    assert (s0["test_movable1"], s0["test_movable2"]) == pytest.approx((5.0, 5.0), abs=1e-6)
    optimizer_prep.ingest([s0 | {"test_objective": 0.8}])
    fd = optimizer_prep.suggest(2)
    assert (fd[0]["test_movable1"], fd[0]["test_movable2"]) == pytest.approx((6.0, 5.0), abs=1e-6)
    assert (fd[1]["test_movable1"], fd[1]["test_movable2"]) == pytest.approx((5.0, 6.5), abs=1e-6)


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


def test_rescaling_ingest_parameters(optimizer_prep):
    """Test ingest() processes scaled parameters correctly."""
    # Suggest first
    optimizer_prep.suggest(1)
    optimizer_prep.ingest([{"test_movable1": 2.5, "test_movable2": 5.0, "test_objective": 0.8, ID_KEY: 0}])


def test_get_best_points_scaling():
    class ScaledPoint(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            return ScipyResult(x=[2.5, 3.0], fun=cost([2.5, 3.0]), nit=15, status=0)

    with InteractiveOptimizer(ScaledPoint(make_cfg(2, rescale=[2.0, 3.0], eps=0.5)), timeout=1) as opt:
        s0 = opt.suggest(1)[0]
        opt.ingest([s0 | {"test_objective": 0.85}])
        assert opt.should_stop()[0]
        trial_id, params, metrics = opt.get_best_points()[0]
        assert trial_id == s0[ID_KEY] == 0
        assert (params["test_movable1"], params["test_movable2"]) == pytest.approx((5.0, 9.0), abs=1e-6)
        assert metrics["test_objective"] == pytest.approx(0.85)


def test_scipy_optimizer_internal_startup_error():
    with pytest.raises(NotImplementedError):
        InteractiveOptimizer(InnerOptimizer(make_cfg(2)), timeout=1)


def test_scipy_optimizer_internal_runtime_error():
    class ErrFun(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult | OptimizeResult:
            cost([1.0, 2.0])
            raise RuntimeError("This should be caught by main thread")

    with InteractiveOptimizer(ErrFun(make_cfg(2)), timeout=1) as opt:
        sg = opt.suggest(1)
        opt.ingest([sg[0] | {"test_objective": -1.0}])
        with pytest.raises(RuntimeError, match="caught by main thread"):
            opt.suggest(1)


def test_ingest_raises_on_unknown_id(optimizer_prep: InteractiveOptimizer):
    with pytest.raises(ValueError, match="optimizer did not expect to receive an update"):
        optimizer_prep.ingest([{"test_movable1": 5.0, "test_movable2": 5.0, "test_objective": 0.5, ID_KEY: 999}])


def test_ingest_force_resiliance_skips_unknown_id(optimizer_prep: InteractiveOptimizer):
    optimizer_prep.FORCE_RESILIANCE = True
    optimizer_prep.ingest([{"test_movable1": 5.0, "test_movable2": 5.0, "test_objective": 0.5, ID_KEY: 999}])


def test_ingest_missing_objective_name(optimizer_prep: InteractiveOptimizer):
    optimizer_prep.suggest(1)
    with pytest.raises(KeyError):
        optimizer_prep.ingest([{"test_movable1": 5.0, "test_movable2": 5.0, ID_KEY: 0}])


def test_optimizer_close_cancels_futures():
    class QueuedBatch(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            vals = kws["workers"](cost, [[1.0], [2.0], [3.0]])
            return ScipyResult([1.0], vals[0], nit=1)

    t0 = time.perf_counter()
    opt = InteractiveOptimizer(QueuedBatch(make_cfg(1)), timeout=10)
    taken = opt.suggest(1)[0]
    opt.close()
    assert time.perf_counter() - t0 < 1.0
    with pytest.raises(ValueError, match="did not expect"):
        opt.ingest([taken | {"test_objective": 1.0}])


def test_suggest_before_optimization(optimizer_prep: InteractiveOptimizer):
    suggestions = optimizer_prep.suggest(1)
    assert len(suggestions) == 1 and ID_KEY in suggestions[0]


def test_scipy_optimizer_context_manager():
    with InteractiveOptimizer(Minimize(make_cfg(1)), timeout=1) as opt:
        suggestions = opt.suggest(1)
        assert len(suggestions) == 1
    with pytest.raises(ValueError, match="did not expect"):
        opt.ingest([suggestions[0] | {"test_objective": 1.0}])


def test_scipy_optimizer_session_reinit():
    opt = InteractiveOptimizer(Minimize(make_cfg(1, initial=[8.0], eps=0.05)), timeout=1)
    with opt:
        s0 = opt.suggest(1)[0]
        opt.ingest([s0 | {"test_objective": 25.0}])
        s1 = opt.suggest(1)[0]
    with opt.session(timeout=1):
        s2 = opt.suggest(1)[0]
    assert s0["test_movable"] == pytest.approx(8.0, abs=1e-6)
    assert s2["test_movable"] == pytest.approx(8.0, abs=1e-6)
    assert [s0[ID_KEY], s1[ID_KEY], s2[ID_KEY]] == [0, 1, 2]


def test_get_best_points_intermediate_only():
    class MidEpoch(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            callback(ScipyResult(x=[4.0], fun=0.7, nit=5, status=0))
            return ScipyResult(x=[4.0], fun=cost([4.0]), nit=5, status=0)

    with InteractiveOptimizer(MidEpoch(make_cfg(1, minimize=True)), timeout=1) as opt:
        _, params, metrics = opt.get_best_points()[0]
        assert params["test_movable"] == pytest.approx(4.0, abs=1e-6)
        assert metrics["test_objective"] == pytest.approx(0.7)


def test_get_best_points_final_preferred():
    class EpochThenFinal(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            cost([5.0])
            callback(ScipyResult(x=[5.0], fun=-0.7, nit=5, status=0))
            return ScipyResult(x=[7.0], fun=cost([7.0]), nit=10, status=0)

    with InteractiveOptimizer(EpochThenFinal(make_cfg(1, minimize=False)), timeout=1) as opt:
        opt.ingest([opt.suggest(1)[0] | {"test_objective": 0.7}])
        s1 = opt.suggest(1)[0]
        opt.ingest([s1 | {"test_objective": 0.9}])
        assert opt.should_stop()[0]
        trial_id, params, metrics = opt.get_best_points()[0]
        assert trial_id == s1[ID_KEY] == 1
        assert params["test_movable"] == pytest.approx(7.0, abs=1e-6)
        assert metrics["test_objective"] == pytest.approx(0.9)


def test_get_best_points_no_optimization_raises(optimizer_prep: InteractiveOptimizer):
    with pytest.raises(ValueError, match="no optimization epoch has been recorded"):
        optimizer_prep.get_best_points()


def test_callback_updates():
    class CallbackFun(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            callback(ScipyResult([2.0, 2.0], 1.0, nit=99))
            cost([2.0, 2.0])
            callback(ScipyResult([3.0, 3.0], 0.0, nit=99))
            cost([3.0, 3.0])
            callback(ScipyResult([4.0, 4.0], 2.0, nit=99))
            cost([4.0, 4.0])
            return ScipyResult([4.0, 4.0], 2.0, nit=99)

    with InteractiveOptimizer(CallbackFun(make_cfg(2, minimize=True)), timeout=1) as opt:
        for _ in range(3):
            opt.ingest([opt.suggest(1)[0] | {"test_objective": 1.0}])
        assert opt.get_best_points()[0][1]["test_movable1"] == pytest.approx(3.0, abs=1e-6)
