"""Turn a MeasurementRun into library specs with fitted distributions (IMP-5, DST-3)."""
from __future__ import annotations

import re

from typing import Any

import numpy as np

from ..distributions import fit, Empirical, DistributionError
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
        spec = Empirical(samples=[float(v) for v in x]).to_spec() if n <= 5000 else _histogram_spec(x)
    return spec, report


def _histogram_spec(x: np.ndarray, bins: int = 50) -> dict[str, Any]:
    counts, edges = np.histogram(x, bins=bins)
    return {"dist": "empirical", "bins": [float(e) for e in edges], "counts": [int(c) for c in counts]}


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
    ends = [r["end"] for r in run.records if r["component"] == comp and r.get("end") is not None]
    if len(ends) < 24:
        return None
    counts = [0] * 24
    for t in ends:
        local = t + tz_offset_hours * 3600.0
        counts[int((local % 86400.0) // 3600.0)] += 1
    mean = sum(counts) / 24.0
    return [round(c / mean, 4) for c in counts]


def propose_specs(run: MeasurementRun, prefix: str, author: str | None = None, min_samples: int = 1,
                  tz_offset_hours: float = 0.0) -> tuple[list[Spec], list[dict]]:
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
            dist_spec, report = fit_samples(samples)
            report["component"] = comp
            fits.append(report)
            params: dict[str, Any] = {"interarrival": dist_spec}
            profile = arrival_profile(run, comp, tz_offset_hours)
            note = _fit_note(report, "arrival gaps")
            if profile is not None:
                params["profile"] = profile
                note += f"; hourly profile from {len(samples) + 1} instants (tz offset {tz_offset_hours:+g} h)"
            specs.append(Spec(name=name, type="Source", description=f"Arrival process {comp!r} measured from {run.source}",
                              tags=[run.source, "measured", "arrivals"], params=params,
                              provenance=prov.model_copy(update={"notes": note})))
            continue
        waits = [w for w in run.waits(comp) if w is not None]
        if waits and len(waits) >= max(1, min_samples) and "/" not in comp:
            wd, wreport = fit_samples(waits)
            wreport["component"] = comp + " (wait)"
            fits.append(wreport)
            wait_only = not samples
            specs.append(Spec(name=name if wait_only else f"{name}-wait", type="Delay",
                              description=(f"Measured wait {comp!r} from {run.source}" if wait_only
                                           else f"Queue wait before {comp!r} measured from {run.source}"),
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
                              + (f" ({extra.get('rw')}, bs={extra.get('block_size')})" if extra.get("rw") else ""),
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
