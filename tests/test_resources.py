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


def _changing(rates, work=1.0, n=1, **extra):
    from proxim.model import Model
    return Model.from_dict({"name": "m", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": 0, "count": n}},
        {"name": "disk", "type": "ProcessorSharingServer", "params": {"rates": rates, "work": work, **extra}},
        {"name": "out", "type": "Sink", "params": {"keep_items": True}}],
        "connections": [{"from": "src", "to": "disk"}, {"from": "disk", "to": "out"}]})


def test_shared_server_capacity_changes_over_time_and_goes_round():
    """Capacity 1 for 10 s, then 0.25 for 10 s, and round again: 25 units of work by hand."""
    r = _changing([{"for": "10s", "rate": 1}, {"for": "10s", "rate": 0.25}], work=25).run(duration=100, seed=1)
    # each 20 s round does 12.5 units: two rounds are 25 units at t = 40
    assert r.components["out"]["items"][0]["completed_at"] == pytest.approx(40.0)
    r = _changing([{"for": "10s", "rate": 1}, {"for": "10s", "rate": 0.25}], work=11).run(duration=100, seed=1)
    assert r.components["out"]["items"][0]["completed_at"] == pytest.approx(14.0)      # 10 at rate 1, then 1 at 0.25
    # two items share it: each gets half, so 22 units in all take the same 14 s as... 10 + 12 / 0.25 = 58 s
    r = _changing([{"for": "10s", "rate": 1}, {"for": "100s", "rate": 0.25}], work=11, n=2).run(duration=100, seed=1)
    assert [i["completed_at"] for i in r.components["out"]["items"]] == pytest.approx([58.0, 58.0])


def test_shared_server_stands_still_at_rate_zero():
    r = _changing([{"for": "5s", "rate": 2}, {"for": "1min", "rate": 0}], work=12).run(duration=200, seed=1)
    assert r.components["out"]["items"][0]["completed_at"] == pytest.approx(66.0)      # 10 done, 60 s still, 1 s more


def test_shared_server_rates_are_checked():
    from proxim.errors import ModelError
    for rates, extra, said in (([{"for": "5s"}], {}, "for: 2h, rate: 1"), ([{"for": 0, "rate": 1}], {}, "above 0"),
                               ([{"for": 5, "rate": 0}], {}, "at least one"), ([{"for": 5, "rate": 1}], {"rate": 2}, "not both")):
        with pytest.raises(ModelError, match=said):
            _changing(rates, **extra).run(duration=1)


def _clinic(shifts, arrivals, capacity=1):
    return Model.from_dict({"name": "clinic", "resources": {"doctors": {"capacity": capacity, "shifts": shifts}}, "components": [
        {"name": "patients", "type": "Source", "params": {"replay": [{"at": t} for t in arrivals], "kind": "patient"}},
        {"name": "see", "type": "Server", "params": {"service_time": "30 min", "resource": "doctors"}},
        {"name": "wrap", "type": "Server", "params": {"service_time": "15 min", "resource": "doctors"}},
        {"name": "home", "type": "Sink", "params": {"keep_items": True}}],
        "connections": [{"from": "patients", "to": "see"}, {"from": "see", "to": "wrap"}, {"from": "wrap", "to": "home"}]})


def test_a_shared_resource_keeps_shifts_and_is_used_at_two_places():
    """One doctor on Monday 08:00 to 12:00, needed to see a patient and again to wrap up."""
    h = 3600
    # A comes at 07:00: seen 08:00-08:30, wrapped up by 08:45. B comes at 11:50: seen until 12:20, past the end of
    # the shift (what is begun is finished); the wrap-up then waits for the doctor until next Monday 08:00
    r = _clinic([{"days": "mon", "from": "08:00", "to": "12:00"}], [7 * h, 11 * h + 50 * 60]).run(duration="8 d")
    assert [i["completed_at"] for i in r.components["home"]["items"]] == pytest.approx([8.75 * h, 7 * 86400 + 8.25 * h])
    doctors = r.resources["doctors"]
    assert doctors["on_duty"]["mean"] == pytest.approx(8 / (8 * 24))         # two Mondays of 4 h in 8 days
    assert doctors["in_use"]["mean"] * 8 * 24 == pytest.approx(1.5)          # 45 min for each patient
    assert doctors["utilization"] == pytest.approx(1.5 / 8)
    assert doctors["wait"]["max"] == pytest.approx(7 * 86400 - 4 * h - 20 * 60)


def test_a_shared_resource_with_two_on_some_hours_and_shift_errors():
    h = 3600
    # two doctors 08:00-10:00, one 10:00-12:00, on Monday. Three patients at 08:00: two seen at once until 08:30.
    # Then, in the order asked: the third is seen and the first wrapped up (by 08:45), the second wrapped up by 09:00
    r = _clinic([{"days": "mon", "from": "08:00", "to": "10:00"}, {"days": "mon", "from": "10:00", "to": "12:00", "capacity": 1}],
                [8 * h] * 3 + [10 * h] * 2, capacity=2).run(duration="1 d")
    done = sorted(i["completed_at"] for i in r.components["home"]["items"])
    assert done[:3] == pytest.approx([8.75 * h, 9 * h, 9.25 * h]) and len(done) == 5
    assert done[3] >= 10.75 * h and done[4] >= done[3] + 0.25 * h            # after 10:00 one doctor: one at a time
    assert r.resources["doctors"]["on_duty"]["max"] == 2 and r.resources["doctors"]["in_use"]["max"] == 2
    again = Model.from_dict(_clinic([{"days": "mon", "from": "08:00", "to": "12:00"}], [7 * h]).to_dict())
    assert again.to_dict()["resources"]["doctors"]["shifts"] == [{"days": "mon", "from": "08:00", "to": "12:00"}]
    from proxim.errors import ModelError
    with pytest.raises(ModelError, match="resource 'doctors'"):
        _clinic([{"days": "mon", "from": "08:00", "to": "12:00", "capacity": 3}], [0])
    with pytest.raises(ModelError, match="counted or exclusive"):
        Model.from_dict({"name": "m", "resources": {"bus": {"kind": "processor_sharing", "rate": 1, "shifts": []}}, "components": []})
