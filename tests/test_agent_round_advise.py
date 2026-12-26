"""Cold-drive round 12 (2026-12-25): the cost ledger, a value by lateness and advise, driven from the README alone."""
import pytest

from proxim.advise import AdviseError, advise
from proxim.errors import ModelError
from proxim.model import Model

CFG = {"duration": 40000, "warmup": 2000}


def line(costs, capacity=1, service=6.0, gap=10.0):
    return Model.from_dict({"name": "line", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": gap, "kind": "job"}},
        {"name": "w", "type": "Server", "params": {"service_time": service, "capacity": capacity}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "src", "to": "w"}, {"from": "w", "to": "out"}], "costs": costs})


def test_a_sink_is_paid_for_what_it_receives():
    r = line({"components": {"out": {"per_item": 0.25}}}).run(duration=1000, seed=1)
    assert r.metric("components.out.in_count") > 50
    assert r.cost["components"]["out"]["items"] == pytest.approx(0.25 * r.metric("components.out.in_count"))


def test_a_value_by_lateness_prices_the_benefit_even_when_nothing_is_in_time_now():
    # service 12 s on arrivals every 10 s: one machine falls ever further behind and no job is done in time;
    # two machines do every job in time, and that is the best net, which a value alone must be enough to find
    m = line({"components": {"w": {"per_hour": 1}}, "items": {"job": {"value": {"full": 10, "until": "20 s"}}}},
             service=12.0)
    r = advise(m, {"w.capacity": [1, 2]}, CFG, "items.job.latency.mean", per="1 h")
    assert r["priced"]["best"]["changes"] == {"w.capacity": 2} and r["recommended"]["changes"] == {"w.capacity": 2}
    assert "Nothing in the model prices" not in r["text"]


def test_cheaper_and_no_worse_is_worth_doing():
    # three machines where one does: every job takes its 6 s either way
    m = line({"components": {"w": {"per_hour": 20}}}, capacity=3)
    r = advise(m, {"w.capacity": [1, 2, 3]}, CFG, "items.job.latency.mean", per="1 h")
    assert r["no_regret"]["changes"] == {"w.capacity": 1} and r["no_regret"]["extra_cost"] == pytest.approx(-40)
    assert "saves 40.00 per 1 h" in r["text"] and "stays at" in r["text"]
    assert r["recommended"]["changes"] == {"w.capacity": 1}


def test_the_same_benefit_at_the_same_cost_is_not_called_better():
    m = line({"components": {"w": {"per_hour": 20}}})
    r = advise(m, {"w.capacity": [1, 2]}, CFG, "items.job.throughput", per="1 h")     # 0.1 a second either way
    assert r["no_regret"] is None and "Nothing: no setting tried" in r["text"]
    assert "for someone to judge" not in r["text"]                                    # there are no steps to judge


@pytest.mark.parametrize("kw, says", [
    ({"per": "0 s"}, "length of time"), ({"per": "1 y"}, "a year 365 d"), ({"tolerance": 50}, "share"),
    ({"tolerance": -1}, "share"), ({"count": "items.jobs.completed"}, "count"),
])
def test_what_a_newcomer_gets_wrong_is_said(kw, says):
    with pytest.raises(AdviseError, match=says):
        advise(line({"components": {"w": {"per_hour": 20}}}), {"w.capacity": [1, 2]}, CFG, "items.job.latency.mean", **kw)


@pytest.mark.parametrize("costs, says", [
    ({"components": {"w": {"per_hour": 60, "per_minute": 2}}}, "given twice"),
    ({"components": {"w": {"per_hour": {"amount": 60, "low": 50}}}}, "both ends"),
    ({"components": {"w": {"per_min": 2}}}, "by the minute: per_minute"),
])
def test_a_cost_written_wrongly_is_refused(costs, says):
    with pytest.raises(ModelError, match=says):
        line(costs)


def test_the_report_says_what_it_did_and_in_what_money():
    m = line({"currency": "USD", "components": {"w": {"per_hour": {"amount": 20, "source": "list", "note": "the rate card"}}},
              "items": {"job": {"holding_per_minute": {"amount": 1, "source": "assumed", "low": 0.5, "high": 2}}}}, service=9.5)
    r = advise(m, {"w.capacity": [1, 2]}, CFG, "items.job.latency.mean", per="1 h", check_ranges=False)
    t = r["text"]
    assert "Now: cost.spend 20.00 USD per 1 h" in t and "2 settings tried." in t
    assert "asked not to" in t and "carries a range" not in t
    from proxim.analysis import cost_lines, metric_dimension
    c = "\n".join(cost_lines(m.run(duration=4000, seed=1).cost))
    assert "holding_per_hour 30 to 120" in c and "costs.components.w.per_hour: the rate card" in c
    assert metric_dimension("cost.items.job.in_time") is None
    rnd = advise(m, {"w.capacity": {"type": "int", "low": 1, "high": 4}}, CFG, "items.job.latency.mean", per="1 h",
                 method="random", trials=2, check_ranges=False)
    assert "drawn at random from a space of 4 grid points" in rnd["text"]


def test_a_step_says_how_sure_its_cost_and_gain_are():
    m = Model.from_dict({"name": "q", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": 10}, "kind": "job"}},
        {"name": "w", "type": "Server", "params": {"service_time": {"dist": "exponential", "mean": 8}}},
        {"name": "out", "type": "Sink"}], "connections": [{"from": "src", "to": "w"}, {"from": "w", "to": "out"}],
        "costs": {"components": {"w": {"per_hour": 10}}}})
    step = advise(m, {"w.capacity": [1, 2]}, CFG, "items.job.latency.mean", per="1 h", replications=4)["dearer"][0]
    assert step["extra_cost_pm"] == pytest.approx(0, abs=1e-9)          # a machine-hour costs what it costs
    assert 0 < step["gain_pm"] < step["gain"]                           # the gain varies from run to run
    one = advise(m, {"w.capacity": [1, 2]}, CFG, "items.job.latency.mean", per="1 h", replications=1)
    assert "extra_cost_pm" not in one["dearer"][0] and "±" not in one["text"]
