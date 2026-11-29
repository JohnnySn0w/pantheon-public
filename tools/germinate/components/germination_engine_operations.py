"""Operation validation, execution, retirement and rollback for the simulated germination-engine handler."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re

from tools.germinate.components.germination_engine_model import (
    CONFIG_KIND,
    CONFIG_SCHEMA,
    CONFIG_TARGET,
    GATES_KIND,
    GATES_SUBTREE_PREFIX,
    GATES_TARGET,
    LOCKS_COMPONENT_PREFIX,
    LOCKS_DIR_TARGET,
    LOCKS_KIND,
    MARKER_KIND,
    MARKER_TARGET,
    NAME,
    RETIRED,
    REVISION_TARGET,
    _CONFIG_KEYS,
    _HEX64,
    _REVISION_DESIRED_KEYS,
    _STAGING_PREFIX,
    _TARGET_KIND,
    _canonical,
    _sha,
)
from tools.germinate.planner_sandbox.postboot import marker as _marker
from tools.persona_installer import MutationRecord, OperationEvidence, OperationFailed, PreflightResult


class OperationMixin:
    def _subject(self, target):
        """The current value of one subject: exactly what the planner hashed into the op precondition."""

        boot_id = self._boot_id()
        locks = self._live_locks(boot_id)
        if target == LOCKS_DIR_TARGET:
            return bool(locks and locks["dir"])
        if target.startswith(LOCKS_COMPONENT_PREFIX):
            return target[len(LOCKS_COMPONENT_PREFIX):] in (locks["components"] if locks else [])
        if target == GATES_TARGET:
            return self._gates_tree
        if target == MARKER_TARGET:
            marker = self._marker_state(boot_id)
            return {"boot_id": marker["boot_id"], "state": marker["state"]}
        if target.startswith(GATES_SUBTREE_PREFIX):
            sub = self._subtrees.get(target[len(GATES_SUBTREE_PREFIX):])
            return None if sub is None else sorted(sub["components"])
        if target == CONFIG_TARGET:
            return self._config
        if target == REVISION_TARGET:
            return self._revision
        raise OperationFailed(f"{NAME}: unknown target {target!r}")

    def _check_op(self, op):
        """Why this op is not one this handler serves (None = well-formed)."""

        if "state" in op.desired:  # T5: the remove path (an install/configure/update desired state never carries "state")
            return self._retire_desired_error(op)
        if op.target.startswith(LOCKS_COMPONENT_PREFIX) and op.kind == LOCKS_KIND and len(op.target) > len(LOCKS_COMPONENT_PREFIX):
            return None
        if op.target.startswith(GATES_SUBTREE_PREFIX) and op.kind == GATES_KIND and len(op.target) > len(GATES_SUBTREE_PREFIX):
            return self._subtree_desired_error(op)
        if _TARGET_KIND.get(op.target) == op.kind:
            if op.target == REVISION_TARGET:
                return self._revision_desired_error(op)
            return self._config_desired_error(op) if op.target == CONFIG_TARGET else None
        return f"{op.kind} on {op.target!r} is not a {NAME} subject"

    @staticmethod
    def _retire_desired_error(op):
        """Why a retire op (desired ``state: retired``) is not one this handler serves (None = well-formed)."""

        desired, target, kind = dict(op.desired), op.target, op.kind
        if desired.get("state") != RETIRED:
            return f"{target!r}: the retire desired state is malformed"
        if target.startswith(LOCKS_COMPONENT_PREFIX) and kind == LOCKS_KIND and len(target) > len(LOCKS_COMPONENT_PREFIX):
            want = {"lock": "component", "component": target[len(LOCKS_COMPONENT_PREFIX):], "state": RETIRED}
        elif target.startswith(GATES_SUBTREE_PREFIX) and kind == GATES_KIND and len(target) > len(GATES_SUBTREE_PREFIX):
            want = {"tree": "subtree", "name": target[len(GATES_SUBTREE_PREFIX):], "state": RETIRED}
        elif target == LOCKS_DIR_TARGET and kind == LOCKS_KIND:
            want = {"lock": "dir", "state": RETIRED}
        elif target == GATES_TARGET and kind == GATES_KIND:
            want = {"tree": "gates", "state": RETIRED}
        elif target in (CONFIG_TARGET, REVISION_TARGET) and kind == CONFIG_KIND:
            want = {"state": RETIRED}
        elif target == MARKER_TARGET and kind == MARKER_KIND:
            boot_id = desired.get("boot_id")
            want = {"state": RETIRED, "boot_id": boot_id} if isinstance(boot_id, str) and boot_id else None
        else:
            return f"{kind} on {target!r} is not a {NAME} subject"
        return None if desired == want else f"{target!r}: the retire desired state is malformed"

    @staticmethod
    def _subtree_desired_error(op):
        desired = dict(op.desired)
        name = op.target[len(GATES_SUBTREE_PREFIX):]
        if desired.get("tree") != "subtree" or desired.get("name") != name or not all(
            isinstance(desired.get(k), str) and desired.get(k) for k in ("instance", "components")
        ):
            return f"{op.target!r}: the subtree desired state is malformed"
        return None

    @staticmethod
    def _config_desired_error(op):
        desired = dict(op.desired)
        if set(desired) != _CONFIG_KEYS or desired["schema"] != CONFIG_SCHEMA or desired["update_policy"] not in ("auto", "manual"):
            return "the config record desired state is malformed"
        if not all(isinstance(v, str) and v for v in desired.values()):
            return "the config record desired state is malformed"
        return None

    @staticmethod
    def _revision_desired_error(op):
        desired = dict(op.desired)
        if set(desired) != _REVISION_DESIRED_KEYS or not all(isinstance(v, str) and v for v in desired.values()):
            return "the revision record desired state is malformed"
        if not _HEX64.match(desired["unit_sha256"]) or not re.match(r"^[1-9][0-9]*$", desired["state_schema_version"]):
            return "the revision record desired state is malformed"
        if not desired["staged_path"].startswith(_STAGING_PREFIX) or ".." in desired["staged_path"]:
            return "the revision record staged path is outside the engine staging root"
        return None

    @staticmethod
    def _revision_record(op):
        return {"id": op.desired["id"], "unit_sha256": op.desired["unit_sha256"], "state_schema_version": int(op.desired["state_schema_version"])}

    def _staged_error(self, op):
        """Why the staged candidate is not the declared unit (None = its bytes hash to the declared sha256).

        The root side never trusts seat-written bytes: the content is re-hashed here, not the recorded fingerprint."""

        entry = self._bound().entry(op.desired["staged_path"])
        if not (isinstance(entry, dict) and entry.get("state") == "file" and isinstance(entry.get("content_b64"), str)):
            return f"the staged candidate {op.desired['staged_path']} is not a staged file"
        try:
            actual = hashlib.sha256(base64.b64decode(entry["content_b64"], validate=True)).hexdigest()
        except ValueError:
            return "the staged candidate is not readable"
        if actual != op.desired["unit_sha256"]:
            return f"the staged candidate does not match the declared unit sha256 (found {actual})"
        return None

    def _cutover_error(self, op):
        """Refusals a cutover owes at preflight and execute: the D-Y holds, then the staged-bytes fingerprint."""

        holds, stuck, error, _others = self._holds(self._bound())
        if error is not None:
            return f"D-Y: cannot rule out a held component ({error})"
        if holds or stuck:
            names = [f"{h['component']} holds a claim" for h in holds] + [f"{r['component']} run {r['run_id']} is rollback_incomplete" for r in stuck]
            return "D-Y: no update while any component holds a claim or a rollback is incomplete: " + "; ".join(names)
        return self._staged_error(op)

    def _remove_error(self, op):
        """Refusals a retire op owes at preflight and execute: the whole remove blocker set, re-read from the host.

        Mirrors the planner's ``_remove_blockers`` (any other component's claim, any unfenced rollback_incomplete
        including the engine's own, an unreadable store, or another component whose LATEST run is not a
        SATISFIED remove); the engine's own claim and run history are excluded."""

        holds, stuck, error, others = self._holds(self._bound())
        if error is not None:
            return f"decommission: cannot rule out a component that still needs the engine ({error})"
        names = (
            [f"{h['component']} holds a claim" for h in holds]
            + [f"{r['component']} run {r['run_id']} is rollback_incomplete" for r in stuck]
            + [f"{r['component']} (scope {r['scope']}) latest run is {r['state']}, not a SATISFIED remove" for r in others["blocking"]]
        )
        if names or others["blocking_count"]:
            return "decommission: the engine is removed last: " + "; ".join(names or ["other component runs are not removed"])
        return None

    def _retire_view(self, target):
        """The comparable current view of a retire subject, in the same shape as its rollback ``was`` preimage."""

        if target == MARKER_TARGET:
            return self._marker_preimage()
        if target.startswith(GATES_SUBTREE_PREFIX):
            sub = self._subtrees.get(target[len(GATES_SUBTREE_PREFIX):])
            return None if sub is None else {"instance": sub["instance"], "components": sorted(sub["components"])}
        return self._subject(target)

    @staticmethod
    def _retired_view(target):
        """What a retired subject reads as."""

        if target == MARKER_TARGET:
            return {"state": "absent"}
        if target in (CONFIG_TARGET, REVISION_TARGET) or target.startswith(GATES_SUBTREE_PREFIX):
            return None
        return False

    @staticmethod
    def _retire_snapshot(snapshot):
        """The ``was`` preimage of a retire snapshot, or ``(False, None)`` when the snapshot is not a retire one."""

        try:
            parsed = json.loads(snapshot)
        except (TypeError, ValueError):
            return False, None
        if isinstance(parsed, dict) and parsed.get("retire") is True and set(parsed) == {"retire", "was"}:
            return True, parsed["was"]
        return False, None

    def preflight(self, op):
        why = self._check_op(op)
        if why is not None:
            return PreflightResult(False, "refused", why)
        boot_id = self._boot_id()
        if boot_id is None:
            return PreflightResult(False, "refused", "boot id unreadable (C4)")
        if "state" in op.desired:  # T5: every retire op re-reads the whole blocker set (a claim may appear after the plan)
            why = self._remove_error(op)
            if why is not None:
                return PreflightResult(False, "refused", why)
        elif op.target == REVISION_TARGET:
            why = self._cutover_error(op)
            if why is not None:
                return PreflightResult(False, "refused", why)
        if _sha(self._subject(op.target)) != op.precondition.get("observed_sha256"):
            return PreflightResult(False, "drifted", f"{op.target} changed since plan")
        if op.target == MARKER_TARGET and op.desired.get("boot_id") != boot_id:
            return PreflightResult(False, "drifted", "the boot changed since plan")
        if op.target.startswith(LOCKS_COMPONENT_PREFIX) and not self._subject(LOCKS_DIR_TARGET):
            return PreflightResult(False, "refused", "the lock dir does not exist yet")
        if op.target.startswith(GATES_SUBTREE_PREFIX) and not self._gates_tree:
            return PreflightResult(False, "refused", "the gates tree does not exist yet")
        return PreflightResult(True, NAME, "ok")

    def rollback_intent(self, op):
        if self._check_op(op) is not None:
            raise OperationFailed(f"{NAME}: {self._check_op(op)}")
        if "state" in op.desired:  # T5 retire: restore the preimage on rollback; the after-state is "retired"
            before = {"snapshot": _canonical({"retire": True, "was": self._retire_view(op.target)})}
            if op.target == MARKER_TARGET and isinstance(op.desired.get("boot_id"), str):
                before["boot_id"] = op.desired["boot_id"]  # the boot the op ran under: the cross-boot rule in can_rollback reads it
            return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, _canonical({"retired": True}))
        if op.target == MARKER_TARGET:
            before = {"snapshot": _canonical(self._marker_preimage()), "boot_id": op.desired["boot_id"]}
            body = json.dumps({"marker_version": _marker.CURRENT_MARKER_VERSION, "boot_id": op.desired["boot_id"]})
            after = hashlib.sha256(body.encode("utf-8")).hexdigest()
        elif op.target.startswith(GATES_SUBTREE_PREFIX):
            before = {"snapshot": _canonical(self._subject(op.target))}
            after = _canonical(sorted(set(self._subject(op.target) or []) | set(op.desired["components"].split(","))))
        elif op.target == CONFIG_TARGET:
            before = {"snapshot": _canonical(self._subject(op.target))}
            after = _canonical(dict(op.desired))
        elif op.target == REVISION_TARGET:
            before = {"snapshot": _canonical(self._subject(op.target))}
            after = _canonical(self._revision_record(op))
        else:
            before = {"snapshot": _canonical(self._subject(op.target))}
            after = _canonical(True)
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, after)

    def execute(self, op):
        mutation = self.rollback_intent(op)
        self._bound()
        if "state" in op.desired:
            why = self._remove_error(op)  # the TOCTOU re-check: the blockers are read again right before the retire lands
            if why is not None:
                raise OperationFailed(why)
            self._retire(op.target)
        elif op.target == MARKER_TARGET:
            self._write_marker(op.desired["boot_id"])
        else:
            boot_id = self._boot_id()
            if boot_id is None:
                raise OperationFailed("boot id unreadable (C4)")
            if op.target == GATES_TARGET:
                self._gates_tree = True
            elif op.target.startswith(GATES_SUBTREE_PREFIX):
                if not self._gates_tree:
                    raise OperationFailed("the gates tree does not exist yet")
                name = op.target[len(GATES_SUBTREE_PREFIX):]
                have = set(self._subtrees.get(name, {}).get("components", []))
                have |= set(op.desired["components"].split(","))  # add-only: nothing is ever removed
                self._subtrees[name] = {"instance": op.desired["instance"], "components": sorted(have)}
            elif op.target == CONFIG_TARGET:
                self._config = dict(op.desired)
            elif op.target == REVISION_TARGET:
                why = self._staged_error(op)  # the TOCTOU re-check: the bytes are verified again right before the record moves
                if why is not None:
                    raise OperationFailed(why)
                self._revision = self._revision_record(op)
            else:
                locks = self._locks if self._live_locks(boot_id) is not None else {"boot_id": boot_id, "dir": False, "components": []}
                if op.target == LOCKS_DIR_TARGET:
                    locks["dir"] = True
                else:
                    cid = op.target[len(LOCKS_COMPONENT_PREFIX):]
                    if not locks["dir"]:
                        raise OperationFailed("the lock dir does not exist yet")
                    locks["components"] = sorted(set(locks["components"]) | {cid})
                self._locks = locks
        return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, f"simulated {op.kind} on {op.target}")

    def _retire(self, target):
        """Remove one subject from the model, or unlink the marker. Never touches the run-state subtree (the tombstone)."""

        if target == MARKER_TARGET:
            path = self._bound().postboot_marker_path
            if path.is_symlink() or (os.path.lexists(path) and not path.is_file()):
                raise OperationFailed(f"{path} is not a regular file; refusing")
            path.unlink(missing_ok=True)
        elif target == CONFIG_TARGET:
            self._config = None
        elif target == REVISION_TARGET:
            self._revision = None
        elif target.startswith(GATES_SUBTREE_PREFIX):
            self._subtrees.pop(target[len(GATES_SUBTREE_PREFIX):], None)
        elif target == GATES_TARGET:
            if self._subtrees:
                raise OperationFailed("gate subtrees remain: retire them before the gates tree")
            self._gates_tree = False
        elif target == LOCKS_DIR_TARGET:
            if self._locks is not None and self._locks["components"]:
                raise OperationFailed("lock leaves remain: retire them before the lock directory")
            self._locks = None
        else:
            cid = target[len(LOCKS_COMPONENT_PREFIX):]
            locks = self._locks
            if locks is not None:
                locks["components"] = sorted(set(locks["components"]) - {cid})

    def _unretire(self, target, was):
        """Restore one retired subject from its preimage."""

        if target == MARKER_TARGET:
            path = self._bound().postboot_marker_path
            if path.is_symlink():
                raise OperationFailed(f"{path} is a symlink; refusing")
            if was["state"] == "absent":
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".rollback")
            tmp.write_text(was["body"], encoding="utf-8")
            tmp.chmod(0o644)
            os.replace(tmp, path)
        elif target == CONFIG_TARGET:
            self._config = was
        elif target == REVISION_TARGET:
            self._revision = was
        elif target.startswith(GATES_SUBTREE_PREFIX):
            if was is not None:
                self._subtrees[target[len(GATES_SUBTREE_PREFIX):]] = {"instance": was["instance"], "components": sorted(was["components"])}
        elif target == GATES_TARGET:
            self._gates_tree = bool(was)
        else:
            boot_id = self._boot_id()
            if boot_id is None:
                raise OperationFailed("boot id unreadable (C4)")
            if self._locks is None or self._locks["boot_id"] != boot_id:
                self._locks = {"boot_id": boot_id, "dir": False, "components": []}
            if target == LOCKS_DIR_TARGET:
                self._locks["dir"] = bool(was)
            elif was:
                self._locks["components"] = sorted(set(self._locks["components"]) | {target[len(LOCKS_COMPONENT_PREFIX):]})

    def verify_operation(self, op):
        if self._check_op(op) is not None:
            return OperationEvidence(op.operation_id, op.layer, op.kind, False, self._check_op(op))
        if "state" in op.desired:
            current = self._retire_view(op.target)
            ok = current == self._retired_view(op.target)
        elif op.target == MARKER_TARGET:
            ok = self._subject(MARKER_TARGET) == {"boot_id": op.desired.get("boot_id"), "state": "current"}
        elif op.target.startswith(GATES_SUBTREE_PREFIX):
            have = self._subject(op.target)
            ok = have is not None and set(op.desired["components"].split(",")) <= set(have)
        elif op.target == CONFIG_TARGET:
            ok = self._subject(op.target) == dict(op.desired)
        elif op.target == REVISION_TARGET:
            ok = self._subject(op.target) == self._revision_record(op)
        else:
            ok = self._subject(op.target) is True
        return OperationEvidence(op.operation_id, op.layer, op.kind, ok, "ok" if ok else f"{op.target} is not in place")

    def can_rollback(self, mutation):
        retire, was = self._retire_snapshot(mutation.before["snapshot"])
        if retire:
            current = self._retire_view(mutation.target)
            if current == was:
                return PreflightResult(True, "not-applied", "subject still at its preimage")
            if current == self._retired_view(mutation.target):
                return PreflightResult(True, "owned", "subject retired by this op")
            if mutation.target == MARKER_TARGET:
                cross = self._cross_boot_marker(mutation)
                if cross is not None:
                    return cross
            return PreflightResult(False, "drifted", f"{mutation.target} moved past this op")
        if mutation.target == MARKER_TARGET:
            current = _canonical(self._marker_preimage())
            if current == mutation.before["snapshot"]:
                return PreflightResult(True, "not-applied", "marker still at its preimage")
            path = self._bound().postboot_marker_path
            body = path.read_text(encoding="utf-8") if path.is_file() and not path.is_symlink() else ""
            if hashlib.sha256(body.encode("utf-8")).hexdigest() == mutation.after_fingerprint:
                return PreflightResult(True, "owned", "marker at this op's value")
            cross = self._cross_boot_marker(mutation)
            if cross is not None:
                return cross
            return PreflightResult(False, "drifted", "the postboot marker moved past this op")
        current = _canonical(self._subject(mutation.target))
        if current == mutation.before["snapshot"]:
            return PreflightResult(True, "not-applied", "subject still at its preimage")
        if current == mutation.after_fingerprint:
            return PreflightResult(True, "owned", "subject at this op's value")
        return PreflightResult(False, "drifted", f"{mutation.target} moved past this op")

    def rollback_mutation(self, mutation):
        retire, was = self._retire_snapshot(mutation.before["snapshot"])
        if retire:
            self._unretire(mutation.target, was)
            return
        before = json.loads(mutation.before["snapshot"])
        if mutation.target == MARKER_TARGET:
            path = self._bound().postboot_marker_path
            if path.is_symlink():
                raise OperationFailed(f"{path} is a symlink; refusing")
            if before["state"] == "absent":
                path.unlink(missing_ok=True)
                return
            tmp = path.with_suffix(path.suffix + ".rollback")
            tmp.write_text(before["body"], encoding="utf-8")
            tmp.chmod(0o644)
            os.replace(tmp, path)
            return
        if mutation.target == GATES_TARGET:
            self._gates_tree = bool(before)
            return
        if mutation.target.startswith(GATES_SUBTREE_PREFIX):
            name = mutation.target[len(GATES_SUBTREE_PREFIX):]
            if before is None:
                self._subtrees.pop(name, None)
            else:
                self._subtrees[name] = {"instance": self._subtrees.get(name, {}).get("instance", ""), "components": sorted(before)}
            return
        if mutation.target == CONFIG_TARGET:
            self._config = before
            return
        if mutation.target == REVISION_TARGET:
            self._revision = before
            return
        locks = self._locks
        if locks is None:
            return
        if mutation.target == LOCKS_DIR_TARGET:
            if not before:
                self._locks = None
            return
        cid = mutation.target[len(LOCKS_COMPONENT_PREFIX):]
        if not before:
            locks["components"] = sorted(set(locks["components"]) - {cid})
