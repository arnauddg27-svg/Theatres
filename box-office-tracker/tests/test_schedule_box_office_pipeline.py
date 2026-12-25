import datetime as dt
import importlib.util
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCHEDULER = ROOT / "box-office-tracker" / "scripts" / "schedule_box_office_pipeline.py"


spec = importlib.util.spec_from_file_location("schedule_box_office_pipeline", SCHEDULER)
schedule = importlib.util.module_from_spec(spec)
assert spec and spec.loader
sys.modules[spec.name] = schedule
spec.loader.exec_module(schedule)


class RegularScrapeLateRetryTest(unittest.TestCase):
    """2026-11-14: the 07Z regular run failed its ET leg at 09:05Z but only
    concluded at 11:20Z, 260 min after the slot — past the watchdog's 240 min
    lookback, so Friday's ET post-show finals were never retried."""

    def _names(self, now, lookback=240, mode="watchdog"):
        return [slot.name for _, slot in schedule.candidate_due_slots(
            now=schedule.parse_utc(now), lookback_minutes=lookback, mode=mode, fallback_grace_minutes=5)]

    def test_regular_scrape_stays_due_for_ten_hours(self):
        self.assertIn("regular scrape 07Z", self._names("2026-11-14T11:22:00Z"))          # Saturday
        self.assertIn("regular scrape 07Z", self._names("2026-11-14T16:59:00Z"))
        self.assertNotIn("regular scrape 07Z", self._names("2026-11-14T17:01:00Z"))
        self.assertIn("regular scrape 07Z", self._names("2026-11-14T11:22:00Z", lookback=75, mode="primary"))

    def test_late_snapshot_stays_due_for_six_hours(self):
        # 2026-11-15: the run concluded 06:27:45Z; the 06:32Z tick must still see it.
        self.assertIn("snapshot 02:30Z", self._names("2026-11-15T06:32:00Z"))
        self.assertIn("snapshot 02:30Z", self._names("2026-11-15T08:29:00Z"))
        self.assertNotIn("snapshot 02:30Z", self._names("2026-11-15T08:31:00Z"))

    def test_other_slots_keep_the_callers_lookback(self):
        names = self._names("2026-11-14T11:22:00Z")
        self.assertNotIn("snapshot 02:30Z", names)            # 8 h 52 min old
        self.assertNotIn("snapshot 22:30Z", self._names("2026-11-15T02:31:00Z"))      # 4 h 01 min old
        self.assertNotIn("regular scrape 07Z", self._names("2026-11-12T11:22:00Z"))   # Thursday: not a scrape day


class ScheduleBoxOfficePipelineTest(unittest.TestCase):
    def test_primary_catches_delayed_snapshot_tick_inside_lookback(self):
        due = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-24T03:30:00Z"),
            lookback_minutes=75,
            mode="primary",
            fallback_grace_minutes=90,
        )

        # The late-night slots inside this lookback window: the AMC snapshot
        # at 02:30Z, the Alamo walk-in loop at 02:40Z (UTC Sunday = a
        # Saturday show night) and the Fandango lane at 03:00Z — a Regal
        # census slot on a show night since 2026-10-27 (sorted by scheduled_at).
        # The 00:50Z Harkins pre pass stays due for 3 h (2026-12-25) so a
        # pass that failed at its deadline is still retried.
        names = [slot.name for _, slot in due]
        self.assertEqual(
            ["harkins pre 00:50Z", "webedia 02:15Z", "snapshot 02:30Z", "alamo post loop 02:40Z", "harkins post 02:55Z",
             "snapshot fandango census 03Z"],
            [name for name in names if not name.startswith("cinemark day")],
        )
        # ... and, since 2026-12-13, the 24 slices of Cinemark's evening pass
        # on a Saturday or Sunday show night (02:20-02:53Z).
        self.assertEqual({f"cinemark day 02:20Z s{s}" for s in range(schedule.CINEMARK_POST_SLICES)},
                         {name for name in names if name.startswith("cinemark day")})
        friday_night = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-23T03:30:00Z"), lookback_minutes=75, mode="primary",
            fallback_grace_minutes=90)
        self.assertFalse([slot.name for _, slot in friday_night if slot.name.startswith("cinemark day")])

    def test_a_census_slice_stays_due_for_six_hours(self):
        # 2026-12-05: a slice was due for 75 minutes; the night of 11-07 had
        # three scheduler ticks and Friday's Cinemark count was lost.
        self.assertEqual(360, schedule.CINEMARK_POST_LOOKBACK_MINUTES)
        names = {f"cinemark post 06:20Z s{s}" for s in range(schedule.CINEMARK_POST_SLICES)}
        self.assertEqual(names, {n for n in schedule.SLOT_MIN_LOOKBACK_MINUTES if n.startswith("cinemark post")})
        import datetime as dt
        due = lambda h, m: {s.name for _, s in schedule.candidate_due_slots(
            now=dt.datetime(2026, 12, 12, h, m, tzinfo=dt.timezone.utc), lookback_minutes=75,
            mode="primary", fallback_grace_minutes=0)}
        self.assertTrue(names <= due(11, 30))                  # five hours after: every slice still due
        self.assertIn("cinemark post 06:20Z s23", due(12, 50))
        self.assertNotIn("cinemark post 06:20Z s0", due(12, 30))
        self.assertFalse(names & due(13, 0))
        self.assertNotIn("webedia 06:15Z", due(8, 0))           # other slots keep the general lookback

    def test_a_harkins_pre_pass_that_hit_its_deadline_is_still_due_for_a_retry(self):
        # 2026-12-24: the 12:50Z pass ran 13:01-13:59Z and failed at its
        # deadline; the 75-minute lookback closed at 14:05Z and it was never retried.
        import datetime as dt
        due = lambda h, m: {s.name for _, s in schedule.candidate_due_slots(
            now=dt.datetime(2026, 12, 24, h, m, tzinfo=dt.timezone.utc), lookback_minutes=75,
            mode="primary", fallback_grace_minutes=0)}
        self.assertIn("harkins pre 12:50Z", due(14, 30))
        self.assertIn("harkins pre 12:50Z", due(15, 45))
        self.assertNotIn("harkins pre 12:50Z", due(16, 0))       # gone before the 16:50Z pass
        self.assertNotIn("alamo pre 12:40Z", due(14, 30))         # other slots keep the general lookback

    def test_the_morning_forecast_stays_due_until_the_afternoon_one(self):
        import datetime as dt
        due = lambda h, m: {s.name for _, s in schedule.candidate_due_slots(
            now=dt.datetime(2026, 12, 13, h, m, tzinfo=dt.timezone.utc), lookback_minutes=75,
            mode="primary", fallback_grace_minutes=0)}
        self.assertIn("forecast 10:20Z", due(10, 25))
        self.assertIn("forecast 10:20Z", due(15, 15))            # a scheduler gap of hours still runs it
        self.assertNotIn("forecast 10:20Z", due(15, 25))
        self.assertNotIn("forecast 16:20Z", due(17, 40))         # the others keep the general lookback
        self.assertEqual(300, schedule.SLOT_MIN_LOOKBACK_MINUTES["forecast 10:20Z"])

    def test_the_weekly_calibrate_stays_due_for_a_day(self):
        # 2026-12-09: a dispatch outage skipped the Wednesday 12Z calibrate
        # and the 12-04 weekend was not recorded for a week.
        import datetime as dt
        due = lambda d, h, m: {s.name for _, s in schedule.candidate_due_slots(
            now=dt.datetime(2026, 12, d, h, m, tzinfo=dt.timezone.utc), lookback_minutes=75,
            mode="primary", fallback_grace_minutes=0)}
        self.assertIn("calibrate Wednesday 12Z", due(16, 12, 5))
        self.assertIn("calibrate Wednesday 12Z", due(16, 23, 0))   # hours late still runs
        self.assertIn("calibrate Wednesday 12Z", due(17, 11, 55))
        self.assertNotIn("calibrate Wednesday 12Z", due(17, 12, 5))
        self.assertNotIn("calibrate Wednesday 12Z", due(15, 12, 5))
        self.assertLessEqual(schedule.CALIBRATE_LOOKBACK_MINUTES, 1440)

    def test_one_run_listing_serves_every_slot_of_a_tick(self):
        import datetime as dt
        calls = []

        class Client:
            repo = "o/r"
            def request_json(self, method, path, body=None):
                calls.append(path)
                return {"workflow_runs": []}

        client = Client()
        t0 = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.timezone.utc)
        schedule.list_recent_dispatch_runs(client=client, workflow="w.yml", since=t0)
        schedule.list_recent_dispatch_runs(client=client, workflow="w.yml", since=t0 + dt.timedelta(minutes=30))
        self.assertEqual(1, len(calls))                          # the earlier listing covers the later window
        schedule.list_recent_dispatch_runs(client=client, workflow="w.yml", since=t0 - dt.timedelta(hours=2))
        self.assertEqual(2, len(calls))                          # an older window needs its own
        schedule.list_recent_dispatch_runs(client=Client(), workflow="w.yml", since=t0)
        self.assertEqual(3, len(calls))                          # another tick's client starts fresh

    def test_fandango_slot_dispatches_isolated_phase(self):
        slot = next(s for s in schedule.SLOTS if s.name == "snapshot fandango 03Z")
        self.assertEqual(slot.inputs["phase"], "scrape-fandango")
        self.assertEqual((slot.hour, slot.minute), (3, 0))
        # Pre-sale pass on the pre-opening (Mon-Wed) nights only; on show nights
        # the same hour is a Regal census slot (2026-10-27).
        self.assertEqual(slot.cron_days, frozenset({2, 3, 4}))
        census = next(s for s in schedule.SLOTS if s.name == "snapshot fandango census 03Z")
        self.assertEqual(census.cron_days, frozenset({5, 6, 0, 1}))
        self.assertEqual(census.inputs["fandango_order"], "census")

    def test_fandango_full_pool_plus_core_second_pass(self):
        fan = [s for s in schedule.SLOTS if s.inputs.get("phase") == "scrape-fandango"]
        pre = [s for s in fan if not s.name.startswith(schedule.AMC_BRIDGE_SLOT_PREFIX)
               and "census" not in s.name and not s.only_date]     # one-date slots: test_early_start.py
        census = [s for s in fan if "census" in s.name]
        self.assertTrue(all(s.inputs["fandango_num_shards"] == "6" for s in fan))
        # Pre-sale passes: 03-05Z pre-opening nights, 06-14Z every night but UTC Monday.
        by_hour = {s.hour: (int(s.inputs["fandango_shard"]), s.cron_days) for s in pre}
        self.assertEqual(sorted(by_hour), list(range(3, 15)))
        for h in range(3, 6):
            self.assertEqual(by_hour[h], (h - 3, frozenset({2, 3, 4})))
        for h in range(6, 15):
            self.assertEqual(by_hour[h][1], frozenset({0, 2, 3, 4, 5, 6}))
        self.assertTrue(all("fandango_order" not in s.inputs for s in pre))
        # Census slots: show evenings 00-05Z (UTC Fri-Mon) and show days 15-23Z.
        self.assertTrue(all(s.inputs["fandango_order"] == "census" for s in census))
        self.assertEqual(sorted({s.hour for s in census}), [0, 1, 2, 3, 4, 5, 15, 16, 17, 18, 19, 20, 21, 22, 23])
        # Fandango's sustained-rate limit: never two Fandango slots in the same
        # hour of the same UTC day.
        seen = {}
        for s in fan:
            for d in s.cron_days:
                self.assertNotIn((d, s.hour), seen, f"{s.name} vs {seen.get((d, s.hour))}")
                seen[(d, s.hour)] = s.name

    def test_snapshot_does_not_run_sunday_night_local_time(self):
        due = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-25T03:30:00Z"),
            lookback_minutes=75,
            mode="primary",
            fallback_grace_minutes=90,
        )

        self.assertNotIn("snapshot 02:30Z", [slot.name for _, slot in due])

    def test_snapshot_slots_cover_monday_through_wednesday(self):
        # 2026-05-04 is a Monday UTC: both daytime snapshot slots must fire.
        daytime = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-04T23:00:00Z"),
            lookback_minutes=720,
            mode="primary",
            fallback_grace_minutes=90,
        )
        names = [slot.name for _, slot in daytime]
        self.assertIn("snapshot 14:30Z", names)
        self.assertIn("snapshot 22:30Z", names)

        # Monday and Tuesday night locally = 02:30Z on UTC Tue/Wed.
        for utc_day in ("2026-05-05", "2026-05-06"):
            night = schedule.candidate_due_slots(
                now=schedule.parse_utc(f"{utc_day}T03:30:00Z"),
                lookback_minutes=75,
                mode="primary",
                fallback_grace_minutes=90,
            )
            self.assertIn(
                "snapshot 02:30Z",
                [slot.name for _, slot in night],
                utc_day,
            )

    def test_fandango_preopening_nights_and_weekend_only_near_pass(self):
        # Monday night local = UTC Tuesday: the overnight fandango pass fires.
        monday_night = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-05T03:30:00Z"),  # Tuesday UTC 03:30
            lookback_minutes=75,
            mode="primary",
            fallback_grace_minutes=90,
        )
        self.assertIn(
            "snapshot fandango 03Z",
            [slot.name for _, slot in monday_night],
        )

        # Sunday night local = UTC Monday: only the Regal census slots fire
        # (Sunday evening shows); no pre-sale pass.
        sunday_night = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-04T11:30:00Z"),  # Monday UTC
            lookback_minutes=720,
            mode="primary",
            fallback_grace_minutes=90,
        )
        names = [s.name for _, s in sunday_night if "fandango" in s.name]
        self.assertTrue(names)
        self.assertTrue(all("census" in n for n in names), names)

        # Tuesday afternoon UTC: the near-showtime pass stays weekend-only.
        tuesday_pm = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-05T20:30:00Z"),  # Tuesday UTC
            lookback_minutes=330,
            mode="primary",
            fallback_grace_minutes=90,
        )
        self.assertEqual(
            [],
            [s.name for _, s in tuesday_pm if "fandango census" in s.name],
        )

    def test_weekly_phase1_schedule_has_all_monday_slots(self):
        due = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-04T23:30:00Z"),  # Monday UTC
            lookback_minutes=720,
            mode="primary",
            fallback_grace_minutes=90,
        )

        names = [slot.name for _, slot in due]
        for slot_name in (
            "collect-links ET 13Z",
            "collect-links CT 15Z",
            "collect-links PT 17Z",
            "collect-links ET 19Z",
            "collect-links CT 21Z",
            "collect-links PT 23Z",
        ):
            self.assertIn(slot_name, names)

    def test_watchdog_uses_short_grace_to_protect_snapshot_date_boundary(self):
        too_early = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-24T02:59:00Z"),
            lookback_minutes=240,
            mode="watchdog",
            fallback_grace_minutes=30,
        )
        ready = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-24T03:00:00Z"),
            lookback_minutes=240,
            mode="watchdog",
            fallback_grace_minutes=30,
        )

        # Membership on the slot under test: other slots (e.g. the Saturday
        # 23Z fandango near pass) legitimately share these windows.
        self.assertNotIn("snapshot 02:30Z", [s.name for _, s in too_early])
        self.assertIn("snapshot 02:30Z", [s.name for _, s in ready])

    def test_weekly_phase1_schedule_has_all_tuesday_and_wednesday_slots(self):
        due = schedule.candidate_due_slots(
            now=schedule.parse_utc("2026-05-27T23:30:00Z"),
            lookback_minutes=720,
            mode="primary",
            fallback_grace_minutes=90,
        )

        names = [slot.name for _, slot in due]
        self.assertIn("collect-links ET 13Z", names)
        self.assertIn("collect-links CT 15Z", names)
        self.assertIn("collect-links PT 17Z", names)
        self.assertIn("collect-links ET 19Z", names)
        self.assertIn("collect-links CT 21Z", names)
        self.assertIn("collect-links PT 23Z", names)

    def test_recent_pipeline_run_blocks_duplicate_watchdog_dispatch_for_legacy_title(self):
        parent = self

        class FakeClient:
            repo = "owner/repo"

            def request_json(self, method, path, body=None):
                parent.assertEqual("GET", method)
                parent.assertIn("box-office-pipeline.yml", path)
                return {
                    "workflow_runs": [
                        {
                            "display_title": "box office scrape snapshot",
                            "created_at": "2026-05-24T03:40:00Z",
                            "html_url": "https://example.test/run",
                        }
                    ]
                }

        exists = schedule.recent_pipeline_run_exists(
            client=FakeClient(),
            workflow="box-office-pipeline.yml",
            titles=("box office scheduled snapshot 02:30Z", "box office scrape snapshot"),
            scheduled_at=schedule.parse_utc("2026-05-24T02:30:00Z"),
            now=schedule.parse_utc("2026-05-24T04:00:00Z"),
        )

        self.assertTrue(exists)

    def _run_exists_with(self, run):
        class FakeClient:
            repo = "owner/repo"

            def request_json(self, method, path, body=None):
                return {"workflow_runs": [run]}

        return schedule.recent_pipeline_run_exists(
            client=FakeClient(),
            workflow="box-office-pipeline.yml",
            titles=("box office scheduled snapshot 02:30Z", "box office scrape snapshot"),
            scheduled_at=schedule.parse_utc("2026-05-24T02:30:00Z"),
            now=schedule.parse_utc("2026-05-24T04:00:00Z"),
        )

    def test_failed_run_does_not_consume_its_slot(self):
        # A leg that died in 30s (queue wall, lock timeout, stale links) used to
        # count as "slot serviced", so neither scheduler ever retried it and the
        # weekend's capture was lost. A failure must leave the slot due.
        base = {"display_title": "box office scrape snapshot",
                "created_at": "2026-05-24T02:35:00Z",
                "html_url": "https://example.test/run",
                "status": "completed"}
        for bad in ("failure", "cancelled", "timed_out", "startup_failure"):
            with self.subTest(conclusion=bad):
                self.assertFalse(self._run_exists_with(dict(base, conclusion=bad)))
        for ok in ("success", "skipped"):
            with self.subTest(conclusion=ok):
                self.assertTrue(self._run_exists_with(dict(base, conclusion=ok)))

    def test_future_stamped_run_still_services_slot(self):
        # 2026-11-01 DST fall-back: GitHub reported created_at ~1 h ahead of
        # real time; the watchdog ignored those runs and re-dispatched each tick.
        run = {"display_title": "box office scrape snapshot",
               "created_at": "2026-05-24T05:00:00Z",  # now is 04:00Z
               "html_url": "https://example.test/run",
               "status": "completed", "conclusion": "success"}
        self.assertTrue(self._run_exists_with(run))
        failed = [dict(run, conclusion="failure", html_url=f"https://example.test/{i}")
                  for i in range(schedule.MAX_SLOT_RETRIES)]
        self.assertTrue(self._run_exists_with_many(failed))

    def _run_exists_with_many(self, runs):
        class FakeClient:
            repo = "owner/repo"

            def request_json(self, method, path, body=None):
                return {"workflow_runs": runs}

        return schedule.recent_pipeline_run_exists(
            client=FakeClient(),
            workflow="box-office-pipeline.yml",
            titles=("box office scheduled snapshot 02:30Z", "box office scrape snapshot"),
            scheduled_at=schedule.parse_utc("2026-05-24T02:30:00Z"),
            now=schedule.parse_utc("2026-05-24T04:00:00Z"),
        )

    def test_persistent_failure_stops_retrying(self):
        """Circuit breaker: retrying is right for a transient fault, wrong for a
        permanent one. An unresolvable seat-map collision failed the 22:30Z and
        02:30Z slots 8 times in one night, each run re-collecting ~2,000 rows
        and discarding them. After MAX_SLOT_RETRIES the slot must stop."""
        def failed(n):
            return [{"display_title": "box office scrape snapshot",
                     "created_at": "2026-05-24T02:35:00Z",
                     "html_url": f"https://example.test/run{i}",
                     "status": "completed", "conclusion": "failure"}
                    for i in range(n)]

        # under the limit -> still due, keep retrying
        self.assertFalse(self._run_exists_with_many(failed(schedule.MAX_SLOT_RETRIES - 1)))
        # at the limit -> stop re-dispatching
        self.assertTrue(self._run_exists_with_many(failed(schedule.MAX_SLOT_RETRIES)))

    def test_a_success_among_failures_still_holds_the_slot(self):
        runs = [{"display_title": "box office scrape snapshot",
                 "created_at": "2026-05-24T02:35:00Z",
                 "html_url": "https://example.test/ok",
                 "status": "completed", "conclusion": "success"}]
        runs += [{"display_title": "box office scrape snapshot",
                  "created_at": "2026-05-24T02:35:00Z",
                  "html_url": f"https://example.test/bad{i}",
                  "status": "completed", "conclusion": "failure"} for i in range(5)]
        self.assertTrue(self._run_exists_with_many(runs))

    def test_in_progress_run_still_holds_its_slot(self):
        # a run that is still going must NOT be duplicated
        self.assertTrue(self._run_exists_with({
            "display_title": "box office scrape snapshot",
            "created_at": "2026-05-24T02:35:00Z",
            "html_url": "https://example.test/run",
            "status": "in_progress", "conclusion": None}))

    def test_run_listing_is_unfiltered_and_pages_back_to_the_slot(self):
        """The event-filtered listing is search-backed and dropped older runs on
        2026-09-24, so a SUCCEEDED slot was re-dispatched every tick. The query
        must not filter server-side, and must page until it passes the slot."""
        paths = []
        newer = [{"display_title": f"other {i}", "event": "workflow_dispatch",
                  "created_at": "2026-05-24T03:50:00Z", "status": "completed",
                  "conclusion": "success"} for i in range(schedule.RUN_LIST_PAGE_SIZE)]
        slot_run = {"display_title": "box office scrape snapshot", "event": "workflow_dispatch",
                    "created_at": "2026-05-24T02:35:00Z", "html_url": "https://example.test/ok",
                    "status": "completed", "conclusion": "success"}
        pages = {1: newer, 2: [slot_run]}

        class FakeClient:
            repo = "owner/repo"

            def request_json(self, method, path, body=None):
                paths.append(path)
                page = int(path.rsplit("page=", 1)[1])
                return {"workflow_runs": pages.get(page, [])}

        exists = schedule.recent_pipeline_run_exists(
            client=FakeClient(), workflow="box-office-pipeline.yml",
            titles=("box office scheduled snapshot 02:30Z", "box office scrape snapshot"),
            scheduled_at=schedule.parse_utc("2026-05-24T02:30:00Z"),
            now=schedule.parse_utc("2026-05-24T04:00:00Z"))
        self.assertTrue(exists)
        self.assertEqual(2, len(paths))
        self.assertTrue(all("event=" not in p for p in paths), paths)

    def test_run_listing_ignores_non_dispatch_events_and_stops_paging(self):
        calls = []
        push_run = {"display_title": "box office scrape snapshot", "event": "push",
                    "created_at": "2026-05-24T02:35:00Z", "status": "completed", "conclusion": "success"}

        class FakeClient:
            repo = "owner/repo"

            def request_json(self, method, path, body=None):
                calls.append(path)
                return {"workflow_runs": [push_run]}

        runs = schedule.list_recent_dispatch_runs(
            client=FakeClient(), workflow="box-office-pipeline.yml",
            since=schedule.parse_utc("2026-05-24T02:25:00Z"))
        self.assertEqual([], runs)
        self.assertEqual(1, len(calls))          # short page -> no second request

    def test_scheduled_dispatch_sends_slot_metadata(self):
        class FakeClient:
            repo = "owner/repo"

            def __init__(self):
                self.requests = []

            def request_json(self, method, path, body=None):
                self.requests.append((method, path, body))
                return {}

        client = FakeClient()
        slot = next(slot for slot in schedule.SLOTS if slot.name == "regular scrape 07Z")

        schedule.dispatch_slot(
            client=client,
            workflow="box-office-pipeline.yml",
            ref="main",
            slot=slot,
            mode="watchdog",
            dry_run=False,
        )

        self.assertEqual(1, len(client.requests))
        method, path, body = client.requests[0]
        self.assertEqual("POST", method)
        self.assertIn("/dispatches", path)
        self.assertEqual("main", body["ref"])
        self.assertEqual("regular scrape 07Z", body["inputs"]["schedule_slot"])
        self.assertEqual("watchdog", body["inputs"]["schedule_mode"])
        self.assertEqual("scrape", body["inputs"]["phase"])
        self.assertEqual("false", body["inputs"]["snapshots_only"])

    def test_cron_dow_matches_cron_sunday_zero(self):
        self.assertEqual(0, schedule.cron_dow(dt.datetime(2026, 5, 24, tzinfo=dt.timezone.utc)))
        self.assertEqual(3, schedule.cron_dow(dt.datetime(2026, 5, 27, tzinfo=dt.timezone.utc)))

    def test_main_returns_clean_failure_for_github_auth_error(self):
        original_client = schedule.GitHubClient
        original_token = os.environ.get("GITHUB_TOKEN")

        class FakeClient:
            def __init__(self, *, repo, token, api_url=schedule.API):
                self.repo = repo

            def request_json(self, method, path, body=None):
                raise urllib.error.HTTPError(
                    url="https://api.github.test",
                    code=401,
                    msg="Unauthorized",
                    hdrs={},
                    fp=io.BytesIO(b""),
                )

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "dispatch-token-error.marker"
            try:
                os.environ["GITHUB_TOKEN"] = "fake-token"
                schedule.GitHubClient = FakeClient
                result = schedule.main([
                    "--mode",
                    "watchdog",
                    "--repo",
                    "owner/repo",
                    "--now",
                    "2026-05-24T04:00:00Z",
                    "--lookback-minutes",
                    "240",
                    "--fallback-grace-minutes",
                    "30",
                    "--token-error-marker",
                    str(marker),
                ])
            finally:
                schedule.GitHubClient = original_client
                if original_token is None:
                    os.environ.pop("GITHUB_TOKEN", None)
                else:
                    os.environ["GITHUB_TOKEN"] = original_token

            self.assertEqual(1, result)
            # A 401 must now leave a visible marker (was previously silent).
            self.assertTrue(marker.exists())
            self.assertIn("401", marker.read_text())

    def test_successful_dispatch_clears_stale_token_error_marker(self):
        original_client = schedule.GitHubClient
        original_token = os.environ.get("GITHUB_TOKEN")

        class FakeClient:
            def __init__(self, *, repo, token, api_url=schedule.API):
                self.repo = repo

            def request_json(self, method, path, body=None):
                # No prior runs -> not a duplicate; dispatch "succeeds".
                return {"workflow_runs": []}

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "dispatch-token-error.marker"
            marker.write_text("stale token error from a previous run\n")
            try:
                os.environ["GITHUB_TOKEN"] = "fake-token"
                schedule.GitHubClient = FakeClient
                result = schedule.main([
                    "--mode", "watchdog", "--repo", "owner/repo",
                    "--now", "2026-05-24T04:00:00Z",
                    "--lookback-minutes", "240", "--fallback-grace-minutes", "30",
                    "--dry-run",
                    "--token-error-marker", str(marker),
                ])
            finally:
                schedule.GitHubClient = original_client
                if original_token is None:
                    os.environ.pop("GITHUB_TOKEN", None)
                else:
                    os.environ["GITHUB_TOKEN"] = original_token

            self.assertEqual(0, result)
            self.assertFalse(marker.exists())  # cleared on a working token


if __name__ == "__main__":
    unittest.main()


class SlotLedgerTests(unittest.TestCase):
    """--reconcile: after-the-fact detection of slots NEITHER layer dispatched.

    Every pre-existing monitor watches runs; a >75-min GitHub cron gap while
    the VPS watchdog is down (both layers share the same 30-min shape) left
    zero trace anywhere. The ledger recomputes expected slots from the same
    SLOTS table the schedulers dispatch from.
    """

    def test_expected_slots_match_cron_days(self):
        # Sat 2026-08-22: the ledger's expectation must be nonzero and every
        # slot's cron_days must actually contain Saturday
        sat = dt.date(2026, 8, 22)
        expected = schedule.expected_slots_for_date(sat)
        self.assertTrue(expected)
        for scheduled_at, slot in expected:
            self.assertIn(schedule.cron_dow(scheduled_at), slot.cron_days)
            self.assertEqual(scheduled_at.date(), sat)

    def test_missing_slot_detected(self):
        sat = dt.date(2026, 8, 22)
        expected = schedule.expected_slots_for_date(sat)
        # runs exist for every slot except the first
        runs = [
            {"display_title": schedule.scheduled_display_title(slot),
             "created_at": scheduled_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
            for scheduled_at, slot in expected[1:]
        ]
        gone = schedule.missing_slots(expected, runs)
        self.assertEqual([expected[0][1].name], [s.name for _, s in gone])

    def test_failed_run_still_counts_as_dispatched(self):
        # the ledger asks "did any layer fire?", not "did it succeed?" —
        # failures are the retry system's and circuit breaker's domain
        sat = dt.date(2026, 8, 22)
        expected = schedule.expected_slots_for_date(sat)
        runs = [
            {"display_title": schedule.scheduled_display_title(slot),
             "created_at": scheduled_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "status": "completed", "conclusion": "failure"}
            for scheduled_at, slot in expected
        ]
        self.assertEqual([], schedule.missing_slots(expected, runs))

    def test_dispatched_but_never_succeeded_is_reported(self):
        # 2026-11-11: three failed attempts at the 14:30Z snapshot read as
        # "64 dispatched, 0 missing".
        sat = dt.date(2026, 8, 22)
        expected = schedule.expected_slots_for_date(sat)[:4]
        stamp = lambda t, m=0: (t + dt.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (t0, s0), (t1, s1), (t2, s2), (t3, s3) = expected
        runs = [
            # slot 0: failed three times
            *[{"display_title": schedule.scheduled_display_title(s0), "created_at": stamp(t0, m),
               "status": "completed", "conclusion": "failure"} for m in (3, 50, 100)],
            # slot 1: failed, then a retry succeeded
            {"display_title": schedule.scheduled_display_title(s1), "created_at": stamp(t1, 3),
             "status": "completed", "conclusion": "failure"},
            {"display_title": schedule.scheduled_display_title(s1), "created_at": stamp(t1, 20),
             "status": "completed", "conclusion": "success"},
            # slot 2: cancelled, with a retry still running
            {"display_title": schedule.scheduled_display_title(s2), "created_at": stamp(t2, 3),
             "status": "completed", "conclusion": "cancelled"},
            {"display_title": schedule.scheduled_display_title(s2), "created_at": stamp(t2, 30),
             "status": "in_progress", "conclusion": None},
            # slot 3: never dispatched -> "missing", not "never succeeded"
        ]
        lost = schedule.never_succeeded_slots(expected, runs)
        self.assertEqual([s0.name], [slot.name for _, slot, _ in lost])
        self.assertEqual(3, len(lost[0][2]))
        self.assertEqual([s3.name], [slot.name for _, slot in schedule.missing_slots(expected, runs)])

    def test_late_snapshot_retry_inside_its_long_window_counts_as_serviced(self):
        # 2026-11-17: 02:30Z snapshot failed at 02:37Z, retry succeeded at
        # 05:57Z (207 min) -- inside its 360-min retry window, so not lost.
        day = dt.date(2026, 11, 17)
        hits = [(t, s) for t, s in schedule.expected_slots_for_date(day) if s.name == "snapshot 02:30Z"]
        self.assertEqual(1, len(hits))
        t0, s0 = hits[0]
        stamp = lambda m: (t0 + dt.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = schedule.scheduled_display_title(s0)
        runs = [
            {"display_title": title, "created_at": stamp(7), "status": "completed", "conclusion": "failure"},
            {"display_title": title, "created_at": stamp(207), "status": "completed", "conclusion": "success"},
        ]
        self.assertEqual([], schedule.never_succeeded_slots(hits, runs))
        # Without the retry it is still reported.
        self.assertEqual(1, len(schedule.never_succeeded_slots(hits, runs[:1])))

    def test_reconcile_prints_never_succeeded(self):
        sat = dt.date(2026, 8, 22)
        t0, s0 = schedule.expected_slots_for_date(sat)[0]

        class FailClient:
            repo = "o/r"

            def request_json(self, method, path, body=None):
                return {"workflow_runs": [{"display_title": schedule.scheduled_display_title(s0),
                                           "created_at": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                           "status": "completed", "conclusion": "failure"}]}
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(0, schedule.reconcile_date(client=FailClient(), workflow="w.yml", date=sat))
        text = buf.getvalue()
        self.assertIn("1 never succeeded", text)
        self.assertIn(f"slot NEVER SUCCEEDED — {s0.name}", text)

    def test_late_watchdog_dispatch_counts(self):
        sat = dt.date(2026, 8, 22)
        expected = schedule.expected_slots_for_date(sat)
        scheduled_at, slot = expected[0]
        late = scheduled_at + dt.timedelta(minutes=70)   # VPS fallback window
        runs = [{"display_title": slot.title,
                 "created_at": late.strftime("%Y-%m-%dT%H:%M:%SZ")}]
        gone = schedule.missing_slots([(scheduled_at, slot)], runs)
        self.assertEqual([], gone)

    def test_run_outside_grace_does_not_count(self):
        sat = dt.date(2026, 8, 22)
        expected = schedule.expected_slots_for_date(sat)
        scheduled_at, slot = expected[0]
        far = scheduled_at + dt.timedelta(minutes=schedule.RECONCILE_GRACE_MINUTES + 30)
        runs = [{"display_title": schedule.scheduled_display_title(slot),
                 "created_at": far.strftime("%Y-%m-%dT%H:%M:%SZ")}]
        gone = schedule.missing_slots([(scheduled_at, slot)], runs)
        self.assertEqual(1, len(gone))

    def test_reconcile_always_advisory(self):
        # wired into finalize with the watchdog's crash-surfacing shape; the
        # function itself must return 0 even when slots are missing
        class FakeClient:
            repo = "o/r"
            def request_json(self, method, path, body=None):
                return {"workflow_runs": []}
        rc = schedule.reconcile_date(client=FakeClient(),
                                     workflow="wf.yml",
                                     date=dt.date(2026, 8, 22))
        self.assertEqual(0, rc)


class ReconcilePaginationTest(unittest.TestCase):
    """2026-10-18: one page of 100 runs dropped the earliest runs of a busy
    two-day window, so the ledger reported dozens of phantom missing slots."""

    def test_reconcile_reads_every_page(self):
        pages = []

        class PagingClient:
            repo = "o/r"

            def request_json(self, method, path, body=None):
                pages.append(path)
                n = 100 if "page=1&" in path or "page=2&" in path else 7
                return {"workflow_runs": [{"display_title": "x", "created_at": "2026-10-16T00:00:00Z"}] * n}

        schedule.reconcile_date(client=PagingClient(), workflow="w.yml", date=dt.date(2026, 10, 16))
        self.assertEqual(3, len(pages))
