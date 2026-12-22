"""Statistics collectors used by components and resources."""
import pytest

from proxim.monitors import LevelMonitor, SampleMonitor


def test_level_monitor_time_weighted_mean_and_max():
    m = LevelMonitor(start_time=0.0, initial=0)
    m.record(0.0, 2)      # level 2 for 0..4
    m.record(4.0, 0)      # level 0 for 4..6
    m.record(6.0, 4)      # level 4 for 6..10
    assert m.time_weighted_mean(10.0) == pytest.approx((2 * 4 + 0 * 2 + 4 * 4) / 10)
    assert m.max == 4
    assert m.current == 4
    assert m.fraction_above(0, 10.0) == pytest.approx(0.8)


def test_level_monitor_reset_keeps_current_level():
    m = LevelMonitor(0.0)
    m.record(0.0, 3)
    m.reset(5.0)
    assert m.current == 3
    assert m.max == 3
    assert m.time_weighted_mean(10.0) == pytest.approx(3)
    assert m.series() == [(5.0, 3)]


def test_level_monitor_increment_decrement():
    m = LevelMonitor(0.0)
    m.increment(1.0)
    m.increment(2.0)
    m.decrement(3.0)
    assert m.current == 1 and m.max == 2


def test_sample_monitor_statistics():
    s = SampleMonitor()
    for v in [1, 2, 3, 4, 5]:
        s.add(v)
    assert s.count == 5
    assert s.mean == 3
    assert s.min == 1 and s.max == 5
    assert s.percentile(50) == 3
    summary = s.summary()
    assert summary["count"] == 5 and summary["p95"] == pytest.approx(4.8)
    s.reset()
    assert s.count == 0 and s.summary()["mean"] is None


def test_sample_monitor_percentiles_with_many_samples():
    s = SampleMonitor()
    for v in range(1000):
        s.add(v)
    assert s.percentile(99) == pytest.approx(989.01)
