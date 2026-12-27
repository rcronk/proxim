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

NODE_W = 270
LINE_H = 15
COL_GAP = 170
ROW_GAP = 30
BAND_GAP = 70          # between folded rows of columns
MARGIN = 24
MAX_LINE = 46

# parameters worth a line on the node, in the order shown (required parameters are always shown)
SHOWN_PARAMS = ("interarrival", "schedule", "burst", "service_time", "duration", "delay", "period", "overhead",
                "rate", "work", "max_users", "capacity", "concurrency", "size", "timeout", "failure", "mode",
                "policy", "attr", "weights", "default", "uptime", "downtime", "command", "url", "python", "device", "kind")
HIDDEN_PARAMS = ("steps", "outputs", "rules", "profile", "start", "first_at_start", "priority", "keep_items",
                 "max_jobs", "preempt", "preempt_mode", "load_factor", "speed", "resource", "work_from", "fn",
                 "per_item", "env", "cwd", "record", "on_error", "timing", "attrs")


@dataclass
class Node:
    name: str
    type: str
    comp: Component | None = None
    lines: list[tuple[str, str | None]] = field(default_factory=list)   # (text, distribution glyph name or None)
    kinds: list[str] = field(default_factory=list)
    group: str | None = None
    spec: str | None = None
    resource: str | None = None
    steps: list[dict] = field(default_factory=list)                     # pipeline steps for the mini DAG
    critical: list[str] = field(default_factory=list)
    util: float | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    callouts: list[int] = field(default_factory=list)
    rank: int = 0
    order: int = 0
    row: int = 0
    col: int = 0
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
    on_full: str = "block"
    back: bool = False
    lane: float | None = None      # y of the lane above its row, for a forward edge that would cross other nodes


@dataclass
class ResourceBox:
    name: str
    kind: str
    text: str
    holders: list[str]
    util: float | None = None
    rank: int | None = None
    x: float = 0.0
    y: float = 0.0
    w: float = 200.0
    h: float = 40.0


@dataclass
class Graph:
    nodes: dict[str, Node]
    edges: list[Edge]
    kinds: list[str]
    callouts: list[dict[str, Any]]
    title: str
    measured: bool = False
    groups: dict[str, list[str]] = field(default_factory=dict)
    resources: list[ResourceBox] = field(default_factory=list)
    levels: list[str] = field(default_factory=list)
    width: float = 0.0
    body_h: float = 0.0
    row_bottom: dict[int, float] = field(default_factory=dict)
    left: float = MARGIN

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
        n.spec = comp.spec_name
        res = comp.raw_values.get("resource")
        n.resource = res if isinstance(res, str) else None
        n.lines = _param_lines(comp)
        kind = comp.raw_values.get("kind")
        if isinstance(kind, str):
            n.kinds.append(kind)
        n.kinds += [str(k) for k in (comp.raw_values.get("kinds") or {})]
        if comp.type_name == "Pipeline":
            n.steps = [dict(s) for s in (comp.raw_values.get("steps") or []) if isinstance(s, dict)]
            if "step" not in n.kinds:
                n.kinds.append("step")
        if full in stats:
            c = stats[full]
            n.stats = c
            n.util = c.get("utilization")
            if comp.type_name == "Sink":
                n.kinds.extend(k for k in (c.get("by_kind") or {}) if k not in n.kinds)
            if comp.type_name == "Pipeline":
                n.critical = list(((c.get("critical_path") or {}).get("most_common")) or [])
        nodes[full] = n
    edges = []
    for s_full, s_port, d_full, d_port, q in conns:
        if s_full not in nodes or d_full not in nodes:
            continue
        edges.append(Edge(s_full, s_port, d_full, d_port, capacity=q.capacity, on_full=q.on_full))
    kinds: list[str] = []
    for n in nodes.values():
        for k in n.kinds:
            if k not in kinds:
                kinds.append(k)
    if r is not None:
        for k in r.items:
            if k not in kinds:
                kinds.append(k)
    shown = title or model.name
    if r is not None and getattr(r, "stop_reason", "") == "wall_time":
        # a run cut short by a limit on real time: the picture must say so, whoever sees only the file
        of = f" of {format_quantity(r.duration, 'time')}" if r.duration else ""
        shown += f" (run stopped early at t = {format_quantity(r.end_time, 'time')}{of})"
    g = Graph(nodes, edges, kinds, [], shown, measured=r is not None)
    for n in nodes.values():
        if n.group:
            g.groups.setdefault(n.group, []).append(n.name)
    for name, spec in model.resources.items():
        holders = [n.name for n in nodes.values() if n.resource == name]
        kind = spec.get("kind", "counted")
        if kind == "processor_sharing":
            text = f"processor sharing, rate {spec.get('rate')}" + (f", max {spec['max_users']} users" if spec.get("max_users") else "")
        elif kind == "exclusive" or spec.get("capacity", 1) == 1:
            text = "exclusive (one holder at a time)" + (", preemptive" if spec.get("preemptive") else "")
        else:
            text = f"counted, capacity {spec.get('capacity')}" + (", preemptive" if spec.get("preemptive") else "")
        rb = ResourceBox(name, kind, text, holders)
        if r is not None and name in r.resources:
            rb.util = r.resources[name].get("utilization")
        g.resources.append(rb)
    _structure_callouts(g, model, r)
    if r is not None:
        _overlay_results(g, r)
    else:
        _static_callouts(g)
    return g


def _rule_text(v: Any) -> str:
    if isinstance(v, dict) and "expr" in v:
        return str(v["expr"])
    if isinstance(v, dict) and "dist" in v:
        return f"{v['dist']} (drawn each time)"
    return str(v)


def _amount(v: Any) -> str:
    x = _num(v)
    if x is None:
        return str(v)
    return f"{x:,.0f}" if abs(x) >= 1000 else f"{x:.4g}"


def _structure_callouts(g: Graph, model: Model, r: Results | None) -> None:
    """What the boxes and arrows alone do not say: a resource held from one component to another,
    attributes a component writes, and the levels that build up."""
    measured = (r.levels if r is not None else None) or {}
    for n in g.nodes.values():
        c = n.comp
        if c is None:
            continue
        if c.type_name == "Seize" and n.resource:
            ends = [m.name for m in g.nodes.values() if m.type == "Release" and m.resource == n.resource]
            until = f"until {' or '.join(ends)} gives it back" if ends else "until a Sink (nothing releases it)"
            _callout(g, n, "held", f"an item waits here for a unit of {n.resource} and keeps it {until}")
        if c.type_name == "Take":
            amt = c.raw_values.get("amount")
            _callout(g, n, "takes", f"an item waits here until level {c.raw_values.get('level')} holds "
                                    f"{_rule_text(amt) if amt is not None else 1}, and takes it")
        rules = c.raw_values.get("set")
        if isinstance(rules, dict) and rules:
            _callout(g, n, "writes", "sets on each item: " + "; ".join(f"{k} = {_rule_text(v)}" for k, v in rules.items()))
        for pname in SHOWN_PARAMS:
            src = getattr(c.values.get(pname), "source", None)
            if isinstance(src, str) and len(f"{pname}: expr {src}") > MAX_LINE:
                _callout(g, n, "in full", f"{pname} = {src}")       # the box cuts a long expression short
        frules = c.raw_values.get("rules") if c.type_name == "FanOut" else None
        if isinstance(frules, list) and frules:
            said = "; ".join(f"to {x.get('to')} when {x.get('when')}" for x in frules if isinstance(x, dict))
            other = c.raw_values.get("default")
            _callout(g, n, "rules", f"goes {said}" + (f"; otherwise to {other}" if other else ""))
        adds = c.raw_values.get("add")
        if isinstance(adds, dict) and adds:
            _callout(g, n, "adds", "adds to level " + "; ".join(f"{k}: {_rule_text(v)}" for k, v in adds.items()))
    for name, start in (model.levels or {}).items():
        text = f"{name} starts at {_amount(start)}"
        if name in model.level_max:
            text += f", holds {_amount(model.level_max[name])}"
        ro, co = model.level_reorder.get(name), model.level_collect.get(name)
        if ro:
            text += (f", at {_amount(ro['at'])} or less " + (f"{_amount(ro['amount'])} more is ordered" if "amount" in ro
                     else f"it is filled to {_amount(ro['up_to'])}") + (f" ({ro['lead']} later)" if ro.get("lead") else ""))
        if co:
            text += (f", at {_amount(co['at'])} or more " + (f"{_amount(co['amount'])} is taken away" if "amount" in co
                     else f"it is taken down to {_amount(co['down_to'])}") + (f" ({co['lead']} later)" if co.get("lead") else ""))
        m = measured.get(name)
        if m and (m.get("final") != start or m.get("max") != start):
            text += f", ends at {_amount(m.get('final'))} (mean {_amount(m.get('mean'))}, max {_amount(m.get('max'))})"
        g.levels.append(text)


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
        if isinstance(v, Empirical):
            return f"empirical n={len(v.samples)}, mean {_fmt(mean, dim)}"
        try:
            sp = v.to_spec()
        except Exception:  # pragma: no cover
            sp = {}
        if v.name == "constant":
            return _fmt(mean, dim)
        if v.name in ("normal", "lognormal") and sp.get("std") is not None:
            return f"{v.name} {_fmt(mean, dim)} ±{_fmt(_num(sp['std']), dim)}"
        if v.name == "uniform":
            return f"uniform {_fmt(_num(sp.get('low')), dim)} to {_fmt(_num(sp.get('high')), dim)}"
        if v.name == "triangular":
            return f"triangular {_fmt(_num(sp.get('low')), dim)}/{_fmt(_num(sp.get('mode')), dim)}/{_fmt(_num(sp.get('high')), dim)}"
        if v.name == "scaled":
            return f"×{sp.get('factor'):.3g} scaled, mean {_fmt(mean, dim)}"
        return f"{v.name}, mean {_fmt(mean, dim)}" if mean is not None else v.name
    if hasattr(v, "source"):
        return f"expr {v.source}"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return _fmt(v, dim)
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return str(v)


def _num(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        from .units import to_base
        return float(to_base(v, "time"))
    except Exception:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None


def _fmt(v: Any, dim: str | None) -> str:
    if v is None:
        return "-"
    if dim in ("time", "data", "data_rate"):
        try:
            return format_quantity(float(v), dim)
        except Exception:  # pragma: no cover
            pass
    if isinstance(v, float):
        return f"{v:.4g}" if not v.is_integer() else str(int(v))
    return str(v)


def _clip(text: str, n: int = MAX_LINE) -> str:
    return text if len(text) <= n else text[:n - 1] + "…"


def _param_lines(comp: Component) -> list[tuple[str, str | None]]:
    lines = []
    order = [p for p in SHOWN_PARAMS if p in comp.param_specs] + \
            [p for p, s in comp.param_specs.items() if s.required and p not in SHOWN_PARAMS and p not in HIDDEN_PARAMS]
    replay = comp.values.get("replay") if comp.type_name == "Source" else None
    if replay is not None:
        total = sum(float(x.get("work") or 0) for x in getattr(comp, "_replay", []))
        lines.append((_clip(f"replay: {len(replay)} items" + (f", {format_quantity(total, 'time')} of work" if total else "")), None))
    for name in order:
        v = comp.values.get(name)
        if v is None or name in HIDDEN_PARAMS or (replay is not None and name == "interarrival"):
            continue
        spec = comp.param_specs.get(name)
        base = getattr(v, "value", v)
        if not isinstance(v, Distribution) or v.name == "constant":
            if spec is not None and spec.default is not None and base == spec.default:
                continue                   # a constant at its default says nothing
            if name in ("failure", "size", "overhead") and base == 0:
                continue
            if name == "kind" and comp.type_name == "Source":
                continue                   # shown as the item icon
        lines.append((_clip(f"{name}: {_value_text(comp, name, v)}"), _dist_name(v) if not isinstance(v, Distribution) or v.name != "constant" else None))
    if comp.raw_values.get("shifts"):
        from .components.availability import describe_shifts
        windows = describe_shifts(comp.raw_values["shifts"]).split("; ")
        shown = windows[0]
        for k, w in enumerate(windows[1:], 1):
            if len(f"shifts: {shown}; {w} (+{len(windows) - k - 1} more)") > MAX_LINE:
                shown += f" (+{len(windows) - k} more)"
                break
            shown += "; " + w
        lines.append((_clip(f"shifts: {shown}"), None))
    if comp.type_name == "Source" and comp.raw_values.get("profile"):
        prof = comp.raw_values["profile"]
        try:
            peak = max(range(len(prof)), key=lambda i: prof[i])
            if len(prof) == 168:
                lines.append((f"weekly profile, peak {'mon tue wed thu fri sat sun'.split()[peak // 24]} {peak % 24:02d}:00", None))
            else:
                lines.append((f"24 h profile, peak at {peak:02d}:00", None))
        except (TypeError, ValueError):
            lines.append(("24 h arrival profile", None))
    if comp.type_name == "Source" and comp.raw_values.get("replay_blocks") is not None:
        lines.append((_clip(f"in random blocks of {comp.raw_values['replay_blocks']}"), None))
    return lines[:6]


def _static_callouts(g: Graph) -> None:
    """Without results: the things in the model itself that a reader should know are modelled."""
    for n in g.nodes.values():
        c = n.comp
        if c is None:
            continue
        if c.type_name == "ExternalCall" and hasattr(c, "_implementation"):
            _callout(g, n, "real code", c._implementation())
        if c.type_name == "Poller" and c.raw_values.get("downtime") is not None:
            up, down = c.values.get("uptime"), c.values.get("downtime")
            _callout(g, n, "outages", f"goes down: up {_value_text(c, 'uptime', up)}, down {_value_text(c, 'downtime', down)}")
        if c.raw_values.get("shifts"):
            from .components.availability import describe_shifts
            hand = "paused until the next shift" if c.raw_values.get("off_shift") == "pause" else "finished first"
            _callout(g, n, "working hours", f"on duty {describe_shifts(c.raw_values['shifts'])} (xN: servers on that "
                                            f"shift); the job in hand at closing is {hand}")
        if c.type_name == "Server" and c.raw_values.get("uptime") is not None:
            wear = "working time" if c.raw_values.get("uptime_counts") == "busy" else "clock time"
            after = "starts again" if c.raw_values.get("on_breakdown") == "restart" else "carries on"
            _callout(g, n, "breakdowns", f"uptime counts {wear}; after a repair the job in hand {after}")
        if c.type_name == "Source" and c.raw_values.get("hours"):
            from .components.availability import describe_shifts
            _callout(g, n, "hours", f"arrivals only {describe_shifts(c.raw_values['hours'])}; interarrival is the gap while open")
        if c.type_name == "Source" and c.raw_values.get("schedule"):
            _callout(g, n, "schedule", f"fires at {', '.join(map(str, c.raw_values['schedule']))} daily")
    for rb in g.resources:
        if len(rb.holders) > 1:
            _callout(g, g.nodes[rb.holders[0]], "shared", f"{', '.join(rb.holders)} share resource {rb.name} ({rb.text})")


def _callout(g: Graph, node: Node, kind: str, text: str, severity: str = "info") -> None:
    if len(g.callouts) >= 14:
        return
    idx = len(g.callouts) + 1
    g.callouts.append({"n": idx, "component": node.name, "kind": kind, "text": text, "severity": severity})
    node.callouts.append(idx)


def _overlay_results(g: Graph, r: Results) -> None:
    from . import analysis
    ranks: dict[str, int] = {}
    for i, b in enumerate(analysis.bottlenecks(r)[:3]):
        u = b.get("utilization") or 0
        if (i == 0 and u > 0.3) or u >= 0.5:
            ranks[b["component"]] = i + 1
    for name, rank in ranks.items():
        if name in g.nodes:
            g.nodes[name].stats["bottleneck_rank"] = rank
        for rb in g.resources:
            if name == f"resources.{rb.name}" or name == rb.name:
                rb.rank = rank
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
        if rank != 1:
            continue
        n = g.nodes.get(name)
        if n is not None:
            u = n.util or 0
            q = (n.stats.get("queue_length") or {}).get("mean")
            w95 = (n.stats.get("wait") or {}).get("p95")
            _callout(g, n, "bottleneck", f"busiest component: utilization {u:.0%}"
                     + (f", queue mean {q:.1f}" if q is not None else "")
                     + (f", wait p95 {format_quantity(w95, 'time')}" if w95 else ""), "warning" if u >= 0.8 else "info")
        else:
            for rb in g.resources:
                if name in (f"resources.{rb.name}", rb.name) and rb.holders:
                    _callout(g, g.nodes[rb.holders[0]], "bottleneck",
                             f"the shared resource {rb.name} is the busiest thing in the run (utilization "
                             f"{(rb.util or 0):.0%}); held by {', '.join(rb.holders)}", "warning")
    if not ranks:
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
        if n.type == "Sink":
            by_kind = c.get("latency_by_kind") or {}
            if by_kind:
                for k, lat in by_kind.items():
                    if lat.get("mean") is not None:
                        _callout(g, n, "latency", f"{(c.get('by_kind') or {}).get(k, lat.get('count', 0))} {k}: latency mean "
                                                  f"{format_quantity(lat['mean'], 'time')}, p95 {format_quantity(lat.get('p95') or 0, 'time')}")
            elif (c.get("latency") or {}).get("mean") is not None:
                lat = c["latency"]
                _callout(g, n, "latency", f"{c.get('completed', 0)} completed; latency mean "
                                          f"{format_quantity(lat['mean'], 'time')}, p95 {format_quantity(lat.get('p95') or 0, 'time')}")
        if n.type == "Pipeline" and n.critical:
            _callout(g, n, "critical path", "most common critical path: " + " → ".join(n.critical))


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def layout(g: Graph, max_columns: int = 8) -> None:
    names = list(g.nodes)
    out: dict[str, list[str]] = {n: [] for n in names}
    for e in g.edges:
        out[e.src].append(e.dst)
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
    rank: dict[str, int] = {}

    def depth(u: str) -> int:
        if u in rank:
            return rank[u]
        rank[u] = 0
        rank[u] = max((depth(p) + 1 for p in pred[u]), default=0)
        return rank[u]

    for n in names:
        depth(n)
    # sinks go to the last column: the reader meets them after everything that feeds them
    if rank:
        last = max(rank.values())
        if any(g.nodes[n].type == "Sink" for n in names) and any(g.nodes[n].type != "Sink" and rank[n] == last for n in names):
            last += 1
        for n in names:
            if g.nodes[n].type == "Sink":
                rank[n] = last
        used = sorted(set(rank.values()))
        remap = {r: i for i, r in enumerate(used)}
        rank = {n: remap[r] for n, r in rank.items()}
    for n in names:
        g.nodes[n].rank = rank[n]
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
    for k in layers:
        members = list(layers[k])            # a snapshot: a list being sorted is empty while sort() runs
        group_min = {}
        for m in members:
            grp = g.nodes[m].group
            if grp is not None:
                group_min[grp] = min(group_min.get(grp, pos[m]), pos[m])
        layers[k].sort(key=lambda n: (group_min.get(g.nodes[n].group, pos[n]), g.nodes[n].group or "", pos[n]))
        for i, n in enumerate(layers[k]):
            g.nodes[n].order = i
    for n in g.nodes.values():
        n.h = 46 + LINE_H * max(1, len(n.lines)) + (16 if n.kinds else 0) + (14 if g.measured else 0) + (12 if n.spec else 0)
        if n.steps:
            n.h += _dag_height(n.steps) + 6
    # fold long chains into rows of at most max_columns columns
    ncols = max(1, min(max_columns, len(layers)))
    folded = len(layers) > ncols
    g.left = MARGIN + (50 if folded else 0)       # room for edges coming round into the next row
    y_top = MARGIN + 40
    for k in sorted(layers):
        for n in layers[k]:
            g.nodes[n].row, g.nodes[n].col = k // ncols, k % ncols
    nrows = (max(layers) // ncols + 1) if layers else 1
    y = y_top
    for row in range(nrows):
        cols = [k for k in sorted(layers) if k // ncols == row]
        col_heights = {k: sum(g.nodes[n].h for n in layers[k]) + ROW_GAP * (len(layers[k]) - 1) for k in cols}
        band_h = max(col_heights.values()) if col_heights else 0
        for k in cols:
            yy = y + (band_h - col_heights[k]) / 2
            for n in layers[k]:
                node = g.nodes[n]
                node.x = g.left + (k % ncols) * (NODE_W + COL_GAP)
                node.y = yy
                yy += node.h + ROW_GAP
        g.row_bottom[row] = y + band_h
        y += band_h + BAND_GAP
    _lift_crossing_edges(g, nrows)
    g.width = max((n.x + n.w for n in g.nodes.values()), default=200) + MARGIN + (60 if any(e.back for e in g.edges) else 0)
    bottom = max((n.y + n.h for n in g.nodes.values()), default=100)
    # resources in a row under the graph, each under the components that hold it
    if g.resources:
        ry = bottom + 44
        placed: list[ResourceBox] = []
        for rb in sorted(g.resources, key=lambda rb: sum(g.nodes[h].x for h in rb.holders if h in g.nodes) / max(1, len(rb.holders))):
            rb.w = max(200.0, 6.5 * len(f"{rb.name}: {rb.text}") + 30)
            centers = [g.nodes[h].x + g.nodes[h].w / 2 for h in rb.holders if h in g.nodes]
            cx = sum(centers) / len(centers) if centers else g.left + rb.w / 2
            x = max(g.left, min(cx - rb.w / 2, g.width - MARGIN - rb.w))
            if placed and x < placed[-1].x + placed[-1].w + 30:
                x = placed[-1].x + placed[-1].w + 30
            rb.x, rb.y, rb.h = x, ry, 40
            placed.append(rb)
        bottom = ry + 40
        g.width = max(g.width, max(rb.x + rb.w for rb in g.resources) + MARGIN)
    g.body_h = bottom + 30 + 16 * sum(1 for e in g.edges if e.back)


LANE_GAP = 14


def _ports_y(e: Edge, g: Graph) -> tuple[float, float]:
    a, b = g.nodes[e.src], g.nodes[e.dst]

    def mid(names: list[str]) -> float:
        return sum(g.nodes[n].y + g.nodes[n].h / 2 for n in names) / len(names)

    # ports go down the side in the order of what they connect to, so edges leaving for an upper node start
    # above those leaving for a lower one and do not cross (feedback ports last: their edges leave downwards)
    def order(ports: dict[str, list[Edge]], other) -> list[str]:
        return sorted(ports, key=lambda p: (all(x.back for x in ports[p]), mid([other(x) for x in ports[p]]), p))

    out_ports: dict[str, list[Edge]] = {}
    in_ports: dict[str, list[Edge]] = {}
    for x in g.edges:
        if x.src == e.src:
            out_ports.setdefault(x.sport, []).append(x)
        if x.dst == e.dst:
            in_ports.setdefault(x.dport, []).append(x)
    outs = order(out_ports, lambda x: x.dst)
    ins = order(in_ports, lambda x: x.src)
    return (a.y + a.h * (outs.index(e.sport) + 1) / (len(outs) + 1),
            b.y + b.h * (ins.index(e.dport) + 1) / (len(ins) + 1))


def _lift_crossing_edges(g: Graph, nrows: int) -> None:
    """A forward edge that passes over columns in its own row would be drawn through the nodes there (their text,
    their counters). Each such edge gets a lane above the row; the row and those below move down to make room."""
    for e in g.edges:
        e.lane = None
    for row in range(nrows):
        members = [n for n in g.nodes.values() if n.row == row]
        crossing = []
        for e in g.edges:
            a, b = g.nodes[e.src], g.nodes[e.dst]
            if e.back or a.row != row or b.row != row or b.col - a.col < 2:
                continue
            oy, iy = _ports_y(e, g)
            x1, x2 = a.x + a.w, b.x
            for n in members:
                if not (a.col < n.col < b.col):
                    continue
                # the curve runs between the two port heights; a node is in the way if it reaches into that band
                # anywhere along its width (the curve is monotonic in y, so the chord's span bounds it)
                lo, hi = min(oy, iy) - 6, max(oy, iy) + 6
                if n.y < hi and n.y + n.h > lo and x1 < n.x + n.w and x2 > n.x:
                    crossing.append(e)
                    break
        if not crossing:
            continue
        shift = LANE_GAP * len(crossing) + 6
        for n in g.nodes.values():
            if n.row >= row:
                n.y += shift
        for r in g.row_bottom:
            if r >= row:
                g.row_bottom[r] += shift
        top = min(n.y for n in members)
        # the longest edge takes the outermost lane, so lanes nest instead of crossing
        crossing.sort(key=lambda e: g.nodes[e.dst].col - g.nodes[e.src].col)
        for i, e in enumerate(crossing):
            e.lane = top - 10 - LANE_GAP * i


def _dag_columns(steps: list[dict]) -> list[list[dict]]:
    depth: dict[str, int] = {}
    by_name = {s.get("name"): s for s in steps}

    def d(name: str, seen=()) -> int:
        if name in depth:
            return depth[name]
        s = by_name.get(name) or {}
        depth[name] = 0
        depth[name] = max((d(p) + 1 for p in s.get("deps", []) if p in by_name and p not in seen), default=0)
        return depth[name]

    for s in steps:
        d(s.get("name", "?"))
    cols: dict[int, list[dict]] = {}
    for s in steps:
        cols.setdefault(depth[s.get("name", "?")], []).append(s)
    return [cols[k] for k in sorted(cols)]


def _dag_height(steps: list[dict]) -> float:
    cols = _dag_columns(steps)
    return 14 * max((len(c) for c in cols), default=1) + 4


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
    if t in ("Server", "ExternalCall", "ProcessorSharingServer", "TurnServer"):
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
    c, h = "#4a5a6a", 12
    base = y + h
    if name == "constant":
        return f'<line x1="{x+13}" y1="{base}" x2="{x+13}" y2="{y}" stroke="{c}" stroke-width="2"/>'
    if name == "uniform":
        return f'<rect x="{x+4}" y="{y+3}" width="18" height="9" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name == "exponential":
        return f'<path d="M{x+2} {y} Q{x+6} {base} {x+24} {base-1}" fill="none" stroke="{c}" stroke-width="1.5"/>'
    if name == "normal":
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
    oy, iy = _ports_y(e, g)
    x1, x2 = a.x + a.w, b.x
    if not e.back and e.lane is not None:
        # over the nodes in between: up into the lane above the row, along it, and down into the target
        c = 28.0
        path = (f"M{x1:.1f} {oy:.1f} C{x1+c:.1f} {oy:.1f} {x1+c:.1f} {e.lane:.1f} {x1+2*c:.1f} {e.lane:.1f} "
                f"L{x2-2*c:.1f} {e.lane:.1f} C{x2-c:.1f} {e.lane:.1f} {x2-c:.1f} {iy:.1f} {x2:.1f} {iy:.1f}")
        return path, (x1 + x2) / 2, e.lane
    if not e.back and x2 > x1:
        dx = max(40.0, (x2 - x1) / 2)
        path = f"M{x1:.1f} {oy:.1f} C{x1+dx:.1f} {oy:.1f} {x2-dx:.1f} {iy:.1f} {x2:.1f} {iy:.1f}"
        return path, (x1 + x2) / 2, (oy + iy) / 2
    if not e.back:
        # a forward edge to the next folded row: out to the right, down through the gap between the rows,
        # left along it, and in from the left margin
        low = g.row_bottom.get(a.row, a.y + a.h) + BAND_GAP / 2
        lx = max(MARGIN - 10, x2 - 34)
        path = (f"M{x1:.1f} {oy:.1f} C{x1+36:.1f} {oy:.1f} {x1+36:.1f} {low:.1f} {x1:.1f} {low:.1f} "
                f"L{lx+10:.1f} {low:.1f} C{lx-8:.1f} {low:.1f} {lx-8:.1f} {iy:.1f} {x2:.1f} {iy:.1f}")
        return path, (x1 + lx) / 2, low
    low = g.body_h - 16 * back_index - 10
    path = (f"M{x1:.1f} {oy:.1f} C{x1+50:.1f} {oy:.1f} {x1+50:.1f} {low:.1f} {x1:.1f} {low:.1f} "
            f"L{x2:.1f} {low:.1f} C{x2-50:.1f} {low:.1f} {x2-50:.1f} {iy:.1f} {x2:.1f} {iy:.1f}")
    return path, (x1 + x2) / 2, low


def _label_lines(e: Edge, g: Graph) -> list[str]:
    first = []
    if e.back:
        first.append(f"from {e.src.split('.')[-1]}")
    if e.sport != "out" or e.dport != "in":
        first.append(f"{e.sport} → {e.dport}" if e.sport != "out" else f"→ {e.dport}")
    if e.flow is not None:
        first.append(f"{'≈' if e.approx else ''}{e.flow:.0f} items")
    out = []
    if first:
        out.append(" · ".join(first))
    if e.queue_mean is not None and (e.queue_mean > 0.05 or (e.queue_max or 0) > 1):
        out.append(f"avg queue {e.queue_mean:.1f}, max {e.queue_max:.0f}")
    if e.capacity is not None:
        out.append(f"cap {e.capacity}" + (" (drops)" if e.on_full == "drop" else " (blocks)"))
    return out


def render_svg(model: Model, results: Results | dict | None = None, title: str | None = None,
               graph: Graph | None = None, for_animation: bool = False, max_columns: int = 8) -> str:
    g = graph or build_graph(model, results, title)
    if graph is None:
        layout(g, max_columns=max_columns)
    width = max(g.width, 640)
    body_h = g.body_h
    has_back = any(e.back for e in g.edges)
    has_dist = any(d for n in g.nodes.values() for _, d in n.lines)
    legend_lines = 2 + (1 if g.kinds else 0) + (len(g.callouts) if g.callouts else 0) + (1 if g.callouts else 0) + (len(g.levels) + 2) // 3
    height = body_h + 30 + legend_lines * 18 + 20
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" viewBox="0 0 {width:.0f} {height:.0f}" '
             f'font-family="Inter, Helvetica, Arial, sans-serif" font-size="12">',
             '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="11" markerHeight="11" '
             'markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 Z" fill="#5b6b7b"/></marker>'
             '<marker id="arrow-back" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="11" markerHeight="11" '
             'markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 Z" fill="#b08a2e"/></marker></defs>',
             '<rect width="100%" height="100%" fill="#ffffff"/>',
             f'<text x="{MARGIN}" y="{MARGIN + 6}" font-size="17" font-weight="600" fill="#1f2d3d">{_esc(g.title)}</text>']
    sub = "components colored by utilization; edge width by flow; numbered notes below" if g.measured else \
          "model structure (run it and pass the results for utilization, queues and bottlenecks)"
    parts.append(f'<text x="{MARGIN}" y="{MARGIN + 22}" fill="#6b7a89">{_esc(sub)}</text>')
    for grp, members in g.groups.items():
        xs = [g.nodes[m].x for m in members]; ys = [g.nodes[m].y for m in members]
        xe = [g.nodes[m].x + g.nodes[m].w for m in members]; ye = [g.nodes[m].y + g.nodes[m].h for m in members]
        parts.append(f'<rect x="{min(xs)-12}" y="{min(ys)-22}" width="{max(xe)-min(xs)+24}" height="{max(ye)-min(ys)+32}" rx="8" '
                     f'fill="#f7f9fb" stroke="#b9c4cf" stroke-dasharray="5 4"/>'
                     f'<text x="{min(xs)-4}" y="{min(ys)-8}" fill="#6b7a89" font-size="11">{_esc(grp)} (composite)</text>')
    # resource links (dotted) under everything else
    for rb in g.resources:
        for h in rb.holders:
            n = g.nodes.get(h)
            if n is None:
                continue
            parts.append(f'<path d="M{n.x + n.w/2:.1f} {n.y + n.h:.1f} C{n.x + n.w/2:.1f} {rb.y - 30:.1f} {rb.x + rb.w/2:.1f} {rb.y - 30:.1f} {rb.x + rb.w/2:.1f} {rb.y:.1f}" '
                         f'fill="none" stroke="#8a6d3b" stroke-width="1.2" stroke-dasharray="2 3"/>')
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
        lines = _label_lines(e, g)
        if lines:
            tw = max(5.6 * len(t) for t in lines) + 8
            top = ly - 7 - 6.5 * len(lines)
            parts.append(f'<rect x="{lx - tw/2:.1f}" y="{top:.1f}" width="{tw:.1f}" height="{13 * len(lines) + 2}" fill="#ffffff" fill-opacity="0.9" rx="2"/>')
            for i, t in enumerate(lines):
                parts.append(f'<text x="{lx:.1f}" y="{top + 11 + 13 * i:.1f}" text-anchor="middle" fill="#4a5a6a" font-size="10.5">{_esc(t)}</text>')
    for n in g.nodes.values():
        fill = util_color(n.util) if g.measured else "#f3f6f9"
        rank = n.stats.get("bottleneck_rank")
        stroke = "#c0392b" if rank == 1 else "#1f2d3d"
        swidth = 3 if rank else 1.2
        parts.append(f'<g data-node="{_esc(n.name)}"><rect x="{n.x}" y="{n.y}" width="{n.w}" height="{n.h}" rx="7" fill="{fill}" '
                     f'stroke="{stroke}" stroke-width="{swidth}"/>')
        parts.append(_type_glyph(n.type, n.x + 8, n.y + 7))
        tx = n.x + 30 + (20 if n.type == "ExternalCall" else 6 if n.type == "Poller" else 0)   # wider glyphs
        short = n.name.split(".")[-1]
        parts.append(f'<text x="{tx}" y="{n.y + 19}" font-weight="600" fill="#1f2d3d">{_esc(short if len(short) <= 24 else short[:23] + "…")}</text>')
        parts.append(f'<text x="{n.x + n.w - 8}" y="{n.y + n.h - 6}" text-anchor="end" fill="#6b7a89" font-size="10">{_esc(n.type)}</text>')
        y = n.y + 36
        if n.spec:
            parts.append(f'<text x="{n.x + 10}" y="{y - 4}" fill="#6b7a89" font-size="10">spec {_esc(n.spec)}</text>')
            y += 12
        for text, dist in n.lines:
            parts.append(_dist_glyph(dist, n.x + 8, y - 10))
            parts.append(f'<text x="{n.x + (40 if dist else 10)}" y="{y}" fill="#2f3f4f" font-size="11">{_esc(text)}</text>')
            y += LINE_H
        if n.steps:
            parts.append(_dag_svg(n, y - 10))
            y += _dag_height(n.steps) + 6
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
            parts.append(f'<text x="{n.x + 10}" y="{y}" fill="#1f2d3d" font-size="10.5">{_esc(_clip(stat, 32))}</text>')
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
    for rb in g.resources:
        fill = util_color(rb.util) if g.measured else "#fbf7ee"
        stroke = "#c0392b" if rb.rank == 1 else "#8a6d3b"
        parts.append(f'<g data-resource="{_esc(rb.name)}"><rect x="{rb.x}" y="{rb.y}" width="{rb.w}" height="{rb.h}" rx="20" fill="{fill}" '
                     f'stroke="{stroke}" stroke-width="{3 if rb.rank else 1.2}" stroke-dasharray="{"" if rb.rank else "4 3"}"/>')
        parts.append(f'<text x="{rb.x + 14}" y="{rb.y + 17}" font-weight="600" fill="#1f2d3d">{_esc(rb.name)} <tspan font-weight="400" fill="#6b7a89" font-size="10">resource</tspan></text>')
        util = f" · util {rb.util:.0%}" if rb.util is not None else ""
        parts.append(f'<text x="{rb.x + 14}" y="{rb.y + 32}" fill="#2f3f4f" font-size="10.5">{_esc(_clip(rb.text + util, 60))}</text>')
        if rb.rank:
            parts.append(f'<circle cx="{rb.x + rb.w - 2}" cy="{rb.y - 2}" r="10" fill="#c0392b"/>'
                         f'<text x="{rb.x + rb.w - 2}" y="{rb.y + 2}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">#{rb.rank}</text>')
        parts.append("</g>")
    # legend and notes
    y = body_h + 20
    parts.append(f'<text x="{MARGIN}" y="{y}" font-weight="600" fill="#1f2d3d">Legend</text>')
    y += 18
    bits = []
    if g.measured:
        x = MARGIN
        for label, u in (("idle under 50%", 0.2), ("50-80%", 0.6), ("80-95%", 0.85), ("saturated", 0.97), ("no utilization", None)):
            parts.append(f'<rect x="{x}" y="{y-11}" width="14" height="14" rx="3" fill="{util_color(u)}" stroke="#1f2d3d" stroke-width="0.8"/>'
                         f'<text x="{x+19}" y="{y}" fill="#2f3f4f" font-size="11">{_esc(label)}</text>')
            x += 32 + 6.2 * len(label)
        bits.append("#1 red border: busiest")
    else:
        x = MARGIN
    if has_back:
        bits.append("dashed amber edge: feedback (items going back upstream)")
    if has_dist:
        bits.append("sketches show each parameter's distribution shape")
    if g.resources:
        bits.append("dotted lines: shared resources and their holders")
    if bits:
        parts.append(f'<text x="{x + (10 if g.measured else 0)}" y="{y}" fill="#2f3f4f" font-size="11">{_esc("; ".join(bits))}</text>')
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
    for k in range(0, len(g.levels), 3):
        head = "levels (amounts that build up, read by expressions): " if k == 0 else ""
        parts.append(f'<text x="{MARGIN}" y="{y}" fill="#2f3f4f" font-size="11" data-levels="1">{_esc(head + "; ".join(g.levels[k:k + 3]))}</text>')
        y += 18
    if g.callouts:
        parts.append(f'<text x="{MARGIN}" y="{y}" font-weight="600" fill="#1f2d3d">Notes</text>')
        y += 18
        for c in g.callouts:
            color = {"error": "#c0392b", "warning": "#b36b00"}.get(c["severity"], "#1f2d3d")
            parts.append(f'<circle cx="{MARGIN + 8}" cy="{y - 4}" r="8" fill="#1f2d3d"/>'
                         f'<text x="{MARGIN + 8}" y="{y - 0.5}" text-anchor="middle" fill="#fff" font-size="9.5" font-weight="700">{c["n"]}</text>'
                         f'<text x="{MARGIN + 22}" y="{y}" fill="{color}" font-size="11">{_esc(c["component"])}: {_esc(c["text"][:160])}</text>')
            y += 18
    parts.append("</svg>")
    return "\n".join(parts)


def _dag_svg(n: Node, top: float) -> str:
    cols = _dag_columns(n.steps)
    ncol = len(cols)
    inner = n.w - 20
    cw = inner / ncol
    bw = min(cw - 8, 78)
    pos: dict[str, tuple[float, float]] = {}
    parts = []
    for ci, col in enumerate(cols):
        for ri, s in enumerate(col):
            name = str(s.get("name", "?"))
            x = n.x + 10 + ci * cw + (cw - bw) / 2
            y = top + ri * 14
            pos[name] = (x, y)
            crit = name in n.critical
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="11" rx="2" fill="{"#fde2dd" if crit else "#ffffff"}" '
                         f'stroke="{"#c0392b" if crit else "#7a8a9a"}" stroke-width="{1.4 if crit else 0.8}"/>')
            label = name if len(name) * 5 <= bw - 4 else name[:max(1, int((bw - 8) / 5))] + "…"
            parts.append(f'<text x="{x + bw/2:.1f}" y="{y + 8.5:.1f}" text-anchor="middle" font-size="8" fill="#1f2d3d">{_esc(label)}</text>')
    for col in cols:
        for s in col:
            name = str(s.get("name", "?"))
            for d in s.get("deps", []):
                if d in pos and name in pos:
                    (x1, y1), (x2, y2) = pos[d], pos[name]
                    parts.append(f'<line x1="{x1 + bw:.1f}" y1="{y1 + 5.5:.1f}" x2="{x2:.1f}" y2="{y2 + 5.5:.1f}" stroke="#7a8a9a" stroke-width="0.7"/>')
    return "".join(parts)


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
    for rb in g.resources:
        lines.append(f'  {q("resource:" + rb.name)} [label={q(rb.name + " (resource)\\n" + rb.text)}, shape=ellipse, style=dashed];')
        for h in rb.holders:
            lines.append(f'  {q(h)} -> {q("resource:" + rb.name)} [style=dotted, arrowhead=none, constraint=false];')
    fmax = max((x.flow or 0) for x in g.edges) if g.edges else 1
    for e in g.edges:
        lbl = _label_lines(e, g)
        attrs = [f"label={q(' / '.join(lbl))}"] if lbl else []
        if e.flow is not None and fmax:
            attrs.append(f"penwidth={1 + 3 * e.flow / fmax:.2f}")
        if e.back:
            attrs.append('style=dashed, color="#b08a2e", constraint=false')
        lines.append(f"  {q(e.src)} -> {q(e.dst)}" + (f" [{', '.join(attrs)}]" if attrs else "") + ";")
    lines.append("}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# animation
# ---------------------------------------------------------------------------

ANIM_KINDS = ("create", "receive", "send", "complete", "fail", "drop", "tick", "down", "up")
# components that take items in and do not send the same item on: the token ends there
ABSORBING_TYPES = ("Pipeline", "Batch", "Join", "Unbatch", "Sink")


class AnimationError(ValueError):
    pass


def _component_of(target: str | None, names: set[str]) -> str | None:
    """`send` rows name the destination port (`runners.in`, `stage.a.in`): strip the port."""
    if not target:
        return None
    if target in names:
        return target
    head = target.rsplit(".", 1)[0]
    return head if head in names else None



class EventStream:
    """Turns event-log rows into the compact events an animation replays, one row at a time, so a live view
    (VIS-7) can convert rows as the run logs them. The replay (`animation_events`) uses the same conversion."""

    def __init__(self, graph: Graph):
        self.names = set(graph.nodes)
        # kinds of items made inside the run (pipeline steps, batches, poller runs) come from their maker
        self.maker_kind: dict[str, str] = {}
        for n in graph.nodes.values():
            k = n.comp.raw_values.get("kind") if n.comp is not None else None
            if n.type == "Pipeline":
                k = "step"
            if isinstance(k, str) and n.type != "Source":
                self.maker_kind[n.name] = k
        self.absorbing = {name for name, n in graph.nodes.items() if n.type in ABSORBING_TYPES}
        self.pipelines = {name for name, n in graph.nodes.items() if n.type == "Pipeline"}
        self.seen: set = set()
        self.origin: dict[Any, str | None] = {}     # item id -> the component whose row first mentioned it

    def convert(self, row: dict, live: bool = False) -> dict | None:
        """The animation event for a log row, or None when the row plays no part. With `live`, a receive at an
        absorbing component ends the item at once, since a live view cannot know whether a later row will mention
        the item again (a replay marks only the item's last row); the one exception is a job arriving at a Pipeline,
        which the pipeline sends on when its steps are done, so only the pipeline's own steps end there."""
        k = row.get("kind")
        if k not in ANIM_KINDS:
            return None
        ev = {"t": row["time"], "k": k, "c": row.get("component"), "i": row.get("item")}
        if k == "send":
            ev["to"] = _component_of(row.get("to"), self.names)
        if k == "create":
            ev["kind"] = row.get("item_kind")
        i = ev["i"]
        if i is not None and i not in self.seen:
            self.seen.add(i)
            self.origin[i] = ev["c"]
            if k == "send" and ev["c"] in self.maker_kind:
                ev["kind"] = self.maker_kind[ev["c"]]
        if live and k == "receive" and ev["c"] in self.absorbing:
            if ev["c"] not in self.pipelines or self.origin.get(i) == ev["c"]:
                ev["end"] = 1
        return ev


class ItemStates:
    """Where every item in flight is (node, waiting or in service, kind), kept up to date from animation events,
    so a windowed replay or a viewer who joins a live run late can start with the right tokens in place."""

    def __init__(self, graph: Graph):
        self.types = {name: n.type for name, n in graph.nodes.items()}
        self.items: dict[Any, dict] = {}
        self.kinds: dict[Any, str] = {}

    def apply(self, e: dict) -> None:
        i = e["i"]
        if i is None:
            return
        if e.get("kind"):
            self.kinds[i] = e["kind"]
        k = e["k"]
        if k == "create":
            self.items[i] = {"node": e["c"], "state": "busy"}
        elif k == "send":
            self.items[i] = {"node": e["to"], "state": "wait"}
        elif k == "receive":
            if e.get("end"):
                self.items.pop(i, None)
            else:
                ty = self.types.get(e["c"], "")
                self.items[i] = {"node": e["c"], "state": "wait" if ty in ("Batch", "Join") else "busy"}
        elif k in ("complete", "drop"):
            self.items.pop(i, None)

    def snapshot(self) -> list[dict]:
        return [{"i": i, **st, "kind": self.kinds.get(i)} for i, st in self.items.items()]

    def __len__(self) -> int:
        return len(self.items)


def animation_events(model: Model, results: Results, max_rows: int = 40_000, window: tuple[float, float] | None = None,
                     graph: Graph | None = None) -> dict[str, Any]:
    """The event rows an animation replays, plus the state at the window start and coverage facts."""
    rows = results.event_log.rows() if results.event_log is not None else []
    if window is not None:
        if window[0] >= window[1]:
            raise AnimationError(f"the window must start before it ends (got {format_quantity(window[0], 'time')} "
                                 f"to {format_quantity(window[1], 'time')})")
        if window[0] < 0:
            raise AnimationError("the window cannot start before t = 0")
    if max_rows is not None and max_rows < 1:
        raise AnimationError("the event cap must be at least 1")
    g = graph or build_graph(model, results)
    names = set(g.nodes)
    if not any(r.get("kind") == "receive" for r in rows):
        raise AnimationError("the run's event log has no receive/send rows: the animation needs a run made with "
                             "trace-level logging (proxim diagram --duration runs one; a saved results JSON must come "
                             "from `proxim run --log-level trace --save`)")
    conv = EventStream(g)
    all_events = [ev for ev in (conv.convert(row) for row in rows) if ev is not None]
    last: dict[Any, int] = {}
    for i, e in enumerate(all_events):
        if e["i"] is not None:
            last[e["i"]] = i
    for i, e in enumerate(all_events):
        if e["k"] == "receive" and last.get(e["i"]) == i and e["c"] in g.nodes and g.nodes[e["c"]].type in ABSORBING_TYPES:
            e["end"] = 1
    run_t0 = all_events[0]["t"] if all_events else 0.0
    run_t1 = all_events[-1]["t"] if all_events else 0.0
    # the state at the window start, so a windowed replay opens with the right items in place
    before, inside = [], []
    for e in all_events:
        if window and e["t"] < window[0]:
            before.append(e)
        elif window and e["t"] > window[1]:
            break
        else:
            inside.append(e)
    state = ItemStates(g)
    for e in before:
        state.apply(e)
    initial = state.snapshot()
    events = inside[:max_rows]
    truncated = len(inside) > max_rows
    t0 = window[0] if window else (events[0]["t"] if events else run_t0)
    t1 = events[-1]["t"] if truncated and events else (window[1] if window else run_t1)
    if not events:
        lo, hi = window if window else (run_t0, run_t1)
        raise AnimationError(f"no events between {format_quantity(lo, 'time')} and {format_quantity(hi, 'time')}; the run's "
                             f"events span {format_quantity(run_t0, 'time')} to {format_quantity(run_t1, 'time')}")
    return {"events": events, "initial": initial, "t0": t0, "t1": t1,
            "run_t0": run_t0, "run_t1": run_t1, "truncated": truncated, "rows_in_window": len(inside),
            "coverage": (t1 - t0) / (run_t1 - run_t0) if run_t1 > run_t0 else 1.0}


def animation_html(model: Model, results: Results, title: str | None = None, max_rows: int = 40_000,
                   window: tuple[float, float] | None = None, stats: dict | None = None) -> str:
    """A self-contained HTML page: the diagram with items moving between components as the event log replays.

    Needs a run made with trace-level logging (`log_level="trace"`), which records every receive and send.
    `stats`, when given, receives what the page covers (rows, interval, truncation).
    """
    g = build_graph(model, results, title)
    layout(g)
    data = animation_events(model, results, max_rows, window, graph=g)
    if stats is not None:
        stats.update({k: data[k] for k in ("t0", "t1", "run_t0", "run_t1", "truncated", "rows_in_window", "coverage")})
        stats["rows_animated"] = len(data["events"])
    svg = render_svg(model, results, title, graph=g, for_animation=True)
    nodes = {n.name: {"x": n.x, "y": n.y, "w": n.w, "h": n.h, "type": n.type,
                      "cap": (n.stats.get("capacity") if isinstance(n.stats.get("capacity"), (int, float)) else None)}
             for n in g.nodes.values()}
    kinds = {k: list(g.kind_style(k)) for k in g.kinds}
    payload = json.dumps({"nodes": nodes, "events": data["events"], "initial": data["initial"], "kinds": kinds,
                          "t0": data["t0"], "t1": data["t1"], "run_t0": data["run_t0"], "run_t1": data["run_t1"]}, default=str)
    note = ""
    if data["truncated"]:
        note = (f"only the first {len(data['events'])} of {data['rows_in_window']} events are embedded "
                f"({data['coverage']:.1%} of the run); use --window to pick an interval or raise --max-events")
    return (_ANIM_TEMPLATE.replace("__TITLE__", _esc(title or g.title)).replace("__SVG__", svg)
            .replace("__DATA__", payload).replace("__NOTE__", _esc(note)))


def live_html(model: Model, title: str | None = None, graph: Graph | None = None, speed: float | None = None,
              duration: float | None = None) -> str:
    """The page a live view serves (VIS-7): the structural diagram with the same token layer as the replay, fed by
    a server-sent event stream at /events instead of an embedded log. `speed` is simulated seconds per wall second
    (None: unpaced) and `duration` the planned simulated length, both shown in the header."""
    g = graph
    if g is None:
        g = build_graph(model, None, title)
        layout(g)
    svg = render_svg(model, None, title, graph=g, for_animation=True)
    nodes = {n.name: {"x": n.x, "y": n.y, "w": n.w, "h": n.h, "type": n.type,
                      "cap": (n.stats.get("capacity") if isinstance(n.stats.get("capacity"), (int, float)) else None)}
             for n in g.nodes.values()}
    kinds = {k: list(g.kind_style(k)) for k in g.kinds}
    payload = json.dumps({"nodes": nodes, "kinds": kinds, "speed": speed, "duration": duration}, default=str)
    return (_LIVE_TEMPLATE.replace("__TITLE__", _esc(title or g.title)).replace("__SVG__", svg)
            .replace("__DATA__", payload).replace("__TOKENS__", _TOKEN_JS))


_ANIM_CSS = r"""
 body{font-family:Inter,Helvetica,Arial,sans-serif;margin:0;background:#fff;color:#1f2d3d}
 #bar{display:flex;gap:14px;align-items:center;padding:10px 24px;border-bottom:1px solid #dde3e9;position:sticky;top:0;background:#fff;flex-wrap:wrap}
 #bar button{font:inherit;padding:4px 12px;border:1px solid #1f2d3d;border-radius:6px;background:#fff;cursor:pointer}
 #bar input[type=range]{width:220px}
 #clock{font-variant-numeric:tabular-nums;font-weight:600;min-width:150px}
 #wrap{overflow:auto;padding:8px 0}
 .token{pointer-events:none;transition:none}
 #help,#note{color:#6b7a89;font-size:12px}
 #note{color:#b36b00}
"""

# the token layer shared by the replay page and the live page: expects `D.nodes` and `D.kinds`, and an <svg>
# drawn with for_animation=True (an .anim-q counter and a g[data-node] rect per component)
_TOKEN_JS = r"""
const svg = document.querySelector('svg');
const NS = 'http://www.w3.org/2000/svg';
const layer = document.createElementNS(NS, 'g'); layer.setAttribute('id', 'tokens'); svg.appendChild(layer);
const nodes = D.nodes;
const qText = {}; svg.querySelectorAll('.anim-q').forEach(e => qText[e.dataset.q] = e);
const nodeRect = {}; svg.querySelectorAll('g[data-node]').forEach(gq => nodeRect[gq.dataset.node] = gq.querySelector('rect'));
let items = {};            // id -> {kind, el, node, state, x, y, tx, ty}
const kindOf = {};         // id -> kind, kept when a token leaves and comes back (unbatched members)
function fmt(s){ const a = Math.abs(s);
  if (a >= 86400) return (s/86400).toFixed(2)+' d'; if (a >= 3600) return (s/3600).toFixed(2)+' h'; if (a >= 60) return (s/60).toFixed(1)+' min';
  if (a >= 1) return s.toFixed(1)+' s'; if (a >= 1e-3) return (s*1e3).toFixed(2)+' ms'; return (s*1e6).toFixed(1)+' µs'; }
function shape(kind){
  const st = D.kinds[kind] || ['#777777', 'circle']; const col = st[0], sh = st[1]; const r = 5; let el;
  if (sh === 'circle'){ el = document.createElementNS(NS, 'circle'); el.setAttribute('r', r); }
  else if (sh === 'square'){ el = document.createElementNS(NS, 'rect'); el.setAttribute('width', 2*r); el.setAttribute('height', 2*r); el.setAttribute('x', -r); el.setAttribute('y', -r); }
  else { el = document.createElementNS(NS, 'polygon'); let pts = [];
    const n = sh === 'triangle' ? 3 : sh === 'diamond' ? 4 : sh === 'hexagon' ? 6 : 5;
    for (let i = 0; i < n; i++){ const a = -Math.PI/2 + i*2*Math.PI/n; pts.push((r*Math.cos(a)).toFixed(1)+','+(r*Math.sin(a)).toFixed(1)); }
    el.setAttribute('points', pts.join(' ')); }
  el.setAttribute('fill', col); el.setAttribute('stroke', '#1f2d3d'); el.setAttribute('stroke-width', '0.8'); el.classList.add('token');
  return el;
}
function slot(node, i, inService){ const n = nodes[node]; if (!n) return null;
  // in-service tokens sit left of the corner counter ("12 · 34"), not on it
  if (inService) return [n.x + n.w - 60 - (i % 6) * 10, n.y + 14 + Math.floor(i / 6) * 10];
  return [n.x - 10 - (i % 4) * 11, n.y + n.h / 2 - 12 + Math.floor(i / 4) * 11]; }
function targets(){
  const waiting = {}, busy = {};
  for (const id in items){ const it = items[id]; if (!it.node) continue;
    let p = null;
    if (it.state === 'wait'){ waiting[it.node] = (waiting[it.node] || 0) + 1; p = slot(it.node, waiting[it.node] - 1, false); }
    else { busy[it.node] = (busy[it.node] || 0) + 1; p = slot(it.node, busy[it.node] - 1, true); }
    if (p){ it.tx = p[0]; it.ty = p[1]; if (it.x === undefined){ it.x = p[0]; it.y = p[1]; } } }
  for (const node in nodes){ const w = waiting[node] || 0, b = busy[node] || 0;
    if (qText[node]) qText[node].textContent = (w || b) ? (w + ' · ' + b) : '';
    const r = nodeRect[node]; if (r){ const cap = nodes[node].cap || 1; const load = Math.min(1, b / cap);
      r.setAttribute('fill-opacity', (0.35 + 0.65 * load).toFixed(2)); } } }
let drawnAt = null;
function draw(jump){
  // a token closes a quarter of the way to its place per 60th of a second, whatever the screen's refresh rate
  const now = performance.now(), dt = drawnAt === null ? 16.7 : Math.min(100, Math.max(0, now - drawnAt)); drawnAt = now;
  const k = 1 - Math.pow(0.75, dt / 16.7);
  for (const id in items){ const it = items[id]; if (it.tx === undefined) continue;
    if (jump){ it.x = it.tx; it.y = it.ty; } else { it.x += (it.tx - it.x) * k; it.y += (it.ty - it.y) * k; }
    it.el.setAttribute('transform', 'translate(' + it.x.toFixed(1) + ',' + it.y.toFixed(1) + ')'); } }
function ensure(ev){ let it = items[ev.i]; if (!it){ const kind = ev.kind || kindOf[ev.i] || 'item'; kindOf[ev.i] = kind;
    it = {kind: kind, el: shape(kind), node: null, state: 'none'}; layer.appendChild(it.el); items[ev.i] = it; } return it; }
function remove(id){ const it = items[id]; if (it){ layer.removeChild(it.el); delete items[id]; } }
function flash(node){ const r = nodeRect[node]; if (!r) return; r.setAttribute('stroke', '#0072B2'); r.setAttribute('stroke-width', '3');
  setTimeout(() => { r.setAttribute('stroke', '#1f2d3d'); r.setAttribute('stroke-width', '1.2'); }, 250); }
function apply(ev, visible){
  if (ev.i === null || ev.i === undefined){ if (ev.k === 'tick' && visible) flash(ev.c); return; }
  const it = ensure(ev);
  if (ev.k === 'create'){ it.node = ev.c; it.state = 'busy'; if (ev.kind && it.kind !== ev.kind){ it.kind = ev.kind; kindOf[ev.i] = ev.kind; const el = shape(ev.kind); layer.replaceChild(el, it.el); it.el = el; } }
  else if (ev.k === 'send'){ it.node = ev.to; it.state = 'wait'; }
  else if (ev.k === 'receive'){ if (ev.end){ remove(ev.i); }
    else { it.node = ev.c; const ty = (nodes[ev.c] || {}).type; it.state = (ty === 'Batch' || ty === 'Join') ? 'wait' : 'busy'; } }
  else if (ev.k === 'fail'){ it.el.setAttribute('stroke', '#c0392b'); it.el.setAttribute('stroke-width', '2'); }
  else if (ev.k === 'complete' || ev.k === 'drop'){ remove(ev.i); }
}
function clearItems(){ for (const id in items) layer.removeChild(items[id].el); items = {}; }
function placeInitial(list){ for (const st of list){ const it = ensure({i: st.i, kind: st.kind}); it.node = st.node; it.state = st.state; } }
"""

_ANIM_TEMPLATE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>__TITLE__</title>
<style>__CSS__</style></head>
<body>
<div id="bar">
 <button id="play">Play</button>
 <span id="clock">t = 0</span>
 <label>speed <input id="speed" type="range" min="0" max="1" step="0.005" value="0.5"> <span id="speedv"></span></label>
 <label>time <input id="scrub" type="range" min="0" max="1000" step="1" value="0"></label>
 <span id="help">tokens are items (shape and colour = kind); they wait to the left of a component and sit inside it while in service; the red number in a node's corner is waiting · in service</span>
 <span id="note">__NOTE__</span>
</div>
<div id="wrap">__SVG__</div>
<script>
const D = __DATA__;
__TOKENS__
const events = D.events;
let idx = 0, t = D.t0, playing = false, last = null;
const span = Math.max(1e-9, D.t1 - D.t0);
const speedEl = document.getElementById('speed'), speedV = document.getElementById('speedv');
const scrub = document.getElementById('scrub'), clock = document.getElementById('clock'), play = document.getElementById('play');
// slowest: the whole span in 20 minutes of real time; fastest: in 3 seconds
const sMin = span / 1200, sMax = span / 3;
function speed(){ return sMin * Math.pow(sMax / sMin, parseFloat(speedEl.value)); }   // simulated seconds per real second
function showSpeed(){ speedV.textContent = fmt(speed()) + ' per second'; }
speedEl.oninput = showSpeed; showSpeed();
function reset(){ clearItems(); idx = 0; placeInitial(D.initial); }
function seek(target, jump){ if (target < t){ reset(); t = D.t0; }
  while (idx < events.length && events[idx].t <= target){ apply(events[idx], playing); idx++; }
  t = target; targets(); draw(jump); clock.textContent = 't = ' + fmt(t);
  scrub.value = Math.round(1000 * (t - D.t0) / span); }
function frame(now){ if (!playing) return; if (last !== null){ const dt = (now - last) / 1000; seek(Math.min(D.t1, t + dt * speed()), false);
  if (t >= D.t1){ playing = false; play.textContent = 'Replay'; } } last = now; requestAnimationFrame(frame); }
play.onclick = () => { if (t >= D.t1){ seek(D.t0, true); } playing = !playing; play.textContent = playing ? 'Pause' : 'Play'; last = null; if (playing) requestAnimationFrame(frame); };
scrub.oninput = () => { playing = false; play.textContent = 'Play'; seek(D.t0 + span * parseInt(scrub.value) / 1000, true); };
reset(); seek(D.t0, true);
</script>
</body></html>
""".replace("__CSS__", _ANIM_CSS).replace("__TOKENS__", _TOKEN_JS)

_LIVE_TEMPLATE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>__TITLE__ (live)</title>
<style>__CSS__
 #live{font-weight:700;color:#fff;background:#c0392b;border-radius:4px;padding:2px 7px;font-size:12px;letter-spacing:.04em}
 #live.done{background:#2e7d32} #live.wait{background:#b36b00} #live.lost{background:#6b7a89}
 #prog{width:220px;height:8px;background:#eef2f6;border-radius:4px;overflow:hidden;display:inline-block;vertical-align:middle}
 #prog i{display:block;height:100%;width:0;background:#0072B2}
 #counts{font-variant-numeric:tabular-nums;color:#52606d;font-size:13px}
 #summary{padding:10px 24px;font-size:13px;color:#1f2d3d;border-bottom:1px solid #dde3e9;display:none;white-space:pre-wrap}
 #summary a{margin-right:12px}
</style></head>
<body>
<div id="bar">
 <span id="live" class="wait">WAITING</span>
 <span id="clock">t = 0</span>
 <span id="prog"><i id="progi"></i></span>
 <span id="counts"></span>
 <button id="pause">Pause view</button>
 <button id="stop">Stop run</button>
 <button id="colour" style="display:none">Colour by the run</button>
 <span id="help">tokens are items (shape and colour = kind); they wait to the left of a component and sit inside it while in service; the red number in a node's corner is waiting · in service</span>
 <span id="note"></span>
</div>
<div id="summary"></div>
<div id="wrap">__SVG__</div>
<script>
const D = __DATA__;
__TOKENS__
const clock = document.getElementById('clock'), badge = document.getElementById('live'), counts = document.getElementById('counts');
const progI = document.getElementById('progi'), note = document.getElementById('note'), summary = document.getElementById('summary');
const pauseBtn = document.getElementById('pause'), stopBtn = document.getElementById('stop'), colourBtn = document.getElementById('colour');
let t = 0, tBase = 0, tWall = null, paused = false, buffer = [], done = false, nEvents = 0, nDone = 0, dirty = false;
function setBadge(text, cls){ badge.textContent = text; badge.className = cls; }
function showTime(){ clock.textContent = 't = ' + fmt(t);
  if (D.duration){ progI.style.width = Math.min(100, 100 * t / D.duration).toFixed(1) + '%'; } }
function showCounts(){ counts.textContent = nEvents + ' events · ' + nDone + ' completed' +
  (D.speed ? ' · ' + (D.speed === 1 ? 'real time' : fmt(D.speed) + ' per second') : ' · unpaced'); }
function take(ev){
  if (ev.k === 'init'){ clearItems(); placeInitial(ev.initial); t = ev.t; setBadge('LIVE', ''); dirty = true; return; }
  if (ev.k === 'time'){ if (ev.t >= t) t = ev.t; tBase = ev.t; tWall = performance.now(); nEvents = ev.events; nDone = ev.completed; if (ev.state === 'waiting') setBadge('WAITING', 'wait'); else if (!done) setBadge('LIVE', ''); dirty = true; return; }
  if (ev.k === 'done'){ done = true; t = ev.t; nEvents = ev.events; nDone = ev.completed; setBadge('DONE', 'done'); stopBtn.disabled = true; if (stopBtn.textContent !== 'Stop run') stopBtn.textContent = 'Stopped';
    summary.style.display = 'block'; summary.textContent = ev.summary || ''; summary.insertAdjacentHTML('beforeend', '\n<a href="results.json">results.json</a> <a href="diagram.svg">diagram.svg</a> <a href="report.md">report.md</a>');
    colourBtn.style.display = ''; dirty = true; return; }
  if (ev.k === 'lost'){ setBadge('CONNECTION LOST', 'lost'); note.textContent = ev.text || ''; return; }
  apply(ev, true); if (ev.t > t) t = ev.t; nEvents++; dirty = true;
}
function frame(){
  if (!paused){ while (buffer.length) take(buffer.shift()); }
  // between clock updates a paced run's clock keeps moving: estimate it from the wall clock
  if (D.speed && !done && !paused && tWall !== null){ const est = tBase + (performance.now() - tWall) / 1000 * D.speed; if (est > t) t = est; }
  if (dirty){ targets(); dirty = false; }
  draw(false); showTime(); showCounts(); requestAnimationFrame(frame);
}
const es = new EventSource('events');
es.onmessage = e => { const ev = JSON.parse(e.data); if (paused) buffer.push(ev); else take(ev); };
es.onerror = () => { if (!done){ setBadge('CONNECTION LOST', 'lost'); note.textContent = 'the server is gone; what you see is the last state received'; } es.close(); };
pauseBtn.onclick = () => { paused = !paused; pauseBtn.textContent = paused ? 'Resume view (' + buffer.length + ' queued)' : 'Pause view'; };
setInterval(() => { if (paused) pauseBtn.textContent = 'Resume view (' + buffer.length + ' queued)'; }, 500);
stopBtn.onclick = () => { fetch('stop', {method: 'POST'}).catch(() => {}); stopBtn.disabled = true; stopBtn.textContent = 'Stopping…'; };
colourBtn.onclick = () => { fetch('diagram.svg').then(r => r.text()).then(txt => { const wrap = document.getElementById('wrap'); wrap.innerHTML = txt; colourBtn.style.display = 'none'; }).catch(() => {}); };
showCounts(); requestAnimationFrame(frame);
</script>
</body></html>
""".replace("__CSS__", _ANIM_CSS)
