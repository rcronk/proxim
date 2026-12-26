"""What to change, given what things cost and what they buy (EXP-9).

`advise` runs the model as it is and at each candidate setting on the same seeds, prices every run from the
model's `costs:`, and sorts what it finds into:

- a change that costs no more than now and does better (no price of the benefit is needed to take it);
- a ladder of dearer settings, each the cheapest way to the next level of benefit, with what each step costs
  per item (the trade someone has to judge);
- a ladder of cheaper settings and what each gives up;
- when the model prices the benefit itself (an item's value or holding cost), the setting with the best net,
  checked at both ends of every amount whose range the cost ledger states: it either holds across them or
  names the amount it depends on.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from . import costing
from .errors import ProximError
from .experiments import RunConfig, _ci, run_replications
from .model import Model
from .optimize import ParameterSpace, _check_constraints
from .units import to_base


class AdviseError(ProximError, ValueError):
    """advise cannot work from what it was given."""


def _changes(now: dict, then: dict) -> dict:
    return {k: v for k, v in then.items() if now.get(k) != v}


def _fmt(v: Any) -> str:
    return f"{v:.4g}" if isinstance(v, float) else str(v)


def advise(model: Model, space: dict | ParameterSpace, config: RunConfig | dict, benefit: str,
           better: str | None = None, cost: str = "cost.spend", per: Any = "30 d", count: str | None = None,
           method: str = "grid", trials: int = 25, replications: int = 3, seed: int = 0, base_seed: int = 0,
           tolerance: float = 0.02, check_ranges: bool = True, parallel: bool = True,
           workers: int | None = None, constraints: list[dict] | None = None) -> dict[str, Any]:
    """Sort the settings in `space` by what they cost and what they buy (see the module's text).

    benefit: the metric that says how well the system does (a latency, a throughput, a share).
    better: "lower" or "higher"; a time is better lower, anything else better higher, unless said.
    cost: the metric to pay with, scaled to `per` (cost.spend: capacity and use, without what items' waiting costs).
    count: the metric that counts the items the benefit is about, for a price per item
           (items.<kind>.completed when the benefit is items.<kind>.<something>).
    tolerance: a setting costs "no more" when it is within this share of what the model costs now.
    constraints: [{metric, min, max}], what a setting must keep to be considered at all ("no slower than")"""
    from .analysis import metric_dimension
    if not model.costs:
        raise AdviseError("the model has no costs: say what its parts cost (a `costs:` section, or set_costs), "
                          "advise sorts settings by what they cost and what they buy")
    ps = ParameterSpace.from_dict(space)
    cfg = RunConfig.from_dict(config)
    if cfg.duration is None:
        raise AdviseError("advise needs a duration: costs are compared over the same length of time")
    measured = cfg.duration - (cfg.warmup or 0.0)
    if measured <= 0:
        raise AdviseError("the warmup is as long as the run: nothing is measured")
    period = float(to_base(per, "time"))
    scale = period / measured
    dim = metric_dimension(benefit)
    if better is None:
        better = "lower" if dim == "time" else "higher"
    if better not in ("lower", "higher"):
        raise AdviseError(f"better is 'lower' or 'higher', not {better!r}")
    sign = -1.0 if better == "lower" else 1.0
    if count is None:
        parts = benefit.split(".")
        if parts[0] == "items" and len(parts) > 2:
            count = f"items.{parts[1]}.completed"
    if replications < 1:
        raise AdviseError("replications must be at least 1")

    if method == "grid":
        values = ps.grid()
    elif method == "random":
        rng = np.random.default_rng(seed)
        values = [ps.sample(rng) for _ in range(trials)]
    else:
        raise AdviseError(f"unknown method {method!r}; use grid or random")
    model.with_overrides(ps.to_overrides(values[0]))            # a bad path fails here, before anything runs
    have = {p["path"]: p.get("value") for p in model.parameters()}
    now_params = {}
    for p in ps.params:                                         # what the model has now, where it can be read
        v = have.get(p.path)
        if isinstance(v, str):
            try:
                v = float(to_base(v, None))
            except Exception:
                pass
        now_params[p.path] = v if isinstance(v, (int, float, str, bool)) else None

    def measure(overrides: dict, extra: dict | None = None) -> dict:
        reps = run_replications(model, replications, cfg, base_seed=base_seed, overrides={**overrides, **(extra or {})},
                                parallel=parallel, workers=workers)
        c = reps.metric(cost)
        b = reps.metric(benefit)
        if np.all(np.isnan(c)):
            from .errors import unknown_metric
            raise AdviseError("cost " + unknown_metric(cost, reps.flat[0]))
        if np.all(np.isnan(b)):
            from .errors import unknown_metric
            raise AdviseError("benefit " + unknown_metric(benefit, reps.flat[0]))
        n = reps.metric(count) if count else np.full(len(c), np.nan)
        for x in constraints or []:
            if np.all(np.isnan(reps.metric(str(x.get("metric"))))):
                from .errors import unknown_metric
                raise AdviseError("constraint " + unknown_metric(str(x.get("metric")), reps.flat[0]))
        ok, details = _check_constraints(constraints, {x["metric"]: float(np.nanmean(reps.metric(x["metric"])))
                                                       for x in (constraints or [])})
        return {"allowed": ok, "limits": details, "cost_reps": c * scale, "benefit_reps": b, "net_reps": reps.metric("cost.net") * scale,
                "cost": float(np.nanmean(c)) * scale, "benefit": float(np.nanmean(b)),
                "count": float(np.nanmean(n)) * scale if count and not np.all(np.isnan(n)) else None,
                "net": float(np.nanmean(reps.metric("cost.net"))) * scale,
                "priced": bool(np.nanmax(np.abs(reps.metric("cost.holding"))) > 0
                               or np.nanmax(np.abs(reps.metric("cost.revenue"))) > 0)}

    def survey(extra: dict | None = None) -> tuple[dict, list[dict]]:
        base = {"params": dict(now_params), "overrides": {}, "now": True, **measure({}, extra)}
        pts = []
        for v in values:
            ov = ps.to_overrides(v)
            p = {"params": v, "overrides": ov, **measure(ov, extra)}
            if p["allowed"]:
                pts.append(p)
            elif extra is None:
                refused.append(p)
        return base, pts

    def g(p: dict) -> float:                                    # goodness: more is better
        return sign * p["benefit"]

    def pick(base: dict, pts: list[dict]) -> tuple[dict | None, dict]:
        """The no-regret setting (None when there is none) and the setting with the best net."""
        slack = tolerance * abs(base["cost"])
        free = None
        for p in pts:
            if float(np.nanmean(p["cost_reps"] - base["cost_reps"])) > slack:
                continue
            gain = _ci(sign * (p["benefit_reps"] - base["benefit_reps"]))
            if gain["mean"] is None or gain["mean"] <= 0 or (gain["n"] > 1 and gain["ci_low"] <= 0):
                continue
            if free is None or (g(p), -p["cost"]) > (g(free), -free["cost"]):
                free = p
        best = max([base] + pts, key=lambda p: p["net"])
        return free, best

    refused: list[dict] = []
    base, pts = survey()
    free, best = pick(base, pts)
    start = free or base
    slack = tolerance * abs(base["cost"])

    def rung(p: dict, prev: dict) -> dict:
        extra, gain = p["cost"] - prev["cost"], sign * (p["benefit"] - prev["benefit"])
        n = p.get("count") or prev.get("count")
        r = {"params": p["params"], "overrides": p["overrides"], "changes": _changes(prev["params"], p["params"]),
             "cost": p["cost"], "benefit": p["benefit"], "extra_cost": extra, "gain": gain,
             "extra_from_now": p["cost"] - base["cost"], "gain_from_now": sign * (p["benefit"] - base["benefit"]),
             "items": n, "per_item": (extra / n) if n else None,
             "per_unit": (extra / gain) if gain else None,
             "per_item_per_unit": (extra / n / gain) if n and gain else None}
        if dim == "time" and r["per_item_per_unit"] is not None:
            # the step pays for itself when an hour of one item's waiting is worth this much (exact for a mean)
            r["breakeven_per_item_hour"] = r["per_item_per_unit"] * 3600.0
        return r

    up, cur = [], start
    while True:                                                 # the cheapest way to each next level of benefit
        pool = [p for p in pts if g(p) > g(cur) and p["cost"] > cur["cost"] + (slack if cur is start else 0)]
        if not pool:
            break
        nxt = min(pool, key=lambda p: ((p["cost"] - cur["cost"]) / (g(p) - g(cur)), -g(p)))
        up.append(rung(nxt, cur))
        cur = nxt
    down, cur = [], start
    while True:                                                 # the most saved for each level of benefit given up
        pool = [p for p in pts if g(p) < g(cur) and p["cost"] < cur["cost"] - (slack if cur is start else 0)]
        if not pool:
            break
        nxt = max(pool, key=lambda p: ((cur["cost"] - p["cost"]) / (g(cur) - g(p)), g(p)))
        down.append(rung(nxt, cur))
        cur = nxt

    def brief(p: dict | None) -> dict | None:
        if p is None:
            return None
        out = {k: p[k] for k in ("params", "overrides", "cost", "benefit", "net", "count")}
        out["changes"] = _changes(base["params"], p["params"]) if not p.get("now") else {}
        out["extra_cost"] = p["cost"] - base["cost"]
        out["gain"] = sign * (p["benefit"] - base["benefit"])
        if p.get("now"):
            out["now"] = True
        return out

    result: dict[str, Any] = {
        "benefit": benefit, "better": better, "dimension": dim, "cost": cost, "per": per, "count": count,
        "currency": (model.costs or {}).get("currency"), "config": cfg.to_dict(), "replications": replications,
        "space": ps.to_dict(), "now": brief(base), "no_regret": brief(free), "dearer": up, "cheaper": down,
        "candidates": [brief(p) for p in pts]}
    if constraints:
        result["constraints"] = {"now": base["limits"], "now_allowed": base["allowed"],
                                 "refused": [{"params": p["params"], "limits": [x for x in p["limits"] if not x["satisfied"]]}
                                             for p in refused]}

    spans = costing.ranges(model.costs)
    if base["priced"]:
        priced: dict[str, Any] = {"best": brief(best), "holds": True, "depends_on": [], "checked": []}
        if check_ranges:
            for path, (low, high) in spans.items():
                ends = {}
                for label, v in (("low", low), ("high", high)):
                    b2, p2 = survey({path: v})
                    ends[label] = pick(b2, p2)[1]
                priced["checked"].append(path)
                if any(e["params"] != best["params"] for e in ends.values()):
                    priced["holds"] = False
                    lo, hi = ends["low"], ends["high"]
                    # the trade between the two answers, in the prices that are not in question
                    a, b = sorted((next(p for p in [base] + pts if p["params"] == e["params"]) for e in (lo, hi)),
                                  key=lambda p: p["cost"])
                    priced["depends_on"].append({"amount": path, "low": low, "high": high,
                                                 "at_low": brief(lo), "at_high": brief(hi), "trade": rung(b, a)})
        answers = [priced["best"]] + [d[k] for d in priced["depends_on"] for k in ("at_low", "at_high")]
        # what every answer has in common is worth doing whichever end the prices turn out to be at
        priced["common"] = {k: v for k, v in answers[0]["changes"].items()
                            if all(a["changes"].get(k) == v for a in answers[1:])}
        result["priced"] = priced
    elif spans and check_ranges and free is not None:
        # nothing prices the benefit: the no-regret change is checked at both ends of every stated range
        flips = []
        for path, (low, high) in spans.items():
            for label, v in (("low", low), ("high", high)):
                b2, p2 = survey({path: v})
                f2 = pick(b2, p2)[0]
                if f2 is None or f2["params"] != free["params"]:
                    flips.append({"amount": path, "at": v, "end": label, "no_regret": brief(f2)})
        result["no_regret"]["holds"] = not flips
        result["no_regret"]["checked"] = list(spans)
        if flips:
            result["no_regret"]["depends_on"] = flips
    priced = result.get("priced")
    if priced and priced["holds"] and not priced["best"].get("now"):
        result["recommended"] = {**priced["best"], "why": "the best net at the model's prices"
                                 + (", at both ends of every stated range" if priced["checked"] else "")}
    elif priced and priced["common"]:
        keep = priced["common"]
        result["recommended"] = {"changes": keep, "params": {**base["params"], **keep},
                                 "overrides": ps.to_overrides({**priced["best"]["params"], **keep}) and
                                 {k: v for k, v in ps.to_overrides(priced["best"]["params"]).items() if k in keep},
                                 "why": "in the best setting at either end of every stated range"}
    elif free is not None and result["no_regret"].get("holds", True):
        result["recommended"] = {**result["no_regret"], "why": "does better and costs no more"}
    else:
        result["recommended"] = None
    result["text"] = report(result)
    return result


def report(r: dict) -> str:
    """The advice as text: what to do whatever the benefit is worth, and the trades someone has to judge."""
    from .analysis import _f, _table, metric_dimension, money
    cur, dim, per = r.get("currency"), r.get("dimension"), r["per"]
    dim = dim if dim in ("time", "data") else None

    def b(v):
        return _f(float(v), dim) if v is not None else "-"

    def m(v):
        return money(v, cur)

    def what(changes: dict) -> str:
        now = r["now"]["params"]
        return ", ".join(f"{k} {_fmt(now[k]) + ' -> ' if now.get(k) is not None else '= '}{_fmt(v)}"
                         for k, v in changes.items()) or "as now"

    def step(changes: dict, prev: dict) -> str:
        return ", ".join(f"{k} {_fmt(prev[k]) + ' -> ' if prev.get(k) is not None else '= '}{_fmt(v)}"
                         for k, v in changes.items())

    word = "lower" if r["better"] == "lower" else "higher"
    lines = [f"# Advice: {r['benefit']} ({word} is better) against {r['cost']} per {per}", "",
             f"Now: {m(r['now']['cost'])} per {per}, {r['benefit']} {b(r['now']['benefit'])}.", ""]
    lim = r.get("constraints")
    if lim:
        def bound(x):
            d = metric_dimension(str(x["metric"]))
            d = d if d in ("time", "data") else None
            return (f"{x['metric']} " + " and ".join(
                ([f"at least {_f(float(x['min']), d)}"] if x.get("min") is not None else [])
                + ([f"at most {_f(float(x['max']), d)}"] if x.get("max") is not None else []))
                + f" (now {_f(float(x['value']), d)})")
        lines += ["Kept to: " + "; ".join(bound(x) for x in lim["now"]) + f". {len(lim['refused'])} of "
                  f"{len(lim['refused']) + len(r['candidates'])} settings do not keep to it and are left out."
                  + ("" if lim["now_allowed"] else " The model as it is now does not keep to it either."), ""]
    free = r.get("no_regret")
    lines += ["## Worth doing whatever the benefit is worth", ""]
    if free:
        delta = free["extra_cost"]
        costs = "costs the same" if abs(delta) < 0.005 else (f"saves {m(-delta)} per {per}" if delta < 0 else
                                                             f"costs {m(delta)} more per {per} (within the tolerance)")
        lines += [f"- {what(free['changes'])}: {costs}, and {r['benefit']} goes from {b(r['now']['benefit'])} "
                  f"to {b(free['benefit'])}."]
        if free.get("checked"):
            lines += [("  It holds at both ends of every stated range (" + ", ".join(free["checked"]) + ").")
                      if free.get("holds") else
                      "  It does not hold everywhere: " + "; ".join(
                          f"with {f['amount']} at {f['at']:.4g} it is "
                          + (what(f["no_regret"]["changes"]) if f["no_regret"] else "nothing") for f in free["depends_on"]) + "."]
    else:
        lines += ["- Nothing: no setting tried does better without costing more."]
    lines += [""]
    start = free or r["now"]
    timed = r.get("dimension") == "time" and bool(r.get("count"))

    def ladder(title: str, rungs: list[dict], dearer: bool) -> None:
        if not rungs:
            return
        lines.extend([f"## {title}", ""])
        rows, prev = [], start
        for x in rungs:
            per_item = "-" if x["per_item"] is None else f"{abs(x['per_item']):.4g}"
            rows.append([step(x["changes"], prev["params"]), m(x["cost"]), b(x["benefit"]),
                         ("+" if dearer else "-") + m(abs(x["extra_cost"])),
                         b(abs(x["gain"])) + (" better" if dearer else " worse"), per_item]
                        + ([f"{abs(x['breakeven_per_item_hour']):.4g}" if x.get("breakeven_per_item_hour") is not None
                            else "-"] if timed else []))
            prev = x
        lines.extend([_table(["step (from the row above)", f"cost per {per}", r["benefit"],
                              "the step costs" if dearer else "the step saves", "and makes it",
                              "per item" if r.get("count") else "per item (no count)"]
                             + ([("pays" if dearer else "loses") + " when an item's hour is worth more than"]
                                if timed else []), rows), ""])

    ladder("Costs more and does better: each step is the cheapest way to the next level", r["dearer"], True)
    ladder("Costs less and does worse: each step saves the most for what it gives up", r["cheaper"], False)
    if r["dearer"]:
        x = r["dearer"][0]
        q = (f"Is it worth {m(x['extra_cost'])} more per {per} for {step(x['changes'], start['params'])}, "
             f"which makes {r['benefit']} {b(abs(x['gain']))} better")
        if x["per_item"] is not None:
            q += f" for each of about {x['items']:.0f} items ({abs(x['per_item']):.4g} per item)"
        lines += ["The trade to judge first: " + q + "?", ""]
    priced = r.get("priced")
    if priced:
        best = priced["best"]
        lines += ["## With the benefit priced as the model prices it", "",
                  f"- Best net: {what(best['changes'])} ({m(best['net'])} net per {per}; "
                  f"now {m(r['now']['net'])})."]
        if priced["checked"]:
            if priced["holds"]:
                lines += ["- It is the best at both ends of every stated range (" + ", ".join(priced["checked"]) + ")."]
            for d in priced["depends_on"]:
                t = d["trade"]
                q = (f"- It depends on {d['amount']}: at {d['low']:.4g} the best is {what(d['at_low']['changes'])}, "
                     f"at {d['high']:.4g} it is {what(d['at_high']['changes'])}. The trade between them: "
                     f"{m(abs(t['extra_cost']))} more per {per} makes {r['benefit']} {b(abs(t['gain']))} better")
                if t["per_item"] is not None:
                    q += f" for each of about {t['items']:.0f} items ({abs(t['per_item']):.4g} per item)"
                lines += [q + ". Is that worth it?"]
            if priced["depends_on"] and priced.get("common"):
                lines += [f"- Whichever way those go: {what(priced['common'])} is in every one of these answers."]
        else:
            lines += ["- No amount in the cost ledger carries a range (low and high), so this was not checked "
                      "against other prices."]
        lines += [""]
    else:
        lines += ["Nothing in the model prices the benefit (an item's `value` or `holding_per_hour`), so the steps "
                  "above are for someone to judge. Give the price a range in the costs and advise will say whether "
                  "the answer depends on it.", ""]
    return "\n".join(lines)
