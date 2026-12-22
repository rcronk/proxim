"""VAL-1..VAL-4: compare predictions with measurements, calibrate, track predicted vs actual."""
from pathlib import Path

import numpy as np
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.experiments import RunConfig, ResultsStore
from proxim.importers import MeasurementRun
from proxim.validation import compare_to_measurements, calibrate, record_prediction, check_prediction, metric_map_for

FIX = Path(__file__).parent / "fixtures"


def build(service_mean=1.0):
    m = Model("v")
    m.add(Source("a", interarrival={"dist": "exponential", "mean": 2.0}, kind="req"))
    m.add(Server("build", capacity=1, service_time={"dist": "exponential", "mean": service_mean}))
    m.add(Sink("z"))
    m.connect("a", "build"); m.connect("build", "z")
    return m


def measured(mean=1.5, n=400, seed=0):
    rng = np.random.default_rng(seed)
    run = MeasurementRun(source="csv")
    for d in rng.exponential(mean, size=n):
        run.add("build", duration=float(d), wait=float(rng.exponential(0.8)))
    return run


def test_compare_to_measurements_reports_errors_per_metric():
    run = measured()
    r = build(service_mean=1.0).run(duration=20_000, seed=1, warmup=500)
    cmp = compare_to_measurements(r, run)
    assert "components.build.service.mean" in cmp["metrics"]
    m = cmp["metrics"]["components.build.service.mean"]
    assert m["predicted"] == pytest.approx(1.0, rel=0.15)
    assert m["measured"] == pytest.approx(1.5, rel=0.15)
    assert m["error"] == pytest.approx(m["predicted"] - m["measured"])
    assert m["relative_error"] < 0
    assert "components.build.wait.mean" in cmp["metrics"]
    assert "components.build.service.p95" in cmp["metrics"]
    assert cmp["score"] > 0  # mean absolute relative error
    auto = metric_map_for(r, run)
    assert auto["components.build.service.mean"] == ("build", "duration", "mean")


def test_compare_with_explicit_metric_map():
    run = measured()
    r = build().run(duration=5000, seed=1)
    cmp = compare_to_measurements(r, run, metric_map={"components.build.service.p50": ("build", "duration", "p50")})
    assert list(cmp["metrics"]) == ["components.build.service.p50"]


def test_calibrate_recovers_service_time_scale():
    run = measured(mean=1.5)
    res = calibrate(build(service_mean=1.0), run, space={"build.service_time": {"type": "scale", "low": 0.5, "high": 3.0}},
                    config=RunConfig(duration=4000, warmup=200), trials=8, replications=1, method="random", seed=3,
                    parallel=False, metrics=["components.build.service.mean"])
    assert res["best"]["params"]["build.service_time"] == pytest.approx(1.5, abs=0.5)
    assert res["best"]["objective"]["mean"] < 0.3
    calibrated = Model.from_dict(res["model"])
    r = calibrated.run(duration=5000, seed=1)
    assert r.components["build"]["service"]["mean"] == pytest.approx(1.5, rel=0.25)


def test_prediction_record_and_check(tmp_path):
    store = ResultsStore(tmp_path / "s.sqlite")
    model = build()
    r = model.run(duration=5000, seed=1, warmup=100)
    pid = record_prediction(store, "double capacity", model, r, metrics=["components.build.service.mean", "items.req.latency.mean"],
                            notes="expect service unchanged")
    pred = store.get_prediction(pid)
    assert pred["name"] == "double capacity" and pred["metrics"]["components.build.service.mean"] == pytest.approx(1.0, rel=0.1)
    actual = measured(mean=1.0, seed=5)
    check = check_prediction(store, pid, actual)
    assert check["prediction_id"] == pid
    m = check["metrics"]["components.build.service.mean"]
    assert abs(m["relative_error"]) < 0.2
    assert store.get_prediction(pid)["checked"]
    assert store.list_predictions()[0]["id"] == pid
    store.close()
