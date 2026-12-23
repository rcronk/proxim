"""VIS-7: live view of a paced run."""
import http.client
import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from proxim.cli import main
from proxim.diagram import EventStream, ItemStates, animation_events, build_graph, layout, live_html
from proxim.errors import ProximError
from proxim.live import LiveServer, serve
from proxim.model import Model

EXAMPLES = Path(__file__).parent.parent / "examples"


@pytest.fixture
def ci():
    return Model.load(EXAMPLES / "ci_pipeline.yaml")


def _get(url: str) -> bytes:
    return urllib.request.urlopen(url, timeout=10).read()


def _stream(srv: LiveServer, until: str = "done", limit: float = 30.0) -> list[dict]:
    """Read the server-sent events until an event of kind `until` arrives."""
    host, port = srv._httpd.server_address[:2]
    c = http.client.HTTPConnection(host, port, timeout=limit)
    c.request("GET", "/events")
    resp = c.getresponse()
    assert resp.status == 200 and resp.getheader("Content-Type") == "text/event-stream"
    out = []
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < limit:
        line = resp.readline()
        if not line:
            break
        if line.startswith(b"data: "):
            ev = json.loads(line[6:])
            out.append(ev)
            if ev["k"] == until:
                break
    c.close()
    return out


# -- the engine hooks


def test_vis7_event_log_listeners_and_run_hooks(ci):
    rows, engines = [], []
    r = ci.run(duration="30 min", seed=1, log_level="trace", on_event=rows.append, on_engine=engines.append)
    assert len(engines) == 1 and engines[0].event_count == r.event_count
    assert len(rows) == len(r.event_log.rows()) > 0
    assert rows[0] is r.event_log.rows()[0]
    # listeners see rows even when the log keeps none
    rows2 = []
    ci.run(duration="30 min", seed=1, log_level="trace", log_max_rows=0, on_event=rows2.append)
    assert len(rows2) == len(rows)


def test_vis7_stream_conversion_matches_the_replay(ci):
    r = ci.run(duration="2 h", seed=1, log_level="trace")
    g = build_graph(ci, r)
    layout(g)
    replay = animation_events(ci, r, graph=g)["events"]
    conv = EventStream(g)
    live = [e for e in (conv.convert(row, live=True) for row in r.event_log.rows()) if e is not None]
    assert len(live) == len(replay)
    for a, b in zip(live, replay):
        assert {k: v for k, v in a.items() if k != "end"} == {k: v for k, v in b.items() if k != "end"}
    # the live stream ends an item where the replay does (a step back at its pipeline), and a job entering the
    # pipeline stays (the pipeline sends it on later); at a sink the live stream ends the item on arrival while
    # the replay waits for the sink's own complete row, which removes it just the same
    sinks = {n for n, node in g.nodes.items() if node.type == "Sink"}
    last_index = {e["i"]: n for n, e in enumerate(live)}
    for n, (a, b) in enumerate(zip(live, replay)):
        if a.get("end") != b.get("end"):
            if a["c"] in sinks:
                assert a.get("end") and not b.get("end"), (a, b)
            else:   # a job inside a pipeline when the run was cut: the replay's "last row" rule ends it, live keeps it
                assert g.nodes[a["c"]].type == "Pipeline" and b.get("end") and last_index[a["i"]] == n, (a, b)
    assert sum(1 for e in live if e.get("end") and e["c"] not in sinks) > 0
    # so the item states after part of the stream match the replay's picture of a window starting there
    for cut in (len(live) // 3, len(live) // 2):
        t_cut = live[cut]["t"]
        st = ItemStates(g)
        for e in live:
            if e["t"] < t_cut:
                st.apply(e)
        win = animation_events(ci, r, graph=g, window=(t_cut, r.end_time))
        assert sorted((s["i"], s["node"], s["state"]) for s in st.snapshot()) == \
            sorted((s["i"], s["node"], s["state"]) for s in win["initial"])


# -- the server


def test_vis7_unpaced_run_serves_results_and_diagram(ci):
    srv = LiveServer(ci, duration="2 h", seed=1, speed=0, start="now")
    url = srv.start()
    try:
        r = srv.wait(30)
        assert r is not None and srv.state == "done" and r.stop_reason == "duration"
        st = json.loads(_get(url + "status"))
        assert st["state"] == "done" and st["events"] == r.event_count and st["stop_reason"] == "duration"
        page = _get(url).decode()
        assert "<svg" in page and "EventSource('events')" in page and "(live)" in page
        res = json.loads(_get(url + "results.json"))
        assert res["event_count"] == r.event_count and "model" in res
        svg = _get(url + "diagram.svg").decode()
        assert "#1" in svg                                  # coloured by the finished run
        assert "## Bottlenecks" in _get(url + "report.md").decode()
        # a viewer arriving after the end gets the final state and the done event at once
        evs = _stream(srv, "done", limit=5)
        assert evs[0]["k"] == "init" and evs[-1]["k"] == "done" and "finished: duration" in evs[-1]["summary"]
        with pytest.raises(urllib.error.HTTPError):
            _get(url + "nothing")
    finally:
        srv.close()


def test_vis7_run_waits_for_the_first_viewer_and_is_paced(ci):
    srv = serve(ci, duration="30 min", seed=1, speed=600)          # 30 simulated minutes in 3 wall seconds
    try:
        time.sleep(0.6)
        assert srv.state == "waiting" and srv.status()["events"] == 0
        assert "starts when the first viewer" in srv.status()["note"]
        t0 = time.perf_counter()
        evs = _stream(srv, "done", limit=30)
        wall = time.perf_counter() - t0
        kinds = {e["k"] for e in evs}
        assert evs[0]["k"] == "init" and evs[0]["state"] in ("waiting", "running")
        assert {"time", "create", "send", "receive", "done"} <= kinds
        assert any(e["k"] == "time" and e["events"] > 0 for e in evs)
        done = evs[-1]
        assert done["stop_reason"] == "duration" and abs(done["t"] - 1800) < 1e-6
        assert 2.0 <= wall <= 15.0, wall                      # paced: not instant, not stuck
        r = srv.wait(5)
        assert r is not None and r.end_time == 1800.0
    finally:
        srv.close()


def test_vis7_late_viewer_starts_from_items_in_flight(ci):
    srv = serve(ci, duration="24 h", seed=1, speed=3600, start="now")     # an hour a second
    try:
        time.sleep(1.5)
        evs = _stream(srv, "time", limit=5)
        init = evs[0]
        assert init["k"] == "init" and init["t"] > 0
        for st in init["initial"]:
            assert st["node"] in srv.graph.nodes and st["state"] in ("wait", "busy")
        # stop from the page's route
        req = urllib.request.Request(srv.url + "stop", method="POST")
        assert json.loads(urllib.request.urlopen(req, timeout=5).read())["stopping"] is True
        r = srv.wait(10)
        assert r is not None and r.stop_reason == "stopped" and r.end_time < 24 * 3600
        assert srv.status()["state"] == "done"
    finally:
        srv.close()


def test_vis7_stop_before_start_and_bad_arguments(ci):
    with pytest.raises(ProximError, match="start must be"):
        LiveServer(ci, duration=10, start="later")
    with pytest.raises(ProximError, match="negative"):
        LiveServer(ci, duration=10, speed=-1)
    with pytest.raises(ProximError, match="duration or an item count"):
        LiveServer(ci, speed=0)
    srv = serve(ci, duration="1 h", speed=1)
    try:
        srv.stop()
        assert srv.wait(5) is None and srv.state == "done" and "before the run started" in srv.note and srv.error is None
    finally:
        srv.close()


def test_vis7_real_code_component_is_watched(tmp_path):
    m = Model.load(EXAMPLES / "ci_pipeline.yaml")
    real = m.with_overrides({"runners": {"python": "tests.test_live:_real_runner", "timing": "model", "duration": "5 min"}})
    srv = LiveServer(real, duration="3 h", seed=1, speed=0, start="now")
    srv.start()
    try:
        r = srv.wait(30)
        assert r is not None and srv.state == "done", srv.error
        assert r.components["runners"]["type"] == "ExternalCall" and r.components["runners"]["calls"] > 0
        evs = _stream(srv, "done", limit=5)
        assert evs[-1]["k"] == "done"
        page = _get(srv.url).decode()
        assert "real code" in page.lower() or "ExternalCall" in page
    finally:
        srv.close()


def _real_runner(request: dict) -> dict:
    return {"attrs": {"seen": True}}


# -- the page


def test_vis7_live_page_structure(ci):
    page = live_html(ci, speed=60.0, duration=3600.0)
    assert page.startswith("<!DOCTYPE html>") and "Stop run" in page and "Pause view" in page
    data = json.loads(re.search(r"const D = (\{.*?\});\n", page, re.S).group(1))
    assert data["speed"] == 60.0 and data["duration"] == 3600.0
    assert set(data["nodes"]) == set(ci.components) and "job" in data["kinds"]
    assert "anim-q" in page and 'data-node="runners"' in page
    assert "__TOKENS__" not in page and "function apply(" in page and "function placeInitial(" in page


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_vis7_live_page_script_is_valid_javascript(ci, tmp_path):
    page = live_html(ci, speed=1.0, duration=10.0)
    js = re.search(r"<script>(.*)</script>", page, re.S).group(1)
    p = tmp_path / "live.js"
    p.write_text(js)
    subprocess.run(["node", "--check", str(p)], check=True)


# -- CLI and MCP


def test_vis7_cli_live(tmp_path, capsys):
    model = str(EXAMPLES / "ci_pipeline.yaml")
    save = tmp_path / "live.json"
    assert main(["live", model, "--duration", "1 h", "--seed", "1", "--speed", "0", "--port", "0", "--no-wait",
                 "--exit-when-done", "--save", str(save), "--format", "json"]) == 0
    cap = capsys.readouterr()
    assert re.search(r"live view of ci-pipeline at http://127\.0\.0\.1:\d+/", cap.err)
    assert "unpaced" in cap.err and "the run has started" in cap.err and "run finished: duration" in cap.err
    out = json.loads(cap.out)
    assert out["end_time"] == 3600.0 and json.loads(save.read_text())["event_count"] == out["event_count"]
    assert main(["live", model, "--speed", "0", "--port", "0", "--no-wait", "--exit-when-done"]) == 2
    assert "needs --duration or --items" in capsys.readouterr().err
    assert main(["live", model, "--duration", "1 h", "--speed", "-2", "--port", "0", "--no-wait", "--exit-when-done"]) == 2
    assert "cannot be negative" in capsys.readouterr().err


def test_vis7_cli_live_survives_a_wait_that_times_out_as_the_run_ends(monkeypatch, capsys):
    """The CLI polled `wait(0.5)` and `state`; a timeout landing just before the run thread stored its results
    left it with state "done" and no results ("the live run failed: no results"), about one run in three."""
    from proxim.live import LiveServer

    def timed_out_just_before_the_end(self, timeout=None):
        self._finished.wait(30)
        return None  # what a timeout returned an instant before `results` was assigned

    monkeypatch.setattr(LiveServer, "wait", timed_out_just_before_the_end)
    assert main(["live", str(EXAMPLES / "ci_pipeline.yaml"), "--duration", "1 h", "--seed", "1", "--speed", "0",
                 "--port", "0", "--no-wait", "--exit-when-done", "--format", "json"]) == 0
    assert "run finished: duration" in capsys.readouterr().err


def test_vis7_mcp_live_tools(tmp_path):
    from proxim.mcp_server import Session, ToolError
    s = Session(store_path=tmp_path / "s.sqlite")
    mid = s.import_model_file(str(EXAMPLES / "ci_pipeline.yaml"))["model_id"]
    d = s.live(mid, duration="2 h", speed=3600, start="viewer", port=0)
    lid = d["live_id"]
    try:
        assert d["url"].startswith("http://127.0.0.1:") and d["state"] == "waiting" and "starts when the page connects" in d["note"]
        st = s.live_status(lid)
        assert st["state"] == "waiting" and "result_id" not in st
        srv = s.live_views[lid]["server"]
        evs = _stream(srv, "done", limit=30)
        assert evs[-1]["k"] == "done"
        st = s.live_status(lid)
        assert st["state"] == "done" and st["result_id"] in s.results and st["summary"]["bottlenecks"]
        assert s.get_results(st["result_id"])["event_count"] == st["events"]
        with pytest.raises(ToolError, match="unknown live_id"):
            s.live_status("live99")
        with pytest.raises(ToolError, match="negative"):
            s.live(mid, duration="1 h", speed=-1)
    finally:
        s.stop_live(lid, close=True)
    assert lid not in s.live_views
    # stop a running one early
    d = s.live(mid, duration="24 h", speed=3600, start="now", port=0)
    time.sleep(0.8)
    st = s.stop_live(d["live_id"], close=True)
    assert st["state"] == "done" and st["stop_reason"] == "stopped" and st["closed"] and st["result_id"] in s.results


# -- cold-drive round (2026-12-22) ----------------------------------------------

def test_vis7_pacing_wakeups_are_not_events(ci):
    """A paced engine is woken twice a wall second so a stop is seen; those wake-ups are not the model's events."""
    plain = ci.run(duration="10 min", seed=1)
    with serve(ci, duration="10 min", seed=1, speed=1200, start="now", port=0) as srv:   # 0.5 s of wall time
        evs = _stream(srv, "done", limit=20)
        r = srv.wait(10)
    assert r.event_count == plain.event_count and evs[-1]["events"] == plain.event_count
    assert srv._httpd is None                                  # leaving the with block closed the server
    with serve(ci, duration="1 h", seed=1, speed=0.01, start="now", port=0) as srv:   # nothing happens for 27 s
        evs = []
        host, port = srv._httpd.server_address[:2]
        c = http.client.HTTPConnection(host, port, timeout=10)
        c.request("GET", "/events")
        resp = c.getresponse()
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 1.6:
            line = resp.readline()
            if line.startswith(b"data: "):
                evs.append(json.loads(line[6:]))
        c.close()
        times = [e for e in evs if e["k"] == "time"]
        assert times and all(e["events"] == times[0]["events"] for e in times)       # the counter does not run by itself
        assert all(a != b for a, b in zip(times, times[1:]))                           # and no message is sent twice


def test_vis7_a_stop_is_called_a_stop(ci, tmp_path):
    with serve(ci, duration="8 h", seed=1, speed=600, start="now", port=0) as srv:
        time.sleep(0.3)
        srv.stop()
        r = srv.wait(10)
        assert r.stop_reason == "stopped" and "finished: stopped at" in srv._done_event["summary"]
        assert "step: 0 completed" not in srv._done_event["summary"]   # kinds that never reach a sink are not listed
    with serve(ci, duration="1 h", start="viewer", port=0) as srv:
        srv.stop()
        assert srv.wait(5) is None
        st = srv.status()
        assert st["state"] == "done" and "error" not in st and "stopped before the run started" in st["note"]
    from proxim.mcp_server import Session
    s = Session(store_path=tmp_path / "s.sqlite")
    mid = s.import_model_file(str(EXAMPLES / "ci_pipeline.yaml"))["model_id"]
    lid = s.live(mid, duration="1 h", speed=0, start="now", port=0)["live_id"]
    s.live_views[lid]["server"].wait(20)
    d = s.stop_live(lid, close=True)
    assert d["closed"] is True and d["state"] == "done" and d["result_id"]


def test_vis7_bad_duration_and_speed_are_clean_errors(ci, capsys):
    model = str(EXAMPLES / "ci_pipeline.yaml")
    assert main(["live", model, "--duration", "banana", "--port", "0", "--no-wait", "--exit-when-done"]) == 2
    assert "banana" in capsys.readouterr().err
    for bad in ("nan", "inf"):
        assert main(["live", model, "--duration", "1 h", "--speed", bad, "--port", "0", "--no-wait", "--exit-when-done"]) == 2
        assert "finite" in capsys.readouterr().err
    with pytest.raises(ProximError, match="finite"):
        LiveServer(ci, duration="1 h", speed=float("nan"))


def test_vis7_cli_stop_before_a_viewer_is_not_a_failure(monkeypatch, capsys):
    def interrupted(self, timeout=None):
        if not self._stop.is_set():
            raise KeyboardInterrupt
        self._finished.wait(timeout)
        return self.results

    monkeypatch.setattr(LiveServer, "wait", interrupted)
    assert main(["live", str(EXAMPLES / "ci_pipeline.yaml"), "--duration", "1 h", "--port", "0", "--exit-when-done"]) == 0
    err = capsys.readouterr().err
    assert "stopped before the run started" in err and "failed" not in err


def test_vis7_viewer_count_drops_after_the_run(ci):
    with serve(ci, duration="1 h", seed=1, speed=0, start="now", port=0) as srv:
        srv.wait(20)
        host, port = srv._httpd.server_address[:2]
        c = http.client.HTTPConnection(host, port, timeout=10)
        c.request("GET", "/events")
        resp = c.getresponse()
        resp.readline()
        assert srv.status()["viewers"] == 1
        c.close()
        resp.close()
        deadline = time.perf_counter() + 5
        while srv.status()["viewers"] and time.perf_counter() < deadline:
            time.sleep(0.1)
        assert srv.status()["viewers"] == 0


def test_vis7_stop_button_does_not_stay_on_stopping(ci):
    """Seen in Chrome: after a stop the run was DONE and the button still read 'Stopping...'."""
    page = live_html(ci, None)
    assert "stopBtn.textContent = 'Stopped'" in page


def test_vis7_the_clock_sent_to_viewers_moves_between_events():
    """Measured in a real browser (headless Chrome, 2026-12-23): the page's clock ran up to 0.2 s behind and jumped
    at each event, because the server sent the time of the last event while the engine slept towards the next. The
    position now comes from the wall clock, as the engine's own pacing does."""
    import time
    m = Model.from_dict({"name": "sparse", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 1000.0}},
        {"name": "z", "type": "Sink"}], "connections": [{"from": "a", "to": "z"}]})
    with LiveServer(m, duration=4000, speed=1000, start="now") as srv:         # an event a second of real time
        time.sleep(0.15)
        seen = []
        for _ in range(6):
            seen.append((time.monotonic(), srv.status()["time"]))
            time.sleep(0.12)
        steps = [(t1 - t0, s1 - s0) for (t0, s0), (t1, s1) in zip(seen, seen[1:])]
        assert all(ds > 0 for _, ds in steps)                                   # it was the same number for a second
        assert all(ds == pytest.approx(dt * 1000, rel=0.5) for dt, ds in steps)
        assert seen[-1][1] <= 4000
        srv.stop()
        assert srv.wait(5) is not None and srv.status()["time"] <= 4000
