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
    # the name comes from the summary block; "sda" is the device as a whole (both directions)
    assert set(run.components()) == {"sda", "sda/write", "sda/read", "sda/arrivals"}
    assert run.durations("sda/write") == pytest.approx([0.0005, 0.0002])       # D to C: time in the device
    assert run.waits("sda/write") == pytest.approx([0.000049, 0.00001])        # Q to D: the merged request waits from its first bio
    assert run.sizes("sda/write") == pytest.approx([8192, 4096])               # 512-byte sectors
    assert run.durations("sda/read") == pytest.approx([0.00019, 0.0003])
    assert run.sizes("sda/read") == pytest.approx([32768, 4096])
    w = run.extras["sda/write"]
    assert w["queue_depth"] == 2 and w["total_ios"] == 2
    span = 0.00121 - 0.00005    # the writes' active window: their first issue to their last completion
    assert w["iops"] == pytest.approx(2 / span) and w["bandwidth"] == pytest.approx(12288 / span)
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


# --- blktrace, cold-drive round (2026-12-22) ------------------------------------
def _blk(*rows, dev="8,0"):
    """rows: (time, action, rwbs, 'sector + blocks' or other tail)"""
    return "\n".join(f"  {dev}    0 {i:8d} {t:14.9f}  100  {act}  {rwbs} {tail}" for i, (t, act, rwbs, tail) in enumerate(rows, 1))


def test_imp3_blktrace_front_merge_waits_from_the_first_bio():
    from proxim.importers import import_blktrace
    run = import_blktrace(_blk((0.000, "Q", "W", "1000 + 8 [dd]"), (0.0001, "G", "W", "1000 + 8 [dd]"),
                               (0.002, "Q", "W", "992 + 8 [dd]"), (0.0021, "F", "W", "992 + 8 [dd]"),
                               (0.005, "D", "W", "992 + 16 [dd]"), (0.008, "C", "W", "992 + 16 [0]")))
    assert run.durations("8,0/write") == [0.003] and run.waits("8,0/write") == [0.005]
    assert run.sizes("8,0/write") == [8192] and run.metadata["merges"] == 1


def test_imp3_blktrace_read_and_write_on_one_sector_are_separate_requests():
    from proxim.importers import import_blktrace
    run = import_blktrace(_blk((0.000, "Q", "W", "1000 + 8 [a]"), (0.001, "D", "W", "1000 + 8 [a]"),
                               (0.0015, "Q", "R", "1000 + 8 [b]"), (0.002, "D", "R", "1000 + 8 [b]"),
                               (0.003, "C", "W", "1000 + 8 [0]"), (0.006, "C", "R", "1000 + 8 [0]")))
    assert run.durations("8,0/write") == [0.002] and run.waits("8,0/write") == [0.001]
    assert run.durations("8,0/read") == [0.004] and run.waits("8,0/read") == [0.0005]   # and no float noise
    assert run.metadata["completions_without_dispatch"] == 0
    # two requests of one direction in flight on one sector complete in issue order
    run = import_blktrace(_blk((0.000, "D", "R", "8 + 8 [a]"), (0.001, "D", "R", "8 + 8 [a]"),
                               (0.004, "C", "R", "8 + 8 [0]"), (0.007, "C", "R", "8 + 8 [0]")))
    assert run.durations("8,0/read") == [0.004, 0.006]


def test_imp3_blktrace_requeue_split_partial_error_and_flush():
    from proxim.importers import import_blktrace
    run = import_blktrace(_blk(
        (0.000, "Q", "W", "100 + 8 [a]"), (0.001, "D", "W", "100 + 8 [a]"), (0.002, "R", "W", "100 + 8 [0]"),
        (0.005, "D", "W", "100 + 8 [a]"), (0.006, "C", "W", "100 + 8 [0]"),              # requeued: issued twice
        (0.010, "Q", "R", "200 + 16 [b]"), (0.0101, "X", "R", "200 / 208 [b]"), (0.0102, "Q", "R", "208 + 8 [b]"),
        (0.011, "D", "R", "200 + 8 [b]"), (0.011, "D", "R", "208 + 8 [b]"),               # one I/O split in two
        (0.012, "C", "R", "200 + 8 [0]"), (0.013, "C", "R", "208 + 8 [0]"),
        (0.020, "D", "W", "300 + 16 [a]"), (0.021, "C", "W", "300 + 8 [0]"), (0.023, "C", "W", "308 + 8 [0]"),  # completed in two parts
        (0.030, "D", "R", "400 + 8 [b]"), (0.031, "C", "R", "400 + 8 [-5]"),            # failed
        (0.040, "Q", "FWS", "[jbd2]"), (0.041, "D", "FN", "[jbd2]"), (0.046, "C", "FN", "0 [0]"),
        (0.050, "m", "N", "cfq schedule dispatch")))
    assert run.durations("8,0/write") == [0.001, 0.003]            # second issue to completion; first part to last part
    assert run.waits("8,0/write") == [0.005]                       # queue to the issue that stuck
    assert run.sizes("8,0/write") == [4096, 8192]
    assert run.durations("8,0/read") == [0.001, 0.002]
    assert run.waits("8,0/read") == [0.001, 0.001]                 # the remainder of a split waits from the original Q
    assert run.durations("8,0/arrivals") == [0.01]                 # the split's second Q is not a new arrival
    md = run.metadata
    assert (md["requeues"], md["splits"], md["errors"], md["flushes"]) == (1, 1, 1, 1)
    assert md["completions_without_dispatch"] == 0 and md["dispatched_never_completed"] == 0
    # rates are over the writes' active window (issue at 0.005 to completion at 0.023), not up to the trailing message
    assert run.extras["8,0/write"]["iops"] == pytest.approx(2 / 0.018)


def test_imp3_blktrace_device_mapper_layer_is_not_a_second_arrival_stream():
    from proxim.importers import import_blktrace
    dm = _blk((0.000, "Q", "W", "64 + 8 [a]"), (0.004, "C", "W", "64 + 8 [0]"), dev="253,0")
    sda = _blk((0.0001, "A", "W", "2112 + 8 <- (253,0) 64"), (0.0002, "Q", "W", "2112 + 8 [a]"),
               (0.001, "D", "W", "2112 + 8 [a]"), (0.003, "C", "W", "2112 + 8 [0]"),
               (0.005, "Q", "W", "2120 + 8 [a]"), (0.006, "D", "W", "2120 + 8 [a]"), (0.007, "C", "W", "2120 + 8 [0]"))
    run = import_blktrace(dm + "\n" + sda)
    assert set(run.components()) == {"8,0/write", "8,0/arrivals"}   # one direction: no separate whole-device component
    assert run.metadata["devices_without_dispatch"] == ["253,0"] and run.metadata["completions_without_dispatch"] == 0


def test_imp3_blktrace_whole_device_component_and_shared_capacity():
    from proxim.importers import import_blktrace
    rows, t = [], 0.0
    for i in range(40):
        rw = "R" if i % 4 else "W"
        n = 8 if rw == "R" else 256
        rows += [(t, "Q", rw, f"{i * 512} + {n} [fio]"), (t + 0.0001, "D", rw, f"{i * 512} + {n} [fio]"),
                 (t + 0.0001 + (0.001 if rw == "R" else 0.004), "C", rw, f"{i * 512} + {n} [0]")]
        t += 0.0007
    run = import_blktrace(_blk(*sorted(rows)), devices={"8,0": "sda"})
    assert len(run.durations("sda")) == 40 and run.extras["sda"]["read_fraction"] == pytest.approx(0.75)
    assert run.extras["sda/read"]["shares_device_with"] == ["sda/write"]
    assert run.extras["sda"]["block_size"] == 4096 and run.extras["sda"]["mean_request_bytes"] == pytest.approx(0.75 * 4096 + 0.25 * 131072)
    by = {s.name: s for s in propose_specs(run, prefix="lab")[0]}
    cap = run.extras["sda"]["queue_depth"]
    assert by["lab/sda"].type == "Server" and by["lab/sda"].params["capacity"] == cap
    for name in ("lab/sda/read", "lab/sda/write"):          # each carries the device's capacity: say it is one device
        assert "lab/sda" in by[name].description and "shared" in by[name].description
    assert "already" in by["lab/sda-wait"].description     # a Server with capacity queues by itself
    assert "wait" not in run.summary(compact=True)["sda/arrivals"] and "wait" in run.summary()["sda/arrivals"]      # no all-null wait block for a component without waits


def test_imp3_blktrace_counters_are_shown_and_options_checked(tmp_path, capsys):
    from proxim.cli import main
    from proxim.mcp_server import Session, ToolError
    out = tmp_path / "run.json"
    assert main(["import", "blktrace", str(FIX / "blkparse.txt"), "--out", str(out)]) == 0
    shown = capsys.readouterr().out
    assert "merges: 1" in shown and "completions_without_dispatch: 1" in shown and "flushes: 1" in shown
    assert main(["measurements", str(out)]) == 0
    shown = capsys.readouterr().out
    assert "merges" in shown and "queue_depth" in shown and "iops" in shown
    s = Session(store_path=tmp_path / "s.sqlite")
    with pytest.raises(ToolError, match="devices"):
        s.import_measurements("blktrace", str(FIX / "blkparse.txt"), options={"device": {"8,0": "sda"}})
    mid = s.import_measurements("blktrace", _synthetic_trace(n=300))["measurement_id"]
    short = s.propose_specs(mid, "lab")
    assert len(json.dumps(short)) < 6000 and "create_spec" in short["note"]
    full = s.propose_specs(mid, "lab", full=True)
    assert len(json.dumps(full)) > len(json.dumps(short))
    added = s.propose_specs(mid, "lab", add_to_library=True)
    assert added["added"] == ["lab/259-0/read-wait", "lab/259-0/read", "lab/259-0/arrivals"]
    assert s.get_spec("lab/259-0/read")["type"] == "Server"


# --- blktrace against what real kernels print (2026-12-22) --------------------------
# Line shapes below are taken from blkparse output people posted (mailing lists, Q&A sites, the blktrace guide).

def test_imp3_blktrace_split_without_a_second_q():
    """Older kernels print X and then G/I/D for both halves, with no Q for the remainder."""
    from proxim.importers import import_blktrace
    run = import_blktrace("""
  8,0    0     3090     5.516361551 15201  Q   R 6496256 + 2048 [dd]
  8,0    0     3091     5.516370559 15201  X   R 6496256 / 6497600 [dd]
  8,0    0     3092     5.516374414 15201  G   R 6496256 + 1344 [dd]
  8,0    0     3093     5.516376502 15201  I   R 6496256 + 1344 [dd]
  8,0    0     3094     5.516388293 15201  G   R 6497600 + 704 [dd]
  8,0    0     3095     5.516388891 15201  I   R 6497600 + 704 [dd]
  8,0    0     3096     5.516400193   733  D   R 6496256 + 1344 [kworker/0:1H]
  8,0    0     3097     5.516427886   733  D   R 6497600 + 704 [kworker/0:1H]
  8,0    0     3098     5.521033332     0  C   R 6496256 + 1344 [0]
  8,0    0     3099     5.523001591     0  C   R 6497600 + 704 [0]
""")
    assert run.sizes("8,0/read") == [1344 * 512, 704 * 512]
    assert run.waits("8,0/read") == pytest.approx([0.000038642, 0.000066335])   # both halves wait from the one Q
    assert run.metadata["splits"] == 1


def test_imp3_blktrace_chained_splits_on_a_stacked_device_and_newer_kernels():
    from proxim.importers import import_blktrace
    # NVMe, newer kernel: each X is followed by a Q for the remainder, which is split again
    run = import_blktrace("""
259,0    0    40510     1.298997405 21580  Q   R 99427328 + 1024 [read_simple]
259,0    0    40511     1.298998348 21580  X   R 99427328 / 99427584 [read_simple]
259,0    0    40512     1.298998572 21580  Q   R 99427584 + 768 [read_simple]
259,0    0    40513     1.298998775 21580  G   R 99427328 + 256 [read_simple]
259,0    0    40514     1.298999664 21580  X   R 99427584 / 99427840 [read_simple]
259,0    0    40515     1.298999882 21580  Q   R 99427840 + 512 [read_simple]
259,0    0    40516     1.299000060 21580  G   R 99427584 + 256 [read_simple]
259,0    0    40517     1.299001737 21580  D  RS 99427328 + 256 [read_simple]
259,0    0    40521     1.299004179 21580  D  RS 99427584 + 256 [read_simple]
259,0    0    40530     1.299104179     0  C  RS 99427328 + 256 [0]
259,0    0    40531     1.299204179     0  C  RS 99427584 + 256 [0]
259,0    0    40532     1.300004179 21580  Q   R 99999999 + 8 [read_simple]
""")
    assert run.waits("259,0/read") == pytest.approx([0.000004332, 0.000006774])    # both from the first Q
    assert run.durations("259,0/arrivals") == pytest.approx([0.001006774])         # one I/O, then the next
    assert run.metadata["splits"] == 2


def test_imp3_blktrace_flush_sequence_passthrough_and_summary_names():
    """A write with FUA/flush: the data completes, a flush is issued, and a last completion carries the sector
    with no size. SCSI passthrough commands carry a byte count, not a sector range."""
    from proxim.importers import import_blktrace
    run = import_blktrace("""
  8,0    0      463    87.352971230   267  Q FWFS 327649536 + 8 [jbd2/sda5-8]
  8,0    0      466    87.353032349   267  D  FN [jbd2/sda5-8]
  8,0    1      417    87.373874043  2456  C  FN 0 [0]
  8,0    1      418    87.373908114  2456  D  WS 327649536 + 8 [sakura]
  8,0    1      419    87.374374261  2456  C  WS 327649536 + 8 [0]
  8,0    1      420    87.374400718  2456  D  FN [sakura]
  8,0    1      421    87.393527020     0  C  FN 0 [0]
  8,0    1      422    87.393550552     0  C  WS 327649536 [0]
  8,0    0        1    87.400000000 35201  D   R 36 [sdparm]
  8,0    0        2    87.400018712    12  C   R [0]
  8,0    2        7    87.400100000 13354  D   R 8256 [(null)]
  8,0    2        8    87.400116277    24  C   R [65415]
  8,0    1      915    87.500000000     0 UT   N [swapper] 18
CPU1 (sda):
 Reads Queued:           0,        0KiB\t Writes Queued:           1,        4KiB
Throughput (R/W): 0KiB/s / 0KiB/s
Events (sda): 13 entries
Skips: 0 forward (0 -   0.0%)
""")
    assert set(run.components()) == {"sda/write", "sda/flush"}                # named by the Events header
    assert run.durations("sda/flush") == pytest.approx([0.020841694, 0.019126302])
    assert run.durations("sda/write") == pytest.approx([0.000466147])
    assert run.waits("sda/write") == pytest.approx([0.020936884])           # it waited for its preflush
    md = run.metadata
    assert md["flushes"] == 2 and md["passthrough"] == 2 and md["errors"] == 0
    assert md["completions_without_dispatch"] == 0                          # the size-less last completion is not an orphan
    assert md["lines_skipped"] == 0


def test_imp3_blktrace_never_crashes_on_spliced_traces():
    """Two captures pasted together restart the clock; sorted by time they interleave. Wrong input, but no crash."""
    from proxim.importers import import_blktrace
    one = _blk((0.000, "D", "W", "300 + 16 [a]"), (0.001, "C", "W", "300 + 8 [0]"), (0.002, "R", "W", "300 + 16 [0]"),
               (0.003, "C", "W", "308 + 8 [0]"), (0.004, "D", "R", "8 + 8 [a]"), (0.005, "C", "R", "8 + 8 [0]"))
    run = import_blktrace(one + "\n" + one)
    assert run.durations("8,0/read")
    with pytest.raises(ImportError_, match="stacked"):
        import_blktrace(_blk((0.0, "Q", "W", "64 + 8 [a]"), (0.004, "C", "W", "64 [0]"), dev="9,0"))   # md: Q and C only


def test_imp3_blktrace_process_filter_isolates_a_workload(tmp_path, capsys):
    """Seen on a real capture: a QD1 fio run shared the disk with journal and writeback bursts, which put 266
    requests in the device at once and long writes in the latency tail. `processes` keeps one workload's requests."""
    from proxim.importers import import_blktrace
    from proxim.cli import main
    from proxim.mcp_server import Session
    rows = []
    for i in range(20):                                   # fio: one read at a time, 1 ms apart
        t = i * 0.001
        rows += [(t, "Q", "R", f"{1000 + 8 * i} + 8 [fio]"), (t + 0.00001, "D", "R", f"{1000 + 8 * i} + 8 [fio]"),
                 (t + 0.0002, "C", "R", f"{1000 + 8 * i} + 8 [0]")]
    for j in range(6):                                    # a writeback burst: six long writes at once, issued by a kworker
        rows += [(0.0051 + j * 1e-6, "Q", "W", f"{900000 + 512 * j} + 512 [jbd2/sdd-8]"),
                 (0.0052 + j * 1e-6, "D", "W", f"{900000 + 512 * j} + 512 [kworker/3:1H]"),
                 (0.0152 + j * 1e-6, "C", "W", f"{900000 + 512 * j} + 512 [0]")]
    text = _blk(*sorted(rows))
    everything = import_blktrace(text)
    assert everything.extras["8,0"]["queue_depth"] >= 6 and len(everything.durations("8,0/write")) == 6
    assert everything.metadata["processes_seen"] == {"fio": 20, "jbd2/sdd-8": 6}       # by who queued the request
    run = import_blktrace(text, processes=["fio"])
    assert set(run.components()) == {"8,0/read", "8,0/arrivals"}
    e = run.extras["8,0/read"]
    assert e["queue_depth"] == 1 and e["device_peak_in_flight"] >= 6 and e["total_ios"] == 20
    assert len(run.durations("8,0/arrivals")) == 19
    assert run.metadata["processes"] == ["fio"] and run.metadata["requests_of_other_processes"] == 6
    assert len(import_blktrace(text, processes=["jbd2/*"]).durations("8,0/write")) == 6   # shell-style patterns
    with pytest.raises(ImportError_, match="fio, jbd2/sdd-8"):
        import_blktrace(text, processes=["dd"])                                         # names what is there
    trace = tmp_path / "t.txt"
    trace.write_text(text)
    assert main(["import", "blktrace", str(trace), "--process", "fio", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["8,0/read"]["queue_depth"] == 1
    assert main(["import", "fio", str(FIX / "fio.json"), "--process", "fio"]) == 2
    capsys.readouterr()
    s = Session(store_path=tmp_path / "s.sqlite")
    m = s.import_measurements("blktrace", str(trace), options={"processes": ["fio"]})
    assert m["components"] == ["8,0/read", "8,0/arrivals"]


def test_imp3_blktrace_reads_a_capture_from_a_real_device():
    """tests/fixtures/blkparse_real.txt: the first 400 requests of a 2026-12-22 capture of a WSL2 virtual disk
    (kernel 6.18, blktrace 2.0.0) under `fio --rw=randrw --rwmixread=70 --bs=4k --iodepth=8 --direct=1`, other
    processes' lines removed. On the whole capture the importer's request counts equalled fio's own to the request
    (134,669 reads, 57,599 writes) and the kept requests peaked at fio's queue depth of 8."""
    from proxim.importers import import_blktrace
    run = import_blktrace(FIX / "blkparse_real.txt", processes=["fio"])
    assert set(run.components()) == {"sdd", "sdd/read", "sdd/write", "sdd/arrivals"}
    assert len(run.durations("sdd")) == 400 and run.extras["sdd"]["queue_depth"] == 8
    assert 0.6 < run.extras["sdd"]["read_fraction"] < 0.8
    assert 60e-6 < np.median(run.durations("sdd/read")) < 300e-6 and max(run.waits("sdd")) < 1e-3
    md = run.metadata
    assert md["completions_without_dispatch"] == 0 and md["dispatched_never_completed"] == 0 and md["lines_skipped"] == 0
    assert md["processes_seen"] == {"fio": 400} and md["devices"] == {"8,48": "sdd"}


def test_val1_block_layer_wait_is_negligible_beside_the_service_time():
    """On the real capture the queue-to-issue time was a steady 2.5 us in front of a 150 us read; a model with no
    queueing says 0, and that is not a 100% miss."""
    from proxim.validation import compare_to_measurements
    run = MeasurementRun(source="test")
    for i in range(50):
        run.add("disk", duration=150e-6, wait=2.5e-6)
    results = {"model": "m", "components": {"disk": {"type": "Server", "service": {"mean": 152e-6, "count": 50},
                                                     "wait": {"mean": 0.0, "count": 50}}}}
    cmp = compare_to_measurements(results, run, {"components.disk.wait.mean": ("disk", "wait", "mean"),
                                                 "components.disk.service.mean": ("disk", "duration", "mean")})
    assert cmp["metrics"]["components.disk.wait.mean"]["negligible"] is True and cmp["score"] < 0.02


# --- cold-drive on the real captures (2026-12-22) -----------------------------------
def test_imp5_proposed_spec_reproduces_a_large_sample_with_an_outlier():
    """Real capture: 26,005 reads around 129 us and a few at 60 ms. Fifty equal-width bins put 25,987 of them in one
    bin 1.2 ms wide, and the proposed spec's mean was 711 us (+450%)."""
    from proxim.distributions import from_spec
    rng = np.random.default_rng(1)
    x = np.concatenate([rng.lognormal(np.log(125e-6), 0.25, 26000), [0.004, 0.012, 0.031, 0.062]])
    run = MeasurementRun(source="test")
    for v in x:
        run.add("disk", duration=float(v))
    specs, fits = propose_specs(run, prefix="lab")
    d = from_spec(specs[0].params["service_time"], "time")
    draws = np.array([d.sample(np.random.default_rng(i)) for i in range(4000)])
    assert np.mean(draws) == pytest.approx(np.mean(x), rel=0.08)
    assert np.median(draws) == pytest.approx(np.median(x), rel=0.03)
    assert np.percentile(draws, 95) == pytest.approx(np.percentile(x, 95), rel=0.05)
    check = fits[0]["check"]                                   # the proposal is checked against its own samples
    assert abs(check["mean"]) < 0.02 and abs(check["p50"]) < 0.02 and abs(check["p95"]) < 0.03
    assert len(specs[0].params["service_time"].get("samples", [])) <= 2000


def test_imp3_blktrace_rates_cover_the_active_window_not_the_whole_trace():
    """A capture starts before the workload and ends after it; real ones read 15-20% low on IOPS for that."""
    from proxim.importers import import_blktrace
    rows = [(0.0, "Q", "W", "5000 + 8 [jbd2]"), (0.0001, "D", "W", "5000 + 8 [jbd2]"), (0.0002, "C", "W", "5000 + 8 [0]")]
    for i in range(100):                                  # fio runs from t = 1 s to t = 2 s, one request at a time
        t = 1.0 + i * 0.01
        rows += [(t, "Q", "R", f"{100 + 8 * i} + 8 [fio]"), (t + 0.001, "D", "R", f"{100 + 8 * i} + 8 [fio]"),
                 (t + 0.01, "C", "R", f"{100 + 8 * i} + 8 [0]")]
    rows += [(5.0, "Q", "W", "6000 + 8 [jbd2]"), (5.0001, "D", "W", "6000 + 8 [jbd2]"), (5.0002, "C", "W", "6000 + 8 [0]")]
    e = import_blktrace(_blk(*rows), processes=["fio"]).extras["8,0/read"]
    assert e["iops"] == pytest.approx(100.0) and e["window"] == pytest.approx([1.0, 2.0])
    assert e["mean_in_flight"] == pytest.approx(0.9, abs=0.01)


def test_imp3_blktrace_rate_ignores_stray_requests_but_keeps_a_slow_start():
    from proxim.importers import import_blktrace
    def trace(times):
        rows = []
        for i, t in enumerate(times):
            rows += [(t, "D", "R", f"{100 + 8 * i} + 8 [fio]"), (t + 0.0005, "C", "R", f"{100 + 8 * i} + 8 [0]")]
        return _blk(*sorted(rows))
    steady = [1.0 + i * 0.001 for i in range(1000)]                      # 1000 a second for a second
    e = import_blktrace(trace([0.1, 0.1004] + steady + [3.0])).extras["8,0/read"]   # two layout reads, one late straggler
    assert e["iops"] == pytest.approx(1000, rel=0.01) and e["window"][0] > 0.9 and e["window"][1] < 2.1
    slow = [1.0 + i * 0.01 for i in range(50)] + [1.5 + i * 0.001 for i in range(1000)]   # a slow first half second
    e = import_blktrace(trace(slow)).extras["8,0/read"]
    assert e["iops"] == pytest.approx(1050 / 1.5, rel=0.01)              # the average over the whole run, as fio reports


def test_imp3_fsync_and_flush_are_timed():
    """A job that fsyncs spends most of its time there (real capture: 1412 fsyncs at 1.8 ms, 2.5 s of a 4 s run);
    neither importer showed it."""
    from proxim.importers import import_blktrace
    run = import_blktrace("""
  8,48   9      146     0.653889637  1672  Q FWFSM 1092163152 + 8 [jbd2/sdd-8]
  8,48   9      147     0.653890398  1672  G FWFSM 1092163152 + 8 [jbd2/sdd-8]
  8,48   9      148     0.653899626   265  D  FN [kworker/9:1H]
  8,48   3        2     0.713614947     0  C  FN 0 [0]
  8,48   3        3     0.713650000   265  D WFSM 1092163152 + 8 [kworker/3:1H]
  8,48   3        4     0.713900000     0  C WFSM 1092163152 + 8 [0]
  8,48   3        5     0.713910000   265  D  FN [kworker/3:1H]
  8,48   3        6     0.714410000     0  C  FN 0 [0]
  8,48   3        7     0.714420000     0  C WFSM 1092163152 [0]
""", processes=["fio"] if False else None)
    assert run.durations("8,48/flush") == pytest.approx([0.059715321, 0.0005])
    assert run.metadata["flushes"] == 2 and run.extras["8,48/flush"]["total_ios"] == 2
    assert "queue_depth" not in run.extras["8,48/flush"]
    data = json.loads((FIX / "fio.json").read_text())
    job = data["jobs"][0]
    job["sync"] = {"total_ios": 1412, "lat_ns": {"min": 834905, "max": 297512938, "mean": 1792065.99, "N": 1412,
                                                 "percentile": {"1.000000": 872448, "50.000000": 1056768, "99.000000": 9764864}}}
    f = import_fio(data)
    name = job["jobname"] + "/sync"
    assert name in f.components() and f.extras[name]["total_ios"] == 1412
    assert f.extras[name]["latency_mean"] == pytest.approx(0.001792066) and "queue_depth" not in f.extras[name]
    assert 0.9e-3 < np.median(f.durations(name)) < 1.2e-3
    spec = next(s for s in propose_specs(f, prefix="lab")[0] if s.name.endswith("/sync"))
    assert spec.type == "Server" and "capacity" not in spec.params


def test_imp_capacity_is_named_for_what_it_is():
    from proxim.importers import import_blktrace
    f = import_fio(FIX / "fio.json")
    assert f.extras["randread/read"]["configured_iodepth"] == 32
    spec = next(s for s in propose_specs(f, prefix="lab")[0] if s.name == "lab/randread/read")
    assert "configured iodepth" in spec.description and "not a measured limit" in spec.description
    b = import_blktrace(_synthetic_trace(n=300))
    assert b.extras["259,0/read"]["peak_in_flight"] == b.extras["259,0/read"]["queue_depth"]
    spec = next(s for s in propose_specs(b, prefix="lab")[0] if s.name == "lab/259-0/read")
    assert "most requests the device held at once" in spec.description and "not the device's limit" in spec.description


def test_imp_time_outside_the_device_and_stable_ids(tmp_path, capsys):
    """fio's latency is 13 to 44 us above the time the block layer saw on the real captures; that path above the
    device is what a device-only closed-loop model is missing (it read 17% high at depth 16)."""
    from proxim.importers import import_blktrace, time_outside_device
    from proxim.cli import main
    from proxim.mcp_server import Session
    rows = []
    for i in range(50):
        t = i * 0.001
        rows += [(t, "Q", "R", f"{100 + 8 * i} + 8 [fio]"), (t + 2e-6, "D", "R", f"{100 + 8 * i} + 8 [fio]"),
                 (t + 132e-6, "C", "R", f"{100 + 8 * i} + 8 [0]")]
    trace = tmp_path / "t.txt"
    trace.write_text(_blk(*rows))
    blk = import_blktrace(trace)
    fio = MeasurementRun(source="fio")
    for _ in range(50):
        fio.add("job/read", duration=152e-6, kind="io")
    fio.set_extra("job/read", latency_mean=152e-6, iops=1000.0)
    rows_out = time_outside_device(blk, fio)
    assert rows_out[0]["direction"] == "read" and rows_out[0]["outside"] == pytest.approx(20e-6, rel=0.02)
    blk.save(tmp_path / "blk.json")
    fio.save(tmp_path / "fio.json")
    assert main(["measurements", str(tmp_path / "blk.json"), "--fio", str(tmp_path / "fio.json")]) == 0
    out = capsys.readouterr().out
    assert "outside the device" in out and "20 us" in out and "Delay" in out
    # the same file imports to the same measurement id, from the CLI and from MCP
    assert main(["import", "blktrace", str(trace), "--format", "json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert main(["import", "blktrace", str(trace)]) == 0
    shown = capsys.readouterr().out
    assert first["id"] in shown and "0.00013" in shown and "0.00013000000" not in shown      # short floats
    s = Session(store_path=tmp_path / "s.sqlite")
    m = s.import_measurements("blktrace", str(trace))
    assert m["measurement_id"] == first["id"]
    f = s.import_measurements("json", str(tmp_path / "fio.json"))
    d = s.describe_measurements(m["measurement_id"], fio_measurement_id=f["measurement_id"])
    assert d["time_outside_device"][0]["outside"] == pytest.approx(20e-6, rel=0.02)


def test_imp_a_startup_burst_of_page_ins_is_outside_the_job():
    """Seen on the depth sweep: fio pages itself in with a burst of readahead reads, then pauses, then runs its job.
    The burst stretched the rate window (IOPS 13% under fio's) and made a depth-1 job look like depth 11."""
    from proxim.importers import import_blktrace
    rows = []
    for j in range(12):                                   # twelve readahead reads in the device together
        rows += [(0.0100 + j * 1e-6, "Q", "RA", f"{500000 + 64 * j} + 64 [fio]"),
                 (0.0101 + j * 1e-6, "D", "RA", f"{500000 + 64 * j} + 64 [fio]"),
                 (0.0110 + j * 1e-6, "C", "RA", f"{500000 + 64 * j} + 64 [0]")]
    for i in range(2000):                                 # the job, 0.3 s later: one read at a time, 1 ms apart
        t = 0.3 + i * 0.001
        rows += [(t, "Q", "R", f"{1000 + 8 * i} + 8 [fio]"), (t + 0.00001, "D", "R", f"{1000 + 8 * i} + 8 [fio]"),
                 (t + 0.0002, "C", "R", f"{1000 + 8 * i} + 8 [0]")]
    e = import_blktrace(_blk(*sorted(rows)), processes=["fio"]).extras["8,0/read"]
    assert e["iops"] == pytest.approx(1000, rel=0.01)
    assert e["queue_depth"] == 1 and e["peak_in_flight"] == 12 and e["total_ios"] == 2012
    assert e["outside_window"] == 12


def test_imp_condensing_a_long_sample_keeps_its_mean():
    """11,419 heavy-tailed samples condensed to 2,000 came out 4% high: the groups were 6 and 5 long, the long ones
    at the small end."""
    import numpy as np
    from proxim.importers.propose import _empirical_spec
    rng = np.random.default_rng(3)
    x = np.concatenate([rng.normal(120e-6, 5e-6, 11000), rng.uniform(1e-3, 2.4e-3, 419)])
    s = np.array(_empirical_spec(x)["samples"])
    assert len(s) == 2000 and s.mean() == pytest.approx(x.mean(), rel=1e-9)
    assert np.percentile(s, 95) == pytest.approx(np.percentile(x, 95), rel=0.02)


def test_imp_fio_samples_have_fios_own_mean_and_percentiles():
    """Samples rebuilt from fio's percentiles ran 9% over fio's exact mean (a straight line through a long tail)."""
    import numpy as np
    raw = json.loads((FIX / "fio.json").read_text())
    f = import_fio(FIX / "fio.json")
    for comp in f.components():
        e = f.extras[comp]
        if not e.get("latency_mean") or comp.endswith("/sync"):
            continue
        d = np.array(f.durations(comp))
        assert d.mean() == pytest.approx(e["latency_mean"], rel=0.005)
        job = next(j for j in raw["jobs"] if j["jobname"] == comp.split("/")[0])
        pct = (job[comp.split("/")[1]].get("clat_ns") or {}).get("percentile") or {}
        if "50.000000" in pct:
            assert np.percentile(d, 50) == pytest.approx(pct["50.000000"] * 1e-9, rel=0.03)


def test_imp_time_outside_per_pass_and_mismatched_runs(capsys):
    from proxim.importers import import_blktrace, time_outside_device
    rows = []
    for i in range(400):                                  # one read at a time, 1 ms apart, 130 us in the device
        t = i * 0.001
        rows += [(t, "Q", "R", f"{1000 + 8 * i} + 8 [fio]"), (t + 0.00001, "D", "R", f"{1000 + 8 * i} + 8 [fio]"),
                 (t + 0.00014, "C", "R", f"{1000 + 8 * i} + 8 [0]")]
    blk = import_blktrace(_blk(*sorted(rows)))
    def fio(iops):
        return import_fio({"jobs": [{"jobname": "j", "job options": {"iodepth": "1", "rw": "randread"}, "read": {
            "total_ios": 400, "iops": iops, "clat_ns": {"mean": 160000, "min": 150000, "max": 170000,
                                                        "percentile": {"50.000000": 160000}}}}]})
    row = time_outside_device(blk, fio(1000.0))[0]
    assert row["pass_time"] == pytest.approx(0.001) and row["outside_per_pass"] == pytest.approx(0.001 - 0.00014, rel=0.01)
    assert "mismatch" not in row
    assert "do not look like the same job" in time_outside_device(blk, fio(5000.0))[0]["mismatch"]


def test_cli_types_say_what_is_required_and_metrics_take_overrides(tmp_path, capsys):
    from proxim.cli import main
    assert main(["types", "-v"]) == 0
    out = capsys.readouterr().out
    assert "interarrival: quantity/time required" in out and "connected as <name>.<input>" in out
    model = tmp_path / "m.yaml"
    model.write_text("""
name: m
components:
  - {name: src, type: Source, params: {interarrival: 1.0}}
  - {name: work, type: Server, params: {service_time: 0.1}}
  - {name: done, type: Sink}
connections:
  - {from: src, to: work}
  - {from: work, to: done}
""")
    assert main(["metrics", str(model), "--duration", "50", "--override", "work.capacity=3", "--filter", "work.capacity"]) == 0
    assert "| 3 " in capsys.readouterr().out


def _depth_run(depth, mean, n=600, name="dev/read"):
    """A blktrace-like run: n requests of about `mean` in the device with `depth` of them in flight."""
    import numpy as np
    from proxim.importers.base import MeasurementRun
    rng = np.random.default_rng(depth)
    run = MeasurementRun(source="blktrace", metadata={"time_base": "relative"})
    d = rng.gamma(20, mean / 20, n)
    for i, x in enumerate(d):
        run.add(name, duration=float(x), wait=1e-6, start=i * 1e-4, end=i * 1e-4 + float(x), kind="io")
    run.set_extra(name, queue_depth=depth, peak_in_flight=depth, mean_in_flight=0.9 * depth, iops=0.9 * depth / d.mean(),
                  total_ios=n, window=[0.0, 1e9])
    return run.use_content_id()


def test_imp_a_depth_sweep_gives_a_load_dependent_device(tmp_path, capsys):
    """Open question closed with the real sweep: several captures of one device at different depths give one Server
    whose service time grows with the number in flight, since one capture shows only what its workload reached."""
    from proxim.importers import propose_load_curve
    from proxim.model import Model
    from proxim.cli import main
    from proxim.mcp_server import Session
    truth = lambda busy: 100e-6 * (1 + 0.05 * max(0.0, busy - 4))
    runs = [_depth_run(q, truth(0.9 * q)) for q in (1, 2, 4, 8, 16, 32)]
    spec, report = propose_load_curve(runs, prefix="lab")
    assert spec.type == "Server" and spec.params["capacity"] == 32
    assert "state.busy" in spec.params["load_factor"]["expr"]
    assert report["slope"] == pytest.approx(0.05, rel=0.15) and report["knee"] == pytest.approx(4, abs=1.5)
    assert max(abs(p["relative_error"]) for p in report["points"]) < 0.05
    assert report["base_depth"] == 1 and len(report["points"]) == 6
    # the spec, in a closed loop of 24 (a depth it never saw), gives the device time the truth has there
    m = Model("loop")
    from proxim.components.basic import Source, Server
    from proxim.components.routing import Merge
    m.add(Source("req", interarrival=0.0, count=24, first_at_start=True))
    m.add(Merge("again", inputs=["new", "back"]))
    m.add(Server("disk", **spec.params))
    m.connect("req", "again.new"); m.connect("again", "disk"); m.connect("disk", "again.back")
    r = m.run(duration=0.5, warmup=0.05, seed=1)
    assert r.components["disk"]["service"]["mean"] == pytest.approx(truth(24), rel=0.08)
    # too few depths, or runs that are not of a device, are refused in words
    with pytest.raises(Exception, match="at least three"):
        propose_load_curve(runs[:2], prefix="lab")
    # CLI and MCP
    paths = []
    for q, run in zip((1, 2, 4, 8, 16, 32), runs):
        p = tmp_path / f"d{q}.json"; run.save(p); paths.append(str(p))
    assert main(["propose", paths[0], "--prefix", "lab", "--sweep", *paths[1:]]) == 0
    out = capsys.readouterr().out
    assert "load_factor" in out and "state.busy" in out and "lab/dev/read-under-load" in out
    # --sweep given first takes every run: the first of them is then the run the specs come from
    assert main(["propose", "--sweep", *paths, "--prefix", "lab"]) == 0
    io = capsys.readouterr()
    assert io.out == out and "specs come from the first run" in io.err
    assert main(["propose", "--prefix", "lab"]) == 2 and "needs a measurement run" in capsys.readouterr().err
    s = Session()
    ids = [s.import_measurements("json", p)["measurement_id"] for p in paths]
    got = s.propose_specs(ids[0], "lab", sweep_measurement_ids=ids[1:])
    assert any(x["name"] == "lab/dev/read-under-load" for x in got["specs"]) and got["load_curve"]["points"]


def test_imp_a_handful_of_samples_is_not_fitted_a_shape():
    """Two flush requests were proposed as a uniform distribution between them."""
    from proxim.importers.base import MeasurementRun
    run = MeasurementRun(source="csv")
    for d in (0.00029, 0.00129):
        run.add("flush", duration=d)
    specs, fits = propose_specs(run, prefix="lab")
    assert specs[0].params["service_time"] == {"dist": "empirical", "samples": [0.00029, 0.00129]}
    assert "too few to fit a shape" in fits[0]["note"]


def _fio_at(depth, iops, lat_ns=160000, name="job"):
    return import_fio({"jobs": [{"jobname": name, "job options": {"iodepth": str(depth), "rw": "randread"}, "read": {
        "total_ios": 4000, "iops": iops, "clat_ns": {"mean": lat_ns, "min": lat_ns * 0.9, "max": lat_ns * 1.2,
                                                     "percentile": {"50.000000": lat_ns}}}}]}).use_content_id()


def test_imp_a_sweep_with_fio_runs_gives_the_delay_for_any_depth(tmp_path, capsys):
    """Cold drive on --sweep: a fio import among the captures was fitted as if it were time in the device, and
    nothing said what Delay to use at a depth that was not measured."""
    from proxim.importers import propose_load_curve
    from proxim.cli import main
    truth = lambda busy: 100e-6 * (1 + 0.05 * max(0.0, busy - 4))
    depths = (1, 4, 16, 32)
    blk = [_depth_run(q, truth(0.9 * q), name=f"cap{q}/read") for q in depths]
    fio = [_fio_at(q, q / (float(sum(b.durations(f"cap{q}/read")) / 600) + 1e-6 + 20e-6 + 0.5e-6 * q)) for q, b in zip(depths, blk)]
    spec, report = propose_load_curve(blk + fio, prefix="lab")
    assert report["slope"] == pytest.approx(0.05, rel=0.15)                # fio's latency is not a point on the curve
    assert [p["depth"] for p in report["points"]] == [1, 4, 16, 32]
    out = report["outside"]
    assert out["intercept"] == pytest.approx(20e-6, rel=0.02) and out["per_request"] == pytest.approx(0.5e-6, rel=0.05)
    assert "Delay" in out["note"] and len(out["points"]) == 4
    assert spec.name == "lab/read-under-load"                              # the captures' names differ: none is used
    # fio runs alone are fio's latency, and the proposal says so
    only = [_fio_at(q, 1000.0 * q, lat_ns=1e9 * truth(q)) for q in depths]
    spec2, rep2 = propose_load_curve(only, prefix="lab")
    assert "fio's completion latency" in spec2.description and "outside" not in rep2
    # a fio run records the time of one pass, to compare a closed loop's cycle against
    assert fio[1].extras["job/read"]["pass_time"] == pytest.approx(4 / fio[1].extras["job/read"]["iops"])
    # CLI: a missing file is an error in words
    p = tmp_path / "b.json"; blk[0].save(p)
    assert main(["propose", str(p), "--prefix", "x", "--sweep", str(tmp_path / "nope.json")]) == 2
    assert "no such measurement run" in capsys.readouterr().err.lower()


def test_cmp_a_fixed_population_needs_no_interarrival():
    from proxim.model import Model
    m = Model.from_yaml("""
name: loop
components:
  - {name: requests, type: Source, params: {count: 4}}
  - {name: loop, type: Merge, params: {inputs: [new, back]}}
  - {name: disk, type: Server, params: {capacity: 4, service_time: 0.001}}
connections:
  - {from: requests, to: loop.new}
  - {from: loop, to: disk}
  - {from: disk, to: loop.back}
""")
    r = m.run(duration=1, warmup=0.1, seed=1)
    assert r.components["disk"]["throughput"] == pytest.approx(4000, rel=0.01)


def test_imp_a_sweep_picks_the_form_that_predicts_a_left_out_depth_better():
    """Decided with the user 2026-12-22: besides a straight line past a knee, fit a slowdown that levels off, and
    keep whichever predicts each capture better from the others."""
    import math
    from proxim.importers import propose_load_curve
    depths = (1, 2, 4, 8, 16, 32, 64, 128)
    level = lambda busy: 100e-6 * (1 + 1.5 * (1 - math.exp(-max(0.0, busy - 2) / 12)))
    spec, rep = propose_load_curve([_depth_run(q, level(0.9 * q)) for q in depths], prefix="lab")
    assert rep["form"] == "saturating" and "exp(" in spec.params["load_factor"]["expr"]
    assert rep["rise"] == pytest.approx(1.5, rel=0.2) and max(abs(p["relative_error"]) for p in rep["points"]) < 0.05
    assert rep["forms"]["saturating"]["left_out_error"] < rep["forms"]["linear"]["left_out_error"]
    assert "levels off" in rep["note"]
    line = lambda busy: 100e-6 * (1 + 0.05 * max(0.0, busy - 4))
    spec, rep = propose_load_curve([_depth_run(q, line(0.9 * q)) for q in depths], prefix="lab")
    assert rep["form"] == "linear" and "exp(" not in spec.params["load_factor"]["expr"]
    assert rep["slope"] == pytest.approx(0.05, rel=0.15)
    # three depths cannot tell the forms apart: the line, and the report says why
    spec, rep = propose_load_curve([_depth_run(q, level(0.9 * q)) for q in (1, 8, 64)], prefix="lab")
    assert rep["form"] == "linear" and "saturating" not in rep["forms"]


def test_imp_csv_rows_of_kind_step_become_step_specs(tmp_path):
    """Modelling proxim's own test suite: per-file timings from a CSV, marked kind=step, were proposed as Servers,
    which a Pipeline step cannot name."""
    from proxim.importers import import_csv
    p = tmp_path / "t.csv"
    p.write_text("component,duration,kind\ntest_a,1.9,step\ntest_a,2.1,step\ntest_b,0.5,step\nrunner,3.0,\n")
    specs, _ = propose_specs(import_csv(p), prefix="suite")
    by = {s.name: s for s in specs}
    assert by["suite/test-a"].type == "Step" and by["suite/test-a"].params["duration"]["samples"] == [1.9, 2.1]
    assert by["suite/test-b"].type == "Step" and by["suite/runner"].type == "Server"


def test_imp_an_unnamed_blktrace_device_is_pointed_out(tmp_path, capsys):
    """Cold drive on the real captures: without --device the components carry the trace file's name, and a later
    `compare` against a model needs --map. The import says so, and how to name the device."""
    from proxim.cli import main
    assert main(["import", "blktrace", str(FIX / "blkparse.txt"), "--format", "json"]) == 0
    io = capsys.readouterr()
    num, name = next(iter(json.loads(io.out)["metadata"]["devices"].items()))
    assert f"device {num} is called {name!r}" in io.err and f"--device {num}=NAME" in io.err
    assert main(["import", "blktrace", str(FIX / "blkparse.txt"), "--device", f"{num}=disk0", "--format", "json"]) == 0
    assert "is called" not in capsys.readouterr().err


def test_imp_measured_items_become_a_replay_list(tmp_path, capsys):
    """The test-suite model: a batch of unlike tasks had to be a Pipeline with a step and a spec each. The run's
    records can be the Source's items instead, one for one or one per component at its mean."""
    import yaml
    from proxim.cli import main
    from proxim.importers import replay_items
    from proxim.model import Model
    run = MeasurementRun(source="csv")
    for rep in range(3):
        for name, d in (("test_a", 4.0), ("test_b", 1.0), ("test_c", 2.0)):
            run.add(name, duration=d + 0.1 * rep, kind="step")
    per = replay_items(run, by="component")
    assert per == [{"work": pytest.approx(4.1), "name": "test_a", "measured": 3},
                   {"work": pytest.approx(1.1), "name": "test_b", "measured": 3},
                   {"work": pytest.approx(2.1), "name": "test_c", "measured": 3}]
    each = replay_items(run)
    assert len(each) == 9 and "at" not in each[0] and each[3] == {"work": pytest.approx(4.1), "name": "test_a"}
    assert replay_items(run, components=["test_b"])[0]["name"] == "test_b"
    with pytest.raises(ValueError, match="no record"):
        replay_items(run, components=["nope"])
    timed = MeasurementRun(source="csv")
    timed.add("job", start=105.0, end=107.0); timed.add("job", start=100.0, end=101.0)
    assert replay_items(timed) == [{"at": 0.0, "work": 1.0, "name": "job"}, {"at": 5.0, "work": 2.0, "name": "job"}]
    # from the command line, straight into a model
    p = tmp_path / "run.json"; run.save(p)
    assert main(["measurements", str(p), "--replay", "component"]) == 0
    io = capsys.readouterr()
    replay = yaml.safe_load(io.out)["replay"]
    assert [x["name"] for x in replay] == ["test_a", "test_b", "test_c"] and "3 items, each with the mean" in io.err
    m = Model.from_dict({"name": "suite", "components": [
        {"name": "files", "type": "Source", "params": {"replay": replay}},
        {"name": "workers", "type": "Server", "params": {"capacity": 2}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "files", "to": "workers"}, {"from": "workers", "to": "done"}]})
    assert m.run(items=3).end_time == pytest.approx(4.1)          # test_a on one worker; b then c (3.2) on the other
    assert main(["measurements", str(p), "--replay", "--format", "json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["replay"]) == 9


def test_imp1_a_job_carried_over_a_rerun_has_no_wait():
    # found on a public project's history (2026-12-24): after a re-run the API gives a job that was not run again
    # the re-run's created_at and its own earlier start, a "wait" of minus fourteen hours
    jobs = {"jobs": [
        {"id": 1, "run_id": 7, "name": "build", "status": "completed", "conclusion": "success",
         "created_at": "2026-12-24T02:50:30Z", "started_at": "2026-12-23T12:24:55Z", "completed_at": "2026-12-23T12:28:36Z"},
        {"id": 2, "run_id": 7, "name": "build", "status": "completed", "conclusion": "success",
         "created_at": "2026-12-24T02:50:30Z", "started_at": "2026-12-24T02:50:40Z", "completed_at": "2026-12-24T02:54:40Z"}]}
    run = import_github_actions(jobs)
    assert run.durations("build") == pytest.approx([221.0, 240.0])
    assert run.waits("build") == pytest.approx([10.0])
    assert run.metadata["waits_unknown"] == 1


def _history():
    def t(s): return f"2026-12-24T10:{s // 60:02d}:{s % 60:02d}Z"
    runs = [{"id": 1, "created_at": t(0), "head_branch": "fix", "event": "pull_request", "conclusion": "cancelled"},
            {"id": 2, "created_at": t(10), "head_branch": "fix", "event": "pull_request", "conclusion": "success"},
            {"id": 3, "created_at": t(20), "head_branch": "main", "event": "push", "conclusion": "success"},
            {"id": 4, "created_at": t(30), "head_branch": "main", "event": "push", "conclusion": "success"}]
    jobs = []
    for r in runs:
        s = int(r["created_at"][14:16]) * 60 + int(r["created_at"][17:19])
        gone = r["conclusion"] == "cancelled"
        jobs.append({"id": r["id"] * 10, "run_id": r["id"], "name": "build", "status": "completed",
                     "conclusion": "cancelled" if gone else "success", "created_at": t(s), "started_at": t(s),
                     "completed_at": t(s + (10 if gone else 25))})
        jobs.append({"id": r["id"] * 10 + 1, "run_id": r["id"], "name": "deploy", "status": "completed",
                     "conclusion": "skipped", "created_at": t(s), "started_at": t(s + 25), "completed_at": t(s + 25)})
    return {"runs": runs, "jobs": jobs}


def test_imp1_skipped_and_cancelled_jobs_are_not_durations_and_the_runs_are_kept():
    run = import_github_actions(_history())
    comps = {r["component"] for r in run.records}
    assert "deploy" not in comps                                        # skipped in every run: it never ran
    assert [r["duration"] for r in run.records if r["component"] == "build"] == [25, 25, 25]   # not the 10 s cut short
    assert run.metadata["jobs_skipped_by_the_workflow"] == 4 and run.metadata["jobs_cancelled"] == 1
    assert run.metadata["runs"] == 4


def test_imp1_the_pushes_of_a_history_replay_with_the_newer_one_cancelling_the_older(tmp_path, capsys):
    from proxim.importers import replay_items
    from proxim.cli import main
    from proxim.model import Model
    run = import_github_actions(_history())
    items = replay_items(run, by="run")
    assert [i["at"] for i in items] == [0, 10, 20, 30] and [i["jobs"] for i in items] == [0, 1, 1, 1]
    assert [i.get("pr") for i in items] == ["fix", "fix", None, None] and items[2]["branch"] == "main"
    m = Model.from_dict({"components": [
        {"name": "pushes", "type": "Source", "params": {"kind": "run", "replay": items}},
        {"name": "ci", "type": "Pipeline", "params": {"steps": [{"name": "build", "duration": 25}], "supersede_by": "pr"}},
        {"name": "runners", "type": "Server", "params": {"capacity": 4}}, {"name": "green", "type": "Sink"}],
        "connections": [{"from": "pushes", "to": "ci.in"}, {"from": "ci.steps", "to": "runners"},
                        {"from": "runners", "to": "ci.done"}, {"from": "ci.out", "to": "green"}]})
    assert not [p for p in m.validate() if p.severity in ("error", "warning")]
    r = m.run()
    # the first pull-request run is cancelled 10 s in by the second, as it was; the pushes to main are not
    assert r.components["ci"]["jobs_superseded"] == 1 and r.components["ci"]["jobs_completed"] == 3
    assert r.components["runners"]["withdrawn_work"] == 10
    p = tmp_path / "run.json"
    run.save(p)
    assert main(["measurements", str(p), "--replay", "run"]) == 0
    out = capsys.readouterr()
    assert "pr: fix" in out.out and "supersede_by: pr" in out.err
    with pytest.raises(ValueError, match="github_actions import"):
        replay_items(import_csv(FIX / "timings.csv") if (FIX / "timings.csv").exists() else MeasurementRun(source="csv"), by="run")
