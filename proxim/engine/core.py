"""Simulation engine (ENG-1..ENG-9).

The only module that imports SimPy (NFR-6). Components interact with the
engine through `now`, `timeout`, `process`, `event`, `rng` and `log`.
"""
from __future__ import annotations

import json
import math
import queue as _queue
import time as _time
from enum import Enum
from typing import Any, Callable

import simpy
from simpy.events import URGENT, Event

from ..random import RandomStreams


class StopReason(str, Enum):
    DURATION = "duration"
    ITEMS = "items"
    PREDICATE = "predicate"
    WALL_TIME = "wall_time"
    MAX_EVENTS = "max_events"
    EXHAUSTED = "exhausted"
    RUNNING = "running"


class EventLog:
    LEVELS = {"trace": 0, "debug": 1, "info": 2, "warning": 3, "error": 4, "off": 5}

    def __init__(self, level: str = "info", max_rows: int | None = 1_000_000):
        if level not in self.LEVELS:
            raise ValueError(f"unknown log level {level!r}")
        self.level = level
        self.threshold = self.LEVELS[level]
        self.max_rows = max_rows
        self._rows: list[dict[str, Any]] = []
        self.dropped = 0
        # live observers (VIS-7): each is called with every row that passes the level filter, stored or not
        self.listeners: list[Callable[[dict[str, Any]], None]] = []

    def enabled(self, level: str) -> bool:
        return self.LEVELS[level] >= self.threshold

    def add(self, time: float, level: str, component: str | None, kind: str, item: Any = None, **extra) -> None:
        if not self.enabled(level):
            return
        row = {"time": time, "level": level, "component": component, "kind": kind}
        if item is not None:
            row["item"] = item
        row.update(extra)
        for fn in self.listeners:
            fn(row)
        if self.max_rows is not None and len(self._rows) >= self.max_rows:
            self.dropped += 1
            return
        self._rows.append(row)

    def rows(self) -> list[dict[str, Any]]:
        return self._rows

    def filter(self, component: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self._rows if (component is None or r["component"] == component)
                and (kind is None or r["kind"] == kind)]

    def to_jsonl(self) -> str:
        return "\n".join(json.dumps(r, default=str, sort_keys=True) for r in self._rows)

    def write(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            for r in self._rows:
                f.write(json.dumps(r, default=str, sort_keys=True))
                f.write("\n")

    def clear(self) -> None:
        self._rows = []


class Engine:
    """Discrete-event engine over a virtual clock, with optional wall-clock pacing."""

    def __init__(self, seed: int = 0, warmup: float = 0.0, realtime_factor: float | None = None,
                 log_level: str = "info", max_events: int | None = None, log_max_rows: int | None = 1_000_000):
        if realtime_factor:
            self._env: simpy.Environment = simpy.RealtimeEnvironment(factor=realtime_factor, strict=False)
        else:
            self._env = simpy.Environment()
        self.seed = int(seed)
        self.streams = RandomStreams(seed)
        self.warmup = float(warmup)
        self.realtime_factor = realtime_factor
        self.max_events = max_events
        self.event_log = EventLog(log_level, log_max_rows)
        self.event_count = 0
        self.completed_items = 0
        self.stop_reason = StopReason.RUNNING
        self._in_warmup = self.warmup > 0
        self._warmup_callbacks: list[Callable[[float], None]] = []
        self._warmup_scheduled = False
        self._wall_start: float | None = None
        self._ext_done: _queue.SimpleQueue = _queue.SimpleQueue()
        self._ext_pending = 0
        self._ext_pool = None

    # -- time and events -------------------------------------------------
    @property
    def now(self) -> float:
        return self._env._now

    def timeout(self, delay: float, value: Any = None) -> Event:
        if delay < 0:
            raise ValueError(f"negative delay {delay}")
        return self._env.timeout(delay, value)

    def process(self, generator) -> simpy.Process:
        return self._env.process(generator)

    def event(self) -> Event:
        return self._env.event()

    def external(self, fn: Callable[[], Any]) -> Event:
        """Run `fn()` on a thread while the paced clock keeps going (hardware in the loop).

        The event fires at the simulated time that matches the moment the call really came back, with
        `(ok, value_or_exception, wall_seconds)`. Needs wall-clock pacing: without it simulated time has
        no relation to real time and calls that overlap in the model would not overlap in reality.
        """
        if not self.realtime_factor:
            raise ValueError("a call that overlaps others in real time needs wall-clock pacing (realtime_factor)")
        if self._ext_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            self._ext_pool = ThreadPoolExecutor(max_workers=256, thread_name_prefix="proxim-external")
        evt = Event(self._env)
        done = self._ext_done

        def work():
            t0 = _time.perf_counter()
            try:
                ok, value = True, fn()
            except BaseException as e:  # handed to the waiting process, which decides
                ok, value = False, e
            done.put((evt, ok, value, _time.perf_counter() - t0, _time.monotonic()))

        self._ext_pending += 1
        self._ext_pool.submit(work)
        return evt

    def _take_external(self, t_next: float) -> bool:
        """Wait for a call made with `external` until the real time of `t_next`; True if one came back."""
        env = self._env
        try:
            if t_next == math.inf:
                got = self._ext_done.get()
            else:
                wait = env.real_start + (t_next - env.env_start) * env.factor - _time.monotonic()
                got = self._ext_done.get(timeout=wait) if wait > 0 else self._ext_done.get_nowait()
        except _queue.Empty:
            return False
        evt, ok, value, elapsed, at = got
        self._ext_pending -= 1
        when = env.env_start + (at - env.real_start) / env.factor
        evt._ok = True
        evt._value = (ok, value, elapsed)
        env.schedule(evt, delay=max(0.0, when - env.now))
        return True

    def all_of(self, events) -> Event:
        return self._env.all_of(events)

    def any_of(self, events) -> Event:
        return self._env.any_of(events)

    @property
    def Interrupt(self):
        return simpy.Interrupt

    def rng(self, name: str):
        return self.streams.stream(name)

    def log(self, level: str, component: str | None = None, kind: str = "", item: Any = None, **extra) -> None:
        self.event_log.add(self._env.now, level, component, kind, item, **extra)

    def log_enabled(self, level: str) -> bool:
        return self.event_log.enabled(level)

    # -- warm-up ----------------------------------------------------------
    @property
    def in_warmup(self) -> bool:
        return self._in_warmup

    def on_warmup_end(self, callback: Callable[[float], None]) -> None:
        self._warmup_callbacks.append(callback)

    def _schedule_warmup(self) -> None:
        if self._warmup_scheduled or self.warmup <= 0:
            return
        self._warmup_scheduled = True
        evt = Event(self._env)
        evt._ok = True
        evt._value = None
        evt.callbacks.append(self._end_warmup)
        self._env.schedule(evt, URGENT, max(0.0, self.warmup - self._env.now))

    def _end_warmup(self, _evt) -> None:
        self._in_warmup = False
        for cb in self._warmup_callbacks:
            cb(self._env.now)

    # -- completion counting --------------------------------------------------
    def item_completed(self, n: int = 1) -> None:
        if not self._in_warmup:
            self.completed_items += n

    # -- running ----------------------------------------------------------
    def step(self) -> bool:
        """Advance one event. Returns False when no events remain."""
        if self._env.peek() == math.inf:
            return False
        self._env.step()
        self.event_count += 1
        return True

    def run_until(self, t: float) -> None:
        self.run(until=t)

    def run(self, until: float | None = None, items: int | None = None, wall_time: float | None = None,
            predicate: Callable[["Engine"], bool] | None = None, progress=None) -> StopReason:
        """`progress` is `(after, fn)`: once `after` seconds of real time have passed, `fn(engine, elapsed)` is
        called and returns the elapsed time at which it wants to be called again."""
        self._schedule_warmup()
        self.stop_reason = StopReason.RUNNING
        env = self._env
        if until is not None and until < env.now:
            raise ValueError(f"until={until} is before now={env.now}")
        if self.realtime_factor and env.now == env.env_start:
            env.sync()                       # building the model took real time: the paced clock starts here
        wall_start = _time.perf_counter()
        n = 0
        queue, step = env._queue, env.step
        watch = wall_time is not None or progress is not None
        limit = math.inf if wall_time is None else wall_time
        due, tell = progress if progress is not None else (math.inf, None)
        while True:
            if items is not None and self.completed_items >= items:
                self.stop_reason = StopReason.ITEMS
                break
            if predicate is not None and predicate(self):
                self.stop_reason = StopReason.PREDICATE
                break
            if self.max_events is not None and self.event_count >= self.max_events:
                self.stop_reason = StopReason.MAX_EVENTS
                break
            if watch and (n & 63) == 0:
                elapsed = _time.perf_counter() - wall_start
                if elapsed >= limit:
                    self.stop_reason = StopReason.WALL_TIME
                    break
                if elapsed >= due:
                    due = tell(self, elapsed)
            t = queue[0][0] if queue else math.inf
            if self._ext_pending and self._take_external(t if until is None else min(t, until)):
                continue
            if t == math.inf and until is None:
                self.stop_reason = StopReason.EXHAUSTED
                break
            if until is not None and t >= until:
                # Same semantics as simpy.Environment.run(until): events at exactly
                # `until` are not processed; the clock is moved to `until`.
                stop_evt = Event(env)
                stop_evt._ok = True
                stop_evt._value = None
                env.schedule(stop_evt, URGENT, until - env.now)
                env.step()
                self.stop_reason = StopReason.EXHAUSTED if t == math.inf else StopReason.DURATION
                break
            step()
            self.event_count += 1
            n += 1
        return self.stop_reason
