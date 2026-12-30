import csv
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cinemark_collect as cc  # noqa: E402


class CinemarkCollectTest(unittest.TestCase):
    def test_selftest_passes(self):
        # The module's offline selftest covers href parsing, slug matching,
        # sitemap URL parsing, showtime selection, and row schema.
        cc._selftest()

    # ── Listed-name fallback (2026-12-21) ────────────────────────────────────
    # Cinemark lists "Jumanji: Open World" at /movies/jumanji-3; the slug match
    # read none of its showings. Snippets are the live page's two encodings.
    LISTED_ESCAPED = (
        '{\\"@id\\":\\"https://www.cinemark.com/movies/dune-part-three#movie\\",'
        '\\"@type\\":\\"Movie\\",\\"name\\":\\"Dune: Part Three\\",\\"duration\\":\\"PT2H30M\\"},'
        '{\\"@id\\":\\"https://www.cinemark.com/movies/jumanji-3#movie\\",\\"@type\\":\\"Movie\\",'
        '\\"name\\":\\"Jumanji: Open World\\",\\"url\\":\\"https://www.cinemark.com/movies/jumanji-3\\"},'
        '{\\"@type\\":\\"ScreeningEvent\\",\\"workPresented\\":{\\"@id\\":'
        '\\"https://www.cinemark.com/movies/jumanji-3#movie\\"}},'
        '{\\"@type\\":\\"ScreeningEvent\\",\\"name\\":\\"Werwulf\\"}')
    LISTED_PLAIN = ('{"@id":"https://www.cinemark.com/movies/jumanji-3#movie",'
                    '"@type":"Movie","name":"Jumanji: Open World"}')

    def _targets(self):
        from fandango_collect import slugify_title
        return {slugify_title(t): t for t in
                ("Jumanji: Open World", "Werwulf", "Dune: Part Three")}

    def test_listed_names_read_both_encodings_of_the_page(self):
        self.assertEqual({"dune-part-three": "Dune: Part Three",
                          "jumanji-3": "Jumanji: Open World"},
                         cc.listed_movie_names(self.LISTED_ESCAPED))
        self.assertEqual({"jumanji-3": "Jumanji: Open World"},
                         cc.listed_movie_names(self.LISTED_PLAIN))
        self.assertEqual({}, cc.listed_movie_names(""))
        self.assertEqual({}, cc.listed_movie_names(None))

    def test_a_showing_reference_never_takes_the_next_entrys_name(self):
        html = ('{"workPresented":{"@id":"https://www.cinemark.com/movies/jumanji-3#movie"}},'
                '{"@type":"ScreeningEvent","name":"Werwulf"}')
        self.assertEqual({}, cc.listed_movie_names(html))

    def test_a_slug_is_adopted_only_when_its_listed_name_is_a_tracked_title(self):
        targets = self._targets()
        self.assertIsNone(cc.match_movie_slug("/movies/jumanji-3", targets))
        added = cc.adopt_listed_slugs(
            {"jumanji-3": "Jumanji: Open World", "jumanji-2": "Jumanji: The Next Level",
             "dune-part-three": "Dune: Part Three"}, targets, "2026-12-25")
        self.assertEqual({"jumanji-3": "Jumanji: Open World"}, added)
        self.assertEqual("Jumanji: Open World",
                         cc.match_movie_slug("/movies/jumanji-3", targets))
        self.assertIsNone(cc.match_movie_slug("/movies/jumanji-2", targets))

    def test_adopted_slug_showings_are_selected(self):
        from datetime import datetime, timezone
        targets = self._targets()
        entries = [{"href": "/TicketSeatMap/?theaterId=1&showtimeId=9&showtime=2026-12-25T19:00:00",
                    "movie_href": "/movies/jumanji-3"}]
        now = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        pick = lambda: cc.select_showtimes(entries, targets, {"2026-12-25"},
                                           "America/Chicago", now, 2, mode="pre")
        self.assertEqual([], pick())
        cc.adopt_listed_slugs(cc.listed_movie_names(self.LISTED_PLAIN), targets)
        self.assertEqual(["Jumanji: Open World"], [p["title"] for p in pick()])

    def test_page_is_read_once_per_unmatched_slug(self):
        class Page:
            reads = 0
            def __init__(self, html): self.html = html
            def content(self):
                Page.reads += 1
                return self.html
        cc._LISTED_TRIES.clear()
        targets = self._targets()
        entries = [{"href": "x", "movie_href": "/movies/jumanji-3"},
                   {"href": "x", "movie_href": "/movies/werwulf"}]
        added = cc.learn_listed_slugs(Page(self.LISTED_PLAIN), entries, targets, "2026-12-25")
        self.assertEqual({"jumanji-3": "Jumanji: Open World"}, added)
        self.assertEqual(1, Page.reads)
        cc.learn_listed_slugs(Page(self.LISTED_PLAIN), entries, targets, "2026-12-25")
        self.assertEqual(1, Page.reads)          # every slug on the page now matches
        # A slug the page never names stops costing a read after the cap.
        other = [{"href": "x", "movie_href": "/movies/some-other-film"}]
        for _ in range(cc.LISTED_NAME_MAX_TRIES + 2):
            cc.learn_listed_slugs(Page(""), other, targets, "2026-12-25")
        self.assertEqual(1 + cc.LISTED_NAME_MAX_TRIES, Page.reads)
        cc._LISTED_TRIES.clear()

    def test_a_shared_franchise_word_is_logged_as_a_near_miss(self):
        import io, contextlib
        cc._NEAR_MISS_SEEN.discard("jumanji-3")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(cc.match_movie_slug("/movies/jumanji-3", self._targets()))
        self.assertIn("near-miss", buf.getvalue())
        self.assertEqual("", cc._lead_word("the-3"))
        self.assertEqual("jumanji", cc._lead_word("the-jumanji-3"))

    def test_schema_is_the_fandango_superset(self):
        from fandango_collect import FANDANGO_PRE_RESERVATION_FIELDS
        self.assertEqual(FANDANGO_PRE_RESERVATION_FIELDS, cc.CINEMARK_FIELDS)

    def test_append_rows_dedupes_and_writes_header_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cinemark.csv"
            os.environ["CINEMARK_OUTPUT"] = str(out)
            try:
                row = {f: "" for f in cc.CINEMARK_FIELDS}
                row.update({"weekend_of": "2026-08-28", "movie_title": "X",
                            "theatre_name": "T", "showtime_id": "2026-08-28 19:00",
                            "show_date": "2026-08-28", "snapshot_bucket": "B",
                            "chain": "CNMK", "reserved_seats": "5"})
                w1, d1 = cc.append_rows([row, dict(row)])
                self.assertEqual((1, 1), (w1, d1))
                w2, d2 = cc.append_rows([dict(row)])
                self.assertEqual((0, 1), (w2, d2))
                rows = list(csv.DictReader(open(out)))
                self.assertEqual(1, len(rows))
                self.assertEqual("CNMK", rows[0]["chain"])
            finally:
                os.environ.pop("CINEMARK_OUTPUT", None)

    def test_scheduler_slots_implement_the_three_read_design(self):
        # Deliberately ENABLED 2026-08-31 after scale (zero blocks, run
        # 33426873143) and upcoming-day (run 33430418143) validation.
        # Structure pinned: pre passes EVERY day; post census only on UTC
        # Fri/Sat/Sun/Mon early hours (= Thu-Sun evenings locally); before
        # Thursday, pre-reservation only.
        import importlib.util
        sched_path = (Path(__file__).resolve().parents[1] /
                      "scripts" / "schedule_box_office_pipeline.py")
        spec = importlib.util.spec_from_file_location("sched_cin_test", sched_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        cin = [s for s in mod.SLOTS if s.inputs.get("phase") == "scrape-cinemark"]
        n, n_post = mod.CINEMARK_PRE_SLICES, mod.CINEMARK_POST_SLICES
        day = [s for s in cin if s.inputs.get("cinemark_mode") == "post-day"]
        self.assertEqual(3 * n + n_post + len(day), len(cin))
        pre = [s for s in cin if s.inputs.get("cinemark_mode") not in ("post", "post-day")]
        post = [s for s in cin if s.inputs.get("cinemark_mode") == "post"]
        self.assertEqual(3 * n, len(pre))
        self.assertEqual(n_post, len(post))
        for s in pre:
            self.assertEqual(frozenset(range(7)), s.cron_days, s.name)
        for s in post:
            self.assertEqual(frozenset({0, 1, 5, 6}), s.cron_days, s.name)
        # 2026-09-26: every slice at every daily time = each theatre read 3x
        # a day; slices run in parallel (own concurrency queue per slot).
        for h in (9, 14, 19):
            at = [s for s in pre if s.hour == h]
            self.assertEqual({(str(i), str(n)) for i in range(n)},
                             {(s.inputs["cinemark_shard"], s.inputs["cinemark_num_shards"]) for s in at})
        self.assertEqual(len(pre), len({s.name for s in pre}))       # distinct slot names = distinct queues
        # post census: parallel slices, every showing (2026-09-27)
        self.assertEqual({(str(i), str(n_post)) for i in range(n_post)},
                         {(s.inputs["cinemark_shard"], s.inputs["cinemark_num_shards"]) for s in post})
        # 24 slices since 2026-12-05, all started inside the 06:20-06:53Z
        # window the 12 used, at most 2 per 3-minute step, one queue each.
        self.assertEqual(24, n_post)
        self.assertEqual(n_post, len({s.name for s in post}))
        starts = [(s.hour, s.minute) for s in sorted(post, key=lambda s: int(s.inputs["cinemark_shard"]))]
        self.assertEqual((6, 20), starts[0])
        self.assertEqual((6, 53), starts[-1])
        self.assertEqual(starts, sorted(starts))
        self.assertLessEqual(max(starts.count(t) for t in set(starts)), 2)

    def test_the_day_pass_runs_saturday_and_sunday_evenings_in_the_nightly_slices(self):
        # 2026-12-13 (owner sign-off): on a Saturday evening the forecast had
        # no Cinemark count of Saturday until the next morning. UTC Sunday /
        # Monday 02:20Z = Saturday / Sunday 21:20 ET ... 18:20 PT.
        import importlib.util
        sched_path = (Path(__file__).resolve().parents[1] /
                      "scripts" / "schedule_box_office_pipeline.py")
        spec = importlib.util.spec_from_file_location("sched_cin_day_test", sched_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        day = [s for s in mod.SLOTS if s.inputs.get("cinemark_mode") == "post-day"]
        n = mod.CINEMARK_POST_SLICES
        self.assertEqual(n, len(day))
        self.assertEqual({f"cinemark day 02:20Z s{i}" for i in range(n)}, {s.name for s in day})
        self.assertEqual({"scrape-cinemark"}, {s.inputs["phase"] for s in day})
        self.assertEqual({(str(i), str(n)) for i in range(n)},
                         {(s.inputs["cinemark_shard"], s.inputs["cinemark_num_shards"]) for s in day})
        for s in day:
            self.assertEqual(frozenset({0, 1}), s.cron_days, s.name)
        starts = [(s.hour, s.minute) for s in sorted(day, key=lambda s: int(s.inputs["cinemark_shard"]))]
        self.assertEqual((2, 20), starts[0])
        self.assertEqual((2, 53), starts[-1])
        self.assertLessEqual(max(starts.count(t) for t in set(starts)), 2)
        # It is over well before the nightly census starts: a slice has 90
        # minutes and the general lookback re-runs a failed one once.
        self.assertFalse(any(name.startswith("cinemark day") for name in mod.SLOT_MIN_LOOKBACK_MINUTES))
        # The nightly census is untouched.
        self.assertEqual((6, 20), mod.cinemark_post_start(0))

    def test_the_day_pass_leaves_shows_under_an_hour_old_to_the_nightly_pass(self):
        from datetime import datetime, timezone
        from unittest import mock
        links = [{"weekend_of": "2026-12-11", "theatre_name": "A", "theatre_city": "X", "timezone": "America/Chicago",
                  "movie_title": "P", "sdate": f"2026-12-12 {hm}", "href": f"https://c/A/{hm}"}
                 for hm in ("13:00", "16:30", "19:20", "19:50", "20:15", "22:30")]
        now = datetime(2026, 12, 13, 2, 20, tzinfo=timezone.utc)             # Saturday 20:20 CT
        self.assertEqual(0, cc.CINEMARK_POST_MIN_AFTER_MIN)                  # the nightly default
        self.assertFalse(cc.CINEMARK_DAY_PASS)
        night_style = cc.post_candidates(links, "2026-12-11", {"P"}, now)
        self.assertEqual(["13:00", "16:30", "19:20", "19:50", "20:15"], [g["pick"]["sdate"][11:] for g in night_style])
        day = cc.post_candidates(links, "2026-12-11", {"P"}, now, min_after=60)
        self.assertEqual(["13:00", "16:30", "19:20"], [g["pick"]["sdate"][11:] for g in day])   # 19:20 = exactly an hour
        # What the day pass counted is not read again; the night reads the rest.
        counted = [{"weekend_of": "2026-12-11", "row_kind": "post-show-census", "amc_seat_map_url": g["pick"]["href"]}
                   for g in day]
        night = datetime(2026, 12, 13, 6, 20, tzinfo=timezone.utc)
        already = cc.post_read_urls(counted, "2026-12-11")
        rest = [g for g in cc.post_candidates(links, "2026-12-11", {"P"}, night)
                if cc._absolute(g["pick"]["href"]) not in already]
        self.assertEqual(["19:50", "20:15", "22:30"], [g["pick"]["sdate"][11:] for g in rest])
        # The listing harvest obeys the same minimum.
        entries = [{"href": f"/TicketSeatMap/?TheaterId=1&ShowtimeId={i}&Showtime=2026-12-12T{hm}:00",
                    "movie_href": "/movies/p"} for i, hm in enumerate(("19:00", "20:00"))]
        with mock.patch.object(cc, "CINEMARK_POST_MIN_AFTER_MIN", 60):
            picks = cc.select_showtimes(entries, {"p": "P"}, {"2026-12-12"}, "America/Chicago", now, cap=5, mode="post")
        self.assertEqual(["0"], [p["showtime_id"] for p in picks])

    def test_post_slice_start_rolls_over_the_hour(self):
        import importlib.util
        from unittest import mock
        sched_path = (Path(__file__).resolve().parents[1] /
                      "scripts" / "schedule_box_office_pipeline.py")
        spec = importlib.util.spec_from_file_location("sched_cin_start_test", sched_path)
        sched = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = sched
        spec.loader.exec_module(sched)
        with mock.patch.object(sched, "CINEMARK_POST_SLICES_PER_STEP", 1):
            self.assertEqual((6, 59), sched.cinemark_post_start(13))
            self.assertEqual((7, 2), sched.cinemark_post_start(14))
            self.assertEqual((7, 29), sched.cinemark_post_start(23))


class PerFilmCapTest(unittest.TestCase):
    def test_cap_is_per_film_and_discovered_is_pre_cap(self):
        # Mutation-proof twin of the fandango test: a GLOBAL cap=1 would
        # return one pick; per-film must return one PER film, and the
        # discovered_showtimes volume signal must be counted before capping.
        from datetime import datetime, timezone
        targets = {"aaa-film": "Aaa Film", "bbb-film": "Bbb Film"}
        now = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
        entries = [
            {"href": "/TicketSeatMap/?TheaterId=1&ShowtimeId=1&Showtime=2026-08-31T14:00:00",
             "movie_href": "/movies/aaa-film"},          # A matinee only
            {"href": "/TicketSeatMap/?TheaterId=1&ShowtimeId=2&Showtime=2026-08-31T19:00:00",
             "movie_href": "/movies/bbb-film"},          # B prime
            {"href": "/TicketSeatMap/?TheaterId=1&ShowtimeId=3&Showtime=2026-08-31T21:30:00",
             "movie_href": "/movies/bbb-film"},          # B late
        ]
        picks = cc.select_showtimes(entries, targets, {"2026-08-31"},
                                    "America/Chicago", now, cap=1)
        self.assertEqual({"Aaa Film", "Bbb Film"}, {p["title"] for p in picks})
        self.assertEqual(2, len(picks))
        self.assertEqual("2", picks[0]["showtime_id"])       # prime-first order kept
        by_title = {p["title"]: p["discovered"] for p in picks}
        self.assertEqual({"Aaa Film": 1, "Bbb Film": 2}, by_title)  # pre-cap counts


class PerTheatreCapWiringTest(unittest.TestCase):
    def test_scheduled_pre_passes_stay_at_one_showtime_per_film(self):
        # Cap 3 was tried on 2026-09-12 and REVERTED: cinemark.com answers
        # sustained load with its "security verification" interstitial —
        # 305 of 462 picks incomplete, 90 minutes instead of 10, and only
        # 86 of 102 theatres reached. Depth must come from spaced passes.
        yml = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "box-office-pipeline.yml").read_text()
        step = yml.split("- name: Cinemark collect", 1)[1].split("- name:", 1)[0]
        self.assertIn('export CINEMARK_PER_THEATRE_CAP="${CINEMARK_PER_THEATRE_CAP:-1}"', step)
        self.assertEqual(1, cc.CINEMARK_PER_THEATRE_CAP)


class TarpitPolicyTest(unittest.TestCase):
    def test_tarpit_verdict_policy(self):
        # No tarpit -> ok; tarpit with almost nothing -> red (only a RED run
        # gets the scheduler's fresh-IP retries); tarpit after real captures
        # -> warn (a retry would mostly re-walk collected theatres).
        self.assertEqual("ok", cc.tarpit_verdict({}))
        self.assertEqual("ok", cc.tarpit_verdict({"captured": 5}))
        self.assertEqual("red", cc.tarpit_verdict({"tarpit_stop": 1, "captured": 0}))
        self.assertEqual("red", cc.tarpit_verdict({"tarpit_stop": 1, "captured": 19}))
        self.assertEqual("warn", cc.tarpit_verdict({"tarpit_stop": 1, "captured": 20}))


class DispatchInputContractTest(unittest.TestCase):
    def test_every_slot_dispatch_key_is_a_declared_workflow_input(self):
        # HTTP 422 on an unknown input = the slot NEVER runs. This class has
        # been hand-audited repeatedly (new cinemark_shard inputs being the
        # latest); pin it instead.
        import importlib.util
        import re
        root = Path(__file__).resolve().parents[2]
        yml = (root / ".github" / "workflows" / "box-office-pipeline.yml").read_text()
        block = yml.split("workflow_dispatch:", 1)[1].split("\npermissions:", 1)[0]
        declared = set(re.findall(r"^      (\w+):", block, re.M))
        self.assertGreater(len(declared), 15, declared)
        sched_path = (Path(__file__).resolve().parents[1] /
                      "scripts" / "schedule_box_office_pipeline.py")
        spec = importlib.util.spec_from_file_location("sched_422_test", sched_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        allowed = declared | {"schedule_slot", "schedule_mode"}
        for slot in mod.SLOTS:
            unknown = set(slot.inputs) - allowed
            self.assertFalse(unknown, f"{slot.name} sends undeclared inputs {unknown}")


class PostModeAnchorTest(unittest.TestCase):
    def test_post_window_covers_full_show_day(self):
        # 18h window: the Monday/weekend 06:20Z pass must census matinees
        # too, not only evening shows.
        self.assertGreaterEqual(cc.CINEMARK_POST_SHOW_WINDOW_MIN, 1000)

    def test_post_mode_selects_started_shows_newest_first(self):
        from datetime import datetime, timezone
        targets = {"the-dog-stars": "The Dog Stars"}
        now = datetime(2026, 8, 31, 6, 20, tzinfo=timezone.utc)  # Mon 06:20Z
        # Stale matinee deliberately FIRST in DOM order: the expectation below
        # only holds if select_showtimes actually sorts by minutes-started
        # (the original -minutes_until key was a no-op — 0 for every started
        # show — and this test passed vacuously in DOM order).
        entries = [
            {"href": "/TicketSeatMap/?TheaterId=1&ShowtimeId=11&Showtime=2026-08-30T13:00:00",
             "movie_href": "/movies/the-dog-stars"},   # Sun matinee, ~11.5h ago
            {"href": "/TicketSeatMap/?TheaterId=1&ShowtimeId=10&Showtime=2026-08-30T19:30:00",
             "movie_href": "/movies/the-dog-stars"},   # Sun 19:30 CT, started ~5h ago
            {"href": "/TicketSeatMap/?TheaterId=1&ShowtimeId=12&Showtime=2026-08-31T19:00:00",
             "movie_href": "/movies/the-dog-stars"},   # future -> excluded in post
        ]
        picks = cc.select_showtimes(entries, targets, {"2026-08-30", "2026-08-31"},
                                    "America/Chicago", now, cap=5, mode="post")
        self.assertEqual(["10", "11"],
                         [p["showtime_id"] for p in picks])  # newest started first
        self.assertTrue(all(p["post_show"] for p in picks))


class RedesignedLinkFormatTest(unittest.TestCase):
    """cinemark.com redesign (2026-09-23): lower-case query keys plus
    cinemarkMovieId/linkedShowtimeId. The exact-case parser matched zero
    showtimes for three days while every run exited green."""

    def test_new_and_old_formats_parse(self):
        new = ("/TicketSeatMap/?cinemarkMovieId=110292&linkedShowtimeId=645184"
               "&showtime=2026-09-28T10%3A35%3A00&showtimeId=645188&theaterId=207")
        self.assertEqual({"theater_id": "207", "showtime_id": "645188", "sdate": "2026-09-28 10:35"},
                         cc.parse_seatmap_href(new))
        old = "/TicketSeatMap/?TheaterId=207&ShowtimeId=645720&CinemarkMovieId=107537&Showtime=2026-08-31T14:05:00"
        self.assertEqual("645720", cc.parse_seatmap_href(old)["showtime_id"])
        self.assertIsNone(cc.parse_seatmap_href("/movies/primetime?showDate=2026-09-28"))

    def test_new_format_picks_through_select_showtimes(self):
        from datetime import datetime, timezone
        entries = [{"href": "/TicketSeatMap/?cinemarkMovieId=1&showtime=2026-09-28T19%3A00%3A00&showtimeId=9&theaterId=7",
                    "movie_href": "/movies/primetime?showDate=2026-09-28"}]
        picks = cc.select_showtimes(entries, {"primetime": "Primetime"}, {"2026-09-28"}, "America/Chicago",
                                    datetime(2026, 9, 27, 12, 0, tzinfo=timezone.utc), 1)
        self.assertEqual(1, len(picks))
        self.assertEqual("Primetime", picks[0]["title"])


class HarvestVerdictTest(unittest.TestCase):
    def test_zero_matches_over_a_real_walk_is_red(self):
        self.assertEqual("red", cc.harvest_verdict({"visited": 102, "matched": 0}, "pre"))
        self.assertEqual("ok", cc.harvest_verdict({"visited": 102, "matched": 40}, "pre"))
        self.assertEqual("ok", cc.harvest_verdict({"visited": 5, "matched": 0}, "pre"))       # tiny test run
        self.assertEqual("ok", cc.harvest_verdict({"visited": 102, "matched": 0}, "post"))    # post revisits don't match
        self.assertEqual("ok", cc.harvest_verdict({"visited": 60, "matched": 0, "tarpit_stop": 1}, "pre"))  # tarpit policy owns it


class PostCensusDepthTest(unittest.TestCase):
    """2026-09-27: the post-show census re-read only the 1-2 showings per film a
    pre pass loaded; every listed link is now stored and the census re-reads up
    to CINEMARK_POST_PER_FILM showings per theatre-film-day, spread out."""

    def test_spread_pick(self):
        self.assertEqual([1, 3, 5], cc.spread_pick([1, 2, 3, 4, 5], 3))
        self.assertEqual([1, 2], cc.spread_pick([1, 2], 3))
        self.assertEqual([3], cc.spread_pick([1, 2, 3, 4, 5], 1))

    def test_post_candidates_from_links_spread_and_sharded(self):
        from datetime import datetime, timezone
        links = [{"weekend_of": "2026-09-25", "theatre_name": t, "theatre_city": "X", "timezone": "America/Chicago",
                  "movie_title": "Primetime", "sdate": f"2026-09-26 {h}:00", "href": f"https://c/{t}/{h}"}
                 for t in ("A", "B") for h in (12, 14, 16, 18, 20)]
        now = datetime(2026, 9, 27, 3, 30, tzinfo=timezone.utc)          # 22:30 CT, all five started
        got = cc.post_candidates(links, "2026-09-25", {"Primetime"}, now, per_film=3, window_min=1080)
        self.assertEqual(6, len(got))                                        # 3 per theatre
        self.assertEqual(["12:00", "16:00", "20:00"], [g["pick"]["sdate"][11:] for g in got if g["theatre"]["name"] == "A"])
        shard = cc.post_candidates(links, "2026-09-25", {"Primetime"}, now, pool_names={"B"}, per_film=3, window_min=1080)
        self.assertEqual({"B"}, {g["theatre"]["name"] for g in shard})
        self.assertEqual([], cc.post_candidates(links, "2026-09-25", {"Other"}, now))
        # default (2026-09-27): every started showing, no per-film cap
        self.assertEqual(0, cc.CINEMARK_POST_PER_FILM)
        self.assertEqual(10, len(cc.post_candidates(links, "2026-09-25", {"Primetime"}, now, window_min=1080)))

    def test_append_links_dedupes_on_href(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "l.csv")
            row = {"weekend_of": "w", "theatre_name": "A", "theatre_city": "", "timezone": "", "movie_title": "P",
                   "sdate": "s", "show_date": "d", "href": "h1", "seen_at": "t"}
            self.assertEqual(1, cc.append_links([row, dict(row)], path))
            self.assertEqual(0, cc.append_links([row], path))
            self.assertEqual(1, cc.append_links([dict(row, href="h2")], path))


if __name__ == "__main__":
    unittest.main()


class HttpSeatReadTest(unittest.TestCase):
    HTML = ('<h1 class="seats-tickets-title">Heart of the Beast</h1>'
            '<input class="seatBlank seatBlock" info="C,30,3,2"/>'
            '<button available="True" class="seatAvailable seatBlock" id="r1c1" type="button"></button>'
            '<button available="False" class="seatUnavailable seatBlock" id="r1c2" type="button"></button>'
            '<button available="True" class="leftLoveSeatAvailable seatBlock" type="button"></button>')

    def test_parse_counts_seat_buttons_only(self):
        self.assertEqual({"total": 3, "available": 2, "unavailable": 1, "census": None, "title": "Heart of the Beast"},
                         cc.parse_seat_html(self.HTML))

    def test_reader_backs_off_on_throttle_then_reads(self):
        class R:
            def __init__(self, code, text): self.status_code, self.text = code, text
        class S:
            def __init__(self): self.calls = 0
            def get(self, url, timeout=30):
                self.calls += 1
                return R(429, "Just a moment...") if self.calls == 1 else R(200, HttpSeatReadTest.HTML)
        import time as _t
        reader = cc.HttpSeatReader(pace_sec=0, session=S())
        orig = _t.sleep; _t.sleep = lambda s: None
        try:
            reader.next_at = 0
            seats = reader.read("/TicketSeatMap/?x=1")
        finally:
            _t.sleep = orig
        self.assertEqual(3, seats["total"])
        self.assertEqual(1, reader.stats["http_throttled"])
        self.assertEqual(1, reader.stats["http_ok"])


class GoneMapsTest(unittest.TestCase):
    def test_404_returns_immediately_and_old_urls_are_skipped(self):
        class R:
            status_code, text = 404, "Something went wrong"
        class S:
            calls = 0
            def get(self, url, timeout=30):
                S.calls += 1
                return R()
        reader = cc.HttpSeatReader(pace_sec=0, session=S())
        self.assertIsNone(reader.read("/TicketSeatMap/?x=1"))
        self.assertEqual(1, S.calls)                     # no retry, no back-off
        self.assertEqual(1, reader.stats["http_gone"])
        from datetime import datetime, timezone
        rows = [{"weekend_of": "w", "theatre_name": "A", "timezone": "America/Chicago", "movie_title": "P",
                 "sdate": "2026-09-26 19:00", "href": "https://www.cinemark.com/TicketSeatMap/?TheaterId=1&ShowtimeId=2"}]
        self.assertEqual([], cc.post_candidates(rows, "w", {"P"}, datetime(2026, 9, 27, 2, tzinfo=timezone.utc)))


class PerAddressCapTest(unittest.TestCase):
    HTML = HttpSeatReadTest.HTML

    def _reader(self, proxy_url="http://proxy.invalid", mb=1.0):
        class R:
            def __init__(self, code, text): self.status_code, self.text, self.content = code, text, text.encode()
        class Direct:
            def get(self, url, timeout=30): return R(404, "Something went wrong")
        reader = cc.HttpSeatReader(pace_sec=0, session=Direct(), proxy_url=proxy_url, proxy_max_mb=mb)
        reader._proxy_get = lambda url: (setattr(reader, "proxy_bytes", reader.proxy_bytes + 50000)
                                         or R(200, PerAddressCapTest.HTML))
        return reader

    def test_switches_to_proxy_after_a_404_streak(self):
        import time as _t
        orig = _t.sleep; _t.sleep = lambda s: None
        try:
            r = self._reader()
            self.assertIsNone(r.read("/a"))
            self.assertIsNone(r.read("/b"))
            seats = r.read("/c")                 # third 404 -> switch, same map re-read through the proxy
            self.assertEqual(3, seats["total"])
            self.assertTrue(r.via_proxy)
            self.assertEqual(3, r.read("/d")["total"])
            self.assertEqual(2, r.stats["proxy_ok"])
        finally:
            _t.sleep = orig

    def test_no_proxy_or_spent_budget_means_no_switch(self):
        import time as _t
        orig = _t.sleep; _t.sleep = lambda s: None
        try:
            r = self._reader(proxy_url="")
            for h in "abcd":
                self.assertIsNone(r.read("/" + h))
            self.assertFalse(r.via_proxy)
            r2 = self._reader(mb=0.08)               # room for ~1 read
            for h in "abc":
                r2.read("/" + h)
            self.assertEqual(3, r2.read("/d")["total"] if r2.proxy_available() else 3)
            r2.proxy_bytes = r2.proxy_budget
            self.assertIsNone(r2.read("/e"))         # budget spent -> stop, never go direct-unbounded
        finally:
            _t.sleep = orig


class CensusFinishesTest(unittest.TestCase):
    """2026-12-05: 80-83% of listed showings were getting a count. A re-run
    resumes, a late run reaches back to the same day, a failed read is
    classified so it can be tried again, and a slice that leaves too much
    unread fails so the scheduler runs it again."""

    def test_a_late_run_looks_back_to_the_start_of_the_same_day(self):
        from datetime import datetime, timezone
        at = lambda h, m: datetime(2026, 12, 5, h, m, tzinfo=timezone.utc)
        self.assertEqual(1080, cc.post_window_minutes(at(6, 20), base=1080))        # on time
        self.assertEqual(1080 + 33, cc.post_window_minutes(at(6, 53), base=1080))   # the last slice's own start
        self.assertEqual(1080 + 390, cc.post_window_minutes(at(12, 50), base=1080))  # six hours late: same shows
        self.assertEqual(1080, cc.post_window_minutes(at(14, 0), base=1080))        # not a census run any more
        self.assertEqual(1080, cc.post_window_minutes(at(5, 0), base=1080))

    def test_a_rerun_skips_showings_that_already_have_a_count(self):
        from datetime import datetime, timezone
        url = "https://www.cinemark.com/TicketSeatMap/?CinemarkMovieId=1&Showtime=2026-12-04T19:00:00"
        other = url.replace("19:00", "21:30")
        rows = [
            {"weekend_of": "2026-12-04", "theatre_name": "A", "timezone": "America/Chicago", "movie_title": "P",
             "showtime_id": "2026-12-04 19:00", "amc_seat_map_url": url, "row_kind": "cinemark-direct"},
            {"weekend_of": "2026-12-04", "theatre_name": "A", "timezone": "America/Chicago", "movie_title": "P",
             "showtime_id": "2026-12-04 21:30", "amc_seat_map_url": other, "row_kind": "cinemark-direct"},
            {"weekend_of": "2026-12-04", "theatre_name": "A", "timezone": "America/Chicago", "movie_title": "P",
             "showtime_id": "2026-12-04 19:00", "amc_seat_map_url": url, "row_kind": "post-show-census"},
            {"weekend_of": "2026-11-27", "theatre_name": "A", "movie_title": "P", "amc_seat_map_url": other,
             "row_kind": "post-show-census"},                                          # another weekend's count
        ]
        done = cc.post_read_urls(rows, "2026-12-04")
        self.assertEqual({url}, done)
        todo = cc.post_candidates(rows, "2026-12-04", {"P"}, datetime(2026, 12, 5, 6, 20, tzinfo=timezone.utc))
        self.assertEqual(2, len(todo))
        self.assertEqual([other], [cc._absolute(t["pick"]["href"]) for t in todo if cc._absolute(t["pick"]["href"]) not in done])
        self.assertEqual("https://www.cinemark.com/x", cc._absolute("/x"))

    def test_a_slice_with_too_much_unread_fails_and_one_that_is_done_does_not(self):
        v = cc.census_verdict
        self.assertEqual("ok", v({"revisit_candidates": 430, "revisit_unread": 20, "revisit_gone": 15}))
        self.assertEqual("red", v({"revisit_candidates": 430, "revisit_unread": 60, "revisit_gone": 15}))     # deadline / budget stop
        self.assertEqual("red", v({"revisit_candidates": 430, "revisit_unread": 430}))                        # nothing read
        self.assertEqual("ok", v({"revisit_candidates": 30, "revisit_unread": 30}))                           # a handful: not worth a re-run
        self.assertEqual("ok", v({"revisit_candidates": 50, "revisit_unread": 0, "revisit_gone": 50}))         # all off sale
        self.assertEqual("ok", v({"revisit_candidates": 430, "revisit_unread": 400}, mode="pre"))
        self.assertEqual("ok", v({}))
        self.assertEqual(0.10, cc.CENSUS_MAX_UNREAD_SHARE)

    def test_the_reader_says_why_a_read_failed(self):
        import time as _t

        class R:
            def __init__(self, code, text): self.status_code, self.text, self.content, self.headers = code, text, text.encode(), {}

        def reader(direct, proxied=None):
            class S:
                def get(self, url, timeout=30): return direct
            r = cc.HttpSeatReader(pace_sec=0, session=S(), proxy_url="http://proxy.invalid" if proxied else "", proxy_max_mb=1.0)
            if proxied:
                r.via_proxy = True
                r._proxy_get = lambda url: proxied
            return r

        orig = _t.sleep; _t.sleep = lambda s: None
        try:
            ok = reader(R(200, HttpSeatReadTest.HTML)); self.assertEqual(3, ok.read("/a")["total"]); self.assertEqual("ok", ok.last)
            gone = reader(None, proxied=R(404, "x")); self.assertIsNone(gone.read("/a")); self.assertEqual("gone", gone.last)
            cap = reader(R(404, "x")); self.assertIsNone(cap.read("/a")); self.assertEqual("cap", cap.last)      # direct: maybe the address cap
            thr = reader(None, proxied=R(429, "slow down")); self.assertIsNone(thr.read("/a")); self.assertEqual("throttled", thr.last)
            off = reader(None, proxied=R(200, "<title>Showtime Not Found</title>")); self.assertIsNone(off.read("/a"))
            self.assertEqual("not_found", off.last)
            empty = reader(None, proxied=R(200, "<html></html>")); self.assertIsNone(empty.read("/a")); self.assertEqual("empty", empty.last)
            spent = reader(None, proxied=R(200, HttpSeatReadTest.HTML)); spent.proxy_bytes = spent.proxy_budget
            self.assertIsNone(spent.read("/a")); self.assertEqual("budget", spent.last)
        finally:
            _t.sleep = orig
        self.assertEqual(("gone", "not_found"), cc.CENSUS_FINAL)       # nothing a later read can change


class HttpErrorStreakTest(unittest.TestCase):
    """2026-09-28: census slice s0 burned its deadline on 125 unlogged HTTP
    errors; a direct-path error streak now flips to the proxy and errors log
    their kind."""

    def test_direct_error_streak_switches_to_proxy_and_counts_kinds(self):
        class Boom:
            def get(self, url, timeout=None):
                raise ConnectionError("boom")
        html = ('<button available="True" class="a seatBlock"></button>'
                '<button available="False" class="a seatBlock"></button>')

        class R:
            status_code = 200; text = html; content = html.encode(); headers = {}
        r = cc.HttpSeatReader(pace_sec=0, session=Boom(), proxy_url="http://proxy.invalid")
        r._proxy_get = lambda url: R()
        for _ in range(cc.CINEMARK_ERROR_STREAK - 1):
            self.assertIsNone(r.read("/TicketSeatMap/?x=1"))
        self.assertFalse(r.via_proxy)
        seats = r.read("/TicketSeatMap/?x=1")          # streak reached -> proxy -> read succeeds
        self.assertTrue(r.via_proxy)
        self.assertEqual(2, seats["total"])
        self.assertEqual({"ConnectionError": cc.CINEMARK_ERROR_STREAK}, r.error_kinds)
        self.assertEqual(cc.CINEMARK_ERROR_STREAK, r.stats["http_error"])


class ThrottleStreakTest(unittest.TestCase):
    """2026-10-01: pre passes spent their 90-min deadline on 35 s throttle
    backoffs and never reached the proxy; a direct throttle streak now flips."""

    def test_direct_throttle_streak_switches_to_proxy(self):
        html = ('<button available="True" class="a seatBlock"></button>'
                '<button available="False" class="a seatBlock"></button>')

        class Throttled:
            status_code = 429; text = "Just a moment"; content = b""; headers = {}

        class Sess:
            def get(self, url, timeout=None): return Throttled()

        class R:
            status_code = 200; text = html; content = html.encode(); headers = {}
        r = cc.HttpSeatReader(pace_sec=0, session=Sess(), proxy_url="http://proxy.invalid")
        r._proxy_get = lambda url: R()
        import time as _t
        waits = []
        orig = _t.sleep
        _t.sleep = lambda s: waits.append(s)
        try:
            seats = None
            for _ in range(3):                      # a read makes 2 attempts; the streak spans reads
                seats = r.read("/TicketSeatMap/?x=1")
                if seats:
                    break
        finally:
            _t.sleep = orig
        self.assertTrue(r.via_proxy)
        self.assertEqual(2, seats["total"])
        self.assertLess(sum(waits), 90)           # not 35 s per throttle for the whole slice
        self.assertGreaterEqual(r.stats["http_throttled"], cc.CINEMARK_THROTTLE_STREAK)


def test_empty_page_diagnostic_names_what_was_served():
    import cinemark_collect as cc
    line = cc.empty_page_diagnostic(
        "nv-las-vegas/x", 200, "  Just a moment...  ",
        "Checking   your\nbrowser " + "x" * 500, limit=40)
    assert "nv-las-vegas/x" in line and "status=200" in line
    assert "'Just a moment...'" in line
    assert "Checking your browser" in line  # whitespace collapsed
    assert len(line) < 200
