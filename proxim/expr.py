"""Safe expression language for conditional parameters (DST-2).

A restricted subset of Python expressions evaluated over a context of names
(typically `item`, `state`, `params`). Attribute and subscript access are
allowed on context objects; dunder names, calls to anything but the
whitelisted functions, assignments, comprehensions and lambdas are rejected
at parse time.
"""
from __future__ import annotations

import ast
import math
from typing import Any

import numpy as np


class ExpressionError(ValueError):
    """Invalid or failing expression."""


_ALLOWED_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Compare, ast.BoolOp, ast.IfExp,
    ast.Call, ast.Name, ast.Attribute, ast.Subscript, ast.Constant, ast.Load,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
    ast.Tuple, ast.List,
)

_PURE_FUNCS: dict[str, Any] = {
    "min": min, "max": max, "abs": abs, "round": round, "int": int, "float": float,
    "log": math.log, "log2": math.log2, "log10": math.log10, "exp": math.exp,
    "sqrt": math.sqrt, "pow": math.pow, "floor": math.floor, "ceil": math.ceil,
    "clamp": lambda x, lo, hi: max(lo, min(hi, x)),
    "len": len, "sum": sum,
    # over the members of a batch: total(item, 'lines') adds up their `lines` (the item's own when it is no batch)
    "total": lambda item, name: (sum(c.attrs.get(name, 0) for c in item.children) if item.children
                                 else item.attrs.get(name, 0)),
}
_CONSTANTS = {"pi": math.pi, "e": math.e, "inf": math.inf, "True": True, "False": False, "None": None}


def _sampling_funcs(rng: np.random.Generator) -> dict[str, Any]:
    return {
        "normal": lambda mean, std, lo=None, hi=None: _trunc(float(rng.normal(mean, std)), lo, hi),
        "lognormal": lambda mean, std: _lognormal(rng, mean, std),
        "exponential": lambda mean: float(rng.exponential(mean)),
        "uniform": lambda a, b: float(rng.uniform(a, b)),
        "triangular": lambda a, m, b: float(rng.triangular(a, m, b)),
        "gamma": lambda shape, scale: float(rng.gamma(shape, scale)),
        "random": lambda: float(rng.random()),
        "choice": lambda values, weights=None: values[int(rng.choice(len(values), p=weights))],
    }


def _trunc(x: float, lo, hi) -> float:
    if lo is not None and x < lo:
        return float(lo)
    if hi is not None and x > hi:
        return float(hi)
    return x


def _lognormal(rng: np.random.Generator, mean: float, std: float) -> float:
    if mean <= 0:
        raise ExpressionError("lognormal mean must be positive")
    sigma2 = math.log(1 + (std / mean) ** 2)
    mu = math.log(mean) - sigma2 / 2
    return float(rng.lognormal(mu, math.sqrt(sigma2)))


_SAMPLING_NAMES = set(_sampling_funcs(np.random.default_rng(0)).keys())


class Expression:
    """A compiled, sandboxed expression."""

    def __init__(self, source: str):
        if not isinstance(source, str) or not source.strip():
            raise ExpressionError("expression must be a non-empty string")
        self.source = source
        try:
            tree = ast.parse(source, mode="eval")
        except SyntaxError as e:
            raise ExpressionError(f"syntax error in expression {source!r}: {e.msg}") from None
        self.names: set[str] = set()
        self.uses_sampling = False
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED_NODES):
                raise ExpressionError(
                    f"disallowed construct {type(node).__name__} in {source!r}"
                    + ("; to add up an attribute over the members of a batch write total(item, 'name')"
                       if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.comprehension)) else ""))
            if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                raise ExpressionError(f"private attribute access not allowed in {source!r}")
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name) or (
                        node.func.id not in _PURE_FUNCS and node.func.id not in _SAMPLING_NAMES):
                    raise ExpressionError(f"only whitelisted functions may be called in {source!r}")
                if node.func.id in _SAMPLING_NAMES:
                    self.uses_sampling = True
            if isinstance(node, ast.Name):
                if node.id.startswith("_"):
                    raise ExpressionError(f"private name not allowed in {source!r}")
                if node.id not in _PURE_FUNCS and node.id not in _SAMPLING_NAMES and node.id not in _CONSTANTS:
                    self.names.add(node.id)
        self._code = compile(tree, f"<proxim expr: {source}>", "eval")

    def evaluate(self, context: dict[str, Any], rng: np.random.Generator | None = None) -> Any:
        env: dict[str, Any] = {"__builtins__": {}}
        env.update(_CONSTANTS)
        env.update(_PURE_FUNCS)
        if self.uses_sampling:
            if rng is None:
                raise ExpressionError(f"expression {self.source!r} samples but no rng was given")
            env.update(_sampling_funcs(rng))
        missing = self.names - set(context)
        if missing:
            raise ExpressionError(f"unknown name(s) {sorted(missing)} in expression {self.source!r}")
        env.update(context)
        try:
            return eval(self._code, env)  # noqa: S307 - AST has been whitelisted above
        except ExpressionError:
            raise
        except KeyError as e:
            item = context.get("item")
            attrs = getattr(item, "attrs", None)
            if isinstance(attrs, dict) and e.args and e.args[0] not in attrs:
                import difflib
                near = difflib.get_close_matches(str(e.args[0]), [str(k) for k in attrs], n=1)
                raise ExpressionError(f"error evaluating {self.source!r}: the item has no attribute {e.args[0]!r}"
                                      + (f"; did you mean {near[0]!r}?" if near else "")
                                      + f" (it has: {', '.join(sorted(map(str, attrs))) or 'none'})") from e
            raise ExpressionError(f"error evaluating {self.source!r}: no key {e}") from e
        except AttributeError as e:
            if "'Item' object" in str(e):
                raise ExpressionError(f"error evaluating {self.source!r}: {e}; an item has id, kind, created, priority, "
                                      f"size, work, attrs, children and count (the members of a batch, 1 otherwise)") from e
            raise ExpressionError(f"error evaluating {self.source!r}: {e}") from e
        except Exception as e:  # noqa: BLE001
            raise ExpressionError(f"error evaluating {self.source!r}: {e}") from e

    def __repr__(self) -> str:
        return f"Expression({self.source!r})"

    def __eq__(self, other):
        return isinstance(other, Expression) and other.source == self.source

    def __hash__(self):
        return hash(self.source)
