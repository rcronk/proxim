"""Changes from the cold-drive agent round on on_failure, conditional steps and the uv example (2026-12-24)."""
import pytest

from proxim import analysis
from proxim.cli import main
from proxim.errors import ProximError
from proxim.model import Model

STEPS = [{"name": "a", "duration": 60}, {"name": "b", "duration": 120, "deps": ["a"], "failure": 1.0},
         {"name": "c", "duration": 240, "deps": ["a"]}, {"name": "d", "duration": 180, "deps": ["b", "c"]},
         {"name": "e", "duration": 60, "deps": ["d"]}]


def model(steps=STEPS, src=None, **pipe):
    return {"components": [
        {"name": "src", "type": "Source", "params": {"count": 4, "interarrival": 1000, "kind": "run", **(src or {})}},
        {"name": "ci", "type": "Pipeline", "params": {"steps": steps, **pipe}},
        {"name": "pool", "type": "Server", "params": {"capacity": 10}},
        {"name": "green", "type": "Sink"}, {"name": "red", "type": "Sink"}],
        "connections": [{"from": "src", "to": "ci.in"}, {"from": "ci.steps", "to": "pool"},
                        {"from": "pool", "to": "ci.done"}, {"from": "ci.out", "to": "green"},
                        {"from": "ci.failed", "to": "red"}]}


def test_steps_that_never_started_are_counted_when_the_job_stops_at_a_failure_too():
    r = Model.from_dict(model()).run()
    st = r.components["ci"]["steps"]
    assert st["d"]["not_run"] == 4 == st["e"]["not_run"] and "not_run" not in st["c"]
    assert st["a"]["runs"] == 4 == st["c"]["runs"] and st["d"]["runs"] == 0


def test_the_critical_path_table_says_its_shares_are_of_successful_jobs_and_shows_steps_not_run():
    steps = [dict(s, failure=0.5) if s["name"] == "b" else s for s in STEPS]
    r = Model.from_dict(model(steps, {"count": 200})).run(seed=1)
    text = analysis.report(r)
    assert "| not run |" in text and "of the jobs that succeeded" in text
    assert "because a step before it failed" in text


def test_a_step_can_be_switched_off_in_the_model_or_by_an_override():
    off = Model.from_dict(model([dict(s, failure=0) for s in STEPS])).with_overrides({"ci.steps.c.skip": True}).run()
    assert off.components["ci"]["steps"]["c"]["skipped"] == 4 and off.components["ci"]["steps"]["c"]["runs"] == 0
    assert off.components["green"]["latency"]["max"] == 60 + 120 + 180 + 60       # b gates d now, not c
    with pytest.raises(ProximError, match="'duration', 'failure', 'chance' or 'skip'"):
        Model.from_dict(model()).with_overrides({"ci.steps.c.when": "x"})
    with pytest.raises(ProximError, match="skip is true or false"):
        Model.from_dict(model([dict(STEPS[0], skip="maybe")]))


def test_skip_from_the_command_line(tmp_path, capsys):
    import yaml
    p = tmp_path / "m.yaml"
    p.write_text(yaml.safe_dump(model([dict(s, failure=0) for s in STEPS])))
    assert main(["run", str(p), "--override", "ci.steps.c.skip=true", "--format", "json"]) == 0
    assert '"skipped": 4' in capsys.readouterr().out


def test_a_cycle_names_its_steps_and_a_bad_failure_names_its_value():
    loop = [{"name": "a", "duration": 1}, {"name": "b", "duration": 1, "deps": ["c"]},
            {"name": "c", "duration": 1, "deps": ["b"]}]
    with pytest.raises(ProximError, match="each of b, c waits"):
        Model.from_dict(model(loop))
    with pytest.raises(ProximError, match="from 0 to 1, not 1.2"):
        Model.from_dict(model([{"name": "a", "duration": 1, "failure": 1.2}]))


def test_a_value_that_names_no_output_of_a_by_attr_fanout_is_warned_about():
    d = model([{"name": "a", "duration": 1, "attrs": {"pool": "x"}}, {"name": "b", "duration": 1, "attrs": {"pool": "sx"}}])
    d["components"] += [{"name": "route", "type": "FanOut", "params": {"policy": "by_attr", "attr": "pool",
                                                                     "outputs": ["x", "y"], "default": "y"}},
                        {"name": "pool2", "type": "Server", "params": {"capacity": 1}}]
    d["connections"] = [c for c in d["connections"] if c["from"] != "ci.steps"] + [
        {"from": "ci.steps", "to": "route"}, {"from": "route.x", "to": "pool"}, {"from": "route.y", "to": "pool2"},
        {"from": "pool2", "to": "ci.done"}]
    msgs = [p.message for p in Model.from_dict(d).validate() if p.severity == "warning"]
    assert any("step 'b' sets pool to 'sx'" in m and "go to the default, 'y'" in m for m in msgs)
    assert not any("'x'," in m and "step 'a'" in m for m in msgs)


def test_a_server_on_a_shared_resource_that_never_waits_shows_no_queue():
    d = model([{"name": "a", "duration": 5}])
    d["components"][2]["params"] = {"resource": "lock"}
    d["resources"] = {"lock": {"capacity": 1}}
    r = Model.from_dict(d).run()
    assert r.components["pool"]["queue_length"]["max"] == 0 and r.components["pool"]["wait"]["max"] == 0


def test_supersede_by_an_attribute_nothing_sets_is_warned_about():
    msgs = [p.message for p in Model.from_dict(model(supersede_by="branch")).validate()]
    assert any("no job is ever replaced" in m for m in msgs)
    ok = Model.from_dict(model(src={"attrs": {"branch": "b"}}, supersede_by="branch")).validate()
    assert not any("replaced" in p.message for p in ok)


def test_large_counts_are_printed_in_full():
    assert analysis._f(11226.0) == "11226" and analysis._f(0.01234) == "0.01234"


# ---- second round: supersede_by and chance (2026-12-25) ------------------------------------------------------

def _pushes(replay, sink=False, **pipe):
    d = model([{"name": "a", "duration": 25}], supersede_by="branch", **pipe)
    d["components"][0]["params"] = {"kind": "run", "replay": replay}
    if sink:
        d["components"].append({"name": "cancelled", "type": "Sink"})
        d["connections"].append({"from": "ci.superseded", "to": "cancelled"})
    return d


def test_the_run_report_has_a_table_of_replaced_jobs():
    r = Model.from_dict(_pushes([{"at": 10 * i, "branch": "b"} for i in range(5)])).run()
    text = analysis.report(r)
    assert "## Jobs replaced by a newer one" in text and "| ci | 4 | 80.0% | 10 s | 10 s | 4 |" in text
    assert "| pool | 4 | 40 s |" in text


def test_a_replayed_attribute_counts_for_supersede_by_and_a_misspelt_one_is_warned_about():
    d = _pushes([{"at": 0, "branch": "b"}])
    assert not any("replaced" in p.message for p in Model.from_dict(d).validate())
    d["components"][1]["params"]["supersede_by"] = "brnch"
    assert any("no job is ever replaced" in p.message for p in Model.from_dict(d).validate())


def test_times_of_replaced_jobs_have_a_unit_and_the_count_is_there_when_nothing_replaces():
    assert analysis.metric_dimension("components.ci.superseded_after.mean") == "time"
    assert analysis.metric_dimension("components.pool.withdrawn_work") == "time"
    assert Model.from_dict(model()).run().components["ci"]["jobs_superseded"] == 0


def test_a_sink_does_not_call_replaced_jobs_completed():
    r = Model.from_dict(_pushes([{"at": 10 * i, "branch": "b"} for i in range(3)], sink=True)).run()
    gone = r.components["cancelled"]
    assert gone["in_count"] == 2 and gone["unserved"] == 2 and gone["completed"] == 0
    assert gone["latency"]["mean"] == 10                           # how far in they were, still told
    assert "| run @ cancelled |" not in analysis.report(r)          # not a row of completed items


def test_the_note_on_skipped_steps_names_chance():
    steps = [{"name": "a", "duration": 1}, {"name": "b", "duration": 1, "chance": 0.5}]
    assert "its `chance` fell the other way" in analysis.report(Model.from_dict(model(steps)).run())
