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
    with pytest.raises(ProximError, match="holds no unit of 'workers'.*jobs > read > embed > free"):
        Model.from_dict(m).run()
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
    with pytest.raises(ProximError, match="add names 'kept', which is not one of the model's levels \\(stored\\)"):
        Model.from_dict(m).run()
    m = filling()
    m["components"][1]["params"]["service_time"] = {"expr": "1 + levels.kept"}
    with pytest.raises(ProximError, match="no level named 'kept'"):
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
