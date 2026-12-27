#!/usr/bin/env python3
"""Hardware in the loop on another machine: a disk reached over ssh takes the place of the modelled one.

The same three versions as disk_in_the_loop.py (first guess, the real disk, the first guess put right), with
the model here and only the disk part there: each of the slots is one `ssh HOST python3 -c <real_disk.py>`
that answers a JSON line for each read, timed on that machine, so the network is not in the disk's figures.
Nothing is written there: the reads are 4 KiB direct reads at random places in FILE, a file already on the
disk to be measured (a few hundred MB that the filesystem does not store compressed).

    uv run python examples/remote_disk_in_the_loop.py HOST FILE [seconds at each rate, default 40] [rates, default 2,5,10,20]
"""
import json
import shlex
import statistics
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import disk_in_the_loop as ex                                                   # noqa: E402

SLOTS = 8                      # ssh lets about ten sessions start at once
READ = 4096


def remote(host: str, file: str) -> list[str]:
    script = (Path(__file__).parent / "real_disk.py").read_text()
    return ["ssh", "-o", "BatchMode=yes", host, f"PROXIM_DISK_FILE={shlex.quote(file)} python3 -c {shlex.quote(script)}"]


def alone(command: list[str], n: int) -> list[float]:
    asked = "".join(json.dumps({"item": {"kind": "read", "size": READ}}) + "\n" for _ in range(n))
    out = subprocess.run(command, input=asked, capture_output=True, text=True, check=True).stdout
    return [json.loads(line)["duration"] for line in out.splitlines()]


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    host, file = sys.argv[1], sys.argv[2]
    seconds = float(sys.argv[3]) if len(sys.argv) > 3 else 40.0
    rates = [float(x) for x in sys.argv[4].split(",")] if len(sys.argv) > 4 else [2, 5, 10, 20]
    fit_at = (rates[1], rates[-1])
    command = remote(host, file)
    one = alone(command, 300)
    print(f"one read alone: mean {statistics.mean(one) * 1e3:.1f} ms, median {statistics.median(one) * 1e3:.1f} ms")
    real = {}
    for rate in rates:
        m = ex.store(rate, {"type": "ExternalCall", "params": {"command": command, "concurrency": SLOTS, "overlap": True,
                                                               "timeout": 60}}, READ)
        real[rate] = ex.figures(m.run(duration=seconds, seed=1, realtime_factor=1.0))
        print(f"  real disk at {rate:g} a second: {real[rate]['mean_ms']:.0f} ms", flush=True)
    guess = {r: ex.figures(ex.store(r, ex.first_guess(one, SLOTS), READ).run(duration=2000, seed=1)) for r in rates}

    def miss(pair):
        return sum(abs(ex.figures(ex.store(r, ex.put_right(one, *pair, SLOTS), READ).run(duration=1000, seed=1))["mean_ms"]
                       / real[r]["mean_ms"] - 1) for r in fit_at)
    grid = [(0.5 + 0.1 * i, 0.05 * j) for i in range(11) for j in range(9)]
    base, per_read = min(grid, key=miss)
    right = {r: ex.figures(ex.store(r, ex.put_right(one, base, per_read, SLOTS), READ).run(duration=2000, seed=1)) for r in rates}
    print(f"put right: a read takes {base:.1f} + {per_read:.2f} for each read in the disk, times what it takes alone "
          f"(fitted at {fit_at[0]:g} and {fit_at[1]:g} a second)\n")
    print("| reads a second | first guess: mean, p95 (ms) | real disk: mean, p95 | put right: mean, p95 | served a second | trip (ms) |")
    print("|---|---|---|---|---|---|")
    for r in rates:
        g, h, p = guess[r], real[r], right[r]
        print(f"| {r:g}{' (fitted here)' if r in fit_at else ''} | {g['mean_ms']:.0f}, {g['p95_ms']:.0f} | {h['mean_ms']:.0f}, "
              f"{h['p95_ms']:.0f} | {p['mean_ms']:.0f}, {p['p95_ms']:.0f} | {h['per_s']:.1f} | {h['through_ms'] - h['mean_ms']:.0f} |")
    print("\n" + json.dumps({"one_read_alone_ms": statistics.mean(one) * 1e3, "base": base, "per_read_in_the_disk": per_read,
                             "seconds_each": seconds, "slots": SLOTS,
                             "rates": {f"{k:g}": {"first_guess": guess[k], "real": real[k], "put_right": right[k]} for k in rates}}))


if __name__ == "__main__":
    main()
