#!/usr/bin/env python3
"""Dispatch due Box Office Pipeline slots.

The same scheduler powers two layers:

* primary: GitHub Actions runs this every 30 minutes with github.token.
* watchdog: the VPS cron runs this every 30 minutes and only dispatches if the
  primary scheduler missed a slot past the fallback grace window.

Both layers use the same slot table and the same recent-run check, so they do
not drift into subtly different schedules.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


# Default location for the token-error marker (repo-relative: box-office-tracker/data/).
_DEFAULT_TOKEN_ERROR_MARKER = str(
    Path(__file__).resolve().parent.parent / "data" / "dispatch-token-error.marker"
)


def _write_token_error_marker(path: str, detail: str) -> None:
    """Record that dispatch is blocked by a bad GitHub token (visible signal)."""
    if not path:
        return
    try:
        marker = Path(path)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            f"{dt.datetime.now(dt.timezone.utc).isoformat()} {detail}\n"
        )
    except OSError:
        pass


def _clear_token_error_marker(path: str) -> None:
    """Clear the token-error marker once the token works again."""
    if not path:
        return
    try:
        Path(path).unlink()
    except (FileNotFoundError, OSError):
        pass


def _report_http_error(exc: urllib.error.HTTPError, marker_path: str) -> int:
    """Classify a GitHub API HTTPError, surface it loudly, and return exit code 1.

    A 401/403 means the token is expired/invalid — the operator's "token
    confusion" symptom, previously a SILENT `return 1`. Now it prints a distinct
    message and writes a marker file so the failure is visible.
    """
    code = getattr(exc, "code", None)
    if code in (401, 403):
        msg = (
            f"GitHub token expired or invalid (HTTP {code}); dispatch is disabled "
            "until the token is refreshed."
        )
        print(f"❌ {msg}", file=sys.stderr)
        _write_token_error_marker(marker_path, msg)
    else:
        reason = getattr(exc, "reason", "") or getattr(exc, "msg", "")
        print(f"GitHub API request failed: HTTP {code} {reason}", file=sys.stderr)
    return 1


# How many failures of the SAME slot to retry before giving up and alarming.
MAX_SLOT_RETRIES = 3
# Minimum wait after a FAILED AMC run before the same slot is dispatched again.
# A leg that meets Cloudflare's wall or AMC's waiting room now stops within
# minutes, and three back-to-back retries would spend the slot's attempts
# inside the same bad spell (waves clear after ~13 min of silence; the
# waiting room on 2026-11-16 lasted hours). Other lanes retry at once: a
# fresh runner is what fixes them.
AMC_RETRY_GAP_MINUTES = 45
_AMC_SLOT_MARKERS = ("snapshot 02:30Z", "snapshot 14:30Z", "snapshot 22:30Z",
                     "regular scrape", "collect-links")


def retry_gap_minutes(title: str) -> int:
    return AMC_RETRY_GAP_MINUTES if any(m in (title or "") for m in _AMC_SLOT_MARKERS) else 0


def failed_run_cooling(failed: list[dict], title: str, now: dt.datetime) -> dt.datetime | None:
    """When the slot may be retried, if its latest failed run ended too recently."""
    gap = retry_gap_minutes(title)
    if not gap or not failed:
        return None
    ended = max(parse_github_time(r.get("updated_at") or r["created_at"]) for r in failed)
    ready = ended + dt.timedelta(minutes=gap)
    return ready if now < ready else None

API = "https://api.github.com"
DEFAULT_WORKFLOW = "box-office-pipeline.yml"
DEFAULT_REF = "main"


def pipeline_inputs(
    phase: str,
    tz_group: str = "ALL",
    force: str = "false",
    snapshots: str = "false",
    snapshots_only: str = "false",
) -> dict[str, str]:
    return {
        "phase": phase,
        "tz_group": tz_group,
        "force": force,
        "test": "",
        "pre_reservation_snapshots": snapshots,
        "snapshots_only": snapshots_only,
    }


CINEMARK_PRE_SLICES = 6
# Post census reads EVERY stored showing (2026-09-27, ~8.4k/day on a
# weekend) -> twice the pre slicing so each runner stays ~700 reads.
# 12 -> 24 on 2026-12-05: with holdovers tracked a slice now carries
# 820-1,050 showings (26.9-37.8 MB of its 40 MB proxy budget, 55-67 min of
# its 90), so a two-tentpole weekend (Avengers + Dune, 12-18) would stop
# every slice at the cap and take Cinemark's count out of the forecast.
# Half the theatres per runner halves each slice's reads; the per-slice cap
# and deadline stay as they are. Each runner address also reads ~88 maps
# directly before Cinemark's per-address cap sends it to the proxy, so more
# runners means fewer metered reads for the same census.
CINEMARK_POST_SLICES = 24
# Slices started per 3-minute step: 24 slices still all start in the
# 06:20-06:53Z window the 12 used (a later start would read the eastern
# theatres later in their night than has ever been measured).
CINEMARK_POST_SLICES_PER_STEP = 2
CINEMARK_POST_START = (6, 20)


# Daytime census pass (2026-12-13, owner sign-off): Saturday and Sunday
# evenings (UTC Sunday / Monday 02:20Z = 21:20 ET, 20:20 CT, 19:20 MT, 18:20
# PT). It counts the showings that started at least an hour earlier
# (cinemark_collect.CINEMARK_POST_MIN_AFTER_MIN), about the day up to 18:00
# local, the cut at which a same-hours comparison with the day before first
# helped the Saturday read (lab 2026-11-28). The nightly census then reads
# only the showings left, so the day costs one read per showing as before.
# Same 24 slices and stagger as the nightly pass: a slice is then at most
# what a nightly slice already carries.
CINEMARK_DAY_START = (2, 20)
CINEMARK_DAY_DAYS = frozenset({0, 1})


def cinemark_post_start(shard: int, start: tuple[int, int] | None = None) -> tuple[int, int]:
    """(hour, minute) UTC at which a post-census slice is dispatched."""
    hour, minute = start or CINEMARK_POST_START
    minute += 3 * (shard // CINEMARK_POST_SLICES_PER_STEP)
    return hour + minute // 60, minute % 60


def cinemark_slot_inputs(mode: str = "", shard: int | None = None,
                         num_shards: int | None = None) -> dict[str, str]:
    """Inputs for a Cinemark direct-lane slot (mode '' = pre, 'post' = census).

    Pre slots shard the pool: cinemark.com tarpits the runner after ~150
    pages (run 33549713848: theatres 1-150 fine, then every goto times out
    30s apart), so a full-pool pass loses its tail. Three daily pre slots x
    a third of the pool (~102 theatres) = every theatre read once daily with
    headroom even at 2 seat loads/theatre (per-film picks)."""
    inputs = pipeline_inputs("scrape-cinemark", "ALL", "false", "true", "true")
    if mode:
        inputs["cinemark_mode"] = mode
    if shard is not None and num_shards is not None:
        inputs["cinemark_shard"] = str(shard)
        inputs["cinemark_num_shards"] = str(num_shards)
    return inputs


def alamo_slot_inputs(mode: str = "") -> dict[str, str]:
    """Inputs for an Alamo API lane slot (mode '' = pre, 'post' = census).
    Reuses the cinemark_mode input to carry the mode."""
    inputs = pipeline_inputs("scrape-alamo", "ALL", "false", "true", "true")
    if mode:
        inputs["cinemark_mode"] = mode
    return inputs


def webedia_slot_inputs() -> dict[str, str]:
    """Inputs for the Webedia occupancy lane (one mode: pre + post in a pass)."""
    return pipeline_inputs("scrape-webedia", "ALL", "false", "true", "true")


def regal_inventory_slot_inputs() -> dict[str, str]:
    """Inputs for the Regal showing-inventory lane (regal_inventory.py)."""
    return pipeline_inputs("scrape-regal", "ALL", "false", "true", "true")


def forecast_slot(hour: int, minute: int, cron_days: frozenset[int]) -> "Slot":
    """A forecast-only run (pipeline phase=forecast, scripts/run_forecast.sh):
    predictions, odds, combined forecast and paper trades without the AMC
    scrape. Touches no cinema site."""
    return Slot(f"forecast {hour:02d}:{minute:02d}Z", "box office forecast ALL", cron_days, hour, minute,
                pipeline_inputs("forecast", "ALL"))


# Forecast clock (2026-11-28). cron weekdays: Sunday=0 ... Saturday=6.
FORECAST_WEEKEND_DAYS = frozenset({5, 6, 0, 1})      # Fri-Mon: a day played or reported the day before
FORECAST_PRERELEASE_DAYS = frozenset({2, 3, 4})      # Tue-Thu


def harkins_slot_inputs(mode: str = "") -> dict[str, str]:
    """Inputs for a Harkins API lane slot (mode via the cinemark_mode input)."""
    inputs = pipeline_inputs("scrape-harkins", "ALL", "false", "true", "true")
    if mode:
        inputs["cinemark_mode"] = mode
    return inputs


def fandango_slot_inputs(shard: int, num_shards: int,
                         order: str | None = None) -> dict[str, str]:
    """Inputs for one Fandango shard slot — phase + which 1/N slice of the pool."""
    inputs = pipeline_inputs("scrape-fandango", "ALL", "false", "true", "true")
    inputs["fandango_shard"] = str(shard)
    inputs["fandango_num_shards"] = str(num_shards)
    if order:
        inputs["fandango_order"] = order
    return inputs


# AMC BRIDGE (2026-09-08). AMC's own seat-map route has been Cloudflare-blocked
# for every datacenter egress since 2026-09-02 (Azure runners, the VPS) and the
# residential-proxy route is pending provider approval. Fandango serves the
# SAME AMC seat maps (chainCode=AMC, identical seat DOM — verified live), so
# these slots run the Fandango collector with FANDANGO_CHAINS=AMC (the yml keys
# the chain off the "amc bridge" slot name) over the AMC theatres discovered on
# Fandango and canonicalised to the AMC lane's names. Rows land in the Fandango
# CSV with chain=AMC; predict.py fills its AMC snapshot layer from them wherever
# the native AMC lane read nothing (native wins where both exist).
#
# Budget: Fandango's seat backend allows ~30 renders/hour per Azure range —
# the SAME budget the 18 Regal slots spend at 03-14Z and (weekends) 16-23Z. The
# bridge therefore takes only the hours Regal leaves free — 00/01/02Z and
# 15/17/19Z — so it adds AMC reads without costing a single Regal render.
# 6 slots x 30 renders ≈ 90 (two films) to 180 (one film) AMC theatre-reads
# a day vs ~360 from the native lane when healthy: a partial but real AMC
# signal. The VPS cannot host this (Fandango geo-blocks non-US egress:
# "not available outside the United States").
AMC_BRIDGE_SLOT_PREFIX = "amc bridge"
# 2026-10-04: the 17Z/19Z bridge slots run on weekdays only. On weekends they
# made Fandango's seat budget a 30-render slot EVERY hour from 15Z to 23Z
# (bridge 15/17/19 + Regal near 16/18/20-23), and the near slots' yields
# degraded through the evening (Sat 10-03: 20/18/12/16 of 30, recovering to
# 24 at 23Z) — a sustained-rate limit, not slowness (the 25 s seat-wait A/B
# changed nothing). With the native AMC lane healthy the bridge spills to
# Regal anyway, so the weekend loses nothing of AMC value.
WEEKDAYS_ONLY = frozenset({1, 2, 3, 4, 5})


def amc_bridge_slot(hour: int, shard: int, order: str | None = None,
                    cron_days: frozenset[int] | None = None) -> "Slot":
    days = cron_days if cron_days is not None else frozenset({0, 1, 2, 3, 4, 5, 6})
    return Slot(f"{AMC_BRIDGE_SLOT_PREFIX} {hour:02d}Z", "box office scrape-fandango ALL",
                days, hour, 0, fandango_slot_inputs(shard, 6, order=order))


# REGAL CENSUS (2026-10-27). On show days (local Thursday evening through
# Sunday night) the evening Fandango slots read only showings starting within
# the next hour, at random theatres from the whole pool (fandango_collect
# order="census"): a near-final count of a random sample of Regal showings,
# scaled to the chain by regal_inventory.py's full showing list. Before this,
# ~90% of Regal reads were overnight pre-sales days out and only ~10% landed
# within an hour of a show. Same hours and per-slot render budget as the
# near/bridge slots they replace, so Fandango's sustained-rate limit sees the
# same load. Show-day UTC days: Fri/Sat/Sun/Mon 00-05Z = Thu-Sun US evenings;
# Thu-Sun 15-23Z = US afternoons/evenings.
SHOW_EVENING_UTC_DAYS = frozenset({5, 6, 0, 1})     # UTC 00-05Z = Thu-Sun evenings
SHOW_DAYTIME_UTC_DAYS = frozenset({4, 5, 6, 0})     # UTC 15-23Z = Thu-Sun daytime/evening
NON_SHOW_EVENING_UTC_DAYS = frozenset({2, 3, 4})    # UTC Tue-Thu 00-05Z = Mon-Wed evenings


def fandango_census_slot(hour: int, cron_days: frozenset[int]) -> "Slot":
    return Slot(f"snapshot fandango census {hour:02d}Z", "box office scrape-fandango ALL",
                cron_days, hour, 0, fandango_slot_inputs(0, 6, order="census"))


EARLY_START_DATE = "2026-12-14"       # the Monday of the Avengers / Dune opening week


@dataclass(frozen=True)
class Slot:
    name: str
    title: str
    cron_days: frozenset[int]
    hour: int
    minute: int
    inputs: dict[str, str]
    only_date: str = ""        # "YYYY-MM-DD" (UTC): a one-off, due on that date only


# UTC weekday numbers match cron: Sunday=0, Monday=1, ... Saturday=6.
# Snapshot runs at 02:30 UTC, so UTC Sunday is Saturday night in U.S. time.
# Do not include UTC Monday in the 02:30Z snapshot: that would be Sunday night
# locally, just before the Monday 07:00 UTC post-Sunday regular scrape.
# Pre-reservation snapshots also run Monday-Wednesday (early-lead reads of the
# UPCOMING weekend's advance sales): the daytime 14:30Z/22:30Z slots run every
# UTC day, and 02:30Z adds UTC Tue/Wed (Monday/Tuesday night locally;
# Wednesday night was already covered via UTC Thursday). Monday collect-links
# slots exist so those early snapshots have fresh links; where a slice is
# missing the snapshot lane's targeted link repair rebuilds it.
# Collect-links runs Mon-Wed, but Polymarket sometimes lists a weekend's
# market later than that (One Night Only appeared after Wed 2026-08-05, so
# Phase 1 cleanly skipped, showtime-links stayed on the prior weekend, and
# every Friday snapshot lane hard-failed "run Phase 1 first" — the weekend's
# capture was lost). The early slot in each group also runs Thursday so a
# late-listed market still gets links before previews.
SLOTS: tuple[Slot, ...] = (
    # Forecast without the AMC scrape. 10:20Z: the other chains' seat counts
    # of the day before are complete at 10:00Z (chain_forecast.DAY_COMPLETE_UTC_HOUR)
    # 16:20-20:20Z: The Numbers posts the previous day's gross through the US
    # morning and early afternoon; Friday's 16:20Z run is also the first with
    # the pre-sales pace table (cut at 10:00Z, written 90 min later). Tue-Thu:
    # two pre-release reads of market, trade and pre-sales.
    forecast_slot(10, 20, FORECAST_WEEKEND_DAYS),
    forecast_slot(16, 20, FORECAST_WEEKEND_DAYS),
    forecast_slot(18, 20, FORECAST_WEEKEND_DAYS),
    forecast_slot(20, 20, FORECAST_WEEKEND_DAYS),
    forecast_slot(13, 20, FORECAST_PRERELEASE_DAYS),
    # 22:40Z: the day's 21:00Z pre-sales cutoff is written 90 min after it
    # (chain_presales.SETTLE_MINUTES). At 21:20Z this slot always ran on the
    # day before's cutoff and Thursday's was first used on Friday.
    forecast_slot(22, 40, FORECAST_PRERELEASE_DAYS),
    Slot(
        "collect-links ET 13Z",
        "box office collect-links ET",
        frozenset({1, 2, 3, 4}),
        13,
        0,
        pipeline_inputs("collect-links", "ET"),
    ),
    Slot(
        "collect-links CT 15Z",
        "box office collect-links CT",
        frozenset({1, 2, 3, 4}),
        15,
        0,
        pipeline_inputs("collect-links", "CT"),
    ),
    Slot(
        "collect-links MT 16Z",
        "box office collect-links MT",
        frozenset({1, 2, 3, 4}),
        16,
        0,
        pipeline_inputs("collect-links", "MT"),
    ),
    Slot(
        "collect-links PT 17Z",
        "box office collect-links PT",
        frozenset({1, 2, 3, 4}),
        17,
        0,
        pipeline_inputs("collect-links", "PT"),
    ),
    Slot(
        "collect-links ET 19Z",
        "box office collect-links ET",
        frozenset({1, 2, 3}),
        19,
        0,
        pipeline_inputs("collect-links", "ET"),
    ),
    Slot(
        "collect-links CT 21Z",
        "box office collect-links CT",
        frozenset({1, 2, 3}),
        21,
        0,
        pipeline_inputs("collect-links", "CT"),
    ),
    Slot(
        "collect-links MT 22Z",
        "box office collect-links MT",
        frozenset({1, 2, 3}),
        22,
        0,
        pipeline_inputs("collect-links", "MT"),
    ),
    Slot(
        "collect-links PT 23Z",
        "box office collect-links PT",
        frozenset({1, 2, 3}),
        23,
        0,
        pipeline_inputs("collect-links", "PT"),
    ),
    Slot(
        "snapshot 02:30Z",
        "box office scrape snapshot",
        frozenset({0, 2, 3, 4, 5, 6}),
        2,
        30,
        pipeline_inputs("scrape", "ALL", "true", "true", "true"),
    ),
    # AMC queue-wall resilience: on 2026-07-29 AMC put its whole site behind a
    # Queue-It waiting room (Spider-Man on-sale surge) and the two daily AMC
    # snapshot lanes read 0% coverage for days. The wall flaps on ~hour time-
    # scales — a Friday PT leg at 19:23Z passed clean minutes after the ET leg
    # was fully walled — so two extra daily attempts catch open windows. The
    # scraper still aborts politely on any queue redirect; snapshot-only runs
    # bypass the scrape dedup guard, and snapshot_bucket dedup makes extra
    # passes pure additional readings whenever AMC is healthy.
    Slot(
        "snapshot 14:30Z",
        "box office scrape snapshot",
        frozenset({0, 1, 2, 3, 4, 5, 6}),
        14,
        30,
        pipeline_inputs("scrape", "ALL", "true", "true", "true"),
    ),
    Slot(
        "snapshot 22:30Z",
        "box office scrape snapshot",
        frozenset({0, 1, 2, 3, 4, 5, 6}),
        22,
        30,
        pipeline_inputs("scrape", "ALL", "true", "true", "true"),
    ),
    # Fandango (Regal/Cinemark) pre-reservation snapshots — SHARDED across the
    # opening-weekend night. Fandango's seat limit is a per-Azure-range budget
    # that recovers in ~1 h, so fan-out can't beat it; instead 6 slots one hour
    # apart each scrape a different 1/6 of the pool (one fresh IP, alone), and
    # together cover all ~320 theatres in a single night. Same cron_days as the
    # AMC 02:30Z snapshot, including its Mon-Wed pre-opening nights (UTC
    # Tue/Wed/Thu): fandango_collect anchors those forward to the upcoming
    # Friday and renders date-parameterized theater pages. UTC Monday (Sunday
    # night) stays excluded. Isolated lane; gated out of the model until
    # Phase C.
    Slot("snapshot fandango 03Z", "box office scrape-fandango ALL",
         NON_SHOW_EVENING_UTC_DAYS, 3, 0, fandango_slot_inputs(0, 6)),
    fandango_census_slot(3, SHOW_EVENING_UTC_DAYS),
    Slot("snapshot fandango 04Z", "box office scrape-fandango ALL",
         NON_SHOW_EVENING_UTC_DAYS, 4, 0, fandango_slot_inputs(1, 6)),
    fandango_census_slot(4, SHOW_EVENING_UTC_DAYS),
    Slot("snapshot fandango 05Z", "box office scrape-fandango ALL",
         NON_SHOW_EVENING_UTC_DAYS, 5, 0, fandango_slot_inputs(2, 6)),
    fandango_census_slot(5, SHOW_EVENING_UTC_DAYS),
    Slot("snapshot fandango 06Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 6, 0, fandango_slot_inputs(3, 6)),
    Slot("snapshot fandango 07Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 7, 0, fandango_slot_inputs(4, 6)),
    Slot("snapshot fandango 08Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 8, 0, fandango_slot_inputs(5, 6)),
    # SECOND nightly pass over the core ~160 theatres (shards 0-2 of the 6-way
    # split) at 09-11Z — gives those a second pre-reservation reading each night
    # (evening via 03-05Z + overnight here) so we capture how fast seats fill,
    # while the full 320 still gets one reading. Spaced ≥1 h from the evening
    # slots and from each other so Fandango's per-range limit stays recovered.
    Slot("snapshot fandango core 09Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 9, 0, fandango_slot_inputs(0, 6)),
    Slot("snapshot fandango core 10Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 10, 0, fandango_slot_inputs(1, 6)),
    Slot("snapshot fandango core 11Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 11, 0, fandango_slot_inputs(2, 6)),
    # SECOND-PASS SYMMETRY (2026-08-31, expanded 331-theatre Regal-only pool):
    # shards 3-5 historically got only their single overnight read while shards
    # 0-2 got velocity (09-11Z) and near-showtime (16-20Z) passes. With the
    # lane Regal-only and the budget per-slot unchanged (~55 renders at cap 1),
    # give shards 3-5 the same treatment: a 12-14Z velocity pass and a 21-23Z
    # near-showtime pass (17:00-19:00 ET — evening shows 1-4h out). All slots
    # stay >=1h apart, matching the budget's ~1h recovery.
    Slot("snapshot fandango core 12Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 12, 0, fandango_slot_inputs(3, 6)),
    Slot("snapshot fandango core 13Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 13, 0, fandango_slot_inputs(4, 6)),
    Slot("snapshot fandango core 14Z", "box office scrape-fandango ALL",
         frozenset({0, 2, 3, 4, 5, 6}), 14, 0, fandango_slot_inputs(5, 6)),
    # EARLY START, one date only (2026-12-13, owner: start Avengers: Doomsday
    # and Dune: Part Three early). Regal's first reads of a weekend are the
    # 15Z/17Z/19Z bridge slots on Monday; the nine 06-14Z slots above skip UTC
    # Monday. On 2026-12-14 they run too -- the same hours, shards and per-slot
    # budget as every Tuesday-Sunday morning, an hour apart, after Sunday's
    # census slots end at 05Z. Not a change to the weekly regime: only_date
    # keeps these off every other Monday.
    *[
        Slot(f"snapshot fandango early {h:02d}Z", "box office scrape-fandango ALL",
             frozenset({1}), h, 0, fandango_slot_inputs((h - 3) % 6, 6), only_date=EARLY_START_DATE)
        for h in range(6, 15)
    ],
    fandango_census_slot(21, SHOW_DAYTIME_UTC_DAYS),
    fandango_census_slot(22, SHOW_DAYTIME_UTC_DAYS),
    fandango_census_slot(23, SHOW_DAYTIME_UTC_DAYS),
    # NEAR-SHOWTIME afternoon pass over the core theatres, nearest-show-first:
    # the overnight slots capture at a median 13-16h lead (advance sales only),
    # which is why family-film occupancy reads near zero and the cross-chain
    # share stays family-gated. These read matinee/early-evening shows 1-4h out,
    # where advance-online occupancy best approximates final attendance —
    # accumulating the like-for-like data that eventually lifts the family gate.
    # Weekend-only by design: pre-opening days have no shows within hours, so a
    # near-showtime pass is meaningless there.
    fandango_census_slot(16, SHOW_DAYTIME_UTC_DAYS),
    fandango_census_slot(18, SHOW_DAYTIME_UTC_DAYS),
    fandango_census_slot(20, SHOW_DAYTIME_UTC_DAYS),
    # AMC bridge (see amc_bridge_slot): Regal's free hours only. Overnight
    # slots mirror the AMC 02:30Z snapshot's days (no UTC Monday = Sunday
    # night); the afternoon/evening ones run every day like AMC's 14:30Z/22:30Z.
    # On show days these hours are Regal census slots (above the bridge's
    # spill already read Regal there, since the native AMC lane recovered).
    amc_bridge_slot(0, 0, cron_days=NON_SHOW_EVENING_UTC_DAYS),
    amc_bridge_slot(1, 1, cron_days=NON_SHOW_EVENING_UTC_DAYS),
    amc_bridge_slot(2, 2, cron_days=NON_SHOW_EVENING_UTC_DAYS),
    fandango_census_slot(0, SHOW_EVENING_UTC_DAYS),
    fandango_census_slot(1, SHOW_EVENING_UTC_DAYS),
    fandango_census_slot(2, SHOW_EVENING_UTC_DAYS),
    amc_bridge_slot(15, 3, order="nearest", cron_days=frozenset({1, 2, 3, 4})),
    fandango_census_slot(15, frozenset({5, 6, 0})),
    amc_bridge_slot(17, 4, order="nearest", cron_days=frozenset({1, 2, 3, 4})),
    amc_bridge_slot(19, 5, order="nearest", cron_days=frozenset({1, 2, 3, 4})),
    fandango_census_slot(17, frozenset({5})),
    fandango_census_slot(19, frozenset({5})),
    # Regal showing inventory: once each show-day morning (12:10Z = 8am ET /
    # 5am PT, every theatre still on its local "today"), Thu-Sun.
    Slot("regal inventory 12:10Z", "box office scrape-regal ALL",
         SHOW_DAYTIME_UTC_DAYS, 12, 10, regal_inventory_slot_inputs()),
    # Cinemark DIRECT lane (cinemark_collect.py; scale-validated 2026-08-31;
    # pre passes 3-way sharded since 2026-09-04). Read structure per design:
    #   pre passes EVERY day, covering today + all remaining/upcoming window
    #   days via the 15-day date carousel (Mon-Wed = upcoming weekend only);
    #   post census on show days only (UTC Fri/Sat/Sun/Mon early hours =
    #   Thu-Sun evenings locally): revisits seat-map URLs stored by the pre
    #   passes for shows that have since started (the page drops started
    #   shows, so day-of finals must come from stored links — AMC pattern).
    # 2026-09-26 (user: more Regal/Cinemark showtimes, more parallel runs):
    # 6 slices x 3 daily times = every theatre read 3x a day (was once), 2
    # showtimes per film per theatre (was 1). Slices run on parallel runners
    # (own concurrency queue each); per-runner load equals the old 102-theatre
    # cap-1 pass. Staggered 3 min apart so starts do not stampede the site.
    *[
        Slot(f"cinemark pre {h:02d}:20Z s{s}", "box office scrape-cinemark ALL",
             frozenset({0, 1, 2, 3, 4, 5, 6}), h, 20 + 3 * s,
             cinemark_slot_inputs(shard=s, num_shards=CINEMARK_PRE_SLICES))
        for h in (9, 14, 19) for s in range(CINEMARK_PRE_SLICES)
    ],
    # Alamo Drafthouse API lane (2026-09-27): full pre census 4x daily; post
    # (walk-in) census hourly through show evenings (UTC Thu-Mon), each run
    # revisiting showings that started 0-90 min earlier.
    *[
        Slot(f"alamo pre {h:02d}:40Z", "box office scrape-alamo ALL",
             frozenset({0, 1, 2, 3, 4, 5, 6}), h, 40, alamo_slot_inputs())
        for h in (0, 12, 16, 20)
    ],
    # Walk-in census as long-running LOOP jobs (2026-09-27): Alamo's seat data
    # 404s ~30-50 min after showtime, so each loop re-reads showings that
    # started in the last 30 min every 15 min. Three loops cover the
    # matinees (15:10Z, Thu-Sun) and every show evening (20:50Z Thu-Sun,
    # 02:40Z Fri-Mon early hours).
    # Thu/Fri too since 2026-11-19: without a daytime loop only 71% (Thu) and
    # 64.5% (Fri) of showings got a post read, against 91-93% on Sat/Sun.
    Slot("alamo post loop 15:10Z", "box office scrape-alamo ALL",
         frozenset({4, 5, 6, 0}), 15, 10, alamo_slot_inputs("post")),
    Slot("alamo post loop 20:50Z", "box office scrape-alamo ALL",
         frozenset({4, 5, 6, 0}), 20, 50, alamo_slot_inputs("post")),
    Slot("alamo post loop 02:40Z", "box office scrape-alamo ALL",
         frozenset({5, 6, 0, 1}), 2, 40, alamo_slot_inputs("post")),
    # Harkins API lane (2026-09-27): same cadence as Alamo, offset 10 min.
    *[
        Slot(f"harkins pre {h:02d}:50Z", "box office scrape-harkins ALL",
             frozenset({0, 1, 2, 3, 4, 5, 6}), h, 50, harkins_slot_inputs())
        for h in (0, 12, 16, 20)
    ],
    *[
        # 18-23Z = the US afternoon/evening of that UTC day (Thu previews, Fri,
        # Sat, Sun); 00-06Z = the previous US evening (Thu..Sun nights). The
        # Monday-afternoon passes had no shows to read (2026-10-06 audit).
        Slot(f"harkins post {h:02d}:55Z", "box office scrape-harkins ALL",
             frozenset({0, 4, 5, 6}) if h >= 18 else frozenset({0, 1, 5, 6}), h, 55, harkins_slot_inputs("post"))
        for h in (*range(18, 24), *range(0, 7))
    ],
    # Webedia occupancy lane (2026-09-27): one cheap pass (~140 requests)
    # reads every tracked showing's occupancy %; started showings are the
    # post-show census. Daytime passes for pre-show velocity, then late passes
    # so each time zone's last shows are read after they start and before the
    # 03:00-local business-day rollover drops them (ET 07Z, PT 10Z).
    *[
        Slot(f"webedia {h:02d}:15Z", "box office scrape-webedia ALL",
             frozenset({0, 1, 2, 3, 4, 5, 6}), h, 15, webedia_slot_inputs())
        for h in (14, 18, 21, 0, 2, 4, 6, 8)
    ],
    # Post-show census in parallel slices (2026-09-27; 24 since 2026-12-05):
    # EVERY stored showing of the day, each slice 1/CINEMARK_POST_SLICES of
    # the pool on its own runner.
    *[
        Slot(f"cinemark post 06:20Z s{s}", "box office scrape-cinemark ALL",
             frozenset({0, 1, 5, 6}), *cinemark_post_start(s),
             cinemark_slot_inputs("post", shard=s, num_shards=CINEMARK_POST_SLICES))
        for s in range(CINEMARK_POST_SLICES)
    ],
    *[
        Slot(f"cinemark day 02:20Z s{s}", "box office scrape-cinemark ALL",
             CINEMARK_DAY_DAYS, *cinemark_post_start(s, CINEMARK_DAY_START),
             cinemark_slot_inputs("post-day", shard=s, num_shards=CINEMARK_POST_SLICES))
        for s in range(CINEMARK_POST_SLICES)
    ],
    Slot(
        "regular scrape 07Z",
        "box office scrape regular",
        frozenset({0, 1, 5, 6}),
        7,
        0,
        pipeline_inputs("scrape", "ALL", "false", "false", "false"),
    ),
    # Monday paper log (scripts/monday_paper.py, owner request 2026-12-22).
    # Monday's run polls The Numbers from 13:00Z to 18:30Z and logs a $1 paper
    # bet per market when Sunday appears; Tuesday's run settles.
    Slot(
        "monday paper 13:00Z",
        "box office monday-paper ALL",
        frozenset({1, 2}),
        13,
        0,
        pipeline_inputs("monday-paper", "ALL"),
    ),
    Slot(
        "calibrate Wednesday 12Z",
        "box office calibrate ALL",
        frozenset({3}),
        12,
        0,
        pipeline_inputs("calibrate", "ALL"),
    ),
)


def cron_dow(ts: dt.datetime) -> int:
    return (ts.weekday() + 1) % 7


def parse_utc(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).replace(second=0, microsecond=0)


# The regular scrape reads post-show FINAL seat maps, which AMC keeps for
# about 18 h after a show (max 1,080 min in the canonical file) and which
# nothing else can replace. Its run only concludes after all four zone legs:
# on 2026-11-14 the ET leg timed out on the AMC lock at 09:05Z but the run
# was not "failed" until 11:20Z — 260 min after the slot, outside the
# watchdog's 240 min lookback, so it was never retried and Friday's ET finals
# (215 theatres) were lost. This slot stays due for longer; a retry re-runs
# only the zones that did not finalize (scrape_dedup_guard.leg_already_done).
#
# The late snapshot has the same shape of problem. It queues behind the 22:30Z
# slot (and that slot's retry) on the AMC lock: on 2026-11-15 it started at
# 03:58Z, lost its PT leg to a Cloudflare wave and concluded at 06:27:45Z —
# between the 06:27 and 06:32 watchdog ticks, the second one already past the
# 240 min lookback, so PT was never re-read. No other AMC snapshot follows
# until 14:30Z, and a retry re-runs only the failed zones, so six hours is safe.
SLOT_MIN_LOOKBACK_MINUTES = {"regular scrape 07Z": 600, "snapshot 02:30Z": 360}
# The Cinemark census is the seat count the weekend forecast leans on, and a
# slice was only ever due for the general lookback: 75 minutes on the primary
# scheduler. A dispatch gap (2026-11-07: three scheduler ticks all night,
# Friday's count lost for five films) or a slice that failed its attempts
# early left the day uncounted for good. A slice now stays due for six hours:
# a late run looks back far enough to count the same day, and a re-run reads
# only the showings that have no count yet (cinemark_collect.py).
CINEMARK_POST_LOOKBACK_MINUTES = 360
# The 10:20Z forecast is the only one between the night's seat counts and
# the previous day's reported gross (from about 16Z): the hours in which the
# model has been ahead of the market. With the general 75-minute lookback a
# quiet stretch of the scheduler (2026-12-05: no tick from 07:02Z to 08:07Z)
# could skip it until 16:20Z. It touches no cinema site and is as good late
# as on time, so it stays due until the hour before the next forecast slot.
FORECAST_MORNING_LOOKBACK_MINUTES = 300
SLOT_MIN_LOOKBACK_MINUTES["forecast 10:20Z"] = FORECAST_MORNING_LOOKBACK_MINUTES
# Useful until the figures it waits for are all out (about 18:30Z).
SLOT_MIN_LOOKBACK_MINUTES["monday paper 13:00Z"] = 300
# The weekly calibrate is the only run that records a finished weekend into
# calibration.json (and rotates the lane CSVs). On 2026-12-09 the dispatch
# outage before the self-chaining fix skipped its 12Z slot, so the 12-04
# weekend was not recorded and would wait a whole week. It touches no
# cinema site and is as good late as on time: it stays due for a day. A day
# is well inside what one tick's run listing covers (5 pages ~ 2 days), so
# an earlier successful run is always seen and never re-dispatched.
CALIBRATE_LOOKBACK_MINUTES = 1440
SLOT_MIN_LOOKBACK_MINUTES["calibrate Wednesday 12Z"] = CALIBRATE_LOOKBACK_MINUTES
SLOT_MIN_LOOKBACK_MINUTES.update({f"cinemark post 06:20Z s{s}": CINEMARK_POST_LOOKBACK_MINUTES
                                  for s in range(CINEMARK_POST_SLICES)})
# A Harkins pre pass that hits its 3300 s deadline fails so the slot is
# retried (the retry resumes the unread theatres). But the failed run itself
# ends ~58 min after it starts, and a late start (2026-12-24: 12:50Z slot ran
# 13:01-13:59Z, 20:50Z ran 21:00-21:58Z) left under 10 min of the general
# 75-minute lookback: neither was retried, and 8 of 32 theatres stayed unread.
# The next pre pass is at least 4 h later, so three hours is safe.
HARKINS_PRE_LOOKBACK_MINUTES = 180
SLOT_MIN_LOOKBACK_MINUTES.update({f"harkins pre {h:02d}:50Z": HARKINS_PRE_LOOKBACK_MINUTES
                                  for h in (0, 12, 16, 20)})


def candidate_due_slots(
    *,
    now: dt.datetime,
    lookback_minutes: int,
    mode: str,
    fallback_grace_minutes: int,
) -> list[tuple[dt.datetime, Slot]]:
    now = now.astimezone(dt.timezone.utc).replace(second=0, microsecond=0)
    window_end = now
    if mode == "watchdog":
        window_end = now - dt.timedelta(minutes=fallback_grace_minutes)
    if window_end < now - dt.timedelta(minutes=lookback_minutes):
        return []

    due: list[tuple[dt.datetime, Slot]] = []
    days_to_check = (max([lookback_minutes, *SLOT_MIN_LOOKBACK_MINUTES.values()]) // 1440) + 2
    for slot in SLOTS:
        window_start = now - dt.timedelta(
            minutes=max(lookback_minutes, SLOT_MIN_LOOKBACK_MINUTES.get(slot.name, 0)))
        for days_back in range(days_to_check):
            candidate_date = (now - dt.timedelta(days=days_back)).date()
            scheduled_at = dt.datetime(
                candidate_date.year,
                candidate_date.month,
                candidate_date.day,
                slot.hour,
                slot.minute,
                tzinfo=dt.timezone.utc,
            )
            if cron_dow(scheduled_at) not in slot.cron_days:
                continue
            if slot.only_date and candidate_date.isoformat() != slot.only_date:
                continue
            if window_start <= scheduled_at <= window_end:
                due.append((scheduled_at, slot))
    return sorted(due, key=lambda item: item[0])


class GitHubClient:
    def __init__(self, *, repo: str, token: str, api_url: str = API) -> None:
        self.repo = repo
        self.token = token
        self.api_url = api_url.rstrip("/")

    def request_json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            f"{self.api_url}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read().decode("utf-8")
                return json.loads(payload) if payload else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            print(f"GitHub API {method} {path} failed: HTTP {exc.code} {detail}", file=sys.stderr)
            raise


def parse_github_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


RUN_LIST_PAGE_SIZE = 100
RUN_LIST_MAX_PAGES = 5


def list_recent_dispatch_runs(*, client, workflow: str, since: dt.datetime) -> list[dict]:
    """Memoised per process: one listing serves every slot of a tick whose
    window it covers (24 census slices due for six hours would otherwise
    list the same pages 24 times a tick against the token's hourly limit)."""
    memo = getattr(client, "_run_list_memo", None)
    if memo is None:
        memo = {}
        try:
            client._run_list_memo = memo          # lives and dies with the client of this tick
        except AttributeError:
            pass
    held = memo.get(workflow)
    if held and held[0] <= since:
        return held[1]
    runs = _list_recent_dispatch_runs(client=client, workflow=workflow, since=since)
    memo[workflow] = (since, runs)
    return runs


def _list_recent_dispatch_runs(*, client, workflow: str, since: dt.datetime) -> list[dict]:
    """workflow_dispatch runs of `workflow`, newest first, back to `since`.

    NO `event=` filter on the request. GitHub serves filtered run listings
    (event, status, created, ...) from a search index, and on 2026-09-23/24
    that listing intermittently dropped runs older than ~1.5-2.5 h while newer
    ones were present: the watchdog then saw no run for a slot that had
    already SUCCEEDED and re-dispatched it every tick until it left the
    lookback (collect-links PT 17Z ran 5x on 09-23; fandango near 16Z 3x on
    09-24). The duplicates landed in the same concurrency group, cancelled
    each other's pending runs, the cancellations read as failures and were
    retried, and four Fandango runs dispatched in one tick got the runner
    throttled (core 10Z: 0 rows). The unfiltered listing is served from the
    primary store; filter the event here and page until older than `since`.
    """
    out: list[dict] = []
    for page in range(1, RUN_LIST_MAX_PAGES + 1):
        batch = client.request_json(
            "GET",
            f"/repos/{client.repo}/actions/workflows/{workflow}/runs"
            f"?per_page={RUN_LIST_PAGE_SIZE}&page={page}",
        ).get("workflow_runs", []) or []
        out.extend(r for r in batch if r.get("event", "workflow_dispatch") == "workflow_dispatch")
        if len(batch) < RUN_LIST_PAGE_SIZE:
            break
        oldest = min((parse_github_time(r["created_at"]) for r in batch if r.get("created_at")), default=None)
        if oldest is None or oldest < since:
            break
    return out


def recent_pipeline_run_exists(
    *,
    client: GitHubClient,
    workflow: str,
    titles: tuple[str, ...],
    scheduled_at: dt.datetime,
    now: dt.datetime,
) -> bool:
    lower_bound = scheduled_at - dt.timedelta(minutes=5)
    # No tight upper bound: during the US DST fall-back (2026-11-01 08:00-09:00Z)
    # GitHub stamped runs' created_at ~1 h in the FUTURE. The old `<= now + 5 min`
    # bound hid them, so the watchdog re-dispatched fandango 08Z / webedia 08:15Z /
    # regular 07Z every 5 min (successes ignored, circuit breaker never tripped).
    # A run of this slot cannot really be created after `now`; allow skew.
    upper_bound = now + dt.timedelta(hours=3)
    runs = list_recent_dispatch_runs(client=client, workflow=workflow, since=lower_bound)
    failed: list[dict] = []
    for run in runs:
        if run.get("display_title") not in titles:
            continue
        created_at = parse_github_time(run["created_at"])
        if not (lower_bound <= created_at <= upper_bound):
            continue
        # A run that FAILED did not service the slot. Counting it as serviced
        # (the old behaviour — this check looked only at display_title and
        # created_at) meant no failed slot was ever retried by either the
        # primary scheduler or the VPS watchdog: a leg that died in 30s on a
        # queue wall, a lock timeout or a stale-links abort silently consumed
        # the slot for the rest of the weekend. Treat only successful and
        # still-running runs as servicing it, so a failure gets re-dispatched
        # while the slot is still inside its lookback/grace window.
        if run.get("status") == "completed" and run.get("conclusion") not in (
            None, "success", "skipped", "neutral",
        ):
            failed.append(run)
            if len(failed) >= MAX_SLOT_RETRIES:
                # CIRCUIT BREAKER. Retrying is right for a transient fault, but
                # a PERSISTENT one then re-runs every slot forever: an
                # unresolvable seat-map collision failed the 22:30Z and 02:30Z
                # slots 8 times in a night, each run re-collecting ~2,000 rows
                # and discarding them at finalize. Stop re-dispatching and say
                # so loudly — a slot that failed this many times needs a human,
                # not another attempt.
                print(
                    f"::warning::{titles[0]} has failed {len(failed)} times in a "
                    f"row; NOT re-dispatching. Latest: {run.get('html_url')} "
                    f"({run.get('conclusion')}). This is a persistent fault — "
                    f"retrying cannot fix it."
                )
                return True
            print(
                f"Ignoring failed run for {titles[0]}: {run.get('display_title')} "
                f"{run.get('html_url')} concluded {run.get('conclusion')}; "
                f"slot is still due ({len(failed)}/{MAX_SLOT_RETRIES} attempts used)"
            )
            continue
        print(
            f"Skipping {titles[0]}: existing run {run.get('display_title')} "
            f"{run.get('html_url')} created at {run['created_at']}"
        )
        return True
    ready = failed_run_cooling(failed, titles[0], now)
    if ready is not None:
        print(f"Holding {titles[0]}: its last failed run ended less than "
              f"{retry_gap_minutes(titles[0])} min ago; retry due after {ready.isoformat()}")
        return True
    oldest = min((r.get("created_at", "") for r in runs), default="none")
    print(f"No servicing run for {titles[0]} since {lower_bound.isoformat()} "
          f"(scanned {len(runs)} dispatch runs back to {oldest}; {len(failed)} failed)")
    return False


def scheduled_display_title(slot: Slot) -> str:
    return f"box office scheduled {slot.name}"


def expected_slots_for_date(date: dt.date) -> list[tuple[dt.datetime, Slot]]:
    """Every slot whose cron fires on this UTC date, with its scheduled time."""
    out = []
    for slot in SLOTS:
        scheduled_at = dt.datetime(date.year, date.month, date.day,
                                   slot.hour, slot.minute, tzinfo=dt.timezone.utc)
        if cron_dow(scheduled_at) not in slot.cron_days:
            continue
        # One-off slots (only_date) are due on that date only -- same rule as
        # due_slots(); without it the ledger flags them NEVER DISPATCHED on
        # every later matching weekday.
        if slot.only_date and date.isoformat() != slot.only_date:
            continue
        out.append((scheduled_at, slot))
    return sorted(out, key=lambda item: item[0])


# A run created within this window of its scheduled time counts as the slot
# having been DISPATCHED (watchdog fallbacks land 30-75 min late; scheduler
# retries later still). The ledger asks "did any layer fire at all?", not
# "did it succeed?" — failures are the retry system's domain.
RECONCILE_GRACE_MINUTES = 180


def missing_slots(
    expected: list[tuple[dt.datetime, Slot]],
    runs: list[dict],
    grace_minutes: int = RECONCILE_GRACE_MINUTES,
) -> list[tuple[dt.datetime, Slot]]:
    """Expected slots with NO run (any conclusion) near their time."""
    missing = []
    for scheduled_at, slot in expected:
        titles = (scheduled_display_title(slot), slot.title)
        lower = scheduled_at - dt.timedelta(minutes=5)
        upper = scheduled_at + dt.timedelta(minutes=grace_minutes)
        for run in runs:
            if run.get("display_title") not in titles:
                continue
            created_at = parse_github_time(run["created_at"])
            if lower <= created_at <= upper:
                break
        else:
            missing.append((scheduled_at, slot))
    return missing


SERVICED_CONCLUSIONS = ("success", "skipped", "neutral")


def never_succeeded_slots(
    expected: list[tuple[dt.datetime, Slot]],
    runs: list[dict],
    grace_minutes: int = RECONCILE_GRACE_MINUTES,
) -> list[tuple[dt.datetime, Slot, list[dict]]]:
    """Expected slots that WERE dispatched but have no successful (or still
    running) run near their time: (scheduled_at, slot, their runs).

    2026-11-11: GitHub's runners lost DNS for two hours; the 14:30Z AMC
    snapshot failed three times and five Cinemark shards exhausted their
    retries, and the ledger printed "64 expected, 64 dispatched, 0 missing".
    A slot that fired and failed is as lost as one that never fired.

    A slot whose retries are allowed longer than the default grace
    (SLOT_MIN_LOOKBACK_MINUTES) gets that longer window here too: on
    2026-11-17 the 02:30Z snapshot failed at 02:37Z, its retry succeeded at
    05:57Z (207 min later), and the ledger still warned NEVER SUCCEEDED."""
    out = []
    for scheduled_at, slot in expected:
        titles = (scheduled_display_title(slot), slot.title)
        lower = scheduled_at - dt.timedelta(minutes=5)
        upper = scheduled_at + dt.timedelta(
            minutes=max(grace_minutes, SLOT_MIN_LOOKBACK_MINUTES.get(slot.name, 0)))
        mine = [r for r in runs
                if r.get("display_title") in titles and r.get("created_at")
                and lower <= parse_github_time(r["created_at"]) <= upper]
        if mine and not any(r.get("status") != "completed" or r.get("conclusion") in SERVICED_CONCLUSIONS
                            for r in mine):
            out.append((scheduled_at, slot, mine))
    return out


RECONCILE_MAX_PAGES = 10


def reconcile_date(*, client: GitHubClient, workflow: str, date: dt.date) -> int:
    """After-the-fact slot ledger (audit 2026-08-23).

    Every monitor before this one watches RUNS — a slot that was never
    dispatched at all (GitHub cron gap >75 min while the VPS watchdog is
    down: both layers share the same 30-min shape) left zero trace anywhere.
    Recompute yesterday's expected slots from the same table the schedulers
    use and warn for any with no run whatsoever. Advisory: always exits 0.
    """
    expected = expected_slots_for_date(date)
    next_day = date + dt.timedelta(days=1)
    # Paginate: the window spans two days (~150-200 runs since the lanes
    # scaled up), and a single page of 100 dropped the earliest runs, so the
    # ledger reported 30-80 phantom "NEVER DISPATCHED" slots a day
    # (2026-10-18 audit) while every slot had in fact run.
    runs = []
    for page in range(1, RECONCILE_MAX_PAGES + 1):
        batch = client.request_json(
            "GET",
            f"/repos/{client.repo}/actions/workflows/{workflow}/runs"
            f"?event=workflow_dispatch&per_page=100&page={page}"
            f"&created={date}..{next_day}",
        ).get("workflow_runs", [])
        runs.extend(batch)
        if len(batch) < 100:
            break
    gone = missing_slots(expected, runs)
    lost = never_succeeded_slots(expected, runs)
    print(f"slot ledger for {date}: {len(expected)} expected, "
          f"{len(expected) - len(gone)} dispatched, {len(gone)} missing, "
          f"{len(lost)} never succeeded")
    for scheduled_at, slot in gone:
        print(
            f"::warning::slot NEVER DISPATCHED — {slot.name} expected at "
            f"{scheduled_at.strftime('%H:%MZ')} on {date} has no run at all; "
            f"both dispatch layers (GitHub cron + VPS watchdog) missed it"
        )
    for scheduled_at, slot, mine in lost:
        ends = sorted({str(r.get("conclusion")) for r in mine})
        print(
            f"::warning::slot NEVER SUCCEEDED — {slot.name} expected at "
            f"{scheduled_at.strftime('%H:%MZ')} on {date}: {len(mine)} run(s), "
            f"all {'/'.join(ends)}"
        )
    return 0


def dispatch_slot(
    *,
    client: GitHubClient,
    workflow: str,
    ref: str,
    slot: Slot,
    mode: str,
    dry_run: bool,
) -> None:
    workflow_inputs = dict(slot.inputs)
    workflow_inputs["schedule_slot"] = slot.name
    workflow_inputs["schedule_mode"] = mode
    body = {"ref": ref, "inputs": workflow_inputs}
    if dry_run:
        print(f"DRY RUN dispatch {scheduled_display_title(slot)}: {json.dumps(body, sort_keys=True)}")
        return
    client.request_json(
        "POST",
        f"/repos/{client.repo}/actions/workflows/{workflow}/dispatches",
        body,
    )
    print(f"Dispatched {scheduled_display_title(slot)}: {json.dumps(workflow_inputs, sort_keys=True)}")


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"{value!r} must be positive")
    return parsed


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("primary", "watchdog"), default=os.environ.get("SCHEDULER_MODE", "primary"))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GH_REPO"))
    parser.add_argument("--workflow", default=os.environ.get("TARGET_WORKFLOW", DEFAULT_WORKFLOW))
    parser.add_argument("--ref", default=os.environ.get("TARGET_REF", DEFAULT_REF))
    parser.add_argument("--lookback-minutes", type=positive_int, default=positive_int(os.environ.get("LOOKBACK_MINUTES", "75")))
    parser.add_argument(
        "--fallback-grace-minutes",
        type=positive_int,
        default=positive_int(os.environ.get("FALLBACK_GRACE_MINUTES", "30")),
        help="watchdog mode waits this long after a slot before dispatching it",
    )
    parser.add_argument("--now", help="override current UTC time for tests, e.g. 2026-05-24T04:00:00Z")
    parser.add_argument("--dry-run", action="store_true", default=os.environ.get("DRY_RUN", "false").lower() == "true")
    parser.add_argument(
        "--token-env",
        default=os.environ.get("TOKEN_ENV", "GITHUB_TOKEN"),
        help="environment variable containing the GitHub token",
    )
    parser.add_argument(
        "--token-error-marker",
        default=_DEFAULT_TOKEN_ERROR_MARKER,
        help="file written when the GitHub token is rejected (401/403); cleared on success",
    )
    parser.add_argument(
        "--reconcile",
        default=None,
        metavar="DATE",
        help="slot-ledger mode: report expected slots on DATE (YYYY-MM-DD or "
             "'yesterday', UTC) that no run ever serviced; dispatches nothing",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if not args.repo:
        print("repo is required via --repo, GITHUB_REPOSITORY, or GH_REPO", file=sys.stderr)
        return 2
    if args.lookback_minutes > 1440:
        print("--lookback-minutes must be 1440 or less", file=sys.stderr)
        return 2
    if args.mode == "primary" and args.lookback_minutes > 240:
        print("--lookback-minutes must be 240 or less in primary mode", file=sys.stderr)
        return 2

    now = parse_utc(args.now) if args.now else dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)

    if args.reconcile:
        token = os.environ.get(args.token_env) or os.environ.get("GH_TOKEN")
        if not token:
            print(f"{args.token_env} or GH_TOKEN is required for --reconcile", file=sys.stderr)
            return 1
        if args.reconcile == "yesterday":
            target = (now - dt.timedelta(days=1)).date()
        else:
            target = dt.date.fromisoformat(args.reconcile)
        return reconcile_date(
            client=GitHubClient(repo=args.repo, token=token),
            workflow=args.workflow,
            date=target,
        )

    due = candidate_due_slots(
        now=now,
        lookback_minutes=args.lookback_minutes,
        mode=args.mode,
        fallback_grace_minutes=args.fallback_grace_minutes,
    )
    window_start = now - dt.timedelta(minutes=args.lookback_minutes)
    window_end = now if args.mode == "primary" else now - dt.timedelta(minutes=args.fallback_grace_minutes)
    if not due:
        if window_end < window_start:
            print(
                f"No due slots for {args.mode}: lookback window is shorter than "
                f"the {args.fallback_grace_minutes} minute fallback grace."
            )
            return 0
        print(f"No due slots for {args.mode} between {window_start.isoformat()} and {window_end.isoformat()}")
        return 0

    token = os.environ.get(args.token_env) or os.environ.get("GH_TOKEN")
    if not token:
        print(f"{args.token_env} or GH_TOKEN is required to inspect and dispatch GitHub workflow runs", file=sys.stderr)
        return 1
    client = GitHubClient(repo=args.repo, token=token)

    try:
        for scheduled_at, slot in due:
            print(f"Due slot {slot.name} at {scheduled_at.isoformat()} -> {scheduled_display_title(slot)}")
            if recent_pipeline_run_exists(
                client=client,
                workflow=args.workflow,
                titles=(scheduled_display_title(slot), slot.title),
                scheduled_at=scheduled_at,
                now=now,
            ):
                continue
            dispatch_slot(
                client=client,
                workflow=args.workflow,
                ref=args.ref,
                slot=slot,
                mode=args.mode,
                dry_run=args.dry_run,
            )
    except urllib.error.HTTPError as exc:
        try:
            return _report_http_error(exc, args.token_error_marker)
        finally:
            exc.close()
    except urllib.error.URLError as exc:
        print(f"GitHub API request failed: {exc}", file=sys.stderr)
        return 1
    # The token successfully inspected/dispatched runs — clear any prior alert.
    _clear_token_error_marker(args.token_error_marker)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
