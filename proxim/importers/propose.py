"""Turn a MeasurementRun into library specs with fitted distributions (IMP-5, DST-3)."""
from __future__ import annotations

import re

from typing import Any

import numpy as np

from ..distributions import fit, from_spec, Empirical, DistributionError
from ..specs import Spec, Provenance
from .base import MeasurementRun


def _py(obj: Any) -> Any:
    """Plain Python numbers throughout (YAML and JSON cannot represent numpy scalars)."""
    if isinstance(obj, dict):
        return {k: _py(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_py(v) for v in obj]
    if isinstance(obj, np.generic):
        return obj.item()
    return obj


def fit_samples(samples: list[float]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (distribution spec, fit report) for a list of samples."""
    spec, report = _fit_samples(samples)
    return _py(spec), _py(report)


def _fit_samples(samples: list[float]) -> tuple[dict[str, Any], dict[str, Any]]:
    x = np.asarray(samples, dtype=float)
    n = len(x)
    if n == 0:
        raise DistributionError("no samples")
    if n == 1 or np.ptp(x) == 0:
        return {"dist": "constant", "value": float(x[0])}, {"family": "constant", "n": n, "params": {"value": float(x[0])},
                                                           "aic": None, "ks_statistic": 0.0, "p_value": 1.0}
    results = fit(x)
    best = results[0]
    report = best.to_dict()
    report["alternatives"] = [r.to_dict() for r in results[1:4]]
    spec = best.to_distribution().to_spec()
    if best.p_value < 0.01 and n >= 30:
        report["note"] = "poor parametric fit; empirical distribution used"
        spec = _empirical_spec(x)
    report["check"] = _check_spec(spec, x)
    if n >= 30 and spec.get("dist") != "empirical" and max(abs(v) for v in report["check"].values()) > 0.10:
        # the best family passed its test and still misses the samples' own mean, median or p95 by over 10%
        report["note"] = (f"{best.family} fit misses the samples (mean {report['check']['mean']:+.0%}, p50 "
                          f"{report['check']['p50']:+.0%}, p95 {report['check']['p95']:+.0%}); empirical distribution used")
        spec = _empirical_spec(x)
        report["check"] = _check_spec(spec, x)
    return spec, report


MAX_EMPIRICAL = 2000


def _empirical_spec(x: np.ndarray) -> dict[str, Any]:
    """The samples themselves, or for a long list the means of MAX_EMPIRICAL equal-count groups of the sorted
    samples: that keeps the mean exactly and the shape to 1/MAX_EMPIRICAL, outliers included. (Equal-width bins
    did not: one 60 ms outlier among 26,000 reads near 129 us put them all in one bin over a millisecond wide.)"""
    if len(x) <= MAX_EMPIRICAL:
        return Empirical(samples=[float(v) for v in x]).to_spec()
    return Empirical(samples=[float(v) for v in condense(x, MAX_EMPIRICAL)]).to_spec()


def condense(x, m: int) -> np.ndarray:
    """Means of m groups of the sorted samples, every group the same length (a fraction of a sample at the edges
    when the count is not a multiple of m), so the mean of the result is the mean of the samples."""
    x = np.sort(np.asarray(x, dtype=float))
    n = len(x)
    if n <= m:
        return x
    total = np.concatenate([[0.0], np.cumsum(x)])
    edges = np.arange(m + 1) * (n / m)
    return np.diff(np.interp(edges, np.arange(n + 1), total)) / (n / m)


def _check_spec(spec: dict[str, Any], x: np.ndarray) -> dict[str, float]:
    """Relative error of the proposed distribution's mean, median and p95 against the samples it came from."""
    if spec.get("dist") == "empirical" and spec.get("samples"):
        d = np.asarray(spec["samples"], dtype=float)
    else:
        dist = from_spec(spec)
        rng = np.random.default_rng(12345)
        d = np.array([dist.sample(rng) for _ in range(4000)])
    out = {}
    for name, a, b in (("mean", d.mean(), x.mean()), ("p50", np.median(d), np.median(x)),
                       ("p95", np.percentile(d, 95), np.percentile(x, 95))):
        out[name] = round(float((a - b) / b), 4) if b else 0.0
    return out


def spec_slug(component: str) -> str:
    """Spec-name form of a measured component name: one path segment per '/' in a job/step name,
    lower case, words joined by '-' ("test/Run the test suite" -> "test/run-the-test-suite")."""
    job, sep, rest = component.partition("/")
    def seg(x: str) -> str:
        x = re.sub(r"[^a-z0-9]+", "-", x.lower()).strip("-")
        return x or "x"
    return seg(job) + (("/" + seg(rest)) if sep else "")


def _fit_note(report: dict[str, Any], what: str) -> str:
    if report.get("note"):
        return f"{what}: {report['n']} samples; {report['note']} (best parametric: {report['family']})"
    return f"fit {report['family']} to {report['n']} {what}"


def _failure_rate(run: MeasurementRun, comp: str) -> float | None:
    """Share of records whose `conclusion` attribute is a failure, or None when conclusions are absent or all good."""
    concl = [r.get("attrs", {}).get("conclusion") for r in run.records if r["component"] == comp]
    concl = [c for c in concl if c is not None]
    if not concl:
        return None
    failed = sum(1 for c in concl if str(c).lower() in ("failure", "failed", "error", "timed_out", "cancelled", "canceled"))
    return round(failed / len(concl), 4) if failed else None


def _kinds(run: MeasurementRun, comp: str) -> set[str]:
    return {r.get("kind") for r in run.records if r["component"] == comp}


def arrival_profile(run: MeasurementRun, comp: str, tz_offset_hours: float = 0.0) -> list[float] | None:
    """24 hourly weights (mean 1) from a component's arrival instants (`end` of each gap record), or None."""
    if run.metadata.get("time_base") == "relative":  # seconds since a trace began say nothing about the hour
        return None
    ends = [r["end"] for r in run.records if r["component"] == comp and r.get("end") is not None]
    if len(ends) < 24:
        return None
    counts = [0] * 24
    for t in ends:
        local = t + tz_offset_hours * 3600.0
        counts[int((local % 86400.0) // 3600.0)] += 1
    mean = sum(counts) / 24.0
    return [round(c / mean, 4) for c in counts]


def arrival_clusters(run: MeasurementRun, comp: str, window: float) -> tuple[list[float], list[int]]:
    """Group a component's arrival instants into bursts: instants within `window` seconds of the
    previous one belong to the same burst. Returns the gaps between burst starts and the burst sizes."""
    instants = set()
    for r in run.records:
        if r["component"] == comp:
            for key in ("start", "end"):
                if r.get(key) is not None:
                    instants.add(float(r[key]))
    ts = sorted(instants)
    if len(ts) < 2:
        return [], [1] * len(ts)
    starts, sizes = [ts[0]], [1]
    for a, b in zip(ts, ts[1:]):
        if b - a <= window:
            sizes[-1] += 1
        else:
            starts.append(b)
            sizes.append(1)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    return gaps, sizes


def propose_specs(run: MeasurementRun, prefix: str, author: str | None = None, min_samples: int = 1,
                  tz_offset_hours: float = 0.0, burst_window: float | None = None) -> tuple[list[Spec], list[dict]]:
    """Fit a spec per measured component. `burst_window` (seconds) folds arrivals that land within
    that window of each other into one arrival with a `burst` of several items."""
    specs: list[Spec] = []
    fits: list[dict] = []
    summary = run.summary()
    for comp in run.components():
        extra = run.extras.get(comp, {})
        samples = run.durations(comp)
        prov = Provenance(source="measurement", measurement_id=run.id, date=run.collected_at[:10] or None, author=author)
        name = f"{prefix}/{spec_slug(comp)}"
        kinds = _kinds(run, comp)
        if kinds == {"arrival"} and len(samples) >= max(1, min_samples):
            burst_sizes: list[int] = []
            if burst_window is not None:
                gaps, burst_sizes = arrival_clusters(run, comp, burst_window)
                if len(gaps) >= max(1, min_samples):
                    samples = gaps
            dist_spec, report = fit_samples(samples)
            report["component"] = comp
            fits.append(report)
            params: dict[str, Any] = {"interarrival": dist_spec}
            profile = arrival_profile(run, comp, tz_offset_hours)
            note = _fit_note(report, "arrival gaps" if not burst_sizes else f"gaps between bursts (window {burst_window:g} s)")
            if burst_sizes and max(burst_sizes) > 1:
                params["burst"] = {"dist": "empirical", "samples": [int(x) for x in burst_sizes]}
                note += (f"; burst sizes from {len(burst_sizes)} bursts of {sum(burst_sizes)} instants "
                         f"(mean {sum(burst_sizes) / len(burst_sizes):.2f} per burst)")
            if profile is not None:
                params["profile"] = profile
                note += f"; hourly profile from {len(samples) + 1} instants (tz offset {tz_offset_hours:+g} h)"
            specs.append(Spec(name=name, type="Source", description=f"Arrival process {comp!r} measured from {run.source}",
                              tags=[run.source, "measured", "arrivals"], params=params,
                              provenance=prov.model_copy(update={"notes": note})))
            continue
        waits = [w for w in run.waits(comp) if w is not None]
        if waits and len(waits) >= max(1, min_samples) and ("/" not in comp or run.source == "blktrace"):
            wd, wreport = fit_samples(waits)
            wreport["component"] = comp + " (wait)"
            fits.append(wreport)
            wait_only = not samples
            specs.append(Spec(name=name if wait_only else f"{name}-wait", type="Delay",
                              description=(f"Measured wait {comp!r} from {run.source}" if wait_only
                                           else f"Queue wait before {comp!r} measured from {run.source}"
                                           + ("; a Server with a capacity already produces this wait by queueing, so use "
                                              "this Delay in place of that queue (or to check it), not in front of it"
                                              if "queue_depth" in extra else "")),
                              tags=[run.source, "measured", "wait"], params={"delay": wd},
                              provenance=prov.model_copy(update={"notes": _fit_note(wreport, "waits")})))
            if wait_only:
                continue
        if "bandwidth" in extra and (not samples or extra.get("protocol")):
            spec = Spec(name=name, type="ProcessorSharingServer", description=f"Link measured by {run.source}",
                        tags=[run.source, "measured"], params={"rate": float(extra["bandwidth"]), "work_from": "size"},
                        provenance=prov.model_copy(update={"notes": f"{run.source} goodput {extra['bandwidth'] / 1e6:.1f} MB/s"}))
            specs.append(spec)
            fits.append({"component": comp, "n": len(samples), "family": "rate", "params": {"rate": extra["bandwidth"]},
                         "aic": None, "ks_statistic": None, "p_value": None})
            continue
        if len(samples) < max(1, min_samples):
            continue
        dist_spec, report = fit_samples(samples)
        report["component"] = comp
        fits.append(report)
        notes = f"fit {report['family']} to {report['n']} samples (ks={report['ks_statistic']}, p={report['p_value']})"
        if report.get("note"):
            notes += "; " + report["note"]
        prov = prov.model_copy(update={"notes": notes})
        is_step = "/" in comp and run.source in ("github_actions", "gitlab_ci")
        fail_rate = _failure_rate(run, comp)
        if is_step:
            params = {"duration": dist_spec}
            if fail_rate:
                params["failure"] = fail_rate
                prov = prov.model_copy(update={"notes": prov.notes + f"; failed {fail_rate:.1%} of recorded runs"})
            specs.append(Spec(name=name, type="Step", description=f"Step {comp!r} measured from {run.source}",
                              tags=[run.source, "measured", "step"], params=params, provenance=prov))
        elif "queue_depth" in extra:
            specs.append(Spec(name=name, type="Server", description=f"Storage device measured by {run.source}"
                              + (f" ({extra.get('rw')}, bs={extra.get('block_size')})" if extra.get("rw") else "")
                              + ("; capacity is fio's configured iodepth, the most the job kept outstanding, not a "
                                 "measured limit of the device" if "configured_iodepth" in extra else
                                 "; capacity is the most requests the device held at once during the job in this "
                                 "trace (what this workload reached, not the device's limit: a capture at a higher "
                                 "queue depth shows more, so set capacity to the depth you are modelling)" if "peak_in_flight" in extra else "")
                              + (f"; the capacity is the whole device's, shared with "
                                 f"{', '.join(extra['shares_device_with'])}: to model the device once, for all its I/O, "
                                 f"use {prefix}/{spec_slug(extra['device_component'])}"
                                 if extra.get("shares_device_with") else "")
                              + (f" (all requests: {', '.join(extra['directions'])}; {extra['read_fraction']:.0%} reads)"
                                 if extra.get("directions") else ""),
                              tags=[run.source, "measured", "storage"],
                              params={"capacity": int(extra["queue_depth"]), "service_time": dist_spec}, provenance=prov))
        else:
            params = {"service_time": dist_spec}
            if fail_rate:
                params["failure"] = fail_rate
                prov = prov.model_copy(update={"notes": prov.notes + f"; failed {fail_rate:.1%} of recorded runs"})
            specs.append(Spec(name=name, type="Server", description=f"{comp!r} measured from {run.source}",
                              tags=[run.source, "measured"], params=params, provenance=prov))
    _ = summary
    return specs, fits
