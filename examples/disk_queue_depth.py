"""A saturated system: random 4 KiB direct reads on this machine's disk at queue depths 1..128.

The device is modelled as a Server with `capacity` parallel channels (unknown) and the
per-I/O service time measured at queue depth 1. Each queue depth is a closed loop of N
outstanding requests. `capacity` is calibrated on the measurements at depths 4..16; a
saturating slowdown-under-overload (Server `load_factor`) is calibrated on depth 32; the
model then predicts latency and IOPS at depths 64 and 128, which it never saw. Without the
second knob a plain multi-server model overpredicts throughput past saturation by 20-26%.
Measurements: examples/data/disk_sweep.csv (a closed-loop Python benchmark with O_DIRECT).
The plateau in that sweep is partly the benchmark's own limit: fio on the same disk reached
90,000 reads a second at depth 16. The example shows the method, not the device's ceiling.
"""
import csv
from collections import defaultdict
from pathlib import Path

from proxim.model import Model
from proxim.components.basic import Source, Server
from proxim.components.routing import Merge
from proxim.distributions import Empirical

HERE = Path(__file__).parent
rows = list(csv.DictReader(open(HERE / "data" / "disk_sweep.csv")))
lat = defaultdict(list)
iops = {}
for r in rows:
    qd = int(r["queue_depth"])
    lat[qd].append(float(r["duration"]))
    iops[qd] = float(r["iops"])
depths = sorted(lat)
print(f"read {len(rows)} measured reads at depths {depths}; calibrating (a minute or two) ...", flush=True)
service = Empirical(samples=lat[1])          # depth 1: no queueing, so latency is service time


def closed_loop(qd: int, capacity: int, slope: float = 0.0) -> Model:
    m = Model(f"disk-qd{qd}")
    m.add(Source("requests", interarrival=0.0, kind="io", count=qd, first_at_start=True))
    m.add(Merge("loop", inputs=["new", "back"]))
    # Beyond its parallelism the device slows down with the number of outstanding requests
    # (host/virtualization contention) and the slowdown saturates: service is inflated by up to
    # `slope` (an asymptote, reached over about one capacity's worth of extra requests).
    # A linear inflation was tried first and overshot badly at depths 64 and 128.
    m.add(Server("disk", capacity=capacity, service_time=service.to_spec(),
                 load_factor={"expr": f"1 + {slope} * (1 - exp(-max(0, state.in_system - {capacity}) / {capacity}))"}))
    m.connect("requests", "loop.new")
    m.connect("loop", "disk")
    m.connect("disk", "loop.back")     # a completed request is immediately reissued
    return m


def simulate(qd: int, capacity: int, slope: float = 0.0, duration: float = 3.0):
    r = closed_loop(qd, capacity, slope).run(duration=duration, warmup=0.3, seed=1)
    d = r.components["disk"]
    per_pass_mean = d["wait"]["mean"] + d["service"]["mean"]
    return {"iops": d["throughput"], "lat_mean": per_pass_mean, "lat_p50": d["wait"]["p50"] + d["service"]["p50"],
            "util": d["utilization"]}


def pct(xs, q):
    xs = sorted(xs); return xs[int(q * (len(xs) - 1))]


# --- calibrate the device parallelism on depths 4..16 (VAL-2)
calib = [q for q in depths if 4 <= q <= 16]
best = None
for cap in range(1, 33):
    err = 0.0
    for q in calib:
        s = simulate(q, cap, duration=1.5)
        err += abs(s["iops"] - iops[q]) / iops[q] + abs(s["lat_mean"] - sum(lat[q]) / len(lat[q])) / (sum(lat[q]) / len(lat[q]))
    if best is None or err < best[1]:
        best = (cap, err)
cap = best[0]
print(f"calibrated device parallelism: capacity={cap} (fit on depths {calib}, mean abs rel err {best[1] / (2 * len(calib)):.1%})")

# --- second knob: slowdown under overload, calibrated on depth 32 only; 64 and 128 stay held out
slope_q = 32
best_slope = None
for slope in [i * 0.01 for i in range(0, 61)]:
    s = simulate(slope_q, cap, slope, duration=1.5)
    err = abs(s["iops"] - iops[slope_q]) / iops[slope_q]
    if best_slope is None or err < best_slope[1]:
        best_slope = (slope, err)
slope = best_slope[0]
print(f"calibrated overload slowdown: service inflates by up to {slope:.0%} under deep queues (fit on depth {slope_q})\n")

# --- predict every depth, mark which ones were held out
print(f"{'depth':>5s} {'meas IOPS':>10s} {'pred IOPS':>10s} {'err':>7s} | {'meas lat us':>11s} {'pred lat us':>11s} {'err':>7s} | role")
for q in depths:
    s = simulate(q, cap, slope)
    m_lat = sum(lat[q]) / len(lat[q]) * 1e6
    role = "service input" if q == 1 else ("calibration" if q in calib or q == slope_q else "held out")
    print(f"{q:5d} {iops[q]:10.0f} {s['iops']:10.0f} {(s['iops'] - iops[q]) / iops[q]:7.1%} | {m_lat:11.0f} {s['lat_mean'] * 1e6:11.0f} "
          f"{(s['lat_mean'] * 1e6 - m_lat) / m_lat:7.1%} | {role}")
