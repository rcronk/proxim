"""MCP-1..MCP-5: agent-facing tool surface (tested through the session API the server wraps)."""
import json

import pytest

from proxim.mcp_server import Session, Limits, ToolError, build_server


@pytest.fixture
def session(tmp_path):
    return Session(store_path=tmp_path / "s.sqlite", limits=Limits(max_duration=1e6, max_replications=10, max_trials=10,
                                                                      max_events=5_000_000, max_wall_time=60))


def make_model(session):
    mid = session.create_model("mm1")["model_id"]
    session.add_component(mid, "a", "Source", {"interarrival": {"dist": "exponential", "mean": 1.0}, "kind": "req"})
    session.add_component(mid, "s", "Server", {"capacity": 1, "service_time": {"dist": "exponential", "mean": 0.8}})
    session.add_component(mid, "z", "Sink")
    session.connect(mid, "a", "s")
    session.connect(mid, "s", "z")
    return mid


def test_model_building_tools(session):
    mid = make_model(session)
    v = session.validate_model(mid)
    assert v["valid"] is True and v["problems"] == []
    desc = session.describe_model(mid)
    assert [c["name"] for c in desc["components"]] == ["a", "s", "z"]
    assert any(p["path"] == "s.capacity" for p in desc["parameters"])
    yaml_text = session.export_model(mid)["yaml"]
    mid2 = session.import_model(yaml_text)["model_id"]
    assert session.describe_model(mid2)["components"] == desc["components"]
    session.set_parameter(mid, "s.capacity", 2)
    assert session.describe_model(mid)["components"][1]["params"]["capacity"] == 2
    with pytest.raises(ToolError):
        session.set_parameter(mid, "s.nope", 2)
    with pytest.raises(ToolError):
        session.connect(mid, "a", "nowhere")
    assert "Server" in [t["type"] for t in session.list_component_types()]
    assert "ci/step-build" in [s["name"] for s in session.list_specs(prefix="ci/")]
    assert session.get_spec("ci/step-build")["type"] == "Step"


def test_run_and_results_and_explain(session):
    mid = make_model(session)
    r = session.run(mid, duration=2000, seed=1, warmup=100)
    rid = r["result_id"]
    assert r["summary"]["items"]["req"]["completed"] > 1000
    full = session.get_results(rid)
    assert full["components"]["s"]["utilization"] == pytest.approx(0.8, abs=0.05)
    assert session.get_metric(rid, "components.s.utilization") == pytest.approx(0.8, abs=0.05)
    b = session.analyze_bottlenecks(rid)
    assert b["bottlenecks"][0]["component"] == "s"
    text = session.explain(rid)["markdown"]
    assert "Bottlenecks" in text and "s" in text
    assert session.get_results(rid, section="items")["req"]["completed"] > 1000


def test_limits_are_enforced(session):
    mid = make_model(session)
    with pytest.raises(ToolError):
        session.run(mid, duration=1e9, seed=1)
    with pytest.raises(ToolError):
        session.run_experiment(mid, scenarios=[{"name": "x"}], replications=50, duration=100)
    with pytest.raises(ToolError):
        session.run(mid)  # no stop condition


def test_experiment_compare_and_sensitivity(session):
    mid = make_model(session)
    e = session.run_experiment(mid, scenarios=[{"name": "base"}, {"name": "two", "overrides": {"s.capacity": 2}}],
                               replications=3, duration=1500, warmup=100, parallel=False)
    eid = e["experiment_id"]
    assert set(e["table"]["items.req.latency.mean"][0]) >= {"scenario", "mean", "ci_low", "ci_high"}
    c = session.compare_scenarios(eid, "base", "two", "items.req.latency.mean")
    assert c["mean_diff"] < 0
    s = session.sensitivity(mid, objective="items.req.latency.mean", duration=1500, warmup=100, replications=2,
                            parallel=False)
    assert s["ranking"][0]["component"] == "s"
    sw = session.sweep(mid, "s.capacity", [1, 2], replications=2, duration=1000, parallel=False,
                       metric="items.req.latency.mean")
    assert sw["best"] == "s.capacity=2"


def test_optimize_import_propose_validate_and_predictions(session, tmp_path):
    mid = make_model(session)
    o = session.optimize(mid, space={"s.capacity": {"type": "int", "low": 1, "high": 4}},
                         objective="items.req.latency.mean", duration=1000, trials=4, replications=1, method="grid",
                         parallel=False)
    assert o["best"]["params"]["s.capacity"] == 4
    csv = tmp_path / "t.csv"
    csv.write_text("component,duration\ns,0.9\ns,1.1\ns,1.0\ns,0.8\n")
    imp = session.import_measurements("csv", str(csv))
    run_id = imp["measurement_id"]
    assert imp["summary"]["s"]["duration"]["count"] == 4
    prop = session.propose_specs(run_id, prefix="mine")
    assert prop["specs"][0]["type"] == "Server"
    created = session.create_spec(prop["specs"][0], save=False)
    assert created["name"] == "mine/s"
    rid = session.run(mid, duration=2000, seed=1)["result_id"]
    val = session.validate_against_measurements(rid, run_id)
    assert "components.s.service.mean" in val["metrics"]
    pid = session.record_prediction("baseline", mid, rid, metrics=["components.s.service.mean"])["prediction_id"]
    chk = session.check_prediction(pid, run_id)
    assert "components.s.service.mean" in chk["metrics"]
    cal = session.calibrate(mid, run_id, space={"s.service_time": {"type": "scale", "low": 0.5, "high": 2.0}},
                            duration=1000, trials=3, replications=1, method="random", parallel=False)
    assert "best" in cal and "model_id" in cal


def test_session_save_and_load(session, tmp_path):
    mid = make_model(session)
    rid = session.run(mid, duration=500, seed=1)["result_id"]
    p = tmp_path / "session.json"
    session.save(p)
    s2 = Session(store_path=tmp_path / "s2.sqlite")
    s2.load(p)
    assert s2.describe_model(mid)["components"][0]["name"] == "a"
    assert s2.get_metric(rid, "items.req.completed") == session.get_metric(rid, "items.req.completed")


def test_server_lists_all_required_tools():
    pytest.importorskip("mcp")
    server = build_server()
    import asyncio
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    required = {"list_component_types", "list_specs", "get_spec", "create_spec", "import_measurements", "create_model",
                "add_component", "connect", "set_parameter", "validate_model", "run", "run_experiment", "optimize",
                "get_results", "compare_scenarios", "analyze_bottlenecks", "critical_path",
                "validate_against_measurements", "explain", "propose_specs", "sensitivity", "describe_model",
                "export_model", "import_model", "record_prediction", "check_prediction", "calibrate", "sweep"}
    assert required <= names
    for t in tools:
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
        assert t.description and schema.get("type") == "object"
    run_tool = next(t for t in tools if t.name == "run")
    schema = getattr(run_tool, "input_schema", None) or getattr(run_tool, "inputSchema", None)
    assert {"model_id", "duration", "seed", "warmup"} <= set(schema["properties"])


def test_propose_specs_accepts_burst_window(session, tmp_path):
    import numpy as np
    rows = ["component,kind,start,end"]
    t0, prev = 1_700_000_000.0, None
    rng = np.random.default_rng(1)
    for k in range(200):
        base = t0 + k * 600.0 + float(rng.uniform(0, 30))
        for j in range(2):
            t = base + j * 2.0
            if prev is not None:
                rows.append(f"events,arrival,{prev},{t}")
            prev = t
    p = tmp_path / "ev.csv"
    p.write_text("\n".join(rows) + "\n")
    run_id = session.import_measurements("csv", str(p))["measurement_id"]
    plain = session.propose_specs(run_id, prefix="t")
    burst = session.propose_specs(run_id, prefix="t", burst_window=60.0)
    assert "burst" not in plain["specs"][0]["params"]
    assert burst["specs"][0]["params"]["burst"]["dist"] == "empirical"
