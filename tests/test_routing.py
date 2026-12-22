"""CMP-5: fan-out policies, merge, split/join."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.components.routing import FanOut, Merge, Split, Join


def fanout_model(policy, **kw):
    m = Model("fan")
    m.add(Source("a", interarrival=1.0, kind="x", count=100,
                 attrs={"region": {"dist": "choice", "values": ["us", "eu"], "weights": [0.8, 0.2]}}))
    m.add(FanOut("r", outputs=["p", "q"], policy=policy, **kw))
    m.add(Server("p", service_time=0.1))
    m.add(Server("q", service_time=0.1))
    m.add(Sink("z"))
    m.connect("a", "r"); m.connect("r.p", "p"); m.connect("r.q", "q"); m.connect("p", "z"); m.connect("q", "z")
    return m


def test_round_robin_splits_evenly():
    r = fanout_model("round_robin").run(duration=200, seed=1)
    assert r.components["p"]["in_count"] == 50 and r.components["q"]["in_count"] == 50


def test_random_and_weighted():
    r = fanout_model("random").run(duration=200, seed=1)
    assert 30 < r.components["p"]["in_count"] < 70
    r = fanout_model("weighted", weights=[0.9, 0.1]).run(duration=200, seed=1)
    assert r.components["p"]["in_count"] > 75


def test_broadcast_copies_items():
    r = fanout_model("broadcast").run(duration=200, seed=1)
    assert r.components["p"]["in_count"] == 100 and r.components["q"]["in_count"] == 100
    assert r.items["x"]["completed"] == 200


def test_by_attribute_routing():
    m = Model("byattr")
    m.add(Source("a", interarrival=1.0, kind="x", count=100,
                 attrs={"region": {"dist": "choice", "values": ["us", "eu", "ap"], "weights": [0.6, 0.3, 0.1]}}))
    m.add(FanOut("r", outputs=["us", "eu", "other"], policy="by_attr", attr="region", default="other"))
    for n in ("us", "eu", "other"):
        m.add(Server(n, service_time=0.1))
    m.add(Sink("z"))
    m.connect("a", "r")
    for n in ("us", "eu", "other"):
        m.connect(f"r.{n}", n); m.connect(n, "z")
    r = m.run(duration=200, seed=1)
    assert r.components["us"]["in_count"] > r.components["eu"]["in_count"] > r.components["other"]["in_count"] > 0
    assert sum(r.components[n]["in_count"] for n in ("us", "eu", "other")) == 100


def test_rule_based_routing():
    m = Model("rules")
    m.add(Source("a", interarrival=1.0, kind="x", count=100, size={"dist": "uniform", "low": 0, "high": 100}))
    m.add(FanOut("r", outputs=["big", "small"], policy="rules",
                 rules=[{"when": "item.size > 50", "to": "big"}], default="small"))
    m.add(Sink("big")); m.add(Sink("small"))
    m.connect("a", "r"); m.connect("r.big", "big"); m.connect("r.small", "small")
    r = m.run(duration=200, seed=1)
    assert 30 < r.components["big"]["completed"] < 70
    assert r.components["big"]["completed"] + r.components["small"]["completed"] == 100


def test_least_loaded_prefers_shorter_queue():
    m = Model("ll")
    m.add(Source("a", interarrival=0.5, kind="x"))
    m.add(FanOut("r", outputs=["fast", "slow"], policy="least_loaded"))
    m.add(Server("fast", service_time=0.5))
    m.add(Server("slow", service_time=2.0))
    m.add(Sink("z"))
    m.connect("a", "r"); m.connect("r.fast", "fast"); m.connect("r.slow", "slow"); m.connect("fast", "z"); m.connect("slow", "z")
    r = m.run(duration=2000, seed=1)
    assert r.components["fast"]["in_count"] > 2 * r.components["slow"]["in_count"]


def test_merge_component():
    m = Model("merge")
    m.add(Source("a", interarrival=1.0, kind="a", count=10))
    m.add(Source("b", interarrival=1.0, kind="b", count=10))
    m.add(Merge("mg", inputs=["a", "b"]))
    m.add(Sink("z"))
    m.connect("a", "mg.a"); m.connect("b", "mg.b"); m.connect("mg", "z")
    r = m.run(duration=100, seed=1)
    assert r.components["z"]["completed"] == 20


def test_split_join_waits_for_all_children():
    m = Model("sj")
    m.add(Source("a", interarrival=10.0, kind="job", count=5))
    m.add(Split("sp", count=3, child_kind="part"))
    m.add(Server("work", capacity=3, service_time={"dist": "uniform", "low": 1, "high": 3}))
    m.add(Join("jn"))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "sp"); m.connect("sp", "work"); m.connect("work", "jn"); m.connect("jn", "z")
    r = m.run(duration=100, seed=1)
    items = r.components["z"]["items"]
    assert len(items) == 5 and all(it["kind"] == "job" for it in items)
    # a job takes as long as its slowest part: between 1 and 3
    for it in items:
        assert 1.0 <= it["completed_at"] - it["created"] <= 3.0
    assert r.components["work"]["in_count"] == 15
