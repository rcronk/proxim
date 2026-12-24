"""When a Server's units can work (CMP-10 breakdowns, CMP-11 shifts).

A week starts at simulated time 0, which is Monday 00:00 (the same midnight a Source's `schedule`
and `profile` count from). `Calendar` turns a list of shift windows into the number of units on
duty at each moment of the week; `Unit` is one of a Server's parallel servers with its own state.
"""
from __future__ import annotations

import difflib

from ..errors import ModelError

DAY = 86400.0
WEEK = 7 * DAY
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_GROUPS = {"daily": DAYS, "everyday": DAYS, "all": DAYS, "weekdays": DAYS[:5], "weekends": DAYS[5:]}
_KEYS = ("days", "from", "to", "capacity")
_NEAR = {"start": "from", "begin": "from", "end": "to", "until": "to", "stop": "to", "day": "days",
         "servers": "capacity", "staff": "capacity", "count": "capacity"}


def _clock(t, owner: str, what: str) -> float:
    if isinstance(t, int) and not isinstance(t, bool) and 0 <= t <= 24:
        t = f"{t}:00"                       # a bare hour
    if isinstance(t, bool) or not isinstance(t, str):
        raise ModelError(f"{owner}: {what} {t!r} must be a clock time like 08:00 or 17:30")
    parts = t.strip().split(":")
    try:
        h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        s = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        raise ModelError(f"{owner}: {what} {t!r} must be a clock time like 08:00 or 17:30 (24 hours)") from None
    if len(parts) > 3 or not (0 <= m < 60 and 0 <= s < 60 and (0 <= h < 24 or (h, m, s) == (24, 0, 0))):
        raise ModelError(f"{owner}: {what} {t!r} is not a time of day")
    return h * 3600.0 + m * 60.0 + s


def _day(name: str, owner: str, what: str = "shifts") -> int:
    key = str(name).strip().lower()[:3]
    if key not in DAYS or not "monday tuesday wednesday thursday friday saturday sunday".split()[DAYS.index(key)] \
            .startswith(str(name).strip().lower()):
        near = difflib.get_close_matches(str(name).strip().lower(), DAYS + list(_GROUPS), n=1)
        hint = f"; did you mean {near[0]!r}?" if near else ""
        raise ModelError(f"{owner}: unknown day {name!r} in {what}{hint} (days are mon to sun, a range like "
                         "mon-fri, a list, 'daily', 'weekdays' or 'weekends')")
    return DAYS.index(key)


def _days(spec, owner: str, what: str = "shifts") -> list[int]:
    if spec is None:
        return list(range(7))
    parts = spec if isinstance(spec, (list, tuple)) else str(spec).replace(" ", "").split(",")
    out: list[int] = []
    for p in parts:
        p = str(p).strip().lower()
        if p in _GROUPS:
            out += [DAYS.index(d) for d in _GROUPS[p]]
        elif "-" in p:
            a, b = (_day(x, owner, what) for x in p.split("-", 1))
            out += [(a + k) % 7 for k in range((b - a) % 7 + 1)]
        else:
            out.append(_day(p, owner, what))
    return sorted(set(out))


def describe_shifts(shifts) -> str:
    """Shift windows on one line: 'mon-fri 06:00-22:00; sat 06:00-14:00 x1'."""
    parts = []
    for w in shifts or []:
        if not isinstance(w, dict):
            continue
        days = w.get("days")
        days = ",".join(map(str, days)) if isinstance(days, (list, tuple)) else (str(days) if days else "daily")
        text = f"{days} {w.get('from')}-{w.get('to')}"
        if w.get("capacity") is not None:
            text += f" x{w['capacity']}"
        parts.append(text)
    return "; ".join(parts)


class Calendar:
    """Units on duty over the week, from shift windows.

    A window is {days, from, to, capacity}: `days` defaults to every day, `capacity` to the Server's own.
    A window whose `to` is not after its `from` runs past midnight into the next day. Where windows
    overlap, the larger capacity applies.
    """

    def __init__(self, shifts, capacity: int, owner: str, what: str = "shifts"):
        one = "a shift" if what == "shifts" else "a window of hours"
        has = "days, from, to and capacity" if what == "shifts" else "days, from and to"
        if not isinstance(shifts, (list, tuple)) or not shifts:
            raise ModelError(f"{owner}: {what} must be a list of windows like "
                             "[{days: mon-fri, from: '08:00', to: '17:00'}]")
        spans: list[tuple[float, float, int]] = []
        for w in shifts:
            if not isinstance(w, dict):
                raise ModelError(f"{owner}: each window of {what} must be a mapping like {{days: mon-fri, from: "
                                 f"'08:00', to: '17:00'}}, not {w!r}")
            for k in w:
                if k not in _KEYS:
                    near = _NEAR.get(str(k).lower()) or next(iter(difflib.get_close_matches(str(k), _KEYS, n=1)), None)
                    hint = f"; did you mean {near!r}?" if near else ""
                    raise ModelError(f"{owner}: unknown key {k!r} in {one}{hint} ({one} has {has})")
            if "from" not in w or "to" not in w:
                raise ModelError(f"{owner}: {one} needs both from and to, like {{from: '08:00', to: '17:00'}}")
            start, end = _clock(w["from"], owner, f"{what} from"), _clock(w["to"], owner, f"{what} to")
            cap = w.get("capacity", capacity)
            if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap != int(cap) or cap < 0:
                raise ModelError(f"{owner}: shift capacity {cap!r} must be a whole number of servers")
            if cap > capacity:
                raise ModelError(f"{owner}: a shift has capacity {int(cap)} but the Server has only {capacity}; "
                                 "raise the Server's capacity to the largest shift")
            length = end - start if end > start else end + DAY - start
            for d in _days(w.get("days"), owner, what):
                a = d * DAY + start
                b = a + length
                if b <= WEEK:
                    spans.append((a, b, int(cap)))
                else:                                   # Sunday night into Monday morning
                    spans.append((a, WEEK, int(cap)))
                    spans.append((0.0, b - WEEK, int(cap)))
        edges = sorted({0.0} | {t for a, b, _ in spans for t in (a, b) if t < WEEK})
        points: list[tuple[float, int]] = []
        for t in edges:
            cap = max((c for a, b, c in spans if a <= t < b), default=0)
            if not points or points[-1][1] != cap:
                points.append((t, cap))
        if len(points) > 1 and points[0][1] == points[-1][1]:
            # the week's last stretch runs on into its first: time 0 is not a change
            self._wraps = True
        else:
            self._wraps = False
        self.points = points
        self.mean = sum(c * ((points[i + 1][0] if i + 1 < len(points) else WEEK) - t)
                        for i, (t, c) in enumerate(points)) / WEEK
        if self.mean <= 0:
            raise ModelError(f"{owner}: the {what} leave no time " + ("on duty" if what == "shifts" else "open"))

    def at(self, time: float) -> int:
        t = time % WEEK
        cap = self.points[0][1]
        for p, c in self.points:
            if p > t:
                break
            cap = c
        return cap

    def next_change(self, time: float) -> float | None:
        """The next time after `time` at which the number on duty changes (None: it never does)."""
        if len(self.points) == 1:
            return None
        base = time - time % WEEK
        t = time % WEEK
        for p, _ in self.points:
            if p > t + 1e-9 and not (p == 0.0 and self._wraps):
                return base + p
        first = self.points[1][0] if self._wraps else self.points[0][0]
        return base + WEEK + first


class Unit:
    """One of a Server's parallel servers: working order, on duty or not, and whether it holds an item."""
    __slots__ = ("index", "up", "on_duty", "serving", "life", "_engine", "_event")

    def __init__(self, engine, index: int):
        self.index = index
        self.up = True
        self.on_duty = True
        self.serving = False
        self.life = None            # working time left before the next breakdown (uptime counted while busy)
        self._engine = engine
        self._event = None

    def changed(self):
        """An event that fires at this unit's next change of state."""
        if self._event is None:
            self._event = self._engine.event()
        return self._event

    def notify(self) -> None:
        evt, self._event = self._event, None
        if evt is not None:
            evt.succeed()
