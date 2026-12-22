"""A device whose service time depends on its load, from blktrace captures at seven queue depths.

fio ran random 4 KiB direct reads at depths 1 to 64 on this machine's disk while blktrace recorded
every request (examples/data/disk_blktrace_sweep.json holds the summary per depth and the depth-1
times in the device). The trace shows the device taking every request at once (queue wait about
1 us at every depth), so there is no queue in front of it to model: the time in the device itself
grows with the number in flight, flat to about depth 8 and then roughly linear.

The model is a closed loop of N requests over a Server that holds them all, whose service time is
the depth-1 distribution times `1 + a * max(0, busy - k)`, and a Delay for the time fio sees outside
the device (linear in N). `a`, `k` and the Delay's line are fitted on depths 4, 16 and 64; depths 2,
8 and 32 are predicted without having been seen.

The search here is a plain grid to keep the example in one file; `proxim calibrate` does the same job
for a model in YAML. It takes about a minute.
"""
import json
from pathlib import Path

from proxim.model import Model
from proxim.components.basic import Source, Server, Delay
from proxim.components.routing import Merge
from proxim.distributions import Empirical

data = json.loads((Path(__file__).parent / "data" / "disk_blktrace_sweep.json").read_text())
meas = {int(q): v for q, v in data["depths"].items()}
service = Empirical(samples=data["depth_1_device_times"])
FIT, HELD_OUT = [4, 16, 64], [2, 8, 32]

# time outside the device: a line through the calibration depths (least squares)
n = len(FIT)
mx, my = sum(FIT) / n, sum(meas[q]["outside_per_pass"] for q in FIT) / n
c1 = sum((q - mx) * (meas[q]["outside_per_pass"] - my) for q in FIT) / sum((q - mx) ** 2 for q in FIT)
c0 = my - c1 * mx


def simulate(qd: int, a: float, k: float, duration: float = 0.4) -> dict:
    m = Model(f"disk-depth-{qd}")
    m.add(Source("requests", interarrival=0.0, kind="io", count=qd, first_at_start=True))
    m.add(Merge("loop", inputs=["new", "back"]))
    m.add(Server("disk", capacity=64, service_time=service.to_spec(),
                 load_factor={"expr": f"1 + {a} * max(0, state.busy - {k})"}))
    m.add(Delay("outside", delay=max(0.0, c0 + c1 * qd)))
    m.connect("requests", "loop.new")
    m.connect("loop", "disk")
    m.connect("disk", "outside")
    m.connect("outside", "loop.back")
    d = m.run(duration=duration, warmup=0.05, seed=1).components["disk"]
    return {"iops": d["throughput"], "device_mean": d["service"]["mean"]}


def error(a: float, k: float) -> float:
    e = 0.0
    for q in FIT:
        s = simulate(q, a, k, duration=0.15)
        e += abs(s["device_mean"] - meas[q]["device_mean"]) / meas[q]["device_mean"] + abs(s["iops"] - meas[q]["iops"]) / meas[q]["iops"]
    return e / (2 * len(FIT))


print(f"outside the device: {c0 * 1e6:.1f} us + {c1 * 1e6:.2f} us per request in the loop (fit on depths {FIT})")
print("fitting the load dependence (35 candidates, about a minute) ...", flush=True)
best = min(((error(a, k), a, k) for k in (2, 4, 6, 8, 10) for a in (0.02, 0.025, 0.03, 0.035, 0.04, 0.045, 0.05)))
err, a, k = best
print(f"service time = depth-1 time x (1 + {a} x max(0, in flight - {k})); mean abs error on depths {FIT}: {err:.1%}\n")

print(f"{'depth':>5s} {'meas IOPS':>10s} {'model':>8s} {'err':>7s} | {'device us':>9s} {'model':>7s} {'err':>7s} | role")
for q in sorted(meas):
    s, mm = simulate(q, a, k), meas[q]
    role = "service input" if q == 1 else ("calibration" if q in FIT else "held out")
    print(f"{q:5d} {mm['iops']:10.0f} {s['iops']:8.0f} {s['iops'] / mm['iops'] - 1:7.1%} | {mm['device_mean'] * 1e6:9.1f} "
          f"{s['device_mean'] * 1e6:7.1f} {s['device_mean'] / mm['device_mean'] - 1:7.1%} | {role}")
