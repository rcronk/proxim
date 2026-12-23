"""CMP-1, CMP-4, CMP-7, ENG-7, RES-5, ANA-1/2: base components, queues, external adapter, statistics."""
import pytest

from proxim.model import Model, QueueSpec, ModelError
from proxim.components import Component, Param, Item, registry
from proxim.components.basic import Source, Sink, Server, Delay, Queue, Batch, Unbatch, ExternalCall


def mm1(capacity=1, rate_in=0.8, rate_out=1.0, **kw):
    m = Model("mm1")
    m.add(Source("arrivals", interarrival={"dist": "exponential", "mean": 1 / rate_in}, kind="req"))
    m.add(Server("server", capacity=capacity, service_time={"dist": "exponential", "mean": 1 / rate_out}, **kw))
    m.add(Sink("done"))
    m.connect("arrivals", "server")
    m.connect("server", "done")
    return m


def test_mm1_matches_queueing_theory():
    r = mm1().run(duration=200_000, seed=1, warmup=1000)
    s = r.components["server"]
    assert s["utilization"] == pytest.approx(0.8, abs=0.02)
    # L_q = rho^2 / (1 - rho) = 3.2, W = 1/(mu - lambda) = 5
    assert s["queue_length"]["mean"] == pytest.approx(3.2, rel=0.1)
    assert r.items["req"]["latency"]["mean"] == pytest.approx(5.0, rel=0.1)
    assert r.items["req"]["throughput"] == pytest.approx(0.8, rel=0.05)
    assert r.throughput == pytest.approx(0.8, rel=0.05)
    assert r.items["req"]["completed"] > 100_000
    assert s["type"] == "Server"
    assert "p95" in r.items["req"]["latency"]


def test_run_is_deterministic():
    a = mm1().run(duration=1000, seed=5).to_dict()
    b = mm1().run(duration=1000, seed=5).to_dict()
    a.pop("wall_seconds"); b.pop("wall_seconds")
    assert a == b
    c = mm1().run(duration=1000, seed=6).to_dict()
    assert c["items"]["req"]["completed"] != a["items"]["req"]["completed"]


def test_duration_accepts_unit_strings_and_stop_on_items():
    r = mm1().run(duration="1 h", seed=1)
    assert r.duration == 3600
    r = mm1().run(duration="1 h", seed=1, items=50)
    assert r.items["req"]["completed"] == 50
    assert r.stop_reason == "items"


def test_multi_server_lower_utilization():
    r = mm1(capacity=4).run(duration=20_000, seed=1)
    assert r.components["server"]["utilization"] == pytest.approx(0.2, abs=0.03)
    assert r.components["server"]["busy"]["mean"] == pytest.approx(0.8, abs=0.1)


def test_bounded_queue_drops_when_full():
    m = Model("drop")
    m.add(Source("a", interarrival=0.5, kind="x"))
    m.add(Server("s", service_time=1.0))
    m.add(Sink("z"))
    m.connect("a", "s", queue=QueueSpec(capacity=2, on_full="drop"))
    m.connect("s", "z")
    r = m.run(duration=1000, seed=1)
    assert r.components["s"]["dropped"] > 400
    assert r.components["s"]["queue_length"]["max"] <= 2
    assert r.items["x"]["completed"] == pytest.approx(1000, abs=2)


def test_bounded_queue_blocks_upstream():
    m = Model("block")
    m.add(Source("a", interarrival=0.5, kind="x"))
    m.add(Server("s", service_time=1.0))
    m.add(Sink("z"))
    m.connect("a", "s", queue=QueueSpec(capacity=2, on_full="block"))
    m.connect("s", "z")
    r = m.run(duration=1000, seed=1)
    assert r.components["s"]["dropped"] == 0
    assert r.components["a"]["blocked_time"] > 400
    assert r.components["a"]["generated"] == pytest.approx(1003, abs=3)


def test_priority_queue_serves_high_priority_first():
    m = Model("prio")
    m.add(Source("hi", interarrival=2.0, kind="hi", priority=0))
    m.add(Source("lo", interarrival=2.0, kind="lo", priority=10))
    m.add(Server("s", service_time=1.9))  # near saturation so queue builds
    m.add(Sink("z"))
    m.connect("hi", "s", queue=QueueSpec(discipline="priority"))
    m.connect("lo", "s", queue=QueueSpec(discipline="priority"))
    m.connect("s", "z")
    r = m.run(duration=5000, seed=2)
    assert r.items["hi"]["latency"]["mean"] < r.items["lo"]["latency"]["mean"]


def test_lifo_and_random_disciplines_run():
    for disc in ("lifo", "random"):
        m = Model(disc)
        m.add(Source("a", interarrival=0.5, kind="x"))
        m.add(Server("s", service_time=0.4))
        m.add(Sink("z"))
        m.connect("a", "s", queue=QueueSpec(discipline=disc))
        m.connect("s", "z")
        r = m.run(duration=500, seed=1)
        assert r.items["x"]["completed"] > 900


def test_source_attributes_and_item_fields_are_sampled():
    m = Model("attrs")
    m.add(Source("a", interarrival=1.0, kind="job", size={"dist": "uniform", "low": "1 MB", "high": "2 MB"},
                 attrs={"region": {"dist": "choice", "values": ["us", "eu"], "weights": [0.5, 0.5]}, "n": 3}))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "z")
    r = m.run(duration=100, seed=1)
    items = r.components["z"]["items"]
    assert 90 <= len(items) <= 100
    assert all(1e6 <= it["size"] <= 2e6 for it in items)
    assert {it["attrs"]["region"] for it in items} == {"us", "eu"}
    assert all(it["attrs"]["n"] == 3 for it in items)
    assert all(it["kind"] == "job" for it in items)


def test_conditional_service_time_expression():
    m = Model("expr")
    m.add(Source("a", interarrival=10.0, kind="x", size="100 MB"))
    m.add(Server("link", service_time={"expr": "item.size / params.bandwidth + params.latency"},
                 extra_params={"bandwidth": "100 MB/s", "latency": "5 ms"}))
    m.add(Sink("z"))
    m.connect("a", "link")
    m.connect("link", "z")
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(1.005)


def test_server_uses_item_work_when_no_service_time():
    m = Model("work")
    m.add(Source("a", interarrival=10.0, kind="x", work=2.0))
    m.add(Server("s", speed=4.0))
    m.add(Sink("z"))
    m.connect("a", "s")
    m.connect("s", "z")
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(0.5)


def test_delay_has_unlimited_concurrency():
    m = Model("delay")
    m.add(Source("a", interarrival=0.1, kind="x"))
    m.add(Delay("d", delay=5.0))
    m.add(Sink("z"))
    m.connect("a", "d")
    m.connect("d", "z")
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(5.0)
    assert r.components["d"]["in_flight"]["mean"] == pytest.approx(47.5, rel=0.1)


def test_queue_component_buffers():
    m = Model("q")
    m.add(Source("a", interarrival=1.0, kind="x", count=5))
    m.add(Queue("buf", capacity=10))
    m.add(Server("s", service_time=2.0))
    m.add(Sink("z"))
    m.connect("a", "buf")
    m.connect("buf", "s")
    m.connect("s", "z")
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["completed"] == 5
    assert r.components["a"]["generated"] == 5
    assert r.components["buf"]["queue_length"]["max"] >= 1


def test_batch_and_unbatch():
    m = Model("batch")
    m.add(Source("a", interarrival=1.0, kind="x", count=10))
    m.add(Batch("b", size=4, timeout=3.0))
    m.add(Server("s", service_time=0.1))
    m.add(Unbatch("u"))
    m.add(Sink("z"))
    m.add(Sink("zb"))
    m.connect("a", "b")
    m.connect("b", "s")
    m.connect("s", "u")
    m.connect("u", "z")
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["completed"] == 10
    assert r.components["b"]["batches"] == 3  # 4 + 4 + 2 (timeout)


def test_external_call_component_measures_wall_time():
    import time
    calls = []

    def fn(item):
        calls.append(item.id)
        time.sleep(0.01)
        return "ok"

    m = Model("ext")
    m.add(Source("a", interarrival=1.0, kind="x", count=3))
    m.add(ExternalCall("ext", fn=fn))
    m.add(Sink("z"))
    m.connect("a", "ext")
    m.connect("ext", "z")
    r = m.run(duration=100, seed=1)
    assert len(calls) == 3
    assert 0.009 < r.items["x"]["latency"]["mean"] < 0.2


def test_custom_component_class_via_registry():
    @registry.register
    class Doubler(Component):
        type_name = "Doubler"
        inputs = ["in"]
        outputs = ["out"]
        params = {"factor": Param("dimensionless", default=2)}

        def process(self):
            while True:
                item = yield self.receive("in")
                item.size *= self.param("factor")
                yield self.send("out", item)

    m = Model("custom")
    m.add(Source("a", interarrival=1.0, kind="x", size=3, count=2))
    m.add(Doubler("d", factor=5))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "d")
    m.connect("d", "z")
    r = m.run(duration=10, seed=1)
    assert [it["size"] for it in r.components["z"]["items"]] == [15, 15]
    assert registry.get("Doubler") is Doubler


def test_unknown_param_and_unit_mismatch_rejected():
    with pytest.raises(ModelError):
        Server("s", nonsense=1)
    with pytest.raises(ModelError):
        Server("s", service_time="5 MB")


def test_item_history_is_tracked():
    m = Model("hist")
    m.add(Source("a", interarrival=1.0, kind="x", count=1))
    m.add(Server("s", service_time=2.0))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "s")
    m.connect("s", "z")
    r = m.run(duration=10, seed=1)
    item = r.components["z"]["items"][0]
    assert [h["component"] for h in item["history"]] == ["a", "s", "z"]
    assert item["history"][1]["exit"] - item["history"][1]["enter"] == pytest.approx(2.0)


def test_event_log_in_results():
    r = mm1().run(duration=5, seed=1, log_level="trace")
    kinds = {row["kind"] for row in r.event_log.rows()}
    assert {"create", "receive", "send", "complete"} <= kinds


def test_wip_series():
    r = mm1().run(duration=100, seed=1)
    assert r.wip["req"]["mean"] > 0
    assert len(r.wip["req"]["series"]) > 10


def test_cmp_a_source_replays_a_list_of_items_one_for_one():
    """A batch of unlike tasks (a test suite's files, a night's jobs) is a list, not a distribution: `replay` hands
    out exactly those items, each with its own work, at its own time when it gives one."""
    from proxim.errors import ModelError
    from proxim.model import Model
    work = [5.0, 1.0, 3.0, 2.0, 4.0]

    def model(replay, capacity=1, **src):
        return Model.from_dict({"name": "batch", "components": [
            {"name": "tasks", "type": "Source", "params": {"replay": replay, "kind": "task", **src}},
            {"name": "workers", "type": "Server", "params": {"capacity": capacity}},
            {"name": "done", "type": "Sink"}],
            "connections": [{"from": "tasks", "to": "workers"}, {"from": "workers", "to": "done"}]})

    r = model([{"work": w, "file": f"f{i}"} for i, w in enumerate(work)]).run(items=5)
    assert r.stop_reason == "items" and r.end_time == pytest.approx(15.0)          # all at the start, one by one
    assert r.components["tasks"]["generated"] == 5 and r.items["task"]["completed"] == 5
    assert r.components["workers"]["service"]["mean"] == pytest.approx(3.0)
    assert r.components["workers"]["service"]["max"] == pytest.approx(5.0)
    # two workers taking the next task when free: one does 5 then 4 (till 9), the other 1, 3, 2 (till 6)
    assert model([{"work": w} for w in work], capacity=2).run(items=5).end_time == pytest.approx(9.0)
    # arrival times, with units; an item without `at` comes with the one before it
    r = model([{"at": "1 min", "work": "10 s"}, {"work": "5 s", "kind": "urgent"}, {"at": 200, "work": 1}]).run(items=3)
    assert r.end_time == pytest.approx(201.0)
    assert r.items["urgent"]["completed"] == 1 and r.items["task"]["completed"] == 2
    assert r.items["urgent"]["latency"]["mean"] == pytest.approx(15.0)                 # waited for the 10 s one
    # the Source's own work is the default; other keys are item attributes; count stops early; it round-trips
    m = model([{"size": "2 MB"}, {"work": 7}, {"work": 9}], work=2.0, count=2)
    assert Model.from_dict(m.to_dict()).run(items=2).end_time == pytest.approx(9.0)
    m = Model.from_dict({"name": "attrs", "components": [
        {"name": "tasks", "type": "Source", "params": {"replay": [{"cost": 3}, {"cost": 4}]}},
        {"name": "w", "type": "Server", "params": {"service_time": {"expr": "item.attrs['cost'] * 2"}}},
        {"name": "done", "type": "Sink"}], "connections": [{"from": "tasks", "to": "w"}, {"from": "w", "to": "done"}]})
    assert m.run(items=2).end_time == pytest.approx(14.0)
    # refused in words
    for bad, word in (([], "at least one"), ([3], "mapping"), ([{"at": 5}, {"at": 2}], "earlier"),
                      ([{"at": "soon"}], "replay item 1"), ([{"work": -1}], "negative")):
        with pytest.raises(ModelError, match=word):
            model(bad)
    with pytest.raises(ModelError, match="replay.*interarrival"):
        model([{"work": 1}], interarrival=1.0)
