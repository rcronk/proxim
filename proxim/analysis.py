"""Analysis and reporting (ANA-1..ANA-6)."""
from __future__ import annotations

import json
from typing import Any

import numpy as np

from .experiments import RunConfig, Scenario, run_experiment
from .model import Model
from .results import Results
from .units import format_quantity

SATURATED = 0.95
NEAR_SATURATION = 0.85


def _as_results(r: Results | dict) -> Results:
    return r if isinstance(r, Results) else Results.from_dict(r)


def bottlenecks(results: Results | dict) -> list[dict[str, Any]]:
    """Rank components and resources by utilization, with queueing evidence."""
    r = _as_results(results)
    rows = []
    for name, c in r.components.items():
        util = c.get("utilization")
        if util is None:
            continue
        q = c.get("queue_length", {})
        w = c.get("wait", {})
        rows.append({"component": name, "type": c.get("type"), "utilization": float(util),
                     "queue_length": q.get("mean", 0.0), "queue_max": q.get("max", 0),
                     "wait_mean": w.get("mean"), "wait_p95": w.get("p95"), "dropped": c.get("dropped", 0),
                     "throughput": c.get("throughput"), "saturated": float(util) >= SATURATED})
    for name, res in r.resources.items():
        util = res.get("utilization")
        q = res.get("queue", res.get("waiting", {}))
        w = res.get("wait", {})
        rows.append({"component": f"resources.{name}", "type": f"resource:{res.get('kind')}", "utilization": float(util or 0),
                     "queue_length": q.get("mean", 0.0), "queue_max": q.get("max", 0), "wait_mean": w.get("mean"),
                     "wait_p95": w.get("p95"), "dropped": 0, "throughput": None, "saturated": float(util or 0) >= SATURATED})
    rows.sort(key=lambda x: (-x["utilization"], -(x["queue_length"] or 0)))
    for i, row in enumerate(rows, start=1):
        row["rank"] = i
    return rows


_KNOBS = {
    "Server": {"service_time": "scale", "capacity": "increment", "speed": "scale_up", "uptime": "scale_up",
               "downtime": "scale"},
    "ProcessorSharingServer": {"rate": "scale_up", "max_users": "increment"},
    "TurnServer": {"service_time": "scale", "switch_time": "scale", "capacity": "increment"},
    "Delay": {"delay": "scale"},
    "Poller": {"period": "scale", "overhead": "scale"},
    "Step": {"duration": "scale"},
    "Queue": {"capacity": "increment"},
    "resource:counted": {"capacity": "increment"},
    "resource:exclusive": {},
    "resource:processor_sharing": {"rate": "scale_up"},
}


def knobs_for(model: Model) -> list[dict[str, Any]]:
    """Discover the parameters that make a component faster or bigger."""
    out = []
    for p in model.parameters():
        kinds = _KNOBS.get(p["type"], {})
        kind = kinds.get(p["param"].rsplit(".", 1)[-1] if p["type"] == "Step" else p["param"])
        if kind is None:
            continue
        value = p["value"] if p["value"] is not None else p.get("default")
        if value is None:
            continue
        if kind == "increment" and not isinstance(value, (int, float)):
            continue
        out.append({"path": p["path"], "component": p["component"], "param": p["param"], "type": p["type"],
                    "kind": kind, "value": value})
    # a part staffed by shifts: each window's number on duty is a knob of its own, and the plain capacity is one
    # only where some window still takes its number from it
    for name, c in model.components.items():
        windows = c.raw_values.get("shifts") if hasattr(c, "raw_values") else None
        if not isinstance(windows, list):
            continue
        plain = c.raw_values.get("capacity", 1)
        own = [isinstance(w, dict) and w.get("capacity") is not None for w in windows]
        if all(own):
            out = [k for k in out if k["path"] != f"{name}.capacity"]
        for i, w in enumerate(windows):
            n = w.get("capacity", plain) if isinstance(w, dict) else plain
            if isinstance(n, (int, float)) and not isinstance(n, bool):
                out.append({"path": f"{name}.shifts.{i}.capacity", "component": name, "param": f"shifts.{i}.capacity",
                            "type": c.type_name, "kind": "increment", "value": n,
                            "within": (f"{name}.capacity", plain)})
    return out


def override_for(knob: dict[str, Any], speedup: float = 0.2, capacity_delta: int = 1) -> dict[str, Any]:
    kind = knob["kind"]
    if kind == "scale":
        return {knob["path"]: {"scale": 1.0 - speedup}}
    if kind == "scale_up":
        return {knob["path"]: {"scale": 1.0 / (1.0 - speedup)}}
    if kind == "increment":
        v = knob["value"]
        new = v + capacity_delta
        new = int(new) if float(new).is_integer() else new
        if knob.get("within") and new > knob["within"][1]:          # a window may not have more than the part holds
            return {knob["within"][0]: new, knob["path"]: new}
        return {knob["path"]: new}
    raise ValueError(f"unknown knob kind {kind!r}")


def sensitivity(model: Model, config: RunConfig | dict, objective: str, minimize: bool = True, replications: int = 3,
                speedup: float = 0.2, capacity_delta: int = 1, knobs: list[dict] | None = None, parallel: bool = True,
                base_seed: int = 0, workers: int | None = None) -> dict[str, Any]:
    """How much the objective improves when each component is made `speedup` faster or `capacity_delta` bigger."""
    knobs = knobs if knobs is not None else knobs_for(model)
    scenarios = [Scenario("baseline")]
    for k in knobs:
        scenarios.append(Scenario(k["path"], override_for(k, speedup, capacity_delta), description=k["kind"]))
    exp = run_experiment(model, scenarios, replications, config, base_seed=base_seed, parallel=parallel, workers=workers)
    if objective not in exp.scenarios["baseline"].metrics():
        from .errors import MetricError, unknown_metric
        raise MetricError("objective " + unknown_metric(objective, exp.scenarios["baseline"].metrics()))
    base = exp.scenarios["baseline"].ci(objective)
    ranking = []
    for k in knobs:
        c = exp.compare("baseline", k["path"], objective)
        sign = -1.0 if minimize else 1.0
        improvement = sign * c["mean_diff"]
        ranking.append({"path": k["path"], "component": k["component"], "param": k["param"], "kind": k["kind"],
                        "change": exp.scenarios[k["path"]].scenario.overrides[k["path"]],
                        "improvement": improvement, "relative_improvement": (improvement / base["mean"]) if base["mean"] else None,
                        "ci_low": sign * c["ci_high"] if minimize else c["ci_low"],
                        "ci_high": sign * c["ci_low"] if minimize else c["ci_high"],
                        "p_value": c["p_value"], "significant": c["significant"], "objective_mean": c["mean_b"]})
    ranking.sort(key=lambda x: -x["improvement"])
    for i, row in enumerate(ranking, start=1):
        row["rank"] = i
    warn = []
    if replications < 3:
        warn.append(f"replications={replications}: confidence intervals and significance are unreliable below 3; "
                    f"use replications=5 or more before acting on the ranking")
    return {"objective": objective, "minimize": minimize, "baseline": base, "speedup": speedup,
            "capacity_delta": capacity_delta, "replications": replications, "ranking": ranking, "warnings": warn,
            "experiment": exp.to_dict()}


def _closed_loop(r) -> bool:
    """No Sink and work still being done: a fixed population circulates and nothing completes."""
    return (not any(c.get("type") == "Sink" for c in r.components.values())
            and any((c.get("throughput") or 0) > 0 for c in r.components.values()))


def _fixed_batch(r) -> bool:
    """Every Source hands out a fixed number of items (`count` or `replay`) into a Sink: a batch, not a flow."""
    params = _component_params(r)
    sources = [n for n, c in r.components.items() if c.get("type") == "Source"]
    return (bool(sources) and not _closed_loop(r) and r.stop_reason in ("exhausted", "items")
            and all(params.get(n, {}).get("count") is not None or params.get(n, {}).get("replay") is not None for n in sources))


def stability(results: Results | dict) -> list[dict[str, Any]]:
    """Flag saturated components and queues or WIP that grow without bound (ANA-6)."""
    r = _as_results(results)
    issues = []
    closed = _closed_loop(r)
    batch = _fixed_batch(r)
    weekly = _keeps_a_week(r)
    for name, c in r.components.items():
        util = c.get("utilization")
        if util is not None:
            if util >= 0.98 and batch:
                issues.append({"component": name, "kind": "saturated", "severity": "info",
                               "message": f"utilization {util:.3f}: busy for as long as the batch lasted, as a batch "
                                          f"released faster than it can be worked keeps it; it sets the finishing time"})
            elif util >= 0.98 and closed:
                # a fixed population at least as large as the capacity keeps it busy by design; the queue cannot grow
                issues.append({"component": name, "kind": "saturated", "severity": "info",
                               "message": f"utilization {util:.3f}: always busy, as a closed loop's population keeps "
                                          f"it; its throughput is the loop's limit"})
            elif util >= 0.98:
                issues.append({"component": name, "kind": "saturated", "severity": "error",
                               "message": f"utilization {util:.3f}: demand meets or exceeds capacity"})
            elif util >= SATURATED:
                issues.append({"component": name, "kind": "near_saturation", "severity": "warning",
                               "message": f"utilization {util:.3f}: small demand increases will cause long queues"})
        q = c.get("queue_length") or {}
        if not weekly and q.get("current", 0) > 10 and q.get("mean", 0) > 0 and q["current"] > 3 * q["mean"]:
            # A long queue at the end of the run is unbounded growth only when the server cannot drain it;
            # at moderate utilization it is a transient burst, worth a look but not an error.
            sev = "error" if util is None or util >= 0.95 else "warning"
            issues.append({"component": name, "kind": "growing_queue", "severity": sev,
                           "message": f"queue ended at {q['current']} vs mean {q['mean']:.1f}: "
                                      + ("likely unbounded growth" if sev == "error" else "a burst, or growth; check with a longer run")})
        stuck = c.get("stuck")
        if stuck and stuck["waited"] > 0 and stuck["waited"] >= ((c.get("wait") or {}).get("max") or 0.0):
            # the first in line has waited longer than any item that got its amount: nothing may ever fill it
            behind = int(q.get("current", 1)) - 1
            issues.append({"component": name, "kind": "stuck", "severity": "error",
                           "message": f"the first item in line has waited {_f(stuck['waited'], 'time')} for "
                                      f"{stuck['amount']:g} of {c.get('level')!r} (which held {stuck['level_holds']:g} "
                                      f"at the end), longer than any item that got its amount"
                                      + (f"; {behind} more wait behind it" if behind > 0 else "")
                                      + ". Items that never finish are in no latency figure, and their waiting is "
                                        "in no waiting cost"})
        if c.get("dropped", 0) > 0:
            issues.append({"component": name, "kind": "drops", "severity": "warning",
                           "message": f"{c['dropped']} items dropped at a full queue"})
    for name, res in r.resources.items():
        util, q = res.get("utilization"), res.get("queue") or res.get("waiting") or {}
        if util is None or util < 0.98 or batch or closed or weekly:
            continue
        # every unit taken throughout, and more waiting for one at the end than on average: those who hold it
        # cannot keep up. (Held throughout with nobody waiting is a resource well used, not one overrun.)
        if q.get("current", 0) > 10 and q.get("mean", 0) > 0 and q["current"] > 1.5 * q["mean"]:
            issues.append({"component": f"resources.{name}", "kind": "saturated", "severity": "error",
                           "message": f"utilization {util:.3f} and {q['current']} waiting for a unit at the end, "
                                      f"against {q['mean']:.1f} on average: demand exceeds what it can serve"})
    if weekly:
        issues += _weekly_growth(r)
    for kind, w in r.wip.items():
        series = w.get("series") or []
        if not weekly and len(series) >= 10 and w.get("mean", 0) > 0:
            t = np.asarray([p[0] for p in series], dtype=float)
            v = np.asarray([p[1] for p in series], dtype=float)
            if np.ptp(t) > 0:
                slope = float(np.polyfit(t, v, 1)[0])
                growth = slope * float(np.ptp(t))
                if growth > 2 * w["mean"] and w.get("current", 0) > w["mean"]:
                    issues.append({"component": f"wip.{kind}", "kind": "growing_wip", "severity": "error",
                                   "message": f"work in progress for {kind!r} grows ~{growth:.1f} over the run"})
    return issues


WEEK = 7 * 86400.0


def _keeps_a_week(r: Results) -> bool:
    """Some Server keeps shifts or some Source keeps hours: queues rise and fall with the week by design."""
    return any(p.get("shifts") or p.get("hours") or (isinstance(p.get("profile"), list) and len(p["profile"]) == 168)
               for p in _component_params(r).values()) or any("on_duty" in c for c in r.components.values())


def _mean_between(series, a: float, b: float) -> float | None:
    """Time-weighted mean of a step series [(t, level), ...] over [a, b)."""
    area = 0.0
    for (t0, v), (t1, _) in zip(series, series[1:] + [(b, None)]):
        lo, hi = max(t0, a), min(t1, b)
        if hi > lo:
            area += v * (hi - lo)
    return area / (b - a) if b > a else None


def _weekly_growth(r: Results) -> list[dict[str, Any]]:
    """Growth in a model that keeps a weekly calendar: the first whole week against the last, hour for hour.
    A queue left on Friday evening is the weekend's, not a trend."""
    issues = []
    start, end = r.end_time - r.measured_time, r.end_time
    weeks = int((end - start) // WEEK)
    if weeks < 2:
        if any((w.get("current") or 0) > 0 for w in r.wip.values()):
            issues.append({"component": "", "kind": "weekly_rhythm", "severity": "info",
                           "message": "the model keeps working hours and the run measures less than two whole weeks: "
                                      "what is queued at the end depends on the day and hour it ends, and growth "
                                      "cannot be told from the weekly rhythm. Measure several whole weeks "
                                      "(--duration '9 weeks' --warmup '1 week')"})
        return issues
    for kind, w in r.wip.items():
        series = [(float(p[0]), float(p[1])) for p in (w.get("series") or [])]
        if len(series) < 4:
            continue
        first = _mean_between(series, start, start + WEEK)
        last = _mean_between(series, start + (weeks - 1) * WEEK, start + weeks * WEEK)
        if first is None or last is None:
            continue
        if last > 1.5 * first + 3:
            issues.append({"component": f"wip.{kind}", "kind": "growing_wip", "severity": "error",
                           "message": f"work in progress for {kind!r} averaged {first:.1f} over the first measured week "
                                      f"and {last:.1f} over the last of {weeks} (week against week, because the model "
                                      f"keeps working hours): demand exceeds what the hours on duty can serve"})
    return issues


_TIME_BLOCKS = {"latency", "service", "wait", "left_wait", "superseded_after", "duration", "turnaround", "job_latency", "batch_age", "delay", "period",
                "overhead", "waiting", "wall", "cycle"}      # not "busy": that is the number of servers in use
_STAT_KEYS = {"mean", "std", "min", "max", "p50", "p90", "p95", "p99", "ci_low", "ci_high", "median"}


def metric_dimension(path: str) -> str | None:
    """Dimension of a metric path when it can be told from its name: times for latency/service/wait
    statistics, None for counts, ratios and anything unknown."""
    parts = path.split(".")
    if not parts:
        return None
    last = parts[-1]
    if parts[0] == "cost":
        if last in ("server_hours", "busy_hours", "item_hours", "waiting_hours"):
            return "hours"
        if last == "unit_hours":
            return None
        if len(parts) == 4 and parts[1] == "allowances" and last not in ("total", "excess", "flat"):
            return None                                   # units of the level, and counts of periods
        return None if last in ("completed", "in_time", "billed_units") else "money"
    if last in _STAT_KEYS and len(parts) >= 2 and parts[-2] in _TIME_BLOCKS:
        return "time"
    if len(parts) >= 3 and parts[-3] == "latency_by_kind" and last in _STAT_KEYS:
        return "time"
    if last in ("mean_latency", "mean_wait", "mean_in", "mean_duration", "measured_time", "wall_seconds", "end_time",
                "last_completion", "lost_work", "withdrawn_work", "billed_time"):
        return "time"
    if last == "throughput":
        return "rate"
    return None


def warnings(results: Results | dict) -> list[dict[str, Any]]:
    """Things that make a run's numbers untrustworthy: a Source that emitted nothing in the measured
    window, item kinds that never completed, and kinds with fewer than 30 completions."""
    r = _as_results(results)
    out = []
    params = _component_params(r)
    source_kinds = _source_kinds(r, params)
    for name, c in r.components.items():
        for text in c.get("settings_ignored") or []:
            out.append({"kind": "setting_ignored", "component": name, "severity": "warning", "message": text})
    # no Sink and work still being done: a closed loop, where a fixed population circulates and nothing completes
    closed = _closed_loop(r)
    if closed:
        busiest = max((n for n, c in r.components.items() if isinstance(c.get("service"), dict)),
                      key=lambda n: r.components[n].get("throughput") or 0, default=None)
        out.append({"kind": "closed_loop", "component": busiest or "", "severity": "info",
                    "message": "no Sink: a closed loop, so no item completes and item latency is empty. Read the loop "
                               "from its components"
                               + "".join(f"; components.{n}.cycle is the time of one pass (mean "
                                         f"{format_quantity(c['cycle']['mean'], 'time')})" for n, c in r.components.items()
                                         if isinstance(c.get("cycle"), dict) and c["cycle"].get("mean") is not None)
                               + (f": components.{busiest}.throughput is the rate of passes "
                                  f"({r.components[busiest].get('throughput') or 0:.4g} a second), and one pass takes the "
                                  f"population divided by that rate (wait + service at each stage)" if busiest else "")})
    if r.stop_reason == "wall_time":
        of = f" of {_f(r.duration, 'time')} ({r.end_time / r.duration:.2%} of the planned run)" if r.duration else ""
        out.append({"kind": "stopped_early", "component": "", "severity": "warning",
                    "message": f"stopped by the limit on real time at t = {_f(r.end_time, 'time')}{of}; "
                               f"every number here covers that much and no more"})
    last = getattr(r, "last_completion", None)
    if r.stop_reason == "exhausted" and r.duration and last is not None and last < 0.98 * r.end_time:
        out.append({"kind": "ran_out_of_work", "component": "", "severity": "info",
                    "message": f"the model had nothing left to do after {_f(last, 'time')} (last_completion), and the run "
                               f"went on to {_f(r.end_time, 'time')}: rates and utilizations are averaged over all of "
                               f"it. Leave the duration out and a fixed batch stops when it is done"})
    for name, c in r.components.items():
        if c.get("type") == "Source" and c.get("replay_items") and params.get(name, {}).get("count") is None \
                and r.stop_reason not in ("exhausted",) and c.get("handed_out", 0) < c["replay_items"]:
            out.append({"kind": "replay_cut_short", "component": name, "severity": "warning",
                        "message": f"{name}: {c['replay_items'] - c['handed_out']} of its {c['replay_items']} replay items "
                                   f"had not arrived when the run ended at {_f(r.end_time, 'time')}"})
        if c.get("type") == "ExternalCall" and (c.get("timed_by") or {}).get("wall", 0) and c.get("calls"):
            mean = (c.get("service") or {}).get("mean")
            if mean is not None and mean < 0.01 and not c.get("overlap"):
                out.append({"kind": "wall_clock_timing", "component": name, "severity": "warning",
                            "message": f"{name}: {c['timed_by']['wall']} of {c['calls']} real calls took their service time from "
                                       f"the wall clock (mean {_f(mean, 'time')}) because the response had no 'duration'; "
                                       f"under virtual time that makes the real code nearly free. Report a duration, "
                                       f"set timing: model with a duration, or pace the run with --realtime-factor"})
        if c.get("type") == "Source" and c.get("generated", 0) == 0:
            if closed and params.get(name, {}).get("count") is not None:
                continue     # a fixed population released before the warmup: the loop's stock, not a silent source
            ia = params.get(name, {}).get("interarrival")
            hint = f"; mean interarrival {_f(_mean_of(ia), 'time')}" if _mean_of(ia) is not None else ""
            out.append({"kind": "silent_source", "component": name, "severity": "error",
                        "message": f"{name} emitted no items in the measured window ({_f(r.measured_time, 'time')}){hint}; "
                                   f"lengthen the run or check the arrival process"})
    for kind, it in r.items.items():
        n = it.get("completed", 0)
        if n == 0:
            if closed or (source_kinds and kind not in source_kinds):
                continue     # internal kinds (pipeline steps, batches) are absorbed, not completed
            out.append({"kind": "empty_kind", "component": kind, "severity": "error",
                        "message": f"no item of kind {kind!r} completed; its latency statistics are empty"})
        elif n < 30 and not (r.stop_reason == "exhausted" and getattr(r, "random_streams", None) == 0):
            # (a list worked through to its end with nothing drawn at random is exact, however short)
            out.append({"kind": "few_samples", "component": kind, "severity": "warning",
                        "message": f"only {n} item{'' if n == 1 else 's'} of kind {kind!r} completed; percentiles are "
                                   f"unreliable below 30"})
    return out


def _component_params(r: Results) -> dict[str, dict]:
    """Effective parameters per top-level component (spec values merged with overrides), best effort."""
    params = {}
    for c in ((r.model_dict or {}).get("components") or []):
        p = dict(c.get("params") or {})
        if c.get("spec"):
            try:
                from .specs import default_library
                sp = default_library().resolve(c["spec"])
                p = {**sp.params_for(c.get("fidelity") or sp.fidelity), **p}
            except Exception:
                pass
        params[c.get("name")] = p
    return params


def _source_kinds(r: Results, params: dict[str, dict] | None = None) -> set[str]:
    """Item kinds that Sources emit; other kinds (pipeline steps, batches) are internal."""
    params = params if params is not None else _component_params(r)
    return {params[n].get("kind", "item") for n, c in r.components.items() if c.get("type") == "Source" and n in params}


def _mean_of(spec: Any) -> float | None:
    if spec is None:
        return None
    try:
        from .components.base import resolve_value, Param
        v = resolve_value(Param("time"), spec, "warnings", "interarrival")
        if hasattr(v, "mean"):
            return float(v.mean())
        return float(v)
    except Exception:
        return None


def critical_path(results: Results | dict) -> dict[str, Any]:
    r = _as_results(results)
    return {name: c["critical_path"] for name, c in r.components.items() if "critical_path" in c}


def latency_breakdown(results: Results | dict) -> dict[str, Any]:
    """Attribute end-to-end latency to stages, per item kind (ANA-1 for latency-bound systems).

    Uses items kept by sinks (`keep_items: true`). For each stage: mean time spent inside it
    and mean time waiting in front of it (queue, or time carried inside a parent batch item).
    `share` is the stage's fraction of mean end-to-end latency; stages are sorted by share.
    """
    r = _as_results(results)
    per_kind: dict[tuple[str, str], dict[str, Any]] = {}
    for sink, c in r.components.items():
        totals = c.get("stage_totals") or {}
        for kind, t in totals.items():
            if t.get("n"):
                per_kind[(kind, sink)] = {"n": t["n"], "latency": t["latency_sum"], "order": list(t["order"]),
                                          "stages": {k: dict(v) for k, v in t["stages"].items()}}
        if totals:
            continue  # streaming totals cover this sink; kept items would double count
        for it in c.get("items") or []:
            kind = it["kind"]
            agg = per_kind.setdefault((kind, sink), {"n": 0, "latency": 0.0, "stages": {}, "order": []})
            end = it.get("completed_at")
            if end is None:
                continue
            agg["n"] += 1
            agg["latency"] += end - it["created"]
            prev_exit = it["created"]
            for h in it["history"]:
                st = agg["stages"].setdefault(h["component"], {"wait": 0.0, "in": 0.0, "n": 0})
                if h["component"] not in agg["order"]:
                    agg["order"].append(h["component"])
                enter = h["enter"]
                exit_ = h["exit"] if h["exit"] is not None else end
                st["wait"] += max(0.0, enter - prev_exit)
                st["in"] += max(0.0, exit_ - enter)
                st["n"] += 1
                prev_exit = exit_
    sinks_per_kind: dict[str, int] = {}
    for kind, _sink in per_kind:
        sinks_per_kind[kind] = sinks_per_kind.get(kind, 0) + 1
    out: dict[str, Any] = {}
    for (kind, sink), agg in per_kind.items():
        n = agg["n"]
        if n == 0:
            continue
        mean_lat = agg["latency"] / n
        stages = []
        for name in agg["order"]:
            st = agg["stages"][name]
            mean_wait, mean_in = st["wait"] / n, st["in"] / n
            stages.append({"stage": name, "mean_wait": mean_wait, "mean_in": mean_in, "visits": st["n"] / n,
                           "share": ((mean_wait + mean_in) / mean_lat) if mean_lat > 0 else 0.0})
        stages.sort(key=lambda s: -s["share"])
        # One entry per kind; when a kind ends in several sinks, one per (kind, sink): different journeys.
        key = kind if sinks_per_kind[kind] == 1 else f"{kind} @ {sink}"
        out[key] = {"items": n, "mean_latency": mean_lat, "sink": sink, "stages": stages}
    return out


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _clock(t: float, bucket: float, long_run: bool) -> str:
    """A span's start as the model's clock has it (time 0 is Monday 00:00), or as a plain time for short spans."""
    if bucket < 60:
        return _f(float(t), "time")
    day, rest = divmod(int(round(t)), 86400)
    week = f"week {day // 7 + 1} " if long_run else ""
    if bucket >= 7 * 86400:
        return f"week {day // 7 + 1}"
    hhmm = f" {rest // 3600:02d}:{rest % 3600 // 60:02d}" if bucket < 86400 else ""
    return f"{week}{_DAYS[day % 7]}{hhmm}"


def _over_time(r: Results) -> list[str]:
    tl = r.timeline
    if not tl or len(tl.get("rows") or []) < 3:
        return []
    bucket, rows = tl["bucket"], tl["rows"]
    long_run = rows[-1]["end"] - rows[0]["start"] > 7 * 86400
    out = []
    for row in rows:
        part = row["end"] - row["start"] < bucket * (1 - 1e-9)
        out.append([_clock(row["start"], bucket, long_run) + (" (part)" if part else ""), str(row["completed"]),
                    _f(row["latency_mean"], "time"), _f(row["latency_p95"], "time"),
                    f"{row['in_system']:.3g}" if row["in_system"] is not None else "-"])
    head = ["from", "completed", "mean time in the system", "95th percentile", "in the system (mean)"]
    kinds = list(rows[0].get("by_kind") or {})
    if 2 <= len(kinds) <= 6:                    # which kinds the completed were, a column each
        head += kinds
        for row, cells in zip(rows, out):
            cells += [str(row["by_kind"][k]) for k in kinds]
    lines = ["## Over time", "", f"Spans of {_f(float(bucket), 'time')}; `timeline` in the results has the figures.", "",
             _table(head, out), ""]
    week = [h for h in tl.get("hour_of_week") or [] if h["completed"]]
    if len(week) > 1:
        days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

        def said(h):
            return f"{days[h['hour'] // 24]} {h['hour'] % 24:02d}:00 ({h['completed']} completed, mean {_f(h['latency_mean'], 'time')})"
        lines += [f"By hour of the week, over all the weeks: most completed from {said(max(week, key=lambda h: h['completed']))}, "
                  f"slowest from {said(max(week, key=lambda h: h['latency_mean']))}; "
                  f"`timeline.hour_of_week` has all 168.", ""]
    return lines


def _f(v: Any, dim: str | None = None) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, np.integer)) and dim is None:
        return str(int(v))
    if isinstance(v, (float, np.floating)):
        if dim:
            return format_quantity(0.0 if abs(float(v)) < 1e-9 else float(v), dim)
        x = float(v)
        if 1e4 <= abs(x) < 1e15:                # a count or a large amount: in full, not 1.123e+04
            return f"{x:.0f}"
        return f"{x:.4g}"
    return str(v)


def _table(headers: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def money(v: Any, currency: str | None = None) -> str:
    if v is None:
        return "-"
    v = float(v)
    text = f"{v:,.2f}" if v == 0 or abs(v) >= 1 else f"{v:.3g}"         # a price of 0.024 a minute is not 0.02
    return f"{text} {currency}" if currency else text


def _count(v: Any) -> str:
    return "-" if v is None else (f"{float(v):,.0f}" if abs(float(v)) >= 1000 else f"{float(v):.4g}")


def cost_lines(cost: dict | None) -> list[str]:
    """The Cost section of a report: what was spent where, what waiting cost, what was earned."""
    if not cost:
        return []
    cur = cost.get("currency")
    lines = ["## Cost", ""]
    head = [["total cost", money(cost.get("total"), cur)],
            ["per hour (every clock hour of the measured time)", money(cost.get("per_hour"), cur)],
            ["per completed item (items of every kind that reached a Sink)", money(cost.get("per_item"), cur)]]
    if cost.get("holding"):
        head[1:1] = [["of which capacity and use", money(cost.get("spend"), cur)],
                     ["of which items held", money(cost.get("holding"), cur)]]
    if cost.get("revenue"):
        head += [["value of completed items", money(cost.get("revenue"), cur)], ["net", money(cost.get("net"), cur)],
                 ["net per hour (every clock hour)", money(cost.get("net_per_hour"), cur)]]
    lines += [_table(["over the measured time", "amount"], head), ""]
    rows = []
    lost = any("left" in c for c in (cost.get("components") or {}).values())    # someone prices an item that left
    polled = any("ticks" in c for c in (cost.get("components") or {}).values())
    billed = any("billed" in c for c in (cost.get("components") or {}).values())    # jobs billed in whole units
    waited = any("waiting" in c for w in ("components", "resources") for c in (cost.get(w) or {}).values())
    kinds = (("provided", "busy", "items") + (("waiting",) if waited else ()) + (("left",) if lost else ()) + (("ticks",) if polled else ())
             + (("billed",) if billed else ()))
    ledger = cost.get("ledger") or {}

    def source(prefix: str) -> str:
        """Where a row's amounts come from: 'measured', 'assumed (0.1 to 0.3)', 'not stated'."""
        found = []
        for path, p in ledger.items():
            if path.startswith(prefix + "."):
                text = p.get("source") or "not stated"
                if "low" in p and "high" in p:      # the amounts are kept by the hour: say which one the range is of
                    text += f" ({path.split('.')[-1]} {p['low']:.4g} to {p['high']:.4g})"
                if text not in found:
                    found.append(text)
        return ", ".join(found) or "not stated"

    spend = cost.get("spend") or 0.0
    for where in ("components", "resources"):
        for name, c in sorted((cost.get(where) or {}).items(), key=lambda kv: -(kv[1].get("total") or 0)) if ledger \
                else (cost.get(where) or {}).items():
            rows.append([name if where == "components" else f"resources.{name}", _count(c.get("server_hours")),
                         _count(c.get("busy_hours")), *(money(c.get(k)) if c.get(k) else "-" for k in kinds),
                         money(c.get("total"))]
                        + ([f"{100 * (c.get('total') or 0) / spend:.0f}%" if spend > 0 else "-",
                            source(f"{where}.{name}")] if ledger else []))
    if rows:
        lines += [_table(["where", "server-hours provided", "server-hours busy", "for being there", "for being busy",
                          "for items"] + (["for waiting there"] if waited else []) + (["for items that left"] if lost else []) + (["for polling"] if polled else []) + (["for billed units"] if billed else [])
                         + ["total"] + (["share of spend", "the price is"] if ledger else []), rows), ""]
    if cost.get("levels"):
        more = [(k, n, h) for k, n, h in (("ordering", "orders", "orders"), ("bought", "ordered", "units ordered"),
                                          ("losing", "lost", "units lost"), ("collecting", "collections", "collections"),
                                          ("taking_away", "collected", "units collected"))
                if any(k in c for c in cost["levels"].values())]
        lines += [_table(["level kept", "unit-hours", "for keeping it"]
                         + [x for _k, _n, h in more for x in (h, f"for {h}")] + (["total"] if more else [])
                         + (["the price is"] if ledger else []),
                         [[name, _count(c.get("unit_hours")), money(c.get("keeping", c.get("total")))]
                          + [x for k, n, _h in more for x in ((_count(c.get(n)), money(c.get(k))) if k in c else ("-", "-"))]
                          + ([money(c.get("total"))] if more else [])
                          + ([source(f"levels.{name}")] if ledger else []) for name, c in cost["levels"].items()]), ""]
    if cost.get("allowances"):
        lines += [_table(["allowance (level)", "used", "included", "over", "periods (whole or part)", "of which over", "paid for the excess"]
                         + (["flat fee"] if any("flat" in c for c in cost["allowances"].values()) else [])
                         + (["the price is"] if ledger else []),
                         [[name, _count(c.get("used")), _count(c.get("included")), _count(c.get("over")),
                           str(c.get("periods", 0)), str(c.get("periods_over", 0)), money(c.get("excess", c.get("total")))]
                          + ([money(c.get("flat")) if "flat" in c else "-"]
                             if any("flat" in x for x in cost["allowances"].values()) else [])
                          + ([source(f"allowances.{name}")] if ledger else [])
                          for name, c in cost["allowances"].items()]), ""]
    timed = any("in_time" in c for c in (cost.get("items") or {}).values())
    undone = any(c.get("unfinished") for c in (cost.get("items") or {}).values())
    rows = [[kind, _f(int(c.get("completed") or 0))] + ([_f(int(c.get("unfinished") or 0))] if undone else [])
            + [money(c.get("revenue")) if c.get("revenue") else "-"]
            + ([f"{100 * c['in_time']:.0f}%" if c.get("in_time") is not None else "-"] if timed else [])
            + [_count(c.get("item_hours")), _count(c.get("waiting_hours")), money(c.get("holding")) if c.get("holding") else "-"]
            + ([source(f"items.{kind}")] if ledger else [])
            for kind, c in (cost.get("items") or {}).items()]
    if rows:
        lines += [_table(["kind", "completed"] + (["not finished at the end"] if undone else []) + ["value"]
                         + (["done in time for full value"] if timed else [])
                         + ["item-hours in the system", "of which waiting (completed items)",
                            "holding and waiting cost"] + (["the price is"] if ledger else []), rows), ""]
        many = [(kind, c) for kind, c in cost["items"].items()
                if (c.get("unfinished") or 0) > 0.05 * max(1.0, c.get("completed") or 0)]
        if many:
            kind, c = max(many, key=lambda x: x[1]["unfinished"])
            lines += [f"Not finished when the run ended: {int(c['unfinished']):,} of kind {kind}"
                      + (f" (and {len(many) - 1} more kind{'s' if len(many) > 2 else ''})" if len(many) > 1 else "")
                      + f", against {int(c.get('completed') or 0):,} completed. They earned no value and their waiting is "
                        "not priced" + (", and \"done in time\" is a share of the completed only" if timed else "")
                      + ". A longer run, or a warm-up, makes them a smaller part.", ""]
    notes = [f"- costs.{path}: {p['note']}" for path, p in ledger.items() if p.get("note")]
    if notes:
        lines += ["Notes on the prices:", *notes, ""]
    guesses = [f"costs.{path}" for path, p in ledger.items() if p.get("source") == "assumed" and not ("low" in p and "high" in p)]
    if guesses:
        lines += ["Assumed with no range (give low and high, so a recommendation can be checked at both ends): "
                  + ", ".join(guesses) + ".", ""]
    lines += ["Totals grow with the length of the run: compare runs by the per-hour and per-item figures.", ""]
    return lines


def report(results: Results | dict, fmt: str = "markdown", title: str | None = None) -> str:
    """Human (Markdown) or machine (JSON) report of one run (ANA-5)."""
    r = _as_results(results)
    bn = bottlenecks(r)
    st = stability(r)
    cp = critical_path(r)
    lb = latency_breakdown(r)
    if fmt == "json":
        d = r.to_dict(compact=True)
        d.update({"bottlenecks": bn, "stability": st, "critical_path": cp, "latency_breakdown": lb})
        return json.dumps(d, indent=2, default=str)
    lines = [f"# {title or r.model}", ""]
    lines += ["## Run", "",
              _table(["duration", "warm-up", "measured", "last completion", "seed", "stopped", "events", "wall time"],
                     [[_f(r.duration, "time"), _f(r.warmup, "time"), _f(r.measured_time, "time"),
                       _f(getattr(r, "last_completion", None), "time"), str(r.seed),
                       r.stop_reason, str(r.event_count), f"{r.wall_seconds:.2f} s"]]), ""]
    wn = warnings(r)
    if wn:
        lines += ["## Warnings", ""] + [f"- **{w['severity']}** {w['message']}" for w in wn] + [""]
    lines += ["## Items", ""]
    rows = []
    sinks_by_kind: dict[str, list[str]] = {}
    for sname, c in r.components.items():
        if c.get("type") == "Sink":
            for k in (c.get("by_kind") or {}):
                sinks_by_kind.setdefault(k, []).append(sname)
    src_kinds = _source_kinds(r)
    for kind, it in r.items.items():
        lat = it["latency"]
        if it.get("completed", 0) == 0 and src_kinds and kind not in src_kinds:
            continue      # internal kinds (pipeline steps, poller batches) are absorbed, never completed
        for sname in (sinks_by_kind.get(kind) or []) if len(sinks_by_kind.get(kind) or []) > 1 else []:
            sc = r.components[sname]
            sl = (sc.get("latency_by_kind") or {}).get(kind) or {}
            n = (sc.get("by_kind") or {}).get(kind, 0)
            rows.append([f"{kind} @ {sname}", str(n), f"{n / r.measured_time:.4g}/s" if r.measured_time else "-",
                         _f(sl.get("mean"), "time"), _f(sl.get("p50"), "time"), _f(sl.get("p95"), "time"),
                         _f(sl.get("p99"), "time"), _f(sl.get("max"), "time"), "-", "-",
                         f"components.{sname}.latency_by_kind.{kind}"])
        rows.append([kind, str(it["completed"]), f"{it['throughput']:.4g}/s", _f(lat.get("mean"), "time"),
                     _f(lat.get("p50"), "time"), _f(lat.get("p95"), "time"), _f(lat.get("p99"), "time"),
                     _f(lat.get("max"), "time"), _f((it.get("wait") or {}).get("mean"), "time"),
                     _f(r.wip.get(kind, {}).get("mean")), f"items.{kind}.latency"])
    lines += [_table(["kind", "completed", "throughput", "latency mean", "p50", "p95", "p99", "max", "wait mean", "WIP mean",
                      "metric"], rows), ""]
    lines += cost_lines(r.cost)
    lines += _over_time(r)
    lines += ["## Components", ""]
    rows = []
    for name, c in r.components.items():
        q = c.get("queue_length", {})
        w = c.get("wait", {})
        rows.append([name, c.get("type", ""), _f(c.get("utilization")), _f(q.get("mean")), _f(q.get("max")),
                     _f(w.get("mean"), "time"), _f(w.get("p95"), "time"), str(c.get("in_count", "")),
                     str(c.get("out_count", "")), str(c.get("dropped", 0))])
    lines += [_table(["component", "type", "utilization", "queue mean", "queue max", "wait mean", "wait p95", "in", "out",
                      "dropped"], rows), ""]
    gave_up = {n: c for n, c in r.components.items() if "left" in c}
    if gave_up:
        lines += ["## Items that gave up", ""]
        balk = any("balked" in c for c in gave_up.values())
        rows = [[name, str(c["left"]), f"{c.get('left_share', 0):.1%}"] + ([str(c.get("balked", ""))] if balk else [])
                + [_f((c.get("left_wait") or {}).get("mean"), "time"), _f((c.get("left_wait") or {}).get("max"), "time")]
                for name, c in gave_up.items()]
        lines += [_table(["component", "left unserved", "share of arrivals"] + (["turned away on arrival"] if balk else [])
                         + ["waited, mean", "waited, longest"], rows), ""]
        if balk:
            lines += ["Those turned away on arrival found the queue too long and never waited; "
                      "the waits are of the ones that did.", ""]
    replaced = {n: c for n, c in r.components.items() if c.get("jobs_superseded")}
    if replaced:
        called = {n: c for n, c in r.components.items() if c.get("withdrawn")}
        lines += ["## Jobs replaced by a newer one", ""]
        rows = []
        for name, c in replaced.items():
            total = c["jobs_superseded"] + c.get("jobs_completed", 0) + c.get("jobs_failed", 0)
            after = c.get("superseded_after") or {}
            rows.append([name, str(c["jobs_superseded"]), f"{c['jobs_superseded'] / total:.1%}" if total else "-",
                         _f(after.get("mean"), "time"), _f(after.get("p50"), "time"),
                         str(sum(s.get("cancelled", 0) for s in c.get("steps", {}).values()))])
        lines += [_table(["pipeline", "jobs replaced", "share of jobs ended", "replaced after, mean", "median",
                          "steps called back"], rows), ""]
        if called:
            lines += [_table(["server", "steps stopped while being worked on", "time already spent on them"],
                             [[n, str(c["withdrawn"]), _f(c.get("withdrawn_work"), "time")] for n, c in called.items()]), ""]
        lines += ["A replaced job is not completed: it counts as left. Its waiting steps were taken out of their "
                  "queues; the time spent on the ones stopped stays in the servers' busy time and in the cost.", ""]
    part_time = {n: c for n, c in r.components.items() if "utilization_of_clock" in c}
    if part_time:
        lines += ["## Working time", "",
                  "Utilization above is of the servers able to work. Here: the share of all servers and all hours "
                  "that were on shift, in working order, and busy.", ""]
        rows = [[name, _f(c.get("on_duty")), _f(c.get("availability")), _f(c.get("able")),
                 _f(c.get("utilization_of_clock")), str(c.get("breakdowns", "-")), str(c.get("interrupted", "-")),
                 _f(c.get("lost_work"), "time") if c.get("lost_work") else "-", str(c.get("paused", "-")),
                 f"{c['held_over']} at {c['closures']} closings" if c.get("closures") else "-"]
                for name, c in part_time.items()]
        lines += [_table(["component", "on shift", "in working order", "able to work", "busy", "breakdowns",
                          "jobs stopped by a breakdown", "work lost to restarts", "jobs paused at a shift's end",
                          "items held over a closing"], rows), ""]
        lines += ["Able to work: in working order and on shift, or finishing the job in hand after hours. An item "
                  "held over a closing waits until the next shift: that wait is in the wait and latency figures.", ""]
    real = {n: c for n, c in r.components.items() if c.get("type") == "ExternalCall"}
    if real:
        lines += ["## Real code in the loop", ""]
        rows = []
        for name, c in real.items():
            sv, wl, tb = c.get("service") or {}, c.get("wall") or {}, c.get("timed_by") or {}
            timing = ", ".join(f"{v} {k}" for k, v in tb.items() if v) or "-"
            rows.append([name, str(c.get("implementation", "")), str(c.get("calls", 0)), str(c.get("failed", 0)),
                         str(c.get("dropped", 0)), str(c.get("errors", 0)), _f(sv.get("mean"), "time"), _f(sv.get("p50"), "time"),
                         _f(sv.get("p95"), "time"), _f(wl.get("mean"), "time"), _f(wl.get("max"), "time"), timing])
        lines += [_table(["component", "implementation", "calls", "failed", "dropped", "errors", "service mean", "p50", "p95",
                          "wall mean", "wall max", "timing"], rows), ""]
    if r.resources:
        lines += ["## Resources", ""]
        rows = [[name, res.get("kind", ""), _f(res.get("capacity", res.get("rate"))), _f(res.get("utilization")),
                 _f((res.get("queue") or res.get("waiting") or {}).get("mean")), _f((res.get("wait") or {}).get("mean"), "time")]
                for name, res in r.resources.items()]
        lines += [_table(["resource", "kind", "capacity/rate", "utilization", "waiting mean", "wait mean"], rows), ""]
    if getattr(r, "levels", None):
        lines += ["## Levels", ""]
        per = {name: [p["added"] for p in v.get("periods") or []] for name, v in r.levels.items() if v.get("reset_every")}
        rows = [[name, _f(v.get("final")), _f(v.get("mean")), _f(v.get("max"))]
                + ([f"every {format_quantity(v['reset_every'], 'time')}", str(len(per[name])),
                    _f(sum(per[name]) / len(per[name])) if per[name] else "-",
                    _f(min(per[name])) if per[name] else "-", _f(max(per[name])) if per[name] else "-"]
                   if name in per else ["-"] * 5 if per else [])
                for name, v in r.levels.items()]
        lines += [_table(["level", "final", "mean", "max"] + (["goes back to its start", "periods (whole or part)",
                                                               "added a period, mean", "least", "most"] if per else []), rows), ""]
        used = {name: v for name, v in r.levels.items()
                if v.get("taken") or v.get("orders") is not None or v.get("collections") is not None}
        if used:
            any_per = any(v.get("period_taken_mean") is not None for v in used.values())
            any_ord = any(v.get("orders") is not None for v in used.values())
            any_col = any(v.get("collections") is not None for v in used.values())
            lines += [_table(["level", "taken"] + (["taken a period, mean", "most"] if any_per else [])
                             + (["orders", "ordered", "on its way at the end"] if any_ord else [])
                             + (["collections", "collected", "still to go at the end"] if any_col else []),
                             [[name, _f(v.get("taken") or 0.0)]
                              + ([_f(v.get("period_taken_mean")), _f(v.get("period_taken_max"))] if any_per else [])
                              + ([_f(v.get("orders")), _f(v.get("ordered")), _f(v.get("on_order"))] if any_ord else [])
                              + ([_f(v.get("collections")), _f(v.get("collected")), _f(v.get("to_collect"))] if any_col else [])
                              for name, v in used.items()]), ""]
        takes = {name: c for name, c in r.components.items() if c.get("type") == "Take"}
        if takes:
            lines += [_table(["Take", "level", "items through", "taken", "had to wait", "wait mean", "wait max",
                              "waiting at the end"],
                             [[name, str(c.get("level")), str(c.get("out_count", 0)),
                               _f(c.get("taken")), str(c.get("short", 0)), _f((c.get("wait") or {}).get("mean"), "time"),
                               _f((c.get("wait") or {}).get("max"), "time"),
                               str(int((c.get("queue_length") or {}).get("current", 0)))]
                              for name, c in takes.items()]), ""]
        lost = {name: v for name, v in r.levels.items() if v.get("holds") is not None}
        if lost:
            lines += ["Levels that hold only so much: " + "; ".join(
                f"{name} holds {_f(v['holds'])}, and {_f(v.get('lost') or 0)} was added when there was no room for it"
                for name, v in lost.items()) + ".", ""]
        if per:
            lines += ["A level that goes back to its start reads as this period's amount, so `final` is what the last "
                      "period had reached when the run ended (0 when it ended on a reset).", ""]
    lines += ["## Bottlenecks", ""]
    if bn:
        lines += [_table(["rank", "component", "utilization", "queue mean", "wait p95", "saturated"],
                         [[str(b["rank"]), b["component"], _f(b["utilization"]), _f(b["queue_length"]),
                           _f(b["wait_p95"], "time"),
                           ("busy throughout (a batch)" if _fixed_batch(r) else "busy throughout (a closed loop)"
                            if _closed_loop(r) else "True") if b["saturated"] else "False"] for b in bn[:10]]), ""]
    else:
        lines += ["No components with utilization statistics.", ""]
    lines += ["## Stability", ""]
    if st:
        lines += [f"- **{i['severity']}** `{i['component']}` ({i['kind']}): {i['message']}" for i in st] + [""]
    else:
        lines += ["No stability problems detected.", ""]
    if lb:
        lines += ["## Latency breakdown", ""]
        for kind, b in lb.items():
            lines.append(f"**{kind}** ({b['items']} items, mean latency {_f(b['mean_latency'], 'time')}); "
                         "wait = queue or time carried inside a batch, in = time inside the stage")
            lines.append("")
            lines += [_table(["stage", "share", "mean wait", "mean in"],
                             [[s["stage"], f"{s['share']:.0%}", _f(s["mean_wait"], "time"), _f(s["mean_in"], "time")]
                              for s in b["stages"]]), ""]
            stopped = [s["stage"] for s in b["stages"]
                       if (r.components.get(s["stage"]) or {}).get("interrupted") or (r.components.get(s["stage"]) or {}).get("paused")]
            if stopped:
                lines += [f"Time in {', '.join(stopped)} includes the repairs and closed hours a job in hand sat "
                          f"through (see Working time).", ""]
    cp = {k: v for k, v in cp.items() if v.get("most_common")}
    if cp:
        lines += ["## Critical path", ""]
        for name, c in cp.items():
            top = [p["count"] for p in c.get("paths") or []]
            tie = sum(1 for n in top if n == top[0]) - 1 if top else 0
            lines.append(f"**{name}**: most common path `{' -> '.join(c['most_common'])}` "
                         + (f"({tie} other path{'s' if tie > 1 else ''} as common) " if tie else "")
                         + f"(a step's share is how often it lay on the longest chain; zero-duration steps are rarely on it)")
            lines.append("")
            cond = any("skipped" in v for v in c["steps"].values())     # some steps run only for some jobs
            lost = any("not_run" in v for v in c["steps"].values())     # some never started: an earlier step failed
            lines += [_table(["step", "on critical path", "mean duration", "mean wait"] + (["skipped"] if cond else [])
                             + (["not run"] if lost else []),
                             [[s, f"{v['on_path_fraction']:.0%}", _f(v["mean_duration"], "time"), _f(v["mean_wait"], "time")]
                              + ([str(v["skipped"]) if "skipped" in v else ""] if cond else [])
                              + ([str(v.get("not_run", 0))] if lost else [])
                              for s, v in c["steps"].items()]), ""]
            if lost or c.get("failed_jobs"):
                lines += ["The shares are of the jobs that succeeded: a failed job has no critical path here."
                          + (" A step not run never started for that job, because a step before it failed."
                             if lost else ""), ""]
            if cond:
                lines += ["A skipped step did not run for that job (its `when` did not match, its `chance` fell "
                          "the other way, or it is switched off); "
                          "its durations are of the jobs it ran for.", ""]
    return "\n".join(lines)



def _steady_notes(exp) -> list[str]:
    lines: list[str] = []
    unstable: dict[str, list[str]] = {}
    for name, reps in exp.scenarios.items():
        try:
            found = stability(reps.results[0]) if reps.results else []
        except Exception:
            continue
        for i in found:
            if i.get("severity") == "error":
                unstable.setdefault(name, []).append(f"{i['component']} {i['kind']}")
    if unstable:
        lines += ["Not in a steady state, so its figures depend on the length of the run: "
                  + "; ".join(f"{n} ({', '.join(v)})" for n, v in unstable.items()) + ".", ""]
    return lines


def _experiment_notes(exp) -> list[str]:
    """What a reader of the tables must know about the runs behind them: runs that stand for others, and the
    warnings a single `run` would have printed about a run that was cut short or outlasted its work."""
    lines = []
    names = list(exp.scenarios)
    once = [n for n, reps in exp.scenarios.items() if reps.n > 1 and any(r.get("stands_for_seed") is not None
                                                                         for r in reps.results)]
    if once:
        which = "this model" if len(once) == len(names) else ", ".join(once)
        lines += [f"Nothing in {which} is drawn at random, so every seed gives the same run: one run was made "
                  f"per scenario and stands for all {exp.scenarios[once[0]].n} replications.", ""]
    said: dict[str, list[str]] = {}
    for name, reps in exp.scenarios.items():
        if not reps.results:
            continue
        try:
            found = warnings(reps.results[0])
        except Exception:               # a note is not worth failing the report for
            continue
        for w in found:
            if w.get("kind") in ("ran_out_of_work", "stopped_early", "replay_cut_short"):
                said.setdefault(w["message"], []).append(name)
    for message, where in said.items():
        scope = "" if len(where) == len(names) else f" ({', '.join(where)})"
        lines += [f"Note{scope}: {message}.", ""]
    lines += _steady_notes(exp)
    return lines


def unstable_parts(results: Results | dict) -> list[str]:
    """The parts of a run that were not in a steady state (saturated, or a queue that only grows): its figures
    then depend on how long it ran. Empty when the run was steady or cannot be judged."""
    try:
        return [f"{i['component']} {i['kind']}" for i in stability(results) if i.get("severity") == "error"]
    except Exception:  # noqa: BLE001
        return []


def experiment_compact(exp, metrics: list[str], title: str = "Experiment") -> str:
    """One table for the whole experiment: a row a scenario, a column a metric, the mean over the replications
    with its 95% half-width when there is more than one."""
    names = list(exp.scenarios)
    n = len(exp.scenarios[names[0]].seeds)
    rows = []
    paired = {met: exp.comparisons(met) for met in metrics} if len(names) > 1 else {}
    for name in names:
        row = [name]
        for met in metrics:
            c = exp.scenarios[name].ci(met)
            dim = metric_dimension(met)
            cell = _f(c.get("mean"), dim) + (f" ± {_f(c['half_width'], dim)}" if n > 1 and c.get("half_width") else "")
            d = paired.get(met, {}).get(name)
            if d and d.get("relative_change") is not None:      # against the base, run for run on the same seeds
                sure = d.get("exact") or (d["n"] >= 2 and d["significant"])
                cell += f" ({d['relative_change']:+.1%}{'' if sure else ' ?'})"
            row.append(cell)
        rows.append(row)
    against = (" In brackets: the change against the base, paired run for run; `?` marks one that is not "
               "significant at 5%" + (" (one run each: none is tested)." if n < 2 else ".")) if paired else ""
    return "\n".join([f"# {title}", "", f"{len(names)} scenarios, {n} replication{'s' if n != 1 else ''} each; "
                      f"means{' ± the 95% half-width' if n > 1 else ''}. The first scenario is the base.{against}", "",
                      _table(["scenario"] + metrics, rows), "", *_steady_notes(exp)])


def experiment_report(exp, metrics: list[str], title: str = "Experiment") -> str:
    base = next(iter(exp.scenarios))
    lines = [f"# {title}", "", f"Replications per scenario: {next(iter(exp.scenarios.values())).n} "
             f"(same seeds in every scenario, so differences are paired)", ""]
    lines += _experiment_notes(exp)
    for metric in metrics:
        lines += [f"## {metric}", ""]
        dim = metric_dimension(metric)
        rows = [[row["scenario"], _f(row["mean"], dim), _f(row["ci_low"], dim), _f(row["ci_high"], dim), str(row["n"])]
                for row in exp.table(metric)]
        if dim == "money":
            first = next(iter(exp.scenarios.values())).results
            cur = ((first[0].get("cost") or {}).get("currency") if first else None)
            if cur:
                lines += [f"Amounts in {cur}.", ""]
        lines += [_table(["scenario", "mean", "CI low", "CI high", "n"], rows), ""]
        comps = exp.comparisons(metric) if len(exp.scenarios) > 1 else {}
        if comps:
            rows = [[name, _f(c["mean_diff"], dim), _f(c["ci_low"], dim), _f(c["ci_high"], dim),
                     f"{c['relative_change']:+.1%}" if c.get("relative_change") is not None else "-",
                     "-" if c.get("exact") or c["n"] < 2 else f"{c['p_value']:.3g}",
                     "exact" if c.get("exact") else "one run: not tested" if c["n"] < 2
                     else "yes" if c["significant"] else "no"] for name, c in comps.items()]
            if any(c["n"] < 2 and not c.get("exact") for c in comps.values()):
                lines += ["One replication a scenario: the difference is one run against one run, and whether chance "
                          "alone could give it is not known. Ask for more (--replications 5).", ""]
            if any(c.get("exact") for c in comps.values()):
                lines += ["Exact: every replication gave the same number on both sides, so the difference is not a "
                          "matter of chance and one replication says it all.", ""]
            lines += [f"Paired differences vs {base}:", "",
                      _table(["scenario", "mean diff", "CI low", "CI high", "relative", "p-value", "significant"], rows), ""]
    return "\n".join(lines)


def charts(results: Results | dict, out_dir: str) -> list[str]:
    """Write PNG charts (WIP over time, utilization bars). Needs matplotlib; returns written paths."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # pragma: no cover
        return []
    from pathlib import Path
    r = _as_results(results)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    if r.wip:
        fig, ax = plt.subplots(figsize=(8, 3.5))
        for kind, w in r.wip.items():
            s = w.get("series") or []
            if s:
                ax.step([p[0] for p in s], [p[1] for p in s], where="post", label=kind)
        ax.set_xlabel("time (s)")
        ax.set_ylabel("work in progress")
        ax.legend()
        fig.tight_layout()
        p = out / "wip.png"
        fig.savefig(p, dpi=120)
        plt.close(fig)
        written.append(str(p))
    bn = bottlenecks(r)
    if bn:
        fig, ax = plt.subplots(figsize=(8, 0.4 * len(bn) + 1.5))
        names = [b["component"] for b in bn][::-1]
        utils = [b["utilization"] for b in bn][::-1]
        ax.barh(names, utils)
        ax.set_xlim(0, 1)
        ax.set_xlabel("utilization")
        fig.tight_layout()
        p = out / "utilization.png"
        fig.savefig(p, dpi=120)
        plt.close(fig)
        written.append(str(p))
    return written
