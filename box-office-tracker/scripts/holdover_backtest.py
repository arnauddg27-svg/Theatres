#!/usr/bin/env python3
"""Fit + backtest the holdover (2nd/3rd weekend) day shape on The Numbers.

holdover_forecast.py turns a known day of a later weekend into the rest of
that weekend through the film's OWN opening days: weekend-N day d is
    opening day d  x  r  x  u_d
where r is the ratio on the latest known day (weekend-N gross / base gross;
the base is the previous weekend when its dailies exist, else the opening
with Friday excluding previews) and u_d is how much better Saturday / Sunday
hold than that day. The constant-ratio guess (u = 1) runs low: an opening Friday
is front-loaded with fans, a 2nd Friday is not. Before any day is known the
prior is opening weekend x the median drop.

For every film in data/historical-comps.csv (opening weekends 2021-2026) this
fetches the daily table, finds the opening Fri-Sun, weekends 2 and 3, and
scores each estimator for the base -> target pairs 1->2, 1->3 and 2->3 leave-one-film-out on the reported 3-day weekend (what
Polymarket resolves on). The fitted medians go to data/holdover-day-shape.json.

    python3 scripts/holdover_backtest.py --write          # fetch, score, write
    python3 scripts/holdover_backtest.py --cache /tmp/hd.json
"""
import argparse
import csv
import json
import math
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
COMPS_CSV = os.path.join(DATA_DIR, "historical-comps.csv")
# Openings around a Christmas that fell on a Friday (1998, 2009, 2015): the
# comps file starts in 2021 and has no such year. Used for the Christmas and
# New Year multipliers only, never for the ordinary shapes.
HOLIDAY_COMPS_CSV = os.path.join(DATA_DIR, "holiday-comps.csv")
OUT_JSON = os.path.join(DATA_DIR, "holdover-day-shape.json")
DAYS = ("Friday", "Saturday", "Sunday")
OPENING_MATCH_TOL = 0.15     # table opening vs the comps file opening


def film_weekends(daily, opening_m=None, friday=None):
    """{1: {day: gross}, 2: {...}, 3: {...}} from a daily table, opening Friday
    excluding previews; None when the opening can't be found or disagrees with
    the comps file by more than OPENING_MATCH_TOL. `friday`: the wide opening's
    Friday when known (a platform release's table starts weeks earlier);
    otherwise the first Friday of the table."""
    if not daily:
        return None
    first = min(daily)
    fri = friday or first + timedelta(days=(4 - first.weekday()) % 7)
    out = {}
    for n in (1, 2, 3):
        f = fri + timedelta(days=7 * (n - 1))
        days = {}
        for i, day in enumerate(DAYS):
            got = daily.get(f + timedelta(days=i))
            if got:
                days[day] = got[1]
        if len(days) == 3:
            out[n] = days
    if 1 not in out:
        return None
    thu = daily.get(fri - timedelta(days=1))
    previews = thu[1] if thu and thu[0] == "P" else 0.0
    out[1]["Friday"] -= previews
    out[1]["previews"] = previews
    total = sum(out[1][d] for d in DAYS) + previews
    if out[1]["Friday"] <= 0 or (opening_m and abs(total / opening_m - 1) > OPENING_MATCH_TOL):
        return None
    return out


# This year's openings, from the live calibration history (reported 3-day
# opening, previews in): historical-comps.csv stops at 2025, so without them
# the holdover fits never saw a 2026 film. Kept out of historical-comps.csv,
# which the opening model reads too. Same floor as the small-film gate.
CALIBRATION_JSON = os.path.join(DATA_DIR, "calibration.json")
RECENT_MIN_OPENING_M = 3.0
METADATA_CSV = os.path.join(DATA_DIR, "movie-metadata.csv")
# Openings historical-comps.csv lacks, for the holdover fits only: the five
# Disney animated Thanksgiving openers of 2021-25 and six school-season
# family films. Without them no family film had been seen on the weekend
# after Thanksgiving, and Hexed wk 2 (Saturday 2.24x its Friday, the comps'
# highest 1.75x) was called $5.29M from Friday for $7.20M (2026-12-07).
EXTRA_COMPS_CSV = os.path.join(DATA_DIR, "holdover-extra-comps.csv")


def extra_comp_rows(path=EXTRA_COMPS_CSV):
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def metadata_audience(path=METADATA_CSV):
    """{movie: audience_type} from movie-metadata.csv (last row wins)."""
    try:
        with open(path, newline="") as f:
            return {r["movie"]: r.get("audience_type", "") for r in csv.DictReader(f) if r.get("movie")}
    except OSError:
        return {}


def recent_rows(path=CALIBRATION_JSON, min_opening_m=RECENT_MIN_OPENING_M):
    """[{movie, release_year, opening_weekend_m}] for the openings in the
    calibration history at or above min_opening_m, one row per film."""
    try:
        with open(path) as f:
            history = json.load(f).get("history") or []
    except (OSError, ValueError):
        return []
    out, seen, audience = [], set(), metadata_audience()
    for e in history:
        try:
            opening = float(e.get("actual_total") or 0)
        except (TypeError, ValueError):
            continue
        key = (e.get("movie"), str(e.get("weekend_of", ""))[:4])
        if not key[0] or not key[1] or opening < min_opening_m or key in seen:
            continue
        seen.add(key)
        out.append({"movie": key[0], "release_year": key[1], "opening_weekend_m": str(opening),
                    "weekend_of": str(e.get("weekend_of")), "audience_type": audience.get(key[0], "")})
    return out


def fetch_all(cache_path=None, log=print, comps_csv=None, extra_rows=None):
    import import_thenumbers_daily as N
    cache = {}
    if cache_path and os.path.exists(cache_path):
        with open(cache_path) as f:
            cache = json.load(f)
    with open(comps_csv or COMPS_CSV, newline="") as f:
        comps = list(csv.DictReader(f))
    have = {(r["movie"], r["release_year"]) for r in comps}
    comps += [r for r in (extra_rows or []) if (r["movie"], r["release_year"]) not in have]
    for r in comps:
        key = f"{r['movie']}|{r['release_year']}"
        if cache.get(key) or (key in cache and not r.get("weekend_of")):
            continue
        try:
            if r.get("weekend_of"):
                daily = N.fetch_daily_table(r["movie"], int(r["release_year"]), weekend_of=r["weekend_of"]) or {}
            else:
                daily = N.fetch_daily_table(r["movie"], int(r["release_year"])) or {}
        except Exception as exc:
            log(f"  {r['movie']}: fetch failed ({type(exc).__name__})")
            daily = {}
        cache[key] = {d.isoformat(): list(v) for d, v in daily.items()}
        time.sleep(0.3)
    if cache_path:
        with open(cache_path, "w") as f:
            json.dump(cache, f)
    films = []
    for r in comps:
        raw = cache.get(f"{r['movie']}|{r['release_year']}") or {}
        daily = {datetime.fromisoformat(d).date(): (v[0], float(v[1])) for d, v in raw.items()}
        try:
            opening_m = float(r.get("opening_weekend_m") or 0) or None
        except ValueError:
            opening_m = None
        friday = datetime.strptime(r["weekend_of"], "%Y-%m-%d").date() if r.get("weekend_of") else None
        w = film_weekends(daily, opening_m, friday=friday)
        if w:
            first = min(daily)
            fri = friday or first + timedelta(days=(4 - first.weekday()) % 7)
            weekdays, early = {}, {}
            for n in (2, 3):
                target = fri + timedelta(days=7 * (n - 1))
                first_two = [daily.get(target - timedelta(days=off)) for off in (4, 3)]      # its Monday, Tuesday
                if all(v and v[1] > 0 for v in first_two):
                    early[n] = sum(v[1] for v in first_two)
                got = {day: daily[target - timedelta(days=off)][1] for day, off in (("Thursday", 1), ("Wednesday", 2))
                       if daily.get(target - timedelta(days=off)) and daily[target - timedelta(days=off)][1] > 0}
                if got:
                    weekdays[n] = got
            films.append({"movie": r["movie"], "year": r["release_year"],
                          "genre": r.get("genre", ""), "audience": r.get("audience_type", ""), "w": w,
                          "opening_friday": fri, "weekdays": weekdays, "early_week": early})
    return films


def _total(days):
    return sum(days[d] for d in DAYS)


def fit(films, n, b=1):
    """Medians over films with weekends b and n: drop (weekend n / weekend b,
    the opening incl. previews), u_sat / u_sun (day ratio over the Friday
    ratio) and v_sun (Sunday ratio over the Saturday ratio)."""
    drop, u_sat, u_sun, v_sun = [], [], [], []
    for f in films:
        w = f["w"]
        if n not in w or b not in w:
            continue
        o, k = w[b], w[n]
        r = {d: k[d] / o[d] for d in DAYS}
        drop.append(_total(k) / (_total(o) + o.get("previews", 0)))
        u_sat.append(r["Saturday"] / r["Friday"])
        u_sun.append(r["Sunday"] / r["Friday"])
        v_sun.append(r["Sunday"] / r["Saturday"])
    if not drop:
        return None
    return {"n_films": len(drop), "drop": statistics.median(drop),
            "u_saturday": statistics.median(u_sat), "u_sunday": statistics.median(u_sun),
            "v_sunday": statistics.median(v_sun)}


def estimates(o, k, p):
    """{stage: estimate of the weekend-n 3-day} from opening days `o`, the
    actual weekend-n days `k` (only the 'known' ones are used per stage) and
    fitted parameters `p` (None = constant ratio)."""
    out = {"prior": (_total(o) + o.get("previews", 0)) * p["drop"]}
    rf = k["Friday"] / o["Friday"]
    u_sat, u_sun = (p["u_saturday"], p["u_sunday"]) if p.get("shape", True) else (1.0, 1.0)
    out["fri_known"] = k["Friday"] + o["Saturday"] * rf * u_sat + o["Sunday"] * rf * u_sun
    rs = k["Saturday"] / o["Saturday"]
    v = p["v_sunday"] if p.get("shape", True) else 1.0
    out["fri_sat_known"] = k["Friday"] + k["Saturday"] + o["Sunday"] * rs * v
    return out


# ─── Thanksgiving weekend ───────────────────────────────────────────────────
# The day shape assumes the base and the target weekend share a weekday
# pattern. Thanksgiving breaks it both ways: its Friday is a holiday, so a
# target weekend's Saturday and Sunday hold far less of the Friday ratio than
# usual, and the weekend after it the reverse. 2026-11-27: Ebenezer $12.9M
# against a market near $8.6M, I Play Rocky $7.5M against $7.0M.
HOLIDAY_KEYS = ("u_saturday", "u_sunday", "v_sunday", "drop")
HOLIDAY_MIN_FILMS = 5


def thanksgiving_friday(year):
    november = [datetime(year, 11, d).date() for d in range(1, 31)]
    return [d for d in november if d.weekday() == 3][3] + timedelta(days=1)


def holiday_role(base_friday, target_friday):
    """'target' when the target weekend is Thanksgiving's, 'base' when the base
    weekend is, else None."""
    if target_friday == thanksgiving_friday(target_friday.year):
        return "target"
    if base_friday == thanksgiving_friday(base_friday.year):
        return "base"
    return None


def _pair_rows(films):
    """One row per film and base -> target pair with its role and raw factors."""
    rows = []
    for f in films:
        w, fri = f["w"], f.get("opening_friday")
        if not fri:
            continue
        for b, n in ((1, 2), (1, 3), (2, 3)):
            if b not in w or n not in w:
                continue
            o, k = w[b], w[n]
            r = {d: k[d] / o[d] for d in DAYS}
            rows.append({"movie": f["movie"], "pair": f"{b}-{n}", "o": o, "k": k,
                         "opened": fri, "early": (f.get("early_week") or {}).get(n),
                         "group": audience_group(f.get("audience")),
                         "role": holiday_role(fri + timedelta(days=7 * (b - 1)), fri + timedelta(days=7 * (n - 1))),
                         "calendar": calendar_key(fri + timedelta(days=7 * (b - 1)), fri + timedelta(days=7 * (n - 1))),
                         "u_saturday": r["Saturday"] / r["Friday"], "u_sunday": r["Sunday"] / r["Friday"],
                         "v_sunday": r["Sunday"] / r["Saturday"],
                         "drop": _total(k) / (_total(o) + o.get("previews", 0))})
    return rows


def _ordinary_medians(rows):
    ordinary = {}
    for pair in ("1-2", "1-3", "2-3"):
        sel = [r for r in rows if r["pair"] == pair and not r["role"] and not r["calendar"]]
        if sel:
            ordinary[pair] = {key: statistics.median(r[key] for r in sel) for key in HOLIDAY_KEYS}
    return ordinary


def _multiplier_fit(sel, ordinary, criterion="pct"):
    """Multipliers on the ordinary pair shape for one group of film-pairs, with
    their leave-one-film-out backtest; None under HOLIDAY_MIN_FILMS films.

    criterion: how the drop multiplier is judged against the ordinary drop.
    "pct" is the mean |% error| (the Thanksgiving fit); "log" the mean
    |log error|, which counts a call at half the truth like one at double it.
    The Christmas fits use "log": a film that held flat is missed by at most
    100% from below, and one collapse (In the Heart of the Sea, x0.35) missed
    from above by 390% outweighed thirteen films that all held."""
    sel = [r for r in sel if r["pair"] in ordinary]
    if len({r["movie"] for r in sel}) < HOLIDAY_MIN_FILMS:
        return None

    def multipliers(exclude=None):
        use = [r for r in sel if r["movie"] != exclude]
        return {key: statistics.median(r[key] / ordinary[r["pair"]][key] for r in use) for key in HOLIDAY_KEYS}

    stages = ("fri_known", "fri_sat_known", "prior")
    ratios = {name: {stage: [] for stage in stages} for name in ("ordinary", "holiday")}      # estimate / truth
    for r in sel:
        o, k, base = r["o"], r["k"], ordinary[r["pair"]]
        m = multipliers(r["movie"])
        total = _total(k)
        for name, shape in (("ordinary", base), ("holiday", {key: base[key] * m[key] for key in HOLIDAY_KEYS})):
            rf, rs = k["Friday"] / o["Friday"], k["Saturday"] / o["Saturday"]
            ratios[name]["fri_known"].append((k["Friday"] + o["Saturday"] * rf * shape["u_saturday"]
                                              + o["Sunday"] * rf * shape["u_sunday"]) / total)
            ratios[name]["fri_sat_known"].append((k["Friday"] + k["Saturday"]
                                                  + o["Sunday"] * rs * shape["v_sunday"]) / total)
            ratios[name]["prior"].append((_total(o) + o.get("previews", 0)) * shape["drop"] / total)
    fitted = multipliers()
    mean = {name: {stage: round(100 * statistics.mean(abs(x - 1) for x in v), 2) for stage, v in by_stage.items()}
            for name, by_stage in ratios.items()}
    log_mean = {name: round(statistics.mean(abs(math.log(x)) for x in by_stage["prior"]), 4)
                for name, by_stage in ratios.items()}
    # A multiplier is kept only where it beat the ordinary shape out of sample.
    kept = (log_mean["holiday"] < log_mean["ordinary"]) if criterion == "log" \
        else (mean["holiday"]["prior"] < mean["ordinary"]["prior"])
    if not kept:
        fitted["drop"] = 1.0
    out = dict({key: round(fitted[key], 4) for key in HOLIDAY_KEYS},
               n_pairs=len(sel), n_films=len({r["movie"] for r in sel}), backtest_mean_abs_pct=mean)
    if criterion == "log":
        used = ratios["holiday" if kept else "ordinary"]["prior"]
        out["prior_mean_abs_log"] = log_mean
        # truth / estimate, leave one film out: the band of the pre-weekend call.
        out["prior_band_q10_q90"] = [round(_quantile([1 / x for x in used], 0.1), 4),
                                     round(_quantile([1 / x for x in used], 0.9), 4)]
    return out


def audience_group(audience_type):
    """'family' for the broad_family audience type, else 'other'. Same split
    as holdover_forecast.audience_group."""
    return "family" if "family" in (audience_type or "") else "other"


def holiday_fit(films):
    """{role: {key: multiplier on the ordinary pair shape, n_films, backtest}}.
    A multiplier is the median, over the films of that role, of the film's
    factor over the ordinary median of its own pair -- so the three pairs can
    be pooled (13 and 7 film-pairs is all the history holds). The backtest
    leaves each film out of the multiplier it is scored with."""
    rows = _pair_rows(films)
    ordinary = _ordinary_medians(rows)
    out = {}
    for role in ("target", "base"):
        sel = [r for r in rows if r["role"] == role]
        fitted = _multiplier_fit(sel, ordinary)
        if fitted:
            # Family films apart: after Thanksgiving a kids' film's Friday is
            # a school day again while its Saturday is not, so it climbs far
            # more than an adult film's (Saturday over the Friday ratio 2.0-2.6
            # for the six Disney / family openers, 1.4-2.0 for the rest).
            # Leave-one-film-out, Friday known, weekend after Thanksgiving:
            # family 15.4% -> 8.8% (11 film-pairs), other films 7.8% -> 8.0%.
            by = {g: _multiplier_fit([r for r in sel if r["group"] == g], ordinary) for g in ("family", "other")}
            by = {g: v for g, v in by.items() if v}
            if by:
                fitted["by_audience"] = by
            out[role] = fitted
    return out


# ─── Christmas and New Year ─────────────────────────────────────────────────
# A weekend whose Friday is Christmas Day or New Year's Day (2026-27, as in
# 2015-16, 2009-10 and 1998-99). The second weekend of a film that opened on
# December 18 holds far above the ordinary drop (Avatar 2009: -2%; The Force
# Awakens: -40% from a record opening), its Friday is a holiday and its
# Saturday and Sunday are not the step up from Friday that they usually are;
# the weekends after give some of it back. One set of multipliers per
# (base weekend, target weekend) kind, on the same ordinary pair shapes.
def calendar_kind(friday):
    """'christmas-fri' / 'newyear-fri' when that Friday is the holiday, else ''."""
    if (friday.month, friday.day) == (12, 25):
        return "christmas-fri"
    if (friday.month, friday.day) == (1, 1):
        return "newyear-fri"
    return ""


def calendar_key(base_friday, target_friday):
    """'ordinary>christmas-fri', 'christmas-fri>newyear-fri', ... or '' when
    neither weekend is one of these holidays."""
    base, target = calendar_kind(base_friday), calendar_kind(target_friday)
    return f"{base or 'ordinary'}>{target or 'ordinary'}" if base or target else ""


def calendar_fit(films, extras):
    """{calendar key: multipliers + backtest} over `films` (the comps) and
    `extras` (data/holiday-comps.csv); the ordinary shapes come from the
    comps alone."""
    ordinary = _ordinary_medians(_pair_rows(films))
    rows = _pair_rows(list(films) + list(extras))
    out = {}
    for key in sorted({r["calendar"] for r in rows if r["calendar"]}):
        sel = [r for r in rows if r["calendar"] == key and not r["role"]]
        fitted = _multiplier_fit(sel, ordinary, criterion="log")
        if not fitted:
            continue
        # The second weekend of a December 18 opening holds at about twice the
        # ordinary drop, a third weekend at 1.3 to 1.9 times: where a pair has
        # the films, it gets its own multipliers.
        by_pair = {pair: _multiplier_fit([r for r in sel if r["pair"] == pair], ordinary, criterion="log")
                   for pair in sorted({r["pair"] for r in sel})}
        fitted["by_pair"] = {pair: got for pair, got in by_pair.items() if got}
        out[key] = fitted
    return out


def early_week_fit(films):
    """{calendar key: {pair: {multiplier, n_films, band_q10_q90, backtest_mean_abs_log}}}:
    the weekend as a multiple of the Monday + Tuesday before it, for weekends
    with Christmas Day or New Year's Day on a Friday (weekday_fit leaves those
    out, and its Wednesday / Thursday are the holiday's own eve).

    The flat drop reads a front-loaded opening like the others: 2026-12-25 it
    had Avengers: Doomsday at $348M after a $91M Monday + Tuesday. Kept only
    where it beats the same films' median drop both leave-one-film-out and
    from earlier years alone (mean |log error|)."""
    def flat(rows):
        return statistics.median(r["drop"] for r in rows)

    def multiple(rows):
        return math.exp(statistics.mean(math.log(_total(r["k"]) / r["early"]) for r in rows))

    out = {}
    rows = [r for r in _pair_rows(films) if r["calendar"] and not r["role"] and r.get("early")]
    for key, pair in sorted({(r["calendar"], r["pair"]) for r in rows}):
        sel = [r for r in rows if (r["calendar"], r["pair"]) == (key, pair)]
        if len({r["movie"] for r in sel}) < HOLIDAY_MIN_FILMS:
            continue
        backtest, ratios = {}, []
        for name, use in (("film_out", lambda t, r: t is not r),
                          ("earlier_years", lambda t, r: t["opened"].year < r["opened"].year)):
            errors = {"drop": [], "early_week": []}
            for r in sel:
                rest = [t for t in sel if use(t, r)]
                if not rest:
                    continue
                truth = _total(r["k"])
                by_drop = (_total(r["o"]) + r["o"].get("previews", 0)) * flat(rest) / truth
                by_week = r["early"] * multiple(rest) / truth
                errors["drop"].append(abs(math.log(by_drop)))
                errors["early_week"].append(abs(math.log(by_week)))
                if name == "film_out":
                    ratios.append(1 / by_week)
            backtest[name] = {k: round(statistics.mean(v), 4) for k, v in errors.items()} if errors["drop"] else None
        if not all(got and got["early_week"] < got["drop"] for got in backtest.values()):
            continue
        out.setdefault(key, {})[pair] = {
            "multiplier": round(multiple(sel), 4), "n_films": len(sel),
            "band_q10_q90": [round(_quantile(ratios, 0.1), 4), round(_quantile(ratios, 0.9), 4)],
            "backtest_mean_abs_log": backtest}
    return out


# ─── The week's own weekdays (holdover_forecast.weekday_forecast) ──────────
WEEKDAY_DAYS = ("Thursday", "Wednesday")
WEEKDAY_MIN_FILMS = 25
WEEKDAY_MIN_GAIN_PCT = 1.0       # a line is kept only if it beats the median drop by this, leave-one-film-out
WEEKDAY_SEASONS = ("all", "school", "summer", "holiday")


def weekday_rows(films, n, b):
    """One row per film with weekends b and n and a weekday before weekend n,
    ordinary weekends only (the holiday multipliers keep their own path)."""
    import holdover_forecast as HF
    rows = []
    for idx, f in enumerate(films):
        w, fri = f["w"], f.get("opening_friday")
        got = (f.get("weekdays") or {}).get(n) or {}
        if not fri or b not in w or n not in w or not got:
            continue
        base_fri, target_fri = fri + timedelta(days=7 * (b - 1)), fri + timedelta(days=7 * (n - 1))
        if holiday_role(base_fri, target_fri) or calendar_key(base_fri, target_fri):
            continue
        rows.append(dict(got, film=idx, friday=target_fri.isoformat(), season=HF.weekday_season(target_fri.isoformat()),
                         base=_total(w[b]) + w[b].get("previews", 0), target=_total(w[n])))
    return rows


def weekday_line(rows, day):
    """Least squares of ln(target / base) on ln(weekday / base), or None."""
    pts = [(math.log(r[day] / r["base"]), math.log(r["target"] / r["base"])) for r in rows if r.get(day)]
    if len(pts) < WEEKDAY_MIN_FILMS:
        return None
    mx, my = statistics.mean(x for x, _ in pts), statistics.mean(y for _, y in pts)
    var = sum((x - mx) ** 2 for x, _ in pts)
    if var <= 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in pts) / var
    return {"a": my - slope * mx, "b": slope, "n": len(pts)}


def weekday_estimate(line, base, weekday):
    return base * math.exp(line["a"] + line["b"] * math.log(weekday / base))


def weekday_fit(films, prior_only=False):
    """{pair: {season: {day: {a, b, n, band_q10_q90, backtest_mean_abs_pct}}}}.
    The band and the backtest are leave-one-film-out (prior_only: from films
    that opened earlier); 'prior' in the backtest is base x the median drop
    of the same other films."""
    out = {}
    for b, n in ((1, 2), (1, 3), (2, 3)):
        rows = weekday_rows(films, n, b)
        by_season = {}
        for season in WEEKDAY_SEASONS:
            sel = rows if season == "all" else [r for r in rows if r["season"] == season]
            for day in WEEKDAY_DAYS:
                line = weekday_line(sel, day)
                if not line:
                    continue
                ratios, errs, prior_errs = [], [], []
                for r in sel:
                    if not r.get(day):
                        continue
                    keep = (lambda x: x["film"] != r["film"] and (not prior_only or x["friday"] < r["friday"]))
                    rest, rest_all = [x for x in sel if keep(x)], [x for x in rows if keep(x)]
                    other = weekday_line(rest, day)
                    if not other or not rest_all:
                        continue
                    est = weekday_estimate(other, r["base"], r[day])
                    ratios.append(r["target"] / est)
                    errs.append(abs(est / r["target"] - 1) * 100)
                    drop = statistics.median(x["target"] / x["base"] for x in rest_all)
                    prior_errs.append(abs(r["base"] * drop / r["target"] - 1) * 100)
                if len(ratios) < WEEKDAY_MIN_FILMS:
                    continue
                if statistics.mean(prior_errs) - statistics.mean(errs) < WEEKDAY_MIN_GAIN_PCT:
                    continue          # no better than the median drop: Wednesday before a 3rd weekend
                by_season.setdefault(season, {})[day] = {
                    "a": round(line["a"], 4), "b": round(line["b"], 4), "n": line["n"],
                    "band_q10_q90": [round(_quantile(ratios, 0.1), 4), round(_quantile(ratios, 0.9), 4)],
                    "backtest_mean_abs_pct": {"weekday": round(statistics.mean(errs), 2),
                                              "prior": round(statistics.mean(prior_errs), 2), "n": len(errs)}}
        if by_season:
            out[f"{b}-{n}"] = by_season
    return out


# Family films against the weekday line, school season. A kids' film sells
# little on a school Thursday and a lot on Saturday, so the pooled line reads
# its weekend low (median truth / line +31% before a 2nd weekend, +34% before
# a 3rd). A multiplier on the line, not a family line of its own: 19-26
# family film-weekends per pair is under WEEKDAY_MIN_FILMS. The line itself
# stays fitted on the comps and this year's openings: adding the extra family
# films to it made it worse for the other films (1->2 school Thursday 16.2% ->
# 16.5% leave-one-film-out, 16.9% -> 17.8% from earlier films).
FAMILY_WEEKDAY_SEASONS = ("school",)
FAMILY_WEEKDAY_MIN_FILMS = 8
FAMILY_WEEKDAY_SHRINK_K = 8


def _family_multiplier(rest, season, day):
    """Median truth / line estimate over the family rows of `rest`, each scored
    on a line fitted without its own film (on the non-extra rows), shrunk toward
    1 with FAMILY_WEEKDAY_SHRINK_K; 1.0 under FAMILY_WEEKDAY_MIN_FILMS."""
    ratios = []
    for x in rest:
        if not x["family"] or x["season"] != season or not x.get(day):
            continue
        line = weekday_line([y for y in rest if y["film"] != x["film"] and y["season"] == season and not y["extra"]], day)
        if line:
            ratios.append(x["target"] / weekday_estimate(line, x["base"], x[day]))
    if len(ratios) < FAMILY_WEEKDAY_MIN_FILMS:
        return 1.0
    return math.exp(math.log(statistics.median(ratios)) * len(ratios) / (len(ratios) + FAMILY_WEEKDAY_SHRINK_K))


def weekday_family_fit(films, weekday, extra_movies=()):
    """Adds 'family_multiplier' (+ its backtest) to the season lines of
    `weekday` where it beat the plain line on the family film-weekends both
    leave-one-film-out and from earlier films only."""
    for b, n in ((1, 2), (2, 3)):
        rows = weekday_rows(films, n, b)
        for r in rows:
            f = films[r["film"]]
            r["family"] = "family" in (f.get("audience") or "")
            r["extra"] = f["movie"] in extra_movies
        for season in FAMILY_WEEKDAY_SEASONS:
            for day in WEEKDAY_DAYS:
                entry = ((weekday.get(f"{b}-{n}") or {}).get(season) or {}).get(day)
                if not entry:
                    continue
                errs = {"LOO": ([], []), "prior_only": ([], [])}
                for r in rows:
                    if not r["family"] or r["season"] != season or not r.get(day):
                        continue
                    for label, prior_only in (("LOO", False), ("prior_only", True)):
                        rest = [x for x in rows if x["film"] != r["film"] and (not prior_only or x["friday"] < r["friday"])]
                        line = weekday_line([x for x in rest if x["season"] == season and not x["extra"]], day)
                        if not line:
                            continue
                        est = weekday_estimate(line, r["base"], r[day])
                        errs[label][0].append(abs(est / r["target"] - 1) * 100)
                        errs[label][1].append(abs(est * _family_multiplier(rest, season, day) / r["target"] - 1) * 100)
                bt = {k: [round(statistics.mean(v[0]), 2), round(statistics.mean(v[1]), 2), len(v[0])]
                      for k, v in errs.items() if v[0]}
                if len(bt) == 2 and all(v[1] < v[0] for v in bt.values()):
                    entry["family_multiplier"] = round(_family_multiplier(rows, season, day), 4)
                    entry["family_backtest_mean_abs_pct"] = bt          # [line, line x multiplier, n]
    return weekday


def print_weekday(fitted, label):
    print(f"\nBefore the weekend, from the week's own weekday ({label}; ordinary weekends):")
    for pair, by_season in fitted.items():
        for season, days in by_season.items():
            for day, got in days.items():
                bt = got["backtest_mean_abs_pct"]
                print(f"  {pair} {season:8s} {day:9s} n={bt['n']:3d}  median drop {bt['prior']:5.1f}%  ->  weekday {bt['weekday']:5.1f}%"
                      f"   (a {got['a']:+.3f}, b {got['b']:.3f}, band {got['band_q10_q90']})")
                if got.get("family_multiplier"):
                    fb = got["family_backtest_mean_abs_pct"]
                    print(f"      family films x{got['family_multiplier']:.3f}: leave-one-film-out {fb['LOO'][0]:.1f}% -> "
                          f"{fb['LOO'][1]:.1f}% (n={fb['LOO'][2]}), earlier films only {fb['prior_only'][0]:.1f}% -> "
                          f"{fb['prior_only'][1]:.1f}% (n={fb['prior_only'][2]})")


def _quantile(xs, q):
    xs = sorted(xs)
    pos = q * (len(xs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def bands(films, n, b=1):
    """{stage: [q10, q90]} of truth / shaped estimate, leave-one-film-out:
    the forecast band is estimate x these."""
    ratios = {}
    for i, f in enumerate(films):
        if n not in f["w"] or b not in f["w"]:
            continue
        p = fit(films[:i] + films[i + 1:], n, b)
        truth = _total(f["w"][n])
        for stage, est in estimates(f["w"][b], f["w"][n], p).items():
            ratios.setdefault(stage, []).append(truth / est)
    return {stage: [round(_quantile(xs, 0.1), 4), round(_quantile(xs, 0.9), 4)]
            for stage, xs in ratios.items()}


def backtest(films, n, b=1):
    """Leave-one-film-out mean |% error| per stage, shaped vs constant ratio."""
    errs = {}
    for i, f in enumerate(films):
        if n not in f["w"] or b not in f["w"]:
            continue
        rest = films[:i] + films[i + 1:]
        p = fit(rest, n, b)
        if not p:
            continue
        truth = _total(f["w"][n])
        for label, params in (("shaped", p), ("constant", dict(p, shape=False))):
            for stage, est in estimates(f["w"][b], f["w"][n], params).items():
                if label == "constant" and stage == "prior":
                    continue
                errs.setdefault(f"{stage}/{label}", []).append(abs(est / truth - 1) * 100)
    return {k: (statistics.mean(v), statistics.median(v), len(v)) for k, v in sorted(errs.items())}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", help="JSON cache of fetched daily tables")
    ap.add_argument("--write", action="store_true", help=f"write {os.path.relpath(OUT_JSON)}")
    ap.add_argument("--write-holiday", action="store_true",
                    help="add or refresh only the holiday multipliers in the file, leaving the fitted shapes")
    ap.add_argument("--write-early-week", action="store_true",
                    help="fit and write only the Christmas / New Year Monday + Tuesday multiples")
    ap.add_argument("--write-weekday", action="store_true",
                    help="add or refresh only the weekday lines in the file, leaving everything else")
    ap.add_argument("--no-recent", action="store_true",
                    help=f"leave out this year's openings from {os.path.relpath(CALIBRATION_JSON)}")
    args = ap.parse_args(argv)
    if args.write_early_week:
        fitted = early_week_fit(fetch_all(args.cache, comps_csv=HOLIDAY_COMPS_CSV))
        print(json.dumps(fitted, indent=1))
        with open(OUT_JSON) as f:
            current = json.load(f)
        current["early_week"] = fitted
        current["early_week_fitted_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(OUT_JSON, "w") as f:
            json.dump(current, f, indent=2)
            f.write("\n")
        return 0
    extra = extra_comp_rows()
    films = fetch_all(args.cache, extra_rows=extra + ([] if args.no_recent else recent_rows()))
    extra_movies = {r["movie"] for r in extra}
    core = [f for f in films if f["movie"] not in extra_movies]
    print(f"holdover backtest: {len(films)} films with a matched opening weekend ({len(films) - len(core)} extra)")
    weekday = weekday_family_fit(films, weekday_fit(core), extra_movies)
    print_weekday(weekday, "leave-one-film-out")
    print_weekday(weekday_fit(core, prior_only=True), "films that opened earlier only")
    if args.write_weekday:
        with open(OUT_JSON) as f:
            current = json.load(f)
        current["weekday"] = weekday
        current["weekday_fitted_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(OUT_JSON, "w") as f:
            json.dump(current, f, indent=2)
            f.write("\n")
        print(f"\nwrote the weekday lines to {OUT_JSON}")
        return 0
    holiday = {"thanksgiving": holiday_fit(films)}
    extras = fetch_all(args.cache, comps_csv=HOLIDAY_COMPS_CSV) if os.path.exists(HOLIDAY_COMPS_CSV) else []
    holiday["calendar"] = calendar_fit(films, extras)
    print(f"\nChristmas / New Year on a Friday: {len(extras)} extra films from {os.path.relpath(HOLIDAY_COMPS_CSV)}")
    for key, fitted in holiday["calendar"].items():
        bt = fitted["backtest_mean_abs_pct"]
        print(f"  {key}: {fitted['n_films']} films, {fitted['n_pairs']} pairs — u_sat {fitted['u_saturday']:.3f}, "
              f"u_sun {fitted['u_sunday']:.3f}, v_sun {fitted['v_sunday']:.3f}, drop {fitted['drop']:.3f}")
        for stage in ("fri_known", "fri_sat_known", "prior"):
            print(f"    {stage:16s} ordinary shape {bt['ordinary'][stage]:5.1f}%   with multipliers {bt['holiday'][stage]:5.1f}%")
        print(f"    prior, mean |log error|: ordinary {fitted['prior_mean_abs_log']['ordinary']:.3f}, "
              f"with multipliers {fitted['prior_mean_abs_log']['holiday']:.3f}; band {fitted['prior_band_q10_q90']}")
        for pair, got in fitted["by_pair"].items():
            b = got["backtest_mean_abs_pct"]
            print(f"    pair {pair} alone ({got['n_films']} films): u_sat {got['u_saturday']:.3f}, u_sun {got['u_sunday']:.3f}, "
                  f"v_sun {got['v_sunday']:.3f}, drop {got['drop']:.3f} — Friday known {b['holiday']['fri_known']:.1f}%, "
                  f"Fri+Sat known {b['holiday']['fri_sat_known']:.1f}%, prior |log| {got['prior_mean_abs_log']['holiday']:.3f} "
                  f"(ordinary {got['prior_mean_abs_log']['ordinary']:.3f}), band {got['prior_band_q10_q90']}")
    for role, fitted in holiday["thanksgiving"].items():
        bt = fitted["backtest_mean_abs_pct"]
        print(f"\nThanksgiving is the {role} weekend: {fitted['n_films']} films, {fitted['n_pairs']} pairs — multipliers "
              f"u_sat {fitted['u_saturday']:.3f}, u_sun {fitted['u_sunday']:.3f}, v_sun {fitted['v_sunday']:.3f}, "
              f"drop {fitted['drop']:.3f}")
        for stage in ("fri_known", "fri_sat_known", "prior"):
            print(f"  {stage:16s} ordinary shape {bt['ordinary'][stage]:5.1f}%   with multipliers {bt['holiday'][stage]:5.1f}%")
        for group, got in (fitted.get("by_audience") or {}).items():
            b = got["backtest_mean_abs_pct"]
            print(f"  {group} films alone ({got['n_films']} films, {got['n_pairs']} pairs): u_sat {got['u_saturday']:.3f}, "
                  f"u_sun {got['u_sunday']:.3f}, v_sun {got['v_sunday']:.3f}, drop {got['drop']:.3f} — "
                  + ", ".join(f"{st} {b['ordinary'][st]:.1f}% -> {b['holiday'][st]:.1f}%"
                              for st in ("fri_known", "fri_sat_known", "prior")))
    if args.write_holiday:
        with open(OUT_JSON) as f:
            current = json.load(f)
        current["holiday"] = holiday
        current["holiday_fitted_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(OUT_JSON, "w") as f:
            json.dump(current, f, indent=2)
            f.write("\n")
        print(f"\nwrote the holiday multipliers to {OUT_JSON}")
        return 0
    out = {"fitted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "scripts/holdover_backtest.py over data/historical-comps.csv, data/holdover-extra-comps.csv "
                     "and this year's openings from data/calibration.json (The Numbers dailies)",
           "weekends": {}, "holiday": holiday, "weekday": weekday,
           "early_week": early_week_fit(extras)}
    for b, n in ((1, 2), (1, 3), (2, 3)):
        p = fit(films, n, b)
        if not p:
            continue
        bt = backtest(films, n, b)
        print(f"\nweekend {b} -> {n}: {p['n_films']} films — median drop {p['drop']:.3f}, "
              f"u_sat {p['u_saturday']:.3f}, u_sun {p['u_sunday']:.3f}, v_sun {p['v_sunday']:.3f}")
        for stage, (mean, med, cnt) in bt.items():
            print(f"  {stage:28s} mean |err| {mean:5.1f}%  median {med:5.1f}%  (n={cnt})")
        p["backtest_mean_abs_pct"] = {k: round(v[0], 2) for k, v in bt.items()}
        p["band_q10_q90"] = bands(films, n, b)
        print(f"  80% band (truth / estimate): {p['band_q10_q90']}")
        out["weekends"][f"{b}-{n}"] = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in p.items()}
    if args.write:
        with open(OUT_JSON, "w") as f:
            json.dump(out, f, indent=2)
            f.write("\n")
        print(f"\nwrote {OUT_JSON}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
