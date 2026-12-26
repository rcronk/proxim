"""Generic CSV importer (IMP-2): one row per observation."""
from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from .base import MeasurementRun, ImportError_, parse_time

COMPONENT_COLS = ("component", "name", "step", "job", "stage", "station")
START_COLS = ("start", "start_time", "started_at", "started", "begin")
END_COLS = ("end", "end_time", "completed_at", "finished_at", "finished", "stop")
DURATION_COLS = ("duration", "duration_s", "service", "service_time", "elapsed", "time")
WAIT_COLS = ("wait", "wait_s", "queue_wait", "queued", "queued_duration", "wait_time")
SIZE_COLS = ("size", "bytes", "size_bytes")
KIND_COLS = ("kind", "type", "item_kind")


def _pick(headers: list[str], candidates: tuple[str, ...]) -> str | None:
    lower = {h.lower().strip(): h for h in headers}
    for c in candidates:
        if c in lower:
            return lower[c]
    return None


def import_csv(src: str | Path, component_col: str | list[str] | None = None, start_col: str | None = None,
               end_col: str | None = None, duration_col: str | None = None, wait_col: str | None = None,
               size_col: str | None = None, kind_col: str | None = None, default_component: str = "process",
               where: dict[str, str] | None = None) -> MeasurementRun:
    """One row per observation. Columns are found by their usual names or named here. `component_col` may be
    several columns ("file,test" or a list): the component is then their values joined by "::", so a suite's
    tests are told apart and not pooled by file. `where` keeps only the rows whose columns have these values
    ({"run": "1"}). Columns that play no part are listed in the run's metadata (`ignored_columns`)."""
    if isinstance(src, Path) or (isinstance(src, str) and "\n" not in src):
        p = Path(src)
        if not p.exists():
            raise ImportError_(f"csv: file not found: {p}")
        text = p.read_text(encoding="utf-8")
        name = str(p)
    else:
        text = src
        name = "<text>"
    reader = csv.DictReader(io.StringIO(text))
    headers = reader.fieldnames or []
    if not headers:
        raise ImportError_("csv: no header row")
    if isinstance(component_col, str) and "," in component_col:
        component_col = [c.strip() for c in component_col.split(",") if c.strip()]
    comps = list(component_col) if isinstance(component_col, (list, tuple)) else None
    comp = (comps[0] if comps else component_col) or _pick(headers, COMPONENT_COLS)
    where = {str(k): str(v) for k, v in (where or {}).items()}
    named = {"component": comps or component_col, "start": start_col, "end": end_col, "duration": duration_col,
             "wait": wait_col, "size": size_col, "kind": kind_col}
    for role, col in list(named.items()) + [("where", c) for c in where]:
        for c in (col if isinstance(col, (list, tuple)) else [col] if col else []):
            if c not in headers:
                raise ImportError_(f"csv: no column {c!r} (for {role}); the columns are {', '.join(headers)}")
    start = start_col or _pick(headers, START_COLS)
    end = end_col or _pick(headers, END_COLS)
    dur = duration_col or _pick(headers, DURATION_COLS)
    wait = wait_col or _pick(headers, WAIT_COLS)
    size = size_col or _pick(headers, SIZE_COLS)
    kind = kind_col or _pick(headers, KIND_COLS)
    if dur is None and not (start and end):
        raise ImportError_(f"csv: need a duration column or start and end columns; headers: {headers}")
    run = MeasurementRun(source="csv", metadata={"file": name, "columns": {"component": comp, "start": start, "end": end,
                                                                           "duration": dur, "wait": wait, "size": size,
                                                                           "kind": kind}})
    if comps:
        run.metadata["columns"]["component"] = comps
    used = set(comps or [comp]) | {start, end, dur, wait, size, kind} | set(where)
    ignored = [h for h in headers if h not in used]
    if ignored:
        run.metadata["ignored_columns"] = ignored
    if where:
        run.metadata["where"] = where
    for i, row in enumerate(reader, start=2):
        if any((row.get(c) or "").strip() != v for c, v in where.items()):
            continue
        try:
            component = (row.get(comp) if comp else None) or default_component
            if comps:
                component = "::".join((row.get(c) or "").strip() for c in comps)
            s = parse_time(row.get(start)) if start else None
            e = parse_time(row.get(end)) if end else None
            d = parse_time(row.get(dur)) if dur else None
            w = parse_time(row.get(wait)) if wait else None
            sz = float(row[size]) if size and row.get(size) not in (None, "") else None
            k = row.get(kind) if kind else None
            if k is not None and str(k).strip().lower() == "wait" and w is None and d is not None:
                # a row of kind "wait" measures time spent waiting, not service
                w, d = d, None
            if (d is not None and d < 0) or (w is not None and w < 0):
                raise ImportError_(f"a duration or wait cannot be negative ({d if d is not None and d < 0 else w:g} s)")
            if d is None and s is not None and e is not None and e < s:
                raise ImportError_(f"end ({e:g}) is before start ({s:g})")
            run.add(component, duration=d, start=s, end=e, wait=w, size=sz, kind=k)
        except (ValueError, ImportError_) as ex:
            raise ImportError_(f"csv: row {i}: {ex}") from None
    if not run.records:
        raise ImportError_("csv: no data rows" + (f" where {', '.join(f'{c}={v}' for c, v in where.items())}" if where else ""))
    return run
