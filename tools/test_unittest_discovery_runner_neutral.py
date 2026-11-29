"""Regression tests for seams that must work under literal unittest discovery."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent


class LiteralUnittestDiscovery(unittest.TestCase):
    def _assert_discovered(self, pattern: str, test_name: str) -> None:
        env = os.environ.copy()
        for name in ("PYTEST_CURRENT_TEST", "PYTHONPATH", "PYTHONSTARTUP"):
            env.pop(name, None)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-v",
                "tools",
                "-p",
                pattern,
                "-k",
                test_name,
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = result.stdout + result.stderr
        self.assertIn(test_name, output, output)
        self.assertEqual(result.returncode, 0, output)

    def test_real_home_guard_is_runner_neutral(self):
        self._assert_discovered(
            "test_persona_orientation_vendored_skills.py",
            "test_main_branch_still_refused_under_pytest_marker",
        )

    def test_shared_parser_identity_is_runner_neutral(self):
        self._assert_discovered(
            "test_shell_suite_coverage.py",
            "test_the_guards_share_one_argv_parser",
        )

    def test_worker_entry_shim_stays_import_minimal(self):
        self._assert_discovered(
            "test_worker_guard_v2.py",
            "test_main_thread_is_silent_and_skips_the_guard_body",
        )


if __name__ == "__main__":
    unittest.main()
