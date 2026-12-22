"""LIB-1..LIB-5: spec schema, provenance, library, runtime specs, inheritance."""
import pytest

from proxim.specs import Spec, Provenance, SpecError, Library, default_library
from proxim.model import Model, ModelError
from proxim.components.basic import Source, Sink


def test_spec_validation_and_provenance():
    s = Spec(name="test/runner", type="Server", description="a runner",
             params={"capacity": 2, "service_time": {"dist": "lognormal", "mean": "8 min", "std": "3 min"}},
             provenance=Provenance(source="estimate", author="me", date="2026-12-21", notes="guess"))
    assert s.provenance.source == "estimate"
    with pytest.raises(SpecError):
        Spec(name="bad", type="Server", params={}, provenance=Provenance(source="rumor"))
    with pytest.raises(SpecError):
        Spec(name="bad", type="Nope", params={}, provenance=Provenance(source="estimate"))
    with pytest.raises(SpecError):
        Spec(name="bad", type="Server", params={"nonsense": 1}, provenance=Provenance(source="estimate"))
    with pytest.raises(SpecError):
        Spec(name="bad", type="Server", params={"service_time": "5 MB"}, provenance=Provenance(source="estimate"))


def test_spec_instantiates_component_with_overrides():
    s = Spec(name="test/runner", type="Server", params={"capacity": 2, "service_time": 3.0},
             provenance=Provenance(source="estimate"))
    c = s.instantiate("build", capacity=4)
    assert c.type_name == "Server" and c.param("capacity") == 4 and c.param("service_time") == 3.0
    assert c.spec_name == "test/runner"


def test_spec_yaml_roundtrip(tmp_path):
    s = Spec(name="test/x", type="Delay", params={"delay": "5 ms"}, tags=["net"],
             provenance=Provenance(source="datasheet", url="https://example.com/ds.pdf"))
    p = tmp_path / "x.yaml"
    s.save(p)
    s2 = Spec.load(p)
    assert s2 == s
    assert s2.to_dict()["provenance"]["url"] == "https://example.com/ds.pdf"


def test_library_loads_builtin_specs_for_first_vertical():
    lib = default_library()
    names = lib.names()
    assert any(n.startswith("ci/") for n in names)
    assert "ci/github-hosted-2core" in names
    assert "ci/step-checkout" in names
    spec = lib.get("ci/github-hosted-2core")
    assert spec.type == "Server"
    assert spec.provenance.source in ("estimate", "datasheet", "measurement")
    assert lib.list(type="Server")
    assert any(n.startswith("storage/") for n in names)
    assert any(n.startswith("network/") for n in names)
    for n in names:  # every built-in spec instantiates
        if lib.get(n).type != "Step":
            lib.instantiate(n, "x")


def test_library_user_dir_add_and_search(tmp_path):
    lib = Library(user_dir=tmp_path, include_builtin=False)
    assert lib.names() == []
    s = Spec(name="mine/thing", type="Delay", params={"delay": 1.0}, description="my special delay",
             provenance=Provenance(source="measurement", measurement_id="run-1"))
    lib.add(s)
    assert (tmp_path / "mine" / "thing.yaml").exists()
    lib2 = Library(user_dir=tmp_path, include_builtin=False)
    assert lib2.get("mine/thing") == s
    assert [x.name for x in lib2.search("special")] == ["mine/thing"]
    with pytest.raises(SpecError):
        lib2.get("nope/none")
    with pytest.raises(SpecError):
        lib2.add(s)
    lib2.add(s, overwrite=True)


def test_spec_inheritance(tmp_path):
    lib = Library(user_dir=tmp_path, include_builtin=False)
    lib.add(Spec(name="base/ssd", type="Server", params={"capacity": 32, "service_time": "100 us"},
                 provenance=Provenance(source="estimate")))
    lib.add(Spec(name="vendor/ssd-x", extends="base/ssd", type="Server", params={"service_time": "80 us"},
                 provenance=Provenance(source="datasheet", url="https://vendor.example/x")))
    s = lib.resolve("vendor/ssd-x")
    assert s.params["capacity"] == 32 and s.params["service_time"] == "80 us"
    c = lib.instantiate("vendor/ssd-x", "disk")
    assert c.param("capacity") == 32 and c.param("service_time") == pytest.approx(80e-6)


def test_model_components_from_specs_roundtrip():
    m = Model.from_dict({"name": "s", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 10, "kind": "x", "count": 2, "work": 60}},
        {"name": "r", "spec": "ci/github-hosted-2core", "params": {"capacity": 3}},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "r"}, {"from": "r", "to": "z"}]})
    d = m.to_dict()
    assert d["components"][1]["spec"] == "ci/github-hosted-2core"
    assert d["components"][1]["params"] == {"capacity": 3}
    assert d["components"][1]["type"] == "Server"
    r = Model.from_yaml(m.to_yaml()).run(duration=1000, seed=1)
    assert r.items["x"]["completed"] == 2
    with pytest.raises(ModelError):
        Model.from_dict({"name": "s", "components": [{"name": "r", "spec": "nope/none"}]})


def test_spec_fidelity_models():
    s = Spec(name="test/disk", type="Server", params={"capacity": 1},
             models={"statistical": {"service_time": "10 ms"}, "detailed": {"service_time": "12 ms"}},
             provenance=Provenance(source="estimate"))
    assert s.params_for("statistical")["service_time"] == "10 ms"
    assert s.params_for("detailed")["capacity"] == 1
    assert s.instantiate("d").param("service_time") == pytest.approx(0.010)


def test_pipeline_steps_from_specs():
    from proxim.components.pipeline import Pipeline
    p = Pipeline("p", steps=[{"name": "checkout", "spec": "ci/step-checkout"},
                             {"name": "build", "spec": "ci/step-build", "deps": ["checkout"]}])
    assert p.steps[0]["duration"] is not None
    m = Model("ci")
    m.add(Source("c", interarrival=1000.0, kind="job", count=2))
    m.add(p)
    from proxim.components.basic import Server
    m.add(Server("runners", capacity=4))
    m.add(Sink("z"))
    m.connect("c", "p.in"); m.connect("p.steps", "runners"); m.connect("runners", "p.done"); m.connect("p.out", "z")
    r = m.run(duration="2 h", seed=1)
    assert r.components["p"]["jobs_completed"] == 2
    assert Model.from_yaml(m.to_yaml()).to_dict() == m.to_dict()


def test_overrides_can_scale_a_spec_parameter():
    """Scaling a parameter that only the spec defines wraps the spec's value (ANA-3 knobs on spec components)."""
    m = Model.from_dict({"name": "s", "components": [
        {"name": "a", "type": "Source", "params": {"interarrival": 10, "kind": "x", "count": 3}},
        {"name": "d", "spec": "ci/dispatch-delay"},
        {"name": "z", "type": "Sink"}],
        "connections": [{"from": "a", "to": "d"}, {"from": "d", "to": "z"}]})
    m2 = m.with_overrides({"d.delay": {"scale": 0.5}})
    d = m2.to_dict()["components"][1]
    assert d["spec"] == "ci/dispatch-delay" and d["params"]["delay"]["dist"] == "scaled"
    assert d["params"]["delay"]["base"]["dist"] == "lognormal"
    base = m.run(duration=1000, seed=1).items["x"]["latency"]["mean"]
    assert m2.run(duration=1000, seed=1).items["x"]["latency"]["mean"] == pytest.approx(base / 2, rel=0.01)
    from proxim.analysis import knobs_for
    assert any(k["path"] == "d.delay" and k["kind"] == "scale" for k in knobs_for(m))
