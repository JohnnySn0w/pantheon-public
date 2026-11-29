"""Regression gate for the vendored-skill provenance records (T-6124).

Every "sha256 vendored copy" cell in skills/vendored/*/UPSTREAM.md must equal the sha256 of the
named file in the tree, and every ADAPTATIONS.diff must parse as a unified diff whose hunk line
counts match their headers. Reads the committed tree only.
"""
from __future__ import annotations

import hashlib
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDORED = REPO_ROOT / "skills" / "vendored"
ROW = re.compile(r"^\| `([^`]+)` \| `?([0-9a-f]{64}|authored)`? \| `([0-9a-f]{64})` \|", re.M)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def vendor_dirs() -> list[Path]:
    return sorted(p.parent for p in VENDORED.glob("*/UPSTREAM.md"))


def hunk_problems(text: str) -> list[str]:
    """Return a list of problems found in a unified diff (empty = well-formed)."""
    problems: list[str] = []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    i, n_hunks = 0, 0
    while i < len(lines):
        line = lines[i]
        m = HUNK.match(line)
        if not m:
            if not (line.startswith(("diff ", "--- ", "+++ ")) or line.startswith("\\ ")):
                problems.append(f"line {i + 1}: stray line outside a hunk: {line[:60]!r}")
            i += 1
            continue
        n_hunks += 1
        want_old = int(m.group(2) if m.group(2) is not None else 1)
        want_new = int(m.group(4) if m.group(4) is not None else 1)
        start, old, new = i + 1, 0, 0
        i += 1
        while i < len(lines) and (old < want_old or new < want_new):
            tag = lines[i][:1]
            if tag == " " or lines[i] == "":
                old += 1
                new += 1
            elif tag == "-":
                old += 1
            elif tag == "+":
                new += 1
            elif tag == "\\":
                pass
            else:
                break
            i += 1
        while i < len(lines) and lines[i].startswith("\\ "):
            i += 1
        if (old, new) != (want_old, want_new):
            problems.append(f"hunk at line {start}: header says -{want_old} +{want_new}, body has -{old} +{new}")
    if n_hunks == 0:
        problems.append("no hunks")
    return problems


class VendoredUpstreamRecords(unittest.TestCase):
    def test_vendor_dirs_found(self):
        self.assertTrue(vendor_dirs(), "no skills/vendored/*/UPSTREAM.md found")

    def test_vendored_copy_hashes_match_tree(self):
        for vdir in vendor_dirs():
            rows = ROW.findall((vdir / "UPSTREAM.md").read_text(encoding="utf-8"))
            self.assertTrue(rows, f"{vdir.name}: no file-list rows parsed")
            for rel, _upstream, recorded in rows:
                with self.subTest(file=rel):
                    path = VENDORED / rel
                    self.assertTrue(path.is_file(), f"{rel}: named in UPSTREAM.md but missing")
                    actual = hashlib.sha256(path.read_bytes()).hexdigest()
                    self.assertEqual(recorded, actual, f"{rel}: UPSTREAM.md sha256 is stale")

    def test_adaptations_diff_is_well_formed(self):
        for vdir in vendor_dirs():
            diff = vdir / "ADAPTATIONS.diff"
            with self.subTest(vendor=vdir.name):
                self.assertTrue(diff.is_file(), f"{vdir.name}: ADAPTATIONS.diff missing")
                self.assertEqual([], hunk_problems(diff.read_text(encoding="utf-8")))

    def test_hunk_checker_catches_bad_counts(self):
        good = "--- a\n+++ b\n@@ -1,2 +1,2 @@\n x\n-y\n+z\n"
        self.assertEqual([], hunk_problems(good))
        self.assertTrue(hunk_problems(good.replace("-1,2 +1,2", "-1,3 +1,2")))
        self.assertTrue(hunk_problems(good.replace(" x\n", " x\n- ENTRY: y\n+ prose\n")))


if __name__ == "__main__":
    unittest.main()
