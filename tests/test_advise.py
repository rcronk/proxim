"""EXP-9: what to change given costs and benefits; the cost ledger (ANA-7b); a value that depends on lateness (ANA-7c)."""
import pytest

from proxim import costing
from proxim.advise import AdviseError, advise
from proxim.errors import ModelError
from proxim.mcp_server import Session
from proxim.model import Model


def shop(costs, service=8.0, capacity=1):
    return Model.from_dict({"name": "shop", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 10}, "kind": "job"}},
        {"name": "m", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": service},
                                                   "capacity": capacity}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "src", "to": "m"}, {"from": "m", "to": "out"}], "costs": costs})


def test_ana7b_an_amount_carries_its_source_and_range():
    m = shop({"components": {"m": {"per_hour": {"amount": 6, "source": "list"},
                                   "per_item": {"amount": 0.1, "source": "assumed", "low": 0.05, "high": 0.3}}}})
    assert m.costs["components"]["m"]["per_item"] == 0.1
    assert m.costs["ledger"]["components.m.per_item"] == {"source": "assumed", "low": 0.05, "high": 0.3}
    assert costing.ranges(m.costs) == {"costs.components.m.per_item": (0.05, 0.3)}
    assert Model.from_dict(m.to_dict()).costs == m.costs                       # it survives a round trip
    r = m.run(duration=3600, seed=1)
    from proxim.analysis import cost_lines
    text = "\n".join(cost_lines(r.cost))
    assert "the price is" in text and "assumed (per_item 0.05 to 0.3)" in text and "share of spend" in text


def test_ana7b_a_range_by_the_minute_is_kept_by_the_hour():
    m = shop({"items": {"job": {"holding_per_minute": {"amount": 1, "source": "assumed", "low": 0.5, "high": 2}}}})
    assert m.costs["items"]["job"]["holding_per_hour"] == 60
    assert costing.ranges(m.costs) == {"costs.items.job.holding_per_hour": (30, 120)}


@pytest.mark.parametrize("bad, says", [
    ({"components": {"m": {"per_hour": {"amount": 6, "source": "guess"}}}}, "measured, list, assumed"),
    ({"components": {"m": {"per_hour": {"amount": 6, "low": 7, "high": 9}}}}, "outside its own range"),
    ({"components": {"m": {"per_hour": {"source": "list"}}}}, "amount: 10"),
    ({"components": {"m": {"per_hour": 6}}, "ledger": {"components.m.per_item": {"source": "list"}}}, "not an amount"),
    ({"items": {"job": {"value": {"full": 5}}}}, "until"),
    ({"items": {"job": {"value": {"full": 5, "until": "1 h", "zero_at": "5 min"}}}}, "zero_at is before until"),
])
def test_ana7b_a_bad_ledger_entry_says_what_is_wrong(bad, says):
    with pytest.raises(ModelError, match=says):
        shop(bad)


def test_ana7c_value_falls_with_lateness():
    assert costing.worth(5, [1, 2, 3]) == 15
    cliff = {"full": 5.0, "until": 60.0}
    assert costing.worth(cliff, [10, 60, 61]) == 10
    slope = {"full": 4.0, "until": 60.0, "zero_at": 120.0}
    assert costing.worth(slope, [30, 90, 120, 500]) == pytest.approx(4 + 2 + 0 + 0)


def test_ana7c_a_run_earns_by_how_late_its_items_were():
    flat = shop({"items": {"job": {"value": 1}}}).run(duration=20000, seed=2)
    late = shop({"items": {"job": {"value": {"full": 1, "until": "20 s", "zero_at": "60 s"}}}}).run(duration=20000, seed=2)
    done = flat.cost["items"]["job"]["completed"]
    assert flat.cost["revenue"] == done
    share = late.cost["items"]["job"]["in_time"]
    assert 0.3 < share < 0.9
    assert share * done < late.cost["revenue"] < done                          # the late ones earn part, or nothing
    # an override of the amount keeps the curve
    twice = shop({"items": {"job": {"value": {"full": 1, "until": "20 s", "zero_at": "60 s"}}}}) \
        .with_overrides({"costs.items.job.value": 2}).run(duration=20000, seed=2)
    assert twice.cost["revenue"] == pytest.approx(2 * late.cost["revenue"])


CFG = {"duration": 40000, "warmup": 2000}


def test_exp9_a_change_that_costs_nothing_is_found_without_a_price_of_the_benefit():
    # a faster setting of the same machine at the same hourly price: no regret; a second machine costs more
    m = shop({"components": {"m": {"per_hour": 10}}}, service=8.0)
    r = advise(m, {"m.service_time": {"type": "scale", "low": 0.75, "high": 1.0, "steps": 2}, "m.capacity": [1, 2]},
               CFG, "items.job.latency.mean", per="1 h", replications=3)
    assert r["better"] == "lower" and r["count"] == "items.job.completed"
    free = r["no_regret"]
    assert free["changes"] == {"m.service_time": 0.75} and abs(free["extra_cost"]) < 1e-6 and free["gain"] > 5
    assert r["recommended"]["changes"] == free["changes"]
    step = r["dearer"][0]                                                      # the next level: the second machine
    assert step["changes"] == {"m.capacity": 2} and step["extra_cost"] == pytest.approx(10, rel=0.01)
    assert step["per_item"] == pytest.approx(10 / 360, rel=0.1)                # 360 jobs an hour
    # the step pays when a job's hour is worth more than what it costs per job-hour saved
    assert step["breakeven_per_item_hour"] == pytest.approx(step["extra_cost"] / (360 * step["gain"] / 3600), rel=0.1)
    assert "priced" not in r and "Worth doing whatever" in r["text"] and "The trade to judge first" in r["text"]


def test_exp9_a_priced_benefit_gives_one_answer_and_says_when_it_depends_on_a_guess():
    def model(holding):
        return shop({"components": {"m": {"per_hour": 10}}, "items": {"job": {"holding_per_hour": holding}}}, service=8.0)
    space = {"m.capacity": [1, 2]}
    # a job's hour is surely worth much more than the machine: the second machine, at either end of the range
    sure = advise(model({"amount": 400, "source": "assumed", "low": 200, "high": 800}), space, CFG,
                  "items.job.latency.mean", per="1 h")
    assert sure["priced"]["holds"] and sure["priced"]["best"]["changes"] == {"m.capacity": 2}
    assert sure["recommended"]["changes"] == {"m.capacity": 2} and "both ends" in sure["recommended"]["why"]
    # the range straddles the break-even (30 s saved on 360 jobs an hour against 10 an hour: about 3.3): it depends, and the trade is put as a question
    unsure = advise(model({"amount": 100, "source": "assumed", "low": 1, "high": 800}), space, CFG,
                    "items.job.latency.mean", per="1 h")
    d = unsure["priced"]["depends_on"][0]
    assert not unsure["priced"]["holds"] and d["amount"] == "costs.items.job.holding_per_hour"
    assert d["at_low"]["changes"] == {} and d["at_high"]["changes"] == {"m.capacity": 2}
    assert d["trade"]["extra_cost"] == pytest.approx(10, rel=0.01) and unsure["recommended"] is None
    assert "Is that worth it?" in unsure["text"]
    low, high = (advise(model(v), space, CFG, "items.job.latency.mean", per="1 h")["priced"]["best"]["changes"]
                 for v in (1, 800))
    assert low == {} and high == {"m.capacity": 2}                             # each end, run on its own, agrees


def test_exp9_needs_costs_and_a_duration():
    with pytest.raises(AdviseError, match="no costs"):
        advise(shop(None), {"m.capacity": [1, 2]}, CFG, "items.job.latency.mean")
    with pytest.raises(AdviseError, match="duration"):
        advise(shop({"components": {"m": {"per_hour": 1}}}), {"m.capacity": [1, 2]}, {}, "items.job.latency.mean")
    with pytest.raises(AdviseError, match="benefit"):
        advise(shop({"components": {"m": {"per_hour": 1}}}), {"m.capacity": [1, 2]}, CFG, "items.job.latency.avg")


def test_exp9_through_the_session_and_the_command_line(tmp_path, capsys):
    s = Session()
    mid = s.create_model("shop")["model_id"]
    s.add_component(mid, "src", "Source", {"interarrival": {"dist": "exponential", "mean": 10}, "kind": "job"})
    s.add_component(mid, "m", "Server", {"service_time": {"dist": "exponential", "mean": 8}})
    s.add_component(mid, "out", "Sink")
    s.connect(mid, "src", "m"); s.connect(mid, "m", "out")
    s.set_costs(mid, {"components": {"m": {"per_hour": 10}},
                      "items": {"job": {"holding_per_hour": {"amount": 400, "source": "assumed", "low": 200, "high": 800}}}})
    r = s.advise(mid, {"m.capacity": [1, 2]}, "items.job.latency.mean", per="1 h", duration=40000, warmup=2000)
    assert r["recommended"]["changes"] == {"m.capacity": 2}
    assert s.describe_model(r["recommended"]["model_id"])["components"]
    path = tmp_path / "shop.yaml"
    shop({"components": {"m": {"per_hour": 10}}}).save(path)
    from proxim.cli import main
    assert main(["advise", str(path), "--duration", "40000", "--warmup", "2000", "--benefit", "items.job.latency.mean",
                 "--space", "{m.capacity: [1, 2]}", "--per", "1 h"]) == 0
    assert "Costs more and does better" in capsys.readouterr().out


def test_exp9_a_limit_leaves_out_the_settings_that_do_not_keep_to_it():
    # slowing the machine saves nothing here, but a cheaper, slower machine does: the limit rules it out
    m = shop({"components": {"m": {"per_busy_hour": 10}}}, service=6.0)
    space = {"m.service_time": {"type": "scale", "low": 0.5, "high": 1.5, "steps": 3}}
    free = advise(m, space, CFG, "items.job.latency.mean", per="1 h")
    assert [x["changes"] for x in free["dearer"]] == [] and free["no_regret"]["changes"] == {"m.service_time": 0.5}
    kept = advise(m, space, CFG, "components.m.utilization", better="higher", per="1 h",
                  constraints=[{"metric": "items.job.latency.mean", "max": "30 s"}])
    refused = kept["constraints"]["refused"]
    assert [p["params"] for p in refused] == [{"m.service_time": 1.5}]            # 9 s of work every 10 s: far over
    assert all(c["params"] != {"m.service_time": 1.5} for c in kept["candidates"])
    assert "1 of 3 settings do not keep to it" in kept["text"]
    with pytest.raises(AdviseError, match="constraint"):
        advise(m, space, CFG, "items.job.latency.mean", constraints=[{"metric": "items.job.latency.avg", "max": 1}])


def test_exp9_watched_metrics_ride_along_at_every_setting_and_step():
    m = shop({"components": {"m": {"per_hour": 10}}}, service=8.0)
    watch = ["items.job.latency.p90", "components.m.utilization"]
    r = advise(m, {"m.capacity": [1, 2]}, CFG, "items.job.latency.mean", per="1 h", replications=2, watch=watch)
    assert r["watch"] == watch
    now, step = r["now"]["watch"], r["dearer"][0]["watch"]
    assert step["items.job.latency.p90"] < now["items.job.latency.p90"]        # the second machine shortens the tail too
    assert step["components.m.utilization"] == pytest.approx(now["components.m.utilization"] / 2, rel=0.1)
    assert all(set(c["watch"]) == set(watch) for c in r["candidates"])
    assert "items.job.latency.p90" in r["text"].split("Now:")[1].split("\n")[0]       # in the line about now
    header = next(line for line in r["text"].splitlines() if line.startswith("| step"))
    assert "items.job.latency.p90" in header and "components.m.utilization" in header
    with pytest.raises(AdviseError, match="watch"):
        advise(m, {"m.capacity": [1, 2]}, CFG, "items.job.latency.mean", per="1 h", replications=2, watch=["items.job.nothing"])


def two_lines(costs):
    """Two kinds of job, each with its own machine: a change to one machine does nothing for the other's jobs."""
    return Model.from_dict({"name": "two", "components": [
        {"name": "sa", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 10}, "kind": "a"}},
        {"name": "sb", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 10}, "kind": "b"}},
        {"name": "ma", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": 6}, "capacity": 2}},
        {"name": "mb", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": 6}, "capacity": 2}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "sa", "to": "ma"}, {"from": "sb", "to": "mb"}, {"from": "ma", "to": "out"}, {"from": "mb", "to": "out"}],
        "costs": costs})


def test_exp9_a_watched_metric_that_counts_stops_a_saving_that_hurts_it_from_being_free():
    m = two_lines({"components": {"ma": {"per_hour": 10}, "mb": {"per_hour": 10}}})
    space = {"ma.capacity": [1, 2], "mb.capacity": [1, 2]}
    # with only kind a's wait as the benefit, a machine less for kind b saves money and costs "nothing"
    alone = advise(m, space, CFG, "items.a.latency.mean", per="1 h", replications=3)
    assert alone["no_regret"]["changes"] == {"mb.capacity": 1} and "efficient" not in alone
    # with kind b's wait counted too, nothing is free, and every setting is one no other beats
    both = advise(m, space, CFG, "items.a.latency.mean", per="1 h", replications=3, watch=[{"metric": "items.b.latency.mean"}])
    assert both["no_regret"] is None and both["counted"] == {"items.b.latency.mean": "lower"}
    rows = {tuple(sorted(x["changes"].items())): x for x in both["efficient"]}
    assert len(rows) == 4 and rows[()]["now"] is True
    assert rows[(("mb.capacity", 1),)]["worse"] == ["items.b.latency.mean"]
    assert set(rows[(("ma.capacity", 1), ("mb.capacity", 1))]["worse"]) == {"items.a.latency.mean", "items.b.latency.mean"}
    assert [x["cost"] for x in both["efficient"]] == sorted(x["cost"] for x in both["efficient"])
    assert "no other beats" in both["text"] and "worse: items.b.latency.mean" in both["text"]
    with pytest.raises(AdviseError, match="lower\\|higher"):
        advise(m, space, CFG, "items.a.latency.mean", per="1 h", watch=[{"metric": "items.b.latency.mean", "better": "up"}])


def test_exp9_a_setting_beaten_on_everything_is_left_out_of_the_efficient_ones():
    # a slower machine at the same price is beaten by now on both waits and saves nothing
    m = two_lines({"components": {"ma": {"per_hour": 10}, "mb": {"per_hour": 10}}})
    r = advise(m, {"ma.service_time": {"type": "scale", "low": 1.0, "high": 1.3, "steps": 2}}, CFG, "items.a.latency.mean",
               per="1 h", replications=3, watch=[{"metric": "items.b.latency.mean", "better": "lower"}])
    assert [bool(x.get("now")) for x in r["efficient"]] == [True]
