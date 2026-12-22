"""Processor-sharing server component (RES-3): buses, links, shared CPUs."""
from __future__ import annotations

from ..engine import ProcessorSharing
from ..errors import ModelError
from ..monitors import LevelMonitor, SampleMonitor
from .base import Component, Param, registry


@registry.register
class ProcessorSharingServer(Component):
    """Shares `rate` equally among all items in service (a bus, link or shared CPU)."""
    type_name = "ProcessorSharingServer"
    inputs = ["in"]
    outputs = ["out"]
    params = {
        "rate": Param(None, description="capacity in work units per second, e.g. '100 MB/s'"),
        "work_from": Param(kind="string", default="work", choices=["work", "size"],
                           description="take work from item.work (seconds) or item.size (bytes)"),
        "work": Param("time", description="work per item when the item carries none"),
        "max_users": Param("count", description="cap on concurrent users; extra items queue"),
        "resource": Param(kind="name", description="shared processor-sharing resource name"),
    }

    def setup(self):
        res_name = self.param("resource")
        if res_name:
            if res_name not in self.ctx.resources or not isinstance(self.ctx.resources[res_name], ProcessorSharing):
                raise ModelError(f"{self.full_name}: {res_name!r} is not a processor-sharing resource")
            self._ps = self.ctx.resources[res_name]
            self._shared = True
        else:
            rate = self.param("rate")
            if rate is None:
                raise ModelError(f"{self.full_name}: rate is required without a shared resource")
            mu = self.param("max_users")
            self._ps = ProcessorSharing(self.engine, f"{self.full_name}.ps", float(rate), int(mu) if mu else None)
            self._shared = False
        self.service = SampleMonitor()
        self.in_service = LevelMonitor(self.now)

    def reset_extra(self, now):
        self.service.reset()
        self.in_service.reset(now)
        if not self._shared:
            self._ps.reset(now)

    def process(self):
        while True:
            item = yield self.receive("in")
            self.engine.process(self._serve(item))

    def _serve(self, item):
        if self.param("work_from") == "size":
            amount = item.size
        else:
            amount = item.work if item.work is not None else self.sample("work", item)
        if amount is None:
            raise ModelError(f"{self.full_name}: item {item.id} carries no work")
        self.in_service.increment(self.now)
        t0 = self.now
        yield self._ps.work(float(amount), priority=item.priority)
        served = self.now - t0
        self.in_service.decrement(self.now)
        self.service.add(served)
        item.meta["service_time"] = item.meta.get("service_time", 0.0) + served
        yield self.send("out", item)

    def extra_stats(self, now):
        s = self._ps.stats(now)
        return {"utilization": s["utilization"], "users": s["users"], "rate": s["rate"],
                "service": self.service.summary(), "resource_wait": s["wait"], "work_rate": s["work_rate"]}
