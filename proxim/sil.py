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
    real_stats = {}
    for res in real.results:
        c = (res.get("components") or {}).get(component) or {}
        for k in ("calls", "failed", "dropped", "errors"):
            if k in c:
                real_stats[k] = real_stats.get(k, 0) + c[k]
        if "implementation" in c:
            real_stats["implementation"] = c["implementation"]
    return {"component": component, "model_name": exp.model_name, "base": MODEL_SCENARIO, "scenarios": list(exp.scenarios),
            "table": {m: exp.table(m) for m in mets}, "comparisons": {m: c for m, c in ((m, exp.comparisons(m)) for m in mets) if c},
            "component_stats": comp_rows, "real": real_stats, "experiment": exp}


def _default_metrics(exp: ExperimentResults) -> list[str]:
    keys = next(iter(exp.scenarios.values())).metrics()
    return [k for k in keys if k == "throughput" or (k.startswith("items.") and k.endswith(("latency.mean", "latency.p95")))][:10]


def swap_report(summary: dict[str, Any], title: str | None = None) -> str:
    """Markdown report for `swap_comparison`."""
    from .analysis import _f, metric_dimension
    lines = [f"# {title or 'Real code in the loop: ' + summary['component']}", ""]
    if summary["real"].get("implementation"):
        lines.append(f"Real implementation: `{summary['real']['implementation']}`. "
                     f"Calls {summary['real'].get('calls', 0)}, failed {summary['real'].get('failed', 0)}, "
                     f"dropped {summary['real'].get('dropped', 0)}, errors {summary['real'].get('errors', 0)}.")
        lines.append("")
    lines += ["## The component itself (model stub vs real code)", "",
              "| metric | model | real | model error |", "|---|---|---|---|"]
    for row in summary["component_stats"]:
        dim = metric_dimension(f"components.{summary['component']}.{row['metric']}")
        err = f"{row['model_error']:+.1%}" if row["model_error"] is not None else "n/a"
        lines.append(f"| {row['metric']} | {_f(row['model'], dim)} | {_f(row['real'], dim)} | {err} |")
    if not summary["component_stats"]:
        lines.append("| (no comparable statistics) | | | |")
    lines += ["", "## The system (real minus model, paired on the same seeds)", "",
              "| metric | model | real | difference | CI low | CI high | p |", "|---|---|---|---|---|---|---|"]
    for m, comps in summary["comparisons"].items():
        c = comps.get(REAL_SCENARIO)
        if not c:
            continue
        dim = metric_dimension(m)
        rows = {r["scenario"]: r for r in summary["table"][m]}
        lines.append(f"| {m} | {_f(rows[MODEL_SCENARIO]['mean'], dim)} | {_f(rows[REAL_SCENARIO]['mean'], dim)} | "
                     f"{_f(c['mean_diff'], dim)} | {_f(c['ci_low'], dim)} | {_f(c['ci_high'], dim)} | {c['p_value']:.3f} |")
    return "\n".join(lines)
