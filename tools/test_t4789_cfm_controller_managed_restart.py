"""T-4789: a seat whose runtime controller is active never restarts via seat-relaunch.

context_fill_monitor's bespoke seat-relaunch kills the tmux server and replays a
captured argv outside the controller, ignoring overrides/holds.json. A seat with
an active pantheon-runtime-controller@<persona> unit restarts through the
controller instead (handoff_and_restart.sh --supervisor control-plane: end the
pane, controller re-runs selection). systemctl, tmux and subprocess are mocked.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import tools.context_fill_monitor as cfm  # noqa: E402

BESPOKE_CFG = {
    "sudo_user": "agent_sub1",
    "bespoke_relaunch": True,
    "restart_bin": "/home/agent_sub1/pantheon-config/tools/pantheon-seat-relaunch.sh",
    "restart_target_pane": "agent_sub1-main:0.0",
    "relaunch_session": "agent_sub1-main",
    "relaunch_window": "harness",
    "relaunch_scope_unit": "pantheon-mason-seat.scope",
    "consume_timer": "pantheon-persona-consume@mason.timer",
    "handoff_file": "/home/agent_sub1/HANDOFF.md",
}


def _probe_result(stdout: str, rc: int = 0) -> MagicMock:
    return MagicMock(returncode=rc, stdout=stdout, stderr="")


class ControllerStateProbeTests(unittest.TestCase):
    def _state(self, **run_kwargs) -> str:
        with patch.object(cfm, "_current_user", return_value="agent-recovery"), \
             patch.object(cfm.subprocess, "run", **run_kwargs) as run:
            state = cfm._controller_unit_state(BESPOKE_CFG, "mason")
        cmd = run.call_args[0][0]
        self.assertIn("pantheon-runtime-controller@mason.service", cmd[-1])
        self.assertIn("is-active", cmd[-1])
        return state

    def test_active(self) -> None:
        self.assertEqual(self._state(return_value=_probe_result("active\n")), "active")

    def test_inactive_and_dead_are_inactive(self) -> None:
        for word in ("inactive", "dead"):
            self.assertEqual(self._state(return_value=_probe_result(word + "\n", 3)), "inactive")

    def test_failed_controller_is_unknown(self) -> None:
        # A broken controller still means a managed seat: never fall back to seat-relaunch.
        self.assertEqual(self._state(return_value=_probe_result("failed\n", 3)), "unknown")

    def test_timeout_and_garbage_are_unknown(self) -> None:
        self.assertEqual(
            self._state(side_effect=subprocess.TimeoutExpired("systemctl", 1)), "unknown")
        self.assertEqual(self._state(return_value=_probe_result("")), "unknown")
        self.assertEqual(self._state(return_value=_probe_result("weird\n")), "unknown")


class ResolveRestartCfgTests(unittest.TestCase):
    def test_controller_managed_bespoke_routes_through_controller(self) -> None:
        with patch.object(cfm, "_controller_unit_state", return_value="active"):
            cfg = cfm.resolve_restart_cfg(BESPOKE_CFG, "mason")
        self.assertIsNotNone(cfg)
        self.assertFalse(cfg.get("bespoke_relaunch"))
        with patch.object(cfm, "_current_user", return_value="agent-recovery"):
            inner = cfm.build_restart_argv(cfg, "mason")[-1]
        self.assertNotIn("seat-relaunch", inner)
        self.assertIn("/home/agent_sub1/pantheon-config/tools/handoff_and_restart.sh", inner)
        self.assertIn("--service pantheon-persona-consume@mason.service", inner)
        self.assertIn("--supervisor control-plane", inner)
        self.assertIn("--target-pane agent_sub1-main:0.0", inner)

    def test_unmanaged_bespoke_keeps_seat_relaunch(self) -> None:
        with patch.object(cfm, "_controller_unit_state", return_value="inactive"):
            cfg = cfm.resolve_restart_cfg(BESPOKE_CFG, "mason")
        self.assertIs(cfg, BESPOKE_CFG)

    def test_unknown_state_refuses(self) -> None:
        with patch.object(cfm, "_controller_unit_state", return_value="unknown"):
            self.assertIsNone(cfm.resolve_restart_cfg(BESPOKE_CFG, "mason"))

    def test_non_bespoke_cfg_is_never_probed(self) -> None:
        std = {"sudo_user": "orchestrator", "restart_service": "x.service"}
        with patch.object(cfm, "_controller_unit_state") as probe:
            self.assertIs(cfm.resolve_restart_cfg(std, "orchestrator"), std)
        probe.assert_not_called()

    def test_real_mason_config_routes_active_controller_away_from_fallback(self) -> None:
        cfg = cfm.AGENT_CONFIG["mason"]
        self.assertTrue(cfg.get("bespoke_relaunch"))
        self.assertTrue(cfg["restart_bin"].endswith("/pantheon-seat-relaunch.sh"))
        with patch.object(cfm, "_controller_unit_state", return_value="active"):
            routed = cfm.resolve_restart_cfg(cfg, "mason")
        self.assertIsNotNone(routed)
        with patch.object(cfm, "_current_user", return_value="agent-recovery"):
            inner = cfm.build_restart_argv(routed, "mason")[-1]
        self.assertNotIn("pantheon-seat-relaunch.sh", inner)
        self.assertIn("handoff_and_restart.sh", inner)
        self.assertIn("--supervisor control-plane", inner)

    def test_real_artisan_config_has_no_bespoke_fallback(self) -> None:
        cfg = cfm.AGENT_CONFIG["artisan"]
        self.assertNotIn("bespoke_relaunch", cfg)
        self.assertTrue(cfg["restart_bin"].endswith("/handoff_and_restart.sh"))
        with patch.object(cfm, "_controller_unit_state") as probe:
            self.assertIs(cfm.resolve_restart_cfg(cfg, "artisan"), cfg)
        probe.assert_not_called()


class RelaunchFallbackDocumentationTests(unittest.TestCase):
    def test_header_names_the_controller_gate_and_not_the_retired_topology(self) -> None:
        source = (REPO_ROOT / "tools" / "pantheon-seat-relaunch.sh").read_text(
            encoding="utf-8"
        )
        header = source.split("set -u", 1)[0]
        self.assertIn("runtime controller is confirmed inactive", header)
        self.assertIn("ACTIVE routes through handoff_and_restart.sh", header)
        self.assertIn("UNKNOWN/failed refuses", header)
        self.assertNotIn("NOT " + "cut over", header)
        self.assertNotIn("not-" + "cut-over", header)
        self.assertIn("Legacy fallback only after the caller confirms", source)
        self.assertIn("Do not invoke this directly to bypass that gate", source)
        self.assertNotIn("pending orchestrator's ruling", source)

        monitor_source = (REPO_ROOT / "tools" / "context_fill_monitor.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("mason/artisan stay " + "observation_only", monitor_source)
        self.assertNotIn("OBSERVATION-ONLY (archivist", monitor_source)


class FireRestartNeverSeatRelaunchTests(unittest.TestCase):
    def _launched_argvs(self, state: str, fire) -> list[list[str]]:
        argvs: list[list[str]] = []

        def fake_popen(cmd, **_kw):
            argvs.append(cmd)
            proc = MagicMock()
            proc.stdout = iter([])
            proc.wait.return_value = 0
            return proc

        def fake_run(cmd, **_kw):
            argvs.append(cmd)
            return _probe_result("")

        with patch.object(cfm, "_controller_unit_state", return_value=state), \
             patch.object(cfm, "_current_user", return_value="agent-recovery"), \
             patch.object(cfm.subprocess, "Popen", side_effect=fake_popen), \
             patch.object(cfm.subprocess, "run", side_effect=fake_run):
            fire()
        return argvs

    def test_fire_restart_managed_seat_never_invokes_seat_relaunch(self) -> None:
        argvs = self._launched_argvs("active", lambda: cfm.fire_restart(BESPOKE_CFG, "mason"))
        self.assertEqual(len(argvs), 1)
        self.assertNotIn("seat-relaunch", argvs[0][-1])
        self.assertIn("handoff_and_restart.sh", argvs[0][-1])

    def test_fire_restart_unmanaged_seat_still_invokes_seat_relaunch(self) -> None:
        argvs = self._launched_argvs("inactive", lambda: cfm.fire_restart(BESPOKE_CFG, "mason"))
        self.assertEqual(len(argvs), 1)
        self.assertIn("pantheon-seat-relaunch.sh", argvs[0][-1])

    def test_detached_managed_seat_never_invokes_seat_relaunch(self) -> None:
        argvs = self._launched_argvs(
            "active", lambda: cfm.fire_restart_detached(BESPOKE_CFG, "mason"))
        self.assertEqual(len(argvs), 1)
        self.assertNotIn("seat-relaunch", " ".join(argvs[0]))

    def test_detached_unmanaged_seat_still_invokes_seat_relaunch(self) -> None:
        argvs = self._launched_argvs(
            "inactive", lambda: cfm.fire_restart_detached(BESPOKE_CFG, "mason"))
        self.assertEqual(len(argvs), 1)
        self.assertIn("pantheon-seat-relaunch.sh", " ".join(argvs[0]))

    def test_unknown_state_launches_nothing(self) -> None:
        for fire in (
            lambda: cfm.fire_restart(BESPOKE_CFG, "mason"),
            lambda: cfm.fire_restart_detached(BESPOKE_CFG, "mason"),
        ):
            self.assertEqual(self._launched_argvs("unknown", fire), [])
        with patch.object(cfm, "_controller_unit_state", return_value="unknown"):
            ok, _out = cfm.fire_restart(BESPOKE_CFG, "mason")
            self.assertFalse(ok)
            ok, _out, _unit = cfm.fire_restart_detached(BESPOKE_CFG, "mason")
            self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
