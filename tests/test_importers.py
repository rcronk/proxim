"""IMP-1..IMP-5: characterization importers and spec proposals."""
import json
from pathlib import Path

import numpy as np
import pytest

from proxim.importers import (MeasurementRun, import_csv, import_github_actions, import_gitlab_ci, import_fio,
                              import_iperf3, import_ping, propose_specs, ImportError_)
from proxim.specs import Spec

FIX = Path(__file__).parent / "fixtures"


def test_csv_import_durations_and_components():
    run = import_csv(FIX / "timing.csv")
    assert run.source == "csv"
    assert set(run.components()) == {"pack", "label"}
    d = run.durations("pack")
    assert d == pytest.approx([12.5, 11.5, 13.2])
    assert run.records[0]["kind"] == "box"
    assert run.summary()["pack"]["duration"]["count"] == 3
    rt = MeasurementRun.from_dict(run.to_dict())
    assert rt.durations("label") == pytest.approx([2.5, 2.6, 2.3])


def test_csv_import_with_duration_column(tmp_path):
    p = tmp_path / "d.csv"
    p.write_text("name,duration_s,wait_s\nbuild,100,5\nbuild,120,7\ntest,50,0\n")
    run = import_csv(p)
    assert run.durations("build") == [100.0, 120.0]
    assert run.waits("build") == [5.0, 7.0]
    with pytest.raises(ImportError_):
        import_csv(tmp_path / "missing.csv")
    bad = tmp_path / "bad.csv"
    bad.write_text("a,b\n1,2\n")
    with pytest.raises(ImportError_):
        import_csv(bad)


def test_github_actions_import_from_json():
    run = import_github_actions(FIX / "github_jobs.json")
    assert run.source == "github_actions"
    # only completed jobs are kept
    assert sorted(run.components()) == ["build", "build/Build", "build/Checkout", "build/Set up job", "build/Upload",
                                        "test", "test/Checkout", "test/Test"]
    assert run.durations("build") == pytest.approx([480.0, 420.0])
    assert run.waits("build") == pytest.approx([30.0, 10.0])
    assert run.durations("test") == pytest.approx([600.0, 540.0])
    assert run.durations("build/Build") == pytest.approx([425.0, 402.0])
    recs = [r for r in run.records if r["component"] == "test"]
    assert {r["attrs"]["conclusion"] for r in recs} == {"success", "failure"}
    assert recs[0]["attrs"]["runner"] == "ubuntu-latest"
    assert run.metadata["jobs"] == 4 and run.metadata["skipped"] == 1


def test_gitlab_import_from_json():
    run = import_gitlab_ci(FIX / "gitlab_jobs.json")
    assert run.source == "gitlab_ci"
    assert run.durations("build") == [360.0, 300.0]
    assert run.waits("build") == [20.0, 5.0]
    assert run.records[0]["attrs"]["runner"] == "shared-runner-1"
    assert run.records[0]["attrs"]["stage"] == "build"


def test_fio_import_builds_latency_distribution():
    run = import_fio(FIX / "fio.json")
    assert run.source == "fio"
    assert "randread/read" in run.components()
    rec = run.summary()["randread/read"]
    assert rec["iops"] == pytest.approx(100000.0)
    assert rec["bandwidth"] == pytest.approx(409600000.0)
    assert rec["queue_depth"] == 32
    samples = run.durations("randread/read")
    assert len(samples) >= 1000
    assert 1e-4 < np.median(samples) < 4e-4  # ~290 us median
    assert np.percentile(samples, 99) > 6e-4


def test_iperf_and_ping_imports():
    run = import_iperf3(FIX / "iperf3.json")
    assert run.source == "iperf3"
    s = run.summary()["link"]
    assert s["bandwidth"] == pytest.approx(937600000.0 / 8)
    assert s["protocol"] == "TCP"
    p = import_ping(FIX / "ping.txt")
    assert p.source == "ping"
    assert p.durations("rtt") == pytest.approx([0.412e-3, 0.388e-3, 0.455e-3, 0.401e-3])


def test_propose_specs_fits_distributions_with_provenance():
    run = import_github_actions(FIX / "github_jobs.json")
    specs, fits = propose_specs(run, prefix="myrepo", author="me")
    by_name = {s.name: s for s in specs}
    assert "myrepo/build" in by_name
    s = by_name["myrepo/build"]
    assert s.type == "Server"
    assert s.provenance.source == "measurement"
    assert s.provenance.measurement_id == run.id
    assert s.provenance.author == "me"
    st = s.params["service_time"]
    assert isinstance(st, dict) and "dist" in st
    assert s.instantiate("b").sample("service_time") > 0
    # fit report (IMP-5)
    f = next(f for f in fits if f["component"] == "build")
    assert f["n"] == 2 and "family" in f and "ks_statistic" in f and "p_value" in f
    # step specs are Step type with a duration
    assert by_name["myrepo/build/Build"].type == "Step"
    assert "duration" in by_name["myrepo/build/Build"].params


def test_propose_specs_for_storage_and_link():
    run = import_fio(FIX / "fio.json")
    specs, fits = propose_specs(run, prefix="lab")
    s = next(s for s in specs if s.name == "lab/randread/read")
    assert s.type == "Server"
    assert s.params["capacity"] == 32
    c = s.instantiate("disk")
    assert 5e-5 < c.sample("service_time") < 1e-2
    run = import_iperf3(FIX / "iperf3.json")
    specs, _ = propose_specs(run, prefix="lab")
    assert specs[0].type == "ProcessorSharingServer"
    assert specs[0].params["rate"] == pytest.approx(937600000.0 / 8)
    assert specs[0].params["work_from"] == "size"


def test_measurement_run_persistence(tmp_path):
    run = import_csv(FIX / "timing.csv")
    p = tmp_path / "run.json"
    run.save(p)
    run2 = MeasurementRun.load(p)
    assert run2.id == run.id and run2.durations("pack") == run.durations("pack")


def test_many_samples_fit_recovers_family():
    rng = np.random.default_rng(0)
    samples = rng.lognormal(5.0, 0.4, size=3000)
    run = MeasurementRun(source="csv")
    for s in samples:
        run.add(component="build", duration=float(s))
    specs, fits = propose_specs(run, prefix="x")
    f = fits[0]
    assert f["family"] in ("lognormal", "gamma", "weibull")
    assert f["p_value"] > 0.01
