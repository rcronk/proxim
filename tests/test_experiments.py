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
