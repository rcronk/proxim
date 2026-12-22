"""API-2: command-line interface."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from proxim.cli import main

FIX = Path(__file__).parent / "fixtures"
MODEL = """
name: cli
components:
  - {name: a, type: Source, params: {interarrival: 1.0, kind: x}}
  - {name: s, type: Server, params: {service_time: 0.5}}
  - {name: z, type: Sink}
connections:
  - {from: a, to: s}
  - {from: s, to: z}
"""


def test_validate_and_run(tmp_path, capsys):
    p = tmp_path / "m.yaml"
    p.write_text(MODEL)
    assert main(["validate", str(p)]) == 0
    assert "valid" in capsys.readouterr().out
    assert main(["run", str(p), "--duration", "100", "--seed", "1", "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["items"]["x"]["completed"] > 50
    assert main(["run", str(p), "--duration", "100"]) == 0
    assert "## Bottlenecks" in capsys.readouterr().out


def test_validate_reports_errors(tmp_path, capsys):
    p = tmp_path / "bad.yaml"
    p.write_text(MODEL.replace("  - {from: s, to: z}\n", ""))
    assert main(["validate", str(p)]) == 1
    assert "not connected" in capsys.readouterr().out


def test_experiment_and_import_and_specs(tmp_path, capsys):
    p = tmp_path / "m.yaml"
    p.write_text(MODEL)
    assert main(["experiment", str(p), "--duration", "200", "--replications", "2", "--sweep", "s.capacity=1,2",
                 "--metric", "items.x.latency.mean", "--format", "json", "--no-parallel"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out["scenarios"]) == {"s.capacity=1", "s.capacity=2"}
    assert out["base"] == "s.capacity=1"
    comp = out["comparisons"]["items.x.latency.mean"]
    assert list(comp) == ["s.capacity=2"] and "p_value" in comp["s.capacity=2"]
    assert main(["import", "csv", str(FIX / "timing.csv"), "--out", str(tmp_path / "run.json")]) == 0
    assert (tmp_path / "run.json").exists()
    capsys.readouterr()
    assert main(["propose", str(tmp_path / "run.json"), "--prefix", "shop", "--format", "json"]) == 0
    specs = json.loads(capsys.readouterr().out)
    assert any(s["name"] == "shop/pack" for s in specs["specs"])
    assert main(["specs", "list", "--prefix", "ci/"]) == 0
    assert "ci/step-build" in capsys.readouterr().out
    assert main(["specs", "show", "ci/step-build"]) == 0
    assert "lognormal" in capsys.readouterr().out
    assert main(["types"]) == 0
    assert "Server" in capsys.readouterr().out


def test_cli_entrypoint_runs():
    out = subprocess.run([sys.executable, "-m", "proxim.cli", "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "proxim" in out.stdout
