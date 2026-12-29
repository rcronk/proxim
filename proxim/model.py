"""Model: topology of components, resources and connections (CMP-8, CMP-9), and running it."""
from __future__ import annotations

import copy
import math
from array import array as _array
from pathlib import Path
import time as _time
from dataclasses import dataclass
from typing import Any

import numpy as np
import yaml

from . import costing, yamlio

from .components.base import (Component, Item, QueueSpec, PortQueue, registry, spec_value, resolve_attr)
from .components.composite import Composite
from .engine import Engine, CountedResource, ProcessorSharing
from .errors import ModelError, ProximError
from .monitors import LevelMonitor, SampleMonitor
from .specs import BUILTIN_DIR
from .results import Results, downsample
from .units import to_base, parse_quantity, UnitError

__all__ = ["Model", "QueueSpec", "ModelError", "Problem", "component_from_dict", "SimContext"]


@dataclass
class Problem:
    severity: str  # "error" | "warning"
    component: str | None
    message: str

    def to_dict(self) -> dict:
        return {"severity": self.severity, "component": self.component, "message": self.message}


@dataclass
class Connection:
    src: str
    src_port: str
    dst: str
    dst_port: str
    queue: QueueSpec

    def to_dict(self) -> dict:
        d = {"from": f"{self.src}.{self.src_port}", "to": f"{self.dst}.{self.dst_port}"}
        q = self.queue.to_dict()
        if q:
            d["queue"] = q
        return d


def _unmet_whens(pipeline, flat) -> list[str]:
    """Step conditions on an attribute, or a value, that nothing in the model is seen to set."""
    seen: dict[str, set | None] = {}            # attribute -> the values it can take, None when not knowable
    for comp in flat.values():
        attrs = comp.raw_values.get("attrs") if hasattr(comp, "raw_values") else None
        for k, v in (attrs or {}).items() if isinstance(attrs, dict) else ():
            if isinstance(v, dict) and v.get("dist") == "choice" and isinstance(v.get("values"), list):
                vals = set(map(str, v["values"]))
            elif isinstance(v, (str, int, float, bool)):
                vals = {str(v)}
            else:
                vals = None
            seen[k] = None if (vals is None or (k in seen and seen[k] is None)) else (seen.get(k) or set()) | vals
        for row in getattr(comp, "_replay", None) or [] if comp.type_name == "Source" else []:
            for k, v in (row.get("attrs") or {}).items():
                if not (k in seen and seen[k] is None):
                    seen[k] = (seen.get(k) or set()) | {str(v)}
        if comp.type_name == "ExternalCall":
            return []                           # attributes can come from a real call
    out = []
    for st in pipeline.steps:
        for attr, allowed in st["when"].items():
            if attr not in seen:
                out.append(f"step {st['name']!r} runs when the job's {attr!r} matches, and no component sets an "
                           f"attribute {attr!r} (a Source's attrs: {{{attr}: ...}}): the step is skipped for every job")
            elif seen[attr] is not None and not (set(map(str, allowed)) & seen[attr]):
                out.append(f"step {st['name']!r} runs when {attr} is {' or '.join(map(str, allowed))}, and {attr} is "
                           f"only ever {', '.join(sorted(seen[attr]))}: the step is skipped for every job")
    by = pipeline.values.get("supersede_by")
    if by and by not in seen:
        out.append(f"supersede_by is {by!r}, and no component sets an attribute {by!r} (a Source's attrs: "
                   f"{{{by}: ...}}): no job is ever replaced")
    return out


def _unrouted_values(fanout, flat) -> list[str]:
    """Values of the attribute a by_attr FanOut routes on that name none of its outputs."""
    attr = fanout.values.get("attr")
    outs = set(fanout.output_names)
    found: dict[str, str] = {}                  # value -> where it is set

    def note(v, where):
        if isinstance(v, dict) and v.get("dist") == "choice" and isinstance(v.get("values"), list):
            for x in v["values"]:
                found.setdefault(str(x), where)
        elif isinstance(v, (str, int, float)) and not isinstance(v, bool):
            found.setdefault(str(v), where)
    for full, comp in flat.items():
        attrs = comp.raw_values.get("attrs") if hasattr(comp, "raw_values") else None
        if isinstance(attrs, dict) and attr in attrs:
            note(attrs[attr], full)
        for st in getattr(comp, "steps", None) or [] if comp.type_name == "Pipeline" else []:
            if attr in st["attrs"]:
                note(st["attrs"][attr], f"{full} step {st['name']!r}")
    default = fanout.values.get("default")
    return [f"{where} sets {attr} to {v!r}, which is not one of this FanOut's outputs ({', '.join(sorted(outs))}): "
            + (f"those items go to the default, {default!r}" if default else "there is no default, so the run stops there")
            for v, where in found.items() if v not in outs]


MODEL_KEYS = ["name", "description", "library", "resources", "levels", "components", "connections", "costs"]
RESOURCE_FIELDS = {
    "counted": {"capacity": "count", "preemptive": None, "shifts": None},
    "exclusive": {"preemptive": None, "shifts": None},
    "processor_sharing": {"rate": None, "max_users": "count"},
}


def read_levels(raw: Any) -> dict[str, float]:
    """`levels: {stored: 0, minutes: {start: 0, reset_every: 30 d}}`: each name with the amount it starts at."""
    return _read_levels(raw)[0]


def read_level_resets(raw: Any) -> dict[str, float]:
    """The levels that go back to their start every so often (`reset_every`), with that period in seconds."""
    return _read_levels(raw)[1]


REORDER_KEYS = ("at", "amount", "up_to", "lead")


def _read_reorder(name: str, raw: Any, start: float, top: float | None, resets: bool) -> dict:
    """`reorder: {at: 12, amount: 36, lead: 90 min}`: when the level and what is on its way are at or below
    `at`, `amount` more is ordered (or what brings them `up_to` a figure) and arrives `lead` later."""
    where = f"levels.{name}.reorder"
    if not isinstance(raw, dict):
        raise ModelError(f"{where}: expected {{at: 12, amount: 36, lead: 90 min}}, got {raw!r}")
    extra = set(raw) - set(REORDER_KEYS)
    if extra:
        import difflib
        near = difflib.get_close_matches(sorted(extra)[0], REORDER_KEYS, n=1)
        raise ModelError(f"{where}: unknown key {sorted(extra)[0]!r}" + (f"; did you mean {near[0]!r}?" if near else "")
                         + f" (it has {', '.join(REORDER_KEYS)})")
    if resets:
        raise ModelError(f"{where}: a level that goes back to its start (reset_every) is filled by the calendar; "
                         f"give one or the other")
    if "at" not in raw:
        raise ModelError(f"{where}: give `at`, the amount at or below which more is ordered")
    if ("amount" in raw) == ("up_to" in raw):
        raise ModelError(f"{where}: give `amount` (how much each order is) or `up_to` (the amount an order brings the "
                         f"level and what is on its way to), one of the two")
    out: dict[str, Any] = {}
    for k in ("at", "amount", "up_to"):
        if k in raw:
            try:
                out[k] = float(raw[k])
            except (TypeError, ValueError):
                raise ModelError(f"{where}.{k}: must be a number, got {raw[k]!r}") from None
    if out.get("amount", 1) <= 0:
        raise ModelError(f"{where}.amount: an order of {out['amount']:g} is none")
    if "up_to" in out and out["up_to"] <= out["at"]:
        raise ModelError(f"{where}: up_to ({out['up_to']:g}) must be above at ({out['at']:g}), or nothing is ordered")
    lead = raw.get("lead", 0)
    if isinstance(lead, (int, float)) and not isinstance(lead, bool) and lead != 0:
        raise ModelError(f"{where}.lead: {lead!r} has no unit, and a bare number would be seconds; write the time an "
                         f"order takes with its unit, like 90 min or 2 d")
    from .distributions import from_spec, DistributionError
    try:
        from_spec(lead, "time")
    except DistributionError as e:
        raise ModelError(f"{where}.lead: {e}") from None
    out["lead"] = lead
    return out


COLLECT_KEYS = ("at", "amount", "down_to", "lead")


def _read_collect(name: str, raw: Any, resets: bool, reorder: dict | None) -> dict:
    """`collect: {at: 36, down_to: 20, lead: 30 min}`: when the level, less what is already to be taken away, is
    at or above `at`, `amount` is taken away `lead` later (or what brings it `down_to` a figure)."""
    where = f"levels.{name}.collect"
    if not isinstance(raw, dict):
        raise ModelError(f"{where}: expected {{at: 36, down_to: 20, lead: 30 min}}, got {raw!r}")
    extra = set(raw) - set(COLLECT_KEYS)
    if extra:
        import difflib
        near = difflib.get_close_matches(sorted(extra)[0], COLLECT_KEYS, n=1)
        raise ModelError(f"{where}: unknown key {sorted(extra)[0]!r}" + (f"; did you mean {near[0]!r}?" if near else "")
                         + f" (it has {', '.join(COLLECT_KEYS)})")
    if resets:
        raise ModelError(f"{where}: a level that goes back to its start (reset_every) is emptied by the calendar; "
                         f"give one or the other")
    if "at" not in raw:
        raise ModelError(f"{where}: give `at`, the amount at or above which some is taken away")
    if ("amount" in raw) == ("down_to" in raw):
        raise ModelError(f"{where}: give `amount` (how much is taken away each time) or `down_to` (the amount a "
                         f"collection leaves), one of the two")
    out: dict[str, Any] = {}
    for k in ("at", "amount", "down_to"):
        if k in raw:
            try:
                out[k] = float(raw[k])
            except (TypeError, ValueError):
                raise ModelError(f"{where}.{k}: must be a number, got {raw[k]!r}") from None
    if out.get("amount", 1) <= 0:
        raise ModelError(f"{where}.amount: a collection of {out['amount']:g} is none")
    if "down_to" in out and out["down_to"] >= out["at"]:
        raise ModelError(f"{where}: down_to ({out['down_to']:g}) must be below at ({out['at']:g}), or nothing is taken away")
    if reorder is not None:
        left = out["down_to"] if "down_to" in out else out["at"] - out["amount"]
        filled = reorder["up_to"] if "up_to" in reorder else reorder["at"] + reorder["amount"]
        if out["at"] <= reorder["at"] or left <= reorder["at"] or filled >= out["at"]:
            raise ModelError(f"{where}: with levels.{name}.reorder the two rules would set each other off: an order "
                             f"is placed at {reorder['at']:g} and fills to about {filled:g}, a collection starts at "
                             f"{out['at']:g} and leaves about {left:g}. Keep what an order fills to below the "
                             f"collection's `at`, and what a collection leaves above the order's `at`")
    lead = raw.get("lead", 0)
    if isinstance(lead, (int, float)) and not isinstance(lead, bool) and lead != 0:
        raise ModelError(f"{where}.lead: {lead!r} has no unit, and a bare number would be seconds; write the time a "
                         f"collection takes to come with its unit, like 30 min or 2 d")
    from .distributions import from_spec, DistributionError
    try:
        from_spec(lead, "time")
    except DistributionError as e:
        raise ModelError(f"{where}.lead: {e}") from None
    out["lead"] = lead
    return out


def _read_levels(raw: Any) -> tuple[dict[str, float], dict[str, float], dict[str, float], dict[str, dict], dict[str, dict]]:
    if raw is None:
        return {}, {}, {}, {}, {}
    if not isinstance(raw, dict):
        raise ModelError(f"levels: expected a mapping of names to starting amounts, got {raw!r}")
    out, resets, most, reorders, collects = {}, {}, {}, {}, {}
    for name, v in raw.items():
        if not str(name).isidentifier():
            raise ModelError(f"levels: {name!r} is read in expressions as levels.<name>, so it must be a plain name "
                             f"(letters, digits and _)")
        if isinstance(v, dict):
            extra = set(v) - {"start", "reset_every", "max", "reorder", "collect"}
            if extra:
                raise ModelError(f"levels.{name}: unknown key {sorted(extra)[0]!r} (a level is an amount, or "
                                 f"{{start: 0, reset_every: 30 d, max: 40, reorder: {{at: 12, amount: 36, lead: 90 min}}, "
                                 f"collect: {{at: 36, down_to: 20, lead: 30 min}}}})")
            raw_reorder, raw_collect = v.get("reorder"), v.get("collect")
            every = v.get("reset_every")
            if every is not None:
                if isinstance(every, (int, float)) and not isinstance(every, bool):
                    raise ModelError(f"levels.{name}.reset_every: {every!r} has no unit, and a bare number would be "
                                     f"seconds; write the period with its unit, like 7 d or 30 d")
                try:
                    resets[str(name)] = float(to_base(every, "time"))
                except (TypeError, ValueError, UnitError):
                    raise ModelError(f"levels.{name}.reset_every: {every!r} is not a length of time (like 30 d)") from None
                if resets[str(name)] <= 0:
                    raise ModelError(f"levels.{name}.reset_every: a period of {every!r} is none; leave it out for a "
                                     f"level that never goes back")
            if v.get("max") is not None:
                try:
                    most[str(name)] = float(v["max"])
                except (TypeError, ValueError):
                    raise ModelError(f"levels.{name}.max: the most it holds must be a number, got {v['max']!r}") from None
            v = v.get("start", 0)
        else:
            raw_reorder = raw_collect = None
        try:
            out[str(name)] = float(parse_quantity(v).value) if isinstance(v, str) else float(v)
        except (TypeError, ValueError, UnitError):
            raise ModelError(f"levels.{name}: the starting amount must be a number, got {v!r}") from None
        if raw_reorder is not None:
            reorders[str(name)] = _read_reorder(str(name), raw_reorder, out[str(name)], most.get(str(name)),
                                                str(name) in resets)
        if raw_collect is not None:
            collects[str(name)] = _read_collect(str(name), raw_collect, str(name) in resets, reorders.get(str(name)))
    for name, top in most.items():
        if top < out[name]:
            raise ModelError(f"levels.{name}: it starts at {out[name]:g}, above the most it holds ({top:g})")
    return out, resets, most, reorders, collects


def _largest(raw: Any) -> float | None:
    """The largest amount a parameter's value can give, where the text alone shows it."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, dict):
        try:
            if raw.get("dist") == "choice":
                w = raw.get("weights") or [1] * len(raw["values"])
                return max(float(v) for v, x in zip(raw["values"], w) if x > 0)
            if raw.get("dist") in ("constant", "fixed"):
                return float(raw["value"])
            if raw.get("dist") in ("uniform", "triangular"):
                return float(raw.get("high", raw.get("max")))
        except (KeyError, TypeError, ValueError):
            return None
    return None


class Levels:
    """The model's levels: amounts that components add to and expressions read as `levels.<name>` (how much is
    stored, how much of an allowance is used). They are state, so a warm-up does not put them back. A level with
    `reset_every` goes back to its start at each multiple of that period, so it reads as this period's amount."""

    def __init__(self, engine=None):
        object.__setattr__(self, "_m", {})
        object.__setattr__(self, "_engine", engine)
        object.__setattr__(self, "_start", {})
        object.__setattr__(self, "_every", {})
        object.__setattr__(self, "_period", {})      # the period each resetting level was last seen in
        object.__setattr__(self, "_added", {})       # name -> {period: what was added in it}, since the warm-up
        object.__setattr__(self, "_since", 0.0)
        object.__setattr__(self, "_max", {})         # name -> the most it holds
        object.__setattr__(self, "_lost", {})        # name -> what was added beyond that, and so lost
        object.__setattr__(self, "_taken", {})       # name -> what a Take took from it, since the warm-up
        object.__setattr__(self, "_waiters", {})     # name -> events of those waiting for it to rise
        object.__setattr__(self, "_took", {})        # name -> {period: what was taken in it}
        object.__setattr__(self, "_watch", {})       # name -> the event its reorder rule waits on
        object.__setattr__(self, "_orders", {})      # name -> {orders, ordered, on_order, arrived}
        object.__setattr__(self, "_high", {})        # name -> the event its collect rule waits on
        object.__setattr__(self, "_collects", {})    # name -> {collections, collected, due}

    def define(self, name: str, initial: float, now: float, reset_every: float | None = None,
               most: float | None = None) -> None:
        if most is not None:
            self._max[name] = float(most)
        self._lost[name] = 0.0
        self._m[name] = LevelMonitor(now, initial=float(initial))
        self._start[name] = float(initial)
        self._added[name] = {}
        self._taken[name] = 0.0
        self._took[name] = {}
        if reset_every:
            self._every[name] = float(reset_every)
            self._period[name] = int(now // reset_every)

    def _roll(self, name: str, now: float) -> int:
        """Put a resetting level back to its start if a period has ended since it was last looked at."""
        every = self._every.get(name)
        if every is None:
            return 0
        k = int(now // every)
        if k != self._period[name]:
            self._m[name].record((self._period[name] + 1) * every, self._start[name])
            self._period[name] = k
            self._wake(name)
        return k

    def _wake(self, name: str) -> None:
        for e in self._waiters.pop(name, []):
            if not e.triggered:
                e.succeed()

    def changed(self, name: str):
        """An event that fires when the level is next added to or goes back to its start."""
        e = self._engine.event()
        self._waiters.setdefault(name, []).append(e)
        return e

    def next_reset(self, name: str, now: float) -> float | None:
        """How long until a resetting level goes back to its start (None for one that never does)."""
        every = self._every.get(name)
        if every is None:
            return None
        left = (int(now // every) + 1) * every - now
        return left if left > 0 else every

    def holds(self, name: str) -> float | None:
        """The most the level holds (None when it has no ceiling)."""
        return self._max.get(name)

    def start_of(self, name: str) -> float:
        return self._start[name]

    def take(self, name: str, amount: float, now: float) -> None:
        k = self._roll(name, now)
        m = self._m[name]
        m.record(now, m.current - amount)
        self._taken[name] += amount
        self._took[name][k] = self._took[name].get(k, 0.0) + amount
        self._look(name)

    def _look(self, name: str) -> None:
        e = self._watch.get(name)
        if e is not None and not e.triggered:
            e.succeed()

    def reorder(self, name: str, rule: dict) -> None:
        """Keep the level stocked: when it and what is on its way are at or below `at`, order more."""
        from .distributions import from_spec
        lead = from_spec(rule.get("lead", 0), "time")
        rng = self._engine.rng(f"levels.{name}.reorder")
        st = self._orders[name] = {"orders": 0, "ordered": 0.0, "on_order": 0.0, "arrived": 0.0}

        def deliver(amount: float, after: float):
            yield self._engine.timeout(after)
            st["on_order"] -= amount
            st["arrived"] += amount
            self.add(name, amount, self._engine.now)

        def watch():
            while True:
                while True:
                    position = getattr(self, name) + st["on_order"]
                    if position > rule["at"]:
                        break
                    amount = rule["amount"] if "amount" in rule else rule["up_to"] - position
                    st["orders"] += 1
                    st["ordered"] += amount
                    st["on_order"] += amount
                    self._engine.process(deliver(amount, max(0.0, float(lead.sample(rng)))))
                self._watch[name] = self._engine.event()
                yield self._watch[name]

        self._engine.process(watch())

    def collect(self, name: str, rule: dict) -> None:
        """Keep the level from filling: when it, less what is already to go, is at or above `at`, some is taken away."""
        from .distributions import from_spec
        lead = from_spec(rule.get("lead", 0), "time")
        rng = self._engine.rng(f"levels.{name}.collect")
        st = self._collects[name] = {"collections": 0, "collected": 0.0, "due": 0.0}

        def carry(amount: float, after: float):
            yield self._engine.timeout(after)
            st["due"] -= amount
            now = self._engine.now
            self._roll(name, now)
            m = self._m[name]
            got = max(0.0, min(amount, m.current))         # only what is there can go
            m.record(now, m.current - got)
            st["collected"] += got
            self._look(name)                               # a reorder rule may have something to say now

        def watch():
            while True:
                while True:
                    position = getattr(self, name) - st["due"]
                    if position < rule["at"]:
                        break
                    amount = rule["amount"] if "amount" in rule else position - rule["down_to"]
                    st["collections"] += 1
                    st["due"] += amount
                    self._engine.process(carry(amount, max(0.0, float(lead.sample(rng)))))
                self._high[name] = self._engine.event()
                yield self._high[name]

        self._engine.process(watch())

    def __getattr__(self, name: str) -> float:
        m = object.__getattribute__(self, "_m")
        if name not in m:
            raise AttributeError(f"no level named {name!r}; the model's levels are {sorted(m) or 'none'}")
        engine = object.__getattribute__(self, "_engine")
        if engine is not None:
            self._roll(name, engine.now)
        return m[name].current

    def add(self, name: str, amount: float, now: float) -> None:
        k = self._roll(name, now)
        m = self._m[name]
        top = self._max.get(name)
        if top is not None and m.current + amount > top:        # no room for all of it: the rest is lost
            self._lost[name] += m.current + amount - top
            amount = top - m.current
        m.record(now, m.current + amount)
        self._added[name][k] = self._added[name].get(k, 0.0) + amount
        if amount > 0:
            self._wake(name)
            e = self._high.get(name)
            if e is not None and not e.triggered:
                e.succeed()
        else:
            self._look(name)

    def __contains__(self, name: str) -> bool:
        return name in self._m

    def names(self) -> list[str]:
        return sorted(self._m)

    def reset(self, now: float) -> None:
        for name, m in self._m.items():
            self._roll(name, now)
            m.reset(now)
            self._added[name] = {}
            self._taken[name] = 0.0
            self._took[name] = {}
            self._lost[name] = 0.0
            if name in self._orders:
                self._orders[name].update({"orders": 0, "ordered": 0.0, "arrived": 0.0})
            if name in self._collects:
                self._collects[name].update({"collections": 0, "collected": 0.0})
        object.__setattr__(self, "_since", now)

    def stats(self, now: float) -> dict:
        out = {}
        for name, m in self._m.items():
            self._roll(name, now)
            added = self._added[name]
            d = {"final": m.current, "mean": m.time_weighted_mean(now), "max": m.max,
                 "series": downsample(m.series()), "added": sum(added.values())}
            if self._taken[name]:
                d["taken"] = self._taken[name]
            if name in self._max:
                d["holds"] = self._max[name]
                d["lost"] = self._lost[name]            # added when there was no room for it
            if name in self._orders:
                o = self._orders[name]
                d.update({"orders": o["orders"], "ordered": o["ordered"], "on_order": o["on_order"]})
            if name in self._collects:
                o = self._collects[name]
                d.update({"collections": o["collections"], "collected": o["collected"], "to_collect": o["due"]})
            every = self._every.get(name)
            if every:
                d["reset_every"] = every
                d["periods"] = [{"start": max(k * every, self._since), "end": min((k + 1) * every, now),
                                 "added": added.get(k, 0.0), "taken": self._took[name].get(k, 0.0)}
                                for k in range(int(self._since // every), int(now // every) + 1)
                                if min((k + 1) * every, now) > max(k * every, self._since)]
                per = [p["added"] for p in d["periods"]]
                if per:
                    d.update({"period_count": len(per), "period_mean": sum(per) / len(per), "period_max": max(per)})
                    if self._taken[name]:
                        took = [p["taken"] for p in d["periods"]]
                        d.update({"period_taken_mean": sum(took) / len(took), "period_taken_max": max(took)})
            out[name] = d
        return out


class SimContext:
    """Per-run shared state handed to every component."""

    def __init__(self, engine: Engine, model_name: str):
        self.engine = engine
        self.model_name = model_name
        self.resources: dict[str, Any] = {}
        self.levels = Levels(engine)
        self.components: dict[str, Component] = {}
        self._next_id = 0
        self.wip: dict[str, LevelMonitor] = {}
        self.completed: dict[str, int] = {}
        self.left: dict[str, int] = {}
        self.latency: dict[str, SampleMonitor] = {}
        self.waited: dict[str, SampleMonitor] = {}
        self.done_at: dict[str, Any] = {}      # when each completion was, kind by kind, in step with `latency`
        self.since = engine.now          # where the statistics start: 0, then the end of the warm-up
        self.last_completion: float | None = None

    def _wip(self, kind: str) -> LevelMonitor:
        m = self.wip.get(kind)
        if m is None:
            # from the start of the statistics, not from the kind's first item: a kind that turns up late was
            # at zero until then
            m = self.wip[kind] = LevelMonitor(self.since)
        return m

    def new_item(self, kind: str = "item", created: float | None = None, **fields) -> Item:
        self._next_id += 1
        item = Item(self._next_id, kind=kind, created=self.engine.now if created is None else created, **fields)
        self._wip(kind).increment(self.engine.now)
        return item

    def copy_item(self, item: Item) -> Item:
        self._next_id += 1
        c = Item(self._next_id, kind=item.kind, created=item.created, priority=item.priority, size=item.size,
                 work=item.work, attrs=dict(item.attrs), parent=item.parent)
        # The copy is born here: it inherits the finished stages, and whoever copies it enters it anew.
        c.history = [list(h) for h in item.history if h[2] is not None]
        c.meta = dict(item.meta)
        self._wip(item.kind).increment(self.engine.now)
        return c

    def item_completed(self, item: Item, count: bool = True, waited: float | None = None) -> None:
        self._wip(item.kind).decrement(self.engine.now)
        self.completed[item.kind] = self.completed.get(item.kind, 0) + 1
        self.latency.setdefault(item.kind, SampleMonitor()).add(self.engine.now - item.created)
        at = self.done_at.get(item.kind)
        if at is None:
            at = self.done_at[item.kind] = _array("d")
        at.append(self.engine.now)
        self.last_completion = self.engine.now
        if waited is not None:
            self.waited.setdefault(item.kind, SampleMonitor()).add(waited)
        if count:
            self.engine.item_completed()

    def item_left(self, item: Item, count: bool = False) -> None:
        """It left a Server's queue unserved: out of the system, and not one of the completed."""
        self._wip(item.kind).decrement(self.engine.now)
        self.left[item.kind] = self.left.get(item.kind, 0) + 1
        if count:
            self.engine.item_completed()

    def item_absorbed(self, item: Item) -> None:
        self._wip(item.kind).decrement(self.engine.now)

    def hold_item(self, item: Item) -> None:
        """A parent item is parked inside a component while children or steps run."""

    def release_item(self, item: Item) -> None:
        """The parked parent continues."""

    def reset(self, now: float) -> None:
        self.since = now
        self.last_completion = None
        for m in self.wip.values():
            m.reset(now)
        self.completed = {}
        self.left = {}
        for m in self.latency.values():
            m.reset()
        for m in self.waited.values():
            m.reset()
        self.done_at = {}


WEEK = 7 * 86400
_BUCKETS = (1, 5, 10, 30, 60, 300, 600, 900, 1800, 3600, 7200, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400,
            14 * 86400, 28 * 86400, 91 * 86400, 364 * 86400)


def timeline(since: float, now: float, done: dict, wip_series: list, most: int = 24) -> dict | None:
    """The measured time cut into at most `most` equal spans on round clock times: in each, how many items
    completed, how long those took, and how many were in the system on average."""
    span = now - since
    if span <= 0 or not any(len(at) for at, _lat in done.values()):
        return None
    bucket = next((b for b in _BUCKETS if span / b <= most), None) or span / most
    first = math.floor(since / bucket) * bucket
    edges = [first + i * bucket for i in range(int(math.ceil((now - first) / bucket - 1e-9)) + 1)]
    if len(edges) < 3:
        return None
    lo = np.clip(np.asarray(edges[:-1], dtype=float), since, now)
    hi = np.clip(np.asarray(edges[1:], dtype=float), since, now)
    at = np.concatenate([np.asarray(a, dtype=float) for a, _l in done.values()])
    lat = np.concatenate([np.asarray(l, dtype=float) for _a, l in done.values()])
    which = np.clip(np.searchsorted(edges, at, side="left") - 1, 0, len(lo) - 1)   # done on the hour: in the hour before
    inside = np.zeros(len(lo))
    for series in wip_series:                       # each kind's step curve, integrated over each span
        if not series:
            continue
        t = np.asarray([p[0] for p in series], dtype=float)
        v = np.asarray([p[1] for p in series], dtype=float)
        t_end = np.append(t[1:], now)
        area = np.concatenate([[0.0], np.cumsum(v * (t_end - t))])      # area under the curve up to each change

        def upto(x):
            i = np.clip(np.searchsorted(t, x, side="right") - 1, 0, len(t) - 1)
            return np.where(x <= t[0], 0.0, area[i] + v[i] * (np.minimum(x, now) - t[i]))
        inside += upto(hi) - upto(lo)
    kinds = [k for k, (a, _l) in done.items() if len(a)]
    per_kind = {k: np.bincount(np.clip(np.searchsorted(edges, np.asarray(done[k][0], dtype=float), side="left") - 1, 0, len(lo) - 1),
                               minlength=len(lo)) for k in kinds} if len(kinds) > 1 else {}
    rows = []
    for i in range(len(lo)):
        mine = lat[which == i]
        seconds = float(hi[i] - lo[i])
        row = {"start": float(lo[i]), "end": float(hi[i]), "completed": int(len(mine)),
               "latency_mean": float(mine.mean()) if len(mine) else None,
               "latency_p95": float(np.percentile(mine, 95)) if len(mine) else None,
               "in_system": float(inside[i] / seconds) if seconds > 0 else None}
        if per_kind:
            row["by_kind"] = {k: int(per_kind[k][i]) for k in kinds}
        rows.append(row)
    out = {"bucket": float(bucket), "rows": rows}
    if span >= 2 * WEEK:            # two weeks or more: each hour of the week over all the weeks (hour 0 is Monday 00:00)
        hour = (np.ceil(at / 3600.0).astype(int) - 1) % 168        # done on the hour: in the hour before
        n = np.bincount(hour, minlength=168)
        total = np.bincount(hour, weights=lat, minlength=168)
        out["hour_of_week"] = [{"hour": h, "completed": int(n[h]), "latency_mean": float(total[h] / n[h]) if n[h] else None}
                               for h in range(168)]
    return out


def component_from_dict(d: dict) -> Component:
    if isinstance(d, dict) and "spec" in d and "name" in d:
        from .specs import default_library, SpecError
        try:
            spec = default_library().resolve(d["spec"])
            return spec.instantiate(d["name"], fidelity=d.get("fidelity"), **(d.get("params") or {}))
        except SpecError as e:
            raise ModelError(str(e)) from None
    if not isinstance(d, dict) or "name" not in d or "type" not in d:
        raise ModelError(f"component definition needs 'name' and 'type': {d!r}")
    type_name = d["type"]
    fidelity = d.get("fidelity")
    cls = registry.get(type_name, fidelity)
    if cls is Composite:
        from .components.composite import _param_from_dict
        specs = {k: _param_from_dict(k, v) for k, v in (d.get("param_specs") or {}).items()}
        children = [component_from_dict(c) for c in d.get("components", [])]
        return Composite(d["name"], components=children, connections=d.get("connections", []),
                         inputs=d.get("inputs", {}), outputs=d.get("outputs", {}), params=specs,
                         values=d.get("params", {}), fidelity=fidelity)
    params = dict(d.get("params") or {})
    kwargs: dict[str, Any] = {}
    if fidelity is not None:
        kwargs["fidelity"] = fidelity
    if d.get("extra_params"):
        kwargs["extra_params"] = dict(d["extra_params"])
    return cls(d["name"], **kwargs, **params)



def _replay_from_file(c: dict, base_dir: str | None) -> dict:
    """A Source whose `replay` is {csv: FILE, columns: {...}, where: {...}, by: record|component} or {run: FILE,
    by: ...} takes its list from that file of measurements, read relative to the model file. The model then holds
    the list itself, so a saved copy needs no file."""
    rep = (c.get("params") or {}).get("replay") if isinstance(c, dict) else None
    if c.get("type") != "Source" or not isinstance(rep, dict):
        return c
    from .importers import MeasurementRun, import_csv, replay_items
    name = c.get("name", "Source")
    unknown = sorted(set(rep) - {"csv", "run", "columns", "where", "by", "components"})
    if unknown or ("csv" in rep) == ("run" in rep):
        raise ModelError(f"{name}: replay from a file is {{csv: FILE, columns: {{...}}, where: {{...}}, by: record|component}} "
                         f"or {{run: FILE, by: ...}}: give csv: or run:" + (f", not {', '.join(unknown)}" if unknown else ""))
    root = Path(base_dir) if base_dir else Path.cwd()
    try:
        if "csv" in rep:
            cols = {k + "_col": v for k, v in (rep.get("columns") or {}).items()}
            run = import_csv(root / str(rep["csv"]), where=rep.get("where"), **cols)
        else:
            if rep.get("columns") or rep.get("where"):
                raise ModelError(f"{name}: columns and where belong to csv:, not to a saved measurement run")
            run = MeasurementRun.load(root / str(rep["run"]))
        items = replay_items(run, by=rep.get("by", "record"), components=rep.get("components"))
    except ModelError:
        raise
    except (ProximError, OSError, ValueError, TypeError, KeyError) as e:
        raise ModelError(f"{name}: replay from {rep.get('csv') or rep.get('run')}: {e}") from None
    return {**c, "params": {**c["params"], "replay": items}}


class Model:
    def __init__(self, name: str = "model", description: str = ""):
        self.name = name
        self.description = description
        self.components: dict[str, Component] = {}
        self.connections: list[Connection] = []
        self.resources: dict[str, dict[str, Any]] = {}
        self.levels: dict[str, float] = {}       # name -> the amount it starts at
        self.level_resets: dict[str, float] = {} # name -> the period after which it goes back to its start
        self.level_max: dict[str, float] = {}    # name -> the most it holds; what is added beyond is lost
        self.level_reorder: dict[str, dict] = {} # name -> {at, amount | up_to, lead}: more is ordered when it runs low
        self.level_collect: dict[str, dict] = {} # name -> {at, amount | down_to, lead}: some is taken away when it runs high
        self.library_dirs: list[str] = []
        self.library_base: str | None = None      # where relative library_dirs were resolved from
        self.costs: dict[str, Any] | None = None  # what things cost and items are worth (ANA-7, proxim/costing.py)

    # -- building -----------------------------------------------------------
    def add(self, component: Component) -> Component:
        if not isinstance(component, Component):
            raise ModelError(f"add() expects a Component, got {component!r}")
        if component.name in self.components:
            raise ModelError(f"duplicate component name {component.name!r}")
        if component.name == "resources":
            raise ModelError("'resources' is a reserved name")
        self.components[component.name] = component
        return component

    def remove(self, name: str) -> None:
        if name not in self.components:
            raise ModelError(f"no component named {name!r}")
        del self.components[name]
        self.connections = [c for c in self.connections if c.src != name and c.dst != name]

    def add_resource(self, name: str, kind: str = "counted", capacity: int | None = None, preemptive: bool = False,
                     rate: Any = None, max_users: int | None = None, shifts: list | None = None) -> None:
        if name in self.resources:
            raise ModelError(f"duplicate resource name {name!r}")
        if kind not in RESOURCE_FIELDS:
            raise ModelError(f"unknown resource kind {kind!r}; known: {sorted(RESOURCE_FIELDS)}")
        spec: dict[str, Any] = {"kind": kind}
        if kind == "exclusive":
            spec["capacity"] = 1
        elif kind == "counted":
            spec["capacity"] = int(to_base(capacity if capacity is not None else 1, "count"))
        if kind in ("counted", "exclusive"):
            spec["preemptive"] = bool(preemptive)
            if shifts is not None:      # the hours the resource keeps, written like a Server's shifts
                from .components.availability import Calendar
                Calendar(shifts, spec["capacity"], f"resource {name!r}")
                spec["shifts"] = shifts
        elif shifts is not None:
            raise ModelError(f"resource {name!r}: shifts are for a counted or exclusive resource, not {kind}")
        if kind == "processor_sharing":
            if rate is None:
                raise ModelError(f"resource {name!r}: processor_sharing needs a rate")
            spec["rate"] = to_base(rate, None) if isinstance(rate, str) else float(rate)
            if max_users is not None:
                spec["max_users"] = int(max_users)
        self.resources[name] = spec

    def _resolve(self, spec: str, direction: str) -> tuple[str, str]:
        if not isinstance(spec, str) or not spec:
            raise ModelError(f"invalid port reference {spec!r}")
        if "." in spec:
            comp_name, port = spec.split(".", 1)
        else:
            comp_name, port = spec, None
        comp = self.components.get(comp_name)
        if comp is None:
            raise ModelError(f"unknown component {comp_name!r}")
        names = comp.input_names if direction == "input" else comp.output_names
        if not names:
            raise ModelError(f"{comp_name} ({comp.type_name}) has no {direction} ports")
        if port is None:
            default = "in" if direction == "input" else "out"
            if len(names) == 1:
                port = names[0]
            elif default in names:
                port = default  # several ports, but the conventional one is unambiguous
            else:
                raise ModelError(f"{comp_name} has several {direction} ports {names}; specify one as '{comp_name}.<port>'")
        if port not in names:
            raise ModelError(f"{comp_name} has no {direction} port {port!r}; options: {names}")
        return comp_name, port

    def connect(self, src: str, dst: str, queue: QueueSpec | dict | None = None) -> Connection:
        sc, sp = self._resolve(src, "output")
        dc, dp = self._resolve(dst, "input")
        for c in self.connections:
            if c.src == sc and c.src_port == sp:
                raise ModelError(f"output {sc}.{sp} is already connected to {c.dst}.{c.dst_port}")
        if queue is None:
            q = QueueSpec()
        elif isinstance(queue, QueueSpec):
            q = queue
        else:
            q = QueueSpec.from_dict(queue)
        conn = Connection(sc, sp, dc, dp, q)
        self.connections.append(conn)
        return conn

    def disconnect(self, src: str) -> None:
        sc, sp = self._resolve(src, "output")
        self.connections = [c for c in self.connections if not (c.src == sc and c.src_port == sp)]

    # -- structure ----------------------------------------------------------
    def _flatten(self, comps: dict[str, Component]) -> tuple[dict[str, Component], list[tuple]]:
        """Return all leaf-and-composite components by full name, and all connections at leaf level."""
        flat: dict[str, Component] = {}
        conns: list[tuple] = []

        def walk(comp: Component, full: str):
            flat[full] = comp
            if isinstance(comp, Composite):
                comp.resolve_refs()
                for child in comp.children.values():
                    walk(child, f"{full}.{child.name}")
                for sc, sp, dc, dp, q in comp.internal_connections:
                    conns.append((f"{full}.{sc}", sp, f"{full}.{dc}", dp, q))

        for name, comp in comps.items():
            walk(comp, name)
        for c in self.connections:
            conns.append((c.src, c.src_port, c.dst, c.dst_port, c.queue))
        resolved = []
        for sc, sp, dc, dp, q in conns:
            s_full, s_port = self._leaf(flat, sc, sp, "output")
            d_full, d_port = self._leaf(flat, dc, dp, "input")
            resolved.append((s_full, s_port, d_full, d_port, q))
        return flat, resolved

    @staticmethod
    def _leaf(flat: dict[str, Component], full: str, port: str, direction: str) -> tuple[str, str]:
        comp = flat[full]
        while isinstance(comp, Composite):
            mapping = comp.exposed_inputs if direction == "input" else comp.exposed_outputs
            if port not in mapping:
                raise ModelError(f"{full} has no exposed {direction} port {port!r}")
            child, port = mapping[port]
            full = f"{full}.{child}"
            comp = flat[full]
        return full, port

    def validate(self) -> list[Problem]:
        problems: list[Problem] = []
        try:
            flat, conns = self._flatten(self.components)
        except ModelError as e:
            return [Problem("error", None, str(e))]
        out_connected = {(s, sp) for s, sp, _, _, _ in conns}
        in_connected = {(d, dp) for _, _, d, dp, _ in conns}
        for full, comp in flat.items():
            if isinstance(comp, Composite):
                continue
            for o in comp.output_names:
                if (full, o) not in out_connected and o not in getattr(comp, "optional_outputs", ()):
                    problems.append(Problem("error", full, f"output port {o!r} is not connected; items would be lost"))
            for i in comp.input_names:
                if (full, i) not in in_connected and i not in getattr(comp, "optional_inputs", ()):
                    problems.append(Problem("warning", full, f"input port {i!r} is not connected"))
            if comp.type_name == "Poller" and (full, "flush") in in_connected and (full, "flushed") not in out_connected:
                problems.append(Problem("error", full, "flush is connected, so flushed must be too (where the item that "
                                                       "took the waiting items goes)"))
            for text in (comp.check() if hasattr(comp, "check") else []):
                problems.append(Problem("warning", full, text))
            if comp.type_name == "Pipeline":
                for text in _unmet_whens(comp, flat):
                    problems.append(Problem("warning", full, text))
            if comp.type_name == "FanOut" and comp.values.get("policy") == "by_attr" and comp.values.get("attr"):
                for text in _unrouted_values(comp, flat):
                    problems.append(Problem("warning", full, text))
            res = comp.values.get("resource") if "resource" in comp.param_specs else None
            if res and res not in self.resources:
                problems.append(Problem("error", full, f"references unknown resource {res!r}"))
        problems += self._held_and_level_problems(flat)
        shared = {full: comp.values["resource"] for full, comp in flat.items()
                  if "resource" in comp.param_specs and comp.values.get("resource")}
        for text in costing.check_names(self.costs, flat, self.resources, shared, self.levels):
            problems.append(Problem("error", "costs", text))
        kinds = {str(c.values.get("kind").value if hasattr(c.values.get("kind"), "value") else c.values.get("kind"))
                 for c in flat.values() if "kind" in c.param_specs and c.values.get("kind") is not None}
        kinds |= {str(x["kind"]) for c in flat.values() for x in (getattr(c, "_replay", None) or []) if x.get("kind")}
        kinds |= {str(k) for c in flat.values() for k in (c.raw_values.get("kinds") or {})}
        for text in costing.check_kinds(self.costs, kinds):
            problems.append(Problem("warning", "costs", text))
        for full, comp in flat.items():
            for k in (comp.values.get("urgent_kinds") or []) if comp.type_name == "Poller" else []:
                if str(k) not in kinds:
                    import difflib
                    near = difflib.get_close_matches(str(k), sorted(kinds), n=1)
                    problems.append(Problem("warning", full, f"urgent_kinds names {k!r}, a kind nothing in the model "
                                                             f"makes" + (f"; did you mean {near[0]!r}?" if near else "")))
        # queue spec conflicts on shared input ports
        seen: dict[tuple, QueueSpec] = {}
        for _, _, d, dp, q in conns:
            prev = seen.get((d, dp))
            if prev is not None and prev != q and q != QueueSpec() and prev != QueueSpec():
                problems.append(Problem("warning", d, f"input {dp!r} has conflicting queue specs; the first wins"))
            seen.setdefault((d, dp), q)
        return problems

    def _held_and_level_problems(self, flat: dict) -> list[Problem]:
        """Mistakes with Seize, Release and levels that the model's text alone shows."""
        import difflib
        import re
        out: list[Problem] = []
        seized = {c.values.get("resource") for c in flat.values() if c.type_name == "Seize"}
        released = {c.values.get("resource") for c in flat.values() if c.type_name == "Release"}
        for full, c in flat.items():
            res = c.values.get("resource") if c.type_name in ("Seize", "Release") else None
            if c.type_name == "Release" and res in self.resources and res not in seized \
                    and c.values.get("if_not_held") != "pass":
                out.append(Problem("error", full, f"gives back {res!r}, but no Seize in the model takes it: every item "
                                                  f"would stop the run here. Add a Seize of {res!r} upstream, or "
                                                  f"`if_not_held: pass`"))
            if c.type_name == "Seize" and res in self.resources and res not in released:
                out.append(Problem("warning", full, f"no Release gives {res!r} back, so an item keeps its unit until it "
                                                    f"reaches a Sink"))

            def near(name: str) -> str:
                m = difflib.get_close_matches(name, list(self.levels), n=1)
                return (f"; did you mean {m[0]!r}?" if m else "") + f" (levels: {', '.join(self.levels) or 'none declared'})"

            lv = c.raw_values.get("level") if c.type_name == "Take" else None
            if lv is not None and lv not in self.levels:
                out.append(Problem("error", full, f"takes from {lv!r}, which is not one of the model's levels{near(str(lv))}"))
            elif lv is not None and not any(lv in (x.raw_values.get("add") or {}) or x.raw_values.get("bill_to") == lv
                                            for x in flat.values()) and lv not in self.level_resets \
                    and lv not in self.level_reorder:
                out.append(Problem("warning", full, f"nothing adds to {lv!r} and it never goes back to its start, so once "
                                                    f"its {self.levels[lv]:g} are taken every item waits here for good"))
            if lv is not None and lv in self.levels:
                most = _largest(c.raw_values.get("amount", 1))
                top = self.level_max.get(lv, self.levels[lv] if lv in self.level_resets else None)
                if most is not None and top is not None and most > top:
                    why = (f"holds at most {top:g}" if lv in self.level_max
                           else f"goes back to {top:g} each period")
                    out.append(Problem("error", full, f"an item may need {most:g} of {lv!r}, which {why}: it would "
                                                      f"wait here for good, and so would every item behind it"))
            to = c.raw_values.get("bill_to") if c.type_name == "Pipeline" else None
            if to is not None and to not in self.levels:
                out.append(Problem("error", full, f"bill_to names {to!r}, which is not one of the model's levels{near(str(to))}"))
            elif to is not None and c.values.get("bill_by") is None:
                out.append(Problem("error", full, "bill_to adds a job's billed units to a level, and nothing is billed: "
                                                  "give bill_by, the unit a job's running time is billed in"))
            adds = c.raw_values.get("add")
            for name in (adds if isinstance(adds, dict) else {}):
                if name not in self.levels:
                    out.append(Problem("error", full, f"add names {name!r}, which is not one of the model's levels{near(name)}"))
                elif isinstance(adds[name], str) and isinstance(resolve_attr(adds[name]), str):
                    out.append(Problem("error", full, f"add.{name} is the text {adds[name]!r}, not an amount; for an "
                                                      f"expression write {{expr: \"{adds[name]}\"}}"))

            def texts(v):
                if isinstance(v, str):
                    yield v
                elif isinstance(v, dict):
                    for x in v.values():
                        yield from texts(x)
                elif isinstance(v, (list, tuple)):
                    for x in v:
                        yield from texts(x)

            for text in texts(c.raw_values):
                for name in re.findall(r"(?<![\w.])level\.([A-Za-z_]\w*)", text):
                    if name in self.levels:
                        out.append(Problem("error", full, f"an expression reads level.{name}; a level is read as "
                                                          f"levels.{name}"))
                for name in re.findall(r"\blevels\.([A-Za-z_]\w*)", text):
                    if name not in self.levels and not any(p.component == full and repr(name) in p.message for p in out):
                        out.append(Problem("error", full, f"an expression reads levels.{name}, which is not one of the "
                                                          f"model's levels{near(name)}"))
        return out

    def is_finite(self) -> bool:
        """Every Source hands out a fixed number of items and nothing circulates: the run ends by itself."""
        try:
            flat, conns = self._flatten(self.components)
        except ModelError:
            return False
        sources = [c for c in flat.values() if c.type_name == "Source"]
        if not sources or any(c.values.get("count") is None and (c.values.get("replay") is None or c.values.get("replay_blocks") is not None) for c in sources):
            return False
        nxt: dict[str, set[str]] = {}
        for s, _, d, dp, _ in conns:
            if dp == "done" and flat[d].type_name == "Pipeline":
                continue                        # a step coming home is not sent out again: no loop
            if flat[s].type_name == "FanOut" and flat[s].values.get("policy") == "rules":
                self._ruled_loop = True         # a loop through a rule goes round until the rule lets the item out
                continue
            nxt.setdefault(s, set()).add(d)
        state: dict[str, int] = {}

        def loops(n: str) -> bool:
            state[n] = 1
            for m in nxt.get(n, ()):
                if state.get(m) == 1 or (m not in state and loops(m)):
                    return True
            state[n] = 2
            return False

        return not any(n not in state and loops(n) for n in list(nxt))

    # -- running ------------------------------------------------------------
    def run(self, duration: Any = None, seed: int = 0, warmup: Any = 0.0, items: int | None = None,
            wall_time: float | None = None, predicate=None, log_level: str = "info",
            realtime_factor: float | None = None, max_events: int | None = None,
            log_max_rows: int | None = 1_000_000, on_event=None, on_engine=None, progress=None) -> Results:
        """Run once and collect Results. `on_event(row)` sees every event-log row as it is logged and
        `on_engine(engine)` is called with the engine before the first event: the hooks a live view uses (VIS-7).
        `progress=(after, fn)` calls `fn(engine, elapsed)` once the run has taken `after` seconds of real time; it
        returns when it wants to be called next."""
        problems = self.validate()
        errors = [p for p in problems if p.severity == "error"]
        if errors:
            raise ModelError("model is invalid: " + "; ".join(
                f"{p.component}: {p.message}" if p.component and p.component != "costs" else p.message for p in errors))
        try:
            dur = to_base(duration, "time") if duration is not None else None
            warm = to_base(warmup, "time") if warmup else 0.0
        except UnitError as e:
            raise ModelError(str(e)) from None
        unasked = dur is None and items is None and predicate is None
        to_the_end = unasked and self.is_finite()            # a limit on real time may still cut it short
        if to_the_end and max_events is None and getattr(self, "_ruled_loop", False):
            max_events = 50_000_000                          # a rule that never lets an item out would go on for good
        if unasked and wall_time is None and not to_the_end:
            endless = [n for n, c in self.components.items() if c.type_name == "Source"
                       and c.values.get("count") is None and (c.values.get("replay") is None or c.values.get("replay_blocks") is not None)]
            blocks = [n for n in endless if self.components[n].values.get("replay_blocks") is not None]
            why = (f" ({', '.join(endless)} {'has' if len(endless) == 1 else 'have'} neither)" if endless else "")
            if blocks and len(blocks) == len(endless):
                why = (f" ({', '.join(blocks)} {'replays' if len(blocks) == 1 else 'replay'} blocks of a list at random "
                       f"with replay_blocks, which has no end)")
            raise ModelError("this model never runs out of work, so the run needs an end: a duration (--duration), a "
                             "number of completed items (--items) or a limit on real time (--max-wall). Only a model "
                             f"whose every Source has a `count` or a `replay` list{why}, and no loop, runs to its end "
                             "unasked")
        if dur is not None and warm >= dur:
            raise ModelError("warmup must be shorter than duration")
        t0 = _time.perf_counter()
        engine = Engine(seed=seed, warmup=warm, realtime_factor=realtime_factor, log_level=log_level,
                        max_events=max_events, log_max_rows=log_max_rows)
        if on_event is not None:
            engine.event_log.listeners.append(on_event)
        if on_engine is not None:
            on_engine(engine)
        ctx = SimContext(engine, self.name)
        for name, spec in self.resources.items():
            if spec["kind"] == "processor_sharing":
                ctx.resources[name] = ProcessorSharing(engine, name, spec["rate"], spec.get("max_users"))
            else:
                ctx.resources[name] = CountedResource(engine, name, spec.get("capacity", 1), spec.get("preemptive", False))
                if spec.get("shifts"):
                    from .components.availability import Calendar
                    ctx.resources[name].follow(Calendar(spec["shifts"], spec.get("capacity", 1), f"resource {name!r}"))
        for name, initial in self.levels.items():
            ctx.levels.define(name, initial, engine.now, self.level_resets.get(name), self.level_max.get(name))
        for name, ro in self.level_reorder.items():
            ctx.levels.reorder(name, ro)
        for name, co in self.level_collect.items():
            ctx.levels.collect(name, co)
        fresh = {name: c.clone() for name, c in self.components.items()}
        flat, conns = self._flatten(fresh)
        for full, comp in flat.items():
            comp.bind(engine, ctx, full)
            ctx.components[full] = comp
        for s_full, s_port, d_full, d_port, q in conns:
            src = flat[s_full].out_ports[s_port]
            dst = flat[d_full].in_ports[d_port]
            if dst.queue is None:
                spec = flat[d_full].input_queue_spec(d_port)
                if spec is None and q == QueueSpec():
                    spec = flat[s_full].output_queue_spec(s_port)
                dst.queue = PortQueue(engine, dst.full_name, spec or q)
            dst.connected += 1
            src.target = dst
        for comp in flat.values():
            comp.start()

        def _reset(now):
            for c in flat.values():
                c.reset_statistics(now)
            for r in ctx.resources.values():
                r.reset(now)
            ctx.levels.reset(now)
            ctx.reset(now)

        engine.on_warmup_end(_reset)
        if to_the_end:
            # a fixed batch: over when every Source has handed out its last item and none is left in the model
            # (a timer that keeps ticking, a Poller's say, would otherwise keep the run alive for ever)
            sources = [c for c in flat.values() if c.type_name == "Source"]

            def predicate(_engine):
                return all(s._process.triggered for s in sources) and not any(m.current for m in ctx.wip.values())
        try:
            engine.run(until=dur, items=items, wall_time=wall_time, predicate=predicate, progress=progress)
        finally:
            for comp in flat.values():
                comp.finish()
        if to_the_end and engine.stop_reason.value == "predicate":
            engine.stop_reason = type(engine.stop_reason)("exhausted")
        wall = _time.perf_counter() - t0
        return self._collect(engine, ctx, flat, dur, warm, seed, wall)

    def _collect(self, engine, ctx, flat, dur, warm, seed, wall) -> Results:
        now = engine.now
        measured = max(now - warm, 0.0) if now > warm else now
        components = {full: comp.stats(now) for full, comp in flat.items()}
        resources = {name: r.stats(now) for name, r in ctx.resources.items()}
        items: dict[str, dict] = {}
        kinds = set(ctx.completed) | set(ctx.wip) | set(ctx.left)
        for kind in sorted(kinds):
            n = ctx.completed.get(kind, 0)
            lat = ctx.latency.get(kind, SampleMonitor()).summary()
            items[kind] = {"completed": n, "throughput": (n / measured) if measured > 0 else 0.0, "latency": lat}
            if ctx.left.get(kind):
                items[kind]["left"] = ctx.left[kind]                    # left a Server's queue unserved
            if kind in ctx.waited:
                items[kind]["wait"] = ctx.waited[kind].summary()        # time in queues along the way, per item
        wip = {}
        for kind, m in ctx.wip.items():
            wip[kind] = {"mean": m.time_weighted_mean(now), "max": m.max, "current": m.current,
                         "series": downsample(m.series())}
        total = sum(ctx.completed.values())
        level_stats = ctx.levels.stats(now)
        cost = costing.compute(self.costs, components, resources, items, wip, measured,
                               {kind: m.values for kind, m in ctx.latency.items()}, levels=level_stats)
        try:
            model_dict = self.to_dict()
        except ModelError:
            model_dict = None
        over_time = timeline(ctx.since, now, {k: (ctx.done_at[k], ctx.latency[k].values) for k in ctx.done_at},
                             [m.series() for m in ctx.wip.values()])
        return Results(timeline=over_time, model=self.name, model_dict=model_dict, duration=dur, warmup=warm, seed=seed,
                       stop_reason=engine.stop_reason.value, event_count=engine.event_count, wall_seconds=wall,
                       end_time=now, measured_time=measured, components=components, resources=resources,
                       items=items, wip=wip, throughput=(total / measured) if measured > 0 else 0.0,
                       event_log=engine.event_log, last_completion=ctx.last_completion,
                       random_streams=engine.streams.drawn(), cost=cost, levels=level_stats)

    # -- serialization (CMP-8) -----------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name}
        if self.description:
            d["description"] = self.description
        if self.library_dirs:
            d["library"] = list(self.library_dirs)
        if self.resources:
            d["resources"] = copy.deepcopy(self.resources)
        if self.levels:
            d["levels"] = {name: ({"start": v, **({"reset_every": f"{self.level_resets[name]:g} s"} if name in self.level_resets else {}),
                                   **({"max": self.level_max[name]} if name in self.level_max else {}),
                                   **({"reorder": dict(self.level_reorder[name])} if name in self.level_reorder else {}),
                                   **({"collect": dict(self.level_collect[name])} if name in self.level_collect else {})}
                                  if name in self.level_resets or name in self.level_max or name in self.level_reorder
                                  or name in self.level_collect else v)
                           for name, v in self.levels.items()}
        d["components"] = [c.to_dict() for c in self.components.values()]
        d["connections"] = [c.to_dict() for c in self.connections]
        if self.costs:
            d["costs"] = copy.deepcopy(self.costs)
        return d

    @classmethod
    def from_dict(cls, d: dict, base_dir: str | None = None) -> "Model":
        if not isinstance(d, dict):
            raise ModelError("model definition must be a mapping")
        unknown = [k for k in d if k not in MODEL_KEYS]
        if unknown:
            import difflib
            near = difflib.get_close_matches(str(unknown[0]), MODEL_KEYS, n=1)
            raise ModelError(f"unknown section {unknown[0]!r} in the model" + (f"; did you mean {near[0]!r}?" if near else "")
                             + f" (a model has {', '.join(MODEL_KEYS)})")
        m = cls(d.get("name", "model"), d.get("description", ""))
        dirs = d.get("library") or []
        if not isinstance(dirs, list):
            raise ModelError("'library' must be a list of directories")
        m.library_dirs = [str(x) for x in dirs]
        m.library_base = str(Path(base_dir).resolve()) if base_dir else None
        if dirs:
            from .specs import default_library, Library, set_default_library
            root = Path(base_dir) if base_dir else Path.cwd()
            resolved = [(root / x).resolve() for x in m.library_dirs]
            lib = default_library()
            missing = [p for p in resolved if p not in lib.dirs]
            if missing:
                set_default_library(Library(user_dir=lib.user_dir, extra_dirs=[*(d_ for d_ in lib.dirs if d_ != BUILTIN_DIR
                                                                                 and d_ != lib.user_dir), *missing]))
        for name, spec in (d.get("resources") or {}).items():
            spec = dict(spec)
            kind = spec.pop("kind", "counted")
            m.add_resource(name, kind=kind, **spec)
        m.levels, m.level_resets, m.level_max, m.level_reorder, m.level_collect = _read_levels(d.get("levels"))
        m.costs = costing.read(d.get("costs"))
        for c in d.get("components") or []:
            m.add(component_from_dict(_replay_from_file(c, base_dir)))
        for c in d.get("connections") or []:
            if "from" not in c or "to" not in c:
                raise ModelError(f"connection needs 'from' and 'to': {c!r}")
            m.connect(c["from"], c["to"], QueueSpec.from_dict(c.get("queue")))
        return m

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False, default_flow_style=None)

    @classmethod
    def from_yaml(cls, text: str, base_dir: str | None = None) -> "Model":
        try:
            data = yamlio.load(text)
        except yaml.YAMLError as e:
            raise ModelError(f"invalid YAML: {e}") from None
        return cls.from_dict(data, base_dir=base_dir)

    def save(self, path: str) -> None:
        """Write the model as YAML; relative `library:` directories are rewritten relative to the new file."""
        d = self.to_dict()
        if self.library_dirs and self.library_base:
            import os
            new_dir = Path(path).resolve().parent
            d["library"] = [x if os.path.isabs(x) else os.path.relpath(Path(self.library_base) / x, new_dir)
                            for x in self.library_dirs]
        with open(path, "w", encoding="utf-8") as f:
            f.write(yaml.safe_dump(d, sort_keys=False, default_flow_style=None))

    @classmethod
    def load(cls, path: str) -> "Model":
        """Load a model file; `library:` directories in it are resolved relative to the file."""
        with open(path, encoding="utf-8") as f:
            return cls.from_yaml(f.read(), base_dir=str(Path(path).resolve().parent))

    # -- overrides and parameter listing ------------------------------------
    def with_overrides(self, overrides: dict[str, Any]) -> "Model":
        d = copy.deepcopy(self.to_dict())   # to_dict shares nested lists (pipeline steps) with the live model
        priced = False
        for path, value in (overrides or {}).items():
            parts = path.split(".")
            if parts[0] == "cost" and "cost" not in {c.get("name") for c in d["components"]}:
                raise ModelError(f"override {path!r}: the section is costs, as in costs.{'.'.join(parts[1:])}")
            if parts[0] == "costs" and "costs" not in {c.get("name") for c in d["components"]}:
                d["costs"] = costing.set_path(d.get("costs"), parts[1:], value) or {}
                priced = True
                continue
            if parts[0] == "levels" and "levels" not in {c.get("name") for c in d["components"]}:
                if len(parts) < 2 or parts[1] not in (d.get("levels") or {}):
                    raise ModelError(f"override {path!r}: unknown level; the model's levels are "
                                     f"{sorted(d.get('levels') or {}) or 'none'}")
                was = d["levels"][parts[1]]
                if len(parts) > 2:              # one figure of it: levels.milk.max, levels.milk.reorder.at
                    was = dict(was) if isinstance(was, dict) else {"start": was}
                    if len(parts) == 3 and parts[2] in ("start", "max", "reset_every", "reorder", "collect"):
                        was[parts[2]] = value
                    elif len(parts) == 4 and parts[2] == "reorder" and parts[3] in REORDER_KEYS:
                        if not isinstance(was.get("reorder"), dict):
                            raise ModelError(f"override {path!r}: {parts[1]!r} has no reorder rule to change; give "
                                             f"the whole of it, levels.{parts[1]}.reorder={{at: .., amount: .., lead: ..}}")
                        other = {"amount": "up_to", "up_to": "amount"}.get(parts[3])
                        was["reorder"] = {k: x for k, x in was["reorder"].items() if k != other} | {parts[3]: value}
                    elif len(parts) == 4 and parts[2] == "collect" and parts[3] in COLLECT_KEYS:
                        if not isinstance(was.get("collect"), dict):
                            raise ModelError(f"override {path!r}: {parts[1]!r} has no collect rule to change; give "
                                             f"the whole of it, levels.{parts[1]}.collect={{at: .., down_to: .., lead: ..}}")
                        other = {"amount": "down_to", "down_to": "amount"}.get(parts[3])
                        was["collect"] = {k: x for k, x in was["collect"].items() if k != other} | {parts[3]: value}
                    else:
                        raise ModelError(f"override {path!r}: a level's figures are levels.{parts[1]} (the amount it "
                                         f"starts at), .max, .reset_every, and .reorder.at, .reorder.amount, "
                                         f".reorder.up_to, .reorder.lead, and .collect.at, .collect.amount, .collect.down_to, "
                                         f".collect.lead")
                    d["levels"] = {**d["levels"], parts[1]: was}
                    continue
                start = read_levels({parts[1]: value})[parts[1]]     # the amount it starts at; its period stays
                d["levels"] = {**d["levels"], parts[1]: {**was, "start": start} if isinstance(was, dict) else start}
                continue
            if parts[0] == "resources":
                if len(parts) != 3 or parts[1] not in (d.get("resources") or {}):
                    raise ModelError(f"override {path!r}: unknown resource")
                res = d["resources"][parts[1]]
                allowed = set(RESOURCE_FIELDS[res["kind"]])
                if parts[2] not in allowed:
                    raise ModelError(f"override {path!r}: resource field must be one of {sorted(allowed)}")
                res[parts[2]] = value
                continue
            if isinstance(value, dict) and (
                    "type" in value or {"command", "url", "python", "device"} & set(value)):
                # swap the component for another implementation; its connections stay (SIL-4)
                comp = self._find_component_dict(d["components"], parts, path)
                self._swap_component(comp, value, path, d["connections"] if len(parts) == 1 else None)
                continue
            if len(parts) < 2:
                raise ModelError(f"override {path!r}: expected '<component>.<param>'")
            if len(parts) >= 4 and parts[-3] in ("shifts", "hours") and parts[-2].isdigit():
                # one window of a calendar: machines.shifts.0.to = 23:00
                comp = self._find_component_dict(d["components"], parts[:-3], path)
                windows = [dict(w) for w in (comp.get("params") or {}).get(parts[-3]) or []]
                i = int(parts[-2])
                if i >= len(windows):
                    raise ModelError(f"override {path!r}: {parts[-4]} has {len(windows)} window(s) in {parts[-3]}, "
                                     f"numbered from 0")
                if value is None:
                    windows[i].pop(parts[-1], None)
                else:
                    windows[i][parts[-1]] = value
                comp.setdefault("params", {})[parts[-3]] = windows
                continue
            if len(parts) >= 4 and parts[-3] == "steps":
                comp = self._find_component_dict(d["components"], parts[:-3], path)
                self._override_step(comp, parts[-2], parts[-1], value, path)
                continue
            if len(parts) >= 3:                 # a key inside a parameter that is a mapping: limit.amount.weights
                holder, at = None, 0
                for cut in range(len(parts) - 2, 0, -1):
                    try:
                        holder = self._find_component_dict(d["components"], parts[:cut], path)
                    except ModelError:
                        continue
                    if parts[cut] in self._allowed_params(holder):
                        at = cut
                        break
                    holder = None
                if holder is not None:
                    node, key = holder.setdefault("params", {}), parts[at]
                    for i in range(at + 1, len(parts)):
                        if not isinstance(node.get(key), dict):
                            raise ModelError(f"override {path!r}: {'.'.join(parts[:i])} is {node.get(key)!r}, which "
                                             f"has no {parts[i]!r} to change; give the whole value, "
                                             f"{'.'.join(parts[:i])}=...")
                        node[key] = dict(node[key])
                        node, key = node[key], parts[i]
                    node[key] = value
                    continue
            comp = self._find_component_dict(d["components"], parts[:-1], path)
            param = parts[-1]
            allowed_params = self._allowed_params(comp)
            if param not in allowed_params:
                raise ModelError(f"override {path!r}: unknown parameter {param!r}; known: {sorted(allowed_params)}")
            params = comp.setdefault("params", {})
            if value is None:
                # unset: back to the type's default. A component built from a spec keeps an explicit
                # null so the spec's own value is overridden too.
                if comp.get("spec"):
                    params[param] = None
                else:
                    params.pop(param, None)
                continue
            if isinstance(value, dict) and set(value) == {"scale"}:
                existing = params.get(param, allowed_params[param])
                if existing is None:
                    raise ModelError(f"override {path!r}: cannot scale a parameter with no value")
                if isinstance(existing, dict) and existing.get("dist") == "scaled":
                    existing = dict(existing)
                    existing["factor"] = existing["factor"] * float(value["scale"])
                    params[param] = existing
                elif isinstance(existing, dict) and "expr" in existing:
                    # An expression is scaled by wrapping its source, so it stays an expression.
                    params[param] = {"expr": f"({existing['expr']}) * {float(value['scale'])!r}"}
                else:
                    params[param] = {"dist": "scaled", "base": existing, "factor": float(value["scale"])}
            else:
                params[param] = value
        m = Model.from_dict(d)
        if priced:
            bad = [p.message for p in m.validate() if p.component == "costs" and p.severity == "error"]
            if bad:
                raise ModelError("; ".join(bad))
        return m

    @staticmethod
    def _swap_component(comp: dict, replacement: dict, full: str, connections: list[dict] | None) -> None:
        """Replace a component's type and parameters in place, keeping its name and connections.

        `replacement` is `{type: ..., params: {...}}`, or a shorthand `{command|url|python|device: ...}` that
        means an ExternalCall with those parameters (a real implementation standing in for the model).
        An ExternalCall inherits the original's `resource` and its `capacity` (as `concurrency`) unless
        the replacement sets them, so the system around the real code stays the modelled one. The
        connections the component takes part in must fit the replacement's ports, and a replacement
        with an input must have one connected (swapping a Source for real code would never run it).
        """
        rep = dict(replacement)
        if "type" not in rep:
            rep = {"type": "ExternalCall", "params": rep}
        if not registry.has(rep["type"]):
            raise ModelError(f"override {full!r}: unknown component type {rep['type']!r}; known: {registry.type_names()}")
        rep["params"] = dict(rep.get("params") or {})
        old_params = dict(comp.get("params") or {})
        if rep["type"] == "ExternalCall":
            if old_params.get("resource") is not None and "resource" not in rep["params"]:
                rep["params"]["resource"] = old_params["resource"]
            if old_params.get("capacity") is not None and "concurrency" not in rep["params"]:
                rep["params"]["concurrency"] = old_params["capacity"]
        name = comp["name"]
        if connections is not None:
            cls = registry.get(rep["type"], rep.get("fidelity"))
            if cls.type_name != "Composite":
                ins, outs = set(cls.inputs), set(cls.outputs)
                used_in, used_out = set(), set()
                for c in connections:
                    src, _, sp = str(c["from"]).partition(".")
                    dst, _, dp = str(c["to"]).partition(".")
                    if src == name:
                        used_out.add(sp or "out")
                    if dst == name:
                        used_in.add(dp or "in")
                    if src == name and (sp or "out") not in outs:
                        raise ModelError(f"override {full!r}: {name!r} sends through port {sp or 'out'!r}, which "
                                         f"{rep['type']} does not have (outputs: {sorted(outs)})")
                    if dst == name and (dp or "in") not in ins:
                        raise ModelError(f"override {full!r}: {name!r} receives on port {dp or 'in'!r}, which "
                                         f"{rep['type']} does not have (inputs: {sorted(ins)})")
                if ins and not used_in:
                    raise ModelError(f"override {full!r}: nothing feeds {name!r} (it was a {comp.get('type')}), "
                                     f"so a {rep['type']} there would never run; swap a component that receives items")
        comp.clear()
        comp.update(rep)
        comp["name"] = name

    def swap(self, component: str, replacement: dict) -> "Model":
        """A copy of the model with `component` replaced by `replacement` (see `_swap_component`)."""
        return self.with_overrides({component: replacement})

    @staticmethod
    def _override_step(comp: dict, step_name: str, field: str, value: Any, full: str) -> None:
        """Override `<pipeline>.steps.<step>.<duration|failure>` in a Pipeline's step list."""
        steps = (comp.get("params") or {}).get("steps")
        if comp.get("type") != "Pipeline" or not isinstance(steps, list):
            raise ModelError(f"override {full!r}: {comp.get('name')!r} is not a Pipeline with steps")
        step = next((st for st in steps if isinstance(st, dict) and st.get("name") == step_name), None)
        if step is None:
            raise ModelError(f"override {full!r}: unknown step {step_name!r}; steps: {[st.get('name') for st in steps]}")
        if field in ("skip", "chance"):
            step[field] = value
            return
        if field not in ("duration", "failure"):
            raise ModelError(f"override {full!r}: a step takes 'duration', 'failure', 'chance' or 'skip' (skip=true switches "
                             f"the step off), not {field!r}")
        if value is None:
            step.pop(field, None)
            return
        if isinstance(value, dict) and set(value) == {"scale"}:
            existing = step.get(field)
            if existing is None and step.get("spec"):
                from .specs import default_library
                existing = default_library().resolve(step["spec"]).params.get(field)
            if existing is None:
                raise ModelError(f"override {full!r}: cannot scale a step {field} with no value")
            if isinstance(existing, dict) and existing.get("dist") == "scaled":
                step[field] = {**existing, "factor": existing["factor"] * float(value["scale"])}
            elif isinstance(existing, dict) and "expr" in existing:
                step[field] = {"expr": f"({existing['expr']}) * {float(value['scale'])!r}"}
            elif field == "failure":
                step[field] = min(1.0, float(existing) * float(value["scale"]))
            else:
                step[field] = {"dist": "scaled", "base": existing, "factor": float(value["scale"])}
        else:
            step[field] = value

    @staticmethod
    def _find_component_dict(components: list[dict], path: list[str], full: str) -> dict:
        cur_list = components
        comp = None

        def hint(name: str) -> str:
            return f"; components are {', '.join(str(c.get('name')) for c in components[:12])}" \
                   f"{' ...' if len(components) > 12 else ''}. A shared resource is resources.<name>.<setting> " \
                   f"(e.g. resources.{name}.capacity) and a level is levels.<name>"

        for i, name in enumerate(path):
            comp = next((c for c in cur_list if c.get("name") == name), None)
            if comp is None:
                raise ModelError(f"override {full!r}: unknown component {'.'.join(path[:i + 1])!r}" + hint(name))
            if i < len(path) - 1:
                if "components" not in comp:
                    raise ModelError(f"override {full!r}: {name!r} has no addressable children")
                cur_list = comp["components"]
        return comp

    @staticmethod
    def _allowed_params(comp: dict) -> dict[str, Any]:
        """Parameter names a component accepts, mapped to their current base value (default or spec value)."""
        if comp.get("type") == "Composite":
            return {k: v.get("default") for k, v in (comp.get("param_specs") or {}).items()}
        if comp.get("spec"):
            from .specs import default_library, SpecError
            try:
                spec = default_library().resolve(comp["spec"])
            except SpecError as e:
                raise ModelError(str(e)) from None
            type_name = spec.type
            spec_params = spec.params_for(comp.get("fidelity") or spec.fidelity)
        else:
            type_name = comp["type"]
            spec_params = {}
        desc = registry.describe(type_name, comp.get("fidelity"))
        allowed = {k: v.get("default") for k, v in desc["params"].items()}
        allowed.update(spec_params)
        for k in (comp.get("extra_params") or {}):
            allowed[k] = comp["extra_params"][k]
        return allowed

    def parameters(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, comp in self.components.items():
            out.extend(comp.parameters(name))
        for name, spec in self.resources.items():
            for field, dim in RESOURCE_FIELDS[spec["kind"]].items():
                if field in spec:
                    out.append({"path": f"resources.{name}.{field}", "component": f"resources.{name}", "param": field,
                                "type": f"resource:{spec['kind']}", "dimension": dim, "kind": "quantity",
                                "value": spec[field], "default": None, "description": ""})
        for name, value in self.levels.items():
            out.append({"path": f"levels.{name}", "component": "levels", "param": name, "type": "level",
                        "dimension": "dimensionless", "kind": "quantity", "value": value, "default": None,
                        "description": "the amount this level starts at"})
            for k, v in (self.level_reorder.get(name) or {}).items():
                if k != "lead":
                    out.append({"path": f"levels.{name}.reorder.{k}", "component": "levels", "param": f"{name}.reorder.{k}",
                                "type": "level", "dimension": "dimensionless", "kind": "quantity", "value": v,
                                "default": None,
                                "description": {"at": "more is ordered when the level and what is on its way are at or below this",
                                                "amount": "how much each order is",
                                                "up_to": "an order brings the level and what is on its way to this"}[k]})
            for k, v in (self.level_collect.get(name) or {}).items():
                if k != "lead":
                    out.append({"path": f"levels.{name}.collect.{k}", "component": "levels", "param": f"{name}.collect.{k}",
                                "type": "level", "dimension": "dimensionless", "kind": "quantity", "value": v,
                                "default": None,
                                "description": {"at": "some is taken away when the level, less what is already to go, is at or above this",
                                                "amount": "how much each collection takes",
                                                "down_to": "a collection leaves this much"}[k]})
        return out

    def __repr__(self) -> str:
        return f"Model({self.name!r}, {len(self.components)} components, {len(self.connections)} connections)"
