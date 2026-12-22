"""Time-of-day arrival profiles and calendar schedules (CMP-7 Source), service failures (CMP-7 Server),
and measured profiles proposed from arrival instants (IMP-5)."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server, Delay
from proxim.components.routing import Merge


def test_source_hourly_profile_shapes_arrivals_and_keeps_the_mean_rate():
    # all arrivals in hours 12..17, none at night; mean rate unchanged (1 per 60 s)
    profile = [0] * 12 + [1] * 6 + [0] * 6
    m = Model("profile")
    m.add(Source("a", interarrival={"dist": "exponential", "mean": 60.0}, kind="x", profile=profile))
    m.add(Sink("z", keep_items=True, max_items=100000))
    m.connect("a", "z")
    r = m.run(duration=14 * 86400, seed=1)
    n = r.items["x"]["completed"]
    assert n == pytest.approx(14 * 1440, rel=0.05)
    hours = [int((i["created"] % 86400) // 3600) for i in r.components["z"]["items"]]
    assert set(hours) <= set(range(12, 18))
    assert min(hours) == 12 and max(hours) == 17


def test_source_profile_must_have_24_nonnegative_weights():
    from proxim.errors import ModelError
    with pytest.raises(ModelError):
        Source("a", interarrival=1.0, profile=[1, 2, 3])
    with pytest.raises(ModelError):
        Source("a", interarrival=1.0, profile=[-1] + [1] * 23)


def test_source_daily_schedule_emits_at_clock_times():
    m = Model("sched")
    m.add(Source("a", schedule=["07:07", "17:07"], kind="briefing"))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "z")
    r = m.run(duration=3 * 86400, seed=1)
    times = sorted(i["created"] for i in r.components["z"]["items"])
    assert times == pytest.approx([427 * 60, 1027 * 60, 86400 + 427 * 60, 86400 + 1027 * 60,
                                   2 * 86400 + 427 * 60, 2 * 86400 + 1027 * 60])


def test_server_failure_routes_to_failed_port_after_spending_the_work():
    m = Model("fail")
    m.add(Source("a", interarrival=1.0, kind="x", count=1000))
    m.add(Server("s", capacity=4, service_time=1.0, failure=0.1))
    m.add(Sink("ok")); m.add(Sink("bad", keep_items=True))
    m.connect("a", "s"); m.connect("s.out", "ok"); m.connect("s.failed", "bad")
    r = m.run(duration=2000, seed=1)
    assert r.components["ok"]["completed"] + r.components["bad"]["completed"] == 1000
    assert r.components["bad"]["completed"] == pytest.approx(100, abs=30)
    assert r.components["s"]["failed"] == r.components["bad"]["completed"]
    assert r.components["bad"]["items"][0]["meta"]["service_time"] == pytest.approx(1.0)
    # an unconnected `failed` port means failures leave through `out` (no silent loss)
    m2 = Model("fail2")
    m2.add(Source("a", interarrival=1.0, kind="x", count=50))
    m2.add(Server("s", service_time=0.1, failure=0.5)); m2.add(Sink("z"))
    m2.connect("a", "s"); m2.connect("s", "z")
    r2 = m2.run(duration=200, seed=1)
    assert r2.components["z"]["completed"] == 50


def test_server_failure_can_be_an_expression_and_a_retry_loop_terminates():
    m = Model("retry")
    m.add(Source("a", interarrival=2.0, kind="x", count=200))
    m.add(Merge("in", inputs=["new", "retry"]))
    m.add(Server("s", service_time=0.5, failure={"expr": "0.0 if 'tries' in item.attrs and item.attrs['tries'] >= 2 else 0.3"}))
    m.add(Delay("backoff", delay=1.0))
    m.add(Sink("z"))
    m.connect("a", "in.new"); m.connect("in", "s"); m.connect("s.out", "z"); m.connect("s.failed", "backoff")
    m.connect("backoff", "in.retry")
    r = m.run(duration=5000, seed=1)
    assert r.components["z"]["completed"] == 200
    assert r.components["s"]["failed"] > 30


def test_propose_arrival_profile_from_instants(tmp_path):
    from proxim.importers.csv_import import import_csv
    from proxim.importers.propose import propose_specs
    import csv
    # arrivals only between 12:00 and 13:00 UTC, one a minute, over 3 days
    rows = []
    t0 = 1_700_000_000 - (1_700_000_000 % 86400)  # a UTC midnight
    prev = None
    for day in range(3):
        for k in range(60):
            t = t0 + day * 86400 + 12 * 3600 + k * 60
            if prev is not None:
                rows.append(("events", "arrival", prev, t))
            prev = t
    p = tmp_path / "a.csv"
    with open(p, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["component", "kind", "start", "end"]); w.writerows(rows)
    run = import_csv(p)
    specs, _ = propose_specs(run, prefix="t")
    s = next(s for s in specs if s.name == "t/events")
    assert s.type == "Source" and len(s.params["profile"]) == 24
    assert s.params["profile"][12] > 0 and sum(s.params["profile"]) == pytest.approx(s.params["profile"][12])
    # with a timezone offset the busy hour moves
    specs2, _ = propose_specs(run, prefix="t", tz_offset_hours=-5)
    s2 = next(s for s in specs2 if s.name == "t/events")
    assert s2.params["profile"][7] > 0 and s2.params["profile"][12] == 0
    # a Source built from the spec honours the profile
    comp = s2.instantiate("a", kind="e")
    assert comp.values["profile"][7] > 0
