"""Storage importers (IMP-3): fio JSON output and blktrace (blkparse text)."""
from __future__ import annotations

import bisect
import math
import re
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import numpy as np

from .base import MeasurementRun, ImportError_, load_json_source


def _samples_from_percentiles(pct: dict[str, float], lo: float | None, hi: float | None, n: int, scale: float,
                              mean: float | None = None) -> np.ndarray:
    """n samples whose percentiles are the given ones. Between two percentiles the curve is a power of the
    position, the same power throughout, chosen so that the samples' mean is `mean` when that is given: a straight
    line between the sparse upper percentiles of a long tail put the mean 9% over fio's own."""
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
    if mean is None or len(ps) < 2:
        return np.interp(u, ps, vs)
    pa, va = np.asarray(ps), np.asarray(vs)
    i = np.clip(np.searchsorted(pa, u, side="right") - 1, 0, len(pa) - 2)
    t = np.clip((u - pa[i]) / (pa[i + 1] - pa[i]), 0.0, 1.0)

    def curve(g: float) -> np.ndarray:
        return va[i] + (va[i + 1] - va[i]) * t ** g
    lo_g, hi_g = 0.05, 50.0                    # a larger power bends every segment down, so the mean falls
    if not curve(hi_g).mean() < mean < curve(lo_g).mean():
        return np.interp(u, ps, vs)            # the mean is outside what these percentiles allow: leave the line
    for _ in range(60):
        g = math.sqrt(lo_g * hi_g)
        if curve(g).mean() > mean:
            lo_g = g
        else:
            hi_g = g
    return curve(math.sqrt(lo_g * hi_g))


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
            samples = _samples_from_percentiles(pct, clat.get("min"), clat.get("max"), samples_per_job, scale,
                                                float(clat["mean"]) * scale if clat.get("mean") else None)
            if samples.size == 0 and clat.get("mean"):
                samples = np.full(samples_per_job, float(clat["mean"]) * scale)
            for s in samples:
                run.add(comp, duration=float(s), kind="io")
            run.set_extra(comp, iops=float(d.get("iops", 0.0)), bandwidth=float(d.get("bw_bytes", d.get("bw", 0) * 1024)),
                          queue_depth=qd, configured_iodepth=qd, block_size=bs, total_ios=int(d.get("total_ios", 0)),
                          latency_mean=float(clat.get("mean", 0.0)) * scale, rw=opts.get("rw"))
        moving = [x for x in ("read", "write", "trim") if (job.get(x) or {}).get("iops")]
        if len(moving) == 1 and int(opts.get("numjobs", 1) or 1) == 1:
            # one pass of a closed loop of `iodepth` requests; a little over the latency, which stops at completion
            run.set_extra(f"{name}/{moving[0]}", pass_time=qd / float(job[moving[0]]["iops"]))
        sync = job.get("sync") or {}
        if sync.get("total_ios"):          # fsync/fdatasync calls: often most of a syncing job's time
            lat = sync.get("lat_ns") or {}
            comp = f"{name}/sync"
            samples = _samples_from_percentiles(lat.get("percentile") or {}, lat.get("min"), lat.get("max"),
                                                samples_per_job, 1e-9, float(lat["mean"]) * 1e-9 if lat.get("mean") else None)
            if samples.size == 0 and lat.get("mean"):
                samples = np.full(samples_per_job, float(lat["mean"]) * 1e-9)
            for s in samples:
                run.add(comp, duration=float(s), kind="sync")
            run.set_extra(comp, total_ios=int(sync["total_ios"]), latency_mean=float(lat.get("mean", 0.0)) * 1e-9)
    if not run.extras:
        raise ImportError_("fio: no jobs with completed I/Os")
    return run


# blkparse's default line: "maj,min cpu seq time pid action rwbs [sector + blocks] [rest]"
_BLK_RE = re.compile(r"^\s*(\d+),(\d+)\s+\d+\s+\d+\s+(\d+\.\d+)\s+\d+\s+([A-Za-z]{1,2})\s+(\S+)(.*)$")
_BLK_RANGE_RE = re.compile(r"\s+(\d+)\s*\+\s*(\d+)(.*)$")
_BLK_SPLIT_RE = re.compile(r"\s+(\d+)\s*(?:\+\s*\d+\s*)?/\s*(\d+)")
_BLK_ERROR_RE = re.compile(r"\[(-?\d+)\]\s*$")
_BLK_SUMMARY_RE = re.compile(r"^(CPU\d+|Total|Events) \((.+)\):")
_BLK_PROCESS_RE = re.compile(r"^\S.* \(\d+\)\s*$")       # a per-process block of `blkparse -s`
_BLK_SECTOR_ONLY_RE = re.compile(r"\s+(\d+)\s+\[")        # "C  WS 327649536 [0]": a sector and no size
_BLK_BYTES_RE = re.compile(r"\s+\d+\s+(?:\(|\[)")        # "D   R 36 [sdparm]": a passthrough command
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


_BLK_PROC_RE = re.compile(r"\[(.*)\]")


def import_blktrace(src: Any, devices: dict[str, str] | None = None,
                    processes: list[str] | None = None) -> MeasurementRun:
    """Import the text that `blkparse` prints for a blktrace capture (a path, or the text itself).

    Per device and direction (`sda/read`, `sda/write`, `sda/discard`) each request that was issued (D) and
    completed (C) becomes a record: duration is D to C (time in the device), wait is Q to D (time in the block
    layer's queue, from the request's first bio when bios were merged), size is in bytes. A device with more than
    one direction also gets a whole-device component (`sda`) holding all of its requests: use that one to model
    the device as a single Server, since the directions share its capacity. `<device>/arrivals` holds the gaps
    between queue (Q) instants, or between issues when the trace has no Q events. Extras carry IOPS and bandwidth
    over the span of the device's I/O events, and the peak and mean number of requests the device held at once
    (`queue_depth`, `mean_in_flight`; both device-wide).

    What is not a record, and is counted in the run's metadata instead: bios merged into another request
    (`merges`), requests the device gave back (`requeues`: the record runs from the issue that stuck, and its wait
    reaches up to that issue), splits (`splits`: the remainder's second Q is not a new arrival and waits from the
    original Q), flushes (`flushes`: they are timed, issue to completion, in `<device>/flush`, whatever
    process asked, and a write that carries a preflush waits for it), SCSI commands passed through the queue (`passthrough`), completions with an error (`errors`), completions of requests issued before the trace began
    (`completions_without_dispatch`), requests still in the device at the end (`dispatched_never_completed`),
    and non-event lines ahead of the summary (`lines_skipped`). A stacked device that never issues to hardware
    (device-mapper, md: it shows Q and C only) is listed in `devices_without_dispatch` and left out; the same
    I/O appears on the device below it. Remap notes (A) are ignored.

    A traced disk is rarely idle apart from the workload of interest: journal commits, writeback and other
    programs share it, and their bursts and long writes end up in the peak and in the latency tail. `processes`
    (names or shell-style patterns, ["fio"], ["postgres*"]) keeps only the requests those processes queued (or
    issued, when the trace has no Q for one); `queue_depth` and `mean_in_flight` then count the kept requests
    alone, and `device_peak_in_flight` still says how many the device held at most, whoever sent them. The
    metadata lists the processes seen (`processes_seen`, by number of requests) to choose from.

    Devices are named by `devices` ({"8,0": "sda"}), else by the trace's summary block when it covers one
    device, else by their major,minor number. Times are seconds since the start of the trace.
    """
    text = _blk_text(src)
    events: list[tuple[float, str, str, str, int | None, int, str]] = []
    totals: list[str] = []
    skipped = 0
    in_summary = False
    for line in text.splitlines():
        m = _BLK_RE.match(line)
        if m:
            rest = m.group(6)
            r = _BLK_RANGE_RE.match(rest)
            sector, blocks = (int(r.group(1)), int(r.group(2))) if r else (None, 0)
            events.append((float(m.group(3)), f"{m.group(1)},{m.group(2)}", m.group(4), m.group(5), sector, blocks, rest))
            continue
        t = _BLK_SUMMARY_RE.match(line)
        if t:
            in_summary = True
            if t.group(2) not in totals:      # the same name heads the per-CPU, Total and Events blocks
                totals.append(t.group(2))
        elif _BLK_PROCESS_RE.match(line):
            in_summary = True
        elif line.strip() and not in_summary:
            skipped += 1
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

    Key = tuple  # (device, first sector, direction): a read and a write may be in flight on one sector
    queued: dict[Key, list[float]] = {}        # Q times of requests not yet issued, oldest first
    issued: dict[Key, list[list]] = {}         # [D time, Q time, blocks, blocks completed, errored], oldest first
    partial: dict[Key, tuple[Key, list]] = {}  # where the next part of a request completing in parts will start
    split_q: dict[Key, float | None] = {}      # the remainder of a split bio -> the original's Q time
    stats = {d: {"first": None, "last": 0.0, "in_flight": 0, "peak": 0, "area": 0.0, "since": 0.0,
                 "arrivals": [], "issues": [], "orphans": 0, "recs": []} for d in devs}
    kept = {d: {"in_flight": 0, "peak": 0, "area": 0.0, "since": 0.0} for d in devs}   # the kept requests only
    proc_at_q: dict[tuple[str, float], str] = {}   # who queued the bio queued at this instant
    seen: Counter = Counter()
    others = 0

    def wanted(proc: str) -> bool:
        return processes is None or any(fnmatchcase(proc, p) for p in processes)

    def proc_of(rest: str) -> str:
        m = _BLK_PROC_RE.search(rest)
        return m.group(1) if m else "?"
    flush_seen = {"Q": 0, "D": 0, "C": 0}
    flush_open: dict[str, list[float]] = {d: [] for d in devs}     # issue times of flush requests, oldest first
    flush_recs: dict[str, list[tuple[float, float]]] = {d: [] for d in devs}
    merges = requeues = splits = errors = passthrough = 0

    def held(st: dict, t: float, delta: int) -> None:
        st["area"] += st["in_flight"] * (t - st["since"])
        st["since"] = t
        st["in_flight"] += delta
        st["peak"] = max(st["peak"], st["in_flight"])

    for t, dev, act, rwbs, sector, blocks, rest in events:
        st = stats[dev]
        direction = _blk_direction(rwbs)
        if act == "X":
            x = _BLK_SPLIT_RE.match(rest)
            if x and direction:
                splits += 1
                whole = (dev, int(x.group(1)), direction)
                q = queued.get(whole)       # a remainder that is split again has no Q of its own on older kernels
                split_q[(dev, int(x.group(2)), direction)] = q[-1] if q else split_q.get(whole)
            continue
        if sector is None and act == "C" and direction is not None:
            only = _BLK_SECTOR_ONLY_RE.match(rest)
            if only:                       # the last completion of a flush sequence, or a bio completing on md
                key = (dev, int(only.group(1)), direction)
                if issued.get(key):
                    sector = key[1]        # completes what is still issued there; otherwise it is not a request
        if sector is None or direction is None:
            if act in flush_seen and "F" in rwbs and (direction is None or sector is None and not _BLK_SECTOR_ONLY_RE.match(rest)):
                flush_seen[act] += 1       # a flush: no location (or, as "FN 0 + 0", no data)
                if direction is None and act == "D":
                    flush_open[dev].append(t)
                elif direction is None and act == "C" and flush_open[dev]:
                    flush_recs[dev].append((flush_open[dev].pop(0), t))
            elif act == "D" and "F" not in rwbs and _BLK_BYTES_RE.match(rest):
                passthrough += 1           # a SCSI command sent through the queue: a byte count, no sector range
            continue
        if act not in ("Q", "G", "I", "D", "C", "M", "F", "R"):   # remap notes, sleeps, bounces
            continue
        if st["first"] is None:
            st["first"] = st["since"] = kept[dev]["since"] = t
        st["last"] = t
        key = (dev, sector, direction)
        if act == "Q":
            if key in split_q:
                orig = split_q.pop(key)
                queued.setdefault(key, []).append(t if orig is None else orig)
            else:
                queued.setdefault(key, []).append(t)
                proc_at_q[(dev, t)] = proc_of(rest)
                if wanted(proc_at_q[(dev, t)]):
                    st["arrivals"].append(t)
        elif act == "M":                   # this bio joined the back of an existing request
            merges += 1
            if queued.get(key):
                queued[key].pop()
        elif act == "F":                   # this bio became the front of an existing request, which now starts here
            merges += 1
            own = queued[key].pop() if queued.get(key) else None
            behind = (dev, sector + blocks, direction)
            older = queued[behind].pop(0) if queued.get(behind) else None
            first = min((x for x in (own, older) if x is not None), default=None)
            if first is not None:
                queued.setdefault(key, []).append(first)
        elif act == "D":
            q_time = queued[key].pop(0) if queued.get(key) else split_q.pop(key, None)
            proc = proc_at_q.get((dev, q_time)) if q_time is not None else None
            keep = wanted(proc if proc is not None else proc_of(rest))
            issued.setdefault(key, []).append([t, q_time, blocks, 0, False, keep, proc if proc is not None else proc_of(rest)])
            st["issues"].append((t, keep))
            held(st, t, +1)
            if keep:
                held(kept[dev], t, +1)
        elif act == "R":                   # requeued: the device gave it back; it will be issued again
            if issued.get(key):
                requeues += 1
                e = issued[key].pop()
                held(st, t, -1)
                if e[5]:
                    held(kept[dev], t, -1)
                if e[1] is not None:
                    queued.setdefault(key, []).insert(0, e[1])
        elif act == "C":
            if key in partial:
                home, e = partial.pop(key)
            elif issued.get(key):
                home, e = key, issued[key][0]
            else:
                st["orphans"] += 1
                continue
            err = _BLK_ERROR_RE.search(rest)
            e[4] = e[4] or bool(err and int(err.group(1)) != 0)
            e[3] += blocks or e[2]
            if e[3] < e[2]:                # completed in parts: wait for the rest
                partial[(dev, sector + blocks, direction)] = (home, e)
                continue
            if e not in issued.get(home, ()):      # already taken back by a requeue (or the input is spliced)
                continue
            issued[home].remove(e)
            held(st, t, -1)
            seen[e[6]] += 1
            if not e[5]:
                others += 1
                continue
            held(kept[dev], t, -1)
            if e[4]:
                errors += 1
                continue
            d_time, q_time = e[0], e[1]
            wait = round(d_time - q_time, 9) if q_time is not None and q_time <= d_time else None
            st["recs"].append((direction, d_time, t, wait, float(e[2] * SECTOR_BYTES)))
    active = [d for d in devs if stats[d]["recs"]]
    if not active and processes is not None and seen:
        raise ImportError_(f"blktrace: no completed request was queued by a process matching {', '.join(processes)}; "
                           f"the trace has {', '.join(n for n, _ in seen.most_common(12))}")
    if not active and events and not any(stats[d]["issues"] for d in devs) and any(e[2] == "C" for e in events):
        raise ImportError_(f"blktrace: no device in the trace ({', '.join(devs)}) issued a request (D), though requests "
                           f"completed. A stacked device (md, device-mapper) queues and completes but never issues to "
                           f"hardware: trace the disks under it. Otherwise capture the issue action as well")
    if not active:
        raise ImportError_(f"blktrace: {len(events)} event lines, but no request was both issued (D) and completed (C); "
                           f"capture the issue and complete actions (blktrace's default mask has them)")
    stacked = [d for d in devs if not stats[d]["issues"]]
    run = MeasurementRun(source="blktrace", metadata={
        "time_base": "relative", "devices": {d: names[d] for d in devs}, "events": len(events), "lines_skipped": skipped,
        "merges": merges, "requeues": requeues, "splits": splits, "flushes": max(flush_seen.values()), "passthrough": passthrough, "errors": errors,
        "completions_without_dispatch": sum(stats[d]["orphans"] for d in devs if d not in stacked),
        "dispatched_never_completed": sum(len(v) for v in issued.values()),
        "devices_without_dispatch": stacked, "processes_seen": dict(seen.most_common(12)),
        "span": round(max(stats[d]["last"] for d in active) - min(stats[d]["first"] for d in active), 9)})

    if processes is not None:
        run.metadata["processes"] = list(processes)
        run.metadata["requests_of_other_processes"] = others

    def facts(dev: str, recs: list) -> dict[str, Any]:
        st, own = stats[dev], kept[dev]
        # Rates are over the active window of these requests, not the whole capture, which starts before the
        # workload and stops after it. A real program also issues requests well apart from its steady run (fio
        # reads its file's layout and pages itself in with a burst of readahead first): up to 1% of the completions
        # at either end that a gap of over 5% of the whole window cuts off from the rest are left out of the rate
        # and of the queue depth. A slow start is not stray: a
        # job that stalls on its first fsyncs and then runs is averaged over all of it, as fio reports it.
        by_end = sorted(recs, key=lambda r: r[2])
        ends = [r[2] for r in by_end]
        n = len(ends)
        # idle[k]: how long the device held none of these requests after the k-th completion
        # (a cache flush in flight is activity too: a job that fsyncs waits on flushes between its writes)
        flushes = sorted(flush_recs[dev], key=lambda f: f[1])
        flush_ends = [f[1] for f in flushes]
        idle, soonest = [0.0] * n, math.inf
        for k in range(n - 1, -1, -1):
            j = bisect.bisect_right(flush_ends, ends[k])
            nxt = min(soonest, flushes[j][0]) if j < len(flushes) else soonest
            idle[k] = max(0.0, nxt - ends[k]) if nxt < math.inf else 0.0
            soonest = min(soonest, by_end[k][1])
        first, last, edge, gap = 0, n - 1, n // 100, 0.01 * (ends[-1] - ends[0])
        for k in range(edge):
            if idle[k] > gap:
                first = k + 1
            if idle[n - 2 - k] > gap:
                last = min(last, n - 2 - k)
        if first == 0 and last == n - 1:      # nothing stray: from the first issue (or queue) to the last completion
            lo = min(min(r[1] for r in recs), st["arrivals"][0] if st["arrivals"] and n == len(st["recs"]) else math.inf)
            hi, counted, depth = ends[-1], n, int(own["peak"])
        else:
            lo, hi, counted = ends[first], ends[last], last - first
            # the most this device held at once of the kept requests, within the window
            steps = sorted([(r[1], 1) for r in st["recs"] if lo <= r[2] <= hi] + [(r[2], -1) for r in st["recs"] if lo <= r[2] <= hi])
            depth = now = 0
            for _, step in steps:
                now += step
                depth = max(depth, now)
        span = hi - lo
        rate = counted / span if span > 0 else 0.0
        mean_d2c = sum(r[2] - r[1] for r in recs) / n
        sizes = [r[4] for r in recs]
        total = sum(sizes)
        # mean in flight by Little's law (rate x time in the device), so it shares the window of the rate
        out = {"iops": rate, "bandwidth": rate * total / n,
               "queue_depth": depth, "peak_in_flight": int(own["peak"]), "mean_in_flight": rate * mean_d2c,
               "total_ios": len(recs), "block_size": int(Counter(sizes).most_common(1)[0][0]),
               "mean_request_bytes": total / len(recs), "window": [round(lo, 9), round(hi, 9)]}
        if counted < n - 1:
            out["outside_window"] = n - 1 - counted       # requests apart from the steady run, at either end
        if processes is not None:
            out["device_peak_in_flight"] = int(st["peak"])
        return out

    for dev in active:
        st, name = stats[dev], names[dev]
        directions = list(dict.fromkeys(r[0] for r in st["recs"]))
        for direction, d_time, c_time, wait, size in st["recs"]:
            run.add(f"{name}/{direction}", duration=round(c_time - d_time, 9), start=d_time, end=c_time, wait=wait,
                    size=size, kind="io")
        for direction in directions:
            mine = [r for r in st["recs"] if r[0] == direction]
            run.set_extra(f"{name}/{direction}", **facts(dev, mine))
            if len(directions) > 1:
                run.set_extra(f"{name}/{direction}", device_component=name,
                              shares_device_with=[f"{name}/{d}" for d in directions if d != direction])
        if len(directions) > 1:            # the device as one server: every request, whatever its direction
            for direction, d_time, c_time, wait, size in st["recs"]:
                run.add(name, duration=round(c_time - d_time, 9), start=d_time, end=c_time, wait=wait, size=size,
                        kind="io", attrs={"direction": direction})
            reads = sum(1 for r in st["recs"] if r[0] == "read")
            run.set_extra(name, **facts(dev, st["recs"]), read_fraction=reads / len(st["recs"]), directions=directions)
        if flush_recs[dev]:                # cache flushes, whoever asked: an fsync is issued by the journal thread
            for d_time, c_time in flush_recs[dev]:
                run.add(f"{name}/flush", duration=round(c_time - d_time, 9), start=d_time, end=c_time, kind="flush")
            run.set_extra(f"{name}/flush", total_ios=len(flush_recs[dev]), measured="flush request, issue to completion")
        instants = st["arrivals"] or [t for t, keep in st["issues"] if keep]
        comp = f"{name}/arrivals"
        for a, b in zip(instants, instants[1:]):
            run.add(comp, duration=round(b - a, 9), start=a, end=b, kind="arrival")
        if len(instants) > 1:
            run.set_extra(comp, measured_at="queue (Q)" if st["arrivals"] else "issue (D)")
    return run


def time_outside_device(blk: MeasurementRun, fio: MeasurementRun) -> list[dict[str, Any]]:
    """What a job saw beyond the block device: fio's completion latency less the trace's queue wait and time in the
    device, per direction, for a blktrace run and a fio run of the same job. It is the path above the block layer
    (system call, completion reaping, the virtual disk's host side) and belongs in a model as a Delay beside the
    device, or a closed loop built from the trace alone runs too fast."""
    out = []
    for direction in ("read", "write", "discard"):
        f = [c for c in fio.components() if c.endswith("/" + direction) and fio.extras.get(c, {}).get("latency_mean")]
        b = [c for c in blk.components() if c.endswith("/" + direction) and blk.durations(c)]
        if not f or not b:
            continue
        fc, bc = f[0], b[0]
        d = blk.durations(bc)
        w = blk.waits(bc)
        device, wait = sum(d) / len(d), (sum(w) / len(w) if w else 0.0)
        fe, be = fio.extras[fc], blk.extras.get(bc, {})
        seen = float(fe["latency_mean"])
        row = {"direction": direction, "fio_component": fc, "blktrace_component": bc, "fio_latency": seen,
               "in_device": device, "queue_wait": wait, "outside": seen - device - wait,
               "share_of_fio_latency": (seen - device - wait) / seen if seen else None}
        both = [c for c in fio.components() if c.split("/")[-1] in ("read", "write", "trim") and fio.extras.get(c, {}).get("iops")]
        if fe.get("iops") and fe.get("configured_iodepth") and len(both) == 1:
            # one pass of a closed loop of `iodepth` requests: longer than fio's latency by the time between a
            # completion and the next submission, which fio's clock leaves out
            row["pass_time"] = fe["configured_iodepth"] / fe["iops"]
            row["outside_per_pass"] = row["pass_time"] - device - wait
        if fe.get("iops") and be.get("iops") and abs(be["iops"] / fe["iops"] - 1) > 0.10:
            row["mismatch"] = (f"the trace saw {be['iops']:.4g} {direction}s a second and fio reports {fe['iops']:.4g}: "
                               f"these do not look like the same job")
        out.append(row)
    return out
