import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "box-office-pipeline.yml"
SCHEDULER_WORKFLOW = ROOT / ".github" / "workflows" / "box-office-scheduler.yml"
SCHEDULER_SCRIPT = ROOT / "box-office-tracker" / "scripts" / "schedule_box_office_pipeline.py"
DISPATCHER = ROOT / "box-office-tracker" / "scripts" / "dispatch_box_office_pipeline.sh"
CRON_EXAMPLE = ROOT / "box-office-tracker" / "scripts" / "box-office-dispatch.cron.example"


class WorkflowReliabilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = WORKFLOW.read_text()
        cls.scheduler = SCHEDULER_WORKFLOW.read_text()
        cls.scheduler_script = SCHEDULER_SCRIPT.read_text()

    def test_all_push_loops_autostash_before_rebase(self):
        self.assertNotIn("git pull --rebase -X ours origin main", self.workflow)
        self.assertGreaterEqual(
            self.workflow.count("git pull --rebase --autostash origin main"),
            3,
        )

    def test_no_push_loop_uses_ours_strategy(self):
        """-X ours on a REBASE silently discards the commit being replayed.

        `ours` is upstream during a rebase, so a conflicting hunk keeps
        origin/main and drops the local patch. Confirmed live 2026-08-07: the
        CT collect-links leg committed 9,196 insertions and the rebase logged
        `dropping <sha> -- patch contents already upstream`, then exited 0 —
        a green run over a lost weekend of theatre links. Without the strategy
        option a real conflict stops the rebase and the step fails loudly.
        """
        for line in self.workflow.splitlines():
            if "git pull --rebase" in line:
                self.assertNotIn("-X ours", line, f"push loop still discards data: {line.strip()}")
                self.assertNotIn("-X theirs", line, f"push loop overwrites upstream: {line.strip()}")

    def test_finalize_has_a_vps_independent_rotation_net(self):
        """Rotation must not depend solely on the self-hosted VPS runner.

        rotate_pre_reservation_snapshots.py is invoked from the weekly
        `calibrate` job (on the VPS until 2026-12-07). If that job is
        down the live CSVs grow ~25MB/weekend until they cross GitHub's
        100MB push limit — the failure that bricked the snapshot lane on
        2026-07-12. finalize runs on a GitHub-hosted runner and carries a size-gated
        fallback so the cliff cannot return while the VPS is down.
        """
        start = self.workflow.index("  finalize:")
        end = self.workflow.index("\n  calibrate:", start)
        block = self.workflow[start:end]
        self.assertIn("rotate_pre_reservation_snapshots.py", block)
        self.assertIn("ubuntu-24.04", block)

    def test_calibrate_timeout_leaves_headroom(self):
        """The weekly calibrate job must not be cut off mid-run.

        On 2026-11-11 it outgrew its 30-minute cap and was cancelled during the
        pickup-table fit, so calibration.json, the pickup table and snapshot
        rotation never landed. Keep the cap at >= 60 minutes.
        """
        import re
        start = self.workflow.index("\n  calibrate:")
        block = self.workflow[start:start + 1200]
        m = re.search(r"timeout-minutes:\s*(\d+)", block)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 60)

    def test_browser_install_survives_an_apt_outage(self):
        """2026-11-11: runners could not resolve the Ubuntu mirrors for two
        hours; every lane whose install was a bare `--with-deps` failed (30
        runs). Each browser install must fall back to Chromium alone."""
        lines = [ln.strip() for ln in self.workflow.splitlines()
                 if "playwright install chromium --with-deps" in ln and not ln.strip().startswith("#")]
        steps = [ln for ln in lines if ln.startswith(("python", "timeout"))]   # the install steps
        self.assertGreaterEqual(len(steps), 5)
        for ln in steps:
            self.assertRegex(ln, r"\|\| python3? -m playwright install chromium$", ln)

    def test_only_log_uploads_are_best_effort(self):
        """A failed LOG upload must not fail a lane whose data is committed
        (two Cinemark shards, 2026-11-11); the scrape artifact that feeds
        finalize must still fail loudly."""
        import re
        steps = re.findall(r"      - name: ([^\n]+)\n((?:        [^\n]*\n)*?)        uses: actions/upload-artifact@v4", self.workflow)
        soft = {name for name, body in steps if "continue-on-error: true" in body}
        self.assertEqual({"Upload Phase 1 logs", "Upload probe report", "Upload Fandango logs", "Upload log"}, soft)
        self.assertEqual(len(steps), len(soft) + 1)      # the scrape data artifact is the one hard upload

    def test_calibrate_runs_on_a_github_hosted_runner(self):
        """2026-12-07: calibrate was the last job on the VPS droplet; it moved
        to GitHub's runners so the droplet is not needed by the pipeline."""
        start = self.workflow.index("\n  calibrate:")
        block = self.workflow[start:self.workflow.index("\n  scrape-alamo:", start)]
        self.assertIn("runs-on: ubuntu-24.04", block)
        self.assertNotIn("self-hosted", block)
        self.assertNotIn("clean: false", block)
        runners = [l.strip() for l in self.workflow.splitlines() if l.strip().startswith("runs-on:")]
        self.assertFalse([r for r in runners if "self-hosted" in r])    # no job left on the droplet

    def test_scrape_matrix_stays_sequential_for_the_lock_self_break(self):
        """amc_lock breaks a lock whose holder run id equals the CURRENT run.

        That is only safe because the scrape matrix is max-parallel: 1, so no
        sibling leg can hold the lock while another executes — a holder
        carrying my own run id must be a FINISHED earlier leg. The invariant
        lives in this workflow file, but the code relying on it is in
        scripts/amc_lock.py and cannot see it. Raising max-parallel (the
        obvious optimisation now that each leg gets its own IP) would let leg
        CT break leg ET's LIVE lock and double-run AMC, corrupting data. Assert
        it here so that change fails loudly instead.
        """
        start = self.workflow.index("  scrape:")
        end = self.workflow.index("  finalize:", start)
        block = self.workflow[start:end]
        self.assertIn("max-parallel: 1", block)
        self.assertIn("current_run_id", SCHEDULER_SCRIPT.parent.joinpath(
            "amc_lock.py").read_text())

    def test_snapshot_scrapes_have_separate_concurrency_lane(self):
        start = self.workflow.index("concurrency:")
        end = self.workflow.index("\njobs:", start)
        block = self.workflow[start:end]

        self.assertIn("github.event.inputs.snapshots_only", block)
        self.assertIn("'snapshot'", block)
        self.assertIn("'regular'", block)

    def test_snapshot_scrapes_have_dedicated_capacity_without_extra_stagger(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]

        # proxied: 8 tabs over the whole universe; direct: the old 3-tab posture
        self.assertIn("SNAPSHOT_MAX_CONCURRENT_TABS=8", scrape_block)
        self.assertIn("SNAPSHOT_MAX_CONCURRENT_TABS=3", scrape_block)
        self.assertNotIn("SNAPSHOT_DELAY_SECONDS", scrape_block)
        self.assertNotIn("Stagger snapshot-only matrix leg", scrape_block)

    def test_snapshot_scrapes_have_remaining_weekend_top_theatre_runtime_budget(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]
        phase_start = scrape_block.index("      - name: Phase 2")
        phase_end = scrape_block.index("      - name: Release AMC lock", phase_start)
        phase_block = scrape_block[phase_start:phase_end]

        self.assertIn("timeout-minutes: 190", phase_block)
        self.assertIn("PHASE2_DEADLINE_SEC=9000", phase_block)
        self.assertIn("SNAPSHOT_MAX_CONCURRENT_TABS=3", phase_block)
        # 2026-09-10: FULL collection through the residential proxy (cap 1000
        # = the whole universe, 8 tabs); the 120/3 posture stays for direct.
        self.assertIn("SNAPSHOT_TOP_THEATRE_CAP=1000", phase_block)
        self.assertIn("SNAPSHOT_TOP_THEATRE_CAP=120", phase_block)
        # 2026-10-18 capacity: the daytime slots read the nearest two show
        # dates, the 02:30Z slot (and ad-hoc runs) the whole window. With four
        # titles each snapshot run held the AMC lock ~4h; the calendar slate
        # brings six or more.
        self.assertIn('"snapshot 14:30Z"|"snapshot 22:30Z") export SNAPSHOT_MAX_DATES=2', phase_block)
        self.assertIn("*) export SNAPSHOT_MAX_DATES=0", phase_block)
        # finalize's predict denominator must follow the same switch
        fin_start = self.workflow.index("  finalize:")
        fin_block = self.workflow[fin_start:]
        self.assertIn("export SNAPSHOT_TOP_THEATRE_CAP=1000", fin_block)
        self.assertIn("SNAPSHOT_MIN_THEATRE_COVERAGE_RATIO=0.80", phase_block)
        self.assertIn("PHASE1_MIN_FRESH_LINK_RATIO=0.90", phase_block)
        # Snapshot scrape + targeted link repair must fit the step timeout:
        # 9000s + 1800s = 180m <= 190m. The job-level chain (lock wait + step
        # + buffers <= 360m) is asserted by test_amc_lock_wait_budget_fits_job_timeouts.
        self.assertIn("PHASE1_DEADLINE_SEC=1800", phase_block)

    def test_regular_scrapes_have_full_day_runtime_budget(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]
        phase_start = scrape_block.index("      - name: Phase 2")
        phase_end = scrape_block.index("      - name: Release AMC lock", phase_start)
        phase_block = scrape_block[phase_start:phase_end]

        self.assertIn("REGULAR_PHASE2_MIN_DEADLINE_SEC=9000", phase_block)
        self.assertIn("REGULAR_PHASE2_MAX_DEADLINE_SEC=10800", phase_block)
        self.assertIn("PHASE2_THEATRE_TIMEOUT_SEC=180", phase_block)
        self.assertIn("Regular lane:", phase_block)

    def test_regular_scrapes_have_full_day_runtime_budget(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]
        phase_start = scrape_block.index("      - name: Phase 2")
        phase_end = scrape_block.index("      - name: Release AMC lock", phase_start)
        phase_block = scrape_block[phase_start:phase_end]

        self.assertIn("REGULAR_PHASE2_MIN_DEADLINE_SEC=9000", phase_block)
        self.assertIn("REGULAR_PHASE2_MAX_DEADLINE_SEC=10800", phase_block)
        self.assertIn("PHASE2_THEATRE_TIMEOUT_SEC=180", phase_block)
        self.assertIn("Regular lane:", phase_block)

    def test_snapshot_scrapes_go_directly_from_install_to_amc_lock(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]

        install_pos = scrape_block.index("      - name: Install dependencies")
        lock_pos = scrape_block.index("      - name: Acquire AMC lock")
        phase2_pos = scrape_block.index("      - name: Phase 2")

        self.assertLess(install_pos, lock_pos)
        self.assertLess(lock_pos, phase2_pos)
        self.assertNotIn("sleep \"$SNAPSHOT_DELAY_SECONDS\"", scrape_block[install_pos:lock_pos])

    def test_snapshot_scrapes_wait_for_regular_capacity_window(self):
        self.assertIn("run-name:", self.workflow)
        self.assertIn("github.event.inputs.schedule_slot", self.workflow)
        self.assertIn("box office scheduled {0}", self.workflow)
        self.assertIn("scrape regular", self.workflow)
        self.assertIn("scrape snapshot", self.workflow)

        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]
        start = scrape_block.index("      - name: Acquire AMC lock")
        end = scrape_block.index("      - name: Phase 2", start)
        block = scrape_block[start:end]

        self.assertIn("box-office-tracker/scripts/amc_lock.py acquire", block)
        self.assertIn("GH_TOKEN: ${{ github.token }}", block)
        self.assertIn('lane="regular"', block)
        self.assertIn('lane="snapshot"', block)
        self.assertIn("--wait-seconds 7200", block)
        self.assertIn("--github-output \"$GITHUB_OUTPUT\"", block)

    def test_snapshot_capacity_guard_runs_after_dependency_install(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]

        install_pos = scrape_block.index("      - name: Install dependencies")
        guard_pos = scrape_block.index("      - name: Acquire AMC lock")
        phase2_pos = scrape_block.index("      - name: Phase 2")

        self.assertLess(install_pos, guard_pos)
        self.assertLess(guard_pos, phase2_pos)

    def test_regular_scrapes_repair_phase1_links_and_snapshots_use_targeted_repair(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]
        start = scrape_block.index("      - name: Phase 2")
        end = scrape_block.index("      - name: Write scrape manifest", start)
        block = scrape_block[start:end]

        self.assertIn('ENSURE_LINKS_FLAG="--ensure-links"', block)
        self.assertIn('ENSURE_LINKS_FLAG=""', block)
        self.assertIn("SNAPSHOT_REPAIR_LINKS=1", block)
        self.assertIn('SNAPSHOT_REPAIR_FLAG="--repair-snapshot-links"', block)
        self.assertIn("PHASE1_DEADLINE_SEC=2400", block)
        self.assertIn("PHASE1_MAX_THEATRE_DATE_VISITS=500", block)
        self.assertIn("phase1-repair-budget=${PHASE1_DEADLINE_SEC}s", block)
        self.assertIn('if [ "${{ github.event.inputs.snapshots_only }}" = "true" ]; then', block)
        self.assertIn(
            "python scraper.py $FORCE_FLAG $TEST_FLAG $SNAPSHOT_FLAG $SNAPSHOT_REPAIR_FLAG $ENSURE_LINKS_FLAG",
            block,
        )

    def test_scrape_matrix_uploads_artifacts_instead_of_pushing(self):
        start = self.workflow.index("  scrape:")
        end = self.workflow.index("  finalize:", start)
        block = self.workflow[start:end]

        self.assertNotIn("git commit", block)
        self.assertNotIn("git push", block)
        self.assertIn("Write scrape manifest", block)
        self.assertIn("snapshots_only=${{ github.event.inputs.snapshots_only }}", block)
        self.assertIn("pre_reservation_snapshots=${{ github.event.inputs.pre_reservation_snapshots }}", block)
        self.assertIn("Upload scrape artifact", block)
        self.assertIn("SNAPSHOT_FLAG", block)
        self.assertIn("--pre-reservation-snapshots", block)
        self.assertIn("--snapshots-only", block)
        self.assertIn("if: always()", block)
        self.assertIn("scrape-${{ matrix.tz }}-${{ github.run_id }}-${{ github.run_attempt }}", block)
        self.assertIn("if-no-files-found: error", block)
        self.assertIn("box-office-tracker/data/scrape-manifest/${{ matrix.tz }}.env", block)
        self.assertIn("box-office-tracker/data/seat-counts.csv", block)
        self.assertIn("box-office-tracker/data/pre-reservation-snapshots.csv", block)
        self.assertNotIn("box-office-tracker/data/run-log.md", block)
        self.assertIn("box-office-tracker/data/run-logs", block)
        self.assertIn("box-office-tracker/data/theatre-counts.json", block)

    def test_snapshot_only_runs_bypass_normal_scrape_dedup_guard(self):
        scrape_start = self.workflow.index("  scrape:")
        scrape_end = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:scrape_end]
        start = scrape_block.index("      - name: Dedup guard")
        end = scrape_block.index("      - name: Install dependencies", start)
        block = scrape_block[start:end]

        self.assertIn("scripts/scrape_dedup_guard.py", block)
        self.assertIn("--snapshots-only \"${{ github.event.inputs.snapshots_only }}\"", block)
        self.assertNotIn("pattern=\"data: box office", block)

    def test_collect_links_dedup_guard_requires_canonical_link_file(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]
        start = collect_block.index("      - name: Dedup guard")
        end = collect_block.index("      - name: Install dependencies", start)
        block = collect_block[start:end]

        self.assertIn("scripts/collect_links_dedup_guard.py", block)
        self.assertIn("--tz \"${{ github.event.inputs.tz_group }}\"", block)
        self.assertIn("--force \"${{ github.event.inputs.force }}\"", block)
        self.assertNotIn("git log --since", block)
        self.assertNotIn("pattern=\"data: box office", block)

    def test_pipeline_pins_hosted_runner_image(self):
        """ubuntu-latest moved to 26.04 on 2026-10-31 and Playwright 1.58 cannot
        install Chromium there, failing every Cinemark/Fandango scrape. Keep
        hosted jobs pinned to an image Playwright supports."""
        self.assertNotIn("runs-on: ubuntu-latest", self.workflow)
        self.assertIn("runs-on: ubuntu-24.04", self.workflow)

    def test_collect_links_runs_on_github_hosted_runner(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]

        self.assertIn("runs-on: ubuntu-24.04", collect_block)
        self.assertNotIn("runs-on: [self-hosted, vps]", collect_block)
        self.assertNotIn("/home/gha/actions-runner", collect_block)

    def test_collect_links_resyncs_shared_cache_after_acquiring_lock(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]
        lock_pos = collect_block.index("      - name: Acquire AMC lock")
        resync_pos = collect_block.index("      - name: Re-sync shared Phase 1 cache after lock acquisition")
        phase_pos = collect_block.index("      - name: Phase 1")
        resync_block = collect_block[resync_pos:phase_pos]

        self.assertLess(lock_pos, resync_pos)
        self.assertLess(resync_pos, phase_pos)
        self.assertIn("steps.amc_lock.outputs.acquired == 'true'", resync_block)
        self.assertIn("git fetch origin main", resync_block)
        self.assertIn("git reset --hard origin/main", resync_block)

    def test_collect_links_commits_shared_cache_before_releasing_lock(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]
        phase_pos = collect_block.index("      - name: Phase 1")
        commit_pos = collect_block.index("      - name: Commit showtime links")
        release_pos = collect_block.index("      - name: Release AMC lock")
        upload_pos = collect_block.index("      - name: Upload Phase 1 logs")
        commit_block = collect_block[commit_pos:release_pos]

        self.assertLess(phase_pos, commit_pos)
        self.assertLess(commit_pos, release_pos)
        self.assertLess(release_pos, upload_pos)
        self.assertIn("steps.amc_lock.outputs.acquired == 'true'", commit_block)
        self.assertIn("git push", commit_block)

    def test_finalize_downloads_merges_and_commits_once(self):
        start = self.workflow.index("  finalize:")
        # The finalize JOB only. The slice used to run on to `calibrate:` and so
        # swept in scrape-fandango, whose log-only upload is now best-effort.
        end = self.workflow.index("\n  scrape-fandango:", start)
        block = self.workflow[start:end]

        self.assertIn("Download scrape artifacts", block)
        self.assertIn("uses: actions/download-artifact@v4", block)
        # The core finalize write path (merge -> predict -> commit -> push) must
        # fail loudly. Only the best-effort word-of-mouth fetches (Rotten
        # Tomatoes reviews + Wikipedia anticipation), which run before predict,
        # may swallow errors so a flaky external API can't block the prediction
        # commit. Assert nothing from predict onward is continue-on-error, and
        # that the only such steps are those two known fetches.
        self.assertNotIn(
            "continue-on-error: true",
            block[block.index("python predict.py"):],
        )
        # 3 = the best-effort fetches: RT reviews, Wikipedia anticipation, and
        # The Numbers daily actuals (same-week anchors, 2026-08-31). The
        # completeness watchdog deliberately does NOT use continue-on-error —
        # that would swallow its own crash; it keeps finalize green via an
        # `|| echo ::error::` arm that makes a dead watchdog visible instead.
        self.assertEqual(block.count("continue-on-error: true"), 3)
        self.assertIn("watchdog CRASHED", block)
        self.assertIn("pattern: scrape-*", block)
        self.assertIn("python scripts/merge_scrape_artifacts.py data/scrape-artifacts", block)
        self.assertIn('python scripts/clean_canonical_data.py --repo-root "$GITHUB_WORKSPACE"', block)
        self.assertLess(
            block.index("python scripts/clean_canonical_data.py"),
            block.index("python predict.py"),
        )
        self.assertIn("--summary-file /tmp/box-office-merge-summary.json", block)
        self.assertIn("git status --short --", block)
        self.assertIn("box-office-tracker/data/seat-counts.csv", block)
        self.assertIn("box-office-tracker/data/pre-reservation-snapshots.csv", block)
        self.assertIn("box-office-tracker/data/polymarket-markets.csv", block)
        self.assertIn("box-office-tracker/data/run-logs", block)
        self.assertIn("row_changes=$(python3 -c", block)
        self.assertIn(
            '"seat_added", "seat_metadata_updated", "pre_reservation_added", "polymarket_added"',
            block,
        )
        self.assertIn(
            "No canonical seat, snapshot, market rows, or seat metadata were merged",
            block,
        )
        self.assertIn("scripts/stage_finalize_outputs.py", block)
        self.assertNotIn("git add box-office-tracker/data/seat-counts.csv \\", block)
        self.assertIn("data: box office scrape merge + predictions", block)

    def test_all_amc_touching_jobs_use_lock_and_release_it(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        finalize_start = self.workflow.index("  finalize:")
        collect_block = self.workflow[collect_start:scrape_start]
        scrape_block = self.workflow[scrape_start:finalize_start]

        for block in (collect_block, scrape_block):
            self.assertIn("      - name: Acquire AMC lock", block)
            self.assertIn("scripts/amc_lock.py acquire", block)
            self.assertIn("      - name: Release AMC lock", block)
            self.assertIn("scripts/amc_lock.py release", block)
            self.assertIn("steps.amc_lock.outputs.acquired == 'true'", block)

    def test_scrape_matrix_is_serialized_for_strict_zero_amc_overlap(self):
        scrape_start = self.workflow.index("  scrape:")
        finalize_start = self.workflow.index("  finalize:", scrape_start)
        scrape_block = self.workflow[scrape_start:finalize_start]

        self.assertIn("max-parallel: 1", scrape_block)

    def test_collect_links_retries_once_under_same_lock(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]
        phase_start = collect_block.index("      - name: Phase 1")
        release_start = collect_block.index("      - name: Release AMC lock", phase_start)
        phase_block = collect_block[phase_start:release_start]

        self.assertIn("retrying once under the same AMC lock", phase_block)
        self.assertEqual(2, phase_block.count("python3 scraper.py --collect-links"))

    def test_collect_links_has_full_weekend_runtime_budget(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]
        phase_start = collect_block.index("      - name: Phase 1")
        release_start = collect_block.index("      - name: Release AMC lock", phase_start)
        phase_block = collect_block[phase_start:release_start]

        self.assertIn("timeout-minutes: 190", phase_block)  # 2026-09-10: 120m lock wait + 190m step + buffers = 360m cap
        self.assertIn("PHASE1_FULL_WEEKEND_LINKS: 'true'", phase_block)
        self.assertIn("PHASE1_DEADLINE_SEC: '7200'", phase_block)
        self.assertIn("PHASE1_MIN_FRESH_LINK_RATIO: '0.90'", phase_block)
        self.assertIn("PHASE1_MAX_THEATRE_DATE_VISITS: '2000'", phase_block)

    def test_phase1_commit_stages_required_outputs_without_optional_masking(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        collect_block = self.workflow[collect_start:scrape_start]
        commit_start = collect_block.index("      - name: Commit showtime links")
        commit_block = collect_block[commit_start:]

        self.assertIn("git add box-office-tracker/data/showtime-links.json", commit_block)
        self.assertIn("git add box-office-tracker/data/theatre-counts.json", commit_block)
        self.assertIn('if [ -f "box-office-tracker/data/polymarket-markets.csv" ]; then', commit_block)
        self.assertNotIn("box-office-tracker/data/polymarket-markets.csv 2>/dev/null || true", commit_block)

    def test_lock_acquire_steps_outlive_their_own_wait(self):
        # audit-13: collect-links waited 7200s inside a 90-minute step and died
        # at 90 min while a full-universe snapshot slot held the lock ~2h50.
        for job, nxt in (("  collect-links:", "  scrape:"), ("  scrape:", "  finalize:")):
            start = self.workflow.index(job)
            block = self.workflow[start:self.workflow.index(nxt, start + 1)]
            acquire = block.index("amc_lock.py acquire")
            step_start = block.rfind("      - name:", 0, acquire)
            step = block[step_start:acquire]
            step_timeout = int(re.search(r"timeout-minutes: (\d+)", step).group(1))
            wait_min = int(re.search(r"--wait-seconds (\d+)", block[acquire:]).group(1)) // 60
            self.assertGreaterEqual(step_timeout, wait_min + 5, f"{job.strip()} acquire step {step_timeout}m < wait {wait_min}m")

    def test_amc_lock_wait_budget_fits_job_timeouts(self):
        collect_start = self.workflow.index("  collect-links:")
        scrape_start = self.workflow.index("  scrape:")
        finalize_start = self.workflow.index("  finalize:")
        collect_block = self.workflow[collect_start:scrape_start]
        scrape_block = self.workflow[scrape_start:finalize_start]

        collect_timeout = int(re.search(r"timeout-minutes: (\d+)", collect_block).group(1))
        scrape_timeout = int(re.search(r"timeout-minutes: (\d+)", scrape_block).group(1))
        collect_wait = int(re.search(r"--wait-seconds (\d+)", collect_block).group(1)) // 60
        scrape_wait = int(re.search(r"--wait-seconds (\d+)", scrape_block).group(1)) // 60

        collect_phase_start = collect_block.index("      - name: Phase 1")
        collect_release_start = collect_block.index("      - name: Release AMC lock", collect_phase_start)
        collect_phase_block = collect_block[collect_phase_start:collect_release_start]
        scrape_phase_start = scrape_block.index("      - name: Phase 2")
        scrape_release_start = scrape_block.index("      - name: Release AMC lock", scrape_phase_start)
        scrape_phase_block = scrape_block[scrape_phase_start:scrape_release_start]

        collect_phase_timeout = int(re.search(r"timeout-minutes: (\d+)", collect_phase_block).group(1))
        scrape_phase_timeout = int(re.search(r"timeout-minutes: (\d+)", scrape_phase_block).group(1))

        cleanup_buffer_minutes = 20
        dependency_install_buffer_minutes = 30
        self.assertLessEqual(collect_timeout, 360)
        self.assertLessEqual(scrape_timeout, 360)
        self.assertLessEqual(
            collect_wait
            + collect_phase_timeout
            + cleanup_buffer_minutes
            + dependency_install_buffer_minutes,
            collect_timeout,
        )
        self.assertLessEqual(
            scrape_wait
            + scrape_phase_timeout
            + cleanup_buffer_minutes
            + dependency_install_buffer_minutes,
            scrape_timeout,
        )

    def test_calibration_commit_stages_required_file_before_optional_freezes(self):
        start = self.workflow.index("  calibrate:")
        block = self.workflow[start:]

        self.assertIn("git add box-office-tracker/data/calibration.json", block)
        self.assertIn('compgen -G "box-office-tracker/data/calibration-freezes/*.json"', block)
        self.assertNotIn(
            "git add box-office-tracker/data/calibration.json \\\n"
            "                  box-office-tracker/data/calibration-freezes/*.json",
            block,
        )

    def test_every_pipeline_run_kicks_the_scheduler(self):
        # 2026-11-08: GitHub dropped ~90% of the scheduler's cron ticks; the
        # pipeline re-dispatches it from inside GitHub as a third heartbeat.
        wf = self.workflow
        start = wf.index("  kick-scheduler:")
        block = wf[start: wf.index("  collect-links:", start)]
        self.assertIn("actions: write", block)
        self.assertIn("gh workflow run box-office-scheduler.yml", block)
        self.assertIn("-lt 600", block)                      # no pile-up of pending ticks
        self.assertIn("github.event_name == 'workflow_dispatch'", block)
        self.assertNotIn("needs:", block)                    # fires at run start, not after 5h of legs

    def test_scheduler_self_chains_without_the_vps(self):
        # 2026-12-09: with the VPS watchdog retired, GitHub ran 4-6 cron ticks
        # a day and 53 of 65 slots on 12-08 were never dispatched. Each
        # scheduler run must dispatch its successor, even if dispatching failed.
        sch = self.scheduler
        start = sch.index("Self-chain the next scheduler tick")
        block = sch[start:]
        self.assertIn("if: always() && env.DRY_RUN != 'true'", block)
        self.assertIn("gh workflow run box-office-scheduler.yml", block)
        self.assertIn("GH_TOKEN: ${{ github.token }}", block)
        self.assertIn('select(.status=="queued"', block)       # no pile-up
        sleep = int(re.search(r"SELF_CHAIN_SLEEP_SECONDS:-(\d+)", block).group(1))
        self.assertTrue(300 <= sleep <= 1200, sleep)             # ~1 tick / 15 min
        timeout = int(re.search(r"timeout-minutes: (\d+)", sch).group(1))
        self.assertGreater(timeout * 60, sleep + 300)            # job outlives the sleep

    def test_github_native_scheduler_dispatches_all_production_slots(self):
        scheduler = self.scheduler
        script = self.scheduler_script

        self.assertIn("name: Box Office Scheduler", scheduler)
        # 2026-11-08: GitHub serviced 3-5 of 48 daily `*/30` ticks for two
        # weeks; off-peak minutes, several entries, and never :00/:30.
        crons = re.findall(r"- cron: '([^']+)'", scheduler)
        self.assertGreaterEqual(len(crons), 2, crons)
        minutes = sorted({int(m) for c in crons for m in c.split()[0].split(",")})
        self.assertGreaterEqual(len(minutes), 8, minutes)
        self.assertFalse({0, 30} & set(minutes), minutes)
        self.assertLessEqual(max(b - a for a, b in zip(minutes, minutes[1:] + [minutes[0] + 60])), 15, minutes)
        for c in crons:
            self.assertEqual(c.split()[1:], ["*", "*", "*", "*"], c)
        self.assertIn("actions: write", scheduler)
        self.assertIn("contents: read", scheduler)
        self.assertIn("box-office-scheduler", scheduler)
        self.assertIn("GITHUB_TOKEN: ${{ github.token }}", scheduler)
        self.assertIn("TARGET_WORKFLOW: box-office-pipeline.yml", scheduler)
        self.assertIn("TARGET_REF: main", scheduler)
        self.assertIn("LOOKBACK_MINUTES", scheduler)
        self.assertIn("actions/checkout@v4", scheduler)
        self.assertIn("schedule_box_office_pipeline.py", scheduler)
        self.assertIn("--mode primary", scheduler)
        self.assertIn("recent_pipeline_run_exists", script)
        self.assertIn("scheduled_display_title", script)
        self.assertIn("schedule_slot", script)
        self.assertIn("schedule_mode", script)
        self.assertIn("display_title", script)
        self.assertIn("/dispatches", script)

        for slot in (
            "collect-links ET 13Z",
            "collect-links CT 15Z",
            "collect-links PT 17Z",
            "collect-links ET 19Z",
            "collect-links CT 21Z",
            "collect-links PT 23Z",
            "snapshot 02:30Z",
            "regular scrape 07Z",
            "calibrate Wednesday 12Z",
        ):
            self.assertIn(slot, script)

        # Collect-links runs Mon-Wed (early slots also Thursday); AMC snapshot
        # slots cover Mon-Wed pre-opening days, Fandango stays weekend-only.
        self.assertIn("frozenset({1, 2, 3})", script)
        self.assertIn("frozenset({1, 2, 3, 4})", script)
        self.assertIn("frozenset({0, 2, 3, 4, 5, 6})", script)
        self.assertIn("frozenset({0, 1, 2, 3, 4, 5, 6})", script)
        self.assertIn("frozenset({0, 4, 5, 6})", script)
        self.assertIn("frozenset({0, 1, 5, 6})", script)
        self.assertIn("frozenset({3})", script)
        self.assertIn('"pre_reservation_snapshots": snapshots', script)
        self.assertIn('"snapshots_only": snapshots_only', script)
        self.assertNotIn("GH_TOKEN_FILE", scheduler)

    def test_pipeline_declares_github_scheduler_as_primary(self):
        header = self.workflow[: self.workflow.index("permissions:")]

        self.assertIn(".github/workflows/box-office-scheduler.yml", header)
        self.assertIn("short-lived workflow token", header)
        self.assertIn("watchdog fallback", header)
        self.assertIn("missed a slot after a grace window", header)

    def test_repo_contains_vps_watchdog_fallback_for_snapshot_schedule(self):
        dispatcher = DISPATCHER.read_text()
        cron = CRON_EXAMPLE.read_text()

        self.assertIn("gh workflow run", dispatcher)
        self.assertIn("WORKFLOW_FILE:-box-office-pipeline.yml", dispatcher)
        self.assertIn("GH_TOKEN_FILE", dispatcher)
        self.assertIn("pre_reservation_snapshots=true", dispatcher)
        self.assertIn("snapshots_only=true", dispatcher)
        self.assertIn("snapshot", cron)
        self.assertIn('"$DISPATCH" snapshot', cron)
        self.assertIn(
            "DISPATCH=/opt/box-office-tracker/box-office-tracker/scripts/dispatch_box_office_pipeline.sh",
            cron,
        )
        self.assertNotIn("DISPATCH=$REPO_DIR", cron)
        self.assertIn("GH_TOKEN_FILE=/root/box-office-dispatch/.env", cron)
        self.assertIn("Primary scheduling lives in .github/workflows/box-office-scheduler.yml", cron)
        self.assertIn("not the old blind cron", cron)
        self.assertIn("dispatches a slot after the primary scheduler missed it", cron)
        self.assertIn("WATCHDOG=/opt/box-office-tracker/box-office-tracker/scripts/schedule_box_office_pipeline.py", cron)
        # 2026-09-27: GitHub's */30 cron fired only every 3-5 h, so the watchdog
        # is the real dispatcher — every 5 min with a 5-min grace (was :10/:40
        # with 30 min, i.e. slots ran ~45 min late). Dedup on existing runs
        # still prevents double dispatch.
        self.assertIn("*/5 * * * *", cron)
        self.assertIn("--mode watchdog", cron)
        self.assertIn("--lookback-minutes 240", cron)
        self.assertIn("--fallback-grace-minutes 5", cron)
        self.assertIn("--token-env GH_TOKEN", cron)
        self.assertIn("git -C \"$REPO_DIR\" pull --ff-only origin main", cron)
        self.assertIn("Tuesday full-weekend mode targets the upcoming", cron)
        self.assertIn("Wednesday repeats are fallback", cron)
        self.assertIn("looks back to Tuesday on Wednesdays", cron)
        self.assertIn("# 0 13 * * 2,3", cron)
        self.assertIn("# 0 15 * * 2,3", cron)
        self.assertIn("# 0 17 * * 2,3", cron)
        self.assertIn("# 0 19 * * 2,3", cron)
        self.assertIn("# 0 21 * * 2,3", cron)
        self.assertIn("# 0 23 * * 2,3", cron)
        self.assertNotIn("0 21 * * 0,3,4,5,6", cron)
        self.assertNotIn("0 23 * * 0,3,4,5,6", cron)
        self.assertNotIn("0 1 * * 0,1,4,5,6", cron)
        self.assertIn("# 30 2 * * 0,4,5,6", cron)
        self.assertNotIn("# 30 2 * * 0,1,4,5,6", cron)
        self.assertIn("# 0 7 * * 0,1,5,6", cron)
        self.assertNotIn("0 7 * * 0,1,4,5,6", cron)
        self.assertIn("using Tuesday's committed Phase 1 cache", cron)
        self.assertIn("# 0 12 * * 3", cron)
        self.assertNotIn("0 12 * * 2", cron)
        self.assertNotIn("0 14 * * 2", cron)
        self.assertNotIn("30 22", cron)
        self.assertNotIn("30 18", cron)
        self.assertIn("phase=scrape", cron)
        self.assertIn("phase=collect-links", cron)
        self.assertNotIn(" MT ", cron)
        self.assertNotIn("4-0", cron)
        self.assertNotIn("5-1", cron)
        active_commands = [
            line for line in cron.splitlines()
            if re.match(r"^[0-9*]", line) and "--mode watchdog" not in line
        ]
        self.assertEqual([], active_commands)

    def test_vps_dispatcher_dedupes_duplicate_dispatch_slots(self):
        dispatcher = DISPATCHER.read_text()

        self.assertIn("DISPATCH_STATE_DIR", dispatcher)
        self.assertIn("DISPATCH_DEDUP_WINDOW_SEC", dispatcher)
        self.assertIn("run_once_per_slot", dispatcher)
        self.assertIn("slot_key_for", dispatcher)
        self.assertIn(".lockdir", dispatcher)
        self.assertIn('mkdir "$lock_dir"', dispatcher)
        self.assertIn("duplicate slot already active", dispatcher)
        self.assertIn("recent dispatch already sent", dispatcher)
        self.assertIn('run_once_per_slot "$mode" "ALL"', dispatcher)
        self.assertIn('run_once_per_slot "$mode" "$tz"', dispatcher)


if __name__ == "__main__":
    unittest.main()

    def test_finalize_runs_the_completeness_watchdog_informationally(self):
        """Green-but-empty lanes must trip a volume watchdog, and the watchdog
        itself must never be able to fail finalize (continue-on-error)."""
        start = self.workflow.index("  finalize:")
        end = self.workflow.index("  calibrate:", start)
        block = self.workflow[start:end]
        self.assertIn("capture_completeness.py", block)
        i = block.index("capture_completeness.py")
        self.assertIn("continue-on-error: true", block[max(0, i - 700):i])


class MovieMetadataAutoFillTest(unittest.TestCase):
    """2026-10-03: metadata fill was a manual step; now every finalize runs it."""

    def test_finalize_fills_metadata_before_predictions_and_stages_the_file(self):
        yml = WORKFLOW.read_text() if "WORKFLOW" in globals() else (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "box-office-pipeline.yml").read_text()
        i = yml.index("fill_movie_metadata.py --tracked --write")
        fin = yml.index("  finalize:")
        inst = yml.index("- name: Install dependencies", fin)
        gen = yml.index("- name: Generate predictions", fin)
        # 2026-10-10: it ran BEFORE the install for a week, failed on
        # `import scraper` every time, and the fallback hid it as a warning.
        self.assertLess(inst, i)
        self.assertLess(i, gen)
        sfo = (Path(__file__).resolve().parents[1] / "scripts" / "stage_finalize_outputs.py").read_text()
        self.assertIn("box-office-tracker/data/movie-metadata.csv", sfo)
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import fill_movie_metadata as F
        self.assertTrue(callable(F.tracked_films))



def workflow_structure_violations(yaml_text):
    """Pure: the GitHub-side parse errors PyYAML cannot see. 2026-10-10: a
    duplicated block of finalize steps (second `id: finalize_guard`) parsed as
    YAML but GitHub rejected every dispatch for 7 hours."""
    import re
    import yaml
    out = []
    for job, spec in (yaml.safe_load(yaml_text).get("jobs") or {}).items():
        names, ids = [], []
        seen = set()
        for step in spec.get("steps", []) or []:
            if step.get("name"):
                names.append(step["name"])
            text = " ".join(str(step.get(k, "")) for k in ("if", "run", "with", "env"))
            for ref in set(re.findall(r"steps\.([A-Za-z0-9_\-]+)\.", text)):
                if ref not in seen:
                    out.append(f"{job}: '{step.get('name')}' references steps.{ref} before it is defined")
            if step.get("id"):
                if step["id"] in ids:
                    out.append(f"{job}: duplicate step id '{step['id']}'")
                ids.append(step["id"])
                seen.add(step["id"])
        for n in {n for n in names if names.count(n) > 1}:
            out.append(f"{job}: duplicate step name '{n}'")
    return out


class WorkflowStructureTest(unittest.TestCase):
    def test_live_workflow_has_no_structural_violations(self):
        self.assertEqual([], workflow_structure_violations(WORKFLOW.read_text()))

    def test_detects_the_2026_10_10_duplication(self):
        broken = """
jobs:
  finalize:
    steps:
      - name: Guard
        id: finalize_guard
        run: echo
      - name: Predict
        if: steps.finalize_guard.outputs.go == 'true'
        run: echo
      - name: Guard
        id: finalize_guard
        run: echo
      - name: Early
        if: steps.later.outputs.x == '1'
        run: echo
      - name: Later
        id: later
        run: echo
"""
        v = workflow_structure_violations(broken)
        self.assertTrue(any("duplicate step id 'finalize_guard'" in x for x in v), v)
        self.assertTrue(any("duplicate step name 'Guard'" in x for x in v), v)
        self.assertTrue(any("references steps.later before" in x for x in v), v)


class InstallStepTimeoutTest(unittest.TestCase):
    """2026-11-01: `playwright install --with-deps` hung for 6 h on the 22:30Z
    CT leg; the job timed out as cancelled, finalize skipped, the run's
    other legs were discarded."""

    def test_long_jobs_bound_their_dependency_install(self):
        workflow = WORKFLOW.read_text()
        for job, nxt in (("  collect-links:", "  scrape:"), ("  scrape:", "  finalize:")):
            start = workflow.index(job)
            block = workflow[start:workflow.index(nxt, start + 1)]
            install = block.index("      - name: Install dependencies")
            step = block[install:block.index("      - name:", install + 1)]
            m = re.search(r"timeout-minutes: (\d+)", step)
            self.assertIsNotNone(m, f"{job.strip()} install step has no timeout")
            self.assertLessEqual(int(m.group(1)), 30, job)


class PlaywrightAptFallbackTest(unittest.TestCase):
    """2026-11-11 14:07-16:23Z: the runner's Ubuntu mirror stopped resolving
    (apt exit 100), so every `playwright install --with-deps` step failed and
    the fandango 14Z, cinemark 14:20Z, snapshot 14:30Z and amc bridge 15Z
    slots were lost. Runner images already carry Chrome's libraries, so a
    browser-only install must be the fallback on every install step."""

    def test_every_with_deps_install_falls_back_to_browser_only(self):
        for line in WORKFLOW.read_text().splitlines():
            s = line.strip()
            if not re.match(r"python3? -m playwright install chromium --with-deps", s):
                continue
            if s.endswith("2>&1;") or ">/dev/null 2>&1;" in s:
                continue  # probe-chains diagnostics: failure is already ignored
            self.assertRegex(s, r"--with-deps \|\| python3? -m playwright install chromium$", s)
