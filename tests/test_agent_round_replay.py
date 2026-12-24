"""Changes from the cold-drive agent round on replay, progress and --max-wall (2026-12-23)."""
import json

import pytest
import yaml

from proxim import analysis
from proxim.cli import main
from proxim.errors import ModelError
from proxim.importers import MeasurementRun, import_csv
from proxim.model import Model
from proxim.validation import compare_to_measurements


def batch(replay, capacity=1, **src):
    return Model.from_dict({"name": "batch", "components": [
        {"name": "tasks", "type": "Source", "params": {"replay": replay, **src}},
        {"name": "w", "type": "Server", "params": {"capacity": capacity}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "tasks", "to": "w"}, {"from": "w", "to": "done"}]})


HAND = [{"at": 0, "work": 10}, {"at": 1, "work": 5}, {"at": 2, "work": 1}, {"at": "2 min", "work": "500 ms", "kind": "late"}]


def test_wip_mean_of_a_kind_that_turns_up_late_covers_the_whole_run():
    r = batch(HAND).run()
    assert r.wip["late"]["mean"] == pytest.approx(0.5 / 120.5)          # was 1: averaged from its first arrival
    assert r.wip["item"]["mean"] == pytest.approx(38 / 120.5)


def test_a_fixed_batch_runs_to_its_end_unasked_and_names_its_finishing_time(tmp_path, capsys):
    r = batch(HAND).run()
    assert r.stop_reason == "exhausted" and r.end_time == pytest.approx(120.5) and r.last_completion == pytest.approx(120.5)
    assert r.metrics_flat()["last_completion"] == pytest.approx(120.5)
    assert analysis.metric_dimension("last_completion") == "time" and analysis.metric_dimension("end_time") == "time"
    assert "last completion" in analysis.report(r) and "2.008 min" in analysis.report(r)
    assert json.loads(analysis.report(r, fmt="json"))["last_completion"] == pytest.approx(120.5)
    # a model that never runs out still needs an end, and is told so in the command line's words
    flow = Model.from_dict({"name": "flow", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 1.0}}, {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "z"}]})
    with pytest.raises(ModelError, match="--duration.*--items.*--max-wall"):
        flow.run()
    loop = Model.from_dict({"name": "loop", "components": [
        {"name": "a", "type": "Source", "params": {"count": 2}},
        {"name": "again", "type": "Merge", "params": {"inputs": ["new", "back"]}},
        {"name": "s", "type": "Server", "params": {"service_time": 1.0}}],
        "connections": [{"from": "a", "to": "again.new"}, {"from": "again", "to": "s"}, {"from": "s", "to": "again.back"}]})
    assert not loop.is_finite() and batch(HAND).is_finite()
    # from the command line
    p = tmp_path / "b.yaml"
    p.write_text(yaml.safe_dump(batch(HAND).to_dict()))
    assert main(["run", str(p)]) == 0
    assert "| exhausted |" in capsys.readouterr().out
    assert main(["metrics", str(p), "--filter", "last_completion"]) == 0
    assert "2.008 min" in capsys.readouterr().out
    # with a duration past the end of the work, the report says the numbers are averaged over idle time
    long = batch(HAND).run(duration=3600)
    notes = {w["kind"]: w for w in analysis.warnings(long)}
    assert "ran_out_of_work" in notes and "2.008 min" in notes["ran_out_of_work"]["message"]
    # and one that ends before the list does says what never arrived
    short = batch(HAND).run(duration=50)
    assert "1 of its 4 replay items had not arrived" in {w["kind"]: w for w in analysis.warnings(short)}["replay_cut_short"]["message"]
    assert "only 3 items of kind" in " ".join(w["message"] for w in analysis.warnings(short))
    assert not [w for w in analysis.warnings(r) if w["kind"] == "few_samples"]      # exact for the list it was given


def test_a_batch_that_keeps_its_workers_busy_is_not_an_error():
    r = batch([{"work": 1.0}] * 40).run()
    st = [s for s in analysis.stability(r) if s["component"] == "w"]
    assert st and st[0]["severity"] == "info" and "batch" in st[0]["message"]


def test_a_run_cut_short_says_so_everywhere(tmp_path, capsys):
    p = tmp_path / "m.yaml"
    p.write_text("""
name: m
components:
  - {name: a, type: Source, params: {interarrival: 1.0}}
  - {name: s, type: Server, params: {service_time: 0.5}}
  - {name: z, type: Sink}
connections: [{from: a, to: s}, {from: s, to: z}]
""")
    out = tmp_path / "m.svg"
    assert main(["diagram", str(p), "--duration", "1000 d", "--max-wall", "0.2", "--out", str(out)]) == 0
    err = capsys.readouterr().err
    assert "of 1000 d (stopped by --max-wall)" in err and "duration 1000 d" not in err
    assert "run stopped early at t = " in out.read_text()
    assert main(["run", str(p), "--duration", "1000 d", "--max-wall", "0.2"]) == 0
    assert "stopped by the limit on real time at t = " in capsys.readouterr().out
    assert main(["diagram", str(p), "--max-wall", "5", "--out", str(out)]) == 0
    assert "nothing is run without --duration" in capsys.readouterr().err
    assert main(["run", str(p), "--duration", "10", "--log", str(tmp_path / "x.log")]) == 0
    assert "is empty" in capsys.readouterr().err and "--log-level trace" not in capsys.readouterr().err


def test_compare_on_a_model_with_nothing_random_and_on_equal_values():
    run = MeasurementRun(source="csv")
    for d in (10.0, 5.0, 1.0, 0.5):
        run.add("w", duration=d)
    r = batch(HAND).run()
    assert r.random_streams == 0
    c = compare_to_measurements(r, run, {"components.w.service.mean": ("w", "duration", "mean")})
    assert "nothing in the model is drawn at random" in c["warnings"][0] and "seeds" not in c["warnings"][0]
    # two equal small values are 0% apart, not "negligible"
    run2 = MeasurementRun(source="csv")
    for _ in range(40):
        run2.add("w", duration=1.0, wait=0.008)
    from proxim.results import Results
    d = r.to_dict()
    d["components"]["w"]["wait"] = dict(d["components"]["w"]["wait"], p50=0.008)
    c = compare_to_measurements(Results.from_dict(d), run2, {"components.w.wait.p50": ("w", "wait", "p50")})
    assert "negligible" not in c["metrics"]["components.w.wait.p50"] and c["metrics"]["components.w.wait.p50"]["relative_error"] == 0


def test_replay_slips_of_the_pen_are_caught():
    for bad, word in (([{"work": 3, "At": 100}], "did you mean 'at'"), ([{"wrok": 3}], "did you mean 'work'"),
                      ([{"work": 1, "prioirty": 2}], "did you mean 'priority'"), ({"work": 3}, "csv: or run:"),
                      ([{"work": 1, "priority": "high"}], "is not a number")):
        with pytest.raises(ModelError, match=word):
            batch(bad)
    assert batch([{"work": 1, "attrs": {"worker": "a"}, "file": "x"}]).run().items["item"]["completed"] == 1


def test_csv_import_names_columns_joins_them_and_filters_rows(tmp_path, capsys):
    p = tmp_path / "t.csv"
    p.write_text("run,file,test,secs\n1,fa,t1,1.0\n1,fa,t2,3.0\n2,fa,t1,1.2\n2,fa,t2,3.2\n")
    run = import_csv(p, component_col="file,test", duration_col="secs", where={"run": "1"})
    assert run.components() == ["fa::t1", "fa::t2"] and len(run.records) == 2 and "ignored_columns" not in run.metadata
    with pytest.raises(Exception, match="no column 'nope'"):
        import_csv(p, component_col="nope", duration_col="secs")
    assert main(["import", "csv", str(p), "--column", "duration=secs", "--column", "component=file", "--format", "json"]) == 0
    io = capsys.readouterr()
    assert json.loads(io.out)["components"] == ["fa"] and "columns not used: run, test" in io.err
    assert main(["import", "csv", str(p), "--column", "duration=secs", "--column", "component=file,test",
                 "--where", "run=2", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["records"] == 2
    assert main(["import", "csv", str(p), "--column", "secs"]) == 2 and "ROLE=COLUMN" in capsys.readouterr().err
    assert main(["import", "fio", str(p), "--where", "run=1"]) == 2


def test_mcp_session_replays_a_measured_batch(tmp_path):
    """The same path through the Session tools: csv columns, the replay list, a run with no duration."""
    from proxim.mcp_server import Session, ToolError
    p = tmp_path / "t.csv"
    p.write_text("run,file,test,secs\n1,fa,t1,1.0\n1,fa,t2,3.0\n2,fa,t1,1.2\n2,fa,t2,3.2\n")
    s = Session()
    got = s.import_measurements("csv", str(p), {"columns": {"component": ["file", "test"], "duration": "secs"}})
    assert got["components"] == ["fa::t1", "fa::t2"] and got["metadata"]["ignored_columns"] == ["run"]
    assert s.import_measurements("csv", str(p), {"columns": {"duration": "secs", "component": "file"},
                                                 "where": {"run": "1"}})["records"] == 2
    for bad in ({"colums": {}}, {"columns": {"durations": "secs"}}, {"columns": {"duration": "nope"}}):
        with pytest.raises(ToolError):
            s.import_measurements("csv", str(p), bad)
    rep = s.replay_items(got["measurement_id"], by="component")
    assert rep["count"] == 2 and rep["total_work"] == pytest.approx(4.2) and rep["replay"][0]["name"] == "fa::t1"
    with pytest.raises(ToolError, match="by must be"):
        s.replay_items(got["measurement_id"], by="file")
    mid = s.import_model(yaml.safe_dump(batch(rep["replay"], capacity=2).to_dict()))["model_id"]
    out = s.run(mid)
    assert out["summary"]["stop_reason"] == "exhausted" and out["summary"]["last_completion"] == pytest.approx(3.1)
    flow = Model.from_dict({"name": "flow", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 1.0}}, {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "z"}]})
    with pytest.raises(ToolError, match="runs to its end unasked"):
        s.run(s.import_model(yaml.safe_dump(flow.to_dict()))["model_id"])


def test_a_model_file_can_take_its_replay_list_from_a_measurement_file(tmp_path, capsys):
    """Cold drive: the list printed by `measurements --replay` had to be pasted into the model by hand."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "t.csv").write_text("run,file,test,secs\n1,fa,t1,1.0\n1,fa,t2,3.0\n2,fa,t1,1.2\n2,fa,t2,3.2\n")
    text = """
name: suite
components:
  - name: tests
    type: Source
    params:
      replay: {csv: data/t.csv, columns: {component: [file, test], duration: secs}, by: component}
  - {name: workers, type: Server, params: {capacity: 1}}
  - {name: done, type: Sink}
connections: [{from: tests, to: workers}, {from: workers, to: done}]
"""
    p = tmp_path / "suite.yaml"
    p.write_text(text)
    m = Model.load(str(p))
    assert m.run().last_completion == pytest.approx(4.2)
    assert [x["name"] for x in m.to_dict()["components"][0]["params"]["replay"]] == ["fa::t1", "fa::t2"]   # self-contained
    assert main(["run", str(p), "--override", "workers.capacity=2", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["last_completion"] == pytest.approx(3.1)
    # a saved measurement run works too, with a filter on the rows
    run = import_csv(tmp_path / "data" / "t.csv", component_col="file,test", duration_col="secs", where={"run": "2"})
    run.save(tmp_path / "data" / "run.json")
    p.write_text(text.replace("{csv: data/t.csv, columns: {component: [file, test], duration: secs}, by: component}",
                              "{run: data/run.json}"))
    assert Model.load(str(p)).run().last_completion == pytest.approx(4.4)
    for bad, word in (("{run: data/nope.json}", "nope.json"), ("{file: data/t.csv}", "csv: or run:"),
                      ("{csv: data/t.csv, columns: {duration: secs}, by: file}", "by must be")):
        p.write_text(text.replace("{csv: data/t.csv, columns: {component: [file, test], duration: secs}, by: component}", bad))
        with pytest.raises(ModelError, match=word):
            Model.load(str(p))


def test_priority_chooses_among_everything_that_arrived_at_the_same_instant():
    """Second cold drive (a print shop's batch): with a priority queue, the job listed first was taken by the idle
    printer before the rush jobs beside it had landed, so "rush first" depended on the order of the list."""
    jobs = [{"work": 45, "kind": "normal", "priority": 1}, {"work": 30, "kind": "normal", "priority": 1},
            {"work": 5, "kind": "rush", "priority": 0}, {"work": 2, "kind": "rush", "priority": 0},
            {"work": 10, "kind": "rush", "priority": 0}, {"work": 7, "kind": "rush", "priority": 0}]

    def shop(printers, discipline="priority"):
        return Model.from_dict({"name": "shop", "components": [
            {"name": "jobs", "type": "Source", "params": {"replay": jobs}},
            {"name": "printers", "type": "Server", "params": {"capacity": printers}},
            {"name": "out", "type": "Sink"}],
            "connections": [{"from": "jobs", "to": "printers", "queue": {"discipline": discipline}},
                            {"from": "printers", "to": "out"}]})

    r = shop(1).run()
    assert r.items["rush"]["latency"]["mean"] == pytest.approx((5 + 7 + 17 + 24) / 4)      # was 45 more
    assert r.last_completion == pytest.approx(99)
    r = shop(2).run()
    assert sorted([r.items["rush"]["latency"]["min"], r.items["rush"]["latency"]["max"]]) == [pytest.approx(2), pytest.approx(12)]
    assert r.items["rush"]["latency"]["mean"] == pytest.approx((5 + 2 + 12 + 12) / 4)
    assert r.components["printers"]["wait"]["count"] == 6
    # first come, first served is as it was
    assert shop(1, "fifo").run().items["rush"]["latency"]["mean"] == pytest.approx((80 + 82 + 92 + 99) / 4)
    # a later arrival to an idle printer is served at once
    late = Model.from_dict({"name": "late", "components": [
        {"name": "jobs", "type": "Source", "params": {"replay": [{"work": 1}, {"at": 10, "work": 1}]}},
        {"name": "p", "type": "Server"}, {"name": "out", "type": "Sink"}],
        "connections": [{"from": "jobs", "to": "p", "queue": {"discipline": "priority"}}, {"from": "p", "to": "out"}]})
    assert late.run().last_completion == pytest.approx(11)


def test_second_round_a_batch_runs_unasked_everywhere(tmp_path, capsys):
    """Second cold drive: experiment, sensitivity, optimize and an animation refused a fixed batch without a
    duration ("RunConfig needs ..."), a csv's own kinds were dropped, and the diagram said interarrival: 0 s."""
    from proxim.diagram import render_svg
    from proxim.importers import replay_items
    from proxim.mcp_server import Session, ToolError
    csv_path = tmp_path / "jobs.csv"
    csv_path.write_text("job,minutes,kind\nj1,45 min,normal\nj2,5 min,rush\nj3,2 min,rush\nj4,30 min,normal\n")
    run = import_csv(csv_path, component_col="job", duration_col="minutes")
    assert run.metadata["columns"]["kind"] == "kind"
    items = replay_items(run)
    assert [i.get("kind") for i in items] == ["normal", "rush", "rush", "normal"]
    assert replay_items(run, by="component")[1]["kind"] == "rush"
    p = tmp_path / "shop.yaml"
    p.write_text("""
name: shop
components:
  - {name: jobs, type: Source, params: {replay: {csv: jobs.csv, columns: {component: job, duration: minutes}}}}
  - {name: printers, type: Server, params: {capacity: 1}}
  - {name: out, type: Sink}
connections: [{from: jobs, to: printers}, {from: printers, to: out}]
""")
    m = Model.load(str(p))
    r = m.run()
    assert set(r.items) == {"normal", "rush"} and not [w for w in analysis.warnings(r) if w["kind"] == "few_samples"]
    svg = render_svg(m)
    assert "replay: 4 items, 1.367 h of work" in svg and "interarrival" not in svg
    assert main(["experiment", str(p), "--sweep", "printers.capacity=1,2", "--metric", "last_completion", "--replications", "2",
                 "--format", "json", "--no-parallel"]) == 0
    io = capsys.readouterr()
    table = json.loads(io.out)["table"]["last_completion"]
    assert [round(row["mean"]) for row in table] == [4920, 2700] and "RuntimeWarning" not in io.err
    assert main(["sensitivity", str(p), "--objective", "last_completion", "--replications", "2", "--no-parallel"]) == 0
    assert "RuntimeWarning" not in capsys.readouterr().err
    assert main(["optimize", str(p), "--objective", "last_completion", "--space", "{printers.capacity: {type: int, low: 1, high: 3}}",
                 "--method", "grid", "--replications", "1", "--no-parallel"]) == 0
    capsys.readouterr()
    assert main(["diagram", str(p), "--animate", "--out", str(tmp_path / "shop.html")]) == 0
    assert (tmp_path / "shop.html").stat().st_size > 5000
    # a model with a Source that never runs out is told which one
    q = tmp_path / "mixed.yaml"
    q.write_text(p.read_text().replace("  - {name: out, type: Sink}", "  - {name: walkins, type: Source, params: {interarrival: 60}}\n"
                 "  - {name: out, type: Sink}").replace("connections: [", "connections: [{from: walkins, to: printers}, "))
    assert main(["experiment", str(q), "--sweep", "printers.capacity=1,2"]) == 2
    assert "walkins has neither" in capsys.readouterr().err
    # the Session tools
    s = Session()
    mid = s.import_model_file(str(p))["model_id"]
    assert s.sweep(mid, "printers.capacity", [1, 2], metric="last_completion", replications=1)
    with pytest.raises(ToolError, match="run it first"):
        s.validate_against_measurements(mid, "nope")


def test_wait_per_kind_is_a_metric_and_the_report_has_the_longest_latency():
    """Second cold drive: how long rush jobs waited was only a mean in the latency breakdown, with no metric path."""
    jobs = [{"work": 5, "kind": "rush", "priority": 0}, {"work": 45, "kind": "normal", "priority": 1},
            {"work": 2, "kind": "rush", "priority": 0}, {"work": 10, "kind": "rush", "priority": 0}]
    m = Model.from_dict({"name": "shop", "components": [
        {"name": "jobs", "type": "Source", "params": {"replay": jobs}},
        {"name": "printers", "type": "Server"}, {"name": "out", "type": "Sink"}],
        "connections": [{"from": "jobs", "to": "printers", "queue": {"discipline": "priority"}},
                        {"from": "printers", "to": "out"}]})
    r = m.run()
    assert r.items["rush"]["wait"]["mean"] == pytest.approx((0 + 5 + 7) / 3) and r.items["rush"]["wait"]["max"] == pytest.approx(7)
    assert r.items["normal"]["wait"]["mean"] == pytest.approx(17)
    assert r.metric("items.rush.wait.mean") == pytest.approx(4.0) and "items.rush.wait.mean" in r.metrics_flat()
    assert analysis.metric_dimension("items.rush.wait.mean") == "time"
    rep = analysis.report(r)
    assert "| max | wait mean |" in rep and "| 17 s | 4 s |" in rep


def test_compare_can_set_a_replay_models_server_against_every_record():
    """Second cold drive: a replayed batch has one Server and the run a component per job, so nothing matched."""
    run = MeasurementRun(source="csv")
    for i, d in enumerate((45.0, 5.0, 2.0, 10.0)):
        run.add(f"j{i}", duration=d)
    from proxim.importers import replay_items
    r = batch(replay_items(run)).run()
    c = compare_to_measurements(r, run, {"components.w.service.mean": ("*", "duration", "mean"),
                                         "components.w.service.max": ("*", "duration", "max")})
    assert c["metrics"]["components.w.service.mean"]["measured"] == pytest.approx(15.5)
    assert c["metrics"]["components.w.service.mean"]["n_measured"] == 4 and c["score"] == pytest.approx(0.0)
    assert c["unmatched_measured"] == []
    with pytest.raises(ValueError, match=r"component \* is every record"):
        compare_to_measurements(r, run, strict=True)


def test_reports_of_a_batch_read_as_a_batch(tmp_path, capsys):
    jobs = [{"work": 600.0}] * 6
    p = tmp_path / "b.yaml"
    p.write_text(yaml.safe_dump(batch(jobs).to_dict()))
    assert main(["run", str(p)]) == 0
    assert "busy throughout (a batch)" in capsys.readouterr().out
    assert main(["experiment", str(p), "--sweep", "w.capacity=1,2", "--metric", "last_completion", "--replications", "3",
                 "--no-parallel"]) == 0
    out = capsys.readouterr().out
    assert "| - | exact |" in out and "one replication says it all" in out
    assert main(["optimize", str(p), "--objective", "last_completion", "--space", "{w.capacity: {type: int, low: 1, high: 2}}",
                 "--method", "grid", "--replications", "1", "--no-parallel"]) == 0
    assert "| 30 min |" in capsys.readouterr().out
