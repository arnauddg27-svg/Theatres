#!/usr/bin/env python3
"""How much of each played day did Cinemark's post-show census count?

The weekend forecast rests on this count from Saturday morning on, and until
2026-12-05 nothing said how complete it was: the nights of 12-03 and 12-04
counted 80-83% of the listed showings and every run was green. Printed by
the forecast job (scripts/run_forecast.sh) for the last few show dates:

    Cinemark census 2026-12-05: 10,912 of 11,943 listed showings counted (91%), 295 of 295 theatres

A day that is over (10:00 UTC the next morning, chain_forecast's rule) and
under MIN_SHOWINGS_SHARE raises a workflow warning. Reads two CSVs; touches
no site.
"""
import csv
import os
import sys
from datetime import datetime, timedelta, timezone

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
LINKS_CSV = os.path.join(DATA_DIR, "cinemark-showtime-links.csv")
ROWS_CSV = os.path.join(DATA_DIR, "cinemark-pre-reservation-snapshots.csv")
MIN_SHOWINGS_SHARE = 0.85
DAY_COMPLETE_UTC_HOUR = 10
DAYS_BACK = 4


def coverage(links, rows, dates):
    """{show_date: {listed, counted, theatres_listed, theatres_counted}} for `dates`.
    links / rows: iterables of dicts (the two CSVs). Pure."""
    listed, theatres = {d: set() for d in dates}, {d: set() for d in dates}
    for r in links:
        d = (r.get("show_date") or (r.get("sdate") or "")[:10]).strip()
        url = (r.get("href") or "").strip()
        if d in listed and url:
            listed[d].add(url)
            theatres[d].add(r.get("theatre_name") or "")
    counted, counted_theatres = {d: set() for d in dates}, {d: set() for d in dates}
    for r in rows:
        d = (r.get("show_date") or "").strip()
        if d in counted and (r.get("row_kind") == "post-show-census" or "post-show-census" in (r.get("notes") or "")):
            url = (r.get("amc_seat_map_url") or "").strip()
            if url in listed[d]:
                counted[d].add(url)
                counted_theatres[d].add(r.get("theatre_name") or "")
    return {d: {"listed": len(listed[d]), "counted": len(counted[d]),
                "theatres_listed": len(theatres[d]), "theatres_counted": len(counted_theatres[d])} for d in dates}


def day_is_over(show_date, now):
    done = datetime.strptime(show_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1, hours=DAY_COMPLETE_UTC_HOUR)
    return now >= done


def lines(cov, now):
    """[(text, is_warning)] oldest day first; days with nothing listed are skipped."""
    out = []
    for d in sorted(cov):
        c = cov[d]
        if not c["listed"]:
            continue
        share = c["counted"] / c["listed"]
        over = day_is_over(d, now)
        text = (f"Cinemark census {d}: {c['counted']:,} of {c['listed']:,} listed showings counted ({share:.0%}), "
                f"{c['theatres_counted']} of {c['theatres_listed']} theatres" + ("" if over else " — day still being counted"))
        out.append((text, over and share < MIN_SHOWINGS_SHARE))
    return out


def _read(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def main(now=None):
    now = now or datetime.now(timezone.utc)
    dates = [(now - timedelta(days=k)).strftime("%Y-%m-%d") for k in range(0, DAYS_BACK + 1)]
    for text, warn in lines(coverage(_read(LINKS_CSV), _read(ROWS_CSV), dates), now):
        print(("::warning::" if warn else "") + text + (f" — under {MIN_SHOWINGS_SHARE:.0%}" if warn else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:          # a report: never fail the forecast job
        print(f"census health not printed ({type(exc).__name__}: {exc})")
        sys.exit(0)
