"""DST-2: safe expression language for conditional parameters."""
import math

import numpy as np
import pytest

from proxim.expr import Expression, ExpressionError


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_arithmetic_with_item_attributes():
    e = Expression("item.size / params.bandwidth + params.latency")
    ctx = {"item": Obj(size=1e6), "params": Obj(bandwidth=1e8, latency=0.001)}
    assert e.evaluate(ctx) == pytest.approx(0.011)


def test_subscript_and_builtins():
    e = Expression("max(item.attrs['n'], 2) * sqrt(16) + floor(2.7)")
    assert e.evaluate({"item": Obj(attrs={"n": 5})}) == 22


def test_conditional_expression():
    e = Expression("0.5 if state.queue_depth > 4 else 0.1")
    assert e.evaluate({"state": Obj(queue_depth=10)}) == 0.5
    assert e.evaluate({"state": Obj(queue_depth=1)}) == 0.1


def test_sampling_functions_use_provided_rng():
    e = Expression("normal(10, 0) + exponential(0) + uniform(1, 1)")
    rng = np.random.default_rng(0)
    assert e.evaluate({}, rng=rng) == pytest.approx(11)


def test_sampling_is_deterministic_for_same_seed():
    e = Expression("lognormal(1, 0.5) + normal(1, 2)")
    a = e.evaluate({}, rng=np.random.default_rng(42))
    b = e.evaluate({}, rng=np.random.default_rng(42))
    assert a == b


def test_disallowed_constructs_rejected():
    for bad in ["__import__('os')", "open('x')", "item.__class__", "lambda: 1", "[x for x in y]", "a = 1"]:
        with pytest.raises(ExpressionError):
            Expression(bad)


def test_unknown_name_is_error_at_eval():
    with pytest.raises(ExpressionError):
        Expression("nope + 1").evaluate({})


def test_free_names_reported():
    assert Expression("item.size * params.k + max(1, 2)").names == {"item", "params"}


def test_math_constants():
    assert Expression("pi").evaluate({}) == math.pi
