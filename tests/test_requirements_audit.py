"""The audit of 2026-12-26 (REQUIREMENTS.md section 10): what it found untested (ANA-5 charts, VIS-7 PNG and the
wrapped layout, NFR-1, NFR-5), and NFR-2 held to the audit table: every requirement has a row naming a test that exists."""
import re
import tomllib
from pathlib import Path

import pytest

from proxim import analysis, diagram
from proxim.cli import main
from proxim.model import Model

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
PNG = b"\x89PNG\r\n\x1a\n"
FAMILIES = "ENG|CMP|RES|DST|LIB|IMP|EXP|ANA|VAL|MCP|API|NFR|SIL|VIS"


def test_ana5_charts_are_written_as_png(tmp_path, capsys):
    """ANA-5: the human report has charts as PNG (work in progress over time, utilization)."""
    pytest.importorskip("matplotlib")
    r = Model.load(str(EXAMPLES / "ci_pipeline.yaml")).run(duration=7200, seed=1)
    written = analysis.charts(r, str(tmp_path / "c"))
    assert sorted(Path(p).name for p in written) == ["utilization.png", "wip.png"]
    assert all(Path(p).read_bytes().startswith(PNG) for p in written)
    assert main(["run", str(EXAMPLES / "ci_pipeline.yaml"), "--duration", "1 h", "--charts", str(tmp_path / "d")]) == 0
    capsys.readouterr()
    assert (tmp_path / "d" / "wip.png").read_bytes().startswith(PNG)


def test_vis7_png_through_cairosvg(tmp_path, capsys):
    """VIS-7: `proxim diagram --out x.png` writes a PNG."""
    pytest.importorskip("cairosvg")
    out = tmp_path / "d.png"
    assert main(["diagram", str(EXAMPLES / "ci_pipeline.yaml"), "--out", str(out)]) == 0
    assert out.read_bytes().startswith(PNG)


def test_vis7_a_long_chain_wraps_onto_rows():
    """VIS-7: with max_columns a chain longer than that is drawn on several rows, so the picture is narrower and taller."""
    spec = {"name": "chain",
            "components": [{"name": "src", "type": "Source", "params": {"interarrival": 1}}]
            + [{"name": f"s{i}", "type": "Delay", "params": {"delay": 1}} for i in range(11)]
            + [{"name": "end", "type": "Sink"}],
            "connections": [{"from": a, "to": b} for a, b in
                            zip(["src"] + [f"s{i}" for i in range(11)], [f"s{i}" for i in range(11)] + ["end"])]}
    m = Model.from_dict(spec)

    def size(svg):
        w, h = re.search(r'<svg[^>]*\bwidth="([\d.]+)"[^>]*\bheight="([\d.]+)"', svg).groups()
        return float(w), float(h)

    (w0, h0), (w1, h1) = size(diagram.render_svg(m)), size(diagram.render_svg(m, max_columns=4))
    assert w1 < w0 / 2 and h1 > h0 * 1.5


def test_nfr1_python_and_a_light_core():
    """NFR-1: Python 3.12+, the core depends on five packages, the rest are extras."""
    p = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert p["requires-python"] == ">=3.12"
    assert sorted(re.match(r"[a-z]+", d).group() for d in p["dependencies"]) == ["numpy", "pydantic", "pyyaml", "scipy", "simpy"]
    assert {"mcp", "optimize", "charts", "png"} <= set(p["optional-dependencies"])


def test_nfr5_the_license_is_mit():
    """NFR-5."""
    assert "MIT License" in (ROOT / "LICENSE").read_text()[:200]
    assert tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["license"] == "MIT"


def _stated():
    text = (ROOT / "REQUIREMENTS.md").read_text(encoding="utf-8")
    return set(re.findall(rf"^- ((?:{FAMILIES})-\d+)\b", text, re.M))


def _audit_rows():
    text = (ROOT / "REQUIREMENTS.md").read_text(encoding="utf-8")
    table = text.split("### Audit by requirement", 1)[1].split("\n### ", 1)[0]
    rows = {}
    for line in table.splitlines():
        m = re.match(rf"\| ((?:{FAMILIES})-\d+) \| (\w+) \| ([^|]+) \| ([^|]*) \|", line)
        if m:
            rows[m.group(1)] = (m.group(2), m.group(3).strip(), m.group(4))
    return rows


def test_nfr2_every_requirement_has_an_audit_row_naming_a_test_that_exists():
    """NFR-2: each requirement id of sections 5 and 6 has one row in the audit table; a row that is not 'Not started'
    names at least one test as `tests/file.py::test_name`, and each test named is there."""
    rows, stated = _audit_rows(), _stated()
    assert len(stated) > 85
    assert set(rows) == stated, f"missing {sorted(stated - set(rows))}, unknown {sorted(set(rows) - stated)}"
    source = {}
    for rid, (_level, status, tests) in rows.items():
        named = re.findall(r"(tests/test_\w+\.py)::(test_\w+)", tests)
        if not status.startswith("Not started"):
            assert named, f"{rid} names no test"
        for path, name in named:
            if path not in source:
                source[path] = (ROOT / path).read_text(encoding="utf-8")
            assert re.search(rf"^def {name}\(", source[path], re.M), f"{rid}: {path}::{name} does not exist"
