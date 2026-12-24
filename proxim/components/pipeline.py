"""DAG workload component (CMP-6) with critical-path tracking (ANA-4)."""
from __future__ import annotations

from collections import Counter
from typing import Any

from ..errors import ModelError
from ..monitors import SampleMonitor
from .base import spec_value, Component, Item, Param, registry, resolve_attr


STEP_KEYS = ["name", "deps", "duration", "attrs", "kind", "failure", "when", "spec"]


class _JobState:
    __slots__ = ("job", "remaining", "dispatched", "finished", "service", "started", "failed", "skipped")

    def __init__(self, job: Item, steps):
        self.job = job
        self.failed: str | None = None
        self.skipped: set[str] = set()
        self.remaining = {s["name"]: len(s.get("deps", [])) for s in steps}
        self.dispatched: dict[str, float] = {}
        self.started: dict[str, float] = {}
        self.finished: dict[str, float] = {}
        self.service: dict[str, float] = {}


@registry.register
class Pipeline(Component):
    """Runs a DAG of steps for each incoming job.

    Each ready step is emitted on `steps` as a step item (kind "step", attrs
    include `step` and `job_id`, work = sampled duration). Completed step items
    return on `done`; when all steps are finished the job leaves on `out`.
    """
    type_name = "Pipeline"
    inputs = ["in", "done"]
    outputs = ["steps", "out", "failed"]
    optional_outputs = ("failed",)  # failed jobs leave by `out` (marked) when nothing is connected here
    params = {
        "steps": Param(kind="list", required=True,
                       description="[{name, deps: [...], duration: <time spec>, attrs: {...}, kind: 'step', "
                                   "failure: <probability>, when: {attr: value or [values]}}]; a failed step fails the job "
                                   "and skips the rest; a step whose `when` does not match the job's attributes "
                                   "is skipped for that job and counts as done at once"),
        "on_failure": Param(kind="string", default="stop", choices=["stop", "continue"],
                            description="when a step fails: `stop` starts no more steps of that job (those running "
                                        "finish), or `continue` skips only the steps that depended on it and runs "
                                        "the rest, as a CI run does; either way the job leaves by `failed`"),
        "max_jobs": Param("count", default=1000, description="kept job records for reporting"),
    }

    def __init__(self, name, **values):
        super().__init__(name, **values)
        steps = self.values["steps"]
        if not steps:
            raise ModelError(f"{name}: steps must be non-empty")
        self.steps: list[dict[str, Any]] = []
        names = set()
        for s in steps:
            if not isinstance(s, dict) or "name" not in s:
                raise ModelError(f"{name}: each step needs a name")
            unknown = [k for k in s if k not in STEP_KEYS]
            if unknown:
                import difflib
                near = difflib.get_close_matches(str(unknown[0]), STEP_KEYS, n=1, cutoff=0.5)
                raise ModelError(f"{name}: step {s['name']!r}: unknown key {unknown[0]!r}"
                                 + (f"; did you mean {near[0]!r}?" if near else "")
                                 + f" (a step has {', '.join(STEP_KEYS)})")
            if s["name"] in names:
                raise ModelError(f"{name}: duplicate step {s['name']!r}")
            names.add(s["name"])
            duration, attrs, kind = s.get("duration"), dict(s.get("attrs", {})), s.get("kind", "step")
            if s.get("spec"):
                from ..specs import default_library, SpecError
                try:
                    sp = default_library().resolve(s["spec"])
                except SpecError as e:
                    raise ModelError(f"{name}: step {s['name']!r}: {e}") from None
                if sp.type != "Step":
                    raise ModelError(f"{name}: step {s['name']!r} references {s['spec']!r} which is not a Step spec")
                if duration is None:
                    duration = sp.params.get("duration")
                attrs = {**sp.params.get("attrs", {}), **attrs}
                kind = s.get("kind", sp.params.get("kind", "step"))
                if "failure" not in s and sp.params.get("failure") is not None:
                    s = {**s, "failure": sp.params["failure"]}
            failure = float(s.get("failure") or 0.0)
            if not 0.0 <= failure <= 1.0:
                raise ModelError(f"{name}: step {s['name']!r}: failure must be a probability")
            when = s.get("when") or {}
            if not isinstance(when, dict):
                raise ModelError(f"{name}: step {s['name']!r}: when must be a mapping of a job attribute to the "
                                 f"value, or list of values, the step runs for, e.g. when: {{change: [code, docs]}}")
            when = {str(k): (list(v) if isinstance(v, (list, tuple, set)) else [v]) for k, v in when.items()}
            self.steps.append({"name": s["name"], "deps": list(s.get("deps", [])), "duration": duration,
                               "attrs": attrs, "kind": kind, "spec": s.get("spec"), "failure": failure, "when": when})
        for s in self.steps:
            for d in s["deps"]:
                if d not in names:
                    raise ModelError(f"{name}: step {s['name']!r} depends on unknown step {d!r}")
        self._order = self._toposort()
        self._duration = {s["name"]: (resolve_attr(s["duration"]) if s["duration"] is not None else None)
                          for s in self.steps}
        self._failure = {s["name"]: s["failure"] for s in self.steps}
        self._attr_values = {s["name"]: {k: resolve_attr(v) for k, v in s["attrs"].items()} for s in self.steps}
        self._dependents = {s["name"]: [t["name"] for t in self.steps if s["name"] in t["deps"]] for s in self.steps}
        self._deps = {s["name"]: s["deps"] for s in self.steps}
        self._when = {s["name"]: s["when"] for s in self.steps}
        self._roots = [n for n in self._order if not self._deps[n]]

    def _toposort(self) -> list[str]:
        indeg = {s["name"]: len(s["deps"]) for s in self.steps}
        order = [n for n, d in indeg.items() if d == 0]
        seen = list(order)
        i = 0
        while i < len(seen):
            n = seen[i]
            i += 1
            for t in self.steps:
                if n in t["deps"]:
                    indeg[t["name"]] -= 1
                    if indeg[t["name"]] == 0:
                        seen.append(t["name"])
        if len(seen) != len(self.steps):
            raise ModelError(f"{self.name}: step dependencies contain a cycle")
        return seen

    def setup(self):
        self.jobs: dict[int, _JobState] = {}
        self.jobs_completed = 0
        self.jobs_failed = 0
        self.job_latency = SampleMonitor()
        self.step_duration = {s["name"]: SampleMonitor() for s in self.steps}
        self.step_wait = {s["name"]: SampleMonitor() for s in self.steps}
        self.step_turnaround = {s["name"]: SampleMonitor() for s in self.steps}
        self.step_skipped: Counter = Counter()
        self.not_run: Counter = Counter()           # steps not run because one they needed failed (on_failure: continue)
        self.path_counts: Counter = Counter()
        self.on_path: Counter = Counter()
        self.records: list[dict] = []

    def reset_extra(self, now):
        self.jobs_completed = 0
        self.jobs_failed = 0
        self.job_latency.reset()
        for m in list(self.step_duration.values()) + list(self.step_wait.values()) + list(self.step_turnaround.values()):
            m.reset()
        self.path_counts = Counter()
        self.step_skipped = Counter()
        self.not_run = Counter()
        self.on_path = Counter()
        self.records = []

    def process(self):
        self.engine.process(self._completions())
        while True:
            job = yield self.receive("in")
            st = _JobState(job, self.steps)
            self.jobs[job.id] = st
            self.ctx.hold_item(job)
            for name in self._roots:
                yield from self._dispatch(st, name)
            if len(st.finished) == len(self.steps):          # every step was skipped for this job
                yield from self._finish(st)

    def _runs_for(self, name: str, job: Item) -> bool:
        return all(job.attrs.get(k) in allowed for k, allowed in self._when[name].items())

    def _dispatch(self, st: _JobState, name: str):
        job = st.job
        if not self._runs_for(name, job):
            # not for this job: done at once, taking no time and no server, and what waited on it goes ahead
            now = self.now
            st.dispatched[name] = st.started[name] = st.finished[name] = now
            st.service[name] = 0.0
            st.skipped.add(name)
            self.step_skipped[name] += 1
            self.log("skip", job, step=name)
            for dep in self._dependents[name]:
                st.remaining[dep] -= 1
                if st.remaining[dep] == 0:
                    yield from self._dispatch(st, dep)
            return
        dur = self._duration[name]
        work = self.evaluate(dur, job) if dur is not None else None
        attrs = {**job.attrs, **{k: self.evaluate(v, job) for k, v in self._attr_values[name].items()},
                 "step": name, "job_id": job.id, "pipeline": self.full_name}
        spec = next(s for s in self.steps if s["name"] == name)
        step = self.ctx.new_item(kind=spec["kind"], created=self.now, priority=job.priority, size=job.size,
                                 work=work, attrs=attrs, parent=job)
        st.dispatched[name] = self.now
        step.enter(self.full_name, self.now)
        self.log("dispatch", step, step=name)
        yield self.send("steps", step)

    def _completions(self):
        while True:
            step = yield self.receive("done")
            job = step.parent
            name = step.attrs.get("step")
            st = self.jobs.get(job.id) if job is not None else None
            if st is None or name not in st.remaining:
                raise ModelError(f"{self.full_name}: got a completed step that does not belong to an active job")
            now = self.now
            service = step.meta.get("service_time", now - st.dispatched[name])
            st.finished[name] = now
            st.service[name] = service
            st.started[name] = now - service
            turnaround = now - st.dispatched[name]
            self.step_duration[name].add(service)
            self.step_turnaround[name].add(turnaround)
            self.step_wait[name].add(max(0.0, turnaround - service))
            step.exit(now)
            self.ctx.item_absorbed(step)
            go_on = self.param("on_failure") == "continue"
            if st.failed and not go_on:
                # a sibling step already failed this job: the stragglers are drained, and the last one home lets it go
                if not self._in_flight(st):
                    yield from self._finish(st)
                continue
            p_fail = self._failure[name]
            if p_fail > 0 and self.rng.random() < p_fail:
                st.failed = st.failed or name
                self.log("step_failed", step, step=name, level="info")
                if go_on:
                    self._skip_dependents(st, name)         # what needed it will not run; the rest of the job goes on
                    if len(st.finished) == len(self.steps):
                        yield from self._finish(st)
                elif not self._in_flight(st):
                    yield from self._finish(st)
                continue
            for dep in self._dependents[name]:
                st.remaining[dep] -= 1
                if st.remaining[dep] == 0 and dep not in st.finished:
                    yield from self._dispatch(st, dep)
            if len(st.finished) == len(self.steps):
                yield from self._finish(st)

    def _skip_dependents(self, st: _JobState, name: str) -> None:
        now = self.now
        for dep in self._dependents[name]:
            if dep not in st.finished and dep not in st.dispatched:
                st.dispatched[dep] = st.started[dep] = st.finished[dep] = now
                st.service[dep] = 0.0
                st.skipped.add(dep)
                self.not_run[dep] += 1
                self._skip_dependents(st, dep)

    def _in_flight(self, st: _JobState) -> bool:
        return any(n in st.dispatched and n not in st.finished for n in st.remaining)

    def _critical_path(self, st: _JobState) -> list[str]:
        last = max(st.finished, key=lambda n: st.finished[n])
        path = [last]
        cur = last
        while True:
            deps = self._deps[cur]
            if not deps:
                break
            gate = max(deps, key=lambda d: st.finished[d])
            path.append(gate)
            cur = gate
        path.reverse()
        return path

    def _finish(self, st: _JobState):
        job = st.job
        del self.jobs[job.id]
        path = [n for n in self._critical_path(st) if n not in st.skipped]
        if st.failed:
            self.jobs_failed += 1
            job.attrs["failed_step"] = st.failed
            job.meta["failures"] = job.meta.get("failures", 0) + 1
        else:
            self.path_counts[tuple(path)] += 1
            for n in path:
                self.on_path[n] += 1
            self.jobs_completed += 1
            self.job_latency.add(self.now - job.created)
        job.meta["steps"] = {n: {"dispatched": st.dispatched[n], "started": st.started[n], "finished": st.finished[n],
                                 "service": st.service[n]} for n in st.finished if n not in st.skipped}
        if st.skipped:
            job.meta["skipped_steps"] = sorted(st.skipped)
        job.attrs["critical_path"] = path
        if len(self.records) < int(self.param("max_jobs") or 0):
            self.records.append({"job_id": job.id, "created": job.created, "finished": self.now,
                                 "steps": job.meta["steps"], "critical_path": path})
        self.ctx.release_item(job)
        # The job's open history entry (from receive) is closed by send(); no second entry.
        if st.failed:
            self.log("job_failed", job, step=st.failed, level="info")
            port = "failed" if self.out_ports["failed"].target is not None else "out"
            yield self.send(port, job)
            return
        self.log("job_done", job)
        yield self.send("out", job)

    def parameters(self, prefix: str) -> list[dict[str, Any]]:
        out = super().parameters(prefix)
        for st in self.steps:
            dur = st.get("duration")
            try:
                val = spec_value(dur) if dur is not None else None
            except ModelError:
                val = "<callable>"
            out.append({"path": f"{prefix}.steps.{st['name']}.duration", "component": prefix,
                        "param": f"steps.{st['name']}.duration", "type": "Step", "dimension": "time", "kind": "quantity",
                        "value": val, "default": None, "description": f"duration of step {st['name']!r}"})
            out.append({"path": f"{prefix}.steps.{st['name']}.failure", "component": prefix,
                        "param": f"steps.{st['name']}.failure", "type": "Step", "dimension": "dimensionless",
                        "kind": "quantity", "value": st.get("failure", 0.0), "default": 0.0,
                        "description": f"failure probability of step {st['name']!r}"})
        return out

    def extra_stats(self, now):
        n = self.jobs_completed
        steps = {}
        for s in self.steps:
            name = s["name"]
            steps[name] = {"duration": self.step_duration[name].summary(), "wait": self.step_wait[name].summary(),
                           "turnaround": self.step_turnaround[name].summary(), "deps": list(s["deps"])}
            if s["when"]:
                steps[name]["skipped"] = self.step_skipped[name]
            if self.not_run[name]:
                steps[name]["not_run"] = self.not_run[name]
        most_common = list(self.path_counts.most_common(1)[0][0]) if self.path_counts else []
        cp_steps = {}
        for s in self.steps:
            name = s["name"]
            cp_steps[name] = {"on_path_fraction": (self.on_path[name] / n) if n else 0.0,
                              "on_path_count": self.on_path[name],
                              "mean_duration": self.step_duration[name].mean,
                              "mean_wait": self.step_wait[name].mean}
            if s["when"]:
                cp_steps[name]["skipped"] = self.step_skipped[name]
        return {"jobs_completed": n, "jobs_failed": self.jobs_failed, "jobs_active": len(self.jobs),
                "job_latency": self.job_latency.summary(),
                "steps": steps,
                "critical_path": {"most_common": most_common,
                                  "paths": [{"path": list(p), "count": c} for p, c in self.path_counts.most_common(10)],
                                  "steps": cp_steps},
                "jobs": list(self.records)}
