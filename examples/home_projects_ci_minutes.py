"""Will the home-projects CI fit in the plan's 2,000 billed minutes a month, and what does each option cost or save?

    uv run python examples/home_projects_ci_minutes.py

Each option is a set of switches on the model (gate_*.failure: 0 runs the workflow for that kind of trigger, 1 does
not). Every option runs the same 40 months (the same draws of measured days), so the options are compared month by month.
"""
from pathlib import Path

import numpy as np

from proxim.experiments import run_replications
from proxim.model import Model

ALLOWANCE, MONTHS = 2000, 40
model = Model.load(str(Path(__file__).parent / "home_projects_ci.yaml"))
CFG = {"duration": "31 d", "warmup": "1 d"}
OPTIONS = [
    ("before 23 December: every tap runs invariants", {"gate_inv_web.failure": 0}),
    ("now: taps skip invariants", {}),
    ("now, and tests on the pull request only", {"gate_tests_push.failure": 1}),
    ("now, and tests on the push to main only", {"gate_tests_pr.failure": 1}),
    ("now, and invariants on pull requests and daily only", {"gate_inv_push.failure": 1}),
]
print(f"billed minutes per 30 days, {MONTHS} simulated months each; the plan includes {ALLOWANCE}\n")
print(f"{'option':52s} {'mean':>6s} {'middle 80% of months':>22s} {'months over':>12s} {'tests':>6s} {'invariants':>10s} {'deploys':>8s}")
for label, ov in OPTIONS:
    r = run_replications(model, MONTHS, CFG, overrides=ov)
    used = r.metric("cost.spend")
    lo, hi = np.percentile(used, [10, 90])
    print(f"{label:52s} {used.mean():6.0f} {lo:10.0f} to {hi:<8.0f} {np.mean(used > ALLOWANCE):11.0%} "
          f"{r.metric('components.tests.billed_units').mean():6.0f} {r.metric('components.invariants.billed_units').mean():10.0f} "
          f"{r.metric('components.deployed.in_count').mean():8.0f}")

# The same question put to advise: the cost is billed minutes, and three things count at once (the tests runs, the
# invariants runs and the deploys), so nothing that drops a workflow is called free; it lists what each saving gives up.
from proxim.advise import advise

a = advise(model, {"gate_tests_pr.failure": [0, 1], "gate_tests_push.failure": [0, 1], "gate_inv_push.failure": [0, 1]},
           CFG, "components.tests.jobs_completed", better="higher", replications=12,
           watch=[{"metric": "components.invariants.jobs_completed"}, {"metric": "components.deployed.in_count"}])
print("\n" + a["text"].split("## Costs less")[0])
