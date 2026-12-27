"""CMP-16: a level that goes back to its start every period. ANA-8: an allowance prices what is added to a level
beyond an amount included in each period. Figures are worked by hand in the comments."""
import pytest

from proxim import analysis
from proxim.errors import ProximError
from proxim.model import Model


def ci(**costs):
    """A job an hour from 1 h on; each runs 10 minutes and adds 10 to `minutes` when it ends."""
    return {"name": "ci", "levels": {"minutes": {"start": 0, "reset_every": "1 d"}},
            "components": [{"name": "jobs", "type": "Source", "params": {"interarrival": "1 h"}},
                           {"name": "run", "type": "Delay", "params": {"delay": "10 min", "add": {"minutes": 10}}},
                           {"name": "out", "type": "Sink"}],
            "connections": [{"from": "jobs", "to": "run"}, {"from": "run", "to": "out"}],
            "costs": {"allowances": {"minutes": {"included": 200, "over_per_unit": costs.get("price", 0.5)}}}}


def test_cmp16_a_level_goes_back_to_its_start_every_period():
    r = Model.from_dict(ci()).run(duration="3 d")
    level = r.levels["minutes"]
    # day 1: jobs end at 1:10 ... 23:10, 23 of them; days 2 and 3: 0:10 ... 23:10, 24 each
    assert [p["added"] for p in level["periods"]] == [230, 240, 240]
    assert level["max"] == 240 and level["final"] == 0, "the third day ended, so it is back at its start"
    assert level["added"] == 710 and level["reset_every"] == 86400
    assert r.metric("levels.minutes.max") == 240


def test_ana8_an_allowance_prices_only_what_goes_over_in_each_period():
    r = Model.from_dict(ci()).run(duration="3 d")
    a = r.cost["allowances"]["minutes"]
    # over by 30, 40 and 40 at 0.5 each
    assert a == {"used": 710, "included": 600, "over": 110, "periods": 3, "periods_over": 3, "excess": 55, "total": 55}
    assert r.cost["spend"] == 55 and r.metric("cost.allowances.minutes.over") == 110
    text = analysis.report(r)
    assert "| minutes | 710 | 600 | 110 | 3 | 3 | 55.00 |" in text
    assert analysis.metric_dimension("cost.allowances.minutes.total") == "money"
    assert analysis.metric_dimension("cost.allowances.minutes.used") is None


def test_ana8_a_period_covered_in_part_has_its_share_of_what_is_included():
    # measured from 12 h to 60 h: half a day (12 jobs, 120 against 100), a day (240 against 200), half a day (120 against 100)
    r = Model.from_dict(ci()).run(duration="60 h", warmup="12 h")
    a = r.cost["allowances"]["minutes"]
    assert (a["used"], a["included"], a["over"], a["total"], a["periods"]) == (480, 400, 80, 40, 3)
    # so two days cost what two days cost, however the run is cut
    whole = Model.from_dict(ci()).run(duration="3 d", warmup="1 d").cost["allowances"]["minutes"]
    assert whole["total"] == a["total"] == 40


def test_ana8_an_allowance_on_a_level_that_never_resets_is_for_the_whole_run():
    d = ci()
    d["levels"] = {"minutes": 0}
    a = Model.from_dict(d).run(duration="3 d").cost["allowances"]["minutes"]
    assert (a["used"], a["included"], a["over"], a["periods"]) == (710, 200, 510, 1)


def test_ana8_overrides_ranges_and_the_round_trip():
    m = Model.from_dict(ci(price={"amount": 0.5, "source": "list", "low": 0.3, "high": 0.8}))
    assert m.costs["ledger"]["allowances.minutes.over_per_unit"]["source"] == "list"
    more = m.with_overrides({"costs.allowances.minutes.included": 240})
    assert more.run(duration="3 d").cost["allowances"]["minutes"]["total"] == 0
    again = Model.from_dict(Model.from_yaml(m.to_yaml()).to_dict())
    assert again.level_resets == {"minutes": 86400} and again.levels == {"minutes": 0}
    assert again.run(duration="3 d").cost["allowances"]["minutes"]["total"] == 55
    started = m.with_overrides({"levels.minutes": 50})
    assert started.level_resets == {"minutes": 86400}, "an override of the start keeps the period"
    assert started.run(duration="3 d").levels["minutes"]["max"] == 290


def test_cmp16_a_rule_reads_this_periods_amount_so_work_stops_when_the_allowance_is_used():
    d = ci()
    d["components"][1:1] = [{"name": "gate", "type": "FanOut", "params": {
        "outputs": ["go", "skip"], "policy": "rules", "rules": [{"when": "levels.minutes >= 200", "to": "skip"}],
        "default": "go"}}, {"name": "skipped", "type": "Sink"}]
    d["connections"] = [{"from": "jobs", "to": "gate"}, {"from": "gate.go", "to": "run"},
                        {"from": "gate.skip", "to": "skipped"}, {"from": "run", "to": "out"}]
    r = Model.from_dict(d).run(duration="3 d")
    # day 1: the jobs of 21 h, 22 h and 23 h find 200 used; days 2 and 3: those of the last four hours
    assert r.components["skipped"]["in_count"] == 3 + 4 + 4
    assert [p["added"] for p in r.levels["minutes"]["periods"]] == [200, 200, 200]
    assert r.cost["allowances"]["minutes"]["total"] == 0


def test_ana8_mistakes_are_named():
    d = ci()
    d["costs"]["allowances"] = {"minuts": {"included": 200, "over_per_unit": 0.5}}
    with pytest.raises(ProximError, match="costs.allowances names 'minuts', which is not one of the model's levels; did you mean 'minutes'"):
        Model.from_dict(d).run(duration="1 d")
    d = ci()
    del d["costs"]["allowances"]["minutes"]["over_per_unit"]
    with pytest.raises(ProximError, match="give over_per_unit"):
        Model.from_dict(d).run(duration="1 d")
    d = ci()
    d["costs"]["allowances"]["minutes"]["per_month"] = 5
    with pytest.raises(ProximError, match="unknown amount 'per_month'.*included, over_per_unit"):
        Model.from_dict(d)
    for bad, said in (({"start": 0, "reset_every": "soon"}, "not a length of time"),
                      ({"start": 0, "reset_every": "0 d"}, "is none"),
                      ({"start": 0, "reset_every": 7}, "7 has no unit, and a bare number would be seconds; write the period with its unit, like 7 d"),
                      ({"start": 0, "every": "1 d"}, "unknown key 'every'")):
        d = ci()
        d["levels"]["minutes"] = bad
        with pytest.raises(ProximError, match=said):
            Model.from_dict(d)


def billed(**pipeline):
    """A job every 2 h whose one step takes 150 s: billed 3 whole minutes each."""
    return {"name": "billed", "levels": {"minutes": {"start": 0, "reset_every": "1 d"}},
            "components": [{"name": "pushes", "type": "Source", "params": {"interarrival": "2 h"}},
                           {"name": "ci", "type": "Pipeline", "params": {
                               "bill_by": "1 min", "bill_to": "minutes", "steps": [{"name": "build", "duration": "150 s"}],
                               **pipeline}},
                           {"name": "runners", "type": "Server", "params": {"capacity": 1}},
                           {"name": "out", "type": "Sink"}],
            "connections": [{"from": "pushes", "to": "ci.in"}, {"from": "ci.steps", "to": "runners"},
                            {"from": "runners", "to": "ci.done"}, {"from": "ci.out", "to": "out"}],
            "costs": {"allowances": {"minutes": {"included": 30, "over_per_unit": 2}}}}


def test_ana8_a_pipelines_billed_units_go_to_a_level_and_an_allowance_prices_them():
    r = Model.from_dict(billed()).run(duration="2 d")
    # day 1: jobs at 2 h ... 22 h, 11 of them, 33 minutes; day 2: 0 h ... 22 h, 12 of them, 36 minutes
    assert [p["added"] for p in r.levels["minutes"]["periods"]] == [33, 36]
    assert r.components["ci"]["billed_units"] == 69
    assert r.cost["allowances"]["minutes"] == {"used": 69, "included": 60, "over": 9, "periods": 2, "periods_over": 2, "excess": 18, "total": 18}
    with pytest.raises(ProximError, match="bill_to names 'minuts', which is not one of the model's levels; did you mean 'minutes'"):
        Model.from_dict(billed(bill_to="minuts")).run(duration="1 d")
    with pytest.raises(ProximError, match="bill_to adds a job's billed units to a level, and nothing is billed"):
        Model.from_dict(billed(bill_by=None)).run(duration="1 d")


def test_ana8_the_ci_minutes_of_home_projects_as_an_allowance():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ci_allowance", "examples/home_projects_ci_allowance.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rows = {r["option"]: r for r in mod.main(months=6)}
    before, now = rows["before 23 December: every tap runs invariants"], rows["now: taps skip invariants"]
    assert 2300 < before["mean"] < 2900 and before["over"] > 0.8, "as the months script found: nearly every month over"
    assert 1600 < now["mean"] < 2050 and now["usd_a_year"] < before["usd_a_year"]
    assert rows["now, and tests on the pull request only"]["over"] == 0


# --- cold-drive round 15: a support desk with a weekly plan of AI credits ---

def test_ana8_a_flat_fee_for_each_period_whatever_the_use():
    d = ci()
    d["costs"]["allowances"]["minutes"]["per_period"] = 60
    a = Model.from_dict(d).run(duration="3 d").cost["allowances"]["minutes"]
    assert (a["flat"], a["excess"], a["total"]) == (180, 55, 235)
    half = Model.from_dict(d).run(duration="60 h", warmup="12 h")           # two days in three parts
    assert half.cost["allowances"]["minutes"]["flat"] == 120
    assert "| minutes | 480 | 400 | 80 | 3 | 3 | 40.00 | 120.00 |" in analysis.report(half)
    assert analysis.metric_dimension("cost.allowances.minutes.flat") == "money"
    only = ci()
    only["costs"]["allowances"]["minutes"] = {"included": 200, "per_period": 60}     # a flat plan, no price for going over
    assert Model.from_dict(only).run(duration="3 d").cost["spend"] == 180


def test_cmp16_the_report_and_the_metrics_give_what_each_period_had():
    r = Model.from_dict(ci()).run(duration="3 d")
    text = analysis.report(r)
    assert "| minutes | 0 | 120 | 240 | every 1 d | 3 | 236.7 | 230 | 240 |" in text
    assert "0 when it ended on a reset" in text
    assert (r.metric("levels.minutes.period_count"), r.metric("levels.minutes.period_max")) == (3, 240)
    assert r.metrics_flat()["levels.minutes.period_max"] == 240
    assert r.metric("levels.minutes.period_mean") == pytest.approx(710 / 3)


def test_ana8_an_allowance_written_in_the_wrong_place_is_sent_to_the_right_one():
    d = ci()
    d["costs"] = {"components": {"run": {"included": 200, "over_per_unit": 0.5}}}
    with pytest.raises(ProximError, match=r"unknown amount 'included'.*is an allowance on a level: costs\.allowances\.<level>"):
        Model.from_dict(d)
    d = ci()
    d["costs"]["allowances"] = {"run": {"included": 200, "over_per_unit": 0.5}}
    with pytest.raises(ProximError, match=r"costs.allowances names 'run', which is not one of the model's levels \(it is a component\)"):
        Model.from_dict(d).run(duration="1 d")
    d = ci()
    d["costs"]["allowances"]["minutes"]["per_month"] = 5
    with pytest.raises(ProximError) as e:
        Model.from_dict(d)
    assert "by the minute" not in str(e.value)


def test_exp1_a_misspelt_metric_is_refused_before_the_runs_not_after(monkeypatch, capsys):
    import proxim.cli as cli
    ran = []
    real = cli.run_experiment
    monkeypatch.setattr(cli, "run_experiment", lambda *a, **k: ran.append(1) or real(*a, **k))
    args = ["experiment", "examples/print_shop.yaml", "--duration", "2 h", "--replications", "3", "--no-parallel",
            "--sweep", "resources.operators.capacity=2,3"]
    assert cli.main(args + ["--metric", "components.printer.out"]) != 0
    said = capsys.readouterr()
    assert "components.printer.out_count" in said.err and "Nothing else was run" in said.err and not ran
    assert cli.main(args + ["--metric", "components.printer.out_count"]) == 0 and ran
