"""Fixes from the second agent-driven CLI round (2026-12-22): name matching in compare, addressable
pipeline steps, a metrics listing, per-sink item rows, empty-run warnings, units and baselines."""
import json

import pytest

from proxim.cli import main
from proxim.model import Model
from proxim.importers import MeasurementRun
from proxim import analysis


def ci_model():
    return Model.from_dict({"name": "ci", "components": [
        {"name": "pushes", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": "20 min"}, "kind": "push"}},
        {"name": "tests", "type": "Pipeline", "params": {"steps": [
            {"name": "checkout", "duration": "10 s"},
            {"name": "test-suite", "deps": ["checkout"], "duration": {"dist": "lognormal", "mean": "200 s", "std": "40 s"}}]}},
        {"name": "fan", "type": "FanOut", "params": {"outputs": ["slow", "fast"]}},
        {"name": "droplet_build", "type": "Server", "params": {"service_time": {"dist": "lognormal", "mean": "90 s", "std": "10 s"}}},
        {"name": "runners", "spec": "ci/github-hosted-2core", "params": {"capacity": 20}},
        {"name": "deployed", "type": "Sink"}, {"name": "green", "type": "Sink"}],
        "connections": [{"from": "pushes", "to": "tests"}, {"from": "tests.out", "to": "fan"},
                        {"from": "tests.steps", "to": "runners"}, {"from": "runners", "to": "tests.done"},
                        {"from": "fan.slow", "to": "droplet_build"}, {"from": "droplet_build", "to": "deployed"},
                        {"from": "fan.fast", "to": "green"}]})


def ci_run(n=40):
    run = MeasurementRun(source="csv")
    for i in range(n):
        run.add("droplet-build", duration=85.0 + (i % 10))        # hyphen, model says droplet_build
        run.add("tests/test-suite", duration=190.0 + (i % 20))    # job/step, kind "service" style
    return run


def test_compare_matches_names_across_hyphen_underscore_and_lists_names_on_miss():
    from proxim.validation import metric_map_for, compare_to_measurements
    r = ci_model().run(duration="2 d", seed=1)
    mm = metric_map_for(r, ci_run())
    assert "components.droplet_build.service.p50" in mm and mm["components.droplet_build.service.p50"] == ("droplet-build", "duration", "p50")
    assert "components.tests.steps.test-suite.duration.p50" in mm
    cmp = compare_to_measurements(r, ci_run())
    assert cmp["metrics"]["components.droplet_build.service.mean"]["measured"] is not None
    # a measured component nothing matches is named together with the model's components
    other = MeasurementRun(source="csv")
    other.add("builder", duration=1.0)
    with pytest.raises(ValueError) as e:
        compare_to_measurements(r, other, metric_map=None, strict=True)
    msg = str(e.value)
    assert "builder" in msg and "droplet_build" in msg


def test_metric_map_accepts_service_as_duration_and_rejects_unknown_field():
    from proxim.cli import _parse_metric_map
    mm = _parse_metric_map(["components.droplet_build.service.p50=droplet-build:service:p50"])
    assert mm["components.droplet_build.service.p50"] == ("droplet-build", "duration", "p50")
    from proxim.errors import ProximError
    with pytest.raises(ProximError, match="duration or wait"):
        _parse_metric_map(["x=y:latency:p50"])


def test_pipeline_steps_are_addressable_in_overrides_and_knobs():
    m = ci_model()
    fast = m.with_overrides({"tests.steps.test-suite.duration": {"scale": 0.5}})
    base = m.run(duration="3 d", seed=1)
    quick = fast.run(duration="3 d", seed=1)
    assert quick.components["tests"]["steps"]["test-suite"]["duration"]["mean"] == pytest.approx(
        base.components["tests"]["steps"]["test-suite"]["duration"]["mean"] / 2, rel=0.15)
    fixed = m.with_overrides({"tests.steps.checkout.duration": "30 s"})
    assert fixed.run(duration="1 d", seed=1).components["tests"]["steps"]["checkout"]["duration"]["mean"] == pytest.approx(30)
    with pytest.raises(Exception, match="unknown step"):
        m.with_overrides({"tests.steps.nope.duration": "1 s"})
    paths = {p["path"] for p in m.parameters()}
    assert "tests.steps.test-suite.duration" in paths and "tests.steps.test-suite.failure" in paths
    knobs = {k["path"] for k in analysis.knobs_for(m)}
    assert "tests.steps.test-suite.duration" in knobs


def test_metrics_command_lists_paths_with_units(tmp_path, capsys):
    p = tmp_path / "m.yaml"
    p.write_text(ci_model().to_yaml())
    assert main(["metrics", str(p), "--duration", "1 d", "--filter", "deployed"]) == 0
    out = capsys.readouterr().out
    assert "components.deployed.latency.mean" in out and ("min" in out or " s" in out)
    assert main(["metrics", str(p), "--duration", "1 d", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["components.deployed.latency.mean"]["dimension"] == "time"
    assert analysis.metric_dimension("items.push.latency.p95") == "time"
    assert analysis.metric_dimension("components.droplet_build.utilization") is None


def test_items_table_shows_per_sink_rows_when_a_kind_ends_in_several_sinks():
    r = ci_model().run(duration="5 d", seed=1)
    sink = r.components["deployed"]
    assert "latency_by_kind" in sink and sink["latency_by_kind"]["push"]["count"] == sink["completed"]
    rep = analysis.report(r)
    assert "push @ deployed" in rep and "push @ green" in rep
    assert "components.deployed.latency" in rep       # the metric path is printed next to the row


def test_run_warnings_for_silent_sources_and_empty_kinds():
    m = Model.from_dict({"name": "quiet", "components": [
        {"name": "rare", "type": "Source", "params": {"interarrival": "10 d", "kind": "ev"}},
        {"name": "z", "type": "Sink"}], "connections": [{"from": "rare", "to": "z"}]})
    r = m.run(duration="6 h", seed=1)
    w = analysis.warnings(r)
    kinds = {x["kind"] for x in w}
    assert "silent_source" in kinds and any("rare" in x["message"] and "10 d" in x["message"] for x in w)
    rep = analysis.report(r)
    assert "## Warnings" in rep and "most common path ` `" not in rep
    busy = ci_model().run(duration="6 h", seed=1)        # about 18 pushes: under the 30-sample floor
    assert any(x["kind"] == "few_samples" for x in analysis.warnings(busy))
    assert not any(x["kind"] == "silent_source" for x in analysis.warnings(busy))


def test_experiment_and_sensitivity_tables_carry_units(tmp_path, capsys):
    p = tmp_path / "m.yaml"
    p.write_text(ci_model().to_yaml())
    assert main(["experiment", str(p), "--duration", "2 d", "--replications", "2", "--no-parallel",
                 "--scenario", "fast:tests.steps.test-suite.duration={scale: 0.5}",
                 "--metric", "components.deployed.latency.mean"]) == 0
    out = capsys.readouterr().out
    assert "min" in out or " s |" in out          # latency means are printed as times, not bare seconds
    assert main(["sensitivity", str(p), "--duration", "2 d", "--replications", "2", "--no-parallel",
                 "--objective", "components.deployed.latency.mean"]) == 0
    out = capsys.readouterr().out
    assert "tests.steps.test-suite.duration" in out
    assert "no measurable effect" in out            # zero-effect knobs are summarized, not listed as -0


def test_calibrate_reports_baseline_and_scale_space(tmp_path, capsys):
    from proxim.cli import _parse_space
    assert _parse_space(["x.service_time=scale:0.5:2"]) == {"x.service_time": {"type": "scale", "low": 0.5, "high": 2.0}}
    p = tmp_path / "m.yaml"
    p.write_text(ci_model().to_yaml())
    rp = tmp_path / "run.json"
    ci_run().save(rp)
    assert main(["calibrate", str(p), str(rp), "--duration", "2 d", "--space", "droplet_build.service_time=scale:0.5:1.5",
                 "--trials", "3", "--method", "grid", "--no-parallel", "--metric", "components.droplet_build.service.mean"]) == 0
    out = capsys.readouterr().out
    assert "before calibration" in out and "after calibration" in out
    assert main(["calibrate", str(p), str(rp), "--duration", "2 d", "--space", "droplet_build.service_time=scale:0.5:1.5",
                 "--trials", "3", "--method", "grid", "--no-parallel", "--metric", "components.droplet_build.service.mean",
                 "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert "baseline" in d and "score" in d["baseline"] and "improved" in d


def test_specs_command_takes_a_library_dir_or_model(tmp_path, capsys):
    assert main(["specs", "show", "home-projects-ci/code-pushes", "--library", "examples/library"]) == 0
    assert "Source" in capsys.readouterr().out
    assert main(["specs", "list", "--model", "examples/home_projects_ci.yaml", "--prefix", "home-projects-ci/"]) == 0
    assert "home-projects-ci/droplet-build" in capsys.readouterr().out
    from proxim.specs import set_default_library
    set_default_library(None)     # earlier tests loaded models whose `library:` dirs joined the default library
    assert main(["specs", "show", "home-projects-ci/code-pushes"]) != 0
    assert "PROXIM_LIBRARY" in capsys.readouterr().err


def test_measurements_command_summarizes_a_run_file(tmp_path, capsys):
    rp = tmp_path / "run.json"
    ci_run().save(rp)
    assert main(["measurements", str(rp)]) == 0
    out = capsys.readouterr().out
    assert "droplet-build" in out and "tests/test-suite" in out and "40" in out
    assert main(["measurements", str(rp), "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["components"]["droplet-build"]["duration"]["count"] == 40
