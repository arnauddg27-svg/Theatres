"""2026-12-30 audit: the first weekend of 2027 broke three lookups that had
worked all year."""
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]

import cinemark_collect as K  # noqa: E402
import holdover_forecast as H  # noqa: E402
import import_thenumbers_daily as N  # noqa: E402


class ReleaseYearTest(unittest.TestCase):
    def test_holdover_page_is_looked_up_by_the_opening(self):
        asked = []

        def table(movie, year, weekend_of=None):
            asked.append((year, weekend_of))
            return {date(2026, 12, 28): ("1", 5.0)}
        with mock.patch.object(N, "fetch_daily_table", side_effect=table):
            H.film_forecast({"weekend_of": "2027-01-01", "movie": "Jumanji: Open World", "weekend_num": "2",
                             "opening_weekend_of": "2026-12-25"}, H.load_shape() if hasattr(H, "load_shape") else {},
                            census=False)
        self.assertEqual(asked, [(2026, "2026-12-25")])

    def _urls(self, year, weekend_of):
        seen = []

        def get(url):
            seen.append(url)
            raise OSError("404")
        with mock.patch.object(N, "_get", side_effect=get), \
                mock.patch.object(N.C, "numbers_chart_movie_urls", return_value=[]):
            self.assertIsNone(N.fetch_daily_table("Werwulf", year, weekend_of=weekend_of))
        return [u.rsplit("/", 1)[1] for u in seen]

    def test_january_weekend_also_tries_the_year_before(self):
        self.assertEqual(self._urls(2027, "2027-01-08"), ["Werwulf-(2027)", "Werwulf-(2026)", "Werwulf"])

    def test_other_months_are_unchanged(self):
        self.assertEqual(self._urls(2026, "2026-12-25"), ["Werwulf-(2026)", "Werwulf"])


class ThirdWeekendBaseTest(unittest.TestCase):
    def test_last_weekend_from_our_own_file_when_the_table_is_unread(self):
        rows = ["weekend_of,movie_title,day_of_week,gross_m,source,status,as_of_date,notes"]
        for wk, days in (("2026-12-18", (75.0, 107.29, 100.0, 82.43)), ("2026-12-25", (24.14, 39.0, 44.0, 34.0))):
            for day, g in zip(("Thursday", "Friday", "Saturday", "Sunday"), days):
                rows.append(f"{wk},Avengers: Doomsday,{day},{g},x,reported,2026-12-28,")
        shape = {"drop": 0.5, "u_saturday": 1.0, "u_sunday": 1.0, "v_sunday": 1.0,
                 "band_q10_q90": {k: [0.8, 1.2] for k in ("prior", "fri_known", "fri_sat_known")}}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "daily.csv")
            with open(path, "w") as f:
                f.write("\n".join(rows) + "\n")
            with mock.patch.object(H, "fetch_daily", return_value={}), \
                    mock.patch.object(H, "load_holiday", return_value={}):
                got = H.film_forecast({"weekend_of": "2027-01-01", "movie": "Avengers: Doomsday", "weekend_num": "3",
                                       "opening_weekend_of": "2026-12-18"}, {"1-3": shape, "2-3": shape},
                                      actuals_path=path, census=False)
        self.assertTrue(got["base"].startswith("wk2"))
        self.assertAlmostEqual(got["base_m"], 117.0, places=2)      # no Thursday: a weekday, not previews


class DatedPageTest(unittest.TestCase):
    class Page:
        def __init__(self, ready_after):
            self.waited, self.ready_after = 0, ready_after

        def wait_for_timeout(self, ms):
            self.waited += ms

        def evaluate(self, _js):
            day = "2026-12-31" if self.waited >= self.ready_after else "2026-12-30"
            return [{"href": f"/TicketSeatMap/?theaterId=1&showtimeId=2&showtime={day}T18:00:00"}]

    def test_waits_for_a_slow_page(self):
        page = self.Page(4000)
        self.assertTrue(K.wait_for_date(page, "2026-12-31"))
        self.assertEqual(page.waited, 4000)

    def test_gives_up_on_a_page_that_never_lists_the_day(self):
        page = self.Page(10 ** 9)
        self.assertFalse(K.wait_for_date(page, "2026-12-31"))
        self.assertEqual(page.waited, K.DATED_PAGE_WAIT_S * 1000)


class RefusedPageTest(unittest.TestCase):
    """12-28 14:20Z on: 403 + bot check on every theatre page from the runners."""

    def test_refusal(self):
        self.assertTrue(K.page_refused(403, ""))
        self.assertTrue(K.page_refused(None, "www.cinemark.com Performing security verification"))
        self.assertFalse(K.page_refused(200, "Showtimes Today Thu 12/31"))

    def test_the_failure_names_the_refusal(self):
        import contextlib
        import io
        for refused, want in ((51, "refused 51 of 51"), (0, "layout or link format changed")):
            buf = io.StringIO()
            totals = {"visited": 51, "matched": 0, "refused": refused}
            with mock.patch.object(K, "collect", return_value=totals), \
                    mock.patch.object(sys, "argv", ["cinemark_collect.py"]), contextlib.redirect_stdout(buf):
                self.assertEqual(K.main(), 1)
            self.assertIn(want, buf.getvalue())


if __name__ == "__main__":
    unittest.main()
