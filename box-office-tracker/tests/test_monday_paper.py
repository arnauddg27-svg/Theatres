"""Monday paper log (2026-12-22): the frozen rule, settlement and the job."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "box-office-tracker" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import monday_paper as M  # noqa: E402
import schedule_box_office_pipeline as S  # noqa: E402
import stage_finalize_outputs as SFO  # noqa: E402
from actuals_quality import ReportedDailyGrosses  # noqa: E402

MONDAY = datetime(2026, 12, 28, 13, 5, tzinfo=timezone.utc)


def market(label, bid, ask, mid=None, closed=False, id_=None):
    return {"id": id_ or label, "groupItemTitle": label, "bestBid": bid, "bestAsk": ask, "closed": closed,
            "outcomePrices": json.dumps([str(mid if mid is not None else 0.5), "0"]),
            "feeSchedule": {"rate": 0.01}}


def event(title='"Film" Opening Weekend Box Office?', markets=(), slug="film"):
    return {"title": title, "slug": slug, "markets": list(markets), "endDate": "2026-12-27T12:00:00Z"}


def days(regular=False, **k):
    return ReportedDailyGrosses(dict(k), non_preview_thursday=regular)


class RuleTest(unittest.TestCase):
    def test_constants_are_frozen(self):
        # A changed constant is a new experiment: give it a new RULE name.
        self.assertEqual((M.RULE, M.COUNT_WEIGHT, M.GAP_LIMIT, M.SIGMA_EARLY, M.SIGMA, M.SIGMA_SWITCH_UTC_HOUR,
                          M.TAIL_WEIGHT, M.TAIL_WIDTH, M.MIN_EDGE, M.MIN_COST, M.MAX_COST, M.START_UTC_HOUR),
                         ("monday-1", 0.25, 0.04, 0.015, 0.0105, 15, 0.03, 4.0, 0.05, 0.05, 0.95, 13))

    def test_which_markets_are_covered(self):
        self.assertEqual(M.market_kind('"Jumanji: Open World" Opening Weekend Box Office?'), "opening")
        self.assertEqual(M.market_kind('"Dune: Part Three" 2nd Weekend Box Office?'), "holdover")
        self.assertIsNone(M.market_kind('"The Angry Birds Movie 3" 5-Day Opening Weekend Box Office'))
        self.assertIsNone(M.market_kind('"A" + "B" Combined Opening Weekend Box Office?'))

    def test_previews_count_only_for_an_opening(self):
        d = days(Thursday=2.0, Friday=8.0, Saturday=9.0, Sunday=6.0)
        self.assertEqual(M.estimate_total(d, "opening"), 25.0)
        self.assertEqual(M.estimate_total(d, "holdover"), 23.0)

    def test_the_seat_count_moves_the_number_a_quarter_of_the_gap_up_to_the_limit(self):
        self.assertEqual(M.our_number(20.0, 5.0, 5.0), 20.0)
        self.assertAlmostEqual(M.our_number(20.0, 5.0, 5.2), 20.0 * 1.01 ** 0.25)
        self.assertAlmostEqual(M.our_number(20.0, 5.0, 9.0), 20.0 * M.math.exp(0.01))
        self.assertAlmostEqual(M.our_number(20.0, 5.0, 1.0), 20.0 * M.math.exp(-0.01))

    def test_brackets_add_up_and_a_ladder_is_read_rung_by_rung(self):
        labels = ["<19m", "19m-22m", "22m-25m", "25m+"]
        self.assertAlmostEqual(sum(M.probability(b, 19.0, 0.0105) for b in labels), 1.0)
        self.assertAlmostEqual(M.probability("19m-22m", 19.0, 0.0105), 0.5, places=2)
        rungs = [M.probability(b, 47.0, 0.0105) for b in ("$40M+", "$45M+", "$50M+")]
        self.assertGreater(rungs[0], 0.99)
        self.assertGreater(rungs[1], 0.97)
        self.assertLess(rungs[2], 0.05)

    def test_early_figures_get_the_wider_spread(self):
        self.assertEqual(M.sigma_at(MONDAY), 0.015)
        self.assertEqual(M.sigma_at(MONDAY.replace(hour=15)), 0.0105)

    def test_a_bet_needs_a_real_quote_and_the_best_edge_wins(self):
        ms = [market("<19m", 0.60, 0.92), market("19m-22m", None, 0.08), market("22m+", 0.01, 0.02)]
        edge, m, side, ours, cost = M.best_bet(ms, 19.05, 0.0105)
        self.assertEqual((m["groupItemTitle"], side, cost), ("19m-22m", "YES", 0.08))
        self.assertAlmostEqual(edge, ours - cost)
        self.assertIsNone(M.best_bet([market("19m-22m", None, None)], 20.0, 0.0105))
        self.assertIsNone(M.best_bet([market("19m-22m", 0.97, 0.98)], 20.0, 0.0105))     # dearer than MAX_COST
        self.assertIsNone(M.best_bet([market("19m-22m", 0.4, 0.5, closed=True)], 20.0, 0.0105))

    def test_profit_includes_the_fee(self):
        self.assertAlmostEqual(M.profit(0.5, True, 0.01), 1.0 - 0.005)
        self.assertAlmostEqual(M.profit(0.5, False, 0.01), -1.0 - 0.005)


class DecisionTest(unittest.TestCase):
    D = dict(Thursday=2.0, Friday=6.0, Saturday=6.5, Sunday=4.5)

    def test_bet_no_bet_and_skips_are_all_logged(self):
        cheap = event(markets=[market("<19m", 0.85, 0.9), market("19m-22m", 0.07, 0.08)])
        row, br = M.decide(cheap, "opening", "Film", "2026-12-25", days(**self.D), 4.6, MONDAY, 1)
        self.assertEqual((row["status"], row["side"], row["estimate_m"], row["polls"]), ("open", "YES", 19.0, 1))
        self.assertEqual(len(br), 2)
        fair = event(markets=[market("<15m", 0.001, 0.01), market("15m+", 0.985, 0.99)])
        self.assertEqual(M.decide(fair, "opening", "Film", "2026-12-25", days(**self.D), 4.6, MONDAY, 1)[0]["status"],
                         "no-bet")
        for args, reason in (((cheap, None, "Film", "w", None, None), "not a 3-day single-film market"),
                             ((cheap, "opening", "Film", "w", days(regular=True, **self.D), 4.6), "opened before Friday"),
                             ((cheap, "opening", "Film", "w", days(**self.D), None), "no Sunday seat count")):
            row, br = M.decide(*args, MONDAY, 1)
            self.assertEqual((row["status"], row["reason"], br), ("skipped", reason, []))


class SettlementTest(unittest.TestCase):
    def test_settles_on_the_market_and_waits_while_it_is_open(self):
        def rows(side):
            return ([{"event_slug": "film", "status": "open", "bracket": "19m-22m", "side": side, "cost": "0.0800",
                      "fee_rate": "0.01", "movie": "Film", "weekend_of": "2026-12-25", "kind": "opening"}],
                    [{"event_slug": "film", "market_id": "1", "bracket": "19m-22m", "won": ""}])
        final = lambda m, w: days(Thursday=2.0, Friday=6.0, Saturday=6.5, Sunday=4.6)
        bets, br = rows("YES")
        still = lambda slug: {"markets": [market("19m-22m", 0.9, 0.95, 0.93, id_="1")]}
        self.assertEqual(M.settle(bets, br, MONDAY, still, final), 0)
        self.assertEqual(bets[0]["status"], "open")
        done = lambda slug: {"markets": [market("19m-22m", None, None, 1, closed=True, id_="1")]}
        self.assertEqual(M.settle(bets, br, MONDAY, done, final), 2)
        self.assertEqual((bets[0]["status"], bets[0]["final_m"], br[0]["won"]), ("won", 19.1, 1))
        self.assertAlmostEqual(float(bets[0]["pnl"]), 11.5 - 0.0092, places=3)
        self.assertEqual(M.settle(bets, br, MONDAY, done, final), 0)       # once
        bets, br = rows("NO")
        M.settle(bets, br, MONDAY, done, final)
        self.assertEqual(bets[0]["status"], "lost")

    def test_an_unreadable_market_leaves_the_bet_open(self):
        def boom(slug):
            raise OSError("down")
        bets = [{"event_slug": "film", "status": "open", "bracket": "x", "side": "YES"}]
        self.assertEqual(M.settle(bets, [], MONDAY, boom), 0)
        self.assertEqual(bets[0]["status"], "open")


class WatchTest(unittest.TestCase):
    def run_watch(self, day_values, start=MONDAY, until_hour=18):
        clock = [start]
        feed = iter(day_values)
        last = [None]

        def fetch(movie, weekend):
            last[0] = next(feed, last[0])
            return last[0]
        counts = mock.Mock()
        counts.return_value.sunday.return_value = 4.6
        ev = event(markets=[market("<19m", 0.85, 0.9), market("19m-22m", 0.07, 0.08)])
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(M, "BETS_CSV", os.path.join(tmp, "b.csv")), \
                mock.patch.object(M, "BRACKETS_CSV", os.path.join(tmp, "k.csv")), \
                mock.patch.object(M, "weekend_events", lambda w, n: [(ev, "opening", "Film")]), \
                mock.patch.object(M, "fetch_days", fetch), mock.patch.object(M, "SeatCounts", counts):
            out = []
            for _ in range(2):                       # the second run finds the market already decided
                M.watch(start.replace(hour=until_hour, minute=30), lambda: clock[0],
                        lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)), False)
                out.append(M.read(M.BETS_CSV))
            return out, clock[0]

    def test_waits_for_sunday_then_decides_each_market_once(self):
        early = days(Friday=6.0, Saturday=6.5, Thursday=2.0)
        full = days(Friday=6.0, Saturday=6.5, Thursday=2.0, Sunday=4.5)
        (first, second), _ = self.run_watch([early, early, full])
        self.assertEqual([(r["status"], r["polls"], r["decided_at"]) for r in first],
                         [("open", "3", "2026-12-28T13:25:00Z")])
        self.assertEqual(first, second)

    def test_stops_at_the_deadline_without_a_bet(self):
        (first, _), clock = self.run_watch([days(Friday=6.0)])
        self.assertEqual(first, [])
        self.assertLessEqual(clock, MONDAY.replace(hour=18, minute=30))

    def test_never_decides_before_the_start_hour(self):
        full = days(Friday=6.0, Saturday=6.5, Thursday=2.0, Sunday=4.5)
        (first, _), _ = self.run_watch([full], start=MONDAY.replace(hour=12, minute=45))
        self.assertEqual(first[0]["decided_at"], "2026-12-28T13:05:00Z")


class PushTest(unittest.TestCase):
    def test_push_lands_on_a_moved_main(self):
        run = lambda *a, cwd: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd,
                                             check=True, capture_output=True, text=True)
        with tempfile.TemporaryDirectory() as tmp:
            run("init", "-q", "--bare", "-b", "main", "o.git", cwd=tmp)
            for name in ("a", "b"):
                run("clone", "-q", "o.git", name, cwd=tmp)
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            run("checkout", "-q", "-B", "main", cwd=a)
            Path(a, "x").write_text("1")
            run("add", "x", cwd=a), run("commit", "-qm", "1", cwd=a), run("push", "-q", "origin", "HEAD:main", cwd=a)
            run("fetch", "-q", cwd=b), run("checkout", "-q", "-B", "main", "origin/main", cwd=b)
            Path(a, "x").write_text("2")
            run("commit", "-qam", "2", cwd=a), run("push", "-q", "origin", "HEAD:main", cwd=a)
            bets = os.path.join(b, "monday-paper.csv")
            Path(bets).write_text("rows\n")
            with mock.patch.object(M, "ROOT", b), mock.patch.object(M, "BETS_CSV", bets), \
                    mock.patch.object(M, "BRACKETS_CSV", os.path.join(b, "none.csv")):
                self.assertTrue(M.push("data: monday paper log"))
            run("pull", "-q", "origin", "main", cwd=a)
            self.assertEqual(Path(a, "monday-paper.csv").read_text(), "rows\n")
            self.assertEqual(Path(a, "x").read_text(), "2")


class JobTest(unittest.TestCase):
    def test_slot_and_job(self):
        slot, = [s for s in S.SLOTS if s.inputs["phase"] == "monday-paper"]
        self.assertEqual((slot.cron_days, slot.hour, slot.minute), (frozenset({1, 2}), M.START_UTC_HOUR, 0))
        text = (ROOT / ".github" / "workflows" / "box-office-pipeline.yml").read_text()
        block = text[text.index("\n  monday-paper:\n"):text.index("\n  forecast:\n")]
        self.assertIn("if: github.event.inputs.phase == 'monday-paper'", block)
        self.assertIn("scripts/monday_paper.py --until 18:30 --push", block)
        self.assertNotIn("PROXY", block)

    def test_no_other_job_writes_the_log(self):
        for path in SFO.OUTPUT_FILES + SFO.FORECAST_OUTPUT_FILES:
            self.assertNotIn("monday-paper", path)

    def test_it_feeds_no_forecast(self):
        for name in ("predict.py", "chain_forecast.py", "holdover_forecast.py", "scripts/ensemble_forecast.py",
                     "scripts/paper_trade.py"):
            self.assertNotIn("monday_paper", (ROOT / "box-office-tracker" / name).read_text())


if __name__ == "__main__":
    unittest.main()
