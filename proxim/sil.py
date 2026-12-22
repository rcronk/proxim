"""Software-in-the-loop: a real implementation standing in for a modelled component (SIL).

The developer's real code (Python, an executable or an HTTP service) replaces one component while
the rest of the system stays simulated. `swap_comparison` runs the model with the stub and with the
real code on the same seeds and reports where they differ, both at the system level (throughput,
latency) and at the component itself (service time), so the stub can be judged and refitted.
"""
from __future__ import annotations

from typing import Any

from .experiments import ExperimentResults, RunConfig, Scenario, run_experiment
from .model import Model

MODEL_SCENARIO = "model"
REAL_SCENARIO = "real"


def swap_comparison(model: Model, component: str, replacement: dict, config: RunConfig | dict, replications: int = 3,
                    base_seed: int = 0, metrics: list[str] | None = None, parallel: bool = True) -> dict[str, Any]:
    """Run `model` as is and with `component` swapped for `replacement`, on the same seeds.

    Returns the experiment (two scenarios, `model` and `real`), paired comparisons for the
    chosen metrics, and `component`: the component's own statistics under both scenarios with
    the relative error of the stub against the real code.
    """
    if component not in model.components and not any(component.startswith(c + ".") for c in model.components):
        raise KeyError(f"unknown component {component!r}; known: {list(model.components)}")
    scenarios = [Scenario(MODEL_SCENARIO, {}), Scenario(REAL_SCENARIO, {component: replacement})]
    exp = run_experiment(model, scenarios, replications, config, base_seed=base_seed, parallel=parallel)
    return summarize_swap(exp, component, metrics)


def summarize_swap(exp: ExperimentResults, component: str, metrics: list[str] | None = None) -> dict[str, Any]:
    base = exp.scenarios[MODEL_SCENARIO]
    real = exp.scenarios[REAL_SCENARIO]
    mets = metrics or _default_metrics(exp)
    prefix = f"components.{component}."
    shared = [k for k in base.metrics() if k.startswith(prefix) and k in set(real.metrics())
              and k.split(".")[-1] in ("mean", "p50", "p90", "p95", "p99", "count", "utilization")]
    comp_rows = []
    for k in shared:
        b = base.ci(k)
        r = real.ci(k)
        if b.get("mean") is None or r.get("mean") is None:
            continue
        if not b["mean"] and not r["mean"]:        # nothing happened on either side: not worth a row
            continue
        err = (b["mean"] - r["mean"]) / r["mean"] if r["mean"] else None
        comp_rows.append({"metric": k[len(prefix):], "model": b["mean"], "real": r["mean"], "model_error": err})
    def _totals(rs):
        out: dict[str, Any] = {"replications": rs.n}
        for res in rs.results:
            c = (res.get("components") or {}).get(component) or {}
            for k in ("calls", "failed", "dropped", "errors"):
                if k in c:
                    out[k] = out.get(k, 0) + c[k]
            if "implementation" in c:
                out["implementation"] = c["implementation"]
            for k in ("mean", "max"):
                v = (c.get("wall") or {}).get(k)
                if v is not None:
                    out.setdefault("wall_" + k, []).append(v)
        for k in ("wall_mean", "wall_max"):
            if k in out:
                out[k] = float(max(out[k]) if k == "wall_max" else sum(out[k]) / len(out[k]))
        return out
    return {"component": component, "model_name": exp.model_name, "base": MODEL_SCENARIO, "scenarios": list(exp.scenarios),
            "table": {m: exp.table(m) for m in mets}, "comparisons": {m: c for m, c in ((m, exp.comparisons(m)) for m in mets) if c},
            "component_stats": comp_rows, "real": _totals(real), "stub": _totals(base),
            "notes": ["model_error is (model - real) / real for the component's own statistics; count rows reflect "
                      "routing differences (failures, retries), not timing",
                      "real.calls/failed/dropped/errors are totals over all replications"],
            "experiment": exp}


def _default_metrics(exp: ExperimentResults) -> list[str]:
    keys = next(iter(exp.scenarios.values())).metrics()
    return [k for k in keys if k == "throughput" or (k.startswith("items.") and k.endswith(("latency.mean", "latency.p95")))][:10]


def swap_report(summary: dict[str, Any], title: str | None = None) -> str:
    """Markdown report for `swap_comparison`."""
    from .analysis import _f, metric_dimension
    lines = [f"# {title or 'Real code in the loop: ' + summary['component']}", ""]
    real, stub = summary["real"], summary.get("stub", {})
    n = real.get("replications", 1)
    if real.get("implementation"):
        per = lambda k: f"{real.get(k, 0)} ({real.get(k, 0) / n:.1f} per run)" if n > 1 else str(real.get(k, 0))
        lines.append(f"Real implementation: `{real['implementation']}` over {n} replication(s). "
                     f"Calls {per('calls')}, failed {per('failed')}, dropped {per('dropped')}, errors {per('errors')}; "
                     f"the stub failed {stub.get('failed', 0)} and dropped {stub.get('dropped', 0)} on the same seeds.")
        if real.get("wall_mean") is not None:
            lines.append(f"Each real call took {_f(real['wall_mean'], 'time')} of wall time on average "
                         f"(max {_f(real['wall_max'], 'time')}).")
        lines.append("")
    lines += ["## The component itself (model stub vs real code)", "",
              "model error = (model - real) / real. Count rows show routing differences (failures, retries), not timing.", "",
              "| metric | model | real | model error |", "|---|---|---|---|"]
    for row in summary["component_stats"]:
        dim = metric_dimension(f"components.{summary['component']}.{row['metric']}")
        err = f"{row['model_error']:+.1%}" if row["model_error"] is not None else "n/a"
        lines.append(f"| {row['metric']} | {_f(row['model'], dim)} | {_f(row['real'], dim)} | {err} |")
    if not summary["component_stats"]:
        lines.append("| (no comparable statistics) | | | |")
    lines += ["", "## The system (real minus model, paired on the same seeds)", "",
              "| metric | model | real | difference | CI low | CI high | p | significant |", "|---|---|---|---|---|---|---|---|"]
    changed = []
    for m, comps in summary["comparisons"].items():
        c = comps.get(REAL_SCENARIO)
        if not c:
            continue
        dim = metric_dimension(m)
        rows = {r["scenario"]: r for r in summary["table"][m]}
        lines.append(f"| {m} | {_f(rows[MODEL_SCENARIO]['mean'], dim)} | {_f(rows[REAL_SCENARIO]['mean'], dim)} | "
                     f"{_f(c['mean_diff'], dim)} | {_f(c['ci_low'], dim)} | {_f(c['ci_high'], dim)} | {c['p_value']:.3f} | "
                     f"{'yes' if c['significant'] else 'no'} |")
        if c["significant"]:
            changed.append(m)
    lines.append("")
    if changed:
        lines.append(f"Verdict: the real code changes the system on {', '.join(changed)} (paired CI excludes zero).")
    elif n < 3:
        lines.append("Verdict: no system-level difference is resolved, but with fewer than 3 replications none could be; "
                     "rerun with --replications 5 or more.")
    else:
        lines.append("Verdict: no significant system-level difference between the stub and the real code at these "
                     f"{n} replications; a difference smaller than the CI widths above could still exist.")
    return "\n".join(lines)
