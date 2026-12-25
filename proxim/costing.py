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
it unserved (gave up waiting, turned away from the queue, or was sent away at closing). An item kind's `value` is earned when one completes
and `holding_per_hour` is paid for each item for each hour it is in the system, waiting or in service.
Nothing is simulated differently: the same run is priced afterwards.
"""
from __future__ import annotations

import copy
import difflib
from typing import Any

from .errors import ModelError

HOUR = 3600.0
PLACE_KEYS = ("per_hour", "per_busy_hour", "per_item")
ITEM_KEYS = ("value", "holding_per_hour", "waiting_per_hour")
PER_MINUTE = {"per_minute": "per_hour", "per_busy_minute": "per_busy_hour", "holding_per_minute": "holding_per_hour",
              "waiting_per_minute": "waiting_per_hour"}        # a price by the minute, kept by the hour
NO_SERVERS = ("Source", "Sink")
COMPONENT_KEYS = PLACE_KEYS + ("per_left", "per_tick")
SECTIONS = {"components": COMPONENT_KEYS, "resources": PLACE_KEYS, "items": ITEM_KEYS}
_NEAR = {"hourly": "per_hour", "cost_per_hour": "per_hour", "rate": "per_hour", "cost_per_item": "per_item",
         "per_use": "per_item", "busy": "per_busy_hour", "per_hour_busy": "per_busy_hour", "revenue": "value",
         "price": "value", "holding": "holding_per_hour", "wait_per_hour": "waiting_per_hour",
         "delay_per_hour": "holding_per_hour", "component": "components",
         "resource": "resources", "item": "items", "kinds": "items"}


def _hint(key: str, known) -> str:
    near = _NEAR.get(str(key).lower()) or next(iter(difflib.get_close_matches(str(key), list(known), n=1)), None)
    return f"; did you mean {near!r}?" if near in known else ""


def read(costs: Any) -> dict | None:
    """Check the shape of a `costs:` section and return a clean copy (None when there is nothing in it)."""
    if costs is None:
        return None
    if not isinstance(costs, dict):
        raise ModelError("costs must be a mapping with components, resources, items and currency")
    out: dict[str, Any] = {}
    for key, value in costs.items():
        if key == "currency":
            if value is not None:
                out["currency"] = str(value)
            continue
        if key not in SECTIONS:
            raise ModelError(f"costs: unknown section {key!r}{_hint(key, [*SECTIONS, 'currency'])} "
                             "(costs has components, resources, items and currency)")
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
                if k in PER_MINUTE and PER_MINUTE[k] in SECTIONS[key]:
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        k, v = PER_MINUTE[k], v * 60.0
                    else:
                        k = PER_MINUTE[k]
                if k not in SECTIONS[key]:
                    raise ModelError(f"costs.{key}.{name}: unknown amount {k!r}{_hint(k, SECTIONS[key])} "
                                     f"(known: {', '.join(SECTIONS[key])})")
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
    return out if any(k in out for k in SECTIONS) else None


def check_names(costs: dict | None, components: dict, resources: dict, shared: dict[str, str]) -> list[str]:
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
        elif "per_left" in amounts and getattr(components[name], "type_name", None) != "Server":
            problems.append(f"costs.components.{name}: per_left is for a Server that items can leave unserved "
                            f"(patience, balk_at, at_closing: clear); {name} is a {components[name].type_name}")
        elif "per_left" in amounts and not _can_leave(components[name]):
            problems.append(f"costs.components.{name}: per_left prices items that leave {name} unserved, and none can: "
                            "it has no patience, no balk_at and no at_closing: clear")
        elif name in shared and ("per_hour" in amounts or "per_busy_hour" in amounts):
            problems.append(f"costs.components.{name}: {name} has no servers of its own, it draws on the resource "
                            f"{shared[name]!r}; put per_hour and per_busy_hour under costs.resources.{shared[name]}")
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
        raise ModelError("a cost override is costs.<components|resources|items>.<name>.<amount>, like "
                         "costs.components.machines.per_hour")
    c.setdefault(parts[0], {}).setdefault(parts[1], {})[parts[2]] = value
    return read(c)


def _servers(stats: dict) -> float:
    cap = stats.get("capacity")
    return float(cap) if isinstance(cap, (int, float)) and cap else 1.0


def compute(costs: dict | None, components: dict, resources: dict, items: dict, wip: dict, measured: float) -> dict | None:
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
        row = {"provided": amounts.get("per_hour", 0.0) * provided,
               "busy": amounts.get("per_busy_hour", 0.0) * worked,
               "items": amounts.get("per_item", 0.0) * float(st.get("out_count") or 0),
               "server_hours": provided if own else None, "busy_hours": worked if own else None}
        row["total"] = row["provided"] + row["busy"] + row["items"]
        if "per_left" in amounts:
            row["left"] = amounts["per_left"] * float(st.get("left") or 0)
            row["total"] += row["left"]
        if "per_tick" in amounts:
            row["ticks"] = amounts["per_tick"] * float(st.get("ticks") or 0)
            row["total"] += row["ticks"]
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
        spend += row["total"]
        out["resources"][name] = row
    revenue = holding = 0.0
    for kind, amounts in (costs.get("items") or {}).items():
        done = float((items.get(kind) or {}).get("completed") or 0)
        in_system = float((wip.get(kind) or {}).get("mean") or 0.0) * hours   # item-hours in the system
        wait = (items.get(kind) or {}).get("wait") or {}
        waited = float(wait.get("mean") or 0.0) * float(wait.get("count") or 0) / HOUR   # in queues, completed items
        row = {"completed": done, "revenue": amounts.get("value", 0.0) * done,
               "holding": amounts.get("holding_per_hour", 0.0) * in_system
                          + amounts.get("waiting_per_hour", 0.0) * waited,
               "item_hours": in_system, "waiting_hours": waited}
        revenue += row["revenue"]
        holding += row["holding"]
        out["items"][kind] = row
    completed = sum(float(v.get("completed") or 0) for v in items.values())
    total = spend + holding
    out.update({"spend": spend, "holding": holding, "total": total, "revenue": revenue, "net": revenue - total,
                "per_hour": total / hours if hours > 0 else None,
                "net_per_hour": (revenue - total) / hours if hours > 0 else None,
                "per_item": total / completed if completed > 0 else None})
    return out
