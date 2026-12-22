"""Turn a MeasurementRun into library specs with fitted distributions (IMP-5, DST-3)."""
from __future__ import annotations

from typing import Any

import numpy as np

from ..distributions import fit, Empirical, DistributionError
from ..specs import Spec, Provenance
from .base import MeasurementRun


def fit_samples(samples: list[float]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (distribution spec, fit report) for a list of samples."""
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


def propose_specs(run: MeasurementRun, prefix: str, author: str | None = None, min_samples: int = 1) -> tuple[list[Spec], list[dict]]:
    specs: list[Spec] = []
    fits: list[dict] = []
    summary = run.summary()
    for comp in run.components():
        extra = run.extras.get(comp, {})
        samples = run.durations(comp)
        prov = Provenance(source="measurement", measurement_id=run.id, date=run.collected_at[:10] or None, author=author)
        name = f"{prefix}/{comp}"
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
        if is_step:
            specs.append(Spec(name=name, type="Step", description=f"Step {comp} measured from {run.source}",
                              tags=[run.source, "measured", "step"], params={"duration": dist_spec}, provenance=prov))
        elif "queue_depth" in extra:
            specs.append(Spec(name=name, type="Server", description=f"Storage device measured by {run.source}"
                              + (f" ({extra.get('rw')}, bs={extra.get('block_size')})" if extra.get("rw") else ""),
                              tags=[run.source, "measured", "storage"],
                              params={"capacity": int(extra["queue_depth"]), "service_time": dist_spec}, provenance=prov))
        else:
            params: dict[str, Any] = {"service_time": dist_spec}
            specs.append(Spec(name=name, type="Server", description=f"{comp} measured from {run.source}",
                              tags=[run.source, "measured"], params=params, provenance=prov))
    _ = summary
    return specs, fits
