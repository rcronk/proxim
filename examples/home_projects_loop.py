"""The whole loop on a real system, through the tools an agent has (proxim.mcp_server.Session):

    1. take fresh measurements of the running system (read only)
    2. test the model that was built earlier against them
    3. refit what has drifted
    4. put a real part in place of a modelled one and see whether it changes anything
    5. ask which settings matter, and try them in simulation
    6. say what to change, what it costs, and what should then be measured

    python examples/home_projects_extract.py ~/src/home-projects 2026-12-21 2026-12-26 examples/data/home_projects_week.csv
    uv run python examples/home_projects_loop.py [examples/data/home_projects_week.csv]

With PROXIM_PROBE_URL set to the droplet's health endpoint, step 4 makes real GET requests (60 at most).
Nothing here writes to the real system.
"""
import os
import sys
from pathlib import Path

from proxim.mcp_server import Session

HERE = Path(__file__).parent
week = sys.argv[1] if len(sys.argv) > 1 else str(HERE / "data" / "home_projects_week.csv")
s = Session()
built = s.import_model_file(str(HERE / "home_projects.yaml"))["model_id"]
wid = s.import_measurements("csv", week)["measurement_id"]

# the pickup wait's mean is left out: it is a handful of hours when the PC was off, in a month, and none in a week
targets = {}
for stat in ("p50", "p90"):
    targets[f"components.brain_poll.batch_age.{stat}"] = ["brain-pickup", "wait", stat]
    targets[f"components.brain_run.service.{stat}"] = ["apply-inbox", "duration", stat]
    targets[f"components.droplet_commit.service.{stat}"] = ["droplet-commit", "duration", stat]


def check(model_id, label):
    r = s.run(model_id, duration="56 d", warmup="1 d", seed=1)
    v = s.validate_against_measurements(r["result_id"], wid, targets)
    print(f"\n{label}: mean error {v['score']:.0%}")
    for path, row in v["metrics"].items():
        print(f"  {path.split('components.')[1]:32s} model {row['predicted']:6.0f} s   measured {row['measured']:6.0f} s"
              f"   ({row['n_measured']} measured)")
    return v


print("== 2. the model as built, against this week")
before = check(built, "as built")

print("\n== 3. refit what drifted")
drifted = sorted({p.split(".")[1] for p, row in before["metrics"].items() if abs(row.get("relative_error") or 0) > 0.25})
print("off by more than a quarter:", ", ".join(drifted) or "nothing")
specs = {sp["name"].split("/")[-1]: sp for sp in s.propose_specs(wid, prefix="week", full=True)["specs"]}
measured_as = {"brain_run": "apply-inbox", "droplet_commit": "droplet-commit"}
now = s.clone_model(built, name="home-projects-this-week")["model_id"]
for comp in drifted:
    if comp in measured_as:
        s.set_parameter(now, f"{comp}.service_time", specs[measured_as[comp]]["params"]["service_time"])
check(now, "refitted")

print("\n== 4. a real part in the loop")
if os.environ.get("PROXIM_PROBE_URL"):
    os.environ.setdefault("PROXIM_PROBE_MAX", "20")
    c = s.compare_swap(now, "phone_to_droplet", {"command": [sys.executable, str(HERE / "real_https_probe.py")]},
                       replications=3, duration="2 d")
    rows = {r["scenario"]: r["mean"] for r in c["table"]["items.event.latency.mean"]}
    print(f"event to phone, mean: with the modelled hop {rows['model'] / 60:.2f} min, with the real one {rows['real'] / 60:.2f} min")
else:
    print("skipped: set PROXIM_PROBE_URL to the health endpoint to make the HTTPS hop real")

print("\n== 5. which settings matter")
sen = s.sensitivity(now, "items.event.latency.mean", duration="28 d", warmup="1 d", replications=3)
for row in sen["ranking"][:4]:
    print(f"  {row['path']:28s} 20% less -> {row['improvement']:5.0f} s off the mean ({row['relative_improvement']:.1%})")

scenarios = [{"name": "now (5 min, 5 min)"}]
for b, d in ((120, 302), (300, 120), (120, 120), (60, 60)):
    scenarios.append({"name": f"brain {b} s, droplet {d} s", "overrides": {"brain_poll.period": b, "droplet_sync.period": d}})
M = ["items.event.latency.p50", "items.event.latency.p95", "components.brain_poll.ticks", "components.droplet_sync.ticks"]
e = s.run_experiment(now, scenarios, replications=5, duration="28 d", warmup="1 d", metrics=M)
t = e["table"]
print()
for i, row in enumerate(t[M[0]]):
    g = lambda m: t[m][i]["mean"]
    print(f"  {row['scenario']:26s} event to phone p50 {g(M[0]) / 60:4.1f} min  p95 {g(M[1]) / 60:5.1f} min   "
          f"looks a day {(g(M[2]) + g(M[3])) / 27:5.0f}")

print("\n== 6. the trade, priced: a look costs 1, an event waiting costs `w` a minute")
for w in (2, 10, 50):
    s.set_costs(now, {"components": {"brain_poll": {"per_tick": 1}, "droplet_sync": {"per_tick": 1}},
                      "items": {"event": {"holding_per_minute": w}}})
    o = s.optimize(now, {"brain_poll.period": {"type": "float", "low": 30, "high": 600, "log": True},
                         "droplet_sync.period": {"type": "float", "low": 30, "high": 600, "log": True}},
                   "cost.total", duration="28 d", warmup="1 d", trials=24, refine=24, replications=3)
    p = o["best"]["params"]
    print(f"  w = {w:3d}: best periods brain {p['brain_poll.period']:4.0f} s, droplet {p['droplet_sync.period']:4.0f} s")
