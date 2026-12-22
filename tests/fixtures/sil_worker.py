"""A stand-in for "the developer's real code" in the software-in-the-loop tests.

Reads one JSON request per line on stdin and answers one JSON line on stdout. Modes:
  double     answer {"attrs": {"doubled": size * 2}, "duration": D}
  sleep      sleep S wall seconds and answer {} (timing comes from the wall clock)
  fail-odd   odd item ids answer {"fail": true}, even ones {"duration": D}
  drop-big   items with size > 5 answer {"drop": true}
  echo       answer the request itself (so a test can inspect what the real code saw)
  bad        answer text that is not JSON
"""
import argparse
import json
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("--mode", default="double")
ap.add_argument("--duration", type=float, default=2.0)
ap.add_argument("--sleep", type=float, default=0.02)
ap.add_argument("--exit-marker", default=None)
a = ap.parse_args()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    item = req["item"]
    if a.mode == "double":
        out = {"attrs": {"doubled": item["size"] * 2}, "duration": a.duration}
    elif a.mode == "sleep":
        time.sleep(a.sleep)
        out = {}
    elif a.mode == "fail-odd":
        out = {"fail": True} if item["id"] % 2 else {"duration": a.duration}
    elif a.mode == "drop-big":
        out = {"drop": True} if item["size"] > 5 else {"duration": a.duration}
    elif a.mode == "echo":
        out = {"result": req, "duration": a.duration}
    elif a.mode == "bad":
        print("not json at all", flush=True)
        continue
    else:
        raise SystemExit(f"unknown mode {a.mode}")
    print(json.dumps(out), flush=True)

if a.exit_marker:
    with open(a.exit_marker, "w") as fh:
        fh.write("bye\n")
