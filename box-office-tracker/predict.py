#!/usr/bin/env python3
"""
Opening Weekend Box Office Predictor
=====================================
Predicts North American opening-weekend gross from AMC seat occupancy data.
Polymarket odds are parsed for market context only, not forecast math.

Pipeline:
  A. Per-theatre daily revenue (occupancy × seats × showings × price)
  B. Sum all AMC theatres
  C. AMC → total domestic (÷ market share)
  D. Partial days → full weekend (day weights)
  E. Polymarket expected value (bracket parsing)
  F. Model prediction (seat + historical comps)
  G. Polymarket market context, excluded from model calculations

Usage:
    python3 predict.py                              # All movies this weekend
    python3 predict.py --movie "Project Hail Mary"  # Single movie
    python3 predict.py --actual "Movie Name" 125.3  # Record actual result
    python3 predict.py --history                    # Past predictions vs actuals
    python3 predict.py --verbose                    # Full calculation breakdown
"""

import glob
import theatre_weights
from forecast_windows import market_frame, opened_before_friday, window_profile
import midweek_opening
import gzip
import json, csv, os, sys, re, statistics
import contextlib
import copy
import functools
import seat_regression
import holdover
import small_film_gate
from actuals_quality import (independent_daily_actuals, independent_daily_override,
                             model_window_actual)
from forecast_evaluation import select_forecast_checkpoints, utc_timestamp
from stage_forecasting import daily_evidence_candidate, forecast_stage, weekend_reported
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import exp, log, sqrt
from calibration_freeze import (calibration_has_weekend,
                                load_calibration_freeze,
                                save_calibration_freeze)
from historical_comps import (NATIONAL_FOOTPRINT_EXPONENT,
                              NATIONAL_FOOTPRINT_MAX_FACTOR,
                              NATIONAL_FOOTPRINT_MIN_FACTOR,
                              NATIONAL_WIDE_RELEASE_BASELINE_THEATRES,
                              TargetMetadata,
                              estimate_from_prediction,
                              estimate_opening_weekend_from_thursday,
                              load_historical_comps,
                              load_movie_metadata,
                              metadata_for_movie,
                              release_footprint_factor,
                              release_scale_for_item)
from model_calibration import (MIN_DAILY_CALIBRATION_COVERAGE,
                               SNAPSHOT_LEAD_BUCKETS,
                               excluded_calibration_days,
                               sanitize_calibration, recalibrate_scale_factor,
                               recalibrate_day_scale_factors,
                               recalibrate_snapshot_day_scale_factors,
                               recalibrate_snapshot_lead_scale_factors,
                               snapshot_calibration_actual_for_day,
                               snapshot_calibration_support)

# ── Paths ────────────────────────────────────────────────────────────────────
DATA_DIR            = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SEAT_CSV            = os.path.join(DATA_DIR, "seat-counts.csv")
SEAT_ARCHIVE_DIR    = os.path.join(DATA_DIR, "seat-archive")
PRE_RESERVATION_CSV = os.path.join(DATA_DIR, "pre-reservation-snapshots.csv")
PRE_RESERVATION_ARCHIVE_DIR = os.path.join(DATA_DIR, "pre-reservation-archive")
DAILY_ACTUALS_CSV   = os.path.join(DATA_DIR, "daily-actual-overrides.csv")
POLY_CSV            = os.path.join(DATA_DIR, "polymarket-markets.csv")
SOCIAL_SIGNALS_CSV  = os.path.join(DATA_DIR, "social-signals.csv")
REVIEWS_CSV         = os.path.join(DATA_DIR, "reviews.csv")
SHOWTIME_LINKS_JSON = os.path.join(DATA_DIR, "showtime-links.json")
CALIBRATION_JSON    = os.path.join(DATA_DIR, "calibration.json")
THEATRE_COUNTS_JSON = os.path.join(DATA_DIR, "theatre-counts.json")
THEATRES_JSON       = os.path.join(DATA_DIR, "theatres-all.json")
THEATRES_EXPANSION_JSON = os.path.join(DATA_DIR, "theatres-expansion.json")

# ── Default Constants ────────────────────────────────────────────────────────
DEFAULT_AMC_MARKET_SHARE = 0.25
CORE_COHORT = "core"
EXPANSION_COHORT = "expansion"
DEFAULT_MODEL_COHORTS = (CORE_COHORT, EXPANSION_COHORT)
# Mountain-time theatres are collected from 2026-09-26 but are NOT a default
# model cohort until a backtest shows the panel change is neutral. Known, so
# model_allows_theatre excludes them instead of passing them as unknown names.
MOUNTAIN_COHORT = "mountain"
KNOWN_THEATRE_COHORTS = {CORE_COHORT, EXPANSION_COHORT, MOUNTAIN_COHORT}
MODEL_TIMEZONE_GROUPS = ("ET", "CT", "PT")
URL_SHOWTIME_IDENTITY_VALUES = {"url", "seat-map", "seat_map", "amc_url", "amc-url"}
LOCAL_THURSDAY_SHARE_PRIOR_SAMPLES = 8.0
MAX_LOCAL_THURSDAY_SHARE_WEIGHT = 0.50
MODEL_VERSION = "seat-regression-v31-evidence-integrity"
# Feed snapshot per-day estimates into the production weekend assembly so the
# forecast runs the shape the LOO/bake-off/conformal band are fitted on
# (apply_regression_snapshot_weekend). OFF after adversarial testing
# 2026-08-31: (a) at the live Thu/Fri stage the final is served by the
# complete-snapshot exception path in select_regression_prediction, so the
# wiring changes nothing where it was meant to help; (b) on full-observation
# replays the fitted snap_coef — trained mostly on walk-up films whose
# snapshots under-read — INFLATES accurate snapshot reads (The Dog Stars
# 2026-08-28: 14.3 -> 17.9 vs actual 8.0), and Wednesday's calibrate would
# record that inflated number as the training baseline. The +5pt LOO
# improvement (18.31% vs 23.65%) conflates partial-day and full-day cases;
# do NOT enable without a split-case backtest that separates them.
REGRESSION_USE_SNAPSHOT_DAYS = False
COMPS_IN_FORECAST = False
SNAPSHOT_LAYER_MAX_WEIGHT = 0.70
DYNAMIC_AMC_SHARE_MAX_WEIGHT = 0.85
DYNAMIC_AMC_SHARE_MIN_SHARE = 0.10
DYNAMIC_AMC_SHARE_MAX_SHARE = 0.50
RESIDUAL_REGRESSION_MIN_OBS = 2
RESIDUAL_REGRESSION_PRIOR_WEIGHT = 6.0
RESIDUAL_REGRESSION_MAX_STRENGTH = 0.35
RESIDUAL_REGRESSION_RATIO_MIN = 0.60
RESIDUAL_REGRESSION_RATIO_MAX = 1.60
RESIDUAL_REGRESSION_FACTOR_MIN = 0.85
RESIDUAL_REGRESSION_FACTOR_MAX = 1.15
RESIDUAL_SAME_MODEL_VERSION_WEIGHT = 1.0
RESIDUAL_DIFFERENT_MODEL_VERSION_WEIGHT = 0.60
RESIDUAL_LEGACY_MODEL_VERSION_WEIGHT = 0.35
RESIDUAL_METADATA_MIN_WEIGHT = 0.55
RESIDUAL_METADATA_MAX_WEIGHT = 1.15
RESIDUAL_FOOTPRINT_MIN_WEIGHT = 0.65
RESIDUAL_FOOTPRINT_MAX_WEIGHT = 1.10
RESIDUAL_METADATA_COMBINED_MIN_WEIGHT = 0.45
RESIDUAL_METADATA_COMBINED_MAX_WEIGHT = 1.20
EMPIRICAL_DAILY_REGRESSION_MIN_EXAMPLES = 5
EMPIRICAL_SNAPSHOT_REGRESSION_MIN_EXAMPLES = 4
EMPIRICAL_DAILY_REGRESSION_PRIOR_WEIGHT = 5.0
EMPIRICAL_SNAPSHOT_REGRESSION_PRIOR_WEIGHT = 4.0
EMPIRICAL_DAILY_REGRESSION_MAX_STRENGTH = 0.55
EMPIRICAL_SNAPSHOT_REGRESSION_MAX_STRENGTH = 0.65
EMPIRICAL_DAILY_FACTOR_MIN = 0.70
EMPIRICAL_DAILY_FACTOR_MAX = 1.55
EMPIRICAL_SNAPSHOT_FACTOR_MIN = 0.55
EMPIRICAL_SNAPSHOT_FACTOR_MAX = 1.80
EMPIRICAL_DAILY_TRAINING_MIN_COVERAGE = 0.45
EMPIRICAL_SNAPSHOT_TRAINING_MIN_COVERAGE = 0.20
INFERRED_METADATA_MAX_COMP_WEIGHT = 0.70
INFERRED_METADATA_DISAGREE_MAX_COMP_WEIGHT = 0.85
MODEL_DISAGREEMENT_MEDIUM_RATIO = 1.25
MODEL_DISAGREEMENT_HIGH_RATIO = 1.55
MODEL_DISAGREEMENT_SPARSE_QUALITY = 0.35
MODEL_DISAGREEMENT_SNAPSHOT_MEDIUM_MULTIPLIER = 0.80
MODEL_DISAGREEMENT_SNAPSHOT_HIGH_MULTIPLIER = 0.65
PREVIEW_SEAT_RESIDUAL_MIN_OBS = 1
PREVIEW_SEAT_RESIDUAL_PRIOR_WEIGHT = 4.0
PREVIEW_SEAT_RESIDUAL_MAX_STRENGTH = 0.60
PREVIEW_SEAT_RESIDUAL_RATIO_MIN = 0.70
PREVIEW_SEAT_RESIDUAL_RATIO_MAX = 1.80
PREVIEW_SEAT_RESIDUAL_FACTOR_MIN = 0.85
PREVIEW_SEAT_RESIDUAL_FACTOR_MAX = 1.45
SOCIAL_LAYER_MAX_ADJUSTMENT = 0.08
SOCIAL_LAYER_SENTIMENT_WEIGHT = 0.03
SOCIAL_LAYER_BUZZ_WEIGHT = 0.05
SOCIAL_LAYER_MIN_QUALITY_FOR_ADJUSTMENT = 0.05
SNAPSHOT_MAX_SLICE_AGE_HOURS = float(os.environ.get("SNAPSHOT_MAX_SLICE_AGE_HOURS") or 8)
# Which snapshot rows stand for a show date (latest_snapshot_window_rows).
# "date" (default): each theatre's newest run, stale against the show date's
# newest row anywhere — the rule the model is fitted and graded on.
# "rescue": the same, except that a zone it leaves with under
# SNAPSHOT_ZONE_RESCUE_RATIO of the showtimes the zone's own last full reads
# hold is taken from those reads. It is used ONLY as the outage fallback, when
# the date rule yields no forecast at all (SNAPSHOT_OUTAGE_FALLBACK): as the
# default it moved 45 of 147 backtest forecasts and cost 1.4 points of MAPE on
# the weekends since September (18.96% -> 20.36%, n=73).
# "zone": the zone rule everywhere (research).
# Under the zone rule a theatre visit that read under SNAPSHOT_SPARSE_VISIT_RATIO
# of the showtimes its last full visit still had ahead is a walled read and is
# skipped (0 turns that off), a theatre is stale against its zone's median read
# time, and a zone more than SNAPSHOT_MAX_ZONE_LAG_HOURS behind the show date's
# newest row is dropped.
SNAPSHOT_ZONE_REFERENCE = (os.environ.get("SNAPSHOT_ZONE_REFERENCE") or "date").strip().lower()
SNAPSHOT_SPARSE_VISIT_RATIO = float(os.environ.get("SNAPSHOT_SPARSE_VISIT_RATIO") or 0.5)
SNAPSHOT_MAX_ZONE_LAG_HOURS = float(os.environ.get("SNAPSHOT_MAX_ZONE_LAG_HOURS") or 48)
SNAPSHOT_ZONE_RESCUE_RATIO = float(os.environ.get("SNAPSHOT_ZONE_RESCUE_RATIO") or 0.5)
SNAPSHOT_OUTAGE_FALLBACK = (os.environ.get("SNAPSHOT_OUTAGE_FALLBACK") or "1").strip() != "0"
# The fallback also replaces a forecast that exists but stands on walled reads:
# this share of the theatres the date rule keeps for a show date have a walled
# visit as their newest. 11-19 22:30Z: 33% (62 of 186). The 11-19 night wave,
# which the model forecast as usual, stays under it.
SNAPSHOT_OUTAGE_WALLED_SHARE = float(os.environ.get("SNAPSHOT_OUTAGE_WALLED_SHARE") or 0.25)
_SNAPSHOT_ZONE_OVERRIDE = []          # innermost snapshot_zone_mode() wins
# Era boundary sits between the last legacy weekend's show dates (<= 2026-07-13)
# and the first measured-era weekend's PREVIEW date (2026-07-16): the min
# snapshot show-date is compared, so the cutoff must precede Thursday previews.
SNAPSHOT_MEASURED_NORM_FROM = "2026-07-14"  # measured subset-expansion era start
SNAPSHOT_SAME_WEEK_SCALE_MIN = 0.50
SNAPSHOT_SAME_WEEK_SCALE_MAX = 3.00
SNAPSHOT_ACTUAL_RESIDUAL_SCALE_MIN = 0.70
SNAPSHOT_ACTUAL_RESIDUAL_SCALE_MAX = 1.65
SNAPSHOT_ACTUAL_RESIDUAL_MAX_WEIGHT = 0.90
# A show's freshest pre-sale read is used only when it was taken at most this
# long before the showtime. 96h until 2026-11-10; then 7 days
# (scripts/early_presales_backtest.py: every graded opening since 2026-09-18
# replayed as of noon ET Mon-Thu, frozen calibrations, no seat days). On the 19
# films that opened above $3M: the 4-day window cannot forecast before
# Wednesday (7 films, 36.3% MAE); the 7-day window forecasts 12 films on
# Tuesday at 25.2% MAE (median 18.9%) and 15 on Wednesday at 27.6%, against
# 27.5% for Thursday's call; same film-checkpoints 30.2 -> 28.9% (closer 7,
# same 12, worse 5). Reads beyond 96h take the fitted pickup table's gt_96h
# multiplier. The lead-BUCKET boundary below stays at 96h.
SNAPSHOT_MAX_LEAD_MINUTES = float(os.environ.get("SNAPSHOT_MAX_LEAD_HOURS") or 168) * 60
SNAPSHOT_MULTI_DAY_LEAD_MINUTES = 96 * 60
SNAPSHOT_DAY_SHAPE_MAX_SIGNAL_WEIGHT = 0.65
SNAPSHOT_FRONTLOAD_MAX_PRIOR_SHIFT = 0.35
SNAPSHOT_FRONTLOAD_MIN_CONFIDENCE = 0.10
SNAPSHOT_SUPPORT_PRIOR_WEIGHT = 2.0
SNAPSHOT_UNTRAINED_DAY_SUPPORT_FLOOR = 0.20
SNAPSHOT_UNTRAINED_LEAD_SUPPORT_FLOOR = 0.35
SNAPSHOT_ONE_ANCHOR_SUPPORT_FLOOR = 0.55
SNAPSHOT_TWO_ANCHOR_SUPPORT_FLOOR = 0.70
SNAPSHOT_MISSING_SHARE_SIGNAL_FLOOR = 0.50
SNAPSHOT_STRATEGIC_THEATRE_CAP = 120  # = scraper.SNAPSHOT_TOP_THEATRE_CAP (pinned by test_seat_proxy)
# Samples more than six hours before showtime are outside the intended
# collection window and usually indicate stale link/date metadata.
MAX_REASONABLE_PRE_SHOW_MINUTES = 360

# Per-format AMC evening ticket prices (2026 dollars). Premium formats charge a
# real surcharge — averaging them away with one DEFAULT_TICKET_PRICE × discount
# throws away signal we already have in `auditorium_type`. These are realized
# evening prices (not advertised), already net of typical loyalty discounts,
# which is why they're a touch below AMC's headline rates.
FORMAT_TICKET_PRICES_LEGACY = {
    8: 19.00, 7: 19.00,   # IMAX with Laser
    6: 18.00,             # IMAX / IMAX 3D
    5: 17.00,             # Dolby Cinema
    4: 15.00, 3: 14.00,   # Prime / XL
    2: 14.00,             # Laser
    1: 13.00, 0: 13.00,   # Standard / Digital
}
# REFIT (2026-10-18 audit): 4,798 evening AMC adult stickers sampled over four
# weekends (Sep 25 - Oct 16) put the premium spread far wider than the legacy
# table — standard $13.99, Laser $15.49, XL $17.17, PRIME $20.99, Dolby $21.72,
# IMAX $18.94, IMAX Laser $21.85. The legacy table priced Dolby at 1.31x
# standard; sampled is 1.55x. Premium formats are 39% of counted AMC seats, so
# the mix error moved dollars between premium-heavy (fan) and standard-heavy
# (family) films. This table keeps the LEGACY seat-weighted level (x0.863 on
# the sampled medians, weights = counted seats by rank) so the fitted AMC
# share is untouched; only the between-format split changes. Selected by
# PRICE_TABLE_MODE=refit; "legacy" restores the old table.
FORMAT_TICKET_PRICES_REFIT = {
    8: 18.86, 7: 18.86,   # IMAX with Laser
    6: 16.35,             # IMAX / IMAX 3D
    5: 18.75,             # Dolby Cinema
    4: 18.12, 3: 14.82,   # Prime / XL
    2: 13.37,             # Laser
    1: 12.08, 0: 12.08,   # Standard / Digital
}
PRICE_TABLE_MODE = (os.environ.get("PRICE_TABLE_MODE") or "legacy").strip().lower()
FORMAT_TICKET_PRICES = (FORMAT_TICKET_PRICES_REFIT if PRICE_TABLE_MODE == "refit"
                        else FORMAT_TICKET_PRICES_LEGACY)

# SAMPLED PRICES (2026-09-19). scripts/sample_ticket_prices.py records AMC's
# real per-showtime prices (data/ticket-prices.csv). The model keeps using
# the assumed table until a recalibration: every fit was made against those
# assumptions, so switching the price level without refitting would move
# every forecast. Modes (AMC_SAMPLED_PRICE_MODE):
#   relative (default) — a theatre's sampled price relative to the sampled
#            MEDIAN of its format rank, times the assumed rank price. Level-
#            neutral per format, so nothing the calibration fitted moves; what
#            changes is WHERE the dollars sit (Manhattan vs rural Georgia), the
#            information the assumed table never had. Unsampled theatres stay
#            on the assumed price; the ratio is clipped to [0.6, 1.6].
#   absolute — the sampled price itself. Only with a recalibration: the fitted
#            AMC share (20.9%) absorbed the assumed level (2026-09-19 sample:
#            assumed low by 14% standard to 54% PRIME), so flipping the level
#            alone would inflate every forecast by that much.
#   off      — assumed table only.
TICKET_PRICES_CSV = os.path.join(DATA_DIR, "ticket-prices.csv")
AMC_SAMPLED_PRICE_MODE = (os.environ.get("AMC_SAMPLED_PRICE_MODE")
                          or ("absolute" if (os.environ.get("AMC_USE_SAMPLED_PRICES") or "").strip() == "1" else "relative")
                          ).strip().lower()
AMC_USE_SAMPLED_PRICES = AMC_SAMPLED_PRICE_MODE in ("relative", "absolute")
SAMPLED_PRICE_RATIO_CLIP = (0.6, 1.6)
_TICKET_PRICE_CACHE = {}
_RANK_MEDIAN_CACHE = {}


def sampled_rank_medians(prices):
    """{format_rank: median sampled adult price} over one weekend's samples."""
    key = id(prices)
    if key in _RANK_MEDIAN_CACHE:
        return _RANK_MEDIAN_CACHE[key]
    by = {}
    for (theatre, fmt), price in (prices or {}).items():
        by.setdefault(infer_format_rank({"auditorium_type": fmt}), []).append(price)
    out = {r: sorted(v)[len(v) // 2] for r, v in by.items() if len(v) >= 5}
    _RANK_MEDIAN_CACHE[key] = out
    return out


def relative_sampled_price(row, prices, assumed):
    """Assumed rank price × (this theatre/format's sampled price ÷ the rank's
    sampled median), clipped. None when the pair or its rank has no sample."""
    sampled = sampled_adult_price(row, prices)
    if not sampled:
        return None
    rank = infer_format_rank(row)
    median = sampled_rank_medians(prices).get(rank)
    if not median:
        return None
    lo, hi = SAMPLED_PRICE_RATIO_CLIP
    return assumed * max(lo, min(hi, sampled / median))


# DAYPART PRICING (2026-09-28). The assumed table is an EVENING price, yet every
# showing was valued at it. Measured on data/ticket-prices.csv (3 weekends,
# 546 matinee samples): where the SAME theatre+format was sampled at both
# dayparts (161 pairs) the matinee (<4pm local) adult price is 0.80x the
# evening one (p25 0.76, p75 0.82; by region 0.73-0.85). Matinee seats are
# 38% of counted Saturday seats and 47% of Sunday's (Thu/Fri captures are
# evening-only), so pricing them right moves ~5% between matinee-heavy
# (family) and evening-heavy (adult) films. Mode "relative" keeps the fleet
# level the calibration was fitted on: each day's factors are divided by the
# seat-weighted mean factor of that day (DAYPART_LEVEL_NORM, from the
# historical seat mix), so an average-mix film is unchanged and only the
# between-film split moves. "off" restores flat evening pricing.
PRICE_DAYPART_MODE = (os.environ.get("PRICE_DAYPART_MODE") or "relative").strip().lower()
MATINEE_PRICE_RATIO = float(os.environ.get("MATINEE_PRICE_RATIO") or 0.80)
MATINEE_CUTOFF_HOUR = 16.0
# Matinee share of seats in each pricing base, 8 weekends to 2026-09-25.
# Thu/Fri captures (both bases) are evening-only: no matinee rows, no norm.
_MATINEE_SEAT_SHARE = {
    "seat":     {"Saturday": 0.383, "Sunday": 0.466},   # seat-counts (post-show reads)
    "snapshot": {"Saturday": 0.431, "Sunday": 0.541},   # pre-reservation snapshots
}
DAYPART_LEVEL_NORM = {base: {d: 1.0 - (1.0 - MATINEE_PRICE_RATIO) * s for d, s in shares.items()}
                      for base, shares in _MATINEE_SEAT_SHARE.items()}


def daypart_price_factor(row, base="seat"):
    """Pure: multiplier on the evening price for this row's showtime, level-
    normalised per day for its pricing base ("seat" | "snapshot"). 1.0 when
    the mode is off or the hour is unknown."""
    if PRICE_DAYPART_MODE == "off":
        return 1.0
    hour = _parse_showtime_hour(row.get("showtime"))
    if hour is None:
        return 1.0
    factor = MATINEE_PRICE_RATIO if hour < MATINEE_CUTOFF_HOUR else 1.0
    return factor / DAYPART_LEVEL_NORM.get(base, {}).get(row.get("day_of_week", ""), 1.0)


def price_for_row(row, format_rank, weekend_of, base="seat"):
    """The adult price the model uses for a seat/snapshot row, by mode."""
    assumed = FORMAT_TICKET_PRICES.get(format_rank, FORMAT_TICKET_PRICES.get(0))
    return _sampled_price_for_row(row, assumed, weekend_of) * daypart_price_factor(row, base)


def _sampled_price_for_row(row, assumed, weekend_of):
    if AMC_SAMPLED_PRICE_MODE == "off":
        return assumed
    prices = load_ticket_prices(weekend_of)
    if not prices:
        return assumed
    if AMC_SAMPLED_PRICE_MODE == "absolute":
        return sampled_adult_price(row, prices) or assumed
    return relative_sampled_price(row, prices, assumed) or assumed


def load_ticket_prices(weekend_of=None):
    """{(theatre_name, auditorium_type): adult_price} for a weekend (latest sample
    per pair). Empty when nothing was sampled."""
    key = weekend_of or ""
    if key in _TICKET_PRICE_CACHE:
        return _TICKET_PRICE_CACHE[key]
    out = {}
    if os.path.exists(TICKET_PRICES_CSV):
        with open(TICKET_PRICES_CSV, newline="") as f:
            for r in csv.DictReader(f):
                if weekend_of and r.get("weekend_of") != weekend_of:
                    continue
                # Evening samples only (2026-09-28): a matinee sample (<4pm,
                # 0.80x) compared with the rank's evening median would mark
                # the theatre ~20% cheap. Matinee samples feed the daypart
                # ratio measurement, not the theatre's relative price.
                hour = _parse_showtime_hour(r.get("showtime"))
                if hour is not None and hour < MATINEE_CUTOFF_HOUR:
                    continue
                try:
                    price = float(r.get("adult_price") or 0)
                except ValueError:
                    continue
                if price > 0:
                    out[(r.get("theatre_name", ""), r.get("auditorium_type", ""))] = price
    _TICKET_PRICE_CACHE[key] = out
    return out


def sampled_adult_price(row, prices):
    """Sampled adult price for a seat/snapshot row's theatre and format, or None."""
    if not prices:
        return None
    theatre = row.get("theatre_name", "")
    fmt = row.get("auditorium_type") or row.get("format") or "Standard"
    return prices.get((theatre, fmt)) or prices.get((theatre, "Standard"))


def price_diagnostic(weekend_of):
    """Sampled vs assumed adult price by format rank; None when nothing sampled."""
    prices = load_ticket_prices(weekend_of)
    if not prices:
        return None
    by_rank = {}
    for (theatre, fmt), price in prices.items():
        rank = infer_format_rank({"auditorium_type": fmt})
        by_rank.setdefault(rank, []).append(price)
    rows = []
    for rank in sorted(by_rank):
        vals = sorted(by_rank[rank]); med = vals[len(vals) // 2]
        assumed = FORMAT_TICKET_PRICES.get(rank, FORMAT_TICKET_PRICES.get(0))
        rows.append((rank, len(vals), med, assumed))
    return {"pairs": len(prices), "theatres": len({t for t, _ in prices}), "by_rank": rows}


# Partial-day sample → full-day revenue multipliers, *per day of week*.
# Friday usually collects 5pm–11pm, so 1.7× extrapolates captured late-day
# showings to a full day. If Friday or Sat/Sun rows prove a 10am–11pm style
# window landed, daypart_adjusted_evening_to_daily() removes the uplift and
# treats the sample as full-day coverage.
#
# Thursday is structurally different: a wide release that opens Friday has NO
# Thursday daytime showings — only evening preview screenings. What we capture
# IS the full Thursday business, so the multiplier is 1.0. Using 1.7× on
# Thursday inflates our preview-night estimate by ~70%, which is what was
# producing Thursday over-predictions on calibration runs.
#
# Industry convention complicates this: trades often roll Thursday previews
# into "Friday opening" totals. The Numbers' per-movie page (which calibrate.py
# uses) keeps them separate via the rank-"P" preview row. Make sure both sides
# of the comparison use the same convention.
DEFAULT_EVENING_TO_DAILY = 1.70   # Fri/Sat/Sun fallback
DAY_EVENING_TO_DAILY_DEFAULT = {
    "Thursday":  1.00,   # preview-only, no matinee
    "Friday":    1.70,
    "Saturday":  1.70,
    "Sunday":    1.70,
}
FAMILY_DAYPART_REFERENCE_SHOWINGS = 4.5
FAMILY_DAYPART_MIN_SHOWINGS = 1.5
FAMILY_DAYPART_MAX_EVENING_TO_DAILY = 3.8
WEEKEND_FULL_DAY_START_HOUR = 10.0
WEEKEND_FULL_DAY_LATEST_EARLY_HOUR = WEEKEND_FULL_DAY_START_HOUR + 4.0
WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE = 0.60
WEEKEND_DAYPART_COVERAGE_FLOOR = 0.45
WEEKEND_LATE_SKEW_DAYPART_COVERAGE_FLOOR = 0.85
WEEKEND_ADULT_DAYPART_COVERAGE_FLOOR = 0.70
WEEKEND_LATE_SKEW_MIN_SHOWINGS = 2.5
WEEKEND_LATE_SKEW_LATEST_START_HOUR = 18.0
WEEKEND_SCHEDULE_PROFILE_MIN_THEATRES = 10
# Evening-only-PROGRAMMED detection (C4). When AMC schedules a title with no
# matinees, the captured 5pm-11pm shows already ARE essentially the full day, so
# the 1.7x matinee-fill uplift would invent revenue that does not exist (the
# Sheep Detectives / Mortal Kombat II over-prediction). A first scheduled (or, as
# a historical fallback, captured) showtime at/after this hour means no matinees
# were programmed; in that case the uplift collapses to a modest value covering
# only shows just outside the captured window — no matinee fill.
WEEKEND_EVENING_ONLY_EARLIEST_HOUR = 15.0
WEEKEND_EVENING_ONLY_MAX_SCHEDULED_MATINEE_COVERAGE = 0.30
WEEKEND_EVENING_ONLY_PROGRAMMED_MULTIPLIER = 1.30
WEEKEND_DAYPART_SNAPSHOT_SUPPORT_THRESHOLD = 0.85
SAME_WEEK_ACTUAL_SEAT_SCALE_MIN = 0.65
SAME_WEEK_ACTUAL_SEAT_SCALE_MAX = 2.25
SAME_WEEK_ACTUAL_SEAT_RATIO_MIN_COVERAGE = 0.55
SAME_WEEK_ACTUAL_SEAT_RATIO_MAX_WEIGHT = 0.80
SAME_WEEK_ACTUAL_SEAT_RATIO_MAX_UPLIFT = 1.95
SAME_WEEK_ACTUAL_SEAT_RATIO_MIN_UPLIFT = 0.75
SAME_WEEK_ACTUAL_AMC_RATIO_MIN_COVERAGE = 0.55
SAME_WEEK_ACTUAL_AMC_RATIO_MAX_WEIGHT = 0.22
SAME_WEEK_ACTUAL_AMC_RATIO_MAX_UPLIFT = 1.85
SAME_WEEK_ACTUAL_AMC_RATIO_MIN_UPLIFT = 0.65
FRIDAY_PARTIAL_DAY_EARLIEST_HOUR = 15.0
FULL_DAY_SHOWTIME_WINDOW_NOTE = "showtime_window=sat-sun-10-23-v1"

# Opening weekend = Thu-Sun. Weights MUST sum to 1.0 across these four days
# only — adding Mon-Wed entries here would silently shrink Thu-Sun weights when
# `normalize_day_weights` re-normalizes, causing `days_to_weekend` to overshoot
# by 1/(Thu+Fri+Sat+Sun). The model only predicts opening weekend, so Mon-Wed
# don't belong in this distribution. Defaults match calibrate.py's DEFAULT_CALIBRATION
# so a fresh install agrees with a freshly calibrated install.
DAY_WEIGHTS_DEFAULT = {
    "Thursday":  0.12,
    "Friday":    0.32,
    "Saturday":  0.33,
    "Sunday":    0.23,
}


def get_evening_to_daily_multiplier(cal, day_name=None):
    """Read the per-day evening→daily multiplier from calibration.

    Falls through, in order:
      1. calibration_factors.day_evening_to_daily[day_name]
      2. calibration_factors.evening_to_daily_multiplier (legacy global)
      3. DAY_EVENING_TO_DAILY_DEFAULT[day_name]
      4. DEFAULT_EVENING_TO_DAILY (1.70)
    """
    factors = (cal or {}).get("calibration_factors", {}) if cal else {}
    if day_name:
        per_day = factors.get("day_evening_to_daily") if cal else None
        if isinstance(per_day, dict) and day_name in per_day:
            try:
                return float(per_day[day_name])
            except (TypeError, ValueError):
                pass
    legacy_global = factors.get("evening_to_daily_multiplier") if cal else None
    if legacy_global is not None:
        try:
            return float(legacy_global)
        except (TypeError, ValueError):
            pass
    if day_name and day_name in DAY_EVENING_TO_DAILY_DEFAULT:
        return DAY_EVENING_TO_DAILY_DEFAULT[day_name]
    return DEFAULT_EVENING_TO_DAILY


def _parse_showtime_hour(time_str):
    """Parse a showtime like '7:30pm' into local decimal hour."""
    if not time_str:
        return None
    text = str(time_str).strip()
    match = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", text, re.I)
    if not match:
        # 24-hour "HH:MM" — the Fandango lanes (incl. the AMC bridge) label
        # showtimes this way; without this branch every bridge row dropped
        # out of the daypart profiles (audit-11).
        m24 = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
        if not m24 or int(m24.group(1)) > 23 or int(m24.group(2)) > 59:
            return None
        return int(m24.group(1)) + int(m24.group(2)) / 60.0
    hour = int(match.group(1))
    minute = int(match.group(2))
    ampm = match.group(3).upper()
    if ampm == "PM" and hour != 12:
        hour += 12
    elif ampm == "AM" and hour == 12:
        hour = 0
    return hour + minute / 60


def _row_has_full_day_showtime_window(row):
    return FULL_DAY_SHOWTIME_WINDOW_NOTE in str((row or {}).get("notes", ""))


def _metadata_text(target_metadata):
    if target_metadata is None:
        return ""
    fields = (
        getattr(target_metadata, "genre", ""),
        getattr(target_metadata, "audience_type", ""),
        getattr(target_metadata, "franchise_type", ""),
        getattr(target_metadata, "rating", ""),
        getattr(target_metadata, "notes", ""),
    )
    return " ".join(str(value or "").lower() for value in fields)


def is_family_title(target_metadata):
    metadata_text = _metadata_text(target_metadata)
    rating = (getattr(target_metadata, "rating", "") or "").upper() if target_metadata else ""
    return "family" in metadata_text or rating in {"G", "PG"}


def is_late_skew_title(target_metadata):
    """Titles where a mid-afternoon/evening-heavy schedule is expected."""
    metadata_text = _metadata_text(target_metadata)
    rating = (getattr(target_metadata, "rating", "") or "").upper() if target_metadata else ""
    late_skew_terms = (
        "horror",
        "thriller",
        "fan",
        "adult",
        "r-rated",
        "r rated",
    )
    return rating in {"R", "NC-17"} or any(term in metadata_text for term in late_skew_terms)


def weekend_daypart_coverage_factor(day_name, full_day_window_coverage_ratio,
                                    target_metadata=None,
                                    earliest_showtime_hour=None,
                                    avg_showings=None,
                                    scheduled_full_day_window_coverage_ratio=None,
                                    scheduled_earliest_showtime_hour=None,
                                    scheduled_avg_showings=None):
    """How complete a Sat/Sun regular scrape is across the 10am-11pm daypart.

    Theatre count alone can look healthy even when every collected seat map is
    late afternoon/evening. For broad/family titles, missing matinees are a real
    gap. For niche horror/adult-skewing titles, a late-heavy schedule can be the
    actual full playable day, so avoid penalizing healthy theatre/showtime
    coverage merely because AMC did not schedule 10am/noon shows.
    """
    if day_name not in {"Saturday", "Sunday"}:
        return 1.0
    try:
        full_day_coverage = float(full_day_window_coverage_ratio)
    except (TypeError, ValueError):
        full_day_coverage = 0.0
    full_day_coverage = _clamp(full_day_coverage, 0.0, 1.0)
    threshold = max(WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE, 1e-9)
    if full_day_coverage >= threshold:
        return 1.0
    schedule_has_profile = scheduled_full_day_window_coverage_ratio is not None
    if schedule_has_profile:
        try:
            scheduled_full_day_coverage = float(scheduled_full_day_window_coverage_ratio)
        except (TypeError, ValueError):
            scheduled_full_day_coverage = 0.0
        scheduled_full_day_coverage = _clamp(scheduled_full_day_coverage, 0.0, 1.0)
        try:
            scheduled_show_count = float(scheduled_avg_showings)
        except (TypeError, ValueError):
            scheduled_show_count = 0.0
        try:
            scheduled_earliest_hour = float(scheduled_earliest_showtime_hour)
        except (TypeError, ValueError):
            scheduled_earliest_hour = None
        if (
            scheduled_full_day_coverage < threshold
            and scheduled_show_count >= WEEKEND_LATE_SKEW_MIN_SHOWINGS
            and scheduled_earliest_hour is not None
            and scheduled_earliest_hour <= WEEKEND_LATE_SKEW_LATEST_START_HOUR
        ):
            return 1.0
        if scheduled_full_day_coverage >= threshold:
            floor = WEEKEND_DAYPART_COVERAGE_FLOOR
            progress = full_day_coverage / threshold
            return _clamp(
                floor + ((1.0 - floor) * progress),
                floor,
                1.0,
            )
    try:
        show_count = float(avg_showings)
    except (TypeError, ValueError):
        show_count = 0.0
    try:
        earliest_hour = float(earliest_showtime_hour)
    except (TypeError, ValueError):
        earliest_hour = None
    if (
        is_late_skew_title(target_metadata)
        and show_count >= WEEKEND_LATE_SKEW_MIN_SHOWINGS
        and earliest_hour is not None
        and earliest_hour <= WEEKEND_LATE_SKEW_LATEST_START_HOUR
    ):
        return 1.0
    floor = WEEKEND_DAYPART_COVERAGE_FLOOR
    if is_late_skew_title(target_metadata):
        floor = WEEKEND_LATE_SKEW_DAYPART_COVERAGE_FLOOR
    elif target_metadata is not None and not is_family_title(target_metadata):
        floor = WEEKEND_ADULT_DAYPART_COVERAGE_FLOOR
    progress = full_day_coverage / threshold
    return _clamp(
        floor + ((1.0 - floor) * progress),
        floor,
        1.0,
    )


def regular_day_needs_snapshot_support(day_name, details):
    """Whether same-day snapshot demand should support a partial regular day."""
    if day_name not in {"Saturday", "Sunday"} or not details:
        return False
    if details.get("actual_override"):
        return False
    return _coverage_value(
        details.get("daypart_coverage_factor"),
        default=1.0,
    ) < WEEKEND_DAYPART_SNAPSHOT_SUPPORT_THRESHOLD


def regular_day_has_partial_daypart(day_name, details):
    """Whether a regular seat-count day is missing material daypart coverage."""
    if not details or details.get("actual_override"):
        return False
    if day_name not in {"Friday", "Saturday", "Sunday"}:
        return False
    full_day_coverage = _coverage_value(
        details.get("full_day_window_coverage_ratio"),
        default=0.0,
    )
    try:
        earliest_hour = float(details.get("earliest_showtime_hour"))
    except (TypeError, ValueError):
        earliest_hour = None
    if day_name == "Friday":
        # Friday regular scrapes can still be the old 5pm-11pm window. That is
        # a valid evening read, but it is not a full Friday day sample.
        if (
            full_day_coverage >= WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE
            and earliest_hour is not None
            and earliest_hour <= WEEKEND_FULL_DAY_LATEST_EARLY_HOUR
        ):
            return False
        return (
            full_day_coverage < WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE
            or earliest_hour is None
            or earliest_hour >= FRIDAY_PARTIAL_DAY_EARLIEST_HOUR
        )
    return _coverage_value(
        details.get("daypart_coverage_factor"),
        default=1.0,
    ) < WEEKEND_DAYPART_SNAPSHOT_SUPPORT_THRESHOLD


# Thursday-anchor transfer for FAN-DRIVEN titles (2026-10-10 audit, Other Mommy):
# a preview crowd is the most AMC-skewed, most pre-booked audience of the
# weekend, so a Thursday actual-vs-seat residual says little about Saturday
# and Sunday walk-ups. Other Mommy's Thursday read ran +25% (seat-implied
# $4.5M vs $3.6M) and the 0.80 scale transferred at 0.60 took ~$1.3M off
# Sat/Sun while the film tracked $27.5M vs the $22.8M call. Mode "fan"
# halves the Thursday->Sat/Sun transfer for horror_fan / fan_driven titles;
# "off" keeps the original table. Backtested before shipping (see ledger).
THU_ANCHOR_FAN_MODE = (os.environ.get("THU_ANCHOR_FAN_MODE") or "fan").strip().lower()
THU_ANCHOR_FAN_AUDIENCES = frozenset({"horror_fan", "fan_driven"})
THU_ANCHOR_FAN_SIMILARITY = {"Saturday": 0.30, "Sunday": 0.25}


def same_week_actual_seat_scale_similarity(anchor_day, target_day, audience_type=None):
    """Transfer strength for same-movie actual-vs-seat residuals."""
    anchor = anchor_day if anchor_day in OPENING_WEEKEND_DAYS else None
    target = target_day if target_day in OPENING_WEEKEND_DAYS else None
    if not anchor or not target or anchor == target:
        return 0.0
    anchor_idx = OPENING_WEEKEND_DAYS.index(anchor)
    target_idx = OPENING_WEEKEND_DAYS.index(target)
    if anchor_idx > target_idx:
        return 0.0
    fan = (THU_ANCHOR_FAN_MODE == "fan"
           and (audience_type or "").strip().lower() in THU_ANCHOR_FAN_AUDIENCES)
    if anchor == "Thursday" and target == "Friday":
        return 1.0
    if anchor == "Thursday" and target == "Saturday":
        return THU_ANCHOR_FAN_SIMILARITY["Saturday"] if fan else 0.60
    if anchor == "Thursday" and target == "Sunday":
        return THU_ANCHOR_FAN_SIMILARITY["Sunday"] if fan else 0.50
    if anchor == "Friday" and target == "Saturday":
        return 0.85
    if anchor == "Friday" and target == "Sunday":
        return 0.70
    if anchor == "Saturday" and target == "Sunday":
        return 0.85
    return 0.0


def same_week_actual_seat_scale_for_day(day_name, anchors, audience_type=None):
    """Blend same-week reported-actual seat residuals for a target day."""
    weighted = []
    for anchor in anchors or []:
        raw_factor = _positive_float(anchor.get("scale_factor"))
        if raw_factor is None:
            continue
        similarity = same_week_actual_seat_scale_similarity(
            anchor.get("day"),
            day_name,
            audience_type,
        )
        if similarity <= 0:
            continue
        clamped_factor = _clamp(
            raw_factor,
            SAME_WEEK_ACTUAL_SEAT_SCALE_MIN,
            SAME_WEEK_ACTUAL_SEAT_SCALE_MAX,
        )
        effective_factor = 1.0 + ((clamped_factor - 1.0) * similarity)
        weighted.append((anchor, effective_factor, similarity))
    if not weighted:
        return None
    total_weight = sum(weight for _, _, weight in weighted)
    if total_weight <= 0:
        return None
    factor = sum(factor * weight for _, factor, weight in weighted) / total_weight
    return {
        "factor": factor,
        "anchors": [anchor for anchor, _, _ in weighted],
        "anchor_days": [anchor.get("day") for anchor, _, _ in weighted],
        "weight": _clamp(total_weight, 0.0, 1.0),
    }


def same_week_actual_seat_ratio_similarity(anchor_day, target_day):
    """Transfer strength for same-movie actual gross per captured sold seat."""
    base = same_week_actual_seat_scale_similarity(anchor_day, target_day)
    if base <= 0:
        return 0.0
    anchor = anchor_day if anchor_day in OPENING_WEEKEND_DAYS else None
    target = target_day if target_day in OPENING_WEEKEND_DAYS else None
    if anchor == "Thursday" and target == "Saturday":
        return 0.85
    if anchor == "Thursday" and target == "Sunday":
        return 0.75
    if anchor == "Thursday" and target == "Friday":
        return 0.75
    return base


def same_week_actual_seat_ratio_for_day(day_name, details, anchors):
    """Estimate a target day from reported actual gross per captured seat.

    This is intentionally a same-movie, same-week layer. It does not change the
    global AMC share. It asks a narrower question: after a reported actual tells
    us the dollars represented by this movie's captured seats, do future-day
    captured seats imply materially more demand than the generic calibration?
    """
    target_mid = _positive_float(details.get("domestic_mid"))
    target_sold = _positive_float(details.get("sold_seats"))
    target_coverage = _coverage_value(
        details.get("effective_coverage_ratio"),
        default=0.0,
    )
    if (
        target_mid is None
        or target_mid <= 0
        or target_sold is None
        or target_sold <= 0
        or target_coverage < SAME_WEEK_ACTUAL_SEAT_RATIO_MIN_COVERAGE
    ):
        return None

    weighted = []
    for anchor in anchors or []:
        anchor_actual = _positive_float(anchor.get("actual_gross"))
        anchor_sold = _positive_float(anchor.get("sold_seats"))
        anchor_coverage = _coverage_value(
            anchor.get("coverage_ratio"),
            default=0.0,
        )
        if (
            anchor_actual is None
            or anchor_actual <= 0
            or anchor_sold is None
            or anchor_sold <= 0
            or anchor_coverage < SAME_WEEK_ACTUAL_SEAT_RATIO_MIN_COVERAGE
        ):
            continue
        similarity = same_week_actual_seat_ratio_similarity(
            anchor.get("day"),
            day_name,
        )
        if similarity <= 0:
            continue
        projected_mid = anchor_actual * (target_sold / anchor_sold)
        if projected_mid <= 0:
            continue
        min_mid = target_mid * SAME_WEEK_ACTUAL_SEAT_RATIO_MIN_UPLIFT
        max_mid = target_mid * SAME_WEEK_ACTUAL_SEAT_RATIO_MAX_UPLIFT
        projected_mid = _clamp(projected_mid, min_mid, max_mid)
        weight = _clamp(
            similarity * min(target_coverage, anchor_coverage),
            0.0,
            SAME_WEEK_ACTUAL_SEAT_RATIO_MAX_WEIGHT,
        )
        if weight <= 0:
            continue
        weighted.append((anchor, projected_mid, weight))

    if not weighted:
        return None
    total_weight = sum(weight for _, _, weight in weighted)
    if total_weight <= 0:
        return None
    projected_mid = sum(mid * weight for _, mid, weight in weighted) / total_weight
    applied_weight = _clamp(total_weight, 0.0, SAME_WEEK_ACTUAL_SEAT_RATIO_MAX_WEIGHT)
    blended_mid = target_mid + ((projected_mid - target_mid) * applied_weight)
    if blended_mid <= target_mid * 1.01:
        return None
    factor = blended_mid / target_mid
    return {
        "mid": projected_mid,
        "blended_mid": blended_mid,
        "factor": factor,
        "weight": applied_weight,
        "anchors": [anchor for anchor, _, _ in weighted],
        "anchor_days": [anchor.get("day") for anchor, _, _ in weighted],
    }


def same_week_actual_amc_ratio_similarity(anchor_day, target_day):
    """Transfer strength for same-movie actual gross per sampled AMC dollar."""
    base = same_week_actual_seat_scale_similarity(anchor_day, target_day)
    if base <= 0:
        return 0.0
    anchor = anchor_day if anchor_day in OPENING_WEEKEND_DAYS else None
    target = target_day if target_day in OPENING_WEEKEND_DAYS else None
    if anchor == "Thursday" and target == "Friday":
        return 0.72
    if anchor == "Thursday" and target == "Saturday":
        return 0.64
    if anchor == "Thursday" and target == "Sunday":
        return 0.60
    return base


def same_week_actual_amc_ratio_for_day(day_name, details, anchors, cal=None):
    """Estimate a final daily gross from same-week actual per sampled AMC gross."""
    target_raw_mid = _positive_float(details.get("domestic_mid"))
    target_amc = _positive_float(details.get("amc_total"))
    target_coverage = _coverage_value(
        details.get("effective_coverage_ratio"),
        default=0.0,
    )
    if (
        target_raw_mid is None
        or target_raw_mid <= 0
        or target_amc is None
        or target_amc <= 0
        or target_coverage < SAME_WEEK_ACTUAL_AMC_RATIO_MIN_COVERAGE
    ):
        return None
    day_scale = get_day_scale(cal, day_name) if cal else 1.0
    current_daily_mid = target_raw_mid * day_scale
    if current_daily_mid <= 0:
        return None

    weighted = []
    for anchor in anchors or []:
        anchor_actual = _positive_float(anchor.get("actual_gross"))
        anchor_amc = _positive_float(anchor.get("amc_total"))
        anchor_coverage = _coverage_value(
            anchor.get("coverage_ratio"),
            default=0.0,
        )
        if (
            anchor_actual is None
            or anchor_actual <= 0
            or anchor_amc is None
            or anchor_amc <= 0
            or anchor_coverage < SAME_WEEK_ACTUAL_AMC_RATIO_MIN_COVERAGE
        ):
            continue
        similarity = same_week_actual_amc_ratio_similarity(
            anchor.get("day"),
            day_name,
        )
        if similarity <= 0:
            continue
        projected_mid = anchor_actual * (target_amc / anchor_amc)
        if projected_mid <= 0:
            continue
        projected_mid = _clamp(
            projected_mid,
            current_daily_mid * SAME_WEEK_ACTUAL_AMC_RATIO_MIN_UPLIFT,
            current_daily_mid * SAME_WEEK_ACTUAL_AMC_RATIO_MAX_UPLIFT,
        )
        weight = _clamp(
            similarity * min(target_coverage, anchor_coverage),
            0.0,
            SAME_WEEK_ACTUAL_AMC_RATIO_MAX_WEIGHT,
        )
        if weight <= 0:
            continue
        weighted.append((anchor, projected_mid, weight))

    if not weighted:
        return None
    total_weight = sum(weight for _, _, weight in weighted)
    if total_weight <= 0:
        return None
    projected_mid = sum(mid * weight for _, mid, weight in weighted) / total_weight
    applied_weight = _clamp(total_weight, 0.0, SAME_WEEK_ACTUAL_AMC_RATIO_MAX_WEIGHT)
    blended_mid = current_daily_mid + ((projected_mid - current_daily_mid) * applied_weight)
    if abs(blended_mid - current_daily_mid) <= current_daily_mid * 0.01:
        return None
    target_raw_mid = (
        blended_mid / day_scale if day_scale and abs(day_scale) > 1e-9 else blended_mid
    )
    factor = target_raw_mid / (_positive_float(details.get("domestic_mid")) or target_raw_mid)
    return {
        "mid": projected_mid,
        "blended_mid": blended_mid,
        "raw_mid": target_raw_mid,
        "factor": factor,
        "weight": applied_weight,
        "anchors": [anchor for anchor, _, _ in weighted],
        "anchor_days": [anchor.get("day") for anchor, _, _ in weighted],
    }


def apply_same_week_actual_seat_scales(daily_estimates, daily_details, cal=None, audience_type=None):
    """Use same-week actuals to repair regular seat-count days.

    A reported Thursday preview can prove that this movie's seat-derived gross
    is systematically low or high. When Friday is only an evening sample, that
    same-movie residual is more relevant than the generic historical day scale.
    For high-coverage full-window future days, captured sold-seat ratios are a
    second same-week anchor so Saturday/Sunday do not ignore obvious demand
    already present in the sampled AMC rows. This keeps AMC share stable while
    correcting the seat layer itself.
    """
    anchors = []
    for day_name, details in daily_details.items():
        scale = _positive_float(details.get("seat_model_actual_scale"))
        if not details.get("actual_override") or scale is None:
            continue
        actual_gross_m = _positive_float(details.get("actual_override_m"))
        actual_gross = actual_gross_m * 1_000_000 if actual_gross_m is not None else None
        if actual_gross is None:
            actual_gross = _positive_float(details.get("domestic_mid"))
        anchors.append({
            "day": day_name,
            "scale_factor": scale,
            "raw_scale_factor": details.get("seat_model_actual_raw_scale"),
            "n_theatres": details.get("n_theatres"),
            "coverage_ratio": details.get("effective_coverage_ratio"),
            "sold_seats": details.get("sold_seats"),
            "amc_total": details.get("amc_total"),
            "actual_gross": actual_gross,
            "source": details.get("actual_override_source"),
            "status": details.get("actual_override_status"),
        })

    for day_name, details in daily_details.items():
        partial = regular_day_has_partial_daypart(day_name, details)
        details["partial_regular_daypart"] = partial
        if details.get("actual_override"):
            continue
        if partial:
            scale_info = same_week_actual_seat_scale_for_day(day_name, anchors, audience_type)
            if scale_info:
                factor = scale_info["factor"]
                if abs(factor - 1.0) >= 0.001:
                    for field in ("domestic_mid", "domestic_low", "domestic_high"):
                        value = details.get(field)
                        if value is None:
                            continue
                        details[f"pre_same_week_actual_scale_{field}"] = value
                        details[field] = value * factor
                    daily_estimates[day_name] = details["domestic_mid"]
                    details["same_week_actual_seat_scale_factor"] = factor
                    details["same_week_actual_seat_scale_anchor_day"] = (
                        scale_info["anchor_days"][0]
                        if len(scale_info["anchor_days"]) == 1
                        else ",".join(scale_info["anchor_days"])
                    )
                    details["same_week_actual_seat_scale_weight"] = scale_info["weight"]
                    details["same_week_actual_seat_scale_anchors"] = scale_info["anchors"]

        ratio_info = same_week_actual_seat_ratio_for_day(day_name, details, anchors)
        if ratio_info:
            day_scale = get_day_scale(cal, day_name) if cal else 1.0
            target_daily_mid = ratio_info["blended_mid"]
            target_raw_mid = (
                target_daily_mid / day_scale
                if day_scale and abs(day_scale) > 1e-9 else target_daily_mid
            )
            current_mid = _positive_float(details.get("domestic_mid"))
            if current_mid is not None and current_mid > 0:
                factor = target_raw_mid / current_mid
                if factor > 0 and abs(factor - 1.0) >= 0.001:
                    for field in ("domestic_mid", "domestic_low", "domestic_high"):
                        value = details.get(field)
                        if value is None:
                            continue
                        details[f"pre_same_week_actual_ratio_{field}"] = value
                        details[field] = value * factor
                    daily_estimates[day_name] = details["domestic_mid"]
                    details["same_week_actual_seat_ratio_mid"] = ratio_info["mid"]
                    details["same_week_actual_seat_ratio_daily_mid"] = target_daily_mid
                    details["same_week_actual_seat_ratio_factor"] = factor
                    details["same_week_actual_seat_ratio_weight"] = ratio_info["weight"]
                    details["same_week_actual_seat_ratio_anchor_day"] = (
                        ratio_info["anchor_days"][0]
                        if len(ratio_info["anchor_days"]) == 1
                        else ",".join(ratio_info["anchor_days"])
                    )
                    details["same_week_actual_seat_ratio_anchors"] = ratio_info["anchors"]

        amc_info = same_week_actual_amc_ratio_for_day(day_name, details, anchors, cal=cal)
        if not amc_info:
            continue
        factor = amc_info["factor"]
        if factor <= 0 or abs(factor - 1.0) < 0.001:
            continue
        for field in ("domestic_mid", "domestic_low", "domestic_high"):
            value = details.get(field)
            if value is None:
                continue
            details[f"pre_same_week_actual_amc_ratio_{field}"] = value
            details[field] = value * factor
        daily_estimates[day_name] = details["domestic_mid"]
        details["same_week_actual_amc_ratio_mid"] = amc_info["mid"]
        details["same_week_actual_amc_ratio_daily_mid"] = amc_info["blended_mid"]
        details["same_week_actual_amc_ratio_factor"] = factor
        details["same_week_actual_amc_ratio_weight"] = amc_info["weight"]
        details["same_week_actual_amc_ratio_anchor_day"] = (
            amc_info["anchor_days"][0]
            if len(amc_info["anchor_days"]) == 1 else ",".join(amc_info["anchor_days"])
        )
        details["same_week_actual_amc_ratio_anchors"] = amc_info["anchors"]


def _weekend_schedule_is_evening_only(scheduled_full_day_coverage,
                                      scheduled_earliest_hour):
    """True when AMC programmed the title evening-only (no matinees exist).

    Decides off the SCHEDULED signal only (from showtime-links Phase 1), which is
    the authoritative discriminator between "no matinees were programmed"
    (collapse the evening->daily uplift) and "matinees exist but the scrape
    missed them" (keep the uplift). The captured earliest showtime is NOT used
    here: a late captured first show is ambiguous — it can mean the schedule was
    evening-only OR that a full-day schedule's matinees were simply missed — so
    relying on it would wrongly collapse the uplift for missed-matinee weekends.
    With no scheduled signal the function returns False (behavior unchanged).
    """
    sched_cov = _positive_float(scheduled_full_day_coverage)
    if sched_cov is not None and sched_cov >= WEEKEND_EVENING_ONLY_MAX_SCHEDULED_MATINEE_COVERAGE:
        # Matinees ARE on the schedule -> they exist (maybe missed), not absent.
        return False
    sched_hour = _positive_float(scheduled_earliest_hour)
    return sched_hour is not None and sched_hour >= WEEKEND_EVENING_ONLY_EARLIEST_HOUR


def daypart_adjusted_evening_to_daily(base_multiplier, day_name, avg_showings,
                                      target_metadata=None,
                                      earliest_showtime_hour=None,
                                      full_day_window_coverage_ratio=None,
                                      scheduled_full_day_window_coverage_ratio=None,
                                      scheduled_earliest_showtime_hour=None):
    """Adjust partial-day scaling when showtime mix misses matinee demand.

    Friday/Saturday/Sunday can be partial 5pm-11pm samples or full-day
    10am-11pm samples. When actual theatre-level daytime rows prove that the
    full-day window landed, no evening-to-day uplift should be applied. The
    showtime-window marker only describes the intended link window; it is not
    enough by itself because AMC can drop earlier seat maps before the
    post-show scrape runs.

    When AMC programmed the title evening-only (no matinees in the schedule), the
    captured evening shows already ARE essentially the full day, so the matinee-
    fill uplift collapses to WEEKEND_EVENING_ONLY_PROGRAMMED_MULTIPLIER instead of
    inventing matinee revenue (C4).
    """
    if day_name not in {"Friday", "Saturday", "Sunday"}:
        return base_multiplier
    try:
        full_day_coverage = float(full_day_window_coverage_ratio)
    except (TypeError, ValueError):
        full_day_coverage = 0.0
    if full_day_coverage >= WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE:
        return 1.0
    # C4: evening-only-PROGRAMMED titles get a collapsed uplift (no matinee fill),
    # independent of genre. Only fires on positive evidence (a late scheduled or
    # captured first show); absent that evidence, behavior is unchanged.
    if _weekend_schedule_is_evening_only(
        scheduled_full_day_window_coverage_ratio,
        scheduled_earliest_showtime_hour,
    ):
        try:
            base = float(base_multiplier)
        except (TypeError, ValueError):
            return base_multiplier
        if base <= 0:
            return base_multiplier
        return min(base, WEEKEND_EVENING_ONLY_PROGRAMMED_MULTIPLIER)
    if target_metadata is None:
        return base_multiplier

    if not is_family_title(target_metadata):
        return base_multiplier

    try:
        base = float(base_multiplier)
        show_count = float(avg_showings)
    except (TypeError, ValueError):
        return base_multiplier

    if show_count <= 0 or base <= 0:
        return base_multiplier

    effective_show_count = max(FAMILY_DAYPART_MIN_SHOWINGS, show_count)
    daypart_factor = max(1.0, FAMILY_DAYPART_REFERENCE_SHOWINGS / effective_show_count)
    adjusted = base * daypart_factor
    return min(FAMILY_DAYPART_MAX_EVENING_TO_DAILY, max(base, adjusted))


def get_day_scale(cal, day_name):
    """DEPRECATED / neutralized: per-day scaling now lives in the regression block; always returns 1.0."""
    return 1.0


def get_snapshot_lead_scale(cal, lead_bucket):
    """Calibrated residual for a snapshot lead-time bucket."""
    factors = (cal or {}).get("calibration_factors", {}) if cal else {}
    per_lead = factors.get("snapshot_to_lead_scale_factors") if cal else None
    if isinstance(per_lead, dict) and lead_bucket in per_lead:
        try:
            return float(per_lead[lead_bucket])
        except (TypeError, ValueError):
            pass
    return 1.0


def get_snapshot_to_day_scale(cal, day_name, lead_bucket=None):
    """Calibrated scale for pre-reservation snapshot → final day gross."""
    factors = (cal or {}).get("calibration_factors", {}) if cal else {}
    per_day = factors.get("snapshot_to_day_scale_factors") if cal else None
    day_scale = 1.0
    if isinstance(per_day, dict) and day_name in per_day:
        try:
            day_scale = float(per_day[day_name])
        except (TypeError, ValueError):
            pass
    if lead_bucket:
        return day_scale * get_snapshot_lead_scale(cal, lead_bucket)
    return day_scale


def _snapshot_support_entry(cal, section, key):
    factors = (cal or {}).get("calibration_factors", {}) if cal else {}
    support = factors.get("snapshot_calibration_support", {}) or {}
    entry = (support.get(section, {}) or {}).get(key, {}) or {}
    return {
        "n": int(_positive_float(entry.get("n")) or 0),
        "support": _positive_float(entry.get("support")) or 0.0,
    }


def _snapshot_support_strength(weighted_support, floor):
    support = _positive_float(weighted_support) or 0.0
    if support <= 0:
        return _clamp(floor, 0.0, 1.0)
    strength = support / (support + SNAPSHOT_SUPPORT_PRIOR_WEIGHT)
    return _clamp(strength, floor, 1.0)


def snapshot_calibration_support_factor(cal, day_name, lead_bucket):
    """Model-weight cap implied by historical snapshot calibration support."""
    day_entry = _snapshot_support_entry(cal, "days", day_name)
    lead_entry = _snapshot_support_entry(cal, "leads", lead_bucket)
    day_strength = _snapshot_support_strength(
        day_entry["support"],
        SNAPSHOT_UNTRAINED_DAY_SUPPORT_FLOOR,
    )
    lead_strength = _snapshot_support_strength(
        lead_entry["support"],
        SNAPSHOT_UNTRAINED_LEAD_SUPPORT_FLOOR,
    )
    # The snapshot layer needs both a day-specific relationship and a lead-time
    # relationship. Use the weaker of the two so an untrained future-day bucket
    # cannot inherit full same-day confidence.
    factor = min(day_strength, lead_strength)
    return {
        "factor": round(_clamp(factor, 0.0, 1.0), 4),
        "day_support": round(day_entry["support"], 4),
        "day_n": day_entry["n"],
        "lead_support": round(lead_entry["support"], 4),
        "lead_n": lead_entry["n"],
    }


def get_day_weights(cal):
    """Get day weights from calibration, falling back to defaults.

    Calibrate.py updates these weights every Tuesday from actual daily
    box office splits. Over time they converge on the true distribution.
    """
    if cal:
        return cal.get("calibration_factors", {}).get("day_weights", DAY_WEIGHTS_DEFAULT)
    return DAY_WEIGHTS_DEFAULT

DAY_CONFIDENCE = {
    1: (0.70, 1.40),   # 1 day collected
    2: (0.85, 1.20),   # 2 days
    3: (0.92, 1.10),   # 3 days
    4: (0.96, 1.05),   # 4 days (full opening weekend)
    5: (0.97, 1.04),   # 5 days
    6: (0.98, 1.03),   # 6 days
    7: (0.99, 1.02),   # full week
}
OPENING_WEEKEND_DAYS = ("Thursday", "Friday", "Saturday", "Sunday")
OPENING_DAY_ALIASES = {
    "thu": "Thursday",
    "thur": "Thursday",
    "thurs": "Thursday",
    "thursday": "Thursday",
    "preview": "Thursday",
    "previews": "Thursday",
    "friday": "Friday",
    "fri": "Friday",
    "saturday": "Saturday",
    "sat": "Saturday",
    "sunday": "Sunday",
    "sun": "Sunday",
}

DEFAULT_TICKET_PRICE = 14.50
PRICE_DISCOUNT_FACTOR = 0.85   # avg effective price vs adult price
DEFAULT_SEATS_PER_SHOW = 200   # when no seat map available


# ── Data Loading ─────────────────────────────────────────────────────────────

def _current_weekend_friday():
    """Return the Friday that anchors the current opening weekend (Thu-Mon).

    Delegates to scraper.opening_weekend_friday() so both files always agree.
    Falls back to inline logic if scraper is unavailable (e.g. import cycle).
    """
    try:
        from scraper import opening_weekend_friday
        return opening_weekend_friday()
    except ImportError:
        pass
    now = datetime.now()
    wd = now.weekday()  # Mon=0 ... Sun=6
    if wd == 3:
        return (now + timedelta(days=1)).strftime("%Y-%m-%d")
    if wd == 4:
        return now.strftime("%Y-%m-%d")
    if wd == 5:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if wd == 6:
        return (now - timedelta(days=2)).strftime("%Y-%m-%d")
    if wd == 0:
        return (now - timedelta(days=3)).strftime("%Y-%m-%d")
    if wd == 1:
        return (now - timedelta(days=4)).strftime("%Y-%m-%d")
    return (now - timedelta(days=5)).strftime("%Y-%m-%d")


def _opening_weekend_for_date(date_str):
    """Map a YYYY-MM-DD row date to its opening-weekend Friday anchor."""
    try:
        row_dt = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return ""

    try:
        from scraper import opening_weekend_friday
        return opening_weekend_friday(row_dt)
    except ImportError:
        wd = row_dt.weekday()
        if wd == 3:
            return (row_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        if wd == 4:
            return row_dt.strftime("%Y-%m-%d")
        if wd == 5:
            return (row_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        if wd == 6:
            return (row_dt - timedelta(days=2)).strftime("%Y-%m-%d")
        if wd == 0:
            return (row_dt - timedelta(days=3)).strftime("%Y-%m-%d")
        if wd == 1:
            return (row_dt - timedelta(days=4)).strftime("%Y-%m-%d")
        return (row_dt - timedelta(days=5)).strftime("%Y-%m-%d")


def _parse_cohorts(raw, default=DEFAULT_MODEL_COHORTS):
    value = raw if raw is not None else ",".join(default)
    cohorts = [part.strip().lower() for part in value.split(",") if part.strip()]
    if not cohorts:
        return set(default)
    if "all" in cohorts or "*" in cohorts:
        return set(KNOWN_THEATRE_COHORTS)
    selected = set(cohorts) & KNOWN_THEATRE_COHORTS
    return selected or set(default)


def active_model_cohorts():
    """Theatre cohorts allowed to feed prediction/calibration."""
    return _parse_cohorts(os.getenv("THEATRE_MODEL_COHORTS"), DEFAULT_MODEL_COHORTS)


def normalize_model_cohort_key(cohorts):
    """Stable identity for the theatre cohort set behind a prediction."""
    if cohorts is None:
        return ""
    if isinstance(cohorts, str):
        raw = cohorts.split(",")
    else:
        raw = cohorts
    normalized = []
    for cohort in raw:
        value = str(cohort).strip().lower()
        if value:
            normalized.append(value)
    return ",".join(sorted(set(normalized)))


def active_model_cohort_key():
    return normalize_model_cohort_key(active_model_cohorts())


def use_url_showtime_identity():
    """URL-level screen identity — ON by default (2026-08-23 audit).

    The default (theatre|format|showtime) key collapsed rows that share a slot
    label but carry DIFFERENT amc_seat_map_urls. Audit found 109 such groups in
    the live CSV; 91 had different auditorium sizes — i.e. genuine simultaneous
    second screenings (busy films get double-booked screens), whose revenue was
    silently dropped. And when AMC double-LISTS one physical screening, sales
    split across the two URLs, so summing both is correct in that case too.
    Canonical Thursday backtest: 17.2% -> 17.2% (neutral — the double-listing
    era is recent); the correction only adds revenue on double-booked slots.
    Set THEATRE_MODEL_SHOWTIME_IDENTITY=legacy to restore the old collapsing.
    """
    return os.getenv("THEATRE_MODEL_SHOWTIME_IDENTITY", "").strip().lower() != "legacy"


def _add_theatre_cohorts(cohort_sets, path, default_cohort):
    if not os.path.exists(path):
        return
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception:
        return
    for group, theatres in data.items():
        if group.startswith("_"):
            continue
        for theatre in theatres:
            name = (theatre.get("name") or "").strip()
            if not name:
                continue
            cohort = (theatre.get("cohort") or default_cohort).strip().lower()
            cohort_sets.setdefault(cohort, set()).add(name)


def _theatre_cohort(theatre, default_cohort):
    return (theatre.get("cohort") or default_cohort).strip().lower()


def _add_theatre_timezone_reference(name_to_tz, tz_counts, path, default_cohort,
                                    allowed_cohorts):
    if not os.path.exists(path):
        return
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception:
        return
    for group, theatres in data.items():
        if group not in MODEL_TIMEZONE_GROUPS:
            continue
        for theatre in theatres:
            name = (theatre.get("name") or "").strip()
            if not name:
                continue
            cohort = _theatre_cohort(theatre, default_cohort)
            if cohort not in allowed_cohorts:
                continue
            # Core wins over expansion when the same AMC appears twice.
            if name in name_to_tz:
                continue
            name_to_tz[name] = group
            tz_counts[group] = tz_counts.get(group, 0) + 1


def load_theatre_cohort_sets():
    """Return {cohort: theatre_names} from core + expansion config files."""
    cohort_sets = {CORE_COHORT: set(), EXPANSION_COHORT: set(), MOUNTAIN_COHORT: set()}
    _add_theatre_cohorts(cohort_sets, THEATRES_JSON, CORE_COHORT)
    _add_theatre_cohorts(cohort_sets, THEATRES_EXPANSION_JSON, EXPANSION_COHORT)
    cohort_sets[EXPANSION_COHORT] -= cohort_sets[CORE_COHORT]
    return cohort_sets


def load_theatre_timezone_reference(model_cohorts=None):
    """Return ({theatre_name: tz_group}, {tz_group: configured_count}).

    MT is intentionally omitted because the production workflow currently
    schedules ET/CT/PT only. The output is used for model confidence and sample
    normalization, not for scraping.
    """
    allowed = model_cohorts if model_cohorts is not None else active_model_cohorts()
    name_to_tz = {}
    tz_counts = {}
    _add_theatre_timezone_reference(
        name_to_tz,
        tz_counts,
        THEATRES_JSON,
        CORE_COHORT,
        allowed,
    )
    _add_theatre_timezone_reference(
        name_to_tz,
        tz_counts,
        THEATRES_EXPANSION_JSON,
        EXPANSION_COHORT,
        allowed,
    )
    return name_to_tz, tz_counts


def model_allows_theatre(theatre_name, cohort_sets=None, model_cohorts=None):
    """True when a row's theatre belongs to an enabled model cohort.

    Unknown theatres are allowed so old/manual rows do not disappear just
    because the theatre config changed. Core and expansion theatres are included
    by default; THEATRE_MODEL_COHORTS can still narrow the active cohorts.
    """
    name = (theatre_name or "").strip()
    if not name:
        return True
    cohort_sets = cohort_sets if cohort_sets is not None else load_theatre_cohort_sets()
    model_cohorts = model_cohorts if model_cohorts is not None else active_model_cohorts()
    known_names = set().union(*cohort_sets.values()) if cohort_sets else set()
    if name not in known_names:
        return True
    allowed_names = set()
    for cohort in model_cohorts:
        allowed_names.update(cohort_sets.get(cohort, set()))
    return name in allowed_names


def _seat_archive_path(weekend_of):
    return os.path.join(SEAT_ARCHIVE_DIR, f"seat-counts-{weekend_of}.csv.gz")


def _seat_row_sources(weekend_of):
    """Yield open readers over the live seat CSV plus this weekend's archive.

    Settled weekends rotate out of the 100MB-capped live CSV into per-weekend
    gzip archives (same pattern as pre-reservation snapshots); historical
    replays read the archive transparently.
    """
    archive = _seat_archive_path(weekend_of) if weekend_of else None
    if archive and os.path.exists(archive):
        with gzip.open(archive, "rt", newline="") as f:
            yield csv.DictReader(f)
    if os.path.exists(SEAT_CSV):
        with open(SEAT_CSV, "r") as f:
            yield csv.DictReader(f)


def load_seat_data(weekend_of=None):
    """Load seat-counts.csv and group by movie → date → list of theatre rows.

    If weekend_of is set, only loads rows from that opening weekend.
    If not set, uses the current weekend (Thu-Sun → Friday anchor).
    Falls back to loading all rows if weekend_of column is absent (old data).
    """
    if weekend_of is None:
        if not os.path.exists(SEAT_CSV):
            return {}
        # Use the most recent weekend_of found in the CSV rather than
        # computing from today's date — avoids day-of-week arithmetic mismatches.
        with open(SEAT_CSV, "r") as f:
            weekends = [r.get("weekend_of", "") for r in csv.DictReader(f) if r.get("weekend_of")]
        weekend_of = max(weekends) if weekends else _current_weekend_friday()

    data = {}
    rows = []
    cohort_sets = load_theatre_cohort_sets()
    model_cohorts = active_model_cohorts()
    for reader in _seat_row_sources(weekend_of):
        for row in reader:
            movie = row.get("movie_title", "")
            date = row.get("date", "")
            if not movie or not date:
                continue
            if not model_allows_theatre(
                row.get("theatre_name", ""),
                cohort_sets=cohort_sets,
                model_cohorts=model_cohorts,
            ):
                continue
            rows.append(row)

    # Determine whether ANY row in this file has weekend_of set.
    # If yes, filter strictly by weekend_of; if no (pure old-format CSV),
    # include all rows so we don't accidentally drop everything.
    has_weekend_col = any(r.get("weekend_of", "") for r in rows)
    for row in rows:
        row_weekend = row.get("weekend_of", "")
        if has_weekend_col and row_weekend != weekend_of:
            continue
        data.setdefault(row["movie_title"], {}).setdefault(row["date"], []).append(row)
    return data


def _pre_reservation_archive_path(weekend_of):
    return os.path.join(
        PRE_RESERVATION_ARCHIVE_DIR,
        f"pre-reservation-snapshots-{weekend_of}.csv.gz",
    )


def _pre_reservation_row_sources(weekend_of):
    """Yield open readers over the live CSV plus this weekend's archive (if any).

    Settled weekends are rotated out of the 99MB-capped live CSV into per-weekend
    gzip archives (scripts/rotate_pre_reservation_snapshots.py) so the live file
    stays under GitHub's 100MB push limit; historical replays read the archive.
    """
    archive = _pre_reservation_archive_path(weekend_of) if weekend_of else None
    if archive and os.path.exists(archive):
        with gzip.open(archive, "rt", newline="") as f:
            yield csv.DictReader(f)
    if os.path.exists(PRE_RESERVATION_CSV):
        with open(PRE_RESERVATION_CSV, "r") as f:
            yield csv.DictReader(f)


def load_pre_reservation_data(weekend_of=None, through_date=None):
    """Load pre-reservation snapshots grouped by movie → show_date.

    These rows are a separate early-demand signal. They are not mixed into
    regular post-show seat counts; prediction code decides when to use them.
    """
    if weekend_of is None:
        weekends = []
        if os.path.exists(PRE_RESERVATION_CSV):
            with open(PRE_RESERVATION_CSV, "r") as f:
                weekends = [
                    r.get("weekend_of", "")
                    for r in csv.DictReader(f)
                    if r.get("weekend_of")
                ]
        # When the native AMC lane is dark for a NEW weekend (the case the
        # bridge exists for), the native max points at the PREVIOUS weekend
        # and the bridge rows would be filtered out — let them vote too.
        weekends.extend(_amc_bridge_weekends())
        if not weekends:
            return {}
        weekend_of = max(weekends) if weekends else _current_weekend_friday()

    data = {}
    cohort_sets = load_theatre_cohort_sets()
    model_cohorts = active_model_cohorts()
    native_keys = set()   # (movie, show_date, theatre) the AMC lane itself read
    # One weekend can now live in BOTH sources (played show dates are rotated
    # to the archive mid-weekend by the size cap), and a late artifact merge
    # can re-append an archived row to the live file; the same snapshot must
    # never count twice.
    seen_rows = set()
    for reader in _pre_reservation_row_sources(weekend_of):
        has_weekend_col = "weekend_of" in (reader.fieldnames or [])
        for row in reader:
            movie = row.get("movie_title", "")
            show_date = row.get("show_date", "")
            if not movie or not show_date:
                continue
            if has_weekend_col and row.get("weekend_of", "") != weekend_of:
                continue
            # exact copies only: a rotated or re-merged row is byte-identical,
            # while two real snapshots always differ in some field
            row_key = tuple(sorted(row.items()))
            if row_key in seen_rows:
                continue
            seen_rows.add(row_key)
            snapshot_date = (row.get("snapshot_time", "") or "")[:10]
            if through_date:
                if not snapshot_date or snapshot_date > through_date:
                    continue
            if not model_allows_theatre(
                row.get("theatre_name", ""),
                cohort_sets=cohort_sets,
                model_cohorts=model_cohorts,
            ):
                continue
            data.setdefault(movie, {}).setdefault(show_date, []).append(row)
            native_keys.add((movie, show_date, row.get("theatre_name", "")))
    merge_amc_bridge_rows(data, native_keys, weekend_of, through_date,
                          cohort_sets=cohort_sets, model_cohorts=model_cohorts)
    return data


def select_amc_bridge_rows(rows, native_keys):
    """Pure fill-in rule for AMC rows read through Fandango (chain=AMC in the
    Fandango CSV): keep a bridge row only for a (movie, show_date, theatre)
    the native AMC lane has NO reading for. Where both lanes read the same
    theatre-date the native rows win outright — never both, or the same
    showtime would be counted twice (the two lanes key showtimes differently,
    so row-level dedupe cannot catch it)."""
    kept = []
    for row in rows:
        if (row.get("chain") or "").strip().upper() != "AMC":
            continue
        key = (row.get("movie_title", ""), row.get("show_date", ""),
               row.get("theatre_name", ""))
        if key in native_keys:
            continue
        kept.append(row)
    return kept


def _amc_bridge_sources():
    """Live Fandango CSV plus any rotated archives (archive-aware, like the
    other canonical readers)."""
    paths = [FANDANGO_SNAPSHOTS_CSV] if os.path.exists(FANDANGO_SNAPSHOTS_CSV) else []
    # archive dir beside the CSV (not DATA_DIR): a test or tool that points
    # FANDANGO_SNAPSHOTS_CSV elsewhere must not pick up the real archives.
    paths += sorted(glob.glob(os.path.join(os.path.dirname(FANDANGO_SNAPSHOTS_CSV), "fandango-archive", "*.csv.gz")))
    for path in paths:
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", newline="") as f:
            yield csv.DictReader(f)


def _amc_bridge_weekends():
    out = set()
    for reader in _amc_bridge_sources():
        for row in reader:
            if (row.get("chain") or "").strip().upper() == "AMC" and row.get("weekend_of"):
                out.add(row["weekend_of"])
    return sorted(out)


def merge_amc_bridge_rows(data, native_keys, weekend_of, through_date=None,
                          cohort_sets=None, model_cohorts=None):
    """Append AMC-bridge rows into the AMC snapshot data (see
    select_amc_bridge_rows). The bridge exists because AMC's own seat route
    went Cloudflare-dark for datacenter egress on 2026-09-02; Fandango serves
    the same AMC seat maps (chainCode=AMC) and the lane writes them with the
    AMC lane's canonical theatre names, so every downstream consumer keyed on
    theatre_name (cohorts, coverage denominators, tz reference) just works.
    Returns the number of rows merged."""
    cohort_sets = cohort_sets if cohort_sets is not None else load_theatre_cohort_sets()
    model_cohorts = model_cohorts if model_cohorts is not None else active_model_cohorts()
    candidates = []
    for reader in _amc_bridge_sources():
        for row in reader:
            if (row.get("chain") or "").strip().upper() != "AMC":
                continue
            if (row.get("weekend_of") or "") != weekend_of:
                continue
            movie = row.get("movie_title", "")
            show_date = row.get("show_date", "")
            if not movie or not show_date:
                continue
            snapshot_date = (row.get("snapshot_time", "") or "")[:10]
            if through_date and (not snapshot_date or snapshot_date > through_date):
                continue
            if not model_allows_theatre(row.get("theatre_name", ""),
                                        cohort_sets=cohort_sets,
                                        model_cohorts=model_cohorts):
                continue
            candidates.append(row)
    merged = 0
    for row in select_amc_bridge_rows(candidates, native_keys):
        data.setdefault(row["movie_title"], {}).setdefault(row["show_date"], []).append(row)
        merged += 1
    if merged:
        print(f"↷ AMC snapshot layer: +{merged} AMC-bridge rows (Fandango chainCode=AMC) "
              f"for theatre-dates the native AMC lane did not read")
    return merged


def daypart_profile_from_rows(rows, *, source=None):
    """Summarize showtime daypart shape from regular or snapshot rows."""
    theatre_hours = {}
    for row in rows or []:
        theatre_name = (row.get("theatre_name") or "").strip()
        if not theatre_name:
            continue
        parsed_hour = _parse_showtime_hour(row.get("showtime", ""))
        if parsed_hour is None:
            continue
        theatre_hours.setdefault(theatre_name, []).append(parsed_hour)
    return daypart_profile_from_theatre_hours(theatre_hours, source=source)


# SUNDAY RATIO (2026-10-18). Once Friday and Saturday are reported, Sunday
# is the only unknown and Sunday/Saturday is remarkably stable: 42 recorded
# openings, median 0.74, p10-p90 0.66-0.88 (family 0.83). The snapshot layer's
# Sunday swung 0.46x-1.27x Saturday on the same films. On the 11 live
# after-Saturday calls (2026-09-25..10-16, leave-one-out) the ratio cut the
# weekend error from 6.6% to 1.5% MAE (max 15.7% -> 3.2%).
# SUNDAY_RATIO_MODE=off restores the snapshot Sunday.
SUNDAY_RATIO_MODE = (os.environ.get("SUNDAY_RATIO_MODE") or "on").strip().lower()
# CHAIN CENSUS (Phase C, 2026-10-27, chain_census.py): every chain's counted
# post-show seats priced and pooled. On a played, unreported day the pooled
# estimate pulls the day's domestic mid toward it (CHAIN_CENSUS_WEIGHT of the
# log move) and, with CHAIN_CENSUS_CARRY on, the same factor scales the
# still-projected days — the film's chain mix on Friday is its mix all
# weekend. Backtest (shares fit on earlier weekends only): after-Friday
# weekend MAE 18.9 -> 11.5% (n=9 census-era films; full-history mature
# 16.7 -> 14.1%, only the 6 census-era films move, all closer); after-
# Saturday 7.1 -> 4.5% (n=10). CHAIN_CENSUS_MODE=off restores the AMC-only
# assembly.
CHAIN_CENSUS_MODE = (os.environ.get("CHAIN_CENSUS_MODE") or "on").strip().lower()
CHAIN_CENSUS_WEIGHT = float(os.environ.get("CHAIN_CENSUS_WEIGHT") or 0.5)
CHAIN_CENSUS_CARRY = (os.environ.get("CHAIN_CENSUS_CARRY") or "on").strip().lower() == "on"
_CHAIN_CENSUS_DATA = None
SUNDAY_RATIO_SHRINK = 8.0
SUNDAY_RATIO_MIN_FILMS = 10


# SUNDAY FROM SEATS (2026-10-18). Once Sunday's AMC finals are counted
# (Mon 07Z, hours before the reported Sunday), Sunday gross = Saturday gross x
# (Sunday final seats / Saturday final seats) x SUNDAY_SEAT_PRICE_K — the seat
# ratio runs ~7% above the gross ratio (cheaper Sunday matinee mix). 35 films,
# leave-one-out Sunday error: flat ratio 9.6% mean / 6.5% median; seats
# guarded at |log(seat/norm)| <= 0.20: 7.6% / 4.0%. Unguarded seats blew up on
# incomplete or duplicated Sunday seat files (Super Troopers 3 1.42x,
# Practical Magic 2 1.60x vs 0.66-0.72 actual), so a seat ratio far from the
# norm falls back to the norm. Sunday PRE-SALES (Saturday night) do not
# predict the ratio (37 films, correlation ~0), so before the finals the
# historical ratio stands.
SUNDAY_SEAT_PRICE_K = 0.93
SUNDAY_SEAT_GUARD = 0.20
SUNDAY_SEAT_BAND = 0.08
SUNDAY_SEAT_MIN_THEATRE_PARITY = 0.80


def sunday_seat_ratio(saturday_detail, sunday_detail, norm_ratio):
    """Seat-derived Sunday/Saturday gross ratio, or None (no finals / implausible)."""
    if not saturday_detail or not sunday_detail or not norm_ratio:
        return None
    if sunday_detail.get("actual_override") and not sunday_detail.get("sold_seats"):
        return None
    sat_seats = _positive_float(saturday_detail.get("sold_seats"))
    sun_seats = _positive_float(sunday_detail.get("sold_seats"))
    sat_th = _positive_float(saturday_detail.get("n_theatres"))
    sun_th = _positive_float(sunday_detail.get("n_theatres"))
    if not sat_seats or not sun_seats or not sat_th or not sun_th:
        return None
    if sun_th < SUNDAY_SEAT_MIN_THEATRE_PARITY * sat_th or sat_th < SUNDAY_SEAT_MIN_THEATRE_PARITY * sun_th:
        return None
    ratio = sun_seats / sat_seats * SUNDAY_SEAT_PRICE_K
    if abs(log(ratio / norm_ratio)) > SUNDAY_SEAT_GUARD:
        return None
    return {"ratio": ratio, "sunday_seats": sun_seats, "saturday_seats": sat_seats}


def sunday_saturday_ratio(cal, audience_type=None, exclude=None):
    """{"ratio", "low", "high", "n", "basis"} from recorded daily actuals.

    Audience-class median shrunk toward the global median (k=SUNDAY_RATIO_SHRINK);
    the band is the global p10/p90 scaled to the class ratio. `exclude` =
    (weekend_of, movie) keeps a replayed film out of its own fit."""
    rows = []
    try:
        metadata = load_movie_metadata()
    except Exception:
        metadata = {}
    for entry in (cal or {}).get("history", []) or []:
        if exclude and (entry.get("weekend_of"), entry.get("movie")) == tuple(exclude):
            continue
        daily = entry.get("daily_actuals") or {}
        sat = _positive_float(daily.get("Saturday"))
        sun = _positive_float(daily.get("Sunday"))
        if not sat or not sun:
            continue
        meta = metadata_for_movie(entry.get("movie", ""), metadata)
        rows.append((sun / sat, (getattr(meta, "audience_type", "") or "").strip()))
    if len(rows) < SUNDAY_RATIO_MIN_FILMS:
        return None
    ratios = sorted(r for r, _ in rows)
    global_median = statistics.median(ratios)
    p10 = ratios[max(0, int(0.10 * len(ratios)))]
    p90 = ratios[min(len(ratios) - 1, int(0.90 * len(ratios)))]
    aud = (audience_type or "").strip()
    cls = [r for r, a in rows if aud and a == aud]
    ratio = global_median
    basis = f"median of {len(ratios)} openings"
    if cls:
        n = len(cls)
        ratio = (n * statistics.median(cls) + SUNDAY_RATIO_SHRINK * global_median) / (
            n + SUNDAY_RATIO_SHRINK)
        basis = f"{aud} n={n} shrunk to {len(ratios)}-film median {global_median:.2f}"
    scale = ratio / global_median if global_median else 1.0
    return {"ratio": ratio, "low": p10 * scale, "high": p90 * scale,
            "n": len(ratios), "basis": basis}


def daypart_profile_from_theatre_hours(theatre_hours, *, source=None):
    """Summarize showtime daypart shape from theatre → hour lists."""
    n_theatres = len(theatre_hours)
    if not n_theatres:
        return {}
    all_hours = [hour for hours in theatre_hours.values() for hour in hours]
    if not all_hours:
        return {}
    full_day_theatres = sum(
        1
        for hours in theatre_hours.values()
        if min(hours) <= WEEKEND_FULL_DAY_LATEST_EARLY_HOUR
    )
    profile = {
        "n_theatres": n_theatres,
        "avg_showings": len(all_hours) / n_theatres,
        "earliest_showtime_hour": min(all_hours),
        "full_day_window_coverage_ratio": full_day_theatres / n_theatres,
    }
    if source:
        profile["source"] = source
    return profile


def combine_daypart_profiles(*profiles):
    """Combine schedule evidence, preserving early-showtime evidence.

    Phase 1 link caches can be rebuilt after early showtimes roll off. Snapshot
    rows preserve the schedule seen before the day started, so any reliable
    profile that proves early showtimes existed should influence daypart
    coverage.
    """
    usable = [
        profile for profile in profiles
        if profile and profile.get("n_theatres", 0) >= WEEKEND_SCHEDULE_PROFILE_MIN_THEATRES
    ]
    if not usable:
        usable = [profile for profile in profiles if profile]
    if not usable:
        return {}
    earliest_values = [
        profile.get("earliest_showtime_hour")
        for profile in usable
        if profile.get("earliest_showtime_hour") is not None
    ]
    combined = {
        "n_theatres": max(profile.get("n_theatres", 0) for profile in usable),
        "avg_showings": max(profile.get("avg_showings", 0) for profile in usable),
        "full_day_window_coverage_ratio": max(
            profile.get("full_day_window_coverage_ratio", 0)
            for profile in usable
        ),
        "source": "+".join(
            sorted({
                str(profile.get("source") or "unknown")
                for profile in usable
            })
        ),
    }
    if earliest_values:
        combined["earliest_showtime_hour"] = min(earliest_values)
    return combined


def load_showtime_link_daypart_profiles(weekend_of=None):
    """Summarize Phase 1 scheduled showtime shape by movie/date.

    The regular scrape can only collect seat maps for showtimes Phase 1 found.
    If Phase 1 itself found no morning/noon Saturday shows for a niche title,
    that is a release schedule signal, not missing regular scrape coverage.
    """
    if not os.path.exists(SHOWTIME_LINKS_JSON):
        return {}
    try:
        with open(SHOWTIME_LINKS_JSON, "r") as f:
            links = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}

    links_weekend = links.get("weekend_of") or links.get("date")
    if weekend_of and links_weekend and links_weekend != weekend_of:
        return {}

    cohort_sets = load_theatre_cohort_sets()
    model_cohorts = active_model_cohorts()
    by_movie_date = {}
    for theatre_name, theatre_entry in (links.get("theatres") or {}).items():
        if not model_allows_theatre(
            theatre_name,
            cohort_sets=cohort_sets,
            model_cohorts=model_cohorts,
        ):
            continue
        for date_str, date_entry in (theatre_entry.get("dates") or {}).items():
            movies = date_entry.get("movies") or {}
            for movie, showtimes in movies.items():
                if not movie or not isinstance(showtimes, list):
                    continue
                hours = [
                    hour
                    for hour in (
                        _parse_showtime_hour(show.get("showtime", ""))
                        for show in showtimes
                        if isinstance(show, dict)
                    )
                    if hour is not None
                ]
                if not hours:
                    continue
                key = (movie, date_str)
                profile = by_movie_date.setdefault(
                    key,
                    {
                        "theatres": {},
                    },
                )
                profile["theatres"][theatre_name] = hours

    profiles = {}
    for (movie, date_str), profile in by_movie_date.items():
        daypart_profile = daypart_profile_from_theatre_hours(
            profile.get("theatres") or {},
            source="showtime_links",
        )
        if daypart_profile:
            profiles.setdefault(movie, {})[date_str] = daypart_profile
    return profiles


def normalize_opening_day_name(value):
    """Return canonical opening-weekend day name for manual/report inputs."""
    raw = (value or "").strip().lower()
    raw = re.sub(r"[^a-z]+", "", raw)
    return OPENING_DAY_ALIASES.get(raw)


def _movie_lookup_key(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def fold_title_spellings(mapping):
    """Merge {movie: {show_date: [rows]}} entries whose titles differ only in
    case/punctuation onto one spelling (the one with the most rows).

    2026-11-26 audit: Polymarket lists "Focker-In-Law", the release calendar
    "Focker In-Law". Cinemark/Fandango-bridge rows were stored under both, and
    prediction_movie_names kept whichever came first — the forecast read 14
    snapshot rows and silently dropped the other 73."""
    if not isinstance(mapping, dict):
        return mapping
    groups = {}
    for title in mapping:
        groups.setdefault(_movie_lookup_key(title) or title, []).append(title)
    if all(len(titles) == 1 for titles in groups.values()):
        return mapping

    def size(value):
        if isinstance(value, dict):
            return sum(len(v) if hasattr(v, "__len__") else 1 for v in value.values())
        return len(value) if hasattr(value, "__len__") else 1

    out = {}
    for titles in groups.values():
        if len(titles) == 1:
            out[titles[0]] = mapping[titles[0]]
            continue
        canonical = max(titles, key=lambda t: (size(mapping[t]), -titles.index(t)))
        merged = {}
        for title in [canonical] + [t for t in titles if t != canonical]:
            value = mapping[title]
            if not isinstance(value, dict):
                merged = value if title == canonical else merged
                continue
            for day, rows in value.items():
                if isinstance(rows, list):
                    merged.setdefault(day, []).extend(rows)
                else:
                    merged.setdefault(day, rows)
        out[canonical] = merged
    return out


def movie_mapping_get(mapping, movie, default=None):
    """Fetch a movie-keyed side input with punctuation/case-tolerant matching."""
    if not isinstance(mapping, dict):
        return default
    if movie in mapping:
        return mapping[movie]
    target_key = _movie_lookup_key(movie)
    if not target_key:
        return default
    for title, value in mapping.items():
        if _movie_lookup_key(title) == target_key:
            return value
    return default


def load_daily_actual_overrides(weekend_of=None, through_date=None):
    """Load reported partial actuals, e.g. Thursday previews.

    These are known daily grosses used as forecast inputs. They are not final
    opening-weekend actuals and should not be written into calibration history
    until the full weekend settles.
    """
    if not os.path.exists(DAILY_ACTUALS_CSV):
        return {}

    with open(DAILY_ACTUALS_CSV, "r") as f:
        rows = list(csv.DictReader(f))

    if weekend_of is None:
        weekends = sorted({
            row.get("weekend_of", "")
            for row in rows
            if row.get("weekend_of")
        })
        weekend_of = weekends[-1] if weekends else _current_weekend_friday()

    selected = {}
    for idx, row in enumerate(rows):
        if not independent_daily_override(row):
            continue
        row_weekend = row.get("weekend_of", "")
        if row_weekend and row_weekend != weekend_of:
            continue
        as_of_date = row.get("as_of_date", "") or row.get("reported_date", "")
        if through_date and as_of_date and as_of_date > through_date:
            continue
        movie = (row.get("movie_title", "") or "").strip()
        day_name = normalize_opening_day_name(
            row.get("day_of_week", "") or row.get("day", "")
        )
        gross_m = _positive_float(row.get("gross_m", "") or row.get("gross", ""))
        if not movie or not day_name or gross_m is None:
            continue
        movie_bucket = selected.setdefault(movie, {})
        candidate = {
            "gross_m": gross_m,
            "source": row.get("source", ""),
            "status": row.get("status", ""),
            "as_of_date": as_of_date,
            "notes": row.get("notes", ""),
            "_sort_key": (as_of_date or "", idx),
        }
        existing = movie_bucket.get(day_name)
        if not existing or candidate["_sort_key"] >= existing.get("_sort_key", ("", -1)):
            movie_bucket[day_name] = candidate

    for movie_bucket in selected.values():
        for actual in movie_bucket.values():
            actual.pop("_sort_key", None)
    return selected


def seat_data_weekend_of(movie_seat_data):
    """Infer the opening-weekend key from one movie's loaded seat rows."""
    weekends = sorted({
        row.get("weekend_of", "")
        for rows in movie_seat_data.values()
        for row in rows
        if row.get("weekend_of")
    })
    return weekends[-1] if weekends else _current_weekend_friday()


def filter_seat_data_through(seat_data, through_date=None):
    """Drop seat rows after through_date for clean historical replay."""
    if not through_date:
        return seat_data
    filtered = {}
    for movie, dates in seat_data.items():
        kept_dates = {
            date: rows
            for date, rows in dates.items()
            if date <= through_date
        }
        if kept_dates:
            filtered[movie] = kept_dates
    return filtered


_NOTES_WEEKEND_RE = re.compile(r"weekend_of=(\d{4}-\d{2}-\d{2})")


def weekend_from_notes(notes):
    """The collection-weekend stamp in a polymarket-markets.csv notes field,
    or "". Notes read "weekend_of=2026-11-06; settlement_rules=..." since
    2026-09-23; taking everything after the first "=" (the reader until
    2026-11-05) yielded "2026-11-06; settlement_rules=..." and matched no
    weekend, so predict/calibrate/the backtests saw no market rows, the
    Mon-Wed CSV fallback found no films, and the ghost-film guard was blind."""
    m = _NOTES_WEEKEND_RE.search(notes or "")
    return m.group(1) if m else ""


def _is_multi_title_poly_row(row):
    """True for a combined ("A" + "B") or head-to-head market row.

    Those settle on two films' sum or difference, so they are not one film's
    bracket ladder. Rows saved before the scraper skipped them sat under the
    first film's title and could win its event pick (Dune: Part Three's EV read
    ~$450M -- the Dune + Avengers combined ladder -- Dec 2026)."""
    slug = (row.get("market_url", "") or "").rstrip("/").rsplit("/", 1)[-1].lower()
    if "combined" in slug or "-vs-" in slug:
        return True
    question = (row.get("market_question", "") or "").replace("\u201c", '"').replace("\u201d", '"')
    outside = re.sub(r'"[^"]+"', " ", question).lower()
    return question.count('"') >= 4 and ("+" in outside or bool(re.search(r"\b(?:combined|vs\.?)\b", outside)))


def load_polymarket_data(weekend_of=None, through_date=None):
    """Load Polymarket bracket rows for one opening weekend, deduped by market.

    The CSV is append-only and may contain multiple snapshots of the same
    bracket market across several days. For prediction we want the latest
    snapshot per market for the target weekend, not every historical row.
    If through_date is set, ignore snapshots after that date for replay.
    """
    if not os.path.exists(POLY_CSV):
        return {}

    rows = []
    with open(POLY_CSV, "r") as f:
        for idx, row in enumerate(csv.DictReader(f)):
            movie = row.get("movie_title", "")
            if not movie:
                continue
            if _is_multi_title_poly_row(row):
                continue
            date_str = row.get("date", "").strip()
            if through_date and date_str and date_str > through_date:
                continue
            # Prefer the explicit collection-weekend stamp (notes column,
            # "weekend_of=YYYY-MM-DD", written since 2026-08-23): the legacy
            # observation-date mapping sends Mon-Wed rows for the UPCOMING
            # weekend to the PRIOR Friday (dependency audit D6).
            row_weekend = weekend_from_notes(row.get("notes"))
            if not row_weekend:
                row_weekend = _opening_weekend_for_date(date_str) if date_str else ""
            rows.append((idx, row, row_weekend, date_str))

    if weekend_of is None:
        weekends = [row_weekend for _, _, row_weekend, _ in rows if row_weekend]
        weekend_of = max(weekends) if weekends else _current_weekend_friday()

    latest_rows = {}
    for idx, row, row_weekend, date_str in rows:
        if row_weekend and row_weekend != weekend_of:
            continue
        movie = row.get("movie_title", "")
        market_key = row.get("market_id", "") or row.get("market_question", "")
        if not movie or not market_key:
            continue
        dedupe_key = (movie, market_key)
        sort_key = (date_str, idx)
        prev = latest_rows.get(dedupe_key)
        if not prev or sort_key >= prev[0]:
            latest_rows[dedupe_key] = (sort_key, row)

    event_groups = {}
    for sort_key, row in latest_rows.values():
        movie = row["movie_title"]
        event_url = row.get("market_url", "")
        event_groups.setdefault(movie, {}).setdefault(event_url, []).append((sort_key, row))

    data = {}
    for movie, groups in event_groups.items():
        # Polymarket can replace an event with a new strike ladder mid-weekend
        # (for example, a higher-strikes event after the first ladder gets blown
        # through). Use one coherent event set per movie: latest snapshot wins,
        # with bracket count and volume as tie-breakers.
        def group_score(item):
            _, group_rows = item
            latest_sort = max(sort_key for sort_key, _ in group_rows)
            total_volume = sum(float(row.get("volume", 0) or 0) for _, row in group_rows)
            return latest_sort, len(group_rows), total_volume

        _, best_rows = max(groups.items(), key=group_score)
        data[movie] = [row for _, row in sorted(best_rows)]
    return data


def _social_float(row, fields, default=0.0):
    for field in fields:
        value = (row.get(field, "") or "").strip()
        if value == "":
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return default


def _social_date(row):
    """Best-effort YYYY-MM-DD timestamp for social signal rows."""
    for field in ("as_of_date", "date", "snapshot_date", "collected_at", "timestamp"):
        value = (row.get(field, "") or "").strip()
        if value:
            return value[:10]
    return ""


def _normalize_social_score(value):
    """Normalize manual sentiment/buzz scores to -1..1.

    Accepted conventions:
      - -1..1: native normalized score
      - 0..100: 50 is neutral
      - -100..100: percentage-style score
    """
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    if -1.0 <= score <= 1.0:
        return _clamp(score, -1.0, 1.0)
    if 0.0 <= score <= 100.0:
        return _clamp((score - 50.0) / 50.0, -1.0, 1.0)
    if -100.0 <= score <= 100.0:
        return _clamp(score / 100.0, -1.0, 1.0)
    return None


def _social_sentiment_from_row(row):
    explicit = (row.get("sentiment_score", "") or "").strip()
    if explicit != "":
        normalized = _normalize_social_score(explicit)
        if normalized is not None:
            return normalized

    positive = _social_float(row, ("positive_mentions", "positive", "pos"), 0.0)
    negative = _social_float(row, ("negative_mentions", "negative", "neg"), 0.0)
    neutral = _social_float(row, ("neutral_mentions", "neutral"), 0.0)
    denom = positive + negative + neutral
    if denom <= 0:
        denom = positive + negative
    if denom <= 0:
        return 0.0
    return _clamp((positive - negative) / denom, -1.0, 1.0)


def _social_reach_from_row(row):
    """Return a weighted activity proxy across common platform fields."""
    mentions = _social_float(row, ("mentions", "posts", "videos", "items"), 0.0)
    engagement = _social_float(row, ("engagement", "interactions"), 0.0)
    views = _social_float(row, ("views", "video_views", "impressions"), 0.0)
    social_media_universe_m = _social_float(
        row,
        ("social_media_universe_m", "smu_m", "social_media_universe"),
        0.0,
    )
    likes = _social_float(row, ("likes",), 0.0)
    comments = _social_float(row, ("comments", "replies"), 0.0)
    shares = _social_float(row, ("shares", "reposts", "retweets"), 0.0)
    return max(
        0.0,
        mentions
        + engagement / 25.0
        + views / 1000.0
        + social_media_universe_m * 1000.0
        + likes / 50.0
        + comments / 10.0
        + shares / 10.0,
    )


def load_social_signal_data(weekend_of=None, through_date=None):
    """Load optional social buzz/sentiment rows grouped by movie.

    `social-signals.csv` is intentionally data-source agnostic. It can hold
    manual or automated platform snapshots from TikTok, X, Reddit, YouTube,
    Google Trends, RelishMix-style exports, etc. Prediction uses the latest row
    per movie/platform/source, then compares total reach against other movies in
    the same file/weekend. If the file is absent or has no usable rows, the
    social layer is neutral and forecast math is unchanged.
    """
    if not os.path.exists(SOCIAL_SIGNALS_CSV):
        return {}

    rows = []
    with open(SOCIAL_SIGNALS_CSV, "r") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader):
            movie = (row.get("movie_title") or row.get("movie") or "").strip()
            if not movie:
                continue
            row_weekend = (row.get("weekend_of") or "").strip()
            if weekend_of and row_weekend and row_weekend != weekend_of:
                continue
            row_date = _social_date(row)
            if through_date:
                if not row_date or row_date > through_date:
                    continue
            row["movie_title"] = movie
            rows.append((idx, row_date, row))

    if weekend_of is None:
        weekends = [
            row.get("weekend_of", "")
            for _, _, row in rows
            if row.get("weekend_of")
        ]
        weekend_of = max(weekends) if weekends else _current_weekend_friday()

    latest_rows = {}
    for idx, row_date, row in rows:
        row_weekend = (row.get("weekend_of") or "").strip()
        if row_weekend and row_weekend != weekend_of:
            continue
        movie = row["movie_title"]
        platform = (row.get("platform") or "unknown").strip().lower()
        source = (row.get("source") or row.get("source_url") or "").strip().lower()
        dedupe_key = (movie.lower(), platform, source)
        sort_key = (row_date, idx)
        prev = latest_rows.get(dedupe_key)
        if not prev or sort_key >= prev[0]:
            latest_rows[dedupe_key] = (sort_key, row)

    grouped = {}
    for _, row in latest_rows.values():
        movie = row["movie_title"]
        reach = _social_reach_from_row(row)
        sentiment = _social_sentiment_from_row(row)
        explicit_buzz = _normalize_social_score((row.get("buzz_score") or "").strip())
        social_media_universe_m = _social_float(
            row,
            ("social_media_universe_m", "smu_m", "social_media_universe"),
            0.0,
        )
        grouped.setdefault(movie, []).append({
            "row": row,
            "reach": reach,
            "sentiment": sentiment,
            "explicit_buzz": explicit_buzz,
            "social_media_universe_m": social_media_universe_m,
            "platform": (row.get("platform") or "unknown").strip() or "unknown",
        })

    aggregates = {}
    reaches = []
    for movie, items in grouped.items():
        reach = sum(item["reach"] for item in items)
        if reach > 0:
            reaches.append(reach)
        weight_total = sum(max(item["reach"], 1.0) for item in items)
        sentiment = (
            sum(item["sentiment"] * max(item["reach"], 1.0) for item in items) / weight_total
            if weight_total > 0 else 0.0
        )
        buzz_scores = [
            (item["explicit_buzz"], max(item["reach"], 1.0))
            for item in items
            if item["explicit_buzz"] is not None
        ]
        explicit_buzz = (
            sum(score * weight for score, weight in buzz_scores) /
            sum(weight for _, weight in buzz_scores)
            if buzz_scores else None
        )
        platforms = sorted({item["platform"] for item in items})
        social_media_universe_m = max(
            float(item.get("social_media_universe_m") or 0.0)
            for item in items
        )
        quality = _clamp(
            (log(1.0 + max(reach, 0.0)) / log(1.0 + 25_000.0) if reach > 0 else 0.0)
            * _clamp(0.50 + 0.20 * len(platforms), 0.50, 1.0),
            0.0,
            1.0,
        )
        aggregates[movie] = {
            "movie": movie,
            "weekend_of": weekend_of,
            "rows": len(items),
            "platforms": platforms,
            "reach": reach,
            "sentiment_score": _clamp(sentiment, -1.0, 1.0),
            "explicit_buzz_score": explicit_buzz,
            "signal_quality": quality,
            "social_media_universe_m": round(social_media_universe_m, 3),
        }

    baseline = statistics.median(reaches) if len(reaches) >= 2 else None
    for signal in aggregates.values():
        if signal["explicit_buzz_score"] is not None:
            buzz = signal["explicit_buzz_score"]
            source = "explicit"
        elif baseline and signal["reach"] > 0:
            buzz = _clamp(log(signal["reach"] / baseline) / log(4.0), -1.0, 1.0)
            source = "relative-volume"
        else:
            buzz = 0.0
            source = "neutral"
        signal["buzz_score"] = round(_clamp(buzz, -1.0, 1.0), 4)
        signal["buzz_source"] = source
        signal["sentiment_score"] = round(signal["sentiment_score"], 4)
        signal["signal_quality"] = round(signal["signal_quality"], 4)
    return aggregates


def load_calibration():
    """Load calibration.json or return defaults."""
    if os.path.exists(CALIBRATION_JSON):
        with open(CALIBRATION_JSON, "r") as f:
            cal = json.load(f)
    else:
        cal = {
        "history": [],
        "calibration_factors": {
            "amc_market_share": DEFAULT_AMC_MARKET_SHARE,
            "overall_scale_factor": 1.0,
            "day_weights": DAY_WEIGHTS_DEFAULT,
            "snapshot_to_day_scale_factors": {
                day: 1.0 for day in OPENING_WEEKEND_DAYS
            },
            "snapshot_to_lead_scale_factors": {
                bucket: 1.0 for bucket in SNAPSHOT_LEAD_BUCKETS
            },
            "format_scale_factors": {},
            "historical_accuracy": [],
            "last_updated": None,
        }
        }
    return sanitize_calibration(
        cal,
        day_weights_default=DAY_WEIGHTS_DEFAULT,
        default_market_share=DEFAULT_AMC_MARKET_SHARE,
    )


def load_frozen_calibration(weekend_of):
    """Load a pre-actual calibration freeze for live-model replay."""
    cal = load_calibration_freeze(DATA_DIR, weekend_of)
    return sanitize_calibration(
        cal,
        day_weights_default=DAY_WEIGHTS_DEFAULT,
        default_market_share=DEFAULT_AMC_MARKET_SHARE,
    )


def save_calibration(cal):
    """Save calibration.json atomically (temp file + rename), so a crash or
    concurrent writer mid-dump can never leave the file truncated."""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp_path = CALIBRATION_JSON + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(cal, f, indent=2)
    os.replace(tmp_path, CALIBRATION_JSON)


def load_theatre_counts():
    """Load national theatre counts from theatre-counts.json (scraped from BOM).

    STALENESS GATE (dependency audit D5, 2026-08-23): the file is pruned and
    re-stamped per collection window, but this loader served whatever it held
    with no weekend check — and national_theatre_count_for_movie does substring
    fuzzy matching, so a stale file could hand a franchise sequel LAST
    weekend's count as a fresh footprint factor (and via calibrate, into
    predicted_mid — calibration ground truth). A file whose _updated stamp
    maps to a different weekend than the current one now yields {}, which
    every consumer already handles via the metadata fallback.
    """
    if os.path.exists(THEATRE_COUNTS_JSON):
        with open(THEATRE_COUNTS_JSON) as f:
            data = json.load(f)
        updated = str(data.get("_updated") or "")
        if updated:
            try:
                updated_dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                try:
                    from scraper import opening_weekend_friday
                    updated_weekend = opening_weekend_friday(
                        updated_dt.replace(tzinfo=None))
                except ImportError:
                    # scraper unavailable (heavy deps): keep the pre-gate
                    # behaviour rather than misclassify with a reimplementation
                    updated_weekend = _current_weekend_friday()
                if updated_weekend != _current_weekend_friday():
                    return {}
            except (ValueError, TypeError):
                return {}
        return {k: v for k, v in data.items() if not k.startswith("_")}
    return {}


def national_theatre_count_for_movie(movie, theatre_counts, metadata=None):
    """BOM theatre count for a movie: theatre-counts.json (keyed by our own
    tracked titles, punctuation/case-tolerant) else the metadata row.

    The substring fallback ("Jimmy" ⊂ "Jimmy and Me") went 2026-11-03: the
    counts file is written under our titles, so an exact key is the only
    legitimate hit, and the chart-side matcher had just handed The Cat in the
    Hat another film's 1,112 theatres (footprint 0.77 instead of ~0.98)."""
    nat_count = movie_mapping_get(theatre_counts, movie)
    if nat_count:
        return nat_count
    if metadata:
        target = metadata_for_movie(movie, metadata)
        if target and target.national_theatre_count:
            return target.national_theatre_count
    return None


def national_release_footprint_factor(national_theatre_count,
                                      baseline=NATIONAL_WIDE_RELEASE_BASELINE_THEATRES):
    """Capacity modifier from national theatre count.

    The AMC model is calibrated from wide-release outcomes, so a reported
    national count should not become an independent gross extrapolation. Use it
    as a bounded footprint modifier instead: sub-wide releases get a drag
    versus a 3,600-4,200-theatre release, while very wide releases get only a
    small upside because seat occupancy/showtime density already carry demand.
    """
    if baseline == NATIONAL_WIDE_RELEASE_BASELINE_THEATRES:
        return release_footprint_factor(national_theatre_count)

    count = _positive_float(national_theatre_count)
    baseline = _positive_float(baseline)
    if not count or not baseline:
        return 1.0
    baseline_factor = release_footprint_factor(baseline)
    if baseline_factor <= 0:
        return 1.0
    return _clamp(
        release_footprint_factor(count) / baseline_factor,
        NATIONAL_FOOTPRINT_MIN_FACTOR,
        NATIONAL_FOOTPRINT_MAX_FACTOR,
    )


# ── Stage A: Per-Theatre Daily Revenue ───────────────────────────────────────

def time_multiplier(row):
    """Estimate multiplier based on minutes_after_showtime from the CSV.

    Negative = scraped before show started (still selling tickets).
    Zero or positive = scraped after show started (occupancy is near-final).
    """
    # Use _parse_numeric so float-formatted cells (e.g. "96.0" from Excel
    # edits) don't silently fall back to delta=0 and misroute the row into
    # the post-showtime bucket.
    delta = _parse_numeric(row.get("minutes_after_showtime", 0), default=0)

    if delta < -MAX_REASONABLE_PRE_SHOW_MINUTES:
        return 1.0
    elif delta < -120:
        return 1.6   # >2h before showtime — occupancy will grow significantly
    elif delta < -60:
        return 1.3
    elif delta < 0:
        return 1.1   # <1h before — nearly final
    else:
        return 1.0   # after showtime — actual attendance


def infer_format_rank(row):
    """Infer format_rank from format string or auditorium_type if not present."""
    if row.get("format_rank"):
        try:
            return int(row["format_rank"])
        except (ValueError, TypeError):
            pass
    # Fall back to auditorium_type or format field
    fmt = (row.get("format") or row.get("auditorium_type") or
           row.get("auditorium_name") or "").lower()
    if "imax with laser" in fmt:
        return 7
    elif "imax" in fmt:
        return 6
    elif "dolby" in fmt:
        return 5
    elif "prime" in fmt:
        return 4
    elif "xl" in fmt:
        return 3
    elif "laser" in fmt:
        return 2
    return 1  # standard/digital


def _parse_numeric(value, default=0):
    """Coerce CSV cells like '96.0' or '' to ints without crashing on floats."""
    if value in (None, ""):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def estimate_theatre_daily_revenue(row, cal):
    """Stage A: revenue for ONE captured evening showtime (one CSV row).

    A CSV row = a single (theatre, movie, format, showtime) snapshot. This
    returns the *actual* revenue of THAT specific show:

        revenue = projected_occupancy × auditorium_seats × format_ticket_price

    No deflators. The row is real data — observed seats sold at observed
    showtime — so we don't deflate it toward a hypothetical day-average.
    `time_multiplier` projects pre-showtime occupancy forward to showtime,
    which IS legitimate (tickets keep selling until lights down).

    The caller (predict_movie) sums these per-row revenues per theatre/day.
    Friday's late-day sample is scaled to full-day; Saturday/Sunday 10am-11pm
    samples are treated as full-day coverage.
    """
    total_seats = _parse_numeric(row.get("total_seats", 0))
    seats_sold = _parse_numeric(row.get("seats_sold", 0))

    # Detect data format: new collect.py vs old scraper
    has_seat_map_field = row.get("has_seat_map", "")
    has_seat_map = has_seat_map_field.lower() in ("true", "1", "yes") if has_seat_map_field else (total_seats > 0)

    is_sold_out = row.get("is_sold_out", "").lower() in ("true", "1", "yes")
    is_almost_sold = row.get("is_almost_sold_out", "").lower() in ("true", "1", "yes")
    format_rank = infer_format_rank(row)

    # Ticket price — explicit per-row override wins; otherwise format-aware.
    raw_price = row.get("adult_ticket_price", "") or row.get("ticket_price_estimate", "")
    try:
        ticket_price = float(raw_price) if raw_price else None
    except (ValueError, TypeError):
        ticket_price = None
    if ticket_price is None:
        ticket_price = price_for_row(row, format_rank, row.get("weekend_of"))

    # Occupancy
    if has_seat_map and total_seats > 0:
        observed_occ = seats_sold / total_seats
    elif is_sold_out:
        observed_occ = 0.95
        total_seats = DEFAULT_SEATS_PER_SHOW
    elif is_almost_sold:
        observed_occ = 0.80
        total_seats = DEFAULT_SEATS_PER_SHOW
    elif total_seats > 0 and seats_sold >= 0:
        # Old format: has seat data even without explicit has_seat_map flag
        observed_occ = seats_sold / total_seats
    else:
        return None  # can't estimate without data

    # Project pre-showtime occupancy forward to showtime (tickets keep
    # selling). Negative delta = scraped before show; positive = after.
    time_mult = time_multiplier(row)
    projected_occ = min(1.0, observed_occ * time_mult)

    revenue_per_showtime = projected_occ * total_seats * ticket_price

    return {
        "revenue": revenue_per_showtime,
        "projected_occ": projected_occ,
        "observed_occ": observed_occ,
        "time_mult": time_mult,
        "total_seats": total_seats,
        "ticket_price": ticket_price,
        "format_rank": format_rank,
        "theatre_name": row.get("theatre_name", "?"),
        "format": row.get("format", "") or row.get("auditorium_type", "") or row.get("auditorium_name", "") or "?",
        "has_seat_map": has_seat_map,
    }


# ── Stage B: Sum All AMC Theatres ────────────────────────────────────────────

def sum_amc_theatres(theatre_results):
    """Stage B: sum all theatre revenues. Returns (total, stats)."""
    revenues = [t["revenue"] for t in theatre_results if t is not None]
    if not revenues:
        return 0, {}
    total = sum(revenues)
    mean_rev = statistics.mean(revenues)
    median_rev = statistics.median(revenues)
    stdev = statistics.stdev(revenues) if len(revenues) > 1 else mean_rev * 0.3
    return total, {
        "n_theatres": len(revenues),
        "mean_revenue": mean_rev,
        "median_revenue": median_rev,
        "stdev": stdev,
        "total": total,
    }


# FITTED PICKUP TABLE (2026-10-11). The hard-coded curve below was written in
# May and never fitted; `scripts/fit_snapshot_pickup.py` measures final/
# reserved per lead bucket (and per day) from every archived weekend's
# matched snapshot->seat-count pairs (1.17M pairs over 22 weekends). The
# calibrate step writes the result to data/snapshot-pickup-table.json; this
# layer reads it, falling back per bucket to the constants. Thursday picks
# up far less than Sat/Sun at the same lead (<=24h: 1.39 vs 2.03/2.12), which
# the day-blind table could not express. SNAPSHOT_PICKUP_MODE=table restores
# the constants; SNAPSHOT_PICKUP_TABLE_JSON points at another file (backtests
# use a leave-one-weekend-out fit).
SNAPSHOT_PICKUP_MODE = (os.environ.get("SNAPSHOT_PICKUP_MODE") or "fitted").strip().lower()
SNAPSHOT_PICKUP_TABLE_JSON = os.environ.get("SNAPSHOT_PICKUP_TABLE_JSON") or os.path.join(
    DATA_DIR, "snapshot-pickup-table.json")
SNAPSHOT_PICKUP_LEAD_BUCKETS = (
    (60, "le_1h"), (180, "le_3h"), (360, "le_6h"), (720, "le_12h"),
    (1440, "le_24h"), (2880, "le_48h"), (5760, "le_96h"), (float("inf"), "gt_96h"),
)
_SNAPSHOT_PICKUP_TABLE = None
_SNAPSHOT_PICKUP_TABLE_LOADED = False


def snapshot_pickup_lead_bucket(minutes):
    for limit, name in SNAPSHOT_PICKUP_LEAD_BUCKETS:
        if minutes <= limit:
            return name
    return "gt_96h"


def set_snapshot_pickup_table(table):
    """Install a fitted table ({"all": {...}, "by_day": {day: {...}}}) or None."""
    global _SNAPSHOT_PICKUP_TABLE, _SNAPSHOT_PICKUP_TABLE_LOADED
    _SNAPSHOT_PICKUP_TABLE = table or None
    _SNAPSHOT_PICKUP_TABLE_LOADED = True


def snapshot_pickup_table():
    global _SNAPSHOT_PICKUP_TABLE, _SNAPSHOT_PICKUP_TABLE_LOADED
    if not _SNAPSHOT_PICKUP_TABLE_LOADED:
        _SNAPSHOT_PICKUP_TABLE_LOADED = True
        try:
            with open(SNAPSHOT_PICKUP_TABLE_JSON) as f:
                loaded = json.load(f)
            _SNAPSHOT_PICKUP_TABLE = loaded if isinstance(loaded, dict) and loaded.get("all") else None
        except (OSError, ValueError):
            _SNAPSHOT_PICKUP_TABLE = None
    return _SNAPSHOT_PICKUP_TABLE


def fitted_snapshot_reservation_multiplier(minutes, day_name=None):
    """Fitted multiplier for a lead (and day), or None when the table lacks it."""
    if SNAPSHOT_PICKUP_MODE != "fitted":
        return None
    table = snapshot_pickup_table()
    if not table:
        return None
    bucket = snapshot_pickup_lead_bucket(minutes)
    by_day = (table.get("by_day") or {}).get(day_name or "") or {}
    value = by_day.get(bucket)
    if value is None:
        value = (table.get("all") or {}).get(bucket)
    value = _positive_float(value)
    return value if value and value >= 1.0 else None


def snapshot_reservation_multiplier(minutes_until_showtime, day_name=None):
    """Project pre-reserved seats forward to final attendance.

    Fitted per lead bucket x day when data/snapshot-pickup-table.json exists
    (see SNAPSHOT_PICKUP_MODE); the constants below are the fallback.
    """
    minutes = _parse_numeric(minutes_until_showtime, default=0)
    if minutes <= 0:
        return 1.0
    fitted = fitted_snapshot_reservation_multiplier(minutes, day_name)
    if fitted is not None:
        return fitted
    if minutes <= 60:
        return 1.15
    if minutes <= 180:
        return 1.35
    if minutes <= 360:
        return 1.60
    if minutes <= 24 * 60:
        return 2.20
    if minutes <= 48 * 60:
        return 3.00
    return 4.00


def snapshot_lead_bucket(minutes_until_showtime):
    """Bucket snapshot lead time for calibration residuals."""
    minutes = _parse_numeric(minutes_until_showtime, default=None)
    if minutes is None:
        return None
    if minutes <= 24 * 60:
        return "same_day"
    if minutes <= 48 * 60:
        return "next_day"
    if minutes <= SNAPSHOT_MULTI_DAY_LEAD_MINUTES:
        return "multi_day"
    return "long_lead"


# AMC-BRIDGE DEPTH (audit-11). The native snapshot lane captures EVERY
# in-window showtime of a film at a theatre (typically 5-10); the bridge
# captures ONE pick per film per theatre (Fandango render budget) and records
# how many showings it saw as discovered_showtimes=N in the note. Summing
# bridge rows per theatre therefore under-reads a theatre by ~1/N while the
# theatre still counts fully in every denominator. Scale a bridge-only
# theatre to a theatre-day: revenue x discovered x PICK_TO_DAY, where
# PICK_TO_DAY < 1 because the pick is prime-time (or nearest-to-now) and
# reads above the day's average showing.
AMC_BRIDGE_PICK_TO_DAY_FACTOR = float(os.environ.get("AMC_BRIDGE_PICK_TO_DAY_FACTOR", "0.8"))
AMC_BRIDGE_MAX_SHOWINGS = 12


def _bridge_discovered_showings(row):
    """discovered_showtimes=N from an amc-bridge row's note, else None."""
    note = row.get("notes") or ""
    kind = (row.get("row_kind") or "").strip()
    if kind != "amc-bridge" and "amc-bridge" not in note:
        return None
    raw = (row.get("discovered_showtimes") or "").strip()
    if not raw and "discovered_showtimes=" in note:
        raw = note.split("discovered_showtimes=")[1].split(";")[0].strip()
    return int(raw) if raw.isdigit() else None


def bridge_theatre_day(captured):
    """(revenue, n_showings) for one theatre's captured results. Native rows
    (or a mix) sum as before; a bridge-ONLY theatre is scaled to a full
    theatre-day from its discovered showing count."""
    revenue = sum(r["revenue"] for r in captured)
    discovered = [r.get("bridge_discovered") for r in captured]
    if not captured or any(d is None for d in discovered):
        return revenue, len(captured)
    showings = max(len(captured), min(AMC_BRIDGE_MAX_SHOWINGS, max(discovered)))
    scale = max(1.0, showings / len(captured) * AMC_BRIDGE_PICK_TO_DAY_FACTOR)
    return revenue * scale, showings


def estimate_snapshot_showtime_revenue(row):
    """Estimate final showtime revenue from one pre-reservation row."""
    total_seats = _parse_numeric(row.get("total_seats", 0))
    reserved = _parse_numeric(row.get("reserved_seats", 0))
    if total_seats <= 0 or reserved < 0:
        return None

    fmt = (row.get("auditorium_type") or row.get("auditorium_name") or "").lower()
    format_rank = 1
    if "imax with laser" in fmt:
        format_rank = 7
    elif "imax" in fmt:
        format_rank = 6
    elif "dolby" in fmt:
        format_rank = 5
    elif "prime" in fmt:
        format_rank = 4
    elif "xl" in fmt:
        format_rank = 3
    elif "laser" in fmt:
        format_rank = 2

    minutes_until_showtime = _parse_numeric(row.get("minutes_until_showtime", 0), default=0)
    day_name = row.get("day_of_week") or ""
    if not day_name and row.get("show_date"):
        try:
            day_name = datetime.strptime(row["show_date"], "%Y-%m-%d").strftime("%A")
        except ValueError:
            day_name = ""
    multiplier = snapshot_reservation_multiplier(minutes_until_showtime, day_name)
    projected_reserved = min(total_seats, reserved * multiplier)
    ticket_price = price_for_row(row, format_rank, row.get("weekend_of"), base="snapshot")
    revenue = projected_reserved * ticket_price
    return {
        "revenue": revenue,
        "bridge_discovered": _bridge_discovered_showings(row),
        "projected_occ": projected_reserved / total_seats if total_seats else 0.0,
        "reserved_occ": reserved / total_seats if total_seats else 0.0,
        "reservation_mult": multiplier,
        "total_seats": total_seats,
        "ticket_price": ticket_price,
        "format_rank": format_rank,
        "minutes_until_showtime": minutes_until_showtime,
        "theatre_name": row.get("theatre_name", "?"),
        "format": row.get("auditorium_type") or row.get("auditorium_name") or "?",
    }


def snapshot_within_remaining_weekend_window(row):
    """Keep pre-reservation rows inside the remaining-weekend signal window."""
    minutes = _parse_numeric(row.get("minutes_until_showtime", ""), default=None)
    if minutes is None:
        return False
    return 0 <= minutes <= SNAPSHOT_MAX_LEAD_MINUTES


def _positive_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _clamp(value, low, high):
    return max(low, min(high, value))


def _coverage_average(daily_coverage_ratios):
    if not daily_coverage_ratios:
        return None
    values = []
    for value in daily_coverage_ratios.values():
        if value is None:
            continue
        try:
            values.append(_clamp(float(value), 0.0, 1.0))
        except (TypeError, ValueError):
            continue
    return sum(values) / len(values) if values else None


def _coverage_value(value, default=0.0):
    try:
        return _clamp(float(value), 0.0, 1.0)
    except (TypeError, ValueError):
        return default


def weighted_weekend_coverage_ratio(day_coverage_ratios, cal):
    """Coverage over the full opening weekend, counting missing days as zero."""
    if not day_coverage_ratios:
        return None
    day_weights = get_day_weights(cal)
    total_weight = sum(
        day_weights.get(day, 0)
        for day in OPENING_WEEKEND_DAYS
    )
    if total_weight <= 0:
        return _coverage_average(day_coverage_ratios)
    weighted = 0.0
    for day in OPENING_WEEKEND_DAYS:
        weight = day_weights.get(day, 0)
        if weight <= 0:
            continue
        weighted += weight * _coverage_value(
            day_coverage_ratios.get(day),
            default=0.0,
        )
    return _clamp(weighted / total_weight, 0.0, 1.0)


def snapshot_strategic_expected_theatres(expected_amc_theatres):
    """Expected theatre denominator for capped top-theatre snapshot probes."""
    expected = int(_positive_float(expected_amc_theatres) or 0)
    cap = int(
        _positive_float(os.environ.get("SNAPSHOT_TOP_THEATRE_CAP"))
        or SNAPSHOT_STRATEGIC_THEATRE_CAP
    )
    cap = max(1, cap)
    if expected <= 0:
        return cap
    return min(expected, cap)


def missing_data_profile(daily_details, cal, snapshot_layer=None):
    """Summarize missing/partial data using weekend day weights."""
    day_weights = get_day_weights(cal)
    expected_days = [
        day for day in OPENING_WEEKEND_DAYS
        if day_weights.get(day, 0) > 0
    ]
    total_weight = sum(day_weights.get(day, 0) for day in expected_days) or 1.0
    observed_days = [
        day for day in expected_days
        if day in (daily_details or {})
    ]
    missing_days = [
        day for day in expected_days
        if day not in (daily_details or {})
    ]
    day_coverages = {}
    missing_timezone_days = []
    partial_daypart_days = []
    for day, details in (daily_details or {}).items():
        coverage = details.get(
            "effective_coverage_ratio",
            details.get("coverage_ratio"),
        )
        day_coverages[day] = coverage
        if details.get("missing_timezones"):
            missing_timezone_days.append(day)
        if regular_day_has_partial_daypart(day, details):
            partial_daypart_days.append(day)

    observed_day_share = sum(day_weights.get(day, 0) for day in observed_days) / total_weight
    missing_day_share = sum(day_weights.get(day, 0) for day in missing_days) / total_weight
    weighted_coverage = weighted_weekend_coverage_ratio(day_coverages, cal)
    snapshot_days = []
    snapshot_coverage = None
    if snapshot_layer:
        snapshot_days = snapshot_layer.get("snapshot_days", [])
        snapshot_coverage = snapshot_layer.get("snapshot_coverage_ratio")

    return {
        "observed_days": observed_days,
        "missing_days": missing_days,
        "observed_day_share": _clamp(observed_day_share, 0.0, 1.0),
        "missing_day_share": _clamp(missing_day_share, 0.0, 1.0),
        "seat_weighted_coverage_ratio": weighted_coverage,
        "missing_timezone_days": sorted(set(missing_timezone_days)),
        "partial_daypart_days": sorted(set(partial_daypart_days)),
        "snapshot_days": snapshot_days,
        "snapshot_coverage_ratio": snapshot_coverage,
    }


def actual_override_day_share(daily_details, cal):
    """Opening-weekend share already replaced by reported daily actuals."""
    if not daily_details:
        return 0.0
    day_weights = get_day_weights(cal)
    expected_days = [
        day for day in OPENING_WEEKEND_DAYS
        if day_weights.get(day, 0) > 0
    ]
    total_weight = sum(day_weights.get(day, 0) for day in expected_days) or 1.0
    actual_weight = sum(
        day_weights.get(day, 0)
        for day, details in daily_details.items()
        if day in expected_days and details.get("actual_override")
    )
    return _clamp(actual_weight / total_weight, 0.0, 1.0)


def reference_amc_theatre_count(cal, fallback=0, model_cohort_key=None):
    """The stable sample size that AMC-share calibration was trained against."""
    factors = (cal or {}).get("calibration_factors", {}) if cal else {}
    cohort_key = normalize_model_cohort_key(model_cohort_key)
    refs_by_cohort = factors.get("reference_amc_theatres_by_cohort") or {}
    if cohort_key and isinstance(refs_by_cohort, dict):
        for key, value in refs_by_cohort.items():
            if normalize_model_cohort_key(key) != cohort_key:
                continue
            explicit_cohort = _positive_float(value)
            if explicit_cohort:
                return int(round(explicit_cohort))

    explicit = _positive_float(factors.get("reference_amc_theatres"))
    if explicit and (not cohort_key or cohort_key == CORE_COHORT):
        return int(round(explicit))

    reference_candidates = []
    observed_candidates = []
    for entry in (cal or {}).get("history", []):
        entry_key = normalize_model_cohort_key(entry.get("model_cohort_key"))
        if cohort_key:
            if entry_key and entry_key != cohort_key:
                continue
            if not entry_key and cohort_key != CORE_COHORT:
                continue
        ref = _positive_float(entry.get("reference_amc_theatres"))
        if ref:
            reference_candidates.append(ref)
            continue
        daily_counts = entry.get("daily_theatre_counts") or {}
        daily_coverage = entry.get("daily_coverage_ratios") or {}
        for day, count in daily_counts.items():
            n_theatres = _positive_float(count)
            if not n_theatres:
                continue
            coverage = _positive_float(daily_coverage.get(day))
            if coverage is None or coverage >= MIN_DAILY_CALIBRATION_COVERAGE:
                observed_candidates.append(n_theatres)
        if not daily_counts:
            n_theatres = _positive_float(entry.get("n_theatres"))
            if n_theatres:
                observed_candidates.append(n_theatres)

    if reference_candidates:
        return int(round(statistics.median(reference_candidates)))
    if observed_candidates:
        return int(round(statistics.median(observed_candidates)))

    fallback_count = _positive_float(fallback)
    return int(round(fallback_count)) if fallback_count else 0


def remember_reference_amc_theatres(cal, reference_amc_theatres, model_cohort_key=None):
    """Persist the denominator used for a prediction without moving other cohorts."""
    reference = _positive_float(reference_amc_theatres)
    if not reference:
        return None

    ref = int(round(reference))
    factors = cal.setdefault("calibration_factors", {})
    cohort_key = normalize_model_cohort_key(model_cohort_key)
    if cohort_key:
        factors.setdefault("reference_amc_theatres_by_cohort", {})[cohort_key] = ref
        if cohort_key == CORE_COHORT:
            factors.setdefault("reference_amc_theatres", ref)
    else:
        factors.setdefault("reference_amc_theatres", ref)
    return ref


# AMC FOOTPRINT (2026-10-17, You Can See Everything). Every AMC read was
# normalized up to the fleet reference (~425 theatres) and every day's coverage
# was measured against it. A documentary programmed through AMC Artisan Films
# played ~245 AMC theatres: a complete Thursday read (239/245) scored 56%
# coverage, fell under the 60% regression floor and was dropped, and both the
# Thursday seats and the pre-sales were inflated x1.78 as if the film played
# everywhere (pre-sales $34M, Thursday seat-implied $5.0M vs $1.75M actual).
# The film's own AMC footprint is known: Phase 1 links list every AMC theatre
# that programs it, and the seat/snapshot lanes read those theatres. When the
# footprint is clearly sub-fleet it replaces the fleet reference for both the
# sample normalization and the coverage ratio. Wide releases (footprint >=
# AMC_FOOTPRINT_WIDE_SHARE of the reference) are untouched.
AMC_FOOTPRINT_MODE = (os.environ.get("AMC_FOOTPRINT_MODE") or "footprint").strip().lower()
AMC_FOOTPRINT_WIDE_SHARE = 0.85
AMC_FOOTPRINT_MIN_THEATRES = 25


def film_amc_footprint(showtime_link_profiles, opening_dates=None):
    """Distinct AMC theatres programming the film on its busiest opening day,
    from the Phase 1 schedule (link profiles). 0 when unknown — historical
    replays carry no link profiles, so they are unaffected by construction."""
    best = 0
    for date_str, profile in (showtime_link_profiles or {}).items():
        if opening_dates and date_str not in opening_dates:
            continue
        best = max(best, int((profile or {}).get("n_theatres") or 0))
    return best


# CHAIN FOOTPRINT SKEW (2026-10-17). A sub-fleet release is not spread evenly
# across chains: You Can See Everything (AMC Artisan Films) played 56% of AMC's
# fleet but 43% of Cinemark's, and its reported Thursday implied an AMC share
# ~1.6x the 24.8% the model divided by. When AMC carries a film in a larger
# fraction of its theatres than Cinemark does (Cinemark = the one other chain
# read census-wide), AMC's share of the film's audience rises by that ratio.
# Only for sub-fleet AMC footprints; bounded; CHAIN_SKEW_MODE=off disables.
CHAIN_SKEW_MODE = (os.environ.get("CHAIN_SKEW_MODE") or "on").strip().lower()
CHAIN_SKEW_BOUNDS = (0.67, 1.60)
CHAIN_SKEW_MIN_CINEMARK_THEATRES = 10
_CINEMARK_FOOTPRINT_CACHE = {}


def cinemark_pool_size():
    try:
        with open(os.path.join(DATA_DIR, "theatres-cinemark.json")) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0
    items = data.get("theatres", data) if isinstance(data, dict) else data
    return len(items or [])


def cinemark_film_footprint(movie, weekend_of):
    """Distinct Cinemark theatres with any row for the film this weekend."""
    key = weekend_of
    if key not in _CINEMARK_FOOTPRINT_CACHE:
        stem = os.path.splitext(os.path.basename(CINEMARK_SNAPSHOTS_CSV))[0]
        by_movie = {}
        for path in (os.path.join(DATA_DIR, "cinemark-archive", f"{stem}-{weekend_of}.csv.gz"),
                     CINEMARK_SNAPSHOTS_CSV):
            if not os.path.exists(path):
                continue
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", newline="") as f:
                for row in csv.DictReader(f):
                    if (row.get("weekend_of") or "").strip() != weekend_of:
                        continue
                    name = (row.get("theatre_name") or "").strip()
                    if name:
                        by_movie.setdefault((row.get("movie_title") or "").strip(), set()).add(name)
        _CINEMARK_FOOTPRINT_CACHE[key] = {m: len(v) for m, v in by_movie.items()}
    return movie_mapping_get(_CINEMARK_FOOTPRINT_CACHE[key], movie, 0) or 0


def amc_chain_footprint_skew(movie, amc_footprint, amc_fleet, weekend_of):
    """{"multiplier", "amc_fraction", "cinemark_fraction"} or None."""
    if CHAIN_SKEW_MODE != "on" or not amc_footprint or not amc_fleet or not weekend_of:
        return None
    amc_fraction = amc_footprint / float(amc_fleet)
    if amc_fraction >= AMC_FOOTPRINT_WIDE_SHARE:
        return None
    pool = cinemark_pool_size()
    cnmk = cinemark_film_footprint(movie, weekend_of)
    if pool <= 0 or cnmk < CHAIN_SKEW_MIN_CINEMARK_THEATRES:
        return None
    cinemark_fraction = min(1.0, cnmk / float(pool))
    multiplier = _clamp(amc_fraction / cinemark_fraction, *CHAIN_SKEW_BOUNDS)
    return {"multiplier": multiplier, "amc_fraction": amc_fraction,
            "cinemark_fraction": cinemark_fraction,
            "amc_theatres": amc_footprint, "cinemark_theatres": cnmk}


def footprint_reference_amc_theatres(reference, footprint):
    """The AMC theatre count a film's reads normalize to (see AMC_FOOTPRINT_MODE)."""
    reference = int(reference or 0)
    footprint = int(footprint or 0)
    if (AMC_FOOTPRINT_MODE != "footprint" or reference <= 0
            or footprint < AMC_FOOTPRINT_MIN_THEATRES
            or footprint >= AMC_FOOTPRINT_WIDE_SHARE * reference):
        return reference
    return footprint


def normalize_amc_sample(amc_total, observed_theatres, reference_theatres,
                         representativeness=1.0):
    """Normalize sampled AMC revenue to the calibration reference sample size."""
    observed = _positive_float(observed_theatres)
    reference = _positive_float(reference_theatres)
    if not observed or not reference:
        return amc_total, 1.0
    factor = reference / observed
    if factor > 1.0:
        rep_value = _positive_float(representativeness)
        rep = 1.0 if rep_value is None else _clamp(rep_value, 0.0, 1.0)
        factor = 1.0 + (factor - 1.0) * rep
    return amc_total * factor, factor


IANA_TO_TZ_GROUP = {
    "AMERICA/NEW_YORK": "ET", "AMERICA/DETROIT": "ET", "AMERICA/INDIANA/INDIANAPOLIS": "ET",
    "AMERICA/KENTUCKY/LOUISVILLE": "ET", "AMERICA/CHICAGO": "CT", "AMERICA/DENVER": "MT",
    "AMERICA/PHOENIX": "MT", "AMERICA/BOISE": "MT", "AMERICA/LOS_ANGELES": "PT",
}


def _row_timezone(row, theatre_timezone_map=None):
    raw = (row.get("timezone") or "").strip().upper()
    # Fandango-lane rows (incl. AMC-bridge rows) carry IANA zone names; the
    # native lane carries ET/CT/PT. Without this map bridge-only days read
    # as "missing timezone" and got their coverage discounted (audit-11).
    raw = IANA_TO_TZ_GROUP.get(raw, raw)
    if raw in MODEL_TIMEZONE_GROUPS:
        return raw
    theatre_name = (row.get("theatre_name") or "").strip()
    if theatre_name and theatre_timezone_map:
        return theatre_timezone_map.get(theatre_name)
    return None


def timezone_coverage_profile(rows, expected_timezone_counts=None,
                              theatre_timezone_map=None):
    """Measure whether a day is missing an entire expected TZ bucket.

    Missing a whole timezone is not the same as randomly missing theatres. When
    a bucket is absent, only part of the sample-size normalization is trusted.
    """
    observed = sorted({
        tz for tz in (
            _row_timezone(row, theatre_timezone_map=theatre_timezone_map)
            for row in rows
        )
        if tz in MODEL_TIMEZONE_GROUPS
    })
    if not observed:
        return {
            "observed_timezones": [],
            "expected_timezones": [],
            "missing_timezones": [],
            "coverage_factor": 1.0,
        }

    expected_counts = {
        tz: count for tz, count in (expected_timezone_counts or {}).items()
        if tz in MODEL_TIMEZONE_GROUPS and _positive_float(count)
    }
    if not expected_counts:
        expected_counts = {tz: 1 for tz in observed}

    expected = sorted(expected_counts)
    missing = sorted(set(expected) - set(observed))
    if not missing:
        factor = 1.0
    else:
        total_weight = sum(expected_counts.values())
        observed_weight = sum(
            expected_counts.get(tz, 0)
            for tz in observed
            if tz in expected_counts
        )
        factor = observed_weight / total_weight if total_weight else 1.0
        factor = _clamp(factor, 0.0, 1.0)

    return {
        "observed_timezones": observed,
        "expected_timezones": expected,
        "missing_timezones": missing,
        "coverage_factor": factor,
    }


def seat_data_quality(n_theatres, n_days, coverage_ratio=None):
    """0-1 quality score for how much the seat model should influence blends."""
    if coverage_ratio is None:
        return min(1.0, (n_theatres / 100) * 0.6 + (n_days / 3) * 0.4)
    theatre_component = _coverage_value(coverage_ratio)
    day_component = _clamp(n_days / len(OPENING_WEEKEND_DAYS), 0.0, 1.0)
    return _clamp(0.70 * theatre_component + 0.30 * day_component, 0.0, 1.0)


# A capture outage (e.g. the 2026-07-29 AMC Queue-It wall, which starved the
# Spider-Man weekend to 81/425 theatres and 1% weighted coverage) leaves the
# headline echoing priors instead of measuring demand. Below ALL of these
# floors the prediction is flagged as an outage read; numbers stay untouched
# (the flag is display/consumer-level honesty, not a model change).
DATA_OUTAGE_MAX_SEAT_COVERAGE = 0.05
DATA_OUTAGE_MAX_SEAT_QUALITY = 0.25
DATA_OUTAGE_MAX_SNAPSHOT_WEIGHT = 0.15


def seat_panel_coverage_ratio(daily_details, cal):
    """Weekend coverage counting only theatres actually read.

    A reported daily gross sets its day's coverage to 100% -- right for the
    forecast (the day is known), wrong as a health reading of the seat panel.
    2026-11-27, AMC dark since 11-19: 4 to 24 of 425 theatres read on
    Thursday, yet the reported Thursday gross lifted weighted coverage to 13%,
    over the 5% outage floor, and data_outage stayed blank. Here a reported
    day counts at theatres read / theatres expected."""
    if not daily_details:
        return None
    return weighted_weekend_coverage_ratio(_panel_day_coverages(daily_details), cal)


def _panel_day_coverages(daily_details):
    coverages = {}
    for day, details in (daily_details or {}).items():
        if details.get("actual_override"):
            expected = _positive_float(details.get("expected_theatres"))
            read = 0.0 if details.get("reported_actual_without_seat_rows") else (
                _positive_float(details.get("n_theatres")) or 0.0)
            coverages[day] = _clamp(read / expected, 0.0, 1.0) if expected else 0.0
        else:
            coverages[day] = details.get("effective_coverage_ratio", details.get("coverage_ratio"))
    return coverages


def amc_played_day_coverage(daily_details):
    """Mean share of the expected AMC theatres actually read, over the days
    that have a row. Unlike the weekend-weighted ratio it does not fall just
    because Saturday and Sunday have not played yet, so it separates "AMC is
    dark" (2026-11-21: 0.00) from "it is only Friday" (healthy: 0.3-1.0)."""
    values = [_coverage_value(v, default=0.0) for v in _panel_day_coverages(daily_details).values()]
    return sum(values) / len(values) if values else None


def detect_data_outage(pred):
    """True when the seat AND snapshot layers are both too starved to measure."""
    coverage = _coverage_value(pred.get("seat_weighted_coverage_ratio"), default=1.0)
    panel = pred.get("seat_panel_coverage_ratio")
    if panel is not None:
        coverage = min(coverage, _coverage_value(panel, default=1.0))
    quality = _coverage_value(pred.get("seat_data_quality"), default=1.0)
    if coverage > DATA_OUTAGE_MAX_SEAT_COVERAGE or quality > DATA_OUTAGE_MAX_SEAT_QUALITY:
        return False
    # snapshot_{original,effective}_model_weight are only ever written by the
    # disagreement profiler, which is not wired into the production path, so
    # reading them alone made this clause constantly true (0.0 < the floor) and
    # the "AND the snapshot layer is also starved" half of the test inert.
    # snapshot_model_weight is the field the snapshot layer actually sets.
    snap_weight = pred.get("snapshot_effective_model_weight")
    if snap_weight is None:
        snap_weight = pred.get("snapshot_original_model_weight")
    if snap_weight is None:
        snap_weight = pred.get("snapshot_model_weight")
    return _coverage_value(snap_weight, default=0.0) < DATA_OUTAGE_MAX_SNAPSHOT_WEIGHT


def confidence_interval_factors(n_days, coverage_ratio=None):
    """Low/high multipliers for seat-only intervals, adjusted for coverage."""
    low, high = DAY_CONFIDENCE.get(n_days, (0.70, 1.40))
    if coverage_ratio is None:
        return low, high
    coverage = _coverage_value(coverage_ratio)
    missing = 1.0 - coverage
    low *= 1.0 - 0.35 * missing
    high *= 1.0 + 0.55 * missing
    return max(0.25, low), max(high, low)


def comp_component_weight(n_days):
    """How much the comp-translated seat signal should affect the seat model."""
    if n_days <= 1:
        return 0.70
    if n_days == 2:
        return 0.45
    if n_days == 3:
        return 0.25
    return 0.10


def component_ratio(high_signal, low_signal):
    """Return max/min for two positive model anchors."""
    a = _positive_float(high_signal)
    b = _positive_float(low_signal)
    if not a or not b:
        return None
    return max(a, b) / max(0.001, min(a, b))


def model_component_disagreement_profile(
    pred,
    base_mid=None,
    snapshot_mid=None,
    include_comp=True,
):
    """Describe how far the model's independent anchors are from each other."""
    direct_mid = _positive_float(pred.get("seat_mid_m"))
    comp_mid = (
        _positive_float(
            pred.get("seat_comp_adjusted_mid_m", pred.get("seat_comp_mid_m"))
        )
        if include_comp else None
    )
    base_mid = _positive_float(base_mid or pred.get("seat_primary_mid_m"))
    snapshot_mid = _positive_float(snapshot_mid or pred.get("snapshot_mid_m"))

    ratios = {}
    if direct_mid and comp_mid:
        ratios["seat_vs_comp"] = component_ratio(direct_mid, comp_mid)
    if base_mid and snapshot_mid:
        ratios["snapshot_vs_base"] = component_ratio(snapshot_mid, base_mid)
    if direct_mid and snapshot_mid:
        ratios["seat_vs_snapshot"] = component_ratio(direct_mid, snapshot_mid)

    max_ratio = max((value for value in ratios.values() if value), default=1.0)
    if max_ratio >= MODEL_DISAGREEMENT_HIGH_RATIO:
        severity = "high"
        snapshot_multiplier = MODEL_DISAGREEMENT_SNAPSHOT_HIGH_MULTIPLIER
    elif max_ratio >= MODEL_DISAGREEMENT_MEDIUM_RATIO:
        severity = "medium"
        snapshot_multiplier = MODEL_DISAGREEMENT_SNAPSHOT_MEDIUM_MULTIPLIER
    else:
        severity = "low"
        snapshot_multiplier = 1.0

    anchor_values = [
        value for value in (direct_mid, comp_mid, base_mid, snapshot_mid)
        if value and value > 0
    ]
    spread_m = max(anchor_values) - min(anchor_values) if len(anchor_values) >= 2 else 0.0
    quality = _coverage_value(pred.get("seat_data_quality"), default=1.0)
    sparse_multiplier = _clamp(1.0 - quality, 0.0, 1.0)
    if severity == "high":
        range_buffer_m = spread_m * (0.06 + 0.06 * sparse_multiplier)
    elif severity == "medium":
        range_buffer_m = spread_m * (0.03 + 0.04 * sparse_multiplier)
    else:
        range_buffer_m = 0.0

    return {
        "severity": severity,
        "max_ratio": round(max_ratio, 4),
        "ratios": {
            key: round(value, 4)
            for key, value in ratios.items()
            if value is not None
        },
        "spread_m": round(spread_m, 3),
        "seat_data_quality": round(quality, 4),
        "snapshot_weight_multiplier": round(snapshot_multiplier, 4),
        "range_buffer_m": round(range_buffer_m, 3),
    }


def seat_primary_ensemble(pred):
    """Blend direct seat totals with the comp-translated seat signal."""
    comp_mid = pred.get("seat_comp_adjusted_mid_m", pred.get("seat_comp_mid_m"))
    if comp_mid is None:
        return None
    direct_mid = pred["seat_mid_m"]
    direct_low = pred["seat_low_m"]
    direct_high = pred["seat_high_m"]
    comp_low = pred.get("seat_comp_adjusted_low_m", pred["seat_comp_low_m"])
    comp_high = pred.get("seat_comp_adjusted_high_m", pred["seat_comp_high_m"])

    w_comp = comp_component_weight(pred.get("n_days", 0))
    w_direct = 1.0 - w_comp
    quality_raw = pred.get("seat_data_quality")
    quality = _coverage_value(quality_raw, default=1.0)
    if quality_raw is not None:
        # The base day-count weight says how many days were collected; quality
        # says whether those days represent enough of the weekend/theatre map to
        # trust a direct extrapolation. Keep a small floor so seats remain the
        # anchor, but let sparse partial reads lean on comps/priors.
        w_direct *= 0.35 + 0.65 * quality
        w_comp = 1.0 - w_direct
    actual_share = _coverage_value(pred.get("reported_actual_day_share"), default=0.0)
    if actual_share >= 0.20:
        actual_anchor_floor = min(0.70, 0.25 + 0.60 * actual_share)
        w_direct = max(w_direct, actual_anchor_floor)
        w_comp = 1.0 - w_direct
    inferred_cap = None
    if pred.get("seat_comp_metadata_source") == "title_inferred":
        inferred_cap = INFERRED_METADATA_MAX_COMP_WEIGHT
        ratio = component_ratio(direct_mid, comp_mid) or 1.0
        if (
            ratio >= MODEL_DISAGREEMENT_HIGH_RATIO
            and quality < MODEL_DISAGREEMENT_SPARSE_QUALITY
            and actual_share < 0.20
        ):
            inferred_cap = INFERRED_METADATA_DISAGREE_MAX_COMP_WEIGHT
        w_comp = min(w_comp, inferred_cap)
        w_direct = 1.0 - w_comp

    mid = direct_mid * w_direct + comp_mid * w_comp
    low = direct_low * w_direct + comp_low * w_comp
    high = direct_high * w_direct + comp_high * w_comp

    # If direct day-weight extrapolation and comp shape disagree, widen the
    # band instead of hiding model disagreement in a precise-looking midpoint.
    disagreement = abs(comp_mid - direct_mid)
    low = max(0.0, low - disagreement * 0.25)
    high = high + disagreement * 0.25
    return {
        "mid_m": mid,
        "low_m": min(low, high),
        "high_m": max(low, high),
        "w_direct": w_direct,
        "w_comp": w_comp,
        "reported_actual_day_share": actual_share,
        "disagreement_m": disagreement,
        "inferred_metadata_comp_cap": inferred_cap,
    }


def has_missing_timezone_bucket(pred):
    """Whether any collected day is missing a full expected timezone bucket."""
    for details in (pred.get("daily_details") or {}).values():
        if details.get("missing_timezones"):
            return True
    return False


def missing_data_prior_weight(pred):
    """Historical-prior weight for incomplete seat samples.

    The observed seat count remains the anchor, but one-day reads with weak
    coverage should not be treated as a full AMC census. Missing an entire
    timezone bucket is especially important because it is systematic, not
    random noise.
    """
    n_days = int(pred.get("n_days") or 0)
    if n_days <= 0:
        return 0.0

    profile = pred.get("missing_data_profile") or {}
    quality = _coverage_value(pred.get("seat_data_quality"), default=1.0)
    weight = 1.0 - quality
    missing_day_share = _coverage_value(
        profile.get("missing_day_share"),
        default=0.0,
    )
    weight = max(weight, missing_day_share * 0.60)
    actual_share = _coverage_value(pred.get("reported_actual_day_share"), default=0.0)
    if actual_share >= 0.20:
        weight *= 1.0 - min(0.30, actual_share * 0.45)
    if has_missing_timezone_bucket(pred) and n_days <= 1:
        weight = max(weight, 0.55)
    elif has_missing_timezone_bucket(pred):
        weight = max(weight, 0.15)

    if n_days <= 1:
        cap = 0.65
    elif n_days == 2:
        cap = 0.45
    elif n_days == 3:
        cap = 0.25
    else:
        cap = 0.10
    if actual_share >= 0.20:
        cap *= 1.0 - min(0.25, actual_share * 0.35)
    return _clamp(weight, 0.0, cap)


def coverage_adjusted_comp_model(pred, model, estimate):
    """Blend sparse seat+comp output with a metadata-only historical prior."""
    prior_mid = _positive_float(getattr(estimate, "prior_weekend_mid_m", 0))
    if not prior_mid:
        return None

    prior_low = _positive_float(getattr(estimate, "prior_weekend_low_m", 0)) or prior_mid
    prior_high = _positive_float(getattr(estimate, "prior_weekend_high_m", 0)) or prior_mid
    prior_low, prior_high = min(prior_low, prior_high), max(prior_low, prior_high)
    weight = missing_data_prior_weight(pred)
    if weight <= 0:
        return None

    seat_weight = 1.0 - weight
    mid = model["mid_m"] * seat_weight + prior_mid * weight
    low = model["low_m"] * seat_weight + prior_low * weight
    high = model["high_m"] * seat_weight + prior_high * weight
    disagreement = abs(model["mid_m"] - prior_mid)

    # Make the interval honestly reflect disagreement between the observed
    # seat signal and the metadata prior.
    low = max(0.0, low - disagreement * weight * 0.15)
    high = high + disagreement * weight * 0.15
    return {
        "mid_m": mid,
        "low_m": min(low, high),
        "high_m": max(low, high),
        "prior_mid_m": prior_mid,
        "prior_low_m": prior_low,
        "prior_high_m": prior_high,
        "prior_weight": weight,
        "seat_weight": seat_weight,
        "disagreement_m": disagreement,
    }


def _actual_status_is_final(entry):
    return (entry.get("actual_status") or "final") != "provisional"


def _historical_residual_metadata_weight(pred, entry, metadata):
    if not metadata:
        return 1.0
    target_metadata = metadata_for_movie(pred.get("movie", ""), metadata)
    entry_metadata = metadata_for_movie(entry.get("movie", ""), metadata)
    if not target_metadata or not entry_metadata:
        return 1.0
    similarity = _metadata_preview_similarity(target_metadata, entry_metadata)
    similarity_weight = _clamp(
        RESIDUAL_METADATA_MIN_WEIGHT
        + ((RESIDUAL_METADATA_MAX_WEIGHT - RESIDUAL_METADATA_MIN_WEIGHT) * similarity),
        RESIDUAL_METADATA_MIN_WEIGHT,
        RESIDUAL_METADATA_MAX_WEIGHT,
    )
    target_count = _positive_float(getattr(target_metadata, "national_theatre_count", 0))
    entry_count = _positive_float(getattr(entry_metadata, "national_theatre_count", 0))
    footprint_weight = 1.0
    if target_count and entry_count:
        ratio = min(target_count, entry_count) / max(target_count, entry_count)
        footprint_weight = _clamp(
            0.45 + (0.65 * ratio),
            RESIDUAL_FOOTPRINT_MIN_WEIGHT,
            RESIDUAL_FOOTPRINT_MAX_WEIGHT,
        )
    return _clamp(
        similarity_weight * footprint_weight,
        RESIDUAL_METADATA_COMBINED_MIN_WEIGHT,
        RESIDUAL_METADATA_COMBINED_MAX_WEIGHT,
    )


def _historical_residual_weight(pred, entry, metadata=None):
    current_quality = _coverage_value(pred.get("seat_data_quality"), default=1.0)
    current_days = int(_positive_float(pred.get("n_days")) or 0)
    current_coverage = _coverage_value(
        pred.get("seat_weighted_coverage_ratio", pred.get("coverage_ratio")),
        default=current_quality,
    )

    entry_days = int(_positive_float(entry.get("n_days", entry.get("days_collected"))) or 0)
    entry_coverage = entry.get("coverage_ratio")
    if entry_coverage is None:
        entry_coverage = _coverage_average(entry.get("daily_coverage_ratios") or {})
    entry_coverage = _coverage_value(entry_coverage, default=0.0)
    entry_quality = seat_data_quality(
        _positive_float(entry.get("n_theatres")) or 0,
        entry_days,
        coverage_ratio=entry_coverage,
    )

    current_cohort = normalize_model_cohort_key(pred.get("model_cohort_key"))
    entry_cohort = normalize_model_cohort_key(entry.get("model_cohort_key"))
    if current_cohort and entry_cohort:
        cohort_weight = 1.0 if current_cohort == entry_cohort else 0.45
    else:
        cohort_weight = 0.65

    current_version = pred.get("model_version") or MODEL_VERSION
    entry_version = entry.get("model_version")
    if not entry_version:
        version_weight = RESIDUAL_LEGACY_MODEL_VERSION_WEIGHT
    elif entry_version == current_version:
        version_weight = RESIDUAL_SAME_MODEL_VERSION_WEIGHT
    else:
        version_weight = RESIDUAL_DIFFERENT_MODEL_VERSION_WEIGHT

    day_similarity = 1.0 - min(1.0, abs(current_days - entry_days) / 4.0) * 0.45
    coverage_similarity = 1.0 - abs(current_coverage - entry_coverage) * 0.45
    metadata_weight = _historical_residual_metadata_weight(pred, entry, metadata)
    return max(
        0.0,
        entry_quality
        * cohort_weight
        * version_weight
        * day_similarity
        * coverage_similarity
        * metadata_weight,
    )


def same_week_actual_residual_suppression(pred):
    """How much generic residual history should yield to same-week actuals.

    Historical residuals are a useful guardrail when the current forecast is
    thin or mostly prior-driven. They should be much quieter when the same movie
    has a reported actual plus high-coverage future-day seat-ratio anchors,
    because those are stronger and more current than cross-movie residuals.
    """
    details = pred.get("daily_details") or {}
    if not details:
        return 0.0
    actual_share = _coverage_value(pred.get("reported_actual_day_share"), default=0.0)
    if actual_share >= 0.995 or all(
        (details.get(day) or {}).get("actual_override")
        for day in OPENING_WEEKEND_DAYS
    ):
        return 1.0
    has_actual_anchor = any(
        day_details.get("actual_override")
        and _positive_float(day_details.get("seat_model_actual_scale")) is not None
        for day_details in details.values()
    )
    if not has_actual_anchor:
        return 0.0

    anchored_days = []
    anchored_weight = 0.0
    for day_name, day_details in details.items():
        if day_details.get("actual_override"):
            continue
        if day_details.get("same_week_actual_amc_ratio_factor"):
            anchored_days.append(day_name)
            anchored_weight += _coverage_value(
                day_details.get("same_week_actual_amc_ratio_weight"),
                default=0.0,
            )
        elif day_details.get("same_week_actual_seat_ratio_factor"):
            anchored_days.append(day_name)
            anchored_weight += _coverage_value(
                day_details.get("same_week_actual_seat_ratio_weight"),
                default=0.0,
            )
        elif day_details.get("same_week_actual_seat_scale_factor"):
            anchored_days.append(day_name)
            anchored_weight += _coverage_value(
                day_details.get("same_week_actual_seat_scale_weight"),
                default=0.0,
            )

    if not anchored_days:
        return 0.0
    coverage = _coverage_value(
        pred.get("seat_weighted_coverage_ratio", pred.get("coverage_ratio")),
        default=0.0,
    )
    n_days = int(_positive_float(pred.get("n_days")) or 0)
    day_support = _clamp(n_days / len(OPENING_WEEKEND_DAYS), 0.0, 1.0)
    anchor_support = _clamp(anchored_weight / 2.25, 0.0, 1.0)
    anchored_day_support = _clamp(len(set(anchored_days)) / 3.0, 0.0, 1.0)
    actual_support = _clamp(actual_share / 0.12, 0.0, 1.0)
    suppression = coverage * day_support * max(
        anchor_support,
        anchored_day_support * 0.90,
        actual_support * 0.75,
    )
    return _clamp(suppression, 0.0, 0.90)


def historical_residual_regression(pred, cal):
    """Estimate a shrunken actual/predicted residual from settled history.

    This is a guardrail on top of the seat forecast, not a replacement for it:
    the current seat count remains the driver and the learned residual is capped
    heavily until there are many same-quality settled movies.
    """
    if not cal:
        return None

    values = []
    metadata = load_movie_metadata()
    for entry in seat_regression.fitting_history((cal or {}).get("history", []))[-20:]:
        if not _actual_status_is_final(entry):
            continue
        if _movie_matches(pred.get("movie", ""), entry.get("movie", "")):
            continue
        predicted = _positive_float(entry.get("predicted_mid"))
        actual = _positive_float(entry.get("actual_total", entry.get("actual")))
        if not predicted or not actual:
            continue
        weight = _historical_residual_weight(pred, entry, metadata=metadata)
        if weight <= 0:
            continue
        ratio = _clamp(
            actual / predicted,
            RESIDUAL_REGRESSION_RATIO_MIN,
            RESIDUAL_REGRESSION_RATIO_MAX,
        )
        values.append((ratio, weight, entry))

    if len(values) < RESIDUAL_REGRESSION_MIN_OBS:
        return None

    total_weight = sum(weight for _, weight, _ in values)
    if total_weight <= 0:
        return None

    log_ratio = sum(log(ratio) * weight for ratio, weight, _ in values) / total_weight
    raw_factor = exp(log_ratio)
    strength = min(
        RESIDUAL_REGRESSION_MAX_STRENGTH,
        total_weight / (total_weight + RESIDUAL_REGRESSION_PRIOR_WEIGHT),
    )
    same_week_actual_suppression = same_week_actual_residual_suppression(pred)
    if same_week_actual_suppression > 0:
        strength *= 1.0 - same_week_actual_suppression
    if strength <= 0.0001:
        return None
    factor = 1.0 + (raw_factor - 1.0) * strength
    factor = _clamp(
        factor,
        RESIDUAL_REGRESSION_FACTOR_MIN,
        RESIDUAL_REGRESSION_FACTOR_MAX,
    )
    return {
        "factor": factor,
        "raw_factor": raw_factor,
        "strength": strength,
        "same_week_actual_suppression": same_week_actual_suppression,
        "n": len(values),
        "effective_weight": total_weight,
        "examples": [
            {
                "movie": entry.get("movie"),
                "weekend_of": entry.get("weekend_of"),
                "ratio": ratio,
                "weight": weight,
            }
            for ratio, weight, entry in sorted(
                values,
                key=lambda item: item[1],
                reverse=True,
            )[:5]
        ],
    }


EMPIRICAL_DAILY_FEATURES = (
    "intercept",
    "is_snapshot",
    "is_thursday",
    "is_friday",
    "is_saturday",
    "is_sunday",
    "lead_same_day",
    "lead_next_day",
    "lead_multi_day",
    "lead_long_lead",
    "log_predicted_m",
    "log_n_theatres",
    "log_avg_showings_per_cinema",
    "log_national_theatre_count",
    "coverage_ratio",
)


def _empirical_feature_value(row, key):
    if key == "intercept":
        return 1.0
    if key == "is_snapshot":
        return 1.0 if row.get("is_snapshot") else 0.0
    day = row.get("day") or row.get("day_of_week") or ""
    if key == "is_thursday":
        return 1.0 if day == "Thursday" else 0.0
    if key == "is_friday":
        return 1.0 if day == "Friday" else 0.0
    if key == "is_saturday":
        return 1.0 if day == "Saturday" else 0.0
    if key == "is_sunday":
        return 1.0 if day == "Sunday" else 0.0
    lead_bucket = row.get("lead_bucket") or ""
    if key == "lead_same_day":
        return 1.0 if lead_bucket == "same_day" else 0.0
    if key == "lead_next_day":
        return 1.0 if lead_bucket == "next_day" else 0.0
    if key == "lead_multi_day":
        return 1.0 if lead_bucket == "multi_day" else 0.0
    if key == "lead_long_lead":
        return 1.0 if lead_bucket == "long_lead" else 0.0
    if key == "log_predicted_m":
        return log(max(_positive_float(row.get("predicted_m")) or 0.0, 0.05))
    if key == "log_n_theatres":
        return log(max(_positive_float(row.get("n_theatres")) or 1.0, 1.0) / 425.0)
    if key == "log_avg_showings_per_cinema":
        return log(max(_positive_float(row.get("avg_showings_per_cinema")) or 0.5, 0.5) / 4.0)
    if key == "log_national_theatre_count":
        count = _positive_float(row.get("national_theatre_count"))
        return log(max(count or NATIONAL_WIDE_RELEASE_BASELINE_THEATRES, 1000.0) / NATIONAL_WIDE_RELEASE_BASELINE_THEATRES)
    if key == "coverage_ratio":
        return _coverage_value(
            row.get("coverage_ratio", row.get("effective_coverage_ratio")),
            default=0.0,
        )
    return 0.0


def _empirical_feature_vector(row, features=EMPIRICAL_DAILY_FEATURES):
    return [_empirical_feature_value(row, feature) for feature in features]


def _log_similarity(a, b, *, scale=1.0, default=0.70):
    a_value = _positive_float(a)
    b_value = _positive_float(b)
    if not a_value or not b_value:
        return default
    return exp(-abs(log(a_value / b_value)) * scale)


def _empirical_day_similarity(current_day, example_day):
    if current_day == example_day:
        return 1.0
    if current_day not in OPENING_WEEKEND_DAYS or example_day not in OPENING_WEEKEND_DAYS:
        return 0.25
    if {current_day, example_day} <= {"Friday", "Saturday", "Sunday"}:
        return 0.55
    return 0.25


def _empirical_example_weight(current, example):
    coverage = _coverage_value(
        example.get("coverage_ratio", example.get("effective_coverage_ratio")),
        default=0.0,
    )
    if coverage <= 0:
        return 0.0
    day_weight = _empirical_day_similarity(current.get("day"), example.get("day"))
    theatre_weight = _log_similarity(
        current.get("n_theatres"),
        example.get("n_theatres"),
        scale=0.50,
    )
    showings_weight = _log_similarity(
        current.get("avg_showings_per_cinema"),
        example.get("avg_showings_per_cinema"),
        scale=0.80,
    )
    national_weight = _log_similarity(
        current.get("national_theatre_count"),
        example.get("national_theatre_count"),
        scale=0.45,
        default=0.80,
    )
    source_weight = 1.0
    if bool(current.get("is_snapshot")) != bool(example.get("is_snapshot")):
        source_weight = 0.70
    lead_weight = 1.0
    current_lead = current.get("lead_bucket")
    example_lead = example.get("lead_bucket")
    if current_lead or example_lead:
        lead_weight = 1.0 if current_lead == example_lead else 0.65
    return max(
        0.0,
        coverage
        * day_weight
        * theatre_weight
        * showings_weight
        * national_weight
        * source_weight
        * lead_weight,
    )


def _solve_weighted_ridge(features, targets, weights, l2=2.0):
    if not features:
        return None
    n = len(features[0])
    matrix = [[0.0 for _ in range(n)] for _ in range(n)]
    vector = [0.0 for _ in range(n)]
    for row, target, weight in zip(features, targets, weights):
        if weight <= 0:
            continue
        for i in range(n):
            vector[i] += weight * row[i] * target
            for j in range(n):
                matrix[i][j] += weight * row[i] * row[j]
    for i in range(1, n):
        matrix[i][i] += l2

    for i in range(n):
        pivot = max(range(i, n), key=lambda idx: abs(matrix[idx][i]))
        if abs(matrix[pivot][i]) < 1e-9:
            return None
        if pivot != i:
            matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
            vector[i], vector[pivot] = vector[pivot], vector[i]
        pivot_value = matrix[i][i]
        for j in range(i, n):
            matrix[i][j] /= pivot_value
        vector[i] /= pivot_value
        for k in range(n):
            if k == i:
                continue
            factor = matrix[k][i]
            if abs(factor) < 1e-12:
                continue
            for j in range(i, n):
                matrix[k][j] -= factor * matrix[i][j]
            vector[k] -= factor * vector[i]
    return vector


def empirical_daily_residual_regression(current, examples, *,
                                        min_examples=EMPIRICAL_DAILY_REGRESSION_MIN_EXAMPLES,
                                        prior_weight=EMPIRICAL_DAILY_REGRESSION_PRIOR_WEIGHT,
                                        max_strength=EMPIRICAL_DAILY_REGRESSION_MAX_STRENGTH,
                                        factor_min=EMPIRICAL_DAILY_FACTOR_MIN,
                                        factor_max=EMPIRICAL_DAILY_FACTOR_MAX,
                                        l2=2.0):
    """Current-feature local ridge regression for actual/seat residuals.

    This is deliberately residual-based: the observed seat/snapshot estimate
    remains the main signal, and historical actuals only learn how similar
    theatre/showing/coverage profiles have missed before.
    """
    predicted = _positive_float(current.get("predicted_m"))
    if not predicted:
        return None

    training_rows = []
    for example in examples or []:
        example_pred = _positive_float(example.get("predicted_m"))
        actual = _positive_float(example.get("actual_m"))
        if not example_pred or not actual:
            continue
        weight = _empirical_example_weight(current, example)
        if weight <= 0:
            continue
        ratio = _clamp(actual / example_pred, factor_min, factor_max)
        training_rows.append((example, ratio, weight))

    if len(training_rows) < min_examples:
        return None

    x_rows = [_empirical_feature_vector(example) for example, _, _ in training_rows]
    y_rows = [log(ratio) for _, ratio, _ in training_rows]
    weights = [weight for _, _, weight in training_rows]
    beta = _solve_weighted_ridge(x_rows, y_rows, weights, l2=l2)

    if beta:
        current_x = _empirical_feature_vector(current)
        raw_factor = exp(sum(coef * value for coef, value in zip(beta, current_x)))
    else:
        total_weight = sum(weights)
        if total_weight <= 0:
            return None
        raw_factor = exp(
            sum(log(ratio) * weight for _, ratio, weight in training_rows)
            / total_weight
        )

    raw_factor = _clamp(raw_factor, factor_min, factor_max)
    effective_weight = sum(weights)
    strength = min(
        max_strength,
        effective_weight / (effective_weight + max(0.0, prior_weight)),
    )
    factor = 1.0 + ((raw_factor - 1.0) * strength)
    factor = _clamp(factor, factor_min, factor_max)
    return {
        "factor": factor,
        "raw_factor": raw_factor,
        "strength": strength,
        "n": len(training_rows),
        "effective_weight": effective_weight,
        "features": [
            "predicted_m",
            "day",
            "n_theatres",
            "avg_showings_per_cinema",
            "national_theatre_count",
            "coverage_ratio",
        ],
        "model_features": list(EMPIRICAL_DAILY_FEATURES),
        "examples": [
            {
                "movie": example.get("movie"),
                "weekend_of": example.get("weekend_of"),
                "day": example.get("day"),
                "ratio": ratio,
                "weight": weight,
                "predicted_m": example.get("predicted_m"),
                "actual_m": example.get("actual_m"),
                "avg_showings_per_cinema": example.get("avg_showings_per_cinema"),
                "n_theatres": example.get("n_theatres"),
            }
            for example, ratio, weight in sorted(
                training_rows,
                key=lambda item: item[2],
                reverse=True,
            )[:6]
        ],
    }


def _detail_mid_m(details):
    return (_positive_float((details or {}).get("domestic_mid")) or 0.0) / 1_000_000


def _detail_bound_m(details, key, fallback_m):
    value = _positive_float((details or {}).get(key))
    return (value / 1_000_000) if value is not None else fallback_m


def _recompute_weekend_from_daily_detail_m(daily_details, cal):
    day_weights = get_day_weights(cal)
    values = {
        day: _detail_mid_m(details)
        for day, details in (daily_details or {}).items()
        if day in OPENING_WEEKEND_DAYS and _detail_mid_m(details) > 0
        and not details.get("excluded_from_weekend")
    }
    if not values:
        return None
    low_values = {
        day: _detail_bound_m(daily_details[day], "domestic_low", values[day])
        for day in values
    }
    high_values = {
        day: _detail_bound_m(daily_details[day], "domestic_high", values[day])
        for day in values
    }
    collected_share = sum(day_weights.get(day, 0.0) for day in values)
    scale = 1.0
    if 0 < collected_share < 0.99:
        scale = 1.0 / collected_share
    mid = sum(values.values()) * scale
    low = sum(low_values.values()) * scale
    high = sum(high_values.values()) * scale
    # Floor the band width by the day-count confidence range. Summing per-day
    # bounds and scaling the midpoint up for missing days captures the per-day
    # spread but NOT the uncertainty of extrapolating most of the weekend from a
    # few collected days. Without this, a Thursday-only forecast reports
    # high ~= mid — falsely confident a film can't exceed its point estimate,
    # which badly low-balls the upside on big/early reads (e.g. tentpoles whose
    # only data is preview night). Widening only touches the interval; `mid`
    # (the scored point estimate) is never changed, so accuracy is unaffected
    # and full-weekend reads (4 days -> ~0.96-1.05 band) barely move.
    lo_mult, hi_mult = DAY_CONFIDENCE.get(len(values), (0.70, 1.40))
    low = min(low, mid * lo_mult)
    high = max(high, mid * hi_mult)
    return {
        "mid_m": mid,
        "low_m": min(low, mid),
        "high_m": max(high, mid),
        "collected_share": collected_share,
        "days": sorted(values),
    }


def _empirical_current_from_details(day, details, predicted_m,
                                    national_theatre_count=None):
    coverage = details.get(
        "effective_strategic_coverage_ratio",
        details.get("effective_coverage_ratio", details.get("coverage_ratio")),
    )
    lead_bucket = details.get("lead_bucket")
    is_snapshot = bool(
        details.get("snapshot_calibration_support_factor") is not None
        or lead_bucket in SNAPSHOT_LEAD_BUCKETS
        or details.get("snapshot_source")
    )
    return {
        "day": day,
        "predicted_m": predicted_m,
        "n_theatres": details.get("n_theatres"),
        "avg_showings_per_cinema": details.get("avg_showings_per_cinema"),
        "coverage_ratio": coverage,
        "national_theatre_count": national_theatre_count,
        "lead_bucket": lead_bucket,
        "is_snapshot": is_snapshot,
    }


def _apply_empirical_factor_to_details(details, factor_info, prefix):
    factor = _positive_float((factor_info or {}).get("factor"))
    if not details or not factor:
        return details
    adjusted = dict(details)
    adjusted[f"{prefix}_factor"] = round(factor, 4)
    adjusted[f"{prefix}_raw_factor"] = round(factor_info.get("raw_factor", factor), 4)
    adjusted[f"{prefix}_strength"] = round(factor_info.get("strength", 0.0), 4)
    adjusted[f"{prefix}_n"] = factor_info.get("n", 0)
    for key in ("domestic_mid", "domestic_low", "domestic_high"):
        value = _positive_float(adjusted.get(key))
        if value is None:
            continue
        adjusted[f"pre_{prefix}_{key}"] = value
        adjusted[key] = value * factor
    return adjusted


def _snapshot_empirical_basis_details(details):
    """Use the direct snapshot-to-day estimate as the regression input.

    The old snapshot layer could blend a future-day snapshot with a Thursday
    day-shape prior before the supervised residual model ever saw it. That made
    a single Thursday preview extrapolation dominate Fri/Sat/Sun even when we
    had real future-day reservation rows. Historical snapshot calibration is
    stored from the raw snapshot day estimate, so the empirical layer should
    compare raw snapshot to actual and then recompute the weekend from those
    daily rows.
    """
    if not details:
        return details
    adjusted = dict(details)
    replaced_any = False
    actual_residual_factor = _positive_float(
        adjusted.get("same_week_actual_snapshot_scale_factor")
    )
    for key in ("domestic_mid", "domestic_low", "domestic_high"):
        raw_key = f"raw_{key}"
        raw_value = _positive_float(adjusted.get(raw_key))
        if raw_value is None:
            continue
        adjusted[f"pre_empirical_snapshot_basis_{key}"] = adjusted.get(key)
        adjusted[key] = (
            raw_value * actual_residual_factor
            if actual_residual_factor else raw_value
        )
        replaced_any = True
    if replaced_any:
        adjusted["snapshot_empirical_basis"] = "raw_snapshot_to_actual"
        if actual_residual_factor:
            adjusted["snapshot_empirical_basis_actual_residual_factor"] = (
                actual_residual_factor
            )
    return adjusted


def apply_empirical_snapshot_regression(pred, examples, cal):
    snapshot_details = pred.get("snapshot_daily_details") or {}
    if not snapshot_details:
        return None

    adjusted_days = {}
    factor_by_day = {}
    for day, details in snapshot_details.items():
        basis_details = _snapshot_empirical_basis_details(details)
        predicted_m = _detail_mid_m(basis_details)
        if predicted_m <= 0:
            continue
        current = _empirical_current_from_details(
            day,
            basis_details,
            predicted_m,
            national_theatre_count=pred.get("national_theatre_count"),
        )
        factor_info = empirical_daily_residual_regression(
            current,
            examples,
            min_examples=EMPIRICAL_SNAPSHOT_REGRESSION_MIN_EXAMPLES,
            prior_weight=EMPIRICAL_SNAPSHOT_REGRESSION_PRIOR_WEIGHT,
            max_strength=EMPIRICAL_SNAPSHOT_REGRESSION_MAX_STRENGTH,
            factor_min=EMPIRICAL_SNAPSHOT_FACTOR_MIN,
            factor_max=EMPIRICAL_SNAPSHOT_FACTOR_MAX,
            l2=2.5,
        )
        if not factor_info:
            continue
        adjusted_days[day] = _apply_empirical_factor_to_details(
            basis_details,
            factor_info,
            "snapshot_empirical_regression",
        )
        factor_by_day[day] = factor_info

    if not adjusted_days:
        return None

    merged_snapshot_details = dict(snapshot_details)
    merged_snapshot_details.update(adjusted_days)
    pred["snapshot_daily_details"] = merged_snapshot_details

    combined_details = {}
    combined_details.update(pred.get("daily_details") or {})
    combined_details.update(merged_snapshot_details)
    recomputed = _recompute_weekend_from_daily_detail_m(combined_details, cal)
    if not recomputed:
        return None

    pred["pre_empirical_snapshot_mid_m"] = pred.get("snapshot_mid_m")
    pred["pre_empirical_snapshot_low_m"] = pred.get("snapshot_low_m")
    pred["pre_empirical_snapshot_high_m"] = pred.get("snapshot_high_m")
    pred["snapshot_mid_m"] = recomputed["mid_m"]
    pred["snapshot_low_m"] = recomputed["low_m"]
    pred["snapshot_high_m"] = recomputed["high_m"]
    pred["snapshot_empirical_regression_applied"] = True
    pred["snapshot_empirical_regression_days"] = sorted(adjusted_days)
    pred["snapshot_empirical_regression_factors"] = {
        day: {
            "factor": round(info["factor"], 4),
            "raw_factor": round(info["raw_factor"], 4),
            "strength": round(info["strength"], 4),
            "n": info["n"],
            "effective_weight": round(info["effective_weight"], 4),
            "examples": info["examples"],
        }
        for day, info in factor_by_day.items()
    }
    return pred["snapshot_empirical_regression_factors"]


_EMPIRICAL_SEAT_EXAMPLES_CACHE = {}
_EMPIRICAL_SNAPSHOT_EXAMPLES_CACHE = {}


def _empirical_file_mtime(path):
    try:
        return round(os.path.getmtime(path), 3)
    except OSError:
        return None


def _empirical_history_signature(cal):
    entries = []
    for entry in (cal or {}).get("history", []) or []:
        daily_actuals = entry.get("daily_actuals", {}) or {}
        snapshot_predictions = entry.get("snapshot_daily_predictions", {}) or {}
        entries.append((
            entry.get("movie", ""),
            entry.get("weekend_of", ""),
            entry.get("actual_total", entry.get("actual")),
            tuple(sorted(daily_actuals.items())),
            tuple(sorted(snapshot_predictions.items())),
            tuple(sorted(excluded_calibration_days(entry))),
        ))
    return tuple(entries)


def _empirical_cache_key(kind, cal):
    return (
        kind,
        MODEL_VERSION,
        _empirical_file_mtime(SEAT_CSV),
        _empirical_file_mtime(PRE_RESERVATION_CSV),
        _empirical_history_signature(cal),
    )


def _empirical_history_prediction(entry, cal):
    movie = (entry.get("movie") or "").strip()
    weekend_of = entry.get("weekend_of") or ""
    if not movie or not weekend_of:
        return None
    historical_seat_data = load_seat_data(weekend_of=weekend_of)
    movie_seat_data = movie_mapping_get(historical_seat_data, movie)
    if not movie_seat_data:
        return None
    # Cross-chain must be wired here too: these predictions are the BASELINE
    # the empirical residuals are measured against, so omitting a layer teaches
    # the correction the residuals of a model variant that no longer exists.
    return predict_movie(
        movie,
        movie_seat_data,
        [],
        cal,
        verbose=False,
        snapshot_data={},
        social_data={},
        daily_actual_overrides={},
        showtime_link_profiles={},
        cross_chain_data=load_cross_chain_occupancy(weekend_of=weekend_of),
        apply_empirical_regression=False,
    )


def _history_daily_actuals(entry):
    normalized = dict(entry)
    normalized["daily_actuals"] = {
        normalize_opening_day_name(day): value
        for day, value in (entry.get("daily_actuals") or {}).items()
    }
    return independent_daily_actuals(normalized)


def _empirical_example_from_details(movie, weekend_of, day, details, actual_m,
                                    national_theatre_count=None,
                                    source="seat"):
    predicted_m = _detail_mid_m(details)
    if predicted_m <= 0 or not actual_m or actual_m <= 0:
        return None
    current = _empirical_current_from_details(
        day,
        details,
        predicted_m,
        national_theatre_count=national_theatre_count,
    )
    current.update({
        "movie": movie,
        "weekend_of": weekend_of,
        "actual_m": actual_m,
        "source": source,
        "is_snapshot": source == "snapshot" or current.get("is_snapshot"),
    })
    return current


def empirical_seat_training_examples(cal, exclude_movie=None):
    """Build clean day-level seat→actual examples from settled history."""
    cache_key = _empirical_cache_key("seat", cal)
    if cache_key not in _EMPIRICAL_SEAT_EXAMPLES_CACHE:
        examples = []
        for entry in seat_regression.fitting_history((cal or {}).get("history", [])):
            movie = (entry.get("movie") or "").strip()
            weekend_of = entry.get("weekend_of") or ""
            daily_actuals = _history_daily_actuals(entry)
            if not movie or not weekend_of or not daily_actuals:
                continue
            pred = _empirical_history_prediction(entry, cal)
            if not pred:
                continue
            excluded = excluded_calibration_days(entry)
            for day, actual_m in daily_actuals.items():
                if day in excluded:
                    continue
                details = (pred.get("daily_details") or {}).get(day)
                if not details:
                    continue
                coverage = _coverage_value(
                    details.get("effective_coverage_ratio", details.get("coverage_ratio")),
                    default=0.0,
                )
                if coverage < EMPIRICAL_DAILY_TRAINING_MIN_COVERAGE:
                    continue
                example = _empirical_example_from_details(
                    movie,
                    weekend_of,
                    day,
                    details,
                    actual_m,
                    national_theatre_count=pred.get("national_theatre_count"),
                    source="seat",
                )
                if example:
                    example["training_coverage_ratio"] = round(coverage, 4)
                    examples.append(example)
        _EMPIRICAL_SEAT_EXAMPLES_CACHE[cache_key] = examples

    examples = list(_EMPIRICAL_SEAT_EXAMPLES_CACHE.get(cache_key, []))
    if exclude_movie:
        exclude_key = _movie_lookup_key(exclude_movie)
        examples = [
            example for example in examples
            if _movie_lookup_key(example.get("movie", "")) != exclude_key
        ]
    return examples


def empirical_snapshot_training_examples(cal, exclude_movie=None):
    """Build snapshot→actual day examples from settled history.

    These examples train how much pre-reserved seats usually under/overstate
    the final day, separate from the regular post-show seat-count layer.
    """
    cache_key = _empirical_cache_key("snapshot", cal)
    if cache_key not in _EMPIRICAL_SNAPSHOT_EXAMPLES_CACHE:
        examples = []
        for entry in seat_regression.fitting_history((cal or {}).get("history", [])):
            movie = (entry.get("movie") or "").strip()
            weekend_of = entry.get("weekend_of") or ""
            snapshot_predictions = entry.get("snapshot_daily_predictions", {}) or {}
            snapshot_coverage = entry.get("snapshot_daily_coverage_ratios", {}) or {}
            snapshot_leads = entry.get("snapshot_daily_lead_buckets", {}) or {}
            if not movie or not weekend_of or not snapshot_predictions:
                continue
            for raw_day, predicted_m in snapshot_predictions.items():
                day = normalize_opening_day_name(raw_day)
                if day not in OPENING_WEEKEND_DAYS:
                    continue
                actual_m, actual_confidence = snapshot_calibration_actual_for_day(
                    entry,
                    day,
                )
                predicted = _positive_float(predicted_m)
                coverage = _coverage_value(snapshot_coverage.get(day), default=0.0)
                if coverage <= 0:
                    coverage = _coverage_value(
                        (entry.get("daily_coverage_ratios", {}) or {}).get(day),
                        default=0.0,
                    )
                if (
                    not predicted
                    or not actual_m
                    or actual_m <= 0
                    or actual_confidence <= 0
                ):
                    continue
                effective_training_coverage = coverage * actual_confidence
                if effective_training_coverage < EMPIRICAL_SNAPSHOT_TRAINING_MIN_COVERAGE:
                    continue
                example = {
                    "movie": movie,
                    "weekend_of": weekend_of,
                    "day": day,
                    "predicted_m": predicted,
                    "actual_m": actual_m,
                    "coverage_ratio": effective_training_coverage,
                    "actual_confidence": actual_confidence,
                    "lead_bucket": snapshot_leads.get(day),
                    "n_theatres": (entry.get("daily_theatre_counts", {}) or {}).get(day),
                    "avg_showings_per_cinema": None,
                    "national_theatre_count": None,
                    "source": "snapshot",
                    "is_snapshot": True,
                }
                examples.append(example)
        _EMPIRICAL_SNAPSHOT_EXAMPLES_CACHE[cache_key] = examples

    examples = list(_EMPIRICAL_SNAPSHOT_EXAMPLES_CACHE.get(cache_key, []))
    if exclude_movie:
        exclude_key = _movie_lookup_key(exclude_movie)
        examples = [
            example for example in examples
            if _movie_lookup_key(example.get("movie", "")) != exclude_key
        ]
    return examples


def apply_empirical_seat_regression(pred, examples, cal):
    daily_details = pred.get("daily_details") or {}
    if not daily_details:
        return None

    adjusted_days = {}
    factor_by_day = {}
    for day, details in daily_details.items():
        if details.get("actual_override") or details.get("excluded_from_weekend"):
            continue
        predicted_m = _detail_mid_m(details)
        if predicted_m <= 0:
            continue
        current = _empirical_current_from_details(
            day,
            details,
            predicted_m,
            national_theatre_count=pred.get("national_theatre_count"),
        )
        current["is_snapshot"] = False
        factor_info = empirical_daily_residual_regression(
            current,
            examples,
            min_examples=EMPIRICAL_DAILY_REGRESSION_MIN_EXAMPLES,
            prior_weight=EMPIRICAL_DAILY_REGRESSION_PRIOR_WEIGHT,
            max_strength=EMPIRICAL_DAILY_REGRESSION_MAX_STRENGTH,
            factor_min=EMPIRICAL_DAILY_FACTOR_MIN,
            factor_max=EMPIRICAL_DAILY_FACTOR_MAX,
            l2=2.0,
        )
        if not factor_info:
            continue
        adjusted_days[day] = _apply_empirical_factor_to_details(
            details,
            factor_info,
            "seat_empirical_regression",
        )
        factor_by_day[day] = factor_info

    if not adjusted_days:
        return None

    merged_details = dict(daily_details)
    merged_details.update(adjusted_days)
    recomputed = _recompute_weekend_from_daily_detail_m(merged_details, cal)
    if not recomputed:
        return None

    pred["daily_details"] = merged_details
    pred["daily_estimates"] = {
        day: details.get("domestic_mid", 0)
        for day, details in merged_details.items()
    }
    pred["pre_empirical_seat_mid_m"] = pred.get("seat_mid_m")
    pred["pre_empirical_seat_low_m"] = pred.get("seat_low_m")
    pred["pre_empirical_seat_high_m"] = pred.get("seat_high_m")
    pred["seat_mid_m"] = recomputed["mid_m"]
    pred["seat_low_m"] = recomputed["low_m"]
    pred["seat_high_m"] = recomputed["high_m"]
    pred["blended_m"] = pred["seat_mid_m"]
    pred["blend_low_m"] = pred["seat_low_m"]
    pred["blend_high_m"] = pred["seat_high_m"]
    pred["seat_empirical_regression_applied"] = True
    pred["seat_empirical_regression_days"] = sorted(adjusted_days)
    pred["seat_empirical_regression_factors"] = {
        day: {
            "factor": round(info["factor"], 4),
            "raw_factor": round(info["raw_factor"], 4),
            "strength": round(info["strength"], 4),
            "n": info["n"],
            "effective_weight": round(info["effective_weight"], 4),
            "examples": info["examples"],
        }
        for day, info in factor_by_day.items()
    }
    return pred["seat_empirical_regression_factors"]


def attach_empirical_seat_snapshot_regression(pred, cal):
    """Attach supervised daily residual corrections trained from past actuals."""
    if not pred:
        return None
    seat_examples = empirical_seat_training_examples(
        cal,
        exclude_movie=pred.get("movie"),
    )
    snapshot_examples = empirical_snapshot_training_examples(
        cal,
        exclude_movie=pred.get("movie"),
    )
    pred["empirical_regression_training_counts"] = {
        "seat_daily_examples": len(seat_examples),
        "snapshot_daily_examples": len(snapshot_examples),
    }
    seat_result = apply_empirical_seat_regression(pred, seat_examples, cal)
    snapshot_result = apply_empirical_snapshot_regression(pred, snapshot_examples, cal)
    pred["empirical_regression_applied"] = bool(seat_result or snapshot_result)
    return {
        "seat": seat_result,
        "snapshot": snapshot_result,
    }


def build_social_signal_layer(movie, social_data):
    """Return a capped social buzz/sentiment modifier for one movie.

    Social data is intentionally secondary. The layer can only make a bounded
    multiplicative adjustment to the seat/comp/snapshot forecast, and missing
    social data returns None so the core seat model is unchanged.
    """
    signal = movie_mapping_get(social_data, movie)
    if not signal:
        return None

    try:
        sentiment = _clamp(float(signal.get("sentiment_score", 0.0)), -1.0, 1.0)
    except (TypeError, ValueError):
        sentiment = 0.0
    try:
        buzz = _clamp(float(signal.get("buzz_score", 0.0)), -1.0, 1.0)
    except (TypeError, ValueError):
        buzz = 0.0
    quality = _coverage_value(signal.get("signal_quality"), default=0.0)

    raw_adjustment = (
        SOCIAL_LAYER_SENTIMENT_WEIGHT * sentiment
        + SOCIAL_LAYER_BUZZ_WEIGHT * buzz
    )
    if quality < SOCIAL_LAYER_MIN_QUALITY_FOR_ADJUSTMENT:
        adjustment = 0.0
    else:
        adjustment = raw_adjustment * quality
    adjustment = _clamp(
        adjustment,
        -SOCIAL_LAYER_MAX_ADJUSTMENT,
        SOCIAL_LAYER_MAX_ADJUSTMENT,
    )
    return {
        "movie": movie,
        "weekend_of": signal.get("weekend_of"),
        "factor": round(1.0 + adjustment, 5),
        "adjustment_pct": round(adjustment * 100.0, 2),
        "raw_adjustment_pct": round(raw_adjustment * 100.0, 2),
        "sentiment_score": round(sentiment, 4),
        "buzz_score": round(buzz, 4),
        "buzz_source": signal.get("buzz_source", "neutral"),
        "signal_quality": round(quality, 4),
        "reach": round(float(signal.get("reach") or 0.0), 2),
        "social_media_universe_m": round(
            float(signal.get("social_media_universe_m") or 0.0),
            3,
        ),
        "rows": int(signal.get("rows") or 0),
        "platforms": signal.get("platforms") or [],
        "max_adjustment_pct": round(SOCIAL_LAYER_MAX_ADJUSTMENT * 100.0, 1),
    }


def attach_social_signal_prediction(pred, social_data):
    layer = build_social_signal_layer(pred.get("movie", ""), social_data)
    if not layer:
        return None
    pred["social_signal"] = layer
    return layer


def _importance_driver(rank, driver, importance, evidence, why, basis,
                       available=True, confidence=None, model_impact_m=None):
    confidence_value = importance if confidence is None else confidence
    return {
        "rank": rank,
        "priority_rank": rank,
        "driver": driver,
        "importance": int(round(_clamp(float(importance), 0.0, 100.0))),
        "available": bool(available),
        "confidence": int(round(_clamp(float(confidence_value), 0.0, 100.0))),
        "evidence": evidence,
        "why": why,
        "basis": basis,
        "model_impact_m": model_impact_m,
    }


def forecast_feature_importance(pred):
    """Rank the current forecast's live predictive drivers.

    These are not universal causal coefficients. They are an auditable model
    card for the current forecast: how much each available input is allowed to
    influence this prediction after coverage, calibration support, and missing
    data are considered.
    """
    daily_details = pred.get("daily_details") or {}
    thursday = daily_details.get("Thursday") or {}
    comps_active = bool(COMPS_IN_FORECAST and not pred.get("comp_model_excluded"))

    thursday_amc = _positive_float(
        thursday.get("sampled_amc_total", thursday.get("amc_total"))
    )
    thursday_day = _positive_float(
        thursday.get("domestic_mid") or thursday.get("raw_domestic_mid")
    )
    thursday_coverage = _coverage_value(
        thursday.get("effective_coverage_ratio", thursday.get("coverage_ratio")),
        default=_coverage_value(pred.get("seat_data_quality"), default=0.0),
    )
    if thursday_amc and thursday_day:
        thursday_importance = 90.0 + min(8.0, thursday_coverage * 8.0)
        thursday_available = True
        thursday_confidence = thursday_coverage * 100.0
        thursday_evidence = (
            f"{fmt_m(thursday_amc / 1_000_000)} sampled AMC -> "
            f"{fmt_m(thursday_day / 1_000_000)} Thursday seat gross; "
            f"{int(thursday.get('n_theatres') or 0)} AMC theatres, "
            f"{thursday_coverage:.0%} effective coverage"
        )
        if thursday.get("actual_override"):
            thursday_evidence += " with reported actual override"
    else:
        thursday_importance = 20.0
        thursday_available = False
        thursday_confidence = 0.0
        thursday_evidence = "missing Thursday sampled AMC gross; forecast leans on priors"

    pickup = pred.get("snapshot_pickup_profile") or {}
    reserved = _positive_float(pickup.get("reserved_seats_at_snapshot"))
    snapshot_days = pred.get("snapshot_days") or []
    snapshot_weight = _coverage_value(
        pred.get("snapshot_effective_model_weight", pred.get("snapshot_model_weight")),
        default=0.0,
    )
    snapshot_support = _coverage_value(
        pred.get("snapshot_calibration_support_factor"),
        default=0.0,
    )
    snapshot_coverage = _coverage_value(
        pred.get("snapshot_model_coverage_ratio", pred.get("snapshot_coverage_ratio")),
        default=0.0,
    )
    if pred.get("snapshot_mid_m") is not None and snapshot_days:
        snapshot_importance = 58.0 + snapshot_weight * 45.0 + snapshot_support * 8.0
        snapshot_available = True
        snapshot_confidence = (
            snapshot_weight * 45.0
            + snapshot_support * 35.0
            + snapshot_coverage * 20.0
        )
        reserved_text = (
            f"{int(reserved):,} reserved"
            if reserved is not None else "reserved-seat sample"
        )
        matched = int(pickup.get("n_matched_showtimes") or 0)
        matched_text = f", {matched:,} matched showtimes" if matched else ""
        snapshot_evidence = (
            f"{reserved_text} for {', '.join(snapshot_days)}; "
            f"model coverage {snapshot_coverage:.0%}, support {snapshot_support:.0%}, "
            f"weight {snapshot_weight:.0%}{matched_text}"
        )
    else:
        snapshot_importance = 18.0
        snapshot_available = False
        snapshot_confidence = 0.0
        snapshot_evidence = "no usable future-day snapshot layer in this forecast"

    avg_showings = _positive_float(
        pred.get("seat_comp_avg_showings_per_cinema")
        or pred.get("avg_showings_per_cinema")
    )
    if avg_showings:
        showing_signal = _clamp((avg_showings - 2.0) / 6.0, 0.0, 1.0)
        showing_importance = 55.0 + showing_signal * 22.0
        showing_available = True
        showing_confidence = 70.0 + showing_signal * 20.0
        showing_evidence = (
            f"{avg_showings:.1f} showings per AMC theatre; "
            "screens/room density informs release scale and daily capacity"
        )
    else:
        showing_importance = 24.0
        showing_available = False
        showing_confidence = 0.0
        showing_evidence = "missing showings-per-theatre density"

    release_scale = pred.get("seat_comp_release_scale") or "unknown"
    metadata_source = pred.get("seat_comp_metadata_source") or "missing"
    if release_scale == "tentpole":
        release_importance = 71.0
    elif release_scale == "event":
        release_importance = 64.0
    elif release_scale == "standard":
        release_importance = 50.0
    elif release_scale == "niche":
        release_importance = 42.0
    else:
        release_importance = 25.0
    release_available = release_scale != "unknown"
    if not release_available:
        release_confidence = 0.0
    elif metadata_source == "csv":
        release_confidence = 85.0
    elif metadata_source == "title_inferred":
        release_confidence = 60.0
    else:
        release_confidence = 50.0
    release_evidence = (
        f"{release_scale} release profile"
        if release_scale != "unknown" else "missing release-scale metadata"
    )

    national_count = _positive_float(pred.get("national_theatre_count"))
    if national_count:
        integrated = bool(pred.get("theatre_count_model_integrated") and comps_active)
        footprint = national_release_footprint_factor(national_count)
        national_importance = 55.0 + (8.0 if integrated else 0.0)
        national_available = True
        national_confidence = 80.0 if integrated else 65.0
        national_evidence = (
            f"{int(national_count):,} national theatres; "
            f"non-linear footprint x{footprint:.3f}"
            f"{' integrated in comp regression' if integrated else ''}"
        )
    else:
        national_importance = 22.0
        national_available = False
        national_confidence = 0.0
        national_evidence = "missing national theatre count; model uses release-scale fallback"

    thursday_share = _positive_float(pred.get("seat_comp_thursday_share"))
    external_share = _positive_float(pred.get("seat_comp_external_thursday_share"))
    if not comps_active:
        comp_importance = 10.0
        comp_available = False
        comp_confidence = 0.0
        comp_evidence = "historical comps disabled for production forecast"
        comp_driver = "Historical comp Thursday share"
        comp_why = "Preview-share comps are tracked for diagnostics but excluded from the production forecast."
        comp_basis = "diagnostic weighted comps plus local settled Thursday history"
    elif thursday_share:
        local_share = _positive_float(pred.get("seat_comp_local_thursday_share"))
        local_n = int(pred.get("seat_comp_local_thursday_n") or 0)
        local_weight = _coverage_value(
            pred.get("seat_comp_local_thursday_weight"),
            default=0.0,
        )
        comp_importance = 48.0 + min(10.0, local_n * 2.0) + local_weight * 8.0
        comp_available = True
        comp_confidence = 55.0 + min(20.0, local_n * 3.0) + local_weight * 15.0
        share_bits = [f"used {thursday_share:.1%}"]
        if external_share:
            share_bits.append(f"external {external_share:.1%}")
        if local_share:
            share_bits.append(
                f"local {local_share:.1%} n={local_n} w={local_weight:.0%}"
            )
        comp_evidence = "; ".join(share_bits)
        comp_driver = "Historical comp Thursday share"
        comp_why = "Preview-share history calibrates how much of the weekend is already captured."
        comp_basis = "weighted comps plus local settled Thursday history"
    else:
        comp_importance = 24.0
        comp_available = False
        comp_confidence = 0.0
        comp_evidence = "missing historical comp Thursday share"
        comp_driver = "Historical comp Thursday share"
        comp_why = "Preview-share comps are tracked for diagnostics but excluded from the production forecast."
        comp_basis = "diagnostic weighted comps plus local settled Thursday history"

    top_comps = pred.get("seat_comp_top_comps") or []
    audience_features = pred.get("seat_comp_audience_features") or ""
    if not comps_active:
        metadata_importance = 16.0
        metadata_available = False
        metadata_confidence = 0.0
        metadata_evidence = "comp metadata disabled for production forecast"
    elif top_comps:
        comp_names = ", ".join(comp.get("movie", "") for comp in top_comps[:3])
        metadata_importance = 45.0 + min(8.0, len(top_comps) * 1.5)
        metadata_available = True
        metadata_confidence = 72.0 if metadata_source == "csv" else 56.0
        metadata_evidence = (
            f"{metadata_source} metadata; comps {comp_names}"
            f"{f'; {audience_features}' if audience_features else ''}"
        )
    elif metadata_source != "missing":
        metadata_importance = 34.0
        metadata_available = True
        metadata_confidence = 45.0
        metadata_evidence = f"{metadata_source} metadata, but no weighted comps"
    else:
        metadata_importance = 18.0
        metadata_available = False
        metadata_confidence = 0.0
        metadata_evidence = "missing genre/franchise/audience metadata"

    social = pred.get("social_signal") or {}
    if social:
        quality = _coverage_value(social.get("signal_quality"), default=0.0)
        integrated = bool(pred.get("social_signal_model_integrated") and comps_active)
        social_importance = 24.0 + quality * 25.0 + (5.0 if integrated else 0.0)
        social_available = True
        social_confidence = quality * 100.0
        platforms = ", ".join(social.get("platforms") or [])
        if integrated:
            social_evidence = "integrated into comp regression"
        else:
            social_evidence = f"standalone x{social.get('factor', 1.0):.3f}"
        social_evidence += (
            f"; buzz {social.get('buzz_score', 0):+.2f}, "
            f"sentiment {social.get('sentiment_score', 0):+.2f}, "
            f"quality {quality:.0%}"
            f"{f', {platforms}' if platforms else ''}"
        )
    else:
        social_importance = 12.0
        social_available = False
        social_confidence = 0.0
        social_evidence = "no current social signal; neutral in forecast"

    drivers = [
        _importance_driver(
            1,
            "Thursday sampled AMC gross",
            thursday_importance,
            thursday_evidence,
            "Observed same-week paid-seat demand is the strongest anchor.",
            "seat rows -> sampled AMC gross -> national daily gross",
            available=thursday_available,
            confidence=thursday_confidence,
            model_impact_m=(
                thursday_day / 1_000_000 if thursday_day is not None else None
            ),
        ),
        _importance_driver(
            2,
            "Snapshot reserved seats for Fri/Sat/Sun",
            snapshot_importance,
            snapshot_evidence,
            "Future-day reservations indicate remaining weekend demand before final seat counts.",
            "pre-reservation rows -> pickup/frontload layer",
            available=snapshot_available,
            confidence=snapshot_confidence,
            model_impact_m=pred.get("snapshot_mid_m"),
        ),
        _importance_driver(
            3,
            "Showings per AMC theatre",
            showing_importance,
            showing_evidence,
            "Per-theatre show density captures room allocation and distributor/exhibitor confidence.",
            "captured showtimes divided by sampled AMC theatres",
            available=showing_available,
            confidence=showing_confidence,
        ),
        _importance_driver(
            4,
            "Release scale / tentpole flag",
            release_importance,
            release_evidence,
            "Release class controls footprint and day-shape priors around the seat forecast.",
            "metadata plus observed AMC footprint",
            available=release_available,
            confidence=release_confidence,
        ),
        _importance_driver(
            5,
            "National theatre count",
            national_importance,
            national_evidence,
            "National footprint converts tracked AMC demand to the wider market non-linearly.",
            "reported theatre count -> footprint factor",
            available=national_available,
            confidence=national_confidence,
        ),
        _importance_driver(
            6,
            comp_driver,
            comp_importance,
            comp_evidence,
            comp_why,
            comp_basis,
            available=comp_available,
            confidence=comp_confidence,
        ),
        _importance_driver(
            7,
            "Genre/franchise/audience metadata",
            metadata_importance,
            metadata_evidence,
            "Metadata remains diagnostic when comps are disabled; release scale is handled separately.",
            "genre, franchise, audience, rating, scores, and social metadata",
            available=metadata_available,
            confidence=metadata_confidence,
        ),
        _importance_driver(
            8,
            "Social signal",
            social_importance,
            social_evidence,
            "Social buzz/sentiment is secondary and capped unless trained into comp regression.",
            "social rows -> bounded adjustment or comp-regression feature",
            available=social_available,
            confidence=social_confidence,
        ),
    ]

    strength_order = sorted(
        drivers,
        key=lambda item: (-item["importance"], item["priority_rank"]),
    )
    for strength_rank, driver in enumerate(strength_order, start=1):
        driver["strength_rank"] = strength_rank

    # Keep the user-facing order stable and intentional. `rank` is the model
    # priority stack; `strength_rank` is where the current available evidence
    # sorts by computed driver strength.
    return drivers


def _metadata_with_social_signal(target, social):
    """Return TargetMetadata enriched with current-weekend social fields."""
    if not target or not social:
        return target
    social_media_universe_m = _positive_float(social.get("social_media_universe_m")) or 0.0
    if social_media_universe_m <= 0:
        # For generic platform rows we only have the model's reach proxy. Keep
        # that on the same rough million-user scale so historical RelishMix SMU
        # can still train the comp regression when current social rows exist.
        social_media_universe_m = max(float(social.get("reach") or 0.0), 0.0) / 1000.0
    quality = _coverage_value(social.get("signal_quality"), default=0.0)
    sentiment = float(social.get("sentiment_score") or 0.0)
    buzz = float(social.get("buzz_score") or 0.0)
    if quality < SOCIAL_LAYER_MIN_QUALITY_FOR_ADJUSTMENT:
        sentiment = 0.0
        buzz = 0.0
    return replace(
        target,
        social_media_universe_m=social_media_universe_m,
        social_sentiment_score=sentiment,
        social_buzz_score=buzz,
    )


# ── Review / word-of-mouth signal ────────────────────────────────────────────
#
# Reviews/WOM affect the back of the weekend (the Sunday hold), NOT the opening
# headline — validated on the 217-film comp library: corr(RT audience score,
# Sunday share) = +0.35, while corr with the Thursday→weekend multiple ≈ 0. So
# the effect is a small, bounded trim/boost to the Sunday portion (a 50-vs-95
# RT gap moves the weekend total by only ~-2.7%..+1.0%). Neutral when a film has
# no review score. Leak-safe via as_of_date / through_date in replay.

REVIEW_FACTOR_FLOOR = 0.94   # safety clamp on the weekend multiplier
REVIEW_FACTOR_CAP = 1.04
_REVIEW_REGRESSIONS = {}   # score column -> (intercept, slope, mean_score, base_sunday_share)
# Review/WOM audience signals in priority order. IMDb is primary — on the comp
# library it predicts the Sunday hold about as well as RT verified audience
# (r≈0.32 vs 0.35) and is the source the operator trusts over RT — with RT
# verified audience as the fallback. RT critic tested redundant with audience
# (subsumed at r=0.53; no LOO gain), so it is not used.
REVIEW_SIGNAL_PRIORITY = (("imdb_rating", "IMDb"), ("rt_audience_score", "RT audience"))


def load_reviews_data(weekend_of=None, through_date=None):
    """Load review/WOM scores grouped by movie (latest as_of_date per movie).

    data/reviews.csv is data-source agnostic (RT audience/critic, IMDb). Leak-
    safe: rows dated after through_date are ignored in replay. Returns {} (the
    review layer stays neutral) when the file is absent or empty.
    """
    if not os.path.exists(REVIEWS_CSV):
        return {}
    latest = {}   # movie -> (as_of_date, row)
    with open(REVIEWS_CSV, "r") as f:
        for row in csv.DictReader(f):
            movie = (row.get("movie_title") or row.get("movie") or "").strip()
            if not movie:
                continue
            row_weekend = (row.get("weekend_of") or "").strip()
            if weekend_of and row_weekend and row_weekend != weekend_of:
                continue
            as_of = (row.get("as_of_date") or "").strip()
            if through_date and as_of and as_of > through_date:
                continue
            prev = latest.get(movie)
            if prev is None or as_of >= prev[0]:
                latest[movie] = (as_of, row)
    return {movie: row for movie, (_as_of, row) in latest.items()}


def _review_sunday_regression(column="imdb_rating"):
    """Fit sunday_share ~ <column> on the comp library (cached per column)."""
    cached = _REVIEW_REGRESSIONS.get(column)
    if cached is not None:
        return cached
    pts = []
    try:
        with open(os.path.join(DATA_DIR, "historical-comps.csv"), "r") as f:
            for r in csv.DictReader(f):
                try:
                    ow = float(r.get("opening_weekend_m") or 0)
                    sun = float(r.get("sunday_m") or 0)
                    sc = float(r.get(column) or 0)
                except (TypeError, ValueError):
                    continue
                if ow > 0 and sun > 0 and sc > 0:
                    pts.append((sc, sun / ow))
    except OSError:
        pts = []
    if len(pts) < 20:
        _REVIEW_REGRESSIONS[column] = (None, 0.0, 0.0, 0.0)   # not enough data → neutral
        return _REVIEW_REGRESSIONS[column]
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    denom = sum((p[0] - mx) ** 2 for p in pts)
    slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / denom if denom else 0.0
    intercept = my - slope * mx
    base_share = intercept + slope * mx
    _REVIEW_REGRESSIONS[column] = (intercept, slope, mx, base_share)
    return _REVIEW_REGRESSIONS[column]


def review_weekend_factor(score, column="imdb_rating"):
    """Bounded weekend multiplier from a film's audience review score.

    Translates the comp-calibrated Sunday-share shift into a weekend-level
    factor: factor = 1 + base_sunday_share * (predicted_share(score)/base - 1).
    `column` picks the comp-calibrated scale the score is on (IMDb 0-10 or RT
    audience 0-100). Returns 1.0 (neutral) when no score or insufficient comps.
    """
    if not score:
        return 1.0
    intercept, slope, _mean, base_share = _review_sunday_regression(column)
    if not base_share or slope == 0.0:
        return 1.0
    predicted_share = intercept + slope * float(score)
    sunday_factor = predicted_share / base_share
    weekend_factor = 1.0 + base_share * (sunday_factor - 1.0)
    return max(REVIEW_FACTOR_FLOOR, min(REVIEW_FACTOR_CAP, weekend_factor))


def attach_review_signal(pred, reviews_data):
    """Attach the review/WOM layer (IMDb-primary, RT-audience fallback).

    Neutral (factor 1.0) when the film has no review score in reviews.csv.
    """
    movie = pred.get("movie", "")
    row = movie_mapping_get(reviews_data or {}, movie, None) or {}
    score = None
    column = "imdb_rating"
    label = ""
    for col, name in REVIEW_SIGNAL_PRIORITY:
        try:
            value = float(row.get(col) or 0) or None
        except (TypeError, ValueError):
            value = None
        if value:
            score, column, label = value, col, name
            break
    factor = review_weekend_factor(score, column)
    pred["review_score"] = score
    pred["review_score_source"] = label
    pred["review_weekend_factor"] = factor
    pred["review_signal"] = {
        "score": score,
        "score_source": label,            # "IMDb" or "RT audience"
        "weekend_factor": round(factor, 4),
        "impact_pct": round((factor - 1.0) * 100, 1),
        "source": row.get("source", ""),
        "active": bool(score) and factor != 1.0,
    }
    return pred


# Post-Friday anchor. Once Friday is an observed seat day, a soft (or strong)
# Friday is fresh ground truth that pre-weekend reservations can't see — so the
# headline blends with (observed Thu+Fri) × a front-load-aware Friday→weekend
# multiplier. Validated +1.5 pts MAE on the as-of-Saturday history (n=11); every
# blend weight 33–67% improves, so it isn't knife-edged. Inert until Friday is
# observed, so the as-of-Thursday path is unchanged.
# 0.5 -> 0.25 (2026-08-23): the new Friday-stage backtest measured the anchor
# COSTING accuracy at w=0.5 (MAE 20.6% vs 20.1% at w=0.25 vs 19.6% with no
# anchor, n=21) while the Friday-stage under-bias (~-10.5% signed) stays flat
# across weights — i.e. the bias lives in the seat layer, and the anchor adds
# noise on top. Halved rather than removed: the July validate_anchor_decay
# evidence showed it protects genuinely soft Fridays (Supergirl class), and
# the harness is new — revisit full removal once it has more films.
FRIDAY_ANCHOR_BLEND_WEIGHT = 0.25
_FRIDAY_WEEKEND_MULTIPLIERS = None   # (global, {audience_type: (mult, n)})

# Conformal interval floor. Audit 2026-07-08: only 8/18 recorded actuals fell
# inside the model's stated bands (44% coverage; a good band covers ~85%) — the
# intervals were systematically overconfident (Young Washington: band [6.8, 8.5],
# actual 19.4). Fix: floor the final band with empirical LOO quantiles of the
# model's own actual/predicted ratios from calibration history. Trimming the
# k-th extreme ratio each side targets ~(n-2k+1)/(n+1) coverage (~80% at n=19,
# k=2). The floor only ever WIDENS a band, never narrows, and needs >=10 history
# films (else no-op), so early-history replays are unchanged.
CONFORMAL_MIN_HISTORY = 10
CONFORMAL_TRIM = 2
# Size-conditional bands: the model's 2x blowups all came from SMALL films
# (Young Washington 2.33, Passenger 2.05, Breadwinner 1.46 — thin coverage,
# supply confounds), while it has NEVER missed a >= $40M film by more than ~20%
# (n=8 ratio range 0.80-1.11). Pooling both regimes gave a $114M tentpole an
# absurd [0.71, 2.04] band. Tentpoles get their own reference class, expanded by
# a 1.3x margin (finite-n humility) with a +/-15% minimum half-width; small
# films keep the pooled k-trim band, which is honestly wide.
CONFORMAL_TENTPOLE_MIN_M = 40.0
CONFORMAL_BUCKET_MIN_N = 6
CONFORMAL_BUCKET_MARGIN = 1.3
CONFORMAL_MIN_HALF_WIDTH = 0.15


COMP_MULTIPLIER_MODE = (os.environ.get("COMP_MULTIPLIER_MODE") or "on").strip().lower()
COMP_MULTIPLIER_WEIGHT = float(os.environ.get("COMP_MULTIPLIER_WEIGHT") or 0.5)
# AFTER-PREVIEWS, CLOSED-GATE ALTERNATIVE (2026-11-10 audit; NOT the default).
# Only reachable with PREVIEWS_GATE_MODE=seats, where stage_gated_overrides
# really withholds reported previews until Friday seats exist; they then enter
# as a comp-multiplier second opinion at this weight instead of as an override.
# Replay as of Thursday night over all 31 history films
# (scripts/after_previews_headline_backtest.py, frozen calibrations):
#   no previews                              18.5% MAE, median 11.2%, signed -5.4%
#   gate open = production (override + 0.5)  15.2%,     median  8.9%, signed -2.5%
#   gate closed, this weight 0.3 / 0.4 / 0.5 16.2 / 15.6 / 15.1%, median ~11%, signed -7%
# The closed gate is no better (closer on 13 of 31 at 0.4), so production keeps
# the open gate; the knob stays so the comparison can be re-run as films accrue.
COMP_MULTIPLIER_PREVIEWS_WEIGHT = float(os.environ.get("COMP_MULTIPLIER_PREVIEWS_WEIGHT") or 0.4)
COMP_MULTIPLIER_SHRINK = 4.0
COMP_MULTIPLIER_MIN_FILMS = 10


FAMILY_SEASON_MODE = (os.environ.get("FAMILY_SEASON_MODE") or "on").strip().lower()
FAMILY_SEASON_MIN_N = 3
SCHOOL_BREAK_MMDD = ("06-10", "08-20")   # US K-12 summer break, opening Friday


def school_break(weekend_of):
    """True when the opening Friday falls in the US summer school break."""
    return SCHOOL_BREAK_MMDD[0] <= str(weekend_of)[5:10] <= SCHOOL_BREAK_MMDD[1]


def class_opening_multiplier(cal, audience_type, basis, exclude=None, weekend_of=None):
    """Median opening-weekend / reported-day multiplier from recorded dailies.

    basis "previews": weekend / Thursday previews; "thu_fri": weekend /
    (Thursday + Friday). Audience-class median shrunk toward the global median
    (k=COMP_MULTIPLIER_SHRINK). Only history before `weekend_of` and never the
    film itself (`exclude` = (weekend_of, movie)), like conformal_ratio_band."""
    rows = []
    try:
        metadata = load_movie_metadata()
    except Exception:
        metadata = {}
    for entry in (cal or {}).get("history", []) or []:
        if exclude and (entry.get("weekend_of"), entry.get("movie")) == tuple(exclude):
            continue
        if weekend_of and entry.get("weekend_of") and entry["weekend_of"] >= weekend_of:
            continue
        if entry.get("non_preview_thursday"):
            continue          # a full opening Thursday is not a preview gross
        daily = entry.get("daily_actuals") or {}
        total = _positive_float(entry.get("actual_total"))
        thu = _positive_float(daily.get("Thursday"))
        fri = _positive_float(daily.get("Friday"))
        if not total or not thu or (basis == "thu_fri" and not fri):
            continue
        denom = thu if basis == "previews" else thu + fri
        meta = metadata_for_movie(entry.get("movie", ""), metadata)
        rows.append((total / denom, (getattr(meta, "audience_type", "") or "").strip(),
                     entry.get("weekend_of") or ""))
    if len(rows) < COMP_MULTIPLIER_MIN_FILMS:
        return None
    global_median = statistics.median(m for m, _, _ in rows)
    aud = (audience_type or "").strip()
    cls = [m for m, a, _ in rows if aud and a == aud]
    if cls:
        n = len(cls)
        mult = (n * statistics.median(cls) + COMP_MULTIPLIER_SHRINK * global_median) / (
            n + COMP_MULTIPLIER_SHRINK)
        label = f"{aud} n={n} shrunk to {len(rows)}-film median {global_median:.2f}"
    else:
        mult = global_median
        label = f"median of {len(rows)} openings"
    # FAMILY x SCHOOL SEASON (2026-11-11). With school in session a family
    # film's Friday is weak and its Saturday strong: Saturday/Friday ran 1.29-
    # 1.74 on the seven school-season family openings (Cat in the Hat 1.69)
    # against 0.58-0.96 in the summer break and 1.12 for every other class, so
    # weekend/(Thu+Fri) is 2.6-3.8 vs 1.8-2.3. One family multiplier mixes the
    # two. Family films only, same-season comps when at least
    # FAMILY_SEASON_MIN_N exist, shrunk toward the class value. Earlier
    # weekends only, 8 family films: (Thu+Fri) x multiplier 17.5% -> 14.6% MAE,
    # all four school-season films closer; previews basis 24.9 -> 23.8%.
    # Served headline, replay as of Saturday night on the 19 census-era films
    # (friday_stage_day_backtest, THROUGH_OFFSET=1): Forgotten Island -2 -> +1%,
    # Wildwood -6 -> -2%, The Cat in the Hat -24 -> -21%, weekend MAE 5.6 ->
    # 5.2%, every non-family film unchanged. FAMILY_SEASON_MODE=off disables.
    if (FAMILY_SEASON_MODE == "on" and aud == FAMILY_WALKUP_AUDIENCE and weekend_of
            and re.match(r"\d{4}-\d{2}-\d{2}$", str(weekend_of))):
        season = school_break(weekend_of)
        same = [m for m, a, w in rows if a == aud and w and school_break(w) == season]
        if len(same) >= FAMILY_SEASON_MIN_N:
            k = len(same)
            mult = (k * statistics.median(same) + COMP_MULTIPLIER_SHRINK * mult) / (k + COMP_MULTIPLIER_SHRINK)
            label += f"; {'summer-break' if season else 'school-season'} n={k}"
    return {"multiplier": mult, "n": len(rows), "basis": label}


def comp_multiplier_estimate(cal, pred):
    """Weekend estimate from the reported days x class multiplier, or None."""
    if pred.get("midweek_opening"):
        # The film opened before Friday: its Thursday is a full day, not
        # previews, and the class multipliers are weekend / previews.
        return None
    details = pred.get("daily_details") or {}
    reported = {d: _detail_mid_m(v) for d, v in details.items()
                if d in OPENING_WEEKEND_DAYS and v.get("actual_override")}
    thu = reported.get("Thursday")
    weight = COMP_MULTIPLIER_WEIGHT
    if (not thu or thu <= 0) and not reported and COMP_MULTIPLIER_PREVIEWS_WEIGHT > 0:
        # Reported previews withheld from the seat scale by stage_gated_overrides:
        # still a second opinion once Thursday's seats are in (after-previews).
        withheld = _positive_float(pred.get("reported_previews_withheld_m"))
        if withheld and forecast_stage(pred) == "after-previews":
            thu, weight = withheld, COMP_MULTIPLIER_PREVIEWS_WEIGHT
    if not thu or thu <= 0 or "Saturday" in reported:
        return None
    fri = reported.get("Friday")
    basis = "thu_fri" if fri else "previews"
    exclude = (pred.get("weekend_of"), pred.get("movie"))
    mult = class_opening_multiplier(
        cal, pred.get("audience_type"), basis, exclude=exclude, weekend_of=pred.get("weekend_of"))
    if not mult:
        return None
    base = thu + (fri or 0.0)
    out = {"estimate_m": base * mult["multiplier"], "multiplier": mult["multiplier"], "weight": weight,
           "basis": f"{'Thu+Fri' if fri else 'previews'} ${base:.1f}M x {mult['multiplier']:.2f} ({mult['basis']})"}
    return out


# STAGE BANDS (2026-10-18 audit). The conformal floor was fitted on the
# calibrate replay's single "predicted_mid" per film, so every stage got the
# same 4-5x (hi/lo) band — after-Friday calls that land within 11% carried a
# 0.55x-2.26x band. The graded LIVE headlines in prediction-log.csv give an
# error distribution PER STAGE: after-Friday actual/headline 0.85-1.20 (n=7),
# after-Saturday 0.86-1.05. Once a stage has STAGE_BAND_MIN_N graded calls
# its [min, max] widened by CONFORMAL_BUCKET_MARGIN replaces the conformal
# floor (never narrower than CONFORMAL_MIN_HALF_WIDTH, LOO by movie). Early
# stages keep the wide conformal band until they earn a narrower one.
STAGE_BAND_MIN_N = 6
STAGE_BAND_MODE = (os.environ.get("STAGE_BAND_MODE") or "on").strip().lower()
_STAGE_BAND_CACHE = {}


def _graded_live_ratios(cal):
    """{stage: [(movie, weekend_of, actual/headline)]} from the live log."""
    key = id(cal)
    if key in _STAGE_BAND_CACHE:
        return _STAGE_BAND_CACHE[key]
    actual = {}
    for e in (cal or {}).get("history", []) or []:
        # The logged headline covers Thursday-Sunday; grade it on that window.
        if model_window_actual(e) and e.get("weekend_of") and e.get("movie") and not e.get("data_outage"):
            actual[(e["weekend_of"], _movie_lookup_key(e["movie"]))] = model_window_actual(e)
    latest = {}
    try:
        with open(PREDICTION_LOG_CSV, newline="") as f:
            for r in csv.DictReader(f):
                k = (r.get("weekend_of"), _movie_lookup_key(r.get("movie", "")), r.get("forecast_stage"))
                mid = _positive_float(r.get("headline_mid_m"))
                if mid:
                    latest[k] = mid
    except OSError:
        pass
    # Films that opened before Friday were logged "after-previews" until
    # 2026-11-28 (their Thursday is a full day): never grade those rows as
    # previews calls.
    midweek = {(e.get("weekend_of"), _movie_lookup_key(e.get("movie", "")))
               for e in (cal or {}).get("history", []) or [] if e.get("non_preview_thursday")}
    out = {}
    for (w, mk, stage), mid in latest.items():
        a = actual.get((w, mk))
        if a and not (stage == "after-previews" and (w, mk) in midweek):
            out.setdefault(stage, []).append((mk, w, a / mid))
    _STAGE_BAND_CACHE[key] = out
    return out


def stage_ratio_band(cal, stage, movie=None, weekend_of=None):
    """(r_lo, r_hi) from graded live calls at this stage, or None."""
    if STAGE_BAND_MODE != "on" or not stage:
        return None
    key = _movie_lookup_key(movie or "")
    ratios = sorted(r for mk, w, r in _graded_live_ratios(cal).get(stage, [])
                    if mk != key and (not weekend_of or not w or w < weekend_of))
    if len(ratios) < STAGE_BAND_MIN_N:
        return None
    r_lo = 1.0 - (1.0 - ratios[0]) * CONFORMAL_BUCKET_MARGIN
    r_hi = 1.0 + (ratios[-1] - 1.0) * CONFORMAL_BUCKET_MARGIN
    return (max(0.0, min(r_lo, 1.0 - CONFORMAL_MIN_HALF_WIDTH)),
            max(r_hi, 1.0 + CONFORMAL_MIN_HALF_WIDTH))


def headline_ratio_band(cal, movie, predicted_mid=None, weekend_of=None, stage=None):
    """Stage band when the stage has earned one, else the conformal band."""
    return (stage_ratio_band(cal, stage, movie, weekend_of)
            or conformal_ratio_band(cal, movie, predicted_mid=predicted_mid, weekend_of=weekend_of))


def conformal_ratio_band(cal, movie, predicted_mid=None, weekend_of=None):
    """(r_lo, r_hi) empirical band of actual/predicted from history (LOO by movie).

    predicted_mid selects the reference class: >= $40M films are judged against
    the model's tentpole track record only (a very different error regime)."""
    key = _movie_lookup_key(movie or "")
    entries = [
        (e["predicted_mid"], e["actual_total"] / e["predicted_mid"])
        for e in seat_regression.fitting_history((cal or {}).get("history", []))
        if e.get("actual_total") and e.get("predicted_mid")
        and e["predicted_mid"] > 0
        and _movie_lookup_key(e.get("movie", "")) != key
        and (not weekend_of or (e.get("weekend_of") and e["weekend_of"] < weekend_of
                                and e.get("date") and e["date"] < weekend_of))
    ]
    ratios = sorted(r for _, r in entries)
    if len(ratios) < CONFORMAL_MIN_HISTORY:
        return None
    if predicted_mid and predicted_mid >= CONFORMAL_TENTPOLE_MIN_M:
        big = sorted(r for p, r in entries if p >= CONFORMAL_TENTPOLE_MIN_M)
        if len(big) >= CONFORMAL_BUCKET_MIN_N:
            r_lo = 1.0 - (1.0 - big[0]) * CONFORMAL_BUCKET_MARGIN
            r_hi = 1.0 + (big[-1] - 1.0) * CONFORMAL_BUCKET_MARGIN
            return (max(0.0, min(r_lo, 1.0 - CONFORMAL_MIN_HALF_WIDTH)),
                    max(r_hi, 1.0 + CONFORMAL_MIN_HALF_WIDTH))
    k = min(CONFORMAL_TRIM, max(1, len(ratios) // 8))
    return (max(0.0, min(ratios[k - 1], 1.0 - CONFORMAL_MIN_HALF_WIDTH)),
            max(ratios[-k], 1.0 + CONFORMAL_MIN_HALF_WIDTH))


# HORROR PRE-SALES LIFT (2026-09-19). Horror sells late: every tagged horror
# film's Thursday-stage pre-sales call landed under the actual (Obsession
# -27%, Backrooms -23%, Scary Movie -16%, Evil Dead Burn -9% at the old share
# weight; Resident Evil's $46M call for a ~$65M weekend is the fifth). Ratio
# actual/pre-sales under the shipped share weight (0.5): 1.38, 1.30, 1.19,
# 0.91 -> mean 1.195, shrunk n/(n+2) toward 1 -> 1.13. Leave-one-out on the
# four: MAE 18.8% -> 17.6% (thin; the shrink is what keeps it from hurting
# Evil Dead Burn). Re-fit when Resident Evil's actual lands. Applies to the
# pre-sales layer only, so the Thursday-stage headline; regression-stage
# headlines already carry Friday seats.
HORROR_GENRES = frozenset({"horror", "horror_comedy"})
HORROR_SNAPSHOT_LIFT = 1.13
# "thursday": lift only while Thursday is the sole seat day (default); "all":
# also once Friday seats and the same-week calibration exist (experiment knob).
HORROR_LIFT_STAGES = (os.environ.get("HORROR_LIFT_STAGES") or "thursday").strip().lower()


def genre_snapshot_lift(movie_metadata):
    """Pure: multiplier for the pre-sales layer given a film's metadata."""
    genre = (getattr(movie_metadata, "genre", "") or "").strip().lower()
    return HORROR_SNAPSHOT_LIFT if genre in HORROR_GENRES else 1.0


def apply_snapshot_lift(snapshot_layer, lift):
    """Scale a snapshot layer's totals and per-day mids in place; returns it.
    A lift of 1.0 (or an empty layer) is a no-op. Works on the layer dict or
    on the pred dict, which carry the same keys."""
    if not snapshot_layer or not lift or abs(lift - 1.0) < 1e-9:
        if isinstance(snapshot_layer, dict) and snapshot_layer.get("snapshot_mid_m") is not None:
            snapshot_layer.setdefault("snapshot_genre_lift", 1.0)
        return snapshot_layer
    if snapshot_layer.get("snapshot_mid_m") is None:
        snapshot_layer["snapshot_genre_lift"] = 1.0
        return snapshot_layer
    for k in ("snapshot_mid_m", "snapshot_low_m", "snapshot_high_m"):
        if snapshot_layer.get(k) is not None:
            snapshot_layer[k] = snapshot_layer[k] * lift
    for details in (snapshot_layer.get("snapshot_daily_details") or {}).values():
        for k in ("domestic_mid", "domestic_low", "domestic_high"):
            if isinstance(details, dict) and details.get(k) is not None:
                details[k] = details[k] * lift
    snapshot_layer["snapshot_genre_lift"] = lift
    return snapshot_layer


# broad_family audiences buy at the door (walk-ups), which confounds Fandango's
# advance-only reads — so this tag gates the cross-chain share off for family
# films (see predict_movie). A family snapshot walk-up BOOST (1.25) was shipped
# 2026-07-04 (commit 3445c28) then REVERTED 2026-07-06: its only test (Minions &
# Monsters) was holiday-confounded and the boost had no clean family data behind
# it. The lift below (2026-09-24) is fit on three unconfounded family films.
FAMILY_WALKUP_AUDIENCE = "broad_family"

# Family walk-up lift, Thursday stage only (like the horror lift). The three
# broad_family films with a clean Thursday-stage replay were all under-read:
# actual/call PAW Patrol 1.17, The Breadwinner 2.16, Moana 1.26 — geometric
# mean 1.47, shrunk n/(n+2) in log space -> 1.26. The one family film that was
# OVER-read (The Amazing Digital Circus, +17%) pre-sold like a fan film: 46% of
# its reservations were for preview night, against 5-21% for the three
# under-read titles, so the lift is gated on Thursday's share of pre-sales
# (< 30%). Leave-one-out on the 18-film Thursday backtest: 17.5% -> 15.7% MAE;
# only the gated films move (PAW -15% -> +9%, Moana -21% -> 0%, Breadwinner
# -54% -> -49%). Re-fit as family films accrue; n=3 is thin.
FAMILY_SNAPSHOT_LIFT = 1.26
FAMILY_LIFT_MAX_THURSDAY_SHARE = 0.30


def snapshot_thursday_share(layer):
    """Pure: Thursday's share of the raw pre-sales dollars in a snapshot layer
    (or pred dict); None when there is no Thursday day or no total."""
    details = (layer or {}).get("snapshot_daily_details") or {}
    vals = {}
    for day, d in details.items():
        if isinstance(d, dict):
            v = d.get("raw_domestic_mid", d.get("domestic_mid"))
            if v:
                vals[day] = float(v)
    total = sum(vals.values())
    if not total or "Thursday" not in vals:
        return None
    return vals["Thursday"] / total


def family_snapshot_lift(movie_metadata, thursday_share):
    """Pure: FAMILY_SNAPSHOT_LIFT for a broad_family film whose pre-sales are
    NOT preview-heavy (Thursday share below the gate), else 1.0. An unknown
    share (no Thursday row yet) gets no lift."""
    aud = (getattr(movie_metadata, "audience_type", "") or "").strip().lower()
    if aud != FAMILY_WALKUP_AUDIENCE:
        return 1.0
    if thursday_share is None or thursday_share >= FAMILY_LIFT_MAX_THURSDAY_SHARE:
        return 1.0
    return FAMILY_SNAPSHOT_LIFT


def snapshot_data_thursday_share(snapshot_data, weekend_of):
    """Pure: Thursday's share of RESERVED SEATS across the weekend's show dates
    in the raw snapshot rows (latest snapshot per theatre+showtime). Read from
    the data, not the pre-sales layer: once Thursday's seats are observed the
    layer drops Thursday, and the gate must not flip with the stage."""
    if not snapshot_data or not weekend_of:
        return None
    try:
        thu = (datetime.strptime(str(weekend_of), "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        return None
    by = {}
    for day, rows in snapshot_data.items():
        latest = {}
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            key = (r.get("theatre_name"), r.get("showtime_id") or r.get("showtime"))
            st = r.get("snapshot_time", "") or ""
            if key not in latest or st > latest[key][0]:
                latest[key] = (st, r)
        total_day = 0
        for _, r in latest.values():
            try:
                total_day += int(float(r.get("reserved_seats") or 0))
            except (TypeError, ValueError):
                pass
        by[day] = total_day
    total = sum(by.values())
    if not total or thu not in by:
        return None
    return by[thu] / total


def _family_gate_share(layer, snapshot_data=None, weekend_of=None):
    share = snapshot_data_thursday_share(snapshot_data, weekend_of)
    return snapshot_thursday_share(layer) if share is None else share


# "thursday" (default): family lift only at the Thursday stage, like horror;
# "all": also once Friday seats exist (experiment knob for the Friday gate).
FAMILY_LIFT_STAGES = (os.environ.get("FAMILY_LIFT_STAGES") or "thursday").strip().lower()


def snapshot_lift(movie_metadata, layer, snapshot_data=None, weekend_of=None):
    """Combined pre-sales lift: genre (horror) x family walk-up. The family
    gate reads Thursday's share of reserved seats from the raw snapshot rows,
    falling back to the layer's day values when no rows are given."""
    share = snapshot_data_thursday_share(snapshot_data, weekend_of)
    if share is None:
        share = snapshot_thursday_share(layer)
    return genre_snapshot_lift(movie_metadata) * family_snapshot_lift(movie_metadata, share)


def _friday_weekend_multipliers():
    global _FRIDAY_WEEKEND_MULTIPLIERS
    if _FRIDAY_WEEKEND_MULTIPLIERS is not None:
        return _FRIDAY_WEEKEND_MULTIPLIERS
    by, allv = {}, []
    try:
        with open(os.path.join(DATA_DIR, "historical-comps.csv"), "r") as f:
            for r in csv.DictReader(f):
                try:
                    fr = float(r.get("friday_m") or 0)   # incl previews (public convention)
                    sa = float(r.get("saturday_m") or 0)
                    su = float(r.get("sunday_m") or 0)
                except (TypeError, ValueError):
                    continue
                if fr > 0 and sa > 0 and su > 0:
                    mult = (fr + sa + su) / fr
                    allv.append(mult)
                    atype = (r.get("audience_type") or "").strip()
                    if atype:
                        by.setdefault(atype, []).append(mult)
    except OSError:
        pass
    if not allv:
        _FRIDAY_WEEKEND_MULTIPLIERS = (0.0, {})
        return _FRIDAY_WEEKEND_MULTIPLIERS
    glob = sum(allv) / len(allv)
    per = {a: (sum(v) / len(v), len(v)) for a, v in by.items()}
    _FRIDAY_WEEKEND_MULTIPLIERS = (glob, per)
    return _FRIDAY_WEEKEND_MULTIPLIERS


def audience_friday_weekend_multiplier(audience_type, min_n=6, shrink=8.0):
    """Friday(incl previews)→weekend multiplier, audience-aware, shrunk toward
    the global multiplier for thin/unknown audience cells (None if no comps)."""
    glob, per = _friday_weekend_multipliers()
    if not glob:
        return None
    info = per.get((audience_type or "").strip())
    if not info:
        return glob
    mult, n = info
    if n < min_n:
        return glob
    return glob + (n / (n + shrink)) * (mult - glob)


def friday_anchored_weekend_m(pred):
    """(weekend_m, front_half_m, multiplier) once Thursday AND Friday are observed
    seat days, else None. weekend = (observed Thu+Fri gross) × multiplier."""
    dd = pred.get("daily_details") or {}
    thu = _positive_float((dd.get("Thursday") or {}).get("domestic_mid"))
    fri = _positive_float((dd.get("Friday") or {}).get("domestic_mid"))
    if not (thu and fri):
        return None
    mult = audience_friday_weekend_multiplier(pred.get("audience_type"))
    if not mult:
        return None
    front_m = (thu + fri) / 1_000_000.0   # domestic_mid is in dollars
    return front_m * mult, front_m, mult


def complete_snapshot_covers_missing_days(pred):
    """Whether snapshot rows directly fill every missing weekend day.

    If Thursday is the only regular/actual seat day, the seat-only total is a
    day-shape extrapolation. When calibrated snapshots exist for every missing
    Fri/Sat/Sun day, use that daily evidence directly instead of blending it
    down against the extrapolated Thursday total.
    """
    snapshot_mid = _positive_float(pred.get("snapshot_mid_m"))
    if snapshot_mid is None:
        return False
    profile = pred.get("missing_data_profile") or {}
    missing_days = set(profile.get("missing_days") or [])
    if not missing_days:
        return False
    missing_weekend_days = {
        day for day in missing_days
        if day in OPENING_WEEKEND_DAYS
    }
    if not missing_weekend_days:
        return False
    snapshot_days = set(pred.get("snapshot_days") or [])
    if not missing_weekend_days.issubset(snapshot_days):
        return False

    coverage = _coverage_value(
        pred.get("snapshot_model_coverage_ratio", pred.get("snapshot_coverage_ratio")),
        default=0.0,
    )
    support = _coverage_value(
        pred.get("snapshot_calibration_support_factor"),
        default=0.0,
    )
    weight = _coverage_value(pred.get("snapshot_model_weight"), default=0.0)
    if coverage < 0.50:
        return False
    return weight > 0 or support >= 0.20


# AMC-free headline (2026-11-28, chain_forecast.py): AMC's seat maps have been
# unreadable since 2026-11-19 and every layer above starts from AMC rows, so an
# outage headline was a seat regression on a dozen theatres (I Play Rocky,
# 2026-11-21: $16.6M on a reported $3.8M Friday; actual $9.35M). In an outage
# the headline is rebuilt from reported days, the other chains' counted seats
# and the day shape of earlier openings. Backtest without AMC, 26 openings
# 2026-09-25..11-20: Friday reported 8.8% (live AMC model 9.9%), Saturday seats
# 7.9%, Saturday reported 3.1% (4.2%), Sunday seats 2.2%.
# off | outage (default: AMC read under CHAIN_FORECAST_MAX_AMC_COVERAGE of its
# theatres on the played days) | always
CHAIN_FORECAST_MODE = (os.environ.get("CHAIN_FORECAST_MODE") or "outage").strip().lower()
# The usual outage flag (detect_data_outage) stayed off on 2026-11-21 with AMC
# at 0 of 425 theatres: a few bridge reads kept quality and snapshot weight
# over its floors. Healthy weeks read 30-100% of a film's theatres.
CHAIN_FORECAST_MAX_AMC_COVERAGE = float(os.environ.get("CHAIN_FORECAST_MAX_AMC_COVERAGE") or 0.10)


def reported_opening_days(movie, overrides):
    """{day: $M} of the film's reported opening days (ungated)."""
    days = movie_mapping_get(overrides or {}, movie, {}) or {}
    return {d: v.get("gross_m") for d, v in days.items()
            if d in OPENING_WEEKEND_DAYS and isinstance(v, dict) and v.get("gross_m") is not None}


def pre_friday_opener(movie, weekend_of, overrides=None, markets=()):
    """True when the film's first full day is before Friday: by a reported
    regular Thursday or the release calendar (opened_before_friday), or by a
    market that states dates starting before Thursday. The calendar alone had
    Focker In-Law on Friday 2026-11-27; it opened on Wednesday and its market
    said "Wednesday, November 25 - Sunday, November 29"."""
    if opened_before_friday(movie, weekend_of, overrides):
        return True
    try:
        frame = market_frame(movie, weekend_of, markets or ())
        friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    except Exception:
        return False
    return bool(frame) and frame[0] < (friday - timedelta(days=1)).isoformat()


# Whether AMC's own lane is being read at all right now. Set by main() on a
# live run (None in replays and tests): the only way to tell "AMC is dark" from
# "nothing has played yet" for a film with no played-day rows.
_AMC_LANE_DARK = None
AMC_LANE_DARK_HOURS = 36
AMC_LANE_DARK_MIN_THEATRES = 40


def amc_lane_dark(snapshot_data, now_utc=None):
    """True when fewer than AMC_LANE_DARK_MIN_THEATRES AMC theatres have a
    native (non-bridge) reservation read in the last AMC_LANE_DARK_HOURS."""
    now_utc = now_utc or datetime.now(timezone.utc)
    since = (now_utc - timedelta(hours=AMC_LANE_DARK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    theatres = set()
    for by_date in (snapshot_data or {}).values():
        for rows in (by_date or {}).values():
            for row in rows:
                note = row.get("notes") or ""
                if (row.get("row_kind") or "").strip() == "amc-bridge" or "amc-bridge" in note:
                    continue
                if (row.get("snapshot_time") or "")[:19] >= since:
                    theatres.add(row.get("theatre_name"))
    return len(theatres) < AMC_LANE_DARK_MIN_THEATRES


def amc_not_read(daily_details):
    """True when AMC read under CHAIN_FORECAST_MAX_AMC_COVERAGE of its theatres
    on the days that have a row. Such a forecast is an outage forecast whatever
    the weighted-coverage test says: on 2026-11-21 that test stayed off with
    AMC at 0 of 425 theatres (a few bridge reads kept quality and snapshot
    weight over its floors), so Tuesday's calibration replay would have fitted
    its factors on a seat regression of a dozen theatres."""
    played = amc_played_day_coverage(daily_details)
    return played is not None and played < CHAIN_FORECAST_MAX_AMC_COVERAGE


def chain_evidence_forecast(pred, cal, reported):
    """chain_forecast.for_movie() result when it should replace the headline,
    else None. Needs the caller's chain data (main / the stage harnesses), like
    the census overlay, so calibration replays stay raw."""
    if CHAIN_FORECAST_MODE not in ("outage", "always") or _CHAIN_CENSUS_DATA is None:
        return None
    if (pred.get("midweek_opening") or {}).get("run") or pred.get("opened_before_friday"):
        # A film that opened before Friday has its own lane; without a
        # projection there, its full Thursday must not be read as previews here.
        return None
    if CHAIN_FORECAST_MODE == "outage":
        if pred.get("daily_details"):
            if not amc_not_read(pred["daily_details"]):
                return None
        elif not _AMC_LANE_DARK:
            # No played-day row yet. On a healthy week that is simply "AMC's
            # post-show scrape has not run": the chains' Thursday counts must
            # not take the headline (Wild Horse Nine 2026-11-06, a healthy
            # week: $6.9M pre-sale call replaced by $5.0M, actual $6.0M).
            return None
    # Reported days the stage gate withheld from the AMC layers are still reported.
    reported = dict(reported or {}, **(pred.get("reported_days_ungated") or {}))
    try:
        import chain_census as _cc
        import chain_forecast as _cf
        weekend = pred.get("weekend_of") or _cc.weekend_from_dates(
            v.get("date") for v in (pred.get("daily_details") or {}).values())
        forecast = _cf.for_movie(pred.get("movie", ""), weekend, reported, chain_data=_CHAIN_CENSUS_DATA,
                                 audience_type=pred.get("audience_type")) if weekend else None
    except Exception as exc:      # never break a forecast over the fallback
        pred["chain_forecast_error"] = f"{type(exc).__name__}: {exc}"
        return None
    if not forecast or forecast.get("stage") == "complete":
        return None
    pred["chain_forecast"] = forecast
    return forecast


def chain_only_prediction(movie, weekend_of, daily_actual_overrides, chain_census_data,
                          poly_data=None, metadata=None):
    """Forecast for a film the AMC-based path could not forecast at all (no
    usable AMC rows: I Play Rocky on 2026-11-20 printed "no forecast" while
    Cinemark, Alamo and Harkins had counted its Thursday and Friday). Same
    chain_forecast as the outage headline; None before anything has played or
    been reported, and for a film that opened before Friday (its own lane)."""
    if CHAIN_FORECAST_MODE not in ("outage", "always") or chain_census_data is None or not weekend_of:
        return None
    if pre_friday_opener(movie, weekend_of, daily_actual_overrides, poly_data):
        return None
    try:
        import chain_forecast as _cf
        reported = reported_opening_days(movie, daily_actual_overrides)
        meta = movie_mapping_get(metadata or {}, movie, None)
        audience = getattr(meta, "audience_type", None)
        forecast = _cf.for_movie(movie, weekend_of, reported, chain_data=chain_census_data,
                                 audience_type=audience)
    except Exception as exc:      # the fallback must never break the run
        print(f"  ({movie}: chain forecast unavailable: {type(exc).__name__}: {exc})")
        return None
    if not forecast:
        return None
    complete = forecast.get("stage") == "complete"
    # after-saturday only when Friday is reported too: a reported Saturday
    # does not firm up an estimated Friday.
    stage = ("complete" if complete else
             "after-saturday" if {"Friday", "Saturday"} <= set(reported) else
             "after-friday" if "Friday" in reported else "after-previews")
    if complete:
        # The weekend is over and reported. Without this the run fell through
        # to the pre-sales fallback and logged a pre-release number for a
        # finished weekend (The Hunger Games: $87.1M at "presales" against
        # $120.0M reported).
        basis = ("no usable AMC rows; Friday-Sunday reported"
                 + (", previews inside Friday" if "Thursday" not in reported else ""))
    else:
        basis = (f"no usable AMC rows; {forecast['basis']} (evidence stage {forecast['stage']}, "
                 f"day shape from {forecast['library_n']} openings"
                 + (f", {forecast['shape_group_n']} {forecast['shape_group']}" if forecast.get("shape_group") else "") + ")")
    pred = {
        "movie": movie, "weekend_of": weekend_of, "audience_type": audience, "chain_forecast": forecast,
        "daily_details": {}, "poly_result": polymarket_expected_value(poly_data) if poly_data else None,
        "forecast_stage": stage, "model_version": MODEL_VERSION, "data_outage": True, "chain_only": True,
        "regression_uses_comps": False, "regression_uses_polymarket": False,
    }
    for prefix in ("regression", "model_forecast"):
        pred[f"{prefix}_mid_m"], pred[f"{prefix}_low_m"], pred[f"{prefix}_high_m"] = (
            forecast["mid_m"], forecast["low_m"], forecast["high_m"])
        pred[f"{prefix}_source"] = "reported-actuals" if complete else "chain-evidence"
        pred[f"{prefix}_basis"] = basis
    pred.update(window_profile(movie, weekend_of, poly_data))
    return pred


def live_weekend_titles(amc_weekend, now_utc=None):
    """(weekend, tracked titles) a live run should forecast.

    The weekend used to be the newest one present in AMC's seat or snapshot
    rows, and the film list the titles in those rows. With AMC unreadable that
    left the run on last weekend, or with no film at all, until a bridge read
    happened to land (2026-11-23..26: every film "no forecast", no row logged
    for four days). The other lanes anchor on the calendar and on the tracked
    titles (links, release calendar); this does the same and never goes back
    behind the weekend AMC's rows already show."""
    try:
        from scraper import opening_weekend_friday, phase1_weekend_anchor, tracked_movie_titles_from_state
    except Exception as exc:      # scraper needs playwright's package; without it keep AMC's view
        print(f"  (tracked titles unavailable: {type(exc).__name__})")
        return amc_weekend, []
    now_utc = now_utc or datetime.now(timezone.utc)
    local = now_utc.replace(tzinfo=None)
    if now_utc.weekday() == 0:
        # All of Monday (UTC) belongs to the weekend that just ended: Sunday's
        # gross is published on Monday afternoon and the run that logs it is
        # the one that closes the weekend (2026-11-23: 15:17Z). The upcoming
        # weekend's first rows have always been Tuesday's. This holds even
        # when a Monday bridge read has already put next weekend's rows on file.
        try:
            ended = opening_weekend_friday(local)
            return ended, list(tracked_movie_titles_from_state(ended))
        except Exception as exc:
            print(f"  (tracked titles unavailable: {type(exc).__name__}: {exc})")
            return amc_weekend, []
    anchor = phase1_weekend_anchor(local, full_weekend=True)
    weekend = max((w for w in (amc_weekend, anchor) if w), default=None)
    try:
        titles = list(tracked_movie_titles_from_state(weekend)) if weekend else []
        if weekend != amc_weekend and not titles and amc_weekend:
            weekend, titles = amc_weekend, list(tracked_movie_titles_from_state(amc_weekend))
    except Exception as exc:
        print(f"  (tracked titles unavailable: {type(exc).__name__}: {exc})")
        return amc_weekend, []
    return weekend, titles


def chain_presale_prediction(movie, weekend_of, daily_actual_overrides, poly_data=None, metadata=None,
                             as_of=None):
    """Pre-release forecast for a film the AMC-based path cannot forecast: the
    other chains' pre-sales at the latest Monday-Thursday 16:00 ET cutoff
    (chain_presales.py; alone it misses by about 34%, the same as the AMC-era
    pre-release headline). It exists so a film is never without a logged
    forecast -- the combined forecast, the odds log and the paper trades all
    hang off that row -- and scripts/ensemble_forecast.py gives it no weight
    against a market or a trade forecast. None before Monday's cutoff, for a
    film that opened before Friday, or when the lanes read too little."""
    if CHAIN_FORECAST_MODE not in ("outage", "always") or not weekend_of:
        return None
    if reported_opening_days(movie, daily_actual_overrides):
        return None           # a day is reported: this is no longer a pre-release question
    when = as_of or datetime.now(timezone.utc)
    try:
        friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if when >= friday + timedelta(days=3):
        return None           # the weekend is over
    early = pre_friday_opener(movie, weekend_of, daily_actual_overrides, poly_data)
    try:
        import chain_presales as _cp
        if "inputs" not in _CHAIN_PRESALE_CACHE:
            _CHAIN_PRESALE_CACHE["inputs"] = (_cp.load_table(), _cp.load_actuals())
        table, actuals = _CHAIN_PRESALE_CACHE["inputs"]
        estimate = _cp.latest_estimate(movie, weekend_of, as_of or datetime.now(timezone.utc), table, actuals)
        cutoff = (estimate or {}).get("cutoff")
    except Exception as exc:      # the fallback must never break the run
        print(f"  ({movie}: chain pre-sales forecast unavailable: {type(exc).__name__}: {exc})")
        return None
    if not estimate:
        return None
    mid, sigma = estimate["mid_m"], max(0.30, estimate["sigma"])
    meta = movie_mapping_get(metadata or {}, movie, None)
    basis = (f"no usable AMC rows; other chains' pre-sales at the {cutoff} 16:00 ET cutoff "
             f"({estimate['chains']}, {estimate['n_train']} earlier openings); not weighed against "
             f"a market or trade forecast")
    # The film's national theatre count is not published yet: it is imputed
    # from the footprint at the chains, the miss is about half again as large
    # (chain_presales.py), and the row says so in its source.
    imputed = estimate.get("theatre_count") in ("imputed", "listing")
    if estimate.get("theatre_count") == "listing":
        basis += ("; national theatre count not published yet, read off Cinemark's showtime listing "
                  f"(about {estimate.get('national_theatres'):,} theatres)")
    elif imputed:
        sigma = max(0.45, sigma)
        basis += "; national theatre count not published yet, imputed from the chains' footprint"
    if early:
        # A film that opens before Friday: the estimate is fitted on Friday
        # openers, so it is a Friday-Sunday figure and not this film's opening.
        # The row exists so the market's own number is logged beside it
        # (2026-11-23..26: four days with no row for three holiday openers).
        basis += "; the film opens before Friday, so this Friday-Sunday figure leaves its opening days out"
    pred = {
        "movie": movie, "weekend_of": weekend_of, "audience_type": getattr(meta, "audience_type", None),
        "chain_presales": estimate, "daily_details": {},
        "poly_result": polymarket_expected_value(poly_data) if poly_data else None,
        "forecast_stage": "presales", "model_version": MODEL_VERSION, "data_outage": True, "chain_only": True,
        "forecast_provisional": True, "regression_uses_comps": False, "regression_uses_polymarket": False,
    }
    for prefix in ("regression", "model_forecast"):
        pred[f"{prefix}_mid_m"] = mid
        pred[f"{prefix}_low_m"] = mid * exp(-1.2816 * sigma)
        pred[f"{prefix}_high_m"] = mid * exp(1.2816 * sigma)
        pred[f"{prefix}_source"] = "chain-presales-est" if imputed else "chain-presales"
        pred[f"{prefix}_basis"] = basis
    pred.update(window_profile(movie, weekend_of, poly_data, early_opening=early))
    return pred


_CHAIN_PRESALE_CACHE = {}


def complete_weekend_prediction(movie, weekend_of, daily_actual_overrides, chain_census_data,
                                poly_data=None, metadata=None):
    """The reported weekend as the forecast once Friday, Saturday and Sunday
    are all reported, whatever seat data exists; None otherwise.

    2026-12-07 07Z: one AMC run got past Cloudflare for 53 theatres, so
    Violent Night 2 had AMC rows again and went down the AMC path. That path
    knows a reported day only where it also has seat rows (Saturday and
    Sunday here), missed the reported Thursday and Friday and logged $9.82M
    ($5.05M-$22.84M) for a weekend reported at $7.51M."""
    reported = reported_opening_days(movie, daily_actual_overrides)
    if not all(reported.get(d) for d in ("Friday", "Saturday", "Sunday")):
        return None
    pred = chain_only_prediction(movie, weekend_of, daily_actual_overrides, chain_census_data,
                                 poly_data=poly_data, metadata=metadata)
    return pred if pred and pred.get("forecast_stage") == "complete" else None


def print_chain_only_prediction(pred):
    print(f"\n  {pred['movie'].upper()}")
    print(f"  {'─' * len(pred['movie'])}")
    print(f"  PREDICTION:    {fmt_m(pred['regression_mid_m']):>10}  "
          f"({fmt_m(pred['regression_low_m'])} - {fmt_m(pred['regression_high_m'])})")
    label = (pred.get("regression_source") or "chain-evidence").replace("-", " ")
    print(f"    Source: {label}, basis {pred['regression_basis']}; Polymarket excluded from model")
    if (pred.get("regression_source") or "").startswith("chain-presales"):
        off = "no published theatre count yet: 45% off on average early in the week" \
            if pred["regression_source"].endswith("-est") else "about a third off on average"
        print("    ⚠️  AMC NOT READABLE: pre-release number from the other chains' pre-sales alone "
              f"({off}); the combined forecast uses the market or trade number")
    else:
        print("    ⚠️  AMC NOT READABLE: no AMC rows for this film; the headline is built from reported "
              "days, the other chains' counted seats and the day shape of earlier openings")


def select_regression_prediction(pred, cal=None, *, apply_stage_model=True):
    """Attach the forecast for the available opening-weekend evidence.

    Polymarket and published trade estimates remain context only. Calibration,
    strategy, and reporting use the actual-predictive regression line. Historical
    comps are retained as diagnostics, but the production forecast is anchored
    to observed seat demand plus snapshot, theatre-footprint, residual, and
    social layers.
    """
    # First compute the previous headline for fallback and prospective comparison.
    # Below, the stage model can use supported daily reservations directly,
    # including a partial reservation sample whose missing days were already
    # extrapolated by build_snapshot_future_layer. Complete weekends retain
    # their existing calibration. No component-disagreement multiplier is applied.
    active_tier = (cal or {}).get("calibration_factors", {}).get("regression", {}).get("active_tier")
    uses_comps = False
    if complete_snapshot_covers_missing_days(pred):
        mid = pred["snapshot_mid_m"]
        low = pred["snapshot_low_m"]
        high = pred["snapshot_high_m"]
        source = "snapshot-daily-evidence"
        observed = [d for d in ("Thursday", "Friday", "Saturday", "Sunday")
                    if d in (pred.get("daily_details") or {})]
        seat_days = "+".join(observed) if observed else "preview"
        basis = f"snapshot daily evidence — {seat_days} seat day(s) (tier={active_tier})"
    else:
        mid = pred["seat_mid_m"]
        low = pred["seat_low_m"]
        high = pred["seat_high_m"]
        source = "seat-snapshot-regression"
        basis = f"regression calibration (tier={active_tier})"

    # Post-Friday anchor: once Friday is an observed seat day, blend the headline
    # with (observed Thu+Fri) × a front-load-aware Friday→weekend multiplier, so a
    # soft Friday pulls Sat/Sun down even when reservations don't. Inert pre-Friday.
    fa = friday_anchored_weekend_m(pred)
    if fa is not None and mid and mid > 0:
        fa_mid, front_m, mult = fa
        w = FRIDAY_ANCHOR_BLEND_WEIGHT
        blended = (1.0 - w) * mid + w * fa_mid
        scale = blended / mid
        mid, low, high = blended, low * scale, high * scale
        pred["friday_anchored_mid_m"] = round(fa_mid, 2)
        pred["friday_anchor_blend_weight"] = w
        basis += f"; Fri-anchor blend (front ${front_m:.1f}M ×{mult:.2f}→${fa_mid:.1f}M, w={w:g})"

    # Review / word-of-mouth: a small, comp-calibrated, bounded weekend trim/boost
    # (Sunday-hold driven). Neutral (1.0) when the film has no review score.
    review_factor = pred.get("review_weekend_factor", 1.0) or 1.0
    if review_factor != 1.0:
        mid *= review_factor
        low *= review_factor
        high *= review_factor
        src = pred.get("review_score_source") or "reviews"
        score = pred.get("review_score")
        basis += (f"; {src} {score:g} ×{review_factor:.3f}" if score
                  else f"; reviews ×{review_factor:.3f}")

    # Use film-specific future-day evidence once it is sufficiently supported.
    # This includes partial reservation coverage: the snapshot layer already
    # extrapolates missing days. Reapplying a generic Friday multiplier on top
    # discards that film's observed booking pattern. Preserve the old interval
    # as a floor because component disagreement is additional uncertainty.
    pred["forecast_stage"] = forecast_stage(pred)
    pred["stage_baseline_mid_m"] = mid
    evidence = daily_evidence_candidate(pred) if apply_stage_model else None
    pred["stage_daily_evidence_applied"] = bool(evidence)
    if evidence:
        baseline_band = headline_ratio_band(
            cal, pred.get("movie", ""), predicted_mid=mid, weekend_of=pred.get("weekend_of"),
            stage=pred.get("forecast_stage"))
        if baseline_band and mid and mid > 0:
            low = min(low, mid * baseline_band[0])
            high = max(high, mid * baseline_band[1])
        mid = evidence["mid_m"] * review_factor
        low = min(low, evidence["low_m"] * review_factor, mid)
        high = max(high, evidence["high_m"] * review_factor, mid)
        source = "stage-daily-evidence"
        basis = (f"{evidence['stage']}: observed days + supported reservation days"
                 f" (coverage {evidence['coverage']:.0%}, support {evidence['support']:.0%})")
        if review_factor != 1.0:
            basis += f"; reviews ×{review_factor:.3f}"
        if fa is not None:
            pred["friday_anchor_blend_weight"] = 0.0

    # COMP MULTIPLIER BLEND (2026-10-18 audit). Once a day is REPORTED, the
    # trades' method — reported gross x a class-median multiplier — is a strong
    # second opinion: on 39 films (leave-one-out) previews x class multiplier
    # lands 24.8% MAE (median 10.7%) and on the 7 most recent after-previews
    # calls 8.9% vs the model's 24%; (Thu+Fri) x multiplier 10.6% vs 11.0%.
    # The seat model and the multiplier fail on different films (seat share
    # by class vs comp-set drift), so a geometric blend beats either. Applied
    # while Thursday and/or Friday are reported and Saturday is not (the
    # Sunday ratio takes over after Saturday). COMP_MULTIPLIER_MODE=off.
    comp = comp_multiplier_estimate(cal, pred) if COMP_MULTIPLIER_MODE == "on" else None
    if comp and mid and mid > 0:
        comp_weight = comp.get("weight", COMP_MULTIPLIER_WEIGHT)
        blended = exp(comp_weight * log(comp["estimate_m"])
                      + (1.0 - comp_weight) * log(mid))
        scale = blended / mid
        comp["model_mid_m"] = mid
        comp["blended_mid_m"] = blended
        comp["weight"] = comp_weight
        mid, low, high = blended, low * scale, high * scale
        pred["comp_multiplier"] = comp
        basis += (f"; comp multiplier {comp['basis']}: ${comp['estimate_m']:.1f}M "
                  f"blended {comp_weight:.0%}")

    # Conformal floor: the band must be at least as wide as the model's own
    # historical error distribution implies (audit: stated bands covered only
    # 44% of actuals). Widens only — the midpoint is untouched.
    band = headline_ratio_band(cal, pred.get("movie", ""), predicted_mid=mid,
                               weekend_of=pred.get("weekend_of"),
                               stage=pred.get("forecast_stage")) if mid and mid > 0 else None
    if band:
        r_lo, r_hi = band
        c_low, c_high = mid * r_lo, mid * r_hi
        if c_low < low or c_high > high:
            low = min(low, c_low)
            high = max(high, c_high)
            pred["conformal_band"] = (round(r_lo, 3), round(r_hi, 3))
            basis += f"; conformal band ×[{r_lo:.2f},{r_hi:.2f}]"

    if (pred["forecast_stage"] == "presales" and complete_snapshot_covers_missing_days(pred)
            and mid and mid > 0):
        # Four future-day rows are still zero observed days. The completed-day
        # confidence band is not valid here; retain a conservative provisional
        # range until genuinely prospective presale errors support calibration.
        low, high = min(low, mid * 0.5), max(high, mid * 2.5)
        source = "presale-only"
        basis = "Provisional pre-release forecast; limited validation; " + basis
        pred["forecast_provisional"] = True

    # Only when the caller handed in chain data (main / the stage harnesses):
    # calibration's history replays and sanitize refits never see it, so the
    # fitted factors are untouched by the overlay.
    if CHAIN_CENSUS_MODE == "on" and mid and mid > 0 and _CHAIN_CENSUS_DATA is not None:
        try:
            import chain_census as _cc
            weekend = pred.get("weekend_of") or _cc.weekend_from_dates(
                v.get("date") for v in (pred.get("daily_details") or {}).values())
            layer = _cc.layer_for_movie(pred.get("movie", ""), weekend, _CHAIN_CENSUS_DATA) if weekend else {}
            if layer:
                detail_total = sum(_detail_mid_m(v) for d, v in (pred.get("daily_details") or {}).items()
                                   if d in OPENING_WEEKEND_DAYS)
                delta, carry_f, info = _cc.apply_to_prediction(
                    pred, layer, CHAIN_CENSUS_WEIGHT, CHAIN_CENSUS_CARRY)
                if info:
                    remainder = max(0.0, mid - detail_total)
                    new_mid = mid + delta + remainder * (carry_f - 1.0)
                    scale = new_mid / mid if mid else 1.0
                    mid, low, high = new_mid, low * scale, high * scale
                    pred["chain_census"] = {"days": info, "carry_factor": carry_f,
                                            "remainder_m": remainder, "weight": CHAIN_CENSUS_WEIGHT,
                                            "mid_before_m": mid / scale, "mid_after_m": new_mid}
                    pred.pop("chain_census_error", None)
                    basis += ("; chain census " + ", ".join(
                        f"{d[:3]} x{v['factor']:.2f} ({'+'.join(v['pooled_chains'])})" for d, v in info.items())
                        + (f", carried x{carry_f:.2f} to ${remainder:.1f}M projected" if remainder > 0 and CHAIN_CENSUS_CARRY else ""))
        except Exception as exc:  # the census is an overlay; never break a forecast
            pred["chain_census_error"] = f"{type(exc).__name__}: {exc}"

    reported = {d: _detail_mid_m(v) for d, v in (pred.get("daily_details") or {}).items()
                if d in OPENING_WEEKEND_DAYS and v.get("actual_override")}
    reported_total = sum(reported.values())
    midweek_total = midweek_reported_days_forecast(pred)
    chain_total = None if midweek_total else chain_evidence_forecast(pred, cal, reported)
    if midweek_total:
        # The film opened before Friday: the days already reported are
        # actuals and the rest of the run follows the day shape of earlier
        # openings in the same frame (midweek_opening.py). Seat regression,
        # previews multiplier, reviews and census overlay do not apply.
        mid, low, high, basis = midweek_total
        source = "midweek-reported-days"
    elif weekend_reported(pred.get("daily_details")):
        # Once Friday-Sunday are reported there is no remaining weekend to
        # forecast. Regression, reviews and uncertainty floors cannot change
        # that outcome. A missing Thursday row is not a missing day: previews
        # the source never split out are already inside Friday (see
        # stage_forecasting.weekend_reported), and a seat-implied Thursday is
        # not added on top of them (2026-11-06 Drummer Boy: seat Thursday,
        # no reported Thursday, $10.41M shown against $9.42M reported = actual).
        mid = low = high = reported_total
        source = "reported-actuals"
        basis = ("All four opening days reported; total counts previews once"
                 if "Thursday" in reported else
                 "Friday-Sunday reported, no separate preview figure; any previews are inside Friday")
        pred["forecast_stage"] = "complete"
        pred["forecast_provisional"] = any(
            v.get("actual_override_status") == "provisional"
            for v in (pred.get("daily_details") or {}).values())
    elif chain_total:
        # AMC outage: reported days, the other chains' counted seats and the
        # day shape of earlier openings replace the starved seat regression.
        mid, low, high = chain_total["mid_m"], chain_total["low_m"], chain_total["high_m"]
        source = "chain-evidence"
        basis = (f"AMC not readable; {chain_total['basis']} "
                 f"(evidence stage {chain_total['stage']}, day shape from {chain_total['library_n']} openings"
                 + (f", {chain_total['shape_group_n']} {chain_total['shape_group']}" if chain_total.get("shape_group") else "") + ")")
    elif ({"Friday", "Saturday"} <= set(reported) and "Sunday" not in reported
          and SUNDAY_RATIO_MODE == "on"):
        # Only Sunday is left: Sunday/Saturday is the most stable ratio in the
        # whole weekend (see sunday_saturday_ratio). It beats the snapshot
        # layer's Sunday by a wide margin once Saturday is reported.
        ratio = sunday_saturday_ratio(cal, pred.get("audience_type"),
                                      exclude=(pred.get("weekend_of"), pred.get("movie")))
        if ratio:
            sat = reported["Saturday"]
            details = pred.get("daily_details") or {}
            seat = sunday_seat_ratio(details.get("Saturday"), details.get("Sunday"), ratio["ratio"])
            if seat:
                use = seat["ratio"]
                mid = reported_total + sat * use
                low = reported_total + sat * use * (1 - SUNDAY_SEAT_BAND)
                high = reported_total + sat * use * (1 + SUNDAY_SEAT_BAND)
                source = "sunday-seats"
                basis = (f"Thu-Sat reported ${reported_total:.1f}M + Sunday = Saturday ${sat:.1f}M x "
                         f"{use:.2f} from AMC final seats (Sun {seat['sunday_seats']:,.0f} / Sat "
                         f"{seat['saturday_seats']:,.0f} x {SUNDAY_SEAT_PRICE_K:.2f}); norm {ratio['ratio']:.2f}")
                ratio = dict(ratio, seat=seat)
            else:
                mid = reported_total + sat * ratio["ratio"]
                low = reported_total + sat * ratio["low"]
                high = reported_total + sat * ratio["high"]
                source = "sunday-ratio"
                basis = (f"Thu-Sat reported ${reported_total:.1f}M + Sunday = Saturday "
                         f"${sat:.1f}M x {ratio['ratio']:.2f} ({ratio['basis']})")
            pred["sunday_saturday_ratio"] = ratio
    elif reported_total > 0:
        # The unreported remainder cannot have negative revenue.
        mid, low = max(mid, reported_total), max(low, reported_total)
        high = max(high, mid)

    pred["regression_mid_m"] = mid
    pred["regression_low_m"] = low
    pred["regression_high_m"] = high
    pred["regression_source"] = source
    pred["regression_basis"] = basis
    pred["regression_uses_comps"] = uses_comps
    pred["regression_uses_polymarket"] = False
    pred["model_forecast_mid_m"] = mid
    pred["model_forecast_low_m"] = low
    pred["model_forecast_high_m"] = high
    pred["model_forecast_source"] = source
    pred["model_forecast_basis"] = basis
    pred["model_forecast_uses_comps"] = uses_comps
    pred["model_forecast_uses_polymarket"] = False
    pred["forecast_feature_importance"] = forecast_feature_importance(pred)
    return pred


MIDWEEK_OPENING_MODE = (os.environ.get("MIDWEEK_OPENING_MODE") or "on").strip().lower()


def attach_midweek_opening(pred, movie, weekend_of, opening_week_data, markets=()):
    """Record a pre-Friday opening and the projection of its remaining days.

    Sets pred["midweek_opening"] = {run, projection, market_frame[, stage]}
    when The Numbers lists a regular (non-preview) day before Friday for this
    film. "stage" is present only when enough earlier openings exist to
    project the remaining days; the headline then comes from
    midweek_reported_days_forecast."""
    if MIDWEEK_OPENING_MODE != "on" or not opening_week_data or not weekend_of:
        return None
    days = midweek_opening.film_days(opening_week_data, movie, weekend_of)
    if not days:
        return None
    frame = market_frame(movie, weekend_of, markets)
    run = midweek_opening.opening_run(days, weekend_of, known_opening=frame[0] if frame else None)
    if not run:
        return None
    comps = midweek_opening.complete_runs(
        opening_week_data, before_weekend=weekend_of, exclude=(weekend_of, movie))
    projection = midweek_opening.project(run, comps)
    info = {"run": run, "projection": projection, "market_frame": frame}
    dates = opening_weekend_dates_by_day(weekend_of)
    complete = not run["remaining_dates"]
    thu_sun = (midweek_opening.frame_total(run, projection, dates["Thursday"], dates["Sunday"])
               if dates and (projection or complete) else None)
    if thu_sun and complete:
        # Every day through Sunday is on the daily table. Until then the lane
        # gave up here, the Sunday ratio took the headline and the figure on
        # the market's own dates vanished (2026-11-29 16:29Z: Focker In-Law
        # logged $34.7M Thursday-Sunday beside a Wednesday-Sunday market).
        # Sunday is the distributors' estimate until the next morning: give it
        # a band of its own.
        sunday = run["reported_m"].get(dates["Sunday"], 0.0)
        try:
            import chain_forecast as _cf
            estimated = dates["Sunday"] > _cf.last_complete_date()
        except Exception:
            estimated = False
        if estimated and sunday:
            spread = SUNDAY_ESTIMATE_BAND * sunday
            thu_sun = (thu_sun[0], thu_sun[0] - spread, thu_sun[0] + spread)
        info["sunday_estimated"] = bool(estimated and sunday)
    if thu_sun:
        info["thursday_sunday_m"] = thu_sun
        info["stage"] = midweek_opening.stage_name(run)
    pred["midweek_opening"] = info
    return info


# Half-width of the band on a Sunday that is still the distributors' estimate
# (published Sunday, revised Monday).
SUNDAY_ESTIMATE_BAND = 0.08


def midweek_reported_days_forecast(pred):
    """(mid, low, high, basis) for Thursday-Sunday from reported days plus the
    projected remainder, or None when the film is not a projected pre-Friday
    opening."""
    info = pred.get("midweek_opening") or {}
    run, projection = info.get("run"), info.get("projection")
    if not run or not info.get("stage") or not info.get("thursday_sunday_m"):
        return None
    mid, low, high = info["thursday_sunday_m"]
    first, last = run["reported_dates"][0], run["reported_dates"][-1]
    weekday = lambda d: datetime.strptime(d, "%Y-%m-%d").strftime("%a")
    span = weekday(first) if first == last else f"{weekday(first)}-{weekday(last)}"
    if not run["remaining_dates"]:
        basis = (f"opened {weekday(run['opening_date'])} {run['opening_date']}: every day through Sunday "
                 f"is on the daily table ({span} ${run['to_date_m']:.1f}M)")
        if info.get("sunday_estimated"):
            basis += f"; Sunday is the distributors' estimate (band +/-{SUNDAY_ESTIMATE_BAND:.0%} of it)"
        return mid, low, high, basis
    if not projection:
        return None
    ratios = (f"last day x{projection['r_last']:.2f} and to-date x{projection['r_cum']:.2f}"
              if projection.get("r_last") else f"to-date x{projection['r_cum']:.2f}")
    basis = (f"opened {weekday(run['opening_date'])} {run['opening_date']}: {span} reported "
             f"${run['to_date_m']:.1f}M are actuals, not previews; remaining {len(run['remaining_dates'])} "
             f"day(s) ${projection['remaining_m']:.1f}M = {ratios} "
             f"({projection['n_comps']} {projection['pool']} openings")
    if projection.get("loo_mae") is not None:
        basis += f", leave-one-out miss {projection['loo_mae']:.0%}"
    basis += ")"
    if not run["last_is_single_day"]:
        basis += ("; no row for the opening day: the first reported row is read as "
                  "gross to date, not as a single day")
    return mid, low, high, basis


def apply_market_frame(pred):
    """State the model's number over the market's own settlement dates.

    Only for a pre-Friday opening with a projection: the headline stays
    Thursday-Sunday (what calibration grades), market_frame_* carries the
    total for the dates the market names (5-day Wednesday-Sunday, or
    Friday-Sunday when a full Thursday sits outside a 3-day market)."""
    info = pred.get("midweek_opening") or {}
    run, projection, frame = info.get("run"), info.get("projection"), info.get("market_frame")
    dates = opening_weekend_dates_by_day(pred.get("weekend_of") or "")
    if not run or not frame or not dates or pred.get("regression_source") not in (
            "midweek-reported-days", "reported-actuals"):
        return None
    if tuple(frame) == (dates["Thursday"], dates["Sunday"]):
        return None
    total = midweek_opening.frame_total(run, projection, frame[0], frame[1])
    label = midweek_opening.window_label(frame[0], frame[1])
    pred["market_window_compatible"] = False
    pred["market_gross_window"] = label
    if not total:
        return None
    mid, low, high = total
    if info.get("sunday_estimated") and frame[0] <= dates["Sunday"] <= frame[1]:
        spread = SUNDAY_ESTIMATE_BAND * run["reported_m"].get(dates["Sunday"], 0.0)
        low, high = min(low, mid - spread), max(high, mid + spread)
    pred.update(market_frame_window=label, market_frame_mid_m=mid,
                market_frame_low_m=low, market_frame_high_m=high)
    pred["market_window_warning"] = (
        f"Headline covers Thursday-Sunday; the market settles on {label}: "
        f"${mid:.1f}M (${low:.1f}M - ${high:.1f}M) on the market's dates.")
    return total


def regression_prediction_values(pred):
    """Return the point/range used for actual-focused model reporting."""
    if pred.get("regression_mid_m") is None:
        select_regression_prediction(pred)
    return pred["regression_mid_m"], pred["regression_low_m"], pred["regression_high_m"]


# ── Stage C: AMC → Total Domestic ────────────────────────────────────────────

def calibrated_amc_market_share(cal):
    """Current historical AMC/tracked-chain share prior."""
    share = cal["calibration_factors"].get("amc_market_share", DEFAULT_AMC_MARKET_SHARE)
    return max(DYNAMIC_AMC_SHARE_MIN_SHARE, min(DYNAMIC_AMC_SHARE_MAX_SHARE, share))


def amc_market_share_override_for(target_metadata, evidence_time=None):
    """Operator-set per-film AMC revenue share, if any (else None).

    AMC's share of a film is idiosyncratic (an ultra-wide family tentpole like
    Toy Story 5 under-indexes at ~19%, while a Star Wars title over-indexes near
    the ~26% prior) and cannot be inferred from a small, self-contradicting
    sample. So rather than a bogus auto-rule that helps one film and hurts
    another, an operator can pin the share for a specific marquee title via the
    metadata `amc_market_share_override` column. Returns None unless a sane
    in-range value is set, so every un-flagged movie keeps the calibrated prior.
    """
    if target_metadata is None:
        return None
    known_date = getattr(target_metadata, "amc_market_share_override_as_of", "")
    if known_date:
        try:
            # A date-only adjustment becomes usable after that entire UTC day.
            available = datetime.strptime(known_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
        except (TypeError, ValueError):
            return None
        if evidence_time is None or evidence_time < available:
            return None
    try:
        val = float(getattr(target_metadata, "amc_market_share_override", 0) or 0)
    except (TypeError, ValueError):
        return None
    if DYNAMIC_AMC_SHARE_MIN_SHARE <= val <= DYNAMIC_AMC_SHARE_MAX_SHARE:
        return val
    return None


# Cross-chain (Fandango) per-film AMC share. AMC's revenue share of a film is
# idiosyncratic (broad films under-index, young/horror crowds over-index) and
# footprint/audience-type rules were refuted. But relative occupancy ACROSS
# chains is a direct demand measurement: with wA = fleet AMC share,
#   share_f = wA*occA / (wA*occA + (1-wA)*K*occRC)
# where K corrects Fandango's pre-show reservation reads for walk-ups vs AMC's
# post-show reads. On 2026-06-26 the two films with cross-chain data + actuals
# implied consistent K (Supergirl 1.106, Jackass 1.197) and K=1.15 reconstructs
# both true shares within ±3% — one physical parameter, corroborated by two very
# different films. Applied SHRUNK (50% toward the fleet share) and CLAMPED, and
# only when the film actually has cross-chain rows — films without Fandango
# coverage (all history pre-2026-06-26) are byte-identical. An operator
# metadata override always wins. Self-strengthens as covered weekends accrue.
FANDANGO_SNAPSHOTS_CSV = os.path.join(DATA_DIR, "fandango-pre-reservation-snapshots.csv")
# The Cinemark DIRECT lane (2026-08-31) took over CNMK coverage when the
# Fandango lane went Regal-only. Same schema, same chain column. Both feed
# the RC side below: CROSS_CHAIN_WALKUP_K and the share weights were fit on
# the REGL+CNMK blend, and Regal-only rc_occ runs 3-10x lower than the blend
# (CNMK skews high) — dropping CNMK would push every share toward the clamp.
CINEMARK_SNAPSHOTS_CSV = os.path.join(DATA_DIR, "cinemark-pre-reservation-snapshots.csv")

# CENSUS DAYPART RATIO (2026-10-11, Other Mommy). The AMC Friday capture is an
# evening window (5pm-11pm links), so the day is extrapolated with the generic
# 1.7x evening->day multiplier. The Cinemark post-show census reads EVERY
# showing of the same film on the same day, so the film's real full-day /
# evening seat ratio is measurable: Other Mommy Fri 1.21 / Sat 1.36 (AMC's own
# full-day Saturday count: 1.37), The Social Reckoning Fri 1.78 / Sat 2.12.
# With 1.7x, Other Mommy's Friday seat-implied gross printed $9.8M against a
# $9.0M actual, the same-week residual came out x0.92 and was transferred to
# a full-day Saturday — the headline sat at $24.8M while the film tracked
# ~$28M. Mode "census" replaces the generic uplift on partial-window days with
# the measured ratio over the AMC-captured window; "off" restores 1.7x.
CENSUS_DAYPART_MODE = (os.environ.get("CENSUS_DAYPART_MODE") or "census").strip().lower()
CENSUS_DAYPART_MIN_SHOWINGS = 150     # census showings needed on the day
CENSUS_DAYPART_MIN_WINDOW_SHARE = 0.25   # captured window must hold >= 25% of the day
_CENSUS_DAYPART_CACHE = {}


def _census_showtime_hour(value):
    text = str(value or "").strip()
    match = re.match(r"^(\d{1,2}):(\d{2})$", text)
    if match:
        return int(match.group(1)) + int(match.group(2)) / 60.0
    return _parse_showtime_hour(text)


def load_census_daypart_seats(weekend_of=None, through_date=None):
    """{movie: {show_date: {"hours": {hour: seats}, "showings": n}}} from the
    Cinemark post-show census (every showing). Leak-safe by SHOW DATE: a day's
    census is read the following 06:20Z, exactly like the AMC post-show seat
    counts, so a replay through Friday sees Friday's census as it sees
    Friday's AMC finals."""
    if weekend_of is None:
        weekend_of = _current_weekend_friday()
    key = (weekend_of, through_date)
    if key in _CENSUS_DAYPART_CACHE:
        return _CENSUS_DAYPART_CACHE[key]
    stem = os.path.splitext(os.path.basename(CINEMARK_SNAPSHOTS_CSV))[0]
    paths = [
        os.path.join(DATA_DIR, "cinemark-archive", f"{stem}-{weekend_of}.csv.gz"),
        CINEMARK_SNAPSHOTS_CSV,
    ]
    out = {}
    seen = set()
    for path in paths:
        if not os.path.exists(path):
            continue
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("weekend_of") or "").strip() != weekend_of:
                    continue
                if (row.get("row_kind") or "").strip() != "post-show-census":
                    continue
                show_date = (row.get("show_date") or "").strip()
                if through_date and show_date > through_date:
                    continue
                ident = (row.get("theatre_name"), show_date, row.get("showtime"), row.get("movie_title"))
                if ident in seen:
                    continue
                seen.add(ident)
                hour = _census_showtime_hour(row.get("showtime"))
                sold = _parse_numeric(row.get("reserved_seats"), default=None)
                if hour is None or sold is None:
                    continue
                entry = out.setdefault((row.get("movie_title") or "").strip(), {}).setdefault(
                    show_date, {"hours": {}, "showings": 0})
                entry["hours"][hour] = entry["hours"].get(hour, 0.0) + float(sold)
                entry["showings"] += 1
    _CENSUS_DAYPART_CACHE[key] = out
    return out


def census_evening_to_daily(entry, window_start_hour):
    """Full-day / captured-window seat ratio for one film-day, or None."""
    if not entry or entry.get("showings", 0) < CENSUS_DAYPART_MIN_SHOWINGS:
        return None
    try:
        start = float(window_start_hour)
    except (TypeError, ValueError):
        return None
    hours = entry.get("hours") or {}
    total = sum(hours.values())
    window = sum(seats for hour, seats in hours.items() if hour >= start)
    if total <= 0 or window <= 0:
        return None
    # A window holding under a quarter of the day's seats is not the window
    # AMC captured (a mislabelled earliest hour or a near-empty census day).
    if window / total < CENSUS_DAYPART_MIN_WINDOW_SHARE:
        return None
    return max(1.0, total / window)
# Walk-up multiplier, RE-DERIVED FROM EVIDENCE 2026-08-23 (was a 1.15 prior).
# Method: for each film with a freeze, an actual, and cross-chain coverage,
# replay the AMC-captured gross, compute the true AMC share, and invert
# share = wa*q/(wa*q + (1-wa)*K) for the implied K. Clean films (capture-
# degraded stranded-weekend pair excluded — their inflated K_i of 2.8/6.9 are
# artifacts of under-captured AMC gross): Supergirl 1.03, Odyssey 1.13,
# Oak Street 1.13, Jackass 1.28, Evil Dead Burn 1.55 -> non-family median
# 1.133. The Thursday backtest independently prefers the same value
# (K=1.13 -> 17.1%, 1.15 -> 17.2%, 1.20 -> 17.6%, 1.28 -> 18.1%). Two
# independent lines agree; the prior was a good guess, now measured.
# Family evidence (PAW, n=1): K ~ 1.52 — higher, as walk-up theory predicts;
# a family-specific K needs n>=3 before it can be considered.
CROSS_CHAIN_WALKUP_K = float(os.environ.get("CROSS_CHAIN_WALKUP_K") or 1.13)
# WHICH AMC ROWS feed the cross-chain ratio (2026-09-19 audit, Resident Evil).
#   "seat"     — the regular lane's seat rows: read AT showtime, so nearly
#                final occupancy. The Regal/Cinemark side is always a
#                PRE-SALE read hours or days out. For a late-selling film
#                (horror) that mismatch made AMC look much fuller than the
#                other chains on Thursday: share 28.8% at the Thursday stage,
#                22.8% once Friday rows arrived, and the Thursday call was
#                $46M for a ~$65M weekend.
#   "snapshot" — the AMC pre-reservation snapshot rows, per show date, kept
#                only when their lead time sits within CROSS_CHAIN_LEAD_WINDOW
#                of the Regal/Cinemark median lead for that date: the same
#                kind of read on both sides.
# Default stays "seat" until the Thursday/Friday backtests say otherwise.
CROSS_CHAIN_AMC_SIDE = (os.environ.get("CROSS_CHAIN_AMC_SIDE") or "seat").strip().lower()
CROSS_CHAIN_LEAD_WINDOW = 2.5      # accept AMC leads in [L/2.5, L*2.5] around the RC median L
CROSS_CHAIN_LEAD_MIN_ROWS = 30     # fewer matched AMC rows -> widen once, then skip the date


def _lead_matched_amc_side(snapshot_by_date, rc_lead_by_date, window=None, min_rows=None):
    """Pure: AMC pre-sale rows matched to the Regal/Cinemark reads' lead time.

    snapshot_by_date: {show_date: [latest AMC snapshot row per showtime]}
    rc_lead_by_date:  {show_date: [minutes_until_showtime of RC rows]}
    Returns (amc_vals, amc_day) in the shape the seat-row loop builds, so the
    share formulas downstream do not change. A date with no RC reads, or too
    few AMC rows at a comparable lead even after widening once, contributes
    nothing rather than a mismatched number."""
    window = CROSS_CHAIN_LEAD_WINDOW if window is None else window
    min_rows = CROSS_CHAIN_LEAD_MIN_ROWS if min_rows is None else min_rows
    amc_vals, amc_day = [], {}
    for show_date, rows in (snapshot_by_date or {}).items():
        leads = [m for m in (rc_lead_by_date or {}).get(show_date, []) if m is not None and m > 0]
        if not leads or not rows:
            continue
        L = statistics.median(leads)
        picked = []
        for w in (window, window * 2):
            lo, hi = L / w, L * w
            picked = []
            for r in rows:
                m = _parse_numeric(r.get("minutes_until_showtime"), default=None)
                occ = _occ_pct(r)
                if m is None or occ is None or not (lo <= m <= hi):
                    continue
                picked.append((r, occ))
            if len(picked) >= min_rows:
                break
        if len(picked) < min_rows:
            continue
        d = amc_day.setdefault(show_date, {"occ": [], "slots": set(), "theatres": set()})
        for r, occ in picked:
            amc_vals.append(occ)
            d["occ"].append(occ)
            t = r.get("theatre_name", "")
            d["slots"].add((t, r.get("showtime_id") or r.get("showtime", "")))
            d["theatres"].add(t)
    return amc_vals, amc_day
# v2 (validated on the 5 films with cross-chain data + actuals, 2026-07-13,
# scripts/validate_crosschain_v2.py):
#   * wA is a FIXED capacity constant, not the drifting calibrated fleet share —
#     otherwise the formula's output moves whenever the fleet prior drifts
#     (0.244 -> 0.196 era). With wA=0.24 the formula matched true shares 3/3 on
#     clean films: Supergirl 0.249 vs 0.260, Jackass 0.338 vs 0.333, Evil Dead
#     Burn 0.333 vs 0.352.
#   * weight raised 0.5 -> 0.9: the old shrink muted a CORRECT signal (EDB was
#     read right and still missed +81% because the correction was halved and
#     the old showings-gate blocked it by 0.02). Expected errors at 0.9 on the
#     clean films: +5% / +1% / +10% (vs recorded +7% / +37% / +81%).
#   * clamp is absolute [0.10, 0.40] (was relative to the drifting fleet share).
#   * the showings/cinema supply gate was WRONG — Jackass (2.6 Fri) and EDB
#     (3.7) sit below YW-like thresholds yet their reads were correct. The real
#     confound signature is occupancy SATURATION: YW read 42% AMC occupancy
#     (scarce showings run full -> occupancy stops measuring preference) vs
#     17-30% for every correctly-read film. Gate: skip when AMC occ > 35%.
#   * near-showtime-only RC occupancy was tested and REJECTED (worse on 3 of 4:
#     composition effects — early-reserved prime shows vs same-day matinees).
CROSS_CHAIN_CAPACITY_SHARE = 0.24
# 0.9 -> 0.5 (2026-09-19). At 0.9 the per-film share swung the Thursday call
# hard on ONE matched day of evidence: Resident Evil read 28.9% Thursday
# morning (fleet 20.9%) and 22.8% once Friday rows arrived; Thursday call $46M
# for a ~$65M weekend. Backtests with the shrink halved (scripts/
# thursday_only_backtest.py, friday_stage_backtest.py, 18/27 films):
#   Thursday stage: pre-sales MAE 25.7% -> 21.8%, median 16.5% -> 15.2%
#   Friday stage:   headline  MAE 25.5% -> 24.8%, median 16.8% -> 17.7%
# Per film it is two-sided (Evil Dead Burn -9% -> +9%, The Odyssey +9% -> -3%,
# The Dog Stars +142% -> +84%); the lever is right in direction and too
# confident in size. Resident Evil's Thursday call at 0.5: $53.9M.
CROSS_CHAIN_SHARE_WEIGHT = 0.5
CROSS_CHAIN_SHARE_CLAMP_ABS = (0.10, 0.40)
CROSS_CHAIN_MAX_AMC_OCC = 35.0     # saturation gate (supply-constrained films)
CROSS_CHAIN_MIN_AMC_ROWS = 50
CROSS_CHAIN_MIN_RC_ROWS = 40
# VOLUME mode: q = (occA*showingsA)/(occRC*showingsRC), day-matched. Volume does
# not censor at sellouts (chains ADD showings when selling out — the supply
# response is demand signal), so it needs no saturation gate and covers the
# occupancy formula's two blind spots (saturated tentpoles, supply-constrained
# films). It reduces EXACTLY to the validated occupancy formula when both chains
# allocate the same showings per theatre. RC showings counts (discovered_
# showtimes) only exist from 2026-07-16, so volume mode ran LOG-ONLY until its
# pre-registered live validation on The Odyssey (2026-07-17, actual $124.5M):
# frozen Thursday hypotheses — volume ~$132M (+6.0%) vs live gated-fleet
# $113.9M (-8.5%) vs capacity ~$93M (-25%); flipping the flag also moved the
# canonical Thursday backtest 18.5% -> 18.0% MAE (Odyssey -16% -> +9%).
# Volume wins whenever volume_days data exists; older weekends are unaffected.
CROSS_CHAIN_VOLUME_APPLY = True
CROSS_CHAIN_MIN_VOLUME_DAYS = 1
# Volume mode measures SUPPLY allocation (how many showings each chain
# scheduled), which tracks demand only when the chains guessed right. On
# expectation-surprise films it inverts: Super Troopers 3 over-performed and
# volume read a 40% AMC share against a ~12% ground truth (AMC seats sold per
# national dollar), while the occupancy signal read 28.8%. When the two
# signals disagree by more than this many share points, cap volume's pull to
# occupancy +/- the divergence limit. Backtested 2026-08-31 over 29
# film-weekends of seats-per-dollar ground truth: mean |log share error|
# 0.253 -> 0.247, binds only on the ST3-style blowup, never hurts.
CROSS_CHAIN_VOLUME_MAX_DIVERGENCE = 0.05
_CROSS_CHAIN_CACHE = {}


def capped_volume_share(volume_share, occupancy_share,
                        max_divergence=CROSS_CHAIN_VOLUME_MAX_DIVERGENCE):
    """Bound the volume-mode share to within max_divergence of occupancy.

    Pure helper (unit-tested). Returns volume_share unchanged when either
    signal is missing or they already agree within the limit.
    """
    if volume_share is None or occupancy_share is None:
        return volume_share
    delta = volume_share - occupancy_share
    if abs(delta) <= max_divergence:
        return volume_share
    return occupancy_share + (max_divergence if delta > 0 else -max_divergence)


def _seat_showings_per_cinema_day(seat_data):
    """Average distinct showtimes per theatre per day across observed seat days."""
    slots = set()
    theatre_days = set()
    for date_str, rows in (seat_data or {}).items():
        for row in rows:
            t = row.get("theatre_name", "")
            if not t:
                continue
            slots.add((date_str, t, row.get("showtime", "")))
            theatre_days.add((date_str, t))
    if not theatre_days:
        return None
    return len(slots) / len(theatre_days)


def _occ_pct(row):
    try:
        v = float(str(row.get("occupancy_pct", "")).replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    return v if 0.0 <= v <= 100.0 else None


def load_cross_chain_occupancy(weekend_of=None, through_date=None):
    """Per-movie mean occupancy at AMC vs Regal/Cinemark (Fandango) for a weekend.

    Returns {movie: {"amc_occ", "rc_occ", "amc_rows", "rc_rows"}} for movies with
    rows on BOTH sides. The RC side blends the Fandango CSV (REGL since
    2026-08-31, REGL+CNMK before) with the Cinemark direct CSV (CNMK since
    2026-09-04) — disjoint theatre sets, so no double-counting. Leak-safe:
    AMC rows filtered by show date <= through_date, RC rows by snapshot_time
    date <= through_date. Returns {} when no RC file exists (all
    pre-multichain history)."""
    if weekend_of is None:
        weekend_of = _current_weekend_friday()
    key = (weekend_of, through_date, CROSS_CHAIN_AMC_SIDE)
    if key in _CROSS_CHAIN_CACHE:
        return _CROSS_CHAIN_CACHE[key]
    # Archive-aware (2026-09-27): lane CSVs now rotate settled weekends into
    # data/<lane>-archive/<stem>-<weekend>.csv.gz (scripts/rotate_lane_csv.py);
    # a bare open() of the live file would silently lose every rotated weekend
    # from historical replays/backtests.
    rc_paths = []
    for p, adir in ((FANDANGO_SNAPSHOTS_CSV, "fandango-archive"), (CINEMARK_SNAPSHOTS_CSV, "cinemark-archive")):
        stem = os.path.splitext(os.path.basename(p))[0]
        ap = os.path.join(DATA_DIR, adir, f"{stem}-{weekend_of}.csv.gz")
        rc_paths += [x for x in (ap, p) if os.path.exists(x)]
    if not rc_paths:
        _CROSS_CHAIN_CACHE[key] = {}
        return {}
    rc = {}
    rc_day = {}     # movie -> show_date -> [(occ, discovered_spc or None)]
    rc_lead = {}    # movie -> show_date -> [minutes_until_showtime]
    for rc_path in rc_paths:
        opener = gzip.open if rc_path.endswith(".gz") else open
        with opener(rc_path, "rt", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("weekend_of") or "").strip() != weekend_of:
                    continue
                snap_date = (row.get("snapshot_time") or "")[:10]
                if through_date and snap_date and snap_date > through_date:
                    continue
                note = row.get("notes") or ""
                # Post-show census rows are near-FINAL occupancy; rc_occ and
                # CROSS_CHAIN_WALKUP_K are calibrated on PRE-reservation
                # occupancy, and a post row's discovered_showtimes=1 would
                # drag the spc_rc median and inflate volume_ratio q. The
                # census lane feeds the (future) Phase C denominator, not
                # this signal.
                if (row.get("row_kind") or "").strip() == "post-show-census" or "post-show-census" in note:
                    continue
                # AMC-bridge rows (Fandango reading AMC seat maps while AMC's
                # own route is blocked) are the AMC side, never the RC side.
                if (row.get("chain") or "").strip().upper() == "AMC":
                    continue
                # Demand-ranked Regal reads (2026-09-27) are census volume, not a
                # representative sample: the occupancy RATIO keeps random reads.
                # Near-showtime census reads (2026-10-27) are near-FINAL counts;
                # the ratio and CROSS_CHAIN_WALKUP_K are pre-sale quantities.
                if "sample=priority" in note or "sample=census" in note:
                    continue
                occ = _occ_pct(row)
                if occ is None:
                    continue
                movie = row.get("movie_title", "").strip()
                rc.setdefault(movie, []).append(occ)
                disc = None
                raw = (row.get("discovered_showtimes") or "").strip()
                if not raw and "discovered_showtimes=" in note:
                    raw = note.split("discovered_showtimes=")[1].split(";")[0].strip()
                if raw.isdigit():
                    disc = int(raw)
                rc_day.setdefault(movie, {}).setdefault(
                    row.get("show_date", ""), []).append((occ, disc))
                lead = _parse_numeric(row.get("minutes_until_showtime"), default=None)
                if lead is not None:
                    rc_lead.setdefault(movie, {}).setdefault(
                        row.get("show_date", ""), []).append(lead)
    if not rc:
        _CROSS_CHAIN_CACHE[key] = {}
        return {}
    amc = {}
    amc_day = {}    # movie -> date -> {"occ": [..], "slots": set, "theatres": set}
    if CROSS_CHAIN_AMC_SIDE == "snapshot":
        snaps = load_pre_reservation_data(weekend_of=weekend_of, through_date=through_date)
        for movie in rc:
            by_date = movie_mapping_get(snaps, movie, None) or {}
            latest = {}
            for d, rows in by_date.items():
                got = _latest_snapshot_showtime_rows(rows)
                latest[d] = list(got.values()) if isinstance(got, dict) else list(got)
            vals, days = _lead_matched_amc_side(latest, rc_lead.get(movie, {}))
            if vals:
                amc[movie] = vals
                amc_day[movie] = days
    # Archive-aware: settled weekends rotate out of the live CSV, so reading
    # SEAT_CSV directly made a weekend's AMC side vanish the moment it was
    # archived — the cross-chain share then silently fell back to the fleet
    # prior on every historical replay (Evil Dead Burn 26.6 -> 42.6 the day
    # 2026-07-10 rotated, dragging the canonical backtest 18.1% -> 21.2%).
    for reader in ([] if CROSS_CHAIN_AMC_SIDE == "snapshot" else _seat_row_sources(weekend_of)):
        for row in reader:
            if (row.get("weekend_of") or "").strip() != weekend_of:
                continue
            if through_date and (row.get("date") or "") > through_date:
                continue
            occ = _occ_pct(row)
            if occ is None:
                continue
            movie = row.get("movie_title", "").strip()
            amc.setdefault(movie, []).append(occ)
            d = amc_day.setdefault(movie, {}).setdefault(
                row.get("date", ""), {"occ": [], "slots": set(), "theatres": set()})
            d["occ"].append(occ)
            t = row.get("theatre_name", "")
            d["slots"].add((t, row.get("showtime", "")))
            d["theatres"].add(t)
    out = {}
    for movie, rc_vals in rc.items():
        amc_vals = movie_mapping_get(amc, movie, None)
        if not amc_vals:
            continue
        # Day-matched VOLUME ratios: (occA*spcA)/(occRC*spcRC) per show date.
        # spcRC comes from the discovered_showtimes counts the collector logs
        # (2026-07-16 onward); days without them fall back to occupancy-only.
        vol_ratios = []
        a_days = movie_mapping_get(amc_day, movie, {}) or {}
        for show_date, pairs in (rc_day.get(movie) or {}).items():
            ad = a_days.get(show_date)
            discs = [d for _, d in pairs if d]
            occs = [o for o, _ in pairs]
            if not ad or not ad["theatres"] or not discs or not occs:
                continue
            spc_a = len(ad["slots"]) / len(ad["theatres"])
            occ_a = sum(ad["occ"]) / len(ad["occ"])
            spc_rc = statistics.median(discs)
            occ_rc = sum(occs) / len(occs)
            if occ_rc > 0 and spc_rc > 0:
                vol_ratios.append((occ_a * spc_a) / (occ_rc * spc_rc))
        out[movie] = {
            "amc_occ": sum(amc_vals) / len(amc_vals),
            "rc_occ": sum(rc_vals) / len(rc_vals),
            "amc_rows": len(amc_vals),
            "rc_rows": len(rc_vals),
            "volume_ratio": statistics.median(vol_ratios) if vol_ratios else None,
            "volume_days": len(vol_ratios),
        }
    _CROSS_CHAIN_CACHE[key] = out
    return out


def cross_chain_inactive_reason(movie, cross_chain_data):
    """Why the cross-chain share is unavailable, or None when it is available.

    `cross_chain_share` returns None for five different reasons and the caller
    then silently uses the fleet prior, so "this film has no Fandango coverage"
    looked identical to "we collected the data and threw it away at a gate" —
    and identical again to "the loader was wired to the wrong weekend", which
    is how the archive-blind and weekend-key bugs both hid. Naming the reason
    makes a wiring bug distinguishable from a data-availability fact.
    """
    info = movie_mapping_get(cross_chain_data or {}, movie, None)
    if not info:
        return "no cross-chain rows loaded for this movie/weekend"
    amc_rows, rc_rows = info.get("amc_rows", 0), info.get("rc_rows", 0)
    if amc_rows < CROSS_CHAIN_MIN_AMC_ROWS:
        return f"too few AMC rows ({amc_rows} < {CROSS_CHAIN_MIN_AMC_ROWS})"
    if rc_rows < CROSS_CHAIN_MIN_RC_ROWS:
        return f"too few Regal/Cinemark rows ({rc_rows} < {CROSS_CHAIN_MIN_RC_ROWS})"
    occ_a, occ_rc = info.get("amc_occ") or 0.0, info.get("rc_occ") or 0.0
    if occ_a <= 0 or occ_rc <= 0:
        return f"non-positive occupancy (AMC {occ_a:.1f}%, RC {occ_rc:.1f}%)"
    if occ_a > CROSS_CHAIN_MAX_AMC_OCC:
        return (f"saturation gate: AMC occupancy {occ_a:.1f}% > "
                f"{CROSS_CHAIN_MAX_AMC_OCC:.0f}% (supply-constrained, "
                f"occupancy stops measuring chain preference)")
    return None


def cross_chain_share(movie, cross_chain_data, cal):
    """Bounded per-film AMC share from cross-chain occupancy (None = no signal)."""
    info = movie_mapping_get(cross_chain_data or {}, movie, None)
    if not info:
        return None
    if (info.get("amc_rows", 0) < CROSS_CHAIN_MIN_AMC_ROWS
            or info.get("rc_rows", 0) < CROSS_CHAIN_MIN_RC_ROWS):
        return None
    occ_a, occ_rc = info.get("amc_occ") or 0.0, info.get("rc_occ") or 0.0
    if occ_a <= 0 or occ_rc <= 0:
        return None
    if occ_a > CROSS_CHAIN_MAX_AMC_OCC:
        # saturation: when AMC under-programs a film its few showings run full,
        # and occupancy stops measuring chain preference (Young Washington read
        # 42% and the formula was off 3x; every correctly-read film sat 17-30%).
        return None
    wa = CROSS_CHAIN_CAPACITY_SHARE
    a = wa * occ_a
    b = (1.0 - wa) * CROSS_CHAIN_WALKUP_K * occ_rc
    formula = a / (a + b)
    base = calibrated_amc_market_share(cal)
    shrunk = base + CROSS_CHAIN_SHARE_WEIGHT * (formula - base)
    lo, hi = CROSS_CHAIN_SHARE_CLAMP_ABS
    clamped = max(lo, min(hi, shrunk))
    return max(DYNAMIC_AMC_SHARE_MIN_SHARE, min(DYNAMIC_AMC_SHARE_MAX_SHARE, clamped))


def cross_chain_volume_share(movie, cross_chain_data, cal):
    """VOLUME-mode per-film AMC share (None = no day-matched volume data).

    q = median over matched show dates of (occA*showingsA)/(occRC*showingsRC);
    share = wa*q / (wa*q + (1-wa)*K). Identical to the validated occupancy
    formula when both chains run the same showings per theatre; unlike it,
    volume does not censor at sellouts, so no saturation gate applies."""
    info = movie_mapping_get(cross_chain_data or {}, movie, None)
    if not info:
        return None
    q = info.get("volume_ratio")
    if not q or info.get("volume_days", 0) < CROSS_CHAIN_MIN_VOLUME_DAYS:
        return None
    if (info.get("amc_rows", 0) < CROSS_CHAIN_MIN_AMC_ROWS
            or info.get("rc_rows", 0) < CROSS_CHAIN_MIN_RC_ROWS):
        return None
    wa = CROSS_CHAIN_CAPACITY_SHARE
    formula = wa * q / (wa * q + (1.0 - wa) * CROSS_CHAIN_WALKUP_K)
    base = calibrated_amc_market_share(cal)
    shrunk = base + CROSS_CHAIN_SHARE_WEIGHT * (formula - base)
    lo, hi = CROSS_CHAIN_SHARE_CLAMP_ABS
    clamped = max(lo, min(hi, shrunk))
    return max(DYNAMIC_AMC_SHARE_MIN_SHARE, min(DYNAMIC_AMC_SHARE_MAX_SHARE, clamped))


def amc_to_domestic(amc_revenue, cal, share_override=None):
    """Stage C: scale AMC revenue to total domestic market."""
    if share_override is None:
        share = calibrated_amc_market_share(cal)
    else:
        share = max(
            DYNAMIC_AMC_SHARE_MIN_SHARE,
            min(DYNAMIC_AMC_SHARE_MAX_SHARE, float(share_override)),
        )
    mid = amc_revenue / share
    # Uncertainty in market share: ±3 points, both bounds clamped away from 0
    low  = amc_revenue / min(DYNAMIC_AMC_SHARE_MAX_SHARE, share + 0.03)   # higher share → lower gross
    high = amc_revenue / max(DYNAMIC_AMC_SHARE_MIN_SHARE, share - 0.03)   # lower share  → higher gross
    # Sanity guard: ensure low ≤ mid ≤ high
    low  = min(low, mid)
    high = max(high, mid)
    return mid, low, high


def same_week_amc_share_anchor(day_name, amc_total, actual_gross, cal,
                               footprint_factor=1.0, coverage_ratio=None):
    """Infer this movie's tracked-AMC share from a reported daily actual."""
    if not amc_total or not actual_gross or actual_gross <= 0:
        return None
    day_scale = get_day_scale(cal, day_name)
    implied_raw = (amc_total * footprint_factor * day_scale) / actual_gross
    implied_share = _clamp(
        implied_raw,
        DYNAMIC_AMC_SHARE_MIN_SHARE,
        DYNAMIC_AMC_SHARE_MAX_SHARE,
    )
    prior_share = calibrated_amc_market_share(cal)
    coverage = _clamp(float(coverage_ratio if coverage_ratio is not None else 0.0), 0.0, 1.0)
    anchor_weight = DYNAMIC_AMC_SHARE_MAX_WEIGHT * coverage
    if anchor_weight <= 0:
        return None
    blended_share = (
        implied_share * anchor_weight
        + prior_share * (1.0 - anchor_weight)
    )
    return {
        "day": day_name,
        "prior_share": prior_share,
        "raw_implied_share": implied_raw,
        "implied_share": implied_share,
        "anchor_weight": anchor_weight,
        "blended_share": _clamp(
            blended_share,
            DYNAMIC_AMC_SHARE_MIN_SHARE,
            DYNAMIC_AMC_SHARE_MAX_SHARE,
        ),
        "coverage_ratio": coverage,
    }


def same_week_amc_share_anchor_for_day(anchors, target_day=None):
    """Blend same-week reported-actual AMC share anchors for a target day.

    A single same-week actual should transfer directly, preserving the original
    behavior. Once multiple actuals exist, weight them by weekend-day similarity
    so Friday dominates Saturday/Sunday but Thursday previews still contribute a
    small amount of movie-specific share information.
    """
    if not anchors:
        return None
    if isinstance(anchors, dict):
        anchors = [anchors]

    valid = []
    for anchor in anchors:
        if not isinstance(anchor, dict):
            continue
        blended = _positive_float(anchor.get("blended_share"))
        if blended is None:
            continue
        valid.append(anchor)

    if not valid:
        return None
    if len(valid) == 1:
        anchor = dict(valid[0])
        if target_day:
            anchor["target_day"] = target_day
        return anchor

    weighted = []
    for anchor in valid:
        base_weight = (
            _positive_float(anchor.get("anchor_weight"))
            or _positive_float(anchor.get("coverage_ratio"))
            or 1.0
        )
        similarity = 1.0
        if target_day:
            similarity = snapshot_day_similarity(anchor.get("day"), target_day)
        weight = base_weight * similarity
        if weight > 0:
            weighted.append((anchor, weight))

    if not weighted:
        latest = dict(valid[-1])
        if target_day:
            latest["target_day"] = target_day
        return latest

    total_weight = sum(weight for _, weight in weighted)

    def weighted_average(field, default=None):
        values = []
        for anchor, weight in weighted:
            value = _positive_float(anchor.get(field))
            if value is None:
                continue
            values.append((value, weight))
        if not values:
            return default
        total = sum(weight for _, weight in values)
        return sum(value * weight for value, weight in values) / total

    day_labels = []
    for anchor, _ in weighted:
        day = anchor.get("day")
        if day and day not in day_labels:
            day_labels.append(day)

    blended_share = weighted_average("blended_share")
    if blended_share is None:
        return None

    return {
        "day": "+".join(day_labels),
        "days": day_labels,
        "target_day": target_day,
        "prior_share": weighted_average("prior_share"),
        "raw_implied_share": weighted_average("raw_implied_share"),
        "implied_share": weighted_average("implied_share"),
        "anchor_weight": _clamp(total_weight, 0.0, 1.0),
        "blended_share": _clamp(
            blended_share,
            DYNAMIC_AMC_SHARE_MIN_SHARE,
            DYNAMIC_AMC_SHARE_MAX_SHARE,
        ),
        "coverage_ratio": weighted_average("coverage_ratio", default=0.0),
        "anchors": [
            {
                "day": anchor.get("day"),
                "blended_share": anchor.get("blended_share"),
                "weight": round(weight, 4),
            }
            for anchor, weight in weighted
        ],
    }


# ── Stage D: Partial Days → Full Weekend ─────────────────────────────────────

def calibrated_daily_estimates(daily_estimates, cal):
    """Return per-day calibrated estimates from raw daily domestic estimates."""
    return {
        day: {
            "raw_mid": est,
            "scale": get_day_scale(cal, day),
            "mid": est * get_day_scale(cal, day),
        }
        for day, est in daily_estimates.items()
    }


def days_to_weekend(daily_estimates, cal, daily_coverage_ratios=None,
                    daily_snapshot_estimates=None, daily_lead_buckets=None,
                    daily_sellout_fractions=None):
    """Stage D: regression-block calibration -> weekend total + 90% interval.

    daily_estimates: {day: raw domestic daily mid in DOLLARS}.
    Returns (mid_dollars, low_dollars, high_dollars, per_day_dict).
    """
    if not daily_estimates:
        return 0, 0, 0, {}
    block = (cal or {}).get("calibration_factors", {}).get("regression")
    if not block:
        block = seat_regression.fit_regression_calibration((cal or {}).get("history", []))
    daily_seat_m = {d: v / 1_000_000.0 for d, v in daily_estimates.items()}
    coverage = daily_coverage_ratios or {d: 1.0 for d in daily_seat_m}
    snap_m = {d: v / 1_000_000.0 for d, v in (daily_snapshot_estimates or {}).items()}
    out = seat_regression.predict_weekend(
        block, daily_seat_m=daily_seat_m, coverage=coverage,
        daily_snapshot_m=snap_m, lead_buckets=daily_lead_buckets or {},
        daily_sellout=daily_sellout_fractions or {},
    )
    mid = out["mid_m"] * 1_000_000.0
    low = out["low_m"] * 1_000_000.0
    high = out["high_m"] * 1_000_000.0
    per_day = {d: {"mid": m * 1_000_000.0} for d, m in out["per_day"].items()}
    return mid, low, high, per_day


def apply_calibrated_day_detail(details, calibrated):
    """Keep a calibrated day's range on the same scale as its midpoint.

    Reported actuals are observations, so a fitted calibration cannot change
    them. Estimated days retain the original range as well as its scaled range.
    """
    raw_mid = details["domestic_mid"]
    raw_low = details["domestic_low"]
    raw_high = details["domestic_high"]
    reported_m = _positive_float(details.get("actual_override_m"))
    mid = ((reported_m * 1_000_000 if reported_m else raw_mid)
           if details.get("actual_override") else calibrated.get("mid", raw_mid))
    if details.get("actual_override"):
        details.pop("excluded_from_weekend", None)
        details.pop("excluded_reason", None)
    scale = mid / raw_mid if raw_mid > 0 else 1.0
    details.update(raw_domestic_mid=raw_mid, raw_domestic_low=raw_low,
                   raw_domestic_high=raw_high, day_scale=scale,
                   domestic_mid=mid,
                   domestic_low=(mid if details.get("actual_override")
                                 else max(0.0, min(raw_low, raw_low * scale, mid))),
                   domestic_high=(mid if details.get("actual_override")
                                  else max(raw_high, raw_high * scale, mid)))
    return details


def _snapshot_day_name(date_str, rows):
    csv_day = rows[0].get("day_of_week", "") if rows else ""
    if csv_day:
        return csv_day
    return datetime.strptime(date_str, "%Y-%m-%d").strftime("%A")


def _parse_snapshot_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _snapshot_run_key(row):
    return row.get("run_id", "") or row.get("snapshot_bucket", "")


def _snapshot_zone_key(row):
    """(show_date, zone). AMC-bridge rows carry IANA zone names; left raw they
    formed their own one-theatre zones that could never be stale."""
    raw = (row.get("timezone") or "").strip()
    return (row.get("show_date", ""), IANA_TO_TZ_GROUP.get(raw.upper(), raw))


def _snapshot_theatre_visit(timed, sparse_ratio, max_gap_hours=48.0):
    """The visit (run) that represents one theatre-date: its newest one, unless
    that visit is a walled read.

    `timed` are the theatre-date's (idx, row, parsed_time) items. A visit that
    read fewer than `sparse_ratio` of the showtimes its previous visit still
    had ahead of it is a blocked read, not a schedule change (2026-11-19: AMC
    refused 92-99% of seat requests for seven hours; the Pacific leg wrote 333
    of 4,077 showings across 62 theatres). Such a visit is skipped and the
    theatre falls back to the last visit that stood, unless that one is more
    than `max_gap_hours` older. Returns (run_key, latest_time).
    """
    visits = {}
    for item in timed:
        visits.setdefault(_snapshot_run_key(item[1]), []).append(item)
    ordered = sorted(
        visits.items(),
        key=lambda kv: (max(i[2] for i in kv[1]),
                        max(i[1].get("snapshot_bucket", "") for i in kv[1]),
                        kv[0]),
    )
    accepted = ordered[0]
    for candidate in ordered[1:]:
        if sparse_ratio > 0:
            # Compared with the last visit that stood, not the one just before:
            # a block lasts several runs and one walled read must not vouch
            # for the next.
            visit_start = min(i[2] for i in candidate[1])
            accepted_at = max(i[2] for i in accepted[1])
            if (visit_start - accepted_at).total_seconds() > max_gap_hours * 3600:
                accepted = candidate       # too old to judge a schedule by
                continue
            ahead = set()
            for _, row, parsed in accepted[1]:
                lead = _parse_numeric(row.get("minutes_until_showtime"), default=None)
                if lead is not None and parsed + timedelta(minutes=lead) > visit_start:
                    ahead.add(_snapshot_showtime_key(row))
            read = {_snapshot_showtime_key(i[1]) for i in candidate[1]}
            if ahead and len(read) < sparse_ratio * len(ahead):
                continue
        accepted = candidate
    run_key, items = accepted
    return run_key, max(i[2] for i in items)


@contextlib.contextmanager
def snapshot_zone_mode(mode):
    """Run the enclosed forecast under another snapshot window rule."""
    _SNAPSHOT_ZONE_OVERRIDE.append(mode)
    try:
        yield
    finally:
        _SNAPSHOT_ZONE_OVERRIDE.pop()


def predict_with_outage_fallback(predict, *args, **kwargs):
    """`predict(*args, **kwargs)`; when that yields no forecast, once more with
    each zone in outage taken from its own last full reads ("rescue").

    2026-11-19, opening Thursday of Hunger Games: AMC refused 92-99% of seat
    requests from 14:48Z. A Central-only re-read at 14:00Z had already made
    all 216 Eastern theatres (read 02:44-04:41Z) stale against the show
    date's newest row, the blocked legs then left a few rows per Pacific
    theatre as its "latest run", coverage fell under the 50% gate and the
    film had no forecast from 08:14Z on. The fallback forecast is flagged
    (snapshot_outage_fallback, data_outage) so it is never graded or fitted
    as a normal one. A forecast the date rule makes from unwalled reads is
    never touched.
    """
    if not SNAPSHOT_OUTAGE_FALLBACK or _SNAPSHOT_ZONE_OVERRIDE:
        return predict(*args, **kwargs)
    # The first call may write to the calibration dict; the retry gets its own.
    retry_args = [copy.deepcopy(a) if isinstance(a, dict) and "calibration_factors" in a else a
                  for a in args]
    pred = predict(*args, **kwargs)
    walled = 0.0
    if pred:
        # A forecast exists, but on what? A walled visit still counts its
        # theatre as covered: at 22:30Z on 11-19 the 62 Pacific theatres with a
        # few rows each lifted coverage to exactly the 50% gate and the film
        # was forecast at $64.6M from a third of its theatres ($98.9M with
        # each zone on its last full read).
        walled = max((snapshot_walled_share(rows)
                      for rows in (kwargs.get("snapshot_data") or {}).values()), default=0.0)
        if walled < SNAPSHOT_OUTAGE_WALLED_SHARE:
            return pred
    with snapshot_zone_mode("rescue"):
        rescued = predict(*retry_args, **kwargs)
    if not rescued:
        return pred
    rescued["snapshot_outage_fallback"] = True
    rescued["snapshot_outage_walled_share"] = round(walled, 3)
    rescued["data_outage"] = True
    return rescued


def snapshot_walled_share(rows, sparse_ratio=None):
    """Share of the theatres the date rule keeps for one show date whose
    newest visit is a walled read (see _snapshot_theatre_visit)."""
    sparse_ratio = SNAPSHOT_SPARSE_VISIT_RATIO if sparse_ratio is None else sparse_ratio
    kept = latest_snapshot_window_rows(rows, zone_reference="date")
    kept_theatres = {(r.get("timezone", ""), r.get("theatre_name", "")) for r in kept}
    if not kept_theatres or sparse_ratio <= 0:
        return 0.0
    by_theatre = {}
    for row in rows:
        key = (row.get("timezone", ""), row.get("theatre_name", ""))
        if key in kept_theatres:
            parsed = _parse_snapshot_time(row.get("snapshot_time", ""))
            if parsed:
                by_theatre.setdefault(key, []).append((0, row, parsed))
    walled = 0
    for timed in by_theatre.values():
        newest = max(timed, key=lambda item: item[2])
        if _snapshot_theatre_visit(timed, sparse_ratio)[0] != _snapshot_run_key(newest[1]):
            walled += 1
    return walled / len(kept_theatres)


def latest_snapshot_window_rows(rows, max_slice_age_hours=SNAPSHOT_MAX_SLICE_AGE_HOURS,
                                zone_reference=None, sparse_ratio=None,
                                max_zone_lag_hours=None, rescue_ratio=None):
    """Keep one coherent recent snapshot run per show-date/timezone slice.

    "date" (the default) is the long-standing rule: each theatre's newest
    run, stale against the show date's newest row. "rescue" is that rule
    except for a zone it leaves with under `rescue_ratio` of the showtimes
    the zone's own last full reads hold — a zone in an outage (its leg failed
    or was walled while another zone was read), taken from its own reads
    instead; see _snapshot_window_keep and predict_with_outage_fallback.
    """
    if zone_reference is None:
        zone_reference = (_SNAPSHOT_ZONE_OVERRIDE[-1] if _SNAPSHOT_ZONE_OVERRIDE
                          else SNAPSHOT_ZONE_REFERENCE)
    sparse_ratio = SNAPSHOT_SPARSE_VISIT_RATIO if sparse_ratio is None else sparse_ratio
    max_zone_lag_hours = (SNAPSHOT_MAX_ZONE_LAG_HOURS if max_zone_lag_hours is None
                          else max_zone_lag_hours)
    rescue_ratio = SNAPSHOT_ZONE_RESCUE_RATIO if rescue_ratio is None else rescue_ratio
    parsed_rows = []
    for idx, row in enumerate(rows):
        parsed = _parse_snapshot_time(row.get("snapshot_time", ""))
        parsed_rows.append((idx, row, parsed))
    if not any(parsed for _, _, parsed in parsed_rows):
        return list(rows)

    def keep(per_zone):
        return _snapshot_window_keep(
            parsed_rows, max_slice_age_hours, per_zone,
            sparse_ratio if per_zone else 0.0, max_zone_lag_hours)

    if zone_reference == "zone":
        keep_indexes = keep(True)
    elif zone_reference == "rescue":
        by_date = keep(False)
        by_zone = keep(True)

        def per_zone_counts(indexes):
            counts = {}
            for idx, row, _ in parsed_rows:
                if idx in indexes:
                    counts[_snapshot_zone_key(row)] = counts.get(_snapshot_zone_key(row), 0) + 1
            return counts

        date_counts = per_zone_counts(by_date)
        rescued = {zone for zone, n in per_zone_counts(by_zone).items()
                   if date_counts.get(zone, 0) < rescue_ratio * n}
        keep_indexes = set()
        for idx, row, _ in parsed_rows:
            if idx in (by_zone if _snapshot_zone_key(row) in rescued else by_date):
                keep_indexes.add(idx)
    else:
        keep_indexes = keep(False)
    return [row for idx, row, _ in parsed_rows if idx in keep_indexes]


def _snapshot_window_keep(parsed_rows, max_slice_age_hours, per_zone, sparse_ratio,
                          max_zone_lag_hours):
    """Indexes of the rows one rule keeps. `per_zone` False: each theatre's
    newest run, stale against the show date's newest row anywhere. True: a
    walled visit is skipped for the theatre's last full one, and a theatre is
    stale against its own zone's median read time."""
    latest_overall = max(parsed for _, _, parsed in parsed_rows if parsed)
    # Freshness is judged PER SHOW DATE (2026-10-18). The daytime snapshot
    # slots now read only the nearest two show dates on a crowded slate
    # (SNAPSHOT_MAX_DATES=2), so Saturday/Sunday slices are refreshed by the
    # 02:30Z run alone. Measured against a single global "latest" time those
    # slices would be >8h old by the 14:30Z finalize and silently dropped.
    latest_by_date = {}
    for _, row, parsed in parsed_rows:
        if parsed is not None:
            d = row.get("show_date", "")
            if d not in latest_by_date or parsed > latest_by_date[d]:
                latest_by_date[d] = parsed

    by_slice = {}
    for item in parsed_rows:
        _, row, _ = item
        # Slice per THEATRE (not per timezone): a capture run that stops mid-pool
        # (deadline) misses whole theatres; slicing per timezone discarded those
        # theatres' perfectly good earlier reads and then EXTRAPOLATED over them
        # from a size-biased subset (2026-07-19: the latest Sunday run reached
        # 200/425 theatres -> sample_normalization_factor 2.125 -> the snapshot
        # day scaled x10.8 vs the x5.2 Saturday demonstrated; ~$53M raw vs ~$38M
        # honest). Per-theatre slicing keeps each theatre's own freshest coherent
        # run within the max-age window; per-row lead-time multipliers already
        # handle the freshness differences between theatres.
        key = (row.get("show_date", ""), row.get("timezone", ""),
               row.get("theatre_name", ""))
        by_slice.setdefault(key, []).append(item)

    # Which visit stands for each theatre-date, and when it was read.
    chosen = {}
    slice_zone = {}
    for key, items in by_slice.items():
        slice_zone[key] = _snapshot_zone_key(items[0][1])
        timed = [item for item in items if item[2]]
        if timed:
            chosen[key] = _snapshot_theatre_visit(timed, sparse_ratio)

    # Staleness reference PER ZONE (2026-11-19). Measured against the show
    # date's newest row anywhere, a re-read of one zone made every other zone
    # stale: the 14:00Z Central re-read dropped all 216 Eastern theatres (read
    # 02:44-04:41Z) on all four days and Hunger Games had no forecast from then
    # on, on its opening Thursday. A zone is now stale only against its OWN
    # reads, and against the MEDIAN theatre's read time, so a handful of
    # theatres read during a block cannot age out the rest of the zone. In a
    # complete run the median sits inside the run, as the newest row did.
    zone_reference_time = {}
    if per_zone:
        zone_times = {}
        for key, (_, when) in chosen.items():
            zone_times.setdefault(slice_zone[key], []).append(when)
        for zone_key, times in zone_times.items():
            times.sort()
            zone_reference_time[zone_key] = times[len(times) // 2]

    keep_indexes = set()
    max_age_seconds = max_slice_age_hours * 3600
    max_zone_lag_seconds = max_zone_lag_hours * 3600
    for key, items in by_slice.items():
        timed = [item for item in items if item[2]]
        if not timed:
            keep_indexes.update(idx for idx, _, _ in items)
            continue
        chosen_key, latest_slice_time = chosen[key]
        show_date = timed[0][1].get("show_date", "")
        date_latest = latest_by_date.get(show_date, latest_overall)
        if per_zone:
            reference = zone_reference_time.get(slice_zone[key], date_latest)
            # A zone nobody has read for this long is an outage, not a forecast input.
            if (max_zone_lag_seconds > 0
                    and (date_latest - latest_slice_time).total_seconds() > max_zone_lag_seconds):
                continue
        else:
            reference = date_latest
        if (reference - latest_slice_time).total_seconds() > max_age_seconds:
            continue
        chosen_items = [item for item in timed if _snapshot_run_key(item[1]) == chosen_key]
        latest_item = max(
            chosen_items,
            key=lambda item: (
                item[2],
                item[1].get("snapshot_bucket", ""),
                item[1].get("run_id", ""),
            ),
        )
        latest_run_id = latest_item[1].get("run_id", "")
        latest_bucket = latest_item[1].get("snapshot_bucket", "")
        latest_run_time = latest_item[2]
        kept_showtimes = set()
        skipped_indexes = set()
        for idx, row, parsed in items:
            if parsed is not None and parsed > latest_run_time:
                skipped_indexes.add(idx)       # a walled visit newer than the chosen one
                continue
            if latest_run_id and row.get("run_id", "") == latest_run_id:
                keep_indexes.add(idx)
                kept_showtimes.add(_snapshot_showtime_key(row))
            elif not latest_run_id and row.get("snapshot_bucket", "") == latest_bucket:
                keep_indexes.add(idx)
                kept_showtimes.add(_snapshot_showtime_key(row))
        # Same-day reads (2026-10-10): an evening run no longer lists the
        # matinees that already played, so "freshest run only" silently dropped
        # 48% of Saturday's showtimes (1,763 of 3,671 for Other Mommy) and the
        # Saturday call fell $5.5M -> $3.8M on MORE data. Carry forward the
        # freshest earlier read of any showtime missing from the latest run
        # whose start time had already passed when that run read the theatre —
        # it is the last pre-show reading of a show that legitimately rolled off
        # the listing. Showtimes still in the future stay dropped (a cancelled
        # or de-listed show must not be resurrected from a stale read).
        started = {}
        for idx, row, parsed in items:
            if idx in keep_indexes or idx in skipped_indexes or parsed is None:
                continue
            key = _snapshot_showtime_key(row)
            if key in kept_showtimes:
                continue
            lead = _parse_numeric(row.get("minutes_until_showtime"), default=None)
            if lead is None:
                continue
            if parsed + timedelta(minutes=lead) > latest_run_time:
                continue
            prev = started.get(key)
            if prev is None or parsed > prev[1]:
                started[key] = (idx, parsed)
        keep_indexes.update(idx for idx, _ in started.values())

    return keep_indexes


def _snapshot_showtime_key(row):
    """Per-theatre showtime identity shared by the slice and latest-row filters."""
    showtime_key = (
        row.get("showtime_id")
        or row.get("amc_seat_map_url")
        or f"{row.get('auditorium_type') or row.get('auditorium_name')}|{row.get('showtime')}"
    )
    return f"{row.get('theatre_name', '')}|{showtime_key}"


def _latest_snapshot_showtime_rows(rows):
    latest = {}
    for row in rows:
        t_name = row.get("theatre_name", "")
        showtime_key = (
            row.get("showtime_id")
            or row.get("amc_seat_map_url")
            or f"{row.get('auditorium_type') or row.get('auditorium_name')}|{row.get('showtime')}"
        )
        key = f"{t_name}|{showtime_key}"
        sort_key = (
            row.get("snapshot_bucket", ""),
            row.get("snapshot_time", ""),
            row.get("run_id", ""),
        )
        prev = latest.get(key)
        if not prev or sort_key > prev[0]:
            latest[key] = (sort_key, row)
    return [row for _, row in latest.values()]


def _showtime_id_from_url(value):
    match = re.search(r"/showtimes/([^/?#]+)/seats", value or "")
    return match.group(1) if match else ""


def _showtime_match_key(row):
    """Stable identity for joining snapshot rows to later seat-count rows."""
    movie_key = _movie_lookup_key(row.get("movie_title", ""))
    date_str = row.get("show_date") or row.get("date") or ""
    showtime_id = _showtime_id_from_url(row.get("amc_seat_map_url", "")) or row.get("showtime_id")
    if showtime_id:
        return ("id", movie_key, date_str, str(showtime_id))

    theatre = re.sub(r"\s+", " ", (row.get("theatre_name") or "").strip().lower())
    showtime = re.sub(r"\s+", "", (row.get("showtime") or "").strip().lower())
    fmt = re.sub(
        r"\s+",
        " ",
        (
            row.get("auditorium_type")
            or row.get("auditorium_name")
            or row.get("format")
            or ""
        ).strip().lower(),
    )
    total_seats = str(_parse_numeric(row.get("total_seats", ""), default=0))
    return ("fallback", movie_key, date_str, theatre, showtime, fmt, total_seats)


def _latest_seat_showtime_rows(rows):
    latest = {}
    for row in rows or []:
        key = _showtime_match_key(row)
        sort_key = (
            row.get("run_id", ""),
            row.get("check_time", ""),
            row.get("minutes_after_showtime", ""),
        )
        prev = latest.get(key)
        if not prev or sort_key > prev[0]:
            latest[key] = (sort_key, row)
    return {key: row for key, (_, row) in latest.items()}


def snapshot_pickup_profile(snapshot_rows, seat_rows, cal):
    """Compare pre-reservation snapshots to later seat-count rows.

    The delta between reserved seats at snapshot time and final/projected
    seats sold is the combined late-reservation + walk-in pickup signal. We
    use it as a same-week calibration layer before comparing the resulting
    daily estimates to reported box-office actuals.
    """
    # Unlike forward-looking prediction, pickup calibration intentionally uses
    # earlier same-week snapshot slices that now have final seat-count rows.
    latest_snapshots = _latest_snapshot_showtime_rows(snapshot_rows or [])
    latest_seats = _latest_seat_showtime_rows(seat_rows or [])
    if not latest_snapshots or not latest_seats:
        return None

    matched = []
    per_day = {}
    snapshot_candidate_counts = {}
    for snapshot in latest_snapshots:
        day = snapshot.get("day_of_week") or _snapshot_day_name(
            snapshot.get("show_date", ""), [snapshot]
        )
        if day:
            snapshot_candidate_counts[day] = snapshot_candidate_counts.get(day, 0) + 1
        seat = latest_seats.get(_showtime_match_key(snapshot))
        if not seat:
            continue
        snapshot_result = estimate_snapshot_showtime_revenue(snapshot)
        seat_result = estimate_theatre_daily_revenue(seat, cal)
        if not snapshot_result or not seat_result:
            continue
        snapshot_revenue = _positive_float(snapshot_result.get("revenue"))
        final_revenue = _positive_float(seat_result.get("revenue"))
        if not snapshot_revenue or not final_revenue:
            continue

        reserved = _parse_numeric(snapshot.get("reserved_seats", 0), default=0)
        total = _parse_numeric(snapshot.get("total_seats", 0), default=0)
        final_sold_raw = _parse_numeric(seat.get("seats_sold", 0), default=0)
        final_projected_sold = seat_result["projected_occ"] * seat_result["total_seats"]
        projected_reserved = snapshot_result["projected_occ"] * snapshot_result["total_seats"]
        day = day or seat.get("day_of_week", "")
        item = {
            "day": day,
            "snapshot_revenue": snapshot_revenue,
            "final_revenue": final_revenue,
            "reserved": reserved,
            "total_seats": total,
            "projected_reserved": projected_reserved,
            "final_sold_raw": final_sold_raw,
            "final_projected_sold": final_projected_sold,
            "post_snapshot_pickup": max(0.0, final_projected_sold - reserved),
        }
        matched.append(item)
        bucket = per_day.setdefault(day, {
            "snapshot_revenue": 0.0,
            "final_revenue": 0.0,
            "projected_reserved": 0.0,
            "final_projected_sold": 0.0,
            "matched": 0,
        })
        bucket["snapshot_revenue"] += snapshot_revenue
        bucket["final_revenue"] += final_revenue
        bucket["projected_reserved"] += projected_reserved
        bucket["final_projected_sold"] += final_projected_sold
        bucket["matched"] += 1

    if not matched:
        return None

    snapshot_revenue = sum(item["snapshot_revenue"] for item in matched)
    final_revenue = sum(item["final_revenue"] for item in matched)
    reserved_total = sum(item["reserved"] for item in matched)
    final_sold_raw_total = sum(item["final_sold_raw"] for item in matched)
    projected_reserved_total = sum(item["projected_reserved"] for item in matched)
    final_projected_total = sum(item["final_projected_sold"] for item in matched)
    pickup_total = max(0.0, final_projected_total - reserved_total)
    raw_seat_scale = (
        final_projected_total / projected_reserved_total
        if projected_reserved_total > 0 else 1.0
    )
    raw_revenue_scale = final_revenue / snapshot_revenue if snapshot_revenue > 0 else 1.0
    anchors = []
    for day, bucket in sorted(per_day.items()):
        day_snapshot_revenue = bucket["snapshot_revenue"]
        if day_snapshot_revenue <= 0:
            continue
        candidates = max(1, snapshot_candidate_counts.get(day, bucket["matched"]))
        weight = _clamp(bucket["matched"] / candidates, 0.0, 1.0)
        # The pickup layer estimates seat growth after the snapshot. Ticket
        # price and national box-office conversion are calibrated separately.
        day_raw_scale = (
            bucket["final_projected_sold"] / bucket["projected_reserved"]
            if bucket["projected_reserved"] > 0 else raw_seat_scale
        )
        anchors.append({
            "day": day,
            "scale": _clamp(
                day_raw_scale,
                SNAPSHOT_SAME_WEEK_SCALE_MIN,
                SNAPSHOT_SAME_WEEK_SCALE_MAX,
            ),
            "raw_scale": day_raw_scale,
            "weight": weight,
            "matched_showtimes": bucket["matched"],
        })

    return {
        "n_matched_showtimes": len(matched),
        "reserved_seats_at_snapshot": int(round(reserved_total)),
        "projected_reserved_seats": round(projected_reserved_total, 2),
        "final_sold_seats": int(round(final_sold_raw_total)),
        "final_projected_sold_seats": round(final_projected_total, 2),
        "post_snapshot_pickup_seats": int(round(pickup_total)),
        "post_snapshot_pickup_share": (
            pickup_total / final_projected_total if final_projected_total > 0 else 0.0
        ),
        "raw_projected_revenue_scale": raw_seat_scale,
        "raw_revenue_scale": raw_revenue_scale,
        "projected_revenue_scale": _clamp(
            raw_seat_scale,
            SNAPSHOT_SAME_WEEK_SCALE_MIN,
            SNAPSHOT_SAME_WEEK_SCALE_MAX,
        ),
        "reservation_pickup_multiplier": (
            final_projected_total / reserved_total if reserved_total > 0 else None
        ),
        "snapshot_projected_revenue": snapshot_revenue,
        "final_seat_revenue": final_revenue,
        "anchors": anchors,
    }


def snapshot_day_similarity(anchor_day, target_day):
    """How transferable one same-week pickup anchor is to another day."""
    anchor = anchor_day if anchor_day in OPENING_WEEKEND_DAYS else None
    target = target_day if target_day in OPENING_WEEKEND_DAYS else None
    if not anchor or not target:
        return 0.0
    if anchor == target:
        return 1.0
    if anchor == "Thursday":
        return {
            "Friday": 0.45,
            "Saturday": 0.08,
            "Sunday": 0.05,
        }.get(target, 0.0)
    if target == "Thursday":
        return {
            "Friday": 0.35,
            "Saturday": 0.20,
            "Sunday": 0.15,
        }.get(anchor, 0.0)
    pair = frozenset((anchor, target))
    if pair == frozenset(("Friday", "Saturday")):
        return 0.90
    if pair == frozenset(("Saturday", "Sunday")):
        return 0.85
    if pair == frozenset(("Friday", "Sunday")):
        return 0.75
    return 0.35


def snapshot_pickup_scale_for_day(day_name, anchors, fallback_scale=1.0):
    """Day-aware pickup scale for future snapshot rows."""
    weighted = []
    for anchor in anchors or []:
        scale = _positive_float(anchor.get("scale"))
        if not scale:
            continue
        similarity = snapshot_day_similarity(anchor.get("day"), day_name)
        if similarity <= 0:
            continue
        weight = (_positive_float(anchor.get("weight")) or 1.0) * similarity
        if weight > 0:
            weighted.append((scale, weight))
    if not weighted:
        return _clamp(
            _positive_float(fallback_scale) or 1.0,
            SNAPSHOT_SAME_WEEK_SCALE_MIN,
            SNAPSHOT_SAME_WEEK_SCALE_MAX,
        )
    total = sum(weight for _, weight in weighted)
    scale = sum(scale * weight for scale, weight in weighted) / total
    return _clamp(scale, SNAPSHOT_SAME_WEEK_SCALE_MIN, SNAPSHOT_SAME_WEEK_SCALE_MAX)


def measured_snapshot_sample_expansion(regular_seat_data, snapshot_data):
    """Measure the snapshot lane's subset->full-fleet expansion from OBSERVED days.

    The snapshot lane deliberately visits a strategic ~200-theatre subset while
    the seat lane visits the full ~425. The old normalization extrapolated the
    subset LINEARLY (425/200 = x2.125), assuming subset theatres are average-
    sized — but a strategic subset skews big. On observed seat days both lanes
    exist, so the film's TRUE factor is measurable: total seats sold across all
    theatres / seats sold within the snapshot subset. The Odyssey (2026-07-17):
    measured 1.48/1.57/1.57 across Thu/Fri/Sat vs the x2.125 applied — a +35%
    inflation on every snapshot-day estimate. Returns (factor, subset_size) or
    (None, 0) when unmeasurable (no observed-day overlap). Leak-free: uses only
    post-show data from already-observed days.
    """
    subset = {
        (row.get("theatre_name") or "").strip()
        for rows in (snapshot_data or {}).values()
        for row in rows
        if (row.get("theatre_name") or "").strip()
    }
    if not subset:
        return None, 0
    factors = []
    for date_str, rows in (regular_seat_data or {}).items():
        tot = sub = 0
        for row in rows:
            try:
                sold = int(float(row.get("seats_sold", 0) or 0))
            except (TypeError, ValueError):
                continue
            tot += sold
            if (row.get("theatre_name") or "").strip() in subset:
                sub += sold
        if sub > 0 and tot >= sub:
            factors.append(tot / sub)
    if not factors:
        return None, len(subset)
    return statistics.median(factors), len(subset)


THEATRE_WEIGHTING_APPLY = False  # research: improved subset estimates, not final forecasts


def estimate_snapshot_day(rows, date_str, cal, expected_amc_theatres,
                          expected_timezone_counts=None,
                          theatre_timezone_map=None,
                          national_theatre_count=None,
                          sample_norm_override=None,
                          share_override=None):
    """Estimate one future day from pre-reservation snapshots only."""
    day_name = _snapshot_day_name(date_str, rows)
    latest_rows = _latest_snapshot_showtime_rows(latest_snapshot_window_rows(rows))
    lead_window_rows = [
        row for row in latest_rows
        if snapshot_within_remaining_weekend_window(row)
    ]
    lead_window_ignored = len(latest_rows) - len(lead_window_rows)
    latest_rows = lead_window_rows
    per_showtime_results = []
    captured_by_theatre = {}
    no_data_count = 0
    for row in latest_rows:
        result = estimate_snapshot_showtime_revenue(row)
        if not result:
            no_data_count += 1
            continue
        per_showtime_results.append(result)
        captured_by_theatre.setdefault(result["theatre_name"], []).append(result)

    if not per_showtime_results:
        return None

    theatre_results = []
    showings_by_theatre = {}
    for t_name, captured_rows in captured_by_theatre.items():
        revenue, n_showings = bridge_theatre_day(captured_rows)
        theatre_results.append({
            "revenue": revenue,
            "theatre_name": t_name,
            "n_snapshot_showings": n_showings,
        })
        showings_by_theatre[t_name] = n_showings

    sampled_amc_total, amc_stats = sum_amc_theatres(theatre_results)
    n_amc_theatres = amc_stats.get("n_theatres", 0)
    tz_profile = timezone_coverage_profile(
        latest_rows,
        expected_timezone_counts=expected_timezone_counts,
        theatre_timezone_map=theatre_timezone_map,
    )
    theatre_profile = None
    if THEATRE_WEIGHTING_APPLY and not (sample_norm_override and sample_norm_override[0]):
        theatre_profile = theatre_weights.expansion(
            captured_by_theatre, theatre_timezone_map or {}, expected_amc_theatres,
            date_str, os.path.join(DATA_DIR, "theatre-revenue-profiles.json"))
    if sample_norm_override and sample_norm_override[0]:
        # Same-film measured subset->fleet factor (see
        # measured_snapshot_sample_expansion), composed with a completeness
        # term when this day's window captured only part of the subset.
        measured_factor, subset_size = sample_norm_override
        completeness = (
            max(1.0, subset_size / n_amc_theatres)
            if n_amc_theatres and subset_size else 1.0
        )
        sample_norm_factor = measured_factor * completeness
        amc_total = sampled_amc_total * sample_norm_factor
    elif theatre_profile:
        factor, _support = theatre_profile
        sample_norm_factor = 1.0 + (factor - 1.0) * tz_profile["coverage_factor"]
        amc_total = sampled_amc_total * sample_norm_factor
    else:
        amc_total, sample_norm_factor = normalize_amc_sample(
            sampled_amc_total,
            n_amc_theatres,
            expected_amc_theatres,
            representativeness=tz_profile["coverage_factor"],
        )
    coverage_ratio = (
        min(1.0, n_amc_theatres / expected_amc_theatres)
        if expected_amc_theatres else None
    )
    strategic_expected_theatres = snapshot_strategic_expected_theatres(
        expected_amc_theatres
    )
    strategic_coverage_ratio = (
        min(1.0, n_amc_theatres / strategic_expected_theatres)
        if strategic_expected_theatres else coverage_ratio
    )
    effective_coverage_ratio = coverage_ratio
    if coverage_ratio is not None and tz_profile["missing_timezones"]:
        effective_coverage_ratio = coverage_ratio * tz_profile["coverage_factor"]
    effective_strategic_coverage_ratio = strategic_coverage_ratio
    if strategic_coverage_ratio is not None and tz_profile["missing_timezones"]:
        effective_strategic_coverage_ratio = (
            strategic_coverage_ratio * tz_profile["coverage_factor"]
        )

    domestic_mid, domestic_low, domestic_high = amc_to_domestic(
        amc_total,
        cal,
        share_override=share_override,
    )
    pre_footprint_mid = domestic_mid
    pre_footprint_low = domestic_low
    pre_footprint_high = domestic_high
    footprint_factor = national_release_footprint_factor(national_theatre_count)
    if national_theatre_count:
        domestic_mid *= footprint_factor
        domestic_low *= footprint_factor
        domestic_high *= footprint_factor

    lead_minutes = [
        result.get("minutes_until_showtime")
        for result in per_showtime_results
        if result.get("minutes_until_showtime") is not None
    ]
    median_lead_minutes = statistics.median(lead_minutes) if lead_minutes else None
    lead_bucket = snapshot_lead_bucket(median_lead_minutes)
    snapshot_day_scale = get_snapshot_to_day_scale(cal, day_name)
    snapshot_lead_scale = get_snapshot_lead_scale(cal, lead_bucket)
    snapshot_scale = get_snapshot_to_day_scale(cal, day_name, lead_bucket)
    avg_showings = (
        sum(showings_by_theatre.values()) / len(showings_by_theatre)
        if showings_by_theatre else 0
    )
    return {
        "date": date_str,
        "day": day_name,
        "source": "pre-reservation-snapshot",
        "amc_total": amc_total,
        "sampled_amc_total": sampled_amc_total,
        "sample_normalization_factor": sample_norm_factor,
        "sample_normalization_source": ("same_film" if sample_norm_override and sample_norm_override[0]
                                        else "historical_theatre_weights" if theatre_profile else "theatre_count"),
        "theatre_profile_training_films": theatre_profile[1] if theatre_profile else 0,
        "raw_domestic_mid": domestic_mid,
        "raw_domestic_low": domestic_low,
        "raw_domestic_high": domestic_high,
        "pre_footprint_domestic_mid": pre_footprint_mid,
        "pre_footprint_domestic_low": pre_footprint_low,
        "pre_footprint_domestic_high": pre_footprint_high,
        "domestic_mid": domestic_mid * snapshot_scale,
        "domestic_low": domestic_low * snapshot_scale,
        "domestic_high": domestic_high * snapshot_scale,
        "national_footprint_factor": footprint_factor,
        "amc_market_share_used": (
            share_override if share_override else calibrated_amc_market_share(cal)
        ),
        "amc_market_share_source": (
            "same_week_actual_anchor" if share_override else "calibration"
        ),
        "snapshot_scale": snapshot_scale,
        "snapshot_day_scale": snapshot_day_scale,
        "snapshot_lead_scale": snapshot_lead_scale,
        "lead_bucket": lead_bucket,
        "median_minutes_until_showtime": median_lead_minutes,
        "n_theatres": n_amc_theatres,
        "expected_theatres": expected_amc_theatres,
        "coverage_ratio": coverage_ratio,
        "effective_coverage_ratio": effective_coverage_ratio,
        "strategic_expected_theatres": strategic_expected_theatres,
        "strategic_coverage_ratio": strategic_coverage_ratio,
        "effective_strategic_coverage_ratio": effective_strategic_coverage_ratio,
        "observed_timezones": tz_profile["observed_timezones"],
        "expected_timezones": tz_profile["expected_timezones"],
        "missing_timezones": tz_profile["missing_timezones"],
        "timezone_coverage_factor": tz_profile["coverage_factor"],
        "n_no_data": no_data_count,
        "n_lead_window_ignored": lead_window_ignored,
        "avg_showings_per_cinema": round(avg_showings, 1),
        "theatre_results": theatre_results,
    }


def same_week_snapshot_scale(snapshot_details, regular_daily_details):
    """Calibrate pre-reservation snapshots to same-week observed seat days."""
    anchors = []
    for day_name, details in snapshot_details.items():
        regular = regular_daily_details.get(day_name)
        if not regular:
            continue
        if regular_day_needs_snapshot_support(day_name, regular):
            continue
        snapshot_mid = _positive_float(details.get("domestic_mid"))
        regular_mid = _positive_float(regular.get("domestic_mid"))
        if not snapshot_mid or not regular_mid:
            continue
        coverage = _coverage_value(
            details.get("effective_coverage_ratio", details.get("coverage_ratio")),
            default=0.0,
        )
        if coverage <= 0:
            continue
        raw_ratio = regular_mid / snapshot_mid
        ratio = _clamp(
            raw_ratio,
            SNAPSHOT_SAME_WEEK_SCALE_MIN,
            SNAPSHOT_SAME_WEEK_SCALE_MAX,
        )
        anchors.append({
            "day": day_name,
            "scale": ratio,
            "raw_scale": raw_ratio,
            "weight": coverage,
            "snapshot_mid": snapshot_mid,
            "regular_mid": regular_mid,
        })

    if not anchors:
        return 1.0, []

    total_weight = sum(anchor["weight"] for anchor in anchors)
    if total_weight <= 0:
        return 1.0, []
    scale = sum(anchor["scale"] * anchor["weight"] for anchor in anchors) / total_weight
    return scale, anchors


def snapshot_same_week_support_floor(same_week_anchors):
    """Same-week actual days make snapshot calibration materially more trusted."""
    anchors_by_day = {}
    for anchor in same_week_anchors or []:
        day = anchor.get("day")
        if day not in OPENING_WEEKEND_DAYS:
            continue
        anchors_by_day[day] = max(
            anchors_by_day.get(day, 0.0),
            _coverage_value(anchor.get("weight"), default=0.0),
        )
    anchor_days = set(anchors_by_day)
    anchor_weight = sum(anchors_by_day.values())
    if len(anchor_days) >= 2:
        confidence = _clamp(anchor_weight / 0.45, 0.0, 1.0)
        return SNAPSHOT_ONE_ANCHOR_SUPPORT_FLOOR + (
            (SNAPSHOT_TWO_ANCHOR_SUPPORT_FLOOR - SNAPSHOT_ONE_ANCHOR_SUPPORT_FLOOR)
            * confidence
        )
    if len(anchor_days) == 1:
        confidence = _clamp(anchor_weight / 0.25, 0.0, 1.0)
        return SNAPSHOT_ONE_ANCHOR_SUPPORT_FLOOR * confidence
    return 0.0


def snapshot_layer_model_weight(snapshot_coverage, snapshot_missing_share,
                                snapshot_support_factor, same_week_anchors):
    """Blend weight for snapshot future-day demand.

    Snapshot runs intentionally sample a smaller high-signal theatre set, so
    linear theatre coverage understates their value. Use sqrt coverage and
    same-week actual anchors to make calibrated future-day snapshots matter.
    """
    coverage = _coverage_value(snapshot_coverage, default=0.0)
    coverage_signal = sqrt(coverage) if coverage > 0 else 0.0
    missing_share = _clamp(snapshot_missing_share, 0.0, 1.0)
    missing_signal = SNAPSHOT_MISSING_SHARE_SIGNAL_FLOOR + (
        (1.0 - SNAPSHOT_MISSING_SHARE_SIGNAL_FLOOR) * missing_share
    )
    same_week_floor = snapshot_same_week_support_floor(same_week_anchors)
    support_signal = max(
        _clamp(snapshot_support_factor, 0.0, 1.0),
        same_week_floor,
    )
    weight = (
        SNAPSHOT_LAYER_MAX_WEIGHT
        * coverage_signal
        * missing_signal
        * support_signal
    )
    return {
        "weight": _clamp(weight, 0.0, SNAPSHOT_LAYER_MAX_WEIGHT),
        "coverage_signal": coverage_signal,
        "missing_share_signal": missing_signal,
        "support_signal": support_signal,
        "same_week_support_floor": same_week_floor,
    }


def apply_same_week_snapshot_scale(details, scale):
    if not details or abs(scale - 1.0) < 1e-9:
        return details
    adjusted = dict(details)
    adjusted["same_week_snapshot_scale"] = scale
    for key in ("domestic_mid", "domestic_low", "domestic_high"):
        adjusted[f"pre_same_week_{key}"] = adjusted.get(key)
        adjusted[key] = adjusted.get(key, 0) * scale
    return adjusted


def same_week_actual_snapshot_scale_for_day(day_name, regular_daily_details,
                                            audience_type=None):
    """Transfer reported-actual residuals into future snapshot demand.

    A real Thursday preview can prove the same movie is monetizing/behaving
    differently than the raw seat model expected. Snapshot rows for future days
    should inherit a bounded part of that residual after the conservative
    day-shape prior is applied, so the report is not silently washed out.
    """
    weighted = []
    for anchor_day, anchor in (regular_daily_details or {}).items():
        if not anchor or not anchor.get("actual_override"):
            continue
        raw_factor = _positive_float(anchor.get("seat_model_actual_scale"))
        if raw_factor is None:
            continue
        similarity = same_week_actual_seat_scale_similarity(
            anchor_day, day_name, audience_type
        )
        if similarity <= 0:
            continue
        coverage = _coverage_value(
            anchor.get("effective_coverage_ratio", anchor.get("coverage_ratio")),
            default=0.0,
        )
        if coverage <= 0:
            continue
        clamped_factor = _clamp(
            raw_factor,
            SNAPSHOT_ACTUAL_RESIDUAL_SCALE_MIN,
            SNAPSHOT_ACTUAL_RESIDUAL_SCALE_MAX,
        )
        factor = 1.0 + ((clamped_factor - 1.0) * similarity)
        weight = _clamp(
            similarity * coverage,
            0.0,
            SNAPSHOT_ACTUAL_RESIDUAL_MAX_WEIGHT,
        )
        if weight <= 0 or abs(factor - 1.0) < 0.001:
            continue
        weighted.append({
            "day": anchor_day,
            "factor": factor,
            "weight": weight,
            "raw_factor": raw_factor,
            "clamped_factor": clamped_factor,
            "coverage_ratio": coverage,
            "actual_override_m": anchor.get("actual_override_m"),
            "source": anchor.get("actual_override_source", anchor.get("source")),
            "status": anchor.get("actual_override_status"),
        })

    if not weighted:
        return None
    total_weight = sum(anchor["weight"] for anchor in weighted)
    if total_weight <= 0:
        return None
    factor = (
        sum(anchor["factor"] * anchor["weight"] for anchor in weighted)
        / total_weight
    )
    # Sunday is hold-sensitive. A strong Thursday/Friday actual tells us the
    # movie broke out, but it does not prove the weekend tail will hold. Do not
    # carry positive early-week residuals into Sunday until Saturday actuals
    # confirm the hold; still allow negative residuals to reduce Sunday.
    if (
        day_name == "Sunday"
        and factor > 1.0
        and not any(anchor["day"] == "Saturday" for anchor in weighted)
    ):
        return None
    return {
        "factor": factor,
        "weight": _clamp(total_weight, 0.0, SNAPSHOT_ACTUAL_RESIDUAL_MAX_WEIGHT),
        "anchors": weighted,
        "anchor_days": [anchor["day"] for anchor in weighted],
    }


def apply_same_week_actual_snapshot_scale(details, scale_info):
    if not details or not scale_info:
        return details
    factor = _positive_float(scale_info.get("factor"))
    if factor is None or abs(factor - 1.0) < 0.001:
        return details
    adjusted = dict(details)
    adjusted["same_week_actual_snapshot_scale_factor"] = factor
    adjusted["same_week_actual_snapshot_scale_weight"] = scale_info.get("weight")
    adjusted["same_week_actual_snapshot_scale_anchor_day"] = (
        scale_info["anchor_days"][0]
        if len(scale_info.get("anchor_days", [])) == 1
        else ",".join(scale_info.get("anchor_days", []))
    )
    adjusted["same_week_actual_snapshot_scale_anchors"] = scale_info.get("anchors", [])
    for key in ("domestic_mid", "domestic_low", "domestic_high"):
        adjusted[f"pre_same_week_actual_snapshot_{key}"] = adjusted.get(key)
        adjusted[key] = adjusted.get(key, 0) * factor
    return adjusted


def regular_day_shape_priors(regular_daily_details, cal):
    """Daily priors implied by the observed seat days and learned day shape."""
    if not regular_daily_details:
        return {}
    day_weights = get_day_weights(cal)
    collected_sum = sum(
        _positive_float(details.get("domestic_mid")) or 0
        for details in regular_daily_details.values()
    )
    collected_share = sum(
        day_weights.get(day, 0)
        for day in regular_daily_details
    )
    if collected_sum <= 0 or collected_share <= 0:
        return {}
    weekend_mid = collected_sum / collected_share
    return {
        day: weekend_mid * weight
        for day, weight in day_weights.items()
        if weight > 0
    }


def apply_snapshot_day_shape_prior(details, day_shape_prior,
                                   support_factor=None):
    """Anchor partial pre-reservation reads to the seat-derived day shape."""
    prior_mid = _positive_float(day_shape_prior)
    if not details or not prior_mid:
        return details

    coverage = _coverage_value(
        details.get(
            "effective_strategic_coverage_ratio",
            details.get("effective_coverage_ratio", details.get("coverage_ratio")),
        ),
        default=0.0,
    )
    support = _coverage_value(
        support_factor
        if support_factor is not None
        else details.get("snapshot_calibration_support_factor"),
        default=0.50,
    )
    signal_weight = _clamp(
        sqrt(coverage) * SNAPSHOT_DAY_SHAPE_MAX_SIGNAL_WEIGHT * support,
        0.0,
        SNAPSHOT_DAY_SHAPE_MAX_SIGNAL_WEIGHT,
    )
    prior_weight = 1.0 - signal_weight
    if signal_weight >= 1.0:
        return details

    adjusted = dict(details)
    adjusted["day_shape_prior_domestic_mid"] = prior_mid
    adjusted["snapshot_day_shape_signal_weight"] = round(signal_weight, 4)
    adjusted["snapshot_day_shape_prior_weight"] = round(prior_weight, 4)

    prior_bounds = {
        "domestic_mid": prior_mid,
        "domestic_low": prior_mid * 0.85,
        "domestic_high": prior_mid * 1.15,
    }
    for key, prior_value in prior_bounds.items():
        adjusted[f"pre_day_shape_{key}"] = adjusted.get(key)
        adjusted[key] = (
            (adjusted.get(key, 0) * signal_weight) +
            (prior_value * prior_weight)
        )
    return adjusted


def snapshot_frontload_profile(snapshot_details, day_shape_priors,
                               support_factor=None):
    """Use the snapshot day mix to detect frontloaded/backloaded demand.

    The snapshot layer should not only say "there are seats reserved"; it should
    say where those reservations sit inside the weekend. A Friday-heavy mix is a
    frontload warning, while stronger Saturday/Sunday reservations should pull
    the missing-day priors away from a Friday-heavy shape.
    """
    candidate_days = [
        day for day in ("Friday", "Saturday", "Sunday")
        if day in snapshot_details and day in day_shape_priors
    ]
    snapshot_values = {}
    prior_values = {}
    coverage_values = {}
    for day in candidate_days:
        snapshot_mid = _positive_float(
            (snapshot_details.get(day) or {}).get("domestic_mid")
        )
        prior_mid = _positive_float(day_shape_priors.get(day))
        if not snapshot_mid or not prior_mid:
            continue
        snapshot_values[day] = snapshot_mid
        prior_values[day] = prior_mid
        coverage_values[day] = (
            (snapshot_details.get(day) or {}).get(
                "effective_strategic_coverage_ratio",
                (snapshot_details.get(day) or {}).get(
                    "effective_coverage_ratio",
                    (snapshot_details.get(day) or {}).get("coverage_ratio"),
                ),
            )
        )

    if len(snapshot_values) < 2:
        return {}

    snapshot_total = sum(snapshot_values.values())
    prior_total = sum(prior_values.values())
    if snapshot_total <= 0 or prior_total <= 0:
        return {}

    snapshot_shares = {
        day: value / snapshot_total
        for day, value in snapshot_values.items()
    }
    prior_shares = {
        day: value / prior_total
        for day, value in prior_values.items()
    }
    relative_demand = {
        day: (
            snapshot_shares[day] / prior_shares[day]
            if prior_shares.get(day) else 1.0
        )
        for day in snapshot_values
    }

    friday_snapshot_share = snapshot_shares.get("Friday")
    friday_prior_share = prior_shares.get("Friday")
    rest_days = [
        day for day in ("Saturday", "Sunday")
        if day in snapshot_shares and day in prior_shares
    ]
    if friday_snapshot_share is not None and friday_prior_share and rest_days:
        snapshot_rest_share = sum(snapshot_shares[day] for day in rest_days)
        prior_rest_share = sum(prior_shares[day] for day in rest_days)
        if snapshot_rest_share > 0 and prior_rest_share > 0:
            frontload_ratio = (
                (friday_snapshot_share / snapshot_rest_share)
                / (friday_prior_share / prior_rest_share)
            )
        else:
            frontload_ratio = 1.0
    else:
        frontload_ratio = 1.0

    if frontload_ratio >= 1.12:
        classification = "frontloaded"
    elif frontload_ratio <= 0.88:
        classification = "backloaded"
    else:
        classification = "neutral"

    avg_coverage = _coverage_average(coverage_values) or 0.0
    support = _coverage_value(support_factor, default=0.50)
    day_completeness = len(snapshot_values) / 3.0
    confidence = _clamp(
        sqrt(max(0.0, avg_coverage)) * support * day_completeness,
        0.0,
        1.0,
    )

    effective_confidence = (
        confidence if confidence >= SNAPSHOT_FRONTLOAD_MIN_CONFIDENCE else 0.0
    )
    raw_shift = min(1.0, abs(frontload_ratio - 1.0) / 0.75)
    adjustment_strength = (
        SNAPSHOT_FRONTLOAD_MAX_PRIOR_SHIFT
        * raw_shift
        * effective_confidence
    )
    multipliers = {}
    for day, relative in relative_demand.items():
        multipliers[day] = _clamp(
            1.0 + ((relative - 1.0) * adjustment_strength),
            1.0 - SNAPSHOT_FRONTLOAD_MAX_PRIOR_SHIFT,
            1.0 + SNAPSHOT_FRONTLOAD_MAX_PRIOR_SHIFT,
        )

    adjusted_priors = {
        day: prior_values[day] * multipliers.get(day, 1.0)
        for day in prior_values
    }
    adjusted_total = sum(adjusted_priors.values())
    if adjusted_total > 0:
        normalizer = prior_total / adjusted_total
        adjusted_priors = {
            day: value * normalizer
            for day, value in adjusted_priors.items()
        }

    return {
        "classification": classification,
        "confidence": round(confidence, 4),
        "frontload_ratio": round(frontload_ratio, 4),
        "snapshot_shares": {
            day: round(value, 4)
            for day, value in snapshot_shares.items()
        },
        "prior_shares": {
            day: round(value, 4)
            for day, value in prior_shares.items()
        },
        "relative_demand": {
            day: round(value, 4)
            for day, value in relative_demand.items()
        },
        "day_multipliers": {
            day: round(value, 4)
            for day, value in multipliers.items()
        },
        "adjusted_day_shape_priors": adjusted_priors,
        "average_coverage": round(avg_coverage, 4),
        "support_factor": round(support, 4),
    }


def build_snapshot_future_layer(snapshot_data, regular_daily_details, cal,
                                expected_amc_theatres, expected_timezone_counts=None,
                                theatre_timezone_map=None,
                                national_theatre_count=None,
                                regular_seat_data=None,
                                amc_share_anchor=None,
                                amc_share_anchors=None,
                                amc_share_override=None,
                                audience_type=None):
    """Use snapshots only for opening-weekend days without seat-count actuals."""
    if not snapshot_data:
        return None

    all_snapshot_details = {}
    ignored_days = []
    share_anchor_inputs = (
        amc_share_anchors
        if amc_share_anchors is not None
        else ([amc_share_anchor] if isinstance(amc_share_anchor, dict) else [])
    )
    share_anchor_summary = same_week_amc_share_anchor_for_day(share_anchor_inputs)
    # ERA-SCOPED: the measured normalization applies from 2026-07-17 onward.
    # Pre-fix weekends' FROZEN calibrations were fitted against the legacy
    # linear normalization — replaying them with the corrected factor breaks
    # that calibrated equilibrium (backtest gate: snapshot MAE 19.1% -> 35.2%).
    # Future weekends' calibrations fit against the measured factor natively.
    _snapshot_dates = sorted(d for d in (snapshot_data or {}) if d)
    _measured_era = bool(_snapshot_dates) and _snapshot_dates[0] >= SNAPSHOT_MEASURED_NORM_FROM
    sample_norm_expansion = (
        measured_snapshot_sample_expansion(regular_seat_data, snapshot_data)
        if _measured_era else (None, 0)
    )
    for date_str, rows in sorted(snapshot_data.items()):
        if not rows:
            continue
        day_name = _snapshot_day_name(date_str, rows)
        if day_name not in OPENING_WEEKEND_DAYS:
            continue
        share_anchor_for_day = same_week_amc_share_anchor_for_day(
            share_anchor_inputs,
            target_day=day_name,
        )
        share_override = (
            share_anchor_for_day.get("blended_share")
            if share_anchor_for_day else amc_share_override
        )
        details = estimate_snapshot_day(
            rows,
            date_str,
            cal,
            expected_amc_theatres,
            expected_timezone_counts=expected_timezone_counts,
            theatre_timezone_map=theatre_timezone_map,
            national_theatre_count=national_theatre_count,
            share_override=share_override,
            sample_norm_override=sample_norm_expansion,
        )
        if details:
            if share_anchor_for_day:
                details["amc_market_share_anchor"] = share_anchor_for_day
            all_snapshot_details[day_name] = details

    aggregate_same_week_scale, aggregate_same_week_anchors = same_week_snapshot_scale(
        all_snapshot_details,
        regular_daily_details,
    )
    pickup_profile = snapshot_pickup_profile(
        [
            row
            for rows in snapshot_data.values()
            for row in rows
        ],
        [
            row
            for rows in (regular_seat_data or {}).values()
            for row in rows
        ],
        cal,
    )
    if pickup_profile and pickup_profile.get("n_matched_showtimes", 0) > 0:
        # COMPOSE the two same-film calibrations — they measure DIFFERENT error
        # components and are complements, not substitutes:
        #   * pickup anchors (matched showtimes) calibrate reserved->final
        #     projection, but both sides live inside the snapshot subset, so
        #     fleet-extrapolation level errors CANCEL and go unseen;
        #   * aggregate anchors (snapshot-day vs seat-day estimate) cross the
        #     subset boundary and catch exactly that level bias (The Odyssey
        #     2026-07-19: pickup said x0.98 while aggregate read x0.71-0.77 on
        #     observed days — the legacy x2.125 subset inflation — and the old
        #     either/or logic threw the aggregate away).
        same_week_anchors = pickup_profile.get("anchors", [])
        pickup_overall = pickup_profile["projected_revenue_scale"]
        # The aggregate anchor (snapshot-day vs OBSERVED seat-day estimate)
        # contains BOTH error components — projection AND fleet-extrapolation
        # level — while pickup anchors measure projection only (both sides live
        # inside the snapshot subset, so level errors cancel). Multiplying them
        # would double-count projection; the consistent decomposition is LEVEL
        # from the aggregate, DAY-SHAPE from pickup:
        #   day_scale = pickup_day x (aggregate / pickup_overall)
        # With no aggregate anchors this reduces exactly to the old
        # pickup-only behavior.
        if aggregate_same_week_anchors:
            level_adjust = aggregate_same_week_scale / max(pickup_overall, 1e-9)
            same_week_scale_source = "matched_showtime_pickup x aggregate_level"
        else:
            level_adjust = 1.0
            same_week_scale_source = "matched_showtime_pickup"
        same_week_scale = _clamp(
            pickup_overall * level_adjust,
            SNAPSHOT_SAME_WEEK_SCALE_MIN,
            SNAPSHOT_SAME_WEEK_SCALE_MAX,
        )
        same_week_day_scales = {
            day: _clamp(
                snapshot_pickup_scale_for_day(
                    day,
                    same_week_anchors,
                    fallback_scale=pickup_overall,
                ) * level_adjust,
                SNAPSHOT_SAME_WEEK_SCALE_MIN,
                SNAPSHOT_SAME_WEEK_SCALE_MAX,
            )
            for day in all_snapshot_details
        }
    else:
        same_week_scale = aggregate_same_week_scale
        same_week_anchors = aggregate_same_week_anchors
        same_week_scale_source = "aggregate_day_estimate"
        same_week_day_scales = {
            day: same_week_scale
            for day in all_snapshot_details
        }

    day_shape_priors = regular_day_shape_priors(regular_daily_details, cal)
    same_week_support_floor = snapshot_same_week_support_floor(same_week_anchors)
    pending_snapshot_details = {}
    for day_name, details in all_snapshot_details.items():
        regular_details = regular_daily_details.get(day_name)
        supports_partial_regular_day = regular_day_needs_snapshot_support(
            day_name,
            regular_details,
        )
        if regular_details and not supports_partial_regular_day:
            ignored_days.append(day_name)
            continue
        day_same_week_scale = same_week_day_scales.get(day_name, same_week_scale)
        scaled_details = apply_same_week_snapshot_scale(
            details,
            day_same_week_scale,
        )
        actual_scale_info = same_week_actual_snapshot_scale_for_day(
            day_name,
            regular_daily_details,
            audience_type,
        )
        support_info = snapshot_calibration_support_factor(
            cal,
            day_name,
            scaled_details.get("lead_bucket"),
        )
        shape_support = max(
            support_info["factor"],
            same_week_support_floor,
        )
        scaled_details = dict(scaled_details)
        scaled_details["same_week_snapshot_day_scale"] = round(day_same_week_scale, 4)
        pending_snapshot_details[day_name] = {
            "scaled_details": scaled_details,
            "regular_details": regular_details,
            "supports_partial_regular_day": supports_partial_regular_day,
            "shape_support": shape_support,
            "support_info": support_info,
            "actual_scale_info": actual_scale_info,
        }

    profile_support_values = []
    day_weights = get_day_weights(cal)
    for day_name, pending in pending_snapshot_details.items():
        weight = _positive_float(day_weights.get(day_name)) or 0.0
        profile_support_values.append((pending["shape_support"], weight))
    positive_profile_support = [
        (factor, weight)
        for factor, weight in profile_support_values
        if factor is not None and weight > 0
    ]
    if positive_profile_support:
        profile_support_factor = (
            sum(factor * weight for factor, weight in positive_profile_support)
            / sum(weight for _, weight in positive_profile_support)
        )
    elif profile_support_values:
        profile_support_factor = (
            sum(factor for factor, _ in profile_support_values if factor is not None)
            / len(profile_support_values)
        )
    else:
        profile_support_factor = same_week_support_floor or 0.0

    frontload_profile = snapshot_frontload_profile(
        {
            day: pending["scaled_details"]
            for day, pending in pending_snapshot_details.items()
        },
        day_shape_priors,
        support_factor=profile_support_factor,
    )
    adjusted_day_shape_priors = (
        frontload_profile.get("adjusted_day_shape_priors")
        if frontload_profile else {}
    )

    snapshot_details = {}
    for day_name, pending in pending_snapshot_details.items():
        scaled_details = pending["scaled_details"]
        regular_details = pending["regular_details"]
        supports_partial_regular_day = pending["supports_partial_regular_day"]
        shape_support = pending["shape_support"]
        support_info = pending["support_info"]
        actual_scale_info = pending.get("actual_scale_info")
        day_shape_prior = adjusted_day_shape_priors.get(
            day_name,
            day_shape_priors.get(day_name),
        )
        adjusted_details = apply_snapshot_day_shape_prior(
            scaled_details,
            day_shape_prior,
            support_factor=shape_support,
        )
        adjusted_details = apply_same_week_actual_snapshot_scale(
            adjusted_details,
            actual_scale_info,
        )
        adjusted_details = dict(adjusted_details)
        adjusted_details["snapshot_day_shape_support_factor"] = round(shape_support, 4)
        original_prior = _positive_float(day_shape_priors.get(day_name))
        adjusted_prior = _positive_float(day_shape_prior)
        if original_prior and adjusted_prior:
            adjusted_details["snapshot_frontload_prior_multiplier"] = round(
                adjusted_prior / original_prior,
                4,
            )
            adjusted_details["snapshot_frontload_classification"] = (
                frontload_profile.get("classification")
                if frontload_profile else "neutral"
            )
            adjusted_details["snapshot_frontload_confidence"] = (
                frontload_profile.get("confidence")
                if frontload_profile else 0.0
            )
        if supports_partial_regular_day:
            adjusted_details["supports_partial_regular_day"] = True
            adjusted_details["regular_daypart_coverage_factor"] = round(
                _coverage_value(
                    regular_details.get("daypart_coverage_factor"),
                    default=1.0,
                ),
                4,
            )
        adjusted_details["snapshot_calibration_support_factor"] = support_info["factor"]
        adjusted_details["snapshot_day_calibration_support"] = support_info["day_support"]
        adjusted_details["snapshot_day_calibration_n"] = support_info["day_n"]
        adjusted_details["snapshot_lead_calibration_support"] = support_info["lead_support"]
        adjusted_details["snapshot_lead_calibration_n"] = support_info["lead_n"]
        snapshot_details[day_name] = adjusted_details

    if not snapshot_details:
        return {
            "snapshot_daily_details": {},
            "snapshot_all_daily_details": all_snapshot_details,
            "snapshot_ignored_days": sorted(set(ignored_days)),
            "snapshot_same_week_scale": round(same_week_scale, 4),
            "snapshot_same_week_anchors": same_week_anchors,
            "snapshot_same_week_day_scales": {
                day: round(scale, 4)
                for day, scale in same_week_day_scales.items()
            },
            "snapshot_same_week_scale_source": same_week_scale_source,
            "snapshot_pickup_profile": pickup_profile or {},
            "snapshot_amc_market_share_anchor": share_anchor_summary or {},
            "snapshot_frontload_profile": frontload_profile or {},
        }

    scale_weight_values = [
        (
            details.get("same_week_snapshot_day_scale", same_week_scale),
            _positive_float(day_weights.get(day)) or 0.0,
        )
        for day, details in snapshot_details.items()
    ]
    positive_scale_weights = [
        (scale, weight) for scale, weight in scale_weight_values
        if weight > 0 and scale
    ]
    if positive_scale_weights:
        same_week_scale = (
            sum(scale * weight for scale, weight in positive_scale_weights)
            / sum(weight for _, weight in positive_scale_weights)
        )
    combined_days = {}
    coverage = {}
    for day, details in regular_daily_details.items():
        combined_days[day] = details.get("domestic_mid", 0)
        if details.get("coverage_ratio") is not None:
            coverage[day] = details.get(
                "effective_coverage_ratio",
                details["coverage_ratio"],
            )
    for day, details in snapshot_details.items():
        combined_days[day] = details.get("domestic_mid", 0)
        if details.get("coverage_ratio") is not None:
            coverage[day] = details.get(
                "effective_coverage_ratio",
                details["coverage_ratio"],
            )

    collected_sum = sum(combined_days.values())
    collected_share = sum(day_weights.get(day, 0) for day in combined_days)
    if collected_share >= 0.99:
        mid = collected_sum
    elif collected_share > 0:
        mid = collected_sum / collected_share
    else:
        mid = collected_sum

    n_days = len(combined_days)
    avg_coverage = _coverage_average(coverage)
    low_factor, high_factor = confidence_interval_factors(
        n_days,
        coverage_ratio=avg_coverage,
    )
    snapshot_missing_share = sum(day_weights.get(day, 0) for day in snapshot_details)
    snapshot_coverage = _coverage_average({
        day: details.get("effective_coverage_ratio", details.get("coverage_ratio"))
        for day, details in snapshot_details.items()
    })
    snapshot_model_coverage = _coverage_average({
        day: details.get(
            "effective_strategic_coverage_ratio",
            details.get("effective_coverage_ratio", details.get("coverage_ratio")),
        )
        for day, details in snapshot_details.items()
    })
    support_values = []
    for day, details in snapshot_details.items():
        support_factor = _positive_float(
            details.get("snapshot_calibration_support_factor")
        )
        if support_factor is None:
            continue
        weight = _positive_float(day_weights.get(day)) or 0.0
        support_values.append((support_factor, weight))
    positive_weight_values = [
        (factor, weight) for factor, weight in support_values if weight > 0
    ]
    if positive_weight_values:
        support_weighted_total = sum(
            factor * weight for factor, weight in positive_weight_values
        )
        support_weight_total = sum(weight for _, weight in positive_weight_values)
        snapshot_support_factor = support_weighted_total / support_weight_total
    elif support_values:
        snapshot_support_factor = (
            sum(factor for factor, _ in support_values) / len(support_values)
        )
    else:
        snapshot_support_factor = 1.0
    weight_info = snapshot_layer_model_weight(
        snapshot_model_coverage,
        snapshot_missing_share,
        snapshot_support_factor,
        same_week_anchors,
    )
    model_weight = weight_info["weight"]

    return {
        "snapshot_daily_details": snapshot_details,
        "snapshot_all_daily_details": all_snapshot_details,
        "snapshot_ignored_days": sorted(set(ignored_days)),
        "snapshot_mid_m": mid / 1_000_000,
        "snapshot_low_m": (mid * low_factor) / 1_000_000,
        "snapshot_high_m": (mid * high_factor) / 1_000_000,
        "snapshot_model_weight": round(_clamp(model_weight, 0.0, SNAPSHOT_LAYER_MAX_WEIGHT), 4),
        "snapshot_weight_coverage_signal": round(weight_info["coverage_signal"], 4),
        "snapshot_weight_missing_share_signal": round(weight_info["missing_share_signal"], 4),
        "snapshot_weight_support_signal": round(weight_info["support_signal"], 4),
        "snapshot_same_week_support_floor": round(weight_info["same_week_support_floor"], 4),
        "snapshot_calibration_support_factor": round(snapshot_support_factor, 4),
        "snapshot_coverage_ratio": round(snapshot_coverage, 3) if snapshot_coverage is not None else None,
        "snapshot_model_coverage_ratio": (
            round(snapshot_model_coverage, 3)
            if snapshot_model_coverage is not None else None
        ),
        "snapshot_days": sorted(snapshot_details),
        "snapshot_same_week_scale": round(same_week_scale, 4),
        "snapshot_same_week_anchors": same_week_anchors,
        "snapshot_same_week_day_scales": {
            day: round(scale, 4)
            for day, scale in same_week_day_scales.items()
        },
        "snapshot_same_week_scale_source": same_week_scale_source,
        "snapshot_pickup_profile": pickup_profile or {},
        "snapshot_amc_market_share_anchor": share_anchor_summary or {},
        "snapshot_frontload_profile": frontload_profile or {},
    }


# ── Stage E: Polymarket Expected Value ───────────────────────────────────────

def extract_bracket_range(question):
    """Parse dollar ranges from Polymarket bracket questions."""
    q = question.lower()

    # Match "$100M" or "$100 million" patterns
    amounts = re.findall(r'\$(\d+(?:\.\d+)?)\s*[Mm]', question)
    if not amounts:
        # Try without M suffix (some use "million")
        amounts = re.findall(r'\$(\d+(?:\.\d+)?)\s*(?:million|mil)', q)
    if not amounts:
        # Try bare numbers after $
        amounts = re.findall(r'\$(\d+(?:\.\d+)?)', question)
        # Filter to likely millions (> 10)
        amounts = [a for a in amounts if float(a) >= 10]
    if not amounts:
        # Polymarket often writes brackets as "between 75m and 80m" without "$".
        amounts = re.findall(r'(?<![\w.])(\d+(?:\.\d+)?)\s*(?:m|million|mil)\b', q)
        amounts = [a for a in amounts if float(a) >= 10]

    if len(amounts) >= 2:
        return float(amounts[0]), float(amounts[1])
    elif len(amounts) == 1:
        val = float(amounts[0])
        if any(w in q for w in ["over", "above", "more than", "higher than", "greater than", "exceed"]):
            return val, val + 30
        elif any(w in q for w in ["under", "below", "less than", "lower than"]):
            return max(0, val - 30), val
        else:
            return max(0, val - 10), val + 10
    return None, None


def polymarket_expected_value(markets_for_movie):
    """Stage E: compute expected value from Polymarket bracket markets."""
    brackets = []
    total_volume = 0

    for mkt in markets_for_movie:
        question = mkt.get("market_question", "") or mkt.get("question", "")
        prices_raw = mkt.get("outcome_prices", "")
        vol = float(mkt.get("total_volume", 0) or mkt.get("volume", 0) or 0)

        low, high = extract_bracket_range(question)
        if low is None:
            continue

        # Parse probability
        try:
            if prices_raw.startswith("["):
                prices = json.loads(prices_raw)
                p_yes = _clamp(float(prices[0]), 0.0, 1.0)
            else:
                p_yes = _clamp(float(prices_raw), 0.0, 1.0) if prices_raw else 0
        except (json.JSONDecodeError, ValueError, IndexError):
            continue

        midpoint = (low + high) / 2
        brackets.append({
            "low": low, "high": high, "midpoint": midpoint,
            "p_yes": p_yes, "question": question,
        })
        total_volume += vol

    if not brackets:
        return None

    raw_probability_sum = sum(b["p_yes"] for b in brackets)
    if raw_probability_sum > 0:
        for bracket in brackets:
            bracket["p_norm"] = bracket["p_yes"] / raw_probability_sum
    else:
        uniform = 1.0 / len(brackets)
        for bracket in brackets:
            bracket["p_norm"] = uniform

    # Expected value from no-vig normalized interval probabilities.
    ev = sum(b["midpoint"] * b["p_norm"] for b in brackets)

    # Weighted standard deviation
    if ev > 0:
        variance = sum(b["p_norm"] * (b["midpoint"] - ev) ** 2 for b in brackets)
        std = sqrt(variance) if variance > 0 else ev * 0.2
    else:
        std = 0

    # Highest probability bracket
    best_bracket = max(brackets, key=lambda b: b["p_norm"])

    return {
        "ev": ev,
        "std": std,
        "low": max(0, ev - std),
        "high": ev + std,
        "brackets": brackets,
        "best_bracket": best_bracket,
        "total_volume": total_volume,
        "raw_probability_sum": raw_probability_sum,
    }


# ── Calibration ──────────────────────────────────────────────────────────────

def record_actual(cal, movie, predicted_mid, predicted_low, predicted_high,
                  seat_raw, poly_ev, actual, n_theatres, days_collected,
                  daily_theatre_counts=None, daily_coverage_ratios=None,
                  daily_predictions=None, raw_daily_predictions=None,
                  daily_actuals=None, daily_sellout_fractions=None,
                  snapshot_daily_predictions=None,
                  snapshot_daily_coverage_ratios=None,
                  snapshot_daily_lead_buckets=None,
                  weekend_of=None, reference_amc_theatres=None,
                  model_cohort_key=None, social_signal=None):
    """Record a predicted-vs-actual result and update calibration factors."""
    if isinstance(days_collected, (list, tuple, set, dict)):
        n_days = len(days_collected)
    else:
        n_days = int(_positive_float(days_collected) or 0)
    actual_value = _positive_float(actual) or 0.0
    entry = {
        "movie": movie,
        "date": datetime.now().strftime("%Y-%m-%d"),
        "predicted_mid": round(predicted_mid, 1),
        "predicted_low": round(predicted_low, 1),
        "predicted_high": round(predicted_high, 1),
        "seat_raw_estimate": round(seat_raw, 1) if seat_raw else None,
        "polymarket_ev": round(poly_ev, 1) if poly_ev else None,
        "actual": round(actual_value, 2),
        "actual_total": round(actual_value, 2),
        "n_theatres": n_theatres,
        "days_collected": n_days,
        "n_days": n_days,
        "model_version": MODEL_VERSION,
    }
    cohort_key = normalize_model_cohort_key(model_cohort_key)
    if cohort_key:
        entry["model_cohort_key"] = cohort_key
    if weekend_of:
        entry["weekend_of"] = weekend_of
    reference = remember_reference_amc_theatres(
        cal,
        reference_amc_theatres,
        model_cohort_key=cohort_key,
    )
    if reference:
        entry["reference_amc_theatres"] = reference
    if daily_predictions:
        entry["daily_predictions"] = {
            k: round(v, 2) for k, v in daily_predictions.items()
        }
    if raw_daily_predictions:
        entry["raw_daily_predictions"] = {
            k: round(v, 2) for k, v in raw_daily_predictions.items()
        }
    if daily_sellout_fractions:
        entry["daily_sellout_fractions"] = {
            k: round(min(1.0, max(0.0, float(v))), 4)
            for k, v in daily_sellout_fractions.items()
            if v is not None
        }
    if daily_actuals:
        clean_daily_actuals = {}
        for key, value in daily_actuals.items():
            gross_m = _positive_float(value)
            if gross_m is not None and gross_m > 0:
                clean_daily_actuals[key] = round(gross_m, 2)
        if clean_daily_actuals:
            entry["daily_actuals"] = clean_daily_actuals
    if snapshot_daily_predictions:
        entry["snapshot_daily_predictions"] = {
            k: round(v, 2) for k, v in snapshot_daily_predictions.items()
            if v is not None
        }
    if snapshot_daily_coverage_ratios:
        entry["snapshot_daily_coverage_ratios"] = {
            k: round(min(1.0, max(0.0, float(v))), 3)
            for k, v in snapshot_daily_coverage_ratios.items()
            if v is not None
        }
    if snapshot_daily_lead_buckets:
        entry["snapshot_daily_lead_buckets"] = {
            k: v for k, v in snapshot_daily_lead_buckets.items()
            if v in SNAPSHOT_LEAD_BUCKETS
        }
    if social_signal:
        entry["social_signal"] = {
            key: social_signal.get(key)
            for key in (
                "factor",
                "adjustment_pct",
                "sentiment_score",
                "buzz_score",
                "buzz_source",
                "signal_quality",
                "reach",
                "rows",
                "platforms",
            )
            if social_signal.get(key) is not None
        }
    if daily_theatre_counts:
        entry["daily_theatre_counts"] = daily_theatre_counts
    if daily_coverage_ratios:
        entry["daily_coverage_ratios"] = daily_coverage_ratios
        vals = [v for v in daily_coverage_ratios.values() if v is not None]
        if vals:
            entry["coverage_ratio"] = round(sum(vals) / len(vals), 3)
        excluded_days = [
            day for day, ratio in daily_coverage_ratios.items()
            if ratio < MIN_DAILY_CALIBRATION_COVERAGE
        ]
        if excluded_days:
            entry["calibration_excluded_days"] = sorted(excluded_days)
    cal["history"].append(entry)

    history = cal["history"]
    if history:
        cal["calibration_factors"]["regression"] = (
            seat_regression.fit_regression_calibration(history)
        )
        cal["calibration_factors"]["day_weights"] = dict(
            cal["calibration_factors"]["regression"]["day_shares"])
        for _dead in ("day_scale_factors", "overall_scale_factor",
                      "snapshot_to_day_scale_factors", "snapshot_to_lead_scale_factors"):
            cal["calibration_factors"].pop(_dead, None)

    # Refine AMC market share from seat-based estimates
    share_estimates = []
    for h in history:
        actual_total = model_window_actual(h)   # seats cover Thursday-Sunday
        seat_raw_estimate = _positive_float(h.get("seat_raw_estimate"))
        if seat_raw_estimate and actual_total and actual_total > 0:
            implied = seat_raw_estimate / actual_total
            if 0.15 < implied < 0.40:
                share_estimates.append(implied)
    if share_estimates:
        cal["calibration_factors"]["amc_market_share"] = round(
            statistics.median(share_estimates), 4
        )

    cal["calibration_factors"]["last_updated"] = datetime.now().strftime("%Y-%m-%d")
    save_calibration(cal)


def snapshot_calibration_fields_from_prediction(pred):
    """Extract raw snapshot day estimates for calibration history."""
    snapshot_predictions = {}
    snapshot_coverage = {}
    snapshot_leads = {}
    calibration_details = (
        pred.get("snapshot_all_daily_details")
        or pred.get("snapshot_daily_details", {})
    )
    for day_name, details in calibration_details.items():
        mid = _positive_float(
            details.get("raw_domestic_mid", details.get("domestic_mid"))
        )
        if not mid:
            continue
        snapshot_predictions[day_name] = mid / 1_000_000
        coverage = details.get("effective_coverage_ratio", details.get("coverage_ratio"))
        cov = _positive_float(coverage)
        if cov is not None:
            snapshot_coverage[day_name] = round(min(1.0, cov), 3)
        lead_bucket = details.get("lead_bucket")
        if lead_bucket in SNAPSHOT_LEAD_BUCKETS:
            snapshot_leads[day_name] = lead_bucket
    return snapshot_predictions, snapshot_coverage, snapshot_leads


def apply_regression_snapshot_weekend(pred, cal):
    """Re-run the fitted weekend assembly with seat AND snapshot day sources.

    The calibration fit (_assemble_entry) trains on per-day SEAT estimates —
    which by recording time carry the empirical per-day corrections — combined
    with per-day SNAPSHOT estimates by inverse variance. The forecast path
    used to end with the empirical layer's day-sum weekend (seat-only,
    day-weight rescale + DAY_CONFIDENCE band), so the reported LOO MAE and
    conformal band described a shape production never served (measured
    2026-08-31: augmented 18.31% vs production-shape 23.65%, band 0.336 vs
    0.429 log half-width). Running this AFTER the empirical layer, on its
    adjusted daily_estimates, with snapshot inputs extracted by the same
    function calibration recording uses, makes forecast and fit shapes match.

    The DAY_CONFIDENCE floor is kept as insurance: it only ever WIDENS the
    band (the b09e837 falsely-narrow-upside fix must not regress on
    partial-weekend forecasts).
    """
    if not REGRESSION_USE_SNAPSHOT_DAYS:
        return
    snap_preds_m, _snap_cov, snap_leads = (
        snapshot_calibration_fields_from_prediction(pred)
    )
    if not snap_preds_m:
        return
    daily_estimates = pred.get("daily_estimates") or {}
    if not daily_estimates:
        return
    daily_details = pred.get("daily_details") or {}
    coverage = {
        day: details.get("effective_coverage_ratio", details.get("coverage_ratio"))
        for day, details in daily_details.items()
        if details.get("coverage_ratio") is not None
    }
    mid, low, high, _per_day = days_to_weekend(
        daily_estimates,
        cal,
        daily_coverage_ratios=coverage,
        daily_snapshot_estimates={
            day: value * 1_000_000.0 for day, value in snap_preds_m.items()
        },
        daily_lead_buckets=snap_leads,
        daily_sellout_fractions={
            day: details["sellout_fraction"]
            for day, details in daily_details.items()
            if details.get("sellout_fraction") is not None
        },
    )
    if not mid or mid <= 0:
        return
    n_seat_days = len([d for d in daily_estimates if d in OPENING_WEEKEND_DAYS])
    lo_mult, hi_mult = DAY_CONFIDENCE.get(n_seat_days, (0.70, 1.40))
    low = min(low, mid * lo_mult)
    high = max(high, mid * hi_mult)
    pred["pre_snapshot_regression_seat_mid_m"] = pred.get("seat_mid_m")
    pred["seat_mid_m"] = mid / 1_000_000
    pred["seat_low_m"] = min(low, mid) / 1_000_000
    pred["seat_high_m"] = max(high, mid) / 1_000_000
    if pred.get("seat_empirical_regression_applied"):
        # The empirical layer pins blended_* to seat_* — keep them in step.
        pred["blended_m"] = pred["seat_mid_m"]
        pred["blend_low_m"] = pred["seat_low_m"]
        pred["blend_high_m"] = pred["seat_high_m"]
    pred["regression_snapshot_days"] = sorted(snap_preds_m)


def daily_calibration_fields_from_prediction(pred):
    """Extract per-day seat predictions used to train calibration.

    If a reported daily actual override is present, `domestic_mid` is the known
    actual by design. Calibration still needs the pre-actual seat-implied value
    so the miss teaches future runs instead of being recorded as a perfect
    prediction.
    """
    daily_predictions = {}
    raw_daily_predictions = {}
    daily_theatre_counts = {}
    daily_coverage_ratios = {}
    for day_name, details in pred.get("daily_details", {}).items():
        if details.get("actual_override"):
            scaled_mid = details.get(
                "seat_implied_scaled_domestic_mid",
                details.get("seat_implied_domestic_mid", details.get("domestic_mid", 0)),
            )
            raw_mid = details.get(
                "seat_implied_domestic_mid",
                details.get("raw_domestic_mid", details.get("domestic_mid", 0)),
            )
        else:
            scaled_mid = details.get("domestic_mid", 0)
            raw_mid = details.get("raw_domestic_mid", scaled_mid)

        daily_predictions[day_name] = scaled_mid / 1_000_000
        raw_daily_predictions[day_name] = raw_mid / 1_000_000
        daily_theatre_counts[day_name] = details.get("n_theatres", 0)
        if details.get("coverage_ratio") is not None:
            daily_coverage_ratios[day_name] = round(
                details.get("effective_coverage_ratio", details["coverage_ratio"]),
                3,
            )
    return (
        daily_predictions,
        raw_daily_predictions,
        daily_theatre_counts,
        daily_coverage_ratios,
    )


def daily_sellout_fractions_from_prediction(pred):
    """Per-day fraction of captured showtimes at >=95% occupancy.

    Stored on calibration history entries so the seat regression can learn the
    demand-censoring bias (sold-out shows hide demand above capacity)."""
    fractions = {}
    for day_name, details in pred.get("daily_details", {}).items():
        value = details.get("sellout_fraction")
        if value is not None:
            fractions[day_name] = round(float(value), 4)
    return fractions


# ── Main Prediction Pipeline ─────────────────────────────────────────────────

def daily_actual_override_for(movie, day_name, daily_actual_overrides):
    """Find a reported daily actual for this movie/day, if one exists."""
    if not isinstance(daily_actual_overrides, dict):
        return None
    direct = daily_actual_overrides.get(movie)
    if isinstance(direct, dict) and direct.get(day_name):
        return direct[day_name]

    target_key = _movie_lookup_key(movie)
    if not target_key:
        return None
    for title, daily_actuals in daily_actual_overrides.items():
        if not isinstance(daily_actuals, dict):
            continue
        if _movie_lookup_key(title) == target_key and daily_actuals.get(day_name):
            return daily_actuals[day_name]
    return None


def daily_actual_override_gross_m_for(movie, day_name, daily_actual_overrides):
    """Return the numeric reported daily gross in millions, if available."""
    override = daily_actual_override_for(movie, day_name, daily_actual_overrides)
    if isinstance(override, dict):
        return _positive_float(override.get("gross_m"))
    return _positive_float(override)


def opening_weekend_dates_by_day(weekend_of):
    """Return the Thu-Sun date map for a Friday weekend anchor."""
    try:
        friday = datetime.strptime(weekend_of, "%Y-%m-%d")
    except (TypeError, ValueError):
        return {}
    return {
        "Thursday": (friday - timedelta(days=1)).strftime("%Y-%m-%d"),
        "Friday": friday.strftime("%Y-%m-%d"),
        "Saturday": (friday + timedelta(days=1)).strftime("%Y-%m-%d"),
        "Sunday": (friday + timedelta(days=2)).strftime("%Y-%m-%d"),
    }


# Reported Thursday previews / opening Friday are held back until Friday's own
# AMC seats are observed. Backtest 2026-09-26 (freeze replays, reported numbers
# from The Numbers with previews split out of Friday):
#   Friday morning, seats through Thursday + previews: MAE 19.1% -> 21.5%
#     (recent films 15.7% -> 21.9%) — the preview/AMC-Thursday scale is carried
#     onto Fri-Sun and over-reads fan-driven, preview-heavy films;
#   seats through Friday + previews: recent films 17.1% -> 12.9%;
#   seats through Friday + previews + Friday: recent 15.9% -> 11.8% (12/16).
# The old "Friday anchor hurts" result (2026-08-28, n=2) used Friday grosses
# with previews still folded in.
REPORTED_EARLY_DAYS = ("Thursday", "Friday")
PREVIEWS_GATE_MODE = (os.environ.get("PREVIEWS_GATE_MODE") or "dates").strip().lower()


def stage_gated_overrides(movie, overrides, observed_days):
    """Pure: drop this film's reported Thursday/Friday grosses until Friday
    seats are observed; every other film and day passes through untouched."""
    if not overrides or "Friday" in (observed_days or set()):
        return overrides
    out = dict(overrides)
    for key in list(out):
        if _movie_lookup_key(key) == _movie_lookup_key(movie):
            out[key] = {d: v for d, v in (out[key] or {}).items() if d not in REPORTED_EARLY_DAYS}
    return out


def reported_actual_daily_detail(movie, day_name, cal, daily_actual_overrides,
                                 date_str=None):
    """Build a daily-details row for a reported actual without seat rows."""
    override = daily_actual_override_for(movie, day_name, daily_actual_overrides)
    if not isinstance(override, dict):
        return None
    gross_m = _positive_float(override.get("gross_m"))
    if gross_m is None or gross_m <= 0:
        return None
    day_scale = get_day_scale(cal, day_name)
    raw_gross = (gross_m * 1_000_000) / day_scale if day_scale else gross_m * 1_000_000
    return {
        "date": date_str,
        "domestic_mid": raw_gross,
        "domestic_low": raw_gross,
        "domestic_high": raw_gross,
        "actual_override": True,
        "actual_override_m": gross_m,
        "actual_override_source": override.get("source", ""),
        "actual_override_status": override.get("status", ""),
        "actual_override_as_of_date": override.get("as_of_date", ""),
        "actual_override_notes": override.get("notes", ""),
        "coverage_ratio": 1.0,
        "effective_coverage_ratio": 1.0,
        "day_scale": day_scale,
        "n_theatres": 0,
        "avg_showings_per_cinema": 0.0,
        "reported_actual_without_seat_rows": True,
    }


def predict_movie(movie, seat_data, poly_data, cal, verbose=False,
                  national_theatre_count=None, snapshot_data=None,
                  social_data=None, daily_actual_overrides=None,
                  showtime_link_profiles=None,
                  apply_empirical_regression=True, reviews_data=None,
                  cross_chain_data=None, apply_stage_model=True,
                  census_daypart_data=None, chain_census_data=None,
                  opening_week_data=None):
    """Run full prediction pipeline for a single movie."""
    # The Phase C overlay reads the chain data through a module global because
    # the assembly runs deep inside helpers. predict_movie re-enters itself
    # (calibration refits replay history on first use), so the value is
    # restored on exit — a nested replay must not blank the outer film's data.
    global _CHAIN_CENSUS_DATA
    _outer_chain_census = _CHAIN_CENSUS_DATA
    _CHAIN_CENSUS_DATA = chain_census_data
    try:
        return _predict_movie_inner(movie, seat_data, poly_data, cal, verbose=verbose,
                                    national_theatre_count=national_theatre_count, snapshot_data=snapshot_data,
                                    social_data=social_data, daily_actual_overrides=daily_actual_overrides,
                                    showtime_link_profiles=showtime_link_profiles,
                                    apply_empirical_regression=apply_empirical_regression, reviews_data=reviews_data,
                                    cross_chain_data=cross_chain_data, apply_stage_model=apply_stage_model,
                                    census_daypart_data=census_daypart_data,
                                    opening_week_data=opening_week_data)
    finally:
        _CHAIN_CENSUS_DATA = _outer_chain_census


def _predict_movie_inner(movie, seat_data, poly_data, cal, verbose=False,
                         national_theatre_count=None, snapshot_data=None,
                         social_data=None, daily_actual_overrides=None,
                         showtime_link_profiles=None,
                         apply_empirical_regression=True, reviews_data=None,
                         cross_chain_data=None, apply_stage_model=True,
                         census_daypart_data=None, opening_week_data=None):
    # Identify opening weekend dates. The scraper may continue collecting
    # Mon-Wed rows for calibration research, but Polymarket brackets settle on
    # the opening weekend only, so prediction totals must stay Thu-Sun.
    all_dates = sorted(set(seat_data) | set(snapshot_data or {}))
    if not all_dates:
        return None
    opening_dates = []
    ignored_dates = {}
    for date_str in all_dates:
        rows = seat_data.get(date_str) or (snapshot_data or {}).get(date_str, [])
        csv_day = rows[0].get("day_of_week", "") if rows else ""
        day_name = csv_day if csv_day else datetime.strptime(date_str, "%Y-%m-%d").strftime("%A")
        if day_name in OPENING_WEEKEND_DAYS:
            opening_dates.append(date_str)
        else:
            ignored_dates[date_str] = day_name

    if not opening_dates:
        return None

    if opening_week_data is None:
        # Same rule as the reported dailies below: a caller that hands in its
        # own overrides (calibration's recording replay passes {}, the
        # backtests pass a dated set) gets the model without reported days.
        opening_week_data = midweek_opening.load_rows() if daily_actual_overrides is None else {}
    if daily_actual_overrides is None:
        daily_actual_overrides = load_daily_actual_overrides(
            weekend_of=seat_data_weekend_of(seat_data or snapshot_data)
        )
    ungated_overrides = daily_actual_overrides
    # "dates" (default): every opening date counts as observed, INCLUDING show
    # dates that only have pre-sale snapshots. Friday always has snapshots, so
    # in practice this gate never withholds: reported previews act as an
    # override and feed the comp multiplier from the moment the daily table
    # has them on opening Friday. The 2026-09-26 note said they were held back
    # until Friday seats; the 2026-11-10 audit found they are not, and that
    # this is the better behaviour (15.2% MAE vs 18.5% without them, n=31).
    # "seats": only days with seat rows count — the gate as originally meant.
    gate_dates = [d for d in opening_dates
                  if PREVIEWS_GATE_MODE != "seats" or (seat_data or {}).get(d)]
    daily_actual_overrides = stage_gated_overrides(
        movie, daily_actual_overrides,
        {datetime.strptime(d, "%Y-%m-%d").strftime("%A") for d in gate_dates})
    # Previews the gate just withheld: kept for the comp-multiplier second
    # opinion at the after-previews stage (never for the seat scale).
    reported_previews_withheld_m = None
    if daily_actual_overrides is not ungated_overrides:
        _thu = daily_actual_override_for(movie, "Thursday", ungated_overrides)
        if isinstance(_thu, dict):
            reported_previews_withheld_m = _positive_float(_thu.get("gross_m"))

    model_cohorts = active_model_cohorts()
    model_cohort_key = normalize_model_cohort_key(model_cohorts)
    theatre_timezone_map, expected_timezone_counts = load_theatre_timezone_reference(
        model_cohorts=model_cohorts,
    )

    # Group by day of week
    daily_estimates = {}
    daily_details = {}
    observed_max_theatres = max(
        (
            len({
                row.get("theatre_name", "")
                for row in rows
                if row.get("theatre_name", "")
            })
            for date_str, rows in seat_data.items()
            if date_str in opening_dates
        ),
        default=0,
    )
    expected_amc_theatres = reference_amc_theatre_count(
        cal,
        fallback=observed_max_theatres,
        model_cohort_key=model_cohort_key,
    )
    fleet_reference_amc_theatres = expected_amc_theatres
    coverage_reference_amc_theatres = expected_amc_theatres
    amc_footprint = film_amc_footprint(showtime_link_profiles, opening_dates)
    movie_metadata_map = load_movie_metadata()
    movie_metadata = metadata_for_movie(movie, movie_metadata_map)
    # A missing metadata row silently disables every audience-conditional
    # protection: the broad_family cross-chain gate (the walk-up confound),
    # the audience-aware Friday->weekend multiplier, and genre handling.
    # PAW Patrol (2026-08-14) had no row, so the family gate never engaged,
    # the volume share drifted 10% -> 23% as walk-up-blind RC snapshots
    # accumulated, and the film recorded -36% — while the layer looked wired.
    metadata_missing = movie_metadata is None or not (
        getattr(movie_metadata, "audience_type", "") or "").strip()
    if not national_theatre_count and movie_metadata and movie_metadata.national_theatre_count:
        national_theatre_count = movie_metadata.national_theatre_count
    # A national count below the film's own AMC theatre count is impossible —
    # a stale pre-release BOM "widest" (2026-10-29: Pickpocket 6 vs 196 AMC
    # theatres, Fjord 107 vs 158). Kept, it pinned coverage to the 425-theatre
    # fleet (0.46 / 0.36 < the 0.50 presale gate) and both films got no
    # forecast. Treat it as unknown. Replays carry no link profiles: unchanged.
    if (national_theatre_count and amc_footprint
            and int(national_theatre_count) < amc_footprint):
        print(f"  ({movie}: national theatre count {int(national_theatre_count):,} < "
              f"{amc_footprint:,} AMC theatres playing it — ignored as stale)")
        national_theatre_count = None
        if movie_metadata:
            movie_metadata = replace(movie_metadata, national_theatre_count=0)
    if (
        national_theatre_count
        and movie_metadata
        and movie_metadata.national_theatre_count != int(national_theatre_count)
    ):
        movie_metadata = replace(
            movie_metadata,
            national_theatre_count=int(national_theatre_count),
        )

    # Sub-fleet AMC release (see AMC_FOOTPRINT_MODE): coverage is always
    # measured against the film's own AMC theatres; the sample is normalized to
    # that footprint only when the national theatre count is unknown — a known
    # count already scales a fleet-normalized read back down through the
    # national footprint drag (Hope, 2026-09-11: 152 AMC / 1,560 national).
    coverage_reference_amc_theatres = footprint_reference_amc_theatres(
        fleet_reference_amc_theatres, amc_footprint)
    if not national_theatre_count:
        expected_amc_theatres = coverage_reference_amc_theatres
    chain_skew = amc_chain_footprint_skew(
        movie, amc_footprint, fleet_reference_amc_theatres,
        seat_data_weekend_of(seat_data or snapshot_data))

    # Resolve the per-film AMC share once: an operator metadata override wins;
    # otherwise the cross-chain (Fandango) occupancy share applies when this
    # film has cross-chain coverage; otherwise None -> calibrated fleet share.
    #
    # Cross-chain is SKIPPED for broad_family: Fandango sees only advance online
    # sales (never walk-ups), while AMC's post-showtime read captures the full
    # house, so the occupancy comparison is dominated by walk-up rate. That is
    # tolerable for average-walk-up titles (validated: Supergirl/Jackass land
    # within ~2% of their true share after shrink) but breaks badly for family
    # films, which sell overwhelmingly at the door — Minions' cross-chain share
    # came out 0.26 vs a true ~0.14. Projecting Fandango to final via the
    # genre-blind reservation multiplier did NOT fix it (it over-corrected
    # young-male Jackass; see scripts/validate_crosschain_leadtime.py), so family
    # titles fall back to the fleet share + the family walk-up boost + any
    # reported-actual anchor instead.
    # (Supply-constrained films are handled INSIDE cross_chain_share via the
    # AMC-occupancy saturation gate; the old showings/cinema gate wrongly
    # blocked correctly-read films — Jackass ran 2.6 showings/cinema on Friday
    # and Evil Dead Burn 3.7, both read accurately by the formula.)
    evidence_times = [stamp for data, field in ((seat_data, "check_time"),
                                               (snapshot_data or {}, "snapshot_time"))
                      for rows in data.values() for row in rows
                      if (stamp := utc_timestamp(row.get(field))) is not None]
    share_override_resolved = amc_market_share_override_for(
        movie_metadata, max(evidence_times, default=None))
    cross_chain_share_value = None
    cross_chain_volume_value = None
    _is_family = (getattr(movie_metadata, "audience_type", "") or "") == FAMILY_WALKUP_AUDIENCE
    if share_override_resolved is None and not _is_family:
        cross_chain_share_value = cross_chain_share(movie, cross_chain_data, cal)
        cross_chain_volume_value = cross_chain_volume_share(movie, cross_chain_data, cal)
        # Supply-allocation guard: see CROSS_CHAIN_VOLUME_MAX_DIVERGENCE.
        cross_chain_volume_value = capped_volume_share(
            cross_chain_volume_value, cross_chain_share_value,
        )
        if CROSS_CHAIN_VOLUME_APPLY and cross_chain_volume_value is not None:
            share_override_resolved = cross_chain_volume_value
        else:
            share_override_resolved = cross_chain_share_value
    elif share_override_resolved is None and _is_family:
        # FAMILY + VOLUME, early window only. Backfilling broad_family tags and
        # replaying the backtest showed the blanket family gate is WRONG at the
        # Thursday stage: with the gate, PAW Patrol's Thursday read collapsed
        # +17% -> -38% and the backtest 17.1% -> 18.7%. The preview-day volume
        # ratio (advance window, q measured before walk-ups accumulate) read
        # family AMC share well (PAW q=0.29 -> 10%, near Toy Story's true 0.176
        # / Minions' true ~0.14 class). The confound is the DRIFT: across the
        # weekend the AMC side accumulates post-showtime fill (walk-ups
        # included) while RC stays advance-online-only, so q inflated 0.29 ->
        # 1.10 and the share 10% -> 23%, suppressing the nowcast to -36%.
        # Policy: family films use the volume share while it rests on a single
        # matched day (the preview read); once multi-day accumulation starts,
        # fall back to the fleet prior. Occupancy mode stays fully gated.
        vol = cross_chain_volume_share(movie, cross_chain_data, cal)
        info = movie_mapping_get(cross_chain_data or {}, movie, {}) or {}
        if (CROSS_CHAIN_VOLUME_APPLY and vol is not None
                and (info.get("volume_days") or 0) <= 1):
            cross_chain_volume_value = vol
            share_override_resolved = vol

    if chain_skew and abs(chain_skew["multiplier"] - 1.0) >= 0.01:
        base_share = (share_override_resolved if share_override_resolved is not None
                      else calibrated_amc_market_share(cal))
        share_override_resolved = _clamp(
            base_share * chain_skew["multiplier"],
            DYNAMIC_AMC_SHARE_MIN_SHARE, DYNAMIC_AMC_SHARE_MAX_SHARE)
        chain_skew["base_share"] = base_share
        chain_skew["share"] = share_override_resolved

    snapshot_daypart_profiles = {
        date_str: daypart_profile_from_rows(rows, source="snapshot")
        for date_str, rows in (snapshot_data or {}).items()
    }

    dynamic_amc_share_anchors = []
    dynamic_amc_share_anchor = None
    if census_daypart_data is None and CENSUS_DAYPART_MODE == "census":
        census_daypart_data = load_census_daypart_seats(
            weekend_of=seat_data_weekend_of(seat_data or snapshot_data)
        )
    census_daypart_movie = movie_mapping_get(census_daypart_data or {}, movie, None) or {}

    for date_str in opening_dates:
        rows = seat_data.get(date_str, [])
        # Use day_of_week from CSV if available, else compute from date
        csv_day = rows[0].get("day_of_week", "") if rows else ""
        day_name = csv_day if csv_day else datetime.strptime(date_str, "%Y-%m-%d").strftime("%A")
        actual_override = daily_actual_override_for(
            movie,
            day_name,
            daily_actual_overrides,
        )

        # Group by (theatre, format): collect all showtime rows per pair.
        # Each row is one showtime — revenue = sum across all captured showings.
        # Use latest run_id to pick the freshest occupancy reading per showtime.
        rows_by_theatre_fmt_show = {}
        for row in rows:
            t_id = row.get("theatre_name", "")
            fmt = (row.get("auditorium_type", "") or row.get("auditorium_name", "") or "Standard")
            showtime = row.get("showtime", "")
            showtime_identity = ""
            if use_url_showtime_identity():
                showtime_identity = row.get("amc_seat_map_url", "").strip()
            key = f"{t_id}|{showtime_identity or f'{fmt}|{showtime}'}"
            sort_key = row.get("run_id", "") or row.get("check_time", "")
            prev = rows_by_theatre_fmt_show.get(key)
            if not prev or sort_key > prev.get("_sort_key", ""):
                rows_by_theatre_fmt_show[key] = {**row, "_sort_key": sort_key}

        # Stage A: per-showtime revenue (one row = one captured showtime).
        # Aggregate per theatre, then scale partial-day samples to a full-day
        # estimate via the calibrated daypart multiplier.
        per_showtime_results = []
        no_data_count = 0
        captured_by_theatre = {}        # {theatre: [per_showtime_result, ...]}
        showtime_hours_by_theatre = {}
        showtime_window_tagged_theatre_names = set()
        full_day_window_theatre_names = set()
        for row in rows_by_theatre_fmt_show.values():
            result = estimate_theatre_daily_revenue(row, cal)
            if result:
                per_showtime_results.append(result)
                t_name = result["theatre_name"]
                captured_by_theatre.setdefault(t_name, []).append(result)
                parsed_hour = _parse_showtime_hour(row.get("showtime", ""))
                if parsed_hour is not None:
                    showtime_hours_by_theatre.setdefault(t_name, []).append(parsed_hour)
                if _row_has_full_day_showtime_window(row):
                    showtime_window_tagged_theatre_names.add(t_name)
            else:
                no_data_count += 1

        if not per_showtime_results:
            continue

        sold_seats = sum(
            _positive_float(row.get("seats_sold")) or 0.0
            for row in rows_by_theatre_fmt_show.values()
        )
        total_seats = sum(
            _positive_float(row.get("total_seats")) or 0.0
            for row in rows_by_theatre_fmt_show.values()
        )
        showings_by_theatre = {
            t_name: len(captured_rows)
            for t_name, captured_rows in captured_by_theatre.items()
        }
        avg_showings = (sum(showings_by_theatre.values()) / len(showings_by_theatre)
                        if showings_by_theatre else 0)
        showtime_hours = [
            hour
            for theatre_hours in showtime_hours_by_theatre.values()
            for hour in theatre_hours
        ]
        earliest_showtime_hour = min(showtime_hours) if showtime_hours else None
        full_day_window_theatre_names.update(
            t_name
            for t_name, theatre_hours in showtime_hours_by_theatre.items()
            if theatre_hours
            and min(theatre_hours) <= WEEKEND_FULL_DAY_LATEST_EARLY_HOUR
        )
        full_day_window_coverage_ratio = (
            len(full_day_window_theatre_names) / len(captured_by_theatre)
            if captured_by_theatre else 0.0
        )
        showtime_window_tagged_coverage_ratio = (
            len(showtime_window_tagged_theatre_names) / len(captured_by_theatre)
            if captured_by_theatre else 0.0
        )
        schedule_profile = combine_daypart_profiles(
            (showtime_link_profiles or {}).get(date_str, {}),
            snapshot_daypart_profiles.get(date_str, {}),
        )
        scheduled_full_day_window_coverage_ratio = schedule_profile.get(
            "full_day_window_coverage_ratio"
        )
        daypart_coverage_factor = weekend_daypart_coverage_factor(
            day_name,
            full_day_window_coverage_ratio,
            target_metadata=movie_metadata,
            earliest_showtime_hour=earliest_showtime_hour,
            avg_showings=avg_showings,
            scheduled_full_day_window_coverage_ratio=scheduled_full_day_window_coverage_ratio,
            scheduled_earliest_showtime_hour=schedule_profile.get("earliest_showtime_hour"),
            scheduled_avg_showings=schedule_profile.get("avg_showings"),
        )

        # Per-theatre full-day revenue:
        #   captured_revenue  = sum of per-showtime revenues across captured
        #                       evening shows at this theatre
        #   theatre_day_rev   = captured_revenue × evening_to_daily_multiplier
        #
        # The multiplier defaults to 1.7 for Fri/Sat/Sun (we capture ~6 of
        # ~10 daily showings; matinees fill at roughly 60% of evening
        # occupancy) and 1.0 for Thursday (preview-only night, no matinees
        # exist for this movie that day, so what we scrape IS the full day).
        # Calibration EMA can tune this per day from actuals over time.
        base_ev_to_daily = get_evening_to_daily_multiplier(cal, day_name=day_name)
        ev_to_daily = daypart_adjusted_evening_to_daily(
            base_ev_to_daily,
            day_name,
            avg_showings,
            target_metadata=movie_metadata,
            earliest_showtime_hour=earliest_showtime_hour,
            full_day_window_coverage_ratio=full_day_window_coverage_ratio,
            scheduled_full_day_window_coverage_ratio=scheduled_full_day_window_coverage_ratio,
            scheduled_earliest_showtime_hour=schedule_profile.get("earliest_showtime_hour"),
        )
        # Measured film-day ratio from the Cinemark census replaces the generic
        # uplift on partial-window days (see CENSUS_DAYPART_MODE).
        census_ev_to_daily = None
        if CENSUS_DAYPART_MODE == "census" and ev_to_daily > 1.0 + 1e-9:
            census_ev_to_daily = census_evening_to_daily(
                census_daypart_movie.get(date_str),
                earliest_showtime_hour if earliest_showtime_hour is not None
                else FRIDAY_PARTIAL_DAY_EARLIEST_HOUR,
            )
            if census_ev_to_daily is not None:
                ev_to_daily = min(FAMILY_DAYPART_MAX_EVENING_TO_DAILY, census_ev_to_daily)
        theatre_results = []
        for t_name, captured_rows in captured_by_theatre.items():
            captured_rev = sum(r["revenue"] for r in captured_rows)
            theatre_day_rev = captured_rev * ev_to_daily
            theatre_results.append({
                "revenue": theatre_day_rev,
                "theatre_name": t_name,
                "n_captured_showings": len(captured_rows),
                "captured_revenue": captured_rev,
                "evening_to_daily": ev_to_daily,
                "base_evening_to_daily": base_ev_to_daily,
            })

        # Stage B: sum all AMC
        sampled_amc_total, amc_stats = sum_amc_theatres(theatre_results)
        n_amc_theatres = amc_stats.get("n_theatres", 0)
        tz_profile = timezone_coverage_profile(
            rows,
            expected_timezone_counts=expected_timezone_counts,
            theatre_timezone_map=theatre_timezone_map,
        )
        amc_total, sample_norm_factor = normalize_amc_sample(
            sampled_amc_total,
            n_amc_theatres,
            expected_amc_theatres,
            representativeness=tz_profile["coverage_factor"],
        )
        coverage_ratio = (
            min(1.0, n_amc_theatres / coverage_reference_amc_theatres)
            if coverage_reference_amc_theatres else None
        )
        effective_coverage_ratio = coverage_ratio
        if coverage_ratio is not None and tz_profile["missing_timezones"]:
            effective_coverage_ratio = coverage_ratio * tz_profile["coverage_factor"]
        if effective_coverage_ratio is not None:
            effective_coverage_ratio *= daypart_coverage_factor

        # Stage C: AMC → domestic. Reported actuals should not rewrite this
        # movie's AMC share for future days; a single preview report can reflect
        # release footprint, premium screens, or timing more than actual AMC
        # share. Keep the calibrated share stable and record the actual-vs-seat
        # scale on the seat layer instead. An operator-set per-film override
        # (e.g. an ultra-wide family tentpole that under-indexes at AMC) does
        # apply here — it is a deliberate prior for THIS title, not an actual.
        share_anchor_for_day = None
        share_override = share_override_resolved
        domestic_mid, domestic_low, domestic_high = amc_to_domestic(
            amc_total,
            cal,
            share_override=share_override,
        )
        pre_footprint_mid = domestic_mid
        pre_footprint_low = domestic_low
        pre_footprint_high = domestic_high
        footprint_factor = national_release_footprint_factor(national_theatre_count)
        if national_theatre_count and n_amc_theatres > 0:
            domestic_mid *= footprint_factor
            domestic_low *= footprint_factor
            domestic_high *= footprint_factor

        preview_residual = learned_preview_seat_residual(
            cal,
            day_name,
            exclude_movie=movie,
            target_metadata=movie_metadata,
            metadata=movie_metadata_map,
        )
        if preview_residual:
            residual_factor = preview_residual["factor"]
            domestic_mid *= residual_factor
            domestic_low *= residual_factor
            domestic_high *= residual_factor

        seat_implied_domestic_mid = domestic_mid
        seat_implied_domestic_low = domestic_low
        seat_implied_domestic_high = domestic_high
        actual_gross_m = None
        seat_model_actual_scale = None
        seat_model_actual_raw_scale = None
        if actual_override:
            actual_gross_m = _positive_float(actual_override.get("gross_m"))
            if actual_gross_m is not None:
                actual_gross = actual_gross_m * 1_000_000
                day_scale = get_day_scale(cal, day_name)
                scaled_seat_implied = seat_implied_domestic_mid * day_scale
                if scaled_seat_implied and scaled_seat_implied > 0:
                    seat_model_actual_scale = actual_gross / scaled_seat_implied
                raw_actual_gross = (
                    actual_gross / day_scale
                    if day_scale and abs(day_scale) > 1e-9 else actual_gross
                )
                if seat_implied_domestic_mid and seat_implied_domestic_mid > 0:
                    seat_model_actual_raw_scale = (
                        raw_actual_gross / seat_implied_domestic_mid
                    )
                domestic_mid = raw_actual_gross
                domestic_low = raw_actual_gross
                domestic_high = raw_actual_gross
                coverage_ratio = 1.0
                effective_coverage_ratio = 1.0

        daily_estimates[day_name] = domestic_mid
        details = {
            "date": date_str,
            "amc_total": amc_total,
            "sampled_amc_total": sampled_amc_total,
            "sample_normalization_factor": sample_norm_factor,
            "domestic_mid": domestic_mid,
            "domestic_low": domestic_low,
            "domestic_high": domestic_high,
            "pre_footprint_domestic_mid": pre_footprint_mid,
            "pre_footprint_domestic_low": pre_footprint_low,
            "pre_footprint_domestic_high": pre_footprint_high,
            "national_footprint_factor": footprint_factor,
            "preview_seat_residual_factor": (
                preview_residual["factor"] if preview_residual else 1.0
            ),
            "preview_seat_residual_raw_factor": (
                preview_residual["raw_factor"] if preview_residual else None
            ),
            "preview_seat_residual_strength": (
                preview_residual["strength"] if preview_residual else 0.0
            ),
            "preview_seat_residual_n": (
                preview_residual["n"] if preview_residual else 0
            ),
            "preview_seat_residual_source": (
                preview_residual["source"] if preview_residual else None
            ),
            "amc_market_share_used": share_override or calibrated_amc_market_share(cal),
            "amc_market_share_source": (
                "same_week_actual_anchor" if share_anchor_for_day else "calibration"
            ),
            "amc_market_share_anchor_day": (
                share_anchor_for_day.get("day") if share_anchor_for_day else None
            ),
            "n_theatres": n_amc_theatres,
            "sold_seats": sold_seats,
            "total_seats": total_seats,
            "sample_occupancy_ratio": (
                sold_seats / total_seats if total_seats and total_seats > 0 else None
            ),
            # Demand-censoring signal: fraction of captured showtimes effectively
            # sold out (>=95% observed occupancy). Sold-out shows hide demand
            # above capacity, so high values mean seat-implied gross is a floor.
            "sellout_fraction": (
                sum(1 for r in per_showtime_results
                    if r.get("observed_occ", 0) >= 0.95) / len(per_showtime_results)
                if per_showtime_results else 0.0
            ),
            "expected_theatres": expected_amc_theatres,
            "fleet_reference_theatres": fleet_reference_amc_theatres,
            "amc_footprint_theatres": amc_footprint,
            "coverage_ratio": coverage_ratio,
            "effective_coverage_ratio": effective_coverage_ratio,
            "observed_timezones": tz_profile["observed_timezones"],
            "expected_timezones": tz_profile["expected_timezones"],
            "missing_timezones": tz_profile["missing_timezones"],
            "timezone_coverage_factor": tz_profile["coverage_factor"],
            "n_no_data": no_data_count,
            "avg_showings_per_cinema": round(avg_showings, 1),
            "earliest_showtime_hour": earliest_showtime_hour,
            "full_day_window_coverage_ratio": full_day_window_coverage_ratio,
            "showtime_window_tagged_coverage_ratio": showtime_window_tagged_coverage_ratio,
            "scheduled_theatre_count": schedule_profile.get("n_theatres"),
            "scheduled_avg_showings_per_cinema": schedule_profile.get("avg_showings"),
            "scheduled_earliest_showtime_hour": schedule_profile.get("earliest_showtime_hour"),
            "scheduled_full_day_window_coverage_ratio": (
                scheduled_full_day_window_coverage_ratio
            ),
            "scheduled_daypart_source": schedule_profile.get("source"),
            "daypart_coverage_factor": daypart_coverage_factor,
            "evening_to_daily": ev_to_daily,
            "base_evening_to_daily": base_ev_to_daily,
            "daypart_adjusted_evening_to_daily": abs(ev_to_daily - base_ev_to_daily) > 0.001,
            "census_evening_to_daily": census_ev_to_daily,
            "daypart_adjustment_factor": (
                ev_to_daily / base_ev_to_daily if base_ev_to_daily else 1.0
            ),
            "mean_revenue": amc_stats.get("mean_revenue", 0),
            "median_revenue": amc_stats.get("median_revenue", 0),
            "theatre_results": theatre_results if verbose else [],
        }
        if actual_override and _positive_float(actual_override.get("gross_m")) is not None:
            details.update({
                "actual_override": True,
                "actual_override_m": _positive_float(actual_override.get("gross_m")),
                "actual_override_source": actual_override.get("source", ""),
                "actual_override_status": actual_override.get("status", ""),
                "actual_override_as_of_date": actual_override.get("as_of_date", ""),
                "actual_override_notes": actual_override.get("notes", ""),
                "seat_implied_domestic_mid": seat_implied_domestic_mid,
                "seat_implied_domestic_low": seat_implied_domestic_low,
                "seat_implied_domestic_high": seat_implied_domestic_high,
                "seat_implied_scaled_domestic_mid": (
                    seat_implied_domestic_mid * get_day_scale(cal, day_name)
                ),
                "seat_model_actual_scale": seat_model_actual_scale,
                "seat_model_actual_raw_scale": seat_model_actual_raw_scale,
                "seat_model_actual_scale_source": (
                    "reported_actual_vs_seat_implied"
                    if seat_model_actual_scale is not None else None
                ),
                "seat_model_actual_showings_per_cinema": round(avg_showings, 1),
                "seat_model_actual_daypart_factor": daypart_coverage_factor,
                "seat_model_actual_evening_to_daily": ev_to_daily,
            })
        else:
            details["actual_override"] = False
        daily_details[day_name] = details

    weekend_of = seat_data_weekend_of(seat_data or snapshot_data)
    date_by_day = opening_weekend_dates_by_day(weekend_of)
    for day_name in OPENING_WEEKEND_DAYS:
        if day_name in daily_details:
            continue
        actual_detail = reported_actual_daily_detail(
            movie,
            day_name,
            cal,
            daily_actual_overrides,
            date_str=date_by_day.get(day_name),
        )
        if not actual_detail:
            continue
        daily_estimates[day_name] = actual_detail["domestic_mid"]
        daily_details[day_name] = actual_detail

    if not daily_estimates and not snapshot_data:
        return None

    apply_same_week_actual_seat_scales(daily_estimates, daily_details, cal=cal,
                                       audience_type=getattr(movie_metadata, "audience_type", "") or "")

    daily_raw_coverage_ratios = {
        day: details["coverage_ratio"]
        for day, details in daily_details.items()
        if details.get("coverage_ratio") is not None
    }
    daily_coverage_ratios = {
        day: details.get("effective_coverage_ratio", details["coverage_ratio"])
        for day, details in daily_details.items()
        if details.get("coverage_ratio") is not None
    }
    coverage_ratio = _coverage_average(daily_coverage_ratios)
    weighted_coverage_ratio = weighted_weekend_coverage_ratio(
        daily_coverage_ratios,
        cal,
    )
    raw_coverage_ratio = _coverage_average(daily_raw_coverage_ratios)

    # Stage D: day-by-day calibration → weekend sum.
    seat_mid, seat_low, seat_high, calibrated_daily = days_to_weekend(
        daily_estimates,
        cal,
        daily_coverage_ratios=daily_coverage_ratios,
        daily_sellout_fractions={
            day: details["sellout_fraction"]
            for day, details in daily_details.items()
            if details.get("sellout_fraction") is not None
        },
    )
    # A day whose effective coverage falls under seat_regression.COVERAGE_FLOOR
    # is dropped from the weekend assembly and the total is re-extrapolated from
    # the surviving days' day-share. It was still printed with a full estimate,
    # so the output implied it had been used: at 0.59 coverage a Saturday reads
    # "day $30.0M" while the weekend silently drops $97.6M -> $77.4M. Mark it.
    for day_name, details in daily_details.items():
        if day_name not in calibrated_daily and daily_estimates.get(day_name):
            details["excluded_from_weekend"] = True
            cov = _coverage_value(daily_coverage_ratios.get(day_name), default=0.0)
            if cov < seat_regression.COVERAGE_FLOOR:
                details["excluded_reason"] = (
                    f"effective coverage {cov:.0%} < "
                    f"{seat_regression.COVERAGE_FLOOR:.0%} regression floor")
            else:
                # _assemble_per_day also drops a day when the tier has no seat
                # coefficient or combine_sources yields nothing. Naming coverage
                # there would print a self-contradiction like "95% < 60%".
                details["excluded_reason"] = (
                    f"the regression produced no usable estimate for this day "
                    f"(coverage {cov:.0%} is above the floor, so the cause is "
                    f"the fitted tier, not coverage)")
    for day_name, calibrated in calibrated_daily.items():
        details = daily_details.get(day_name)
        if not details:
            continue
        apply_calibrated_day_detail(details, calibrated)

    # Rejected observations remain available for diagnostics, but cannot be
    # reintroduced by snapshot anchors, empirical recalibration or stage logic.
    excluded_daily_details = {d: v for d, v in daily_details.items()
                              if v.get("excluded_from_weekend") and not v.get("actual_override")}
    daily_details = {d: v for d, v in daily_details.items() if d not in excluded_daily_details}
    n_days = len(daily_details)
    daily_estimates = {d: v["domestic_mid"] for d, v in daily_details.items()}
    daily_coverage_ratios = {d: v for d, v in daily_coverage_ratios.items() if d in daily_details}
    coverage_ratio = _coverage_average(daily_coverage_ratios)
    weighted_coverage_ratio = weighted_weekend_coverage_ratio(daily_coverage_ratios, cal)

    # Convert to millions for display
    seat_mid_m = seat_mid / 1_000_000
    seat_low_m = seat_low / 1_000_000
    seat_high_m = seat_high / 1_000_000

    snapshot_layer = build_snapshot_future_layer(
        snapshot_data,
        daily_details,
        cal,
        expected_amc_theatres,
        expected_timezone_counts=expected_timezone_counts,
        theatre_timezone_map=theatre_timezone_map,
        national_theatre_count=national_theatre_count,
        regular_seat_data={
            date_str: seat_data[date_str]
            for date_str in opening_dates
            if date_str in seat_data
            and datetime.strptime(date_str, "%Y-%m-%d").strftime("%A") not in excluded_daily_details
        },
        amc_share_anchor=dynamic_amc_share_anchor,
        amc_share_anchors=dynamic_amc_share_anchors,
        amc_share_override=share_override_resolved,
        audience_type=getattr(movie_metadata, "audience_type", "") or "",
    )
    # A presale-only forecast needs direct coverage of all four days. Do not
    # turn a sparse or uncalibrated sample into a zero-dollar headline.
    if not daily_details and (
        not snapshot_layer
        or not set(OPENING_WEEKEND_DAYS).issubset(snapshot_layer.get("snapshot_days") or [])
        or (snapshot_layer.get("snapshot_model_coverage_ratio") or 0) < 0.50
        or (snapshot_layer.get("snapshot_calibration_support_factor") or 0) < 0.20
        or len({e.get("movie") for e in seat_regression.fitting_history((cal or {}).get("history", []))}) < 8
    ):
        return None
    data_profile = missing_data_profile(
        daily_details,
        cal,
        snapshot_layer=snapshot_layer,
    )
    reported_actual_share = actual_override_day_share(daily_details, cal)

    # Stage E: Polymarket
    poly_result = None
    if poly_data:
        poly_result = polymarket_expected_value(poly_data)
        if poly_result:
            # Market context is a SNAPSHOT from the last scrape, not a live
            # quote. On resolution day the live market converges fast (Mutiny
            # closed at 98% "<$8M" while the stored rows still implied $10.3M),
            # so an unlabelled number reads as fresher than it is. Stamp it.
            snap_dates = [r.get("date", "") for r in poly_data if r.get("date")]
            if snap_dates:
                poly_result["as_of"] = max(snap_dates)

    # Stage F: model forecast. Polymarket is retained as market context only;
    # it must never pull the seat/comp forecast up or down.
    # Count unique theatres across all days (a theatre that appears on both
    # Thursday and Friday should count as 1, not 2).
    all_theatre_names: set[str] = set()
    for date_str in opening_dates:
        rows = seat_data.get(date_str) or (snapshot_data or {}).get(date_str, [])
        for row in rows:
            t_name = row.get("theatre_name", "")
            if t_name:
                all_theatre_names.add(t_name)
    n_theatres_total = len(all_theatre_names) if all_theatre_names else sum(
        d["n_theatres"] for d in daily_details.values()
    )
    n_days = len(daily_estimates)

    blended_m = seat_mid_m
    blend_low_m = seat_low_m
    blend_high_m = seat_high_m
    w_seat, w_poly = 1.0, 0.0

    avg_showings_total = (
        sum(d.get("avg_showings_per_cinema", 0) for d in daily_details.values()) /
        len(daily_details) if daily_details else 0
    )

    result = {
        "movie": movie,
        "model_version": MODEL_VERSION,
        "model_cohorts": sorted(model_cohorts),
        "model_cohort_key": model_cohort_key,
        "seat_mid_m": seat_mid_m,
        "seat_low_m": seat_low_m,
        "seat_high_m": seat_high_m,
        "poly_result": poly_result,
        "blended_m": blended_m,
        "blend_low_m": blend_low_m,
        "blend_high_m": blend_high_m,
        "w_seat": w_seat,
        "w_poly": w_poly,
        "daily_details": daily_details,
        "excluded_daily_details": excluded_daily_details,
        "daily_estimates": {
            day: details["domestic_mid"]
            for day, details in daily_details.items()
        },
        "raw_daily_estimates": daily_estimates,
        "snapshot_daily_details": (
            snapshot_layer.get("snapshot_daily_details", {})
            if snapshot_layer else {}
        ),
        "snapshot_all_daily_details": (
            snapshot_layer.get("snapshot_all_daily_details", {})
            if snapshot_layer else {}
        ),
        "snapshot_ignored_days": (
            snapshot_layer.get("snapshot_ignored_days", [])
            if snapshot_layer else []
        ),
        "snapshot_mid_m": (
            snapshot_layer.get("snapshot_mid_m")
            if snapshot_layer and snapshot_layer.get("snapshot_mid_m") is not None else None
        ),
        "snapshot_low_m": (
            snapshot_layer.get("snapshot_low_m")
            if snapshot_layer and snapshot_layer.get("snapshot_low_m") is not None else None
        ),
        "snapshot_high_m": (
            snapshot_layer.get("snapshot_high_m")
            if snapshot_layer and snapshot_layer.get("snapshot_high_m") is not None else None
        ),
        "snapshot_genre_lift": (
            snapshot_layer.get("snapshot_genre_lift", 1.0)
            if snapshot_layer else 1.0
        ),
        "snapshot_model_weight": (
            snapshot_layer.get("snapshot_model_weight", 0.0)
            if snapshot_layer else 0.0
        ),
        "snapshot_calibration_support_factor": (
            snapshot_layer.get("snapshot_calibration_support_factor")
            if snapshot_layer else None
        ),
        "snapshot_coverage_ratio": (
            snapshot_layer.get("snapshot_coverage_ratio")
            if snapshot_layer else None
        ),
        "snapshot_model_coverage_ratio": (
            snapshot_layer.get("snapshot_model_coverage_ratio")
            if snapshot_layer else None
        ),
        "snapshot_weight_coverage_signal": (
            snapshot_layer.get("snapshot_weight_coverage_signal")
            if snapshot_layer else None
        ),
        "snapshot_weight_missing_share_signal": (
            snapshot_layer.get("snapshot_weight_missing_share_signal")
            if snapshot_layer else None
        ),
        "snapshot_weight_support_signal": (
            snapshot_layer.get("snapshot_weight_support_signal")
            if snapshot_layer else None
        ),
        "snapshot_same_week_support_floor": (
            snapshot_layer.get("snapshot_same_week_support_floor")
            if snapshot_layer else None
        ),
        "snapshot_days": (
            snapshot_layer.get("snapshot_days", [])
            if snapshot_layer else []
        ),
        "snapshot_same_week_scale": (
            snapshot_layer.get("snapshot_same_week_scale")
            if snapshot_layer else None
        ),
        "snapshot_same_week_anchors": (
            snapshot_layer.get("snapshot_same_week_anchors", [])
            if snapshot_layer else []
        ),
        "snapshot_same_week_day_scales": (
            snapshot_layer.get("snapshot_same_week_day_scales", {})
            if snapshot_layer else {}
        ),
        "snapshot_same_week_scale_source": (
            snapshot_layer.get("snapshot_same_week_scale_source")
            if snapshot_layer else None
        ),
        "snapshot_pickup_profile": (
            snapshot_layer.get("snapshot_pickup_profile", {})
            if snapshot_layer else {}
        ),
        "snapshot_frontload_profile": (
            snapshot_layer.get("snapshot_frontload_profile", {})
            if snapshot_layer else {}
        ),
        "snapshot_amc_market_share_anchor": (
            snapshot_layer.get("snapshot_amc_market_share_anchor", {})
            if snapshot_layer else {}
        ),
        "n_days": n_days,
        "n_theatres_total": n_theatres_total,
        "expected_amc_theatres": expected_amc_theatres,
        "reference_amc_theatres": expected_amc_theatres,
        "ignored_post_weekend_dates": ignored_dates,
        "coverage_ratio": round(coverage_ratio, 3) if coverage_ratio is not None else None,
        "seat_observed_day_share": data_profile["observed_day_share"],
        "seat_missing_day_share": data_profile["missing_day_share"],
        "seat_weighted_coverage_ratio": weighted_coverage_ratio,
        "reported_actual_day_share": reported_actual_share,
        "missing_data_profile": data_profile,
        "raw_coverage_ratio": (
            round(raw_coverage_ratio, 3)
            if raw_coverage_ratio is not None else None
        ),
        "seat_data_quality": round(
            seat_data_quality(
                n_theatres_total,
                n_days,
                coverage_ratio=weighted_coverage_ratio,
            ),
            3,
        ),
        "seat_confidence_low_factor": confidence_interval_factors(
            n_days,
            coverage_ratio=weighted_coverage_ratio,
        )[0],
        "seat_confidence_high_factor": confidence_interval_factors(
            n_days,
            coverage_ratio=weighted_coverage_ratio,
        )[1],
        "national_theatre_count": national_theatre_count,
        "dynamic_amc_share_anchor": dynamic_amc_share_anchor,
        "dynamic_amc_share_anchors": dynamic_amc_share_anchors,
        "avg_showings_per_cinema": round(avg_showings_total, 1),
        "amc_total_weekend": sum(d.get("amc_total", 0) for d in daily_details.values()),
    }
    attach_social_signal_prediction(result, social_data)
    attach_review_signal(result, reviews_data)
    result["audience_type"] = getattr(movie_metadata, "audience_type", "") or ""
    result["reported_previews_withheld_m"] = reported_previews_withheld_m
    result["amc_chain_skew"] = chain_skew
    result["amc_footprint_theatres"] = amc_footprint or None
    result["coverage_reference_amc_theatres"] = coverage_reference_amc_theatres
    result["metadata_missing"] = bool(metadata_missing)
    if cross_chain_volume_value is not None:
        result["cross_chain_volume_share"] = round(cross_chain_volume_value, 4)
        result["cross_chain_volume_applied"] = bool(CROSS_CHAIN_VOLUME_APPLY)
    if cross_chain_share_value is None and cross_chain_volume_value is None:
        # Record WHY the layer is off so a wiring bug is distinguishable from a
        # genuine data-availability fact (see cross_chain_inactive_reason).
        if share_override_resolved is not None:
            result["cross_chain_inactive_reason"] = "per-film share override in metadata"
        elif (getattr(movie_metadata, "audience_type", "") or "") == FAMILY_WALKUP_AUDIENCE:
            result["cross_chain_inactive_reason"] = (
                "family gate: Fandango never sees walk-ups, which dominate family titles")
        else:
            result["cross_chain_inactive_reason"] = cross_chain_inactive_reason(
                movie, cross_chain_data)
    if cross_chain_share_value is not None:
        info = movie_mapping_get(cross_chain_data or {}, movie, {}) or {}
        result["cross_chain_share"] = round(cross_chain_share_value, 4)
        result["cross_chain_share_detail"] = {
            "amc_occ": round(info.get("amc_occ", 0.0), 1),
            "rc_occ": round(info.get("rc_occ", 0.0), 1),
            "amc_rows": info.get("amc_rows", 0),
            "rc_rows": info.get("rc_rows", 0),
            "fleet_share": round(calibrated_amc_market_share(cal), 4),
        }
    if apply_empirical_regression:
        attach_empirical_seat_snapshot_regression(result, cal)
    # After the empirical step (which rebuilds the pre-sales totals from raw
    # basis fields) and before the headline is chosen: the genre and family
    # lifts are the last word on the pre-sales layer.
    # The lift was calibrated on the THURSDAY stage, where pre-sales are the
    # only evidence. Once Friday seats exist the same-week calibration
    # (x1.18 on 2026-09-19) already corrects the pre-sales read from this
    # film's own seats; lifting on top double-counts (Resident Evil Saturday:
    # $70M with, ~$64M without, market at $60-65M). Thursday-only stage only.
    observed_days = set((result.get("daily_details") or {}).keys())
    thursday_stage = observed_days <= {"Thursday"}
    horror = genre_snapshot_lift(movie_metadata) if (HORROR_LIFT_STAGES == "all" or thursday_stage) else 1.0
    family = (family_snapshot_lift(movie_metadata, _family_gate_share(result, snapshot_data, weekend_of))
              if (FAMILY_LIFT_STAGES == "all" or thursday_stage) else 1.0)
    apply_snapshot_lift(result, horror * family)
    apply_regression_snapshot_weekend(result, cal)
    attach_comp_model_prediction(result, cal)
    result["weekend_of"] = weekend_of
    attach_midweek_opening(result, movie, weekend_of, opening_week_data, poly_data)
    # For chain_evidence_forecast: every reported day, including the ones the
    # stage gate withholds from the AMC layers when AMC has no Friday row, and
    # whether the film opened before Friday (its own lane; never read here as
    # a film with Thursday previews).
    result["reported_days_ungated"] = reported_opening_days(movie, ungated_overrides)
    result["opened_before_friday"] = pre_friday_opener(movie, weekend_of, ungated_overrides, poly_data)
    select_regression_prediction(result, cal, apply_stage_model=apply_stage_model)
    # ANNOTATION ONLY. The production forecast deliberately applies no
    # component-disagreement buffer (see select_regression_prediction's
    # docstring), but the profile itself was designed as an operator warning
    # and its print block sat unreachable because nothing ever populated
    # model_component_disagreement. Populate it without touching any number:
    # severity/ratios are recorded and printed, and the effective snapshot
    # weight is reported for visibility, not applied.
    profile = model_component_disagreement_profile(result)
    if profile:
        result["model_component_disagreement"] = profile
        weight = _coverage_value(result.get("snapshot_model_weight"), default=0.0)
        result["snapshot_original_model_weight"] = round(weight, 4)
        result["snapshot_effective_model_weight"] = round(
            weight * (profile.get("snapshot_weight_multiplier") or 1.0), 4)
    result["seat_panel_coverage_ratio"] = seat_panel_coverage_ratio(result.get("daily_details"), cal)
    result["data_outage"] = detect_data_outage(result) or amc_not_read(result.get("daily_details"))
    result.update(window_profile(
        movie, weekend_of, poly_data,
        early_opening=opened_before_friday(movie, weekend_of, daily_actual_overrides)))
    apply_market_frame(result)
    return result


# ── Output ───────────────────────────────────────────────────────────────────

def fmt_m(val):
    """Format millions as $XXX.XM or $X.XM."""
    if val >= 1:
        return f"${val:,.1f}M"
    elif val > 0:
        return f"${val * 1000:,.0f}K"
    return "$0"


def infer_target_metadata_from_title(movie, weekend_of=""):
    """Conservative metadata fallback for obvious franchise titles.

    This keeps the comp/regression layer alive for active markets whose CSV
    metadata has not been entered yet. Only high-confidence title patterns are
    inferred; unknown titles still return None rather than fabricating a genre.
    """
    title = (movie or "").lower()
    rules = [
        (
            ("mandalorian", "grogu", "star wars"),
            {
                "genre": "sci_fi",
                "audience_type": "fan_driven",
                "franchise_type": "franchise",
                "rating": "PG-13",
                "release_scale": "tentpole",
            },
        ),
        (
            ("marvel", "avengers", "spider-man", "spiderman", "x-men"),
            {
                "genre": "superhero",
                "audience_type": "fan_driven",
                "franchise_type": "franchise",
                "rating": "PG-13",
                "release_scale": "tentpole",
            },
        ),
        (
            ("jurassic", "mission: impossible", "mission impossible", "fast furious", "fast & furious"),
            {
                "genre": "action",
                "audience_type": "fan_driven",
                "franchise_type": "franchise",
                "rating": "PG-13",
                "release_scale": "tentpole",
            },
        ),
    ]
    for keywords, fields in rules:
        if any(keyword in title for keyword in keywords):
            return TargetMetadata(
                movie=movie,
                weekend_of=weekend_of or "",
                notes="Title-inferred fallback metadata; replace with verified CSV row.",
                **fields,
            )
    return None


def enrich_target_metadata_with_seat_context(target, pred):
    """Add observed theatre/showing intensity to the comp target metadata."""
    if not target:
        return target
    avg_showings = _positive_float(pred.get("avg_showings_per_cinema")) or 0.0
    release_scale = getattr(target, "release_scale", "") or ""
    if not release_scale:
        n_amc = int(_positive_float(pred.get("n_theatres_total")) or 0)
        if avg_showings >= 6.0 and n_amc >= 350:
            release_scale = "tentpole"
        elif avg_showings >= 4.25 and n_amc >= 300:
            release_scale = "event"
    current_avg_showings = float(getattr(target, "avg_showings_per_cinema", 0) or 0)
    if abs(avg_showings - current_avg_showings) < 0.001 and release_scale == (
        getattr(target, "release_scale", "") or ""
    ):
        return target
    return replace(
        target,
        avg_showings_per_cinema=avg_showings,
        release_scale=release_scale,
    )


def attach_comp_model_prediction(pred, cal, metadata=None, comps=None):
    """Attach the automated seat+historical-comp model to a prediction.

    This is intentionally additive: if metadata or comps are missing, the
    seat-only and Polymarket paths continue unchanged.
    """
    metadata = metadata if metadata is not None else load_movie_metadata()
    comps = comps if comps is not None else load_historical_comps()
    target = metadata_for_movie(pred.get("movie", ""), metadata)
    metadata_source = "csv"
    if not target:
        target = infer_target_metadata_from_title(
            pred.get("movie", ""),
            weekend_of=pred.get("weekend_of", ""),
        )
        metadata_source = "title_inferred" if target else "missing"
    pred["seat_comp_metadata_source"] = metadata_source
    if not target or not comps:
        return None
    target = enrich_target_metadata_with_seat_context(target, pred)
    pred_nat_count = pred.get("national_theatre_count")
    if pred_nat_count and target.national_theatre_count != int(pred_nat_count):
        target = replace(target, national_theatre_count=int(pred_nat_count))
    if pred.get("social_signal"):
        target = _metadata_with_social_signal(target, pred.get("social_signal"))
    pred["seat_comp_release_scale"] = release_scale_for_item(target)
    pred["seat_comp_avg_showings_per_cinema"] = getattr(
        target,
        "avg_showings_per_cinema",
        0.0,
    )

    try:
        day_weights = get_day_weights(cal)
        baseline_thursday_share = float(day_weights.get("Thursday", 0) or 0)
        estimate = estimate_from_prediction(
            pred,
            target,
            comps,
            baseline_thursday_share=baseline_thursday_share,
        )
    except (KeyError, TypeError, ValueError):
        day_weights = get_day_weights(cal)
        baseline_thursday_share = float(day_weights.get("Thursday", 0) or 0)
        has_non_thursday_evidence = any(
            day in (pred.get("daily_details") or {})
            for day in ("Friday", "Saturday", "Sunday")
        )
        if not has_non_thursday_evidence:
            return None
        estimate = estimate_opening_weekend_from_thursday(
            1.0,
            target,
            comps,
            baseline_thursday_share=baseline_thursday_share,
        )

    local_share = learned_local_thursday_share(
        cal,
        exclude_movie=pred.get("movie", ""),
        target_metadata=target,
        metadata=metadata,
    )
    external_thursday_share = (
        estimate.audience_adjusted_thursday_share
        or estimate.weighted_thursday_share
    )
    thursday_share = external_thursday_share
    local_weight = 0.0
    if local_share:
        local_weight = min(
            MAX_LOCAL_THURSDAY_SHARE_WEIGHT,
            local_share["n"] / (local_share["n"] + LOCAL_THURSDAY_SHARE_PRIOR_SAMPLES),
        )
        thursday_share = (
            external_thursday_share * (1 - local_weight)
            + local_share["share"] * local_weight
        )

    model = _seat_comp_model_from_available_days(
        pred,
        estimate,
        thursday_share=thursday_share,
        audience_factor=estimate.audience_regression_factor,
    )

    pred["seat_comp_mid_m"] = model["mid_m"]
    pred["seat_comp_low_m"] = model["low_m"]
    pred["seat_comp_high_m"] = model["high_m"]
    pred["seat_comp_basis"] = model["basis"]
    pred["seat_comp_evidence_m"] = model["evidence_m"]
    pred["seat_comp_evidence_share"] = model["evidence_share"]
    has_thursday_evidence = "Thursday" in (pred.get("daily_details") or {})
    pred["seat_comp_has_thursday_evidence"] = has_thursday_evidence
    pred["seat_comp_thursday_gross_m"] = (
        estimate.thursday_gross_m if has_thursday_evidence else None
    )
    pred["seat_comp_thursday_share"] = thursday_share
    pred["seat_comp_external_thursday_share"] = external_thursday_share
    pred["seat_comp_raw_external_thursday_share"] = estimate.weighted_thursday_share
    pred["seat_comp_target_release_scale"] = estimate.target_release_scale
    if estimate.audience_regression_n:
        features = estimate.audience_regression_features or {}
        model_features = set(
            feature.strip()
            for feature in str(features.get("model_features") or "").split(",")
            if feature.strip()
        )
        feature_parts = []
        if features.get("imdb_rating"):
            feature_parts.append(f"IMDb {features['imdb_rating']:.1f}")
        if features.get("rt_audience_score"):
            feature_parts.append(f"RT audience {features['rt_audience_score']:.0f}%")
        if features.get("social_media_universe_m"):
            feature_parts.append(f"RelishMix SMU {features['social_media_universe_m']:.0f}M")
            if COMPS_IN_FORECAST and "log_social_media_universe_m" in model_features:
                pred["social_signal_model_integrated"] = True
        if features.get("social_sentiment_score"):
            feature_parts.append(f"social sentiment {features['social_sentiment_score']:+.2f}")
            if COMPS_IN_FORECAST and "social_sentiment_score" in model_features:
                pred["social_signal_model_integrated"] = True
        if features.get("social_buzz_score"):
            feature_parts.append(f"social buzz {features['social_buzz_score']:+.2f}")
            if COMPS_IN_FORECAST and "social_buzz_score" in model_features:
                pred["social_signal_model_integrated"] = True
        if features.get("national_theatre_count"):
            feature_parts.append(f"{int(features['national_theatre_count']):,} theatres")
            if COMPS_IN_FORECAST and "release_footprint_factor" in model_features:
                pred["theatre_count_model_integrated"] = True
        pred["seat_comp_audience_factor"] = estimate.audience_regression_factor
        pred["seat_comp_audience_regression_n"] = estimate.audience_regression_n
        pred["seat_comp_audience_regression_r2"] = estimate.audience_regression_r2
        pred["seat_comp_audience_raw_factor"] = features.get("regression_raw_factor")
        pred["seat_comp_audience_fit_weight"] = features.get("regression_fit_weight")
        pred["seat_comp_audience_features"] = ", ".join(feature_parts)
    if local_share:
        pred["seat_comp_local_thursday_share"] = local_share["share"]
        pred["seat_comp_local_thursday_n"] = local_share["n"]
        pred["seat_comp_local_thursday_weight"] = local_weight
    pred["seat_comp_daily_shares"] = estimate.daily_shares
    pred["seat_comp_daily_m"] = {
        day: model["mid_m"] * share
        for day, share in estimate.daily_shares.items()
    }
    pred["seat_comp_top_comps"] = [
        {
            "movie": comp.movie,
            "thursday_share": comp.thursday_share,
            "has_daily_breakdown": comp.has_daily_breakdown,
            "weight": estimate.weights.get(comp.movie, 0),
        }
        for comp in estimate.comps[:5]
    ]

    adjusted = coverage_adjusted_comp_model(pred, model, estimate)
    if adjusted:
        pred["seat_comp_prior_mid_m"] = adjusted["prior_mid_m"]
        pred["seat_comp_prior_low_m"] = adjusted["prior_low_m"]
        pred["seat_comp_prior_high_m"] = adjusted["prior_high_m"]
        pred["seat_comp_prior_weight"] = adjusted["prior_weight"]
        pred["seat_comp_observed_weight"] = adjusted["seat_weight"]
        pred["seat_comp_prior_disagreement_m"] = adjusted["disagreement_m"]
        pred["seat_comp_prior_raw_mid_m"] = getattr(
            estimate,
            "raw_prior_weekend_mid_m",
            adjusted["prior_mid_m"],
        )
        pred["seat_comp_prior_footprint_factor"] = getattr(
            estimate,
            "prior_footprint_factor",
            1.0,
        )
        pred["seat_comp_adjusted_mid_m"] = adjusted["mid_m"]
        pred["seat_comp_adjusted_low_m"] = adjusted["low_m"]
        pred["seat_comp_adjusted_high_m"] = adjusted["high_m"]
        pred["seat_comp_adjusted_basis"] = f"{model['basis']} + coverage prior"

    pred["comp_blended_m"] = pred.get("seat_comp_adjusted_mid_m", pred["seat_comp_mid_m"])
    pred["comp_blend_low_m"] = pred.get("seat_comp_adjusted_low_m", pred["seat_comp_low_m"])
    pred["comp_blend_high_m"] = pred.get("seat_comp_adjusted_high_m", pred["seat_comp_high_m"])
    pred["comp_w_model"] = 1.0
    pred["comp_w_poly"] = 0.0

    pred["comp_model_excluded"] = not COMPS_IN_FORECAST
    primary = seat_primary_ensemble(pred) if COMPS_IN_FORECAST else None
    if primary:
        pred["seat_primary_mid_m"] = primary["mid_m"]
        pred["seat_primary_low_m"] = primary["low_m"]
        pred["seat_primary_high_m"] = primary["high_m"]
        pred["seat_primary_w_direct"] = primary["w_direct"]
        pred["seat_primary_w_comp"] = primary["w_comp"]
        pred["seat_primary_disagreement_m"] = primary["disagreement_m"]
        if primary.get("inferred_metadata_comp_cap") is not None:
            pred["seat_primary_inferred_metadata_comp_cap"] = (
                primary["inferred_metadata_comp_cap"]
            )
        pred["blended_m"] = primary["mid_m"]
        pred["blend_low_m"] = primary["low_m"]
        pred["blend_high_m"] = primary["high_m"]
        w_seat, w_poly = 1.0, 0.0
        pred["w_seat"] = w_seat
        pred["w_poly"] = w_poly
    select_regression_prediction(pred, cal)
    return estimate


def _movie_matches(a, b):
    a = (a or "").strip().lower()
    b = (b or "").strip().lower()
    if not a or not b:
        return False
    return a in b or b in a


def _metadata_matches_local_share(target_metadata, entry_metadata):
    if not target_metadata or not entry_metadata:
        return False
    return bool(
        target_metadata.audience_type
        and target_metadata.audience_type == entry_metadata.audience_type
    )


def learned_local_thursday_share(cal, exclude_movie="", target_metadata=None,
                                 metadata=None):
    """Estimate Thursday/weekend share from settled local seat predictions.

    Uses our own recorded Thursday seat-implied grosses divided by the settled
    actual opening weekend. The target movie is excluded to prevent replay
    leakage after actuals have been recorded.
    """
    all_values = []
    matched_values = []
    saw_entry_metadata = False
    for item in (cal or {}).get("history", []):
        entry_movie = item.get("movie", "")
        if _movie_matches(exclude_movie, entry_movie):
            continue
        entry_metadata = None
        if target_metadata is not None and metadata:
            entry_metadata = metadata_for_movie(entry_movie, metadata)
            if entry_metadata:
                saw_entry_metadata = True
        actual = model_window_actual(item)      # paired with Thu-Sun predictions
        daily_predictions = item.get("daily_predictions") or {}
        thursday = daily_predictions.get("Thursday")
        if not thursday:
            raw_daily = item.get("raw_daily_predictions") or {}
            thursday = raw_daily.get("Thursday")
        try:
            actual = float(actual or 0)
            thursday = float(thursday or 0)
        except (TypeError, ValueError):
            continue
        if actual <= 0 or thursday <= 0:
            continue
        share = thursday / actual
        if 0.02 <= share <= 0.35:
            all_values.append(share)
            if _metadata_matches_local_share(target_metadata, entry_metadata):
                matched_values.append(share)

    values = matched_values if saw_entry_metadata else all_values
    if not values:
        return None
    return {
        "share": statistics.median(values),
        "n": len(values),
    }


def _weighted_quantile_pairs(values, quantile):
    if not values:
        return 0.0
    ordered = sorted(values, key=lambda item: item[0])
    total_weight = sum(weight for _, weight in ordered)
    if total_weight <= 0:
        return ordered[len(ordered) // 2][0]
    threshold = total_weight * quantile
    running = 0.0
    for value, weight in ordered:
        running += weight
        if running >= threshold:
            return value
    return ordered[-1][0]


def _weighted_geomean_ratio(values):
    """Weighted geometric mean for bounded multiplicative ratios."""
    if not values:
        return None
    total_weight = sum(weight for _, weight, _ in values)
    if total_weight <= 0:
        return None
    return exp(
        sum(log(max(ratio, 1e-9)) * weight for ratio, weight, _ in values)
        / total_weight
    )


def _metadata_preview_similarity(target_metadata, entry_metadata):
    """0-1 similarity for local preview-seat residuals."""
    if not target_metadata or not entry_metadata:
        return 0.0
    score = 0.0
    total = 0.0
    for attr, weight in (
        ("genre", 0.45),
        ("audience_type", 0.35),
        ("franchise_type", 0.12),
        ("rating", 0.08),
    ):
        total += weight
        target_val = getattr(target_metadata, attr, None)
        entry_val = getattr(entry_metadata, attr, None)
        if target_val and entry_val and target_val == entry_val:
            score += weight
    return score / total if total else 0.0


def learned_preview_seat_residual(cal, day_name, exclude_movie="",
                                  target_metadata=None, metadata=None):
    """Learn a same-day actual/seat residual for Thursday previews.

    Day scale factors already learn broad per-day bias. This layer only learns
    the residual left after the stored day prediction for a settled movie. It is
    applied before reported same-week actual overrides, so a known Thursday
    preview still wins, while future movies can benefit from prior local misses.
    """
    if day_name != "Thursday" or not cal:
        return None

    global_values = []
    similar_values = []
    saw_entry_metadata = False
    for entry in (cal or {}).get("history", [])[-30:]:
        if not _actual_status_is_final(entry):
            continue
        entry_movie = entry.get("movie", "")
        if _movie_matches(exclude_movie, entry_movie):
            continue
        daily_actuals = independent_daily_actuals(entry)
        daily_predictions = entry.get("daily_predictions") or {}
        raw_daily_predictions = entry.get("raw_daily_predictions") or {}
        actual = _positive_float(daily_actuals.get(day_name))
        raw_predicted = _positive_float(raw_daily_predictions.get(day_name))
        if raw_predicted:
            predicted = raw_predicted * get_day_scale(cal, day_name)
        else:
            predicted = _positive_float(daily_predictions.get(day_name))
        if not actual or not predicted:
            continue

        coverage = _coverage_value(
            (entry.get("daily_coverage_ratios") or {}).get(day_name),
            default=0.0,
        )
        if coverage < MIN_DAILY_CALIBRATION_COVERAGE:
            continue

        ratio = _clamp(
            actual / predicted,
            PREVIEW_SEAT_RESIDUAL_RATIO_MIN,
            PREVIEW_SEAT_RESIDUAL_RATIO_MAX,
        )
        version = entry.get("model_version")
        if not version:
            version_weight = RESIDUAL_LEGACY_MODEL_VERSION_WEIGHT
        elif version == MODEL_VERSION:
            version_weight = RESIDUAL_SAME_MODEL_VERSION_WEIGHT
        else:
            version_weight = RESIDUAL_DIFFERENT_MODEL_VERSION_WEIGHT
        base_weight = coverage * version_weight
        if base_weight <= 0:
            continue

        global_values.append((ratio, base_weight, entry))

        similarity = 0.0
        if target_metadata is not None and metadata:
            entry_metadata = metadata_for_movie(entry_movie, metadata)
            if entry_metadata:
                saw_entry_metadata = True
                similarity = _metadata_preview_similarity(target_metadata, entry_metadata)
        if similarity > 0:
            similar_values.append((ratio, base_weight * similarity, entry))

    source_values = similar_values if saw_entry_metadata and similar_values else global_values
    if len(source_values) < PREVIEW_SEAT_RESIDUAL_MIN_OBS:
        return None

    raw_factor = _weighted_geomean_ratio(source_values)
    if raw_factor is None:
        return None
    total_weight = sum(weight for _, weight, _ in source_values)
    strength = min(
        PREVIEW_SEAT_RESIDUAL_MAX_STRENGTH,
        total_weight / (total_weight + PREVIEW_SEAT_RESIDUAL_PRIOR_WEIGHT),
    )
    factor = 1.0 + (raw_factor - 1.0) * strength
    factor = _clamp(
        factor,
        PREVIEW_SEAT_RESIDUAL_FACTOR_MIN,
        PREVIEW_SEAT_RESIDUAL_FACTOR_MAX,
    )
    if abs(factor - 1.0) < 0.005:
        return None

    return {
        "day": day_name,
        "factor": factor,
        "raw_factor": raw_factor,
        "strength": strength,
        "n": len(source_values),
        "effective_weight": total_weight,
        "source": "matched-local-preview-history" if source_values is similar_values else "local-preview-history",
        "examples": [
            {
                "movie": entry.get("movie"),
                "ratio": ratio,
                "weight": weight,
            }
            for ratio, weight, entry in sorted(
                source_values,
                key=lambda item: item[1],
                reverse=True,
            )[:5]
        ],
    }


def _seat_comp_model_from_available_days(pred, estimate, thursday_share=None, audience_factor=1.0):
    """Project weekend from the latest observed seat data plus comp shape.

    Public daily grosses report Friday as Friday+previews, so once Friday seat
    data exists this uses (Thursday + Friday) against the comp's reported
    Friday share. If Thursday is missing, Friday seat data is compared against
    pure Friday share by removing previews from the reported Friday comp share.
    Saturday and Sunday are added as they become available.
    """
    details = pred.get("daily_details", {})
    thursday_share = thursday_share or estimate.weighted_thursday_share

    def day_domestic_m(day):
        return (details.get(day, {}).get("domestic_mid", 0) or 0) / 1_000_000

    if "Thursday" in details:
        evidence_m = day_domestic_m("Thursday")
        basis = "Thursday"
        share_adjustment_factor = 1.0
        share_values = [
            (comp.thursday_share, estimate.weights.get(comp.movie, 0))
            for comp in estimate.comps
            if comp.thursday_share > 0
        ]
        evidence_share = thursday_share

        if "Friday" in details and estimate.daily_shares.get("Friday"):
            evidence_m = (
                details["Thursday"]["domestic_mid"]
                + details["Friday"]["domestic_mid"]
            ) / 1_000_000
            basis = "reported Friday"
            share_values = [
                (comp.daily_shares["Friday"], estimate.weights.get(comp.movie, 0))
                for comp in estimate.comps
                if comp.daily_shares.get("Friday")
            ]
            evidence_share = estimate.daily_shares["Friday"]
            share_adjustment_factor = audience_factor

        if "Saturday" in details and estimate.daily_shares.get("Saturday"):
            evidence_m = (
                details["Thursday"]["domestic_mid"]
                + details.get("Friday", {}).get("domestic_mid", 0)
                + details["Saturday"]["domestic_mid"]
            ) / 1_000_000
            basis = "reported Friday+Saturday"
            share_values = [
                (
                    comp.daily_shares["Friday"] + comp.daily_shares["Saturday"],
                    estimate.weights.get(comp.movie, 0),
                )
                for comp in estimate.comps
                if comp.daily_shares.get("Friday") and comp.daily_shares.get("Saturday")
            ]
            evidence_share = estimate.daily_shares["Friday"] + estimate.daily_shares["Saturday"]
            share_adjustment_factor = audience_factor

        if "Sunday" in details and estimate.daily_shares.get("Sunday"):
            evidence_m = (
                details["Thursday"]["domestic_mid"]
                + details.get("Friday", {}).get("domestic_mid", 0)
                + details.get("Saturday", {}).get("domestic_mid", 0)
                + details["Sunday"]["domestic_mid"]
            ) / 1_000_000
            basis = "reported full weekend"
            share_values = [
                (sum(comp.daily_shares.values()), estimate.weights.get(comp.movie, 0))
                for comp in estimate.comps
                if comp.has_daily_breakdown
            ]
            evidence_share = sum(estimate.daily_shares.values())
            share_adjustment_factor = 1.0
    else:
        evidence_m = 0.0
        evidence_share = 0.0
        share_adjustment_factor = audience_factor
        basis_days = []
        if "Friday" in details and estimate.daily_shares.get("Friday"):
            friday_share = max(
                0.0,
                estimate.daily_shares["Friday"] - estimate.weighted_thursday_share,
            )
            if friday_share > 0:
                evidence_m += day_domestic_m("Friday")
                evidence_share += friday_share
                basis_days.append("Friday")
        for day in ("Saturday", "Sunday"):
            if day in details and estimate.daily_shares.get(day):
                evidence_m += day_domestic_m(day)
                evidence_share += estimate.daily_shares[day]
                basis_days.append(day)

        share_values = []
        if evidence_m > 0 and evidence_share > 0:
            for comp in estimate.comps:
                share = 0.0
                if "Friday" in details and comp.daily_shares.get("Friday"):
                    share += max(0.0, comp.daily_shares["Friday"] - comp.thursday_share)
                for day in ("Saturday", "Sunday"):
                    if day in details and comp.daily_shares.get(day):
                        share += comp.daily_shares[day]
                if share > 0:
                    share_values.append((share, estimate.weights.get(comp.movie, 0)))
        basis = (
            f"{basis_days[0]} only"
            if len(basis_days) == 1
            else f"{'+'.join(basis_days)} only"
        )

    if not share_values or evidence_share <= 0:
        base_mid = estimate.audience_adjusted_mid_m or estimate.mid_m
        base_low = estimate.low_m * audience_factor
        base_high = estimate.high_m * audience_factor
        return {
            "mid_m": base_mid,
            "low_m": min(base_low, base_high),
            "high_m": max(base_low, base_high),
            "basis": "historical comp prior",
            "evidence_m": estimate.thursday_gross_m,
            "evidence_share": thursday_share,
        }

    if evidence_share >= 0.99:
        share_adjustment_factor = 1.0
    share_adjustment_factor = max(float(share_adjustment_factor or 1.0), 0.01)
    adjusted_evidence_share = evidence_share / share_adjustment_factor
    adjusted_share_values = [
        (share / share_adjustment_factor, weight)
        for share, weight in share_values
    ]

    mid_m = evidence_m / adjusted_evidence_share
    low_share = _weighted_quantile_pairs(adjusted_share_values, 0.75)
    high_share = _weighted_quantile_pairs(adjusted_share_values, 0.25)
    thursday_interval_factor = (
        audience_factor
        if basis == "Thursday" and share_adjustment_factor == 1.0
        else 1.0
    )
    low_m = (evidence_m / low_share) * thursday_interval_factor if low_share else mid_m
    high_m = (evidence_m / high_share) * thursday_interval_factor if high_share else mid_m
    return {
        "mid_m": mid_m,
        "low_m": min(low_m, high_m),
        "high_m": max(low_m, high_m),
        "basis": basis,
        "evidence_m": evidence_m,
        "evidence_share": adjusted_evidence_share,
    }


def print_prediction(pred, verbose=False):
    """Pretty-print a movie prediction."""
    movie = pred["movie"]
    print(f"\n  {movie.upper()}")
    print(f"  {'─' * len(movie)}")
    if pred.get("excluded_daily_details"):
        print("  Unusable seat days omitted: " + ", ".join(pred["excluded_daily_details"]))
    if pred.get("metadata_missing"):
        # Configuration warning first: a missing metadata row silently disables
        # the broad_family cross-chain gate (PAW Patrol recorded -36% this way),
        # the audience-aware Friday multiplier and genre handling.
        print("  \u26a0\ufe0f  NO AUDIENCE METADATA for this film — the broad_family "
              "cross-chain gate, audience-aware Friday multiplier and genre "
              "handling are all inactive. Add a row to movie-metadata.csv.")
    if pred.get("cross_chain_volume_share") is not None:
        applied = "APPLIED" if pred.get("cross_chain_volume_applied") else "log-only, validating on this weekend's actual"
        print(f"  Cross-chain VOLUME share: {pred['cross_chain_volume_share']:.1%} ({applied})")
    skew = pred.get("amc_chain_skew")
    if skew and skew.get("share") is not None:
        print(f"  Sub-fleet AMC release: {skew['amc_theatres']} AMC theatres "
              f"({skew['amc_fraction']:.0%} of fleet) vs {skew['cinemark_theatres']} Cinemark "
              f"({skew['cinemark_fraction']:.0%}) -> AMC share x{skew['multiplier']:.2f} "
              f"({skew['base_share']:.1%} -> {skew['share']:.1%})")
    if pred.get("cross_chain_share") is not None:
        d = pred.get("cross_chain_share_detail") or {}
        print(f"  Cross-chain share: {pred['cross_chain_share']:.1%} "
              f"(AMC occ {d.get('amc_occ', 0):.1f}% vs Regal/Cinemark {d.get('rc_occ', 0):.1f}%"
              f" on {d.get('rc_rows', 0)} rows; fleet {d.get('fleet_share', 0):.1%})")
    elif pred.get("cross_chain_inactive_reason"):
        # A silent fallback to the fleet prior is how both the archive-blind
        # loader and the wrong-weekend wiring hid for days. Say it out loud.
        print(f"  Cross-chain share: INACTIVE (using fleet prior) — "
              f"{pred['cross_chain_inactive_reason']}")

    cc = pred.get("chain_census")
    if cc:
        print(f"  Chain census (every chain's counted seats, pooled; weight {cc['weight']:.0%}"
              f"{', carried x%.2f to projected days' % cc['carry_factor'] if cc.get('carry_factor', 1.0) != 1.0 else ''}):")
        for day, v in cc["days"].items():
            parts = []
            for ch in ("AMC", "CNMK", "REGL", "ALMO", "HARK", "WEBD"):
                c = (v.get("chains") or {}).get(ch)
                if c:
                    flag = "" if c.get("present") else "*"
                    parts.append(f"{ch} ${c['dollars_m']:.2f}M->${c['national_m']:.1f}M{flag}")
            print(f"    {day[:3]}: pooled ${v['pooled_m']:.2f}M (share {v['pooled_share']:.0%}) vs model "
                  f"${v['model_m']:.2f}M -> x{v['factor']:.2f}  | " + "; ".join(parts))
        print("    (* = partial read, reported only, not pooled)")
    elif pred.get("chain_census_error"):
        print(f"  Chain census: unavailable ({pred['chain_census_error']})")

    # Seat-based
    days_str = ", ".join(
        day for day in OPENING_WEEKEND_DAYS
        if day in pred["daily_estimates"]
    )
    n_th = pred["n_theatres_total"]
    nat = pred.get("national_theatre_count")
    nat_str = f", {nat:,} national" if nat else ""
    ref = pred.get("expected_amc_theatres")
    quality = pred.get("seat_data_quality")
    model_quality_str = (
        f" (ref {ref}, quality {quality:.0%})"
        if ref and quality is not None else ""
    )
    shows_str = f", ~{pred.get('avg_showings_per_cinema', 0):.1f} showings/cinema" if pred.get('avg_showings_per_cinema') else ""
    print(f"  Model 1 seat-only: {fmt_m(pred['seat_mid_m']):>7}  "
          f"({fmt_m(pred['seat_low_m'])} - {fmt_m(pred['seat_high_m'])})")
    print(f"    Data: {n_th} AMC theatres{model_quality_str}{nat_str}, "
          f"{pred['n_days']} day(s) [{days_str}]{shows_str}")
    profile = pred.get("missing_data_profile") or {}
    missing_days = profile.get("missing_days") or []
    missing_tz_days = profile.get("missing_timezone_days") or []
    partial_daypart_days = profile.get("partial_daypart_days") or []
    if missing_days or missing_tz_days or partial_daypart_days:
        coverage = pred.get("seat_weighted_coverage_ratio")
        coverage_str = f"{coverage:.0%}" if coverage is not None else "n/a"
        print(f"    Completeness: {profile.get('observed_day_share', 0):.0%} day-share, "
              f"{coverage_str} weighted seat coverage"
              f"{'; missing ' + '/'.join(missing_days) if missing_days else ''}"
              f"{'; missing TZ on ' + '/'.join(missing_tz_days) if missing_tz_days else ''}"
              f"{'; partial daypart on ' + '/'.join(partial_daypart_days) if partial_daypart_days else ''}")

    # Per-day breakdown
    for day, details in sorted(pred["daily_details"].items(),
                                key=lambda x: x[1]["date"]):
        amc_total = _positive_float(details.get("amc_total")) or 0.0
        sampled_amc_total = _positive_float(
            details.get("sampled_amc_total", amc_total)
        ) or 0.0
        amc_m = amc_total / 1_000_000
        sampled_amc_m = sampled_amc_total / 1_000_000
        sample_norm = details.get("sample_normalization_factor", 1.0)
        raw_dom_m = details.get("raw_domestic_mid", details["domestic_mid"]) / 1_000_000
        dom_m = details["domestic_mid"] / 1_000_000
        day_scale = details.get("day_scale", 1.0)
        spd = details.get("avg_showings_per_cinema", 0)
        coverage = details.get("coverage_ratio")
        effective_coverage = details.get("effective_coverage_ratio")
        coverage_str = (
            f", {coverage:.0%} sample coverage"
            if coverage is not None and coverage < 0.95 else ""
        )
        if (
            effective_coverage is not None
            and coverage is not None
            and effective_coverage < coverage - 0.005
        ):
            coverage_str += f", {effective_coverage:.0%} effective"
        missing_tz = details.get("missing_timezones") or []
        missing_tz_str = f", missing TZ {'/'.join(missing_tz)}" if missing_tz else ""
        day_model = fmt_m(dom_m)
        if abs(day_scale - 1.0) >= 0.005:
            day_model = f"{fmt_m(raw_dom_m)} × {day_scale:.3f} = {fmt_m(dom_m)}"
        daypart_str = ""
        if details.get("daypart_adjusted_evening_to_daily"):
            base_ev = details.get("base_evening_to_daily", details.get("evening_to_daily", 1.0))
            adj_ev = details.get("evening_to_daily", base_ev)
            daypart_str = f", daypart {base_ev:.1f}x→{adj_ev:.1f}x"
        elif details.get("partial_regular_daypart"):
            daypart_str = ", partial daypart"
        footprint_factor = details.get("national_footprint_factor", 1.0)
        footprint_note = ""
        preview_factor = details.get("preview_seat_residual_factor", 1.0)
        preview_note = ""
        if abs(preview_factor - 1.0) >= 0.005:
            preview_note = (
                f", preview residual x{preview_factor:.3f}"
                f" n={details.get('preview_seat_residual_n', 0)}"
            )
        if details.get("actual_override"):
            source = details.get("actual_override_source") or "reported"
            day_model = f"reported actual {fmt_m(dom_m)} ({source})"
        elif details.get("same_week_actual_amc_ratio_factor"):
            pre_amc_m = (
                details.get("pre_same_week_actual_amc_ratio_domestic_mid", details["raw_domestic_mid"])
                / 1_000_000
            )
            amc_blend_m = details.get("raw_domestic_mid", details["domestic_mid"]) / 1_000_000
            day_model = (
                f"{fmt_m(pre_amc_m)} → same-week AMC-gross "
                f"raw {fmt_m(amc_blend_m)}"
            )
            if abs(day_scale - 1.0) >= 0.005:
                day_model = f"{day_model} → calibrated {fmt_m(dom_m)}"
            if nat and abs(footprint_factor - 1.0) >= 0.005:
                footprint_note = f", footprint {footprint_factor:.3f}"
        elif details.get("same_week_actual_seat_scale_factor"):
            pre_scale_m = (
                details.get("pre_same_week_actual_scale_domestic_mid", details["raw_domestic_mid"])
                / 1_000_000
            )
            scale_blend_m = details.get("raw_domestic_mid", details["domestic_mid"]) / 1_000_000
            day_model = (
                f"{fmt_m(pre_scale_m)} → same-week seat-scale "
                f"{fmt_m(scale_blend_m)}"
            )
            if abs(day_scale - 1.0) >= 0.005:
                day_model = f"{day_model} → calibrated {fmt_m(dom_m)}"
            if nat and abs(footprint_factor - 1.0) >= 0.005:
                footprint_note = f", footprint {footprint_factor:.3f}"
        elif details.get("same_week_actual_seat_ratio_factor"):
            pre_ratio_m = (
                details.get("pre_same_week_actual_ratio_domestic_mid", details["raw_domestic_mid"])
                / 1_000_000
            )
            ratio_blend_m = details.get("raw_domestic_mid", details["domestic_mid"]) / 1_000_000
            ratio_daily_m = (
                details.get("same_week_actual_seat_ratio_daily_mid")
                or details.get("same_week_actual_seat_ratio_mid")
                or details["domestic_mid"]
            ) / 1_000_000
            day_model = (
                f"{fmt_m(pre_ratio_m)} → same-week seat-ratio "
                f"{fmt_m(ratio_daily_m)}"
            )
            if abs(day_scale - 1.0) >= 0.005:
                day_model = (
                    f"{day_model} (raw {fmt_m(ratio_blend_m)}) "
                    f"→ calibrated {fmt_m(dom_m)}"
                )
            if nat and abs(footprint_factor - 1.0) >= 0.005:
                footprint_note = f", footprint {footprint_factor:.3f}"
        elif nat and abs(footprint_factor - 1.0) >= 0.005:
            pre_footprint_m = (
                details.get("pre_footprint_domestic_mid", details["domestic_mid"])
                / 1_000_000
            )
            post_footprint_m = pre_footprint_m * footprint_factor
            if abs(day_scale - 1.0) >= 0.005:
                day_model = (
                    f"{fmt_m(pre_footprint_m)} × footprint {footprint_factor:.3f} "
                    f"= {fmt_m(post_footprint_m)} × {day_scale:.3f} = {fmt_m(dom_m)}"
                )
            else:
                day_model = (
                    f"{fmt_m(pre_footprint_m)} × footprint {footprint_factor:.3f} "
                    f"= {fmt_m(dom_m)}"
                )
            footprint_note = f", footprint {footprint_factor:.3f}"
        full_day_window_coverage = details.get("full_day_window_coverage_ratio")
        full_day_window_str = ""
        if day in {"Saturday", "Sunday"} and full_day_window_coverage is not None:
            full_day_window_str = f", full-window theatres {full_day_window_coverage:.0%}"
            scheduled_full_day = details.get("scheduled_full_day_window_coverage_ratio")
            if scheduled_full_day is not None:
                source = details.get("scheduled_daypart_source")
                source_str = f" via {source}" if source else ""
                full_day_window_str += (
                    f", scheduled early theatres {scheduled_full_day:.0%}{source_str}"
                )
            daypart_factor = details.get("daypart_coverage_factor")
            if daypart_factor is not None and daypart_factor < 0.995:
                full_day_window_str += f", daypart coverage {daypart_factor:.0%}"
            elif (
                scheduled_full_day is not None
                and full_day_window_coverage < WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE
                and scheduled_full_day < WEEKEND_FULL_DAY_MIN_THEATRE_COVERAGE
            ):
                full_day_window_str += ", schedule-limited"
        share_note = ""
        if details.get("actual_override") and details.get("seat_model_actual_scale"):
            share_note = (
                f", seat scale x{details['seat_model_actual_scale']:.2f} "
                "from reported actual"
            )
        elif details.get("same_week_actual_amc_ratio_factor"):
            share_note = (
                f", same-week AMC-gross blend x"
                f"{details['same_week_actual_amc_ratio_factor']:.2f} "
                f"({details.get('same_week_actual_amc_ratio_weight', 0):.0%} weight) "
                f"from {details.get('same_week_actual_amc_ratio_anchor_day')} actual"
            )
        elif details.get("same_week_actual_seat_scale_factor"):
            share_note = (
                f", same-week seat scale x"
                f"{details['same_week_actual_seat_scale_factor']:.2f} "
                f"from {details.get('same_week_actual_seat_scale_anchor_day')} actual"
            )
        elif details.get("same_week_actual_seat_ratio_factor"):
            share_note = (
                f", same-week seat-ratio blend x"
                f"{details['same_week_actual_seat_ratio_factor']:.2f} "
                f"({details.get('same_week_actual_seat_ratio_weight', 0):.0%} weight) "
                f"from {details.get('same_week_actual_seat_ratio_anchor_day')} actual"
            )
        elif details.get("amc_market_share_source") == "same_week_actual_anchor":
            share_note = (
                f", AMC share {details.get('amc_market_share_used', 0):.1%} "
                f"from {details.get('amc_market_share_anchor_day')} actual"
            )
        amc_input = f"AMC {fmt_m(amc_m)}"
        if abs(sample_norm - 1.0) >= 0.005:
            amc_input = (
                f"sample AMC {fmt_m(sampled_amc_m)} × {sample_norm:.3f} "
                f"= AMC {fmt_m(amc_m)}"
            )
        if details.get("actual_override"):
            implied_m = (
                details.get(
                    "seat_implied_scaled_domestic_mid",
                    details.get("seat_implied_domestic_mid"),
                )
                or 0
            )
            if implied_m:
                amc_input = f"seat-implied {fmt_m(implied_m / 1_000_000)}"
            elif details.get("reported_actual_without_seat_rows"):
                amc_input = "reported actual input"
            else:
                amc_input = f"seat-implied {fmt_m(dom_m)}"
        excluded_note = ""
        if details.get("excluded_from_weekend"):
            excluded_note = (
                f"  ⚠️  NOT COUNTED in the weekend total "
                f"({details.get('excluded_reason', 'below the regression coverage floor')}); "
                f"the weekend is extrapolated from the other days"
            )
        print(f"    {day} ({details['date']}): "
              f"{amc_input} → day {day_model} "
              f"[{details['n_theatres']} theatres{coverage_str}, {spd:.1f} showings/cinema"
              f"{full_day_window_str}"
              f"{daypart_str}"
              f"{footprint_note}"
              f"{preview_note}"
              f"{share_note}"
              f"{missing_tz_str}"
              f"{', ' + str(details.get('n_no_data')) + ' no data' if details.get('n_no_data') else ''}]"
              f"{excluded_note}")

    # Seat + historical comps are diagnostics unless COMPS_IN_FORECAST is enabled.
    comps_visible = (
        pred.get("seat_comp_mid_m") is not None
        and not pred.get("comp_model_excluded")
    )
    if pred.get("seat_comp_mid_m") is not None and pred.get("comp_model_excluded") and verbose:
        print(f"  Comp diagnostic excluded from forecast: "
              f"{fmt_m(pred['seat_comp_mid_m'])} "
              f"({fmt_m(pred['seat_comp_low_m'])} - {fmt_m(pred['seat_comp_high_m'])})")
    if comps_visible:
        print(f"  Model 2 seat+comp: {fmt_m(pred['seat_comp_mid_m']):>7}  "
              f"({fmt_m(pred['seat_comp_low_m'])} - {fmt_m(pred['seat_comp_high_m'])})")
        print(f"    Basis: {pred['seat_comp_basis']} "
              f"{fmt_m(pred['seat_comp_evidence_m'])} / {pred['seat_comp_evidence_share']:.1%}")
        share_bits = [f"external comps {pred['seat_comp_external_thursday_share']:.1%}"]
        if pred.get("seat_comp_local_thursday_share") is not None:
            share_bits.append(
                f"local seat history {pred['seat_comp_local_thursday_share']:.1%} "
                f"n={pred['seat_comp_local_thursday_n']} "
                f"w={pred['seat_comp_local_thursday_weight']:.0%}"
            )
        if pred.get("seat_comp_has_thursday_evidence"):
            print(f"    Seat-implied Thu: {fmt_m(pred['seat_comp_thursday_gross_m'])}; "
                  f"Thu share used: {pred['seat_comp_thursday_share']:.1%} "
                  f"({'; '.join(share_bits)})")
        else:
            print(f"    No Thursday seat data; using comp daily-shape shares "
                  f"({'; '.join(share_bits)})")
        if pred.get("seat_comp_release_scale"):
            avg_shows = pred.get("seat_comp_avg_showings_per_cinema") or 0
            print(
                f"    Comp release profile: {pred['seat_comp_release_scale']}"
                f"{f', {avg_shows:.1f} showings/theatre' if avg_shows else ''}"
            )
        if pred.get("seat_comp_audience_factor"):
            r2 = pred.get("seat_comp_audience_regression_r2")
            r2_str = f", R2 {r2:.2f}" if r2 is not None else ""
            raw = pred.get("seat_comp_audience_raw_factor")
            fit_weight = pred.get("seat_comp_audience_fit_weight")
            shrink_bits = []
            if raw:
                shrink_bits.append(f"raw x{raw:.3f}")
            if fit_weight is not None:
                shrink_bits.append(f"fit {fit_weight:.0%}")
            shrink_str = f" ({', '.join(shrink_bits)})" if shrink_bits else ""
            print(f"    Comp feature regression: x{pred['seat_comp_audience_factor']:.3f} "
                  f"from {pred.get('seat_comp_audience_features', 'audience scores')} "
                  f"(n={pred['seat_comp_audience_regression_n']}{r2_str}){shrink_str}")
        daily = pred.get("seat_comp_daily_m") or {}
        shares = pred.get("seat_comp_daily_shares") or {}
        if daily:
            parts = []
            for day in ("Friday", "Saturday", "Sunday"):
                if day in daily and day in shares:
                    parts.append(f"{day[:3]} {fmt_m(daily[day])} ({shares[day]:.0%})")
            if parts:
                print(f"    Comp F/S/S shape: {', '.join(parts)}")
        top_comps = pred.get("seat_comp_top_comps") or []
        if top_comps:
            print("    Top comps: " + ", ".join(comp["movie"] for comp in top_comps))

        if pred.get("seat_comp_adjusted_mid_m") is not None:
            print(f"  Coverage-adjusted: {fmt_m(pred['seat_comp_adjusted_mid_m']):>7}  "
                  f"({fmt_m(pred['seat_comp_adjusted_low_m'])} - "
                  f"{fmt_m(pred['seat_comp_adjusted_high_m'])})")
            print(f"    Weights: {pred['seat_comp_observed_weight']:.0%} observed seat+comp / "
                  f"{pred['seat_comp_prior_weight']:.0%} historical prior; "
                  f"prior {fmt_m(pred['seat_comp_prior_mid_m'])}")
            if pred.get("seat_comp_prior_footprint_factor") not in (None, 1.0):
                print(f"    Prior footprint: x{pred['seat_comp_prior_footprint_factor']:.3f} "
                      f"from raw {fmt_m(pred.get('seat_comp_prior_raw_mid_m', 0))}")

        if pred.get("comp_blended_m") is not None:
            print(f"  Seat+comp model:  {fmt_m(pred['comp_blended_m']):>7}  "
                  f"({fmt_m(pred['comp_blend_low_m'])} - {fmt_m(pred['comp_blend_high_m'])})")

        if pred.get("seat_primary_mid_m") is not None:
            print(f"  Seat primary:     {fmt_m(pred['seat_primary_mid_m']):>7}  "
                  f"({fmt_m(pred['seat_primary_low_m'])} - {fmt_m(pred['seat_primary_high_m'])})")
            print(f"    Weights: {pred['seat_primary_w_direct']:.0%} direct seats / "
                  f"{pred['seat_primary_w_comp']:.0%} seat+comp")

    if pred.get("snapshot_mid_m") is not None:
        days = ", ".join(pred.get("snapshot_days") or [])
        raw_snapshot_cov = pred.get("snapshot_coverage_ratio") or 0
        model_snapshot_cov = pred.get("snapshot_model_coverage_ratio")
        if model_snapshot_cov is None:
            coverage_note = f"coverage {raw_snapshot_cov:.0%}"
        elif abs(model_snapshot_cov - raw_snapshot_cov) >= 0.05:
            coverage_note = (
                f"model coverage {model_snapshot_cov:.0%} "
                f"(raw AMC {raw_snapshot_cov:.0%})"
            )
        else:
            coverage_note = f"coverage {raw_snapshot_cov:.0%}"
        print(f"  Snapshot layer:   {fmt_m(pred['snapshot_mid_m']):>7}  "
              f"({fmt_m(pred['snapshot_low_m'])} - {fmt_m(pred['snapshot_high_m'])})")
        print(f"    Future days: {days or '-'}; "
              f"{coverage_note}; "
              f"calibration support {pred.get('snapshot_calibration_support_factor', 1):.0%}; "
              f"model weight {pred.get('snapshot_model_weight', 0):.0%}")
        snapshot_scale = pred.get("snapshot_same_week_scale")
        if snapshot_scale and abs(snapshot_scale - 1.0) >= 0.01:
            anchors = ", ".join(
                anchor.get("day", "?")
                for anchor in pred.get("snapshot_same_week_anchors", [])
            )
            source = pred.get("snapshot_same_week_scale_source")
            source_note = (
                " matched pickup"
                if source == "matched_showtime_pickup" else " aggregate"
            )
            print(f"    Same-week calibration: x{snapshot_scale:.2f}"
                  f"{source_note}{f' from {anchors}' if anchors else ''}")
            day_scales = pred.get("snapshot_same_week_day_scales") or {}
            scale_bits = [
                f"{day[:3]} x{day_scales[day]:.2f}"
                for day in (pred.get("snapshot_days") or [])
                if day in day_scales and abs(day_scales[day] - snapshot_scale) >= 0.01
            ]
            if scale_bits:
                print(f"    Day-aware pickup scales: {', '.join(scale_bits)}")
        share_anchor = pred.get("snapshot_amc_market_share_anchor") or {}
        if share_anchor.get("blended_share"):
            daily_share_bits = []
            for day, details in sorted(
                pred.get("snapshot_daily_details", {}).items(),
                key=lambda item: OPENING_WEEKEND_DAYS.index(item[0])
                if item[0] in OPENING_WEEKEND_DAYS else 99,
            ):
                target_anchor = details.get("amc_market_share_anchor") or {}
                target_share = target_anchor.get("blended_share")
                if target_share:
                    daily_share_bits.append(f"{day[:3]} {target_share:.1%}")
            if daily_share_bits:
                print(f"    Same-week AMC share: {', '.join(daily_share_bits)} "
                      f"from {share_anchor.get('day', 'reported actual')}")
            else:
                print(f"    Same-week AMC share: {share_anchor['blended_share']:.1%} "
                      f"from {share_anchor.get('day', 'reported actual')}")
        pickup = pred.get("snapshot_pickup_profile") or {}
        if pickup.get("n_matched_showtimes"):
            print(
                f"    Pickup/walk-in anchor: {pickup['n_matched_showtimes']} showtimes, "
                f"{pickup.get('reserved_seats_at_snapshot', 0)} reserved → "
                f"{pickup.get('final_sold_seats', 0)} final seats; "
                f"+{pickup.get('post_snapshot_pickup_seats', 0)} after snapshot"
            )
        frontload = pred.get("snapshot_frontload_profile") or {}
        if frontload.get("classification"):
            ratio = frontload.get("frontload_ratio", 1.0)
            confidence = frontload.get("confidence", 0.0)
            shares = frontload.get("snapshot_shares") or {}
            share_bits = [
                f"{day[:3]} {shares[day]:.0%}"
                for day in ("Friday", "Saturday", "Sunday")
                if day in shares
            ]
            print(
                f"    Snapshot frontload: {frontload['classification']} "
                f"(Fri/rest x{ratio:.2f} vs prior, confidence {confidence:.0%}"
                + ("; mix " + ", ".join(share_bits) if share_bits else "")
                + ")"
            )
        for day, details in sorted(
            pred.get("snapshot_daily_details", {}).items(),
            key=lambda item: item[1].get("date", ""),
        ):
            empirical_factor = details.get("snapshot_empirical_regression_factor")
            if empirical_factor:
                basis_mid = details.get(
                    "pre_snapshot_empirical_regression_domestic_mid",
                    details.get("raw_domestic_mid", details.get("domestic_mid", 0)),
                )
                actual_residual = details.get(
                    "snapshot_empirical_basis_actual_residual_factor"
                )
                actual_residual_note = (
                    f", actual residual x{actual_residual:.2f}"
                    if actual_residual and abs(actual_residual - 1.0) >= 0.01
                    else ""
                )
                print(
                    f"    {day}: {fmt_m(details['domestic_mid'] / 1_000_000)} "
                    f"(raw snapshot {fmt_m(basis_mid / 1_000_000)}, "
                    f"empirical x{empirical_factor:.2f}, "
                    f"{details.get('snapshot_empirical_regression_n', 0)} trained snapshot days"
                    f"{actual_residual_note})"
                )
                continue
            prior = details.get("day_shape_prior_domestic_mid")
            signal_weight = details.get("snapshot_day_shape_signal_weight")
            raw_mid = details.get(
                "pre_day_shape_domestic_mid",
                details.get("domestic_mid", 0),
            )
            if prior is None or signal_weight is None:
                continue
            print(f"    {day}: {fmt_m(details['domestic_mid'] / 1_000_000)} "
                  f"(snapshot {fmt_m(raw_mid / 1_000_000)}, "
                  f"day-shape prior {fmt_m(prior / 1_000_000)}, "
                  f"{signal_weight:.0%} snapshot signal, "
                  f"{details.get('snapshot_calibration_support_factor', 1):.0%} calibrated support"
                  f"{', frontload prior x' + format(details['snapshot_frontload_prior_multiplier'], '.2f') if details.get('snapshot_frontload_prior_multiplier') not in (None, 1.0) else ''})")

    social = pred.get("social_signal")
    if social:
        platforms = ", ".join(social.get("platforms") or [])
        print(f"  Social layer:     x{social.get('factor', 1.0):.3f} "
              f"({social.get('adjustment_pct', 0):+.1f}%)")
        print(f"    Buzz {social.get('buzz_score', 0):+.2f} "
              f"({social.get('buzz_source', 'neutral')}), "
              f"sentiment {social.get('sentiment_score', 0):+.2f}, "
              f"quality {social.get('signal_quality', 0):.0%}, "
              f"reach {social.get('reach', 0):,.0f}"
              f"{f', {platforms}' if platforms else ''}")
        if pred.get("social_signal_model_integrated"):
            print("    Integrated into historical comp regression; no separate social overlay applied.")

    # Polymarket
    poly = pred["poly_result"]
    if poly:
        as_of = f" [snapshot {poly['as_of']}, not live]" if poly.get("as_of") else ""
        print(f"  Polymarket ctx:{fmt_m(poly['ev']):>10}  "
              f"({fmt_m(poly['low'])} - {fmt_m(poly['high'])}){as_of}")
        bb = poly["best_bracket"]
        vol_str = f"${poly['total_volume']:,.0f}" if poly['total_volume'] else "—"
        print(f"    Brackets: {len(poly['brackets'])}, vol {vol_str}")
        if poly.get("raw_probability_sum") is not None:
            print(f"    No-vig normalized from raw sum {poly['raw_probability_sum']:.1%}")
        print(f"    Highest-prob: ${bb['low']:.0f}M-${bb['high']:.0f}M "
              f"({bb.get('p_norm', bb['p_yes']):.0%})")

    # Headline model prediction
    regression_mid, regression_low, regression_high = regression_prediction_values(pred)
    print(f"  PREDICTION:    {fmt_m(regression_mid):>10}  "
          f"({fmt_m(regression_low)} - {fmt_m(regression_high)})")
    source = pred.get("regression_source")
    basis = pred.get("regression_basis")
    if source:
        label = source.replace("-", " ")
        basis_str = f", basis {basis}" if basis else ""
        print(f"    Source: {label}{basis_str}; Polymarket excluded from model")
    if pred.get("market_window_warning"):
        print(f"    Date window: {pred['market_window_warning']}")
    if pred.get("snapshot_outage_fallback"):
        print("    ⚠️  OUTAGE FORECAST: the newest AMC reads are missing or walled; each zone "
              "in outage is taken from its own last full reads (up to "
              f"{SNAPSHOT_MAX_ZONE_LAG_HOURS:.0f}h old). Logged as a data outage, not graded.")
    elif pred.get("regression_source") == "chain-evidence":
        print("    ⚠️  AMC NOT READABLE: the headline is built without AMC, from reported days, "
              "the other chains' counted seats and the day shape of earlier openings")
    elif pred.get("data_outage"):
        cov = _coverage_value(pred.get("seat_weighted_coverage_ratio"), default=1.0)
        quality = _coverage_value(pred.get("seat_data_quality"), default=1.0)
        if pred.get("regression_source") in ("midweek-reported-days", "reported-actuals"):
            panel = _coverage_value(pred.get("seat_panel_coverage_ratio"), default=cov)
            print(f"    ⚠️  DATA OUTAGE: seat panel critically degraded (theatres read "
                  f"{panel:.1%} of the weekend, quality {quality:.0%}) — the headline rests on "
                  f"reported daily grosses only; no seat evidence behind it")
        else:
            print(f"    ⚠️  DATA OUTAGE: seat panel critically degraded "
                  f"(weighted coverage {cov:.0%}, quality {quality:.0%}, snapshot "
                  f"weight starved) — this headline echoes priors, do not trust it")
    disagreement = pred.get("model_component_disagreement") or {}
    if disagreement.get("severity") in {"medium", "high"}:
        ratios = disagreement.get("ratios") or {}
        ratio_bits = []
        if ratios.get("seat_vs_comp"):
            ratio_bits.append(f"raw seats vs comps x{ratios['seat_vs_comp']:.2f}")
        if ratios.get("snapshot_vs_base"):
            ratio_bits.append(f"snapshot vs base x{ratios['snapshot_vs_base']:.2f}")
        original_snapshot_weight = pred.get("snapshot_original_model_weight")
        effective_snapshot_weight = pred.get("snapshot_effective_model_weight")
        weight_note = ""
        if (
            original_snapshot_weight is not None
            and effective_snapshot_weight is not None
            and abs(original_snapshot_weight - effective_snapshot_weight) >= 0.005
        ):
            weight_note = (
                f"; snapshot weight {original_snapshot_weight:.0%}"
                f"→{effective_snapshot_weight:.0%}"
            )
        print(
            f"    Model disagreement: {disagreement['severity']} "
            f"({', '.join(ratio_bits) if ratio_bits else 'component spread'}"
            f"{weight_note}); raw seat-only is diagnostic"
        )
    if pred.get("historical_residual_factor") is not None:
        suppression = pred.get("historical_residual_same_week_actual_suppression")
        suppression_note = (
            f", same-week actual suppression {suppression:.0%}"
            if suppression else ""
        )
        print(f"    Historical residual: x{pred['historical_residual_factor']:.3f} "
              f"(raw x{pred['historical_residual_raw_factor']:.3f}, "
              f"strength {pred['historical_residual_strength']:.0%}, "
              f"n={pred['historical_residual_n']}{suppression_note})")
    if poly and pred.get("market_window_compatible") is not False:
        diff = regression_mid - poly["ev"]
        direction = "higher" if diff > 0 else "lower"
        print(f"    vs Polymarket: {'+' if diff > 0 else ''}{diff:,.1f}M {direction}")
    drivers = pred.get("forecast_feature_importance") or forecast_feature_importance(pred)
    if drivers:
        print("    Feature drivers for current forecast "
              "(model priority; current strength):")
        for driver in drivers[:8]:
            inactive = "" if driver.get("available", True) else ", inactive"
            confidence = driver.get("confidence")
            confidence_note = (
                f", confidence {confidence:.0f}%"
                if confidence is not None else ""
            )
            strength_rank = driver.get("strength_rank")
            strength_note = (
                f", strength #{strength_rank}"
                if strength_rank is not None else ""
            )
            print(
                f"      {driver['rank']}. {driver['driver']} "
                f"({driver['importance']}/100{confidence_note}"
                f"{strength_note}{inactive}): {driver['evidence']}"
            )

    # Verbose: top theatres
    if verbose:
        print(f"\n  Top theatres by estimated revenue:")
        all_theatres = []
        for day, details in pred["daily_details"].items():
            for t in details.get("theatre_results", []):
                all_theatres.append({**t, "day": day})
        all_theatres.sort(key=lambda t: t["revenue"], reverse=True)
        for t in all_theatres[:20]:
            rev_k = t["revenue"] / 1000
            if "n_captured_showings" in t:
                captured_k = t.get("captured_revenue", 0) / 1000
                print(f"    {t['theatre_name'][:35]:<35} {t['day']:<10} "
                      f"${rev_k:,.0f}K daily  "
                      f"({t['n_captured_showings']} captured, ${captured_k:,.0f}K evening)")
            else:
                print(f"    {t['theatre_name'][:35]:<35} {t['day']:<10} "
                      f"{t.get('format', '?'):<15} "
                      f"occ:{t.get('observed_occ', 0):.0%}→{t.get('avg_occupancy', 0):.0%} "
                      f"${rev_k:,.0f}K  ({t.get('total_showings', 0)} shows)")


PREDICTION_LOG_CSV = os.path.join(DATA_DIR, "prediction-log.csv")
PREDICTION_LOG_FIELDS = [
    "logged_at", "weekend_of", "movie", "headline_mid_m", "headline_low_m", "headline_high_m",
    "source", "seat_only_m", "snapshot_mid_m", "amc_share_used", "poly_ev_m", "seat_days",
    "coverage_ratio", "data_outage",
    "model_version", "forecast_stage", "baseline_mid_m",
    "model_gross_window", "market_window_compatible",
    "market_frame_window", "market_frame_mid_m", "market_frame_low_m", "market_frame_high_m",
]


def prediction_log_row(pred, logged_at=None, weekend_of=None):
    """Pure: one row of what the live run showed for a film. The calibration
    history is a Tuesday REPLAY with degraded days excluded (Practical Magic 2:
    headline $32.4M on Sunday night, replay $23.0M, actual $30.0M; Runner
    $6.5M / $3.5M / $6.5M), so the record was not the number on screen. This
    log is."""
    mid, low, high = regression_prediction_values(pred)
    details = pred.get("daily_details") or {}
    shares = [d.get("amc_market_share_used") for d in details.values()
              if isinstance(d, dict) and d.get("amc_market_share_used")]
    poly = pred.get("poly_result") or {}
    return {
        "logged_at": (logged_at or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "weekend_of": weekend_of or pred.get("weekend_of") or "",
        "movie": pred.get("movie") or "",
        "headline_mid_m": round(float(mid or 0), 2),
        "headline_low_m": round(float(low or 0), 2),
        "headline_high_m": round(float(high or 0), 2),
        "source": pred.get("regression_source") or "",
        "seat_only_m": round(float(pred.get("seat_mid_m") or 0), 2),
        "snapshot_mid_m": round(float(pred.get("snapshot_mid_m") or 0), 2) if pred.get("snapshot_mid_m") else "",
        "amc_share_used": round(sum(shares) / len(shares), 4) if shares else "",
        "poly_ev_m": round(float(poly.get("ev") or 0), 2) if poly else "",
        "seat_days": "+".join(d for d in OPENING_WEEKEND_DAYS if d in details),
        "coverage_ratio": round(float(pred.get("coverage_ratio") or 0), 3) if pred.get("coverage_ratio") is not None else "",
        "data_outage": "1" if pred.get("data_outage") else "",
        "model_version": pred.get("model_version") or "",
        "forecast_stage": pred.get("forecast_stage") or forecast_stage(pred),
        "baseline_mid_m": (round(float(pred["stage_baseline_mid_m"]), 2)
                           if pred.get("stage_baseline_mid_m") is not None else ""),
        "model_gross_window": pred.get("model_gross_window") or "Thursday-Sunday",
        "market_window_compatible": "0" if pred.get("market_window_compatible") is False else "1",
        # The model's total over the market's own dates (pre-Friday openings).
        "market_frame_window": pred.get("market_frame_window") or "",
        **{f"market_frame_{k}_m": (round(float(pred[f"market_frame_{k}_m"]), 2)
                                   if pred.get(f"market_frame_{k}_m") is not None else "")
           for k in ("mid", "low", "high")},
    }


def prediction_log_append_enabled():
    """Only the pipeline's finalize writes the canonical headline log.

    A local `predict.py --movie X` run used to append a row too (four
    reverts on 2026-10-11 alone), silently mixing ad-hoc replays into the
    graded history. Set PREDICTION_LOG_APPEND=1 to opt in outside CI."""
    flag = (os.environ.get("PREDICTION_LOG_APPEND") or "").strip().lower()
    if flag in {"1", "true", "yes"}:
        return True
    if flag in {"0", "false", "no"}:
        return False
    return bool(os.environ.get("GITHUB_ACTIONS"))


def append_prediction_log(pred, path=None, weekend_of=None):
    """Append the live headline to data/prediction-log.csv (best effort)."""
    if path is None and not prediction_log_append_enabled():
        return False
    path = path or PREDICTION_LOG_CSV
    try:
        row = prediction_log_row(pred, weekend_of=weekend_of)
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        fields = list(PREDICTION_LOG_FIELDS)
        if not new:
            with open(path, newline="") as f:
                reader = csv.DictReader(f)
                old_fields = reader.fieldnames or []
                missing = [name for name in fields if name not in old_fields]
                fields = old_fields + missing
                if missing:
                    # Add columns atomically, preserving every old value and
                    # any user-added columns. Never append wider rows below an
                    # old header: their comparison forecasts would be lost.
                    import tempfile
                    temp_path = None
                    try:
                        with tempfile.NamedTemporaryFile("w", newline="", delete=False,
                                                         dir=os.path.dirname(os.path.abspath(path))) as tmp:
                            temp_path = tmp.name
                            writer = csv.DictWriter(tmp, fieldnames=fields)
                            writer.writeheader()
                            for existing in reader:
                                writer.writerow(existing)
                        os.replace(temp_path, path)
                        temp_path = None
                    finally:
                        if temp_path and os.path.exists(temp_path):
                            os.unlink(temp_path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            if new:
                w.writeheader()
            w.writerow(row)
        return True
    except Exception as exc:  # never let bookkeeping break a forecast
        print(f"  (prediction log not written: {type(exc).__name__})")
        return False


CHAIN_CENSUS_LOG_CSV = os.path.join(DATA_DIR, "chain-census-log.csv")
CHAIN_CENSUS_LOG_FIELDS = ["logged_at", "weekend_of", "movie", "day", "chain", "seats", "dollars_m",
                           "share", "national_m", "present", "pooled_m", "pooled_share", "model_day_m",
                           "factor", "forecast_stage"]


def chain_forecast_census_view(pred):
    """pred["chain_forecast"] in the shape append_chain_census_log writes: the
    AMC-free headline logged no per-chain rows, so the log stopped on
    2026-11-16 just as those reads became the forecast."""
    fc = pred.get("chain_forecast") or {}
    days = {}
    for day, est in (fc.get("chain_reads") or {}).items():
        value = ((fc.get("days") or {}).get(day) or {}).get("value_m")
        if not est.get("chains"):
            continue
        days[day] = dict(est, pooled_m=est.get("pooled_m") or 0.0, pooled_share=est.get("pooled_share") or 0.0,
                         model_m=value or 0.0, factor=1.0)
    return {"days": days} if days else None


def append_chain_census_log(pred, path=None, weekend_of=None):
    """One row per chain per played day: the chain's own national read beside
    the pooled one and the model's (best effort, live runs only)."""
    cc = pred.get("chain_census") or chain_forecast_census_view(pred)
    if not cc or (path is None and not prediction_log_append_enabled()):
        return False
    path = path or CHAIN_CENSUS_LOG_CSV
    try:
        logged_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CHAIN_CENSUS_LOG_FIELDS)
            if new:
                w.writeheader()
            for day, v in cc["days"].items():
                for chain, c in (v.get("chains") or {}).items():
                    w.writerow({"logged_at": logged_at, "weekend_of": weekend_of or pred.get("weekend_of"),
                                "movie": pred.get("movie"), "day": day, "chain": chain, "seats": c.get("seats"),
                                "dollars_m": round(c["dollars_m"], 4), "share": round(c["share"], 4),
                                "national_m": round(c["national_m"], 3), "present": int(bool(c.get("present"))),
                                "pooled_m": round(v["pooled_m"], 3), "pooled_share": round(v["pooled_share"], 4),
                                "model_day_m": round(v["model_m"], 3), "factor": round(v["factor"], 4),
                                "forecast_stage": pred.get("forecast_stage", "")})
        return True
    except Exception as exc:
        print(f"  (chain census log not written: {type(exc).__name__})")
        return False


def logged_forecast_movies(weekend_of, path=None):
    """Titles with a logged opening forecast for the weekend (prediction log)."""
    path = path or PREDICTION_LOG_CSV
    titles = []
    try:
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                title = (row.get("movie") or "").strip()
                if row.get("weekend_of") == weekend_of and title and title not in titles:
                    titles.append(title)
    except OSError:
        pass
    return titles


def select_live_headline(rows, weekend_of):
    """Pure: from prediction-log rows for one film, the headline to GRADE.
    'final' is the last row logged before the weekend closed (Monday 12:00Z,
    weekend_of + 3 days); 'thursday' is the last row that still had only
    Thursday seat data, i.e. the Friday-morning call a market would trade on.
    None when no row qualifies."""
    try:
        cutoff = (datetime.strptime(weekend_of, "%Y-%m-%d") + timedelta(days=3)).strftime("%Y-%m-%dT12:00:00Z")
    except (TypeError, ValueError):
        return None
    cutoff_stamp = utc_timestamp(cutoff)
    ok = sorted((r for r in rows if (r.get("weekend_of") or "") == weekend_of
                 and utc_timestamp(r.get("logged_at")) is not None
                 and utc_timestamp(r["logged_at"]) < cutoff_stamp
                 and _positive_float(r.get("headline_mid_m"))),
                key=lambda r: utc_timestamp(r["logged_at"]))
    if not ok:
        return None
    last = ok[-1]
    thu = [r for r in ok if (r.get("seat_days") or "") == "Thursday"]
    out = {
        "mid_m": float(last["headline_mid_m"]),
        "low_m": _positive_float(last.get("headline_low_m")),
        "high_m": _positive_float(last.get("headline_high_m")),
        "logged_at": last.get("logged_at", ""),
        "source": last.get("source", ""),
        "seat_days": last.get("seat_days", ""),
        "rows": len(ok),
        "checkpoints": select_forecast_checkpoints(ok, weekend_of),
    }
    if thu:
        out["thursday_mid_m"] = float(thu[-1]["headline_mid_m"])
        out["thursday_logged_at"] = thu[-1].get("logged_at", "")
    return out


def live_headline_for(movie, weekend_of, path=None):
    """The live headline logged for a film/weekend, or None (no log yet)."""
    path = path or PREDICTION_LOG_CSV
    if not os.path.exists(path):
        return None
    key = _movie_lookup_key(movie or "")
    try:
        with open(path, newline="") as f:
            rows = [r for r in csv.DictReader(f) if _movie_lookup_key(r.get("movie", "")) == key]
    except Exception:
        return None
    return select_live_headline(rows, weekend_of)


def history_entry_flag(entry):
    """Pure: why a stored history row is NOT a fair grade of the live model.
    Empty string when it is. The replay that records an actual excludes days
    whose seat coverage fell below the floor, so an outage weekend grades a
    crippled regression, not the forecast the operator saw."""
    if entry.get("data_outage"):
        return "data outage"
    excluded = [d for d in (entry.get("calibration_excluded_days") or [])]
    cov = entry.get("coverage_ratio")
    if excluded:
        return f"replay excluded {'/'.join(d[:3] for d in excluded)}"
    if cov is not None and float(cov) < 0.60:
        return f"coverage {float(cov):.0%}"
    return ""


def print_history(cal):
    """Print historical predictions vs actuals."""
    history = cal.get("history", [])
    if not history:
        print("\nNo historical predictions yet. Use --actual to record results.")
        return

    print(f"\n{'='*70}")
    print(f"  Prediction History")
    print(f"{'='*70}")
    print(f"  {'Movie':<30} {'Predicted':>10} {'Actual':>10} {'Error':>8}  {'Grade note'}")
    print(f"  {'─'*30} {'─'*10} {'─'*10} {'─'*8}  {'─'*22}")
    clean, degraded = [], []
    for h in history:
        live = h.get("live_headline") or {}
        predicted = live.get("mid_m") or h.get("predicted_mid", 0)
        # Thursday-Sunday for a film that opened before Friday: the window the
        # prediction beside it covers (actual_total is the 3-day opening).
        actual = model_window_actual(h)
        pred_str = fmt_m(predicted)
        actual_str = fmt_m(actual) if actual else "—"
        if h.get("error_pct") is not None:
            err_str = f"{h['error_pct']:+.1f}%"
        elif actual and predicted > 0:
            err = (actual - predicted) / predicted
            err_str = f"{err:+.0%}"
        else:
            err_str = "—"
        flag = "live headline" if live.get("mid_m") else history_entry_flag(h)
        if live.get("mid_m"):
            flag = "live headline"
            err_str = f"{(float(predicted) - float(actual)) / float(actual):+.0%}" if actual else err_str
        if actual and predicted > 0:
            (degraded if (flag and flag != "live headline") else clean).append((float(predicted) - float(actual)) / float(actual))
        note = "" if not flag else (flag if flag == "live headline" else "⚠ " + flag)
        print(f"  {h['movie'][:30]:<30} {pred_str:>10} {actual_str:>10} {err_str:>8}  {note}")
    if clean or degraded:
        def _stats(e):
            if not e:
                return "n=0"
            return (f"n={len(e)} MAE={sum(abs(x) for x in e) / len(e):.0%} "
                    f"signed={sum(e) / len(e):+.0%}")
        print(f"\n  Fair grades (live headline, or full-coverage replays): {_stats(clean)}")
        print(f"  Degraded replays (outage / excluded days, NOT the live headline): {_stats(degraded)}")
        print(f"  Live headlines are logged in {os.path.relpath(PREDICTION_LOG_CSV, os.getcwd())} since 2026-09-18.")

    factors = cal.get("calibration_factors", {})
    print(f"\n  Calibration: scale={factors.get('overall_scale_factor', 1.0):.4f}, "
          f"AMC share={factors.get('amc_market_share', DEFAULT_AMC_MARKET_SHARE):.2%}")


def print_usage():
    """Print CLI usage without running a prediction."""
    print("""Usage:
  python3 predict.py
  python3 predict.py --movie "Movie Name"
  python3 predict.py --actual "Movie Name" 125.3
  python3 predict.py --history
  python3 predict.py --verbose
  python3 predict.py --movie "Movie Name" --calibration-freeze 2026-04-24 --through-date 2026-04-23

Options:
  --movie NAME       Predict one movie from the loaded seat-count data
  --actual NAME GROSS_M
                     Record an actual opening-weekend result in millions
  --history          Show stored prediction-vs-actual history
  --calibration-freeze WEEKEND_OF
                     Use a pre-actual calibration snapshot for live replay
  --through-date YYYY-MM-DD
                     Ignore seat/Polymarket rows after this date for replay
  --include-expansion
                     Kept for compatibility; expansion is now on by default
  --verbose, -v      Include per-theatre prediction details
  --help, -h         Show this help text
""")


# ── CLI ──────────────────────────────────────────────────────────────────────

def prediction_movie_names(seat_data, snapshot_data):
    """Include snapshot-only films, retaining seat titles for matching aliases."""
    names = list(seat_data)
    for movie in snapshot_data:
        if movie_mapping_get({name: True for name in names}, movie) is None:
            names.append(movie)
    return sorted(names)


def main():
    args = sys.argv[1:]
    if "--help" in args or "-h" in args:
        print_usage()
        return

    verbose = "--verbose" in args or "-v" in args
    calibration_freeze_weekend = None
    through_date = None
    if "--calibration-freeze" in args:
        idx = args.index("--calibration-freeze")
        if idx + 1 >= len(args) or args[idx + 1].startswith("--"):
            print_usage()
            return
        calibration_freeze_weekend = args[idx + 1]
        args = args[:idx] + args[idx + 2:]
    if "--through-date" in args:
        idx = args.index("--through-date")
        if idx + 1 >= len(args) or args[idx + 1].startswith("--"):
            print_usage()
            return
        through_date = args[idx + 1]
        try:
            datetime.strptime(through_date, "%Y-%m-%d")
        except ValueError:
            print_usage()
            return
        args = args[:idx] + args[idx + 2:]
    if "--include-expansion" in args:
        os.environ["THEATRE_MODEL_COHORTS"] = "core,expansion"
        args = [arg for arg in args if arg != "--include-expansion"]
    if calibration_freeze_weekend:
        try:
            cal = load_frozen_calibration(calibration_freeze_weekend)
        except FileNotFoundError:
            print(f"No calibration freeze found for {calibration_freeze_weekend}.")
            return
    else:
        cal = load_calibration()

    # --history
    if "--history" in args:
        print_history(cal)
        return

    # --actual "Movie Name" 125.3
    if "--actual" in args:
        if calibration_freeze_weekend:
            print("--actual cannot be combined with --calibration-freeze.")
            return
        if through_date:
            print("--actual cannot be combined with --through-date.")
            return
        idx = args.index("--actual")
        if idx + 2 >= len(args):
            print_usage()
            return
        if args[idx + 1].startswith("--") or args[idx + 2].startswith("--"):
            print_usage()
            return
        movie_name = args[idx + 1]
        try:
            actual_val = float(args[idx + 2])
        except ValueError:
            print_usage()
            return

        # Try to find the last prediction for this movie
        seat_data = load_seat_data()
        movie_match = None
        for m in seat_data:
            if movie_name.lower() in m.lower():
                movie_match = m
                break

        if not movie_match:
            print(f"No seat-count prediction found for {movie_name!r}; not recording actual.")
            return

        # EVERY side input must come from the MOVIE's weekend (an actual is
        # often recorded days later, when each loader's default resolves its
        # weekend independently — seat data from the seat CSV's max, the rest
        # from today's Friday or their own CSV maxes). Near a boundary that
        # built the recorded prediction — the calibration GROUND TRUTH behind
        # MAE, the bake-off and the conformal band — from mixed-weekend
        # inputs. Cross-chain was pinned in the original fix; the dependency
        # audit (2026-08-23) found the other five loaders were not.
        record_weekend = seat_data_weekend_of(seat_data[movie_match])
        poly_data = load_polymarket_data(weekend_of=record_weekend)
        snapshot_data = load_pre_reservation_data(weekend_of=record_weekend)
        social_data = load_social_signal_data(weekend_of=record_weekend)
        reviews_data = load_reviews_data(weekend_of=record_weekend)
        # {} not None: recording an actual-anchored prediction as "what the
        # model predicted" would score the model against itself. Post-weekend
        # the auto-fetcher GUARANTEES Sat/Sun override rows exist, so loading
        # them here made every late --actual entry look artificially good.
        # Matches calibrate.py's replay hygiene (predict_pre_actual_movie).
        daily_actual_overrides = {}
        showtime_link_profiles = load_showtime_link_daypart_profiles(weekend_of=record_weekend)
        theatre_counts = load_theatre_counts()
        metadata = load_movie_metadata()

        nat_count = national_theatre_count_for_movie(movie_match, theatre_counts, metadata=metadata)
        cross_chain_data = load_cross_chain_occupancy(weekend_of=record_weekend)
        pred = predict_movie(movie_match, seat_data[movie_match],
                            movie_mapping_get(poly_data, movie_match, []), cal,
                            national_theatre_count=nat_count,
                            snapshot_data=movie_mapping_get(snapshot_data, movie_match, {}),
                            social_data=social_data,
                            daily_actual_overrides=daily_actual_overrides,
                            showtime_link_profiles=movie_mapping_get(showtime_link_profiles, movie_match, {}),
                            reviews_data=reviews_data,
                            cross_chain_data=cross_chain_data)
        if not pred:
            print(f"Could not build a prediction for {movie_match!r}; not recording actual.")
            return
        weekend_of = seat_data_weekend_of(seat_data[movie_match])
        freeze_path = save_calibration_freeze(
            DATA_DIR,
            weekend_of,
            cal,
            source="predict.py --actual",
            movies=[movie_match],
        )
        if freeze_path:
            print(f"Pre-actual calibration freeze: {os.path.relpath(freeze_path, os.getcwd())}")
        elif calibration_has_weekend(cal, weekend_of):
            print("Calibration already contains this weekend; not freezing contaminated state.")

        pred_mid, pred_low, pred_high = regression_prediction_values(pred)
        seat_raw = pred["amc_total_weekend"] / 1_000_000
        poly_ev = pred["poly_result"]["ev"] if pred["poly_result"] else 0
        n_th = pred["n_theatres_total"]
        days = list(pred["daily_estimates"].keys())
        (
            daily_predictions,
            raw_daily_predictions,
            daily_theatre_counts,
            daily_coverage_ratios,
        ) = daily_calibration_fields_from_prediction(pred)
        (
            snapshot_daily_predictions,
            snapshot_daily_coverage_ratios,
            snapshot_daily_lead_buckets,
        ) = (
            snapshot_calibration_fields_from_prediction(pred)
        )
        # Recording GROUND TRUTH is the opposite concern from the prediction
        # hygiene above: the fetched daily grosses must be kept OUT of the
        # replayed prediction but IN the recorded entry (calibrate's per-day
        # error reporting reads entry["daily_actuals"]). Load them fresh here.
        recording_overrides = load_daily_actual_overrides(
            weekend_of=record_weekend)
        record_daily_actuals = {}
        for day_name in daily_predictions:
            actual_gross_m = daily_actual_override_gross_m_for(
                movie_match,
                day_name,
                recording_overrides,
            )
            if actual_gross_m is not None and actual_gross_m > 0:
                record_daily_actuals[day_name] = actual_gross_m

        record_actual(cal, movie_match, pred_mid, pred_low, pred_high,
                     seat_raw, poly_ev, actual_val, n_th, days,
                     daily_theatre_counts=daily_theatre_counts,
                     daily_coverage_ratios=daily_coverage_ratios,
                     daily_predictions=daily_predictions,
                     raw_daily_predictions=raw_daily_predictions,
                     daily_actuals=record_daily_actuals or None,
                     snapshot_daily_predictions=snapshot_daily_predictions,
                     snapshot_daily_coverage_ratios=snapshot_daily_coverage_ratios,
                     snapshot_daily_lead_buckets=snapshot_daily_lead_buckets,
                     weekend_of=weekend_of,
                     reference_amc_theatres=pred.get("reference_amc_theatres"),
                     model_cohort_key=pred.get("model_cohort_key"),
                     social_signal=pred.get("social_signal"))
        print(f"Recorded: {movie_match} actual = ${actual_val}M")
        _reg = cal["calibration_factors"].get("regression", {})
        _bo = _reg.get("bakeoff", {})
        print(f"Calibration updated → tier={_reg.get('active_tier')}, "
              f"regression LOO MAE={_bo.get('regression')}%, "
              f"AMC share={cal['calibration_factors']['amc_market_share']:.2%}")
        return

    # Default: predict all movies. When replaying against a calibration freeze,
    # use the same opening-weekend key for seat and market data so future CSV
    # rows do not make older freezes point at the newest weekend.
    replay_weekend = calibration_freeze_weekend
    seat_data = load_seat_data(weekend_of=replay_weekend)
    seat_data = filter_seat_data_through(seat_data, through_date)
    # load_seat_data(None) resolves to the newest weekend PRESENT IN THE CSV,
    # but every other loader called with None falls back to _current_weekend_
    # friday() — today's Friday. Between a weekend closing and the next one's
    # first scrape those disagree (2026-08-07: seats on 2026-07-31, "current"
    # 2026-08-07), and each mismatched loader silently returned empty. That
    # voided the whole per-film cross-chain share on the live forecast path —
    # the same failure as the archive-blind loader, one level up. Pin every
    # side-input to the weekend the seat rows actually came from.
    if replay_weekend is None:
        current_snapshots = load_pre_reservation_data(through_date=through_date)
        seat_weekends = [seat_data_weekend_of(rows) for rows in seat_data.values()]
        snapshot_weekends = [seat_data_weekend_of(rows) for rows in current_snapshots.values()]
        replay_weekend = max(seat_weekends + snapshot_weekends, default=None)
        if replay_weekend and replay_weekend not in seat_weekends:
            seat_data = filter_seat_data_through(load_seat_data(weekend_of=replay_weekend), through_date)
    tracked_titles = []
    if (not through_date and calibration_freeze_weekend is None
            and CHAIN_FORECAST_MODE in ("outage", "always")):
        live_weekend, tracked_titles = live_weekend_titles(replay_weekend)
        if live_weekend and live_weekend != replay_weekend:
            print(f"↷ forecasting weekend {live_weekend}: AMC's rows stop at {replay_weekend or 'nothing'}, "
                  f"the other lanes are on {live_weekend}")
            replay_weekend = live_weekend
            seat_data = load_seat_data(weekend_of=replay_weekend)
    seat_data = fold_title_spellings(seat_data)
    poly_data = load_polymarket_data(weekend_of=replay_weekend, through_date=through_date)
    snapshot_data = fold_title_spellings(load_pre_reservation_data(
        weekend_of=replay_weekend,
        through_date=through_date,
    ))
    social_data = load_social_signal_data(
        weekend_of=replay_weekend,
        through_date=through_date,
    )
    reviews_data = load_reviews_data(
        weekend_of=replay_weekend,
        through_date=through_date,
    )
    cross_chain_data = load_cross_chain_occupancy(
        weekend_of=replay_weekend,
        through_date=through_date,
    )
    daily_actual_overrides = load_daily_actual_overrides(
        weekend_of=replay_weekend,
        through_date=through_date,
    )
    showtime_link_profiles = load_showtime_link_daypart_profiles(
        weekend_of=replay_weekend,
    )
    opening_week_data = midweek_opening.load_rows(through_date=through_date)
    theatre_counts = load_theatre_counts()
    metadata = load_movie_metadata()

    if not seat_data and not snapshot_data and not tracked_titles:
        print("No seat or reservation data found. Run: python3 scraper.py --collect-links, then python3 scraper.py")
        return

    # Filter to a specific movie if requested
    movie_filter = None
    if "--movie" in args:
        idx = args.index("--movie")
        if idx + 1 >= len(args) or args[idx + 1].startswith("--"):
            print_usage()
            return
        movie_filter = args[idx + 1].lower()
    global _AMC_LANE_DARK
    _AMC_LANE_DARK = None if (through_date or calibration_freeze_weekend) else amc_lane_dark(snapshot_data)
    if _AMC_LANE_DARK:
        print("↷ AMC's own lane has not read its theatres in the last "
              f"{AMC_LANE_DARK_HOURS} h: forecasts rest on the other chains and on reported grosses")
    names = prediction_movie_names(seat_data, snapshot_data)
    for title in tracked_titles:          # films AMC has no row for: the other lanes still read them
        if movie_mapping_get({name: True for name in names}, title) is None:
            names.append(title)
    movies_to_predict = [
        movie for movie in sorted(names)
        if not movie_filter or movie_filter in movie.lower()
    ]
    if (not through_date and replay_weekend and CHAIN_FORECAST_MODE in ("outage", "always")
            and prediction_log_append_enabled()):      # the pipeline's runs only, like the headline log
        # Friday pre-sales pace per film and chain (chain_pace.py): recorded
        # once, by the first live run after Friday 10:00 UTC.
        try:
            import chain_pace as _pace
            added = _pace.update_table(replay_weekend)
            if added:
                print(f"  chain pace: {added} row(s) recorded for {replay_weekend}")
            # Sunday pre-sales pace: once, by the first live run after Sunday 10:00 UTC.
            added = _pace.update_sunday_table(replay_weekend)
            if added:
                print(f"  chain pace (Sunday): {added} row(s) recorded for {replay_weekend}")
        except Exception as exc:
            print(f"  (chain pace not recorded: {type(exc).__name__}: {exc})")
        # Pre-sale features at each Monday-Thursday cutoff that has passed
        # (chain_presales.py), so chain_presale_prediction has this film's row.
        try:
            import chain_presales as _presales
            national = {}
            for title in movies_to_predict:
                count = national_theatre_count_for_movie(title, theatre_counts, metadata=metadata)
                if count:
                    national[_presales.movie_key(title)] = count
            added = _presales.update_table(replay_weekend, national=national)
            if added:
                print(f"  chain pre-sales: {added} feature row(s) recorded for {replay_weekend}")
        except Exception as exc:
            print(f"  (chain pre-sale features not recorded: {type(exc).__name__}: {exc})")
    chain_census_data = None
    if CHAIN_CENSUS_MODE == "on" and replay_weekend:
        try:
            import chain_census as _cc
            chain_census_data = _cc.dollars_for(replay_weekend, through_date)
        except Exception as exc:
            print(f"  (chain census unavailable: {type(exc).__name__}: {exc})")
    if not through_date and not calibration_freeze_weekend:
        # Live runs skip films the collectors stopped reading (forecast clearly
        # under $3M, small_film_gate): their evidence is frozen mid-weekend.
        movies_to_predict = small_film_gate.filter_titles(
            movies_to_predict, replay_weekend, "forecast")
    # 2nd/3rd-weekend films are forecast by holdover_forecast.py, never as an
    # opening (2026-10-31).
    movies_to_predict = holdover.without_holdovers(movies_to_predict, replay_weekend, "forecast")

    print(f"\n{'='*70}")
    print(f"  Opening Weekend Box Office Predictions")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    factors = cal["calibration_factors"]
    print(f"  Calibration: scale={factors.get('overall_scale_factor', 1.0):.3f}, "
          f"AMC share={factors.get('amc_market_share', DEFAULT_AMC_MARKET_SHARE):.1%}")
    if calibration_freeze_weekend:
        print(f"  Calibration freeze: {calibration_freeze_weekend}")
    if through_date:
        print(f"  Data through: {through_date}")
    print(f"  Theatre cohorts: {', '.join(sorted(active_model_cohorts()))}")
    if theatre_counts:
        relevant_counts = {
            movie: national_theatre_count_for_movie(movie, theatre_counts, metadata=metadata)
            for movie in movies_to_predict
        }
        relevant_counts = {m: c for m, c in relevant_counts.items() if c}
        if relevant_counts:
            print("  National theatre counts: "
                  f"{', '.join(f'{m}: {c:,}' for m, c in relevant_counts.items())}")
    print(f"{'='*70}")

    for movie in movies_to_predict:
        done = None if through_date else complete_weekend_prediction(
            movie, replay_weekend, daily_actual_overrides, chain_census_data,
            poly_data=movie_mapping_get(poly_data, movie, []), metadata=metadata)
        if done:
            print_chain_only_prediction(done)
            append_prediction_log(done, weekend_of=replay_weekend)
            append_chain_census_log(done, weekend_of=replay_weekend)
            continue
        nat_count = national_theatre_count_for_movie(movie, theatre_counts, metadata=metadata)
        # Live runs only: a replay is the model, not the outage fallback.
        forecast = predict_movie if through_date else functools.partial(
            predict_with_outage_fallback, predict_movie)
        pred = forecast(movie, movie_mapping_get(seat_data, movie, {}),
                        movie_mapping_get(poly_data, movie, []), cal, verbose=verbose,
                        national_theatre_count=nat_count,
                        snapshot_data=movie_mapping_get(snapshot_data, movie, {}),
                        social_data=social_data,
                        daily_actual_overrides=daily_actual_overrides,
                        showtime_link_profiles=movie_mapping_get(showtime_link_profiles, movie, {}),
                        reviews_data=reviews_data,
                        cross_chain_data=cross_chain_data,
                        chain_census_data=chain_census_data,
                        opening_week_data=opening_week_data)
        if pred:
            print_prediction(pred, verbose=verbose)
            if not through_date:            # live runs only, never replays
                append_prediction_log(pred, weekend_of=pred.get("weekend_of") or replay_weekend)
                append_chain_census_log(pred, weekend_of=pred.get("weekend_of") or replay_weekend)
        else:
            fallback = chain_only_prediction(
                movie, replay_weekend, daily_actual_overrides, chain_census_data,
                poly_data=movie_mapping_get(poly_data, movie, []), metadata=metadata)
            if not fallback:
                fallback = chain_presale_prediction(
                    movie, replay_weekend, daily_actual_overrides,
                    poly_data=movie_mapping_get(poly_data, movie, []), metadata=metadata,
                    as_of=(datetime.strptime(through_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                           + timedelta(hours=23, minutes=59)) if through_date else None)
            if fallback:
                print_chain_only_prediction(fallback)
                if not through_date:
                    append_prediction_log(fallback, weekend_of=replay_weekend)
                    append_chain_census_log(fallback, weekend_of=replay_weekend)
                continue
            print(f"\n  {movie.upper()}: no forecast — insufficient usable seat or reservation evidence.")

    diag = price_diagnostic(replay_weekend) if movies_to_predict else None
    if diag:
        print(f"\n  Sampled AMC ticket prices ({diag['pairs']} theatre×format pairs, {diag['theatres']} theatres; "
              f"mode={AMC_SAMPLED_PRICE_MODE}):")
        for rank, n, med, assumed in diag["by_rank"]:
            print(f"    format rank {rank}: n={n:4d} median adult ${med:5.2f} vs assumed ${assumed:5.2f} ({(med / assumed - 1) * 100:+.0f}%)")

    print(f"\n{'='*70}")


if __name__ == "__main__":
    main()
