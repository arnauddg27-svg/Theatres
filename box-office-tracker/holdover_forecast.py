#!/usr/bin/env python3
"""Forecast the 3-day (Fri-Sun) gross of 2nd/3rd-weekend films with a market.

For a film in data/holdover-titles.csv (holdover.py) the forecast is built
from its own earlier weekends, day by day. The BASE is the previous weekend
when The Numbers has its dailies (You Can See Everything grew from $15.6M to
$18.7M in weekend 2: an opening base said $3.9M for weekend 3, the market
$10-12M), else the opening with Friday excluding previews.

  known day      the reported gross (The Numbers daily table, falling back to
                 daily-actual-overrides.csv); otherwise our post-show seat
                 census: BASE-day gross x (this weekend's counted dollars /
                 the base day's) over the SAME theatres (AMC finals,
                 Cinemark/Alamo/Harkins/Webedia post census). The census is
                 only read against the base weekend, and not at all when the
                 film's theatre count grew since then (You Can See Everything
                 went 855 -> 3,243 theatres after opening: its weekend-3
                 Saturday at the original theatres was 0.36x the opening while
                 the national Friday was 0.94x — a $7.0M call against a
                 $10-12M market, 2026-11-01).
  unknown day    base day x the latest known day's ratio x the fitted day
                 shape (data/holdover-day-shape.json, scripts/holdover_
                 backtest.py, 185 films leave-one-out: Friday known -> 3-day
                 9.4% mean |error| vs 13.1% for a flat ratio; Fri+Sat 3.6%).
  nothing known  base weekend x the median drop (1->2 21%, 2->3 24% error).

The band is the backtest's 10th-90th percentile of truth/estimate for the
stage the REPORTED days reach: a counted day moves the mid but keeps the wider
pre-weekend band. The count leads only until a day is reported (count_leads);
after that it is a shadow row, labelled (days_census) and graded.

Each run appends one row per film to data/holdover-prediction-log.csv; the
odds logger (scripts/log_polymarket_odds.py) fills its poly_* columns.

    python3 holdover_forecast.py [--weekend YYYY-MM-DD] [--no-log]
"""
import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import holdover

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SHAPE_JSON = os.path.join(DATA_DIR, "holdover-day-shape.json")
LOG_CSV = os.path.join(DATA_DIR, "holdover-prediction-log.csv")
DAILY_CSV = os.path.join(DATA_DIR, "daily-actual-overrides.csv")
MODEL_VERSION = "holdover-v1"
# 2026-11-08: the Saturday seat census is NOT headlined until it grades well.
# Graded 2026-10-30 (n=3): prior+Friday-actual 5.7% mean |err|, Friday actual
# + Saturday census 23.5% (Wildwood +10 -> -21%, YCSE -3 -> -39%); 2026-11-06
# Wildwood's Saturday census ratio was 0.74 against a Friday ratio of 1.82.
# Holdover Saturdays are walk-up heavy and the census under-reads them. The
# headline uses reported days only; the census variant is still logged as a
# shadow row (model_version + "-census") so it keeps being graded.
# HOLDOVER_CENSUS_HEADLINE=1 restores the census in the headline.
# 2027-01-02: that grading was about a count laid over a REPORTED Friday. While
# no day of the weekend is reported the count is the only reading of the
# weekend there is, and it now leads (count_leads). Graded 11-13..12-25, same
# ten films: pre-weekend call 25.9% mean |err| (median 20.2, 7 in range), the
# counted Friday 12.7% as logged (9 in range) and 7.3% replayed with today's
# scaling (scripts/holdover_census_replay.py), better on 8 both ways. Avengers' third weekend
# still headlined $105.9M the morning its Friday count said $55.0M.
CENSUS_MODEL_VERSION = MODEL_VERSION + "-census"
DAYS = ("Friday", "Saturday", "Sunday")
OFFSET = {"Thursday": -1, "Friday": 0, "Saturday": 1, "Sunday": 2}
CENSUS_CHAINS = ("AMC", "CNMK", "ALMO", "HARK", "WEBD")
# Matched theatres (all chains) for a census day. 2026-10-31 check on the
# openers since 10-02: census Sat/Fri and Sun/Fri ratios ran +16% vs reported
# on average, and the 20-104-theatre films (Klara, Sense and Sensibility) were
# off by 47-99%; the 600+ theatre films since 10-16 by 3-15%.
MIN_CENSUS_THEATRES = 100
# A per-theatre census ratio scales a national day only while the film plays
# in (about) the same theatres as the base weekend. Growth beyond this since
# the base weekend (an expansion) voids the census for that film.
MAX_CENSUS_THEATRE_GROWTH = 1.15
# The drop is fitted on $3M+ openings. A film that opened to less is a platform
# release, and a later-weekend market on one is a bet on its expansion, which
# no drop can see (Paper Tiger $0.18M against $1.94M, 2026-11-27; Artificial
# $0.16M against a $5M+ market, 2027-01-08): no call until a day is known.
MIN_PRIOR_OPENING_M = 3.0
METADATA_CSV = os.path.join(DATA_DIR, "movie-metadata.csv")
THEATRE_COUNTS_JSON = os.path.join(DATA_DIR, "theatre-counts.json")
GRADES_CSV = os.path.join(DATA_DIR, "holdover-grades.csv")
GRADE_FIELDS = ["weekend_of", "movie", "weekend_num", "forecast_stage", "days_census", "logged_at",
                "forecast_m", "low_m", "high_m", "actual_m", "error_pct", "in_band",
                "poly_favorite", "poly_favorite_prob", "poly_favorite_hit", "model_version", "graded_at"]
LOG_FIELDS = ["logged_at", "weekend_of", "movie", "weekend_num", "opening_weekend_of",
              "opening_m", "base", "base_m", "headline_mid_m", "headline_low_m", "headline_high_m",
              "forecast_stage", "days_actual", "days_census", "day_m", "latest_ratio",
              "census_chains", "census_theatres", "model_version"]


def load_shape(path=SHAPE_JSON):
    with open(path) as f:
        return json.load(f)["weekends"]


# ─── The week's own weekdays, before the weekend starts ────────────────────
# Until Friday is reported the forecast was "base weekend x the median drop",
# the same drop for every film. The film's Thursday (Wednesday before it is
# out) says how it is holding this week:
#     ln(weekend / base) = a + b * ln(weekday / base)
# fitted per base -> target pair and season by scripts/holdover_backtest.py.
# 2026-12-05, The Numbers dailies of 2021-26 openings, leave-one-film-out,
# ordinary weekends: weekend 1->2 22.2% -> 14.4% from Thursday (14.9% from
# Wednesday), 2->3 23.2% -> 19.3% (21.8%); from earlier weekends only, all
# pairs, 23.6% -> 17.9% (19.9%). A line is on file only where it beat the
# median drop by a point (not Wednesday before a 3rd weekend). Around
# Thanksgiving the same lines beat the holiday prior too (target weekend
# 24.3% -> 9.0%, n=10; the weekend after 17.5% -> 13.4%, n=7). Not used when
# Christmas Day or New Year's Day is the Friday of either weekend: the
# Thursday before is Christmas Eve or New Year's Eve, and no fitted year has one.
# The weekend after Thanksgiving is called from Thursday only: against that
# inflated base Wednesday's line misses by more than the holiday prior
# (28.7% vs 19.8% leave-one-film-out, 32.5% vs 25.6% from earlier years, 7
# films; Thursday 13.4% and 20.0%).
WEEKDAY_STAGE = {"Thursday": "thu_known", "Wednesday": "wed_known"}
WEEKDAY_DAYS_BY_LABEL = {"thanksgiving-base": ("Thursday",)}
WEEKDAY_OFFSET = {"Thursday": 1, "Wednesday": 2}


def weekday_season(friday):
    """'summer' (Memorial Day weekend to mid-August), 'holiday' (Thanksgiving
    weekend, 15 December to 2 January), 'school' otherwise. Same calendar as
    chain_forecast.season_of."""
    month, day = int(str(friday)[5:7]), int(str(friday)[8:10])
    if month in (6, 7) or (month == 8 and day <= 15) or (month == 5 and day >= 22):
        return "summer"
    if (month == 12 and day >= 15) or (month == 1 and day <= 2) or (month == 11 and 22 <= day <= 28):
        return "holiday"
    return "school"


def load_weekday(path=SHAPE_JSON):
    """{pair: {season: {day: {a, b, n, band_q10_q90}}}} or {}."""
    try:
        with open(path) as f:
            return json.load(f).get("weekday") or {}
    except (OSError, ValueError):
        return {}


def weekday_forecast(base_total, daily, weekend, pair, fitted, days=("Thursday", "Wednesday"), audience=None):
    """(mid, low, high, stage, day, gross_m) from the latest reported weekday
    before `weekend`, or None. daily: {date: (rank, gross_m)}."""
    import math
    by_pair = (fitted or {}).get(pair) or {}
    if not by_pair or not daily or not base_total or base_total <= 0:
        return None
    friday = datetime.strptime(weekend, "%Y-%m-%d").date()
    season = weekday_season(weekend)
    for day in days:
        got = daily.get(friday - timedelta(days=WEEKDAY_OFFSET[day]))
        try:
            gross = float(got[1]) if got else 0.0
        except (TypeError, ValueError, IndexError):
            gross = 0.0
        line = (by_pair.get(season) or {}).get(day) or (by_pair.get("all") or {}).get(day)
        if gross <= 0 or not line:
            continue
        mid = base_total * math.exp(line["a"] + line["b"] * math.log(gross / base_total))
        # A family film sells little on a school Thursday and a lot on the
        # weekend: the pooled line reads it low (scripts/holdover_backtest.py
        # weekday_family_fit; on file only where it beat the line both ways).
        if audience is not None and audience_group(audience) == "family":
            mid *= line.get("family_multiplier") or 1.0
        q10, q90 = line["band_q10_q90"]
        return mid, mid * q10, mid * q90, WEEKDAY_STAGE[day], day, gross
    return None


def load_early_week(path=SHAPE_JSON):
    """{calendar key: {pair: {multiplier, band_q10_q90, ...}}} or {}."""
    try:
        with open(path) as f:
            return json.load(f).get("early_week") or {}
    except (OSError, ValueError):
        return {}


def honest_band(narrow, ordinary):
    """The wider of two (q10, q90) bands on each side. The Christmas and New
    Year fits rest on 6 to 14 films, too few to place a 10% or a 90% point:
    their bands came out narrower than the ordinary weekend's (250 films) and
    held on neither December 25 film. Graded 2026-12-30: 8 of 15 pre-Friday
    calls inside a range meant to hold 12."""
    if not ordinary:
        return list(narrow)
    return [min(narrow[0], ordinary[0]), max(narrow[1], ordinary[1])]


def early_week_forecast(daily, weekend, label, pair, fitted):
    """(mid, low, high, gross_m) from the Monday + Tuesday before a weekend
    with Christmas Day or New Year's Day on its Friday (or the one before),
    or None. The flat drop holds every opening alike; what a film took on its
    first two weekdays says how front-loaded it was
    (scripts/holdover_backtest.py early_week_fit: the December 18 openings of
    1998, 2009 and 2015, mean |log error| 0.189 -> 0.144 leave-one-film-out;
    35 December openings of 1998-2025, each against its own calendar, agree)."""
    line = ((fitted or {}).get(label) or {}).get(pair)
    if not line or not daily:
        return None
    friday = datetime.strptime(weekend, "%Y-%m-%d").date()
    try:
        days = [float(daily[friday - timedelta(days=off)][1]) for off in (4, 3)]
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if min(days) <= 0:
        return None
    mid = sum(days) * line["multiplier"]
    q10, q90 = line["band_q10_q90"]
    return mid, mid * q10, mid * q90, sum(days)


def load_holiday(path=SHAPE_JSON):
    """{'thanksgiving': {'target': {...}, 'base': {...}}} or {} (scripts/holdover_backtest.py)."""
    try:
        with open(path) as f:
            return json.load(f).get("holiday") or {}
    except (OSError, ValueError):
        return {}


def _thanksgiving_friday(year):
    november = [datetime(year, 11, d).date() for d in range(1, 31)]
    return [d for d in november if d.weekday() == 3][3] + timedelta(days=1)


def audience_group(audience_type):
    """'family' for the broad_family audience type, else 'other'."""
    return "family" if "family" in (audience_type or "") else "other"


def movie_audience(movie, path=METADATA_CSV):
    """audience_type of `movie` in movie-metadata.csv ('' when absent; last row wins)."""
    try:
        with open(path, newline="") as f:
            found = [r.get("audience_type", "") for r in csv.DictReader(f) if r.get("movie") == movie]
    except OSError:
        return ""
    return found[-1] if found else ""


def holiday_shape(shape, base_weekend, weekend, holiday, pair=None, audience=None):
    """`shape` with the holiday multipliers when this weekend or the base
    weekend is Thanksgiving's, or has Christmas Day or New Year's Day as its
    Friday, plus a label; (shape, "") otherwise. The
    ordinary shape assumes both weekends share a weekday pattern: leave-one-
    film-out on 2021-25, with Friday known, it missed a Thanksgiving weekend
    by 43% (7% with the multipliers) and the weekend after by 28% (10%)."""
    try:
        target = datetime.strptime(weekend, "%Y-%m-%d").date()
        base = datetime.strptime(base_weekend, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return shape, ""
    role = ("target" if target == _thanksgiving_friday(target.year)
            else "base" if base == _thanksgiving_friday(base.year) else None)
    fitted = ((holiday or {}).get("thanksgiving") or {}).get(role) if role else None
    # Family films have their own Thanksgiving multipliers where the history
    # held enough of them (scripts/holdover_backtest.py holiday_fit): a kids'
    # film climbs from a school-day Friday to Saturday far more than the rest.
    if fitted and audience is not None:
        fitted = (fitted.get("by_audience") or {}).get(audience_group(audience)) or fitted
    label = f"thanksgiving-{role}"
    if not fitted:
        # Christmas Day or New Year's Day on the Friday of either weekend
        # (scripts/holdover_backtest.py calendar_fit; 2026-27 is such a year).
        label = calendar_key(base, target)
        fitted = ((holiday or {}).get("calendar") or {}).get(label) if label else None
        # This pair's own multipliers where the history had the films for it
        # (`pair`: "1-2", "2-3", ... as in the shape file).
        fitted = ((fitted or {}).get("by_pair") or {}).get(pair) or fitted
    if not fitted:
        return shape, ""
    adjusted = dict(shape)
    for key in ("u_saturday", "u_sunday", "v_sunday", "drop"):
        if key in adjusted and fitted.get(key):
            adjusted[key] = adjusted[key] * fitted[key]
    if fitted.get("prior_band_q10_q90") and isinstance(adjusted.get("band_q10_q90"), dict):
        # The pre-weekend call's band comes from the same holiday films: the
        # ordinary band is far too tight for it (The Force Awakens held at
        # 0.61 of what the other December 18 openings imply).
        adjusted["band_q10_q90"] = dict(
            adjusted["band_q10_q90"],
            prior=honest_band(fitted["prior_band_q10_q90"], adjusted["band_q10_q90"].get("prior")))
    return adjusted, label


def calendar_key(base_friday, target_friday):
    """'ordinary>christmas-fri', 'christmas-fri>newyear-fri', ... or ''
    (the same keys as scripts/holdover_backtest.py)."""
    def kind(friday):
        return {(12, 25): "christmas-fri", (1, 1): "newyear-fri"}.get((friday.month, friday.day), "")
    kinds = kind(base_friday), kind(target_friday)
    return f"{kinds[0] or 'ordinary'}>{kinds[1] or 'ordinary'}" if any(kinds) else ""


def reported_days(weekend_of, movie, path=DAILY_CSV):
    """{day: gross_m} for one film-weekend, latest as_of per day."""
    latest = {}
    key = holdover.title_key(movie)
    try:
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                if r.get("weekend_of") != weekend_of or holdover.title_key(r.get("movie_title")) != key:
                    continue
                if (r.get("status") or "reported") != "reported":
                    continue
                try:
                    g = float(r.get("gross_m"))
                except (TypeError, ValueError):
                    continue
                day = r.get("day_of_week")
                if r.get("as_of_date", "") >= latest.get(day, ("", 0))[0]:
                    latest[day] = (r.get("as_of_date", ""), g)
    except OSError:
        return {}
    return {d: g for d, (_, g) in latest.items() if g > 0}


def fetch_daily(movie, opening_weekend_of):
    """The film's whole daily table from The Numbers ({date: (rank, gross_m)}).
    The page is named after the RELEASE year, so it is looked up by the opening
    weekend: by the forecast weekend, 2027-01-01 asked for 'Jumanji-(2027)' and
    no holdover was read (2026-12-30 audit)."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
        import import_thenumbers_daily as N
        table = N.fetch_daily_table(movie, int(opening_weekend_of[:4]), weekend_of=opening_weekend_of) or {}
        if not table:
            print(f"  ⚠️  {movie}: The Numbers daily table not read — this week's weekdays are not in the forecast")
        return table
    except Exception as exc:
        print(f"  ⚠️  {movie}: daily table fetch failed ({type(exc).__name__})")
        return {}


def table_days(daily, weekend_of, opening=False):
    """{Thursday?, Friday, Saturday, Sunday} $M for one weekend of a daily
    table; an opening's Friday excludes the previews (import_thenumbers_daily
    convention), a later weekend's Thursday is a weekday and is left out."""
    fri = datetime.strptime(weekend_of, "%Y-%m-%d").date()
    out = {}
    for day in (("Thursday",) if opening else ()) + DAYS:
        got = daily.get(fri + timedelta(days=OFFSET[day]))
        if got:
            out[day] = round(float(got[1]), 4)
    thu = daily.get(fri - timedelta(days=1))
    if opening and "Friday" in out:
        if thu and thu[0] == "P":
            out["Friday"] = round(out["Friday"] - float(thu[1]), 4)
        else:
            out.pop("Thursday", None)
    return out


# Cinemark's census counts the showings it manages to read, and that share
# moved: 82-87% of the listed showings from late October, 77% over
# Thanksgiving, about 97% from 2026-12-06 (chain_census.scale_to_listed has
# the history). A theatre's sum compared across two weekends counted at
# different shares reads the difference as growth: 80% against 97% is +21%.
# So each Cinemark theatre-day is scaled by listed / counted showings of the
# film, the listing being the showtime-links file. A theatre-day with under
# chain_census.CENSUS_MIN_COVERAGE of its listing counted is left out (the
# sample is too thin to stand for the day); one with no listing on file is
# kept as read. The other chains publish no listing and stay as read.
# Replay on the graded weekends: scripts/holdover_census_replay.py.
CENSUS_SCALE_LISTED = True
# Alamo and Harkins scaled the same way against the showings their own lane
# saw that day was tested 2026-12-06 and left out: 24 film-days of 10-30 to
# 12-04, census day ratio against the reported one, 9.0% as read, 9.5%
# scaled, 9.1% with only the thin theatre-days dropped.


def cinemark_listed(weekend_of, movie, dates):
    """{(show_date, theatre): distinct listed Cinemark showings of the film}."""
    import chain_census as C
    key = holdover.title_key(movie)
    seen = defaultdict(set)
    for r in C._links_rows(weekend_of):
        date = (r.get("show_date") or (r.get("sdate") or "")[:10]).strip()
        url = (r.get("href") or "").strip()
        if url and date in dates and holdover.title_key(r.get("movie_title")) == key:
            seen[(date, r.get("theatre_name"))].add(url)
    return {k: len(v) for k, v in seen.items()}


def scale_theatre_to_listed(dollars, counted, listed, min_coverage):
    """Pure. One Cinemark theatre-day: dollars scaled to the listed showings,
    or None when too few of them were counted to stand for the day."""
    if not listed or not counted or counted >= listed:
        return dollars
    if counted < min_coverage * listed:
        return None
    return dollars * listed / counted


def census_by_theatre(weekend_of, movie):
    """{day: {(chain, theatre): dollars}} from post-show reads of one film;
    Cinemark's theatres are scaled to their listed showings."""
    import chain_census as C
    import predict as P
    dates = {(datetime.strptime(weekend_of, "%Y-%m-%d") + timedelta(days=OFFSET[d])).strftime("%Y-%m-%d"): d
             for d in DAYS}
    key = holdover.title_key(movie)
    out = defaultdict(lambda: defaultdict(float))
    # A day still playing holds only the showings that have ended; read as a
    # whole day it wrote a $9.7M weekend for The Hunger Games on Friday
    # 2026-11-27 at 20:03Z (next rows: $55.6M, $75.9M). Same rule as the
    # opening forecast: a date counts from 10:00 UTC the next morning.
    import chain_forecast
    complete = chain_forecast.last_complete_date()
    dates = {date: day for date, day in dates.items() if date <= complete}
    seat = P.movie_mapping_get(P.load_seat_data(weekend_of=weekend_of) or {}, movie, None) or {}
    for date, rows in seat.items():
        if date not in dates:
            continue
        for r in P._latest_seat_showtime_rows(rows).values():
            try:
                sold = float(r.get("seats_sold") or 0)
            except ValueError:
                continue
            if sold >= 0:
                out[dates[date]][("AMC", r.get("theatre_name"))] += sold * C._price(r, weekend_of)
    for chain in ("CNMK", "ALMO", "HARK", "WEBD"):
        latest = {}
        for r in C._lane_rows(chain, weekend_of):
            if (r.get("row_kind") != "post-show-census" or r.get("show_date") not in dates
                    or holdover.title_key(r.get("movie_title")) != key):
                continue
            k = (r.get("show_date"), r.get("theatre_name"), r.get("showtime_id"))
            if k not in latest or (r.get("snapshot_time") or "") > (latest[k].get("snapshot_time") or ""):
                latest[k] = r
        counted = defaultdict(int)
        for (date, theatre, _sid), r in latest.items():
            try:
                sold = (float(r.get("occupancy_pct") or 0) / 100.0 * C.WEBEDIA_EST_SEATS if chain == "WEBD"
                        else float(r.get("reserved_seats") or 0))
            except ValueError:
                continue
            out[dates[date]][(chain, theatre)] += sold * C._price(r, weekend_of)
            counted[(date, theatre)] += 1
        if chain == "CNMK" and CENSUS_SCALE_LISTED and counted:
            listed = cinemark_listed(weekend_of, movie, dates)
            for (date, theatre), n in counted.items():
                cell = out[dates[date]]
                scaled = scale_theatre_to_listed(cell[(chain, theatre)], n, listed.get((date, theatre)),
                                                 C.CENSUS_MIN_COVERAGE)
                if scaled is None:
                    del cell[(chain, theatre)]
                else:
                    cell[(chain, theatre)] = scaled
    return out


def census_ratios(opening, current):
    """{day: (ratio, chains, theatres)} over theatres counted on both weekends."""
    out = {}
    for day in DAYS:
        cur, base = current.get(day) or {}, opening.get(day) or {}
        matched = [k for k in cur if base.get(k, 0) > 0]
        if len(matched) < MIN_CENSUS_THEATRES:
            continue
        num = sum(cur[k] for k in matched)
        den = sum(base[k] for k in matched)
        if den > 0 and num > 0:
            out[day] = (num / den, sorted({c for c, _ in matched}), len(matched))
    return out


def theatre_counts(movie, base_weekend, metadata_path=METADATA_CSV, counts_path=THEATRE_COUNTS_JSON):
    """(base-weekend count, current count) or None. The base count is the
    opening-weekend national_theatre_count in movie-metadata.csv, so it is
    only known when the base IS the opening; the current count is the AMC
    movie-page count the lanes save to theatre-counts.json."""
    key = holdover.title_key(movie)
    base = current = None
    try:
        with open(metadata_path, newline="") as f:
            for r in csv.DictReader(f):
                if r.get("weekend_of") == base_weekend and holdover.title_key(r.get("movie")) == key:
                    base = float(r.get("national_theatre_count") or 0) or None
        with open(counts_path) as f:
            for name, n in (json.load(f) or {}).items():
                if not str(name).startswith("_") and holdover.title_key(name) == key:
                    current = float(n or 0) or None
    except (OSError, ValueError, TypeError):
        return None
    return (base, current) if base and current else None


def census_void_reason(movie, base_weekend):
    """Why the census must not be read for this film, or None."""
    counts = theatre_counts(movie, base_weekend)
    if counts and counts[1] / counts[0] > MAX_CENSUS_THEATRE_GROWTH:
        return (f"theatre count grew {counts[0]:,.0f} -> {counts[1]:,.0f} since {base_weekend}; "
                "per-theatre ratios do not scale an expansion")
    return None


def _stage(days):
    return ("all_known" if all(d in days for d in DAYS)
            else "fri_sat_known" if "Saturday" in days
            else "fri_known" if days else "prior")


def forecast(base_days, known, shape, band_days=None):
    """Pure. base_days: the base weekend {Thursday previews?, Friday (ex
    previews), Saturday, Sunday} in $M; known: {day: gross_m} for this
    weekend; shape: the base->target fit; band_days: the known days the band
    is set by (default all; census days are not graded yet, so callers pass
    the reported ones). Returns (mid, low, high, stage, {day: gross_m}) or None."""
    if not all(base_days.get(d) for d in DAYS):
        return None
    o = base_days
    if not known:
        mid = (sum(o[d] for d in DAYS) + (o.get("Thursday") or 0)) * shape["drop"]
        stage, day_m = "prior", {}
    else:
        day_m = dict(known)
        r = {d: known[d] / o[d] for d in known}
        u = {"Friday": 1.0, "Saturday": shape["u_saturday"], "Sunday": shape["u_sunday"]}
        if "Saturday" in r:
            # Saturday anchors Sunday (v); Friday, if unknown, backs out of it.
            day_m.setdefault("Sunday", o["Sunday"] * r["Saturday"] * shape["v_sunday"])
            day_m.setdefault("Friday", o["Friday"] * r["Saturday"] / shape["u_saturday"])
        else:
            anchor = "Friday" if "Friday" in r else "Sunday"
            base = r[anchor] / u[anchor]
            for d in DAYS:
                day_m.setdefault(d, o[d] * base * u[d])
        mid = sum(day_m[d] for d in DAYS)
        stage = _stage(known)
    band = _stage(known if band_days is None else [d for d in known if d in band_days])
    if band == "all_known":
        low = high = mid
    else:
        q10, q90 = shape["band_q10_q90"][band]
        low, high = mid * q10, mid * q90
    return mid, low, high, stage, day_m


def film_forecast(entry, shape_by_pair, actuals_path=DAILY_CSV, census=True, fetch=True):
    weekend, movie = entry["weekend_of"], entry["movie"]
    n, opening = int(entry["weekend_num"]), entry["opening_weekend_of"]
    daily = fetch_daily(movie, opening) if fetch else {}
    o = {**reported_days(opening, movie, actuals_path), **table_days(daily, opening, opening=True)}
    actual = {**{d: g for d, g in reported_days(weekend, movie, actuals_path).items() if d in DAYS},
              **table_days(daily, weekend)}
    prev = (datetime.strptime(weekend, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
    # Last weekend's days are in our own file too: without The Numbers' table a
    # 3rd weekend was projected from the opening (Avengers $295M, 2026-12-28).
    prev_days = ({**{d: g for d, g in reported_days(prev, movie, actuals_path).items() if d in DAYS},
                  **table_days(daily, prev)} if n >= 3 else {})
    if n >= 3 and all(prev_days.get(d) for d in DAYS) and f"{n - 1}-{n}" in shape_by_pair:
        base, shape, base_label = prev_days, shape_by_pair[f"{n - 1}-{n}"], f"wk{n - 1}"
    else:
        base, shape, base_label = o, shape_by_pair.get(f"1-{n}"), "opening"
    if not shape:
        return None
    # The census is read against the BASE weekend (the one whose days it
    # scales): a weekend-3 film with a weekend-2 base needs a weekend-2 census.
    base_weekend = opening if base_label == "opening" else prev
    pair = f"1-{n}" if base_label == "opening" else f"{n - 1}-{n}"
    audience = movie_audience(movie)
    shape, holiday_label = holiday_shape(shape, base_weekend, weekend, load_holiday(), pair=pair, audience=audience)
    if holiday_label:
        base_label = f"{base_label} ({holiday_label} day shape)"
    ratios = {}
    void = census_void_reason(movie, base_weekend) if census else None
    if void:
        print(f"  ↷ {movie}: census not read — {void}")
    elif census:
        try:
            ratios = census_ratios(census_by_theatre(base_weekend, movie), census_by_theatre(weekend, movie))
        except Exception as exc:
            print(f"  ⚠️  {movie}: census read failed ({type(exc).__name__}: {exc})")
    known = dict(actual)
    via_census = []
    for d, (ratio, _chains, _n) in ratios.items():
        if d not in known and base.get(d):
            known[d] = base[d] * ratio
            via_census.append(d)
    res = forecast(base, known, shape, band_days=actual)
    if not res:
        return None
    mid, low, high, stage, day_m = res
    if stage == "prior" and (not holiday_label or holiday_label.startswith("thanksgiving")):
        base_total = sum(base[d] for d in DAYS) + (base.get("Thursday") or 0)
        from_weekday = weekday_forecast(base_total, daily, weekend, pair, load_weekday(),
                                        days=WEEKDAY_DAYS_BY_LABEL.get(holiday_label, ("Thursday", "Wednesday")),
                                        audience=audience)
        if from_weekday:
            mid, low, high, stage, weekday, gross = from_weekday
            base_label = f"{base_label}, held to this {weekday}'s ${gross:.2f}M"
    elif stage == "prior":
        from_early = early_week_forecast(daily, weekend, holiday_label, pair, load_early_week())
        if from_early:
            mid, low, high, gross = from_early
            q10, q90 = honest_band((low / mid, high / mid), (shape.get("band_q10_q90") or {}).get("prior"))
            low, high = mid * q10, mid * q90
            stage = "mon_tue_known"
            base_label = f"{base_label}, held to this Monday + Tuesday's ${gross:.2f}M"
    latest = max((d for d in known), key=DAYS.index, default=None)
    return {"weekend_of": weekend, "movie": movie, "weekend_num": n, "opening_weekend_of": opening,
            "opening_m": (round(sum(o[d] for d in DAYS) + (o.get("Thursday") or 0), 3)
                          if all(o.get(d) for d in DAYS) else ""),
            "base": base_label, "base_m": round(sum(base[d] for d in DAYS) + (base.get("Thursday") or 0), 3),
            "headline_mid_m": round(mid, 3), "headline_low_m": round(low, 3),
            "headline_high_m": round(high, 3), "forecast_stage": stage,
            "days_actual": ",".join(d for d in DAYS if d in actual),
            "days_census": ",".join(d for d in DAYS if d in via_census),
            "day_m": ";".join(f"{d[:3]}={day_m[d]:.3f}" for d in DAYS if d in day_m),
            "latest_ratio": round(known[latest] / base[latest], 4) if latest else "",
            "census_chains": ",".join(sorted({c for d in via_census for c in ratios[d][1]})),
            "census_theatres": ";".join(f"{d[:3]}={ratios[d][2]}" for d in via_census),
            "model_version": MODEL_VERSION}


def census_headline():
    return os.environ.get("HOLDOVER_CENSUS_HEADLINE", "0") == "1"


def count_leads(row, counted):
    """True when the seat count, not the pre-weekend call, is the headline:
    a day of the weekend has been counted and none has been reported."""
    return bool(counted and counted.get("days_census") and not row.get("days_actual"))


def below_prior_floor(row):
    """True for a pre-weekend call on a film that opened too small for the fit."""
    opening = float(row.get("opening_m") or row.get("base_m") or 0)
    return not row.get("days_actual") and not row.get("days_census") and opening < MIN_PRIOR_OPENING_M


def _log_key(r):
    # Headline and census-shadow rows dedup independently.
    return (r.get("weekend_of"), holdover.title_key(r.get("movie")),
            r.get("model_version") or MODEL_VERSION)


def append_log(rows, path=LOG_CSV):
    """Append, skipping a film whose last row has the same numbers (a settled
    weekend keeps being re-forecast by every finalize until the next one)."""
    fresh = not os.path.exists(path) or os.path.getsize(path) == 0
    fields = LOG_FIELDS
    last = {}
    if not fresh:
        with open(path, newline="") as f:
            reader = csv.DictReader(f)
            fields = list(reader.fieldnames or LOG_FIELDS)
            for r in reader:
                last[_log_key(r)] = r
        fields += [c for c in LOG_FIELDS if c not in fields]
    same = ("headline_mid_m", "forecast_stage", "days_actual", "days_census")
    rows = [r for r in rows
            if not (prev := last.get(_log_key(r)))
            or any(str(prev.get(k, "")) != str(r.get(k, "")) for k in same)]
    if not rows:
        return 0
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if fresh:
            w.writeheader()
        w.writerows(rows)
    return len(rows)


def bracket_bounds(label):
    """('10m-12m' | '10-12M' | '<5M' | '20M+') -> (low, high) in $M, or None."""
    import re
    text = (label or "").strip().lower()
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)]
    if not nums:
        return None
    if text.startswith("<") or "under" in text or "less" in text:
        return (0.0, nums[0])
    if text.startswith(">") or text.endswith("+") or "over" in text or "more" in text:
        return (nums[0], float("inf"))
    return (nums[0], nums[1]) if len(nums) >= 2 else None


def grade_log(log_path=LOG_CSV, actuals_path=DAILY_CSV, out_path=GRADES_CSV, now=None):
    """Rewrite data/holdover-grades.csv: for every film-weekend in the log
    whose three days are reported, the LAST forecast of each stage against the
    actual 3-day. Idempotent (the file is regenerated); returns the rows."""
    try:
        with open(log_path, newline="") as f:
            log = list(csv.DictReader(f))
    except OSError:
        return []
    last = {}
    for r in sorted(log, key=lambda r: r.get("logged_at") or ""):
        last[(r.get("weekend_of"), holdover.title_key(r.get("movie")),
              r.get("forecast_stage"), r.get("days_census") or "")] = r
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    actual_cache, rows = {}, []
    for (weekend, key, stage, census), r in sorted(last.items()):
        if (weekend, key) not in actual_cache:
            days = reported_days(weekend, r.get("movie"), actuals_path)
            actual_cache[(weekend, key)] = sum(days[d] for d in DAYS) if all(days.get(d) for d in DAYS) else None
        actual = actual_cache[(weekend, key)]
        if actual is None:
            continue
        try:
            mid, low, high = (float(r.get(k)) for k in ("headline_mid_m", "headline_low_m", "headline_high_m"))
        except (TypeError, ValueError):
            continue
        fav = bracket_bounds(r.get("poly_favorite"))
        rows.append({
            "weekend_of": weekend, "movie": r.get("movie"), "weekend_num": r.get("weekend_num"),
            "forecast_stage": stage, "days_census": census, "logged_at": r.get("logged_at"),
            "forecast_m": round(mid, 3), "low_m": round(low, 3), "high_m": round(high, 3),
            "actual_m": round(actual, 3), "error_pct": round((mid / actual - 1) * 100, 1),
            # all_known is the reported weekend itself, not a forecast: its band is a point.
            "in_band": "" if stage == "all_known" else ("yes" if low <= actual <= high else "no"),
            "poly_favorite": r.get("poly_favorite") or "",
            "poly_favorite_prob": r.get("poly_favorite_prob") or "",
            "poly_favorite_hit": ("" if not fav else "yes" if fav[0] <= actual < fav[1] else "no"),
            "model_version": r.get("model_version") or "", "graded_at": stamp,
        })
    if rows:
        with open(out_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=GRADE_FIELDS)
            w.writeheader()
            w.writerows(rows)
        by_stage = defaultdict(list)
        for g in rows:
            by_stage[(g["forecast_stage"], g["days_census"])].append(abs(g["error_pct"]))
        print(f"holdover grades: {len(rows)} stage rows over "
              f"{len({(g['weekend_of'], g['movie']) for g in rows})} film-weekend(s) → {os.path.relpath(out_path)}")
        for (stage, census), errs in sorted(by_stage.items()):
            print(f"  {stage:14s} census={census or '-':9s} mean |err| {sum(errs) / len(errs):5.1f}%  n={len(errs)}")
    else:
        print("holdover grades: no film-weekend with a reported Fri-Sun yet")
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--weekend", help="Friday of the holdover weekend (default: this weekend)")
    ap.add_argument("--no-log", action="store_true")
    ap.add_argument("--grade", action="store_true",
                    help="grade the log against reported weekends into data/holdover-grades.csv and exit")
    args = ap.parse_args(argv)
    if args.grade:
        grade_log()
        return 0
    now = datetime.now(timezone.utc)
    weekends = [args.weekend] if args.weekend else default_weekends(now)
    by_weekend = {w: holdover.entries(w) for w in weekends}
    if not any(by_weekend.values()):
        print(f"holdover forecast: no holdover markets for weekend {' or '.join(weekends)}")
        return 0
    shape = load_shape()
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    headline_census = census_headline()
    for weekend, entries in by_weekend.items():
        if entries:
            print(f"\n{'=' * 70}\n  Holdover Weekend Forecasts — weekend of {weekend}\n{'=' * 70}")
            rows += weekend_rows(entries, shape, stamp, headline_census)
    if rows and not args.no_log:
        append_log(rows)
    return 0


def default_weekends(now):
    """The weekend in play (its Friday, from Friday 08Z) and the next one.
    Polymarket lists a holdover market on the Wednesday/Thursday before its
    weekend; forecasting only the weekend in play left the film without a
    'prior' call until Friday 08Z (The Cat in the Hat / Godzilla Minus Zero,
    markets listed 2026-11-12 00:34Z, audit 2026-11-12)."""
    t = now - timedelta(hours=8)
    friday = t - timedelta(days=(t.weekday() - 4) % 7)
    return [friday.strftime("%Y-%m-%d"), (friday + timedelta(days=7)).strftime("%Y-%m-%d")]


def weekend_rows(entries, shape, stamp, headline_census):
    rows = []
    for e in entries:
        try:
            row = film_forecast(e, shape, census=headline_census)
            shadow = None if headline_census else film_forecast(e, shape, census=True)
        except Exception as exc:
            print(f"  ⚠️  {e['movie']}: forecast failed ({type(exc).__name__}: {exc})")
            continue
        if not row:
            print(f"  {e['movie']} (wk {e['weekend_num']}): no forecast — base weekend dailies unknown")
            continue
        if count_leads(row, shadow):
            print(f"  {e['movie']}: {shadow['days_census']} counted, nothing reported yet — the seat count "
                  f"replaces the pre-weekend ${row['headline_mid_m']:.2f}M")
            row, shadow = shadow, None
        if below_prior_floor(row):
            print(f"  {e['movie']} (wk {e['weekend_num']}): no forecast — it opened under "
                  f"${MIN_PRIOR_OPENING_M:.0f}M (a platform release; the drop cannot see an expansion)")
            continue
        row["logged_at"] = stamp
        rows.append(row)
        print(f"  {row['movie']} (wk {row['weekend_num']}, base {row['base']} ${row['base_m']:.1f}M): "
              f"${row['headline_mid_m']:.2f}M [{row['headline_low_m']:.2f}-{row['headline_high_m']:.2f}] "
              f"stage={row['forecast_stage']} actual={row['days_actual'] or '-'} "
              f"census={row['days_census'] or '-'} {row['day_m']}")
        if shadow and shadow.get("days_census"):
            shadow["logged_at"] = stamp
            shadow["model_version"] = CENSUS_MODEL_VERSION
            rows.append(shadow)
            print(f"    census shadow (not headlined, graded only): ${shadow['headline_mid_m']:.2f}M "
                  f"stage={shadow['forecast_stage']} census={shadow['days_census']} {shadow['day_m']}")
    return rows


if __name__ == "__main__":
    sys.exit(main())
