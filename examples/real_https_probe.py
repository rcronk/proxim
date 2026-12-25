#!/usr/bin/env python3
"""A real HTTPS hop standing in for a modelled one, read only and with a budget of real calls.

Each simulated request becomes one GET of a health endpoint, and the time it really took is the
simulated service time. After PROXIM_PROBE_MAX real calls (default 60) no more are made: the
durations already measured are handed out again in turn, so a long run does not lean on a
production server. The address comes from the environment and is never written anywhere.

    PROXIM_PROBE_URL=https://example.org/api/health uv run proxim swap-compare examples/home_projects.yaml \
        --duration "3 d" --replications 3 \
        --swap 'phone_to_droplet={command: [python3, examples/real_https_probe.py], record: https_calls.csv}'
"""
import json
import os
import sys
import time
import urllib.request

URL = os.environ.get("PROXIM_PROBE_URL")
BUDGET = int(os.environ.get("PROXIM_PROBE_MAX", "60"))
PAUSE = float(os.environ.get("PROXIM_PROBE_PAUSE", "0.2"))     # seconds between real calls
if not URL:
    sys.exit("real_https_probe.py: set PROXIM_PROBE_URL to the endpoint to GET")
seen: list[float] = []
handed = 0


def probe() -> tuple[float, int]:
    start = time.monotonic()
    req = urllib.request.Request(URL, method="GET", headers={"User-Agent": "proxim-probe"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
            status = r.status
    except urllib.error.HTTPError as e:         # an answer all the same: its time counts
        status = e.code
    return time.monotonic() - start, status


for line in sys.stdin:
    if not line.strip():
        continue
    json.loads(line)
    if len(seen) < BUDGET:
        took, status = probe()
        seen.append(took)
        time.sleep(PAUSE)
        out = {"duration": took, "attrs": {"probe": "real", "status": status}}
    else:
        out = {"duration": seen[handed % len(seen)], "attrs": {"probe": "replayed"}}
        handed += 1
    print(json.dumps(out), flush=True)
