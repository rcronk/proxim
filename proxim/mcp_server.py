"""MCP server (MCP-1..MCP-5): the agent-facing surface.

Session holds models, results, experiments and measurements by id and wraps the
Python API with JSON-friendly inputs and outputs and run bounds. build_server()
exposes every Session method as an MCP tool.
"""
from __future__ import annotations

import functools
import json
from .distributions import summarize_samples
import numpy as np
import yaml

from . import yamlio
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from . import analysis
from .components.base import registry
from .errors import ProximError, ModelError
from .experiments import (RunConfig, Scenario, ResultsStore, ExperimentResults, run_experiment, sweep as _sweep)
from .importers import (MeasurementRun, import_csv, import_github_actions, import_gitlab_ci, import_fio, import_blktrace, import_iperf3,
                        import_ping, propose_specs as _propose, fetch_github_actions, fetch_gitlab_ci)
from .model import Model, component_from_dict
from .optimize import optimize as _optimize
from .advise import advise as _advise
from .results import Results
from .specs import Spec, SpecError, default_library
from .units import to_base, UnitError
from .validation import (compare_to_measurements, calibrate as _calibrate, record_prediction as _record,
                         check_prediction as _check, calibration_history as _history)


class ToolError(ProximError, ValueError):
    """An MCP tool call failed; the message says what was wrong and what is allowed."""


@dataclass
class Limits:
    max_duration: float = 1e8          # simulated seconds per run
    max_replications: int = 50
    max_trials: int = 200
    max_events: int = 50_000_000
    max_wall_time: float = 600.0       # seconds per tool call
    max_components: int = 1000
    max_scenarios: int = 100


def _guard(fn):
    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        try:
            return fn(self, *a, **kw)
        except ToolError:
            raise
        except (ProximError, UnitError, KeyError, ValueError, TypeError) as e:
            raise ToolError(f"{type(e).__name__}: {e}") from None
    return wrapper


class Session:
    """The MCP tools as methods: one session holds models, results, experiments and measurements by id. Every
    public method is a tool and its docstring is the tool's description. Component types and their parameters:
    list_component_types (CLI: `proxim types -v`)."""

    def __init__(self, store_path: str | Path | None = None, limits: Limits | None = None):
        self.limits = limits or Limits()
        self.store = ResultsStore(store_path or Path.home() / ".proxim" / "results.sqlite")
        self.models: dict[str, Model] = {}
        self.results: dict[str, Results] = {}
        self.experiments: dict[str, ExperimentResults] = {}
        self.measurements: dict[str, MeasurementRun] = {}
        self.optimizations: dict[str, dict] = {}
        self.model_meta: dict[str, dict] = {}
        self.live_views: dict[str, dict] = {}
        self._counters: dict[str, int] = {}
        self.library = default_library()

    def _id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}{self._counters[prefix]}"

    def _register_model(self, m: Model, how: str, derived_from: str | None = None, name: str | None = None) -> str:
        mid = self._id("m")
        if name:
            m.name = name
        self.models[mid] = m
        self.model_meta[mid] = {"name": m.name, "derived_from": derived_from, "how": how}
        return mid

    def _model(self, model_id: str) -> Model:
        if model_id not in self.models:
            raise ToolError(f"unknown model_id {model_id!r}; known: {list(self.models)}")
        return self.models[model_id]

    def _results(self, result_id: str) -> Results:
        if result_id not in self.results:
            hint = "; that is a model: run it first and pass the result_id" if result_id in self.models else ""
            raise ToolError(f"unknown result_id {result_id!r}; known: {list(self.results)}{hint}")
        return self.results[result_id]

    def _measurement(self, mid: str) -> MeasurementRun:
        if mid not in self.measurements:
            raise ToolError(f"unknown measurement_id {mid!r}; known: {list(self.measurements)}")
        return self.measurements[mid]

    def _config(self, duration, warmup, items, max_events=None, model=None) -> RunConfig:
        if duration is None and items is None and not (model is not None and model.is_finite()):
            raise ToolError("give a duration (e.g. '8 h' or seconds) or an item count to stop the run"
                            + ("" if model is None else ": only a model whose every Source has a count or a replay "
                               "list, with no loop, runs to its end unasked"))
        dur = to_base(duration, "time") if duration is not None else None
        if dur is not None and dur > self.limits.max_duration:
            raise ToolError(f"duration {dur} s exceeds the limit of {self.limits.max_duration} s")
        me = min(max_events or self.limits.max_events, self.limits.max_events)
        return RunConfig(duration=dur, warmup=warmup or 0.0, items=items, max_events=me, wall_time=self.limits.max_wall_time,
                         log_level="warning")

    def _check_reps(self, replications: int, scenarios: int = 1):
        if replications < 1 or replications > self.limits.max_replications:
            raise ToolError(f"replications must be between 1 and {self.limits.max_replications}")
        if scenarios > self.limits.max_scenarios:
            raise ToolError(f"at most {self.limits.max_scenarios} scenarios per experiment")

    # -- discovery ------------------------------------------------------------
    @_guard
    def list_component_types(self) -> list[dict]:
        """Component types with their ports and parameters (dimension, kind, default, description)."""
        return registry.list_types()

    @_guard
    def list_specs(self, prefix: str | None = None, type: str | None = None, search: str | None = None) -> list[dict]:
        """Library specs (reviewable parameter sets with provenance). Filter by name prefix, component type or text."""
        specs = self.library.search(search) if search else self.library.list(type=type, prefix=prefix)
        return [{"name": s.name, "type": s.type, "description": s.description, "tags": s.tags,
                 "source": s.provenance.source} for s in specs]

    @_guard
    def get_spec(self, name: str) -> dict:
        """Full spec: parameters, fidelity models, provenance."""
        return self.library.resolve(name).to_dict()

    @_guard
    def create_spec(self, spec: dict, save: bool = True, overwrite: bool = False) -> dict:
        """Add a spec to the library (saved to the user library directory unless save=false)."""
        s = Spec.from_dict(spec)
        self.library.add(s, overwrite=overwrite, save=save)
        return s.to_dict()

    # -- models -------------------------------------------------------------
    @_guard
    def create_model(self, name: str, description: str = "") -> dict:   # noqa: D401
        """Create an empty model and return its model_id."""
        mid = self._id("m")
        self.models[mid] = Model(name, description)
        return {"model_id": mid, "name": name}

    @_guard
    def import_model(self, yaml_text: str, base_dir: str | None = None) -> dict:
        """Load a model from its YAML text. A model whose `library:` lists spec directories needs
        `base_dir` (the directory the paths are relative to, usually the YAML file's directory); use
        import_model_file for a file on disk. Specs are otherwise looked up in the built-in library,
        ~/.proxim/library and the PROXIM_LIBRARY directory."""
        try:
            m = Model.from_yaml(yaml_text, base_dir=base_dir)
        except ModelError as e:
            try:
                declared = (yamlio.load(yaml_text) or {}).get("library")
            except Exception:
                declared = None
            if declared and "no spec named" in str(e) and base_dir is None:
                raise ToolError(f"{e}. The model declares library: {declared}, which is relative to the model file; "
                                f"pass base_dir=<directory of the YAML file>, use import_model_file(path), or set "
                                f"PROXIM_LIBRARY") from None
            raise
        mid = self._register_model(m, "import")
        return {"model_id": mid, "name": m.name, "components": list(m.components), "problems": [p.to_dict() for p in m.validate()]}

    @_guard
    def import_model_file(self, path: str) -> dict:
        """Load a model YAML file; its `library:` directories resolve relative to the file."""
        p = Path(path)
        return self.import_model(p.read_text(encoding="utf-8"), base_dir=str(p.resolve().parent))

    @_guard
    def clone_model(self, model_id: str, name: str | None = None) -> dict:
        """Copy a model under a new id (and optionally a new name) so it can be changed independently."""
        m = Model.from_dict(self._model(model_id).to_dict())
        mid = self._register_model(m, "clone", derived_from=model_id, name=name)
        return {"model_id": mid, "name": m.name, "derived_from": model_id}

    @_guard
    def swap_component(self, model_id: str, component: str, implementation: dict, name: str | None = None) -> dict:
        """Software-in-the-loop: a new model in which `component` is replaced by a real implementation while
        everything else stays simulated. implementation is {command: [...] or "shell string"} (a process reading
        one JSON request per line on stdin, answering one JSON line on stdout; per_item: true for a process per
        item), {url: ...} (HTTP POST of the request JSON), {python: "module:function"}, or a full
        {type: ..., params: {...}} to put any component type there. Optional keys: timing (auto|wall|reported|model),
        duration, timeout, concurrency, record (CSV of every real call for import_measurements kind=csv),
        on_error (raise|fail). The request JSON is {component, seq, now, item: {id, kind, created, priority, size,
        attrs, path}}; the response may set attrs, duration, port, fail, drop, result. Connections are kept, so
        the real code gets the modelled component's inputs and its outputs flow on. Returns the new model_id."""
        m = self._model(model_id)
        if not isinstance(implementation, dict):
            raise ToolError("implementation must be a dict: {command: ...}, {url: ...}, {python: ...} or {type: ..., params: ...}")
        try:
            new = m.swap(component, implementation)
        except (ModelError, KeyError) as e:
            raise ToolError(str(e)) from None
        mid = self._register_model(new, f"swap:{component}", derived_from=model_id, name=name)
        impl = Model._find_component_dict(new.to_dict()["components"], component.split("."), component)
        return {"model_id": mid, "name": new.name, "derived_from": model_id, "component": component, "implementation": impl}

    @_guard
    def compare_swap(self, model_id: str, component: str, implementation: dict, replications: int = 3,
                     duration: Any = None, warmup: Any = 0, items: int | None = None, base_seed: int = 0,
                     metrics: list[str] | None = None, parallel: bool = True) -> dict:
        """Run the model with the component's stub ('model') and with the real implementation ('real') on the
        same seeds (see swap_component for `implementation`). Returns the component's own statistics under both
        (service time mean/percentiles with the stub's relative error), paired system-level comparisons, and the
        real code's call/failure/error counts. Use it to judge how far the stub is from the real code and whether
        the real code behaves inside the system; then import_measurements the `record` CSV and calibrate the stub."""
        from .sil import swap_comparison
        m = self._model(model_id)
        self._check_reps(replications, 2)
        cfg = self._config(duration, warmup, items, model=m)
        try:
            res = swap_comparison(m, component, implementation, cfg, replications, base_seed=base_seed, metrics=metrics,
                                  parallel=parallel)
        except (ModelError, KeyError) as e:
            raise ToolError(str(e)) from None
        exp = res.pop("experiment")
        eid = self._id("e")
        self.experiments[eid] = exp
        self.store.save_experiment(exp, m, label=eid)
        res["experiment_id"] = eid
        res["model_id"] = model_id
        if replications < 3:
            res["warnings"] = [f"replications={replications}: paired confidence intervals and p-values are unreliable below 3"]
        return res

    @_guard
    def export_model(self, model_id: str) -> dict:
        """The model as YAML (lossless)."""
        return {"model_id": model_id, "yaml": self._model(model_id).to_yaml()}

    @_guard
    def describe_model(self, model_id: str, full: bool = False) -> dict:
        """Components, connections, resources, parameters and validation problems of a model. Empirical
        sample lists are summarized as '<n values, min, median, max>' unless full=True."""
        m = self._model(model_id)
        d = m.to_dict()
        out = {"model_id": model_id, "name": m.name, "components": d["components"], "connections": d["connections"],
               "resources": d.get("resources", {}), "costs": d.get("costs"), "parameters": m.parameters(),
               "problems": [p.to_dict() for p in m.validate()], **self.model_meta.get(model_id, {})}
        return out if full else summarize_samples(out)

    @_guard
    def add_component(self, model_id: str, name: str, type: str | None = None, params: dict | None = None,
                      spec: str | None = None, fidelity: str | None = None) -> dict:
        """Add a component by type (see list_component_types) or from a library spec, with parameter values."""
        m = self._model(model_id)
        if len(m.components) >= self.limits.max_components:
            raise ToolError(f"model already has {self.limits.max_components} components")
        d: dict[str, Any] = {"name": name, "params": params or {}}
        if spec:
            d["spec"] = spec
        elif type:
            d["type"] = type
        else:
            raise ToolError("give a component type or a spec name")
        if fidelity:
            d["fidelity"] = fidelity
        from .model import _replay_from_file
        comp = component_from_dict(_replay_from_file(d, None))      # replay: {csv: ...} or {run: ...}, from the working directory
        m.add(comp)
        return {"model_id": model_id, "component": comp.to_dict(), "inputs": comp.input_names, "outputs": comp.output_names}

    @_guard
    def remove_component(self, model_id: str, name: str) -> dict:
        """Remove a component and its connections."""
        self._model(model_id).remove(name)
        return {"model_id": model_id, "removed": name}

    @_guard
    def add_resource(self, model_id: str, name: str, kind: str = "counted", capacity: int | None = None,
                     preemptive: bool = False, rate: Any = None, max_users: int | None = None) -> dict:
        """Add a shared resource: counted (N slots), exclusive, or processor_sharing (rate split among users)."""
        self._model(model_id).add_resource(name, kind=kind, capacity=capacity, preemptive=preemptive, rate=rate, max_users=max_users)
        return {"model_id": model_id, "resource": name, "spec": self._model(model_id).resources[name]}

    @_guard
    def set_costs(self, model_id: str, costs: dict | None) -> dict:
        """Say what the model's parts cost and its items are worth, so runs are priced (null removes it):
        {currency: "USD", components: {name: {per_hour, per_busy_hour, per_item}}, resources: {name: {...}},
        items: {kind: {value, holding_per_hour}}}. per_hour is paid per server for each hour it is provided (on
        shift, for a Server with shifts), per_busy_hour per server-hour spent serving, per_item per item served;
        value is earned per completed item, holding_per_hour paid per item per hour in the system. A run then
        carries `cost` (total, per_hour, per_item, net, ...), usable as a metric: cost.per_hour, cost.net_per_hour.
        One amount can be changed with set_parameter('costs.components.<name>.per_hour', 70)."""
        from . import costing
        m = self._model(model_id)
        new = costing.read(costs)
        flat, _ = m._flatten(m.components)
        shared = {full: c.values["resource"] for full, c in flat.items()
                  if "resource" in c.param_specs and c.values.get("resource")}
        problems = costing.check_names(new, flat, m.resources, shared)
        if problems:
            raise ToolError("; ".join(problems))
        m.costs = new
        return {"model_id": model_id, "costs": new}

    @_guard
    def connect(self, model_id: str, source: str, target: str, queue: dict | None = None) -> dict:
        """Connect 'component' or 'component.port' to another; optional queue {capacity, discipline, on_full}."""
        c = self._model(model_id).connect(source, target, queue)
        return {"model_id": model_id, "connection": c.to_dict()}

    @_guard
    def set_parameter(self, model_id: str, path: str, value: Any) -> dict:
        """Set '<component>.<param>', 'resources.<name>.<field>' or 'costs.<components|resources|items>.<name>.<amount>'.
        Value may be a number, unit string,
        {dist: ...}, {expr: ...} or {scale: f} to scale an existing distribution."""
        m = self._model(model_id)
        new = m.with_overrides({path: value})
        self.models[model_id] = new
        return {"model_id": model_id, "path": path, "value": value}

    @_guard
    def validate_model(self, model_id: str) -> dict:
        """Check the model: unconnected ports, unknown resources, queue conflicts."""
        problems = [p.to_dict() for p in self._model(model_id).validate()]
        return {"model_id": model_id, "valid": not any(p["severity"] == "error" for p in problems), "problems": problems}

    # -- running --------------------------------------------------------------
    @_guard
    def run(self, model_id: str, duration: Any = None, seed: int = 0, warmup: Any = 0, items: int | None = None,
            max_events: int | None = None) -> dict:
        """Run the model once. duration/warmup accept seconds or unit strings like '8 h', '30 min', '14 d', '2 w' (list_units).
        A fixed batch (every Source has a count or a replay list, no loop) needs neither duration nor items: it runs
        until the batch is done, and the summary's last_completion is its finishing time. Returns a result_id and summary."""
        m = self._model(model_id)
        cfg = self._config(duration, warmup, items, max_events, model=m)
        r = m.run(duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items, max_events=cfg.max_events,
                  wall_time=cfg.wall_time, log_level="warning", log_max_rows=10_000)
        rid = self._id("r")
        self.results[rid] = r
        return {"result_id": rid, "model_id": model_id, "summary": self._summary(r)}

    def _summary(self, r: Results) -> dict:
        d = {"stop_reason": r.stop_reason, "end_time": r.end_time, "last_completion": r.last_completion,
             "event_count": r.event_count,
             "wall_seconds": round(r.wall_seconds, 3), "throughput": r.throughput, "items": r.items,
             "bottlenecks": analysis.bottlenecks(r)[:5], "stability": analysis.stability(r)}
        real = {n: {k: c.get(k) for k in ("implementation", "calls", "failed", "dropped", "errors", "utilization", "timed_by")}
                | {"service": c.get("service"), "wall": c.get("wall")}
                for n, c in r.components.items() if c.get("type") == "ExternalCall"}
        if real:
            d["real_code"] = real
        if r.cost:
            d["cost"] = {k: r.cost.get(k) for k in ("currency", "total", "spend", "holding", "revenue", "net", "per_hour",
                                                    "net_per_hour", "per_item") if r.cost.get(k) is not None}
        warn = analysis.warnings(r)
        if warn:
            d["warnings"] = warn
        return d

    @_guard
    def get_results(self, result_id: str, section: str | None = None) -> dict:
        """Full results of a run, or one section: items, components, resources, wip."""
        d = self._results(result_id).to_dict(compact=True)
        if section:
            if section not in d:
                raise ToolError(f"unknown section {section!r}; sections: {list(d)}")
            return d[section]
        return d

    @_guard
    def get_metric(self, result_id: str, path: str) -> Any:
        """One value by dotted path, e.g. components.build.utilization or items.job.latency.p95."""
        return self._results(result_id).metric(path)

    @_guard
    def list_metrics(self, result_id: str) -> list[str]:
        """All numeric metric paths available in a result."""
        return sorted(self._results(result_id).metrics_flat())

    @_guard
    def analyze_bottlenecks(self, result_id: str) -> dict:
        """Components and resources ranked by utilization with queue and wait evidence, stability flags and
        the latency breakdown per item kind (which stages the end-to-end latency is spent in)."""
        r = self._results(result_id)
        return {"result_id": result_id, "bottlenecks": analysis.bottlenecks(r), "stability": analysis.stability(r),
                "latency_breakdown": analysis.latency_breakdown(r)}

    @_guard
    def critical_path(self, result_id: str) -> dict:
        """Critical path statistics for every Pipeline component in a result."""
        return {"result_id": result_id, "critical_path": analysis.critical_path(self._results(result_id))}

    @_guard
    def diagram(self, model_id: str, result_id: str | None = None, format: str = "svg", title: str | None = None,
                out: str | None = None, render: bool = False, layout: str | None = None, sketch: bool = False) -> dict:
        """Draw the model as a layered left-to-right diagram: SVG (default), Graphviz DOT, or a text format another
        tool renders or edits: `mermaid` (flowchart LR, for Markdown/GitHub/Notion), `d2` (D2 does its own layout),
        `excalidraw` (JSON scene with our positions, editable at excalidraw.com) or `drawio` (diagrams.net XML with our
        positions; edges carry flowAnimation). All carry the same names, parameter lines, utilization colours and
        numbered notes as the SVG (PNG is CLI-only). With format d2, `layout` (dagre or elk) and `sketch` are written
        into the text, and `render: true` draws it with a D2 engine installed on this machine (the d2 binary, the
        d2-svg command from `npm install -g @d2lang/d2`, or that package under PROXIM_D2_PACKAGE) and returns D2's
        SVG; the response names the engine, or the error says how to install one. Shared
        resources are drawn under the graph with dotted links to their holders; a Pipeline shows its step DAG. With a
        result_id the components are colored by utilization, the busiest get a red #1/#2/#3 badge, edges are weighted
        by flow and labelled with queue lengths, and numbered notes carry warnings, stability flags, the busiest
        component's evidence, real-code components, per-kind latencies and the pipeline's critical path. Item kinds
        have their own icon and colour; small sketches show each parameter's distribution shape. Use it to check
        that the model is the system you meant, and to show where it backs up. `out` writes the file and returns its
        path instead of the text (an SVG is tens of KB)."""
        from . import diagram as _dg, diagram_export as _dx
        m = self._model(model_id)
        r = self._results(result_id) if result_id else None
        if format not in ("svg", "dot") + _dx.FORMATS:
            raise ToolError(f"format must be one of svg, dot, {', '.join(_dx.FORMATS)} (use animate for a replay)")
        if (render or layout or sketch) and format != "d2":
            raise ToolError("render, layout and sketch apply to format d2 only")
        res = {"model_id": model_id, "result_id": result_id, "format": format}
        if format == "dot":
            text = _dg.to_dot(m, r)
        elif format == "d2":
            text = _dx.to_d2(m, r, title=title, layout=layout, sketch=sketch)
            if render:
                from .d2render import render_d2
                try:
                    text, engine = render_d2(text, layout=layout, sketch=sketch)
                except ProximError as e:
                    raise ToolError(str(e)) from None
                res.update({"format": "svg", "rendered_by": engine})
        elif format in _dx.FORMATS:
            text = getattr(_dx, "to_" + format)(m, r, title=title)
        else:
            text = _dg.render_svg(m, r, title=title)
        if format in _dx.OMITS and not render:
            res["omits"] = _dx.OMITS[format]
        if out:
            Path(out).write_text(text, encoding="utf-8")
            res.update({"path": str(Path(out).resolve()), "bytes": len(text)})
        else:
            res["content"] = text
        return res

    @_guard
    def animate(self, model_id: str, duration: Any = None, seed: int = 0, warmup: Any = 0, items: int | None = None,
                max_events: int = 40_000, out: str | None = None, title: str | None = None,
                window: list | None = None, format: str = "html", seconds: float = 30.0) -> dict:
        """Run the model with trace logging and return a replay of the run on the diagram: items are tokens (shape
        and colour by kind) that wait to the left of a component and sit inside it while in service. format `html`
        (default) is a self-contained page with play/pause, speed, a time scrubber and live queue counts; format
        `svg` is an SVG animated by SMIL with no script, playing once over `seconds` real seconds with a progress
        bar, for places that embed SVG but not HTML (no counters or scrubber). `out` writes the file (recommended:
        both embed every item's path, hundreds of KB) and returns its path; `window` [start, end] in seconds or
        unit strings replays one interval, opening with the items already in flight; max_events caps the rows used
        (the first N in the window) and the response says how much of the run that covers; the SVG animates at
        most 3000 items and says when it stopped early."""
        from . import diagram as _dg, diagram_export as _dx
        if format not in ("html", "svg"):
            raise ToolError("format must be html or svg")
        if format == "svg":
            try:
                seconds = _dx._check_seconds(seconds)
            except _dg.AnimationError as e:
                raise ToolError(str(e)) from None
        if max_events < 1:
            raise ToolError("max_events must be at least 1")
        m = self._model(model_id)
        cfg = self._config(duration, warmup, items, model=m)          # max_events caps the replay, not the run
        r = m.run(duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items, max_events=cfg.max_events,
                  wall_time=cfg.wall_time, log_level="trace", log_max_rows=None)
        rid = self._id("r")
        self.results[rid] = r
        win = None
        if window:
            if len(window) != 2:
                raise ToolError("window must be [start, end]")
            win = (float(to_base(window[0], "time")), float(to_base(window[1], "time")))
        stats: dict = {}
        try:
            if format == "svg":
                html_text = _dx.animated_svg(m, r, title=title, seconds=seconds, max_rows=max_events, window=win, stats=stats)
            else:
                html_text = _dg.animation_html(m, r, title=title, max_rows=max_events, window=win, stats=stats)
        except _dg.AnimationError as e:
            raise ToolError(str(e)) from None
        res = {"model_id": model_id, "result_id": rid, "format": format, "events": r.event_count, "rows_animated": stats["rows_animated"],
               "rows_in_window": stats["rows_in_window"], "interval": [stats["t0"], stats["t1"]],
               "coverage_of_run": round(stats["coverage"], 4), "truncated": stats["truncated"], "bytes": len(html_text)}
        if format == "svg":
            res["items_animated"] = stats["tokens"]
            res["seconds"] = seconds
        warnings = list(stats.get("warnings", []))
        if stats["truncated"]:
            warnings.append(f"only the first {stats['rows_animated']} events of the window are embedded "
                            f"({stats['coverage']:.1%} of the run); pass a narrower window or a higher max_events")
        if warnings:
            res["warnings"] = warnings
        if out:
            Path(out).write_text(html_text, encoding="utf-8")
            res["path"] = str(Path(out).resolve())
        else:
            res["content"] = html_text
        return res

    @_guard
    def explain(self, result_id: str, title: str | None = None) -> dict:
        """Markdown report of a run with the numbers behind every statement."""
        return {"result_id": result_id, "markdown": analysis.report(self._results(result_id), title=title)}

    # -- live view (VIS-7) --------------------------------------------------------
    @_guard
    def live(self, model_id: str, duration: Any = None, seed: int = 0, warmup: Any = 0, items: int | None = None,
             speed: float = 1.0, port: int = 0, host: str = "127.0.0.1", start: str = "viewer",
             title: str | None = None) -> dict:
        """Start a run that a person can watch live in a browser: the model's diagram with items moving as the
        simulation runs, paced to the wall clock at `speed` simulated seconds per wall second (1 = real time, 60 = a
        simulated minute per second, 0 = unpaced). Returns at once with a live_id and the local URL to give the
        person; the run starts when the first browser opens the page (start "viewer") or immediately (start "now").
        Real-code components (swap_component) are watched like any other, which is how to see the code under test
        working inside the simulated system. live_status reports progress and, when the run ends, a result_id for
        the usual analysis tools; stop_live ends it early. The page itself can stop the run and, once it has
        finished, colour the diagram by the run and download results.json."""
        from .live import LiveServer
        m = self._model(model_id)
        cfg = self._config(duration, warmup, items, model=m)          # bounds the duration; wall time is the run's pace
        if speed is not None and speed < 0:
            raise ToolError("speed cannot be negative (0 means unpaced)")
        if len(self.live_views) >= 8:
            raise ToolError("at most 8 live views per session; stop_live(live_id, close=True) frees one")
        srv = LiveServer(m, duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items, speed=speed,
                         host=host, port=port, title=title, start=start, max_events=cfg.max_events)
        try:
            url = srv.start()
        except OSError as e:
            raise ToolError(f"cannot listen on {host}:{port}: {e} (port 0 picks a free one)") from None
        lid = self._id("live")
        self.live_views[lid] = {"server": srv, "model_id": model_id, "result_id": None}
        return {"live_id": lid, "model_id": model_id, "url": url, "state": srv.state, "speed": srv.speed,
                "duration": srv.duration, "items": items,
                "note": ("open the URL in a browser; the run starts when the page connects" if start == "viewer"
                         else "the run has started; open the URL to watch")}

    @_guard
    def live_status(self, live_id: str) -> dict:
        """Progress of a live view: state (waiting, running, done, failed), simulated time, events, completed items,
        viewers, and when done the result_id of the finished run (results are kept like any run's)."""
        lv = self._live(live_id)
        srv = lv["server"]
        d = {"live_id": live_id, "model_id": lv["model_id"], **srv.status()}
        if srv.results is not None and lv["result_id"] is None:
            rid = self._id("r")
            self.results[rid] = srv.results
            lv["result_id"] = rid
        if lv["result_id"]:
            d["result_id"] = lv["result_id"]
            d["summary"] = self._summary(srv.results)
        return d

    @_guard
    def stop_live(self, live_id: str, close: bool = False) -> dict:
        """Stop a live run at its next event (its results cover what ran so far and get a result_id from
        live_status). With close, also shut the page's server down and forget the live view."""
        lv = self._live(live_id)
        srv = lv["server"]
        srv.stop()
        srv.wait(10)
        d = self.live_status(live_id)
        if close:
            srv.close()
            self.live_views.pop(live_id, None)
            d["closed"] = True
        return d

    def _live(self, live_id: str) -> dict:
        if live_id not in self.live_views:
            raise ToolError(f"unknown live_id {live_id!r}; known: {list(self.live_views)}")
        return self.live_views[live_id]

    # -- experiments ----------------------------------------------------------
    @_guard
    def run_experiment(self, model_id: str, scenarios: list[dict], replications: int = 3, duration: Any = None,
                       warmup: Any = 0, items: int | None = None, base_seed: int = 0, parallel: bool = True,
                       metrics: list[str] | None = None) -> dict:
        """Run scenarios [{name, overrides}] with N seeded replications each (same seeds across scenarios).
        Overrides take unit strings ('1 min'), {scale: f} to scale what is there, or null to unset a parameter.
        The response carries a per-metric table and paired `comparisons` of every scenario against the first
        (mean difference, CI, p-value), so compare_scenarios is only needed for other pairs."""
        m = self._model(model_id)
        self._check_reps(replications, len(scenarios))
        cfg = self._config(duration, warmup, items, model=m)
        scs = []
        for sc in scenarios:
            if not isinstance(sc, dict):
                raise ToolError("each scenario is a dict {name, overrides}")
            name = sc.get("name")
            if not name:
                ov = sc.get("overrides") or {}
                if not ov:
                    raise ToolError("each scenario needs a name (and overrides, unless it is the baseline); "
                                    "a scenario with overrides but no name is named after them")
                name = ";".join(f"{k}={v}" for k, v in ov.items())
            scs.append(Scenario(name, sc.get("overrides", {}), sc.get("description", "")))
        exp = run_experiment(m, scs, replications, cfg, base_seed=base_seed, parallel=parallel)
        eid = self._id("e")
        self.experiments[eid] = exp
        self.store.save_experiment(exp, m, label=eid)
        metrics = metrics or self._default_metrics(exp)
        comps = {met: exp.comparisons(met) for met in metrics} if len(exp.scenarios) > 1 else {}
        warn = []
        if replications < 3:
            warn.append(f"replications={replications}: paired confidence intervals and p-values are unreliable below 3")
        return {"experiment_id": eid, "model_id": model_id, "scenarios": list(exp.scenarios), "base": next(iter(exp.scenarios)),
                "table": {met: exp.table(met) for met in metrics},
                "comparisons": {met: c for met, c in comps.items() if c}, "warnings": warn}

    @staticmethod
    def _default_metrics(exp: ExperimentResults) -> list[str]:
        keys = next(iter(exp.scenarios.values())).metrics()
        return [k for k in keys if k == "throughput" or (k.startswith("items.") and k.endswith(("latency.mean", "latency.p95")))
                or k.endswith(".utilization")][:12]

    @_guard
    def compare_scenarios(self, experiment_id: str, a: str, b: str, metric: str) -> dict:
        """Paired difference (b minus a) of a metric with confidence interval and p-value."""
        if experiment_id not in self.experiments:
            raise ToolError(f"unknown experiment_id {experiment_id!r}")
        return self.experiments[experiment_id].compare(a, b, metric)

    @_guard
    def sweep(self, model_id: str, path: str, values: list[Any], replications: int = 3, duration: Any = None,
              warmup: Any = 0, items: int | None = None, metric: str | None = None, minimize: bool = True,
              parallel: bool = True) -> dict:
        """Run a parameter sweep and report the best value for a metric."""
        m = self._model(model_id)
        self._check_reps(replications, len(values))
        cfg = self._config(duration, warmup, items, model=m)
        exp = run_experiment(m, _sweep(path, values), replications, cfg, parallel=parallel)
        eid = self._id("e")
        self.experiments[eid] = exp
        metrics = [metric] if metric else self._default_metrics(exp)
        out = {"experiment_id": eid, "path": path, "table": {met: exp.table(met) for met in metrics}}
        if metric:
            out["best"] = exp.best(metric, minimize)
        return out

    @_guard
    def sensitivity(self, model_id: str, objective: str, minimize: bool = True, duration: Any = None, warmup: Any = 0,
                    items: int | None = None, replications: int = 3, speedup: float = 0.2, capacity_delta: int = 1,
                    parallel: bool = True) -> dict:
        """Rank components by how much the objective improves when each is made faster or bigger: service times,
        delays, poller periods and overheads are scaled by `speedup`, capacities grow by `capacity_delta`, pipeline
        step durations are scaled. `significant` comes from the paired replications and is unreliable below 3."""
        m = self._model(model_id)
        self._check_reps(replications)
        cfg = self._config(duration, warmup, items, model=m)
        res = analysis.sensitivity(m, cfg, objective, minimize, replications, speedup, capacity_delta, parallel=parallel)
        res.pop("experiment", None)
        return res

    @_guard
    def optimize(self, model_id: str, space: dict, objective: Any, minimize: bool = True, duration: Any = None,
                 warmup: Any = 0, items: int | None = None, trials: int = 20, replications: int = 1,
                 method: str = "random", constraints: list[dict] | None = None, seed: int = 0, parallel: bool = True,
                 refine: int = 0) -> dict:
        """Search a parameter space {path: {type: int|float|scale|choice, low, high|values}} for the best objective
        (a metric path or {expr: "m['a'] + 2*m['b']"}); constraints [{metric, min, max}]. Returns the trials (each with
        its overrides, objective CI and the seeds it ran with, so `run` with that seed reproduces it; `refine: N` spends
        up to N more trials closing in on the best one, a step at a time on the same seeds) and the model_id
        of a copy of the model with the best overrides applied (export_model shows it)."""
        m = self._model(model_id)
        if trials < 1 or trials > self.limits.max_trials:
            raise ToolError(f"trials must be between 1 and {self.limits.max_trials}")
        self._check_reps(replications)
        cfg = self._config(duration, warmup, items, model=m)
        if refine < 0 or refine > self.limits.max_trials:
            raise ToolError(f"refine must be between 0 and {self.limits.max_trials}")
        res = _optimize(m, space, objective, cfg, minimize, trials, replications, method, seed, constraints, parallel,
                        refine=refine)
        oid = self._id("o")
        self.optimizations[oid] = res
        if res.get("model"):
            res["model_id"] = self._register_model(Model.from_dict(res.pop("model")), "optimize", derived_from=model_id,
                                                   name=f"{m.name} (optimized {oid})")
        res["optimization_id"] = oid
        return res

    @_guard
    def advise(self, model_id: str, space: dict, benefit: str, better: str | None = None, cost: str = "cost.spend",
               per: Any = "30 d", count: str | None = None, duration: Any = None, warmup: Any = 0,
               method: str = "grid", trials: int = 25, replications: int = 3, tolerance: float = 0.02,
               check_ranges: bool = True, seed: int = 0, parallel: bool = True,
               constraints: list[dict] | None = None, watch: list | None = None) -> dict:
        """What to change, given what things cost (the model's costs, see set_costs) and what they buy (`benefit`: the
        metric that says how well the system does; a time is better lower, anything else higher, unless `better`
        says). Runs the model as it is and at every setting in `space` ({path: [values]} or {path: {type, low, high,
        steps}}) on the same seeds and returns: `no_regret` (does better and costs no more: needs no price of the
        benefit), `dearer` and `cheaper` (ladders of steps with what each costs per `per`, per item, and for a time the
        worth of an item's hour at which the step pays), and, when the costs price the benefit (an item's value or
        holding cost), `priced`: the best net, checked at both ends of every amount whose range the costs state
        ({amount, source: assumed, low, high}); it holds, or `depends_on` names the amount and the trade to put to a
        person. `constraints` [{metric, min, max}] leave out the settings that do not keep to them ("no slower than").
        `watch` [metric, ...] reports other metrics beside the benefit at every setting and step; an entry
        {metric, better: lower|higher} counts: no_regret then makes none of them worse, and `efficient` lists every
        setting no other beats on cost, the benefit and all of them, with what each gives up against now.
        `text` is the whole as a report; `recommended` is the change that needs no one's judgement (or null),
        with the model_id of a copy that has it."""
        m = self._model(model_id)
        self._check_reps(replications)
        if trials < 1 or trials > self.limits.max_trials:
            raise ToolError(f"trials must be between 1 and {self.limits.max_trials}")
        cfg = self._config(duration, warmup, None, model=m)
        res = _advise(m, space, cfg, benefit, better, cost, per, count, method, trials, replications, seed,
                      tolerance=tolerance, check_ranges=check_ranges, parallel=parallel, constraints=constraints, watch=watch)
        if res.get("recommended"):
            res["recommended"]["model_id"] = self._register_model(
                m.with_overrides(res["recommended"]["overrides"]), "advise", derived_from=model_id,
                name=f"{m.name} (advised)")
        return res

    # -- measurements and validation ---------------------------------------------
    @_guard
    def import_measurements(self, kind: str, source: str, options: dict | None = None) -> dict:
        """Import real measurements. kind: csv, github_actions, gitlab_ci, fio, blktrace, iperf3, ping, json (a saved run).
        source: a file path, or for github_actions 'owner/repo' to fetch live (needs GITHUB_TOKEN). A csv has columns
        component, duration (or start,end) and optionally kind (service|wait|arrival: a wait row is a queue wait, an
        arrival row's gap feeds a Source spec) and size; options {columns: {component: ..., duration: ...}}
        says which column plays which part (component, start, end, duration, wait, size, kind; component may be a
        list of columns, joined by "::", so that tests are not pooled by file) and {where: {run: "1"}} keeps only
        those rows; metadata.ignored_columns lists the columns that played no part. blktrace takes the text `blkparse` prints (not the binary trace): per device and direction
        the time in the device (D to C) as duration, the queue time (Q to D) as wait, and the arrival gaps; options
        {devices: {"8,0": "sda"}, processes: ["fio"]} names devices and keeps only the requests those processes
        queued (other programs, journal and writeback share a real disk; metadata.processes_seen lists them). describe_measurements shows the result."""
        options = options or {}
        if kind == "csv":
            roles = ("component", "start", "end", "duration", "wait", "size", "kind")
            unknown = sorted(set(options) - {"columns", "where", "default_component"} - {r + "_col" for r in roles})
            cols = options.get("columns") or {}
            if unknown or not isinstance(cols, dict) or set(cols) - set(roles):
                raise ToolError("csv takes the options columns ({component: ..., duration: ...}; the parts are "
                                + ", ".join(roles) + "), where ({column: value}) and default_component; not "
                                + ", ".join(unknown or sorted(set(cols) - set(roles)) if isinstance(cols, dict) else ["that"]))
            kw = {k: v for k, v in options.items() if k != "columns"}
            kw.update({r + "_col": c for r, c in cols.items()})
            try:
                run = import_csv(source, **kw)
            except ProximError as e:
                raise ToolError(str(e)) from None
        elif kind == "github_actions":
            if "/" in source and not Path(source).exists():
                run = import_github_actions(fetch_github_actions(source, **options))
            else:
                run = import_github_actions(source)
        elif kind == "gitlab_ci":
            if "/" in source and not Path(source).exists() and not source.lstrip().startswith(("[", "{")):
                run = import_gitlab_ci(fetch_gitlab_ci(source, **options))      # a project path: fetched
            else:
                run = import_gitlab_ci(source)
        elif kind == "fio":
            run = import_fio(source)
        elif kind == "blktrace":
            unknown = sorted(set(options) - {"devices", "processes"})
            if unknown:
                raise ToolError(f"blktrace takes the options devices ({{\"8,0\": \"sda\"}}) and processes "
                                f"([\"fio\"]); not {', '.join(unknown)}")
            run = import_blktrace(source, **options)
        elif kind == "iperf3":
            run = import_iperf3(source)
        elif kind == "ping":
            run = import_ping(source)
        elif kind == "json":
            run = MeasurementRun.load(source)
        else:
            raise ToolError("kind must be one of csv, github_actions, gitlab_ci, fio, blktrace, iperf3, ping, json")
        if kind != "json":
            run.use_content_id()
        self.measurements[run.id] = run
        return {"measurement_id": run.id, "source": run.source, "components": run.components(), "records": len(run.records),
                "summary": run.summary(), "metadata": run.brief_metadata()}

    @_guard
    def propose_specs(self, measurement_id: str, prefix: str, author: str | None = None, tz_offset_hours: float = 0.0,
                      burst_window: float | None = None, full: bool = False, add_to_library: bool = False,
                      sweep_measurement_ids: list[str] | None = None) -> dict:
        """Fit distributions to a measurement run and propose library specs with measurement provenance.
        tz_offset_hours shifts the hourly arrival profile to local time; burst_window (seconds) folds arrivals
        that close together into one arrival with a `burst` of items. Nothing is saved by this call alone:
        add_to_library=true adds the proposed specs, as fitted, to this session's library so models can name them
        (`spec: <name>`); create_spec(spec, save=true) writes one to the user library on disk. Long empirical sample
        lists are summarized in the answer; full=true returns them whole (pass those, never a summary, to
        create_spec). sweep_measurement_ids: other captures of the same storage device at other queue depths
        (three depths or more in all); adds one Server spec, <prefix>/<component>-under-load, whose service time grows
        with the number in flight as fitted across them, and `load_curve` with the fit at each depth."""
        specs, fits = _propose(self._measurement(measurement_id), prefix, author, tz_offset_hours=tz_offset_hours,
                               burst_window=burst_window)
        curve = None
        if sweep_measurement_ids:
            from .importers import propose_load_curve
            spec, curve = propose_load_curve([self._measurement(measurement_id)]
                                             + [self._measurement(i) for i in sweep_measurement_ids], prefix, author=author)
            specs.append(spec)
        shown = [s.to_dict() for s in specs]
        if not full:
            shown = [summarize_samples(d) for d in shown]
            for f in fits:
                f.pop("alternatives", None)
        out = {"measurement_id": measurement_id, "specs": shown, "fits": fits}
        if curve:
            out["load_curve"] = curve
        if add_to_library:
            for s in specs:
                self.library.add(s, overwrite=True, save=False)
            out["added"] = [s.name for s in specs]
            out["note"] = ("added to this session's library (not written to disk; create_spec with save=true and a "
                           "full=true spec does that)")
        else:
            out["note"] = ("nothing was saved: add_to_library=true adds these to the session's library, create_spec "
                           "writes one to disk" + ("" if full else "; sample lists are summarized, full=true returns them"))
        return out

    @_guard
    def validate_against_measurements(self, result_id: str, measurement_id: str, metric_map: dict | None = None) -> dict:
        """Error of simulated metrics against measured ones (mean absolute relative error as the score). Metrics are
        matched by normalized component name (case, hyphen/underscore) or by the component's spec name; a measured
        'job/step' matches a Pipeline step. metric_map {metric path: [measured component, "duration"|"wait", stat]}
        names the pairs yourself (describe_measurements shows which field each measured component has). The result
        lists unmatched_measured and unmatched_simulated components and warns when a mapped field has no samples."""
        return compare_to_measurements(self._results(result_id), self._measurement(measurement_id), metric_map)

    @_guard
    def replay_items(self, measurement_id: str, by: str = "record", components: list[str] | None = None) -> dict:
        """A measurement run as a Source's `replay` list: the measured items themselves, one for one, in place of
        draws from a fitted distribution (a batch of unlike tasks: a test suite's tests, a night's jobs). by
        "record": one item per record with its duration as work, its component as name and, when every record has
        a start, its arrival time `at`. by "component": one item per component with the mean duration of its
        records (a batch measured several times). Put the list in a Source's params as `replay`; a Server with no
        service_time takes each item's work, and a model of such Sources needs no duration: it runs until the
        batch is done, and `last_completion` is the finishing time."""
        from .importers import replay_items as _replay
        try:
            items = _replay(self._measurement(measurement_id), by=by, components=components)
        except ValueError as e:
            raise ToolError(str(e)) from None
        return {"measurement_id": measurement_id, "by": by, "count": len(items), "total_work": sum(i["work"] for i in items),
                "replay": items}

    def describe_measurements(self, measurement_id: str, fio_measurement_id: str | None = None) -> dict:
        """A measurement run's components with their duration and wait sample counts and statistics, for building
        a metric_map. For a blktrace run, fio_measurement_id (the fio import of the same job) adds
        time_outside_device: fio's completion latency less the trace's queue wait and time in the device, per
        direction, which a model needs as a Delay beside the device."""
        run = self._measurement(measurement_id)
        out = {"measurement_id": run.id, "source": run.source, "collected_at": run.collected_at, "records": len(run.records),
               "components": run.summary(), "metadata": run.brief_metadata()}
        if fio_measurement_id is not None:
            from .importers import time_outside_device
            out["time_outside_device"] = time_outside_device(run, self._measurement(fio_measurement_id))
        return out

    @_guard
    def calibrate(self, model_id: str, measurement_id: str, space: dict, duration: Any = None, warmup: Any = 0,
                  items: int | None = None, trials: int = 20, replications: int = 1, method: str = "random",
                  metrics: list[str] | None = None, parallel: bool = True, seed: int = 0,
                  metric_map: dict | None = None, label: str = "") -> dict:
        """Tune parameters within bounds so the model reproduces the measurements; returns the trials, the error before
        and after (`baseline`, `comparison`, `improved`) and the model_id of a calibrated copy. metric_map maps a
        simulated metric path to [measured component, "duration"|"wait", stat]; describe_measurements shows which
        field a measured component has samples for. Without a map, metrics are matched by normalized component or
        spec name. A space entry of type "scale" multiplies a parameter (a distribution keeps its shape); low:high
        replaces it with a constant. Every calibration is recorded in the session store (store_path) for
        calibration_history, with its `improved` flag."""
        m = self._model(model_id)
        if trials < 1 or trials > self.limits.max_trials:
            raise ToolError(f"trials must be between 1 and {self.limits.max_trials}")
        cfg = self._config(duration, warmup, items, model=m)
        mm = {k: tuple(v) for k, v in metric_map.items()} if metric_map else None
        res = _calibrate(m, self._measurement(measurement_id), space, cfg, trials, replications, method, seed, parallel,
                         metrics=metrics, metric_map=mm, store=self.store, label=label)
        if res.get("model"):
            res["model_id"] = self._register_model(Model.from_dict(res.pop("model")), "calibrate", derived_from=model_id,
                                                   name=f"{m.name} (calibrated{': ' + label if label else ''})")
        return res

    @_guard
    def calibration_history(self, spec: str | None = None, path: str | None = None, component: str | None = None,
                            model: str | None = None) -> dict:
        """Calibrations recorded so far, oldest first, with drift per spec and parameter (first vs last mean)."""
        return _history(self.store, spec=spec, path=path, component=component, model=model)

    @_guard
    def record_prediction(self, name: str, model_id: str | None = None, result_id: str | None = None,
                          metrics: list[str] | None = None, notes: str = "", experiment_id: str | None = None,
                          scenario: str | None = None) -> dict:
        """Store predicted metric values before changing the real system, for later checking with check_prediction.
        Give either a result_id (a run), or an experiment_id and scenario name (the scenario's mean over
        replications). Predictions live in the session store (store_path), not in save_session files."""
        if not metrics:
            raise ToolError("record_prediction needs the list of metric paths to record")
        if experiment_id is not None:
            if experiment_id not in self.experiments:
                raise ToolError(f"unknown experiment_id {experiment_id!r}")
            exp = self.experiments[experiment_id]
            if scenario not in exp.scenarios:
                raise ToolError(f"unknown scenario {scenario!r}; scenarios: {list(exp.scenarios)}")
            reps = exp.scenarios[scenario]
            values = {m: float(np.nanmean(reps.metric(m))) for m in metrics}
            model = self._model(model_id) if model_id else None
            pid = self.store.save_prediction(name, values, model, notes or f"experiment {experiment_id}, scenario {scenario}")
            return {"prediction_id": pid, "name": name, "metrics": values, "experiment_id": experiment_id, "scenario": scenario}
        if result_id is None:
            raise ToolError("record_prediction needs a result_id, or an experiment_id and scenario")
        model = self._model(model_id) if model_id else Model.from_dict(self._results(result_id).model_dict or {"name": "unknown"})
        pid = _record(self.store, name, model, self._results(result_id), metrics, notes)
        return {"prediction_id": pid, "name": name, "metrics": {m: self._results(result_id).metric(m) for m in metrics}}

    @_guard
    def check_prediction(self, prediction_id: str, measurement_id: str, metric_map: dict | None = None) -> dict:
        """Compare a stored prediction with measurements taken after the change. Metrics without a measured
        counterpart are listed under `unmatched` and excluded from the score."""
        from .validation import coerce_metric_map
        out = _check(self.store, prediction_id, self._measurement(measurement_id), coerce_metric_map(metric_map))
        out["unmatched"] = [p for p, e in (out.get("metrics") or {}).items() if e.get("measured") is None]
        if out["unmatched"]:
            out.setdefault("warnings", []).append(f"{len(out['unmatched'])} of {len(out.get('metrics') or {})} predicted metrics "
                                                  f"have no measured counterpart: {', '.join(out['unmatched'])}")
        return out

    @_guard
    def list_predictions(self) -> list[dict]:
        """Stored predictions and whether they have been checked."""
        return self.store.list_predictions()

    # -- session persistence (MCP-3) ------------------------------------------------
    def save(self, path: str | Path) -> None:
        data = {"counters": self._counters,
                "models": {k: v.to_dict() for k, v in self.models.items()},
                "results": {k: v.to_dict(include_model=True, compact=True) for k, v in self.results.items()},
                "experiments": {k: v.to_dict() for k, v in self.experiments.items()},
                "measurements": {k: v.to_dict() for k, v in self.measurements.items()}}
        Path(path).write_text(json.dumps(data, default=str), encoding="utf-8")

    def load(self, path: str | Path) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self._counters = data.get("counters", {})
        self.models = {k: Model.from_dict(v) for k, v in data.get("models", {}).items()}
        self.results = {k: Results.from_dict(v) for k, v in data.get("results", {}).items()}
        self.experiments = {k: ExperimentResults.from_dict(v) for k, v in data.get("experiments", {}).items()}
        self.measurements = {k: MeasurementRun.from_dict(v) for k, v in data.get("measurements", {}).items()}

    @_guard
    def save_session(self, path: str) -> dict:
        """Save all models, results, experiments and measurements to a JSON file. Predictions and calibrations
        are not in it: they live in the SQLite session store (store_path) and are already persistent."""
        self.save(path)
        return {"path": path, "models": len(self.models), "results": len(self.results), "experiments": len(self.experiments),
                "measurements": len(self.measurements), "store": str(self.store.path)}

    @_guard
    def load_session(self, path: str) -> dict:
        """Load a saved session file (models, results, experiments, measurements)."""
        self.load(path)
        return {"path": path, "models": list(self.models), "results": list(self.results), "experiments": list(self.experiments),
                "measurements": list(self.measurements)}

    @_guard
    def list_units(self) -> dict:
        """Unit strings accepted in durations and parameters, by dimension."""
        from . import units as u
        return {"time": sorted(u._TIME), "data": sorted(u._DATA), "note": "a quantity is '<number> <unit>', e.g. '5 min', '2 w', '4 KB'"}

    @_guard
    def status(self) -> dict:
        """Ids of everything in this session and the run limits in force. models: id -> {name, derived_from, how}."""
        return {"models": {k: self.model_meta.get(k, {"name": v.name, "derived_from": None, "how": "import"})
                           for k, v in self.models.items()},
                "results": list(self.results), "experiments": list(self.experiments), "measurements": list(self.measurements),
                "store": str(self.store.path), "limits": asdict(self.limits)}


TOOL_METHODS = [
    "list_component_types", "list_specs", "get_spec", "create_spec", "create_model", "import_model", "import_model_file",
    "clone_model", "swap_component", "compare_swap", "export_model",
    "describe_model", "add_component", "remove_component", "add_resource", "set_costs", "connect", "set_parameter", "validate_model",
    "run", "get_results", "get_metric", "list_metrics", "analyze_bottlenecks", "critical_path", "explain", "diagram", "animate",
    "live", "live_status", "stop_live",
    "run_experiment", "compare_scenarios", "sweep", "sensitivity", "optimize", "advise", "import_measurements", "replay_items", "propose_specs",
    "validate_against_measurements", "describe_measurements", "calibrate", "calibration_history", "record_prediction", "check_prediction", "list_predictions",
    "save_session", "load_session", "list_units", "status",
]


def build_server(session: Session | None = None, name: str = "proxim"):
    """Create a FastMCP server exposing the session's tools."""
    try:
        from mcp.server.mcpserver import MCPServer as _Server  # mcp >= 2
    except ImportError:  # pragma: no cover
        try:
            from mcp.server.fastmcp import FastMCP as _Server  # mcp 1.x
        except ImportError:
            raise ToolError("the MCP server needs the mcp package: pip install 'proxim[mcp]'") from None
    session = session or Session()
    server = _Server(name, instructions=(
        "proxim simulates systems (CI/CD pipelines, storage stacks, networks, manual processes) as components with "
        "ports. Typical loop: list_component_types/list_specs -> create_model, add_component, connect -> validate_model "
        "-> run -> analyze_bottlenecks/explain -> run_experiment or sensitivity or optimize -> import_measurements, "
        "validate_against_measurements, calibrate -> record_prediction, then check_prediction after the real change."))
    for method_name in TOOL_METHODS:
        method = getattr(session, method_name)
        server.tool(name=method_name, description=(method.__doc__ or method_name).strip())(method)
    server.session = session  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="proxim-mcp", description="Run the proxim MCP server over stdio")
    ap.add_argument("--store", default=None, help="SQLite results store path")
    ap.add_argument("--max-duration", type=float, default=None)
    ap.add_argument("--max-replications", type=int, default=None)
    ap.add_argument("--max-events", type=int, default=None)
    ap.add_argument("--max-wall-time", type=float, default=None)
    args = ap.parse_args(argv)
    limits = Limits()
    for k in ("max_duration", "max_replications", "max_events", "max_wall_time"):
        if getattr(args, k) is not None:
            setattr(limits, k, getattr(args, k))
    build_server(Session(store_path=args.store, limits=limits)).run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
