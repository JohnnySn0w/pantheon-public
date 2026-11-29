"""T-6254: the structural pins. The new modules never delete, truncate, copy or shell out, and call
no ``os.rename`` fallback and exactly one ``os.replace`` site (AST scans, each with a self-test that catches
every banned pattern); the production classes are dark for every seat; no other production class
subclasses the ops mixins."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tools._organ_lifecycle import FakeCommandRunner
from tools.germinate.seat_backend import decommission_handlers as H
from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend import decommission_receipt as RC
from tools.germinate.seat_backend import ports
from tools.germinate.seat_backend.tests.test_decommission_support import no_subprocess  # noqa: F401  (autouse)

PKG = Path(P.__file__).resolve().parent
NEW_MODULES = ("decommission_port.py", "decommission_handlers.py", "decommission_receipt.py")

#: The ONLY places ``os.rename`` / ``os.replace`` may be called: (module, function). A one-line change each.
ALLOWED_SITES = {
    "rename": [],
    "replace": [("decommission_port.py", "rewrite_manifest")],
}

_DELETE_CALLS = {"unlink", "remove", "rmdir", "removedirs", "rmtree", "truncate", "ftruncate", "shred", "purge",
                 "write_text", "write_bytes", "__import__"}
_COPY_CALLS = {"copytree", "copyfile", "copy2", "copy", "copyfileobj", "copymode", "copystat", "move"}
_KERNEL_COPY = {"sendfile", "copy_file_range", "splice"}
_PROC_MODULES = ("subprocess", "pty", "multiprocessing")
_PROC_CALLS = {"system", "popen", "Popen", "check_output", "check_call", "posix_spawn", "posix_spawnp", "fork", "forkpty"}
_BANNED_WORDS = re.compile(r"\b(userdel|deluser|loginctl|revoke|purge|rm|rmdir|unlink|shred|rmtree)\b")
_WRITE_MODES = ("w", "a", "x", "+")


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def _name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _imports(node) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name.split(".")[0] for a in node.names]
    if isinstance(node, ast.ImportFrom):
        return [(node.module or "").split(".")[0]]
    return []


def family_hits(source: str) -> dict[str, list[str]]:
    """ONE scan, used by the pins and by their self-tests: banned constructs per family."""

    tree = ast.parse(source)
    docs = _docstring_nodes(tree)
    out: dict[str, list[str]] = {k: [] for k in ("delete", "shutil", "copy", "kernel-copy", "process", "ctypes")}
    for node in ast.walk(tree):
        for mod in _imports(node):
            if mod == "shutil":
                out["shutil"].append(f"import {mod}")
            if mod in _PROC_MODULES:
                out["process"].append(f"import {mod}")
            if mod == "ctypes":
                out["ctypes"].append("import ctypes")
            if mod == "tempfile":
                out["delete"].append("import tempfile")
        if isinstance(node, ast.Attribute):
            val = node.value.id if isinstance(node.value, ast.Name) else ""
            if val == "shutil":
                out["shutil"].append(ast.unparse(node))
            if val == "ctypes":
                out["ctypes"].append(ast.unparse(node))
            if val in _PROC_MODULES:
                out["process"].append(ast.unparse(node))
            if node.attr in _KERNEL_COPY:
                out["kernel-copy"].append(ast.unparse(node))
            if val == "os" and (node.attr.startswith(("exec", "spawn")) or node.attr in _PROC_CALLS):
                out["process"].append(ast.unparse(node))
            if node.attr == "O_TRUNC":
                out["delete"].append(ast.unparse(node))
        if isinstance(node, ast.Call):
            name = _name(node)
            if name in _COPY_CALLS:
                out["copy"].append(ast.unparse(node))
            if name in _DELETE_CALLS:
                out["delete"].append(ast.unparse(node))
            if name in _PROC_CALLS:
                out["process"].append(ast.unparse(node))
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                modes = list(node.args[1:2]) + [k.value for k in node.keywords if k.arg == "mode"]
                if any(not isinstance(m, ast.Constant) or any(c in str(m.value) for c in _WRITE_MODES) for m in modes):
                    out["delete"].append(ast.unparse(node))
        elif isinstance(node, ast.Delete):
            out["delete"].append(ast.unparse(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            out["delete"] += [node.value for _ in _BANNED_WORDS.finditer(node.value)]
        elif isinstance(node, ast.Name) and node.id == "__import__":
            out["delete"].append("__import__")
    return out


def sites(source: str, which: str) -> list[tuple[str, bool]]:
    """Every ``os.<which>(...)`` call: (enclosing function, uses the dir-fd keyword form)."""

    tree = ast.parse(source)
    found = []

    def visit(node, func):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == which \
                    and isinstance(child.func.value, ast.Name) and child.func.value.id == "os":
                kws = {k.arg for k in child.keywords}
                found.append((func, {"src_dir_fd", "dst_dir_fd"} <= kws))
            visit(child, inner)

    visit(tree, "<module>")
    return found


def _read(name):
    return (PKG / name).read_text(encoding="utf-8")


FAMILIES = ("delete", "shutil", "copy", "kernel-copy", "process", "ctypes")


@pytest.mark.parametrize("name", NEW_MODULES)
@pytest.mark.parametrize("family", FAMILIES)
def test_no_banned_family_appears_in_the_new_modules(name, family):
    # ctypes is banned outright: the T-5940 guard (test_seat_port.py:302) ruled it out
    assert family_hits(_read(name))[family] == []


PLANTED = {
    "delete": ["import os\nos.remove(p)\n", "os.unlink(p)\n", "os.rmdir(p)\n", "os.removedirs(p)\n", "p.unlink()\n",
               "p.rmdir()\n", "os.truncate(p, 0)\n", "os.ftruncate(fd, 0)\n", "os.open(p, os.O_WRONLY | os.O_TRUNC)\n",
               "argv = ['userdel', 'x']\n", "argv = ['loginctl', 'x']\n", "argv = ['x', 'revoke']\n",
               "argv = ['apt', 'purge']\n", "argv = ['rm', '-rf', p]\n", "del units[k]\n", "open(p, 'w').close()\n",
               "open(p, mode='a')\n", "open(p, m)\n", "p.write_text('')\n", "p.write_bytes(b'')\n",
               "__import__('os').replace(p, p)\n", "import tempfile\n"],
    "shutil": ["import shutil\n", "from shutil import rmtree\n", "shutil.rmtree(p)\n", "shutil.anything(x)\n"],
    "copy": ["shutil.copytree(a, b)\n", "copyfile(a, b)\n", "shutil.copy2(a, b)\n", "shutil.copy(a, b)\n",
             "shutil.move(a, b)\n", "shutil.copyfileobj(a, b)\n"],
    "kernel-copy": ["os.sendfile(a, b, 0, 9)\n", "os.copy_file_range(a, b, 9)\n", "os.splice(a, b, 9)\n"],
    "process": ["import subprocess\n", "subprocess.run(argv)\n", "os.system('x')\n", "os.popen('x')\n",
                "os.execv(p, a)\n", "os.execvp(p, a)\n", "os.spawnv(0, p, a)\n", "os.posix_spawn(p, a, e)\n",
                "import pty\n", "import multiprocessing\n", "from multiprocessing import Pool\n", "os.fork()\n"],
    "ctypes": ["import ctypes\n", "from ctypes import CDLL\n", "ctypes.CDLL(None)\n"],
}


@pytest.mark.parametrize("family,planted", [(f, p) for f, items in PLANTED.items() for p in items])
def test_the_scanner_catches_each_planted_pattern(family, planted):
    assert family_hits(planted)[family], (family, planted)


def test_the_scanner_allows_the_primitives_the_modules_need():
    ok = ("import os\nos.mkdir(n, 0o700, dir_fd=fd)\nos.open(n, flags, dir_fd=fd)\n"
          "d.pop(k, None)\nopen(p)\nopen(p, 'r')\nx = 'remediation'\n")
    assert all(not v for v in family_hits(ok).values())
    assert all(not v for v in family_hits('def f():\n    """Never unlink or rm anything."""\n').values())


@pytest.mark.parametrize("which", ["rename", "replace"])
def test_exactly_one_call_site_of_os_rename_and_of_os_replace_across_the_new_modules(which):
    found = [(name, *site) for name in NEW_MODULES for site in sites(_read(name), which)]
    assert [(n, f) for n, f, _kw in found] == ALLOWED_SITES[which]


def test_the_one_rename_is_the_dir_fd_keyword_form():
    assert sites(_read("decommission_port.py"), "rename") == []


@pytest.mark.parametrize("which", ["rename", "replace"])
def test_the_site_counter_catches_a_second_use(which):
    src = f"import os\ndef a():\n    os.{which}(x, y)\ndef b():\n    os.{which}(x, y)\n"
    assert [f for f, _ in sites(src, which)] == ["a", "b"]
    assert sites(f"import os\ndef a():\n    p.{which}(x, y)\n", which) == []  # a str method is not os.<which>
    assert sites(f"import os\ndef a():\n    os.{which}(x, y, src_dir_fd=1, dst_dir_fd=2)\n", which) == [("a", True)]


@pytest.mark.parametrize("name", NEW_MODULES)
def test_the_new_modules_use_no_default_runner(name):
    assert "SubprocessCommandRunner" not in _read(name)


def test_the_receipt_module_is_pure():
    tree = ast.parse(_read("decommission_receipt.py"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not {"os", "subprocess", "shutil", "ctypes", "socket", "pathlib", "io"} & imported
    calls = {getattr(n.func, "id", getattr(n.func, "attr", "")) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not {"open", "read", "write", "run"} & calls


# --- dark: every pinned persona refuses ----------------------------------------------------------


@pytest.mark.parametrize("persona", sorted(ports.LIVE_ACTUATION_ENABLED))
def test_the_production_port_and_handler_refuse_for_every_pinned_persona(persona):
    assert ports.LIVE_ACTUATION_ENABLED[persona] is False
    runner = FakeCommandRunner()
    with pytest.raises(ports.LiveActuationDisabled):
        P.LiveDecommissionPort(persona, runner, account="seat", uid=1009)
    with pytest.raises(ports.LiveActuationDisabled):
        H.LiveDecommissionHandler(persona, object(), RC.HostBinding("h", "r"), lambda: ("h", "r"), dict, lambda: "")
    assert runner.calls == []


@pytest.mark.parametrize("persona", ["nobody", "", "orchestrator", "artisan "])
def test_an_unlisted_persona_can_never_go_live(persona):
    with pytest.raises(ports.LiveActuationDisabled):
        P.LiveDecommissionPort(persona, FakeCommandRunner(), account="seat", uid=1009)
    with pytest.raises(ports.LiveActuationDisabled):
        H.LiveDecommissionHandler(persona, object(), RC.HostBinding("h", "r"), lambda: ("h", "r"), dict, lambda: "")


def test_the_dark_gate_reads_the_literal_pin_not_an_override(monkeypatch):
    monkeypatch.setenv("LIVE_ACTUATION_ENABLED", "1")
    with pytest.raises(ports.LiveActuationDisabled):
        P.LiveDecommissionPort("artisan", FakeCommandRunner(), account="seat", uid=1009)


# --- structure: no other production subclass of the mixins ----------------------------------------


def _production_classes():
    out = []
    for path in sorted(PKG.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = {b.id if isinstance(b, ast.Name) else b.attr for b in node.bases if isinstance(b, (ast.Name, ast.Attribute))}
                out.append((path.name, node.name, bases))
    return out


@pytest.mark.parametrize("mixin,allowed", [("_DecommissionOps", {"LiveDecommissionPort"}),
                                           ("_LiveDecommissionHandlerOps", {"LiveDecommissionHandler"})])
def test_no_other_production_class_subclasses_the_ops_mixins(mixin, allowed):
    subs = {name for _f, name, bases in _production_classes() if mixin in bases}
    assert subs == allowed


def test_the_mixins_have_no_init_so_construction_goes_through_the_dark_gate():
    for mixin in (P._DecommissionOps, H._LiveDecommissionHandlerOps):
        assert "__init__" not in vars(mixin)
    assert "__init__" in vars(P.LiveDecommissionPort) and "__init__" in vars(H.LiveDecommissionHandler)


def test_the_handler_kinds_are_the_contracts_four():
    from tools.germinate.components import harness_manager_remove as R
    assert H.LiveDecommissionHandler.kinds == frozenset(R.KINDS) and len(R.KINDS) == 4
    assert H.LiveDecommissionHandler.tier == "live-seat"


def test_the_observation_unit_names_cover_the_receiver_kinds_and_actuation_stays_narrow():
    for ok in ("a.service", "a.timer", "a.path", "a.socket", "pantheon-runtime-tmux.scope", "x@artisan.service"):
        assert P.OBSERVE_UNIT_RE.fullmatch(ok)
    assert not ports.UNIT_RE.fullmatch("a.path") and ports.UNIT_RE.fullmatch("a.timer")
