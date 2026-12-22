"""VAL-4: calibration history per spec/parameter so drift is visible."""
import json

import numpy as np
import pytest

from proxim.cli import main
from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.experiments import RunConfig, ResultsStore
from proxim.importers import MeasurementRun
from proxim.specs import Spec, Library, set_default_library, default_library
from proxim.validation import calibrate, calibration_history


@pytest.fixture
def lib(tmp_path):
    lib = Library(user_dir=tmp_path / "lib")
    lib.add(Spec(name="shop/build", type="Server", params={"capacity": 1, "service_time": {"dist": "exponential", "mean": "1 s"}},
                 provenance={"source": "estimate", "notes": "test"}), save=True)
    set_default_library(lib)
    yield lib
    set_default_library(None)


def build():
    return Model.from_dict({"name": "v", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 2.0}, "kind": "req"}},
        {"name": "build", "spec": "shop/build"},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "build"}, {"from": "build", "to": "z"}]})


def measured(mean, n=300, seed=0):
    rng = np.random.default_rng(seed)
    run = MeasurementRun(source="csv")
    for d in rng.exponential(mean, size=n):
        run.add("build", duration=float(d))
    return run


def _calibrate(run, store, label):
    return calibrate(build(), run, space={"build.service_time": {"type": "scale", "low": 0.5, "high": 3.0}},
                     config=RunConfig(duration=3000, warmup=100), trials=6, method="grid", seed=1, parallel=False,
                     metrics=["components.build.service.mean"], store=store, label=label)


def test_calibrations_are_recorded_per_spec_and_drift_is_visible(lib, tmp_path):
    store = ResultsStore(tmp_path / "s.sqlite")
    r1 = _calibrate(measured(1.0), store, "week 1")
    r2 = _calibrate(measured(2.0, seed=1), store, "week 2")
    assert r1["calibration_id"] != r2["calibration_id"]
    hist = calibration_history(store, spec="shop/build")
    assert [e["label"] for e in hist["entries"]] == ["week 1", "week 2"]
    e = hist["entries"][1]
    assert e["spec"] == "shop/build" and e["component"] == "build" and e["path"] == "build.service_time"
    assert e["measurement_id"] == r2["measurement_id"] and e["score"] == r2["comparison"]["score"]
    # the value is the resolved parameter after calibration, so drift reads in real units
    assert e["value"]["mean"] == pytest.approx(2.0, rel=0.35)
    d = hist["drift"]["shop/build"]["service_time"]
    assert d["n"] == 2 and d["first"]["mean"] < d["last"]["mean"]
    assert d["relative_change"] == pytest.approx(d["last"]["mean"] / d["first"]["mean"] - 1)
    # filter by path, and an unknown spec gives an empty history rather than an error
    assert len(calibration_history(store, path="build.service_time")["entries"]) == 2
    assert calibration_history(store, spec="nope")["entries"] == []


def test_history_cli_and_calibrate_store_flag(lib, tmp_path, capsys):
    m = tmp_path / "m.yaml"
    m.write_text(build().to_yaml())
    run = measured(1.5)
    rp = tmp_path / "run.json"
    run.save(rp)
    store = tmp_path / "s.sqlite"
    assert main(["calibrate", str(m), str(rp), "--duration", "2000", "--space", "build.service_time=0.5:3", "--trials", "4",
                 "--method", "grid", "--metric", "components.build.service.mean", "--no-parallel", "--store", str(store),
                 "--label", "first"]) == 0
    capsys.readouterr()
    assert main(["history", str(store), "--spec", "shop/build", "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["entries"][0]["label"] == "first" and "shop/build" in out["drift"]
    assert main(["history", str(store)]) == 0
    text = capsys.readouterr().out
    assert "shop/build" in text and "service_time" in text


def test_mcp_calibrate_records_history(lib, tmp_path):
    from proxim.mcp_server import Session
    s = Session(store_path=tmp_path / "s.sqlite")
    mid = s.import_model(build().to_yaml())["model_id"]
    run_id = s.import_measurements("csv", str(_csv(tmp_path, measured(1.5))))["measurement_id"]
    cal = s.calibrate(mid, run_id, space={"build.service_time": {"type": "scale", "low": 0.5, "high": 3.0}}, duration=2000,
                      trials=4, method="grid", parallel=False, metrics=["components.build.service.mean"],
                      metric_map={"components.build.service.mean": ["build", "duration", "mean"]})
    assert "calibration_id" in cal
    h = s.calibration_history(spec="shop/build")
    assert len(h["entries"]) == 1 and h["entries"][0]["calibration_id"] == cal["calibration_id"]


def _csv(tmp_path, run):
    p = tmp_path / "m.csv"
    p.write_text("component,duration\n" + "".join(f"build,{r['duration']}\n" for r in run.records))
    return p


def test_calibrate_refuses_targets_without_measurements(lib):
    run = measured(1.5)
    with pytest.raises(ValueError, match="recorded fields: duration"):
        calibrate(build(), run, space={"build.service_time": {"type": "scale", "low": 0.5, "high": 3.0}},
                  config=RunConfig(duration=500), trials=2, method="grid", parallel=False,
                  metric_map={"components.build.wait.p50": ("build", "wait", "p50")})
    with pytest.raises(ValueError, match="not in the run"):
        calibrate(build(), run, space={"build.service_time": {"type": "scale", "low": 0.5, "high": 3.0}},
                  config=RunConfig(duration=500), trials=2, method="grid", parallel=False,
                  metric_map={"components.build.service.p50": ("builder", "duration", "p50")})
