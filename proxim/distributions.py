"""Probability distributions (DST-1), fitting (DST-3) and spec parsing.

A distribution is a value-free description that samples with a caller-supplied
numpy Generator so streams stay independent (DST-4). Specs are plain dicts
with a `dist` key, and every numeric parameter may carry units.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np
from scipy import stats as sps
from scipy.special import ndtr as _ndtr, ndtri as _ndtri

from .units import to_base, UnitError


class DistributionError(ValueError):
    """Bad distribution specification."""


def _scalar(x):
    return float(x) if np.ndim(x) == 0 else x


class Distribution:
    """Base class. Subclasses implement _draw(rng, size) and mean()."""

    name: str = "base"

    def sample(self, rng: np.random.Generator, size: int | None = None):
        out = self._draw(rng, size)
        if size is None:
            return float(out)
        return np.asarray(out, dtype=float)

    def _draw(self, rng, size):  # pragma: no cover - abstract
        raise NotImplementedError

    def mean(self) -> float:  # pragma: no cover - abstract
        raise NotImplementedError

    def to_spec(self) -> dict[str, Any]:  # pragma: no cover - abstract
        raise NotImplementedError

    def __eq__(self, other):
        return type(self) is type(other) and self.to_spec() == other.to_spec()

    def __hash__(self):
        return hash(repr(self.to_spec()))

    def __repr__(self):
        return f"{type(self).__name__}({self.to_spec()})"


def _bounded(draw):
    """Decorator-free helper: resample outside [min, max] then clip."""
    return draw


def _cdf(p) -> np.ndarray:
    cdf = np.asarray(p, dtype=float).cumsum()
    cdf /= cdf[-1]
    return cdf


@dataclass(eq=False, repr=False)
class Constant(Distribution):
    value: float
    name = "constant"

    def _draw(self, rng, size):
        return self.value if size is None else np.full(size, self.value)

    def mean(self):
        return float(self.value)

    def to_spec(self):
        return {"dist": "constant", "value": self.value}


@dataclass(eq=False, repr=False)
class Uniform(Distribution):
    low: float
    high: float
    name = "uniform"

    def __post_init__(self):
        if self.high < self.low:
            raise DistributionError("uniform: high must be >= low")

    def _draw(self, rng, size):
        return rng.uniform(self.low, self.high, size)

    def mean(self):
        return (self.low + self.high) / 2

    def to_spec(self):
        return {"dist": "uniform", "low": self.low, "high": self.high}


@dataclass(eq=False, repr=False)
class Normal(Distribution):
    mu: float
    sigma: float
    min: float | None = None
    max: float | None = None
    name = "normal"

    def __post_init__(self):
        if self.sigma < 0:
            raise DistributionError("normal: std must be >= 0")

    def _draw(self, rng, size):
        if self.min is None and self.max is None:
            return rng.normal(self.mu, self.sigma, size)
        a = -np.inf if self.min is None else (self.min - self.mu) / (self.sigma or 1e-300)
        b = np.inf if self.max is None else (self.max - self.mu) / (self.sigma or 1e-300)
        if self.sigma == 0:
            v = min(max(self.mu, self.min if self.min is not None else -np.inf),
                    self.max if self.max is not None else np.inf)
            return v if size is None else np.full(size, v)
        if size is None and a < 6 and b > -6:
            # One draw by the inverse of the normal's own distribution function: scipy's generic rvs costs 200 times
            # a plain draw. Worked on whichever tail is nearer zero so the far tail keeps its precision.
            u = rng.uniform()
            if a > 0:
                pa, pb = _ndtr(-a), _ndtr(-b)
                z = -_ndtri(pa - u * (pa - pb))
            else:
                pa, pb = _ndtr(a), _ndtr(b)
                z = _ndtri(pa + u * (pb - pa))
            v = self.mu + self.sigma * float(z)
            lo = self.min if self.min is not None else -np.inf
            hi = self.max if self.max is not None else np.inf
            return min(max(v, lo), hi)
        return sps.truncnorm.rvs(a, b, loc=self.mu, scale=self.sigma, size=size, random_state=rng)

    def mean(self):
        if self.min is None and self.max is None:
            return float(self.mu)
        a = -np.inf if self.min is None else (self.min - self.mu) / self.sigma
        b = np.inf if self.max is None else (self.max - self.mu) / self.sigma
        return float(sps.truncnorm.mean(a, b, loc=self.mu, scale=self.sigma))

    def to_spec(self):
        d = {"dist": "normal", "mean": self.mu, "std": self.sigma}
        if self.min is not None:
            d["min"] = self.min
        if self.max is not None:
            d["max"] = self.max
        return d


@dataclass(eq=False, repr=False)
class LogNormal(Distribution):
    """Parameterized by the arithmetic mean and std of the variable itself."""
    mean_: float
    std: float
    name = "lognormal"

    def __init__(self, mean: float, std: float):
        if mean <= 0 or std < 0:
            raise DistributionError("lognormal: mean must be > 0 and std >= 0")
        self.mean_ = float(mean)
        self.std = float(std)

    @property
    def sigma(self):
        return math.sqrt(math.log(1 + (self.std / self.mean_) ** 2))

    @property
    def mu(self):
        return math.log(self.mean_) - self.sigma ** 2 / 2

    def _draw(self, rng, size):
        if self.std == 0:
            return self.mean_ if size is None else np.full(size, self.mean_)
        return rng.lognormal(self.mu, self.sigma, size)

    def mean(self):
        return self.mean_

    def to_spec(self):
        return {"dist": "lognormal", "mean": self.mean_, "std": self.std}


@dataclass(eq=False, repr=False)
class Exponential(Distribution):
    mean_: float
    name = "exponential"

    def __init__(self, mean: float):
        if mean <= 0:
            raise DistributionError("exponential: mean must be > 0")
        self.mean_ = float(mean)

    def _draw(self, rng, size):
        return rng.exponential(self.mean_, size)

    def mean(self):
        return self.mean_

    def to_spec(self):
        return {"dist": "exponential", "mean": self.mean_}


@dataclass(eq=False, repr=False)
class Gamma(Distribution):
    shape: float
    scale: float
    name = "gamma"

    def _draw(self, rng, size):
        return rng.gamma(self.shape, self.scale, size)

    def mean(self):
        return self.shape * self.scale

    def to_spec(self):
        return {"dist": "gamma", "shape": self.shape, "scale": self.scale}


@dataclass(eq=False, repr=False)
class Weibull(Distribution):
    shape: float
    scale: float
    name = "weibull"

    def _draw(self, rng, size):
        return self.scale * rng.weibull(self.shape, size)

    def mean(self):
        return self.scale * math.gamma(1 + 1 / self.shape)

    def to_spec(self):
        return {"dist": "weibull", "shape": self.shape, "scale": self.scale}


@dataclass(eq=False, repr=False)
class Triangular(Distribution):
    low: float
    mode: float
    high: float
    name = "triangular"

    def __post_init__(self):
        if not (self.low <= self.mode <= self.high):
            raise DistributionError("triangular: need low <= mode <= high")

    def _draw(self, rng, size):
        if self.low == self.high:
            return self.low if size is None else np.full(size, self.low)
        return rng.triangular(self.low, self.mode, self.high, size)

    def mean(self):
        return (self.low + self.mode + self.high) / 3

    def to_spec(self):
        return {"dist": "triangular", "low": self.low, "mode": self.mode, "high": self.high}


@dataclass(eq=False, repr=False)
class Erlang(Distribution):
    k: int
    mean_: float
    name = "erlang"

    def __init__(self, k: int, mean: float):
        if int(k) < 1 or mean <= 0:
            raise DistributionError("erlang: k >= 1 and mean > 0")
        self.k = int(k)
        self.mean_ = float(mean)

    def _draw(self, rng, size):
        return rng.gamma(self.k, self.mean_ / self.k, size)

    def mean(self):
        return self.mean_

    def to_spec(self):
        return {"dist": "erlang", "k": self.k, "mean": self.mean_}


@dataclass(eq=False, repr=False)
class Choice(Distribution):
    values: list
    weights: list[float] | None = None
    name = "choice"

    def __post_init__(self):
        self.values = list(self.values)
        if not self.values:
            raise DistributionError("choice: values must be non-empty")
        if self.weights is not None:
            if len(self.weights) != len(self.values):
                raise DistributionError("choice: weights and values must have the same length")
            total = float(sum(self.weights))
            if total <= 0:
                raise DistributionError("choice: weights must sum to a positive number")
            self.weights = [float(w) / total for w in self.weights]

    def sample(self, rng, size=None):
        if size is None and self.weights is not None:
            cdf = self.__dict__.get("_cdf")
            if cdf is None:
                cdf = self.__dict__["_cdf"] = _cdf(self.weights)
            idx = cdf.searchsorted(rng.random(), side="right")     # what rng.choice(p=...) does, without its checks
        else:
            idx = rng.choice(len(self.values), size=size, p=self.weights)
        if size is None:
            v = self.values[int(idx)]
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
        vals = np.asarray(self.values, dtype=object)[idx]
        try:
            return vals.astype(float)
        except (TypeError, ValueError):
            return vals

    def mean(self):
        w = self.weights or [1 / len(self.values)] * len(self.values)
        return float(sum(float(v) * p for v, p in zip(self.values, w)))

    def to_spec(self):
        d = {"dist": "choice", "values": list(self.values)}
        if self.weights is not None:
            d["weights"] = list(self.weights)
        return d


@dataclass(eq=False, repr=False)
class Empirical(Distribution):
    """Resamples from raw samples, or from a histogram (uniform within bins)."""
    samples: list[float] | None = None
    bins: list[float] | None = None
    counts: list[float] | None = None
    name = "empirical"

    def __post_init__(self):
        if self.samples is not None:
            self.samples = [float(s) for s in self.samples]
            if not self.samples:
                raise DistributionError("empirical: samples must be non-empty")
        elif self.bins is not None and self.counts is not None:
            if len(self.bins) != len(self.counts) + 1:
                raise DistributionError("empirical: need len(bins) == len(counts) + 1")
            self.bins = [float(b) for b in self.bins]
            self.counts = [float(c) for c in self.counts]
            if sum(self.counts) <= 0:
                raise DistributionError("empirical: counts must sum to > 0")
        else:
            raise DistributionError("empirical: give samples or bins+counts")

    def _draw(self, rng, size):
        cache = self.__dict__.get("_arrays")
        if cache is None:          # built once: converting a 2,000-value list on every draw was most of a run's time
            if self.samples is not None:
                cache = (np.asarray(self.samples),)
            else:
                cache = (np.asarray(self.counts) / sum(self.counts), np.asarray(self.bins[:-1]), np.asarray(self.bins[1:]))
            self.__dict__["_arrays"] = cache
        if self.samples is not None:
            arr = cache[0]
            return arr[rng.integers(0, len(arr), size=size)]
        p, los, his = cache
        if size is None:
            cdf = self.__dict__.get("_cdf")
            if cdf is None:
                cdf = self.__dict__["_cdf"] = _cdf(p)
            idx = int(cdf.searchsorted(rng.random(), side="right"))
            return rng.uniform(los[idx], his[idx])
        idx = rng.choice(len(p), size=size, p=p)
        return rng.uniform(los[idx], his[idx])

    def mean(self):
        if self.samples is not None:
            return float(np.mean(self.samples))
        mids = (np.asarray(self.bins[:-1]) + np.asarray(self.bins[1:])) / 2
        return float(np.average(mids, weights=self.counts))

    def percentile(self, q: float) -> float:
        if self.samples is not None:
            return float(np.percentile(self.samples, q))
        cum = np.cumsum(self.counts) / sum(self.counts)
        i = int(np.searchsorted(cum, q / 100, side="left"))
        i = min(i, len(self.counts) - 1)
        return float(self.bins[i + 1])

    def to_spec(self):
        if self.samples is not None:
            return {"dist": "empirical", "samples": list(self.samples)}
        return {"dist": "empirical", "bins": list(self.bins), "counts": list(self.counts)}


@dataclass(eq=False, repr=False)
class Scaled(Distribution):
    """Multiplies another distribution's samples by a factor (used for what-if scaling)."""
    base: Distribution
    factor: float
    name = "scaled"

    def _draw(self, rng, size):
        return self.base.sample(rng, size) * self.factor

    def mean(self):
        return self.base.mean() * self.factor

    def to_spec(self):
        return {"dist": "scaled", "base": self.base.to_spec(), "factor": self.factor}


_FAMILIES = {
    "constant": Constant, "uniform": Uniform, "normal": Normal, "lognormal": LogNormal,
    "exponential": Exponential, "gamma": Gamma, "weibull": Weibull, "triangular": Triangular,
    "erlang": Erlang, "choice": Choice, "empirical": Empirical, "scaled": Scaled,
}


def _num(spec: dict, key: str, dimension: str | None, required=True, default=None):
    if key not in spec:
        if required:
            raise DistributionError(f"{spec.get('dist')}: missing parameter {key!r}")
        return default
    try:
        return to_base(spec[key], dimension)
    except UnitError as e:
        raise DistributionError(str(e)) from None


def from_spec(spec: Any, dimension: str | None = None) -> Distribution:
    """Build a Distribution from a number, a unit string, or a dict with `dist`."""
    if isinstance(spec, Distribution):
        return spec
    if isinstance(spec, bool):
        raise DistributionError(f"cannot build a distribution from {spec!r}")
    if isinstance(spec, (int, float, str)):
        try:
            return Constant(to_base(spec, dimension))
        except UnitError as e:
            raise DistributionError(str(e)) from None
    if not isinstance(spec, dict) or "dist" not in spec:
        raise DistributionError(f"distribution spec must be a number, unit string, or dict with 'dist': {spec!r}")
    kind = str(spec["dist"]).lower()
    if kind not in _FAMILIES:
        raise DistributionError(f"unknown distribution {kind!r}; known: {sorted(_FAMILIES)}")
    try:
        if kind == "constant":
            return Constant(_num(spec, "value", dimension))
        if kind == "uniform":
            return Uniform(_num(spec, "low", dimension), _num(spec, "high", dimension))
        if kind == "normal":
            return Normal(_num(spec, "mean", dimension), _num(spec, "std", dimension),
                          _num(spec, "min", dimension, False), _num(spec, "max", dimension, False))
        if kind == "lognormal":
            return LogNormal(_num(spec, "mean", dimension), _num(spec, "std", dimension))
        if kind == "exponential":
            if "rate" in spec and "mean" not in spec:
                rate = to_base(spec["rate"], None)
                if rate <= 0:
                    raise DistributionError("exponential: rate must be > 0")
                return Exponential(1.0 / rate)
            return Exponential(_num(spec, "mean", dimension))
        if kind == "gamma":
            return Gamma(float(to_base(_req(spec, "shape"), None)), _num(spec, "scale", dimension))
        if kind == "weibull":
            return Weibull(float(to_base(_req(spec, "shape"), None)), _num(spec, "scale", dimension))
        if kind == "triangular":
            return Triangular(_num(spec, "low", dimension), _num(spec, "mode", dimension), _num(spec, "high", dimension))
        if kind == "erlang":
            return Erlang(int(_req(spec, "k")), _num(spec, "mean", dimension))
        if kind == "choice":
            if "values" not in spec:
                _missing(spec, "values")
            values = [_maybe_base(v, dimension) for v in spec["values"]]
            return Choice(values, spec.get("weights"))
        if kind == "empirical":
            if "samples" in spec:
                return Empirical(samples=[_maybe_base(v, dimension) for v in spec["samples"]])
            return Empirical(bins=[_maybe_base(v, dimension) for v in spec.get("bins", [])],
                             counts=spec.get("counts"))
        if kind == "scaled":
            return Scaled(from_spec(_req(spec, "base"), dimension), float(spec.get("factor", 1.0)))
    except UnitError as e:
        raise DistributionError(str(e)) from None
    raise DistributionError(f"unhandled distribution {kind!r}")  # pragma: no cover


def _missing(spec, key):
    raise DistributionError(f"{spec.get('dist')}: missing parameter {key!r}")


def _req(spec, key):
    if key not in spec:
        _missing(spec, key)
    return spec[key]


def _maybe_base(v, dimension):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            return to_base(v, dimension)
        except UnitError:
            return v
    return v


# ---------------------------------------------------------------------------
# Fitting (DST-3)
# ---------------------------------------------------------------------------

@dataclass
class FitResult:
    family: str
    params: dict[str, float]
    aic: float
    ks_statistic: float
    p_value: float
    n: int = 0
    notes: list[str] = field(default_factory=list)

    def to_distribution(self) -> Distribution:
        return from_spec({"dist": self.family, **self.params})

    def to_dict(self) -> dict[str, Any]:
        return {"family": self.family, "params": self.params, "aic": self.aic,
                "ks_statistic": self.ks_statistic, "p_value": self.p_value, "n": self.n}


def fit(samples: Sequence[float], families: Sequence[str] | None = None) -> list[FitResult]:
    """Fit standard families to samples; return results sorted by AIC (best first).

    Empirical is always possible, so it is not ranked here; use
    Empirical(samples) when no family fits well (low p_value).
    """
    x = np.asarray(samples, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n == 0:
        raise DistributionError("fit: no finite samples")
    if np.ptp(x) == 0:
        return [FitResult("constant", {"value": float(x[0])}, -math.inf, 0.0, 1.0, n)]
    families = list(families or ["normal", "lognormal", "exponential", "gamma", "weibull", "uniform", "triangular"])
    results: list[FitResult] = []
    positive = bool(np.all(x > 0))
    for fam in families:
        try:
            r = _fit_one(fam, x, positive)
        except Exception as e:  # noqa: BLE001 - a family that fails to fit is simply skipped
            r = None
            _ = e
        if r is not None:
            r.n = n
            results.append(r)
    results.sort(key=lambda r: r.aic)
    return results


def _aic(k: int, loglik: float) -> float:
    return 2 * k - 2 * loglik


def _fit_one(fam: str, x: np.ndarray, positive: bool) -> FitResult | None:
    if fam == "normal":
        mu, sigma = float(np.mean(x)), float(np.std(x, ddof=0))
        if sigma <= 0:
            return None
        ll = float(np.sum(sps.norm.logpdf(x, mu, sigma)))
        ks = sps.kstest(x, "norm", args=(mu, sigma))
        params = {"mean": mu, "std": sigma}
        if positive:
            params["min"] = 0.0
        return FitResult(fam, params, _aic(2, ll), float(ks.statistic), float(ks.pvalue))
    if fam == "lognormal":
        if not positive:
            return None
        s, loc, scale = sps.lognorm.fit(x, floc=0)
        ll = float(np.sum(sps.lognorm.logpdf(x, s, 0, scale)))
        ks = sps.kstest(x, "lognorm", args=(s, 0, scale))
        mean = float(scale * math.exp(s ** 2 / 2))
        std = float(mean * math.sqrt(math.exp(s ** 2) - 1))
        return FitResult(fam, {"mean": mean, "std": std}, _aic(2, ll), float(ks.statistic), float(ks.pvalue))
    if fam == "exponential":
        if not positive:
            return None
        mean = float(np.mean(x))
        ll = float(np.sum(sps.expon.logpdf(x, 0, mean)))
        ks = sps.kstest(x, "expon", args=(0, mean))
        return FitResult(fam, {"mean": mean}, _aic(1, ll), float(ks.statistic), float(ks.pvalue))
    if fam == "gamma":
        if not positive:
            return None
        a, loc, scale = sps.gamma.fit(x, floc=0)
        ll = float(np.sum(sps.gamma.logpdf(x, a, 0, scale)))
        ks = sps.kstest(x, "gamma", args=(a, 0, scale))
        return FitResult(fam, {"shape": float(a), "scale": float(scale)}, _aic(2, ll), float(ks.statistic), float(ks.pvalue))
    if fam == "weibull":
        if not positive:
            return None
        c, loc, scale = sps.weibull_min.fit(x, floc=0)
        ll = float(np.sum(sps.weibull_min.logpdf(x, c, 0, scale)))
        ks = sps.kstest(x, "weibull_min", args=(c, 0, scale))
        return FitResult(fam, {"shape": float(c), "scale": float(scale)}, _aic(2, ll), float(ks.statistic), float(ks.pvalue))
    if fam == "uniform":
        lo, hi = float(x.min()), float(x.max())
        ll = float(np.sum(sps.uniform.logpdf(x, lo, hi - lo)))
        ks = sps.kstest(x, "uniform", args=(lo, hi - lo))
        return FitResult(fam, {"low": lo, "high": hi}, _aic(2, ll), float(ks.statistic), float(ks.pvalue))
    if fam == "triangular":
        lo, hi = float(x.min()), float(x.max())
        c, loc, scale = sps.triang.fit(x, floc=lo, fscale=hi - lo)
        c = min(max(c, 0.0), 1.0)
        ll = float(np.sum(sps.triang.logpdf(x, c, lo, hi - lo)))
        ks = sps.kstest(x, "triang", args=(c, lo, hi - lo))
        return FitResult(fam, {"low": lo, "mode": lo + c * (hi - lo), "high": hi}, _aic(3, ll),
                         float(ks.statistic), float(ks.pvalue))
    return None


def summarize_samples(obj):
    """Replace long empirical sample lists with a short summary string, for printing or for an agent."""
    if isinstance(obj, dict):
        if obj.get("dist") == "empirical" and isinstance(obj.get("samples"), list) and len(obj["samples"]) > 8:
            xs = sorted(obj["samples"])
            return {"dist": "empirical", "samples": f"<{len(xs)} values, min {xs[0]:.4g}, median {xs[len(xs) // 2]:.4g}, "
                                                    f"max {xs[-1]:.4g}>"}
        return {k: summarize_samples(v) for k, v in obj.items()}
    if isinstance(obj, list) and len(obj) > 8 and all(isinstance(r, dict) and "dist" not in r for r in obj) \
            and any("at" in r for r in obj):                # a long replay list: say how many and over how long
        ats = [r["at"] for r in obj if isinstance(r.get("at"), (int, float))]
        return f"<{len(obj)} items" + (f", at {min(ats):.4g} to {max(ats):.4g} s>" if ats else ">")
    if isinstance(obj, list):
        return [summarize_samples(v) for v in obj]
    return obj
