"""Routing components (CMP-5): FanOut, Merge, Split, Join."""
from __future__ import annotations

from ..errors import ModelError
from ..expr import Expression, ExpressionError
from ..monitors import SampleMonitor
from .base import Component, Item, Param, registry


@registry.register
class FanOut(Component):
    """Routes each item to one of several outputs (or all, for broadcast)."""
    type_name = "FanOut"
    inputs = ["in"]
    params = {
        "outputs": Param(kind="list", required=True, description="output port names"),
        "policy": Param(kind="string", default="round_robin",
                        choices=["round_robin", "random", "weighted", "least_loaded", "broadcast", "by_attr", "rules"]),
        "weights": Param(kind="list", description="weights for the weighted policy"),
        "attr": Param(kind="string", description="item attribute whose value names the output (by_attr)"),
        "default": Param(kind="string", description="fallback output for by_attr and rules"),
        "rules": Param(kind="list", description="[{when: <expr>, to: <output>}] evaluated in order"),
    }

    def __init__(self, name, **values):
        super().__init__(name, **values)
        outs = self.values["outputs"]
        if not outs or len(set(outs)) != len(outs):
            raise ModelError(f"{name}: outputs must be a non-empty list of unique names")
        self.output_names = [str(o) for o in outs]
        pol = self.values["policy"]
        if pol == "weighted":
            w = self.values.get("weights")
            if not w or len(w) != len(outs):
                raise ModelError(f"{name}: weighted policy needs one weight per output")
        if pol == "by_attr" and not self.values.get("attr"):
            raise ModelError(f"{name}: by_attr policy needs 'attr'")
        if pol == "rules":
            rules = self.values.get("rules") or []
            self._rules = []
            for r in rules:
                if not isinstance(r, dict) or "when" not in r or "to" not in r:
                    raise ModelError(f"{name}: each rule needs 'when' and 'to'")
                if r["to"] not in self.output_names:
                    raise ModelError(f"{name}: rule target {r['to']!r} is not an output")
                try:
                    self._rules.append((Expression(r["when"]), r["to"]))
                except ExpressionError as e:
                    raise ModelError(f"{name}: {e}") from None
        default = self.values.get("default")
        if default is not None and default not in self.output_names:
            raise ModelError(f"{name}: default {default!r} is not an output")

    def setup(self):
        self._rr = 0
        self.routed: dict[str, int] = {o: 0 for o in self.output_names}
        w = self.values.get("weights")
        self._weights = [float(x) / sum(w) for x in w] if w else None

    def reset_extra(self, now):
        self.routed = {o: 0 for o in self.output_names}

    def choose(self, item: Item) -> str:
        pol = self.param("policy")
        outs = self.output_names
        if pol == "round_robin":
            o = outs[self._rr % len(outs)]
            self._rr += 1
            return o
        if pol == "random":
            return outs[int(self.rng.integers(0, len(outs)))]
        if pol == "weighted":
            return outs[int(self.rng.choice(len(outs), p=self._weights))]
        if pol == "least_loaded":
            return min(outs, key=lambda o: (self.downstream_queue_length(o), outs.index(o)))
        if pol == "by_attr":
            val = item.attrs.get(self.param("attr"))
            name = str(val) if val is not None else None
            if name in self.out_ports:
                return name
            d = self.param("default")
            if d is None:
                raise ModelError(f"{self.full_name}: no output for {self.param('attr')}={val!r} and no default")
            return d
        if pol == "rules":
            for expr, to in self._rules:
                try:
                    if expr.evaluate({"item": item, "state": self.state, "params": self._params_ns, "now": self.now,
                                      "levels": self.ctx.levels}, rng=self.rng):
                        return to
                except ExpressionError as e:
                    raise ModelError(f"{self.full_name}: {e}") from None
            d = self.param("default")
            if d is None:
                raise ModelError(f"{self.full_name}: no rule matched item {item.id} and no default")
            return d
        raise ModelError(f"{self.full_name}: unknown policy {pol!r}")  # pragma: no cover

    def process(self):
        broadcast = self.param("policy") == "broadcast"
        while True:
            item = yield self.receive("in")
            if broadcast:
                for i, o in enumerate(self.output_names):
                    it = item if i == 0 else self.ctx.copy_item(item)
                    if i > 0:
                        it.enter(self.full_name, self.now)
                    self.routed[o] += 1
                    yield self.send(o, it)
            else:
                o = self.choose(item)
                self.routed[o] += 1
                yield self.send(o, item)

    def extra_stats(self, now):
        return {"routed": dict(self.routed)}


@registry.register
class Merge(Component):
    """Forwards items from several inputs to one output. An item that comes round again (a closed loop) is timed:
    `cycle` is the time between its successive passes."""
    type_name = "Merge"
    outputs = ["out"]
    params = {"inputs": Param(kind="list", default=["a", "b"], description="input port names")}

    def __init__(self, name, **values):
        super().__init__(name, **values)
        ins = self.values["inputs"]
        if not ins or len(set(ins)) != len(ins):
            raise ModelError(f"{name}: inputs must be a non-empty list of unique names")
        self.input_names = [str(i) for i in ins]

    def process(self):
        for name in self.input_names:
            self.engine.process(self._forward(name))
        yield from ()

    def setup(self):
        self.cycle = SampleMonitor()
        self._key = f"_pass:{self.full_name}"

    def reset_extra(self, now):
        self.cycle.reset()

    def _forward(self, name):
        while True:
            item = yield self.receive(name)
            last = item.meta.get(self._key)
            if last is not None:
                self.cycle.add(self.now - last)
            item.meta[self._key] = self.now
            yield self.send("out", item)

    def extra_stats(self, now):
        s = self.cycle.summary()
        return {"cycle": s} if s["count"] else {}


@registry.register
class Split(Component):
    """Forks each item into `count` child items; pair with Join to reassemble."""
    type_name = "Split"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "count": Param("count", default=2, description="children per item"),
        "child_kind": Param(kind="string", default="part"),
        "divide_size": Param(kind="bool", default=True, description="split item.size equally among children"),
    }

    def process(self):
        while True:
            item = yield self.receive("in")
            n = int(round(self.sample("count", item)))
            item.meta["_split_count"] = n
            item.meta["_joined"] = 0
            item.exit(self.now)
            self.ctx.hold_item(item)
            for i in range(n):
                child = self.ctx.new_item(kind=self.param("child_kind"), created=self.now, priority=item.priority,
                                          size=(item.size / n if self.param("divide_size") else item.size),
                                          work=item.work, attrs={**item.attrs, "part_index": i, "part_count": n},
                                          parent=item)
                item.children.append(child)
                child.enter(self.full_name, self.now)
                yield self.send("out", child)


@registry.register
class Join(Component):
    """Waits for all children of a split item, then emits the parent."""
    type_name = "Join"
    inputs = ["in"]
    outputs = ["out"]

    def setup(self):
        self.pending: dict[int, int] = {}
        self.joined = 0

    def reset_extra(self, now):
        self.joined = 0

    def process(self):
        while True:
            child = yield self.receive("in")
            parent = child.parent
            if parent is None:
                raise ModelError(f"{self.full_name}: item {child.id} has no parent to join")
            child.exit(self.now)
            child.completed_at = self.now
            self.ctx.item_absorbed(child)
            parent.meta["_joined"] = parent.meta.get("_joined", 0) + 1
            if parent.meta["_joined"] >= parent.meta.get("_split_count", 0):
                self.joined += 1
                self.ctx.release_item(parent)
                parent.enter(self.full_name, self.now)
                yield self.send("out", parent)

    def extra_stats(self, now):
        return {"joined": self.joined}
