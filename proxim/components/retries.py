"""Retry and Breaker: asking again after a failure, and refusing to ask while a dependency is down."""
from __future__ import annotations

from ..errors import ModelError
from ..monitors import SampleMonitor
from .base import Component, Param, registry


@registry.register
class Retry(Component):
    """A failed attempt comes in; after a wait that grows with each try it goes out by `again`, until it has
    been tried `attempts` times more and leaves by `gave_up`. The count is kept on the item (`attrs.tries`)."""
    type_name = "Retry"
    inputs = ["in"]
    outputs = ["again", "gave_up"]
    optional_outputs = ("gave_up",)             # an item out of tries leaves the model as lost, when unconnected
    params = {
        "attempts": Param("count", default=3, description="how many times an item is sent again (0: never)"),
        "backoff": Param("time", default=0.0, description="the wait before the first retry"),
        "factor": Param(default=2.0, description="each later wait is this many times the one before"),
        "max_backoff": Param("time", description="no wait is longer than this"),
        "jitter": Param(kind="string", default="full", choices=["full", "none"],
                        description="`full`: the wait is drawn evenly between 0 and the backoff, so retries do not "
                                    "come back together; `none`: exactly the backoff"),
    }

    def setup(self):
        self._attempts = int(self.param("attempts") or 0)
        self._base = self.fixed("backoff", at_least=0) or 0.0
        self._factor = float(self.param("factor"))
        if self._factor < 1:
            raise ModelError(f"{self.full_name}: factor must be 1 or more (each wait at least as long as the last), "
                             f"not {self._factor:g}")
        self._most = self.fixed("max_backoff", above=0)
        self.retried = self.gave_up = 0
        self.backoff = SampleMonitor()
        self.tries = SampleMonitor()            # how many tries an item that gave up or went again had had

    def reset_extra(self, now):
        self.retried = self.gave_up = 0
        self.backoff.reset()
        self.tries.reset()

    def process(self):
        while True:
            item = yield self.receive("in")
            self.engine.process(self._handle(item))

    def _handle(self, item):
        tries = int(item.attrs.get("tries", 0))
        if tries >= self._attempts:
            self.gave_up += 1
            self.tries.add(tries)
            if self.out_ports["gave_up"].target is None:
                self.ctx.item_left(item)
                return
            yield self.send("gave_up", item)
            return
        wait = self._base * self._factor ** tries
        if self._most is not None:
            wait = min(wait, self._most)
        if self.param("jitter") == "full" and wait > 0:
            wait = float(self.rng.uniform(0.0, wait))
        item.attrs["tries"] = tries + 1
        self.retried += 1
        self.backoff.add(wait)
        if wait > 0:
            yield self.engine.timeout(wait)
        yield self.send("again", item)

    def extra_stats(self, now):
        return {"retried": self.retried, "gave_up": self.gave_up, "backoff": self.backoff.summary(),
                "tries_at_giving_up": self.tries.summary()}


@registry.register
class Breaker(Component):
    """A circuit breaker in front of a dependency. Calls go `in` to `out`; what came of each is told by sending
    it through `failed` or `passed` (each goes straight on by `failed_out` or `passed_out`). After `trip_after`
    failures in a row it opens: calls leave by `refused` at once. After `open_for` it is half open: `trials`
    calls are let through, the rest still refused; if they all pass it closes, and one failure opens it again."""
    type_name = "Breaker"
    inputs = ["in", "failed", "passed"]
    optional_inputs = ("passed",)
    outputs = ["out", "refused", "failed_out", "passed_out"]
    optional_outputs = ("refused", "passed_out")
    params = {
        "trip_after": Param("count", default=5, description="failures in a row that open the breaker"),
        "open_for": Param("time", required=True, description="how long it stays open before trying again"),
        "trials": Param("count", default=1, description="calls let through while half open; all must pass to close it"),
    }

    def setup(self):
        self._trip = int(self.param("trip_after"))
        self._trials = int(self.param("trials"))
        if self._trip < 1 or self._trials < 1:
            raise ModelError(f"{self.full_name}: trip_after and trials must be 1 or more")
        self.fixed("open_for", above=0)
        self.state.mode = "closed"
        self._row = 0                   # failures in a row while closed
        self._out = self._back = 0      # trial calls let through while half open, and how many of them passed
        self._trial_ids: set = set()
        self._since = self.now
        self._time = {"closed": 0.0, "open": 0.0, "half_open": 0.0}
        self.passed_on = self.refused = self.opened = self.closed_again = self.reopened = 0

    def reset_extra(self, now):
        self._since = now
        self._time = {"closed": 0.0, "open": 0.0, "half_open": 0.0}
        self.passed_on = self.refused = self.opened = self.closed_again = self.reopened = 0

    def _go(self, mode: str) -> None:
        self._time[self.state.mode] += self.now - self._since
        self._since = self.now
        self.state.mode = mode
        self._row = self._out = self._back = 0
        self._trial_ids = set()
        if mode == "open":
            self.engine.process(self._half_open_later())

    def _half_open_later(self):
        yield self.engine.timeout(float(self.sample("open_for")))
        if self.state.mode == "open":
            self._go("half_open")

    def process(self):
        self.engine.process(self._told("failed"))
        if self.in_ports["passed"].queue is not None:
            if self.out_ports["passed_out"].target is None:
                raise ModelError(f"{self.full_name}: passed is connected, so passed_out must be too (where a call "
                                 f"that was answered goes on)")
            self.engine.process(self._told("passed"))
        while True:
            item = yield self.receive("in")
            mode = self.state.mode
            if mode == "closed" or (mode == "half_open" and self._out < self._trials):
                if mode == "half_open":
                    self._out += 1
                    self._trial_ids.add(item.id)
                self.passed_on += 1
                yield self.send("out", item)
                continue
            self.refused += 1
            if self.out_ports["refused"].target is None:
                self.ctx.item_left(item)
            else:
                yield self.send("refused", item)

    def _told(self, port: str):
        failed = port == "failed"
        while True:
            item = yield self.receive(port)
            mode = self.state.mode
            if mode == "closed":
                self._row = self._row + 1 if failed else 0
                if self._row >= self._trip:
                    self.opened += 1
                    self._go("open")
            elif mode == "half_open" and item.id in self._trial_ids:      # only the trial calls decide
                if failed:
                    self.reopened += 1
                    self._go("open")
                else:
                    self._back += 1
                    if self._back >= self._trials:
                        self.closed_again += 1
                        self._go("closed")
            yield self.send(port + "_out", item)

    def extra_stats(self, now):
        time = dict(self._time)
        time[self.state.mode] += now - self._since
        total = sum(time.values())
        return {"state": self.state.mode, "passed_on": self.passed_on, "refused": self.refused, "opened": self.opened,
                "reopened": self.reopened, "closed_again": self.closed_again,
                "share_open": (time["open"] + time["half_open"]) / total if total > 0 else 0.0,
                "time": time}
