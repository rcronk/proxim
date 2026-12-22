"""Network importers (IMP-4): iperf3 JSON and ping text."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .base import MeasurementRun, ImportError_, load_json_source

_PING_RE = re.compile(r"time[=<]\s*([\d.]+)\s*(ms|s)")


def import_iperf3(src: Any) -> MeasurementRun:
    data = load_json_source(src, "iperf3")
    if not isinstance(data, dict) or "end" not in data:
        raise ImportError_("iperf3: expected iperf3 --json output with an 'end' section")
    end = data["end"]
    recv = end.get("sum_received") or {}
    sent = end.get("sum_sent") or end.get("sum") or {}
    bps = recv.get("bits_per_second") or sent.get("bits_per_second")
    if not bps:
        raise ImportError_("iperf3: no bits_per_second in results")
    start = data.get("start", {})
    proto = (start.get("test_start") or {}).get("protocol")
    duration = (start.get("test_start") or {}).get("duration")
    run = MeasurementRun(source="iperf3", metadata={"remote": ((start.get("connected") or [{}])[0]).get("remote_host")})
    run.add("link", duration=float(duration) if duration else None, size=float(recv.get("bytes") or sent.get("bytes") or 0),
            kind="transfer", attrs={"protocol": proto})
    run.set_extra("link", bandwidth=float(bps) / 8.0, bits_per_second=float(bps), protocol=proto,
                  retransmits=sent.get("retransmits"),
                  interval_bandwidths=[float(i["sum"]["bits_per_second"]) / 8.0 for i in data.get("intervals", [])
                                       if isinstance(i, dict) and "sum" in i])
    return run


def import_ping(src: str | Path) -> MeasurementRun:
    if isinstance(src, Path) or (isinstance(src, str) and "\n" not in src and Path(src).exists()):
        text = Path(src).read_text(encoding="utf-8")
    else:
        text = str(src)
    run = MeasurementRun(source="ping")
    for m in _PING_RE.finditer(text):
        v = float(m.group(1))
        run.add("rtt", duration=v / 1000.0 if m.group(2) == "ms" else v, kind="ping")
    if not run.records:
        raise ImportError_("ping: no 'time=' samples found")
    m = re.search(r"(\d+)% packet loss", text)
    if m:
        run.set_extra("rtt", packet_loss=float(m.group(1)) / 100.0)
    return run
