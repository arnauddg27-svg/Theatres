"""2026-12-30: Avengers and Dune are read once per showing at Alamo/Harkins."""
import csv
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]

import alamo_collect as A  # noqa: E402
import harkins_collect as K  # noqa: E402
import holdover as H  # noqa: E402
import title_coverage as T  # noqa: E402

WK = "2027-01-01"
NOW = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
COLS = ["weekend_of", "movie_title", "showtime_id", "row_kind", "show_date", "showtime", "timezone",
        "theatre_name", "theatre_city", "auditorium_name", "auditorium_type", "notes", "amc_seat_map_url"]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.csv = os.path.join(tmp.name, "lane.csv")
        self._write([("Avengers: Doomsday", "7:1")])
        keys = {H.title_key(t) for t in ("Avengers: Doomsday", "Dune: Part Three", "Jumanji: Open World")}
        p = mock.patch.object(H, "holdover_keys", side_effect=lambda w, *a: keys if w == WK else set())
        p.start()
        self.addCleanup(p.stop)

    def _write(self, rows):
        with open(self.csv, "w", newline="") as f:
            w = csv.DictWriter(f, COLS, restval="")
            w.writeheader()
            for film, sid in rows:
                w.writerow({"weekend_of": WK, "movie_title": film, "showtime_id": sid, "row_kind": "x-api",
                            "show_date": "2026-12-31", "showtime": "19:00", "timezone": "America/Chicago",
                            "theatre_name": "Alamo Drafthouse X"})


class ReadOnceTest(Base):
    def test_only_the_two_named_holdovers(self):
        self._write([("Avengers: Doomsday", "7:1"), ("Dune: Part Three", "7:2"), ("Jumanji: Open World", "7:3")])
        self.assertEqual(H.read_once_done(WK, self.csv), {"7:1", "7:2"})

    def test_an_opening_weekend_is_never_cut(self):
        self.assertEqual(H.read_once_done("2026-12-18", self.csv), set())

    def test_no_file_reads_everything(self):
        self.assertEqual(H.read_once_done(WK, self.csv + ".none"), set())

    def test_a_showing_read_once_is_still_found_by_the_post_show_count(self):
        after = datetime(2027, 1, 1, 1, 30, tzinfo=timezone.utc)      # 30 min after a 19:00 CT start
        got = A.stored_post_sessions(WK, after, path=self.csv)
        self.assertEqual([(s["sessionId"], t) for s, _c, t in got], [("1", "Avengers: Doomsday")])


class AlamoPassTest(Base):
    def test_reads_new_showings_and_other_films_only(self):
        def sess(sid):
            return {"cinemaId": "7", "sessionId": sid, "businessDateClt": "2026-12-31",
                    "showTimeUtc": "2027-01-01T01:00:00", "showTimeClt": "2026-12-31T19:00:00"}
        picks = [(sess("1"), {}, "Avengers: Doomsday"), (sess("2"), {}, "Avengers: Doomsday"),
                 (sess("3"), {}, "Jumanji: Open World")]
        read = []

        def get(path, timeout=30):
            if "cclamp" in path:
                return {"data": {"marketSummaries": [{"slug": "m"}]}}
            if "/schedule/" in path:
                return {"data": {}}
            read.append(path.rsplit("/", 1)[1])
            return {"data": {"seatingData": {}}}
        with mock.patch.object(A, "ALAMO_CSV", self.csv), mock.patch.object(A, "_get", side_effect=get), \
                mock.patch.object(A, "select_sessions", return_value=picks), \
                mock.patch.object(A, "seat_counts", return_value={"total": 0}), \
                mock.patch.object(A, "load_progress", return_value=(None, set())), \
                mock.patch.object(A, "filter_unchanged", side_effect=lambda rows, _p: rows), \
                mock.patch.object(A, "append_unique_fandango_rows", return_value=(0, 0)), \
                mock.patch.object(A.time, "sleep"):
            t = A.collect(weekend_of=WK, titles=["Avengers: Doomsday", "Jumanji: Open World"], now_utc=NOW)
        self.assertEqual(sorted(read), ["2", "3"])
        self.assertEqual((t["read_once_skipped"], t["matched"]), (1, 2))


class HarkinsPassTest(Base):
    def test_reads_new_showings_and_other_films_only(self):
        read = []

        def get(url, *a, **k):
            if url.endswith("/theatres"):
                return {"data": {"regions": [{"theatres": [{"id": 7, "name": "X"}]}]}}
            if "/schedules/" in url:
                return {"data": {"movies": []}}
            if "GetSeatPlan" in url:
                read.append(url.rsplit("/", 1)[1])
            return {"data": {"theatre": {"value": [{"id": "0001"}]}}}
        perfs = [({"sessionId": "1"}, "Avengers: Doomsday"), ({"sessionId": "2"}, "Dune: Part Three"),
                 ({"sessionId": "3"}, "Jumanji: Open World")]
        with mock.patch.object(K, "HARKINS_CSV", self.csv), mock.patch.object(K, "_get", side_effect=get), \
                mock.patch.object(K, "window_dates", return_value=["2026-12-31"]), \
                mock.patch.object(K, "pick_performances", return_value=perfs), \
                mock.patch.object(K, "seat_counts", return_value={"total": 0}), \
                mock.patch.object(K, "load_progress", return_value=(None, set())), \
                mock.patch.object(K, "filter_unchanged", side_effect=lambda rows, _p: rows), \
                mock.patch.object(K, "append_unique_fandango_rows", return_value=(0, 0)), \
                mock.patch.object(K.time, "sleep"):
            t = K.collect(weekend_of=WK, titles=["Avengers: Doomsday"], now_utc=NOW)
        self.assertEqual(read, ["2", "3"])
        self.assertEqual((t["read_once_skipped"], t["matched"]), (1, 2))


class CoverageTest(unittest.TestCase):
    def test_a_read_once_film_counts_from_before_the_window(self):
        rows = [{"weekend_of": WK, "movie_title": f, "theatre_name": "t", "snapshot_time": "2026-12-28T00:00:00"}
                for f in ("Avengers: Doomsday", "Werwulf")]
        got = T.theatres_read(rows, "2026-12-30T00:00:00", "2026-12-31T00:00:00", lambda _w, f: f.startswith("Aveng"))
        self.assertEqual(list(got[WK]), ["Avengers: Doomsday"])


if __name__ == "__main__":
    unittest.main()
