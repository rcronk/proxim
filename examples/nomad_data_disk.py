#!/usr/bin/env python3
"""The server's data disk shared by indexing and the vector store's own reading, from a day of readings.

One spinning disk holds both the files being indexed and the vector store. A day of once-a-minute readings
of its counters (examples/data/nomad_data_disk.json, rates only) shows it about 95% busy all day, in two
states: the store reading little (about 50 reads a second) while indexing runs at about 6 sections a second,
and spells of the store reading about 250 a second while indexing drops to about 1.

The model: two indexing jobs go round a loop of `embed` (off the disk) and `disk`; the disk is a
ProcessorSharingServer that also serves `readers` background readers of the store during a spell. The disk
time of one section comes from the light minutes' counters; the embedding time and the number of readers
are fitted to the first half of the day and checked on the second.

    uv run python examples/nomad_data_disk.py
"""
import json
from pathlib import Path

from proxim.model import Model

RECORDED = Path(__file__).parent / "data" / "nomad_data_disk.json"
SECTIONS = 160                     # sections in one batch, the mean in the log
JOBS = 2                           # indexing jobs at once


def disk(embed: float, disk_s: float, readers: int = 0) -> Model:
    """`embed` and `disk_s`: seconds off and on the disk for one section."""
    return Model.from_dict({"name": "data-disk", "components": [
        {"name": "jobs", "type": "Source", "params": {"interarrival": 0, "count": JOBS, "kind": "batch"}},
        {"name": "store", "type": "Source", "params": {"interarrival": 0, "count": readers, "kind": "store"}},
        {"name": "next", "type": "Merge", "params": {"inputs": ["new", "again", "store"]}},
        {"name": "disk", "type": "ProcessorSharingServer", "params": {
            "rate": 1, "work": {"expr": f"{SECTIONS * disk_s} if item.kind == 'batch' else 1e12"}}},
        {"name": "embed", "type": "Delay", "params": {"delay": SECTIONS * embed}},
        {"name": "whose", "type": "FanOut", "params": {"outputs": ["batch", "store"], "policy": "rules", "default": "batch",
                                                    "rules": [{"when": "item.kind == 'store'", "to": "store"}]}},
        {"name": "never", "type": "Sink"}],
        "connections": [{"from": "jobs", "to": "next.new"}, {"from": "store", "to": "next.store"}, {"from": "next", "to": "disk"},
                        {"from": "disk", "to": "whose"}, {"from": "whose.batch", "to": "embed"}, {"from": "embed", "to": "next.again"},
                        {"from": "whose.store", "to": "never"}]})


def rate(embed: float, disk_s: float, readers: int = 0, hours: float = 6) -> float:
    """Sections indexed a second."""
    r = disk(embed, disk_s, readers).run(duration=hours * 3600, seed=1)
    return r.components["embed"]["out_count"] * SECTIONS / r.end_time


def day(embed: float, disk_s: float, share: float, runs: list, minutes: int) -> float:
    """Sections a second over the first `minutes` of the day in one run: in a spell indexing has `share` of the disk."""
    m = disk(embed, disk_s).to_dict()
    part = next(c for c in m["components"] if c["name"] == "disk")
    del part["params"]["rate"]
    part["params"]["rates"] = [{"for": n * 60, "rate": share if heavy else 1} for heavy, n in runs]
    r = Model.from_dict(m).run(duration=minutes * 60, seed=1)
    return r.components["embed"]["out_count"] * SECTIONS / r.end_time


def fit(first: dict) -> tuple[float, float, int]:
    """Disk seconds a section from the light minutes' counters, then embedding time and readers from the two rates."""
    light, heavy = first["light"], first["heavy"]
    disk_s = (light["store_reads_per_s"] * first["ms_per_read"] + light["store_writes_per_s"] * first["ms_per_write"]) / 1e3 / light["sections_per_s"]
    embed = min((e / 1000 for e in range(0, 301, 10)), key=lambda e: abs(rate(e, disk_s) - light["sections_per_s"]))
    readers = min(range(1, 25), key=lambda k: abs(rate(embed, disk_s, k) - heavy["sections_per_s"]))
    return embed, disk_s, readers


def main() -> None:
    seen = json.loads(RECORDED.read_text())
    first, second = seen["halves"]
    embed, disk_s, readers = fit(first)
    light, heavy = rate(embed, disk_s), rate(embed, disk_s, readers)
    print(f"fitted on the first half: {disk_s * 1e3:.0f} ms of disk and {embed * 1e3:.0f} ms of embedding a section, {readers} readers in a spell\n")
    print("| half | minutes | real sections a second | model | off by |\n|---|---|---|---|---|")
    for name, half in (("first", first), ("second", second)):
        for state, model in (("light", light), ("heavy", heavy)):
            print(f"| {name} | {state}, {half[state]['minutes']} | {half[state]['sections_per_s']:.2f} | {model:.2f} | {model / half[state]['sections_per_s'] - 1:+.0%} |")
        share = half["heavy"]["minutes"] / (half["heavy"]["minutes"] + half["light"]["minutes"])
        both = share * heavy + (1 - share) * light
        real = (half["heavy"]["minutes"] * half["heavy"]["sections_per_s"] + half["light"]["minutes"] * half["light"]["sections_per_s"]) / (half["heavy"]["minutes"] + half["light"]["minutes"])
        print(f"| {name} | both, {share:.0%} heavy | {real:.2f} | {both:.2f} | {both / real - 1:+.0%} |")
    print(f"\nthe whole day indexed {seen['day_sections_per_s']:.2f} sections a second")
    print(f"with the store's reading off this disk (no spells): {light:.2f} a second, {light / seen['day_sections_per_s']:.1f} times the day's rate")
    runs, total = seen["spells"]["runs"], sum(n for _, n in seen["spells"]["runs"])
    half = total // 2
    share = min((x / 100 for x in range(4, 41, 2)), key=lambda x: abs(day(embed, disk_s, x, runs, half) - seen["half_day_sections_per_s"][0]))
    one, both = day(embed, disk_s, share, runs, half), day(embed, disk_s, share, runs, total)
    two = (both * total - one * half) / (total - half)
    print(f"\nthe day as one run, the disk's capacity for indexing dropping to {share:.0%} in each recorded spell (fitted to the first half):")
    for name, real, model in (("first half", seen["half_day_sections_per_s"][0], one), ("second half, held out", seen["half_day_sections_per_s"][1], two)):
        print(f"  {name}: real {real:.2f}, model {model:.2f} ({model / real - 1:+.0%})")
    print("how much faster a quicker disk for indexing's own writes would be is not in these readings: the same light rate is fitted\n"
          "as well by a slow embedder and writes that do not wait, and the log's early rate, with a small store, was 6.7 a second")

if __name__ == "__main__":
    main()
