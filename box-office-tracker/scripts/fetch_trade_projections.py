#!/usr/bin/env python3
"""Opening-weekend projections published DURING the weekend, read from the
Friday and Saturday box office articles of the trade press, into
data/trade-projections.csv.

Why (2026-12-21): between Friday noon and Saturday afternoon our number misses
by two to three times as much as the betting market does, and about thirty
levers on the seat model did not close that. The trades publish a projected
weekend for nearly every opener on Friday (~16Z, with the previews) and again
on Saturday (~16:30Z, with Friday's gross). Blended into the published number,
openings 2026-05-01..12-18, mean weekend miss (leave one weekend out / weight
fitted on earlier weekends only):

    previews reported   n=38   15.9 -> 13.2%  /  17.3 -> 15.2%
    Friday seats in     n=18   12.2 -> 11.4%  /  14.8 -> 12.5%
    Friday reported     n=43    7.0 ->  5.9%  /   7.0 ->  6.4%

The file is an INPUT to scripts/ensemble_forecast.py only; predict.py's seat
model does not read it. It holds numbers and links, never article text.

Source: the public WordPress REST feeds of three outlets whose robots.txt
allows it (no login, no key). An outlet that refuses is skipped, not worked
around. A row is one value read from one post; when an edited article gives a
different number a second row is added with its own seen_at, so a consumer can
use only what was visible at the time. Exit code is always 0.

    python3 scripts/fetch_trade_projections.py              # newest weekend
    python3 scripts/fetch_trade_projections.py 2026-12-18   # one weekend
"""
import csv
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(HERE), "data")
OUT_CSV = os.path.join(DATA_DIR, "trade-projections.csv")
PREDICTION_LOG = os.path.join(DATA_DIR, "prediction-log.csv")
ALIASES = os.path.join(DATA_DIR, "title-aliases.json")
USER_AGENT = "box-office-tracker/1.0"
SOURCES = {
    "variety": "https://variety.com",
    "thr": "https://www.hollywoodreporter.com",
    "darkhorizons": "https://www.darkhorizons.com",
}
# Hours after Friday 00:00Z. Friday's articles carry the previews, Saturday's
# carry Friday's gross.
WINDOWS = {"friday": (8, 30), "saturday": (32, 50)}
FIELDS = ["seen_at", "weekend_of", "movie", "source", "post_id", "published_gmt", "modified_gmt", "url", "day", "value_m"]

RANGE = re.compile(r'(?:between\s+)?\$\s?(\d+(?:\.\d+)?)\s*(?:million|M)?\s*(?:to|and|-|–|—)\s*\$?\s?(\d+(?:\.\d+)?)\s*(?:million|M\b)', re.I)
SINGLE = re.compile(r'\$\s?(\d+(?:\.\d+)?)\s*(?:million|M\b)(\s*(?:-plus|or more|\+))?', re.I)
PROJECTS = re.compile(
    r"\b(expect\w*|project\w*|on track|on pace|pacing|aiming|aims|eyeing|eyes|look(?:s|ing) (?:to|at|for)|"
    r"estimat\w*|should|could|likely|tracking|targeting|heading (?:to|for|toward)|headed|poised|set to|slated|"
    r"anticipates?|anticipating|forecast\w*|will (?:open|debut|earn|gross|make|collect)|predict\w*|hop(?:es|"
    r"ing))\b", re.I)
WEEKEND = re.compile(
    r'weekend|opening|debut|launch|three-day|3-day|\bopen\b|by sunday|through sunday|start|bow\b|frame|place|'
    r'\bmake\b|\bearn\b|\bcollect\b|\bgross\b', re.I)
NOT_AFTER = re.compile(
    r"(cumulative\w*|cume|tally|total\w*|to date|another|additional|add|cost\w*|budget\w*|spent|price tag|"
    r"preview\w*|thursday|wednesday|friday|overseas|international\w*|global\w*|worldwide|foreign|abroad|budgeted|"
    r"marketing|five-day|5-day|four-day|4-day|tuesday)\W+(?:\w+\W+){0,4}$", re.I)
NOT_BEFORE = re.compile(
    r"^\W*(?:adaptation|picture|production|feature|title)\b|^\W*(?:domestic\w*\W+)?(?:in|from|on|for|across|over|"
    r"through)?\W*(?:its|the|a)?\W*(?:budget\w*|preview\w*|production|-?budgeted|overseas|international\w*|"
    r"global\w*|worldwide|foreign|thursday|wednesday|on friday|friday|five-day|5-day|four-day|4-day|advance|"
    r"presales|at the foreign|movie|film\b|in ticket sales globally)", re.I)
PAST = re.compile(r"\b(opened|debuted|bowed|launched|started|earned|grossed|made|collected|began)\b(?:\s+\w+){0,4}\s*$", re.I)
SUPERSEDED = re.compile(
    r"\b(had|initial|initially|early|earlier|previous\w*|pre-release|heading into|exceed\w*|besting|beat\w*|"
    r"more than the|ahead of)\b", re.I)
CURRENT = re.compile(r'by sunday|through (?:the weekend|sunday)|over the weekend|this weekend|for the weekend|by the end of|by weekend', re.I)

SENTENCE_END = re.compile(r"""(?:(?<=[.!?])|(?<=[.!?]["']))\s+(?=["'A-Z])""")


def article_text(markup):
    text = re.sub(r"(?is)<(script|style|figure|aside).*?</\1>", " ", markup or "")
    text = re.sub(r"(?i)</(p|h\d|li|div)>", " \u00b6 ", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub("[\u2018\u2019]", "'", text)
    return re.sub(r"\s+", " ", re.sub("[\u201c\u201d]", '"', text))


def _norm(title):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", title.lower().replace("&", "and"))).strip()


def title_names(title):
    """The ways an article may write the title, longest first."""
    names = {_norm(title)}
    short = _norm(re.split(r"[:\u2013]| - ", title)[0])
    if len(short) >= 5:
        names.add(short)
    if ":" in title and len(_norm(title.split(":", 1)[1])) >= 8:
        names.add(_norm(title.split(":", 1)[1]))
    names |= {n[4:] for n in list(names) if n.startswith("the ") and len(n) > 10}
    return sorted(names, key=len, reverse=True)


def _rank(sentence, start, end):
    """Prefer 'by Sunday' figures over ones quoted as already superseded."""
    score = 2 if CURRENT.search(sentence[max(0, start - 120):end + 60]) else 0
    if SUPERSEDED.search(sentence[max(0, start - 75):start]) or re.match(r"[^.]{0,30}(?:studio )?had ", sentence[end:end + 40]):
        score -= 3
    return score


def _amounts(sentence):
    out, used = [], []
    for m in RANGE.finditer(sentence):
        low, high = float(m[1]), float(m[2])
        used.append(m.span())
        if low < high <= low * 3:
            out.append((m.start(), m.end(), (low + high) / 2))
    for m in SINGLE.finditer(sentence):
        if not any(a <= m.start() < b for a, b in used):
            out.append((m.start(), m.end(), float(m[1])))
    return sorted(out)


def extract(text, films):
    """{film: projected weekend in $M} from article_text() output.

    `films`: {film: [other names]} or a list. A figure counts only in a
    sentence that projects a weekend, and only for the title written nearest
    before it; budgets, previews, single days, foreign and running totals and
    past openings are skipped. "It is expected to..." is read for the film of
    the sentence before, when that sentence names exactly one title."""
    aliases = films if isinstance(films, dict) else {f: [] for f in films}
    keys = sorted(((n, f) for f in aliases for t in [f, *aliases[f]] for n in title_names(t)), key=lambda k: -len(k[0]))
    found, last = defaultdict(list), None
    sentences = [s for p in text.split("\u00b6") for s in SENTENCE_END.split(p)]
    for s in sentences:
        low, named = re.sub(r"[^a-z0-9]", " ", s.lower()), []
        for name, film in keys:
            for m in re.finditer(r"\b" + re.escape(name).replace(r"\ ", r"\s+") + r"\b", low):
                if not any(a <= m.start() < b for a, b, _ in named):
                    named.append((m.start(), m.end(), film))
        named.sort()
        quoted = [m.start() for m in re.finditer(r'"[A-Z][^"]{2,60}"', s)]
        others = [q for q in quoted if not any(abs(q - n[0]) <= 2 for n in named)]
        subject = last
        if named:
            last = named[0][2] if len({n[2] for n in named}) == 1 and not others else None
        elif quoted:
            last = last if re.match(r"\s*(It|The (?:film|movie|sequel|pic))\b", s) else None
        for start, end, value in _amounts(s):
            before, after = s[max(0, start - 110):start], s[end:end + 45]
            wrong = NOT_AFTER.search(before[-45:])
            if wrong and PROJECTS.search(wrong[0]):
                wrong = None                      # "$2 million in previews and is aiming for $12 million"
            if wrong or NOT_BEFORE.search(after) or PAST.search(before):
                continue
            if not PROJECTS.search(s[max(0, start - 150):end + 70]) or not WEEKEND.search(s[max(0, start - 150):end + 90]):
                continue
            earlier = [n for n in named if n[0] < start]
            other = [q for q in others if q < start]
            if earlier:
                if other and other[-1] > earlier[-1][1]:
                    continue                      # another film's title sits closer
                film = earlier[-1][2]
            elif named and 0 <= named[0][0] - end < 60 and not other:
                film = named[0][2]
            elif not named and not quoted and subject:
                film = subject
            else:
                continue
            found[film].append((_rank(s, start, end), value))
    return {film: max(values, key=lambda v: v[0])[1] for film, values in found.items()}


def rows_from_posts(posts, source, weekend_of, films, seen_at):
    """The first post of each window that gives a film a number."""
    friday, rows, done = datetime.strptime(weekend_of, "%Y-%m-%d"), [], set()
    for post in sorted(posts, key=lambda p: p.get("date_gmt") or ""):
        published = (post.get("date_gmt") or "")[:19]
        try:
            hours = (datetime.fromisoformat(published) - friday).total_seconds() / 3600
        except ValueError:
            continue
        day = next((d for d, (a, b) in WINDOWS.items() if a <= hours < b), None)
        if not day:
            continue
        text = article_text((post.get("title") or {}).get("rendered")) + " \u00b6 " + article_text((post.get("content") or {}).get("rendered"))
        for film, value in extract(text, films).items():
            if (film, day) in done:
                continue
            done.add((film, day))
            rows.append({"seen_at": seen_at, "weekend_of": weekend_of, "movie": film, "source": source,
                         "post_id": str(post.get("id")), "published_gmt": published,
                         "modified_gmt": (post.get("modified_gmt") or "")[:19], "url": post.get("link") or "",
                         "day": day, "value_m": round(value, 3)})
    return rows


def fetch_posts(base, weekend_of, timeout=30):
    # WordPress compares after/before with the site's LOCAL time (Variety: UTC-8),
    # so ask wide; rows_from_posts() applies the window in UTC.
    friday = datetime.strptime(weekend_of, "%Y-%m-%d")
    query = urllib.parse.urlencode({
        "search": "box office", "per_page": 50, "orderby": "date",
        "after": (friday + timedelta(hours=WINDOWS["friday"][0] - 12)).isoformat(),
        "before": (friday + timedelta(hours=WINDOWS["saturday"][1] + 12)).isoformat(),
        "_fields": "id,date_gmt,modified_gmt,link,title,content"})
    req = urllib.request.Request(f"{base}/wp-json/wp/v2/posts?{query}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_existing(path=OUT_CSV):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def merge(existing, new_rows):
    """Append a reading unless it is what that post last said for the film."""
    said = {(r["weekend_of"], r["movie"], r["source"], r["post_id"]): float(r["value_m"]) for r in existing}
    added = [r for r in new_rows
             if said.get((r["weekend_of"], r["movie"], r["source"], r["post_id"])) != float(r["value_m"])]
    return existing + added, added


def films_of(weekend_of, path=PREDICTION_LOG, aliases_path=ALIASES):
    try:
        with open(aliases_path) as fh:
            aliases = json.load(fh)
    except (OSError, ValueError):
        aliases = {}
    aliases = aliases.get(weekend_of) if isinstance(aliases.get(weekend_of), dict) else {}
    films = {}
    for row in load_existing(path):
        if row.get("weekend_of") == weekend_of and row.get("movie"):
            extra = aliases.get(row["movie"]) or []
            films[row["movie"]] = [extra] if isinstance(extra, str) else [a for a in extra if isinstance(a, str)]
    return films


def main(argv=None, now=None):
    argv = argv if argv is not None else sys.argv[1:]
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    weekend = argv[0] if argv else (now - timedelta(days=(now.weekday() - 4) % 7)).strftime("%Y-%m-%d")
    films = films_of(weekend)
    if not films:
        print(f"trade projections: no forecast films for {weekend}")
        return 0
    seen_at, rows = now.strftime("%Y-%m-%dT%H:%M:%SZ"), []
    for source, base in SOURCES.items():
        try:
            posts = fetch_posts(base, weekend)
            got = rows_from_posts(posts, source, weekend, films, seen_at)
            print(f"  {source}: {len(posts)} post(s), {len(got)} projection(s)")
            rows += got
        except Exception as exc:
            print(f"::warning::trade projections: {source} not read ({type(exc).__name__}: {exc})")
    merged, added = merge(load_existing(), rows)
    if added:
        with open(OUT_CSV, "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(merged)
    for r in added:
        print(f"  {r['movie']} ({r['day']}, {r['source']}): ${r['value_m']}M")
    print(f"trade projections: {len(added)} new for {weekend}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:          # advisory step: never fail the job
        print(f"::warning::trade projection fetch crashed ({type(exc).__name__}: {exc})")
        sys.exit(0)
