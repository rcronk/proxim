"""VAL-1..VAL-4: compare predictions with measurements, calibrate, track predicted vs actual."""
import json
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


def test_val1_a_near_zero_measured_statistic_does_not_dominate_the_score():
    """Seen on a blktrace import: measured wait p50 2 us against a wait mean of 234 us; the model said 0 and the
    comparison called that -100%, which made a good model score 0.2."""
    from proxim.importers import MeasurementRun
    from proxim.validation import compare_to_measurements
    run = MeasurementRun(source="test")
    for i in range(100):
        run.add("disk", duration=0.001, wait=2e-6 if i < 70 else 8e-4)
    results = {"model": "m", "components": {"disk": {"type": "Server", "service": {"mean": 0.001, "count": 100},
                                                          "wait": {"mean": 2.3e-4, "p50": 0.0, "count": 100}}}}
    cmp = compare_to_measurements(results, run, {"components.disk.wait.p50": ("disk", "wait", "p50"),
                                                 "components.disk.wait.mean": ("disk", "wait", "mean")})
    p50 = cmp["metrics"]["components.disk.wait.p50"]
    assert p50["negligible"] is True and p50["relative_error"] == -1.0
    assert cmp["score"] == pytest.approx(abs(cmp["metrics"]["components.disk.wait.mean"]["relative_error"]))
    assert any("negligible" in w or "left out of the score" in w for w in cmp["warnings"])
    # a real miss on a small statistic still counts: predicted is far from it on the scale of the mean
    results["components"]["disk"]["wait"]["p50"] = 5e-4
    cmp = compare_to_measurements(results, run, {"components.disk.wait.p50": ("disk", "wait", "p50")})
    assert "negligible" not in cmp["metrics"]["components.disk.wait.p50"] and cmp["score"] > 100


def test_val1_names_with_a_slash_match_and_small_wait_percentiles_are_negligible():
    """A model component `sdd_read` is the measured `sdd/read`; and a wait p95 of 3.6 us beside a 153 us service
    is as negligible as its mean."""
    from proxim.validation import metric_map_for
    run = MeasurementRun(source="blktrace")
    for i in range(100):
        run.add("sdd/read", duration=153e-6, wait=2.5e-6 if i < 94 else 3.6e-6)
    results = {"model": "m", "components": {"sdd_read": {"type": "Server", "service": {"mean": 155e-6, "p50": 155e-6, "p95": 156e-6, "count": 100},
                                                         "wait": {"mean": 0.0, "p50": 0.0, "p95": 0.0, "count": 100}}}}
    mm = metric_map_for(results, run)
    assert "components.sdd_read.service.mean" in mm
    cmp = compare_to_measurements(results, run, mm)
    assert cmp["metrics"]["components.sdd_read.wait.p95"]["negligible"] is True and cmp["score"] < 0.03


def test_ana_busy_is_a_count_and_throughput_a_rate():
    from proxim.analysis import metric_dimension
    assert metric_dimension("components.disk.busy.mean") is None
    assert metric_dimension("components.disk.service.mean") == "time"
    assert metric_dimension("components.disk.throughput") == "rate" and metric_dimension("items.io.throughput") == "rate"


def test_val2_calibrate_takes_units_and_measured_facts(tmp_path, capsys):
    """From the cold drive on real captures: `--space host.delay="5 us:60 us"` died in numpy, and IOPS, the thing
    to fit for a closed loop, could not be a target."""
    from proxim.cli import main, _parse_space, _parse_metric_map
    from proxim.optimize import ParamSpec
    from proxim.validation import metric_map_for
    assert ParamSpec("x", "float", "5 us", "60 us").grid()[0] == pytest.approx(5e-6)
    assert _parse_space(["host.delay=5 us:60 us"])["host.delay"]["low"] == pytest.approx(5e-6)
    assert _parse_metric_map(["components.disk.throughput=disk:iops"]) == {"components.disk.throughput": ("disk", "fact", "iops")}
    run = MeasurementRun(source="test")
    for _ in range(50):
        run.add("disk", duration=0.001)
    run.set_extra("disk", iops=800.0, queue_depth=1)
    path = tmp_path / "run.json"
    run.save(path)
    model = tmp_path / "m.yaml"
    model.write_text("""
name: m
components:
  - {name: src, type: Source, params: {interarrival: {dist: exponential, mean: 0.002}, kind: io}}
  - {name: disk, type: Server, params: {service_time: 0.001}}
  - {name: done, type: Sink}
connections:
  - {from: src, to: disk}
  - {from: disk, to: done}
""")
    r = Model.load(model).run(duration=20, seed=1)
    mm = metric_map_for(r, run)
    assert mm["components.disk.throughput"] == ("disk", "fact", "iops")          # matched without being asked
    cmp = compare_to_measurements(r, run, mm)
    assert cmp["metrics"]["components.disk.throughput"]["relative_error"] == pytest.approx(500 / 800 - 1, abs=0.05)
    assert main(["calibrate", str(model), str(path), "--duration", "20", "--trials", "6", "--no-parallel", "--method", "grid",
                 "--space", "src.interarrival=1 ms:2 ms", "--map", "components.disk.throughput=disk:iops",
                 "--format", "json"]) == 0
    best = json.loads(capsys.readouterr().out)["best"]["params"]["src.interarrival"]
    assert best == pytest.approx(0.00125, abs=0.0003)                              # 800 a second
    assert main(["calibrate", str(model), str(path), "--duration", "5", "--space", "src.interarrival=1 ms:2 ms",
                 "--map", "components.disk.throughput=disk:duration:iops"]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err and "disk:iops" in err                          # says how to name a fact


def test_val_compare_and_calibrate_take_the_configuration_that_was_measured(tmp_path, capsys):
    """Modelling proxim's own test suite: the two-worker run could not be compared with, or calibrated against,
    a model whose file says one worker."""
    from proxim.cli import main
    model = tmp_path / "m.yaml"
    model.write_text("""
name: m
components:
  - {name: start, type: Source, params: {count: 8, kind: job}}
  - {name: setup, type: Delay, params: {delay: 1.0}}
  - {name: workers, type: Server, params: {capacity: 1, service_time: 2.0}}
  - {name: done, type: Sink}
connections:
  - {from: start, to: setup}
  - {from: setup, to: workers}
  - {from: workers, to: done}
""")
    meas = tmp_path / "meas.csv"
    meas.write_text("component,duration\ntwo_workers,7.0\n")          # mean latency of 8 jobs on 2 workers after a 2 s setup
    run = tmp_path / "meas.json"
    assert main(["import", "csv", str(meas), "--out", str(run)]) == 0
    capsys.readouterr()
    args = ["--items", "8", "--override", "workers.capacity=2", "--map", "items.job.latency.mean=two_workers:duration:mean"]
    assert main(["compare", str(model), str(run), *args]) == 0
    assert "6 s" in capsys.readouterr().out                             # 1 + mean(2, 2, 4, 4, 6, 6, 8, 8) on two workers
    assert main(["calibrate", str(model), str(run), *args, "--space", "setup.delay=0.5,1,1.5,2,2.5", "--method", "grid",
                 "--no-parallel"]) == 0
    out = capsys.readouterr().out
    assert '"setup.delay": 2' in out
