"""Tests for stale_worktree_sweeper.py (T-1324b VPS disk-full prevention).

Safety-critical: prove the sweeper removes a worktree ONLY when every guard passes
(non-main, throwaway path, clean tree, merged HEAD) and NEVER an unmerged or dirty
one. git subprocess calls are mocked so no real worktrees are touched.

T-2616: also prove the age guard exempts only KNOWN-young worktrees, never widens
what an old/unmeasurable-age worktree is subject to (guards 3+4 still decide it).
"""
from __future__ import annotations

import getpass
import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tools.stale_worktree_sweeper as sw


def _cp(rc=0, out=""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr="")


class Classify(unittest.TestCase):
    REPO = "/home/claude/echo-prismatic"

    def _classify(self, wt, *, status_out="", status_rc=0, is_ancestor_rc=0,
                  stat_rc=0, stat_out="0", unit_references=()):
        """Drive classify with mocked git status + merge-base + stat(birth) results.

        Default stat_out="0" means "birth unmeasurable" (T-2616 fallback direction)
        so pre-existing tests that don't care about age keep their original guard
        3/4-only behavior.
        """
        def fake_run(user, args, **kw):
            if "status" in args:
                return _cp(status_rc, status_out)
            if "merge-base" in args:
                return _cp(is_ancestor_rc)
            if args[0] == "stat":
                return _cp(stat_rc, stat_out)
            return _cp(0)
        with mock.patch.object(sw, "_run", side_effect=fake_run):
            return sw.classify(
                "claude", self.REPO, wt, unit_references=unit_references
            )

    def _wt(self, path="/tmp/echo-T-1312", main=False, head="abc123"):
        return {"path": path, "head": head, "branch": "refs/heads/x", "main": main}

    def test_main_checkout_kept(self):
        ok, reason = self._classify(self._wt(main=True))
        self.assertFalse(ok)
        self.assertIn("main", reason)

    def test_non_throwaway_path_kept(self):
        ok, reason = self._classify(self._wt(path="/home/claude/echo-prismatic-wt"))
        self.assertFalse(ok)
        self.assertIn("throwaway", reason)

    def test_dirty_worktree_kept(self):
        ok, reason = self._classify(self._wt(), status_out=" M src/main.rs")
        self.assertFalse(ok)
        self.assertIn("dirty", reason)

    def test_unmerged_head_kept(self):
        # merge-base --is-ancestor returns nonzero → HEAD not in main → keep.
        ok, reason = self._classify(self._wt(), is_ancestor_rc=1)
        self.assertFalse(ok)
        self.assertIn("UNMERGED", reason)

    def test_merged_clean_throwaway_removable(self):
        ok, reason = self._classify(self._wt(), status_out="", is_ancestor_rc=0)
        self.assertTrue(ok)
        self.assertIn("merged", reason)

    def test_installed_unit_working_directory_keeps_clean_merged_worktree(self):
        ref = sw.UnitReference(
            manager="user:codex",
            unit="pantheon-inbox-consumer@codex.service",
            working_directory="/tmp/echo-T-1312",
            exec_start="/usr/bin/python3 /tmp/echo-T-1312/tools/inbox_consumer.py",
        )
        ok, reason = self._classify(self._wt(), unit_references=(ref,))
        self.assertFalse(ok)
        self.assertIn("SYSTEMD-REFERENCED", reason)
        self.assertIn("pantheon-inbox-consumer@codex.service", reason)
        self.assertIn("user:codex", reason)

    def test_no_head_kept(self):
        wt = self._wt()
        wt["head"] = None
        ok, reason = self._classify(wt)
        self.assertFalse(ok)
        self.assertIn("no HEAD", reason)

    def test_status_failure_kept(self):
        ok, reason = self._classify(self._wt(), status_rc=128)
        self.assertFalse(ok)
        self.assertIn("status failed", reason)

    # --- T-2616 age guard ---------------------------------------------------

    def test_young_worktree_exempt_even_when_clean_and_merged(self):
        birth = int(time.time() - 5 * 60)  # 5 minutes old, under default 60m
        ok, reason = self._classify(self._wt(), stat_out=str(birth))
        self.assertFalse(ok)
        self.assertIn("too young", reason)

    def test_old_worktree_still_removed(self):
        # Disk-safety must survive the age guard: an OLD clean+merged worktree
        # is removed exactly as before, once past the threshold.
        birth = int(time.time() - 120 * 60)  # 2 hours old, past default 60m
        ok, reason = self._classify(self._wt(), stat_out=str(birth))
        self.assertTrue(ok)
        self.assertIn("merged", reason)

    def test_unmeasurable_age_still_removed_and_warns(self):
        # Unknown age must fall toward the pre-T-2616 safe behavior (still
        # removed if clean+merged), never toward a new silent exemption — but
        # it must be LOUD, so a systemic stat failure doesn't quietly turn the
        # guard into a no-op that reaps fresh worktrees again.
        buf = io.StringIO()
        with redirect_stderr(buf):
            ok, reason = self._classify(self._wt(), stat_rc=1, stat_out="")
        self.assertTrue(ok)
        self.assertIn("merged", reason)
        self.assertIn("WARN", buf.getvalue())
        self.assertIn("unmeasurable", buf.getvalue())

    def test_env_derived_threshold_respected(self):
        # MIN_AGE_MIN is env-derived (PANTHEON_WORKTREE_MIN_AGE_MIN); prove
        # classify() consults the module constant, not a hardcoded default —
        # patched here rather than importlib.reload to avoid bleeding module
        # state into other tests sharing this process (`pytest tools/ -q`).
        birth = int(time.time() - 5 * 60)  # 5 minutes old
        with mock.patch.object(sw, "MIN_AGE_MIN", 2.0):
            ok, reason = self._classify(self._wt(), stat_out=str(birth))
        self.assertTrue(ok)  # 5m now exceeds the lowered 2m threshold
        self.assertIn("merged", reason)


class WorktreeAgeMinutes(unittest.TestCase):
    """T-2616: _worktree_age_minutes reads birth time of `<path>/.git`."""

    def test_computes_minutes_from_birth_epoch(self):
        birth = int(time.time() - 600)  # 10 minutes ago
        with mock.patch.object(sw, "_run", return_value=_cp(0, str(birth))) as run:
            age = sw._worktree_age_minutes("claude", "/tmp/echo-T-1312")
        self.assertIsNotNone(age)
        self.assertAlmostEqual(age, 10.0, delta=0.2)
        run.assert_called_once_with(
            "claude", ["stat", "-c", "%W", "/tmp/echo-T-1312/.git"]
        )

    def test_stat_failure_returns_none(self):
        with mock.patch.object(sw, "_run", return_value=_cp(1, "")):
            self.assertIsNone(sw._worktree_age_minutes("claude", "/tmp/x"))

    def test_zero_birth_returns_none(self):
        # %W == 0 means the filesystem/kernel doesn't expose birth time.
        with mock.patch.object(sw, "_run", return_value=_cp(0, "0")):
            self.assertIsNone(sw._worktree_age_minutes("claude", "/tmp/x"))

    def test_unparsable_stdout_returns_none(self):
        with mock.patch.object(sw, "_run", return_value=_cp(0, "not-a-number")):
            self.assertIsNone(sw._worktree_age_minutes("claude", "/tmp/x"))


class ListWorktrees(unittest.TestCase):
    PORCELAIN = (
        "worktree /home/claude/echo-prismatic\nHEAD aaa\nbranch refs/heads/main\n\n"
        "worktree /tmp/echo-T-1312\nHEAD bbb\nbranch refs/heads/T-1312\n\n"
    )

    def test_parses_and_marks_main(self):
        with mock.patch.object(sw, "_git", return_value=_cp(0, self.PORCELAIN)):
            trees = sw.list_worktrees("claude", "/home/claude/echo-prismatic")
        self.assertEqual(len(trees), 2)
        self.assertTrue(trees[0]["main"])
        self.assertFalse(trees[1]["main"])
        self.assertEqual(trees[1]["path"], "/tmp/echo-T-1312")
        self.assertEqual(trees[1]["head"], "bbb")

    def test_missing_repo_returns_empty(self):
        with mock.patch.object(sw, "_git", return_value=_cp(128, "")):
            self.assertEqual(sw.list_worktrees("claude", "/nope"), [])


def _g(cwd, *args, env_extra=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True, env=env).stdout


class StandaloneCloneGuards(unittest.TestCase):
    """Real git repos in a private mkdtemp tree; a local bare repo is origin."""

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.me = getpass.getuser()
        self.origin = self.root / "origin.git"
        _g(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.root / "seed"
        _g(self.root, "clone", "-q", str(self.origin), str(seed))
        (seed / "a").write_text("a")
        _g(seed, "add", "a")
        _g(seed, "commit", "-qm", "a")
        _g(seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        _g(seed, "checkout", "-qb", "side")
        (seed / "b").write_text("b")
        _g(seed, "add", "b")
        _g(seed, "commit", "-qm", "b")
        _g(seed, "push", "-q", "origin", "side")
        self.clones = self.root / "clones"
        self.clones.mkdir()
        for patcher in (
            mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(self.clones) + "/",)),
            mock.patch.object(sw, "MIN_AGE_MIN", 0.0),
            mock.patch.object(sw, "_process_references", return_value=(False, None)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def clone(self, name):
        path = self.clones / name
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(path))
        return path

    def verdict(self, path, **kw):
        return sw.classify_standalone(self.me, str(path), **kw)

    def assertKept(self, path, needle):
        ok, reason = self.verdict(path)
        self.assertFalse(ok, reason)
        self.assertIn(needle, reason)
        return reason

    def test_clean_pushed_clone_is_removable_candidate(self):
        ok, reason = self.verdict(self.clone("clean"))
        self.assertTrue(ok, reason)

    def test_a_unpushed_commit_on_non_head_branch_is_kept(self):
        c = self.clone("a1")
        _g(c, "checkout", "-qb", "wip")
        (c / "x").write_text("x")
        _g(c, "add", "x")
        _g(c, "commit", "-qm", "wip")
        _g(c, "checkout", "-q", "main")
        self.assertKept(c, "UNPUSHED-REFS")
        self.assertIn("refs/heads/wip", self.verdict(c)[1])

    def test_a_stash_is_kept(self):
        c = self.clone("a2")
        (c / "a").write_text("changed")
        _g(c, "stash", "push", "-q", "-m", "t6670")
        self.assertKept(c, "UNPUSHED-REFS")
        self.assertIn("refs/stash", self.verdict(c)[1])

    def test_a_local_ref_inside_origin_is_not_unpushed(self):
        c = self.clone("a3")
        _g(c, "branch", "mirror", "origin/side")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_b_detached_head_is_kept(self):
        c = self.clone("b")
        _g(c, "checkout", "-q", "--detach", "origin/side")
        self.assertKept(c, "HEAD-DETACHED")

    def test_c_agent_branch_is_kept_with_and_without_suffix(self):
        for name, branch in (("c1", "agent/T-1"), ("c2", "agent/T-1-fix")):
            c = self.clone(name)
            _g(c, "checkout", "-qb", branch, "origin/side")
            self.assertKept(c, "OPEN-BRANCH")
        c = self.clone("c3")  # not checked out, still an open-branch signal
        _g(c, "branch", "agent/T-77", "origin/side")
        self.assertKept(c, "OPEN-BRANCH")

    def test_c_similar_non_agent_branch_name_is_not_flagged(self):
        c = self.clone("c4")
        _g(c, "branch", "agentx/T-1", "origin/side")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_d_linked_worktrees_are_kept(self):
        c = self.clone("d")
        _g(c, "worktree", "add", "-q", str(self.root / "d_wt"), "-b", "feature")
        self.assertKept(c, "HAS-LINKED-WORKTREES")

    def test_e_alternates_are_kept(self):
        c = self.clone("e")
        info = c / ".git" / "objects" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "alternates").write_text(str(self.origin / "objects") + "\n")
        self.assertKept(c, "ALTERNATES")

    def test_f_linked_worktree_is_kept_whatever_the_parent(self):
        parent = self.clone("f_parent")
        wt = self.clones / "f_wt"
        _g(parent, "worktree", "add", "-q", "--detach", str(wt), "origin/side")
        self.assertTrue((wt / ".git").is_file())
        self.assertKept(wt, "LINKED-WORKTREE")

    def test_f_orphaned_linked_worktree_is_kept(self):
        orphan = self.clones / "f_orphan"
        orphan.mkdir()
        (orphan / ".git").write_text("gitdir: /gone/admin\n")
        self.assertKept(orphan, "ORPHANED-LINKED")

    def test_g_ignored_content_is_kept_and_counted(self):
        c = self.clone("g")
        (c / ".git" / "info" / "exclude").write_text("notes/\ntarget/\n")
        (c / "notes").mkdir()
        (c / "notes" / "n.md").write_text("precious")
        (c / "target").mkdir()
        (c / "target" / "o").write_text("o")
        reason = self.assertKept(c, "IGNORED-CONTENT")
        self.assertIn("2 gitignored entries", reason)

    def test_h_probe_failure_is_kept_with_probe_reason(self):
        c = self.clone("h")
        with mock.patch.object(sw, "_process_references",
                               return_value=(True, "cannot inspect /proc/1/cwd: denied")):
            ok, reason = self.verdict(c)
        self.assertFalse(ok)
        self.assertIn("PROCESS-REFERENCED", reason)
        self.assertIn("cannot inspect /proc/1/cwd: denied", reason)

    def test_dirty_tree_and_missing_origin_are_kept(self):
        c = self.clone("dirty")
        (c / "new.txt").write_text("scratch")
        self.assertKept(c, "dirty")
        n = self.clone("noorigin")
        _g(n, "remote", "remove", "origin")
        self.assertKept(n, "REMOTE-UNKNOWN")

    def test_candidate_scan_excludes_registered_and_non_git_children(self):
        root = self.root / "scan"
        (root / "clone").mkdir(parents=True); (root / "clone" / ".git").mkdir()
        (root / "registered").mkdir(); (root / "registered" / ".git").mkdir()
        (root / "plain").mkdir()
        found = sw._standalone_candidates(str(root), registered={str(root / "registered")})
        self.assertEqual(found, [str(root / "clone")])


class ProcessProbe(unittest.TestCase):
    """The probe against a fabricated proc tree (no live /proc)."""

    def setUp(self):
        self.proc = Path(tempfile.mkdtemp(prefix="t6670-proc-"))
        self.cand = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-cand-")))
        self.elsewhere = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-else-")))
        for d in (self.proc, self.cand, self.elsewhere):
            self.addCleanup(shutil.rmtree, d, True)

    def pid(self, n, *, cwd=None, fd=None, environ=b""):
        d = self.proc / str(n)
        (d / "fd").mkdir(parents=True)
        os.symlink(cwd or self.elsewhere, d / "cwd")
        os.symlink("/", d / "root")
        if fd:
            os.symlink(fd, d / "fd" / "3")
        (d / "environ").write_bytes(environ)
        return d

    def probe(self):
        return sw._process_references(str(self.cand), proc_root=str(self.proc))

    def test_unrelated_process_does_not_reference(self):
        self.pid(1)
        self.assertEqual(self.probe(), (False, None))

    def test_cwd_fd_and_cargo_target_dir_are_detected(self):
        self.pid(1, cwd=self.cand)
        self.assertIn("cwd", self.probe()[1])
        shutil.rmtree(self.proc / "1")
        self.pid(2, fd=self.cand / "file")
        self.assertIn("fd open", self.probe()[1])
        shutil.rmtree(self.proc / "2")
        self.pid(3, environ=b"A=b\0CARGO_TARGET_DIR=" + str(self.cand / "target").encode() + b"\0")
        self.assertIn("CARGO_TARGET_DIR", self.probe()[1])

    def test_unreadable_process_state_fails_closed(self):
        d = self.pid(1)
        (d / "environ").chmod(0)
        if os.access(d / "environ", os.R_OK):
            self.skipTest("running with privileges that bypass file modes")
        busy, reason = self.probe()
        self.assertTrue(busy)
        self.assertIn("cannot inspect", reason)

    def test_unreadable_proc_root_fails_closed(self):
        busy, reason = sw._process_references(str(self.cand), proc_root=str(self.proc / "nope"))
        self.assertTrue(busy)
        self.assertIn("cannot inspect", reason)


class StandaloneReportOnly(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-sweep-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.me = getpass.getuser()
        self.origin = self.root / "origin.git"
        _g(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.root / "seed"
        _g(self.root, "clone", "-q", str(self.origin), str(seed))
        (seed / "a").write_text("a")
        _g(seed, "add", "a")
        _g(seed, "commit", "-qm", "a")
        _g(seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.scan = self.root / "scan"
        self.scan.mkdir()
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.scan / "clean"))
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.scan / "kept"))
        (self.scan / "kept" / "scratch").write_text("x")

    def run_sweep(self, clean):
        out = io.StringIO()
        with mock.patch.object(sw, "REPOS", [(self.me, "/nonexistent-repo")]), \
             mock.patch.object(sw, "STANDALONE_ROOT", str(self.scan)), \
             mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(self.scan) + "/",)), \
             mock.patch.object(sw, "MIN_AGE_MIN", 0.0), \
             mock.patch.object(sw, "_process_references", return_value=(False, None)), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[]), \
             mock.patch.object(sw, "_git"), redirect_stdout(out):
            sw.sweep(clean=clean)
        return out.getvalue()

    def test_report_lines_and_summary_in_dry_run_and_clean(self):
        for clean in (False, True):
            text = self.run_sweep(clean)
            self.assertIn(
                f"STANDALONE {self.scan}/clean owner={self.me} verdict=removable-candidate reason=",
                text)
            self.assertIn(
                f"STANDALONE {self.scan}/kept owner={self.me} verdict=keep reason=dirty", text)
            self.assertIn("STANDALONE summary: 1 removable-candidate(s) of 2", text)
            self.assertIn("MiB (du -s)", text)

    def test_clean_never_deletes_a_standalone_candidate(self):
        text = self.run_sweep(clean=True)
        self.assertIn("verdict=removable-candidate", text)
        self.assertTrue((self.scan / "clean" / ".git").is_dir())
        self.assertTrue((self.scan / "kept" / "scratch").is_file())
        self.assertNotIn("[removed]", text)


class DuGib(unittest.TestCase):
    def test_uses_total_even_on_nonzero_rc(self):
        # du exits nonzero from an unreadable subdir but still prints the grand
        # total; the size must be USED, not discarded for rc!=0 (T-3441 sibling).
        with mock.patch.object(sw, "_run", return_value=_cp(rc=1, out="1073741824\t/tmp/wt\n")):
            self.assertAlmostEqual(sw._du_gib("claude", "/tmp/wt"), 1.0, places=3)

    def test_empty_stdout_is_zero(self):
        # A genuine failure (no total on stdout) still reports 0.0, never raises.
        with mock.patch.object(sw, "_run", return_value=_cp(rc=1, out="")):
            self.assertEqual(sw._du_gib("claude", "/tmp/wt"), 0.0)


class SweepDryRun(unittest.TestCase):
    def setUp(self):
        # T-6670: sweep() must never scan the real /tmp under test.
        empty = tempfile.mkdtemp(prefix="t6670-empty-")
        self.addCleanup(shutil.rmtree, empty, True)
        p = mock.patch.object(sw, "STANDALONE_ROOT", empty)
        p.start()
        self.addCleanup(p.stop)

    def test_sweep_under_test_never_lists_real_tmp(self):
        real = []
        orig = Path.iterdir

        def spy(self_):
            real.append(str(self_))
            return orig(self_)
        with mock.patch.object(sw, "REPOS", []), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(Path, "iterdir", spy), redirect_stdout(io.StringIO()):
            sw.sweep(clean=False)
        self.assertNotIn("/tmp", real)
        self.assertEqual(len(real), 1)

    def test_report_failure_does_not_abort_worktree_removal(self):
        wt_main = {"path": "/repo", "head": "a", "main": True}
        wt_stale = {"path": "/tmp/echo-T-1312", "head": "b", "main": False}
        out = io.StringIO()
        with mock.patch.object(sw, "REPOS", [("claude", "/repo")]), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[wt_main, wt_stale]), \
             mock.patch.object(sw, "classify", side_effect=lambda u, r, wt, **kw: (not wt["main"], "x")), \
             mock.patch.object(sw, "_du_gib", return_value=1.0), \
             mock.patch.object(sw, "_report_standalone", side_effect=OSError("boom")), \
             mock.patch.object(sw, "_git", return_value=_cp(0, "")) as git, redirect_stdout(out):
            n = sw.sweep(clean=True)
        self.assertEqual(n, 1)
        self.assertIn("[removed] /tmp/echo-T-1312", out.getvalue())
        self.assertIn("STANDALONE report error", out.getvalue())
        self.assertTrue(any("remove" in c.args for c in git.call_args_list))

    def test_report_git_calls_disable_optional_locks(self):
        with mock.patch.object(sw, "_run", return_value=_cp(0, "")) as run:
            sw._git_out("u", "/p", "status")
        self.assertIn("--no-optional-locks", run.call_args.args[1])

    def test_dry_run_never_calls_remove(self):
        wt_main = {"path": "/home/claude/echo-prismatic", "head": "a", "main": True}
        wt_stale = {"path": "/tmp/echo-T-1312", "head": "b", "main": False}
        with mock.patch.object(sw, "REPOS", [("claude", "/home/claude/echo-prismatic")]), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[wt_main, wt_stale]), \
             mock.patch.object(
                 sw, "classify", side_effect=lambda u, r, wt, **kw: (not wt["main"], "x")
             ), \
             mock.patch.object(sw, "_du_gib", return_value=12.0), \
             mock.patch.object(sw, "_git") as git:
            n = sw.sweep(clean=False)
        self.assertEqual(n, 1)
        # No worktree-remove issued in dry-run.
        for call in git.call_args_list:
            self.assertNotIn("remove", call.args)

    def test_live_unit_reference_is_reported_and_never_removed(self):
        wt_main = {"path": "/repo", "head": "a", "main": True}
        wt_live = {"path": "/tmp/live-wt", "head": "b", "main": False}
        ref = sw.UnitReference(
            manager="user:codex",
            unit="pantheon-inbox-consumer@codex.service",
            working_directory="/tmp/live-wt",
            exec_start="/usr/bin/python3 /tmp/live-wt/tools/inbox_consumer.py",
        )
        out = io.StringIO()
        with mock.patch.object(sw, "REPOS", [("codex", "/repo")]), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((ref,), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[wt_main, wt_live]), \
             mock.patch.object(sw, "_worktree_age_minutes", return_value=120), \
             mock.patch.object(sw, "_run", return_value=_cp(0, "")), \
             mock.patch.object(sw, "_git") as git, redirect_stdout(out):
            n = sw.sweep(clean=False)
        self.assertEqual(n, 0)
        self.assertIn("SYSTEMD-REFERENCED", out.getvalue())
        self.assertIn("pantheon-inbox-consumer@codex.service", out.getvalue())
        self.assertFalse(any("remove" in call.args for call in git.call_args_list))

    def test_systemd_scan_failure_fails_closed_before_classification(self):
        out = io.StringIO()
        with mock.patch.object(
                 sw, "systemd_unit_references",
                 return_value=((), "user:codex list-unit-files rc=1")), \
             mock.patch.object(sw, "list_worktrees") as list_worktrees, \
             redirect_stdout(out):
            n = sw.sweep(clean=True)
        self.assertEqual(n, 0)
        list_worktrees.assert_not_called()
        self.assertIn("FAIL-CLOSED", out.getvalue())
        self.assertIn("user:codex", out.getvalue())


class SystemdUnitReferences(unittest.TestCase):
    def test_installed_and_active_units_are_unioned_and_show_paths_parsed(self):
        responses = {
            ("list-unit-files",): _cp(0, "installed.service enabled\n"),
            ("list-units",): _cp(0, "active.service loaded active running x\n"),
        }

        def fake_systemctl(user, user_manager, args):
            if (args[0],) in responses:
                return responses[(args[0],)]
            self.assertEqual(args[0], "show")
            self.assertIn("installed.service", args)
            self.assertIn("active.service", args)
            return _cp(0, (
                "Id=installed.service\nNames=installed.service\n"
                "LoadState=loaded\nActiveState=inactive\n"
                "WorkingDirectory=/tmp/live-wt\nExecStart={ path=/usr/bin/python3 ; "
                "argv[]=/usr/bin/python3 /tmp/live-wt/tool.py ; }\n\n"
                "Id=active.service\nNames=active.service\n"
                "LoadState=loaded\nActiveState=active\n"
                "WorkingDirectory=\nExecStart={ path=/tmp/other/run ; }\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(accounts=("codex",), include_system=False)
        self.assertIsNone(error)
        self.assertEqual({r.unit for r in refs}, {"installed.service", "active.service"})
        self.assertTrue(sw._reference_for_path("/tmp/live-wt", refs))

    def test_installed_template_uses_merged_cat_and_expands_user_home(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "worker@.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            self.assertEqual(args[:2], ["cat", "--"])
            return _cp(0, (
                "[Service]\nWorkingDirectory=%h/worktrees/live\n"
                "ExecStart=/usr/bin/python3 %h/worktrees/live/tool.py\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertEqual(refs[0].unit, "worker@.service")
        self.assertTrue(sw._reference_for_path("/home/codex/worktrees/live", refs))

    def test_template_exec_start_continuation_preserves_worktree_path(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "worker@.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, (
                "[Service]\nExecStart=/usr/bin/python3 \\\n"
                "  /tmp/live-wt/tools/worker.py\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertTrue(sw._reference_for_path("/tmp/live-wt", refs))

    def test_template_dangling_continuation_fails_inventory(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "worker@.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, "[Service]\nExecStart=/usr/bin/python3 \\\n")

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("dangling continuation", error)

    def test_incomplete_show_blocks_fail_the_inventory(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "one.service enabled\ntwo.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, "Id=one.service\nWorkingDirectory=\nExecStart=\n")

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("1/2 unit blocks", error)

    def test_duplicate_show_id_cannot_hide_a_requested_unit(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "one.service enabled\ntwo.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            block = (
                "Id=one.service\nNames=one.service\nLoadState=loaded\n"
                "ActiveState=inactive\nWorkingDirectory=\nExecStart=\n"
            )
            return _cp(0, block + "\n" + block)

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("two.service", error)

    def test_canonicalized_alias_blocks_are_complete_via_names(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "alias.service alias\n")
            if args[0] == "list-units":
                return _cp(0, "canonical.service loaded inactive dead x\n")
            block = (
                "Id=canonical.service\nNames=canonical.service alias.service\n"
                "LoadState=loaded\nActiveState=inactive\n"
                "WorkingDirectory=/tmp/live-wt\nExecStart=\n"
            )
            return _cp(0, block + "\n" + block)

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertEqual(len(refs), 2)
        self.assertEqual({ref.unit for ref in refs}, {"canonical.service"})

    def test_show_block_missing_a_required_property_fails_inventory(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "one.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, (
                "Id=one.service\nNames=one.service\nLoadState=loaded\n"
                "WorkingDirectory=\nExecStart=\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("ActiveState", error)

    def test_repeated_exec_start_entries_are_all_preserved(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "multi.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, (
                "ExecStart={ path=/usr/bin/first ; argv[]=/usr/bin/first ; }\n"
                "ExecStart={ path=/tmp/live-wt/run ; argv[]=/tmp/live-wt/run ; }\n"
                "WorkingDirectory=\nId=multi.service\nNames=multi.service\n"
                "LoadState=loaded\nActiveState=inactive\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertTrue(sw._reference_for_path("/tmp/live-wt", refs))

    def test_path_boundary_does_not_match_a_sibling_prefix(self):
        ref = sw.UnitReference("user:codex", "x.service", "/tmp/wt-other", "")
        self.assertIsNone(sw._reference_for_path("/tmp/wt", (ref,)))


class HealStaleGcLog(unittest.TestCase):
    """T-1691: clear a gc-blocking stale gc.log only when fsck proves it stale."""

    def _run(self, *, gc_exists, fsck_rc, rm_rc=0, clean=True):
        calls = []
        def fake_run(user, args, **kw):
            calls.append(args)
            joined = " ".join(args)
            if "test" in args and "-f" in args:
                return mock.Mock(returncode=0 if gc_exists else 1, stdout="", stderr="")
            if "fsck" in joined:
                return mock.Mock(returncode=fsck_rc, stdout="", stderr="corrupt" if fsck_rc else "")
            if args[0] == "rm":
                return mock.Mock(returncode=rm_rc, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(sw, "_run", side_effect=fake_run):
            msg = sw.heal_stale_gc_log("recovery", "/repo", clean=clean)
        return msg, calls

    def test_no_gc_log_is_noop(self):
        msg, _ = self._run(gc_exists=False, fsck_rc=0)
        self.assertIsNone(msg)

    def test_stale_log_clean_fsck_is_cleared(self):
        msg, calls = self._run(gc_exists=True, fsck_rc=0)
        self.assertIn("cleared", msg)
        self.assertTrue(any(a[0] == "rm" for a in calls), "should rm the gc.log")

    def test_failing_fsck_leaves_log(self):
        # Real corruption must stay loud — never clear the log.
        msg, calls = self._run(gc_exists=True, fsck_rc=1)
        self.assertIn("KEPT", msg)
        self.assertFalse(any(a[0] == "rm" for a in calls), "must NOT rm on failing fsck")

    def test_dry_run_reports_but_does_not_remove(self):
        msg, calls = self._run(gc_exists=True, fsck_rc=0, clean=False)
        self.assertIn("would-clear", msg)
        self.assertFalse(any(a[0] == "rm" for a in calls))

    def test_default_main_does_not_issue_mutating_git_command(self):
        with (
            mock.patch.object(sw, "REPOS", [("recovery", "/repo")]),
            mock.patch.object(sw, "sweep") as sweep,
            mock.patch.object(sw, "heal_stale_gc_log", return_value=None) as heal,
            mock.patch.object(sw, "_git") as git_call,
        ):
            self.assertEqual(sw.main([]), 0)

        sweep.assert_called_once_with(clean=False)
        heal.assert_called_once_with("recovery", "/repo", clean=False)
        git_call.assert_not_called()

    def test_clean_gc_log_sweep_still_prunes_before_healing(self):
        events = []

        def git_call(user, repo, *args):
            events.append(("git", user, repo, args))
            return _cp()

        def heal(user, repo, *, clean):
            events.append(("heal", user, repo, clean))

        with (
            mock.patch.object(sw, "REPOS", [("recovery", "/repo")]),
            mock.patch.object(sw, "_git", side_effect=git_call),
            mock.patch.object(sw, "heal_stale_gc_log", side_effect=heal),
        ):
            sw.sweep_gc_logs(clean=True)

        self.assertEqual(events, [
            ("git", "recovery", "/repo", ("worktree", "prune")),
            ("heal", "recovery", "/repo", True),
        ])


class SquashMergedRealGit(unittest.TestCase):
    """T-4674: guard 4 against REAL git (merge-tree semantics can't be shown with mocks).
    pantheon-config squash-merges, so a merged agent/<ticket> HEAD is never an ancestor of
    main; the old ancestry-only test kept every such worktree forever."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp")
        root = Path(self._tmp.name)
        self.origin, self.repo, self.wt = root / "origin.git", root / "repo", root / "wt"
        g = lambda *a, cwd=None: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True)
        self.g = g
        g("init", "-q", "--bare", "-b", "main", str(self.origin))
        g("clone", "-q", str(self.origin), str(self.repo))
        for k, v in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            g("config", k, v, cwd=self.repo)
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n")
        g("add", ".", cwd=self.repo); g("commit", "-q", "-m", "base", cwd=self.repo)
        g("push", "-q", "origin", "main", cwd=self.repo)
        g("worktree", "add", "-q", "-b", "agent/T-1", str(self.wt), cwd=self.repo)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            g("config", k, v, cwd=self.wt)
        (self.wt / "a.txt").write_text("one\nTWO\nthree\n")
        g("commit", "-q", "-am", "edit 1", cwd=self.wt)
        (self.wt / "b.txt").write_text("new\n")
        g("add", ".", cwd=self.wt); g("commit", "-q", "-m", "edit 2", cwd=self.wt)
        self.patches = [mock.patch.object(sw, "MIN_AGE_MIN", 0.0),
                        mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(root) + "/",))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def _squash_merge(self):
        self.g("merge", "--squash", "agent/T-1", cwd=self.repo)
        self.g("commit", "-q", "-m", "squash T-1", cwd=self.repo)
        self.g("push", "-q", "origin", "main", cwd=self.repo)
        self.g("fetch", "-q", "origin", cwd=self.wt)

    def _classify(self):
        head = self.g("rev-parse", "HEAD", cwd=self.wt).stdout.strip()
        wt = {"path": str(self.wt), "head": head, "branch": "refs/heads/agent/T-1", "main": False}
        with redirect_stderr(io.StringIO()):
            return sw.classify(getpass_user(), str(self.repo), wt)

    def test_squash_merged_worktree_is_removable(self):
        self._squash_merge()
        ok, reason = self._classify()
        self.assertTrue(ok, reason)
        self.assertIn("squash", reason)

    def test_unmerged_worktree_is_kept(self):
        self.g("fetch", "-q", "origin", cwd=self.wt)
        ok, reason = self._classify()
        self.assertFalse(ok)
        self.assertIn("UNMERGED", reason)

    def test_extra_commit_after_the_squash_is_kept(self):
        self._squash_merge()
        (self.wt / "c.txt").write_text("more work\n")
        self.g("add", ".", cwd=self.wt); self.g("commit", "-q", "-m", "post-squash work", cwd=self.wt)
        ok, reason = self._classify()
        self.assertFalse(ok, "work committed after the squash must never be swept")

    def test_main_later_rewriting_the_same_lines_keeps_it(self):
        self._squash_merge()
        (self.repo / "a.txt").write_text("one\nTwo-again\nthree\n")
        self.g("commit", "-q", "-am", "later edit on main", cwd=self.repo)
        self.g("push", "-q", "origin", "main", cwd=self.repo)
        self.g("fetch", "-q", "origin", cwd=self.wt)
        ok, _ = self._classify()
        self.assertFalse(ok, "a merge-tree conflict must fail toward keeping")


class UntrackedScratchRealGit(unittest.TestCase):
    """T-4675: guard 3 against REAL git. A merged worktree holding an untracked,
    NON-ignored file (notes, a half-written new file) must be kept; one holding only
    an ignored build dir must still go. `status.showUntrackedFiles=no` is set on the
    repo so the guard can't lean on git's default: it must ask for untracked files
    itself."""

    # Reuse the squash fixture without inheriting (and re-running) its tests.
    tearDown = SquashMergedRealGit.tearDown
    _squash_merge = SquashMergedRealGit._squash_merge
    _classify = SquashMergedRealGit._classify

    def setUp(self):
        SquashMergedRealGit.setUp(self)
        (self.repo / ".git" / "info" / "exclude").write_text("target/\n")
        self.g("config", "status.showUntrackedFiles", "no", cwd=self.repo)
        self._squash_merge()

    def test_untracked_non_ignored_scratch_is_kept(self):
        (self.wt / "notes.md").write_text("half-written\n")
        ok, reason = self._classify()
        self.assertFalse(ok, "untracked scratch in a merged worktree must never be swept")
        self.assertIn("dirty", reason)

    def test_only_ignored_build_dir_is_still_removed(self):
        (self.wt / "target").mkdir()
        (self.wt / "target" / "big.rlib").write_text("x")
        ok, reason = self._classify()
        self.assertTrue(ok, reason)


def getpass_user():
    import getpass
    return getpass.getuser()


if __name__ == "__main__":
    unittest.main()
