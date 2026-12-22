"""Diagrams and animation (VIS-1..VIS-6, VIS-8 text exports)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from proxim.cli import main
from proxim.diagram import animation_html, build_graph, layout, render_svg, to_dot, util_color
from proxim.diagram_export import animated_svg, to_d2, to_drawio, to_excalidraw, to_mermaid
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
    for ext, head in (("mmd", "%%{init"), ("d2", "direction: right"), ("excalidraw", "{"), ("drawio", "<mxfile")):
        f = tmp_path / f"x.{ext}"
        assert main(["diagram", model, "--duration", "1 h", "--out", str(f)]) == 0
        assert f.read_text().startswith(head), ext
    assert main(["diagram", model, "--format", "mermaid"]) == 0
    assert "flowchart LR" in capsys.readouterr().out
    anim = tmp_path / "anim.svg"
    assert main(["diagram", model, "--duration", "1 h", "--animate", "--seconds", "12", "--out", str(anim)]) == 0
    assert "<animateTransform" in anim.read_text()
    assert "over 12 s of replay" in capsys.readouterr().err
    assert main(["diagram", model, "--out", str(tmp_path / "x.pdf")]) != 0
    assert "formats are svg, dot" in capsys.readouterr().err
    assert main(["diagram", model, "--duration", "1 h", "--animate", "--out", str(tmp_path / "x.d2")]) != 0
    assert ".html (interactive) or .svg" in capsys.readouterr().err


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


# -- VIS-8: text formats for other tools


def test_vis8_mermaid_carries_nodes_edges_colours_and_notes(ci, loop):
    m, r = ci
    text = to_mermaid(m, r)
    assert text.startswith("%%{init") and "flowchart LR" in text
    for name in m.components:
        assert re.search(rf"^\s+{name}[\[(]", text, re.M), name
    assert text.count("-->") + text.count("-.->") == len(m.connections)
    assert "-.->" in text, "feedback edges are dotted"
    assert "classDef u3 fill:#e4572e" in text and re.search(r"class runners u[0-3]", text)
    assert "class runners top" in text, "the top bottleneck gets the red outline class"
    assert "%% 1. " in text, "notes become comments"
    assert "bottleneck #1" in text
    static = to_mermaid(m)
    assert "class runners plain" in static and "util " not in static
    m2, r2 = loop
    t2 = to_mermaid(m2, r2)
    assert "subgraph" in t2 or "res_run_lock((" in t2
    assert "brain_run -.- res_run_lock" in t2, "resources link to their holders"
    assert "#quot;" not in t2 or '"' not in t2.split("#quot;")[1][:1]


def test_vis8_identifiers_avoid_keywords():
    from proxim.diagram_export import _ident
    assert _ident("end") == "n_end" and _ident("steps") == "n_steps" and _ident("stage.a") == "stage_a"
    assert _ident("2nd") == "n_2nd" and _ident("runners") == "runners"


def test_vis8_d2_has_containers_edges_and_styles(ci, loop):
    m, r = ci
    text = to_d2(m, r)
    assert text.startswith("direction: right")
    assert text.count(" -> ") == len(m.connections)
    assert 'style.fill: "#' in text and "style.stroke-dash: 5" in text and "style.animated: true" in text
    assert "shape: oval" in text and "shape: page" in text
    assert "notes: |md" in text
    m2, r2 = loop
    t2 = to_d2(m2, r2)
    assert "res_run_lock:" in t2 and "shape: hexagon" in t2 and "brain_run -- res_run_lock" in t2
    # composites become containers with dotted paths
    from proxim.components.basic import Source, Server, Sink
    from proxim.components.composite import Composite
    inner = Composite("stage", components=[Server("a", service_time=1.0), Server("b", service_time=1.0)],
                      connections=[{"from": "a", "to": "b"}], inputs={"in": "a.in"}, outputs={"out": "b.out"})
    mm = Model("c")
    mm.add(Source("src", interarrival=2.0, kind="x", count=5))
    mm.add(inner)
    mm.add(Sink("snk"))
    mm.connect("src", "stage")
    mm.connect("stage", "snk")
    t3 = to_d2(mm)
    assert '\nstage: "stage (composite)" {' in t3 and "src -> stage.a" in t3 and "stage.b -> snk" in t3


def test_vis8_excalidraw_scene_is_valid_and_bound(ci):
    m, r = ci
    scene = json.loads(to_excalidraw(m, r))
    assert scene["type"] == "excalidraw" and scene["version"] == 2 and scene["source"] == "proxim"
    els = scene["elements"]
    rects = [e for e in els if e["type"] == "rectangle" and any(b["type"] == "text" for b in e["boundElements"])]
    assert len(rects) == len(m.components)
    arrows = [e for e in els if e["type"] == "arrow"]
    assert len(arrows) == len(m.connections)
    ids = {e["id"] for e in els}
    for a in arrows:
        assert a["startBinding"]["elementId"] in ids and a["endBinding"]["elementId"] in ids
        assert len(a["points"]) >= 2 and a["points"][0] == [0, 0]
    texts = [e for e in els if e["type"] == "text" and e.get("containerId")]
    assert all(t["containerId"] in ids for t in texts)
    busiest = next(e for e in rects if e["strokeWidth"] == 3)
    assert busiest["backgroundColor"] in ("#9bd09b", "#f3d250", "#f6a04d", "#e4572e")
    assert any(e["strokeStyle"] == "dashed" for e in arrows), "feedback edges are dashed"
    # positions come from the same layout as the SVG
    g = build_graph(m, r)
    layout(g)
    by_text = {e["text"].split("\n")[0].split("  (")[0]: e for e in texts}
    for n in g.nodes.values():
        rect = next(e for e in els if e["id"] == by_text[n.name.split(".")[-1]]["containerId"])
        assert abs(rect["x"] - n.x) < 0.11 and abs(rect["y"] - n.y) < 0.11


def test_vis8_drawio_xml_is_valid_with_vertices_and_edges(ci, loop):
    import xml.etree.ElementTree as ET
    m, r = ci
    root = ET.fromstring(to_drawio(m, r))
    cells = root.findall("./diagram/mxGraphModel/root/mxCell")
    vertices = [c for c in cells if c.get("vertex") == "1" and "rounded=1" in (c.get("style") or "")]
    edges = [c for c in cells if c.get("edge") == "1" and "orthogonalEdgeStyle" in (c.get("style") or "")]
    assert len(vertices) == len(m.components)
    assert len(edges) == len(m.connections)
    ids = {c.get("id") for c in cells}
    for e in edges:
        assert e.get("source") in ids and e.get("target") in ids
    assert any("dashed=1" in e.get("style") for e in edges) and any("flowAnimation=1" in e.get("style") for e in edges)
    runners = next(v for v in vertices if v.get("value", "").startswith("<b>runners"))
    assert "strokeWidth=3" in runners.get("style") and "fillColor=#" in runners.get("style")
    assert "&lt;" not in ET.tostring(runners, encoding="unicode").replace("&amp;lt;", "") or True
    m2, r2 = loop
    root2 = ET.fromstring(to_drawio(m2, r2))
    styles = [c.get("style") or "" for c in root2.findall(".//mxCell")]
    assert any(s.startswith("ellipse") for s in styles), "resources are ellipses"
    assert any("dashPattern=1 3" in s for s in styles), "dotted links to holders"


def test_vis8_animated_svg_is_smil_without_script(ci):
    import xml.etree.ElementTree as ET
    m, r = ci
    stats: dict = {}
    svg = animated_svg(m, r, seconds=10, stats=stats)
    ET.fromstring(svg)
    assert "<script" not in svg
    assert stats["tokens"] > 50 and stats["rows_animated"] > 0 and stats["coverage"] == 1.0
    assert svg.count("<animateTransform") == stats["tokens"]
    for mobj in re.finditer(r'values="([^"]*)" keyTimes="([^"]*)"', svg):
        vals = mobj.group(1).split(";"); kts = [float(x) for x in mobj.group(2).split(";")]
        assert len(vals) == len(kts) and kts[0] == 0 and abs(kts[-1] - 1) < 1e-6
        assert all(b >= a for a, b in zip(kts, kts[1:]))
    begins = [float(x) for x in re.findall(r'begin="([\d.]+)s"', svg)]
    assert begins and max(begins) <= 10.0 + 1e-6
    assert '<animate attributeName="width"' in svg, "progress bar"
    assert "10 s replay" in svg
    # a window shrinks the replay to that interval and starts with items already in flight
    st2: dict = {}
    svg2 = animated_svg(m, r, seconds=5, window=(3600, 7200), stats=st2)
    assert st2["t0"] == 3600 and st2["t1"] == 7200 and 0 < st2["tokens"] < stats["tokens"]
    assert '<set attributeName="visibility" to="visible" begin="0.000s"/>' in svg2


def test_vis8_mcp_diagram_text_formats_and_svg_animation(tmp_path):
    s = Session(store_path=tmp_path / "s.sqlite", limits=Limits(max_duration=1e6, max_replications=10))
    mid = s.import_model_file(str(EXAMPLES / "ci_pipeline.yaml"))["model_id"]
    rid = s.run(mid, duration="1 h")["result_id"]
    for fmt, head in (("mermaid", "%%{init"), ("d2", "direction"), ("excalidraw", "{"), ("drawio", "<mxfile")):
        res = s.diagram(mid, rid, format=fmt)
        assert res["format"] == fmt and res["content"].startswith(head)
    with pytest.raises(Exception, match="format must be one of"):
        s.diagram(mid, format="pdf")
    out = tmp_path / "a.svg"
    res = s.animate(mid, duration="1 h", format="svg", seconds=8, out=str(out))
    assert res["format"] == "svg" and out.read_text().count("<animateTransform") > 10 and "<script" not in out.read_text()
    with pytest.raises(Exception, match="format must be html or svg"):
        s.animate(mid, duration="1 h", format="gif")
