"""RES-1..RES-5: shared resources, processor sharing, priority and preemption."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.components.resources import ProcessorSharingServer


def test_shared_counted_resource_between_servers():
    m = Model("shared")
    m.add_resource("pool", kind="counted", capacity=2)
    m.add(Source("a", interarrival=1.0, kind="a"))
    m.add(Source("b", interarrival=1.0, kind="b"))
    m.add(Server("sa", service_time=0.9, resource="pool"))
    m.add(Server("sb", service_time=0.9, resource="pool"))
    m.add(Sink("z"))
    m.connect("a", "sa"); m.connect("b", "sb"); m.connect("sa", "z"); m.connect("sb", "z")
    r = m.run(duration=10_000, seed=1)
    assert r.resources["pool"]["utilization"] == pytest.approx(0.9, abs=0.02)
    assert r.resources["pool"]["capacity"] == 2
    assert r.resources["pool"]["wait"]["count"] > 1000


def test_exclusive_resource_is_capacity_one():
    m = Model("excl")
    m.add_resource("lock", kind="exclusive")
    m.add(Source("a", interarrival=0.5, kind="a"))
    m.add(Server("s", service_time=0.4, resource="lock", capacity=5))
    m.add(Sink("z"))
    m.connect("a", "s"); m.connect("s", "z")
    r = m.run(duration=1000, seed=1)
    assert r.resources["lock"]["capacity"] == 1
    assert r.resources["lock"]["in_use"]["max"] == 1


def test_processor_sharing_splits_capacity():
    # Two items of 10 units of work arrive together on a 1 unit/s processor-sharing server:
    # both finish at t=20, not at 10 and 20.
    m = Model("ps")
    m.add(Source("a", interarrival=0.0, kind="x", work=10.0, count=2))
    m.add(ProcessorSharingServer("bus", rate=1.0))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "bus"); m.connect("bus", "z")
    r = m.run(duration=100, seed=1)
    finished = sorted(it["completed_at"] for it in r.components["z"]["items"])
    assert finished == pytest.approx([20.0, 20.0])
    assert r.components["bus"]["utilization"] == pytest.approx(0.2)
    assert r.components["bus"]["users"]["max"] == 2


def test_processor_sharing_staggered_arrivals():
    # Item A (work 10) at t=0, item B (work 10) at t=5. A alone 0..5 (5 done), then shared:
    # A needs 5 more at rate 0.5 -> finishes t=15; B did 5 by t=15, then alone 5 more -> t=20.
    m = Model("ps2")
    m.add(Source("a", interarrival=5.0, kind="x", work=10.0, count=2, start=0.0, first_at_start=True))
    m.add(ProcessorSharingServer("bus", rate=1.0))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "bus"); m.connect("bus", "z")
    r = m.run(duration=100, seed=1)
    finished = sorted(it["completed_at"] for it in r.components["z"]["items"])
    assert finished == pytest.approx([15.0, 20.0])


def test_processor_sharing_with_bandwidth_units_and_size():
    m = Model("link")
    m.add(Source("a", interarrival=0.0, kind="x", size="100 MB", count=4))
    m.add(ProcessorSharingServer("link", rate="100 MB/s", work_from="size"))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "link"); m.connect("link", "z")
    r = m.run(duration=100, seed=1)
    assert sorted(it["completed_at"] for it in r.components["z"]["items"]) == pytest.approx([4.0] * 4)


def test_processor_sharing_max_users_queues_extra():
    m = Model("psq")
    m.add(Source("a", interarrival=0.0, kind="x", work=10.0, count=3))
    m.add(ProcessorSharingServer("bus", rate=1.0, max_users=2))
    m.add(Sink("z", keep_items=True))
    m.connect("a", "bus"); m.connect("bus", "z")
    r = m.run(duration=100, seed=1)
    finished = sorted(it["completed_at"] for it in r.components["z"]["items"])
    assert finished == pytest.approx([20.0, 20.0, 30.0])


def test_priority_resource_orders_waiters():
    m = Model("prio-res")
    m.add_resource("pool", kind="counted", capacity=1)
    m.add(Source("hi", interarrival=2.0, kind="hi", priority=0))
    m.add(Source("lo", interarrival=2.0, kind="lo", priority=5))
    m.add(Server("sh", service_time=0.95, resource="pool"))
    m.add(Server("sl", service_time=0.95, resource="pool"))
    m.add(Sink("z"))
    m.connect("hi", "sh"); m.connect("lo", "sl"); m.connect("sh", "z"); m.connect("sl", "z")
    r = m.run(duration=5000, seed=3)
    assert r.items["hi"]["latency"]["mean"] < r.items["lo"]["latency"]["mean"]


def test_preempt_resume_interrupts_low_priority_work():
    # Low-priority job (work 10) starts at t=0. High-priority job (work 2) arrives at t=1,
    # preempts, runs 1..3. Low resumes with 9 left -> finishes at t=12.
    m = Model("preempt")
    m.add_resource("cpu", kind="counted", capacity=1, preemptive=True)
    m.add(Source("lo", interarrival=100.0, kind="lo", priority=5, work=10.0, count=1, first_at_start=True))
    m.add(Source("hi", interarrival=100.0, kind="hi", priority=0, work=2.0, count=1, start=1.0, first_at_start=True))
    m.add(Server("sl", resource="cpu", preempt_mode="resume"))
    m.add(Server("sh", resource="cpu", preempt=True))
    m.add(Sink("z", keep_items=True))
    m.connect("lo", "sl"); m.connect("hi", "sh"); m.connect("sl", "z"); m.connect("sh", "z")
    r = m.run(duration=100, seed=1)
    done = {it["kind"]: it["completed_at"] for it in r.components["z"]["items"]}
    assert done["hi"] == pytest.approx(3.0)
    assert done["lo"] == pytest.approx(12.0)
    assert r.components["sl"]["preempted"] == 1


def test_preempt_restart_loses_progress():
    m = Model("restart")
    m.add_resource("cpu", kind="counted", capacity=1, preemptive=True)
    m.add(Source("lo", interarrival=100.0, kind="lo", priority=5, work=10.0, count=1, first_at_start=True))
    m.add(Source("hi", interarrival=100.0, kind="hi", priority=0, work=2.0, count=1, start=1.0, first_at_start=True))
    m.add(Server("sl", resource="cpu", preempt_mode="restart"))
    m.add(Server("sh", resource="cpu", preempt=True))
    m.add(Sink("z", keep_items=True))
    m.connect("lo", "sl"); m.connect("hi", "sh"); m.connect("sl", "z"); m.connect("sh", "z")
    r = m.run(duration=100, seed=1)
    done = {it["kind"]: it["completed_at"] for it in r.components["z"]["items"]}
    assert done["lo"] == pytest.approx(13.0)


def test_res_a_server_on_a_shared_resource_reports_the_wait_for_it():
    # found modelling a public CI (2026-12-24): eight jobs at once for five shared runners showed a wait of 0.
    # Four ten-second jobs at once, one unit: they wait 0, 10, 20 and 30 s
    from proxim.model import Model
    m = Model.from_dict({"resources": {"crew": {"capacity": 1}},
                         "components": [{"name": "src", "type": "Source", "params": {"count": 4, "work": 10}},
                                        {"name": "srv", "type": "Server", "params": {"resource": "crew"}},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    w = m.run().components["srv"]["wait"]
    assert (w["count"], w["mean"], w["max"]) == (4, 15, 30)
