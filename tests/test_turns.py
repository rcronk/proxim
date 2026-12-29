"""CMP-20: a server shared between groups of items that serves one group at a time (TurnServer)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from proxim.errors import ModelError
from proxim.model import Model

EX = Path(__file__).parent.parent / "examples"


def two(params, a=None, b=None, extra=()):
    comps = [{"name": "a", "type": "Source", "params": a or {"interarrival": {"dist": "exponential", "mean": 0.5}, "kind": "a"}},
             {"name": "b", "type": "Source", "params": b or {"interarrival": {"dist": "exponential", "mean": 0.5}, "kind": "b"}},
             {"name": "m", "type": "Merge"},
             {"name": "s", "type": "TurnServer", "params": params},
             {"name": "k", "type": "Sink", "params": {"keep_items": True}}, *extra]
    return Model.from_dict({"name": "t", "components": comps, "connections": [
        {"from": "a", "to": "m.a"}, {"from": "b", "to": "m.b"}, {"from": "m", "to": "s"}, {"from": "s", "to": "k"}]})


def test_cmp20_with_nothing_lost_in_turning_the_wait_is_that_of_one_queue():
    # M/D/1 with 4 a second and 0.1 s each: wait = rho * b / (2 * (1 - rho)) = 0.4 * 0.1 / 1.2 = 33.3 ms, whatever the order
    s = two({"service_time": 0.1}).run(duration=20000, seed=1).components["s"]
    assert s["wait"]["mean"] == pytest.approx(0.0333, rel=0.05)
    assert s["utilization"] == pytest.approx(0.4, rel=0.03) and s["switching_share"] == 0


def test_cmp20_it_stays_with_a_group_while_that_group_has_work():
    # 3 of a at 0, 0, 0 and one b at 0.05: b is served only when a has run out, at 3.0; then the turn costs 0.5
    m = two({"service_time": 1.0, "switch_time": 0.5},
            a={"interarrival": 0, "count": 3, "kind": "a"}, b={"interarrival": 0, "start": 0.05, "count": 1, "kind": "b"})
    r = m.run(duration=10, seed=1)
    done = {(i["kind"], round(i["completed_at"], 3)) for i in r.components["k"]["items"]}
    assert done == {("a", 1.0), ("a", 2.0), ("a", 3.0), ("b", 4.5)}
    s = r.components["s"]
    assert s["switches"] == 1 and s["groups"]["b"]["wait"]["mean"] == pytest.approx(3.45)
    assert s["groups"]["a"]["turns"] == 1 and s["groups"]["b"]["served"] == 1


def test_cmp20_a_waiting_limit_passes_the_turn_once_the_item_in_service_is_done():
    # a never runs out (10 at once, 1 s each); b arrives at 0.5 and may wait 2 s: served after the a that ends at 3
    m = two({"service_time": 1.0, "max_wait": 2.0},
            a={"interarrival": 0, "count": 10, "kind": "a"}, b={"interarrival": 0, "start": 0.5, "count": 1, "kind": "b"})
    items = m.run(duration=20, seed=1).components["k"]["items"]
    assert [round(i["completed_at"], 3) for i in items if i["kind"] == "b"] == [4.0]
    # without the limit b waits for all ten
    m = two({"service_time": 1.0}, a={"interarrival": 0, "count": 10, "kind": "a"},
            b={"interarrival": 0, "start": 0.5, "count": 1, "kind": "b"})
    assert [round(i["completed_at"], 3) for i in m.run(duration=20, seed=1).components["k"]["items"] if i["kind"] == "b"] == [11.0]


def test_cmp20_a_turn_can_be_limited_in_time_or_in_items():
    a, b = {"interarrival": 0, "count": 10, "kind": "a"}, {"interarrival": 0, "start": 0.5, "count": 10, "kind": "b"}
    order = lambda r: "".join(i["kind"] for i in sorted(r.components["k"]["items"], key=lambda i: i["completed_at"]))  # noqa: E731
    assert order(two({"service_time": 1.0, "max_served": 2}, a=a, b=b).run(duration=30, seed=1)) == "aabb" * 5
    assert order(two({"service_time": 1.0, "max_stay": 3.0}, a=a, b=b).run(duration=30, seed=1)).startswith("aaabbbaaabbb")


def test_cmp20_several_of_the_group_in_turn_are_served_side_by_side_and_the_turn_waits_for_them():
    m = two({"service_time": 1.0, "capacity": 2}, a={"interarrival": 0, "count": 3, "kind": "a"},
            b={"interarrival": 0, "start": 0.1, "count": 2, "kind": "b"})
    done = sorted((round(i["completed_at"], 3), i["kind"]) for i in m.run(duration=20, seed=1).components["k"]["items"])
    assert done == [(1.0, "a"), (1.0, "a"), (2.0, "a"), (3.0, "b"), (3.0, "b")]


def test_cmp20_groups_come_from_any_expression_and_a_bad_one_is_refused():
    m = two({"service_time": 0.1, "by": "'big' if item.size > 5 else 'small'"},
            a={"interarrival": 1, "size": 10, "kind": "a"}, b={"interarrival": 1, "size": 1, "kind": "b"})
    assert set(m.run(duration=20, seed=1).components["s"]["groups"]) == {"big", "small"}
    with pytest.raises(ModelError, match="by"):
        two({"service_time": 0.1, "by": "item.kind ==="}).run(duration=1, seed=1)
    with pytest.raises(ModelError, match="max_wait must be above 0"):
        two({"service_time": 0.1, "max_wait": 0}).run(duration=1, seed=1)


def test_cmp20_the_time_lost_turning_is_reported_and_is_a_knob():
    from proxim import analysis
    m = two({"service_time": 0.1, "switch_time": 0.3})
    s = m.run(duration=2000, seed=1).components["s"]
    assert s["switching_share"] == pytest.approx(s["switches"] * 0.3 / 2000, rel=0.01)
    assert s["utilization"] == pytest.approx(0.4 + s["switching_share"], abs=0.02)
    knobs = {k["path"] for k in analysis.knobs_for(m)}
    assert {"s.service_time", "s.switch_time"} <= knobs


def test_cmp20_the_busy_disk_as_a_turn_server_matches_the_real_one_where_it_was_not_fitted():
    sys.path.insert(0, str(EX))
    try:
        spec = importlib.util.spec_from_file_location("disk_in_turns", EX / "disk_in_turns.py")
        ex = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ex)
    finally:
        sys.path.remove(str(EX))
    rec = json.loads((EX / "data" / "disk_in_turns.json").read_text())
    for rate in ("2", "10", "40"):                                     # the three rates the fit never saw
        real, model = rec["rates"][rate]["real"], rec["rates"][rate]["model"]
        assert abs(model["mean_ms"] / real["mean_ms"] - 1) < 0.08
    seen = ex.real()
    got = ex.figures((10, rec["limit"], rec["limit_s"], rec["our_read_ms"] / 1e3, rec["move_ms"] / 1e3, 300))
    assert abs(got["mean_ms"] / seen[10]["mean_ms"] - 1) < 0.15 and got["their_ms_per_read"] > 25


def test_cmp20_a_server_that_keeps_going_round_waits_as_the_textbook_says():
    # Symmetric exhaustive polling (Takagi): N queues, each lambda a second, service b, a walk of r between queues:
    # W = (N * lambda * b^2 + r * (N - rho)) / (2 * (1 - rho)) for fixed b and r, rho = N * lambda * b.
    # N = 2, lambda = 2, b = 0.1, r = 0.3: (0.04 + 0.48) / 1.2 = 0.4333 s
    m = two({"service_time": 0.1, "switch_time": 0.3, "order": "round", "groups": ["a", "b"], "when_idle": "move_on"})
    s = m.run(duration=40000, seed=1).components["s"]
    assert s["wait"]["mean"] == pytest.approx(0.4333, rel=0.03)
    assert s["switching_share"] == pytest.approx(0.6, abs=0.01)          # all the time it is not serving
    with pytest.raises(ModelError, match="move_on needs"):
        two({"service_time": 0.1, "when_idle": "move_on"}).run(duration=1, seed=1)


def test_cmp20_a_fixed_round_and_a_line_that_holds_only_so_many():
    c = {"name": "c", "type": "Source", "params": {"interarrival": 0, "count": 2, "kind": "c"}}
    comps = two({"service_time": 1.0, "order": "round", "groups": ["c", "b", "a"], "max_served": 1},
                a={"interarrival": 0, "count": 2, "kind": "a"}, b={"interarrival": 0, "count": 2, "kind": "b"}).to_dict()
    comps["components"].append(c)
    comps["components"][2]["params"] = {"inputs": ["a", "b", "c"]}
    comps["connections"].append({"from": "c", "to": "m.c"})
    r = Model.from_dict(comps).run(duration=20, seed=1)
    order = "".join(i["kind"] for i in sorted(r.components["k"]["items"], key=lambda i: i["completed_at"]))
    assert order[0] == "a" and order[1:] in ("cbacb", "bacbc")           # a came first; then round c, b, a
    # a line of 3: of 10 that arrive at once, one is in service at once, 3 wait, 6 leave
    m = two({"service_time": 1.0, "holds": 3}, a={"interarrival": 0, "count": 10, "kind": "a"},
            b={"interarrival": 0, "start": 100, "count": 1, "kind": "b"})
    r = m.run(duration=50, seed=1)
    assert r.components["s"]["left"] == 6 and r.components["k"]["completed"] == 4
    with pytest.raises(ModelError, match="not one of groups"):
        two({"service_time": 1.0, "order": "round", "groups": ["a"]}).run(duration=5, seed=1)


def test_data_disk_shared_with_the_stores_reading_fits_one_half_day_and_is_checked_on_the_next():
    """A day of readings of a disk shared by indexing and a store's own reading: fitted on the first half-day."""
    import importlib.util
    import json
    from pathlib import Path
    path = Path(__file__).parent.parent / "examples" / "nomad_data_disk.py"
    spec = importlib.util.spec_from_file_location("nomad_data_disk", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = json.loads(mod.RECORDED.read_text())
    assert not any(word in mod.RECORDED.read_text() for word in ("/srv", ".zim", "home-server"))
    first, second = seen["halves"]
    embed, disk_s, readers = mod.fit(first)
    light, heavy = mod.rate(embed, disk_s), mod.rate(embed, disk_s, readers)
    assert light == pytest.approx(first["light"]["sections_per_s"], rel=0.05)
    assert heavy == pytest.approx(first["heavy"]["sections_per_s"], rel=0.10)
    assert light == pytest.approx(second["light"]["sections_per_s"], rel=0.10)        # held out
    assert heavy > 1.5 * second["heavy"]["sections_per_s"]                            # the miss on record: spells differ
    assert light / seen["day_sections_per_s"] == pytest.approx(1.9, abs=0.15)
    runs, half = seen["spells"]["runs"], sum(n for _, n in seen["spells"]["runs"]) // 2
    assert mod.day(embed, disk_s, 0.36, runs, half) == pytest.approx(seen["half_day_sections_per_s"][0], rel=0.05)   # one run, 15 spells
