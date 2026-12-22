#!/usr/bin/env python3
"""Template for "the real code" that stands in for a modelled component (software-in-the-loop).

proxim starts this once per run and sends one JSON request per line on stdin; answer each with
one JSON line on stdout. Everything else in the model stays simulated, so you can change this
file, rerun, and watch how your code behaves inside the whole system before it exists for real.

    uv run proxim run examples/home_projects.yaml --duration "7 d" \
        --swap 'brain_run={command: [python3, examples/real_step.py]}'
    uv run proxim swap-compare examples/home_projects.yaml --duration "7 d" --replications 3 \
        --swap 'brain_run={command: [python3, examples/real_step.py], record: real_calls.csv}'

Request:  {"component": "brain_run", "seq": 12, "now": 86412.5,
           "item": {"id": 40, "kind": "run", "created": 86000.0, "priority": 0, "size": 0,
                    "attrs": {...}, "path": ["events", "droplet_sync", "brain_poll", "brain_run"],
                    "count": 3, "children": [{"id": 37, "kind": "event", "size": 0, "attrs": {...}, "created": ...}, ...]}}
          count is 1 and children is [] for a plain item; a batch (as brain_run receives) lists its members
Response: any JSON. A dict may carry
    "duration": 42            simulated service time in seconds ("30 s", "2 min" also work);
                              leave it out and the call's own wall-clock time is used
    "attrs": {"k": "v"}       merged into the item for downstream components
    "port": "failed" / "fail": true   route the item to the failed port (counts a failure)
    "drop": true              discard the item
    "result": ...             stored as attrs.result; a non-dict response is stored the same way
"""
import json
import sys


def handle(request: dict) -> dict:
    item = request["item"]
    # --- your real logic goes here -------------------------------------------------------
    # e.g. call the function under development on item["children"] (the events in this run),
    # measure or estimate its cost, and report it as the simulated duration
    n = item.get("count") or 1
    return {"duration": 10 + 5 * n, "attrs": {"processed_by": "real_step.py", "events": n}}
    # ------------------------------------------------------------------------------------


for line in sys.stdin:
    line = line.strip()
    if line:
        print(json.dumps(handle(json.loads(line))), flush=True)
