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
    assert r.components["srv"]["paused"] == 1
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
    ({"shifts": [{"from": 480, "to": "17:00"}]}, "must be a clock time like 08:00"),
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


# ---- from the cold-drive round on shifts and breakdowns (2026-12-24) ---------------------------------------

from proxim import analysis                                    # noqa: E402


def test_round_a_source_keeps_hours_and_its_interarrival_is_the_gap_while_open():
    # open 08:00 to 10:00 on weekdays, one arrival per half hour of open time, the first half an hour after opening:
    # 08:30, 09:00, 09:30, 10:00 on Monday, then 08:30 on Tuesday (the clock stood still overnight)
    src = {"type": "Source", "interarrival": "30 min", "work": "1 min", "count": 5,
           "hours": [{"days": "mon-fri", "from": "08:00", "to": "10:00"}]}
    r = run({}, source=src)
    assert r.last_completion == pytest.approx(24 * H + 8.5 * H + 60)
    # Friday's last arrival is followed by Monday's first
    src = {**src, "count": 21}
    assert run({}, source=src).last_completion == pytest.approx(7 * 24 * H + 8.5 * H + 60)
    with pytest.raises(ModelError, match="does not go with profile"):
        run({}, source={**src, "profile": [1] * 24})
    with pytest.raises(ModelError, match="capacity belongs to a Server"):
        run({}, source={**src, "hours": [{"from": "08:00", "to": "10:00", "capacity": 2}]})


def test_round_a_profile_may_cover_the_week():
    week = [0.0] * 168
    week[24 + 9] = 1.0                                          # Tuesday 09:00 to 10:00 only
    r = run({"service_time": "1 s"}, source={"type": "Source", "interarrival": {"dist": "exponential", "mean": "1 h"},
                                             "profile": week}, duration=4 * 7 * 24 * H, seed=2)
    n = r.components["src"]["out_count"]
    assert 4 * 168 * 0.8 < n < 4 * 168 * 1.2                     # the mean rate over the week is kept
    with pytest.raises(ModelError, match="or 168"):
        run({}, source={"type": "Source", "interarrival": 1, "profile": [1] * 25})


def test_round_uptime_must_be_positive_and_downtime_not_negative():
    with pytest.raises(ModelError, match="uptime must be more than nothing"):
        run({"uptime": "0 s", "downtime": "1 h"}, items=1)
    with pytest.raises(ModelError, match="downtime must be nothing or more"):
        run({"uptime": "5 h", "downtime": "-1 h"}, items=1)


def test_round_settings_that_do_nothing_are_warned_about():
    def problems(server):
        m = Model.from_dict({"components": [{"name": "src", "type": "Source", "params": {"count": 1, "work": 1}},
                                            {"name": "srv", "type": "Server", "params": server},
                                            {"name": "done", "type": "Sink"}],
                             "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
        return [p.message for p in m.validate()]
    assert problems({"off_shift": "pause"}) == ["off_shift does nothing without shifts"]
    assert problems({"on_breakdown": "restart", "uptime_counts": "busy"}) == [
        "on_breakdown does nothing without uptime and downtime", "uptime_counts does nothing without uptime and downtime"]
    assert problems({"off_shift": "pause", "shifts": [{"from": "08:00", "to": "17:00"}]}) == []


def test_round_stops_are_counted_by_cause_and_items_held_over_a_closing_are_counted():
    # four 2.5 h jobs, on duty 08:00 to 12:00, paused at the end: the second job is paused on Monday and the
    # fourth on Tuesday; at Monday's closing three jobs are in the shop, at Tuesday's one (it ends Wednesday 10:00)
    r = run({"shifts": [{"from": "08:00", "to": "12:00"}], "off_shift": "pause"},
            source={"type": "Source", "count": 4, "work": "150 min"})
    s = r.components["srv"]
    assert r.last_completion == pytest.approx(48 * H + 10 * H)
    assert s["paused"] == 2 and "interrupted" not in s
    assert (s["closures"], s["held_over"]) == (2, 3 + 1)
    text = analysis.report(r)
    assert "4 at 2 closings" in text and "includes the repairs and closed hours" in text
    b = run({"uptime": "3 h", "downtime": "1 h"}, source={"type": "Source", "count": 3, "work": "2 h"}).components["srv"]
    assert b["interrupted"] == 1 and "paused" not in b


def test_round_one_window_of_a_calendar_can_be_overridden():
    m = Model.from_dict({"components": [{"name": "src", "type": "Source", "params": {"count": 20, "work": "1 h"}},
                                        {"name": "srv", "type": "Server",
                                         "params": {"shifts": [{"days": "mon-fri", "from": "08:00", "to": "17:00"}]}},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    longer = m.with_overrides({"srv.shifts.0.to": "18:00"})            # ten a day: done Tuesday 18:00
    assert longer.run().last_completion == pytest.approx(24 * H + 18 * H)
    with pytest.raises(ModelError, match="has 1 window"):
        m.with_overrides({"srv.shifts.1.to": "18:00"})


def test_round_stability_compares_week_with_week_when_the_model_keeps_hours():
    def shop(gap):
        return Model.from_dict({"components": [
            {"name": "src", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": gap}}},
            {"name": "srv", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": "30 min"},
                                                         "shifts": [{"days": "mon-fri", "from": "08:00", "to": "16:00"}]}},
            {"name": "done", "type": "Sink"}],
            "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    # 40 h on duty a week serve 80 jobs; one every 3 h brings 56: the weekend's queue is not growth
    kinds = {i["kind"] for i in analysis.stability(shop("3 h").run(duration=9 * 7 * 24 * H, warmup=7 * 24 * H, seed=1))}
    assert "growing_wip" not in kinds and "growing_queue" not in kinds
    # one every 1.5 h brings 112: it grows week on week, and is said to
    grown = [i for i in analysis.stability(shop("90 min").run(duration=9 * 7 * 24 * H, warmup=7 * 24 * H, seed=1))
             if i["kind"] == "growing_wip"]
    assert grown and "week against week" in grown[0]["message"]
    # less than two weeks: no verdict, and a note why
    short = analysis.stability(shop("3 h").run(duration=6 * 24 * H, seed=1))
    assert [i["kind"] for i in short if i["kind"] in ("growing_wip", "growing_queue", "weekly_rhythm")] == ["weekly_rhythm"]


def test_round_uptime_and_downtime_are_knobs_and_lost_work_is_a_time():
    m = Model.load(str(__import__("pathlib").Path(__file__).resolve().parent.parent / "examples" / "machine_shop.yaml"))
    paths = {k["path"] for k in analysis.knobs_for(m)}
    assert {"machines.uptime", "machines.downtime"} <= paths
    assert analysis.metric_dimension("components.m.lost_work") == "time"


def test_round_pauses_are_in_the_event_log():
    m = Model.from_dict({"components": [{"name": "src", "type": "Source", "params": {"count": 2, "work": "150 min"}},
                                        {"name": "srv", "type": "Server",
                                         "params": {"shifts": [{"from": "08:00", "to": "12:00"}], "off_shift": "pause"}},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    rows = m.run(log_level="debug").event_log.rows()
    kinds = [(row["kind"], row["time"]) for row in rows if row["kind"] in ("pause", "resume")]
    assert kinds == [("pause", 12 * H), ("resume", 32 * H)]


def test_round_a_difference_in_the_last_place_is_no_difference():
    import numpy as np
    from proxim.experiments import ReplicationSet, Scenario, compare

    def reps(name, values):
        rs = ReplicationSet(Scenario(name), list(range(len(values))), [])
        rs.flat = [{"m": v} for v in values]
        return rs
    c = compare(reps("a", [0.3958333333333333] * 3), reps("b", [0.39583333333333337] * 3), "m")
    assert c["mean_diff"] == 0 and c["exact"] and not c["significant"]
    c = compare(reps("a", [0.5] * 3), reps("b", [0.25] * 3), "m")
    assert c["exact"] and c["mean_diff"] == pytest.approx(-0.25)
    assert np.isfinite(c["p_value"])


# ---- items that give up (CMP-12, 2026-12-24) ---------------------------------------------------------------

def test_cmp12_an_item_waits_only_as_long_as_its_patience():
    # five ten-minute jobs at once, one server, fifteen minutes of patience: the first is served at once, the
    # second after ten minutes, and the other three give up at fifteen
    r = run({"patience": "15 min"}, source={"type": "Source", "count": 5, "work": "10 min"})
    s = r.components["srv"]
    assert (s["left"], s["out_count"], r.components["done"]["in_count"]) == (3, 2, 2)
    assert s["left_wait"]["mean"] == pytest.approx(900) and s["left_share"] == pytest.approx(0.6)
    assert r.last_completion == pytest.approx(1200) and r.wip["item"]["current"] == 0


def test_cmp12_those_who_gave_up_can_be_sent_somewhere():
    m = Model.from_dict({"components": [{"name": "src", "type": "Source", "params": {"count": 5, "work": "10 min"}},
                                        {"name": "srv", "type": "Server", "params": {"patience": "15 min"}},
                                        {"name": "done", "type": "Sink"}, {"name": "gone", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"},
                                         {"from": "srv.left", "to": "gone"}]})
    r = m.run()
    assert r.components["gone"]["in_count"] == 3 and r.components["done"]["in_count"] == 2
    assert r.components["gone"]["latency"]["mean"] == pytest.approx(900)
    assert r.components["srv"]["out_count"] == 2


def test_cmp12_the_queue_can_be_cleared_at_closing():
    # six one-hour jobs arrive at 08:00, on duty until noon: four are served, and at noon the other two are
    # sent away, not kept for tomorrow
    shift = [{"from": "08:00", "to": "12:00"}]
    src = {"type": "Source", "count": 6, "work": "1 h", "start": "8 h"}
    r = run({"shifts": shift, "at_closing": "clear"}, source=src)
    assert r.components["srv"]["left"] == 2 and r.components["done"]["in_count"] == 4
    assert r.last_completion == pytest.approx(12 * H) and r.end_time == pytest.approx(12 * H)
    kept = run({"shifts": shift}, source=src)
    assert kept.components["done"]["in_count"] == 6 and kept.last_completion == pytest.approx(34 * H)
    assert "left" not in kept.components["srv"]


def test_cmp12_settings_that_do_nothing_are_warned_about():
    m = Model.from_dict({"components": [{"name": "src", "type": "Source", "params": {"count": 1, "work": 1}},
                                        {"name": "srv", "type": "Server", "params": {"at_closing": "clear"}},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    assert [p.message for p in m.validate()] == ["at_closing does nothing without shifts"]


def test_cmp12_patience_in_a_random_queue_matches_theory():
    # M/M/1 with impatient customers (Erlang-A, one server): arrivals 1 a minute, service 1 minute, patience
    # exponential with mean 1 minute. With all three rates equal the number in system is Poisson-like:
    # p_n = p_0 / n!, so p_0 = 1/e and the share that gives up is 1 - (1 - p_0) = 1/e
    r = run({"service_time": {"dist": "exponential", "mean": 60}, "patience": {"dist": "exponential", "mean": 60}},
            source={"type": "Source", "interarrival": {"dist": "exponential", "mean": 60}}, duration=60 * 60 * 400, seed=4)
    assert r.components["srv"]["left_share"] == pytest.approx(0.3679, abs=0.015)


# ---- items that turn away from a long queue (CMP-12, 2026-12-24) -------------------------------------------

def test_cmp12_an_item_turns_away_from_a_queue_that_is_too_long():
    # five ten-minute jobs at once, one server, balk at two waiting: one is served, two wait, two turn away
    r = run({"balk_at": 2}, source={"type": "Source", "count": 5, "work": "10 min"})
    s = r.components["srv"]
    assert (s["left"], s["balked"], s["out_count"]) == (2, 2, 3)
    assert s["left_wait"]["count"] == 0 and s["left_share"] == pytest.approx(0.4)
    assert r.last_completion == pytest.approx(1800) and r.wip["item"]["current"] == 0
    from proxim import analysis
    text = analysis.report(r)
    assert "turned away on arrival" in text and "never waited" in text


def test_cmp12_balking_and_patience_together():
    # six at once, balk at three waiting, twelve minutes of patience: one served, three wait, two turn away;
    # the second is served at ten minutes and the other two waiting give up at twelve
    r = run({"balk_at": 3, "patience": "12 min"}, source={"type": "Source", "count": 6, "work": "10 min"})
    s = r.components["srv"]
    assert (s["left"], s["balked"], s["out_count"]) == (4, 2, 2)
    assert s["left_wait"]["count"] == 2 and s["left_wait"]["mean"] == pytest.approx(720)


def test_cmp12_balking_matches_the_loss_formulas():
    exp = lambda mean: {"dist": "exponential", "mean": mean}
    # no waiting room at all, two servers, offered load 1.5 erlangs: Erlang B = (a^2/2) / (1 + a + a^2/2) = 0.3103
    r = run({"balk_at": 0, "capacity": 2, "service_time": exp(90)},
            source={"type": "Source", "interarrival": exp(60)}, duration=60 * 60 * 400, seed=5)
    assert r.components["srv"]["left_share"] == pytest.approx(0.3103, abs=0.012)
    assert r.components["srv"]["queue_length"]["mean"] == 0             # nothing ever waits
    # one server and room for two to wait (M/M/1/3) at rho 0.8: (1 - rho) rho^3 / (1 - rho^4) = 0.1734
    r = run({"balk_at": 2, "service_time": exp(48)},
            source={"type": "Source", "interarrival": exp(60)}, duration=60 * 60 * 400, seed=6)
    assert r.components["srv"]["left_share"] == pytest.approx(0.1734, abs=0.012)


def _shared(server, replay=None, source=None, **run):
    src = source or {"replay": replay, "work": 10}
    m = Model.from_dict({"resources": {"crew": {"capacity": server.pop("crew", 1)}},
                         "components": [{"name": "src", "type": "Source", "params": src},
                                        {"name": "srv", "type": "Server", "params": {"resource": "crew", **server}},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    assert not [p for p in m.validate() if "patience" in p.message or "balk" in p.message]
    return m.run(**run)


def test_cmp12_items_waiting_for_a_shared_resource_give_up_too():
    # one crew, 10 s jobs arriving at 0, 1 and 2 s, patience 5 s: the first is served, the others leave at 6 and 7 s
    r = _shared({"patience": 5}, [{"at": 0}, {"at": 1}, {"at": 2}])
    srv = r.components["srv"]
    assert srv["left"] == 2 and srv["left_wait"]["mean"] == 5 and srv["out_count"] == 1
    assert srv["arrived"] == 3 and srv["left_share"] == pytest.approx(2 / 3)
    assert r.items["item"]["left"] == 2 and r.items["item"]["completed"] == 1
    assert r.resources["crew"]["in_use"]["current"] == 0 and srv["queue_length"]["current"] == 0
    # patient enough, they are served in turn: 0-10, 10-20, 20-30
    ok = _shared({"patience": 50}, [{"at": 0}, {"at": 1}, {"at": 2}])
    assert ok.components["srv"]["left"] == 0 and ok.last_completion == 30


def test_cmp12_items_turn_away_from_a_shared_resource_with_too_many_waiting():
    # balk_at 1: the first is served, the second waits, the third finds one waiting and turns away
    r = _shared({"balk_at": 1}, [{"at": 0}, {"at": 1}, {"at": 2}])
    srv = r.components["srv"]
    assert srv["left"] == 1 == srv["balked"] and srv["out_count"] == 2 and r.last_completion == 20
    assert srv["left_wait"]["count"] == 0


def test_cmp12_a_shared_resource_with_no_waiting_room_loses_what_erlang_b_says():
    # 2 crews, 1.5 erlangs, no waiting: 0.3103 turned away
    r = _shared({"balk_at": 0, "crew": 2, "service_time": {"dist": "exponential", "mean": 90}},
                source={"interarrival": {"dist": "exponential", "mean": 60}}, duration=60 * 60 * 300, seed=3)
    assert r.components["srv"]["left_share"] == pytest.approx(0.3103, abs=0.012)


# ---- cold-drive round on giving up, balking and conditional steps (2026-12-24) -----------------------------

def _desk(server, left_to=None, source=None, extra=(), costs=None):
    comps = [{"name": "src", "type": "Source", "params": source or {"count": 10, "interarrival": 60, "kind": "call"}},
             {"name": "desk", "type": "Server", "params": server},
             {"name": "done", "type": "Sink"}, {"name": "gone", "type": "Sink"}, *extra]
    conns = [{"from": "src", "to": "desk"}, {"from": "desk", "to": "done"},
             {"from": "desk.left", "to": left_to or "gone"}]
    if left_to:
        conns.append({"from": left_to, "to": "gone"})
    d = {"components": comps, "connections": conns}
    if costs:
        d["costs"] = costs
    return Model.from_dict(d)


def test_round_an_item_that_left_is_not_one_of_the_completed():
    # ten calls a minute apart, 156 s each, balk at one waiting: five served, five turned away to a Sink.
    # The five that left earn nothing and do not pull the latency down.
    m = _desk({"service_time": 156, "balk_at": 1}, costs={"components": {"desk": {"per_left": 10}},
                                                          "items": {"call": {"value": 20}}})
    r = m.run()
    assert (r.components["done"]["in_count"], r.components["gone"]["in_count"]) == (5, 5)
    assert r.items["call"]["completed"] == 5 and r.items["call"]["left"] == 5
    assert r.items["call"]["latency"]["mean"] == pytest.approx(252)
    assert r.cost["revenue"] == 100 and r.cost["components"]["desk"]["left"] == 50
    assert r.wip["call"]["current"] == 0


def test_round_an_item_served_elsewhere_after_leaving_is_completed():
    m = _desk({"service_time": 156, "balk_at": 1}, left_to="second_line",
              extra=[{"name": "second_line", "type": "Server", "params": {"service_time": 30}}])
    r = m.run()
    assert r.items["call"]["completed"] == 10 and "left" not in r.items["call"]


def test_round_the_share_that_left_is_of_everything_that_arrived():
    # twelve jobs at 00:00, twenty minutes each, on duty for the first hour, cleared at closing; in two hours
    # three are served, nine are sent away at 01:00: nine of twelve
    r = run({"shifts": [{"from": "00:00", "to": "01:00"}], "at_closing": "clear", "service_time": "20 min"},
            source={"type": "Source", "count": 12}, duration=2 * H)
    assert r.components["srv"]["left_share"] == pytest.approx(0.75) and r.components["srv"]["arrived"] == 12
    # and with patience longer than the run: none has left yet, and those still waiting are arrivals too
    r = run({"patience": "10 h", "service_time": "20 min"}, source={"type": "Source", "count": 12}, duration=H)
    assert r.components["srv"]["left_share"] == 0 and r.components["srv"]["arrived"] == 12


def test_round_a_server_coming_free_at_that_instant_takes_the_arrival():
    # arrivals at 0, 60, 120 ... 540 s, three minutes each, no waiting room: 0, 180, 360 and 540 are served
    r = run({"balk_at": 0, "service_time": 180}, source={"type": "Source", "count": 10, "interarrival": 60})
    assert (r.components["srv"]["out_count"], r.components["srv"]["balked"]) == (4, 6)


def test_round_values_that_mean_nothing_are_refused():
    for params, msg in (({"patience": "-2 min"}, "patience must be nothing or more"),
                        ({"balk_at": -1}, "balk_at is a whole number"), ({"balk_at": 1.5}, "balk_at is a whole number")):
        with pytest.raises(ModelError, match=msg):
            run(params, items=1)
    m = _desk({"service_time": 10}, costs={"components": {"desk": {"per_left": 10}}})
    assert any("none can" in p.message for p in m.validate())


def test_round_a_setting_that_does_nothing_is_said_in_the_run_report():
    m = Model.from_dict({"resources": {"crew": {"capacity": 1}},
                         "components": [{"name": "src", "type": "Source", "params": {"count": 3, "work": 1}},
                                        {"name": "srv", "type": "Server", "params": {"at_closing": "clear", "resource": "crew"}},
                                        {"name": "done", "type": "Sink"}],
                         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})
    r = m.run()
    assert any(w["kind"] == "setting_ignored" and "at_closing" in w["message"] for w in analysis.warnings(r))
    assert "at_closing does nothing without shifts" in analysis.report(r)


def test_round_validate_takes_overrides(tmp_path, capsys):
    import yaml
    from proxim.cli import main
    f = tmp_path / "m.yaml"
    f.write_text(yaml.safe_dump(_desk({"service_time": 10}).to_dict()))
    assert main(["validate", str(f), "--override", "desk.at_closing=clear"]) == 0
    assert "at_closing does nothing without shifts" in capsys.readouterr().out


def test_cmp12_a_second_visit_has_its_own_patience():
    # x waits 9 s on its first visit (patience 100 s, so that clock would ring at 101 s), is served, spends 60 s
    # elsewhere and is back in the queue at 80 s behind a 100 s job. The first visit's clock must not take it out
    # at 101 s: it is served at 175 s, within the 100 s of its second wait.
    from proxim.model import Model
    m = Model.from_dict({"name": "twice", "components": [
        {"name": "src", "type": "Source", "params": {"replay": [
            {"at": 0, "attrs": {"s": 10, "seen": 0, "who": "b"}}, {"at": 1, "attrs": {"s": 10, "seen": 0, "who": "x"}},
            {"at": 75, "attrs": {"s": 100, "seen": 1, "who": "c"}}]}},
        {"name": "m", "type": "Merge", "params": {"inputs": ["new", "again"]}},
        {"name": "desk", "type": "Server", "params": {"service_time": {"expr": "item.attrs['s']"}, "patience": "100 s",
                                                       "set": {"seen": {"expr": "item.attrs['seen'] + 1"}}}},
        {"name": "f", "type": "FanOut", "params": {"outputs": ["away", "out"], "policy": "rules", "default": "out",
                                                    "rules": [{"when": "item.attrs['seen'] == 1 and item.attrs['who'] == 'x'", "to": "away"}]}},
        {"name": "away", "type": "Delay", "params": {"delay": "60 s"}},
        {"name": "done", "type": "Sink"}, {"name": "gone", "type": "Sink"}],
        "connections": [{"from": "src", "to": "m.new"}, {"from": "m", "to": "desk"}, {"from": "desk", "to": "f"},
                        {"from": "f.away", "to": "away"}, {"from": "away", "to": "m.again"}, {"from": "f.out", "to": "done"},
                        {"from": "desk.left", "to": "gone"}]})
    r = m.run(duration=400)
    assert r.components["desk"]["left"] == 0
    assert r.components["done"]["in_count"] == 3


def test_ana_sensitivity_tries_each_shift_windows_number_on_duty(capsys):
    # round 17: a desk staffed by two windows; the busy morning is short of hands, the afternoon is not.
    # Sensitivity used to try only `capacity`, which both windows override, and report "no measurable effect".
    from proxim import analysis
    from proxim.model import Model
    m = Model.from_dict({"name": "desk", "components": [
        {"name": "calls", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": "2 min"},
                                                         "profile": [0] * 8 + [3] * 4 + [1] * 4 + [0] * 8}},
        {"name": "agents", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": "10 min"}, "capacity": 6,
                                                         "shifts": [{"from": "08:00", "to": "12:00", "capacity": 6},
                                                                    {"from": "12:00", "to": "16:00", "capacity": 6}]}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "calls", "to": "agents"}, {"from": "agents", "to": "done"}]})
    paths = [k["path"] for k in analysis.knobs_for(m)]
    assert "agents.shifts.0.capacity" in paths and "agents.shifts.1.capacity" in paths
    assert "agents.capacity" not in paths                    # every window has its own number: this one does nothing
    out = analysis.sensitivity(m, {"duration": "10 d"}, "components.agents.wait.mean", replications=3)
    rank = {r["path"]: r for r in out["ranking"]}
    assert rank["agents.shifts.0.capacity"]["improvement"] > 0 and rank["agents.shifts.1.capacity"]["improvement"] > 0
    assert rank["agents.shifts.0.capacity"]["change"] == 7          # one more on duty in that window
    from proxim.cli import main
    assert main(["sensitivity", "examples/cafe_milk.yaml", "--duration", "1 d", "--replications", "1",
                 "--objective", "cost.spend", "--override", "levels.milk.reorder.at=8"]) == 0
    capsys.readouterr()
