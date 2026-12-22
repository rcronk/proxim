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
                                        "test", "test/Checkout", "test/Test", "triggers"]
    # the arrival process is part of the measurement: gaps between distinct runs' created_at (IMP-1)
    assert run.durations("triggers") == pytest.approx([3600.0, 3600.0])
    assert {r["kind"] for r in run.records if r["component"] == "triggers"} == {"arrival"}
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
    assert by_name["myrepo/build/build"].type == "Step"
    assert "duration" in by_name["myrepo/build/build"].params
    # spec names are slugs; the measured name survives in the description
    assert "myrepo/build/set-up-job" in by_name and "Set up job" in by_name["myrepo/build/set-up-job"].description
    # the job's queue wait becomes a Delay spec, the arrival process a Source spec
    w = by_name["myrepo/build-wait"]
    assert w.type == "Delay" and w.instantiate("w").sample("delay") >= 0
    t = by_name["myrepo/triggers"]
    assert t.type == "Source" and t.instantiate("t").sample("interarrival") == pytest.approx(3600.0)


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


def test_github_actions_step_names_are_normalized_across_action_versions():
    jobs = []
    for i, ref in enumerate(["abc123", "def456", "v4"]):
        t0 = f"2026-12-01T1{i}:00:00Z"
        jobs.append({"name": "build", "status": "completed", "conclusion": "success", "run_id": 200 + i,
                     "created_at": t0, "started_at": t0, "completed_at": f"2026-12-01T1{i}:01:00Z",
                     "steps": [{"name": f"Run actions/checkout@{ref}", "started_at": t0, "completed_at": f"2026-12-01T1{i}:00:05Z"},
                               {"name": f"Post Run actions/checkout@{ref}", "started_at": t0, "completed_at": f"2026-12-01T1{i}:00:01Z"},
                               {"name": "Run the test suite", "started_at": t0, "completed_at": f"2026-12-01T1{i}:00:40Z"}]})
    run = import_github_actions(jobs)
    assert sorted(run.components()) == ["build", "build/Run the test suite", "build/actions/checkout",
                                        "build/post actions/checkout", "triggers"]
    assert run.durations("build/actions/checkout") == pytest.approx([5.0, 5.0, 5.0])
    specs, _ = propose_specs(run, prefix="r")
    names = {s.name for s in specs}
    assert "r/build/actions-checkout" in names and "r/build/post-actions-checkout" in names


# --- blktrace (IMP-3) ---------------------------------------------------------
def test_imp3_blktrace_pairs_dispatch_and_completion():
    from proxim.importers import import_blktrace
    run = import_blktrace(FIX / "blkparse.txt")
    assert run.source == "blktrace"
    assert set(run.components()) == {"sda/write", "sda/read", "sda/arrivals"}  # the name comes from the summary block
    assert run.durations("sda/write") == pytest.approx([0.0005, 0.0002])       # D to C: time in the device
    assert run.waits("sda/write") == pytest.approx([0.000049, 0.00001])        # Q to D: the merged request waits from its first bio
    assert run.sizes("sda/write") == pytest.approx([8192, 4096])               # 512-byte sectors
    assert run.durations("sda/read") == pytest.approx([0.00019, 0.0003])
    assert run.sizes("sda/read") == pytest.approx([32768, 4096])
    w = run.extras["sda/write"]
    assert w["queue_depth"] == 2 and w["total_ios"] == 2
    assert w["iops"] == pytest.approx(2 / 0.002) and w["bandwidth"] == pytest.approx(12288 / 0.002)
    assert 0 < w["mean_in_flight"] < 2
    # arrivals are the queue (Q) instants; the flush without a sector range is not an I/O to a location
    assert run.durations("sda/arrivals") == pytest.approx([0.000009, 0.00009, 0.0009, 0.00002])
    md = run.metadata
    assert md["time_base"] == "relative" and md["devices"] == {"8,0": "sda"}
    assert md["merges"] == 1 and md["completions_without_dispatch"] == 1 and md["dispatched_never_completed"] == 1


def test_imp3_blktrace_names_and_errors(tmp_path):
    from proxim.importers import import_blktrace
    text = (FIX / "blkparse.txt").read_text()
    events = "\n".join(l for l in text.splitlines() if l.startswith("  8,0"))
    assert "8,0/write" in import_blktrace(events).components()          # no summary: the device number is the name
    assert "nvme0n1/write" in import_blktrace(events, devices={"8,0": "nvme0n1"}).components()
    with pytest.raises(ImportError_, match="no blkparse event lines"):
        import_blktrace("this is not a trace\nat all\n")
    only_q = "\n".join(l for l in events.splitlines() if "  Q  " in l)
    with pytest.raises(ImportError_, match="issue.*complete"):
        import_blktrace(only_q)
    binary = tmp_path / "sda.blktrace.0"
    binary.write_bytes(b"\x07\x74\x72\x61\x65\x00\x00\x01" * 8)
    with pytest.raises(ImportError_, match="blkparse"):
        import_blktrace(binary)
    with pytest.raises(ImportError_, match="not found"):
        import_blktrace(tmp_path / "missing.txt")


def _synthetic_trace(n=400, depth=4, seed=3):
    """A device with `depth` slots and lognormal service; requests arrive in a Poisson stream."""
    rng = np.random.default_rng(seed)
    t, free, rows, seq = 0.0, [0.0] * depth, [], 0
    for i in range(n):
        t += rng.exponential(0.0004)
        slot = min(range(depth), key=lambda k: free[k])
        d = max(t + 2e-6, free[slot])
        c = d + rng.lognormal(np.log(0.001), 0.4)
        free[slot] = c
        sec = 8 * i
        rows += [(t, "Q", sec), (d, "D", sec), (c, "C", sec)]
    out = []
    for ts, act, sec in sorted(rows):
        seq += 1
        out.append(f"259,0    0 {seq:8d} {ts:14.9f}  77  {act}   R {sec} + 8 [{'0' if act == 'C' else 'fio'}]")
    return "\n".join(out)


def test_imp3_blktrace_proposes_device_wait_and_arrival_specs():
    from proxim.importers import import_blktrace
    run = import_blktrace(_synthetic_trace(), devices={"259,0": "nvme0n1"})
    assert run.extras["nvme0n1/read"]["queue_depth"] == 4
    specs, fits = propose_specs(run, prefix="lab")
    by = {s.name: s for s in specs}
    dev = by["lab/nvme0n1/read"]
    assert dev.type == "Server" and dev.params["capacity"] == 4 and "storage" in dev.tags
    assert 1e-4 < dev.instantiate("disk").sample("service_time") < 2e-2
    assert by["lab/nvme0n1/read-wait"].type == "Delay"                   # Q to D, the scheduler queue
    src = by["lab/nvme0n1/arrivals"]
    assert src.type == "Source" and "profile" not in src.params           # trace time is not time of day
    assert dev.provenance.measurement_id == run.id


def test_imp3_blktrace_cli_and_mcp(tmp_path, capsys):
    from proxim.cli import main
    from proxim.mcp_server import Session
    out = tmp_path / "run.json"
    assert main(["import", "blktrace", str(FIX / "blkparse.txt"), "--device", "8,0=disk0", "--out", str(out), "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert "disk0/write" in d["components"] and d["summary"]["disk0/write"]["queue_depth"] == 2
    assert MeasurementRun.load(out).metadata["devices"] == {"8,0": "disk0"}
    assert main(["import", "fio", str(FIX / "fio.json"), "--device", "8,0=disk0"]) == 2
    assert "--device" in capsys.readouterr().err
    s = Session(store_path=tmp_path / "s.sqlite")
    m = s.import_measurements("blktrace", str(FIX / "blkparse.txt"), options={"devices": {"8,0": "disk0"}})
    assert "disk0/read" in m["components"] and m["metadata"]["merges"] == 1


def test_imp3_blktrace_specs_reproduce_the_traced_queue():
    """Closing the loop on a trace: the proposed arrival and device specs, wired Source -> Server -> Sink, give back
    the queue wait the trace measured (Q to D), which no spec carries: it emerges from the arrivals and the capacity."""
    from proxim.importers import import_blktrace
    from proxim.model import Model
    from proxim.components.basic import Sink
    from proxim.validation import compare_to_measurements
    run = import_blktrace(_synthetic_trace(n=6000, seed=5), devices={"259,0": "nvme0n1"})
    by = {s.name: s for s in propose_specs(run, prefix="lab")[0]}
    m = Model("blk")
    m.add(by["lab/nvme0n1/arrivals"].instantiate("arrivals"))
    m.add(by["lab/nvme0n1/read"].instantiate("nvme0n1/read"))
    m.add(Sink("done"))
    m.connect("arrivals", "nvme0n1/read")
    m.connect("nvme0n1/read", "done")
    r = m.run(duration=6.0, warmup=0.3, seed=1, log_level="off")
    cmp = compare_to_measurements(r, run, {
        "components.nvme0n1/read.service.mean": ("nvme0n1/read", "duration", "mean"),
        "components.nvme0n1/read.wait.mean": ("nvme0n1/read", "wait", "mean"),
        "components.nvme0n1/read.wait.p95": ("nvme0n1/read", "wait", "p95")})["metrics"]
    assert abs(cmp["components.nvme0n1/read.service.mean"]["relative_error"]) < 0.05
    assert abs(cmp["components.nvme0n1/read.wait.mean"]["relative_error"]) < 0.25
    assert abs(cmp["components.nvme0n1/read.wait.p95"]["relative_error"]) < 0.25
