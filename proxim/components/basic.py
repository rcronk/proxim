"""Base component types (CMP-7): Source, Sink, Server, Delay, Queue, Batch, Unbatch, Poller, ExternalCall."""
from __future__ import annotations

import time as _time
from typing import Any, Callable

from ..distributions import Constant
from ..engine import CountedResource
from ..errors import ModelError
from ..monitors import LevelMonitor, SampleMonitor
from .availability import Calendar, Unit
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
        "interarrival": Param("time", required=True, description="time between items (may be left out with `count`: "
                                                               "the whole population is then released at the start)"),
        "kind": Param(kind="string", default="item", description="item kind label"),
        "kinds": Param(kind="dict", description="a mix of kinds by weight in place of `kind`: "
                                                 "{urgent: 0.1, standard: 0.6, minor: 0.3}"),
        "count": Param("count", description="stop after this many items"),
        "start": Param("time", default=0.0, description="time of first possible arrival"),
        "first_at_start": Param(kind="bool", default=False, description="emit the first item at `start`"),
        "hours": Param(kind="list", description="when items arrive at all: [{days: mon-fri, from: 08:00, to: 18:00}], "
                                                "written like a Server's shifts (time 0 is Monday 00:00). "
                                                "`interarrival` is then the gap while open: the arrival clock "
                                                "stands still outside these windows"),
        "priority": Param("dimensionless", default=0.0, description="item priority (lower is more urgent)"),
        "size": Param("data", default=0.0, description="item size in bytes"),
        "work": Param("time", description="work content in seconds at speed 1"),
        "attrs": Param(kind="dict", description="per-item attributes: constants or distributions"),
        "profile": Param(kind="list", description="24 hourly weights (a day) or 168 (a week from Monday 00:00) shaping arrivals over the day; the mean rate stays "
                                                   "1/mean(interarrival) (time 0 is midnight)"),
        "schedule": Param(kind="list", description="clock times to emit one item at, every day ('07:07') or on some days "
                                                    "('mon-fri 07:07', 'sat,sun 09:00'; time 0 is Monday 00:00); replaces interarrival"),
        "burst": Param("count", description="items per arrival (a count or a distribution; default 1): a sync that "
                                            "pushes several events at once"),
        "replay": Param(kind="list", description="the items themselves, in order, in place of interarrival: "
                                                  "[{at: '1 min', work: '10 s', size: '2 MB', priority: 0, kind: x, "
                                                  "<anything else>: an item attribute}]. `at` is the time from `start`; "
                                                  "an item without it comes with the one before (the first: at `start`). "
                                                  "The Source's own work, size, priority, kind and attrs are the defaults"),
        "replay_blocks": Param("time", description="with replay: cut the list into blocks of this length (1 d) and "
                                                   "play a block drawn at random in each such period, for as long as the run lasts"),
    }
    _REPLAY_FIELDS = {"at": "time", "work": "time", "size": "data", "priority": "dimensionless"}

    def __init__(self, name, **values):
        if isinstance(values.get("kind"), dict):
            raise ModelError(f"{name}.kind: expected one name, got {values['kind']!r}; for a mix of kinds give "
                             f"`kinds` with a weight for each, like kinds: {{urgent: 0.1, standard: 0.6, minor: 0.3}}")
        mix = values.get("kinds")
        if mix is not None:
            if values.get("kind") not in (None, "item"):
                raise ModelError(f"{name}: give `kind` (one name) or `kinds` (a mix by weight), not both")
            ok = isinstance(mix, dict) and mix and all(
                isinstance(w, (int, float)) and not isinstance(w, bool) and w >= 0 for w in mix.values())
            if not ok or sum(mix.values()) <= 0:
                raise ModelError(f"{name}.kinds: expected names with weights, like {{urgent: 0.1, standard: 0.6, "
                                 f"minor: 0.3}}, got {mix!r}")
        replay = values.get("replay")
        if values.get("replay_blocks") is not None and replay is None:
            raise ModelError(f"{name}: replay_blocks cuts a `replay` list into blocks; this Source has no replay list")
        if replay is not None:
            for other in ("interarrival", "schedule", "profile", "burst"):
                if values.get(other) is not None and not (other == "interarrival" and values[other] == 0.0):
                    raise ModelError(f"{name}: replay lists the items and their times itself; it does not go with {other}")
            values["interarrival"] = 0.0      # satisfies the required param; the list drives timing
            self._replay = self._read_replay(name, replay)
        if values.get("schedule") is not None and "interarrival" not in values:
            values["interarrival"] = 86400.0  # satisfies the required param; the schedule drives timing
        if values.get("count") is not None and "interarrival" not in values and values.get("schedule") is None:
            values["interarrival"] = 0.0      # a fixed population (a closed loop's stock): all of it at the start
            values.setdefault("first_at_start", True)
        super().__init__(name, **values)
        self.fixed("replay_blocks", above=0, what=" (the length of a block, such as 1 d)")
        self._attr_values = {k: resolve_attr(v) for k, v in (self.values.get("attrs") or {}).items()}
        self._hours = None
        if self.values.get("hours") is not None:
            for other in ("schedule", "profile", "replay"):
                if self.values.get(other) is not None:
                    raise ModelError(f"{name}: hours says when the interarrival clock runs; it does not go with {other}")
            for w in self.values["hours"] if isinstance(self.values["hours"], (list, tuple)) else []:
                if isinstance(w, dict) and "capacity" in w:
                    raise ModelError(f"{name}: a window of hours has days, from and to; capacity belongs to a "
                                     "Server's shifts")
            self._hours = Calendar(self.values["hours"], 1, name, what="hours")
        prof = self.values.get("profile")
        if prof is not None:
            if not isinstance(prof, (list, tuple)) or len(prof) not in (24, 168) or any((not isinstance(w, (int, float))) or w < 0 for w in prof):
                raise ModelError(f"{name}: profile must be 24 non-negative hourly weights (a day), or 168 (a week "
                                 "from Monday 00:00)")
            if sum(prof) <= 0:
                raise ModelError(f"{name}: profile weights must not all be zero")
        sched = self.values.get("schedule")
        if sched is not None:
            from .availability import _days
            entries = []
            for t in sched:                     # '07:07', or with the days it holds on: 'mon-fri 07:07'
                days, _sep, clock = str(t).strip().rpartition(" ")
                entries.append((_clock_to_seconds(clock, name), frozenset(_days(days.strip(), name, "schedule")) if days.strip() else None))
            self._schedule_offsets = sorted(entries, key=lambda e: e[0])
            if not self._schedule_offsets:
                raise ModelError(f"{name}: schedule must list at least one clock time")

    @classmethod
    def _read_replay(cls, name, replay) -> list[dict]:
        from ..units import UnitError, to_base
        if not isinstance(replay, (list, tuple)):
            raise ModelError(f"{name}: replay must be a list of items, [{{work: '10 s'}}, {{at: '1 min', work: '2 s'}}], "
                             f"not {type(replay).__name__}")
        if not replay:
            raise ModelError(f"{name}: replay must list at least one item")
        out, last = [], 0.0
        for i, row in enumerate(replay, 1):
            if not isinstance(row, dict):
                raise ModelError(f"{name}: replay item {i} must be a mapping such as {{at: '1 min', work: '10 s'}}, not {row!r}")
            item: dict = {"attrs": {}}
            for k, v in row.items():
                if k == "kind":
                    item["kind"] = str(v)
                elif k == "attrs" and isinstance(v, dict):
                    item["attrs"].update(v)
                elif k in cls._REPLAY_FIELDS:
                    try:
                        item[k] = float(to_base(v, cls._REPLAY_FIELDS[k]))
                    except (UnitError, TypeError, ValueError) as e:
                        what = {"dimensionless": "number", "data": "size"}.get(cls._REPLAY_FIELDS[k], cls._REPLAY_FIELDS[k])
                        raise ModelError(f"{name}: replay item {i}: {k} {v!r} is not a {what} ({e})") from None
                    if k != "priority" and item[k] < 0:
                        raise ModelError(f"{name}: replay item {i}: negative {k} {v!r}")
                else:
                    # anything else is an item attribute, but not a slip of the pen for one of the fields
                    import difflib
                    near = [f for f in (*cls._REPLAY_FIELDS, "kind", "attrs")
                            if str(k).lower() == f or difflib.SequenceMatcher(None, str(k).lower(), f).ratio() >= 0.75]
                    if near:
                        raise ModelError(f"{name}: replay item {i}: {k!r} is not a field; did you mean {near[0]!r}? "
                                         f"(an item attribute of that name goes under attrs: {{{k}: ...}})")
                    item["attrs"][str(k)] = v
            at = item.setdefault("at", last)
            if at < last:
                raise ModelError(f"{name}: replay item {i} is at {at:g} s, earlier than the item before it ({last:g} s); "
                                 f"list the items in the order they arrive")
            last = at
            out.append(item)
        return out

    def _rows(self):
        """The replay list as it stands, or (replay_blocks) one block of it drawn at random for each period, without end:
        what happened within a block (bursts, quiet spells, the shape of a day) stays as it was measured."""
        length = self.param("replay_blocks")
        if length is None:
            yield from self._replay
            return
        blocks = [[] for _ in range(int(self._replay[-1]["at"] // length) + 1)]
        for row in self._replay:
            blocks[int(row["at"] // length)].append(row)
        period = 0
        while True:
            k = int(self.rng.integers(len(blocks)))
            for row in blocks[k]:
                yield {**row, "at": row["at"] + (period - k) * length}
            period += 1

    def _replayed(self):
        self._handed_out = 0
        start = self.param("start") or 0.0
        limit = self.param("count")
        for row in self._rows():
            if limit is not None and self.generated >= limit:
                return
            wait = start + row["at"] - self.now
            if wait > 0:
                yield self.timeout(wait)
            attrs = {k: self.evaluate(v) for k, v in self._attr_values.items()}
            attrs.update(row["attrs"])
            item = self.ctx.new_item(kind=row.get("kind", self.param("kind")), created=self.now,
                                     priority=row["priority"] if "priority" in row else self.sample("priority"),
                                     size=row["size"] if "size" in row else (self.sample("size") or 0.0),
                                     work=row["work"] if "work" in row else self.sample("work"), attrs=attrs)
            self.log("create", item, item_kind=item.kind)
            self.arrivals += 1
            self.generated += 1
            self._handed_out += 1
            item.enter(self.full_name, self.now)
            yield self.send("out", item)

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

    def _kind(self) -> str:
        mix = self.values.get("kinds")
        if not mix:
            return self.param("kind")
        names = list(mix)
        total = float(sum(mix.values()))
        return str(names[int(self.rng_for("kinds").choice(len(names), p=[mix[n] / total for n in names]))])

    def make_item(self) -> Item:
        attrs = {k: self.evaluate(v) for k, v in self._attr_values.items()}
        # made first, so that work, priority and size may be written from its kind and attributes
        item = self.ctx.new_item(kind=self._kind(), created=self.now, priority=0.0, size=0.0, work=None, attrs=attrs)
        item.work = self.sample("work", item)
        item.priority = self.sample("priority", item)
        item.size = self.sample("size", item) or 0.0
        self.log("create", item, item_kind=item.kind)
        return item

    def process(self):
        if self.values.get("replay") is not None:
            yield from self._replayed()
            return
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
            weights = [w / (sum(profile) / len(profile)) for w in profile]  # mean weight 1 over the day or week
            peak = max(weights)
            span = len(profile) * 3600.0
        while limit is None or self.generated < limit:
            if not (first and self.generated == 0):
                if self._hours is not None:
                    yield from self._open_time(self.sample("interarrival"))
                elif profile is None:
                    yield self.timeout(self.sample("interarrival"))
                else:
                    # Non-homogeneous arrivals by thinning: run at the peak rate, keep an arrival with
                    # probability weight(hour)/peak. The accepted process has rate weight(hour)/mean(interarrival).
                    while True:
                        yield self.timeout(self.sample("interarrival") / peak)
                        hour = int((self.now % span) // 3600.0)
                        if self.rng_for("profile").random() * peak < weights[hour]:
                            break
            yield from self._emit(limit)

    def _open_time(self, gap):
        """Let `gap` of open time pass: the clock of arrivals stands still outside the Source's hours."""
        cal = self._hours
        left = max(0.0, float(gap))
        while True:
            change = cal.next_change(self.now)
            if not cal.at(self.now + 1e-6):
                yield self.timeout(change - self.now)       # closed: wait for the doors
                continue
            if change is None or left <= change - self.now:
                yield self.timeout(left)
                return
            left -= change - self.now
            yield self.timeout(change - self.now)

    def _scheduled(self):
        limit = self.param("count")
        day = 0
        while limit is None or self.generated < limit:
            for off, days in self._schedule_offsets:
                t = day * 86400.0 + off
                if t < self.now or (days is not None and day % 7 not in days):
                    continue
                yield self.timeout(t - self.now)
                yield from self._emit(limit)
                if limit is not None and self.generated >= limit:
                    return
            day += 1

    def extra_stats(self, now):
        d = {"generated": self.generated, "arrivals": self.arrivals}
        if self.values.get("replay") is not None:
            d["replay_items"] = len(self._replay)
            d["handed_out"] = self._handed_out          # since the start, whatever the warm-up reset
        return d


@registry.register
class Sink(Component):
    """Absorbs items and records end-to-end latency."""
    type_name = "Sink"
    inputs = ["in"]
    params = {
        "keep_items": Param(kind="bool", default=False, description="keep completed items for inspection"),
        "max_items": Param("count", default=10_000, description="cap on kept items"),
        "counts_as": Param(kind="string", default="completed", choices=["completed", "lost"],
                           description="lost: what arrives here did not succeed (a failed request, a refused order): "
                                       "it has left, is not one of the completed and earns no value"),
    }

    def setup(self):
        self.completed = 0
        self.unserved = 0
        self.released_held = 0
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
        if item.meta.get("_held"):
            self.released_held += release_all(item)   # nothing leaves the model holding a unit of a resource
        item.completed_at = self.now
        if self.param("counts_as") == "lost":
            item.meta.setdefault("unserved", self.full_name)
        if item.meta.get("unserved"):
            self.unserved += 1                  # it arrived here without having been served: received, not completed
        else:
            self.completed += 1
            self.by_kind[item.kind] = self.by_kind.get(item.kind, 0) + 1
        self.latency.add(self.now - item.created)       # this Sink's own: how long what arrived here had been about
        self.latency_by_kind.setdefault(item.kind, SampleMonitor()).add(self.now - item.created)
        self.log("complete", item)
        waited = self._account_stages(item)
        if keep and len(self.items) < cap:
            self.items.append(item.to_dict())
        if item.meta.get("unserved"):
            # it gave up, turned away or was sent away, and nobody served it since: it has left, not completed
            self.ctx.item_left(item, count=count)
        else:
            self.ctx.item_completed(item, count=count, waited=waited)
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

    def _account_stages(self, item: Item) -> float:
        """Attribute this item's latency to the stages it passed through (streaming, no item kept). Returns the
        time the item spent waiting in front of stages, all told."""
        waited = 0.0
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
            w = max(0.0, enter - prev_exit)
            waited += w
            st["wait"] += w
            st["in"] += max(0.0, x - enter)
            st["n"] += 1
            prev_exit = x
        return waited

    def extra_stats(self, now):
        d = {"completed": self.completed, "by_kind": dict(self.by_kind), "latency": self.latency.summary(),
             "latency_by_kind": {k: m.summary() for k, m in self.latency_by_kind.items()},
             "stage_totals": {k: {"n": v["n"], "latency_sum": v["latency_sum"], "order": list(v["order"]),
                                  "stages": {n: dict(st) for n, st in v["stages"].items()}} for k, v in self.stage_totals.items()}}
        if self.unserved:
            d["unserved"] = self.unserved
        if self.released_held:
            d["released_held"] = self.released_held
        if self.param("keep_items"):
            d["items"] = list(self.items)
        return d


@registry.register
class Server(Component):
    """Serves items with `capacity` parallel servers, or via a shared resource."""
    type_name = "Server"
    inputs = ["in"]
    outputs = ["out", "failed", "left", "timed_out"]
    optional_outputs = ("failed", "left", "timed_out")  # failures leave by `out`; the others leave the model, when unconnected
    params = {
        "timeout": Param("time", description="how long whoever sent the item waits for this Server, queue and service "
                                             "together: at that moment the item goes on by `timed_out` (or leaves the "
                                             "model), while the Server still does the work, which is then wasted"),
        "patience": Param("time", description="how long an item waits in this Server's queue before it gives up and "
                                              "leaves by `left` (or leaves the model, when `left` is unconnected)"),
        "balk_at": Param("count", description="an arriving item that finds this many already waiting in this "
                                              "Server's queue turns away at once: it leaves by `left` and is counted "
                                              "as `balked`; 0 turns away every item that cannot be served at once"),
        "at_closing": Param(kind="string", default="keep", choices=["keep", "clear"],
                            description="with shifts: what becomes of the queue when the last server goes off duty: "
                                        "`keep` it for the next shift, or `clear` it (the items leave by `left`)"),
        "failure": Param("dimensionless", default=0.0, description="probability (or expression) that service fails; "
                                                                   "failed items leave by `failed`, or by `out` if it is unconnected"),
        "capacity": Param("count", default=1, description="parallel servers (ignored when `resource` is set)"),
        "set": Param(kind="dict", description="item attributes written when service ends: {name: value}"),
        "add": Param(kind="dict", description="amounts added to levels when service ends: {level: value}"),
        "service_time": Param("time", description="service time; defaults to item.work / speed"),
        "load_factor": Param("dimensionless", default=1.0,
                             description="multiplies each service time; an expression may read state.queue, state.busy "
                                         "and state.in_system to model slowdown under load"),
        "speed": Param("dimensionless", default=1.0, description="divides item work to get service time"),
        "resource": Param(kind="name", description="shared resource to acquire instead of own capacity"),
        "preempt": Param(kind="bool", default=False, description="preempt lower-priority holders of the resource"),
        "preempt_mode": Param(kind="string", default="resume", choices=["none", "resume", "restart"],
                              description="what to do when preempted"),
        "uptime": Param("time", description="time a server runs before it breaks down (with `downtime`); each of "
                                            "the `capacity` servers breaks down on its own"),
        "downtime": Param("time", description="time a broken server takes to repair"),
        "uptime_counts": Param(kind="string", default="clock", choices=["clock", "busy"],
                               description="what wears a server out: `clock` time, or only the time it is `busy` "
                                           "serving"),
        "breakdowns": Param(kind="string", default="each", choices=["each", "all"],
                            description="`each` server breaks down on its own; `all` go down together (a power cut)"),
        "on_breakdown": Param(kind="string", default="resume", choices=["resume", "restart"],
                              description="the item in service when its server breaks: `resume` after the repair "
                                          "with the time left, or `restart` from the beginning"),
        "shifts": Param(kind="list", description="working hours: [{days: mon-fri, from: '08:00', to: '17:00', "
                                                 "capacity: 2}]. Time 0 is Monday 00:00; `days` defaults to every "
                                                 "day, `capacity` to the Server's own; a window whose `to` is not "
                                                 "after its `from` runs past midnight. Outside every window no "
                                                 "server is on duty"),
        "off_shift": Param(kind="string", default="finish", choices=["finish", "pause"],
                           description="the item in service when its server's shift ends: `finish` it first, or "
                                       "`pause` until the server is next on duty"),
    }

    def __init__(self, name, **values):
        super().__init__(name, **values)
        v = self.values
        up, down = v.get("uptime"), v.get("downtime")
        if (up is None) != (down is None):
            have, lack = ("uptime", "downtime") if down is None else ("downtime", "uptime")
            raise ModelError(f"{name}: {have} needs {lack} too (how long a server runs, and how long a repair takes)")
        self._calendar = None
        self._gated = up is not None or v.get("shifts") is not None
        if self._gated and v.get("resource"):
            raise ModelError(f"{name}: breakdowns and shifts apply to a Server's own servers (capacity), not to a "
                             f"shared resource; drop `resource` or the availability settings")
        if v.get("shifts") is not None:
            Calendar(v["shifts"], self._own_capacity(10 ** 9), name)       # refuse a bad calendar where it is written
        for key, least in (("uptime", "more than nothing"), ("downtime", "nothing or more")):
            val = v.get(key)
            const = val.value if isinstance(val, Constant) else val if isinstance(val, (int, float)) else None
            if const is not None and (const < 0 or (key == "uptime" and const == 0)):
                raise ModelError(f"{name}: {key} must be {least}, not {const}")
        val = v.get("patience")
        const = val.value if isinstance(val, Constant) else val if isinstance(val, (int, float)) else None
        if const is not None and const < 0:
            raise ModelError(f"{name}: patience must be nothing or more, not {const}")
        if v.get("balk_at") is not None:
            try:
                n = float(self.param("balk_at"))
            except (TypeError, ValueError):
                n = -1.0
            if n < 0 or n != int(n):
                raise ModelError(f"{name}: balk_at is a whole number of items already waiting, 0 or more, "
                                 f"not {self.raw_values.get('balk_at')!r}")
        if up is not None and self.param("uptime_counts") == "busy" and self.param("breakdowns") == "all":
            raise ModelError(f"{name}: `breakdowns: all` takes every server down at once, which goes by the clock; "
                             "it does not go with `uptime_counts: busy`")

    def check(self) -> list[str]:
        """Settings that are written but do nothing."""
        v, raw, out = self.values, self.raw_values, []
        if v.get("shifts") is None and self.param("off_shift") != "finish":
            out.append("off_shift does nothing without shifts")
        if v.get("shifts") is None and self.param("at_closing") != "keep":
            out.append("at_closing does nothing without shifts")
        if v.get("uptime") is None:
            for key, default in (("on_breakdown", "resume"), ("uptime_counts", "clock"), ("breakdowns", "each")):
                if raw.get(key) not in (None, default):
                    out.append(f"{key} does nothing without uptime and downtime")
        return out

    def _own_capacity(self, unknown: int) -> int:
        try:
            return int(self.param("capacity") or 1)
        except (ModelError, TypeError, ValueError):
            return unknown                  # a reference or expression, known once the model is bound

    def setup(self):
        self.busy = LevelMonitor(self.now)
        self.waiting = LevelMonitor(self.now)
        self.resource_wait = SampleMonitor()      # how long each item waited for a unit of the shared resource
        self.service = SampleMonitor()
        self.preempted = 0
        self.withdrawn = 0
        self.withdrawn_work = 0.0
        self.failed = 0
        self.breakdowns = 0
        self.interrupted = 0        # jobs stopped by a breakdown
        self.withdrawn = 0          # items called back while here (a step of a job that a newer job replaced)
        self.withdrawn_work = 0.0   # time already spent on them
        self.paused = 0             # jobs stopped by the end of a shift
        self.closures = 0           # times the last server went off duty
        self.held_over = 0          # items waiting or in hand at those times
        self.lost_work = 0.0
        self.left = 0               # items that gave up waiting, turned away, or were sent away at a closing
        self.balked = 0             # of those, the ones that turned away on arrival
        self.left_wait = SampleMonitor()
        self.timed_out = 0          # items whose sender stopped waiting (timeout)
        self.timed_out_work = 0.0   # service given to them all the same
        self._units = []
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
        if self._gated:
            cap = self._res.capacity
            self._units = [Unit(self.engine, i) for i in range(cap)]
            self.down = LevelMonitor(self.now)          # servers broken
            self.on_duty = LevelMonitor(self.now, cap)  # servers the calendar has on duty
            self.able = LevelMonitor(self.now, cap)     # servers that can work: in order, and on duty or finishing
            if self.values.get("shifts") is not None:
                self._calendar = Calendar(self.values["shifts"], cap, self.full_name)
                self._set_duty(self._calendar.at(self.now))
                self.closures = self.held_over = 0      # starting off duty is not a closing

    def reset_extra(self, now):
        self.busy.reset(now)
        self.waiting.reset(now)
        self.resource_wait.reset()
        self.service.reset()
        self.preempted = 0
        self.withdrawn = 0
        self.withdrawn_work = 0.0
        self.timed_out = 0
        self.timed_out_work = 0.0
        self.failed = 0
        self.breakdowns = 0
        self.interrupted = 0
        self.paused = 0
        self.closures = 0
        self.held_over = 0
        self.lost_work = 0.0
        self.left = self.balked = 0
        self.left_wait.reset()
        if self._gated:
            self.down.reset(now)
            self.on_duty.reset(now)
            self.able.reset(now)
        if not self._shared:
            self._res.reset(now)

    # -- breakdowns and shifts (CMP-10, CMP-11) ------------------------------
    def _recount(self) -> None:
        now = self.now
        finish = self.param("off_shift") == "finish"
        self.down.record(now, sum(1 for u in self._units if not u.up))
        self.on_duty.record(now, sum(1 for u in self._units if u.on_duty))
        self.able.record(now, sum(1 for u in self._units if u.up and (u.on_duty or (finish and u.serving))))

    def _set_duty(self, n: int) -> None:
        if n == 0 and any(u.on_duty for u in self._units) and self.in_ports:
            q = self.in_ports["in"].queue
            if q is not None and self.param("at_closing") == "clear":
                for item in q.waiting():
                    self._give_up(item)
            held = (len(q) if q is not None else 0) + sum(1 for u in self._units if u.serving)
            self.closures += 1
            self.held_over += held
        for u in self._units:
            duty = u.index < n
            if duty != u.on_duty:
                u.on_duty = duty
                u.notify()
        self._recount()

    def _set_up(self, units, up: bool) -> None:
        for u in units:
            if u.up != up:
                u.up = up
                u.notify()
        self._recount()

    # -- items that give up -------------------------------------------------
    def _watch_queue(self) -> None:
        """Time each item's patience from the moment it joins the queue."""
        q = self.in_ports["in"].queue
        patient, balk = self.values.get("patience") is not None, self.values.get("balk_at")
        timed = self.values.get("timeout") is not None
        if q is None or (not patient and balk is None and not timed) or self._shared:
            return
        balk = None if balk is None else int(self.param("balk_at"))

        def joined(item):
            # the queue calls this only for an item that has to wait, with the item already counted in it
            # (a free server about to take one of them is not a queue: those are not counted)
            if timed:
                self._start_call(item)
            if balk is not None and len(q) - 1 - len(q._getters) >= balk:
                # decided when the instant is over: a server that comes free at this very moment takes it first
                look = self.engine.event()
                look._ok, look._value = True, None
                look.callbacks.append(lambda _e, item=item: q.ahead_of(item) is not None and q.ahead_of(item) >= balk
                                      and self._give_up(item, balked=True))
                self.engine._env.schedule(look, 2, 0.0)
            if patient:
                limit = max(0.0, float(self.sample("patience", item)))
                # this wait's own clock: an item that is served and comes back to this queue later starts another,
                # and the first must not then act on it
                mine = item.meta["_tired"] = object()
                self.engine.timeout(limit).callbacks.append(
                    lambda _e, item=item, mine=mine: item.meta.get("_tired") is mine and self._give_up(item))
        q.on_enter = joined

    def _give_up(self, item, balked: bool = False) -> None:
        waited = self.in_ports["in"].queue.remove(item)
        if waited is None:
            return                              # already being served, or already gone
        self._leave(item, waited, balked)

    def _start_call(self, item) -> None:
        """Whoever sent the item waits `timeout` from now and no longer."""
        if "_call" in item.meta:
            return
        mine = item.meta["_call"] = object()
        limit = max(0.0, float(self.sample("timeout", item)))
        self.engine.timeout(limit).callbacks.append(
            lambda _e, item=item, mine=mine: item.meta.get("_call") is mine and self._time_out(item))

    def _time_out(self, item) -> None:
        """The sender stops waiting: the request goes on as a copy, and what stays here is work nobody waits for."""
        item.meta.pop("_call", None)
        on = self.ctx.copy_item(item)
        for k in ("_tired", "_waits", "_ghost"):
            on.meta.pop(k, None)
        item.meta.pop("_held", None)                # units it took at a Seize go on with the request
        item.meta["_ghost"] = True
        if item.history and item.history[-1][2] is None:
            on.history.append(list(item.history[-1]))
        self.timed_out += 1
        self.log("timed_out", on, level="debug")
        if self.out_ports["timed_out"].target is not None:
            self.engine.process(self._send_timed_out(on))
        else:
            on.meta["unserved"] = self.full_name
            on.exit(self.now)
            self.ctx.item_left(on)

    def _send_timed_out(self, item):
        yield self.send("timed_out", item)
        self.out_count -= 1                     # it was not served: `out` counts the served

    def _forget(self, item) -> None:
        """What is left here of a request that timed out goes no further."""
        item.exit(self.now)
        self.ctx.item_absorbed(item)

    def _leave(self, item, waited: float, balked: bool = False) -> None:
        item.meta.pop("_call", None)
        if item.meta.pop("_ghost", None):           # nobody waits for it any more: it has already been counted
            self._forget(item)
            return
        self.left += 1
        item.meta["unserved"] = self.full_name      # until a Server serves it: a Sink does not count it as completed
        if balked:
            self.balked += 1                    # it never waited: its zero is kept out of the waits of those who did
        else:
            self.left_wait.add(waited)
        item.enter(self.full_name, self.now)
        self.log("left", item, level="debug", waited=waited)
        if self.out_ports["left"].target is not None:
            self.engine.process(self._send_left(item))
        else:
            item.exit(self.now)
            self.ctx.item_left(item)

    def _send_left(self, item):
        yield self.send("left", item)
        self.out_count -= 1                     # it was not served: `out` counts the served

    def _run_calendar(self):
        cal = self._calendar
        while True:
            at = cal.next_change(self.now)
            if at is None:
                return
            yield self.timeout(max(0.0, at - self.now))
            n = cal.at(self.now + 1e-6)
            self.log("shift", level="info", on_duty=n)
            self._set_duty(n)

    def _run_breakdowns(self, units):
        while True:
            up = max(0.0, float(self.sample("uptime")))
            yield self.timeout(up)
            self.breakdowns += 1
            self.log("down", level="info")
            self._set_up(units, False)
            down = max(0.0, float(self.sample("downtime")))
            if up + down <= 0:
                raise ModelError(f"{self.full_name}: uptime and downtime are both zero: it would break down for ever "
                                 "without time passing")
            yield self.timeout(down)
            self.log("up", level="info")
            self._set_up(units, True)

    def _repair_if_worn(self, u):
        """With uptime counted in working time: draw the next life, and repair once it is used up."""
        if self.values.get("uptime") is None or self.param("uptime_counts") != "busy":
            return
        if u.life is not None and u.life <= 1e-9:
            self.breakdowns += 1
            self.log("down", level="info")
            self._set_up([u], False)
            yield self.timeout(max(0.0, float(self.sample("downtime"))))
            self.log("up", level="info")
            self._set_up([u], True)
            u.life = None
        if u.life is None:
            u.life = max(0.0, float(self.sample("uptime")))

    def _gated_worker(self, u):
        queue_of = self.in_ports["in"]
        while True:
            yield from self._repair_if_worn(u)
            while not (u.up and u.on_duty):
                yield u.changed()
            get = self.receive("in")
            yield self.engine.any_of([get, u.changed()])
            if not get.triggered:
                queue_of.queue.cancel(get)          # went off duty or broke while idle: leave the item queued
                continue
            item = yield get
            yield from self._do_service(item, u)

    def _gated_service(self, item, duration, u, gone=None):
        """Serve for `duration` of working time on unit `u`, stopping while it is broken or off shift."""
        finish = self.param("off_shift") == "finish"
        restart = self.param("on_breakdown") == "restart"
        by_use = self.values.get("uptime") is not None and self.param("uptime_counts") == "busy"
        tiny = 1e-9 * max(1.0, duration)
        remaining = duration
        served = 0.0
        start_logged = False
        u.serving = True
        self._recount()
        while True:
            yield from self._repair_if_worn(u)
            while not (u.up and (u.on_duty or finish)):
                yield u.changed()
            step = min(remaining, u.life) if by_use else remaining
            if start_logged:
                self.log("resume", item, level="debug")
            start_logged = True
            self.busy.increment(self.now)
            start = self.now
            done = self.timeout(step)
            while True:
                yield self.engine.any_of([done, u.changed()] + ([gone] if gone is not None else []))
                if done.processed or not (u.up and (u.on_duty or finish)) or (gone is not None and gone.triggered):
                    break
            self.busy.decrement(self.now)
            elapsed = self.now - start
            served += elapsed
            remaining -= elapsed
            if by_use:
                u.life -= elapsed
            if remaining <= tiny or (gone is not None and gone.triggered):
                break
            broke = not u.up or (by_use and u.life <= 1e-9)
            if broke:
                self.interrupted += 1
            else:
                self.paused += 1
            self.log("pause", item, level="debug", why="breakdown" if broke else "end of shift",
                     left=remaining if not (restart and broke) else duration)
            if restart and broke:
                self.lost_work += served
                remaining = duration
                served = 0.0
        u.serving = False
        self._recount()
        return served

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
        self._watch_queue()
        if self._shared:
            while True:
                item = yield self.receive("in")
                self.engine.process(self._serve_shared(item))
        elif self._gated:
            if self._calendar is not None:
                self.engine.process(self._run_calendar())
            if self.values.get("uptime") is not None and self.param("uptime_counts") == "clock":
                if self.param("breakdowns") == "all":
                    self.engine.process(self._run_breakdowns(self._units))
                else:
                    for u in self._units:
                        self.engine.process(self._run_breakdowns([u]))
            for u in self._units:
                self.engine.process(self._gated_worker(u))
            yield from ()
        else:
            for _ in range(self._res.capacity):
                self.engine.process(self._worker())
            yield from ()

    def _worker(self):
        while True:
            item = yield self.receive("in")
            yield from self._do_service(item)

    def _serve_shared(self, item):
        if self._res.in_use.current >= self._res.capacity:      # a free unit is taken at once: that is not a wait
            balk = self.values.get("balk_at")
            if balk is not None and self.waiting.current >= int(self.param("balk_at")):
                self.in_count -= 1              # it turned away at the door: counted among the arrived, not the taken in
                self._leave(item, 0.0, balked=True)
                return
            item.meta["_waits"] = True
            self.waiting.increment(self.now)
        yield from self._do_service(item)

    def _do_service(self, item, unit=None):
        item.meta.pop("unserved", None)             # it left another Server's queue, and is served here after all
        if self.values.get("timeout") is not None and not item.meta.get("_ghost"):
            self._start_call(item)
        w = item.meta.get("withdraw")
        gone = w.event if w is not None else None
        if gone is not None and gone.triggered:     # called back on its way here: nothing to do
            if self._shared:
                self._stop_waiting(item)
            self._withdrawn(item, 0.0)
            return
        duration = self.service_time(item)
        mode = self.param("preempt_mode")
        if self._shared:
            asked = self.now
            got = []
            tired = None
            if item.meta.get("_waits") and self.values.get("patience") is not None:
                tired = self.timeout(max(0.0, float(self.sample("patience", item))))

            def _acquired(first):
                if first:
                    got.append(True)
                    self.resource_wait.add(self.now - asked)
                    self._stop_waiting(item)
                    self.busy.increment(self.now)
            served = yield from self.hold(self._res, duration, priority=item.priority, preempt=self.param("preempt"),
                                          mode=mode if mode != "none" else "resume", item=item, on_acquire=_acquired,
                                          gone=gone, give_up=tired)
            if got:
                self.busy.decrement(self.now)
            else:
                self._stop_waiting(item)    # called back, or out of patience, while it waited for the resource
                if not (gone is not None and gone.triggered):
                    self.in_count -= 1
                    self._leave(item, self.now - asked)
                    return
        elif unit is not None:
            served = yield from self._gated_service(item, duration, unit, gone)
        elif gone is not None:
            self.busy.increment(self.now)
            began = self.now
            yield self.engine.any_of([self.timeout(duration), gone])
            served = self.now - began
            self.busy.decrement(self.now)
        else:
            self.busy.increment(self.now)
            yield self.timeout(duration)
            served = duration
            self.busy.decrement(self.now)
        if gone is not None and gone.triggered:
            self._withdrawn(item, served)
            return
        item.meta.pop("_call", None)
        if item.meta.pop("_ghost", None):           # its sender stopped waiting: the work was done for nobody
            self.timed_out_work += served
            self._forget(item)
            return
        self.service.add(served)
        item.meta["service_time"] = item.meta.get("service_time", 0.0) + served
        self.apply_set(item)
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

    def _stop_waiting(self, item) -> None:
        if item.meta.pop("_waits", None):
            self.waiting.decrement(self.now)

    def _withdrawn(self, item, served: float) -> None:
        """The item was called back while here: it goes no further, and the time spent on it stays spent."""
        self.withdrawn += 1
        self.withdrawn_work += served
        item.meta["service_time"] = item.meta.get("service_time", 0.0) + served
        self.log("withdrawn", item, level="debug", served=served)
        item.exit(self.now)
        self.ctx.item_absorbed(item)

    def extra_stats(self, now):
        cap = self._res.capacity if not self._shared else None
        busy_mean = self.busy.time_weighted_mean(now)
        d = {"busy": self.busy.summary(now), "service": self.service.summary(), "preempted": self.preempted,
             "failed": self.failed, "capacity": cap, "resource": self.param("resource")}
        if self.withdrawn:
            d["withdrawn"] = self.withdrawn
            d["withdrawn_work"] = self.withdrawn_work
        if self.values.get("timeout") is not None:
            d["timed_out"] = self.timed_out
            d["timed_out_work"] = self.timed_out_work
        if (self.values.get("patience") is not None or self.values.get("balk_at") is not None
                or self.param("at_closing") == "clear"):
            d["left"] = self.left
            if self.values.get("balk_at") is not None:
                d["balked"] = self.balked
            d["left_wait"] = self.left_wait.summary()
            q = self.in_ports["in"].queue
            arrived = q.accepted if q is not None else self.in_count + self.left   # served, left, or still waiting
            d["arrived"] = arrived
            d["left_share"] = self.left / arrived if arrived else 0.0
        if self._gated:
            able = self.able.time_weighted_mean(now)
            # of the servers that could work: a desk staffed eight hours a day is full at 1.0, not at 0.33
            d["utilization"] = min(1.0, busy_mean / able) if able > 0 else 0.0
            d["utilization_of_clock"] = busy_mean / cap
            d["able"] = able / cap
            if self.values.get("uptime") is not None:
                d["interrupted"] = self.interrupted
                d["availability"] = 1.0 - self.down.time_weighted_mean(now) / cap
                d["breakdowns"] = self.breakdowns
                d["lost_work"] = self.lost_work
            if self._calendar is not None:
                d["on_duty"] = self.on_duty.time_weighted_mean(now) / cap
                d["paused"] = self.paused
                d["closures"] = self.closures
                d["held_over"] = self.held_over
        elif cap:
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
            d["wait"] = self.resource_wait.summary()     # nothing waits at the port: the wait is for the resource
        return d


@registry.register
class Delay(Component):
    """Delays every item independently (unlimited concurrency)."""
    type_name = "Delay"
    inputs = ["in"]
    outputs = ["out"]
    params = {"delay": Param("time", required=True, description="delay per item"),
              "set": Param(kind="dict", description="item attributes written when the delay ends"),
              "add": Param(kind="dict", description="amounts added to levels when the delay ends")}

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
        self.apply_set(item)
        yield self.send("out", item)

    def extra_stats(self, now):
        return {"in_flight": self.in_flight.summary(now)}


def held_by(item: Item) -> dict:
    """The shared resources an item holds from a Seize: {resource name: [resource, grant]}."""
    return item.meta.setdefault("_held", {})


def release_all(item: Item) -> int:
    """Give back everything the item holds; how many units that was."""
    held = item.meta.pop("_held", None) or {}
    for res, grants in held.values():
        for g in grants:
            res.release(g)
    return sum(len(g) for _r, g in held.values())


@registry.register
class Seize(Component):
    """An item waits here for a unit of a shared resource and leaves holding it, through whatever components
    follow, until a Release of that resource (or a Sink)."""
    type_name = "Seize"
    inputs = ["in"]
    outputs = ["out", "left"]
    optional_outputs = ("left",)
    params = {"resource": Param(kind="name", required=True, description="shared resource (exclusive or counted) a "
                                                                         "unit of which the item takes and keeps"),
              "patience": Param("time", description="how long an item waits for a unit before it gives up and leaves "
                                                    "by `left` (or the model, when `left` goes nowhere)")}

    def setup(self):
        name = self.param("resource")
        if name not in self.ctx.resources:
            raise ModelError(f"{self.full_name}: unknown resource {name!r}")
        self._res = self.ctx.resources[name]
        if not hasattr(self._res, "request"):
            raise ModelError(f"{self.full_name}: resource {name!r} is shared by rate (processor sharing); a Seize "
                             f"takes a unit of an exclusive or counted resource")
        self.waiting = LevelMonitor(self.now)
        self.wait = SampleMonitor()
        self.left_wait = SampleMonitor()
        self.seized = 0
        self.left = 0

    def reset_extra(self, now):
        self.waiting.reset(now)
        self.wait.reset()
        self.left_wait.reset()
        self.seized = 0
        self.left = 0

    def process(self):
        while True:
            item = yield self.receive("in")
            self.engine.process(self._take(item))

    def _take(self, item):
        asked = self.now
        self.waiting.increment(asked)
        grant = self._res.request(priority=item.priority).event
        if self.values.get("patience") is None or grant.triggered:
            yield grant
        else:
            yield self.engine.any_of([grant, self.timeout(max(0.0, float(self.sample("patience", item))))])
            if not grant.triggered:                     # out of patience: it takes its request back and leaves
                self._res.release(grant)
                self.waiting.decrement(self.now)
                self.left += 1
                self.left_wait.add(self.now - asked)
                item.meta["unserved"] = self.full_name
                self.log("left", item, level="debug", waited=self.now - asked)
                if self.out_ports["left"].target is not None:
                    yield self.send("left", item)
                    self.out_count -= 1
                else:
                    item.exit(self.now)
                    self.ctx.item_left(item)
                return
        self.waiting.decrement(self.now)
        self.wait.add(self.now - asked)
        self.seized += 1
        if item.history and item.history[-1][2] is None:
            item.history[-1][1] = self.now          # the time spent waiting for the unit is a wait, not work here
        held_by(item).setdefault(self._res.name, [self._res, []])[1].append(grant)
        yield self.send("out", item)

    def extra_stats(self, now):
        w = self.waiting.summary(now)               # items waiting here for a unit: this component's queue
        d = {"resource": self.param("resource"), "seized": self.seized, "wait": self.wait.summary(),
             "queue_length": {"mean": w["mean"], "max": w["max"], "current": w["current"]}}
        if self.values.get("patience") is not None:
            d.update({"left": self.left, "left_wait": self.left_wait.summary(),
                      "left_share": self.left / (self.left + self.seized) if self.left + self.seized else 0.0})
        return d


@registry.register
class Release(Component):
    """Gives back the unit of a shared resource an item took at a Seize."""
    type_name = "Release"
    inputs = ["in"]
    outputs = ["out"]
    params = {"resource": Param(kind="name", required=True, description="the resource to give back"),
              "if_not_held": Param(kind="string", default="error", choices=["error", "pass"],
                                   description="an item that holds no unit of it stops the run, or passes")}

    def setup(self):
        name = self.param("resource")
        if name not in self.ctx.resources:
            raise ModelError(f"{self.full_name}: unknown resource {name!r}")
        self.released = 0
        self.not_held = 0

    def reset_extra(self, now):
        self.released = self.not_held = 0

    def process(self):
        name = self.param("resource")
        strict = self.param("if_not_held") == "error"
        while True:
            item = yield self.receive("in")
            held = item.meta.get("_held") or {}
            if held.get(name) and held[name][1]:
                res, grants = held[name]
                res.release(grants.pop(0))
                if not grants:
                    del held[name]
                self.released += 1
            elif strict:
                raise ModelError(f"{self.full_name}: item {item.id} ({item.kind}) holds no unit of {name!r}; it came "
                                 f"by {' > '.join(h[0] for h in item.history[-6:])}. Put a Seize of {name!r} on "
                                 f"every way here, or set if_not_held: pass")
            else:
                self.not_held += 1
            yield self.send("out", item)

    def extra_stats(self, now):
        return {"resource": self.param("resource"), "released": self.released, "not_held": self.not_held}


@registry.register
class Take(Component):
    """An item waits here until a level holds the amount it needs, takes it, and goes on: stock, tokens of a rate
    limit, what is left of a quota. Items are served in the order they came; the first waits for its amount
    before any behind it is looked at."""
    type_name = "Take"
    inputs = ["in"]
    outputs = ["out"]
    params = {"level": Param(kind="name", required=True, description="the level to take from"),
              "amount": Param(default=1, description="how much each item takes: a number, a distribution or an "
                                                     "expression over the item"),
              "order": Param(kind="string", default="arrival", choices=["arrival", "priority", "fits"],
                             description="who is served next: `arrival` (first come, first served: the first waits for "
                                         "its amount before any behind it is looked at), `priority` (the waiting item "
                                         "with the lowest item.priority, even one that came later), or `fits` (the "
                                         "first in line whose amount is there goes past one that cannot be met)")}

    def setup(self):
        self._line = []                 # with an order of its own: (priority, seq, item, amount, since when)
        self._came = None
        name = self.param("level")
        if name not in self.ctx.levels:
            raise ModelError(f"{self.full_name}: takes from {name!r}, which is not one of the model's levels "
                             f"({', '.join(self.ctx.levels.names()) or 'none declared'})")
        self.waiting = LevelMonitor(self.now)
        self.wait = SampleMonitor()
        self.taken = 0.0
        self.short = 0
        self.head = None                # (amount, since when) of the item now waiting at the head of the line

    def reset_extra(self, now):
        self.waiting.reset(now)
        self.wait.reset()
        self.taken = 0.0
        self.short = 0

    def _never(self, item, amount):
        name, levels = self.param("level"), self.ctx.levels
        if levels.next_reset(name, self.now) is not None and levels.start_of(name) < amount:
            raise ModelError(f"{self.full_name}: item {item.id} needs {amount:g} of {name!r}, which goes "
                             f"back to {levels.start_of(name):g} each period: it can never have that much")
        if levels.holds(name) is not None and levels.holds(name) < amount:
            raise ModelError(f"{self.full_name}: item {item.id} needs {amount:g} of {name!r}, which holds "
                             f"at most {levels.holds(name):g}: it can never have that much")

    def _in_its_own_order(self):
        """`priority` or `fits`: everyone waits in one line here, and the next is chosen each time something changes."""
        name, levels, by_priority = self.param("level"), self.ctx.levels, self.param("order") == "priority"
        while True:
            here = getattr(levels, name)
            if by_priority:
                pick = min(self._line, key=lambda e: e[:2], default=None)
                if pick is not None and pick[3] > here:
                    pick = None
            else:
                pick = next((e for e in self._line if e[3] <= here), None)
            if pick is not None:
                _, _, item, amount, asked = pick
                self._line.remove(pick)
                self.waiting.decrement(self.now)
                if self.now > asked:
                    self.short += 1
                    if item.history and item.history[-1][2] is None:
                        item.history[-1][1] = self.now
                self.wait.add(self.now - asked)
                levels.take(name, amount, self.now)
                self.taken += amount
                first = min(self._line, key=lambda e: e[:2] if by_priority else e[1], default=None)
                self.head = (first[3], first[4]) if first else None
                yield self.send("out", item)
                continue
            self._came = self.engine.event()
            events = [self._came]
            if self._line:
                events.append(levels.changed(name))
                left = levels.next_reset(name, self.now)
                if left is not None:
                    events.append(self.engine.timeout(left))
            yield self.engine.any_of(events)

    def _join_the_line(self):
        name, by_priority, seq = self.param("level"), self.param("order") == "priority", 0
        while True:
            item = yield self.receive("in")
            amount = float(self.sample("amount", item))
            if amount < 0:
                raise ModelError(f"{self.full_name}: an item cannot take {amount:g} of {name!r}; an amount is 0 or more")
            self._never(item, amount)
            seq += 1
            self._line.append((item.priority, seq, item, amount, self.now))
            self.waiting.increment(self.now)
            first = min(self._line, key=lambda e: e[:2] if by_priority else e[1])
            self.head = (first[3], first[4])
            if self._came is not None and not self._came.triggered:
                self._came.succeed()

    def process(self):
        name = self.param("level")
        levels = self.ctx.levels
        if self.param("order") != "arrival":
            self.engine.process(self._in_its_own_order())
            yield from self._join_the_line()
        while True:
            item = yield self.receive("in")
            amount = float(self.sample("amount", item))
            if amount < 0:
                raise ModelError(f"{self.full_name}: an item cannot take {amount:g} of {name!r}; an amount is 0 or more")
            # it has been waiting since it left the component before, in line behind those ahead of it
            asked = item.history[-2][2] if len(item.history) >= 2 and item.history[-2][2] is not None else self.now
            if getattr(levels, name) < amount:
                self.waiting.increment(self.now)
                self.head = (amount, asked)
                while getattr(levels, name) < amount:
                    left = levels.next_reset(name, self.now)
                    if left is not None and levels.start_of(name) < amount:
                        raise ModelError(f"{self.full_name}: item {item.id} needs {amount:g} of {name!r}, which goes "
                                         f"back to {levels.start_of(name):g} each period: it can never have that much")
                    if levels.holds(name) is not None and levels.holds(name) < amount:
                        raise ModelError(f"{self.full_name}: item {item.id} needs {amount:g} of {name!r}, which holds "
                                         f"at most {levels.holds(name):g}: it can never have that much")
                    change = levels.changed(name)
                    yield change if left is None else self.engine.any_of([change, self.engine.timeout(left)])
                self.waiting.decrement(self.now)
                self.head = None
                if item.history and item.history[-1][2] is None:
                    item.history[-1][1] = self.now      # the time spent waiting for the amount is a wait
            self.wait.add(self.now - asked)
            if self.now > asked:
                self.short += 1                         # it had to wait, at the head of the line or behind it
            levels.take(name, amount, self.now)
            self.taken += amount
            yield self.send("out", item)

    def extra_stats(self, now):
        w, q = self.waiting.summary(now), self.queue_stats(now)["queue_length"]     # the first in line, and those behind
        stuck = {}
        if self.head is not None:       # the first in line at the end: what it wants, how long it has waited, what is there
            stuck = {"stuck": {"amount": self.head[0], "waited": now - self.head[1],
                               "level_holds": getattr(self.ctx.levels, self.param("level"))}}
        return {"level": self.param("level"), "taken": self.taken, "short": self.short, "wait": self.wait.summary(),
                **stuck, "queue_length": {"mean": w["mean"] + q["mean"], "max": w["max"] + q["max"],
                                 "current": w["current"] + q["current"]}}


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
    """Releases the children of a batch item. With `carrier` connected, the item that carried them goes on by that
    output once they have left (a run that took others' items along and has its own way to go)."""
    type_name = "Unbatch"
    inputs = ["in"]
    outputs = ["out", "carrier"]
    optional_outputs = ("carrier",)

    def process(self):
        while True:
            b = yield self.receive("in")
            carries_on = self.out_ports["carrier"].target is not None
            if not carries_on:
                self.ctx.item_absorbed(b)
            # Carry the stages the batch passed through into each child (closed entries only),
            # so a latency breakdown attributes the batch's service to the children.
            carried = [h for h in b.history if h[2] is not None]
            for child in b.children:
                last = child.history[-1][0] if child.history else None
                child.history.extend([list(h) for h in carried if not (h[0] == last and h[1] == h[2])])
                child.enter(self.full_name, self.now)
                yield self.send("out", child)
            if carries_on:
                b.children = []
                yield self.send("carrier", b)


@registry.register
class Poller(Component):
    """Releases queued items only at periodic ticks: a cron job, a sync timer, a polling loop.

    Items that arrive between ticks wait for the next one. Each busy tick first pays
    `overhead` (the fetch/compare cost), then releases every item that was waiting at
    tick time, either individually or as one batch item (one run handles them all).
    `uptime`/`downtime` make the poller intermittently unavailable (a PC that is off);
    ticks that fall in a down period are skipped and the items keep waiting.
    An item that arrives at `flush` (another job that deals with whatever is pending, such as a scheduled run)
    takes everything waiting with it, as its children, and leaves by `flushed`; an Unbatch with `carrier`
    connected separates them again.
    """
    type_name = "Poller"
    inputs = ["in", "flush"]
    optional_inputs = ("flush",)
    outputs = ["out", "flushed"]
    optional_outputs = ("flushed",)
    params = {
        "period": Param("time", description="time between ticks (may be a distribution); without one nothing leaves "
                                           "by a tick and `flush` must be connected: only an item arriving there "
                                           "takes what is waiting"),
        "offset": Param("time", default=0.0, description="time of the first tick"),
        "overhead": Param("time", default=0.0, description="time spent per busy tick before releasing items"),
        "mode": Param(kind="string", default="individual", choices=["individual", "batch"],
                      description="release items one by one, or as a single batch item"),
        "kind": Param(kind="string", default="batch", description="item kind for batch mode"),
        "uptime": Param("time", description="time up before going down (enables availability modelling)"),
        "downtime": Param("time", description="time down before coming back up"),
        "take_late": Param(kind="bool", default=False, description="items that arrive during the overhead go with the tick"),
        "min_age": Param("time", description="a tick releases only once the oldest waiting item is this old"),
        "urgent_kinds": Param(kind="list", description="kinds a faster check looks for; finding one releases all waiting"),
        "urgent_period": Param("time", description="time between the faster checks"),
    }

    def __init__(self, name, **values):
        super().__init__(name, **values)
        if bool(self.values.get("urgent_kinds")) != (self.values.get("urgent_period") is not None):
            raise ModelError(f"{name}: urgent_kinds and urgent_period go together (the kinds a faster check "
                             f"looks for, and how often it looks)")
        self.fixed("period", above=0, what=" (the time between ticks)")
        self.fixed("urgent_period", above=0, what=" (the time between the faster checks)")
        self.fixed("min_age", at_least=0)
        self.fixed("overhead", at_least=0)

    def check(self) -> list[str]:
        period, fast = self.fixed("period"), self.fixed("urgent_period")
        if period is not None and fast is not None and fast >= period:
            return [f"urgent_period ({fast:g} s) is not shorter than period ({period:g} s): the faster check never "
                    f"comes before a tick"]
        return []

    def setup(self):
        self.urgent_ticks = 0
        self.urgent_ticks_with_items = 0
        self.flushes = self.flushed = 0
        self._taking = False            # a tick or a flush is taking the waiting items: the other leaves them alone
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
        self.urgent_ticks = self.urgent_ticks_with_items = 0
        self.flushes = self.flushed = 0
        self.released = self.batches = 0
        self.up_monitor.reset(now)  # keeps the current level
        self.batch_size.reset()
        self.batch_age.reset()

    def process(self):
        if self.values.get("uptime") is not None and self.values.get("downtime") is not None:
            self.engine.process(self._availability())
        if self.in_ports["flush"].queue is not None:
            if self.out_ports["flushed"].target is None:
                raise ModelError(f"{self.full_name}: flush is connected, so flushed must be too (where the item that "
                                 f"took the waiting items goes)")
            self.engine.process(self._flush())
        if self.values.get("period") is None:
            if self.in_ports["flush"].queue is None:
                raise ModelError(f"{self.full_name}: give a period (the time between ticks), or connect flush so that "
                                 f"an item arriving there takes what is waiting")
            yield self.engine.event()       # no ticks: only a flush takes anything
        offset = self.param("offset") or 0.0
        if offset > 0:
            yield self.timeout(offset)
        queue_port = self.in_ports["in"]
        urgent = set(self.values.get("urgent_kinds") or [])
        tick_at = self.now
        check_at = self.now + max(0.0, float(self.sample("urgent_period"))) if urgent else float("inf")
        while True:
            regular = tick_at <= check_at       # a check that falls on a tick is the tick
            if regular:
                self.ticks += 1
            else:
                self.urgent_ticks += 1
            if not self.up:
                if regular:
                    self.ticks_skipped_down += 1
                self.log("tick_down")
            else:
                q = queue_port.queue
                n = len(q) if q is not None else 0
                if n and not (urgent and any(e[-1].kind in urgent for e in q._items)):
                    hold = self.param("min_age") if regular else None
                    if not regular or (hold and self.now - min(e[-2] for e in q._items) < hold):
                        n = 0           # a check found nothing urgent, or the oldest item is still too young
                if n:
                    if regular:
                        self.ticks_with_items += 1
                    else:
                        self.urgent_ticks_with_items += 1
                    self.log("tick", n=n)
                    overhead = self.sample("overhead") or 0.0
                    if overhead > 0:
                        yield self.timeout(overhead)
                        # what came in during the overhead goes with this tick (take_late); what a flush took
                        # meanwhile is gone
                        n = len(q) if self.param("take_late") else min(n, len(q))
                    while self._taking:
                        yield self.timeout(0)
                    n = min(n, len(q))
                    self._taking = True
                    items = []
                    for _ in range(n):
                        items.append((yield self.receive("in")))
                    self._taking = False                # only while the items are being taken, which takes no time
                    if not items:
                        pass                            # a flush took them all during the overhead
                    elif self.param("mode") == "batch":
                        yield from self._release_batch(items)
                    else:
                        for it in items:
                            self.released += 1
                            yield self.send("out", it)
            # Ticks stay on the schedule (cron-like); a long busy tick does not shift the next one.
            if regular:
                tick_at += max(0.0, float(self.sample("period")))
            else:
                check_at += max(0.0, float(self.sample("urgent_period")))
            yield self.timeout(max(0.0, min(tick_at, check_at) - self.now))

    def _flush(self):
        while True:
            carrier = yield self.receive("flush")
            self.flushes += 1
            q = self.in_ports["in"].queue
            while self._taking:                     # a tick is handing its items out at this very instant
                yield self.timeout(0)
            n = len(q) if q is not None and self.up else 0
            if n:
                self._taking = True
                for _ in range(n):
                    it = yield self.receive("in")
                    it.exit(self.now)
                    it.parent = carrier
                    carrier.children.append(it)
                self.flushed += n
                self._taking = False
            yield self.send("flushed", carrier)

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
                "ticks_skipped_down": self.ticks_skipped_down, "urgent_ticks": self.urgent_ticks,
                "urgent_ticks_with_items": self.urgent_ticks_with_items, "flushes": self.flushes,
                "flushed": self.flushed, "released": self.released, "batches": self.batches,
                "batch_size": self.batch_size.summary(), "batch_age": self.batch_age.summary(),
                "availability": min(1.0, self.up_monitor.time_weighted_mean(now))}


@registry.register
class ExternalCall(Component):
    """Stands a real implementation in for a component (software-in-the-loop, SIL).

    The real code sees the same inputs the modelled component would and its outputs flow back
    into the simulation, so a developer can tune one real piece while the rest of the system is
    simulated around it. Exactly one of these names the implementation:

    - ``fn``: a Python callable (Python API only). It receives the Item.
    - ``python``: ``"package.module:function"``, imported at run time. It receives the Item.
    - ``command``: a subprocess (list or shell string). By default one long-lived process that
      reads one JSON request per line on stdin and writes one JSON response per line on stdout;
      with ``per_item: true`` a fresh process per item (request on stdin, response on stdout).
    - ``url``: an HTTP endpoint; the request JSON is POSTed and the response body is JSON.
    - ``device``: a serial port or other character device (hardware in the loop). One line is written
      per item and one line read back; ``send`` is the line's text with ``{size}``, ``{kind}``, ``{id}``,
      ``{seq}``, ``{now}`` and the item's attributes filled in (the JSON request when not given), and
      ``baud`` sets the line speed of a serial port. A reply that is not JSON is kept as text.

    ``overlap: true`` (with wall-clock pacing) makes the calls side by side in real time: each of the
    ``concurrency`` slots calls on its own thread (a ``command`` gets one process per slot) while the
    paced clock keeps going, and the item leaves at the simulated moment the call really came back.
    A ``duration`` in the reply is then the device's own time (kept as the part's service time).
    That is what a real device needs: its own queueing under several requests at once is then in the
    run. Without ``overlap`` real calls are made one at a time, whatever the model's concurrency.

    Request JSON: ``{"component", "seq", "now", "item": {"id", "kind", "created", "priority",
    "size", "attrs", "path", "count", "children"}}``: path is the components visited, ending with
    this one; for a batch, ``children`` lists its members (id, kind, size, attrs, created) and
    ``count`` is their number (1 for a plain item). In-process callables (``fn``, ``python``) get the
    Item itself, or ``(item, request)`` when they take two arguments. The response may be any JSON;
    a dict is interpreted:
    ``attrs`` (merged into the item), ``duration`` (simulated service time, seconds or a unit
    string), ``port`` (output port to use), ``fail`` (true routes to ``failed`` and counts a
    failure), ``drop`` (true discards the item), ``result`` (stored as ``attrs.result``).
    Anything else is stored as ``attrs.result``.

    Timing: ``auto`` uses a reported ``duration`` when the response has one and otherwise the
    real wall-clock time of the call (divided by the pacing factor under wall-clock pacing);
    ``wall`` and ``reported`` force one or the other; ``model`` samples the ``duration``
    parameter, so the real code supplies logic only. ``record`` appends one CSV row per call
    (component, kind=service, start, end, duration, wall, item_kind) that ``proxim import csv``
    and ``calibrate`` read, so the stub can be refitted from the real code.
    """
    type_name = "ExternalCall"
    inputs = ["in"]
    outputs = ["out", "failed"]
    optional_outputs = ("failed",)
    params = {
        "fn": Param(kind="callable", description="Python callable(item) -> response (Python API only)"),
        "python": Param(kind="string", description="'package.module:function' imported at run time; called with the Item"),
        "command": Param(kind="any", description="subprocess, list or shell string; JSON lines on stdin/stdout"),
        "url": Param(kind="string", description="HTTP endpoint; the request is POSTed as JSON, the reply is JSON"),
        "device": Param(kind="string", description="serial port or character device; one line out and one line back per item"),
        "baud": Param("count", default=115200, description="device: line speed when it is a serial port"),
        "send": Param(kind="string", description="device: the line to write, e.g. 'R {size}' (item fields and attributes); "
                                                   "the JSON request when not given"),
        "overlap": Param(kind="bool", default=False, description="under wall-clock pacing, make real calls side by side: "
                                                                  "the item leaves when its call really comes back"),
        "per_item": Param(kind="bool", default=False, description="command: start a fresh process for every item"),
        "timing": Param(kind="string", default="auto", choices=["auto", "wall", "reported", "model"],
                        description="where the simulated service time comes from"),
        "duration": Param("time", description="service time when timing=model, or when a reported duration is missing"),
        "timeout": Param("time", description="wall-clock limit for one call"),
        "concurrency": Param("count", default=1, description="items in service at once"),
        "resource": Param(kind="name", description="shared resource held for the service time, like a Server's"),
        "env": Param(kind="dict", description="extra environment variables for command"),
        "cwd": Param(kind="string", description="working directory for command"),
        "record": Param(kind="string", description="CSV file that receives one row per real call"),
        "on_error": Param(kind="string", default="raise", choices=["raise", "fail"],
                          description="an exception or timeout in the real code stops the run, or routes the item to failed"),
    }

    def __init__(self, name, **kw):
        super().__init__(name, **kw)
        chosen = [k for k in ("fn", "python", "command", "url", "device") if self.raw_values.get(k) is not None]
        if len(chosen) != 1:
            raise ModelError(f"{name} (ExternalCall): give exactly one of fn, python, command, url or device; "
                             f"got {chosen or 'none'}")
        if self.raw_values.get("overlap") and self.raw_values.get("timing") in ("model", "reported"):
            raise ModelError(f"{name} (ExternalCall): overlap: true takes the time the call really took; "
                             f"it cannot go with timing: {self.raw_values.get('timing')}")
        if self.raw_values.get("timing") == "model" and self.raw_values.get("duration") is None:
            raise ModelError(f"{name} (ExternalCall): timing=model needs a duration")

    # -- lifecycle -----------------------------------------------------------------------------
    def setup(self):
        self.service = SampleMonitor()
        self.wall = SampleMonitor()
        self.calls = 0
        self.failed = 0
        self.dropped = 0
        self.errors = 0
        self._seq = 0
        self._procs = {}
        self._dev = None
        self._dev_buf = b""
        import threading
        self._dev_lock = threading.Lock()
        self._callable = None
        self._wants_request = False
        self._record_fh = None
        self.busy = LevelMonitor(self.now)
        self.timed_by = {"reported": 0, "wall": 0, "model": 0}
        self._res = None
        res_name = self.param("resource")
        if res_name:
            if res_name not in self.ctx.resources:
                raise ModelError(f"{self.full_name}: unknown resource {res_name!r}")
            self._res = self.ctx.resources[res_name]
        if self.values.get("fn") is not None:
            self._callable = self.values["fn"]
        elif self.param("python"):
            self._callable = _import_callable(self.param("python"), self.full_name)
        if self._callable is not None:
            import inspect
            try:
                n = len([q for q in inspect.signature(self._callable).parameters.values()
                         if q.kind in (q.POSITIONAL_ONLY, q.POSITIONAL_OR_KEYWORD)])
            except (TypeError, ValueError):
                n = 1
            self._wants_request = n >= 2

    def reset_extra(self, now):
        self.service.reset()
        self.wall.reset()
        self.busy.reset(now)
        self.calls = self.failed = self.dropped = self.errors = 0
        self.timed_by = {"reported": 0, "wall": 0, "model": 0}

    def finish(self):
        for proc in self._procs.values():
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        self._procs = {}
        if self._dev is not None:
            import os
            try:
                os.close(self._dev)
            except OSError:
                pass
            self._dev = None
        if self._record_fh is not None:
            self._record_fh.close()
            self._record_fh = None

    # -- the call --------------------------------------------------------------------------------
    def request_for(self, item: Item) -> dict:
        def _num(v):
            return int(v) if isinstance(v, float) and v.is_integer() else v
        children = [{"id": c.id, "kind": c.kind, "size": _num(c.size), "attrs": dict(c.attrs), "created": c.created}
                    for c in item.children]
        return {"component": self.full_name, "seq": self._seq, "now": self.now,
                "item": {"id": item.id, "kind": item.kind, "created": item.created, "priority": _num(item.priority),
                         "size": _num(item.size), "attrs": dict(item.attrs), "path": [h[0] for h in item.history],
                         "count": len(children) or 1, "children": children}}

    def call(self, item: Item) -> Any:
        """Invoke the real implementation once and return its raw response."""
        return self.prepared(item)()

    def prepared(self, item: Item, slot: int = 0) -> Callable[[], Any]:
        """The call for this item as a function of no arguments, safe to run on another thread."""
        self._seq += 1
        if self._callable is not None:
            if self._wants_request:
                req = self.request_for(item)
                return lambda: self._callable(item, req)
            return lambda: self._callable(item)
        req = self.request_for(item)
        if self.param("command") is not None:
            return lambda: self._call_command(req, slot)
        if self.param("device") is not None:
            line = self._device_line(item, req)
            return lambda: self._call_device(line)
        return lambda: self._call_http(req)

    def _device_line(self, item: Item, req: dict) -> str:
        import json as _json
        text = self.param("send")
        if text is None:
            return _json.dumps(req, default=str)
        fields = {**item.attrs, "id": item.id, "kind": item.kind, "size": req["item"]["size"],
                  "seq": req["seq"], "now": req["now"]}
        try:
            return str(text).format_map(fields)
        except (KeyError, IndexError, ValueError) as e:
            raise ModelError(f"{self.full_name}: send {text!r} cannot be filled in for item {item.id} ({e!r}); "
                             f"it can use {sorted(fields)}") from None

    def _open_device(self) -> int:
        import os
        path = self.param("device")
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
        except OSError as e:
            raise RuntimeError(f"could not open the device {path!r}: {e.strerror}") from None
        if os.isatty(fd):
            import termios
            baud = int(self.param("baud") or 115200)
            speed = getattr(termios, f"B{baud}", None)
            if speed is None:
                os.close(fd)
                raise RuntimeError(f"baud {baud} is not a speed this system's serial ports take")
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0                                                   # input: raw
            attrs[1] = 0                                                   # output: raw
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL        # 8 bits, no parity, one stop bit
            attrs[3] = 0                                                   # no echo, no line editing
            attrs[4] = attrs[5] = speed
            attrs[6][termios.VMIN], attrs[6][termios.VTIME] = 1, 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        return fd

    def _call_device(self, line: str) -> Any:
        import os
        import select
        with self._dev_lock:                       # one line out, one line back: a device answers in turn
            if self._dev is None:
                self._dev = self._open_device()
                self._dev_buf = b""
            os.write(self._dev, line.rstrip("\n").encode("utf-8") + b"\n")
            limit = self._timeout_s()
            end = None if limit is None else _time.monotonic() + limit
            while b"\n" not in self._dev_buf:
                left = None if end is None else end - _time.monotonic()
                if left is not None and left <= 0:
                    raise TimeoutError(f"the device {self.param('device')} gave no answer within {limit} s")
                ready, _, _ = select.select([self._dev], [], [], left)
                if not ready:
                    continue
                got = os.read(self._dev, 4096)
                if not got:
                    raise RuntimeError(f"the device {self.param('device')} closed before answering")
                self._dev_buf += got
            reply, _, self._dev_buf = self._dev_buf.partition(b"\n")
        text = reply.decode("utf-8", "replace").strip()
        try:
            return _parse_response(text, str(self.param("device")))
        except RuntimeError:
            return text

    def _timeout_s(self) -> float | None:
        t = self.param("timeout")
        return float(t) if t is not None else None

    def _call_command(self, req: dict, slot: int = 0) -> Any:
        import json as _json
        import shlex
        import subprocess
        cmd = self.param("command")
        if isinstance(cmd, str):
            cmd = shlex.split(cmd)
        env = None
        if self.param("env"):
            import os
            env = {**os.environ, **{k: str(v) for k, v in self.param("env").items()}}
        line = _json.dumps(req, default=str)
        try:
            if self.param("per_item"):
                r = subprocess.run(list(cmd), input=line + "\n", capture_output=True, text=True, env=env,
                                   cwd=self.param("cwd"), timeout=self._timeout_s())
                if r.returncode != 0:
                    raise RuntimeError(f"{cmd[0]} exited {r.returncode}: {r.stderr.strip()[-500:]}")
                return _parse_response(r.stdout, cmd[0])
            proc = self._procs.get(slot)
            if proc is None or proc.poll() is not None:
                proc = self._procs[slot] = subprocess.Popen(list(cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                              bufsize=1, env=env, cwd=self.param("cwd"))
        except FileNotFoundError as e:
            raise RuntimeError(f"could not start {cmd[0]!r} ({e.strerror}); is it on PATH? "
                               f"Use an absolute path or 'python3' rather than 'python'") from None
        proc.stdin.write(line + "\n")
        proc.stdin.flush()
        t = self._timeout_s()
        if t is not None:
            import select
            ready, _, _ = select.select([proc.stdout], [], [], t)
            if not ready:
                proc.kill()
                self._procs.pop(slot, None)
                raise TimeoutError(f"{cmd[0]} gave no answer within {t} s")
        out = proc.stdout.readline()
        if not out:
            try:
                code = proc.wait(timeout=2)
            except Exception:
                code = proc.poll()
            self._procs.pop(slot, None)
            raise RuntimeError(f"{cmd[0]} closed its output (exit {code}) before answering; its stderr is above")
        return _parse_response(out, cmd[0])

    def _call_http(self, req: dict) -> Any:
        import json as _json
        import urllib.request
        data = _json.dumps(req, default=str).encode("utf-8")
        r = urllib.request.Request(self.param("url"), data=data, method="POST",
                                   headers={"Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(r, timeout=self._timeout_s()) as resp:
            body = resp.read().decode("utf-8")
        return _parse_response(body, self.param("url"))

    # -- the process -----------------------------------------------------------------------------
    def process(self):
        overlap = bool(self.param("overlap"))
        if overlap and not self.engine.realtime_factor:
            raise ModelError(f"{self.full_name}: overlap: true makes real calls side by side in real time, so the run "
                             f"must be paced to the wall clock: --realtime-factor 1 (or `proxim live --speed 1`)")
        for slot in range(int(self.param("concurrency") or 1)):
            self.engine.process(self._overlapping(slot) if overlap else self._worker())
        yield from ()

    def _overlapping(self, slot: int):
        """One slot of a part whose real calls run side by side in real time (hardware in the loop)."""
        factor = self.engine.realtime_factor
        while True:
            item = yield self.receive("in")
            held = None
            if self._res is not None:
                held = self._res.request(priority=item.priority).event
                yield held
            start = self.now
            self.busy.increment(start)
            ok, value, elapsed = yield self.engine.external(self.prepared(item, slot))
            self.busy.decrement(self.now)
            if held is not None:
                self._res.release(held)
            error = None
            if not ok:
                if self.param("on_error") != "fail" or not isinstance(value, Exception):
                    raise ModelError(f"{self.full_name}: the real implementation failed on item {item.id}: {value}") from value
                self.errors += 1
                value, error = {"fail": True}, str(value)
            self.calls += 1
            self.wall.add(elapsed)
            reported, port, drop = self._apply_response(item, value)
            if error is not None:
                item.attrs["error"] = error
            # the item has left at the real moment already; a duration the device reports is its own time, without
            # the trip to it and back, and is what its service statistic should hold
            duration = reported if reported is not None else elapsed / factor
            self.timed_by["reported" if reported is not None else "wall"] += 1
            self.service.add(duration)
            item.meta["service_time"] = item.meta.get("service_time", 0.0) + duration
            self._record(item, duration, elapsed, start)
            yield from self._leave(item, port, drop)

    def _leave(self, item: Item, port: str, drop: bool):
        if drop:
            self.dropped += 1
            self.log("drop", item, level="info")
            return
        if port == "failed":
            self.failed += 1
            item.meta["failures"] = item.meta.get("failures", 0) + 1
            item.attrs["tries"] = item.attrs.get("tries", 0) + 1
            self.log("fail", item, level="info")
            if self.out_ports["failed"].target is None:
                port = "out"
        elif port not in self.out_ports:
            raise ModelError(f"{self.full_name}: the response asked for unknown port {port!r}; "
                             f"ports: {list(self.out_ports)}")
        yield self.send(port, item)

    def _worker(self):
        factor = self.engine.realtime_factor
        timing = self.param("timing") or "auto"
        while True:
            item = yield self.receive("in")
            t0 = _time.perf_counter()
            try:
                response = self.call(item)
                error = None
            except Exception as e:  # the real code failed: that is a finding, not a crash, unless asked
                if self.param("on_error") != "fail":
                    raise ModelError(f"{self.full_name}: the real implementation failed on item {item.id}: {e}") from e
                self.errors += 1
                response, error = {"fail": True}, str(e)
            elapsed = _time.perf_counter() - t0
            self.calls += 1
            self.wall.add(elapsed)
            reported, port, drop = self._apply_response(item, response)
            if error is not None:
                item.attrs["error"] = error
            if timing == "model":
                duration = float(self.sample("duration", item))
            elif timing == "reported" or (timing == "auto" and reported is not None):
                if reported is None:
                    if self.values.get("duration") is not None:
                        reported = float(self.sample("duration", item))
                    else:
                        raise ModelError(f"{self.full_name}: timing=reported but the response has no 'duration'")
                duration = reported
            else:
                duration = elapsed / factor if factor else elapsed
                reported = None
            duration = max(0.0, duration)
            self.timed_by["model" if timing == "model" else ("reported" if reported is not None else "wall")] += 1
            self.service.add(duration)
            item.meta["service_time"] = item.meta.get("service_time", 0.0) + duration
            self._record(item, duration, elapsed)
            self.busy.increment(self.now)
            if self._res is not None:
                yield from self.hold(self._res, duration, priority=item.priority, item=item)
            else:
                yield self.timeout(duration)
            self.busy.decrement(self.now)
            yield from self._leave(item, port, drop)

    def _apply_response(self, item: Item, response: Any) -> tuple[float | None, str, bool]:
        if not isinstance(response, dict):
            item.attrs["result"] = response
            return None, "out", False
        if isinstance(response.get("attrs"), dict):
            item.attrs.update(response["attrs"])
        if "result" in response:
            item.attrs["result"] = response["result"]
        extra = {k: v for k, v in response.items() if k not in ("attrs", "result", "duration", "port", "fail", "drop")}
        if extra:
            item.attrs.update(extra)
        reported = response.get("duration")
        if reported is not None:
            from ..units import to_base
            reported = float(to_base(reported, "time"))
        port = str(response.get("port") or ("failed" if response.get("fail") else "out"))
        return reported, port, bool(response.get("drop"))

    def _record(self, item: Item, duration: float, elapsed: float, start: float | None = None) -> None:
        path = self.param("record")
        if not path:
            return
        if self._record_fh is None:
            import os
            new = not os.path.exists(path) or os.path.getsize(path) == 0
            self._record_fh = open(path, "a", encoding="utf-8")
            if new:
                self._record_fh.write("component,kind,start,end,duration,wall,item_kind,item_id,seed\n")
        start = self.now if start is None else start
        self._record_fh.write(f"{self.full_name},service,{start},{start + duration},{duration},{elapsed},"
                              f"{item.kind},{item.id},{self.engine.seed}\n")
        self._record_fh.flush()

    def extra_stats(self, now):
        cap = int(self.param("concurrency") or 1)
        d = {"calls": self.calls, "failed": self.failed, "dropped": self.dropped, "errors": self.errors,
             "service": self.service.summary(), "wall": self.wall.summary(), "busy": self.busy.summary(now),
             "utilization": self.busy.time_weighted_mean(now) / cap, "capacity": cap,
             "resource": self.param("resource"), "timed_by": dict(self.timed_by), "overlap": bool(self.param("overlap")),
             "implementation": self._implementation()}
        if now > self.busy.start:
            d["throughput"] = self.out_count / (now - self.busy.start)
        return d

    def _implementation(self) -> str:
        for k in ("python", "command", "url", "device"):
            v = self.raw_values.get(k)
            if v is not None:
                return f"{k}: {v if isinstance(v, str) else ' '.join(map(str, v))}"
        return "fn: <callable>"


def _import_callable(spec: str, owner: str):
    import importlib
    if ":" not in spec:
        raise ModelError(f"{owner}: python must look like 'package.module:function', got {spec!r}")
    mod_name, _, attr = spec.partition(":")
    try:
        mod = importlib.import_module(mod_name)
    except ImportError as e:
        raise ModelError(f"{owner}: cannot import {mod_name!r}: {e}. The module must be importable from the "
                         f"current directory or PYTHONPATH (cwd: {__import__('os').getcwd()})") from None
    fn = mod
    for part in attr.split("."):
        fn = getattr(fn, part, None)
        if fn is None:
            raise ModelError(f"{owner}: {mod_name!r} has no attribute {attr!r}")
    if not callable(fn):
        raise ModelError(f"{owner}: {spec!r} is not callable")
    return fn


def _parse_response(text: str, source: str) -> Any:
    import json as _json
    text = text.strip()
    if not text:
        return None
    try:
        return _json.loads(text)
    except ValueError:
        raise RuntimeError(f"{source}: response is not JSON: {text[:200]!r}") from None
