"""Statistics collectors.

LevelMonitor tracks a piecewise-constant level over time (queue length,
busy servers) and yields time-weighted statistics. SampleMonitor collects
observations (wait times, latencies) and yields percentiles.
Both support reset() for warm-up exclusion (ENG-5).
"""
from __future__ import annotations

from array import array

import numpy as np


class LevelMonitor:
    def __init__(self, start_time: float = 0.0, initial: float = 0, keep_series: bool = True):
        self.keep_series = keep_series
        self.current = initial
        self.reset(start_time)

    def reset(self, time: float) -> None:
        self.start = time
        self._last = time
        self._area = 0.0
        self._busy = 0.0
        self.max = self.current
        self._series_t = array("d", [time])
        self._series_v = array("d", [self.current])

    def record(self, time: float, level: float) -> None:
        dt = time - self._last
        if dt > 0:
            self._area += self.current * dt
            if self.current > 0:
                self._busy += dt
        self._last = time
        self.current = level
        if level > self.max:
            self.max = level
        if self.keep_series:
            if self._series_t[-1] == time:
                self._series_v[-1] = level
            else:
                self._series_t.append(time)
                self._series_v.append(level)

    def increment(self, time: float, by: float = 1) -> None:
        self.record(time, self.current + by)

    def decrement(self, time: float, by: float = 1) -> None:
        self.record(time, self.current - by)

    def _elapsed(self, now: float) -> float:
        return now - self.start

    def time_weighted_mean(self, now: float) -> float:
        total = self._elapsed(now)
        if total <= 0:
            return float(self.current)
        return (self._area + self.current * (now - self._last)) / total

    def busy_fraction(self, now: float) -> float:
        """Fraction of time the level was above zero."""
        total = self._elapsed(now)
        if total <= 0:
            return 1.0 if self.current > 0 else 0.0
        busy = self._busy + ((now - self._last) if self.current > 0 else 0.0)
        return busy / total

    def fraction_above(self, threshold: float, now: float) -> float:
        total = self._elapsed(now)
        if total <= 0:
            return 1.0 if self.current > threshold else 0.0
        if not self.keep_series:
            raise ValueError("fraction_above needs keep_series=True")
        t = np.asarray(self._series_t)
        v = np.asarray(self._series_v)
        t_next = np.append(t[1:], now)
        return float(np.sum((t_next - t)[v > threshold]) / total)

    def series(self) -> list[tuple[float, float]]:
        return list(zip(self._series_t.tolist(), self._series_v.tolist()))

    def summary(self, now: float) -> dict:
        return {"mean": self.time_weighted_mean(now), "max": self.max, "current": self.current,
                "busy_fraction": self.busy_fraction(now)}


class SampleMonitor:
    def __init__(self):
        self._values = array("d")

    def reset(self) -> None:
        self._values = array("d")

    def add(self, value: float) -> None:
        self._values.append(float(value))

    @property
    def count(self) -> int:
        return len(self._values)

    @property
    def values(self) -> np.ndarray:
        return np.frombuffer(self._values, dtype=float) if self._values else np.empty(0)

    @property
    def mean(self):
        return float(np.mean(self.values)) if self._values else None

    @property
    def std(self):
        return float(np.std(self.values, ddof=1)) if len(self._values) > 1 else (0.0 if self._values else None)

    @property
    def min(self):
        return float(np.min(self.values)) if self._values else None

    @property
    def max(self):
        return float(np.max(self.values)) if self._values else None

    def percentile(self, q: float):
        return float(np.percentile(self.values, q)) if self._values else None

    def summary(self) -> dict:
        if not self._values:
            return {"count": 0, "mean": None, "std": None, "min": None, "max": None,
                    "p50": None, "p90": None, "p95": None, "p99": None}
        v = self.values
        p50, p90, p95, p99 = np.percentile(v, [50, 90, 95, 99])
        return {"count": len(v), "mean": float(v.mean()), "std": float(v.std(ddof=1)) if len(v) > 1 else 0.0,
                "min": float(v.min()), "max": float(v.max()),
                "p50": float(p50), "p90": float(p90), "p95": float(p95), "p99": float(p99)}
