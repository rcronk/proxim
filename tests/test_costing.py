"""ANA-7: a run priced by the model's costs section. Deterministic expectations are worked by hand."""
import pytest

from proxim import analysis
from proxim.errors import ModelError
from proxim.experiments import RunConfig
from proxim.model import Model
from proxim.optimize import optimize


def shop(costs, server=None, source=None, resources=None):
    d = {"components": [{"name": "src", "type": "Source", "params": source or {"count": 10, "work": "1 h", "kind": "job"}},
                        {"name": "srv", "type": "Server", "params": server or {}},
                        {"name": "done", "type": "Sink"}],
         "connections": [{"from": "src", "to": "srv"}, {"from": "srv", "to": "done"}], "costs": costs}
    if resources:
        d["resources"] = resources
    return Model.from_dict(d)


COSTS = {"currency": "EUR", "components": {"srv": {"per_hour": 20, "per_busy_hour": 5, "per_item": 2}},
         "items": {"job": {"value": 50, "holding_per_hour": 1}}}


def test_ana7_a_batch_is_priced_from_its_hours_items_and_waiting():
    # ten one-hour jobs on one server take ten hours: 10 h x 20 for being there, 10 h x 5 for being busy,
    # 10 x 2 for the items; the jobs leave after 1, 2, ... 10 h, 55 item-hours in the shop at 1 each
    c = shop(COSTS).run().cost
    assert c["components"]["srv"] == pytest.approx({"provided": 200, "busy": 50, "items": 20, "total": 270,
                                                    "server_hours": 10, "busy_hours": 10})
    assert c["items"]["job"] == pytest.approx({"completed": 10, "revenue": 500, "holding": 55, "item_hours": 55,
                                                "waiting_hours": 45})          # 0 + 1 + ... + 9 h in the queue
    assert (c["spend"], c["holding"], c["total"]) == pytest.approx((270, 55, 325))
    assert (c["revenue"], c["net"]) == pytest.approx((500, 175))
    assert (c["per_hour"], c["net_per_hour"], c["per_item"]) == pytest.approx((32.5, 17.5, 32.5))
    assert c["currency"] == "EUR"


def test_ana7_a_server_on_shifts_is_paid_for_its_hours_on_duty():
    # 20 one-hour jobs, on duty 08:00 to 17:00: done Wednesday 10:00 after 20 hours on duty out of 58
    m = shop({"components": {"srv": {"per_hour": 10}}}, source={"count": 20, "work": "1 h"},
             server={"shifts": [{"days": "mon-fri", "from": "08:00", "to": "17:00"}]})
    assert m.run().cost["components"]["srv"]["provided"] == pytest.approx(200)


def test_ana7_a_shared_resource_is_paid_per_slot():
    # four one-hour jobs on a pool of two: two hours, four slot-hours provided and four busy
    m = shop({"resources": {"pool": {"per_hour": 3, "per_busy_hour": 1, "per_item": 0.5}}},
             source={"count": 4, "work": "1 h"}, server={"resource": "pool"},
             resources={"pool": {"kind": "counted", "capacity": 2}})
    assert m.run().cost["resources"]["pool"] == pytest.approx(
        {"provided": 12, "busy": 4, "items": 2, "total": 18, "server_hours": 4, "busy_hours": 4})


def test_a_model_without_costs_has_no_cost():
    r = shop(None).run()
    assert r.cost is None and "cost" not in r.to_dict() and "## Cost" not in analysis.report(r)
    assert not any(k.startswith("cost") for k in r.metrics_flat())


def test_costs_survive_yaml_and_show_in_the_report_and_metrics():
    m = Model.from_yaml(shop(COSTS).to_yaml())
    assert m.costs == shop(COSTS).costs
    r = m.run()
    text = analysis.report(r)
    assert "## Cost" in text and "325.00 EUR" in text and "net per hour" in text
    flat = r.metrics_flat()
    assert flat["cost.total"] == pytest.approx(325) and flat["cost.components.srv.total"] == pytest.approx(270)
    assert type(r).from_dict(r.to_dict()).cost == r.cost


def test_costs_can_be_overridden():
    m = shop(COSTS).with_overrides({"costs.components.srv.per_hour": 30, "costs.items.job.value": None})
    c = m.run().cost
    assert c["components"]["srv"]["provided"] == pytest.approx(300) and c["revenue"] == 0
    m = shop(None).with_overrides({"costs.components.srv.per_item": 1})
    assert m.run().cost["total"] == pytest.approx(10)
    with pytest.raises(ModelError, match="costs.<components"):
        shop(COSTS).with_overrides({"costs.srv.per_hour": 3})


@pytest.mark.parametrize("costs, said", [
    ({"components": {"srvv": {"per_hour": 1}}}, "did you mean 'srv'"),
    ({"components": {"srv": {"hourly": 1}}}, "did you mean 'per_hour'"),
    ({"components": {"srv": {"per_hour": "20 EUR"}}}, "not a number"),
    ({"components": {"srv": {"per_hour": -1}}}, "cannot be negative"),
    ({"items": {"job": {"revenue": 5}}}, "did you mean 'value'"),
    ({"component": {"srv": {"per_hour": 1}}}, "did you mean 'components'"),
    ({"components": {"srv": 20}}, "must be a mapping"),
    ({"resources": {"srv": {"per_hour": 1}}}, "it is a component"),
])
def test_mistakes_in_costs_are_refused(costs, said):
    with pytest.raises(ModelError, match=said):
        shop(costs).run()


def test_a_server_on_a_shared_resource_is_priced_at_the_resource():
    m = shop({"components": {"srv": {"per_hour": 3}}}, server={"resource": "pool"},
             resources={"pool": {"kind": "counted", "capacity": 2}})
    with pytest.raises(ModelError, match="costs.resources.pool"):
        m.run()


def test_ana7_the_optimizer_trades_servers_against_waiting():
    # M/M/c with ten arrivals an hour and six-minute services, a server 30 an hour, an item in the system 20 an
    # hour. Queueing theory: two servers hold 4/3 items (60 + 26.7 = 86.7 an hour), three hold 1.045 (110.9)
    m = shop({"components": {"srv": {"per_hour": 30}}, "items": {"job": {"holding_per_hour": 20}}},
             source={"interarrival": {"dist": "exponential", "mean": "6 min"}, "kind": "job"},
             server={"capacity": 2, "service_time": {"dist": "exponential", "mean": "6 min"}})
    res = optimize(m, {"srv.capacity": {"type": "int", "low": 2, "high": 4}}, objective="cost.per_hour",
                   config=RunConfig(duration=400 * 3600, warmup=20 * 3600), trials=3, replications=3, method="grid",
                   parallel=False)
    assert res["best"]["params"]["srv.capacity"] == 2
    assert res["best"]["objective"]["mean"] == pytest.approx(86.7, rel=0.05)
    by_cap = {t["params"]["srv.capacity"]: t["objective"]["mean"] for t in res["trials"]}
    assert by_cap[3] == pytest.approx(110.9, rel=0.05)


def test_costs_through_the_mcp_session():
    from proxim.mcp_server import Session, ToolError
    s = Session()
    mid = s.import_model(shop(None).to_yaml())["model_id"]
    with pytest.raises(ToolError, match="did you mean 'srv'"):
        s.set_costs(mid, {"components": {"serv": {"per_hour": 1}}})
    s.set_costs(mid, COSTS)
    assert s.describe_model(mid)["costs"]["items"]["job"]["value"] == 50
    run = s.run(mid)
    assert run["summary"]["cost"]["total"] == pytest.approx(325) and run["summary"]["cost"]["currency"] == "EUR"
    assert s.get_metric(run["result_id"], "cost.net") == pytest.approx(175)
    s.set_parameter(mid, "costs.components.srv.per_hour", 0)
    assert s.run(mid)["summary"]["cost"]["total"] == pytest.approx(125)
    s.set_costs(mid, None)
    assert "cost" not in s.run(mid)["summary"]


def test_costs_through_the_cli(tmp_path, capsys):
    from proxim.cli import main
    path = tmp_path / "shop.yaml"
    path.write_text(shop(COSTS).to_yaml())
    assert main(["run", str(path), "--override", "costs.components.srv.per_hour=30"]) == 0
    out = capsys.readouterr().out
    assert "## Cost" in out and "425.00 EUR" in out
    assert main(["experiment", str(path), "--scenario", "two:srv.capacity=2", "--metric", "cost.total",
                 "--replications", "1"]) == 0
    assert "cost.total" in capsys.readouterr().out


# ---- from the cold-drive round on costs (2026-12-24) -------------------------------------------------------

def test_round_a_price_by_the_minute_and_a_cost_of_waiting_alone():
    # 0.5 a minute is 30 an hour; waiting 2 an hour over the 45 h the ten jobs spent in the queue
    c = shop({"components": {"srv": {"per_minute": 0.5, "per_busy_minute": 0.1}},
              "items": {"job": {"waiting_per_hour": 2}}}).run().cost
    assert c["components"]["srv"]["provided"] == pytest.approx(300) and c["components"]["srv"]["busy"] == pytest.approx(60)
    assert c["holding"] == pytest.approx(90) and c["items"]["job"]["waiting_hours"] == pytest.approx(45)


def test_round_unknown_sections_kinds_and_serverless_components():
    d = shop(COSTS).to_dict()
    d["cost"] = d.pop("costs")
    with pytest.raises(ModelError, match="unknown section 'cost' in the model; did you mean 'costs'"):
        Model.from_dict(d)
    m = shop({"items": {"jobs": {"value": 10}}})
    assert [p.message for p in m.validate()] == [
        "costs.items prices the kind 'jobs', which nothing in the model makes; did you mean 'job'?"]
    with pytest.raises(ModelError, match="a Sink has no servers to pay by the hour"):
        shop({"components": {"done": {"per_hour": 5}}}).run()
    assert shop({"components": {"done": {"per_item": 1}}}).run().cost["components"]["done"]["server_hours"] is None
    with pytest.raises(ModelError, match="^costs.components names 'nosuch'"):
        shop(COSTS).with_overrides({"costs.components.nosuch.per_hour": 5})
    with pytest.raises(ModelError, match="the section is costs"):
        shop(COSTS).with_overrides({"cost.components.srv.per_hour": 5})
    with pytest.raises(ModelError) as e:
        shop({"components": {"srvv": {"per_hour": 1}}}).run()
    assert "None" not in str(e.value)


def test_round_cost_metrics_are_all_listed_and_carry_money():
    r = shop(COSTS).run()
    flat = r.metrics_flat()
    assert flat["cost.items.job.holding"] == pytest.approx(55) and flat["cost.components.srv.items"] == pytest.approx(20)
    assert analysis.metric_dimension("cost.per_hour") == "money"
    assert analysis.metric_dimension("cost.components.srv.server_hours") == "hours"
    text = analysis.report(r)
    assert "32.50 EUR" in text and "every clock hour" in text and "Totals grow with the length of the run" in text


def test_round_constraints_take_units_and_say_what_failed(tmp_path, capsys):
    from proxim.cli import main
    from proxim.optimize import OptimizeError, _check_constraints
    ok, detail = _check_constraints([{"metric": "items.job.wait.p95", "max": "1 min"}], {"items.job.wait.p95": 75.0})
    assert not ok and detail[0]["max"] == 60.0
    with pytest.raises(OptimizeError, match="is not a number or a time"):
        _check_constraints([{"metric": "items.job.wait.p95", "max": "soon"}], {"items.job.wait.p95": 75.0})
    path = tmp_path / "shop.yaml"
    path.write_text(shop(COSTS).to_yaml())
    assert main(["optimize", str(path), "--objective", "cost.total", "--space", "{srv.capacity: {type: int, low: 1, high: 2}}",
                 "--constraints", "[{metric: last_completion, max: 6 h}]", "--method", "grid", "--trials", "2"]) == 0
    out = capsys.readouterr().out
    assert "no: last_completion = 10 h over 6 h" in out and "cost.total (minimized)" in out
    assert main(["optimize", str(path), "--objective", '{expr: "cost.spend / 2"}', "--space",
                 "{srv.capacity: {type: int, low: 1, high: 2}}", "--method", "grid", "--trials", "2"]) != 0
    assert 'm["cost.spend"]' in capsys.readouterr().err


def test_round_relative_change_has_the_sign_of_the_change_when_the_baseline_is_negative():
    from proxim.experiments import ReplicationSet, Scenario, compare

    def reps(name, values):
        rs = ReplicationSet(Scenario(name), list(range(len(values))), [])
        rs.flat = [{"m": v} for v in values]
        return rs
    c = compare(reps("a", [-100.0, -110.0, -90.0]), reps("b", [10.0, 12.0, 8.0]), "m")
    assert c["relative_change"] == pytest.approx(1.1)


def test_round_hours_speak_of_hours_and_parameters_of_their_neighbours():
    with pytest.raises(ModelError, match="unknown day 'fry' in hours"):
        shop(None, source={"interarrival": 1, "hours": [{"days": "mon-fry", "from": "07:00", "to": "15:00"}]})
    with pytest.raises(ModelError, match="a window of hours has days, from and to"):
        shop(None, source={"interarrival": 1, "hours": [{"start": "07:00", "to": "15:00"}]})
    with pytest.raises(ModelError, match="'shifts': did you mean 'hours'"):
        shop(None, source={"interarrival": 1, "shifts": [{"from": "07:00", "to": "15:00"}]})
    with pytest.raises(ModelError, match="'capacty': did you mean 'capacity'"):
        shop(None, server={"capacty": 2})


def test_round_a_mistyped_metric_in_a_map_is_named(tmp_path):
    from proxim.errors import MetricError
    from proxim.importers.base import MeasurementRun
    from proxim.validation import compare_to_measurements
    run = MeasurementRun(source="csv")
    run.add("srv", duration=1.0)
    with pytest.raises(MetricError, match="last_completion"):
        compare_to_measurements(shop(None).run(), run, {"last_completio": 36000})


def test_round_an_experiment_names_a_scenario_that_never_settles():
    from proxim.experiments import Scenario, run_experiment
    m = shop(COSTS, source={"interarrival": {"dist": "exponential", "mean": "30 min"}, "kind": "job"},
             server={"service_time": {"dist": "exponential", "mean": "1 h"}})
    exp = run_experiment(m, [Scenario("one"), Scenario("three", {"srv.capacity": 3})], replications=2,
                         config=RunConfig(duration=400 * 3600), parallel=False)
    text = analysis.experiment_report(exp, ["cost.per_hour"])
    assert "Not in a steady state" in text and "one (" in text and "three (" not in text


def test_an_experiment_table_of_money_names_the_currency():
    from proxim.experiments import Scenario, run_experiment
    m = shop(dict(COSTS, currency="EUR"))
    exp = run_experiment(m, [Scenario("one"), Scenario("two", {"srv.capacity": 2})], replications=2,
                         config=RunConfig(duration=100 * 3600), parallel=False)
    text = analysis.experiment_report(exp, ["cost.per_hour", "cost.items.job.waiting_hours"])
    assert text.count("Amounts in EUR.") == 1


def test_ana7_an_item_that_left_unserved_has_a_price():
    # ten one-hour jobs at once, one server, balk at four waiting: one served at once, four wait, five turn away.
    # five served x 50 = 250 earned; 5 h x 20 there + 5 h x 5 busy + 5 x 2 items + 5 left x 30 = 285 spent
    m = shop({"components": {"srv": {"per_hour": 20, "per_busy_hour": 5, "per_item": 2, "per_left": 30}},
              "items": {"job": {"value": 50}}}, server={"balk_at": 4})
    r = m.run()
    c = r.cost["components"]["srv"]
    assert c["left"] == 150 and c["total"] == 285 and r.cost["revenue"] == 250 and r.cost["net"] == -35
    assert "for items that left" in analysis.report(r)
    assert r.metrics_flat()["cost.components.srv.left"] == 150


def test_ana7_a_price_for_leaving_goes_only_where_items_can_leave():
    m = shop({"components": {"done": {"per_left": 30}}})
    assert any("per_left is for a Server" in p.message for p in m.validate())
    with pytest.raises(ModelError, match="unknown amount 'per_left'"):
        shop({"resources": {"pool": {"per_left": 3}}}, resources={"pool": {"capacity": 1}})


def test_cost_a_poller_is_charged_for_every_look_it_takes():
    # a look every 60 s for an hour is 60 looks at 0.01, whether or not anything was waiting; waiting costs 6 an hour
    from proxim.model import Model
    from proxim import analysis
    d = {"components": [{"name": "src", "type": "Source", "params": {"interarrival": 590, "kind": "msg"}},
                        {"name": "poll", "type": "Poller", "params": {"period": 60}}, {"name": "out", "type": "Sink"}],
         "connections": [{"from": "src", "to": "poll"}, {"from": "poll", "to": "out"}],
         "costs": {"components": {"poll": {"per_tick": 0.01}}, "items": {"msg": {"holding_per_hour": 6}}}}
    r = Model.from_dict(d).run(duration=3600)
    ticks = r.components["poll"]["ticks"]
    assert ticks in (59, 60, 61) and r.cost["components"]["poll"]["ticks"] == pytest.approx(0.01 * ticks)
    assert "for polling" in analysis.report(r)
    slow = Model.from_dict(d).with_overrides({"poll.period": 300}).run(duration=3600)
    assert slow.cost["components"]["poll"]["ticks"] < r.cost["components"]["poll"]["ticks"]
    assert slow.cost["holding"] > r.cost["holding"]                      # fewer looks, longer waits: the trade
    d["costs"]["components"] = {"src": {"per_tick": 1}}
    assert any("per_tick is the price of each look a Poller takes" in p.message for p in Model.from_dict(d).validate())


def test_val2_calibration_closes_in_on_the_value_and_says_when_a_factor_cannot_fit():
    # the measured service is 1.5 times the model's: eight random trials alone land wherever they land, the refining
    # steps end within a few percent. A second parameter that cannot fit is reported at the end of its range.
    from proxim.model import Model
    from proxim.importers.base import MeasurementRun
    from proxim.validation import calibrate
    m = Model.from_dict({"components": [
        {"name": "src", "type": "Source", "params": {"interarrival": 100}},
        {"name": "a", "type": "Server", "params": {"service_time": {"dist": "uniform", "low": 8, "high": 12}}},
        {"name": "b", "type": "Server", "params": {"service_time": {"dist": "uniform", "low": 8, "high": 12}}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "src", "to": "a"}, {"from": "a", "to": "b"}, {"from": "b", "to": "out"}]})
    run = MeasurementRun(source="csv")
    for i in range(200):
        run.add("a", duration=12 + 6 * (i % 100) / 99)                  # uniform 12..18: the model's times 1.5
        run.add("b", duration=1.0 if i % 10 else 300.0)                 # mostly 1 s, now and then 300: no factor gives that
    mm = {f"components.{c}.service.{st}": (c, "duration", st) for c in "ab" for st in ("mean", "p50")}
    space = {"a.service_time": {"type": "scale", "low": 0.5, "high": 3}, "b.service_time": {"type": "scale", "low": 0.1, "high": 3}}
    res = calibrate(m, run, space, {"duration": 50_000}, trials=8, metric_map=mm, parallel=False)
    assert res["best"]["params"]["a.service_time"] == pytest.approx(1.5, rel=0.12)
    assert any(t.get("phase") == "refine" for t in res["trials"])
    rough = calibrate(m, run, space, {"duration": 50_000}, trials=8, metric_map=mm, parallel=False, refine=0)
    assert res["best"]["objective"]["mean"] <= rough["best"]["objective"]["mean"]
    notes = res["comparison"]["warnings"]
    assert not any(n.startswith("a.service_time ended") for n in notes)


def test_ana7_waiting_has_a_price_at_one_place_only():
    # ten one-hour jobs at once on one server: they wait 0 + 1 + ... + 9 = 45 h at srv, at 2 an hour = 90
    m = shop({"components": {"srv": {"per_waiting_hour": 2}}})
    r = m.run()
    c = r.cost["components"]["srv"]
    assert c["waiting_hours"] == pytest.approx(45) and c["waiting"] == pytest.approx(90) and c["total"] == pytest.approx(90)
    assert r.cost["spend"] == pytest.approx(90)
    assert "for waiting there" in analysis.report(r)
    # by the minute is the same price; a second place whose wait is not priced adds nothing
    d = shop({"components": {"srv": {"per_waiting_minute": 2 / 60}}}).to_dict()
    d["components"].insert(2, {"name": "pack", "type": "Server", "params": {"service_time": "2 h"}})
    d["connections"] = [{"from": "src", "to": "srv"}, {"from": "srv", "to": "pack"}, {"from": "pack", "to": "done"}]
    assert Model.from_dict(d).run().cost["spend"] == pytest.approx(90)


def test_ana7_waiting_for_a_shared_resource_or_at_a_turn_server_has_a_price():
    # four one-hour jobs on a pool of two: two wait one hour each for the pool
    m = shop({"resources": {"pool": {"per_waiting_hour": 3}}}, source={"count": 4, "work": "1 h", "kind": "job"},
             server={"resource": "pool"}, resources={"pool": {"capacity": 2}})
    assert m.run().cost["resources"]["pool"]["waiting"] == pytest.approx(6)
    d = shop({"components": {"srv": {"per_waiting_hour": 2}}}).to_dict()
    d["components"][1] = {"name": "srv", "type": "TurnServer", "params": {"service_time": "1 h"}}
    assert Model.from_dict(d).run().cost["components"]["srv"]["waiting"] == pytest.approx(90)
