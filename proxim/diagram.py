"""Diagrams of a model: a layered SVG picture of the components and their connections, colored
by utilization and annotated with bottlenecks, queues, warnings and parameter summaries when a
run's results are given (VIS-1..4); a Graphviz DOT export; and an HTML animation that replays a
run's event log so items can be watched flowing and piling up (VIS-5).
"""
from __future__ import annotations

import html
import json
import math
from dataclasses import dataclass, field
from typing import Any

from .components.base import Component
from .components.composite import Composite
from .distributions import Distribution, Empirical
from .model import Model
from .results import Results
from .units import format_quantity

# Okabe-Ito, distinguishable for most colour-vision deficiencies
KIND_COLORS = ["#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#F0E442", "#999999"]
KIND_SHAPES = ["circle", "square", "diamond", "triangle", "hexagon", "star", "circle", "square"]

NODE_W = 230
LINE_H = 15
COL_GAP = 96
ROW_GAP = 30
MARGIN = 24

# parameters worth a line on the node, in the order shown
SHOWN_PARAMS = ("interarrival", "burst", "service_time", "duration", "delay", "period", "overhead", "capacity",
                "concurrency", "size", "failure", "timeout", "mode", "command", "url", "python")


@dataclass
class Node:
    name: str
    type: str
    comp: Component | None = None
    lines: list[tuple[str, str | None]] = field(default_factory=list)   # (text, distribution glyph name or None)
    kinds: list[str] = field(default_factory=list)
    group: str | None = None
    util: float | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    callouts: list[int] = field(default_factory=list)
    rank: int = 0
    order: int = 0
    x: float = 0.0
    y: float = 0.0
    w: float = NODE_W
    h: float = 60.0


@dataclass
class Edge:
    src: str
    sport: str
    dst: str
    dport: str
    flow: float | None = None
    approx: bool = False
    queue_mean: float | None = None
    queue_max: float | None = None
    capacity: int | None = None
    back: bool = False


@dataclass
class Graph:
    nodes: dict[str, Node]
    edges: list[Edge]
    kinds: list[str]
    callouts: list[dict[str, Any]]
    title: str
    measured: bool = False
    groups: dict[str, list[str]] = field(default_factory=dict)

    def kind_style(self, kind: str) -> tuple[str, str]:
        i = self.kinds.index(kind) if kind in self.kinds else len(self.kinds)
        return KIND_COLORS[i % len(KIND_COLORS)], KIND_SHAPES[i % len(KIND_SHAPES)]


# ---------------------------------------------------------------------------
# building the graph
# ---------------------------------------------------------------------------

def build_graph(model: Model, results: Results | dict | None = None, title: str | None = None) -> Graph:
    from . import analysis
    fresh = {n: c.clone() for n, c in model.components.items()}
    flat, conns = model._flatten(fresh)
    r = analysis._as_results(results) if results is not None else None
    stats = r.components if r is not None else {}
    nodes: dict[str, Node] = {}
    for full, comp in flat.items():
        if isinstance(comp, Composite):
            continue                       # composites are drawn as groups around their children
        n = Node(full, comp.type_name, comp)
        n.group = full.rsplit(".", 1)[0] if "." in full else None
        n.lines = _param_lines(comp)
        kind = comp.raw_values.get("kind") if comp.type_name in ("Source", "Poller") else None
        if isinstance(kind, str):
            n.kinds.append(kind)
        if full in stats:
            c = stats[full]
            n.stats = c
            n.util = c.get("utilization")
            if comp.type_name == "Sink":
                n.kinds.extend(k for k in (c.get("by_kind") or {}) if k not in n.kinds)
        nodes[full] = n
    edges = []
    for s_full, s_port, d_full, d_port, q in conns:
        if s_full not in nodes or d_full not in nodes:
            continue
        e = Edge(s_full, s_port, d_full, d_port, capacity=q.capacity)
        edges.append(e)
    kinds: list[str] = []
    for n in nodes.values():
        for k in n.kinds:
            if k not in kinds:
                kinds.append(k)
    if r is not None:
        for k in r.items:
            if k not in kinds:
                kinds.append(k)
    g = Graph(nodes, edges, kinds, [], title or model.name, measured=r is not None)
    for n in nodes.values():
        if n.group:
            g.groups.setdefault(n.group, []).append(n.name)
    if r is not None:
        _overlay_results(g, r)
    else:
        _static_callouts(g)
    return g


def _dist_name(v: Any) -> str | None:
    if isinstance(v, Distribution):
        return v.name
    if isinstance(v, dict) and "dist" in v:
        return str(v["dist"])
    return None


def _value_text(comp: Component, name: str, v: Any) -> str:
    spec = comp.param_specs.get(name)
    dim = spec.dimension if spec is not None else None
    if isinstance(v, Distribution):
        try:
            mean = v.mean()
        except Exception:  # pragma: no cover - a distribution without a closed-form mean
            mean = None
        extra = f", n={len(v.samples)}" if isinstance(v, Empirical) else ""
        if mean is None:
            return f"{v.name}{extra}"
        return f"{v.name} ~{_fmt(mean, dim)}{extra}"
    if hasattr(v, "source"):
        return f"expr {v.source}"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return _fmt(v, dim)
    if isinstance(v, list):
        return " ".join(str(x) for x in v)[:40]
    return str(v)[:40]


def _fmt(v: float, dim: str | None) -> str:
    if v is None:
        return "-"
    if dim in ("time", "data", "data_rate") and v is not None:
        try:
            return format_quantity(float(v), dim)
        except Exception:  # pragma: no cover
            pass
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def _param_lines(comp: Component) -> list[tuple[str, str | None]]:
    lines = []
    for name in SHOWN_PARAMS:
        if name not in comp.values or comp.values[name] is None:
            continue
        v = comp.values[name]
        # constants at their default (failure 0, capacity 1, timeout None) say nothing
        spec = comp.param_specs.get(name)
        base = getattr(v, "value", v)
        if spec is not None and spec.default is not None and not isinstance(v, Distribution) and base == spec.default:
            continue
        if name == "failure" and base == 0:
            continue
        text = f"{name}: {_value_text(comp, name, v)}"
        lines.append((text if len(text) <= 34 else text[:33] + "…", _dist_name(v)))
    if comp.type_name == "Pipeline":
        steps = comp.raw_values.get("steps") or []
        text = f"{len(steps)} steps: " + ", ".join(str(s.get("name", "?")) for s in steps)
        lines.insert(0, (text if len(text) <= 36 else text[:35] + "…", None))
    return lines[:4]


def _static_callouts(g: Graph) -> None:
    """Without results: things worth checking in the model itself."""
    for n in g.nodes.values():
        c = n.comp
        if c is None:
            continue
        if c.type_name == "ExternalCall":
            _callout(g, n, "real code", c.extra_stats.__self__._implementation() if hasattr(c, "_implementation") else "real implementation")
        if c.spec_name:
            _callout(g, n, "spec", f"built from spec {c.spec_name}" + (f" with overrides {sorted(c.spec_overrides)}" if c.spec_overrides else ""))
        prof = c.raw_values.get("profile") if c.type_name == "Source" else None
        if prof:
            _callout(g, n, "profile", "arrivals follow a 24-hour profile")
        if c.type_name == "Poller" and (c.raw_values.get("downtime") is not None):
            _callout(g, n, "outages", "has modelled downtime (uptime/downtime)")


def _callout(g: Graph, node: Node, kind: str, text: str, severity: str = "info") -> None:
    if len(g.callouts) >= 12:
        return
    idx = len(g.callouts) + 1
    g.callouts.append({"n": idx, "component": node.name, "kind": kind, "text": text, "severity": severity})
    node.callouts.append(idx)


def _overlay_results(g: Graph, r: Results) -> None:
    from . import analysis
    ranks = {b["component"]: i + 1 for i, b in enumerate(analysis.bottlenecks(r)[:3]) if b.get("utilization", 0) > 0.3}
    for name, rank in ranks.items():
        if name in g.nodes:
            g.nodes[name].stats["bottleneck_rank"] = rank
    incoming: dict[str, list[Edge]] = {}
    outgoing: dict[str, list[Edge]] = {}
    for e in g.edges:
        incoming.setdefault(e.dst, []).append(e)
        outgoing.setdefault(e.src, []).append(e)
    for e in g.edges:
        d = r.components.get(e.dst) or {}
        s = r.components.get(e.src) or {}
        if len(incoming.get(e.dst, [])) == 1 and d.get("in_count") is not None:
            e.flow = float(d["in_count"])
        elif s.get("out_count") is not None:
            e.flow = float(s["out_count"]) / max(1, len(outgoing.get(e.src, [])))
            e.approx = len(outgoing.get(e.src, [])) > 1
        q = d.get("queue_length") or {}
        if len(incoming.get(e.dst, [])) == 1 and q:
            e.queue_mean, e.queue_max = q.get("mean"), q.get("max")
    for issue in analysis.stability(r):
        n = g.nodes.get(issue.get("component"))
        if n is not None:
            _callout(g, n, issue.get("kind", "stability"), issue["message"], issue.get("severity", "warning"))
    for w in analysis.warnings(r):
        n = g.nodes.get(w.get("component"))
        if n is not None:
            _callout(g, n, w.get("kind", "warning"), w["message"], w.get("severity", "warning"))
    for name, rank in ranks.items():
        n = g.nodes.get(name)
        if n is not None and rank == 1:
            u = n.util or 0
            q = (n.stats.get("queue_length") or {}).get("mean")
            w95 = (n.stats.get("wait") or {}).get("p95")
            _callout(g, n, "bottleneck", f"busiest component: utilization {u:.0%}"
                     + (f", queue mean {q:.1f}" if q is not None else "")
                     + (f", wait p95 {format_quantity(w95, 'time')}" if w95 else ""), "warning" if u >= 0.8 else "info")
    if not ranks:
        # nothing is busy: latency comes from timers, so say what each poller costs
        for n in g.nodes.values():
            if n.type == "Poller" and (n.stats.get("batch_age") or {}).get("mean") is not None:
                ba = n.stats["batch_age"]
                _callout(g, n, "timer", f"no component is busy; items wait here for the next poll: mean "
                                        f"{format_quantity(ba['mean'], 'time')}, p95 {format_quantity(ba.get('p95') or 0, 'time')}")
    for n in g.nodes.values():
        c = n.stats
        if n.type == "ExternalCall" and c.get("implementation"):
            _callout(g, n, "real code", f"{c['implementation']}: {c.get('calls', 0)} calls, {c.get('failed', 0)} failed, "
                                        f"{c.get('errors', 0)} errors")
        if n.type == "Sink" and c.get("latency"):
            lat = c["latency"]
            if lat.get("mean") is not None:
                _callout(g, n, "latency", f"{c.get('completed', 0)} completed; latency mean "
                                          f"{format_quantity(lat['mean'], 'time')}, p95 {format_quantity(lat.get('p95') or 0, 'time')}")


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def layout(g: Graph) -> None:
    names = list(g.nodes)
    out: dict[str, list[str]] = {n: [] for n in names}
    for e in g.edges:
        out[e.src].append(e.dst)
    # break cycles: DFS, an edge to a node on the stack is a back edge
    state: dict[str, int] = {}
    back: set[tuple[str, str]] = set()

    def dfs(u: str):
        state[u] = 1
        for v in out[u]:
            if state.get(v) == 1:
                back.add((u, v))
            elif state.get(v) is None:
                dfs(v)
        state[u] = 2

    indeg = {n: 0 for n in names}
    for e in g.edges:
        indeg[e.dst] += 1
    for n in sorted(names, key=lambda n: (indeg[n] != 0, n)):
        if state.get(n) is None:
            dfs(n)
    for e in g.edges:
        e.back = (e.src, e.dst) in back
    fwd: dict[str, list[str]] = {n: [] for n in names}
    pred: dict[str, list[str]] = {n: [] for n in names}
    for e in g.edges:
        if not e.back:
            fwd[e.src].append(e.dst)
            pred[e.dst].append(e.src)
    # longest-path ranks
    rank: dict[str, int] = {}

    def depth(u: str) -> int:
        if u in rank:
            return rank[u]
        rank[u] = 0
        rank[u] = max((depth(p) + 1 for p in pred[u]), default=0)
        return rank[u]

    for n in names:
        depth(n)
    for n in names:
        g.nodes[n].rank = rank[n]
    # order within ranks by barycenter, a few sweeps
    layers: dict[int, list[str]] = {}
    for n in names:
        layers.setdefault(rank[n], []).append(n)
    for k in layers:
        layers[k].sort()
    pos = {n: i for k in layers for i, n in enumerate(layers[k])}
    for _ in range(4):
        for k in sorted(layers):
            def bary(n):
                ps = [pos[p] for p in pred[n]] or [pos[n]]
                return sum(ps) / len(ps)
            layers[k].sort(key=lambda n: (bary(n), n))
            pos.update({n: i for i, n in enumerate(layers[k])})
        for k in sorted(layers, reverse=True):
            def bary2(n):
                ss = [pos[s] for s in fwd[n]] or [pos[n]]
                return sum(ss) / len(ss)
            layers[k].sort(key=lambda n: (bary2(n), n))
            pos.update({n: i for i, n in enumerate(layers[k])})
    # keep group members together within a layer
    for k in layers:
        members = list(layers[k])            # a snapshot: a list being sorted is empty while sort() runs
        group_min = {}
        for m in members:
            grp = g.nodes[m].group
            if grp is not None:
                group_min[grp] = min(group_min.get(grp, pos[m]), pos[m])
        layers[k].sort(key=lambda n: (group_min.get(g.nodes[n].group, pos[n]), g.nodes[n].group or "", pos[n]))
    for k in layers:
        for i, n in enumerate(layers[k]):
            g.nodes[n].order = i
    # sizes and coordinates
    for n in g.nodes.values():
        n.h = 46 + LINE_H * max(1, len(n.lines)) + (16 if n.kinds else 0) + (14 if g.measured else 0)
    col_heights = {k: sum(g.nodes[n].h for n in layers[k]) + ROW_GAP * (len(layers[k]) - 1) for k in layers}
    total_h = max(col_heights.values()) if col_heights else 0
    for k in sorted(layers):
        y = MARGIN + 40 + (total_h - col_heights[k]) / 2
        for n in layers[k]:
            node = g.nodes[n]
            node.x = MARGIN + k * (NODE_W + COL_GAP)
            node.y = y
            y += node.h + ROW_GAP


# ---------------------------------------------------------------------------
# SVG
# ---------------------------------------------------------------------------

def util_color(u: float | None) -> str:
    if u is None:
        return "#eef2f6"
    if u >= 0.95:
        return "#e4572e"
    if u >= 0.8:
        return "#f6a04d"
    if u >= 0.5:
        return "#f3d250"
    return "#9bd09b"


def _esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _type_glyph(t: str, x: float, y: float) -> str:
    """A small type icon with its top-left at (x, y), 16px tall."""
    c = "#1f2d3d"
    if t == "Source":
        return f'<path d="M{x+2} {y+1} L{x+15} {y+8} L{x+2} {y+15} Z" fill="{c}"/>'
    if t == "Sink":
        return f'<rect x="{x+1}" y="{y+1}" width="14" height="14" fill="none" stroke="{c}" stroke-width="2"/><circle cx="{x+8}" cy="{y+8}" r="3" fill="{c}"/>'
    if t in ("Server", "ExternalCall"):
        g = f'<circle cx="{x+8}" cy="{y+8}" r="5" fill="none" stroke="{c}" stroke-width="2"/>'
        for a in range(0, 360, 60):
            dx, dy = math.cos(math.radians(a)), math.sin(math.radians(a))
            g += f'<line x1="{x+8+dx*6:.1f}" y1="{y+8+dy*6:.1f}" x2="{x+8+dx*8.5:.1f}" y2="{y+8+dy*8.5:.1f}" stroke="{c}" stroke-width="2"/>'
        if t == "ExternalCall":
            g += f'<text x="{x+19}" y="{y+13}" font-size="11" font-family="monospace" fill="{c}">&lt;/&gt;</text>'
        return g
    if t in ("Delay", "Poller"):
        g = f'<circle cx="{x+8}" cy="{y+8}" r="7" fill="none" stroke="{c}" stroke-width="2"/><path d="M{x+8} {y+4} L{x+8} {y+8} L{x+11} {y+10}" fill="none" stroke="{c}" stroke-width="2"/>'
        if t == "Poller":
            g += f'<path d="M{x+16} {y+2} l4 3 l-4 3" fill="none" stroke="{c}" stroke-width="1.5"/>'
        return g
    if t == "Queue":
        return "".join(f'<rect x="{x+1+i*5}" y="{y+4}" width="4" height="8" fill="{c}"/>' for i in range(3))
    if t in ("Batch", "Join", "Merge"):
        return f'<path d="M{x+1} {y+3} L{x+8} {y+8} L{x+1} {y+13} M{x+8} {y+8} L{x+15} {y+8}" fill="none" stroke="{c}" stroke-width="2"/>'
    if t in ("Unbatch", "Split", "FanOut"):
        return f'<path d="M{x+1} {y+8} L{x+8} {y+8} M{x+8} {y+8} L{x+15} {y+3} M{x+8} {y+8} L{x+15} {y+13}" fill="none" stroke="{c}" stroke-width="2"/>'
    if t == "Pipeline":
        return "".join(f'<rect x="{x+i*6}" y="{y+5}" width="4" height="6" fill="{c}"/>' for i in range(3)) + f'<line x1="{x}" y1="{y+8}" x2="{x+16}" y2="{y+8}" stroke="{c}" stroke-width="1"/>'
    return f'<rect x="{x+2}" y="{y+2}" width="12" height="12" rx="2" fill="none" stroke="{c}" stroke-width="2"/>'


def _dist_glyph(name: str | None, x: float, y: float) -> str:
    """A 26x12 sketch of the distribution's shape, baseline at y+12."""
    if not name:
        return ""
    c, w, h = "#4a5a6a", 26, 12
    base = y + h
    if name == "constant":
        return f'<line x1="{x+13}" y1="{base}" x2="{x+13}" y2="{y}" stroke="{c}" stroke-width="2"/>'
    if name == "uniform":
        return f'<rect x="{x+4}" y="{y+3}" width="18" height="9" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name == "exponential":
        return f'<path d="M{x+2} {y} Q{x+6} {base} {x+24} {base-1}" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name in ("normal",):
        return f'<path d="M{x} {base} C{x+9} {base} {x+9} {y} {x+13} {y} C{x+17} {y} {x+17} {base} {x+26} {base}" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name in ("lognormal", "gamma", "weibull", "erlang"):
        return f'<path d="M{x} {base} C{x+4} {base} {x+5} {y} {x+8} {y} C{x+12} {y} {x+14} {base-1} {x+26} {base}" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name == "triangular":
        return f'<path d="M{x+2} {base} L{x+10} {y} L{x+24} {base} Z" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name == "empirical":
        hs = [4, 9, 12, 7, 5, 3]
        return "".join(f'<rect x="{x+1+i*4}" y="{base-hh}" width="3.5" height="{hh}" fill="{c}"/>' for i, hh in enumerate(hs))
    if name == "choice":
        return "".join(f'<line x1="{x+4+i*8}" y1="{base}" x2="{x+4+i*8}" y2="{base-hh}" stroke="{c}" stroke-width="2"/>' for i, hh in enumerate((7, 12, 5)))
    if name == "scaled":
        return _dist_glyph("lognormal", x, y) + f'<text x="{x+18}" y="{y+6}" font-size="9" fill="{c}">x</text>'
    return f'<path d="M{x} {base} L{x+26} {y}" stroke="{c}" stroke-width="1.5"/>'


def _kind_icon(shape: str, color: str, cx: float, cy: float, r: float = 5) -> str:
    if shape == "circle":
        return f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{color}"/>'
    if shape == "square":
        return f'<rect x="{cx-r}" y="{cy-r}" width="{2*r}" height="{2*r}" fill="{color}"/>'
    if shape == "diamond":
        return f'<path d="M{cx} {cy-r} L{cx+r} {cy} L{cx} {cy+r} L{cx-r} {cy} Z" fill="{color}"/>'
    if shape == "triangle":
        return f'<path d="M{cx} {cy-r} L{cx+r} {cy+r} L{cx-r} {cy+r} Z" fill="{color}"/>'
    if shape == "hexagon":
        pts = " ".join(f"{cx + r*math.cos(math.radians(60*i)):.1f},{cy + r*math.sin(math.radians(60*i)):.1f}" for i in range(6))
        return f'<polygon points="{pts}" fill="{color}"/>'
    pts = []
    for i in range(10):
        rr = r if i % 2 == 0 else r / 2.2
        a = math.radians(-90 + 36 * i)
        pts.append(f"{cx + rr*math.cos(a):.1f},{cy + rr*math.sin(a):.1f}")
    return f'<polygon points="{" ".join(pts)}" fill="{color}"/>'


def _edge_path(e: Edge, g: Graph, back_index: int = 0) -> tuple[str, float, float]:
    a, b = g.nodes[e.src], g.nodes[e.dst]
    outs = sorted({x.sport for x in g.edges if x.src == e.src})
    ins = sorted({x.dport for x in g.edges if x.dst == e.dst})
    oy = a.y + a.h * (outs.index(e.sport) + 1) / (len(outs) + 1)
    iy = b.y + b.h * (ins.index(e.dport) + 1) / (len(ins) + 1)
    if not e.back:
        x1, x2 = a.x + a.w, b.x
        dx = max(40.0, (x2 - x1) / 2)
        path = f"M{x1:.1f} {oy:.1f} C{x1+dx:.1f} {oy:.1f} {x2-dx:.1f} {iy:.1f} {x2:.1f} {iy:.1f}"
        t = 0.38
        bx = (1-t)**3*x1 + 3*(1-t)**2*t*(x1+dx) + 3*(1-t)*t**2*(x2-dx) + t**3*x2
        by = (1-t)**3*oy + 3*(1-t)**2*t*oy + 3*(1-t)*t**2*iy + t**3*iy
        return path, bx, by - 7
    # back edge: leave from the right, loop under both nodes, enter from the left
    x1, x2 = a.x + a.w, b.x
    low = max(n.y + n.h for n in g.nodes.values()) + 24 + 16 * back_index
    path = (f"M{x1:.1f} {oy:.1f} C{x1+50:.1f} {oy:.1f} {x1+50:.1f} {low:.1f} {x1:.1f} {low:.1f} "
            f"L{x2:.1f} {low:.1f} C{x2-50:.1f} {low:.1f} {x2-50:.1f} {iy:.1f} {x2:.1f} {iy:.1f}")
    return path, (x1 + x2) / 2, low - 6


def render_svg(model: Model, results: Results | dict | None = None, title: str | None = None,
               graph: Graph | None = None, for_animation: bool = False) -> str:
    g = graph or build_graph(model, results, title)
    if graph is None:
        layout(g)
    width = max((n.x + n.w for n in g.nodes.values()), default=200) + MARGIN
    body_h = max((n.y + n.h for n in g.nodes.values()), default=100) + 40 + 16 * sum(1 for e in g.edges if e.back)
    legend_lines = 2 + (1 if g.kinds else 0) + (len(g.callouts) if g.callouts else 0)
    height = body_h + 40 + legend_lines * 18 + 20
    width = max(width, 640)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" viewBox="0 0 {width:.0f} {height:.0f}" '
             f'font-family="Inter, Helvetica, Arial, sans-serif" font-size="12">',
             '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="11" markerHeight="11" '
             'markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 Z" fill="#5b6b7b"/></marker>'
             '<marker id="arrow-back" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="11" markerHeight="11" '
             'markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 Z" fill="#b08a2e"/></marker></defs>',
             f'<rect width="100%" height="100%" fill="#ffffff"/>',
             f'<text x="{MARGIN}" y="{MARGIN + 6}" font-size="17" font-weight="600" fill="#1f2d3d">{_esc(g.title)}</text>']
    sub = "components colored by utilization; edge width by flow; numbered notes below" if g.measured else \
          "model structure (run it and pass the results for utilization, queues and bottlenecks)"
    parts.append(f'<text x="{MARGIN}" y="{MARGIN + 22}" fill="#6b7a89">{_esc(sub)}</text>')
    # groups (composites)
    for grp, members in g.groups.items():
        xs = [g.nodes[m].x for m in members]; ys = [g.nodes[m].y for m in members]
        xe = [g.nodes[m].x + g.nodes[m].w for m in members]; ye = [g.nodes[m].y + g.nodes[m].h for m in members]
        parts.append(f'<rect x="{min(xs)-12}" y="{min(ys)-22}" width="{max(xe)-min(xs)+24}" height="{max(ye)-min(ys)+32}" rx="8" '
                     f'fill="#f7f9fb" stroke="#b9c4cf" stroke-dasharray="5 4"/>'
                     f'<text x="{min(xs)-4}" y="{min(ys)-8}" fill="#6b7a89" font-size="11">{_esc(grp)} (composite)</text>')
    # edges
    flows = [e.flow for e in g.edges if e.flow]
    fmax = max(flows) if flows else 1.0
    back_i = 0
    for e in g.edges:
        path, lx, ly = _edge_path(e, g, back_i)
        back_i += 1 if e.back else 0
        sw = 1.4 if not e.flow else 1.4 + 2.6 * (e.flow / fmax)
        color = "#b08a2e" if e.back else "#5b6b7b"
        marker = "arrow-back" if e.back else "arrow"
        dash = ' stroke-dasharray="6 4"' if e.back else ""
        parts.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="{sw:.1f}" marker-end="url(#{marker})"{dash} '
                     f'data-edge="{_esc(e.src)}|{_esc(e.dst)}"/>')
        labels = []
        if e.sport not in ("out",) or e.dport not in ("in",):
            labels.append(f"{e.sport} → {e.dport}" if e.sport != "out" else f"→ {e.dport}" if e.dport != "in" else e.sport)
        if e.flow is not None:
            labels.append(f"{'≈' if e.approx else ''}{e.flow:.0f}")
        if e.queue_mean is not None and (e.queue_mean > 0.05 or (e.queue_max or 0) > 1):
            labels.append(f"queue {e.queue_mean:.1f} avg, {e.queue_max:.0f} max")
        if e.capacity is not None:
            labels.append(f"cap {e.capacity}")
        if labels:
            text = "; ".join(labels)
            tw = 5.6 * len(text) + 6
            parts.append(f'<rect x="{lx - tw/2:.1f}" y="{ly - 10:.1f}" width="{tw:.1f}" height="13" fill="#ffffff" fill-opacity="0.85" rx="2"/>'
                         f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="middle" fill="#4a5a6a" font-size="10.5">{_esc(text)}</text>')
    # nodes
    for n in g.nodes.values():
        fill = util_color(n.util) if g.measured else "#f3f6f9"
        rank = n.stats.get("bottleneck_rank")
        stroke = "#c0392b" if rank == 1 else "#1f2d3d"
        swidth = 3 if rank else 1.2
        parts.append(f'<g data-node="{_esc(n.name)}"><rect x="{n.x}" y="{n.y}" width="{n.w}" height="{n.h}" rx="7" fill="{fill}" '
                     f'stroke="{stroke}" stroke-width="{swidth}"/>')
        parts.append(_type_glyph(n.type, n.x + 8, n.y + 7))
        tx = n.x + 30 + (20 if n.type == "ExternalCall" else 0)
        short = n.name.split(".")[-1]
        parts.append(f'<text x="{tx}" y="{n.y + 19}" font-weight="600" fill="#1f2d3d">{_esc(short if len(short) <= 22 else short[:21] + "…")}</text>')
        parts.append(f'<text x="{n.x + n.w - 8}" y="{n.y + n.h - 6}" text-anchor="end" fill="#6b7a89" font-size="10">{_esc(n.type)}</text>')
        y = n.y + 36
        for text, dist in n.lines:
            parts.append(_dist_glyph(dist, n.x + 8, y - 10))
            parts.append(f'<text x="{n.x + (40 if dist else 10)}" y="{y}" fill="#2f3f4f" font-size="11">{_esc(text)}</text>')
            y += LINE_H
        if n.kinds:
            x = n.x + 10
            for k in n.kinds[:5]:
                color, shape = g.kind_style(k)
                parts.append(_kind_icon(shape, color, x + 5, y - 3))
                parts.append(f'<text x="{x + 14}" y="{y}" fill="#2f3f4f" font-size="10.5">{_esc(k)}</text>')
                x += 20 + 6.2 * len(k)
            y += 16
        if g.measured:
            bits = []
            if n.util is not None:
                bits.append(f"util {n.util:.0%}")
            w95 = (n.stats.get("wait") or {}).get("p95")
            if w95:
                bits.append(f"wait p95 {format_quantity(w95, 'time')}")
            if n.stats.get("in_count") is not None:
                bits.append(f"in {n.stats['in_count']}")
            if n.stats.get("dropped"):
                bits.append(f"dropped {n.stats['dropped']}")
            stat = " · ".join(bits)
            parts.append(f'<text x="{n.x + 10}" y="{y}" fill="#1f2d3d" font-size="10.5">{_esc(stat if len(stat) <= 30 else stat[:29] + "…")}</text>')
        if rank:
            parts.append(f'<circle cx="{n.x + n.w - 2}" cy="{n.y - 2}" r="10" fill="#c0392b"/>'
                         f'<text x="{n.x + n.w - 2}" y="{n.y + 2}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">#{rank}</text>')
        for i, cid in enumerate(n.callouts):
            cx = n.x - 2 + i * 20
            parts.append(f'<circle cx="{cx}" cy="{n.y + n.h + 1}" r="9" fill="#1f2d3d"/>'
                         f'<text x="{cx}" y="{n.y + n.h + 4.5}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">{cid}</text>')
        if for_animation:
            parts.append(f'<text class="anim-q" data-q="{_esc(n.name)}" x="{n.x + n.w - 8}" y="{n.y + 19}" text-anchor="end" fill="#c0392b" font-size="11" font-weight="700"></text>')
        parts.append('</g>')
    # legend and notes
    y = body_h + 30
    parts.append(f'<text x="{MARGIN}" y="{y}" font-weight="600" fill="#1f2d3d">Legend</text>')
    y += 18
    if g.measured:
        x = MARGIN
        for label, u in (("idle under 50%", 0.2), ("50-80%", 0.6), ("80-95%", 0.85), ("saturated", 0.97), ("no utilization", None)):
            parts.append(f'<rect x="{x}" y="{y-11}" width="14" height="14" rx="3" fill="{util_color(u)}" stroke="#1f2d3d" stroke-width="0.8"/>'
                         f'<text x="{x+19}" y="{y}" fill="#2f3f4f" font-size="11">{_esc(label)}</text>')
            x += 32 + 6.2 * len(label)
        parts.append(f'<text x="{x+10}" y="{y}" fill="#2f3f4f" font-size="11">#1 red border: busiest component; dashed amber edge: feedback (items going back upstream)</text>')
        y += 18
    else:
        parts.append(f'<text x="{MARGIN}" y="{y}" fill="#2f3f4f" font-size="11">dashed amber edge: feedback (items going back upstream); small sketches show each parameter\'s distribution shape</text>')
        y += 18
    if g.kinds:
        x = MARGIN
        parts.append(f'<text x="{x}" y="{y}" fill="#2f3f4f" font-size="11">item kinds:</text>')
        x += 70
        for k in g.kinds:
            color, shape = g.kind_style(k)
            parts.append(_kind_icon(shape, color, x + 5, y - 4))
            parts.append(f'<text x="{x + 14}" y="{y}" fill="#2f3f4f" font-size="11">{_esc(k)}</text>')
            x += 24 + 6.2 * len(k)
        y += 18
    if g.callouts:
        parts.append(f'<text x="{MARGIN}" y="{y}" font-weight="600" fill="#1f2d3d">Notes</text>')
        y += 18
        for c in g.callouts:
            color = {"error": "#c0392b", "warning": "#b36b00"}.get(c["severity"], "#1f2d3d")
            parts.append(f'<circle cx="{MARGIN + 8}" cy="{y - 4}" r="8" fill="#1f2d3d"/>'
                         f'<text x="{MARGIN + 8}" y="{y - 0.5}" text-anchor="middle" fill="#fff" font-size="9.5" font-weight="700">{c["n"]}</text>'
                         f'<text x="{MARGIN + 22}" y="{y}" fill="{color}" font-size="11">{_esc(c["component"])}: {_esc(c["text"][:150])}</text>')
            y += 18
    parts.append("</svg>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# DOT
# ---------------------------------------------------------------------------

def to_dot(model: Model, results: Results | dict | None = None) -> str:
    g = build_graph(model, results)
    lines = [f'digraph "{g.title}" {{', '  rankdir=LR; node [shape=box, style="rounded,filled", fontname="Helvetica"]; edge [fontname="Helvetica", fontsize=10];']
    def q(s): return '"' + str(s).replace('"', '\\"') + '"'
    def emit_node(n: Node, indent="  "):
        label = n.name.split(".")[-1] + f"\\n{n.type}"
        for text, _ in n.lines:
            label += "\\n" + text
        if g.measured and n.util is not None:
            label += f"\\nutil {n.util:.0%}"
        lines.append(f'{indent}{q(n.name)} [label={q(label)}, fillcolor={q(util_color(n.util) if g.measured else "#f3f6f9")}'
                     + (', penwidth=3, color="#c0392b"' if n.stats.get("bottleneck_rank") == 1 else "") + "];")
    for grp, members in g.groups.items():
        lines.append(f'  subgraph {q("cluster_" + grp)} {{ label={q(grp)}; style=dashed;')
        for m in members:
            emit_node(g.nodes[m], "    ")
        lines.append("  }")
    for n in g.nodes.values():
        if not n.group:
            emit_node(n)
    for e in g.edges:
        lbl = []
        if e.sport != "out" or e.dport != "in":
            lbl.append(f"{e.sport}→{e.dport}")
        if e.flow is not None:
            lbl.append(f"{e.flow:.0f}")
        if e.queue_mean is not None and e.queue_mean > 0.05:
            lbl.append(f"q {e.queue_mean:.1f}")
        attrs = [f"label={q(' '.join(lbl))}"] if lbl else []
        if e.flow is not None:
            attrs.append(f"penwidth={1 + 3 * e.flow / max((x.flow or 0) for x in g.edges):.2f}")
        if e.back:
            attrs.append('style=dashed, color="#b08a2e", constraint=false')
        lines.append(f"  {q(e.src)} -> {q(e.dst)}" + (f" [{', '.join(attrs)}]" if attrs else "") + ";")
    lines.append("}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# animation
# ---------------------------------------------------------------------------

ANIM_KINDS = ("create", "receive", "send", "complete", "fail", "drop", "release", "tick", "down", "up")
# components that take items in and do not send the same item on: the token ends there
ABSORBING_TYPES = ("Pipeline", "Batch", "Join", "Unbatch", "Sink")


def animation_html(model: Model, results: Results, title: str | None = None, max_rows: int = 40_000,
                   window: tuple[float, float] | None = None) -> str:
    """A self-contained HTML page: the diagram with items moving along the edges as the event log replays.

    Needs a run made with trace-level logging (`log_level="trace"`), which records every receive and send.
    """
    rows = results.event_log.rows() if results.event_log is not None else []
    events = []
    for row in rows:
        k = row.get("kind")
        if k not in ANIM_KINDS:
            continue
        t = row["time"]
        if window and not (window[0] <= t <= window[1]):
            continue
        ev = {"t": t, "k": k, "c": row.get("component"), "i": row.get("item")}
        if k == "send":
            ev["to"] = row.get("to")
        if k == "create":
            ev["kind"] = row.get("item_kind")
        events.append(ev)
        if len(events) >= max_rows:
            break
    if not any(e["k"] in ("receive", "send") for e in events):
        raise ValueError("the event log has no receive/send rows; run the model with log_level='trace' "
                         "(CLI: --log-level trace) so the animation has items to move")
    g = build_graph(model, results, title)
    layout(g)
    # an item's last event, when it is a receive at an absorbing component, is where its token ends
    last: dict[Any, int] = {}
    for i, e in enumerate(events):
        if e["i"] is not None:
            last[e["i"]] = i
    for i, e in enumerate(events):
        if e["k"] == "receive" and last.get(e["i"]) == i and e["c"] in g.nodes and g.nodes[e["c"]].type in ABSORBING_TYPES:
            e["end"] = 1
    svg = render_svg(model, results, title, graph=g, for_animation=True)
    nodes = {n.name: {"x": n.x, "y": n.y, "w": n.w, "h": n.h, "type": n.type,
                      "cap": (n.stats.get("capacity") if isinstance(n.stats.get("capacity"), (int, float)) else None)}
             for n in g.nodes.values()}
    kinds = {k: list(g.kind_style(k)) for k in g.kinds}
    t0 = events[0]["t"] if events else 0.0
    t1 = events[-1]["t"] if events else 1.0
    data = json.dumps({"nodes": nodes, "events": events, "kinds": kinds, "t0": t0, "t1": t1}, default=str)
    return _ANIM_TEMPLATE.replace("__TITLE__", _esc(title or g.title)).replace("__SVG__", svg).replace("__DATA__", data)


_ANIM_TEMPLATE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>__TITLE__</title>
<style>
 body{font-family:Inter,Helvetica,Arial,sans-serif;margin:0;background:#fff;color:#1f2d3d}
 #bar{display:flex;gap:14px;align-items:center;padding:10px 24px;border-bottom:1px solid #dde3e9;position:sticky;top:0;background:#fff;flex-wrap:wrap}
 #bar button{font:inherit;padding:4px 12px;border:1px solid #1f2d3d;border-radius:6px;background:#fff;cursor:pointer}
 #bar input[type=range]{width:220px}
 #clock{font-variant-numeric:tabular-nums;font-weight:600;min-width:120px}
 #wrap{overflow:auto;padding:8px 0}
 .token{pointer-events:none}
 #help{color:#6b7a89;font-size:12px}
</style></head>
<body>
<div id="bar">
 <button id="play">Play</button>
 <span id="clock">t = 0</span>
 <label>speed <input id="speed" type="range" min="0" max="6" step="0.05" value="2"> <span id="speedv"></span></label>
 <label>time <input id="scrub" type="range" min="0" max="1000" step="1" value="0"></label>
 <span id="help">tokens are items (shape and colour = kind); numbers in the node corner = waiting · in service; node fill darkens with items in service</span>
</div>
<div id="wrap">__SVG__</div>
<script>
const D = __DATA__;
const svg = document.querySelector('svg');
const NS = 'http://www.w3.org/2000/svg';
const layer = document.createElementNS(NS, 'g'); layer.setAttribute('id', 'tokens'); svg.appendChild(layer);
const nodes = D.nodes, events = D.events;
const qText = {}; svg.querySelectorAll('.anim-q').forEach(e => qText[e.dataset.q] = e);
const nodeRect = {}; svg.querySelectorAll('g[data-node]').forEach(gq => nodeRect[gq.dataset.node] = gq.querySelector('rect'));
const baseFill = {}; for (const k in nodeRect) baseFill[k] = nodeRect[k].getAttribute('fill');
let items = {};            // id -> {kind, el, node, state}
const kindOf = {};         // id -> kind, kept when a token leaves and comes back (unbatched members)
let waiting = {}, busy = {};
let idx = 0, t = D.t0, playing = false, last = null;
const speedEl = document.getElementById('speed'), speedV = document.getElementById('speedv');
const scrub = document.getElementById('scrub'), clock = document.getElementById('clock'), play = document.getElementById('play');
function speed(){ return Math.pow(10, parseFloat(speedEl.value)); }   // simulated seconds per real second
function fmt(s){ if (s >= 86400) return (s/86400).toFixed(2)+' d'; if (s >= 3600) return (s/3600).toFixed(2)+' h'; if (s >= 60) return (s/60).toFixed(1)+' min'; return s.toFixed(1)+' s'; }
function showSpeed(){ speedV.textContent = fmt(speed()) + ' per second'; }
speedEl.oninput = showSpeed; showSpeed();
function shape(kind, cx, cy){
  const st = D.kinds[kind] || ['#777', 'circle']; const col = st[0], sh = st[1]; const r = 5; let el;
  if (sh === 'circle'){ el = document.createElementNS(NS, 'circle'); el.setAttribute('r', r); el.setAttribute('cx', cx); el.setAttribute('cy', cy); }
  else if (sh === 'square'){ el = document.createElementNS(NS, 'rect'); el.setAttribute('width', 2*r); el.setAttribute('height', 2*r); el.setAttribute('x', cx-r); el.setAttribute('y', cy-r); }
  else { el = document.createElementNS(NS, 'polygon'); let pts = [];
    const n = sh === 'triangle' ? 3 : sh === 'diamond' ? 4 : sh === 'hexagon' ? 6 : 5;
    for (let i = 0; i < n; i++){ const a = -Math.PI/2 + i*2*Math.PI/n; pts.push((cx + r*Math.cos(a)).toFixed(1)+','+(cy + r*Math.sin(a)).toFixed(1)); }
    el.setAttribute('points', pts.join(' ')); el.dataset.cx = cx; el.dataset.cy = cy; }
  el.setAttribute('fill', col); el.setAttribute('stroke', '#1f2d3d'); el.setAttribute('stroke-width', '0.8'); el.classList.add('token');
  return el;
}
function place(el, x, y){ el.setAttribute('transform', 'translate(' + x + ',' + y + ')'); }
function slot(node, i, inService){ const n = nodes[node]; if (!n) return [0, 0];
  if (inService) return [n.x + n.w - 14 - (i % 6) * 10, n.y + 10 + Math.floor(i / 6) * 10];
  return [n.x - 10 - (i % 4) * 11, n.y + n.h / 2 - 12 + Math.floor(i / 4) * 11]; }
function relayout(){
  for (const node in nodes){ let w = 0, b = 0;
    for (const id in items){ const it = items[id]; if (it.node !== node) continue;
      if (it.state === 'wait'){ const p = slot(node, w++, false); place(it.el, p[0], p[1]); }
      else if (it.state === 'busy'){ const p = slot(node, b++, true); place(it.el, p[0], p[1]); } }
    waiting[node] = w; busy[node] = b;
    if (qText[node]) qText[node].textContent = (w || b) ? (w + ' · ' + b) : '';
    const r = nodeRect[node]; if (r){ const cap = nodes[node].cap || 1; const load = Math.min(1, b / cap);
      r.setAttribute('fill-opacity', (0.35 + 0.65 * load).toFixed(2)); } } }
function ensure(ev){ let it = items[ev.i]; if (!it){ it = {kind: ev.kind || kindOf[ev.i] || 'item', el: null, node: null, state: 'none'};
    it.el = shape(it.kind, 0, 0); layer.appendChild(it.el); items[ev.i] = it; } return it; }
function apply(ev){
  if (ev.i === null || ev.i === undefined){ return; }
  const it = ensure(ev);
  if (ev.k === 'create'){ if (ev.kind) { it.kind = ev.kind; kindOf[ev.i] = ev.kind; const el = shape(it.kind, 0, 0); layer.replaceChild(el, it.el); it.el = el; } it.node = ev.c; it.state = 'busy'; }
  else if (ev.k === 'send'){ it.node = ev.to; it.state = 'wait'; }
  else if (ev.k === 'receive'){ if (ev.end){ layer.removeChild(it.el); delete items[ev.i]; }
    else { it.node = ev.c; const ty = (nodes[ev.c] || {}).type; it.state = (ty === 'Batch' || ty === 'Join') ? 'wait' : 'busy'; } }
  else if (ev.k === 'release'){ it.node = ev.c; it.state = 'busy'; }
  else if (ev.k === 'fail'){ it.el.setAttribute('stroke', '#c0392b'); it.el.setAttribute('stroke-width', '2'); }
  else if (ev.k === 'complete' || ev.k === 'drop'){ layer.removeChild(it.el); delete items[ev.i]; }
}
function reset(){ for (const id in items) layer.removeChild(items[id].el); items = {}; idx = 0; }
function seek(target){ if (target < t){ reset(); t = D.t0; }
  while (idx < events.length && events[idx].t <= target){ apply(events[idx]); idx++; }
  t = target; relayout(); clock.textContent = 't = ' + fmt(t - D.t0); scrub.value = Math.round(1000 * (t - D.t0) / Math.max(1e-9, D.t1 - D.t0)); }
function frame(now){ if (!playing) return; if (last !== null){ const dt = (now - last) / 1000; seek(Math.min(D.t1, t + dt * speed())); if (t >= D.t1){ playing = false; play.textContent = 'Replay'; } } last = now; requestAnimationFrame(frame); }
play.onclick = () => { if (t >= D.t1){ seek(D.t0); } playing = !playing; play.textContent = playing ? 'Pause' : 'Play'; last = null; if (playing) requestAnimationFrame(frame); };
scrub.oninput = () => { playing = false; play.textContent = 'Play'; seek(D.t0 + (D.t1 - D.t0) * parseInt(scrub.value) / 1000); };
seek(D.t0);
</script>
</body></html>
"""
