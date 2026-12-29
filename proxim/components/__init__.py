"""Component model: base classes, registry and the standard component library."""
from .base import (Component, Item, Param, ParamRef, QueueSpec, PortQueue, InputPort, OutputPort,
                   Registry, registry, resolve_value, resolve_attr, spec_value)

__all__ = ["Component", "Item", "Param", "ParamRef", "QueueSpec", "PortQueue", "InputPort", "OutputPort",
           "Registry", "registry", "resolve_value", "resolve_attr", "spec_value"]


def load_standard_components() -> None:
    """Import the built-in component modules so they register themselves."""
    from . import basic, routing, composite, pipeline, resources, turns, retries  # noqa: F401


load_standard_components()
