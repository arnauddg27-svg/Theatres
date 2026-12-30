#!/usr/bin/env python3
"""Backfill REAL reported daily grosses from the-numbers.com into calibration.json.

Only ~4/18 calibration films had real reported daily splits; the rest were
seat-derived. the-numbers.com publishes the true daily table for every film, so
this replaces the derived splits with reported grosses and rebuilds the day-weight
calibration on real data.

Per film: construct the movie URL, parse 'Daily Box Office Performance', pull the
grosses for Thursday(weekend_of-1) .. Sunday(weekend_of+2). Flags a weekend as
day-weight-anomalous when Saturday < Friday (e.g. a July-4th Saturday crater).

  python3 scripts/import_thenumbers_daily.py --test "Minions & Monsters" 2026-07-03
  python3 scripts/import_thenumbers_daily.py --backfill [--dry-run]
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import predict as P  # noqa: E402
import calibrate as C
import actuals_quality as AQ
from actuals_quality import revise_reported_daily_actuals

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
DAYS = ("Thursday", "Friday", "Saturday", "Sunday")


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")


def slug_candidates(title, year):
    raw_title = title
    # a trailing parenthesized year in the TITLE ('Moana (2026)') must not end up
    # duplicated in the slug — the-numbers wants 'Moana-(2026)', not 'Moana-2026-(2026)'
    title = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", title)
    base = title.replace("&", "and")
    base = re.sub(r"[^A-Za-z0-9 ]", " ", base)      # drop :, ', etc.
    base = re.sub(r"\s+", "-", base.strip())
    bases = []
    # the-numbers moves a leading article to the end of the main title (before
    # any subtitle): 'The Dog Stars' lives at Dog-Stars-The-(2026), 'The
    # Amazing Digital Circus: The Last Act' at Amazing-Digital-Circus-The-The-
    # Last-Act-(2026). Without this every "The ..." title 404'd and the
    # auto-fetch silently logged "no published days yet" all weekend (The
    # Social Reckoning, 2026-10-09). Article-last slugs are tried first.
    stripped = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", raw_title).replace("&", "and")
    article = re.match(r"^(The|A|An)\s+(.+)$", stripped.strip())
    if article:
        main, _, sub = article.group(2).partition(":")
        variants = [f"{main} {article.group(1)}" + (f" {sub}" if sub else "")]
        if sub:
            variants.append(f"{article.group(2)} {article.group(1)}")
        for v in variants:
            v = re.sub(r"[^A-Za-z0-9 ]", " ", v)
            bases.append(re.sub(r"\s+", "-", v.strip()))
    bases.append(base)
    out = []
    for b in bases:
        out += [f"https://www.the-numbers.com/movie/{b}-({year})",
                f"https://www.the-numbers.com/movie/{b}"]
    return out


def fetch_daily_table(title, year, weekend_of=None):
    """Return {date_obj: gross_m} from the Daily Box Office Performance table.

    With weekend_of, the opening Friday's chart link is tried first: the-numbers
    suffixes some titles with a country ('Fjord-(2026-Norway)', 2026-10-28
    audit) that no guessed slug reaches."""
    page = None
    urls = slug_candidates(title, year)
    if weekend_of and str(weekend_of)[5:7] == "01":
        # A January weekend is mostly films released in December, whose page
        # carries the year before; ahead of the undated slug, which can be an
        # older film of the same name.
        dated = f"-({year})"
        before = [u.replace(dated, f"-({year - 1})") for u in urls if u.endswith(dated)]
        urls = [u for u in urls if u.endswith(dated)] + before + [u for u in urls if not u.endswith(dated)]
    if weekend_of:
        urls = list(dict.fromkeys(C.numbers_chart_movie_urls(title, str(weekend_of)) + urls))
    for url in urls:
        try:
            page = _get(url)
            break
        except Exception:
            continue
    if not page:
        return None
    i = page.find("Daily Box Office Performance")
    if i < 0:
        return None
    tbl = re.search(r"<table.*?</table>", page[i:], re.S)   # ONLY the daily table
    if not tbl:
        return None
    seg = tbl.group(0)
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", seg, re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) < 3:
            continue
        try:
            d = datetime.strptime(cells[0].replace(" ,", ","), "%b %d, %Y")
        except ValueError:
            continue
        m = re.search(r"\$([\d,]+)", cells[2])
        if m:
            out[d.date()] = (cells[1].strip(), int(m.group(1).replace(",", "")) / 1e6)
    return out or None


def opening_days(daily, weekend_of):
    """Model convention: Thursday=preview, Friday=Friday EXCLUDING previews.

    the-numbers rolls Thursday previews into the reported opening-Friday gross
    (the Thursday row is ranked 'P' and is a SUBSET of Friday). So when Thursday
    is a preview, subtract it from Friday. For a Wednesday opener (Thursday is a
    ranked regular day, not 'P'), both stand alone.
    """
    fri = datetime.strptime(weekend_of, "%Y-%m-%d").date()
    wanted = {"Thursday": fri - timedelta(days=1), "Friday": fri,
              "Saturday": fri + timedelta(days=1), "Sunday": fri + timedelta(days=2)}
    od = {day: round(daily[dt][1], 2) for day, dt in wanted.items() if dt in daily}
    thu_dt = wanted["Thursday"]
    if (thu_dt in daily and daily[thu_dt][0] == "P"
            and "Thursday" in od and "Friday" in od):
        od["Friday"] = round(od["Friday"] - od["Thursday"], 2)
    return od


def thursday_is_regular(daily, weekend_of):
    """True when the Thursday before `weekend_of` is a ranked full day (the
    film had already opened), not a preview row ranked 'P'."""
    thu = datetime.strptime(weekend_of, "%Y-%m-%d").date() - timedelta(days=1)
    if not (daily and thu in daily) or str(daily[thu][0]).strip().upper() == "P":
        return False
    # A token Thursday is not an opening day (actuals_quality.token_thursday).
    friday = (daily.get(thu + timedelta(days=1)) or (None, None))[1]
    if AQ.token_thursday(daily[thu][1], friday):
        return False
    # An opener of THIS weekend (first day at most a week back), not a holdover
    # whose every Thursday is a regular day.
    return (thu - min(daily)).days < 7


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", nargs=2, metavar=("TITLE", "WEEKEND"))
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.test:
        title, w = args.test
        daily = fetch_daily_table(title, int(w[:4]))
        if not daily:
            print("no daily table found")
            return
        od = opening_days(daily, w)
        print(f"{title} ({w}): {od}  sum(Thu-Sun)=${sum(od.values()):.2f}M")
        return

    cal_path = os.path.join(P.DATA_DIR, "calibration.json")
    cal = json.load(open(cal_path))
    updated = 0
    for e in cal["history"]:
        movie, w = e["movie"], e["weekend_of"]
        od = C.fetch_movie_daily_history(movie, w)
        time.sleep(0.4)
        if not od or len(od) < 3:
            print(f"  {movie[:30]:30} {w}  MISS (no complete daily table)")
            continue
        # A holiday crater (e.g. July 4th) inverts the weekend: Saturday, normally
        # the biggest day, falls BELOW Sunday. Normal frontloading (Sat<Fri but
        # Sat>Sun, e.g. horror/tentpoles) is a real day-shape and must stay in.
        anomalous = ("Saturday" in od and "Sunday" in od and od["Saturday"] < od["Sunday"])
        # Rounding is not a revision (calibrate.reported_actuals_differ); an
        # unchanged film is left alone so the revision chain stays meaningful.
        changed = C.reported_actuals_differ(e, od) or bool(AQ.estimated_actual_days(e))
        opening = AQ.standard_opening_total(od, getattr(od, "non_preview_thursday", False))
        print(f"  {movie[:30]:30} {w}  {dict(od)}  3-day=${opening:.2f}M"
              f"  recorded=${float(e.get('actual_total') or 0):.2f}M"
              f"{'  [opened before Friday]' if getattr(od, 'non_preview_thursday', False) else ''}"
              f"{'  [Sat<Fri -> day-weight-excluded]' if anomalous else ''}"
              f"{'  CHANGED' if changed else ''}")
        if changed and not args.dry_run:
            revise_reported_daily_actuals(e, od, getattr(od, "source_url", "") or "the-numbers.com per-movie daily table",
                                         datetime.now().date().isoformat())
            if anomalous:
                e["exclude_from_day_weights"] = True
            updated += 1
    if not args.dry_run:
        if updated:
            C.refresh_fitted_factors(cal)
        P.save_calibration(cal)
        print(f"\nupdated {updated} films with real daily grosses -> {cal_path}")


if __name__ == "__main__":
    main()
