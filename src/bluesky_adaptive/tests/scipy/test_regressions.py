import time
import warnings

import pytest
from bluesky.run_engine import RunEngine

from bluesky_adaptive.plans import optimize
from bluesky_adaptive.protocols import ID_KEY, OptimizationProblem
from bluesky_adaptive.scipy import SCP, InteractiveOptimizer, Minimize, RangeDOF, Scipy
from bluesky_adaptive.scipy.normalizers import InnerOptimizer, ScipyResult

from ..conftest import MovableSignal, ReadableSignal
from .conftest import closing, collect_docs, drive, make_cfg, noop_acquire


def _cfg_1d(**kw):
    return make_cfg(specs=[("x0", *kw.pop("bounds", (0.0, 10.0)))], objective="y", minimize=kw.pop("minimize", True), **kw)


@pytest.mark.parametrize(("method", "eps"), [(SCP.NELDER_MEAD, 0.1), (SCP.LBFGS, 0.1), (SCP.TRUST_CONSTR, None)])
def test_max_iter_forwarded_as_maxiter(method: SCP, eps: float | None):
    cfg = make_cfg(
        specs=[("x0", -5.0, 5.0), ("x1", -5.0, 5.0)],
        objective="y",
        minimize=True,
        optimizer=method,
        initial=[-4.0, 4.0],
        max_iter=2,
        eps=eps,
    )
    with warnings.catch_warnings(record=True) as caught, InteractiveOptimizer(Minimize(cfg), timeout=1) as opt:
        warnings.simplefilter("always")
        history = drive(opt, lambda s: (1.0 - s["x0"]) ** 2 + 100.0 * (s["x1"] - s["x0"] ** 2) ** 2)
        assert opt.should_stop()[0] and len(history) < 25
    assert not any("max_iter" in str(w.message) for w in caught)


@pytest.mark.parametrize(
    ("minimize", "fn", "expected_y"),
    [(True, lambda s: (s["x0"] - 3.0) ** 2 + 4.0, 4.0), (False, lambda s: 10.0 - (s["x0"] - 3.0) ** 2, 10.0)],
)
def test_objective_minimize_direction_and_sign(minimize: bool, fn, expected_y: float):
    with InteractiveOptimizer(Minimize(_cfg_1d(minimize=minimize, initial=[8.0], eps=0.01)), timeout=1) as opt:
        drive(opt, fn)
        _, params, metrics = opt.get_best_points()[0]
        assert params["x0"] == pytest.approx(3.0, abs=2e-2)
        assert metrics["y"] == pytest.approx(expected_y, abs=1e-2)


def test_best_points_matches_evaluated_trial_id():
    with InteractiveOptimizer(Minimize(_cfg_1d(initial=[8.0], eps=0.01)), timeout=1) as opt:
        history = drive(opt, lambda s: (s["x0"] - 3.0) ** 2)
        assert [s[ID_KEY] for s in history] == list(range(len(history)))
        trial_id, params, metrics = opt.get_best_points()[0]
        assert params["x0"] == pytest.approx(history[trial_id]["x0"])
        assert metrics["y"] == pytest.approx((history[trial_id]["x0"] - 3.0) ** 2)


def test_best_points_distinguishes_micro_steps_and_skips_cancelled():
    class MicroAndCancel(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            x = list(kws["x0"])
            vals = kws["workers"](cost, [[0.0], x])
            return ScipyResult(x, vals[1], nit=99)

    opt = InteractiveOptimizer(MicroAndCancel(_cfg_1d(step_size=1e-9, initial=[1e-8], eps=1e-8)), timeout=1)
    with opt:
        opt.suggest(2)
    with opt.session(timeout=1):
        s_zero, s_step = opt.suggest(2)
        opt.ingest([s_zero | {"y": 5.0}, s_step | {"y": 1.0}])
        assert opt.should_stop()[0] and opt.get_best_points()[0][0] == s_step[ID_KEY]


@pytest.mark.parametrize(
    ("bounds", "step_size"), [((0.0, 10.0), 3.0), ((0.2, 0.8), 0.5), ((0.0, 1.0), 0.1), ((0.0, 1e-9), None)]
)
def test_step_size_quantization_within_bounds(bounds: tuple[float, float], step_size: float | None):
    probes = [[bounds[0]], [0.5 * (bounds[0] + bounds[1])], [bounds[1]]]

    class ProbePoints(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            vals = kws["workers"](cost, probes)
            return ScipyResult(probes[1], vals[1], nit=99)

    with InteractiveOptimizer(
        ProbePoints(_cfg_1d(bounds=bounds, step_size=step_size, eps=step_size or 1e-8)), timeout=1
    ) as opt:
        batch = opt.suggest(3)
        coords = [s["x0"] for s in batch]
        assert all(bounds[0] <= x <= bounds[1] for x in coords)
        if step_size is not None:
            assert all(((x - coords[0]) / step_size) == pytest.approx(round((x - coords[0]) / step_size)) for x in coords)
        opt.ingest([batch[0] | {"y": 5.0}, batch[1] | {"y": 1.0}, batch[2] | {"y": 3.0}])
        assert opt.should_stop()[0] and opt.get_best_points()[0][1]["x0"] == pytest.approx(batch[1]["x0"])


def test_session_updates_bounds_and_step_size():
    cfg = _cfg_1d(initial=[4.0], eps=2.0)
    with InteractiveOptimizer(Minimize(cfg), timeout=1) as opt:
        assert 0.0 <= opt.suggest(1)[0]["x0"] <= 10.0
    cfg.dofs = [RangeDOF(name="x0", bounds=(10.0, 20.0), parameter_type="float", step_size=2.0)]
    cfg.initial = [12.3]
    with opt.session(timeout=1):
        updated = opt.suggest(1)[0]["x0"]
    assert 10.0 <= updated <= 20.0 and updated != pytest.approx(12.3, abs=1e-3)


def test_worker_map_batch_order_and_partial_timeout():
    class BatchMap(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            vals = kws["workers"](cost, [[2.0], [8.0]])
            assert vals == [4.0, 64.0]
            return ScipyResult([2.0], vals[0], nit=99)

    with InteractiveOptimizer(BatchMap(_cfg_1d()), timeout=1) as opt:
        b = opt.suggest(2)
        opt.ingest([b[1] | {"y": 64.0}, b[0] | {"y": 4.0}])
        assert opt.should_stop()[0] and opt.get_best_points()[0][0] == b[0][ID_KEY]

    with InteractiveOptimizer(BatchMap(_cfg_1d()), timeout=0.15) as opt:
        b = opt.suggest(2)
        opt.ingest([b[0] | {"y": 4.0}])
        time.sleep(0.2)
        with pytest.raises(Exception) as exc_info:
            opt.should_stop()
        assert isinstance(exc_info.value.__cause__, TimeoutError)


def test_minimize_callbacks_for_tnc_and_trust_constr():
    for method, x0, max_iter in [(SCP.TNC, [3.5], None), (SCP.TRUST_CONSTR, [4.0], 2)]:
        with InteractiveOptimizer(Minimize(_cfg_1d(optimizer=method, initial=x0, max_iter=max_iter)), timeout=1) as opt:
            drive(opt, lambda s: (s["x0"] - 3.0) ** 2, max_steps=15)
            assert 0.0 <= opt.get_best_points()[0][1]["x0"] <= 10.0


def test_slow_worker_startup_before_first_request():
    class SlowStartup(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            time.sleep(0.08)
            return ScipyResult([3.0], cost([3.0]), nit=0)

    with InteractiveOptimizer(SlowStartup(_cfg_1d()), timeout=1) as opt:
        s0 = opt.suggest(1)[0]
        opt.ingest([s0 | {"y": 0.0}])
        assert opt.should_stop()[0]


@pytest.mark.parametrize(("iterations", "resiliance"), [(30, True), (None, True), (30, False)])
def test_optimize_stops_early_on_convergence(RE: RunEngine, iterations: int | None, resiliance: bool):
    eval_fn = lambda uid, sgs: [{ID_KEY: s[ID_KEY], "y": (s["x0"] - 3.0) ** 2} for s in sgs]  # noqa: E731
    cfg = _cfg_1d(initial=[8.0], eps=0.01)
    with closing(Scipy([ReadableSignal("det")], cfg, eval_fn, noop_acquire, resiliance=resiliance, timeout=2)) as agent:
        docs = collect_docs(agent)
        RE(agent.optimize(iterations=iterations))
        stop = next(doc for name, doc in docs if name == "stop")
        assert stop["exit_status"] == "success" and sum(1 for name, _ in docs if name == "event") < 12
        assert agent.get_best_points()[0][1]["x0"] == pytest.approx(3.0, abs=2e-2)


def test_optimize_cobyla_without_nit(RE: RunEngine):
    eval_fn = lambda uid, sgs: [{ID_KEY: s[ID_KEY], "y": (s["x0"] - 3.0) ** 2} for s in sgs]  # noqa: E731
    with closing(Scipy([ReadableSignal("det")], _cfg_1d(optimizer=SCP.COBYLA), eval_fn, noop_acquire, timeout=2)) as agent:
        collect_docs(agent)
        RE(agent.optimize(iterations=30))
        assert agent.get_best_points()[0][1]["x0"] == pytest.approx(3.0, abs=1e-2)


def test_optimize_waits_for_slow_post_ingest_convergence(RE: RunEngine):
    class SlowFinish(InnerOptimizer):
        def call(self, cost, callback, kws=None) -> ScipyResult:
            val = cost([3.0])
            time.sleep(0.08)
            return ScipyResult([3.0], val, nit=0)

    with InteractiveOptimizer(SlowFinish(_cfg_1d()), timeout=2) as opt:
        eval_fn = lambda u, sgs: [{ID_KEY: s[ID_KEY], "y": 0.0} for s in sgs]  # noqa: E731
        prob = OptimizationProblem(
            optimizer=opt,
            actuators=[MovableSignal("x0")],
            sensors=[ReadableSignal("det")],
            evaluation_function=eval_fn,
            acquisition_plan=noop_acquire,
        )
        RE(optimize(prob, iterations=5))


def test_agent_optimize_forwards_timeout_to_session(RE: RunEngine):
    eval_fn = lambda uid, sgs: time.sleep(0.2) or [{ID_KEY: s[ID_KEY], "y": 1.0} for s in sgs]  # noqa: E731
    with closing(Scipy([ReadableSignal("det")], _cfg_1d(), eval_fn, noop_acquire, resiliance=False, timeout=0.1)) as agent:
        collect_docs(agent)
        with pytest.raises(Exception) as exc_info:
            RE(agent.optimize(iterations=3))
        assert isinstance(exc_info.value.__cause__, TimeoutError) or isinstance(exc_info.value, ValueError)
