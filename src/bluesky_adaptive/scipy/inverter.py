"""Core Scipy optimizer porting scipy algorithms."""

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_EXCEPTION, Future, wait
from dataclasses import dataclass
from itertools import islice
from queue import Empty, Queue
from threading import Event, Thread
from typing import Any, cast
from warnings import warn

import numpy as np
from scipy.optimize import OptimizeResult

from bluesky_adaptive.protocols import ID_KEY, Optimizer, SupportsStoppingCriteria
from bluesky_adaptive.scipy.configs import Objective, ScipyCFG
from bluesky_adaptive.scipy.normalizers import InnerOptimizer, ScipyResult


@dataclass
class _Request:
    args: tuple
    future: Future


class _OptimizerSuspension(Exception): ...


class InteractiveOptimizer(Optimizer, SupportsStoppingCriteria):
    """An optimizer object to supply an interactive interface for the scipy optimizers, with some caveats."""

    def __init__(self, optimizer: InnerOptimizer, config: ScipyCFG | None = None, timeout: int | None = 200):
        self.config = config = config if config else optimizer.config
        self.optimizer = optimizer
        self.FORCE_RESILIANCE = False  # kinda hidden for now
        self.POLL_TIMEOUT = 0.1  # also hidden for now
        self._params: list[str] = [dof.parameter_name for dof in config.dofs]
        self._objective: Objective = config.objective
        self._scale: np.ndarray | list[float] = np.ones(len(config.dofs))
        self._stepsize = np.array([dof.step_size or 1e-8 for dof in config.dofs])
        self._active: dict[int, _Request] = OrderedDict()
        self._increment: int = 0

        if config.rescale is not None:
            if isinstance(config.rescale, list):
                self._scale = config.rescale  # pyright: ignore[reportOperatorIssue]
            else:
                self._scale *= config.rescale

        self._bounds: list[tuple[float, float]]
        self._stepsize: np.ndarray | list[float]
        self._queue: Queue[_Request]
        self._thread_monitor: Future
        self._thread_start: Event
        self.intermediate: OptimizeResult | ScipyResult | None = None  # only a source of truth at terminal
        self.final: OptimizeResult | ScipyResult | None = None
        self.session(timeout=timeout)

    def _index_result(self, result: OptimizeResult | ScipyResult):
        """Find proper index of result from active dict."""
        return next((k for k, v in self._active.items() if np.array_equal(result.x, v.args)), -1)

    def _default_callback(self, intermediate_result: OptimizeResult | ScipyResult):
        """
        Set record of optimal point to intermediate.

        Generic callback used by InteractiveOptimizer for bookkeeping. Overriding/wrapping its behavior can be done through
        the optimizer normalizer. This instance callback pierces self so intermediate is racy, and only truthful in terminal
        """
        if self.intermediate and self.intermediate.fun < intermediate_result.fun:
            return

        self.intermediate = intermediate_result
        self.intermediate.nit = self._index_result(intermediate_result)  # type: ignore

    def _set_final(self, result: ScipyResult | OptimizeResult):
        if self.final and self.final.fun < result.fun:
            return

        self.final = result
        if (ind := self._index_result(result)) != -1:
            self.final.nit = ind

    def _instance(self, queue, thread_monitor, thread_start, kw: dict):
        """Generate instance closures (separation for testing)."""

        def cost(x):  # thread safety needs timeout so there is not infinite hang on programs
            """Cooperative thread that defers evaluation of cost call by scipy to the run engine."""
            req = _Request(args=x, future=Future())
            queue.put(req)
            thread_start.set()
            return req.future.result(timeout=self.SUGGESTION_TIMEOUT)

        def map(fn, iterable, *extras, **kwargs):
            """Alternate to cost that allows more than one suggestion to be submitted."""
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

        def mini_worker():
            try:
                kw["workers"] = map
                res = self.optimizer.call(cost, self._default_callback, kws=kw)
                thread_monitor.set_result(res)
            except (KeyboardInterrupt, TimeoutError) as e:
                # have to have timeout, so made it that it can be restored to its state on agent auto reboot
                if self.intermediate:
                    thread_monitor.set_result(self.intermediate)
                else:
                    forward = _OptimizerSuspension("optimizer has suspended before an optimum could be predicted")
                    forward.__cause__ = e
                    thread_monitor.set_exception(forward)
            except Exception as e:
                thread_monitor.set_exception(e)

        return cost, map, mini_worker

    def session(self, timeout: int | None = None):
        """
        Through path for initialization and stateful reinitialization of optimization.

        derived so that mutiple initializations and lifetimes can be used for optimization.
        Such as the standard ScipyOptimizer(...) call or a following "with"
        """
        if (prev := getattr(self, "_thread_monitor", None)) and not prev.done():
            self.close()

        self.SUGGESTION_TIMEOUT = timeout
        self.intermediate = None
        if self.final is not None:
            self.intermediate = self.final

        # there are some config options which can change between runs, this just allows updates to these config values
        config = self.config
        kw: dict = {}

        bounds = []
        for ind, dof in enumerate(config.dofs):
            bounds.append(tuple(np.array(dof.bounds) / self._scale[ind]))
        kw["bounds"] = self._bounds = bounds

        if config.max_iter is not None:
            kw["maxiter"] = config.max_iter

        if config.eps is not None:
            kw["eps"] = config.eps

        p_eps = np.array(self._scale) * (config.eps or 1e-8)
        if any(self._stepsize > p_eps):
            warn(f"predicted axis step {self._stepsize} looks larger than expected gradient epsilon {p_eps}", stacklevel=3)

        # cost+mini_worker are instance/thread specific. All their bindings should be in local and not keep track of self
        # therefore they are fully defined as closures and their references go stale when new session is called
        _queue = self._queue = Queue()
        _thread_monitor = self._thread_monitor = Future()
        _thread_start = self._thread_start = Event()
        _, _, mini_worker = self._instance(_queue, _thread_monitor, _thread_start, kw=kw)

        self._t = Thread(target=mini_worker, name="optimizer", daemon=True)  # daemon so side thread wiped for error on main
        self._t.start()
        if not self._thread_start.wait(timeout=self.POLL_TIMEOUT):
            err = self._thread_monitor.exception(timeout=self.POLL_TIMEOUT)
            if err:
                raise err
            else:
                raise TimeoutError("thread failed to join in time")

        return self

    def __enter__(self):
        """Magic convenience to use "with" to better control thread lifetime."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Lifetime threads when using with."""
        self.close()

    def suggest(self, num_points: int | None = None) -> Sequence[Mapping]:
        """
        Provide a set of points in the input space, to be evaluated next.

        The "_id" key is optional and can be used to identify suggested trials for later evaluation
        and ingestion.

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
            vector = [x_n * s for s, x_n in zip(self._scale, self.final.x, strict=True)]
            suggestion = dict(zip(self._params, vector, strict=True))
            suggestion[ID_KEY] = self.final.nit
            return [suggestion]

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

        suggestions = []
        for id, req in reqs:
            x = self._map_coords(np.array(req.args))
            suggestion = dict(zip(self._params, x, strict=True))
            suggestion[ID_KEY] = id
            suggestions.append(suggestion)

        return suggestions

    def ingest(self, points: Sequence[Mapping]) -> None:
        """
        Ingest a set of points into the experiment. Either from previously suggested points or from an external source.

        The "_id" key is optional.

        Parameters
        ----------
        points : Sequence[Mapping]
            A sequence of mappings containing the outcomes of each suggested parameterization.
        """
        for res in points:
            y = res[self._objective.name]
            req = self._active.get(res[ID_KEY], None)
            if req and not (future := req.future).done():
                future.set_result(y * (1 if self._objective.minimize else -1))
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
            self._set_final(self._thread_monitor.result(timeout=self.POLL_TIMEOUT))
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
              - metric values (dict, where values may be (value, sem) tuples)

        See Also
        --------
        navigate_to_best : Plan stub to move actuators to a best point.
        """
        result = self.final or self.intermediate
        if (result is None) or (self._objective is None):
            raise ValueError("no optimization epoch has been recorded")

        vector = self._map_coords(result.x)
        cart = [
            (
                result.nit,
                cast(Mapping, dict(zip(self._params, vector, strict=True))),
                cast(Mapping, {self._objective.name: result.fun * (1 if self._objective.minimize else -1)}),
            )
        ]
        return cart

    def close(self):
        """Clear out futures to allow cleanup of threads."""
        for ind in list(self._active.keys()):
            item = self._active[ind]
            if not item.future.done():
                item.future.set_exception(KeyboardInterrupt("Execution has been suspended"))

        try:
            while req := self._queue.get_nowait():
                req.future.set_exception(KeyboardInterrupt("Execution has been suspended"))
        except Empty:
            ...

        if self.intermediate is not None:
            self._set_final(self.intermediate)

    def _map_coords(self, x: list[float] | np.ndarray, backwards=False):
        """Map solver coordinates to physical coordinates quantized on a centered ``step_size`` grid."""
        x = np.array(x)
        if backwards:
            warn("this is a debugging measure as stepping introduces aliasing to the real value", stacklevel=2)
            return x / self._scale

        lower, upper = (np.array(self._bounds) * self._scale).T
        step = self._stepsize
        shift = 0.5 * ((upper - lower) % step)
        x = np.clip(x * self._scale, lower, upper)
        return step * ((x - lower + 1e-8) // step) + lower + shift
