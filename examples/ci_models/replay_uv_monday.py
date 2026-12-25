"""Replay Monday's runs (their real start times and kinds) through the model: do the shared limits pile up as measured?"""
import json, collections, datetime as dt, statistics as st, sys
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
day = lambda r: dt.datetime.fromtimestamp(ts(r["created_at"]), dt.UTC).strftime("%a")
mon = sorted((r for r in d["runs"] if day(r) == "Mon"), key=lambda r: r["created_at"])
t0 = ts(mon[0]["created_at"])
include_cancelled = len(sys.argv) > 1
replay, kinds = [], collections.Counter()
for r in mon:
    if r["conclusion"] == "cancelled":
        if not include_cancelled:
            continue
        k = cls(len(alljobs[r["id"]]) * 0.83)            # a cancelled run lists every job it would have run, skipped ones too
    else:
        k = cls(len(jr[r["id"]]))
    kinds[k] += 1
    replay.append({"at": ts(r["created_at"]) - t0, "change": k})
m = Model.load(str(pathlib.Path(__file__).resolve().parents[1] / "uv_ci.yaml")).to_dict()
src = next(c for c in m["components"] if c["name"] == "runs")
src.pop("spec", None); src["type"] = "Source"; src["params"] = {"kind": "run", "replay": replay}
import os
if os.environ.get("MAC"): m["resources"]["macos_standard"]["capacity"] = int(os.environ["MAC"])
if os.environ.get("WIN"): m["resources"]["windows_standard"]["capacity"] = int(os.environ["WIN"])
r = Model.from_dict(m).run(seed=1)
g = r.components["green"]["latency"]; print("time to green p50 %.1f p90 %.1f min" % (g["p50"] / 60, g["p90"] / 60))
print("runs replayed", len(replay), dict(kinds), "ended after %.1f h" % (r.end_time / 3600))
meas = collections.defaultdict(list)
for x in mon:
    for j in jr[x["id"]]:
        lab = (j.get("labels") or [""])[0]
        fam = "macos" if lab.startswith("macos") else "windows" if lab in ("windows-latest", "windows-11-arm", "windows-2022", "windows-2025") else None
        if fam: meas[fam].append(ts(j["started_at"]) - ts(j["created_at"]))
for fam, pools in (("macos", ["macos_15", "macos_15_intel", "macos_latest"]), ("windows", ["windows_latest", "windows_11_arm", "windows_2022", "windows_2025"])):
    n = sum(r.components[p]["wait"]["count"] for p in pools)
    tot = sum((r.components[p]["wait"]["mean"] or 0) * r.components[p]["wait"]["count"] for p in pools)
    mx = max(r.components[p]["wait"]["max"] or 0 for p in pools)
    w = meas[fam]
    print(f"{fam}: model {n} jobs, wait mean {tot / n + 4:.0f} s, longest {mx / 60:.0f} min, total {tot / 3600:.1f} h | measured {len(w)} jobs, mean {st.mean(w):.0f} s, longest {max(w) / 60:.0f} min, total {sum(w) / 3600:.1f} h")
