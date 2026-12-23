"""proxim's own test suite, test by test: what would handing out single tests to a pool of workers buy?

`examples/test_suite.yaml` models the suite by file (29 steps of one job). Handing out tests one at a time
(`pytest -n N --dist load`) is a different system: about 350 unlike tasks and a pool that takes the next
one when a worker is free. The tasks are not draws from a distribution, they are a list, so the Source
replays them: `replay_items` turns the measured run into that list, one item per test at its mean over
three serial runs (examples/data/test_suite_tests.csv, 2026-12-22).

Measured with pytest-xdist on the same machine, wall time: 4 workers 25.3 s, 8 workers 18.8 s, 16 workers
16.2 to 17.8 s. The 6 s of startup is the one calibrated number (from a two-worker run by file).

    uv run python examples/test_suite_by_test.py
"""
import csv
from pathlib import Path

from proxim.components.basic import Delay, Server, Sink, Source
from proxim.importers import MeasurementRun, replay_items
from proxim.model import Model

DATA = Path(__file__).parent / "data" / "test_suite_tests.csv"
MEASURED = {4: 25.3, 8: 18.8, 16: 17.0}          # seconds of wall time; 16 workers ranged 16.2 to 17.8
STARTUP = 6.0                                    # seconds under pytest-xdist: every worker starts and collects


def measured_run() -> MeasurementRun:
    run = MeasurementRun(source="csv")
    with open(DATA, newline="") as f:
        for row in csv.DictReader(f):
            run.add(f"{row['component']}::{row['test']}", duration=float(row["duration"]), kind="test")
    return run


def suite(tests: list[dict], workers: int) -> Model:
    m = Model("test-suite-by-test")
    m.add(Source("tests", replay=tests, kind="test", start=STARTUP))
    m.add(Server("workers", capacity=workers))          # no service_time: each test brings its own work
    m.add(Sink("done"))
    m.connect("tests", "workers")
    m.connect("workers", "done")
    return m


def main() -> None:
    tests = replay_items(measured_run(), by="component")
    total = sum(t["work"] for t in tests)
    longest = max(tests, key=lambda t: t["work"])
    print(f"{len(tests)} tests, {total:.1f} s of work; the longest is {longest['name']} at {longest['work']:.1f} s")
    print(f"{'workers':>8} {'model':>8} {'measured':>9} {'error':>7}")
    for n in (1, 2, 4, 8, 16, 32):
        r = suite(tests, n).run(items=len(tests))
        real = MEASURED.get(n)
        print(f"{n:>8} {r.end_time:>7.1f}s " + (f"{real:>8.1f}s {(r.end_time - real) / real:>+7.1%}" if real else f"{'-':>9}"))
    print(f"no pool beats startup plus the longest test: {STARTUP + longest['work']:.1f} s")


if __name__ == "__main__":
    main()
