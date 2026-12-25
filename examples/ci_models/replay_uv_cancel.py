"""Replay every uv run (real start times, kinds and branches) with a newer push replacing the run before it."""
import json, collections, datetime as dt, statistics as st, sys, os
from proxim.model import Model
def ts(s): return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
import os, pathlib
d = json.load(open(pathlib.Path(os.environ["CI_HISTORY"]) / "raw.json"))
jr = collections.defaultdict(list); alljobs = collections.defaultdict(list)
for j in d["jobs"]:
    alljobs[j["run_id"]].append(j)
    if j["conclusion"] in ("success", "failure"):
        jr[j["run_id"]].append(j)
def cls(n): return "docs" if n < 25 else "code" if n < 90 else "main" if n < 135 else "release"
runs = sorted(d["runs"], key=lambda r: r["created_at"])
done = lambda r: r["conclusion"] in ("success", "failure")
bybr = collections.defaultdict(list)
for r in runs: bybr[(r["event"], r["head_branch"])].append(r)
kind = {}
for rs in bybr.values():
    known = [(ts(r["created_at"]), cls(len(jr[r["id"]]))) for r in rs if done(r) and jr[r["id"]]]
    for r in rs:
        if done(r) and jr[r["id"]]: kind[r["id"]] = cls(len(jr[r["id"]]))
        elif known: kind[r["id"]] = min(known, key=lambda k: abs(k[0] - ts(r["created_at"])))[1]
        else: kind[r["id"]] = cls(len(alljobs[r["id"]]) * 0.83)
t0 = ts(runs[0]["created_at"]); idx = {}
cancel = len(sys.argv) > 1 and sys.argv[1] in ("cancel", "all")
replay = []
for r in runs:
    if not cancel and not done(r): continue
    e = {"at": ts(r["created_at"]) - t0, "change": kind[r["id"]]}
    if r["event"] == "pull_request": e["branch"] = "b%d" % idx.setdefault(r["head_branch"], len(idx))
    replay.append(e)
m = Model.load(str(pathlib.Path(__file__).resolve().parents[1] / "uv_ci.yaml")).to_dict()
src = next(c for c in m["components"] if c["name"] == "runs")
src.pop("spec", None); src["type"] = "Source"; src["params"] = {"kind": "run", "replay": replay}
ci = next(c for c in m["components"] if c["name"] == "ci")
if cancel and sys.argv[1] == "cancel": ci["params"]["supersede_by"] = "branch"
if os.environ.get("MAC"): m["resources"]["macos_standard"]["capacity"] = int(os.environ["MAC"])
r = Model.from_dict(m).run(seed=1)
c = r.components["ci"]; g = r.components["green"]; red = r.components["red"]
print("replayed", len(replay), "green", g["in_count"], "red", red["in_count"], "superseded", c.get("jobs_superseded"),
      "after p50 %.0f s" % ((c.get("superseded_after") or {}).get("p50") or 0))
print("time to green p50 %.1f p90 %.1f" % (g["latency"]["p50"] / 60, g["latency"]["p90"] / 60))
pools = [n for n, v in r.components.items() if "busy" in v and not n.endswith("_pickup")]
busy = sum(r.components[p]["busy"]["mean"] * r.end_time for p in pools) / 60
wd = sum(r.components[p].get("withdrawn_work", 0) for p in pools) / 60
print("runner-minutes: model %.0f (of which stopped mid-job %.0f)" % (busy, wd))
mj = [j for j in d["jobs"] if j.get("started_at") and j.get("completed_at") and j["conclusion"] in ("success", "failure", "cancelled")]
conc = {x["id"]: x["conclusion"] for x in runs}
tot = sum(ts(j["completed_at"]) - ts(j["started_at"]) for j in mj) / 60
inc = sum(ts(j["completed_at"]) - ts(j["started_at"]) for j in mj if conc.get(j["run_id"]) == "cancelled") / 60
print("measured: runs cancelled %d of %d; runner-minutes %.0f, of which in cancelled runs %.0f" % (sum(v == "cancelled" for v in conc.values()), len(runs), tot, inc))
life = [ts(x["updated_at"]) - ts(x["run_started_at"]) for x in runs if x["conclusion"] == "cancelled"]
print("measured cancelled after p50 %.0f s" % st.median(life))
for fam, ps in (("macos", ["macos_15", "macos_15_intel", "macos_latest"]), ("windows", ["windows_latest", "windows_11_arm", "windows_2022", "windows_2025"])):
    n = sum(r.components[p]["wait"]["count"] for p in ps)
    totw = sum((r.components[p]["wait"]["mean"] or 0) * r.components[p]["wait"]["count"] for p in ps)
    w = [ts(j["started_at"]) - ts(j["created_at"]) for j in mj if (j.get("labels") or [""])[0].startswith(fam) and conc.get(j["run_id"]) != "cancelled"]
    print(f"{fam}: model wait total {totw / 3600:.1f} h, longest {max(r.components[p]['wait']['max'] or 0 for p in ps) / 60:.0f} min | measured total {sum(w) / 3600:.1f} h longest {max(w) / 60:.0f} min")
