"""Phase C — chain census: completeness, LOO shares, pooling, blend (2026-10-27)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import chain_census as CC  # noqa: E402

W = "2026-10-23"


def cell(seats, dollars, showings, theatres=100):
    return {"seats": seats, "dollars": dollars, "showings": showings, "theatres": theatres}


class CompletenessTest(unittest.TestCase):
    def test_regime_and_theatre_rules(self):
        by_date = {
            "2026-10-22": {"AMC": cell(1000, 13000, 200, 400), "CNMK": cell(500, 6500, 300)},
            "2026-10-23": {"AMC": cell(100, 1300, 60, 40)},                       # 10% of theatres: partial
        }
        CC.mark_complete(by_date)
        self.assertTrue(by_date["2026-10-22"]["AMC"]["complete"])
        self.assertTrue(by_date["2026-10-22"]["CNMK"]["complete"])
        self.assertFalse(by_date["2026-10-23"]["AMC"]["complete"])
        early = {"2026-10-09": {"AMC": cell(1000, 1, 200, 400), "CNMK": cell(1, 1, 100)},   # Friday before 10-15
                 "2026-09-26": {"CNMK": cell(1, 1, 100)}}                                   # before the census
        CC.mark_complete(early)
        self.assertFalse(early["2026-10-09"]["AMC"]["complete"])
        self.assertTrue(early["2026-10-09"]["CNMK"]["complete"])
        self.assertFalse(early["2026-09-26"]["CNMK"]["complete"])
        self.assertFalse(CC.present("AMC", by_date["2026-10-23"]["AMC"]))
        self.assertFalse(CC.present("CNMK", cell(10, 1, 20)))      # too few showings


class ScaledToListedTest(unittest.TestCase):
    """2026-12-05: Cinemark's census counted 77-94% of the listed showings
    depending on the month, about 97% from 12-06. The cell is scaled to the
    listed showings so the count means the same thing every night."""

    def test_dollars_and_seats_scale_by_listed_over_counted(self):
        c = CC.scale_to_listed(cell(8000, 100000.0, 800), 1000)
        self.assertEqual((c["listed"], c["showings"], c["seats"]), (1000, 800, 10000))
        self.assertAlmostEqual(c["dollars"], 125000.0)
        self.assertAlmostEqual(c["counted_dollars"], 100000.0)
        full = CC.scale_to_listed(cell(8000, 100000.0, 1000), 1000)          # everything read: nothing to scale
        self.assertEqual((full["dollars"], full["seats"]), (100000.0, 8000))
        more = CC.scale_to_listed(cell(8000, 100000.0, 1010), 1000)          # read a few unlisted showings: left alone
        self.assertEqual(more["dollars"], 100000.0)
        none = CC.scale_to_listed(cell(8000, 100000.0, 800), 0)              # no listing on file
        self.assertNotIn("listed", none)

    def test_too_little_of_a_day_is_left_as_read_and_marked_incomplete(self):
        thin = CC.scale_to_listed(cell(3000, 40000.0, 400), 1000)            # 40% read
        self.assertEqual((thin["listed"], thin["dollars"]), (1000, 40000.0))
        by_date = CC.mark_complete({"2026-12-05": {"CNMK": thin}, "2026-12-06": {"CNMK": CC.scale_to_listed(cell(8000, 1e5, 800), 1000)}})
        self.assertFalse(by_date["2026-12-05"]["CNMK"]["complete"])
        self.assertFalse(CC.present("CNMK", by_date["2026-12-05"]["CNMK"]))
        self.assertTrue(CC.present("CNMK", by_date["2026-12-06"]["CNMK"]))
        self.assertEqual(0.5, CC.CENSUS_MIN_COVERAGE)

    def test_two_nights_counted_differently_give_the_same_day(self):
        # The same Saturday, read at 80% the old way and 97% the new way.
        old = CC.scale_to_listed(cell(8000, 100000.0, 800), 1000)
        new = CC.scale_to_listed(cell(9700, 121250.0, 970), 1000)
        self.assertAlmostEqual(old["dollars"], new["dollars"])

    def test_listed_showings_counts_distinct_links_per_film_and_day(self):
        rows = [{"weekend_of": "2026-12-04", "movie_title": "Violent Night 2", "show_date": "2026-12-05", "href": "u1"},
                {"weekend_of": "2026-12-04", "movie_title": "Violent Night 2", "show_date": "2026-12-05", "href": "u1"},
                {"weekend_of": "2026-12-04", "movie_title": "Violent Night 2", "sdate": "2026-12-05 19:00", "href": "u2"},
                {"weekend_of": "2026-12-04", "movie_title": "Violent Night 2", "show_date": "2026-12-06", "href": "u3"},
                {"weekend_of": "2026-12-04", "movie_title": "Behemoth!", "show_date": "2026-12-05", "href": "u4"},
                {"weekend_of": "2026-12-04", "movie_title": "Behemoth!", "show_date": "2026-12-12", "href": "u5"}]
        with mock.patch.object(CC, "_links_rows", return_value=rows):
            got = CC.listed_showings("2026-12-04", {"2026-12-05", "2026-12-06"})
        self.assertEqual({("violentnight2", "2026-12-05"): 2, ("violentnight2", "2026-12-06"): 1, ("behemoth", "2026-12-05"): 1}, got)


class SharesTest(unittest.TestCase):
    def test_fit_is_loo_and_shrunk(self):
        samples = []
        for i in range(6):
            samples += [(f"2026-09-{10 + i:02d}", f"m{i}", "Saturday", "AMC", 0.20 + 0.01 * i),
                        (f"2026-09-{10 + i:02d}", f"m{i}", "Sunday", "AMC", 0.26),
                        (f"2026-09-{10 + i:02d}", f"m{i}", "Saturday", "CNMK", 0.15)]
        samples.append(("2026-09-20", "outlier", "Saturday", "AMC", 0.90))
        s_all = CC.fit_shares(samples)
        s_loo = CC.fit_shares(samples, exclude={("2026-09-20", "outlier")})
        self.assertLess(s_loo["AMC"]["Saturday"], s_all["AMC"]["Saturday"])
        self.assertAlmostEqual(s_loo["CNMK"]["Saturday"], 0.15, places=6)
        # Friday has no CNMK samples -> falls back to the chain's all-day prior
        self.assertAlmostEqual(s_loo["CNMK"]["Friday"], 0.15, places=6)
        self.assertGreater(s_loo["AMC"]["Sunday"], s_loo["AMC"]["Saturday"])

    def test_estimates_pool_present_chains_only(self):
        shares = {"AMC": {"Saturday": 0.25}, "CNMK": {"Saturday": 0.15}, "ALMO": {"Saturday": 0.01}}
        chains = {"AMC": cell(0, 2.5e6, 200), "CNMK": cell(0, 1.5e6, 300),
                  "ALMO": cell(0, 0.5e6, 3),                 # too few showings: reported, not pooled
                  "REGL": cell(0, 0.1e6, 100)}               # never pooled (no share)
        est = CC.estimates(chains, "Saturday", shares)
        self.assertEqual(est["pooled_chains"], ["AMC", "CNMK"])
        self.assertAlmostEqual(est["pooled_m"], (2.5 + 1.5) / 0.40, places=6)
        self.assertAlmostEqual(est["chains"]["AMC"]["national_m"], 10.0)
        self.assertAlmostEqual(est["chains"]["CNMK"]["national_m"], 10.0)
        self.assertFalse(est["chains"]["ALMO"]["present"])
        self.assertNotIn("REGL", est["chains"])
        self.assertIsNone(CC.estimates({"REGL": cell(0, 1e6, 100)}, "Saturday", shares)["pooled_m"])


class BlendTest(unittest.TestCase):
    def pred(self):
        return {"daily_details": {
            "Thursday": {"domestic_mid": 1.0e6, "actual_override": True},
            "Friday": {"domestic_mid": 4.0e6, "domestic_low": 3.0e6, "domestic_high": 5.0e6, "actual_override": False},
        }}

    def test_blend_moves_half_way_in_log_space_and_carries(self):
        p = self.pred()
        layer = {"Friday": {"pooled_m": 6.0, "pooled_share": 0.4, "pooled_chains": ["AMC", "CNMK"], "chains": {}},
                 "Thursday": {"pooled_m": 9.0, "pooled_share": 0.4, "pooled_chains": ["AMC"], "chains": {}}}
        delta, carry, info = CC.apply_to_prediction(p, layer, weight=0.5, carry=True)
        f = (6.0 / 4.0) ** 0.5
        self.assertAlmostEqual(info["Friday"]["factor"], f)
        self.assertAlmostEqual(info["Friday"]["blended_m"], 4.0 * f)
        self.assertEqual(p["daily_details"]["Friday"]["domestic_mid"], 4.0e6)   # never mutated
        self.assertAlmostEqual(delta, 4.0 * (f - 1))
        # idempotent: a second assembly pass derives the same overlay
        delta2, carry2, _ = CC.apply_to_prediction(p, layer, weight=0.5, carry=True)
        self.assertAlmostEqual((delta2, carry2), (delta, carry))
        self.assertAlmostEqual(carry, f)
        self.assertNotIn("Thursday", info)                     # reported day untouched
        self.assertEqual(p["daily_details"]["Thursday"]["domestic_mid"], 1.0e6)

    def test_weight_one_and_clamp_and_no_carry(self):
        p = self.pred()
        layer = {"Friday": {"pooled_m": 40.0, "pooled_share": 0.4, "pooled_chains": ["AMC"], "chains": {}}}
        delta, carry, info = CC.apply_to_prediction(p, layer, weight=1.0, carry=False)
        self.assertAlmostEqual(info["Friday"]["factor"], CC.FACTOR_CLAMP[1])
        self.assertEqual(carry, 1.0)

    def test_kill_switch(self):
        import predict as P
        with mock.patch.object(P, "CHAIN_CENSUS_MODE", "off"):
            self.assertEqual(P.CHAIN_CENSUS_MODE, "off")


if __name__ == "__main__":
    unittest.main()


class RegalEstimatorTest(unittest.TestCase):
    """Regal = near-showtime sample x full showing inventory, by daypart."""

    def rows(self):
        inv, reads = [], []
        # theatre A has 12 showings (tier 0), B 6 (tier 1), C 3 (tier 2); half matinee
        sizes = {"A": 12, "B": 6, "C": 3}
        for th, n in sizes.items():
            for i in range(n):
                inv.append({"show_date": "2026-10-24", "movie_title": "Clayface", "theatre_name": th,
                            "showtime_id": f"{th}{i}", "showtime": "13:00" if i % 2 == 0 else "19:30",
                            "chain": "REGL", "row_kind": "regal-inventory"})
        seats = {("A", "13:00"): 20, ("A", "19:30"): 60, ("B", "13:00"): 10, ("B", "19:30"): 30,
                 ("C", "13:00"): 4, ("C", "19:30"): 12}
        for (th, t), v in seats.items():
            for i in range(3):
                reads.append({"show_date": "2026-10-24", "movie_title": "Clayface", "theatre_name": th,
                              "showtime_id": f"r{th}{t}{i}", "showtime": t, "chain": "REGL",
                              "reserved_seats": str(v), "minutes_until_showtime": "20",
                              "notes": "sample=census", "snapshot_time": "t"})
        # three full (after-start) counts in A-evening replace the pre-start reads there
        for i in range(3):
            reads.append({"show_date": "2026-10-24", "movie_title": "Clayface", "theatre_name": "A",
                          "showtime_id": f"post{i}", "showtime": "19:30", "chain": "REGL", "reserved_seats": "90",
                          "minutes_until_showtime": "0", "notes": "sample=census; started_min=6",
                          "snapshot_time": "t"})
        # ignored: a priority read and a long-lead random read
        reads.append(dict(reads[0], showtime_id="p", reserved_seats="500", notes="sample=priority"))
        reads.append(dict(reads[0], showtime_id="far", reserved_seats="500", minutes_until_showtime="600",
                          notes="sample=random"))
        return inv, reads

    def test_dayparts_scale_to_inventory(self):
        inv, reads = self.rows()
        def lane(chain, w):
            return iter(inv if chain == "RINV" else reads)
        with mock.patch.object(CC, "_lane_rows", side_effect=lane), \
             mock.patch.object(CC, "_price", return_value=10.0):
            est = CC.regal_day_dollars(W, CC.weekend_dates(W))
        cell = est[("Clayface", "2026-10-24")]
        self.assertEqual((cell["showings"], cell["theatres"], cell["sampled"]), (21, 3, 18))
        # A: 6 matinee x 20 + 6 evening x 90 (full count wins); B: 3x10 + 3x30; C: 2x4 + 1x12
        expected = 6 * 20 + 6 * 90 + 3 * 10 + 3 * 30 + 2 * 4 + 1 * 12
        self.assertAlmostEqual(cell["seats"], expected)
        self.assertAlmostEqual(cell["dollars"], expected * 10.0)

    def test_presence_needs_reads_and_inventory(self):
        self.assertFalse(CC.present("REGL", {"showings": 300, "sampled": 5, "dollars": 1}))
        self.assertFalse(CC.present("REGL", {"showings": 300, "sampled": 99, "lower_bound": True}))
        self.assertTrue(CC.present("REGL", {"showings": 300, "sampled": 40, "dollars": 1}))


class RegalPartialListTest(unittest.TestCase):
    """2026-12-17: the Regal showing list reached 137 of 402 theatres and the
    estimate, which multiplies by that list's count, read Avengers' previews
    at a third of Regal."""

    def test_list_measured_against_cinemark_and_the_widest_day(self):
        self.assertTrue(CC.regal_list_partial(137, cinemark_theatres=293))        # 12-17
        self.assertFalse(CC.regal_list_partial(395, cinemark_theatres=295))       # a full Thursday pass
        self.assertFalse(CC.regal_list_partial(341, cinemark_theatres=295))
        self.assertTrue(CC.regal_list_partial(255, cinemark_theatres=295))        # 11-14
        self.assertFalse(CC.regal_list_partial(140, cinemark_theatres=120))       # a narrow slate, fully listed
        self.assertTrue(CC.regal_list_partial(204, widest_regal=402))             # no Cinemark count: widest day
        self.assertFalse(CC.regal_list_partial(137))                              # nothing to measure against
        self.assertFalse(CC.regal_list_partial(137, 293, min_footprint=0))        # switched off

    def test_partial_day_is_scaled_or_left_out(self):
        """A list that is a fair sample of the chain is scaled to the
        footprint; a handful of theatres is reported, not pooled."""
        inv, reads = [], []
        for date, theatres in (("2026-10-22", 60), ("2026-10-23", 150), ("2026-10-24", 10)):
            for t in range(theatres):
                inv.append({"show_date": date, "movie_title": "Clayface", "theatre_name": f"R{t}",
                            "showtime_id": f"{date}{t}", "showtime": "19:30", "chain": "REGL",
                            "row_kind": "regal-inventory"})
            for i in range(40):
                reads.append({"show_date": date, "movie_title": "Clayface", "theatre_name": f"R{i}",
                              "showtime_id": f"{date}{i}", "showtime": "19:30", "chain": "REGL",
                              "reserved_seats": "50", "minutes_until_showtime": "10", "notes": "sample=census",
                              "snapshot_time": "t"})

        def lane(chain, w):
            return iter({"RINV": inv, "REGL": reads}.get(chain, []))

        def run():
            with mock.patch.object(CC, "_lane_rows", side_effect=lane), \
                 mock.patch.object(CC, "_price", return_value=10.0), \
                 mock.patch.object(CC, "listed_showings", return_value={}), \
                 mock.patch.object(CC.P, "load_seat_data", return_value={}):
                return CC.chain_day_dollars(W)["Clayface"]
        out = run()
        thu, fri, sat = (out[d]["REGL"] for d in ("2026-10-22", "2026-10-23", "2026-10-24"))
        self.assertEqual((thu["list_theatres"], fri["list_theatres"], sat["list_theatres"]), (60, 150, 10))
        # Thursday: 60 of the 150 theatres Friday's list shows -> x2.5
        self.assertAlmostEqual(thu["list_coverage"], 0.4)
        self.assertAlmostEqual(thu["counted_dollars"], 60 * 50 * 10.0)
        self.assertAlmostEqual(thu["dollars"], 150 * 50 * 10.0)
        self.assertEqual(thu["seats"], 150 * 50)
        self.assertTrue(CC.present("REGL", thu))
        self.assertNotIn("list_coverage", fri)                 # a complete list is left alone
        self.assertAlmostEqual(fri["dollars"], 150 * 50 * 10.0)
        self.assertTrue(sat.get("partial_list"))               # 10 theatres: not a sample
        self.assertFalse(CC.present("REGL", sat))
        shares = {"REGL": {"Saturday": 0.15, "Friday": 0.15}}
        self.assertEqual(CC.estimates({"REGL": sat}, "Saturday", shares, pooled=("REGL",))["pooled_chains"], [])
        self.assertEqual(CC.estimates({"REGL": fri}, "Friday", shares, pooled=("REGL",))["pooled_chains"], ["REGL"])
        with mock.patch.object(CC, "REGAL_SCALE_LIST", False):   # switched off: every partial day is left out
            off = run()["2026-10-22"]["REGL"]
        self.assertTrue(off.get("partial_list"))
        self.assertAlmostEqual(off["dollars"], 60 * 50 * 10.0)

    def test_coverage_is_none_without_a_reference(self):
        self.assertIsNone(CC.regal_list_coverage(137))
        self.assertAlmostEqual(CC.regal_list_coverage(137, widest_regal=402), 137 / 402)
        self.assertAlmostEqual(CC.regal_list_coverage(201, cinemark_theatres=153), 201 / (0.5 * 402))
