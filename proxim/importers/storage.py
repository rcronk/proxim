"""Storage importers (IMP-3): fio JSON output and blktrace (blkparse text)."""
from __future__ import annotations

import re
from pathlib import Path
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


# blkparse's default line: "maj,min cpu seq time pid action rwbs [sector + blocks] [rest]"
_BLK_RE = re.compile(r"^\s*(\d+),(\d+)\s+\d+\s+\d+\s+(\d+\.\d+)\s+\d+\s+([A-Za-z]{1,2})\s+(\S+)(?:\s+(\d+)\s+\+\s+(\d+))?")
_BLK_TOTAL_RE = re.compile(r"^Total \((.+)\):")
SECTOR_BYTES = 512  # blktrace counts 512-byte sectors whatever the device's block size


def _blk_direction(rwbs: str) -> str | None:
    """read, write or discard from blkparse's RWBS field ("WS", "RA", "FWFS", "DS"); None for flushes and barriers."""
    if "D" in rwbs:
        return "discard"
    if "W" in rwbs:
        return "write"
    if "R" in rwbs:
        return "read"
    return None


def _blk_text(src: Any) -> str:
    if isinstance(src, Path) or (isinstance(src, str) and "\n" not in src):
        p = Path(src)
        if not p.exists():
            raise ImportError_(f"blktrace: file not found: {p}")
        raw = p.read_bytes()
        if b"\x00" in raw[:4096]:
            raise ImportError_(f"blktrace: {p.name} is a binary trace; turn it into text first with "
                               f"`blkparse -i <device> > trace.txt` and import that")
        return raw.decode("utf-8", errors="replace")
    return str(src)


def import_blktrace(src: Any, devices: dict[str, str] | None = None) -> MeasurementRun:
    """Import the text that `blkparse` prints for a blktrace capture (a path, or the text itself).

    Per device and direction (`sda/read`, `sda/write`, `sda/discard`) each request that was issued (D) and
    completed (C) becomes a record: duration is D to C (time in the device), wait is Q to D (time in the block
    layer's queue, from the request's first bio when bios were merged), size is in bytes. `<device>/arrivals`
    holds the gaps between queue (Q) instants, or between issues when the trace has no Q events. Extras carry
    IOPS, bandwidth, the peak and mean number of requests the device held at once (`queue_depth`,
    `mean_in_flight`). Devices are named by `devices` ({"8,0": "sda"}), else by the trace's summary block when
    it covers one device, else by their major,minor number. Times are relative to the start of the trace.
    """
    text = _blk_text(src)
    events: list[tuple[float, str, str, str, int | None, int]] = []
    totals: list[str] = []
    for line in text.splitlines():
        m = _BLK_RE.match(line)
        if m:
            sector = int(m.group(6)) if m.group(6) is not None else None
            events.append((float(m.group(3)), f"{m.group(1)},{m.group(2)}", m.group(4), m.group(5), sector,
                           int(m.group(7) or 0)))
            continue
        t = _BLK_TOTAL_RE.match(line)
        if t and t.group(1) not in totals:
            totals.append(t.group(1))
    if not events:
        raise ImportError_("blktrace: no blkparse event lines found (expected lines like "
                           "'8,0  3  1  0.000000000  697  Q  W 223490 + 8 [proc]'; a binary trace needs `blkparse` first)")
    events.sort(key=lambda e: e[0])  # stable: equal timestamps keep file order
    devs = list(dict.fromkeys(e[1] for e in events))
    names = {d: d for d in devs}
    if len(devs) == 1 and len(totals) == 1 and not re.fullmatch(r"\d+,\s*\d+", totals[0]):
        names[devs[0]] = totals[0]
    for d, n in (devices or {}).items():
        if d not in names:
            raise ImportError_(f"blktrace: device {d!r} is not in the trace (it has {', '.join(devs)})")
        names[d] = str(n)

    queued: dict[tuple[str, int], float] = {}                      # (dev, first sector) -> Q time of the first bio
    issued: dict[tuple[str, int], tuple[float, float | None, int, str]] = {}  # -> (D time, Q time, blocks, direction)
    stats = {d: {"first": None, "last": 0.0, "in_flight": 0, "peak": 0, "area": 0.0, "since": 0.0,
                 "arrivals": [], "issues": []} for d in devs}
    per: dict[str, dict[str, float]] = {}
    recs: list[tuple[str, float, float, float | None, float]] = []
    merges = orphans = 0

    def held(st: dict, t: float, delta: int) -> None:
        st["area"] += st["in_flight"] * (t - st["since"])
        st["since"] = t
        st["in_flight"] += delta
        st["peak"] = max(st["peak"], st["in_flight"])

    for t, dev, act, rwbs, sector, blocks in events:
        st = stats[dev]
        if st["first"] is None:
            st["first"] = st["since"] = t
        st["last"] = t
        if sector is None or act == "A":   # plugs, unplugs, flushes without a location, remap notes
            continue
        key = (dev, sector)
        direction = _blk_direction(rwbs)
        if act == "Q":
            queued[key] = t
            if direction:
                st["arrivals"].append(t)
        elif act in ("M", "F"):            # this bio joined an existing request: it is not a request of its own
            merges += 1
            if act == "M":
                queued.pop(key, None)
        elif act == "D" and direction:
            if key in issued:              # issued again after a requeue: keep the first issue out of the count
                held(st, t, -1)
            issued[key] = (t, queued.get(key), blocks, direction)
            st["issues"].append(t)
            held(st, t, +1)
        elif act == "R":                   # requeued: the device gave it back
            if issued.pop(key, None) is not None:
                held(st, t, -1)
        elif act == "C":
            got = issued.pop(key, None)
            queued.pop(key, None)
            if got is None:
                orphans += 1
                continue
            d_time, q_time, d_blocks, direction = got
            held(st, t, -1)
            comp = f"{names[dev]}/{direction}"
            size = float((blocks or d_blocks) * SECTOR_BYTES)
            recs.append((comp, d_time, t, (d_time - q_time) if q_time is not None and q_time <= d_time else None, size))
            agg = per.setdefault(comp, {"n": 0, "bytes": 0.0, "dev": dev})
            agg["n"] += 1
            agg["bytes"] += size
    if not recs:
        raise ImportError_(f"blktrace: {len(events)} event lines, but no request was both issued (D) and completed (C); "
                           f"capture the issue and complete actions (blktrace's default mask has them)")
    run = MeasurementRun(source="blktrace", metadata={
        "time_base": "relative", "devices": {d: names[d] for d in devs}, "events": len(events), "merges": merges,
        "completions_without_dispatch": orphans, "dispatched_never_completed": len(issued),
        "span": max(s["last"] for s in stats.values()) - min(s["first"] for s in stats.values())})
    for comp, d_time, c_time, wait, size in recs:
        run.add(comp, start=d_time, end=c_time, wait=wait, size=size, kind="io")
    for comp, agg in per.items():
        st = stats[agg["dev"]]
        span = st["last"] - st["first"]
        area = st["area"] + st["in_flight"] * (st["last"] - st["since"])
        run.set_extra(comp, iops=agg["n"] / span if span > 0 else 0.0, bandwidth=agg["bytes"] / span if span > 0 else 0.0,
                      queue_depth=int(st["peak"]), mean_in_flight=area / span if span > 0 else 0.0,
                      total_ios=int(agg["n"]), block_size=int(round(agg["bytes"] / agg["n"])))
    for dev in devs:
        st = stats[dev]
        instants = st["arrivals"] or st["issues"]
        comp = f"{names[dev]}/arrivals"
        for a, b in zip(instants, instants[1:]):
            run.add(comp, start=a, end=b, kind="arrival")
        if len(instants) > 1:
            run.set_extra(comp, measured_at="queue (Q)" if st["arrivals"] else "issue (D)")
    return run
