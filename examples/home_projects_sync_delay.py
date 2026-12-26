"""How long the brain's pushes waited for the droplet's sync timer (read only).

    python examples/home_projects_sync_delay.py ~/src/home-projects sync.log 2026-12-26 2027-01-02 delay.csv

`sync.log` is the droplet's own sync log (or the lines of it that say `sync-data: <before> -> <after>`, each
with the instant it was written). For every such pull the commits it brought are looked up in the
repository's history, and the wait of each is the pull's instant less the commit's: what the model calls the
droplet_sync poller's batch age. Only durations are written (component `droplet-sync`, kind `wait`), one row
per commit pulled, so the file can be appended to the week's measurements:

    proxim import csv week.csv ...   then validate components.droplet_sync.batch_age.p50 against droplet-sync wait

Commits the droplet made itself (events from the phone) are left out: they were never waiting for a pull.
"""
import csv, datetime as dt, re, subprocess, sys

repo, log, since, until, out = sys.argv[1:6]
lo, hi = (dt.datetime.fromisoformat(d).astimezone().timestamp() for d in (since, until))
LINE = re.compile(r"^(\S+) sync-data: ([0-9a-f]{7,40}) -> ([0-9a-f]{7,40})\s*$")


def git(*args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


rows, pulls, unknown = [], 0, 0
for line in open(log):
    m = LINE.match(line.strip())
    if not m:
        continue
    at = dt.datetime.fromisoformat(m.group(1)).timestamp()
    if not lo <= at < hi:
        continue
    pulls += 1
    try:        # the commits this pull brought, with when each was made and what it touched
        text = git("log", "--format=%x01%ct", "--name-only", f"{m.group(2)}..{m.group(3)}")
    except subprocess.CalledProcessError:
        unknown += 1                                # a sha this checkout does not have (fetch first)
        continue
    for block in text.split("\x01")[1:]:
        head, *files = [x for x in block.splitlines() if x.strip()]
        if files and all(f.endswith("inbox.md") or f.startswith("state/usage") for f in files):
            continue                                # the droplet's own commit, rebased over the pull
        rows.append(("droplet-sync", "wait", max(0.0, at - float(head)), "", ""))

with open(out, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["component", "kind", "duration", "start", "end"])
    w.writerows(rows)
waits = sorted(r[2] for r in rows)
mid = f", median wait {waits[len(waits) // 2]:.0f} s" if waits else ""
print(f"{out}: {pulls} pulls, {len(rows)} commits pulled{mid}" + (f", {unknown} pulls with a commit not in this checkout" if unknown else ""))
