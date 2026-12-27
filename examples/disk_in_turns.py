#!/usr/bin/env python3
"""A busy disk as a TurnServer, checked against the real one (examples/data/remote_disk_in_the_loop.json).

The real disk was kept busy by one workload (here `theirs`: 8 readers that each ask again as soon as they
are answered) while a second user (`ours`) read elsewhere on it at a given rate through 8 slots. A read of
ours waited up to a second and a half, and the more of them there were the sooner each was served.

The disk is one TurnServer between the two places: it stays where it is while there is work there, and a
read elsewhere gets the turn at a limit: either once it has waited `max_wait`, or once the turn has lasted
`max_stay`. Which of the two, how long, the time of one of our reads and the time lost moving over are fitted
to the real disk at 5 and 20 reads a second and checked at 2, 10 and 40.

    uv run python examples/disk_in_turns.py
"""
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from proxim.model import Model

RECORDED = Path(__file__).parent / "data" / "remote_disk_in_the_loop.json"
THEIR_READ = 1 / 300          # the other workload did about 300 reads a second with the disk to itself
READERS = SLOTS = 8
FIT_AT = (5, 20)


def disk(rate: float, limit: str, seconds: float, our_read: float, move: float) -> Model:
    return Model.from_dict({"name": "busy-disk", "resources": {"slots": {"capacity": SLOTS}}, "components": [
        {"name": "theirs", "type": "Source", "params": {"interarrival": 0, "count": READERS, "kind": "theirs"}},
        {"name": "ours", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 1 / rate}, "kind": "ours"}},
        {"name": "slot", "type": "Seize", "params": {"resource": "slots"}},
        {"name": "asked", "type": "Merge", "params": {"inputs": ["ours", "theirs", "again"]}},
        {"name": "disk", "type": "TurnServer", "params": {
            "service_time": {"expr": f"{THEIR_READ} if item.kind == 'theirs' else {our_read}"},
            "switch_time": move, limit: seconds}},
        {"name": "whose", "type": "FanOut", "params": {"outputs": ["ours", "theirs"], "policy": "rules", "default": "ours",
                                                    "rules": [{"when": "item.kind == 'theirs'", "to": "theirs"}]}},
        {"name": "free", "type": "Release", "params": {"resource": "slots"}},
        {"name": "answered", "type": "Sink"}],
        "connections": [{"from": "theirs", "to": "asked.theirs"}, {"from": "ours", "to": "slot"}, {"from": "slot", "to": "asked.ours"},
                        {"from": "asked", "to": "disk"}, {"from": "disk", "to": "whose"}, {"from": "whose.theirs", "to": "asked.again"},
                        {"from": "whose.ours", "to": "free"}, {"from": "free", "to": "answered"}]})


def figures(args) -> dict:
    rate, limit, limit_s, our_read, move, seconds = args
    r = disk(rate, limit, limit_s, our_read, move).run(duration=seconds, seed=1)
    g = r.components["disk"]["groups"]
    ours, theirs = g["ours"]["time"], g["theirs"]["time"]
    return {"mean_ms": ours["mean"] * 1e3, "median_ms": ours["p50"] * 1e3, "p95_ms": ours["p95"] * 1e3,
            "arrival_to_answer_ms": r.components["answered"]["latency"]["mean"] * 1e3,
            "their_ms_per_read": theirs["mean"] * 1e3, "all_reads_per_s": (g["ours"]["served"] + g["theirs"]["served"]) / r.end_time}


def real() -> dict:
    by_rate: dict = {}
    for run in json.loads(RECORDED.read_text())["runs"]:
        by_rate.setdefault(run["rate"], []).append(run)
    return {rate: {k: sum(x[k] for x in runs) / len(runs) for k in ("mean_ms", "median_ms", "p95_ms", "arrival_to_answer_ms",
                                                                       "disk_ms_per_read_all", "disk_all_reads_per_s")}
            for rate, runs in sorted(by_rate.items())}


def main() -> None:
    seen = real()
    grid = [(kind, w, s, m) for kind in ("max_wait", "max_stay") for w in (1.4, 1.5, 1.6)
            for s in (0.002, 0.004, 0.008, 0.012) for m in (0.0, 0.01, 0.02)]
    with ProcessPoolExecutor(max_workers=8) as pool:
        tried = list(pool.map(figures, [(rate, *g, 300) for g in grid for rate in FIT_AT], chunksize=4))

        def miss(i: int) -> float:
            return sum(abs(tried[2 * i + j][k] / seen[rate][k] - 1) for j, rate in enumerate(FIT_AT) for k in ("mean_ms", "median_ms", "p95_ms"))
        best = min(range(len(grid)), key=miss)
        limit, limit_s, our_read, move = grid[best]
        other = min((i for i in range(len(grid)) if grid[i][0] != limit), key=miss)
        model = dict(zip(seen, pool.map(figures, [(rate, limit, limit_s, our_read, move, 1500) for rate in seen])))
    print(f"fitted at {FIT_AT[0]} and {FIT_AT[1]} reads a second: {limit} {limit_s:g} s, one of our reads takes {our_read * 1e3:g} ms, "
          f"moving over {move * 1e3:g} ms (miss {miss(best):.2f}; the best with {grid[other][0]} instead: {miss(other):.2f})\n")
    print("| our reads a second | real disk: mean, median, p95 (ms) | TurnServer: mean, median, p95 | their reads, ms each: real, model | arrival to answer: real, model |")
    print("|---|---|---|---|---|")
    for rate, h in seen.items():
        m = model[rate]
        print(f"| {rate}{' (fitted here)' if rate in FIT_AT else ''} | {h['mean_ms']:.0f}, {h['median_ms']:.0f}, {h['p95_ms']:.0f} | "
              f"{m['mean_ms']:.0f}, {m['median_ms']:.0f}, {m['p95_ms']:.0f} | {h['disk_ms_per_read_all']:.0f}, {m['their_ms_per_read']:.0f} | "
              f"{h['arrival_to_answer_ms']:.0f}, {m['arrival_to_answer_ms']:.0f} |")
    print("\n" + json.dumps({"limit": limit, "limit_s": limit_s, "our_read_ms": our_read * 1e3, "move_ms": move * 1e3,
                             "rates": {str(k): {"real": seen[k], "model": model[k]} for k in seen}}))


if __name__ == "__main__":
    main()
