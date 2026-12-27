"""The hardware-in-the-loop example: the simulated disks build and run, the recorded study says what the
requirements say it says, and the real-disk part reads and writes where direct I/O is possible."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

EX = Path(__file__).parent.parent / "examples"


def load(name):
    sys.path.insert(0, str(EX))
    try:
        spec = importlib.util.spec_from_file_location(name, EX / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(EX))


def test_sil8_the_two_simulated_disks_run_and_differ_as_the_study_says():
    ex = load("disk_in_the_loop")
    alone = [0.001] * 20
    guess = ex.figures(ex.store(1200, ex.first_guess(alone)).run(duration=5, seed=1))
    right = ex.figures(ex.store(1200, ex.put_right(alone, 1.1, 0.3)).run(duration=5, seed=1))
    assert guess["mean_ms"] == pytest.approx(1.0)
    assert 1.6 < right["mean_ms"] < 2.6             # 1.1 + 0.3 for each read in the disk: about two of them


def test_sil8_the_recorded_study_holds_what_is_claimed():
    d = json.loads((EX / "data" / "disk_in_the_loop.json").read_text())
    for rate in ("300", "1200"):                    # the rates the corrected disk was not fitted on
        r = d["rates"][rate]
        assert abs(r["put_right"]["mean_ms"] / r["real"]["mean_ms"] - 1) < 0.10
        assert r["first_guess"]["mean_ms"] / r["real"]["mean_ms"] < 0.70


def test_sil8_the_real_disk_part_reads_and_writes(tmp_path):
    rd = load("real_disk")
    where = Path(os.environ.get("PROXIM_TEST_DISK_DIR") or Path.home() / ".cache")
    if not where.is_dir():
        pytest.skip("no directory on a real disk to try")
    where = where / f"proxim-test-{os.getpid()}"
    where.mkdir()
    try:
        try:
            disk = rd.RealDisk(str(where), megabytes=4, max_write_mb=1, seed=1)
        except OSError as e:
            pytest.skip(f"direct I/O is not possible there: {e}")
        got = disk.io("read", 64 * 1024)
        assert got["duration"] > 0
        assert disk.io("write", 512 * 1024)["duration"] > 0
        assert disk.io("write", 1024 * 1024).get("fail") is True          # the write budget is kept
        os.close(disk.fd)
    finally:
        for f in where.iterdir():
            f.unlink()
        where.rmdir()


def test_sil8_a_file_already_there_is_read_and_never_written(tmp_path):
    disk_mod = load("real_disk")
    f = tmp_path / "there.bin"
    f.write_bytes(os.urandom(1024 * 1024))
    before = f.stat().st_mtime_ns
    try:
        disk = disk_mod.RealDisk(None, file=str(f), seed=1)
    except OSError:
        pytest.skip("no direct I/O on this filesystem")
    assert disk.io("read", 4096)["duration"] > 0
    assert disk.io("write", 4096)["fail"] is True
    assert f.stat().st_mtime_ns == before and list(tmp_path.iterdir()) == [f]


def test_sil8_a_disk_on_another_machine_is_one_ssh_command_for_each_slot_and_the_study_is_recorded():
    rm = load("remote_disk_in_the_loop")
    cmd = rm.remote("somewhere", "/data/a file.bin")
    assert cmd[0] == "ssh" and cmd[-2] == "somewhere"
    assert "PROXIM_DISK_FILE='/data/a file.bin' python3 -c " in cmd[-1] and "class RealDisk" in cmd[-1]
    rec = json.loads((EX / "data" / "remote_disk_in_the_loop.json").read_text())
    by_rate = {}
    for run in rec["runs"]:
        by_rate.setdefault(run["rate"], []).append(run["mean_ms"])
    # the busy disk served a read sooner the more of them were asked for: no single service time fits it
    assert min(by_rate[2]) > 1.8 * max(by_rate[20]) and max(by_rate[40]) < min(by_rate[20])
    assert all(1300 < run["p95_ms"] < 1600 for run in rec["runs"])
