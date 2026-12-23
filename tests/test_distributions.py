"""DST-1, DST-3, DST-4: distributions, fitting, and independent seeded streams."""
import numpy as np
import pytest

from proxim.distributions import (
    Distribution, Constant, Uniform, Normal, LogNormal, Exponential, Gamma,
    Weibull, Triangular, Erlang, Choice, Empirical, Scaled, from_spec, fit,
    DistributionError,
)
from proxim.random import RandomStreams


def rng():
    return np.random.default_rng(123)


@pytest.mark.parametrize("dist, mean", [
    (Constant(3.0), 3.0),
    (Uniform(0, 2), 1.0),
    (Normal(5, 1), 5.0),
    (LogNormal(mean=2.0, std=0.5), 2.0),
    (Exponential(mean=2.0), 2.0),
    (Gamma(shape=2.0, scale=1.5), 3.0),
    (Weibull(shape=2.0, scale=1.0), 0.8862),
    (Triangular(0, 1, 2), 1.0),
    (Erlang(k=3, mean=6.0), 6.0),
    (Choice([1, 3], weights=[0.5, 0.5]), 2.0),
    (Empirical([1, 2, 3, 4]), 2.5),
])
def test_sample_means_match_parameters(dist, mean):
    samples = dist.sample(rng(), size=200_000)
    assert np.mean(samples) == pytest.approx(mean, rel=0.02)
    assert dist.mean() == pytest.approx(mean, rel=0.01)


def test_single_sample_is_scalar_float():
    x = Normal(1, 0.1).sample(rng())
    assert isinstance(x, float)


def test_truncated_normal_respects_bounds():
    d = Normal(0, 10, min=0, max=1)
    s = d.sample(rng(), size=10_000)
    assert s.min() >= 0 and s.max() <= 1


def test_nonnegative_default_for_time_like_distributions():
    # A normal with min=0 never returns negative service times.
    s = Normal(0.1, 1.0, min=0).sample(rng(), size=10_000)
    assert s.min() >= 0


def test_from_spec_forms():
    assert from_spec(2.5) == Constant(2.5)
    assert from_spec("5 ms", dimension="time") == Constant(0.005)
    d = from_spec({"dist": "normal", "mean": "10 ms", "std": "2 ms", "min": 0}, dimension="time")
    assert d == Normal(0.010, 0.002, min=0)
    d = from_spec({"dist": "exponential", "mean": "5 min"}, dimension="time")
    assert d == Exponential(300)
    d = from_spec({"dist": "exponential", "rate": "3 items/min"}, dimension="time")
    assert d.mean() == pytest.approx(20)
    d = from_spec({"dist": "choice", "values": ["small", "large"], "weights": [0.7, 0.3]})
    assert isinstance(d, Choice)
    d = from_spec({"dist": "empirical", "samples": [1, 2, 3]})
    assert isinstance(d, Empirical)
    d = from_spec({"dist": "empirical", "bins": [0, 1, 2], "counts": [10, 30]})
    assert 0 <= d.sample(rng()) <= 2


def test_spec_roundtrip():
    for d in [Constant(1), Uniform(1, 2), Normal(1, 2, min=0), LogNormal(mean=3, std=1), Exponential(4),
              Gamma(2, 3), Weibull(1.5, 2), Triangular(0, 1, 3), Erlang(2, 4), Choice([1, 2], [0.3, 0.7]),
              Empirical([1, 2, 3])]:
        assert from_spec(d.to_spec()) == d


def test_scaled_distribution():
    d = Scaled(Constant(10), 0.5)
    assert d.sample(rng()) == 5
    assert d.mean() == 5
    assert from_spec(d.to_spec()) == d


def test_bad_spec_rejected():
    with pytest.raises(DistributionError):
        from_spec({"dist": "nope"})
    with pytest.raises(DistributionError):
        from_spec({"dist": "normal", "mean": 1})  # missing std
    with pytest.raises(DistributionError):
        from_spec({"dist": "choice", "values": [1, 2], "weights": [1]})


def test_fit_recovers_family_and_parameters():
    samples = LogNormal(mean=2.0, std=1.0).sample(rng(), size=5000)
    results = fit(samples)
    assert results[0].family in ("lognormal", "gamma", "weibull")
    best = results[0].to_distribution()
    assert best.mean() == pytest.approx(2.0, rel=0.1)
    assert all(hasattr(r, "aic") and hasattr(r, "ks_statistic") and hasattr(r, "p_value") for r in results)
    # exponential data should prefer exponential (or its superset gamma)
    results = fit(Exponential(3.0).sample(rng(), size=5000))
    assert results[0].family in ("exponential", "gamma", "weibull")


def test_fit_handles_constant_samples():
    results = fit(np.full(100, 7.0))
    assert results[0].family == "constant"


def test_random_streams_are_independent_and_deterministic():
    a = RandomStreams(seed=1)
    b = RandomStreams(seed=1)
    assert a.stream("x").random() == b.stream("x").random()
    # adding another stream does not perturb an existing one
    c = RandomStreams(seed=1)
    c.stream("y").random()
    assert c.stream("x").random() == RandomStreams(seed=1).stream("x").random()
    assert RandomStreams(seed=1).stream("x").random() != RandomStreams(seed=2).stream("x").random()
    assert RandomStreams(seed=1).stream("x").random() != RandomStreams(seed=1).stream("y").random()


def test_streams_are_cached_per_name():
    s = RandomStreams(seed=0)
    assert s.stream("a") is s.stream("a")


def test_dst_single_draws_are_cheap_and_unchanged(monkeypatch):
    """Engine speed (2026-12-22): one draw from a truncated normal went through scipy's generic machinery (177 us,
    against 0.9 us for a plain normal); a weighted choice and a histogram went through rng.choice (9 to 13 us); an
    empirical list was converted to an array on every draw. The draws that could stay bit for bit the same did."""
    import numpy as np
    import scipy.stats as sps
    from proxim.distributions import from_spec
    # truncated normal: within its bounds, the right mean and spread, one uniform per draw as before
    d = from_spec({"dist": "normal", "mean": 1.0, "std": 0.5, "min": 0.2, "max": 1.5})
    rng = np.random.default_rng(7)
    x = np.array([d.sample(rng) for _ in range(40000)])
    ref = sps.truncnorm((0.2 - 1.0) / 0.5, (1.5 - 1.0) / 0.5, loc=1.0, scale=0.5)
    assert x.min() >= 0.2 and x.max() <= 1.5
    assert x.mean() == pytest.approx(ref.mean(), rel=0.01) and x.std() == pytest.approx(ref.std(), rel=0.02)
    a, b = np.random.default_rng(3), np.random.default_rng(3)
    d.sample(a); b.uniform()
    assert a.random() == b.random()
    far = from_spec({"dist": "normal", "mean": 0.0, "std": 1.0, "min": 9.0})        # nine sigma out: still above its floor
    assert all(9.0 <= far.sample(rng) < 12 for _ in range(200))
    # weighted choice and histogram: the same values from the same seed as rng.choice gave
    c = from_spec({"dist": "choice", "values": [10, 20, 30], "weights": [0.5, 0.3, 0.2]})
    a, b = np.random.default_rng(5), np.random.default_rng(5)
    assert [c.sample(a) for _ in range(500)] == [float([10, 20, 30][int(b.choice(3, p=[0.5, 0.3, 0.2]))]) for _ in range(500)]
    h = from_spec({"dist": "empirical", "bins": [0, 1, 2, 4], "counts": [5, 3, 2]})
    a, b = np.random.default_rng(5), np.random.default_rng(5)
    los, his = np.array([0.0, 1, 2]), np.array([1.0, 2, 4])
    def old():
        i = b.choice(3, p=np.array([0.5, 0.3, 0.2]))
        return float(b.uniform(los[i], his[i]))
    assert [h.sample(a) for _ in range(500)] == [old() for _ in range(500)]
    # and none of them goes the slow way. Not timed: a bound in microseconds, and then one relative to a plain draw,
    # both failed now and then with the suite running 16 abreast on a busy machine. Instead the slow ways are shut:
    # a generator with no `choice`, scipy's truncnorm made to fail, and the empirical array built once.
    class Plain:
        def __init__(self, seed):
            self._r = np.random.default_rng(seed)
        def random(self): return self._r.random()
        def uniform(self, *a): return self._r.uniform(*a)
        def integers(self, *a, **k): return self._r.integers(*a, **k)
    plain = Plain(1)
    def no_scipy(*a, **k):
        raise AssertionError("scipy's truncnorm.rvs was used for a single draw")
    monkeypatch.setattr(sps.truncnorm, "rvs", no_scipy)
    e = from_spec({"dist": "empirical", "samples": list(np.linspace(0, 1, 2000))})
    for dist in (d, c, h, e):
        for _ in range(50):
            dist.sample(plain)
    arr = e.__dict__["_arrays"][0]
    e.sample(plain)
    assert e.__dict__["_arrays"][0] is arr
