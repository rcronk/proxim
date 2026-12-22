"""MCP server (MCP-1..MCP-5): the agent-facing surface.

Session holds models, results, experiments and measurements by id and wraps the
Python API with JSON-friendly inputs and outputs and run bounds. build_server()
exposes every Session method as an MCP tool.
"""
from __future__ import annotations

import functools
import json
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from . import analysis
from .components.base import registry
from .errors import ProximError, ModelError
from .experiments import (RunConfig, Scenario, ResultsStore, ExperimentResults, run_experiment, sweep as _sweep)
from .importers import (MeasurementRun, import_csv, import_github_actions, import_gitlab_ci, import_fio, import_iperf3,
                        import_ping, propose_specs as _propose, fetch_github_actions)
from .model import Model, component_from_dict
from .optimize import optimize as _optimize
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
    def __init__(self, store_path: str | Path | None = None, limits: Limits | None = None):
        self.limits = limits or Limits()
        self.store = ResultsStore(store_path or Path.home() / ".proxim" / "results.sqlite")
        self.models: dict[str, Model] = {}
        self.results: dict[str, Results] = {}
        self.experiments: dict[str, ExperimentResults] = {}
        self.measurements: dict[str, MeasurementRun] = {}
        self.optimizations: dict[str, dict] = {}
        self._counters: dict[str, int] = {}
        self.library = default_library()

    def _id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}{self._counters[prefix]}"

    def _model(self, model_id: str) -> Model:
        if model_id not in self.models:
            raise ToolError(f"unknown model_id {model_id!r}; known: {list(self.models)}")
        return self.models[model_id]

    def _results(self, result_id: str) -> Results:
        if result_id not in self.results:
            raise ToolError(f"unknown result_id {result_id!r}; known: {list(self.results)}")
        return self.results[result_id]

    def _measurement(self, mid: str) -> MeasurementRun:
        if mid not in self.measurements:
            raise ToolError(f"unknown measurement_id {mid!r}; known: {list(self.measurements)}")
        return self.measurements[mid]

    def _config(self, duration, warmup, items, max_events=None) -> RunConfig:
        if duration is None and items is None:
            raise ToolError("give a duration (e.g. '8 h' or seconds) or an item count to stop the run")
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
    def create_model(self, name: str, description: str = "") -> dict:
        """Create an empty model and return its model_id."""
        mid = self._id("m")
        self.models[mid] = Model(name, description)
        return {"model_id": mid, "name": name}

    @_guard
    def import_model(self, yaml_text: str) -> dict:
        """Load a model from its YAML definition."""
        m = Model.from_yaml(yaml_text)
        mid = self._id("m")
        self.models[mid] = m
        return {"model_id": mid, "name": m.name, "components": list(m.components), "problems": [p.to_dict() for p in m.validate()]}

    @_guard
    def export_model(self, model_id: str) -> dict:
        """The model as YAML (lossless)."""
        return {"model_id": model_id, "yaml": self._model(model_id).to_yaml()}

    @_guard
    def describe_model(self, model_id: str) -> dict:
        """Components, connections, resources, parameters and validation problems of a model."""
        m = self._model(model_id)
        d = m.to_dict()
        return {"model_id": model_id, "name": m.name, "components": d["components"], "connections": d["connections"],
                "resources": d.get("resources", {}), "parameters": m.parameters(),
                "problems": [p.to_dict() for p in m.validate()]}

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
        comp = component_from_dict(d)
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
    def connect(self, model_id: str, source: str, target: str, queue: dict | None = None) -> dict:
        """Connect 'component' or 'component.port' to another; optional queue {capacity, discipline, on_full}."""
        c = self._model(model_id).connect(source, target, queue)
        return {"model_id": model_id, "connection": c.to_dict()}

    @_guard
    def set_parameter(self, model_id: str, path: str, value: Any) -> dict:
        """Set '<component>.<param>' or 'resources.<name>.<field>'. Value may be a number, unit string,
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
        """Run the model once. duration/warmup accept seconds or unit strings like '8 h'. Returns a result_id and summary."""
        m = self._model(model_id)
        cfg = self._config(duration, warmup, items, max_events)
        r = m.run(duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items, max_events=cfg.max_events,
                  wall_time=cfg.wall_time, log_level="warning", log_max_rows=10_000)
        rid = self._id("r")
        self.results[rid] = r
        return {"result_id": rid, "model_id": model_id, "summary": self._summary(r)}

    def _summary(self, r: Results) -> dict:
        return {"stop_reason": r.stop_reason, "end_time": r.end_time, "event_count": r.event_count,
                "wall_seconds": round(r.wall_seconds, 3), "throughput": r.throughput, "items": r.items,
                "bottlenecks": analysis.bottlenecks(r)[:5], "stability": analysis.stability(r)}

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
    def explain(self, result_id: str, title: str | None = None) -> dict:
        """Markdown report of a run with the numbers behind every statement."""
        return {"result_id": result_id, "markdown": analysis.report(self._results(result_id), title=title)}

    # -- experiments ----------------------------------------------------------
    @_guard
    def run_experiment(self, model_id: str, scenarios: list[dict], replications: int = 3, duration: Any = None,
                       warmup: Any = 0, items: int | None = None, base_seed: int = 0, parallel: bool = True,
                       metrics: list[str] | None = None) -> dict:
        """Run scenarios [{name, overrides}] with N seeded replications each (same seeds across scenarios)."""
        m = self._model(model_id)
        self._check_reps(replications, len(scenarios))
        cfg = self._config(duration, warmup, items)
        scs = [Scenario(s["name"], s.get("overrides", {}), s.get("description", "")) for s in scenarios]
        exp = run_experiment(m, scs, replications, cfg, base_seed=base_seed, parallel=parallel)
        eid = self._id("e")
        self.experiments[eid] = exp
        self.store.save_experiment(exp, m, label=eid)
        metrics = metrics or self._default_metrics(exp)
        comps = {met: exp.comparisons(met) for met in metrics} if len(exp.scenarios) > 1 else {}
        return {"experiment_id": eid, "model_id": model_id, "scenarios": list(exp.scenarios), "base": next(iter(exp.scenarios)),
                "table": {met: exp.table(met) for met in metrics},
                "comparisons": {met: c for met, c in comps.items() if c}}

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
        cfg = self._config(duration, warmup, items)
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
        """Rank components by how much the objective improves when each is made faster or bigger."""
        m = self._model(model_id)
        self._check_reps(replications)
        cfg = self._config(duration, warmup, items)
        res = analysis.sensitivity(m, cfg, objective, minimize, replications, speedup, capacity_delta, parallel=parallel)
        res.pop("experiment", None)
        return res

    @_guard
    def optimize(self, model_id: str, space: dict, objective: Any, minimize: bool = True, duration: Any = None,
                 warmup: Any = 0, items: int | None = None, trials: int = 20, replications: int = 1,
                 method: str = "random", constraints: list[dict] | None = None, seed: int = 0, parallel: bool = True) -> dict:
        """Search a parameter space {path: {type: int|float|scale|choice, low, high|values}} for the best objective
        (a metric path or {expr: "m['a'] + 2*m['b']"}); constraints [{metric, min, max}]. Returns trials and a new model_id."""
        m = self._model(model_id)
        if trials < 1 or trials > self.limits.max_trials:
            raise ToolError(f"trials must be between 1 and {self.limits.max_trials}")
        self._check_reps(replications)
        cfg = self._config(duration, warmup, items)
        res = _optimize(m, space, objective, cfg, minimize, trials, replications, method, seed, constraints, parallel)
        oid = self._id("o")
        self.optimizations[oid] = res
        if res.get("model"):
            new_id = self._id("m")
            self.models[new_id] = Model.from_dict(res["model"])
            res["model_id"] = new_id
        res["optimization_id"] = oid
        return res

    # -- measurements and validation ---------------------------------------------
    @_guard
    def import_measurements(self, kind: str, source: str, options: dict | None = None) -> dict:
        """Import real measurements. kind: csv, github_actions, gitlab_ci, fio, iperf3, ping, json (a saved run).
        source: a file path, or for github_actions 'owner/repo' to fetch live (needs GITHUB_TOKEN)."""
        options = options or {}
        if kind == "csv":
            run = import_csv(source, **options)
        elif kind == "github_actions":
            if "/" in source and not Path(source).exists():
                run = import_github_actions(fetch_github_actions(source, **options))
            else:
                run = import_github_actions(source)
        elif kind == "gitlab_ci":
            run = import_gitlab_ci(source)
        elif kind == "fio":
            run = import_fio(source)
        elif kind == "iperf3":
            run = import_iperf3(source)
        elif kind == "ping":
            run = import_ping(source)
        elif kind == "json":
            run = MeasurementRun.load(source)
        else:
            raise ToolError("kind must be one of csv, github_actions, gitlab_ci, fio, iperf3, ping, json")
        self.measurements[run.id] = run
        return {"measurement_id": run.id, "source": run.source, "components": run.components(), "records": len(run.records),
                "summary": run.summary(), "metadata": run.metadata}

    @_guard
    def propose_specs(self, measurement_id: str, prefix: str, author: str | None = None, tz_offset_hours: float = 0.0,
                      burst_window: float | None = None) -> dict:
        """Fit distributions to a measurement run and propose library specs with measurement provenance.
        tz_offset_hours shifts the hourly arrival profile to local time; burst_window (seconds) folds arrivals
        that close together into one arrival with a `burst` of items."""
        specs, fits = _propose(self._measurement(measurement_id), prefix, author, tz_offset_hours=tz_offset_hours,
                               burst_window=burst_window)
        return {"measurement_id": measurement_id, "specs": [s.to_dict() for s in specs], "fits": fits}

    @_guard
    def validate_against_measurements(self, result_id: str, measurement_id: str, metric_map: dict | None = None) -> dict:
        """Error of simulated metrics against measured ones (mean absolute relative error as the score)."""
        mm = {k: tuple(v) for k, v in metric_map.items()} if metric_map else None
        return compare_to_measurements(self._results(result_id), self._measurement(measurement_id), mm)

    @_guard
    def calibrate(self, model_id: str, measurement_id: str, space: dict, duration: Any = None, warmup: Any = 0,
                  items: int | None = None, trials: int = 20, replications: int = 1, method: str = "random",
                  metrics: list[str] | None = None, parallel: bool = True, seed: int = 0,
                  metric_map: dict | None = None, label: str = "") -> dict:
        """Tune parameters within bounds so the model reproduces the measurements; returns a calibrated model_id.
        metric_map maps a simulated metric path to [measured component, "duration"|"wait", stat]; without it the
        metrics are matched by component name. Every calibration is recorded for calibration_history."""
        m = self._model(model_id)
        if trials < 1 or trials > self.limits.max_trials:
            raise ToolError(f"trials must be between 1 and {self.limits.max_trials}")
        cfg = self._config(duration, warmup, items)
        mm = {k: tuple(v) for k, v in metric_map.items()} if metric_map else None
        res = _calibrate(m, self._measurement(measurement_id), space, cfg, trials, replications, method, seed, parallel,
                         metrics=metrics, metric_map=mm, store=self.store, label=label)
        res.pop("trials", None)
        if res.get("model"):
            new_id = self._id("m")
            self.models[new_id] = Model.from_dict(res["model"])
            res["model_id"] = new_id
        return res

    @_guard
    def calibration_history(self, spec: str | None = None, path: str | None = None, component: str | None = None,
                            model: str | None = None) -> dict:
        """Calibrations recorded so far, oldest first, with drift per spec and parameter (first vs last mean)."""
        return _history(self.store, spec=spec, path=path, component=component, model=model)

    @_guard
    def record_prediction(self, name: str, model_id: str, result_id: str, metrics: list[str], notes: str = "") -> dict:
        """Store predicted metric values before changing the real system, for later checking."""
        pid = _record(self.store, name, self._model(model_id), self._results(result_id), metrics, notes)
        return {"prediction_id": pid, "name": name, "metrics": {m: self._results(result_id).metric(m) for m in metrics}}

    @_guard
    def check_prediction(self, prediction_id: str, measurement_id: str, metric_map: dict | None = None) -> dict:
        """Compare a stored prediction with measurements taken after the change."""
        mm = {k: tuple(v) for k, v in metric_map.items()} if metric_map else None
        return _check(self.store, prediction_id, self._measurement(measurement_id), mm)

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
        """Save all models, results, experiments and measurements to a JSON file."""
        self.save(path)
        return {"path": path, "models": len(self.models), "results": len(self.results)}

    @_guard
    def load_session(self, path: str) -> dict:
        """Load a saved session file."""
        self.load(path)
        return {"path": path, "models": list(self.models), "results": list(self.results)}

    @_guard
    def status(self) -> dict:
        """Ids of everything in this session and the run limits in force."""
        return {"models": {k: v.name for k, v in self.models.items()}, "results": list(self.results),
                "experiments": list(self.experiments), "measurements": list(self.measurements),
                "limits": asdict(self.limits)}


TOOL_METHODS = [
    "list_component_types", "list_specs", "get_spec", "create_spec", "create_model", "import_model", "export_model",
    "describe_model", "add_component", "remove_component", "add_resource", "connect", "set_parameter", "validate_model",
    "run", "get_results", "get_metric", "list_metrics", "analyze_bottlenecks", "critical_path", "explain",
    "run_experiment", "compare_scenarios", "sweep", "sensitivity", "optimize", "import_measurements", "propose_specs",
    "validate_against_measurements", "calibrate", "calibration_history", "record_prediction", "check_prediction", "list_predictions",
    "save_session", "load_session", "status",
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
