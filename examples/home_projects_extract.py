"""Timing measurements of the home-projects loop from that repository's git history (read only).

    python examples/home_projects_extract.py ~/src/home-projects 2026-12-20 2026-12-26 week.csv

Only instants and durations leave the repository: no event text, no names. The rows are the ones
`proxim import csv` reads:

    events          the gap between one commit of events on the droplet and the next
    droplet-commit  an event's own timestamp -> the commit that carried it
    apply-inbox     how long an on-demand apply run took (state/apply-status.json: startedAt -> finishedAt)
    briefing-*      how long a scheduled briefing took (morning, evening): it holds the same run lock
    brain-pickup    the oldest event waiting -> the start of the run that took it (kind `wait`)
    apply-failed    a run that did not end `done` (its duration, when it has one)

With a fifth argument, a second file gets one row per apply run: its start, its end, how it ended and how
many events it took (for asking how the number of model runs depends on how events are batched).

Nothing is written to the repository and nothing is fetched: it reads the history that is already there.
"""
import csv, datetime as dt, json, re, subprocess, sys

repo, since, until, out = sys.argv[1:5]
runs_out = sys.argv[5] if len(sys.argv) > 5 else None      # optional: one row per apply run (start, end, events)


def git(*args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


EVENT = re.compile(r"^\+- (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)) ")
commits = []                       # (commit instant, [event instants])
log = git("log", "--reverse", f"--since={since}", f"--until={until}", "--format=%x01%cI %s", "-p", "--unified=0", "--", "inbox.md")
for chunk in log.split("\x01")[1:]:
    head, _, body = chunk.partition("\n")
    when, _, subject = head.partition(" ")
    if not subject.startswith("web:"):          # the droplet's own commits of new events, not a rewrite of the inbox
        continue
    events = [ts(m.group(1)) for line in body.split("\n") if (m := EVENT.match(line))]
    if events:
        commits.append((ts(when), events))

runs = {}                          # startedAt -> (start, end or None, state, kind)
for sha in git("log", "--reverse", f"--since={since}", f"--until={until}", "--format=%H", "--", "state/apply-status.json").split():
    try:
        d = json.loads(git("show", f"{sha}:state/apply-status.json"))
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        continue
    if not d.get("startedAt"):
        continue
    start = ts(d["startedAt"])
    end = ts(d["finishedAt"]) if d.get("finishedAt") else None
    if start not in runs or end is not None:
        runs[start] = (start, end, d.get("state"), d.get("kind") or "on-demand")
runs = sorted(runs.values())

rows = []
for (a, _), (b, _) in zip(commits, commits[1:]):
    rows.append(("events", "arrival", "", a, b))
for at, events in commits:
    for e in events:
        rows.append(("droplet-commit", "service", max(0.0, at - e), "", ""))
prev = float("-inf")
taken = []
for start, end, state, kind in runs:
    if kind != "on-demand":                     # a scheduled briefing: it holds the same lock
        if end is not None and end >= start and state == "done":
            rows.append(("briefing-" + kind.replace("scheduled-", ""), "service", end - start, "", ""))
        prev = max(prev, start)                 # a briefing folds in what was waiting: those events are taken
        continue
    if end is not None and end >= start:
        rows.append(("apply-inbox" if state == "done" else "apply-failed", "service", end - start, "", ""))
    waiting = [at for at, _ in commits if prev < at <= start]      # committed since the run before, not yet taken
    taken.append((start, end if end is not None else "", state,
                  sum(len(e) for at, e in commits if prev < at <= start)))
    if waiting:
        rows.append(("brain-pickup", "wait", start - min(waiting), "", ""))
        prev = start
if runs_out:
    with open(runs_out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["start", "end", "state", "events"])
        w.writerows(taken)

with open(out, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["component", "kind", "duration", "start", "end"])
    w.writerows(rows)
n = lambda c: sum(r[0] == c for r in rows)
print(f"{out}: {sum(len(e) for _, e in commits)} events in {len(commits)} commits, {len(runs)} runs "
      f"({n('apply-failed')} not done), {n('brain-pickup')} pickups")
