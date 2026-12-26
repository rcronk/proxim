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
CHECK = {"brain_poll.urgent_kinds": ["request"], "brain_poll.urgent_period": 60}   # a one-minute look for a request only


def half(x):
    return _ci(np.asarray(x, float))["half_width"]


def run(m, poll, sync, extra=None):
    return run_replications(m, REPS, CFG, overrides={"brain_poll.period": poll, "droplet_sync.period": sync, **(extra or {})})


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
        f = run(button, poll, sync, CHECK)                  # the same taps, with the fast check: what it does to both waits
        ft = lambda k, q: f.metric(f"items.{k}.latency.{q}") / 60
        extra = (f.metric("cost.spend") - b.metric("cost.spend")) * month
        print(f"      with a 1-min check for the button: button p50 {np.mean(ft('request', 'p50')):4.1f} p90 "
              f"{np.mean(ft('request', 'p90')):4.1f} min; event p50 {np.mean(ft('event', 'p50')):4.1f} p90 "
              f"{np.mean(ft('event', 'p90')):4.1f} min; costs {np.mean(extra):+5.2f} (+/- {half(extra):4.2f}) per 30 d; "
              f"checks that found a tap, a day {np.mean(f.metric('components.brain_poll.urgent_ticks_with_items')) / DAYS:4.2f}")

# As deployed on 2026-12-26: the poll still ticks every five minutes, but events wait until the oldest of them is
# 30 minutes old and then one run takes everything; a Process now request runs at the next tick.
HOLD = {"brain_poll.min_age": 1800, "brain_poll.urgent_kinds": ["request"], "brain_poll.urgent_period": 300}
print("\nas deployed: five-minute ticks, events held until the oldest is 30 minutes old")
for sync in SYNCS:
    r0, r1 = run(model, 300, sync), run(model, 300, sync, {"brain_poll.min_age": 1800})
    b1 = run(button, 300, sync, HOLD)
    save = (r0.metric("cost.spend") - r1.metric("cost.spend")) * month
    runs0, runs1 = r0.metric("components.brain_run.in_count") / DAYS, r1.metric("components.brain_run.in_count") / DAYS
    q = lambda r, k, p: np.mean(r.metric(f"items.{k}.latency.{p}")) / 60
    print(f"  sync {sync:3d} s: saves {np.mean(save):5.2f} (+/- {half(save):4.2f}) per 30 d; runs a day {np.mean(runs0):4.1f} -> "
          f"{np.mean(runs1):4.1f} (ratio {np.mean(runs1 / runs0):.2f} +/- {half(runs1 / runs0):.2f}); event p50 {q(r1, 'event', 'p50'):4.1f} "
          f"p90 {q(r1, 'event', 'p90'):4.1f} min; button p50 {q(b1, 'request', 'p50'):4.1f} p90 {q(b1, 'request', 'p90'):4.1f} min; "
          f"events a run {np.mean(r0.metric('components.brain_poll.batch_size.mean')):.1f} -> "
          f"{np.mean(r1.metric('components.brain_poll.batch_size.mean')):.1f}")
