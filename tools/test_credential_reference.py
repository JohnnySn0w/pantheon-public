"""T-6597 PR-1: the ORG-051 credential reference contract (stdlib-only, no I/O)."""

from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

from tools import credential_reference as cr

SRC = Path(__file__).resolve().parent / "credential_reference.py"

OLD_PATTERN = (
    r"^[A-Za-z0-9](?:[A-Za-z0-9_.:@-]{0,62}[A-Za-z0-9])?"
    r"(?:/[A-Za-z0-9](?:[A-Za-z0-9_.:@-]{0,62}[A-Za-z0-9])?)*$"
)


class IdentifierTests(unittest.TestCase):
    def test_grammar_pattern_equals_the_old_literal(self) -> None:
        self.assertEqual(cr.IDENTIFIER_RE.pattern, OLD_PATTERN)

    def test_max_identifier_length(self) -> None:
        self.assertEqual(cr.MAX_IDENTIFIER_LENGTH, 128)

    def test_accept_reject_table(self) -> None:
        ok = ["telegram/orchestrator/bot-token", "a", "A1", "a.b:c@d_e-f", "x" * 62 + "/" + "y" * 62]
        bad = ["a//b", "-a", "a-", "", "/a", "a/", "a b", "a" * 65 + "/b", "a/" * 64 + "a", "x" * 129,
               "../x", "a\nb"]
        for value in ok:
            with self.subTest(ok=value):
                cr.validate_identifier("id", value)
        for value in bad:
            with self.subTest(bad=value):
                with self.assertRaises(ValueError):
                    cr.validate_identifier("id", value)
        with self.assertRaises(ValueError):
            cr.validate_identifier("id", 7)  # type: ignore[arg-type]


class StdlibOnlyTests(unittest.TestCase):
    def test_module_imports_only_the_stdlib(self) -> None:
        tree = ast.parse(SRC.read_text(encoding="utf-8"))
        bad = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                bad += [a.name for a in node.names if a.name.split(".")[0] not in sys.stdlib_module_names]
            elif isinstance(node, ast.ImportFrom):
                if node.level or (node.module or "").split(".")[0] not in sys.stdlib_module_names:
                    bad.append("." * node.level + (node.module or ""))
        self.assertEqual(bad, [])


class CredentialRefTests(unittest.TestCase):
    def _ref(self, **over):
        loc = Path("/etc/x/cred/token")
        kw = dict(
            credential_id="telegram-approval-bot", kind="bearer-token", provider="host-file",
            location=loc, owner_uid=1, owner_gid=2, mode=0o600,
            host_file=cr.HostFileConstraints(parent_dir=loc.parent, parent_owner_uid=1,
                                             parent_owner_gid=2, parent_mode=0o700),
        )
        kw.update(over)
        return cr.CredentialRef(**kw)

    def test_valid_host_file_ref(self) -> None:
        ref = self._ref()
        self.assertEqual(ref.host_file.parent_mode, 0o700)
        self.assertIsNone(ref.expires_at)
        self.assertEqual(ref.mode, 0o600)

    def test_string_location_is_coerced_to_path(self) -> None:
        loc = "/etc/x/cred/token"
        ref = self._ref(location=loc, host_file=cr.HostFileConstraints("/etc/x/cred", 1, 2))
        self.assertIsInstance(ref.location, Path)
        self.assertIsInstance(ref.host_file.parent_dir, Path)

    def test_host_file_requires_constraints(self) -> None:
        with self.assertRaises(ValueError):
            self._ref(host_file=None)

    def test_parent_must_match_location(self) -> None:
        with self.assertRaises(ValueError):
            self._ref(host_file=cr.HostFileConstraints(Path("/other"), 1, 2))

    def test_mode_ranges(self) -> None:
        for mode in (-1, 0o1000):
            with self.assertRaises(ValueError):
                self._ref(mode=mode)
            with self.assertRaises(ValueError):
                cr.HostFileConstraints(Path("/etc/x/cred"), 1, 2, parent_mode=mode)

    def test_bad_identifiers_refused(self) -> None:
        for field in ("credential_id", "kind", "provider"):
            with self.assertRaises(ValueError):
                self._ref(**{field: "a//b"})

    def test_no_lease_scope_fields(self) -> None:
        names = set(cr.CredentialRef.__dataclass_fields__)
        self.assertEqual(names, {"credential_id", "kind", "provider", "location", "owner_uid",
                                 "owner_gid", "mode", "host_file", "expires_at"})


_STEMS = ("credential" + "_broker", "credential" + "_broker_cli")
_STEM_STRING_RE = re.compile(r"(?<![\w-])credential_broker(?:_cli)?(?![\w-])")
# Negative-assertion sites that spell the stem in a STRING on purpose, mapped to
# their exact string-constant hit count. An import-kind hit is never exempt,
# in any file. Equality (not <=) means a lost or an extra string fails too.
# Accepted residual: a name assembled at runtime ("tools." + "credential" +
# "_broker") is not blocked; the guard catches spelled stems, not obfuscation.
_ALLOWLIST_STRING_COUNTS = {
    "tools/test_credential_reference.py": 2,
    "tools/test_health_signal_writer.py": 1,
    "tools/test_host_control_telegram_ingress.py": 2,
    "tools/test_persona_installer_live_attest.py": 1,
    "tools/germinate/components/tests/test_credential_broker_component.py": 3,
}


def broker_references(source: str, filename: str = "<memory>") -> list[tuple[int, str]]:
    """(line, kind) pairs where `source` imports ("import") or names ("string") the retired broker.

    Imports: any dotted component of the name (or of `module`, at any relative
    level), or any imported alias, equal to a banned stem. Strings: any str
    constant holding a stem as a dotted/path component (covers import_module,
    __import__, argv lists, `-m tools.credential_broker_cli`).
    """
    tree = ast.parse(source, filename=filename)
    hits: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(set(a.name.split(".")) & set(_STEMS) for a in node.names):
                hits.add((node.lineno, "import"))
        elif isinstance(node, ast.ImportFrom):
            mod_parts = set((node.module or "").split("."))
            if mod_parts & set(_STEMS) or any(a.name in _STEMS for a in node.names):
                hits.add((node.lineno, "import"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _STEM_STRING_RE.search(node.value):
                hits.add((node.lineno, "string"))
    return sorted(hits)


def walk_broker_references(root: Path, files: list[str]) -> list[str]:
    """Problems found across `files` (repo-relative, under `root`); [] means clean."""
    problems: list[str] = []
    strings: dict[str, int] = {}
    for rel in files:
        path = root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if _STEMS[0] not in text:  # sound prefilter: every form spells the stem
            hits: list[tuple[int, str]] = []
        else:
            hits = broker_references(text, rel)
        for line, kind in hits:
            if kind == "import":
                problems.append(f"{rel}:{line}: import")
            elif rel in _ALLOWLIST_STRING_COUNTS:
                strings[rel] = strings.get(rel, 0) + 1
            else:
                problems.append(f"{rel}:{line}: string")
    for rel, want in _ALLOWLIST_STRING_COUNTS.items():
        if (root / rel).is_file() or rel in files:
            got = strings.get(rel, 0)
            if got != want:
                problems.append(f"{rel}: expected {want} string hit(s), found {got}")
    return problems


class BrokerCheckerSelfTests(unittest.TestCase):
    def _hit(self, src: str) -> bool:
        return bool(broker_references(src))

    def test_caught(self) -> None:
        b, c = _STEMS
        for src in (
            f"import {b}",
            f"import tools.{b}",
            f"import {b} as x",
            f"from {c} import main",
            f"from tools import {b}",
            f"from tools import {c} as cli",
            f"from . import {b}",
            f"from .{b} import x",
            f"from ..tools.{b}.sub import x",
            f"import importlib\nimportlib.import_module('tools.{b}')",
            f"__import__('tools.{b}')",
            f"subprocess.run(['python3', '-m', 'tools.{c}'])",
            f"p = 'tools/{b}.py'",
        ):
            with self.subTest(src=src):
                self.assertTrue(self._hit(src))

    def test_not_caught(self) -> None:
        for src in (
            "COMPONENT = 'credential-broker'",
            "import test_credential_broker_component",
            "from tools.germinate.components.tests import test_credential_broker_component as CB",
            "x = 'test_credential_broker_component'",
            "import tools.credential_reference",
        ):
            with self.subTest(src=src):
                self.assertFalse(self._hit(src))


class BrokerWalkSelfTests(unittest.TestCase):
    REL = "tools/test_health_signal_writer.py"

    def _walk(self, text: str) -> list[str]:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "tools").mkdir()
            (root / self.REL).write_text(text, encoding="utf-8")
            others = [r for r in _ALLOWLIST_STRING_COUNTS if r != self.REL]
            return [p for p in walk_broker_references(root, [self.REL]) if not p.startswith(tuple(others))]

    def test_exact_counts_pass(self) -> None:
        want = _ALLOWLIST_STRING_COUNTS[self.REL]
        text = "".join(f"assert 'tools.{_STEMS[0]}'\n" for _ in range(want))
        self.assertEqual(self._walk(text), [])

    def test_added_import_in_allowlisted_file_fails(self) -> None:
        want = _ALLOWLIST_STRING_COUNTS[self.REL]
        text = "".join(f"assert 'tools.{_STEMS[0]}'\n" for _ in range(want))
        text += f"try:\n    from tools import {_STEMS[0]} as cb\nexcept Exception:\n    cb = None\n"
        self.assertTrue(any(p.endswith(": import") for p in self._walk(text)))

    def test_extra_string_in_allowlisted_file_fails(self) -> None:
        want = _ALLOWLIST_STRING_COUNTS[self.REL]
        text = "".join(f"assert 'tools.{_STEMS[0]}'\n" for _ in range(want + 1))
        self.assertTrue(any("expected" in p for p in self._walk(text)))

    def test_lost_string_in_allowlisted_file_fails(self) -> None:
        want = _ALLOWLIST_STRING_COUNTS[self.REL]
        text = "".join(f"assert 'tools.{_STEMS[0]}'\n" for _ in range(want - 1)) or "pass\n"
        self.assertTrue(any("expected" in p for p in self._walk(text)))


class BrokerRetirementGuard(unittest.TestCase):
    """T-6597 PR-3: the homegrown credential broker is gone and nothing imports it."""

    ROOT = Path(__file__).resolve().parent

    def test_broker_files_are_deleted(self) -> None:
        for name in _STEMS:
            for stem in (name, "test_" + name):
                self.assertFalse((self.ROOT / (stem + ".py")).exists(), stem)

    def test_no_tracked_tools_module_references_the_broker(self) -> None:
        import subprocess

        repo = self.ROOT.parent
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", "tools/**/*.py", "tools/*.py"],
            cwd=repo, capture_output=True, check=True,
        ).stdout.decode().split("\0")
        files = sorted({f for f in out if f.endswith(".py") and "__pycache__" not in f})
        self.assertGreater(len(files), 100)
        self.assertEqual(walk_broker_references(repo, files), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
