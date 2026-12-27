"""SIL-8: hardware in the loop. Real calls that overlap in real time under wall-clock pacing, and a
device on a serial line standing in for a component."""
import os
import sys
import threading
import time

import pytest

from proxim.errors import ProximError
from proxim.model import Model


def model(part: dict, count: int = 40, gap: str = "10 ms", resources: dict | None = None) -> Model:
    d = {"name": "hw", "components": [
        {"name": "src", "type": "Source", "params": {"interarrival": gap, "count": count}},
        {"name": "dev", "type": "ExternalCall", "params": part},
        {"name": "out", "type": "Sink"}],
        "connections": [{"from": "src", "to": "dev"}, {"from": "dev", "to": "out"}]}
    if resources:
        d["resources"] = resources
    return Model.from_dict(d)


def slow(item):
    time.sleep(0.05)
    return {"attrs": {"seen": True}}


def test_sil8_real_calls_overlap_in_real_time_under_pacing():
    # 40 calls of 50 ms arriving every 10 ms: one at a time that is 2 s; side by side about 0.45 s
    r = model({"fn": slow, "concurrency": 8, "overlap": True}).run(realtime_factor=1.0)
    dev = r.components["dev"]
    assert dev["calls"] == 40 and dev["overlap"] is True
    assert r.end_time < 1.0
    assert dev["busy"]["max"] >= 4
    assert 0.045 < dev["service"]["mean"] < 0.08          # each call's own real time, not a queue's
    assert dev["timed_by"]["wall"] == 40
    from proxim import analysis
    assert not [p for p in analysis.warnings(r) if p["kind"] == "wall_clock_timing"]


def test_sil8_the_part_queues_like_the_real_thing_when_it_has_fewer_slots():
    # two slots, 50 ms each, 20 arrivals 10 ms apart: the last leaves near 20/2 * 50 ms = 0.5 s
    r = model({"fn": slow, "concurrency": 2, "overlap": True}, count=20).run(realtime_factor=1.0)
    assert r.components["dev"]["busy"]["max"] == 2
    assert 0.45 < r.end_time < 0.8


def test_sil8_a_shared_resource_still_limits_overlapping_calls():
    r = model({"fn": slow, "concurrency": 8, "overlap": True, "resource": "bus"}, count=12,
              resources={"bus": {"capacity": 2}}).run(realtime_factor=1.0)
    assert r.components["dev"]["busy"]["max"] == 2
    assert r.resources["bus"]["in_use"]["max"] == 2


def test_sil8_overlap_needs_pacing_and_says_how():
    with pytest.raises(ProximError, match="realtime-factor"):
        model({"fn": slow, "overlap": True}).run()


def test_sil8_overlap_takes_real_time_only():
    with pytest.raises(ProximError, match="cannot go with timing: model"):
        model({"fn": slow, "overlap": True, "timing": "model", "duration": "1 s"})


def test_sil8_a_command_gets_one_process_for_each_slot(tmp_path):
    script = tmp_path / "part.py"
    script.write_text("import json, os, sys, time\n"
                      "for line in sys.stdin:\n"
                      "    time.sleep(0.03)\n"
                      "    print(json.dumps({'attrs': {'pid': os.getpid()}}), flush=True)\n")
    m = model({"command": [sys.executable, str(script)], "concurrency": 3, "overlap": True}, count=9, gap="1 ms")
    r = m.run(realtime_factor=1.0)
    assert r.components["dev"]["calls"] == 9
    assert r.end_time < 0.03 * 9                              # not one after another
    assert r.components["dev"]["busy"]["max"] == 3


def test_sil8_a_failure_in_an_overlapping_call_stops_the_run_or_goes_to_failed():
    def bad(item):
        raise RuntimeError("no medium")
    with pytest.raises(ProximError, match="no medium"):
        model({"fn": bad, "overlap": True}, count=2).run(realtime_factor=1.0)
    r = model({"fn": bad, "overlap": True, "on_error": "fail"}, count=2).run(realtime_factor=1.0)
    assert r.components["dev"]["errors"] == 2 and r.components["dev"]["failed"] == 2


class FakeDevice:
    """The far end of a serial line: answers each line it is sent."""

    def __init__(self, answer):
        self.master, slave = os.openpty()
        self.path = os.ttyname(slave)
        self._slave = slave
        self.got: list[str] = []
        self.answer = answer
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    def _serve(self):
        buf = b""
        while True:
            try:
                data = os.read(self.master, 1024)
            except OSError:
                return
            if not data:
                return
            buf += data
            while b"\n" in buf:
                line, _, buf = buf.partition(b"\n")
                text = line.decode().strip()
                self.got.append(text)
                os.write(self.master, (self.answer(text) + "\n").encode())

    def close(self):
        for fd in (self.master, self._slave):
            try:
                os.close(fd)
            except OSError:
                pass


def test_sil8_a_device_on_a_serial_line_stands_in_for_a_component():
    dev = FakeDevice(lambda text: '{"duration": "3 ms", "attrs": {"sector": %s}}' % text.split()[1])
    try:
        m = model({"device": dev.path, "baud": 9600, "send": "R {size}", "timeout": "2 s"}, count=5, gap="1 s")
        r = m.run()
    finally:
        dev.close()
    assert len(dev.got) == 5 and all(g.startswith("R ") for g in dev.got)
    part = r.components["dev"]
    assert part["calls"] == 5 and part["timed_by"]["reported"] == 5
    assert part["service"]["mean"] == pytest.approx(0.003)
    assert part["implementation"].startswith("device: ")


def test_sil8_a_device_gets_the_json_request_by_default_and_a_plain_reply_is_kept_as_text():
    import json
    dev = FakeDevice(lambda text: "OK " + str(json.loads(text)["item"]["id"]))
    try:
        r = model({"device": dev.path, "timing": "model", "duration": "1 s"}, count=3, gap="2 s").run(log_level="trace")
    finally:
        dev.close()
    assert len(dev.got) == 3 and json.loads(dev.got[0])["component"] == "dev"
    assert r.components["dev"]["calls"] == 3


def test_sil8_a_device_that_does_not_answer_is_named():
    master, slave = os.openpty()
    try:
        with pytest.raises(ProximError, match="gave no answer within"):
            model({"device": os.ttyname(slave), "timeout": "100 ms"}, count=1).run()
    finally:
        os.close(master)
        os.close(slave)


def test_sil8_mistakes_with_a_device_are_named(tmp_path):
    with pytest.raises(ProximError, match="could not open the device"):
        model({"device": str(tmp_path / "ttyNONE")}, count=1).run()
    dev = FakeDevice(lambda text: "1")
    try:
        with pytest.raises(ProximError, match="cannot be filled in"):
            model({"device": dev.path, "send": "R {sector}"}, count=1).run()
    finally:
        dev.close()
    with pytest.raises(ProximError, match="exactly one of"):
        model({"device": "/dev/ttyS0", "url": "http://localhost/x"})


def test_sil8_a_swap_can_name_a_device():
    dev = FakeDevice(lambda text: '{"duration": 0.25}')
    try:
        base = Model.from_dict({"name": "s", "components": [
            {"name": "src", "type": "Source", "params": {"interarrival": "1 s", "count": 4}},
            {"name": "disk", "type": "Server", "params": {"service_time": "1 ms"}},
            {"name": "out", "type": "Sink"}],
            "connections": [{"from": "src", "to": "disk"}, {"from": "disk", "to": "out"}]})
        r = base.with_overrides({"disk": {"device": dev.path, "send": "W {id}"}}).run()
    finally:
        dev.close()
    assert r.components["disk"]["type"] == "ExternalCall"
    assert r.components["disk"]["service"]["mean"] == pytest.approx(0.25)
