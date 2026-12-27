"""CMP-19: a level that has some taken away when it runs high (a full dock, bin or rack). Figures worked by hand."""
import pytest

from proxim import analysis
from proxim.errors import ProximError
from proxim.model import Model


def dock(level, every=1.0, n=None, costs=None, extra=None):
    d = {"name": "dock", "levels": {"pile": level},
         "components": [{"name": "made", "type": "Source", "params": {"interarrival": every, **({"count": n} if n else {})}},
                        {"name": "put", "type": "Delay", "params": {"delay": 0, "add": {"pile": 1}}},
                        {"name": "done", "type": "Sink"}],
         "connections": [{"from": "made", "to": "put"}, {"from": "put", "to": "done"}]}
    if costs:
        d["costs"] = costs
    d.update(extra or {})
    return d


def test_cmp19_a_level_has_some_taken_away_when_it_runs_high():
    # one more each second from 1 s. At 10 (at 10 s) a collection of 8 is called and comes 2.5 s later, when 12 are
    # there: 4 left. Every 8 s after that: called at 10, 18, ... 98 s; the last has not come when the run ends.
    m = Model.from_dict(dock({"start": 0, "max": 12, "collect": {"at": 10, "amount": 8, "lead": "2.5 s"}}))
    r = m.run(duration=100.5)
    lv = r.levels["pile"]
    assert lv["collections"] == 12 and lv["collected"] == 88 and lv["to_collect"] == 8
    assert lv["final"] == 100 - 88 and lv["max"] == 12 and lv["lost"] == 0
    assert r.metrics_flat()["levels.pile.collected"] == 88
    assert Model.from_dict(m.to_dict()).run(duration=100.5).levels["pile"]["collections"] == 12


def test_cmp19_down_to_leaves_a_figure():
    # at 10 the collection is 10 - 4 = 6; it comes at 12.5 s when 12 are there and leaves 6; then every 6 s
    r = Model.from_dict(dock({"start": 0, "collect": {"at": 10, "down_to": 4, "lead": "2.5 s"}})).run(duration=30.5)
    lv = r.levels["pile"]              # called at 10, 16, 22 and 28 s; the last is still to come
    assert lv["collections"] == 4 and lv["collected"] == 18 and lv["to_collect"] == 6 and lv["final"] == 12


def test_cmp19_only_what_is_there_can_go():
    r = Model.from_dict(dock({"start": 5, "collect": {"at": 5, "amount": 8, "lead": "1 s"}}, every=100.0)).run(duration=10)
    lv = r.levels["pile"]
    assert lv["collections"] == 1 and lv["collected"] == 5 and lv["final"] == 0


def test_cmp19_a_collection_and_a_unit_collected_are_priced():
    costs = {"levels": {"pile": {"per_collection": 20, "per_unit_collected": 0.5}}}
    r = Model.from_dict(dock({"start": 0, "collect": {"at": 10, "amount": 8, "lead": "2.5 s"}}, costs=costs)).run(duration=100.5)
    row = r.cost["levels"]["pile"]
    assert row["collecting"] == 240 and row["taking_away"] == 44 and row["total"] == 284
    text = analysis.report(r)
    assert "for collections" in text and "still to go at the end" in text


def test_cmp19_a_rack_is_filled_when_low_and_emptied_when_high():
    # a rack of 10 that starts at 5 and gains one a second: the truck takes it down to 3 when it reaches 8;
    # the fill rule (at 1) never has cause to act
    level = {"start": 5, "max": 10, "reorder": {"at": 1, "up_to": 4, "lead": 0},
             "collect": {"at": 8, "down_to": 3, "lead": 0}}
    lv = Model.from_dict(dock(level)).run(duration=20.5).levels["pile"]
    assert lv["orders"] == 0 and lv["max"] == 8           # 8 is reached and taken down in the same instant
    assert lv["collections"] == 4 and lv["collected"] == 20          # at 3, 8, 13 and 18 s


def test_cmp19_its_figures_are_dials():
    m = Model.from_dict(dock({"start": 0, "collect": {"at": 10, "amount": 8, "lead": "2.5 s"}}))
    assert {"levels.pile.collect.at", "levels.pile.collect.amount"} <= {p["path"] for p in m.parameters()}
    assert m.with_overrides({"levels.pile.collect.at": 6}).level_collect["pile"]["at"] == 6
    assert m.with_overrides({"levels.pile.collect.down_to": 2}).level_collect["pile"] == {"at": 10, "down_to": 2, "lead": "2.5 s"}
    plain = Model.from_dict(dock(0))
    with pytest.raises(ProximError, match="has no collect rule to change"):
        plain.with_overrides({"levels.pile.collect.at": 6})
    assert plain.with_overrides({"levels.pile.collect": {"at": 6, "amount": 2}}).level_collect["pile"]["amount"] == 2


@pytest.mark.parametrize("rule, says", [
    ({"at": 10}, "give `amount`"),
    ({"amount": 3}, "give `at`"),
    ({"at": 10, "down_to": 12}, "must be below at"),
    ({"at": 10, "amount": 0}, "is none"),
    ({"at": 10, "amount": 3, "lead": 30}, "has no unit"),
    ({"at": 10, "amont": 3}, "did you mean 'amount'"),
])
def test_cmp19_mistakes_are_named(rule, says):
    with pytest.raises(ProximError, match=says):
        Model.from_dict(dock({"start": 0, "collect": rule}))


def test_cmp19_two_rules_that_would_set_each_other_off_are_refused():
    with pytest.raises(ProximError, match="set each other off"):
        Model.from_dict(dock({"start": 5, "reorder": {"at": 4, "up_to": 10, "lead": 0},
                              "collect": {"at": 9, "down_to": 6, "lead": 0}}))
    with pytest.raises(ProximError, match="emptied by the calendar"):
        Model.from_dict(dock({"start": 0, "reset_every": "1 d", "collect": {"at": 9, "amount": 3}}))


def test_vis_a_levels_rules_are_in_the_diagram():
    from proxim import diagram
    level = {"start": 5, "max": 10, "reorder": {"at": 1, "up_to": 4, "lead": "5 min"},
             "collect": {"at": 8, "down_to": 6, "lead": "10 min"}}
    svg = diagram.render_svg(Model.from_dict(dock(level)))
    assert "holds 10" in svg and "at 1 or less it is filled to 4 (5 min later)" in svg
    assert "at 8 or more it is taken down to 6 (10 min later)" in svg
