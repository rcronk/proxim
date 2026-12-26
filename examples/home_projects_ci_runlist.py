"""The run list of one workflow through `gh api` (GET only): when each run was created, which event started it, how
it ended, whether it was on main, and whether a push was the droplet's own (its commit message starts `web: `; only
that yes or no is kept, not the message).

    python examples/home_projects_ci_runlist.py OWNER/REPO tests.yml 10 tests_list.json        # 10 pages of 100, newest first
"""
import json, subprocess, sys
repo, wf, pages, out = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
rows = []
for page in range(1, pages + 1):
    r = subprocess.run(["gh", "api", f"repos/{repo}/actions/workflows/{wf}/runs?per_page=100&page={page}"], capture_output=True, text=True)
    if r.returncode:
        print("stopped at page", page, r.stderr[:120]); break
    got = json.loads(r.stdout)["workflow_runs"]
    for x in got:
        rows.append({"id": x["id"], "event": x["event"], "created_at": x["created_at"], "conclusion": x["conclusion"],
                     "main": x.get("head_branch") == "main",
                     "web": ((x.get("head_commit") or {}).get("message") or "").startswith("web: ")})
    if len(got) < 100:
        break
json.dump(rows, open(out, "w"))
print(wf, len(rows), rows[-1]["created_at"], rows[0]["created_at"])
