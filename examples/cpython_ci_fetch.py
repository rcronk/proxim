"""Fetch a public repository's completed runs of one workflow, and their jobs, through `gh api` (GET only).

    python examples/cpython_ci_fetch.py python/cpython build.yml 3 raw.json     # 3 pages of 100 runs
    python examples/cpython_ci_fetch.py OWNER/REPO tests.yml 1 raw.json steps  # with each job's steps

Writes {"runs": [...], "jobs": [...]} with the timing fields only. `proxim import github_actions` reads it as
it is: it leaves out the skipped and cancelled jobs, which have no real duration, and keeps the runs for
`proxim measurements run.json --replay run`. About one request a run.
"""
import json, subprocess, sys, time
repo, wf, pages, out = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
with_steps = "steps" in sys.argv[5:]
def api(path):
    for attempt in range(5):                      # a dropped connection is tried again, a refusal is not
        r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
        if not r.returncode:
            return json.loads(r.stdout)
        if "rate limit" in r.stderr.lower() or " 403" in r.stderr or " 404" in r.stderr:
            break
        time.sleep(5 * (attempt + 1))
    raise SystemExit(f"{path}: {r.stderr[:200]}")
runs = []
for page in range(1, pages + 1):
    runs += api(f"repos/{repo}/actions/workflows/{wf}/runs?per_page=100&status=completed&page={page}")["workflow_runs"]
keep = [{k: r.get(k) for k in ("id", "event", "conclusion", "created_at", "run_started_at", "updated_at", "run_attempt", "head_branch")} for r in runs]
jobs = []
for i, r in enumerate(runs):
    page = 1
    while True:
        try:
            js = api(f"repos/{repo}/actions/runs/{r['id']}/jobs?per_page=100&page={page}").get("jobs", [])
        except SystemExit as e:                   # one run the server will not list: leave it out, say so
            print("skipped", e, flush=True)
            jobs = [j for j in jobs if j["run_id"] != r["id"]]
            keep = [k for k in keep if k["id"] != r["id"]]
            break
        for j in js:
            jobs.append({k: j.get(k) for k in ("id", "run_id", "name", "status", "conclusion", "created_at", "started_at",
                                                "completed_at", "labels", "runner_group_name", "run_attempt")})
            if with_steps:                        # a job's steps, for a model that has them as Pipeline steps
                jobs[-1]["steps"] = [{k: st.get(k) for k in ("name", "number", "status", "conclusion", "started_at",
                                                              "completed_at")} for st in j.get("steps") or []]
        if len(js) < 100:
            break
        page += 1
    if i % 25 == 0:
        print(i, len(jobs), flush=True)
json.dump({"runs": keep, "jobs": jobs}, open(out, "w"))
print("runs", len(keep), "jobs", len(jobs))
