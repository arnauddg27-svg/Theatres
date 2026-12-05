"""Cinemark census completeness report (scripts/census_health.py, 2026-12-05)."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import census_health as H  # noqa: E402


class CensusHealthTest(unittest.TestCase):
    LINKS = ([{"show_date": "2026-12-04", "href": f"u{i}", "theatre_name": f"T{i % 4}"} for i in range(10)]
             + [{"sdate": "2026-12-05 19:00", "href": f"v{i}", "theatre_name": f"T{i % 4}"} for i in range(10)])
    ROWS = ([{"show_date": "2026-12-04", "row_kind": "post-show-census", "amc_seat_map_url": f"u{i}", "theatre_name": f"T{i % 4}"} for i in range(8)]
            + [{"show_date": "2026-12-04", "row_kind": "cinemark-direct", "amc_seat_map_url": "u9", "theatre_name": "T1"}]      # a pre-sale read
            + [{"show_date": "2026-12-04", "row_kind": "post-show-census", "amc_seat_map_url": "not-listed", "theatre_name": "T9"}]
            + [{"show_date": "2026-12-05", "notes": "cinemark-direct; post-show-census", "amc_seat_map_url": f"v{i}", "theatre_name": "T0"} for i in range(3)])

    def test_counts_listed_showings_that_have_a_post_show_row(self):
        cov = H.coverage(self.LINKS, self.ROWS, ["2026-12-04", "2026-12-05", "2026-12-06"])
        self.assertEqual(cov["2026-12-04"], {"listed": 10, "counted": 8, "theatres_listed": 4, "theatres_counted": 4})
        self.assertEqual((cov["2026-12-05"]["listed"], cov["2026-12-05"]["counted"]), (10, 3))
        self.assertEqual(cov["2026-12-06"]["listed"], 0)

    def test_a_finished_day_under_the_floor_is_a_warning_and_a_day_in_progress_is_not(self):
        now = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
        cov = H.coverage(self.LINKS, self.ROWS, ["2026-12-04", "2026-12-05", "2026-12-06"])
        out = H.lines(cov, now)
        self.assertEqual(2, len(out))                                   # a day with nothing listed is not printed
        self.assertIn("8 of 10 listed showings counted (80%), 4 of 4 theatres", out[0][0])
        self.assertTrue(out[0][1])                                      # Friday is over and under 85%
        self.assertIn("day still being counted", out[1][0])
        self.assertFalse(out[1][1])
        self.assertTrue(H.day_is_over("2026-12-04", datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)))
        self.assertFalse(H.day_is_over("2026-12-04", datetime(2026, 12, 5, 9, 59, tzinfo=timezone.utc)))


if __name__ == "__main__":
    unittest.main()
