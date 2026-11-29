"""Literal-dark live-shaped mailbox lifecycle effects (T-5975).

This module is importable for explicit ``live_seat_factory(..., live_handlers=)``
injection, but is not wired into component ``HANDLERS``, the production seat entrypoint, the CLI, or
the unavailable system/root backend.  The production factory refuses before
loading a manifest, reading a store, invoking a runner, or touching a path.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Final, Protocol

from tools import mailbox_onboard as MO
from tools.germinate.components import mailbox as P
from tools.germinate.components import mailbox_legacy as LEGACY
from tools.persona_installer import MutationRecord, OperationEvidence, OperationFailed, PreflightResult

from .backend import HANDLER_TIER

MAILBOX_EFFECTS_ENABLED: Final = False

LIVE_KINDS = frozenset({
    "mailbox.maildir-provision",
    "mailbox.maildir-mode-repair",
    "mailbox.maildir-acl-converge",
    "mailbox.wake-unit-install",
    "mailbox.wake-unit-retire",
    "mailbox.adopt-attest",
    "mailbox.attest-retire",
})
_SCHEMA = 1
_REMOVE_KINDS = frozenset({"mailbox.wake-unit-retire", "mailbox.attest-retire"})


class LiveMailboxDisabled(RuntimeError):
    pass


class MailboxLifecycleRefused(OperationFailed):
    pass


class MailboxStateStore(Protocol):
    def load(self) -> dict[str, Any]: ...
    def save(self, value: dict[str, Any]) -> None: ...


class _CheckedMutationRunner:
    """Fail closed on the legacy seam's mutating user-manager commands."""

    def __init__(self, runner) -> None:
        self.runner = runner

    def run(self, argv):
        result = self.runner.run(argv)
        call = tuple(argv)
        action = None
        if call == ("systemctl", "--user", "daemon-reload"):
            action = "daemon-reload"
        elif len(call) == 5 and call[:2] == ("systemctl", "--user") and call[2] in {"enable", "disable"}:
            action = call[2]
        if action is not None and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no command output"
            raise MailboxLifecycleRefused(f"{action} failed with rc {result.returncode}: {detail}")
        return result


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _mode(path: Path) -> str:
    return format(stat.S_IMODE(path.lstat().st_mode), "o")


def _acl_digest(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _desired_acl_state(paths, members, owner):
    named = {member: "rwx" for member in members if member != owner}
    row = {
        "owner": owner, "owner_access": "rwx", "owner_default": "rwx",
        "access": named, "default": named, "mask": "rwx", "default_mask": "rwx",
        "group_access": "---", "group_default": "---",
        "other_access": "---", "other_default": "---",
    }
    return {str(path): row for path in paths}


class _MailboxLifecycleCore:
    """Test-injectable core. Production construction exists only behind the literal pin."""

    name = "mailbox-live-dark"
    tier = HANDLER_TIER
    kinds = LIVE_KINDS

    def __init__(self, ctx, bindings, *, runner, host_identity, store: MailboxStateStore | None,
                 current_account: str, home: Path, euid=os.geteuid) -> None:
        if store is None:
            raise MailboxLifecycleRefused("a durable mailbox lifecycle store is required")
        self.ctx = ctx
        self.bindings = {binding.persona: binding for binding in bindings}
        self.runner = runner
        self.host_identity = host_identity
        self.store = store
        self.current_account = current_account
        self.home = Path(home)
        self.euid = euid

    def _load(self) -> dict[str, Any]:
        try:
            value = self.store.load()
        except Exception as exc:
            raise MailboxLifecycleRefused(f"durable mailbox state unavailable: {type(exc).__name__}: {exc}") from None
        if not isinstance(value, dict) or value.get("schema") != _SCHEMA:
            raise MailboxLifecycleRefused("durable mailbox state is missing or has an unsupported schema")
        installed, managed = value.get("installed"), value.get("managed_wake")
        if not (isinstance(installed, list) and all(isinstance(item, str) for item in installed)):
            raise MailboxLifecycleRefused("durable mailbox installed targets are malformed")
        if not (isinstance(managed, list) and all(isinstance(item, str) for item in managed)):
            raise MailboxLifecycleRefused("durable mailbox managed wake attestations are malformed")
        if value.get("attestation") is not None and not isinstance(value.get("attestation"), dict):
            raise MailboxLifecycleRefused("durable mailbox attestation is malformed")
        return {"schema": _SCHEMA, "installed": sorted(set(installed)),
                "managed_wake": sorted(set(managed)), "attestation": value.get("attestation")}

    def _save(self, value: dict[str, Any]) -> None:
        self.store.save(value)

    def _wake_enabled(self, binding) -> bool:
        unit = f"{MO.WAKE_UNIT_STEM}@{binding.persona}.timer"
        result = self.runner.run(("systemctl", "--user", "is-enabled", unit))
        return result.returncode == 0 and result.stdout.strip() == "enabled"

    def _wake_binding_from_receipt(self, mutation):
        if not mutation.target.startswith("wake-unit:"):
            raise MailboxLifecycleRefused("wake rollback receipt has an untrusted target")
        persona = mutation.target.split(":", 1)[1]
        binding = self.bindings.get(persona)
        if binding is None or mutation.target != f"wake-unit:{persona}":
            raise MailboxLifecycleRefused("wake rollback receipt is not manifest-bound")
        if persona not in self.ctx.wake_timer_personas or mutation.owner != binding.account:
            raise MailboxLifecycleRefused("wake rollback receipt is not owned by the manifest sole-wake binding")
        return binding

    def _provision_wake(self, binding):
        checked = _CheckedMutationRunner(self.runner)
        try:
            report = LEGACY.provision_binding(
                self.ctx, binding, checked, execute=True,
                current_account=self.current_account, home=self.home,
            )
            if not self._wake_enabled(binding):
                raise MailboxLifecycleRefused("enable returned success but the wake unit is not enabled")
            return report
        except Exception as install_error:
            try:
                LEGACY.teardown_binding(
                    self.ctx, binding, checked, execute=True,
                    current_account=self.current_account,
                )
                if self._wake_enabled(binding):
                    raise MailboxLifecycleRefused("cleanup disable returned success but the wake unit remains enabled")
            except Exception as cleanup_error:
                raise MailboxLifecycleRefused(
                    f"wake install failed ({install_error}); cleanup failed ({cleanup_error})"
                ) from install_error
            if isinstance(install_error, MailboxLifecycleRefused):
                raise install_error
            raise MailboxLifecycleRefused(f"wake install failed: {install_error}") from install_error

    def _retire_wake(self, binding):
        checked = _CheckedMutationRunner(self.runner)
        try:
            report = LEGACY.teardown_binding(
                self.ctx, binding, checked, execute=True,
                current_account=self.current_account,
            )
            if self._wake_enabled(binding):
                raise MailboxLifecycleRefused("disable returned success but the wake unit remains enabled")
            return report
        except Exception as retire_error:
            try:
                LEGACY.provision_binding(
                    self.ctx, binding, checked, execute=True,
                    current_account=self.current_account, home=self.home,
                )
                if not self._wake_enabled(binding):
                    raise MailboxLifecycleRefused("cleanup enable returned success but the wake unit is not enabled")
            except Exception as cleanup_error:
                raise MailboxLifecycleRefused(
                    f"wake retire failed ({retire_error}); cleanup failed ({cleanup_error})"
                ) from retire_error
            if isinstance(retire_error, MailboxLifecycleRefused):
                raise retire_error
            raise MailboxLifecycleRefused(f"wake retire failed: {retire_error}") from retire_error

    @staticmethod
    def _persona(op) -> str:
        if ":" not in op.target:
            raise MailboxLifecycleRefused(f"untrusted target {op.target!r}")
        return op.target.split(":", 1)[1]

    def _binding(self, op):
        persona = self._persona(op)
        binding = self.bindings.get(persona)
        if binding is None:
            raise MailboxLifecycleRefused(f"target persona {persona!r} is not manifest-bound")
        if op.desired.get("persona") != persona:
            raise MailboxLifecycleRefused("desired persona does not match the trusted target binding")
        return binding

    def _members(self):
        members = sorted(set(self.host_identity.group_members(self.ctx.mailbox_group)) | {self.ctx.hub_owner})
        if not members or any(not isinstance(member, str) or not member for member in members):
            raise MailboxLifecycleRefused("mailbox group members are unavailable or malformed")
        return members

    def _maildir_paths(self, persona):
        root = self.ctx.mailbox_hub / persona
        return (root, root / "new", root / "tmp")

    def _acl_snapshot(self, persona):
        paths = self._maildir_paths(persona)
        for path in paths:
            try:
                st = path.lstat()
            except FileNotFoundError:
                raise MailboxLifecycleRefused(f"ACL target {path} is absent") from None
            if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
                raise MailboxLifecycleRefused(f"ACL target {path} is not an ordinary directory")
            if st.st_uid != self.euid():
                raise MailboxLifecycleRefused(f"ACL target {path} is not owned by the effective uid")
        result = self.runner.run(("getfacl", "-p", *map(str, paths)))
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no command output"
            raise MailboxLifecycleRefused(f"getfacl failed with rc {result.returncode}: {detail}")
        if len(result.stdout.encode("utf-8")) > P.ACL_SNAPSHOT_MAX_BYTES:
            raise MailboxLifecycleRefused("getfacl output exceeds the bounded ACL inverse limit")
        parsed = MO.parse_getfacl(result.stdout)
        if any(str(path) not in parsed for path in paths):
            raise MailboxLifecycleRefused("getfacl output does not cover the three manifest-bound ACL paths")
        return result.stdout, {str(path): parsed[str(path)] for path in paths}

    def _restore_acl(self, persona, raw):
        paths = self._maildir_paths(persona)
        parsed = MO.parse_getfacl(raw)
        if set(parsed) != set(map(str, paths)):
            raise MailboxLifecycleRefused("ACL rollback receipt paths are not the manifest-bound maildir paths")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".mailbox-acl-", delete=True,
        ) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
            result = self.runner.run(("/usr/bin/setfacl", f"--restore={handle.name}"))
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip() or "no command output"
                raise MailboxLifecycleRefused(f"setfacl restore failed with rc {result.returncode}: {detail}")

    def _validate(self, op):
        if op.kind not in LIVE_KINDS:
            raise MailboxLifecycleRefused(f"unsupported mailbox kind {op.kind!r}")
        if op.kind in _REMOVE_KINDS and getattr(op, "gate", None) != "mailbox-retire":
            raise MailboxLifecycleRefused("remove requires gate mailbox-retire")
        if op.kind in ("mailbox.adopt-attest", "mailbox.attest-retire"):
            if op.target != P.ATTEST_TARGET or op.owner != self.ctx.hub_owner:
                raise MailboxLifecycleRefused("attestation target or owner is not the manifest hub owner")
            if self.current_account != self.ctx.hub_owner:
                raise MailboxLifecycleRefused("attestation current account is not the manifest hub owner")
            if op.kind == "mailbox.attest-retire" and dict(op.desired) != {"attested": "false"}:
                raise MailboxLifecycleRefused("attestation retire desired state is not exact")
            return None
        binding = self._binding(op)
        if op.kind.startswith("mailbox.wake-unit-") and binding.persona not in self.ctx.wake_timer_personas:
            raise MailboxLifecycleRefused(f"{binding.persona!r} is not in the manifest sole-wake allowlist")
        owner = self.ctx.hub_owner if op.kind.startswith("mailbox.maildir-") else binding.account
        if op.owner != owner or self.current_account != owner:
            raise MailboxLifecycleRefused(f"operation owner must be the trusted account {owner!r}")
        if op.kind == P.ACL_CONVERGE_KIND:
            members = self._members()
            expected = {
                "persona": binding.persona,
                "members": json.dumps(members, separators=(",", ":")),
                "entries": P._acl_entries(members, self.ctx.hub_owner),
            }
        else:
            expected = {"persona": binding.persona, "mode": format(MO.MAILBOX_DIR_MODE, "o")}
        if op.kind.startswith("mailbox.wake-unit-"):
            expected = {"persona": binding.persona, "enabled": "false" if op.kind.endswith("retire") else "true"}
        if dict(op.desired) != expected:
            raise MailboxLifecycleRefused("desired state does not exactly match the manifest-derived lifecycle operation")
        if op.kind == "mailbox.maildir-provision":
            if dict(op.precondition) not in ({"present": "false"}, {"present": "false", "kind": "absent"}):
                raise MailboxLifecycleRefused("maildir provision lacks an exact allowed absence precondition")
        elif op.kind == "mailbox.maildir-mode-repair":
            prior = op.precondition.get("mode")
            expected_preimage = {"present": "true", "kind": "directory", "owned": "true", "mode": prior}
            if (not isinstance(prior, str) or not prior or any(char not in "01234567" for char in prior)
                    or dict(op.precondition) != expected_preimage):
                raise MailboxLifecycleRefused("maildir mode repair lacks an exact owned-directory precondition")
        elif op.kind == P.ACL_CONVERGE_KIND:
            expected_preimage = {
                "present": "true", "kind": "directory", "owned": "true",
                "acl_sha256": op.precondition.get("acl_sha256"),
            }
            digest = op.precondition.get("acl_sha256")
            if (not isinstance(digest, str) or not digest.startswith("sha256:") or len(digest) != 71
                    or dict(op.precondition) != expected_preimage):
                raise MailboxLifecycleRefused("maildir ACL convergence lacks an exact ACL precondition")
            snapshot = op.inverse.get("acl_snapshot")
            if (not isinstance(snapshot, str) or not snapshot
                    or len(snapshot.encode("utf-8")) > P.ACL_SNAPSHOT_MAX_BYTES
                    or dict(op.inverse) != {"acl_sha256": digest, "acl_snapshot": snapshot}
                    or _acl_digest(snapshot) != digest
                    or set(MO.parse_getfacl(snapshot)) != set(map(str, self._maildir_paths(binding.persona)))):
                raise MailboxLifecycleRefused("maildir ACL convergence lacks its exact bounded inverse snapshot")
        return binding

    def _require_maildir_preimage(self, op) -> str | None:
        path = self.ctx.mailbox_hub / self._persona(op)
        if op.kind == "mailbox.maildir-provision":
            try:
                path.lstat()
            except FileNotFoundError:
                return None
            raise MailboxLifecycleRefused("maildir provision target is no longer absent")
        if op.kind == P.ACL_CONVERGE_KIND:
            raw, _state = self._acl_snapshot(self._persona(op))
            if _acl_digest(raw) != op.precondition["acl_sha256"]:
                raise MailboxLifecycleRefused("maildir ACL moved from its planned digest")
            return raw
        try:
            st = path.lstat()
        except FileNotFoundError:
            raise MailboxLifecycleRefused("maildir mode repair target is no longer present") from None
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise MailboxLifecycleRefused("mode repair target is not an ordinary directory")
        if st.st_uid != self.euid():
            raise MailboxLifecycleRefused("mode repair target is not owned by the effective uid")
        actual = format(stat.S_IMODE(st.st_mode), "o")
        if actual != op.precondition["mode"]:
            raise MailboxLifecycleRefused(
                f"maildir mode moved from planned {op.precondition['mode']} to {actual}"
            )
        return actual

    def observe(self, component: str, scope: str):
        state = self._load()
        try:
            group_exists = bool(self.host_identity.group_exists(self.ctx.mailbox_group))
            hub_owner_exists = bool(self.host_identity.user_exists(self.ctx.hub_owner))
            try:
                hub_mode = self.ctx.mailbox_hub.lstat().st_mode
                hub_root_exists = stat.S_ISDIR(hub_mode) and not stat.S_ISLNK(hub_mode)
            except FileNotFoundError:
                hub_root_exists = False
        except Exception as exc:
            raise MailboxLifecycleRefused(
                f"mailbox substrate observation failed: {type(exc).__name__}: {exc}"
            ) from None
        checks = LEGACY.verify_bindings(self.ctx, tuple(self.bindings.values()), self.runner, self.host_identity)
        report = [{"persona": row.persona, "name": row.name, "ok": row.ok, "detail": row.detail} for row in checks]
        members = self._members()
        maildirs = {}
        for persona in self.bindings:
            path = self.ctx.mailbox_hub / persona
            try:
                mode = path.lstat().st_mode
                raw, _acl_state = self._acl_snapshot(persona)
                paths = tuple(map(str, self._maildir_paths(persona)))
                maildirs[persona] = {"present": True, "mode": format(stat.S_IMODE(mode), "o"),
                                     "kind": "directory" if stat.S_ISDIR(mode) else "hostile",
                                     "owned": path.lstat().st_uid == self.euid(),
                                     "acl_sha256": _acl_digest(raw),
                                     "acl_snapshot": raw,
                                     "acl_exact": MO.acl_is_exact(MO.parse_getfacl(raw), paths, members, self.ctx.hub_owner)}
            except FileNotFoundError:
                maildirs[persona] = {"present": False, "kind": "absent", "owned": True}
        return {"context": {"hub": str(self.ctx.mailbox_hub), "group": self.ctx.mailbox_group,
                            "hub_owner": self.ctx.hub_owner, "maildir_mode": format(MO.MAILBOX_DIR_MODE, "o"),
                            "personas": {p: {"account": b.account,
                                "wake": "sole" if p in self.ctx.wake_timer_personas else "none"}
                                for p, b in self.bindings.items()}},
                "substrate": {"group": group_exists, "hub_owner": hub_owner_exists,
                              "hub_root": hub_root_exists},
                "members": members,
                "verify": {"rc": 0 if all(row["ok"] for row in report) else 1, "report": report},
                "evidence": {}, "attestation": state["attestation"], "maildirs": maildirs,
                "units": {p: {"file": p in state["managed_wake"], "managed": p in state["managed_wake"],
                              "enabled": p in state["managed_wake"]} for p in self.bindings},
                "installed": state["installed"]}

    def preflight(self, op) -> PreflightResult:
        try:
            self._validate(op)
            state = self._load()
            if not (op.kind == "mailbox.maildir-provision" and op.target in state["installed"]):
                if op.kind in ("mailbox.maildir-provision", "mailbox.maildir-mode-repair", P.ACL_CONVERGE_KIND):
                    self._require_maildir_preimage(op)
        except Exception as exc:
            return PreflightResult(False, "refused", str(exc))
        return PreflightResult(True, self.name, "manifest binding, durable state and exact desired shape validated")

    def rollback_intent(self, op) -> MutationRecord:
        self._validate(op)
        state = self._load()
        before = {"state": _canonical(state)}
        if op.kind == "mailbox.maildir-mode-repair":
            before["mode"] = self._require_maildir_preimage(op)
        elif op.kind == "mailbox.maildir-provision":
            self._require_maildir_preimage(op)
        elif op.kind == P.ACL_CONVERGE_KIND:
            raw = op.inverse["acl_snapshot"]
            if self._require_maildir_preimage(op) != raw:
                raise MailboxLifecycleRefused("maildir ACL moved from its declared inverse snapshot")
            parsed = MO.parse_getfacl(raw)
            acl_state = {str(path): parsed[str(path)] for path in self._maildir_paths(self._persona(op))}
            members = self._members()
            before.update({
                "acl": raw,
                "acl_state": _canonical(acl_state),
                "desired_acl_state": _canonical(_desired_acl_state(
                    self._maildir_paths(self._persona(op)), members, self.ctx.hub_owner,
                )),
            })
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, _fingerprint(dict(op.desired)))

    def execute(self, op):
        binding = self._validate(op)
        state = self._load()
        target_installed = op.target in state["installed"]
        if op.kind == "mailbox.maildir-provision" and target_installed:
            return MutationRecord(op.operation_id, op.kind, op.target, op.owner, False, {"state": _canonical(state)}, _fingerprint(state)), OperationEvidence(op.operation_id, op.layer, op.kind, True, "already provisioned")
        if op.kind == "mailbox.wake-unit-install" and binding.persona in state["managed_wake"]:
            return MutationRecord(op.operation_id, op.kind, op.target, op.owner, False, {"state": _canonical(state)}, _fingerprint(state)), OperationEvidence(op.operation_id, op.layer, op.kind, True, "already managed")
        if op.kind in ("mailbox.maildir-provision", "mailbox.maildir-mode-repair", P.ACL_CONVERGE_KIND):
            self._require_maildir_preimage(op)
        mutation = self.rollback_intent(op)
        detail = ""
        if op.kind == "mailbox.maildir-provision":
            report = LEGACY.provision_binding(self.ctx, binding, self.runner, execute=True,
                                               current_account=self.current_account, home=self.home)
            state["installed"] = sorted(set(state["installed"]) | {op.target})
            detail = report.personas[0].hub_leg
        elif op.kind == "mailbox.wake-unit-install":
            report = self._provision_wake(binding)
            state["installed"] = sorted(set(state["installed"]) | {op.target})
            state["managed_wake"] = sorted(set(state["managed_wake"]) | {binding.persona})
            detail = report.personas[0].unit_leg
        elif op.kind == "mailbox.maildir-mode-repair":
            path = self.ctx.mailbox_hub / binding.persona
            os.chmod(path, MO.MAILBOX_DIR_MODE, follow_symlinks=False)
            detail = f"restored maildir mode to {format(MO.MAILBOX_DIR_MODE, 'o')}"
        elif op.kind == P.ACL_CONVERGE_KIND:
            paths = self._maildir_paths(binding.persona)
            try:
                for path in paths:
                    result = self.runner.run(("/usr/bin/setfacl", "--physical", "--set", op.desired["entries"], str(path)))
                    if result.returncode != 0:
                        message = result.stderr.strip() or result.stdout.strip() or "no command output"
                        raise MailboxLifecycleRefused(f"setfacl failed with rc {result.returncode}: {message}")
            except Exception as apply_error:
                try:
                    self._restore_acl(binding.persona, mutation.before["acl"])
                except Exception as cleanup_error:
                    raise MailboxLifecycleRefused(
                        f"ACL convergence failed ({apply_error}); restore failed ({cleanup_error})"
                    ) from apply_error
                raise
            raw, _post = self._acl_snapshot(binding.persona)
            mutation = replace(mutation, after_fingerprint=_acl_digest(raw))
            detail = "converged closed access/default mailbox ACLs"
        elif op.kind == "mailbox.wake-unit-retire":
            if binding.persona not in state["managed_wake"]:
                raise MailboxLifecycleRefused("wake retire lacks durable managed-unit attestation")
            report = self._retire_wake(binding)
            state["managed_wake"] = [p for p in state["managed_wake"] if p != binding.persona]
            state["installed"] = [target for target in state["installed"] if target != op.target]
            detail = "; ".join(report.changed)
        elif op.kind == "mailbox.adopt-attest":
            state["attestation"] = dict(op.desired)
            detail = "recorded mailbox evidence attestation"
        else:
            state["attestation"] = None
            detail = "retired mailbox evidence attestation"
        if op.kind not in ("mailbox.maildir-mode-repair", P.ACL_CONVERGE_KIND):
            self._save(state)
        if op.kind in ("mailbox.wake-unit-install", "mailbox.wake-unit-retire"):
            mutation = replace(mutation, after_fingerprint=_fingerprint(state))
        return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, detail)

    def verify_operation(self, op):
        try:
            binding = self._validate(op)
            state = self._load()
            if op.kind == "mailbox.maildir-mode-repair":
                ok = _mode(self.ctx.mailbox_hub / self._persona(op)) == op.desired["mode"]
            elif op.kind == P.ACL_CONVERGE_KIND:
                raw, _state = self._acl_snapshot(self._persona(op))
                members = json.loads(op.desired["members"])
                ok = MO.acl_is_exact(
                    MO.parse_getfacl(raw), tuple(map(str, self._maildir_paths(self._persona(op)))),
                    members, self.ctx.hub_owner,
                )
            elif op.kind == "mailbox.maildir-provision":
                path = self.ctx.mailbox_hub / binding.persona
                ok = op.target in state["installed"] and all((path / sub).is_dir() for sub in MO.MAILBOX_SUBDIRS)
            elif op.kind == "mailbox.wake-unit-install":
                ok = (op.target in state["installed"] and binding.persona in state["managed_wake"]
                      and self._wake_enabled(binding))
            elif op.kind == "mailbox.wake-unit-retire":
                ok = (op.target not in state["installed"] and binding.persona not in state["managed_wake"]
                      and not self._wake_enabled(binding))
            elif op.kind == "mailbox.adopt-attest":
                ok = state["attestation"] == dict(op.desired)
            else:
                ok = state["attestation"] is None
            return OperationEvidence(op.operation_id, op.layer, op.kind, ok, "postcondition holds" if ok else "postcondition drifted")
        except Exception as exc:
            return OperationEvidence(op.operation_id, op.layer, op.kind, False, str(exc))

    def can_rollback(self, mutation) -> PreflightResult:
        if mutation.kind == "mailbox.maildir-provision":
            return PreflightResult(False, "drifted", "maildir provision is non-deleting; manual reconciliation required")
        if mutation.kind == "mailbox.maildir-mode-repair":
            path = self.ctx.mailbox_hub / mutation.target.split(":", 1)[1]
            st = path.lstat()
            if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_uid != self.euid():
                return PreflightResult(False, "drifted", "mode repair target type or ownership moved")
            current = format(stat.S_IMODE(st.st_mode), "o")
            wanted = format(MO.MAILBOX_DIR_MODE, "o")
            return PreflightResult(current == wanted, "owned" if current == wanted else "drifted",
                                   "this repair's exact mode" if current == wanted else "mode moved after repair")
        if mutation.kind == P.ACL_CONVERGE_KIND:
            try:
                _raw, current = self._acl_snapshot(mutation.target.split(":", 1)[1])
                before = json.loads(mutation.before["acl_state"])
                desired = json.loads(mutation.before["desired_acl_state"])
                ok = set(current) == set(before) == set(desired) and all(
                    current[path] in (before[path], desired[path]) for path in current
                )
            except Exception as exc:
                return PreflightResult(False, "drifted", str(exc))
            return PreflightResult(ok, "owned" if ok else "drifted",
                                   "each ACL path is this op's preimage or postimage" if ok else "ACL path moved outside this op")
        if mutation.kind in ("mailbox.wake-unit-install", "mailbox.wake-unit-retire"):
            if not mutation.changed:
                return PreflightResult(True, "owned", "wake operation was already converged")
            try:
                binding = self._wake_binding_from_receipt(mutation)
                state = self._load()
                durable_exact = _fingerprint(state) == mutation.after_fingerprint
                enabled = self._wake_enabled(binding)
                external_exact = enabled if mutation.kind.endswith("install") else not enabled
            except Exception as exc:
                return PreflightResult(False, "drifted", str(exc))
            ok = durable_exact and external_exact
            return PreflightResult(ok, "owned" if ok else "drifted",
                                   "exact durable and wake-unit postimage" if ok else "wake rollback postimage moved")
        return PreflightResult(True, "owned", "durable state mutation has an exact preimage")

    def rollback_mutation(self, mutation) -> None:
        if mutation.kind == "mailbox.maildir-provision":
            raise OperationFailed("maildir provision rollback is non-deleting; manual reconciliation required")
        if mutation.kind == "mailbox.maildir-mode-repair":
            if not self.can_rollback(mutation).ok:
                raise OperationFailed("maildir mode moved after repair")
            path = self.ctx.mailbox_hub / mutation.target.split(":", 1)[1]
            os.chmod(path, int(mutation.before["mode"], 8), follow_symlinks=False)
            return
        if mutation.kind == P.ACL_CONVERGE_KIND:
            if not self.can_rollback(mutation).ok:
                raise OperationFailed("maildir ACL moved after convergence")
            persona = mutation.target.split(":", 1)[1]
            self._restore_acl(persona, mutation.before["acl"])
            _raw, restored = self._acl_snapshot(persona)
            if _canonical(restored) != mutation.before["acl_state"]:
                raise OperationFailed("maildir ACL restore did not reproduce the receipt preimage")
            return
        if mutation.kind in ("mailbox.wake-unit-install", "mailbox.wake-unit-retire"):
            if not mutation.changed:
                return
            if not self.can_rollback(mutation).ok:
                raise OperationFailed("wake unit or durable state moved after lifecycle operation")
            binding = self._wake_binding_from_receipt(mutation)
            checked = _CheckedMutationRunner(self.runner)
            if mutation.kind == "mailbox.wake-unit-install":
                LEGACY.teardown_binding(self.ctx, binding, checked, execute=True,
                                        current_account=self.current_account)
                if self._wake_enabled(binding):
                    raise MailboxLifecycleRefused("rollback disable returned success but the wake unit remains enabled")
            else:
                LEGACY.provision_binding(self.ctx, binding, checked, execute=True,
                                         current_account=self.current_account, home=self.home)
                if not self._wake_enabled(binding):
                    raise MailboxLifecycleRefused("rollback enable returned success but the wake unit is not enabled")
        self._save(json.loads(mutation.before["state"]))


def live_mailbox_handlers(manifest_path: Path, repo_root: Path, *, runner, host_identity,
                          store: MailboxStateStore | None):
    """Return the explicit live-handler tuple; production remains literal-dark."""

    if MAILBOX_EFFECTS_ENABLED is not True:
        raise LiveMailboxDisabled("mailbox live lifecycle is disabled by its source-level literal dark pin")
    ctx, bindings = LEGACY.load_context(manifest_path, repo_root)  # pragma: no cover - dark
    current_account = MO._current_account()  # pragma: no cover - dark
    return (_MailboxLifecycleCore(ctx, bindings, runner=runner, host_identity=host_identity, store=store,
                                  current_account=current_account, home=Path.home()),)  # pragma: no cover
