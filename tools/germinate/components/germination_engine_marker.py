"""Postboot marker and boot-aware rollback rules for the simulated germination-engine handler."""

from __future__ import annotations

import json
import os
import stat

from tools.germinate.components.germination_engine_model import MARKER_TARGET
from tools.germinate.planner_sandbox.postboot import marker as _marker
from tools.persona_installer import OperationFailed, PreflightResult


class MarkerBootMixin:
    def _boot_id(self):
        try:
            return _marker.current_boot_id(self._bound().boot_id_path)
        except Exception:  # noqa: BLE001 -- unreadable is reported as None; the planner refuses it (C4)
            return None

    def _marker_state(self, boot_id):
        state = _marker.read_marker(self._bound().postboot_marker_path)
        if isinstance(state, _marker.MarkerAbsent):
            return {"state": "absent", "boot_id": None}
        if isinstance(state, _marker.MarkerPresent):
            return {"state": "current" if boot_id is not None and state.boot_id == boot_id else "stale", "boot_id": state.boot_id}
        if isinstance(state, _marker.MarkerMalformed):
            return {"state": "malformed", "boot_id": None}
        return {"state": "compat-warning", "boot_id": None}

    def _marker_preimage(self):
        path = self._bound().postboot_marker_path
        if not os.path.lexists(path):
            return {"state": "absent"}
        if path.is_symlink() or not path.is_file():
            raise OperationFailed(f"{path} is not a regular file; refusing")
        return {"state": "present", "body": path.read_text(encoding="utf-8")}

    def _write_marker(self, boot_id):
        path = self._bound().postboot_marker_path
        run_dir = path.parent
        if run_dir.is_symlink() or path.is_symlink():
            raise OperationFailed(f"{path} or its directory is a symlink; refusing")
        if not run_dir.exists():
            run_dir.mkdir(mode=0o700)
            os.chmod(run_dir, 0o700)
        _marker.write_marker(boot_id, path)

    def _cross_boot_marker(self, mutation):
        """The boot-aware marker rule (T-6466; Recovery D15 2026-11-10, conditions a-c, all fail-closed).

        Reached only where the marker branches of ``can_rollback`` would say "drifted", i.e. after the preimage and
        "owned" checks. The marker is classed "not-applied" (rollback leaves it in place) only if the op's RECORDED boot
        id is present and differs from the current boot id, and the on-disk marker is a regular file (no symlink) whose
        bytes equal exactly what ``write_marker`` writes for the CURRENT boot id: the postboot service (or an operator)
        re-made it for this boot. Any other shape, a missing recorded boot id, or an unreadable boot id returns None
        (the caller then says "drifted"); nothing here ever says "not-applied" on a read failure.
        """

        try:
            recorded = mutation.before.get("boot_id")
            if not isinstance(recorded, str) or not recorded:
                return None
            current = self._boot_id()
            if current is None or current == recorded:
                return None
            path = self._bound().postboot_marker_path
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return None
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    body = handle.read()
            finally:
                os.close(fd)
            if body != json.dumps({"marker_version": _marker.CURRENT_MARKER_VERSION, "boot_id": current}).encode("utf-8"):
                return None
        except Exception:  # noqa: BLE001 -- unreadable or unexpected is drifted, never not-applied
            return None
        return PreflightResult(
            True, "not-applied",
            f"marker current for boot {current}, op recorded under boot {recorded}; left in place (written by postboot service or operator)",
        )
