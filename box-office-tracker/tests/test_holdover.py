"""2nd/3rd-weekend (holdover) collection + forecast (2026-10-31)."""
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import holdover as H  # noqa: E402
import holdover_backtest as B  # noqa: E402
import holdover_forecast as F  # noqa: E402

NOW = datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc)
EVENTS = [
    {"title": '"Clayface" 2nd Weekend Box Office', "slug": "clayface-2nd", "endDate": "2026-11-01T12:00:00Z",
     "volume": "34181"},
    {"title": "“Wildwood” 2nd Weekend Box Office", "slug": "wildwood-2nd",
     "endDate": "2026-11-01T12:00:00Z", "volume": "20869"},
    {"title": '"You Can See Everything" 3rd Weekend Box Office', "slug": "ycse-3rd",
     "endDate": "2026-11-01T12:00:00Z", "volume": "18770"},
    {"title": '"Old" 4th Weekend Box Office', "slug": "old-4th", "endDate": "2026-11-01T12:00:00Z"},
    {"title": '"Gone" 2nd Weekend Box Office', "slug": "gone", "endDate": "2026-11-01T12:00:00Z", "closed": True},
    {"title": '"Godzilla Minus Zero" Opening Weekend Box Office', "slug": "gmz",
     "endDate": "2026-11-08T12:00:00Z"},
]
SHAPE = {"drop": 0.5, "u_saturday": 1.2, "u_sunday": 1.1, "v_sunday": 0.95,
         "band_q10_q90": {"prior": [0.7, 1.3], "fri_known": [0.9, 1.15], "fri_sat_known": [0.95, 1.07]}}


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reg = os.path.join(self.tmp.name, "holdover-titles.csv")
        self.act = os.path.join(self.tmp.name, "daily.csv")

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_event_title(self):
        self.assertEqual(H.parse_event_title('"Wildwood" 2nd Weekend Box Office'), ("Wildwood", 2))
        self.assertEqual(H.parse_event_title("“X: Y” 3rd weekend box office"), ("X: Y", 3))
        self.assertIsNone(H.parse_event_title('"Wildwood" Opening Weekend Box Office'))
        self.assertIsNone(H.parse_event_title('"A" vs "B" 2nd Weekend Box Office'))

    def test_entries_weekend_opening_and_caps(self):
        rows = {r["movie"]: r for r in H.entries_from_events(EVENTS, NOW)}
        self.assertEqual(set(rows), {"Clayface", "Wildwood", "You Can See Everything"})  # 4th wk + closed out
        self.assertEqual(rows["Wildwood"]["weekend_of"], "2026-10-30")
        self.assertEqual(rows["Wildwood"]["opening_weekend_of"], "2026-10-23")
        self.assertEqual(rows["You Can See Everything"]["opening_weekend_of"], "2026-10-16")

    def test_register_is_append_only_and_deduped(self):
        new = H.register(H.entries_from_events(EVENTS, NOW), self.reg)
        self.assertEqual(len(new), 3)
        self.assertEqual(H.register(H.entries_from_events(EVENTS, NOW), self.reg), [])
        self.assertEqual([r["movie"] for r in H.entries("2026-10-30", self.reg)],
                         ["Clayface", "Wildwood", "You Can See Everything"])   # by volume

    def test_collection_titles_fill_room_after_openers(self):
        H.register(H.entries_from_events(EVENTS, NOW), self.reg)
        with mock.patch.dict(os.environ, {"HOLDOVER_COLLECTION": "1", "HOLDOVER_MAX_TRACKED_TITLES": "4"}):
            self.assertEqual(H.collection_titles("2026-10-30", ["A", "B"], self.reg, live=False),
                             ["Clayface", "Wildwood"])
            self.assertEqual(H.collection_titles("2026-10-30", [], self.reg, live=False),
                             ["Clayface", "Wildwood", "You Can See Everything"])
            self.assertEqual(H.collection_titles("2026-10-23", [], self.reg, live=False), [])
        with mock.patch.dict(os.environ, {"HOLDOVER_COLLECTION": "0"}):
            self.assertEqual(H.collection_titles("2026-10-30", [], self.reg, live=False), [])

    def test_is_holdover_registry_or_opened_earlier(self):
        H.register(H.entries_from_events(EVENTS, NOW), self.reg)
        with open(self.act, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["weekend_of", "movie_title", "day_of_week", "gross_m"])
            w.writerow(["2026-10-16", "Whalefall", "Friday", "3.1"])
            w.writerow(["2026-10-30", "Everest", "Thursday", "0.4"])
        self.assertTrue(H.is_holdover("The Clayface", "2026-10-30", self.reg, self.act))
        self.assertTrue(H.is_holdover("Whalefall", "2026-10-30", self.reg, self.act))   # opened 10-16
        self.assertFalse(H.is_holdover("Whalefall", "2026-10-16", self.reg, self.act))  # its own opening
        self.assertFalse(H.is_holdover("Everest", "2026-10-30", self.reg, self.act))
        self.assertFalse(H.is_holdover("Clayface", "2026-10-23", self.reg, self.act))
        self.assertEqual(H.without_holdovers(["Everest", "Wildwood"], "2026-10-30", path=self.reg,
                                             actuals_path=self.act), ["Everest"])


class TrackedTitlesTest(unittest.TestCase):
    def test_scraper_appends_holdovers_after_gate(self):
        import scraper
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(scraper, "LINKS_JSON", scraper.Path(os.path.join(td, "x.json"))), \
                mock.patch.object(scraper, "THEATRE_COUNTS_JSON", scraper.Path(os.path.join(td, "y.json"))), \
                mock.patch.object(scraper, "calendar_titles_for_weekend", return_value=["Everest"]), \
                mock.patch.object(scraper.holdover, "slate", return_value=(["Everest"], ["Wildwood"])) as ct:
            self.assertEqual(scraper.tracked_movie_titles_from_state("2026-10-30"), ["Everest", "Wildwood"])
            ct.assert_called_with("2026-10-30", ["Everest"])

    def test_market_holdover_displaces_small_marketless_opener(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reg = os.path.join(tmp.name, "holdover-titles.csv")
        H.register(H.entries_from_events(EVENTS, NOW), reg)
        markets = os.path.join(tmp.name, "markets.csv")
        with open(markets, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "movie_title", "notes"])
            w.writerow(["2026-10-29", "Big", "weekend_of=2026-10-30; settlement_rules=x"])
            w.writerow(["2026-10-29", "Ramayana", "weekend_of=2026-10-30"])
            w.writerow(["2026-10-22", "Tiny", "weekend_of=2026-10-23"])   # other weekend
        log = os.path.join(tmp.name, "prediction-log.csv")
        with open(log, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["logged_at", "weekend_of", "movie", "headline_mid_m"])
            w.writerow(["2026-10-30T01:00:00Z", "2026-10-30", "Tiny", "4.0"])
            w.writerow(["2026-10-30T02:00:00Z", "2026-10-30", "Tiny", "1.7"])     # latest < $3M
            w.writerow(["2026-10-30T02:00:00Z", "2026-10-30", "Mid", "2.4"])      # < $3M too
            w.writerow(["2026-10-30T02:00:00Z", "2026-10-30", "Big", "1.0"])      # has a market: protected
            w.writerow(["2026-10-30T02:00:00Z", "2026-10-30", "Ramayana: Rise of A Legend", "0.9"])
            w.writerow(["2026-10-30T02:00:00Z", "2026-10-30", "Unknown", "5.0"])
        openers = ["Big", "Ramayana: Rise of A Legend", "Unknown", "Mid", "Tiny", "Fresh"]
        kw = dict(path=reg, live=False, markets_path=markets, forecasts_path=log)
        with mock.patch.dict(os.environ, {"HOLDOVER_COLLECTION": "1", "HOLDOVER_MAX_TRACKED_TITLES": "6"}):
            kept, extra = H.slate("2026-10-30", openers, **kw)
            # Three holdovers wait; two openers are displaceable (Tiny 1.7 first,
            # then Mid 2.4). Big/Ramayana have markets, Unknown is $5M, Fresh
            # has no forecast yet: all protected.
            self.assertEqual(kept, ["Big", "Ramayana: Rise of A Legend", "Unknown", "Fresh"])
            self.assertEqual(extra, ["Clayface", "Wildwood"])
            # Room without displacement: nothing is displaced.
            kept, extra = H.slate("2026-10-30", ["Tiny"], **kw)
            self.assertEqual((kept, extra), (["Tiny"], ["Clayface", "Wildwood", "You Can See Everything"]))
        with mock.patch.dict(os.environ, {"HOLDOVER_COLLECTION": "1", "HOLDOVER_MAX_TRACKED_TITLES": "6",
                                          "HOLDOVER_DISPLACE_MIN_M": "0"}):
            kept, extra = H.slate("2026-10-30", openers, **kw)
            self.assertEqual((kept, extra), (openers, []))
        self.assertEqual(H.market_title_keys("2026-10-30", markets), {"big", "ramayana"})
        self.assertTrue(H._has_market(H.title_key("Ramayana: Rise of A Legend"), {"ramayana"}))
        self.assertFalse(H._has_market("ramayana", {"ramayanas"}))


class DedupGuardTest(unittest.TestCase):
    def test_guard_demands_holdover_links(self):
        import collect_links_dedup_guard as G
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "repo")
            os.makedirs(os.path.join(root, "box-office-tracker", "data"))
            H.register(H.entries_from_events(EVENTS, NOW), os.path.join(root, G.HOLDOVER_TITLES_PATH))
            with mock.patch.dict(os.environ, {"HOLDOVER_COLLECTION": "1"}), \
                    mock.patch.object(H, "refresh", return_value=[]), \
                    mock.patch.object(G, "_calendar_titles_to_demand", return_value=["Everest"]), \
                    mock.patch.object(G, "_csv_market_titles", return_value=[]):
                active = G._active_movie_titles(G.Path(root), "2026-10-30", "2026-10-27")
            self.assertEqual(active, ["Everest", "Clayface", "Wildwood", "You Can See Everything"])


class CensusCoverageTest(unittest.TestCase):
    def test_holdover_days_before_registration_are_skipped(self):
        import census_coverage as CC
        with tempfile.TemporaryDirectory() as td:
            reg = os.path.join(td, "holdover-titles.csv")
            H.register(H.entries_from_events(EVENTS, NOW), reg)          # first_seen 2026-10-31
            with open(os.path.join(td, "daily-actual-overrides.csv"), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["weekend_of", "movie_title", "day_of_week", "gross_m"])
                for day in ("Thursday", "Friday", "Saturday"):
                    w.writerow(["2026-10-30", "Clayface", day, "3.0"])
                    w.writerow(["2026-10-30", "Everest", day, "0.5"])
            with mock.patch.object(CC, "DATA", td):
                rep = CC.reported("2026-10-30", registry=reg)
        self.assertEqual(sorted(d for (m, d) in rep if m == "Clayface"), ["Saturday"])
        self.assertEqual(sorted(d for (m, d) in rep if m == "Everest"), ["Friday", "Saturday", "Thursday"])


class ForecastTest(unittest.TestCase):
    O = {"Thursday": 1.32, "Friday": 3.03, "Saturday": 4.2, "Sunday": 3.71}

    def test_prior_uses_whole_base_weekend(self):
        mid, low, high, stage, _ = F.forecast(self.O, {}, SHAPE)
        self.assertEqual(stage, "prior")
        self.assertAlmostEqual(mid, (1.32 + 3.03 + 4.2 + 3.71) * 0.5)
        self.assertAlmostEqual(low, mid * 0.7)

    def test_friday_known_shapes_the_weekend(self):
        mid, low, high, stage, day = F.forecast(self.O, {"Friday": 2.4}, SHAPE)
        r = 2.4 / 3.03
        self.assertEqual(stage, "fri_known")
        self.assertAlmostEqual(day["Saturday"], 4.2 * r * 1.2)
        self.assertAlmostEqual(day["Sunday"], 3.71 * r * 1.1)
        self.assertAlmostEqual(mid, 2.4 + day["Saturday"] + day["Sunday"])
        self.assertAlmostEqual(high, mid * 1.15)

    def test_saturday_anchors_sunday_and_band_follows_reported_days(self):
        mid, low, high, stage, day = F.forecast(self.O, {"Friday": 2.4, "Saturday": 3.6}, SHAPE,
                                                band_days={"Friday": 2.4})
        self.assertEqual(stage, "fri_sat_known")
        self.assertAlmostEqual(day["Sunday"], 3.71 * (3.6 / 4.2) * 0.95)
        self.assertAlmostEqual(low, mid * 0.9)          # Saturday from census: fri_known band
        _, low2, high2, stage2, _ = F.forecast(self.O, {"Friday": 1, "Saturday": 1, "Sunday": 1}, SHAPE)
        self.assertEqual((stage2, low2, high2), ("all_known", 3, 3))

    def test_missing_base_day_gives_no_forecast(self):
        self.assertIsNone(F.forecast({"Friday": 1, "Saturday": 1}, {"Friday": 1}, SHAPE))

    def test_table_days_split_previews_only_on_openings(self):
        daily = {date(2026, 10, 22): ("P", 1.32), date(2026, 10, 23): ("3", 4.35),
                 date(2026, 10, 24): ("3", 4.2), date(2026, 10, 25): ("3", 3.71),
                 date(2026, 10, 29): ("3", 1.4), date(2026, 10, 30): ("3", 2.39)}
        self.assertEqual(F.table_days(daily, "2026-10-23", opening=True),
                         {"Thursday": 1.32, "Friday": 3.03, "Saturday": 4.2, "Sunday": 3.71})
        self.assertEqual(F.table_days(daily, "2026-10-30"), {"Friday": 2.39})

    def test_census_ratio_needs_matched_theatres(self):
        base = {"Saturday": {("CNMK", f"t{i}"): 100.0 for i in range(150)}}
        cur = {"Saturday": {("CNMK", f"t{i}"): 40.0 for i in range(120)} | {("AMC", "new"): 999.0}}
        ratio, chains, n = F.census_ratios(base, cur)["Saturday"]
        self.assertAlmostEqual(ratio, 0.4)
        self.assertEqual((chains, n), (["CNMK"], 120))
        few = {"Saturday": {("CNMK", f"t{i}"): 40.0 for i in range(F.MIN_CENSUS_THEATRES - 1)}}
        self.assertEqual(F.census_ratios(base, few), {})

    def test_census_is_shadow_not_headline_by_default(self):
        self.assertFalse(F.census_headline())
        with mock.patch.dict(os.environ, {"HOLDOVER_CENSUS_HEADLINE": "1"}):
            self.assertTrue(F.census_headline())
        # headline and census-shadow rows dedup independently in the log
        with tempfile.TemporaryDirectory() as td:
            log = os.path.join(td, "log.csv")
            base = {"weekend_of": "2026-11-06", "movie": "Wildwood", "weekend_num": "3",
                    "headline_mid_m": "6.0", "forecast_stage": "fri_known", "days_actual": "Friday",
                    "days_census": "", "logged_at": "2026-11-08T07:00:00Z", "model_version": F.MODEL_VERSION}
            shadow = {**base, "headline_mid_m": "3.6", "forecast_stage": "fri_sat_known",
                      "days_census": "Saturday", "model_version": F.CENSUS_MODEL_VERSION}
            self.assertEqual(F.append_log([base, shadow], log), 2)
            self.assertEqual(F.append_log([base, shadow], log), 0)      # both unchanged
            self.assertEqual(F.append_log([{**shadow, "headline_mid_m": "3.9"}], log), 1)
            self.assertEqual(F.append_log([base], log), 0)              # headline still unchanged

    def _rows(self, headline, counted):
        entry = {"weekend_of": "2027-01-01", "movie": "Film", "weekend_num": "3", "opening_weekend_of": "2026-12-18"}
        with mock.patch.object(F, "film_forecast", side_effect=lambda e, s, census=True: dict(counted if census else headline)), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            return F.weekend_rows([entry], {}, "t1", False)

    def test_the_count_leads_until_a_day_is_reported(self):
        prior = {"weekend_of": "2027-01-01", "movie": "Film", "weekend_num": 3, "base": "wk2", "base_m": 117.6,
                 "headline_mid_m": 105.9, "headline_low_m": 70.1, "headline_high_m": 140.6, "day_m": "",
                 "forecast_stage": "prior", "days_actual": "", "days_census": "", "model_version": F.MODEL_VERSION}
        counted = {**prior, "headline_mid_m": 55.0, "forecast_stage": "fri_known", "days_census": "Friday"}
        rows = self._rows(prior, counted)
        self.assertEqual([(r["headline_mid_m"], r["days_census"], r["model_version"]) for r in rows],
                         [(55.0, "Friday", F.MODEL_VERSION)])
        # a reported Friday keeps the headline; the counted Saturday is the shadow
        friday = {**prior, "headline_mid_m": 56.0, "forecast_stage": "fri_known", "days_actual": "Friday"}
        both = {**friday, "headline_mid_m": 50.0, "forecast_stage": "fri_sat_known", "days_census": "Saturday"}
        rows = self._rows(friday, both)
        self.assertEqual([(r["headline_mid_m"], r["model_version"]) for r in rows],
                         [(56.0, F.MODEL_VERSION), (50.0, F.CENSUS_MODEL_VERSION)])
        # nothing counted: the pre-weekend call stands alone
        self.assertEqual([r["headline_mid_m"] for r in self._rows(prior, prior)], [105.9])

    def test_a_platform_release_gets_no_pre_weekend_call(self):
        prior = {"weekend_of": "2027-01-08", "movie": "Film", "weekend_num": 3, "base": "opening", "base_m": 0.5, "opening_m": 0.5,
                 "headline_mid_m": 0.16, "headline_low_m": 0.08, "headline_high_m": 0.27, "day_m": "",
                 "forecast_stage": "prior", "days_actual": "", "days_census": "", "model_version": F.MODEL_VERSION}
        self.assertEqual(self._rows(prior, prior), [])
        # a wide film whose last weekend fell under the floor keeps its call
        wide = {**prior, "opening_m": 9.0, "base_m": 2.5, "headline_mid_m": 1.5}
        self.assertEqual([r["headline_mid_m"] for r in self._rows(wide, wide)], [1.5])
        friday = {**prior, "forecast_stage": "fri_known", "days_actual": "Friday", "headline_mid_m": 6.0}
        self.assertEqual([r["headline_mid_m"] for r in self._rows(friday, friday)], [6.0])

    def test_log_skips_unchanged_rows(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "log.csv")
            row = {"logged_at": "t1", "weekend_of": "2026-10-30", "movie": "Wildwood", "headline_mid_m": 9.8,
                   "forecast_stage": "fri_known", "days_actual": "Friday", "days_census": ""}
            self.assertEqual(F.append_log([row], path), 1)
            self.assertEqual(F.append_log([dict(row, logged_at="t2")], path), 0)
            self.assertEqual(F.append_log([dict(row, logged_at="t3", headline_mid_m=9.1)], path), 1)


class BacktestShapeTest(unittest.TestCase):
    def test_film_weekends_and_estimates(self):
        daily = {date(2026, 10, 22): ("P", 1.0), date(2026, 10, 23): ("1", 5.0),
                 date(2026, 10, 24): ("1", 4.0), date(2026, 10, 25): ("1", 3.0),
                 date(2026, 10, 30): ("1", 2.0), date(2026, 10, 31): ("1", 3.0),
                 date(2026, 11, 1): ("1", 2.0)}
        w = B.film_weekends(daily, opening_m=13.0)
        self.assertEqual(w[1], {"Friday": 4.0, "Saturday": 4.0, "Sunday": 3.0, "previews": 1.0})
        self.assertNotIn(3, w)
        self.assertIsNone(B.film_weekends(daily, opening_m=30.0))          # disagrees with comps
        est = B.estimates(w[1], w[2], dict(SHAPE))
        self.assertAlmostEqual(est["prior"], 12.0 * 0.5)
        self.assertAlmostEqual(est["fri_known"], 2.0 + 4.0 * 0.5 * 1.2 + 3.0 * 0.5 * 1.1)
        self.assertAlmostEqual(est["fri_sat_known"], 5.0 + 3.0 * 0.75 * 0.95)


if __name__ == "__main__":
    unittest.main()


class CensusBaseTest(unittest.TestCase):
    """2026-11-01: You Can See Everything (wk 3, 855 -> 3,243 theatres) was
    census-read against its OPENING weekend: $7.0M vs a $10-12M market."""

    def _actuals(self, td):
        path = os.path.join(td, "actuals.csv")
        with open(path, "w") as f:
            f.write("weekend_of,movie_title,day,gross_m\n")
        return path

    def test_census_is_read_against_the_base_weekend(self):
        from unittest.mock import patch
        daily = {date(2026, 10, 15): ("P", 1.75), date(2026, 10, 16): ("1", 5.54),
                 date(2026, 10, 17): ("1", 5.21), date(2026, 10, 18): ("1", 4.85),
                 date(2026, 10, 23): ("1", 5.5), date(2026, 10, 24): ("1", 7.0),
                 date(2026, 10, 25): ("1", 6.2), date(2026, 10, 30): ("2", 3.57)}
        calls = []

        def census(weekend_of, movie):
            calls.append(weekend_of)
            per = {"2026-10-23": 100.0, "2026-10-30": 60.0}.get(weekend_of, 300.0)
            return {"Saturday": {("CNMK", f"t{i}"): per for i in range(150)}}

        entry = {"weekend_of": "2026-10-30", "movie": "Film", "weekend_num": "3",
                 "opening_weekend_of": "2026-10-16"}
        with tempfile.TemporaryDirectory() as td, \
                patch.object(F, "fetch_daily", return_value=daily), \
                patch.object(F, "census_by_theatre", census), \
                patch.object(F, "theatre_counts", return_value=None):
            row = F.film_forecast(entry, {"1-3": SHAPE, "2-3": SHAPE}, actuals_path=self._actuals(td))
        self.assertEqual((row["base"], row["days_census"]), ("wk2", "Saturday"))
        self.assertIn("Sat=4.200", row["day_m"])          # weekend-2 Saturday 7.0 x 0.6
        self.assertEqual(sorted(set(calls)), ["2026-10-23", "2026-10-30"])

    def test_expansion_voids_the_census(self):
        from unittest.mock import patch
        daily = {date(2026, 10, 22): ("P", 1.0), date(2026, 10, 23): ("1", 5.0),
                 date(2026, 10, 24): ("1", 6.0), date(2026, 10, 25): ("1", 4.0),
                 date(2026, 10, 30): ("2", 3.0)}
        entry = {"weekend_of": "2026-10-30", "movie": "Film", "weekend_num": "2",
                 "opening_weekend_of": "2026-10-23"}
        with tempfile.TemporaryDirectory() as td, \
                patch.object(F, "fetch_daily", return_value=daily), \
                patch.object(F, "census_by_theatre", side_effect=AssertionError("must not read")), \
                patch.object(F, "theatre_counts", return_value=(855.0, 3243.0)):
            row = F.film_forecast(entry, {"1-2": SHAPE}, actuals_path=self._actuals(td))
        self.assertEqual((row["base"], row["days_census"], row["forecast_stage"]), ("opening", "", "fri_known"))

    def test_theatre_counts_reads_metadata_and_counts_file(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            meta = os.path.join(td, "meta.csv")
            with open(meta, "w") as f:
                f.write("movie,weekend_of,national_theatre_count\nThe Film,2026-10-16,855\nThe Film,2026-10-23,\n")
            counts = os.path.join(td, "counts.json")
            with open(counts, "w") as f:
                json.dump({"Film": 3243, "_updated": "x"}, f)
            self.assertEqual(F.theatre_counts("film", "2026-10-16", meta, counts), (855.0, 3243.0))
            self.assertIsNone(F.theatre_counts("film", "2026-10-23", meta, counts))
            self.assertIsNone(F.theatre_counts("other", "2026-10-16", meta, counts))


class WeekdayForecastTest(unittest.TestCase):
    """2026-12-05: before the weekend, the week's own Thursday (Wednesday
    before it is out) replaces 'base weekend x the median drop'."""
    FIT = {"1-2": {"school": {"Thursday": {"a": 0.9, "b": 0.6, "n": 100, "band_q10_q90": [0.8, 1.25]}},
                   "all": {"Thursday": {"a": 0.4, "b": 0.45, "n": 170, "band_q10_q90": [0.78, 1.25]},
                           "Wednesday": {"a": 0.4, "b": 0.47, "n": 170, "band_q10_q90": [0.77, 1.3]}}},
           "2-3": {"all": {"Thursday": {"a": 0.25, "b": 0.35, "n": 170, "band_q10_q90": [0.78, 1.28]}}}}

    def test_thursday_first_then_wednesday_season_line_then_all(self):
        import math
        daily = {date(2026, 10, 21): ("2", 0.9), date(2026, 10, 22): ("2", 0.7)}
        mid, low, high, stage, day, gross = F.weekday_forecast(20.0, daily, "2026-10-23", "1-2", self.FIT)
        self.assertEqual((stage, day, gross), ("thu_known", "Thursday", 0.7))
        self.assertAlmostEqual(mid, 20.0 * math.exp(0.9 + 0.6 * math.log(0.7 / 20.0)))          # the school line
        self.assertAlmostEqual((low / mid, high / mid), (0.8, 1.25))
        del daily[date(2026, 10, 22)]                                                            # Thursday not out yet
        mid, _, _, stage, day, _ = F.weekday_forecast(20.0, daily, "2026-10-23", "1-2", self.FIT)
        self.assertEqual((stage, day), ("wed_known", "Wednesday"))
        self.assertAlmostEqual(mid, 20.0 * math.exp(0.4 + 0.47 * math.log(0.9 / 20.0)))         # no school line: all
        # no line for Wednesday before a 3rd weekend, no pair, no weekday: the old prior stands
        self.assertIsNone(F.weekday_forecast(20.0, daily, "2026-10-23", "2-3", self.FIT))
        self.assertIsNone(F.weekday_forecast(20.0, daily, "2026-10-23", "1-3", self.FIT))
        self.assertIsNone(F.weekday_forecast(20.0, {}, "2026-10-23", "1-2", self.FIT))
        self.assertEqual(["school", "summer", "summer", "holiday", "holiday", "school"],
                         [F.weekday_season(d) for d in ("2026-10-23", "2026-05-22", "2026-08-14", "2026-11-27",
                                                        "2026-12-18", "2027-01-08")])

    def _row(self, daily, entry, fit=None):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(F, "fetch_daily", return_value=daily), \
                mock.patch.object(F, "load_weekday", return_value=self.FIT if fit is None else fit), \
                mock.patch.object(F, "census_by_theatre", return_value={}), \
                mock.patch.object(F, "theatre_counts", return_value=None):
            path = os.path.join(td, "actuals.csv")
            with open(path, "w") as f:
                f.write("weekend_of,movie_title,day,gross_m\n")
            return F.film_forecast(entry, {"1-2": SHAPE, "2-3": SHAPE}, actuals_path=path)

    OPENING = {date(2026, 10, 15): ("P", 1.0), date(2026, 10, 16): ("1", 6.0),
               date(2026, 10, 17): ("1", 6.0), date(2026, 10, 18): ("1", 4.0)}
    ENTRY = {"weekend_of": "2026-10-23", "movie": "Film", "weekend_num": "2", "opening_weekend_of": "2026-10-16"}

    def test_film_forecast_uses_the_weekday_until_a_day_of_the_weekend_is_known(self):
        import math
        prior = self._row(dict(self.OPENING), self.ENTRY)
        self.assertEqual((prior["forecast_stage"], prior["headline_mid_m"]), ("prior", 8.0))      # 16.0 x 0.5
        held = self._row({**self.OPENING, date(2026, 10, 22): ("2", 0.7)}, self.ENTRY)
        self.assertEqual(held["forecast_stage"], "thu_known")
        self.assertAlmostEqual(held["headline_mid_m"], 16.0 * math.exp(0.9 + 0.6 * math.log(0.7 / 16.0)), places=3)
        self.assertIn("held to this Thursday's $0.70M", held["base"])
        self.assertLess(held["headline_low_m"], held["headline_mid_m"])
        # once Friday is reported the day shape takes over
        friday = self._row({**self.OPENING, date(2026, 10, 22): ("2", 0.7), date(2026, 10, 23): ("2", 2.5)}, self.ENTRY)
        self.assertEqual(friday["forecast_stage"], "fri_known")
        # no fitted lines on file: the old prior
        self.assertEqual(self._row({**self.OPENING, date(2026, 10, 22): ("2", 0.7)}, self.ENTRY, fit={})["forecast_stage"],
                         "prior")

    def test_the_weekend_after_thanksgiving_waits_for_thursday(self):
        """Against a Thanksgiving base Wednesday's line misses by more than the
        holiday prior (28.7% vs 19.8%, 7 films); Thursday's does not (13.4%)."""
        opening = {date(2026, 11, 27): ("1", 8.0), date(2026, 11, 28): ("1", 7.0), date(2026, 11, 29): ("1", 5.0)}
        entry = {"weekend_of": "2026-12-04", "movie": "Film", "weekend_num": "2", "opening_weekend_of": "2026-11-27"}
        holiday = {"thanksgiving": {"base": {"drop": 0.8}}}
        with mock.patch.object(F, "load_holiday", return_value=holiday):
            wednesday = self._row({**opening, date(2026, 12, 2): ("2", 0.6)}, entry)
            thursday = self._row({**opening, date(2026, 12, 2): ("2", 0.6), date(2026, 12, 3): ("2", 0.5)}, entry)
        self.assertEqual(wednesday["forecast_stage"], "prior")
        self.assertIn("thanksgiving-base", wednesday["base"])
        self.assertEqual(thursday["forecast_stage"], "thu_known")
        # an ordinary weekend still reads Wednesday
        self.assertEqual(self._row({**self.OPENING, date(2026, 10, 21): ("2", 0.9)}, self.ENTRY)["forecast_stage"],
                         "wed_known")
        self.assertIsNone(F.weekday_forecast(20.0, {date(2026, 10, 21): ("2", 0.9)}, "2026-10-23", "1-2", self.FIT,
                                             days=("Thursday",)))

    def test_backtest_line_recovers_a_known_relation_and_drops_one_that_adds_nothing(self):
        import math
        rows = [{"film": i, "friday": f"2025-03-{1 + i % 28:02d}", "season": "school", "base": 10.0 + i,
                 "Thursday": 0.2 + 0.01 * i, "target": (10.0 + i) * math.exp(0.5 + 0.6 * math.log((0.2 + 0.01 * i) / (10.0 + i)))}
                for i in range(40)]
        line = B.weekday_line(rows, "Thursday")
        self.assertAlmostEqual(line["a"], 0.5, places=6)
        self.assertAlmostEqual(line["b"], 0.6, places=6)
        self.assertAlmostEqual(B.weekday_estimate(line, 20.0, 0.5), 20.0 * math.exp(0.5 + 0.6 * math.log(0.5 / 20.0)))
        self.assertIsNone(B.weekday_line(rows[:10], "Thursday"))            # too few films
        self.assertIsNone(B.weekday_line(rows, "Wednesday"))                # no such day
        with mock.patch.object(B, "weekday_rows", side_effect=lambda films, n, b: rows if (b, n) == (1, 2) else []):
            fitted = B.weekday_fit([])
        self.assertEqual(list(fitted), ["1-2"])
        self.assertEqual(fitted["1-2"]["school"]["Thursday"]["n"], 40)
        flat = [dict(r, target=r["base"] * 0.5) for r in rows]             # the weekday says nothing the drop does not
        with mock.patch.object(B, "weekday_rows", side_effect=lambda films, n, b: flat if (b, n) == (1, 2) else []):
            self.assertEqual(B.weekday_fit([]), {})


class FamilyHoldoverTest(unittest.TestCase):
    """2026-12-07: Hexed wk 2 (Saturday 2.24x its Friday) was called $5.29M
    from Friday for $7.20M. Family films get their own Thanksgiving
    multipliers and a multiplier on the school-season weekday line."""
    SHAPE = {"u_saturday": 1.2, "u_sunday": 1.15, "v_sunday": 0.95, "drop": 0.45}
    HOLIDAY = {"thanksgiving": {"base": {"u_saturday": 1.7, "u_sunday": 1.8, "v_sunday": 1.1, "drop": 0.84,
                                         "by_audience": {"family": {"u_saturday": 1.8, "u_sunday": 2.1, "v_sunday": 1.08,
                                                                    "drop": 1.0},
                                                         "other": {"u_saturday": 1.5, "u_sunday": 1.6, "v_sunday": 1.12,
                                                                   "drop": 0.78}}}}}

    def test_thanksgiving_multipliers_by_audience(self):
        fam, label = F.holiday_shape(self.SHAPE, "2026-11-27", "2026-12-04", self.HOLIDAY, audience="broad_family")
        self.assertEqual(label, "thanksgiving-base")
        self.assertAlmostEqual(fam["u_saturday"], 1.2 * 1.8)
        other, _ = F.holiday_shape(self.SHAPE, "2026-11-27", "2026-12-04", self.HOLIDAY, audience="broad_legacy")
        self.assertAlmostEqual(other["u_saturday"], 1.2 * 1.5)
        pooled, _ = F.holiday_shape(self.SHAPE, "2026-11-27", "2026-12-04", self.HOLIDAY)
        self.assertAlmostEqual(pooled["u_saturday"], 1.2 * 1.7)                  # audience unknown: pooled

    def test_family_multiplier_on_the_weekday_line(self):
        import math
        fit = {"2-3": {"school": {"Thursday": {"a": 0.8, "b": 0.6, "n": 140, "band_q10_q90": [0.7, 1.35],
                                               "family_multiplier": 1.3}}}}
        daily = {date(2026, 12, 10): ("5", 0.5)}
        plain = F.weekday_forecast(7.2, daily, "2026-12-11", "2-3", fit, audience="fan_driven")[0]
        self.assertAlmostEqual(plain, 7.2 * math.exp(0.8 + 0.6 * math.log(0.5 / 7.2)))
        fam = F.weekday_forecast(7.2, daily, "2026-12-11", "2-3", fit, audience="broad_family")
        self.assertAlmostEqual(fam[0], plain * 1.3)
        self.assertAlmostEqual(fam[1] / fam[0], 0.7)                             # band scales with it
        self.assertAlmostEqual(F.weekday_forecast(7.2, daily, "2026-12-11", "2-3", fit)[0], plain)

    def test_extra_comps_hold_the_thanksgiving_family_openers(self):
        rows = B.extra_comp_rows()
        movies = {r["movie"] for r in rows}
        self.assertTrue({"Encanto", "Strange World", "Wish", "Moana 2", "Zootopia 2"} <= movies)
        self.assertTrue(all(r["audience_type"] == "broad_family" and r["weekend_of"] for r in rows))
        comps = {r["movie"] for r in csv.DictReader(open(B.COMPS_CSV))}
        self.assertFalse(movies & comps)                                         # never duplicated

    def test_the_shape_file_splits_the_weekend_after_thanksgiving(self):
        base = F.load_holiday()["thanksgiving"]["base"]["by_audience"]
        self.assertGreater(base["family"]["u_saturday"], base["other"]["u_saturday"])
        self.assertGreaterEqual(base["family"]["n_films"], 5)
        bt = base["family"]["backtest_mean_abs_pct"]
        self.assertLess(bt["holiday"]["fri_known"], bt["ordinary"]["fri_known"])
        line = F.load_weekday()["2-3"]["school"]["Thursday"]
        self.assertGreater(line["family_multiplier"], 1.0)
        for before, after, _n in line["family_backtest_mean_abs_pct"].values():
            self.assertLess(after, before)
        self.assertNotIn("family_multiplier", F.load_weekday()["2-3"]["school"]["Wednesday"])   # failed the gate

    def test_audience_lookup(self):
        self.assertEqual(F.audience_group("broad_family"), "family")
        self.assertEqual(F.audience_group(""), "other")
        self.assertEqual(F.movie_audience("Hexed"), "broad_family")
        self.assertEqual(F.movie_audience("No Such Film 1999"), "")


class RecentOpeningsTest(unittest.TestCase):
    """2026-12-07: historical-comps.csv stops at 2025, so the holdover fits
    never saw a 2026 film; this year's openings come from calibration.json."""

    def test_rows_from_the_calibration_history(self):
        hist = {"history": [
            {"movie": "Big", "weekend_of": "2026-11-20", "actual_total": 119.3},
            {"movie": "Big", "weekend_of": "2026-11-20", "actual_total": 119.3},      # logged twice: once
            {"movie": "Small", "weekend_of": "2026-11-20", "actual_total": 2.1},      # under the $3M floor
            {"movie": "Blank", "weekend_of": "2026-11-20", "actual_total": None},
            {"movie": "", "weekend_of": "2026-11-20", "actual_total": 9.0}]}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "calibration.json")
            with open(path, "w") as f:
                json.dump(hist, f)
            self.assertEqual(B.recent_rows(path), [{"movie": "Big", "release_year": "2026",
                                                    "opening_weekend_m": "119.3", "weekend_of": "2026-11-20",
                                                    "audience_type": ""}])
            self.assertEqual(B.recent_rows(os.path.join(td, "missing.json")), [])

    def test_a_platform_release_is_read_from_its_wide_opening(self):
        """I Play Rocky's table starts 2026-11-06 (limited); it went wide 11-20."""
        daily = {date(2026, 11, 6): ("-", 0.17), date(2026, 11, 7): ("-", 0.10), date(2026, 11, 8): ("-", 0.07),
                 date(2026, 11, 19): ("P", 0.02), date(2026, 11, 20): ("2", 3.82), date(2026, 11, 21): ("2", 3.27),
                 date(2026, 11, 22): ("2", 2.26)}
        self.assertIsNone(B.film_weekends(daily, 9.35))                                # first Friday: 0.34 vs 9.35
        w = B.film_weekends(daily, 9.35, friday=date(2026, 11, 20))
        self.assertAlmostEqual(w[1]["Friday"], 3.80)                                   # previews out
        self.assertAlmostEqual(w[1]["previews"], 0.02)


class GradeLogTest(unittest.TestCase):
    def test_bracket_bounds(self):
        self.assertEqual(F.bracket_bounds("10m-12m"), (10.0, 12.0))
        self.assertEqual(F.bracket_bounds("7-9M"), (7.0, 9.0))
        self.assertEqual(F.bracket_bounds("<5M"), (0.0, 5.0))
        self.assertEqual(F.bracket_bounds("20M+"), (20.0, float("inf")))
        self.assertIsNone(F.bracket_bounds(""))

    def test_grades_last_row_per_stage_once_the_weekend_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            log = os.path.join(td, "log.csv")
            fields = F.LOG_FIELDS + ["poly_favorite", "poly_favorite_prob"]
            base = {k: "" for k in fields}
            base.update(weekend_of="2026-10-30", movie="Clayface", weekend_num="2", model_version="holdover-v1",
                        poly_favorite="10m-12m", poly_favorite_prob="0.6")
            rows = [dict(base, logged_at="t1", forecast_stage="fri_known", headline_mid_m="10.6", headline_low_m="9.2", headline_high_m="12.2"),
                    dict(base, logged_at="t2", forecast_stage="fri_sat_known", days_census="Saturday", headline_mid_m="9.0", headline_low_m="8.5", headline_high_m="11.3"),
                    dict(base, logged_at="t3", forecast_stage="fri_sat_known", days_census="Saturday", headline_mid_m="9.85", headline_low_m="8.54", headline_high_m="11.34"),
                    dict(base, logged_at="t1", movie="Wildwood", forecast_stage="fri_known", headline_mid_m="9.8", headline_low_m="8.5", headline_high_m="11.3")]
            with open(log, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields)
                w.writeheader()
                w.writerows(rows)
            actuals = os.path.join(td, "actuals.csv")
            with open(actuals, "w") as f:
                f.write("weekend_of,movie_title,day_of_week,gross_m,source,status,as_of_date,notes\n")
                for day, g in (("Friday", 3.25), ("Saturday", 4.0), ("Sunday", 2.75)):
                    f.write(f"2026-10-30,Clayface,{day},{g},x,reported,2026-11-03,\n")
                f.write("2026-10-30,Wildwood,Friday,2.39,x,reported,2026-11-01,\n")
            out = os.path.join(td, "grades.csv")
            with mock.patch("sys.stdout", new=io.StringIO()):
                graded = F.grade_log(log, actuals, out, now=datetime(2026, 11, 3, tzinfo=timezone.utc))
            self.assertEqual([(g["movie"], g["forecast_stage"], g["forecast_m"], g["actual_m"]) for g in graded],
                             [("Clayface", "fri_known", 10.6, 10.0), ("Clayface", "fri_sat_known", 9.85, 10.0)])
            self.assertEqual((graded[0]["error_pct"], graded[0]["in_band"], graded[0]["poly_favorite_hit"]), (6.0, "yes", "yes"))
            self.assertEqual((graded[1]["error_pct"], graded[1]["days_census"], graded[1]["logged_at"]), (-1.5, "Saturday", "t3"))
            with open(out) as f:
                self.assertEqual(len(list(csv.DictReader(f))), 2)
            # re-running regenerates, never appends
            with mock.patch("sys.stdout", new=io.StringIO()):
                F.grade_log(log, actuals, out)
            with open(out) as f:
                self.assertEqual(len(list(csv.DictReader(f))), 2)


class UpcomingWeekendForecastTest(unittest.TestCase):
    """A holdover market is listed the Wednesday/Thursday before its weekend:
    the 'prior' call must not wait for Friday (audit 2026-11-12)."""

    def test_default_weekends_are_the_one_in_play_and_the_next(self):
        for now, want in ((datetime(2026, 11, 12, 6, 0, tzinfo=timezone.utc), ["2026-11-06", "2026-11-13"]),   # Thursday
                          (datetime(2026, 11, 13, 7, 59, tzinfo=timezone.utc), ["2026-11-06", "2026-11-13"]),  # Fri before 08Z
                          (datetime(2026, 11, 13, 8, 0, tzinfo=timezone.utc), ["2026-11-13", "2026-11-20"]),
                          (datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc), ["2026-11-13", "2026-11-20"])):  # Monday
            self.assertEqual(want, F.default_weekends(now), now)

    def test_main_forecasts_the_upcoming_weekend_too(self):
        entry = {"weekend_of": "2026-11-13", "movie": "The Cat in the Hat", "weekend_num": "2",
                 "opening_weekend_of": "2026-11-06"}
        row = {"weekend_of": "2026-11-13", "movie": "The Cat in the Hat", "weekend_num": 2, "base": "opening",
               "base_m": 20.0, "headline_mid_m": 9.1, "headline_low_m": 6.5, "headline_high_m": 12.3,
               "forecast_stage": "prior", "days_actual": "", "days_census": "", "day_m": ""}
        logged = []
        with mock.patch.object(F, "default_weekends", return_value=["2026-11-06", "2026-11-13"]), \
                mock.patch.object(F.holdover, "entries", side_effect=lambda w: [entry] if w == "2026-11-13" else []), \
                mock.patch.object(F, "load_shape", return_value={}), \
                mock.patch.object(F, "film_forecast", side_effect=lambda e, shape, census=True: dict(row)), \
                mock.patch.object(F, "append_log", side_effect=logged.extend), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(0, F.main([]))
        self.assertEqual([("2026-11-13", "The Cat in the Hat", "prior")],
                         [(r["weekend_of"], r["movie"], r["forecast_stage"]) for r in logged])



class CensusListedScalingTest(unittest.TestCase):
    """2026-12-05: Cinemark's census went from about 80% of the listed showings
    to about 97%. A theatre's sum on a weekend counted at 80% against one
    counted at 97% reads +21% that no ticket explains, so each Cinemark
    theatre-day is scaled to its listed showings."""

    WEEKENDS = ("2026-12-04", "2026-12-11")

    def _lane(self, weekend, theatre, n, seats, movie="The Film", day=1, chain_rows=None):
        date = (datetime.strptime(weekend, "%Y-%m-%d") + F.timedelta(days=day)).strftime("%Y-%m-%d")
        return [{"weekend_of": weekend, "row_kind": "post-show-census", "show_date": date, "movie_title": movie,
                 "theatre_name": theatre, "showtime_id": f"{date} {10 + i}:00", "reserved_seats": str(seats),
                 "snapshot_time": "2026-12-20T10:00:00+00:00"} for i in range(n)]

    def _links(self, weekend, theatre, n, movie="The Film", day=1):
        date = (datetime.strptime(weekend, "%Y-%m-%d") + F.timedelta(days=day)).strftime("%Y-%m-%d")
        return [{"weekend_of": weekend, "theatre_name": theatre, "movie_title": movie, "show_date": date,
                 "sdate": f"{date} {10 + i}:00", "href": f"https://c/{theatre}/{movie}/{date}/{i}"} for i in range(n)]

    def _read(self, lanes, links, weekend, movie="The Film"):
        import chain_census as C
        import chain_forecast
        import predict as P
        with mock.patch.object(C, "_lane_rows", lambda chain, wk: [r for r in lanes.get(chain, []) if r["weekend_of"] == wk]), \
                mock.patch.object(C, "_links_rows", lambda wk: [r for r in links if r["weekend_of"] == wk]), \
                mock.patch.object(C, "_price", lambda row, wk, rank=None: 10.0), \
                mock.patch.object(P, "load_seat_data", return_value={}), \
                mock.patch.object(chain_forecast, "last_complete_date", return_value="2026-12-31"):
            return F.census_by_theatre(weekend, movie)

    def test_one_theatre_day(self):
        scale = F.scale_theatre_to_listed
        self.assertEqual(scale(800.0, 8, 10, 0.5), 1000.0)       # 8 of 10 counted
        self.assertEqual(scale(500.0, 5, 10, 0.5), 1000.0)       # exactly half still stands for the day
        self.assertIsNone(scale(400.0, 4, 10, 0.5))              # under half: left out
        self.assertEqual(scale(800.0, 10, 10, 0.5), 800.0)       # everything counted
        self.assertEqual(scale(800.0, 11, 10, 0.5), 800.0)       # a showing the listing lacks
        self.assertEqual(scale(800.0, 8, None, 0.5), 800.0)      # no listing on file: as read
        self.assertEqual(scale(800.0, 8, 0, 0.5), 800.0)

    def test_listing_is_per_theatre_film_and_day(self):
        import chain_census as C
        wk = "2026-12-04"
        links = (self._links(wk, "A", 3) + self._links(wk, "A", 3)                      # seen twice: 3 showings
                 + self._links(wk, "A", 5, movie="Other") + self._links(wk, "A", 2, day=2)
                 + [{"weekend_of": wk, "theatre_name": "B", "movie_title": "the film", "show_date": "",
                     "sdate": "2026-12-05 21:00", "href": "https://c/B/late"},
                    {"weekend_of": wk, "theatre_name": "B", "movie_title": "The Film", "show_date": "2026-12-05",
                     "sdate": "2026-12-05 22:00", "href": ""}])
        with mock.patch.object(C, "_links_rows", lambda w: links):
            got = F.cinemark_listed(wk, "The Film", {"2026-12-05", "2026-12-06"})
        self.assertEqual(got, {("2026-12-05", "A"): 3, ("2026-12-06", "A"): 2, ("2026-12-05", "B"): 1})

    def test_cinemark_theatres_are_scaled_and_other_chains_left_alone(self):
        wk = "2026-12-04"
        reread = dict(self._lane(wk, "A", 1, 99)[0], snapshot_time="2026-12-01T00:00:00+00:00")   # older read
        lanes = {"CNMK": (self._lane(wk, "A", 8, 10) + [reread]         # 8 of 10 listed, 10 seats x $10 each
                          + self._lane(wk, "Thin", 4, 10)               # 4 of 10: left out
                          + self._lane(wk, "Unlisted", 3, 10)           # no listing: as read
                          + self._lane(wk, "Full", 10, 10)
                          + self._lane(wk, "A", 6, 10, movie="Other")),
                 "ALMO": self._lane(wk, "A", 2, 10)}                    # same name, another chain
        links = (self._links(wk, "A", 10) + self._links(wk, "Thin", 10) + self._links(wk, "Full", 10)
                 + self._links(wk, "A", 6, movie="Other"))
        sat = self._read(lanes, links, wk)["Saturday"]
        self.assertAlmostEqual(sat[("CNMK", "A")], 1000.0)             # 800 x 10 / 8
        self.assertNotIn(("CNMK", "Thin"), sat)
        self.assertAlmostEqual(sat[("CNMK", "Unlisted")], 300.0)
        self.assertAlmostEqual(sat[("CNMK", "Full")], 1000.0)
        self.assertAlmostEqual(sat[("ALMO", "A")], 200.0)
        with mock.patch.object(F, "CENSUS_SCALE_LISTED", False):
            raw = self._read(lanes, links, wk)["Saturday"]
        self.assertAlmostEqual(raw[("CNMK", "A")], 800.0)
        self.assertAlmostEqual(raw[("CNMK", "Thin")], 400.0)

    def test_ratio_does_not_move_with_the_share_counted(self):
        base_wk, cur_wk = self.WEEKENDS
        theatres = [f"t{i}" for i in range(F.MIN_CENSUS_THEATRES + 20)]
        lanes = {"CNMK": [r for t in theatres for r in
                          self._lane(base_wk, t, 8, 100)                # base: 8 of 10 showings counted
                          + self._lane(cur_wk, t, 10, 50)]}             # now: all 10, at half the seats
        links = [r for t in theatres for r in self._links(base_wk, t, 10) + self._links(cur_wk, t, 10)]
        ratio, chains, n = F.census_ratios(self._read(lanes, links, base_wk),
                                           self._read(lanes, links, cur_wk))["Saturday"]
        self.assertAlmostEqual(ratio, 0.5)
        self.assertEqual((chains, n), (["CNMK"], len(theatres)))
        with mock.patch.object(F, "CENSUS_SCALE_LISTED", False):
            as_read = F.census_ratios(self._read(lanes, links, base_wk), self._read(lanes, links, cur_wk))
        self.assertAlmostEqual(as_read["Saturday"][0], 0.625)           # the +25% the scaling removes

    def test_theatres_left_out_still_count_against_the_minimum(self):
        base_wk, cur_wk = self.WEEKENDS
        theatres = [f"t{i}" for i in range(F.MIN_CENSUS_THEATRES + 20)]
        thin = set(theatres[:30])                                       # under half counted on the base weekend
        lanes = {"CNMK": [r for t in theatres for r in
                          self._lane(base_wk, t, 4 if t in thin else 10, 100) + self._lane(cur_wk, t, 10, 50)]}
        links = [r for t in theatres for r in self._links(base_wk, t, 10) + self._links(cur_wk, t, 10)]
        self.assertEqual(F.census_ratios(self._read(lanes, links, base_wk), self._read(lanes, links, cur_wk)), {})
        with mock.patch.object(F, "MIN_CENSUS_THEATRES", 90):
            ratio, _chains, n = F.census_ratios(self._read(lanes, links, base_wk),
                                                self._read(lanes, links, cur_wk))["Saturday"]
        self.assertEqual(n, 90)
        self.assertAlmostEqual(ratio, 0.5)

    def test_replay_moves_the_days_the_census_set(self):
        import holdover_census_replay as R
        self.assertEqual(R.day_factors(["Friday"], ["Saturday"], {"Saturday": 1.1}),
                         {"Friday": 1.0, "Saturday": 1.1, "Sunday": 1.1})
        self.assertEqual(R.day_factors([], ["Friday"], {"Friday": 0.9}),
                         {"Friday": 0.9, "Saturday": 0.9, "Sunday": 0.9})
        self.assertEqual(R.day_factors([], ["Friday", "Saturday"], {"Friday": 0.9, "Saturday": 1.2}),
                         {"Friday": 0.9, "Saturday": 1.2, "Sunday": 1.2})
        row = {"day_m": "Fri=2.000;Sat=3.000;Sun=1.000", "days_actual": "Friday", "days_census": "Saturday"}
        self.assertAlmostEqual(R.moved(row, {"Saturday": 1.1}), 2.0 + 3.3 + 1.1)
