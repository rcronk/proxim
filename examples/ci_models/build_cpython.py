"""Write examples/cpython_ci.yaml and its spec library from the fetched history (see README.md beside this file)."""
import collections, datetime as dt, json, shutil, statistics as st, sys
from pathlib import Path
from proxim.importers.propose import spec_slug

import os
S = Path(os.environ["CI_HISTORY"])       # the directory with raw.json and lib/ (see README.md here)
# where the model and its library are written: CI_OUT=examples replaces the committed example
OUT = Path(os.environ.get("CI_OUT") or S / "out")
def ts(s): return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
jobs = [j for j in json.load(open(S / "raw.json"))["jobs"] if j["conclusion"] in ("success", "failure")]
per = collections.defaultdict(list)
for j in jobs:
    per[j["name"]].append(j)
POOL = {"ubuntu-26.04": "linux", "ubuntu-latest": "linux", "ubuntu-24.04": "linux", "ubuntu-22.04": "linux",
        "ubuntu-26.04-arm": "linux_arm", "ubuntu-24.04-arm": "linux_arm", "windows-2025": "windows", "windows-2022": "windows",
        "windows-11-arm": "windows_arm", "macos-26": "macos", "macos-26-intel": "macos_intel"}
FIRST, LAST = "Change detection / Create context from changed files", "All required checks pass"
raw_ = json.load(open(S / "raw.json"))
jr = collections.defaultdict(list)
for j in raw_["jobs"]:
    if j["conclusion"] in ("success", "failure"): jr[j["run_id"]].append(j)
done_ = [r for r in raw_["runs"] if r["conclusion"] in ("success", "failure") and jr[r["id"]]]
def cls(n): return "docs" if n < 15 else "branch" if n < 40 else "full"
KINDS = ["full", "branch", "docs"]
by = collections.defaultdict(list)
for r in done_: by[cls(len(jr[r["id"]]))].append(r)
weights = {k: len(by[k]) / len(done_) for k in KINDS}
share = {n: {k: sum(any(j["name"] == n for j in jr[r["id"]]) for r in by[k]) / len(by[k]) for k in KINDS} for n in per}
chosen = [n for n in per if any(share[n][k] >= 0.5 for k in KINDS) and len(per[n]) >= 8 and n not in (FIRST, LAST)]
when = {n: [k for k in KINDS if share[n][k] >= 0.5] for n in chosen}

chance = {n: sum(weights[k] * share[n][k] for k in when[n]) / sum(weights[k] for k in when[n]) for n in chosen}
chance = {n: (1.0 if c >= 0.97 else round(c, 2)) for n, c in chance.items()}
print("kinds", {k: (len(by[k]), sum(k in when[n] for n in chosen)) for k in KINDS}, file=sys.stderr)
chosen.sort(key=lambda n: -st.median(ts(j["completed_at"]) - ts(j["started_at"]) for j in per[n]))
lib_src, lib_dst = S / "lib" / "cpython-ci", OUT / "library" / "cpython-ci"
shutil.rmtree(lib_dst, ignore_errors=True)
def use(name):
    slug = spec_slug(name)
    src = lib_src / (slug + ".yaml")
    dst = lib_dst / (slug + ".yaml")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dst)
    return "cpython-ci/" + slug
def step_name(name):
    return spec_slug(name).replace("/", "-")
import math, yaml
def rate(name):
    return float((yaml.safe_load(open(lib_src / (spec_slug(name) + ".yaml")))["params"]).get("failure") or 0.0)
runs_ = json.load(open(S / "raw.json"))["runs"]
green_share = sum(r["conclusion"] == "success" for r in runs_) / sum(r["conclusion"] != "cancelled" for r in runs_)
green_share = sum(r["conclusion"] == "success" for r in done_) / len(done_)
def green(K): return sum(weights[k] * math.prod(1 - chance[n] * min(1, K * rate(n)) for n in chosen if k in when[n]) for k in KINDS)
lo, hi = 0.0, 1.0
for _ in range(50):
    mid = (lo + hi) / 2
    lo, hi = (mid, hi) if green(mid) > green_share else (lo, mid)
K = (lo + hi) / 2
print("green share", round(green_share, 4), "failure scale", round(K, 4), file=sys.stderr)
steps = [f"        - {{name: change-detection, spec: {use(FIRST)}, attrs: {{pool: linux}}}}"]
pools = collections.Counter()
for n in chosen:
    label = collections.Counter(",".join(j.get("labels") or []) for j in per[n]).most_common(1)[0][0]
    pool = POOL[label]
    pools[pool] += 1
    steps.append(f"        - {{name: {step_name(n)}, spec: {use(n)}, deps: [change-detection], attrs: {{pool: {pool}}}, failure: {rate(n) * K:.5f}"
                 + ("" if len(when[n]) == len(KINDS) else f", when: {{change: [{', '.join(when[n])}]}}")
                 + ("" if chance[n] == 1 else f", chance: {chance[n]}") + "}")
steps.append(f"        - {{name: all-required-checks-pass, spec: {use(LAST)}, attrs: {{pool: linux}}, failure: 0,\n"
             f"           deps: [{', '.join(step_name(n) for n in chosen)}]}}")
use("triggers")
print(len(chosen), "jobs;", dict(pools), file=sys.stderr)
# what a runner takes to pick a job up when one is free: the median measured wait on that pool
pick = {}
for pool in pools:
    w = [ts(j["started_at"]) - ts(j["created_at"]) for n in chosen for j in per[n]
         if POOL[",".join(j.get("labels") or [])] == pool and ts(j["started_at"]) >= ts(j["created_at"])]
    pick[pool] = st.median(w)
print("pickup", pick, file=sys.stderr)
CAP = {"linux": 400, "linux_arm": 100, "windows": 150, "windows_arm": 150, "macos": int(sys.argv[1]), "macos_intel": int(sys.argv[2])}
PRICE = {"linux": 0.006, "linux_arm": 0.005, "windows": 0.010, "windows_arm": 0.010, "macos": 0.062, "macos_intel": 0.062}
order = ["linux", "linux_arm", "windows", "windows_arm", "macos", "macos_intel"]
out = [HEADER := (Path(__file__).resolve().parent / "cpython_header.txt").read_text().rstrip(), "name: cpython-ci",
       "description: pushes and pull requests -> change detection -> about fifty build-and-test jobs on six kinds of runner -> all required checks pass",
       "library: [./library]", "components:",
       "  - name: runs", "    spec: cpython-ci/triggers", f"    params: {{kind: run, attrs: {{change: {{dist: choice, values: [{', '.join(KINDS)}], weights: [{', '.join(f'{weights[k]:.4f}' for k in KINDS)}]}}}}}}",
       "  - name: tests", "    type: Pipeline", "    params:", "      on_failure: continue", "      steps:", *steps,
       "  - name: route", "    type: FanOut",
       f"    params: {{outputs: [{', '.join(order)}], policy: by_attr, attr: pool, default: linux}}"]
for p in order:
    out += [f"  - name: {p}_pickup", "    type: Delay", f"    params: {{delay: {pick[p]:g} s}}",
            f"  - name: {p}", "    type: Server", f"    params: {{capacity: {CAP[p]}}}"]
out += ["  - name: green", "    type: Sink", "  - name: red", "    type: Sink", "connections:", "  - {from: runs, to: tests.in}", "  - {from: tests.steps, to: route}"]
for p in order:
    out += [f"  - {{from: route.{p}, to: {p}_pickup}}", f"  - {{from: {p}_pickup, to: {p}}}", f"  - {{from: {p}, to: tests.done}}"]
out += ["  - {from: tests.out, to: green}", "  - {from: tests.failed, to: red}", "costs:", "  currency: USD", "  components:"]
for p in order:
    out.append(f"    {p}: {{per_busy_minute: {PRICE[p]}}}")
(OUT / "cpython_ci.yaml").write_text("\n".join(out) + "\n")

def q(v, p): v = sorted(v); return v[min(len(v) - 1, int(p * len(v)))]
start = {r["id"]: ts(r["run_started_at"]) for r in done_}
m = {"runs": len(done_), "green": round(green_share, 3), "K": round(K, 3), "kinds": {}}
cost = lambda j: (ts(j["completed_at"]) - ts(j["started_at"])) / 60 * PRICE.get(POOL.get(",".join(j.get("labels") or []), "linux"), 0.006)
allw = []
for k in KINDS:
    walls = [max(ts(j["completed_at"]) for j in jr[r["id"]]) - start[r["id"]] for r in by[k] if r["conclusion"] == "success"]
    allw += walls
    m["kinds"][k] = {"runs": len(by[k]), "share": round(weights[k], 3), "green": round(sum(r["conclusion"] == "success" for r in by[k]) / len(by[k]), 2),
                     "wall_p50": round(q(walls, .5) / 60, 1), "usd": round(st.mean(sum(cost(j) for j in jr[r["id"]]) for r in by[k]), 2)}
m["wall_p50"], m["wall_p90"] = round(q(allw, .5) / 60, 1), round(q(allw, .9) / 60, 1)
m["usd"] = round(st.mean(sum(cost(j) for j in jr[r["id"]]) for r in done_), 2)
m["job_min"] = round(st.mean(sum(ts(j["completed_at"]) - ts(j["started_at"]) for j in jr[r["id"]]) / 60 for r in done_))
print(json.dumps(m), file=sys.stderr)
