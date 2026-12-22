"""Composite components (CMP-2): a component made of an internal topology."""
from __future__ import annotations

from typing import Any

from ..errors import ModelError
from .base import Component, Param, QueueSpec, registry, spec_value


def _parse_endpoint(spec: str, what: str) -> tuple[str, str | None]:
    if not isinstance(spec, str) or not spec:
        raise ModelError(f"invalid {what} {spec!r}")
    if "." in spec:
        comp, port = spec.split(".", 1)
        return comp, port
    return spec, None


class Composite(Component):
    """A component whose behavior is an internal model with some ports exposed.

    inputs/outputs map exposed port names to "child.port". Children may refer to
    the composite's parameters with "$name" values.
    """
    type_name = "Composite"
    definition: dict | None = None  # set on registered composite types

    def __init__(self, name: str, components: list[Component] | None = None, connections: list | None = None,
                 inputs: dict[str, str] | None = None, outputs: dict[str, str] | None = None,
                 params: dict[str, Param] | None = None, values: dict | None = None, fidelity: str | None = None,
                 **kw):
        if kw and values is None and self.definition is None:
            values = kw
        elif kw:
            values = {**(values or {}), **kw}
        super().__init__(name, fidelity=fidelity, param_specs=dict(params or {}), **(values or {}))
        self.children: dict[str, Component] = {}
        for c in components or []:
            if c.name in self.children:
                raise ModelError(f"{name}: duplicate child component {c.name!r}")
            self.children[c.name] = c
        self.internal_connections: list[tuple[str, str, str, str, QueueSpec]] = []
        for conn in connections or []:
            self._add_connection(conn)
        self.exposed_inputs: dict[str, tuple[str, str]] = {}
        self.exposed_outputs: dict[str, tuple[str, str]] = {}
        for exp, target in (inputs or {}).items():
            comp, port = self._resolve_child_port(target, "input")
            self.exposed_inputs[exp] = (comp, port)
        for exp, target in (outputs or {}).items():
            comp, port = self._resolve_child_port(target, "output")
            self.exposed_outputs[exp] = (comp, port)
        self.input_names = list(self.exposed_inputs)
        self.output_names = list(self.exposed_outputs)
        self._check_refs()

    def _check_refs(self):
        for child in self.children.values():
            for pname, ref in child.param_refs().items():
                if ref not in self.param_specs:
                    raise ModelError(f"{self.name}.{child.name}.{pname}: references unknown parameter ${ref}")

    def _resolve_child_port(self, target: str, direction: str) -> tuple[str, str]:
        comp, port = _parse_endpoint(target, f"{direction} mapping")
        if comp not in self.children:
            raise ModelError(f"{self.name}: {direction} mapping refers to unknown child {comp!r}")
        child = self.children[comp]
        names = child.input_names if direction == "input" else child.output_names
        if port is None:
            default = "in" if direction == "input" else "out"
            if len(names) == 1:
                port = names[0]
            elif default in names:
                port = default
            else:
                raise ModelError(f"{self.name}: {direction} mapping {target!r} must name a port; options {names}")
        if port not in names:
            raise ModelError(f"{self.name}: child {comp!r} has no {direction} port {port!r}; options {names}")
        return comp, port

    def _add_connection(self, conn):
        queue = QueueSpec()
        if isinstance(conn, dict):
            src, dst = conn.get("from"), conn.get("to")
            queue = QueueSpec.from_dict(conn.get("queue"))
        else:
            src, dst = conn[0], conn[1]
            if len(conn) > 2 and conn[2] is not None:
                queue = conn[2] if isinstance(conn[2], QueueSpec) else QueueSpec.from_dict(conn[2])
        sc, sp = self._resolve_child_port(src, "output")
        dc, dp = self._resolve_child_port(dst, "input")
        self.internal_connections.append((sc, sp, dc, dp, queue))

    # -- cloning / serialization ------------------------------------------
    def clone(self) -> "Composite":
        if self.definition is not None:
            return type(self)(self.name, **dict(self.raw_values))
        conns = [(f"{sc}.{sp}", f"{dc}.{dp}", q) for sc, sp, dc, dp, q in self.internal_connections]
        return Composite(self.name, components=[c.clone() for c in self.children.values()], connections=conns,
                         inputs={k: f"{c}.{p}" for k, (c, p) in self.exposed_inputs.items()},
                         outputs={k: f"{c}.{p}" for k, (c, p) in self.exposed_outputs.items()},
                         params=dict(self.param_specs), values=dict(self.raw_values))

    def to_dict(self) -> dict[str, Any]:
        if self.definition is not None:
            d: dict[str, Any] = {"name": self.name, "type": self.type_name}
            params = {k: spec_value(v) for k, v in self.values.items() if v is not None}
            if params:
                d["params"] = params
            return d
        d = {"name": self.name, "type": "Composite"}
        if self.param_specs:
            d["param_specs"] = {k: p.describe() for k, p in self.param_specs.items()}
        params = {k: spec_value(v) for k, v in self.values.items() if v is not None}
        if params:
            d["params"] = params
        d["components"] = [c.to_dict() for c in self.children.values()]
        conns = []
        for sc, sp, dc, dp, q in self.internal_connections:
            c = {"from": f"{sc}.{sp}", "to": f"{dc}.{dp}"}
            if q.to_dict():
                c["queue"] = q.to_dict()
            conns.append(c)
        d["connections"] = conns
        d["inputs"] = {k: f"{c}.{p}" for k, (c, p) in self.exposed_inputs.items()}
        d["outputs"] = {k: f"{c}.{p}" for k, (c, p) in self.exposed_outputs.items()}
        return d

    def parameters(self, prefix: str) -> list[dict[str, Any]]:
        out = super().parameters(prefix)
        for c in self.children.values():
            out.extend(c.parameters(f"{prefix}.{c.name}"))
        return out

    # -- runtime ------------------------------------------------------------
    def resolve_refs(self) -> None:
        """Substitute $param references in children with this composite's values."""
        for child in self.children.values():
            for pname, ref in child.param_refs().items():
                child.set_param(pname, self.raw_values.get(ref, self.param_specs[ref].default))

    def start(self) -> None:
        pass

    def stats(self, now: float) -> dict[str, Any]:
        return {"type": self.type_name, "fidelity": self.declared_fidelity,
                "children": [f"{self.full_name}.{c}" for c in self.children]}


registry.register(Composite)


def _param_from_dict(name: str, d: Any) -> Param:
    if isinstance(d, dict):
        return Param(dimension=d.get("dimension"), default=d.get("default"), description=d.get("description", ""),
                     kind=d.get("kind", "quantity"), required=bool(d.get("required", False)), choices=d.get("choices"))
    return Param(None, default=d)


def make_composite_type(type_name: str, definition: dict) -> type:
    """Create a Composite subclass from a definition dict (used for library composite specs)."""
    from ..model import component_from_dict  # local import to avoid a cycle

    param_specs = {k: _param_from_dict(k, v) for k, v in (definition.get("params") or {}).items()}

    class _CompositeType(Composite):
        pass

    def __init__(self, name: str, fidelity: str | None = None, **values):
        children = [component_from_dict(c) for c in definition.get("components", [])]
        Composite.__init__(self, name, components=children, connections=definition.get("connections", []),
                           inputs=definition.get("inputs", {}), outputs=definition.get("outputs", {}),
                           params=dict(param_specs), values=values, fidelity=fidelity)

    _CompositeType.__init__ = __init__
    _CompositeType.type_name = type_name
    _CompositeType.fidelity = definition.get("fidelity", "statistical")
    _CompositeType.definition = definition
    _CompositeType.description = definition.get("description", "")
    _CompositeType.params = param_specs
    _CompositeType.inputs = list((definition.get("inputs") or {}).keys())
    _CompositeType.outputs = list((definition.get("outputs") or {}).keys())
    _CompositeType.__name__ = type_name
    return _CompositeType
