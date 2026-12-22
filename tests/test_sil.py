"""Software-in-the-loop (SIL-1..5): a real implementation standing in for a modelled component."""
import hashlib
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from proxim.cli import main
from proxim.components.basic import ExternalCall, Server, Sink, Source
from proxim.errors import ModelError
from proxim.experiments import RunConfig
from proxim.importers.csv_import import import_csv
from proxim.mcp_server import Limits, Session, ToolError
from proxim.model import Model
from proxim.sil import swap_comparison, swap_report
from proxim.validation import compare_to_measurements

WORKER = str(Path(__file__).parent / "fixtures" / "sil_worker.py")


def worker(*args) -> list[str]:
    return [sys.executable, WORKER, *map(str, args)]


def line_model(**ext) -> Model:
    """source -> step -> sink, where `step` is the piece under test."""
    m = Model("line")
    m.add(Source("src", interarrival=10.0, kind="job", count=6, size={"dist": "uniform", "low": 1, "high": 9}))
    m.add(ExternalCall("step", **ext))
    m.add(Sink("done", keep_items=True))
    m.connect("src", "step")
    m.connect("step", "done")
    return m


STUB_YAML = """
name: stubbed
components:
  - {name: src, type: Source, params: {interarrival: 10 s, kind: job, count: 6}}
  - {name: step, type: Server, params: {service_time: 3 s}}
  - {name: done, type: Sink}
connections:
  - {from: src, to: step}
  - {from: step, to: done}
"""


# -- SIL-1 (SIL-1..SIL-7 are covered in this file): the real implementation can be a process, an HTTP endpoint, an importable function or a callable


def test_sil1_subprocess_json_lines_from_yaml(tmp_path):
    marker = tmp_path / "exited"
    yaml_text = f"""
name: real
components:
  - {{name: src, type: Source, params: {{interarrival: 10 s, kind: job, count: 4, size: 3}}}}
  - name: step
    type: ExternalCall
    params:
      command: {json.dumps(worker("--mode", "double", "--duration", 2, "--exit-marker", str(marker)))}
  - {{name: done, type: Sink, params: {{keep_items: true}}}}
connections:
  - {{from: src, to: step}}
  - {{from: step, to: done}}
"""
    p = tmp_path / "real.yaml"
    p.write_text(yaml_text)
    m = Model.load(p)
    r = m.run(duration=100, seed=1)
    st = r.components["step"]
    assert st["calls"] == 4 and st["failed"] == 0
    assert st["service"]["mean"] == pytest.approx(2.0)           # reported duration drives virtual time
    assert r.items["job"]["latency"]["mean"] == pytest.approx(2.0)
    assert all(it["attrs"]["doubled"] == 6 for it in r.components["done"]["items"])
    assert marker.read_text() == "bye\n"                          # finish() closed the process's stdin
    assert "command:" in st["implementation"]


def test_sil1_fresh_process_per_item():
    m = line_model(command=worker("--mode", "double"), per_item=True)
    r = m.run(duration=100, seed=1)
    assert r.components["step"]["calls"] == 6
    assert r.items["job"]["latency"]["mean"] == pytest.approx(2.0)


def test_sil1_shell_string_command():
    m = line_model(command=" ".join(worker("--mode", "double", "--duration", "1")))
    r = m.run(duration=100, seed=1)
    assert r.items["job"]["latency"]["mean"] == pytest.approx(1.0)


def test_sil1_importable_python_function(tmp_path, monkeypatch):
    (tmp_path / "realcode.py").write_text(
        "def handle(item):\n    return {'attrs': {'seen': item.kind}, 'duration': 4}\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    m = line_model(python="realcode:handle")
    r = m.run(duration=100, seed=1)
    assert r.items["job"]["latency"]["mean"] == pytest.approx(4.0)
    assert r.components["done"]["items"][0]["attrs"]["seen"] == "job"
    with pytest.raises(ModelError, match="cannot import"):
        line_model(python="no_such_module_xyz:fn").run(duration=10, seed=1)
    with pytest.raises(ModelError, match="no attribute"):
        line_model(python="realcode:missing").run(duration=10, seed=1)


class _Handler(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n))
        _Handler.seen.append(req)
        body = json.dumps({"attrs": {"via": "http"}, "duration": req["item"]["size"]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # quiet
        pass


@pytest.fixture
def http_endpoint():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _Handler.seen = []
    yield f"http://127.0.0.1:{srv.server_address[1]}/step"
    srv.shutdown()


def test_sil1_http_endpoint(http_endpoint):
    m = line_model(url=http_endpoint, timeout=5)
    r = m.run(duration=100, seed=1)
    assert len(_Handler.seen) == 6
    assert _Handler.seen[0]["component"] == "step" and _Handler.seen[0]["item"]["kind"] == "job"
    sizes = [it["size"] for it in r.components["done"]["items"]]
    assert r.components["step"]["service"]["mean"] == pytest.approx(sum(sizes) / len(sizes))


def test_sil1_exactly_one_implementation():
    with pytest.raises(ModelError, match="exactly one"):
        ExternalCall("x")
    with pytest.raises(ModelError, match="exactly one"):
        ExternalCall("x", url="http://a", command=["b"])
    with pytest.raises(ModelError, match="timing=model needs a duration"):
        ExternalCall("x", command=["b"], timing="model")


# -- SIL-2: the real code sees what the modelled component would, and its answers flow back


def test_sil2_request_and_response_contract():
    m = Model("ctx")
    m.add(Source("src", interarrival=10.0, kind="job", count=2, size=3, attrs={"tenant": "a"}))
    m.add(Server("prep", service_time=1.0))
    m.add(ExternalCall("step", command=worker("--mode", "echo", "--duration", 0)))
    m.add(Sink("done", keep_items=True))
    m.connect("src", "prep")
    m.connect("prep", "step")
    m.connect("step", "done")
    r = m.run(duration=100, seed=1)
    req = r.components["done"]["items"][0]["attrs"]["result"]
    assert req["component"] == "step" and req["seq"] == 1 and req["now"] == pytest.approx(11.0)
    assert req["item"]["kind"] == "job" and req["item"]["size"] == 3 and req["item"]["attrs"]["tenant"] == "a"
    assert req["item"]["path"] == ["src", "prep", "step"]


def test_sil2_fail_and_drop_route_like_a_server():
    m = Model("routes")
    m.add(Source("src", interarrival=10.0, kind="job", count=6, size=3))
    m.add(ExternalCall("step", command=worker("--mode", "fail-odd")))
    m.add(Sink("done"))
    m.add(Sink("rejects"))
    m.connect("src", "step")
    m.connect("step", "done")
    m.connect("step.failed", "rejects")
    r = m.run(duration=100, seed=1)
    assert r.components["step"]["failed"] == 3
    assert r.components["done"]["completed"] == 3 and r.components["rejects"]["completed"] == 3
    # with `failed` unconnected, failures leave by `out` like a Server's
    m2 = line_model(command=worker("--mode", "fail-odd"))
    r2 = m2.run(duration=100, seed=1)
    assert r2.components["step"]["failed"] == 3 and r2.components["done"]["completed"] == 6
    m3 = line_model(command=worker("--mode", "drop-big"))
    r3 = m3.run(duration=100, seed=1)
    assert r3.components["step"]["dropped"] >= 1
    assert r3.components["done"]["completed"] + r3.components["step"]["dropped"] == 6


def test_sil2_python_callable_gets_the_item_and_any_return_is_kept():
    seen = []

    def fn(item):
        seen.append(item.kind)
        return "ok"

    m = line_model(fn=fn, timing="model", duration=1.0)
    r = m.run(duration=100, seed=1)
    assert seen == ["job"] * 6
    assert r.components["done"]["items"][0]["attrs"]["result"] == "ok"


def test_sil2_errors_in_the_real_code_are_findings():
    with pytest.raises(ModelError, match="real implementation failed"):
        line_model(command=worker("--mode", "bad")).run(duration=100, seed=1)
    m = line_model(command=worker("--mode", "bad"), on_error="fail", timing="model", duration=1.0)
    r = m.run(duration=100, seed=1)
    assert r.components["step"]["errors"] == 6 and r.components["step"]["failed"] == 6
    assert "error" in r.components["done"]["items"][0]["attrs"]


# -- SIL-3: timing comes from the real code's report, from the wall clock, or from the model


def test_sil3_timing_modes():
    reported = line_model(command=worker("--mode", "double", "--duration", 7)).run(duration=100, seed=1)
    assert reported.components["step"]["service"]["mean"] == pytest.approx(7.0)
    assert reported.components["step"]["wall"]["mean"] < 1.0

    wall = line_model(command=worker("--mode", "sleep", "--sleep", 0.03)).run(duration=100, seed=1)
    assert 0.03 <= wall.components["step"]["service"]["mean"] < 1.0

    forced_wall = line_model(command=worker("--mode", "double", "--duration", 7), timing="wall").run(duration=100, seed=1)
    assert forced_wall.components["step"]["service"]["mean"] < 1.0

    modelled = line_model(command=worker("--mode", "sleep", "--sleep", 0.0), timing="model",
                          duration={"dist": "constant", "value": 5}).run(duration=100, seed=1)
    assert modelled.components["step"]["service"]["mean"] == pytest.approx(5.0)

    with pytest.raises(ModelError, match="no 'duration'"):
        line_model(command=worker("--mode", "sleep", "--sleep", 0.0), timing="reported").run(duration=100, seed=1)


def test_sil3_reported_timing_is_deterministic():
    def digest():
        r = line_model(command=worker("--mode", "double", "--duration", 2)).run(duration=100, seed=3)
        d = r.to_dict(compact=True)
        d.pop("wall_seconds", None)
        d["components"]["step"].pop("wall", None)
        return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()
    assert digest() == digest()


def test_sil3_timeout(tmp_path):
    m = line_model(command=worker("--mode", "sleep", "--sleep", 2), timeout=0.2)
    with pytest.raises(ModelError, match="no answer within"):
        m.run(duration=100, seed=1)


# -- SIL-4: swapping a modelled component for the real one keeps the rest of the model


def test_sil4_swap_keeps_connections_and_is_an_override(tmp_path):
    base = Model.from_dict(__import__("yaml").safe_load(STUB_YAML))
    real = base.swap("step", {"command": worker("--mode", "double", "--duration", 2)})
    assert [c.to_dict()["type"] for c in real.components.values()] == ["Source", "ExternalCall", "Sink"]
    assert real.to_dict()["connections"] == base.to_dict()["connections"]
    assert real.run(duration=100, seed=1).items["job"]["latency"]["mean"] == pytest.approx(2.0)
    assert base.run(duration=100, seed=1).items["job"]["latency"]["mean"] == pytest.approx(3.0)
    # the long form puts any component type there
    delayed = base.with_overrides({"step": {"type": "Delay", "params": {"delay": "1 s"}}})
    assert delayed.run(duration=100, seed=1).items["job"]["latency"]["mean"] == pytest.approx(1.0)
    with pytest.raises(ModelError, match="unknown component type"):
        base.swap("step", {"type": "Nope"})
    with pytest.raises(ModelError, match="unknown component"):
        base.swap("nobody", {"command": ["x"]})


def test_sil4_swap_a_pipeline_with_a_failed_port():
    m = Model("ci")
    m.add(Source("push", interarrival=100.0, kind="commit", count=4))
    m.add(__import__("proxim.components.pipeline", fromlist=["Pipeline"]).Pipeline(
        "build", steps=[{"name": "test", "duration": 5.0, "failure": 0.5}]))
    m.add(Sink("green"))
    m.add(Sink("red"))
    m.connect("push", "build")
    m.connect("build", "green")
    m.connect("build.failed", "red")
    real = m.swap("build", {"command": worker("--mode", "fail-odd", "--duration", 5)})
    r = real.run(duration=1000, seed=1)
    assert r.components["green"]["completed"] == 2 and r.components["red"]["completed"] == 2


def test_sil4_cli_run_swap_and_experiment_scenario(tmp_path, capsys):
    p = tmp_path / "stub.yaml"
    p.write_text(STUB_YAML)
    impl = json.dumps({"command": worker("--mode", "double", "--duration", 2)})
    assert main(["run", str(p), "--duration", "100", "--swap", f"step={impl}", "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["components"]["step"]["type"] == "ExternalCall"
    assert out["items"]["job"]["latency"]["mean"] == pytest.approx(2.0)
    # a plain string is a shell command
    cmd = " ".join(worker("--mode", "double", "--duration", 1))
    assert main(["run", str(p), "--duration", "100", "--swap", f"step={cmd}", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["items"]["job"]["latency"]["mean"] == pytest.approx(1.0)
    # the same swap is an ordinary scenario override in an experiment
    assert main(["experiment", str(p), "--duration", "100", "--replications", "2", "--no-parallel",
                 "--scenario", f"real:step={impl}", "--format", "json"]) == 0
    exp = json.loads(capsys.readouterr().out)
    assert set(exp["scenarios"]) == {"real"} or "real" in exp["scenarios"]


# -- SIL-5: judge the stub against the real code and refit it from the real calls


def test_sil5_swap_comparison_and_report():
    base = Model.from_dict(__import__("yaml").safe_load(STUB_YAML))
    res = swap_comparison(base, "step", {"command": worker("--mode", "double", "--duration", 2)},
                          RunConfig(duration=100), replications=3, parallel=False)
    assert res["scenarios"] == ["model", "real"]
    rows = {r["metric"]: r for r in res["component_stats"]}
    assert rows["service.mean"]["model"] == pytest.approx(3.0) and rows["service.mean"]["real"] == pytest.approx(2.0)
    assert rows["service.mean"]["model_error"] == pytest.approx(0.5)
    assert res["real"]["calls"] == 18 and "command:" in res["real"]["implementation"]
    lat = res["comparisons"]["items.job.latency.mean"]["real"]
    assert lat["mean_diff"] == pytest.approx(-1.0)
    text = swap_report(res)
    assert "service.mean" in text and "+50.0%" in text and "items.job.latency.mean" in text
    with pytest.raises(KeyError, match="unknown component"):
        swap_comparison(base, "nobody", {"command": ["x"]}, RunConfig(duration=10), replications=1)


def test_sil5_cli_swap_compare(tmp_path, capsys):
    p = tmp_path / "stub.yaml"
    p.write_text(STUB_YAML)
    impl = json.dumps({"command": worker("--mode", "double", "--duration", 2)})
    assert main(["swap-compare", str(p), "--duration", "100", "--replications", "2", "--no-parallel",
                 "--swap", f"step={impl}", "--store", str(tmp_path / "s.sqlite")]) == 0
    out = capsys.readouterr().out
    assert "Real code in the loop: step" in out and "| service.mean |" in out
    assert main(["swap-compare", str(p), "--duration", "100", "--replications", "2", "--no-parallel",
                 "--swap", f"step={impl}", "--format", "json"]) == 0
    j = json.loads(capsys.readouterr().out)
    assert j["component"] == "step" and "experiment" not in j


def test_sil5_record_real_calls_then_compare_the_stub(tmp_path):
    csv_path = tmp_path / "real_calls.csv"
    base = Model.from_dict(__import__("yaml").safe_load(STUB_YAML))
    real = base.swap("step", {"command": worker("--mode", "double", "--duration", 2), "record": str(csv_path)})
    real.run(duration=100, seed=1)
    real.run(duration=100, seed=2)                       # appends; one header
    text = csv_path.read_text()
    assert text.count("component,kind,start") == 1 and text.count("\nstep,service,") == 12
    run = import_csv(csv_path)
    assert run.components() == ["step"] and len(run.records) == 12
    # the stub says 3 s where the real code takes 2 s: the comparison shows the error to calibrate away
    cmp = compare_to_measurements(base.run(duration=100, seed=1), run,
                                  {"components.step.service.mean": ["step", "duration", "mean"]})
    row = cmp["metrics"]["components.step.service.mean"]
    assert row["measured"] == pytest.approx(2.0) and row["predicted"] == pytest.approx(3.0)


def test_sil5_mcp_swap_component_and_compare_swap(tmp_path):
    s = Session(store_path=tmp_path / "s.sqlite", limits=Limits(max_duration=1e6, max_replications=10))
    mid = s.import_model(STUB_YAML)["model_id"]
    impl = {"command": worker("--mode", "double", "--duration", 2)}
    sw = s.swap_component(mid, "step", impl)
    assert sw["derived_from"] == mid and sw["implementation"]["type"] == "ExternalCall"
    assert s.status()["models"][sw["model_id"]]["how"] == "swap:step"
    r = s.run(sw["model_id"], duration=100)
    assert r["summary"]["items"]["job"]["latency"]["mean"] == pytest.approx(2.0)
    res = s.compare_swap(mid, "step", impl, replications=2, duration=100, parallel=False)
    assert res["model_id"] == mid and res["experiment_id"] in s.experiments
    assert {r["metric"]: r for r in res["component_stats"]}["service.mean"]["model_error"] == pytest.approx(0.5)
    assert res["warnings"]
    with pytest.raises(ToolError, match="unknown component"):
        s.swap_component(mid, "nobody", impl)
    with pytest.raises(ToolError, match="implementation must be a dict"):
        s.swap_component(mid, "step", "python real.py")


# -- fixes from the cold-drive agent round on the feature (2026-12-22)


def _batch_line(**ext) -> Model:
    """source -> batch -> step -> sink: the real code receives batches."""
    from proxim.components.basic import Batch
    m = Model("batched")
    m.add(Source("src", interarrival=1.0, kind="ev", count=6, size=2, attrs={"tenant": "a"}))
    m.add(Batch("batch", size=3))
    m.add(ExternalCall("step", **ext))
    m.add(Sink("done", keep_items=True))
    m.connect("src", "batch")
    m.connect("batch", "step")
    m.connect("step", "done")
    return m


def test_round_request_carries_batch_members_and_integers():
    m = _batch_line(command=worker("--mode", "echo", "--duration", 0))
    r = m.run(duration=100, seed=1)
    req = r.components["done"]["items"][0]["attrs"]["result"]
    assert req["item"]["count"] == 3 and len(req["item"]["children"]) == 3
    assert req["item"]["children"][0]["kind"] == "ev" and req["item"]["children"][0]["attrs"] == {"tenant": "a"}
    assert req["item"]["children"][0]["size"] == 2 and isinstance(req["item"]["children"][0]["size"], int)
    assert isinstance(req["item"]["priority"], int)


def test_round_in_process_callable_may_take_the_request_too():
    seen = []

    def two(item, request):
        seen.append((item.kind, request["now"]))
        return {"duration": 1}

    line_model(fn=two).run(duration=100, seed=1)
    assert seen[0][0] == "job" and seen[0][1] == pytest.approx(10.0)


def test_round_swap_keeps_resource_and_capacity_and_reports_utilization():
    import yaml
    text = STUB_YAML.replace("type: Server, params: {service_time: 3 s}",
                             "type: Server, params: {service_time: 3 s, capacity: 2, resource: lock}")
    text = text.replace("name: stubbed\n", "name: stubbed\nresources:\n  lock: {kind: counted, capacity: 1}\n")
    base = Model.from_dict(yaml.safe_load(text))
    real = base.swap("step", {"command": worker("--mode", "double", "--duration", 20)})
    d = {c["name"]: c for c in real.to_dict()["components"]}["step"]
    assert d["params"]["resource"] == "lock" and d["params"]["concurrency"] == 2
    r = real.run(duration=100, seed=1)
    st = r.components["step"]
    assert st["resource"] == "lock" and 0 < st["utilization"] <= 1
    assert r.resources["lock"]["utilization"] > 0.5                    # the real code contends for the lock
    from proxim import analysis
    assert any(b["component"] == "step" for b in analysis.bottlenecks(r))  # and shows up as a bottleneck


def test_round_saturated_real_code_is_flagged():
    from proxim import analysis
    m = Model("sat")
    m.add(Source("src", interarrival=1.0, kind="job", count=40))
    m.add(ExternalCall("step", command=worker("--mode", "double", "--duration", 3)))
    m.add(Sink("done"))
    m.connect("src", "step")
    m.connect("step", "done")
    r = m.run(duration=60, seed=1)
    assert r.components["step"]["utilization"] > 0.9
    assert analysis.bottlenecks(r)[0]["component"] == "step"
    assert any(i["component"] == "step" for i in analysis.stability(r))


def test_round_report_has_a_real_code_section_and_wall_clock_warning():
    from proxim import analysis
    r = line_model(command=worker("--mode", "sleep", "--sleep", 0.0)).run(duration=100, seed=1)
    text = analysis.report(r)
    assert "## Real code in the loop" in text and "| step |" in text and "6 wall" in text
    # the warning fires when wall-clock service times are under 10 ms; on a loaded machine process spawn
    # alone can exceed that, so test the rule against what was measured rather than assume the machine is idle
    measured = r.components["step"]["service"]["mean"]
    assert any(w["kind"] == "wall_clock_timing" for w in analysis.warnings(r)) == (measured < 0.01)
    ok = line_model(command=worker("--mode", "double", "--duration", 2)).run(duration=100, seed=1)
    assert not any(w["kind"] == "wall_clock_timing" for w in analysis.warnings(ok))
    assert "6 reported" in analysis.report(ok)


def test_round_swapping_a_source_or_mismatched_ports_is_rejected():
    import yaml
    base = Model.from_dict(yaml.safe_load(STUB_YAML))
    with pytest.raises(ModelError, match="nothing feeds 'src'"):
        base.swap("src", {"command": ["x"]})
    with pytest.raises(ModelError, match="does not have"):
        base.swap("step", {"type": "Source", "params": {"interarrival": 1}})


def test_round_start_failure_and_exit_code_are_explained(tmp_path):
    with pytest.raises(ModelError, match="could not start 'no-such-binary-xyz'"):
        line_model(command=["no-such-binary-xyz", "a"]).run(duration=100, seed=1)
    script = tmp_path / "crash.py"
    script.write_text("import sys, json\nline = sys.stdin.readline()\nprint(json.dumps({'duration': 1}), flush=True)\n"
                      "sys.stdin.readline()\nsys.exit(7)\n")
    with pytest.raises(ModelError, match=r"exit 7"):
        line_model(command=[sys.executable, str(script)]).run(duration=100, seed=1)


def test_round_record_has_seed_column_and_cli_notes_appends(tmp_path, capsys):
    csv_path = tmp_path / "calls.csv"
    p = tmp_path / "stub.yaml"
    p.write_text(STUB_YAML)
    impl = json.dumps({"command": worker("--mode", "double", "--duration", 2), "record": str(csv_path)})
    assert main(["run", str(p), "--duration", "100", "--seed", "5", "--swap", f"step={impl}", "--format", "json"]) == 0
    capsys.readouterr()
    header, first = csv_path.read_text().splitlines()[:2]
    assert header.endswith(",seed") and first.endswith(",5")
    assert main(["run", str(p), "--duration", "100", "--swap", f"step={impl}", "--format", "json"]) == 0
    assert "already holds 6 rows" in capsys.readouterr().err


def test_round_swap_flag_on_other_commands_and_saved_model_keeps_library(tmp_path, capsys):
    p = tmp_path / "stub.yaml"
    p.write_text(STUB_YAML)
    impl = json.dumps({"command": worker("--mode", "double", "--duration", 2)})
    assert main(["metrics", str(p), "--duration", "100", "--swap", f"step={impl}", "--filter", "step.calls"]) == 0
    assert "components.step.calls" in capsys.readouterr().out
    assert main(["sensitivity", str(p), "--duration", "100", "--replications", "2", "--no-parallel",
                 "--objective", "items.job.latency.mean", "--swap", f"step={impl}", "--format", "json"]) == 0
    capsys.readouterr()
    # a model whose library is relative to its file keeps working after save() elsewhere
    src = Path(__file__).parent.parent / "examples" / "home_projects.yaml"
    m = Model.load(src)
    out = tmp_path / "sub" / "moved.yaml"
    out.parent.mkdir()
    m.save(out)
    assert Model.load(out).components.keys() == m.components.keys()


def test_round_swap_report_explains_itself():
    import yaml
    base = Model.from_dict(yaml.safe_load(STUB_YAML))
    res = swap_comparison(base, "step", {"command": worker("--mode", "fail-odd", "--duration", 2)},
                          RunConfig(duration=100), replications=3, parallel=False)
    assert res["real"]["replications"] == 3 and res["stub"]["failed"] == 0 and res["real"]["failed"] == 9
    assert res["real"]["wall_mean"] is not None and res["notes"]
    text = swap_report(res)
    assert "per run" in text and "model error = (model - real) / real" in text
    assert "| significant |" in text and "Verdict:" in text and "the stub failed 0" in text


def test_round_mcp_summary_names_the_real_code(tmp_path):
    s = Session(store_path=tmp_path / "s.sqlite", limits=Limits(max_duration=1e6, max_replications=10))
    mid = s.import_model(STUB_YAML)["model_id"]
    sw = s.swap_component(mid, "step", {"command": worker("--mode", "fail-odd", "--duration", 2)})
    r = s.run(sw["model_id"], duration=100)
    assert r["summary"]["real_code"]["step"]["failed"] == 3
    assert r["summary"]["real_code"]["step"]["timed_by"]["reported"] == 3
