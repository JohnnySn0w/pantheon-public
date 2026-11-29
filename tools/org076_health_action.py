"""Repair-ticket ``action`` for the ORG-076 health-collector detector (T-6611; RFC-004 section 3/4).

RFC-004 allows exactly two action forms: ``germinate repair --system <id>`` for a germination-managed
component, or a named procedure under ``sop/remediation/``; a fault with neither is bubble-up and the
field is OMITTED (``None``). This module is the one resolver, ``action_for(cid, fault_id)``, used as
``DetectorSpec.action`` (a ``functools.partial(action_for, cid)``) so the episode's own fault id picks the
action, and reconcile re-emission agrees with first emission.

The germinate form is emitted ONLY when :func:`live_repair_executable` holds, because the detector is
live and a repair ticket must not name a command that refuses (T-6610 enabled it):

* the component's registry contract declares ``legs.repair`` (read from the contract, never assumed), AND
* a class the component's own handlers module REGISTERS has a live tier. "Registers" is what the engine's
  discovery dispatches (``engine/components.py`` ``discover_doc``: ``HANDLERS`` of ``<id>_handlers.py``);
  the engine imports that module, this resolver reads it as data (bounded ``ast``, nothing executed). A
  class counts when it is in a ``HANDLERS = [...]`` list (as ``Cls()`` or as a module-level ``name = Cls()``)
  and its own body sets ``tier`` to a string starting ``live`` (``"live-seat"``, ``"live-operator"``), given
  as a literal or as a name bound to a string constant in that module or one import hop away
  (``from .backend import HANDLER_TIER`` or an absolute ``tools....`` module inside the repo).

What does NOT flip it, by design (fail closed): the repo's existing live handlers (``seat_backend/*_handlers.py``,
``kino_live.py``) are wired at their call sites (``live_seat_factory(..., live_handlers)``), not listed in a
component's ``HANDLERS``, so a bounded read of the handlers module cannot see them; a tier inherited from a base
class, a computed ``HANDLERS``, a constant more than one hop away, or any unreadable or malformed module all
read as "not live". A live handler flips a component's action on only when it is registered in that
component's ``HANDLERS`` with a resolvable live tier; T-5981 must register it that way, or this predicate
must be extended in the same change.

Today no component registers a live handler, so every value this resolver returns is ``None``.
No ``sop/remediation/`` procedure exactly covers any collector fault (owner-mismatch has none and is never
automated; a dead user manager / lost linger is covered by none of them), so no SOP path is returned.
Every read failure fails closed to ``None``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_CID = "health-collector"            # the collector itself (the source domain's component)
SOURCE_FAULT = "collector-unavailable"
LIVE_TIER_PREFIX = "live"                  # "live-seat", "live-operator"
OWNER_MISMATCH = ":owner-mismatch:"
BUS_DOWN = "session-bus-down:"
# fault shapes that are another component's own health fault and may take that component's repair leg
_COMPONENT_FAULT_MARKERS = (":degraded:", ":not_configured:")


def _row(repo: Path, cid: str):
    doc = yaml.safe_load((repo / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    for row in doc["systems"]:
        if isinstance(row, dict) and row.get("kind") == "component" and row.get("id") == cid:
            return row
    return None


def _str_const(node) -> "str | None":
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _module_str_constants(tree) -> dict:
    out = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            value = _str_const(stmt.value)
            if value is not None:
                out[stmt.targets[0].id] = value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            value = _str_const(stmt.value)
            if value is not None:
                out[stmt.target.id] = value
    return out


def _import_file(repo: Path, here: Path, node: ast.ImportFrom) -> "Path | None":
    """The in-repo source file of ``from <module> import ...`` (relative or absolute), or None."""
    parts = (node.module or "").split(".") if node.module else []
    base = here.parent
    if node.level:
        for _ in range(node.level - 1):
            base = base.parent
    else:
        base = repo
    target = base.joinpath(*parts)
    for cand in (target.with_suffix(".py"), target / "__init__.py"):
        if cand.is_file() and cand.resolve().is_relative_to(repo.resolve()):
            return cand
    return None


def _resolve_tier(value, consts: dict, imports: dict, repo: Path, here: Path) -> "str | None":
    literal = _str_const(value)
    if literal is not None:
        return literal
    if not isinstance(value, ast.Name):
        return None
    if value.id in consts:
        return consts[value.id]
    hop = imports.get(value.id)
    if hop is None:
        return None
    node, original = hop
    src = _import_file(repo, here, node)
    if src is None:
        return None
    return _module_str_constants(ast.parse(src.read_text(encoding="utf-8"))).get(original)


def _registered_class_names(tree) -> set:
    """Class names in a module-level ``HANDLERS = [...]`` (as ``Cls()`` or a module-level ``name = Cls()``)."""
    instances = {}
    handlers = None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name, value = stmt.targets[0].id, stmt.value
            if name == "HANDLERS":
                handlers = value
            elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                instances[name] = value.func.id
    if not isinstance(handlers, (ast.List, ast.Tuple)):
        return set()
    out = set()
    for el in handlers.elts:
        if isinstance(el, ast.Call) and isinstance(el.func, ast.Name):
            out.add(el.func.id)
        elif isinstance(el, ast.Name) and el.id in instances:
            out.add(instances[el.id])
    return out


def _handlers_register_live_tier(path: Path, repo: Path) -> bool:
    """True when a class REGISTERED in ``HANDLERS`` sets a live ``tier`` (literal or resolvable constant)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    consts = _module_str_constants(tree)
    imports = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                imports[alias.asname or alias.name] = (stmt, alias.name)
    registered = _registered_class_names(tree)
    classes = {}
    for node in tree.body:                      # Python binds the LAST definition of a name
        if isinstance(node, ast.ClassDef):
            classes[node.name] = node
    for name in registered:
        node = classes.get(name)
        if node is None:
            continue
        last = None                             # ... and the LAST ``tier`` assignment in a class body
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "tier" for t in stmt.targets):
                last = stmt
        if last is not None:
            tier = _resolve_tier(last.value, consts, imports, repo, path)
            if isinstance(tier, str) and tier.startswith(LIVE_TIER_PREFIX):
                return True
    return False


def live_repair_executable(cid: str, repo: "Path | None" = None) -> bool:
    """THE predicate: the contract declares a repair leg AND a registered handler has a live tier. Fail closed."""
    try:
        repo = Path(repo) if repo is not None else REPO_ROOT
        row = _row(repo, cid)
        if row is None or "module" not in (row.get("contract") or {}):
            return False
        module = repo / row["contract"]["module"]
        legs = (yaml.safe_load(module.read_text(encoding="utf-8"))["component"] or {}).get("legs") or {}
        if "repair" not in legs:
            return False
        return _handlers_register_live_tier(module.with_name(module.stem + "_handlers.py"), repo)
    except Exception:  # noqa: BLE001 -- any read failure means "not executable": no action, never a guess
        return False


def action_for(cid: str, fault_id: str, repo: "Path | None" = None) -> "str | None":
    """The RFC-004 section 3 action for ``fault_id`` of component ``cid``, or None (bubble-up, field omitted)."""
    if not isinstance(fault_id, str) or OWNER_MISMATCH in fault_id or fault_id.startswith(BUS_DOWN):
        return None                                   # impersonation shape / no covering SOP: never automated
    if cid == SOURCE_CID:
        if fault_id != SOURCE_FAULT:
            return None
    elif not any(m in fault_id for m in _COMPONENT_FAULT_MARKERS) and not _is_reason_fault(cid, fault_id):
        return None                                   # collector-read-*, status-unreadable, ...
    return f"germinate repair --system {cid}" if live_repair_executable(cid, repo) else None


def _is_reason_fault(cid: str, fault_id: str) -> bool:
    """``<cid>:<reason>:<tok>`` (an unhealthy entry's primary reason), excluding the non-health shapes."""
    parts = fault_id.split(":")
    return (len(parts) == 3 and parts[0] == cid
            and parts[1] not in ("collector-read-ok", "status-unreadable", "owner-mismatch")
            and not parts[1].startswith("collector-read-"))
