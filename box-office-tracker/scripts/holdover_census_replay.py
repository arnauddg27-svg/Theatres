#!/usr/bin/env python3
"""Replay of the holdover census shadow with and without the Cinemark
listed-showings scaling (holdover_forecast.CENSUS_SCALE_LISTED).

For every graded census row (data/holdover-grades.csv, days_census set) the
census ratio of each census day is recomputed twice from the files on disk,
as of the row's logged_at: Cinemark theatres as read, and scaled to their
listed showings. The logged forecast is then moved by scaled / as-read on
the days the census set (and the days derived from them, the way
holdover_forecast.forecast derives them), and graded on the same actual.

`--thin 0.8` adds the regime change the scaling is for: the BASE weekend's
Cinemark showings are thinned to that share (whole showings, by hash) while
the current weekend is left alone, which is the 80%-against-97% comparison
that starts with the weekend of 2026-12-11.

    python scripts/holdover_census_replay.py --from 2026-10-30 --to 2026-12-04 --thin 0.8
"""
import argparse
import csv
import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import chain_census as C  # noqa: E402
import chain_forecast  # noqa: E402
import holdover_forecast as F  # noqa: E402

DAY3 = {d[:3]: d for d in F.DAYS}


def census_rows(first, last, grades_path=F.GRADES_CSV, log_path=F.LOG_CSV):
    """Graded census rows joined to their log row (day_m, base, opening)."""
    with open(log_path, newline="") as f:
        log = {(r["weekend_of"], r["movie"], r["forecast_stage"], r["days_census"], r["logged_at"]): r
               for r in csv.DictReader(f)}
    out = []
    with open(grades_path, newline="") as f:
        for g in csv.DictReader(f):
            if not g.get("days_census") or not first <= g["weekend_of"] <= last:
                continue
            row = log.get((g["weekend_of"], g["movie"], g["forecast_stage"], g["days_census"], g["logged_at"]))
            if row:
                out.append((g, row))
    return out


def day_factors(days_actual, days_census, factor):
    """{day: multiplier} for a logged day_m when the census ratio of each
    census day moves by factor[day]. Mirrors holdover_forecast.forecast: a
    day neither reported nor counted follows Saturday when Saturday is known,
    else Friday, else Sunday."""
    known = set(days_actual) | set(days_census)
    anchor = "Saturday" if "Saturday" in known else "Friday" if "Friday" in known else "Sunday"
    out = {}
    for d in F.DAYS:
        if d in days_census:
            out[d] = factor[d]
        elif d in days_actual:
            out[d] = 1.0
        else:
            out[d] = factor.get(anchor, 1.0) if anchor in days_census else 1.0
    return out


def moved(row, factor):
    """The logged forecast with each census day's ratio moved by factor[day]."""
    day_m = {DAY3[k]: float(v) for k, v in (p.split("=") for p in row["day_m"].split(";") if p)}
    split = lambda s: [d for d in (s or "").split(",") if d]  # noqa: E731
    mult = day_factors(split(row["days_actual"]), split(row["days_census"]), factor)
    return sum(day_m[d] * mult[d] for d in F.DAYS)


class Reader:
    """census_by_theatre as of a past moment, cached; optionally with one
    weekend's Cinemark showings thinned."""

    def __init__(self):
        self.cache = {}
        self._lane_rows = C._lane_rows

    def read(self, weekend_of, movie, complete, scaled, thin=None):
        key = (weekend_of, movie, complete, scaled, thin)
        if key not in self.cache:
            def lane_rows(chain, wk):
                for r in self._lane_rows(chain, wk):
                    if thin and chain == "CNMK" and not kept(r, thin):
                        continue
                    yield r
            saved = (C._lane_rows, chain_forecast.last_complete_date, F.CENSUS_SCALE_LISTED)
            C._lane_rows, F.CENSUS_SCALE_LISTED = lane_rows, scaled
            chain_forecast.last_complete_date = lambda now=None: complete
            try:
                got = F.census_by_theatre(weekend_of, movie)
                self.cache[key] = {d: dict(v) for d, v in got.items()}
            finally:
                C._lane_rows, chain_forecast.last_complete_date, F.CENSUS_SCALE_LISTED = saved
        return self.cache[key]


def kept(row, share):
    """Whole showings are dropped, the same ones on every read."""
    ident = "|".join(str(row.get(k) or "") for k in ("theatre_name", "movie_title", "show_date", "showtime_id"))
    return int(hashlib.sha1(ident.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < share


def replay(first, last, thin=None, log=print):
    reader = Reader()
    arms = ["as read", "scaled"] + (["thin as read", "thin scaled"] if thin else [])
    errs = {a: [] for a in ["logged"] + arms}
    out = []
    for g, row in census_rows(first, last):
        weekend, movie = row["weekend_of"], row["movie"]
        base_weekend = (row["opening_weekend_of"] if row["base"].startswith("opening") else
                        (datetime.strptime(weekend, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d"))
        as_of = datetime.strptime(row["logged_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        days = [d for d in row["days_census"].split(",") if d]
        actual = float(g["actual_m"])
        # Rows logged before 2026-11-27 read a day the morning after it, ahead
        # of today's 10:00 UTC rule: the row's own census days are always read.
        last_day = (datetime.strptime(weekend, "%Y-%m-%d")
                    + timedelta(days=max(F.OFFSET[d] for d in days))).strftime("%Y-%m-%d")
        complete = max(chain_forecast.last_complete_date(as_of), last_day)

        def ratios(scaled, base_thin=None):
            return F.census_ratios(reader.read(base_weekend, movie, complete, scaled, base_thin),
                                   reader.read(weekend, movie, complete, scaled))

        ref = ratios(False)
        got = {"as read": ref, "scaled": ratios(True)}
        if thin:
            got["thin as read"], got["thin scaled"] = ratios(False, thin), ratios(True, thin)
        logged = float(g["forecast_m"])
        errs["logged"].append(abs(logged / actual - 1) * 100)
        line = {"weekend_of": weekend, "movie": movie, "stage": row["forecast_stage"], "days": days,
                "actual_m": actual, "logged_m": logged, "logged_ratio": row.get("latest_ratio"),
                "base_weekend": base_weekend, "ratio": {}, "theatres": {}, "forecast_m": {}}
        for arm in arms:
            if not all(d in ref and d in got[arm] for d in days):
                continue              # the census would not have been read for that day
            fc = moved(row, {d: got[arm][d][0] / ref[d][0] for d in days})
            line["forecast_m"][arm] = fc
            line["ratio"][arm] = {d: got[arm][d][0] for d in days}
            line["theatres"][arm] = {d: got[arm][d][2] for d in days}
            errs[arm].append(abs(fc / actual - 1) * 100)
        out.append(line)
        cells = "  ".join(
            f"{arm}: " + (f"{line['forecast_m'][arm]:6.2f} ({(line['forecast_m'][arm] / actual - 1) * 100:+5.1f}%)"
                          if arm in line["forecast_m"] else "no census read")
            for arm in arms)
        ratio = "  ".join(
            f"{d[:3]} {line['ratio'].get('as read', {}).get(d, float('nan')):.4f}"
            f"->{line['ratio'].get('scaled', {}).get(d, float('nan')):.4f}"
            f" n={line['theatres'].get('as read', {}).get(d, 0)}->{line['theatres'].get('scaled', {}).get(d, 0)}"
            for d in days)
        log(f"{weekend} {movie[:26]:26s} {row['forecast_stage']:13s} actual {actual:6.2f}  "
            f"logged {logged:6.2f} ({(logged / actual - 1) * 100:+5.1f}%, ratio {row.get('latest_ratio')})  {cells}")
        log(f"    base {base_weekend}  census ratio as read -> scaled: {ratio}")
    log("")
    for arm, xs in errs.items():
        if xs:
            log(f"  {arm:13s} mean |err| {sum(xs) / len(xs):5.1f}%  n={len(xs)}")
    return out, errs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="first", default="2026-10-30")
    ap.add_argument("--to", dest="last", default="2026-12-04")
    ap.add_argument("--thin", type=float, default=None,
                    help="share of the base weekend's Cinemark showings kept (e.g. 0.8)")
    args = ap.parse_args(argv)
    replay(args.first, args.last, args.thin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
