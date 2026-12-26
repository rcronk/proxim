"""CMP-7 (Poller): periodic polling release, batch mode, tick overhead and availability."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server, Poller, Unbatch
from proxim.components.routing import Merge


def chain(*comps, keep=True):
    m = Model("poll")
    names = []
    for c in comps:
        m.add(c)
        names.append(c.name)
    m.add(Sink("z", keep_items=keep))
    names.append("z")
    for a, b in zip(names, names[1:]):
        m.connect(a, b)
    return m


def completions(r):
    return sorted(i["completed_at"] for i in r.components["z"]["items"])


def test_poller_releases_everything_at_the_next_tick():
    # items at t = 1..6, period 5 -> released at 5 (t=1..4 and 5?) and 10
    m = chain(Source("a", interarrival=1.0, count=6, kind="x"), Poller("p", period=5.0))
    r = m.run(duration=20, seed=0)
    # Items created at 1,2,3,4 wait for tick 5; items at 5 and 6 go at tick 10.
    assert completions(r) == [5, 5, 5, 5, 10, 10]
    p = r.components["p"]
    assert p["type"] == "Poller" and p["ticks"] == 4 and p["ticks_with_items"] == 2
    assert r.items["x"]["latency"]["mean"] == pytest.approx((4 + 3 + 2 + 1 + 5 + 4) / 6)


def test_poller_offset_and_overhead_shift_release():
    m = chain(Source("a", interarrival=1.0, count=2, kind="x"), Poller("p", period=5.0, offset=2.0, overhead=0.5))
    r = m.run(duration=20, seed=0)
    # ticks at 2, 7, 12 ...; items at 1 -> 2 + 0.5, at 2 -> arrives at tick time, released next tick 7 + 0.5
    assert completions(r) == pytest.approx([2.5, 7.5])


def test_poller_batch_mode_emits_one_batch_per_busy_tick():
    m = chain(Source("a", interarrival=1.0, count=7, kind="x"), Poller("p", period=5.0, mode="batch", kind="run"),
              Server("s", service_time=1.0), Unbatch("u"))
    r = m.run(duration=30, seed=0)
    assert r.items["x"]["completed"] == 7
    assert r.components["p"]["batches"] == 2
    assert r.components["s"]["in_count"] == 2
    assert completions(r) == [6, 6, 6, 6, 11, 11, 11]


def test_poller_skips_ticks_while_down():
    # up for 10, down for 10: ticks at 15 are skipped, items wait for the tick at 20
    m = chain(Source("a", interarrival=1.0, start=11.0, count=1, kind="x"),
              Poller("p", period=5.0, uptime=10.0, downtime=10.0))
    r = m.run(duration=40, seed=0)
    assert completions(r) == [20]
    p = r.components["p"]
    assert p["availability"] == pytest.approx(0.5, abs=0.05)
    assert p["ticks_skipped_down"] >= 1


def test_poller_from_yaml_and_validation():
    m = Model.from_yaml("""
name: y
components:
  - {name: a, type: Source, params: {interarrival: 30 s, kind: ev}}
  - {name: p, type: Poller, params: {period: 5 min, overhead: 3 s, mode: batch}}
  - {name: u, type: Unbatch}
  - {name: z, type: Sink}
connections: [{from: a, to: p}, {from: p, to: u}, {from: u, to: z}]
""")
    assert m.validate() == []
    r = m.run(duration="1 h", seed=1)
    assert r.items["ev"]["completed"] > 100
    assert r.items["ev"]["latency"]["mean"] == pytest.approx(150 + 3, rel=0.1)
    assert "period" in {p["param"] for p in m.parameters() if p["component"] == "p"}


def urgent_model(**kw):
    # events at 1 and 2 wait for the slow tick; a request at 4.5 is seen by the check at 6, which takes the events too
    m = Model("u")
    m.add(Source("ev", interarrival=1.0, count=2, kind="event"))
    m.add(Source("tap", interarrival=1.0, start=3.5, count=1, kind="request"))
    m.add(Merge("both", inputs=["a", "b"]))
    m.add(Poller("p", period=10.0, **kw))
    m.add(Sink("z", keep_items=True))
    m.connect("ev", "both.a"), m.connect("tap", "both.b"), m.connect("both", "p"), m.connect("p", "z")
    return m


def test_poller_fast_check_for_urgent_kinds_releases_everything_waiting():
    r = urgent_model(urgent_kinds=["request"], urgent_period=2.0).run(duration=30, seed=0)
    assert completions(r) == [6, 6, 6]
    p = r.components["p"]
    assert p["urgent_ticks_with_items"] == 1 and p["ticks_with_items"] == 0
    # without the check everything waits for the slow tick
    assert completions(urgent_model().run(duration=30, seed=0)) == [10, 10, 10]


def test_poller_fast_check_leaves_other_kinds_for_the_slow_tick():
    r = urgent_model(urgent_kinds=["nothing-of-this-kind"], urgent_period=2.0).run(duration=30, seed=0)
    assert completions(r) == [10, 10, 10]
    assert r.components["p"]["urgent_ticks"] >= 10 and r.components["p"]["urgent_ticks_with_items"] == 0


def test_poller_fast_check_needs_both_its_parameters():
    from proxim.errors import ModelError
    for kw in ({"urgent_kinds": ["request"]}, {"urgent_period": 2.0}):
        with pytest.raises(ModelError, match="urgent_kinds and urgent_period"):
            urgent_model(**kw).run(duration=5, seed=0)


def test_poller_min_age_holds_a_tick_until_the_oldest_item_is_old_enough():
    # items at 1 and 2, ticks every 5: the oldest is 4 old at 5 and 9 old at 10, so with min_age 6 both leave at 10
    m = chain(Source("a", interarrival=1.0, count=2, kind="x"), Poller("p", period=5.0, min_age=6.0))
    assert completions(m.run(duration=30, seed=0)) == [10, 10]
    # an urgent kind does not wait for the age: the request at 4.5 goes at the tick at 10 with the events
    r = urgent_model(min_age=100.0, urgent_kinds=["request"], urgent_period=10.0).run(duration=30, seed=0)
    assert completions(r) == [10, 10, 10]


def test_a_flush_takes_what_is_waiting_along_and_unbatch_sends_the_carrier_its_own_way():
    # events at 1 and 2 wait for the tick at 10; a scheduled job at 3 takes them along, works for 2, and they leave at 5
    m = Model("f")
    m.add(Source("ev", interarrival=1.0, count=2, kind="event"))
    m.add(Source("job", interarrival=3.0, count=1, kind="job"))
    m.add(Poller("p", period=10.0))
    m.add(Server("work", service_time=2.0))
    m.add(Unbatch("u"))
    m.add(Sink("z", keep_items=True)), m.add(Sink("jobs", keep_items=True))
    for a, b in (("ev", "p"), ("job", "p.flush"), ("p.flushed", "work"), ("work", "u"), ("u", "z"), ("u.carrier", "jobs"),
                 ("p", "z")):
        m.connect(a, b)
    assert m.validate() == []
    r = m.run(duration=30, seed=0)
    assert completions(r) == [5, 5]
    assert [i["completed_at"] for i in r.components["jobs"]["items"]] == [5]
    p = r.components["p"]
    assert p["flushes"] == 1 and p["flushed"] == 2 and p["ticks_with_items"] == 0
    assert r.items["event"]["completed"] == 2 and r.items["job"]["completed"] == 1


def test_flush_without_flushed_is_an_error():
    from proxim.errors import ModelError
    m = Model("f")
    m.add(Source("ev", interarrival=1.0, count=2, kind="event")), m.add(Source("job", interarrival=3.0, count=1, kind="job"))
    m.add(Poller("p", period=10.0)), m.add(Sink("z"))
    m.connect("ev", "p"), m.connect("job", "p.flush"), m.connect("p", "z")
    with pytest.raises(ModelError, match="flushed must be too"):
        m.run(duration=5, seed=0)


def test_take_late_lets_items_that_arrive_during_the_overhead_go_with_the_tick():
    # ticks at 0, 5, 10 with 1.5 of overhead; items at 4 and 6: the tick at 5 is busy until 6.5 and the item at 6 goes with it
    def model(**kw):
        return chain(Source("a", interarrival=2.0, start=2.0, count=2, kind="x"), Poller("p", period=5.0, overhead=1.5, **kw))
    assert completions(model(take_late=True).run(duration=30, seed=0)) == [6.5, 6.5]
    assert completions(model().run(duration=30, seed=0)) == [6.5, 11.5]


def test_replay_blocks_plays_measured_blocks_at_random_without_end():
    # two measured blocks of 10: one with items at 1 and 2, one with a single item at 15 (5 into its block)
    m = Model("b")
    m.add(Source("a", kind="x", replay=[{"at": 1}, {"at": 2}, {"at": 15}], replay_blocks=10.0))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "z")
    r = m.run(duration=1000, seed=3)
    times = completions(r)
    by_period = {}
    for t in times:
        by_period.setdefault(int(t // 10), []).append(round(t % 10, 6))
    assert set(map(tuple, by_period.values())) == {(1.0, 2.0), (5.0,)}          # each period is one whole measured block
    assert len(by_period) == 100 and 30 < sum(1 for v in by_period.values() if len(v) == 2) < 70
    assert m.run(duration=1000, seed=3).items["x"]["completed"] == len(times)   # the same seed, the same draw
