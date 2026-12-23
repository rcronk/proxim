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


def test_a_long_run_says_how_long_it_will_take(tmp_path, capsys, monkeypatch):
    """A run that is still going after a while says how far it is and how long is left (a `diagram` run of
    two simulated hours of an NVMe stack once ran for twelve hours without a word)."""
    import proxim.cli as cli
    p = tmp_path / "m.yaml"
    p.write_text(MODEL)
    monkeypatch.setattr(cli, "PROGRESS_AFTER", 0.001)
    for cmd in (["run", str(p)], ["diagram", str(p), "--out", str(tmp_path / "m.svg")]):
        assert main(cmd + ["--duration", "20000"]) == 0
        err = capsys.readouterr().err
        assert "still running" in err and "of 5.556 h simulated" in err
        assert "more at this rate" in err and "--max-wall" in err
    monkeypatch.setattr(cli, "PROGRESS_AFTER", 10.0)                 # a quick run stays quiet
    assert main(["run", str(p), "--duration", "100"]) == 0
    assert "still running" not in capsys.readouterr().err


def test_max_wall_gives_up_and_keeps_what_ran(tmp_path, capsys):
    p = tmp_path / "m.yaml"
    p.write_text(MODEL)
    out = tmp_path / "m.svg"
    assert main(["diagram", str(p), "--duration", "1000 d", "--max-wall", "0.2 s", "--out", str(out)]) == 0
    err = capsys.readouterr().err
    assert "stopped after 200 ms of real time" in err and "of 1000 d" in err
    assert out.read_text().startswith("<svg") or "<svg" in out.read_text()
    assert main(["run", str(p), "--duration", "1000 d", "--max-wall", "0.2 s", "--format", "json"]) == 0
    io = capsys.readouterr()
    assert json.loads(io.out)["stop_reason"] == "wall_time"
    assert "stopped after 200 ms of real time" in io.err
    assert main(["run", str(p), "--duration", "100", "--max-wall", "soon"]) == 2
    assert "--max-wall" in capsys.readouterr().err


def test_engine_progress_hook_is_called_when_due():
    from proxim.model import Model
    import yaml
    m = Model.from_dict(yaml.safe_load(MODEL))
    calls = []

    def progress(engine, elapsed):
        calls.append((engine.now, engine.event_count, elapsed))
        return float("inf")                                   # never again

    r = m.run(duration=5000, progress=(0.0, progress))
    assert len(calls) == 1 and calls[0][0] < 5000
    assert r.stop_reason == "duration"
    assert m.run(duration=5000, seed=0).event_count == r.event_count      # the hook changes nothing
