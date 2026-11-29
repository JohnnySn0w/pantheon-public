"""T-6686: forbid unittest.addModuleCleanup in test files.

pytest (9.1.1 here, _pytest/python.py:571-580) runs setUpModule/tearDownModule but never
the callbacks registered with unittest.addModuleCleanup. A patch started in setUpModule and
stopped only that way leaks into every later module of the same process (T-6644: CI
43742084481 broke test_seat_state). Use an explicit, idempotent tearDownModule instead.
The scan is AST-based, so a comment or string that merely names the API is not a hit.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCAN_GLOBS = ("tools/**/test_*.py", "harness/**/test_*.py")
MESSAGE = ("pytest never runs unittest.addModuleCleanup callbacks; stop patches and restore "
           "shared state in an explicit tearDownModule (see tools/test_fleet_health.py, "
           "T-6644/T-6686)")


def calls_add_module_cleanup(source: str) -> list[int]:
    """Line numbers of calls to addModuleCleanup (bare or attribute form)."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if name == "addModuleCleanup":
                lines.append(node.lineno)
    return lines


def _test_files() -> list[Path]:
    out = []
    for pattern in SCAN_GLOBS:
        for path in sorted(REPO.glob(pattern)):
            if ".claude" in path.relative_to(REPO).parts:
                continue
            out.append(path)
    return out


class NoModuleCleanupLint(unittest.TestCase):
    def test_no_test_file_uses_add_module_cleanup(self):
        offenders = []
        for path in _test_files():
            text = path.read_text(encoding="utf-8")
            # Any call (attribute, bare, or aliased import) must spell the name somewhere in
            # the file, so a substring prefilter is exact and skips parsing ~23 MiB of source.
            if "addModuleCleanup" not in text:
                continue
            try:
                hits = calls_add_module_cleanup(text)
            except SyntaxError:
                continue
            offenders += [f"{path.relative_to(REPO)}:{n}" for n in hits]
        self.assertEqual(offenders, [], f"{MESSAGE}: {offenders}")

    def test_scan_finds_call_forms_but_not_comments(self):
        self.assertEqual(calls_add_module_cleanup("import unittest\nunittest.addModuleCleanup(f)\n"), [2])
        self.assertEqual(calls_add_module_cleanup("from unittest import addModuleCleanup\naddModuleCleanup(f)\n"), [2])
        self.assertEqual(calls_add_module_cleanup("# addModuleCleanup(f)\nx = 'addModuleCleanup'\n"), [])

    def test_scan_covers_files_and_skips_claude(self):
        files = _test_files()
        self.assertIn(REPO / "tools" / "test_recovery_watcher.py", files)
        self.assertFalse([f for f in files if ".claude" in f.relative_to(REPO).parts])


if __name__ == "__main__":
    unittest.main()
