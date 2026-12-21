#!/usr/bin/env python3
"""Fill data/movie-metadata.csv from Box Office Mojo for tracked films.

Half the recorded films had no metadata row (14/34 on 2026-09-19), so the
footprint factor, audience gates and genre lift ran on defaults. This looks
each film up on Box Office Mojo (search -> title -> current release page),
reads MPAA rating, genres and widest release, maps genres onto the model's
controlled vocabulary, and writes/completes rows. Never overwrites a value
someone typed; only fills blanks. Review the printed rows.

  python3 scripts/fill_movie_metadata.py --from-history [--write]
  python3 scripts/fill_movie_metadata.py "Resident Evil" 2026-09-18 [--write]
  python3 scripts/fill_movie_metadata.py --tracked --write     # the pipeline's mode

--tracked (2026-10-03): the weekend's tracked titles, run by every finalize
before predictions. Until then this was a manual step — nobody ran it for
2026-10-02 and both films' audience gates and genre handling were inactive
("NO AUDIENCE METADATA"). Lookup failures never fail the run.
"""
import csv, html, json, os, re, sys, time, urllib.parse, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / "data" / "movie-metadata.csv"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
FIELDS = ["movie", "weekend_of", "genre", "audience_type", "franchise_type", "rating", "notes",
          "imdb_rating", "imdb_votes", "rt_audience_score", "rt_audience_score_type",
          "national_theatre_count", "amc_market_share_override"]

# Box Office Mojo genre -> (model genre, default audience_type). First match in
# the film's genre list wins; order below is the priority.
# Order is priority (first match wins). 2026-10-20 audit: Animation now beats
# Horror (Laika's Wildwood, "Adventure / Animation / Fantasy / Horror", was
# classed horror_fan and would have taken the horror pre-sales lift), and
# Romance beats Drama/Thriller (Sense and Sensibility, 84% female, was
# adult_drama). Sci-Fi is fan_driven only alongside Action/Adventure — see
# map_genre (Klara and the Sun, a literary drama listed only as Sci-Fi).
# 2026-10-26 audit: Documentary added (Everest: The Other Side, "Documentary /
# Sport", matched nothing and was left with a blank audience_type).
GENRE_MAP = [
    ("Animation", ("animation", "broad_family")),
    ("Horror", ("horror", "horror_fan")),
    ("Superhero", ("superhero", "fan_driven")),
    ("Musical", ("music_biopic", "female_skewing")),
    ("Music", ("music_biopic", "adult_drama")),
    ("Documentary", ("drama", "adult_drama")),
    ("Biography", ("drama", "adult_drama")),
    ("Comedy", ("comedy", "broad_legacy")),
    ("Sci-Fi", ("action", "fan_driven")),
    ("Action", ("action", "young_male")),
    ("Adventure", ("action", "fan_driven")),
    ("Romance", ("drama", "female_skewing")),
    ("Thriller", ("drama", "adult_drama")),
    ("Drama", ("drama", "adult_drama")),
    ("Fantasy", ("action", "fan_driven")),
]


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")


def _strip(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def bom_lookup(title, year_hint=None):
    """(rating, genres, widest_release, bom_title, release_url) or None."""
    base_title = re.sub(r"\s*\((19|20)\d\d\)\s*$", "", title).strip()   # "Moana (2026)" -> "Moana"
    q = urllib.parse.quote(base_title)
    page = _get(f"https://www.boxofficemojo.com/search/?q={q}")
    # text link followed by the year span: <a href="/title/tt…">Title</a><span> (2026)</span>
    hits = re.findall(r'href="(/title/tt\d+/)[^"]*"[^>]*>([^<]{1,120})</a>\s*<span[^>]*>\s*\((\d{4})\)', page)
    want = re.sub(r"[^a-z0-9]", "", base_title.lower())
    pick = None
    for href, name, yr in hits:
        if re.sub(r"[^a-z0-9]", "", _strip(name).lower()) != want:
            continue
        if year_hint and yr != str(year_hint):
            continue
        pick = href; break
    if not pick:
        return None                       # exact title (and year) or nothing: no guessing
    tpage = _get("https://www.boxofficemojo.com" + pick)
    # Audit 2026-12-12: the first /release/ link on a title page is not always
    # the domestic one. Zero A.D. listed Australia first, and its 27-theatre
    # Australian run became the US national_theatre_count. Take the release
    # the picker labels "Domestic"; any other territory lends only genres.
    dom = re.search(r'(?:value|href)="(/release/rl\d+/)[^"]*"[^>]*>\s*Domestic\s*<', tpage)
    rel = dom or re.search(r'href="(/release/rl\d+/)', tpage)
    rpage = _get("https://www.boxofficemojo.com" + rel.group(1)) if rel else tpage
    def field(name):
        m = re.search(name + r"</span><span[^>]*>(.*?)</span>", rpage, re.S)
        return _strip(m.group(1)) if m else ""
    rating = field("MPAA")
    genres = [g.strip() for g in re.split(r"\s{2,}|\n", field("Genres")) if g.strip()]
    widest = re.sub(r"[^\d]", "", field("Widest Release") or "") if dom else ""
    bom_title = _strip(re.search(r"<title>(.*?)</title>", tpage, re.S).group(1)).split(" - ")[0] if "<title>" in tpage else title
    return {"rating": rating if rating in ("G", "PG", "PG-13", "R", "NC-17") else "",
            "genres": genres, "widest": int(widest) if widest else None,
            "bom_title": bom_title, "url": "https://www.boxofficemojo.com" + (rel.group(1) if rel else pick)}


def clean_genres(genres):
    """BOM's Genres field carries "·" separators; drop them (audit 2026-11-10:
    notes read "Comedy, ·, Drama" and lost the third real genre)."""
    return [g for g in (genres or []) if g and g.strip() not in ("·", "-")]


def map_genre(genres):
    genres = clean_genres(genres)
    has = lambda key: any(key.lower() in g.lower() for g in genres)
    for key, out in GENRE_MAP:
        if not has(key):
            continue
        if key == "Sci-Fi" and not (has("Action") or has("Adventure")):
            return ("drama", "adult_drama")
        # Audit 2026-12-08: an animated documentary (A Fox Under a Pink Moon,
        # "Animation / Biography / Documentary", Kino Lorber) is an arthouse
        # adult film, not a family cartoon.
        if key == "Animation" and has("Documentary"):
            return ("drama", "adult_drama")
        return out
    return ("", "")


def calendar_info(movie, calendar_path=None):
    """Genres from data/release-calendar.json when Box Office Mojo has no page.

    Audit 2026-12-08: A Fox Under a Pink Moon (weekend 2026-12-11) had no BOM
    title page, so its metadata row stayed blank (no genre, no audience_type)
    although the release calendar already listed its genres."""
    path = Path(calendar_path) if calendar_path else ROOT / "data" / "release-calendar.json"
    try:
        cal = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    key = movie.strip().lower()
    for t in cal.get("titles") or []:
        if (t.get("title") or "").strip().lower() == key and t.get("genres"):
            return {"rating": "", "genres": list(t["genres"]), "widest": None,
                    "bom_title": t["title"], "url": "release-calendar"}
    return None


def with_calendar_genres(info, movie, calendar_path=None):
    """`info` as looked up, or the release calendar's when there is none; a
    page that lists no usable genre borrows the calendar's.

    Audit 2026-12-21: all four 2026-12-25 films had a Box Office Mojo title
    page without genres in release week. The calendar was only asked when no
    page existed, so every row stayed blank (no genre, no audience_type)."""
    if info and map_genre(info["genres"])[1]:
        return info
    cal = calendar_info(movie, calendar_path)
    if not info or not cal:
        return info or cal
    return {**info, "genres": cal["genres"], "url": f"{info['url']}, genres: {cal['url']}"}


def load_rows():
    if not META.exists():
        return []
    with open(META, newline="") as f:
        return list(csv.DictReader(f))


def tracked_films(now=None):
    """[(title, weekend_of)] for the weekend the pipeline is tracking now:
    the one that just opened Thu-Sun, the upcoming one Mon-Wed."""
    sys.path.insert(0, str(ROOT))
    from datetime import datetime
    from scraper import opening_weekend_friday, phase1_weekend_anchor, tracked_movie_titles_from_state
    now = now or datetime.now()
    weekend_of = opening_weekend_friday(now) if now.weekday() >= 3 else phase1_weekend_anchor(now, full_weekend=True)
    return [(t, weekend_of) for t in (tracked_movie_titles_from_state(weekend_of) or [])]


def history_films():
    cal = json.loads((ROOT / "data" / "calibration.json").read_text())
    return sorted({(h["movie"], h.get("weekend_of", "")) for h in cal.get("history", [])})


def prerelease(weekend_of, today=None):
    """True before the Saturday of the film's opening weekend.

    Audit 2026-11-06: BOM's "Widest Release" is a placeholder pre-release
    (The Cat in the Hat 216, Queen at Sea 1), and 216 pinned a ~3,800-theatre
    wide release to the 0.55 footprint floor on its opening Friday. Before
    the opening chart exists the count stays blank (footprint 1.0);
    sync_opening_theatre_counts.py writes the real count from Saturday on."""
    from datetime import date, timedelta
    try:
        friday = date.fromisoformat((weekend_of or "").strip()[:10])
    except ValueError:
        return False
    return (today or date.today()) < friday + timedelta(days=1)


def fill(rows, movie, weekend_of, info, today=None):
    key = movie.strip().lower()
    row = next((r for r in rows if r["movie"].strip().lower() == key), None)
    created = row is None
    if created:
        row = {k: "" for k in FIELDS}; row["movie"] = movie; row["weekend_of"] = weekend_of
        rows.append(row)
    genre, aud = map_genre(info["genres"]) if info else ("", "")
    widest = info["widest"] if info and info["widest"] and not prerelease(row.get("weekend_of") or weekend_of, today) else None
    changes = []
    for k, v in (("genre", genre), ("audience_type", aud), ("rating", info["rating"] if info else ""),
                 ("national_theatre_count", str(widest) if widest else "")):
        if v and not (row.get(k) or "").strip():
            row[k] = v; changes.append(f"{k}={v}")
    if changes and info:
        tag = f"BOM auto-fill {time.strftime('%Y-%m-%d')}: {', '.join(clean_genres(info['genres'])[:3])} ({info['url']})"
        row["notes"] = (row.get("notes") or "").strip()
        row["notes"] = f"{row['notes']}; {tag}" if row["notes"] else tag
    return created, changes


def main(argv):
    write = "--write" in argv
    args = [a for a in argv if not a.startswith("--")]
    rows = load_rows()
    if "--tracked" in argv:
        targets = tracked_films()
        if not targets:
            print("fill_movie_metadata --tracked: no tracked titles for the current weekend; nothing to do")
            return 0
    else:
        targets = history_films() if "--from-history" in argv else ([(args[0], args[1] if len(args) > 1 else "")] if args else [])
    if not targets:
        print(__doc__); return 1
    for movie, weekend_of in targets:
        existing = next((r for r in rows if r["movie"].strip().lower() == movie.strip().lower()), None)
        # The rating is no longer part of "complete": Box Office Mojo stopped
        # listing it (blank on every film since 2026-11-06), so every tracked
        # film was looked up again - three pages - on every run.
        if existing and all((existing.get(k) or "").strip() for k in ("genre", "audience_type", "national_theatre_count")):
            continue
        try:
            info = bom_lookup(movie, (weekend_of or "")[:4] or None)
        except Exception as e:
            print(f"  {movie}: lookup failed ({type(e).__name__})"); info = None
        info = with_calendar_genres(info, movie)
        created, changes = fill(rows, movie, weekend_of, info)
        print(f"  {movie:32s} {'NEW ' if created else 'fill'} {', '.join(changes) or '(nothing to fill)'}"
              f"{'  <- BOM: ' + info['bom_title'] + ' ' + '/'.join(info['genres'][:3]) if info else '  <- not found'}")
        time.sleep(1.0)
    if write:
        with open(META, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS); w.writeheader()
            for r in rows: w.writerow({k: r.get(k, "") for k in FIELDS})
        print(f"wrote {len(rows)} rows -> {META}")
    else:
        print("(dry run; add --write to save)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
