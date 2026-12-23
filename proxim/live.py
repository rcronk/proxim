"""Live view of a run (VIS-7): watch items flow through the diagram while the simulation runs.

`LiveServer` runs a model in a background thread, usually paced to the wall clock (`speed` simulated seconds per
wall second), and serves a small local web page that draws the model and moves tokens as the engine logs events,
over server-sent events. A viewer who opens the page late starts from the items in flight at that moment. The run
can start when the first viewer connects (the default, so the beginning is not missed) or at once; it can be
stopped from the page or from code, and when it ends the page shows the summary and can colour the diagram by the
finished run. Real-code components (software-in-the-loop) show up like any other, which is the point: watch the
code under test working inside the simulated system at a chosen pace.
"""
from __future__ import annotations

import json
import math
import queue
import threading
import time as _time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import analysis
from .diagram import EventStream, ItemStates, build_graph, layout, live_html, render_svg
from .errors import ProximError
from .model import Model
from .results import Results
from .units import UnitError, to_base, format_quantity

STARTS = ("viewer", "now")
HEARTBEAT = 0.25            # wall seconds between clock updates sent to viewers
PULSE_WALL = 0.5            # wall seconds between engine wake-ups under pacing, so stop requests are seen promptly


class LiveServer:
    """Run a model and serve a live view of it on a local port.

    speed: simulated seconds per wall second (1 = real time, 60 = a simulated minute per second, 0 or None = as fast
    as possible). start: "viewer" starts the run when the first browser connects; "now" starts it immediately.
    """

    def __init__(self, model: Model, duration: Any = None, seed: int = 0, warmup: Any = 0, items: int | None = None,
                 speed: float | None = 1.0, host: str = "127.0.0.1", port: int = 0, title: str | None = None,
                 start: str = "viewer", max_events: int | None = None, log_max_rows: int | None = 1_000_000):
        if start not in STARTS:
            raise ProximError(f"start must be one of {', '.join(STARTS)}, not {start!r}")
        if speed is not None and not math.isfinite(speed):
            raise ProximError(f"speed must be a finite number of simulated seconds per wall second (0 means unpaced), not {speed}")
        if speed is not None and speed < 0:
            raise ProximError("speed cannot be negative (0 means unpaced)")
        if duration is None and items is None:
            raise ProximError("a live run needs a duration or an item count to stop at")
        self.model = model
        try:
            self.duration = float(to_base(duration, "time")) if duration is not None else None
        except UnitError as e:
            raise ProximError(f"duration {duration!r}: {e}") from None
        self.seed, self.warmup, self.items = seed, warmup, items
        self.speed = float(speed) if speed else None
        self.host, self.port, self.title, self.start_mode = host, port, title, start
        self.max_events, self.log_max_rows = max_events, log_max_rows
        self.graph = build_graph(model, None, title)
        layout(self.graph)
        self._stream = EventStream(self.graph)
        self._state = ItemStates(self.graph)
        self._lock = threading.Lock()
        self._clients: dict[int, queue.Queue] = {}
        self._client_seq = 0
        self._viewers_ever = 0
        self._go = threading.Event()
        self._stop = threading.Event()
        self._finished = threading.Event()
        self._engine = None
        self.results: Results | None = None
        self.error: str | None = None
        self.note: str | None = None
        self.state = "new"           # new | waiting | running | done | failed
        self._httpd: ThreadingHTTPServer | None = None
        self._threads: list[threading.Thread] = []
        self._page: str | None = None
        self._done_event: dict | None = None

    # -- lifecycle ------------------------------------------------------------
    @property
    def url(self) -> str:
        if self._httpd is None:
            raise ProximError("the server has not been started")
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}/"

    def start(self) -> str:
        """Bind the port, start serving, start (or arm) the run. Returns the URL to open."""
        if self._httpd is not None:
            return self.url
        server = self
        class Handler(_Handler):
            live = server
        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True
        self._page = live_html(self.model, self.title, graph=self.graph, speed=self.speed, duration=self.duration)
        self.state = "waiting" if self.start_mode == "viewer" else "running"
        if self.start_mode == "now":
            self._go.set()
        for target, name in ((self._httpd.serve_forever, "proxim-live-http"), (self._run, "proxim-live-run"),
                             (self._heartbeat, "proxim-live-heartbeat")):
            th = threading.Thread(target=target, name=name, daemon=True)
            th.start()
            self._threads.append(th)
        return self.url

    def stop(self) -> None:
        """Ask the run to stop at its next event (results cover what ran). A run still waiting for a viewer ends
        without running."""
        self._stop.set()
        self._go.set()

    def wait(self, timeout: float | None = None) -> Results | None:
        """Block until the run has finished (or failed); returns its Results, or None on timeout or failure."""
        self._finished.wait(timeout)
        return self.results

    @property
    def finished(self) -> bool:
        """True once the run thread has ended and `results` (or `error`) is final. `state` turns to "done" a moment
        earlier, so wait on this, not on `state`."""
        return self._finished.is_set()

    def close(self) -> None:
        """Stop the run if needed and shut the HTTP server down."""
        self.stop()
        self._finished.wait(5)
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        self._broadcast({"k": "lost", "text": "the server was closed"})

    def __enter__(self) -> "LiveServer":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _now(self) -> float:
        """Where the run is. A paced engine sleeps inside one step until the next event is due, and its own clock
        stays at the last event until then: the position is worked out from the wall clock, as the engine does,
        and held between the last event and the next (a run that cannot keep up is where its events are)."""
        eng = self._engine
        if eng is None:
            return 0.0
        now = eng.now
        if not self.speed or self.state != "running":
            return now
        env = eng._env
        try:
            paced = env.env_start + (_time.monotonic() - env.real_start) / env.factor
            nxt = env._queue[0][0] if env._queue else now
        except (AttributeError, IndexError):
            return now
        return max(now, min(paced, nxt, self.duration if self.duration is not None else math.inf))

    def status(self) -> dict:
        eng = self._engine
        # completed: items that reached a Sink since the warmup (the report counts completions per item kind)
        d = {"state": self.state, "url": self.url if self._httpd else None, "speed": self.speed,
             "duration": self.duration, "items": self.items, "seed": self.seed, "viewers": len(self._clients),
             "viewers_ever": self._viewers_ever, "time": self._now(),
             "events": eng.event_count if eng else 0, "completed": eng.completed_items if eng else 0,
             "in_flight": len(self._state)}
        if self.state == "waiting":
            d["note"] = "the run starts when the first viewer opens the page (start='now' to run at once)"
        if self.results is not None:
            d["stop_reason"] = self.results.stop_reason
        if self.note:
            d["note"] = self.note
        if self.error:
            d["error"] = self.error
        return d

    # -- the run ------------------------------------------------------------------
    def _run(self) -> None:
        self._go.wait()
        if self._stop.is_set() and self._engine is None:
            self.state = "done"
            self.note = "stopped before the run started: there are no results"
            self._broadcast({"k": "done", "t": 0.0, "events": 0, "completed": 0, "summary": self.note})
            self._finished.set()
            return
        self.state = "running"
        factor = (1.0 / self.speed) if self.speed else None
        try:
            self.results = self.model.run(duration=self.duration, seed=self.seed, warmup=self.warmup, items=self.items,
                                          log_level="trace", realtime_factor=factor, max_events=self.max_events,
                                          log_max_rows=self.log_max_rows, on_event=self._on_row, on_engine=self._on_engine,
                                          predicate=lambda e: self._stop.is_set())
            if self._stop.is_set() and self.results.stop_reason == "predicate":
                self.results.stop_reason = "stopped"      # the engine's word for it says nothing to a person
            self.state = "done"
            eng = self._engine
            try:
                summary = self._summary(self.results)
            except Exception as e:  # noqa: BLE001 - a summary problem must not hide the results
                summary = f"finished: {self.results.stop_reason} (summary unavailable: {e})"
            self._broadcast({"k": "done", "t": eng.now, "events": eng.event_count, "completed": eng.completed_items,
                             "stop_reason": self.results.stop_reason, "summary": summary})
        except Exception as e:  # noqa: BLE001 - the page and status() must learn of any failure
            self.state = "failed"
            self.error = f"{type(e).__name__}: {e}"
            eng = self._engine
            self._broadcast({"k": "done", "t": eng.now if eng else 0.0, "events": eng.event_count if eng else 0,
                             "completed": eng.completed_items if eng else 0, "summary": "the run failed: " + self.error})
        finally:
            self._finished.set()

    def _on_engine(self, engine) -> None:
        self._engine = engine
        if self.speed:
            engine.process(self._pulse(engine, PULSE_WALL * self.speed))

    @staticmethod
    def _pulse(engine, dt: float):
        # a silent periodic wake-up: between sparse events a paced engine sleeps inside one step, and the stop
        # predicate is only checked between steps. Each wake-up is one engine step that is not the model's, so it
        # is taken back out of the event count (a paced run then counts what an unpaced one does).
        engine.event_count -= 1
        while True:
            yield engine.timeout(dt)
            engine.event_count -= 1

    def _on_row(self, row: dict) -> None:
        ev = self._stream.convert(row, live=True)
        if ev is None:
            return
        with self._lock:
            self._state.apply(ev)
            for q in self._clients.values():
                q.put(ev)

    def _heartbeat(self) -> None:
        last = None
        while not self._finished.is_set():
            eng = self._engine
            ev = {"k": "time", "t": self._now(), "events": max(0, eng.event_count) if eng else 0,
                  "completed": eng.completed_items if eng else 0, "state": self.state}
            if ev != last:                       # the page runs its own clock between messages
                self._broadcast(ev)
                last = ev
            self._finished.wait(HEARTBEAT)

    def _broadcast(self, ev: dict) -> None:
        with self._lock:
            if ev.get("k") == "done":
                self._done_event = ev
            for q in self._clients.values():
                q.put(ev)

    def _summary(self, r: Results) -> str:
        lines = [f"finished: {r.stop_reason} at t = {format_quantity(r.end_time, 'time')} after {r.event_count} events "
                 f"({r.wall_seconds:.1f} s of wall time)"]
        for kind, it in sorted(r.items.items()):
            lat = (it.get("latency") or {}).get("mean")
            if not it["completed"] and any(o["completed"] for o in r.items.values()):
                continue                         # a kind that never reaches a sink (pipeline steps) is not news
            lines.append(f"{kind}: {it['completed']} completed, {it['throughput'] * 3600:.2f}/h"
                         + (f", mean latency {format_quantity(lat, 'time')}" if lat is not None else ""))
        for b in analysis.bottlenecks(r)[:3]:
            lines.append(f"busiest: {b['component']} at {b.get('utilization', 0):.0%}" if "utilization" in b
                         else f"busiest: {b.get('component')}")
        for w in analysis.warnings(r)[:3]:
            lines.append("warning: " + (w.get("message", str(w)) if isinstance(w, dict) else str(w)))
        return "\n".join(lines)

    # -- viewers ---------------------------------------------------------------
    def _subscribe(self) -> tuple[int, queue.Queue, dict]:
        with self._lock:
            self._client_seq += 1
            cid = self._client_seq
            q: queue.Queue = queue.Queue()
            self._clients[cid] = q
            self._viewers_ever += 1
            eng = self._engine
            init = {"k": "init", "initial": self._state.snapshot(), "t": eng.now if eng else 0.0, "state": self.state}
            if self._done_event is not None:          # a viewer arriving after the end sees the summary at once
                q.put(self._done_event)
        if self.start_mode == "viewer":
            self._go.set()
        return cid, q, init

    def _unsubscribe(self, cid: int) -> None:
        with self._lock:
            self._clients.pop(cid, None)


class _Handler(BaseHTTPRequestHandler):
    live: LiveServer
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        lv = self.live
        if path in ("/", "/index.html"):
            self._send(200, (lv._page or "").encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/events":
            self._events()
        elif path == "/status":
            self._send(200, json.dumps(lv.status(), default=str).encode(), "application/json")
        elif path == "/results.json":
            if lv.results is None:
                self._send(404, b'{"error": "the run has not finished"}', "application/json")
            else:
                self._send(200, lv.results.to_json(include_model=True).encode("utf-8"), "application/json")
        elif path == "/report.md":
            if lv.results is None:
                self._send(404, b"the run has not finished", "text/plain; charset=utf-8")
            else:
                self._send(200, analysis.report(lv.results, title=lv.title).encode("utf-8"), "text/markdown; charset=utf-8")
        elif path == "/diagram.svg":
            svg = render_svg(lv.model, lv.results, lv.title)
            self._send(200, svg.encode("utf-8"), "image/svg+xml")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/stop":
            self.live.stop()
            self._send(200, b'{"stopping": true}', "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def _events(self):
        lv = self.live
        cid, q, init = lv._subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self._write_event(init)
            while True:
                try:
                    # after the end nothing else is sent, so a short keep-alive is what notices a viewer leaving
                    ev = q.get(timeout=1 if lv.finished else 15)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                self._write_event(ev)
                if ev.get("k") == "lost":
                    break
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass                                        # the viewer went away
        finally:
            lv._unsubscribe(cid)

    def _write_event(self, ev: dict) -> None:
        self.wfile.write(b"data: " + json.dumps(ev, default=str).encode("utf-8") + b"\n\n")
        self.wfile.flush()


def serve(model: Model, duration: Any = None, seed: int = 0, warmup: Any = 0, items: int | None = None,
          speed: float | None = 1.0, host: str = "127.0.0.1", port: int = 0, title: str | None = None,
          start: str = "viewer", max_events: int | None = None, log_max_rows: int | None = 1_000_000) -> LiveServer:
    """Start a live view and return the server (its `url`, `wait()`, `stop()`, `close()`, `status()`, `results`).
    The arguments are LiveServer's. It is a context manager: `with serve(model, duration="1 h") as srv:` closes
    the server on the way out."""
    s = LiveServer(model, duration=duration, seed=seed, warmup=warmup, items=items, speed=speed, host=host, port=port,
                   title=title, start=start, max_events=max_events, log_max_rows=log_max_rows)
    s.start()
    return s
