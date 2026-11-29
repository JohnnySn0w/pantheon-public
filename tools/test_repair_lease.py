#!/usr/bin/env python3
"""Hermetic tests for tools/repair_lease.py (T-6457): the Recovery-side repair-lease wrapper.

Mocked at the subprocess seam (run AND Popen are never real). No broker, no lease, no pane."""
from __future__ import annotations

import io
import json
import os
import queue
import signal
import sys
import textwrap
import threading
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    from tools import repair_lease as rl
except ImportError:  # bare run with cwd=tools/
    import repair_lease as rl  # type: ignore

MANIFEST = {"targets": {"claude": {"account": "claude"}, "agent-recovery": {"account": "agent-recovery"}}}


def OK(detail="ok"):
    return json.dumps({"outcome": "executed", "detail": detail})


HELD = json.dumps({"outcome": "refused",
                   "detail": "lease on claude held by codex-fallback until 2026-11-10T16:00:00Z"})


class Cp:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def is_broker(argv):
    return list(argv[:3]) == ["sudo", "-n", rl.BROKER_BIN]


class Fake:
    """Stands in for subprocess.run: broker replies come from `broker`, the act from `act`."""

    def __init__(self, broker=None, act=None):
        self.calls = []
        self.broker = broker or (lambda op, key: Cp(0, OK()))
        self.act = act or (lambda argv: Cp(0))

    def __call__(self, argv, *a, **kw):
        self.calls.append(list(argv))
        if is_broker(argv):
            return self.broker(argv[4], argv[5])
        return self.act(argv)

    def broker_ops(self):
        return [(c[4], c[5]) for c in self.calls if is_broker(c)]

    def acts(self):
        return [c for c in self.calls if not is_broker(c)]

    def popen(self, argv, *a, **kw):
        """Stands in for subprocess.Popen (the act is spawned with Popen so it is never killed by us)."""
        return FakeProc(self(argv, *a, **kw))


class FakeProc:
    def __init__(self, cp):
        self.returncode = cp.returncode

    def wait(self, timeout=None):
        return self.returncode


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.manifest = Path(d.name) / "manifest.json"
        self.manifest.write_text(json.dumps(MANIFEST))
        self.err = io.StringIO()
        for p in (mock.patch.object(rl, "MANIFEST_PATH", self.manifest), mock.patch("sys.stderr", self.err)):
            p.start()
            self.addCleanup(p.stop)

    def patch_run(self, fake):
        # Both seams are faked: broker calls go through run, the act through Popen
        # (a mock of run does not catch Popen).
        for p in (mock.patch.object(rl.subprocess, "run", fake),
                  mock.patch.object(rl.subprocess, "Popen", fake.popen)):
            p.start()
            self.addCleanup(p.stop)


class TestRun(Base):
    def test_acquire_act_release_in_order(self):
        f = Fake()
        self.patch_run(f)
        self.assertEqual(rl.run("claude", ["echo", "hi"], heartbeat=None), 0)
        kinds = [("broker", c[4]) if is_broker(c) else ("act", c[0]) for c in f.calls]
        self.assertEqual(kinds, [("broker", "acquire"), ("act", "echo"), ("broker", "release")])
        self.assertEqual(f.broker_ops(), [("acquire", "claude"), ("release", "claude")])
        self.assertIn("LEASE_ACQUIRED", self.err.getvalue())
        self.assertIn("LEASE_RELEASED", self.err.getvalue())

    def test_release_when_act_fails(self):
        f = Fake(act=lambda argv: Cp(7))
        self.patch_run(f)
        self.assertEqual(rl.run("claude", ["false"], heartbeat=None), 7)
        self.assertEqual(f.broker_ops()[-1], ("release", "claude"))

    def test_release_when_act_raises(self):
        def boom(argv):
            raise OSError("no such binary")
        f = Fake(act=boom)
        self.patch_run(f)
        self.assertEqual(rl.run("claude", ["nope"], heartbeat=None), 127)
        self.assertEqual(f.broker_ops()[-1], ("release", "claude"))

    def test_held_by_other_does_not_run_act(self):
        f = Fake(broker=lambda op, key: Cp(1, HELD))
        self.patch_run(f)
        rc = rl.run("claude", ["echo", "x"], heartbeat=None)
        self.assertEqual(rc, rl.HELD_BY_OTHER_RC)
        self.assertEqual(rl.HELD_BY_OTHER_RC, 75)
        self.assertEqual(f.broker_ops(), [("acquire", "claude")])  # no release of a lease we never held
        self.assertEqual(f.acts(), [])
        log = self.err.getvalue()
        self.assertIn("LEASE_HELD_BY_OTHER", log)
        self.assertIn("holder=codex-fallback", log)
        self.assertIn("until=2026-11-10T16:00:00Z", log)

    def test_other_refusal_fails_open(self):
        ref = json.dumps({"outcome": "refused", "detail": "precedence precondition not met: x"})
        f = Fake(broker=lambda op, key: Cp(1, ref))
        self.patch_run(f)
        self.assertEqual(rl.run("claude", ["echo"], heartbeat=None), 0)
        self.assertEqual(len(f.acts()), 1)
        self.assertIn("LEASE_FAIL_OPEN", self.err.getvalue())
        self.assertNotIn(("release", "claude"), f.broker_ops())  # never held it

    def test_broker_missing_fails_open(self):
        def broker(op, key):
            raise FileNotFoundError("sudo")
        f = Fake(broker=broker)
        self.patch_run(f)
        self.assertEqual(rl.run("claude", ["echo"], heartbeat=None), 0)
        self.assertEqual(len(f.acts()), 1)
        self.assertIn("LEASE_FAIL_OPEN", self.err.getvalue())

    def test_sudo_failure_garbage_and_timeout_fail_open(self):
        def timeout(o, k):
            raise subprocess.TimeoutExpired("sudo", 20)
        for reply in (lambda o, k: Cp(1, ""), lambda o, k: Cp(0, "not json"), timeout):
            with self.subTest(reply=reply):
                f = Fake(broker=reply)
                self.patch_run(f)
                self.assertEqual(rl.run("claude", ["echo"], heartbeat=None), 0)
                self.assertEqual(len(f.acts()), 1)

    def test_non_target_makes_no_broker_call(self):
        f = Fake()
        self.patch_run(f)
        self.assertEqual(rl.run("agent_secondhead", ["echo"], heartbeat=None), 0)
        self.assertEqual(f.broker_ops(), [])
        self.assertEqual([c[0] for c in f.calls], ["echo"])

    def test_missing_manifest_is_non_target(self):
        self.manifest.unlink()
        f = Fake()
        self.patch_run(f)
        self.assertEqual(rl.run("claude", ["echo"], heartbeat=None), 0)
        self.assertEqual(f.broker_ops(), [])

    def test_manifest_read_each_call(self):
        f = Fake()
        self.patch_run(f)
        rl.run("agent_secondhead", ["echo"], heartbeat=None)
        self.manifest.write_text(json.dumps({"targets": {"agent_secondhead": {"account": "agent_secondhead"}}}))
        rl.run("agent_secondhead", ["echo"], heartbeat=None)
        self.assertEqual(f.broker_ops(), [("acquire", "agent_secondhead"), ("release", "agent_secondhead")])

    def test_target_key_resolved_from_manifest_account(self):
        self.manifest.write_text(json.dumps({"targets": {"orchestrator-key": {"account": "claude"}}}))
        f = Fake()
        self.patch_run(f)
        rl.run("claude", ["echo"], heartbeat=None)
        self.assertEqual(f.broker_ops()[0], ("acquire", "orchestrator-key"))


class TestHoldCap(Base):
    """The heartbeat renews, but never indefinitely (coordinator requirement)."""

    def _drive(self, *, ticks, step, max_hold):
        """run() with a fake clock. The act pushes `ticks` heartbeat ticks (each advancing the clock
        by `step`) and waits for the heartbeat thread to consume them, then returns."""
        clock = {"t": 0.0}
        q: queue.Queue = queue.Queue()
        state = {"child_done": False}

        def wait(stop, timeout):
            try:
                q.get(timeout=0.05)
            except queue.Empty:
                return stop.is_set()
            clock["t"] += step
            q.task_done()
            return stop.is_set()

        def act(argv):
            for _ in range(ticks):
                q.put(1)
            # the heartbeat thread consumes ticks until it hits the cap and exits (leaving the rest
            # unconsumed); the child keeps running meanwhile and is never interrupted
            for _ in range(400):
                if q.unfinished_tasks == 0 or "LEASE_HOLD_CAP" in self.err.getvalue():
                    break
                time.sleep(0.01)
            time.sleep(0.05)
            state["child_done"] = True
            return Cp(0)

        f = Fake(act=act)
        self.patch_run(f)
        rc = rl.run("claude", ["sleep", "9999"], heartbeat=300, max_hold=max_hold,
                    clock=lambda: clock["t"], wait=wait)
        return f, rc, state

    def test_renews_until_cap_then_stops_and_child_finishes(self):
        f, rc, state = self._drive(ticks=8, step=300, max_hold=1000)
        renews = [o for o in f.broker_ops() if o[0] == "acquire"][1:]  # the first acquire is the take
        # elapsed after tick n is 300n: renew while elapsed < cap -> ticks 1..3 renew (300/600/900)
        self.assertEqual(len(renews), 3)
        self.assertEqual(rc, 0)
        self.assertTrue(state["child_done"])  # the child ran to completion; never killed
        self.assertEqual(self.err.getvalue().count("LEASE_HOLD_CAP"), 1)  # loud, once
        self.assertEqual(f.broker_ops()[-1], ("release", "claude"))  # and still released at act end

    def test_no_renew_calls_past_cap(self):
        f, _, _ = self._drive(ticks=20, step=300, max_hold=300)
        self.assertEqual([o for o in f.broker_ops() if o[0] == "acquire"], [("acquire", "claude")])

    def test_default_caps(self):
        self.assertEqual(rl.default_max_hold("claude", own_account="agent-recovery"), rl.DEFAULT_MAX_HOLD_S)
        self.assertEqual(rl.default_max_hold("agent-recovery", own_account="agent-recovery"),
                         rl.SELF_MAX_HOLD_S)
        self.assertGreaterEqual(rl.DEFAULT_MAX_HOLD_S, 1800)  # handoff_and_restart wall clock is 1800s
        self.assertLess(rl.SELF_MAX_HOLD_S, rl.DEFAULT_MAX_HOLD_S)
        self.assertLessEqual(rl.SELF_MAX_HOLD_S, 900)  # never past one broker TTL


class TestWrapAndCli(Base):
    def test_wrap_argv_prefix(self):
        inner = ["sudo", "-nu", "claude", "bash", "-c", "x"]
        argv = rl.wrap_argv("claude", inner)
        self.assertTrue(argv[1].endswith("repair_lease.py"))
        self.assertEqual(argv[argv.index("--") + 1:], inner)
        self.assertEqual(argv[argv.index("--account") + 1], "claude")

    def test_wrap_argv_max_hold(self):
        argv = rl.wrap_argv("claude", ["x"], max_hold=60)
        self.assertEqual(argv[argv.index("--max-hold") + 1], "60")

    def test_cli_passes_rc_and_75(self):
        self.patch_run(Fake(act=lambda argv: Cp(3)))
        self.assertEqual(rl.main(["run", "--account", "claude", "--", "false"]), 3)
        self.patch_run(Fake(broker=lambda op, key: Cp(1, HELD)))
        self.assertEqual(rl.main(["run", "--account", "claude", "--", "false"]), 75)


class TestLeasedContext(Base):
    def test_status_values(self):
        self.patch_run(Fake())
        with rl.leased("claude", max_hold=120, heartbeat=None) as lease:
            self.assertEqual(lease.status, rl.ACQUIRED)
        with rl.leased("agent_secondhead", heartbeat=None) as lease:
            self.assertEqual(lease.status, rl.NOT_TARGET)

    def test_held_status(self):
        self.patch_run(Fake(broker=lambda op, key: Cp(1, HELD)))
        with rl.leased("claude", heartbeat=None) as lease:
            self.assertEqual(lease.status, rl.HELD_BY_OTHER)
            self.assertEqual(lease.holder, "codex-fallback")

    def test_release_on_exception(self):
        f = Fake()
        self.patch_run(f)
        with self.assertRaises(RuntimeError):
            with rl.leased("claude", heartbeat=None):
                raise RuntimeError("x")
        self.assertEqual(f.broker_ops()[-1], ("release", "claude"))


class TestHeartbeatJoin(Base):
    """N3: a renew already in flight must not land after the release."""

    def test_join_timeout_covers_a_broker_call_in_flight(self):
        seen = {}
        real_thread = threading.Thread

        class Spy(real_thread):
            def join(self, timeout=None):
                seen["timeout"] = timeout
                return super().join(timeout)

        self.patch_run(Fake())
        with mock.patch.object(rl.threading, "Thread", Spy):
            rl.run("claude", ["x"], heartbeat=300, max_hold=1000)
        self.assertGreaterEqual(seen["timeout"], rl.BROKER_TIMEOUT_S + 1)

    def test_no_renew_lands_after_release(self):
        done = []  # broker completions in order
        started = threading.Event()

        def broker(op, key):
            if op == "acquire" and done:  # the renew: slow, still in flight when the act ends
                started.set()
                time.sleep(0.3)
            done.append(op)
            return Cp(0, OK())

        tick = threading.Event()

        def wait(stop, timeout):
            if not tick.is_set():
                tick.wait(5)
                return stop.is_set()
            stop.wait(5)
            return True

        def act(argv):
            tick.set()
            started.wait(5)  # renew is now in flight; the act ends under it
            return Cp(0)

        f = Fake(broker=broker, act=act)
        self.patch_run(f)
        rl.run("claude", ["x"], heartbeat=300, max_hold=1000, wait=wait)
        self.assertEqual(done, ["acquire", "acquire", "release"])  # the renew finished BEFORE the release


class TestRenewLost(Base):
    """N4: someone else took the lease after a lapse: stop renewing, do not fight, never kill the act."""

    def test_renew_lost_stops_heartbeat_and_act_continues(self):
        clock = {"t": 0.0}
        q: queue.Queue = queue.Queue()
        n = {"acquire": 0}

        def broker(op, key):
            if op == "acquire":
                n["acquire"] += 1
                if n["acquire"] >= 2:
                    return Cp(1, HELD)
            return Cp(0, OK())

        def wait(stop, timeout):
            try:
                q.get(timeout=0.05)
            except queue.Empty:
                return stop.is_set()
            clock["t"] += 100
            q.task_done()
            return stop.is_set()

        state = {}

        def act(argv):
            for _ in range(5):
                q.put(1)
            for _ in range(400):
                if "LEASE_RENEW_LOST" in self.err.getvalue():
                    break
                time.sleep(0.01)
            time.sleep(0.05)
            state["done"] = True
            return Cp(0)

        f = Fake(broker=broker, act=act)
        self.patch_run(f)
        rc = rl.run("claude", ["x"], heartbeat=300, max_hold=10000, clock=lambda: clock["t"], wait=wait)
        self.assertEqual(rc, 0)
        self.assertTrue(state["done"])
        log = self.err.getvalue()
        self.assertEqual(log.count("LEASE_RENEW_LOST"), 1)
        self.assertIn("holder=codex-fallback", log)
        self.assertEqual(n["acquire"], 2)  # take + exactly one lost renew; the heartbeat stopped
        self.assertEqual(f.broker_ops()[-1], ("release", "claude"))


class TestSigterm(unittest.TestCase):
    """N1: a SIGTERM to the wrapper (systemd stopping the unit / RuntimeMaxSec) must still release.
    Real wrapper subprocess + a real sleep child; the broker seam is a stub driver. Only the
    process this test spawned is ever signalled."""

    DRIVER = textwrap.dedent("""
        import json, sys
        sys.path.insert(0, {root!r})
        from tools import repair_lease as rl
        rl.MANIFEST_PATH = {manifest!r}
        def broker(op, key):
            with open({log!r}, "a") as fh:
                fh.write(op + "\\n")
            return rl.BrokerReply("executed", "ok")
        rl._broker = broker
        sys.exit(rl.main(["run", "--account", "claude", "--"] + sys.argv[1:]))
    """)

    def _run(self, sig):
        import subprocess
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(__file__).resolve().parent.parent
        manifest, log, pidf = Path(d.name) / "m.json", Path(d.name) / "log", Path(d.name) / "child.pid"
        manifest.write_text(json.dumps(MANIFEST))
        driver = Path(d.name) / "driver.py"
        driver.write_text(self.DRIVER.format(root=str(root), manifest=str(manifest), log=str(log)))
        proc = subprocess.Popen(
            [sys.executable, str(driver), "sh", "-c", f"echo $$ > {pidf}; exec sleep 30 >/dev/null 2>&1"],
            stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(500):
                if pidf.exists() and pidf.read_text().strip():
                    break
                time.sleep(0.02)
            if not pidf.exists():
                proc.kill()
                self.fail(f"child never started: {proc.communicate()[1]}")
            proc.send_signal(sig)
            rc = proc.wait(timeout=20)
            err = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if pidf.exists():  # the act child is ours: clean it up (we never kill it from the wrapper)
                try:
                    os.kill(int(pidf.read_text().strip()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
        return rc, log.read_text().split(), err

    def test_sigterm_releases_the_lease(self):
        rc, ops, err = self._run(signal.SIGTERM)
        self.assertEqual(ops, ["acquire", "release"], err)
        self.assertEqual(rc, 143)
        self.assertIn("LEASE_RELEASED", err)

    def test_sighup_releases_the_lease(self):
        rc, ops, err = self._run(signal.SIGHUP)
        self.assertEqual(ops, ["acquire", "release"], err)


if __name__ == "__main__":
    unittest.main()
