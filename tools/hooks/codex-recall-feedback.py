#!/usr/bin/env python3
"""Codex tool-shape adapter for the canonical recall-feedback hook (T-6445).

Codex emits shell calls as ``Bash`` (already canonical) and file patches as
``apply_patch`` with the patch in ``tool_input.command``.  The canonical hook
intentionally understands file-tool *paths*, not patch bodies.  This adapter
extracts only Add/Update/Delete/Move-to target headers and presents each one to
the canonical hook (T-6430 argv matcher) as its own Edit path invocation inside
one call surface, so a multi-file patch recalls for every file.  Matching,
precision, dedup and the per-call cap stay in the canonical hook.  Any adapter or
import error fails open and emits nothing, matching recall-feedback's contract.
"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import re
import sys


_PATH_RE = re.compile(
    r"^[ \t]*\*\*\* (?:(?:Add|Update|Delete) File|Move to): (?P<path>.+?)\s*$", re.MULTILINE
)


def _canonical_module():
    path = Path(__file__).with_name("recall-feedback.py")
    spec = importlib.util.spec_from_file_location("pantheon_recall_feedback", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses (used by the pending T-6430 canonical implementation) resolves
    # annotations through sys.modules while the module body executes.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _patch_paths(data: object) -> list[str] | None:
    """Target paths of an apply_patch payload, or None when it is not one."""
    if not isinstance(data, dict) or data.get("tool_name") != "apply_patch":
        return None
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    return [match.group("path") for match in _PATH_RE.finditer(command)]


def _patch_surface(module, paths: list[str], build=None):
    """One canonical Edit invocation per patch path, merged into a single surface."""
    build = build or module.build_surface
    invocations = []
    for path in paths:
        invocations.extend(build("Edit", {"file_path": path}).invocations)
    return module.CallSurface("Edit", tuple(invocations))


def _adapt(data: object) -> object:
    paths = _patch_paths(data)
    if paths is None:
        return data
    adapted = dict(data)
    adapted["tool_name"] = "Edit"
    adapted["tool_input"] = {"file_path": paths[0] if paths else ""}
    return adapted


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        module = _canonical_module()
        paths = _patch_paths(data)
        if paths is not None:
            canonical_build = module.build_surface
            module.build_surface = lambda tool, tool_input: _patch_surface(
                module, paths, canonical_build)
        sys.stdin = io.StringIO(json.dumps(_adapt(data)))
        module.main()
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 - advisory recall is deliberately fail-open
        return


if __name__ == "__main__":
    main()
