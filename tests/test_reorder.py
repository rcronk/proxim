"""CMP-18 and the points of cold-drive round 16: a level that orders more when it runs low, an item that can
never have its amount, sweeps as a grid, a grid's step. Figures worked by hand."""
import json
from types import SimpleNamespace

import pytest
import yaml

from proxim import analysis
from proxim.errors import ProximError
from proxim.experiments import RunConfig
from proxim.model import Model
from proxim.optimize import optimize


def shop(level, every=1.0, amount=1, costs=None, n=None):
    d = {"name": "shop", "levels": {"stock": level},
         "components": [{"name": "buyers", "type": "Source", "params": {"kind": "buyer", "interarrival": every,
                                                                         **({"count": n} if n else {})}},
                        {"name": "take", "type": "Take", "params": {"level": "stock", "amount": amount}},
                        {"name": "sold", "type": "Sink"}],
         "connections": [{"from": "buyers", "to": "take"}, {"from": "take", "to": "sold"}]}
    if costs:
        d["costs"] = costs
    return d


def cli(capsys, *args):
    from proxim.cli import main
    try:
        code = main(list(args))
    except SystemExit as e:
        code = e.code
    got = capsys.readouterr()
    return SimpleNamespace(returncode=code, stdout=got.out, stderr=got.err)


def test_cmp18_a_level_orders_more_when_it_runs_low():
    # 10 on the shelf, one sold each second from 1 s. At 4 left (after the sale at 6 s) 8 are ordered and arrive
    # 3 s later, at 9 s, when 1 is left: 9 then. Each cycle sells 8 in 8 s, so orders go at 6, 14, 22, ... 94 s.
    m = Model.from_dict(shop({"start": 10, "reorder": {"at": 4, "amount": 8, "lead": "3 s"}}))
    r = m.run(duration=100.5)
    lv = r.levels["stock"]
    assert lv["orders"] == 12 and lv["ordered"] == 96
    # the order of 94 s arrives at 97 s: all 96 are in, and 100 are sold
    assert lv["taken"] == 100 and lv["on_order"] == 0 and lv["final"] == 10 + 96 - 100
    assert r.components["take"]["short"] == 0 and lv["max"] == 10
    assert r.metrics_flat()["levels.stock.ordered"] == 96
    assert Model.from_dict(m.to_dict()).run(duration=100.5).levels["stock"]["orders"] == 12     # it survives a save
    assert not [p for p in m.validate() if "nothing adds to" in p.message]          # the rule fills it


def test_cmp18_up_to_brings_the_level_and_what_is_on_its_way_to_a_figure():
    # at 4 left the order is 10 - 4 = 6; it arrives 3 s later
    r = Model.from_dict(shop({"start": 10, "reorder": {"at": 4, "up_to": 10, "lead": "3 s"}})).run(duration=20.5)
    lv = r.levels["stock"]            # sold 20; orders at 6 s, 12 s and 18 s, 6 each; the last is still on its way
    assert lv["orders"] == 3 and lv["ordered"] == 18 and lv["on_order"] == 6 and lv["final"] == 10 + 12 - 20


def test_cmp18_nothing_is_ordered_twice_while_an_order_is_on_its_way():
    # the lead (10 s) is longer than the stock lasts: buyers wait, and still one order at a time covers the gap
    r = Model.from_dict(shop({"start": 4, "reorder": {"at": 2, "amount": 20, "lead": "10 s"}})).run(duration=30.5)
    lv = r.levels["stock"]
    # order at 2 s, arrives 12 s; 4 sold by 4 s, then buyers wait until 12 s; then one a second
    assert lv["orders"] == 2 and r.components["take"]["short"] > 0


def test_ana9_an_order_and_a_unit_ordered_are_priced():
    costs = {"levels": {"stock": {"per_order": 5, "per_unit_ordered": 2, "per_unit_hour": 0}}}
    r = Model.from_dict(shop({"start": 10, "reorder": {"at": 4, "amount": 8, "lead": "3 s"}}, costs=costs)).run(duration=100.5)
    row = r.cost["levels"]["stock"]
    assert row["ordering"] == 60 and row["bought"] == 192 and row["total"] == 252
    text = analysis.report(r)
    assert "for orders" in text and "| stock | 100 | 12 | 96 |" in text


def test_ana9_what_there_was_no_room_for_is_priced():
    # a shelf of 10 that starts full and gets 8 more at once: 8 lost... here an order of 8 at 9 left: 7 are lost
    costs = {"levels": {"stock": {"per_unit_lost": 3}}}
    r = Model.from_dict(shop({"start": 10, "max": 10, "reorder": {"at": 9, "amount": 8, "lead": 0}}, costs=costs, n=1)).run(duration=10)
    assert r.levels["stock"]["lost"] == 7 and r.cost["levels"]["stock"]["losing"] == 21 and r.cost["levels"]["stock"]["lost"] == 7
    assert "| 7 | 21.00 |" in analysis.report(r)


def test_cmp18_a_reorder_rule_is_a_dial():
    m = Model.from_dict(shop({"start": 10, "reorder": {"at": 4, "amount": 8, "lead": "3 s"}}))
    assert {"levels.stock.reorder.at", "levels.stock.reorder.amount"} <= {p["path"] for p in m.parameters()}
    assert m.with_overrides({"levels.stock.reorder.amount": 16}).run(duration=100.5).levels["stock"]["orders"] == 6
    assert m.with_overrides({"levels.stock.reorder.up_to": 12}).level_reorder["stock"] == {"at": 4, "up_to": 12, "lead": "3 s"}
    assert m.with_overrides({"levels.stock.start": 20}).levels["stock"] == 20
    assert m.with_overrides({"levels.stock.max": 30}).level_max["stock"] == 30
    with pytest.raises(ProximError, match=r"a level's figures are levels.stock \(the amount it starts at\), .max"):
        m.with_overrides({"levels.stock.begin": 3})


@pytest.mark.parametrize("rule, text", [
    ({"amount": 8}, "give `at`"),
    ({"at": 4}, "give `amount` .* or `up_to`"),
    ({"at": 4, "amount": 8, "up_to": 9}, "one of the two"),
    ({"at": 4, "amount": 8, "lead": 90}, "90 has no unit"),
    ({"at": 4, "amount": 8, "led": "3 s"}, "unknown key 'led'; did you mean 'lead'"),
    ({"at": 4, "up_to": 3}, "must be above at"),
    ({"at": 4, "amount": 0}, "an order of 0 is none"),
])
def test_cmp18_mistakes_in_a_reorder_rule_are_named(rule, text):
    with pytest.raises(ProximError, match=text):
        Model.from_dict(shop({"start": 10, "reorder": rule}))


def test_cmp17_an_item_that_can_never_have_its_amount_is_named():
    # the text shows it: validate says so
    big = {"dist": "choice", "values": [1, 50], "weights": [0.8, 0.2]}
    notes = [p.message for p in Model.from_dict(shop({"start": 40, "max": 40}, amount=big)).validate()]
    assert any("an item may need 50 of 'stock', which holds at most 40" in n for n in notes)
    # only the run shows it: the report says an item is stuck, and that it is in no latency or waiting cost
    d = shop(40, amount=big)
    d["components"] += [{"name": "truck", "type": "Source", "params": {"kind": "truck", "interarrival": 100}},
                        {"name": "fill", "type": "Delay", "params": {"delay": 0, "add": {"stock": {"expr": "40 - levels.stock"}}}},
                        {"name": "gone", "type": "Sink"}]
    d["connections"] += [{"from": "truck", "to": "fill"}, {"from": "fill", "to": "gone"}]
    r = Model.from_dict(d).run(duration=2000, seed=1)
    stuck = [i for i in analysis.stability(r) if i["kind"] == "stuck"]
    assert stuck and stuck[0]["severity"] == "error" and "for 50 of 'stock'" in stuck[0]["message"]
    assert "in no waiting cost" in stuck[0]["message"]
    assert "take stuck" in analysis.unstable_parts(r)
    # a run where everyone is served has no such line
    ok = Model.from_dict(shop({"start": 10, "reorder": {"at": 4, "amount": 8, "lead": "3 s"}})).run(duration=100.5)
    assert not [i for i in analysis.stability(ok) if i["kind"] == "stuck"]


def test_cmp15_an_expression_written_as_bare_text_in_add_is_named_before_the_run():
    d = shop(10)
    d["levels"]["q"] = 5
    d["components"][1] = {"name": "take", "type": "Delay", "params": {"delay": 0, "add": {"stock": "levels.q"}}}
    notes = [p.message for p in Model.from_dict(d).validate() if p.severity == "error"]
    assert notes == ["add.stock is the text 'levels.q', not an amount; for an expression write {expr: \"levels.q\"}"]
    d["components"][1]["params"]["add"] = {"stock": {"expr": "level.q"}}
    notes = [p.message for p in Model.from_dict(d).validate() if p.severity == "error"]
    assert notes == ["an expression reads level.q; a level is read as levels.q"]


def test_exp_one_key_of_a_distribution_is_overridden():
    m = Model.from_dict(shop(1000, amount={"dist": "choice", "values": [1, 10], "weights": [1.0, 0.0]}))
    assert m.run(duration=100.5).levels["stock"]["taken"] == 100
    assert m.with_overrides({"take.amount.weights": [0.0, 1.0]}).run(duration=50.5).levels["stock"]["taken"] == 500
    with pytest.raises(ProximError, match="buyers.interarrival is 1.0, which has no 'mean' to change; give the whole value"):
        m.with_overrides({"buyers.interarrival.mean": 2})


def test_report_shows_what_a_take_did_and_what_a_quota_gave_each_period():
    r = Model.from_dict(shop({"start": 5, "reset_every": "10 s"})).run(duration=100.5)
    text = analysis.report(r)
    # 5 a period for 10 whole periods; the part period at the end took 0 (the buyer at 100 s took 1: 51 in all)
    assert r.levels["stock"]["period_taken_max"] == 5
    assert "| Take | level | items through | taken | had to wait |" in text
    row = next(line for line in text.splitlines() if line.startswith("| take | stock |"))
    assert row.split("|")[3:6] == [f" {r.components['take']['out_count']} ", f" {r.levels['stock']['taken']:g} ",
                                   f" {r.components['take']['short']} "]


def test_exp_two_sweeps_are_one_at_a_time_unless_a_grid_is_asked_for(tmp_path, capsys):
    f = tmp_path / "shop.yaml"
    f.write_text(yaml.safe_dump(shop({"start": 10, "reorder": {"at": 4, "amount": 8, "lead": "3 s"}})))
    args = ["experiment", str(f), "--duration", "100.5 s", "--replications", "1", "--metric", "levels.stock.orders",
            "--sweep", "levels.stock.reorder.at=3,4", "--sweep", "levels.stock.reorder.amount=8,16,24", "--format", "json"]
    one = cli(capsys, *args)
    assert one.returncode == 0, one.stderr
    assert len(json.loads(one.stdout)["scenarios"]) == 5
    assert "add --grid for every combination (6 scenarios)" in one.stderr
    both = cli(capsys, *args, "--grid")
    names = list(json.loads(both.stdout)["scenarios"])
    assert len(names) == 6 and "levels.stock.reorder.at=3, levels.stock.reorder.amount=24" in names
    # a mistake in the last scenario is found before anything runs
    bad = cli(capsys, "experiment", str(f), "--duration", "100.5 s", "--scenario", "a:levels.stock=5",
              "--scenario", "b:levels.stok=5")
    assert bad.returncode != 0 and "scenario 'b'" in bad.stderr and "Nothing was run" in bad.stderr


def test_exp_one_replication_is_not_called_significant(tmp_path, capsys):
    f = tmp_path / "shop.yaml"
    d = shop(1000)
    d["components"][0]["params"]["interarrival"] = {"dist": "exponential", "mean": 1.0}
    f.write_text(yaml.safe_dump(d))
    out = cli(capsys, "experiment", str(f), "--duration", "200 s", "--replications", "1", "--metric", "levels.stock.taken",
              "--sweep", "levels.stock=1000,50")
    assert out.returncode == 0, out.stderr
    assert "one run: not tested" in out.stdout and "| yes |" not in out.stdout


def test_opt_a_grid_takes_a_step_and_says_what_it_ran():
    m = Model.from_dict(shop({"start": 10, "reorder": {"at": 4, "amount": 8, "lead": "3 s"}}))
    space = {"levels.stock.reorder.amount": {"type": "int", "low": 8, "high": 24, "step": 8}}
    res = optimize(m, space, objective="levels.stock.orders", config=RunConfig(duration=100.5), method="grid",
                   trials=20, parallel=False)
    assert [t["params"]["levels.stock.reorder.amount"] for t in res["trials"]] == [8, 16, 24]
    assert any("every combination of the values (3 here), whatever --trials says" in n for n in res["notes"])
    with pytest.raises(ProximError, match="unknown key 'stepp'; did you mean 'step'"):
        optimize(m, {"levels.stock.reorder.amount": {"type": "int", "low": 8, "high": 24, "stepp": 8}},
                 objective="levels.stock.orders", config=RunConfig(duration=100.5), method="grid", parallel=False)


def test_ana_a_part_priced_only_by_the_item_shows_no_server_hours():
    d = shop(1000, costs={"components": {"take": {"per_item": 2}}})
    r = Model.from_dict(d).run(duration=100.5)
    assert r.cost["components"]["take"]["server_hours"] is None and r.cost["components"]["take"]["total"] == 200
