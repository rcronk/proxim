"""Units of measure (DST-5).

Every quantity is stored internally in base units: seconds, bytes, items,
or a ratio. Strings like "5 ms" or "100 MB/s" are parsed into base units and
carry a dimension so mismatches are caught early.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


class UnitError(ValueError):
    """Unknown unit or dimension mismatch."""


# unit symbol -> (dimension, factor to base)
_TIME = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "sec": 1.0, "min": 60.0,
         "h": 3600.0, "hr": 3600.0, "hour": 3600.0, "hours": 3600.0, "d": 86400.0, "day": 86400.0,
         "days": 86400.0, "seconds": 1.0, "second": 1.0, "minutes": 60.0, "minute": 60.0, "mins": 60.0,
         "hrs": 3600.0, "w": 604800.0, "wk": 604800.0, "week": 604800.0, "weeks": 604800.0}
_DATA = {"bit": 1 / 8, "b": 1 / 8, "B": 1.0, "byte": 1.0, "bytes": 1.0,
         "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
         "KiB": 1024.0, "MiB": 1024.0 ** 2, "GiB": 1024.0 ** 3, "TiB": 1024.0 ** 4,
         "Kb": 1e3 / 8, "Mb": 1e6 / 8, "Gb": 1e9 / 8, "Tb": 1e12 / 8,
         "Kbit": 1e3 / 8, "Mbit": 1e6 / 8, "Gbit": 1e9 / 8, "Tbit": 1e12 / 8}
_COUNT = {"item": 1.0, "items": 1.0, "job": 1.0, "jobs": 1.0, "req": 1.0, "reqs": 1.0,
          "request": 1.0, "requests": 1.0, "op": 1.0, "ops": 1.0, "packet": 1.0, "packets": 1.0,
          "box": 1.0, "boxes": 1.0, "iops": 1.0}
_RATIO = {"%": 0.01, "percent": 0.01, "x": 1.0, "ratio": 1.0}

UNITS: dict[str, tuple[str, float]] = {}
UNITS.update({k: ("time", v) for k, v in _TIME.items()})
UNITS.update({k: ("data", v) for k, v in _DATA.items()})
UNITS.update({k: ("count", v) for k, v in _COUNT.items()})
UNITS.update({k: ("dimensionless", v) for k, v in _RATIO.items()})

# dimension of numerator / time
_RATE_DIMENSION = {"data": "data_rate", "count": "rate", "dimensionless": "frequency"}
BASE_UNIT = {"time": "s", "data": "B", "count": "items", "dimensionless": "", "data_rate": "B/s",
             "rate": "items/s", "frequency": "/s"}

_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_PATTERN = re.compile(rf"^\s*({_NUM})\s*([^\s/]*)\s*(?:/\s*([A-Za-zµ]+))?\s*$")


@dataclass(frozen=True)
class Quantity:
    value: float
    dimension: str

    def __iter__(self):
        yield self.value
        yield self.dimension


def parse_quantity(text: str | float | int) -> Quantity:
    """Parse "5 ms", "100 MB/s", "4 items", "50 %", or a bare number."""
    if isinstance(text, bool):
        raise UnitError(f"cannot parse quantity from {text!r}")
    if isinstance(text, (int, float)):
        return Quantity(float(text), "dimensionless")
    if not isinstance(text, str):
        raise UnitError(f"cannot parse quantity from {text!r}")
    m = _PATTERN.match(text)
    if not m:
        raise UnitError(f"cannot parse quantity {text!r}")
    number, unit, per = m.group(1), m.group(2), m.group(3)
    value = float(number)
    if not unit and not per:
        return Quantity(value, "dimensionless")
    if unit:
        if unit not in UNITS:
            raise UnitError(f"unknown unit {unit!r} in {text!r}")
        dim, factor = UNITS[unit]
        value *= factor
    else:
        dim = "dimensionless"
    if per:
        if per not in UNITS or UNITS[per][0] != "time":
            raise UnitError(f"only per-time rates are supported, got {text!r}")
        value /= UNITS[per][1]
        if dim == "time":
            dim = "dimensionless"
        else:
            dim = _RATE_DIMENSION[dim]
    return Quantity(value, dim)


def to_base(value: str | float | int, dimension: str | None) -> float:
    """Convert a quantity to base units, checking its dimension.

    Bare numbers are taken to already be in base units of `dimension`.
    """
    q = parse_quantity(value)
    if dimension is None or q.dimension == dimension:
        return q.value
    if isinstance(value, (int, float)) or (isinstance(value, str) and re.fullmatch(_NUM, value.strip())):
        return q.value  # bare numbers (or numeric strings) are already in base units
    if q.dimension == "dimensionless" and dimension in ("count", "dimensionless"):
        return q.value
    raise UnitError(f"expected a {dimension} quantity, got {value!r} ({q.dimension})")


def _fmt(v: float) -> str:
    s = f"{v:.4g}"
    return s


def format_quantity(value: float, dimension: str) -> str:
    """Human-readable rendering using the largest unit that keeps value >= 1."""
    if dimension == "time":
        if value == 0:
            return "0 s"
        for sym, f in [("d", 86400), ("h", 3600), ("min", 60), ("s", 1), ("ms", 1e-3), ("us", 1e-6), ("ns", 1e-9)]:
            if abs(value) >= f or sym == "ns":
                return f"{_fmt(value / f)} {sym}"
    if dimension in ("data", "data_rate"):
        suffix = "/s" if dimension == "data_rate" else ""
        for sym, f in [("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3), ("B", 1)]:
            if abs(value) >= f or sym == "B":
                return f"{_fmt(value / f)} {sym}{suffix}"
    if dimension == "money":
        return f"{value:,.2f}"
    if dimension == "hours":
        return f"{_fmt(value)} h"
    if dimension == "count":
        return f"{_fmt(value)} items"
    if dimension == "rate":
        return f"{_fmt(value)} items/s"
    if dimension == "frequency":
        return f"{_fmt(value)} /s"
    return _fmt(value)
