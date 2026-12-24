"""The experiment runner: no fork from a process with threads, and no repeats of a run that cannot differ."""
import threading

import pytest

from proxim import experiments
from proxim.components.base import Component, Param, registry
from proxim.components.basic import Server, Sink, Source
from proxim.experiments import RunConfig, run_replications
from proxim.model import Model


def queue(random=True):
    m = Model("q")
    if random:
        m.add(Source("a", interarrival={"dist": "exponential", "mean": 1.0}, kind="req"))
        m.add(Server("s", service_time={"dist": "exponential", "mean": 0.7}))
    else:
        m.add(Source("a", interarrival=1.0, kind="req"))
        m.add(Server("s", service_time=0.7))
    m.add(Sink("z"))
    m.connect("a", "s"); m.connect("s", "z")
    return m


CFG = RunConfig(duration=500, warmup=50)


def counting(monkeypatch):
    calls = []
    real = experiments._run_one
    monkeypatch.setattr(experiments, "_run_one", lambda *job: calls.append(job[2]) or real(*job))
    return calls


def test_a_model_with_nothing_random_is_run_once_for_all_its_seeds(monkeypatch):
    calls = counting(monkeypatch)
    reps = run_replications(queue(random=False), 5, CFG, parallel=False)
    assert calls == [0]                                       # the first seed; the other four cannot differ
    assert reps.n == 5 and reps.seeds == [0, 1, 2, 3, 4]
    assert [r.get("stands_for_seed") for r in reps.results] == [None, 0, 0, 0, 0]
    assert [r["seed"] for r in reps.results] == [0, 1, 2, 3, 4]
    ci = reps.ci("items.req.latency.mean")
    assert ci["n"] == 5 and ci["half_width"] == 0.0


def test_a_random_model_is_run_for_every_seed(monkeypatch):
    calls = counting(monkeypatch)
    reps = run_replications(queue(), 4, CFG, parallel=False)
    assert sorted(calls) == [0, 1, 2, 3]
    assert len({r["items"]["req"]["latency"]["mean"] for r in reps.results}) == 4


def test_with_threads_about_the_runs_go_to_fresh_processes_not_a_fork(monkeypatch):
    used = []
    real = experiments._run_in_worker_processes
    monkeypatch.setattr(experiments, "_run_in_worker_processes", lambda *a: used.append(len(a[0])) or real(*a))
    stop = threading.Event()
    t = threading.Thread(target=stop.wait, daemon=True)
    t.start()
    try:
        par = run_replications(queue(), 4, CFG, parallel=True, workers=2)
    finally:
        stop.set()
        t.join()
    assert used == [3]                                        # the first seed alone, then the other three together
    ser = run_replications(queue(), 4, CFG, parallel=False)
    assert [r["items"] for r in par.results] == [r["items"] for r in ser.results]


def test_a_model_only_this_process_can_build_still_runs_in_parallel():
    @registry.register
    class OnlyHere(Component):
        """Passes items on after a random pause; registered in this test process alone."""
        type_name = "OnlyHereForTheRunnerTest"
        inputs = ["in"]
        outputs = ["out"]
        params = {"pause": Param("time", default=0.1)}

        def process(self):
            while True:
                item = yield self.receive("in")
                yield self.timeout(self.rng.random() * self.param("pause"))
                yield self.send("out", item)

    m = Model("local")
    m.add(Source("a", interarrival={"dist": "exponential", "mean": 1.0}, kind="req"))
    m.add(OnlyHere("p"))
    m.add(Sink("z"))
    m.connect("a", "p"); m.connect("p", "z")
    stop = threading.Event()
    t = threading.Thread(target=stop.wait, daemon=True)
    t.start()
    try:
        reps = run_replications(m, 3, CFG, parallel=True, workers=2)
    finally:
        stop.set()
        t.join()
    assert reps.n == 3 and all(r["items"]["req"]["completed"] > 300 for r in reps.results)


def test_a_real_error_in_a_parallel_run_is_raised_here():
    m = queue()
    stop = threading.Event()
    t = threading.Thread(target=stop.wait, daemon=True)
    t.start()
    try:
        with pytest.raises(Exception, match="nosuch"):
            run_replications(m, 3, CFG, overrides={"nosuch.capacity": 2}, parallel=True, workers=2)
    finally:
        stop.set()
        t.join()
