"""TurnServer (CMP-20): one server shared between groups of items, serving one group at a time."""
from __future__ import annotations

from collections import deque

from ..errors import ModelError
from ..expr import Expression, ExpressionError
from ..monitors import LevelMonitor, SampleMonitor
from .base import Component, Param, registry


@registry.register
class TurnServer(Component):
    """Serves one group of items at a time and stays with it while it has work: a disk head between two
    places, a lift between floors, a machine with a changeover between products, a traffic light."""
    type_name = "TurnServer"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "by": Param(kind="string", default="item.kind",
                    description="expression naming an item's group; the server works on one group at a time"),
        "service_time": Param("time", required=True, description="service time of one item (an expression may read the item)"),
        "capacity": Param("count", default=1, description="items of the group in turn served side by side"),
        "switch_time": Param("time", default=0.0, description="time lost each time the turn passes to another group "
                                                              "(an expression may read the first item of the new turn)"),
        "max_wait": Param("time", description="the longest a group's oldest item waits while another group is "
                                              "served: the turn then passes to it as soon as the items in service "
                                              "are done. Without it a group that never runs out keeps the turn"),
        "max_stay": Param("time", description="the longest a turn lasts while another group waits"),
        "max_served": Param("count", description="the most items served in one turn while another group waits"),
    }

    def setup(self):
        try:
            self._by = Expression(str(self.param("by")))
        except ExpressionError as e:
            raise ModelError(f"{self.name}: by: {e}") from None
        self._cap = int(self.param("capacity") or 1)
        if self._cap < 1:
            raise ModelError(f"{self.name}: capacity must be 1 or more, not {self.param('capacity')!r}")
        for name in ("max_wait", "max_stay"):
            self.fixed(name, above=0)
        self._max_wait, self._max_stay = self.param("max_wait"), self.param("max_stay")
        self._max_served = self.param("max_served")
        self._lines: dict = {}                 # group -> deque of (joined, item)
        self._turn = None
        self._turn_start = 0.0
        self._served_this_turn = 0
        self._in_service = 0
        self._wake = None
        self.busy = LevelMonitor(self.now)
        self.waiting = LevelMonitor(self.now)
        self.switching = LevelMonitor(self.now)
        self.service = SampleMonitor()
        self.wait = SampleMonitor()
        self.turn_length = SampleMonitor()
        self.switches = 0
        self._groups: dict = {}                # group -> {"wait", "time", "served", "turns"}
        self.state.busy = 0
        self.state.queue = 0
        self.state.turn = None

    def reset_extra(self, now):
        for m in (self.busy, self.waiting, self.switching):
            m.reset(now)
        for m in (self.service, self.wait, self.turn_length):
            m.reset()
        self.switches = 0
        for g in self._groups.values():
            g["wait"].reset()
            g["time"].reset()
            g["served"] = g["turns"] = 0

    def _group(self, name):
        g = self._groups.get(name)
        if g is None:
            g = self._groups[name] = {"wait": SampleMonitor(), "time": SampleMonitor(), "served": 0, "turns": 0}
        return g

    def _nudge(self):
        if self._wake is not None and not self._wake.triggered:
            self._wake.succeed()

    def process(self):
        self.engine.process(self._serve_turns())
        while True:
            item = yield self.receive("in")
            name = self.evaluate(self._by, item)
            name = name if isinstance(name, (str, int, bool)) else str(name)
            self._group(name)
            self._lines.setdefault(name, deque()).append((self.now, item))
            self.waiting.increment(self.now)
            self.state.queue += 1
            self._nudge()

    def _next(self):
        """The group whose turn it should be now, or None when nothing waits."""
        heads = {g: line[0][0] for g, line in self._lines.items() if line}
        if not heads:
            return None
        others = {g: t for g, t in heads.items() if g != self._turn}
        if self._turn not in heads:
            return min(others, key=others.get)
        if others:
            oldest = min(others, key=others.get)
            if self._max_wait is not None and self.now - others[oldest] >= self._max_wait - 1e-12:
                return oldest
            if self._max_stay is not None and self.now - self._turn_start >= self._max_stay - 1e-12:
                return oldest
            if self._max_served is not None and self._served_this_turn >= self._max_served:
                return oldest
        return self._turn

    def _sleep(self):
        self._wake = self.engine.event()
        return self._wake

    def _serve_turns(self):
        while True:
            group = self._next()
            if group is None:
                yield self._sleep()
                continue
            if group != self._turn:
                if self._in_service:                       # the items in service are finished first
                    yield self._sleep()
                    continue
                if self._turn is not None:
                    self.turn_length.add(self.now - self._turn_start)
                    lost = max(0.0, float(self.sample("switch_time", self._lines[group][0][1]) or 0.0))
                    self.switches += 1
                    if lost > 0:
                        self.switching.increment(self.now)
                        yield self.timeout(lost)
                        self.switching.decrement(self.now)
                self._turn, self._turn_start, self._served_this_turn = group, self.now, 0
                self.state.turn = group
                self._group(group)["turns"] += 1
            if self._in_service >= self._cap:
                yield self._sleep()
                continue
            joined, item = self._lines[group].popleft()
            self.waiting.decrement(self.now)
            self.state.queue -= 1
            waited = self.now - joined
            self.wait.add(waited)
            self._groups[group]["wait"].add(waited)
            self._in_service += 1
            self._served_this_turn += 1
            self.busy.increment(self.now)
            self.state.busy = self._in_service
            self.engine.process(self._serve(item, group, joined))

    def _serve(self, item, group, joined):
        took = max(0.0, float(self.sample("service_time", item)))
        yield self.timeout(took)
        self.service.add(took)
        g = self._groups[group]
        g["served"] += 1
        g["time"].add(self.now - joined)
        self._in_service -= 1
        self.busy.decrement(self.now)
        self.state.busy = self._in_service
        self._nudge()
        yield self.send("out", item)

    def extra_stats(self, now):
        elapsed_busy = self.busy.time_weighted_mean(now)
        return {"busy": self.busy.summary(now), "service": self.service.summary(), "capacity": self._cap,
                "utilization": min(1.0, elapsed_busy / self._cap + self.switching.time_weighted_mean(now)),
                "waiting": self.waiting.summary(now), "wait": self.wait.summary(),
                "switches": self.switches, "switching_share": self.switching.time_weighted_mean(now),
                "turn_length": self.turn_length.summary(),
                "groups": {str(name): {"served": g["served"], "turns": g["turns"], "wait": g["wait"].summary(),
                                       "time": g["time"].summary(),
                                       "waiting_now": len(self._lines.get(name) or ())}
                           for name, g in self._groups.items()}}
