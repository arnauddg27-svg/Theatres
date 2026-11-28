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

    def test_none_before_the_first_cutoff_and_for_a_pre_friday_opener(self):
        self.assertIsNone(self._predict(datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)))
        self.assertIsNone(self._predict(datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc), overrides={"x": 1}))

    def test_combined_forecast_gives_that_row_no_weight_against_market_or_trade(self):
        base = {"logged_at": "2026-12-03T22:00:00Z", "weekend_of": "2026-12-04", "movie": "Film A",
                "headline_mid_m": "10", "forecast_stage": "presales", "market_window_compatible": "1",
                "source": "chain-presales", "poly_implied_mid_m": ""}
        market = E.ensemble_row(dict(base, poly_implied_mid_m="20"), [])
        self.assertEqual((market["ensemble_source"], market["ensemble_mid_m"], market["model_mid_m"]), ("market", 20.0, ""))
        self.assertEqual(market["seats_mid_m"], 10.0)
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

    def test_sunday_evening_us_is_still_the_playing_weekend(self):
        mon_early = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(self._call(mon_early, "2026-11-27", {"2026-11-27": ["Hexed"], "2026-12-04": ["New Film"]})[0],
                         "2026-11-27")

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

    def test_no_paper_bet_against_placeholder_prices(self):
        self.assertTrue(PT.quoted_market([{"yes_price": str(p)} for _b, p in self.QUOTED]))
        self.assertFalse(PT.quoted_market([{"yes_price": str(p)} for _b, p in self.EMPTY]))
        self.assertFalse(PT.quoted_market([{"yes_price": ""}]))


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


if __name__ == "__main__":
    unittest.main()
