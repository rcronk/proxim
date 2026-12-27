"""The home-projects CI against its plan's 2,000 billed minutes a month, as an allowance in the model itself.

    uv run python examples/home_projects_ci_allowance.py

The model file is not changed: a level that goes back to zero every 30 days, `bill_to` on the two billed
workflows and an allowance are added here, in memory. One run of 40 months then gives every month's use, the
months that go over and what the excess would cost. The price of a minute beyond the plan is an assumption with
a range (GitHub's list price for a standard Linux runner has been 0.006 to 0.008 USD); the minutes are what the
model is fitted to.
"""
from pathlib import Path

import numpy as np
import yaml

from proxim.model import Model

HERE = Path(__file__).parent
INCLUDED, MONTHS, MONTH = 2000, 40, 30 * 86400
OPTIONS = [
    ("before 23 December: every tap runs invariants", {"gate_inv_web.failure": 0}),
    ("now: taps skip invariants", {}),
    ("now, and tests on the pull request only", {"gate_tests_push.failure": 1}),
    ("now, and invariants on pull requests and daily only", {"gate_inv_push.failure": 1}),
]


def with_allowance() -> Model:
    d = yaml.safe_load((HERE / "home_projects_ci.yaml").read_text(encoding="utf-8"))
    d["library"] = [str(HERE / "library")]
    d["levels"] = {"ci_minutes": {"start": 0, "reset_every": "30 d"}}
    for c in d["components"]:
        if c["name"] in ("tests", "invariants"):
            c["params"]["bill_to"] = "ci_minutes"
    d["costs"] = {"currency": "USD", "allowances": {"ci_minutes": {
        "included": INCLUDED, "over_per_unit": {"amount": 0.008, "source": "assumed", "low": 0.006, "high": 0.008}}}}
    return Model.from_dict(d)


def main(months: int = MONTHS, seed: int = 0) -> list[dict]:
    model, rows = with_allowance(), []
    print(f"billed minutes a month over {months} simulated months in one run; the plan includes {INCLUDED}\n")
    print(f"{'option':52s} {'mean':>6s} {'middle 80% of months':>22s} {'months over':>12s} {'excess a year':>14s} {'USD a year':>11s}")
    for label, ov in OPTIONS:
        r = model.with_overrides(ov).run(duration=(months + 1) * MONTH, warmup=MONTH, seed=seed)
        used = np.array([p["added"] for p in r.levels["ci_minutes"]["periods"]])
        a = r.cost["allowances"]["ci_minutes"]
        lo, hi = np.percentile(used, [10, 90])
        rows.append({"option": label, "mean": float(used.mean()), "over": a["periods_over"] / a["periods"],
                     "excess_a_year": a["over"] * 12 / months, "usd_a_year": a["total"] * 12 / months})
        print(f"{label:52s} {used.mean():6.0f} {lo:10.0f} to {hi:<8.0f} {rows[-1]['over']:11.0%} "
              f"{rows[-1]['excess_a_year']:14.0f} {rows[-1]['usd_a_year']:11.2f}")
    return rows


if __name__ == "__main__":
    main()
