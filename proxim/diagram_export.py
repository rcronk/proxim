"""Text diagram formats built from the same graph and layout as the built-in SVG (VIS-8).

Mermaid for anything that renders Markdown; D2 (its own layout); Excalidraw JSON and draw.io XML
with our coordinates, so the picture is the same and editable by hand; and an SVG whose items move
by SMIL animation, with no script, for places that embed SVG but not HTML.
"""
from __future__ import annotations

import json
import math
import random
import re
from typing import Any
from xml.sax.saxutils import quoteattr

from .diagram import (_ports_y, Graph, Node, ResourceBox, AnimationError, animation_events, build_graph, layout, render_svg,
                      util_color, _label_lines, _dag_columns, MAX_LINE)
from .model import Model
from .results import Results
from .units import format_quantity

FORMATS = ("mermaid", "d2", "excalidraw", "drawio")
EXTENSIONS = {"mmd": "mermaid", "mermaid": "mermaid", "d2": "d2", "excalidraw": "excalidraw", "json": "excalidraw",
              "drawio": "drawio", "xml": "drawio"}
UTIL_LEGEND = "fill: green <50% · yellow <80% · orange <95% · red ≥95% utilization; red outline = busiest"
# what each text format cannot carry from the SVG (reported by the MCP tool)
OMITS = {
    "mermaid": "layout is Mermaid's own; distribution sketches, kind icons and the pipeline DAG picture become text",
    "d2": "layout is D2's own; distribution sketches, kind icons and the pipeline DAG picture become text",
    "excalidraw": "distribution sketches, kind icons and the pipeline DAG picture become text",
    "drawio": "distribution sketches, kind icons and the pipeline DAG picture become text",
}


def _graph(model: Model, results: Results | dict | None, title: str | None, max_columns: int = 8) -> Graph:
    g = build_graph(model, results, title)
    layout(g, max_columns=max_columns)
    return g


_RESERVED = {"end", "graph", "subgraph", "flowchart", "style", "class", "classdef", "click", "default", "linkstyle", "direction",
             "shape", "label", "near", "steps", "layers", "scenarios", "classes", "vars", "constraint", "tooltip", "link", "icon",
             "width", "height", "top", "left", "grid-rows", "grid-columns", "source-arrowhead", "target-arrowhead", "notes",
             "legend", "title"}


def _ident(name: str) -> str:
    """A safe identifier for Mermaid and D2: letters, digits and underscores, with their keywords suffixed."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if s.lower() in _RESERVED or s[:1].isdigit():
        s = "n_" + s
    return s


def _wrap(text: str, width: int = MAX_LINE) -> list[str]:
    words, lines, cur = text.split(" "), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = "  " + w
        else:
            cur = f"{cur} {w}" if cur else w
    if cur:
        lines.append(cur)
    return lines


def _steps_text(steps: list[dict]) -> str:
    """The step DAG as text: levels joined by →, parallel steps within a level by ·."""
    cols = _dag_columns(steps)
    return "steps: " + " → ".join(" · ".join(str(s.get("name", "?")) for s in col) for col in cols)


def _node_lines(g: Graph, n: Node) -> list[str]:
    lines = [n.name.split(".")[-1] + f"  ({n.type})"]
    if n.spec:
        lines.append(f"spec {n.spec}")
    lines += [t for t, _ in n.lines]
    if n.steps:
        lines += _wrap(_steps_text(n.steps))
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


def _resource_lines(g: Graph, rb: ResourceBox) -> list[str]:
    lines = [f"{rb.name} (resource)", rb.text]
    bits = []
    if rb.util is not None:
        bits.append(f"util {rb.util:.0%}")
    if rb.rank:
        bits.append(f"bottleneck #{rb.rank}")
    if bits:
        lines.append(" · ".join(bits))
    return lines


def _legend_lines(g: Graph) -> list[str]:
    lines = []
    for k in g.kinds:
        color, shape = g.kind_style(k)
        lines.append(f"{k}: {shape} {color}")
    if g.measured:
        lines.append(UTIL_LEGEND)
    return lines


def _notes(g: Graph) -> list[str]:
    return [f"{c['n']}. {c['component']}: {c['text']}" for c in g.callouts]


def _util_class(g: Graph, u: float | None) -> str:
    if not g.measured or u is None:
        return "plain"
    return "u3" if u >= 0.95 else "u2" if u >= 0.8 else "u1" if u >= 0.5 else "u0"


# ---------------------------------------------------------------------------
# Mermaid
# ---------------------------------------------------------------------------

def _mm_text(s: str) -> str:
    return (s.replace("&", "#amp;").replace("<", "#lt;").replace(">", "#gt;").replace('"', "#quot;")
             .replace("{", "#123;").replace("}", "#125;"))


def to_mermaid(model: Model, results: Results | dict | None = None, title: str | None = None) -> str:
    g = _graph(model, results, title)
    out = ["---", f"title: {json.dumps(g.title, ensure_ascii=False)}", "---",
           "%%{init: {'flowchart': {'htmlLabels': true}}}%%", "flowchart LR"]
    ids = {n.name: _ident(n.name) for n in g.nodes.values()}

    def label(lines: list[str]) -> str:
        return '"' + "<br/>".join(_mm_text(l) for l in lines) + '"'

    def emit(n: Node, indent: str):
        shape = ("([", "])") if n.type == "Source" else ("[[", "]]") if n.type == "Sink" else ("[", "]")
        out.append(f"{indent}{ids[n.name]}{shape[0]}{label(_node_lines(g, n))}{shape[1]}")
    for grp, members in g.groups.items():
        out.append(f"    subgraph {_ident(grp)}[{label([grp + ' composite'])}]")
        for m in members:
            emit(g.nodes[m], "        ")
        out.append("    end")
    for n in g.nodes.values():
        if not n.group:
            emit(n, "    ")
    for rb in g.resources:
        out.append(f"    res_{_ident(rb.name)}(({label(_resource_lines(g, rb))}))")
        for h in rb.holders:
            if h in ids:
                out.append(f"    {ids[h]} -.- res_{_ident(rb.name)}")
    for e in g.edges:
        lab = " / ".join(_label_lines(e, g))
        arrow = "-.->" if e.back else "-->"
        mid = f"|{label([lab])}|" if lab else ""
        out.append(f"    {ids[e.src]} {arrow}{mid} {ids[e.dst]}")
    legend = _legend_lines(g)
    if legend:
        out.append(f"    legend_[{label(['Legend'] + legend)}]")
    notes = _notes(g)
    if notes:
        out.append(f"    notes_[{label(['Notes'] + notes)}]")
    out.append("    classDef u0 fill:#9bd09b,stroke:#1f2d3d")
    out.append("    classDef u1 fill:#f3d250,stroke:#1f2d3d")
    out.append("    classDef u2 fill:#f6a04d,stroke:#1f2d3d")
    out.append("    classDef u3 fill:#e4572e,stroke:#1f2d3d,color:#fff")
    out.append("    classDef plain fill:#f3f6f9,stroke:#1f2d3d")
    out.append("    classDef top stroke:#c0392b,stroke-width:3px")
    out.append("    classDef res stroke:#8a6d3b,stroke-dasharray:4 3")
    out.append("    classDef aside fill:#ffffff,stroke:#b9c4cf,text-align:left")
    for n in g.nodes.values():
        out.append(f"    class {ids[n.name]} {_util_class(g, n.util)}")
        if n.stats.get("bottleneck_rank") == 1:
            out.append(f"    class {ids[n.name]} top")
    for rb in g.resources:
        out.append(f"    class res_{_ident(rb.name)} {_util_class(g, rb.util)},res" + (",top" if rb.rank == 1 else ""))
    if legend:
        out.append("    class legend_ aside")
    if notes:
        out.append("    class notes_ aside")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# D2
# ---------------------------------------------------------------------------

def _d2s(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def _md(lines: list[str], width: int = 64) -> str:
    """A D2 markdown block; long lines are wrapped because D2 sizes the block from its own font metrics."""
    wrapped: list[str] = []
    for l in lines:
        wrapped += _wrap(l, width)
    esc = [l.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for l in wrapped]
    return "|md\n" + "\n".join("  " + l + "  " for l in esc) + "\n|"


def to_d2(model: Model, results: Results | dict | None = None, title: str | None = None, layout: str | None = None,
          sketch: bool = False) -> str:
    """D2 text. `layout` (dagre or elk) and `sketch` go into a `vars.d2-config` header so the playground,
    the native CLI and `render_d2` all honour them."""
    from .d2render import config_block
    g = _graph(model, results, title)
    out = [config_block(layout, sketch).rstrip("\n")] if (layout or sketch) else []
    out += ["direction: right", f"title: {_d2s(g.title)} {{near: top-center; shape: text; style.font-size: 20}}"]

    def path(name: str) -> str:
        return ".".join(_ident(p) for p in name.split("."))

    def emit(n: Node, indent: str):
        shape = "oval" if n.type == "Source" else "page" if n.type == "Sink" else "rectangle"
        out.append(f"{indent}{_ident(n.name.split('.')[-1])}: {_d2s(chr(10).join(_node_lines(g, n)))} {{")
        out.append(f"{indent}  shape: {shape}")
        if g.measured and n.util is not None:
            out.append(f"{indent}  style.fill: {_d2s(util_color(n.util))}")
        if n.stats.get("bottleneck_rank") == 1:
            out.append(f'{indent}  style.stroke: "#c0392b"')
            out.append(f"{indent}  style.stroke-width: 3")
        out.append(f"{indent}}}")
    for grp, members in g.groups.items():
        out.append(f"{_ident(grp)}: {_d2s(grp + ' (composite)')} {{")
        out.append("  style.stroke-dash: 3")
        for m in members:
            emit(g.nodes[m], "  ")
        out.append("}")
    for n in g.nodes.values():
        if not n.group:
            emit(n, "")
    for rb in g.resources:
        style = ["shape: hexagon", "style.stroke-dash: 3"]
        if g.measured and rb.util is not None:
            style.append(f"style.fill: {_d2s(util_color(rb.util))}")
        if rb.rank == 1:
            style += ['style.stroke: "#c0392b"', "style.stroke-width: 3"]
        out.append(f"res_{_ident(rb.name)}: {_d2s(chr(10).join(_resource_lines(g, rb)))} {{{'; '.join(style)}}}")
        for h in rb.holders:
            out.append(f"{path(h)} -- res_{_ident(rb.name)}: {{style.stroke-dash: 2}}")
    for e in g.edges:
        lab = " / ".join(_label_lines(e, g))
        style = ["style.animated: true"]
        if e.back:
            style += ["style.stroke-dash: 5", 'style.stroke: "#b08a2e"']
        body = (f": {_d2s(lab)}" if lab else ":") + " {" + "; ".join(style) + "}"
        out.append(f"{path(e.src)} -> {path(e.dst)}{body}")
    legend = _legend_lines(g)
    if legend:
        out.append(f"legend_: {_md(['**Legend**'] + legend)} {{near: bottom-right}}")
    notes = _notes(g)
    if notes:
        out.append(f"notes_: {_md(['**Notes**'] + notes)} {{near: bottom-left}}")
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

    def text(x: float, y: float, s: str, size: int = 12, container: str | None = None, align="left", w: float | None = None) -> dict:
        lines = s.split("\n")
        width = w if w is not None else max(len(l) for l in lines) * size * 0.6 + 4
        height = len(lines) * size * 1.25
        return base("text", x, y, width, height, text=s, originalText=s, fontSize=size, fontFamily=3, textAlign=align,
                    verticalAlign="top", containerId=container, lineHeight=1.25, autoResize=True)

    def line_el(kind: str, x: float, y: float, pts: list[list[float]], **kw) -> dict:
        xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
        return base(kind, x, y, max(xs) - min(xs), max(ys) - min(ys), points=pts, lastCommittedPoint=None, **kw)

    text(24, -40, g.title, 24)
    for grp, members in g.groups.items():
        xs = [g.nodes[m].x for m in members]; ys = [g.nodes[m].y for m in members]
        xe = [g.nodes[m].x + g.nodes[m].w for m in members]; ye = [g.nodes[m].y + g.nodes[m].h for m in members]
        base("rectangle", min(xs) - 12, min(ys) - 22, max(xe) - min(xs) + 24, max(ye) - min(ys) + 32, strokeStyle="dashed",
             strokeColor="#b9c4cf", roundness={"type": 3})
        text(min(xs) - 4, min(ys) - 20, f"{grp} (composite)", 10)
    for n in g.nodes.values():
        fill = util_color(n.util) if g.measured else "#f3f6f9"
        rect = base("rectangle", n.x, n.y, n.w, n.h, backgroundColor=fill, roundness={"type": 3},
                    strokeColor="#c0392b" if n.stats.get("bottleneck_rank") == 1 else "#1f2d3d",
                    strokeWidth=3 if n.stats.get("bottleneck_rank") else 1)
        ids[n.name] = rect["id"]
        t = text(n.x + 8, n.y + 8, "\n".join(_node_lines(g, n)), 11, container=rect["id"], w=n.w - 16)
        rect["boundElements"].append({"id": t["id"], "type": "text"})
    for rb in g.resources:
        fill = util_color(rb.util) if g.measured else "#fbf7ee"
        ell = base("ellipse", rb.x, rb.y, rb.w, rb.h, backgroundColor=fill, strokeStyle="dashed",
                   strokeColor="#c0392b" if rb.rank == 1 else "#8a6d3b", strokeWidth=3 if rb.rank else 1)
        t = text(rb.x + 10, rb.y + 6, "\n".join(_resource_lines(g, rb)), 9, container=ell["id"], w=rb.w - 20)
        ell["boundElements"].append({"id": t["id"], "type": "text"})
        for h in rb.holders:
            n = g.nodes.get(h)
            if n is None:
                continue
            x1, y1 = n.x + n.w / 2, n.y + n.h
            x2, y2 = rb.x + rb.w / 2, rb.y
            line_el("line", x1, y1, [[0, 0], [round(x2 - x1, 1), round(y2 - y1, 1)]], strokeStyle="dotted", strokeColor="#8a6d3b")
    fmax = max((x.flow or 0) for x in g.edges) if g.edges else 0
    for e in g.edges:
        a, b = g.nodes[e.src], g.nodes[e.dst]
        oy, iy = _ports_y(e, g)
        x1, x2 = a.x + a.w, b.x
        pts = [[0, 0], [round(x2 - x1, 1), round(iy - oy, 1)]]
        label_xy = ((x1 + x2) / 2, (oy + iy) / 2 - 18)
        if not e.back and e.lane is not None:       # over the nodes in between, as in the SVG
            up = round(e.lane - oy, 1)
            pts = [[0, 0], [28, up], [round(x2 - x1 - 28, 1), up], [round(x2 - x1, 1), round(iy - oy, 1)]]
            label_xy = ((x1 + x2) / 2, e.lane - 18)
        elif e.back or x2 <= x1:
            low = max(a.y + a.h, b.y + b.h) + 40 - oy
            pts = [[0, 0], [40, 0], [40, round(low, 1)], [round(x2 - 40 - x1, 1), round(low, 1)],
                   [round(x2 - 40 - x1, 1), round(iy - oy, 1)], [round(x2 - x1, 1), round(iy - oy, 1)]]
            label_xy = ((x1 + x2) / 2, oy + low - 14)
        arrow = line_el("arrow", x1, oy, pts,
                        startBinding={"elementId": ids[e.src], "focus": 0, "gap": 1},
                        endBinding={"elementId": ids[e.dst], "focus": 0, "gap": 1},
                        startArrowhead=None, endArrowhead="arrow", elbowed=False,
                        strokeStyle="dashed" if e.back else "solid", strokeColor="#b08a2e" if e.back else "#5b6b7b",
                        strokeWidth=3 if (e.flow and fmax and e.flow > 0.6 * fmax) else 1)
        for name in (e.src, e.dst):
            el = next(x for x in els if x["id"] == ids[name])
            el["boundElements"].append({"id": arrow["id"], "type": "arrow"})
        lab = " / ".join(_label_lines(e, g))
        if lab:
            w = len(lab) * 9 * 0.6 + 4
            text(label_xy[0] - w / 2, label_xy[1], lab, 9, align="center", w=w)
    y = g.body_h + 10
    legend = _legend_lines(g)
    if legend:
        text(24, y, "Legend\n" + "\n".join(legend), 11)
        y += (len(legend) + 1) * 11 * 1.25 + 12
    notes = _notes(g)
    if notes:
        text(24, y, "Notes\n" + "\n".join(notes), 11)
    return json.dumps({"type": "excalidraw", "version": 2, "source": "proxim", "elements": els,
                       "appState": {"viewBackgroundColor": "#ffffff", "gridSize": None}, "files": {}}, indent=1, ensure_ascii=False)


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

    def vertex(x, y, w, h, value: str, style: str, parent: str = "1") -> str:
        i = nid()
        cells.append(f'<mxCell id="{i}" value={quoteattr(value)} style={quoteattr(style)} vertex="1" parent="{parent}">'
                     f'<mxGeometry x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" as="geometry"/></mxCell>')
        return i

    def html(lines: list[str], bold_first=True) -> str:
        esc = [l.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for l in lines]
        if bold_first and esc:
            esc[0] = f"<b>{esc[0]}</b>"
        return "<br>".join(esc)

    ids: dict[str, str] = {}
    vertex(24, -36, 600, 30, html([g.title]), "text;html=1;fontSize=18;fontStyle=1;align=left;verticalAlign=top;")
    parents: dict[str, tuple[str, float, float]] = {}
    for grp, members in g.groups.items():
        xs = [g.nodes[m].x for m in members]; ys = [g.nodes[m].y for m in members]
        xe = [g.nodes[m].x + g.nodes[m].w for m in members]; ye = [g.nodes[m].y + g.nodes[m].h for m in members]
        gx, gy = min(xs) - 12, min(ys) - 22
        gid = vertex(gx, gy, max(xe) - min(xs) + 24, max(ye) - min(ys) + 32, html([f"{grp} (composite)"], False),
                     "rounded=1;whiteSpace=wrap;html=1;dashed=1;fillColor=#f7f9fb;strokeColor=#b9c4cf;verticalAlign=top;"
                     "align=left;spacingLeft=6;fontSize=10;container=1;")
        for m in members:
            parents[m] = (gid, gx, gy)
    for n in g.nodes.values():
        fill = util_color(n.util) if g.measured else "#f3f6f9"
        stroke = "#c0392b" if n.stats.get("bottleneck_rank") == 1 else "#1f2d3d"
        sw = 3 if n.stats.get("bottleneck_rank") else 1
        pid, px, py = parents.get(n.name, ("1", 0.0, 0.0))
        ids[n.name] = vertex(n.x - px, n.y - py, n.w, n.h, html(_node_lines(g, n)),
                             f"rounded=1;whiteSpace=wrap;html=1;align=left;verticalAlign=top;spacingLeft=6;spacingTop=2;"
                             f"fontSize=10;fillColor={fill};strokeColor={stroke};strokeWidth={sw};", parent=pid)
    for rb in g.resources:
        fill = util_color(rb.util) if g.measured else "#fbf7ee"
        stroke = "#c0392b" if rb.rank == 1 else "#8a6d3b"
        rid = vertex(rb.x, rb.y, rb.w, rb.h, html(_resource_lines(g, rb)),
                     f"ellipse;whiteSpace=wrap;html=1;dashed=1;fontSize=9;fillColor={fill};strokeColor={stroke};strokeWidth={3 if rb.rank else 1};")
        for h in rb.holders:
            if h in ids:
                cells.append(f'<mxCell id="{nid()}" style="endArrow=none;dashed=1;dashPattern=1 3;strokeColor=#8a6d3b;html=1;" '
                             f'edge="1" parent="1" source="{ids[h]}" target="{rid}"><mxGeometry relative="1" as="geometry"/></mxCell>')
    fmax = max((x.flow or 0) for x in g.edges) if g.edges else 0
    for e in g.edges:
        lines = _label_lines(e, g)
        lab = html([" / ".join(lines)], False) if lines else ""
        style = "edgeStyle=orthogonalEdgeStyle;rounded=1;html=1;fontSize=9;labelBackgroundColor=#ffffff;flowAnimation=1;"
        style += "dashed=1;strokeColor=#b08a2e;" if e.back else "strokeColor=#5b6b7b;"
        if e.flow and fmax:
            style += f"strokeWidth={1 + 3 * e.flow / fmax:.1f};"
        cells.append(f'<mxCell id="{nid()}" value={quoteattr(lab)} style={quoteattr(style)} edge="1" parent="1" '
                     f'source="{ids[e.src]}" target="{ids[e.dst]}"><mxGeometry relative="1" as="geometry"/></mxCell>')
    y = g.body_h + 10
    legend = _legend_lines(g)
    if legend:
        vertex(24, y, 1000, 14 * (len(legend) + 1), html(["Legend"] + legend), "text;html=1;align=left;verticalAlign=top;fontSize=10;")
        y += 14 * (len(legend) + 1) + 10
    notes = _notes(g)
    if notes:
        vertex(24, y, 1000, 14 * (len(notes) + 1), html(["Notes"] + notes), "text;html=1;align=left;verticalAlign=top;fontSize=10;")
    return (f'<mxfile host="proxim"><diagram name={quoteattr(g.title)}><mxGraphModel dx="0" dy="0" grid="1" gridSize="10" '
            'guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="0" pageScale="1" pageWidth="1600" pageHeight="900">'
            "<root>" + "".join(cells) + "</root></mxGraphModel></diagram></mxfile>\n")


# ---------------------------------------------------------------------------
# SVG with SMIL animation (no script)
# ---------------------------------------------------------------------------

def _check_seconds(seconds: float) -> float:
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        raise AnimationError(f"the replay length must be a number of seconds, not {seconds!r}") from None
    if not math.isfinite(s) or s <= 0:
        raise AnimationError(f"the replay length must be a positive number of seconds, not {seconds!r}")
    return s


class _Slots:
    """Waiting and in-service places at each node, freed when the token moves on (so a long run does not
    pile tokens off the canvas)."""

    def __init__(self, g: Graph):
        self.g = g
        self.used: dict[tuple[str, str], set[int]] = {}
        self.where: dict[Any, tuple[str, str, int]] = {}

    def free(self, item):
        cur = self.where.pop(item, None)
        if cur is not None:
            self.used.get((cur[0], cur[1]), set()).discard(cur[2])

    def take(self, item, node: str, state: str) -> tuple[float, float] | None:
        n = self.g.nodes.get(node)
        if n is None:
            return None
        self.free(item)
        used = self.used.setdefault((node, state), set())
        i = 0
        while i in used:
            i += 1
        used.add(i)
        self.where[item] = (node, state, i)
        if state == "busy":
            return n.x + n.w - 14 - (i % 6) * 10, n.y + 10 + (i // 6) * 10
        return n.x - 10 - (i % 4) * 11, n.y + n.h / 2 - 12 + (i // 4) * 11


def animated_svg(model: Model, results: Results, title: str | None = None, seconds: float = 30.0, max_rows: int = 40_000,
                 window: tuple[float, float] | None = None, stats: dict | None = None, max_tokens: int = 3000) -> str:
    """The diagram as an SVG whose items move by SMIL animation: a token per item appears where it is
    created, waits to the left of each component, sits inside it while served, and disappears when
    done. The whole replay takes `seconds` of real time. No script, so it embeds wherever SVG does;
    counters and a scrubber need the HTML version. At most `max_tokens` items are animated; past that
    the replay stops at the last animated item's arrival and `stats["warnings"]` says so."""
    seconds = _check_seconds(seconds)
    g = build_graph(model, results, title)
    layout(g)
    data = animation_events(model, results, max_rows, window, graph=g)
    warnings: list[str] = []
    t0, t1 = data["t0"], data["t1"]
    slots = _Slots(g)
    tracks: dict[Any, dict] = {}
    kind_of: dict[Any, str] = {}

    def place(i, node, state, t):
        tr = tracks.setdefault(i, {"kind": kind_of.get(i), "keys": [], "end": None})
        p = slots.take(i, node, state)
        if p is not None:
            tr["keys"].append((t, p))

    def finish(i, t):
        slots.free(i)
        if i in tracks and tracks[i]["end"] is None:
            tracks[i]["end"] = t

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
                finish(i, ev["t"])
            else:
                ty = g.nodes[ev["c"]].type if ev["c"] in g.nodes else ""
                place(i, ev["c"], "wait" if ty in ("Batch", "Join") else "busy", ev["t"])
        elif k in ("complete", "drop", "fail"):
            finish(i, ev["t"])
    # too many items: stop the replay where the last animated item appears, so the picture never goes empty
    ordered = [tr for tr in tracks.values() if tr["keys"]]
    total = len(ordered)
    if total > max_tokens:
        cut = ordered[max_tokens]["keys"][0][0]
        ordered = ordered[:max_tokens]
        for tr in ordered:
            tr["keys"] = [k for k in tr["keys"] if k[0] <= cut] or tr["keys"][:1]
            if tr["end"] is not None and tr["end"] > cut:
                tr["end"] = None
        t1 = max(cut, t0 + 1e-9)
        warnings.append(f"only the first {max_tokens} of {total} items are animated, so the replay stops at "
                        f"t = {format_quantity(t1, 'time')} ({(t1 - t0) / max(1e-9, data['t1'] - t0):.0%} of the interval); "
                        f"pass a narrower window to see a later part of the run")
    span = max(1e-9, t1 - t0)
    scale = seconds / span
    if stats is not None:
        stats.update({k: data[k] for k in ("run_t0", "run_t1", "truncated", "rows_in_window", "coverage")})
        stats.update({"t0": t0, "t1": t1, "rows_animated": len(data["events"]), "tokens": len(ordered),
                      "tokens_total": total, "seconds": seconds, "warnings": warnings})
    svg = render_svg(model, results, title, graph=g)
    width = int(re.search(r'width="(\d+)"', svg).group(1))
    parts = ['<g id="tokens">']
    for tr in ordered:
        color, shape = g.kind_style(tr["kind"]) if tr["kind"] else ("#777777", "circle")
        keys = tr["keys"]
        first = min(max(0.0, (keys[0][0] - t0) * scale), seconds - 0.05)
        end = None if tr["end"] is None else max(first + 0.05, min((tr["end"] - t0) * scale, seconds))
        dur = max(0.05, (end if end is not None else seconds) - first)
        times = [min(seconds, max(0.0, (t - t0) * scale)) for t, _ in keys]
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
        r = 5
        if shape == "circle":
            body = f'<circle r="{r}" fill="{color}" stroke="#1f2d3d" stroke-width="0.8"/>'
        elif shape == "square":
            body = f'<rect x="-{r}" y="-{r}" width="{2*r}" height="{2*r}" fill="{color}" stroke="#1f2d3d" stroke-width="0.8"/>'
        else:
            nn = {"triangle": 3, "diamond": 4, "hexagon": 6}.get(shape, 5)
            pts = " ".join(f"{r*math.cos(-math.pi/2 + k*2*math.pi/nn):.1f},{r*math.sin(-math.pi/2 + k*2*math.pi/nn):.1f}" for k in range(nn))
            body = f'<polygon points="{pts}" fill="{color}" stroke="#1f2d3d" stroke-width="0.8"/>'
        hide = f'<set attributeName="visibility" to="hidden" begin="{end:.3f}s"/>' if end is not None else ""
        parts.append(f'<g visibility="hidden">{body}'
                     f'<set attributeName="visibility" to="visible" begin="{first:.3f}s"/>{hide}'
                     f'<animateTransform attributeName="transform" type="translate" begin="{first:.3f}s" dur="{dur:.3f}s" '
                     f'calcMode="linear" fill="freeze" values="{";".join(values)}" keyTimes="{";".join(f"{k:.4f}" for k in kt)}"/></g>')
    parts.append("</g>")
    bar_y = 40
    tail = f" (first {len(ordered)} of {total} items)" if total > len(ordered) else f" ({len(ordered)} items)"
    parts.append(f'<g id="progress"><rect x="{width - 340}" y="{bar_y - 8}" width="300" height="8" fill="#e6ebf0" rx="4"/>'
                 f'<rect x="{width - 340}" y="{bar_y - 8}" width="0" height="8" fill="#0072B2" rx="4">'
                 f'<animate attributeName="width" from="0" to="300" dur="{seconds:.3f}s" fill="freeze"/></rect>'
                 f'<text x="{width - 340}" y="{bar_y + 12}" font-size="10" fill="#4a5a6a">t = {format_quantity(t0, "time")}</text>'
                 f'<text x="{width - 40}" y="{bar_y + 12}" font-size="10" fill="#4a5a6a" text-anchor="end">{format_quantity(t1, "time")} '
                 f'· {seconds:g} s replay{tail}</text></g>')
    return svg.replace("</svg>", "\n".join(parts) + "\n</svg>")
