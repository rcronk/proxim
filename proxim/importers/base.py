from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..errors import ProximError
from ..monitors import SampleMonitor


class ImportError_(ProximError, ValueError):
    """Measurement import failed."""


def parse_time(v: Any) -> float | None:
    """Parse a float, int, a number with a unit ("45 min") or an ISO-8601 timestamp into seconds (epoch for timestamps)."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    try:
        return float(s)
    except ValueError:
        pass
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:                                    # a number with a unit: "45 min", "500 ms"
        from ..units import to_base
        return float(to_base(s, "time"))
    except Exception:
        raise ImportError_(f"cannot parse time {v!r}: a number of seconds, a number with a unit ('45 min') or an "
                           f"ISO-8601 timestamp") from None


@dataclass
class MeasurementRun:
    source: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    collected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    metadata: dict[str, Any] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    extras: dict[str, dict[str, Any]] = field(default_factory=dict)

    def brief_metadata(self) -> dict[str, Any]:
        """The metadata to show: without the lists kept for other uses (a CI import's workflow runs)."""
        return {k: v for k, v in self.metadata.items() if k != "workflow_runs"}

    def add(self, component: str, duration: float | None = None, start: float | None = None,
            end: float | None = None, wait: float | None = None, size: float | None = None,
            kind: str | None = None, attrs: dict | None = None) -> None:
        if duration is None and start is not None and end is not None:
            duration = end - start
        rec: dict[str, Any] = {"component": component}
        if duration is not None:
            rec["duration"] = float(duration)
        if start is not None:
            rec["start"] = float(start)
        if end is not None:
            rec["end"] = float(end)
        if wait is not None:
            rec["wait"] = float(wait)
        if size is not None:
            rec["size"] = float(size)
        if kind is not None:
            rec["kind"] = kind
        if attrs:
            rec["attrs"] = dict(attrs)
        self.records.append(rec)

    def use_content_id(self) -> "MeasurementRun":
        """Make `id` a digest of the run's content, so importing the same file twice (or from the CLI and from an
        MCP session) gives the same measurement id, and a spec's provenance points at one thing."""
        h = hashlib.sha1(self.source.encode())
        h.update(json.dumps(self.records, sort_keys=True, separators=(",", ":")).encode())
        h.update(json.dumps(self.extras, sort_keys=True, default=str).encode())
        self.id = h.hexdigest()[:12]
        return self

    def set_extra(self, component: str, **facts) -> None:
        self.extras.setdefault(component, {}).update(facts)

    def components(self) -> list[str]:
        seen = dict.fromkeys(r["component"] for r in self.records)
        for c in self.extras:
            seen.setdefault(c, None)
        return list(seen)

    def _field(self, component: str, key: str) -> list[float]:
        return [r[key] for r in self.records if r["component"] == component and key in r]

    def durations(self, component: str) -> list[float]:
        return self._field(component, "duration")

    def waits(self, component: str) -> list[float]:
        return self._field(component, "wait")

    def sizes(self, component: str) -> list[float]:
        return self._field(component, "size")

    def summary(self, compact: bool = False) -> dict[str, dict[str, Any]]:
        """Per component: duration and wait statistics plus the importer's facts. compact drops an all-null wait
        block from a component that has durations only (for printing)."""
        out: dict[str, dict[str, Any]] = {}
        for c in self.components():
            d = SampleMonitor()
            w = SampleMonitor()
            for v in self.durations(c):
                d.add(v)
            for v in self.waits(c):
                w.add(v)
            entry: dict[str, Any] = {"duration": d.summary()}
            if w.count or not d.count or not compact:
                entry["wait"] = w.summary()
            entry.update(self.extras.get(c, {}))
            out[c] = entry
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "source": self.source, "collected_at": self.collected_at, "metadata": self.metadata,
                "records": self.records, "extras": self.extras}

    @classmethod
    def from_dict(cls, d: dict) -> "MeasurementRun":
        return cls(source=d["source"], id=d.get("id", uuid.uuid4().hex[:12]), collected_at=d.get("collected_at", ""),
                   metadata=d.get("metadata", {}), records=list(d.get("records", [])), extras=d.get("extras", {}))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "MeasurementRun":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def load_json_source(src: Any, what: str) -> Any:
    """Accept a path, JSON text, or an already-parsed object."""
    if isinstance(src, (dict, list)):
        return src
    if isinstance(src, Path) or (isinstance(src, str) and not src.lstrip().startswith(("{", "["))):
        p = Path(src)
        if not p.exists():
            raise ImportError_(f"{what}: file not found: {p}")
        text = p.read_text(encoding="utf-8")
    else:
        text = src
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ImportError_(f"{what}: invalid JSON: {e}") from None
