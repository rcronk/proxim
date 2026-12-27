"""Fixes from the agent-driven MCP round (2026-12-22): model import with libraries, compact
descriptions, measurement-aware validation, derived models, clearer errors and docstrings."""
import json
import os

import pytest

from proxim.mcp_server import Session, ToolError
from proxim.units import to_base


@pytest.fixture
def session(tmp_path):
    return Session(store_path=tmp_path / "s.sqlite")


HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOOP = os.path.join(HERE, "examples", "home_projects.yaml")
CSV = os.path.join(HERE, "examples", "data", "home_projects_timings.csv")


def test_import_model_resolves_library_relative_to_base_dir_or_file(session):
    from proxim.specs import set_default_library
    set_default_library(None)
    text = open(LOOP).read()
    with pytest.raises(ToolError, match="library"):
        session.import_model(text)
    ok = session.import_model(text, base_dir=os.path.dirname(LOOP))
    assert "brain_poll" in ok["components"]
    ok2 = session.import_model_file(LOOP)
    assert ok2["name"] == ok["name"] and ok2["model_id"] != ok["model_id"]
    # a derived model remembers its parent and gets a distinct name
    clone = session.clone_model(ok["model_id"], name="loop-fast")
    st = session.status()
    assert st["models"][clone["model_id"]] == {"name": "loop-fast", "derived_from": ok["model_id"], "how": "clone"}


def test_describe_model_summarizes_distributions(session):
    mid = session.import_model_file(LOOP)["model_id"]
    d = session.describe_model(mid)
    text = json.dumps(d)
    assert len(text) < 50_000 and "values, min" in text and "<692 items, at " in text          # empirical sample lists are summarized
    full = session.describe_model(mid, full=True)
    assert len(json.dumps(full)) > len(text)


def test_validation_reports_unmatched_and_field_hints(session):
    mid = session.import_model_file(LOOP)["model_id"]
    run_id = session.import_measurements("csv", CSV)["measurement_id"]
    rid = session.run(mid, duration="3 d", warmup="6 h", seed=1)["result_id"]
    auto = session.validate_against_measurements(rid, run_id)
    # spec names match measured names: brain_run comes from home-projects/apply-inbox
    assert any(p.startswith("components.brain_run.service.") for p in auto["metrics"])
    assert "unmatched_measured" in auto and "events" in auto["unmatched_measured"]
    wrong = session.validate_against_measurements(rid, run_id,
                                                  metric_map={"components.brain_poll.batch_age.mean": ["brain-pickup", "duration", "mean"]})
    assert any("wait" in w for w in wrong["warnings"])
    with pytest.raises(ToolError, match="metric_map values must be"):
        session.validate_against_measurements(rid, run_id, metric_map={"x": "brain-pickup"})
    desc = session.describe_measurements(run_id)
    assert desc["components"]["brain-pickup"]["wait"]["count"] == 218 and desc["components"]["brain-pickup"]["duration"]["count"] == 0


def test_experiment_scenarios_are_named_and_predictions_come_from_experiments(session):
    mid = session.import_model_file(LOOP)["model_id"]
    exp = session.run_experiment(mid, scenarios=[{"name": "base"}, {"overrides": {"brain_poll.period": "1 min"}}],
                                 replications=2, duration="2 d", warmup="6 h", parallel=False,
                                 metrics=["items.event.latency.mean"])
    assert exp["scenarios"] == ["base", "brain_poll.period=1 min"]
    assert exp["warnings"] and "replications" in exp["warnings"][0]
    pred = session.record_prediction("timers", experiment_id=exp["experiment_id"], scenario="brain_poll.period=1 min",
                                     metrics=["items.event.latency.mean"])
    assert pred["metrics"]["items.event.latency.mean"] > 0
    with pytest.raises(ToolError, match="name"):
        session.run_experiment(mid, scenarios=[{"overrides": {}}], replications=1, duration="1 h")


def test_calibrate_and_optimize_responses_are_compact_and_labelled(session):
    mid = session.import_model_file(LOOP)["model_id"]
    run_id = session.import_measurements("csv", CSV)["measurement_id"]
    cal = session.calibrate(mid, run_id, space={"brain_poll.overhead": {"type": "choice", "values": ["30 s", "200 s"]}},
                            duration="2 d", warmup="6 h", trials=2, method="grid", parallel=False,
                            metric_map={"components.brain_poll.batch_age.p50": ["brain-pickup", "wait", "p50"]}, label="round")
    assert "model" not in cal and "model_id" in cal and "trials" in cal
    assert session.status()["models"][cal["model_id"]]["how"] == "calibrate"
    hist = session.calibration_history()
    assert hist["entries"][0]["improved"] in (True, False)
    opt = session.optimize(mid, space={"brain_poll.period": {"type": "choice", "values": ["1 min", "5 min"]}},
                           objective="items.event.latency.mean", duration="2 d", warmup="6 h", trials=2, method="grid",
                           parallel=False)
    assert "model" not in opt and all("seeds" in t for t in opt["trials"])


def test_session_save_reports_everything_and_units_have_aliases(session, tmp_path):
    mid = session.import_model_file(LOOP)["model_id"]
    session.import_measurements("csv", CSV)
    out = session.save_session(str(tmp_path / "x.json"))
    assert out["measurements"] == 1 and "store" in out
    assert to_base("2 w", "time") == 14 * 86400 and to_base("1 minute", "time") == 60 and to_base("3 weeks", "time") == 21 * 86400
    units = session.list_units()
    assert "min" in units["time"] and "w" in units["time"]
