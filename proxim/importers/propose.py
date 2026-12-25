"""Turn a MeasurementRun into library specs with fitted distributions (IMP-5, DST-3)."""
from __future__ import annotations

import math
import re
from collections import Counter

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
    if n < MIN_FIT:
        # two flush requests fitted a uniform between them: a shape cannot be read from so few
        spec = Empirical(samples=[float(v) for v in x]).to_spec()
        return spec, {"family": "empirical", "n": n, "params": {}, "aic": None, "ks_statistic": None, "p_value": None,
                      "note": f"{n} samples are too few to fit a shape; the samples themselves are used",
                      "check": _check_spec(spec, x)}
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
MIN_FIT = 5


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


def _is_job(run: MeasurementRun, comp: str) -> bool:
    """Not a step of a job. A CI importer says which records are steps; a job of a reusable workflow is named
    'Caller / job' by GitHub and is a job all the same. Elsewhere a slash still marks a part of something."""
    if run.source in ("github_actions", "gitlab_ci"):
        return _kinds(run, comp) != {"step"}
    return "/" not in comp


def propose_specs(run: MeasurementRun, prefix: str, author: str | None = None, min_samples: int = 1,
                  tz_offset_hours: float = 0.0, burst_window: float | None = None,
                  jobs_as_steps: bool = False) -> tuple[list[Spec], list[dict]]:
    """Fit a spec per measured component. `burst_window` (seconds) folds arrivals that land within
    that window of each other into one arrival with a `burst` of several items. `jobs_as_steps` makes a
    CI job a Step, not a Server: for a Pipeline whose steps are the jobs of a workflow run (the wait for a
    runner is still proposed as a Delay beside it)."""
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
        if waits and len(waits) >= max(1, min_samples) and (_is_job(run, comp) or run.source == "blktrace"):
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
        is_step = _kinds(run, comp) == {"step"} or (
            jobs_as_steps and run.source in ("github_actions", "gitlab_ci") and _kinds(run, comp) == {"job"})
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


def _g(v: float) -> float:
    return float(f"{v:.4g}")


def _fit_line(x: np.ndarray, y: np.ndarray) -> dict[str, Any]:
    """y = slope x max(0, x - knee), least squares on the relative error of 1 + y."""
    best = (math.inf, 0.0, 0.0)
    for k in np.linspace(0.0, float(x.max()), 401)[:-1]:
        h = np.maximum(0.0, x - k)
        a = max(0.0, float((y * h).sum() / (h * h).sum())) if (h * h).sum() > 0 else 0.0
        err = float((((a * h - y) / (1.0 + y)) ** 2).sum())
        if err < best[0] - 1e-15:
            best = (err, a, float(k))
    slope, knee = _g(best[1]), _g(best[2])
    return {"form": "linear", "slope": slope, "knee": knee,
            "curve": lambda n: slope * np.maximum(0.0, n - knee),
            "expr": f"1 + {slope} * max(0, state.busy - {knee})",
            "words": f"1 + {slope} x max(0, in flight - {knee})"}


def _fit_levelling(x: np.ndarray, y: np.ndarray) -> dict[str, Any]:
    """y = rise x (1 - exp(-max(0, x - knee) / scale)): a slowdown that levels off at `rise`."""
    best = (math.inf, 0.0, 0.0, 1.0)
    top = float(x.max())
    for k in np.linspace(0.0, top, 81)[:-1]:
        for sc in np.geomspace(max(top / 200, 1e-3), top * 4, 60):
            h = 1.0 - np.exp(-np.maximum(0.0, x - k) / sc)
            a = max(0.0, float((y * h).sum() / (h * h).sum())) if (h * h).sum() > 0 else 0.0
            err = float((((a * h - y) / (1.0 + y)) ** 2).sum())
            if err < best[0] - 1e-15:
                best = (err, a, float(k), float(sc))
    rise, knee, scale = _g(best[1]), _g(best[2]), _g(best[3])
    return {"form": "saturating", "rise": rise, "knee": knee, "scale": scale,
            "curve": lambda n: rise * (1.0 - np.exp(-np.maximum(0.0, n - knee) / scale)),
            "expr": f"1 + {rise} * (1 - exp(-max(0, state.busy - {knee}) / {scale}))",
            "words": f"1 + {rise} x (1 - exp(-max(0, in flight - {knee}) / {scale})), a slowdown that levels off at "
                     f"{1 + rise:.3g} times the base"}


def _left_out_error(fit_form, x: np.ndarray, y: np.ndarray) -> float:
    """Mean relative error of each capture's time when the form is fitted to the others (the base stays in)."""
    errs = []
    for i in range(1, len(x)):
        keep = np.arange(len(x)) != i
        f = fit_form(x[keep], y[keep])
        errs.append(abs(float(f["curve"](x[i])) - y[i]) / (1.0 + y[i]))
    return float(np.mean(errs))


def propose_load_curve(runs: list[MeasurementRun], prefix: str, direction: str | None = None,
                       author: str | None = None) -> tuple[Spec, dict[str, Any]]:
    """One Server from several captures of the same device at different queue depths (a depth sweep).

    A single capture shows the concurrency its workload reached and the service time at that load, not what the
    device does at another. Across a sweep the mean time in the device is fitted as
    `base x (1 + slope x max(0, in flight - knee))`: `base` is the shallowest capture's service-time distribution,
    `in flight` each capture's mean number in the device. The spec's capacity is the deepest depth seen (the device
    held that many at once), and its `load_factor` reads `state.busy`.

    blktrace runs are the device; fio runs given with them are not points on the curve (fio's latency includes time
    above the device) but, matched by depth, give the time outside the device per pass as a line in the depth:
    `report["outside"]`, for the Delay at a depth that was not measured. fio runs alone are fitted as they are."""
    traces = [r for r in runs if r.source != "fio"]
    fios = [r for r in runs if r.source == "fio"]
    only_fio = not traces
    if not only_fio:
        runs = traces
    if direction is None:
        seen = Counter(c.split("/")[-1] for r in runs for c in r.components() if "queue_depth" in r.extras.get(c, {}) and "/" in c)
        direction = seen.most_common(1)[0][0] if seen else "read"
    points = []
    for r in runs:
        comps = [c for c in r.components() if c.endswith("/" + direction) and "queue_depth" in r.extras.get(c, {})]
        if not comps:
            continue
        c, e = comps[0], r.extras[comps[0]]
        if e.get("queue_depth") is None:
            continue
        lo, hi = e.get("window") or (-math.inf, math.inf)
        d = [x["duration"] for x in r.records if x["component"] == c and x.get("duration") is not None
             and (x.get("end") is None or lo <= x["end"] <= hi)]
        if d:
            w = [x["wait"] for x in r.records if x["component"] == c and x.get("wait") is not None]
            points.append({"run": r, "component": c, "depth": int(e["queue_depth"]), "wait": float(np.mean(w)) if w else 0.0,
                           "in_flight": float(e.get("mean_in_flight") or e["queue_depth"]), "durations": d,
                           "mean": float(np.mean(d))})
    depths = {p["depth"] for p in points}
    if len(depths) < 3:
        raise ValueError(f"a load curve needs captures of one device at at least three different queue depths; got "
                         f"{len(points)} run(s) with a {direction!r} component that records a queue depth, at depth(s) "
                         f"{sorted(depths) or 'none'}. Import each blktrace capture and pass them all"
                         + (f" ({len(fios)} fio run(s) given with them are used for the time outside the device, not "
                            f"for the curve)" if fios and not only_fio else ""))
    points.sort(key=lambda p: (p["depth"], p["in_flight"]))
    base = points[0]
    x = np.array([p["in_flight"] for p in points])
    y = np.array([p["mean"] / base["mean"] - 1.0 for p in points])
    lin = _fit_line(x, y)
    forms = {"linear": {"left_out_error": _left_out_error(_fit_line, x, y), "slope": lin["slope"], "knee": lin["knee"]}}
    chosen, why = lin, ""
    if len(points) >= 5:
        sat = _fit_levelling(x, y)
        forms["saturating"] = {"left_out_error": _left_out_error(_fit_levelling, x, y), "rise": sat["rise"],
                               "knee": sat["knee"], "scale": sat["scale"]}
        # the form with more parameters has to earn them: clearly better at predicting a capture from the others
        if forms["saturating"]["left_out_error"] < 0.8 * forms["linear"]["left_out_error"]:
            chosen = sat
        why = (f" Each capture predicted from the others: {forms['linear']['left_out_error']:.1%} off on average with "
               f"the straight line, {forms['saturating']['left_out_error']:.1%} with the form that levels off")
    else:
        why = (f" {len(points)} depths cannot tell a straight line from a slowdown that levels off (that takes five): "
               f"the straight line is used")
    for f in forms.values():
        f["left_out_error"] = round(f["left_out_error"], 4)
    rows = []
    for p in points:
        fitted = float(base["mean"] * (1 + chosen["curve"](p["in_flight"])))
        rows.append({"depth": p["depth"], "mean_in_flight": p["in_flight"], "measured": p["mean"], "fitted": fitted,
                     "relative_error": round(fitted / p["mean"] - 1, 4), "requests": len(p["durations"]),
                     "measurement_id": p["run"].id})
    flat = float(chosen["curve"](float(x.max()))) < 0.05
    params: dict[str, Any] = {"capacity": max(depths), "service_time": _empirical_spec(np.asarray(base["durations"]))}
    if not flat:
        params["load_factor"] = {"expr": chosen["expr"]}
    formula = chosen["words"]
    worst = max(rows, key=lambda q: abs(q["relative_error"]))
    report = {"direction": direction, "base_depth": base["depth"], "base_mean": base["mean"], "form": chosen["form"],
              **{k: chosen[k] for k in ("slope", "knee", "rise", "scale") if k in chosen}, "forms": forms,
              "flat": flat, "capacity": max(depths), "points": rows,
              "note": (f"the time in the device does not change with load across these depths (under 5%)" if flat else
                       f"time in the device = the depth-{base['depth']} time x ({formula}); "
                       f"worst fit at depth {worst['depth']}: {worst['relative_error']:+.1%}.") + why
                      + ". The fit is to the captures themselves: hold a depth out and compare a model against it "
                        "before trusting the curve beyond them. Outside the deepest depth it is an extrapolation"}
    report["base_requests"] = len(base["durations"])
    report["measured"] = ("fio's completion latency, which includes time above the device" if only_fio else
                          "time in the device (issue to completion) of the requests within each job's window")
    if fios and not only_fio:
        outside = []
        for p in points:
            for f in fios:
                fc = [c for c in f.components() if c.endswith("/" + direction) and f.extras.get(c, {}).get("pass_time")
                      and f.extras[c].get("configured_iodepth") == p["depth"]]
                if fc:
                    outside.append({"depth": p["depth"], "pass_time": f.extras[fc[0]]["pass_time"],
                                    "outside_per_pass": f.extras[fc[0]]["pass_time"] - p["mean"] - p["wait"],
                                    "fio_measurement_id": f.id})
                    break
        if len({o["depth"] for o in outside}) >= 2:
            dx = np.array([o["depth"] for o in outside], dtype=float)
            dy = np.array([o["outside_per_pass"] for o in outside])
            c1, c0 = (float(v) for v in np.polyfit(dx, dy, 1))
            for o in outside:
                o["fitted"] = c0 + c1 * o["depth"]
            report["outside"] = {"intercept": c0, "per_request": c1, "points": outside,
                                 "note": f"time outside the device per pass of a closed loop (depth / IOPS from fio, less "
                                         f"the trace's time in the device and queue wait) = {c0 * 1e6:.4g} us + "
                                         f"{c1 * 1e6:.4g} us x depth: the Delay to put beside the device at a depth "
                                         f"that was not measured"}
        else:
            report["outside_note"] = (f"{len(fios)} fio run(s) were given, and fewer than two match a capture's depth "
                                      f"(by fio's iodepth) with one direction moving: no line for the time outside")
    ids = ", ".join(p["run"].id for p in points)
    named = {p["component"] for p in points}
    stem = spec_slug(base["component"]) if len(named) == 1 else direction
    spec = Spec(name=f"{prefix}/{stem}-under-load", type="Server",
                description=("Storage job from fio alone: the times are fio's completion latency, which includes time "
                             "above the device, so no separate Delay belongs beside this. " if only_fio else "")
                            + f"Storage device from {len(points)} captures at queue depths {sorted(depths)} ({direction}s). "
                            f"capacity is the deepest depth captured, which the device held all at once; the service "
                            f"time is the depth-{base['depth']} distribution"
                            + ("" if flat else f", multiplied by {formula} as fitted across the depths"),
                tags=[base["run"].source, "measured", "storage", "load-dependent"], params=params,
                provenance=Provenance(source="measurement", measurement_id=base["run"].id, author=author,
                                      date=base["run"].collected_at[:10] or None,
                                      notes=f"load curve fitted across measurements {ids}; {report['note']}"))
    return spec, report


ROW_KINDS = ("service", "wait", "arrival", "step")     # what a csv row's kind says of the row, not of the item


def replay_items(run: MeasurementRun, by: str = "record", components: list[str] | None = None) -> list[dict[str, Any]]:
    """The measured items themselves, as a Source's `replay` list: the model then works through exactly what was
    measured, not draws from a distribution fitted to it. `by="record"` gives one item per record, in the run's
    order, with `work` its duration and `name` its component, and `at` its start (from the first start) when
    every record has one. `by="component"` gives one item per component with the mean of its durations: a batch
    measured several times over (a test suite's files over three runs) as it is on average. `by="run"`, for a
    GitHub Actions import, gives one item per workflow run: `at` its start, `jobs` how many of its jobs ran, and
    `branch`, `event`, `conclusion` when the import had the runs; `pr` is the branch of a pull request's run."""
    if by == "run":
        rows = run.metadata.get("workflow_runs") or []
        if not rows:
            raise ValueError("this measurement has no workflow runs to replay: `--replay run` is for a "
                             "github_actions import")
        t0 = rows[0]["at"]
        out = []
        for r in rows:
            item = {"at": float(r["at"] - t0), "jobs": r.get("jobs", 0)}
            for k in ("branch", "event", "conclusion"):
                if r.get(k) is not None:
                    item[k] = r[k]
            if r.get("event") == "pull_request" and r.get("branch") is not None:
                item["pr"] = r["branch"]            # only pull requests carry it: `supersede_by: pr` cancels those alone
            out.append(item)
        return out
    if by not in ("record", "component"):
        raise ValueError(f"by must be 'record', 'component' or 'run', not {by!r}")
    recs = [r for r in run.records if r.get("duration") is not None and (not components or r["component"] in components)]
    if not recs:
        raise ValueError("no record with a duration to replay" + (f" among {', '.join(components)}" if components else ""))
    if by == "component":
        groups: dict[str, list[float]] = {}
        for r in recs:
            groups.setdefault(r["component"], []).append(r["duration"])
        kinds = {r["component"]: str(r["kind"]) for r in recs if run.source == "csv" and r.get("kind")
                 and str(r["kind"]).strip().lower() not in ROW_KINDS}
        return [{"work": float(sum(d) / len(d)), "name": c, "measured": len(d)} | ({"kind": kinds[c]} if c in kinds else {})
                for c, d in groups.items()]
    timed = all(r.get("start") is not None for r in recs)
    if timed:
        recs = sorted(recs, key=lambda r: r["start"])
    t0 = recs[0]["start"] if timed else 0.0
    out = []
    for r in recs:
        item: dict[str, Any] = {"at": float(r["start"] - t0)} if timed else {}
        item.update(work=float(r["duration"]), name=r["component"])
        if run.source == "csv" and r.get("kind") and str(r["kind"]).strip().lower() not in ROW_KINDS:
            item["kind"] = str(r["kind"])                   # a csv's own classes (rush, normal) are the items' kinds
        if r.get("size") is not None:
            item["size"] = float(r["size"])
        out.append(item)
    return out
