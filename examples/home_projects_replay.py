"""Replay a stretch of the home-projects loop's own event commit times through the model and compare the apply
runs it makes with the runs recorded: a check of the mechanism that does not depend on how busy the stretch was.

    python examples/home_projects_extract.py ~/src/home-projects 2026-12-04 2026-12-25 all.csv runs.csv
    uv run python examples/home_projects_replay.py all.csv runs.csv 2026-12-04 2026-12-25 \
        ['{"brain_poll.min_age": 1800}']          # the settings of the stretch, when they differ from the model file's

The dates are local days (the first included, the last not). The poll's ticks are put where the records have them
(run starts sit about 245 s into each five-minute slot of the clock, 30 s after the tick). The model's PC outages are
drawn at random, not the stretch's own: say when the PC was off, or expect a run fewer for each window an outage merged.
"""
import csv
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np

from proxim.experiments import run_replications
from proxim.model import Model

events_csv, runs_csv, since, until = sys.argv[1:5]
overrides = json.loads(sys.argv[5]) if len(sys.argv) > 5 else {}
t0, t1 = (dt.datetime.fromisoformat(d).astimezone().timestamp() for d in (since, until))
ev = sorted(float(r["end"]) for r in csv.DictReader(open(events_csv)) if r["component"] == "events")
ev = [e for e in ev if t0 <= e < t1]
recorded = sum(t0 <= float(r["start"]) < t1 for r in csv.DictReader(open(runs_csv)))
days = round((t1 - t0) / 86400)
d = Model.load(str(Path(__file__).parent / "home_projects.yaml")).to_dict()
for c in d["components"]:
    if c["name"] == "phone_capture":
        c.pop("spec", None)
        c["type"], c["params"] = "Source", {"kind": "event", "replay": [{"at": e - t0} for e in ev]}
r = run_replications(Model.from_dict(d), 8, {"duration": f"{days} d"}, overrides={"brain_poll.offset": 215, **overrides})
made = r.metric("components.brain_run.in_count")
print(f"{len(ev)} commits in {days} days; five-minute windows with a commit: {len({int((e - 240) // 300) for e in ev})}")
print(f"apply runs recorded: {recorded}; made by the model: {np.mean(made):.0f} (from {made.min():.0f} to {made.max():.0f} "
      f"over 8 draws of run lengths and outages)" + (f"; settings {overrides}" if overrides else ""))
