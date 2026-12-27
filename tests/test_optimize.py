"""EXP-4: built-in optimizer over declared parameter ranges."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.experiments import RunConfig
from proxim.optimize import optimize, ParameterSpace, OptimizeError


def mm1():
    m = Model("mm1")
    m.add(Source("a", interarrival={"dist": "exponential", "mean": 1.0}, kind="req"))
    m.add(Server("s", capacity=1, service_time={"dist": "exponential", "mean": 0.9}))
    m.add(Sink("z"))
    m.connect("a", "s"); m.connect("s", "z")
    return m


SPACE = {"s.capacity": {"type": "int", "low": 1, "high": 6}}
CFG = RunConfig(duration=2000, warmup=200)


def test_parameter_space_validation():
    ps = ParameterSpace.from_dict({"s.capacity": {"type": "int", "low": 1, "high": 4},
                                   "s.service_time": {"type": "scale", "low": 0.5, "high": 1.0},
                                   "a.kind": {"type": "choice", "values": ["req", "job"]}})
    assert len(ps.params) == 3
    with pytest.raises(OptimizeError):
        ParameterSpace.from_dict({"s.capacity": {"type": "int", "low": 5, "high": 1}})
    with pytest.raises(OptimizeError):
        ParameterSpace.from_dict({"s.capacity": {"type": "weird"}})


def test_random_search_minimizes_latency_with_constraint():
    res = optimize(mm1(), SPACE, objective="items.req.latency.mean", minimize=True, config=CFG, trials=6,
                   replications=2, method="random", seed=1, parallel=False,
                   constraints=[{"metric": "components.s.utilization", "min": 0.25}])
    assert res["method"] == "random" and len(res["trials"]) == 6
    best = res["best"]
    assert best["params"]["s.capacity"] in (2, 3)  # utilization 0.9/c >= 0.25 -> c <= 3; lower latency prefers larger c
    assert best["objective"]["mean"] < 3.0
    assert all("feasible" in t for t in res["trials"])
    assert res["objective"] == "items.req.latency.mean"


def test_optimizer_objective_can_be_weighted_expression():
    # cost grows with capacity; find the knee
    res = optimize(mm1(), SPACE, objective={"expr": "m['items.req.latency.mean'] + 0.5 * m['components.s.capacity']"},
                   minimize=True, config=CFG, trials=6, replications=2, method="random", seed=2, parallel=False)
    assert 1 <= res["best"]["params"]["s.capacity"] <= 6
    assert res["best"]["objective"]["mean"] > 0


def test_optuna_search_if_available():
    pytest.importorskip("optuna")
    res = optimize(mm1(), SPACE, objective="items.req.latency.mean", config=CFG, trials=5, replications=1,
                   method="bayesian", seed=1, parallel=False)
    assert res["method"] == "bayesian" and 1 <= len(res["trials"]) <= 5
    keys = [repr(sorted(t["params"].items())) for t in res["trials"]]
    assert len(keys) == len(set(keys))          # a setting it comes back to is not run again...
    assert len(keys) == 5 or any("already run" in n for n in res["notes"])      # ...and the result says so
    assert res["best"]["params"]["s.capacity"] >= 2


def test_grid_method_enumerates_space():
    res = optimize(mm1(), {"s.capacity": {"type": "int", "low": 1, "high": 3}}, objective="items.req.latency.mean",
                   config=CFG, replications=1, method="grid", parallel=False)
    assert [t["params"]["s.capacity"] for t in res["trials"]] == [1, 2, 3]
    assert res["best"]["params"]["s.capacity"] == 3
