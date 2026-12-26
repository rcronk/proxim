"""VAL-1: a measured figure carries the range its own samples allow, so a prediction can be judged against it."""
import numpy as np

from proxim.importers.base import MeasurementRun
from proxim.model import Model
from proxim.validation import compare_to_measurements


def run_of(durations):
    return MeasurementRun(source="test", records=[{"component": "s", "duration": float(d)} for d in durations])


def model(service):
    return Model.from_dict({"name": "m", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 10}},
        {"name": "s", "type": "Server", "params": {"service_time": service}},
        {"name": "z", "type": "Sink"}], "connections": [{"from": "a", "to": "s"}, {"from": "s", "to": "z"}]})


def test_a_measured_mean_carries_its_range_and_says_whether_the_prediction_is_inside():
    rng = np.random.default_rng(1)
    measured = run_of(rng.normal(5.0, 1.0, 50))                 # the mean is known to about +/- 0.28
    c = compare_to_measurements(model(5.1).run(duration=2000, seed=0), measured, {"components.s.service.mean": ("s", "duration", "mean")})
    row = c["metrics"]["components.s.service.mean"]
    assert row["measured_low"] < row["measured"] < row["measured_high"]
    assert 0.4 < row["measured_high"] - row["measured_low"] < 0.75
    assert row["within_measured"] is True
    far = compare_to_measurements(model(6.0).run(duration=2000, seed=0), measured, {"components.s.service.mean": ("s", "duration", "mean")})
    assert far["metrics"]["components.s.service.mean"]["within_measured"] is False
    again = compare_to_measurements(model(5.1).run(duration=2000, seed=0), measured, {"components.s.service.mean": ("s", "duration", "mean")})
    assert again["metrics"]["components.s.service.mean"]["measured_low"] == row["measured_low"]      # the same draw every time


def test_a_range_widens_with_fewer_samples_and_is_left_out_for_a_handful():
    rng = np.random.default_rng(2)
    x = rng.exponential(10.0, 400)
    m = {"components.s.service.p90": ("s", "duration", "p90")}
    r = model(10).run(duration=2000, seed=0)
    wide = compare_to_measurements(r, run_of(x[:25]), m)["metrics"]["components.s.service.p90"]
    narrow = compare_to_measurements(r, run_of(x), m)["metrics"]["components.s.service.p90"]
    assert wide["measured_high"] - wide["measured_low"] > 2 * (narrow["measured_high"] - narrow["measured_low"])
    few = compare_to_measurements(r, run_of(x[:4]), m)["metrics"]["components.s.service.p90"]
    assert "measured_low" not in few and "within_measured" not in few
