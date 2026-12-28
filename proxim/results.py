"""Results of one simulation run."""
from __future__ import annotations

import json
from typing import Any


def prune(obj: Any, keys: set[str]) -> Any:
    """Deep-copy obj without the given keys."""
    if isinstance(obj, dict):
        return {k: prune(v, keys) for k, v in obj.items() if k not in keys}
    if isinstance(obj, list):
        return [prune(v, keys) for v in obj]
    return obj


def downsample(series: list, max_points: int = 2000) -> list:
    if len(series) <= max_points:
        return series
    step = len(series) / max_points
    return [series[int(i * step)] for i in range(max_points)] + [series[-1]]


class Results:
    def __init__(self, *, model: str, model_dict: dict | None, duration: float | None, warmup: float, seed: int,
                 stop_reason: str, event_count: int, wall_seconds: float, end_time: float, measured_time: float,
                 components: dict[str, dict], resources: dict[str, dict], items: dict[str, dict],
                 wip: dict[str, dict], throughput: float, event_log=None,
                 last_completion: float | None = None, random_streams: int | None = None, cost: dict | None = None,
                 levels: dict | None = None, timeline: dict | None = None):
        self.timeline = timeline                    # the measured time in equal spans: completed, time taken, in the system
        self.levels = levels or {}                  # the model's levels: final, mean, max and a series each
        self.cost = cost                            # the run priced by the model's costs section, or None
        self.model = model
        self.model_dict = model_dict
        self.duration = duration
        self.warmup = warmup
        self.seed = seed
        self.stop_reason = stop_reason
        self.event_count = event_count
        self.wall_seconds = wall_seconds
        self.end_time = end_time
        self.measured_time = measured_time
        self.components = components
        self.resources = resources
        self.items = items
        self.wip = wip
        self.throughput = throughput
        self.event_log = event_log
        self.last_completion = last_completion      # when the last item completed: a batch's finishing time
        self.random_streams = random_streams        # 0: nothing was drawn at random, every seed gives these numbers

    def to_dict(self, include_model: bool = False, compact: bool = False) -> dict[str, Any]:
        """Plain-dict form. compact=True drops bulky per-item data (series, kept items, job records)."""
        d = {
            "model": self.model, "duration": self.duration, "warmup": self.warmup, "seed": self.seed,
            "stop_reason": self.stop_reason, "event_count": self.event_count, "wall_seconds": self.wall_seconds,
            "end_time": self.end_time, "measured_time": self.measured_time, "last_completion": self.last_completion,
            "random_streams": self.random_streams, "throughput": self.throughput,
            "components": self.components, "resources": self.resources, "items": self.items, "wip": self.wip,
        }
        if self.levels:
            d["levels"] = self.levels
        if self.cost is not None:
            d["cost"] = self.cost
        if self.timeline:
            d["timeline"] = self.timeline
        if include_model:
            d["model_dict"] = self.model_dict
            if self.event_log is not None and self.event_log.rows():
                d["event_log"] = {"level": self.event_log.level, "rows": self.event_log.rows()}
        if compact:
            d["components"] = prune(d["components"], {"items", "jobs", "series"})
            d["wip"] = prune(d["wip"], {"series"})
        return d

    def to_json(self, indent: int | None = 2, include_model: bool = False) -> str:
        return json.dumps(self.to_dict(include_model), indent=indent, default=str)

    def metric(self, path: str) -> Any:
        """Look up a value by dotted path, e.g. "components.build.utilization" or "items.job.latency.p95"."""
        cur: Any = self.to_dict()
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                raise KeyError(f"metric {path!r} not found (missing {part!r})")
        return cur

    def metrics_flat(self, max_depth: int = 4) -> dict[str, float]:
        """All numeric metrics as a flat {path: value} dict (used by experiments)."""
        out: dict[str, float] = {}

        def walk(obj, prefix, depth, skip=("series", "items", "jobs", "paths", "by_kind", "children")):
            if depth > max_depth:
                return
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k in skip:
                        continue
                    walk(v, f"{prefix}.{k}" if prefix else k, depth + 1, skip)
            elif isinstance(obj, bool):
                return
            elif isinstance(obj, (int, float)) and obj is not None:
                out[prefix] = float(obj)

        for key in ("throughput", "components", "resources", "items", "wip"):
            walk(getattr(self, key), key, 0)
        for name, lv in self.levels.items():
            for k in ("final", "mean", "max"):
                out[f"levels.{name}.{k}"] = float(lv[k])
            for k in ("period_count", "period_mean", "period_max", "taken", "added", "lost", "orders", "ordered", "collections", "collected",
                      "period_taken_mean", "period_taken_max"):       # a level that resets: what each period had
                if lv.get(k) is not None:
                    out[f"levels.{name}.{k}"] = float(lv[k])
        if self.cost is not None:
            walk(self.cost, "cost", 0, ())
        out["end_time"] = float(self.end_time)
        if self.last_completion is not None:
            out["last_completion"] = float(self.last_completion)
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "Results":
        log = None
        if isinstance(d.get("event_log"), dict) and d["event_log"].get("rows"):
            from .engine.core import EventLog
            log = EventLog(level=d["event_log"].get("level", "trace"), max_rows=None)
            log._rows = list(d["event_log"]["rows"])
        return cls(event_log=log, model=d["model"], model_dict=d.get("model_dict"), duration=d.get("duration"), warmup=d.get("warmup", 0),
                   seed=d.get("seed", 0), stop_reason=d.get("stop_reason", ""), event_count=d.get("event_count", 0),
                   wall_seconds=d.get("wall_seconds", 0.0), end_time=d.get("end_time", 0.0),
                   measured_time=d.get("measured_time", 0.0), components=d.get("components", {}),
                   resources=d.get("resources", {}), items=d.get("items", {}), wip=d.get("wip", {}),
                   throughput=d.get("throughput", 0.0), last_completion=d.get("last_completion"),
                   random_streams=d.get("random_streams"), cost=d.get("cost"), levels=d.get("levels"), timeline=d.get("timeline"))
