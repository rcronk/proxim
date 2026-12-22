"""The full loop in one script: measure -> model -> validate -> experiment -> predict -> check.

Run with:  uv run python examples/closed_loop.py
It uses the GitHub Actions fixture shipped with the tests as the "real" data.
"""
import tempfile
from pathlib import Path

from proxim.analysis import bottlenecks, report, sensitivity
from proxim.components.basic import Server, Sink, Source
from proxim.components.pipeline import Pipeline
from proxim.experiments import ResultsStore, RunConfig
from proxim.importers import import_github_actions, propose_specs
from proxim.model import Model
from proxim.specs import Library, set_default_library
from proxim.validation import check_prediction, compare_to_measurements, record_prediction

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = Path(tempfile.mkdtemp(prefix="proxim-closed-loop-"))

# 1. Observe the real system: import job and step timings from the CI provider.
run = import_github_actions(ROOT / "tests" / "fixtures" / "github_jobs.json")
print("measured components:", run.components())

# 2. Turn measurements into specs with provenance, in a scratch library.
lib = Library(user_dir=SCRATCH / "library")
set_default_library(lib)
specs, fits = propose_specs(run, prefix="myrepo", author="closed_loop.py")
for s in specs:
    lib.add(s, overwrite=True)
print("proposed specs:", [s.name for s in specs])

# 3. Build the model from those specs: a two-step pipeline on a runner pool.
m = Model("myrepo-ci")
m.add(Source("commits", interarrival={"dist": "exponential", "mean": "20 min"}, kind="job"))
m.add(Pipeline("pipeline", steps=[{"name": "build", "spec": "myrepo/build/build"},
                                  {"name": "test", "spec": "myrepo/test/test", "deps": ["build"]}]))
m.add(Server("runners", capacity=2))
m.add(Sink("done"))
m.connect("commits", "pipeline.in")
m.connect("pipeline.steps", "runners")
m.connect("runners", "pipeline.done")
m.connect("pipeline.out", "done")

# 4. Run and validate against the measurements.
r = m.run(duration="7 d", seed=1, warmup="12 h")
print(report(r, title="Baseline"))
cmp = compare_to_measurements(r, run)
print("validation score (mean abs relative error):", cmp["score"])

# 5. Find what to change: which component limits job latency?
sens = sensitivity(m, RunConfig(duration="3 d", warmup="6 h"), objective="items.job.latency.mean", replications=3)
for row in sens["ranking"][:3]:
    print(f"{row['rank']}. {row['path']} ({row['kind']}): improvement {row['improvement']:.1f} s "
          f"[{row['ci_low']:.1f}, {row['ci_high']:.1f}]")

# 6. Record the prediction for the change we intend to make, then (later) check it.
store = ResultsStore(SCRATCH / "results.sqlite")
changed = m.with_overrides({"runners.capacity": 4}).run(duration="7 d", seed=1, warmup="12 h")
pid = record_prediction(store, "runners 2 -> 4", m, changed,
                        metrics=["items.job.latency.mean", "components.pipeline.steps.build.wait.mean"])
print("recorded prediction", pid)
# ... make the change in the real system, collect new job data, then:
later = import_github_actions(ROOT / "tests" / "fixtures" / "github_jobs.json")  # stand-in for post-change data
print("predicted vs actual:", check_prediction(store, pid, later)["metrics"])
print("top bottleneck after change:", bottlenecks(changed)[0]["component"])
