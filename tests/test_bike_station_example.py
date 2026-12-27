"""A bike-share station with a truck's rule (examples/bike_station.yaml), from public trip counts."""
import json
import sys
from pathlib import Path

import pytest
import yaml

EX = Path(__file__).parent.parent / "examples"
sys.path.insert(0, str(EX))
import bike_station  # noqa: E402


def test_the_model_holds_the_counts_in_the_data_file():
    data = json.loads((EX / "data" / "bike_station.json").read_text())
    raw = yaml.safe_load((EX / "bike_station.yaml").read_text())
    comps = {c["name"]: c.get("params", {}) for c in raw["components"]}
    assert comps["riders"]["profile"] == data["by_hour_of_week"]["out"] and sum(comps["riders"]["profile"]) == data["departures"]
    assert comps["returns"]["profile"] == data["by_hour_of_week"]["in"] and sum(comps["returns"]["profile"]) == data["arrivals"]
    assert raw["levels"]["bikes"]["max"] == data["docks"]
    assert comps["riders"]["interarrival"]["mean"] == f"{4 * 7 * 86400 / data['departures']:.1f} s"


def test_the_truck_brings_about_what_the_station_loses():
    # the station loses (4,157 - 3,708) / 4 = 112 bikes a week; with hindsight a truck need bring 106
    a = bike_station.drawn(2, 20, weeks=8, seeds=(1,))
    assert 100 < a["brought"] < 135
    assert a["visits"] == pytest.approx(a["brought"] / 18, rel=0.15)        # each visit fills from 2 or fewer to 20
    # a truck called sooner turns fewer riders away and comes more often
    b = bike_station.drawn(8, 20, weeks=8, seeds=(1,))
    assert b["no_bike"] < a["no_bike"] and b["visits"] > a["visits"]
