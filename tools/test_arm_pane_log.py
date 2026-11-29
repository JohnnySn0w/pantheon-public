"""T-6541: arm_pane_log.sh hands tmux an exact "=S:w" pane target (never a bare session name,
which tmux prefix-matches onto another seat's pane). A stub tmux on PATH records every argv;
the real tmux server is never touched."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "arm_pane_log.sh"

STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$TMUX_STUB_LOG"
if [[ "$1" == display-message ]]; then echo 0; fi
exit 0
"""


class ArmPaneLogExactTarget(unittest.TestCase):
    def _run(self, pane: str) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "bin").mkdir()
            stub = base / "bin" / "tmux"
            stub.write_text(STUB)
            stub.chmod(0o755)
            log = base / "tmux.log"
            env = dict(os.environ, PATH=f"{base / 'bin'}:{os.environ['PATH']}",
                       TMUX_STUB_LOG=str(log), HOME=str(base / "home"),
                       PANE_LOG_DIR=str(base / "logs"))
            env.pop("TMUX", None)
            r = subprocess.run(["bash", str(SCRIPT), pane, "agent"], env=env,
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return log.read_text().splitlines()

    def _targets(self, pane: str) -> list[tuple[str, str]]:
        out = []
        for line in self._run(pane):
            words = line.split()
            out.append((words[0], words[words.index("-t") + 1]))
        return out

    def _assert_exact(self, pane: str, want: str) -> None:
        self.assertEqual(self._targets(pane),
                         [("display-message", want), ("pipe-pane", want)])

    def test_session_window_gets_equals(self):
        self._assert_exact("agent-specialist:0", "=agent-specialist:0")

    def test_bare_session_gets_equals_and_colon(self):
        self._assert_exact("agent-specialist", "=agent-specialist:")

    def test_bare_equals_session_gets_colon(self):
        self._assert_exact("=agent-specialist", "=agent-specialist:")

    def test_already_exact_passes_through(self):
        self._assert_exact("=agent-specialist:0", "=agent-specialist:0")

    def test_id_target_passes_through(self):
        self._assert_exact("%5", "%5")


if __name__ == "__main__":
    unittest.main()
