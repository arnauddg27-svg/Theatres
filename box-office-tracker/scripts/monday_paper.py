#!/usr/bin/env python3
"""Monday paper log: $1 PAPER bets made the moment The Numbers' Sunday figure
appears (owner request 2026-12-22). No real money, places no orders, and never
feeds a forecast.

Why: from 2026-09-25 to 12-13 the odds built from that figure plus our own
Sunday seat count beat the market's on 30 weekend markets (average error 0.137
v 0.202) for a few hours after our files first showed it. That is a lead, not
an edge: three films carry it and the range includes zero. Only bets logged
before the result can settle it, so THE RULE BELOW IS FROZEN. Changing any
constant starts a new RULE name; never edit rows already logged.

The rule, once per market, on Monday from 13:00 UTC:
  weekend estimate = Friday + Saturday + Sunday as The Numbers shows them
                     (an opening's Friday includes its Thursday previews)
  our number       = estimate x exp(COUNT_WEIGHT x gap), where gap compares the
                     estimate with the same weekend using our counted Sunday,
                     limited to +/- GAP_LIMIT
  spread           = SIGMA_EARLY before 15:00 UTC (the figure is then often
                     still the studio's estimate: later revisions 1.5% rms on
                     12 film-weekends), SIGMA after it (0.9% on 29)
  bet              = the one side with the largest edge over its real quote (ask
                     for YES, 1 - bid for NO), if at least MIN_EDGE and priced
                     MIN_COST to MAX_COST. No quote, no bet.
Not covered: 4- and 5-day markets, combined markets, films that opened before
Friday, and films without a Sunday seat count. They are logged as skipped.

Every market is logged, bet or not, in data/monday-paper.csv, and every bracket
with our odds, the odds without the seat count, and the quotes in
data/monday-paper-brackets.csv. Settled on Polymarket's own resolution.
Only this script writes the two files (pipeline phase=monday-paper).

    python3 scripts/monday_paper.py --until 18:30 --push    # Monday job
    python3 scripts/monday_paper.py --settle-only --push    # Tuesday job
    python3 scripts/monday_paper.py --report
"""
import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)
import log_polymarket_odds as O  # noqa: E402

BETS_CSV = os.path.join(ROOT, "data", "monday-paper.csv")
BRACKETS_CSV = os.path.join(ROOT, "data", "monday-paper-brackets.csv")
EVENT_URL = "https://gamma-api.polymarket.com/events"

RULE = "monday-1"
COUNT_WEIGHT = 0.25
GAP_LIMIT = 0.04
SIGMA_EARLY, SIGMA = 0.015, 0.0105
SIGMA_SWITCH_UTC_HOUR = 15
TAIL_WEIGHT, TAIL_WIDTH = 0.03, 4.0
MIN_EDGE, MIN_COST, MAX_COST = 0.05, 0.05, 0.95
START_UTC_HOUR = 13             # fetch_daily_actuals.PUBLICATION_HOUR_UTC, as tested
POLL_SECONDS = 600

FIELDS = ["rule", "decided_at", "weekend_of", "movie", "kind", "event_slug", "polls",
          "fri_sat_m", "sunday_reported_m", "sunday_counted_m", "estimate_m", "our_mid_m", "sigma",
          "status", "reason", "bracket", "side", "our_prob", "cost", "edge", "fee_rate",
          "final_m", "pnl", "settled_at"]
BRACKET_FIELDS = ["rule", "decided_at", "weekend_of", "movie", "event_slug", "market_id", "bracket",
                  "our_prob", "prob_without_count", "yes_price", "best_bid", "best_ask", "won"]


def stamp(now):
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def last_friday(now):
    return (now - timedelta(days=(now.weekday() - 4) % 7)).strftime("%Y-%m-%d")


def read(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def write(path, fields, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows({k: r.get(k, "") for k in fields} for r in rows)
    os.replace(tmp, path)


# ---------------------------------------------------------------- the rule

def market_kind(title):
    """'opening', 'holdover', or None for a market the rule does not cover."""
    text = (title or "").lower()
    if O.holdover_week(title):
        return "holdover"
    if "opening weekend" not in text or "box office" not in text:
        return None
    if "combined" in text or re.search(r"\b\d\s*-?\s*day\b", text):
        return None
    return "opening"


def estimate_total(days, kind):
    """The 3-day weekend: previews are split out of an opening's Friday."""
    return sum(days[d] for d in ("Friday", "Saturday", "Sunday")) + (
        days.get("Thursday", 0.0) if kind == "opening" else 0.0)


def our_number(estimate, sunday_reported, sunday_counted):
    gap = math.log((estimate - sunday_reported + sunday_counted) / estimate)
    return estimate * math.exp(COUNT_WEIGHT * max(-GAP_LIMIT, min(GAP_LIMIT, gap)))


def sigma_at(now):
    return SIGMA_EARLY if now.hour < SIGMA_SWITCH_UTC_HOUR else SIGMA


def _cdf(x, mid, sigma):
    if x is None or x <= 0:
        return 0.0
    z = math.log(x / mid) / sigma
    norm = lambda v: 0.5 * (1 + math.erf(v / math.sqrt(2)))
    return (1 - TAIL_WEIGHT) * norm(z) + TAIL_WEIGHT * norm(z / TAIL_WIDTH)


def probability(label, mid, sigma):
    """Chance that the weekend lands in this bracket. Each bracket stands on
    its own, so overlapping "$40M+ / $45M+" questions are read correctly."""
    rng = O.bracket_range(label)
    if rng is None:
        return None
    lo, hi = rng
    return (1.0 if hi is None else _cdf(hi, mid, sigma)) - _cdf(lo, mid, sigma)


def _quote(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 1 else None


def best_bet(markets, mid, sigma):
    """(edge, market, side, our probability, cost) of the best allowed bet."""
    best = None
    for m in markets:
        p = probability(m.get("groupItemTitle") or m.get("question"), mid, sigma)
        if p is None or m.get("closed"):
            continue
        ask, bid = _quote(m.get("bestAsk")), _quote(m.get("bestBid"))
        for side, ours, cost in (("YES", p, ask), ("NO", 1 - p, None if bid is None else 1 - bid)):
            if cost is None or not MIN_COST <= cost <= MAX_COST or ours - cost < MIN_EDGE:
                continue
            if best is None or ours - cost > best[0]:
                best = (ours - cost, m, side, ours, cost)
    return best


def profit(cost, won, fee_rate):
    """P&L of a $1 stake; the taker fee is rate x price x (1 - price) a share."""
    return (1.0 / cost - 1.0 if won else -1.0) - fee_rate * (1.0 - cost)


# ------------------------------------------------------------- the inputs

def fetch_days(movie, weekend_of):
    import fetch_daily_actuals
    return fetch_daily_actuals.fetch_split_opening_days(movie, weekend_of)


class SeatCounts:
    """Our national Sunday per film, from the chains' counted seats and the
    shares of earlier weekends only (the calculation the study used)."""

    def __init__(self, weekend_of):
        import chain_census as CC
        import chain_forecast as CF
        self.CC, self.CF, self.weekend = CC, CF, weekend_of
        self.data = CC.dollars_for(weekend_of)
        self.shares = CC.shares_for(weekend_of)
        self.library = CF.load_library()
        self.metadata = CC.P.load_movie_metadata()

    def sunday(self, movie, days):
        reported = {d: g for d, g in days.items() if d != "Sunday"}
        cells = self.CF.cells_for_movie(movie, self.weekend, self.data)
        if not self.shares or "Sunday" not in cells:
            return None
        meta = self.CC.P.movie_mapping_get(self.metadata, movie, None)
        ratios = self.CF.shape_ratios(self.weekend, self.library, getattr(meta, "audience_type", None))
        fc = self.CF.weekend_forecast(reported, cells, self.shares, ratios)
        value = ((fc or {}).get("days") or {}).get("Sunday", {}).get("value_m")
        return float(value) if value else None


def weekend_events(weekend_of, now):
    """[(event, kind, movie)] of last weekend's live box office markets."""
    out = []
    for ev in O.fetch_events():
        title = str(ev.get("title") or "")
        if ev.get("closed") or "box office" not in title.lower() or O.event_weekend(ev, now) != weekend_of:
            continue
        movie = O.movie_name(title)
        if movie:
            out.append((ev, market_kind(title), O.canonical_movie(movie, weekend_of)))
    return out


# ------------------------------------------------------------ one decision

def decide(ev, kind, movie, weekend_of, days, counted, now, polls):
    """(log row, bracket rows) for one market whose Sunday has been reported."""
    row = {"rule": RULE, "decided_at": stamp(now), "weekend_of": weekend_of, "movie": movie,
           "kind": kind or "", "event_slug": ev.get("slug", ""), "polls": polls}
    if kind is None:
        return dict(row, status="skipped", reason="not a 3-day single-film market"), []
    if kind == "opening" and getattr(days, "non_preview_thursday", False):
        return dict(row, status="skipped", reason="opened before Friday"), []
    estimate, sunday = estimate_total(days, kind), days["Sunday"]
    row.update(fri_sat_m=round(estimate - sunday, 3), sunday_reported_m=round(sunday, 3),
               estimate_m=round(estimate, 3))
    if not counted:
        return dict(row, status="skipped", reason="no Sunday seat count"), []
    mid, sigma = our_number(estimate, sunday, counted), sigma_at(now)
    row.update(sunday_counted_m=round(counted, 3), our_mid_m=round(mid, 3), sigma=sigma)
    markets = ev.get("markets") or []
    brackets = []
    for m in markets:
        label = m.get("groupItemTitle") or m.get("question", "")
        p = probability(label, mid, sigma)
        if p is None or m.get("closed"):
            continue
        prices = json.loads(m.get("outcomePrices") or "[]")
        brackets.append({"rule": RULE, "decided_at": stamp(now), "weekend_of": weekend_of, "movie": movie,
                         "event_slug": ev.get("slug", ""), "market_id": str(m.get("id", "")), "bracket": label,
                         "our_prob": f"{p:.4f}",
                         "prob_without_count": f"{probability(label, estimate, sigma):.4f}",
                         "yes_price": prices[0] if prices else "", "best_bid": m.get("bestBid", ""),
                         "best_ask": m.get("bestAsk", ""), "won": ""})
    if not brackets:
        return dict(row, status="skipped", reason="market already closed"), []
    best = best_bet(markets, mid, sigma)
    if best is None:
        return dict(row, status="no-bet", reason=f"no edge of {MIN_EDGE:.0%} at a real quote"), brackets
    edge, m, side, ours, cost = best
    fee = (m.get("feeSchedule") or {}).get("rate") or 0
    return dict(row, status="open", bracket=m.get("groupItemTitle") or m.get("question", ""), side=side,
                our_prob=f"{ours:.4f}", cost=f"{cost:.4f}", edge=f"{edge:.4f}", fee_rate=fee), brackets


# -------------------------------------------------------------- settlement

def fetch_event(slug):
    data = O._get(EVENT_URL, {"slug": slug})
    return data[0] if isinstance(data, list) and data else {}


def outcome(market):
    """True / False once Polymarket has resolved the question, else None."""
    if not market.get("closed"):
        return None
    try:
        yes = float(json.loads(market.get("outcomePrices") or "[]")[0])
    except (ValueError, IndexError, TypeError):
        return None
    return True if yes >= 0.99 else False if yes <= 0.01 else None


def settle(bets, brackets, now, get_event=fetch_event, get_days=fetch_days):
    """Fill in resolved results. Returns how many rows changed."""
    waiting = {b["event_slug"] for b in brackets if b.get("won") in ("", None)}
    waiting |= {b["event_slug"] for b in bets if b.get("status") == "open"}
    changed = 0
    for slug in sorted(waiting):
        try:
            markets = {str(m.get("id")): outcome(m) for m in get_event(slug).get("markets") or []}
        except Exception as e:
            print(f"  settlement of {slug} not read: {type(e).__name__}")
            continue
        for b in brackets:
            result = markets.get(b["market_id"])
            if b["event_slug"] == slug and b.get("won") in ("", None) and result is not None:
                b["won"] = int(result)
                changed += 1
        results = {b["bracket"]: b["won"] for b in brackets if b["event_slug"] == slug and b["won"] not in ("", None)}
        for b in bets:
            if b["event_slug"] != slug or b.get("status") != "open" or b["bracket"] not in results:
                continue
            won = bool(int(results[b["bracket"]])) == (b["side"] == "YES")
            b.update(status="won" if won else "lost", settled_at=stamp(now),
                     pnl=f"{profit(float(b['cost']), won, float(b.get('fee_rate') or 0)):.4f}")
            try:
                b["final_m"] = round(estimate_total(get_days(b["movie"], b["weekend_of"]), b["kind"]), 3)
            except Exception:
                pass                    # information only; the market decides the bet
            changed += 1
    return changed


def report(bets, brackets):
    done = [b for b in bets if b.get("status") in ("won", "lost")]
    lines = [f"Monday paper log ({RULE}): {len(bets)} markets seen, {sum(b.get('status') == 'open' for b in bets)} "
             f"bets open, {len(done)} settled, {sum(b['status'] == 'won' for b in done)} won, "
             f"P&L ${sum(float(b['pnl']) for b in done):+.2f} on $1 bets (paper)"]
    # Each question on its own: average squared error of the odds, which also
    # reads overlapping brackets correctly.
    rows = [(int(b["won"]), float(b["our_prob"]), float(b["prob_without_count"]), float(b["yes_price"]))
            for b in brackets if b.get("won") not in ("", None) and b.get("yes_price") not in ("", None)]
    if rows:
        err = [sum((r[i] - r[0]) ** 2 for r in rows) / len(rows) for i in (1, 2, 3)]
        lines.append(f"  odds error over {len(rows)} settled brackets (lower is better): ours {err[0]:.4f}, "
                     f"without the seat count {err[1]:.4f}, market {err[2]:.4f}")
    return "\n".join(lines)


# ---------------------------------------------------------------- the job

def push(message):
    """Commit the two files on top of the latest main (they have one writer)."""
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, text=True,
                         capture_output=True, check=True).stdout.strip()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=github-actions[bot]", "-c",
                                     "user.email=github-actions[bot]@users.noreply.github.com", *a],
                                    cwd=top, text=True, capture_output=True)
    files = [p for p in (BETS_CSV, BRACKETS_CSV) if os.path.exists(p)]
    with tempfile.TemporaryDirectory() as tmp:
        for p in files:
            shutil.copy(p, tmp)
        for attempt in range(1, 6):
            if git("fetch", "-q", "origin", "main").returncode == 0 and \
                    git("reset", "-q", "--hard", "origin/main").returncode == 0:
                for p in files:
                    shutil.copy(os.path.join(tmp, os.path.basename(p)), p)
                git("add", "--", *files)
                if git("diff", "--staged", "--quiet").returncode == 0:
                    return True
                git("commit", "-q", "-m", message)
                if git("push", "-q", "origin", "HEAD:main").returncode == 0:
                    print("  pushed")
                    return True
            time.sleep(attempt * 5)
        for p in files:                 # keep the rows for the next attempt
            shutil.copy(os.path.join(tmp, os.path.basename(p)), p)
    print("::error::Monday paper log not pushed")
    return False


def watch(until, now_fn, sleep, do_push, save=True):
    """Poll until every market of last weekend is decided or `until`."""
    bets, brackets = read(BETS_CSV), read(BRACKETS_CSV)
    weekend = last_friday(now_fn())
    done = {b["event_slug"] for b in bets if b["weekend_of"] == weekend and b.get("rule") == RULE}
    counts, polls, ok = None, 0, True
    while True:
        now = now_fn()
        if now.hour >= START_UTC_HOUR:
            polls += 1
            try:
                events = [e for e in weekend_events(weekend, now) if e[0].get("slug") not in done]
            except Exception as e:
                print(f"  market list not read ({type(e).__name__}); trying again")
                events = None
            if events == []:
                print(f"{stamp(now)} every market of {weekend} is decided")
                break
            fresh = 0
            days_by_movie = {}
            for ev, kind, movie in events or []:
                if movie not in days_by_movie:
                    try:
                        days_by_movie[movie] = fetch_days(movie, weekend) if kind else None
                    except Exception as e:
                        print(f"  {movie}: grosses not read ({type(e).__name__})")
                        days_by_movie[movie] = {}
                days = days_by_movie[movie]
                if kind and not {"Friday", "Saturday", "Sunday"} <= set(days or {}):
                    continue
                if kind and counts is None:
                    counts = SeatCounts(weekend)
                counted = counts.sunday(movie, days) if kind else None
                row, bracket_rows = decide(ev, kind, movie, weekend, days, counted, now, polls)
                bets.append(row)
                brackets.extend(bracket_rows)
                done.add(ev.get("slug"))
                fresh += 1
                print(f"{stamp(now)} {movie} [{row['kind'] or 'other'}] {row['status']} "
                      f"{row.get('side', '')} {row.get('bracket', '')} cost {row.get('cost', '-')} "
                      f"ours {row.get('our_prob', '-')} | reported {row.get('estimate_m', '-')} "
                      f"our number {row.get('our_mid_m', '-')} {row.get('reason', '')}")
            if fresh and save:
                write(BETS_CSV, FIELDS, bets)
                write(BRACKETS_CSV, BRACKET_FIELDS, brackets)
                if do_push:
                    ok = push(f"data: monday paper log ({weekend})")
            if not fresh:
                print(f"{stamp(now)} poll {polls}: waiting for Sunday figures")
        if now_fn() + timedelta(seconds=POLL_SECONDS) > until:
            print(f"{stamp(now_fn())} stopping; undecided markets of {weekend} get no bet")
            break
        sleep(POLL_SECONDS)
    return bets, brackets, ok


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", default="18:30", help="stop polling at HH:MM UTC today")
    ap.add_argument("--settle-only", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--push", action="store_true")
    a = ap.parse_args(argv)
    if a.report:
        print(report(read(BETS_CSV), read(BRACKETS_CSV)))
        return 0
    now = datetime.now(timezone.utc)
    bets, brackets = read(BETS_CSV), read(BRACKETS_CSV)
    ok = True
    if settle(bets, brackets, now):
        write(BETS_CSV, FIELDS, bets)
        write(BRACKETS_CSV, BRACKET_FIELDS, brackets)
        if a.push:
            ok = push("data: monday paper log (settled)")
    if not a.settle_only:
        if now.weekday() != 0:
            print("Not Monday (UTC): the rule only bets on Mondays.")
        else:
            hour, minute = map(int, a.until.split(":"))
            until = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            bets, brackets, pushed = watch(until, lambda: datetime.now(timezone.utc), time.sleep, a.push)
            ok = ok and pushed
    print(report(bets, brackets))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
