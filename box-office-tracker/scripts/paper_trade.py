#!/usr/bin/env python3
"""Paper-trade our forecasts against Polymarket and keep score.

For every live forecast that has an odds snapshot beside it (prediction-log
poly_* columns + data/polymarket-odds-log.csv), price each bracket of the
film's main market with bracket_model (lognormal around the headline, fitted
on graded weekends BEFORE this one, excluding the film) and compare with the
market:

    YES on a bracket when our probability - ask  >= EDGE (0.10)
    NO  on a bracket when (1 - our prob) - (1 - bid) >= EDGE

Entry cost is the ask/bid when the snapshot has them, else the mid price
(backfilled snapshots). One $1 bet per (weekend, film, market, bracket, side,
forecast stage) at the first qualifying forecast of that stage; stages are
re-priced independently because the information set changes. Costs below
0.15 (long shots: 1 of 50 won in the 2026-12-21 replay) or above 0.90 (nothing
left to earn) are skipped.

Settlement: the bracket containing calibration.json's actual_total (The
Numbers final 3-day, previews folded in - what the markets resolve on).
Until calibrate grades the weekend, the latest The Numbers dailies in
daily-actual-overrides.csv give a PROVISIONAL outcome, reported separately.
Fees are not modelled (PAPER_TRADE_FEE_BPS, default 0).

Writes data/paper-trades.csv (upsert by bet id), rewrites
data/bracket-probabilities.csv (our probability for every bracket at every
priced forecast, beside the market price) and prints a scorecard.
Runs in finalize after log_polymarket_odds.py; advisory (always exits 0).

    python3 scripts/paper_trade.py            # place + settle + report
    python3 scripts/paper_trade.py --report   # report only
"""
import argparse
import csv
import math
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bracket_model as B  # noqa: E402
from actuals_quality import REGULAR_THURSDAY_NOTE  # noqa: E402
from log_polymarket_odds import ODDS_LOG, PREDICTION_LOG, bracket_range  # noqa: E402

DATA_DIR = B.DATA_DIR
TRADES_CSV = os.path.join(DATA_DIR, "paper-trades.csv")
PROBS_CSV = os.path.join(DATA_DIR, "bracket-probabilities.csv")
PROB_FIELDS = ["logged_at", "weekend_of", "movie", "forecast_stage", "headline_mid_m", "event_slug",
               "bracket", "our_prob", "market_price", "edge_yes", "fit_n", "fit_sigma", "fit_bias"]
OVERRIDES_CSV = os.path.join(DATA_DIR, "daily-actual-overrides.csv")
EDGE = float(os.environ.get("PAPER_TRADE_EDGE") or 0.10)
# 2026-12-21: floor raised from 0.03. Six-month replay of today's model (44
# openings, 120 $1 bets, first-of-day prices plus half the spread): bets at 15c
# or less won 1 of 50 and lost $40, the dearer ones made $2. A floor chosen on
# other weekends only took -$38 to -$17, on earlier weekends only -$18 to -$1.
# It avoids losses; it is not evidence of an edge. Shrinking our odds to the
# bet record and widening the error band were both worse. Bets already logged
# stay in the log.
MIN_COST = float(os.environ.get("PAPER_TRADE_MIN_COST") or 0.15)
MAX_COST = 0.90
FEE_BPS = float(os.environ.get("PAPER_TRADE_FEE_BPS") or 0)
STAKE = 1.0
FIELDS = ["bet_id", "placed_at", "weekend_of", "movie", "event_slug", "bracket", "side",
          "forecast_stage", "headline_mid_m", "our_prob", "market_price", "cost", "entry_basis",
          "edge", "kelly_frac", "fit_n", "fit_sigma", "status", "actual_m", "outcome_bracket",
          "pnl", "settled_at"]
STAGES = ["presales", "after-previews", "after-friday", "after-saturday", "after-sunday", "complete"]


def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def load_snapshots(path=ODDS_LOG):
    """{(weekend, movie_key, logged_at, slug): [row, ...]}"""
    snaps = defaultdict(list)
    if not os.path.exists(path):
        return snaps
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            snaps[(r["weekend_of"], B.movie_key(r["movie"]), r["logged_at"], r["event_slug"])].append(r)
    return snaps


def load_trades(path=TRADES_CSV):
    if not os.path.exists(path):
        return {}
    with open(path, newline="") as f:
        return {r["bet_id"]: r for r in csv.DictReader(f)}


def save_trades(trades, path=TRADES_CSV):
    rows = sorted(trades.values(), key=lambda r: (r["placed_at"], r["movie"], r["bracket"], r["side"]))
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    os.replace(tmp, path)


def parsed_brackets(snapshot_rows):
    out = []
    for r in snapshot_rows:
        rng = bracket_range(r["bracket"])
        if rng is None:
            continue
        out.append((r["bracket"], rng[0], rng[1], r))
    out.sort(key=lambda b: b[1] if b[1] is not None else -1.0)
    return out


# Owner direction 2026-12-05 ("the model should be confident"), replayed on the
# 10 openings with logged brackets (09-25..11-20, chain model at each moment):
# * Once Friday's gross is reported, the chain model's own range sets the error
#   width instead of the old AMC-era headlines' record (after-friday 0.21 ->
#   0.11, after-saturday ~0.09 -> 0.05). Log loss on the bracket that hit:
#   Saturday pm 0.905 -> 0.898, Sunday am 0.648 -> 0.365, Sunday pm 0.488 ->
#   0.449 (market 0.70 / 0.64 / 0.65); paper P&L unchanged (42 bets, +$22.6 vs
#   +$23.2).
# * Before that the wide error stays: with the model's own range the log loss
#   got worse (Friday pm 1.46 -> 1.67, market 0.78). The forecast misses by
#   30-50% on about half the films at that point.
# * At no stage is a NO bet placed on the bracket the forecast itself sits in.
#   Before Friday's gross those bets lost 4 of 4.
OWN_RANGE_STAGES = ("after-friday", "after-saturday", "after-sunday")
OWN_RANGE_SOURCE = "chain-evidence"
Z80 = 1.2816                 # the headline range is the 80% band
MIN_OWN_SIGMA = 0.03


def own_sigma(pred_row):
    """The log-sd the chain model states for this headline, from its own
    range; None for any other source, an earlier stage, or no range."""
    if (pred_row.get("forecast_stage") or "") not in OWN_RANGE_STAGES:
        return None
    if not (pred_row.get("source") or "").strip().startswith(OWN_RANGE_SOURCE):
        return None
    mid, high = _f(pred_row.get("headline_mid_m"), 0) or 0, _f(pred_row.get("headline_high_m"), 0) or 0
    if mid <= 0 or high <= mid:
        return None
    return max(math.log(high / mid) / Z80, MIN_OWN_SIGMA)


def candidate_bets(pred_row, snapshot_rows, fit):
    """Qualifying (side, bracket row, our_prob, market_price, cost, basis, edge)."""
    mid = _f(pred_row.get("headline_mid_m"), 0) or 0
    bias, sigma, n = fit
    brackets = parsed_brackets(snapshot_rows)
    probs = B.bracket_probabilities(mid, [(b, lo, hi) for b, lo, hi, _ in brackets], bias, sigma)
    out = []
    for label, lo, hi, r in brackets:
        p = probs.get(label)
        price = _f(r.get("yes_price"))
        if p is None or price is None:
            continue
        ask, bid = _f(r.get("best_ask")), _f(r.get("best_bid"))
        # A bet needs a real quote to be filled at: the ask to buy YES, the bid
        # to buy NO. Without one the logged price is a placeholder (the 19 bets
        # entered at "mid" up to 2026-11-28 are void: void_unquoted).
        yes_cost, yes_basis = (ask, "ask") if ask else (None, None)
        no_cost, no_basis = ((1 - bid), "bid") if bid else (None, None)
        holds_forecast = (lo is None or mid >= lo) and (hi is None or mid < hi)
        for side, our_p, cost, basis in (("YES", p, yes_cost, yes_basis), ("NO", 1 - p, no_cost, no_basis)):
            if cost is None:
                continue
            if side == "NO" and holds_forecast:
                continue          # never against the bracket the forecast sits in
            edge = our_p - cost
            if edge >= EDGE and MIN_COST <= cost <= MAX_COST:
                out.append((side, label, r, our_p, price, cost, basis, edge))
    return out


def kelly(p, cost):
    b = 1.0 / cost - 1.0
    return max(0.0, (p * b - (1 - p)) / b) if b > 0 else 0.0


def place_bets(pred_path=PREDICTION_LOG, odds_path=ODDS_LOG, trades=None, ratios=None, row_ratios=None,
               off_window=None):
    trades = {} if trades is None else trades
    off_window = off_window_films(pred_path) if off_window is None else off_window
    snaps = load_snapshots(odds_path)
    # 2026-11-10: sigma from every graded headline of the stage and source path
    # (bracket_model.fit_headline), not the last headline per stage — the bet
    # goes on the FIRST headline with an edge and the last-row sigma rated 19
    # bets at 95-100% that won 68% of the time. `ratios` (the last-row table)
    # is still honoured when a caller passes one, or with BRACKET_ROW_FIT_MODE=off.
    use_rows = B.ROW_FIT_MODE == "on" and ratios is None
    if use_rows:
        row_ratios = B.graded_row_ratios() if row_ratios is None else row_ratios
    else:
        ratios = B.graded_log_ratios() if ratios is None else ratios
    if not os.path.exists(pred_path):
        return trades, []
    with open(pred_path, newline="") as f:
        rows = sorted(csv.DictReader(f), key=lambda r: r.get("logged_at", ""))
    fits, new, prob_rows = {}, [], []
    for r in rows:
        if not r.get("poly_logged_at") or not r.get("poly_event"):
            continue
        if (r.get("source") or "").strip().startswith("chain-presales"):      # also "chain-presales-est"
            # The pre-release fallback while AMC is unreadable. It keeps the
            # row alive and carries no weight in the combined forecast; its
            # error band is not the graded sources' (a $83M row was about to
            # bet NO on 105m+ at a claimed 71% - the film did $119M).
            continue
        if (r.get("market_window_compatible") or "").strip() == "0":
            # The headline is Thursday-Sunday and this market settles on other
            # dates (5-day holiday frame): no comparable number, no bet.
            # 2026-11-27: ten bets were placed on the 5-day Thanksgiving
            # markets from a Thursday-Sunday headline before this gate.
            continue
        key = (r["weekend_of"], B.movie_key(r["movie"]), r["poly_logged_at"], r["poly_event"])
        if (key[0], key[1]) in off_window:
            continue          # the headline does not cover this market's window
        snapshot = snaps.get(key)
        stage = r.get("forecast_stage") or ""
        if not snapshot or stage not in STAGES:
            continue
        fk = (stage, (r.get("source") or "") if use_rows else "", r["weekend_of"], key[1])
        if fk not in fits:
            fits[fk] = (B.fit_headline(stage, r.get("source"), r["weekend_of"], r["movie"], rows=row_ratios)
                        if use_rows else B.fit_stage(stage, r["weekend_of"], r["movie"], ratios=ratios))
        bias, sigma, n = fits[fk]
        if n < B.MIN_FIT_N:
            continue
        stated = own_sigma(r)
        fit = (0.0, stated, n) if stated else fits[fk]
        bias, sigma, n = fit
        prob_rows.extend(probability_rows(r, snapshot, fit))
        for side, label, srow, p, price, cost, basis, edge in candidate_bets(r, snapshot, fit):
            bet_id = "|".join((r["weekend_of"], key[1], r["poly_event"], label, side, stage))
            if bet_id in trades:
                continue
            trades[bet_id] = {
                "bet_id": bet_id, "placed_at": r["logged_at"], "weekend_of": r["weekend_of"],
                "movie": r["movie"], "event_slug": r["poly_event"], "bracket": label, "side": side,
                "forecast_stage": stage, "headline_mid_m": r.get("headline_mid_m", ""),
                "our_prob": f"{p:.4f}", "market_price": f"{price:.4f}", "cost": f"{cost:.4f}",
                "entry_basis": basis, "edge": f"{edge:.4f}", "kelly_frac": f"{kelly(p, cost):.4f}",
                "fit_n": n, "fit_sigma": f"{sigma:.3f}", "status": "open", "actual_m": "",
                "outcome_bracket": "", "pnl": "", "settled_at": "",
            }
            new.append(trades[bet_id])
    return trades, new, prob_rows


def probability_rows(pred_row, snapshot_rows, fit):
    mid = _f(pred_row.get("headline_mid_m"), 0) or 0
    bias, sigma, n = fit
    brackets = parsed_brackets(snapshot_rows)
    probs = B.bracket_probabilities(mid, [(b, lo, hi) for b, lo, hi, _ in brackets], bias, sigma)
    out = []
    for label, lo, hi, r in brackets:
        p, price = probs.get(label), _f(r.get("yes_price"))
        if p is None:
            continue
        out.append({"logged_at": pred_row["logged_at"], "weekend_of": pred_row["weekend_of"],
                    "movie": pred_row["movie"], "forecast_stage": pred_row.get("forecast_stage", ""),
                    "headline_mid_m": pred_row.get("headline_mid_m", ""), "event_slug": pred_row["poly_event"],
                    "bracket": label, "our_prob": f"{p:.4f}",
                    "market_price": f"{price:.4f}" if price is not None else "",
                    "edge_yes": f"{p - price:+.4f}" if price is not None else "",
                    "fit_n": n, "fit_sigma": f"{sigma:.3f}", "fit_bias": f"{bias:+.3f}"})
    return out


def save_probabilities(rows, path=PROBS_CSV):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PROB_FIELDS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def final_actuals(cal_path=B.CALIBRATION_JSON):
    out = {}
    try:
        with open(cal_path) as f:
            for e in json.load(f).get("history", []) or []:
                if e.get("actual_total") and e.get("weekend_of") and e.get("movie"):
                    out[(e["weekend_of"], B.movie_key(e["movie"]))] = float(e["actual_total"])
    except (OSError, ValueError):
        pass
    return out


def provisional_actuals(path=OVERRIDES_CSV):
    """Latest The Numbers daily per (weekend, film, day); a total only when
    Friday, Saturday and Sunday are all present (Thursday added when split)."""
    latest, regular = {}, set()
    try:
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                g = _f(r.get("gross_m"))
                if g is None or (r.get("status") or "reported") != "reported":
                    continue
                k = (r["weekend_of"], B.movie_key(r["movie_title"]), r["day_of_week"])
                if r["day_of_week"] == "Thursday" and REGULAR_THURSDAY_NOTE in (r.get("notes") or ""):
                    regular.add(k[:2])
                if r.get("as_of_date", "") >= latest.get(k, ("", 0))[0]:
                    latest[k] = (r.get("as_of_date", ""), g)
    except OSError:
        return {}
    days = defaultdict(dict)
    for (w, mk, d), (_, g) in latest.items():
        days[(w, mk)][d] = g
    # A ranked (regular) Thursday is a full day before the 3-day opening.
    return {k: sum(g for d, g in v.items() if not (d == "Thursday" and k in regular))
            for k, v in days.items() if {"Friday", "Saturday", "Sunday"} <= set(v)}


def off_window_films(pred_path=PREDICTION_LOG, cal_path=B.CALIBRATION_JSON):
    """{(weekend, movie_key)} whose headline did not cover the market's window.

    The headline is a Thursday-Sunday subtotal. It is not a forecast of a 4- or
    5-day market (prediction-log market_window_compatible = 0), nor of a 3-day
    market when the film opened before Friday and Thursday was a full day
    (calibration non_preview_thursday). Ramayana (2026-11-06) drew 12 bets on a
    $12M headline against an $8.94M Friday-Sunday market, and they were scored
    +$37.5 against the 4-day actual; the 2026-11-27 Wednesday openers drew 6
    more on 5-day markets. Such forecasts place no bet and earlier ones are void."""
    out = set()
    try:
        with open(pred_path, newline="") as f:
            for r in csv.DictReader(f):
                if (r.get("market_window_compatible") or "").strip() == "0":
                    out.add((r.get("weekend_of"), B.movie_key(r.get("movie"))))
    except OSError:
        pass
    try:
        with open(cal_path) as f:
            for e in json.load(f).get("history", []) or []:
                if e.get("non_preview_thursday") and e.get("weekend_of") and e.get("movie"):
                    out.add((e["weekend_of"], B.movie_key(e["movie"])))
    except (OSError, ValueError):
        pass
    return out


def void_off_window(trades, off_window, now=None):
    """Mark every bet of an off-window film void (no P&L). Returns the count."""
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = 0
    for t in trades.values():
        if t.get("status") == "void" or (t["weekend_of"], B.movie_key(t["movie"])) not in off_window:
            continue
        t.update({"status": "void", "actual_m": "", "outcome_bracket": "", "pnl": "0.0000",
                  "settled_at": now})
        changed += 1
    return changed


def void_unquoted(trades, now=None):
    """Void every bet entered at "mid": no ask (for YES) or bid (for NO) was
    on the book, so nobody would have filled it. Returns the count."""
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = 0
    for t in trades.values():
        if t.get("status") != "void" and (t.get("entry_basis") or "") == "mid":
            t.update({"status": "void", "actual_m": "", "outcome_bracket": "", "pnl": "0.0000",
                      "settled_at": now})
            changed += 1
    return changed


def reopen_wrongly_voided(trades, off_window):
    """Reopen a void bet that neither rule voids any more: entered at a real
    quote, on a film that is no longer off-window. I Play Rocky's nine bets
    were voided when a $0.02M Thursday was read as its opening day; once
    calibration drops that flag they settle like any other. Returns the count."""
    changed = 0
    for t in trades.values():
        if (t.get("status") == "void" and (t.get("entry_basis") or "") in ("ask", "bid")
                and (t["weekend_of"], B.movie_key(t["movie"])) not in off_window):
            t.update({"status": "open", "actual_m": "", "outcome_bracket": "", "pnl": "", "settled_at": ""})
            changed += 1
    return changed


def outcome_bracket(actual, event_brackets):
    for label in event_brackets:
        rng = bracket_range(label)
        if rng and (rng[0] is None or actual >= rng[0]) and (rng[1] is None or actual < rng[1]):
            return label
    return None


def pnl(side, cost, won):
    fee = FEE_BPS / 10000.0
    if not won:
        return -STAKE
    return STAKE * (1.0 / cost - 1.0) * (1 - fee)


# A film the small-film gate dropped never reaches calibration.json, so its
# bets had no final actual and stayed "provisional" for good (Klara and the
# Sun, 2026-10-23: two bets still open on 2026-11-12). The Numbers dailies
# stop being revised within days: past this age they are the final actual.
PROVISIONAL_FINAL_DAYS = 10


def _dailies_final(weekend_of, now):
    try:
        friday = datetime.strptime(weekend_of, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        at = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return (at - friday).days >= PROVISIONAL_FINAL_DAYS


def settle(trades, snaps=None, finals=None, provisionals=None, now=None):
    snaps = load_snapshots() if snaps is None else snaps
    finals = final_actuals() if finals is None else finals
    provisionals = provisional_actuals() if provisionals is None else provisionals
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    labels = defaultdict(set)
    for (w, mk, _, slug), rows in snaps.items():
        labels[(w, mk, slug)].update(r["bracket"] for r in rows)
    changed = 0
    for t in trades.values():
        if t.get("status") == "void":
            continue
        k = (t["weekend_of"], B.movie_key(t["movie"]))
        was_settled = t.get("status") == "settled"
        if was_settled and k not in finals:
            continue
        actual, status = (finals.get(k), "settled") if k in finals else (provisionals.get(k), "provisional")
        if actual is None:
            continue
        if status == "provisional" and _dailies_final(k[0], now):
            status = "settled"
        ob = outcome_bracket(actual, labels.get((k[0], k[1], t["event_slug"]), ()))
        if ob is None:
            continue
        won = (ob == t["bracket"]) == (t["side"] == "YES")
        # A settled bet is re-scored when calibrate revises the final actual
        # (reverify_recent_actuals): Primetime's $19.2M would have paid the
        # 19m+ bracket, the market resolved 16-19m on $18.83M. The original
        # settlement time is kept unless the outcome itself moved.
        keep_time = was_settled and ob == t.get("outcome_bracket") and t.get("settled_at")
        new = {"status": status, "actual_m": f"{actual:.2f}", "outcome_bracket": ob,
               "pnl": f"{pnl(t['side'], float(t['cost']), won):.4f}",
               "settled_at": (t["settled_at"] if keep_time else now) if status == "settled" else ""}
        if any(t.get(f) != v for f, v in new.items()):
            t.update(new)
            changed += 1
    return changed


def market_scorecard(prob_rows, snaps=None, finals=None, provisionals=None):
    """Lines comparing our bracket probabilities with the market's on graded
    films: mean log loss per listed bracket, by stage. Added 2026-11-10: on the
    first two weekends with odds (7 films) the market out-scored the model
    before Saturday (0.19-0.25 vs 0.37-0.43) and matched it after (0.26 vs
    0.27), which is also where the paper P&L sits. The table makes that
    visible as weekends accumulate; it changes no bet."""
    import math
    snaps = load_snapshots() if snaps is None else snaps
    finals = final_actuals() if finals is None else finals
    provisionals = provisional_actuals() if provisionals is None else provisionals
    labels = defaultdict(set)
    for (w, mk, _, slug), rows in snaps.items():
        labels[(w, mk, slug)].update(r["bracket"] for r in rows)
    by_snapshot = defaultdict(list)
    for r in prob_rows or []:
        if r.get("market_price") in ("", None):
            continue
        by_snapshot[(r["weekend_of"], B.movie_key(r["movie"]), r["event_slug"],
                     r["forecast_stage"], r["logged_at"])].append(r)

    def loss(p, y):
        q = min(max(p, 1e-4), 1 - 1e-4)
        return -(y * math.log(q) + (1 - y) * math.log(1 - q))

    ours, market, films = defaultdict(list), defaultdict(list), defaultdict(set)
    for (w, mk, slug, stage, _), rows in by_snapshot.items():
        actual = finals.get((w, mk), provisionals.get((w, mk)))
        won = outcome_bracket(actual, labels.get((w, mk, slug), ())) if actual is not None else None
        total = sum(float(r["market_price"]) for r in rows)
        if won is None or total <= 0:
            continue
        films[stage].add((w, mk))
        for r in rows:
            y = 1.0 if r["bracket"] == won else 0.0
            ours[stage].append(loss(float(r["our_prob"]), y))
            market[stage].append(loss(float(r["market_price"]) / total, y))
    if not ours:
        return []
    lines = ["\nModel vs market, bracket log loss on graded films (lower is better):",
             f"  {'stage':15} {'films':>5} {'ours':>7} {'market':>7}"]
    for stage in STAGES:
        if ours.get(stage):
            o, m = sum(ours[stage]) / len(ours[stage]), sum(market[stage]) / len(market[stage])
            lines.append(f"  {stage:15} {len(films[stage]):5d} {o:7.3f} {m:7.3f}  {'model ahead' if o < m else 'market ahead'}")
    return lines


def report(trades, new=()):
    lines = []
    if new:
        lines.append(f"Paper trades: {len(new)} new bet(s) this run: " + ", ".join(
            f"{t['movie']} {t['side']} {t['bracket']} @{float(t['cost']):.2f} (ours {float(t['our_prob']):.2f}, {t['forecast_stage']})"
            for t in new))
    for label, status in (("SETTLED (final actuals)", "settled"), ("PROVISIONAL (latest dailies)", "provisional")):
        rows = [t for t in trades.values() if t["status"] == status]
        if not rows:
            continue
        lines.append(f"\nPaper trades {label}: {len(rows)} bets, flat ${STAKE:.0f} each")
        lines.append(f"  {'stage':15} {'side':4} {'bets':>4} {'wins':>4} {'net $':>7} {'ROI':>6}")
        for stage in STAGES:
            for side in ("YES", "NO"):
                sub = [t for t in rows if t["forecast_stage"] == stage and t["side"] == side]
                if sub:
                    net = sum(float(t["pnl"]) for t in sub)
                    wins = sum(1 for t in sub if float(t["pnl"]) > 0)
                    lines.append(f"  {stage:15} {side:4} {len(sub):4d} {wins:4d} {net:+7.2f} {net / len(sub):+6.0%}")
        net = sum(float(t["pnl"]) for t in rows)
        lines.append(f"  {'TOTAL':15} {'':4} {len(rows):4d} {sum(1 for t in rows if float(t['pnl']) > 0):4d} {net:+7.2f} {net / len(rows):+6.0%}")
    open_rows = [t for t in trades.values() if t["status"] == "open"]
    lines.append(f"\nPaper trades open (no actuals yet): {len(open_rows)}")
    void_rows = [t for t in trades.values() if t["status"] == "void"]
    if void_rows:
        films = sorted({t["movie"] for t in void_rows})
        lines.append(f"Paper trades void (headline window differs from the market's): "
                     f"{len(void_rows)} on {', '.join(films)}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--report", action="store_true", help="print the scorecard without placing or settling")
    args = ap.parse_args(argv)
    trades = load_trades()
    new, prob_rows = [], []
    try:
        if not args.report:
            off_window = off_window_films()
            void_off_window(trades, off_window)
            void_unquoted(trades)
            reopen_wrongly_voided(trades, off_window)
            trades, new, prob_rows = place_bets(trades=trades, off_window=off_window)
            settle(trades)
            save_trades(trades)
            save_probabilities(prob_rows)
    except Exception as exc:  # advisory
        print(f"::warning::paper_trade failed: {type(exc).__name__}: {exc}")
        return 0
    print(report(trades, new))
    try:
        if not args.report:
            print("\n".join(market_scorecard(prob_rows)))
    except Exception as exc:  # advisory
        print(f"::warning::market scorecard failed: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
