"""Built-in optimizer over declared parameter ranges (EXP-4)."""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from .errors import ProximError
from .units import UnitError, to_base
from .experiments import RunConfig, default_workers, run_replications
from .expr import Expression, ExpressionError
from .model import Model

PARAM_TYPES = ("int", "float", "scale", "choice", "bool")


class OptimizeError(ProximError, ValueError):
    """Bad parameter space or objective."""


SPEC_KEYS = ("type", "low", "high", "values", "steps", "step", "log")


@dataclass
class ParamSpec:
    path: str
    type: str
    low: float | None = None
    high: float | None = None
    values: list[Any] | None = None
    steps: int = 5
    log: bool = False
    step: float | None = None       # the distance between grid points, in place of their number

    def __post_init__(self):
        if self.step is not None:
            if self.type not in ("int", "float", "scale") or self.log:
                raise OptimizeError(f"{self.path}: step is the distance between the grid points of an int or float "
                                    f"parameter (not a log one)")
            try:
                self.step = float(to_base(self.step, None) if isinstance(self.step, str) else self.step)
            except UnitError as e:
                raise OptimizeError(f"{self.path}: {e}") from None
            if self.step <= 0:
                raise OptimizeError(f"{self.path}: step must be above 0")
        if self.type not in PARAM_TYPES:
            raise OptimizeError(f"{self.path}: unknown parameter type {self.type!r}; use one of {PARAM_TYPES}")
        if self.type in ("int", "float", "scale"):
            if self.low is None or self.high is None:
                raise OptimizeError(f"{self.path}: {self.type} parameters need low and high")
            try:        # "5 us", "2 min": bounds may carry units like any other quantity
                self.low, self.high = (to_base(v, None) if isinstance(v, str) else v for v in (self.low, self.high))
            except UnitError as e:
                raise OptimizeError(f"{self.path}: {e}") from None
            if self.high < self.low:
                raise OptimizeError(f"{self.path}: high must be >= low")
            if self.type == "scale" and self.low <= 0:
                raise OptimizeError(f"{self.path}: scale factors must be > 0")
        if self.type == "choice" and not self.values:
            raise OptimizeError(f"{self.path}: choice parameters need values")

    def sample(self, rng: np.random.Generator) -> Any:
        if self.type == "int":
            return int(rng.integers(int(self.low), int(self.high) + 1))
        if self.type in ("float", "scale"):
            if self.log:
                return float(math.exp(rng.uniform(math.log(self.low), math.log(self.high))))
            return float(rng.uniform(self.low, self.high))
        if self.type == "choice":
            return self.values[int(rng.integers(0, len(self.values)))]
        return bool(rng.integers(0, 2))

    def grid(self) -> list[Any]:
        if self.step is not None:
            n = int(math.floor((self.high - self.low) / self.step + 1e-9)) + 1
            points = [self.low + i * self.step for i in range(n)]
            return [int(round(v)) for v in points] if self.type == "int" else [float(v) for v in points]
        if self.type == "int":
            lo, hi = int(self.low), int(self.high)
            n = hi - lo + 1
            if n <= self.steps * 4:
                return list(range(lo, hi + 1))
            return sorted({int(round(v)) for v in np.linspace(lo, hi, self.steps)})
        if self.type in ("float", "scale"):
            if self.log:
                return [float(v) for v in np.geomspace(self.low, self.high, self.steps)]
            return [float(v) for v in np.linspace(self.low, self.high, self.steps)]
        if self.type == "choice":
            return list(self.values)
        return [False, True]

    def to_override(self, value: Any) -> Any:
        return {"scale": float(value)} if self.type == "scale" else value

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": self.type}
        if self.low is not None:
            d["low"] = self.low
        if self.high is not None:
            d["high"] = self.high
        if self.values is not None:
            d["values"] = self.values
        if self.log:
            d["log"] = True
        if self.step is not None:
            d["step"] = self.step
        return d


@dataclass
class ParameterSpace:
    params: list[ParamSpec] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | "ParameterSpace") -> "ParameterSpace":
        if isinstance(d, ParameterSpace):
            return d
        if not isinstance(d, dict) or not d:
            raise OptimizeError("parameter space must be a non-empty mapping of path -> {type, low, high | values}")
        out = []
        for path, spec in d.items():
            if isinstance(spec, list):
                out.append(ParamSpec(path, "choice", values=spec))
            elif isinstance(spec, dict):
                extra = set(spec) - set(SPEC_KEYS)
                if extra:
                    import difflib
                    near = difflib.get_close_matches(sorted(extra)[0], SPEC_KEYS, n=1)
                    raise OptimizeError(f"{path}: unknown key {sorted(extra)[0]!r}"
                                        + (f"; did you mean {near[0]!r}?" if near else "")
                                        + f" (a parameter has {', '.join(SPEC_KEYS)})")
                out.append(ParamSpec(path, spec.get("type", "float"), spec.get("low"), spec.get("high"),
                                     spec.get("values"), int(spec.get("steps", 5)), bool(spec.get("log", False)),
                                     spec.get("step")))
            else:
                raise OptimizeError(f"{path}: parameter spec must be a mapping or a list of choices")
        return cls(out)

    def sample(self, rng: np.random.Generator) -> dict[str, Any]:
        return {p.path: p.sample(rng) for p in self.params}

    def grid(self) -> list[dict[str, Any]]:
        return [dict(zip([p.path for p in self.params], combo)) for combo in itertools.product(*(p.grid() for p in self.params))]

    def to_overrides(self, values: dict[str, Any]) -> dict[str, Any]:
        return {p.path: p.to_override(values[p.path]) for p in self.params}

    def to_dict(self) -> dict[str, Any]:
        return {p.path: p.to_dict() for p in self.params}


def make_objective(objective: Any) -> Callable[[dict[str, float]], float]:
    """Objective: a metric path, {"expr": "..."} over m[path], or a callable(flat_metrics) -> float."""
    if callable(objective):
        return objective
    if isinstance(objective, str):
        def f(m: dict[str, float]) -> float:
            if objective not in m:
                from .errors import unknown_metric
                raise OptimizeError("objective " + unknown_metric(objective, m))
            return float(m[objective])
        return f
    if isinstance(objective, dict) and "expr" in objective:
        try:
            expr = Expression(objective["expr"])
        except ExpressionError as e:
            raise OptimizeError(str(e)) from None

        def g(m: dict[str, float]) -> float:
            try:
                return float(expr.evaluate({"m": m}))
            except ExpressionError as e:
                raise OptimizeError(f"{e} (an objective expression reads metrics as m[\"path\"], for example "
                                    f"m[\"cost.spend\"] / m[\"items.job.completed\"])") from None
        return g
    raise OptimizeError("objective must be a metric path, {'expr': ...} or a callable")


def _bound(value, metric, which):
    """A constraint's bound as a number: '1 min' on a time metric is 60."""
    if value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return value
    from .analysis import metric_dimension
    from .units import to_base
    dim = metric_dimension(str(metric))
    try:
        return float(to_base(value, dim if dim in ("time", "data") else "dimensionless"))
    except Exception:
        raise OptimizeError(f"constraint on {metric}: {which} {value!r} is not a number"
                            + (f" or a {dim}" if dim in ("time", "data") else "")) from None


def _check_constraints(constraints: list[dict] | None, means: dict[str, float]) -> tuple[bool, list[dict]]:
    details = []
    ok = True
    for c in constraints or []:
        metric = c.get("metric")
        val = means.get(metric)
        lo, hi = (_bound(c.get(k), metric, k) for k in ("min", "max"))
        satisfied = val is not None
        if satisfied and lo is not None and val < lo:
            satisfied = False
        if satisfied and hi is not None and val > hi:
            satisfied = False
        ok = ok and satisfied
        details.append({"metric": metric, "value": val, "min": lo, "max": hi, "satisfied": satisfied})
    return ok, details


def optimize(model: Model, space: dict | ParameterSpace, objective: Any, config: RunConfig | dict, minimize: bool = True,
             trials: int = 20, replications: int = 1, method: str = "random", seed: int = 0, constraints: list[dict] | None = None,
             parallel: bool = True, workers: int | None = None, base_seed: int = 0, objective_name: str | None = None,
             refine: int = 0) -> dict[str, Any]:
    """Search the parameter space for the best objective. Methods: random, grid, bayesian (Optuna).

    `refine` spends up to that many further trials closing in on the best one found: each numeric parameter in
    turn is moved a step up and down (a quarter of its range at first, halved when no move helps) on the same
    seeds, so a search that landed near a good value ends on it."""
    ps = ParameterSpace.from_dict(space)
    obj = make_objective(objective)
    cfg = RunConfig.from_dict(config)
    for i in range(max(len(p.grid()) for p in ps.params)):      # every value of every parameter, before any run
        model.with_overrides(ps.to_overrides({p.path: p.grid()[min(i, len(p.grid()) - 1)] for p in ps.params}))
    results: list[dict[str, Any]] = []
    sign = 1.0 if minimize else -1.0
    rng = np.random.default_rng(seed)
    seen: set[str] = set()

    model_dict = model.to_dict()
    random_seen: list[bool] = []
    seeds = [base_seed + i for i in range(replications)]
    from . import experiments as _exp
    if _exp.on_progress is not None and _exp.expected_runs is None:     # for the "still running" note: the whole search
        _exp.expected_runs = ((len(ps.grid()) if method == "grid" else trials) + max(0, refine)) * replications

    def evaluate_many(many: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Several settings at once: all their runs go to the worker pool together, so a search uses every core
        and not only as many as it has replications."""
        from .experiments import ReplicationSet, Scenario, _execute
        each = [ps.to_overrides(values) for values in many]
        jobs = [(model_dict, overrides, s, cfg.to_dict()) for overrides in each for s in seeds]
        got = _execute(jobs, parallel, workers, draws_at_random=bool(random_seen))
        n = len(seeds)
        if n > 1 and not any("stands_for_seed" in g for g in got):
            random_seen.append(True)        # seeds give different runs: later batches need not find that out again
        return [finish(values, overrides, ReplicationSet(Scenario("trial", overrides), seeds, got[i * n:(i + 1) * n]))
                for i, (values, overrides) in enumerate(zip(many, each))]

    def evaluate(values: dict[str, Any]) -> dict[str, Any]:
        return evaluate_many([values])[0]

    def finish(values: dict[str, Any], overrides: dict[str, Any], reps) -> dict[str, Any]:
        per_rep = [obj(f) for f in reps.flat]
        from .experiments import _ci
        ci = _ci(np.asarray(per_rep, dtype=float))
        means = {k: float(np.nanmean(reps.metric(k))) for k in reps.metrics()}
        feasible, details = _check_constraints(constraints, means)
        trial = {"params": values, "overrides": overrides, "objective": ci, "feasible": feasible,
                 "constraints": details, "replications": replications, "seeds": list(reps.seeds),
                 "metrics": {c["metric"]: means.get(c["metric"]) for c in (constraints or []) if c.get("metric")}}
        if reps.results:
            from .analysis import unstable_parts
            parts = unstable_parts(reps.results[0])
            if parts:
                trial["unstable"] = parts
        results.append(trial)
        return trial

    def key(values):
        return repr(sorted(values.items()))

    tried: dict[str, dict] = {}
    if method == "grid":
        evaluate_many(ps.grid())
    elif method == "random":
        attempts, picked = 0, []
        while len(picked) < trials and attempts < trials * 20:
            attempts += 1
            values = ps.sample(rng)
            k = key(values)
            if k in seen and attempts < trials * 10:
                continue
            seen.add(k)
            picked.append(values)
        evaluate_many(picked)
    elif method in ("bayesian", "optuna", "tpe"):
        try:
            import optuna
        except ImportError:  # pragma: no cover
            raise OptimizeError("bayesian optimization needs optuna, which is an extra: in this project run it as "
                                "`uv run --extra optimize proxim optimize ...` (elsewhere: pip install 'proxim[optimize]'); "
                                "--method random or grid need nothing more") from None
        optuna.logging.set_verbosity(optuna.logging.WARNING)
        study = optuna.create_study(direction="minimize" if minimize else "maximize",
                                    sampler=optuna.samplers.TPESampler(seed=seed))

        def suggested(trial):
            values = {}
            for p in ps.params:
                if p.type == "int":
                    values[p.path] = trial.suggest_int(p.path, int(p.low), int(p.high))
                elif p.type in ("float", "scale"):
                    values[p.path] = trial.suggest_float(p.path, p.low, p.high, log=p.log)
                elif p.type == "choice":
                    values[p.path] = trial.suggest_categorical(p.path, list(p.values))
                else:
                    values[p.path] = trial.suggest_categorical(p.path, [False, True])
            return values

        # asked a batch at a time, so the batch's runs share the worker pool: the search learns a little less from
        # each trial than one at a time would, and takes a fraction of the time
        import os
        batch = max(1, min(8, (workers or default_workers()) // max(1, replications))) if parallel else 1
        left = trials
        while left > 0:
            asked = [study.ask() for _ in range(min(batch, left))]
            left -= len(asked)
            proposals = [suggested(t) for t in asked]
            new = {}
            for values in proposals:
                if key(values) not in tried:          # a setting it comes back to is not run again
                    new.setdefault(key(values), values)
            for k, t in zip(new, evaluate_many(list(new.values()))):
                tried[k] = t
            for trial, values in zip(asked, proposals):
                t = tried[key(values)]
                v = t["objective"]["mean"]
                if not t["feasible"]:
                    v = v + sign * abs(v) * 10 + sign * 1e6
                study.tell(trial, v)
    else:
        raise OptimizeError(f"unknown method {method!r}; use random, grid or bayesian")

    def step(p: ParamSpec, v, frac: float):
        if p.type == "scale" or p.log:
            new = float(v) * math.exp(frac * math.log(p.high / p.low)) if p.low > 0 and p.high > p.low else float(v)
        else:
            new = float(v) + frac * (p.high - p.low)
        new = min(max(new, p.low), p.high)
        if p.type == "int":
            new = int(round(new))
            if new == v:
                new = int(min(max(v + (1 if frac > 0 else -1), p.low), p.high))
        return new

    numeric = [p for p in ps.params if p.type in ("int", "float", "scale")]
    start = [t for t in results if t["feasible"] and t["objective"]["mean"] is not None]
    if refine > 0 and numeric and start:
        cur = min(start, key=lambda t: sign * t["objective"]["mean"])
        frac, used = 0.25, 0
        while used < refine and frac >= 0.01:
            # every neighbour of the best so far, one step up and one down in each parameter, goes to the workers at once
            around = []
            for p in numeric:
                for direction in (1, -1):
                    values = {**cur["params"], p.path: step(p, cur["params"][p.path], direction * frac)}
                    k = key(values)
                    if k in seen or values[p.path] == cur["params"][p.path] or len(around) >= refine - used:
                        continue
                    seen.add(k)
                    around.append(values)
            better = None
            for t in evaluate_many(around) if around else []:
                t["phase"] = "refine"
                used += 1
                if t["feasible"] and t["objective"]["mean"] is not None \
                        and sign * t["objective"]["mean"] < sign * (better or cur)["objective"]["mean"]:
                    better = t
            if better is not None:
                cur = better
            else:
                frac /= 2

    feasible = [t for t in results if t["feasible"] and t["objective"]["mean"] is not None]
    pool = feasible or results
    best = min(pool, key=lambda t: sign * t["objective"]["mean"]) if pool else None
    out = {"method": "bayesian" if method in ("optuna", "tpe") else method, "objective": objective_name or
           (objective if isinstance(objective, (str, dict)) else "custom"), "minimize": minimize, "space": ps.to_dict(),
           "config": cfg.to_dict(), "trials": results, "best": best, "n_feasible": len(feasible)}
    notes = []
    if method == "grid" and len(ps.grid()) != trials:
        notes.append(f"A grid runs every combination of the values ({len(ps.grid())} here), whatever --trials says: "
                     "fewer points come from a larger `step`, a smaller `steps`, or `values: [...]` in the space.")
    elif tried and len(tried) < trials:
        notes.append(f"{trials - len(tried)} of the {trials} trials came back to a setting already run, and were not "
                     f"run again: {len(tried)} settings were tried.")
    unstable = [t for t in results if t.get("unstable")]
    if unstable:
        which = "every setting tried" if len(unstable) == len(results) else f"{len(unstable)} of the {len(results)} settings tried"
        notes.append(f"Not in a steady state in {which}"
                     + (", the best one included" if best is not None and best.get("unstable") else "")
                     + f" ({', '.join(unstable[0]['unstable'][:3])}): work piles up there, so the figures depend on the "
                       "length of the run, and a time measured on finished items leaves out those still waiting.")
    ranked = sorted((t for t in pool if t is not best), key=lambda t: sign * t["objective"]["mean"]) if best is not None else []
    if ranked and replications < 3 and best["objective"]["mean"]:
        gap = abs(ranked[0]["objective"]["mean"] - best["objective"]["mean"]) / abs(best["objective"]["mean"])
        if gap < 0.05:
            notes.append(f"The best setting beats the next by {gap:.1%} on {replications} run"
                         f"{'s' if replications > 1 else ''} each: that may be chance. More replications "
                         "(--replications 5) say whether it is.")
    out["notes"] = notes
    if best is not None:
        out["model"] = model.with_overrides(best["overrides"]).to_dict()
    return out
