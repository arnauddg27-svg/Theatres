"""Opening Friday from each film's own pre-sales pace at the other chains.

Why (2026-11-28): once Thursday previews are reported, Friday was previews x
the median Friday/previews multiple of earlier openings. That multiple is the
most film-dependent number of the weekend (a fan-driven opening is 1.7, a
family one 4+), and the previews-reported forecast missed by 21%.

The lanes already hold a film-specific read of it. On Friday morning, per
chain:

    pace = seats reserved for Friday's showings / seats counted on Thursday

and over earlier openings the reported Friday / previews runs at a stable
multiple k of that pace, so

    Friday = reported previews x pace x k(chain)        (chains geo-averaged)

Alone it is no better than the median multiple (Friday miss 23% against 24%),
but its errors are different ones: averaged with it, the weekend miss at the
previews-reported stage falls from 21.0% to 17.3% leaving one weekend out
(17 openings 2026-10-02..11-20, better on 12), and from 28.3% to 20.5% when k
comes from earlier weekends only (the 10 later films, better on 7).
chain_forecast.py does that averaging.

The table (data/chain-pace.csv) gets one row per film and chain, appended by
the first forecast run after Friday 10:00 UTC; nothing is entered by hand.
"""
import csv
import math
import os
import re
import statistics
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
TABLE_CSV = os.path.join(DATA_DIR, "chain-pace.csv")
FIELDS = ["weekend_of", "movie", "chain", "fri_pre", "fri_pre_n", "thu_final", "thu_n", "built_at",
          "thu_post", "thu_post_n", "thu_listed"]
# Thursday's side of the pace is a count, and Cinemark's census read 77-94%
# of the listed showings depending on the month (about 97% from 2026-12-06).
# Where the listing is on file, Thursday is the post-show count scaled to the
# listed showings (thu_post x thu_listed / thu_post_n), the same rule as
# chain_census.scale_to_listed, so the pace means the same thing whatever the
# census managed to read. Other chains, and rows without those columns, keep
# thu_final.
MIN_LISTED_COVERAGE = 0.5
USE_LISTED = (os.environ.get("CHAIN_PACE_USE_LISTED") or "1") != "0"
CHAINS = ("CNMK", "ALMO", "HARK")
CUTOFF_UTC = time(10, 0)             # Friday 05:00 ET: Thursday's shows are over everywhere
MIN_FRI_PRE, MIN_FRI_SHOWINGS = 200, 10
MIN_THU_FINAL, MIN_THU_SHOWINGS = 100, 5
MIN_TRAIN = 5
# The table row is written once; Cinemark's 09:20Z pre shards finish and
# commit after the cutoff (10:08Z on 2026-11-28), so wait for them.
SETTLE_MINUTES = 90


def movie_key(title):
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())


def _f(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def cutoff_time(weekend_of):
    friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    return datetime.combine(friday, CUTOFF_UTC, tzinfo=timezone.utc)


def build(weekend_of, lane_rows=None):
    """{(movie_title, chain): {fri_pre, fri_pre_n, thu_final, thu_n}}.

    Friday: each showing's last pre-sale read at or before the cutoff.
    Thursday: each showing's last read at or before the cutoff, the post-show
    count when there is one. `lane_rows(chain, weekend_of)` yields lane rows
    (default: chain_census's reader, live file plus archives)."""
    friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    thu, fri = (friday - timedelta(days=1)).isoformat(), friday.isoformat()
    listed = None
    if lane_rows is None:
        import chain_census
        lane_rows = chain_census._lane_rows
        try:
            listed = chain_census.listed_showings(weekend_of, {thu})
        except Exception:
            listed = None
    cut = cutoff_time(weekend_of).strftime("%Y-%m-%dT%H:%M:%S")
    out, titles = {}, {}
    for chain in CHAINS:
        fri_pre, thu_last = {}, {}
        for r in lane_rows(chain, weekend_of):
            show_date = r.get("show_date")
            if show_date not in (thu, fri):
                continue
            stamp = (r.get("snapshot_time") or "")[:19]
            if not stamp or stamp > cut:
                continue
            post = (r.get("row_kind") or "") == "post-show-census"
            # One film under two spellings is one film, and a showing read
            # under both counts once ("Focker In-Law" / "Focker-In-Law",
            # 2026-11-27: two Cinemark rows, the forecast read the smaller).
            mk = movie_key(r.get("movie_title"))
            titles.setdefault(mk, r.get("movie_title"))
            key = (mk, r.get("theatre_name"), r.get("showtime_id"))
            if show_date == fri:
                if not post and (key not in fri_pre or stamp > fri_pre[key][0]):
                    fri_pre[key] = (stamp, r)
            else:
                held = thu_last.get(key)
                held_post = bool(held) and (held[1].get("row_kind") or "") == "post-show-census"
                if not held or (post and not held_post) or (post == held_post and stamp > held[0]):
                    thu_last[key] = (stamp, r)
        for store, field, count in ((fri_pre, "fri_pre", "fri_pre_n"), (thu_last, "thu_final", "thu_n")):
            for (mk, _theatre, _sid), (_stamp, r) in store.items():
                seats = _f(r.get("reserved_seats"))
                if seats is None or seats < 0 or not mk:
                    continue
                cell = out.setdefault((titles[mk], chain), defaultdict(float))
                cell[field] += seats
                cell[count] += 1
                if field == "thu_final" and (r.get("row_kind") or "") == "post-show-census":
                    cell["thu_post"] += seats
                    cell["thu_post_n"] += 1
        if chain == "CNMK" and listed is not None:
            for (title, c), cell in out.items():
                if c == chain and listed.get((movie_key(title), thu)):
                    cell["thu_listed"] = listed[(movie_key(title), thu)]
    return {k: dict(v) for k, v in out.items()}


def load_table(path=None):
    path = path or TABLE_CSV
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def update_table(weekend_of, now=None, path=None, lane_rows=None):
    """Append this weekend's rows once the cutoff has passed and none are on
    file. Returns the number of rows added."""
    path = path or TABLE_CSV
    now = now or datetime.now(timezone.utc)
    if not weekend_of or now < cutoff_time(weekend_of) + timedelta(minutes=SETTLE_MINUTES):
        return 0
    if any(r.get("weekend_of") == weekend_of for r in load_table(path)):
        return 0
    rows = _rows(weekend_of, now.strftime("%Y-%m-%dT%H:%M:%SZ"), lane_rows)
    if not rows:
        return 0
    _write(load_table(path) + rows, path)          # whole file: older rows gain the newer columns
    return len(rows)


def _rows(weekend_of, stamp, lane_rows=None):
    return [dict(weekend_of=weekend_of, movie=movie, chain=chain, built_at=stamp,
                 fri_pre=round(cell.get("fri_pre", 0)), fri_pre_n=int(cell.get("fri_pre_n", 0)),
                 thu_final=round(cell.get("thu_final", 0)), thu_n=int(cell.get("thu_n", 0)),
                 thu_post=round(cell.get("thu_post", 0)), thu_post_n=int(cell.get("thu_post_n", 0)),
                 thu_listed=int(cell.get("thu_listed", 0)) or "")
            for (movie, chain), cell in sorted(build(weekend_of, lane_rows).items())]


def _write(rows, path):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in FIELDS})
    os.replace(tmp, path)


def rebuild(weekends, path=None, lane_rows=None):
    """Recompute the rows of `weekends` at their own cutoffs (new columns, a
    changed definition); other weekends' rows are kept. Returns rows written."""
    path = path or TABLE_CSV
    keep = [r for r in load_table(path) if r.get("weekend_of") not in set(weekends)]
    fresh = []
    for w in sorted(weekends):
        fresh += _rows(w, "rebuilt " + cutoff_time(w).strftime("%Y-%m-%dT%H:%M:%SZ"), lane_rows)
    _write(sorted(keep + fresh, key=lambda r: (r["weekend_of"], r["movie"], r["chain"])), path)
    return len(fresh)


def thursday_count(row):
    """Thursday's seats for the pace: the post-show count scaled to the listed
    showings where the listing is on file, else thu_final."""
    thu = _f(row.get("thu_final"))
    listed, post, post_n = _f(row.get("thu_listed")), _f(row.get("thu_post")), _f(row.get("thu_post_n"))
    if USE_LISTED and listed and post and post_n and MIN_LISTED_COVERAGE * listed <= post_n <= listed:
        return post * listed / post_n
    return thu


def pace(row):
    """Friday reserved / Thursday counted for one table row, or None when
    either side is too thin to mean anything."""
    fri, thu = _f(row.get("fri_pre")), thursday_count(row)
    if (not fri or not thu or fri < MIN_FRI_PRE or thu < MIN_THU_FINAL
            or (_f(row.get("fri_pre_n")) or 0) < MIN_FRI_SHOWINGS
            or (_f(row.get("thu_n")) or 0) < MIN_THU_SHOWINGS):
        return None
    return fri / thu


def friday_estimate(movie, weekend_of, previews_m, table, reported, openers, exclude_weekends=None):
    """{friday_m, chains, n_train} or None.

    reported: {(weekend_of, movie_key): {day: $M}} (chain_census.reported_daily).
    openers: keys of graded standard openings, so holdovers and films that
    opened before Friday never train the multiple. Trains on weekends strictly
    before `weekend_of` (a backtest passes `exclude_weekends` instead)."""
    if not previews_m or previews_m <= 0:
        return None
    mk = movie_key(movie)
    mine = {}
    for r in table:
        if r.get("weekend_of") == weekend_of and movie_key(r.get("movie")) == mk:
            # Rows written before spellings were merged: the fuller read stands.
            held = mine.get(r["chain"])
            if not held or (_f(r.get("thu_n")) or 0) > held[0]:
                mine[r["chain"]] = ((_f(r.get("thu_n")) or 0), pace(r))
    mine = {chain: value for chain, (_n, value) in mine.items()}
    estimates, used, n_train = [], [], []
    for chain in CHAINS:
        if not mine.get(chain):
            continue
        logs = []
        for r in table:
            w = r.get("weekend_of") or ""
            if r.get("chain") != chain:
                continue
            if (w in exclude_weekends) if exclude_weekends is not None else not (w < weekend_of):
                continue
            key = (w, movie_key(r.get("movie")))
            days = reported.get(key) or {}
            p = pace(r)
            if key in openers and p and _f(days.get("Thursday")) and _f(days.get("Friday")):
                logs.append(math.log(days["Friday"] / days["Thursday"] / p))
        if len(logs) < MIN_TRAIN:
            continue
        estimates.append(previews_m * mine[chain] * math.exp(statistics.median(logs)))
        used.append(chain)
        n_train.append(len(logs))
    if not estimates:
        return None
    return {"friday_m": math.exp(sum(math.log(e) for e in estimates) / len(estimates)),
            "chains": "+".join(used), "n_train": min(n_train)}


# ---------------------------------------------------------------------------
# Sunday from the film's own pre-sales pace (2026-12-04)
#
# Until Sunday's seats are counted (Monday morning), Sunday was Saturday x the
# median Sunday/Saturday ratio of earlier openings. On Sunday morning the
# lanes hold a film-specific read of that ratio, per chain:
#
#     pace = (seats reserved per Sunday showing) / (seats counted per Saturday showing)
#
# and Sunday / Saturday runs at a multiple k of it over earlier openings. Per
# showing, not totals: the pre lanes read a sample of the showings, the post
# census reads all of them. Alone it is a poor read of Sunday (27% day miss
# against 9% for the day ratio), so it only gets SUNDAY_PACE_WEIGHT in
# chain_forecast.py; there, with Saturday reported, the weekend miss falls
# from 3.2% to 2.9% leaving one weekend out (27 openings 09-25..11-20, 22
# with the read) and to 2.6% with k from earlier weekends only, flat over
# weights 0.15-0.35. The same read of SATURDAY from Friday was tested the
# same day and refuted (weekend miss 5.5% -> 6.4% at 0.25, far worse above).
# ---------------------------------------------------------------------------
SUNDAY_TABLE_CSV = os.path.join(DATA_DIR, "chain-pace-sunday.csv")
SUNDAY_FIELDS = ["weekend_of", "movie", "chain", "sun_pre", "sun_pre_n", "sat_final", "sat_n", "sat_post_n",
                 "built_at"]
MIN_SUN_PRE, MIN_SUN_SHOWINGS = 200, 10
MIN_SAT_FINAL, MIN_SAT_SHOWINGS = 100, 5
MIN_SAT_POST_SHARE = 0.5             # Saturday must be a post-show count, not pre-sale reads


def sunday_cutoff_time(weekend_of):
    """Sunday 10:00 UTC: Saturday's shows are over everywhere."""
    return cutoff_time(weekend_of) + timedelta(days=2)


def build_sunday(weekend_of, lane_rows=None):
    """{(movie_title, chain): {sun_pre, sun_pre_n, sat_final, sat_n, sat_post_n}} at Sunday 10:00 UTC.

    Sunday: each showing's last pre-sale read at or before the cutoff.
    Saturday: each showing's last read at or before it, the post-show count
    when there is one (sat_post_n counts those)."""
    if lane_rows is None:
        import chain_census
        lane_rows = chain_census._lane_rows
    friday = datetime.strptime(str(weekend_of), "%Y-%m-%d").date()
    sat, sun = (friday + timedelta(days=1)).isoformat(), (friday + timedelta(days=2)).isoformat()
    cut = sunday_cutoff_time(weekend_of).strftime("%Y-%m-%dT%H:%M:%S")
    out, titles = {}, {}
    for chain in CHAINS:
        sun_pre, sat_last = {}, {}
        for r in lane_rows(chain, weekend_of):
            show_date = r.get("show_date")
            if show_date not in (sat, sun):
                continue
            stamp = (r.get("snapshot_time") or "")[:19]
            if not stamp or stamp > cut:
                continue
            post = (r.get("row_kind") or "") == "post-show-census"
            mk = movie_key(r.get("movie_title"))
            titles.setdefault(mk, r.get("movie_title"))
            key = (mk, r.get("theatre_name"), r.get("showtime_id"))
            if show_date == sun:
                if not post and (key not in sun_pre or stamp > sun_pre[key][0]):
                    sun_pre[key] = (stamp, r)
            else:
                held = sat_last.get(key)
                held_post = bool(held) and (held[1].get("row_kind") or "") == "post-show-census"
                if not held or (post and not held_post) or (post == held_post and stamp > held[0]):
                    sat_last[key] = (stamp, r)
        for store, field, count in ((sun_pre, "sun_pre", "sun_pre_n"), (sat_last, "sat_final", "sat_n")):
            for (mk, _theatre, _sid), (_stamp, r) in store.items():
                seats = _f(r.get("reserved_seats"))
                if seats is None or seats < 0 or not mk:
                    continue
                cell = out.setdefault((titles[mk], chain), defaultdict(float))
                cell[field] += seats
                cell[count] += 1
                if field == "sat_final" and (r.get("row_kind") or "") == "post-show-census":
                    cell["sat_post_n"] += 1
    return {k: dict(v) for k, v in out.items()}


def _sunday_rows(weekend_of, stamp, lane_rows=None):
    return [dict(weekend_of=weekend_of, movie=movie, chain=chain, built_at=stamp,
                 sun_pre=round(cell.get("sun_pre", 0)), sun_pre_n=int(cell.get("sun_pre_n", 0)),
                 sat_final=round(cell.get("sat_final", 0)), sat_n=int(cell.get("sat_n", 0)),
                 sat_post_n=int(cell.get("sat_post_n", 0)))
            for (movie, chain), cell in sorted(build_sunday(weekend_of, lane_rows).items())]


def _append_sunday(rows, path):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SUNDAY_FIELDS)
        if new:
            writer.writeheader()
        writer.writerows(rows)


def update_sunday_table(weekend_of, now=None, path=None, lane_rows=None):
    """Append this weekend's Sunday rows once Sunday 10:00 UTC (plus the
    settle time) has passed and none are on file. Returns the rows added."""
    path = path or SUNDAY_TABLE_CSV
    now = now or datetime.now(timezone.utc)
    if not weekend_of or now < sunday_cutoff_time(weekend_of) + timedelta(minutes=SETTLE_MINUTES):
        return 0
    if any(r.get("weekend_of") == weekend_of for r in load_table(path)):
        return 0
    rows = _sunday_rows(weekend_of, now.strftime("%Y-%m-%dT%H:%M:%SZ"), lane_rows)
    if rows:
        _append_sunday(rows, path)
    return len(rows)


def sunday_pace(row):
    """Sunday reserved per showing / Saturday counted per showing for one
    table row, or None when either side is too thin or Saturday is not a
    post-show count."""
    pre, pre_n = _f(row.get("sun_pre")) or 0, _f(row.get("sun_pre_n")) or 0
    final, final_n = _f(row.get("sat_final")) or 0, _f(row.get("sat_n")) or 0
    if (pre < MIN_SUN_PRE or pre_n < MIN_SUN_SHOWINGS or final < MIN_SAT_FINAL or final_n < MIN_SAT_SHOWINGS
            or (_f(row.get("sat_post_n")) or 0) < MIN_SAT_POST_SHARE * final_n):
        return None
    return (pre / pre_n) / (final / final_n)


def sunday_multiple(movie, weekend_of, table, reported, openers, exclude_weekends=None):
    """{multiple, chains, n_train} or None: the film's Sunday / Saturday read
    off its pre-sales pace (chains geo-averaged). Trains on the reported
    Sunday / Saturday of openings strictly before `weekend_of` (a backtest
    passes `exclude_weekends` instead); holdovers never train it."""
    mk = movie_key(movie)
    mine = {}
    for r in table:
        if r.get("weekend_of") == weekend_of and movie_key(r.get("movie")) == mk:
            held = mine.get(r["chain"])
            if not held or (_f(r.get("sat_n")) or 0) > held[0]:
                mine[r["chain"]] = ((_f(r.get("sat_n")) or 0), sunday_pace(r))
    mine = {chain: value for chain, (_n, value) in mine.items()}
    estimates, used, n_train = [], [], []
    for chain in CHAINS:
        if not mine.get(chain):
            continue
        logs = {}
        for r in table:
            w = r.get("weekend_of") or ""
            if r.get("chain") != chain:
                continue
            if (w in exclude_weekends) if exclude_weekends is not None else not (w < weekend_of):
                continue
            key = (w, movie_key(r.get("movie")))
            days = reported.get(key) or {}
            p = sunday_pace(r)
            if key in openers and p and _f(days.get("Saturday")) and _f(days.get("Sunday")):
                held = logs.get(key)
                if not held or (_f(r.get("sat_n")) or 0) > held[0]:      # one film, two spellings: fuller read
                    logs[key] = ((_f(r.get("sat_n")) or 0), math.log(days["Sunday"] / days["Saturday"] / p))
        if len(logs) < MIN_TRAIN:
            continue
        estimates.append(mine[chain] * math.exp(statistics.median(v for _n, v in logs.values())))
        used.append(chain)
        n_train.append(len(logs))
    if not estimates:
        return None
    return {"multiple": math.exp(sum(math.log(e) for e in estimates) / len(estimates)),
            "chains": "+".join(used), "n_train": min(n_train)}


def backfill_sunday(weekends, path=None, lane_rows=None):
    """Rows for past weekends missing from the Sunday table (the table started
    2026-12-04; the multiple needs earlier openings). Returns the rows added."""
    path = path or SUNDAY_TABLE_CSV
    have = {r.get("weekend_of") for r in load_table(path)}
    added = 0
    for weekend_of in sorted(set(weekends) - have):
        cut = sunday_cutoff_time(weekend_of)
        if datetime.now(timezone.utc) < cut + timedelta(minutes=SETTLE_MINUTES):
            continue
        rows = _sunday_rows(weekend_of, "backfill " + cut.strftime("%Y-%m-%dT%H:%M:%SZ"), lane_rows)
        if rows:
            _append_sunday(rows, path)
            added += len(rows)
    return added


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] == ["--backfill-sunday"] and len(sys.argv) > 2:
        print(f"chain pace (Sunday): {backfill_sunday(sys.argv[2:])} row(s) added")
    elif sys.argv[1:2] == ["--rebuild"] and len(sys.argv) > 2:
        print(f"chain pace: {rebuild(sys.argv[2:])} row(s) rebuilt")
    else:
        print("usage: python3 chain_pace.py --backfill-sunday WEEKEND [WEEKEND ...]\n"
              "       python3 chain_pace.py --rebuild WEEKEND [WEEKEND ...]")
