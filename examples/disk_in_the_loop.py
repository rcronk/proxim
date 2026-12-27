#!/usr/bin/env python3
"""Hardware in the loop: a simulated disk, the real disk in its place, and the simulated disk put right.

A file store reads 1 MiB objects straight from disk; requests arrive at random at a given rate
and up to 16 are in the disk at once. Three versions of the disk part, the rest of the model the same:

  first guess   a Server with 16 slots whose service time is what one read alone was measured to take
  the real disk examples/real_disk.py in the loop (`overlap: true`, the run paced to the wall clock),
                so the disk itself decides how long 5 or 16 reads at once take
  put right     the first guess with a read slowed by the number of reads in the disk with it, the two
                numbers of that fitted to the real disk at two rates and checked at the two it never saw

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
RATES = [300, 600, 1200, 1800]          # reads a second
FIT_AT = (600, 1800)
SLOTS = 16


def store(rate: float, disk: dict, size: int = MIB) -> Model:
    return Model.from_dict({"name": "file-store", "components": [
        {"name": "requests", "type": "Source",
         "params": {"interarrival": {"dist": "exponential", "mean": 1.0 / rate}, "kind": "read", "size": size}},
        {"name": "disk", **disk},
        {"name": "served", "type": "Sink"}],
        "connections": [{"from": "requests", "to": "disk"}, {"from": "disk", "to": "served"}]})


def figures(r) -> dict:
    """Time in the disk: what the real disk itself reports, or for a simulated one the time through the model
    (the disk is its only part). `through_ms` is arrival to departure, which for the real disk has the trip to
    the device and back in it."""
    lat, disk = r.components["served"]["latency"], r.components["disk"]
    own = disk["service"] if disk.get("type") == "ExternalCall" else lat
    return {"per_s": lat["count"] / r.end_time, "mean_ms": own["mean"] * 1e3, "p95_ms": own["p95"] * 1e3,
            "through_ms": lat["mean"] * 1e3, "in_disk_mean": lat["count"] / r.end_time * own["mean"]}


def first_guess(alone: list[float], slots: int = SLOTS) -> dict:
    return {"type": "Server", "params": {"capacity": slots, "service_time": {"dist": "empirical", "samples": alone}}}


def put_right(alone: list[float], base: float, per_read: float, slots: int = SLOTS) -> dict:
    """The same 16 slots, but a read takes `base + per_read * (reads in the disk)` times what it takes alone."""
    return {"type": "Server", "params": {"capacity": slots, "service_time": {"dist": "empirical", "samples": alone},
                                         "load_factor": {"expr": f"{base} + {per_read} * state.busy"}}}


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
        m = store(rate, {"type": "ExternalCall", "params": {
            "command": [sys.executable, str(Path(__file__).parent / "real_disk.py")], "env": {"PROXIM_DISK_DIR": directory},
            "concurrency": SLOTS, "overlap": True}})
        real[rate] = figures(m.run(duration=seconds, seed=1, realtime_factor=1.0))
    guess = {rate: figures(store(rate, first_guess(alone)).run(duration=30, seed=1)) for rate in RATES}

    # two numbers to fit, on the real runs at two of the rates; the other two rates are then a check
    def miss(pair: tuple[float, float]) -> float:
        return sum(abs(figures(store(rate, put_right(alone, *pair)).run(duration=4, seed=1))["mean_ms"] / real[rate]["mean_ms"] - 1)
                   for rate in FIT_AT)
    grid = [(1.0 + 0.1 * i, 0.05 * j) for i in range(11) for j in range(13)]
    base, per_read = min(grid, key=miss)
    right = {rate: figures(store(rate, put_right(alone, base, per_read)).run(duration=30, seed=1)) for rate in RATES}
    print(f"put right: a read takes {base:.1f} + {per_read:.2f} for each read in the disk, times what it takes alone "
          f"(fitted at {FIT_AT[0]} and {FIT_AT[1]} reads a second)\n")
    print("| reads a second | first guess: mean, p95 (ms in the disk) | real disk: mean, p95 | put right: mean, p95 | in the real disk at once |")
    print("|---|---|---|---|---|")
    for rate in RATES:
        g, h, p = guess[rate], real[rate], right[rate]
        mark = " (fitted here)" if rate in FIT_AT else ""
        print(f"| {rate}{mark} | {g['mean_ms']:.2f}, {g['p95_ms']:.2f} | {h['mean_ms']:.2f}, {h['p95_ms']:.2f} | "
              f"{p['mean_ms']:.2f}, {p['p95_ms']:.2f} | {h['in_disk_mean']:.1f} |")
    out = {"one_read_alone_ms": statistics.mean(alone) * 1e3, "base": base, "per_read_in_the_disk": per_read, "seconds_each": seconds,
           "rates": {str(k): {"first_guess": guess[k], "real": real[k], "put_right": right[k]} for k in RATES}}
    trip = statistics.mean(real[k]["through_ms"] - real[k]["mean_ms"] for k in RATES)
    print(f"\nThe trip to the device and back (a thread, a process and a pipe) added {trip:.2f} ms a read on top of "
          f"these, more at the higher rates: this way of putting hardware in suits devices that take milliseconds, "
          f"up to a couple of thousand requests a second.")
    out["trip_ms"] = trip
    print("\n" + json.dumps(out))


if __name__ == "__main__":
    main()
