"""Fixes from the cold-drive agent round on the Poller options, block replay, billing, advise's counted metrics and
the measured ranges (round 13, 2026-12-26)."""
import pytest

from proxim.advise import AdviseError, advise
from proxim.components.basic import Poller, Sink, Source, Unbatch
from proxim.errors import ModelError
from proxim.model import Model


@pytest.mark.parametrize("kw, says", [
    ({"period": 10, "urgent_kinds": ["x"], "urgent_period": 0}, "urgent_period must be above 0"),
    ({"period": 10, "urgent_kinds": ["x"], "urgent_period": "-5 s"}, "urgent_period must be above 0"),
    ({"period": 0}, "period must be above 0"),
    ({"period": 10, "min_age": "-1 s"}, "min_age must be 0 or more"),
    ({"period": 10, "urgent_kinds": ["x"]}, "go together"),
])
def test_a_poller_setting_that_cannot_work_is_refused_when_the_model_is_built(kw, says):
    with pytest.raises(ModelError, match=says):                 # it used to run without end, or fail only at run time
        Poller("p", **kw)


def test_replay_blocks_is_refused_without_a_list_or_at_zero_length():
    with pytest.raises(ModelError, match="has no replay list"):
        Source("s", interarrival=5, replay_blocks="1 d")
    with pytest.raises(ModelError, match="replay_blocks must be above 0"):
        Source("s", replay=[{"at": 1}], replay_blocks="0 s")


def flush_model(overhead):
    m = Model("f")
    m.add(Source("ev", kind="event", replay=[{"at": 95}, {"at": 103}]))
    m.add(Source("job", kind="job", replay=[{"at": 105}]))
    m.add(Poller("p", period=100.0, overhead=overhead))
    m.add(Unbatch("u"))
    m.add(Sink("z", keep_items=True)), m.add(Sink("jobs"))
    for a, b in (("ev", "p"), ("job", "p.flush"), ("p.flushed", "u"), ("u", "z"), ("u.carrier", "jobs"), ("p", "z")):
        m.connect(a, b)
    return m


def test_a_flush_during_a_ticks_overhead_takes_what_is_waiting():
    # tick at 100 takes 10 s; events at 95 and 103; the flush at 105 takes both, and the tick finds nothing left
    r = flush_model(10.0).run(duration=400, seed=0)
    assert sorted(i["completed_at"] for i in r.components["z"]["items"]) == [105, 105]
    assert r.components["p"]["flushed"] == 2 and r.components["p"]["released"] == 0


def billed(jobs, **params):
    d = {"name": "ci", "components": [
        {"name": "pushes", "type": "Source", "params": {"kind": "push", "replay": jobs}},
        {"name": "job", "type": "Pipeline", "params": {"bill_by": "1 min", "steps": [{"name": "a", "duration": 320}], **params}},
        {"name": "runners", "type": "Server", "params": {"capacity": 1}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "pushes", "to": "job.in"}, {"from": "job.steps", "to": "runners"},
                        {"from": "runners", "to": "job.done"}, {"from": "job.out", "to": "done"}]}
    return Model.from_dict(d).run(duration=2000, seed=0).components["job"]


def test_a_job_replaced_by_a_newer_one_is_billed_for_the_time_it_ran():
    # two 320 s jobs on one branch at 0 and 100 s: the first runs 100 s (2 minutes billed), the second 320 s (6)
    j = billed([{"at": 0, "branch": "main"}, {"at": 100, "branch": "main"}], supersede_by="branch")
    assert j["jobs_superseded"] == 1 and j["billed_units"] == 8 and j["billed_time"] == pytest.approx(420)


@pytest.mark.parametrize("unit", ["0 s", "-1 min", {"dist": "uniform", "low": "1 s", "high": "60 s"}])
def test_a_billing_unit_must_be_one_length_of_time_above_zero(unit):
    with pytest.raises(ModelError, match="bill_by"):
        Model.from_dict({"name": "x", "components": [{"name": "p", "type": "Pipeline",
                                                      "params": {"bill_by": unit, "steps": [{"name": "a", "duration": 1}]}}]})


def desk(costs=None):
    return Model.from_dict({"name": "d", "components": [
        {"name": "sa", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 20}, "kind": "a"}},
        {"name": "desk", "type": "Server", "params": {"service_time": 10}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "sa", "to": "desk"}, {"from": "desk", "to": "out"}],
        "costs": costs or {"components": {"desk": {"per_hour": 10}}}})


@pytest.mark.parametrize("bad, says", [
    ({"metric": "items.a.latency.mean", "max": 15}, "constraints is a list"),
    ("items.a.latency.mean<15", "constraints is a list"),
    ([{"metric": "items.a.latency.mean", "maximum": 15}], "maximum"),
    ([{"metric": "items.a.latency.mean"}], "has neither"),
    ([{"metric": "items.a.latency.mean", "min": "30 s", "max": "5 s"}], "is above max"),
])
def test_a_constraint_that_is_not_one_says_what_one_is(bad, says):
    with pytest.raises(AdviseError, match=says):                # a mapping gave a traceback; a limit with no bound did nothing
        advise(desk(), {"desk.capacity": [1, 2]}, {"duration": 5000}, "items.a.latency.mean", constraints=bad)


def test_the_benefit_or_a_name_given_twice_is_watched_once():
    r = advise(desk(), {"desk.capacity": [1, 2]}, {"duration": 5000}, "items.a.latency.mean", replications=2,
               watch=["items.a.latency.mean", "items.a.latency.p90", "items.a.latency.p90"])
    assert r["watch"] == ["items.a.latency.p90"]


def test_validate_finds_what_a_run_would_refuse_and_what_can_never_happen():
    d = {"name": "v", "components": [
        {"name": "ev", "type": "Source", "params": {"interarrival": 5, "kind": "rush"}},
        {"name": "job", "type": "Source", "params": {"interarrival": 50, "kind": "job"}},
        {"name": "p", "type": "Poller", "params": {"period": 10, "urgent_kinds": ["rsuh"], "urgent_period": 20}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "ev", "to": "p"}, {"from": "job", "to": "p.flush"}, {"from": "p", "to": "z"}]}
    text = " | ".join(str(p) for p in Model.from_dict(d).validate())
    assert "flushed must be too" in text                        # an error, as the run would say
    assert "did you mean 'rush'" in text and "never comes before a tick" in text


def test_a_run_that_needs_an_end_because_of_replay_blocks_says_so():
    m = Model.from_dict({"name": "r", "components": [
        {"name": "src", "type": "Source", "params": {"replay": [{"at": 1}], "replay_blocks": 100}},
        {"name": "z", "type": "Sink"}], "connections": [{"from": "src", "to": "z"}]})
    with pytest.raises(ModelError, match="replay_blocks, which has no end"):
        m.run()


def test_compare_says_when_a_statistic_or_a_metric_does_not_exist():
    from proxim.importers.base import MeasurementRun
    from proxim.validation import compare_to_measurements
    run = MeasurementRun(source="t", records=[{"component": "desk", "duration": 10.0} for _ in range(10)])
    r = desk().run(duration=5000, seed=0)
    c = compare_to_measurements(r, run, {"components.desk.service.mean": ("desk", "duration", "avg"),
                                         "components.desk.service.maen": ("desk", "duration", "mean")})
    text = " | ".join(c["warnings"])
    assert "'avg' is not a statistic" in text and "mean" in text
    assert "components.desk.service.maen is not a metric of the run; nearest: components.desk.service.mean" in text


def test_csv_rows_that_cannot_be_are_refused(tmp_path):
    from proxim.importers.csv_import import import_csv
    f = tmp_path / "m.csv"
    f.write_text("component,duration\ndesk,5\ndesk,-2.5\n")
    with pytest.raises(Exception, match="cannot be negative"):
        import_csv(str(f))
    f.write_text("component,start,end\ndesk,10,4\n")
    with pytest.raises(Exception, match="before start"):
        import_csv(str(f))


def test_small_amounts_keep_their_digits_and_billed_figures_their_units():
    from proxim.analysis import metric_dimension, money
    assert money(0.024) == "0.024" and money(0.112, "USD") == "0.112 USD" and money(12.5) == "12.50" and money(0) == "0.00"
    assert metric_dimension("components.ci.billed_time") == "time"
    assert metric_dimension("cost.components.ci.billed_units") is None


def test_a_poller_without_a_period_releases_only_at_a_flush():
    # events at 5, 95 and 250 s; jobs flush at 105 and 300 s: nothing leaves at any other time
    m = Model("f")
    m.add(Source("ev", kind="event", replay=[{"at": 5}, {"at": 95}, {"at": 250}]))
    m.add(Source("job", kind="job", replay=[{"at": 105}, {"at": 300}]))
    m.add(Poller("p"))
    m.add(Unbatch("u"))
    m.add(Sink("z", keep_items=True)), m.add(Sink("jobs"))
    for a, b in (("ev", "p"), ("job", "p.flush"), ("p.flushed", "u"), ("u", "z"), ("u.carrier", "jobs"), ("p", "z")):
        m.connect(a, b)
    r = m.run(duration=400, seed=0)
    assert sorted(i["completed_at"] for i in r.components["z"]["items"]) == [105, 105, 300]
    p = r.components["p"]
    assert (p["flushed"], p["flushes"], p["released"], p["ticks"]) == (3, 2, 0, 0)

    alone = Model("g")
    alone.add(Source("ev", kind="event", interarrival=10.0)), alone.add(Poller("p")), alone.add(Sink("z"))
    alone.connect("ev", "p"), alone.connect("p", "z")
    with pytest.raises(Exception, match="give a period"):
        alone.run(duration=50)
