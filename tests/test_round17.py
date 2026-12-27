"""Cold-drive round 17: four kinds of system (an emergency department, a call centre, a warehouse, a web service
under retries). One test for each point fixed."""
from types import SimpleNamespace

import pytest

from proxim import analysis
from proxim.errors import ProximError
from proxim.model import Model


def cli(capsys, *args):
    from proxim.cli import main
    try:
        code = main(list(args))
    except SystemExit as e:
        code = e.code
    got = capsys.readouterr()
    return SimpleNamespace(returncode=code, stdout=got.out, stderr=got.err)


def triage(**source):
    return {"name": "triage", "components": [
        {"name": "arrivals", "type": "Source", "params": {"interarrival": {"dist": "exponential", "mean": "1 min"}, **source}},
        {"name": "doc", "type": "Server", "params": {"service_time": "55 s"}},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "arrivals", "to": "doc", "queue": {"discipline": "priority"}}, {"from": "doc", "to": "out"}]}


def test_cmp_a_source_makes_a_mix_of_kinds():
    m = Model.from_dict(triage(kinds={"urgent": 0.1, "standard": 0.6, "minor": 0.3}))
    r = m.run(duration="14 d", seed=1)
    done = {k: v["completed"] for k, v in r.items.items()}
    total = sum(done.values())
    assert set(done) == {"urgent", "standard", "minor"}
    assert done["urgent"] / total == pytest.approx(0.1, abs=0.01) and done["minor"] / total == pytest.approx(0.3, abs=0.015)
    assert Model.from_dict(m.to_dict()).run(duration="1 d", seed=1).items.keys() == m.run(duration="1 d", seed=1).items.keys()


def test_cmp_priority_may_be_written_from_the_items_own_kind():
    # it used to pass validate and then stop the run with "'NoneType' object has no attribute 'attrs'"
    m = Model.from_dict(triage(kinds={"urgent": 0.1, "standard": 0.9},
                               priority={"expr": "0 if item.kind == 'urgent' else 5"}))
    r = m.run(duration="14 d", seed=1)
    assert r.items["urgent"]["latency"]["mean"] < 0.5 * r.items["standard"]["latency"]["mean"]


def test_cmp_a_mix_of_kinds_is_asked_for_by_name():
    with pytest.raises(ProximError, match="for a mix of kinds give `kinds`"):
        Model.from_dict(triage(kind={"dist": "choice", "values": ["a", "b"]}))
    with pytest.raises(ProximError, match="not both"):
        Model.from_dict(triage(kind="a", kinds={"a": 1, "b": 1}))
    with pytest.raises(ProximError, match="expected names with weights"):
        Model.from_dict(triage(kinds={"a": "many"}))


def shop(sink=None, costs=None, service="55 s"):
    d = triage()
    d["components"][1]["params"] = {"service_time": service, "failure": 0.25}
    d["components"] += [{"name": "refused", "type": "Sink", "params": sink or {}}]
    d["connections"] += [{"from": "doc.failed", "to": "refused"}]
    d["costs"] = costs or {"items": {"item": {"value": 10}}}
    return d


def test_ana_what_reaches_a_sink_for_the_lost_is_not_completed_and_earns_nothing():
    # round 17: a failed request that reached a Sink counted as completed and earned its value
    as_was = Model.from_dict(shop()).run(duration="2 d", seed=1)
    lost = Model.from_dict(shop({"counts_as": "lost"})).run(duration="2 d", seed=1)
    n_failed = lost.components["refused"]["in_count"]
    assert n_failed > 100
    assert lost.items["item"]["completed"] == as_was.items["item"]["completed"] - n_failed
    assert lost.items["item"]["left"] == n_failed
    assert lost.cost["revenue"] == pytest.approx(as_was.cost["revenue"] - 10 * n_failed)


def test_ana_items_not_finished_at_the_end_are_said():
    # round 17: a one-week run said "done in time 100%" while 15% of the orders had not finished
    costs = {"items": {"item": {"value": {"full": 10, "until": "1 h"}}}}
    r = Model.from_dict(shop(costs=costs, service="90 s")).run(duration="1 d", seed=1)      # more arrives than is served
    row = r.cost["items"]["item"]
    assert row["unfinished"] == r.wip["item"]["current"] > 100
    text = analysis.report(r)
    assert "not finished at the end" in text and "Not finished when the run ended:" in text
    assert '"done in time" is a share of the completed only' in text
    calm = analysis.report(Model.from_dict(shop(costs=costs, service="20 s")).run(duration="1 d", seed=1))
    assert "Not finished when the run ended" not in calm


def call(timeout="4 s", extra=None, to=True):
    """One server, 10 s a job; jobs at 0, 1 and 20 s. With a 4 s timeout the first two time out at 4 and 5 s; the
    server still works 0-10 and 10-20 s on them; the third is served 20-30 s... and times out at 24 s too."""
    d = {"name": "call", "components": [
        {"name": "callers", "type": "Source", "params": {"replay": [{"at": 0}, {"at": 1}, {"at": 20}]}},
        {"name": "api", "type": "Server", "params": {"service_time": "10 s", "timeout": timeout, **(extra or {})}},
        {"name": "ok", "type": "Sink"}, {"name": "gave_up", "type": "Sink", "params": {"keep_items": True, "counts_as": "lost"}}],
        "connections": [{"from": "callers", "to": "api"}, {"from": "api", "to": "ok"}]
                       + ([{"from": "api.timed_out", "to": "gave_up"}] if to else [])}
    return d


def test_cmp_the_sender_stops_waiting_while_the_server_still_does_the_work():
    r = Model.from_dict(call()).run(duration=60)
    api = r.components["api"]
    assert api["timed_out"] == 3 and api["timed_out_work"] == pytest.approx(30.0)
    assert [round(i["completed_at"], 6) for i in r.components["gave_up"]["items"]] == [4, 5, 24]
    assert r.components["ok"]["in_count"] == 0
    assert api["busy"]["mean"] == pytest.approx(30 / 60)             # busy on work nobody waited for
    assert r.items["item"]["completed"] == 0 and r.items["item"]["left"] == 3 and r.wip["item"]["current"] == 0


def test_cmp_a_call_that_comes_back_in_time_is_not_timed_out_later():
    r = Model.from_dict(call(timeout="15 s")).run(duration=60)        # done at 10, 20 (19 s: too late) and 30 s
    api = r.components["api"]
    assert api["timed_out"] == 1 and api["timed_out_work"] == pytest.approx(10.0)
    assert r.components["ok"]["in_count"] == 2 and r.wip["item"]["current"] == 0


def test_cmp_a_timed_out_call_with_nowhere_to_go_leaves_the_model():
    r = Model.from_dict(call(to=False)).run(duration=60)
    assert r.components["api"]["timed_out"] == 3 and r.items["item"]["left"] == 3 and r.wip["item"]["current"] == 0


def test_cmp_a_timeout_works_on_a_shared_resource_too():
    d = call(extra={"resource": "pool"})
    d["resources"] = {"pool": {"kind": "counted", "capacity": 1}}
    r = Model.from_dict(d).run(duration=60)
    assert r.components["api"]["timed_out"] == 3 and r.components["api"]["timed_out_work"] == pytest.approx(30.0)
    assert r.wip["item"]["current"] == 0


def test_expr_an_attribute_is_added_up_over_a_batchs_members():
    # round 17: pick time from the lines of all the orders on a cart could not be written
    d = {"name": "cart", "components": [
        {"name": "orders", "type": "Source", "params": {"replay": [{"at": 0, "attrs": {"lines": 2}}, {"at": 0, "attrs": {"lines": 5}},
                                                                    {"at": 0, "attrs": {"lines": 3}}]}},
        {"name": "cart", "type": "Batch", "params": {"size": 3}},
        {"name": "pick", "type": "Server", "params": {"service_time": {"expr": "10 * total(item, 'lines') + item.count"}}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "orders", "to": "cart"}, {"from": "cart", "to": "pick"}, {"from": "pick", "to": "done"}]}
    r = Model.from_dict(d).run()
    assert r.components["pick"]["service"]["mean"] == pytest.approx(10 * 10 + 3)
    d["components"][2]["params"]["service_time"] = {"expr": "sum(c.attrs['lines'] for c in item.children)"}
    with pytest.raises(ProximError, match=r"total\(item, 'name'\)"):
        Model.from_dict(d)
    d["components"][2]["params"]["service_time"] = {"expr": "item.members"}
    with pytest.raises(ProximError, match="an item has id, kind, created"):
        Model.from_dict(d).run()


def test_mod_a_saved_model_keeps_the_values_as_they_were_written(tmp_path):
    # round 17: --save-model turned `5 min` into 300.0 and a capacity of 3 into 3.0
    d = triage()
    d["components"][1]["params"] = {"service_time": "5 min", "capacity": 3}
    m = Model.from_dict(d)
    saved = m.to_dict()["components"][1]["params"]
    assert saved == {"service_time": "5 min", "capacity": 3}
    changed = m.with_overrides({"doc.capacity": 4, "doc.service_time": "90 s"}).to_dict()["components"][1]["params"]
    assert changed == {"service_time": "90 s", "capacity": 4}
    m.save(tmp_path / "m.yaml")
    assert "5 min" in (tmp_path / "m.yaml").read_text()
    assert Model.load(tmp_path / "m.yaml").run(duration="1 h", seed=1).metrics_flat() == m.run(duration="1 h", seed=1).metrics_flat()


def test_ex_retries_turn_a_slow_spell_into_a_storm_and_a_short_queue_ends_it():
    """examples/retry_storm.yaml, cut to 25 minutes with the slow spell from minute 5 to 10: fifteen minutes
    after it, callers that retry are still getting nothing; with a short queue in front they are served."""
    from pathlib import Path
    d = Model.load(Path(__file__).parent.parent / "examples" / "retry_storm.yaml").to_dict()
    for c in d["components"]:
        if c["name"] == "payment":
            c["params"]["load_factor"] = {"expr": "5 if 300 <= now < 600 else 1"}
        if c["name"] == "answered":
            c["params"]["add"] = {"ok_late": {"expr": "1 if now >= 1200 else 0"}}
    storm = Model.from_dict(d).run(duration=1500, seed=1)
    assert storm.levels["ok_late"]["final"] < 0.05 * 20 * 300          # of 6,000 asked in the last five minutes
    assert storm.components["payment"]["timed_out_work"] > 3600        # over an hour of work for nobody
    for c in d["connections"]:
        if str(c["to"]).split(".")[0] == "payment":
            c["queue"] = {"capacity": 16, "on_full": "drop"}
    calm = Model.from_dict(d).run(duration=1500, seed=1)
    assert calm.levels["ok_late"]["final"] > 0.95 * 20 * 300
