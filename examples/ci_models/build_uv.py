"""Write examples/uv_ci.yaml and its spec library from the fetched history (see README.md beside this file).
   build_uv.py [caps.json]   -> prints the measured figures the model is checked against"""
import collections, datetime as dt, json, math, re, shutil, statistics as st, sys
from pathlib import Path
import yaml
from proxim.importers.propose import spec_slug

import os
S = Path(os.environ["CI_HISTORY"])       # the directory with raw.json, ci.yml and lib/ (see README.md here)
# where the model and its library are written: CI_OUT=examples replaces the committed example
OUT = Path(os.environ.get("CI_OUT") or S / "out")
HEADER = Path(__file__).resolve().parent / "uv_header.txt"
def ts(s): return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
raw = json.load(open(S / "raw.json"))
runs = [r for r in raw["runs"] if r["conclusion"] in ("success", "failure")]
jr = collections.defaultdict(list)
for j in raw["jobs"]:
    if j["conclusion"] in ("success", "failure"):
        jr[j["run_id"]].append(j)
runs = [r for r in runs if jr[r["id"]]]
def cls(n): return "docs" if n < 25 else "code" if n < 90 else "main" if n < 135 else "release"
KINDS = ["code", "main", "release", "docs"]
by = collections.defaultdict(list)
for r in runs:
    by[cls(len(jr[r["id"]]))].append(r)
kind_of = {r["id"]: k for k, rs in by.items() for r in rs}
weights = {k: len(by[k]) / len(runs) for k in KINDS}
per = collections.defaultdict(list)
for js in jr.values():
    for j in js:
        per[j["name"]].append(j)
share = {n: {k: sum(any(j["name"] == n for j in jr[r["id"]]) for r in by[k]) / len(by[k]) for k in KINDS} for n in per}
chosen = [n for n in per if any(share[n][k] >= 0.1 for k in KINDS) and len(per[n]) >= 8]
when = {n: [k for k in KINDS if share[n][k] >= 0.1] for n in chosen}

chance = {n: sum(weights[k] * share[n][k] for k in when[n]) / sum(weights[k] for k in when[n]) for n in chosen}
chance = {n: (1.0 if c >= 0.97 else round(c, 2)) for n, c in chance.items()}

# which top-level job of ci.yml a job belongs to, and what that needs
wf = yaml.safe_load(open(S / "ci.yml"))["jobs"]
callers = {str(j.get("name") or k): k for k, j in wf.items()}
def group(name):
    best = None
    for disp, k in callers.items():
        if (name == disp or name.startswith(disp + " / ")) and (best is None or len(disp) > len(best[0])):
            best = (disp, k)
    return best[1] if best else None
needs = {k: ([j["needs"]] if isinstance(j.get("needs"), str) else list(j.get("needs") or [])) for k, j in wf.items()}
members = collections.defaultdict(list)
for n in chosen:
    members[group(n)].append(n)
print("ungrouped:", members.get(None), file=sys.stderr)
start = {r["id"]: ts(r["run_started_at"]) for r in raw["runs"]}
byrun = {rid: {j["name"]: j for j in js} for rid, js in jr.items()}
def inner_deps(b):
    """jobs of the same group that were always finished when b was created (b not being of the first wave)"""
    g = group(b)
    first = []
    for rid, js in byrun.items():
        if b in js:
            mine = [ts(j["created_at"]) for n, j in js.items() if group(n) == g]
            first.append(ts(js[b]["created_at"]) - min(mine))
    if st.median(first) < 5:
        return []
    out = []
    for a in members[g]:
        if a == b:
            continue
        co = [(ts(js[a]["completed_at"]), ts(js[b]["created_at"])) for js in byrun.values() if a in js and b in js]
        if len(co) >= 5 and sum(x <= y + 3 for x, y in co) >= 0.9 * len(co):
            out.append(a)
    return out
deps = {}
for n in chosen:
    d = inner_deps(n)
    if not d:
        d = [m for g in needs.get(group(n), []) for m in members.get(g, [])]
    deps[n] = d
# drop any dependency that would close a cycle (inferred ones can)
order, state = [], {}
def visit(n, stack=()):
    state[n] = 1
    for d in list(deps[n]):
        if state.get(d) == 1:
            deps[n].remove(d)
        elif d not in state:
            visit(d)
    state[n] = 2
    order.append(n)
sys.setrecursionlimit(10000)
for n in chosen:
    if n not in state:
        visit(n)

lib_src, lib_dst = S / "lib" / "uv-ci", OUT / "library" / "uv-ci"
shutil.rmtree(lib_dst, ignore_errors=True)
def use(name):
    slug = spec_slug(name)
    dst = lib_dst / (slug + ".yaml")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(lib_src / (slug + ".yaml"), dst)
    return "uv-ci/" + slug
def step_name(name): return spec_slug(name).replace("/", "-")
assert len({step_name(n) for n in chosen}) == len(chosen)
def rate(name): return float((yaml.safe_load(open(lib_src / (spec_slug(name) + ".yaml")))["params"]).get("failure") or 0.0)
rates = {n: rate(n) for n in chosen}
green_share = sum(r["conclusion"] == "success" for r in runs) / len(runs)
def green(K): return sum(weights[k] * math.prod(1 - chance[n] * min(1, K * rates[n]) for n in chosen if k in when[n]) for k in KINDS)
lo, hi = 0.0, 1.0
for _ in range(50):
    mid = (lo + hi) / 2
    lo, hi = (mid, hi) if green(mid) > green_share else (lo, mid)
K = (lo + hi) / 2
def pool_of(label): return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "unlabelled"
label_of = {n: collections.Counter(",".join(j.get("labels") or []) for j in per[n]).most_common(1)[0][0] for n in chosen}
pools = sorted({pool_of(l) for l in label_of.values()})
waits = collections.defaultdict(list); conc = collections.defaultdict(list)
for n in chosen:
    for j in per[n]:
        w = ts(j["started_at"]) - ts(j["created_at"])
        if w >= 0:
            waits[pool_of(label_of[n])].append(w)
        conc[pool_of(label_of[n])] += [(ts(j["started_at"]), 1), (ts(j["completed_at"]), -1)]
peak = {}
for p, e in conc.items():
    e.sort(); cur = mx = 0
    for _, x in e:
        cur += x; mx = max(mx, cur)
    peak[p] = mx
caps = json.load(open(sys.argv[1])) if len(sys.argv) > 1 else {}
def q(v, p): v = sorted(v); return v[min(len(v) - 1, int(p * len(v)))]
SHARED = {"macos_15": "macos_standard", "macos_15_intel": "macos_standard", "macos_latest": "macos_standard",
          "windows_latest": "windows_standard", "windows_11_arm": "windows_standard", "windows_2022": "windows_standard",
          "windows_2025": "windows_standard"}
RES = {"macos_standard": caps.get("macos_standard", 5), "windows_standard": caps.get("windows_standard", 55)}
CAP = {p: caps.get(p, max(50, 4 * peak[p])) for p in pools}
pick = {p: st.median(waits[p]) for p in pools}
steps = []
for n in sorted(chosen, key=lambda n: order.index(n)):
    extra = ""
    if deps[n]:
        extra += f", deps: [{', '.join(step_name(d) for d in deps[n])}]"
    if len(when[n]) < len(KINDS):
        extra += f", when: {{change: [{', '.join(when[n])}]}}"
    if chance[n] < 1:
        extra += f", chance: {chance[n]}"
    steps.append(f"        - {{name: {step_name(n)}, spec: {use(n)}, attrs: {{pool: {pool_of(label_of[n])}}}, "
                 f"failure: {min(1, rates[n] * K):.5f}{extra}}}")
use("triggers")
vals = ", ".join(KINDS); wts = ", ".join(f"{weights[k]:.4f}" for k in KINDS)
out = [HEADER.read_text().rstrip(), "name: uv-ci",
       "description: pushes and pull requests -> plan -> the jobs that kind of change calls for, on runners from three providers -> all required jobs passed",
       "library: [./library]", "resources:", *(f"  {k}: {{capacity: {v}}}" for k, v in RES.items()), "components:",
       "  - name: runs", "    spec: uv-ci/triggers",
       f"    params: {{kind: run, attrs: {{change: {{dist: choice, values: [{vals}], weights: [{wts}]}}}}}}",
       "  - name: ci", "    type: Pipeline", "    params:", "      on_failure: continue", "      steps:", *steps,
       "  - name: route", "    type: FanOut",
       f"    params: {{outputs: [{', '.join(pools)}], policy: by_attr, attr: pool}}"]
for p in pools:
    w = sorted(waits[p])
    if p in SHARED:          # a standard runner picks a job up in about four seconds when one is free; the rest is queueing
        spec = "4 s"
    elif q(w, .9) > 60:      # waits that are not a constant pickup: replayed as measured (100 evenly spaced quantiles)
        qs = [w[min(len(w) - 1, int((i + 0.5) / 100 * len(w)))] for i in range(100)]
        spec = f"{{dist: empirical, samples: [{', '.join(f'{x:g}' for x in qs)}]}}"
    else:
        spec = f"{pick[p]:g} s"
    out += [f"  - name: {p}_pickup", "    type: Delay", f"    params: {{delay: {spec}}}",
            f"  - name: {p}", "    type: Server",
            f"    params: {{resource: {SHARED[p]}}}" if p in SHARED else f"    params: {{capacity: {CAP[p]}}}"]
out += ["  - name: green", "    type: Sink", "  - name: red", "    type: Sink", "connections:",
        "  - {from: runs, to: ci.in}", "  - {from: ci.steps, to: route}"]
for p in pools:
    out += [f"  - {{from: route.{p}, to: {p}_pickup}}", f"  - {{from: {p}_pickup, to: {p}}}", f"  - {{from: {p}, to: ci.done}}"]
out += ["  - {from: ci.out, to: green}", "  - {from: ci.failed, to: red}"]
out += ["costs:", "  currency: runner-min", "  components:"]
out += [f"    {p}: {{per_busy_minute: 1}}" for p in pools if p not in SHARED]
out += ["  resources:"] + [f"    {k}: {{per_busy_minute: 1}}" for k in RES]
(OUT / "uv_ci.yaml").write_text("\n".join(out) + "\n")

m = {"runs": len(runs), "green_share": round(green_share, 3), "failure_scale": round(K, 3), "jobs": len(chosen),
     "weights": {k: round(v, 3) for k, v in weights.items()}, "kinds": {}, "pools": {}}
def q(v, p): v = sorted(v); return v[min(len(v) - 1, int(p * len(v)))]
allw = []
for k in KINDS:
    walls = [max(ts(j["completed_at"]) for j in jr[r["id"]]) - start[r["id"]] for r in by[k] if r["conclusion"] == "success"]
    allw += walls
    mins = [sum(ts(j["completed_at"]) - ts(j["started_at"]) for j in jr[r["id"]]) / 60 for r in by[k]]
    m["kinds"][k] = {"runs": len(by[k]), "green": round(sum(r["conclusion"] == "success" for r in by[k]) / len(by[k]), 2),
                     "wall_p50_min": round(q(walls, .5) / 60, 1), "wall_p90_min": round(q(walls, .9) / 60, 1),
                     "job_min_p50": round(st.median(mins)), "steps": sum(k in when[n] for n in chosen)}
m["wall_p50_min"], m["wall_p90_min"] = round(q(allw, .5) / 60, 1), round(q(allw, .9) / 60, 1)
for p in pools:
    m["pools"][p] = {"jobs": len(waits[p]), "wait_mean": round(st.mean(waits[p]), 1), "wait_p50": pick[p], "wait_p90": q(waits[p], .9),
                     "peak": peak[p], "cap": CAP[p]}
json.dump(m, open(S / "measured.json", "w"), indent=1)
print(json.dumps({k: v for k, v in m.items() if k != "pools"}))
for p, v in m["pools"].items(): print(f"  {p:48s} {v}")
