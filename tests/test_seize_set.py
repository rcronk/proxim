"""CMP-13: an item holds a unit of a shared resource across several components (Seize, Release).
CMP-14: a component writes item attributes when it is done (`set`), so a job can go round a counted number of times.
Every expectation is worked by hand."""
import pytest

from proxim.errors import ProximError
from proxim.model import Model


def held(slots=1, jobs=3, release=True):
    comps = [{"name": "jobs", "type": "Source", "params": {"count": jobs, "interarrival": 0, "kind": "job"}},
             {"name": "slot", "type": "Seize", "params": {"resource": "workers"}},
             {"name": "read", "type": "Delay", "params": {"delay": 2}},
             {"name": "embed", "type": "Server", "params": {"service_time": 3, "resource": "gpu"}}]
    chain = ["jobs", "slot", "read", "embed"]
    if release:
        comps.append({"name": "free", "type": "Release", "params": {"resource": "workers"}})
        chain.append("free")
    comps.append({"name": "done", "type": "Sink", "params": {"keep_items": True}})
    chain.append("done")
    return {"name": "held", "resources": {"workers": {"kind": "counted", "capacity": slots},
                                          "gpu": {"kind": "counted", "capacity": 1}},
            "components": comps, "connections": [{"from": a, "to": b} for a, b in zip(chain, chain[1:])]}


def test_cmp13_a_slot_is_held_from_seize_to_release():
    """One slot: each job takes 2 + 3 s holding it, so three jobs end at 5, 10 and 15 s, and the second and third
    wait 5 and 10 s at the Seize. The slot is busy the whole 15 s."""
    r = Model.from_dict(held()).run()
    assert [round(i["completed_at"], 6) for i in r.components["done"]["items"]] == [5, 10, 15]
    s = r.components["slot"]
    assert s["seized"] == 3 and s["wait"]["mean"] == pytest.approx(5.0) and s["wait"]["max"] == pytest.approx(10.0)
    assert r.components["free"]["released"] == 3
    assert r.resources["workers"]["utilization"] == pytest.approx(1.0)
    assert r.resources["gpu"]["utilization"] == pytest.approx(9 / 15)


def test_cmp13_two_slots_share_the_resource_behind_them():
    """Two slots, one gpu: jobs 1 and 2 read from 0 to 2; the gpu serves them 2-5 and 5-8; job 3 takes the slot
    freed at 5, reads to 7, and has the gpu 8-11."""
    r = Model.from_dict(held(slots=2)).run()
    assert [round(i["completed_at"], 6) for i in r.components["done"]["items"]] == [5, 8, 11]
    assert r.components["slot"]["wait"]["max"] == pytest.approx(5.0)


def test_cmp13_a_sink_gives_back_what_an_item_still_holds():
    r = Model.from_dict(held(release=False)).run()
    assert [round(i["completed_at"], 6) for i in r.components["done"]["items"]] == [5, 10, 15]
    assert r.components["done"]["released_held"] == 3


def test_cmp13_a_release_of_what_is_not_held_says_where_the_item_came_from():
    m = held()
    m["connections"] = [c for c in m["connections"] if c["from"] != "jobs" and c["to"] != "read"] \
        + [{"from": "jobs", "to": "read"}]
    m["components"] = [c for c in m["components"] if c["name"] != "slot"]
    with pytest.raises(ProximError, match="free: gives back 'workers', but no Seize in the model takes it"):
        Model.from_dict(m).run()                      # nothing seizes it at all: the model's text shows that
    late = held()                                     # some items come round the Seize: only a run shows that
    late["components"].append({"name": "side", "type": "Source", "params": {"count": 1, "interarrival": 1, "kind": "side"}})
    late["connections"].append({"from": "side", "to": "read"})
    with pytest.raises(ProximError, match="holds no unit of 'workers'.*side > read > embed > free"):
        Model.from_dict(late).run()
    for c in m["components"]:
        if c["name"] == "free":
            c["params"]["if_not_held"] = "pass"
    assert Model.from_dict(m).run().components["free"]["not_held"] == 3


def test_cmp13_mistakes_are_refused():
    m = held()
    m["components"][1]["params"]["resource"] = "nope"
    with pytest.raises(ProximError, match="unknown resource 'nope'"):
        Model.from_dict(m).run()
    m = held()
    m["resources"]["workers"] = {"kind": "processor_sharing", "rate": 1}
    with pytest.raises(ProximError, match="shared by rate"):
        Model.from_dict(m).run()


def chain(batches=4, files=1, capacity=1):
    """A job does one batch (1 s), then goes to the back of the queue until its batches are done."""
    return {"name": "chain", "components": [
        {"name": "files", "type": "Source", "params": {"count": files, "interarrival": 0, "kind": "file",
                                                       "attrs": {"batches": batches, "done": 0}}},
        {"name": "queue", "type": "Merge", "params": {"inputs": ["new", "again"]}},
        {"name": "work", "type": "Server", "params": {"service_time": 1, "capacity": capacity,
                                                      "set": {"done": {"expr": "item.attrs['done'] + 1"}}}},
        {"name": "more", "type": "FanOut", "params": {"policy": "rules", "outputs": ["again", "finished"],
                                                      "rules": [{"when": "item.attrs['done'] < item.attrs['batches']", "to": "again"}],
                                                      "default": "finished"}},
        {"name": "end", "type": "Sink", "params": {"keep_items": True}}],
        "connections": [{"from": "files", "to": "queue.new"}, {"from": "queue", "to": "work"}, {"from": "work", "to": "more"},
                        {"from": "more.again", "to": "queue.again"}, {"from": "more.finished", "to": "end"}]}


def test_cmp14_a_job_goes_round_a_counted_number_of_times():
    """Four batches of 1 s: the file is finished at 4 s having been served four times."""
    r = Model.from_dict(chain()).run(duration=100)
    (item,) = r.components["end"]["items"]
    assert item["completed_at"] == pytest.approx(4.0) and item["attrs"]["done"] == 4
    assert r.components["work"]["out_count"] == 4


def test_cmp14_jobs_that_rejoin_the_back_take_turns():
    """Three files of four batches on one worker take turns: they finish at 10, 11 and 12 s."""
    r = Model.from_dict(chain(files=3)).run(duration=100)
    assert sorted(round(i["completed_at"], 6) for i in r.components["end"]["items"]) == [10, 11, 12]


def test_cmp14_set_takes_constants_and_distributions_on_a_delay_and_survives_yaml():
    m = {"name": "s", "components": [
        {"name": "a", "type": "Source", "params": {"count": 5, "interarrival": 1}},
        {"name": "d", "type": "Delay", "params": {"delay": 1, "set": {"lane": 2, "pages": {"dist": "uniform", "low": 10, "high": 20}}}},
        {"name": "z", "type": "Sink", "params": {"keep_items": True}}],
        "connections": [{"from": "a", "to": "d"}, {"from": "d", "to": "z"}]}
    again = Model.from_yaml(Model.from_dict(m).to_yaml())
    items = again.run(seed=3).components["z"]["items"]
    assert all(i["attrs"]["lane"] == 2 and 10 <= i["attrs"]["pages"] <= 20 for i in items)
    assert len({i["attrs"]["pages"] for i in items}) == 5
    m["components"][1]["params"]["set"] = ["lane"]
    with pytest.raises(ProximError, match="expected a mapping"):
        Model.from_dict(m).run()


def filling(extra=None):
    """Ten jobs, one at a time; each stores 100 and takes 1 s plus 1 s for every 500 already stored."""
    m = {"name": "filling", "levels": {"stored": 0},
         "components": [
             {"name": "jobs", "type": "Source", "params": {"count": 10, "interarrival": 0}},
             {"name": "store", "type": "Server", "params": {"service_time": {"expr": "1 + levels.stored / 500"},
                                                            "add": {"stored": 100}}},
             {"name": "end", "type": "Sink"}],
         "connections": [{"from": "jobs", "to": "store"}, {"from": "store", "to": "end"}]}
    m.update(extra or {})
    return m


def test_cmp15_a_level_fills_and_slows_the_work_that_fills_it():
    """Job k (from 0) takes 1 + 100k/500 s: ten jobs take 10 + 0.2 x 45 = 19 s and leave 1000 stored."""
    r = Model.from_dict(filling()).run()
    assert r.end_time == pytest.approx(19.0)
    assert r.levels["stored"]["final"] == 1000 and r.levels["stored"]["max"] == 1000
    assert r.metric("levels.stored.final") == 1000
    assert r.metrics_flat()["levels.stored.mean"] == pytest.approx(r.levels["stored"]["mean"])


def test_cmp15_a_level_can_start_part_full_and_be_overridden_and_survives_yaml():
    """Starting at 500 every job takes 1 s longer: 29 s."""
    m = Model.from_yaml(Model.from_dict(filling({"levels": {"stored": 500}})).to_yaml())
    assert m.run().end_time == pytest.approx(29.0)
    assert Model.from_dict(filling()).with_overrides({"levels.stored": 500}).run().end_time == pytest.approx(29.0)
    with pytest.raises(ProximError, match="unknown level"):
        Model.from_dict(filling()).with_overrides({"levels.kept": 5})


def test_cmp15_mistakes_with_levels_are_named():
    m = filling()
    m["components"][1]["params"]["add"] = {"kept": 1}
    with pytest.raises(ProximError, match="add names 'kept', which is not one of the model's levels \\(levels: stored\\)"):
        Model.from_dict(m).run()
    m = filling()
    m["components"][1]["params"]["service_time"] = {"expr": "1 + levels.kept"}
    with pytest.raises(ProximError, match="an expression reads levels.kept, which is not one of the model's levels"):
        Model.from_dict(m).run()
    with pytest.raises(ProximError, match="must be a plain name"):
        Model.from_dict(filling({"levels": {"a-b": 0}}))
    with pytest.raises(ProximError, match="starting amount must be a number"):
        Model.from_dict(filling({"levels": {"stored": "lots"}}))


def test_the_nomad_embedding_model_follows_the_six_days_it_was_measured_on():
    """examples/nomad_embedding.yaml against the server's log: sections stored after 2, 4 and 5.65 days were
    1,054,521, 1,655,600 and 2,083,147. The model is within 8% at each."""
    from pathlib import Path
    m = Model.load(str(Path(__file__).resolve().parent.parent / "examples" / "nomad_embedding.yaml"))
    for hours, measured in ((48, 1054521), (96, 1655600), (135.7, 2083147)):
        r = m.run(duration=hours * 3600)
        assert r.levels["stored"]["final"] == pytest.approx(measured, rel=0.08)
    still = m.with_overrides({"levels.growth": 0, "levels.read_growth": 0}).run(duration=135.7 * 3600)
    assert still.levels["stored"]["final"] > 1.4 * r.levels["stored"]["final"]
    assert any(p["path"] == "levels.growth" for p in m.parameters())


# --- cold-drive round 14: a newcomer builds a print shop with a held operator, a loop and a level ---

def _shop(**changes):
    import yaml
    d = yaml.safe_load(open("examples/print_shop.yaml"))
    for comp, params in changes.items():
        if comp in ("levels",):
            d[comp] = params
            continue
        c = next(c for c in d["components"] if c["name"] == comp)
        c.setdefault("params", {}).update(params)
    return d


def test_cmp15_the_report_has_the_levels():
    from proxim import analysis
    r = Model.from_dict(_shop()).run(duration=8 * 3600, seed=0)
    text = analysis.report(r) if hasattr(analysis, "report") else analysis.to_markdown(r)
    assert "## Levels" in text and "| printed |" in text and "| ink |" in text


def test_cmp13_waiting_at_a_seize_is_a_wait_and_a_queue():
    r = Model.from_dict(_shop(jobs={"interarrival": 120})).run(duration=8 * 3600, seed=0)
    seize = r.components["take_operator"]
    assert seize["wait"]["mean"] > 600, "three operators cannot keep up: jobs wait for one"
    assert seize["queue_length"]["mean"] > 1 and "waiting" not in seize, "those waiting are its queue, a count"
    assert r.items["job"]["wait"]["mean"] > seize["wait"]["mean"] * 0.9, "the item's own wait includes it"
    stage = r.components["out"]["stage_totals"]["job"]["stages"]["take_operator"]
    assert stage["wait"] / stage["n"] > 600 and stage["in"] == 0


def test_cmp14_a_missing_attribute_says_what_the_item_has():
    m = Model.from_dict(_shop(printer={"set": {"done": {"expr": "item.attrs['don'] + 1"}}}))
    with pytest.raises(Exception, match=r"the item has no attribute 'don'; did you mean 'done'\? \(it has: done, posters\)"):
        m.run(duration=3600)


def test_cmp13_cmp15_validate_finds_the_mistakes_a_run_would_stop_on():
    def messages(d):
        return [f"{p.severity} {p.component}: {p.message}" for p in Model.from_dict(d).validate()]

    assert messages(_shop()) == []
    d = _shop()
    d["components"] = [c for c in d["components"] if c["name"] != "take_operator"]
    d["connections"] = [c for c in d["connections"] if "take_operator" not in (c["from"], c["to"])] + [{"from": "jobs", "to": "prep"}]
    assert any(m.startswith("error free_operator: gives back 'operators', but no Seize") for m in messages(d))
    d = _shop()
    d["components"] = [c for c in d["components"] if c["name"] != "free_operator"]
    d["connections"] = [c for c in d["connections"] if "free_operator" not in (c["from"], c["to"])] + [{"from": "pack", "to": "out"}]
    assert any(m.startswith("warning take_operator: no Release gives 'operators' back") for m in messages(d))
    assert any("error printer: add names 'printd', which is not one of the model's levels; did you mean 'printed'?" in m
               for m in messages(_shop(printer={"add": {"printd": 1}})))
    bad = messages(_shop(printer={"service_time": {"expr": "90 * (1 + levels.inc)"}}))
    assert any("error printer: an expression reads levels.inc" in m and "did you mean 'ink'?" in m for m in bad)


def test_cmp13_an_override_of_a_resource_by_its_bare_name_says_the_path():
    m = Model.from_dict(_shop())
    with pytest.raises(Exception, match=r"resources\.operators\.capacity"):
        m.with_overrides({"operators.capacity": 2})
    assert m.with_overrides({"resources.operators.capacity": 2, "levels.ink": 0}).levels["ink"] == 0


# --- the four points round 14 left open ---

SPACE = {"resources.operators.capacity": {"type": "int", "low": 2, "high": 4}}


def test_opt1_optimize_says_when_the_settings_it_ranks_were_saturated():
    from proxim.optimize import optimize
    busy = Model.from_dict(_shop(jobs={"interarrival": "4 min"}))
    res = optimize(busy, SPACE, "items.job.latency.mean", {"duration": "8 h"}, method="grid", parallel=False)
    assert all(t.get("unstable") for t in res["trials"])
    assert any(n.startswith("Not in a steady state in every setting tried, the best one included (") for n in res["notes"])
    two = next(t for t in res["trials"] if t["params"]["resources.operators.capacity"] == 2)
    assert two["unstable"] == ["resources.operators saturated"], "jobs pile up waiting for an operator: a resource overrun counts"
    assert any("that may be chance" in n for n in res["notes"]), "3 and 4 operators differ by little on one run each"
    quiet = Model.from_dict(_shop(jobs={"interarrival": "20 min"}))
    res = optimize(quiet, SPACE, "items.job.latency.mean", {"duration": "8 h"}, method="grid", parallel=False)
    assert not any("steady state" in n for n in res["notes"])


def test_cost_advise_says_when_the_settings_it_weighs_were_saturated_and_what_to_add_with_no_costs():
    from proxim.advise import advise, AdviseError
    d = _shop(jobs={"interarrival": "4 min"})
    with pytest.raises(AdviseError, match=r"--override costs\.resources\.operators\.per_hour=25.*proxim optimize"):
        advise(Model.from_dict(d), SPACE, {"duration": "8 h"}, "items.job.latency.mean", method="grid", parallel=False)
    d["costs"] = {"resources": {"operators": {"per_hour": 25}}}
    res = advise(Model.from_dict(d), SPACE, {"duration": "8 h"}, "items.job.latency.mean", method="grid", parallel=False)
    assert res["unsteady"]["now"] and res["unsteady"]["settings"] == 4
    assert "Not in a steady state in every setting tried, the model as it is now included (printer saturated" in res["text"]
    assert "Judge such settings by what gets done" in res["text"]


def test_vis1_the_diagram_gives_a_fanouts_rule_and_a_long_expression_in_full():
    from proxim.diagram import render_svg
    svg = render_svg(Model.load("examples/print_shop.yaml"))
    assert "more: goes to again when item.attrs[&#x27;done&#x27;] &lt; item.attrs[&#x27;posters&#x27;]; otherwise to finished" in svg
    assert "printer: service_time = 90 * (1 + levels.ink * levels.printed / 1000)" in svg


def test_ana3_the_sensitivity_table_numbers_the_rows_it_shows(capsys):
    from proxim.cli import main
    assert main(["sensitivity", "examples/print_shop.yaml", "--duration", "8 h", "--objective", "items.job.latency.mean"]) == 0
    out = capsys.readouterr().out
    ranks = [int(line.split("|")[1]) for line in out.splitlines() if line.startswith("| ") and line.split("|")[1].strip().isdigit()]
    assert "had no measurable effect" in out and ranks == list(range(1, len(ranks) + 1))


def test_cmp13_an_item_waits_for_a_unit_only_as_long_as_its_patience():
    """One bed held 10 s by each patient; patients at 0, 1 and 2 s will wait 6 s. The first has the bed to 10 s;
    the second gives up at 7 s and the third at 8 s, leaving by `left`."""
    d = {"name": "beds", "resources": {"bed": {"kind": "counted", "capacity": 1}},
         "components": [
             {"name": "in", "type": "Source", "params": {"replay": [{"at": 0}, {"at": 1}, {"at": 2}]}},
             {"name": "bed", "type": "Seize", "params": {"resource": "bed", "patience": "6 s"}},
             {"name": "treat", "type": "Delay", "params": {"delay": "10 s"}},
             {"name": "free", "type": "Release", "params": {"resource": "bed"}},
             {"name": "home", "type": "Sink"}, {"name": "walked", "type": "Sink", "params": {"keep_items": True}}],
         "connections": [{"from": "in", "to": "bed"}, {"from": "bed", "to": "treat"}, {"from": "treat", "to": "free"},
                         {"from": "free", "to": "home"}, {"from": "bed.left", "to": "walked"}]}
    r = Model.from_dict(d).run(duration=30)
    s = r.components["bed"]
    assert s["seized"] == 1 and s["left"] == 2 and s["left_wait"]["mean"] == pytest.approx(6.0)
    assert s["left_share"] == pytest.approx(2 / 3)
    assert [round(i["completed_at"], 6) for i in r.components["walked"]["items"]] == [7, 8]
    assert r.resources["bed"]["utilization"] == pytest.approx(10 / 30)       # those who left never held it
    # with nowhere to go they leave the model, and a later patient still gets the bed
    d["connections"] = d["connections"][:-1]
    d["components"][0]["params"]["replay"].append({"at": 12})
    r = Model.from_dict(d).run(duration=30)
    assert r.components["bed"]["left"] == 2 and r.components["bed"]["seized"] == 2


def test_nfr_a_long_line_for_a_resource_keeps_its_order_without_being_sorted_again():
    """Round 17: 28,000 waiting at a Seize made every arrival sort the whole line. The line now puts a newcomer in
    its place: by priority first, then in order of asking."""
    from types import SimpleNamespace
    from proxim.engine.resources import _WaitingLine
    line = _WaitingLine()
    asks = [SimpleNamespace(key=(p, t), name=f"{p}-{t}") for t, p in enumerate([1, 0, 1, 0, 2, 1])]
    for a in asks:
        line.append(a)
    assert [a.name for a in line] == ["0-1", "0-3", "1-0", "1-2", "1-5", "2-4"]
    import time
    d = {"name": "q", "resources": {"t": {"kind": "counted", "capacity": 1}},
         "components": [{"name": "s", "type": "Source", "params": {"interarrival": 0.01, "count": 20000}},
                        {"name": "z", "type": "Seize", "params": {"resource": "t"}},
                        {"name": "w", "type": "Delay", "params": {"delay": 1}},
                        {"name": "r", "type": "Release", "params": {"resource": "t"}}, {"name": "k", "type": "Sink"}],
         "connections": [{"from": a, "to": b} for a, b in zip("szwr", "zwrk")]}
    began = time.perf_counter()
    r = Model.from_dict(d).run(duration=250)
    assert r.components["k"]["in_count"] == 249 and r.components["z"]["queue_length"]["max"] > 19000
    assert time.perf_counter() - began < 10          # it took about 17 s before, about 1 s now
