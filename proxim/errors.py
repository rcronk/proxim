"""Exception types."""


class ProximError(Exception):
    """Base class for proxim errors."""


class ModelError(ProximError, ValueError):
    """Invalid model, component, parameter or connection."""


class MetricError(ProximError, ValueError):
    """A metric path that the results do not have."""


def unknown_metric(metric: str, known) -> str:
    """What to say of a metric path that is not in the results: the nearest paths that are."""
    import difflib
    known = sorted(known)
    near = difflib.get_close_matches(metric, known, n=4, cutoff=0.5)
    if not near:                                        # nothing close: the same component or kind, else a few
        head = ".".join(metric.split(".")[:2])
        near = [k for k in known if k.startswith(head)][:4] or known[:4]
    return (f"metric {metric!r} is not in the results; nearest: {', '.join(near)} "
            f"(`proxim metrics MODEL --duration ...` lists every path)")

