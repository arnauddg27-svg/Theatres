#!/usr/bin/env python3
"""Append a timestamped snapshot of every live opening-weekend (and 2nd/3rd-
weekend holdover) Polymarket bracket to data/polymarket-odds-log.csv.

2026-10-24: polymarket-markets.csv keeps one row per bracket per DAY (the first
observation), so intraday moves were lost — Wildwood's $12-14M favourite at
Friday 15Z had flipped to $10-12M by Saturday and only one of the two prices
was on disk. This runs in finalize right after predict.py, so every logged
forecast has the market odds of the same moment next to it.

Standalone (stdlib only): finalize does not install playwright, which
scraper.py imports. Advisory: any error prints a ::warning:: and exits 0.

It then fills the poly_* columns of the prediction-log rows written within
ODDS_MATCH_MINUTES of a logged snapshot: which bracket our headline lands in
and the market's probability for it, the market favourite, and the market's
implied median (2026-10-24: "predictions should also have equivalent poly odds
recorded"). Films without a market keep the columns blank.

    python3 scripts/log_polymarket_odds.py               # snapshot + annotate
    python3 scripts/log_polymarket_odds.py --annotate-only
"""
import csv
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
ODDS_LOG = os.path.join(DATA_DIR, "polymarket-odds-log.csv")
PREDICTION_LOG = os.path.join(DATA_DIR, "prediction-log.csv")
HOLDOVER_PREDICTION_LOG = os.path.join(DATA_DIR, "holdover-prediction-log.csv")
ODDS_MATCH_MINUTES = 90
POLY_FIELDS = ["poly_logged_at", "poly_event", "poly_bracket", "poly_bracket_prob",
               "poly_favorite", "poly_favorite_prob", "poly_implied_mid_m"]
SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
FIELDS = ["logged_at", "weekend_of", "movie", "event_slug", "bracket", "yes_price",
          "best_bid", "best_ask", "last_trade", "volume", "market_id"]


def opening_weekend_friday(now):
    """Fri-Sun -> that Friday; Mon-Thu -> the coming Friday."""
    if now.weekday() >= 4:
        return (now - timedelta(days=now.weekday() - 4)).strftime("%Y-%m-%d")
    return (now + timedelta(days=4 - now.weekday())).strftime("%Y-%m-%d")


def event_weekend(ev, now):
    """The Friday on or before the market's end date (markets end Sun/Mon of
    the opening weekend); falls back to the calendar weekend of `now`."""
    try:
        end = datetime.fromisoformat(str(ev.get("endDate")).replace("Z", "+00:00"))
        return (end - timedelta(days=(end.weekday() - 4) % 7)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return opening_weekend_friday(now)


def _get(url, params):
    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def fetch_events():
    # limit_per_type, not limit: the plain `limit` param returns 5 events, which
    # missed Ali G and Klara and the Sun on 2026-10-24. The second query adds
    # the 2nd/3rd-weekend (holdover) markets, 2026-10-31.
    events, seen = [], set()
    for q in ("opening weekend box office", "weekend box office"):
        data = _get(SEARCH_URL, {"q": q, "limit_per_type": 50, "events_status": "active"})
        for ev in (data.get("events", []) if isinstance(data, dict) else (data or [])):
            key = ev.get("slug") or ev.get("id")
            if key not in seen:
                seen.add(key)
                events.append(ev)
    return events


def holdover_week(title):
    """2 for '"X" 2nd Weekend Box Office', None for anything else."""
    m = re.match(r'^\s*"[^"]+"\s+(\d+)(?:st|nd|rd|th)\s+weekend\s+box\s+office\s*\??\s*$',
                 (title or "").replace("\u201c", '"').replace("\u201d", '"'), re.I)
    return int(m.group(1)) if m and int(m.group(1)) >= 2 else None


def movie_name(title):
    title = (title or "").replace("“", '"').replace("”", '"')
    m = re.search(r'"([^"]+)"', title)
    return m.group(1).strip() if m else None


def _f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return ""


def canonical_movie(movie, weekend):
    """The tracked (release-calendar) title for a Polymarket film name:
    'Ramayana' -> 'Ramayana: Rise of A Legend' (scraper title aliases,
    2026-11-05), so the odds log, prediction log and paper trades share one
    key. Falls back to the market's own name."""
    try:
        root = os.path.dirname(DATA_DIR)
        if root not in sys.path:
            sys.path.insert(0, root)
        import scraper
        known = scraper.calendar_titles_for_weekend(weekend) + list(scraper.load_title_aliases(weekend))
        return scraper.canonical_title_map([movie] + known, weekend).get(movie, movie)
    except Exception:
        return movie


def odds_rows(events, now):
    logged_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for ev in events:
        title = str(ev.get("title") or "")
        tl = title.lower()
        if ev.get("closed") or "box office" not in tl:
            continue
        if "opening weekend" not in tl and not holdover_week(title):
            continue
        movie = movie_name(title)
        if not movie:
            continue
        weekend = event_weekend(ev, now)
        movie = canonical_movie(movie, weekend)
        for m in ev.get("markets") or []:
            if m.get("closed"):
                continue
            try:
                prices = json.loads(m.get("outcomePrices") or "[]")
            except ValueError:
                prices = []
            rows.append({
                "logged_at": logged_at, "weekend_of": weekend, "movie": movie,
                "event_slug": ev.get("slug", ""),
                "bracket": m.get("groupItemTitle") or m.get("question", ""),
                "yes_price": _f(prices[0]) if prices else "",
                "best_bid": _f(m.get("bestBid")), "best_ask": _f(m.get("bestAsk")),
                "last_trade": _f(m.get("lastTradePrice")), "volume": _f(m.get("volume")),
                "market_id": str(m.get("id", "")),
            })
    return rows


def append(rows, path=ODDS_LOG):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def title_key(title):
    text = re.sub(r"[^a-z0-9 ]", " ", (title or "").lower())
    text = re.sub(r"^(the|a|an)\s+", "", text.strip())
    return re.sub(r"\s+", " ", text).strip()


def bracket_range(label):
    """'<22m' -> (None, 22), '22m-25m' / '2-3M' -> (22, 25), '37m+' -> (37, None)."""
    text = (label or "").lower().replace("$", "").replace(" ", "")
    num = r"(\d+(?:\.\d+)?)m?"
    m = re.fullmatch(r"<" + num, text)
    if m:
        return None, float(m.group(1))
    m = re.fullmatch(num + r"-" + num, text)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.fullmatch(num + r"\+", text)
    if m:
        return float(m.group(1)), None
    return None


# The YES prices of a live bracket market sum to about 1. On a market nobody
# is quoting they are placeholders: 267 of 1,493 logged snapshots summed over
# 1.25 (up to 2.1), and the "implied median" of those was used as the market's
# number (How to Rob a Bank, 2026-11-11: 9.93 against a $5.19M opening; I Play
# Rocky 11-17: 14 against 9.35). Outside this band there is no market number.
PRICE_SUM_RANGE = (0.75, 1.25)
# ... unless the book itself is quoted. A young market's mid prices can sum to
# 1.3 while half its brackets trade inside ten cents (Hershey, 2026-11-28
# 07:06Z: sum 1.31, $4.5k traded, implied 7.75 between accepted neighbours 7.54
# and 7.73); cutting those made the market figure flicker between rows.
QUOTED_MAX_SPREAD = 0.10
QUOTED_MIN_SHARE = 0.5
QUOTED_MAX_SUM = 1.6


def quoted_book(quotes):
    """True when at least QUOTED_MIN_SHARE of the brackets have a bid and an
    ask within QUOTED_MAX_SPREAD. quotes: [(best_bid, best_ask)]."""
    usable = 0
    for bid, ask in quotes or []:
        try:
            if bid not in ("", None) and ask not in ("", None) and 0 <= float(ask) - float(bid) <= QUOTED_MAX_SPREAD:
                usable += 1
        except (TypeError, ValueError):
            continue
    return bool(quotes) and usable >= QUOTED_MIN_SHARE * len(quotes)


def disjoint_brackets(parsed):
    """A ladder of "$40M+", "$45M+", "$50M+" questions (first seen on the
    2026-12-25 second weekends) as the ranges it implies: <40, 40-45, 45-50,
    50+. Each rung contains the ones above it, so read as ranges its lowest
    rung was always the favourite and the prices summed to well over 1.
    Anything but a pure ladder comes back unchanged. `parsed` is sorted
    [(low key, (low, high), label, price)]."""
    if len(parsed) < 2 or any(hi is not None or lo is None for _, (lo, hi), _, _ in parsed):
        return parsed
    out, above = [], 1.0
    first = parsed[0][1][0]
    chance = [min(1.0, p) for *_, p in parsed]
    for i in range(1, len(chance)):
        chance[i] = min(chance[i], chance[i - 1])       # a higher rung cannot be likelier
    out.append((float("-inf"), (None, first), f"<{first:g}m", above - chance[0]))
    for i, (key, (lo, _), _, _) in enumerate(parsed):
        hi = parsed[i + 1][1][0] if i + 1 < len(parsed) else None
        label = f"{lo:g}m-{hi:g}m" if hi is not None else f"{lo:g}m+"
        out.append((key, (lo, hi), label, chance[i] - (chance[i + 1] if hi is not None else 0.0)))
    return out


def market_summary(brackets, mid_m, quotes=None):
    """brackets: [(label, yes_price)] for one event at one moment; quotes:
    [(best_bid, best_ask)] of the same brackets, when logged."""
    parsed = []
    for label, price in brackets:
        rng = bracket_range(label)
        if rng is None or price in ("", None):
            continue
        parsed.append((rng[0] if rng[0] is not None else float("-inf"), rng, label, float(price)))
    if not parsed:
        return {}
    parsed.sort()
    parsed = disjoint_brackets(parsed)
    total = sum(p for *_, p in parsed) or 1.0
    fav = max(parsed, key=lambda b: b[3])
    out = {"poly_favorite": fav[2], "poly_favorite_prob": round(fav[3], 4)}
    for _, (lo, hi), label, price in parsed:
        if (lo is None or mid_m >= lo) and (hi is None or mid_m < hi):
            out.update(poly_bracket=label, poly_bracket_prob=round(price, 4))
    in_band = PRICE_SUM_RANGE[0] <= total <= PRICE_SUM_RANGE[1]
    if not in_band and not (total <= QUOTED_MAX_SUM and quoted_book(quotes)):
        return out                      # no quoted market: favourite and bracket only, no implied figure
    # Implied median: walk the normalised CDF, interpolate inside the bracket;
    # open-ended ends borrow the width of their neighbour.
    widths = [hi - lo for _, (lo, hi), _, _ in parsed if lo is not None and hi is not None]
    width = widths[0] if widths else 1.0
    cum = 0.0
    for _, (lo, hi), _, price in parsed:
        share = price / total
        lo = max(0.0, hi - width) if lo is None else lo
        hi = lo + width if hi is None else hi
        if cum + share >= 0.5 and share > 0:
            out["poly_implied_mid_m"] = round(lo + (0.5 - cum) / share * (hi - lo), 2)
            break
        cum += share
    return out


def _ts(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def annotate_prediction_log(pred_path=PREDICTION_LOG, odds_path=ODDS_LOG):
    """Fill blank poly_* columns from the nearest odds snapshot (same film and
    weekend, within ODDS_MATCH_MINUTES). Returns the number of rows filled."""
    if not (os.path.exists(pred_path) and os.path.exists(odds_path)):
        return 0
    snaps = {}  # (weekend, film key) -> {logged_at: {slug: [(bracket, price, volume)]}}
    with open(odds_path, newline="") as f:
        for r in csv.DictReader(f):
            snaps.setdefault((r["weekend_of"], title_key(r["movie"])), {}) \
                 .setdefault(r["logged_at"], {}).setdefault(r["event_slug"], []) \
                 .append((r["bracket"], r["yes_price"], r.get("volume") or "",
                          r.get("best_bid"), r.get("best_ask")))
    with open(pred_path, newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    fields += [c for c in POLY_FIELDS if c not in fields]
    filled = 0
    for row in rows:
        if row.get("poly_logged_at"):
            continue
        by_time = snaps.get((row.get("weekend_of", ""), title_key(row.get("movie"))))
        when = _ts(row.get("logged_at"))
        try:
            mid = float(row.get("headline_mid_m") or 0)
        except ValueError:
            mid = 0
        if not by_time or when is None or mid <= 0:
            continue
        near = [(abs((_ts(t) - when).total_seconds()), t) for t in by_time if _ts(t)]
        near = [x for x in near if x[0] <= ODDS_MATCH_MINUTES * 60]
        if not near:
            continue
        at = min(near)[1]
        events = by_time[at]

        def weight(item):
            slug, brackets = item
            vol = sum(float(v) for _, _, v, *_q in brackets if v not in ("", None))
            return (vol, -len(slug))  # main event: most volume, else shortest slug
        slug, brackets = max(events.items(), key=weight)
        summary = market_summary([(b, p) for b, p, *_rest in brackets], mid,
                                 quotes=[(bid, ask) for _b, _p, _v, bid, ask in brackets])
        if not summary:
            continue
        row.update({k: "" for k in POLY_FIELDS})
        row.update(summary, poly_logged_at=at, poly_event=slug)
        filled += 1
    if filled:
        tmp = pred_path + ".tmp"
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, pred_path)
    return filled


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    now = datetime.now(timezone.utc)
    if "--annotate-only" not in argv:
        try:
            rows = odds_rows(fetch_events(), now)
        except Exception as exc:  # advisory
            print(f"::warning::Polymarket odds snapshot failed: {type(exc).__name__}: {exc}")
            rows = []
        if rows:
            append(rows)
            films = sorted({r["movie"] for r in rows})
            print(f"Polymarket odds: logged {len(rows)} brackets for {len(films)} film(s): {', '.join(films)}")
        else:
            print("Polymarket odds: no live opening-weekend brackets")
    for path in (PREDICTION_LOG, HOLDOVER_PREDICTION_LOG):
        name = os.path.basename(path)
        try:
            n = annotate_prediction_log(pred_path=path)
            print(f"Polymarket odds: filled poly_* on {n} {name} row(s)")
        except Exception as exc:  # advisory
            print(f"::warning::{name} poly annotation failed: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
