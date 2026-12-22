"""Base component types (CMP-7): Source, Sink, Server, Delay, Queue, Batch, Unbatch, ExternalCall."""
from __future__ import annotations

import time as _time

from ..distributions import Constant
from ..engine import CountedResource
from ..errors import ModelError
from ..monitors import LevelMonitor, SampleMonitor
from .base import Component, Item, Param, QueueSpec, registry, resolve_attr, spec_value


@registry.register
class Source(Component):
    """Generates items with a given interarrival distribution."""
    type_name = "Source"
    outputs = ["out"]
    params = {
        "interarrival": Param("time", required=True, description="time between items"),
        "kind": Param(kind="string", default="item", description="item kind label"),
        "count": Param("count", description="stop after this many items"),
        "start": Param("time", default=0.0, description="time of first possible arrival"),
        "first_at_start": Param(kind="bool", default=False, description="emit the first item at `start`"),
        "priority": Param("dimensionless", default=0.0, description="item priority (lower is more urgent)"),
        "size": Param("data", default=0.0, description="item size in bytes"),
        "work": Param("time", description="work content in seconds at speed 1"),
        "attrs": Param(kind="dict", description="per-item attributes: constants or distributions"),
    }

    def __init__(self, name, **values):
        super().__init__(name, **values)
        self._attr_values = {k: resolve_attr(v) for k, v in (self.values.get("attrs") or {}).items()}

    def setup(self):
        self.generated = 0

    def reset_extra(self, now):
        self.generated = 0

    def make_item(self) -> Item:
        attrs = {k: self.evaluate(v) for k, v in self._attr_values.items()}
        work = self.sample("work")
        item = self.ctx.new_item(kind=self.param("kind"), created=self.now, priority=self.sample("priority"),
                                 size=self.sample("size") or 0.0, work=work, attrs=attrs)
        self.log("create", item)
        return item

    def process(self):
        start = self.param("start") or 0.0
        if start > 0:
            yield self.timeout(start)
        limit = self.param("count")
        first = self.param("first_at_start")
        while limit is None or self.generated < limit:
            if not (first and self.generated == 0):
                yield self.timeout(self.sample("interarrival"))
            item = self.make_item()
            self.generated += 1
            item.enter(self.full_name, self.now)
            yield self.send("out", item)

    def extra_stats(self, now):
        return {"generated": self.generated}


@registry.register
class Sink(Component):
    """Absorbs items and records end-to-end latency."""
    type_name = "Sink"
    inputs = ["in"]
    params = {
        "keep_items": Param(kind="bool", default=False, description="keep completed items for inspection"),
        "max_items": Param("count", default=10_000, description="cap on kept items"),
    }

    def setup(self):
        self.completed = 0
        self.by_kind: dict[str, int] = {}
        self.latency = SampleMonitor()
        self.items: list[dict] = []

    def reset_extra(self, now):
        self.setup()

    def process(self):
        keep = self.param("keep_items")
        cap = int(self.param("max_items") or 0)
        while True:
            item = yield self.receive("in")
            item.exit(self.now)
            item.completed_at = self.now
            self.completed += 1
            self.by_kind[item.kind] = self.by_kind.get(item.kind, 0) + 1
            self.latency.add(self.now - item.created)
            self.log("complete", item)
            if keep and len(self.items) < cap:
                self.items.append(item.to_dict())
            self.ctx.item_completed(item)

    def extra_stats(self, now):
        d = {"completed": self.completed, "by_kind": dict(self.by_kind), "latency": self.latency.summary()}
        if self.param("keep_items"):
            d["items"] = list(self.items)
        return d


@registry.register
class Server(Component):
    """Serves items with `capacity` parallel servers, or via a shared resource."""
    type_name = "Server"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "capacity": Param("count", default=1, description="parallel servers (ignored when `resource` is set)"),
        "service_time": Param("time", description="service time; defaults to item.work / speed"),
        "speed": Param("dimensionless", default=1.0, description="divides item work to get service time"),
        "resource": Param(kind="name", description="shared resource to acquire instead of own capacity"),
        "preempt": Param(kind="bool", default=False, description="preempt lower-priority holders of the resource"),
        "preempt_mode": Param(kind="string", default="resume", choices=["none", "resume", "restart"],
                              description="what to do when preempted"),
    }

    def setup(self):
        self.busy = LevelMonitor(self.now)
        self.waiting = LevelMonitor(self.now)
        self.service = SampleMonitor()
        self.preempted = 0
        res_name = self.param("resource")
        if res_name:
            if res_name not in self.ctx.resources:
                raise ModelError(f"{self.full_name}: unknown resource {res_name!r}")
            self._res = self.ctx.resources[res_name]
            self._shared = True
        else:
            self._res = CountedResource(self.engine, f"{self.full_name}.servers", int(self.param("capacity") or 1),
                                        preemptive=self.param("preempt_mode") != "none" and self.param("preempt"))
            self._shared = False

    def reset_extra(self, now):
        self.busy.reset(now)
        self.waiting.reset(now)
        self.service.reset()
        self.preempted = 0
        if not self._shared:
            self._res.reset(now)

    def service_time(self, item: Item) -> float:
        st = self.sample("service_time", item)
        if st is None:
            if item.work is None:
                raise ModelError(f"{self.full_name}: no service_time and item {item.id} has no work")
            st = item.work / (self.sample("speed", item) or 1.0)
        return max(0.0, float(st))

    def on_preempted(self, item):
        self.preempted += 1

    def process(self):
        if self._shared:
            while True:
                item = yield self.receive("in")
                self.engine.process(self._serve_shared(item))
        else:
            for _ in range(self._res.capacity):
                self.engine.process(self._worker())
            yield from ()

    def _worker(self):
        while True:
            item = yield self.receive("in")
            yield from self._do_service(item)

    def _serve_shared(self, item):
        self.waiting.increment(self.now)
        yield from self._do_service(item)

    def _do_service(self, item):
        duration = self.service_time(item)
        mode = self.param("preempt_mode")
        if self._shared:
            def _acquired(first):
                if first:
                    self.waiting.decrement(self.now)
                    self.busy.increment(self.now)
            served = yield from self.hold(self._res, duration, priority=item.priority, preempt=self.param("preempt"),
                                          mode=mode if mode != "none" else "resume", item=item, on_acquire=_acquired)
            self.busy.decrement(self.now)
        else:
            self.busy.increment(self.now)
            yield self.timeout(duration)
            served = duration
            self.busy.decrement(self.now)
        self.service.add(served)
        item.meta["service_time"] = item.meta.get("service_time", 0.0) + served
        yield self.send("out", item)

    def extra_stats(self, now):
        cap = self._res.capacity if not self._shared else None
        busy_mean = self.busy.time_weighted_mean(now)
        d = {"busy": self.busy.summary(now), "service": self.service.summary(), "preempted": self.preempted,
             "capacity": cap, "resource": self.param("resource")}
        if cap:
            d["utilization"] = busy_mean / cap
        else:
            d["utilization"] = self.busy.busy_fraction(now)
            d["waiting_for_resource"] = self.waiting.summary(now)
        if now > self.busy.start:
            d["throughput"] = self.out_count / (now - self.busy.start)
        return d

    def queue_stats(self, now):
        d = super().queue_stats(now)
        if self._shared:
            d["queue_length"]["mean"] += self.waiting.time_weighted_mean(now)
            d["queue_length"]["max"] = max(d["queue_length"]["max"], self.waiting.max)
        return d


@registry.register
class Delay(Component):
    """Delays every item independently (unlimited concurrency)."""
    type_name = "Delay"
    inputs = ["in"]
    outputs = ["out"]
    params = {"delay": Param("time", required=True, description="delay per item")}

    def setup(self):
        self.in_flight = LevelMonitor(self.now)

    def reset_extra(self, now):
        self.in_flight.reset(now)

    def process(self):
        while True:
            item = yield self.receive("in")
            self.engine.process(self._hold(item))

    def _hold(self, item):
        self.in_flight.increment(self.now)
        yield self.timeout(max(0.0, self.sample("delay", item)))
        self.in_flight.decrement(self.now)
        yield self.send("out", item)

    def extra_stats(self, now):
        return {"in_flight": self.in_flight.summary(now)}


@registry.register
class Queue(Component):
    """An explicit buffer with its own capacity and discipline."""
    type_name = "Queue"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "capacity": Param("count", description="maximum items held"),
        "discipline": Param(kind="string", default="fifo", choices=["fifo", "lifo", "priority", "random"]),
        "on_full": Param(kind="string", default="block", choices=["block", "drop"]),
    }

    def input_queue_spec(self, port):
        cap = self.param("capacity")
        return QueueSpec(capacity=int(cap) if cap else None, discipline=self.param("discipline"),
                         on_full=self.param("on_full"))

    def output_queue_spec(self, port):
        # Hand items downstream one at a time so they wait in this buffer, not the next one.
        return QueueSpec(capacity=1)

    def process(self):
        while True:
            item = yield self.receive("in")
            yield self.send("out", item)


@registry.register
class Batch(Component):
    """Collects `size` items (or waits `timeout`) and emits one batch item holding them."""
    type_name = "Batch"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "size": Param("count", required=True, description="items per batch"),
        "timeout": Param("time", description="emit a partial batch after this long"),
        "kind": Param(kind="string", default="batch"),
    }

    def setup(self):
        self.batches = 0

    def reset_extra(self, now):
        self.batches = 0

    def process(self):
        size = int(self.param("size"))
        timeout = self.param("timeout")
        batch: list[Item] = []
        deadline = None
        pending = None
        while True:
            if pending is None:
                pending = self.receive("in")
            if batch and timeout is not None:
                t_evt = self.timeout(max(0.0, deadline - self.now))
                yield self.engine.any_of([pending, t_evt])
                if pending.triggered:
                    batch.append(pending.value)
                    pending = None
                else:
                    yield from self._flush(batch)
                    batch = []
                    continue
            else:
                item = yield pending
                pending = None
                batch.append(item)
                if timeout is not None:
                    deadline = self.now + timeout
            if len(batch) >= size:
                yield from self._flush(batch)
                batch = []

    def _flush(self, batch):
        b = self.ctx.new_item(kind=self.param("kind"), created=self.now, priority=min(i.priority for i in batch),
                              size=sum(i.size for i in batch))
        b.children = list(batch)
        for i in batch:
            i.exit(self.now)
            i.parent = b
        b.enter(self.full_name, self.now)
        self.batches += 1
        yield self.send("out", b)

    def extra_stats(self, now):
        return {"batches": self.batches}


@registry.register
class Unbatch(Component):
    """Releases the children of a batch item."""
    type_name = "Unbatch"
    inputs = ["in"]
    outputs = ["out"]

    def process(self):
        while True:
            b = yield self.receive("in")
            self.ctx.item_absorbed(b)
            for child in b.children:
                child.enter(self.full_name, self.now)
                yield self.send("out", child)


@registry.register
class ExternalCall(Component):
    """Calls a real function for each item; its wall-clock duration becomes the simulated delay.

    Under wall-clock pacing the elapsed time is divided by the pacing factor so a
    real system component can sit inside a simulation (ENG-7).
    """
    type_name = "ExternalCall"
    inputs = ["in"]
    outputs = ["out"]
    params = {"fn": Param(kind="callable", required=True, description="callable(item) -> result"),
              "concurrency": Param("count", default=1)}

    def process(self):
        for _ in range(int(self.param("concurrency") or 1)):
            self.engine.process(self._worker())
        yield from ()

    def _worker(self):
        fn = self.values["fn"]
        factor = self.engine.realtime_factor
        while True:
            item = yield self.receive("in")
            t0 = _time.perf_counter()
            result = fn(item)
            elapsed = _time.perf_counter() - t0
            item.attrs["result"] = result
            yield self.timeout(elapsed / factor if factor else elapsed)
            yield self.send("out", item)
