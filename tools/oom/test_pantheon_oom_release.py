"""Tests for tools/oom/pantheon-oom-release (T-6685): the NOPASSWD root entry point must take
exactly one persona, act only on a recorded hold, and pass nothing else to the killer."""
import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "pantheon-oom-release"
_loader = importlib.machinery.SourceFileLoader("pantheon_oom_release", str(_SRC))
_spec = importlib.util.spec_from_loader("pantheon_oom_release", _loader)
rel = importlib.util.module_from_spec(_spec)
_loader.exec_module(rel)


class ReleaseWrapperTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.holds = Path(self._td.name) / "holds.json"
        self.calls = []

    def _main(self, argv):
        return rel.main(argv, killer="/k.py", holds=str(self.holds),
                        run=lambda cmd, **kw: self.calls.append((cmd, kw)) or 0)

    def test_releases_a_recorded_hold_with_a_fixed_argv(self):
        self.holds.write_text(json.dumps({"orchestrator": {"reason": "oom kill"}}))
        self.assertEqual(self._main(["orchestrator"]), 0)
        self.assertEqual(self.calls, [(["/usr/bin/python3", "-I", "/k.py", "--release", "orchestrator"],
                                       {"env": rel.CLEAN_ENV})])
        self.assertEqual(set(rel.CLEAN_ENV), {"PATH", "LANG"})      # nothing from the caller

    def test_refuses_anything_but_one_plain_persona(self):
        self.holds.write_text(json.dumps({"orchestrator": {}}))
        for argv in ([], ["orchestrator", "--once"], ["--state-dir=/etc"], ["../etc"], ["Orchestrator"],
                     ["orchestrator;id"], ["a" * 40]):
            with self.subTest(argv=argv):
                self.assertEqual(self._main(argv), 2)
        self.assertEqual(self.calls, [])

    def test_no_recorded_hold_does_nothing(self):
        self.holds.write_text(json.dumps({"artisan": {}}))
        self.assertEqual(self._main(["orchestrator"]), 3)
        self.holds.unlink()
        self.assertEqual(self._main(["orchestrator"]), 3)
        self.assertEqual(self.calls, [])

    def test_unreadable_holds_file_refuses(self):
        self.holds.write_text("{not json")
        self.assertEqual(self._main(["orchestrator"]), 1)
        self.holds.write_text("[]")
        self.assertEqual(self._main(["orchestrator"]), 3)
        self.assertEqual(self.calls, [])

    def test_runs_isolated(self):
        self.assertEqual(_SRC.read_text().splitlines()[0], "#!/usr/bin/python3 -I")


if __name__ == "__main__":
    unittest.main()
