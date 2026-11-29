"""Tests for tools/checkout_sync.py (T-6356): the per-seat, consume-independent ff-only sync.

Fixtures are a tmp bare origin plus tmp clones only (real git, no seat-home reads, nothing
that touches the real checkout), so they pass on CI. The pin store is a tmp path too.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _git_utils, checkout_sync, manifest_pin, seat_state

_TMP: tempfile.TemporaryDirectory | None = None
_COUNTER = 0
_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
}


def setUpModule() -> None:
    global _TMP
    _TMP = tempfile.TemporaryDirectory(prefix="checkout-sync-test-")


def tearDownModule() -> None:
    if _TMP is not None:
        _TMP.cleanup()


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                         env=_GIT_ENV, check=False)
    if check and res.returncode != 0:
        raise AssertionError(f"git {args} failed: {res.stderr}")
    return res.stdout.strip()


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"edit {name}")


class Fixture:
    """origin.git + a pusher clone (advances origin) + the seat clone under test."""

    def __init__(self) -> None:
        global _COUNTER
        _COUNTER += 1
        self.base = Path(_TMP.name) / f"case{_COUNTER}"
        self.base.mkdir()
        self.origin = self.base / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
                       check=True, env=_GIT_ENV)
        self.pusher = self.base / "pusher"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.pusher)],
                       check=True, capture_output=True, env=_GIT_ENV)
        _git(self.pusher, "checkout", "-q", "-B", "main")
        _commit(self.pusher, "repos.yaml", "version: 1\n")
        _commit(self.pusher, "a.txt", "a\n")
        _git(self.pusher, "push", "-q", "origin", "main")
        self.seat = self.base / "seat"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.seat)],
                       check=True, capture_output=True, env=_GIT_ENV)
        self.state = self.base / "state" / "checkout_sync.json"
        self.pin = self.base / "pin" / "repos.yaml.pin"
        self.lockfile = self.base / "ops.lock"

    def advance(self, name: str = "b.txt", text: str = "b\n") -> None:
        _commit(self.pusher, name, text)
        _git(self.pusher, "push", "-q", "origin", "main")

    def head(self) -> str:
        return _git(self.seat, "rev-parse", "HEAD")

    def origin_head(self) -> str:
        return _git(self.origin, "rev-parse", "main")

    def run(self, **kw):
        kw.setdefault("held_fn", lambda persona: None)
        kw.setdefault("lock_timeout", 2.0)
        with mock.patch.dict(os.environ, {_git_utils._GIT_MUTATION_LOCK_ENV: str(self.lockfile)}):
            return checkout_sync.run_sync(
                self.seat, persona="artisan", state_path=self.state, pin_path=self.pin, **kw)

    def fire(self, n: int, **kw):
        return [self.run(**kw) for _ in range(n)]


class SyncOutcomes(unittest.TestCase):
    def test_current_clone_is_a_noop(self) -> None:
        fx = Fixture()
        before = fx.head()
        res = fx.run()
        self.assertEqual((res.code, res.kind), (0, "current"))
        self.assertEqual(fx.head(), before)

    def test_missing_clone_is_soft_not_a_traceback(self) -> None:
        fx = Fixture()
        res = checkout_sync.run_sync(fx.base / "nope", persona="artisan", state_path=fx.state,
                                     pin_path=fx.pin, held_fn=lambda p: None)
        self.assertEqual((res.code, res.kind), (3, "missing"))

    def test_not_a_git_dir_is_soft(self) -> None:
        fx = Fixture()
        plain = fx.base / "plain"
        plain.mkdir()
        res = checkout_sync.run_sync(plain, persona="artisan", state_path=fx.state,
                                     pin_path=fx.pin, held_fn=lambda p: None)
        self.assertEqual((res.code, res.kind), (3, "missing"))

    def test_stale_clone_is_fast_forwarded_to_origin(self) -> None:
        fx = Fixture()
        for i in range(5):
            fx.advance(f"f{i}.txt")
        res = fx.run()
        self.assertEqual((res.code, res.kind), (0, "advanced"))
        self.assertEqual(fx.head(), fx.origin_head())
        # what fleet_clone_currency_check measures: seat HEAD..origin/main == 0
        self.assertEqual(_git(fx.seat, "rev-list", "--count", f"{fx.head()}..origin/main"), "0")

    def test_dirty_tracked_file_refuses_and_is_untouched(self) -> None:
        fx = Fixture()
        fx.advance()
        (fx.seat / "a.txt").write_text("local edit\n", encoding="utf-8")
        before = fx.head()
        res = fx.run()
        self.assertEqual((res.code, res.kind), (4, "dirty"))
        self.assertEqual(fx.head(), before)
        self.assertEqual((fx.seat / "a.txt").read_text(encoding="utf-8"), "local edit\n")

    def test_staged_change_refuses(self) -> None:
        fx = Fixture()
        fx.advance()
        (fx.seat / "a.txt").write_text("staged\n", encoding="utf-8")
        _git(fx.seat, "add", "a.txt")
        self.assertEqual(fx.run().kind, "dirty")

    def test_untracked_file_alone_does_not_block(self) -> None:
        fx = Fixture()
        fx.advance()
        (fx.seat / "scratch.txt").write_text("x", encoding="utf-8")
        self.assertEqual(fx.run().kind, "advanced")
        self.assertEqual(fx.head(), fx.origin_head())

    def test_untracked_file_in_the_way_of_the_merge_is_a_refusal_not_a_traceback(self) -> None:
        fx = Fixture()
        fx.advance("b.txt", "from origin\n")
        (fx.seat / "b.txt").write_text("untracked collision\n", encoding="utf-8")
        before = fx.head()
        res = fx.run()
        self.assertEqual(res.code, 4)
        self.assertEqual(res.kind, "merge_refused")
        self.assertEqual(fx.head(), before)
        self.assertEqual((fx.seat / "b.txt").read_text(encoding="utf-8"), "untracked collision\n")

    def test_non_ff_local_commit_refuses_without_rewrite(self) -> None:
        fx = Fixture()
        _commit(fx.seat, "local.txt", "local\n")
        fx.advance()
        before = fx.head()
        res = fx.run()
        self.assertEqual((res.code, res.kind), (4, "non_ff"))
        self.assertEqual(fx.head(), before)

    def test_local_ahead_only_is_refused_as_ahead_and_feeds_the_streak(self) -> None:
        fx = Fixture()
        _commit(fx.seat, "local.txt", "local\n")
        before = fx.head()
        self.assertEqual([(r.code, r.kind) for r in fx.fire(3)], [(4, "ahead"), (4, "ahead"), (6, "ahead")])
        self.assertEqual(fx.head(), before)

    def test_ahead_clone_does_not_refresh_the_pin(self) -> None:
        fx = Fixture()
        manifest_pin.refresh_pin(repo_root=fx.seat, pin_path=fx.pin)
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        _git(fx.seat, "pull", "-q", "--ff-only")
        _commit(fx.seat, "local.txt", "local\n")
        res = fx.run()
        self.assertEqual(res.kind, "ahead")
        self.assertFalse(res.pin_refreshed)

    def test_merge_in_progress_is_refused_by_git_as_merge_refused(self) -> None:
        fx = Fixture()
        fx.advance()
        git_dir = Path(_git(fx.seat, "rev-parse", "--absolute-git-dir"))
        (git_dir / "MERGE_HEAD").write_text(fx.origin_head() + "\n", encoding="utf-8")
        before = fx.head()
        res = fx.run()
        self.assertEqual((res.code, res.kind), (4, "merge_refused"))
        self.assertEqual(fx.head(), before)

    def test_off_main_branch_is_refused_and_not_advanced(self) -> None:
        fx = Fixture()
        _git(fx.seat, "checkout", "-q", "-b", "agent/x")
        fx.advance()
        before = fx.head()
        res = fx.run()
        self.assertEqual((res.code, res.kind), (4, "off_main"))
        self.assertEqual(fx.head(), before)

    def test_detached_head_is_refused(self) -> None:
        fx = Fixture()
        _git(fx.seat, "checkout", "-q", "--detach")
        self.assertEqual(fx.run().kind, "off_main")

    def test_rebase_in_progress_is_refused(self) -> None:
        fx = Fixture()
        fx.advance()
        git_dir = Path(_git(fx.seat, "rev-parse", "--absolute-git-dir"))
        (git_dir / "rebase-merge").mkdir()
        before = fx.head()
        res = fx.run()
        self.assertEqual((res.code, res.kind), (4, "rebase_in_progress"))
        self.assertEqual(fx.head(), before)

    def test_repeated_fire_is_idempotent(self) -> None:
        fx = Fixture()
        fx.advance()
        first, second = fx.fire(2)
        self.assertEqual(first.kind, "advanced")
        self.assertEqual((second.code, second.kind), (0, "current"))
        self.assertEqual(fx.head(), fx.origin_head())


class LockAndHold(unittest.TestCase):
    def test_busy_mutation_lock_is_soft_and_leaves_the_clone_alone(self) -> None:
        fx = Fixture()
        fx.advance()
        before = fx.head()
        fx.lockfile.touch()
        with open(fx.lockfile, "w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            res = fx.run(lock_timeout=0.3)
        self.assertEqual((res.code, res.kind), (3, "lock_busy"))
        self.assertEqual(fx.head(), before)
        # the next fire, with the lock free, catches up
        self.assertEqual(fx.run().kind, "advanced")

    def test_maintenance_hold_skips_without_touching_or_counting(self) -> None:
        fx = Fixture()
        fx.advance()
        before = fx.head()
        res = fx.run(held_fn=lambda persona: "maintenance")
        self.assertEqual((res.code, res.kind), (0, "held"))
        self.assertEqual(fx.head(), before)
        self.assertFalse(fx.state.exists())

    def test_default_hold_check_ignores_deep_sleep(self) -> None:
        """F-14: a deep-sleeping seat is exactly the one that must keep syncing."""
        e = seat_state.EffectiveSeatState(
            state=seat_state.STATE_DEEP_SLEEP, intake_blocked=True, launch_blocked=False,
            remediation_vetoed=True, expected_down=True, sources=(seat_state.SRC_SEAT_STATE,),
            owner=None, reason=None, expires=None, fault=None)
        with mock.patch.object(seat_state, "effective_for", return_value=e):
            self.assertIsNone(checkout_sync.held_reason("mason"))

    def test_default_hold_check_honours_maintenance_and_oom(self) -> None:
        for src in (seat_state.SRC_MAINTENANCE, seat_state.SRC_OOM):
            e = seat_state.EffectiveSeatState(
                state=seat_state.STATE_ACTIVE, intake_blocked=True, launch_blocked=False,
                remediation_vetoed=False, expected_down=False, sources=(src,),
                owner=None, reason=None, expires=None, fault=None)
            with mock.patch.object(seat_state, "effective_for", return_value=e):
                self.assertEqual(checkout_sync.held_reason("artisan"), src)

    def test_default_hold_check_fails_open(self) -> None:
        with mock.patch.object(seat_state, "effective_for", side_effect=RuntimeError("boom")):
            self.assertIsNone(checkout_sync.held_reason("artisan"))


class ManifestPin(unittest.TestCase):
    def _arm_pin(self, fx: Fixture) -> None:
        manifest_pin.refresh_pin(repo_root=fx.seat, pin_path=fx.pin)

    def test_repos_yaml_change_refreshes_the_pin(self) -> None:
        fx = Fixture()
        self._arm_pin(fx)
        old = fx.pin.read_text()
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        res = fx.run()
        self.assertEqual((res.code, res.kind), (0, "advanced"))
        self.assertTrue(res.pin_refreshed)
        self.assertNotEqual(fx.pin.read_text(), old)
        self.assertTrue(manifest_pin.pin_status(repo_root=fx.seat, pin_path=fx.pin)["worktree_verifies"])

    def test_unrelated_change_leaves_the_pin_alone(self) -> None:
        fx = Fixture()
        self._arm_pin(fx)
        mtime = fx.pin.stat().st_mtime_ns
        fx.advance()
        res = fx.run()
        self.assertFalse(res.pin_refreshed)
        self.assertEqual(fx.pin.stat().st_mtime_ns, mtime)

    def test_stale_pin_on_an_already_current_clone_is_healed(self) -> None:
        """Recovery's hand-pull case: the clone moved, the pin did not."""
        fx = Fixture()
        self._arm_pin(fx)
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        _git(fx.seat, "pull", "-q", "--ff-only")
        res = fx.run()
        self.assertEqual(res.kind, "current")
        self.assertTrue(res.pin_refreshed)
        self.assertTrue(manifest_pin.pin_status(repo_root=fx.seat, pin_path=fx.pin)["worktree_verifies"])

    def test_absent_pin_is_never_bootstrapped(self) -> None:
        fx = Fixture()
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        res = fx.run()
        self.assertFalse(res.pin_refreshed)
        self.assertFalse(fx.pin.exists())

    def test_refused_sync_does_not_touch_the_pin(self) -> None:
        fx = Fixture()
        self._arm_pin(fx)
        old = fx.pin.read_text()
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        (fx.seat / "a.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(fx.run().kind, "dirty")
        self.assertEqual(fx.pin.read_text(), old)

    def test_refresh_failure_is_soft_and_feeds_the_streak(self) -> None:
        fx = Fixture()
        self._arm_pin(fx)
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        boom = manifest_pin.remote_resolve.ManifestIntegrityError("no origin bytes")
        with mock.patch.object(manifest_pin, "refresh_pin", side_effect=boom):
            res = fx.run()
        self.assertEqual((res.code, res.kind), (3, "pin_failed"))
        self.assertEqual(json.loads(fx.state.read_text())["streak"], 1)


class PinTimeout(unittest.TestCase):
    def test_pin_refresh_gets_a_bounded_runner(self) -> None:
        fx = Fixture()
        manifest_pin.refresh_pin(repo_root=fx.seat, pin_path=fx.pin)
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        real = manifest_pin.refresh_pin
        seen = {}

        def spy(**kw):
            seen.update(kw)
            return real(**kw)

        with mock.patch.object(manifest_pin, "refresh_pin", side_effect=spy):
            self.assertTrue(fx.run().pin_refreshed)
        self.assertIs(seen["runner"], checkout_sync._bounded_pin_runner)

    def test_the_bounded_runner_times_out(self) -> None:
        with mock.patch.object(checkout_sync, "PIN_GIT_TIMEOUT", 0.2):
            with self.assertRaises(subprocess.TimeoutExpired):
                checkout_sync._bounded_pin_runner(["sleep", "5"])
        self.assertEqual(checkout_sync._bounded_pin_runner(["true"]), (0, b""))

    def test_a_pin_timeout_is_soft_pin_failed_and_counts_toward_the_streak(self) -> None:
        fx = Fixture()
        manifest_pin.refresh_pin(repo_root=fx.seat, pin_path=fx.pin)
        _commit(fx.pusher, "repos.yaml", "version: 2\n")
        _git(fx.pusher, "push", "-q", "origin", "main")
        boom = subprocess.TimeoutExpired(["git", "fetch"], 60)
        with mock.patch.object(manifest_pin, "refresh_pin", side_effect=boom):
            res = fx.run()
        self.assertEqual((res.code, res.kind), (3, "pin_failed"))
        self.assertEqual(json.loads(fx.state.read_text())["streak"], 1)


class FetchFailureAndStreak(unittest.TestCase):
    def _break_origin(self, fx: Fixture) -> None:
        _git(fx.seat, "remote", "set-url", "origin", str(fx.base / "gone.git"))

    def test_fetch_failure_is_soft(self) -> None:
        fx = Fixture()
        self._break_origin(fx)
        res = fx.run()
        self.assertEqual((res.code, res.kind), (3, "fetch_failed"))

    def test_three_consecutive_fetch_failures_escalate(self) -> None:
        fx = Fixture()
        self._break_origin(fx)
        codes = [r.code for r in fx.fire(4)]
        self.assertEqual(codes, [3, 3, 6, 6])

    def test_refusals_escalate_on_the_third_and_success_resets(self) -> None:
        fx = Fixture()
        fx.advance()
        (fx.seat / "a.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual([r.code for r in fx.fire(3)], [4, 4, 6])
        _git(fx.seat, "checkout", "-q", "--", "a.txt")
        self.assertEqual(fx.run().kind, "advanced")
        self.assertEqual(json.loads(fx.state.read_text())["streak"], 0)
        (fx.seat / "a.txt").write_text("dirty again\n", encoding="utf-8")
        fx.advance("c.txt")
        self.assertEqual(fx.run().code, 4)

    def test_escalation_reports_the_underlying_kind(self) -> None:
        fx = Fixture()
        self._break_origin(fx)
        res = fx.fire(3)[-1]
        self.assertEqual((res.code, res.kind), (6, "fetch_failed"))

    def test_corrupt_state_file_reads_as_empty(self) -> None:
        fx = Fixture()
        fx.state.parent.mkdir(parents=True)
        fx.state.write_text("{not json", encoding="utf-8")
        self._break_origin(fx)
        res = fx.run()
        self.assertEqual(res.code, 3)
        self.assertEqual(json.loads(fx.state.read_text())["streak"], 1)

    def test_state_of_the_wrong_shape_reads_as_empty(self) -> None:
        fx = Fixture()
        fx.state.parent.mkdir(parents=True)
        for junk in ("[]", '{"streak": "many"}', '{"streak": -4}', ""):
            fx.state.write_text(junk, encoding="utf-8")
            self.assertEqual(checkout_sync.load_state(fx.state), {"streak": 0})

    def test_state_write_is_atomic_and_leaves_no_temp_files(self) -> None:
        fx = Fixture()
        self._break_origin(fx)
        fx.fire(2)
        self.assertEqual([p.name for p in fx.state.parent.iterdir()], ["checkout_sync.json"])
        self.assertEqual(oct(fx.state.stat().st_mode & 0o777), "0o600")

    def test_unwritable_state_dir_never_crashes_the_sync(self) -> None:
        fx = Fixture()
        fx.advance()
        blocker = fx.base / "blocker"
        blocker.write_text("a file where a directory should be")
        res = checkout_sync.run_sync(fx.seat, persona="artisan", state_path=blocker / "s.json",
                                     pin_path=fx.pin, held_fn=lambda p: None)
        self.assertEqual(res.kind, "advanced")


class CliAndDefaults(unittest.TestCase):
    def _main(self, argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = checkout_sync.main(argv, **kw)
        return code, out.getvalue(), err.getvalue()

    def test_no_mode_flag_refuses_with_64(self) -> None:
        code, _, err = self._main(["--persona", "artisan"])
        self.assertEqual(code, 64)
        self.assertIn("--apply", err)

    def test_conflicting_modes_refuse_with_64(self) -> None:
        self.assertEqual(self._main(["--persona", "artisan", "--apply", "--dry-run"])[0], 64)

    def test_dry_run_changes_nothing(self) -> None:
        fx = Fixture()
        fx.advance()
        before = fx.head()
        code, out, _ = self._main(
            ["--persona", "artisan", "--dry-run", "--repo-root", str(fx.seat),
             "--state-path", str(fx.state), "--pin-path", str(fx.pin)],
            held_fn=lambda p: None)
        self.assertEqual(code, 0)
        self.assertIn("would", out)
        self.assertEqual(fx.head(), before)
        self.assertFalse(fx.state.exists())

    def test_apply_via_cli_returns_the_outcome_code(self) -> None:
        fx = Fixture()
        fx.advance()
        env = {_git_utils._GIT_MUTATION_LOCK_ENV: str(fx.lockfile)}
        with mock.patch.dict(os.environ, env):
            code, out, _ = self._main(
                ["--persona", "artisan", "--apply", "--repo-root", str(fx.seat),
                 "--state-path", str(fx.state), "--pin-path", str(fx.pin)],
                held_fn=lambda p: None)
        self.assertEqual(code, 0)
        self.assertIn("advanced", out)
        self.assertEqual(fx.head(), fx.origin_head())

    def test_a_crash_inside_the_sync_is_a_soft_exit_not_a_traceback(self) -> None:
        fx = Fixture()
        argv = ["--persona", "artisan", "--apply", "--repo-root", str(fx.seat), "--state-path", str(fx.state)]
        codes = []
        with mock.patch.object(checkout_sync, "run_sync", side_effect=RuntimeError("boom")):
            for _ in range(3):
                code, _, err = self._main(argv)
                codes.append(code)
                self.assertIn("boom", err)
        # a persistent crash builds the streak and escalates like any other bad fire
        self.assertEqual(codes, [3, 3, 6])
        self.assertEqual(json.loads(fx.state.read_text())["last_kind"], "crashed")

    def test_a_crash_inside_a_guard_reaches_exit_6_through_the_real_path(self) -> None:
        fx = Fixture()
        argv = ["--persona", "artisan", "--apply", "--repo-root", str(fx.seat), "--state-path", str(fx.state)]
        boom = subprocess.TimeoutExpired(["git"], 30)
        env = {_git_utils._GIT_MUTATION_LOCK_ENV: str(fx.lockfile)}
        with mock.patch.dict(os.environ, env), mock.patch.object(checkout_sync, "_guard", side_effect=boom):
            codes = [self._main(argv, held_fn=lambda p: None)[0] for _ in range(3)]
        self.assertEqual(codes, [3, 3, 6])

    def test_a_failing_state_record_during_a_crash_still_returns_soft(self) -> None:
        fx = Fixture()
        argv = ["--persona", "artisan", "--apply", "--repo-root", str(fx.seat), "--state-path", str(fx.state)]
        with mock.patch.object(checkout_sync, "run_sync", side_effect=RuntimeError("boom")), \
                mock.patch.object(checkout_sync, "_record", side_effect=OSError("disk")):
            self.assertEqual(self._main(argv)[0], 3)


class PullRepoStrictCwd(unittest.TestCase):
    def test_default_still_targets_repo_root(self) -> None:
        fx = Fixture()
        fx.advance()
        with mock.patch.object(_git_utils, "REPO_ROOT", fx.seat):
            self.assertEqual(_git_utils.pull_repo_strict(), (True, ""))
        self.assertEqual(fx.head(), fx.origin_head())

    def test_explicit_cwd_syncs_that_clone_and_not_repo_root(self) -> None:
        a, b = Fixture(), Fixture()
        a.advance()
        b.advance()
        with mock.patch.object(_git_utils, "REPO_ROOT", b.seat):
            self.assertEqual(_git_utils.pull_repo_strict(a.seat), (True, ""))
        self.assertEqual(a.head(), a.origin_head())
        self.assertNotEqual(b.head(), b.origin_head())

    def test_test_guard_blocks_only_the_real_checkout(self) -> None:
        fx = Fixture()
        fx.advance()
        env = {_git_utils._NO_REAL_REPO_SYNC_ENV: "1"}
        with mock.patch.dict(os.environ, env), mock.patch.object(_git_utils, "REPO_ROOT", fx.seat), \
                mock.patch.object(_git_utils, "_REAL_REPO_ROOT", fx.seat):
            self.assertEqual(_git_utils.pull_repo_strict(), (True, ""))
            self.assertNotEqual(fx.head(), fx.origin_head())  # skipped: it is the "real" repo
            self.assertEqual(_git_utils.pull_repo_strict(fx.base / "pusher"), (True, ""))


class UnitTemplates(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent / "systemd"

    def test_service_passes_an_explicit_mode_and_the_soft_exit_codes(self) -> None:
        text = (self.ROOT / "pantheon-checkout-sync@.service").read_text(encoding="utf-8")
        self.assertIn("tools/checkout_sync.py --apply --persona %i", text)
        self.assertIn("OnFailure=pantheon-unit-failure-alert@%n.service", text)
        self.assertIn("SuccessExitStatus=3 4", text)
        self.assertIn("Type=oneshot", text)

    def test_timer_targets_the_service_and_survives_manager_restarts(self) -> None:
        text = (self.ROOT / "pantheon-checkout-sync@.timer").read_text(encoding="utf-8")
        self.assertIn("Unit=pantheon-checkout-sync@%i.service", text)
        for key in ("OnBootSec=", "OnActiveSec=", "OnUnitActiveSec=10min"):
            self.assertIn(key, text)

    def test_unit_is_not_a_pause_category_so_a_sleeping_seat_keeps_it(self) -> None:
        from tools.germinate.components import harness_manager_run_state as rs
        for unit in ("pantheon-checkout-sync@mason.timer", "pantheon-checkout-sync@mason.service"):
            self.assertIsNone(rs.classify(unit))


if __name__ == "__main__":
    unittest.main()
