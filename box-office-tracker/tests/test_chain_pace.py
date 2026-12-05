"""Friday from the film's own pre-sales pace (chain_pace.py)."""
import math
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chain_pace as CP  # noqa: E402


def _row(show_date, sid, seats, stamp, kind="", movie="Film A", theatre="T1"):
    return {"show_date": show_date, "showtime_id": sid, "reserved_seats": str(seats), "snapshot_time": stamp,
            "row_kind": kind, "movie_title": movie, "theatre_name": theatre}


def test_build_takes_friday_presales_and_thursday_finals_at_the_cutoff():
    rows = [
        _row("2026-12-04", "f1", 40, "2026-12-03T20:00:00Z"),
        _row("2026-12-04", "f1", 55, "2026-12-04T09:00:00Z"),            # the later read before the cutoff wins
        _row("2026-12-04", "f1", 90, "2026-12-04T12:00:00Z"),            # after Friday 10:00Z: not seen
        _row("2026-12-04", "f2", 70, "2026-12-04T08:00:00Z", kind="post-show-census"),   # never a pre-sale read
        _row("2026-12-03", "t1", 30, "2026-12-03T22:00:00Z"),
        _row("2026-12-03", "t1", 80, "2026-12-04T02:00:00Z", kind="post-show-census"),
        _row("2026-12-03", "t1", 35, "2026-12-04T03:00:00Z"),            # a later pre row does not beat the count
        _row("2026-12-05", "s1", 99, "2026-12-04T08:00:00Z"),            # Saturday: not part of the pace
    ]
    built = CP.build("2026-12-04", lane_rows=lambda chain, weekend: rows if chain == "HARK" else [])
    assert built == {("Film A", "HARK"): {"fri_pre": 55.0, "fri_pre_n": 1.0, "thu_final": 80.0, "thu_n": 1.0,
                                          "thu_post": 80.0, "thu_post_n": 1.0}}      # the post-show part, 2026-12-05


def test_update_table_waits_for_the_cutoff_and_writes_once(tmp_path):
    rows = [_row("2026-12-04", "f1", 55, "2026-12-04T09:00:00Z"), _row("2026-12-03", "t1", 80, "2026-12-04T02:00:00Z")]
    lanes = lambda chain, weekend: rows if chain == "ALMO" else []
    table = str(tmp_path / "pace.csv")
    early = datetime(2026, 12, 4, 9, 59, tzinfo=timezone.utc)
    late = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
    assert CP.update_table("2026-12-04", now=early, path=table, lane_rows=lanes) == 0
    assert CP.update_table("2026-12-04", now=late, path=table, lane_rows=lanes) == 1
    assert CP.update_table("2026-12-04", now=late, path=table, lane_rows=lanes) == 0
    assert CP.load_table(table)[0]["fri_pre"] == "55"


def test_thursday_is_scaled_to_the_listed_showings_where_the_listing_is_on_file():
    # 2026-12-05: Cinemark's census read 77-94% of the listed showings by month, ~97% from 12-06.
    row = {"fri_pre": "3000", "fri_pre_n": "300", "thu_final": "8200", "thu_n": "830",
           "thu_post": "8000", "thu_post_n": "800", "thu_listed": "1000"}
    assert CP.thursday_count(row) == pytest.approx(10000.0)
    assert CP.pace(row) == pytest.approx(0.3)
    better_read = dict(row, thu_final="9750", thu_n="975", thu_post="9700", thu_post_n="970")    # the same Thursday, read at 97%
    assert CP.pace(better_read) == pytest.approx(0.3)
    for other in (dict(row, thu_listed=""), dict(row, thu_post_n="400"), dict(row, thu_post_n="1100"),
                  {k: v for k, v in row.items() if not k.startswith("thu_p") and k != "thu_listed"}):
        assert CP.thursday_count(other) == 8200.0          # no listing, too little read, or an old row: thu_final


def test_rebuild_recomputes_named_weekends_and_keeps_the_others(tmp_path):
    table = str(tmp_path / "pace.csv")
    with open(table, "w") as fh:
        fh.write("weekend_of,movie,chain,fri_pre,fri_pre_n,thu_final,thu_n,built_at\n"
                 "2026-11-27,Old Film,HARK,500,20,300,10,2026-11-27T11:30:00Z\n"
                 "2026-12-04,Film A,ALMO,1,1,1,1,2026-12-04T11:30:00Z\n")
    rows = [_row("2026-12-04", "f1", 55, "2026-12-04T09:00:00Z"),
            _row("2026-12-03", "t1", 80, "2026-12-04T02:00:00Z", kind="post-show-census")]
    assert CP.rebuild(["2026-12-04"], path=table, lane_rows=lambda chain, weekend: rows if chain == "ALMO" else []) == 1
    got = {(r["weekend_of"], r["movie"]): r for r in CP.load_table(table)}
    assert got[("2026-11-27", "Old Film")]["fri_pre"] == "500" and got[("2026-11-27", "Old Film")]["thu_post"] == ""
    new = got[("2026-12-04", "Film A")]
    assert (new["fri_pre"], new["thu_final"], new["thu_post"], new["thu_post_n"], new["thu_listed"]) == ("55", "80", "80", "1", "")
    assert new["built_at"].startswith("rebuilt 2026-12-04T10:00:00")


def _history():
    table, reported, openers = [], {}, set()
    for i in range(6):                         # earlier openings: Friday / previews = 1.5 x pace
        w, movie, p = f"2026-10-{2 + 7 * (i % 4):02d}", f"Film {i}", 1.0 + 0.2 * i
        table.append({"weekend_of": w, "movie": movie, "chain": "HARK", "fri_pre": str(1000 * p),
                      "fri_pre_n": "40", "thu_final": "1000", "thu_n": "20"})
        reported[(w, CP.movie_key(movie))] = {"Thursday": 2.0, "Friday": 2.0 * 1.5 * p}
        openers.add((w, CP.movie_key(movie)))
    table.append({"weekend_of": "2026-12-04", "movie": "Film A", "chain": "HARK", "fri_pre": "3000",
                  "fri_pre_n": "50", "thu_final": "1500", "thu_n": "25"})
    return table, reported, openers


def test_friday_estimate_applies_the_earlier_openings_multiple():
    table, reported, openers = _history()
    est = CP.friday_estimate("Film A", "2026-12-04", 3.0, table, reported, openers)
    assert est["chains"] == "HARK" and est["n_train"] == 6
    assert est["friday_m"] == pytest.approx(3.0 * 2.0 * 1.5)          # previews x pace 2.0 x k 1.5


def test_holdovers_and_thin_reads_do_not_train_or_estimate():
    table, reported, openers = _history()
    assert CP.friday_estimate("Film A", "2026-12-04", 3.0, table, reported, set()) is None      # no graded opener
    assert CP.friday_estimate("Film A", "2026-12-04", 0, table, reported, openers) is None      # no previews
    table[-1]["fri_pre_n"] = "3"
    assert CP.friday_estimate("Film A", "2026-12-04", 3.0, table, reported, openers) is None
    assert CP.pace({"fri_pre": "150", "fri_pre_n": "40", "thu_final": "1000", "thu_n": "20"}) is None
    assert math.isclose(CP.pace({"fri_pre": "500", "fri_pre_n": "40", "thu_final": "1000", "thu_n": "20"}), 0.5)


# --- Sunday pre-sales pace (2026-12-04) ------------------------------------

def test_build_sunday_takes_sunday_presales_and_saturday_counts_at_sunday_10z():
    rows = [
        _row("2026-12-06", "u1", 40, "2026-12-05T20:00:00Z"),
        _row("2026-12-06", "u1", 60, "2026-12-06T09:30:00Z"),            # the later read before the cutoff wins
        _row("2026-12-06", "u1", 95, "2026-12-06T12:00:00Z"),            # after Sunday 10:00Z: not seen
        _row("2026-12-05", "s1", 30, "2026-12-05T18:00:00Z"),
        _row("2026-12-05", "s1", 120, "2026-12-06T06:00:00Z", kind="post-show-census"),
        _row("2026-12-05", "s2", 50, "2026-12-05T23:00:00Z"),            # never counted after the show
        _row("2026-12-04", "f1", 99, "2026-12-05T06:00:00Z", kind="post-show-census"),   # Friday: not part of it
    ]
    built = CP.build_sunday("2026-12-04", lane_rows=lambda chain, weekend: rows if chain == "CNMK" else [])
    assert built == {("Film A", "CNMK"): {"sun_pre": 60.0, "sun_pre_n": 1.0, "sat_final": 170.0, "sat_n": 2.0,
                                          "sat_post_n": 1.0}}


def test_update_sunday_table_waits_for_sunday_morning_and_writes_once(tmp_path):
    rows = [_row("2026-12-06", "u1", 60, "2026-12-06T09:00:00Z"),
            _row("2026-12-05", "s1", 120, "2026-12-06T06:00:00Z", kind="post-show-census")]
    lanes = lambda chain, weekend: rows if chain == "ALMO" else []
    table = str(tmp_path / "sunday.csv")
    saturday = datetime(2026, 12, 5, 16, 20, tzinfo=timezone.utc)
    settling = datetime(2026, 12, 6, 10, 20, tzinfo=timezone.utc)      # Cinemark's 09:20Z shards still landing
    late = datetime(2026, 12, 6, 16, 20, tzinfo=timezone.utc)
    assert CP.update_sunday_table("2026-12-04", now=saturday, path=table, lane_rows=lanes) == 0
    assert CP.update_sunday_table("2026-12-04", now=settling, path=table, lane_rows=lanes) == 0
    assert CP.update_sunday_table("2026-12-04", now=late, path=table, lane_rows=lanes) == 1
    assert CP.update_sunday_table("2026-12-04", now=late, path=table, lane_rows=lanes) == 0
    row = CP.load_table(table)[0]
    assert (row["sun_pre"], row["sat_final"], row["sat_post_n"]) == ("60", "120", "1")


def _sunday_row(weekend, movie, per_sun, per_sat, chain="HARK", post=None, sun_n=40, sat_n=50):
    return {"weekend_of": weekend, "movie": movie, "chain": chain, "sun_pre": str(per_sun * sun_n),
            "sun_pre_n": str(sun_n), "sat_final": str(per_sat * sat_n), "sat_n": str(sat_n),
            "sat_post_n": str(sat_n if post is None else post)}


def test_sunday_pace_is_per_showing_and_needs_a_counted_saturday():
    assert CP.sunday_pace(_sunday_row("2026-12-04", "Film A", 10, 40)) == pytest.approx(0.25)
    # the pre lane samples showings, the census reads them all: totals would say 0.05
    assert CP.sunday_pace(_sunday_row("2026-12-04", "Film A", 10, 40, sun_n=20, sat_n=100)) == pytest.approx(0.25)
    assert CP.sunday_pace(_sunday_row("2026-12-04", "Film A", 10, 40, post=10)) is None      # Saturday mostly pre-sale reads
    assert CP.sunday_pace(_sunday_row("2026-12-04", "Film A", 10, 40, sun_n=5)) is None      # too few Sunday showings


def _sunday_history():
    table, reported, openers = [], {}, set()
    for i in range(6):                         # earlier openings: Sunday / Saturday = 3 x pace
        w, movie, p = f"2026-10-{2 + 7 * (i % 4):02d}", f"Film {i}", 0.20 + 0.02 * i
        table.append(_sunday_row(w, movie, 100 * p, 100))
        reported[(w, CP.movie_key(movie))] = {"Saturday": 4.0, "Sunday": 4.0 * 3 * p}
        openers.add((w, CP.movie_key(movie)))
    table.append(_sunday_row("2026-12-04", "Film A", 30, 100))
    return table, reported, openers


def test_sunday_multiple_applies_the_earlier_openings_multiple():
    table, reported, openers = _sunday_history()
    est = CP.sunday_multiple("Film A", "2026-12-04", table, reported, openers)
    assert est["multiple"] == pytest.approx(0.30 * 3)
    assert (est["chains"], est["n_train"]) == ("HARK", 6)


def test_sunday_multiple_never_trains_on_holdovers_or_on_its_own_weekend():
    table, reported, openers = _sunday_history()
    table.append(_sunday_row("2026-12-04", "Film B", 90, 100))            # same weekend: not a comp
    reported[("2026-12-04", "filmb")] = {"Saturday": 1.0, "Sunday": 9.0}
    openers.add(("2026-12-04", "filmb"))
    table.append(_sunday_row("2026-10-09", "Old Film", 10, 100))          # a holdover: not in `openers`
    reported[("2026-10-09", "oldfilm")] = {"Saturday": 1.0, "Sunday": 9.0}
    est = CP.sunday_multiple("Film A", "2026-12-04", table, reported, openers)
    assert (est["multiple"], est["n_train"]) == (pytest.approx(0.90), 6)
    assert CP.sunday_multiple("Film A", "2026-12-04", table[2:], reported, openers) is None      # 4 comps: under MIN_TRAIN


def test_the_committed_sunday_table_has_the_backfilled_openings():
    rows = CP.load_table(CP.SUNDAY_TABLE_CSV)
    assert {r["weekend_of"] for r in rows} >= {"2026-09-25", "2026-10-16", "2026-11-20"}
    assert sum(1 for r in rows if CP.sunday_pace(r)) >= 60
