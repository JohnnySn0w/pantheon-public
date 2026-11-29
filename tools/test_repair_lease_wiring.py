#!/usr/bin/env python3
"""T-6457: every Recovery-side repair path goes through tools/repair_lease. Hermetic: subprocess is
patched at BOTH run and Popen; the broker is never reached and no lease is ever taken."""
from __future__ import annotations

import contextlib
import unittest
from unittest.mock import MagicMock, patch

from tools import activity_monitor as am
from tools import cap_modal_reaper as cap
from tools import channel_liveness_monitor as clm
from tools import codex_modal_monitor as cmm
from tools import context_fill_monitor as cfm
from tools import repair_lease as rl
from tools import restart_drain as rd

CFG = {
    "restart_bin": "/tmp/fake-handoff.sh",
    "restart_service": "agent-telegram.service",
    "restart_mode": "user",
    "restart_target_pane": "agent-telegram-bot:0",
    "handoff_file": "/tmp/HANDOFF.md",
    "sudo_user": "claude",
}


def split_wrapper(argv):
    """-> (wrapper_head, account, inner) for an argv starting with the repair_lease CLI."""
    assert any(a.endswith("repair_lease.py") for a in argv[:3]), argv[:4]
    i = argv.index("--")
    return argv[:i], argv[argv.index("--account") + 1], argv[i + 1:]


def fake_leased_factory(status, calls):
    @contextlib.contextmanager
    def fake(account, **kw):
        calls.append((account, kw))
        yield rl.Lease(status, account, "k", holder="codex-fallback", until="t")
    return fake


class TestRestartArgvChokepoint(unittest.TestCase):
    def test_leased_argv_wraps_before_the_sudo_hop(self):
        with patch.object(cfm, "_current_user", return_value="agent-recovery"):
            argv = cfm.build_restart_argv(CFG, "orchestrator", leased=True)
        _, account, inner = split_wrapper(argv)
        self.assertEqual(account, "claude")
        self.assertEqual(inner[:5], ["sudo", "-nu", "claude", "bash", "-c"])
        self.assertIn("handoff_and_restart", inner[-1].replace("fake-handoff", "handoff_and_restart"))

    def test_leased_self_account(self):
        cfg = dict(CFG, sudo_user="agent-recovery")
        with patch.object(cfm, "_current_user", return_value="agent-recovery"):
            argv = cfm.build_restart_argv(cfg, "recovery", leased=True)
        _, account, inner = split_wrapper(argv)
        self.assertEqual(account, "agent-recovery")
        self.assertEqual(inner[:2], ["bash", "-c"])

    def test_default_is_unwrapped(self):
        with patch.object(cfm, "_current_user", return_value="agent-recovery"):
            argv = cfm.build_restart_argv(CFG, "orchestrator")
        self.assertEqual(argv[:3], ["sudo", "-nu", "claude"])

    def test_fire_restart_detached_dispatches_wrapped_argv(self):
        run = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))
        with patch.object(cfm, "_current_user", return_value="agent-recovery"), \
             patch.object(cfm.subprocess, "run", run), \
             patch.object(cfm.subprocess, "Popen", side_effect=AssertionError("Popen")):
            cfm.fire_restart_detached(CFG, "orchestrator")
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "systemd-run")
        tail = argv[argv.index("--") + 1:]
        _, account, inner = split_wrapper(tail)
        self.assertEqual(account, "claude")
        self.assertEqual(inner[:3], ["sudo", "-nu", "claude"])

    def test_fire_restart_blocking_popen_gets_wrapped_argv(self):
        proc = MagicMock()
        proc.stdout = iter([])
        proc.wait.return_value = 0
        popen = MagicMock(return_value=proc)
        with patch.object(cfm, "_current_user", return_value="agent-recovery"), \
             patch.object(cfm.subprocess, "Popen", popen):
            cfm.fire_restart(CFG, "orchestrator")
        _, account, inner = split_wrapper(popen.call_args.args[0])
        self.assertEqual((account, inner[:3]), ("claude", ["sudo", "-nu", "claude"]))

    def test_channel_liveness_remediation_uses_the_detached_chokepoint(self):
        self.assertIs(clm.fire_restart_detached, cfm.fire_restart_detached)


class TestRestartDrain(unittest.TestCase):
    def _launch(self, user):
        calls = []

        def capture(cmd, **kw):
            calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="", stderr="")

        cfg = rd.DRAIN_AGENT_CONFIG["recovery"]
        with patch.object(rd.subprocess, "run", side_effect=capture), \
             patch.object(rd, "_own_account", return_value=user):
            rd._fire_restart(cfg, "recovery", skip_ack=True)
        return [c for c in calls if c and c[0] == "systemd-run"][0]

    def test_recovery_drain_wraps_with_self_lease(self):
        argv = self._launch("agent-recovery")
        _, account, inner = split_wrapper(argv[argv.index("--") + 1:])
        self.assertEqual(account, "agent-recovery")
        self.assertEqual(inner[:2], ["bash", "-c"])

    def test_other_accounts_drain_is_not_wrapped(self):
        # their drain runs as the seat itself, which cannot take the lease (sudoers is Recovery's)
        argv = self._launch("claude")
        self.assertEqual(argv[argv.index("--") + 1:][:2], ["bash", "-c"])


class TestKeySends(unittest.TestCase):
    def test_cap_modal_escape_takes_lease_and_skips_when_held(self):
        for status, expect_sent in ((rl.ACQUIRED, True), (rl.HELD_BY_OTHER, False)):
            with self.subTest(status=status):
                calls, run = [], MagicMock(return_value=MagicMock(returncode=0))
                with patch.object(cap.repair_lease, "leased", fake_leased_factory(status, calls)), \
                     patch.object(cap.subprocess, "run", run), \
                     patch.object(cap.getpass, "getuser", return_value="agent-recovery"):
                    ok = cap._send_escape("claude", "agent-telegram-bot:0")
                self.assertEqual(calls[0][0], "claude")
                self.assertEqual(calls[0][1].get("max_hold"), rl.SHORT_MAX_HOLD_S)
                self.assertEqual(run.called, expect_sent)
                self.assertEqual(ok, expect_sent)

    def test_activity_monitor_bare_enter_takes_lease_and_skips_when_held(self):
        cfg = {"tmux_target_pane": "p:0", "sudo_user": "claude"}
        for status, expect_sent in ((rl.ACQUIRED, True), (rl.HELD_BY_OTHER, False)):
            with self.subTest(status=status):
                calls, run = [], MagicMock(return_value=MagicMock(returncode=0))
                with patch.object(am.repair_lease, "leased", fake_leased_factory(status, calls)), \
                     patch.object(am.subprocess, "run", run):
                    ok = am.send_bare_enter(cfg)
                self.assertEqual(calls[0][0], "claude")
                self.assertEqual(run.called, expect_sent)
                self.assertEqual(ok, expect_sent)

    def test_codex_modal_key_takes_lease_and_refuses_when_held(self):
        calls, run = [], MagicMock(return_value=MagicMock(returncode=0, stderr=""))
        with patch.object(cmm.repair_lease, "leased", fake_leased_factory(rl.ACQUIRED, calls)), \
             patch.object(cmm.subprocess, "run", run):
            cmm.send_codex_key("Enter", pane="p", user="codex")
        self.assertEqual(calls[0][0], "codex")
        self.assertTrue(run.called)
        calls, run = [], MagicMock()
        with patch.object(cmm.repair_lease, "leased", fake_leased_factory(rl.HELD_BY_OTHER, calls)), \
             patch.object(cmm.subprocess, "run", run):
            with self.assertRaises(RuntimeError):
                cmm.send_codex_key("Enter", pane="p", user="codex")
        self.assertFalse(run.called)


if __name__ == "__main__":
    unittest.main()
