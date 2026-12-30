"""Opening-weekend forecast that does not need AMC.

Why (2026-11-28): AMC's seat maps have been unreadable since 2026-11-19, and
every layer of predict.py's headline starts from AMC rows. The other chains'
counted seats (chain_census.py: Cinemark, Alamo, Harkins, Regal once its gate
passes) only nudged an AMC-based day, so with AMC dark they reached no
forecast at all while the lanes kept collecting.

What this does, per day of the weekend, with the best evidence available:

    reported gross              -> the actual
    played, not yet reported    -> the chains' counted seats
    not played yet              -> the day shape of earlier openings

and, for a Friday whose previews are reported, the film's own pre-sales pace
at those chains (chain_pace.py), averaged with the other Friday reads.

Seat counts are used two ways. Where the day before is already reported, the
count is carried: reported(day-1) x pooled(day) / pooled(day-1) over the same
chains, which cancels the film's own chain mix. That carry is only trusted
when the same chains' count of the reported day lands within CONSISTENCY of
the truth; a lane that lost a day (2026-11-06) fails that test and the day
falls back to the day-shape ratio. Where nothing before it is reported, the
pooled count stands on its national-share estimate.

Backtest (scripts/chain_forecast_backtest.py, openings 2026-09-25..11-20,
AMC left out of the pool, shares from the other weekends): see STAGE_SIGMA.

Nothing here reads a market price or a trade forecast: those are mixed in
afterwards by scripts/ensemble_forecast.py, so the paper-trading edge is
still measured against a number the market did not write.
"""
import csv
import json
import math
import os
import statistics

from datetime import datetime, timedelta, timezone

import chain_census as CC

DATA_DIR = CC.DATA_DIR
DAYS = ("Thursday", "Friday", "Saturday", "Sunday")
POOL = ("CNMK", "ALMO", "HARK")
# The chains' count of a day we already know must land within this band of the
# reported gross before the same chains are trusted for the next day (the
# census overlay's own factor clamp).
CONSISTENCY = (0.6, 1.6)
# A carried day further than this from the day-shape ratio is a data gap, not a film.
CARRY_VS_SHAPE = (0.5, 2.0)
# Log-weight of the carried seat read against the day-shape read on Saturday.
# Swept 2026-11-28 (0.5 / 0.67 / 0.8 / 1.0): 7.4 / 7.1 / 7.0 / 7.0% over all
# 26 films, and seats alone beat the even blend on the 13 films that have the
# carry (3.4% against 3.9%). Friday's reads are averaged with equal weights
# (0.3 / 0.5 / 0.7 / 1.0 on the seat read: flat within half a point).
SATURDAY_CARRY_WEIGHT = 0.75
# Weight of Friday's own seat count among the Friday reads (the others 1
# each). On the 13 openings with a count it misses Friday by 11% alone,
# against 19% for previews x ratio and 26% for the pace. friday-seats stage,
# 25 openings: 16.9 -> 16.6% (median 15.5 -> 13.8), earlier weekends only
# 15.7 -> 15.3%; flat from 2 to 5, worse at 20.
FRIDAY_SEATS_WEIGHT = 2.0
# Sunday from the film's Sunday pre-sales pace (chain_pace.sunday_multiple),
# log-averaged with the day-shape Sunday until Sunday's seats are counted.
# Backtest 2026-12-04 (scripts/chain_forecast_backtest.py, 27 openings, 22
# with the read), Saturday reported: weekend miss 3.2% -> 2.9% leaving one
# weekend out, 3.2% -> 2.6% with the multiple from earlier weekends only;
# flat over 0.15-0.35, worse at 0.5 (alone the read misses Sunday by 27%
# against 9% for the day shape). Other stages unchanged. 0 turns it off.
SUNDAY_PACE_WEIGHT = 0.25
SUNDAY_PACE_CLAMP = (0.5, 2.0)        # the read against the day-shape Sunday; beyond it the bound stands
CARRY_POOL_EXTRA = ()
# A chain's count of the day being carried must hold at least this share of
# the showings it counted the day before: a lane that missed part of the day
# reads low without failing the reference-day test. Saturday and Sunday list
# as many showings as the day before (The Hunger Games: 6,495 / 6,524).
MIN_TARGET_SHOWINGS = 0.85
# ... and nearly all of its theatres. A film plays the same houses on Saturday
# as on Friday, while showings grow about 7%, so one Cinemark shard still out
# at forecast time (1 of 12, 8% of theatres) passes the showings test and
# would read the day 6% low. Theatres catch it: over 110 chain-days the lowest
# day-over-day theatre ratio is 0.96 (Cinemark never under 0.98).
MIN_TARGET_THEATRES = 0.95
# The carry compares each chain's two days per theatre counted. Until
# 2026-12-05 it compared totals and wanted the later day at 0.95 of the
# earlier day's theatres: two failed census slices of 24 (0.92) threw the
# day's count away, and a count short on the EARLIER day passed and
# inflated the carry by the missing share (0.83 of the theatres on Friday
# -> Saturday read 20% high). Coverage of either day down to
# MIN_CARRY_COVERAGE of the other is carried per theatre; showings are
# compared per theatre too, so a day read only through its matinees is
# still refused.
CARRY_PER_THEATRE = True
MIN_CARRY_COVERAGE = 0.6
# For a chain's count standing on its own (no carry), against the most
# theatres the same chain counted on an earlier day of the weekend.
MIN_STANDALONE_THEATRES = 0.85
# Previews folded into a reported Friday are taken from Thursday's seat count,
# never more than this share of that Friday.
MAX_FOLDED_PREVIEWS = 0.5
# A show date counts as played once the last West-coast show has started and
# been read: 10:00 UTC the next morning. Before that the post-show lanes hold
# only the showings that already ended (matinees at 22:30Z), which the pooled
# estimate would read as the whole day.
DAY_COMPLETE_UTC_HOUR = 10
# Alamo and Harkins together sell about 3% of US tickets: too thin to stand
# for the country on their own (Cinemark alone is about 13%).
MIN_POOLED_SHARE = 0.08
# Saturday carried from a reported Friday when Cinemark is missing (its site
# has refused the runners since 2026-12-28): the day-to-day ratio of Alamo and
# Harkins, both needed, averaged evenly with the day shape. 0 turns it off.
# Backtest 2026-12-30, 37 openings with Cinemark taken out, Saturday night:
# weekend miss 10.6 -> 9.3% leaving one weekend out, 10.8 -> 9.9% on earlier
# weekends only (0.75: 9.1 / 10.6%). The same stand-in made Friday worse (18.6
# -> 22.2%) and Sunday worse on earlier weekends (3.1 -> 4.2%): Saturday only.
THIN_SATURDAY_SHARE = 0.015
THIN_SATURDAY_WEIGHT = 0.5
THIN_SATURDAY_SIGMA = 0.10      # n=18, measured 0.086 / 0.099 on earlier weekends (Cinemark's own count: 0.055)
MIN_LIBRARY = 20
MIN_GROUP_N = 8
GROUP_SHRINK_K = 10
# Big previews are front-loaded: the 12 openings with $20M+ previews ran a
# Friday of 1.2-1.7x the previews (two near 2.1) against 2.06 for the
# fan-driven group, whose ratio over-read their Friday by 36% on average
# (Avengers: Doomsday 2026-12-18: $72M previews x 2.06 = a $504M weekend,
# x 1.42 = $390M). Above the knot the
# ratio falls with the previews' size: ratio x (previews / knot) ^ slope, the
# slope fitted through the knot on earlier openings with previews above it
# (about -0.14: $72M previews -> x0.69). Below the knot nothing changes; an
# all-sizes slope helped the big openings and hurt the $1-3M ones (the form
# refuted on 2026-12-05). Friday from true previews, 270 openings, mean |log
# error|, leave-one-out / earlier-only: all 0.259 -> 0.248 / 0.268 -> 0.250;
# previews above $5M 0.203 -> 0.168 / 0.247 -> 0.184; $20M+ 0.310 -> 0.122 /
# 0.398 -> 0.130; the weekend from true previews 21.1 -> 19.8% / 22.6 -> 20.6%
# ($20M+: 30.7 -> 10.3% / 38.7 -> 10.6%). Knots $3M-$15M all win both ways.
# Stage backtest 09-25..12-11: previews-reported 18.9 -> 18.5%, friday-seats
# 17.3 -> 17.0%. 0 switches it off.
PREVIEW_SIZE_KNOT_M = 5.0
PREVIEW_SIZE_MIN_N = 8
# The day shape moves with the school calendar: with school in, Friday is the
# weak day (all openings since 2021: Saturday / Friday 1.24, Sunday / Saturday
# 0.68; summer 1.08 and 0.78), most of all for family films (1.36 against 1.10
# in summer). When the film's audience type has MIN_GROUP_N earlier openings
# in the same season, the group ratio comes from those alone. 2026-12-05, 272
# openings, weekend from the true Thursday and Friday, leave-one-out: 7.2% ->
# 6.9% (family 10.4 -> 8.9, fall 2026 7.9 -> 7.0, summer 6.1 -> 6.0); from
# earlier openings only 7.3 -> 7.0 (family 10.7 -> 9.8, fall 2026 7.9 -> 7.1).
# Splitting the all-film median by season as well was no better (7.0%, fall
# 2026 unchanged at 7.9): this autumn's dramas ran front-loaded.
# Only once Friday is REPORTED. On an estimated Friday the higher school-year
# Saturday compounds that estimate's error (27 openings, season ratios at
# every stage: previews-reported 18.0 -> 18.6%, friday-seats 16.9 -> 17.5%;
# friday-reported 7.8 -> 7.1%, saturday-seats 6.5 -> 5.9%), and Friday /
# previews by season was worse still (19.7% / 18.4%).
SEASON_GROUPS = True

# Evidence stage -> log-sd of (forecast / actual), used for the band only.
# Measured by the stage the forecast itself reports (scratch cover.py over
# the backtest weekends, 2026-12-05), not by the moment of the weekend: the
# old 0.24 / 0.10 / 0.045 for the three seat-count stages came from backtest
# states in which half the films had no count, and the band held 100% of
# the actuals where a count existed. New values carry a margin over the
# measured sd (n is 14-19 and a replay flatters).
STAGE_SIGMA = {
    "thursday-seats": 0.35,        # previews themselves estimated from seats; not backtested as a stage
    "previews-reported": 0.25,     # n=29, measured 0.25, 79% inside the band
    "friday-seats": 0.16,          # n=14, measured 0.14 (0.11 on earlier weekends only); was 0.24
    "friday-reported": 0.11,       # n=40, measured 0.11, 82% inside
    "saturday-seats": 0.055,       # n=14, measured 0.04; was 0.10
    "saturday-reported": 0.05,     # n=35, measured 0.055, 89% inside
    "sunday-seats": 0.025,         # n=19, measured 0.015; was 0.045
}


def _f(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _geo(values):
    values = [v for v in values if v and v > 0]
    if not values:
        return None
    return math.exp(sum(math.log(v) for v in values) / len(values))


# ─── Day shape of earlier openings ──────────────────────────────────────────
def season_of(friday):
    """'summer' (Memorial Day weekend to mid-August), 'holiday' (Thanksgiving
    weekend, 15 December to 2 January), 'school' otherwise; '' without a date."""
    try:
        month, day = int(str(friday)[5:7]), int(str(friday)[8:10])
    except (TypeError, ValueError):
        return ""
    if month in (6, 7) or (month == 8 and day <= 15) or (month == 5 and day >= 22):
        return "summer"
    if (month == 12 and day >= 15) or (month == 1 and day <= 2) or (month == 11 and 22 <= day <= 28):
        return "holiday"
    return "school"


def load_library(comps_path=None, calibration_path=None, metadata=None):
    """[(sort_key, previews, friday, saturday, sunday, audience_type, opening_friday)]
    in $M. Friday excludes previews. Comps (2021+) sort before every tracked
    weekend; opening_friday is '' for a comp without a recorded date."""
    rows = []
    try:
        with open(comps_path or os.path.join(DATA_DIR, "historical-comps.csv"), newline="") as fh:
            for r in csv.DictReader(fh):
                pv = _f(r.get("thursday_preview_m")) or 0.0
                fri, sat, sun = _f(r.get("friday_m")), _f(r.get("saturday_m")), _f(r.get("sunday_m"))
                if fri and sat and sun and fri - pv > 0:      # the comps' Friday includes previews
                    rows.append(("0000-" + str(r.get("release_year") or ""), pv, fri - pv, sat, sun,
                                 (r.get("audience_type") or "").strip(),
                                 (r.get("wiki_opening_friday") or "").strip()))
    except OSError:
        pass
    try:
        with open(calibration_path or os.path.join(DATA_DIR, "calibration.json")) as fh:
            history = json.load(fh).get("history") or []
    except (OSError, ValueError):
        history = []
    if metadata is None:
        try:
            metadata = CC.P.load_movie_metadata()
        except Exception:
            metadata = {}
    for e in history:
        d = e.get("daily_actuals") or {}
        if e.get("non_preview_thursday") or not all(_f(d.get(k)) for k in ("Friday", "Saturday", "Sunday")):
            continue
        meta = CC.P.movie_mapping_get(metadata or {}, e.get("movie") or "", None)
        rows.append((str(e.get("weekend_of") or ""), _f(d.get("Thursday")) or 0.0,
                     _f(d["Friday"]), _f(d["Saturday"]), _f(d["Sunday"]),
                     (getattr(meta, "audience_type", "") or "").strip(),
                     str(e.get("weekend_of") or "")))
    return rows


def _shrunk(rows, group_rows, value, k=GROUP_SHRINK_K):
    """Group median pulled toward the all-film median with k films of weight."""
    overall = statistics.median(value(r) for r in rows)
    if len(group_rows) < MIN_GROUP_N:
        return overall
    n = len(group_rows)
    return (n * statistics.median(value(r) for r in group_rows) + k * overall) / (n + k)


def shape_ratios(weekend_of, library=None, audience_type=None):
    """Median day ratios over openings strictly before `weekend_of`, or None.
    With an audience type that has enough earlier openings, each ratio is that
    group's median shrunk toward the all-film median (a fan-driven opening is
    front-loaded: Friday / previews 1.7 against 2.4 overall)."""
    library = load_library() if library is None else library
    rows = [r for r in library if r[0] < str(weekend_of)]
    if len(rows) < MIN_LIBRARY:
        return None
    group = [r for r in rows if audience_type and r[5] == audience_type]
    with_previews = [r for r in rows if r[1] > 0]
    out = {
        "n": len(rows), "group_n": len(group) if len(group) >= MIN_GROUP_N else 0,
        "group": audience_type if len(group) >= MIN_GROUP_N else "",
        "sat_per_fri": _shrunk(rows, group, lambda r: r[3] / r[2]),
        "sun_per_sat": _shrunk(rows, group, lambda r: r[4] / r[3]),
    }
    if len(with_previews) >= MIN_LIBRARY:
        out["fri_per_previews"] = _shrunk(with_previews, [r for r in group if r[1] > 0], lambda r: r[2] / r[1])
        slope, n = preview_size_slope(with_previews)
        if slope:
            out["preview_size"] = {"knot_m": PREVIEW_SIZE_KNOT_M, "slope": slope, "n": n}
    season = season_of(weekend_of)
    in_season = [r for r in group if len(r) > 6 and season and season_of(r[6]) == season]
    if SEASON_GROUPS and len(in_season) >= MIN_GROUP_N:
        # Used by weekend_forecast() once Friday is reported (see SEASON_GROUPS).
        out["season"] = {
            "group": f"{audience_type}, {season} season", "group_n": len(in_season),
            "sat_per_fri": _shrunk(rows, in_season, lambda r: r[3] / r[2]),
            "sun_per_sat": _shrunk(rows, in_season, lambda r: r[4] / r[3]),
        }
    return out


def preview_size_slope(with_previews, knot=None):
    """(slope, n): how Friday / previews moves with the previews' size above
    the knot, over `with_previews` (library rows with previews). Each opening
    is measured against its own audience type's ratio, the regression runs
    through the knot, and (0.0, n) comes back when the knot is off or fewer
    than PREVIEW_SIZE_MIN_N openings sit above it. Pure."""
    knot = PREVIEW_SIZE_KNOT_M if knot is None else knot
    if not knot or knot <= 0:
        return 0.0, 0
    base, num, den, n = {}, 0.0, 0.0, 0
    for r in with_previews:
        if r[1] < knot or r[2] <= 0:
            continue
        if r[5] not in base:
            base[r[5]] = _shrunk(with_previews, [g for g in with_previews if r[5] and g[5] == r[5]],
                                 lambda g: g[2] / g[1])
        x = math.log(r[1] / knot)
        num += x * (math.log(r[2] / r[1]) - math.log(base[r[5]]))
        den += x * x
        n += 1
    return (num / den if den > 0 and n >= PREVIEW_SIZE_MIN_N else 0.0), n


def friday_per_previews(ratios, previews):
    """The Friday / previews ratio for previews of this size ($M), or None."""
    ratio = (ratios or {}).get("fri_per_previews")
    size = (ratios or {}).get("preview_size")
    if not ratio or not size or not previews or previews <= size["knot_m"]:
        return ratio
    return ratio * (previews / size["knot_m"]) ** size["slope"]


# ─── Seat counts ────────────────────────────────────────────────────────────
def _usable(cells, day, shares, pool):
    return [c for c in pool
            if CC.present(c, (cells or {}).get(c)) and (shares.get(c) or {}).get(day)]


def pooled(cells, day, shares, pool=POOL, chains=None):
    """National $M implied by the pooled chains' counted seats on one day."""
    chains = _usable(cells, day, shares, pool) if chains is None else chains
    den = sum(shares[c][day] for c in chains)
    if not chains or den < MIN_POOLED_SHARE:
        return None, []
    return sum(cells[c]["dollars"] for c in chains) / den / 1e6, list(chains)


def carried(cells_by_day, shares, day, prev, prev_reported, pool=POOL, min_share=None, min_chains=1):
    """reported(prev) x pooled(day) / pooled(prev) over the chains counted on
    both days, or (None, reason) when the counts cannot be trusted.

    With CARRY_PER_THEATRE each chain's two days are compared per theatre
    counted, so a count that is missing some theatres on either day (census
    slices that failed: the slices interleave the pool, so what is missing is
    a random sample) still carries without bias."""
    a, b = cells_by_day.get(day) or {}, cells_by_day.get(prev) or {}
    pool = tuple(pool) + tuple(c for c in CARRY_POOL_EXTRA if c not in pool)
    chains, scale_a, scale_b = [], {}, {}
    for c in _usable(a, day, shares, pool):
        if c not in _usable(b, prev, shares, pool):
            continue
        ta, tb = a[c].get("theatres", 0), b[c].get("theatres", 0)
        sa, sb = a[c].get("showings", 0), b[c].get("showings", 0)
        if a[c].get("listed") and b[c].get("listed"):
            # Already scaled to the listed showings (chain_census.scale_to_listed):
            # nothing to compare per theatre, only enough of each day read.
            if sa < MIN_CARRY_COVERAGE * a[c]["listed"] or sb < MIN_CARRY_COVERAGE * b[c]["listed"]:
                continue
        elif CARRY_PER_THEATRE and ta > 0 and tb > 0:
            most = max(ta, tb)
            if min(ta, tb) < MIN_CARRY_COVERAGE * most or sa / ta < MIN_TARGET_SHOWINGS * sb / tb:
                continue
            if min(ta, tb) < MIN_TARGET_THEATRES * most:
                # A real gap in one day's count. Within MIN_TARGET_THEATRES the two
                # days are the same footprint (a house or two differ) and compare as totals.
                scale_a[c], scale_b[c] = most / ta, most / tb
        elif sa < MIN_TARGET_SHOWINGS * sb or ta < MIN_TARGET_THEATRES * tb:
            continue
        chains.append(c)
    if len(chains) < max(1, min_chains) or not prev_reported or prev_reported <= 0:
        return None, "no chain counted on both days"
    min_share = MIN_POOLED_SHARE if min_share is None else min_share
    den_a, den_b = sum(shares[c][day] for c in chains), sum(shares[c][prev] for c in chains)
    if den_a < min_share or den_b < min_share:
        return None, "no chain counted on both days"
    now = sum(a[c]["dollars"] * scale_a.get(c, 1.0) for c in chains) / den_a / 1e6
    before = sum(b[c]["dollars"] * scale_b.get(c, 1.0) for c in chains) / den_b / 1e6
    if not now or not before:
        return None, "no chain counted on both days"
    check = before / prev_reported
    if not CONSISTENCY[0] <= check <= CONSISTENCY[1]:
        return None, (f"{prev} seat count is {check:.2f}x its reported gross "
                      f"(outside {CONSISTENCY[0]:g}-{CONSISTENCY[1]:g}): lane gap")
    partial = [c for c in chains if abs(scale_a.get(c, 1.0) - scale_b.get(c, 1.0)) > 0.05]
    return prev_reported * now / before, "+".join(chains) + (" (per theatre: " + "+".join(partial) + " partly read)" if partial else "")


# ─── The forecast ───────────────────────────────────────────────────────────
def complete_cells(cells_by_day, floor=None):
    """cells_by_day without the chain cells that hold far fewer theatres than
    the same chain counted on an earlier day of the weekend. A film keeps its
    houses from Thursday to Sunday, so such a cell is a lane that read part of
    the day: Regal on Saturday 2026-11-21 had 13 theatres against 398 on
    Friday, still passed the census's own "present" test and halved the
    pooled Saturday of The Hunger Games."""
    out, most = {}, {}
    for day in DAYS:
        kept = {}
        for chain, cell in (cells_by_day.get(day) or {}).items():
            theatres = cell.get("theatres", 0)
            if cell.get("listed") or theatres >= (MIN_STANDALONE_THEATRES if floor is None else floor) * most.get(chain, 0):
                kept[chain] = cell          # a cell scaled to its listed showings does not need the theatre test
            most[chain] = max(most.get(chain, 0), theatres)
        if kept:
            out[day] = kept
    return out


def weekend_forecast(reported, cells_by_day, shares, ratios, pool=POOL, pace_friday=None,
                     pace_sunday=None):
    """{mid_m, low_m, high_m, stage, days, basis} or None when no day is
    reported or counted (pre-release: not this module's stage).

    reported: {day: $M}; a Friday reported without a Thursday row holds its
    previews. cells_by_day: {day: {chain: cell}} from chain_census.
    pace_friday: chain_pace.friday_estimate() -- Friday from the film's own
    pre-sales pace, averaged with the other Friday reads.
    pace_sunday: chain_pace.sunday_multiple() -- Sunday / Saturday from the
    film's Sunday pre-sales pace, weighed into a Sunday that still rests on
    the day shape. Never into a reported Sunday, and not once any chain has
    counted Sunday's seats (Monday on: the carry decides, or the shape)."""
    reported = {d: v for d, v in ((d, _f((reported or {}).get(d))) for d in DAYS) if v is not None and v >= 0}
    # A day read on its own needs nearly all of its theatres; the carry
    # compares per theatre and takes a count down to MIN_CARRY_COVERAGE.
    carry_cells = complete_cells(cells_by_day or {}, floor=MIN_CARRY_COVERAGE if CARRY_PER_THEATRE else None)
    cells_by_day = complete_cells(cells_by_day or {})
    shares = shares or {}
    if not ratios:
        return None
    seats = {d: pooled(cells_by_day.get(d), d, shares, pool) for d in DAYS}
    if not reported and not any(v for v, _ in seats.values()):
        return None
    days, stage, thin_sigma = {}, None, 0.0

    # Thursday previews
    if "Thursday" in reported:
        days["Thursday"] = (reported["Thursday"], "reported")
    elif "Friday" in reported:
        days["Thursday"] = (0.0, "inside Friday")
    elif seats["Thursday"][0]:
        days["Thursday"] = (seats["Thursday"][0], "seats " + "+".join(seats["Thursday"][1]))
    previews = days.get("Thursday", (None,))[0]

    # Friday
    if "Friday" in reported:
        days["Friday"] = (reported["Friday"], "reported")
        stage = "friday-reported"
        friday = reported["Friday"]
        if "Thursday" not in reported and seats["Thursday"][0]:
            # The reported Friday holds the previews the chains counted on
            # Thursday. Projected as a clean Friday it over-reads the rest of
            # the weekend, more so as days arrive (I Play Rocky 2026-11-20:
            # $9.5M before the Friday report, $11.1M after it, $11.8M with
            # Saturday's seats; actual $9.3M).
            folded = min(seats["Thursday"][0], MAX_FOLDED_PREVIEWS * friday)
            friday -= folded
            days["Thursday"] = (0.0, f"inside Friday, about ${folded:.2f}M by Thursday's seats")
    else:
        candidates, how = [], []
        count, chains = seats["Friday"]
        if count:
            thu_count = seats["Thursday"][0]
            thu = reported.get("Thursday")
            if thu and thu_count and CONSISTENCY[0] <= thu_count / thu <= CONSISTENCY[1]:
                # Half the film's Thursday chain skew carries to Friday: the
                # preview crowd is not the Friday crowd (full carry was worse).
                count *= math.sqrt(thu / thu_count)
                how.append("seats " + "+".join(chains) + " half-corrected by Thursday")
            else:
                how.append("seats " + "+".join(chains))
            candidates.append(count)
            stage = "friday-seats"
        if previews and previews > 0 and ratios.get("fri_per_previews"):
            per_previews = friday_per_previews(ratios, previews)
            candidates.append(previews * per_previews)
            how.append(f"previews x{per_previews:.2f}")
            stage = stage or ("previews-reported" if "Thursday" in reported else "thursday-seats")
        if pace_friday and pace_friday.get("friday_m") and reported.get("Thursday"):
            candidates.append(pace_friday["friday_m"])
            how.append(f"pre-sales pace {pace_friday.get('chains', '')}")
        if not candidates and reported.get("Saturday"):
            candidates.append(reported["Saturday"] / ratios["sat_per_fri"])
            how.append(f"Saturday / {ratios['sat_per_fri']:.2f}")
            stage = "previews-reported"
        friday = _geo(candidates)             # equal log-weights (swept: flat)
        if count and FRIDAY_SEATS_WEIGHT != 1 and len(candidates) > 1:
            # candidates[0] is the seat count of Friday itself.
            others = _geo(candidates[1:])
            friday = math.exp((FRIDAY_SEATS_WEIGHT * math.log(candidates[0]) + (len(candidates) - 1) * math.log(others))
                              / (FRIDAY_SEATS_WEIGHT + len(candidates) - 1))
        if not friday:
            return None
        days["Friday"] = (friday, " and ".join(how))

    # Saturday. `friday` is the Friday without previews: the base of every ratio.
    if "Friday" in reported and ratios.get("season"):
        ratios = {**ratios, **ratios["season"]}
    shape_sat = friday * ratios["sat_per_fri"]
    if "Saturday" in reported:
        days["Saturday"] = (reported["Saturday"], "reported")
        if "Friday" in reported:              # a reported Saturday does not firm up an estimated Friday
            stage = "saturday-reported"
    else:
        value, how = shape_sat, f"Friday x{ratios['sat_per_fri']:.2f}"
        if "Friday" in reported:
            weight, sigma_floor = SATURDAY_CARRY_WEIGHT, 0.0
            est, note = carried(carry_cells, shares, "Saturday", "Friday", friday, pool)
            if not est and THIN_SATURDAY_WEIGHT > 0 and not any(
                    CC.present("CNMK", (carry_cells.get(d) or {}).get("CNMK")) for d in ("Friday", "Saturday")):
                weight, sigma_floor = THIN_SATURDAY_WEIGHT, THIN_SATURDAY_SIGMA
                est, note = carried(carry_cells, shares, "Saturday", "Friday", friday, ("ALMO", "HARK"),
                                    THIN_SATURDAY_SHARE, 2)
            if est and CARRY_VS_SHAPE[0] <= est / shape_sat <= CARRY_VS_SHAPE[1]:
                value = math.exp(weight * math.log(est) + (1 - weight) * math.log(shape_sat))
                how = f"seats {note} carried from Friday, averaged with {how}"
                stage, thin_sigma = "saturday-seats", sigma_floor
        elif seats["Saturday"][0] and stage == "friday-seats":
            value = math.sqrt(seats["Saturday"][0] * shape_sat)
            how = "seats " + "+".join(seats["Saturday"][1]) + f", averaged with {how}"
        days["Saturday"] = (value, how)
    saturday = days["Saturday"][0]

    # Sunday
    shape_sun = saturday * ratios["sun_per_sat"]
    if "Sunday" in reported:
        days["Sunday"] = (reported["Sunday"], "reported")
        stage = "complete" if {"Friday", "Saturday"} <= set(reported) else stage
    else:
        value, how = shape_sun, f"Saturday x{ratios['sun_per_sat']:.2f}"
        counted = False
        if "Saturday" in reported:
            est, note = carried(carry_cells, shares, "Sunday", "Saturday", reported["Saturday"], pool)
            if est and CARRY_VS_SHAPE[0] <= est / shape_sun <= CARRY_VS_SHAPE[1]:
                value, how, counted = est, f"seats {note} carried from Saturday", True
                if "Friday" in reported:
                    stage = "sunday-seats"
        multiple = _f((pace_sunday or {}).get("multiple"))
        if (not counted and not cells_by_day.get("Sunday") and multiple and multiple > 0
                and SUNDAY_PACE_WEIGHT > 0 and shape_sun > 0):
            # Held within SUNDAY_PACE_CLAMP of the day shape, not dropped: the
            # far reads point the right way (Drummer Boy, a faith film, x2.05).
            vs_shape = min(max(multiple / ratios["sun_per_sat"], SUNDAY_PACE_CLAMP[0]), SUNDAY_PACE_CLAMP[1])
            value = shape_sun * vs_shape ** SUNDAY_PACE_WEIGHT
            how += f", weighed with Sunday pre-sales pace {pace_sunday.get('chains', '')}".rstrip()
        days["Sunday"] = (value, how)

    mid = sum(v for v, _ in days.values())
    known = sum(v for d, (v, how) in days.items() if how == "reported" or how.startswith("inside Friday"))
    sigma = STAGE_SIGMA.get(stage, 0.30)
    if stage == "saturday-seats":
        sigma = max(sigma, thin_sigma)
    # The stage sd is on the weekend total; reported dollars are a floor.
    low = max(known, mid * math.exp(-1.2816 * sigma))
    high = max(mid, mid * math.exp(1.2816 * sigma)) if mid > known else mid
    basis = "; ".join(f"{d[:3]} ${v:.2f}M ({how})" for d, (v, how) in days.items())
    return {"mid_m": mid, "low_m": low, "high_m": high, "stage": stage or "previews-reported",
            "days": {d: {"value_m": v, "how": how} for d, (v, how) in days.items()},
            "reported_m": known, "basis": basis, "library_n": ratios.get("n"),
            "shape_group": ratios.get("group") or "", "shape_group_n": ratios.get("group_n") or 0}


def cells_for_movie(movie, weekend_of, chain_data=None, through_date=None):
    """{day: {chain: cell}} for the film's played dates."""
    chain_data = CC.dollars_for(weekend_of, through_date) if chain_data is None else chain_data
    by_date = CC.P.movie_mapping_get(chain_data or {}, movie, None) or {}
    dates = CC.weekend_dates(weekend_of)
    return {dates[date]: cells for date, cells in by_date.items()
            if date in dates and not (through_date and date > through_date)}


def last_complete_date(now=None):
    """Latest show date whose seat counts are final (see DAY_COMPLETE_UTC_HOUR)."""
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(hours=DAY_COMPLETE_UTC_HOUR) - timedelta(days=1)).date().isoformat()


def for_movie(movie, weekend_of, reported, chain_data=None, through_date=None, library=None,
              audience_type=None, now=None):
    """Live entry point: shares from weekends strictly before this one. Seat
    counts of a day still in progress are left out (a dated replay passes
    `through_date` and keeps every date up to it)."""
    if not weekend_of or weekend_of < CC.CENSUS_FROM:
        return None
    through_date = through_date or last_complete_date(now)
    ratios = shape_ratios(weekend_of, library, audience_type)
    cells = cells_for_movie(movie, weekend_of, chain_data, through_date)
    shares = CC.shares_for(weekend_of, exclude_movie=movie) if cells else {}
    pool = POOL + (("REGL",) if cells and CC.regal_pool_ok(weekend_of) else ())
    forecast = weekend_forecast(reported, cells, shares, ratios, pool=pool,
                                pace_friday=pace_for_movie(movie, weekend_of, reported),
                                pace_sunday=sunday_pace_for_movie(movie, weekend_of, reported, through_date))
    if forecast:
        # Each chain's own national read per counted day, for chain-census-log.csv.
        usable = complete_cells(cells)
        forecast["chain_reads"] = {day: CC.estimates(usable[day], day, shares, pooled=pool)
                                   for day in DAYS if usable.get(day)}
    return forecast


_PACE_CACHE = {}


def pace_for_movie(movie, weekend_of, reported):
    """chain_pace.friday_estimate() for a film whose previews are reported and
    whose Friday is not, or None. Never raises: the pace read is an extra."""
    reported = reported or {}
    previews = _f(reported.get("Thursday"))
    if not previews or _f(reported.get("Friday")) is not None:
        return None
    try:
        import chain_pace
        import chain_presales
        if "inputs" not in _PACE_CACHE:
            _PACE_CACHE["inputs"] = (chain_pace.load_table(), CC.reported_daily(),
                                     set(chain_presales.load_actuals()))
        table, history, openers = _PACE_CACHE["inputs"]
        return chain_pace.friday_estimate(movie, weekend_of, previews, table, history, openers)
    except Exception:
        return None


def sunday_pace_for_movie(movie, weekend_of, reported, through_date=None):
    """chain_pace.sunday_multiple() for a film whose Sunday is not reported,
    or None. The table row is cut at Sunday 10:00 UTC, so a dated replay of
    an earlier moment (`through_date` before Saturday) does not see it.
    Never raises: the pace read is an extra."""
    if _f((reported or {}).get("Sunday")) is not None:
        return None
    try:
        saturday = CC.weekend_dates(weekend_of)
        saturday = next((date for date, day in saturday.items() if day == "Saturday"), None)
        if through_date and saturday and through_date < saturday:
            return None
        import chain_pace
        import chain_presales
        if "sunday" not in _PACE_CACHE:
            _PACE_CACHE["sunday"] = (chain_pace.load_table(chain_pace.SUNDAY_TABLE_CSV), CC.reported_daily(),
                                     set(chain_presales.load_actuals()))
        table, history, openers = _PACE_CACHE["sunday"]
        return chain_pace.sunday_multiple(movie, weekend_of, table, history, openers)
    except Exception:
        return None
