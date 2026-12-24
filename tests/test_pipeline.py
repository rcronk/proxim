"""CMP-6, ANA-4: DAG workloads and critical path."""
import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.components.routing import FanOut
from proxim.components.pipeline import Pipeline


STEPS = [
    {"name": "checkout", "duration": 1.0},
    {"name": "build", "deps": ["checkout"], "duration": 5.0},
    {"name": "lint", "deps": ["checkout"], "duration": 2.0},
    {"name": "test", "deps": ["build"], "duration": 4.0},
    {"name": "deploy", "deps": ["test", "lint"], "duration": 1.0, "attrs": {"runner": "deployer"}},
]


def ci_model(capacity=10, count=3, steps=STEPS):
    m = Model("ci")
    m.add(Source("commits", interarrival=100.0, kind="job", count=count))
    m.add(Pipeline("pipe", steps=steps))
    m.add(FanOut("route", outputs=["runners", "deployer"], policy="by_attr", attr="runner", default="runners"))
    m.add(Server("runners", capacity=capacity))
    m.add(Server("deployer", capacity=1))
    m.add(Sink("done", keep_items=True))
    m.connect("commits", "pipe.in")
    m.connect("pipe.steps", "route")
    m.connect("route.runners", "runners")
    m.connect("route.deployer", "deployer")
    m.connect("runners", "pipe.done")
    m.connect("deployer", "pipe.done")
    m.connect("pipe.out", "done")
    return m


def test_pipeline_runs_dag_with_parallelism():
    r = ci_model().run(duration=1000, seed=1)
    jobs = r.components["done"]["items"]
    assert len(jobs) == 3
    # critical path checkout(1) -> build(5) -> test(4) -> deploy(1) = 11; lint runs in parallel
    assert all(j["completed_at"] - j["created"] == pytest.approx(11.0) for j in jobs)
    assert r.components["runners"]["in_count"] == 12
    assert r.components["deployer"]["in_count"] == 3


def test_pipeline_records_step_timings_and_critical_path():
    r = ci_model().run(duration=1000, seed=1)
    p = r.components["pipe"]
    assert p["jobs_completed"] == 3
    cp = p["critical_path"]
    assert cp["most_common"] == ["checkout", "build", "test", "deploy"]
    assert cp["steps"]["build"]["on_path_fraction"] == 1.0
    assert cp["steps"]["lint"]["on_path_fraction"] == 0.0
    assert cp["steps"]["build"]["mean_duration"] == pytest.approx(5.0)
    assert p["steps"]["lint"]["duration"]["mean"] == pytest.approx(2.0)
    assert p["steps"]["lint"]["wait"]["mean"] == pytest.approx(0.0)


def test_pipeline_contention_shows_queue_wait_in_steps():
    r = ci_model(capacity=1, count=1).run(duration=1000, seed=1)
    # with one runner, lint and build serialize: 1 + 5 + 2 + 4 + 1 = 13
    j = r.components["done"]["items"][0]
    assert j["completed_at"] - j["created"] == pytest.approx(13.0)
    assert r.components["pipe"]["steps"]["lint"]["wait"]["mean"] + r.components["pipe"]["steps"]["build"]["wait"]["mean"] > 0


def test_pipeline_step_durations_can_be_distributions_and_item_attrs():
    steps = [{"name": "a", "duration": {"dist": "uniform", "low": 1, "high": 2}},
             {"name": "b", "deps": ["a"], "duration": {"expr": "item.attrs['loc'] * 0.001"}}]
    m = Model("ci2")
    m.add(Source("commits", interarrival=100.0, kind="job", count=5, attrs={"loc": 2000}))
    m.add(Pipeline("pipe", steps=steps))
    m.add(Server("runners", capacity=10))
    m.add(Sink("done", keep_items=True))
    m.connect("commits", "pipe.in"); m.connect("pipe.steps", "runners"); m.connect("runners", "pipe.done"); m.connect("pipe.out", "done")
    r = m.run(duration=1000, seed=1)
    for j in r.components["done"]["items"]:
        assert 3.0 <= j["completed_at"] - j["created"] <= 4.0


def test_pipeline_rejects_cyclic_or_unknown_deps():
    from proxim.model import ModelError
    with pytest.raises(ModelError):
        Pipeline("p", steps=[{"name": "a", "deps": ["b"]}, {"name": "b", "deps": ["a"]}])
    with pytest.raises(ModelError):
        Pipeline("p", steps=[{"name": "a", "deps": ["zzz"]}])


def test_pipeline_yaml_roundtrip():
    m = ci_model()
    m2 = Model.from_yaml(m.to_yaml())
    r = m2.run(duration=1000, seed=1)
    assert r.components["pipe"]["jobs_completed"] == 3


def test_step_items_name_their_pipeline_so_shared_pools_can_route_back():
    from proxim.components.basic import Source, Sink, Server
    from proxim.components.routing import FanOut
    m = Model("two-pipelines")
    m.add(Source("a", interarrival=10.0, kind="job", count=4))
    m.add(Source("b", interarrival=10.0, kind="job", count=4, start=1.0))
    m.add(Pipeline("p1", steps=[{"name": "s", "duration": 1.0}]))
    m.add(Pipeline("p2", steps=[{"name": "s", "duration": 2.0}]))
    m.add(Server("pool", capacity=2))
    m.add(FanOut("back", outputs=["p1", "p2"], policy="by_attr", attr="pipeline"))
    m.add(Sink("z1")); m.add(Sink("z2"))
    m.connect("a", "p1.in"); m.connect("b", "p2.in")
    m.connect("p1.steps", "pool"); m.connect("p2.steps", "pool")
    m.connect("pool", "back"); m.connect("back.p1", "p1.done"); m.connect("back.p2", "p2.done")
    m.connect("p1.out", "z1"); m.connect("p2.out", "z2")
    r = m.run(duration=100, seed=1)
    assert r.components["z1"]["completed"] == 4 and r.components["z2"]["completed"] == 4
    assert r.components["z1"]["latency"]["mean"] == pytest.approx(1.0)
    assert r.components["z2"]["latency"]["mean"] == pytest.approx(2.0)


def test_cmp6_a_job_whose_step_failed_beside_running_siblings_leaves_when_they_are_home():
    # found on a public project's workflow (2026-12-24): 46 parallel jobs, one fails, and the run never left the
    # pipeline because nothing looked again once the stragglers came back
    from proxim.model import Model
    m = Model.from_dict({"components": [
        {"name": "src", "type": "Source", "params": {"interarrival": 100, "kind": "run", "count": 200}},
        {"name": "p", "type": "Pipeline", "params": {"steps": [
            {"name": "a", "duration": 1}, {"name": "b", "duration": 10, "deps": ["a"], "failure": 0.3},
            {"name": "c", "duration": 20, "deps": ["a"]}, {"name": "d", "duration": 1, "deps": ["b", "c"]}]}},
        {"name": "pool", "type": "Server", "params": {"capacity": 10}},
        {"name": "green", "type": "Sink"}, {"name": "red", "type": "Sink"}],
        "connections": [{"from": "src", "to": "p.in"}, {"from": "p.steps", "to": "pool"}, {"from": "pool", "to": "p.done"},
                        {"from": "p.out", "to": "green"}, {"from": "p.failed", "to": "red"}]})
    r = m.run(duration=30_000, seed=1)       # steps go out and come back, so the model is a loop and needs an end
    green, red = r.components["green"]["in_count"], r.components["red"]["in_count"]
    assert green + red == 200 and 40 < red < 80
    # a failed run leaves when its last sibling is home: b fails at 11 s, c comes home at 21 s
    assert r.components["red"]["latency"]["max"] == 21
    assert r.wip["run"]["current"] == 0


def _when_model(source, steps):
    from proxim.model import Model
    return Model.from_dict({"components": [
        {"name": "src", "type": "Source", "params": {"interarrival": 100, "kind": "run", **source}},
        {"name": "p", "type": "Pipeline", "params": {"steps": steps}},
        {"name": "pool", "type": "Server", "params": {"capacity": 10}},
        {"name": "green", "type": "Sink"}],
        "connections": [{"from": "src", "to": "p.in"}, {"from": "p.steps", "to": "pool"},
                        {"from": "pool", "to": "p.done"}, {"from": "p.out", "to": "green"}]})


WHEN_STEPS = [{"name": "plan", "duration": 1},
              {"name": "build", "duration": 10, "deps": ["plan"], "when": {"change": "code"}},
              {"name": "test", "duration": 20, "deps": ["build"], "when": {"change": "code"}},
              {"name": "docs", "duration": 5, "deps": ["plan"], "when": {"change": ["code", "docs"]}},
              {"name": "gate", "duration": 1, "deps": ["test", "docs"]}]


def test_cmp6_a_step_runs_only_for_the_jobs_its_when_names():
    # a docs change runs plan 1 + docs 5 + gate 1 = 7 s; a code change plan 1 + build 10 + test 20 + gate 1 = 32 s;
    # anything else plan + gate = 2 s. A skipped step takes no time and no server.
    for change, took, path in (("docs", 7, ["plan", "docs", "gate"]), ("code", 32, ["plan", "build", "test", "gate"]),
                               ("other", 2, ["plan", "gate"])):
        r = _when_model({"count": 10, "attrs": {"change": change}}, WHEN_STEPS).run(duration=5000, seed=1)
        assert r.components["green"]["in_count"] == 10
        assert r.components["green"]["latency"]["max"] == took == r.components["green"]["latency"]["min"]
        steps = r.components["p"]["steps"]
        assert steps["build"]["skipped"] == (0 if change == "code" else 10)
        assert steps["build"]["duration"]["count"] == (10 if change == "code" else 0)
        assert "skipped" not in steps["plan"]
        assert r.components["p"]["critical_path"]["most_common"] == path
        assert r.components["pool"]["out_count"] == len(path) * 10 + (10 if change == "code" else 0)


def test_cmp6_a_mix_of_jobs_skips_in_proportion_and_a_job_with_every_step_skipped_still_leaves():
    mix = {"change": {"dist": "choice", "values": ["code", "docs"], "weights": [0.25, 0.75]}}
    r = _when_model({"count": 400, "attrs": mix}, WHEN_STEPS).run(duration=50_000, seed=3)
    assert r.components["green"]["in_count"] == 400
    assert 0.68 < r.components["p"]["steps"]["test"]["skipped"] / 400 < 0.82
    only = [{"name": "a", "duration": 5, "when": {"change": "code"}},
            {"name": "b", "duration": 5, "deps": ["a"], "when": {"change": "code"}}]
    r = _when_model({"count": 5, "attrs": {"change": "docs"}}, only).run(duration=1000, seed=1)
    assert r.components["green"]["in_count"] == 5 and r.components["green"]["latency"]["max"] == 0
    assert r.wip["run"]["current"] == 0


def test_cmp6_a_when_that_is_not_a_mapping_is_refused():
    import pytest
    from proxim.errors import ModelError
    with pytest.raises(ModelError, match="when must be a mapping"):
        _when_model({}, [{"name": "a", "duration": 1, "when": "code"}])


def test_round_a_misspelt_step_key_is_refused_and_an_unmeetable_when_is_warned_about():
    import pytest
    from proxim.errors import ModelError
    with pytest.raises(ModelError, match="unknown key 'wen'; did you mean 'when'"):
        _when_model({}, [{"name": "a", "duration": 1, "wen": {"change": "code"}}])
    msgs = lambda m: [p.message for p in m.validate() if p.severity == "warning"]
    m = _when_model({"attrs": {"change": "code"}}, [{"name": "a", "duration": 1, "when": {"chnge": "code"}}])
    assert any("no component sets an attribute 'chnge'" in t for t in msgs(m))
    m = _when_model({"attrs": {"change": {"dist": "choice", "values": ["code", "docs"]}}},
                    [{"name": "a", "duration": 1, "when": {"change": "cod"}}])
    assert any("change is only ever code, docs" in t for t in msgs(m))
    assert not msgs(_when_model({"attrs": {"change": "code"}}, WHEN_STEPS))


def test_round_a_pipeline_fed_a_fixed_number_of_jobs_runs_to_its_end_unasked():
    r = _when_model({"count": 6, "attrs": {"change": "code"}}, WHEN_STEPS).run()
    assert r.components["green"]["in_count"] == 6 and r.end_time == 632      # the last arrives at 600 s and takes 32


def test_round_paths_as_common_as_the_most_common_are_mentioned():
    from proxim import analysis
    mix = {"change": {"dist": "choice", "values": ["code", "docs"]}}
    r = _when_model({"count": 2, "attrs": mix}, WHEN_STEPS).run(seed=1)
    paths = r.components["p"]["critical_path"]["paths"]
    assert ("other path as common" in analysis.report(r)) == (len(paths) == 2 and paths[0]["count"] == paths[1]["count"])


def test_cmp6_a_job_can_go_on_after_a_step_fails_as_a_ci_run_does():
    # a -> (b fails always, c 20 s) ; d needs b ; e needs c. With on_failure: continue, c and e still run and d
    # does not: the job leaves by `failed` at 1 + 20 + 5 = 26 s. With stop it leaves when c is home, at 21 s.
    from proxim.model import Model
    steps = [{"name": "a", "duration": 1}, {"name": "b", "duration": 10, "deps": ["a"], "failure": 1.0},
             {"name": "c", "duration": 20, "deps": ["a"]}, {"name": "d", "duration": 7, "deps": ["b"]},
             {"name": "e", "duration": 5, "deps": ["c"]}, {"name": "f", "duration": 3, "deps": ["d", "e"]}]
    def run(mode):
        m = Model.from_dict({"components": [
            {"name": "src", "type": "Source", "params": {"count": 3, "interarrival": 100, "kind": "run"}},
            {"name": "p", "type": "Pipeline", "params": {"steps": steps, "on_failure": mode}},
            {"name": "pool", "type": "Server", "params": {"capacity": 10}},
            {"name": "green", "type": "Sink"}, {"name": "red", "type": "Sink"}],
            "connections": [{"from": "src", "to": "p.in"}, {"from": "p.steps", "to": "pool"}, {"from": "pool", "to": "p.done"},
                            {"from": "p.out", "to": "green"}, {"from": "p.failed", "to": "red"}]})
        return m.run()
    go, stop = run("continue"), run("stop")
    assert go.components["red"]["in_count"] == 3 == stop.components["red"]["in_count"]
    assert go.components["red"]["latency"]["max"] == 26 and stop.components["red"]["latency"]["max"] == 21
    st = go.components["p"]["steps"]
    assert st["e"]["duration"]["count"] == 3 and st["d"]["duration"]["count"] == 0 and st["d"]["not_run"] == 3
    assert st["f"]["not_run"] == 3                                   # it needed d, which needed b
    assert stop.components["p"]["steps"]["e"]["duration"]["count"] == 0
    assert go.wip["run"]["current"] == 0 and go.components["pool"]["out_count"] == 3 * 4
