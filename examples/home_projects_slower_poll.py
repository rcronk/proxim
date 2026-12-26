"""A slower brain poll on the home-projects loop: what it saves and what it does to the wait, for an event
and for the Process now button (a request the same poll collects), with the droplet sync at one minute and at five.

    uv run python examples/home_projects_slower_poll.py [examples/data/home_projects_week.csv]

Every setting runs on the same seeds; a saving's interval is the 95% interval of the paired differences.
"""
import sys
from pathlib import Path

import numpy as np

from proxim.experiments import _ci, run_replications
from proxim.mcp_server import Session
from proxim.model import Model

HERE = Path(__file__).parent
week = sys.argv[1] if len(sys.argv) > 1 else str(HERE / "data" / "home_projects_week.csv")
REPS, DAYS = 8, 56
CFG = {"duration": f"{DAYS + 1} d", "warmup": "1 d"}
POLLS, SYNCS = [300, 600, 900, 1200, 1800], [60, 302]

s = Session()
mid = s.import_model_file(str(HERE / "home_projects.yaml"))["model_id"]
wid = s.import_measurements("csv", week)["measurement_id"]
specs = {sp["name"].split("/")[-1]: sp for sp in s.propose_specs(wid, prefix="week", full=True)["specs"]}
for comp, spec in (("brain_run", "apply-inbox"), ("droplet_commit", "droplet-commit")):   # as refitted in home_projects_loop.py
    s.set_parameter(mid, f"{comp}.service_time", specs[spec]["params"]["service_time"])
model = s.models[mid]

d = model.to_dict()                                         # the same loop with a tap on Process now about once a day
d["components"].append({"name": "process_now", "type": "Source",
                        "params": {"kind": "request", "interarrival": {"dist": "exponential", "mean": "1 d"}}})
for c in d["components"]:
    if c["name"] == "pending":
        c["params"]["inputs"] = ["new", "retry", "button"]
d["connections"].append({"from": "process_now", "to": "pending.button"})
button = Model.from_dict(d)


def half(x):
    return _ci(np.asarray(x, float))["half_width"]


def run(m, poll, sync):
    return run_replications(m, REPS, CFG, overrides={"brain_poll.period": poll, "droplet_sync.period": sync})


month = 30 / DAYS
for sync in SYNCS:
    print(f"\ndroplet sync every {sync} s")
    base = None
    for poll in POLLS:
        r, b = run(model, poll, sync), run(button, poll, sync)
        cost, runs = r.metric("cost.spend") * month, r.metric("components.brain_run.in_count") / DAYS
        ev = lambda q: r.metric(f"items.event.latency.{q}") / 60
        bt = lambda q: b.metric(f"items.request.latency.{q}") / 60
        base = base or (cost, runs)
        print(f"  poll {poll // 60:2d} min: saves {np.mean(base[0] - cost):5.2f} (+/- {half(base[0] - cost):4.2f}) per 30 d; "
              f"runs a day {np.mean(runs):4.1f} ({np.mean(base[1] - runs):4.1f} fewer, x 0.19 x 30 = {np.mean(base[1] - runs) * 5.7:5.2f}); "
              f"event p50 {np.mean(ev('p50')):4.1f} p90 {np.mean(ev('p90')):4.1f} min; "
              f"button p50 {np.mean(bt('p50')):4.1f} p90 {np.mean(bt('p90')):4.1f} max {np.max(bt('max')):5.1f} min")
