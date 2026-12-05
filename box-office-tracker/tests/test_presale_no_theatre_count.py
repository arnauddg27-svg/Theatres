"""2026-12-01..02: every new opener of the 12-04 weekend printed "no forecast"
through Wednesday. The pre-sales fit needs the film's national theatre count,
and nothing publishes one before Wednesday evening, so no row was logged and
the combined forecast, which hangs off that row, had nothing for Violent Night
2 while its market and trade numbers sat on file."""
import csv
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import chain_presales as CP  # noqa: E402
import ensemble_forecast as E  # noqa: E402
import predict as P  # noqa: E402
import small_film_gate as G  # noqa: E402

WEEKEND = "2026-12-04"
TUE_EVENING = datetime(2026, 12, 1, 22, 40, tzinfo=timezone.utc)


def _table(target_theatres="30", target_count="", known_at=""):
    """14 earlier wide openings (opening = 0.01 x rpt x national / 3000), then
    this weekend: a holdover in all 30 theatres and the new film."""
    rows, actuals = [], {}
    for i in range(14):
        w, movie, rpt, national = f"2026-0{1 + i // 4}-{10 + i:02d}", f"Film {i}", 100.0 * (i + 2), 2500 + 100 * i
        rows.append({"weekend_of": w, "movie": movie, "chain": "HARK", "cutoff": "tue", "theatres": "30",
                     "res_per_theatre": str(rpt), "national_theatres": str(national)})
        actuals[(w, CP.movie_key(movie))] = 0.01 * rpt * national / 3000
    rows.append({"weekend_of": WEEKEND, "movie": "Holdover", "chain": "HARK", "cutoff": "tue", "theatres": "30",
                 "res_per_theatre": "50", "national_theatres": "4000"})
    rows.append({"weekend_of": WEEKEND, "movie": "Film A", "chain": "HARK", "cutoff": "tue",
                 "theatres": target_theatres, "res_per_theatre": "1000", "national_theatres": target_count,
                 "national_known_at": known_at})
    return rows, actuals


class EstimateWithoutACountTest(unittest.TestCase):
    def test_a_wide_film_takes_the_typical_wide_count(self):
        est = CP.estimate("Film A", WEEKEND, "tue", *_table(), listing=[])
        self.assertEqual(est["theatre_count"], "imputed")
        self.assertAlmostEqual(est["mid_m"], 0.01 * 1000 * 3150 / 3000, delta=0.3)      # median of 2500..3800

    def test_a_film_in_a_third_of_the_theatres_is_scaled_down(self):
        wide = CP.estimate("Film A", WEEKEND, "tue", *_table())["mid_m"]
        narrow = CP.estimate("Film A", WEEKEND, "tue", *_table(target_theatres="10"))["mid_m"]
        self.assertAlmostEqual(narrow / wide, (10 / 30) / CP.WIDE_SHARE, delta=0.02)

    def test_the_band_is_wider_than_with_the_count(self):
        known = CP.estimate("Film A", WEEKEND, "tue", *_table(target_count="3000"))
        self.assertEqual(known["theatre_count"], "known")
        self.assertGreater(CP.estimate("Film A", WEEKEND, "tue", *_table())["sigma"], known["sigma"])

    def test_a_count_filled_in_later_is_not_read_back_into_an_earlier_call(self):
        table, actuals = _table(target_count="3000", known_at="2026-12-02T22:45:00Z")
        before = CP.latest_estimate("Film A", WEEKEND, "2026-12-02T13:20:00Z", table, actuals)
        after = CP.latest_estimate("Film A", WEEKEND, datetime(2026, 12, 3, 13, 20, tzinfo=timezone.utc), table, actuals)
        self.assertEqual((before["theatre_count"], after["theatre_count"]), ("imputed", "known"))

    def test_the_backtest_can_grade_the_no_count_call(self):
        table, actuals = _table(target_count="3000")
        self.assertEqual(CP.estimate("Film A", WEEKEND, "tue", table, actuals, assume_no_count=True)["theatre_count"],
                         "imputed")


def _listing(target_theatres=300, target_showings=9000):
    """Earlier openings at Cinemark: national = 3600 x share x (showings per theatre / 30)^0.5."""
    rows = []
    for i in range(14):
        w, movie = f"2026-0{1 + i // 4}-{10 + i:02d}", f"Film {i}"
        theatres, per = 300 - 15 * (i % 5), 16.0 + 2 * i
        rows.append({"weekend_of": w, "movie": movie, "cutoff": "tue", "theatres": str(theatres),
                     "showings": str(round(theatres * per)), "max_theatres": "300",
                     "_national": 3600 * (theatres / 300) * (per / 30) ** 0.5})
    rows.append({"weekend_of": WEEKEND, "movie": "Film A", "cutoff": "tue", "theatres": str(target_theatres),
                 "showings": str(target_showings), "max_theatres": "300"})
    return rows


def _table_for(listing):
    table, actuals = _table()
    national = {(r["weekend_of"], r["movie"]): r["_national"] for r in listing if "_national" in r}
    for r in table:
        if (r["weekend_of"], r["movie"]) in national:
            r["national_theatres"] = str(national[(r["weekend_of"], r["movie"])])
    return table, actuals


class CountFromCinemarksListingTest(unittest.TestCase):
    def test_the_listing_recovers_the_count(self):
        listing = _listing()
        table, actuals = _table_for(listing)
        found = CP.listing_count("Film A", WEEKEND, "tue", listing, table, actuals)
        self.assertAlmostEqual(found["count"], 3600.0, delta=40)          # all 300 theatres, 30 showings each
        half = CP.listing_count("Film A", WEEKEND, "tue", _listing(150, 4500), table, actuals)
        self.assertAlmostEqual(half["count"], 1800.0, delta=40)

    def test_it_stands_in_for_the_missing_count_and_says_so(self):
        listing = _listing()
        table, actuals = _table_for(listing)
        est = CP.estimate("Film A", WEEKEND, "tue", table, actuals, listing=listing)
        self.assertEqual((est["theatre_count"], est["national_theatres"] // 100), ("listing", 36))
        with_count = [dict(r, national_theatres="3600") if r["movie"] == "Film A" else r for r in table]
        known = CP.estimate("Film A", WEEKEND, "tue", with_count, actuals, listing=listing)
        self.assertEqual(known["theatre_count"], "known")                   # a published count always wins
        self.assertAlmostEqual(est["mid_m"], known["mid_m"], delta=0.05 * known["mid_m"])
        self.assertGreaterEqual(est["sigma"], known["sigma"])               # the count's own error is in the band

    def test_the_footprint_rule_remains_for_a_film_cinemark_does_not_list(self):
        listing = [r for r in _listing() if r["movie"] != "Film A"]
        table, actuals = _table_for(listing)
        self.assertEqual(CP.estimate("Film A", WEEKEND, "tue", table, actuals, listing=listing)["theatre_count"], "imputed")
        few = _listing()[-6:]
        self.assertEqual(CP.estimate("Film A", WEEKEND, "tue", table, actuals, listing=few)["theatre_count"], "imputed")

    def test_only_earlier_weekends_train_it(self):
        listing = _listing()
        table, actuals = _table_for(listing)
        later = [dict(r, weekend_of="2027-01-08") for r in listing if "_national" in r]
        self.assertIsNone(CP.listing_count("Film A", WEEKEND, "tue", later + listing[-1:], table, actuals))

    def test_features_count_what_was_listed_by_the_cutoff(self):
        tmp = tempfile.mkdtemp()
        fields = ["weekend_of", "theatre_name", "movie_title", "sdate", "show_date", "href", "seen_at"]
        rows = [("T1", "Film A", "2026-12-04 19:00", "2026-12-04", "2026-11-30T12:00:00+00:00"),
                ("T1", "Film A", "2026-12-05 19:00", "2026-12-05", "2026-11-30T12:00:00+00:00"),
                ("T2", "Film A", "2026-12-04 19:00", "2026-12-04", "2026-12-01T12:00:00+00:00"),
                ("T2", "Film A", "2026-12-03 19:00", "2026-12-03", "2026-11-30T12:00:00+00:00"),      # Thursday: not counted
                ("T1", "Film B", "2026-12-04 19:00", "2026-12-04", "2026-11-30T12:00:00+00:00"),
                ("T3", "Film B", "2026-12-04 19:00", "2026-12-04", "2026-12-03T12:00:00+00:00")]      # after Tuesday
        with open(os.path.join(tmp, CP.LISTING_LINKS[0] + ".csv"), "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for i, (theatre, movie, start, date, seen) in enumerate(rows):
                writer.writerow({"weekend_of": WEEKEND, "theatre_name": theatre, "movie_title": movie, "sdate": start,
                                 "show_date": date, "href": f"h{i}", "seen_at": seen})
        feats = CP.listing_features(WEEKEND, ["mon", "tue"], data_dir=tmp)
        self.assertEqual(feats[("filma", "mon")], {"movie": "Film A", "theatres": 1, "showings": 2, "max_theatres": 1})
        self.assertEqual(feats[("filma", "tue")], {"movie": "Film A", "theatres": 2, "showings": 3, "max_theatres": 2})
        self.assertEqual(feats[("filmb", "tue")]["theatres"], 1)
        table = os.path.join(tmp, "listing.csv")
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(CP.update_listing(WEEKEND, now=now, path=table, data_dir=tmp), 4)
        self.assertEqual(CP.update_listing(WEEKEND, now=now, path=table, data_dir=tmp), 0)       # written once

    def test_the_table_on_main_gives_this_weeks_wide_opener_a_sane_count(self):
        est = CP.estimate("Violent Night 2", WEEKEND, "tue", CP.load_table(), CP.load_actuals(), assume_no_count=True)
        self.assertEqual(est["theatre_count"], "listing")
        self.assertTrue(2500 < est["national_theatres"] < 4200)

    def test_the_table_is_committed_with_the_forecast(self):
        staged = open(os.path.join(ROOT, "scripts", "stage_finalize_outputs.py")).read()
        self.assertEqual(staged.count("data/chain-listing-features.csv"), 2)


class TheCountArrivesTest(unittest.TestCase):
    LANE = ["weekend_of", "run_id", "snapshot_time", "show_date", "theatre_name", "movie_title", "showtime_id",
            "total_seats", "reserved_seats", "chain", "discovered_showtimes", "row_kind"]
    TRADE = ["published_gmt", "kind", "film", "is_opener", "locations"]

    def _dir(self, trade_rows):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, CP.LANES["HARK"][0] + ".csv"), "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=self.LANE)
            writer.writeheader()
            writer.writerow({"weekend_of": WEEKEND, "run_id": "r1", "snapshot_time": "2026-11-30T10:00:00Z",
                             "show_date": WEEKEND, "theatre_name": "T1", "movie_title": "Film A", "showtime_id": "a",
                             "total_seats": "100", "reserved_seats": "10", "chain": "HARK"})
        with open(os.path.join(tmp, CP.TRADE_CSV_NAME), "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=self.TRADE)
            writer.writeheader()
            writer.writerows(trade_rows)
        return tmp

    def test_the_trade_post_supplies_the_count(self):
        tmp = self._dir([{"published_gmt": "2026-12-02T17:52:07", "kind": "weekend", "film": "Film A", "locations": "3400"},
                         {"published_gmt": "2026-11-25T17:52:07", "kind": "weekend", "film": "Film A", "locations": "9999"},
                         {"published_gmt": "2026-12-01T17:00:00", "kind": "tracking", "film": "Film A", "locations": "1"}])
        self.assertEqual(CP.trade_locations(WEEKEND, os.path.join(tmp, CP.TRADE_CSV_NAME)), {"filma": 3400})
        table = os.path.join(tmp, "features.csv")
        CP.update_table(WEEKEND, now=datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc), path=table, data_dir=tmp)
        rows = CP.load_table(table)
        self.assertEqual({(r["cutoff"], r["national_theatres"], r["national_known_at"]) for r in rows},
                         {("mon", "3400", ""), ("tue", "3400", ""), ("wed", "3400", "")})

    def test_box_office_mojo_outranks_the_trade_post(self):
        tmp = self._dir([{"published_gmt": "2026-12-02T17:52:07", "kind": "weekend", "film": "Film A", "locations": "3400"}])
        table = os.path.join(tmp, "features.csv")
        CP.update_table(WEEKEND, now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc), national={"filma": 3412},
                        path=table, data_dir=tmp)
        self.assertEqual({r["national_theatres"] for r in CP.load_table(table)}, {"3412"})

    def test_a_row_built_without_a_count_is_filled_and_stamped_when_it_arrives(self):
        tmp = self._dir([])
        table = os.path.join(tmp, "features.csv")
        self.assertEqual(CP.update_table(WEEKEND, now=datetime(2026, 12, 1, 22, 40, tzinfo=timezone.utc),
                                         path=table, data_dir=tmp), 2)
        self.assertEqual({r["national_theatres"] for r in CP.load_table(table)}, {""})
        later = datetime(2026, 12, 3, 13, 20, tzinfo=timezone.utc)
        self.assertEqual(CP.update_table(WEEKEND, now=later, national={"filma": 3400}, path=table, data_dir=tmp), 1)
        rows = {r["cutoff"]: r for r in CP.load_table(table)}
        self.assertEqual((rows["mon"]["national_theatres"], rows["mon"]["national_known_at"]),
                         ("3400", "2026-12-03T13:20:00Z"))
        self.assertEqual((rows["wed"]["national_theatres"], rows["wed"]["national_known_at"]), ("3400", ""))

    def test_the_file_on_main_reads_and_rewrites_without_loss(self):
        before = CP.load_table()
        self.assertTrue(before)
        tmp = tempfile.mkdtemp()
        copy = os.path.join(tmp, "features.csv")
        with open(CP.FEATURES_CSV) as src, open(copy, "w") as dst:
            dst.write(src.read())
        with mock.patch.object(CP, "lane_features", return_value={}):
            CP.update_table(before[-1]["weekend_of"], now=datetime(2030, 1, 1, tzinfo=timezone.utc),
                            national={CP.movie_key(before[-1]["movie"]): 1234}, path=copy, data_dir=tmp)
        after = CP.load_table(copy)
        self.assertEqual(len(after), len(before))
        for old, new in zip(before, after):
            for field in ("weekend_of", "movie", "chain", "cutoff", "res_per_theatre", "built_at"):
                self.assertEqual(old[field], new[field])
            if (old.get("national_theatres") or "").strip():
                self.assertEqual(old["national_theatres"], new["national_theatres"])


class TheRowIsMarkedTest(unittest.TestCase):
    def _predict(self, table):
        with mock.patch.object(P, "_CHAIN_PRESALE_CACHE", {"inputs": table}), \
                mock.patch.object(P, "pre_friday_opener", return_value=False):
            return P.chain_presale_prediction("Film A", WEEKEND, {}, as_of=TUE_EVENING)

    def test_a_new_opener_has_a_row_on_tuesday_and_it_says_the_count_is_imputed(self):
        pred = self._predict(_table())
        self.assertEqual((pred["regression_source"], pred["forecast_stage"]), ("chain-presales-est", "presales"))
        self.assertIn("not published yet", pred["regression_basis"])
        self.assertLessEqual(pred["regression_low_m"], pred["regression_mid_m"] * 0.57)      # sigma of at least 0.45
        self.assertEqual(P.prediction_log_row(pred, weekend_of=WEEKEND)["source"], "chain-presales-est")
        self.assertEqual(self._predict(_table(target_count="3000"))["regression_source"], "chain-presales")

    def test_it_has_no_weight_and_the_market_stands(self):
        row = {"logged_at": "2026-12-01T22:49:00Z", "weekend_of": WEEKEND, "movie": "Film A", "headline_mid_m": "12",
               "forecast_stage": "presales", "market_window_compatible": "1", "source": "chain-presales-est",
               "poly_implied_mid_m": "20"}
        # 2026-12-05: the market is out of the number by default; the pre-sales figure stands in.
        default = E.ensemble_row(row, [], presales=(CP,) + _table())
        self.assertEqual((default["ensemble_source"], default["model_mid_m"], default["market_mid_m"], default["w_model"]),
                         ("seats", "", 20.0, 0.0))
        self.assertEqual(default["ensemble_mid_m"], default["seats_mid_m"])
        with mock.patch.object(E, "USE_MARKET", True):
            combined = E.ensemble_row(row, [], presales=(CP,) + _table())
        self.assertEqual((combined["ensemble_source"], combined["ensemble_mid_m"], combined["model_mid_m"], combined["w_model"]),
                         ("market", 20.0, "", 0.0))
        self.assertTrue(combined["seats_chains"].endswith("est-theatres"))

    def test_no_bet_is_placed_off_it(self):
        source = open(os.path.join(ROOT, "scripts", "paper_trade.py")).read()
        self.assertIn('.startswith("chain-presales")', source)

    def test_it_never_gates_a_film_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "prediction-log.csv")
            with open(log, "w", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=["logged_at", "weekend_of", "movie", "headline_mid_m", "source"])
                writer.writeheader()
                for stamp in ("2026-12-01T13:20:00Z", "2026-12-01T22:40:00Z"):
                    writer.writerow({"logged_at": stamp, "weekend_of": WEEKEND, "movie": "Film A",
                                     "headline_mid_m": "0.9", "source": "chain-presales-est"})
                    writer.writerow({"logged_at": stamp, "weekend_of": WEEKEND, "movie": "Film B",
                                     "headline_mid_m": "0.9", "source": "chain-presales"})
            with mock.patch.object(G, "tiny_release_titles", return_value={}):
                dropped = G.dropped_titles(WEEKEND, path=log)
        self.assertEqual(set(dropped), {G.title_key("Film B")})


class TheForecastJobFetchesTheTradePostFirstTest(unittest.TestCase):
    def test_order(self):
        runner = open(os.path.join(ROOT, "scripts", "run_forecast.sh")).read()
        self.assertLess(runner.index("scripts/fetch_trade_forecasts.py"), runner.index("python3 predict.py"))
        self.assertEqual(runner.count("python3 scripts/fetch_trade_forecasts.py"), 1)


if __name__ == "__main__":
    unittest.main()
