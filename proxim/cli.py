"""Command-line interface (API-2): validate, run, experiment, sensitivity, optimize, import, propose, specs, types, report, mcp."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from . import yamlio

from . import analysis
from .analysis import _f
from .components.base import registry
from .errors import ProximError
from .experiments import RunConfig, Scenario, ResultsStore, run_experiment, sweep
from .importers import (MeasurementRun, import_csv, import_github_actions, import_gitlab_ci, import_fio, import_blktrace, import_iperf3,
                        import_ping, propose_specs)
from .model import Model
from .optimize import optimize
from .results import Results
from .specs import default_library
from .units import format_quantity, to_base


def _val(text: str) -> Any:
    return yamlio.load(text)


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
    overrides = _parse_overrides(getattr(a, "override", None))
    if overrides:
        m = m.with_overrides(overrides)
    problems = m.validate()
    for p in problems:
        print(f"{p.severity}: {p.component}: {p.message}")
    if any(p.severity == "error" for p in problems):
        return 1
    print(f"{a.model}: valid ({len(m.components)} components, {len(m.connections)} connections)")
    return 0


def _parse_swaps(items: list[str] | None) -> dict[str, dict]:
    """--swap NAME=SPEC: SPEC is YAML ({command: [...]} / {url: ...} / {python: ...} / {type: ..., params: ...})
    or a plain shell command string."""
    out: dict[str, dict] = {}
    for it in items or []:
        if "=" not in it:
            raise ProximError(f"swap {it!r} must look like component=implementation")
        name, spec = it.split("=", 1)
        v = _val(spec)
        if isinstance(v, str):
            v = {"command": v}
        if not isinstance(v, dict):
            raise ProximError(f"swap {it!r}: implementation must be a command string or a mapping "
                              "({command: ...}, {url: ...}, {python: module:function} or {type: ..., params: ...})")
        out[name.strip()] = v
    return out


def _load_model(a) -> Model:
    """Load the command's model and apply its --override and --swap arguments, when the command has them."""
    m = Model.load(a.model)
    overrides = _parse_overrides(getattr(a, "override", None))
    swaps = _parse_swaps(getattr(a, "swap", None))
    for name, spec in swaps.items():
        rec = spec.get("record") if isinstance(spec, dict) else None
        if rec and Path(rec).exists() and Path(rec).stat().st_size > 0:
            n = max(0, sum(1 for _ in open(rec, encoding="utf-8")) - 1)
            print(f"note: {name}: appending real calls to {rec}, which already holds {n} rows; "
                  f"delete it first to record this code version alone", file=sys.stderr)
    overrides.update(swaps)
    if overrides:
        m = m.with_overrides(overrides)
    return m


PROGRESS_AFTER = 10.0
IMPORT_SHOWN = 12          # components summarized by `import` in its readable form        # seconds of real time before a single run says how far it has got


def _watch(a) -> dict:
    """What a single run is given so that a long one says so: a wall-time limit from --max-wall, and a note on
    stderr after PROGRESS_AFTER seconds and then each time the run has taken twice as long again."""
    limit = None
    if a.max_wall is not None:
        try:
            limit = float(to_base(a.max_wall, "time"))
        except Exception:
            raise ProximError(f"--max-wall must be a length of real time, e.g. 30 or '5 min', not {a.max_wall!r}") from None
        if limit <= 0:
            raise ProximError("--max-wall must be more than 0")
    try:
        dur = float(to_base(a.duration, "time")) if a.duration is not None else None
    except Exception:
        dur = None                                              # the run itself reports a bad duration

    def tell(engine, elapsed):
        done = None
        if dur:
            done = engine.now / dur
            where = f"{format_quantity(engine.now, 'time')} of {format_quantity(dur, 'time')} simulated"
        elif a.items:
            done = engine.completed_items / a.items
            where = f"{engine.completed_items} of {a.items} items"
        else:
            where = f"t = {format_quantity(engine.now, 'time')}"
        left = (f"about {format_quantity(float(f'{elapsed * (1 - done) / done:.2g}'), 'time')} more at this rate" if done
                else "no way to tell yet how much more")
        end = (f"--max-wall stops it at {format_quantity(limit, 'time')}" if limit
               else "Ctrl-C stops it and keeps nothing; --max-wall TIME gives up then and keeps what ran")
        print(f"still running after {format_quantity(elapsed, 'time')}: {where}, {engine.event_count} events; "
              f"{left}. {end}", file=sys.stderr, flush=True)
        return max(elapsed * 2, 1.0)

    return {"wall_time": limit, "progress": (PROGRESS_AFTER, tell)}


def _stopped_early(a, r) -> None:
    if r.stop_reason == "wall_time":
        of = f" of {a.duration}" if a.duration else ""
        print(f"stopped after {format_quantity(float(to_base(a.max_wall, 'time')), 'time')} of real time "
              f"at t = {format_quantity(r.end_time, 'time')}{of} ({r.event_count} events): the results cover that much",
              file=sys.stderr)


def cmd_run(a) -> int:
    m = _load_model(a)
    r = m.run(duration=a.duration, seed=a.seed, warmup=a.warmup, items=a.items, log_level=a.log_level,
              realtime_factor=a.realtime_factor, **_watch(a))
    _stopped_early(a, r)
    if a.log:
        r.event_log.write(a.log)
        if not r.event_log.rows():
            print(f"note: {a.log} is empty: nothing is logged at level {a.log_level}; items are logged at "
                  f"--log-level trace", file=sys.stderr)
    if a.save:
        Path(a.save).write_text(r.to_json(include_model=True), encoding="utf-8")
    if a.charts:
        written = analysis.charts(r, a.charts)
        if not written:
            print("note: --charts wrote nothing: charts need matplotlib, which is an extra (in this project "
                  "`uv run --extra charts proxim run ...`; elsewhere pip install 'proxim[charts]')", file=sys.stderr)
        for p in written:
            print(f"wrote {p}", file=sys.stderr)
    if a.format == "json":
        print(analysis.report(r, fmt="json"))
    else:
        print(analysis.report(r, title=a.title))
    return 0


def _parse_window(text: str | None):
    if not text:
        return None
    if ":" not in text:
        raise ProximError("--window must be START:END, e.g. '1 h:3 h'")
    lo, hi = text.split(":", 1)
    try:
        w = (float(to_base(lo, "time")), float(to_base(hi, "time")))
    except Exception as e:
        raise ProximError(f"--window: {e}") from None
    if w[0] >= w[1]:
        raise ProximError(f"--window must start before it ends (got {text!r})")
    if w[0] < 0:
        raise ProximError("--window cannot start before 0")
    return w


def cmd_diagram(a) -> int:
    """Draw a model: SVG, DOT, PNG, Mermaid, D2, Excalidraw or draw.io, or an animation (HTML or SMIL SVG)."""
    from . import diagram, diagram_export
    out = a.out
    ext = Path(out).suffix.lstrip(".").lower() if out else ""
    ext_fmt = EXT_FORMATS.get(ext, ext) if ext else None
    fmt = EXT_FORMATS.get(a.format, a.format) if a.format else None
    if fmt and ext_fmt and ext_fmt in DIAGRAM_FORMATS and ext_fmt != fmt:
        print(f"note: writing {fmt} into a .{ext} file (--format wins over the extension)", file=sys.stderr)
    if a.render:
        if fmt not in (None, "d2", "svg"):
            raise ProximError("--render draws the D2 export with a D2 engine and writes SVG: use --format d2 and a .svg output")
        fmt = "d2"
    if a.layout and not (a.render or fmt == "d2"):
        print("note: --layout and --sketch only apply to the d2 format", file=sys.stderr)
    fmt = fmt or ext_fmt or ("html" if a.animate else "svg")
    if fmt not in DIAGRAM_FORMATS:
        raise ProximError(f"cannot write {fmt!r}: formats are {', '.join(DIAGRAM_FORMATS)} "
                          f"(extensions .svg .dot .png .html .mmd .d2 .excalidraw .drawio; Graphviz makes PDF from --format dot)")
    animate = a.animate or fmt == "html"
    if animate and fmt not in ("html", "svg"):
        raise ProximError(f"an animation is written as .html (interactive) or .svg (SMIL, no script), not {fmt}")
    if not animate and (a.window or a.seconds is not None or a.max_events != 40_000):
        print("note: --window, --seconds and --max-events only apply with --animate", file=sys.stderr)
    window = _parse_window(a.window) if animate else None
    if animate and a.max_events < 1:
        raise ProximError("--max-events must be at least 1")
    seconds = 30.0
    if animate and fmt == "svg" and a.seconds is not None:
        try:
            seconds = float(to_base(a.seconds, "time"))
        except Exception:
            raise ProximError(f"--seconds must be a number of seconds (units allowed, e.g. '45 s'), not {a.seconds!r}") from None
        try:
            diagram_export._check_seconds(seconds)
        except diagram.AnimationError as e:
            raise ProximError(f"--seconds: {e}") from None
    if a.model.endswith(".json"):
        data = json.loads(Path(a.model).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "components" not in data or "model" not in data:
            raise ProximError(f"{a.model} is not a results JSON saved with `proxim run --save`")
        r = Results.from_dict(data)
        if not r.model_dict:
            raise ProximError("this results JSON carries no model; save it with `proxim run --save` or give the model YAML")
        m = Model.from_dict(r.model_dict)
    else:
        m = _load_model(a)
        r = None
        if a.results:
            r = Results.from_dict(json.loads(Path(a.results).read_text(encoding="utf-8")))
        elif a.duration or a.items or ((animate or a.max_wall is not None) and m.is_finite()):
            # a fixed batch needs no end named: an animation of it runs it; a plain picture is of the structure
            level = "trace" if animate else "off"
            r = m.run(duration=a.duration, warmup=a.warmup, seed=a.seed, items=a.items, log_level=level,
                      log_max_rows=None if animate else 0, **_watch(a))
            _stopped_early(a, r)
            did = (f"{format_quantity(r.end_time, 'time')} of {a.duration or 'the run'} (stopped by --max-wall)"
                   if r.stop_reason == "wall_time" else f"duration {a.duration or '-'}")
            print(f"ran {m.name}: {did}, warmup {a.warmup or 0}, seed {a.seed}, "
                  f"{r.event_count} events", file=sys.stderr)
        elif a.max_wall is not None:
            print("note: --max-wall limits a run, and nothing is run without --duration or --items", file=sys.stderr)
    if animate:
        if r is None:
            raise ProximError("an animation needs a run: give --duration (or --items), or a results JSON saved with "
                              "`proxim run --log-level trace --save`")
        stats: dict = {}
        try:
            if fmt == "svg":
                text = diagram_export.animated_svg(m, r, title=a.title, seconds=seconds, max_rows=a.max_events,
                                                   window=window, stats=stats)
            else:
                text = diagram.animation_html(m, r, title=a.title, max_rows=a.max_events, window=window, stats=stats)
        except diagram.AnimationError as e:
            raise ProximError(str(e)) from None
        if stats.get("truncated"):
            print(f"note: the file holds the first {stats['rows_animated']} of {stats['rows_in_window']} animation rows "
                  f"(create/send/receive/complete/drop; {stats['coverage']:.1%} of the run, up to t = "
                  f"{format_quantity(stats['t1'], 'time')}); use --window to pick an interval or raise --max-events",
                  file=sys.stderr)
        for w in stats.get("warnings", []):
            print(f"note: {w}", file=sys.stderr)
        if fmt == "svg":
            print(f"animated SVG: {stats['tokens']} items over {seconds:g} s of replay (simulated "
                  f"{format_quantity(stats['t0'], 'time')} to {format_quantity(stats['t1'], 'time')})", file=sys.stderr)
    elif fmt == "dot":
        text = diagram.to_dot(m, r)
    elif fmt == "d2":
        text = diagram_export.to_d2(m, r, title=a.title, layout=a.layout, sketch=a.sketch)
        if a.render:
            from .d2render import render_d2
            text, engine = render_d2(text, layout=a.layout, sketch=a.sketch)
            print(f"rendered with {engine}", file=sys.stderr)
            fmt = "svg"
    elif fmt in diagram_export.FORMATS:
        text = getattr(diagram_export, "to_" + fmt)(m, r, title=a.title)
    elif fmt == "png":
        try:
            import cairosvg
        except ImportError:
            raise ProximError("PNG output needs cairosvg: pip install cairosvg (or write .svg)") from None
        if not out:
            raise ProximError("PNG output needs --out FILE.png")
        cairosvg.svg2png(bytestring=diagram.render_svg(m, r, title=a.title, max_columns=a.max_columns).encode(), write_to=out, output_width=a.width)
        print(f"wrote {out}", file=sys.stderr)
        return 0
    else:
        text = diagram.render_svg(m, r, title=a.title, max_columns=a.max_columns)
    if out:
        Path(out).write_text(text, encoding="utf-8")
        size = f"{len(text) // 1024} KB" if len(text) >= 1024 else f"{len(text)} bytes"
        print(f"wrote {out} ({size}, {fmt})", file=sys.stderr)
    else:
        print(text)
    return 0


DIAGRAM_FORMATS = ("svg", "dot", "png", "html", "mermaid", "d2", "excalidraw", "drawio")
EXT_FORMATS = {"mmd": "mermaid", "mermaid": "mermaid", "xml": "drawio", "json": "excalidraw"}


def cmd_live(a) -> int:
    """Run a model, paced to the wall clock, and serve a live view of it in the browser (VIS-7)."""
    from .live import LiveServer
    import time as _time
    import webbrowser
    m = _load_model(a)
    if a.speed is not None and a.speed < 0:
        raise ProximError("--speed cannot be negative (0 means unpaced)")
    if not a.duration and not a.items:
        raise ProximError("a live run needs --duration or --items to stop at")
    try:
        srv = LiveServer(m, duration=a.duration, seed=a.seed, warmup=a.warmup, items=a.items, speed=a.speed,
                         host=a.host, port=a.port, title=a.title, start="now" if a.no_wait else "viewer")
        url = srv.start()
    except OSError as e:
        raise ProximError(f"cannot listen on {a.host}:{a.port}: {e} (pick another --port, or 0 for a free one)") from None
    pace = "unpaced" if not a.speed else ("real time" if a.speed == 1 else f"{format_quantity(a.speed, 'time')} of simulated time per second")
    print(f"live view of {m.name} at {url}  ({pace}" + (f", {a.duration} planned" if a.duration else "") + ")", file=sys.stderr)
    if a.no_wait:
        print("the run has started", file=sys.stderr)
    else:
        print("the run starts when the first browser opens the page (--no-wait to start now)", file=sys.stderr)
    if a.open:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - no browser is not an error here
            print("note: could not open a browser; open the URL yourself", file=sys.stderr)
    r = None
    try:
        while not srv.finished:  # not srv.state: it turns "done" just before the results are final
            srv.wait(0.5)
        r = srv.results
    except KeyboardInterrupt:
        print("\nstopping the run", file=sys.stderr)
        srv.stop()
        r = srv.wait(10)
    if r is None and srv.state != "failed" and srv.note:
        srv.close()
        print(srv.note, file=sys.stderr)        # stopped while waiting for a viewer: nothing ran, nothing failed
        return 0
    if srv.state == "failed" or r is None:
        srv.close()
        raise ProximError(f"the live run failed: {srv.error or 'no results'}")
    print(f"run finished: {r.stop_reason} at t = {format_quantity(r.end_time, 'time')}, {r.event_count} events, "
          f"{srv.status()['viewers_ever']} viewer(s)", file=sys.stderr)
    if a.save:
        Path(a.save).write_text(r.to_json(include_model=True), encoding="utf-8")
        print(f"wrote {a.save}", file=sys.stderr)
    if a.format == "json":
        print(analysis.report(r, fmt="json"))
    else:
        print(analysis.report(r, title=a.title))
    sys.stdout.flush()                          # a piped report must not wait for the server to be quit
    if not a.exit_when_done:
        print(f"still serving the page, results.json, report.md and the coloured diagram.svg at {url}; "
              f"press Ctrl-C to quit (--exit-when-done to quit at once)", file=sys.stderr)
        try:
            while True:
                _time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    srv.close()
    return 0


def cmd_report(a) -> int:
    r = Results.from_dict(json.loads(Path(a.results).read_text(encoding="utf-8")))
    print(analysis.report(r, fmt=a.format if a.format == "json" else "markdown", title=a.title))
    return 0


def cmd_experiment(a) -> int:
    m = _load_model(a)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    scenarios: list[Scenario] = []
    swept: dict[str, list] = {}
    for sw in a.sweep or []:
        path, values = sw.split("=", 1)
        swept[path.strip()] = [_val(v) for v in values.split(",")]
    if a.grid and len(swept) > 1:
        from .experiments import grid
        scenarios.extend(grid(swept))
    else:
        for path, values in swept.items():
            scenarios.extend(sweep(path, values))
        if len(swept) > 1:
            n = 1
            for values in swept.values():
                n *= len(values)
            print(f"note: {len(swept)} sweeps, each run on its own with the other settings as the model has them "
                  f"({len(scenarios)} scenarios); add --grid for every combination ({n} scenarios)", file=sys.stderr)
    for sc in a.scenario or []:
        name, _, ov = sc.partition(":")
        scenarios.append(Scenario(name.strip(), _parse_overrides(ov.split(";") if ov else [])))
    if not scenarios:
        scenarios = [Scenario("base")]
    for sc in scenarios:                    # a mistake in any scenario's settings is found before the first run
        if sc.overrides:
            try:
                m.with_overrides(sc.overrides)
            except ProximError as e:
                raise ProximError(f"scenario {sc.name!r}: {e}. Nothing was run") from None
    derived = {}                            # --metric 'name=m["a"] / m["b"]': a figure worked out from the others
    for i, met in enumerate(a.metric or []):
        name, sep, expr = met.partition("=")
        if sep and "m[" in expr:
            derived[name.strip()] = expr.strip()
            a.metric[i] = name.strip()
    if a.metric and a.replications * len(scenarios) > 2:
        # a misspelt metric is found on one run of the first scenario and one of the last, not after all of them
        seen: set[str] = set()
        for sc in {id(x): x for x in (scenarios[0], scenarios[-1])}.values():
            probe = m.with_overrides(sc.overrides) if sc.overrides else m
            flat = probe.run(duration=cfg.duration, warmup=cfg.warmup or 0.0, items=cfg.items, seed=a.seed,
                             log_level="off").metrics_flat()
            for expr in derived.values():
                from .experiments import derived_metric
                derived_metric(expr, flat)
            seen |= set(flat) | set(derived)
        for met in a.metric:
            if met not in seen:
                from .errors import MetricError, unknown_metric
                raise MetricError(unknown_metric(met, seen) + f". Nothing else was run: this was found on one run of "
                                  f"{'the first and last scenarios' if len(scenarios) > 1 else 'the model'}")
    exp = run_experiment(m, scenarios, a.replications, cfg, base_seed=a.seed, parallel=not a.no_parallel)
    for rs in exp.scenarios.values():
        for name, expr in derived.items():
            rs.derive(name, expr)
    metrics = a.metric or ["throughput"] + [k for k in next(iter(exp.scenarios.values())).metrics() if k.endswith("latency.mean")]
    if a.store:
        eid = ResultsStore(a.store).save_experiment(exp, m)
        print(f"saved experiment {eid} to {a.store}", file=sys.stderr)
    known = {k for rs in exp.scenarios.values() for k in rs.metrics()}
    for met in metrics:
        if met not in known:
            from .errors import MetricError, unknown_metric
            raise MetricError(unknown_metric(met, known))
    if a.format == "json":
        comps = {met: exp.comparisons(met) for met in metrics} if len(exp.scenarios) > 1 else {}
        _emit({"base": next(iter(exp.scenarios)),
               "scenarios": {k: {"overrides": v.scenario.overrides, "seeds": v.seeds} for k, v in exp.scenarios.items()},
               "table": {met: exp.table(met) for met in metrics},
               "comparisons": {met: c for met, c in comps.items() if c}}, "json")
    else:
        make = analysis.experiment_compact if a.compact else analysis.experiment_report
        print(make(exp, metrics, title=f"Experiment: {m.name}"))
    return 0


def cmd_swap_compare(a) -> int:
    from .sil import swap_comparison, swap_report
    m = Model.load(a.model)
    settings = _parse_overrides(getattr(a, "override", None))
    if settings:                                # both sides of the comparison run with them
        m = m.with_overrides(settings)
    swaps = _parse_swaps([a.swap])
    (component, replacement), = swaps.items()
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    res = swap_comparison(m, component, replacement, cfg, a.replications, base_seed=a.seed, metrics=a.metric,
                          parallel=not a.no_parallel)
    exp = res.pop("experiment")
    if a.store:
        eid = ResultsStore(a.store).save_experiment(exp, m, label=f"swap:{component}")
        print(f"saved experiment {eid} to {a.store}", file=sys.stderr)
    if a.format == "json":
        _emit(res, "json")
    else:
        print(swap_report(res, title=f"Real code in the loop: {component} ({m.name})"))
    return 0


def cmd_sensitivity(a) -> int:
    m = _load_model(a)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    res = analysis.sensitivity(m, cfg, a.objective, not a.maximize, a.replications, a.speedup, a.capacity_delta,
                               parallel=not a.no_parallel, base_seed=a.seed)
    res.pop("experiment", None)
    if a.format == "json":
        _emit(res, "json")
    else:
        dim = analysis.metric_dimension(a.objective)
        print(f"# Sensitivity of {a.objective} (baseline {_f(res['baseline']['mean'], dim)})\n")
        print("| rank | knob | change | improvement | relative | CI low | CI high | significant |")
        print("|---|---|---|---|---|---|---|---|")
        none = []
        shown_rank = 0
        for r in res["ranking"]:
            if abs(r["improvement"]) < 1e-9 and abs(r["ci_high"] - r["ci_low"]) < 1e-9:
                none.append(r["path"])
                continue
            rel = f"{r['relative_improvement']:.1%}" if r["relative_improvement"] is not None else "-"
            wide = abs(r["ci_high"] - r["ci_low"]) > 2 * abs(r["improvement"])
            sig = ("yes" if r["significant"] else "no") + (" (wide CI: more replications)" if wide else "")
            shown_rank += 1                 # the knobs with no effect are listed under the table, not numbered in it
            print(f"| {shown_rank} | {r['path']} | {json.dumps(r['change'])} | {_f(r['improvement'], dim)} | {rel} | "
                  f"{_f(r['ci_low'], dim)} | {_f(r['ci_high'], dim)} | {sig} |")
        if none:
            print(f"\n{len(none)} knob(s) had no measurable effect: {', '.join(none)}")
        shown = [r for r in res["ranking"] if r.get("improvement") is not None]
        if shown and not a.maximize and all(r["improvement"] < 0 for r in shown):
            print("\nnote: every change shown made the objective larger and is ranked as a loss, because a smaller "
                  "objective is taken to be better. If larger is better (a throughput), pass --maximize.")
    return 0


def cmd_optimize(a) -> int:
    m = _load_model(a)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    space = _val(a.space)
    objective: Any = a.objective
    if objective.strip().startswith("{"):
        objective = _val(objective)
    constraints = _val(a.constraints) if a.constraints else None
    res = optimize(m, space, objective, cfg, not a.maximize, a.trials, a.replications, a.method, a.seed, constraints,
                   parallel=not a.no_parallel, refine=a.refine)
    if a.save_model and res.get("model"):
        Model.from_dict(res["model"]).save(a.save_model)
    if a.format == "json":
        _emit(res, "json")
    else:
        print(f"# Optimization ({res['method']}, {len(res['trials'])} trials, {res['n_feasible']} feasible)\n")
        if res["best"]:
            dim = analysis.metric_dimension(objective) if isinstance(objective, str) else None
            best = res["best"]["objective"]["mean"]
            print(f"best: {json.dumps(res['best']['params'])} -> "
                  f"{format_quantity(best, dim) if dim else format(best, '.4g')}\n")
        print(f"| params | {a.objective if not a.objective.strip().startswith('{') else 'objective'} "
              f"({'maximized' if a.maximize else 'minimized'}) | feasible |")
        print("|---|---|---|")
        for t in sorted(res["trials"], key=lambda t: t["objective"]["mean"] if t["objective"]["mean"] is not None else float("inf")):
            dim = analysis.metric_dimension(a.objective) if not a.objective.strip().startswith("{") else None
            failed = "; ".join(
                f"{c['metric']} = {_f(c['value'], analysis.metric_dimension(str(c['metric'])))}"
                + (f" under {_f(float(c['min']), analysis.metric_dimension(str(c['metric'])))}" if c.get("min") is not None and c["value"] is not None and c["value"] < c["min"] else "")
                + (f" over {_f(float(c['max']), analysis.metric_dimension(str(c['metric'])))}" if c.get("max") is not None and c["value"] is not None and c["value"] > c["max"] else "")
                for c in t.get("constraints") or [] if not c.get("satisfied"))
            print(f"| {json.dumps(t['params'])} | {_f(t['objective']['mean'], dim)} | "
                  f"{'yes' if t['feasible'] else 'no: ' + failed if failed else t['feasible']} |")
        for note in res.get("notes") or []:
            print(f"\nnote: {note}")
    return 0


def cmd_advise(a) -> int:
    from .advise import advise
    m = _load_model(a)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    res = advise(m, _val(a.space), cfg, a.benefit, a.better, a.cost, a.per, a.count, a.method, a.trials,
                 a.replications, a.seed, tolerance=a.tolerance, check_ranges=not a.no_ranges, parallel=not a.no_parallel,
                 constraints=_val(a.constraints) if a.constraints else None,
                 watch=[({"metric": w.rsplit("=", 1)[0], "better": w.rsplit("=", 1)[1]} if "=" in w else w)
                        for w in a.watch or []] or None)
    if a.format == "json":
        _emit(res, "json")
    else:
        print(res["text"])
    return 0


IMPORTERS = {"csv": import_csv, "github_actions": import_github_actions, "gitlab_ci": import_gitlab_ci, "fio": import_fio,
             "blktrace": import_blktrace, "iperf3": import_iperf3, "ping": import_ping}


def cmd_import(a) -> int:
    if (a.device or a.process) and a.kind != "blktrace":
        raise ProximError("--device and --process belong to a blktrace import; they do not apply to " + a.kind)
    if (a.column or a.where) and a.kind != "csv":
        raise ProximError("--column and --where belong to a csv import; they do not apply to " + a.kind)
    if a.kind == "blktrace":
        bad = [d for d in a.device or [] if "=" not in d]
        if bad:
            raise ProximError(f"--device {bad[0]!r} must look like MAJ,MIN=NAME (for example 8,0=sda)")
        run = import_blktrace(a.source, devices=dict(d.split("=", 1) for d in a.device or []), processes=a.process)
        given = {d.split("=", 1)[0] for d in a.device or []}
        for num, name in (run.metadata.get("devices") or {}).items():
            if num not in given and name in run.components():
                how = "its number" if name == num else "the name in the trace's summary, which is the trace file's"
                print(f"note: device {num} is called {name!r} ({how}); --device {num}=NAME names its components, "
                      f"so they match a model's without --map", file=sys.stderr)
    elif a.kind == "csv":
        roles = ("component", "start", "end", "duration", "wait", "size", "kind")
        cols, where = {}, {}
        for c in a.column or []:
            role, _, name = c.partition("=")
            if role not in roles or not name:
                raise ProximError(f"--column {c!r} must look like ROLE=COLUMN, ROLE one of {', '.join(roles)} "
                                  f"(component may be several columns: component=file,test)")
            cols[role + "_col"] = name
        for w in a.where or []:
            col, eq, val = w.partition("=")
            if not eq:
                raise ProximError(f"--where {w!r} must look like COLUMN=VALUE")
            where[col] = val
        run = import_csv(a.source, where=where or None, **cols)
        if run.metadata.get("ignored_columns"):
            print(f"note: columns not used: {', '.join(run.metadata['ignored_columns'])} (--column component=A,B makes "
                  f"the component from several columns; --where COLUMN=VALUE keeps only those rows)", file=sys.stderr)
    elif a.kind in ("github_actions", "gitlab_ci") and "/" in a.source and not Path(a.source).exists() \
            and not a.source.lstrip().startswith(("[", "{")):
        # not a file: a repository (owner/name) or a GitLab project path, fetched from the server
        from .importers import fetch_github_actions, fetch_gitlab_ci
        opts = {"limit": a.limit} | ({"host": a.host} if a.kind == "gitlab_ci" and a.host else {})
        if a.kind == "github_actions":
            run = import_github_actions(fetch_github_actions(a.source, **opts))
        else:
            run = import_gitlab_ci(fetch_gitlab_ci(a.source, **opts))
        print(f"note: fetched {a.source} from the server (the most recent {a.limit} "
              f"{'workflow runs' if a.kind == 'github_actions' else 'finished jobs'} at most)", file=sys.stderr)
    else:
        run = IMPORTERS[a.kind](a.source)
    run.use_content_id()
    if a.out:
        run.save(a.out)
        print(f"saved measurement run {run.id} ({len(run.records)} records) to {a.out}", file=sys.stderr)
    out = {"id": run.id, "source": run.source, "components": run.components(), "records": len(run.records),
           "summary": run.summary(compact=True)}
    if run.metadata:
        out["metadata"] = run.brief_metadata()
    many = len(out["components"]) - IMPORT_SHOWN
    if a.format != "json" and many > 0:
        # a csv with a component per row (a test, a job): the first few say what was read, the file has them all
        keep = out["components"][:IMPORT_SHOWN]
        out["components"] = [*keep, f"... and {many} more"]
        out["summary"] = {k: v for k, v in out["summary"].items() if k in keep}
    if a.format != "json":
        out = _short_floats(out)           # six significant digits read better than seventeen
    _emit(out, "json" if a.format == "json" else "yaml")
    if a.format != "json" and many > 0:
        print(f"note: the first {IMPORT_SHOWN} of {IMPORT_SHOWN + many} components are shown; --format json prints "
              f"them all" + (f", and so does `proxim measurements {a.out}`" if a.out else ""), file=sys.stderr)
    if a.format != "json" and a.out:
        print(f"(`proxim measurements {a.out}` prints this as a table)", file=sys.stderr)
    return 0


def _load_run(path) -> MeasurementRun:
    try:
        return MeasurementRun.load(path)
    except FileNotFoundError:
        raise ProximError(f"no such measurement run: {path} (a JSON file written by `proxim import ... --out`)") from None
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise ProximError(f"{path} is not a measurement run written by `proxim import` ({type(e).__name__}: {e})") from None


def cmd_propose(a) -> int:
    if a.run is None:                                   # `propose --sweep A B C --prefix p`: --sweep took them all
        if not a.sweep:
            raise ProximError("propose needs a measurement run: proxim propose RUN --prefix PREFIX")
        a.run, a.sweep = a.sweep[0], a.sweep[1:]
        print(f"note: the per-component specs come from the first run, {a.run}; the others only shape the load curve",
              file=sys.stderr)
    run = _load_run(a.run)
    specs, fits = propose_specs(run, a.prefix, a.author, tz_offset_hours=a.tz_offset, burst_window=a.burst_window,
                                jobs_as_steps=a.jobs_as_steps)
    curve = None
    if a.sweep:
        from .importers import propose_load_curve
        try:
            spec, curve = propose_load_curve([run] + [_load_run(p) for p in a.sweep], a.prefix, author=a.author)
        except ValueError as e:
            raise ProximError(str(e)) from None
        specs.append(spec)
    if a.save:
        lib = default_library()
        for s in specs:
            p = lib.add(s, overwrite=True)
            print(f"saved {s.name} -> {p}", file=sys.stderr)
    shown = [s.to_dict() for s in specs]
    if not a.full:
        shown = [_summarize_samples(d) for d in shown]
        for f in fits:
            f.pop("alternatives", None)
    out = {"specs": shown, "fits": fits}
    if curve:
        out["load_curve"] = curve if a.format == "json" else _short_floats(curve)
    _emit(out, "json" if a.format == "json" else "yaml")
    if not a.full:
        print("(empirical sample lists are summarized; pass --full to print them, --save to write them)", file=sys.stderr)
    return 0


from .distributions import summarize_samples as _summarize_samples


def _parse_metric_map(items: list[str] | None) -> dict | None:
    """--map components.x.service.mean=comp:duration:mean  ->  {path: (comp, field, stat)}"""
    if not items:
        return None
    out = {}
    for it in items:
        if "=" in it and ":" not in it.split("=", 1)[1]:
            # a measured number given outright: last_completion=18.8s (a batch's finishing time against a stopwatch)
            path, rhs = (x.strip() for x in it.split("=", 1))
            try:
                out[path] = ("given", "given", repr(float(to_base(rhs, analysis.metric_dimension(path) or "dimensionless"))))
                continue
            except Exception:
                raise ProximError(f"map {it!r}: {rhs!r} is neither a number for {path} nor "
                                  f"<measured component>:<duration|wait>:<stat>") from None
        if "=" not in it or ":" not in it.split("=", 1)[1]:
            raise ProximError(f"map {it!r} must look like <metric path>=<measured component>:<duration|wait>:<stat>, or "
                              f"<metric path>=<measured component>:<fact> for a recorded number such as iops")
        path, rhs = it.split("=", 1)
        if rhs.count(":") == 1:
            comp, stat = rhs.split(":")
            out[path.strip()] = (comp.strip(), "fact", stat.strip())
            continue
        comp, field, stat = rhs.rsplit(":", 2)
        field = {"service": "duration", "durations": "duration", "waits": "wait"}.get(field.strip(), field.strip())
        if field not in ("duration", "wait", "bandwidth"):
            raise ProximError(f"map {it!r}: the measured field must be duration or wait (measurement records of kind "
                              f"'service' are durations), not {field!r}")
        out[path.strip()] = (comp.strip(), field, stat.strip())
    return out


def cmd_compare(a) -> int:
    from .validation import compare_to_measurements, metric_map_for
    m = _load_model(a)
    run = _load_run(a.run)
    r = m.run(duration=a.duration, warmup=a.warmup, seed=a.seed, items=a.items, log_level="off", log_max_rows=0)
    from .validation import no_match_message
    mm = _parse_metric_map(a.map) or metric_map_for(r, run)
    if not mm:
        raise ProximError(no_match_message(r, run) + " On the command line: "
                          "--map components.brain_poll.batch_age.p50=brain-pickup:duration:p50, or a measured fact: "
                          "--map components.disk.throughput=sda/read:iops")
    cmp = compare_to_measurements(r, run, mm)
    if a.format == "json":
        _emit(cmp, "json")
        return 0
    rows = []
    for path, row in cmp["metrics"].items():
        p_, mv = row.get("predicted"), row.get("measured")
        rel = row.get("relative_error")
        dim = analysis.metric_dimension(path)
        lo, hi = row.get("measured_low"), row.get("measured_high")
        rng = f"{_f(lo, dim)} to {_f(hi, dim)}" + ("" if row.get("within_measured") is None else
                                                    " (prediction inside)" if row["within_measured"] else " (outside)") if lo is not None else "-"
        rows.append([path, _f(p_, dim), _f(mv, dim), rng, ("negligible" if row.get("negligible") else f"{rel + 0.0 if abs(rel) >= 0.0005 else 0.0:+.1%}") if rel is not None else "-",
                     str(row.get("n_measured", "")),
                     str(row.get("n_simulated") if row.get("n_simulated") is not None else "-")])
    print(f"# Compare: {m.name} vs measurement {run.id}\n")
    print(analysis._table(["metric", "predicted", "measured", "measured 95% range", "rel error", "n measured", "n simulated"], rows))
    print(f"\nscore (mean abs relative error): {cmp['score']:.3f}" if cmp.get("score") is not None else "")
    _print_warnings(cmp)
    return 0


def cmd_metrics(a) -> int:
    """Every metric path of a run (or a saved run JSON) with its value and dimension."""
    if a.model.endswith(".json"):
        r = Results.from_dict(json.loads(Path(a.model).read_text(encoding="utf-8")))
    else:
        m = _load_model(a)
        r = m.run(duration=a.duration, warmup=a.warmup, seed=a.seed, items=a.items, log_level="off", log_max_rows=0)
    flat = r.metrics_flat(max_depth=5)
    rows = {k: v for k, v in flat.items() if not a.filter or any(f in k for f in a.filter)}
    if a.format == "json":
        _emit({k: {"value": v, "dimension": analysis.metric_dimension(k)} for k, v in rows.items()}, "json")
        return 0
    print(analysis._table(["metric", "value", "dimension"],
                          [[k, _f(v, analysis.metric_dimension(k)), analysis.metric_dimension(k) or "-"] for k, v in rows.items()]))
    return 0


def _print_warnings(cmp: dict) -> None:
    for w in cmp.get("warnings") or []:
        print(f"\nwarning: {w}")


def _parse_space(items: list[str]) -> dict:
    """--space path=low:high (float, or int when both are integers) | path=scale:low:high (multiply what is
    there, so a distribution keeps its shape) | path=a,b,c (choice)"""
    out = {}
    for it in items or []:
        if "=" not in it:
            raise ProximError(f"space {it!r} must look like path=low:high or path=a,b,c")
        path, rhs = it.split("=", 1)
        if rhs.startswith("scale:"):
            lo, hi = rhs[len("scale:"):].split(":", 1)
            out[path.strip()] = {"type": "scale", "low": float(_val(lo)), "high": float(_val(hi))}
        elif ":" in rhs:
            lo, hi = rhs.split(":", 1)
            try:
                lo_v, hi_v = (to_base(v, None) if isinstance(v, str) else v for v in (_val(lo), _val(hi)))
            except Exception as e:  # noqa: BLE001 - a bound that is neither a number nor a quantity
                raise ProximError(f"space {it!r}: {e}") from None
            kind = "int" if isinstance(lo_v, int) and isinstance(hi_v, int) else "float"
            out[path.strip()] = {"type": kind, "low": lo_v, "high": hi_v}
        else:
            out[path.strip()] = {"type": "choice", "values": [_val(v) for v in rhs.split(",")]}
    if not out:
        raise ProximError("calibrate needs at least one --space path=low:high")
    return out


def cmd_calibrate(a) -> int:
    from .validation import calibrate
    m = _load_model(a)
    run = _load_run(a.run)
    cfg = RunConfig(duration=a.duration, warmup=a.warmup, items=a.items)
    store = ResultsStore(a.store) if a.store else None
    try:
        res = _calibrate_cli(calibrate, m, run, cfg, store, a)
    except ValueError as e:
        raise ProximError(str(e)) from None
    return _calibrate_report(res, a)


def _calibrate_cli(calibrate, m, run, cfg, store, a):
    return calibrate(m, run, _parse_space(a.space), cfg, trials=a.trials, replications=a.replications, method=a.method,
                    seed=a.seed, metrics=a.metric, metric_map=_parse_metric_map(a.map), parallel=not a.no_parallel,
                    store=store, label=a.label or "")


def _calibrate_report(res, a) -> int:
    m, run, store = _load_model(a), _load_run(a.run), a.store
    if store is not None and res.get("calibration_id"):
        print(f"saved calibration {res['calibration_id']} to {a.store}", file=sys.stderr)
    if a.format == "json":
        res.pop("trials", None) if not a.full else None
        _emit(res, "json")
        return 0
    best = res.get("best") or {}
    print(f"# Calibrate: {m.name} against measurement {run.id}\n")
    print(f"best overrides: {json.dumps(best.get('overrides'))}")
    cmp = res.get("comparison") or {}
    base = (res.get("baseline") or {}).get("metrics") or {}
    rows = []
    for path, row in (cmp.get("metrics") or {}).items():
        dim = analysis.metric_dimension(path)
        b = base.get(path, {})
        rows.append([path, _f(b.get("predicted"), dim), _f(row.get("predicted"), dim), _f(row.get("measured"), dim),
                     f"{b['relative_error']:+.1%}" if b.get("relative_error") is not None else "-",
                     f"{row['relative_error']:+.1%}" if row.get("relative_error") is not None else "-"])
    if rows:
        print("\n" + analysis._table(["metric", "before", "after", "measured", "rel error before", "rel error after"], rows))
        score, bscore = cmp.get("score"), (res.get("baseline") or {}).get("score")
        if score is not None:
            print(f"\nscore before calibration: {bscore:.3f}" if bscore is not None else "")
            print(f"score after calibration (mean abs relative error): {score:.3f}"
                  + ("" if res.get("improved") else "  <- no improvement"))
            residual = [(path, row["relative_error"]) for path, row in (cmp.get("metrics") or {}).items()
                        if row.get("relative_error") is not None and abs(row["relative_error"]) > 0.25]
            if residual and any(isinstance(v, dict) and set(v) == {"scale"} for v in (best.get("overrides") or {}).values()):
                worst = max(residual, key=lambda t: abs(t[1]))
                print(f"\nnote: {worst[0]} is still {worst[1]:+.0%} off. A scale stretches the stub's distribution without "
                      f"changing its shape; when the measured spread differs from the stub's (for example a constant real "
                      f"duration against a fitted lognormal), build the stub from the measurements instead: "
                      f"`proxim propose {a.run}` or `--space path=low:high` to replace the distribution.")
        else:
            print("\nscore after calibration: none of the mapped metrics had a measured value")
        _print_warnings(cmp)
    return 0


def cmd_history(a) -> int:
    from .validation import calibration_history
    h = calibration_history(ResultsStore(a.store), spec=a.spec, path=a.path, component=a.component, model=a.model)
    if a.format == "json":
        _emit(h, "json")
        return 0
    print(f"# Calibration history: {a.store}\n")
    if not h["entries"]:
        print("no calibrations recorded" + (f" for {a.spec}" if a.spec else ""))
        return 0
    rows = [[e["created"], e["label"] or "-", e["spec"] or "-", e["path"], _f(e["value"].get("mean")) if e["value"].get("mean") is not None else "-",
             json.dumps(e["override"]), f"{e['score']:.3f}" if e["score"] is not None else "-", e["measurement_id"]]
            for e in h["entries"]]
    print(analysis._table(["when", "label", "spec", "path", "mean", "override", "score", "measurement"], rows))
    drift = [[k, p, str(g["n"]), _f(g["first"]["mean"]) if g["first"]["mean"] is not None else "-",
              _f(g["last"]["mean"]) if g["last"]["mean"] is not None else "-",
              f"{g['relative_change']:+.1%}" if g.get("relative_change") is not None else "-"]
             for k, params in h["drift"].items() for p, g in params.items()]
    print("\n## Drift (first to last calibration)\n")
    print(analysis._table(["spec or component", "parameter", "n", "first mean", "last mean", "change"], drift))
    return 0


def cmd_specs(a) -> int:
    from .specs import Library, SpecError
    dirs = list(a.library or [])
    if a.model:
        dirs += [str(Path(a.model).resolve().parent / d) for d in (Model.load(a.model).library_dirs or [])]
    lib = Library(extra_dirs=dirs) if dirs else default_library()
    try:
        return _specs(a, lib)
    except SpecError as e:
        raise ProximError(f"{e}. Specs outside the built-in and user libraries are found with --library DIR, "
                          f"--model MODEL.yaml (its `library:` entries) or the PROXIM_LIBRARY environment variable") from None


def _specs(a, lib) -> int:
    if a.action == "list":
        for s in lib.list(type=a.type, prefix=a.prefix):
            print(f"{s.name:40s} {s.type:24s} {s.provenance.source:12s} {s.description}")
    elif a.action == "show":
        print(lib.resolve(a.name).to_yaml())
    elif a.action == "search":
        for s in lib.search(a.name):
            print(f"{s.name:40s} {s.type:24s} {s.description}")
    return 0


def _short_floats(obj):
    if isinstance(obj, float):
        return float(f"{obj:.6g}")
    if isinstance(obj, dict):
        return {k: _short_floats(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_short_floats(v) for v in obj]
    return obj


_FACT_DIMS = {"pass_time": "time", "bandwidth": "data_rate", "block_size": "data", "mean_request_bytes": "data", "latency_mean": "time",
              "span": "time"}


def _fact(v, key: str | None = None) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return json.dumps(v) if isinstance(v, (dict, list)) else str(v)
    if key in _FACT_DIMS:
        return format_quantity(v, _FACT_DIMS[key])
    if key == "iops":
        return f"{v:.4g}/s"
    return f"{v:.4g}" if isinstance(v, float) else str(v)


def cmd_measurements(a) -> int:
    run = _load_run(a.run)
    if a.replay:
        from .importers import replay_items
        try:
            items = replay_items(run, by=a.replay)
        except ValueError as e:
            raise ProximError(str(e)) from None
        if a.format == "json":
            _emit({"replay": items}, "json")
        else:                                           # one item a line: it is pasted into a Source's params
            print("replay:")
            for it in items:
                print("  - " + yaml.safe_dump(_short_floats(it), default_flow_style=True, sort_keys=False, width=10_000).strip())
        if a.replay == "run":
            print(f"({len(items)} workflow runs: put the list in the params of the Source that feeds the Pipeline. "
                  f"`supersede_by: pr` then cancels a pull request's run when a newer one of the same branch "
                  f"starts; `jobs` is how many jobs of the run ran)", file=sys.stderr)
            return 0
        how = "each with the mean duration of its component's records" if a.replay == "component" else "one per record"
        print(f"({len(items)} items, {how}: put the list in a Source's params; a Server with no "
              f"service_time then takes each item's work)", file=sys.stderr)
        return 0
    summary = run.summary()
    if a.format == "json":
        _emit({"id": run.id, "source": run.source, "collected_at": run.collected_at, "records": len(run.records),
               "components": summary, "metadata": run.brief_metadata()}, "json")
        return 0
    print(f"# Measurement run {run.id} ({run.source}, {len(run.records)} records)\n")
    rows = []
    for comp, s in summary.items():
        d, w = s.get("duration") or {}, s.get("wait") or {}
        rows.append([comp, str(d.get("count", 0)), _f(d.get("mean"), "time"), _f(d.get("p50"), "time"), _f(d.get("p90"), "time"),
                     str(w.get("count", 0)), _f(w.get("mean"), "time"), _f(w.get("p50"), "time")])
    print(analysis._table(["component", "durations", "mean", "p50", "p90", "waits", "wait mean", "wait p50"], rows))
    facts = {c: e for c, e in run.extras.items() if e}
    if facts:
        print("\nMeasured facts per component:\n")
        for comp, e in facts.items():
            print(f"- {comp}: " + ", ".join(f"{k} {_fact(v, k)}" for k, v in e.items()))
    if run.metadata:
        print("\nRun metadata: " + ", ".join(f"{k} {_fact(v, k)}" for k, v in run.metadata.items()
                                               if v not in (None, {}, []) and k != "workflow_runs"))
    if getattr(a, "fio", None):
        from .importers import time_outside_device
        rows = time_outside_device(run, _load_run(a.fio))
        if not rows:
            raise ProximError(f"no read/write/discard component is in both {a.run} and {a.fio}; the first must be a "
                              f"blktrace import and --fio a fio import of the same job")
        print("\nTime outside the device (fio's completion latency less the trace's queue wait and time in the device):\n")
        print(analysis._table(["direction", "fio latency", "in device", "queue wait", "outside the device", "share",
                               "one pass (depth / IOPS)", "outside per pass"],
                              [[x["direction"], _f(x["fio_latency"], "time"), _f(x["in_device"], "time"),
                                _f(x["queue_wait"], "time"), _f(x["outside"], "time"), f"{x['share_of_fio_latency']:.0%}",
                                _f(x.get("pass_time"), "time") if x.get("pass_time") else "-",
                                _f(x.get("outside_per_pass"), "time") if x.get("pass_time") else "-"] for x in rows]))
        for x in rows:
            if x.get("mismatch"):
                print(f"\nwarning: {x['mismatch']}")
        if any(x.get("pass_time") for x in rows):
            print("\nFor a closed loop of that many requests use `outside per pass` as the Delay: it includes the time "
                  "between a completion and the next submission, which fio's latency leaves out.")
        print("\nThat is the path above the block layer. A model built from the trace alone leaves it out: put it in as "
              "a Delay beside the device (a closed loop without it runs too fast).")
    print("\nIn --map, a measured component's durations are the field `duration` and its waits `wait`.")
    return 0


def cmd_types(a) -> int:
    for t in registry.list_types():
        ins = t["inputs"] or ("the names in `inputs`, connected as <name>.<input>" if "inputs" in t["params"] else [])
        print(f"{t['type']} [{t['fidelity']}]  in={ins} out={t['outputs']}")
        if a.verbose:
            for n, p in t["params"].items():
                need = "required" if p.get("required") else f"default={p['default']}"
                print(f"    {n}: {p['kind']}/{p['dimension']} {need}  {p['description']}")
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
    p.add_argument("--override", action="append", metavar="PATH=VALUE",
                   help="check the model with this parameter changed, as `run --override` would run it (repeatable)")
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("run", help="run a model once and report")
    p.add_argument("model")
    run_args(p)
    p.add_argument("--max-wall", default=None, metavar="TIME",
                   help="give up after this much real time (e.g. 30 or '5 min') and keep what ran; a run still going after "
                        "10 s says on stderr how far it is and how long is left")
    p.add_argument("--override", action="append", help="path=value (repeatable)")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL",
                   help="run a real implementation in place of a component: NAME='python real.py', "
                        "NAME='{url: http://localhost:8000/step}', NAME='{python: pkg.mod:fn}' (repeatable)")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--title", default=None)
    p.add_argument("--log", default=None, help="write the event log (JSON lines) here")
    p.add_argument("--log-level", default="info", choices=["trace", "debug", "info", "warning", "error", "off"])
    p.add_argument("--save", default=None, help="write full results JSON here")
    p.add_argument("--charts", default=None, help="directory for PNG charts (needs matplotlib)")
    p.add_argument("--realtime-factor", type=float, default=None,
                   help="pace to wall clock: wall seconds per simulated second (1.0 = real time)")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("diagram", help="draw a model: SVG/DOT/PNG, or an HTML animation of a run (VIS)")
    p.add_argument("model", help="model YAML, or a results JSON saved with `proxim run --save`")
    run_args(p)
    p.add_argument("--max-wall", default=None, metavar="TIME",
                   help="give up after this much real time (e.g. 30 or '5 min') and keep what ran; a run still going after "
                        "10 s says on stderr how far it is and how long is left")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    p.add_argument("--override", action="append", help="path=value (repeatable)")
    p.add_argument("--results", default=None, help="results JSON to color the diagram from (else --duration runs the model)")
    p.add_argument("--out", default=None, help="output file; the extension picks the format (.svg .dot .png .html .mmd .d2 .excalidraw .drawio)")
    p.add_argument("--format", choices=list(DIAGRAM_FORMATS) + ["mmd"], default=None, metavar="FORMAT",
                   help="svg, dot, png, html (animation), or text for other tools: mermaid (mmd), d2, excalidraw, drawio")
    p.add_argument("--animate", action="store_true",
                   help="replay the run's event log: an HTML page (default, interactive) or, with a .svg output, an SVG animated by SMIL with no script")
    p.add_argument("--seconds", default=None, help="length of the SMIL SVG replay in real seconds (default 30; units allowed)")
    p.add_argument("--render", action="store_true",
                   help="with the d2 format: draw it with a D2 engine you have installed (d2, d2-svg or the @d2lang/d2 package) and write SVG")
    p.add_argument("--layout", choices=["dagre", "elk"], default=None, help="D2 layout engine (written into the D2 text)")
    p.add_argument("--sketch", action="store_true", help="D2 hand-drawn style (written into the D2 text)")
    p.add_argument("--window", default=None, metavar="START:END", help="animate only this simulated interval, e.g. '1 h:3 h'")
    p.add_argument("--max-events", type=int, default=40_000, help="event rows embedded in the animation (the first N in the window)")
    p.add_argument("--width", type=int, default=2000, help="PNG width in pixels")
    p.add_argument("--max-columns", type=int, default=8, help="fold the picture into rows after this many columns")
    p.add_argument("--title", default=None)
    p.set_defaults(fn=cmd_diagram)

    p = sub.add_parser("live", help="run a model paced to the wall clock and watch it live in the browser (VIS-7)")
    p.add_argument("model")
    run_args(p)
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    p.add_argument("--override", action="append", help="path=value (repeatable)")
    p.add_argument("--speed", type=float, default=1.0,
                   help="simulated seconds per wall second: 1 = real time (default), 60 = a simulated minute per second, 0 = as fast as possible")
    p.add_argument("--port", type=int, default=8765, help="port to serve on (0 picks a free one)")
    p.add_argument("--host", default="127.0.0.1", help="address to bind (default: this machine only)")
    p.add_argument("--open", action="store_true", help="open the page in your browser")
    p.add_argument("--no-wait", action="store_true", help="start the run at once instead of when the first viewer connects")
    p.add_argument("--exit-when-done", action="store_true", help="quit when the run ends instead of serving its results until Ctrl-C")
    p.add_argument("--save", default=None, help="write the finished run's results JSON here")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--title", default=None)
    p.set_defaults(fn=cmd_live)

    p = sub.add_parser("report", help="report from saved results JSON")
    p.add_argument("results")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--title", default=None)
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("experiment", help="replications, sweeps and scenario comparison")
    p.add_argument("model")
    p.add_argument("--override", action="append", help="path=value (repeatable): the model as it is before anything is tried")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    run_args(p)
    p.add_argument("--replications", type=int, default=5)
    p.add_argument("--sweep", action="append", help="path=v1,v2,... (repeatable; each on its own unless --grid)")
    p.add_argument("--grid", action="store_true", help="with several --sweep: every combination of their values")
    p.add_argument("--scenario", action="append", help="name:path=value;path=value (repeatable)")
    p.add_argument("--metric", action="append", help="metric path to tabulate (repeatable); or a figure of your own worked out from the "
                                                        "others, as 'name=m[\"cost.spend\"] / m[\"items.job.completed\"]'")
    p.add_argument("--compact", action="store_true", help="one table: a row a scenario, a column a metric")
    p.add_argument("--store", default=None, help="SQLite file to persist results")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_experiment)

    p = sub.add_parser("swap-compare", help="run the model with a component's stub and with the real code on the same seeds")
    p.add_argument("model")
    p.add_argument("--override", action="append", help="path=value (repeatable): the model as it is before anything is tried")
    run_args(p)
    p.add_argument("--swap", required=True, metavar="NAME=IMPL", help="component and its real implementation (see run --swap)")
    p.add_argument("--replications", type=int, default=3)
    p.add_argument("--metric", action="append", help="metric path to compare (repeatable)")
    p.add_argument("--store", default=None, help="SQLite file to persist the experiment")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_swap_compare)

    p = sub.add_parser("sensitivity", help="rank components by effect on an objective")
    p.add_argument("model")
    p.add_argument("--override", action="append", help="path=value (repeatable): the model as it is before anything is tried")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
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
    p.add_argument("--override", action="append", help="path=value (repeatable): the model as it is before anything is tried")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    run_args(p)
    p.add_argument("--objective", required=True, help="metric path or {expr: ...}")
    p.add_argument("--space", required=True, help="YAML/JSON: {path: {type: int, low: 1, high: 8}}")
    p.add_argument("--constraints", default=None, help="YAML/JSON list [{metric, min, max}]")
    p.add_argument("--maximize", action="store_true")
    p.add_argument("--refine", type=int, default=0, help="further trials closing in on the best one found, each numeric "
                   "parameter a step up and down on the same seeds")
    p.add_argument("--trials", type=int, default=20)
    p.add_argument("--replications", type=int, default=1)
    p.add_argument("--method", choices=["random", "grid", "bayesian"], default="random")
    p.add_argument("--save-model", default=None, help="write the best model YAML here")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_optimize)

    p = sub.add_parser("advise", help="what to change, given what things cost and what they buy")
    p.add_argument("model")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    run_args(p)
    p.add_argument("--override", action="append", help="path=value (repeatable): the model as it is now, before any setting is tried")
    p.add_argument("--benefit", required=True, help="the metric that says how well the system does (a latency, a throughput)")
    p.add_argument("--better", choices=["lower", "higher"], default=None, help="default: lower for a time, higher otherwise")
    p.add_argument("--space", required=True, help="YAML/JSON: {path: [values]} or {path: {type: float, low: 1, high: 8, steps: 5}}")
    p.add_argument("--cost", default="cost.spend", help="the metric to pay with (default cost.spend: capacity and use)")
    p.add_argument("--per", default="30 d", help="the length of time costs are quoted for, like 30 d, 1 week, 12 h (default 30 d)")
    p.add_argument("--count", default=None, help="the metric counting the items the benefit is about, for a price per item")
    p.add_argument("--method", choices=["grid", "random"], default="grid")
    p.add_argument("--trials", type=int, default=25, help="settings tried with --method random")
    p.add_argument("--replications", type=int, default=3)
    p.add_argument("--tolerance", type=float, default=0.02, help="a setting costs 'no more' within this share of the cost now")
    p.add_argument("--constraints", default=None, help="YAML/JSON list [{metric, min, max}]: settings that do not keep to it are left out")
    p.add_argument("--watch", action="append", metavar="METRIC", help="another metric to report beside the benefit (repeatable); METRIC=higher or METRIC=lower makes it count")
    p.add_argument("--no-ranges", action="store_true", help="do not rerun at the ends of the ranges the costs state")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--no-parallel", action="store_true")
    p.set_defaults(fn=cmd_advise)

    p = sub.add_parser("import", help="import measurements", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=(
        "kinds:\n"
        "  csv             columns component, duration (or start,end), optional wait, size, kind\n"
        "  github_actions  {\"jobs\": [...]} from the API, or owner/name to fetch it (GITHUB_TOKEN if private)\n"
        "  gitlab_ci       GET /projects/:id/jobs JSON, or group/name to fetch it (GITLAB_TOKEN if private;\n"
        "                  --host for a server of your own)\n"
        "  fio             fio --output-format=json (per job and direction; fsyncs as <job>/sync)\n"
        "  blktrace        the text blkparse prints; --device 8,0=sda names a device, --process fio keeps one\n"
        "                  program's requests (a disk is shared); flushes are timed as <device>/flush\n"
        "  iperf3          iperf3 --json\n"
        "  ping            ping's text output\n"
        "then: proxim measurements RUN.json (table), proxim propose RUN.json --prefix NAME (specs)"))
    p.add_argument("kind", choices=sorted(IMPORTERS))
    p.add_argument("source")
    p.add_argument("--out", default=None, help="save the measurement run JSON here")
    p.add_argument("--limit", type=int, default=100, help="when fetching: the most runs (GitHub) or jobs (GitLab) to take")
    p.add_argument("--host", default=None, help="gitlab_ci, when fetching: the server, such as https://gitlab.example.org")
    p.add_argument("--device", action="append", metavar="MAJ,MIN=NAME",
                   help="blktrace only: name a device of the trace (8,0=sda); repeatable")
    p.add_argument("--column", action="append", metavar="ROLE=COLUMN",
                   help="csv only: which column is the component, start, end, duration, wait, size or kind, when its name "
                        "does not say; component=file,test joins several columns into the component's name; repeatable")
    p.add_argument("--where", action="append", metavar="COLUMN=VALUE",
                   help="csv only: keep only the rows with this value in this column (run=1); repeatable")
    p.add_argument("--process", action="append", metavar="NAME",
                   help="blktrace only: keep the requests queued by this process (shell-style pattern, e.g. fio or "
                        "'postgres*'); repeatable. Without it every process on the disk is in the numbers")
    p.add_argument("--format", choices=["yaml", "json"], default="yaml")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("propose", help="fit distributions to a measurement run and propose specs")
    p.add_argument("run", nargs="?", default=None)
    p.add_argument("--prefix", required=True)
    p.add_argument("--author", default=None)
    p.add_argument("--tz-offset", type=float, default=0.0, help="hours to add to UTC for the hourly arrival profile")
    p.add_argument("--jobs-as-steps", action="store_true",
                   help="CI imports: propose each job as a Step, for a Pipeline whose steps are the jobs of a workflow run")
    p.add_argument("--burst-window", type=float, default=None,
                   help="seconds: arrivals this close together become one arrival with a `burst` of items")
    p.add_argument("--sweep", nargs="+", metavar="RUN", default=None,
                   help="other captures of the same device at other queue depths (three depths or more in all): also proposes one Server, <prefix>/<component>-under-load, whose "
                        "service time grows with the number in flight as fitted across them. Give blktrace imports; "
                        "add the fio imports of the same jobs and the answer also has the time outside the device "
                        "as a line in the depth, for the Delay at a depth that was not measured")
    p.add_argument("--save", action="store_true", help="save specs into the user library (PROXIM_LIBRARY or ~/.proxim/library)")
    p.add_argument("--full", action="store_true", help="print empirical sample lists and fit alternatives in full")
    p.add_argument("--format", choices=["yaml", "json"], default="yaml")
    p.set_defaults(fn=cmd_propose)

    p = sub.add_parser("compare", help="compare one run against a measurement run (VAL-1)")
    p.add_argument("model")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    p.add_argument("--override", action="append", help="path=value (repeatable): the configuration that was measured, "
                   "e.g. workers.capacity=2")
    p.add_argument("run", help="measurement run JSON from `proxim import`")
    run_args(p)
    p.add_argument("--map", action="append", help="<metric path>=<measured component>:<duration|wait>:<stat>, <metric path>=<number you measured> (last_completion=18.8s), or <metric path>=<measured component>:<fact> "
                   "for a recorded number such as iops (repeatable); "
                                                 "default: match component names")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.set_defaults(fn=cmd_compare)

    p = sub.add_parser("calibrate", help="adjust parameters within bounds to reproduce a measurement run (VAL-2)")
    p.add_argument("model")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    p.add_argument("--override", action="append", help="path=value (repeatable): the configuration that was measured, "
                   "e.g. workers.capacity=2")
    p.add_argument("run", help="measurement run JSON from `proxim import`")
    run_args(p)
    p.add_argument("--space", action="append", required=True,
                   help="path=low:high, path=scale:low:high (keeps a distribution's shape) or path=a,b,c (repeatable)")
    p.add_argument("--map", action="append", help="<metric path>=<measured component>:<duration|wait>:<stat>, <metric path>=<number you measured> (last_completion=18.8s), or <metric path>=<measured component>:<fact> "
                   "for a recorded number such as iops (repeatable)")
    p.add_argument("--metric", action="append", help="restrict the auto-matched metrics to these paths")
    p.add_argument("--trials", type=int, default=20)
    p.add_argument("--replications", type=int, default=1)
    p.add_argument("--method", choices=["random", "grid", "bayesian"], default="random")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--full", action="store_true", help="include every trial in JSON output")
    p.add_argument("--no-parallel", action="store_true")
    p.add_argument("--store", default=None, help="SQLite file to record the calibration in (VAL-4)")
    p.add_argument("--label", default=None, help="label for this calibration in the history")
    p.set_defaults(fn=cmd_calibrate)

    p = sub.add_parser("metrics", help="list every metric path of a run with its value and unit")
    p.add_argument("model", help="model YAML to run, or a results JSON written by `proxim run --save`")
    p.add_argument("--swap", action="append", metavar="NAME=IMPL", help="real code in place of a component (see run --swap)")
    p.add_argument("--override", action="append", help="path=value (repeatable)")
    run_args(p)
    p.add_argument("--filter", action="append", help="only paths containing this text (repeatable)")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.set_defaults(fn=cmd_metrics)

    p = sub.add_parser("history", help="calibration history per spec and parameter, with drift (VAL-4)")
    p.add_argument("store", help="SQLite file written by `proxim calibrate --store`")
    p.add_argument("--spec", default=None)
    p.add_argument("--path", default=None)
    p.add_argument("--component", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.set_defaults(fn=cmd_history)

    p = sub.add_parser("specs", help="browse the spec library")
    p.add_argument("action", choices=["list", "show", "search"])
    p.add_argument("name", nargs="?")
    p.add_argument("--prefix", default=None)
    p.add_argument("--type", default=None)
    p.add_argument("--library", action="append", help="extra spec directory (repeatable)")
    p.add_argument("--model", default=None, help="model YAML whose `library:` directories to search")
    p.set_defaults(fn=cmd_specs)

    p = sub.add_parser("measurements", help="summarize a measurement run JSON (components, counts, statistics)")
    p.add_argument("run")
    p.add_argument("--fio", default=None, metavar="FIO_RUN.json",
                   help="with a blktrace run: the fio import of the same job, to show the time fio saw outside the device")
    p.add_argument("--replay", nargs="?", const="record", choices=["record", "component", "run"], default=None,
                   help="print the measured items as a Source's `replay` list instead: one per record (default; with "
                        "its start time when every record has one), one per component with its mean duration, or, for a "
                        "github_actions import, one per workflow run (its start, branch and event: the pushes "
                        "themselves, for a Pipeline with supersede_by)")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.set_defaults(fn=cmd_measurements)

    p = sub.add_parser("types", help="list component types")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_types)

    p = sub.add_parser("mcp", help="run the MCP server (stdio)")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_mcp)
    return ap


def _batch_watch():
    """For the commands that make many runs: after PROGRESS_AFTER seconds, and again each time the command has
    taken twice as long, say on stderr how many runs are done."""
    import time
    t0 = time.perf_counter()
    state = {"due": PROGRESS_AFTER, "runs": 0, "batch_start": t0, "batches": 0}

    def tell(done, total, workers=1):
        now = time.perf_counter()
        if done == 1:
            state["batches"] += 1
        state["runs"] += 1
        if done == total:
            state["batch_start"] = now
            return
        elapsed = now - t0
        if elapsed < state["due"]:
            return
        state["due"] = max(elapsed * 2, 1.0)
        # runs finish a pool-full at a time: count what is left in pool-fulls, not in runs
        w = max(1, min(workers, total))
        left = (now - state["batch_start"]) * -(-(total - done) // w) / -(-done // w)
        from . import experiments
        most = experiments.expected_runs
        if most and most > total and state["runs"] < most:      # a search of several batches: where it is in the whole
            rest = elapsed * (most - state["runs"]) / state["runs"]
            more = (f", {state['runs']} of at most {most} runs in all (about "
                    f"{format_quantity(float(f'{rest:.2g}'), 'time')} more for them all)")
        else:
            more = f", {state['runs']} runs in all" if state["batches"] > 1 else ""
        print(f"still running after {format_quantity(elapsed, 'time')}: {done} of {total} runs of this batch done{more}; "
              f"about {format_quantity(float(f'{left:.2g}'), 'time')} more for this batch at this rate. Ctrl-C stops it and keeps nothing",
              file=sys.stderr, flush=True)

    return tell


def main(argv: list[str] | None = None) -> int:
    from . import experiments
    ap = build_parser()
    a = ap.parse_args(argv)
    experiments.on_progress = _batch_watch()
    try:
        return a.fn(a)
    except ProximError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        experiments.on_progress = None
        experiments.expected_runs = None


if __name__ == "__main__":
    raise SystemExit(main())
