"""Every shipped example validates and runs."""
import glob
import subprocess
import sys
from pathlib import Path

import pytest

from proxim.model import Model

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = sorted(glob.glob(str(ROOT / "examples" / "*.yaml")))
DURATIONS = {"ci_pipeline": ("6 h", "30 min"), "nvme_storage_stack": ("0.2 s", "0.02 s"), "packing_line": ("4 h", "20 min"),
             "home_projects": ("3 d", "6 h"), "home_projects_ci": ("3 d", "6 h"), "test_suite": ("5 min", 0),
             "test_suite_by_test": (None, 0), "machine_shop": ("3 weeks", "1 week"),
             "cpython_ci": ("1 d", "2 h"), "uv_ci": ("1 d", "2 h"), "nomad_embedding": ("2 d", 0), "print_shop": ("8 h", 0), "stockroom": ("200 h", 0),
             "cafe_milk": ("2 weeks", 0),
             "lockdown_generation": (None, 0), "bike_station": ("2 weeks", 0), "retry_storm": ("5 min", 0)}       # a fixed batch: it runs until it is done


@pytest.mark.parametrize("path", EXAMPLES, ids=[Path(p).stem for p in EXAMPLES])
def test_example_validates_and_runs(path):
    m = Model.load(path)
    assert [p for p in m.validate() if p.severity == "error"] == []
    duration, warmup = DURATIONS[Path(path).stem]
    r = m.run(duration=duration, warmup=warmup, seed=1)
    assert r.throughput > 0
    assert Model.from_yaml(m.to_yaml()).to_dict() == m.to_dict()


def test_examples_cover_the_three_domains():
    stems = {Path(p).stem for p in EXAMPLES}
    assert {"ci_pipeline", "nvme_storage_stack", "packing_line"} <= stems


@pytest.mark.slow
def test_closed_loop_script_runs(tmp_path):
    out = subprocess.run([sys.executable, str(ROOT / "examples" / "closed_loop.py")], capture_output=True, text=True,
                         timeout=600, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-2000:]
    assert "predicted vs actual" in out.stdout


def test_the_test_suite_example_reproduces_the_measured_serial_run():
    """Three serial runs took 83.5 to 84.7 s of wall time; one worker in the model takes the same."""
    r = Model.load(ROOT / "examples" / "test_suite.yaml").run(items=1, seed=1)
    assert r.items["job"]["latency"]["mean"] == pytest.approx(84.0, abs=1.5)


def test_the_by_test_example_is_within_reach_of_the_measured_parallel_runs():
    """The suite test by test, replayed from the measured list: 8 and 16 workers within 10% of the real runs, and
    the floor is startup plus the longest test."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("by_test", ROOT / "examples" / "test_suite_by_test.py")
    ex = importlib.util.module_from_spec(spec); spec.loader.exec_module(ex)
    tests = ex.replay_items(ex.measured_run(), by="component")
    assert len(tests) > 300
    got = {n: ex.suite(tests, n).run(items=len(tests)).end_time for n in (8, 16, 64)}
    assert got[8] == pytest.approx(ex.MEASURED[8], rel=0.10) and got[16] == pytest.approx(ex.MEASURED[16], rel=0.10)
    assert got[64] == pytest.approx(ex.STARTUP + max(t["work"] for t in tests))


def test_the_by_test_yaml_example_takes_its_list_from_the_csv_and_agrees_with_the_script():
    r = Model.load(ROOT / "examples" / "test_suite_by_test.yaml").run()
    assert r.stop_reason == "exhausted" and r.items["test"]["completed"] == 351
    assert r.last_completion == pytest.approx(18.8, rel=0.10)             # 8 workers, measured 18.8 s


def test_the_public_ci_model_reproduces_what_was_measured():
    # CPython's Tests workflow, 2026-12-23 and 24: time to green p50 33.1 min and p90 38.0, 90% of runs green,
    # a run 9.15 USD at list price (examples/cpython_ci.yaml says where each number comes from)
    r = Model.load(str(ROOT / "examples" / "cpython_ci.yaml")).run(duration="5 d", warmup="1 d", seed=1)
    green, red = r.components["green"], r.components["red"]
    assert green["latency"]["p50"] / 60 == pytest.approx(33.1, rel=0.05)
    assert green["latency"]["p90"] / 60 == pytest.approx(38.0, rel=0.12)
    assert green["in_count"] / (green["in_count"] + red["in_count"]) == pytest.approx(0.896, abs=0.04)
    assert r.cost["per_item"] == pytest.approx(9.15, rel=0.05)
    assert r.wip["run"]["mean"] < 10                              # nothing is left behind in the pipeline


def test_the_second_public_ci_model_reproduces_what_was_measured():
    # uv's CI workflow, 2026-12-21 to 24: all jobs done p50 19.1 min, 73% of runs green, 162 runner-minutes a
    # run; the walltime benchmark chain is the longest in most runs (examples/uv_ci.yaml says where each is from)
    r = Model.load(str(ROOT / "examples" / "uv_ci.yaml")).run(duration="15 d", warmup="1 d", seed=1)
    green, red = r.components["green"], r.components["red"]
    assert green["latency"]["p50"] / 60 == pytest.approx(19.1, rel=0.07)
    assert green["in_count"] / (green["in_count"] + red["in_count"]) == pytest.approx(0.731, abs=0.05)
    assert r.cost["per_item"] == pytest.approx(162, rel=0.07)
    ci = r.components["ci"]
    assert ci["critical_path"]["most_common"] == ["plan-plan", "bench-walltime-build", "bench-walltime-on-x86-64-linux"]
    assert ci["steps"]["build-release-artifacts-uv-on-x86-64-unknown-linux-gnu"]["skipped"] > 200    # not for `code` runs
    assert r.resources["macos_standard"]["in_use"]["max"] == 5 and r.wip["run"]["mean"] < 5


def test_the_loop_on_a_real_system_finds_what_drifted_and_refits_it():
    # the home-projects model was built on 20 November to 20 December; the week after, apply runs took 36 s where
    # they had taken 25, and the droplet's slow commits were gone (examples/home_projects_loop.py is the whole loop)
    from proxim.mcp_server import Session
    s = Session()
    built = s.import_model_file(str(ROOT / "examples" / "home_projects.yaml"))["model_id"]
    wid = s.import_measurements("csv", str(ROOT / "examples" / "data" / "home_projects_week.csv"))["measurement_id"]
    targets = {}
    for stat in ("p50", "p90"):
        targets[f"components.brain_poll.batch_age.{stat}"] = ["brain-pickup", "wait", stat]
        targets[f"components.brain_run.service.{stat}"] = ["apply-inbox", "duration", stat]
        targets[f"components.droplet_commit.service.{stat}"] = ["droplet-commit", "duration", stat]

    def check(mid):
        r = s.run(mid, duration="28 d", warmup="1 d", seed=1)
        return s.validate_against_measurements(r["result_id"], wid, targets)
    before = check(built)
    off = {p.split(".")[1] for p, row in before["metrics"].items() if abs(row["relative_error"]) > 0.25}
    assert off == {"brain_run", "droplet_commit"}                      # the poller's wait still holds: within 10%
    specs = {sp["name"].split("/")[-1]: sp for sp in s.propose_specs(wid, prefix="week", full=True)["specs"]}
    now = s.clone_model(built, name="week")["model_id"]
    s.set_parameter(now, "brain_run.service_time", specs["apply-inbox"]["params"]["service_time"])
    s.set_parameter(now, "droplet_commit.service_time", specs["droplet-commit"]["params"]["service_time"])
    assert check(now)["score"] < 0.15 < before["score"]


def test_advice_on_the_home_projects_model_separates_the_free_change_from_the_trade():
    # EXP-9 on the real system's model: the droplet's sync timer is free, the brain's poll period is not
    from proxim.advise import advise
    from proxim.model import Model
    m = Model.load(ROOT / "examples" / "home_projects.yaml")
    assert m.costs["ledger"]["items.event.holding_per_hour"]["source"] == "assumed"
    r = advise(m, {"brain_poll.period": [120, 300], "droplet_sync.period": [60, 300]}, {"duration": "29 d", "warmup": "1 d"},
               "items.event.latency.p50", replications=2, check_ranges=False)
    assert r["no_regret"]["changes"] == {"droplet_sync.period": 60} and abs(r["no_regret"]["extra_cost"]) < 1
    step = r["dearer"][0]
    assert step["changes"] == {"brain_poll.period": 120} and 3 < step["extra_cost"] < 20
    assert 0.1 < step["breakeven_per_item_hour"] < 1.5
