"""ANA-1..ANA-6: bottleneck ranking, sensitivity, stability, critical path, reports."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.components.routing import FanOut
from proxim.components.pipeline import Pipeline
from proxim.experiments import RunConfig
from proxim.analysis import bottlenecks, sensitivity, stability, critical_path, report, knobs_for


def two_stage(fast=0.3, slow=0.85):
    m = Model("two")
    m.add(Source("a", interarrival={"dist": "exponential", "mean": 1.0}, kind="req"))
    m.add(Server("fast", service_time={"dist": "exponential", "mean": fast}))
    m.add(Server("slow", service_time={"dist": "exponential", "mean": slow}))
    m.add(Sink("z"))
    m.connect("a", "fast"); m.connect("fast", "slow"); m.connect("slow", "z")
    return m


def test_bottlenecks_ranked_by_utilization():
    r = two_stage().run(duration=20_000, seed=1, warmup=1000)
    ranked = bottlenecks(r)
    assert ranked[0]["component"] == "slow" and ranked[1]["component"] == "fast"
    assert ranked[0]["utilization"] == pytest.approx(0.85, abs=0.03)
    assert ranked[0]["rank"] == 1 and "queue_length" in ranked[0] and "wait_p95" in ranked[0]
    assert ranked[0]["saturated"] is False


def test_knobs_are_discovered_from_model():
    m = two_stage()
    m.add_resource("pool", kind="counted", capacity=2)
    k = knobs_for(m)
    paths = {x["path"] for x in k}
    assert {"fast.service_time", "fast.capacity", "slow.service_time", "slow.capacity", "resources.pool.capacity"} <= paths
    st = next(x for x in k if x["path"] == "slow.service_time")
    assert st["kind"] == "scale"


def test_sensitivity_identifies_the_bottleneck():
    res = sensitivity(two_stage(), RunConfig(duration=10_000, warmup=500), objective="items.req.latency.mean",
                      replications=3, speedup=0.2, parallel=False)
    assert res["objective"] == "items.req.latency.mean"
    top = res["ranking"][0]
    assert top["path"] in ("slow.service_time", "slow.capacity")
    assert top["improvement"] > 0
    assert "baseline" in res and res["baseline"]["mean"] > 0
    assert all("ci_low" in x and "ci_high" in x for x in res["ranking"])
    faster_slow = next(x for x in res["ranking"] if x["path"] == "slow.service_time")
    faster_fast = next(x for x in res["ranking"] if x["path"] == "fast.service_time")
    assert faster_slow["improvement"] > faster_fast["improvement"]


def test_stability_flags_overloaded_system():
    r = two_stage(slow=1.3).run(duration=5000, seed=1)
    issues = stability(r)
    assert any(i["component"] == "slow" and i["kind"] in ("saturated", "growing_queue") for i in issues)
    ok = stability(two_stage().run(duration=5000, seed=1))
    assert not any(i["severity"] == "error" for i in ok)


def test_critical_path_summary_from_pipeline():
    m = Model("ci")
    steps = [{"name": "a", "duration": 1.0}, {"name": "b", "deps": ["a"], "duration": 5.0},
             {"name": "c", "deps": ["a"], "duration": 2.0}, {"name": "d", "deps": ["b", "c"], "duration": 1.0}]
    m.add(Source("s", interarrival=100.0, kind="job", count=4))
    m.add(Pipeline("p", steps=steps))
    m.add(Server("w", capacity=10))
    m.add(Sink("z"))
    m.connect("s", "p.in"); m.connect("p.steps", "w"); m.connect("w", "p.done"); m.connect("p.out", "z")
    r = m.run(duration=1000, seed=1)
    cp = critical_path(r)
    assert cp["p"]["most_common"] == ["a", "b", "d"]
    assert cp["p"]["steps"]["b"]["on_path_fraction"] == 1.0


def test_markdown_and_json_reports():
    r = two_stage().run(duration=5000, seed=1, warmup=100)
    md = report(r, title="Two stage")
    assert md.startswith("# Two stage")
    for section in ("## Run", "## Items", "## Components", "## Bottlenecks"):
        assert section in md
    assert "slow" in md and "utilization" in md.lower()
    js = report(r, fmt="json")
    import json
    d = json.loads(js)
    assert d["bottlenecks"][0]["component"] == "slow"
    assert "stability" in d


def test_latency_breakdown_attributes_time_to_stages():
    from proxim.analysis import latency_breakdown
    from proxim.components.basic import Delay
    m = Model("lb")
    m.add(Source("a", interarrival=1.0, kind="req", count=50))
    m.add(Delay("d", delay=2.0))
    m.add(Server("s", service_time=3.0))  # saturated: waits build up in front of it
    m.add(Sink("z", keep_items=True))
    m.connect("a", "d"); m.connect("d", "s"); m.connect("s", "z")
    r = m.run(duration=1000, seed=1)
    lb = latency_breakdown(r)
    assert "req" in lb
    rows = {row["stage"]: row for row in lb["req"]["stages"]}
    assert rows["d"]["mean_in"] == pytest.approx(2.0)
    assert rows["s"]["mean_in"] == pytest.approx(3.0)
    assert rows["s"]["mean_wait"] > 10          # queueing in front of the slow server
    assert rows["s"]["share"] > rows["d"]["share"]
    assert lb["req"]["stages"][0]["stage"] == "s"  # sorted by share
    assert lb["req"]["mean_latency"] == pytest.approx(r.items["req"]["latency"]["mean"], rel=1e-6)
    assert "Latency breakdown" in report(r)


def test_latency_breakdown_needs_no_kept_items():
    r = two_stage().run(duration=100, seed=1)
    from proxim.analysis import latency_breakdown
    lb = latency_breakdown(r)
    assert set(lb) == {"req"} and {s["stage"] for s in lb["req"]["stages"]} >= {"fast", "slow"}


def test_latency_breakdown_separates_journeys_that_end_in_different_sinks():
    from proxim.analysis import latency_breakdown
    from proxim.components.basic import Delay
    m = Model("lb2")
    m.add(Source("a", interarrival=1.0, kind="req", count=20))
    m.add(FanOut("f", outputs=["x", "y"], policy="broadcast"))
    m.add(Delay("short", delay=1.0)); m.add(Delay("long", delay=5.0))
    m.add(Sink("z1", keep_items=True)); m.add(Sink("z2", keep_items=True))
    m.connect("a", "f"); m.connect("f.x", "short"); m.connect("f.y", "long")
    m.connect("short", "z1"); m.connect("long", "z2")
    r = m.run(duration=100, seed=1)
    lb = latency_breakdown(r)
    assert set(lb) == {"req @ z1", "req @ z2"}
    assert lb["req @ z1"]["mean_latency"] == pytest.approx(1.0)
    assert lb["req @ z2"]["mean_latency"] == pytest.approx(5.0)
    # the broadcast copy carries no open history entry: shares add up to one
    assert sum(s["share"] for s in lb["req @ z2"]["stages"]) == pytest.approx(1.0)
    # a Pipeline job closes its single pipeline entry when it leaves
    m2 = Model("lb3")
    m2.add(Source("a", interarrival=1.0, kind="job", count=10))
    m2.add(Pipeline("p", steps=[{"name": "s", "duration": 1.0}]))
    m2.add(Server("w", capacity=4))  # service time comes from the step work
    m2.add(Delay("after", delay=3.0))
    m2.add(Sink("z", keep_items=True))
    m2.connect("a", "p.in"); m2.connect("p.steps", "w"); m2.connect("w", "p.done"); m2.connect("p.out", "after"); m2.connect("after", "z")
    r2 = m2.run(duration=100, seed=1)
    rows = {s["stage"]: s for s in latency_breakdown(r2)["job"]["stages"]}
    assert rows["p"]["mean_in"] == pytest.approx(1.0)
    assert rows["after"]["mean_in"] == pytest.approx(3.0)


def test_ana_a_closed_loop_is_not_reported_as_an_error():
    """A fixed population circulating with no Sink is a model, not a mistake; the report called it two errors."""
    from proxim import analysis
    from proxim.model import Model
    m = Model.from_yaml("""
name: loop
components:
  - {name: requests, type: Source, params: {interarrival: 0, count: 4, first_at_start: true, kind: io}}
  - {name: loop, type: Merge, params: {inputs: [new, back]}}
  - {name: disk, type: Server, params: {capacity: 2, service_time: 0.001}}
connections:
  - {from: requests, to: loop.new}
  - {from: loop, to: disk}
  - {from: disk, to: loop.back}
""")
    r = m.run(duration=2, warmup=0.5, seed=1)
    ws = analysis.warnings(r)
    assert not [w for w in ws if w["severity"] == "error"]
    note = next(w for w in ws if w["kind"] == "closed_loop")
    assert note["severity"] == "info" and "disk" in note["message"] and "throughput" in note["message"]
    assert "**error**" not in analysis.report(r)
    # one pass round the loop is a metric: 4 requests over 2 servers of 1 ms is 2 ms a pass
    cyc = r.components["loop"]["cycle"]
    assert cyc["count"] > 500 and cyc["mean"] == pytest.approx(0.002, rel=0.01)
    assert analysis.metric_dimension("components.loop.cycle.p95") == "time"
    assert "components.loop.cycle" in note["message"]


def test_res_a_request_granted_at_once_was_never_in_the_queue():
    """A shared resource counted a request in its queue for an instant even when a unit was free: queue max 1, wait 0."""
    from proxim.model import Model
    m = Model.from_yaml("""
name: r
resources:
  device: {capacity: 2}
components:
  - {name: src, type: Source, params: {interarrival: 1.0}}
  - {name: work, type: Server, params: {resource: device, service_time: 0.1}}
  - {name: done, type: Sink}
connections:
  - {from: src, to: work}
  - {from: work, to: done}
""")
    q = m.run(duration=50, seed=1).resources["device"]
    assert q["wait"]["max"] == 0 and q["queue"]["max"] == 0 and q["requests"] >= 49
