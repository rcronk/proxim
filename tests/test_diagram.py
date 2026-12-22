"""Diagrams and animation (VIS-1..VIS-6)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from proxim.cli import main
from proxim.diagram import animation_html, build_graph, layout, render_svg, to_dot, util_color
from proxim.mcp_server import Limits, Session
from proxim.model import Model

EXAMPLES = Path(__file__).parent.parent / "examples"


@pytest.fixture(scope="module")
def ci():
    m = Model.load(EXAMPLES / "ci_pipeline.yaml")
    r = m.run(duration="6 h", seed=1, log_level="trace", log_max_rows=50_000)
    return m, r


@pytest.fixture(scope="module")
def loop():
    m = Model.load(EXAMPLES / "home_projects.yaml")
    r = m.run(duration="1 d", seed=1, log_level="trace", log_max_rows=50_000)
    return m, r


# -- VIS-1: structure


def test_vis1_svg_has_every_component_and_connection(ci):
    m, _ = ci
    svg = render_svg(m)
    assert svg.startswith("<svg") and svg.rstrip().endswith("</svg>")
    for name in m.components:
        assert f'data-node="{name}"' in svg
    assert svg.count("data-edge=") == len(m.connections)
    assert "Source" in svg and "Pipeline" in svg and "FanOut" in svg
    import xml.etree.ElementTree as ET
    ET.fromstring(svg)                       # well-formed


def test_vis1_layout_is_layered_left_to_right_and_breaks_cycles(loop):
    m, _ = loop
    g = build_graph(m)
    layout(g)
    assert g.nodes["phone_capture"].rank < g.nodes["droplet_commit"].rank < g.nodes["brain_run"].rank
    assert any(e.back for e in g.edges), "the retry loop is a feedback edge"
    svg = render_svg(m)
    assert 'stroke-dasharray="6 4"' in svg
    xs = {n.name: n.x for n in g.nodes.values()}
    assert xs["phone_capture"] < xs["phone"]


def test_vis1_composites_are_drawn_as_groups():
    from proxim.components.basic import Source, Server, Sink
    from proxim.components.composite import Composite
    inner = Composite("stage", components=[Server("a", service_time=1.0), Server("b", service_time=1.0)],
                      connections=[{"from": "a", "to": "b"}], inputs={"in": "a.in"}, outputs={"out": "b.out"})
    m = Model("comp")
    m.add(Source("src", interarrival=2.0, kind="x", count=5))
    m.add(inner)
    m.add(Sink("z"))
    m.connect("src", "stage")
    m.connect("stage", "z")
    svg = render_svg(m)
    assert "stage (composite)" in svg and 'data-node="stage.a"' in svg and 'data-node="stage.b"' in svg
    dot = to_dot(m)
    assert 'subgraph "cluster_stage"' in dot


def test_vis1_dot_export(ci):
    m, r = ci
    dot = to_dot(m, r)
    assert dot.startswith('digraph "ci-pipeline"') and dot.rstrip().endswith("}")
    assert dot.count(" -> ") == len(m.connections)
    assert 'penwidth=3, color="#c0392b"' in dot      # the busiest component


# -- VIS-2: results overlay


def test_vis2_results_color_utilization_and_mark_bottlenecks(ci):
    m, r = ci
    svg = render_svg(m, r)
    busiest = max(r.components, key=lambda n: r.components[n].get("utilization") or 0)
    assert ">#1</text>" in svg
    assert util_color(r.components[busiest]["utilization"]) in svg
    assert util_color(None) == "#eef2f6" and util_color(0.97) == "#e4572e" and util_color(0.3) == "#9bd09b"
    assert re.search(r"avg queue [\d.]+, max \d+", svg)           # queue stats on an edge
    widths = {float(w) for w in re.findall(r'stroke-width="([\d.]+)" marker-end', svg)}
    assert len(widths) > 1                                            # edge width follows flow
    assert "util " in svg and "wait p95" in svg


# -- VIS-3: callouts and parameter summaries


def test_vis3_static_notes_show_specs_profiles_and_distribution_shapes(loop):
    m, _ = loop
    svg = render_svg(m)
    assert "spec home-projects/" in svg
    assert "24 h profile, peak at" in svg
    assert "goes down: up" in svg
    assert "interarrival: empirical n=" in svg
    assert "service_time: lognormal 3.083 min" in svg and "period: 5 min" in svg
    assert "share resource run_lock" in svg and 'data-resource="run_lock"' in svg
    g = build_graph(m)
    glyphs = {d for n in g.nodes.values() for _, d in n.lines if d}
    assert {"empirical", "lognormal", "exponential"} <= glyphs


def test_vis3_run_notes_carry_warnings_bottlenecks_and_latency(ci, loop):
    m, r = ci
    svg = render_svg(m, r)
    assert "busiest component: utilization" in svg
    assert "job: latency mean" in svg
    assert "most common critical path:" in svg
    m2, r2 = loop
    svg2 = render_svg(m2, r2)
    assert "percentiles are unreliable" in svg2 or "wait here for the next poll" in svg2


def test_vis3_real_code_is_called_out(tmp_path):
    import sys
    from proxim.components.basic import Source, ExternalCall, Sink
    m = Model("sil")
    m.add(Source("src", interarrival=1.0, kind="job", count=4))
    m.add(ExternalCall("step", command=[sys.executable, str(Path(__file__).parent / "fixtures" / "sil_worker.py"), "--mode", "double"]))
    m.add(Sink("done"))
    m.connect("src", "step")
    m.connect("step", "done")
    assert "command: " in render_svg(m) and "&lt;/&gt;" in render_svg(m)
    r = m.run(duration=100, seed=1)
    assert "4 calls, 0 failed" in render_svg(m, r)


# -- VIS-4: item kinds


def test_vis4_item_kinds_have_icons_and_a_legend(ci):
    m, r = ci
    svg = render_svg(m, r)
    assert "item kinds:" in svg and ">job</text>" in svg and ">step</text>" in svg
    g = build_graph(m, r)
    assert g.kind_style("job") != g.kind_style("step")
    assert "job" in g.nodes["commits"].kinds and "job" in g.nodes["done"].kinds


# -- VIS-5: animation


def test_vis5_animation_embeds_diagram_and_events(ci):
    m, r = ci
    html = animation_html(m, r, max_rows=5000)
    assert "<svg" in html and "requestAnimationFrame" in html and "anim-q" in html
    data = json.loads(re.search(r"const D = (.*?);\n", html).group(1))
    kinds = {e["k"] for e in data["events"]}
    assert {"create", "send", "receive"} <= kinds and len(data["events"]) <= 5000
    assert any(e.get("kind") == "job" for e in data["events"] if e["k"] == "create")
    assert set(data["nodes"]) == set(m.components)
    assert data["kinds"]["job"][0].startswith("#")
    stats = {}
    windowed = json.loads(re.search(r"const D = (.*?);\n", animation_html(m, r, window=(3600, 7200), stats=stats)).group(1))
    assert all(3600 <= e["t"] <= 7200 for e in windowed["events"])
    assert windowed["t0"] == 3600 and windowed["initial"], "the window opens with the items already in flight"
    assert stats["rows_animated"] == len(windowed["events"]) and not stats["truncated"]
    # send targets are components, not ports; in-run items (pipeline steps) have a kind
    assert all(e["to"] in m.components for e in data["events"] if e["k"] == "send")
    first = {}
    for e in data["events"]:
        if e["i"] is not None and e["i"] not in first:
            first[e["i"]] = e
    assert any(e.get("kind") == "step" for e in first.values() if e["k"] == "send")
    capped = {}
    animation_html(m, r, max_rows=300, stats=capped)
    assert capped["truncated"] and capped["rows_animated"] == 300 and capped["coverage"] < 0.5


def test_vis5_animation_needs_a_trace_log(ci):
    m, _ = ci
    r = m.run(duration="1 h", seed=1, log_level="info")
    with pytest.raises(ValueError, match="trace-level logging"):
        animation_html(m, r)
    with pytest.raises(ValueError, match="no events between"):
        animation_html(m, ci[1], window=(10 * 3600, 11 * 3600))


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_vis5_animation_script_is_valid_javascript(ci, tmp_path):
    m, r = ci
    html = animation_html(m, r, max_rows=200)
    js = re.search(r"<script>(.*)</script>", html, re.S).group(1)
    p = tmp_path / "anim.js"
    p.write_text(js)
    subprocess.run(["node", "--check", str(p)], check=True)


# -- VIS-6: CLI and MCP


def test_vis6_cli_diagram_formats(tmp_path, capsys):
    model = str(EXAMPLES / "ci_pipeline.yaml")
    svg = tmp_path / "d.svg"
    assert main(["diagram", model, "--out", str(svg)]) == 0
    assert svg.read_text().startswith("<svg")
    assert main(["diagram", model, "--format", "dot"]) == 0
    assert capsys.readouterr().out.startswith("digraph")
    run_svg = tmp_path / "run.svg"
    assert main(["diagram", model, "--duration", "2 h", "--out", str(run_svg)]) == 0
    assert ">#1</text>" in run_svg.read_text()
    html = tmp_path / "a.html"
    assert main(["diagram", model, "--duration", "2 h", "--animate", "--out", str(html), "--max-events", "3000"]) == 0
    assert "<script>" in html.read_text()
    saved = tmp_path / "r.json"
    assert main(["run", model, "--duration", "1 h", "--save", str(saved), "--format", "json"]) == 0
    capsys.readouterr()
    assert main(["diagram", str(saved), "--out", str(tmp_path / "from_json.svg")]) == 0
    assert ">#1</text>" in (tmp_path / "from_json.svg").read_text()
    assert main(["diagram", model, "--animate"]) != 0
    assert "an animation needs a run" in capsys.readouterr().err


def test_vis6_mcp_diagram_and_animate(tmp_path):
    s = Session(store_path=tmp_path / "s.sqlite", limits=Limits(max_duration=1e6, max_replications=10))
    mid = s.import_model_file(str(EXAMPLES / "ci_pipeline.yaml"))["model_id"]
    d = s.diagram(mid)
    assert d["format"] == "svg" and d["content"].startswith("<svg")
    rid = s.run(mid, duration="2 h")["result_id"]
    out = tmp_path / "run.svg"
    d2 = s.diagram(mid, result_id=rid, out=str(out))
    assert d2["path"] == str(out) and ">#1</text>" in out.read_text()
    assert s.diagram(mid, format="dot")["content"].startswith("digraph")
    a = s.animate(mid, duration="2 h", out=str(tmp_path / "a.html"), max_events=3000, window=["10 min", "1 h"])
    assert a["rows_animated"] <= 3000 and Path(a["path"]).read_text().count("<svg") == 1
    assert a["result_id"] in s.results
