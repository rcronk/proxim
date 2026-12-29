"""EXP-1..EXP-6: replications, sweeps, paired comparison, parallel runs, persistence."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.experiments import (Scenario, RunConfig, run_replications, run_experiment, sweep, grid, compare,
                                ResultsStore, ExperimentResults)


def mm1(capacity=1):
    m = Model("mm1")
    m.add(Source("arrivals", interarrival={"dist": "exponential", "mean": 1.25}, kind="req"))
    m.add(Server("server", capacity=capacity, service_time={"dist": "exponential", "mean": 1.0}))
    m.add(Sink("done"))
    m.connect("arrivals", "server"); m.connect("server", "done")
    return m


CFG = RunConfig(duration=5000, warmup=500)


def test_replications_summary_with_confidence_intervals():
    reps = run_replications(mm1(), n=5, config=CFG, base_seed=10, parallel=False)
    assert reps.n == 5 and len(set(reps.seeds)) == 5
    s = reps.summary()["items.req.latency.mean"]
    assert s["n"] == 5 and s["ci_low"] < s["mean"] < s["ci_high"]
    assert s["ci_low"] < 5.0 < s["ci_high"] * 1.3  # theory W = 5
    assert "components.server.utilization" in reps.summary()
    assert reps.metric("items.req.completed").shape == (5,)
    again = run_replications(mm1(), n=5, config=CFG, base_seed=10, parallel=False)
    assert again.summary() == reps.summary()


def test_parallel_matches_serial():
    a = run_replications(mm1(), n=4, config=CFG, base_seed=1, parallel=False)
    b = run_replications(mm1(), n=4, config=CFG, base_seed=1, parallel=True, workers=2)
    assert a.metric("items.req.latency.mean").tolist() == b.metric("items.req.latency.mean").tolist()


def test_run_config_accepts_unit_strings():
    cfg = RunConfig(duration="1 h", warmup="5 min")
    assert cfg.duration == 3600 and cfg.warmup == 300
    assert RunConfig.from_dict({"duration": "10 min"}).duration == 600


def test_sweep_and_grid_build_scenarios():
    scs = sweep("server.capacity", [1, 2, 3])
    assert [s.name for s in scs] == ["server.capacity=1", "server.capacity=2", "server.capacity=3"]
    assert scs[1].overrides == {"server.capacity": 2}
    g = grid({"server.capacity": [1, 2], "server.service_time": [{"scale": 0.5}, {"scale": 1.0}]})
    assert len(g) == 4 and g[0].overrides["server.capacity"] == 1


def test_experiment_compare_scenarios_paired():
    exp = run_experiment(mm1(), [Scenario("base"), Scenario("two", {"server.capacity": 2})], replications=4,
                         config=CFG, base_seed=3, parallel=False)
    assert isinstance(exp, ExperimentResults)
    assert set(exp.scenarios) == {"base", "two"}
    assert exp.scenarios["base"].seeds == exp.scenarios["two"].seeds  # common random numbers
    c = exp.compare("base", "two", "items.req.latency.mean")
    assert c["mean_diff"] < 0 and c["ci_high"] < 0  # capacity 2 is clearly faster
    assert c["paired"] is True and c["n"] == 4 and 0 <= c["p_value"] < 0.05
    rows = exp.table("items.req.latency.mean")
    assert [r["scenario"] for r in rows] == ["base", "two"]
    assert exp.best("items.req.latency.mean", minimize=True) == "two"
    assert exp.best("components.server.utilization", minimize=False) == "base"
    d = exp.to_dict()
    assert d["scenarios"]["two"]["overrides"] == {"server.capacity": 2}
    assert ExperimentResults.from_dict(d).compare("base", "two", "items.req.latency.mean")["mean_diff"] == pytest.approx(c["mean_diff"])


def test_compare_function_rejects_mismatched_seeds():
    a = run_replications(mm1(), n=3, config=CFG, base_seed=1, parallel=False)
    b = run_replications(mm1(), n=3, config=CFG, base_seed=2, parallel=False)
    with pytest.raises(ValueError):
        compare(a, b, "items.req.latency.mean")


def test_results_store_roundtrip(tmp_path):
    exp = run_experiment(mm1(), sweep("server.capacity", [1, 2]), replications=2, config=CFG, base_seed=1, parallel=False)
    store = ResultsStore(tmp_path / "results.sqlite")
    exp_id = store.save_experiment(exp, model=mm1())
    listed = store.list_experiments()
    assert listed[0]["id"] == exp_id and listed[0]["model"] == "mm1"
    loaded, model_dict = store.load_experiment(exp_id)
    assert loaded.table("items.req.latency.mean") == exp.table("items.req.latency.mean")
    assert model_dict["name"] == "mm1"
    runs = store.list_runs(exp_id)
    assert len(runs) == 4 and {r["seed"] for r in runs} == set(exp.scenarios["server.capacity=1"].seeds)
    assert runs[0]["metrics"]["items.req.completed"] > 0
    store.close()


def test_replication_results_are_compact_but_complete():
    reps = run_replications(mm1(), n=2, config=CFG, base_seed=1, parallel=False)
    r = reps.results[0]
    assert "components" in r and "series" not in r["wip"]["req"]
    assert reps.results[0]["seed"] != reps.results[1]["seed"]


def test_default_worker_count_is_capped_by_free_memory(monkeypatch):
    import os
    from proxim import experiments
    from proxim.errors import ModelError
    monkeypatch.delenv("PROXIM_WORKERS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 24)
    assert experiments.default_workers(available_gb=64) == 24          # a processor each
    assert experiments.default_workers(available_gb=3.2) == 6          # one for each half gigabyte free
    assert experiments.default_workers(available_gb=0.1) == 1
    assert 1 <= experiments.default_workers() <= 24                    # read from the machine
    monkeypatch.setenv("PROXIM_WORKERS", "3")
    assert experiments.default_workers(available_gb=64) == 3
    monkeypatch.setenv("PROXIM_WORKERS", "many")
    with pytest.raises(ModelError, match="whole number"):
        experiments.default_workers()


def test_refine_sends_the_neighbours_of_the_best_setting_to_the_workers_together(monkeypatch):
    from proxim import experiments, optimize as opt
    from proxim.model import Model
    m = Model.from_dict({"name": "m", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": 10}},
        {"name": "a", "type": "Server", "params": {"service_time": 4}},
        {"name": "b", "type": "Server", "params": {"service_time": 4}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "src", "to": "a"}, {"from": "a", "to": "b"}, {"from": "b", "to": "out"}]})
    sizes, real = [], experiments._execute

    def counting(jobs, *a, **k):
        sizes.append(len(jobs))
        return real(jobs, *a, **k)
    monkeypatch.setattr(experiments, "_execute", counting)
    space = {"a.service_time": {"type": "float", "low": 1, "high": 8}, "b.service_time": {"type": "float", "low": 1, "high": 8}}
    res = opt.optimize(m, space, "components.out.latency.mean", {"duration": 2000}, trials=4, method="random", parallel=False, refine=8)
    refined = [t for t in res["trials"] if t.get("phase") == "refine"]
    assert 0 < len(refined) <= 8
    assert 4 in sizes, "the four neighbours (two parameters, up and down) are one batch"
    rough = min(t["objective"]["mean"] for t in res["trials"] if t.get("phase") != "refine")
    assert res["best"]["objective"]["mean"] <= rough


def test_compact_table_carries_the_paired_change_against_the_base():
    from proxim import analysis
    from proxim.experiments import Scenario, run_experiment
    from proxim.model import Model
    m = Model.from_dict({"name": "m", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 10}}},
        {"name": "srv", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": 8}}},
        {"name": "out", "type": "Sink"}], "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "out"}]})
    metric = "components.out.latency.mean"
    scenarios = [Scenario("base", {}), Scenario("faster", {"srv.service_time.mean": 4}), Scenario("same", {})]
    exp = run_experiment(m, scenarios, 4, {"duration": 20000}, parallel=False)
    text = analysis.experiment_compact(exp, [metric])
    rows = {line.split("|")[1].strip(): line.split("|")[2].strip() for line in text.splitlines() if line.startswith("| ") and "scenario" not in line}
    assert "(" not in rows["base"]
    change = exp.comparisons(metric)["faster"]["relative_change"]
    assert change < -0.5 and rows["faster"].endswith(f"({change:+.1%})"), "a sure change has no question mark"
    assert rows["same"].endswith("(+0.0%)") or rows["same"].endswith("(+0.0% ?)")
    assert "paired run for run" in text
    one = analysis.experiment_compact(run_experiment(m, scenarios[:2], 1, {"duration": 20000}, parallel=False), [metric])
    assert "?)" in one and "none is tested" in one
