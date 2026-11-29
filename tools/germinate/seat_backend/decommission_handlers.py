"""Live-seat handler for the four ``harness.decommission-*`` op kinds (T-6254, ORG-068 E4). DARK.

The live twin of ``HarnessDecommissionSim`` (components/harness-manager_handlers.py): the same
refusals, the same idempotent re-entry, the same escalation (``escalate_on_halt`` ->
``EscalatingHalt`` / ``EscalatingRollbackStop``), the same manifest that is never removed (only
marked ``undone``), the same composite controller undo. QUARANTINE, NEVER DELETE (ORG-052 §8): it
observes, classifies, quarantines (a same-filesystem no-replace rename) and proves absence; no
call in this module deletes, truncates or copies anything (an AST test pins it).

On top of the sim's refusals, each fail closed with a typed ``[code]`` prefix:

* ``unclassified-artifact`` / ``symlink``: a special file, or a link at any depth or in any ancestor;
* ``drift``: the digest at the attempt, after the rename, or between preflight and execute moved;
* ``exdev``: a cross-filesystem move (no copy-then-remove fallback exists);
* ``unit-state-ambiguous``: a unit state that is not definitely settled;
* ``peer-path-active``: an in-flight peer remediation, an armed receiver or poller, a pane in a tree;
* ``host-mismatch``: the host id or placement revision is not the trusted binding (re-checked on EVERY
  op preflight and execute and in ``can_rollback`` / ``rollback_mutation``);
* ``satisfied-absorbing``: a committed manifest absorbs every mutating op and rollback. A receipt beside
  a staged manifest is a conservative barrier: only the commit may retry, and it must re-observe the seat
  and validate every receipt value before completing; ``verify_operation`` stays read-only.

The commit op re-observes the seat, builds the verify-absent receipt and writes it (``O_EXCL``)
only when the verdict is ``absent``, then moves the manifest status to ``committed``. Rollback is
receipt-bound and only before commit: each ``MutationRecord.before`` carries the stamp, the manifest
body digest and the host binding.

``_LiveDecommissionHandlerOps`` holds the behavior and has no ``__init__``;
``LiveDecommissionHandler`` is the only production subclass and its constructor is the dark gate.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
from typing import Any, Callable, Mapping, Sequence

from tools.germinate.components import harness_manager_remove as R
from tools.germinate.engine.escalation import EscalatingHalt, EscalatingRollbackStop
from tools.persona_installer import InstallOperation, MutationRecord, OperationEvidence, OperationFailed, PreflightResult

from . import decommission_receipt as RC
from .backend import HANDLER_TIER
from .decommission_port import QUARANTINE_BASE_REL, _DecommissionOps, is_secret_name
from .decommission_receipt import HostBinding
from .ports import LiveActuationDisabled, SeatPortError, is_live

__all__ = ["HostBinding", "LiveDecommissionHandler", "read_machine_id"]

ROOT_IDENTITY_FILE = "root-identity.json"
STATUSES = ("staged", "committed", "undone")
#: ActiveState values that are definite; activating / deactivating / reloading and the rest are not.
DEFINITE_ACTIVE = ("active", "inactive", "failed")
LOAD_STATES = ("loaded", "not-found")
FILE_STATES = ("enabled", "enabled-runtime", "linked", "linked-runtime", "masked", "masked-runtime", "static",
               "disabled", "indirect", "generated", "transient", "alias", "bad")
_BEFORE_KEYS = ("stamp", "quarantine_root", "manifest_body_sha256", "host_id", "placement_revision", "undo")


class _Refusal(Exception):
    """An internal typed refusal; ``text`` is the ``[code] message`` the engine sees."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message

    @property
    def text(self) -> str:
        return f"[{self.code}] {self.message}"


def _from_port(exc: SeatPortError) -> _Refusal:
    return _Refusal(getattr(exc, "code", "port-error"), str(exc))


def read_machine_id(path: str = "/etc/machine-id") -> str:
    """The host id, read no-follow (a symlinked machine-id is refused, never followed)."""

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SeatPortError(f"{path} is not a regular file")
        data = os.read(fd, 256)
    finally:
        os.close(fd)
    text = data.decode("ascii", "replace").strip()
    if not text:
        raise SeatPortError(f"{path} is empty")
    return text


def _record_vetoes(record, observed_at):
    """Recovery D15 (T-5859) (x3), as the sim and the planner: ``seat_state.vetoes_repair`` over the record."""

    from datetime import datetime, timezone

    from tools import seat_state

    now = datetime.strptime(observed_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return seat_state.vetoes_repair(seat_state.parse_record(record, now=now))


def unit_ambiguity(unit: str, spec: Mapping[str, str]) -> str | None:
    """Why this observation is not definite, or None. ``LoadState`` loaded | not-found, ``ActiveState``
    active | inactive | failed (not activating / deactivating / reloading), ``UnitFileState`` in the known
    systemd set (a transient scope may be empty; a unit that is not loaded has no unit file state)."""

    load, active, file_state = spec.get("LoadState"), spec.get("ActiveState"), spec.get("UnitFileState")
    if load not in LOAD_STATES:
        return f"{unit}: LoadState {load!r} is not loaded/not-found"
    if active not in DEFINITE_ACTIVE:
        return f"{unit}: ActiveState {active!r} is in flight or unknown"
    if load == "loaded" and file_state not in FILE_STATES and not (unit.endswith(".scope") and file_state == ""):
        return f"{unit}: UnitFileState {file_state!r} is empty or unknown"
    if load == "not-found" and file_state not in FILE_STATES + ("",):
        return f"{unit}: UnitFileState {file_state!r} is unknown"
    return None


def _fields(spec: Mapping[str, str]) -> dict[str, str]:
    return {k: spec.get(k) for k in ("UnitFileState", "ActiveState")}


class _Ctx:
    __slots__ = ("root", "stamp", "manifest_path", "receipt_path")

    def __init__(self, root: str) -> None:
        self.root, self.stamp = root, root.rsplit("/", 1)[-1]
        self.manifest_path, self.receipt_path = R.record_path(root), RC.receipt_path(root)


class _LiveDecommissionHandlerOps:
    """The handler's behavior. No ``__init__``: ``LiveDecommissionHandler`` calls ``_wire`` behind its
    dark gate (tests call it on a test-only subclass with a fake port and observers)."""

    name = "harness-manager-decommission"  # the planner reads observed[<this name>] (DECOMMISSION_HANDLER)
    tier = HANDLER_TIER
    kinds = frozenset(R.KINDS)

    def _wire(
        self, port: _DecommissionOps, binding: HostBinding, host_observer: Callable[[], Sequence[str]],
        peer_observer: Callable[[], Mapping[str, Any]], clock: Callable[[], str], *,
        observe_paths: Sequence[str] = (), observe_units: Sequence[str] = (), target_manifest_sha256: str | None = None,
    ) -> None:
        if not isinstance(binding, HostBinding) or not (binding.host_id and binding.placement_revision):
            raise ValueError("a trusted HostBinding(host_id, placement_revision) is required")
        self.port, self._binding = port, binding
        self._host_observer, self._peer_observer, self._clock = host_observer, peer_observer, clock
        self._observe_paths, self._observe_units = tuple(observe_paths), tuple(observe_units)
        self._target_sha = target_manifest_sha256
        self._snap: dict[str, Any] = {}
        self._just: str | None = None

    # --- small helpers ---------------------------------------------------------------------

    @staticmethod
    def _escalates(op) -> bool:
        return op.desired.get("escalate_on_halt") == "true"

    def _root_for(self, stamp: str) -> str:
        return f"{self.port.home}/{QUARANTINE_BASE_REL}/{stamp}"

    def _halt(self, op, reason: str):
        if self._escalates(op):
            raise EscalatingHalt(
                f"{reason}; decommission HALTED at {op.operation_id} with seat {op.owner} half-removed and its "
                "runtime controller down: roll the run back to restore it",
                recipient=R.ESCALATION_RECIPIENT, subject=op.owner,
            )
        raise OperationFailed(reason)

    def _host(self) -> None:
        """host-mismatch: the observed host id and placement revision must equal the trusted binding."""

        try:
            got = tuple(self._host_observer())
        except Exception as exc:  # any failure to observe is could-not-ask
            raise _Refusal("host-mismatch", f"the host could not be observed: {exc}") from None
        if len(got) != 2 or not all(isinstance(x, str) and x for x in got):
            raise _Refusal("host-mismatch", "the host could not be observed (no host id or placement revision)")
        if got[0] != self._binding.host_id:
            raise _Refusal("host-mismatch", f"observed host {got[0]!r} is not the bound host {self._binding.host_id!r}")
        if got[1] != self._binding.placement_revision:
            raise _Refusal("host-mismatch", f"observed placement revision {got[1]!r} is not the bound "
                                            f"{self._binding.placement_revision!r}")

    def _ctx_of_root(self, root: Any) -> _Ctx:
        stamp = root.rsplit("/", 1)[-1] if isinstance(root, str) else ""
        if not R.STAMP_RE.fullmatch(stamp) or root != self._root_for(stamp):
            raise _Refusal("scope", f"quarantine root {root!r} is not this seat's own run root")
        return _Ctx(root)

    def _addressing(self, op) -> _Ctx:
        d, port = op.desired, self.port
        if d.get("systemd_manager") != R.SYSTEMD_MANAGER or d.get("account") != op.owner or op.owner != port.account:
            raise _Refusal("scope", "not addressed to the seat's own user manager")
        if d.get("xdg_runtime_dir") != f"/run/user/{port.uid}":
            raise _Refusal("scope", f"xdg_runtime_dir {d.get('xdg_runtime_dir')!r} is not the seat's own user runtime dir")
        for p in (op.target, d.get("source"), d.get("destination"), d.get("record_path")):
            if isinstance(p, str) and p.startswith("/"):
                try:
                    port.confine(p)
                except SeatPortError:
                    raise _Refusal("scope", f"names {p!r}, outside the seat's own home") from None
        ctx = self._ctx_of_root(op.provenance.get("quarantine_root"))
        if op.kind == "harness.decommission-record" and op.target != ctx.manifest_path:
            raise _Refusal("scope", f"the manifest is written at {ctx.manifest_path}, not {op.target}")
        if op.kind == "harness.decommission-commit" and d.get("record_path") != ctx.manifest_path:
            raise _Refusal("scope", "the commit names a different manifest")
        if op.kind == "harness.decommission-move" and (
                d.get("destination") != f"{ctx.root}/tree/{str(d.get('source'))[len(port.home) + 1:]}"):
            raise _Refusal("scope", f"{d.get('destination')!r} is not the quarantine destination of {d.get('source')!r}")
        return ctx

    def _manifest(self, ctx: _Ctx) -> dict | None:
        try:
            raw = self.port.read_quarantine_file(ctx.manifest_path)
        except SeatPortError as exc:
            raise _from_port(exc) from None
        if raw is None:
            return None
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if not (isinstance(doc, dict) and doc.get("schema") == R.RECORD_SCHEMA and doc.get("status") in STATUSES
                and doc.get("stamp") == ctx.stamp and doc.get("quarantine_root") == ctx.root
                and doc.get("account") == self.port.account and isinstance(doc.get("moves"), list)
                and isinstance(doc.get("units"), list) and isinstance(doc.get("persona"), str)):
            raise _Refusal("drift", f"the manifest {ctx.manifest_path} is unreadable or is not this run's")
        return doc

    def _receipt(self, ctx: _Ctx) -> dict | None:
        try:
            raw = self.port.read_quarantine_file(ctx.receipt_path)
        except SeatPortError as exc:
            raise _from_port(exc) from None
        if raw is None:
            return None
        try:
            receipt = json.loads(raw)
        except ValueError:
            receipt = None
        if not isinstance(receipt, dict):
            raise _Refusal("receipt-invalid", "the verify-absent receipt is not a JSON object")
        return receipt

    def _absorbed(self, ctx: _Ctx, manifest: dict | None, *, allow_commit_retry: bool = False) -> None:
        if manifest is not None and manifest["status"] == "committed":
            raise _Refusal("satisfied-absorbing", f"decommission {ctx.stamp} is committed; it is absorbing: "
                                                  "nothing more is done or undone")
        receipt = self._receipt(ctx)
        if receipt is not None and not (allow_commit_retry and manifest is not None and manifest["status"] == "staged"):
            raise _Refusal("receipt-barrier", f"decommission {ctx.stamp} has a receipt awaiting a fresh-observation "
                                             "commit retry; nothing else is done or undone")

    def _secrets(self, doc: Mapping[str, Any]) -> frozenset[str]:
        """Exact secret paths: the manifest's, the port's own, and each one's quarantine destination (so the
        tree digest is metadata-only on BOTH sides of a move)."""

        out = set(self.port.secret_paths)
        for entry in doc.get("secrets_retained") or []:
            if isinstance(entry, dict):
                out.update(v for k, v in entry.items() if k in ("path", "quarantined_to") and isinstance(v, str))
        for move in doc.get("moves") or []:
            if isinstance(move, dict):
                out.update(move["destination"] + s[len(move["source"]):] for s in list(out) if R.under(s, move["source"]))
        return frozenset(out)

    def _show(self, units: Sequence[str]) -> dict[str, dict[str, str]]:
        try:
            seen = self.port.show_units(list(units))
        except SeatPortError as exc:
            raise _from_port(exc) from None
        for unit, spec in seen.items():
            why = unit_ambiguity(unit, spec)
            if why:
                raise _Refusal("unit-state-ambiguous", why)
        return seen

    def _tree(self, path: str, manifest: Mapping[str, Any]) -> dict:
        try:
            return self.port.observe_tree(path, self._secrets(manifest))
        except SeatPortError as exc:
            raise _from_port(exc) from None

    def _kind(self, path: str) -> str | None:
        try:
            return self.port.entry_kind(path)
        except SeatPortError as exc:
            raise _from_port(exc) from None

    # --- peer-path-active ------------------------------------------------------------------

    def _peer(self) -> Mapping[str, Any]:
        try:
            peer = self._peer_observer()
        except Exception as exc:
            raise _Refusal("peer-path-active", f"peer state could not be observed: {exc}") from None
        if not isinstance(peer, Mapping) or not {"peer_units", "remediation", "remediation_unit", "receivers"} <= set(peer):
            raise _Refusal("peer-path-active", "peer state is not (fully) observed (could not ask)")
        return peer

    def _remediation(self, peer: Mapping[str, Any]) -> None:
        spec = peer["remediation_unit"]
        if not isinstance(spec, Mapping) or "ActiveState" not in spec:
            raise _Refusal("peer-path-active", "the fleet remediation unit is not observed (could not ask)")
        if spec["ActiveState"] in R.IN_FLIGHT:
            raise _Refusal("peer-path-active", f"fleet remediation is in flight (ActiveState {spec['ActiveState']!r})")
        vetoed = R.remediation_vetoed(peer["remediation"], _record_vetoes)
        if vetoed is not True:
            raise _Refusal("peer-path-active", "remediation is " + ("not observed (could not ask)" if vetoed is None
                                                                    else "not vetoed") + " for the seat (x3)")

    def _coverage(self, peer: Mapping[str, Any], coverage: str) -> None:
        armed, unknown = R.peer_coverage_state(peer["peer_units"], [u for u in (coverage or "").split(",") if u])
        if armed:
            raise _Refusal("peer-path-active", f"peer-coverage-armed: {'; '.join(armed)}")
        if unknown:
            raise _Refusal("peer-path-active", f"peer-coverage-could-not-ask: {', '.join(unknown)}")

    def _receivers(self, peer: Mapping[str, Any], trees: Sequence[str]) -> None:
        """A mailbox receiver (.path or service) or a telegram poller that is armed or in flight, or
        that is not provably absent and resolves inside a tree being quarantined."""

        receivers = peer["receivers"]
        if not isinstance(receivers, Mapping):
            raise _Refusal("peer-path-active", "receivers are not observed (could not ask)")
        for unit, spec in sorted(receivers.items()):
            if not isinstance(spec, Mapping) or not {"LoadState", "ActiveState", "UnitFileState"} <= set(spec):
                raise _Refusal("peer-path-active", f"receiver {unit}: no observation (could not ask)")
            if R.unit_live(spec):
                raise _Refusal("peer-path-active", f"receiver/poller {unit} is armed or in flight "
                                                   f"({spec['UnitFileState']}/{spec['ActiveState']})")
            if spec["LoadState"] == "not-found" and spec["ActiveState"] == "inactive":
                continue
            named = [p for field in ("ExecStart", "WorkingDirectory", "Watched") for p in R.paths_in(spec.get(field) or "")]
            hits = sorted({t for t in trees for p in named if R.under(p, t)})
            if hits:
                raise _Refusal("peer-path-active", f"receiver/poller {unit} resolves inside {', '.join(hits)}")

    def _panes(self, trees: Sequence[str], own_sessions: Sequence[str]) -> None:
        try:
            _sessions, panes = self.port.tmux_state()
        except SeatPortError as exc:
            raise _Refusal("peer-path-active", f"tmux could not be observed: {exc}") from None
        hits = sorted({f"{s}:{cwd}" for s, _pid, cwd in panes if s not in own_sessions and any(R.under(cwd, t) for t in trees)})
        if hits:
            raise _Refusal("peer-path-active", f"tmux pane(s) work inside a tree being quarantined: {', '.join(hits)}")

    # --- kind checks (shared by preflight and execute) -------------------------------------

    def _verify_root(self, ctx: _Ctx, manifest: dict | None) -> None:
        """Once the record op has run, the root is, by no-follow lstat, the real 0700 directory it created
        (same st_dev / st_ino as recorded). Otherwise refuse."""

        if manifest is None:
            return
        try:
            raw = self.port.read_quarantine_file(f"{ctx.root}/{ROOT_IDENTITY_FILE}")
            doc = json.loads(raw) if raw else None
            if not (isinstance(doc, dict) and isinstance(doc.get("dev"), int) and isinstance(doc.get("ino"), int)):
                raise _Refusal("quarantine-identity", "the quarantine root's recorded identity is missing or malformed")
            self.port.verify_root(ctx.root, (doc["dev"], doc["ino"]))
        except ValueError:
            raise _Refusal("quarantine-identity", "the quarantine root's recorded identity is unreadable") from None
        except SeatPortError as exc:
            raise _from_port(exc) from None

    def _common(self, op) -> tuple[_Ctx, dict | None]:
        ctx = self._addressing(op)
        self._host()
        if op.kind == "harness.decommission-record" and self._kind(ctx.root) not in (None, "dir"):
            raise _Refusal("quarantine-exists", f"{ctx.root} exists and is not a directory; choose a fresh stamp")
        manifest = self._manifest(ctx)
        self._absorbed(ctx, manifest, allow_commit_retry=op.kind == "harness.decommission-commit")
        self._verify_root(ctx, manifest)
        return ctx, manifest

    @staticmethod
    def _staged(manifest: dict | None, want: str = "staged") -> dict:
        if manifest is None:
            raise _Refusal("manifest-status", "no decommission manifest: the record op has not run")
        if manifest["status"] != want:
            raise _Refusal("manifest-status", f"manifest status is {manifest['status']!r}, not {want!r}")
        return manifest

    def _check(self, op, ctx: _Ctx, manifest: dict | None) -> tuple[bool, Any]:
        """(idempotent re-entry, snapshot). Raises ``_Refusal``."""

        kind = op.kind
        if kind == "harness.decommission-record":
            return self._check_record(op, ctx, manifest)
        if kind == "harness.decommission-commit":
            self._staged(manifest, op.precondition.get("record_status", "staged"))
            return False, None
        manifest = self._staged(manifest)
        if kind == "harness.decommission-unit":
            return self._check_unit(op, ctx, manifest)
        return self._check_move(op, ctx, manifest)

    def _record_document(self, op, ctx: _Ctx) -> dict:
        d = op.desired
        try:
            doc = json.loads(d["document"])
        except (KeyError, ValueError, TypeError):
            doc = None
        if not (isinstance(doc, dict) and R.digest(doc) == d.get("sha256") and d.get("status") == "staged"
                and doc.get("schema") == R.RECORD_SCHEMA and doc.get("stamp") == ctx.stamp
                and doc.get("quarantine_root") == ctx.root and doc.get("account") == op.owner
                and isinstance(doc.get("moves"), list) and isinstance(doc.get("units"), list)):
            raise _Refusal("drift", "the planned manifest document is malformed or does not match its digest")
        home = self.port.home
        for m in doc["moves"]:
            if not (isinstance(m, dict) and isinstance(m.get("source"), str)
                    and m.get("destination") == f"{ctx.root}/tree/{m['source'][len(home) + 1:]}"):
                raise _Refusal("scope", f"manifest move {m!r} is not a quarantine move inside this seat's home")
        if len({m["destination"] for m in doc["moves"]}) != len(doc["moves"]):
            raise _Refusal("scope", "two manifest moves share one quarantine destination")
        return doc

    def _check_record(self, op, ctx: _Ctx, manifest: dict | None) -> tuple[bool, Any]:
        d = op.desired
        doc = self._record_document(op, ctx)
        if manifest is not None:
            if R.digest(R.record_body(manifest)) == d["sha256"] and manifest["status"] == "staged":
                return True, None  # idempotent re-entry: already this op's result
            raise _Refusal("record-exists", f"{op.target} already exists")
        for entry in doc.get("secrets_retained") or []:  # fail closed if the secret-path contract is not met
            path = entry.get("path") if isinstance(entry, dict) else None
            if not isinstance(path, str):
                raise _Refusal("secret-uncovered", "each retained secret must name a path")
            try:
                self.port.confine(path)
            except SeatPortError:
                raise _Refusal("scope", f"retained secret {path!r} is outside the seat's own home") from None
            if path not in self.port.secret_paths and not is_secret_name(path):
                raise _Refusal("secret-uncovered", f"{path} is a retained secret that the port would digest by content; "
                                                   "list it in the port's exact secret set")
            quarantined = entry.get("quarantined_to")
            if quarantined is not None:
                expected = {
                    move["destination"] + path[len(move["source"]):]
                    for move in doc["moves"] if R.under(path, move["source"])
                }
                try:
                    self.port.confine(quarantined)
                except SeatPortError:
                    raise _Refusal("scope", f"retained secret destination {quarantined!r} is outside the seat home") from None
                if quarantined not in expected:
                    raise _Refusal("scope", f"retained secret destination {quarantined!r} is not its manifest move")
        if self._kind(ctx.root) is not None:  # the stamp dir exists in any form (dir, file, symlink)
            raise _Refusal("quarantine-exists", f"{ctx.root} already exists; choose a fresh stamp")
        peer = self._peer()
        self._coverage(peer, d.get("peer_coverage", ""))
        self._remediation(peer)
        return False, doc

    def _check_unit(self, op, ctx: _Ctx, manifest: dict) -> tuple[bool, Any]:
        d = op.desired
        if d.get("action") == "daemon-reload":
            return False, None
        unit = d.get("unit")
        if unit != op.target or unit not in {u.get("unit") for u in manifest["units"] if isinstance(u, dict)}:
            raise _Refusal("scope", f"unit {unit!r} is not one the manifest records")
        peer = self._peer()
        if d.get("peer_coverage"):
            self._coverage(peer, d["peer_coverage"])
        self._remediation(peer)
        spec = self._show([unit])[unit]
        got, want = _fields(spec), {k: op.precondition[k] for k in ("UnitFileState", "ActiveState")}
        if spec.get("LoadState") == "not-found" or got == _fields({"UnitFileState": "disabled", "ActiveState": "inactive"}):
            return True, None  # idempotent re-entry: already stopped (or gone)
        if got != want:
            raise _Refusal("drift", f"{unit} is {got}, moved from its precondition {want}")
        if d.get("scope_unit"):  # the controller stop: no pane may work inside a tree about to move
            sources = [m["source"] for m in manifest["moves"]]
            self._panes(sources, [d["session"]] if d.get("session") else [])
        return False, {"fields": got}

    def _manifest_move(self, op, manifest: dict) -> dict:
        d = op.desired
        for m in manifest["moves"]:
            if (m.get("source"), m.get("destination"), m.get("sha256")) == (d.get("source"), d.get("destination"), d.get("sha256")) \
                    and str(m.get("bytes")) == d.get("bytes"):
                return m
        raise _Refusal("scope", f"move of {d.get('source')!r} is not one the manifest records")

    def _check_move(self, op, ctx: _Ctx, manifest: dict) -> tuple[bool, Any]:
        d, pre = op.desired, op.precondition
        self._manifest_move(op, manifest)
        source, destination, want = d["source"], d["destination"], pre["source_sha256"]
        src_kind, dst_kind = self._kind(source), self._kind(destination)
        if src_kind == "symlink" or dst_kind == "symlink":
            raise _Refusal("symlink", f"{source if src_kind == 'symlink' else destination} is a symlink; never followed")
        if src_kind is None and dst_kind is not None:  # idempotent re-entry: already moved and intact
            files = self._tree(destination, manifest)
            if R.tree_digest(files, destination) == want:
                return True, None
            raise _Refusal("drift", f"{destination} digest moved from the plan; the source is already gone")
        files = self._tree(source, manifest)  # raises symlink / unclassified-artifact
        got = R.tree_digest(files, source)
        if got != want:
            raise _Refusal("drift", f"{source} digest {str(got)[:12]} moved from its precondition {want[:12]}")
        if dst_kind is not None:
            raise _Refusal("destination-exists", f"destination {destination} exists; nothing is overwritten")
        trees = [source] + ([d["referenced_root"]] if d.get("referenced_root") else [])
        exclude = [d["referenced_exclude"]] if d.get("referenced_exclude") else []
        peer = self._peer()
        self._remediation(peer)
        self._receivers(peer, trees)
        inside = R.peer_refs_inside(peer["peer_units"], trees, exclude)
        if inside:
            raise _Refusal("peer-path-active", f"live peer unit(s) resolve inside {source}: {'; '.join(inside)}")
        self._panes(trees, [])
        return False, {"digest": got}

    # --- EffectHandler -----------------------------------------------------------------------

    def observe(self, component: str, scope: str) -> Mapping[str, Any]:
        """The planner's ``observed[<name>]["seat"]``: read-only. The paths and units to look at, and the
        instance.yaml digest the plan binds to, are supplied at construction (nothing is guessed)."""

        if scope != f"seat-{self.port.account}":
            return {"account": None, "seat": None}
        units = self._show(sorted(set(self._observe_units) | {R.RUNTIME_SCOPE_UNIT}))
        files: dict[str, dict] = {}
        for path in self._observe_paths:
            files.update(self.port.observe_tree(path))
        sessions, _panes = self.port.tmux_state()
        peer = self._peer()
        return {"account": self.port.account, "seat": {
            "uid": self.port.uid, "user_bus": True, "target_manifest_sha256": self._target_sha,
            "units": units, "files": files, "sessions": {s: {"scope": None} for s in sessions},
            "peer_units": peer["peer_units"], "remediation": peer["remediation"],
        }}

    def preflight(self, op: InstallOperation) -> PreflightResult:
        try:
            ctx, manifest = self._common(op)
        except _Refusal as exc:
            return PreflightResult(False, self.name, exc.text)
        except SeatPortError as exc:
            return PreflightResult(False, self.name, _from_port(exc).text)
        try:
            _idem, snap = self._check(op, ctx, manifest)
        except (_Refusal, SeatPortError) as exc:
            refusal = exc if isinstance(exc, _Refusal) else _from_port(exc)
            if self._escalates(op):  # D-6: refused at the ATTEMPT, so the halt can escalate
                self._snap.pop(op.operation_id, None)
                return PreflightResult(True, self.name, f"{op.kind}: checked at attempt (escalating)")
            return PreflightResult(False, self.name, refusal.text)
        self._snap[op.operation_id] = snap
        return PreflightResult(True, self.name, f"{op.kind} admissible")

    def _before(self, ctx: _Ctx, manifest_sha: str, undo: str, **extra: str) -> dict[str, str]:
        return {"stamp": ctx.stamp, "quarantine_root": ctx.root, "manifest_body_sha256": manifest_sha,
                "host_id": self._binding.host_id, "placement_revision": self._binding.placement_revision,
                "undo": undo, **extra}

    def rollback_intent(self, op: InstallOperation) -> MutationRecord:
        try:
            ctx = self._addressing(op)
            self._host()
            manifest = self._manifest(ctx)
            self._absorbed(ctx, manifest, allow_commit_retry=op.kind == "harness.decommission-commit")
            d = op.desired
            if op.kind == "harness.decommission-record":
                sha = d["sha256"]
                before, after = self._before(ctx, sha, "mark-undone", record=ctx.manifest_path), sha
            else:
                manifest = self._staged(manifest)
                sha = R.digest(R.record_body(manifest))
                if op.kind == "harness.decommission-commit":
                    before, after = self._before(ctx, sha, "refuse-committed"), f"commit:{sha}"
                elif d.get("action") == "daemon-reload":
                    before, after = self._before(ctx, sha, "none"), "daemon-reload"
                elif op.kind == "harness.decommission-unit":
                    spec = self._show([d["unit"]])[d["unit"]]
                    before = self._before(
                        ctx, sha, "enable-now", unit=d["unit"], pre_unit_file_state=str(spec.get("UnitFileState")),
                        pre_active_state=str(spec.get("ActiveState")),
                        composite=str(d.get("undo") == "daemon-reload-then-enable").lower(),
                        requires_restored=d.get("requires_restored", ""),
                        recipient=d.get("escalation_recipient") or R.ESCALATION_RECIPIENT)
                    after = f"{d['unit']}:{R.DOWN['UnitFileState']}"
                else:
                    before = self._before(ctx, sha, "rename-back", source=d["source"], destination=d["destination"],
                                          sha256=op.precondition["source_sha256"])
                    after = f"moved:{op.precondition['source_sha256']}"
        except _Refusal as exc:
            raise OperationFailed(exc.text) from None
        except SeatPortError as exc:
            raise OperationFailed(_from_port(exc).text) from None
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, after)

    def execute(self, op: InstallOperation):
        try:
            mutation = self.rollback_intent(op)
        except OperationFailed as exc:
            self._halt(op, str(exc))
        self._just = None
        try:
            ctx, manifest = self._common(op)
            idem, snap = self._check(op, ctx, manifest)
            prior = self._snap.pop(op.operation_id, None)
            if prior is not None and prior != snap:
                raise _Refusal("drift", f"{op.target} changed between preflight and execute")
            if not idem:
                self._apply(op, ctx, manifest)
        except _Refusal as exc:
            self._halt(op, exc.text)
        except SeatPortError as exc:
            self._halt(op, _from_port(exc).text)
        self._just = op.operation_id
        detail = f"live {op.kind} {op.desired.get('action', '')}".strip()
        return (dataclasses.replace(mutation, changed=False) if idem else mutation,
                OperationEvidence(op.operation_id, op.layer, op.kind, True, detail))

    # --- the mutations ---------------------------------------------------------------------

    def _apply(self, op, ctx: _Ctx, manifest: dict | None) -> None:
        d, port = op.desired, self.port
        if op.kind == "harness.decommission-record":
            doc = json.loads(d["document"])
            port.publish_quarantine_record(
                ctx.root, R.canonical(dict(doc, status="staged")).encode("utf-8"), ROOT_IDENTITY_FILE
            )
        elif op.kind == "harness.decommission-commit":
            self._commit(op, ctx, manifest)
        elif d.get("action") == "daemon-reload":
            port.daemon_reload()
        elif op.kind == "harness.decommission-unit":
            port.disable_now(d["unit"])
            if d.get("reset_failed") == "true":
                port.reset_failed([d["unit"]])
        else:
            self._move(op, ctx, manifest)

    def _move(self, op, ctx: _Ctx, manifest: dict) -> None:
        d, want = op.desired, op.precondition["source_sha256"]
        self.port.quarantine(d["source"], d["destination"], expected_digest=want, secrets=self._secrets(manifest))
        files = self._tree(d["destination"], manifest)
        got = R.tree_digest(files, d["destination"])
        if got != want:
            # the data is safe (renamed, not copied); keep the observed digest durable so the rollback
            # can rename it back, then halt
            name = hashlib.sha256(op.operation_id.encode("utf-8")).hexdigest()[:16]
            try:
                self.port.write_new(f"{ctx.root}/halt-{name}.json",
                                    R.canonical({"op": op.operation_id, "destination_digest": got}).encode("utf-8"))
            except SeatPortError:
                pass
            raise _Refusal("drift", f"{d['destination']} digest {str(got)[:12]} differs from the plan {want[:12]} after "
                                    "the rename; roll the run back to rename it back")

    def _commit(self, op, ctx: _Ctx, manifest: dict) -> None:
        port = self.port
        checks = R.decode(op.desired.get("postconditions", "[]"))
        names = sorted({u["unit"] for u in manifest["units"]} | {c["params"]["unit"] for c in checks if c["check"] == "unit-gone"})
        specs = self._show(names) if names else {}
        sessions_checked = sorted({c["params"]["session"] for c in checks if c["check"] == "session-absent"})
        try:
            present, _panes = port.tmux_state()
        except SeatPortError as exc:
            raise _from_port(exc) from None
        sources = {m["source"]: self._kind(m["source"]) is not None for m in manifest["moves"]}
        destinations = {}
        for m in manifest["moves"]:
            files = self._tree(m["destination"], manifest)
            destinations[m["destination"]] = {"sha256": R.tree_digest(files, m["destination"]),
                                              "bytes": R.tree_bytes(files, m["destination"])}
        stored = self._receipt(ctx)
        receipt = stored if stored is not None else RC.build(
            manifest=manifest, binding=self._binding, uid=port.uid, observed_at=self._clock(), units=specs,
            sessions_checked=sessions_checked, sessions_present=present, sources_present=sources,
            destinations=destinations)
        problems = RC.validate(receipt, manifest, self._binding,
                               extra_units=[c["params"]["unit"] for c in checks if c["check"] == "unit-gone"],
                               sessions=sessions_checked, uid=port.uid, units=specs, sessions_present=present,
                               sources_present=sources, destinations=destinations)
        if problems:
            raise _Refusal("receipt-invalid", f"the receipt does not match fresh observations: {'; '.join(problems)}")
        if receipt["verdict"] != RC.VERDICT_ABSENT:
            rows = [r.get("unit") or r.get("session") or r.get("path") or r.get("source")
                    for k in ("units", "sessions", "sources") for r in receipt[k] if r["absent"] is not True]
            rows += [r["source"] for r in receipt["quarantined"] if r["verified"] is not True]
            raise _Refusal("not-absent", f"the seat is not absent: {sorted(rows)}; no receipt was written")
        if stored is None:
            port.write_new(ctx.receipt_path, R.canonical(receipt).encode("utf-8"))
        port.rewrite_manifest(ctx.manifest_path, R.canonical(dict(manifest, status="committed")).encode("utf-8"))

    # --- verify (read-only; allowed in every state) ------------------------------------------

    def _view(self, checks, ctx: _Ctx, manifest: dict | None) -> dict:
        names = sorted({c["params"]["unit"] for c in checks if c["check"] in ("unit-fields", "unit-gone")})
        units = self.port.show_units(names) if names else {}
        for c in checks:  # an absent unit is stopped and disabled: it satisfies a settled-down check
            spec = units.get(c["params"].get("unit"))
            if (c["check"] == "unit-fields" and spec and spec["LoadState"] == "not-found"
                    and spec["ActiveState"] == "inactive" and c["params"].get("UnitFileState") == "disabled"):
                units[c["params"]["unit"]] = dict(spec, UnitFileState="disabled")
        record = manifest
        if (manifest and manifest["status"] == "committed"
                and any(c["check"] == "record" and c["params"].get("status") == "staged" for c in checks)):
            record = dict(manifest, status="staged")  # the commit supersedes the record op's own postcondition
        view: dict[str, Any] = {"units": units, "record": record}
        if any(c["check"] == "session-absent" for c in checks):
            view["sessions"] = {s: {} for s in self.port.tmux_state()[0]}
        paths = sorted({c["params"]["path"] for c in checks if c["check"] in ("path-absent", "path-digest")})
        if paths:
            files: dict[str, dict] = {}
            for path in paths:
                files.update(self.port.observe_tree(path, self._secrets(manifest or {})))
            view["files"] = files
        return view

    def verify_operation(self, op: InstallOperation) -> OperationEvidence:
        just, self._just = self._just == op.operation_id, None
        try:
            ctx = self._ctx_of_root(op.provenance.get("quarantine_root"))
            checks = R.decode(op.desired.get("postconditions", "[]"))
            ok, detail = R.verdict(R.evaluate(checks, self._view(checks, ctx, self._manifest(ctx))))
        except (_Refusal, SeatPortError, ValueError) as exc:
            ok, detail = False, (exc.text if isinstance(exc, _Refusal) else
                                 _from_port(exc).text if isinstance(exc, SeatPortError) else f"malformed postconditions: {exc}")
        if not ok and just:
            self._halt(op, f"postcondition unmet: {detail}")
        return OperationEvidence(op.operation_id, op.layer, op.kind, ok, detail)

    # --- rollback: receipt-bound, before commit only ------------------------------------------

    def _rollback_ctx(self, mutation: MutationRecord) -> tuple[_Ctx, dict | None]:
        before = mutation.before
        if not all(isinstance(before.get(k), str) for k in _BEFORE_KEYS):
            raise _Refusal("drift", "the mutation record lacks its stamp / manifest digest / host binding")
        ctx = self._ctx_of_root(before["quarantine_root"])
        if ctx.stamp != before["stamp"]:
            raise _Refusal("drift", "the recorded stamp is not the quarantine root's")
        if mutation.owner != self.port.account:
            raise _Refusal("scope", "the mutation is not this seat's own")
        if (before["host_id"], before["placement_revision"]) != (self._binding.host_id, self._binding.placement_revision):
            raise _Refusal("host-mismatch", "the mutation was recorded under a different host binding")
        self._host()
        manifest = self._manifest(ctx)
        self._absorbed(ctx, manifest)
        self._verify_root(ctx, manifest)
        if manifest is None:
            if before["undo"] != "mark-undone":
                raise _Refusal("drift", "the decommission manifest is gone")
        elif R.digest(R.record_body(manifest)) != before["manifest_body_sha256"]:
            raise _Refusal("drift", "the manifest body is not the one this mutation was recorded against")
        return ctx, manifest

    def _halted_digest(self, ctx: _Ctx, op_id: str) -> str | None:
        name = hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:16]
        raw = self.port.read_quarantine_file(f"{ctx.root}/halt-{name}.json")
        try:
            doc = json.loads(raw) if raw else None
        except ValueError:
            return None
        return doc.get("destination_digest") if isinstance(doc, dict) and doc.get("op") == op_id else None

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult:
        try:
            ctx, manifest = self._rollback_ctx(mutation)
            state = self._rollback_state(mutation, ctx, manifest)
        except (KeyError, TypeError, ValueError, AttributeError):
            return PreflightResult(False, "drifted", "[drift] the mutation record is malformed")
        except _Refusal as exc:
            return PreflightResult(False, "refused" if exc.code in ("satisfied-absorbing", "host-mismatch", "scope")
                                   else "drifted", exc.text)
        except SeatPortError as exc:
            return PreflightResult(False, "drifted", _from_port(exc).text)
        return PreflightResult(True, state, f"{mutation.kind}: {state}")

    def _rollback_state(self, mutation: MutationRecord, ctx: _Ctx, manifest: dict | None) -> str:
        b = mutation.before
        undo = b["undo"]
        if undo == "mark-undone":
            return "owned" if manifest is not None and manifest["status"] == "staged" else "not-applied"
        if undo in ("none", "refuse-committed"):
            return "not-applied" if undo == "refuse-committed" else "owned"
        if undo == "enable-now":
            spec = self._show([b["unit"]])[b["unit"]]
            got = _fields(spec)
            if got == {"UnitFileState": b["pre_unit_file_state"], "ActiveState": b["pre_active_state"]}:
                return "not-applied"
            if spec["LoadState"] == "not-found" or got == _fields({"UnitFileState": "disabled", "ActiveState": "inactive"}):
                return "owned"
            raise _Refusal("drift", f"{b['unit']} is {got}, neither its recorded state nor this op's result")
        if undo == "rename-back":
            return self._move_state(mutation, ctx, manifest or {})
        raise _Refusal("drift", f"unknown undo {undo!r}")

    def _move_state(self, mutation: MutationRecord, ctx: _Ctx, manifest: dict) -> str:
        b = mutation.before
        source, destination, want = b["source"], b["destination"], b["sha256"]
        src_kind = self._kind(source)
        dst_files = self._tree(destination, manifest)
        dst_digest = R.tree_digest(dst_files, destination)
        if src_kind is None and dst_digest is not None:
            if dst_digest in (want, self._halted_digest(ctx, mutation.operation_id)):
                return "owned"
            raise _Refusal("drift", f"{destination} digest {dst_digest[:12]} is not the recorded {want[:12]}")
        if dst_digest is None and src_kind is not None:
            if R.tree_digest(self._tree(source, manifest), source) == want:
                return "not-applied"
            raise _Refusal("drift", f"{source} digest moved since the intent")
        raise _Refusal("drift", f"{source} and {destination} are not in a state this mutation can undo")

    def rollback_mutation(self, mutation: MutationRecord) -> None:
        try:
            ctx, manifest = self._rollback_ctx(mutation)
            self._undo(mutation, ctx, manifest)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OperationFailed("[drift] the mutation record is malformed") from None
        except _Refusal as exc:
            raise OperationFailed(exc.text) from None
        except SeatPortError as exc:
            raise OperationFailed(_from_port(exc).text) from None

    def _undo(self, mutation: MutationRecord, ctx: _Ctx, manifest: dict | None) -> None:
        b, port = mutation.before, self.port
        undo = b["undo"]
        if undo == "mark-undone":
            if manifest is not None and manifest["status"] == "staged":  # never removed: marked undone
                port.rewrite_manifest(ctx.manifest_path, R.canonical(dict(manifest, status="undone")).encode("utf-8"))
        elif undo == "refuse-committed":
            return  # reached only while staged with no receipt: nothing ran, nothing to undo
        elif undo == "enable-now":
            self._undo_unit(mutation)
        elif undo == "rename-back":
            if self._rollback_state(mutation, ctx, manifest) == "owned":
                port.restore(b["destination"], b["source"], secrets=self._secrets(manifest or {}),
                             expected_digests=[b["sha256"], self._halted_digest(ctx, mutation.operation_id)])
                got = R.tree_digest(self._tree(b["source"], manifest or {}), b["source"])
                if got not in (b["sha256"], self._halted_digest(ctx, mutation.operation_id)):
                    raise _Refusal("drift", f"{b['source']} digest {str(got)[:12]} after the rename-back is not the recorded one")

    def _undo_unit(self, mutation: MutationRecord) -> None:
        b, port = mutation.before, self.port
        unit, composite = b["unit"], b.get("composite") == "true"
        pre = {"UnitFileState": b["pre_unit_file_state"], "ActiveState": b["pre_active_state"]}
        if self._unit_fields(unit) == pre:
            return
        def stop(why: str):
            raise EscalatingRollbackStop(f"{why}; seat {mutation.owner} is left half-removed with its runtime "
                                         "controller down", recipient=b.get("recipient") or R.ESCALATION_RECIPIENT,
                                         subject=mutation.owner)
        if composite:
            missing = [s for s in (b.get("requires_restored") or "").split(",") if s and self._kind(s) is None]
            if missing:
                stop(f"quarantined source(s) {missing} not restored")
            try:
                port.daemon_reload()
                port.enable_now(unit)
            except SeatPortError as exc:
                stop(f"re-enable of {unit} failed: {exc}")
            if self._unit_fields(unit) != pre:
                stop(f"re-enable of {unit} did not take")
            return
        port.enable_now(unit)
        if self._unit_fields(unit) != pre:
            raise OperationFailed(f"rollback enable-now {unit} did not take")

    def _unit_fields(self, unit: str) -> dict[str, str]:
        try:
            return _fields(self._show([unit])[unit])
        except _Refusal as exc:
            raise OperationFailed(exc.text) from None


class LiveDecommissionHandler(_LiveDecommissionHandlerOps):
    """The live decommission handler for ONE seat. DARK: refuses to construct while that seat's pin is off."""

    def __init__(self, persona: str, port: _DecommissionOps, binding: HostBinding,
                 host_observer: Callable[[], Sequence[str]], peer_observer: Callable[[], Mapping[str, Any]],
                 clock: Callable[[], str], **observe_options: Any) -> None:
        if not is_live(persona):
            raise LiveActuationDisabled(
                f"live seat decommission is disabled for {persona!r} (T-6254 lands dark; a per-seat reviewed "
                "flip of LIVE_ACTUATION_ENABLED at a supervised first fire)"
            )
        self._wire(port, binding, host_observer, peer_observer, clock, **observe_options)  # pragma: no cover
