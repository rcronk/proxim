"""CMP-2, CMP-3, CMP-8, CMP-9, LIB-5 (composites, fidelity, YAML round trip, validation, overrides)."""
import textwrap

import pytest
import yaml

from proxim.model import Model, QueueSpec, ModelError
from proxim.components import Component, Param, registry
from proxim.components.basic import Source, Sink, Server
from proxim.components.composite import Composite


YAML = textwrap.dedent("""
name: ci
resources:
  runners: {kind: counted, capacity: 4}
components:
  - name: commits
    type: Source
    params:
      interarrival: {dist: exponential, mean: 5 min}
      kind: job
  - name: build
    type: Server
    params:
      capacity: 2
      service_time: {dist: lognormal, mean: 8 min, std: 3 min}
      resource: runners
  - name: done
    type: Sink
connections:
  - from: commits.out
    to: build.in
    queue: {capacity: 50, discipline: priority, on_full: block}
  - from: build
    to: done
""")


def test_yaml_roundtrip_is_lossless():
    m = Model.from_yaml(YAML)
    text = m.to_yaml()
    m2 = Model.from_yaml(text)
    assert m2.to_dict() == m.to_dict()
    d = m.to_dict()
    assert d["components"][1]["params"]["service_time"]["dist"] == "lognormal"
    assert d["components"][1]["params"]["service_time"]["mean"] == 480
    assert d["connections"][0]["queue"]["capacity"] == 50
    assert d["resources"]["runners"]["capacity"] == 4
    r = m.run(duration="2 h", seed=1)
    assert r.items["job"]["completed"] > 5


def test_validate_reports_problems():
    m = Model("bad")
    m.add(Source("a", interarrival=1.0))
    m.add(Server("s", service_time=1.0))
    m.add(Server("orphan", service_time=1.0))
    m.add(Sink("z"))
    m.connect("a", "s")
    problems = m.validate()
    assert any(p.severity == "error" and p.component == "s" and "out" in p.message for p in problems)
    assert any(p.component == "orphan" for p in problems)
    assert all(p.severity in ("error", "warning") for p in problems)
    with pytest.raises(ModelError):
        m.run(duration=10, seed=1)
    m.connect("s", "z")
    m.remove("orphan")
    assert m.validate() == []


def test_connect_errors():
    m = Model("c")
    m.add(Source("a", interarrival=1.0))
    m.add(Sink("z"))
    with pytest.raises(ModelError):
        m.connect("a.nope", "z")
    with pytest.raises(ModelError):
        m.connect("a", "missing")
    m.connect("a", "z")
    with pytest.raises(ModelError):
        m.connect("a", "z")  # output already connected
    with pytest.raises(ModelError):
        m.add(Sink("z"))  # duplicate name
    with pytest.raises(ModelError):
        m.connect("z", "a")  # sink has no outputs


def test_unknown_component_type_and_fidelity():
    with pytest.raises(ModelError):
        Model.from_dict({"name": "x", "components": [{"name": "a", "type": "Nope"}]})
    with pytest.raises(ModelError):
        Model.from_dict({"name": "x", "components": [{"name": "a", "type": "Server", "fidelity": "quantum"}]})


def test_fidelity_registry_selects_model_variant():
    @registry.register
    class Server2(Component):
        type_name = "Server"
        fidelity = "detailed"
        inputs = ["in"]
        outputs = ["out"]
        params = {"service_time": Param("time", default=1.0), "overhead": Param("time", default=0.5)}

        def process(self):
            while True:
                item = yield self.receive("in")
                yield self.timeout(self.sample("service_time", item) + self.sample("overhead", item))
                yield self.send("out", item)

    assert registry.get("Server") is Server
    assert registry.get("Server", "detailed") is Server2
    assert set(registry.fidelities("Server")) >= {"statistical", "detailed"}
    m = Model.from_dict({"name": "f", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 10, "kind": "x", "count": 1}},
        {"name": "s", "type": "Server", "fidelity": "detailed", "params": {"service_time": 1.0}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "s"}, {"from": "s", "to": "z"}]})
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(1.5)
    assert m.to_dict()["components"][1]["fidelity"] == "detailed"
    registry.unregister("Server", "detailed")


def test_composite_component_with_exposed_ports():
    stage = Composite("stage",
                      components=[Server("q", service_time=1.0), Server("w", service_time=2.0, capacity=2)],
                      connections=[("q", "w")],
                      inputs={"in": "q.in"}, outputs={"out": "w.out"})
    m = Model("comp")
    m.add(Source("a", interarrival=10.0, kind="x", count=3))
    m.add(stage)
    m.add(Sink("z"))
    m.connect("a", "stage")
    m.connect("stage", "z")
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(3.0)
    assert r.components["stage.w"]["utilization"] > 0
    assert r.components["stage"]["type"] == "Composite"
    assert set(r.components["stage"]["children"]) == {"stage.q", "stage.w"}
    # survives YAML
    m2 = Model.from_yaml(m.to_yaml())
    assert m2.run(duration=100, seed=1).items["x"]["latency"]["mean"] == pytest.approx(3.0)


def test_nested_composites_and_parameter_references():
    inner = Composite("inner", components=[Server("s", service_time="$t")], inputs={"in": "s.in"},
                      outputs={"out": "s.out"}, params={"t": Param("time", default=1.0)}, values={"t": 4.0})
    outer = Composite("outer", components=[inner], inputs={"in": "inner.in"}, outputs={"out": "inner.out"})
    m = Model("nest")
    m.add(Source("a", interarrival=10.0, kind="x", count=1))
    m.add(outer)
    m.add(Sink("z"))
    m.connect("a", "outer"); m.connect("outer", "z")
    r = m.run(duration=50, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(4.0)
    assert "outer.inner.s" in r.components


def test_composite_types_registered_from_definition():
    registry.register_composite_type("TwoStage", {
        "params": {"t1": {"dimension": "time", "default": 1.0}, "t2": {"dimension": "time", "default": 1.0}},
        "components": [
            {"name": "s1", "type": "Server", "params": {"service_time": "$t1"}},
            {"name": "s2", "type": "Server", "params": {"service_time": "$t2"}}],
        "connections": [{"from": "s1", "to": "s2"}],
        "inputs": {"in": "s1.in"}, "outputs": {"out": "s2.out"}})
    m = Model.from_dict({"name": "ts", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 10, "kind": "x", "count": 1}},
        {"name": "st", "type": "TwoStage", "params": {"t1": "2 s", "t2": 3}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "st"}, {"from": "st", "to": "z"}]})
    r = m.run(duration=50, seed=1)
    assert r.items["x"]["latency"]["mean"] == pytest.approx(5.0)
    assert m.to_dict()["components"][1]["type"] == "TwoStage"
    registry.unregister("TwoStage")


def test_overrides_produce_new_model():
    m = Model.from_yaml(YAML)
    m2 = m.with_overrides({"build.capacity": 6, "build.service_time": {"scale": 0.5}, "resources.runners.capacity": 8})
    d = m2.to_dict()
    assert d["components"][1]["params"]["capacity"] == 6
    assert d["components"][1]["params"]["service_time"]["dist"] == "scaled"
    assert d["components"][1]["params"]["service_time"]["factor"] == 0.5
    assert d["resources"]["runners"]["capacity"] == 8
    assert m.to_dict()["components"][1]["params"]["capacity"] == 2  # original untouched
    with pytest.raises(ModelError):
        m.with_overrides({"nope.capacity": 1})


def test_parameter_listing_for_agents():
    m = Model.from_yaml(YAML)
    params = m.parameters()
    names = {p["path"] for p in params}
    assert {"build.capacity", "build.service_time", "commits.interarrival", "resources.runners.capacity"} <= names
    cap = next(p for p in params if p["path"] == "build.capacity")
    assert cap["dimension"] == "count" and cap["value"] == 2
    assert registry.describe("Server")["params"]["capacity"]["dimension"] == "count"
    assert "Server" in [t["type"] for t in registry.list_types()]


def test_overrides_can_scale_an_expression_parameter():
    m = Model("expr-scale")
    m.add(Source("a", interarrival=1.0, kind="x", count=100))
    m.add(Server("s", service_time={"expr": "0.5 if random() < 0.5 else 0.5"}))
    m.add(Sink("z"))
    m.connect("a", "s"); m.connect("s", "z")
    m2 = m.with_overrides({"s.service_time": {"scale": 2.0}})
    r = m2.run(duration=200, seed=1)
    assert r.components["s"]["service"]["mean"] == pytest.approx(1.0)
    assert "expr" in m2.to_dict()["components"][1]["params"]["service_time"]


def test_model_yaml_can_name_library_dirs_relative_to_the_file(tmp_path):
    from proxim.specs import default_library
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "local-server.yaml").write_text(textwrap.dedent("""
        name: local/server
        type: Server
        params: {service_time: 2.0}
        provenance: {source: estimate}
    """))
    (tmp_path / "m.yaml").write_text(textwrap.dedent("""
        name: with-lib
        library: [./lib]
        components:
          - {name: a, type: Source, params: {interarrival: 1.0, kind: x, count: 5}}
          - {name: s, spec: local/server}
          - {name: z, type: Sink}
        connections: [{from: a, to: s}, {from: s, to: z}]
    """))
    m = Model.load(str(tmp_path / "m.yaml"))
    r = m.run(duration=100, seed=1)
    assert r.items["x"]["completed"] == 5
    assert "local/server" in default_library().names()
    assert m.to_dict()["library"] == ["./lib"]
