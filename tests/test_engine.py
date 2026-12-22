"""ENG-1..ENG-6, ENG-9: virtual clock, determinism, pacing, stop conditions, warm-up, stepping, log."""
import time

import pytest

from proxim.engine import Engine, StopReason


def ticker(eng, out, period, n=1000):
    for _ in range(n):
        yield eng.timeout(period)
        out.append(eng.now)


def test_virtual_clock_advances_without_wall_time():
    eng = Engine(seed=1)
    out = []
    eng.process(ticker(eng, out, 1000.0, n=100))
    t0 = time.perf_counter()
    eng.run(until=50_000)
    assert time.perf_counter() - t0 < 1.0
    assert out[:3] == [1000.0, 2000.0, 3000.0]
    assert len(out) == 49  # the tick at exactly t=until is not processed, as in simpy
    assert eng.now == 50_000
    assert eng.stop_reason == StopReason.DURATION


def test_stop_on_item_count():
    eng = Engine(seed=1)

    def completer():
        while True:
            yield eng.timeout(1)
            eng.item_completed()

    eng.process(completer())
    eng.run(until=1000, items=10)
    assert eng.completed_items == 10
    assert eng.now == 10
    assert eng.stop_reason == StopReason.ITEMS


def test_stop_on_predicate():
    eng = Engine(seed=1)
    out = []
    eng.process(ticker(eng, out, 1.0))
    eng.run(until=1000, predicate=lambda e: len(out) >= 7)
    assert len(out) == 7
    assert eng.stop_reason == StopReason.PREDICATE


def test_stop_on_wall_time():
    eng = Engine(seed=1)

    def busy():
        while True:
            yield eng.timeout(1e-6)
            time.sleep(0.001)

    eng.process(busy())
    t0 = time.perf_counter()
    eng.run(until=1e9, wall_time=0.1)
    assert 0.08 < time.perf_counter() - t0 < 2.0
    assert eng.stop_reason == StopReason.WALL_TIME


def test_stop_on_max_events_bound():
    eng = Engine(seed=1, max_events=50)
    eng.process(ticker(eng, [], 1.0))
    eng.run(until=1e9)
    assert eng.stop_reason == StopReason.MAX_EVENTS
    assert eng.event_count <= 51


def test_no_more_events_stops_early():
    eng = Engine(seed=1)
    eng.process(ticker(eng, [], 1.0, n=3))
    eng.run(until=1000)
    assert eng.stop_reason == StopReason.EXHAUSTED
    assert eng.now == 1000  # clock still advances to `until` so time-weighted stats cover the full run


def test_step_and_run_until():
    eng = Engine(seed=1)
    out = []
    eng.process(ticker(eng, out, 2.0))
    eng.step()  # process initialization
    eng.step()
    eng.step()
    assert out == [2.0, 4.0]
    eng.run_until(9.0)
    assert out == [2.0, 4.0, 6.0, 8.0] and eng.now == 9.0


def test_warmup_triggers_reset_callbacks():
    eng = Engine(seed=1, warmup=10.0)
    resets = []
    eng.on_warmup_end(lambda t: resets.append(t))
    eng.process(ticker(eng, [], 1.0))
    eng.run(until=20)
    assert resets == [10.0]
    assert eng.in_warmup is False


def test_in_warmup_flag():
    eng = Engine(seed=1, warmup=5.0)
    seen = []
    def probe():
        while True:
            yield eng.timeout(2.0)
            seen.append((eng.now, eng.in_warmup))
    eng.process(probe())
    eng.run(until=8)
    assert seen == [(2.0, True), (4.0, True), (6.0, False)]


def test_event_log_records_structured_events():
    eng = Engine(seed=1, log_level="trace")
    eng.log("info", component="a", kind="start", item=1, extra="x")
    eng.process(ticker(eng, [], 1.0, n=2))
    eng.run(until=5)
    eng.log("trace", component="a", kind="end")
    rows = eng.event_log.rows()
    assert rows[0]["time"] == 0 and rows[0]["component"] == "a" and rows[0]["kind"] == "start"
    assert rows[0]["item"] == 1 and rows[0]["extra"] == "x" and rows[0]["level"] == "info"
    assert rows[-1]["time"] == 5 and rows[-1]["level"] == "trace"
    lines = eng.event_log.to_jsonl().splitlines()
    assert len(lines) == 2


def test_event_log_filters_by_level():
    eng = Engine(seed=1, log_level="info")
    eng.log("trace", component="a", kind="x")
    eng.log("info", component="a", kind="y")
    assert [r["kind"] for r in eng.event_log.rows()] == ["y"]


def test_random_streams_from_engine_are_deterministic():
    a = Engine(seed=7).rng("srv").random()
    b = Engine(seed=7).rng("srv").random()
    assert a == b


def test_pacing_mode_slows_to_wall_clock():
    eng = Engine(seed=1, realtime_factor=0.02)  # 0.02 wall seconds per sim second
    eng.process(ticker(eng, [], 1.0, n=10))
    t0 = time.perf_counter()
    eng.run(until=10)
    assert time.perf_counter() - t0 >= 0.15
    assert eng.now == 10


def test_two_engines_same_seed_produce_identical_logs():
    def build():
        eng = Engine(seed=3, log_level="trace")
        def p():
            rng = eng.rng("p")
            for i in range(20):
                yield eng.timeout(rng.exponential(1.0))
                eng.log("trace", component="p", kind="tick", i=i)
        eng.process(p())
        eng.run(until=1000)
        return eng.event_log.to_jsonl()
    assert build() == build()
