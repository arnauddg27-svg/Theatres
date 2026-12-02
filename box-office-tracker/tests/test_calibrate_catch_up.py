"""2026-12-02: the Wednesday calibration recorded none of the three openers of
11-27. They had AMC bridge rows the model could not replay, and the live
headline stood in only for films already flagged as dark, so each printed "No
prediction possible"; nothing came back for them the week after either."""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import calibrate as C  # noqa: E402
import predict as P  # noqa: E402


class MissedFilmsTest(unittest.TestCase):
    def _missed(self, history, headlines):
        with mock.patch.object(P, "logged_forecast_movies", return_value=["Film A", "Film B", "Tiny", "Old"]), \
                mock.patch.object(C.small_film_gate, "filter_titles", side_effect=lambda t, *_a, **_k: [x for x in t if x != "Tiny"]), \
                mock.patch.object(C.holdover, "without_holdovers", side_effect=lambda t, *_a, **_k: [x for x in t if x != "Old"]), \
                mock.patch.object(C, "_live_headline", side_effect=lambda movie, _w: headlines.get(movie)):
            return C.missed_films("2026-11-27", cal={"history": history})

    def test_a_film_with_a_headline_and_no_actual_is_missed(self):
        headlines = {t: {"mid_m": 10.0} for t in ("Film A", "Film B", "Tiny", "Old")}
        self.assertEqual(self._missed([], headlines), ["Film A", "Film B"])
        recorded = [{"movie": "Film A", "weekend_of": "2026-11-27"}, {"movie": "Film B", "weekend_of": "2026-11-20"}]
        self.assertEqual(self._missed(recorded, headlines), ["Film B"])

    def test_a_film_that_never_had_a_headline_is_not_waited_for(self):
        self.assertEqual(self._missed([], {"Film A": {"mid_m": 10.0}, "Film B": None}), ["Film A"])

    def test_the_weekly_run_comes_back_for_the_weekend_before(self):
        source = open(os.path.join(ROOT, "calibrate.py")).read()
        tail = source[source.rindex("auto_calibrate()"):]
        self.assertIn("missed_films(previous)", tail)
        self.assertIn("auto_calibrate(weekend_of=previous)", tail)


class NoReplayStandInTest(unittest.TestCase):
    def test_any_film_without_a_replay_takes_its_live_headline(self):
        source = open(os.path.join(ROOT, "calibrate.py")).read()
        block = source[source.index("stand_in = None"):source.index('print(f"    No prediction possible")')]
        self.assertIn("if not pred:\n            stand_in = live_headline_stand_in", block)
        self.assertIn("graded_only_reason = NO_REPLAY_REASON", block)
        self.assertIn("not a fit input", C.NO_REPLAY_REASON)


if __name__ == "__main__":
    unittest.main()
