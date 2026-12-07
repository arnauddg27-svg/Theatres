"""Findings of the 2026-11-28 full audit, one test per fix."""
import math
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import calibrate as C  # noqa: E402
import chain_pace as PACE  # noqa: E402
import chain_presales as CP  # noqa: E402
import ensemble_forecast as E  # noqa: E402
import import_thenumbers_daily as N  # noqa: E402
import log_polymarket_odds as ODDS  # noqa: E402
import midweek_opening as M  # noqa: E402
import paper_trade as PT  # noqa: E402
import predict as P  # noqa: E402


class PreReleaseForecastExistsWithoutAmcTest(unittest.TestCase):
    """2026-11-23..26: every film printed "no forecast" before release, so no
    row was logged for four days and the combined forecast had nothing."""

    def _table(self):
        rows, actuals = [], {}
        for i in range(14):
            w, movie, rpt, national = f"2026-0{1 + i // 4}-{10 + i:02d}", f"Film {i}", 100.0 * (i + 2), 2500 + 100 * i
            rows.append({"weekend_of": w, "movie": movie, "chain": "HARK", "cutoff": "wed", "theatres": "30",
                         "res_per_theatre": str(rpt), "national_theatres": str(national)})
            actuals[(w, CP.movie_key(movie))] = 0.01 * rpt * national / 3000
        rows.append({"weekend_of": "2026-12-04", "movie": "Film A", "chain": "HARK", "cutoff": "wed",
                     "theatres": "30", "res_per_theatre": "1000", "national_theatres": "3000"})
        return rows, actuals

    def _predict(self, as_of, movie="Film A", overrides=None):
        with mock.patch.object(P, "_CHAIN_PRESALE_CACHE", {"inputs": self._table()}), \
                mock.patch.object(P, "pre_friday_opener", return_value=bool(overrides)):
            return P.chain_presale_prediction(movie, "2026-12-04", overrides or {}, as_of=as_of)

    def test_a_film_with_no_amc_rows_gets_a_pre_release_number(self):
        pred = self._predict(datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc))      # Thursday evening
        self.assertEqual(pred["regression_source"], "chain-presales")
        self.assertEqual(pred["forecast_stage"], "presales")
        self.assertAlmostEqual(pred["regression_mid_m"], 10.0, delta=0.2)
        self.assertLess(pred["regression_low_m"], pred["regression_mid_m"])
        self.assertTrue(pred["data_outage"])                                           # never a calibration fit input
        row = P.prediction_log_row(pred, weekend_of="2026-12-04")
        self.assertEqual((row["source"], row["forecast_stage"], row["data_outage"]), ("chain-presales", "presales", "1"))

    def test_the_newest_cutoff_falls_back_to_the_last_one_on_file(self):
        # Thursday's row is not built until it has settled; Wednesday's is used.
        self.assertEqual(self._predict(datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc))["chain_presales"]["cutoff"], "wed")

    def test_none_before_the_first_cutoff(self):
        self.assertIsNone(self._predict(datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)))

    def test_a_pre_friday_opener_gets_a_labelled_off_window_row(self):
        # 2026-11-23..26: three holiday openers had no row at all for four days.
        with mock.patch.object(P, "_CHAIN_PRESALE_CACHE", {"inputs": self._table()}), \
                mock.patch.object(P, "pre_friday_opener", return_value=True):
            pred = P.chain_presale_prediction("Film A", "2026-12-04", {}, as_of=datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc))
        self.assertIs(pred["market_window_compatible"], False)
        self.assertIn("leaves its opening days out", pred["regression_basis"])
        row = {"logged_at": "2026-12-03T22:00:00Z", "weekend_of": "2026-12-04", "movie": "Film A",
               "headline_mid_m": "10", "forecast_stage": "presales", "market_window_compatible": "0",
               "source": "chain-presales", "poly_implied_mid_m": "33"}
        combined = E.ensemble_row(row, [])
        # 2026-12-05: the market is logged, not used; nothing else is stated on its dates yet.
        self.assertEqual((combined["ensemble_source"], combined["ensemble_mid_m"], combined["seats_mid_m"]), ("", "", ""))
        self.assertEqual(combined["market_mid_m"], 33.0)
        with mock.patch.object(E, "USE_MARKET", True):
            combined = E.ensemble_row(row, [])
        self.assertEqual((combined["ensemble_source"], combined["ensemble_mid_m"], combined["seats_mid_m"]), ("market", 33.0, ""))
        nothing = E.ensemble_row(dict(row, poly_implied_mid_m=""), [])
        self.assertEqual((nothing["ensemble_source"], nothing["ensemble_mid_m"]), ("", ""))

    def test_no_pre_release_number_once_a_day_is_reported_or_the_weekend_is_over(self):
        reported = {"Film A": {"Friday": {"gross_m": 5.0}}}
        with mock.patch.object(P, "_CHAIN_PRESALE_CACHE", {"inputs": self._table()}), \
                mock.patch.object(P, "pre_friday_opener", return_value=False):
            self.assertIsNone(P.chain_presale_prediction("Film A", "2026-12-04", reported,
                                                         as_of=datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc)))
            self.assertIsNone(P.chain_presale_prediction("Film A", "2026-12-04", {},
                                                         as_of=datetime(2026, 12, 7, 10, 20, tzinfo=timezone.utc)))
            self.assertIsNotNone(P.chain_presale_prediction("Film A", "2026-12-04", {},
                                                            as_of=datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)))

    def test_combined_forecast_gives_that_row_no_weight_against_market_or_trade(self):
        base = {"logged_at": "2026-12-03T22:00:00Z", "weekend_of": "2026-12-04", "movie": "Film A",
                "headline_mid_m": "10", "forecast_stage": "presales", "market_window_compatible": "1",
                "source": "chain-presales", "poly_implied_mid_m": ""}
        with mock.patch.object(E, "USE_MARKET", True):
            market = E.ensemble_row(dict(base, poly_implied_mid_m="20"), [])
        self.assertEqual((market["ensemble_source"], market["ensemble_mid_m"], market["model_mid_m"]), ("market", 20.0, ""))
        self.assertEqual(market["seats_mid_m"], 10.0)
        # 2026-12-05: with the market out of the number, the pre-sales figure stands in beside it.
        market = E.ensemble_row(dict(base, poly_implied_mid_m="20"), [])
        self.assertEqual((market["ensemble_source"], market["ensemble_mid_m"], market["market_mid_m"]), ("seats", 10.0, 20.0))
        trade = [{"film": "Film A", "published_gmt": "2026-12-02T17:00:00", "kind": "weekend", "is_opener": "1",
                  "three_day_m": "15", "multi_day_m": "", "multi_day_frame": "", "low_m": "", "high_m": "",
                  "point_m": "", "release_date": ""}]
        with_trade = E.ensemble_row(base, trade)
        self.assertEqual((with_trade["ensemble_source"], with_trade["ensemble_mid_m"]), ("trade", 15.0))
        alone = E.ensemble_row(base, [])
        self.assertEqual((alone["ensemble_source"], alone["ensemble_mid_m"]), ("seats", 10.0))


class LiveWeekendAndTitlesTest(unittest.TestCase):
    def _call(self, now, amc_weekend, tracked):
        import scraper
        with mock.patch.object(scraper, "tracked_movie_titles_from_state", side_effect=lambda w: tracked.get(w, [])):
            return P.live_weekend_titles(amc_weekend, now_utc=now)

    def test_tuesday_moves_to_the_upcoming_weekend_when_the_lanes_track_it(self):
        tue = datetime(2026, 12, 1, 13, 20, tzinfo=timezone.utc)
        self.assertEqual(self._call(tue, "2026-11-27", {"2026-12-04": ["New Film"]}), ("2026-12-04", ["New Film"]))

    def test_it_stays_put_when_nothing_is_tracked_for_the_upcoming_weekend(self):
        tue = datetime(2026, 12, 1, 13, 20, tzinfo=timezone.utc)
        self.assertEqual(self._call(tue, "2026-11-27", {"2026-11-27": ["Hexed"]}), ("2026-11-27", ["Hexed"]))

    def test_all_of_monday_belongs_to_the_weekend_that_just_ended(self):
        tracked = {"2026-11-27": ["Hexed"], "2026-12-04": ["New Film"]}
        for hour in (2, 12, 16, 20, 23):          # Sunday's gross is published Monday afternoon
            monday = datetime(2026, 11, 30, hour, 20, tzinfo=timezone.utc)
            self.assertEqual(self._call(monday, "2026-11-27", tracked), ("2026-11-27", ["Hexed"]), hour)
        # even when a Monday bridge read already put next weekend's rows on file
        self.assertEqual(self._call(datetime(2026, 11, 30, 16, 20, tzinfo=timezone.utc), "2026-12-04", tracked)[0], "2026-11-27")
        self.assertEqual(self._call(datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc), "2026-11-27", tracked)[0], "2026-12-04")

    def test_it_never_goes_back_behind_amcs_rows_and_works_with_no_amc_rows(self):
        sat = datetime(2026, 11, 28, 16, 20, tzinfo=timezone.utc)
        self.assertEqual(self._call(sat, "2026-12-04", {"2026-12-04": ["Early"]})[0], "2026-12-04")
        self.assertEqual(self._call(sat, None, {"2026-11-27": ["Hexed"]}), ("2026-11-27", ["Hexed"]))


class EmptyOrderBookTest(unittest.TestCase):
    QUOTED = [("<10m", 0.10), ("10m-20m", 0.60), ("20m+", 0.30)]
    EMPTY = [("<10m", 0.50), ("10m-20m", 0.50), ("20m-30m", 0.50), ("30m+", 0.50)]

    def test_no_implied_figure_from_placeholder_prices(self):
        self.assertIn("poly_implied_mid_m", ODDS.market_summary(self.QUOTED, 12.0))
        summary = ODDS.market_summary(self.EMPTY, 12.0)
        self.assertNotIn("poly_implied_mid_m", summary)
        self.assertIn("poly_favorite", summary)

    def test_a_paper_bet_needs_a_real_quote(self):
        fit = (0.0, 0.2, 30)
        pred = {"headline_mid_m": "15"}
        quoted = [{"bracket": "<10m", "yes_price": "0.6", "best_ask": "0.62", "best_bid": "0.58"},
                  {"bracket": "10m-20m", "yes_price": "0.2", "best_ask": "0.22", "best_bid": "0.18"},
                  {"bracket": "20m+", "yes_price": "0.2", "best_ask": "0.22", "best_bid": "0.18"}]
        bare = [dict(r, best_ask="", best_bid="") for r in quoted]
        self.assertTrue(PT.candidate_bets(pred, quoted, fit))
        self.assertEqual(PT.candidate_bets(pred, bare, fit), [])
        self.assertTrue(all(b[6] in ("ask", "bid") for b in PT.candidate_bets(pred, quoted, fit)))

    def test_bets_entered_without_a_quote_are_void(self):
        trades = {"a": {"status": "settled", "entry_basis": "mid", "pnl": "-1.0000"},
                  "b": {"status": "settled", "entry_basis": "ask", "pnl": "2.0000"},
                  "c": {"status": "void", "entry_basis": "mid", "pnl": "0.0000"}}
        self.assertEqual(PT.void_unquoted(trades), 1)
        self.assertEqual((trades["a"]["status"], trades["a"]["pnl"], trades["b"]["status"]), ("void", "0.0000", "settled"))


class HolidayOpenerHygieneTest(unittest.TestCase):
    FRI = "2026-11-27"

    def _daily(self, first_day, n):
        start = date.fromisoformat(first_day)
        return {start + timedelta(days=i): (str(i + 1), 1.0) for i in range(n)}

    def test_a_film_already_in_release_is_not_a_holiday_opener(self):
        self.assertTrue(M.in_release_before_week(self._daily("2026-11-13", 16), self.FRI))      # 3rd weekend
        self.assertFalse(M.in_release_before_week(self._daily("2026-11-25", 4), self.FRI))      # opened Wednesday
        import fetch_daily_actuals as FDA
        self.assertEqual(FDA.midweek_rows_for("Ebenezer", self.FRI, self._daily("2026-11-13", 16), [], "2026-11-28"), [])

    def test_no_holdover_rows_left_in_the_holiday_file(self):
        import csv
        import holdover
        with open(os.path.join(ROOT, "data", "midweek-opening-dailies.csv"), newline="") as fh:
            bad = [r["movie_title"] for r in csv.DictReader(fh)
                   if r["weekend_of"] == self.FRI and holdover.is_holdover(r["movie_title"], self.FRI)]
        self.assertEqual(bad, [])

    def test_a_token_thursday_is_not_an_opening_day(self):
        fri = date(2026, 11, 20)
        rocky = {fri - timedelta(days=1): ("12", 0.02), fri: ("3", 3.8)}
        ramayana = {fri - timedelta(days=1): ("2", 3.5), fri: ("3", 2.4)}
        self.assertFalse(N.thursday_is_regular(rocky, "2026-11-20"))
        self.assertTrue(N.thursday_is_regular(ramayana, "2026-11-20"))
        self.assertTrue(N.thursday_is_regular({fri - timedelta(days=1): ("2", 3.5)}, "2026-11-20"))   # Friday not out yet


class CalibrationOutageTest(unittest.TestCase):
    def _rows(self, n, day):
        return {day: [{"theatre_name": f"T{i}"} for i in range(n)]}

    def test_a_replay_with_amc_dark_is_graded_on_the_live_headline_only(self):
        snapshot = self._rows(400, "2026-11-19")
        self.assertTrue(C.amc_seat_rows_dark(self._rows(12, "2026-11-19"), snapshot, "2026-11-20"))   # Thursday rows only
        self.assertTrue(C.amc_seat_rows_dark(self._rows(30, "2026-11-21"), snapshot, "2026-11-20"))
        self.assertFalse(C.amc_seat_rows_dark(self._rows(350, "2026-11-21"), snapshot, "2026-11-20"))
        self.assertFalse(C.amc_seat_rows_dark(self._rows(5, "2026-11-21"), self._rows(20, "2026-11-19"), "2026-11-20"))

    def test_the_recorded_hunger_games_replay_is_out_of_the_fits(self):
        import json
        import seat_regression
        with open(os.path.join(ROOT, "data", "calibration.json")) as fh:
            history = json.load(fh)["history"]
        entry = next(e for e in history if e["weekend_of"] == "2026-11-20" and e["movie"].startswith("The Hunger Games"))
        self.assertTrue(seat_regression.is_data_outage_entry(entry))
        self.assertNotIn(entry, seat_regression.fitting_history(history))


class WriteOnceTablesSettleTest(unittest.TestCase):
    def test_presale_features_wait_for_the_lanes_to_commit(self):
        cutoff = CP.cutoff_time("2026-12-04", "wed")
        with mock.patch.object(CP, "lane_features", return_value={}) as lanes:
            CP.update_table("2026-12-04", now=cutoff + timedelta(minutes=20), path=os.devnull)
            self.assertEqual(lanes.call_args.args[1], ["mon", "tue"])          # Wednesday's cutoff has not settled
            CP.update_table("2026-12-04", now=cutoff + timedelta(minutes=CP.SETTLE_MINUTES), path=os.devnull)
            self.assertEqual(lanes.call_args.args[1], ["mon", "tue", "wed"])

    def test_pace_table_waits_for_the_cinemark_shards(self):
        cutoff = PACE.cutoff_time("2026-12-04")
        with mock.patch.object(PACE, "build", return_value={}) as build:
            self.assertEqual(PACE.update_table("2026-12-04", now=cutoff + timedelta(minutes=20), path=os.devnull), 0)
            build.assert_not_called()
            PACE.update_table("2026-12-04", now=cutoff + timedelta(minutes=PACE.SETTLE_MINUTES), path=os.devnull)
            build.assert_called_once()

    def test_first_weekend_forecast_slot_after_the_pace_table_exists(self):
        import schedule_box_office_pipeline as S
        slots = sorted((s.hour, s.minute) for s in S.SLOTS if s.inputs.get("phase") == "forecast" and 5 in s.cron_days)
        ready = PACE.CUTOFF_UTC.hour * 60 + PACE.CUTOFF_UTC.minute + PACE.SETTLE_MINUTES
        self.assertTrue(any(h * 60 + m >= ready for h, m in slots))


class PaceSpellingTest(unittest.TestCase):
    def test_one_film_under_two_spellings_is_one_row_and_a_showing_counts_once(self):
        def row(title, show_date, sid, seats, stamp, kind=""):
            return {"show_date": show_date, "showtime_id": sid, "reserved_seats": str(seats), "snapshot_time": stamp,
                    "row_kind": kind, "movie_title": title, "theatre_name": "T1"}
        rows = [row("Focker In-Law", "2026-12-04", "f1", 40, "2026-12-03T20:00:00Z"),
                row("Focker-In-Law", "2026-12-04", "f1", 55, "2026-12-04T09:00:00Z"),      # same showing, later read
                row("Focker-In-Law", "2026-12-04", "f2", 10, "2026-12-04T09:00:00Z"),
                row("Focker In-Law", "2026-12-03", "t1", 80, "2026-12-04T02:00:00Z", "post-show-census")]
        built = PACE.build("2026-12-04", lane_rows=lambda chain, weekend: rows if chain == "CNMK" else [])
        self.assertEqual(list(built), [("Focker In-Law", "CNMK")])
        self.assertEqual((built[("Focker In-Law", "CNMK")]["fri_pre"], built[("Focker In-Law", "CNMK")]["thu_final"]), (65.0, 80.0))


SHARES = {c: {d: v for d in ("Thursday", "Friday", "Saturday", "Sunday")}
          for c, v in (("CNMK", 0.14), ("ALMO", 0.013), ("HARK", 0.016), ("REGL", 0.17))}
RATIOS = {"n": 100, "sat_per_fri": 1.2, "sun_per_sat": 0.75, "fri_per_previews": 2.4}


def cells(national_m, chains=("CNMK", "ALMO", "HARK"), theatres=50):
    return {c: {"dollars": national_m * 1e6 * SHARES[c]["Friday"], "seats": 1000, "showings": 200, "theatres": theatres}
            for c in chains}


class CodeReviewFixesTest(unittest.TestCase):
    """Defects an independent review of chain_forecast.py found."""

    def test_previews_inside_a_reported_friday_are_taken_out_before_projecting(self):
        import chain_forecast as CF
        # I Play Rocky 2026-11-20: Friday $3.8M with no Thursday row, the chains counted $1.2M on Thursday.
        fc = CF.weekend_forecast({"Friday": 3.8}, {"Thursday": cells(1.2)}, SHARES, RATIOS)
        self.assertAlmostEqual(fc["days"]["Saturday"]["value_m"], (3.8 - 1.2) * 1.2, places=6)
        self.assertEqual(fc["days"]["Thursday"]["value_m"], 0.0)                 # still counted once, inside Friday
        self.assertAlmostEqual(fc["reported_m"], 3.8)
        blind = CF.weekend_forecast({"Friday": 3.8}, {}, SHARES, RATIOS)        # no Thursday count: nothing to take out
        self.assertAlmostEqual(blind["days"]["Saturday"]["value_m"], 3.8 * 1.2, places=6)
        capped = CF.weekend_forecast({"Friday": 3.8}, {"Thursday": cells(9.0)}, SHARES, RATIOS)
        self.assertAlmostEqual(capped["days"]["Saturday"]["value_m"], 3.8 * (1 - CF.MAX_FOLDED_PREVIEWS) * 1.2, places=6)

    def test_a_chain_that_read_part_of_a_day_is_left_out_of_a_standalone_count(self):
        import chain_forecast as CF
        saturday = dict(cells(7.0), REGL={"dollars": 0.2e6, "seats": 100, "showings": 302, "theatres": 13, "sampled": 99})
        friday = dict(cells(5.0), REGL={"dollars": 5.0e6 * 0.17, "seats": 100, "showings": 7000, "theatres": 398, "sampled": 99})
        kept = CF.complete_cells({"Friday": friday, "Saturday": saturday})
        self.assertIn("REGL", kept["Friday"])
        self.assertNotIn("REGL", kept["Saturday"])
        self.assertEqual(set(kept["Saturday"]), {"CNMK", "ALMO", "HARK"})

    def test_a_reported_saturday_does_not_firm_up_an_estimated_friday(self):
        import chain_forecast as CF
        fc = CF.weekend_forecast({"Thursday": 1.0, "Saturday": 6.0}, {}, SHARES, RATIOS)
        self.assertNotEqual(fc["stage"], "saturday-reported")
        only_late = CF.weekend_forecast({"Saturday": 6.0, "Sunday": 4.0}, {}, SHARES, RATIOS)
        self.assertAlmostEqual(only_late["days"]["Friday"]["value_m"], 6.0 / 1.2, places=6)
        seats_only = CF.weekend_forecast({}, {"Thursday": cells(1.0)}, SHARES, RATIOS)
        self.assertEqual(seats_only["stage"], "thursday-seats")

    def test_a_pre_friday_opener_is_recognised_by_its_markets_dates(self):
        markets = [{"rules": "5-day Thanksgiving opening weekend (Wednesday, November 25 - Sunday, November 29)"}]
        with mock.patch.object(P, "opened_before_friday", return_value=False):
            self.assertTrue(P.pre_friday_opener("Focker In-Law", "2026-11-27", {}, markets))
            self.assertFalse(P.pre_friday_opener("Film", "2026-11-13", {}, [{"rules": "3-day opening weekend (November 13 - 15)"}]))
        pred = {"movie": "X", "weekend_of": "2026-11-27", "opened_before_friday": True,
                "daily_details": {"Friday": {"actual_override": True, "expected_theatres": 425, "n_theatres": 0}}}
        with mock.patch.object(P, "_CHAIN_CENSUS_DATA", {}):
            self.assertIsNone(P.chain_evidence_forecast(pred, {}, {"Thursday": 2.95}))

    def test_with_nothing_played_the_chain_headline_needs_amc_to_be_dark(self):
        import chain_forecast as CF
        fake = {"mid_m": 5.0, "low_m": 4.0, "high_m": 6.0, "stage": "thursday-seats", "basis": "b", "library_n": 9}
        pred = {"movie": "Wild Horse Nine", "weekend_of": "2026-11-06", "daily_details": {}}
        with mock.patch.object(P, "_CHAIN_CENSUS_DATA", {}), mock.patch.object(CF, "for_movie", return_value=fake):
            with mock.patch.object(P, "_AMC_LANE_DARK", False):
                self.assertIsNone(P.chain_evidence_forecast(dict(pred), {}, {}))        # healthy week
            with mock.patch.object(P, "_AMC_LANE_DARK", None):
                self.assertIsNone(P.chain_evidence_forecast(dict(pred), {}, {}))        # replay: unknown
            with mock.patch.object(P, "_AMC_LANE_DARK", True):
                self.assertEqual(P.chain_evidence_forecast(dict(pred), {}, {})["mid_m"], 5.0)

    def test_amc_lane_dark_counts_native_theatres_read_recently(self):
        now = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)
        def rows(n, stamp, kind=""):
            return {"2026-12-04": [{"theatre_name": f"T{i}", "snapshot_time": stamp, "row_kind": kind} for i in range(n)]}
        self.assertFalse(P.amc_lane_dark({"Film": rows(200, "2026-12-01T02:40:00+00:00")}, now))
        self.assertTrue(P.amc_lane_dark({"Film": rows(200, "2026-11-26T02:40:00+00:00")}, now))        # stale
        self.assertTrue(P.amc_lane_dark({"Film": rows(200, "2026-12-01T02:40:00+00:00", "amc-bridge")}, now))
        self.assertTrue(P.amc_lane_dark({}, now))

    def test_reported_days_the_stage_gate_withheld_still_reach_the_chain_forecast(self):
        import chain_forecast as CF
        pred = {"movie": "Ebenezer", "weekend_of": "2026-11-20", "reported_days_ungated": {"Thursday": 0.96, "Friday": 2.04},
                "daily_details": {"Saturday": {"actual_override": True, "expected_theatres": 425, "n_theatres": 0}}}
        fake = {"mid_m": 8.0, "low_m": 7.0, "high_m": 9.0, "stage": "saturday-reported", "basis": "b", "library_n": 9}
        with mock.patch.object(P, "_CHAIN_CENSUS_DATA", {}), mock.patch.object(CF, "for_movie", return_value=fake) as call:
            P.chain_evidence_forecast(pred, {}, {"Saturday": 2.5})
        self.assertEqual(call.call_args.args[2], {"Saturday": 2.5, "Thursday": 0.96, "Friday": 2.04})

    def test_presale_features_keep_two_films_that_start_together_and_store_the_tracked_title(self):
        import csv
        import tempfile
        fields = ["weekend_of", "run_id", "snapshot_time", "show_date", "theatre_name", "movie_title",
                  "showtime_id", "total_seats", "reserved_seats", "chain", "discovered_showtimes", "row_kind"]
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, CP.LANES["CNMK"][0] + ".csv"), "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=fields); w.writeheader()
                for title in ("Film A", "Ramayana"):
                    w.writerow({"weekend_of": "2026-12-04", "run_id": "r1", "snapshot_time": "2026-12-03T10:00:00+00:00",
                                "show_date": "2026-12-04", "theatre_name": "T1", "movie_title": title,
                                "showtime_id": "2026-12-04 19:00", "total_seats": "100", "reserved_seats": "40",
                                "chain": "CNMK", "discovered_showtimes": "", "row_kind": ""})
            feats = CP.lane_features("2026-12-04", ["thu"], data_dir=td,
                                     aliases={"ramayana": "Ramayana: Rise of A Legend"})
        self.assertEqual(feats[("filma", "CNMK", "thu")]["reserved"], 40)
        key = (CP.movie_key("Ramayana: Rise of A Legend"), "CNMK", "thu")
        self.assertEqual((feats[key]["reserved"], feats[key]["movie"]), (40, "Ramayana: Rise of A Legend"))


class SecondPassTest(unittest.TestCase):
    """Items the first pass listed as known and left."""

    def test_reported_days_prefer_calibrations_finals_and_drop_a_token_thursday(self):
        import csv
        import json
        import tempfile
        import chain_census as CC
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "daily-actual-overrides.csv"), "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["weekend_of", "movie_title", "day_of_week", "gross_m", "status", "as_of_date"])
                w.writeheader()
                for movie, day, gross in (("Film A", "Thursday", 2.0), ("Film A", "Friday", 5.0), ("Film A", "Sunday", 4.59),
                                          ("Rocky", "Friday", 3.8), ("Not Graded", "Friday", 1.0)):
                    w.writerow({"weekend_of": "2026-11-20", "movie_title": movie, "day_of_week": day, "gross_m": gross,
                                "status": "reported", "as_of_date": "2026-11-22"})
            with open(os.path.join(td, "calibration.json"), "w") as fh:
                json.dump({"history": [
                    {"weekend_of": "2026-11-20", "movie": "Film A", "daily_actuals": {"Thursday": 2.0, "Friday": 5.1, "Sunday": 4.22}},
                    {"weekend_of": "2026-11-20", "movie": "Rocky", "daily_actuals": {"Thursday": 0.02, "Friday": 3.8}}]}, fh)
            with mock.patch.object(CC, "DATA_DIR", td):
                out = CC.reported_daily()
        self.assertEqual(out[("2026-11-20", "filma")], {"Thursday": 2.0, "Friday": 5.1, "Sunday": 4.22})   # finals stand
        self.assertEqual(out[("2026-11-20", "rocky")], {"Friday": 3.8})                                      # token Thursday dropped
        self.assertEqual(out[("2026-11-20", "notgraded")], {"Friday": 1.0})

    def test_holdover_seat_counts_skip_a_day_in_progress(self):
        import inspect
        import holdover_forecast as H
        source = inspect.getsource(H.census_by_theatre)
        self.assertIn("last_complete_date()", source)
        self.assertLess(source.index("last_complete_date()"), source.index("load_seat_data"))

    def test_the_chain_headline_logs_each_chains_read(self):
        pred = {"chain_forecast": {
            "days": {"Friday": {"value_m": 5.5}, "Saturday": {"value_m": 6.0}},
            "chain_reads": {"Friday": {"chains": {"CNMK": {"dollars_m": 0.7, "seats": 50000, "share": 0.14,
                                                           "national_m": 5.0, "present": True}},
                                       "pooled_m": 5.0, "pooled_share": 0.14, "pooled_chains": ["CNMK"]}}}}
        view = P.chain_forecast_census_view(pred)
        self.assertEqual(list(view["days"]), ["Friday"])
        self.assertEqual((view["days"]["Friday"]["model_m"], view["days"]["Friday"]["pooled_m"]), (5.5, 5.0))
        import csv
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "log.csv")
            self.assertTrue(P.append_chain_census_log(dict(pred, movie="Film A", forecast_stage="after-friday"),
                                                      path=path, weekend_of="2026-12-04"))
            rows = list(csv.DictReader(open(path)))
        self.assertEqual((rows[0]["chain"], rows[0]["national_m"], rows[0]["model_day_m"]), ("CNMK", "5.0", "5.5"))
        self.assertIsNone(P.chain_forecast_census_view({"chain_forecast": {"days": {}, "chain_reads": {}}}))

    def test_forecast_job_refreshes_the_market_list_on_the_lanes_weekend(self):
        import refresh_polymarket_markets as R
        import scraper
        self.assertEqual(R.collection_weekend(scraper, datetime(2026, 12, 1, 13, 20, tzinfo=timezone.utc)), "2026-12-04")
        self.assertEqual(R.collection_weekend(scraper, datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)), "2026-11-27")
        self.assertEqual(R.collection_weekend(scraper, datetime(2026, 12, 5, 16, 20, tzinfo=timezone.utc)), "2026-12-04")
        saved = []
        with mock.patch.object(scraper, "fetch_polymarket_box_office", return_value=[]), \
                mock.patch.object(scraper, "select_collection_markets",
                                  return_value=[{"movie_title": "A", "bracket_markets": [{"market_id": "1"}]},
                                                {"movie_title": "Calendar only", "bracket_markets": []}]), \
                mock.patch.object(scraper, "save_polymarket_data", side_effect=lambda m, weekend_of=None: saved.append((m, weekend_of))):
            self.assertEqual(R.main(datetime(2026, 12, 1, 13, 20, tzinfo=timezone.utc)), 0)
        self.assertEqual((len(saved[0][0]), saved[0][1]), (1, "2026-12-04"))
        with mock.patch.object(scraper, "fetch_polymarket_box_office", side_effect=OSError("down")):
            self.assertEqual(R.main(datetime(2026, 12, 1, 13, 20, tzinfo=timezone.utc)), 0)       # advisory

    def test_files_the_forecast_job_refreshes_are_committed(self):
        import stage_finalize_outputs as SFO
        for name in ("theatre-counts.json", "polymarket-markets.csv"):
            path = "box-office-tracker/data/" + name
            self.assertIn(path, SFO.FORECAST_OUTPUT_FILES)
            self.assertIn(path, SFO.OUTPUT_FILES)
        runner = open(os.path.join(ROOT, "scripts", "run_forecast.sh")).read()
        self.assertLess(runner.index("refresh_polymarket_markets.py"), runner.index("python3 predict.py"))

    def test_a_thanksgiving_wednesday_opener_with_thursday_in_gets_the_next_stages_weight(self):
        row = {"forecast_stage": "midweek-after-thursday", "weekend_of": "2026-11-27"}
        self.assertEqual(E.weight_stage(row, "Wednesday-Sunday (5 days)"), "midweek-after-friday")
        self.assertEqual(E.weight_stage(row, "Thursday-Sunday (4 days)"), "midweek-after-thursday")
        self.assertEqual(E.weight_stage(dict(row, weekend_of="2026-07-03"), "Wednesday-Sunday (5 days)"), "midweek-after-thursday")
        self.assertEqual(E.weight_stage({"forecast_stage": "after-friday", "weekend_of": "2026-11-27"}, ""), "after-friday")

    def test_metadata_is_complete_without_a_rating(self):
        source = open(os.path.join(ROOT, "scripts", "fill_movie_metadata.py")).read()
        self.assertIn('for k in ("genre", "audience_type", "national_theatre_count")', source)


class HoldoverHolidayShapeTest(unittest.TestCase):
    SHAPE = {"u_saturday": 1.2, "u_sunday": 1.15, "v_sunday": 0.95, "drop": 0.45}
    HOLIDAY = {"thanksgiving": {"target": {"u_saturday": 0.6, "u_sunday": 0.5, "v_sunday": 0.85, "drop": 1.0},
                                "base": {"u_saturday": 1.5, "u_sunday": 1.8, "v_sunday": 1.1, "drop": 0.77}}}

    def test_thanksgiving_weekend_and_the_weekend_after_get_their_multipliers(self):
        import holdover_forecast as H
        target, label = H.holiday_shape(self.SHAPE, "2026-11-20", "2026-11-27", self.HOLIDAY)
        self.assertEqual(label, "thanksgiving-target")
        self.assertAlmostEqual(target["u_saturday"], 1.2 * 0.6)
        self.assertAlmostEqual(target["drop"], 0.45)
        after, label = H.holiday_shape(self.SHAPE, "2026-11-27", "2026-12-04", self.HOLIDAY)
        self.assertEqual(label, "thanksgiving-base")
        self.assertAlmostEqual(after["u_sunday"], 1.15 * 1.8)
        self.assertEqual(H.holiday_shape(self.SHAPE, "2026-11-06", "2026-11-13", self.HOLIDAY), (self.SHAPE, ""))
        self.assertEqual(H.holiday_shape(self.SHAPE, "2026-11-20", "2026-11-27", {}), (self.SHAPE, ""))
        self.assertEqual(self.SHAPE["u_saturday"], 1.2)                 # the fitted shape is not mutated

    def test_the_shape_file_carries_multipliers_that_beat_the_ordinary_shape(self):
        import holdover_forecast as H
        fitted = H.load_holiday()["thanksgiving"]
        for role in ("target", "base"):
            bt = fitted[role]["backtest_mean_abs_pct"]
            self.assertLess(bt["holiday"]["fri_known"], bt["ordinary"]["fri_known"] / 2)
            self.assertGreaterEqual(fitted[role]["n_films"], 5)
        self.assertLess(fitted["target"]["u_saturday"], 1.0)             # Black Friday: Saturday holds less of it
        self.assertGreater(fitted["base"]["u_saturday"], 1.0)

    def test_holiday_role_and_fit_on_synthetic_films(self):
        import holdover_backtest as HB
        from datetime import date
        self.assertEqual(HB.thanksgiving_friday(2026), date(2026, 11, 27))
        self.assertEqual(HB.holiday_role(date(2026, 11, 20), date(2026, 11, 27)), "target")
        self.assertEqual(HB.holiday_role(date(2026, 11, 27), date(2026, 12, 4)), "base")
        self.assertIsNone(HB.holiday_role(date(2026, 11, 6), date(2026, 11, 13)))
        def film(name, opening, sat_factor):
            w1 = {"Friday": 10.0, "Saturday": 10.0, "Sunday": 8.0, "previews": 0.0}
            w2 = {"Friday": 5.0, "Saturday": 5.0 * sat_factor, "Sunday": 4.0 * sat_factor}
            return {"movie": name, "w": {1: w1, 2: w2}, "opening_friday": opening}
        films = ([film(f"ordinary {i}", date(2025, 3, 7), 1.2) for i in range(12)]
                 + [film(f"holiday {i}", date(2024 - i % 3, 11, {0: 22, 1: 17, 2: 18}[i % 3]), 0.7) for i in range(6)])
        fitted = HB.holiday_fit(films)["target"]
        self.assertAlmostEqual(fitted["u_saturday"], 0.7 / 1.2, places=3)
        self.assertLess(fitted["backtest_mean_abs_pct"]["holiday"]["fri_known"],
                        fitted["backtest_mean_abs_pct"]["ordinary"]["fri_known"])


class PaperRecordTest(unittest.TestCase):
    def test_a_bet_voided_for_a_flag_that_was_wrong_is_reopened(self):
        trades = {"rocky": {"status": "void", "entry_basis": "ask", "weekend_of": "2026-11-20", "movie": "I Play Rocky", "pnl": "0.0000"},
                  "midweek": {"status": "void", "entry_basis": "bid", "weekend_of": "2026-11-06", "movie": "Ramayana", "pnl": "0.0000"},
                  "unquoted": {"status": "void", "entry_basis": "mid", "weekend_of": "2026-11-20", "movie": "I Play Rocky", "pnl": "0.0000"}}
        off_window = {("2026-11-06", PT.B.movie_key("Ramayana"))}
        self.assertEqual(PT.reopen_wrongly_voided(trades, off_window), 1)
        self.assertEqual((trades["rocky"]["status"], trades["rocky"]["pnl"]), ("open", ""))
        self.assertEqual((trades["midweek"]["status"], trades["unquoted"]["status"]), ("void", "void"))

    def test_a_revision_clears_the_opening_day_flag_and_only_its_own_exclusion(self):
        import actuals_quality as AQ
        daily = AQ.ReportedDailyGrosses({"Thursday": 0.02, "Friday": 3.8, "Saturday": 3.27, "Sunday": 2.26},
                                        non_preview_thursday=False)
        entry = {"movie": "I Play Rocky", "weekend_of": "2026-11-20", "non_preview_thursday": True,
                 "exclude_from_calibration": True, "calibration_exclusion_reason": AQ.REGULAR_THURSDAY_EXCLUSION,
                 "actual_total": 9.35, "daily_actuals": {"Friday": 3.8, "Saturday": 3.27, "Sunday": 2.26}}
        self.assertTrue(AQ.revise_reported_daily_actuals(entry, daily, "The Numbers", "2026-12-02"))
        self.assertNotIn("non_preview_thursday", entry)
        self.assertNotIn("exclude_from_calibration", entry)
        other = dict(entry, non_preview_thursday=True, exclude_from_calibration=True,
                     calibration_exclusion_reason="No AMC seat-count rows", actual_total=1.0)
        AQ.revise_reported_daily_actuals(other, daily, "The Numbers", "2026-12-03")
        self.assertTrue(other["exclude_from_calibration"])               # an unrelated exclusion stays
        self.assertTrue(AQ.token_thursday(0.02, 3.8))
        self.assertFalse(AQ.token_thursday(3.5, 2.4))
        self.assertFalse(AQ.token_thursday(0.02, None))


class ThirdReviewTest(unittest.TestCase):
    """Defects found by the review of the first pass's own fixes."""

    def _only(self, reported, stage_from_forecast):
        import chain_forecast as CF
        fake = {"mid_m": sum(reported.values()), "low_m": 1.0, "high_m": 99.0, "stage": stage_from_forecast,
                "basis": "b", "library_n": 9}
        overrides = {"Film A": {d: {"gross_m": v} for d, v in reported.items()}}
        with mock.patch.object(CF, "for_movie", return_value=fake), \
                mock.patch.object(P, "pre_friday_opener", return_value=False):
            return P.chain_only_prediction("Film A", "2026-11-20", overrides, chain_census_data={})

    def test_a_finished_weekend_is_logged_as_reported_not_dropped(self):
        pred = self._only({"Thursday": 21.0, "Friday": 34.6, "Saturday": 36.2, "Sunday": 27.5}, "complete")
        self.assertEqual((pred["forecast_stage"], pred["regression_source"]), ("complete", "reported-actuals"))
        self.assertAlmostEqual(pred["regression_mid_m"], 119.3)

    def test_a_reported_weekend_wins_over_any_seat_data(self):
        """2026-12-07: AMC rows came back for 53 theatres and the AMC path
        logged $9.82M for Violent Night 2, reported at $7.51M."""
        import chain_forecast as CF
        fake = {"mid_m": 7.51, "low_m": 7.51, "high_m": 7.51, "stage": "complete", "basis": "",
                "library_n": 0}
        full = {"Thursday": 0.95, "Friday": 2.10, "Saturday": 2.77, "Sunday": 1.69}
        with mock.patch.object(CF, "for_movie", return_value=fake), \
                mock.patch.object(P, "pre_friday_opener", return_value=False):
            done = P.complete_weekend_prediction(
                "Film A", "2026-12-04", {"Film A": {d: {"gross_m": v} for d, v in full.items()}}, {})
            self.assertEqual((done["forecast_stage"], done["regression_source"], done["regression_mid_m"]),
                             ("complete", "reported-actuals", 7.51))
            for missing in ("Friday", "Sunday"):
                part = {d: {"gross_m": v} for d, v in full.items() if d != missing}
                self.assertIsNone(P.complete_weekend_prediction("Film A", "2026-12-04", {"Film A": part}, {}))
        with mock.patch.object(CF, "for_movie", return_value=dict(fake, stage="saturday-reported")), \
                mock.patch.object(P, "pre_friday_opener", return_value=False):
            self.assertIsNone(P.complete_weekend_prediction(
                "Film A", "2026-12-04", {"Film A": {d: {"gross_m": v} for d, v in full.items()}}, {}))
        source = open(os.path.join(ROOT, "predict.py")).read()
        loop = source.index("    for movie in movies_to_predict:\n        done = ")
        self.assertLess(loop, source.index("predict_with_outage_fallback, predict_movie)", loop))

    def test_a_reported_saturday_alone_is_not_after_saturday(self):
        self.assertEqual(self._only({"Saturday": 6.0}, "previews-reported")["forecast_stage"], "after-previews")
        self.assertEqual(self._only({"Friday": 5.0, "Saturday": 6.0}, "saturday-reported")["forecast_stage"], "after-saturday")

    def test_no_bet_is_placed_off_the_pre_sales_fallback(self):
        source = open(os.path.join(ROOT, "scripts", "paper_trade.py")).read()
        gate = source.index('.startswith("chain-presales")')
        self.assertLess(gate, source.index("for side, label, srow, p, price, cost, basis, edge in candidate_bets"))

    def test_a_quoted_young_market_keeps_its_figure_an_empty_one_does_not(self):
        brackets = [("<6m", 0.25), ("6m-8m", 0.55), ("8m-10m", 0.35), ("10m+", 0.16)]            # sums to 1.31
        tight = [(0.22, 0.28), (0.50, 0.58), (0.30, 0.38), (0.05, 0.60)]
        self.assertIn("poly_implied_mid_m", ODDS.market_summary(brackets, 7.0, quotes=tight))
        self.assertNotIn("poly_implied_mid_m", ODDS.market_summary(brackets, 7.0, quotes=[(0.01, 0.9)] * 4))
        self.assertNotIn("poly_implied_mid_m", ODDS.market_summary(brackets, 7.0))
        wide_open = [(label, price * 1.6) for label, price in brackets]                             # sums to 2.1
        self.assertNotIn("poly_implied_mid_m", ODDS.market_summary(wide_open, 7.0, quotes=tight))

    def test_a_lane_job_that_did_not_touch_the_progress_file_cannot_revert_it(self):
        import subprocess
        import tempfile
        from pathlib import Path
        script = Path(ROOT) / "scripts" / "commit_lane.sh"
        text = script.read_text()
        self.assertIn('git diff --quiet HEAD -- "$extra"', text)
        self.assertLess(text.index('rm -f "/tmp/$lane-extra"'), text.index('cp "$extra" "/tmp/$lane-extra"'))
        # the decision itself, in a throwaway repo
        def git(*a, cwd):
            return subprocess.run(["git", *a], cwd=str(cwd), text=True, capture_output=True, check=True)
        check = ('if ! git ls-files --error-unmatch -- "$1" >/dev/null 2>&1 || ! git diff --quiet HEAD -- "$1"; '
                 'then echo carry; else echo leave; fi')
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            git("init", cwd=repo); git("config", "user.name", "T", cwd=repo); git("config", "user.email", "t@e.com", cwd=repo)
            (repo / "progress.json").write_text("{}\n")
            git("add", ".", cwd=repo); git("commit", "-m", "base", cwd=repo)
            run = lambda name: subprocess.run(["bash", "-c", check, "x", name], cwd=td, text=True, capture_output=True).stdout.strip()
            self.assertEqual(run("progress.json"), "leave")            # checked out, untouched
            (repo / "progress.json").write_text('{"read": ["1"]}\n')
            self.assertEqual(run("progress.json"), "carry")            # this job wrote it
            (repo / "new.json").write_text("{}\n")
            self.assertEqual(run("new.json"), "carry")                 # first time the file exists

    def test_calibration_grades_films_forecast_only_from_the_tracked_titles(self):
        import csv
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "log.csv")
            with open(path, "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["weekend_of", "movie"]); w.writeheader()
                w.writerows([{"weekend_of": "2026-12-04", "movie": "Tracked Only"}, {"weekend_of": "2026-12-04", "movie": "Tracked Only"},
                             {"weekend_of": "2026-11-27", "movie": "Earlier"}])
            self.assertEqual(P.logged_forecast_movies("2026-12-04", path=path), ["Tracked Only"])
        with mock.patch.object(P, "logged_forecast_movies", return_value=["Tracked Only", "Amc Film"]), \
                mock.patch.object(C.small_film_gate, "filter_titles", side_effect=lambda names, *a: names), \
                mock.patch.object(C.holdover, "without_holdovers", side_effect=lambda names, *a: names):
            names = C.calibration_movie_names({"Amc Film": {}}, {}, "2026-12-04")
        self.assertEqual(sorted(names), ["Amc Film", "Tracked Only"])


class OpenerToTheEndTest(unittest.TestCase):
    """2026-11-29: once Sunday was on the daily table the opener lane gave up,
    the Sunday ratio took the headline and the market-dates figure vanished."""

    def _pred(self, now):
        import chain_forecast as CF
        rows = {}
        for day, gross in (("2026-11-25", 5.3), ("2026-11-26", 7.7), ("2026-11-27", 10.5),
                           ("2026-11-28", 9.65), ("2026-11-29", 6.28)):
            rows.setdefault(("2026-11-27", M.movie_key("Focker In-Law")), {})[date.fromisoformat(day)] = ("regular", gross)
        pred = {"weekend_of": "2026-11-27", "movie": "Focker In-Law"}
        markets = [{"rules": "5-day Thanksgiving opening weekend (Wednesday, November 25 - Sunday, November 29)"}]
        with mock.patch.object(M, "film_days", return_value=rows[("2026-11-27", M.movie_key("Focker In-Law"))]), \
                mock.patch.object(M, "complete_runs", return_value=[]), \
                mock.patch.object(CF, "last_complete_date", return_value=now):
            P.attach_midweek_opening(pred, "Focker In-Law", "2026-11-27", {"x": 1}, markets)
        return pred

    def test_a_complete_run_keeps_the_lane_and_the_market_dates(self):
        pred = self._pred("2026-11-28")                       # Sunday still the estimate
        mid, low, high, basis = P.midweek_reported_days_forecast(pred)
        self.assertAlmostEqual(mid, 7.7 + 10.5 + 9.65 + 6.28)
        self.assertAlmostEqual(high - mid, P.SUNDAY_ESTIMATE_BAND * 6.28)
        self.assertIn("estimate", basis)
        pred.update(regression_source="midweek-reported-days")
        self.assertAlmostEqual(P.apply_market_frame(pred)[0], 5.3 + 7.7 + 10.5 + 9.65 + 6.28)
        self.assertAlmostEqual(pred["market_frame_high_m"] - pred["market_frame_mid_m"], P.SUNDAY_ESTIMATE_BAND * 6.28)
        self.assertEqual(pred["market_frame_window"], "Wednesday-Sunday (5 days)")

    def test_once_sunday_is_final_the_band_closes(self):
        mid, low, high, _basis = P.midweek_reported_days_forecast(self._pred("2026-11-29"))
        self.assertEqual((low, high), (mid, mid))


if __name__ == "__main__":
    unittest.main()
