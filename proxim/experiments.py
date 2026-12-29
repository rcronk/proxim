"""Experiments (EXP-1..EXP-6): replications, sweeps, paired comparison, parallel runs, persistence."""
from __future__ import annotations

import itertools
import json
import math
import multiprocessing
import os
import pickle
import sqlite3
import struct
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from scipy import stats as sps

from .errors import MetricError, ModelError, unknown_metric
from .model import Model
from .results import Results
from .units import to_base


@dataclass
class RunConfig:
    duration: Any = None
    warmup: Any = 0.0
    items: int | None = None
    wall_time: float | None = None
    max_events: int | None = None
    log_level: str = "warning"

    def __post_init__(self):
        self.duration = to_base(self.duration, "time") if self.duration is not None else None
        self.warmup = to_base(self.warmup, "time") if self.warmup else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"duration": self.duration, "warmup": self.warmup, "items": self.items, "wall_time": self.wall_time,
                "max_events": self.max_events, "log_level": self.log_level}

    @classmethod
    def from_dict(cls, d: dict | "RunConfig") -> "RunConfig":
        if isinstance(d, RunConfig):
            return d
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Scenario:
    name: str
    overrides: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "overrides": self.overrides, "description": self.description}


def _run_one(model_dict: dict, overrides: dict, seed: int, config: dict) -> dict:
    m = Model.from_dict(model_dict)
    if overrides:
        m = m.with_overrides(overrides)
    r = m.run(duration=config["duration"], seed=seed, warmup=config["warmup"], items=config["items"],
              wall_time=config["wall_time"], max_events=config["max_events"], log_level=config["log_level"],
              log_max_rows=0)
    return r.to_dict(compact=True)


def _ci(values: np.ndarray, level: float = 0.95) -> dict[str, Any]:
    v = values[~np.isnan(values)]
    n = len(v)
    if n == 0:
        return {"mean": None, "std": None, "n": 0, "ci_low": None, "ci_high": None, "half_width": None}
    mean = float(np.mean(v))
    std = float(np.std(v, ddof=1)) if n > 1 else 0.0
    hw = float(sps.t.ppf((1 + level) / 2, n - 1) * std / math.sqrt(n)) if n > 1 else 0.0
    return {"mean": mean, "std": std, "n": n, "ci_low": mean - hw, "ci_high": mean + hw, "half_width": hw}


class ReplicationSet:
    def __init__(self, scenario: Scenario, seeds: list[int], results: list[dict]):
        self.scenario = scenario
        self.seeds = list(seeds)
        self.results = results
        self.flat: list[dict[str, float]] = [Results.from_dict(r).metrics_flat() for r in results]

    @property
    def name(self) -> str:
        return self.scenario.name

    @property
    def n(self) -> int:
        return len(self.results)

    def metrics(self) -> list[str]:
        keys: dict[str, None] = {}
        for f in self.flat:
            keys.update(dict.fromkeys(f))
        return list(keys)

    def metric(self, path: str) -> np.ndarray:
        return np.asarray([f.get(path, np.nan) for f in self.flat], dtype=float)

    def derive(self, name: str, expr: str) -> None:
        """A metric of the caller's own, worked out for each run from the others: m["cost.spend"] / m["items.job.completed"]."""
        for f in self.flat:
            f[name] = derived_metric(expr, f)

    def ci(self, path: str, level: float = 0.95) -> dict[str, Any]:
        return _ci(self.metric(path), level)

    def summary(self, level: float = 0.95) -> dict[str, dict[str, Any]]:
        return {m: self.ci(m, level) for m in self.metrics()}

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.scenario.name, "overrides": self.scenario.overrides, "scenario": self.scenario.to_dict(),
                "seeds": self.seeds, "results": self.results}

    @classmethod
    def from_dict(cls, d: dict) -> "ReplicationSet":
        sc = d["scenario"]
        return cls(Scenario(sc["name"], sc.get("overrides", {}), sc.get("description", "")), d["seeds"], d["results"])


expected_runs = None    # set by a command of several batches (a search) to the most runs it will make in all
on_progress = None      # set to fn(done, total, workers=1) to hear of each finished run of a batch (the CLI's "still running" note)


def derived_metric(expr: str, flat: dict[str, float]) -> float:
    from .errors import MetricError
    from .expr import Expression, ExpressionError
    try:
        return float(Expression(expr).evaluate({"m": flat}))
    except (ExpressionError, TypeError, ValueError) as e:
        raise MetricError(f"metric expression {expr!r}: {e} (it reads the run's metrics as m[\"path\"], for example "
                          f"m[\"cost.spend\"] / m[\"items.job.completed\"])") from None


def _same_for_every_seed(result: dict) -> bool:
    """Nothing in the run was drawn at random and no real code was timed: another seed gives the same run."""
    return result.get("random_streams") == 0 and result.get("stop_reason") != "wall_time" and not any(
        c.get("type") == "ExternalCall" for c in (result.get("components") or {}).values())


WORKER_GB = 0.5         # memory allowed for one worker process when the count is not given


def default_workers(available_gb: float | None = None) -> int:
    """Worker processes when none are asked for: one a processor, but no more than the free memory carries
    (one for each WORKER_GB available), and PROXIM_WORKERS when that is set."""
    asked = os.environ.get("PROXIM_WORKERS")
    if asked:
        try:
            return max(1, int(asked))
        except ValueError:
            raise ModelError(f"PROXIM_WORKERS must be a whole number, got {asked!r}") from None
    cpus = os.cpu_count() or 1
    if available_gb is None:
        try:
            with open("/proc/meminfo") as f:
                available_gb = next(int(line.split()[1]) for line in f if line.startswith("MemAvailable:")) / 2**20
        except (OSError, StopIteration, ValueError):
            return cpus
    return max(1, min(cpus, int(available_gb / WORKER_GB)))


def _execute(jobs: list[tuple[dict, dict, int, dict]], parallel: bool, workers: int | None,
             draws_at_random: bool = False) -> list[dict]:
    """Run the jobs and return their results in order. Jobs that differ only in their seed are run once when
    the first of them drew nothing at random: its result stands for the others. A caller that already knows the
    model draws at random says so, and all the jobs then run together and not in two waves."""
    tell = on_progress
    out: list[dict | None] = [None] * len(jobs)
    groups: dict[tuple, list[int]] = {}
    for i, (model_dict, overrides, _seed, config) in enumerate(jobs):
        groups.setdefault((id(model_dict), id(overrides), json.dumps(config, sort_keys=True, default=str)), []).append(i)
    if draws_at_random:
        groups = {(i,): [i] for i in range(len(jobs))}
    first = [g[0] for g in groups.values()]
    rest = [i for g in groups.values() for i in g[1:]]
    done = 0

    def heard(n_done, n_batch, pool=1):
        if tell:
            tell(done + n_done, len(jobs), pool)

    def run(indices):
        nonlocal done
        for i, r in zip(indices, _run_jobs([jobs[i] for i in indices], parallel, workers, heard)):
            out[i] = r
        done += len(indices)

    if rest:
        run(first)
        again = []
        for g in groups.values():
            if _same_for_every_seed(out[g[0]]):
                for i in g[1:]:
                    out[i] = {**out[g[0]], "seed": jobs[i][2], "stands_for_seed": jobs[g[0]][2]}
                done += len(g) - 1
            else:
                again += g[1:]
        if again:
            run(again)
        elif tell:
            tell(len(jobs), len(jobs), 1)
    else:
        run(first)
    return out


def _run_jobs(jobs: list[tuple], parallel: bool, workers: int | None, tell) -> list[dict]:
    if not parallel or len(jobs) < 2:
        out = []
        for j in jobs:
            out.append(_run_one(*j))
            tell(len(out), len(jobs))
        return out
    can_fork = "fork" in multiprocessing.get_all_start_methods()
    if not can_fork or threading.active_count() > 1:
        # a forked child of a process with threads can inherit a lock that no thread of its own will release
        return _run_in_worker_processes(jobs, workers, tell)
    with ProcessPoolExecutor(max_workers=workers or default_workers(), mp_context=multiprocessing.get_context("fork")) as pool:
        futures = [pool.submit(_run_one, *j) for j in jobs]
        done = 0
        for _ in as_completed(futures):
            done += 1
            tell(done, len(jobs), pool._max_workers)
        return [f.result() for f in futures]                 # in the jobs' order


def _run_in_worker_processes(jobs: list[tuple], workers: int | None, tell) -> list[dict]:
    """Fresh Python processes (python -m proxim._worker), one job at a time each, fed over pipes. A job that
    cannot cross (a callable in the model) or fails over there is run here instead, so a real error is raised
    here with its own traceback and a model that only this process can build still runs."""
    n = max(1, min(workers or default_workers(), len(jobs)))
    env = dict(os.environ)
    here = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join([here, *sys.path, env.get("PYTHONPATH", "")]).strip(os.pathsep)
    out: list[Any] = [None] * len(jobs)
    todo = list(enumerate(jobs))[::-1]
    local: list[int] = []
    lock = threading.Lock()
    count = [0]

    def serve():
        proc = None
        try:
            while True:
                with lock:
                    if not todo:
                        return
                    i, job = todo.pop()
                try:
                    data = pickle.dumps(job)
                    if proc is None:
                        proc = subprocess.Popen([sys.executable, "-m", "proxim._worker"], stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, env=env)
                    proc.stdin.write(struct.pack("<Q", len(data)) + data)
                    proc.stdin.flush()
                    head = proc.stdout.read(8)
                    state, value = pickle.loads(proc.stdout.read(struct.unpack("<Q", head)[0]))
                except Exception:
                    state, value = "error", None
                    if proc is not None:
                        proc.kill()
                        proc = None
                with lock:
                    if state == "ok":
                        out[i] = value
                        count[0] += 1
                        tell(count[0], len(jobs), n)
                    else:
                        local.append(i)
        finally:
            if proc is not None:
                try:
                    proc.stdin.close()
                    proc.wait(timeout=10)
                except Exception:
                    proc.kill()

    threads = [threading.Thread(target=serve, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for i in sorted(local):
        out[i] = _run_one(*jobs[i])
        count[0] += 1
        tell(count[0], len(jobs), n)
    return out


def run_replications(model: Model, n: int, config: RunConfig | dict, seeds: list[int] | None = None, base_seed: int = 0,
                     overrides: dict | None = None, scenario: Scenario | None = None, parallel: bool = True,
                     workers: int | None = None) -> ReplicationSet:
    cfg = RunConfig.from_dict(config)
    seeds = list(seeds) if seeds is not None else [base_seed + i for i in range(n)]
    scenario = scenario or Scenario("base", dict(overrides or {}))
    model_dict = model.to_dict()
    jobs = [(model_dict, scenario.overrides, s, cfg.to_dict()) for s in seeds]
    return ReplicationSet(scenario, seeds, _execute(jobs, parallel, workers))


class ExperimentResults:
    def __init__(self, scenarios: dict[str, ReplicationSet], config: RunConfig, model_name: str = ""):
        self.scenarios = scenarios
        self.config = config
        self.model_name = model_name

    def table(self, metric: str, level: float = 0.95) -> list[dict[str, Any]]:
        rows = []
        for name, reps in self.scenarios.items():
            c = reps.ci(metric, level)
            rows.append({"scenario": name, "overrides": reps.scenario.overrides, **c})
        return rows

    def compare(self, a: str, b: str, metric: str, level: float = 0.95) -> dict[str, Any]:
        return compare(self.scenarios[a], self.scenarios[b], metric, level)

    def comparisons(self, metric: str, base: str | None = None, level: float = 0.95) -> dict[str, dict[str, Any]]:
        """Paired difference of every other scenario against `base` (default: the first scenario)."""
        names = list(self.scenarios)
        base = base or names[0]
        out = {}
        for n in names:
            if n == base:
                continue
            try:
                out[n] = self.compare(base, n, metric, level)
            except (KeyError, ValueError):
                continue
        return out

    def to_dict(self, metrics: list[str] | None = None) -> dict[str, Any]:
        first = next(iter(self.scenarios.values()))
        mets = metrics if metrics is not None else first.metrics()
        comps = {m: self.comparisons(m) for m in mets} if len(self.scenarios) > 1 else {}
        return {"model": self.model_name, "config": self.config.to_dict(), "base": next(iter(self.scenarios)),
                "scenarios": {k: v.to_dict() for k, v in self.scenarios.items()},
                "comparisons": {m: c for m, c in comps.items() if c}}

    def best(self, metric: str, minimize: bool = True) -> str:
        rows = [(r["scenario"], r["mean"]) for r in self.table(metric) if r["mean"] is not None]
        if not rows:
            raise KeyError(f"metric {metric!r} not found in any scenario")
        return (min if minimize else max)(rows, key=lambda x: x[1])[0]

    @classmethod
    def from_dict(cls, d: dict) -> "ExperimentResults":
        return cls({k: ReplicationSet.from_dict(v) for k, v in d["scenarios"].items()}, RunConfig.from_dict(d["config"]),
                   d.get("model", ""))


def run_experiment(model: Model, scenarios: list[Scenario], replications: int, config: RunConfig | dict,
                   base_seed: int = 0, seeds: list[int] | None = None, parallel: bool = True,
                   workers: int | None = None) -> ExperimentResults:
    """Run every scenario with the same seeds (common random numbers) for paired comparison."""
    cfg = RunConfig.from_dict(config)
    seeds = list(seeds) if seeds is not None else [base_seed + i for i in range(replications)]
    names = [s.name for s in scenarios]
    if len(set(names)) != len(names):
        raise ModelError("scenario names must be unique")
    model_dict = model.to_dict()
    jobs = [(model_dict, sc.overrides, seed, cfg.to_dict()) for sc in scenarios for seed in seeds]
    for sc in scenarios:  # validate overrides up front for a clear error
        if sc.overrides:
            model.with_overrides(sc.overrides)
    out = _execute(jobs, parallel, workers)
    sets: dict[str, ReplicationSet] = {}
    i = 0
    for sc in scenarios:
        sets[sc.name] = ReplicationSet(sc, seeds, out[i:i + len(seeds)])
        i += len(seeds)
    return ExperimentResults(sets, cfg, model.name)


def compare(a: ReplicationSet, b: ReplicationSet, metric: str, level: float = 0.95) -> dict[str, Any]:
    """Paired comparison of b against a (same seeds): mean difference with CI and p-value."""
    if a.seeds != b.seeds:
        raise ValueError("paired comparison needs identical seeds in both replication sets")
    va, vb = a.metric(metric), b.metric(metric)
    mask = ~(np.isnan(va) | np.isnan(vb))
    va, vb = va[mask], vb[mask]
    n = len(va)
    if n == 0:
        raise MetricError(unknown_metric(metric, set(a.metrics()) | set(b.metrics())))
    scale = 1e-9 * max(1e-300, float(np.mean(np.abs(va))), float(np.mean(np.abs(vb))))
    diff = vb - va
    diff[np.abs(diff) <= scale] = 0.0           # rounding in the last place is not a difference
    c = _ci(diff, level)
    if n > 1 and c["std"] > 1e-12 * max(1.0, float(np.mean(np.abs(va)))):
        p = float(sps.ttest_rel(vb, va).pvalue)
    else:
        p = 0.0 if c["mean"] != 0 and n > 1 else 1.0     # one run against one run is no test
    mean_a = float(np.mean(va))
    return {"a": a.name, "b": b.name, "metric": metric, "n": n, "paired": True, "mean_a": mean_a,
            "mean_b": float(np.mean(vb)), "mean_diff": c["mean"], "std_diff": c["std"], "ci_low": c["ci_low"],
            "ci_high": c["ci_high"], "p_value": p, "relative_change": (c["mean"] / abs(mean_a)) if mean_a else None,
            "significant": bool(n > 1 and (c["ci_low"] > 0 or c["ci_high"] < 0)),
            # every replication of each side gave the same number: nothing was drawn at random
            "exact": bool(n > 1 and np.ptp(va) <= scale and np.ptp(vb) <= scale)}


def sweep(path: str, values: list[Any], name_fmt: str = "{path}={value}") -> list[Scenario]:
    return [Scenario(name_fmt.format(path=path, value=_fmt(v)), {path: v}) for v in values]


def grid(space: dict[str, list[Any]]) -> list[Scenario]:
    keys = list(space)
    out = []
    for combo in itertools.product(*(space[k] for k in keys)):
        ov = dict(zip(keys, combo))
        out.append(Scenario(", ".join(f"{k}={_fmt(v)}" for k, v in ov.items()), ov))
    return out


def _fmt(v: Any) -> str:
    if isinstance(v, dict):
        return json.dumps(v, sort_keys=True, separators=(",", ":"))
    return str(v)


class ResultsStore:
    """SQLite persistence for experiments, runs and predictions (EXP-6, VAL-3)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self._init()

    def _init(self):
        c = self.conn
        c.executescript("""
        CREATE TABLE IF NOT EXISTS experiments (
            id TEXT PRIMARY KEY, created TEXT, model TEXT, model_dict TEXT, config TEXT, scenarios TEXT, label TEXT);
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, experiment_id TEXT, scenario TEXT, overrides TEXT, seed INTEGER,
            metrics TEXT, results TEXT);
        CREATE TABLE IF NOT EXISTS predictions (
            id TEXT PRIMARY KEY, created TEXT, name TEXT, model_dict TEXT, metrics TEXT, notes TEXT,
            checked TEXT, actual TEXT, comparison TEXT);
        CREATE INDEX IF NOT EXISTS runs_exp ON runs(experiment_id);
        CREATE TABLE IF NOT EXISTS calibrations (
            id TEXT PRIMARY KEY, created TEXT, model TEXT, measurement_id TEXT, label TEXT, score REAL,
            metric_map TEXT, overrides TEXT, model_dict TEXT);
        CREATE TABLE IF NOT EXISTS calibrated_params (
            id INTEGER PRIMARY KEY AUTOINCREMENT, calibration_id TEXT, path TEXT, component TEXT, spec TEXT,
            param TEXT, override TEXT, value TEXT, mean REAL);
        CREATE INDEX IF NOT EXISTS cal_spec ON calibrated_params(spec);
        CREATE INDEX IF NOT EXISTS cal_path ON calibrated_params(path);
        """)
        cols = {r[1] for r in c.execute("PRAGMA table_info(calibrations)").fetchall()}
        if "improved" not in cols:
            c.execute("ALTER TABLE calibrations ADD COLUMN improved INTEGER")
        c.commit()

    def save_experiment(self, exp: ExperimentResults, model: Model | dict | None = None, label: str = "") -> str:
        exp_id = uuid.uuid4().hex[:12]
        model_dict = model.to_dict() if isinstance(model, Model) else (model or {})
        self.conn.execute("INSERT INTO experiments VALUES (?,?,?,?,?,?,?)",
                          (exp_id, _now(), exp.model_name or model_dict.get("name", ""), json.dumps(model_dict),
                           json.dumps(exp.config.to_dict()),
                           json.dumps({k: v.scenario.to_dict() for k, v in exp.scenarios.items()}), label))
        for name, reps in exp.scenarios.items():
            for seed, flat, res in zip(reps.seeds, reps.flat, reps.results):
                self.conn.execute("INSERT INTO runs (experiment_id, scenario, overrides, seed, metrics, results) VALUES (?,?,?,?,?,?)",
                                  (exp_id, name, json.dumps(reps.scenario.overrides), seed, json.dumps(flat),
                                   json.dumps(res, default=str)))
        self.conn.commit()
        return exp_id

    def list_experiments(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT id, created, model, label, config FROM experiments ORDER BY created DESC").fetchall()
        return [{"id": r["id"], "created": r["created"], "model": r["model"], "label": r["label"],
                 "config": json.loads(r["config"])} for r in rows]

    def load_experiment(self, exp_id: str) -> tuple[ExperimentResults, dict]:
        e = self.conn.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
        if e is None:
            raise KeyError(f"no experiment {exp_id!r}")
        scenarios = json.loads(e["scenarios"])
        sets: dict[str, ReplicationSet] = {}
        for name, sc in scenarios.items():
            rows = self.conn.execute("SELECT seed, results FROM runs WHERE experiment_id=? AND scenario=? ORDER BY id",
                                     (exp_id, name)).fetchall()
            sets[name] = ReplicationSet(Scenario(sc["name"], sc.get("overrides", {}), sc.get("description", "")),
                                        [r["seed"] for r in rows], [json.loads(r["results"]) for r in rows])
        return ExperimentResults(sets, RunConfig.from_dict(json.loads(e["config"])), e["model"]), json.loads(e["model_dict"])

    def list_runs(self, exp_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT id, scenario, overrides, seed, metrics FROM runs WHERE experiment_id=? ORDER BY id",
                                 (exp_id,)).fetchall()
        return [{"id": r["id"], "scenario": r["scenario"], "overrides": json.loads(r["overrides"]), "seed": r["seed"],
                 "metrics": json.loads(r["metrics"])} for r in rows]

    # -- predictions (VAL-3) ---------------------------------------------------
    def save_prediction(self, name: str, metrics: dict[str, Any], model: Model | dict | None = None, notes: str = "") -> str:
        pid = uuid.uuid4().hex[:12]
        model_dict = model.to_dict() if isinstance(model, Model) else (model or {})
        self.conn.execute("INSERT INTO predictions (id, created, name, model_dict, metrics, notes) VALUES (?,?,?,?,?,?)",
                          (pid, _now(), name, json.dumps(model_dict), json.dumps(metrics), notes))
        self.conn.commit()
        return pid

    def get_prediction(self, pid: str) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM predictions WHERE id=?", (pid,)).fetchone()
        if r is None:
            raise KeyError(f"no prediction {pid!r}")
        return {k: (json.loads(r[k]) if k in ("model_dict", "metrics", "actual", "comparison") and r[k] else r[k])
                for k in r.keys()}

    def list_predictions(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT id, created, name, checked FROM predictions ORDER BY created DESC").fetchall()
        return [dict(r) for r in rows]

    def record_actual(self, pid: str, actual: dict[str, Any], comparison: dict[str, Any]) -> None:
        self.conn.execute("UPDATE predictions SET checked=?, actual=?, comparison=? WHERE id=?",
                          (_now(), json.dumps(actual), json.dumps(comparison), pid))
        self.conn.commit()

    # -- calibration history (VAL-4) ------------------------------------------
    def save_calibration(self, model_name: str, measurement_id: str, score: float | None, metric_map: dict,
                         overrides: dict, params: list[dict], model_dict: dict | None = None, label: str = "",
                         improved: bool | None = None) -> str:
        """Record one calibration: its overall score and, per calibrated path, the resolved value
        and the spec the component came from, so later calls can show drift per spec."""
        cid = uuid.uuid4().hex[:12]
        self.conn.execute("INSERT INTO calibrations (id, created, model, measurement_id, label, score, metric_map, overrides, "
                          "model_dict, improved) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (cid, _now(), model_name, measurement_id, label, score, json.dumps(metric_map),
                           json.dumps(overrides, default=str), json.dumps(model_dict or {}, default=str),
                           None if improved is None else int(improved)))
        for p in params:
            self.conn.execute("INSERT INTO calibrated_params (calibration_id, path, component, spec, param, override, value, mean)"
                              " VALUES (?,?,?,?,?,?,?,?)",
                              (cid, p["path"], p.get("component"), p.get("spec"), p.get("param"),
                               json.dumps(p.get("override"), default=str), json.dumps(p.get("value"), default=str),
                               p.get("mean")))
        self.conn.commit()
        return cid

    def list_calibrations(self, spec: str | None = None, path: str | None = None, component: str | None = None,
                          model: str | None = None) -> list[dict[str, Any]]:
        """Calibrated parameters, oldest first, optionally filtered by spec, path, component or model."""
        where, args = [], []
        for col, val in (("p.spec", spec), ("p.path", path), ("p.component", component), ("c.model", model)):
            if val is not None:
                where.append(f"{col}=?")
                args.append(val)
        sql = ("SELECT c.id AS calibration_id, c.created, c.model, c.measurement_id, c.label, c.score, c.improved, "
               "p.path, p.component, p.spec, p.param, p.override, p.value, p.mean "
               "FROM calibrated_params p JOIN calibrations c ON c.id = p.calibration_id")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY c.created, p.id"
        out = []
        for r in self.conn.execute(sql, args).fetchall():
            d = dict(r)
            d["override"] = json.loads(d["override"]) if d["override"] else None
            d["value"] = json.loads(d["value"]) if d["value"] else None
            d["improved"] = None if d.get("improved") is None else bool(d["improved"])
            out.append(d)
        return out

    def close(self) -> None:
        self.conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
