"""Exception types."""


class ProximError(Exception):
    """Base class for proxim errors."""


class ModelError(ProximError, ValueError):
    """Invalid model, component, parameter or connection."""
