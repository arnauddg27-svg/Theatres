#!/usr/bin/env python3
"""Does every chain lane read every film the other lanes read?

On 2026-12-21 Cinemark listed "Jumanji: Open World" at /movies/jumanji-3; its
slug matcher read none of the film and every run was green. Harkins and Alamo
read it in 31 and 36 theatres that morning, so the loss was visible in the
data from the first pass, and nothing compared the lanes. Same shape as
Ramayana (2026-11-06) and Godzilla Minus Zero (2026-11-12).
capture_completeness.py counts rows per lane and per day; it cannot see one
film missing from one lane, because the lane's other films fill the count.

For each weekend with rows in the last WINDOW_HOURS, per lane and film:
theatres read. A workflow warning is raised when a lane has ZERO rows of a
film and all of these hold:
  - MIN_OTHER_LANES other lanes each read it widely: MIN_THEATRES theatres
    and WIDE_SHARE of that lane's widest film of the weekend (a limited
    release is skipped; chains book those unevenly);
  - the lane is reading the weekend (MIN_LANE_THEATRES theatres on a film);
  - the lane has made a pass SINCE the others first read the film. Lanes pick
    up a new weekend hours apart, and a title joins the tracked list mid-day,
    so a zero only counts once the lane had its chance.
Replayed on 78 days of archives (10-05..12-21) that leaves the known losses
(Harkins on Godzilla Minus Zero for 8 days, Cinemark on it 11-12, this one)
and a handful of films a chain did not book.

    ::warning::title coverage — cinemark read 0 rows of 'Jumanji: Open World'
    (weekend 2026-12-25) in the last 36 h; harkins 31 theatres, alamo 36

A chain that does not book a film trips it too (Alamo and a faith title); the
line says what was read and where, and is checked once. Reads CSVs only;
touches no site. Informational: always exits 0.

Run:  python3 scripts/title_coverage.py [--now 2026-12-21T12:00:00Z]
"""
import argparse
import csv
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
LANES = {
    "cinemark": "cinemark-pre-reservation-snapshots.csv",
    "harkins": "harkins-pre-reservation-snapshots.csv",
    "alamo": "alamo-pre-reservation-snapshots.csv",
    "webedia": "webedia-pre-reservation-snapshots.csv",
    "fandango": "fandango-pre-reservation-snapshots.csv",
}
WINDOW_HOURS = 36          # every pre lane runs at least daily
MIN_THEATRES = 10          # a lane "reads" a film from this many theatres
MIN_OTHER_LANES = 2        # lanes that must read the film before a zero is a gap
MIN_LANE_THEATRES = 10     # the lane is reading this weekend at all
READ_ONCE_LANES = ("alamo", "harkins")   # see holdover.READ_ONCE_TITLES
WIDE_SHARE = 0.5           # of the reading lane's widest film that weekend


def theatres_read(rows, since, until, read_once=None):
    """{weekend_of: {film: {"theatres": n, "first": time, "last": time}}} for
    one lane's rows read in [since, until] (ISO strings; snapshot_time
    compares as text). `read_once(weekend, film)`: a film the lane reads once
    per showing, counted from any time up to `until`. Pure."""
    seen = defaultdict(lambda: defaultdict(lambda: {"th": set(), "first": "", "last": ""}))
    for r in rows:
        when = r.get("snapshot_time") or ""
        weekend, film = r.get("weekend_of") or "", (r.get("movie_title") or "").strip()
        if when > until or (when < since and not (read_once and read_once(weekend, film))):
            continue
        if not (weekend and film):
            continue
        cell = seen[weekend][film]
        cell["th"].add(r.get("theatre_name") or "")
        cell["first"] = min(cell["first"] or when, when)
        cell["last"] = max(cell["last"], when)
    return {wk: {film: {"theatres": len(c["th"]), "first": c["first"], "last": c["last"]}
                 for film, c in films.items()} for wk, films in seen.items()}


def gaps(by_lane):
    """by_lane: {lane: theatres_read(...)} -> sorted
    [(weekend, lane, film, {other lane: theatres})]. Pure."""
    out = []
    weekends = {wk for lane in by_lane.values() for wk in lane}
    for wk in sorted(weekends):
        films = {film for lane in by_lane.values() for film in lane.get(wk, {})}
        widest = {lane: max((c["theatres"] for c in read.get(wk, {}).values()), default=0)
                  for lane, read in by_lane.items()}
        for lane, read in by_lane.items():
            mine = read.get(wk, {})
            if widest[lane] < MIN_LANE_THEATRES:
                continue                         # the lane has not started this weekend
            last_pass = max(c["last"] for c in mine.values())
            for film in sorted(films):
                if film in mine:
                    continue
                others = {o: r[wk][film] for o, r in by_lane.items()
                          if o != lane and film in r.get(wk, {})
                          and r[wk][film]["theatres"] >= max(MIN_THEATRES, WIDE_SHARE * widest[o])}
                if len(others) < MIN_OTHER_LANES:
                    continue
                known = sorted(c["first"] for c in others.values())[MIN_OTHER_LANES - 1]
                if last_pass > known:            # the lane has passed since, and still nothing
                    out.append((wk, lane, film, {o: c["theatres"] for o, c in others.items()}))
    return out


def _rows(path):
    csv.field_size_limit(10 ** 9)
    try:
        with open(path, newline="") as fh:
            yield from csv.DictReader(fh)
    except OSError:
        return


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", help="UTC time to judge from (default: now)")
    args = ap.parse_args(argv)
    now = (datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now
           else datetime.now(timezone.utc))
    since = (now - timedelta(hours=WINDOW_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    until = now.strftime("%Y-%m-%dT%H:%M:%S") + "Z"
    sys.path.insert(0, os.path.dirname(DATA_DIR))
    import holdover
    keys = {}

    def read_once(weekend, film):
        if weekend not in keys:
            keys[weekend] = holdover.read_once_keys(weekend)
        return holdover.title_key(film) in keys[weekend]
    by_lane = {lane: theatres_read(_rows(os.path.join(DATA_DIR, name)), since, until,
                                   read_once if lane in READ_ONCE_LANES else None)
               for lane, name in LANES.items()}
    for wk in sorted({wk for lane in by_lane.values() for wk in lane}):
        films = sorted({f for lane in by_lane.values() for f in lane.get(wk, {})})
        print(f"title coverage, weekend {wk}, theatres read in the last {WINDOW_HOURS} h:")
        for film in films:
            cells = "  ".join(f"{lane} {by_lane[lane].get(wk, {}).get(film, {}).get('theatres', 0)}"
                              for lane in LANES)
            print(f"  {film[:40]:40s} {cells}")
    found = gaps(by_lane)
    for wk, lane, film, others in found:
        where = ", ".join(f"{o} {n} theatres" for o, n in sorted(others.items()))
        print(f"::warning::title coverage — {lane} read 0 rows of '{film}' (weekend {wk}) "
              f"in the last {WINDOW_HOURS} h; {where}. A listing under another name or "
              f"address, or a film the chain does not book.")
    if not found:
        print("title coverage: every lane reading a weekend reads each film the others read.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:      # informational: never fail the job it runs in
        print(f"::warning::title coverage check crashed: {type(e).__name__}: {e}")
        sys.exit(0)
