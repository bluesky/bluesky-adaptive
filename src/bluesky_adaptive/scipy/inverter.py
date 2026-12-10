"""Core Scipy optimizer porting scipy algorithms."""

from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import FIRST_EXCEPTION, Future, wait
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from queue import Empty, Queue
from threading import Event, Thread
from typing import Any
from warnings import warn

import numpy as np
from scipy.optimize import OptimizeResult

from bluesky_adaptive.protocols import ID_KEY, Optimizer, SupportsStoppingCriteria
from bluesky_adaptive.scipy.configs import Objective, ScipyCFG
from bluesky_adaptive.scipy.normalizers import InnerOptimizer, ScipyResult


@dataclass
class _Request:
    args: Sequence[float] | np.ndarray
    future: Future


class _OptimizerSuspension(Exception): ...


class InteractiveOptimizer(Optimizer, SupportsStoppingCriteria):
    """An system to supply an inverting interactive interface for optimizers, with some caveats for push off threading."""

    def __init__(self, optimizer: InnerOptimizer, config: ScipyCFG | None = None, timeout: int | None = 200):
        """Initialize by accepting an optimizer and config to invert its runtime.

        Configures just like the base optimizer with a protocoled config object.

        Parameters
        ----------
        optimizer: InnerOptimizer
            normalized optimizer which accepts a cost function and a callback
        config: ScipyCFG | None, optional
            is skippable when config is present in optimizer
        timeout: int | None, optional
            used primarily when optimizer is not sessioned. For thread safety, requests are by default timed out at 200s.
        """
        self.config = config = config if config else optimizer.config
        self.optimizer = optimizer
        self.FORCE_RESILIANCE = False
        self.POLL_TIMEOUT = 0.05
        self._params: list[str] = [dof.parameter_name for dof in config.dofs]
        self._objective: Objective = config.objective
        self._sign = 1 if config.objective.minimize else -1
        self._scale: np.ndarray | list[float] = np.broadcast_to(
            1.0 if config.rescale is None else config.rescale, len(config.dofs)
        ).astype(float)
        self._stepsize: np.ndarray | list[float] = np.array([dof.step_size or 1e-8 for dof in config.dofs])
        self._active: dict[int, _Request] = {}
        self._increment: int = 0

        self._bounds: list[tuple[float, float]]
        self._queue: Queue[_Request]
        self._thread_monitor: Future
        self._thread_start: Event
        self.intermediate: OptimizeResult | ScipyResult | None = None  # only a source of truth at terminal
        self.final: OptimizeResult | ScipyResult | None = None
        self.session(timeout=timeout)

    def session(self, timeout: int | None = None):
        """
        Through path for initialization and stateful reinitialization of optimization.

        derived so that mutiple initializations and lifetimes can be used for optimization.
        Such as the standard InteractiveOptimizer(...) call or a following "with"

        sample code:
        with InteractiveOptimizer(Minimize).session() as opt:
            opt.suggest()
            ...

        Parameters
        ----------
        timeout
            request lifetime per open point. Timing out will shutdown the current run and best effort report optimal.
        """
        if (prev := getattr(self, "_thread_monitor", None)) and not prev.done():
            self.close()

        self.SUGGESTION_TIMEOUT = timeout
        self.intermediate = self.final

        config = self.config
        self._bounds = [tuple(np.divide(dof.bounds, s)) for dof, s in zip(config.dofs, self._scale, strict=True)]
        kw = {"bounds": self._bounds} | {
            k: v
            for k, v in {
                "maxiter": config.max_iter,
                "eps": config.eps,
                "x0": np.divide(config.initial, self._scale) if config.initial is not None else None,
            }.items()
            if v is not None
        }

        p_eps = np.array(self._scale) * (config.eps or 1e-8)
        if any(self._stepsize > p_eps):
            warn(f"predicted axis step {self._stepsize} looks larger than expected gradient epsilon {p_eps}", stacklevel=3)

        # Bind queue, monitor, and event per session so retired worker threads cannot push to a new session's queue.
        _queue = self._queue = Queue()
        _thread_monitor = self._thread_monitor = Future()
        _thread_start = self._thread_start = Event()
        _, _, mini_worker = self._instance(_queue, _thread_monitor, _thread_start, kw=kw)

        self._t = Thread(target=mini_worker, name="optimizer", daemon=True)
        self._t.start()
        if not self._thread_start.wait(timeout=self.POLL_TIMEOUT):
            raise self._thread_monitor.exception(timeout=self.POLL_TIMEOUT) or TimeoutError("thread failed to join in time")

        return self

    def suggest(self, num_points: int | None = None) -> Sequence[Mapping]:
        """
        Provide a set of points in the input space, to be evaluated next.

        Parameters
        ----------
        num_points : int | None, optional
            The number of points to suggest. If not provided, will default to 1.

        Returns
        -------
        Sequence[Mapping]
            A sequence of mappings, each containing a parameterization of a point to evaluate next.
            Each mapping must contain a unique "_id" key to identify each parameterization.

        Notes
        -----
        DOF ``step_size`` specifies axis resolution (minimum spacing) rather than a pinned
        grid origin, so suggestions are quantized onto a ``step_size`` grid centered within
        ``bounds``. Snapping to specific hardware-aligned positions should be handled in the
        acquisition plan.
        """
        if self.should_stop()[0] and self.final is not None:
            if not self.FORCE_RESILIANCE:
                raise RuntimeError("The optimizer has suspended or reached convergence")
            return [self._parametrize(self.final.x) | {ID_KEY: self.final.nit}]

        reqs = []
        try:
            for _ in range(num_points if num_points is not None else 1):
                q_item = self._queue.get(timeout=self.POLL_TIMEOUT)
                reqs.append((self._increment, q_item))
                self._active[self._increment] = q_item
                self._increment += 1
        except Empty as e:
            if len(reqs) < 1:
                if not self.FORCE_RESILIANCE:
                    raise TimeoutError("Scipy failed to push any suggestions in time") from e

                # check to see if there are any open requests, recycle
                reqs = list(islice(((k, v) for k, v in self._active.items() if not v.future.done()), num_points))

        return [self._parametrize(req.args) | {ID_KEY: id} for id, req in reqs]

    def ingest(self, points: Sequence[Mapping]) -> None:
        """
        Ingest a set of outcomes from previously suggested points.

        Parameters
        ----------
        points : Sequence[Mapping]
            A sequence of mappings containing the outcomes of each suggested parameterization.
        """
        for res in points:
            y = res[self._objective.name]
            req = self._active.get(res[ID_KEY], None)
            if req and not (future := req.future).done():
                future.set_result(y * self._sign)
            elif not self.FORCE_RESILIANCE:
                raise ValueError("optimizer did not expect to receive an update")

    def should_stop(self) -> tuple[bool, str | None]:
        """
        Evaluate whether optimization should terminate early.

        Returns
        -------
        tuple[bool, str | None]
            (stop_now, reason). If stop_now is True, optimization should stop. If reason is provided, it will be logged.
        """
        try:
            self.final = self._best(self.final, self._thread_monitor.result(timeout=self.POLL_TIMEOUT))
            return (True, "Optimizer has converged")
        except TimeoutError:
            return (False, "The grind continues")

    def get_best_points(self) -> list[tuple[Any, Mapping, Mapping]]:
        """
        Get a list of the optimal point found during optimization.

        Returns
        -------
        list[tuple[int, TParameterization, TOutcome]]
            Each element in the list is a tuple of:
              - trial index (int)
              - parameter values (dict)
              - metric values (dict, float)

        See Also
        --------
        navigate_to_best : Plan stub to move actuators to a best point.
        """
        result = self.final or self.intermediate
        if result is None:
            raise ValueError("no optimization epoch has been recorded")

        return [(result.nit, self._parametrize(result.x), {self._objective.name: result.fun * self._sign})]

    def close(self):
        """Clear out futures to allow cleanup of threads."""
        pending = list(self._active.values())
        with suppress(Empty):
            while (x := self._queue.get_nowait()) is not None:
                pending.append(x)

        for future in (req.future for req in pending if not req.future.done()):
            future.set_exception(KeyboardInterrupt("Execution has been suspended"))

        if self.intermediate is not None:
            self.final = self._best(self.final, self.intermediate)

        self._t.join(timeout=self.POLL_TIMEOUT)  # used just to buffer so immediate successive opts don't race as much

    def __enter__(self):
        """Idempotent dunder to better control thread lifetime."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Close the active optimization session on context exit."""
        self.close()

    def _default_callback(self, intermediate_result: OptimizeResult | ScipyResult):
        """
        Set record of optimal point to intermediate.

        Generic callback used by InteractiveOptimizer for bookkeeping. Overriding/wrapping its behavior can be done through
        the optimizer normalizer. This instance callback pierces self so intermediate is racy, and only truthful in terminal.
        """
        self.intermediate = self._best(self.intermediate, intermediate_result)

    def _instance(self, queue, thread_monitor, thread_start, kw: dict):
        """Generate instance closures (separation for testing)."""

        def map(fn, iterable, *extras, **kwargs):
            """Cooperative thread that defers evaluation of cost calls by optimizer to the run engine."""
            reqs = []
            for x in iterable:
                future = Future()
                req = _Request(args=x, future=future)
                queue.put(req)
                reqs.append(future)
                thread_start.set()

            _, undone = wait(reqs, timeout=self.SUGGESTION_TIMEOUT, return_when=FIRST_EXCEPTION)
            data = [future.result() for future in reqs if future.done()]
            if any(undone):
                raise TimeoutError("Optimizer thread has reached max timeout, and will close")

            return data

        def cost(x):
            """Single mode backup to map when multithread interface is not present."""
            return map(None, [x])[0]

        def mini_worker():
            try:
                kw["workers"] = map
                res = self.optimizer.call(cost, self._default_callback, kws=kw)
                thread_monitor.set_result(res)
            except (KeyboardInterrupt, TimeoutError) as e:
                # Preserve best intermediate if suspended or timed out mid run
                if self.intermediate:
                    thread_monitor.set_result(self.intermediate)
                else:
                    forward = _OptimizerSuspension("optimizer has suspended before an optimum could be predicted")
                    forward.__cause__ = e
                    thread_monitor.set_exception(forward)
            except Exception as e:
                thread_monitor.set_exception(e)

        return cost, map, mini_worker

    def _parametrize(self, x: Iterable[float] | np.ndarray):
        return dict(zip(self._params, self._map_coords(x), strict=True))

    def _map_coords(self, x: Iterable[float] | np.ndarray):
        """Map solver coordinates to physical coordinates quantized on a centered ``step_size`` grid."""
        x = np.array(x)

        lower, upper = (np.array(self._bounds) * self._scale).T
        step = self._stepsize
        shift = 0.5 * ((upper - lower) % step)
        x = np.clip(x * self._scale, lower, upper)
        return step * ((x - lower + 1e-8) // step) + lower + shift

    def _best(self, current: OptimizeResult | ScipyResult | None, candidate: OptimizeResult | ScipyResult):
        if current and current.fun < candidate.fun:
            return current

        ind = next((k for k, v in self._active.items() if np.array_equal(candidate.x, v.args)), -1)
        if ind != -1:
            candidate.nit = ind

        return candidate
