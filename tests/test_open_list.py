"""The leftovers recorded as open on 2026-12-23, closed on 2026-12-24 (REQUIREMENTS.md section 10)."""
from pathlib import Path

import pytest

from proxim.cli import main

ROOT = Path(__file__).resolve().parent.parent
BY_TEST = str(ROOT / "examples" / "test_suite_by_test.yaml")
CSV = str(ROOT / "examples" / "data" / "test_suite_tests.csv")

BATCH = """
name: batch
components:
  - {name: jobs, type: Source, params: {count: 12, work: 1 h, kind: job}}
  - {name: w, type: Server, params: {capacity: 2}}
  - {name: done, type: Sink}
connections:
  - {from: jobs, to: w}
  - {from: w, to: done}
"""


@pytest.fixture
def run_file(tmp_path, capsys):
    out = tmp_path / "tests_run.json"
    assert main(["import", "csv", CSV, "--column", "component=component,test", "--out", str(out)]) == 0
    return str(out), capsys.readouterr()


def test_import_of_a_run_with_a_component_per_row_stays_short(run_file):
    _, io = run_file
    assert len(io.out.splitlines()) < 100                      # was over 1200 lines for 351 tests
    assert "more" in io.out and "--format json prints them all" in io.err


def test_val_a_batchs_finishing_time_is_set_against_a_number_measured_by_hand(run_file, capsys):
    path, _ = run_file
    assert main(["compare", BY_TEST, path, "--map", "last_completion=18.8s"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("| last_completion"))
    assert "18.8 s" in row and "-1.2%" in row
    assert main(["compare", BY_TEST, path, "--map", "last_completion=soon"]) != 0
    assert "neither a number" in capsys.readouterr().err


def test_a_miss_names_a_few_measured_components_not_hundreds(run_file, capsys):
    path, _ = run_file
    assert main(["compare", BY_TEST, path]) != 0
    err = capsys.readouterr().err
    assert "more" in err and len(err) < 3000


def test_exp_an_experiment_says_what_a_single_run_would_have_said(tmp_path, capsys):
    model = tmp_path / "batch.yaml"
    model.write_text(BATCH)
    assert main(["experiment", str(model), "--duration", "2 d", "--sweep", "w.capacity=2,3",
                 "--metric", "components.w.utilization"]) == 0
    out = capsys.readouterr().out
    assert "one run was made per scenario and stands for all 5 replications" in out
    assert "Note (w.capacity=2): the model had nothing left to do after 6 h" in out
    assert "Note (w.capacity=3): the model had nothing left to do after 4 h" in out
