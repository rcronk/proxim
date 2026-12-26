"""Write what started the home-projects CI workflows as whole measured days, to be replayed a day at a time.

    python examples/home_projects_ci_triggers.py tests_list.json inv_list.json 2026-12-06 2026-12-26 \
        examples/library/home-projects-ci/triggers.yaml

The two files are run lists from home_projects_ci_runlist.py. Each run becomes one item at its creation time (seconds
from the first day's midnight, UTC-5) with the attribute `trigger`: tests_pr, tests_push, inv_pr, inv_push (a push
that is not the droplet's own), inv_web (the droplet's own: a phone tap) or inv_schedule. A development day has a
dozen pull requests and a quiet one none, and a run of either costs a whole billed minute at least: drawing days whole
keeps that.
"""
import datetime as dt
import json
import sys

tests, inv, since, until, out = sys.argv[1:6]
tz = dt.timezone(dt.timedelta(hours=-5))
t0, t1 = (dt.datetime.fromisoformat(d).replace(tzinfo=tz).timestamp() for d in (since, until))
rows = []
for path, prefix in ((tests, "tests"), (inv, "inv")):
    for r in json.load(open(path)):
        t = dt.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).timestamp()
        if not t0 <= t < t1:
            continue
        what = {"pull_request": "pr", "schedule": "schedule"}.get(r["event"], "web" if r["web"] and prefix == "inv" else "push")
        if prefix == "tests" and what == "schedule":
            continue
        rows.append((int(t - t0), f"{prefix}_{what}"))
rows.sort()
days = round((t1 - t0) / 86400)
count = {}
for _, k in rows:
    count[k] = count.get(k, 0) + 1
with open(out, "w") as f:
    f.write("name: home-projects-ci/triggers\ntype: Source\n"
            "description: What started the two workflows, as whole measured days replayed in random order\n"
            "tags: [home-projects-ci, measured]\nparams:\n  replay_blocks: 1 d\n  replay:\n")
    for i in range(0, len(rows), 6):
        f.write("    " + "".join(f"- {{at: {t}, trigger: {k}}}\n    " for t, k in rows[i:i + 6]).rstrip() + "\n")
    f.write(f"provenance:\n  source: measurement\n  date: '{dt.date.today()}'\n  notes: '{len(rows)} runs created over {days} whole days "
            f"from {since} (" + ", ".join(f"{k} {v / days:.1f} a day" for k, v in sorted(count.items()))
            + "); written by examples/home_projects_ci_triggers.py from the Actions run lists.'\n")
print(len(rows), "runs over", days, "days:", {k: round(v / days, 1) for k, v in sorted(count.items())})
