#!/usr/bin/env python3
"""Harkins Theatres lane — a full census of every tracked showing (2026-09-27).

Harkins' own services answer plain HTTPS (no bot wall, no browser, no proxy):
  webservice.harkins.com/v2/theatres                               32 theatres
  webservice.harkins.com/v2/theatres/<id>/schedules/<date>/movies  sessions
  cmsservice.harkins.com/api/v1/movies/HO<8-digit id>              title
  ticketingservice.harkins.com/api/Theatre/GetTheatreShowtime/harkinsid/<id>/sessionid/<s>
                                                                   -> Vista cinema id
  ticketingservice.harkins.com/api/Theatre/GetSeatPlan/cinemaid/<vista>/sessionId/<s>
                                                                   -> numberOfSeats, openSeats
Sold = numberOfSeats - openSeats. Same pre/post design and row schema as
alamo_collect (chain=HARK). Not wired into the model yet.
"""
import json
import os
import random
import sys
import threading
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fandango_collect import filter_unchanged  # noqa: E402
from fandango_collect import append_unique_fandango_rows, resolve_target_title, slugify_title  # noqa: E402
import holdover  # noqa: E402
import small_film_gate  # noqa: E402

DATA_DIR = Path(__file__).resolve().parent / "data"
HARKINS_CSV = DATA_DIR / "harkins-pre-reservation-snapshots.csv"
WEB = "https://webservice.harkins.com/v2"
CMS = "https://cmsservice.harkins.com/api/v1"
TIX = "https://ticketingservice.harkins.com/api/Theatre"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
           "Accept": "application/json", "Origin": "https://www.harkins.com",
           "Referer": "https://www.harkins.com/"}
SLEEP = float(os.environ.get("HARKINS_SLEEP_SEC", "0.25"))
POST_WINDOW_MIN = int(os.environ.get("HARKINS_POST_WINDOW_MIN", "90"))
BUSINESS_DAY_ROLLOVER_HOUR = 5
# A killed step loses every row read so far (at 45 min then; pre 12:50Z
# 2026-10-28: one request stalled for 45 min with no output). urlopen's
# timeout is per socket read, so a trickling reply never trips it: cap each
# request's total time, and stop the walk at a deadline so partial rows land.
REQUEST_MAX_SEC = float(os.environ.get("HARKINS_REQUEST_MAX_SEC", "60"))
# 3300 s since 2026-12-04 (owner's decision; was 2100): every pre pass of
# 12-03/04 ran into the 35-minute mark with 23-26 of the 32 theatres read
# (about 90 s a theatre, so a full walk needs ~48 min), and 4 of 8 slots
# failed their first attempt. The step timeout in the workflow is 65 min.
DEADLINE_SEC = float(os.environ.get("HARKINS_DEADLINE_SEC", "3300"))
# Resume (2026-11-28, same fix as the Alamo lane): a pre pass cut at the
# deadline fails so the slot is retried, but each retry reshuffled and walked
# from zero. In the holiday week of 2026-11-23 a pass read 25-26 of the 32
# theatres, so the 20% rule (more than 6 unread) failed 9 of 16 passes and
# three whole slots failed all three attempts while every attempt re-read
# mostly the same theatres. A cut pass now records the theatres it finished
# (data/harkins-pre-progress.json, committed with the lane CSV); a retry
# within the window walks the others first and is judged on the theatres no
# attempt of the slot has read. Deadline, slot times and the 20% threshold
# are unchanged.
HARKINS_PROGRESS_NAME = "harkins-pre-progress.json"
HARKINS_RESUME_WINDOW_MIN = float(os.environ.get("HARKINS_RESUME_WINDOW_MIN", "120") or 120)


def progress_path():
    return Path(HARKINS_CSV).with_name(HARKINS_PROGRESS_NAME)


def load_progress(weekend_of, now_utc, path=None):
    """(first attempt's start, theatre ids already read) left by a cut pre
    pass of the same slot; (None, empty) when there is none, it is for
    another weekend, or it is older than the resume window (next slot: 4 h)."""
    try:
        with open(path or progress_path()) as f:
            data = json.load(f)
        started = datetime.fromisoformat(data["started"])
        age_min = (now_utc - started).total_seconds() / 60
        read = {str(x) for x in data["read"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None, set()
    if data.get("weekend_of") != weekend_of or not 0 <= age_min <= HARKINS_RESUME_WINDOW_MIN:
        return None, set()
    return data["started"], read


def save_progress(weekend_of, started, read, path=None):
    path = Path(path or progress_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"weekend_of": weekend_of, "started": started, "read": sorted(read)}, f)
        f.write("\n")


def _fetch(url, timeout):
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as r:
        return json.load(r)


def _get(url, timeout=30, max_sec=None):
    max_sec = REQUEST_MAX_SEC if max_sec is None else max_sec
    box = {}

    def run():
        try:
            box["value"] = _fetch(url, timeout)
        except BaseException as exc:     # noqa: BLE001 — re-raised in the caller
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(max_sec)
    if worker.is_alive():
        raise TimeoutError(f"Harkins request exceeded {max_sec:.0f}s: {url}")
    if "error" in box:
        raise box["error"]
    return box["value"]


WINDOWS_TZ = {"US Mountain Standard Time": "America/Phoenix", "Mountain Standard Time": "America/Denver",
              "Pacific Standard Time": "America/Los_Angeles", "Central Standard Time": "America/Chicago",
              "Eastern Standard Time": "America/New_York"}


def theatre_tz(theatre):
    """IANA zone from the theatre's Windows time-zone id (Harkins runs AZ, CA,
    CO, OK and TX theatres; Arizona has no daylight saving)."""
    tzid = ((theatre.get("timeZone") or {}).get("id") or "").strip()
    return WINDOWS_TZ.get(tzid, "America/Phoenix" if theatre.get("state") == "AZ" else "America/Denver")


def vista_movie_id(movie_id):
    return f"HO{int(movie_id):08d}"


def seat_counts(plan):
    """Pure: GetSeatPlan data -> counts. Sold = capacity - open seats."""
    total = int(plan.get("numberOfSeats") or 0)
    open_ = int(plan.get("openSeats") or 0)
    return {"total": total, "sold": max(0, total - open_), "available": open_, "broken": 0, "price_cents": None}


def window_dates(weekend_of):
    fri = datetime.strptime(weekend_of, "%Y-%m-%d")
    return sorted((fri + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1, 2))


def normalize_performance(p):
    """The day-schedule endpoint carries 'showtimeUtc' ('9/27/2026 5:40:00 PM'),
    'showtime' ('September 27, 2026 10:40 AM') and a ticketing url holding the
    session id; the per-movie endpoint uses ISO fields. Return ISO fields."""
    if "showtimeUTCDate" in p and "sessionId" in p:
        return p
    import re
    utc = datetime.strptime(p["showtimeUtc"], "%m/%d/%Y %I:%M:%S %p")
    local = datetime.strptime(p["showtime"], "%B %d, %Y %I:%M %p")
    m = re.search(r"/session/(\d+)/date/(\d{4}-\d{2}-\d{2})", p.get("url") or p.get("desktopUrl") or "")
    return {**p, "showtimeUTCDate": utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "showtimeDate": local.strftime("%Y-%m-%dT%H:%M:%S"),
            "sessionId": m.group(1) if m else "", "businessDate": m.group(2) if m else local.strftime("%Y-%m-%d"),
            "ticketingUrl": p.get("url", "")}


def pick_performances(day, titles_by_id, target_slugs, now_utc, mode="pre"):
    """Pure: one theatre-day schedule -> [(performance, title)] to read."""
    out = []
    for mv in day.get("movies") or []:
        title = titles_by_id.get(int(mv.get("movieId") or mv.get("id") or 0))
        canonical = resolve_target_title(title, target_slugs) if title else None
        if not canonical:
            continue
        for p in mv.get("performances") or []:
            p = normalize_performance(p)
            if not p.get("sessionId"):
                continue
            start = datetime.fromisoformat(p["showtimeUTCDate"].replace("Z", "+00:00"))
            mins_after = (now_utc - start).total_seconds() / 60
            if mode == "pre" and mins_after >= 0:
                continue
            if mode == "post" and not (0 <= mins_after <= POST_WINDOW_MIN):
                continue
            out.append((p, canonical))
    return out


def build_row(theatre, perf, title, counts, weekend_of, run_id, now_utc, post=False, vista_id=""):
    from scraper import snapshot_bucket
    local = datetime.fromisoformat(perf["showtimeDate"])
    start = datetime.fromisoformat(perf["showtimeUTCDate"].replace("Z", "+00:00"))
    occ = round(counts["sold"] * 100.0 / counts["total"], 1) if counts["total"] else 0.0
    tz = theatre_tz(theatre)
    return {
        "weekend_of": weekend_of, "run_id": run_id, "snapshot_time": now_utc.isoformat(),
        "snapshot_bucket": snapshot_bucket(now_utc), "show_date": (perf.get("businessDate") or perf["showtimeDate"])[:10],
        "day_of_week": local.strftime("%A"), "theatre_name": f"Harkins {theatre['name']}",
        "theatre_city": theatre.get("city", ""), "timezone": tz, "movie_title": title,
        "showtime": local.strftime("%H:%M"), "showtime_id": f"{theatre['id']}:{perf['sessionId']}",
        "minutes_until_showtime": max(0, int((start - now_utc).total_seconds() // 60)),
        "auditorium_name": "", "auditorium_type": perf.get("format", ""),
        "total_seats": counts["total"], "reserved_seats": counts["sold"], "available_seats": counts["available"],
        "occupancy_pct": occ, "delta_reserved_since_previous": "",
        "amc_seat_map_url": perf.get("ticketingUrl", ""),
        "notes": f"harkins-api; {'post-show-census; ' if post else ''}sold_out={int(bool(perf.get('soldOut')))}"
                 + (f"; vista={vista_id}" if vista_id else ""),
        "chain": "HARK", "row_kind": "post-show-census" if post else "harkins-api",
    }


def stored_post_performances(weekend_of, now_utc, path=None, window_min=None):
    """Sessions from stored pre rows that started 0..window minutes ago.
    Harkins' schedule drops started showings, so the post-show (walk-in)
    read must come from session ids stored by pre passes. Seat plans stay
    readable after start (2026-09-27: a 7:35pm showing read 32 sold before
    start, 61 sold 16 min after). Returns [(theatre_id, perf, title)]."""
    import csv
    from zoneinfo import ZoneInfo
    path = Path(path or HARKINS_CSV)
    window_min = POST_WINDOW_MIN if window_min is None else window_min
    if not path.exists():
        return []
    seen, out = set(), []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r.get("weekend_of") != weekend_of or r.get("row_kind") == "post-show-census":
                continue
            sid = r.get("showtime_id") or ""
            if sid in seen or ":" not in sid:
                continue
            seen.add(sid)
            local = datetime.strptime(f"{r['show_date']} {r['showtime']}", "%Y-%m-%d %H:%M")
            start = local.replace(tzinfo=ZoneInfo(r.get("timezone") or "America/Phoenix")).astimezone(timezone.utc)
            # show_date is the business date, so an after-midnight show starts
            # on the next calendar date. (Until 2026-11-19 any start more than
            # 12 h ahead was moved BACK a day and tomorrow's show was read as
            # if it had just begun: 43% of "post-show" rows were 24 h early.)
            if local.hour < BUSINESS_DAY_ROLLOVER_HOUR:
                start += timedelta(days=1)
            mins = (now_utc - start).total_seconds() / 60
            if not (0 <= mins <= window_min):
                continue
            tid, sess = sid.split(":", 1)
            import re as _re
            vm = _re.search(r"vista=(\w+)", r.get("notes") or "")
            out.append((int(tid), {"sessionId": sess, "vistaId": vm.group(1) if vm else "", "showtimeUTCDate": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                   "showtimeDate": local.strftime("%Y-%m-%dT%H:%M:%S"), "businessDate": r["show_date"],
                                   "format": r.get("auditorium_type", ""), "ticketingUrl": r.get("amc_seat_map_url", "")},
                        r["movie_title"]))
    return out


def stored_sessions_by_theatre(weekend_of, path=None):
    """{theatre_id: [session ids, latest showtime first]} from stored rows —
    lookup candidates for the theatre's vista id."""
    import csv
    path = Path(path or HARKINS_CSV)
    out = {}
    if path.exists():
        with open(path, newline="") as f:
            rows = [r for r in csv.DictReader(f) if r.get("weekend_of") == weekend_of]
        rows.sort(key=lambda r: (r.get("show_date", ""), r.get("showtime", "")), reverse=True)
        for r in rows:
            sid = r.get("showtime_id") or ""
            if ":" in sid:
                tid, sess = sid.split(":", 1)
                lst = out.setdefault(int(tid), [])
                if sess not in lst:
                    lst.append(sess)
    return out


def lookup_vista_id(theatre_id, session_ids, tries=6):
    """GetTheatreShowtime returns no data for a started session, so try the
    given sessions in order (latest showtimes first) until one resolves."""
    for sess in session_ids[:tries]:
        try:
            info = _get(f"{TIX}/GetTheatreShowtime/harkinsid/{theatre_id}/sessionid/{sess}")
            return info["data"]["theatre"]["value"][0]["id"]
        except Exception:
            continue
    raise LookupError(f"no vista id for Harkins theatre {theatre_id}")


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
    from scraper import opening_weekend_friday, phase1_weekend_anchor, tracked_movie_titles_from_state
    now_utc = now_utc or datetime.now(timezone.utc)
    if not weekend_of:
        from scraper import collect_weekend_override
        weekend_of = (opening_weekend_friday(datetime.now()) if mode == "post"
                      else collect_weekend_override() or pre_pass_weekend(now_utc))
    if not titles:
        from scraper import tracked_or_live_titles
        titles = (tracked_movie_titles_from_state(weekend_of) if mode == "post"
                  else tracked_or_live_titles(weekend_of, "Harkins title fallback"))
    totals = Counter()
    if not titles:
        print(f"⚠️  No tracked titles for weekend_of={weekend_of}; nothing to collect.")
        return totals
    from scraper import title_match_targets
    target = title_match_targets(titles, slugify_title, weekend_of)   # + recorded aliases
    today = now_utc.strftime("%Y-%m-%d")
    dates = [d for d in window_dates(weekend_of)
             if d >= (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")]
    if mode == "post":
        dates = [d for d in dates if d <= today]
    run_id = f"harkins-{now_utc.strftime('%Y-%m-%dT%H:%MZ')}"
    deadline = time.monotonic() + DEADLINE_SEC
    print(f"Harkins collect [{mode}] • weekend_of={weekend_of} • dates={dates} • titles={titles}", flush=True)
    theatres = [t for r in _get(f"{WEB}/theatres")["data"]["regions"] for t in (r.get("theatres") or [])]
    titles_by_id, vista_ids, rows = {}, {}, []
    if mode == "post":
        by_id = {int(t["id"]): t for t in theatres}
        sessions_by_theatre = stored_sessions_by_theatre(weekend_of)
        # Stored performances predate any small-film drop; honour it here too.
        gated = small_film_gate.dropped_titles(weekend_of)
        for tid, perf, title in stored_post_performances(weekend_of, now_utc):
            th = by_id.get(tid)
            if not th or small_film_gate.title_key(title) in gated:
                continue
            totals["matched"] += 1
            try:
                # GetTheatreShowtime returns no data for a STARTED session
                # (2026-09-27: 12/40 post reads failed on it), so use the vista
                # id the pre pass stored on the row.
                if perf.get("vistaId"):
                    vista_ids.setdefault(tid, perf["vistaId"])
                if tid not in vista_ids:
                    vista_ids[tid] = lookup_vista_id(tid, [perf["sessionId"]] + sessions_by_theatre.get(tid, []))
                plan = _get(f"{TIX}/GetSeatPlan/cinemaid/{vista_ids[tid]}/sessionId/{perf['sessionId']}")["data"]
                counts = seat_counts(plan)
            except Exception:
                totals["errors"] += 1
                continue
            if counts["total"]:
                rows.append(build_row(th, perf, title, counts, weekend_of, run_id, now_utc, post=True,
                                      vista_id=vista_ids.get(tid, "")))
                totals["captured"] += 1
            time.sleep(SLEEP)
        theatres = []          # the schedule walk below is the pre pass only
    # The API lists theatres in a fixed order, so a pass that ran out of time
    # dropped the same tail every time (11-18 and 11-19: Arvada, Bricktown,
    # Mountain Grove, Northfield). A shuffled walk spreads the loss.
    random.shuffle(theatres)
    totals["theatre_total"] = len(theatres)
    started, already_read, read_now = None, set(), set()
    if mode == "pre" and theatres:
        started, already_read = load_progress(weekend_of, now_utc)
        theatres.sort(key=lambda t: str(t["id"]) in already_read)      # stable: unread first, still shuffled
        if already_read:
            todo = sum(1 for t in theatres if str(t["id"]) not in already_read)
            print(f"↻ Resuming the pass cut at {started}: {todo} theatre(s) not read yet go first.", flush=True)
    done = holdover.read_once_done(weekend_of, HARKINS_CSV) if theatres else set()
    for i, th in enumerate(theatres, 1):
        if time.monotonic() > deadline:
            # Unread by EVERY attempt of this slot: what the 20% rule judges.
            totals["deadline_skipped"] = sum(1 for t in theatres[i - 1:] if str(t["id"]) not in already_read)
            print(f"⏱️  Harkins deadline ({DEADLINE_SEC:.0f}s) hit — saving rows read so far, "
                  f"{len(theatres) - i + 1} theatre(s) not walked this pass, "
                  f"{totals['deadline_skipped']} unread by any attempt.", flush=True)
            break
        totals["theatres"] += 1
        read_now.add(str(th["id"]))
        for d in dates:
            try:
                day = _get(f"{WEB}/theatres/{th['id']}/schedules/{d}/movies")["data"] or {}
            except Exception:
                totals["schedule_errors"] += 1
                continue
            for mv in day.get("movies") or []:
                mid = int(mv.get("movieId") or mv.get("id") or 0)
                if mid and mid not in titles_by_id:
                    try:
                        resp = _get(f"{CMS}/movies/{vista_movie_id(mid)}")
                        titles_by_id[mid] = ((resp.get("data") if isinstance(resp.get("data"), dict) else resp) or {}).get("title", "")
                    except Exception:
                        titles_by_id[mid] = ""
            for perf, title in pick_performances(day, titles_by_id, target, now_utc, mode):
                if f"{th['id']}:{perf['sessionId']}" in done:
                    totals["read_once_skipped"] += 1
                    continue
                totals["matched"] += 1
                try:
                    if th["id"] not in vista_ids:
                        info = _get(f"{TIX}/GetTheatreShowtime/harkinsid/{th['id']}/sessionid/{perf['sessionId']}")
                        vista_ids[th["id"]] = info["data"]["theatre"]["value"][0]["id"]
                    plan = _get(f"{TIX}/GetSeatPlan/cinemaid/{vista_ids[th['id']]}/sessionId/{perf['sessionId']}")["data"]
                    counts = seat_counts(plan)
                except Exception:
                    totals["errors"] += 1
                    continue
                if not counts["total"]:
                    totals["empty"] += 1
                    continue
                rows.append(build_row(th, perf, title, counts, weekend_of, run_id, now_utc,
                                      post=(mode == "post"), vista_id=vista_ids.get(th["id"], "")))
                totals["captured"] += 1
                time.sleep(SLEEP)
            time.sleep(SLEEP)
        print(f"  [{i}/{len(theatres)}] {th.get('name', th['id'])}: captured={totals['captured']} "
              f"errors={totals['errors']}", flush=True)
    before = len(rows)
    rows = filter_unchanged(rows, HARKINS_CSV)          # changed readings only (2026-10-02)
    totals["unchanged"] = before - len(rows)
    written, deduped = append_unique_fandango_rows(rows, csv_path=HARKINS_CSV)
    totals["written"], totals["deduped"] = written, deduped
    if mode == "pre" and totals["deadline_skipped"]:
        save_progress(weekend_of, started or now_utc.isoformat(), already_read | read_now)
    elif mode == "pre" and already_read:
        save_progress(weekend_of, started, set())          # slot complete: nothing left to resume
    print(f"=== Harkins collect summary [{mode}] === " + " ".join(f"{k}={v}" for k, v in sorted(totals.items())), flush=True)
    return totals


LOUD_FAIL_MIN_MATCHED = int(os.environ.get("LANE_LOUD_FAIL_MIN_MATCHED", "5") or 5)
MAX_UNREAD_SHARE = float(os.environ.get("LANE_MAX_UNREAD_SHARE", "0.2") or 0.2)


def main():
    mode = "post" if os.environ.get("HARKINS_MODE") == "post" else "pre"
    t = collect(mode=mode)
    # Loud-fail only when a real batch failed: a single stored session whose
    # seat plan has gone (Harkins post 06:55Z 2026-09-28: matched=1, errors=1)
    # is not a lane outage, and the failure only made the watchdog re-run it.
    if t.get("matched", 0) >= LOUD_FAIL_MIN_MATCHED and not t.get("captured", 0):
        print("❌ Harkins: every seat read failed — failing loudly.")
        return 1
    skipped, total = t.get("deadline_skipped", 0), t.get("theatre_total", 0)
    if skipped:
        print(f"::warning::Harkins {mode} pass left {skipped} of {total} theatre(s) unread at its deadline", flush=True)
    if total and skipped > MAX_UNREAD_SHARE * total:
        print("❌ Harkins: too many theatres unread — failing so the slot is retried (rows read are kept).")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
