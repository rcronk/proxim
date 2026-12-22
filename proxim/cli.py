"""Command-line interface (API-2): validate, run, experiment, sensitivity, optimize, import, propose, specs, types, report, mcp."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from . import analysis
from .components.base import registry
from .errors import ProximError
from .experiments import RunConfig, Scenario, ResultsStore, run_experiment, sweep
from .importers import (MeasurementRun, import_csv, import_github_actions, import_gitlab_ci, import_fio, import_iperf3,
                        import_ping, propose_specs)
from .model import Model
from .optimize import optimize
from .results import Results
from .specs import default_library


def _val(text: str) -> Any:
    return yaml.safe_load(text)


def _parse_overrides(items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for it in items or []:
        if "=" not in it:
            raise ProximError(f"override {it!r} must look like path=value")
        k, v = it.split("=", 1)
        out[k.strip()] = _val(v)
    return out


def _emit(obj: Any, fmt: str) -> None:
    if fmt == "json":
        print(json.dumps(obj, indent=2, default=str))
    elif fmt == "yaml":
        print(yaml.safe_dump(obj, sort_keys=False, default_flow_style=None))
    else:
        print(obj)


def cmd_validate(a) -> int:
    m = Model.load(a.model)
    problems = m.validate()
    for p in problems:
        print(f"{p.severity}: {p.component}: {p.message}")
    if any(p.severity == "error" for p in problems):
        return 1
    print(f"{a.model}: valid ({len(m.components)} components, {len(m.connections)} connections)")
    return 0


def cmd_run(a) -> int:
    m = Model.load(a.model)
    if a.override:
        m = m.with_overrides(_parse_overrides(a.override))
    r = m.run(duration=a.duration, seed=a.seed, warmup=a.warmup, items=a.items, log_level=a.log_level,
              realtime_factor=a.realtime_factor)
    if a.log:
        r.event_log.write(a.log)
    if a.save:
        Path(a.save).write_text(r.to_json(include_model=True), encoding="utf-8")
    if a.charts:
        for p in analysis.charts(r, a.charts):
            print(f"wrote {p}", file=sys.stderr)
    if a.format == "json":
        print(analysis.report(r, fmt="json"))
    else:
        print(analysis.report(r, title=a.title))
    return 0


def cmd_report(a) -> int:
    r = Results.from_dict(json.loads(Path(a.results).read_text(encoding="utf-8")))
    print(analysis.report(r, fmt=a.format if a.format == "json" else "markdown", title=a.title))
    return 0


def cmd_experiment(a) -> int:
    m = Model.load(a.model)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    scenarios: list[Scenario] = []
    for sw in a.sweep or []:
        path, values = sw.split("=", 1)
        scenarios.extend(sweep(path.strip(), [_val(v) for v in values.split(",")]))
    for sc in a.scenario or []:
        name, _, ov = sc.partition(":")
        scenarios.append(Scenario(name.strip(), _parse_overrides(ov.split(";") if ov else [])))
    if not scenarios:
        scenarios = [Scenario("base")]
    exp = run_experiment(m, scenarios, a.replications, cfg, base_seed=a.seed, parallel=not a.no_parallel)
    metrics = a.metric or ["throughput"] + [k for k in next(iter(exp.scenarios.values())).metrics() if k.endswith("latency.mean")]
    if a.store:
        eid = ResultsStore(a.store).save_experiment(exp, m)
        print(f"saved experiment {eid} to {a.store}", file=sys.stderr)
    if a.format == "json":
        _emit({"scenarios": {k: {"overrides": v.scenario.overrides, "seeds": v.seeds} for k, v in exp.scenarios.items()},
               "table": {met: exp.table(met) for met in metrics}}, "json")
    else:
        print(analysis.experiment_report(exp, metrics, title=f"Experiment: {m.name}"))
    return 0


def cmd_sensitivity(a) -> int:
    m = Model.load(a.model)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    res = analysis.sensitivity(m, cfg, a.objective, not a.maximize, a.replications, a.speedup, a.capacity_delta,
                               parallel=not a.no_parallel, base_seed=a.seed)
    res.pop("experiment", None)
    if a.format == "json":
        _emit(res, "json")
    else:
        print(f"# Sensitivity of {a.objective} (baseline {res['baseline']['mean']:.4g})\n")
        print("| rank | knob | change | improvement | relative | CI low | CI high | significant |")
        print("|---|---|---|---|---|---|---|---|")
        for r in res["ranking"]:
            rel = f"{r['relative_improvement']:.1%}" if r["relative_improvement"] is not None else "-"
            print(f"| {r['rank']} | {r['path']} | {json.dumps(r['change'])} | {r['improvement']:.4g} | {rel} | "
                  f"{r['ci_low']:.4g} | {r['ci_high']:.4g} | {r['significant']} |")
    return 0


def cmd_optimize(a) -> int:
    m = Model.load(a.model)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    space = _val(a.space)
    objective: Any = a.objective
    if objective.strip().startswith("{"):
        objective = _val(objective)
    constraints = _val(a.constraints) if a.constraints else None
    res = optimize(m, space, objective, cfg, not a.maximize, a.trials, a.replications, a.method, a.seed, constraints,
                   parallel=not a.no_parallel)
    if a.save_model and res.get("model"):
        Model.from_dict(res["model"]).save(a.save_model)
    if a.format == "json":
        _emit(res, "json")
    else:
        print(f"# Optimization ({res['method']}, {len(res['trials'])} trials, {res['n_feasible']} feasible)\n")
        if res["best"]:
            print(f"best: {json.dumps(res['best']['params'])} -> {res['best']['objective']['mean']:.4g}\n")
        print("| params | objective | feasible |")
        print("|---|---|---|")
        for t in sorted(res["trials"], key=lambda t: t["objective"]["mean"] if t["objective"]["mean"] is not None else float("inf")):
            print(f"| {json.dumps(t['params'])} | {t['objective']['mean']:.4g} | {t['feasible']} |")
    return 0


IMPORTERS = {"csv": import_csv, "github_actions": import_github_actions, "gitlab_ci": import_gitlab_ci, "fio": import_fio,
             "iperf3": import_iperf3, "ping": import_ping}


def cmd_import(a) -> int:
    run = IMPORTERS[a.kind](a.source)
    if a.out:
        run.save(a.out)
        print(f"saved measurement run {run.id} ({len(run.records)} records) to {a.out}", file=sys.stderr)
    _emit({"id": run.id, "source": run.source, "components": run.components(), "records": len(run.records),
           "summary": run.summary()}, "json" if a.format == "json" else "yaml")
    return 0


def cmd_propose(a) -> int:
    run = MeasurementRun.load(a.run)
    specs, fits = propose_specs(run, a.prefix, a.author, tz_offset_hours=a.tz_offset)
    if a.save:
        lib = default_library()
        for s in specs:
            p = lib.add(s, overwrite=True)
            print(f"saved {s.name} -> {p}", file=sys.stderr)
    _emit({"specs": [s.to_dict() for s in specs], "fits": fits}, "json" if a.format == "json" else "yaml")
    return 0


def cmd_specs(a) -> int:
    lib = default_library()
    if a.action == "list":
        for s in lib.list(type=a.type, prefix=a.prefix):
            print(f"{s.name:40s} {s.type:24s} {s.provenance.source:12s} {s.description}")
    elif a.action == "show":
        print(lib.resolve(a.name).to_yaml())
    elif a.action == "search":
        for s in lib.search(a.name):
            print(f"{s.name:40s} {s.type:24s} {s.description}")
    return 0


def cmd_types(a) -> int:
    for t in registry.list_types():
        print(f"{t['type']} [{t['fidelity']}]  in={t['inputs']} out={t['outputs']}")
        if a.verbose:
            for n, p in t["params"].items():
                print(f"    {n}: {p['kind']}/{p['dimension']} default={p['default']}  {p['description']}")
    return 0


def cmd_mcp(a) -> int:
    from .mcp_server import main as mcp_main
    return mcp_main(a.rest)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="proxim", description="proxim: simulate, characterize and optimize systems")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def run_args(p):
        p.add_argument("--duration", default=None, help="simulated time, e.g. 3600 or '8 h'")
        p.add_argument("--warmup", default=0, help="statistics reset after this much time")
        p.add_argument("--items", type=int, default=None, help="stop after N completed items")
        p.add_argument("--seed", type=int, default=0)

    p = sub.add_parser("validate", help="check a model file")
    p.add_argument("model")
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("run", help="run a model once and report")
    p.add_argument("model")
    run_args(p)
    p.add_argument("--override", action="append", help="path=value (repeatable)")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--title", default=None)
    p.add_argument("--log", default=None, help="write the event log (JSON lines) here")
    p.add_argument("--log-level", default="info", choices=["trace", "debug", "info", "warning", "error", "off"])
    p.add_argument("--save", default=None, help="write full results JSON here")
    p.add_argument("--charts", default=None, help="directory for PNG charts (needs matplotlib)")
    p.add_argument("--realtime-factor", type=float, default=None,
                   help="pace to wall clock: wall seconds per simulated second (1.0 = real time)")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("report", help="report from saved results JSON")
    p.add_argument("results")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--title", default=None)
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("experiment", help="replications, sweeps and scenario comparison")
    p.add_argument("model")
    run_args(p)
    p.add_argument("--replications", type=int, default=5)
    p.add_argument("--sweep", action="append", help="path=v1,v2,... (repeatable)")
    p.add_argument("--scenario", action="append", help="name:path=value;path=value (repeatable)")
    p.add_argument("--metric", action="append", help="metric path to tabulate (repeatable)")
    p.add_argument("--store", default=None, help="SQLite file to persist results")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_experiment)

    p = sub.add_parser("sensitivity", help="rank components by effect on an objective")
    p.add_argument("model")
    run_args(p)
    p.add_argument("--objective", required=True)
    p.add_argument("--maximize", action="store_true")
    p.add_argument("--replications", type=int, default=3)
    p.add_argument("--speedup", type=float, default=0.2)
    p.add_argument("--capacity-delta", type=int, default=1)
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_sensitivity)

    p = sub.add_parser("optimize", help="search a parameter space")
    p.add_argument("model")
    run_args(p)
    p.add_argument("--objective", required=True, help="metric path or {expr: ...}")
    p.add_argument("--space", required=True, help="YAML/JSON: {path: {type: int, low: 1, high: 8}}")
    p.add_argument("--constraints", default=None, help="YAML/JSON list [{metric, min, max}]")
    p.add_argument("--maximize", action="store_true")
    p.add_argument("--trials", type=int, default=20)
    p.add_argument("--replications", type=int, default=1)
    p.add_argument("--method", choices=["random", "grid", "bayesian"], default="random")
    p.add_argument("--save-model", default=None, help="write the best model YAML here")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_optimize)

    p = sub.add_parser("import", help="import measurements")
    p.add_argument("kind", choices=sorted(IMPORTERS))
    p.add_argument("source")
    p.add_argument("--out", default=None, help="save the measurement run JSON here")
    p.add_argument("--format", choices=["yaml", "json"], default="yaml")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("propose", help="fit distributions to a measurement run and propose specs")
    p.add_argument("run")
    p.add_argument("--prefix", required=True)
    p.add_argument("--author", default=None)
    p.add_argument("--tz-offset", type=float, default=0.0, help="hours to add to UTC for the hourly arrival profile")
    p.add_argument("--save", action="store_true", help="save specs into the user library")
    p.add_argument("--format", choices=["yaml", "json"], default="yaml")
    p.set_defaults(fn=cmd_propose)

    p = sub.add_parser("specs", help="browse the spec library")
    p.add_argument("action", choices=["list", "show", "search"])
    p.add_argument("name", nargs="?")
    p.add_argument("--prefix", default=None)
    p.add_argument("--type", default=None)
    p.set_defaults(fn=cmd_specs)

    p = sub.add_parser("types", help="list component types")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_types)

    p = sub.add_parser("mcp", help="run the MCP server (stdio)")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_mcp)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except ProximError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
