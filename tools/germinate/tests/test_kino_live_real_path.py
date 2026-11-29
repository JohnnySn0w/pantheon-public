"""T-6587 PR-2 (K5, RED-first): the REAL live handler code path, in the tmp sandbox.

``KinoOrganLive`` + the real ``AutodeployPort`` over a real local git repo, a tmp deployment dir,
state dir, lockfile and stage root, with every command going through ``SandboxRunner`` (see
kino_live_harness.py for how production stays out of reach). Nothing here calls sudo, systemctl,
a real rsync/git outside the tmp root, bun, a real mail route, or touches the production lock,
state dir or /opt. The timer is modelled by the REAL ``AD.main()`` with its steps stubbed, exactly
as the PR-1 hold tests do; the live writer and the timer resolve the marker from one environment.

K5 required tests: (hold) a live rollback writes the marker before any rsync and a timer fire with
origin == held is a no-op; (resume) origin advancing to C deploys and clears the marker; (failure) a
deploy failure on the new sha keeps the marker, and a rollback build/smoke/install/floor failure keeps
the hold and leaves the deployment dir and the service untouched.
"""

from __future__ import annotations

import os
import re
import subprocess

import pytest

from tools import kino_pwa_autodeploy as ad
from tools.germinate.tests.kino_live_harness import World

from unittest.mock import patch


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_ENABLED", "1")  # the timer's flag; the live leg never reads it (K7)
    yield w
    _release()
    w.assert_clean()


def _release():
    if hasattr(ad.main, "_lock_fd"):
        ad.main._lock_fd.close()
        del ad.main._lock_fd


class Pipeline:
    """The timer's live steps, patched and recorded (PR-1's pattern)."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def _step(self, name, detail=""):
        def run(*_a, **_k):
            self.calls.append(name)
            return (False, f"{name} failed") if self.fail == name else (True, detail)

        return run

    def __enter__(self):
        self._patches = [
            patch.object(ad, "advance_source", self._step("advance_source")),
            patch.object(ad, "build", self._step("build")),
            patch.object(ad, "smoke", self._step("smoke")),
            patch.object(ad, "rsync_to_deploy", self._step("rsync")),
            patch.object(ad, "restart_kino", self._step("restart")),
            patch.object(ad, "verify_active", self._step("verify_active", "active")),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


def _timer_fire(origin):
    _release()
    with patch.object(ad, "fetch_origin_sha", return_value=(True, origin)):
        return ad.main([], alert_sender=lambda *_a: pytest.fail("no alert expected"))


def _halted_deploy(world):
    """Update A -> B with the deploy's restart failing; returns (deploy op, write-ahead mutation)."""
    A, B, _C = world.shas
    world.service.restart_fails = {1}
    ops = world.update_ops(A, B)
    deploy, mutation, exc = world.run_update_until_deploy_fails(ops)
    assert "exit 8" in str(exc)  # EXIT_RESTART
    return deploy, mutation


# --- hold ----------------------------------------------------------------------------------------------


def test_live_rollback_writes_the_marker_before_any_rsync_and_redeploys_the_previous_sha(world):
    A, B, _C = world.shas
    seen = []
    world.runner.on_inner = lambda inner: seen.append((inner.startswith("rsync"), world.marker()))
    _deploy, mutation = _halted_deploy(world)
    forward_rsyncs = [m for is_rsync, m in seen if is_rsync]
    assert forward_rsyncs == [None]  # the forward deploy ran before any marker existed
    seen.clear()
    world.handler.rollback_mutation(mutation)
    rsyncs = [m for is_rsync, m in seen if is_rsync]
    assert rsyncs and all(m is not None and m.startswith(f"rolled-back-from={B} to={A} at=") for m in rsyncs)
    assert world.marker().startswith(f"rolled-back-from={B} to={A} at=")
    assert world.deployed_version() == "A" and world.last_sha() == A
    assert world.service.active and world.stage_dirs() == []
    assert world.head() == B  # the checkout is never rewound (K3)


def test_the_marker_exists_and_the_lock_is_held_when_the_first_archive_or_rsync_reaches_the_runner(world):
    A, B, _C = world.shas
    _deploy, mutation = _halted_deploy(world)
    probes = []

    def at_first_stage_command(inner):
        if probes or not (inner.startswith("rsync") or "archive" in inner):
            return
        marker = world.marker_path.read_text(encoding="utf-8")  # raises if the marker is not there yet
        try:
            ad.acquire_deploy_lock(str(world.lockfile))
        except ad.DeployLockHeld:
            held = True
        else:
            held = False
        probes.append((inner, marker, held))

    world.runner.on_inner = at_first_stage_command
    world.handler.rollback_mutation(mutation)
    assert len(probes) == 1
    inner, marker, held = probes[0]
    assert "archive" in inner  # the first stage-materializing command is the git archive, not an rsync
    assert re.fullmatch(rf"rolled-back-from={B} to={A} at=\d+\n", marker)
    assert held is True
    assert world.marker_path == ad._hold_file()


def test_the_live_rollback_writes_the_marker_through_ad_write_rollback_hold_exactly_once(world, monkeypatch):
    A, B, _C = world.shas
    _deploy, mutation = _halted_deploy(world)
    written = []
    real = ad.write_rollback_hold
    monkeypatch.setattr(ad, "write_rollback_hold", lambda *a, **k: (written.append(a), real(*a, **k))[1])
    world.handler.rollback_mutation(mutation)
    assert written == [(B, A)]  # the one production writer: AD's own format, never its own


def test_marker_survives_an_rsync_failure_during_the_rollback(world):
    A, B, _C = world.shas
    _deploy, mutation = _halted_deploy(world)
    world.runner.fail_command("rsync", nth=1)
    with pytest.raises(RuntimeError, match="rsync"):
        world.handler.rollback_mutation(mutation)
    assert world.marker().startswith(f"rolled-back-from={B} to={A} at=")
    assert world.stage_dirs() == []  # removed on the failure exit too


def test_timer_fire_with_origin_equal_held_is_a_noop_after_a_live_rollback(world):
    A, B, _C = world.shas
    _deploy, mutation = _halted_deploy(world)
    world.handler.rollback_mutation(mutation)
    world.ad._write_last_sha(A)
    before = world.marker()
    with Pipeline() as pipe:
        rc = _timer_fire(B)
    assert rc == ad.EXIT_OK and pipe.calls == []
    assert world.last_sha() == A and world.marker() == before


# --- resume --------------------------------------------------------------------------------------------


def test_timer_deploys_when_origin_advances_past_the_held_sha_and_clears_the_marker(world):
    A, B, C = world.shas
    _deploy, mutation = _halted_deploy(world)
    world.handler.rollback_mutation(mutation)
    assert world.marker() is not None
    with Pipeline() as pipe:
        rc = _timer_fire(C)
    assert rc == ad.EXIT_OK
    assert pipe.calls == ["advance_source", "build", "smoke", "rsync", "restart", "verify_active"]
    assert world.last_sha() == C and world.marker() is None


def test_a_live_forward_update_past_the_held_sha_deploys_and_clears_the_marker(world):
    A, B, C = world.shas
    _deploy, mutation = _halted_deploy(world)
    world.handler.rollback_mutation(mutation)
    world.adapter.consumed = False
    ops = world.update_ops(A, C, hold={"from": B, "to": A})
    world.run_update(ops)
    assert world.last_sha() == C and world.marker() is None
    assert world.deployed_version() == "C" and world.head() == C


def test_a_fast_runner_checkout_landing_on_the_deployed_mtime_still_deploys_the_new_revision(world):
    """T-6587 PR-2 CI flake: rsync -a skips equal size + mtime, and VERSION is one letter in every revision.

    Emulate the fast runner: the checkout step finishes with every file at the DEPLOYED copy's mtime. The harness
    must still hand rsync a source that differs from what is deployed (it re-stamps the checkout per revision).
    """
    A, B, C = world.shas
    _deploy, mutation = _halted_deploy(world)
    world.handler.rollback_mutation(mutation)
    world.adapter.consumed = False
    deployed_mtime = os.stat(world.opt / "VERSION").st_mtime
    harness_stamp = world.adapter.stamp

    def fast_runner_checkout(target, sha):
        for dirpath, dirnames, filenames in os.walk(target):  # the checkout just landed on the deployed mtime
            dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules")]
            for name in filenames:
                os.utime(os.path.join(dirpath, name), (deployed_mtime, deployed_mtime))
        harness_stamp(target, sha)  # the harness's per-revision stamp runs right after the checkout

    world.adapter.stamp = fast_runner_checkout
    world.run_update(world.update_ops(A, C, hold={"from": B, "to": A}))
    assert world.deployed_version() == "C"


def test_every_revision_has_its_own_mtime_in_the_archive_and_in_a_checkout(world):
    A, B, C = world.shas
    archive_mtimes = []
    for sha in (A, B, C):
        out = world.root / f"unpack-{sha[:7]}"
        out.mkdir()
        archive = subprocess.run(["git", "-C", str(world.repo), "archive", sha], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(out)], input=archive, check=True)
        archive_mtimes.append(int((out / "VERSION").stat().st_mtime))
    assert len(set(archive_mtimes)) == 3
    ok, _ = world.adapter(world.repo, C)
    assert ok and int((world.repo / "VERSION").stat().st_mtime) == archive_mtimes[2]


# --- failure -------------------------------------------------------------------------------------------


def test_deploy_failure_on_the_new_sha_keeps_the_marker_and_state(world):
    A, B, C = world.shas
    world.marker_path.write_text(f"rolled-back-from={B} to={A} at=1700000000\n", encoding="utf-8")
    world.service.restart_fails = {1}
    ops = world.update_ops(A, C, hold={"from": B, "to": A})
    _deploy, _mutation, exc = world.run_update_until_deploy_fails(ops)
    assert "exit 8" in str(exc)
    assert world.marker() == f"rolled-back-from={B} to={A} at=1700000000\n"
    assert world.last_sha() == A


@pytest.mark.parametrize(
    "stage_failure",
    ["floor", "install", "build", "smoke"],
)
def test_rollback_stage_failure_keeps_the_hold_and_leaves_deploy_dir_and_service_untouched(world, stage_failure):
    A, B, _C = world.shas
    _deploy, mutation = _halted_deploy(world)
    if stage_failure == "floor":
        world.port.min_free_bytes = 1 << 62
    elif stage_failure == "install":
        world.runner.fail_bun("install", nth=1)
    else:  # the forward gate used build #1 / smoke #1 in the checkout; the rollback's is #2
        world.runner.fail_bun(stage_failure, nth=2)
    before = world.snapshot()
    with pytest.raises(Exception, match="floor|install|build|smoke"):
        world.handler.rollback_mutation(mutation)
    assert world.snapshot() == before  # deployment tree, restarts, state file: untouched
    assert world.marker().startswith(f"rolled-back-from={B} to={A} at=")  # the hold is KEPT
    assert world.stage_dirs() == []  # the stage never outlives the attempt


def test_rollback_removes_its_stage_when_a_stage_step_raises(world):
    _deploy, mutation = _halted_deploy(world)
    world.runner.on_inner = lambda inner: (_ for _ in ()).throw(KeyboardInterrupt()) if inner.startswith("rsync") else None
    with pytest.raises(KeyboardInterrupt):
        world.handler.rollback_mutation(mutation)
    assert world.stage_dirs() == []


# --- fix round 2 (B2): the in-flock re-check, on the real code path ---------------------------------------


def _to_deploy_preflight_ok(world):
    A, B, _C = world.shas
    advance, gate, deploy = world.update_ops(A, B)
    for op in (advance, gate):
        assert world.handler.preflight(op).ok
        world.handler.execute(op)
    assert world.handler.preflight(deploy).ok
    return deploy


@pytest.mark.parametrize("gap", ["moved-deployed-sha", "hold-for-new", "garbage-marker"])
def test_a_deployer_in_the_preflight_gap_halts_the_real_deploy_with_nothing_written(world, gap):
    A, B, C = world.shas
    deploy = _to_deploy_preflight_ok(world)
    if gap == "moved-deployed-sha":
        world.ad._write_last_sha(C)
    elif gap == "hold-for-new":
        world.ad.write_rollback_hold(B, A, at=1700000000)
    else:
        world.marker_path.write_text("garbage not a marker\n", encoding="utf-8")
    before_marker, before_last, before = world.marker(), world.last_sha(), world.snapshot()
    n_inner, n_systemctl = len(world.runner.inner_calls), len(world.service.calls)
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        world.handler.execute(deploy)
    later = world.runner.inner_calls[n_inner:]  # the re-check itself reads the checkout HEAD; that is the ONLY command allowed
    assert all(c.endswith(" rev-parse HEAD") for c in later) and len(world.service.calls) == n_systemctl, later  # no rsync, no restart, no bun
    assert world.marker() == before_marker and world.last_sha() == before_last and world.snapshot() == before
    assert world.handler.state["txn"] is None and world.stage_dirs() == []
