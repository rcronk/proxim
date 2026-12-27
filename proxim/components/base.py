"""Component model core (CMP-1, CMP-3, CMP-4): items, parameters, ports, queues, registry."""
from __future__ import annotations

import heapq
import inspect
from collections import deque
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, ClassVar

import numpy as np

from ..distributions import Distribution, Constant, from_spec, DistributionError
from ..errors import ModelError
from ..expr import Expression, ExpressionError
from ..monitors import LevelMonitor, SampleMonitor
from ..units import UnitError, parse_quantity


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

class Item:
    """The thing that flows: a job, request, packet, box."""

    __slots__ = ("id", "kind", "created", "completed_at", "priority", "size", "work", "attrs",
                 "history", "parent", "children", "meta")

    def __init__(self, id: int, kind: str = "item", created: float = 0.0, priority: float = 0.0,
                 size: float = 0.0, work: float | None = None, attrs: dict | None = None,
                 parent: "Item | None" = None):
        self.id = id
        self.kind = kind
        self.created = created
        self.completed_at: float | None = None
        self.priority = priority
        self.size = size
        self.work = work
        self.attrs: dict[str, Any] = attrs if attrs is not None else {}
        self.history: list[list] = []  # [component, enter, exit]
        self.parent = parent
        self.children: list[Item] = []
        self.meta: dict[str, Any] = {}

    @property
    def count(self) -> int:
        """How many items this is: the members of a batch, 1 otherwise."""
        return len(self.children) or 1

    def enter(self, component: str, now: float) -> None:
        self.history.append([component, now, None])

    def exit(self, now: float) -> None:
        if self.history and self.history[-1][2] is None:
            self.history[-1][2] = now

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "created": self.created, "completed_at": self.completed_at,
            "priority": self.priority, "size": self.size, "work": self.work, "attrs": dict(self.attrs),
            "history": [{"component": c, "enter": e, "exit": x} for c, e, x in self.history],
            "parent": self.parent.id if self.parent is not None else None,
            "children": [c.id for c in self.children],
            "meta": {k: v for k, v in self.meta.items() if not k.startswith("_")},
        }

    def __repr__(self) -> str:
        return f"Item({self.id}, {self.kind!r})"


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------

PARAM_KINDS = ("quantity", "string", "bool", "list", "dict", "name", "callable", "any")


@dataclass
class Param:
    """Declares a component parameter.

    dimension: "time", "data", "count", "dimensionless", "data_rate", "rate", or None (any).
    kind: how the value is interpreted; "quantity" values may be numbers, unit strings,
    distribution specs, expressions or callables.
    """
    dimension: str | None = None
    default: Any = None
    description: str = ""
    kind: str = "quantity"
    required: bool = False
    choices: list | None = None

    def __post_init__(self):
        if self.kind not in PARAM_KINDS:
            raise ValueError(f"unknown param kind {self.kind!r}")

    def describe(self) -> dict[str, Any]:
        d = {"dimension": self.dimension, "kind": self.kind, "default": _jsonable(self.default),
             "description": self.description, "required": self.required}
        if self.choices:
            d["choices"] = list(self.choices)
        return d


class ParamRef:
    """A reference to an enclosing composite's parameter: "$name"."""

    def __init__(self, name: str):
        self.name = name

    def __repr__(self):
        return f"ParamRef({self.name!r})"

    def __eq__(self, other):
        return isinstance(other, ParamRef) and other.name == self.name


def _jsonable(v):
    if isinstance(v, Distribution):
        return spec_value(v)
    if isinstance(v, Expression):
        return {"expr": v.source}
    if callable(v):
        return "<callable>"
    return v


def resolve_value(param: Param, raw: Any, owner: str, name: str) -> Any:
    """Turn a raw parameter value into its runtime form (Distribution, Expression, ...)."""
    if raw is None:
        if param.required:
            raise ModelError(f"{owner}: parameter {name!r} is required")
        return None
    if isinstance(raw, str) and raw.startswith("$"):
        return ParamRef(raw[1:])
    if param.kind == "quantity":
        if isinstance(raw, (Distribution, Expression)) or callable(raw):
            return raw
        if isinstance(raw, bool):
            raise ModelError(f"{owner}.{name}: expected a quantity, got a boolean")
        if isinstance(raw, dict):
            if "expr" in raw:
                try:
                    return Expression(raw["expr"])
                except ExpressionError as e:
                    raise ModelError(f"{owner}.{name}: {e}") from None
            if "dist" in raw:
                try:
                    return from_spec(raw, param.dimension)
                except DistributionError as e:
                    raise ModelError(f"{owner}.{name}: {e}") from None
            raise ModelError(f"{owner}.{name}: a dict value needs 'dist' or 'expr'")
        if isinstance(raw, (int, float, str)):
            try:
                return from_spec(raw, param.dimension)
            except DistributionError as e:
                raise ModelError(f"{owner}.{name}: {e}") from None
        raise ModelError(f"{owner}.{name}: cannot interpret {raw!r} as a quantity")
    if param.kind == "string":
        if not isinstance(raw, str):
            raise ModelError(f"{owner}.{name}: expected a string, got {raw!r}"
                             + (" (YAML reads a bare yes, no, on, off, true or false as true or false: put the "
                                "name in quotes, or choose another)" if isinstance(raw, bool) else ""))
        if param.choices and raw not in param.choices:
            raise ModelError(f"{owner}.{name}: must be one of {param.choices}, got {raw!r}")
        return raw
    if param.kind == "bool":
        if not isinstance(raw, bool):
            raise ModelError(f"{owner}.{name}: expected true/false, got {raw!r}")
        return raw
    if param.kind == "list":
        if not isinstance(raw, (list, tuple)):
            raise ModelError(f"{owner}.{name}: expected a list, got {raw!r}")
        return list(raw)
    if param.kind == "dict":
        if not isinstance(raw, dict):
            raise ModelError(f"{owner}.{name}: expected a mapping, got {raw!r}")
        return dict(raw)
    if param.kind == "name":
        if not isinstance(raw, str):
            raise ModelError(f"{owner}.{name}: expected a name, got {raw!r}")
        return raw
    if param.kind == "callable":
        if not callable(raw):
            raise ModelError(f"{owner}.{name}: expected a callable, got {raw!r}")
        return raw
    return raw


def spec_value(v: Any) -> Any:
    """Serializable form of a resolved value."""
    if isinstance(v, Constant):
        return v.value
    if isinstance(v, Distribution):
        return v.to_spec()
    if isinstance(v, Expression):
        return {"expr": v.source}
    if isinstance(v, ParamRef):
        return "$" + v.name
    if callable(v):
        raise ModelError("a callable parameter cannot be serialized")
    return v


def resolve_attr(raw: Any) -> Any:
    """Resolve a free-form attribute value (Source.attrs, Pipeline step attrs)."""
    if isinstance(raw, (Distribution, Expression)) or callable(raw):
        return raw
    if isinstance(raw, bool) or raw is None:
        return raw
    if isinstance(raw, (int, float)):
        return Constant(float(raw))
    if isinstance(raw, dict):
        if "expr" in raw:
            return Expression(raw["expr"])
        if "dist" in raw:
            return from_spec(raw, None)
        return raw
    if isinstance(raw, str):
        try:
            return Constant(parse_quantity(raw).value)
        except UnitError:
            return raw
    return raw


# ---------------------------------------------------------------------------
# Queues on input ports (CMP-4)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QueueSpec:
    capacity: int | None = None
    discipline: str = "fifo"
    on_full: str = "block"

    def __post_init__(self):
        if self.discipline not in ("fifo", "lifo", "priority", "random"):
            raise ModelError(f"unknown queue discipline {self.discipline!r}")
        if self.on_full not in ("block", "drop"):
            raise ModelError(f"on_full must be 'block' or 'drop', got {self.on_full!r}")
        if self.capacity is not None and self.capacity < 1:
            raise ModelError("queue capacity must be >= 1")

    def to_dict(self) -> dict:
        d: dict[str, Any] = {}
        if self.capacity is not None:
            d["capacity"] = self.capacity
        if self.discipline != "fifo":
            d["discipline"] = self.discipline
        if self.on_full != "block":
            d["on_full"] = self.on_full
        return d

    @classmethod
    def from_dict(cls, d: dict | None) -> "QueueSpec":
        if not d:
            return cls()
        cap = d.get("capacity")
        return cls(capacity=int(cap) if cap is not None else None, discipline=d.get("discipline", "fifo"),
                   on_full=d.get("on_full", "block"))


class Withdrawal:
    """Carried by an item that may be called back (`item.meta["withdraw"]`): a step of a job that a newer job can
    replace. `event` fires when it is called back; `queue` is the queue it waits in, if it waits in one."""
    __slots__ = ("event", "queue")

    def __init__(self, event):
        self.event = event
        self.queue = None

    @property
    def gone(self) -> bool:
        return self.event.triggered


class PortQueue:
    """Buffer between connected components with FIFO/LIFO/priority/random disciplines."""

    def __init__(self, engine, name: str, spec: QueueSpec):
        self.engine = engine
        self.name = name
        self.spec = spec
        self._seq = 0
        self._items: Any = deque() if spec.discipline == "fifo" else []
        self._getters: deque = deque()
        self._putters: deque = deque()
        self._choosing = False
        self._rng = engine.rng(name + ".queue") if spec.discipline == "random" else None
        self.on_enter = None        # fn(item): called as an item joins the queue (a Server timing its patience)
        self.length = LevelMonitor(engine.now)
        self.wait = SampleMonitor()
        self.dropped = 0
        self.accepted = 0

    def __len__(self) -> int:
        return len(self._items)

    def _push(self, item: Item) -> None:
        now = self.engine.now
        self._seq += 1
        if self.spec.discipline == "priority":
            heapq.heappush(self._items, (item.priority, self._seq, now, item))
        else:
            self._items.append((now, item))
        self.length.increment(now)
        w = item.meta.get("withdraw")
        if w is not None:
            w.queue = self
        if self.on_enter is not None:
            self.on_enter(item)

    def _pop(self) -> tuple[float, Item]:
        d = self.spec.discipline
        if d == "fifo":
            entered, item = self._items.popleft()
        elif d == "lifo":
            entered, item = self._items.pop()
        elif d == "priority":
            _, _, entered, item = heapq.heappop(self._items)
        else:
            idx = int(self._rng.integers(0, len(self._items)))
            entered, item = self._items.pop(idx)
        self.length.decrement(self.engine.now)
        return entered, item

    def put(self, item: Item):
        evt = self.engine.event()
        now = self.engine.now
        if self._getters and not self._items and self.spec.discipline == "fifo":
            getter = self._getters.popleft()
            self.accepted += 1
            self.wait.add(0.0)
            getter.succeed(item)
            evt.succeed()
            return evt
        if self._getters and self.spec.discipline != "fifo":
            self._choose_later()
        if self.spec.capacity is not None and len(self._items) >= self.spec.capacity:
            if self.spec.on_full == "drop":
                self.dropped += 1
                self.engine.log("debug", self.name, "drop", item.id)
                evt.succeed(False)
                return evt
            self._putters.append((evt, item))
            return evt
        self.accepted += 1
        self._push(item)
        evt.succeed()
        return evt

    def _choose_later(self) -> None:
        # the discipline chooses among the items present: let every arrival of this instant land first (a batch
        # released at once, a rush job beside a normal one), then choose
        if not self._choosing:
            self._choosing = True
            pick = self.engine.event()
            pick._ok = True
            pick._value = None
            pick.callbacks.append(self._choose)
            self.engine._env.schedule(pick, 2, 0.0)          # after the instant's ordinary events

    def _choose(self, _evt) -> None:
        self._choosing = False
        while self._getters and self._items:
            entered, item = self._pop()
            self.wait.add(self.engine.now - entered)
            self._getters.popleft().succeed(item)
            if self._putters:
                pevt, pitem = self._putters.popleft()
                self.accepted += 1
                self._push(pitem)
                pevt.succeed()

    def get(self):
        evt = self.engine.event()
        if self.spec.discipline != "fifo":
            self._getters.append(evt)
            if self._items:
                self._choose_later()
            return evt
        if self._items:
            entered, item = self._pop()
            self.wait.add(self.engine.now - entered)
            evt.succeed(item)
            if self._putters:
                pevt, pitem = self._putters.popleft()
                self.accepted += 1
                self._push(pitem)
                pevt.succeed()
            return evt
        self._getters.append(evt)
        return evt

    def waiting(self) -> list[Item]:
        """The items in the queue, in no particular order."""
        return [entry[-1] for entry in self._items]

    def ahead_of(self, item: Item) -> int | None:
        """How many waiting items joined before this one; None if it is no longer waiting."""
        if self.spec.discipline == "priority":
            mine = next((e[1] for e in self._items if e[-1] is item), None)
            return None if mine is None else sum(1 for e in self._items if e[1] < mine)
        for i, entry in enumerate(self._items):
            if entry[-1] is item:
                return i
        return None

    def remove(self, item: Item) -> float | None:
        """Take a waiting item out of the queue (it gives up). Returns how long it waited, or None if it has gone."""
        for i, entry in enumerate(self._items):
            if entry[-1] is item:
                entered = entry[-2]
                del self._items[i]
                if self.spec.discipline == "priority":
                    heapq.heapify(self._items)
                self.length.decrement(self.engine.now)
                if self._putters:                       # room for one that was held back by a full queue
                    pevt, pitem = self._putters.popleft()
                    self.accepted += 1
                    self._push(pitem)
                    pevt.succeed()
                return self.engine.now - entered
        return None

    def cancel(self, evt) -> None:
        """Withdraw a get() that has not been given an item (the receiver can no longer take one)."""
        try:
            self._getters.remove(evt)
        except ValueError:
            pass

    def reset(self, now: float) -> None:
        self.length.reset(now)
        self.wait.reset()
        self.dropped = 0
        self.accepted = 0

    def stats(self, now: float) -> dict:
        return {"length": self.length.summary(now), "wait": self.wait.summary(), "dropped": self.dropped,
                "accepted": self.accepted, "capacity": self.spec.capacity, "discipline": self.spec.discipline}


class InputPort:
    def __init__(self, component: "Component", name: str):
        self.component = component
        self.name = name
        self.queue: PortQueue | None = None
        self.connected = 0

    @property
    def full_name(self) -> str:
        return f"{self.component.full_name}.{self.name}"


class OutputPort:
    def __init__(self, component: "Component", name: str):
        self.component = component
        self.name = name
        self.target: InputPort | None = None
        self.blocked_time = 0.0

    @property
    def full_name(self) -> str:
        return f"{self.component.full_name}.{self.name}"


# ---------------------------------------------------------------------------
# Registry (CMP-3 fidelity variants)
# ---------------------------------------------------------------------------

class Registry:
    def __init__(self):
        self._types: dict[tuple[str, str], type] = {}

    def register(self, cls: type) -> type:
        name = getattr(cls, "type_name", None) or cls.__name__
        cls.type_name = name
        fidelity = getattr(cls, "fidelity", "statistical")
        self._types[(name, fidelity)] = cls
        return cls

    def unregister(self, name: str, fidelity: str | None = None) -> None:
        for key in [k for k in self._types if k[0] == name and (fidelity is None or k[1] == fidelity)]:
            del self._types[key]

    def get(self, name: str, fidelity: str | None = None) -> type:
        fid = fidelity or "statistical"
        cls = self._types.get((name, fid))
        if cls is None:
            available = self.fidelities(name)
            if not available:
                raise ModelError(f"unknown component type {name!r}; known: {sorted(self.type_names())}")
            if fidelity is None and len(available) == 1:
                return self._types[(name, available[0])]
            raise ModelError(f"component type {name!r} has no fidelity {fid!r}; available: {available}")
        return cls

    def has(self, name: str) -> bool:
        return any(k[0] == name for k in self._types)

    def fidelities(self, name: str) -> list[str]:
        return [k[1] for k in self._types if k[0] == name]

    def type_names(self) -> list[str]:
        return sorted({k[0] for k in self._types})

    def describe(self, name: str, fidelity: str | None = None) -> dict[str, Any]:
        cls = self.get(name, fidelity)
        return describe_class(cls)

    def list_types(self) -> list[dict[str, Any]]:
        return [describe_class(cls) for (_, _), cls in sorted(self._types.items())]

    def register_composite_type(self, name: str, definition: dict) -> type:
        from .composite import make_composite_type
        cls = make_composite_type(name, definition)
        return self.register(cls)


def describe_class(cls: type) -> dict[str, Any]:
    return {
        "type": cls.type_name,
        "fidelity": getattr(cls, "fidelity", "statistical"),
        "description": (getattr(cls, "description", "") or inspect.getdoc(cls) or "").strip(),
        "inputs": list(getattr(cls, "inputs", [])),
        "outputs": list(getattr(cls, "outputs", [])),
        "params": {n: p.describe() for n, p in getattr(cls, "params", {}).items()},
    }


registry = Registry()


# ---------------------------------------------------------------------------
# Component
# ---------------------------------------------------------------------------

class Component:
    """Base class for everything in a model.

    Subclasses declare `inputs`, `outputs`, `params` and implement `process()`,
    a generator that yields engine events. Use receive/send/sample/timeout/hold.
    """

    type_name: ClassVar[str] = "Component"
    fidelity: ClassVar[str] = "statistical"
    description: ClassVar[str] = ""
    inputs: ClassVar[list[str]] = []
    outputs: ClassVar[list[str]] = []
    params: ClassVar[dict[str, Param]] = {}

    def __init__(self, name: str, *, fidelity: str | None = None, extra_params: dict | None = None,
                 param_specs: dict[str, Param] | None = None, **values):
        if not isinstance(name, str) or not name or "." in name or name.startswith("$"):
            raise ModelError(f"invalid component name {name!r} (non-empty, no dots)")
        self.name = name
        self.full_name = name
        self.param_specs: dict[str, Param] = dict(param_specs if param_specs is not None else type(self).params)
        self.extra_params: dict[str, Any] = dict(extra_params or {})
        for k in self.extra_params:
            if k in self.param_specs:
                raise ModelError(f"{name}: extra parameter {k!r} clashes with a declared parameter")
            self.param_specs[k] = Param(None, description="user-defined")
        unknown = set(values) - set(self.param_specs)
        if unknown:
            import difflib
            other = {("Source", "shifts"): "hours", ("Server", "hours"): "shifts"}
            hints = []
            for u in sorted(unknown):
                near = other.get((self.type_name, u)) or next(iter(difflib.get_close_matches(u, list(self.param_specs), n=1)), None)
                if near:
                    hints.append(f"{u!r}: did you mean {near!r}?")
            hint = (" " + " ".join(hints) + ";") if hints else ""
            raise ModelError(f"{name} ({self.type_name}): unknown parameter(s) {sorted(unknown)};{hint} "
                             f"known: {sorted(self.param_specs)}")
        self.raw_values: dict[str, Any] = {}
        for k, spec in self.param_specs.items():
            if values.get(k) is not None:       # an explicit None means "unset"
                self.raw_values[k] = values[k]
            elif k in self.extra_params:
                self.raw_values[k] = self.extra_params[k]
            elif spec.default is not None:
                self.raw_values[k] = spec.default
        self.values: dict[str, Any] = {}
        for k, spec in self.param_specs.items():
            self.values[k] = resolve_value(spec, self.raw_values.get(k), name, k)
        self.input_names: list[str] = list(type(self).inputs)
        self.output_names: list[str] = list(type(self).outputs)
        self.engine = None
        self.ctx = None
        self.rng = np.random.default_rng(0)  # provisional until bind(); lets specs be sampled for inspection
        self.state = SimpleNamespace()
        self.in_ports: dict[str, InputPort] = {}
        self.out_ports: dict[str, OutputPort] = {}
        self.in_count = 0
        self.out_count = 0
        self._params_ns = SimpleNamespace()
        self._explicit_fidelity = fidelity
        self.spec_name: str | None = None
        self.spec_overrides: dict[str, Any] = {}

    # -- construction helpers ------------------------------------------------
    @property
    def declared_fidelity(self) -> str:
        return type(self).fidelity

    def clone(self) -> "Component":
        kwargs = dict(self.raw_values)
        for k in self.extra_params:
            kwargs.pop(k, None)
        c = type(self)(self.name, extra_params=dict(self.extra_params) or None, **kwargs)
        c.spec_name = self.spec_name
        c.spec_overrides = dict(self.spec_overrides)
        return c

    def set_param(self, name: str, raw: Any) -> None:
        if name not in self.param_specs:
            raise ModelError(f"{self.full_name}: unknown parameter {name!r}")
        self.raw_values[name] = raw
        self.values[name] = resolve_value(self.param_specs[name], raw, self.full_name, name)

    def param_refs(self) -> dict[str, str]:
        return {k: v.name for k, v in self.values.items() if isinstance(v, ParamRef)}

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name, "type": self.type_name}
        if self.declared_fidelity != "statistical":
            d["fidelity"] = self.declared_fidelity
        if self.spec_name:
            d["spec"] = self.spec_name
            if self.spec_overrides:
                d["params"] = dict(self.spec_overrides)
            if self.extra_params:
                d["extra_params"] = dict(self.extra_params)
            return d
        params = {}
        for k in self.param_specs:
            if k in self.extra_params:
                continue
            v = self.values.get(k)
            if v is None:
                continue
            spec = self.param_specs[k]
            sv = spec_value(v)
            # Compare the resolved value, so "0 s" and 0.0 both count as the default and round trips are stable.
            if spec.default is not None and (self.raw_values.get(k) == spec.default or sv == spec.default):
                continue
            raw = self.raw_values.get(k)
            if isinstance(v, Constant) and isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
                sv = raw                        # as it was written: "5 min" stays "5 min", and 3 stays 3
            elif isinstance(sv, float) and sv.is_integer() and spec.dimension == "count":
                sv = int(sv)
            params[k] = sv
        if params:
            d["params"] = params
        if self.extra_params:
            d["extra_params"] = {k: _jsonable(resolve_value(Param(None), v, self.name, k)) if False else v
                                 for k, v in self.extra_params.items()}
        return d

    def parameters(self, prefix: str) -> list[dict[str, Any]]:
        out = []
        for k, spec in self.param_specs.items():
            v = self.values.get(k)
            try:
                val = spec_value(v) if v is not None else None
            except ModelError:
                val = "<callable>"
            out.append({"path": f"{prefix}.{k}", "component": prefix, "param": k, "type": self.type_name,
                        "dimension": spec.dimension, "kind": spec.kind, "value": val,
                        "default": _jsonable(spec.default), "description": spec.description})
        return out

    # -- binding -------------------------------------------------------------
    def bind(self, engine, ctx, full_name: str) -> None:
        self.engine = engine
        self.ctx = ctx
        self.full_name = full_name
        self.rng = engine.rng(full_name)
        self._param_rngs = {}
        unresolved = self.param_refs()
        if unresolved:
            raise ModelError(f"{full_name}: unresolved parameter reference(s) {unresolved}")
        for k, v in self.values.items():
            if isinstance(v, Distribution):
                setattr(self._params_ns, k, v.mean())
            elif not isinstance(v, (Expression, ParamRef)) and not callable(v):
                setattr(self._params_ns, k, v)
        self.in_ports = {n: InputPort(self, n) for n in self.input_names}
        self.out_ports = {n: OutputPort(self, n) for n in self.output_names}
        self.setup()

    def setup(self) -> None:
        """Hook: create monitors and internal resources once engine/ctx are available."""

    def input_queue_spec(self, port: str) -> QueueSpec | None:
        """Hook: a component may dictate its input queue configuration."""
        return None

    def output_queue_spec(self, port: str) -> QueueSpec | None:
        """Hook: default queue configuration for connections leaving this port."""
        return None

    def start(self) -> None:
        if type(self).process is not Component.process:
            self._process = self.engine.process(self.process())

    def process(self):  # pragma: no cover - default has no behavior
        yield from ()

    def finish(self) -> None:
        """Called once when the run ends; release anything held outside the simulation."""

    def reset_statistics(self, now: float) -> None:
        self.in_count = 0
        self.out_count = 0
        for p in self.in_ports.values():
            if p.queue is not None:
                p.queue.reset(now)
        for p in self.out_ports.values():
            p.blocked_time = 0.0
        self.reset_extra(now)

    def reset_extra(self, now: float) -> None:
        """Hook for subclass monitors."""

    # -- runtime API --------------------------------------------------------
    @property
    def now(self) -> float:
        return self.engine._env._now

    def timeout(self, delay: float):
        return self.engine.timeout(delay)

    def log(self, kind: str, item: Item | None = None, level: str = "trace", **extra) -> None:
        if self.engine.log_enabled(level):
            self.engine.log(level, self.full_name, kind, item.id if item is not None else None, **extra)

    def fixed(self, name: str, above: float | None = None, at_least: float | None = None, what: str = "") -> float | None:
        """A parameter's value when it is one number (None when unset or a distribution), refused with a plain
        message when it is not above `above` or below `at_least`. For settings where zero or less cannot work."""
        v = self.values.get(name)
        v = float(v.value) if type(v).__name__ == "Constant" else float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        if v is not None and ((above is not None and v <= above) or (at_least is not None and v < at_least)):
            raw = self.raw_values.get(name, v) if hasattr(self, "raw_values") else v
            bound = f"above {above:g}" if above is not None else f"{at_least:g} or more"
            raise ModelError(f"{self.name}: {name} must be {bound}{what}, not {raw!r}")
        return v

    def param(self, name: str) -> Any:
        v = self.values.get(name)
        if isinstance(v, Constant):
            return v.value
        if isinstance(v, (Distribution, Expression)) or callable(v):
            raise ModelError(f"{self.full_name}.{name} is not a constant; use sample()")
        return v

    def rng_for(self, name: str):
        """A random stream of this component dedicated to one parameter (common random numbers per parameter:
        changing one parameter's value never disturbs another parameter's draws)."""
        rngs = getattr(self, "_param_rngs", None)
        if rngs is None or getattr(self, "engine", None) is None:
            return self.rng
        r = rngs.get(name)
        if r is None:
            r = rngs[name] = self.engine.rng(f"{self.full_name}.{name}")
        return r

    def apply_set(self, item: Item) -> None:
        """Write the `set` parameter's attributes onto the item (a component that has one calls this)."""
        raw, more = self.values.get("set"), self.values.get("add")
        if not raw and not more:
            return
        rules = self.__dict__.get("_set_rules")
        if rules is None:
            rules = self._set_rules = [(str(k), resolve_attr(v)) for k, v in (raw or {}).items()]
            self._add_rules = [(str(k), resolve_attr(v)) for k, v in (more or {}).items()]
            unknown = [k for k, _v in self._add_rules if k not in self.ctx.levels]
            if unknown:
                raise ModelError(f"{self.full_name}: add names {unknown[0]!r}, which is not one of the model's levels "
                                 f"({', '.join(self.ctx.levels.names()) or 'it has none: declare it under levels:'})")
        for k, v in rules:
            item.attrs[k] = self.evaluate(v, item, rng=self.rng_for("set"))
        for k, v in self._add_rules:
            amount = self.evaluate(v, item, rng=self.rng_for("add"))
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                raise ModelError(f"{self.full_name}: add.{k} is {amount!r}, not an amount; for an expression write "
                                 f"{{expr: \"{amount}\"}}") from None
            self.ctx.levels.add(k, amount, self.now)

    def sample(self, name: str, item: Item | None = None) -> Any:
        v = self.values.get(name)
        if v is None:                       # most parameters of most items: absent, or a plain number
            return None
        if type(v) is float or type(v) is int:
            return v
        if isinstance(v, Constant):
            return v.value
        return self.evaluate(v, item, rng=self.rng_for(name))

    def evaluate(self, v: Any, item: Item | None = None, rng=None) -> Any:
        if v is None:
            return None
        rng = rng if rng is not None else self.rng
        if isinstance(v, Constant):
            return v.value
        if isinstance(v, Distribution):
            return v.sample(rng)
        if isinstance(v, Expression):
            try:
                return v.evaluate({"item": item, "state": self.state, "params": self._params_ns, "now": self.now,
                                   "levels": self.ctx.levels},
                                  rng=rng)
            except ExpressionError as e:
                raise ModelError(f"{self.full_name}: {e}") from None
        if callable(v):
            return v(item, self)
        return v

    def receive(self, port: str = "in"):
        p = self.in_ports[port]
        if p.queue is None:
            # Unconnected input: nothing will ever arrive, so the receiver waits forever.
            p.queue = PortQueue(self.engine, p.full_name, QueueSpec())
        evt = p.queue.get()
        evt.callbacks.append(self._on_receive)
        return evt

    def _on_receive(self, evt) -> None:
        item = evt.value
        self.in_count += 1
        item.enter(self.full_name, self.engine.now)
        if self.engine.log_enabled("trace"):
            self.engine.log("trace", self.full_name, "receive", item.id)

    def send(self, port: str, item: Item):
        p = self.out_ports[port]
        if p.target is None or p.target.queue is None:
            raise ModelError(f"{self.full_name}.{port} is not connected")
        now = self.engine.now
        item.exit(now)
        self.out_count += 1
        if self.engine.log_enabled("trace"):
            self.engine.log("trace", self.full_name, "send", item.id, to=p.target.full_name)
        evt = p.target.queue.put(item)
        if not evt.triggered:
            t0 = now

            def _unblock(_e, p=p, t0=t0):
                p.blocked_time += self.engine.now - t0

            evt.callbacks.append(_unblock)
        return evt

    def downstream_queue_length(self, port: str) -> int:
        p = self.out_ports[port]
        if p.target is None or p.target.queue is None:
            return 0
        return len(p.target.queue)

    def hold(self, resource, duration: float, priority: float = 0, preempt: bool = False, mode: str = "resume",
             item: Item | None = None, on_acquire=None, gone=None, give_up=None):
        """Acquire `resource` and hold it for `duration`, handling preemption.

        mode: "resume" continues with the remaining time, "restart" starts over.
        on_acquire(first: bool) is called each time the resource is granted.
        Returns the actual service time (excluding waits) via StopIteration value.
        `gone` is an event that calls the work off: the wait or the work stops there (the caller sees it fired).
        `give_up` is an event that ends the first wait for the resource only (patience ran out): on_acquire is
        then never called.
        """
        remaining = duration
        served = 0.0
        first = True
        while True:
            with resource.request(priority=priority, preempt=preempt) as req:
                if gone is None and (give_up is None or not first):
                    yield req
                else:
                    yield self.engine.any_of([req] + [e for e in (gone, give_up if first else None) if e is not None])
                    if gone is not None and gone.triggered:
                        return served
                    if not req.triggered:
                        return served               # patience ran out before a unit came free
                if on_acquire is not None:
                    on_acquire(first)
                first = False
                start = self.now
                try:
                    if gone is None:
                        yield self.timeout(remaining)
                    else:
                        yield self.engine.any_of([self.timeout(remaining), gone])
                    served += self.now - start
                    return served
                except self.engine.Interrupt:
                    elapsed = self.now - start
                    served += elapsed
                    resource.note_preemption()
                    self.on_preempted(item)
                    if mode == "restart":
                        remaining = duration
                        served = 0.0
                    else:
                        remaining = max(0.0, remaining - elapsed)

    def on_preempted(self, item: Item | None) -> None:
        """Hook: called when this component's work is preempted."""

    # -- statistics ----------------------------------------------------------
    def queue_stats(self, now: float) -> dict[str, Any]:
        """Aggregate input-port queue statistics."""
        queues = [p.queue for p in self.in_ports.values() if p.queue is not None]
        if not queues:
            return {"queue_length": {"mean": 0.0, "max": 0, "current": 0}, "wait": SampleMonitor().summary(),
                    "dropped": 0}
        mean = sum(q.length.time_weighted_mean(now) for q in queues)
        mx = max(q.length.max for q in queues)
        cur = sum(q.length.current for q in queues)
        if len(queues) == 1:
            wait = queues[0].wait.summary()
        else:
            merged = SampleMonitor()
            for q in queues:
                for v in q.wait.values:
                    merged.add(v)
            wait = merged.summary()
        return {"queue_length": {"mean": mean, "max": mx, "current": cur}, "wait": wait,
                "dropped": sum(q.dropped for q in queues)}

    def stats(self, now: float) -> dict[str, Any]:
        d: dict[str, Any] = {"type": self.type_name, "fidelity": self.declared_fidelity,
                             "in_count": self.in_count, "out_count": self.out_count,
                             "blocked_time": sum(p.blocked_time for p in self.out_ports.values())}
        d.update(self.queue_stats(now))
        d.update(self.extra_stats(now))
        ignored = self.check() if hasattr(self, "check") else []
        if ignored:
            d["settings_ignored"] = ignored         # written in the model, and doing nothing: the report says so
        return d

    def extra_stats(self, now: float) -> dict[str, Any]:
        return {}

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"
