import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harkins_collect as H  # noqa: E402

DAY = {"movies": [
    {"movieId": 16093, "performances": [
        {"showtimeUtc": "9/27/2026 2:35:00 AM", "showtime": "September 26, 2026 7:35 PM",
         "url": "https://harkins.com/ticketing/theatre/16/movie/HO00016093/session/573969/date/2026-09-26 19:35"},
        {"showtimeUtc": "9/26/2026 6:15:00 PM", "showtime": "September 26, 2026 11:15 AM",
         "url": "https://harkins.com/ticketing/theatre/16/movie/HO00016093/session/576394/date/2026-09-26 11:15"}]},
    {"movieId": 16074, "performances": [
        {"showtimeUtc": "9/27/2026 2:00:00 AM", "showtime": "September 26, 2026 7:00 PM",
         "url": "https://harkins.com/ticketing/theatre/16/movie/HO00016074/session/1/date/2026-09-26 19:00"}]},
]}
TITLES = {16093: "Heart of the Beast", 16074: "Some Other Film"}
TARGET = {"heart-of-the-beast": "Heart of the Beast"}


class HarkinsLaneTest(unittest.TestCase):
    def test_sold_is_capacity_minus_open(self):
        self.assertEqual({"total": 119, "sold": 32, "available": 87, "broken": 0, "price_cents": None},
                         H.seat_counts({"numberOfSeats": 119, "openSeats": 87}))

    def test_day_schedule_format_is_normalized(self):
        p = H.normalize_performance(DAY["movies"][0]["performances"][0])
        self.assertEqual(("573969", "2026-09-26", "2026-09-27T02:35:00Z", "2026-09-26T19:35:00"),
                         (p["sessionId"], p["businessDate"], p["showtimeUTCDate"], p["showtimeDate"]))

    def test_pre_and_post_windows(self):
        now = datetime(2026, 9, 27, 2, 0, tzinfo=timezone.utc)
        pre = H.pick_performances(DAY, TITLES, TARGET, now, "pre")
        self.assertEqual(["573969"], [p["sessionId"] for p, _ in pre])            # 11:15 started, other film untracked
        post = H.pick_performances(DAY, TITLES, TARGET, datetime(2026, 9, 27, 3, 0, tzinfo=timezone.utc), "post")
        self.assertEqual(["573969"], [p["sessionId"] for p, _ in post])           # 25 min after start

    def test_theatre_time_zones(self):
        self.assertEqual("America/Phoenix", H.theatre_tz({"state": "AZ", "timeZone": {"id": "US Mountain Standard Time"}}))
        self.assertEqual("America/Los_Angeles", H.theatre_tz({"state": "CA", "timeZone": {"id": "Pacific Standard Time"}}))
        self.assertEqual("America/Chicago", H.theatre_tz({"state": "OK", "timeZone": {"id": "Central Standard Time"}}))
        self.assertEqual("America/Denver", H.theatre_tz({"state": "CO", "timeZone": {"id": "Mountain Standard Time"}}))


    def test_post_reads_stored_sessions_after_start(self):
        import tempfile, os
        from fandango_collect import append_unique_fandango_rows
        th = {"id": 16, "name": "Arizona Mills 18", "city": "Tempe", "state": "AZ", "timeZone": {"id": "US Mountain Standard Time"}}
        perf = H.normalize_performance(DAY["movies"][0]["performances"][0])      # 19:35 MST = 02:35Z
        before = datetime(2026, 9, 27, 1, 50, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "h.csv")
            row = H.build_row(th, perf, "Heart of the Beast", H.seat_counts({"numberOfSeats": 119, "openSeats": 87}),
                              "2026-09-25", "r", before, vista_id="0000000002")
            append_unique_fandango_rows([row], csv_path=__import__("pathlib").Path(path))
            got = H.stored_post_performances("2026-09-25", datetime(2026, 9, 27, 2, 51, tzinfo=timezone.utc), path=path)
            self.assertEqual([(16, "573969", "0000000002")], [(t, p["sessionId"], p["vistaId"]) for t, p, _ in got])
            self.assertEqual([], H.stored_post_performances("2026-09-25", before, path=path))
            # 2026-11-19: 24 h before the start is not "after the start"
            day_early = datetime(2026, 9, 26, 2, 51, tzinfo=timezone.utc)
            self.assertEqual([], H.stored_post_performances("2026-09-25", day_early, path=path))


if __name__ == "__main__":
    unittest.main()


class PrePassWeekendTest(unittest.TestCase):
    """2026-09-28: Monday 00:40Z pre passes anchored to the NEXT weekend (no
    titles) and skipped Sunday's remaining shows."""

    def test_early_monday_reads_the_playing_weekend(self):
        from datetime import datetime, timezone
        from scraper import opening_weekend_friday, phase1_weekend_anchor
        import alamo_collect as A
        import harkins_collect as H
        early = datetime(2026, 9, 28, 0, 40, tzinfo=timezone.utc)      # Sunday 8:40pm ET
        noon = datetime(2026, 9, 28, 13, 0, tzinfo=timezone.utc)
        for mod in (A, H):
            self.assertEqual(opening_weekend_friday(early.replace(tzinfo=None)), mod.pre_pass_weekend(early))
            self.assertEqual("2026-09-25", mod.pre_pass_weekend(early))
            self.assertEqual(phase1_weekend_anchor(noon.replace(tzinfo=None), full_weekend=True),
                             mod.pre_pass_weekend(noon))


class LoudFailThresholdTest(unittest.TestCase):
    def test_single_failed_read_is_not_an_outage(self):
        import alamo_collect as A
        import harkins_collect as H
        for mod in (A, H):
            self.assertEqual(5, mod.LOUD_FAIL_MIN_MATCHED)


class FilterUnchangedTest(unittest.TestCase):
    def test_only_changed_readings_are_kept(self):
        import tempfile, os
        from fandango_collect import filter_unchanged
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.csv")
            open(p, "w").write("showtime_id,movie_title,reserved_seats,row_kind\n1:1,F,10,harkins-api\n")
            rows = [{"showtime_id": "1:1", "movie_title": "F", "reserved_seats": 10, "row_kind": "harkins-api"},   # unchanged
                    {"showtime_id": "1:1", "movie_title": "F", "reserved_seats": 12, "row_kind": "harkins-api"},   # changed
                    {"showtime_id": "1:1", "movie_title": "F", "reserved_seats": 12, "row_kind": "post-show-census"},
                    {"showtime_id": "1:1", "movie_title": "F", "reserved_seats": 12, "row_kind": "post-show-census"},
                    {"showtime_id": "2:9", "movie_title": "F", "reserved_seats": 0, "row_kind": "harkins-api"}]      # new
            kept = filter_unchanged(rows, p)
            self.assertEqual([(12, "harkins-api"), (12, "post-show-census"), (0, "harkins-api")],
                             [(r["reserved_seats"], r["row_kind"]) for r in kept])


class HarkinsStallTest(unittest.TestCase):
    """Pre 12:50Z 2026-10-28 hung on one request until the 45-min step kill."""

    def test_stalled_request_is_cut_off(self):
        import time
        from unittest import mock
        with mock.patch.object(H, "_fetch", side_effect=lambda url, timeout: time.sleep(5)):
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                H._get("https://example.invalid/x", max_sec=0.2)
            self.assertLess(time.monotonic() - t0, 2)

    def test_deadline_saves_rows_already_read(self):
        from unittest import mock
        theatres = {"data": {"regions": [{"theatres": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]}]}}
        now = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
        perf = {"sessionId": "573969", "showtimeUtc": "2026-09-27T02:35:00Z"}
        calls = []

        def fake_get(url, *a, **k):
            calls.append(url)
            if url.endswith("/theatres"):
                return theatres
            if "/schedules/" in url:
                return {"data": {"movies": []}}
            if "GetTheatreShowtime" in url:
                return {"data": {"theatre": {"value": [{"id": "V1"}]}}}
            return {"data": {}}

        written = {}
        with mock.patch.object(H, "_get", side_effect=fake_get), \
             mock.patch.object(H, "DEADLINE_SEC", 10.0), \
             mock.patch.object(H, "load_progress", return_value=(None, set())), \
             mock.patch.object(H, "save_progress"), \
             mock.patch.object(H.time, "monotonic", side_effect=[0.0, 0.0] + [100.0] * 10), \
             mock.patch.object(H, "SLEEP", 0.0), \
             mock.patch.object(H, "seat_counts", return_value={"total": 100, "sold": 5}), \
             mock.patch.object(H, "build_row", return_value={"showtime_id": "1:573969"}), \
             mock.patch.object(H, "pick_performances", return_value=[(perf, "Heart of the Beast")]), \
             mock.patch.object(H, "append_unique_fandango_rows",
                               side_effect=lambda rows, csv_path: (written.setdefault("n", len(rows)), 0)), \
             mock.patch.object(H, "filter_unchanged", side_effect=lambda rows, p: rows):
            t = H.collect(weekend_of="2026-09-25", titles=["Heart of the Beast"], now_utc=now)
        self.assertEqual(1, t["deadline_skipped"])     # theatre B left unread
        self.assertEqual(1, t["theatres"])
        self.assertEqual(3, written["n"])               # theatre A rows (3 dates) still saved


class ResumeTest(unittest.TestCase):
    """2026-11-28: a pre pass cut at its deadline failed, and every retry
    reshuffled and walked from zero (9 of 16 passes failed that week)."""

    def _attempt(self, td, now, walk=25, n=32):
        from pathlib import Path
        from unittest import mock
        import harkins_collect as H
        theatres = [{"id": i, "name": f"T{i}"} for i in range(1, n + 1)]
        clock, walked = [0.0], []

        def fake_get(url, timeout=30, max_sec=None):
            if url.endswith("/theatres"):
                return {"data": {"regions": [{"theatres": [dict(t) for t in theatres]}]}}
            tid = url.split("/theatres/")[1].split("/")[0]
            if tid not in walked:
                walked.append(tid)
                clock[0] += H.DEADLINE_SEC / walk + 0.001          # `walk` theatres fit in the deadline
            return {"data": {"movies": []}}

        with mock.patch.object(H, "_get", fake_get), \
                mock.patch.object(H, "HARKINS_CSV", Path(td) / "h.csv"), \
                mock.patch.object(H, "SLEEP", 0), \
                mock.patch.object(H.time, "monotonic", lambda: clock[0]):
            totals = H.collect(weekend_of="2026-11-27", titles=["Hexed"], mode="pre", now_utc=now)
        return totals, walked

    def test_a_retry_walks_the_unread_theatres_first_and_is_judged_on_what_no_attempt_read(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        import harkins_collect as H
        now = datetime(2026, 11, 27, 0, 50, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            first, walked1 = self._attempt(td, now)
            self.assertEqual(first["deadline_skipped"], 32 - len(walked1))
            self.assertGreater(first["deadline_skipped"], H.MAX_UNREAD_SHARE * 32)      # the slot fails
            _started, read = H.load_progress("2026-11-27", now + timedelta(minutes=40),
                                             path=H.Path(td) / H.HARKINS_PROGRESS_NAME)
            self.assertEqual(read, set(walked1))
            second, walked2 = self._attempt(td, now + timedelta(minutes=40))
            unread = {str(i) for i in range(1, 33)} - set(walked1)
            self.assertEqual(set(walked2[:len(unread)]), unread)                         # unread go first
            self.assertEqual(second["deadline_skipped"], 0)                              # every theatre read by some attempt
            _started, left = H.load_progress("2026-11-27", now + timedelta(minutes=80),
                                             path=H.Path(td) / H.HARKINS_PROGRESS_NAME)
            self.assertEqual(left, set())                                                # nothing left to resume

    def test_progress_from_an_earlier_slot_is_ignored(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 11, 27, 0, 50, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            self._attempt(td, now)
            later, walked = self._attempt(td, now + timedelta(hours=4))                  # the next slot
            self.assertEqual(later["deadline_skipped"], 32 - len(walked))

    def test_the_commit_step_carries_the_progress_file(self):
        from pathlib import Path
        wf = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "box-office-pipeline.yml").read_text()
        line = next(l for l in wf.splitlines() if "commit_lane.sh harkins" in l)
        self.assertIn("box-office-tracker/data/harkins-pre-progress.json", line)
