"""Shared resources (RES-1..RES-5).

CountedResource: N slots with priority queueing and optional preemption
(exclusive = capacity 1). ProcessorSharing: capacity divided equally among
current users, for buses, links and shared CPUs.
"""
from __future__ import annotations

import simpy

from ..monitors import LevelMonitor, SampleMonitor


class _RequestCtx:
    """Context manager around a SimPy request so `with res.request() as req: yield req` works."""

    def __init__(self, resource: "CountedResource", event):
        self.resource = resource
        self.event = event

    def __enter__(self):
        return self.event

    def __exit__(self, exc_type, exc, tb):
        self.resource.release(self.event)
        return False


class _WaitingLine(list):
    """Requests in the order they will be granted. SimPy's own line sorts the whole of it for every request that
    joins, which takes a time that grows with the line: thousands waiting made each arrival cost milliseconds.
    This one puts the newcomer in its place."""

    def append(self, item) -> None:
        import bisect
        bisect.insort_right(self, item, key=_request_key)


def _request_key(e):
    return e.key


class CountedResource:
    def __init__(self, engine, name: str, capacity: int = 1, preemptive: bool = False):
        capacity = int(round(capacity))
        if capacity < 1:
            raise ValueError(f"resource {name!r}: capacity must be >= 1")
        self.engine = engine
        self.name = name
        self.capacity = capacity
        self.preemptive = bool(preemptive)
        env = engine._env
        if self.preemptive:
            self._res = simpy.PreemptiveResource(env, capacity)
        else:
            self._res = simpy.PriorityResource(env, capacity)
        self._res.put_queue = _WaitingLine()
        self.in_use = LevelMonitor(engine.now)
        self.queue = LevelMonitor(engine.now)
        self.wait = SampleMonitor()
        self.preemptions = 0
        self.requests = 0
        self._granted: set = set()
        self._queued: set = set()
        self._t0: dict = {}
        self.on_duty = None             # with a calendar: how many units are on duty over time

    def follow(self, calendar) -> None:
        """Keep the hours of `calendar` (.at(time) units on duty, .next_change(time)): a unit going off duty
        finishes what it holds first and is then kept from anyone else until it is back."""
        self.on_duty = LevelMonitor(self.engine.now, self.capacity)
        self.engine.process(self._keep_hours(calendar))

    def _keep_hours(self, calendar):
        away: list = []                 # one request for each unit off duty, ahead of everyone in the line
        while True:
            now = self.engine.now
            off = self.capacity - calendar.at(now)
            while len(away) > off:
                req = away.pop()
                if req.triggered:
                    self._res.release(req)
                else:
                    req.cancel()
            while len(away) < off:
                away.append(self._res.request(priority=float("-inf"), preempt=False) if self.preemptive
                            else self._res.request(priority=float("-inf")))
            self.on_duty.record(now, self.capacity - off)
            change = calendar.next_change(now)
            if change is None:
                return
            yield self.engine.timeout(change - now)

    @property
    def kind(self) -> str:
        return "exclusive" if self.capacity == 1 else "counted"

    def request(self, priority: float = 0, preempt: bool = False) -> _RequestCtx:
        if self.preemptive:
            evt = self._res.request(priority=priority, preempt=preempt)
        else:
            evt = self._res.request(priority=priority)
        now = self.engine.now
        self.requests += 1
        if not evt.triggered:              # granted at once: it never waited, so it was never in the queue
            self.queue.increment(now)
            self._queued.add(evt)
        self._t0[evt] = now
        evt.callbacks.append(self._on_grant)
        return _RequestCtx(self, evt)

    def _on_grant(self, evt) -> None:
        now = self.engine.now
        if evt in self._queued:
            self._queued.discard(evt)
            self.queue.decrement(now)
        self.in_use.increment(now)
        self.wait.add(now - self._t0.pop(evt, now))
        self._granted.add(evt)

    def release(self, evt) -> None:
        now = self.engine.now
        if evt in self._granted:
            self._granted.discard(evt)
            self.in_use.decrement(now)
        elif evt in self._t0:
            # never granted: cancelled while waiting
            self._t0.pop(evt, None)
            if evt in self._queued:
                self._queued.discard(evt)
                self.queue.decrement(now)
            evt.cancel()
        self._res.release(evt)

    def note_preemption(self) -> None:
        self.preemptions += 1

    def reset(self, now: float) -> None:
        self.in_use.reset(now)
        if self.on_duty is not None:
            self.on_duty.reset(now)
        self.queue.reset(now)
        self.wait.reset()
        self.preemptions = 0
        self.requests = 0

    def stats(self, now: float) -> dict:
        duty = self.on_duty.time_weighted_mean(now) if self.on_duty is not None else None
        return {
            "kind": self.kind,
            "capacity": self.capacity,
            "preemptive": self.preemptive,
            # of the units on duty, where the resource keeps hours: work finished after hours can take it past 1
            "utilization": self.in_use.time_weighted_mean(now) / (duty if duty else self.capacity),
            **({"on_duty": self.on_duty.summary(now)} if duty is not None else {}),
            "in_use": self.in_use.summary(now),
            "queue": self.queue.summary(now),
            "wait": self.wait.summary(),
            "requests": self.requests,
            "preemptions": self.preemptions,
        }


class _PSJob:
    __slots__ = ("id", "remaining", "amount", "event", "arrived", "priority")

    def __init__(self, id, amount, event, arrived, priority):
        self.id = id
        self.amount = amount
        self.remaining = amount
        self.event = event
        self.arrived = arrived
        self.priority = priority


class ProcessorSharing:
    """Capacity `rate` (work units per second) shared equally among active users."""

    def __init__(self, engine, name: str, rate: float, max_users: int | None = None):
        if rate <= 0:
            raise ValueError(f"processor-sharing resource {name!r}: rate must be > 0")
        self.engine = engine
        self.name = name
        self.rate = float(rate)
        self.max_users = int(max_users) if max_users else None
        self.jobs: dict[int, _PSJob] = {}
        self._pending: list[_PSJob] = []
        self._seq = 0
        self._gen = 0
        self._last = engine.now
        self.users = LevelMonitor(engine.now)
        self.waiting = LevelMonitor(engine.now)
        self.wait = SampleMonitor()
        self.completed = 0
        self.work_done = 0.0

    @property
    def kind(self) -> str:
        return "processor_sharing"

    def work(self, amount: float, priority: float = 0):
        """Return an event that succeeds when `amount` units of work are done."""
        evt = self.engine.event()
        if amount < 0:
            raise ValueError("work amount must be >= 0")
        self._seq += 1
        job = _PSJob(self._seq, float(amount), evt, self.engine.now, priority)
        if self.max_users is not None and len(self.jobs) >= self.max_users:
            self._pending.append(job)
            self._pending.sort(key=lambda j: (j.priority, j.id))
            self.waiting.increment(self.engine.now)
        else:
            self._admit(job)
        return evt

    def set_rate(self, rate: float) -> None:
        """Change the capacity from now on; work in hand goes on at the new rate (0 stops it)."""
        if rate < 0:
            raise ValueError(f"processor-sharing resource {self.name!r}: rate must be >= 0")
        self._update()
        self.rate = float(rate)
        self._reschedule()

    def _admit(self, job: _PSJob) -> None:
        now = self.engine.now
        self._update()
        self.jobs[job.id] = job
        self.users.increment(now)
        self.wait.add(now - job.arrived)
        self._reschedule()

    def _update(self) -> None:
        now = self.engine.now
        dt = now - self._last
        if dt > 0 and self.jobs:
            share = self.rate / len(self.jobs)
            for j in self.jobs.values():
                done = dt * share
                j.remaining -= done
                self.work_done += done
        self._last = now

    def _reschedule(self) -> None:
        self._gen += 1
        if not self.jobs or self.rate <= 0:
            return
        share = self.rate / len(self.jobs)
        nxt = min(self.jobs.values(), key=lambda j: j.remaining)
        dt = max(0.0, nxt.remaining / share)
        self.engine.process(self._wait(self._gen, dt))

    def _wait(self, gen: int, dt: float):
        yield self.engine.timeout(dt)
        if gen != self._gen:
            return
        self._update()
        now = self.engine.now
        finished = [j for j in self.jobs.values() if j.remaining <= 1e-9 * max(1.0, j.amount)]
        for j in finished:
            del self.jobs[j.id]
            self.users.decrement(now)
            self.completed += 1
            j.event.succeed()
        while self._pending and (self.max_users is None or len(self.jobs) < self.max_users):
            job = self._pending.pop(0)
            self.waiting.decrement(now)
            self._update()
            self.jobs[job.id] = job
            self.users.increment(now)
            self.wait.add(now - job.arrived)
        self._reschedule()

    def reset(self, now: float) -> None:
        self._update()
        self.users.reset(now)
        self.waiting.reset(now)
        self.wait.reset()
        self.completed = 0
        self.work_done = 0.0

    def stats(self, now: float) -> dict:
        self._update()
        total = now - self.users.start
        return {
            "kind": self.kind,
            "rate": self.rate,
            "max_users": self.max_users,
            "utilization": self.users.busy_fraction(now),
            "users": self.users.summary(now),
            "waiting": self.waiting.summary(now),
            "wait": self.wait.summary(),
            "completed": self.completed,
            "work_rate": (self.work_done / total) if total > 0 else 0.0,
        }
