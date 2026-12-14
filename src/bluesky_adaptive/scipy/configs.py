"""Collection of data and configuration objects used by scipy package."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, cast

from scipy.optimize import Bounds

from bluesky_adaptive.protocols import Actuator


@dataclass(frozen=True, kw_only=True, eq=False)
class RangeDOF:
    """
    A degree of freedom that is a continuous range.

    Use this class for continuous parameters that can take any value within
    specified bounds, such as motor positions, voltages, or temperatures.

    Attributes
    ----------
    bounds : tuple[float, float]
        The search domain of the DOF as (lower_bound, upper_bound).
    parameter_type : Literal["float", "int"]
        The data type of the DOF. Use "float" for continuous values or "int" for integer values.
    step_size : float | None, optional
        Minimum spacing (precision) along the axis. Since ``step_size`` does not define a
        grid origin, suggested points are quantized onto a ``step_size`` grid centered within
        ``bounds``; snap to specific hardware positions in the acquisition plan if needed.
    scaling : Literal["linear", "log"] | None, optional
        The scaling of the DOF. Use "log" for parameters that span orders of magnitude.

    Examples
    --------
    Define a continuous DOF with a name (for non-actuator parameters):

    >>> from bluesky_adaptive.scipy.configs import RangeDOF
    >>> dof = RangeDOF(name="voltage", bounds=(-10.0, 10.0), parameter_type="float")

    Define an integer DOF with a step size:

    >>> dof = RangeDOF(name="num_exposures", bounds=(1, 100), parameter_type="int", step_size=1)

    For examples with actuators, see :doc:`/tutorials/simple-experiment`.
    """

    name: str | None = None
    actuator: Actuator | str | None = None
    bounds: tuple[float, float]
    parameter_type: Literal["float", "int"]
    step_size: float | None = None
    scaling: Literal["linear", "log"] | None = None

    @property
    def parameter_name(self) -> str:
        """The parameter name used internally by Ax."""
        if isinstance(self.actuator, Actuator):
            param_name = self.actuator.name
        elif isinstance(self.actuator, str):
            param_name = self.actuator
        else:
            param_name = cast(str, self.name)
        return param_name

    def to_scipy_bounds(self) -> Bounds:
        """Convert DOF to the Scipy equivalent Bounds."""
        return Bounds(lb=self.bounds[0], ub=self.bounds[1])


@dataclass(frozen=True, kw_only=True)
class Objective:
    """
    An objective to optimize.

    An objective represents a measurable outcome that you want to optimize.
    The optimizer will try to minimize or maximize this outcome based on the
    acquired data and evaluation function.

    Attributes
    ----------
    name : str
        The name of the objective. This must match the key returned by the
        evaluation function for this outcome.
    minimize : bool
        Whether to minimize or maximize the objective. Set to True for minimization
        (e.g., reducing beam width) or False for maximization (e.g., increasing intensity).

    Examples
    --------
    Define an objective to maximize beam intensity:

    >>> from bluesky_adaptive.scipy.objective import Objective
    >>> objective = Objective(name="beam_intensity", minimize=False)

    Define an objective to minimize beam width:

    >>> objective = Objective(name="beam_width", minimize=True)
    """

    name: str
    minimize: bool


class SCP(StrEnum):
    """Enumeration of all optimizers currently supported/tested.

    #TODO all commented optimizers require jacobian and are currently suspended in impl until its clear that external
    # gradient sampling is necesary and clearly cross implementable. likely necesary for noisy opts but this is clearly
    # a usage defined addition.
    """

    Default = "L-BFGS-B"

    NELDER_MEAD = "Nelder-Mead"
    POWELL = "Powell"
    CG = "CG"
    BFGS = "BFGS"
    # Newton_CG = "Newton-CG"
    LBFGS = "L-BFGS-B"
    TNC = "TNC"
    COBYLA = "COBYLA"
    COBYQA = "COBYQA"
    SLSQP = "SLSQP"
    TRUST_CONSTR = "trust-constr"
    # DOGLEG = "dogleg"
    # Trust_NCG = "trust-ncg"
    # Trust_Exact = "trust-exact"
    # Trust_Krylov = "trust-krylov"

    DUAL_ANNEALING = "dual annealing"
    SHGO = "SHGO"


@dataclass
class ScipyCFG:
    """
    Configuration for a SciPy optimization problem and solver parameters.

    Bundles the degrees of freedom and objective with SciPy-specific solver,
    scaling, and finite-difference settings, as SciPy optimization routines are
    configured upfront rather than through an injectable generation strategy.

    ``max_iter`` sets SciPy's ``maxiter`` option, which dual annealing and SHGO apply to their local minimizer.
    ``None`` keeps SciPy's default.

    Attributes
    ----------
    dofs : Sequence[RangeDOF]
        Degrees of freedom defining the ordered optimization axes, including
        parameter names, bounds, and optional quantization step sizes.
    objective : Objective
        Single objective specifying the outcome key to optimize and whether to
        minimize or maximize it.
    optimizer : SCP, optional
        SciPy optimization algorithm to run. Defaults to ``SCP.Default``
        (``"L-BFGS-B"``).
    initial : Sequence[float] | None, optional
        Initial point in physical DOF coordinates, ordered to match ``dofs``.
        If ``None``, defaults to the midpoint of each DOF's bounds.
    rescale : Sequence[float] | float | None, optional
        Per-axis (or scalar) coordinate scale factor used to normalize
        anisotropic axes for SciPy solvers, which assume isotropic parameter
        scaling. Bounds and ``initial`` are divided by ``rescale`` in the
        solver's internal space, and suggested points are multiplied by
        ``rescale`` when mapped back to physical units. Smaller values give
        finer physical steps along that axis: for example, with axis step sizes
        ``[1.0, 1e-6]``, setting ``rescale=[1.0, 1e-3]`` and ``eps=1.0`` yields
        physical finite-difference steps of ``[1.0, 1e-3]``.
    max_iter : int | None, optional
        Maximum number of solver iterations forwarded to SciPy as ``maxiter``.
        Defaults to ``100``. Distinct from the ``iterations`` count passed to
        Bluesky Adaptive's optimization plan, since each solver iteration may
        require multiple function evaluations.
    eps : float | None, optional
        Step size in normalized coordinates for finite-difference gradient
        estimation, forwarded to SciPy as ``eps``. The effective physical step
        per axis is ``eps * rescale`` (with ``rescale`` defaulting to ``1.0``),
        which should be at least each axis's ``step_size``. If ``None``,
        SciPy's solver default is used.

    See Also
    --------
    RangeDOF : Continuous degree of freedom specification.
    Objective : Optimization objective specification.
    SCP : Supported SciPy optimization algorithms.
    bluesky_adaptive.scipy.Scipy : Agent interface consuming this configuration.

    Examples
    --------
    >>> from bluesky_adaptive.scipy import SCP, Objective, RangeDOF, ScipyCFG
    >>> dofs = [
    ...     RangeDOF(name="coarse_motor", bounds=(-10.0, 10.0), parameter_type="float", step_size=0.1),
    ...     RangeDOF(name="fine_piezo", bounds=(-1e-3, 1e-3), parameter_type="float", step_size=1e-6),
    ... ]
    >>> config = ScipyCFG(
    ...     dofs=dofs,
    ...     objective=Objective(name="intensity", minimize=False),
    ...     optimizer=SCP.LBFGS,
    ...     rescale=[1.0, 1e-4],
    ...     eps=1.0,
    ... )
    """

    dofs: Sequence[RangeDOF]
    objective: Objective
    # dof_constraints: Sequence[DOFConstraint] | None = None
    # outcome_constraints: Sequence[OutcomeConstraint] | None = None
    optimizer: SCP = SCP.Default
    initial: Sequence[float] | None = None
    rescale: Sequence[float] | float | None = None
    max_iter: int | None = None
    eps: float | None = None
