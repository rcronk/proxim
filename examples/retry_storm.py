"""What retries make of a ten-minute slow spell (examples/retry_storm.yaml), four ways.

    uv run python examples/retry_storm.py

Each row is one hour: the service is five times slower from minute 10 to minute 20. "Answered late in
the hour" is the share of the last 20 minutes' requests that got an answer in time, long after the
slow spell was over: 100% means the system came back, 0% means it never did.
"""
from pathlib import Path

from proxim.model import Model

HOUR, LATE = 3600, 20 * 60 * 20                 # 20 requests a second for the last 20 minutes


def run(retries: int, queue: int | None) -> dict:
    d = Model.load(Path(__file__).parent / "retry_storm.yaml").to_dict()
    if queue is not None:                       # a short queue in front of the service: what does not fit is refused
        for c in d["connections"]:
            if str(c["to"]).split(".")[0] == "payment":
                c["queue"] = {"capacity": queue, "on_full": "drop"}
    r = Model.from_dict(d).with_overrides({"levels.retries": retries}).run(duration=HOUR, seed=1)
    pay = r.components["payment"]
    asked = r.components["clients"]["out_count"]
    return {"answered": r.components["ok"]["in_count"], "asked": asked, "refused": pay.get("dropped", 0),
            "gave_up": r.components["failed"]["in_count"],
            "wasted_h": pay["timed_out_work"] / 3600, "late": r.levels["ok_late"]["final"] / LATE}


def main() -> None:
    print("| retries | queue in front of the service | answered in time | refused at the door | gave up after waiting | worker-hours on requests nobody waited for | answered late in the hour |")
    print("|---|---|---|---|---|---|---|")
    for retries, queue in ((3, None), (0, None), (3, 16), (0, 16)):
        f = run(retries, queue)
        print(f"| {retries} | {'no limit' if queue is None else queue} | {f['answered']:,} | {f['refused']:,} | {f['gave_up']:,} | "
              f"{f['wasted_h']:.1f} | {100 * f['late']:.0f}% |")


if __name__ == "__main__":
    main()
