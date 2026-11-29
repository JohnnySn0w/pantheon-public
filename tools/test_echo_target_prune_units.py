"""T-6121: the echo-target-prune unit pair carries the size cap and runs hourly, and is
listed for orchestrator in expected-units.yaml. Static content checks; nothing touches systemd."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
SYSTEMD = REPO / "tools" / "systemd"


class EchoTargetPruneUnitTests(unittest.TestCase):
    def test_service_passes_host_floor_and_bounded_cadence_state(self) -> None:
        text = (SYSTEMD / "pantheon-echo-target-prune.service").read_text(encoding="utf-8")
        execs = re.findall(r"^ExecStart=(.*)$", text, re.M)
        self.assertEqual(execs, [
            "/usr/bin/python3 %h/pantheon-config/tools/echo_target_prune.py --superseded-hours 6 "
            "--max-gb 16 --min-free-gb 24 --ineffective-state "
            "%h/.local/state/pantheon/echo-target-prune-ineffective.json"])
        self.assertIn("SuccessExitStatus=0", text)
        self.assertIn("OnFailure=pantheon-unit-failure-alert@%n.service", text)
        self.assertNotIn("SuccessExitStatus=0 4", text)

    def test_timer_is_hourly_at_minute_40(self) -> None:
        text = (SYSTEMD / "pantheon-echo-target-prune.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* *:40:00 UTC", text)
        self.assertNotIn("00/4", text)

    def test_expected_units_lists_it_under_orchestrator(self) -> None:
        # T-6420: installer-owned, so it is rendered from instance.yaml (echo_target_prune
        # owner_persona), not hand-listed in expected-units.yaml.
        from tools import systemd_drift_sweep as sweep

        rendered = sweep.render_expected_from_installer()
        orchestrator = {e["unit"]: e["enabled"] for e in rendered["orchestrator"]}
        self.assertIs(orchestrator["pantheon-echo-target-prune.timer"], True)
        self.assertIs(orchestrator["pantheon-echo-target-prune.service"], False)
        self.assertNotIn("pantheon-echo-target-prune.timer", {e["unit"] for e in rendered["recovery"]})


if __name__ == "__main__":
    unittest.main()
