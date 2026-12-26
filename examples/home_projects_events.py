"""Write the home-projects event arrivals as whole measured days, to be replayed a day at a time in random order.

    python examples/home_projects_events.py examples/data/home_projects_timings.csv examples/library/home-projects/events-days.yaml

Gaps drawn one by one lose what a day looks like (a session of several syncs, then hours of quiet), and with it how
many events one apply run takes. Each row of the csv's `events` component ends at an event's commit time; the times
are kept as seconds from local midnight (UTC-5) of the first day, cut down to whole days.
"""
import csv
import sys

src, out = sys.argv[1], sys.argv[2]
times = sorted(float(r["end"]) for r in csv.DictReader(open(src)) if r["component"] == "events")
first = (times[0] - 5 * 3600) // 86400 * 86400 + 5 * 3600 + 86400      # the first whole day (the csv starts mid-day)
last = (times[-1] - 5 * 3600) // 86400 * 86400 + 5 * 3600              # the last day is cut short too
kept = [int(t - first) for t in times if first <= t < last]
days = int((last - first) // 86400)
with open(out, "w") as f:
    f.write("name: home-projects/events-days\ntype: Source\n"
            "description: Events committed from the phone, as whole measured days replayed in random order\n"
            "tags: [home-projects, measured]\nparams:\n  replay_blocks: 1 d\n  replay:\n")
    for i in range(0, len(kept), 12):
        f.write("    " + "".join(f"- {{at: {t}}}\n    " for t in kept[i:i + 12]).rstrip() + "\n")
    f.write(f"provenance:\n  source: measurement\n  date: '2026-12-26'\n"
            f"  notes: '{len(kept)} event commit times over {days} whole days (2026-11-21 on), seconds from local midnight "
            f"of the first day; written by examples/home_projects_events.py. Replaced the gaps drawn one by one with bursts "
            f"and an hourly profile: that made 9.6 apply runs a day where the records have 7.5.'\n")
print(len(kept), "events over", days, "days:", round(len(kept) / days, 1), "a day")
