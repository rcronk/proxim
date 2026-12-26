"""ANA-7d: a Pipeline's jobs billed in whole units of running time (hosted CI minutes), priced by per_billed_unit."""
import pytest

from proxim.model import Model


def ci(step_seconds, bill_by="1 min", costs=None, wait=0.0, gap=1000):
    d = {"name": "ci", "components": [
        {"name": "pushes", "type": "Source", "params": {"interarrival": gap, "kind": "push"}},
        {"name": "job", "type": "Pipeline", "params": {"bill_by": bill_by, "steps": [
            {"name": "a", "duration": step_seconds[0]}, {"name": "b", "duration": step_seconds[1], "deps": ["a"]}]}},
        {"name": "queue", "type": "Delay", "params": {"delay": wait}},
        {"name": "runners", "type": "Server", "params": {"capacity": 4}},
        {"name": "done", "type": "Sink"}],
        "connections": [{"from": "pushes", "to": "job.in"}, {"from": "job.steps", "to": "queue"}, {"from": "queue", "to": "runners"},
                        {"from": "runners", "to": "job.done"}, {"from": "job.out", "to": "done"}]}
    if bill_by is None:
        del d["components"][1]["params"]["bill_by"]
    if costs:
        d["costs"] = costs
    return Model.from_dict(d)


def test_a_short_job_is_billed_a_whole_minute_and_a_long_one_rounds_up():
    r = ci([5, 8]).run(duration=10_500, seed=0)                    # 10 jobs of 13 s
    j = r.components["job"]
    assert j["jobs_completed"] == 10 and j["billed_units"] == 10 and j["billed_time"] == pytest.approx(130)
    assert ci([50, 75]).run(duration=10_500, seed=0).components["job"]["billed_units"] == 30      # 125 s is 3 minutes
    assert ci([60, 60]).run(duration=10_500, seed=0).components["job"]["billed_units"] == 20      # exactly 2
    assert "billed_units" not in ci([5, 8], bill_by=None).run(duration=10_500, seed=0).components["job"]


def test_the_wait_for_a_worker_before_the_first_step_is_not_billed():
    # every step waits 30 s on its way to a runner: the wait before the first step is not billed, the one between is
    j = ci([20, 20], wait=30).run(duration=10_500, seed=0).components["job"]
    assert j["billed_time"] == pytest.approx(10 * 70) and j["billed_units"] == 20


def test_billed_units_are_priced_and_refused_without_a_bill_by():
    m = ci([5, 8], costs={"components": {"job": {"per_billed_unit": 0.006}}})
    r = m.run(duration=10_500, seed=0)
    assert r.cost["components"]["job"]["billed"] == pytest.approx(0.06) and r.cost["spend"] == pytest.approx(0.06)
    assert r.metric("cost.components.job.billed_units") == 10
    from proxim.analysis import cost_lines
    assert "for billed units" in "\n".join(cost_lines(r.cost))
    bad = ci([5, 8], bill_by=None, costs={"components": {"job": {"per_billed_unit": 0.006}}})
    assert any("give job a bill_by" in str(p) for p in bad.validate())


def test_the_home_projects_ci_model_counts_billed_minutes_and_taps_are_the_difference():
    from proxim.experiments import run_replications
    m = Model.load("examples/home_projects_ci.yaml")
    cfg = {"duration": "31 d", "warmup": "1 d"}
    now = run_replications(m, 4, cfg)
    before = run_replications(m, 4, cfg, overrides={"gate_inv_web.failure": 0})        # every tap runs invariants
    tests_now, inv_now = now.metric("components.tests.billed_units"), now.metric("components.invariants.billed_units")
    assert (tests_now == before.metric("components.tests.billed_units")).all()        # the same months, the same tests runs
    taps = before.metric("components.invariants.billed_units") - inv_now
    assert 500 < taps.mean() < 1100                                                    # 27 taps a day, a minute each
    jobs = now.metric("components.tests.jobs_completed") + now.metric("components.tests.jobs_failed")
    assert 5.4 < (tests_now / jobs).mean() < 6.2                                       # measured: 5.93 billed minutes a job
    assert (now.metric("cost.spend") == tests_now + inv_now).all()
