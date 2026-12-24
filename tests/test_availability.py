"""CMP-10 breakdowns and CMP-11 shifts on a Server's own servers. Every expectation is worked by hand."""
import pytest

from proxim.errors import ModelError
from proxim.model import Model

H = 3600.0


def run(server, items=None, source=None, **kw):
    src = dict(source or {"type": "Source", "count": items, "work": "1 h"})
    src.pop("type")
    m = Model.from_dict({"components": [{"name": "src", "type": "Source", "params": src},
                                        {"name": "srv", "type": "Server", "params": server},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    return m.run(**kw)


def test_cmp11_a_day_shift_spreads_a_batch_over_the_week():
    # 20 one-hour jobs at Monday 00:00, one server on duty 08:00 to 17:00: nine on Monday, nine on Tuesday,
    # the last two by Wednesday 10:00
    r = run({"shifts": [{"days": "mon-fri", "from": "08:00", "to": "17:00"}]}, items=20)
    assert r.last_completion == pytest.approx(58 * H)
    s = r.components["srv"]
    assert s["utilization"] == pytest.approx(1.0)               # full whenever it was on duty
    assert s["utilization_of_clock"] == pytest.approx(20 / 58)
    assert s["on_duty"] == pytest.approx(20 / 58)


def test_cmp11_the_job_in_hand_is_finished_or_paused_at_the_end_of_a_shift():
    shift = [{"from": "08:00", "to": "12:00"}]
    src = {"type": "Source", "count": 2, "work": "150 min"}
    # finish: 08:00 to 10:30, then 10:30 to 13:00, an hour past the shift
    assert run({"shifts": shift}, source=src).last_completion == pytest.approx(13 * H)
    # pause: the second job has done 1.5 h at noon and its last hour runs 08:00 to 09:00 the next day
    r = run({"shifts": shift, "off_shift": "pause"}, source=src)
    assert r.last_completion == pytest.approx(33 * H)
    assert r.components["srv"]["interrupted"] == 1
    assert r.components["srv"]["service"]["mean"] == pytest.approx(2.5 * H)   # working time, not the night


def test_cmp11_a_job_ending_exactly_with_the_shift_is_done():
    r = run({"shifts": [{"from": "08:00", "to": "12:00"}], "off_shift": "pause"}, items=4)
    assert r.last_completion == pytest.approx(12 * H)


def test_cmp11_a_night_shift_runs_past_midnight():
    night = {"from": "22:00", "to": "06:00"}
    assert run({"shifts": [night]}, items=1).last_completion == pytest.approx(1 * H)   # Sunday's night shift is on
    # Monday's night shift starts Monday 22:00
    assert run({"shifts": [{**night, "days": "mon"}]}, items=1).last_completion == pytest.approx(23 * H)
    # Sunday's runs into Monday morning, the start of the next week as well
    r = run({"shifts": [{**night, "days": "sun"}]}, items=8)
    assert r.last_completion == pytest.approx(7 * 24 * H)       # six by 06:00, two from 22:00 the next Sunday


def test_cmp11_a_shift_may_staff_fewer_servers():
    # two servers 08:00 to 16:00 (16 jobs), one from 16:00 to midnight (8 jobs)
    r = run({"capacity": 2, "shifts": [{"from": "08:00", "to": "16:00"},
                                       {"from": "16:00", "to": "24:00", "capacity": 1}]}, items=24)
    assert r.last_completion == pytest.approx(24 * H)
    assert r.components["srv"]["on_duty"] == pytest.approx((8 * 2 + 8 * 1) / (24 * 2))


def test_cmp11_an_item_arriving_off_shift_waits_in_the_queue():
    r = run({"shifts": [{"from": "08:00", "to": "17:00"}]}, items=1)
    assert r.components["srv"]["wait"]["mean"] == pytest.approx(8 * H)
    assert r.components["srv"]["queue_length"]["max"] == 1


def test_cmp10_a_server_breaks_down_and_is_repaired():
    # up three hours, an hour of repair: three jobs, a gap, three more
    r = run({"uptime": "3 h", "downtime": "1 h"}, items=6)
    assert r.last_completion == pytest.approx(7 * H)
    s = r.components["srv"]
    assert s["breakdowns"] >= 1
    assert s["availability"] == pytest.approx(6 / 7)
    assert s["utilization"] == pytest.approx(1.0)


def test_cmp10_the_job_in_service_resumes_or_restarts():
    src = {"type": "Source", "count": 3, "work": "2 h"}
    # resume: 0-2, 2-3 and 4-5, 5-7
    r = run({"uptime": "3 h", "downtime": "1 h"}, source=src)
    assert r.last_completion == pytest.approx(7 * H)
    assert r.components["srv"]["interrupted"] == 1
    # restart: 0-2, (2-3 lost) 4-6, (6-7 lost) 8-10
    r = run({"uptime": "3 h", "downtime": "1 h", "on_breakdown": "restart"}, source=src)
    assert r.last_completion == pytest.approx(10 * H)
    assert r.components["srv"]["lost_work"] == pytest.approx(2 * H)


def test_cmp10_uptime_may_count_only_working_time():
    src = {"type": "Source", "work": "2 h", "replay": [{"at": 0}, {"at": "9 h"}]}
    # by the clock the server is up from 8 h to 11 h, so the second job runs 9 h to 11 h
    assert run({"uptime": "3 h", "downtime": "1 h"}, source=src).last_completion == pytest.approx(11 * H)
    # by working time it has an hour of life left at 9 h: breaks at 10 h, repaired at 11 h, done at 12 h
    r = run({"uptime": "3 h", "downtime": "1 h", "uptime_counts": "busy"}, source=src)
    assert r.last_completion == pytest.approx(12 * H)
    assert r.components["srv"]["breakdowns"] == 1


def test_cmp10_servers_break_each_on_their_own_or_all_together():
    each = run({"capacity": 2, "uptime": "3 h", "downtime": "1 h"}, items=12)
    together = run({"capacity": 2, "uptime": "3 h", "downtime": "1 h", "breakdowns": "all"}, items=12)
    assert each.last_completion == together.last_completion == pytest.approx(7 * H)
    assert each.components["srv"]["breakdowns"] == 2 * together.components["srv"]["breakdowns"]


def test_cmp10_random_breakdowns_give_the_expected_availability():
    r = run({"uptime": {"dist": "exponential", "mean": "10 h"}, "downtime": {"dist": "exponential", "mean": "2 h"},
             "service_time": "1 min"}, source={"type": "Source", "interarrival": "10 min"}, duration=4000 * H, seed=3)
    assert r.components["srv"]["availability"] == pytest.approx(10 / 12, abs=0.02)


def test_breakdowns_and_shifts_together():
    # on duty 08:00 to 12:00; breaks at 09:00 for an hour by the clock (uptime 9 h): 8-9, 10-11, 11-12, then 4 the next day
    r = run({"uptime": "9 h", "downtime": "1 h", "shifts": [{"from": "08:00", "to": "12:00"}]}, items=4)
    assert r.last_completion == pytest.approx(24 * H + 9 * H)


@pytest.mark.parametrize("server, said", [
    ({"uptime": "3 h"}, "uptime needs downtime"),
    ({"shifts": [{"from": "08:00", "to": "17:00"}], "resource": "pool"}, "shared resource"),
    ({"shifts": [{"from": 480, "to": "17:00"}]}, "in quotes"),
    ({"shifts": [{"start": "08:00", "to": "17:00"}]}, "did you mean 'from'"),
    ({"shifts": [{"days": "mon-fry", "from": "08:00", "to": "17:00"}]}, "unknown day 'fry'"),
    ({"shifts": [{"from": "08:00", "to": "17:00", "capacity": 3}]}, "has only 1"),
    ({"shifts": [{"from": "08:00", "to": "17:00", "capacity": 0}]}, "no time on duty"),
    ({"shifts": {"from": "08:00"}}, "expected a list"),
    ({"uptime": "3 h", "downtime": "1 h", "uptime_counts": "busy", "breakdowns": "all"}, "does not go with"),
])
def test_mistakes_are_refused_where_they_are_written(server, said):
    with pytest.raises(ModelError, match=said):
        run(server, items=1)


def test_unquoted_clock_times_in_yaml_are_clock_times():
    # YAML 1.1 reads an unquoted 17:00 as the base-60 number 1020; proxim's loader keeps it as written
    text = """
components:
  - {name: src, type: Source, params: {schedule: [17:00], work: 1 h}}
  - {name: srv, type: Server, params: {shifts: [{days: mon-fri, from: 8:00, to: 17:30}]}}
  - {name: done, type: Sink}
connections:
  - {from: src, to: srv}
  - {from: srv, to: done}
"""
    r = Model.from_yaml(text).run(items=1)
    assert r.last_completion == pytest.approx(18 * H)       # arrives at 17:00, in the last half hour of the shift


def test_a_server_without_breakdowns_or_shifts_reports_as_before():
    s = run({}, items=3).components["srv"]
    assert "availability" not in s and "on_duty" not in s and "utilization_of_clock" not in s
