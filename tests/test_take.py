"""CMP-17: an item waits until a level holds what it needs, and takes it. Figures worked by hand."""
import pytest

from proxim import analysis
from proxim.errors import ProximError
from proxim.model import Model


def shop(arrivals, level, take=None, refills=(), amount=1):
    d = {"name": "shop", "levels": {"stock": level},
         "components": [{"name": "buyers", "type": "Source", "params": {"kind": "buyer", "replay": arrivals}},
                        {"name": "take", "type": "Take", "params": {"level": "stock", **(take or {})}},
                        {"name": "sold", "type": "Sink", "params": {"keep_items": True}}],
         "connections": [{"from": "buyers", "to": "take"}, {"from": "take", "to": "sold"}]}
    if refills:
        d["components"] += [{"name": "deliveries", "type": "Source", "params": {"kind": "delivery", "replay": [{"at": t} for t in refills]}},
                            {"name": "shelve", "type": "Delay", "params": {"delay": 0, "add": {"stock": amount}}},
                            {"name": "shelved", "type": "Sink"}]
        d["connections"] += [{"from": "deliveries", "to": "shelve"}, {"from": "shelve", "to": "shelved"}]
    return d


def ends(r):
    return [i["completed_at"] for i in r.components["sold"]["items"]]


def test_cmp17_an_item_waits_for_stock_and_takes_it():
    # two on the shelf; buyers at 0, 1, 2 and 3 s; one more arrives at 10 s and one at 20 s
    r = Model.from_dict(shop([{"at": t} for t in (0, 1, 2, 3)], 2, refills=(10, 20))).run(duration=30)
    assert ends(r) == [0, 1, 10, 20]
    take = r.components["take"]
    assert (take["taken"], take["short"]) == (4, 2)
    assert take["wait"]["mean"] == pytest.approx((0 + 0 + 8 + 17) / 4)
    assert r.levels["stock"]["final"] == 0 and r.levels["stock"]["taken"] == 4 and r.levels["stock"]["added"] == 2
    assert r.items["buyer"]["wait"]["mean"] == pytest.approx(6.25), "waiting for stock is the item's wait"
    assert "| take | Take |" in analysis.report(r)


def test_cmp17_a_quota_that_comes_back_each_period_lets_the_waiting_through():
    # three calls every 10 s; a call a second from 0 to 7 s
    r = Model.from_dict(shop([{"at": t} for t in range(8)], {"start": 3, "reset_every": "10 s"})).run(duration=30)
    assert ends(r) == [0, 1, 2, 10, 10, 10, 20, 20]
    assert r.components["take"]["queue_length"]["max"] == 5


def test_cmp17_the_amount_is_the_items_own_and_the_first_in_line_is_served_first():
    # a buyer of 5 at 0 s, then one of 1 at 1 s; 2 on the shelf, 4 more at 10 s: the small one waits behind the large
    arrivals = [{"at": 0, "attrs": {"n": 5}}, {"at": 1, "attrs": {"n": 1}}]
    r = Model.from_dict(shop(arrivals, 2, take={"amount": {"expr": "item.attrs['n']"}}, refills=(10,), amount=4)).run(duration=30)
    assert ends(r) == [10, 10] and r.levels["stock"]["final"] == 0


def test_cmp17_reorder_point_and_quantity_by_hand():
    """One sold an hour; a review each hour orders 10 when stock and what is on order are 4 or fewer; a delivery
    takes 3.5 h. Stock starts at 6."""
    d = {"name": "stockroom", "levels": {"stock": 6, "on_order": 0, "s": 4, "q": 10},
         "components": [
             {"name": "buyers", "type": "Source", "params": {"kind": "buyer", "interarrival": "1 h"}},
             {"name": "take", "type": "Take", "params": {"level": "stock"}},
             {"name": "sold", "type": "Sink"},
             {"name": "review", "type": "Source", "params": {"kind": "review", "interarrival": "1 h"}},
             {"name": "decide", "type": "FanOut", "params": {"outputs": ["order", "no"], "policy": "rules", "default": "no",
                                                             "rules": [{"when": "levels.stock + levels.on_order <= levels.s", "to": "order"}]}},
             {"name": "place", "type": "Delay", "params": {"delay": 0, "add": {"on_order": {"expr": "levels.q"}}}},
             {"name": "lead", "type": "Delay", "params": {"delay": "3.5 h", "add": {"stock": {"expr": "levels.q"}, "on_order": {"expr": "-levels.q"}}}},
             {"name": "delivered", "type": "Sink"}, {"name": "nothing", "type": "Sink"}],
         "connections": [{"from": "buyers", "to": "take"}, {"from": "take", "to": "sold"}, {"from": "review", "to": "decide"},
                         {"from": "decide.order", "to": "place"}, {"from": "place", "to": "lead"}, {"from": "lead", "to": "delivered"},
                         {"from": "decide.no", "to": "nothing"}]}
    m = Model.from_dict(d)
    assert [p.message for p in m.validate()] == []
    r = m.run(duration="100 h")
    # stock falls by one an hour from 6; the review that finds 4 orders 10, which come 3.5 h later with 1 left:
    # a cycle of 10 h, ten sold, one order, stock between 1 and 11, and nobody ever waits
    assert r.components["take"]["short"] == 0 and r.components["delivered"]["in_count"] in (9, 10)
    assert r.levels["stock"]["max"] == 11 and min(v for _, v in r.levels["stock"]["series"]) == 1
    assert r.levels["on_order"]["max"] == 10
    # a delivery that takes 6.5 h: ordered at 2 h with 4 left, the shelf is empty from 6 h to 8.5 h, so the buyers
    # of 7 h and 8 h wait an hour and a half and half an hour; the same in each cycle of 10 h
    late = m.with_overrides({"lead.delay": "6.5 h"}).run(duration="100 h")
    take = late.components["take"]
    assert take["short"] == 20 and take["wait"]["max"] == 5400
    assert take["wait"]["mean"] == pytest.approx((5400 + 1800) * 10 / take["wait"]["count"])


def test_cmp17_mistakes_are_named():
    with pytest.raises(ProximError, match="take: takes from 'stok', which is not one of the model's levels; did you mean 'stock'"):
        Model.from_dict(shop([{"at": 0}], 2, take={"level": "stok"})).run(duration=10)
    with pytest.raises(ProximError, match="an item may need 5 of 'stock', which goes back to 3 each period: it would wait here for good"):
        Model.from_dict(shop([{"at": 0}], {"start": 3, "reset_every": "10 s"}, take={"amount": 5})).run(duration=30)
    # an amount only the run can know is caught there
    with pytest.raises(ProximError, match="needs 5 of 'stock', which goes back to 3 each period: it can never have that much"):
        Model.from_dict(shop([{"at": 0}], {"start": 3, "reset_every": "10 s"}, take={"amount": {"expr": "2 + 3"}})).run(duration=30)
    notes = [p.message for p in Model.from_dict(shop([{"at": 0}], 2)).validate()]
    assert any("nothing adds to 'stock' and it never goes back to its start" in n for n in notes)
    from proxim.diagram import render_svg
    assert "an item waits here until level stock holds 1, and takes it" in render_svg(Model.from_dict(shop([{"at": 0}], 2, refills=(5,))))


def test_ana9_keeping_a_level_costs_by_the_unit_hour_and_the_cheapest_order_is_the_textbook_one():
    """One sold an hour, 50 an order, 1 a unit an hour on the shelf: the order size that costs least is
    sqrt(2 x 1 x 50 / 1) = 10, and the cost an hour is 50/q for ordering plus q/2 + 1 for keeping (stock runs
    from q + 1 down to 1, a delivery coming on the half hour, so over a cycle of q hours it averages q/2 + 1)."""
    m = Model.load("examples/stockroom.yaml")
    cost = {}
    for q in (6, 8, 9, 10, 11, 12, 14):
        r = m.with_overrides({"levels.q": q}).run(duration="20000 h")
        cost[q] = r.cost["per_hour"]
        assert r.components["take"]["short"] == 0
        assert r.cost["levels"]["stock"]["unit_hours"] == pytest.approx((q / 2 + 1) * 20000, rel=0.002)
        assert cost[q] == pytest.approx(50 / q + q / 2 + 1, rel=0.002)
    assert min(cost, key=cost.get) == 10
    text = analysis.report(m.run(duration="100 h"))
    assert "| level kept | unit-hours | for keeping it |" in text and "| stock |" in text
    assert analysis.metric_dimension("cost.levels.stock.total") == "money"
    assert analysis.metric_dimension("cost.levels.stock.unit_hours") is None
    bad = m.to_dict()
    bad["costs"]["levels"] = {"stok": {"per_unit_hour": 1}}
    with pytest.raises(ProximError, match="costs.levels names 'stok', which is not one of the model's levels; did you mean 'stock'"):
        Model.from_dict(bad).run(duration="10 h")


def test_cmp9_a_name_yaml_reads_as_true_or_false_is_explained():
    text = open("examples/stockroom.yaml").read().replace("default: skip", "default: no")
    with pytest.raises(ProximError, match="decide.default: expected a string, got False .YAML reads a bare yes, no"):
        Model.from_yaml(text)


def test_cost_advise_writes_a_value_one_way():
    from proxim.advise import _fmt
    assert (_fmt(1e9), _fmt(1000000000), _fmt(1500.0), _fmt(3), _fmt(0.35714), _fmt("lifo"), _fmt(True)) == \
        ("1,000,000,000", "1,000,000,000", "1500", "3", "0.3571", "lifo", "True")


def test_exp1_an_experiment_in_one_table(capsys):
    from proxim.cli import main
    assert main(["experiment", "examples/stockroom.yaml", "--duration", "500 h", "--replications", "2", "--no-parallel",
                 "--sweep", "levels.q=6,10", "--metric", "cost.per_hour", "--metric", "components.take.short", "--compact"]) == 0
    out = capsys.readouterr().out
    assert "| scenario | cost.per_hour | components.take.short |" in out
    assert out.count("\n| levels.q=") == 2 and len(out.splitlines()) < 12


def test_cmp17_a_level_holds_only_so_much_and_the_rest_is_lost():
    # a fridge of 5 with 2 in it; deliveries of 4 at 10 s and 20 s; a buyer of 1 at 15 s
    d = shop([{"at": 15}], {"start": 2, "max": 5}, refills=(10, 20), amount=4)
    m = Model.from_dict(d)
    r = m.run(duration=30)
    stock = r.levels["stock"]
    # 10 s: 2 + 4 is 6, one is lost; 15 s: 4 left; 20 s: 4 + 4 is 8, three are lost
    assert (stock["max"], stock["final"], stock["lost"], stock["added"], stock["holds"]) == (5, 5, 4, 4, 5)
    assert r.metric("levels.stock.lost") == 4 and r.metrics_flat()["levels.stock.lost"] == 4
    assert "stock holds 5, and 4 was added when there was no room for it" in analysis.report(r)
    again = Model.from_yaml(m.to_yaml())
    assert again.level_max == {"stock": 5} and again.run(duration=30).levels["stock"]["lost"] == 4
    assert m.with_overrides({"levels.stock": 0}).run(duration=30).levels["stock"]["lost"] == 2, "the override keeps the ceiling"
    with pytest.raises(ProximError, match="levels.stock: it starts at 9, above the most it holds .5."):
        Model.from_dict(shop([{"at": 0}], {"start": 9, "max": 5}))


def test_take_by_priority_serves_the_most_urgent_waiting_item_first():
    # nothing on the shelf; buyers at 0 (priority 5), 1 (priority 9) and 2 s (priority 1); one arrives at 10, 20 and 30 s
    arrivals = [{"at": 0, "priority": 5, "attrs": {"who": "a"}}, {"at": 1, "priority": 9, "attrs": {"who": "b"}},
                {"at": 2, "priority": 1, "attrs": {"who": "c"}}]
    r = Model.from_dict(shop(arrivals, 0, refills=(10, 20, 30))).run(duration=40)
    assert [(i["attrs"]["who"], i["completed_at"]) for i in r.components["sold"]["items"]] == [("a", 10), ("b", 20), ("c", 30)]
    r = Model.from_dict(shop(arrivals, 0, take={"order": "priority"}, refills=(10, 20, 30))).run(duration=40)
    assert [(i["attrs"]["who"], i["completed_at"]) for i in r.components["sold"]["items"]] == [("c", 10), ("a", 20), ("b", 30)]
    take = r.components["take"]
    assert (take["taken"], take["short"]) == (3, 3)
    assert take["wait"]["mean"] == pytest.approx((8 + 20 + 29) / 3)
    assert r.items["buyer"]["wait"]["mean"] == pytest.approx(19.0)


def test_take_fits_lets_a_later_item_past_one_that_cannot_be_met():
    # one on the shelf; the first buyer wants 3, the second 1, the third 1; two more arrive at 10 s
    arrivals = [{"at": 0, "size": 3}, {"at": 1, "size": 1}, {"at": 2, "size": 1}]
    first_come = Model.from_dict(shop(arrivals, 1, take={"amount": {"expr": "item.size"}}, refills=(10,), amount=2)).run(duration=40)
    assert ends(first_come) == [10]                      # 3 at 10 s, and nothing is left for the two behind
    r = Model.from_dict(shop(arrivals, 1, take={"amount": {"expr": "item.size"}, "order": "fits"}, refills=(10, 20), amount=2)).run(duration=40)
    assert ends(r) == [1, 10, 20]                        # the second goes past at 1 s; at 10 s two arrive: the third; at 20 s the first has 3
    stuck = Model.from_dict(shop(arrivals, 1, take={"amount": {"expr": "item.size"}, "order": "fits"})).run(duration=40)
    assert stuck.components["take"]["stuck"]["amount"] == 3 and stuck.components["take"]["queue_length"]["current"] == 2
