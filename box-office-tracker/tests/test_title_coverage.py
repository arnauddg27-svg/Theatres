"""Cross-lane title coverage (scripts/title_coverage.py, 2026-12-21)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import title_coverage as T  # noqa: E402

WK = "2026-12-25"


def rows(film, theatres, when, weekend=WK):
    return [{"weekend_of": weekend, "movie_title": film, "theatre_name": f"T{i}",
             "snapshot_time": when} for i in range(theatres)]


def read(*groups):
    out = []
    for g in groups:
        out += g
    return T.theatres_read(out, "2026-12-20T00:00:00", "2026-12-21T23:59:59Z")


class TitleCoverageTest(unittest.TestCase):
    def lanes(self, cinemark_second_pass):
        """The 2026-12-21 morning: Cinemark passes at 09:00 with no Jumanji,
        Alamo and Harkins read it at 12:00 and 13:00."""
        cinemark = rows("Werwulf", 196, "2026-12-21T09:30:00+00:00")
        if cinemark_second_pass:
            cinemark += rows("Werwulf", 196, "2026-12-21T14:40:00+00:00")
        return {
            "cinemark": read(cinemark),
            "harkins": read(rows("Jumanji: Open World", 31, "2026-12-21T13:04:00+00:00"),
                            rows("Werwulf", 29, "2026-12-21T13:04:00+00:00")),
            "alamo": read(rows("Jumanji: Open World", 36, "2026-12-21T12:50:00+00:00"),
                          rows("Werwulf", 36, "2026-12-21T12:50:00+00:00")),
            "webedia": read(), "fandango": read(),
        }

    def test_a_lane_missing_a_film_the_others_read_is_reported(self):
        found = T.gaps(self.lanes(cinemark_second_pass=True))
        self.assertEqual([(WK, "cinemark", "Jumanji: Open World", {"harkins": 31, "alamo": 36})],
                         found)

    def test_no_report_until_the_lane_has_passed_since_the_others_read_it(self):
        self.assertEqual([], T.gaps(self.lanes(cinemark_second_pass=False)))

    def test_lanes_that_have_not_started_the_weekend_are_not_reported(self):
        lanes = self.lanes(cinemark_second_pass=True)
        self.assertNotIn("webedia", {lane for _, lane, _, _ in T.gaps(lanes)})

    def test_a_limited_release_is_not_reported(self):
        late = "2026-12-21T14:40:00+00:00"
        lanes = {
            "cinemark": read(rows("Werwulf", 290, "2026-12-21T09:00:00+00:00"),
                             rows("Small Film", 46, "2026-12-21T09:00:00+00:00")),
            "webedia": read(rows("Werwulf", 60, "2026-12-21T09:00:00+00:00"),
                            rows("Small Film", 18, "2026-12-21T09:00:00+00:00")),
            "alamo": read(rows("Werwulf", 36, late)),
        }
        self.assertEqual([], T.gaps(lanes))

    def test_one_other_lane_is_not_enough(self):
        late = "2026-12-21T14:40:00+00:00"
        lanes = {"cinemark": read(rows("Werwulf", 290, late)),
                 "harkins": read(rows("Werwulf", 30, "2026-12-21T09:00:00+00:00"),
                                 rows("Jumanji: Open World", 31, "2026-12-21T09:00:00+00:00"))}
        self.assertEqual([], T.gaps(lanes))

    def test_weekends_are_judged_separately_and_the_window_is_applied(self):
        old = rows("Jumanji: Open World", 300, "2026-12-10T09:00:00+00:00")     # outside the window
        other_weekend = rows("Jumanji: Open World", 300, "2026-12-21T15:00:00+00:00", "2026-12-18")
        lanes = self.lanes(cinemark_second_pass=True)
        lanes["cinemark"] = read(rows("Werwulf", 196, "2026-12-21T14:40:00+00:00"), old, other_weekend)
        self.assertEqual(["cinemark"], [lane for wk, lane, _, _ in T.gaps(lanes) if wk == WK])

    def test_the_script_runs_on_the_repo_data_and_exits_zero(self):
        self.assertEqual(0, T.main(["--now", "2026-12-21T13:30:00Z"]))

    def test_both_jobs_run_it(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, ".github", "workflows", "box-office-pipeline.yml")) as fh:
            self.assertIn("python3 scripts/title_coverage.py", fh.read())
        with open(os.path.join(root, "box-office-tracker", "scripts", "run_forecast.sh")) as fh:
            self.assertIn("python3 scripts/title_coverage.py", fh.read())


if __name__ == "__main__":
    unittest.main()
