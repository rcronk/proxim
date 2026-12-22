"""DST-5: every quantity carries units; mismatches are rejected."""
import pytest

from proxim.units import Quantity, UnitError, parse_quantity, to_base, format_quantity


def test_parse_time_units_to_seconds():
    assert parse_quantity("5 ms") == Quantity(0.005, "time")
    assert parse_quantity("2min").value == pytest.approx(120)
    assert parse_quantity("1.5 h").value == pytest.approx(5400)
    assert parse_quantity("250 us").value == pytest.approx(250e-6)
    assert parse_quantity("10 ns").value == pytest.approx(10e-9)


def test_parse_data_units_to_bytes():
    assert parse_quantity("1 KB").value == 1000
    assert parse_quantity("1 KiB").value == 1024
    assert parse_quantity("2 GB").dimension == "data"
    assert parse_quantity("8 bit").value == 1
    assert parse_quantity("1 Mb").value == 125_000


def test_parse_rate_units():
    q = parse_quantity("100 MB/s")
    assert q.dimension == "data_rate"
    assert q.value == 100e6
    assert parse_quantity("1 Gbit/s").value == 125e6
    assert parse_quantity("3 items/min").value == pytest.approx(0.05)
    assert parse_quantity("3 items/min").dimension == "rate"


def test_parse_dimensionless_and_count():
    assert parse_quantity("4").dimension == "dimensionless"
    assert parse_quantity(4).value == 4
    assert parse_quantity("4 items").dimension == "count"
    assert parse_quantity("50 %").value == pytest.approx(0.5)


def test_unknown_unit_rejected():
    with pytest.raises(UnitError):
        parse_quantity("5 furlongs")


def test_to_base_checks_dimension():
    assert to_base("5 ms", "time") == pytest.approx(0.005)
    assert to_base(0.005, "time") == 0.005  # bare numbers are taken as base units
    with pytest.raises(UnitError):
        to_base("5 ms", "data")


def test_format_quantity_human_readable():
    assert format_quantity(0.005, "time") == "5 ms"
    assert format_quantity(1.5e9, "data") == "1.5 GB"
    assert format_quantity(3, "count") == "3 items"
