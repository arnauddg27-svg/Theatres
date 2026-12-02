#!/usr/bin/env python3
"""
Auto-Calibration — fetches actual daily box office results and calibrates
predictions day-by-day for continuous accuracy improvement.

Runs every Tuesday (after opening weekend numbers are public on The Numbers).
Compares our Thursday/Friday/Saturday/Sunday predictions against actuals,
updates day weights, scale factors, and feeds accuracy into trading confidence.

Usage:
    python3 calibrate.py                          # Auto-calibrate last weekend
    python3 calibrate.py --weekend 2026-11-20     # Grade an earlier weekend's missed films
    python3 calibrate.py --actual "Movie" 85.3    # Manual total override
    python3 calibrate.py --actual "Movie" 85.3 --daily-actuals Thursday=10,Friday=22,Saturday=26,Sunday=27
    python3 calibrate.py --history                 # Show past predictions vs actuals
"""

import html
import json
import os
import re
import statistics
import sys
from datetime import datetime, timedelta

try:
    import requests
except ModuleNotFoundError:
    requests = None
import seat_regression
import holdover
import small_film_gate
from forecast_evaluation import grade_forecast_checkpoints
from actuals_quality import (model_window_actual, revise_reported_daily_actuals,
                             standard_opening_total)
from calibration_freeze import (calibration_has_weekend,
                                load_calibration_freeze,
                                save_calibration_freeze)
from model_calibration import (MIN_DAILY_CALIBRATION_COVERAGE,
                               SNAPSHOT_LEAD_BUCKETS,
                               excluded_calibration_days,
                               sanitize_calibration, recalibrate_scale_factor,
                               recalibrate_day_scale_factors,
                               recalibrate_snapshot_day_scale_factors,
                               recalibrate_snapshot_lead_scale_factors,
                               snapshot_calibration_support)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CALIBRATION_JSON = os.path.join(DATA_DIR, "calibration.json")

DEFAULT_CALIBRATION = {
    "history": [],
    "calibration_factors": {
        "amc_market_share": 0.25,
        "overall_scale_factor": 1.0,
        "day_weights": {
            "Thursday": 0.12,
            "Friday": 0.32,
            "Saturday": 0.33,
            "Sunday": 0.23,
        },
        "snapshot_to_day_scale_factors": {
            "Thursday": 1.0,
            "Friday": 1.0,
            "Saturday": 1.0,
            "Sunday": 1.0,
        },
        "snapshot_to_lead_scale_factors": {
            "same_day": 1.0,
            "next_day": 1.0,
            "multi_day": 1.0,
            "long_lead": 1.0,
        },
        "snapshot_calibration_support": {
            "days": {
                "Thursday": {"n": 0, "support": 0.0},
                "Friday": {"n": 0, "support": 0.0},
                "Saturday": {"n": 0, "support": 0.0},
                "Sunday": {"n": 0, "support": 0.0},
            },
            "leads": {
                "same_day": {"n": 0, "support": 0.0},
                "next_day": {"n": 0, "support": 0.0},
                "multi_day": {"n": 0, "support": 0.0},
                "long_lead": {"n": 0, "support": 0.0},
            },
        },
        "format_scale_factors": {},
        "historical_accuracy": [],
        "last_updated": None,
    },
}

OPENING_WEEKEND_DAYS = ("Thursday", "Friday", "Saturday", "Sunday")


def _positive_float(value):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _normalize_model_cohort_key(cohorts):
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


def parse_daily_actuals_arg(raw):
    """Parse --daily-actuals values like Thursday=10.0,Friday=22.5."""
    if not raw:
        return {}

    canonical = {day.lower(): day for day in OPENING_WEEKEND_DAYS}
    parsed = {}
    for chunk in raw.split(","):
        part = chunk.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"Daily actual must be Day=value, got {part!r}")
        day_raw, value_raw = part.split("=", 1)
        day_key = day_raw.strip().lower()
        if day_key not in canonical:
            raise ValueError(f"Unknown opening-weekend day {day_raw!r}")
        day = canonical[day_key]
        if day in parsed:
            raise ValueError(f"Duplicate daily actual for {day}")
        try:
            value = float(value_raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid gross for {day}: {value_raw!r}") from exc
        if value <= 0:
            raise ValueError(f"Gross for {day} must be positive")
        parsed[day] = value

    return {day: parsed[day] for day in OPENING_WEEKEND_DAYS if day in parsed}


def daily_actuals_from_reported_total(movie, actual_total, daily_actual_overrides,
                                      daily_actual_override_for):
    """Use known daily reports plus an unlabeled weekend remainder.

    A manual total often arrives before the final daily table is available.
    If we already have reported Thursday/Friday overrides, keep those real
    daily actuals for calibration and put the unresolved balance in a
    non-day bucket. That preserves the true weekend total without inventing a
    Saturday/Sunday split.
    """
    known = {}
    for day in OPENING_WEEKEND_DAYS:
        override = daily_actual_override_for(movie, day, daily_actual_overrides)
        if not override:
            continue
        gross = _positive_float(override.get("gross_m"))
        if gross is None:
            continue
        known[day] = gross

    known_total = sum(known.values())
    if not known or known_total <= 0 or known_total >= actual_total:
        return {"Weekend": actual_total}

    remainder = actual_total - known_total
    if remainder <= max(0.05, actual_total * 0.005):
        return known

    known["WeekendRemainder"] = remainder
    return known


def _weekend_through_date(weekend_of):
    """Last day of the opening weekend (Sunday) for leak-safe side inputs.

    The recorded prediction already uses the whole weekend's captured seat
    rows, so the weekend's own Sunday is the right horizon: it keeps inputs
    consistent with that data while excluding anything published after the
    weekend closed.
    """
    try:
        friday = datetime.strptime(weekend_of, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    return (friday + timedelta(days=2)).strftime("%Y-%m-%d")


def actual_status_is_final(entry):
    """Legacy calibration rows without status are treated as final actuals."""
    return (entry.get("actual_status") or "final") != "provisional"


def final_calibrated_movies(cal, weekend_of):
    """Movies with final actuals already recorded for a weekend."""
    return {
        h["movie"] for h in cal.get("history", [])
        if h.get("weekend_of") == weekend_of
        and h.get("movie")
        and actual_status_is_final(h)
    }


def _remember_reference_amc_theatres(cal, reference_amc_theatres, model_cohort_key=None):
    reference = _positive_float(reference_amc_theatres)
    if not reference:
        return None

    ref = int(round(reference))
    factors = cal.setdefault("calibration_factors", {})
    cohort_key = _normalize_model_cohort_key(model_cohort_key)
    if cohort_key:
        factors.setdefault("reference_amc_theatres_by_cohort", {})[cohort_key] = ref
        if cohort_key == "core":
            factors.setdefault("reference_amc_theatres", ref)
    else:
        factors.setdefault("reference_amc_theatres", ref)
    return ref


def load_calibration():
    if os.path.exists(CALIBRATION_JSON):
        with open(CALIBRATION_JSON, "r") as f:
            cal = json.load(f)
    else:
        cal = json.loads(json.dumps(DEFAULT_CALIBRATION))
    return sanitize_calibration(
        cal,
        day_weights_default=DEFAULT_CALIBRATION["calibration_factors"]["day_weights"],
        default_market_share=DEFAULT_CALIBRATION["calibration_factors"]["amc_market_share"],
    )


def load_prediction_calibration(weekend_of, fallback_cal, require_freeze=False):
    """Use the pre-actual freeze when recording/replacing actuals for a weekend."""
    try:
        frozen = load_calibration_freeze(DATA_DIR, weekend_of)
    except FileNotFoundError:
        if require_freeze:
            raise FileNotFoundError(
                f"Missing pre-actual calibration freeze for {weekend_of}; "
                "refusing to record actuals from live calibration."
            )
        return fallback_cal
    return sanitize_calibration(
        frozen,
        day_weights_default=DEFAULT_CALIBRATION["calibration_factors"]["day_weights"],
        default_market_share=DEFAULT_CALIBRATION["calibration_factors"]["amc_market_share"],
    )


def reset_calibration_factors_to_prediction_baseline(cal, prediction_cal):
    """Anchor actual recording to the clean pre-actual calibration baseline."""
    factors = prediction_cal.get("calibration_factors")
    if isinstance(factors, dict):
        cal["calibration_factors"] = json.loads(json.dumps(factors))
        cal["calibration_factors"].setdefault("historical_accuracy", [])


def accuracy_entry_from_history(entry):
    """Build the historical_accuracy row implied by one calibration history row."""
    # predicted_mid covers Thursday-Sunday: grade it on the matching window.
    total_actual = model_window_actual(entry)
    total_predicted = _positive_float(entry.get("predicted_mid"))
    if not total_actual or not total_predicted or entry.get("replay_unavailable"):
        # replay_unavailable: predicted_mid is the live headline standing in
        # for a replay the model could not produce; not a model accuracy row.
        return None

    daily_actuals = entry.get("daily_actuals", {}) or {}
    daily_predictions = entry.get("daily_predictions", {}) or {}
    accuracy_entry = {
        "movie": entry.get("movie"),
        "weekend_of": entry.get("weekend_of"),
        "abs_error_pct": round(abs(total_predicted - total_actual) / total_actual * 100, 1),
        "n_theatres": entry.get("n_theatres", 0),
        "n_days": entry.get("n_days", entry.get("days_collected", 0)),
        "coverage_ratio": entry.get("coverage_ratio"),
        "daily_coverage_ratios": entry.get("daily_coverage_ratios", {}),
        "daily_errors": {
            day: round(abs(daily_predictions.get(day, 0) - daily_actuals.get(day, 0))
                       / daily_actuals[day] * 100, 1)
            for day in daily_actuals
            if daily_actuals[day] > 0 and day in daily_predictions
        },
    }
    if entry.get("model_cohort_key"):
        accuracy_entry["model_cohort_key"] = entry["model_cohort_key"]
    if entry.get("reference_amc_theatres"):
        accuracy_entry["reference_amc_theatres"] = entry["reference_amc_theatres"]
    return accuracy_entry


def snapshot_calibration_fields_from_prediction(pred):
    """Extract per-day snapshot predictions for future snapshot calibration."""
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


def rebuild_historical_accuracy(cal):
    """Recreate confidence-tracking accuracy rows from retained history."""
    factors = cal.setdefault("calibration_factors", {})
    rebuilt = [
        accuracy
        for accuracy in (
            accuracy_entry_from_history(entry)
            for entry in cal.get("history", [])[-20:]
        )
        if accuracy
    ]
    factors["historical_accuracy"] = rebuilt[-20:]
    return factors["historical_accuracy"]


def save_calibration(cal):
    """Persist calibration atomically.

    NOTE for diagnostics: the on-disk calibration_factors.regression block is
    effectively a CACHE — sanitize_calibration refits it from history on every
    load_calibration(), so production always runs the fresh fit even when the
    file lags. Reading the raw JSON to judge "what factors production uses"
    is therefore misleading (it misled two audits before this note).
    """
    # Atomic write (temp file + rename): a crash or concurrent writer mid-dump
    # must never leave calibration.json truncated/corrupted.
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp_path = CALIBRATION_JSON + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(cal, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, CALIBRATION_JSON)


# ── Fetch Daily Actuals from The Numbers ────────────────────────────────────

def fetch_daily_chart(date_str):
    """Fetch daily domestic box office chart from The Numbers.

    Returns dict of {movie_title: gross_in_millions}.
    The Numbers publishes daily data by the next morning — reliable by Tuesday.
    """
    if requests is None:
        print(f"  ⚠️  requests is not installed; cannot fetch The Numbers for {date_str}")
        return {}

    url = f"https://www.the-numbers.com/box-office-chart/daily/{date_str.replace('-', '/')}"
    # The Numbers can be slow on cold cache hits; the previous 10s timeout
    # caused intermittent day drops that silently understated weekend totals
    # (e.g. weekend of 2026-04-24 lost Friday's $39.5M, recording $57.5M
    # instead of $97M). 30s + one retry covers the common case.
    resp = None
    for attempt in range(2):
        try:
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0 BoxOfficeTracker/1.0"}, timeout=30)
            if resp.status_code != 200:
                print(f"  ⚠️  The Numbers returned HTTP {resp.status_code} for {date_str}")
                return {}
            break
        except Exception as e:
            if attempt == 0:
                continue
            print(f"  ⚠️  The Numbers fetch failed for {date_str} after retry: {e}")
            return {}
    if resp is None:
        return {}

    results = {}
    table = re.search(r'<table[^>]*>(.*?)</table>', resp.text, re.DOTALL)
    if not table:
        return {}

    rows = re.findall(r'<tr[^>]*>(.*?)</tr>', table.group(1), re.DOTALL)
    for row in rows:
        cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
        clean = [html.unescape(re.sub(r'<[^>]+>', '', c)).strip() for c in cells]
        if len(clean) >= 4:
            movie = clean[2]
            gross_str = clean[3].replace('$', '').replace(',', '')
            try:
                results[movie] = float(gross_str) / 1_000_000
            except ValueError:
                pass
    return results


def fetch_opening_weekend_daily(movie_title, friday_date):
    """Fetch daily actuals for a movie's opening weekend (Thu-Sun).

    Args:
        movie_title: Movie name to match (fuzzy)
        friday_date: The Friday of opening weekend (YYYY-MM-DD)

    Returns dict of {day_name: gross_in_millions} or None.

    Strategy: try the per-movie page first because it separates Thursday
    PREVIEWS (rank "P", not in the regular daily top-chart) from Friday's
    pure opening-day gross. The Numbers' top-chart endpoint hides preview
    rows, which silently zeros Thursday for any wide-release with previews
    and inflates Friday's apparent share of the weekend in our day_weights
    calibration. If the movie page lookup fails, fall back to the daily
    chart for each date (legacy behavior).
    """
    movie_daily = fetch_movie_daily_history(movie_title, friday_date)
    if movie_daily:
        return movie_daily

    friday = datetime.strptime(friday_date, "%Y-%m-%d")
    dates = [
        ("Thursday", (friday - timedelta(days=1)).strftime("%Y-%m-%d")),
        ("Friday", friday.strftime("%Y-%m-%d")),
        ("Saturday", (friday + timedelta(days=1)).strftime("%Y-%m-%d")),
        ("Sunday", (friday + timedelta(days=2)).strftime("%Y-%m-%d")),
    ]

    movie_lower = movie_title.lower()
    movie_words = set(re.sub(r'[^a-z0-9\s]', '', movie_lower).split())
    daily = {}

    for day_name, date_str in dates:
        chart = fetch_daily_chart(date_str)
        best_gross = None
        best_score = 0.0
        for title, gross in chart.items():
            title_words = set(re.sub(r'[^a-z0-9\s]', '', title.lower()).split())
            if not title_words:
                continue
            overlap = len(movie_words & title_words) / max(len(movie_words), len(title_words))
            # Require at least 60% word overlap to avoid false matches
            if overlap > best_score and overlap >= 0.6:
                best_score = overlap
                best_gross = gross
        if best_gross is not None:
            daily[day_name] = best_gross

    if daily:
        from actuals_quality import ReportedDailyGrosses, token_thursday
        return ReportedDailyGrosses(daily, non_preview_thursday=bool(daily.get("Thursday"))
                                    and not token_thursday(daily.get("Thursday"), daily.get("Friday")))
    return None


# "Disney's ", "Tyler Perry's ": one or two words and a possessive, at the start.
OWNER_PREFIX = re.compile(r"^(?:[\w.]+\s)?[\w.]+['\u2019]s\s+")


def numbers_chart_movie_urls(movie_title, friday_date):
    """Canonical /movie/ links for an unambiguous title match on the Friday
    daily chart (country/director suffixes like 'Fjord-(2026-Norway)')."""
    def title_key(value):
        words = re.sub(r'[^a-z0-9 ]', ' ', html.unescape(value).lower()).split()
        return tuple(w for w in words if w not in {"the", "a", "an", "and"})

    candidates = []
    if requests is not None:
        try:
            chart = requests.get(
                "https://www.the-numbers.com/box-office-chart/daily/" + friday_date.replace("-", "/"),
                headers={"User-Agent": "Mozilla/5.0 BoxOfficeTracker/1.0"}, timeout=30)
            if chart.status_code == 200:
                matches, prefixed = set(), set()
                wanted = title_key(movie_title)
                for href, label in re.findall(r'<a[^>]+href=[\"\']([^\"\']+)[\"\'][^>]*>(.*?)</a>', chart.text, re.DOTALL):
                    if not href.startswith("/movie/"):
                        continue
                    text = html.unescape(re.sub(r'<[^>]+>', '', label)).strip()
                    key = title_key(text)
                    link = "https://www.the-numbers.com" + href.split("#")[0]
                    if key == wanted:
                        matches.add(link)
                    elif title_key(OWNER_PREFIX.sub("", text)) == wanted:
                        # An owner's name put in front after release: 'Hexed'
                        # became 'Disney's Hexed' on 2026-12-01, every guessed
                        # address went 404 and its days stopped being read.
                        prefixed.add(link)
                    elif len(wanted) >= 2 and key[-len(wanted):] == wanted:
                        # A franchise prefix on the chart only ('Star Wars: The
                        # Mandalorian and Grogu' for 'The Mandalorian and
                        # Grogu', never re-read until 2026-11-27).
                        prefixed.add(link)
                if len(matches) == 1:
                    candidates.extend(matches)
                elif not matches and len(prefixed) == 1:
                    candidates.extend(prefixed)
        except Exception:
            pass
    return candidates


def numbers_movie_urls(movie_title, friday_date):
    """Resolve canonical chart links before trying conventional title slugs.

    Country/director suffixes and leading articles make guessed URLs unreliable.
    Only an unambiguous title match from the requested day's chart is accepted.
    """
    candidates = numbers_chart_movie_urls(movie_title, friday_date)
    slug_title = re.sub(r'\s*\((?:19|20)\d{2}\)\s*$', '', movie_title).replace('&', 'and')
    slug = re.sub(r'\s+', '-', re.sub(r'[^a-zA-Z0-9\s-]', '', slug_title).strip())
    article = re.match(r'^(The|A|An)-(.+)$', slug)
    slugs = ([article[2] + '-' + article[1]] if article else []) + [slug]
    year = int(friday_date[:4])
    for item in slugs:
        candidates.extend(f"https://www.the-numbers.com/movie/{item}{suffix}"
                          for suffix in (f"-({year})", f"-({year - 1})", ""))
    return list(dict.fromkeys(candidates))


def fetch_movie_daily_history(movie_title, friday_date):
    """Scrape the per-movie daily-history table from The Numbers.

    Unlike the daily top-chart, this table includes a separate Thursday
    PREVIEWS row (rank "P") so we can distinguish preview revenue from
    pure-Friday gross. Preview rows have rank "P" and theatre count 0;
    they're returned under the "Thursday" key as preview-only revenue.

    Returns dict of {day_name: gross_in_millions} or None on failure.
    """
    if requests is None:
        return None

    friday = datetime.strptime(friday_date, "%Y-%m-%d")
    candidates = numbers_movie_urls(movie_title, friday_date)

    for url in candidates:
        try:
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0 BoxOfficeTracker/1.0"},
                                timeout=30, allow_redirects=True)
            if resp.status_code != 200:
                continue
        except Exception:
            continue

        # Locate the Daily Box Office Performance section
        section_match = re.search(r'Daily Box Office Performance.*?</table>', resp.text, re.DOTALL)
        if not section_match:
            continue

        # Build {date_str -> (rank, gross_millions)} from the daily rows
        rows = re.findall(r'<tr[^>]*>(.*?)</tr>', section_match.group(0), re.DOTALL)
        date_grosses = {}
        for row in rows:
            cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
            # Decode HTML entities (&nbsp; etc.) BEFORE collapsing whitespace,
            # otherwise the date column ends up as 'Apr&nbsp;23,&nbsp;2026'
            # and strptime silently fails for every row.
            clean = [html.unescape(re.sub(r'<[^>]+>', ' ', c)).replace('\xa0', ' ').strip() for c in cells]
            clean = [re.sub(r'\s+', ' ', c) for c in clean]
            if len(clean) < 3:
                continue
            date_raw = clean[0]
            rank = clean[1]
            gross_str = clean[2].replace('$', '').replace(',', '')
            try:
                date_dt = datetime.strptime(date_raw, "%b %d, %Y")
            except ValueError:
                continue
            try:
                gross_m = float(gross_str) / 1_000_000
            except ValueError:
                continue
            date_grosses[date_dt.strftime("%Y-%m-%d")] = (rank, gross_m)

        if not date_grosses:
            continue

        # Map to weekend day labels. Thursday picks up the Preview row even
        # though "regular" daily-chart Thursday would be 0 for this movie.
        # The release-day Friday row may already include those previews as
        # part of the industry "opening day" figure. When a preview row is
        # present, subtract it so our Thursday + Friday day-by-day model does
        # not double-count previews.
        thursday = (friday - timedelta(days=1)).strftime("%Y-%m-%d")
        daily = {}
        for day_name, days_offset in [
            ("Thursday", -1), ("Friday", 0), ("Saturday", 1), ("Sunday", 2)
        ]:
            d = (friday + timedelta(days=days_offset)).strftime("%Y-%m-%d")
            if d in date_grosses:
                rank, gross = date_grosses[d]
                daily[day_name] = gross
        thursday_rank = date_grosses.get(thursday, ("", 0))[0]
        if (
            str(thursday_rank).strip().upper() == "P"
            and daily.get("Thursday", 0) > 0
            and daily.get("Friday", 0) > daily.get("Thursday", 0)
        ):
            daily["Friday"] = max(0.0, daily["Friday"] - daily["Thursday"])
        if daily:
            from actuals_quality import ReportedDailyGrosses, token_thursday
            return ReportedDailyGrosses(daily, source_url=url,
                                       non_preview_thursday=bool(daily.get("Thursday"))
                                       and str(thursday_rank).strip().upper() != "P"
                                       and not token_thursday(daily.get("Thursday"), daily.get("Friday")))

    return None


# ── Calibration Logic ───────────────────────────────────────────────────────

def _live_headline(movie, weekend_of):
    """What the live forecast showed for this film (prediction log), or None."""
    try:
        from predict import live_headline_for
        return live_headline_for(movie, weekend_of)
    except Exception:
        return None


def record_result(cal, movie, weekend_of, predicted_mid, predicted_low,
                  predicted_high, daily_actuals, daily_predictions,
                  n_theatres, n_days, daily_theatre_counts=None,
                  daily_coverage_ratios=None, raw_daily_predictions=None,
                  snapshot_daily_predictions=None,
                  snapshot_daily_coverage_ratios=None,
                  snapshot_daily_lead_buckets=None,
                  reference_amc_theatres=None, model_cohort_key=None,
                  social_signal=None, model_version=None,
                  actual_source=None, actual_status="final",
                  replace_existing=False, daily_sellout_fractions=None,
                  exclude_from_day_weights=False, data_outage=False,
                  live_headline=None, graded_only_reason=None,
                  replay_unavailable=False):
    """Record daily predicted-vs-actual and update all calibration factors.

    predicted_mid stays the REPLAY (the calibration ground truth for fits).
    live_headline, when the prediction log has one, is what the live run
    showed before the weekend closed — the number to GRADE. On outage
    weekends the two differ a lot (2026-09-11: Practical Magic 2 shown
    $32.4M, replay $23.0M, actual $30.0M), and grading the replay made the
    model look worse than it was."""
    # actual_total is the 3-day opening (Fri-Sun + Thursday PREVIEWS). The
    # model's replay and live headline cover Thursday-Sunday, so for a film
    # that opened before Friday they are graded against the Thu-Sun total
    # (graded_actual) while actual_total keeps the figure markets settle on.
    non_preview_thursday = bool(getattr(daily_actuals, "non_preview_thursday", False))
    total_actual = standard_opening_total(daily_actuals, non_preview_thursday)
    graded_actual = sum(daily_actuals.values())
    total_predicted = predicted_mid

    error_pct = ((total_predicted - graded_actual) / graded_actual * 100
                 if graded_actual > 0 else None)

    entry = {
        "movie": movie,
        "weekend_of": weekend_of,
        "date": datetime.now().strftime("%Y-%m-%d"),
        "predicted_mid": round(total_predicted, 2),
        "predicted_low": round(predicted_low, 2),
        "predicted_high": round(predicted_high, 2),
        "actual_total": round(total_actual, 2),
        "daily_actuals": {k: round(v, 2) for k, v in daily_actuals.items()},
        "daily_predictions": {k: round(v, 2) for k, v in daily_predictions.items()},
        "error_pct": round(error_pct, 1) if error_pct is not None else None,
        "n_theatres": n_theatres,
        "n_days": n_days,
    }
    if model_version:
        entry["model_version"] = model_version
    if live_headline and live_headline.get("mid_m"):
        entry["live_headline"] = dict(live_headline)
        entry["live_headline"]["checkpoints"] = grade_forecast_checkpoints(
            live_headline.get("checkpoints"), graded_actual)
        if graded_actual > 0:
            entry["live_error_pct"] = round(
                (float(live_headline["mid_m"]) - graded_actual) / graded_actual * 100, 1)
    if exclude_from_day_weights:
        entry["exclude_from_day_weights"] = True
    if data_outage:
        # Recorded for the record, excluded from every fit (see
        # seat_regression.is_data_outage_entry).
        entry["data_outage"] = True
    cohort_key = _normalize_model_cohort_key(model_cohort_key)
    if cohort_key:
        entry["model_cohort_key"] = cohort_key
    reference = None if graded_only_reason else _remember_reference_amc_theatres(
        cal,
        reference_amc_theatres,
        model_cohort_key=cohort_key,
    )
    if reference:
        entry["reference_amc_theatres"] = reference
    if actual_source:
        entry["actual_source"] = actual_source
    if actual_status:
        entry["actual_status"] = actual_status
    if daily_actuals.get("Friday") and not daily_actuals.get("Thursday"):
        # A missing preview row is unknown, never evidence of zero previews.
        entry["previews_folded_into_friday"] = True
    if getattr(daily_actuals, "source_url", ""):
        entry["daily_actuals_source"] = daily_actuals.source_url
    if getattr(daily_actuals, "non_preview_thursday", False):
        entry["non_preview_thursday"] = True
        entry["exclude_from_calibration"] = True
        entry["calibration_exclusion_reason"] = "Regular Thursday for a non-Friday opener; not preview revenue."
        entry["actual_thu_sun_total"] = round(graded_actual, 2)
    if raw_daily_predictions:
        entry["raw_daily_predictions"] = {
            k: round(v, 2) for k, v in raw_daily_predictions.items()
        }
    if daily_sellout_fractions:
        # Demand-censoring signal for the seat regression (fraction of captured
        # showtimes at >=95% occupancy that day).
        entry["daily_sellout_fractions"] = {
            k: round(min(1.0, max(0.0, float(v))), 4)
            for k, v in daily_sellout_fractions.items()
            if v is not None
        }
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
    factors = cal["calibration_factors"]
    if replace_existing:
        movie_key = movie.strip().lower()
        cal["history"] = [
            h for h in cal["history"]
            if not (
                (h.get("movie") or "").strip().lower() == movie_key
                and h.get("weekend_of") == weekend_of
            )
        ]
        factors["historical_accuracy"] = [
            h for h in factors.get("historical_accuracy", [])
            if not (
                (h.get("movie") or "").strip().lower() == movie_key
                and h.get("weekend_of") == weekend_of
            )
        ]

    if graded_only_reason:
        # Graded against the live headline, never a fit input. data_outage is
        # the flag every fit, stage band and bracket sigma already skips
        # (seat_regression.is_data_outage_entry); no factor is refitted here.
        entry["data_outage"] = True
        entry["data_outage_reason"] = graded_only_reason
        if replay_unavailable:
            # predicted_* repeat the live headline: the model has no replay.
            entry["replay_unavailable"] = True
        cal["history"].append(entry)
        save_calibration(cal)
        return entry

    cal["history"].append(entry)

    factors["regression"] = seat_regression.fit_regression_calibration(cal["history"])
    for _dead in ("day_scale_factors", "overall_scale_factor",
                  "snapshot_to_day_scale_factors", "snapshot_to_lead_scale_factors"):
        factors.pop(_dead, None)
    factors["snapshot_calibration_support"] = snapshot_calibration_support(
        seat_regression.fitting_history(cal["history"])
    )

    # Use the same independently reported, complete day splits as the model.
    factors["day_weights"] = seat_regression.learn_day_shares(cal["history"])

    # 3. Update per-day accuracy (predicted vs actual for each day)
    day_errors = {}
    for h in seat_regression.fitting_history(cal["history"]):
        da = h.get("daily_actuals", {})
        dp = h.get("daily_predictions", {})
        for day in da:
            if day in dp and dp[day] > 0 and da[day] > 0:
                err = abs(dp[day] - da[day]) / da[day]
                day_errors.setdefault(day, []).append(err)

    # 4. Update AMC market share
    share_estimates = []
    for h in seat_regression.fitting_history(cal["history"]):
        if h.get("actual_total", 0) > 0 and h.get("predicted_mid", 0) > 0:
            share = factors.get("amc_market_share", 0.25)
            implied = (h["predicted_mid"] * share) / h["actual_total"]
            if 0.15 < implied < 0.40:
                share_estimates.append(implied)
    if share_estimates:
        factors["amc_market_share"] = round(statistics.median(share_estimates), 4)

    # 5. Update historical accuracy (drives trading confidence)
    if graded_actual > 0 and total_predicted > 0:
        abs_error = abs(total_predicted - graded_actual) / graded_actual
        accuracy_entry = {
            "movie": movie,
            "weekend_of": weekend_of,
            "abs_error_pct": round(abs_error * 100, 1),
            "n_theatres": n_theatres,
            "n_days": n_days,
            "coverage_ratio": entry.get("coverage_ratio"),
            "daily_coverage_ratios": entry.get("daily_coverage_ratios", {}),
            "daily_errors": {
                day: round(abs(daily_predictions.get(day, 0) - daily_actuals.get(day, 0))
                           / daily_actuals[day] * 100, 1)
                for day in daily_actuals
                if daily_actuals[day] > 0 and day in daily_predictions
            },
        }
        if entry.get("model_cohort_key"):
            accuracy_entry["model_cohort_key"] = entry["model_cohort_key"]
        if entry.get("reference_amc_theatres"):
            accuracy_entry["reference_amc_theatres"] = entry["reference_amc_theatres"]
        factors["historical_accuracy"].append(accuracy_entry)
        factors["historical_accuracy"] = factors["historical_accuracy"][-20:]

    factors["last_updated"] = datetime.now().strftime("%Y-%m-%d")
    save_calibration(cal)
    return entry


def _movie_weekend_key(movie, weekend_of):
    return ((movie or "").strip().lower(), weekend_of)


def _drop_existing_pending_entries(cal, weekend_of, pending):
    """Remove provisional/final rows that this pending batch will replace."""
    keys = {
        _movie_weekend_key(item.get("movie"), weekend_of)
        for item in pending
        if item.get("movie")
    }
    if not keys:
        return

    cal["history"] = [
        h for h in cal.get("history", [])
        if _movie_weekend_key(h.get("movie"), h.get("weekend_of")) not in keys
    ]

    factors = cal.setdefault("calibration_factors", {})
    factors["historical_accuracy"] = [
        h for h in factors.get("historical_accuracy", [])
        if _movie_weekend_key(h.get("movie"), h.get("weekend_of")) not in keys
    ]


def record_pending_calibrations(cal, prediction_cal, weekend_of, pending,
                                actual_source="The Numbers auto-calibrate",
                                actual_status="final"):
    """Record a batch of actuals against one clean pre-actual baseline."""
    if not pending:
        return []

    _drop_existing_pending_entries(cal, weekend_of, pending)
    if any(not item.get("graded_only_reason") for item in pending):
        reset_calibration_factors_to_prediction_baseline(cal, prediction_cal)
        rebuild_historical_accuracy(cal)

    entries = []
    for item in pending:
        pred = item["pred"]
        predicted, predicted_low, predicted_high = item["regression_prediction"]
        entry = record_result(
            cal, item["movie"], weekend_of,
            predicted_mid=predicted,
            predicted_low=predicted_low,
            predicted_high=predicted_high,
            daily_actuals=item["daily_actuals"],
            daily_predictions=item["daily_predictions"],
            n_theatres=pred["n_theatres_total"],
            n_days=pred["n_days"],
            daily_theatre_counts=item.get("daily_theatre_counts"),
            daily_coverage_ratios=item.get("daily_coverage_ratios"),
            raw_daily_predictions=item.get("raw_daily_predictions"),
            daily_sellout_fractions=item.get("daily_sellout_fractions"),
            snapshot_daily_predictions=item.get("snapshot_daily_predictions"),
            snapshot_daily_coverage_ratios=item.get("snapshot_daily_coverage_ratios"),
            snapshot_daily_lead_buckets=item.get("snapshot_daily_lead_buckets"),
            reference_amc_theatres=pred.get("reference_amc_theatres"),
            model_cohort_key=pred.get("model_cohort_key"),
            social_signal=item.get("social_signal"),
            model_version=pred.get("model_version"),
            actual_source=actual_source,
            actual_status=actual_status,
            replace_existing=True,
            data_outage=bool(pred.get("data_outage")),
            live_headline=_live_headline(item["movie"], weekend_of),
            graded_only_reason=item.get("graded_only_reason"),
            replay_unavailable=bool(pred.get("replay_unavailable")),
        )
        entries.append(entry)

    return entries


def predict_pre_actual_movie(predict_movie_fn, movie, seat_data, poly_data, cal,
                             **kwargs):
    """Replay a forecast without letting reported actual override CSV leak in."""
    kwargs = dict(kwargs)
    kwargs["daily_actual_overrides"] = {}
    return predict_movie_fn(movie, seat_data, poly_data, cal, **kwargs)


# ── Re-verification of recorded actuals ─────────────────────────────────────

# calibrate records a weekend once (Wednesday) and final_calibrated_movies then
# skips the film for good, so whatever The Numbers showed that morning stayed
# on file: Primetime (2026-09-25) kept a $4.59M Sunday that settled at $4.22M
# ($19.2M recorded vs the $18.83M the market resolved on). Each run therefore
# re-reads the films of the last few weekends and revises what moved.
REVERIFY_WEEKS = 6
# Stored days are rounded to $0.01M; anything inside this is rounding, not a
# revision, and must not grow the actuals_revision chain.
REVERIFY_DAY_TOLERANCE_M = 0.011
REVERIFY_TOTAL_TOLERANCE = 0.002


def reported_actuals_differ(entry, daily):
    """True when a fresh daily table changes the record (pure; unit-tested)."""
    non_preview = bool(getattr(daily, "non_preview_thursday", False))
    if non_preview != bool(entry.get("non_preview_thursday")):
        return True
    if non_preview and not entry.get("actual_thu_sun_total"):
        return True
    stored = entry.get("daily_actuals") or {}
    days = [d for d in OPENING_WEEKEND_DAYS if d in daily or d in stored]
    if any(abs(float(daily.get(d) or 0) - float(stored.get(d) or 0)) > REVERIFY_DAY_TOLERANCE_M
           for d in days):
        return True
    total = standard_opening_total({d: daily[d] for d in OPENING_WEEKEND_DAYS if d in daily},
                                   non_preview)
    recorded = _positive_float(entry.get("actual_total", entry.get("actual")))
    return bool(not recorded or abs(total - recorded) / recorded > REVERIFY_TOTAL_TOLERANCE)


def refresh_fitted_factors(cal):
    """Refit everything record_result derives from history (after a revision)."""
    factors = cal.setdefault("calibration_factors", {})
    factors["regression"] = seat_regression.fit_regression_calibration(cal["history"])
    factors["snapshot_calibration_support"] = snapshot_calibration_support(
        seat_regression.fitting_history(cal["history"]))
    factors["day_weights"] = seat_regression.learn_day_shares(cal["history"])
    rebuild_historical_accuracy(cal)
    factors["last_updated"] = datetime.now().strftime("%Y-%m-%d")


def reverify_recent_actuals(cal, today=None, weeks=REVERIFY_WEEKS, fetch=None,
                            skip_weekends=()):
    """Re-read The Numbers for recently recorded films; revise what changed.

    Returns the list of (movie, weekend_of, old_total, new_total) revised. The
    prior record is kept under actuals_revision, so historical replays still
    see what was known at the time (actuals_quality.actuals_as_of)."""
    fetch = fetch or fetch_movie_daily_history
    today = today or datetime.now().strftime("%Y-%m-%d")
    earliest = (datetime.strptime(today, "%Y-%m-%d")
                - timedelta(weeks=weeks)).strftime("%Y-%m-%d")
    revised = []
    for entry in cal.get("history", []):
        weekend = entry.get("weekend_of") or ""
        if not (earliest <= weekend < today) or weekend in skip_weekends:
            continue
        if entry.get("data_outage") and not entry.get("daily_actuals"):
            continue
        try:
            daily = fetch(entry.get("movie"), weekend)
        except Exception as e:  # a fetch hiccup must not break calibration
            print(f"    ⚠️  re-verify fetch failed for {entry.get('movie')}: {e}")
            continue
        if not daily or not {"Friday", "Saturday", "Sunday"} <= set(daily):
            continue
        if not reported_actuals_differ(entry, daily):
            entry["actuals_verified_at"] = today
            continue
        old = entry.get("actual_total")
        source = getattr(daily, "source_url", "") or "the-numbers.com per-movie daily table"
        if revise_reported_daily_actuals(entry, daily, source, today):
            revised.append((entry.get("movie"), weekend, old, entry.get("actual_total")))
            print(f"    Revised {entry.get('movie')} ({weekend}): "
                  f"${float(old or 0):.2f}M -> ${entry['actual_total']:.2f}M")
    if revised:
        refresh_fitted_factors(cal)
    return revised


def _reverify_and_save(cal, current_weekend):
    print("\n  Re-verifying recently recorded actuals against The Numbers:")
    revised = reverify_recent_actuals(cal, skip_weekends=(current_weekend,))
    if not revised:
        print("    No recorded actual changed.")
    save_calibration(cal)


# A replay made while AMC was unreadable is not a seat-model forecast. The
# Hunger Games (2026-11-20) had Thursday rows from a handful of theatres and
# nothing Friday-Sunday; its replay ($65.6M against $119.3M, -45%) was recorded
# as a normal graded forecast and went into every fit.
AMC_DARK_REASON = "AMC seat rows cover under 10% of the film's theatres Friday-Sunday"
AMC_DARK_MIN_FOOTPRINT = 50
AMC_DARK_SHARE = 0.10


def amc_seat_rows_dark(movie_seat_rows, movie_snapshot_rows, weekend_of):
    """True when post-show AMC seat rows exist for under AMC_DARK_SHARE of the
    theatres that sold the film in advance, on every day Friday-Sunday."""
    try:
        friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    days = {(friday + timedelta(days=d)).isoformat() for d in (0, 1, 2)}
    footprint = {r.get("theatre_name") for rows in (movie_snapshot_rows or {}).values() for r in rows}
    if len(footprint) < AMC_DARK_MIN_FOOTPRINT:
        return False
    read = max((len({r.get("theatre_name") for r in rows})
                for day, rows in (movie_seat_rows or {}).items() if day in days), default=0)
    return read < AMC_DARK_SHARE * len(footprint)


# ── Auto-Calibration Pipeline ──────────────────────────────────────────────

def _last_friday():
    today = datetime.now()
    days_since_friday = (today.weekday() - 4) % 7
    return (today - timedelta(days=days_since_friday)).strftime("%Y-%m-%d")


# A film the live run forecast from reservation snapshots alone has no AMC
# seat-count rows (2026-11-20: I Play Rocky, AMC lane blocked all weekend). The
# loop below used to walk seat_data only, so such a film was never graded. It
# is recorded to grade the live headline and flagged data_outage, which keeps
# it out of every fit. When the model cannot replay it at all (Rocky's live
# headline was the outage fallback, then reported days), the live headline
# stands in for the replay.
NO_SEAT_ROWS_REASON = "No AMC seat-count rows; graded on the live headline, not a fit input."
# 2026-12-02: Focker In-Law, Hexed and Hershey (weekend of 11-27) had AMC rows
# on file -- bridge reads, enough not to count as dark -- that the model could
# not turn into a replay. The stand-in was offered only to films already
# flagged above, so the three printed "No prediction possible" and were never
# recorded: no grade, and no actual for the tables trained on this history
# (chain_presales, chain_pace). Any film without a replay now takes its live
# headline, flagged like the others.
NO_REPLAY_REASON = "No replay possible from the AMC rows on file; graded on the live headline, not a fit input."


def live_headline_stand_in(live):
    """(pred stub, (mid, low, high)) for a film the model cannot replay, or None."""
    mid = _positive_float((live or {}).get("mid_m"))
    if not mid:
        return None
    stub = {"n_theatres_total": 0, "n_days": 0, "replay_unavailable": True}
    return stub, (mid, _positive_float(live.get("low_m")) or mid, _positive_float(live.get("high_m")) or mid)


def calibration_movie_names(seat_data, snapshot_data, weekend_of):
    """Films to grade: everything the live forecast run covers (seat films plus
    snapshot-only ones), minus small-film-gated titles and holdovers."""
    from predict import logged_forecast_movies, movie_mapping_get, prediction_movie_names
    names = prediction_movie_names(seat_data, snapshot_data)
    # A film AMC and the bridge never read is forecast from the tracked titles
    # since 2026-11-28; it has a live headline to grade and no row here.
    for title in logged_forecast_movies(weekend_of):
        if movie_mapping_get({name: True for name in names}, title) is None:
            names.append(title)
    # A film the collectors stopped reading mid-weekend (small_film_gate) has
    # partial evidence; grading it would bias the stage bands (2026-10-23).
    kept = set(small_film_gate.filter_titles(names, weekend_of, "calibrate"))
    # A 2nd/3rd-weekend film is not an opening (holdover.py, 2026-10-31).
    kept &= set(holdover.without_holdovers(names, weekend_of, "calibrate"))
    return [m for m in names if m in kept]


def missed_films(weekend_of, cal=None):
    """Films with a live headline for `weekend_of` and no recorded actual: a
    run could not grade them (no page for the film that day, a crash). The
    scheduled run comes back for the weekend before, so nothing waits on
    someone running --weekend by hand (2026-12-02: three films of 11-27)."""
    from predict import logged_forecast_movies
    cal = cal or load_calibration()
    done = {_movie_weekend_key(e.get("movie"), e.get("weekend_of")) for e in cal.get("history") or []}
    titles = logged_forecast_movies(weekend_of)
    kept = set(small_film_gate.filter_titles(titles, weekend_of, "calibrate catch-up"))
    kept &= set(holdover.without_holdovers(titles, weekend_of, "calibrate catch-up"))
    return [t for t in titles if t in kept and _movie_weekend_key(t, weekend_of) not in done
            and (_live_headline(t, weekend_of) or {}).get("mid_m")]


def auto_calibrate(weekend_of=None):
    """Fetch actual daily results and calibrate against our predictions.

    weekend_of (CLI: --weekend YYYY-MM-DD) grades an earlier weekend's missed
    films; the default is the weekend that just closed."""
    from predict import (regression_prediction_values, load_seat_data,
                         load_polymarket_data, load_theatre_counts,
                         load_pre_reservation_data,
                         load_social_signal_data,
                         load_movie_metadata,
                         daily_calibration_fields_from_prediction,
                         daily_sellout_fractions_from_prediction,
                         national_theatre_count_for_movie,
                         load_cross_chain_occupancy, load_reviews_data,
                         load_showtime_link_daypart_profiles,
                         movie_mapping_get,
                         predict_movie)

    cal = load_calibration()
    last_fri = weekend_of or _last_friday()

    print(f"{'='*60}")
    print(f"  Auto-Calibration — weekend of {last_fri}")
    print(f"{'='*60}")

    already_done = final_calibrated_movies(cal, last_fri)

    seat_data = load_seat_data(weekend_of=last_fri)
    poly_data = load_polymarket_data(weekend_of=last_fri)
    snapshot_data = load_pre_reservation_data(weekend_of=last_fri)
    movies = calibration_movie_names(seat_data, snapshot_data, last_fri)
    social_data = load_social_signal_data(weekend_of=last_fri)
    # National theatre counts feed the AMC-share / national-count blend in
    # predict_movie. Skipping them here makes calibrate.py's "predicted" number
    # disagree with `predict.py --movie X` output and trains the EMA scale
    # factor against the wrong baseline.
    theatre_counts = load_theatre_counts()
    metadata = load_movie_metadata()
    # Same reasoning as theatre_counts above: predict_movie defaults these to
    # None, and each omitted layer silently degrades the recorded prediction —
    # cross-chain falls back to the fleet prior, reviews to a neutral 1.0,
    # daypart rescue off. predicted_mid is the calibration GROUND TRUTH (it
    # feeds the bake-off, the conformal band and every reported MAE), so it
    # must be produced by the same model the forecast path runs.
    # LEAK GUARD: load_reviews_data keeps the LATEST as_of_date per movie, and
    # by calibrate time (Wednesday) reviews.csv already holds Sat/Sun/Mon rows
    # for the closed weekend. Recording predicted_mid from those would give the
    # calibration ground truth — which feeds historical MAE, the tier bake-off
    # and conformal_ratio_band — information the forecast never had, biasing
    # reported accuracy optimistically and narrowing the band. Bound every
    # side input to the weekend's own horizon, as the forecast path does.
    weekend_end = _weekend_through_date(last_fri)
    cross_chain_data = load_cross_chain_occupancy(weekend_of=last_fri,
                                                  through_date=weekend_end)
    reviews_data = load_reviews_data(weekend_of=last_fri, through_date=weekend_end)
    showtime_link_profiles = load_showtime_link_daypart_profiles(weekend_of=last_fri)
    if not showtime_link_profiles:
        # showtime-links.json holds ONE weekend. calibrate runs Wednesday for
        # the weekend that just closed, while the file already points at the
        # upcoming one, so this is {} on every scheduled run. Wiring it in was
        # therefore a no-op that merely LOOKED wired — the same silence these
        # fixes exist to remove. Say it out loud rather than pretend.
        print("  ⚠️  no showtime-link daypart profiles for "
              f"{last_fri} (the links file holds only the current weekend) — "
              "the daypart rescue is inactive for this recording")

    if not movies:
        print(f"\n  No seat or reservation data for weekend {last_fri}. Nothing to calibrate.")
        _reverify_and_save(cal, last_fri)
        return

    eligible_movies = [movie for movie in movies if movie not in already_done]
    if eligible_movies:
        freeze_path = save_calibration_freeze(
            DATA_DIR,
            last_fri,
            cal,
            source="calibrate.py auto_calibrate",
            movies=eligible_movies,
        )
        if freeze_path:
            print(f"\n  Pre-actual calibration freeze: {os.path.relpath(freeze_path, os.getcwd())}")
        elif calibration_has_weekend(cal, last_fri):
            print("\n  ⚠️  Calibration already contains this weekend; not freezing contaminated state.")
    prediction_cal = load_prediction_calibration(
        last_fri,
        cal,
        require_freeze=bool(eligible_movies),
    )

    # Predict everything from a frozen pre-calibration state so later movies do
    # not benefit from actuals recorded earlier in the same Tuesday run.
    pending = []
    for movie in movies:
        if movie in already_done:
            print(f"\n  {movie}: already calibrated, skipping")
            continue

        print(f"\n  {movie}:")
        movie_seat_rows = movie_mapping_get(seat_data, movie, {})
        graded_only_reason = None if movie_seat_rows else NO_SEAT_ROWS_REASON
        if not graded_only_reason and amc_seat_rows_dark(
                movie_seat_rows, movie_mapping_get(snapshot_data, movie, {}), last_fri):
            graded_only_reason = AMC_DARK_REASON
        if graded_only_reason:
            print(f"    {graded_only_reason} — graded on the live headline only")

        nat_count = national_theatre_count_for_movie(
            movie,
            theatre_counts,
            metadata=metadata,
        )

        # Our prediction
        pred = predict_pre_actual_movie(
            predict_movie,
            movie,
            movie_seat_rows,
            poly_data.get(movie, []),
            prediction_cal,
            national_theatre_count=nat_count,
            snapshot_data=movie_mapping_get(snapshot_data, movie, {}),
            social_data=social_data,
            cross_chain_data=cross_chain_data,
            reviews_data=reviews_data,
            showtime_link_profiles=movie_mapping_get(showtime_link_profiles, movie, {}),
        )
        stand_in = None
        if not pred:
            stand_in = live_headline_stand_in(_live_headline(movie, last_fri))
        if stand_in:
            if not graded_only_reason:
                graded_only_reason = NO_REPLAY_REASON
                print(f"    {graded_only_reason}")
            pred, (predicted, predicted_low, predicted_high) = stand_in
            print(f"    No replay possible; live headline ${predicted:.1f}M stands in")
        elif not pred:
            print(f"    No prediction possible")
            continue
        else:
            predicted, predicted_low, predicted_high = regression_prediction_values(pred)
            print(f"    Our regression prediction: ${predicted:.1f}M")

        # Fetch actual daily breakdown
        daily_actuals = fetch_opening_weekend_daily(movie, last_fri)
        if not daily_actuals:
            print(f"    No actual daily data available yet")
            continue

        total_actual = sum(daily_actuals.values())
        if getattr(daily_actuals, "non_preview_thursday", False):
            print(f"    Opened before Friday: 3-day opening "
                  f"${standard_opening_total(daily_actuals, True):.1f}M "
                  f"(recorded as actual_total); Thursday-Sunday below")
        print(f"    Actual total: ${total_actual:.1f}M")
        for day, gross in sorted(daily_actuals.items(),
                                  key=lambda x: ["Thursday","Friday","Saturday","Sunday"].index(x[0])):
            pct = gross / total_actual * 100 if total_actual > 0 else 0
            print(f"      {day}: ${gross:.1f}M ({pct:.1f}%)")

        # Extract our pre-actual per-day seat predictions for calibration.
        # If a reported daily override was used in prediction, the helper keeps
        # the seat-implied value so the model learns the miss.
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

        pending.append({
            "movie": movie,
            "pred": pred,
            "regression_prediction": (predicted, predicted_low, predicted_high),
            "daily_actuals": daily_actuals,
            "daily_predictions": daily_predictions,
            "raw_daily_predictions": raw_daily_predictions,
            "daily_theatre_counts": daily_theatre_counts,
            "daily_coverage_ratios": daily_coverage_ratios,
            "daily_sellout_fractions": daily_sellout_fractions_from_prediction(pred),
            "snapshot_daily_predictions": snapshot_daily_predictions,
            "snapshot_daily_coverage_ratios": snapshot_daily_coverage_ratios,
            "snapshot_daily_lead_buckets": snapshot_daily_lead_buckets,
            "social_signal": pred.get("social_signal"),
            "graded_only_reason": graded_only_reason,
        })

    entries = record_pending_calibrations(cal, prediction_cal, last_fri, pending)

    # After this weekend's fits (frozen above): earlier weekends' finals drift
    # for days after they are first recorded. The revision is dated today, so
    # a replay of any earlier date still sees the record as it stood.
    _reverify_and_save(cal, last_fri)

    for item, entry in zip(pending, entries):
        movie = item["movie"]

        print(f"\n  Recording calibration for {movie}:")

        error = entry["error_pct"]
        direction = "over" if error and error > 0 else "under"
        print(f"    Error: {abs(error):.1f}% ({direction}-predicted)")
        if entry.get("live_error_pct") is not None:
            lh = entry["live_headline"]
            print(f"    Live headline: ${lh['mid_m']:.1f}M ({entry['live_error_pct']:+.1f}%), "
                  f"logged {lh.get('logged_at', '')[:16]}Z; the replay above is the fit input")

        # Show day weight update. Per-day scale factors were replaced by the
        # regression block; record_result pops the old keys, so reading them
        # here (especially factors['overall_scale_factor'] below) would crash.
        new_weights = cal["calibration_factors"]["day_weights"]
        print(f"    Updated day weights:")
        for day in ["Thursday", "Friday", "Saturday", "Sunday"]:
            w = new_weights.get(day, 0)
            print(f"      {day}: weight={w:.1%}")

    # Summary
    factors = cal["calibration_factors"]
    acc = factors.get("historical_accuracy", [])
    if acc:
        mean_err = statistics.mean(a["abs_error_pct"] for a in acc)
        reg = factors.get("regression", {})
        wk = reg.get("weekend", {})
        print(f"\n  Overall: tier={reg.get('active_tier', 'n/a')}, "
              f"honest LOO MAE={wk.get('loo_mae_pct', 'n/a')}%, "
              f"mean error={mean_err:.1f}%, "
              f"movies calibrated={len(cal['history'])}")

    print(f"\n{'='*60}")


def show_history():
    cal = load_calibration()
    history = cal.get("history", [])
    if not history:
        print("No calibration history yet.")
        return

    print(f"\n{'='*70}")
    print(f"  Calibration History")
    print(f"{'='*70}")
    print(f"  {'Movie':<25} {'Weekend':<12} {'Predicted':>10} {'Actual':>10} {'Error':>8}")
    print(f"  {'─'*25} {'─'*12} {'─'*10} {'─'*10} {'─'*8}")
    for h in history:
        pred = f"${h['predicted_mid']:.1f}M"
        # Thu-Sun for a pre-Friday opener: the window the prediction covers.
        actual = f"${model_window_actual(h):.1f}M" if model_window_actual(h) else "—"
        err = f"{h['error_pct']:+.1f}%" if h.get("error_pct") is not None else "—"
        print(f"  {h['movie'][:25]:<25} {h.get('weekend_of','?'):<12} {pred:>10} {actual:>10} {err:>8}")

        # Show daily breakdown if available
        da = h.get("daily_actuals", {})
        dp = h.get("daily_predictions", {})
        dc = h.get("daily_theatre_counts", {}) or {}
        dr = h.get("daily_coverage_ratios", {}) or {}
        excluded_days = excluded_calibration_days(h)
        if da:
            for day in ["Thursday", "Friday", "Saturday", "Sunday"]:
                a = da.get(day)
                p = dp.get(day)
                if a is not None:
                    a_str = f"${a:.1f}M"
                    p_str = f"${p:.1f}M" if p else "—"
                    err_d = f"{abs(p-a)/a*100:.0f}%" if p and a > 0 else "—"
                    coverage = ""
                    if day in dc or day in dr:
                        coverage = (
                            f"  coverage={dc.get(day, '?')} theatres"
                            f"{f' ({dr[day]:.0%})' if day in dr else ''}"
                        )
                    if day in excluded_days:
                        coverage = f"{coverage}  excluded-from-calibration"
                    print(f"    {day:<12} pred={p_str:>8}  actual={a_str:>8}  err={err_d}{coverage}")

    factors = cal.get("calibration_factors", {})
    print(f"\n  AMC share: {factors.get('amc_market_share', 0.25):.2%}")
    print(f"  Day weights: {factors.get('day_weights', {})}")
    _reg = factors.get("regression", {})
    _wk = _reg.get("weekend", {})
    print(f"  Calibration tier: {_reg.get('active_tier')}  (bake-off: {_reg.get('bakeoff')})")
    print(f"  Weekend LOO: MAE%={_wk.get('loo_mae_pct')} hit-rate={_wk.get('loo_hit_rate')} n={_wk.get('n_movies')}")


# ── CLI ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    args = sys.argv[1:]

    if "--history" in args:
        show_history()
    elif "--actual" in args:
        idx = args.index("--actual")
        if idx + 2 >= len(args):
            print("Usage: --actual \"Movie Name\" 85.3 [--daily-actuals Thursday=10,Friday=22,Saturday=26,Sunday=27]")
            sys.exit(1)
        movie_name = args[idx + 1]
        try:
            actual_val = float(args[idx + 2])
        except ValueError:
            print("Usage: --actual \"Movie Name\" 85.3 [--daily-actuals Thursday=10,Friday=22,Saturday=26,Sunday=27]")
            sys.exit(1)

        manual_daily_actuals = None
        if "--daily-actuals" in args:
            daily_idx = args.index("--daily-actuals")
            if daily_idx + 1 >= len(args):
                print("Usage: --daily-actuals Thursday=10,Friday=22,Saturday=26,Sunday=27")
                sys.exit(1)
            try:
                manual_daily_actuals = parse_daily_actuals_arg(args[daily_idx + 1])
            except ValueError as exc:
                print(f"Invalid --daily-actuals: {exc}")
                sys.exit(1)
            manual_total = sum(manual_daily_actuals.values())
            tolerance = max(0.1, actual_val * 0.01)
            if abs(manual_total - actual_val) > tolerance:
                print(
                    f"--daily-actuals sum ${manual_total:.1f}M does not match "
                    f"--actual ${actual_val:.1f}M"
                )
                sys.exit(1)

        actual_source = None
        if "--actual-source" in args:
            source_idx = args.index("--actual-source")
            if source_idx + 1 >= len(args):
                print("Usage: --actual-source \"Source note\"")
                sys.exit(1)
            actual_source = args[source_idx + 1]

        from predict import (regression_prediction_values, load_seat_data,
                             load_polymarket_data, load_theatre_counts,
                             load_pre_reservation_data,
                             load_social_signal_data,
                             load_movie_metadata,
                             load_daily_actual_overrides,
                             daily_actual_override_for,
                             daily_calibration_fields_from_prediction,
                             daily_sellout_fractions_from_prediction,
                             national_theatre_count_for_movie,
                             load_cross_chain_occupancy, load_reviews_data,
                             load_showtime_link_daypart_profiles,
                             movie_mapping_get,
                             predict_movie)
        cal = load_calibration()
        weekend_of = _last_friday()
        seat_data = load_seat_data(weekend_of=weekend_of)
        poly_data = load_polymarket_data(weekend_of=weekend_of)
        snapshot_data = load_pre_reservation_data(weekend_of=weekend_of)
        social_data = load_social_signal_data(weekend_of=weekend_of)
        theatre_counts = load_theatre_counts()
        metadata = load_movie_metadata()

        matched_movie = None
        nat_count = None
        for m in seat_data:
            if movie_name.lower() in m.lower():
                matched_movie = m
                nat_count = national_theatre_count_for_movie(
                    m,
                    theatre_counts,
                    metadata=metadata,
                )
                break

        if not matched_movie:
            print(f"No seat-count prediction found for {movie_name!r}; not recording actual.")
            sys.exit(1)

        freeze_path = save_calibration_freeze(
            DATA_DIR,
            weekend_of,
            cal,
            source="calibrate.py --actual",
            movies=[matched_movie],
        )
        if freeze_path:
            print(f"Pre-actual calibration freeze: {os.path.relpath(freeze_path, os.getcwd())}")
        elif calibration_has_weekend(cal, weekend_of):
            print("Calibration already contains this weekend; not freezing contaminated state.")

        prediction_cal = load_prediction_calibration(
            weekend_of,
            cal,
            require_freeze=True,
        )
        pred = predict_pre_actual_movie(
            predict_movie,
            matched_movie,
            seat_data[matched_movie],
            poly_data.get(matched_movie, []),
            prediction_cal,
            national_theatre_count=nat_count,
            snapshot_data=snapshot_data.get(matched_movie, {}),
            social_data=social_data,
            # side inputs must match the forecast path, else the recorded
            # predicted_mid is a degraded model's number (see auto_calibrate)
            cross_chain_data=load_cross_chain_occupancy(
                weekend_of=weekend_of, through_date=_weekend_through_date(weekend_of)),
            reviews_data=load_reviews_data(
                weekend_of=weekend_of, through_date=_weekend_through_date(weekend_of)),
            showtime_link_profiles=movie_mapping_get(
                load_showtime_link_daypart_profiles(weekend_of=weekend_of),
                matched_movie, {}),
        )
        if not pred:
            print(f"No prediction found for {matched_movie!r}; not recording actual.")
            sys.exit(1)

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

        if manual_daily_actuals:
            daily_actuals = manual_daily_actuals
            if not actual_source:
                actual_source = "manual daily actuals"
            actual_status = "provisional"
        else:
            # Try fetching daily breakdown, fall back to total-only
            daily_actuals = fetch_opening_weekend_daily(matched_movie, _last_friday())
            if not daily_actuals:
                daily_actuals = daily_actuals_from_reported_total(
                    matched_movie,
                    actual_val,
                    load_daily_actual_overrides(weekend_of=_last_friday()),
                    daily_actual_override_for,
                )
                actual_status = "provisional"
            else:
                actual_status = "final"

        predicted_mid, predicted_low, predicted_high = regression_prediction_values(pred)
        reset_calibration_factors_to_prediction_baseline(cal, prediction_cal)
        rebuild_historical_accuracy(cal)

        record_result(
            cal, matched_movie, weekend_of,
            predicted_mid=predicted_mid,
            predicted_low=predicted_low,
            predicted_high=predicted_high,
            daily_actuals=daily_actuals,
            daily_predictions=daily_predictions,
            n_theatres=pred["n_theatres_total"],
            n_days=pred["n_days"],
            daily_theatre_counts=daily_theatre_counts,
            daily_coverage_ratios=daily_coverage_ratios,
            raw_daily_predictions=raw_daily_predictions,
            daily_sellout_fractions=daily_sellout_fractions_from_prediction(pred),
            snapshot_daily_predictions=snapshot_daily_predictions,
            snapshot_daily_coverage_ratios=snapshot_daily_coverage_ratios,
            snapshot_daily_lead_buckets=snapshot_daily_lead_buckets,
            reference_amc_theatres=pred.get("reference_amc_theatres"),
            model_cohort_key=pred.get("model_cohort_key"),
            social_signal=pred.get("social_signal"),
            model_version=pred.get("model_version"),
            actual_source=actual_source,
            actual_status=actual_status,
            replace_existing=True,
            data_outage=bool(pred.get("data_outage")),
            live_headline=_live_headline(matched_movie, weekend_of),
        )
        outage_note = " [DATA OUTAGE - excluded from fits]" if pred.get("data_outage") else ""
        print(f"Recorded: {matched_movie} actual=${actual_val}M{outage_note}")
    elif "--weekend" in args:
        idx = args.index("--weekend")
        try:
            weekend = datetime.strptime(args[idx + 1], "%Y-%m-%d")
        except (IndexError, ValueError):
            print("Usage: --weekend YYYY-MM-DD (the opening Friday)")
            sys.exit(1)
        if weekend.weekday() != 4:
            print(f"--weekend {args[idx + 1]} is not a Friday")
            sys.exit(1)
        auto_calibrate(weekend_of=args[idx + 1])
    else:
        auto_calibrate()
        previous = (datetime.strptime(_last_friday(), "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
        try:
            missed = missed_films(previous)
        except Exception as exc:          # the catch-up must never fail the weekly run
            missed = []
            print(f"  (catch-up check for {previous} failed: {type(exc).__name__}: {exc})")
        if missed:
            print(f"\n  Catch-up: {', '.join(missed)} of {previous} have a live headline and no recorded actual")
            auto_calibrate(weekend_of=previous)
