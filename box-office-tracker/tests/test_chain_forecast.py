import math
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chain_forecast as CF  # noqa: E402
import predict as P  # noqa: E402

SHARES = {c: {d: s for d in CF.DAYS} for c, s in (("CNMK", 0.14), ("ALMO", 0.013), ("HARK", 0.016), ("REGL", 0.17))}
RATIOS = {"n": 100, "sat_per_fri": 1.2, "sun_per_sat": 0.75, "fri_per_previews": 2.4}


def cell(dollars_m, showings=200):
    return {"dollars": dollars_m * 1e6, "seats": int(dollars_m * 8e4), "showings": showings, "theatres": 50}


def cells(national_m, chains=("CNMK", "ALMO", "HARK"), skew=1.0):
    """Chain cells that imply `national_m` (times `skew`: the film's chain mix)."""
    return {c: cell(national_m * SHARES[c]["Friday"] * skew) for c in chains}


class WeekendForecastTest(unittest.TestCase):
    def test_nothing_reported_or_counted_is_not_this_modules_stage(self):
        self.assertIsNone(CF.weekend_forecast({}, {}, SHARES, RATIOS))

    def test_previews_only_uses_the_day_shape(self):
        fc = CF.weekend_forecast({"Thursday": 2.0}, {}, SHARES, RATIOS)
        friday = 2.0 * 2.4
        self.assertEqual(fc["stage"], "previews-reported")
        self.assertAlmostEqual(fc["mid_m"], 2.0 + friday + friday * 1.2 + friday * 1.2 * 0.75)

    def test_friday_seats_are_averaged_with_the_previews_read(self):
        fc = CF.weekend_forecast({"Thursday": 2.0}, {"Friday": cells(6.0)}, SHARES, RATIOS)
        self.assertEqual(fc["stage"], "friday-seats")
        # 2026-12-05: Friday's own seat count weighs FRIDAY_SEATS_WEIGHT, each other read 1.
        w = CF.FRIDAY_SEATS_WEIGHT
        self.assertEqual(w, 2.0)
        self.assertAlmostEqual(fc["days"]["Friday"]["value_m"], (6.0 ** w * 4.8) ** (1 / (w + 1)), places=6)
        with mock.patch.object(CF, "FRIDAY_SEATS_WEIGHT", 1.0):
            flat = CF.weekend_forecast({"Thursday": 2.0}, {"Friday": cells(6.0)}, SHARES, RATIOS)
        self.assertAlmostEqual(flat["days"]["Friday"]["value_m"], math.sqrt(6.0 * 4.8), places=6)

    def test_friday_reported_without_a_thursday_row_holds_its_previews(self):
        fc = CF.weekend_forecast({"Friday": 3.8}, {}, SHARES, RATIOS)
        self.assertEqual(fc["days"]["Thursday"], {"value_m": 0.0, "how": "inside Friday"})
        self.assertAlmostEqual(fc["mid_m"], 3.8 * (1 + 1.2 + 1.2 * 0.75))
        self.assertEqual(fc["stage"], "friday-reported")

    def test_saturday_seats_carry_from_the_reported_friday_and_cancel_the_chain_mix(self):
        # The film over-indexes 1.3x at these chains on both days: a raw read
        # of Saturday would say 9.1; the carry says 7.0.
        by_day = {"Friday": cells(5.0, skew=1.3), "Saturday": cells(7.0, skew=1.3)}
        est, note = CF.carried(by_day, SHARES, "Saturday", "Friday", 5.0)
        self.assertAlmostEqual(est, 7.0, places=6)
        self.assertEqual(note, "CNMK+ALMO+HARK")
        fc = CF.weekend_forecast({"Thursday": 1.0, "Friday": 5.0}, by_day, SHARES, RATIOS)
        self.assertEqual(fc["stage"], "saturday-seats")
        w = CF.SATURDAY_CARRY_WEIGHT
        self.assertAlmostEqual(fc["days"]["Saturday"]["value_m"], 7.0 ** w * (5.0 * 1.2) ** (1 - w), places=6)

    def test_a_lane_gap_on_the_reference_day_drops_the_carry(self):
        # 2026-11-06: Friday's reads were lost, so Friday counted 30% of its
        # reported gross and the carry tripled Saturday (The Cat in the Hat +73%).
        by_day = {"Friday": cells(5.0, skew=0.3), "Saturday": cells(7.0)}
        est, note = CF.carried(by_day, SHARES, "Saturday", "Friday", 5.0)
        self.assertIsNone(est)
        self.assertIn("lane gap", note)
        fc = CF.weekend_forecast({"Thursday": 1.0, "Friday": 5.0}, by_day, SHARES, RATIOS)
        self.assertEqual(fc["stage"], "friday-reported")
        self.assertAlmostEqual(fc["days"]["Saturday"]["value_m"], 6.0)

    @staticmethod
    def _partly_read(day_cells, keep):
        """The same day with only `keep` of Cinemark's theatres counted (failed census slices)."""
        out = {c: dict(v) for c, v in day_cells.items()}
        for k in ("dollars", "seats", "showings", "theatres"):
            out["CNMK"][k] = out["CNMK"][k] * keep
        return out

    def test_a_count_missing_some_theatres_on_either_day_still_carries_without_bias(self):
        # 2026-12-05: totals were compared. Two failed slices of 24 on the
        # later day threw the count away; the same gap on the EARLIER day
        # passed and read the later day high by the missing share.
        full = {"Friday": cells(5.0), "Saturday": cells(7.0)}
        for keep in (0.92, 0.8, 0.62):
            for day in ("Friday", "Saturday"):
                by_day = dict(full, **{day: self._partly_read(full[day], keep)})
                est, note = CF.carried(by_day, SHARES, "Saturday", "Friday", 5.0)
                self.assertAlmostEqual(est, 7.0, places=6, msg=f"{day} at {keep}")
                self.assertIn("CNMK partly read", note)
                fc = CF.weekend_forecast({"Thursday": 1.0, "Friday": 5.0}, by_day, SHARES, RATIOS)
                self.assertEqual(fc["stage"], "saturday-seats", msg=f"{day} at {keep}")
        with mock.patch.object(CF, "CARRY_PER_THEATRE", False):          # the old comparison of totals
            late = dict(full, Saturday=self._partly_read(full["Saturday"], 0.92))
            est, note = CF.carried(late, SHARES, "Saturday", "Friday", 5.0)
            self.assertNotIn("CNMK", note)                                # Cinemark's day refused
            early = dict(full, Friday=self._partly_read(full["Friday"], 0.8))
            self.assertGreater(CF.carried(early, SHARES, "Saturday", "Friday", 5.0)[0], 7.0 * 1.1)   # read high

    def test_cells_scaled_to_their_listed_showings_carry_as_they_are(self):
        # chain_census.scale_to_listed already made the two days comparable:
        # no per-theatre scaling on top, only enough of each day read.
        def listed(day_cells, counted_share, theatres=50):
            out = {c: dict(v) for c, v in day_cells.items()}
            out["CNMK"].update(listed=1000, showings=int(1000 * counted_share), theatres=theatres)
            return out
        by_day = {"Friday": listed(cells(5.0), 0.80), "Saturday": listed(cells(7.0), 0.97)}
        est, note = CF.carried(by_day, SHARES, "Saturday", "Friday", 5.0)
        self.assertAlmostEqual(est, 7.0, places=6)
        self.assertEqual(note, "CNMK+ALMO+HARK")
        short = {"Friday": listed(cells(5.0), 0.80, theatres=40), "Saturday": listed(cells(7.0), 0.97)}
        self.assertAlmostEqual(CF.carried(short, SHARES, "Saturday", "Friday", 5.0)[0], 7.0, places=6)   # fewer theatres: already in the scaling
        thin = {"Friday": listed(cells(5.0), 0.55), "Saturday": listed(cells(7.0), 0.97)}
        self.assertNotIn("CNMK", CF.carried(thin, SHARES, "Saturday", "Friday", 5.0)[1])                 # under MIN_CARRY_COVERAGE
        kept = CF.complete_cells({"Friday": listed(cells(5.0), 0.9), "Saturday": listed(cells(7.0), 0.9, theatres=30)})
        self.assertIn("CNMK", kept["Saturday"])                                                          # no theatre test on a scaled cell

    def test_too_little_of_a_day_or_a_day_read_only_through_its_matinees_is_refused(self):
        full = {"Friday": cells(5.0), "Saturday": cells(7.0)}
        thin = dict(full, Saturday=self._partly_read(full["Saturday"], 0.5))        # below MIN_CARRY_COVERAGE
        self.assertNotIn("CNMK", CF.carried(thin, SHARES, "Saturday", "Friday", 5.0)[1])
        matinees = {c: dict(v) for c, v in full["Saturday"].items()}
        matinees["CNMK"]["showings"] = int(matinees["CNMK"]["showings"] * 0.5)      # every theatre, half its showings
        matinees["CNMK"]["dollars"] *= 0.4
        est, note = CF.carried(dict(full, Saturday=matinees), SHARES, "Saturday", "Friday", 5.0)
        self.assertNotIn("CNMK", note)
        self.assertEqual(0.6, CF.MIN_CARRY_COVERAGE)

    def test_sunday_seats_carry_from_the_reported_saturday(self):
        by_day = {"Saturday": cells(6.0, skew=0.8), "Sunday": cells(4.2, skew=0.8)}
        fc = CF.weekend_forecast({"Thursday": 1.0, "Friday": 5.0, "Saturday": 6.0}, by_day, SHARES, RATIOS)
        self.assertEqual(fc["stage"], "sunday-seats")
        self.assertAlmostEqual(fc["mid_m"], 1.0 + 5.0 + 6.0 + 4.2, places=6)
        self.assertGreaterEqual(fc["low_m"], 12.0)          # reported dollars are a floor
        self.assertLessEqual(fc["low_m"], fc["mid_m"])
        self.assertGreaterEqual(fc["high_m"], fc["mid_m"])

    def test_two_small_chains_cannot_stand_for_the_country(self):
        fc = CF.weekend_forecast({}, {"Thursday": cells(1.0, chains=("ALMO", "HARK")),
                                      "Friday": cells(3.0, chains=("ALMO", "HARK"))}, SHARES, RATIOS)
        self.assertIsNone(fc)

    def test_amc_is_never_in_the_pool(self):
        self.assertNotIn("AMC", CF.POOL)
        by_day = {"Friday": dict(cells(6.0), AMC=cell(50.0))}
        value, chains = CF.pooled(by_day["Friday"], "Friday", dict(SHARES, AMC={d: 0.24 for d in CF.DAYS}))
        self.assertAlmostEqual(value, 6.0, places=6)
        self.assertNotIn("AMC", chains)


class ShapeRatiosTest(unittest.TestCase):
    LIB = ([("0000-2024", 2.0, 5.0, 6.0, 4.5, "broad_adult")] * 30
           + [("0000-2025", 4.0, 6.0, 6.0, 4.2, "fan_driven")] * 10
           + [("2026-12-25", 1.0, 9.0, 9.0, 9.0, "broad_adult")])

    def test_only_earlier_openings_are_used(self):
        r = CF.shape_ratios("2026-11-27", self.LIB)
        self.assertEqual(r["n"], 40)
        self.assertAlmostEqual(r["sat_per_fri"], 1.2)

    def test_an_audience_group_pulls_its_ratio_toward_its_own_median(self):
        base = CF.shape_ratios("2026-11-27", self.LIB)
        fan = CF.shape_ratios("2026-11-27", self.LIB, "fan_driven")
        self.assertEqual(fan["group"], "fan_driven")
        self.assertLess(fan["fri_per_previews"], base["fri_per_previews"])     # front-loaded
        self.assertGreater(fan["fri_per_previews"], 1.5)                        # shrunk, not replaced
        self.assertEqual(CF.shape_ratios("2026-11-27", self.LIB, "young_male")["group"], "")

    def test_too_small_a_library_gives_no_forecast(self):
        self.assertIsNone(CF.shape_ratios("2026-11-27", self.LIB[:5]))

    def test_season_of_follows_the_school_calendar(self):
        self.assertEqual(["school", "summer", "summer", "school", "holiday", "holiday", "school", ""],
                         [CF.season_of(d) for d in ("2026-10-09", "2026-05-22", "2026-08-14", "2026-08-21",
                                                    "2026-11-27", "2026-12-18", "2026-12-04", "")])

    # Family films: Saturday 1.5x Friday with school in, 1.1x in summer.
    SEASON_LIB = ([("0000-2024", 2.0, 5.0, 6.0, 4.5, "broad_adult", "2024-03-01")] * 30
                  + [("0000-2024", 1.0, 4.0, 6.0, 4.2, "broad_family", "2024-10-04")] * 10
                  + [("0000-2025", 1.0, 5.0, 5.5, 4.4, "broad_family", "2025-07-04")] * 10
                  + [("0000-2025", 1.0, 5.0, 5.5, 4.4, "broad_family", "")] * 3)

    def test_a_group_with_enough_openings_in_the_season_gets_season_ratios(self):
        fall = CF.shape_ratios("2026-10-09", self.SEASON_LIB, "broad_family")
        summer = CF.shape_ratios("2026-07-10", self.SEASON_LIB, "broad_family")
        self.assertEqual((fall["season"]["group"], fall["season"]["group_n"]), ("broad_family, school season", 10))
        self.assertGreater(fall["season"]["sat_per_fri"], fall["sat_per_fri"])
        self.assertLess(summer["season"]["sat_per_fri"], fall["season"]["sat_per_fri"])
        self.assertEqual(fall["sat_per_fri"], summer["sat_per_fri"])            # the all-year ratio is untouched
        self.assertEqual(fall["fri_per_previews"], summer["fri_per_previews"])  # Friday / previews has no season split
        # too few in the season, a library without dates, or the switch off: no season ratios
        self.assertNotIn("season", CF.shape_ratios("2026-12-18", self.SEASON_LIB, "broad_family"))
        self.assertNotIn("season", CF.shape_ratios("2026-11-27", self.LIB, "broad_adult"))
        with mock.patch.object(CF, "SEASON_GROUPS", False):
            self.assertNotIn("season", CF.shape_ratios("2026-10-09", self.SEASON_LIB, "broad_family"))

    def test_season_ratios_apply_only_once_friday_is_reported(self):
        ratios = CF.shape_ratios("2026-10-09", self.SEASON_LIB, "broad_family")
        after = CF.weekend_forecast({"Thursday": 1.0, "Friday": 4.0}, {}, {}, ratios)
        self.assertAlmostEqual(after["days"]["Saturday"]["value_m"], 4.0 * ratios["season"]["sat_per_fri"])
        self.assertAlmostEqual(after["days"]["Sunday"]["value_m"],
                               4.0 * ratios["season"]["sat_per_fri"] * ratios["season"]["sun_per_sat"])
        self.assertEqual((after["shape_group"], after["shape_group_n"]), ("broad_family, school season", 10))
        before = CF.weekend_forecast({"Thursday": 1.0}, {}, {}, ratios)
        friday = before["days"]["Friday"]["value_m"]
        self.assertAlmostEqual(before["days"]["Saturday"]["value_m"], friday * ratios["sat_per_fri"])
        self.assertEqual(before["shape_group"], "broad_family")


class PreviewSizeTest(unittest.TestCase):
    """Big previews are front-loaded: above the knot, Friday / previews falls
    with the previews' size."""
    # 40 ordinary openings at 2.5x; 10 big ones whose ratio is 2.5 x (previews / 5) ^ -0.2
    BIG = [20.0, 30.0, 40.0, 50.0, 60.0] * 2
    LIB = ([("0000-2024", 2.0, 5.0, 6.0, 4.5, "broad_adult")] * 40
           + [("0001-2025", p, p * 2.5 * (p / 5.0) ** -0.2, 1.0, 1.0, "broad_adult") for p in BIG])

    def test_slope_is_fitted_through_the_knot_on_the_big_openings(self):
        slope, n = CF.preview_size_slope(self.LIB)
        self.assertEqual(n, 10)
        self.assertAlmostEqual(slope, -0.2, places=6)
        r = CF.shape_ratios("2026-12-18", self.LIB)
        self.assertAlmostEqual(r["fri_per_previews"], 2.5)
        self.assertEqual(r["preview_size"]["knot_m"], 5.0)
        self.assertAlmostEqual(CF.friday_per_previews(r, 72.0), 2.5 * (72 / 5.0) ** -0.2)

    def test_previews_at_or_below_the_knot_keep_the_group_ratio(self):
        r = CF.shape_ratios("2026-12-18", self.LIB)
        self.assertEqual(CF.friday_per_previews(r, 5.0), 2.5)
        self.assertEqual(CF.friday_per_previews(r, 0.4), 2.5)
        self.assertIsNone(CF.friday_per_previews({}, 10.0))

    def test_too_few_big_openings_or_the_switch_off_change_nothing(self):
        few = self.LIB[:40] + self.LIB[40:44]
        self.assertEqual(CF.preview_size_slope(few), (0.0, 4))
        self.assertNotIn("preview_size", CF.shape_ratios("2026-12-18", few))
        with mock.patch.object(CF, "PREVIEW_SIZE_KNOT_M", 0):
            r = CF.shape_ratios("2026-12-18", self.LIB)
        self.assertNotIn("preview_size", r)
        self.assertEqual(CF.friday_per_previews(r, 72.0), 2.5)

    def test_only_earlier_openings_fit_the_slope(self):
        self.assertNotIn("preview_size", CF.shape_ratios("0001-2024", self.LIB))    # the big ones come later

    def test_the_forecast_uses_the_sized_ratio(self):
        ratios = CF.shape_ratios("2026-12-18", self.LIB)
        f = CF.weekend_forecast({"Thursday": 72.0}, {}, {}, ratios)
        expected = 72.0 * 2.5 * (72 / 5.0) ** -0.2
        self.assertAlmostEqual(f["days"]["Friday"]["value_m"], expected, places=6)
        small = CF.weekend_forecast({"Thursday": 2.0}, {}, {}, ratios)
        self.assertAlmostEqual(small["days"]["Friday"]["value_m"], 5.0, places=6)


class HeadlineGateTest(unittest.TestCase):
    """predict.chain_evidence_forecast: only when AMC was not read."""
    DETAILS_DARK = {"Friday": {"actual_override": True, "expected_theatres": 425, "n_theatres": 2}}
    DETAILS_OK = {"Thursday": {"effective_coverage_ratio": 0.9}, "Friday": {"effective_coverage_ratio": 0.8}}

    def test_played_day_coverage_does_not_fall_because_the_weekend_is_young(self):
        self.assertAlmostEqual(P.amc_played_day_coverage(self.DETAILS_OK), 0.85)
        self.assertLess(P.amc_played_day_coverage(self.DETAILS_DARK), 0.01)
        self.assertIsNone(P.amc_played_day_coverage({}))

    def _call(self, details, mode="outage", data=()):
        fake = {"mid_m": 10.0, "low_m": 9.0, "high_m": 11.0, "stage": "friday-reported", "basis": "b", "library_n": 99}
        pred = {"movie": "X", "weekend_of": "2026-11-20", "daily_details": details}
        with mock.patch.object(P, "CHAIN_FORECAST_MODE", mode), \
                mock.patch.object(P, "_CHAIN_CENSUS_DATA", data), \
                mock.patch.object(CF, "for_movie", return_value=fake) as call:
            return P.chain_evidence_forecast(pred, {}, {"Friday": 3.8}), call, pred

    def test_amc_not_read_marks_the_forecast_as_an_outage(self):
        self.assertTrue(P.amc_not_read(self.DETAILS_DARK))
        self.assertFalse(P.amc_not_read(self.DETAILS_OK))
        self.assertFalse(P.amc_not_read({}))            # before release: nothing played, nothing to judge

    def test_engages_when_amc_is_dark(self):
        out, call, pred = self._call(self.DETAILS_DARK, data={})
        self.assertEqual(out["mid_m"], 10.0)
        self.assertEqual(pred["chain_forecast"]["stage"], "friday-reported")
        self.assertEqual(call.call_args.args[2], {"Friday": 3.8})

    def test_stays_out_when_amc_was_read(self):
        out, call, _ = self._call(self.DETAILS_OK, data={})
        self.assertIsNone(out)
        call.assert_not_called()

    def test_stays_out_of_replays_that_pass_no_chain_data(self):
        out, call, _ = self._call(self.DETAILS_DARK, data=None)
        self.assertIsNone(out)
        call.assert_not_called()

    def test_switch_off(self):
        self.assertIsNone(self._call(self.DETAILS_DARK, mode="off", data={})[0])
        self.assertIsNotNone(self._call(self.DETAILS_OK, mode="always", data={})[0])


if __name__ == "__main__":
    unittest.main()


class AuditFixesTest(unittest.TestCase):
    """2026-11-28 audit of the first version."""

    def test_a_day_still_in_progress_is_not_a_counted_day(self):
        from datetime import datetime, timezone
        # Saturday 22:30Z: Friday is complete, Saturday holds only its matinees.
        self.assertEqual(CF.last_complete_date(datetime(2026, 12, 5, 22, 30, tzinfo=timezone.utc)), "2026-12-04")
        # Sunday 09:59Z: the last West-coast shows are not read yet; 10:00Z they are.
        self.assertEqual(CF.last_complete_date(datetime(2026, 12, 6, 9, 59, tzinfo=timezone.utc)), "2026-12-04")
        self.assertEqual(CF.last_complete_date(datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)), "2026-12-05")

    def test_for_movie_drops_the_in_progress_day(self):
        from datetime import datetime, timezone
        chain_data = {"Film A": {"2026-12-04": cells(5.0), "2026-12-05": cells(7.0)}}
        with mock.patch.object(CF.CC, "shares_for", return_value=SHARES), \
                mock.patch.object(CF.CC, "regal_pool_ok", return_value=False), \
                mock.patch.object(CF, "shape_ratios", return_value=RATIOS), \
                mock.patch.object(CF, "pace_for_movie", return_value=None):
            live = CF.for_movie("Film A", "2026-12-04", {"Thursday": 1.0, "Friday": 5.0}, chain_data=chain_data,
                                now=datetime(2026, 12, 5, 22, 30, tzinfo=timezone.utc))
            later = CF.for_movie("Film A", "2026-12-04", {"Thursday": 1.0, "Friday": 5.0}, chain_data=chain_data,
                                 now=datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc))
        self.assertEqual(live["stage"], "friday-reported")
        self.assertAlmostEqual(live["days"]["Saturday"]["value_m"], 6.0)
        self.assertEqual(later["stage"], "saturday-seats")

    def test_a_carry_needs_most_of_the_days_showings(self):
        by_day = {"Friday": cells(5.0), "Saturday": {c: dict(v, showings=100) for c, v in cells(7.0).items()}}
        est, note = CF.carried(by_day, SHARES, "Saturday", "Friday", 5.0)        # 100 of 200 showings read
        self.assertIsNone(est)

    def test_a_carry_needs_nearly_all_of_the_days_theatres(self):
        # One Cinemark shard still out: 46 of 50 theatres, showings barely down.
        short = {c: dict(v, theatres=46, showings=195) if c == "CNMK" else v for c, v in cells(7.0).items()}
        with mock.patch.object(CF, "CARRY_PER_THEATRE", False):          # the rule until 2026-12-05
            est, note = CF.carried({"Friday": cells(5.0), "Saturday": short}, SHARES, "Saturday", "Friday", 5.0)
        self.assertIsNone(est)              # Alamo + Harkins alone are under the pooled-share floor
        # Per theatre, the same shard-short day carries: 46 of 50 theatres hold 46/50 of the dollars.
        short = {c: dict(v, theatres=46, showings=184, dollars=v["dollars"] * 46 / 50) if c == "CNMK" else v
                 for c, v in cells(7.0).items()}
        est, note = CF.carried({"Friday": cells(5.0), "Saturday": short}, SHARES, "Saturday", "Friday", 5.0)
        self.assertAlmostEqual(est, 7.0, places=6)
        full = {c: dict(v, theatres=49) for c, v in cells(7.0).items()}
        est, note = CF.carried({"Friday": cells(5.0), "Saturday": full}, SHARES, "Saturday", "Friday", 5.0)
        self.assertAlmostEqual(est, 7.0, places=6)

    def test_pace_read_joins_the_friday_average_only_with_reported_previews(self):
        pace = {"friday_m": 3.0, "chains": "CNMK+HARK"}
        fc = CF.weekend_forecast({"Thursday": 2.0}, {}, SHARES, RATIOS, pace_friday=pace)
        self.assertAlmostEqual(fc["days"]["Friday"]["value_m"], math.sqrt(4.8 * 3.0), places=6)
        self.assertIn("pre-sales pace CNMK+HARK", fc["days"]["Friday"]["how"])
        with_seats = CF.weekend_forecast({"Thursday": 2.0}, {"Friday": cells(6.0)}, SHARES, RATIOS, pace_friday=pace)
        w = CF.FRIDAY_SEATS_WEIGHT            # the seat count against two other reads
        self.assertAlmostEqual(with_seats["days"]["Friday"]["value_m"], (6.0 ** w * 4.8 * 3.0) ** (1 / (w + 2)), places=6)
        reported = CF.weekend_forecast({"Thursday": 2.0, "Friday": 5.0}, {}, SHARES, RATIOS, pace_friday=pace)
        self.assertEqual(reported["days"]["Friday"]["value_m"], 5.0)

    def test_sunday_pace_is_weighed_into_a_day_shape_sunday_only(self):
        pace = {"multiple": 0.9, "chains": "CNMK+HARK"}
        rep = {"Thursday": 2.0, "Friday": 5.0, "Saturday": 6.0}
        base = CF.weekend_forecast(rep, {}, SHARES, RATIOS)
        fc = CF.weekend_forecast(rep, {}, SHARES, RATIOS, pace_sunday=pace)
        self.assertAlmostEqual(base["days"]["Sunday"]["value_m"], 6.0 * 0.75)
        self.assertAlmostEqual(fc["days"]["Sunday"]["value_m"],
                               6.0 * 0.75 * (0.9 / 0.75) ** CF.SUNDAY_PACE_WEIGHT, places=6)
        self.assertIn("Sunday pre-sales pace CNMK+HARK", fc["days"]["Sunday"]["how"])
        self.assertEqual(fc["stage"], base["stage"])
        # Saturday still an estimate: the read scales that estimate the same way
        est = CF.weekend_forecast({"Thursday": 2.0, "Friday": 5.0}, {}, SHARES, RATIOS, pace_sunday=pace)
        self.assertAlmostEqual(est["days"]["Sunday"]["value_m"],
                               5.0 * 1.2 * 0.75 * (0.9 / 0.75) ** CF.SUNDAY_PACE_WEIGHT, places=6)
        # a far read is held at the clamp, not dropped
        far = CF.weekend_forecast(rep, {}, SHARES, RATIOS, pace_sunday={"multiple": 3.0, "chains": "HARK"})
        self.assertAlmostEqual(far["days"]["Sunday"]["value_m"],
                               6.0 * 0.75 * CF.SUNDAY_PACE_CLAMP[1] ** CF.SUNDAY_PACE_WEIGHT, places=6)
        # a reported Sunday stands; so does a Sunday the chains have counted
        done = CF.weekend_forecast(dict(rep, Sunday=4.0), {}, SHARES, RATIOS, pace_sunday=pace)
        self.assertEqual(done["days"]["Sunday"]["value_m"], 4.0)
        counted = CF.weekend_forecast(rep, {"Saturday": cells(6.0), "Sunday": cells(4.8)}, SHARES, RATIOS,
                                      pace_sunday=pace)
        self.assertAlmostEqual(counted["days"]["Sunday"]["value_m"], 4.8, places=6)
        self.assertNotIn("pre-sales pace", counted["days"]["Sunday"]["how"])
        with mock.patch.object(CF, "SUNDAY_PACE_WEIGHT", 0.0):
            off = CF.weekend_forecast(rep, {}, SHARES, RATIOS, pace_sunday=pace)
        self.assertAlmostEqual(off["days"]["Sunday"]["value_m"], 6.0 * 0.75)

    def test_sunday_pace_lookup_skips_reported_sundays_and_earlier_replays(self):
        with mock.patch("chain_pace.sunday_multiple", return_value={"multiple": 0.8, "chains": "HARK"}) as fn:
            CF._PACE_CACHE.pop("sunday", None)
            self.assertIsNone(CF.sunday_pace_for_movie("X", "2026-11-20", {"Sunday": 3.0}))
            self.assertIsNone(CF.sunday_pace_for_movie("X", "2026-11-20", {}, through_date="2026-11-20"))
            self.assertEqual(fn.call_count, 0)
            got = CF.sunday_pace_for_movie("X", "2026-11-20", {}, through_date="2026-11-21")
            self.assertEqual(got["multiple"], 0.8)
        with mock.patch("chain_pace.sunday_multiple", side_effect=RuntimeError("boom")):
            self.assertIsNone(CF.sunday_pace_for_movie("X", "2026-11-20", {}, through_date="2026-11-21"))
        CF._PACE_CACHE.pop("sunday", None)

    def test_a_pre_friday_opener_never_takes_the_chain_headline(self):
        pred = {"movie": "X", "weekend_of": "2026-11-27", "midweek_opening": {"run": {"opening_date": "2026-11-25"}},
                "daily_details": HeadlineGateTest.DETAILS_DARK}
        with mock.patch.object(P, "_CHAIN_CENSUS_DATA", {}), mock.patch.object(CF, "for_movie") as call:
            self.assertIsNone(P.chain_evidence_forecast(pred, {}, {"Thursday": 7.7}))
        call.assert_not_called()
