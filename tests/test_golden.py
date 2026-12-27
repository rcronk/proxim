"""NFR-2, NFR-3, NFR-4, NFR-6, ENG-8, API-1: determinism golden test, performance budget, traceability, isolation."""
import glob
import hashlib
import re
import time
from pathlib import Path

import pytest

from proxim.model import Model
from proxim.components.basic import Source, Sink, Server
from proxim.components.routing import FanOut

ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIGEST = "bac53c7349ae5c73c469c9a1d93647e84d0ede867a9f5a671ed6079a037dc15b"


def golden_model():
    m = Model("golden")
    m.add_resource("pool", kind="counted", capacity=3)
    m.add(Source("a", interarrival={"dist": "exponential", "mean": 1.0}, kind="req",
                 size={"dist": "lognormal", "mean": "1 MB", "std": "0.5 MB"}))
    m.add(FanOut("r", outputs=["x", "y"], policy="weighted", weights=[0.7, 0.3]))
    m.add(Server("x", service_time={"dist": "lognormal", "mean": 0.5, "std": 0.2}, resource="pool"))
    m.add(Server("y", service_time={"dist": "gamma", "shape": 2.0, "scale": 0.3}, capacity=2))
    m.add(Sink("z"))
    m.connect("a", "r"); m.connect("r.x", "x"); m.connect("r.y", "y"); m.connect("x", "z"); m.connect("y", "z")
    return m


def test_golden_event_log_digest_is_stable():
    """NFR-3: a fixed model and seed produce a known digest of the trace-level event log, bit for bit."""
    r = golden_model().run(duration=500, seed=42, warmup=50, log_level="trace")
    digest = hashlib.sha256(r.event_log.to_jsonl().encode()).hexdigest()
    assert r.event_count == 5441 and r.items["req"]["completed"] == 460
    assert digest == GOLDEN_DIGEST, ("event log changed; if the change is intentional, update GOLDEN_DIGEST "
                                     "and record why in the commit message")


def bench_model(n_stages=200):
    m = Model("bench")
    m.add(Source("src", interarrival={"dist": "exponential", "mean": 1.0}, kind="req"))
    prev = "src"
    for i in range(n_stages):
        m.add(Server(f"s{i}", capacity=2, service_time={"dist": "exponential", "mean": 0.5}))
        m.connect(prev, f"s{i}")
        prev = f"s{i}"
    m.add(Sink("z"))
    m.connect(prev, "z")
    return m


def _reference_rate(n: int = 400_000) -> float:
    """Operations a second of a fixed loop of heap pushes and pops in plain Python: what this machine gives a
    single thread right now, whatever else is running on it."""
    import heapq
    h: list = []
    push, pop = heapq.heappush, heapq.heappop
    t0 = time.perf_counter()
    for i in range(n):
        push(h, ((i * 7919) % 1000, i))
        if i & 1:
            pop(h)
    return n / (time.perf_counter() - t0)


@pytest.mark.benchmark
def test_performance_budget_hundreds_of_components():
    """ENG-8 / NFR-4: 200 components; the engine must sustain >= 100k events/s (10M events in under 2 minutes).
    Measured 345k events/s on the reference laptop on 2026-12-21.

    A fixed floor fails on a busy machine with nothing wrong in the engine (2026-12-26: 47k to 77k events/s at a
    load average of 40, the same before and after the change under test). So the engine is measured against a
    reference loop run just before and just after it: 0.064 to 0.072 events per reference operation at that
    load. Under 0.05 fails anywhere; the 100k floor is held as well when the machine is not busy."""
    import os
    before = _reference_rate()
    t0 = time.perf_counter()
    r = bench_model().run(duration=800, seed=1, log_level="off")
    rate = r.event_count / (time.perf_counter() - t0)
    ratio = rate / ((before + _reference_rate()) / 2)
    assert r.event_count > 300_000
    assert ratio > 0.05, (f"engine throughput {rate:,.0f} events/s is {ratio:.3f} of the reference loop's rate, "
                          f"below the 0.05 budget")
    busy = os.getloadavg()[0] > (os.cpu_count() or 1) / 2 if hasattr(os, "getloadavg") else False
    if not busy:
        assert rate > 100_000, f"engine throughput {rate:,.0f} events/s is below the 100k budget"


def _requirement_ids():
    text = (ROOT / "REQUIREMENTS.md").read_text(encoding="utf-8")
    return re.findall(r"^- ((?:ENG|CMP|RES|DST|LIB|IMP|EXP|ANA|VAL|MCP|API|NFR|SIL|VIS)-\d+) (Must|Should|May)", text, re.M)


def test_every_must_requirement_is_referenced_by_a_test():
    """NFR-2: traceability. Each Must requirement id appears in a test (directly or in a range like ENG-1..ENG-6)."""
    tests = " ".join(Path(f).read_text(encoding="utf-8") for f in glob.glob(str(ROOT / "tests" / "*.py")))

    def covered(rid):
        fam, n = rid.split("-")
        if re.search(rf"\b{rid}\b", tests):
            return True
        return any(int(a) <= int(n) <= int(b) for a, b in re.findall(rf"\b{fam}-(\d+)\.\.{fam}-(\d+)", tests))

    ids = _requirement_ids()
    assert len(ids) > 50
    missing = [rid for rid, level in ids if level == "Must" and not covered(rid)]
    assert missing == [], f"Must requirements without a referencing test: {missing}"


def test_simpy_is_isolated_to_the_engine_package():
    """NFR-6: nothing outside proxim/engine imports SimPy, so another backend can be added."""
    offenders = []
    for f in glob.glob(str(ROOT / "proxim" / "**" / "*.py"), recursive=True):
        if "/engine/" in f.replace("\\", "/"):
            continue
        if re.search(r"^\s*(import simpy|from simpy)", Path(f).read_text(encoding="utf-8"), re.M):
            offenders.append(f)
    assert offenders == []


def test_cli_and_mcp_are_thin_layers_over_the_python_api():
    """API-1: the Python API is the single implementation; the CLI and MCP server only call into it."""
    from proxim import mcp_server, cli
    for mod in (mcp_server, cli):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert "simpy" not in src
        assert "class Engine" not in src and "PortQueue(" not in src
    from proxim.mcp_server import Session, TOOL_METHODS
    for name in TOOL_METHODS:
        assert callable(getattr(Session, name)), name
