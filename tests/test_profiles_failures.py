"""Time-of-day arrival profiles and calendar schedules (CMP-7 Source), service failures (CMP-7 Server),
and measured profiles proposed from arrival instants (IMP-5)."""
import numpy as np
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


def test_pipeline_step_failure_fails_the_job_and_skips_the_rest():
    from proxim.components.pipeline import Pipeline
    m = Model("ci-fail")
    m.add(Source("a", interarrival=10.0, kind="job", count=200))
    m.add(Pipeline("p", steps=[{"name": "build", "duration": 1.0},
                               {"name": "test", "duration": 1.0, "deps": ["build"], "failure": 0.25},
                               {"name": "deploy", "duration": 1.0, "deps": ["test"]}]))
    m.add(Server("pool", capacity=8))
    m.add(Sink("green")); m.add(Sink("red", keep_items=True))
    m.connect("a", "p.in"); m.connect("p.steps", "pool"); m.connect("pool", "p.done")
    m.connect("p.out", "green"); m.connect("p.failed", "red")
    r = m.run(duration=5000, seed=1)
    g, b = r.components["green"]["completed"], r.components["red"]["completed"]
    assert g + b == 200 and b == pytest.approx(50, abs=20)
    failed = r.components["red"]["items"][0]
    assert failed["attrs"]["failed_step"] == "test"
    assert "deploy" not in failed["meta"]["steps"]          # never dispatched
    assert r.components["p"]["jobs_failed"] == b
    assert r.components["p"]["steps"]["deploy"]["duration"]["count"] == g
    # unconnected failed port: failed jobs leave by `out`, marked
    m2 = Model("ci-fail2")
    m2.add(Source("a", interarrival=10.0, kind="job", count=20))
    m2.add(Pipeline("p", steps=[{"name": "t", "duration": 1.0, "failure": 1.0}]))
    m2.add(Server("pool", capacity=8)); m2.add(Sink("z", keep_items=True))
    m2.connect("a", "p.in"); m2.connect("p.steps", "pool"); m2.connect("pool", "p.done"); m2.connect("p.out", "z")
    r2 = m2.run(duration=1000, seed=1)
    assert r2.components["z"]["completed"] == 20 and all(i["attrs"].get("failed_step") == "t" for i in r2.components["z"]["items"])


def test_propose_records_step_failure_rates_from_conclusions():
    from proxim.importers.ci import import_github_actions
    from proxim.importers.propose import propose_specs
    jobs = []
    for i in range(10):
        t0 = f"2026-12-01T{10 + i:02d}:00:00Z"
        conc = "failure" if i < 3 else "success"
        jobs.append({"name": "build", "status": "completed", "conclusion": conc, "run_id": 300 + i,
                     "created_at": t0, "started_at": t0, "completed_at": f"2026-12-01T{10 + i:02d}:01:00Z",
                     "steps": [{"name": "Checkout", "conclusion": "success", "started_at": t0, "completed_at": f"2026-12-01T{10 + i:02d}:00:05Z"},
                               {"name": "Test", "conclusion": conc, "started_at": t0, "completed_at": f"2026-12-01T{10 + i:02d}:00:40Z"}]})
    run = import_github_actions(jobs)
    specs, _ = propose_specs(run, prefix="r")
    by = {s.name: s for s in specs}
    assert by["r/build/test"].params["failure"] == pytest.approx(0.3)
    assert "failure" not in by["r/build/checkout"].params
    assert by["r/build"].params["failure"] == pytest.approx(0.3)   # job-level rate too


def test_server_load_factor_inflates_service_time_with_items_in_system():
    # closed loop of 8 requests on a 2-channel server: in_system is always 8, so every service is 1 + 0.1*(8-2)
    m = Model("load")
    m.add(Source("a", interarrival=0.0, kind="io", count=8, first_at_start=True))
    m.add(Merge("loop", inputs=["new", "back"]))
    m.add(Server("s", capacity=2, service_time=1.0, load_factor={"expr": "1 + 0.1 * max(0, state.in_system - 2)"}))
    m.connect("a", "loop.new"); m.connect("loop", "s"); m.connect("s", "loop.back")
    r = m.run(duration=200, warmup=20, seed=1)
    assert r.components["s"]["service"]["mean"] == pytest.approx(1.6, rel=0.02)
    # state is visible to service_time expressions too, and defaults to 1.0 when load_factor is absent
    m2 = Model("plain")
    m2.add(Source("a", interarrival=1.0, kind="x", count=10)); m2.add(Server("s", service_time=0.5)); m2.add(Sink("z"))
    m2.connect("a", "s"); m2.connect("s", "z")
    assert m2.run(duration=100, seed=1).components["s"]["service"]["mean"] == pytest.approx(0.5)


def test_source_burst_emits_several_items_per_arrival():
    """`burst` is the number of items per arrival (a count or a distribution); they share an instant."""
    m = Model.from_dict({"name": "b", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": "60 s", "burst": 3, "kind": "ev", "count": 9}},
        {"name": "z", "type": "Sink", "params": {"keep_items": True}}],
        "connections": [{"from": "src", "to": "z"}]})
    r = m.run(duration="1 h", seed=1)
    items = r.components["z"]["items"]
    assert len(items) == 9
    instants = sorted({round(i["created"], 6) for i in items})
    assert len(instants) == 3 and all(instants[k + 1] - instants[k] == pytest.approx(60) for k in range(2))
    m2 = Model.from_dict({"name": "b2", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": "60 s"},
                                                      "burst": {"dist": "empirical", "samples": [1, 1, 2, 4]}, "kind": "ev"}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "src", "to": "z"}]})
    r2 = m2.run(duration="20 d", seed=2)
    arrivals = r2.components["src"]["arrivals"]
    assert r2.components["src"]["generated"] / arrivals == pytest.approx(2.0, rel=0.1)
    assert r2.items["ev"]["completed"] == r2.components["src"]["generated"]


def test_propose_burst_from_clustered_instants(tmp_path):
    """With a burst window, near-simultaneous arrivals become one arrival with `burst` items,
    and the interarrival is fitted on the gaps between clusters."""
    from proxim.importers.csv_import import import_csv
    from proxim.importers.propose import propose_specs
    import csv
    rows = []
    t0 = 1_700_000_000
    prev = None
    rng = np.random.default_rng(0)
    for k in range(400):
        base = t0 + k * 600.0 + float(rng.uniform(0, 60))     # one sync every ~10 min
        for j in range(1 + (k % 3)):                           # 1, 2 or 3 events per sync, seconds apart
            t = base + j * 3.0
            if prev is not None:
                rows.append(("events", "arrival", prev, t))
            prev = t
    p = tmp_path / "a.csv"
    with open(p, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["component", "kind", "start", "end"]); w.writerows(rows)
    run = import_csv(p)
    plain, _ = propose_specs(run, prefix="t")
    burst, fits = propose_specs(run, prefix="t", burst_window=60.0)
    s_plain = next(s for s in plain if s.name == "t/events")
    s = next(s for s in burst if s.name == "t/events")
    assert "burst" not in s_plain.params
    assert s.params["burst"]["dist"] == "empirical" and sorted(set(s.params["burst"]["samples"])) == [1, 2, 3]
    assert "burst" in (s.provenance.notes or "")
    # the plain fit sees 800 gaps, two thirds of them a few seconds; the burst fit sees ~400 ten-minute gaps
    from proxim.distributions import from_spec
    assert from_spec(s.params["interarrival"], "time").mean() == pytest.approx(600, rel=0.1)
    assert from_spec(s_plain.params["interarrival"], "time").mean() < 400
