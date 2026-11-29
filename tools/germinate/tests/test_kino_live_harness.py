"""Self-test of the live-kino test sandbox's guarded shims (T-6587 PR-2, fix round 2 A1).

Every escape target lives under a SECOND tmp dir (``outside``), never under / or $HOME: if a shim failed to
guard, the worst case is a stray file in pytest's own tmp tree, and the assertion says so.
"""

from __future__ import annotations

import os

import pytest

from tools.germinate.tests.kino_live_harness import FakeServiceController, SandboxRunner


def _runner(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    return SandboxRunner(root, FakeServiceController()), root, outside


def _sh(runner, inner):
    return runner.run(["sudo", "-nu", "claude", "bash", "-c", inner])


def test_a_path_inside_the_tmp_root_runs_and_leaves_no_sentinel(tmp_path):
    runner, root, _outside = _runner(tmp_path)
    assert _sh(runner, f"mkdir -p {root}/ok/deeper && mkdir -p rel/dir && rm -rf -- {root}/ok").returncode == 0
    assert (root / "rel" / "dir").is_dir() and not (root / "ok").exists() and not runner.sentinel.exists()


def test_a_relative_dotdot_escape_hits_the_sentinel_and_creates_nothing_outside(tmp_path):
    runner, root, outside = _runner(tmp_path)
    res = _sh(runner, "mkdir -p ../outside/ESCAPED")
    assert res.returncode == 97 and runner.sentinel.exists()
    assert not (outside / "ESCAPED").exists()


def test_a_symlink_under_tmp_pointing_out_hits_the_sentinel_and_creates_nothing_outside(tmp_path):
    runner, root, outside = _runner(tmp_path)
    os.symlink(outside, root / "link")
    res = _sh(runner, f"mkdir -p {root}/link/ESCAPED")  # lexically under the root, really under `outside`
    assert res.returncode == 97 and runner.sentinel.exists()
    assert not (outside / "ESCAPED").exists()


def test_an_option_value_naming_a_path_outside_hits_the_sentinel(tmp_path):
    runner, root, outside = _runner(tmp_path)
    res = _sh(runner, f"git --git-dir={outside} rev-parse HEAD")
    assert res.returncode == 97 and runner.sentinel.exists()
    assert "git" in runner.sentinel.read_text(encoding="utf-8")


def test_an_option_value_naming_a_symlink_that_points_out_hits_the_sentinel(tmp_path):
    runner, root, outside = _runner(tmp_path)
    os.symlink(outside, root / "gd")
    res = _sh(runner, f"git --git-dir={root}/gd rev-parse HEAD")
    assert res.returncode == 97 and runner.sentinel.exists()


def test_a_cwd_outside_the_root_is_refused_by_its_real_path(tmp_path):
    runner, root, outside = _runner(tmp_path)
    os.symlink(outside, root / "cwdlink")
    res = _sh(runner, "cd cwdlink && mkdir -p ESCAPED")
    assert res.returncode == 97 and runner.sentinel.exists() and not (outside / "ESCAPED").exists()
