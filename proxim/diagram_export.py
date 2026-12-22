"""Text diagram formats built from the same graph and layout as the built-in SVG (VIS-8).

Mermaid for anything that renders Markdown; D2 (its own layout; layers carry scenarios); Excalidraw
JSON and draw.io XML with our coordinates, so the picture is the same and editable by hand; and an
SVG whose items move by SMIL animation, with no script, for places that embed SVG but not HTML.
"""
from __future__ import annotations

import json
import math
import random
import re
from typing import Any
from xml.sax.saxutils import quoteattr

from .diagram import (Graph, Node, Edge, ResourceBox, animation_events, build_graph, layout, render_svg,
                      util_color, _label_lines, _edge_path)
from .model import Model
from .results import Results
from .units import format_quantity

FORMATS = ("mermaid", "d2", "excalidraw", "drawio")
EXTENSIONS = {"mermaid": "mmd", "d2": "d2", "excalidraw": "excalidraw", "drawio": "drawio"}


def _graph(model: Model, results: Results | dict | None, title: str | None, max_columns: int = 8) -> Graph:
    g = build_graph(model, results, title)
    layout(g, max_columns=max_columns)
    return g


_RESERVED = {"end", "graph", "subgraph", "flowchart", "style", "class", "classdef", "click", "default", "linkstyle", "direction",
             "shape", "label", "near", "steps", "layers", "scenarios", "classes", "vars", "constraint", "tooltip", "link", "icon",
             "width", "height", "top", "left", "grid-rows", "grid-columns", "source-arrowhead", "target-arrowhead"}


def _ident(name: str) -> str:
    """A safe identifier for Mermaid and D2: letters, digits and underscores, with their keywords suffixed."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if s.lower() in _RESERVED or s[:1].isdigit():
        s = "n_" + s
    return s


def _node_lines(g: Graph, n: Node) -> list[str]:
    lines = [n.name.split(".")[-1] + f"  ({n.type})"]
    if n.spec:
        lines.append(f"spec {n.spec}")
    lines += [t for t, _ in n.lines]
    if n.steps:
        lines.append("steps: " + " → ".join(str(s.get("name", "?")) for s in n.steps))
    if n.kinds:
        lines.append("kinds: " + ", ".join(n.kinds))
    if g.measured:
        bits = []
        if n.util is not None:
            bits.append(f"util {n.util:.0%}")
        w95 = (n.stats.get("wait") or {}).get("p95")
        if w95:
            bits.append(f"wait p95 {format_quantity(w95, 'time')}")
        if n.stats.get("in_count"):
            bits.append(f"in {n.stats['in_count']}")
        if n.stats.get("bottleneck_rank"):
            bits.append(f"bottleneck #{n.stats['bottleneck_rank']}")
        if bits:
            lines.append(" · ".join(bits))
    return lines


def _notes(g: Graph) -> list[str]:
    return [f"{c['n']}. {c['component']}: {c['text']}" for c in g.callouts]


# ---------------------------------------------------------------------------
# Mermaid
# ---------------------------------------------------------------------------

def to_mermaid(model: Model, results: Results | dict | None = None, title: str | None = None) -> str:
    g = _graph(model, results, title)
    out = ["%%{init: {'flowchart': {'htmlLabels': true}}}%%", "flowchart LR"]
    ids = {n.name: _ident(n.name) for n in g.nodes.values()}

    def label(lines: list[str]) -> str:
        text = "<br/>".join(lines)
        return '"' + text.replace('"', "#quot;") + '"'

    def emit(n: Node, indent: str):
        shape = ("([", "])") if n.type == "Source" else ("[[", "]]") if n.type == "Sink" else ("[", "]")
        out.append(f"{indent}{ids[n.name]}{shape[0]}{label(_node_lines(g, n))}{shape[1]}")
    for grp, members in g.groups.items():
        out.append(f"    subgraph {_ident(grp)}[{grp} composite]")
        for m in members:
            emit(g.nodes[m], "        ")
        out.append("    end")
    for n in g.nodes.values():
        if not n.group:
            emit(n, "    ")
    for rb in g.resources:
        text = f"{rb.name} resource<br/>{rb.text}" + (f"<br/>util {rb.util:.0%}" if rb.util is not None else "")
        out.append(f"    res_{_ident(rb.name)}(({label([text])}))")
        for h in rb.holders:
            if h in ids:
                out.append(f"    {ids[h]} -.- res_{_ident(rb.name)}")
    for e in g.edges:
        lab = " / ".join(_label_lines(e, g))
        arrow = "-.->" if e.back else "-->"
        mid = f"|{label([lab])}|" if lab else ""
        out.append(f"    {ids[e.src]} {arrow}{mid} {ids[e.dst]}")
    out.append("    classDef u0 fill:#9bd09b,stroke:#1f2d3d")
    out.append("    classDef u1 fill:#f3d250,stroke:#1f2d3d")
    out.append("    classDef u2 fill:#f6a04d,stroke:#1f2d3d")
    out.append("    classDef u3 fill:#e4572e,stroke:#1f2d3d,color:#fff")
    out.append("    classDef plain fill:#f3f6f9,stroke:#1f2d3d")
    out.append("    classDef top stroke:#c0392b,stroke-width:3px")
    out.append("    classDef res fill:#fbf7ee,stroke:#8a6d3b,stroke-dasharray:4 3")
    for n in g.nodes.values():
        cls = "plain" if not g.measured or n.util is None else ("u3" if n.util >= 0.95 else "u2" if n.util >= 0.8 else "u1" if n.util >= 0.5 else "u0")
        out.append(f"    class {ids[n.name]} {cls}")
        if n.stats.get("bottleneck_rank") == 1:
            out.append(f"    class {ids[n.name]} top")
    for rb in g.resources:
        out.append(f"    class res_{_ident(rb.name)} res")
    notes = _notes(g)
    if notes:
        out.append("")
        out += [f"%% {t}" for t in notes]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# D2
# ---------------------------------------------------------------------------

def to_d2(model: Model, results: Results | dict | None = None, title: str | None = None) -> str:
    g = _graph(model, results, title)
    out = ["direction: right", f"title: {json.dumps(g.title)} {{near: top-center; shape: text; style.font-size: 20}}"]

    def path(name: str) -> str:
        return ".".join(_ident(p) for p in name.split("."))

    def emit(n: Node, indent: str):
        lines = _node_lines(g, n)
        shape = "oval" if n.type == "Source" else "page" if n.type == "Sink" else "rectangle"
        out.append(f"{indent}{_ident(n.name.split('.')[-1])}: {json.dumps(chr(10).join(lines), ensure_ascii=False)} {{")
        out.append(f"{indent}  shape: {shape}")
        if g.measured and n.util is not None:
            out.append(f"{indent}  style.fill: {json.dumps(util_color(n.util))}")
        if n.stats.get("bottleneck_rank") == 1:
            out.append(f'{indent}  style.stroke: "#c0392b"')
            out.append(f"{indent}  style.stroke-width: 3")
        out.append(f"{indent}}}")
    for grp, members in g.groups.items():
        out.append(f"{_ident(grp)}: {json.dumps(grp + ' (composite)')} {{")
        out.append("  style.stroke-dash: 3")
        for m in members:
            emit(g.nodes[m], "  ")
        out.append("}")
    for n in g.nodes.values():
        if not n.group:
            emit(n, "")
    for rb in g.resources:
        text = f"{rb.name} (resource)\n{rb.text}" + (f"\nutil {rb.util:.0%}" if rb.util is not None else "")
        out.append(f"res_{_ident(rb.name)}: {json.dumps(text, ensure_ascii=False)} {{shape: hexagon; style.stroke-dash: 3"
                   + (f"; style.fill: {json.dumps(util_color(rb.util))}" if g.measured and rb.util is not None else "") + "}")
        for h in rb.holders:
            out.append(f"{path(h)} -- res_{_ident(rb.name)}: {{style.stroke-dash: 2}}")
    for e in g.edges:
        lab = " / ".join(_label_lines(e, g))
        style = []
        if e.back:
            style += ['style.stroke-dash: 5', 'style.stroke: "#b08a2e"']
        if e.flow:
            style.append("style.animated: true")
        body = (f": {json.dumps(lab, ensure_ascii=False)}" if lab else "") + (" {" + "; ".join(style) + "}" if style else "")
        out.append(f"{path(e.src)} -> {path(e.dst)}{body}")
    notes = _notes(g)
    if notes:
        out.append(f"notes: |md\n" + "\n".join("  " + t for t in notes) + "\n| {near: bottom-left}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Excalidraw
# ---------------------------------------------------------------------------

def to_excalidraw(model: Model, results: Results | dict | None = None, title: str | None = None) -> str:
    g = _graph(model, results, title)
    rng = random.Random(7)
    els: list[dict] = []
    ids: dict[str, str] = {}

    def base(kind: str, x: float, y: float, w: float, h: float, **kw) -> dict:
        d = {"id": f"el{len(els)}", "type": kind, "x": round(x, 1), "y": round(y, 1), "width": round(w, 1), "height": round(h, 1),
             "angle": 0, "strokeColor": "#1f2d3d", "backgroundColor": "transparent", "fillStyle": "solid", "strokeWidth": 1,
             "strokeStyle": "solid", "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None, "roundness": None,
             "seed": rng.randint(1, 2**31 - 1), "version": 1, "versionNonce": rng.randint(1, 2**31 - 1), "isDeleted": False,
             "boundElements": [], "updated": 1, "link": None, "locked": False}
        d.update(kw)
        els.append(d)
        return d

    def text(x: float, y: float, w: float, h: float, s: str, size: int = 12, container: str | None = None, align="left") -> dict:
        lines = s.split("\n")
        t = base("text", x, y, w, h, text=s, originalText=s, fontSize=size, fontFamily=3, textAlign=align,
                 verticalAlign="top", containerId=container, lineHeight=1.25, autoResize=True)
        return t

    els.append({"id": "title", "type": "text", "x": 24, "y": -40, "width": 400, "height": 28, "angle": 0, "strokeColor": "#1f2d3d",
                "backgroundColor": "transparent", "fillStyle": "solid", "strokeWidth": 1, "strokeStyle": "solid", "roughness": 0,
                "opacity": 100, "groupIds": [], "frameId": None, "roundness": None, "seed": 1, "version": 1, "versionNonce": 1,
                "isDeleted": False, "boundElements": [], "updated": 1, "link": None, "locked": False, "text": g.title,
                "originalText": g.title, "fontSize": 24, "fontFamily": 3, "textAlign": "left", "verticalAlign": "top",
                "containerId": None, "lineHeight": 1.25, "autoResize": True})
    for grp, members in g.groups.items():
        xs = [g.nodes[m].x for m in members]; ys = [g.nodes[m].y for m in members]
        xe = [g.nodes[m].x + g.nodes[m].w for m in members]; ye = [g.nodes[m].y + g.nodes[m].h for m in members]
        base("rectangle", min(xs) - 12, min(ys) - 22, max(xe) - min(xs) + 24, max(ye) - min(ys) + 32, strokeStyle="dashed",
             strokeColor="#b9c4cf", roundness={"type": 3})
        text(min(xs) - 4, min(ys) - 20, 200, 14, f"{grp} (composite)", 10)
    for n in g.nodes.values():
        fill = util_color(n.util) if g.measured else "#f3f6f9"
        rect = base("rectangle", n.x, n.y, n.w, n.h, backgroundColor=fill, roundness={"type": 3},
                    strokeColor="#c0392b" if n.stats.get("bottleneck_rank") == 1 else "#1f2d3d",
                    strokeWidth=3 if n.stats.get("bottleneck_rank") else 1)
        ids[n.name] = rect["id"]
        lines = _node_lines(g, n)
        t = text(n.x + 8, n.y + 8, n.w - 16, 15 * len(lines), "\n".join(lines), 11, container=rect["id"])
        rect["boundElements"].append({"id": t["id"], "type": "text"})
    for rb in g.resources:
        fill = util_color(rb.util) if g.measured else "#fbf7ee"
        ell = base("ellipse", rb.x, rb.y, rb.w, rb.h, backgroundColor=fill, strokeStyle="dashed", strokeColor="#8a6d3b")
        txt = f"{rb.name} (resource)\n{rb.text}" + (f" · util {rb.util:.0%}" if rb.util is not None else "")
        t = text(rb.x + 10, rb.y + 6, rb.w - 20, 28, txt, 10, container=ell["id"])
        ell["boundElements"].append({"id": t["id"], "type": "text"})
        for h in rb.holders:
            n = g.nodes.get(h)
            if n is None:
                continue
            x1, y1 = n.x + n.w / 2, n.y + n.h
            x2, y2 = rb.x + rb.w / 2, rb.y
            base("line", x1, y1, abs(x2 - x1), abs(y2 - y1), points=[[0, 0], [round(x2 - x1, 1), round(y2 - y1, 1)]],
                 strokeStyle="dotted", strokeColor="#8a6d3b")
    for e in g.edges:
        a, b = g.nodes[e.src], g.nodes[e.dst]
        outs = sorted({x.sport for x in g.edges if x.src == e.src})
        ins = sorted({x.dport for x in g.edges if x.dst == e.dst})
        oy = a.y + a.h * (outs.index(e.sport) + 1) / (len(outs) + 1)
        iy = b.y + b.h * (ins.index(e.dport) + 1) / (len(ins) + 1)
        x1, x2 = a.x + a.w, b.x
        pts = [[0, 0], [round(x2 - x1, 1), round(iy - oy, 1)]]
        if e.back or x2 <= x1:
            low = max(a.y + a.h, b.y + b.h) + 40 - oy
            pts = [[0, 0], [40, 0], [40, round(low, 1)], [round(x2 - 40 - x1, 1), round(low, 1)],
                   [round(x2 - 40 - x1, 1), round(iy - oy, 1)], [round(x2 - x1, 1), round(iy - oy, 1)]]
        arrow = base("arrow", x1, oy, abs(x2 - x1), abs(iy - oy), points=pts, lastCommittedPoint=None,
                     startBinding={"elementId": ids[e.src], "focus": 0, "gap": 1},
                     endBinding={"elementId": ids[e.dst], "focus": 0, "gap": 1},
                     startArrowhead=None, endArrowhead="arrow", elbowed=False,
                     strokeStyle="dashed" if e.back else "solid", strokeColor="#b08a2e" if e.back else "#5b6b7b",
                     strokeWidth=3 if (e.flow and e.flow > 0.6 * max((x.flow or 0) for x in g.edges)) else 1)
        for name in (e.src, e.dst):
            el = next(x for x in els if x["id"] == ids[name])
            el["boundElements"].append({"id": arrow["id"], "type": "arrow"})
        lab = " / ".join(_label_lines(e, g))
        if lab:
            text((x1 + x2) / 2 - 40, (oy + iy) / 2 - 18, 80, 14, lab, 9, align="center")
    notes = _notes(g)
    if notes:
        text(24, g.body_h + 10, 900, 15 * len(notes), "\n".join(notes), 11)
    return json.dumps({"type": "excalidraw", "version": 2, "source": "proxim", "elements": els,
                       "appState": {"viewBackgroundColor": "#ffffff", "gridSize": None}, "files": {}}, indent=1)


# ---------------------------------------------------------------------------
# draw.io
# ---------------------------------------------------------------------------

def to_drawio(model: Model, results: Results | dict | None = None, title: str | None = None) -> str:
    g = _graph(model, results, title)
    cells = ['<mxCell id="0"/>', '<mxCell id="1" parent="0"/>']
    counter = [2]

    def nid() -> str:
        counter[0] += 1
        return f"c{counter[0]}"

    def vertex(x, y, w, h, value: str, style: str) -> str:
        i = nid()
        cells.append(f'<mxCell id="{i}" value={quoteattr(value)} style={quoteattr(style)} vertex="1" parent="1">'
                     f'<mxGeometry x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" as="geometry"/></mxCell>')
        return i

    def html(lines: list[str], bold_first=True) -> str:
        esc = [l.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for l in lines]
        if bold_first and esc:
            esc[0] = f"<b>{esc[0]}</b>"
        return "<br>".join(esc)

    ids: dict[str, str] = {}
    vertex(24, -36, 600, 30, html([g.title]), "text;html=1;fontSize=18;fontStyle=1;align=left;verticalAlign=top;")
    for grp, members in g.groups.items():
        xs = [g.nodes[m].x for m in members]; ys = [g.nodes[m].y for m in members]
        xe = [g.nodes[m].x + g.nodes[m].w for m in members]; ye = [g.nodes[m].y + g.nodes[m].h for m in members]
        vertex(min(xs) - 12, min(ys) - 22, max(xe) - min(xs) + 24, max(ye) - min(ys) + 32, html([f"{grp} (composite)"], False),
               "rounded=1;whiteSpace=wrap;html=1;dashed=1;fillColor=#f7f9fb;strokeColor=#b9c4cf;verticalAlign=top;align=left;spacingLeft=6;fontSize=10;")
    for n in g.nodes.values():
        fill = util_color(n.util) if g.measured else "#f3f6f9"
        stroke = "#c0392b" if n.stats.get("bottleneck_rank") == 1 else "#1f2d3d"
        sw = 3 if n.stats.get("bottleneck_rank") else 1
        ids[n.name] = vertex(n.x, n.y, n.w, n.h, html(_node_lines(g, n)),
                             f"rounded=1;whiteSpace=wrap;html=1;align=left;verticalAlign=top;spacingLeft=6;spacingTop=2;"
                             f"fontSize=10;fillColor={fill};strokeColor={stroke};strokeWidth={sw};")
    for rb in g.resources:
        fill = util_color(rb.util) if g.measured else "#fbf7ee"
        txt = [f"{rb.name} (resource)", rb.text + (f" · util {rb.util:.0%}" if rb.util is not None else "")]
        rid = vertex(rb.x, rb.y, rb.w, rb.h, html(txt), f"ellipse;whiteSpace=wrap;html=1;dashed=1;fontSize=10;fillColor={fill};strokeColor=#8a6d3b;")
        for h in rb.holders:
            if h in ids:
                cells.append(f'<mxCell id="{nid()}" style="endArrow=none;dashed=1;dashPattern=1 3;strokeColor=#8a6d3b;html=1;" '
                             f'edge="1" parent="1" source="{ids[h]}" target="{rid}"><mxGeometry relative="1" as="geometry"/></mxCell>')
    fmax = max((x.flow or 0) for x in g.edges) if g.edges else 0
    for e in g.edges:
        lab = html([" / ".join(_label_lines(e, g))], False) if _label_lines(e, g) else ""
        style = "edgeStyle=orthogonalEdgeStyle;rounded=1;html=1;fontSize=9;labelBackgroundColor=#ffffff;"
        if e.back:
            style += "dashed=1;strokeColor=#b08a2e;"
        else:
            style += "strokeColor=#5b6b7b;"
        if e.flow and fmax:
            style += f"strokeWidth={1 + 3 * e.flow / fmax:.1f};flowAnimation=1;"
        cells.append(f'<mxCell id="{nid()}" value={quoteattr(lab)} style={quoteattr(style)} edge="1" parent="1" '
                     f'source="{ids[e.src]}" target="{ids[e.dst]}"><mxGeometry relative="1" as="geometry"/></mxCell>')
    notes = _notes(g)
    if notes:
        vertex(24, g.body_h + 10, 1000, 16 * len(notes), html(notes, False), "text;html=1;align=left;verticalAlign=top;fontSize=10;")
    return ('<mxfile host="proxim"><diagram name="' + g.title.replace('"', "&quot;") + '"><mxGraphModel dx="0" dy="0" grid="1" gridSize="10" '
            'guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="0" pageScale="1" pageWidth="1600" pageHeight="900">'
            "<root>" + "".join(cells) + "</root></mxGraphModel></diagram></mxfile>\n")


# ---------------------------------------------------------------------------
# SVG with SMIL animation (no script)
# ---------------------------------------------------------------------------

def animated_svg(model: Model, results: Results, title: str | None = None, seconds: float = 30.0, max_rows: int = 40_000,
                 window: tuple[float, float] | None = None, stats: dict | None = None, max_tokens: int = 3000) -> str:
    """The diagram as an SVG whose items move by SMIL animation: a token per item appears where it is
    created, waits to the left of each component, sits inside it while served, and disappears when
    done. The whole replay takes `seconds` of real time. No script, so it embeds wherever SVG does;
    counters and a scrubber need the HTML version."""
    g = build_graph(model, results, title)
    layout(g)
    data = animation_events(model, results, max_rows, window, graph=g)
    if stats is not None:
        stats.update({k: data[k] for k in ("t0", "t1", "run_t0", "run_t1", "truncated", "rows_in_window", "coverage")})
        stats["rows_animated"] = len(data["events"])
    t0, t1 = data["t0"], data["t1"]
    span = max(1e-9, t1 - t0)
    scale = seconds / span

    def slot(node: str, i: int, busy: bool) -> tuple[float, float] | None:
        n = g.nodes.get(node)
        if n is None:
            return None
        if busy:
            return n.x + n.w - 14 - (i % 6) * 10, n.y + 10 + (i // 6) * 10
        return n.x - 10 - (i % 4) * 11, n.y + n.h / 2 - 12 + (i // 4) * 11

    # replay to get each token's (time, position) keyframes
    tracks: dict[Any, dict] = {}
    waiting: dict[str, int] = {}
    busy: dict[str, int] = {}
    kind_of: dict[Any, str] = {}

    def place(i, node, state, t):
        tr = tracks.setdefault(i, {"kind": kind_of.get(i), "keys": [], "end": None})
        if state == "wait":
            waiting[node] = waiting.get(node, 0) + 1
            p = slot(node, waiting[node] - 1, False)
        else:
            busy[node] = busy.get(node, 0) + 1
            p = slot(node, busy[node] - 1, True)
        if p is not None:
            tr["keys"].append((t, p))

    for st in data["initial"]:
        if st.get("kind"):
            kind_of[st["i"]] = st["kind"]
        place(st["i"], st["node"], st["state"], t0)
    for ev in data["events"]:
        i = ev.get("i")
        if i is None:
            continue
        if ev.get("kind"):
            kind_of[i] = ev["kind"]
            if i in tracks:
                tracks[i]["kind"] = ev["kind"]
        k = ev["k"]
        if k == "create":
            place(i, ev["c"], "busy", ev["t"])
        elif k == "send":
            if ev.get("to"):
                place(i, ev["to"], "wait", ev["t"])
        elif k == "receive":
            if ev.get("end"):
                if i in tracks:
                    tracks[i]["end"] = ev["t"]
            else:
                ty = g.nodes[ev["c"]].type if ev["c"] in g.nodes else ""
                place(i, ev["c"], "wait" if ty in ("Batch", "Join") else "busy", ev["t"])
        elif k in ("complete", "drop"):
            if i in tracks:
                tracks[i]["end"] = ev["t"]
    svg = render_svg(model, results, title, graph=g)
    width = int(re.search(r'width="(\d+)"', svg).group(1))
    parts = [f'<g id="tokens">']
    count = 0
    for i, tr in tracks.items():
        if not tr["keys"]:
            continue
        count += 1
        if count > max_tokens:
            break
        color, shape = g.kind_style(tr["kind"]) if tr["kind"] else ("#777777", "circle")
        keys = tr["keys"]
        first = min(max(0.0, (keys[0][0] - t0) * scale), seconds - 0.05)
        end = (tr["end"] - t0) * scale if tr["end"] is not None else seconds
        end = max(first + 0.05, min(end, seconds))
        dur = max(0.05, end - first)
        times = [max(0.0, (t - t0) * scale) for t, _ in keys]
        # a short glide to each new position: hold, then move over 0.3 s (or less when events are dense)
        values, kt = [], []
        for j, ((_, (x, y)), tt) in enumerate(zip(keys, times)):
            if j == 0:
                values.append(f"{x:.1f},{y:.1f}"); kt.append(0.0)
                continue
            arrive = min(1.0, max(kt[-1], (tt - first) / dur))
            start = max(kt[-1], arrive - min(0.3, 0.5 * dur) / dur)
            if start > kt[-1]:
                values.append(values[-1]); kt.append(start)
            values.append(f"{x:.1f},{y:.1f}"); kt.append(arrive)
        if kt[-1] < 1.0:
            values.append(values[-1]); kt.append(1.0)
        # keyTimes must be strictly non-decreasing and end at 1
        fixed_kt, fixed_vals, last_t = [], [], -1.0
        for tval, v in zip(kt, values):
            if tval < last_t:
                tval = last_t
            fixed_kt.append(tval); fixed_vals.append(v); last_t = tval
        r = 5
        if shape == "circle":
            body = f'<circle r="{r}" fill="{color}" stroke="#1f2d3d" stroke-width="0.8"/>'
        elif shape == "square":
            body = f'<rect x="-{r}" y="-{r}" width="{2*r}" height="{2*r}" fill="{color}" stroke="#1f2d3d" stroke-width="0.8"/>'
        else:
            nn = {"triangle": 3, "diamond": 4, "hexagon": 6}.get(shape, 5)
            pts = " ".join(f"{r*math.cos(-math.pi/2 + k*2*math.pi/nn):.1f},{r*math.sin(-math.pi/2 + k*2*math.pi/nn):.1f}" for k in range(nn))
            body = f'<polygon points="{pts}" fill="{color}" stroke="#1f2d3d" stroke-width="0.8"/>'
        parts.append(f'<g visibility="hidden">{body}'
                     f'<set attributeName="visibility" to="visible" begin="{first:.3f}s"/>'
                     f'<set attributeName="visibility" to="hidden" begin="{end:.3f}s"/>'
                     f'<animateTransform attributeName="transform" type="translate" begin="{first:.3f}s" dur="{dur:.3f}s" '
                     f'calcMode="linear" fill="freeze" values="{";".join(fixed_vals)}" keyTimes="{";".join(f"{k:.4f}" for k in fixed_kt)}"/></g>')
    parts.append("</g>")
    # a progress bar with the simulated interval at its ends
    bar_y = 40
    parts.append(f'<g id="progress"><rect x="{width - 340}" y="{bar_y - 8}" width="300" height="8" fill="#e6ebf0" rx="4"/>'
                 f'<rect x="{width - 340}" y="{bar_y - 8}" width="0" height="8" fill="#0072B2" rx="4">'
                 f'<animate attributeName="width" from="0" to="300" dur="{seconds:.3f}s" fill="freeze"/></rect>'
                 f'<text x="{width - 340}" y="{bar_y + 12}" font-size="10" fill="#4a5a6a">t = {format_quantity(t0, "time")}</text>'
                 f'<text x="{width - 40}" y="{bar_y + 12}" font-size="10" fill="#4a5a6a" text-anchor="end">{format_quantity(t1, "time")} '
                 f'({seconds:.0f} s replay, {count if count <= max_tokens else max_tokens} items)</text></g>')
    if stats is not None:
        stats["tokens"] = min(count, max_tokens)
    return svg.replace("</svg>", "\n".join(parts) + "\n</svg>")
