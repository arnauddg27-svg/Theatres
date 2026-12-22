"""Starting a weekend before its Monday (2026-12-13, Avengers: Doomsday and
Dune: Part Three) and the Monday-morning title gap it exposed."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scraper  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "schedule_box_office_pipeline_early", ROOT / "scripts" / "schedule_box_office_pipeline.py")
schedule = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = schedule
spec.loader.exec_module(schedule)


class WeekendOverrideTest(unittest.TestCase):
    def test_a_friday_date_is_taken(self):
        self.assertEqual("2026-12-18", scraper.collect_weekend_override({"COLLECT_WEEKEND_OF": " 2026-12-18 "}))

    def test_unset_or_wrong_values_leave_the_lane_on_its_own_weekend(self):
        self.assertIsNone(scraper.collect_weekend_override({}))
        self.assertIsNone(scraper.collect_weekend_override({"COLLECT_WEEKEND_OF": ""}))
        self.assertIsNone(scraper.collect_weekend_override({"COLLECT_WEEKEND_OF": "next week"}))
        self.assertIsNone(scraper.collect_weekend_override({"COLLECT_WEEKEND_OF": "2026-12-17"}))   # a Thursday

    def test_every_pre_lane_reads_the_override_and_the_post_census_does_not(self):
        for lane in ("cinemark", "alamo", "harkins", "webedia", "fandango"):
            src = (ROOT / f"{lane}_collect.py").read_text()
            self.assertIn("collect_weekend_override()", src, lane)
        for lane in ("cinemark", "alamo", "harkins"):
            src = (ROOT / f"{lane}_collect.py").read_text()
            post = src.index('opening_weekend_friday(datetime.now())')
            self.assertLess(post, src.index("collect_weekend_override()", post), lane)   # the post branch comes first
        workflow = (ROOT.parent / ".github" / "workflows" / "box-office-pipeline.yml").read_text()
        self.assertEqual(5, workflow.count("COLLECT_WEEKEND_OF: ${{ github.event.inputs.weekend_of }}"))


class TrackedOrLiveTitlesTest(unittest.TestCase):
    def _run(self, tracked, live=(), openers=None, fail=False):
        calls = []

        def fetch():
            calls.append("fetch")
            if fail:
                raise RuntimeError("gamma down")
            return [{"movie_title": t} for t in live]

        with mock.patch.object(scraper, "tracked_movie_titles_from_state", return_value=list(tracked)), \
                mock.patch.object(scraper, "fetch_polymarket_box_office", side_effect=fetch), \
                mock.patch.object(scraper, "select_collection_markets",
                                  side_effect=lambda markets, *a, **k: markets), \
                mock.patch.object(scraper.holdover, "without_holdovers",
                                  return_value=list(tracked if openers is None else openers)):
            return scraper.tracked_or_live_titles("2026-12-18", "test"), calls

    def test_a_tracked_opening_needs_no_lookup(self):
        titles, calls = self._run(["Avengers: Doomsday"], live=["Dune: Part Three"])
        self.assertEqual((["Avengers: Doomsday"], []), (titles, calls))

    def test_an_empty_list_takes_the_films_polymarket_lists(self):
        titles, _ = self._run([], live=["Avengers: Doomsday", "Dune: Part Three"])
        self.assertEqual(["Avengers: Doomsday", "Dune: Part Three"], titles)

    def test_a_list_of_holdovers_only_still_gets_the_openers(self):
        titles, _ = self._run(["Zero A.D.: The Birth of Christ"], openers=[],
                              live=["Avengers: Doomsday", "Zero A.D.: The Birth of Christ"])
        self.assertEqual(["Zero A.D.: The Birth of Christ", "Avengers: Doomsday"], titles)

    def test_a_failed_lookup_keeps_what_is_tracked(self):
        titles, calls = self._run([], fail=True)
        self.assertEqual(([], ["fetch"]), (titles, calls))


class EarlyRegalSlotsTest(unittest.TestCase):
    def _names(self, now):
        return [slot.name for _, slot in schedule.candidate_due_slots(
            now=schedule.parse_utc(now), lookback_minutes=75, mode="primary", fallback_grace_minutes=5)]

    def test_the_nine_morning_slots_run_on_the_one_monday_only(self):
        early = [s for s in schedule.SLOTS if s.name.startswith("snapshot fandango early")]
        self.assertEqual([f"snapshot fandango early {h:02d}Z" for h in range(6, 15)], [s.name for s in early])
        self.assertTrue(all(s.only_date == "2026-12-14" and s.cron_days == frozenset({1}) for s in early))
        self.assertIn("snapshot fandango early 06Z", self._names("2026-12-14T06:10:00Z"))
        self.assertIn("snapshot fandango early 14Z", self._names("2026-12-14T14:05:00Z"))
        for other in ("2026-12-07T06:10:00Z", "2026-12-21T06:10:00Z", "2026-12-15T06:10:00Z"):
            self.assertFalse([n for n in self._names(other) if "early" in n], other)

    def test_they_read_the_shards_the_same_hours_read_on_other_days(self):
        weekly = {s.hour: s.inputs["fandango_shard"] for s in schedule.SLOTS
                  if s.title == "box office scrape-fandango ALL" and not s.only_date
                  and 6 <= s.hour <= 14 and s.inputs.get("fandango_order") is None and 2 in s.cron_days}
        early = {s.hour: s.inputs["fandango_shard"] for s in schedule.SLOTS if s.only_date}
        self.assertEqual(weekly, early)
        self.assertTrue(all("fandango_order" not in s.inputs for s in schedule.SLOTS if s.only_date))

    def test_reconcile_ledger_expects_them_on_the_one_monday_only(self):
        import datetime as dt
        def early(d):
            return [s.name for _, s in schedule.expected_slots_for_date(dt.date.fromisoformat(d))
                    if s.name.startswith("snapshot fandango early")]
        self.assertEqual(9, len(early("2026-12-14")))
        for other in ("2026-12-07", "2026-12-21", "2026-12-28"):
            self.assertEqual([], early(other), other)

    def test_no_weekly_slot_carries_a_date(self):
        self.assertEqual(9, sum(1 for s in schedule.SLOTS if s.only_date))


if __name__ == "__main__":
    unittest.main()
