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
    assert c["items"]["job"] == pytest.approx({"completed": 10, "revenue": 500, "holding": 55, "item_hours": 55})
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
