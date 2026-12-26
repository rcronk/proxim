"""Validation loop (VAL-1..VAL-4): predicted vs measured, calibration, prediction tracking."""
from __future__ import annotations

import re
from typing import Any

import numpy as np

from .experiments import RunConfig, ResultsStore
from .importers import MeasurementRun
from .model import Model
from .optimize import optimize
from .results import Results

_STATS = ("mean", "p50", "p95")


def _get(d: dict, *path):
    cur: Any = d
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def norm_name(name: str) -> str:
    """Names match across spelling: 'droplet-build', 'droplet_build' and 'Droplet Build' are one component."""
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")


def metric_map_for(results: Results | dict, run: MeasurementRun) -> dict[str, tuple[str, str, str]]:
    """Guess which simulated metrics correspond to which measured quantities. Component names are
    matched after normalization (case, hyphen/underscore/space); a measured 'job/step' matches a
    Pipeline's step of that name."""
    r = results if isinstance(results, Results) else Results.from_dict(results)
    mapping: dict[str, tuple[str, str, str]] = {}
    summary = run.summary()
    by_norm = {norm_name(n): n for n in r.components}
    # a component built from a spec also answers to the spec's last name segment (home-projects/apply-inbox)
    for c in ((r.model_dict or {}).get("components") or []):
        if c.get("spec") and c.get("name") in r.components:
            by_norm.setdefault(norm_name(str(c["spec"]).rsplit("/", 1)[-1]), c["name"])
    items_by_norm = {norm_name(n): n for n in r.items}
    for measured, s in summary.items():
        comp = by_norm.get(norm_name(measured), measured)
        if comp in r.components:
            c = r.components[comp]
            if s["duration"]["count"] and isinstance(c.get("service"), dict):
                for st in _STATS:
                    mapping[f"components.{comp}.service.{st}"] = (measured, "duration", st)
            elif s["duration"]["count"] and isinstance(c.get("job_latency"), dict):
                for st in _STATS:
                    mapping[f"components.{comp}.job_latency.{st}"] = (measured, "duration", st)
            if s["wait"]["count"] and isinstance(c.get("wait"), dict):
                for st in _STATS:
                    mapping[f"components.{comp}.wait.{st}"] = (measured, "wait", st)
            if isinstance(s.get("iops"), (int, float)) and isinstance(c.get("throughput"), (int, float)):
                mapping[f"components.{comp}.throughput"] = (measured, "fact", "iops")
            if s.get("bandwidth") is not None and c.get("rate") is not None:
                mapping[f"components.{comp}.rate"] = (measured, "bandwidth", "value")
        kind = items_by_norm.get(norm_name(measured))
        if kind is not None and s["duration"]["count"]:
            for st in _STATS:
                mapping[f"items.{kind}.latency.{st}"] = (measured, "duration", st)
        # pipeline step durations: "job/step" measured names map onto Pipeline step stats
        if "/" in measured and s["duration"]["count"]:
            job, step = measured.split("/", 1)
            for pname, c in r.components.items():
                if c.get("type") != "Pipeline":
                    continue
                if norm_name(job) not in ("", norm_name(pname)) and norm_name(job) != norm_name(pname):
                    pass  # a step name alone is enough when it is unique below
                steps = c.get("steps") or {}
                match = next((sn for sn in steps if norm_name(sn) == norm_name(step)), None)
                if match is not None and (norm_name(job) == norm_name(pname) or not any(
                        norm_name(job) == norm_name(q) for q in r.components)):
                    for st in _STATS:
                        mapping[f"components.{pname}.steps.{match}.duration.{st}"] = (measured, "duration", st)
    return mapping


def _measured_value(summary: dict, comp: str, field: str, stat: str):
    if field == "given":                # a measured number given with the mapping itself: a total, a wall time
        return float(stat), 1
    s = summary.get(comp)
    if s is None:
        return None, 0
    if field == "bandwidth":
        return s.get("bandwidth"), 1
    if field == "fact":                 # a number the importer recorded about the component: iops, mean_in_flight
        v = s.get(stat)
        return (float(v), 1) if isinstance(v, (int, float)) and not isinstance(v, bool) else (None, 0)
    block = s.get(field) or {}
    return block.get(stat), block.get("count", 0)


def _measured_interval(run: MeasurementRun, comp: str, field: str, stat: str, resamples: int = 2000):
    """The 95% range of a measured mean or percentile, by resampling the samples it was taken from (the same draw
    every time). None for a figure that is not a statistic of samples, or rests on fewer than five."""
    if field not in ("duration", "wait") or stat not in ("mean", "p50", "p90", "p95", "p99") or comp == "*":
        return None
    v = np.asarray(list(run.durations(comp) if field == "duration" else run.waits(comp)), dtype=float)
    if len(v) < 5:
        return None
    draws = v[np.random.default_rng(0).integers(len(v), size=(resamples, len(v)))]
    stats = draws.mean(axis=1) if stat == "mean" else np.percentile(draws, float(stat[1:]), axis=1)
    low, high = np.percentile(stats, [2.5, 97.5])
    return float(low), float(high)


def _names(names, limit: int = 12) -> str:
    """Names for a message: all of a few, the first of many."""
    names = sorted(names)
    if not names:
        return "none"
    if len(names) <= limit:
        return ", ".join(names)
    return f"{', '.join(names[:limit])} and {len(names) - limit} more"


def no_match_message(r: Results, run: MeasurementRun) -> str:
    measured = _names(run.summary())
    simulated = _names(r.components)
    kinds = ", ".join(sorted(r.items)) or "none"
    return (f"no simulated metric matched a measured component. Measured components: {measured}. "
            f"Model components: {simulated}; item kinds: {kinds}. Name the mapping: --map <metric path>=<measured component>:<duration|wait>:<stat> on the "
            f"command line (the component * is every record of the run, for a model that replays them through one Server; "
            f"<metric path>=<number> sets a metric against a number you measured yourself, such as last_completion=18.8s), "
            f"metric_map {{<metric path>: [<measured component>, duration|wait, <stat>]}} elsewhere.")


def coerce_metric_map(metric_map: dict | None) -> dict[str, tuple[str, str, str]] | None:
    """Validate a user-supplied metric map: {path: [measured component, duration|wait|bandwidth, stat]}."""
    if not metric_map:
        return None
    out = {}
    for path, v in metric_map.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):     # the measured number itself
            out[path] = ("given", "given", repr(float(v)))
            continue
        if isinstance(v, str) and ":" not in v:
            from .analysis import metric_dimension
            from .units import to_base
            try:
                out[path] = ("given", "given", repr(float(to_base(v, metric_dimension(path) or "dimensionless"))))
                continue
            except Exception:
                pass
        if isinstance(v, (list, tuple)) and len(v) == 3 and v[1] == "given":
            out[path] = ("given", "given", str(v[2]))
            continue
        if isinstance(v, (list, tuple)) and len(v) == 2:      # [component, fact]: a recorded number such as iops
            v = [v[0], "fact", v[1]]
        if isinstance(v, str) or not isinstance(v, (list, tuple)) or len(v) != 3:
            raise ValueError(f"metric_map values must be [measured component, 'duration'|'wait', stat], "
                             f"[measured component, fact] or the measured number itself; got {v!r} for {path!r}")
        comp, field, stat = (str(x) for x in v)
        field = {"service": "duration", "durations": "duration", "waits": "wait"}.get(field, field)
        if field not in ("duration", "wait", "bandwidth", "fact"):
            raise ValueError(f"metric_map {path!r}: the measured field must be 'duration' or 'wait' (or give "
                             f"[component, fact] for a recorded number such as iops), not {field!r}")
        out[path] = (comp, field, stat)
    return out


def compare_to_measurements(results: Results | dict, run: MeasurementRun,
                            metric_map: dict[str, tuple] | None = None, strict: bool = False) -> dict[str, Any]:
    """Per-metric error of a run against real measurements (VAL-1). With `strict`, an empty match
    is an error that lists both sides' names. The result names the measured components nothing
    matched and warns when a mapped field has no samples but the other field does."""
    r = results if isinstance(results, Results) else Results.from_dict(results)
    mapping = coerce_metric_map(metric_map) or metric_map_for(r, run)
    if strict and not mapping:
        raise ValueError(no_match_message(r, run))
    summary = run.summary()
    if any(src[0] == "*" for src in mapping.values()):
        # every record of the run, whatever its component: a replayed batch's one Server against all the jobs
        from .monitors import SampleMonitor
        d, w = SampleMonitor(), SampleMonitor()
        for rec in run.records:
            if rec.get("duration") is not None:
                d.add(rec["duration"])
            if rec.get("wait") is not None:
                w.add(rec["wait"])
        summary["*"] = {"duration": d.summary(), "wait": w.summary()}
    out: dict[str, Any] = {}
    rel_errors = []
    warnings: list[str] = []
    thin: list[tuple[str, int]] = []
    for path, (comp, field, stat) in mapping.items():
        try:
            predicted = r.metric(path)
        except KeyError:
            predicted = None
        if predicted is None and field == "given":
            from .errors import MetricError, unknown_metric
            raise MetricError(unknown_metric(path, r.metrics_flat()))
        measured, n = _measured_value(summary, comp, field, stat)
        if measured is None and comp in summary and field in ("duration", "wait"):
            other = "wait" if field == "duration" else "duration"
            if not (summary[comp].get(field) or {}).get("count") and (summary[comp].get(other) or {}).get("count"):
                warnings.append(f"{path}: measured {comp!r} has no {field} samples but "
                                f"{summary[comp][other]['count']} {other} samples; did you mean {other!r}?")
            elif comp not in summary:
                pass
        elif measured is None and comp not in summary:
            warnings.append(f"{path}: measured component {comp!r} is not in the run (components: {_names(summary)})")
        if measured is None and comp in summary and field in ("duration", "wait") and stat not in (summary[comp].get(field) or {}):
            warnings.append(f"{path}: {stat!r} is not a statistic of the measured {field}s; use one of "
                            f"{', '.join(k for k in (summary[comp].get(field) or {}) if k != 'count')}")
        if predicted is None and field != "given":
            import difflib
            near = difflib.get_close_matches(path, list(r.metrics_flat()), n=2)
            warnings.append(f"{path} is not a metric of the run" + (f"; nearest: {', '.join(near)}" if near else ""))
        n_sim = _simulated_count(r, path)
        entry: dict[str, Any] = {"predicted": predicted, "measured": measured, "n_measured": n, "n_simulated": n_sim,
                                 "source": [comp, field, stat]}
        interval = _measured_interval(run, comp, field, stat)
        if interval is not None:
            # how far the measured figure itself could be off, from the samples it rests on: a prediction inside
            # this range is not shown to be wrong by these measurements
            entry["measured_low"], entry["measured_high"] = interval
            if predicted is not None:
                entry["within_measured"] = bool(interval[0] <= predicted <= interval[1])
        if predicted is not None and measured is not None:
            entry["error"] = predicted - measured
            entry["relative_error"] = (predicted - measured) / measured if measured else None
            # the yardstick is the component's own mean of that field, or its mean duration when that is larger:
            # a 2.5 us block-layer wait in front of a 150 us service is nothing, whatever its own mean is
            scale = max((abs(v) for v in (_measured_value(summary, comp, f, "mean")[0] for f in ("duration", "wait")
                                          if field in ("duration", "wait")) if v), default=None)
            if (entry["relative_error"] is not None and abs(entry["relative_error"]) >= 0.005 and scale
                    and abs(measured) < NEGLIGIBLE * abs(scale)
                    and abs(predicted - measured) < NEGLIGIBLE * abs(scale)):
                # both sides are next to nothing beside the component's own mean: 0 against 2 us is not "-100%"
                entry["negligible"] = True
                warnings.append(f"{path}: measured {stat} and prediction are both under {NEGLIGIBLE:.0%} of the measured "
                                f"mean duration or wait of {comp!r}; its relative error is left out of the score")
            elif entry["relative_error"] is not None:
                rel_errors.append(abs(entry["relative_error"]))
            if n_sim is not None and n_sim < MIN_SIMULATED_SAMPLES:
                thin.append((path, n_sim))
        out[path] = entry
    if thin:
        # one line for all of them: a model of one job has one sample behind every metric
        if r.stop_reason == "exhausted" and getattr(r, "random_streams", None) == 0:
            advice = ("nothing in the model is drawn at random and it ran to the end of its work, so these are exact "
                      "for the items it was given: more of them, not more runs, is what would add samples")
        elif r.stop_reason == "exhausted":
            advice = ("the run ended because the model had nothing left to do, so a longer run adds none: run it "
                      "with other seeds to see how much the numbers move")
        else:
            advice = "lengthen the run or add replications before trusting the comparison"
        if len(thin) == 1:
            warnings.append(f"{thin[0][0]}: rests on {thin[0][1]} simulated samples; {advice}")
        else:
            shown = ", ".join(f"{p}: {n}" for p, n in thin[:3]) + (f", and {len(thin) - 3} more" if len(thin) > 3 else "")
            warnings.append(f"{len(thin)} metrics rest on fewer than {MIN_SIMULATED_SAMPLES} simulated samples "
                            f"({shown}); {advice}")
    score = float(np.mean(rel_errors)) if rel_errors else None
    used = {src[0] for src in mapping.values()}
    unmatched_measured = [] if "*" in used else sorted(c for c in summary if c not in used)
    sim_used = {p.split(".")[1] for p in mapping if p.startswith("components.") and len(p.split(".")) > 2}
    unmatched_simulated = sorted(c for c in r.components if c not in sim_used
                                 and (r.components[c].get("type") not in ("Source", "Sink", "FanOut", "Merge", "Unbatch")))
    return {"metrics": out, "score": score, "n_metrics": len(out), "measurement_id": run.id, "warnings": warnings,
            "unmatched_measured": unmatched_measured, "unmatched_simulated": unmatched_simulated,
            "note": "score is the mean absolute relative error over the compared metrics (lower is better)"}


MIN_SIMULATED_SAMPLES = 30
NEGLIGIBLE = 0.05


def _simulated_count(r: Results, path: str) -> int | None:
    """Sample count behind a statistic path such as components.x.service.p50 (its block's `count`)."""
    parent = path.rsplit(".", 1)[0]
    for key in ("count", "n"):
        try:
            v = r.metric(f"{parent}.{key}")
        except KeyError:
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    return None


def _explain_missing(summary: dict, path: str, comp: str, field: str, stat: str) -> str:
    s = summary.get(comp)
    if s is None:
        known = ", ".join(sorted(summary)) or "none"
        return f"{path}: measured component {comp!r} not in the run (components: {known})"
    have = [f for f in ("duration", "wait") if (s.get(f) or {}).get("count")]
    facts = sorted(k for k, v in s.items() if isinstance(v, (int, float)) and not isinstance(v, bool))
    hint = ""
    if stat in facts:
        hint = f"; {stat} is a recorded fact of {comp!r}: map it as {comp}:{stat}"
    return (f"{path}: {comp!r} has no {field} {stat} (recorded fields: {', '.join(have) or 'none'}"
            + (f"; recorded facts: {', '.join(facts)}" if facts else "") + ")" + hint)


def calibration_objective(run: MeasurementRun, metric_map: dict[str, tuple]):
    summary = run.summary()
    targets = {}
    missing = []
    for path, (comp, field, stat) in metric_map.items():
        v, _ = _measured_value(summary, comp, field, stat)
        if v is not None:
            targets[path] = v
        else:
            missing.append((path, comp, field, stat))
    if missing and not targets:
        raise ValueError("no measured value for any calibration target: " + "; ".join(_explain_missing(summary, *m) for m in missing))

    def f(m: dict[str, float]) -> float:
        errs = []
        for path, target in targets.items():
            if path in m and target:
                errs.append(abs(m[path] - target) / abs(target))
        return float(np.mean(errs)) if errs else float("inf")
    return f, targets


def calibrate(model: Model, run: MeasurementRun, space: dict, config: RunConfig | dict, trials: int = 20,
              replications: int = 1, method: str = "random", seed: int = 0, parallel: bool = True, workers: int | None = None,
              metrics: list[str] | None = None, metric_map: dict[str, tuple] | None = None,
              store: "ResultsStore | None" = None, label: str = "", refine: int | None = None) -> dict[str, Any]:
    """Adjust parameters within bounds so the model reproduces the measurements (VAL-2).

    After the search, up to `refine` further trials (default: half the trials, six at least) close in on the
    best values found; `refine=0` leaves the search as it ended.

    With `store`, the calibrated values are recorded per parameter and per originating spec
    (VAL-4), so `calibration_history` can show how a spec's values drift over time."""
    cfg = RunConfig.from_dict(config)
    metric_map = coerce_metric_map(metric_map)
    if metric_map is None:
        probe = model.run(duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items, log_level="off",
                          log_max_rows=0)
        metric_map = metric_map_for(probe, run)
    if metrics:
        metric_map = {k: v for k, v in metric_map.items() if k in metrics}
    if not metric_map:
        raise ValueError("no simulated metrics could be matched to the measurements; pass metric_map explicitly")
    obj, targets = calibration_objective(run, metric_map)
    res = optimize(model, space, obj, cfg, minimize=True, trials=trials, replications=replications, method=method, seed=seed,
                   parallel=parallel, workers=workers, objective_name="calibration_error",
                   refine=max(6, trials // 2) if refine is None else refine)
    res["targets"] = targets
    res["metric_map"] = {k: list(v) for k, v in metric_map.items()}
    res["measurement_id"] = run.id
    if res.get("model"):
        check = Model.from_dict(res["model"]).run(duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items,
                                                  log_level="off", log_max_rows=0)
        res["comparison"] = compare_to_measurements(check, run, metric_map)
        before = model.run(duration=cfg.duration, seed=seed, warmup=cfg.warmup, items=cfg.items, log_level="off", log_max_rows=0)
        res["baseline"] = compare_to_measurements(before, run, metric_map)
        b, a = res["baseline"].get("score"), res["comparison"].get("score")
        res["improved"] = (b is not None and a is not None and a < b)
        if not res["improved"]:
            res["comparison"].setdefault("warnings", []).append(
                f"calibration did not improve on the uncalibrated model (score before {b}, after {a}); "
                f"try more trials ({trials} {method} were run, and few random trials can miss a good value inside "
                f"the space), widen or change the search space, or the model's structure is what is wrong")
        res["comparison"].setdefault("warnings", []).extend(_fit_notes(res))
        res["calibrated_params"] = calibrated_params(Model.from_dict(res["model"]), res["best"]["overrides"])
        if store is not None:
            res["calibration_id"] = store.save_calibration(
                model.name, run.id, res["comparison"].get("score"), res["metric_map"], res["best"]["overrides"],
                res["calibrated_params"], res["model"], label, improved=res.get("improved"))
    return res


def _fit_notes(res: dict) -> list[str]:
    """What the fit could not do: a value that stopped at the edge of its range, and targets still far off."""
    notes = []
    space, best = res.get("space") or {}, (res.get("best") or {}).get("params") or {}
    rows = (res.get("comparison") or {}).get("metrics") or {}
    for path, v in best.items():
        sp = space.get(path) or {}
        lo, hi = sp.get("low"), sp.get("high")
        if not isinstance(v, (int, float)) or lo is None or hi is None or hi <= lo:
            continue
        edge = "lower" if v - lo <= 0.02 * (hi - lo) else "upper" if hi - v <= 0.02 * (hi - lo) else None
        if edge is None:
            continue
        comp = path.split(".")[0]
        off = [f"{k.split('.')[-1]} {r['relative_error']:+.0%}" for k, r in rows.items()
               if k.split(".")[1:2] == [comp] and r.get("relative_error") is not None and abs(r["relative_error"]) > 0.25]
        text = f"{path} ended at the {edge} end of its range ({v:.3g} in {lo:g} to {hi:g})"
        if off:
            text += (f", and {comp}'s targets are still off ({', '.join(off)}): one factor cannot give this shape. "
                     f"Refit the component from the measurements (`proxim propose`, or propose_specs) and use that spec")
        else:
            text += ": the best value may lie outside; widen the range"
        notes.append(text)
    return notes


def _component_at(model: Model, parts: list[str]):
    comp = model.components.get(parts[0])
    for name in parts[1:]:
        children = getattr(comp, "children", None)
        comp = children.get(name) if isinstance(children, dict) else None
        if comp is None:
            break
    return comp


def _value_summary(v: Any) -> tuple[Any, float | None]:
    """A JSON-friendly view of a resolved parameter and its mean, when it has one."""
    if hasattr(v, "to_spec"):
        try:
            mean = float(v.mean())
        except Exception:
            mean = None
        return v.to_spec(), mean
    if isinstance(v, bool) or v is None:
        return v, None
    if isinstance(v, (int, float)):
        return v, float(v)
    return (v if isinstance(v, (str, list, dict)) else str(v)), None


def calibrated_params(model: Model, overrides: dict[str, Any]) -> list[dict[str, Any]]:
    """For each overridden path: the component, the spec it came from (if any), the resolved
    value after calibration and its mean. Resource overrides are reported without a spec."""
    out = []
    for path, override in (overrides or {}).items():
        parts = path.split(".")
        entry: dict[str, Any] = {"path": path, "override": override, "component": None, "spec": None, "param": parts[-1],
                                 "value": None, "mean": None}
        if parts[0] == "resources" and len(parts) == 3:
            entry["component"] = f"resources.{parts[1]}"
            v = (model.resources.get(parts[1]) or {}).get(parts[2])
            entry["value"], entry["mean"] = _value_summary(v)
        else:
            comp = _component_at(model, parts[:-1])
            if comp is not None:
                entry["component"] = ".".join(parts[:-1])
                entry["spec"] = getattr(comp, "spec_name", None)
                entry["value"], entry["mean"] = _value_summary(comp.values.get(parts[-1]))
        out.append(entry)
    return out


def calibration_history(store: "ResultsStore", spec: str | None = None, path: str | None = None,
                        component: str | None = None, model: str | None = None) -> dict[str, Any]:
    """Calibrations recorded in `store`, oldest first, with drift per spec and parameter (VAL-4).

    Drift compares the first and last calibrated mean of every (spec or component, parameter)
    pair, so a spec whose measured behaviour has moved stands out."""
    entries = store.list_calibrations(spec=spec, path=path, component=component, model=model)
    for e in entries:
        value = e.get("value")
        e["value"] = {"spec": value, "mean": e.get("mean")} if isinstance(value, dict) else {"value": value, "mean": e.get("mean")}
        e.pop("mean", None)
    drift: dict[str, dict[str, dict[str, Any]]] = {}
    for e in entries:
        key = e.get("spec") or e.get("component") or e["path"]
        group = drift.setdefault(key, {}).setdefault(e["param"], {"n": 0, "first": None, "last": None})
        point = {"created": e["created"], "label": e["label"], "mean": e["value"].get("mean"), "calibration_id": e["calibration_id"]}
        group["n"] += 1
        if group["first"] is None:
            group["first"] = point
        group["last"] = point
    for key, params in drift.items():
        for p, g in params.items():
            a, b = g["first"]["mean"], g["last"]["mean"]
            g["relative_change"] = (b / a - 1.0) if a not in (None, 0) and b is not None else None
            g["absolute_change"] = (b - a) if a is not None and b is not None else None
    return {"entries": entries, "drift": drift, "filters": {"spec": spec, "path": path, "component": component, "model": model}}


def record_prediction(store: ResultsStore, name: str, model: Model, results: Results, metrics: list[str],
                      notes: str = "") -> str:
    """Store what the model predicts before a real-world change is made (VAL-3)."""
    values = {m: results.metric(m) for m in metrics}
    return store.save_prediction(name, values, model, notes)


def _map_from_paths(paths: list[str]) -> dict[str, tuple[str, str, str]]:
    mapping = {}
    for p in paths:
        parts = p.split(".")
        if len(parts) == 4 and parts[0] == "components" and parts[2] in ("service", "wait", "job_latency"):
            mapping[p] = (parts[1], "duration" if parts[2] != "wait" else "wait", parts[3])
        elif len(parts) == 4 and parts[0] == "items" and parts[2] == "latency":
            mapping[p] = (parts[1], "duration", parts[3])
        elif len(parts) == 6 and parts[0] == "components" and parts[2] == "steps":
            mapping[p] = (parts[3], "duration", parts[5])
    return mapping


def check_prediction(store: ResultsStore, prediction_id: str, run: MeasurementRun,
                     metric_map: dict[str, tuple] | None = None) -> dict[str, Any]:
    """Compare a stored prediction with measurements taken after the change (VAL-3)."""
    pred = store.get_prediction(prediction_id)
    mapping = metric_map or _map_from_paths(list(pred["metrics"]))
    summary = run.summary()
    out = {}
    rel = []
    for path, predicted in pred["metrics"].items():
        src = mapping.get(path)
        measured, n = _measured_value(summary, *src) if src else (None, 0)
        entry: dict[str, Any] = {"predicted": predicted, "measured": measured, "n_measured": n}
        if measured is not None and predicted is not None:
            entry["error"] = predicted - measured
            entry["relative_error"] = (predicted - measured) / measured if measured else None
            if entry["relative_error"] is not None:
                rel.append(abs(entry["relative_error"]))
        out[path] = entry
    comparison = {"prediction_id": prediction_id, "name": pred["name"], "metrics": out,
                  "score": float(np.mean(rel)) if rel else None, "measurement_id": run.id}
    store.record_actual(prediction_id, {k: v["measured"] for k, v in out.items()}, comparison)
    return comparison
