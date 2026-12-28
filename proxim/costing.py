"""What a run costs (ANA-7): a model's `costs:` section turned into money from the run's statistics.

    costs:
      currency: USD                                  # a label for the report, optional
      components:
        machines: {per_hour: 60, per_busy_hour: 12, per_item: 1.5}
      resources:
        runners: {per_hour: 0.48}
      items:
        order: {value: 55, holding_per_hour: 1.5}

A component's or resource's `per_hour` is paid for each of its servers for each hour it is provided
(on shift, when the Server keeps shifts; every hour otherwise), `per_busy_hour` for each server-hour
spent serving, `per_item` for each item served. A Poller's `per_tick` is paid for every look it takes. A component's `per_left` is paid for each item that left
it unserved (gave up waiting, turned away from the queue, or was sent away at closing). A component's or resource's
`per_waiting_hour` is paid for each item for each hour it waits there, and nowhere else. An item kind's `value` is earned when one completes
and `holding_per_hour` is paid for each item for each hour it is in the system, waiting or in service.
Nothing is simulated differently: the same run is priced afterwards.
"""
from __future__ import annotations

import copy
import difflib
from typing import Any

from .errors import ModelError

HOUR = 3600.0
PLACE_KEYS = ("per_hour", "per_busy_hour", "per_item", "per_waiting_hour")
ITEM_KEYS = ("value", "holding_per_hour", "waiting_per_hour")
PER_MINUTE = {"per_minute": "per_hour", "per_busy_minute": "per_busy_hour", "holding_per_minute": "holding_per_hour",
              "waiting_per_minute": "waiting_per_hour", "per_waiting_minute": "per_waiting_hour"}        # a price by the minute, kept by the hour
NO_SERVERS = ("Source", "Sink")
COMPONENT_KEYS = PLACE_KEYS + ("per_left", "per_tick", "per_billed_unit")
ALLOWANCE_KEYS = ("included", "over_per_unit", "per_period")
LEVEL_KEYS = ("per_unit_hour", "per_order", "per_unit_ordered", "per_unit_lost", "per_collection", "per_unit_collected")
SECTIONS = {"components": COMPONENT_KEYS, "resources": PLACE_KEYS, "items": ITEM_KEYS, "allowances": ALLOWANCE_KEYS,
            "levels": LEVEL_KEYS}
SOURCES = ("measured", "list", "assumed")          # where an amount comes from: records, a price list, a guess
LEDGER_KEYS = ("source", "low", "high", "note")
CURVE_KEYS = ("full", "until", "zero_at")
_NEAR = {"hourly": "per_hour", "cost_per_hour": "per_hour", "rate": "per_hour", "cost_per_item": "per_item",
         "per_use": "per_item", "busy": "per_busy_hour", "per_hour_busy": "per_busy_hour", "revenue": "value",
         "price": "value", "holding": "holding_per_hour", "wait_per_hour": "waiting_per_hour",
         "delay_per_hour": "holding_per_hour", "component": "components",
         "resource": "resources", "item": "items", "kinds": "items"}


def _hint(key: str, known) -> str:
    near = _NEAR.get(str(key).lower()) or next(iter(difflib.get_close_matches(str(key), list(known), n=1)), None)
    return f"; did you mean {near!r}?" if near in known else ""


def _number(v: Any, where: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ModelError(f"{where}: {v!r} is not a number (amounts are plain numbers; "
                         "name the currency once under costs.currency)")
    return float(v)


def _provenance(d: dict, where: str, scale: float = 1.0) -> dict:
    """Where an amount comes from and how far off it may be: {source, low, high, note}."""
    out: dict[str, Any] = {}
    src = d.get("source")
    if src is not None:
        if src not in SOURCES:
            raise ModelError(f"{where}.source: {src!r} is not one of {', '.join(SOURCES)} (measured: from the "
                             "system's own records; list: a published price; assumed: a guess, give it low and high)")
        out["source"] = src
    for k in ("low", "high"):
        if d.get(k) is not None:
            out[k] = _number(d[k], f"{where}.{k}") * scale
    if ("low" in out) != ("high" in out):
        raise ModelError(f"{where}: a range has both ends: give low and high")
    if "low" in out and "high" in out and out["high"] < out["low"]:
        raise ModelError(f"{where}: high ({out['high']:g}) is below low ({out['low']:g})")
    if d.get("note") is not None:
        out["note"] = str(d["note"])
    return out


def _curve(v: dict, where: str) -> dict:
    """What an item is worth by how long it took: `full` when done within `until`, falling in a straight line
    to nothing at `zero_at` (nothing at once after `until` when there is no `zero_at`)."""
    from .units import UnitError, to_base
    if "until" not in v:
        raise ModelError(f"{where}: a value that depends on lateness is {{full: 5, until: 5 min, zero_at: 1 h}}: "
                         "worth `full` when done within `until`, nothing from `zero_at` on")
    out: dict[str, Any] = {"full": _number(v["full"], f"{where}.full")}
    for k in ("until", "zero_at"):
        if v.get(k) is None:
            continue
        try:
            out[k] = float(to_base(v[k], "time"))
        except (UnitError, TypeError, ValueError):
            raise ModelError(f"{where}.{k}: {v[k]!r} is not a time (like 5 min)") from None
    if out.get("zero_at") is not None and out["zero_at"] < out["until"]:
        raise ModelError(f"{where}: zero_at is before until")
    return out


def worth(value: Any, latency) -> float:
    """What the items with these latencies earned under a value (a number, or a curve by lateness)."""
    import numpy as np
    lat = np.asarray(latency, dtype=float)
    if not isinstance(value, dict):
        return float(value) * lat.size
    full, until, zero = value["full"], value["until"], value.get("zero_at")
    if zero is None or zero <= until:
        return float(full * np.count_nonzero(lat <= until))
    return float(full * np.clip((zero - lat) / (zero - until), 0.0, 1.0).sum())


def read(costs: Any) -> dict | None:
    """Check the shape of a `costs:` section and return a clean copy (None when there is nothing in it)."""
    if costs is None:
        return None
    if not isinstance(costs, dict):
        raise ModelError("costs must be a mapping with components, resources, items and currency")
    out: dict[str, Any] = {}
    ledger: dict[str, dict] = {}
    for key, value in costs.items():
        if key == "currency":
            if value is not None:
                out["currency"] = str(value)
            continue
        if key == "ledger":
            if value is not None and not isinstance(value, dict):
                raise ModelError("costs.ledger maps an amount's path to where it comes from, like "
                                 "{components.machines.per_hour: {source: measured}}")
            for path, d in (value or {}).items():
                if not isinstance(d, dict) or set(d) - set(LEDGER_KEYS):
                    raise ModelError(f"costs.ledger.{path} is {{source, low, high, note}}, not {d!r}")
                ledger[str(path)] = _provenance(d, f"costs.ledger.{path}")
            continue
        if key not in SECTIONS:
            raise ModelError(f"costs: unknown section {key!r}{_hint(key, [*SECTIONS, 'currency'])} "
                             "(costs has components, resources, items, allowances, levels and currency)")
        if value is None:
            continue
        if not isinstance(value, dict):
            raise ModelError(f"costs.{key} must map a name to its amounts, like {{name: {{{SECTIONS[key][0]}: 10}}}}")
        section = {}
        for name, amounts in value.items():
            if not isinstance(amounts, dict):
                raise ModelError(f"costs.{key}.{name} must be a mapping like {{{SECTIONS[key][0]}: 10}}, "
                                 f"not {amounts!r}")
            entry = {}
            for k, v in amounts.items():
                scale = 1.0
                if k in PER_MINUTE and PER_MINUTE[k] in SECTIONS[key]:
                    k, scale = PER_MINUTE[k], 60.0
                where = f"costs.{key}.{name}.{k}"
                if k in entry:
                    raise ModelError(f"{where} is given twice (once by the hour and once by the minute): keep one")
                if isinstance(v, dict) and k in SECTIONS[key]:
                    # an amount with where it comes from: {amount: 0.2, source: measured, low: 0.1, high: 0.3}
                    prov = _provenance(v, where, scale)
                    if k == "value" and "full" in v:
                        extra = set(v) - set(CURVE_KEYS) - set(LEDGER_KEYS)
                        if extra:
                            raise ModelError(f"{where}: unknown key {sorted(extra)[0]!r} (a value by lateness has "
                                             f"{', '.join(CURVE_KEYS)}; and {', '.join(LEDGER_KEYS)})")
                        if prov:
                            ledger[f"{key}.{name}.{k}"] = prov
                        entry[k] = _curve(v, where)
                        continue
                    extra = set(v) - {"amount"} - set(LEDGER_KEYS)
                    if extra or "amount" not in v:
                        raise ModelError(f"{where}: an amount with its source is {{amount: 10, source: measured}} "
                                         f"(source is one of {', '.join(SOURCES)}; low and high bound a guess), not {v!r}")
                    if prov:
                        ledger[f"{key}.{name}.{k}"] = prov
                    v = v["amount"]
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    v = v * scale
                if k not in SECTIONS[key]:
                    by_minute = [m for m, h in PER_MINUTE.items() if h in SECTIONS[key]]
                    raise ModelError(f"costs.{key}.{name}: unknown amount {k!r}{_hint(k, SECTIONS[key])} "
                                     f"(known: {', '.join(SECTIONS[key])}"
                                     + (f"; by the minute: {', '.join(by_minute)})" if by_minute else ")")
                                     + (" An amount included in each period, with a price for going over, is an "
                                        "allowance on a level: costs.allowances.<level>: {included, over_per_unit, "
                                        "per_period}" if k in ALLOWANCE_KEYS and key != "allowances" else ""))
                if v is None:
                    continue
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ModelError(f"costs.{key}.{name}.{k}: {v!r} is not a number (amounts are plain numbers; "
                                     "name the currency once under costs.currency)")
                if v < 0 and k != "value":
                    raise ModelError(f"costs.{key}.{name}.{k}: a cost cannot be negative ({v})")
                entry[k] = float(v)
            if entry:
                section[str(name)] = entry
        if section:
            out[key] = section
    if not any(k in out for k in SECTIONS):
        return None
    for path, prov in ledger.items():
        parts = path.split(".")
        if len(parts) != 3 or parts[2] not in ((out.get(parts[0]) or {}).get(parts[1]) or {}):
            raise ModelError(f"costs.ledger names {path!r}, which is not an amount in costs "
                             "(a path is <components|resources|items|allowances|levels>.<name>.<amount>)")
        cur = out[parts[0]][parts[1]][parts[2]]
        cur = cur["full"] if isinstance(cur, dict) else cur
        if prov.get("low", cur) > cur or prov.get("high", cur) < cur:
            raise ModelError(f"costs.{path}: {cur:g} is outside its own range "
                             f"({prov.get('low', cur):g} to {prov.get('high', cur):g})")
    if ledger:
        out["ledger"] = ledger
    return out


def ranges(costs: dict | None) -> dict[str, tuple[float, float]]:
    """The amounts that carry a range: 'costs.<section>.<name>.<amount>' -> (low, high)."""
    return {f"costs.{path}": (p["low"], p["high"]) for path, p in ((costs or {}).get("ledger") or {}).items()
            if "low" in p and "high" in p and p["high"] > p["low"]}


def check_names(costs: dict | None, components: dict, resources: dict, shared: dict[str, str],
                levels: dict | None = None) -> list[str]:
    """Problems with what a costs section names: `components` are the flattened component names,
    `shared` maps a component drawing on a shared resource to that resource."""
    problems = []
    if not costs:
        return problems
    for name, amounts in (costs.get("components") or {}).items():
        if name not in components:
            near = difflib.get_close_matches(name, list(components), n=1)
            where = " (it is a resource: put it under costs.resources)" if name in resources else \
                (f"; did you mean {near[0]!r}?" if near else "")
            problems.append(f"costs.components names {name!r}, which is not a component{where}")
        elif getattr(components[name], "type_name", None) in NO_SERVERS and ("per_hour" in amounts or "per_busy_hour" in amounts):
            problems.append(f"costs.components.{name}: a {components[name].type_name} has no servers to pay by the hour; "
                            "it can have per_item")
        elif "per_tick" in amounts and getattr(components[name], "type_name", None) != "Poller":
            problems.append(f"costs.components.{name}: per_tick is the price of each look a Poller takes, whether or "
                            f"not it finds anything; {name} is a {components[name].type_name}")
        elif "per_billed_unit" in amounts and not (getattr(components[name], "type_name", None) == "Pipeline"
                                                   and components[name].values.get("bill_by") is not None):
            is_pipeline = getattr(components[name], "type_name", None) == "Pipeline"
            problems.append(f"costs.components.{name}: per_billed_unit is the price of one unit of a Pipeline's "
                            f"`bill_by` (each job's running time rounded up to whole units); "
                            + (f"give {name} a bill_by" if is_pipeline else
                               f"{name} is a {components[name].type_name}: put it on the Pipeline whose jobs are billed"))
        elif "per_left" in amounts and getattr(components[name], "type_name", None) != "Server":
            problems.append(f"costs.components.{name}: per_left is for a Server that items can leave unserved "
                            f"(patience, balk_at, at_closing: clear); {name} is a {components[name].type_name}")
        elif "per_left" in amounts and not _can_leave(components[name]):
            problems.append(f"costs.components.{name}: per_left prices items that leave {name} unserved, and none can: "
                            "it has no patience, no balk_at and no at_closing: clear")
        elif name in shared and ("per_hour" in amounts or "per_busy_hour" in amounts):
            problems.append(f"costs.components.{name}: {name} has no servers of its own, it draws on the resource "
                            f"{shared[name]!r}; put per_hour and per_busy_hour under costs.resources.{shared[name]}")
    for name in costs.get("levels") or {}:
        if name not in (levels or {}):
            near = difflib.get_close_matches(name, list(levels or {}), n=1)
            problems.append(f"costs.levels names {name!r}, which is not one of the model's levels"
                            + (f"; did you mean {near[0]!r}?" if near else ""))
    for name, amounts in (costs.get("allowances") or {}).items():
        if name not in (levels or {}):
            near = difflib.get_close_matches(name, list(levels or {}), n=1)
            problems.append(f"costs.allowances names {name!r}, which is not one of the model's levels"
                            + (" (it is a resource)" if name in resources else " (it is a component)" if name in components
                               else f"; did you mean {near[0]!r}?" if near else "")
                            + " (an allowance prices what is added to a level: declare it under `levels:` and have "
                              "a Server or Delay `add` to it)")
        elif "over_per_unit" not in amounts and "per_period" not in amounts:
            problems.append(f"costs.allowances.{name}: give over_per_unit, the price of each unit used beyond "
                            f"`included` (0 when going over costs nothing), or per_period, a flat fee for each period")
    for name in costs.get("resources") or {}:
        if name not in resources:
            near = difflib.get_close_matches(name, list(resources), n=1)
            where = " (it is a component: put it under costs.components)" if name in components else \
                (f"; did you mean {near[0]!r}?" if near else "")
            problems.append(f"costs.resources names {name!r}, which is not a resource{where}")
    return problems


def _can_leave(comp) -> bool:
    v = getattr(comp, "values", {}) or {}
    return v.get("patience") is not None or v.get("balk_at") is not None or v.get("at_closing") == "clear"


def check_kinds(costs: dict | None, kinds: set[str]) -> list[str]:
    """Item kinds a costs section prices that nothing in the model makes."""
    out = []
    for kind in (costs or {}).get("items") or {}:
        if kind not in kinds:
            near = difflib.get_close_matches(kind, sorted(kinds), n=1)
            out.append(f"costs.items prices the kind {kind!r}, which nothing in the model makes"
                       + (f"; did you mean {near[0]!r}?" if near else f" (kinds: {', '.join(sorted(kinds)) or 'none'})"))
    return out


def set_path(costs: dict | None, parts: list[str], value: Any) -> dict | None:
    """Apply an override like costs.components.machines.per_hour = 70 (None removes the amount)."""
    c = copy.deepcopy(costs) or {}
    if parts == ["currency"]:
        c["currency"] = value
        return read(c)
    if len(parts) != 3 or parts[0] not in SECTIONS:
        raise ModelError("a cost override is costs.<components|resources|items|allowances|levels>.<name>.<amount>, like "
                         "costs.components.machines.per_hour")
    entry = c.setdefault(parts[0], {}).setdefault(parts[1], {})
    if isinstance(entry.get(parts[2]), dict) and isinstance(value, (int, float)) and not isinstance(value, bool):
        entry[parts[2]] = {**entry[parts[2]], "full": value}      # a value by lateness keeps its shape
    else:
        entry[parts[2]] = value
    led = c.get("ledger") or {}
    prov = led.get(".".join(parts))
    if prov and isinstance(value, (int, float)) and not isinstance(value, bool):
        # the override may step outside the stated range (that is how a range is explored): widen it to hold
        if "low" in prov:
            prov["low"] = min(prov["low"], value)
        if "high" in prov:
            prov["high"] = max(prov["high"], value)
    if value is None:
        led.pop(".".join(parts), None)
    return read(c)


def _waiting(stats: dict) -> float:
    """The mean number waiting at a component (its input queues, and a line it keeps itself) or for a resource."""
    total = 0.0
    for key in ("queue_length", "waiting", "queue"):
        v = stats.get(key)
        if isinstance(v, dict) and v.get("mean") is not None:
            total += float(v["mean"])
            if key == "waiting":
                break                            # a resource reports one line, under either name
    return total


def _servers(stats: dict) -> float:
    cap = stats.get("capacity")
    return float(cap) if isinstance(cap, (int, float)) and cap else 1.0


def compute(costs: dict | None, components: dict, resources: dict, items: dict, wip: dict, measured: float,
            latencies: dict | None = None, levels: dict | None = None) -> dict | None:
    """Price a run from its statistics over the measured time."""
    if not costs:
        return None
    hours = max(0.0, measured) / HOUR
    out: dict[str, Any] = {"components": {}, "resources": {}, "items": {}}
    if costs.get("currency"):
        out["currency"] = costs["currency"]
    spend = 0.0
    for name, amounts in (costs.get("components") or {}).items():
        st = components.get(name) or {}
        servers = _servers(st)
        provided = servers * float(st.get("on_duty", 1.0)) * hours           # server-hours on shift
        busy = st.get("busy")
        if isinstance(busy, dict) and busy.get("mean") is not None:
            worked = float(busy["mean"]) * hours
        else:
            worked = float(st.get("utilization") or 0.0) * servers * hours
        own = not st.get("resource") and st.get("type") not in NO_SERVERS
        if st.get("utilization") is None and "busy" not in st and not ({"per_hour", "per_busy_hour"} & set(amounts)):
            own = False                          # nothing here serves, and nothing is priced by the hour
        row = {"provided": amounts.get("per_hour", 0.0) * provided,
               "busy": amounts.get("per_busy_hour", 0.0) * worked,
               # a Sink sends nothing on: what it is paid for is what it received
               "items": amounts.get("per_item", 0.0) * float(st.get("in_count" if st.get("type") == "Sink" else "out_count") or 0),
               "server_hours": provided if own else None, "busy_hours": worked if own else None}
        row["total"] = row["provided"] + row["busy"] + row["items"]
        if "per_waiting_hour" in amounts:       # the wait at this one place has a price of its own
            row["waiting_hours"] = _waiting(st) * hours
            row["waiting"] = amounts["per_waiting_hour"] * row["waiting_hours"]
            row["total"] += row["waiting"]
        if "per_left" in amounts:
            row["left"] = amounts["per_left"] * float(st.get("left") or 0)
            row["total"] += row["left"]
        if "per_tick" in amounts:
            row["ticks"] = amounts["per_tick"] * float(st.get("ticks") or 0)
            row["total"] += row["ticks"]
        if "per_billed_unit" in amounts:        # a Pipeline with bill_by: each job's running time in whole units
            row["billed"] = amounts["per_billed_unit"] * float(st.get("billed_units") or 0)
            row["billed_units"] = float(st.get("billed_units") or 0)
            row["total"] += row["billed"]
        spend += row["total"]
        out["components"][name] = row
    for name, amounts in (costs.get("resources") or {}).items():
        st = resources.get(name) or {}
        servers = _servers(st)
        provided = servers * hours
        worked = float(st.get("utilization") or 0.0) * provided
        row = {"provided": amounts.get("per_hour", 0.0) * provided,
               "busy": amounts.get("per_busy_hour", 0.0) * worked,
               "items": amounts.get("per_item", 0.0) * float(st.get("requests") or st.get("completed") or 0),
               "server_hours": provided, "busy_hours": worked}
        row["total"] = row["provided"] + row["busy"] + row["items"]
        if "per_waiting_hour" in amounts:
            row["waiting_hours"] = _waiting(st) * hours
            row["waiting"] = amounts["per_waiting_hour"] * row["waiting_hours"]
            row["total"] += row["waiting"]
        spend += row["total"]
        out["resources"][name] = row
    for name, amounts in (costs.get("allowances") or {}).items():
        # what was added to a level, against an amount included in each period: only the excess is paid for.
        # A period the run covers in part has its share of the included amount, so a run of any length is
        # priced at the same rate.
        st = (levels or {}).get(name) or {}
        every = st.get("reset_every")
        periods = st.get("periods") if every else [{"start": 0.0, "end": 1.0, "added": st.get("added", 0.0)}]
        included, price = amounts.get("included", 0.0), amounts.get("over_per_unit", 0.0)
        row = {"used": 0.0, "included": 0.0, "over": 0.0, "periods": 0, "periods_over": 0}
        for p in periods or []:
            share = (p["end"] - p["start"]) / every if every else 1.0
            over = max(0.0, p["added"] - included * share)
            row["used"] += p["added"]
            row["included"] += included * share
            row["over"] += over
            row["periods"] += 1                       # whole or in part
            row["periods_over"] += 1 if over > 0 else 0
        row["excess"] = row["over"] * price
        row["total"] = row["excess"]
        if "per_period" in amounts:              # a flat fee, paid whatever the use; a part period pays its share
            row["flat"] = amounts["per_period"] * sum(((p["end"] - p["start"]) / every if every else 1.0) for p in periods or [])
            row["total"] += row["flat"]
        spend += row["total"]
        out.setdefault("allowances", {})[name] = row
    for name, amounts in (costs.get("levels") or {}).items():
        # what it costs to keep an amount: each unit of the level for each hour it is there (stock on a shelf)
        st = (levels or {}).get(name) or {}
        unit_hours = float(st.get("mean") or 0.0) * hours
        row = {"unit_hours": unit_hours, "keeping": amounts.get("per_unit_hour", 0.0) * unit_hours}
        row["total"] = row["keeping"]
        for key, count, label in (("per_order", "orders", "ordering"), ("per_unit_ordered", "ordered", "bought"),
                                  ("per_unit_lost", "lost", "losing"), ("per_collection", "collections", "collecting"),
                                  ("per_unit_collected", "collected", "taking_away")):
            if key in amounts:                   # an order placed, a unit ordered, a unit there was no room for
                row[count] = float(st.get(count) or 0.0)
                row[label] = amounts[key] * row[count]
                row["total"] += row[label]
        spend += row["total"]
        out.setdefault("levels", {})[name] = row
    revenue = holding = 0.0
    for kind, amounts in (costs.get("items") or {}).items():
        done = float((items.get(kind) or {}).get("completed") or 0)
        in_system = float((wip.get(kind) or {}).get("mean") or 0.0) * hours   # item-hours in the system
        wait = (items.get(kind) or {}).get("wait") or {}
        waited = float(wait.get("mean") or 0.0) * float(wait.get("count") or 0) / HOUR   # in queues, completed items
        value = amounts.get("value", 0.0)
        if isinstance(value, dict):
            lat = (latencies or {}).get(kind)
            earned = worth(value, lat if lat is not None else [])
            in_time = sum(1 for x in (lat if lat is not None else []) if x <= value["until"])
        else:
            earned, in_time = value * done, None
        row = {"completed": done, "revenue": earned,
               "holding": amounts.get("holding_per_hour", 0.0) * in_system
                          + amounts.get("waiting_per_hour", 0.0) * waited,
               "item_hours": in_system, "waiting_hours": waited}
        if in_time is not None:
            row["in_time"] = (in_time / done) if done > 0 else None      # share done within the value's `until`
        if (wip.get(kind) or {}).get("current"):
            row["unfinished"] = float(wip[kind]["current"])               # still in the system at the end
        revenue += row["revenue"]
        holding += row["holding"]
        out["items"][kind] = row
    completed = sum(float(v.get("completed") or 0) for v in items.values())
    total = spend + holding
    if costs.get("ledger"):
        out["ledger"] = copy.deepcopy(costs["ledger"])
    out.update({"spend": spend, "holding": holding, "total": total, "revenue": revenue, "net": revenue - total,
                "per_hour": total / hours if hours > 0 else None,
                "net_per_hour": (revenue - total) / hours if hours > 0 else None,
                "per_item": total / completed if completed > 0 else None})
    return out
