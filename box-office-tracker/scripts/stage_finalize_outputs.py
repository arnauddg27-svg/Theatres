#!/usr/bin/env python3
"""Safely stage finalize outputs after merging scrape artifacts."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


OUTPUT_FILES = [
    "box-office-tracker/data/seat-counts.csv",
    "box-office-tracker/data/pre-reservation-snapshots.csv",
    "box-office-tracker/data/polymarket-markets.csv",
    "box-office-tracker/data/theatre-counts.json",
    "box-office-tracker/data/calibration.json",
    "box-office-tracker/data/seat-counts.xlsx",
    "box-office-tracker/data/reviews.csv",
    "box-office-tracker/data/social-signals.csv",
    "box-office-tracker/data/daily-actual-overrides.csv",
    # Day-by-day grosses of films that open before Friday (fetch_daily_actuals).
    "box-office-tracker/data/midweek-opening-dailies.csv",
    "box-office-tracker/data/movie-metadata.csv",
    "box-office-tracker/data/census-coverage.csv",
    "box-office-tracker/data/prediction-log.csv",
    "box-office-tracker/data/polymarket-odds-log.csv",
    "box-office-tracker/data/trade-forecasts.csv",
    "box-office-tracker/data/trade-projections.csv",
    "box-office-tracker/data/ensemble-log.csv",
    # The other chains' pre-sales per film and cutoff (chain_presales.py,
    # appended by ensemble_forecast.py).
    "box-office-tracker/data/chain-presale-features.csv",
    "box-office-tracker/data/chain-listing-features.csv",
    # Friday pre-sales pace per film and chain (chain_pace.py, appended by predict.py).
    "box-office-tracker/data/chain-pace.csv",
    "box-office-tracker/data/chain-pace-sunday.csv",
    "box-office-tracker/data/paper-trades.csv",
    "box-office-tracker/data/bracket-probabilities.csv",
    "box-office-tracker/data/chain-census-log.csv",
    "box-office-tracker/data/holdover-titles.csv",
    "box-office-tracker/data/holdover-prediction-log.csv",
    "box-office-tracker/data/holdover-grades.csv",
    # Link slices the scrape legs repaired (merge_scrape_artifacts, 2026-11-01).
    "box-office-tracker/data/showtime-links.json",
]
# What the forecast-only job (scripts/run_forecast.sh, phase=forecast) may
# commit: the files its own steps write. Never the scrape's canonical CSVs,
# calibration.json or showtime-links.json -- those have other single writers.
FORECAST_OUTPUT_FILES = [
    # Append-only, one row per bracket per day (scripts/refresh_polymarket_markets.py).
    "box-office-tracker/data/polymarket-markets.csv",
    # The weekend chart's theatre counts (scripts/refresh_theatre_counts.py,
    # Sat 18Z-Sun). Refreshed in every finalize and forecast run but never
    # committed by either, so the file on main was whatever collect-links last
    # wrote on Thursday.
    "box-office-tracker/data/theatre-counts.json",
    "box-office-tracker/data/daily-actual-overrides.csv",
    "box-office-tracker/data/midweek-opening-dailies.csv",
    "box-office-tracker/data/movie-metadata.csv",
    "box-office-tracker/data/prediction-log.csv",
    "box-office-tracker/data/polymarket-odds-log.csv",
    "box-office-tracker/data/trade-forecasts.csv",
    "box-office-tracker/data/trade-projections.csv",
    "box-office-tracker/data/ensemble-log.csv",
    "box-office-tracker/data/chain-presale-features.csv",
    "box-office-tracker/data/chain-listing-features.csv",
    "box-office-tracker/data/chain-pace.csv",
    "box-office-tracker/data/chain-pace-sunday.csv",
    "box-office-tracker/data/paper-trades.csv",
    "box-office-tracker/data/bracket-probabilities.csv",
    "box-office-tracker/data/chain-census-log.csv",
    "box-office-tracker/data/holdover-titles.csv",
    "box-office-tracker/data/holdover-prediction-log.csv",
    "box-office-tracker/data/holdover-grades.csv",
]
RUN_LOG_DIR = "box-office-tracker/data/run-logs"
CALIBRATION_FREEZE_DIR = "box-office-tracker/data/calibration-freezes"
# Rotation moves settled weekends OUT of the canonical CSVs and INTO these
# per-weekend gzip archives. If finalize ever rotates (the size safety net) and
# these are not staged, it commits the TRUNCATED csvs while the only copy of the
# rotated weekend sits untracked on an ephemeral runner that is then destroyed —
# permanent loss of ~25MB of snapshots + ~9MB of seat rows per weekend, on a
# green run. The calibrate job already stages them for exactly this reason.
ARCHIVE_DIRS = [
    "box-office-tracker/data/pre-reservation-archive",
    "box-office-tracker/data/seat-archive",
]


def _run(cmd: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, check=check)


def _git(repo_root: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], repo_root, check=check)


def _load_summary(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"merge summary not found: {path}")
    return json.loads(path.read_text())


def _stage_if_exists(repo_root: Path, rel_path: str) -> bool:
    path = repo_root / rel_path
    if not path.exists():
        print(f"Finalize staging: optional path absent, skipped: {rel_path}")
        return False
    _git(repo_root, "add", "--", rel_path, check=True)
    print(f"Finalize staging: staged {rel_path}")
    return True


def _is_staged(repo_root: Path, rel_path: str) -> bool:
    result = _git(repo_root, "diff", "--cached", "--quiet", "--", rel_path)
    return result.returncode == 1


def _has_unstaged_change(repo_root: Path, rel_path: str) -> bool:
    result = _git(repo_root, "diff", "--quiet", "--", rel_path)
    return result.returncode == 1


def _has_any_staged_change(repo_root: Path) -> bool:
    result = _git(repo_root, "diff", "--cached", "--quiet")
    return result.returncode == 1


def _fail_if_expected_change_not_staged(
    repo_root: Path,
    summary: dict[str, Any],
    count_key: str,
    rel_path: str,
) -> None:
    expected = int(summary.get(count_key, 0) or 0)
    if expected > 0 and not _is_staged(repo_root, rel_path):
        if not _has_unstaged_change(repo_root, rel_path):
            print(
                f"Finalize staging: {count_key}={expected}, but {rel_path} "
                "has no net diff after cleanup."
            )
            return
        raise RuntimeError(
            f"merge summary says {count_key}={expected}, but {rel_path} is not staged"
        )


def _marker_file_has_scrape_markers(marker_file: Path) -> bool:
    if not marker_file.exists():
        return False
    return any(
        line.strip().startswith("data: box office ")
        and line.strip().endswith(" scrape")
        for line in marker_file.read_text().splitlines()
    )


def _strip_scrape_markers(marker_file: Path) -> None:
    if not marker_file.exists():
        return
    kept = [
        line
        for line in marker_file.read_text().splitlines()
        if not (
            line.strip().startswith("data: box office ")
            and line.strip().endswith(" scrape")
        )
    ]
    marker_file.write_text("\n".join(kept) + ("\n" if kept else ""))


def take_main_for_forecast_conflicts(repo_root: Path) -> int:
    """During finalize's rebase onto main: for every conflicted file that the
    forecast-only job also writes, keep main's copy and mark it resolved.

    A forecast run (phase=forecast) can push its rows while finalize is
    working; both append to prediction-log.csv, polymarket-odds-log.csv and
    the other derived logs, and finalize's push loop only knew how to resolve
    showtime-links.json, so it failed three times and the merged scrape rows
    never reached main. Main's copy already holds a forecast made minutes
    earlier on the same inputs; what finalize must not lose is the scrape
    merge, which lives in other files. Returns the number of files resolved;
    conflicts in any other file are left for the caller."""
    unmerged = _git(repo_root, "diff", "--name-only", "--diff-filter=U").stdout.split()
    resolved = 0
    for rel_path in unmerged:
        if rel_path in FORECAST_OUTPUT_FILES:
            # In a rebase "ours" is the branch being rebased onto: main.
            _git(repo_root, "checkout", "--ours", "--", rel_path, check=True)
            _git(repo_root, "add", "--", rel_path, check=True)
            print(f"Finalize staging: kept main's copy of {rel_path} (a forecast run wrote it meanwhile)")
            resolved += 1
    return resolved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--summary-file")
    parser.add_argument("--marker-file")
    parser.add_argument("--forecast", action="store_true",
                        help="stage only the forecast job's derived files (no scrape merge)")
    parser.add_argument("--take-main-for-forecast-conflicts", action="store_true",
                        help="mid-rebase: resolve conflicts in the forecast job's files with main's copy")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    if args.take_main_for_forecast_conflicts:
        take_main_for_forecast_conflicts(repo_root)
        return 0
    if args.forecast:
        for rel_path in FORECAST_OUTPUT_FILES:
            _stage_if_exists(repo_root, rel_path)
        return 0
    if not args.summary_file or not args.marker_file:
        parser.error("--summary-file and --marker-file are required unless --forecast is given")
    summary = _load_summary(Path(args.summary_file))
    marker_file = Path(args.marker_file)

    try:
        for rel_path in OUTPUT_FILES:
            _stage_if_exists(repo_root, rel_path)
        _stage_if_exists(repo_root, CALIBRATION_FREEZE_DIR)
        _stage_if_exists(repo_root, RUN_LOG_DIR)
        for rel_path in ARCHIVE_DIRS:
            _stage_if_exists(repo_root, rel_path)

        _fail_if_expected_change_not_staged(
            repo_root,
            summary,
            "seat_added",
            "box-office-tracker/data/seat-counts.csv",
        )
        _fail_if_expected_change_not_staged(
            repo_root,
            summary,
            "seat_metadata_updated",
            "box-office-tracker/data/seat-counts.csv",
        )
        _fail_if_expected_change_not_staged(
            repo_root,
            summary,
            "pre_reservation_added",
            "box-office-tracker/data/pre-reservation-snapshots.csv",
        )
        _fail_if_expected_change_not_staged(
            repo_root,
            summary,
            "polymarket_added",
            "box-office-tracker/data/polymarket-markets.csv",
        )

        if _marker_file_has_scrape_markers(marker_file) and not _is_staged(
            repo_root, "box-office-tracker/data/seat-counts.csv"
        ):
            if not _has_unstaged_change(repo_root, "box-office-tracker/data/seat-counts.csv"):
                _strip_scrape_markers(marker_file)
                print(
                    "Finalize staging: stripped normal scrape markers because "
                    "seat-counts.csv has no net staged data change."
                )
                if not _has_any_staged_change(repo_root):
                    seat_added = int(summary.get("seat_added", 0) or 0)
                    raise RuntimeError(
                        f"scrape markers exist with seat_added={seat_added}, "
                        "but no canonical data is staged; "
                        "refusing to create marker-only commit"
                    )
                return 0
            raise RuntimeError(
                "scrape markers exist, but seat-counts.csv is not staged; "
                "refusing to create marker-only commit"
            )
    except Exception as exc:
        print(f"Finalize staging failed: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
