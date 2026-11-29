"""T-6589: only registry/cli.py may select ``external_unresolved="warn"`` (Recovery D15 hardening of T-6577).

The CI-only refusal lives in cli.py, but validate_repo()/check_contracts() accept the warn mode from any
Python caller. This guard walks every production module under tools/ by AST and flags any reference to
EXTERNAL_UNRESOLVED_WARN or any call passing an ``external_unresolved=`` keyword (a variable could carry
"warn", as cli.py's own ``external_unresolved=mode`` does). cli.py and validate.py are the allowed pair.
"""

from __future__ import annotations

import ast
from pathlib import Path

CONST = "EXTERNAL_UNRESOLVED_WARN"
KWARG = "external_unresolved"
ALLOWED = frozenset({"germinate/registry/cli.py", "germinate/registry/validate.py"})
REAL_TOOLS = Path(__file__).resolve().parents[3]


def _skipped(rel: Path) -> bool:
    if "__pycache__" in rel.parts or "tests" in rel.parts[:-1]:
        return True
    return rel.name == "conftest.py" or rel.name.startswith("test_")


def _reason(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and node.id == CONST:
        return f"references {CONST}"
    if isinstance(node, ast.Attribute) and node.attr == CONST:
        return f"references {CONST}"
    if isinstance(node, ast.alias) and node.name.split(".")[-1] == CONST:
        return f"imports {CONST}"
    if isinstance(node, ast.keyword) and node.arg == KWARG:
        return f"passes {KWARG}= keyword"
    return None


def scan(root: Path, *, allowed: frozenset = ALLOWED) -> list[tuple[str, int, str]]:
    """Return (relpath, lineno, reason) for each warn-mode use outside the allowed modules."""
    findings: list[tuple[str, int, str]] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if _skipped(rel) or rel.as_posix() in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for parent in ast.walk(tree):
            # ast.alias carries no lineno on older Pythons; take the enclosing import's line.
            line = getattr(parent, "lineno", 0)
            children = parent.names if isinstance(parent, (ast.Import, ast.ImportFrom)) else ast.iter_child_nodes(parent)
            for node in children:
                why = _reason(node)
                if why:
                    findings.append((rel.as_posix(), getattr(node, "lineno", line), why))
    return sorted(set(findings))


def _write(root: Path, rel: str, body: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def test_real_tools_tree_has_no_stray_warn_callers():
    assert scan(REAL_TOOLS) == []


def test_planted_violations_are_flagged(tmp_path):
    _write(tmp_path, "pkg/imp.py", "from tools.germinate.registry.validate import EXTERNAL_UNRESOLVED_WARN\n")
    _write(tmp_path, "pkg/lit.py", "def f(v):\n    return v(external_unresolved='warn')\n")
    _write(tmp_path, "pkg/var.py", "def f(v, some_var):\n    return v(external_unresolved=some_var)\n")
    _write(tmp_path, "pkg/attr.py", "def f(V):\n    return V.EXTERNAL_UNRESOLVED_WARN\n")
    found = scan(tmp_path)
    got = {(r, reason) for r, _, reason in found}
    assert ("pkg/imp.py", f"imports {CONST}") in got
    assert ("pkg/lit.py", f"passes {KWARG}= keyword") in got
    assert ("pkg/var.py", f"passes {KWARG}= keyword") in got
    assert ("pkg/attr.py", f"references {CONST}") in got
    assert all(lineno > 0 for _, lineno, _ in found)


def test_exclusions_hold(tmp_path):
    bad = "def f(v, m):\n    return v(external_unresolved=m)\n"
    _write(tmp_path, "pkg/tests/inner.py", bad)
    _write(tmp_path, "pkg/test_thing.py", bad)
    _write(tmp_path, "pkg/conftest.py", bad)
    _write(tmp_path, "pkg/__pycache__/cached.py", bad)
    _write(tmp_path, "germinate/registry/cli.py", bad)
    _write(tmp_path, "germinate/registry/validate.py", bad)
    _write(tmp_path, "pkg/notes.txt", bad)
    assert scan(tmp_path) == []


def test_scanner_sees_real_cli_variable_shape():
    """Proves the AST walk catches cli.py's ``external_unresolved=mode`` if it were not the allowed caller."""
    hits = scan(REAL_TOOLS, allowed=frozenset())
    assert any(r == "germinate/registry/cli.py" and "keyword" in why for r, _, why in hits)
