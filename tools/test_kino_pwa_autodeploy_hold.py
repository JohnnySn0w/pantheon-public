"""T-6587 PR-1: the rolled-back-from hold in tools/kino_pwa_autodeploy.py (Recovery D15 Q2, K1, K2, K5).

A rollback of a halted deploy leaves the source checkout at the bad revision B, so
the 5-minute timer would redeploy B. The hold marker (state dir, one line
``rolled-back-from=<40hex> to=<40hex> at=<epoch>``) makes the timer sit still while
origin/main == B, resume when origin moves, and clear the marker only after a
successful deploy of a different sha.

Hermetic: every pipeline step is patched, the alert sender is injected, and no test
sends real mail or touches the real lock or state dir. Hold tests build the marker as
literal text (not via the writer) so they pin the on-disk format and fail on behaviour,
not on a missing helper.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import tools.kino_pwa_autodeploy as ad

A, B, C = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "lock"))
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_ENABLED", "1")
    for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT"):
        monkeypatch.delenv(name, raising=False)
    if hasattr(ad.main, "_lock_fd"):
        ad.main._lock_fd.close()
        del ad.main._lock_fd
    yield
    if hasattr(ad.main, "_lock_fd"):
        ad.main._lock_fd.close()
        del ad.main._lock_fd


def _state_dir(tmp_path) -> Path:
    d = tmp_path / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _set_state(tmp_path, sha):
    (_state_dir(tmp_path) / "kino_pwa_autodeploy_last_sha.txt").write_text(sha + "\n")


def _state(tmp_path):
    p = _state_dir(tmp_path) / "kino_pwa_autodeploy_last_sha.txt"
    return p.read_text().strip() if p.exists() else None


def _marker_path(tmp_path) -> Path:
    return _state_dir(tmp_path) / "kino_pwa_autodeploy_rolled_back_from.txt"


def _set_marker(tmp_path, bad=B, to=A, at=1700000000):
    _marker_path(tmp_path).write_text(f"rolled-back-from={bad} to={to} at={at}\n")


def _alert_records(tmp_path):
    return sorted(p.name for p in _state_dir(tmp_path).glob("*alerted-for-*"))


class Pipeline:
    """Every live step patched; records which ran."""

    def __init__(self, fail: str | None = None):
        self.calls: list[str] = []
        self.fail = fail

    def _step(self, name, ok_detail=""):
        def run(*_a, **_k):
            self.calls.append(name)
            if self.fail == name:
                return False, f"{name} failed"
            return True, ok_detail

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


def _release():
    """Drop the previous fire's flock (main keeps it for the process lifetime)."""
    if hasattr(ad.main, "_lock_fd"):
        ad.main._lock_fd.close()
        del ad.main._lock_fd


def _fire(origin, sender=None, **kw):
    _release()
    sent = [] if sender is None else sender
    with patch.object(ad, "fetch_origin_sha", return_value=(True, origin)):
        rc = ad.main([], alert_sender=lambda subject, body: sent.append((subject, body)), **kw)
    return rc, sent


# --- K5: hold, resume, failure --------------------------------------------------------------------------


def test_fire_with_origin_equal_held_does_nothing(tmp_path, capsys):
    _set_state(tmp_path, A)
    _set_marker(tmp_path, bad=B, to=A)
    with Pipeline() as pipe:
        rc, sent = _fire(B)
    assert rc == ad.EXIT_OK
    assert pipe.calls == []  # no advance, build, smoke, rsync or restart
    assert _state(tmp_path) == A
    assert "origin/main " + B + " is the rolled-back revision; holding (rolled-back-from marker)" in capsys.readouterr().out
    assert sent == []
    assert _marker_path(tmp_path).exists()


def test_origin_advances_past_held_deploys_and_clears_marker_after_success(tmp_path):
    _set_state(tmp_path, A)
    _set_marker(tmp_path, bad=B, to=A)
    with Pipeline() as pipe:
        rc, _sent = _fire(C)
    assert rc == ad.EXIT_OK
    assert pipe.calls == ["advance_source", "build", "smoke", "rsync", "restart", "verify_active"]
    assert _state(tmp_path) == C
    assert not _marker_path(tmp_path).exists()


@pytest.mark.parametrize("fail", ["smoke", "rsync", "restart", "verify_active"])
def test_failed_deploy_of_the_new_sha_keeps_the_marker_and_state(tmp_path, fail):
    _set_state(tmp_path, A)
    _set_marker(tmp_path, bad=B, to=A)
    with Pipeline(fail=fail):
        rc, _sent = _fire(C)
    assert rc != ad.EXIT_OK
    assert _state(tmp_path) == A
    assert _marker_path(tmp_path).read_text() == f"rolled-back-from={B} to={A} at=1700000000\n"


def test_no_marker_behaviour_is_unchanged(tmp_path):
    _set_state(tmp_path, A)
    with Pipeline() as pipe:
        rc, sent = _fire(B)
    assert rc == ad.EXIT_OK and _state(tmp_path) == B and len(pipe.calls) == 6 and sent == []


def test_marker_for_the_deployed_sha_keeps_holding(tmp_path, capsys):
    """A manual redeploy of B per the SOP (state == B == held) leaves the marker harmlessly."""

    _set_state(tmp_path, B)
    _set_marker(tmp_path, bad=B, to=A)
    with Pipeline() as pipe:
        rc, _sent = _fire(B)
    assert rc == ad.EXIT_OK and pipe.calls == []
    assert _marker_path(tmp_path).exists()


# --- Q2: malformed markers hold, log ERROR, exit 0, alert once ----------------------------------------------


def _garbage(tmp_path):
    _marker_path(tmp_path).write_text("not a marker\n")


def _empty(tmp_path):
    _marker_path(tmp_path).write_text("")


def _short_sha(tmp_path):
    _marker_path(tmp_path).write_text(f"rolled-back-from={B[:10]} to={A} at=1\n")


def _dangling(tmp_path):
    _marker_path(tmp_path).symlink_to(tmp_path / "does-not-exist")


def _eacces(tmp_path):
    _set_marker(tmp_path)
    _marker_path(tmp_path).chmod(0)


def _directory(tmp_path):
    _marker_path(tmp_path).mkdir()


BAD_MARKERS = [_garbage, _empty, _short_sha, _dangling, _eacces, _directory]


@pytest.mark.parametrize("make", BAD_MARKERS, ids=lambda f: f.__name__.strip("_"))
def test_malformed_marker_holds_logs_error_and_alerts_once(tmp_path, capsys, make):
    if make is _eacces and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file")
    _set_state(tmp_path, A)
    make(tmp_path)
    with Pipeline() as pipe:
        rc, sent = _fire(C)
        assert rc == ad.EXIT_OK
        assert pipe.calls == [] and _state(tmp_path) == A
        err = capsys.readouterr().err
        assert "ERROR" in err and "rolled-back-from marker" in err
        assert len(sent) == 1
        subject, body = sent[0]
        assert "kino" in subject.lower() and str(_marker_path(tmp_path)) in body
        records = _alert_records(tmp_path)
        assert len(records) == 1

        # a second fire over the same bad marker holds again but sends nothing
        rc2, sent2 = _fire(C)
        assert rc2 == ad.EXIT_OK and pipe.calls == [] and sent2 == []
        assert _alert_records(tmp_path) == records


def test_a_different_bad_marker_alerts_again(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    with Pipeline():
        _rc, sent1 = _fire(C)
        _marker_path(tmp_path).write_text("another kind of garbage\n")
        _rc, sent2 = _fire(C)
    assert len(sent1) == 1 and len(sent2) == 1
    assert len(_alert_records(tmp_path)) == 2


def test_the_alert_record_is_keyed_by_the_marker_sha256(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    digest = hashlib.sha256(b"not a marker\n").hexdigest()
    with Pipeline():
        _fire(C)
    assert any(digest in name for name in _alert_records(tmp_path))


def test_a_failed_alert_send_is_retried_next_fire(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    attempts = []

    def boom(_s, _b):
        attempts.append(1)
        raise OSError("mailbox down")

    with Pipeline() as pipe, patch.object(ad, "fetch_origin_sha", return_value=(True, C)):
        assert ad.main([], alert_sender=boom) == ad.EXIT_OK
        assert _alert_records(tmp_path) == []
        _release()
        assert ad.main([], alert_sender=boom) == ad.EXIT_OK
    assert len(attempts) == 2 and pipe.calls == []


def test_the_default_alert_sender_refuses_under_pytest():
    """Belt and braces: a test that forgets to inject the sender cannot mail recovery."""

    with pytest.raises(RuntimeError, match="pytest"):
        ad._mail_recovery("s", "b")


# --- helpers: write / read / clear --------------------------------------------------------------------------


def test_write_rollback_hold_is_atomic_one_line_and_reads_back(tmp_path):
    ad.write_rollback_hold(B, A, at=1700000001)
    text = _marker_path(tmp_path).read_text()
    assert text == f"rolled-back-from={B} to={A} at=1700000001\n"
    assert not list(_state_dir(tmp_path).glob("*.tmp"))
    hold = ad.read_rollback_hold()
    assert (hold.status, hold.bad_sha, hold.to_sha) == ("held", B, A)


def test_read_with_no_marker_is_none(tmp_path):
    assert ad.read_rollback_hold().status == "none"


def test_clear_after_deploy_clears_only_for_a_different_sha(tmp_path):
    ad.write_rollback_hold(B, A, at=1)
    assert ad.clear_rollback_hold_after_deploy(B) is False and _marker_path(tmp_path).exists()
    assert ad.clear_rollback_hold_after_deploy(C) is True and not _marker_path(tmp_path).exists()
    assert ad.clear_rollback_hold_after_deploy(C) is False  # idempotent


def test_clear_after_deploy_never_removes_a_malformed_marker(tmp_path):
    _garbage(tmp_path)
    assert ad.clear_rollback_hold_after_deploy(C) is False and _marker_path(tmp_path).exists()


def test_marker_path_and_state_dir_resolve_identically_from_one_env(tmp_path, monkeypatch):
    """K1: the live writer and the timer must land on the same marker from one env."""

    other = tmp_path / "elsewhere"
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(other))
    assert ad._hold_file() == other / "kino_pwa_autodeploy_rolled_back_from.txt"
    assert ad._hold_file().parent == ad._state_dir() == ad._state_file().parent
    ad.write_rollback_hold(B, A, at=1)
    assert (other / "kino_pwa_autodeploy_rolled_back_from.txt").exists()
    monkeypatch.delenv("PANTHEON_STATE_DIR")
    assert ad._hold_file().parent == ad._DEFAULT_STATE_DIR


# --- K2: --clear-hold --confirm <held sha> ------------------------------------------------------------------


def test_clear_hold_with_the_wrong_sha_is_refused(tmp_path, capsys):
    ad.write_rollback_hold(B, A, at=1)
    rc = ad.main(["--clear-hold", "--confirm", C])
    assert rc != ad.EXIT_OK and _marker_path(tmp_path).exists()
    assert "refus" in capsys.readouterr().err.lower()


def test_clear_hold_without_confirm_is_refused(tmp_path):
    ad.write_rollback_hold(B, A, at=1)
    assert ad.main(["--clear-hold"]) != ad.EXIT_OK and _marker_path(tmp_path).exists()


def test_clear_hold_with_the_held_sha_clears_and_logs(tmp_path, capsys):
    ad.write_rollback_hold(B, A, at=1)
    rc = ad.main(["--clear-hold", "--confirm", B])
    assert rc == ad.EXIT_OK and not _marker_path(tmp_path).exists()
    out = capsys.readouterr().out
    assert "hold cleared" in out and B in out


def test_clear_hold_with_no_marker_is_a_noop_ok(tmp_path):
    assert ad.main(["--clear-hold", "--confirm", B]) == ad.EXIT_OK


def test_clear_hold_when_held_equals_last_deployed_does_not_promise_a_deploy(tmp_path, capsys):
    """T-7158: after a manual redeploy of the held sha, clearing the hold deploys nothing."""
    _set_state(tmp_path, B)
    ad.write_rollback_hold(B, A, at=1)
    assert ad.main(["--clear-hold", "--confirm", B]) == ad.EXIT_OK
    out = capsys.readouterr().out
    assert "will deploy origin/main again" not in out
    assert "last-deployed" in out and B in out


def test_clear_hold_when_held_differs_from_last_deployed_says_the_deploy_is_conditional(tmp_path, capsys):
    _set_state(tmp_path, A)
    ad.write_rollback_hold(B, A, at=1)
    assert ad.main(["--clear-hold", "--confirm", B]) == ad.EXIT_OK
    out = capsys.readouterr().out
    assert "next fire" in out and "differs from the last-deployed" in out and A in out


def test_clear_hold_with_no_marker_names_the_path_it_checked(tmp_path, capsys):
    """T-7158: a run under the wrong account sees which state dir it looked in."""
    assert ad.main(["--clear-hold", "--confirm", B]) == ad.EXIT_OK
    out = capsys.readouterr().out
    assert str(_marker_path(tmp_path)) in out and "account" in out


def test_clear_hold_refuses_a_malformed_marker_and_names_the_path(tmp_path, capsys):
    _garbage(tmp_path)
    assert ad.main(["--clear-hold", "--confirm", B]) != ad.EXIT_OK
    assert str(_marker_path(tmp_path)) in capsys.readouterr().err
    assert _marker_path(tmp_path).exists()


def test_clear_hold_works_while_the_timer_is_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("PANTHEON_PWA_AUTODEPLOY_ENABLED")
    ad.write_rollback_hold(B, A, at=1)
    assert ad.main(["--clear-hold", "--confirm", B]) == ad.EXIT_OK


# --- lock tripwire + conftest isolation ---------------------------------------------------------------------


def test_default_lockfile_under_pytest_raises(monkeypatch):
    monkeypatch.delenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", raising=False)
    assert ad._lockfile() == ad._DEFAULT_LOCKFILE
    with pytest.raises(ad.DeployLockUnavailable):
        ad.acquire_deploy_lock()


def test_explicit_default_path_argument_also_trips(monkeypatch):
    with pytest.raises(ad.DeployLockUnavailable):
        ad.acquire_deploy_lock(ad._DEFAULT_LOCKFILE)


def test_subprocess_is_not_used_by_the_hold_reader(tmp_path):
    with patch.object(subprocess, "run", side_effect=AssertionError("no subprocess")):
        ad.read_rollback_hold()


# --- review fixes: CLI reachability, unwritable state dir, stuck marker, lock contention --------------------

SCRIPT = Path(ad.__file__)


_SHIMMED = ("sudo", "systemctl", "git", "rsync", "bun")


def _shim_bin(tmp_path):
    """Fake prod-reaching binaries: each records its argv in a sentinel and exits 97."""
    shim = tmp_path / "shimbin"
    sentinel = tmp_path / "shim-called"
    shim.mkdir(exist_ok=True)
    for name in _SHIMMED:
        f = shim / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{sentinel}"\nexit 97\n')
        f.chmod(0o755)
    return shim, sentinel


def _run_script(tmp_path, *args, enabled=None):
    shim, sentinel = _shim_bin(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PANTHEON_PWA_AUTODEPLOY")}
    env["PATH"] = f"{shim}{os.pathsep}{env.get('PATH', '')}"
    env["PANTHEON_STATE_DIR"] = str(tmp_path / "state")
    env["PANTHEON_PWA_AUTODEPLOY_LOCKFILE"] = str(tmp_path / "script.lock")
    if enabled:
        env["PANTHEON_PWA_AUTODEPLOY_ENABLED"] = enabled
    r = subprocess.run(["python3", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
    assert not sentinel.exists(), f"script child reached a prod binary: {sentinel.read_text()}"
    return r


def test_the_shim_guard_fires_when_a_child_reaches_sudo(tmp_path):
    """Guard proof: a child that runs bare `sudo` through the shimmed PATH trips the sentinel."""
    shim, sentinel = _shim_bin(tmp_path)
    env = {**os.environ, "PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"}
    r = subprocess.run(["sudo", "-nu", "claude", "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 97 and sentinel.read_text().startswith("sudo -nu claude")


def test_script_clear_hold_confirm_held_removes_the_marker(tmp_path):
    _set_marker(tmp_path, bad=B, to=A)
    r = _run_script(tmp_path, "--clear-hold", "--confirm", B)
    assert r.returncode == 0, r.stderr
    assert "hold cleared" in r.stdout and not _marker_path(tmp_path).exists()


def test_script_clear_hold_wrong_sha_is_rc10_and_keeps_the_marker(tmp_path):
    _set_marker(tmp_path, bad=B, to=A)
    r = _run_script(tmp_path, "--clear-hold", "--confirm", C)
    assert r.returncode == ad.EXIT_CLEAR_HOLD_REFUSED == 10
    assert _marker_path(tmp_path).exists()


def test_script_clear_hold_does_not_run_a_timer_fire_even_when_enabled(tmp_path):
    _set_marker(tmp_path, bad=B, to=A)
    r = _run_script(tmp_path, "--clear-hold", "--confirm", C, enabled="1")
    assert r.returncode == 10 and "ERROR" in r.stderr and "fetch" not in r.stderr.lower()


def test_script_no_args_and_disabled_is_unchanged(tmp_path):
    r = _run_script(tmp_path)
    assert r.returncode == 0 and "autodeploy disabled" in r.stdout


def test_the_systemd_unit_passes_no_arguments():
    unit = (SCRIPT.parent / "systemd" / "pantheon-kino-pwa-autodeploy.service").read_text()
    [line] = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
    assert line.split()[1:] == [line.split()[1]] and line.endswith("kino_pwa_autodeploy.py")


def test_entry_point_forwards_argv():
    assert "sys.exit(main(sys.argv[1:]))" in SCRIPT.read_text()


def test_clear_hold_refuses_with_exit_lock_while_another_holder_has_the_flock(tmp_path):
    ad.write_rollback_hold(B, A, at=1)
    holder = ad.acquire_deploy_lock()
    try:
        assert ad.main(["--clear-hold", "--confirm", B]) == ad.EXIT_LOCK
        assert _marker_path(tmp_path).exists()
    finally:
        holder.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unwritable_state_dir_holds_sends_nothing_and_exits_nonzero(tmp_path, capsys):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    state = _state_dir(tmp_path)
    state.chmod(0)
    try:
        with Pipeline() as pipe:
            rc1, sent1 = _fire(C)
            rc2, sent2 = _fire(C)
        assert rc1 == rc2 == ad.EXIT_HOLD_ALERT_UNRECORDABLE != ad.EXIT_OK
        assert pipe.calls == [] and sent1 == [] and sent2 == []
        err = capsys.readouterr().err
        assert err.count("alert NOT sent") == 2 and str(state) in err
    finally:
        state.chmod(0o755)
    assert _state(tmp_path) == A


def test_a_malformed_marker_holds_before_any_fetch(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    with patch.object(ad, "fetch_origin_sha", side_effect=AssertionError("fetch")):
        assert ad.main([], alert_sender=lambda s, b: None) == ad.EXIT_OK


def test_a_failed_send_removes_the_record_and_the_next_fire_retries(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    attempts = []

    def flaky(subject, body):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("down")

    with Pipeline() as pipe, patch.object(ad, "fetch_origin_sha", return_value=(True, C)):
        assert ad.main([], alert_sender=flaky) == ad.EXIT_OK
        assert _alert_records(tmp_path) == []
        _release()
        assert ad.main([], alert_sender=flaky) == ad.EXIT_OK
    assert len(attempts) == 2 and len(_alert_records(tmp_path)) == 1 and pipe.calls == []


def test_the_record_is_written_before_the_send(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    seen = []
    with Pipeline(), patch.object(ad, "fetch_origin_sha", return_value=(True, C)):
        ad.main([], alert_sender=lambda s, b: seen.append(_alert_records(tmp_path)))
    assert len(seen) == 1 and len(seen[0]) == 1


def test_normal_case_exactly_one_send_across_two_fires(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    with Pipeline():
        _rc, s1 = _fire(C)
        _rc, s2 = _fire(C)
    assert len(s1) + len(s2) == 1


def test_stuck_marker_after_a_verified_deploy_does_not_fail_the_deploy(tmp_path, capsys):
    _set_state(tmp_path, A)
    _set_marker(tmp_path, bad=B, to=A)
    real_unlink = Path.unlink

    def stuck(self, *a, **k):
        if self.name == "kino_pwa_autodeploy_rolled_back_from.txt":
            raise PermissionError(13, "stuck")
        return real_unlink(self, *a, **k)

    with Pipeline(), patch.object(Path, "unlink", stuck):
        rc, _sent = _fire(C)
    assert rc == ad.EXIT_OK and _state(tmp_path) == C
    assert "could not remove the rolled-back-from marker" in capsys.readouterr().err


# --- subprocess coverage of the real script (what a reviewer exercises) ---------------------------------------


def test_script_clear_hold_refuses_a_malformed_marker(tmp_path):
    _garbage(tmp_path)
    r = _run_script(tmp_path, "--clear-hold", "--confirm", B)
    assert r.returncode == 10 and str(_marker_path(tmp_path)) in r.stderr and _marker_path(tmp_path).exists()


def test_script_clear_hold_exits_lock_while_the_flock_is_held(tmp_path):
    _set_marker(tmp_path, bad=B, to=A)
    holder = ad.acquire_deploy_lock(str(tmp_path / "script.lock"))
    try:
        r = _run_script(tmp_path, "--clear-hold", "--confirm", B)
    finally:
        holder.close()
    assert r.returncode == ad.EXIT_LOCK and _marker_path(tmp_path).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_script_unwritable_state_dir_with_a_bad_marker_exits_11_and_sends_no_mail(tmp_path):
    _garbage(tmp_path)
    state = _state_dir(tmp_path)
    state.chmod(0)
    try:
        r1 = _run_script(tmp_path, enabled="1")
        r2 = _run_script(tmp_path, enabled="1")
    finally:
        state.chmod(0o755)
    assert r1.returncode == r2.returncode == ad.EXIT_HOLD_ALERT_UNRECORDABLE == 11
    assert "alert NOT sent" in r1.stderr and "deploy" not in r1.stdout.lower().replace("deploys", "")
    assert not list(_state_dir(tmp_path).glob("*alerted-for-*"))


def test_a_record_write_failure_after_create_removes_the_partial_record_and_sends_no_mail(tmp_path):
    _set_state(tmp_path, A)
    _garbage(tmp_path)
    real_write = Path.write_text

    def create_then_fail(self, data, *a, **kw):
        if self.name.startswith(ad._ALERT_PREFIX):
            self.touch()
            raise OSError(28, "No space left on device")
        return real_write(self, data, *a, **kw)

    sent = []
    with Pipeline(), patch.object(Path, "write_text", create_then_fail):
        rc, _ = _fire(C, sender=sent)
    assert rc == ad.EXIT_HOLD_ALERT_UNRECORDABLE and sent == []
    assert _alert_records(tmp_path) == []
