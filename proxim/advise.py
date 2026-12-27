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
    """A setting's value, written one way wherever it appears: a whole number in full, others to four figures."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if float(v).is_integer() and abs(v) < 1e15:
        return f"{int(v):,}" if abs(v) >= 10000 else str(int(v))
    return f"{v:.4g}"


def advise(model: Model, space: dict | ParameterSpace, config: RunConfig | dict, benefit: str,
           better: str | None = None, cost: str = "cost.spend", per: Any = "30 d", count: str | None = None,
           method: str = "grid", trials: int = 25, replications: int = 3, seed: int = 0, base_seed: int = 0,
           tolerance: float = 0.02, check_ranges: bool = True, parallel: bool = True,
           workers: int | None = None, constraints: list[dict] | None = None,
           watch: list[str] | None = None) -> dict[str, Any]:
    """Sort the settings in `space` by what they cost and what they buy (see the module's text).

    benefit: the metric that says how well the system does (a latency, a throughput, a share).
    watch: other metrics to report beside the benefit at every setting and step (another kind of item's wait, a
        percentile). A name alone is only reported. {metric, better: lower|higher} (better may be left out: lower for
        a time, higher otherwise) makes it count: a change is then worth doing whatever the benefit is worth only if
        it makes none of them worse, and `efficient` lists every setting that no other beats on cost, the benefit and
        all of them at once, with what each gives up against now. A limit on one goes in `constraints`.
    better: "lower" or "higher"; a time is better lower, anything else better higher, unless said.
    cost: the metric to pay with, scaled to `per` (cost.spend: capacity and use, without what items' waiting costs).
    count: the metric that counts the items the benefit is about, for a price per item
           (items.<kind>.completed when the benefit is items.<kind>.<something>).
    tolerance: a setting costs "no more" when it is within this share of what the model costs now.
    constraints: [{metric, min, max}], what a setting must keep to be considered at all ("no slower than")"""
    from .analysis import metric_dimension
    if not model.costs:
        res = next(iter(model.resources), None)
        comp = next((n for n, c in model.components.items() if c.type_name in ("Server", "Pipeline", "Poller")), None)
        eg = (f"--override costs.resources.{res}.per_hour=25" if res else
              f"--override costs.components.{comp}.per_hour=25" if comp else "--override costs.components.NAME.per_hour=25")
        raise AdviseError("the model has no costs, and advise sorts settings by what they cost and what they buy. Say "
                          "what one part costs and it has something to weigh: a `costs:` section in the model "
                          "(costs: {resources: {NAME: {per_hour: 25}}, components: {NAME: {per_hour: 10, per_item: 0.8}}, "
                          f"items: {{KIND: {{value: 30}}}}}}), or on the command line, for example {eg}. To compare "
                          "settings on a metric alone, with no costs, use `proxim optimize` or `proxim experiment`")
    ps = ParameterSpace.from_dict(space)
    cfg = RunConfig.from_dict(config)
    if cfg.duration is None:
        raise AdviseError("advise needs a duration: costs are compared over the same length of time")
    measured = cfg.duration - (cfg.warmup or 0.0)
    if measured <= 0:
        raise AdviseError("the warmup is as long as the run: nothing is measured")
    try:
        period = float(to_base(per, "time"))
    except Exception:
        raise AdviseError(f"per: {per!r} is not a length of time (like 30 d, 1 week, 12 h; a month is 30 d, "
                          "a year 365 d)") from None
    if period <= 0:
        raise AdviseError(f"per: costs are quoted for a length of time, and {per!r} is none")
    if not 0 <= tolerance < 1:
        raise AdviseError(f"tolerance is a share of what the model costs now, from 0 up to 1 (0.02 is 2%), not {tolerance}")
    scale = period / measured
    dim = metric_dimension(benefit)
    if better is None:
        better = "lower" if dim == "time" else "higher"
    if better not in ("lower", "higher"):
        raise AdviseError(f"better is 'lower' or 'higher', not {better!r}")
    sign = -1.0 if better == "lower" else 1.0
    if constraints is not None:
        shape = "constraints is a list such as [{metric: items.x.latency.p90, max: 5 min}]: each entry has a metric and a min, a max or both"
        if not isinstance(constraints, (list, tuple)) or not all(isinstance(x, dict) for x in constraints):
            raise AdviseError(f"{shape}; got {constraints!r}")
        for x in constraints:
            extra = set(x) - {"metric", "min", "max"}
            if "metric" not in x or extra or (x.get("min") is None and x.get("max") is None):
                raise AdviseError(f"{shape}; {x!r} " + (f"has {sorted(extra)}, which is neither" if extra else
                                                         "has no metric" if "metric" not in x else "has neither"))
            try:
                lo, hi = (None if x.get(k) is None else float(to_base(x[k], None)) if isinstance(x[k], str) else float(x[k])
                          for k in ("min", "max"))
            except Exception:
                raise AdviseError(f"{shape}; the limits of {x!r} are not numbers or quantities") from None
            if lo is not None and hi is not None and lo > hi:
                raise AdviseError(f"constraint on {x['metric']}: min {x['min']} is above max {x['max']}, so nothing can keep to it")
    counted: dict[str, float] = {}                              # the watched metrics that count, each with its sign
    names = []
    for w in watch or []:
        if isinstance(w, dict):
            metric = str(w.get("metric"))
            way = w.get("better") or ("lower" if metric_dimension(metric) == "time" else "higher")
            if "metric" not in w or way not in ("lower", "higher") or set(w) - {"metric", "better"}:
                raise AdviseError(f"a watched metric that counts is {{metric: PATH, better: lower|higher}}, not {w!r}")
            counted[metric] = -1.0 if way == "lower" else 1.0
        else:
            metric = str(w)
        if metric != benefit and metric not in names:           # the benefit itself, or a name given twice, is shown once
            names.append(metric)
        elif metric in counted and metric == benefit:
            del counted[metric]
    watch = names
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

    unsteady: list[tuple[dict, list[str]]] = []                 # settings whose run was not in a steady state

    model_dict = model.to_dict()
    seeds = [base_seed + i for i in range(replications)]

    def run_all(many: list[dict]) -> list:
        """Every setting's runs in the worker pool together, and not one setting after another."""
        from .experiments import ReplicationSet, Scenario, _execute
        jobs = [(model_dict, ov, s, cfg.to_dict()) for ov in many for s in seeds]
        got = _execute(jobs, parallel, workers)
        n = len(seeds)
        return [ReplicationSet(Scenario("setting", ov), seeds, got[i * n:(i + 1) * n]) for i, ov in enumerate(many)]

    def measure(overrides: dict, extra: dict | None = None, reps=None) -> dict:
        if reps is None:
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
        if count and np.all(np.isnan(n)):
            from .errors import unknown_metric
            raise AdviseError("count " + unknown_metric(count, reps.flat[0]))
        for x in constraints or []:
            if np.all(np.isnan(reps.metric(str(x.get("metric"))))):
                from .errors import unknown_metric
                raise AdviseError("constraint " + unknown_metric(str(x.get("metric")), reps.flat[0]))
        seen, seen_reps = {}, {}
        for w in watch or []:
            if np.all(np.isnan(reps.metric(w))):
                from .errors import unknown_metric
                raise AdviseError("watch " + unknown_metric(w, reps.flat[0]))
            seen[w] = float(np.nanmean(reps.metric(w)))
            seen_reps[w] = reps.metric(w)
        ok, details = _check_constraints(constraints, {x["metric"]: float(np.nanmean(reps.metric(x["metric"])))
                                                       for x in (constraints or [])})
        if extra is None and reps.results:
            from .analysis import unstable_parts
            parts = unstable_parts(reps.results[0])
            if parts:
                unsteady.append((dict(overrides), parts))
        return {"allowed": ok, "limits": details, "watch": seen, "watch_reps": seen_reps, "cost_reps": c * scale, "benefit_reps": b, "net_reps": reps.metric("cost.net") * scale,
                "cost": float(np.nanmean(c)) * scale, "benefit": float(np.nanmean(b)),
                "count": float(np.nanmean(n)) * scale if count and not np.all(np.isnan(n)) else None,
                "net": float(np.nanmean(reps.metric("cost.net"))) * scale,
                "priced": is_priced}

    # the benefit is priced when the costs give some item a value or a price for its time
    is_priced = any(k in amounts for amounts in ((model.costs or {}).get("items") or {}).values()
                    for k in ("value", "holding_per_hour", "waiting_per_hour"))

    def survey(extra: dict | None = None) -> tuple[dict, list[dict]]:
        each = [ps.to_overrides(v) for v in values]
        ran = run_all([{**ov, **(extra or {})} for ov in [{}] + each])
        base = {"params": dict(now_params), "overrides": {}, "now": True, **measure({}, extra, ran[0])}
        pts = []
        for v, ov, reps in zip(values, each, ran[1:]):
            p = {"params": v, "overrides": ov, **measure(ov, extra, reps)}
            if p["allowed"]:
                pts.append(p)
            elif extra is None:
                refused.append(p)
        return base, pts

    def g(p: dict) -> float:                                    # goodness: more is better
        return sign * p["benefit"]

    def against(p: dict, base: dict) -> dict[str, int]:
        """Each counted metric of a setting against now: 1 better, -1 worse, 0 the same (within a thousandth)."""
        out = {}
        for k, way in counted.items():
            d = float(np.nanmean(way * (p["watch_reps"][k] - base["watch_reps"][k])))
            same = 1e-3 * abs(base["watch"][k])
            out[k] = 1 if d > same else -1 if d < -same else 0
        return out

    def pick(base: dict, pts: list[dict]) -> tuple[dict | None, dict]:
        """The no-regret setting (None when there is none) and the setting with the best net."""
        slack = tolerance * abs(base["cost"])
        same = 1e-3 * abs(base["benefit"])                      # a benefit this close to now's is the same
        free = None
        for p in pts:
            dearer = float(np.nanmean(p["cost_reps"] - base["cost_reps"]))
            if dearer > slack:
                continue
            gain = _ci(sign * (p["benefit_reps"] - base["benefit_reps"]))
            if gain["mean"] is None:
                continue
            better_ = gain["mean"] > same and not (gain["n"] > 1 and gain["ci_low"] <= 0)
            cheaper_ = dearer < -slack and dearer < 0 and gain["mean"] >= -same     # saves, and does no worse
            if not (better_ or cheaper_) or -1 in against(p, base).values():
                continue                                        # no gain, or it makes something that counts worse
            p["_gain"] = gain["mean"] if better_ else 0.0
            if free is None or (p["_gain"], -p["cost"]) > (free["_gain"], -free["cost"]):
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
        if watch:
            r["watch"] = p.get("watch") or {}
        if replications > 1:        # how sure the step's cost and gain are: 95% half-widths over the paired runs
            r["extra_cost_pm"] = _ci(p["cost_reps"] - prev["cost_reps"])["half_width"]
            r["gain_pm"] = _ci(sign * (p["benefit_reps"] - prev["benefit_reps"]))["half_width"]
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
        if watch:
            out["watch"] = p.get("watch") or {}
        if p.get("now"):
            out["now"] = True
        return out

    result: dict[str, Any] = {
        "benefit": benefit, "better": better, "dimension": dim, "cost": cost, "per": per, "count": count,
        "watch": list(watch or []), "currency": (model.costs or {}).get("currency"), "config": cfg.to_dict(), "replications": replications,
        "space": ps.to_dict(), "now": brief(base), "no_regret": brief(free), "dearer": up, "cheaper": down,
        "candidates": [brief(p) for p in pts], "tried": len(pts) + len(refused), "method": method,
        "of": len(ps.grid()) if method == "random" else None, "ranges_checked": bool(check_ranges)}
    cheapest = min((p for p in pts if p.get("_gain") is not None and p is not free
                    and p["cost"] < (free or base)["cost"] - slack), key=lambda p: p["cost"], default=None)
    if free is not None and cheapest is not None:
        result["no_regret"]["also"] = brief(cheapest)      # better than now too, and cheaper than the pick
    if counted:
        # every setting that no other beats on cost, the benefit and all that counts at once
        def score(p: dict) -> list[np.ndarray]:                 # more is better in each, replication by replication
            return [-p["cost_reps"], sign * p["benefit_reps"]] + [way * p["watch_reps"][k] for k, way in counted.items()]

        def beats(q: dict, p: dict) -> bool:
            """q is no worse than p in anything and better in something; better means beyond a thousandth and, with
            several replications, beyond what chance between the paired runs explains."""
            better_somewhere = False
            for x, y in zip(score(q), score(p)):
                d = _ci(x - y)
                if d["mean"] is None:
                    return False
                tol = 1e-3 * max(abs(float(np.nanmean(x))), abs(float(np.nanmean(y))))
                if d["mean"] < -tol and not (d["n"] > 1 and d["ci_high"] >= 0):
                    return False
                if d["mean"] > tol and not (d["n"] > 1 and d["ci_low"] <= 0):
                    better_somewhere = True
            return better_somewhere

        # now itself is usually in the grid (its own values, or a scale of 1): it is listed once
        everything = [base] + [p for p in pts if _changes(base["params"], p["params"])
                               and not all(np.array_equal(x, y) for x, y in zip(score(p), score(base)))]
        front = sorted((p for p in everything if not any(beats(q, p) for q in everything if q is not p)),
                       key=lambda p: p["cost"])
        result["counted"] = {k: ("lower" if way < 0 else "higher") for k, way in counted.items()}
        result["efficient"] = []
        for p in front:
            row = brief(p)
            if p is base:
                row["now"], row["changes"] = True, {}
            how = against(p, base)
            d = g(p) - g(base)
            how_benefit = 1 if d > 1e-3 * abs(base["benefit"]) else -1 if d < -1e-3 * abs(base["benefit"]) else 0
            row["worse"] = ([benefit] if how_benefit < 0 else []) + [k for k, v in how.items() if v < 0]
            row["better"] = ([benefit] if how_benefit > 0 else []) + [k for k, v in how.items() if v > 0]
            result["efficient"].append(row)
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
    if unsteady:
        result["unsteady"] = {"settings": len(unsteady), "of": len(values) + 1, "now": any(not ov for ov, _ in unsteady),
                              "parts": unsteady[0][1][:3]}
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

    def unit(v) -> str:                 # a small amount of money, to four figures
        return f"{abs(v):.4g}" + (f" {cur}" if cur else "")

    def pm(h, fmt) -> str:              # the 95% half-width over the paired replications, when there are any
        return f" (± {fmt(h)})" if h is not None and h > 0 else ""

    watched = r.get("watch") or []

    def w(metric: str, v) -> str:
        d = metric_dimension(metric)
        return _f(float(v), d if d in ("time", "data") else None) if v is not None else "-"

    def seen(p: dict) -> str:           # the watched metrics of one setting, for a sentence
        return "".join(f", {k} {w(k, (p.get('watch') or {}).get(k))}" for k in watched)

    def what(changes: dict) -> str:
        now = r["now"]["params"]
        return ", ".join(f"{k} {_fmt(now[k]) + ' -> ' if now.get(k) is not None else '= '}{_fmt(v)}"
                         for k, v in changes.items()) or "as now"

    def step(changes: dict, prev: dict) -> str:
        return ", ".join(f"{k} {_fmt(prev[k]) + ' -> ' if prev.get(k) is not None else '= '}{_fmt(v)}"
                         for k, v in changes.items())

    word = "lower" if r["better"] == "lower" else "higher"
    lines = [f"# Advice: {r['benefit']} ({word} is better) against {r['cost']} per {per}", "",
             f"Now: {r['cost']} {m(r['now']['cost'])} per {per}, {r['benefit']} {b(r['now']['benefit'])}{seen(r['now'])}. "
             + (f"{r['tried']} settings tried" + (f", drawn at random from a space of {r['of']} grid points: a setting "
                                                   "not drawn is not in what follows" if r.get("of") else "") + "."), ""]
    if r.get("priced") and not r["priced"]["best"].get("now"):
        pb = r["priced"]["best"]
        lines += [f"The model prices the benefit, so there is an answer in money: the best net is {what(pb['changes'])} "
                  f"({m(pb['net'])} net per {per}; now {m(r['now']['net'])}). The steps below it are for judging the "
                  f"benefit by itself; the priced answer is set out in full at the end.", ""]
    un = r.get("unsteady")
    if un:
        which = "every setting tried" if un["settings"] >= un["of"] else f"{un['settings']} of the {un['of']} settings tried"
        lines += [f"Not in a steady state in {which}" + (", the model as it is now included" if un["now"] else "")
                  + f" ({', '.join(un['parts'])}): work piles up there, so costs and benefits depend on the length of "
                    "the run, and a time measured on finished items leaves out those still waiting. Judge such "
                    "settings by what gets done (a completed count) as well.", ""]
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
        gained = abs(free["gain"]) > 1e-3 * abs(r["now"]["benefit"])
        costs = "costs the same" if abs(delta) < 0.005 else (f"saves {m(-delta)} per {per}" if delta < 0 else
                                                             f"costs {m(delta)} more per {per} (within the tolerance)")
        lines += [f"- {what(free['changes'])}: {costs}, and {r['benefit']} "
                  + (f"goes from {b(r['now']['benefit'])} to {b(free['benefit'])}" if gained else
                     f"stays at {b(free['benefit'])}") + seen(free) + "."]
        if free.get("also"):
            a = free["also"]
            lines += [f"- Or, cheaper still and also no worse than now: {what(a['changes'])} "
                      f"({m(-a['extra_cost'])} less per {per} than now, {r['benefit']} {b(a['benefit'])})."]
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
            per_item = "-" if x["per_item"] is None else unit(x["per_item"])
            rows.append([step(x["changes"], prev["params"]), m(x["cost"]), b(x["benefit"]),
                         ("+" if dearer else "") + m(abs(x["extra_cost"])) + pm(x.get("extra_cost_pm"), money),
                         b(abs(x["gain"])) + pm(x.get("gain_pm"), b) + (" better" if dearer else " worse"), per_item]
                        + [w(k, (x.get("watch") or {}).get(k)) for k in watched]
                        + ([unit(x["breakeven_per_item_hour"]) if x.get("breakeven_per_item_hour") is not None
                            else "-"] if timed else []))
            prev = x
        lines.extend([_table(["step (from the row above)", f"cost per {per}", r["benefit"],
                              "the step costs" if dearer else "the step saves", "and makes it",
                              "per item" if r.get("count") else "per item (no count)"] + watched
                             + ([("pays" if dearer else "loses") + " when an item's hour is worth more than"]
                                if timed else []), rows), ""])

    if r.get("efficient"):
        also = list(r["counted"])
        lines += ["## Every setting that no other beats on cost, the benefit and what else counts", "",
                  "Counted beside the benefit: " + ", ".join(f"{k} ({v} is better)" for k, v in r["counted"].items())
                  + ". A setting left out is beaten by one of these on everything at once.", ""]
        rows = []
        for x in r["efficient"]:
            rows.append(["as now" if x.get("now") else what(x["changes"]), m(x["cost"]), b(x["benefit"])]
                        + [w(k, x["watch"].get(k)) for k in also]
                        + ["-" if x.get("now") else ("worse: " + ", ".join(x["worse"]) if x["worse"] else "nothing worse")
                           + ("" if abs(x["extra_cost"]) < 0.005 else f"; costs {m(abs(x['extra_cost']))} "
                              + ("more" if x["extra_cost"] > 0 else "less"))
                           + ("; better: " + ", ".join(x["better"]) if x["better"] else "")])
        lines += [_table(["setting", f"cost per {per}", r["benefit"]] + also + ["against now"], rows), ""]
    if r.get("replications", 1) > 1 and (r["dearer"] or r["cheaper"]):
        lines += [f"± is the 95% interval over {r['replications']} paired replications: a step whose cost or gain is "
                  "smaller than its ± is not settled; run more replications.", ""]
    ladder("Costs more and does better: each step is the cheapest way to the next level", r["dearer"], True)
    ladder("Costs less and does worse: each step saves the most for what it gives up", r["cheaper"], False)
    if r["dearer"]:
        x = r["dearer"][0]
        q = (f"Is it worth {m(x['extra_cost'])} more per {per} for {step(x['changes'], start['params'])}, "
             f"which makes {r['benefit']} {b(abs(x['gain']))} better")
        if x["per_item"] is not None:
            q += f" for each of about {x['items']:.0f} items per {per} ({unit(x['per_item'])} per item)"
        lines += ["The trade to judge first: " + q + "?", ""]
    priced = r.get("priced")
    if priced:
        best = priced["best"]
        lines += ["## With the benefit priced as the model prices it", "",
                  f"- Best net (what completed items are worth, less everything spent and what waiting costs): "
                  f"{what(best['changes'])} ({m(best['net'])} net per {per}; now {m(r['now']['net'])} net)."]
        if priced["checked"]:
            if priced["holds"]:
                lines += ["- It is the best at both ends of every stated range (" + ", ".join(priced["checked"]) + ")."]
            for d in priced["depends_on"]:
                t = d["trade"]
                q = (f"- It depends on {d['amount']}: at {d['low']:.4g} the best is {what(d['at_low']['changes'])}, "
                     f"at {d['high']:.4g} it is {what(d['at_high']['changes'])}. The trade between them: "
                     f"{m(abs(t['extra_cost']))} more per {per} makes {r['benefit']} {b(abs(t['gain']))} better")
                if t["per_item"] is not None:
                    q += f" for each of about {t['items']:.0f} items per {per} ({unit(t['per_item'])} per item)"
                lines += [q + ". Is that worth it?"]
            if priced["depends_on"] and priced.get("common"):
                lines += [f"- Whichever way those go: {what(priced['common'])} is in every one of these answers."]
        elif not r.get("ranges_checked", True):
            lines += ["- Not checked at the ends of the ranges the costs state (it was asked not to)."]
        else:
            lines += ["- No amount in the cost ledger carries a range (low and high), so this was not checked "
                      "against other prices."]
        lines += [""]
    else:
        lines += ["Nothing in the model prices the benefit (an item's `value` or `holding_per_hour`)"
                  + (", so the steps above are for someone to judge" if r["dearer"] or r["cheaper"] else "")
                  + ". Give it a price with a range in the costs and advise will say whether the answer depends on it.", ""]
    return "\n".join(lines)
