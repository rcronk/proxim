"""Validate the home-projects loop model against the measurements it was built from (VAL-1).

The run durations are inputs, so they should match by construction; the interesting
check is the brain's pickup wait, which the model derives from the poller's period and
overhead and the data measured directly (event commit -> run start).
"""
from pathlib import Path

from proxim.model import Model
from proxim.importers.base import MeasurementRun
from proxim.validation import compare_to_measurements

HERE = Path(__file__).parent
model = Model.load(str(HERE / "home_projects.yaml"))
run = MeasurementRun.load(HERE / "data" / "home_projects_measurements.json")
results = model.run(duration="56 d", warmup="1 d", seed=1)

metric_map = {}
for st in ("mean", "p50", "p90"):
    metric_map[f"components.brain_poll.wait.{st}"] = ("brain-pickup", "duration", st)   # derived vs measured
    metric_map[f"components.brain_run.service.{st}"] = ("apply-inbox", "duration", st)   # input vs output (sanity)
    metric_map[f"components.droplet_commit.service.{st}"] = ("droplet-commit", "duration", st)

cmp = compare_to_measurements(results, run, metric_map)
print(f"{'metric':45s} {'predicted':>10s} {'measured':>10s} {'rel err':>8s}")
for path, row in cmp["metrics"].items():
    p, m = row.get("predicted"), row.get("measured")
    if p is None or m is None:
        continue
    print(f"{path:45s} {p:10.1f} {m:10.1f} {row['relative_error']:8.1%}")
print(f"\nscore (mean abs relative error): {cmp['score']:.3f}")
measured_gap = run.summary()["events"]["duration"]["mean"]
sim_per_day = results.items["event"]["completed"] / (results.measured_time / 86400)
print(f"events per day: simulated {sim_per_day:.1f}, measured {86400 / measured_gap:.1f}")
