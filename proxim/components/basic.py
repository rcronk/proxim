"""Base component types (CMP-7): Source, Sink, Server, Delay, Queue, Batch, Unbatch, Poller, ExternalCall."""
from __future__ import annotations

import time as _time

from ..distributions import Constant
from ..engine import CountedResource
from ..errors import ModelError
from ..monitors import LevelMonitor, SampleMonitor
from .base import Component, Item, Param, QueueSpec, registry, resolve_attr, spec_value


def _clock_to_seconds(t, owner: str) -> float:
    if isinstance(t, (int, float)):
        return float(t)
    parts = str(t).split(":")
    try:
        h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        sec = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        raise ModelError(f"{owner}: schedule time {t!r} must look like 'HH:MM' or 'HH:MM:SS'") from None
    if not (0 <= h < 24 and 0 <= m < 60 and 0 <= sec < 60):
        raise ModelError(f"{owner}: schedule time {t!r} out of range")
    return h * 3600.0 + m * 60.0 + sec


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
        "profile": Param(kind="list", description="24 hourly weights shaping arrivals over the day; the mean rate stays "
                                                   "1/mean(interarrival) (time 0 is midnight)"),
        "schedule": Param(kind="list", description="daily clock times ('07:07') to emit one item at; replaces interarrival"),
        "burst": Param("count", description="items per arrival (a count or a distribution; default 1): a sync that "
                                            "pushes several events at once"),
    }

    def __init__(self, name, **values):
        if values.get("schedule") is not None and "interarrival" not in values:
            values["interarrival"] = 86400.0  # satisfies the required param; the schedule drives timing
        super().__init__(name, **values)
        self._attr_values = {k: resolve_attr(v) for k, v in (self.values.get("attrs") or {}).items()}
        prof = self.values.get("profile")
        if prof is not None:
            if not isinstance(prof, (list, tuple)) or len(prof) != 24 or any((not isinstance(w, (int, float))) or w < 0 for w in prof):
                raise ModelError(f"{name}: profile must be 24 non-negative hourly weights")
            if sum(prof) <= 0:
                raise ModelError(f"{name}: profile weights must not all be zero")
        sched = self.values.get("schedule")
        if sched is not None:
            self._schedule_offsets = sorted(_clock_to_seconds(t, name) for t in sched)
            if not self._schedule_offsets:
                raise ModelError(f"{name}: schedule must list at least one clock time")

    def setup(self):
        self.generated = 0
        self.arrivals = 0

    def reset_extra(self, now):
        self.generated = 0
        self.arrivals = 0

    def _burst_size(self) -> int:
        if self.values.get("burst") is None:
            return 1
        return max(1, int(round(float(self.sample("burst")))))

    def _emit(self, limit):
        """One arrival: `burst` items at the same instant, stopping at the `count` limit."""
        self.arrivals += 1
        for _ in range(self._burst_size()):
            if limit is not None and self.generated >= limit:
                return
            item = self.make_item()
            self.generated += 1
            item.enter(self.full_name, self.now)
            yield self.send("out", item)

    def make_item(self) -> Item:
        attrs = {k: self.evaluate(v) for k, v in self._attr_values.items()}
        work = self.sample("work")
        item = self.ctx.new_item(kind=self.param("kind"), created=self.now, priority=self.sample("priority"),
                                 size=self.sample("size") or 0.0, work=work, attrs=attrs)
        self.log("create", item)
        return item

    def process(self):
        if self.values.get("schedule") is not None:
            yield from self._scheduled()
            return
        start = self.param("start") or 0.0
        if start > 0:
            yield self.timeout(start)
        limit = self.param("count")
        first = self.param("first_at_start")
        profile = self.values.get("profile")
        if profile is not None:
            weights = [w / (sum(profile) / 24.0) for w in profile]  # mean weight 1 over the day
            peak = max(weights)
        while limit is None or self.generated < limit:
            if not (first and self.generated == 0):
                if profile is None:
                    yield self.timeout(self.sample("interarrival"))
                else:
                    # Non-homogeneous arrivals by thinning: run at the peak rate, keep an arrival with
                    # probability weight(hour)/peak. The accepted process has rate weight(hour)/mean(interarrival).
                    while True:
                        yield self.timeout(self.sample("interarrival") / peak)
                        hour = int((self.now % 86400.0) // 3600.0)
                        if self.rng_for("profile").random() * peak < weights[hour]:
                            break
            yield from self._emit(limit)

    def _scheduled(self):
        limit = self.param("count")
        day = 0
        while limit is None or self.generated < limit:
            for off in self._schedule_offsets:
                t = day * 86400.0 + off
                if t < self.now:
                    continue
                yield self.timeout(t - self.now)
                yield from self._emit(limit)
                if limit is not None and self.generated >= limit:
                    return
            day += 1

    def extra_stats(self, now):
        return {"generated": self.generated, "arrivals": self.arrivals}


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
        self.latency_by_kind: dict[str, SampleMonitor] = {}
        self.items: list[dict] = []
        self.stage_totals: dict[str, dict] = {}   # kind -> {n, latency_sum, order, stages{name: {wait, in, n}}}

    def reset_extra(self, now):
        self.setup()

    def process(self):
        keep = self.param("keep_items")
        cap = int(self.param("max_items") or 0)
        while True:
            item = yield self.receive("in")
            self._complete(item, keep, cap)

    def _complete(self, item: Item, keep: bool, cap: int, count: bool = True) -> None:
        item.exit(self.now)
        item.completed_at = self.now
        self.completed += 1
        self.by_kind[item.kind] = self.by_kind.get(item.kind, 0) + 1
        self.latency.add(self.now - item.created)
        self.latency_by_kind.setdefault(item.kind, SampleMonitor()).add(self.now - item.created)
        self.log("complete", item)
        self._account_stages(item)
        if keep and len(self.items) < cap:
            self.items.append(item.to_dict())
        self.ctx.item_completed(item, count=count)
        # A batch reaching a sink completes its members too: each gets the batch's stages
        # (closed entries) and its latency is measured from its own creation. Members do not
        # count toward an `items=` stop criterion, which counts what arrives at sinks.
        # Children already finished elsewhere (joined split parts) are left alone.
        pending = [c for c in item.children if c.completed_at is None]
        if pending:
            carried = [h for h in item.history if h[2] is not None]
            for child in pending:
                last = child.history[-1][0] if child.history else None
                child.history.extend([list(h) for h in carried if not (h[0] == last and h[1] == h[2])])
                self._complete(child, keep, cap, count=False)

    def _account_stages(self, item: Item) -> None:
        """Attribute this item's latency to the stages it passed through (streaming, no item kept)."""
        agg = self.stage_totals.get(item.kind)
        if agg is None:
            agg = self.stage_totals[item.kind] = {"n": 0, "latency_sum": 0.0, "order": [], "stages": {}}
        end = self.now
        agg["n"] += 1
        agg["latency_sum"] += end - item.created
        prev_exit = item.created
        stages = agg["stages"]
        for comp, enter, exit_ in item.history:
            st = stages.get(comp)
            if st is None:
                st = stages[comp] = {"wait": 0.0, "in": 0.0, "n": 0}
                agg["order"].append(comp)
            x = exit_ if exit_ is not None else end
            st["wait"] += max(0.0, enter - prev_exit)
            st["in"] += max(0.0, x - enter)
            st["n"] += 1
            prev_exit = x

    def extra_stats(self, now):
        d = {"completed": self.completed, "by_kind": dict(self.by_kind), "latency": self.latency.summary(),
             "latency_by_kind": {k: m.summary() for k, m in self.latency_by_kind.items()},
             "stage_totals": {k: {"n": v["n"], "latency_sum": v["latency_sum"], "order": list(v["order"]),
                                  "stages": {n: dict(st) for n, st in v["stages"].items()}} for k, v in self.stage_totals.items()}}
        if self.param("keep_items"):
            d["items"] = list(self.items)
        return d


@registry.register
class Server(Component):
    """Serves items with `capacity` parallel servers, or via a shared resource."""
    type_name = "Server"
    inputs = ["in"]
    outputs = ["out", "failed"]
    optional_outputs = ("failed",)  # failures leave by `out` when nothing is connected here
    params = {
        "failure": Param("dimensionless", default=0.0, description="probability (or expression) that service fails; "
                                                                   "failed items leave by `failed`, or by `out` if it is unconnected"),
        "capacity": Param("count", default=1, description="parallel servers (ignored when `resource` is set)"),
        "service_time": Param("time", description="service time; defaults to item.work / speed"),
        "load_factor": Param("dimensionless", default=1.0,
                             description="multiplies each service time; an expression may read state.queue, state.busy "
                                         "and state.in_system to model slowdown under load"),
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
        self.failed = 0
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
        self.failed = 0
        if not self._shared:
            self._res.reset(now)

    def _update_state(self) -> None:
        q = self.in_ports["in"].queue
        # Evaluated as an item starts service, so that item counts as busy and in the system.
        self.state.queue = len(q) if q is not None else 0
        self.state.busy = self.busy.current + 1
        self.state.in_system = self.state.queue + self.state.busy

    def service_time(self, item: Item) -> float:
        self._update_state()
        st = self.sample("service_time", item)
        if st is None:
            if item.work is None:
                raise ModelError(f"{self.full_name}: no service_time and item {item.id} has no work")
            st = item.work / (self.sample("speed", item) or 1.0)
        factor = self.sample("load_factor", item)
        if factor is not None and factor != 1.0:
            st = float(st) * float(factor)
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
        p_fail = self.sample("failure", item) or 0.0
        if p_fail > 0 and self.rng_for("failure").random() < p_fail:
            self.failed += 1
            item.meta["failures"] = item.meta.get("failures", 0) + 1
            item.attrs["tries"] = item.attrs.get("tries", 0) + 1
            self.log("fail", item, level="info")
            port = "failed" if self.out_ports["failed"].target is not None else "out"
            yield self.send(port, item)
            return
        yield self.send("out", item)

    def extra_stats(self, now):
        cap = self._res.capacity if not self._shared else None
        busy_mean = self.busy.time_weighted_mean(now)
        d = {"busy": self.busy.summary(now), "service": self.service.summary(), "preempted": self.preempted,
             "failed": self.failed, "capacity": cap, "resource": self.param("resource")}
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
            # Carry the stages the batch passed through into each child (closed entries only),
            # so a latency breakdown attributes the batch's service to the children.
            carried = [h for h in b.history if h[2] is not None]
            for child in b.children:
                last = child.history[-1][0] if child.history else None
                child.history.extend([list(h) for h in carried if not (h[0] == last and h[1] == h[2])])
                child.enter(self.full_name, self.now)
                yield self.send("out", child)


@registry.register
class Poller(Component):
    """Releases queued items only at periodic ticks: a cron job, a sync timer, a polling loop.

    Items that arrive between ticks wait for the next one. Each busy tick first pays
    `overhead` (the fetch/compare cost), then releases every item that was waiting at
    tick time, either individually or as one batch item (one run handles them all).
    `uptime`/`downtime` make the poller intermittently unavailable (a PC that is off);
    ticks that fall in a down period are skipped and the items keep waiting.
    """
    type_name = "Poller"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "period": Param("time", required=True, description="time between ticks (may be a distribution)"),
        "offset": Param("time", default=0.0, description="time of the first tick"),
        "overhead": Param("time", default=0.0, description="time spent per busy tick before releasing items"),
        "mode": Param(kind="string", default="individual", choices=["individual", "batch"],
                      description="release items one by one, or as a single batch item"),
        "kind": Param(kind="string", default="batch", description="item kind for batch mode"),
        "uptime": Param("time", description="time up before going down (enables availability modelling)"),
        "downtime": Param("time", description="time down before coming back up"),
    }

    def setup(self):
        self.ticks = 0
        self.ticks_with_items = 0
        self.ticks_skipped_down = 0
        self.released = 0
        self.batches = 0
        self.up = True
        self.up_monitor = LevelMonitor(self.now)
        self.up_monitor.increment(self.now)
        self.batch_size = SampleMonitor()
        self.batch_age = SampleMonitor()

    def reset_extra(self, now):
        self.ticks = self.ticks_with_items = self.ticks_skipped_down = 0
        self.released = self.batches = 0
        self.up_monitor.reset(now)  # keeps the current level
        self.batch_size.reset()
        self.batch_age.reset()

    def process(self):
        if self.values.get("uptime") is not None and self.values.get("downtime") is not None:
            self.engine.process(self._availability())
        offset = self.param("offset") or 0.0
        if offset > 0:
            yield self.timeout(offset)
        queue_port = self.in_ports["in"]
        tick_at = self.now
        while True:
            self.ticks += 1
            if not self.up:
                self.ticks_skipped_down += 1
                self.log("tick_down")
            else:
                q = queue_port.queue
                n = len(q) if q is not None else 0
                if n:
                    self.ticks_with_items += 1
                    self.log("tick", n=n)
                    overhead = self.sample("overhead") or 0.0
                    if overhead > 0:
                        yield self.timeout(overhead)
                    items = []
                    for _ in range(n):
                        items.append((yield self.receive("in")))
                    if self.param("mode") == "batch":
                        yield from self._release_batch(items)
                    else:
                        for it in items:
                            self.released += 1
                            yield self.send("out", it)
            # Ticks stay on the schedule (cron-like); a long busy tick does not shift the next one.
            tick_at += max(0.0, float(self.sample("period")))
            yield self.timeout(max(0.0, tick_at - self.now))

    def _release_batch(self, items):
        b = self.ctx.new_item(kind=self.param("kind"), created=self.now, priority=min(i.priority for i in items),
                              size=sum(i.size for i in items))
        b.children = list(items)
        oldest = self.now
        for i in items:
            i.exit(self.now)
            i.parent = b
            queued_at = i.history[-2][2] if len(i.history) >= 2 and i.history[-2][2] is not None else i.created
            oldest = min(oldest, queued_at)
        b.enter(self.full_name, self.now)
        self.batches += 1
        self.released += len(items)
        self.batch_size.add(len(items))
        self.batch_age.add(self.now - oldest)   # how long the oldest item waited for this run
        yield self.send("out", b)

    def _availability(self):
        while True:
            yield self.timeout(max(0.0, float(self.sample("uptime"))))
            self.up = False
            self.up_monitor.decrement(self.now)
            self.log("down", level="info")
            yield self.timeout(max(0.0, float(self.sample("downtime"))))
            self.up = True
            self.up_monitor.increment(self.now)
            self.log("up", level="info")

    def extra_stats(self, now):
        return {"ticks": self.ticks, "ticks_with_items": self.ticks_with_items,
                "ticks_skipped_down": self.ticks_skipped_down, "released": self.released, "batches": self.batches,
                "batch_size": self.batch_size.summary(), "batch_age": self.batch_age.summary(),
                "availability": min(1.0, self.up_monitor.time_weighted_mean(now))}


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
