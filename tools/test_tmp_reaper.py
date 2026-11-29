"""Tests for tools/tmp_reaper.py (T-7243).

Fixture names come from a real /tmp listing captured on vpshost 2026-11-24 (T-7235 survey):
pytest-of-<acct> basetemp roots, pytest-basetemp-t6384-final, pytest-T6568,
pytest-tools-T6568 and pantheon-codex-config-fixture-moavkj1i, next to things that must
never be touched (recovery-T-* and echo-* worktrees, unrelated dirs).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tmp_reaper as tr  # noqa: E402

DAY = 86400.0
NOW = 1_795_600_000.0

REAL_MATCHING = [
    "pytest-of-agent_sub2",
    "pytest-basetemp-t6384-final",
    "pytest-T6568",
    "pytest-tools-T6568",
    "pantheon-codex-config-fixture-moavkj1i",
]
REAL_NEVER = ["recovery-T-7230", "echo-target-build", "echo-publish", "claude-1001", "tmux-1001"]


def stat_mode(path: Path) -> int:
    return os.lstat(path).st_mode & 0o7777


def _age(path: Path, seconds_old: float) -> None:
    t = NOW - seconds_old
    os.utime(path, (t, t), follow_symlinks=False)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "tmp"
        self.proc = Path(self._td.name) / "proc"
        self.root.mkdir()
        self.proc.mkdir()
        self.uid = os.getuid()

    def tearDown(self) -> None:
        self._td.cleanup()

    def mk(self, name: str, age: float, inner: dict[str, float] | None = None) -> Path:
        p = self.root / name
        p.mkdir()
        for rel, a in (inner or {}).items():
            q = p / rel
            q.parent.mkdir(parents=True, exist_ok=True)
            q.write_text("x" * 100)
            _age(q, a)
            _age(q.parent, a) if q.parent != p else None
        _age(p, age)
        return p

    def fake_proc(self, pid: int, *, cwd: Path | None = None, fds: list[Path] = (), cmdline: list[str] = ()) -> None:
        d = self.proc / str(pid)
        (d / "fd").mkdir(parents=True)
        if cwd is not None:
            (d / "cwd").symlink_to(cwd)
        for i, f in enumerate(fds):
            (d / "fd" / str(i)).symlink_to(f)
        (d / "cmdline").write_bytes(b"\0".join(c.encode() for c in cmdline) + (b"\0" if cmdline else b""))

    def run_self(self, **kw):
        args = dict(root=self.root, proc_root=self.proc, uid=self.uid, now=NOW, max_age_s=2 * DAY, dry_run=False)
        args.update(kw)
        return tr.reap(**args)


class SelectionTests(_Base):
    def test_old_matching_dirs_from_the_real_listing_are_removed(self):
        for n in REAL_MATCHING:
            self.mk(n, 3 * DAY, {"f": 3 * DAY})
        s = self.run_self()
        self.assertEqual(sorted(s["removed"]), sorted(REAL_MATCHING))
        for n in REAL_MATCHING:
            self.assertFalse((self.root / n).exists())
        self.assertGreater(s["bytes_freed"], 0)

    def test_never_touches_non_matching_names_however_old(self):
        for n in REAL_NEVER:
            self.mk(n, 30 * DAY, {"f": 30 * DAY})
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        for n in REAL_NEVER:
            self.assertTrue((self.root / n).exists())

    def test_young_dir_is_kept(self):
        self.mk("pytest-T6568", 1 * DAY, {"f": 1 * DAY})
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        self.assertEqual(s["skipped_young"], 1)

    def test_old_top_with_fresh_inner_entry_is_kept(self):
        # a pytest-of-<acct> root whose top mtime is old but a run wrote a subdir today
        self.mk("pytest-of-agent_sub2", 5 * DAY, {"pytest-12/f": 0.1 * DAY})
        _age(self.root / "pytest-of-agent_sub2", 5 * DAY)
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        self.assertTrue((self.root / "pytest-of-agent_sub2").exists())

    def test_symlink_matching_name_is_never_followed_or_removed(self):
        target = Path(self._td.name) / "precious"
        target.mkdir()
        (target / "keep").write_text("k")
        _age(target / "keep", 9 * DAY)
        _age(target, 9 * DAY)  # an old target: only the lstat-dir guard can protect it
        link = self.root / "pytest-evil"
        link.symlink_to(target)
        os.utime(link, (NOW - 9 * DAY,) * 2, follow_symlinks=False)
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        self.assertEqual(s["errors"], 0)  # never even attempted
        self.assertTrue((target / "keep").exists())
        self.assertTrue(link.is_symlink())

    def test_regular_file_matching_name_is_ignored(self):
        f = self.root / "pytest-stray.log"
        f.write_text("x")
        _age(f, 9 * DAY)
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        self.assertEqual(s["errors"], 0)  # never even attempted
        self.assertTrue(f.exists())

    def test_other_owners_dirs_are_ignored(self):
        self.mk("pytest-of-claude", 9 * DAY, {"f": 9 * DAY})
        s = self.run_self(uid=self.uid + 4242)
        self.assertEqual(s["removed"], [])
        self.assertTrue((self.root / "pytest-of-claude").exists())

    def test_inner_symlink_out_of_tree_is_not_followed_on_removal(self):
        outside = Path(self._td.name) / "outside"
        outside.mkdir()
        (outside / "keep").write_text("k")
        p = self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        (p / "link").symlink_to(outside)
        os.utime(p / "link", (NOW - 9 * DAY,) * 2, follow_symlinks=False)
        _age(p, 9 * DAY)
        s = self.run_self()
        self.assertEqual(s["removed"], ["pytest-T6568"])
        self.assertTrue((outside / "keep").exists())

    def test_dry_run_removes_nothing_but_reports(self):
        self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        s = self.run_self(dry_run=True)
        self.assertEqual(s["removed"], ["pytest-T6568"])
        self.assertTrue(s["dry_run"])
        self.assertTrue((self.root / "pytest-T6568").exists())

    def test_empty_and_missing_root(self):
        self.assertEqual(self.run_self()["removed"], [])
        s = self.run_self(root=self.root / "nope")
        self.assertEqual(s["removed"], [])
        self.assertEqual(s["errors"], 0)

    def test_vanishing_dir_mid_run_is_enoent_safe(self):
        p = self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        real_rmtree = tr._rmtree

        def racing(path):
            real_rmtree(path)  # someone else removed it first
            real_rmtree(path)

        tr._rmtree = racing
        try:
            s = self.run_self()
        finally:
            tr._rmtree = real_rmtree
        self.assertEqual(s["errors"], 0)
        self.assertFalse(p.exists())

    def test_repeated_fire_is_idempotent(self):
        self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        self.assertEqual(self.run_self()["removed"], ["pytest-T6568"])
        s2 = self.run_self()
        self.assertEqual(s2["removed"], [])
        self.assertEqual(s2["errors"], 0)

    def test_readonly_subdir_is_removed_not_a_recurring_error(self):
        p = self.mk("pytest-ro", 9 * DAY, {"sub/f": 9 * DAY})
        os.chmod(p / "sub", 0o500)
        _age(p / "sub", 9 * DAY)
        _age(p, 9 * DAY)
        try:
            s = self.run_self()
        finally:
            if (p / "sub").exists():
                os.chmod(p / "sub", 0o700)
        self.assertEqual(s["errors"], 0)
        self.assertEqual(s["removed"], ["pytest-ro"])
        self.assertFalse(p.exists())

    def test_fresh_entry_two_levels_down_keeps_the_root(self):
        # xdist layout: pytest-of-X/pytest-N/popen-gw0 — only level 2 is fresh
        p = self.mk("pytest-of-agent_sub2", 9 * DAY, {"pytest-7/popen-gw0/f": 0.1 * DAY})
        _age(p / "pytest-7" / "popen-gw0", 0.1 * DAY)
        _age(p / "pytest-7", 9 * DAY)
        _age(p, 9 * DAY)
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        self.assertTrue(p.exists())

    def test_candidate_that_turns_busy_during_the_loop_is_spared(self):
        a = self.mk("pytest-A", 9 * DAY, {"f": 9 * DAY})
        b = self.mk("pytest-B", 9 * DAY, {"f": 9 * DAY})
        real_rmtree = tr._rmtree

        def rm_then_start_run_in_b(path):
            real_rmtree(path)
            if Path(path).name == "pytest-A":
                self.fake_proc(301, cwd=b)

        tr._rmtree = rm_then_start_run_in_b
        try:
            s = self.run_self()
        finally:
            tr._rmtree = real_rmtree
        self.assertEqual(s["removed"], ["pytest-A"])
        self.assertEqual(s["skipped_busy"], ["pytest-B"])
        self.assertTrue(b.exists())

    def _chmod_back(self, *paths):
        for q in paths:
            if q.exists() and not q.is_symlink():
                os.chmod(q, 0o700)

    def test_mode_000_subdir_is_removed_and_later_candidates_still_run(self):
        a = self.mk("pytest-a000", 9 * DAY, {"sub/f": 9 * DAY})
        os.chmod(a / "sub", 0o000)
        _age(a / "sub", 9 * DAY)
        _age(a, 9 * DAY)
        b = self.mk("pytest-b-later", 9 * DAY, {"f": 9 * DAY})
        try:
            s = self.run_self()
        finally:
            self._chmod_back(a / "sub")
        self.assertEqual(s["errors"], 0)
        self.assertEqual(sorted(s["removed"]), ["pytest-a000", "pytest-b-later"])
        self.assertFalse(a.exists())
        self.assertFalse(b.exists())

    def test_mode_000_top_level_dir_is_removed(self):
        a = self.mk("pytest-top000", 9 * DAY, {"f": 9 * DAY})
        os.chmod(a, 0o000)
        _age(a, 9 * DAY)
        try:
            s = self.run_self()
        finally:
            self._chmod_back(a)
        self.assertEqual(s["errors"], 0)
        self.assertEqual(s["removed"], ["pytest-top000"])
        self.assertFalse(a.exists())

    def test_onexc_never_chmods_through_a_symlink_to_an_outside_dir(self):
        outside = Path(self._td.name) / "outside-ro"
        outside.mkdir()
        (outside / "keep").write_text("k")
        os.chmod(outside, 0o500)
        a = self.mk("pytest-link", 9 * DAY, {"ro/f": 9 * DAY})
        (a / "ro" / "out").symlink_to(outside)
        _age(a / "ro" / "out", 9 * DAY)
        os.chmod(a / "ro", 0o500)
        _age(a / "ro", 9 * DAY)
        _age(a, 9 * DAY)
        try:
            s = self.run_self()
        finally:
            self._chmod_back(a / "ro")
        self.assertEqual(s["removed"], ["pytest-link"])  # really attempted, not skipped young
        self.assertEqual(s["errors"], 0)
        self.assertFalse(a.exists())
        self.assertEqual(stat_mode(outside), 0o500)
        self.assertTrue((outside / "keep").exists())
        os.chmod(outside, 0o700)

    def test_candidate_that_turns_young_during_the_loop_is_spared(self):
        a = self.mk("pytest-A", 9 * DAY, {"f": 9 * DAY})
        b = self.mk("pytest-B", 9 * DAY, {"f": 9 * DAY})
        real_rmtree = tr._rmtree

        def rm_then_touch_b(path):
            real_rmtree(path)
            if Path(path).name == "pytest-A":
                (b / "new").write_text("y")
                os.utime(b / "new", (NOW, NOW))

        tr._rmtree = rm_then_touch_b
        try:
            s = self.run_self()
        finally:
            tr._rmtree = real_rmtree
        self.assertEqual(s["removed"], ["pytest-A"])
        self.assertEqual(s["skipped_young"], 1)
        self.assertTrue(b.exists())

    def test_onexc_only_chmods_owned_dirs_never_files(self):
        d = self.root / "pytest-x"
        d.mkdir()
        f = d / "ro-file"
        f.write_text("x")
        os.chmod(f, 0o400)
        witness = Path(self._td.name) / "witness"  # a hard link shares the inode's mode
        os.link(f, witness)
        os.chmod(d, 0o500)
        try:
            tr._onexc(os.unlink, str(f), PermissionError(13, "denied"))
            self.assertFalse(f.exists())  # retried unlink succeeded
            self.assertEqual(stat_mode(witness), 0o400)  # the file itself was never chmodded
            self.assertEqual(stat_mode(d), 0o700)  # its owned parent dir was
        finally:
            os.chmod(d, 0o700)

    def test_onexc_reraises_when_nothing_fixable_instead_of_retrying(self):
        d = self.root / "pytest-y"
        d.mkdir()  # already u+rwx: chmod cannot help
        calls = []
        with self.assertRaises(PermissionError):
            tr._onexc(lambda p: calls.append(p), str(d), PermissionError(13, "denied"))
        self.assertEqual(calls, [])


class BusyTests(_Base):
    def test_open_fd_under_dir_marks_busy(self):
        p = self.mk("pytest-of-agent_sub2", 9 * DAY, {"pytest-3/f": 9 * DAY})
        _age(p, 9 * DAY)
        self.fake_proc(101, fds=[p / "pytest-3" / "f"])
        s = self.run_self()
        self.assertEqual(s["removed"], [])
        self.assertEqual(s["skipped_busy"], ["pytest-of-agent_sub2"])
        self.assertTrue(p.exists())

    def test_cwd_under_dir_marks_busy(self):
        p = self.mk("pytest-T6568", 9 * DAY, {"sub/f": 9 * DAY})
        _age(p, 9 * DAY)
        self.fake_proc(102, cwd=p / "sub")
        s = self.run_self()
        self.assertEqual(s["skipped_busy"], ["pytest-T6568"])

    def test_running_pytest_naming_the_dir_marks_busy(self):
        p = self.mk("pytest-basetemp-t6384-final", 9 * DAY, {"f": 9 * DAY})
        self.fake_proc(103, cmdline=["python3", "-m", "pytest", f"--basetemp={p}", "tools/"])
        s = self.run_self()
        self.assertEqual(s["skipped_busy"], ["pytest-basetemp-t6384-final"])
        self.assertTrue(p.exists())

    def test_prefix_sibling_is_not_busy(self):
        # an fd under pytest-T65680 must not protect pytest-T6568
        p = self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        q = self.mk("pytest-T65680", 0.1 * DAY, {"f": 0.1 * DAY})
        self.fake_proc(104, fds=[q / "f"])
        s = self.run_self()
        self.assertEqual(s["removed"], ["pytest-T6568"])

    def test_unreadable_proc_entries_are_skipped_not_fatal(self):
        p = self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        (self.proc / "999").mkdir()  # no fd/, cwd or cmdline: a vanished or foreign pid
        (self.proc / "self").mkdir()  # non-numeric entries are ignored
        s = self.run_self()
        self.assertEqual(s["removed"], ["pytest-T6568"])


class SummaryAndCliTests(_Base):
    def test_summary_line_shape(self):
        s = {"account": "agent_sub2", "removed": ["a", "b"], "bytes_freed": 2048, "skipped_busy": ["c"],
             "skipped_young": 3, "errors": 0, "dry_run": False}
        line = tr.summary_line([s])
        self.assertTrue(line.startswith("tmp_reaper: "))
        self.assertIn("removed=2", line)
        self.assertIn("bytes_freed=2048", line)
        self.assertIn("skipped_busy=1", line)
        self.assertIn("errors=0", line)
        self.assertIn("agent_sub2:2/2048/1", line)

    def test_self_cli_prints_json_and_exits_zero(self):
        self.mk("pytest-T6568", 9 * DAY, {"f": 9 * DAY})
        _age(self.root / "pytest-T6568", 9 * DAY)
        # NOW in the CLI is real time; make the dir really old
        old = time.time() - 9 * DAY
        os.utime(self.root / "pytest-T6568" / "f", (old, old))
        os.utime(self.root / "pytest-T6568", (old, old))
        p = subprocess.run(
            [sys.executable, "-I", str(Path(tr.__file__)), "self", "--root", str(self.root),
             "--proc-root", str(self.proc), "--dry-run"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(d["removed"], ["pytest-T6568"])
        self.assertTrue((self.root / "pytest-T6568").exists())

    def test_bare_invocation_refuses(self):
        p = subprocess.run([sys.executable, "-I", str(Path(tr.__file__))], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 64)

    def test_fleet_aggregates_and_fails_on_account_error(self):
        calls = []

        def runner(account, script_text, argv):
            calls.append((account, argv))
            if account == "bad":
                return 1, "", "boom"
            return 0, json.dumps({"account": account, "removed": ["x"], "bytes_freed": 10, "skipped_busy": [],
                                  "skipped_young": 0, "errors": 0, "dry_run": True}) + "\n", ""

        rc, line = tr.fleet(["good", "bad"], runner=runner, dry_run=True, max_age_h=48)
        self.assertEqual(rc, 1)
        self.assertIn("good:1/10/0", line)
        self.assertIn("bad:ERROR", line)
        self.assertTrue(all("--dry-run" in a for _, a in calls))

    def test_fleet_all_good_exits_zero(self):
        def runner(account, script_text, argv):
            return 0, json.dumps({"account": account, "removed": [], "bytes_freed": 0, "skipped_busy": [],
                                  "skipped_young": 0, "errors": 0, "dry_run": False}) + "\n", ""

        rc, line = tr.fleet(["a", "b"], runner=runner, dry_run=False, max_age_h=48)
        self.assertEqual(rc, 0)
        self.assertIn("removed=0", line)

    def test_build_cmd_own_account_runs_direct_others_via_lease_and_sudo(self):
        own = tr._build_cmd("agent-recovery", ["self"], "agent-recovery")
        self.assertEqual(own[:3], ["/usr/bin/python3", "-I", "-"])
        self.assertNotIn("sudo", own)
        other = tr._build_cmd("agent_sub2", ["self"], "agent-recovery")
        self.assertIn("repair_lease.py", other[1])
        self.assertEqual(other[other.index("--account") + 1], "agent_sub2")
        i = other.index("sudo")
        self.assertEqual(other[i:i + 4], ["sudo", "-n", "-u", "agent_sub2"])
        self.assertEqual(other[-1], "self")

    def test_fleet_removal_errors_fail_loud_even_with_rc0(self):
        def runner(account, script_text, argv):
            return 0, json.dumps({"account": account, "removed": [], "bytes_freed": 0, "skipped_busy": [],
                                  "skipped_young": 0, "errors": 1, "dry_run": False}) + "\n", ""

        rc, line = tr.fleet(["a"], runner=runner, dry_run=False, max_age_h=48)
        self.assertEqual(rc, 1)
        self.assertIn("errors=1", line)

    def test_fleet_rc0_with_no_json_fails_that_account_and_continues(self):
        seen = []

        def runner(account, script_text, argv):
            seen.append(account)
            if account == "a":
                return 0, "", ""  # stdin never arrived
            return 0, json.dumps({"account": account, "removed": ["x"], "bytes_freed": 1, "skipped_busy": [],
                                  "skipped_young": 0, "errors": 0, "dry_run": False}) + "\n", ""

        rc, line = tr.fleet(["a", "b"], runner=runner, dry_run=False, max_age_h=48)
        self.assertEqual(rc, 1)
        self.assertEqual(seen, ["a", "b"])
        self.assertIn("a:ERROR", line)
        self.assertIn("b:1/1/0", line)

    def test_fleet_lease_held_is_skipped_not_failed(self):
        def runner(account, script_text, argv):
            if account == "busyseat":
                return tr.LEASE_HELD_RC, "", "held"
            return 0, json.dumps({"account": account, "removed": [], "bytes_freed": 0, "skipped_busy": [],
                                  "skipped_young": 0, "errors": 0, "dry_run": False}) + "\n", ""

        rc, line = tr.fleet(["busyseat", "ok"], runner=runner, dry_run=False, max_age_h=48)
        self.assertEqual(rc, 0)
        self.assertIn("lease_held=[busyseat]", line)

    def test_stdin_script_path_runs_self_like_production(self):
        old = time.time() - 9 * DAY
        p = self.root / "pytest-T6568"
        p.mkdir()
        (p / "f").write_text("x")
        os.utime(p / "f", (old, old))
        os.utime(p, (old, old))
        cmd = tr._build_cmd("me", ["self", "--root", str(self.root), "--proc-root", str(self.proc), "--dry-run"], "me")
        cmd[0] = sys.executable
        r = subprocess.run(cmd, input=Path(tr.__file__).read_text(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1])["removed"], ["pytest-T6568"])

    def test_build_cmd_passes_a_short_lease_max_hold(self):
        other = tr._build_cmd("agent_sub2", ["self"], "agent-recovery")
        self.assertEqual(other[other.index("--max-hold") + 1], str(tr.LEASE_MAX_HOLD_S))
        self.assertLess(other.index("--max-hold"), other.index("--"))

    def test_python_floor_is_3_12(self):
        self.assertTrue(tr.python_supported((3, 12, 0)))
        self.assertTrue(tr.python_supported((3, 13, 1)))
        self.assertFalse(tr.python_supported((3, 11, 9)))

    def test_self_refuses_loudly_on_old_python(self):
        real = tr.python_supported
        tr.python_supported = lambda v: False
        try:
            rc = tr.main(["self", "--root", str(self.root), "--proc-root", str(self.proc), "--dry-run"])
        finally:
            tr.python_supported = real
        self.assertEqual(rc, tr.EXIT_PYTHON)


if __name__ == "__main__":
    unittest.main()
