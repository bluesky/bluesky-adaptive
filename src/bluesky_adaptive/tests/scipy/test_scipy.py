from collections.abc import Mapping
from unittest.mock import MagicMock

import pytest
from bluesky.run_engine import RunEngine

from bluesky_adaptive.protocols import ID_KEY
from bluesky_adaptive.scipy import SCP, InteractiveOptimizer, Objective, RangeDOF, Scipy, ScipyCFG

from ..conftest import ReadableSignal
from .conftest import closing, collect_docs, make_cfg, make_dofs, noop_acquire


def test_general_init(agent_prep: Scipy, mock_evaluation_function, mock_acquisition_plan):
    assert len(agent_prep.sensors) == 1 and [a.name for a in agent_prep.actuators] == ["test_movable1", "test_movable2"]
    assert agent_prep.evaluation_function is mock_evaluation_function
    assert agent_prep.acquisition_plan is mock_acquisition_plan


def test_agent_init(mock_evaluation_function, mock_acquisition_plan):
    dofs = make_dofs(("test_movable1", 0, 10), ("test_movable2", 0, 10))
    readable = ReadableSignal("test_readable")
    obj = Objective(name="test_objective", minimize=False)
    with closing(Scipy.Agent([readable], dofs, [obj], mock_evaluation_function, mock_acquisition_plan, timeout=2)) as agent:
        assert agent.sensors == [readable] and agent.actuators == [dofs[0].actuator, dofs[1].actuator]
        assert agent.evaluation_function is mock_evaluation_function and agent.acquisition_plan is mock_acquisition_plan


def test_agent_to_optimization_problem(mock_evaluation_function):
    dofs = make_dofs(("test_movable1", 0, 10), ("test_movable2", 0, 10))
    with closing(
        Scipy.Agent([], dofs, [Objective(name="test_objective", minimize=False)], mock_evaluation_function, timeout=2)
    ) as agent:
        p = agent.to_optimization_problem()
        assert isinstance(p.optimizer, InteractiveOptimizer)
        assert (p.actuators, p.sensors, p.acquisition_plan) == ([dofs[0].actuator, dofs[1].actuator], [], None)


def test_agent_suggest(agent_prep: Scipy):
    s = agent_prep.suggest(1)[0]
    assert s[ID_KEY] == 0 and isinstance(s["test_movable1"], (int, float)) and isinstance(s["test_movable2"], (int, float))


def test_agent_ingest(agent_prep: Scipy):
    agent_prep.suggest(1)
    agent_prep.ingest([{"test_movable1": 0.1, "test_movable2": 0.2, "test_objective": 0.3, ID_KEY: 0}])


def test_agent_multithread(agent_prep: Scipy):
    agent_prep.suggest(1)
    agent_prep.ingest([{"test_movable1": 0.1, "test_movable2": 0.2, "test_objective": 0.3, ID_KEY: 0}])
    assert len(agent_prep.suggest(4)) == 2


def test_scipy_cfg_rescaling_scalar(mock_evaluation_function):
    cfg = make_cfg(1, initial=[4.0], rescale=2.0, eps=1.0)
    with closing(Scipy([], cfg, mock_evaluation_function, timeout=2)) as agent:
        s0 = agent.suggest(1)[0]
        assert s0["test_movable"] == pytest.approx(4.0, abs=1e-6)
        agent.ingest([s0 | {"test_objective": 1.0}])
        assert agent.suggest(1)[0]["test_movable"] == pytest.approx(6.0, abs=1e-6)


def test_scipy_cfg_rescaling_list(mock_evaluation_function):
    cfg = make_cfg(specs=[("test_movable1", 0, 10), ("test_movable2", 0, 30)], rescale=[2.0, 3.0], eps=1.0)
    with closing(Scipy([], cfg, mock_evaluation_function, timeout=2)) as agent:
        s0 = agent.suggest(1)[0]
        agent.ingest([s0 | {"test_objective": 1.0}])
        b0, b1 = agent.suggest(2)
        assert (b0["test_movable1"] - s0["test_movable1"], b1["test_movable2"] - s0["test_movable2"]) == pytest.approx(
            (2.0, 3.0), abs=1e-6
        )


def test_scipy_cfg_initial_parameters(mock_evaluation_function):
    cfg = make_cfg(2, initial=[2.5, 7.5])
    with closing(Scipy([], cfg, mock_evaluation_function, timeout=2)) as agent:
        s0 = agent.suggest(1)[0]
        assert (s0["test_movable1"], s0["test_movable2"]) == pytest.approx((2.5, 7.5), abs=1e-6)


def test_scipy_cfg_max_iter_and_eps():
    dof = RangeDOF(name="test_movable", bounds=(0, 10), parameter_type="float")
    cfg = ScipyCFG(dofs=[dof], objective=Objective(name="test_objective", minimize=False), max_iter=50, eps=1e-6)
    assert (cfg.max_iter, cfg.eps, dof.to_scipy_bounds().lb, dof.to_scipy_bounds().ub) == (50, 1e-6, 0, 10)


def test_agent_invalidoptimizer_enum(mock_evaluation_function):
    objs = [Objective(name="y", minimize=False)]
    with pytest.raises((ValueError, NotImplementedError), match="optimizer.*not in supported optimizers"):
        Scipy.Agent([], make_dofs(("x", 0, 10)), objs, mock_evaluation_function, optimizer="invalid")  # type: ignore[arg-type]


def test_agent_multiple_objectives_not_supported(mock_evaluation_function):
    objs = [Objective(name="y1", minimize=False), Objective(name="y2", minimize=False)]
    with pytest.raises(ValueError, match="Multiple Objectives are not supported"):
        Scipy.Agent([], make_dofs(("x", 0, 10)), objs, mock_evaluation_function)


def test_subscribe_callback(secoundary_agent_prep: Scipy):
    cb = MagicMock()
    secoundary_agent_prep.subscribe(cb)
    assert cb in secoundary_agent_prep.callbacks


def test_subscribe_duplicate_raises(secoundary_agent_prep: Scipy):
    cb = MagicMock()
    secoundary_agent_prep.subscribe(cb)
    with pytest.raises(ValueError, match="already subscribed"):
        secoundary_agent_prep.subscribe(cb)


def test_unsubscribe_callback(secoundary_agent_prep: Scipy):
    cb = MagicMock()
    secoundary_agent_prep.subscribe(cb)
    secoundary_agent_prep.unsubscribe(cb)
    assert cb not in secoundary_agent_prep.callbacks


def test_unsubscribe_not_subscribed_raises(secoundary_agent_prep: Scipy):
    with pytest.raises(ValueError):
        secoundary_agent_prep.unsubscribe(MagicMock())


def test_scipy_secoundary(secoundary_agent_prep: Scipy):
    suggestions = secoundary_agent_prep.suggest(1)
    assert len(suggestions) == 1 and "test_movable" in suggestions[0]


def test_scipy_large_rescale_factors(mock_evaluation_function):
    cfg = make_cfg(2, rescale=[0.001, 1000.0])
    with pytest.warns(UserWarning, match="predicted axis step"):
        with closing(Scipy([], cfg, mock_evaluation_function, timeout=2)) as agent:
            s = agent.suggest(1)[0]
            assert 0 <= s["test_movable1"] <= 10 and 0 <= s["test_movable2"] <= 10


def test_suggest_after_final_optimization(RE: RunEngine):
    def eval_fn(uid, sgs):
        return [{ID_KEY: s[ID_KEY], "test_objective": 10.0 - (s["test_movable"] - 7.0) ** 2} for s in sgs]

    with closing(Scipy([ReadableSignal("det")], make_cfg(1, eps=0.01), eval_fn, noop_acquire, timeout=2)) as agent:
        collect_docs(agent)
        RE(agent.optimize(iterations=15))
        best_id, best_params, _ = agent.get_best_points()[0]
        post = agent.suggest(1)[0]
        assert post["test_movable"] == pytest.approx(best_params["test_movable"]) == pytest.approx(7.0, abs=2e-2)
        assert post[ID_KEY] == best_id
        agent.ingest([post | {"test_objective": 10.0}])
        agent.optimizer.FORCE_RESILIANCE = False
        with pytest.raises(RuntimeError, match="convergence"):
            agent.suggest(1)


def test_optimize_with_prev_final(RE: RunEngine):
    runs: list[list[Mapping]] = []

    def eval_fn(uid, suggestions):
        runs[-1].extend(suggestions)
        return [{ID_KEY: s[ID_KEY], "test_objective": (s["x0"] - 2.0) ** 2} for s in suggestions]

    cfg = make_cfg(specs=[("x0", 0, 10)], minimize=True, optimizer=SCP.NELDER_MEAD, initial=[9.0], rescale=[2.0], max_iter=3)
    with closing(Scipy([ReadableSignal("det")], cfg, eval_fn, noop_acquire, timeout=2)) as agent:
        collect_docs(agent)
        for _ in range(2):
            runs.append([])
            RE(agent.optimize(iterations=15))
            if len(runs) == 1:
                _, best1_params, _ = agent.get_best_points()[0]
        assert agent.config.initial == pytest.approx([best1_params["x0"]], abs=1e-6)  # pyright: ignore[reportPossiblyUnboundVariable]
        assert runs[1][0]["x0"] == pytest.approx(best1_params["x0"], abs=1e-6)  # pyright: ignore[reportPossiblyUnboundVariable]
        assert [s[ID_KEY] for s in runs[1]][0] == [s[ID_KEY] for s in runs[0]][-1] + 1


def test_optimize_run_records_optimization_uid(secoundary_agent_prep: Scipy):
    docs = collect_docs(secoundary_agent_prep)
    list(secoundary_agent_prep.optimize(0))
    start = next(doc for name, doc in docs if name == "start")
    assert start["bluesky-adaptive"]["optimization_uid"] == secoundary_agent_prep.optimization_uid
