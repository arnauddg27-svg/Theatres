"""Saturday from Alamo + Harkins when Cinemark is missing (2026-12-30)."""
import math
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chain_forecast as CF  # noqa: E402

SHARES = {"CNMK": {d: 0.13 for d in CF.DAYS}, "ALMO": {d: 0.012 for d in CF.DAYS}, "HARK": {d: 0.015 for d in CF.DAYS}}
RATIOS = {"sat_per_fri": 1.0, "sun_per_sat": 0.7, "fri_per_previews": 3.0, "n": 50}


def day(national_m, chains):
    return {c: {"dollars": national_m * 1e6 * SHARES[c]["Friday"], "seats": 1000, "showings": 100,
                "theatres": 40, "complete": True} for c in chains}


def saturday(friday_chains, saturday_chains, sat_m=15.0):
    got = CF.weekend_forecast({"Thursday": 2.0, "Friday": 10.0},
                              {"Friday": day(10.0, friday_chains), "Saturday": day(sat_m, saturday_chains)}, SHARES, RATIOS)
    return got["days"]["Saturday"], got["stage"]


class ThinSaturdayTest(unittest.TestCase):
    def test_both_small_chains_stand_in_at_half_weight(self):
        got, stage = saturday(("ALMO", "HARK"), ("ALMO", "HARK"))
        self.assertAlmostEqual(got["value_m"], (15.0 * 10.0) ** 0.5, places=6)
        self.assertIn("ALMO+HARK", got["how"])
        self.assertEqual(stage, "saturday-seats")

    def test_one_small_chain_is_not_enough(self):
        self.assertAlmostEqual(saturday(("ALMO", "HARK"), ("HARK",))[0]["value_m"], 10.0)

    def test_with_cinemark_nothing_changes(self):
        every = ("CNMK", "ALMO", "HARK")
        got = saturday(every, every)[0]
        with mock.patch.object(CF, "THIN_SATURDAY_WEIGHT", 0):
            self.assertEqual(saturday(every, every)[0], got)
        self.assertAlmostEqual(got["value_m"], 15.0 ** 0.75 * 10.0 ** 0.25, places=6)

    def test_its_range_is_wider_than_cinemarks(self):
        def width(chains):
            got = CF.weekend_forecast({"Thursday": 2.0, "Friday": 10.0},
                                      {d: day(10.0, chains) for d in ("Friday", "Saturday")}, SHARES, RATIOS)
            self.assertEqual(got["stage"], "saturday-seats")
            return got["high_m"] / got["mid_m"]
        self.assertAlmostEqual(width(("ALMO", "HARK")), math.exp(1.2816 * CF.THIN_SATURDAY_SIGMA), places=6)
        self.assertLess(width(("CNMK", "ALMO", "HARK")), width(("ALMO", "HARK")))

    def test_off_switch_and_sunday_left_alone(self):
        with mock.patch.object(CF, "THIN_SATURDAY_WEIGHT", 0):
            self.assertAlmostEqual(saturday(("ALMO", "HARK"), ("ALMO", "HARK"))[0]["value_m"], 10.0)
        two = ("ALMO", "HARK")
        got = CF.weekend_forecast({"Thursday": 2.0, "Friday": 10.0, "Saturday": 10.0},
                                  {d: day(m, two) for d, m in (("Friday", 10.0), ("Saturday", 10.0), ("Sunday", 14.0))},
                                  SHARES, RATIOS)
        self.assertAlmostEqual(got["days"]["Sunday"]["value_m"], 7.0)


if __name__ == "__main__":
    unittest.main()
