"""ANA: the run cut into equal spans of time (completed, time taken, in the system), in the results and the report."""
import pytest

from proxim import analysis
from proxim.model import Model
from proxim.results import Results


def shop(source, server=None):
    return Model.from_dict({"components": [
        {"name": "src", "type": "Source", "params": source},
        {"name": "srv", "type": "Server", "params": server or {"service_time": "30 min"}},
        {"name": "done", "type": "Sink"}], "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}]})


def test_ana_the_run_in_spans_counts_what_completed_and_what_was_in_the_system():
    # one job every hour from 1:00, half an hour each, for 6 hours: spans of 15 min (24 of them); a job is done at
    # :30 of each hour (counted in the span that ends then) and in the system for the first two quarters of it
    r = shop({"interarrival": "1 h", "start": 0}).run(duration="6 h")
    tl = r.timeline
    assert tl["bucket"] == 900 and len(tl["rows"]) == 24
    assert [row["completed"] for row in tl["rows"][:10]] == [0, 0, 0, 0, 0, 1, 0, 0, 0, 1]
    assert [row["in_system"] for row in tl["rows"][:8]] == pytest.approx([0, 0, 0, 0, 1, 1, 0, 0])
    assert tl["rows"][5]["latency_mean"] == pytest.approx(1800) and tl["rows"][0]["latency_mean"] is None
    assert sum(row["completed"] for row in tl["rows"]) == r.items["item"]["completed"] == 5


def test_ana_a_queue_that_builds_shows_in_the_spans_and_in_the_report():
    # 48 one-hour jobs at once on one server: two days in spans of 2 h; two done in each, each later than the last
    r = shop({"count": 48, "interarrival": 0}, {"service_time": "1 h"}).run()
    rows = r.timeline["rows"]
    assert r.timeline["bucket"] == 7200 and [row["completed"] for row in rows] == [2] * 24
    assert rows[0]["latency_mean"] == pytest.approx(1.5 * 3600) and rows[-1]["latency_mean"] == pytest.approx(47.5 * 3600)
    assert rows[0]["in_system"] == pytest.approx(47.5) and rows[-1]["in_system"] == pytest.approx(1.5)   # 48 then 47; 2 then 1
    text = analysis.report(r)
    assert "## Over time" in text and "| Mon 00:00 | 2 |" in text and "| Tue 22:00 | 2 |" in text
    again = Results.from_dict(r.to_dict())
    assert again.timeline == r.timeline and "## Over time" in analysis.report(again)


def test_ana_the_spans_start_after_the_warm_up_and_a_part_span_is_marked():
    r = shop({"interarrival": "10 min", "start": 0}, {"service_time": "5 min"}).run(duration="13 h", warmup="30 min")
    rows = r.timeline["rows"]
    assert rows[0]["start"] == 1800 and r.timeline["bucket"] == 3600
    assert rows[0]["completed"] == 3 and rows[1]["completed"] == 6          # half an hour, then whole hours
    assert "Mon 00:30 (part)" in analysis.report(r)
    assert sum(row["completed"] for row in rows) == r.items["item"]["completed"]


def test_ana_no_spans_when_nothing_completed_or_the_run_is_one_span():
    assert shop({"interarrival": "1 h", "start": 0}, {"service_time": "10 h"}).run(duration="2 h").timeline is None


def test_cmp_a_schedule_holds_on_some_days_only():
    # weekdays at 07:00, weekends at 09:00, every day at 12:00, over two weeks from Monday
    m = Model.from_dict({"components": [
        {"name": "src", "type": "Source", "params": {"schedule": ["mon-fri 07:00", "sat,sun 09:00", "12:00"]}},
        {"name": "done", "type": "Sink", "params": {"keep_items": True}}], "connections": [{"from": "src", "to": "done"}]})
    at = [i["created"] for i in m.run(duration="14 d").components["done"]["items"]]
    assert len(at) == 2 * (5 + 2 + 7)
    assert [t / 3600 for t in at[:4]] == [7, 12, 24 + 7, 24 + 12]
    assert [t / 3600 - 5 * 24 for t in at if 5 * 86400 <= t < 6 * 86400] == [9, 12]            # the first Saturday
    from proxim.errors import ModelError
    with pytest.raises(ModelError, match="schedule"):
        Model.from_dict({"components": [{"name": "src", "type": "Source", "params": {"schedule": ["someday 07:00"]}},
                                        {"name": "done", "type": "Sink"}], "connections": [{"from": "src", "to": "done"}]})


def _cli(capsys, *args):
    from proxim.cli import main
    try:
        code = main(list(args))
    except SystemExit as e:
        code = e.code
    got = capsys.readouterr()
    return code, got.out, got.err


def _priced(tmp_path):
    import yaml
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump({"name": "t", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": 10, "kind": "job"}},
        {"name": "srv", "type": "Server", "params": {"service_time": 8}},
        {"name": "done", "type": "Sink"}], "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}],
        "costs": {"components": {"srv": {"per_hour": 36}}}}))
    return str(path)


def test_exp_a_metric_of_ones_own_is_worked_out_from_the_others(tmp_path, capsys):
    # one job every 10 s for an hour at 36 an hour: 360 arrive, 359 are done, so 36 / 359 = 0.1003 a job
    model = _priced(tmp_path)
    code, out, _err = _cli(capsys, "experiment", model, "--duration", "1 h", "--replications", "1", "--compact",
                           "--metric", 'per_job=m["cost.spend"] / m["items.job.completed"]')
    assert code == 0 and "per_job" in out and "0.1003" in out
    code, out, err = _cli(capsys, "experiment", model, "--duration", "1 h", "--replications", "3", "--sweep", "srv.capacity=1,2",
                          "--metric", 'per_job=m["cost.spnd"] / 2')
    assert code != 0 and "cost.spnd" in (out + err) and 'm["path"]' in (out + err)


def test_sil_swap_compare_runs_both_sides_with_the_overrides(tmp_path, capsys):
    model = _priced(tmp_path)
    args = ["swap-compare", model, "--duration", "1 h", "--replications", "1", "--swap", "srv={type: Server, params: {service_time: 4}}",
            "--metric", "components.srv.utilization", "--format", "json"]
    import json
    plain = json.loads(_cli(capsys, *args)[1])
    slow = json.loads(_cli(capsys, *args, "--override", "src.interarrival=20")[1])
    assert json.dumps(plain) != json.dumps(slow)                        # half the arrivals: both sides half as busy


def test_ana_the_spans_say_which_kinds_completed():
    # letters every hour from 1:00, parcels every two hours from 2:00, half an hour each on two clerks, for 6 hours
    m = Model.from_dict({"components": [
        {"name": "letters", "type": "Source", "params": {"interarrival": "1 h", "kind": "letter"}},
        {"name": "parcels", "type": "Source", "params": {"interarrival": "2 h", "kind": "parcel"}},
        {"name": "desk", "type": "Server", "params": {"service_time": "30 min", "capacity": 2}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "letters", "to": "desk"}, {"from": "parcels", "to": "desk"}, {"from": "desk", "to": "done"}]})
    r = m.run(duration="6 h")
    rows = r.timeline["rows"]
    assert sum(row["by_kind"]["letter"] for row in rows) == 5 and sum(row["by_kind"]["parcel"] for row in rows) == 2
    assert rows[5]["by_kind"] == {"letter": 1, "parcel": 0} and rows[9]["by_kind"] == {"letter": 1, "parcel": 1}   # 1:30 and 2:30
    assert all(row["completed"] == sum(row["by_kind"].values()) for row in rows)
    text = analysis.report(r)
    assert "| in the system (mean) | letter | parcel |" in text
    assert "by_kind" not in shop({"interarrival": "1 h"}).run(duration="6 h").timeline["rows"][0], "one kind: no split"


def test_ana_each_hour_of_the_week_over_all_the_weeks():
    # a job at 09:00 on Monday and on Thursday, each week for three weeks; Monday's take 1 h, Thursday's 2 h
    r = shop({"schedule": ["mon 09:00", "thu 09:00"]},
             {"service_time": {"expr": "3600 if now % 604800 < 86400 else 7200"}}).run(duration="21 d")
    week = r.timeline["hour_of_week"]
    assert len(week) == 168 and sum(h["completed"] for h in week) == 6
    assert week[9] == {"hour": 9, "completed": 3, "latency_mean": pytest.approx(3600)}          # done at Mon 10:00: the hour from 09:00
    assert week[3 * 24 + 10] == {"hour": 82, "completed": 3, "latency_mean": pytest.approx(7200)}  # done at Thu 11:00
    text = analysis.report(r)
    assert "most completed from Mon 09:00 (3 completed, mean 1 h)" in text and "slowest from Thu 10:00 (3 completed, mean 2 h)" in text
    assert "hour_of_week" not in shop({"interarrival": "1 h"}).run(duration="6 h").timeline
