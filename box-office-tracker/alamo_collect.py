#!/usr/bin/env python3
"""Alamo Drafthouse lane — a full census of every tracked showing.

Alamo's own site API is open JSON (probed 2026-09-27): no bot wall, no browser,
no proxy. Per market, /s/mother/v2/schedule/market/<slug> lists every session;
/s/mother/v1/app/seats/<cinemaId>/<sessionId> returns every seat with its
status (SOLD / EMPTY / BROKEN / NONE = aisle) and price, ~40-60 KB. 22 markets,
39 cinemas; the 2026-09-25 weekend had ~600 tracked showings left on Saturday.

mode 'pre'  : every upcoming tracked session in the opening window.
mode 'post' : sessions that STARTED 0..ALAMO_POST_WINDOW_MIN ago, from session
              ids stored by pre passes (the schedule drops started sessions) —
              the at/after-showtime read that includes walk-ins.

Rows use the Fandango superset schema (chain=ALMO) in
data/alamo-pre-reservation-snapshots.csv, deduped/deltaed by
fandango_collect.append_unique_fandango_rows. Not wired into the model yet.
"""
import csv
import json
import os
import random
import sys
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fandango_collect import (  # noqa: E402
    FANDANGO_PRE_RESERVATION_FIELDS, append_unique_fandango_rows, filter_unchanged,
    resolve_target_title, slugify_title)
import holdover  # noqa: E402
import small_film_gate  # noqa: E402

DATA_DIR = Path(__file__).resolve().parent / "data"
ALAMO_CSV = DATA_DIR / "alamo-pre-reservation-snapshots.csv"
API = "https://drafthouse.com/s/mother"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Accept": "application/json"}
# Alamo's seat endpoint 404s ~30-50 min after showtime (measured 2026-09-27:
# ok at 21 min, 404 from 51 min on), so the walk-in read must land in the
# first half hour: a 30-min window, polled every ALAMO_LOOP_EVERY_MIN by a
# long-running loop job (ALAMO_LOOP_MIN > 0) instead of hourly one-shots.
ALAMO_POST_WINDOW_MIN = int(os.environ.get("ALAMO_POST_WINDOW_MIN", "30"))
BUSINESS_DAY_ROLLOVER_HOUR = 5
ALAMO_LOOP_MIN = int(os.environ.get("ALAMO_LOOP_MIN", "0") or 0)
ALAMO_LOOP_EVERY_MIN = int(os.environ.get("ALAMO_LOOP_EVERY_MIN", "15") or 15)
ALAMO_SLEEP_SEC = float(os.environ.get("ALAMO_SLEEP_SEC", "0.25"))
ALAMO_MAX_SESSIONS = int(os.environ.get("ALAMO_MAX_SESSIONS", "0") or 0)
# Loop jobs commit after every pass (scripts/commit_lane.sh) so a runner
# shutdown mid-loop cannot lose the passes already taken (2026-10-02 02:40Z).
ALAMO_LOOP_COMMIT = (os.environ.get("ALAMO_LOOP_COMMIT") or "0").strip() == "1"
# Commit every Nth pass, not every pass (2026-10-18 capacity audit): the 15-min
# loop committed ~59 times a day, each rewriting the 11 MB Alamo CSV (the
# single largest source of repo churn). Hourly commits still bound a runner
# loss to one hour; the job's final commit step always runs.
ALAMO_LOOP_COMMIT_EVERY = max(1, int(os.environ.get("ALAMO_LOOP_COMMIT_EVERY", "4") or 4))
# Per-pass time budget (2026-10-22 audit): a normal pre pass takes 13-16 min of
# the step's 30, but on 2026-10-21 12:40Z three slow passes hit the step
# timeout and were killed before writing a single row. Past the budget the pass
# stops reading seats and writes what it has.
ALAMO_BUDGET_MIN = float(os.environ.get("ALAMO_BUDGET_MIN", "25") or 25)
# Seat-read timeout (2026-11-28, owner sign-off): a normal read answers in
# ~0.4 s, but a hung one held the default 30 s -- about 50 reads' worth. 24 of
# them ate ~12 of the 25 minutes on the 11-28 12:40Z slot. A read that times
# out is not marked read, so the slot's retry asks for it again.
ALAMO_SEAT_TIMEOUT_SEC = float(os.environ.get("ALAMO_SEAT_TIMEOUT_SEC", "10") or 10)
# Resume (2026-11-28): a pre pass cut at the budget fails so the slot is
# retried, but every retry fetched the schedule again, reshuffled and started
# from zero, and was judged on its own skips. The 11-28 12:40Z slot read 1,260,
# 924 and 1,397 of 1,785 showings in three attempts and failed three times; 8
# of the 13 slots since 11-25 went the same way. By the third attempt 850 of
# 1,373 reads were showings an earlier attempt had already read (unchanged, so
# nothing was written). A cut pass now records the showings it read; a retry
# inside the window reads the others first and the slot is judged on what NO
# attempt has read. The record lives beside the lane CSV and is committed with
# it (commit_lane.sh extra file).
ALAMO_PROGRESS_NAME = "alamo-pre-progress.json"
ALAMO_RESUME_WINDOW_MIN = float(os.environ.get("ALAMO_RESUME_WINDOW_MIN", "120") or 120)


def commit_pass():
    """Push this pass's rows onto main via the shared lane committer."""
    import subprocess
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run(["bash", "box-office-tracker/scripts/commit_lane.sh", "alamo",
                        "box-office-tracker/data/alamo-pre-reservation-snapshots.csv",
                        "data: box office alamo lane"], cwd=root)
    if r.returncode:
        print(f"  ⚠️  per-pass commit failed (exit {r.returncode}); the final commit step retries", flush=True)


def _get(path, timeout=30):
    req = urllib.request.Request(f"{API}{path}", headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def seat_counts(seating):
    """Pure: seatingData -> {'total','sold','available','broken','price_cents'}.
    NONE cells are aisles/gaps, not seats. BROKEN seats exist but cannot be
    sold; they are left out of capacity so occupancy = sold / sellable."""
    c = Counter(); prices = []
    for area in seating.get("areas") or []:
        for row in area.get("rows") or []:
            for s in row.get("seats") or []:
                st = (s.get("seatStatus") or "").upper()
                c[st] += 1
                price = s.get("defaultPriceInCents")
                if st in ("SOLD", "EMPTY") and isinstance(price, (int, float)) and price > 0:
                    prices.append(int(price))
    sold, avail = c.get("SOLD", 0), c.get("EMPTY", 0)
    prices.sort()
    return {"total": sold + avail, "sold": sold, "available": avail, "broken": c.get("BROKEN", 0),
            "price_cents": prices[len(prices) // 2] if prices else None}


def session_key(session):
    return f"{session.get('cinemaId')}:{session.get('sessionId')}"


def progress_path():
    return Path(ALAMO_CSV).with_name(ALAMO_PROGRESS_NAME)


def load_progress(weekend_of, now_utc, path=None):
    """(first attempt's start, showings already read) left by a budget-cut pre
    pass of the same slot; (None, empty) when there is none, it is for another
    weekend, or it is older than the resume window (the next slot is 4 h on)."""
    try:
        with open(path or progress_path()) as f:
            data = json.load(f)
        started = datetime.fromisoformat(data["started"])
        age_min = (now_utc - started).total_seconds() / 60
        read = {str(x) for x in data["read"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None, set()
    if data.get("weekend_of") != weekend_of or not 0 <= age_min <= ALAMO_RESUME_WINDOW_MIN:
        return None, set()
    return data["started"], read


def save_progress(weekend_of, started, read, path=None):
    path = Path(path or progress_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"weekend_of": weekend_of, "started": started, "read": sorted(read)}, f)
        f.write("\n")


def order_for_resume(picks, already_read, rng=random):
    """Shuffled, with the showings no earlier attempt read in front (stable)."""
    rng.shuffle(picks)
    if already_read:
        picks.sort(key=lambda p: session_key(p[0]) in already_read)
    return picks


def window_dates(weekend_of):
    fri = datetime.strptime(weekend_of, "%Y-%m-%d")
    return {(fri + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1, 2)}


def select_sessions(schedule, target_slugs, dates, now_utc, mode="pre"):
    """Pure: market schedule -> [(session, cinema, title)] to read."""
    cinemas = {c["id"]: c for m in (schedule.get("market") or []) for c in (m.get("cinemas") or [])}
    titles = {}
    for p in schedule.get("presentations") or []:
        show = p.get("show") or {}
        canonical = resolve_target_title(show.get("title") or p.get("slug") or "", target_slugs)
        if canonical:
            titles[p["slug"]] = canonical
    out = []
    for s in schedule.get("sessions") or []:
        title = titles.get(s.get("presentationSlug"))
        if not title or s.get("businessDateClt") not in dates or not s.get("reservedSeating", True):
            continue
        start = datetime.fromisoformat(s["showTimeUtc"]).replace(tzinfo=timezone.utc)
        if mode == "pre" and start <= now_utc:
            continue
        out.append((s, cinemas.get(s.get("cinemaId"), {}), title))
    return out


def build_row(session, cinema, title, counts, weekend_of, run_id, now_utc, post=False):
    tz = session.get("cinemaTimeZoneName") or cinema.get("timeZoneName") or "America/Chicago"
    start = datetime.fromisoformat(session["showTimeUtc"]).replace(tzinfo=timezone.utc)
    local = datetime.fromisoformat(session["showTimeClt"])
    minutes_until = max(0, int((start - now_utc).total_seconds() // 60))
    occ = round(counts["sold"] * 100.0 / counts["total"], 1) if counts["total"] else 0.0
    from scraper import snapshot_bucket
    note = (f"alamo-api; {'post-show-census; ' if post else ''}unavailable={counts['broken']}"
            + (f"; price_cents={counts['price_cents']}" if counts["price_cents"] else ""))
    return {
        "weekend_of": weekend_of, "run_id": run_id,
        "snapshot_time": now_utc.isoformat(), "snapshot_bucket": snapshot_bucket(now_utc),
        "show_date": session.get("businessDateClt", ""), "day_of_week": local.strftime("%A"),
        "theatre_name": f"Alamo Drafthouse {cinema.get('name', session.get('cinemaId'))}",
        "theatre_city": cinema.get("city", ""), "timezone": tz, "movie_title": title,
        "showtime": local.strftime("%H:%M"),
        "showtime_id": f"{session.get('cinemaId')}:{session.get('sessionId')}",
        "minutes_until_showtime": minutes_until,
        "auditorium_name": f"Screen {session.get('screenNumber', '')}".strip(),
        "auditorium_type": session.get("formatSlug", ""),
        "total_seats": counts["total"], "reserved_seats": counts["sold"],
        "available_seats": counts["available"], "occupancy_pct": occ,
        "delta_reserved_since_previous": "",
        "amc_seat_map_url": f"{API}/v1/app/seats/{session.get('cinemaId')}/{session.get('sessionId')}",
        "notes": note, "chain": "ALMO", "unavailable_seats": counts["broken"],
        "row_kind": "post-show-census" if post else "alamo-api",
    }


def main_csv_text(path=ALAMO_CSV):
    """origin/main's copy of the lane CSV, or None. A loop job's checkout is
    hours old and it only resets to main when a pass commits: on 2026-10-31
    the 15:10Z loop started 16:25Z, the holdover titles' pre rows landed on
    main at 16:55Z, and the loop found no stored session for 5.5 h."""
    import subprocess
    root = Path(__file__).resolve().parents[1]
    rel = Path(path).resolve().relative_to(root).as_posix() if Path(path).is_absolute() else str(path)
    try:
        subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=root, check=True,
                       timeout=120, capture_output=True)
        r = subprocess.run(["git", "show", f"origin/main:{rel}"], cwd=root, check=True,
                           timeout=120, capture_output=True, text=True)
    except Exception as exc:
        print(f"  ⚠️  origin/main copy of {rel} unavailable ({type(exc).__name__}); "
              f"stored sessions come from this checkout only", flush=True)
        return None
    return r.stdout


def stored_post_sessions(weekend_of, now_utc, path=ALAMO_CSV, extra_text=None):
    """Sessions from stored pre rows that started 0..window minutes ago; the
    local CSV plus `extra_text` (origin/main's copy, loop jobs)."""
    import io
    readers = []
    if Path(path).exists():
        readers.append(open(path, newline=""))
    if extra_text:
        readers.append(io.StringIO(extra_text))
    if not readers:
        return []
    seen, out = set(), []
    for f in readers:
        with f:
            for r in csv.DictReader(f):
                if r.get("weekend_of") != weekend_of or r.get("row_kind") == "post-show-census":
                    continue
                sid = r.get("showtime_id") or ""
                if sid in seen or ":" not in sid:
                    continue
                seen.add(sid)
                tz = ZoneInfo(r.get("timezone") or "America/Chicago")
                local = datetime.strptime(f"{r['show_date']} {r['showtime']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                start = local.astimezone(timezone.utc)
                # show_date is the BUSINESS date: a 00:15 show listed under
                # Saturday starts on Sunday's calendar date. (Until 2026-11-19
                # this instead moved any start more than 12 h ahead back a day,
                # which made tomorrow's show look like it began minutes ago:
                # 39% of all "post-show" rows were read 24 h before the show.)
                if local.hour < BUSINESS_DAY_ROLLOVER_HOUR:
                    start += timedelta(days=1)
                mins = (now_utc - start).total_seconds() / 60
                if 0 <= mins <= ALAMO_POST_WINDOW_MIN:
                    cid, sess = sid.split(":", 1)
                    out.append(({"cinemaId": cid, "sessionId": sess, "businessDateClt": r["show_date"],
                                 "showTimeClt": local.replace(tzinfo=None).isoformat(),
                                 "showTimeUtc": start.replace(tzinfo=None).isoformat(),
                                 "cinemaTimeZoneName": r.get("timezone"), "screenNumber": (r.get("auditorium_name") or "").replace("Screen ", ""),
                                 "formatSlug": r.get("auditorium_type", "")},
                                {"name": r["theatre_name"].replace("Alamo Drafthouse ", ""), "city": r.get("theatre_city", "")},
                                r["movie_title"]))
    return out


def pre_pass_weekend(now_utc):
    """Weekend a PRE pass reads: anchored forward Mon-Wed (upcoming opening),
    EXCEPT the early UTC hours of Monday — Sunday evening in the US — when the
    weekend still playing is the one to read. 2026-09-28 00:40Z: the pass
    anchored to 10-02, found no tracked titles and left Sunday's CT/MT/PT
    shows unread before showtime (same rule as the Webedia lane)."""
    from scraper import opening_weekend_friday, phase1_weekend_anchor
    local = now_utc.replace(tzinfo=None)      # GitHub runners are UTC: same clock as datetime.now()
    if now_utc.weekday() == 0 and now_utc.hour < 12:
        return opening_weekend_friday(local)
    return phase1_weekend_anchor(local, full_weekend=True)


def collect(weekend_of=None, titles=None, mode="pre", now_utc=None):
    from scraper import (opening_weekend_friday, phase1_weekend_anchor,
                         tracked_movie_titles_from_state)
    now_utc = now_utc or datetime.now(timezone.utc)
    if not weekend_of:
        from scraper import collect_weekend_override
        weekend_of = (opening_weekend_friday(datetime.now()) if mode == "post"
                      else collect_weekend_override() or pre_pass_weekend(now_utc))
    if not titles:
        from scraper import tracked_or_live_titles
        titles = (tracked_movie_titles_from_state(weekend_of) if mode == "post"
                  else tracked_or_live_titles(weekend_of, "Alamo title fallback"))
    totals = Counter()
    deadline = time.monotonic() + ALAMO_BUDGET_MIN * 60
    if not titles:
        print(f"⚠️  No tracked titles for weekend_of={weekend_of}; nothing to collect.")
        return totals
    from scraper import title_match_targets
    target = title_match_targets(titles, slugify_title, weekend_of)   # + recorded aliases
    dates = window_dates(weekend_of)
    run_id = f"alamo-{now_utc.strftime('%Y-%m-%dT%H:%MZ')}"
    print(f"Alamo collect [{mode}] • weekend_of={weekend_of} • titles={titles}", flush=True)
    if mode == "post":
        # Stored sessions predate any small-film drop; honour it here too.
        gated = small_film_gate.dropped_titles(weekend_of)
        extra = main_csv_text() if ALAMO_LOOP_MIN > 0 else None
        picks = [p for p in stored_post_sessions(weekend_of, now_utc, extra_text=extra)
                 if small_film_gate.title_key(p[2]) not in gated]
    else:
        picks = []
        markets = _get("/v1/page/cclamp?useUnifiedSchedule=true")["data"]["marketSummaries"]
        for m in markets:
            if time.monotonic() > deadline:
                totals["budget_skipped_markets"] += 1
                continue
            try:
                sched = _get(f"/v2/schedule/market/{m['slug']}")["data"]
                totals["markets"] += 1
            except Exception as e:
                totals["market_errors"] += 1
                print(f"  {m['slug']}: schedule ERROR {type(e).__name__}", flush=True)
                continue
            picks += select_sessions(sched, target, dates, now_utc, mode)
            time.sleep(ALAMO_SLEEP_SEC)
        done = holdover.read_once_done(weekend_of, ALAMO_CSV)
        kept = [p for p in picks if session_key(p[0]) not in done]
        totals["read_once_skipped"] = len(picks) - len(kept)
        picks = kept
    if ALAMO_MAX_SESSIONS:
        picks = picks[:ALAMO_MAX_SESSIONS]
    totals["matched"] = len(picks)
    started, already_read, read_now, error_kinds = None, set(), set(), Counter()
    if mode == "pre":
        # A pass that runs out of budget should not always lose the same tail
        # (11-18 20:40Z read the first 736 of 2,027), and a retry reads what the
        # earlier attempt of the slot did not reach before anything else.
        started, already_read = load_progress(weekend_of, now_utc)
        order_for_resume(picks, already_read)
        if already_read:
            todo = sum(1 for p in picks if session_key(p[0]) not in already_read)
            totals["resume_unread"] = todo
            print(f"Resuming the pass cut at {started}: {todo} of {len(picks)} showings "
                  f"not read by the earlier attempt(s) go first", flush=True)
    rows = []
    for i, (session, cinema, title) in enumerate(picks):
        if time.monotonic() > deadline:
            totals["budget_skipped"] = len(picks) - i
            # Unread by ANY attempt of the slot: what the retry rule judges.
            totals["budget_unread"] = sum(1 for p in picks[i:] if session_key(p[0]) not in already_read)
            print(f"::warning::Alamo pass hit its {ALAMO_BUDGET_MIN:g}-min budget; "
                  f"skipped {len(picks) - i} of {len(picks)} seat reads, writing the rest", flush=True)
            break
        try:
            seating = _get(f"/v1/app/seats/{session['cinemaId']}/{session['sessionId']}",
                           timeout=ALAMO_SEAT_TIMEOUT_SEC)["data"]["seatingData"]
            counts = seat_counts(seating)
        except Exception as e:
            totals["errors"] += 1
            error_kinds[type(e).__name__] += 1
            continue
        read_now.add(session_key(session))
        if not counts["total"]:
            totals["empty"] += 1
            continue
        rows.append(build_row(session, cinema, title, counts, weekend_of, run_id, now_utc, post=(mode == "post")))
        totals["captured"] += 1
        time.sleep(ALAMO_SLEEP_SEC)
    before = len(rows)
    rows = filter_unchanged(rows, ALAMO_CSV)          # changed readings only (2026-10-02)
    totals["unchanged"] = before - len(rows)
    written, deduped = append_unique_fandango_rows(rows, csv_path=ALAMO_CSV)
    totals["written"], totals["deduped"] = written, deduped
    if mode == "pre" and totals["budget_skipped"]:
        save_progress(weekend_of, started or now_utc.isoformat(), already_read | read_now)
    elif mode == "pre" and already_read:
        save_progress(weekend_of, started, set())             # slot complete: nothing left to resume
    if error_kinds:
        # Failed reads were counted but never named; each timeout costs ALAMO_SEAT_TIMEOUT_SEC.
        print("  seat read errors: " + ", ".join(f"{k}×{v}" for k, v in error_kinds.most_common()), flush=True)
    print(f"=== Alamo collect summary [{mode}] === " + " ".join(f"{k}={v}" for k, v in sorted(totals.items())), flush=True)
    return totals


LOUD_FAIL_MIN_MATCHED = int(os.environ.get("LANE_LOUD_FAIL_MIN_MATCHED", "5") or 5)
MAX_UNREAD_SHARE = float(os.environ.get("LANE_MAX_UNREAD_SHARE", "0.2") or 0.2)


def main():
    mode = "post" if os.environ.get("ALAMO_MODE") == "post" else "pre"
    if mode == "post" and ALAMO_LOOP_MIN > 0:
        end = time.monotonic() + ALAMO_LOOP_MIN * 60
        total = Counter()
        passes = 0
        pending_written = 0
        while True:
            t = collect(mode=mode)
            total.update(t)
            passes += 1
            pending_written += t.get("written", 0)
            if ALAMO_LOOP_COMMIT and pending_written and passes % ALAMO_LOOP_COMMIT_EVERY == 0:
                commit_pass()
                pending_written = 0
            if time.monotonic() + ALAMO_LOOP_EVERY_MIN * 60 > end:
                break
            time.sleep(ALAMO_LOOP_EVERY_MIN * 60)
        print("=== Alamo post loop total === " + " ".join(f"{k}={v}" for k, v in sorted(total.items())), flush=True)
        return 0
    t = collect(mode=mode)
    if mode == "pre" and t.get("markets", 0) >= 5 and t.get("matched", 0) == 0 and t.get("market_errors", 0) == 0 \
            and not t.get("read_once_skipped", 0):
        print("::warning::Alamo pre pass matched no tracked showings (titles not playing, or a slug mismatch)")
    # Loud-fail only when a real batch failed: a single stored session whose
    # seat plan has gone (Harkins post 06:55Z 2026-09-28: matched=1, errors=1)
    # is not a lane outage, and the failure only made the watchdog re-run it.
    if t.get("matched", 0) >= LOUD_FAIL_MIN_MATCHED and not t.get("captured", 0):
        print("❌ Alamo: every seat read failed — failing loudly.")
        return 1
    # Judged on the showings no attempt of the slot has read: a retry that
    # finishes what the cut pass left turns the slot green (2026-11-28).
    skipped = t.get("budget_skipped", 0)
    unread = t.get("budget_unread", skipped)
    if (mode == "pre" and t.get("matched", 0) >= LOUD_FAIL_MIN_MATCHED
            and unread > MAX_UNREAD_SHARE * t["matched"]):
        earlier = f" ({skipped - unread} more were read by the earlier attempt)" if skipped > unread else ""
        print(f"❌ Alamo: {unread} of {t['matched']} seat reads skipped at the budget{earlier} — "
              "failing so the slot is retried (rows read are kept).")
        return 1
    if skipped > unread:
        print(f"Alamo: {skipped} seat reads skipped at the budget, {skipped - unread} of them read by the "
              f"earlier attempt of this slot; {unread} of {t['matched']} unread.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
