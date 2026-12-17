"""Pre-release opening estimate from the other chains' pre-sales (no AMC).

Why (2026-11-28): with AMC unreadable the pre-release headline rests on a few
bridge reads, while Regal (through Fandango), Cinemark, Harkins and Alamo keep
selling and their lanes keep reading. This turns those pre-sales into a
number of their own, logged by scripts/ensemble_forecast.py beside the market
and the published trade forecast.

Method. At a fixed point of opening week (16:00 ET on Monday..Thursday) take,
per chain, the reserved seats per theatre read across the Thursday-Sunday
showings. For each chain fit, on earlier openings at the same cutoff,

    log(opening) = a + b * log(reserved per theatre) + c * log(national theatres)

and combine the chains' predictions weighted by 1 / residual variance, so a
noisy chain (Cinemark's sampled reads) counts for little without being
hand-picked out.

Result (2026-11-28): logged, not mixed. Leave-one-weekend-out on 2026 openings
(scripts/chain_presales_backtest.py) it misses by 34% on Thursday (n=31; the
AMC-era pre-sales headline: 34%) and nudges the trade forecast from 21.4% to
19.9%. Graded as it would have run -- trained on earlier weekends only, 22
openings since 2026-09-25 -- it adds nothing: with a market 9.4% -> 10.4%,
without one trade + model 20.0% against trade + seats 25.4%. So
ensemble_forecast.py records the estimate beside each pre-release forecast
(seats_mid_m) with a weight of 0, and the test is re-run as the table grows.

The features table (data/chain-presale-features.csv) is appended by
update_table() on every finalize run; nothing is entered by hand.

Theatre count not published yet (2026-12-02). The fit needs the film's
national theatre count, and for a new opening that is on file from Wednesday
evening at the earliest (the trade's weekend post; Box Office Mojo on
Thursday). Until then no estimate came out, so on 2026-12-01..02 every new
opener of the 12-04 weekend had no forecast row at all. Now the count comes
from the trade post as soon as it is out, a row built without one is filled
when it arrives (national_known_at says when), and before that the count is
imputed from the film's footprint at the chains: the typical count of a wide
opening x its widest share of a chain's theatres. Leave-one-weekend-out
(scripts/chain_presales_backtest.py --no-count) that misses by more than the
real count does (Tuesday 57% against 36%, n=21; 26% on openings of $10M+;
Forgotten Island's Monday call was $1.8M against $13.0M), so such a row is
marked "chain-presales-est", still carries no weight in the combined forecast,
and is not read by the small-film gate.

A better stand-in for the count (2026-12-02, same day). Cinemark's showtime
listing (data/cinemark-showtime-links.csv, every showing of every tracked
film at every Cinemark, stamped when first seen) says how wide a film is
before anyone publishes a number: at each cutoff, the share of Cinemark's
theatres that list it and its Friday-Sunday showings per theatre. Fitted on
earlier openings,

    log(national theatres) = a + b * log(share) + c * log(showings per theatre)

misses the published count by 11% on average, 3% at the median (Tuesday, 16
openings, leave one weekend out). Used in place of the missing count, the
pre-sales estimate misses by 45% on Monday and Tuesday (72% and 67% with the
footprint rule above; 47% and 36% with the real count), 33% on Wednesday
(45%; 32%) and 31% on Thursday (50%; 30%); trained on earlier weekends only,
Tuesday 46% (footprint 59%, real count 40%; 8 films). The footprint rule stays as the
fallback for a film Cinemark does not list or before 8 earlier openings are on
file. The listing features are kept per cutoff in
data/chain-listing-features.csv (update_table writes them, once each).
"""
import csv
import gzip
import glob
import json
import math
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
FEATURES_CSV = os.path.join(DATA_DIR, "chain-presale-features.csv")
FIELDS = ["weekend_of", "movie", "chain", "cutoff", "theatres", "showings", "reserved",
          "capacity", "scaled_reserved", "res_per_theatre", "national_theatres", "built_at",
          "national_known_at"]        # set when the count arrived after the row was built
TRADE_CSV_NAME = "trade-forecasts.csv"
LISTING_CSV = os.path.join(DATA_DIR, "chain-listing-features.csv")
LISTING_FIELDS = ["weekend_of", "movie", "cutoff", "theatres", "showings", "max_theatres", "built_at"]
LISTING_LINKS = ("cinemark-showtime-links", "cinemark-links-archive")      # live file stem, archive directory
MIN_COUNT_TRAIN = 8
CHAINS = ("REGL", "CNMK", "HARK", "ALMO")
LANES = {  # chain -> (live file stem, archive directory)
    "REGL": ("fandango-pre-reservation-snapshots", "fandango-archive"),
    "CNMK": ("cinemark-pre-reservation-snapshots", "cinemark-archive"),
    "HARK": ("harkins-pre-reservation-snapshots", "harkins-archive"),
    "ALMO": ("alamo-pre-reservation-snapshots", "alamo-archive"),
}
# These lanes read every showing but store a row only when its count changed
# (fandango_collect.filter_unchanged, since 2026-10-02), so one run's rows are
# the showings that moved, not the theatre. Each showing's last row counts.
CHANGE_ONLY_CHAINS = ("HARK", "ALMO")
CUTOFFS = {"mon": -4, "tue": -3, "wed": -2, "thu": -1}     # days from the opening Friday
CUTOFF_UTC = time(21, 0)                                    # 16:00 ET
MIN_THEATRES = 5
MIN_TRAIN = 10
# No theatre count on file yet: a film read in this share of a chain's theatres
# is taken as a full wide release, and "wide" earlier openings are those above
# WIDE_TRAIN_SHARE.
WIDE_SHARE = 0.9
WIDE_TRAIN_SHARE = 0.8
# A cutoff's row is written once. The pre lanes that read just before the
# cutoff (Alamo 20:40Z, Harkins 20:50Z, 27-32 min a pass, retried when cut)
# commit after it, so the row is built only once they have had time to land.
SETTLE_MINUTES = 90
csv.field_size_limit(10 ** 9)


def movie_key(title):
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())


def _f(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _stamp(when):
    if isinstance(when, datetime):
        return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") if when.tzinfo else when.strftime("%Y-%m-%dT%H:%M:%S")
    return str(when or "")[:19]


def cutoff_time(weekend_of, name):
    friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    return datetime.combine(friday + timedelta(days=CUTOFFS[name]), CUTOFF_UTC, tzinfo=timezone.utc)


def cutoff_at(weekend_of, when):
    """Name of the latest cutoff at or before `when` (aware datetime or ISO
    text), or None before Monday 16:00 ET of opening week."""
    if isinstance(when, str):
        try:
            when = datetime.strptime(when[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    passed = [n for n in CUTOFFS if cutoff_time(weekend_of, n) <= when]
    return max(passed, key=lambda n: CUTOFFS[n]) if passed else None


# ─── Features ───────────────────────────────────────────────────────────────
def _lane_files(chain, data_dir, archives):
    stem, archive = LANES[chain]
    files = [os.path.join(data_dir, stem + ".csv")]
    if archives:
        files += sorted(glob.glob(os.path.join(data_dir, archive, stem + "-*.csv.gz")))
    return [p for p in files if os.path.exists(p)]


def lane_features(weekend_of, cutoff_names=None, data_dir=None, archives=False, aliases=None):
    """{(movie_key, chain, cutoff): {movie, theatres, showings, reserved,
    capacity, scaled_reserved, res_per_theatre}} for one weekend.
    aliases: {lane spelling key: tracked title} (load_aliases).

    Per (film, chain, theatre) the latest run read at or before the cutoff;
    reserved and capacity summed over its Thursday-Sunday showings; a sampled
    run is scaled to the showings the theatre listed (discovered_showtimes).
    CHANGE_ONLY_CHAINS: each showing's latest row at or before the cutoff
    instead. Until 2026-12-17 they were read by run too, which counted only
    the showings that had just sold a seat (Avengers at Alamo on Wednesday:
    28,909 of 157,367 reserved seats)."""
    data_dir = data_dir or DATA_DIR
    aliases = aliases or {}
    friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    wanted_dates = {(friday + timedelta(days=d)).isoformat() for d in (-1, 0, 1, 2)}
    cutoffs = {n: cutoff_time(weekend_of, n).strftime("%Y-%m-%dT%H:%M:%S")
               for n in (cutoff_names or CUTOFFS)}
    runs = {}          # (mk, chain, theatre, run_id) -> [latest_time, reserved, capacity, n, {date: discovered}]
    last = {}          # CHANGE_ONLY_CHAINS: (mk, chain, cutoff, theatre, showing, date) -> (time, reserved, capacity)
    titles, seen = {}, set()
    for chain in CHAINS:
        for path in _lane_files(chain, data_dir, archives):
            opener = gzip.open(path, "rt", newline="") if path.endswith(".gz") else open(path, newline="")
            with opener as fh:
                for r in csv.DictReader(fh):
                    if r.get("weekend_of") != weekend_of or r.get("show_date") not in wanted_dates:
                        continue
                    if (r.get("chain") or "") != chain:
                        continue                      # the Fandango file also carries AMC bridge rows
                    mk = movie_key(r.get("movie_title"))
                    canonical = aliases.get(mk)
                    if canonical:                     # a lane spelling of a tracked title
                        mk = movie_key(canonical)
                    # The film is part of the key: Cinemark and Fandango showtime ids
                    # are "date time", so two films starting together at one theatre
                    # shared an id and the second was dropped (2,204 of 59,926
                    # Cinemark rows on 2026-11-27).
                    key = (chain, r.get("run_id"), r.get("theatre_name"), r.get("showtime_id"), r.get("show_date"), mk)
                    if key in seen:
                        continue
                    seen.add(key)
                    total, reserved = _f(r.get("total_seats")) or 0.0, _f(r.get("reserved_seats")) or 0.0
                    if total <= 0:
                        continue
                    titles.setdefault(mk, canonical or r.get("movie_title"))
                    if chain in CHANGE_ONLY_CHAINS:
                        stamp = (r.get("snapshot_time") or "")[:19]
                        for name, cut in cutoffs.items():
                            if stamp and stamp <= cut:
                                k = (mk, chain, name, r.get("theatre_name"), r.get("showtime_id"), r.get("show_date"))
                                if k not in last or last[k][0] <= stamp:
                                    last[k] = (stamp, reserved, total)
                        continue
                    g = runs.setdefault((mk, chain, r.get("theatre_name"), r.get("run_id")), ["", 0.0, 0.0, 0, {}])
                    g[0] = max(g[0], (r.get("snapshot_time") or "")[:19])
                    g[1] += reserved
                    g[2] += total
                    g[3] += 1
                    try:
                        g[4][r["show_date"]] = max(g[4].get(r["show_date"], 0), int(r.get("discovered_showtimes") or 0))
                    except ValueError:
                        pass
    by_theatre = defaultdict(list)
    for (mk, chain, theatre, _run), g in runs.items():
        by_theatre[(mk, chain, theatre)].append(g)
    agg = defaultdict(lambda: [0.0, 0.0, 0, 0, 0.0])
    for (mk, chain, _theatre), items in by_theatre.items():
        for name, cut in cutoffs.items():
            ok = [g for g in items if g[0] and g[0] <= cut]
            if not ok:
                continue
            g = max(ok, key=lambda x: x[0])
            discovered = sum(g[4].values())
            scale = discovered / g[3] if discovered and discovered > g[3] else 1.0
            a = agg[(mk, chain, name)]
            a[0] += g[1]; a[1] += g[2]; a[2] += 1; a[3] += g[3]; a[4] += g[1] * scale
    read = defaultdict(set)
    for (mk, chain, name, theatre, _sid, _date), (_stamp_, reserved, total) in last.items():
        a = agg[(mk, chain, name)]
        a[0] += reserved; a[1] += total; a[3] += 1; a[4] += reserved
        read[(mk, chain, name)].add(theatre)
    for key, theatres in read.items():
        agg[key][2] = len(theatres)
    out = {}
    for (mk, chain, name), a in agg.items():
        out[(mk, chain, name)] = {
            "movie": titles.get(mk, mk), "theatres": a[2], "showings": a[3], "reserved": round(a[0]),
            "capacity": round(a[1]), "scaled_reserved": round(a[4]),
            "res_per_theatre": round(a[4] / a[2], 2) if a[2] else 0.0}
    return out


def load_aliases(weekend_of, path=None):
    """{alias key: tracked title} for one weekend (data/title-aliases.json), so
    a film is stored once, under the title the forecast looks it up by."""
    try:
        with open(path or os.path.join(DATA_DIR, "title-aliases.json")) as fh:
            films = (json.load(fh) or {}).get(weekend_of) or {}
    except (OSError, ValueError):
        return {}
    return {movie_key(name): movie for movie, names in films.items() if isinstance(names, list)
            for name in names if movie_key(name) != movie_key(movie)}


def load_table(path=None):
    path = path or FEATURES_CSV
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def listing_features(weekend_of, cutoff_names=None, data_dir=None, archives=False, aliases=None):
    """{(movie_key, cutoff): {movie, theatres, showings, max_theatres}} from
    Cinemark's showtime listing: the theatres that listed the film for Friday-
    Sunday, and those showings, as first seen at or before each cutoff.
    max_theatres is the widest tracked film of the weekend at that cutoff."""
    data_dir = data_dir or DATA_DIR
    aliases = aliases or {}
    stem, archive = LISTING_LINKS
    files = [os.path.join(data_dir, stem + ".csv")]
    if archives:
        files += sorted(glob.glob(os.path.join(data_dir, archive, stem + "-*.csv.gz")))
    friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    wanted_dates = {(friday + timedelta(days=d)).isoformat() for d in (0, 1, 2)}
    cutoffs = {n: cutoff_time(weekend_of, n).strftime("%Y-%m-%dT%H:%M:%S") for n in (cutoff_names or CUTOFFS)}
    seen, titles = {}, {}                      # (mk, theatre, show_date, start) -> first seen
    for path in files:
        if not os.path.exists(path):
            continue
        opener = gzip.open(path, "rt", newline="") if path.endswith(".gz") else open(path, newline="")
        with opener as fh:
            for r in csv.DictReader(fh):
                if r.get("weekend_of") != weekend_of or r.get("show_date") not in wanted_dates:
                    continue
                mk = movie_key(r.get("movie_title"))
                canonical = aliases.get(mk)
                if canonical:
                    mk = movie_key(canonical)
                stamp = (r.get("seen_at") or "")[:19]
                if not mk or not stamp:
                    continue
                titles.setdefault(mk, canonical or r.get("movie_title"))
                key = (mk, r.get("theatre_name"), r.get("show_date"), r.get("sdate"))
                if key not in seen or stamp < seen[key]:
                    seen[key] = stamp
    out = {}
    for name, cut in cutoffs.items():
        theatres, showings = defaultdict(set), Counter()
        for (mk, theatre, _date, _start), stamp in seen.items():
            if stamp <= cut:
                theatres[mk].add(theatre)
                showings[mk] += 1
        widest = max((len(t) for t in theatres.values()), default=0)
        for mk, names in theatres.items():
            out[(mk, name)] = {"movie": titles.get(mk, mk), "theatres": len(names), "showings": showings[mk],
                               "max_theatres": widest}
    return out


def load_listing(path=None):
    path = path or LISTING_CSV
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def update_listing(weekend_of, now=None, path=None, data_dir=None, aliases=None, archives=False):
    """Append the listing features of every settled cutoff of `weekend_of`
    not on file yet. Returns the number of rows added."""
    path = path or LISTING_CSV
    now = now or datetime.now(timezone.utc)
    due = [n for n in CUTOFFS if cutoff_time(weekend_of, n) + timedelta(minutes=SETTLE_MINUTES) <= now]
    have = {(r["weekend_of"], r["cutoff"]) for r in load_listing(path)}
    due = [n for n in due if (weekend_of, n) not in have]
    if not due:
        return 0
    aliases = load_aliases(weekend_of) if aliases is None else aliases
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [dict(feat, weekend_of=weekend_of, cutoff=name, built_at=stamp)
            for (_mk, name), feat in lane_sorted(listing_features(weekend_of, due, data_dir, archives, aliases))]
    if not rows:
        return 0
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=LISTING_FIELDS, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def lane_sorted(features):
    order = list(CUTOFFS)
    return sorted(features.items(), key=lambda item: (order.index(item[0][1]), item[1]["movie"]))


def listing_count(movie, weekend_of, cutoff, listing, table, actuals, exclude_weekends=None):
    """{count, sigma, n_train} -- the national theatre count read off
    Cinemark's listing at this cutoff -- or None. Trained on earlier graded
    openings whose count is on file in `table`."""
    mk = movie_key(movie)
    counts = {}
    for r in table:
        national = _count(r)
        if national:
            counts[(r.get("weekend_of"), movie_key(r.get("movie")))] = national

    def x(row):
        theatres, showings, widest = (_f(row.get(k)) for k in ("theatres", "showings", "max_theatres"))
        if not theatres or theatres < MIN_THEATRES or not showings or not widest:
            return None
        return [1.0, math.log(theatres / widest), math.log(showings / theatres)]

    target, train = None, []
    for r in listing:
        if r.get("cutoff") != cutoff:
            continue
        w, key = r.get("weekend_of") or "", movie_key(r.get("movie"))
        if w == weekend_of and key == mk:
            target = x(r)
            continue
        if (w in exclude_weekends) if exclude_weekends is not None else not (w < weekend_of):
            continue
        xr, national = x(r), counts.get((w, key))
        if xr and national and actuals.get((w, key)):
            train.append((xr, math.log(national)))
    if not target or len(train) < MIN_COUNT_TRAIN:
        return None
    coef = _ols([xr for xr, _y in train], [y for _xr, y in train])
    resid = [y - sum(c * v for c, v in zip(coef, xr)) for xr, y in train]
    return {"count": math.exp(sum(c * v for c, v in zip(coef, target))),
            "sigma": math.sqrt(sum(e * e for e in resid) / max(1, len(train) - 3)), "n_train": len(train)}


def trade_locations(weekend_of, path=None, aliases=None):
    """{movie_key: theatre count} from the trade's weekend forecast post of
    opening week (scripts/fetch_trade_forecasts.py, "Locations" column,
    published on Wednesday): the first public count for a new opening."""
    try:
        friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
        with open(path or os.path.join(DATA_DIR, TRADE_CSV_NAME), newline="") as fh:
            rows = list(csv.DictReader(fh))
    except (OSError, ValueError):
        return {}
    lo, hi = (friday - timedelta(days=6)).isoformat(), (friday + timedelta(days=3)).isoformat()
    aliases = aliases or {}
    found = {}
    for r in rows:
        published = r.get("published_gmt") or ""
        count = _f(r.get("locations"))
        if r.get("kind") != "weekend" or not (lo <= published[:10] < hi) or not count or count < 1:
            continue
        mk = movie_key(r.get("film"))
        mk = movie_key(aliases[mk]) if mk in aliases else mk
        if mk and (mk not in found or published > found[mk][0]):
            found[mk] = (published, int(count))
    return {mk: count for mk, (_published, count) in found.items()}


def update_table(weekend_of, now=None, national=None, path=None, data_dir=None, aliases=None):
    """Append the features of every cutoff of `weekend_of` that has passed and
    is not on file yet, and fill the theatre count of this weekend's rows that
    were built before it was published. `national`: {movie_key: national
    theatre count}; the trade post's count stands in where it has none.
    Returns the number of rows added."""
    default_paths = path is None and data_dir is None
    path = path or FEATURES_CSV
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = load_table(path)
    aliases = load_aliases(weekend_of) if aliases is None else aliases
    if default_paths:
        try:
            added = update_listing(weekend_of, now=now, aliases=aliases)
            if added:
                print(f"  chain pre-sales: {added} Cinemark listing row(s) recorded for {weekend_of}")
        except Exception as exc:          # the stand-in falls back to the footprint rule
            print(f"  (Cinemark listing features not recorded: {type(exc).__name__}: {exc})")
    counts = trade_locations(weekend_of, os.path.join(data_dir, TRADE_CSV_NAME) if data_dir else None, aliases)
    counts.update({mk: count for mk, count in (national or {}).items() if count})
    filled = 0
    for r in existing:
        if r.get("weekend_of") == weekend_of and not (r.get("national_theatres") or "").strip():
            count = counts.get(movie_key(r.get("movie")))
            if count:
                r["national_theatres"], r["national_known_at"] = count, stamp
                filled += 1
    have = {(r["weekend_of"], movie_key(r["movie"]), r["chain"], r["cutoff"]) for r in existing}
    due = [n for n in CUTOFFS if cutoff_time(weekend_of, n) + timedelta(minutes=SETTLE_MINUTES) <= now]
    rows = []
    if due:
        for (mk, chain, name), feat in lane_features(weekend_of, due, data_dir=data_dir, aliases=aliases).items():
            if (weekend_of, mk, chain, name) in have or feat["theatres"] < 1:
                continue
            rows.append(dict(feat, weekend_of=weekend_of, chain=chain, cutoff=name,
                             national_theatres=counts.get(mk) or "", built_at=stamp))
    if not rows and not filled:
        return 0
    if filled:
        print(f"  chain pre-sales: theatre count filled on {filled} row(s) of {weekend_of}")
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(existing + sorted(rows, key=lambda r: (r["movie"], r["chain"], r["cutoff"])))
    os.replace(tmp, path)
    return len(rows)


def rebuild_change_only(weekends=None, path=None, data_dir=None):
    """Recompute the CHANGE_ONLY_CHAINS rows already on file from the lane
    files and archives (each at its own cutoff); other rows and the theatre
    counts are kept. Returns the number of rows changed."""
    path = path or FEATURES_CSV
    rows, changed = load_table(path), 0
    for weekend in sorted({r["weekend_of"] for r in rows if not weekends or r["weekend_of"] in weekends}):
        feats = lane_features(weekend, data_dir=data_dir, archives=True, aliases=load_aliases(weekend))
        for r in rows:
            if r["weekend_of"] != weekend or r["chain"] not in CHANGE_ONLY_CHAINS:
                continue
            new = feats.get((movie_key(r["movie"]), r["chain"], r["cutoff"]))
            fields = ("theatres", "showings", "reserved", "capacity", "scaled_reserved", "res_per_theatre")
            if new and any(_f(r.get(f)) != _f(new[f]) for f in fields):
                r.update({f: new[f] for f in fields})
                changed += 1
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)
    return changed


# ─── Model ──────────────────────────────────────────────────────────────────
def _ols(X, y):
    k = len(X[0])
    A = [[sum(row[i] * row[j] for row in X) + (1e-9 if i == j else 0.0) for j in range(k)] for i in range(k)]
    b = [sum(row[i] * yy for row, yy in zip(X, y)) for i in range(k)]
    for i in range(k):
        pivot = A[i][i]
        A[i] = [v / pivot for v in A[i]]
        b[i] /= pivot
        for r in range(k):
            if r != i and A[r][i]:
                factor = A[r][i]
                A[r] = [v - factor * w for v, w in zip(A[r], A[i])]
                b[r] -= factor * b[i]
    return b


def load_actuals(path=None):
    """{(weekend_of, movie_key): 3-day opening $M} from calibration.json."""
    try:
        with open(path or os.path.join(DATA_DIR, "calibration.json")) as fh:
            history = json.load(fh).get("history") or []
    except (OSError, ValueError):
        return {}
    # A film that opened before Friday sold its Thursday as a full day: its
    # pre-sales do not map to a 3-day opening the way the others' do.
    return {(e.get("weekend_of"), movie_key(e.get("movie"))): _f(e.get("actual_total"))
            for e in history if _f(e.get("actual_total")) and not e.get("non_preview_thursday")}


def _rpt(row):
    rpt, theatres = _f(row.get("res_per_theatre")), _f(row.get("theatres"))
    if not rpt or rpt <= 0 or not theatres or theatres < MIN_THEATRES:
        return None
    return math.log(rpt)


def _count(row, when=None):
    """The row's national theatre count; None when there is none, or when it
    was only filled in after `when`."""
    national = _f(row.get("national_theatres"))
    if not national or national <= 0:
        return None
    known_at = (row.get("national_known_at") or "")[:19]
    if when and known_at and known_at > _stamp(when):
        return None
    return national


def _usable(row):
    rpt, national = _rpt(row), _count(row)
    if rpt is None or not national:
        return None
    return rpt, math.log(national)


def footprint_shares(table, cutoff):
    """{(weekend_of, movie_key): share}: the film's widest footprint among the
    chains at this cutoff -- theatres read with it over the most theatres read
    with any film that weekend at the same chain."""
    most, out = {}, {}
    for r in table:
        if r.get("cutoff") == cutoff:
            key = (r.get("weekend_of"), r.get("chain"))
            most[key] = max(most.get(key, 0.0), _f(r.get("theatres")) or 0.0)
    for r in table:
        theatres = _f(r.get("theatres")) or 0.0
        if r.get("cutoff") != cutoff or theatres < MIN_THEATRES:
            continue
        key = (r.get("weekend_of"), movie_key(r.get("movie")))
        out[key] = max(out.get(key, 0.0), theatres / most[(r.get("weekend_of"), r.get("chain"))])
    return out


def latest_estimate(movie, weekend_of, when, table, actuals, listing=None):
    """estimate() at the newest cutoff at or before `when` that has features
    on file for this film (the newest cutoff's row is not built until it has
    settled), or None."""
    newest = cutoff_at(weekend_of, when)
    if not newest:
        return None
    names = [n for n in CUTOFFS if CUTOFFS[n] <= CUTOFFS[newest]]
    for name in sorted(names, key=lambda n: CUTOFFS[n], reverse=True):
        found = estimate(movie, weekend_of, name, table, actuals, when=when, listing=listing)
        if found:
            return found
    return None


def estimate(movie, weekend_of, cutoff, table, actuals, exclude_weekends=None, when=None, assume_no_count=False,
             listing=None):
    """{mid_m, sigma, chains, n_train, cutoff, theatre_count} or None. Trains
    on openings strictly before `weekend_of` (or, for a backtest, on every
    weekend not in `exclude_weekends`).

    theatre_count is "known"; or, when the film's national count was not on
    file at `when` (or `assume_no_count`), "listing" -- read off Cinemark's
    showtime listing (listing_count; `listing` rows, the file on main when
    None, [] to switch it off), its error carried into the band -- or
    "imputed": the typical count of earlier wide openings x the film's
    footprint share, the band measured with the same imputation."""
    mk = movie_key(movie)
    target = {r["chain"]: r for r in table
              if r.get("weekend_of") == weekend_of and movie_key(r.get("movie")) == mk and r.get("cutoff") == cutoff}
    known = None if assume_no_count else next(
        (n for n in (_count(target[c], when) for c in CHAINS if c in target) if n), None)
    listed = None
    if not known and target:
        listed = listing_count(movie, weekend_of, cutoff, load_listing() if listing is None else listing,
                               table, actuals, exclude_weekends)
        known = listed["count"] if listed else None
    shares = {} if known else footprint_shares(table, cutoff)
    if not known and not shares.get((weekend_of, mk)):
        return None
    parts = []
    for chain in CHAINS:
        rpt = _rpt(target.get(chain) or {})
        if rpt is None:
            continue
        train = []
        for r in table:
            if r.get("chain") != chain or r.get("cutoff") != cutoff:
                continue
            w = r.get("weekend_of") or ""
            if (w in exclude_weekends) if exclude_weekends is not None else not (w < weekend_of):
                continue
            xr, actual = _usable(r), actuals.get((w, movie_key(r.get("movie"))))
            if xr and actual and actual > 0:
                train.append((xr, math.log(actual), shares.get((w, movie_key(r.get("movie"))))))
        if len(train) < MIN_TRAIN:
            continue
        coef = _ols([[1.0, xr[0], xr[1]] for xr, _y, _s in train], [y for _xr, y, _s in train])
        if known:
            national = math.log(known)
            fitted = [xr[1] for xr, _y, _s in train]
        else:
            wide = [math.exp(xr[1]) for xr, _y, s in train if s and s >= WIDE_TRAIN_SHARE]
            typical = _median(wide or [math.exp(xr[1]) for xr, _y, _s in train])

            def imputed(share):
                return math.log(typical * min(1.0, (share or 1.0) / WIDE_SHARE))
            national = imputed(shares[(weekend_of, mk)])
            fitted = [imputed(s) for _xr, _y, s in train]
        resid = [y - (coef[0] + coef[1] * xr[0] + coef[2] * n) for (xr, y, _s), n in zip(train, fitted)]
        var = sum(e * e for e in resid) / max(1, len(train) - 3)
        if listed:
            var += (coef[2] * listed["sigma"]) ** 2        # the count itself is an estimate
        if var <= 0:
            continue
        parts.append((coef[0] + coef[1] * rpt + coef[2] * national, var, chain, len(train)))
    if not parts:
        return None
    weight = sum(1.0 / v for _p, v, _c, _n in parts)
    return {"mid_m": math.exp(sum(p / v for p, v, _c, _n in parts) / weight),
            "sigma": math.sqrt(max(v for _p, v, _c, _n in parts)) if len(parts) == 1 else math.sqrt(
                sum(v for _p, v, _c, _n in parts) / len(parts)),
            "chains": "+".join(c for _p, _v, c, _n in parts), "n_train": min(n for *_x, n in parts),
            "cutoff": cutoff, "theatre_count": "listing" if listed else "known" if known else "imputed",
            "national_theatres": round(known) if known else None}


def _median(values):
    values = sorted(values)
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0
