#!/usr/bin/env python3
"""Hardware in the loop: a simulated disk, the real disk in its place, and the simulated disk put right.

A file store reads 1 MiB objects straight from disk; requests arrive at random at a given rate
and up to 16 are in the disk at once. Three versions of the disk part, the rest of the model the same:

  first guess   a Server with 16 slots whose service time is what one read alone was measured to take
  the real disk examples/real_disk.py in the loop (`overlap: true`, the run paced to the wall clock),
                so the disk itself decides how long 5 or 16 reads at once take
  put right     a part that shares a fixed number of bytes a second among the reads in it, the number
                fitted to the real disk at one rate and then checked at the rates it never saw

    uv run python examples/disk_in_the_loop.py DIRECTORY [seconds at each rate, default 10]

DIRECTORY gets a 256 MB test file; reads only, nothing else is written. Results from the machine this
was written on are in examples/data/disk_in_the_loop.json.
"""
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from real_disk import RealDisk                                                  # noqa: E402
from proxim.model import Model                                                  # noqa: E402

MIB = 1024 * 1024
RATES = [200, 400, 600, 800]            # reads a second
FIT_AT = 600
SLOTS = 16


def store(rate: float, disk: dict) -> Model:
    return Model.from_dict({"name": "file-store", "components": [
        {"name": "requests", "type": "Source",
         "params": {"interarrival": {"dist": "exponential", "mean": 1.0 / rate}, "kind": "read", "size": MIB}},
        {"name": "disk", **disk},
        {"name": "served", "type": "Sink"}],
        "connections": [{"from": "requests", "to": "disk"}, {"from": "disk", "to": "served"}]})


def figures(r) -> dict:
    lat = r.components["served"]["latency"]
    return {"per_s": lat["count"] / r.end_time, "mean_ms": lat["mean"] * 1e3,
            "p95_ms": lat["p95"] * 1e3, "in_disk_mean": (r.components["disk"].get("busy") or {}).get("mean")}


def first_guess(alone: list[float]) -> dict:
    return {"type": "Server", "params": {"capacity": SLOTS, "service_time": {"dist": "empirical", "samples": alone}}}


def put_right(bytes_per_s: float) -> dict:
    return {"type": "ProcessorSharingServer", "params": {"rate": bytes_per_s, "work_from": "size"}}


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    directory, seconds = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 10.0
    disk = RealDisk(directory, seed=1)
    alone = [disk.io("read", MIB)["duration"] for _ in range(400)]
    print(f"one read alone: mean {statistics.mean(alone) * 1e3:.2f} ms, so the first guess is a disk good for "
          f"{SLOTS / statistics.mean(alone):,.0f} reads a second")
    real = {}
    for rate in RATES:
        m = store(rate, {"type": "ExternalCall", "params": {"fn": disk, "concurrency": SLOTS, "overlap": True}})
        real[rate] = figures(m.run(duration=seconds, seed=1, realtime_factor=1.0))
    guess = {rate: figures(store(rate, first_guess(alone)).run(duration=120, seed=1)) for rate in RATES}

    # one number to fit: the bytes a second the disk shares out, from the real run at one rate
    def miss(b: float) -> float:
        return abs(figures(store(FIT_AT, put_right(b)).run(duration=20, seed=1))["mean_ms"] - real[FIT_AT]["mean_ms"])
    lo, hi = 0.3 * MIB / statistics.mean(alone), 3.0 * MIB / statistics.mean(alone)
    grid = [lo + (hi - lo) * i / 40 for i in range(41)]
    best = min(grid, key=miss)
    right = {rate: figures(store(rate, put_right(best)).run(duration=120, seed=1)) for rate in RATES}
    print(f"put right: the disk shares out {best / MIB:,.0f} MiB a second (fitted at {FIT_AT} reads a second)\n")
    print("| reads a second | first guess: mean, p95 (ms) | real disk: mean, p95 (ms) | put right: mean, p95 (ms) | in the real disk at once |")
    print("|---|---|---|---|---|")
    for rate in RATES:
        g, h, p = guess[rate], real[rate], right[rate]
        mark = " (fitted here)" if rate == FIT_AT else ""
        print(f"| {rate}{mark} | {g['mean_ms']:.2f}, {g['p95_ms']:.2f} | {h['mean_ms']:.2f}, {h['p95_ms']:.2f} | "
              f"{p['mean_ms']:.2f}, {p['p95_ms']:.2f} | {h['in_disk_mean']:.1f} |")
    out = {"one_read_alone_ms": statistics.mean(alone) * 1e3, "shared_mib_per_s": best / MIB, "seconds_each": seconds,
           "rates": {str(k): {"first_guess": guess[k], "real": real[k], "put_right": right[k]} for k in RATES}}
    print("\n" + json.dumps(out))


if __name__ == "__main__":
    main()
