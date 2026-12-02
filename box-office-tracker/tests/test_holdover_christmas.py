"""Second and third weekends around a Christmas Day and a New Year's Day that
fall on a Friday (2026-27). The ordinary day shape and drop were the only
ones on file, and the two biggest openings of the year (December 18) have
their second weekend on December 25."""
import os
import sys
import unittest
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import holdover_backtest as B  # noqa: E402
import holdover_forecast as H  # noqa: E402

SHAPE = {"u_saturday": 1.2, "u_sunday": 1.15, "v_sunday": 0.95, "drop": 0.45}


def _film(name, opening_friday, w2=(0.5, 0.6, 0.6), w3=(0.3, 0.36, 0.36)):
    """Opening 10 / 10 / 8; later weekends as fractions of the opening days."""
    o = {"Friday": 10.0, "Saturday": 10.0, "Sunday": 8.0, "previews": 0.0}
    days = lambda f: {d: o[d] * x for d, x in zip(B.DAYS, f)}
    return {"movie": name, "w": {1: o, 2: days(w2), 3: days(w3)}, "opening_friday": opening_friday}


class CalendarKeyTest(unittest.TestCase):
    def test_the_2026_weekends(self):
        for module in (B, H):
            self.assertEqual(module.calendar_key(date(2026, 12, 18), date(2026, 12, 25)), "ordinary>christmas-fri")
            self.assertEqual(module.calendar_key(date(2026, 12, 25), date(2027, 1, 1)), "christmas-fri>newyear-fri")
            self.assertEqual(module.calendar_key(date(2027, 1, 1), date(2027, 1, 8)), "newyear-fri>ordinary")
            self.assertEqual(module.calendar_key(date(2026, 12, 18), date(2027, 1, 1)), "ordinary>newyear-fri")
            self.assertEqual(module.calendar_key(date(2026, 12, 4), date(2026, 12, 11)), "")
            # Christmas on a Thursday (2025): not this pattern, nothing applied.
            self.assertEqual(module.calendar_key(date(2025, 12, 19), date(2025, 12, 26)), "")


class CalendarFitTest(unittest.TestCase):
    def _films(self):
        ordinary = [_film(f"Ord {i}", date(2024, 3, 1) + timedelta(days=7 * i)) for i in range(8)]
        # Opened December 18 of a Friday-Christmas year: the second weekend
        # holds at 0.9 / 0.8 / 0.7 of the opening days instead of 0.5 / 0.6 / 0.6.
        xmas = [_film(f"Xmas {y} {i}", date(y, 12, 18), w2=(0.9, 0.8, 0.7))
                for y in (1998, 2009, 2015) for i in range(2)]
        return ordinary, xmas

    def test_multipliers_are_relative_to_the_ordinary_pair(self):
        ordinary, xmas = self._films()
        fitted = B.calendar_fit(ordinary, xmas)["ordinary>christmas-fri"]
        self.assertEqual(fitted["n_films"], 6)
        self.assertAlmostEqual(fitted["u_saturday"], (0.8 / 0.9) / (0.6 / 0.5), places=3)
        self.assertAlmostEqual(fitted["drop"], (9 + 8 + 5.6) / (5 + 6 + 4.8), places=3)
        bt = fitted["backtest_mean_abs_pct"]
        self.assertLess(bt["holiday"]["fri_known"], 1.0)
        self.assertGreater(bt["ordinary"]["fri_known"], 10.0)

    def test_the_extra_films_never_move_the_ordinary_shape(self):
        ordinary, xmas = self._films()
        before = B.fit(ordinary, 2)
        self.assertEqual(B._ordinary_medians(B._pair_rows(ordinary + xmas))["1-2"]["drop"], before["drop"])

    def test_too_few_films_fit_nothing(self):
        ordinary, xmas = self._films()
        self.assertEqual(B.calendar_fit(ordinary, xmas[:4]), {})


class HolidayShapeTest(unittest.TestCase):
    HOLIDAY = {"thanksgiving": {"target": {"u_saturday": 0.6, "u_sunday": 0.5, "v_sunday": 0.85, "drop": 1.0}},
               "calendar": {"ordinary>christmas-fri": {"u_saturday": 0.8, "u_sunday": 0.7, "v_sunday": 0.9, "drop": 1.4}}}

    def test_the_christmas_weekend_takes_its_multipliers(self):
        shape, label = H.holiday_shape(SHAPE, "2026-12-18", "2026-12-25", self.HOLIDAY)
        self.assertEqual(label, "ordinary>christmas-fri")
        self.assertAlmostEqual(shape["drop"], 0.45 * 1.4)
        self.assertAlmostEqual(shape["u_sunday"], 1.15 * 0.7)
        self.assertEqual(SHAPE["drop"], 0.45)

    def test_a_pair_without_a_fit_keeps_the_ordinary_shape(self):
        self.assertEqual(H.holiday_shape(SHAPE, "2026-12-25", "2027-01-01", self.HOLIDAY), (SHAPE, ""))
        self.assertEqual(H.holiday_shape(SHAPE, "2026-12-11", "2026-12-18", self.HOLIDAY), (SHAPE, ""))

    def test_thanksgiving_is_unchanged(self):
        shape, label = H.holiday_shape(SHAPE, "2026-11-20", "2026-11-27", self.HOLIDAY)
        self.assertEqual(label, "thanksgiving-target")
        self.assertAlmostEqual(shape["u_saturday"], 1.2 * 0.6)


class ShapeFileTest(unittest.TestCase):
    def test_the_file_carries_this_years_pairs_and_they_beat_the_ordinary_shape(self):
        calendar = H.load_holiday().get("calendar") or {}
        for key in ("ordinary>christmas-fri", "christmas-fri>newyear-fri", "newyear-fri>ordinary"):
            self.assertIn(key, calendar)
            self.assertGreaterEqual(calendar[key]["n_films"], B.HOLIDAY_MIN_FILMS)
        for key in ("christmas-fri>newyear-fri", "newyear-fri>ordinary"):       # the Friday is a holiday on one side only
            bt = calendar[key]["backtest_mean_abs_pct"]
            self.assertLess(bt["holiday"]["fri_known"], bt["ordinary"]["fri_known"] * 0.6)
        self.assertIn("thanksgiving", H.load_holiday())

    def test_a_december_18_opening_holds_about_twice_the_ordinary_drop(self):
        second = H.load_holiday()["calendar"]["ordinary>christmas-fri"]["by_pair"]["1-2"]
        self.assertTrue(1.5 < second["drop"] < 2.6)
        self.assertLess(second["prior_mean_abs_log"]["holiday"], second["prior_mean_abs_log"]["ordinary"] / 2)
        low, high = second["prior_band_q10_q90"]
        self.assertLess(low, 0.75)            # The Force Awakens held at 0.61 of what the others imply
        self.assertGreater(high, 1.0)

    def test_the_forecast_uses_the_pair_and_its_band(self):
        import json
        shapes = json.load(open(os.path.join(ROOT, "data", "holdover-day-shape.json")))["weekends"]
        shape, label = H.holiday_shape(shapes["1-2"], "2026-12-18", "2026-12-25", H.load_holiday(), pair="1-2")
        self.assertEqual(label, "ordinary>christmas-fri")
        self.assertTrue(0.8 < shape["drop"] < 1.1)                              # ordinary: 0.455
        self.assertNotEqual(shape["band_q10_q90"]["prior"], shapes["1-2"]["band_q10_q90"]["prior"])
        self.assertEqual(shape["band_q10_q90"]["fri_known"], shapes["1-2"]["band_q10_q90"]["fri_known"])
        pooled, _ = H.holiday_shape(shapes["2-3"], "2026-12-18", "2026-12-25", H.load_holiday(), pair="2-3")
        self.assertLess(pooled["drop"] / shapes["2-3"]["drop"], shape["drop"] / shapes["1-2"]["drop"])


class DropCriterionTest(unittest.TestCase):
    def test_one_collapse_does_not_veto_a_multiplier_the_other_films_share(self):
        ordinary = [_film(f"Ord {i}", date(2024, 3, 1) + timedelta(days=7 * i)) for i in range(8)]
        held = [_film(f"Held {i}", date((1998, 2009, 2015)[i % 3], 12, 18), w2=(0.9, 0.8, 0.7)) for i in range(6)]
        collapse = [_film("Collapse", date(2015, 12, 18), w2=(0.05, 0.05, 0.05))]
        rows = [r for r in B._pair_rows(ordinary + held + collapse) if r["calendar"] == "ordinary>christmas-fri" and r["pair"] == "1-2"]
        medians = B._ordinary_medians(B._pair_rows(ordinary))
        self.assertEqual(B._multiplier_fit(rows, medians, criterion="pct")["drop"], 1.0)
        self.assertGreater(B._multiplier_fit(rows, medians, criterion="log")["drop"], 1.3)


if __name__ == "__main__":
    unittest.main()
