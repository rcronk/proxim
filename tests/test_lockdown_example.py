"""A chess net's generation (examples/lockdown_generation.yaml): the sequential test at its end, played pair by
pair, against the six logged matches; a loop that ends by rule runs to its end unasked."""
import sys
from pathlib import Path

import pytest
import yaml

from proxim import analysis
from proxim.model import Model

EX = Path(__file__).parent.parent / "examples"
sys.path.insert(0, str(EX))
import lockdown_sprt as sprt  # noqa: E402


def test_the_formula_gives_the_ratio_each_logged_match_printed():
    for name, (counts, logged) in sprt.LOGGED.items():
        assert sprt.llr(counts) == pytest.approx(logged, abs=0.015), name


def test_the_model_file_holds_what_the_script_works_out():
    raw = yaml.safe_load((EX / "lockdown_generation.yaml").read_text())
    pair = next(c for c in raw["components"] if c["name"] == "play_pair")["params"]["add"]["llr"]
    assert pair["values"] == sprt.increments() and pair["weights"] == sprt.weights(5)
    assert sum(x * w for x, w in zip(sprt.SCORES, sprt.weights(5))) == pytest.approx(sprt.expected(5), abs=1e-5)


def test_a_loop_that_ends_by_rule_runs_to_its_end_unasked():
    m = Model.load(EX / "lockdown_generation.yaml")
    assert m.is_finite()
    r = m.with_overrides({"generations.count": 2}).run(seed=3)
    assert r.stop_reason == "exhausted" and r.items["generation"]["completed"] == 2
    # a loop with no rule in it is still refused without an end
    d = m.to_dict()
    for c in d["components"]:
        if c["name"] == "more_batches":
            c["params"] = {"outputs": ["again", "enough"], "policy": "weighted", "weights": [0.5, 0.5]}
    assert not Model.from_dict(d).is_finite()


def test_generation_8_adds_up_to_what_its_log_shows():
    # 388.5M positions after its eight batches (1,943 s each on a machine to itself); the log has 6 h 0 min 16 s
    # from the first batch's start to the end of a match of 2,433 s: 19,183 s before the match
    m = Model.load(EX / "lockdown_generation.yaml").with_overrides({
        "generations.count": 1, "levels.positions": 388.5 - 8 * 7.1, "selfplay.delay": 1943})
    r = m.run(seed=1)
    stages = {s["stage"]: s["mean_in"] for s in analysis.latency_breakdown(r)["generation"]["stages"]}
    before = stages["selfplay"] + stages["merge"] + stages["train"]
    assert before == pytest.approx(19183, rel=0.01)
    assert r.levels["positions"]["final"] == pytest.approx(388.5)


def test_the_match_decides_as_the_test_is_built_to():
    strong = sprt.match_study(10, 3000, matches=60)
    assert strong["ship"] >= 0.9 and 2000 < 2 * strong["pairs"] < 3400       # generation 9, +10.6: 2,558 games
    none = sprt.match_study(0, 3000, matches=60)
    assert none["ship"] <= 0.1 and none["undecided"] > 0.25                  # no gain: seldom shipped, often cut short
