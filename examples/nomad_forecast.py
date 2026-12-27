"""How long the NOMAD knowledge-base indexing on the home server takes from here, as measured and under changes.
Run: uv run python examples/nomad_forecast.py"""
from pathlib import Path

from proxim.model import Model

DAY = 86400
BASE = Model.load(str(Path(__file__).with_name("nomad_embedding.yaml")))
CASES = {
    "as it is (time per section grows as fitted on all six days)": {},
    "as it is, growth as fitted on the first three days": {"levels.per_section": 0.1449, "levels.knee": 850000, "levels.growth": 1.783},
    "store kept in memory or on the SSD (no growth)": {"levels.growth": 0, "levels.read_growth": 0},
    "no growth, and no 1 s pause": {"levels.growth": 0, "levels.read_growth": 0, "pace.delay": 0},
    "no growth, sections stored twice as fast": {"levels.growth": 0, "levels.read_growth": 0, "levels.per_section": 0.1485 / 2},
    # The NOMAD development session timed the real parts on a development stack (2026-12-26): 8 sections per
    # embedding call and one store call per batch took the job from about 54 to 27 ms a section. Whether the
    # store's slowdown shrinks with it is not known, so both ends are run.
    "batched (twice as fast), the store's slowdown halved with it": {"levels.per_section": 0.1485 / 2},
    "batched (twice as fast), the store's slowdown as it is": {"levels.per_section": 0.1485 / 2, "levels.growth": 0.879 * 2},
}
MARKS = [6, 30, 90, 180, 365]


def main(only: str | None = None):
    for name, over in CASES.items():
        if only and only not in name:
            continue
        m = BASE.with_overrides(over)
        r = m.run(duration=3 * 365 * DAY, max_events=200_000_000)
        ended = {i["attrs"]["file"]: i["completed_at"] / DAY for i in r.components["indexed"]["items"]}
        wiki = ended.get("wikipedia")
        print(f"\n{name}")
        print("  everything but Wikipedia done after", f"{max(v for k, v in ended.items() if k != 'wikipedia'):.0f} days" if len(ended) >= 8 else "more than 3 years")
        print("  Wikipedia done after", f"{wiki:.0f} days" if wiki else "more than 3 years")
        for d in MARKS:
            s = m.run(duration=d * DAY, max_events=200_000_000)
            done = s.components["embed"]["out_count"]
            print(f"    day {d:3d}: {s.levels['stored']['final'] / 1e6:6.2f}M sections stored, {done} batches")


if __name__ == "__main__":
    import sys
    main(sys.argv[1] if len(sys.argv) > 1 else None)
