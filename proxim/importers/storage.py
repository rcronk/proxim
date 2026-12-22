"""Storage importers (IMP-3): fio JSON output."""
from __future__ import annotations

from typing import Any

import numpy as np

from .base import MeasurementRun, ImportError_, load_json_source


def _samples_from_percentiles(pct: dict[str, float], lo: float | None, hi: float | None, n: int, scale: float) -> np.ndarray:
    pts = sorted((float(k) / 100.0, float(v) * scale) for k, v in pct.items())
    if not pts:
        return np.empty(0)
    ps = [p for p, _ in pts]
    vs = [v for _, v in pts]
    if lo is not None and ps[0] > 0:
        ps.insert(0, 0.0)
        vs.insert(0, lo * scale)
    if hi is not None and ps[-1] < 1:
        ps.append(1.0)
        vs.append(hi * scale)
    u = (np.arange(n) + 0.5) / n
    return np.interp(u, ps, vs)


def import_fio(src: Any, samples_per_job: int = 2000) -> MeasurementRun:
    """Import fio --output-format=json results: one component per job and direction."""
    data = load_json_source(src, "fio")
    if not isinstance(data, dict) or "jobs" not in data:
        raise ImportError_("fio: expected fio JSON output with a 'jobs' list")
    run = MeasurementRun(source="fio", metadata={"fio_version": data.get("fio version"),
                                                "global_options": data.get("global options", {})})
    g = data.get("global options", {}) or {}
    for job in data["jobs"]:
        name = job.get("jobname", "job")
        opts = {**g, **(job.get("job options") or {})}
        qd = int(opts.get("iodepth", 1) or 1)
        bs = opts.get("bs")
        for direction in ("read", "write", "trim"):
            d = job.get(direction) or {}
            if not d or not d.get("total_ios"):
                continue
            comp = f"{name}/{direction}"
            clat = d.get("clat_ns") or d.get("lat_ns") or {}
            scale = 1e-9
            if not clat and d.get("clat"):
                clat, scale = d["clat"], 1e-6
            pct = clat.get("percentile") or {}
            samples = _samples_from_percentiles(pct, clat.get("min"), clat.get("max"), samples_per_job, scale)
            if samples.size == 0 and clat.get("mean"):
                samples = np.full(samples_per_job, float(clat["mean"]) * scale)
            for s in samples:
                run.add(comp, duration=float(s), kind="io")
            run.set_extra(comp, iops=float(d.get("iops", 0.0)), bandwidth=float(d.get("bw_bytes", d.get("bw", 0) * 1024)),
                          queue_depth=qd, block_size=bs, total_ios=int(d.get("total_ios", 0)),
                          latency_mean=float(clat.get("mean", 0.0)) * scale, rw=opts.get("rw"))
    if not run.extras:
        raise ImportError_("fio: no jobs with completed I/Os")
    return run
