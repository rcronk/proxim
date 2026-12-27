"""The truck's rule at one bike-share station (examples/bike_station.yaml).

Tries when the truck is called (`at`) and what it fills the rack to (`up_to`), on arrivals drawn
from the station's counts by hour of the week. With `--trace FILE` the same rules are also run on
the station's own departures and arrivals, second by second, to see how far the drawn arrivals
can be trusted. The trace is made from public trip data and is not kept in this repository.

    uv run python examples/bike_station.py
    uv run python examples/bike_station.py --trace ~/ci-history/bikeshare/derived/stations.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from proxim.model import Model

HERE = Path(__file__).parent
WEEK = 7 * 86400
RULES = [(at, up_to) for at in (2, 5, 8, 12) for up_to in (14, 20, 26, 32, 38) if up_to > at]


def figures(r, weeks: float) -> dict:
    lv, c = r.levels["bikes"], r.components
    return {"visits": lv["orders"] / weeks, "brought": lv["ordered"] / weeks, "no_bike": c["no_bike"]["in_count"] / weeks,
            "no_dock": lv["lost"] / weeks, "cost": r.cost["spend"] / weeks, "mean": lv["mean"]}


def drawn(at: float, up_to: float, weeks: int = 8, seeds=(1, 2, 3)) -> dict:
    m = Model.load(HERE / "bike_station.yaml").with_overrides({"levels.bikes.reorder.at": at, "levels.bikes.reorder.up_to": up_to,
                                                               "levels.bikes.start": up_to})
    runs = [figures(m.run(duration=weeks * WEEK, seed=s), weeks) for s in seeds]
    return {k: sum(x[k] for x in runs) / len(runs) for k in runs[0]}


def traced(trace: dict, at: float, up_to: float, weeks: int = 4) -> dict:
    """The same station with the departures and arrivals as they were."""
    d = Model.load(HERE / "bike_station.yaml").to_dict()
    for c in d["components"]:
        if c["name"] in ("riders", "returns"):
            times = trace["times"]["out" if c["name"] == "riders" else "in"]
            c["params"] = {"kind": c["params"]["kind"], "replay": [{"at": t} for t in times]}
    m = Model.from_dict(d).with_overrides({"levels.bikes.reorder.at": at, "levels.bikes.reorder.up_to": up_to,
                                           "levels.bikes.start": up_to})
    return figures(m.run(duration=weeks * WEEK, seed=1), weeks)


def main(argv: list[str]) -> int:
    data = json.loads((HERE / "data" / "bike_station.json").read_text())
    least = data["least_bikes_a_truck_must_have_brought"]
    print(f"{data['docks']} docks; {data['departures']} departures and {data['arrivals']} arrivals in four weeks; "
          f"with hindsight a truck need bring {least['added'] / 4:.0f} bikes a week and take none away")
    trace = None
    if "--trace" in argv:
        trace = json.loads(Path(argv[argv.index("--trace") + 1]).expanduser().read_text())["31124"]
    head = "   at  up_to  visits  brought  no bike  no dock   cost"
    print("\nA week, arrivals drawn from the counts by hour (8 weeks, 3 runs):" + ("          the trace (4 weeks):" if trace else ""))
    print(head + ("   |" + head[13:] if trace else ""))
    rows = []
    for at, up_to in RULES:
        a = drawn(at, up_to)
        line = f"  {at:3d}  {up_to:5d}  {a['visits']:6.1f}  {a['brought']:7.0f}  {a['no_bike']:7.1f}  {a['no_dock']:7.1f}  {a['cost']:5.0f}"
        b = traced(trace, at, up_to) if trace else None
        if b:
            line += f"   |  {b['visits']:6.1f}  {b['brought']:7.0f}  {b['no_bike']:7.1f}  {b['no_dock']:7.1f}  {b['cost']:5.0f}"
        rows.append((a, b, at, up_to))
        print(line)
    best = min(rows, key=lambda x: x[0]["cost"])
    print(f"\nCheapest on drawn arrivals: call the truck at {best[2]}, fill to {best[3]} ({best[0]['cost']:.0f} a week)")
    if trace:
        tb = min(rows, key=lambda x: x[1]["cost"])
        print(f"Cheapest on the trace:      call the truck at {tb[2]}, fill to {tb[3]} ({tb[1]['cost']:.0f} a week); "
              f"the drawn-arrivals choice costs {best[1]['cost']:.0f} there")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
