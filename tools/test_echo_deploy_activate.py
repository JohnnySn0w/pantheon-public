"""Tests for echo_deploy_agent activate / rollback / status / prune with injected runners.

systemctl and journalctl are faked behind Agent(run=...); no real systemd, no network.
"""
from __future__ import annotations

import io
import json
import os
import unittest

from tools.echo_deploy import deploy
from tools.echo_deploy import echo_deploy_agent as agent
from tools.test_echo_deploy import AgentCase, make_tar, sha


class FakeSystem:
    """Scripted systemctl/journalctl. `fail_for` is the release basename whose start is bad."""

    def __init__(self, root):
        self.root = root
        self.enables = []
        self.restarts = []
        self.disables = []
        self.stops = 0
        self.events = []
        self.enabled = False
        self.journal_rc = 0
        self.bad_rc = {}  # release sha -> journalctl exit code while it is current
        self.active_ok = False
        self.journal = ""
        self.restart_rc = 0
        self.disable_rc = 0
        self.bad = {}  # release sha -> journal text emitted while it is current

    def current(self):
        return os.path.basename(os.path.realpath(os.path.join(self.root, "current")))

    def __call__(self, cmd, timeout=30.0):
        if cmd[:4] == ["systemctl", "--user", "enable", "--now"]:
            self.enables.append(self.current())
            self.events.append(("enable", self.current()))
            self.enabled = True
            self.active_ok = True
            return 0, ""
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            self.restarts.append(self.current())
            self.events.append(("restart", self.current()))
            return self.restart_rc, "" if self.restart_rc == 0 else "boom"
        if cmd[:4] == ["systemctl", "--user", "disable", "--now"]:
            self.disables.append(self.current())
            self.events.append(("disable", self.current()))
            if self.disable_rc:
                return self.disable_rc, "disable boom"
            self.enabled = False
            self.active_ok = False
            return 0, ""
        if cmd[:3] == ["systemctl", "--user", "stop"]:
            self.stops += 1
            return 0, ""
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return (0, "active\n") if self.active_ok else (3, "failed\n")
        if cmd[:3] == ["systemctl", "--user", "is-enabled"]:
            return (0, "enabled\n") if self.enabled else (1, "disabled\n")
        if cmd[0] == "journalctl":
            rc = self.bad_rc.get(self.current(), self.journal_rc)
            if rc:
                return rc, "No journal files were opened due to insufficient permissions.\n"
            return 0, self.bad.get(self.current(), self.journal)
        raise AssertionError(f"unexpected command {cmd}")


class FlowCase(AgentCase):
    def setUp(self):
        super().setUp()
        self.sys = FakeSystem(self.root)
        self.clock = [0.0]
        self.probe_ok = True
        self.probes = 0

    def mk(self):
        def probe():
            self.probes += 1
            return self.probe_ok, "probe"

        def sleep(s):
            self.clock[0] += s

        return self.agent(run=self.sys, probe=probe, clock=lambda: self.clock[0], sleep=sleep, now=lambda: 1.8e9)

    def release(self, tag: str) -> str:
        data = make_tar(files={"echo": tag.encode()})
        self.mk().install(sha(data), io.BytesIO(data))
        return sha(data)

    def live(self, tag: str) -> str:
        s = self.release(tag)
        self.assertTrue(self.mk().activate(s)["ok"])
        return s


class ActivateTest(FlowCase):
    def test_activate_success_swaps_symlink_and_enables_now(self):
        a = self.release("a")
        res = self.mk().activate(a)
        self.assertTrue(res["ok"])
        self.assertEqual(os.path.realpath(os.path.join(self.root, "current")),
                         os.path.realpath(os.path.join(self.root, "releases", a)))
        self.assertEqual(self.sys.enables, [a])
        self.assertEqual(self.sys.restarts, [])
        self.assertTrue(self.sys.enabled)
        self.assertEqual(self.probes, 1)

    def test_activate_uninstalled_refused(self):
        with self.assertRaises(agent.AgentError):
            self.mk().activate("f" * 64)

    def test_second_activate_tracks_previous(self):
        a = self.live("a")
        b = self.release("b")
        res = self.mk().activate(b)
        self.assertEqual((res["current"], res["previous"]), (b, a))
        self.assertEqual(self.sys.enables, [a, b])
        self.assertEqual(self.sys.restarts, [b])

    def test_auto_rollback_on_journal_error(self):
        a = self.live("a")
        b = self.release("b")
        self.sys.bad[b] = "2026 ERROR echo: kaput\n"
        res = self.mk().activate(b)
        self.assertFalse(res["ok"])
        self.assertTrue(res["rolled_back"])
        self.assertTrue(res["rollback_verified"])
        self.assertIn("journal ERROR", res["reason"])
        self.assertEqual(self.sys.current(), a)
        self.assertEqual(self.sys.restarts, [b, a])
        self.assertEqual(self.mk()._state(), {"current": a, "previous": None})

    def test_auto_rollback_on_unit_inactive_after_timeout(self):
        a = self.live("a")
        b = self.release("b")
        orig = self.sys.__call__

        def flaky(cmd, timeout=30.0):
            if cmd[:3] == ["systemctl", "--user", "is-active"] and self.sys.current() == b:
                return 3, "activating\n"
            return orig(cmd, timeout)

        ag = self.mk()
        ag.run = flaky
        res = ag.activate(b)
        self.assertFalse(res["ok"])
        self.assertIn("unit not active", res["reason"])
        self.assertGreaterEqual(self.clock[0], 60.0)
        self.assertEqual(self.sys.current(), a)

    def test_auto_rollback_on_failed_probe(self):
        a = self.live("a")
        b = self.release("b")
        ag = self.mk()
        calls = []

        def probe():
            calls.append(self.sys.current())
            return self.sys.current() != b, "status not ok"

        ag.probe = probe
        res = ag.activate(b)
        self.assertFalse(res["ok"])
        self.assertIn("probe failed", res["reason"])
        self.assertTrue(res["rolled_back"])
        self.assertEqual(self.sys.current(), a)

    def test_auto_rollback_on_restart_failure(self):
        a = self.live("a")
        b = self.release("b")
        self.sys.restart_rc = 1
        res = self.mk().activate(b)
        self.assertFalse(res["ok"])
        self.assertIn("systemctl restart", res["reason"])

    def test_first_ever_activate_failure_has_nothing_to_roll_back_to(self):
        a = self.release("a")
        self.sys.bad[a] = "ERROR x\n"
        self.sys.disable_rc = 1
        res = self.mk().activate(a)
        self.assertFalse(res["ok"])
        self.assertFalse(res["rolled_back"])
        self.assertFalse(res["unit_disabled"])
        self.assertEqual(res["current"], a)
        self.assertIn("systemctl disable --now rc=1", res["disable_error"])
        self.assertEqual(self.sys.disables, [a])
        self.assertEqual(self.sys.events[-1], ("disable", a))
        self.assertTrue(self.sys.active_ok)
        self.assertTrue(self.sys.enabled)
        self.assertEqual(self.sys.current(), a)
        self.assertTrue(os.path.lexists(os.path.join(self.root, "current")))
        self.assertEqual(self.mk()._state(), {"current": a, "previous": None})

    def test_old_error_lines_before_activate_are_not_consulted(self):
        # journalctl is asked --since the activate time (UTC stamp), not for all history
        seen = []
        a = self.release("a")
        ag = self.mk()
        orig = ag.run

        def spy(cmd, timeout=30.0):
            if cmd[0] == "journalctl":
                seen.append(cmd)
            return orig(cmd, timeout)

        ag.run = spy
        ag.activate(a)
        self.assertIn("--since", seen[0])
        self.assertTrue(seen[0][seen[0].index("--since") + 1].endswith("UTC"))


class RollbackStatusPruneTest(FlowCase):
    def test_rollback_repoints_to_previous(self):
        a = self.live("a")
        b = self.live("b")
        self.assertTrue(self.mk().deactivate()["ok"])
        res = self.mk().rollback()
        self.assertEqual((res["ok"], res["current"], res["previous"], self.sys.current(),
                          self.sys.active_ok, self.sys.enabled),
                         (True, a, b, a, True, True))

    def test_rollback_without_previous_refused(self):
        self.live("a")
        with self.assertRaises(agent.AgentError):
            self.mk().rollback()

    def test_rollback_verify_failure_reported(self):
        a = self.live("a")
        b = self.live("b")
        self.sys.bad[a] = "ERROR still bad\n"
        res = self.mk().rollback()
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "verify-failed")

    def test_prune_keeps_current_and_previous_only(self):
        shas = [self.live(t) for t in "abc"]
        shas.append(self.release("d"))  # installed, never activated: not current/previous
        self.mk().activate(shas[2])  # re-activating the current keeps previous; d is pruned
        left = sorted(os.listdir(os.path.join(self.root, "releases")))
        # shas[3] was installed but never activated and is pruned by the activate of shas[2]
        self.assertEqual(left, sorted(shas[1:3]))
        self.assertEqual(len(left), 2)

    def test_prune_never_touches_config_secrets_data(self):
        for d in ("config", "secrets", "data"):
            os.makedirs(os.path.join(self.root, d))
            open(os.path.join(self.root, d, "keep"), "w").close()
        for t in "abc":
            self.live(t)
        for d in ("config", "secrets", "data"):
            self.assertTrue(os.path.exists(os.path.join(self.root, d, "keep")))

    def test_status_reports_state_unit_and_last_20_lines(self):
        a = self.live("a")
        b = self.live("b")
        self.sys.journal = "".join(f"line {i} WARN w\ninfo noise\n" for i in range(30))
        res = self.mk().status()
        self.assertEqual((res["current"], res["previous"], res["unit"], res["enabled"]),
                         (b, a, "active", "enabled"))
        self.assertEqual(len(res["warn_error_lines"]), 20)
        self.assertTrue(res["warn_error_lines"][-1].startswith("line 29"))

    def test_status_via_main_is_one_json_line(self):
        out = io.StringIO()
        rc = agent.main(env={"SSH_ORIGINAL_COMMAND": "status"}, stdin=io.BytesIO(), stdout=out,
                        run=self.sys, config_path=self.config_file(), config_owner_uid=os.getuid())
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["op"], "status")

    def test_deactivate_disables_unit_and_preserves_release_state(self):
        a = self.live("a")
        b = self.live("b")
        before_state = self.mk()._state()
        before_link = os.readlink(os.path.join(self.root, "current"))
        before_releases = sorted(os.listdir(os.path.join(self.root, "releases")))

        res = self.mk().deactivate()

        self.assertEqual(res, {"ok": True, "op": "deactivate", "current": b, "previous": a})
        self.assertEqual(self.sys.disables, [b])
        self.assertFalse(self.sys.active_ok)
        self.assertFalse(self.sys.enabled)
        self.assertEqual(self.mk()._state(), before_state)
        self.assertEqual(os.readlink(os.path.join(self.root, "current")), before_link)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "releases"))), before_releases)

    def test_deactivate_via_main_is_one_json_line(self):
        a = self.live("a")
        out = io.StringIO()
        rc = agent.main(env={"SSH_ORIGINAL_COMMAND": "deactivate"}, stdin=io.BytesIO(), stdout=out,
                        run=self.sys, config_path=self.config_file(), config_owner_uid=os.getuid())
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()),
                         {"current": a, "ok": True, "op": "deactivate", "previous": None})

    def test_client_exposes_exact_deactivate_verb(self):
        calls = []

        def runner(cmd, stdin_path=None):
            calls.append((cmd, stdin_path))
            return 0, json.dumps({"ok": True, "op": "deactivate"}) + "\n"

        rc = deploy.main(["deactivate", "--key", "/k", "--host", "h"], runner=runner)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0][-1], "deactivate")
        self.assertIsNone(calls[0][1])


if __name__ == "__main__":
    unittest.main()
