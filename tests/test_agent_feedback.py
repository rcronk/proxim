"""Gaps found by an agent driving the tool end to end (2026-12-22): breakdown without keep_items,
wait records from csv, Delay specs for waits, availability after warm-up, per-parameter random
streams, unsetting a parameter in a scenario, batch age, paired differences, compare/calibrate CLI."""
import json
import textwrap

import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server, Delay, Poller, Unbatch
from proxim.analysis import latency_breakdown, report


def simple(**sink_kw):
    m = Model("s")
    m.add(Source("a", interarrival=1.0, kind="x", count=50))
    m.add(Delay("d", delay=2.0)); m.add(Server("s", service_time=0.5)); m.add(Sink("z", **sink_kw))
    m.connect("a", "d"); m.connect("d", "s"); m.connect("s", "z")
    return m


def test_latency_breakdown_is_available_without_keeping_items():
    r = simple().run(duration=500, seed=1)
    lb = latency_breakdown(r)
    rows = {s["stage"]: s for s in lb["x"]["stages"]}
    assert rows["d"]["mean_in"] == pytest.approx(2.0) and rows["s"]["mean_in"] == pytest.approx(0.5)
    assert lb["x"]["items"] == 50
    assert "Latency breakdown" in report(r)
    assert "items" not in r.components["z"]      # nothing kept


def test_csv_kind_wait_rows_become_waits_and_propose_makes_a_delay_spec(tmp_path):
    from proxim.importers.csv_import import import_csv
    from proxim.importers.propose import propose_specs
    p = tmp_path / "w.csv"
    p.write_text("component,kind,duration\npickup,wait,10\npickup,wait,30\nrun,service,5\nrun,service,7\n")
    run = import_csv(p)
    assert run.waits("pickup") == [10.0, 30.0] and run.durations("pickup") == []
    assert run.durations("run") == [5.0, 7.0]
    specs, _ = propose_specs(run, prefix="t")
    by = {s.name: s for s in specs}
    assert by["t/pickup"].type == "Delay" and 10.0 <= by["t/pickup"].instantiate("w").sample("delay") <= 30.0
    assert by["t/run"].type == "Server"


def test_poller_availability_is_a_fraction_after_warmup():
    m = Model("avail")
    m.add(Source("a", interarrival=1.0, kind="x")); m.add(Poller("p", period=5.0, uptime=100.0, downtime=100.0)); m.add(Sink("z"))
    m.connect("a", "p"); m.connect("p", "z")
    r = m.run(duration=1000, warmup=50, seed=1)
    assert 0.4 <= r.components["p"]["availability"] <= 0.6


def test_changing_one_parameter_keeps_the_other_parameters_random_draws():
    # service draws must be identical between the two models (common random numbers per parameter)
    def build(fail):
        m = Model("crn")
        m.add(Source("a", interarrival=1.0, kind="x", count=200))
        m.add(Server("s", capacity=100, service_time={"dist": "exponential", "mean": 1.0}, failure=fail))
        m.add(Sink("z", keep_items=True)); m.add(Sink("bad"))
        m.connect("a", "s"); m.connect("s.out", "z"); m.connect("s.failed", "bad")
        return m
    r0 = build(0.0).run(duration=1000, seed=7)
    r1 = build(0.5).run(duration=1000, seed=7)
    svc0 = {i["id"]: i["meta"]["service_time"] for i in r0.components["z"]["items"]}
    svc1 = {i["id"]: i["meta"]["service_time"] for i in r1.components["z"]["items"]}
    common = set(svc0) & set(svc1)
    assert len(common) > 50 and all(svc0[k] == pytest.approx(svc1[k]) for k in common)


def test_scenario_can_unset_a_parameter():
    from proxim.cli import _parse_overrides
    ov = _parse_overrides(["s.resource=null", "s.capacity=3"])
    assert ov == {"s.resource": None, "s.capacity": 3}
    m = Model("unset")
    m.add_resource("lock", kind="exclusive")
    m.add(Source("a", interarrival=1.0, kind="x", count=10)); m.add(Server("s", resource="lock", service_time=0.5)); m.add(Sink("z"))
    m.connect("a", "s"); m.connect("s", "z")
    m2 = m.with_overrides(ov)
    d = m2.to_dict()["components"][1]["params"]
    assert "resource" not in d and d["capacity"] == 3
    assert m2.run(duration=100, seed=1).components["z"]["completed"] == 10


def test_poller_batch_mode_reports_batch_age_and_size():
    m = Model("age")
    m.add(Source("a", interarrival=1.0, kind="x", count=9)); m.add(Poller("p", period=5.0, mode="batch")); m.add(Unbatch("u")); m.add(Sink("z"))
    m.connect("a", "p"); m.connect("p", "u"); m.connect("u", "z")
    r = m.run(duration=20, seed=1)
    p = r.components["p"]
    assert p["batch_size"]["count"] == 2 and p["batch_size"]["mean"] == pytest.approx(4.5)
    assert p["batch_age"]["min"] == pytest.approx(4.0) and p["batch_age"]["max"] == pytest.approx(5.0)  # oldest item per batch


def test_experiment_report_includes_paired_differences_against_the_first_scenario():
    from proxim.experiments import run_experiment, Scenario, RunConfig
    from proxim.analysis import experiment_report
    exp = run_experiment(simple(), [Scenario("base"), Scenario("faster", {"s.service_time": 0.25})], 3, RunConfig(duration=200))
    text = experiment_report(exp, ["items.x.latency.mean"])
    assert "vs base" in text and "p-value" in text
    d = exp.to_dict()
    assert "comparisons" in d and d["comparisons"]["items.x.latency.mean"]["faster"]["mean_diff"] == pytest.approx(-0.25, abs=0.01)


def test_cli_compare_and_calibrate(tmp_path, capsys):
    from proxim.cli import main
    model = tmp_path / "m.yaml"
    model.write_text(textwrap.dedent("""
        name: c
        components:
          - {name: a, type: Source, params: {interarrival: 2.0, kind: x}}
          - {name: s, type: Server, params: {service_time: 1.0}}
          - {name: z, type: Sink}
        connections: [{from: a, to: s}, {from: s, to: z}]
    """))
    data = tmp_path / "m.csv"
    data.write_text("component,duration\n" + "".join(f"s,{v}\n" for v in [1.4, 1.6, 1.5, 1.5, 1.45, 1.55] * 5))
    run = tmp_path / "run.json"
    assert main(["import", "csv", str(data), "--out", str(run)]) == 0
    capsys.readouterr()
    assert main(["compare", str(model), str(run), "--duration", "2000", "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["metrics"]["components.s.service.mean"]["measured"] == pytest.approx(1.5)
    assert out["metrics"]["components.s.service.mean"]["predicted"] == pytest.approx(1.0)
    assert main(["calibrate", str(model), str(run), "--duration", "2000", "--space", "s.service_time=0.5:3",
                 "--trials", "40", "--format", "json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert abs(res["best"]["overrides"]["s.service_time"] - 1.5) < 0.3
    assert res["comparison"]["score"] < 0.2


def test_propose_output_summarizes_sample_lists(tmp_path, capsys):
    from proxim.cli import main
    data = tmp_path / "p.csv"
    data.write_text("component,duration\n" + "".join(f"s,{v}\n" for v in range(1, 101)))
    run = tmp_path / "run.json"
    main(["import", "csv", str(data), "--out", str(run)]); capsys.readouterr()
    assert main(["propose", str(run), "--prefix", "t"]) == 0
    out = capsys.readouterr().out
    assert "samples" in out and out.count("\n") < 60 and "97.0" not in out


def test_sink_completes_batch_members():
    """A batch arriving at a Sink completes its members: their latency (from their own creation)
    and stage shares are recorded under the member kind, the batch itself under the batch kind."""
    m = Model.from_dict({
        "name": "batch-sink",
        "components": [
            {"name": "src", "type": "Source", "params": {"interarrival": "10 s", "kind": "order", "count": 40}},
            {"name": "pal", "type": "Batch", "params": {"size": 4, "kind": "pallet"}},
            {"name": "move", "type": "Delay", "params": {"delay": "60 s"}},
            {"name": "out", "type": "Sink"},
        ],
        "connections": [{"from": "src", "to": "pal"}, {"from": "pal", "to": "move"}, {"from": "move", "to": "out"}],
    })
    r = m.run(duration="1 h", seed=1)
    assert r.items["pallet"]["completed"] == 10
    assert r.items["order"]["completed"] == 40
    # oldest member of a batch waits 30 s for the batch to fill, then 60 s to move
    lat = r.items["order"]["latency"]
    assert abs(lat["max"] - 90) < 1e-6 and abs(lat["min"] - 60) < 1e-6
    assert abs(r.items["pallet"]["latency"]["mean"] - 60) < 1e-6
    lb = latency_breakdown(r)
    shares = {s["stage"]: s["share"] for s in lb["order"]["stages"]}
    assert abs(shares["move"] - 60 / 75) < 1e-6 and abs(shares["pal"] - 15 / 75) < 1e-6
    # the member completions do not count toward an items= stop criterion twice
    r2 = m.run(items=5, seed=1)
    assert r2.items["pallet"]["completed"] == 5


def test_null_override_unsets_a_spec_parameter(tmp_path):
    """path=null on a component built from a spec removes the spec's value too (back to the type default)."""
    from proxim.specs import Spec, Library, set_default_library
    lib = Library(user_dir=tmp_path / "lib")
    lib.add(Spec(name="t/poll", type="Poller", params={"period": "5 min", "uptime": "1 h", "downtime": "1 h"},
                 provenance={"source": "estimate"}), save=False)
    set_default_library(lib)
    try:
        m = Model.from_dict({"name": "n", "components": [
            {"name": "src", "type": "Source", "params": {"interarrival": "1 min"}},
            {"name": "poll", "spec": "t/poll"},
            {"name": "z", "type": "Sink"}],
            "connections": [{"from": "src", "to": "poll"}, {"from": "poll", "to": "z"}]})
        assert m.components["poll"].values["uptime"] is not None
        m2 = m.with_overrides({"poll.uptime": None, "poll.downtime": None})
        assert m2.components["poll"].values["uptime"] is None and m2.components["poll"].values["downtime"] is None
        # survives a YAML round trip
        m3 = Model.from_yaml(m2.to_yaml())
        assert m3.components["poll"].values["uptime"] is None
        r = m3.run(duration="1 d", seed=1)
        assert r.components["poll"]["availability"] == 1.0
    finally:
        set_default_library(None)


def test_compare_warns_about_few_simulated_samples():
    from proxim.importers import MeasurementRun
    from proxim.validation import compare_to_measurements
    m = Model.from_dict({"name": "v", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": "10 min", "kind": "req"}},
        {"name": "s", "type": "Server", "params": {"service_time": "1 s"}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "s"}, {"from": "s", "to": "z"}]})
    run = MeasurementRun(source="csv")
    for _ in range(200):
        run.add("s", duration=1.0)
    short = compare_to_measurements(m.run(duration="1 h", seed=1), run, {"components.s.service.p50": ("s", "duration", "p50")})
    assert short["metrics"]["components.s.service.p50"]["n_simulated"] == 5
    assert short["warnings"] and "5 simulated samples" in short["warnings"][0]
    long = compare_to_measurements(m.run(duration="30 d", seed=1), run, {"components.s.service.p50": ("s", "duration", "p50")})
    assert long["warnings"] == []
    # several thin metrics make one warning, not one each; and a model that ran out of work (one job, a fixed
    # population) is not told to run longer
    job = Model.from_dict({"name": "job", "components": [
        {"name": "a", "type": "Source", "params": {"count": 1, "kind": "req"}},
        {"name": "s", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": 1.0}}},
        {"name": "t", "type": "Server", "params": {"service_time": "1 s"}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "s"}, {"from": "s", "to": "t"}, {"from": "t", "to": "z"}]})
    run.add("t", duration=1.0)
    once = compare_to_measurements(job.run(duration="1 h"), run, {"components.s.service.mean": ("s", "duration", "mean"),
                                                                   "components.t.service.mean": ("t", "duration", "mean")})
    assert len(once["warnings"]) == 1
    w = once["warnings"][0]
    assert "2 metrics rest on fewer than 30 simulated samples" in w and "components.s.service.mean: 1" in w
    assert "nothing left to do" in w and "other seeds" in w and "lengthen" not in w
