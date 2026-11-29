"""kino component: executor-side registration (ORG-080 §2; T-5966, Recovery D15 ruling K1-K7).

``OP_KINDS`` is literal data (read with ast.literal_eval): seat privilege, in the
component's own non-reserved ``kino.organ`` class.

``HANDLERS`` holds ONE handler and it is SIMULATED (K1, dark: nothing live): ``KinoOrganSim``
keeps the kino organ (the service, the deployment copy, the source checkout and the
timer's last-deployed state) as JSON state inside the simulated host. It never calls
a live step of tools/kino_pwa_autodeploy.py (no sudo, no systemctl, no git, no rsync,
no /opt or /home/claude path). It DOES share that module's pure pieces so the leg and
the timer cannot drift: the deploy flock (K2: ``acquire_deploy_lock``, taken at the
module's own ``_lockfile()``) and the stage order (``GATED_STAGES`` / ``run_gated_stages``).

Simulated state::

    service:     {active: bool, unit_text: str, restarts: int}
    deploy:      {present: bool, sha: str|None, tree: str|None}   # tree = rsynced content
    checkout:    {head: str|None}
    timer_state_sha: str|None          # the timer's last-deployed SHA file, simulated
    reconcile:   {authorized_sha: str|None, consumed: bool}       # the T-3936 channel
    known_shas:  [sha, ...]            # fetched history, oldest first (ff = later index)
    build_sha / gate_passed_sha        # the checkout's build artifacts and the smoke gate
    txn:         null | {op, prev, new[, hold_before]}   # a deploy in flight or unreversed; a repair deploy also
                                                          # snapshots the pre-repair hold (value or null) write-ahead
    rollback_hold: null | {from, to} | {invalid: str}  # the timer's rolled-back-from marker (T-6587), simulated; the
                                                       # {invalid} shape (T-6588) models an unreadable/malformed marker
    faults:      {build, smoke, rsync, restart, is_active, rollback_smoke,
                  archive, deps_install, repair_build, repair_smoke: int}  # fail N times
    attestation: null | {evidence key: str}
    last_update / last_rollback: receipts of the last update / rollback
    archive:     {sha, deps_sha, build_sha, gate_passed_sha}   # the repair gate's scratch tree (T-6588)
    last_repair: null | {rolled_back_to, receipt_new_sha, ...}  # the repair leg's record (T-6588)

Rollback of the deploy op (K3) rebuilds the PREVIOUS revision from a read-only archive
(simulated by ``known_shas``) through the same smoke gate; the checkout is never rewound.
"""

from __future__ import annotations

import copy
import hashlib
import json

from tools import kino_pwa_autodeploy as AD
from tools.persona_installer_contracts import MutationRecord, OperationEvidence, PreflightResult

OP_KINDS = {
    "kino.adopt-attest": ("kino.organ", "seat"),
    "kino.update-advance": ("kino.organ", "seat"),
    "kino.update-gate": ("kino.organ", "seat"),
    "kino.update-deploy": ("kino.organ", "seat"),
    "kino.repair-gate": ("kino.organ", "seat"),  # T-6588: the operator repair leg, beside (never inside) the update kinds
    "kino.repair-deploy": ("kino.organ", "seat"),
}
REPAIR_KINDS = frozenset({"kino.repair-gate", "kino.repair-deploy"})

EVIDENCE_KEYS = ("service", "deploy_dir", "unit_sha256", "working_directory", "exec_start", "user", "environment_sha256")
GATE_STAGES = tuple(s for s in AD.GATED_STAGES if s[0] in ("build", "smoke"))
DEPLOY_STAGES = tuple(s for s in AD.GATED_STAGES if s[0] in ("rsync", "restart", "verify_active"))
_FAULTS = ("build", "smoke", "rsync", "restart", "is_active", "rollback_smoke", "archive", "deps_install", "repair_build", "repair_smoke")
ROLLBACK_NOTE = (
    "the source checkout still sits at the new revision (K3: never rewound); the rollback wrote a "
    "rolled-back-from hold first, so the autodeploy timer holds while origin/main is that revision and "
    "resumes when origin/main advances (T-6587)"
)


def _default_state():
    return {
        "service": {"active": False, "unit_text": "", "restarts": 0},
        "deploy": {"present": False, "sha": None, "tree": None},
        "checkout": {"head": None},
        "timer_state_sha": None,
        "reconcile": {"authorized_sha": None, "consumed": False},
        "known_shas": [],
        "build_sha": None,
        "gate_passed_sha": None,
        "txn": None,
        "rollback_hold": None,
        "faults": {name: 0 for name in _FAULTS},
        "attestation": None,
        "last_update": None,
        "last_rollback": None,
        "archive": {"sha": None, "deps_sha": None, "build_sha": None, "gate_passed_sha": None},
        "last_repair": None,
    }


def _sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _canon(value):
    return json.dumps(value, sort_keys=True)


def _unit(text):
    """The unit-file keys the evidence names (a plain key=value read; no systemd is asked)."""

    fields = {"WorkingDirectory": "", "ExecStart": "", "User": ""}
    environment = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key in fields and not fields[key]:
            fields[key] = value.strip()
        elif key == "Environment":
            environment.append(value.strip())
    return fields, sorted(environment)


class KinoOrganSim:
    name = "kino-organ"
    kinds = frozenset(OP_KINDS)

    def __init__(self):
        self.state = _default_state()
        self._backend = None

    def bind_backend(self, backend):
        self._backend = backend

    # --- observation -----------------------------------------------------------

    def evidence(self):
        st = self.state
        fields, environment = _unit(st["service"]["unit_text"])
        return {
            "service": "active" if st["service"]["active"] else "inactive",
            "deploy_dir": "present" if st["deploy"]["present"] else "absent",
            "unit_sha256": _sha(st["service"]["unit_text"]),
            "working_directory": fields["WorkingDirectory"],
            "exec_start": fields["ExecStart"],
            "user": fields["User"],
            "environment_sha256": _sha(environment),
        }

    @staticmethod
    def _lock():
        """Probe the one deploy flock (K2): a non-blocking take, released at once. Unreadable reads as held."""

        try:
            with AD.deploy_lock():
                return {"held": False, "lockfile": AD._lockfile()}
        except AD.DeployLockHeld as exc:
            return {"held": True, "lockfile": exc.lockfile}
        except AD.DeployLockUnavailable as exc:
            return {"held": True, "lockfile": exc.lockfile, "unavailable": True}

    def _observation(self):
        st = self.state
        observation = {
            "service": {"active": st["service"]["active"]},
            "deploy": {"present": st["deploy"]["present"], "sha": st["deploy"]["sha"], "tree": st["deploy"]["tree"]},
            "checkout": copy.deepcopy(st["checkout"]),
            "reconcile": copy.deepcopy(st["reconcile"]),
            "known_shas": list(st["known_shas"]),
            "rollback_hold": copy.deepcopy(st["rollback_hold"]),
            "last_update": copy.deepcopy(st["last_update"]),
            "last_repair": copy.deepcopy(st["last_repair"]),
            "txn": copy.deepcopy(st["txn"]),
            "evidence": self.evidence(),
            "attestation": copy.deepcopy(st["attestation"]),
        }
        failed = [(iid, msg) for iid, sev, msg in _findings(observation) if sev == _FAILED]
        observation["problems"] = [msg for _i, msg in failed]
        observation["failed_invariants"] = sorted({iid for iid, _m in failed})  # the repair leg's structural-health check (T-6588)
        return observation

    def observe(self, component, scope):
        return dict(self._observation(), lock=self._lock())

    # --- slots ----------------------------------------------------------------

    def _slot_of(self, kind):
        st = self.state
        if kind in REPAIR_KINDS:
            return self._repair_slot(kind)
        if kind == "kino.adopt-attest":
            return st["attestation"]
        if kind == "kino.update-advance":
            return {"head": st["checkout"]["head"], "consumed": st["reconcile"]["consumed"]}
        if kind == "kino.update-gate":
            return {"build_sha": st["build_sha"], "gate_passed_sha": st["gate_passed_sha"]}
        return {"sha": st["deploy"]["sha"], "tree": st["deploy"]["tree"], "timer_state_sha": st["timer_state_sha"]}

    @staticmethod
    def _result(op):
        d = op.desired
        if op.kind in REPAIR_KINDS:
            return KinoOrganSim._repair_result(op)
        if op.kind == "kino.adopt-attest":
            return {k: d[k] for k in EVIDENCE_KEYS}
        if op.kind == "kino.update-advance":
            return {"head": d["target_sha"], "consumed": True}
        if op.kind == "kino.update-gate":
            return {"build_sha": d["target_sha"], "gate_passed_sha": d["target_sha"]}
        return {"sha": d["new_sha"], "tree": d["new_sha"], "timer_state_sha": d["new_sha"]}

    def _trip(self, name):
        """One injected fault: fail this stage once per count (a counter, so a retry can succeed)."""

        faults = self.state["faults"]
        if faults.get(name):
            faults[name] = int(faults[name]) - 1
            return True
        return False

    # --- EffectHandler ----------------------------------------------------------

    def preflight(self, op):
        st = self.state
        if op.kind == "kino.adopt-attest":
            current, problems = self.evidence(), self._observation()["problems"]
            drifted = sorted(k for k in EVIDENCE_KEYS if current[k] != op.desired[k])
            ok = not drifted and not problems
            return PreflightResult(ok, self.name, "healthy and matches the planned evidence" if ok else f"evidence moved or unhealthy since plan: {drifted or problems}")
        lock = self._lock()
        if lock["held"]:
            return PreflightResult(False, self.name, f"the deploy lock {lock['lockfile']} is held by another deployer (K2)")
        if op.kind in REPAIR_KINDS:
            return self._repair_preflight(op)
        if op.kind == "kino.update-advance":
            target, rec = op.desired["target_sha"], st["reconcile"]
            if st["checkout"]["head"] == target:
                return PreflightResult(True, self.name, "checkout already at the target")
            if rec["authorized_sha"] != target:
                return PreflightResult(False, self.name, f"reconcile authorization is {rec['authorized_sha']}, not {target} (K3)")
            if rec["consumed"]:
                return PreflightResult(False, self.name, "the one-shot reconcile receipt is already consumed (K3)")
            if not self._ff(st["checkout"]["head"], target):
                return PreflightResult(False, self.name, f"{target} is not a fast-forward of the checkout (diverged); never rewound")
            return PreflightResult(True, self.name, "lock free, exact-SHA authorization present, fast-forward")
        if op.kind == "kino.update-gate":
            ok = st["checkout"]["head"] == op.desired["target_sha"]
            return PreflightResult(ok, self.name, "checkout at the target" if ok else "the checkout is not at the target")
        ok = st["gate_passed_sha"] == op.desired["new_sha"] and st["checkout"]["head"] == op.desired["new_sha"]
        ok = ok and st["deploy"]["sha"] == op.desired["prev_sha"]
        return PreflightResult(ok, self.name, "smoke gate passed for the target; deployed is the planned previous SHA" if ok else "the gate has not passed for the target, or the deployment moved since plan")

    def _ff(self, head, target):
        known = self.state["known_shas"]
        return target in known and (head is None or head in known and known.index(target) > known.index(head))

    def rollback_intent(self, op):
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, {"slot": _canon(self._slot_of(op.kind))}, _canon(self._result(op)))

    def execute(self, op):
        mutation = self.rollback_intent(op)
        try:
            detail = self._apply(op)
        except BaseException:
            if self._backend is not None:  # a failed apply leaves its partial change durable, as a host would
                self._backend.save()
            raise
        return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, detail)

    def _apply(self, op):
        st = self.state
        if op.kind == "kino.adopt-attest":
            st["attestation"] = self._result(op)
            return "simulated kino.adopt-attest"
        with AD.deploy_lock():  # K2: the same flock as the timer; DeployLockHeld halts the op
            if op.kind in REPAIR_KINDS:
                return self._repair_apply(op)
            if op.kind == "kino.update-advance":
                return self._advance(op.desired["target_sha"])
            if op.kind == "kino.update-gate":
                return self._gate(op.desired["target_sha"])
            return self._deploy(op)

    def _advance(self, target):
        """The simulated T-3936 ``SupervisorReconcileChannel.consume``: exact SHA, one-shot receipt, ff-only."""

        st = self.state
        if st["checkout"]["head"] == target:
            return f"checkout already at {target}; reconcile receipt not consumed"
        rec = st["reconcile"]
        if rec["authorized_sha"] != target:
            raise RuntimeError(f"scoped repo reconcile refused: authorization is {rec['authorized_sha']}, not {target}")
        if rec["consumed"]:
            raise RuntimeError("scoped repo reconcile refused: the one-shot receipt is already consumed")
        if not self._ff(st["checkout"]["head"], target):
            raise RuntimeError(f"scoped repo reconcile refused: {target} is not a fast-forward of the checkout")
        st["checkout"]["head"] = target
        rec["consumed"] = True
        return f"checkout advanced to {target} through the reconcile channel (no pull fallback)"

    def _gate(self, target):
        st = self.state
        messages = []

        def build():
            if self._trip("build"):
                return False, "sim build failed (rc=1)"
            st["build_sha"] = st["checkout"]["head"]
            return True, ""

        def smoke():
            if self._trip("smoke") or st["build_sha"] != target:
                return False, "sim smoke:build failed (build artifacts missing)"
            return True, ""

        code, _detail = AD.run_gated_stages({"build": build, "smoke": smoke}, stages=GATE_STAGES, log=lambda _m: None, err=messages.append)
        if code != AD.EXIT_OK:
            raise RuntimeError(f"gate failed (exit {code}): {messages[-1]}")
        st["gate_passed_sha"] = target
        return f"build + smoke gate passed for {target}"

    def _deployment_steps(self, tree):
        """The rsync / restart / is-active stages over the simulated deployment copy."""

        st = self.state

        def rsync():
            if self._trip("rsync"):
                return False, "sim rsync failed (rc=23)"
            st["deploy"]["tree"] = tree
            return True, ""

        def restart():
            if self._trip("restart"):
                st["service"]["active"] = False  # a failed restart leaves the unit down
                return False, "sim systemctl restart kino failed (rc=1)"
            st["service"]["restarts"] += 1
            return True, ""

        def verify_active():
            if self._trip("is_active"):
                return False, "sim is-active timeout"
            st["service"]["active"] = True
            return True, "active"

        return {"rsync": rsync, "restart": restart, "verify_active": verify_active}

    def _deploy(self, op):
        st, d = self.state, op.desired
        st["txn"] = {"op": op.operation_id, "prev": d["prev_sha"], "new": d["new_sha"]}
        messages = []
        code, _detail = AD.run_gated_stages(
            self._deployment_steps(st["build_sha"]), stages=DEPLOY_STAGES, log=lambda _m: None, err=messages.append,
        )
        if code != AD.EXIT_OK:
            raise RuntimeError(f"deploy failed (exit {code}): {messages[-1]}")
        st["deploy"]["sha"] = d["new_sha"]
        st["timer_state_sha"] = d["new_sha"]
        hold = st["rollback_hold"]  # the timer clears its marker only after a verified deploy of ANOTHER sha
        if hold and not AD.hold_survives_deploy(hold["from"], d["new_sha"]):
            st["rollback_hold"] = None
        st["last_update"] = {k: d[k] for k in ("receipt_schema", "prev_sha", "new_sha", "advance_via", "authorized_sha", "gate", "rsync")}
        return f"deployed {d['prev_sha']} -> {d['new_sha']}"

    def verify_operation(self, op):
        st = self.state
        if op.kind == "kino.adopt-attest":
            stored = st["attestation"]
            if stored != self._result(op):
                return OperationEvidence(op.operation_id, op.layer, op.kind, False, "the recorded attestation is not this op's evidence")
            drifted = sorted(k for k in EVIDENCE_KEYS if self.evidence()[k] != stored[k])
            if drifted:
                return OperationEvidence(op.operation_id, op.layer, op.kind, False, f"drift from the attested evidence: {', '.join(drifted)}")
            return OperationEvidence(op.operation_id, op.layer, op.kind, True, f"attested kino evidence, unit {stored['unit_sha256'][:12]}")
        if op.kind in REPAIR_KINDS:
            return self._repair_verify(op)
        want = self._result(op)
        ok = self._slot_of(op.kind) == want
        if op.kind == "kino.update-advance":  # an already-current checkout consumes no receipt
            ok = st["checkout"]["head"] == want["head"]
        if op.kind == "kino.update-deploy":
            ok = ok and st["service"]["active"]
            detail = f"deployed {op.desired['prev_sha']} -> {op.desired['new_sha']}; service active" if ok else "the deployment is not at the new revision, or kino is not active"
        else:
            detail = f"{op.kind} postcondition met" if ok else f"{op.kind} postcondition unmet: {self._slot_of(op.kind)}"
        return OperationEvidence(op.operation_id, op.layer, op.kind, ok, detail)

    def can_rollback(self, mutation):
        current = _canon(self._slot_of(mutation.kind))
        before = mutation.before["slot"]
        if mutation.kind in REPAIR_KINDS:
            return self._repair_can_rollback(mutation, current, before)
        if mutation.kind == "kino.update-advance":  # K3: the checkout is never rewound, so this undo is an honest no-op
            if current == before:
                return PreflightResult(True, "not-applied", "checkout still at its preimage")
            return PreflightResult(True, "owned", "rewind: never (K3); nothing to undo")
        if mutation.kind == "kino.update-gate":  # build scratch only: any partial build is ours to discard
            if current == before:
                return PreflightResult(True, "not-applied", "slot still at its preimage")
            return PreflightResult(True, "owned", "a partial or finished build at the checkout; discarded")
        if mutation.kind == "kino.update-deploy":
            txn = self.state["txn"]
            if txn and txn.get("op") == mutation.operation_id:
                return PreflightResult(True, "owned", "this op's deploy transaction is unreversed")
            if current == before:
                return PreflightResult(True, "not-applied", "deployment still at its preimage")
            return PreflightResult(False, "drifted", "the deployment moved since the op")
        if current == before:
            return PreflightResult(True, "not-applied", "slot still at its preimage")
        owned = current == mutation.after_fingerprint
        return PreflightResult(owned, "owned" if owned else "drifted", "this op's result" if owned else "slot moved since the op")

    def rollback_mutation(self, mutation):
        before = json.loads(mutation.before["slot"])
        st = self.state
        if mutation.kind == "kino.adopt-attest":
            st["attestation"] = before
        elif mutation.kind in REPAIR_KINDS:
            self._repair_rollback(mutation, before)
        elif mutation.kind == "kino.update-advance":
            return  # K3: no rewind path exists; the checkout stays where the reconciler left it
        elif mutation.kind == "kino.update-gate":
            st["build_sha"], st["gate_passed_sha"] = before["build_sha"], before["gate_passed_sha"]
        else:
            self._rollback_deploy(mutation, before)

    def _rollback_deploy(self, mutation, before):
        """Rebuild the previous revision from a read-only archive and redeploy it through the same gate."""

        st = self.state
        prev = before["sha"]
        new = (st["txn"] or {}).get("new")
        try:
            with AD.deploy_lock():  # K2: a rollback is a deploy; it takes the same flock
                if prev not in st["known_shas"]:
                    raise RuntimeError(f"git archive failed: {prev} is not a known revision")
                if new:  # write-ahead, inside the flock, before any rsync (the timer's marker, T-6587)
                    st["rollback_hold"] = {"from": new, "to": prev}
                    if self._backend is not None:
                        self._backend.save()
                messages = []
                steps = {
                    "build": lambda: (True, ""),
                    "smoke": lambda: (False, "sim smoke:build failed on the rollback build") if self._trip("rollback_smoke") else (True, ""),
                    **self._deployment_steps(prev),
                }
                code, _detail = AD.run_gated_stages(steps, log=lambda _m: None, err=messages.append)
                if code != AD.EXIT_OK:
                    raise RuntimeError(f"rollback to {prev} failed (exit {code}): {messages[-1]}")
                st["deploy"]["sha"] = prev
                st["timer_state_sha"] = prev
                st["txn"] = None
                st["last_rollback"] = {
                    "rolled_back_to": prev,
                    "from_sha": new or "unknown",
                    "checkout_head": str(st["checkout"]["head"]),
                    "materialized": "git archive (checkout untouched)",
                    "gate": "smoke:build passed",
                    "note": ROLLBACK_NOTE,
                }
        except BaseException:
            if self._backend is not None:
                self._backend.save()
            raise

    # --- the repair leg (T-6588) -----------------------------------------------------
    #
    # Redeploys the PREVIOUS revision recorded in a completed update's receipt, from a
    # read-only archive (simulated by ``known_shas``): the checkout is never advanced or
    # rewound and the reconcile channel is never touched. The planner (kino.py) reads the
    # receipt; these methods only apply what it planned. SIMULATION ONLY (K1): the archive
    # build's real dependency-install argv and whether an archive tree needs the checkout's
    # .svelte-kit are T-6587's and unverified. ``deps_install`` below is a modeled,
    # fault-injectable step, not a claim about how the real install behaves.

    def _repair_slot(self, kind):
        st = self.state
        if kind == "kino.repair-gate":
            return dict(st["archive"])
        return {"sha": st["deploy"]["sha"], "tree": st["deploy"]["tree"], "timer_state_sha": st["timer_state_sha"]}

    @staticmethod
    def _repair_result(op):
        target = op.desired["target_sha"]
        if op.kind == "kino.repair-gate":
            return {"sha": target, "deps_sha": target, "build_sha": target, "gate_passed_sha": target}
        return {"sha": target, "tree": target, "timer_state_sha": target}

    @staticmethod
    def _hold_in_the_way(hold, d):
        """The marker has ONE slot: a repair may run only over no hold or exactly the hold it would write (kino.py repeats this at plan time)."""

        new = d.get("receipt_new_sha") or d["from_sha"]  # the gate op names it from_sha, the deploy op receipt_new_sha
        return hold is not None and hold != {"from": new, "to": d["target_sha"]}

    def _repair_preflight(self, op):
        st, d = self.state, op.desired
        if self._hold_in_the_way(st["rollback_hold"], d):
            return PreflightResult(False, self.name, "a hold for another revision is in force (or the marker is invalid); the marker has one slot, so the operator must resolve that hold first")
        if op.kind == "kino.repair-gate":
            ok = st["deploy"]["sha"] == d["from_sha"] and d["target_sha"] in st["known_shas"]
            return PreflightResult(ok, self.name, "lock free; deployed is the receipt's new SHA and the previous SHA is archivable" if ok else "the deployment moved since plan, or the previous SHA is not archivable")
        ok = st["archive"]["gate_passed_sha"] == d["target_sha"] and st["deploy"]["sha"] == d["receipt_new_sha"]
        return PreflightResult(ok, self.name, "smoke gate passed for the archived previous SHA; deployed is the receipt's new SHA" if ok else "the repair gate has not passed for the previous SHA, or the deployment moved since plan")

    def _repair_apply(self, op):
        return self._repair_gate(op.desired["target_sha"]) if op.kind == "kino.repair-gate" else self._repair_deploy(op)

    def _repair_gate(self, target):
        st = self.state
        messages = []

        def build():
            if self._trip("archive"):
                return False, "sim git archive failed (rc=128)"
            st["archive"].update(sha=target, deps_sha=None, build_sha=None, gate_passed_sha=None)
            if self._trip("deps_install"):
                return False, "sim dependency install failed (frozen lockfile)"
            st["archive"]["deps_sha"] = target
            if self._trip("repair_build"):
                return False, "sim build failed (rc=1)"
            st["archive"]["build_sha"] = target
            return True, ""

        def smoke():
            if self._trip("repair_smoke") or st["archive"]["build_sha"] != target:
                return False, "sim smoke:build failed (build artifacts missing)"
            return True, ""

        code, _detail = AD.run_gated_stages({"build": build, "smoke": smoke}, stages=GATE_STAGES, log=lambda _m: None, err=messages.append)
        if code != AD.EXIT_OK:
            raise RuntimeError(f"gate failed (exit {code}): {messages[-1]}")
        st["archive"]["gate_passed_sha"] = target
        return f"archive rebuild of {target} + dependency install + build + smoke gate passed"

    def _repair_deploy(self, op):
        st, d = self.state, op.desired
        target, bad = d["target_sha"], d["receipt_new_sha"]
        # Re-check the hold INSIDE the flock, before anything is written: the preflight probes the lock and releases
        # it, so a deployer that ran wholly in that gap may have written a foreign hold. Halt (as _advance does) with
        # nothing mutated. The gate op writes no hold, so it needs no such re-check; this op is the only writer.
        if self._hold_in_the_way(st["rollback_hold"], d):
            raise RuntimeError(
                "repair refuses: a hold for another revision is in force (or the marker is invalid); the marker has one slot, "
                "so the operator must resolve that hold first. Nothing was written"
            )
        # snapshot the pre-repair hold (a value, or None for absent) so an undo restores exactly it, write-ahead with the txn
        st["txn"] = {"op": op.operation_id, "prev": bad, "new": target, "hold_before": copy.deepcopy(st["rollback_hold"])}
        st["rollback_hold"] = {"from": bad, "to": target}  # write-ahead, inside the flock, before any rsync (same marker as the update rollback, T-6587)
        if self._backend is not None:
            self._backend.save()
        messages = []
        code, _detail = AD.run_gated_stages(
            self._deployment_steps(target), stages=DEPLOY_STAGES, log=lambda _m: None, err=messages.append,
        )
        if code != AD.EXIT_OK:
            raise RuntimeError(f"repair deploy failed (exit {code}): {messages[-1]}")
        st["deploy"]["sha"] = target
        st["timer_state_sha"] = target
        st["txn"] = None
        st["last_repair"] = {
            "rolled_back_to": target,
            "receipt_new_sha": bad,
            "receipt_prev_sha": d["receipt_prev_sha"],
            "checkout_head": str(st["checkout"]["head"]),
            "materialized": d["materialized"],
            "gate": "smoke:build passed",
            "note": ROLLBACK_NOTE,
        }
        return f"repair redeployed {target} (the receipt's previous revision) over {bad} (the receipt's new revision)"

    def _repair_verify(self, op):
        st = self.state
        ok = self._repair_slot(op.kind) == self._repair_result(op)
        if op.kind == "kino.repair-deploy":
            ok = ok and st["service"]["active"]
            d = op.desired
            detail = f"repair redeployed {d['target_sha']} (the receipt's previous revision) over {d['receipt_new_sha']} (the receipt's new revision); service active" if ok else "the deployment is not at the previous revision, or kino is not active"
        else:
            detail = f"{op.kind} postcondition met" if ok else f"{op.kind} postcondition unmet: {self._repair_slot(op.kind)}"
        return OperationEvidence(op.operation_id, op.layer, op.kind, ok, detail)

    def _repair_can_rollback(self, mutation, current, before):
        if mutation.kind == "kino.repair-gate":  # archive scratch only: any partial build is ours to discard
            if current == before:
                return PreflightResult(True, "not-applied", "slot still at its preimage")
            return PreflightResult(True, "owned", "a partial or finished archive build; discarded")
        txn = self.state["txn"]
        if txn and txn.get("op") == mutation.operation_id:
            return PreflightResult(True, "owned", "this op's deploy transaction is unreversed")
        if current == before:
            return PreflightResult(True, "not-applied", "deployment still at its preimage")
        return PreflightResult(False, "drifted", "the deployment moved since the op")

    def _repair_rollback(self, mutation, before):
        """Undo of the repair: gate scratch is discarded; a half-done deploy is restored to the pre-repair revision.

        ``_rollback_deploy`` is NOT reused: it records a hold on the txn's "new" sha, which for a repair is the
        previous revision (the one being deployed). Here the hold is restored to exactly the snapshot taken
        write-ahead in the txn (a value, or absent), never blindly cleared."""

        st = self.state
        if mutation.kind == "kino.repair-gate":
            st["archive"] = dict(before)
            return
        pre = before["sha"]
        txn = st["txn"] or {}
        try:
            with AD.deploy_lock():  # K2: a restore is a deploy; it takes the same flock
                if pre not in st["known_shas"]:
                    raise RuntimeError(f"git archive failed: {pre} is not a known revision")
                messages = []
                steps = {
                    "build": lambda: (True, ""),
                    "smoke": lambda: (False, "sim smoke:build failed on the restore build") if self._trip("rollback_smoke") else (True, ""),
                    **self._deployment_steps(pre),
                }
                code, _detail = AD.run_gated_stages(steps, log=lambda _m: None, err=messages.append)
                if code != AD.EXIT_OK:
                    raise RuntimeError(f"restore of {pre} failed (exit {code}): {messages[-1]}")
                st["deploy"]["sha"] = pre
                st["timer_state_sha"] = before["timer_state_sha"]
                st["txn"] = None
                if "hold_before" in txn:  # no snapshot means this op never wrote a hold: leave whatever is there alone
                    st["rollback_hold"] = copy.deepcopy(txn["hold_before"])  # exactly the pre-repair hold: a value, or absent
        except BaseException:
            if self._backend is not None:
                self._backend.save()
            raise

    def dump_state(self):
        return copy.deepcopy(self.state)

    def load_state(self, state):
        merged = _default_state()
        loaded = copy.deepcopy(dict(state))
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key].update(value)
            else:
                merged[key] = value
        self.state = merged


#: the org.pantheon.kino/v1 invariant list (KI1-KI5), evaluated by VERIFY.
_PASS_DETAIL = {
    "KI1-service-active": "kino.service is active",
    "KI2-deploy-dir-present": "the deployment copy is present",
    "KI3-unit-config": "the unit's WorkingDirectory is the deployment copy and ExecStart and User are set",
    "KI4-deployed-current": "the deployed SHA equals the source checkout's HEAD",
    "KI5-attestation-current": "the attestation matches the current evidence (or none is recorded)",
}
_FAILED, _DEGRADED = "failed", "degraded"


def _findings(observed):
    """(invariant id, severity, message) for each breach, over the observation only."""

    out = []
    if not (observed.get("service") or {}).get("active"):
        out.append(("KI1-service-active", _FAILED, "kino.service is not active"))
    deploy = observed.get("deploy") or {}
    if not deploy.get("present"):
        out.append(("KI2-deploy-dir-present", _FAILED, f"deployment copy {AD.DEPLOY_DIR} is absent"))
    evidence = observed.get("evidence") or {}
    if evidence.get("working_directory") != AD.DEPLOY_DIR:
        out.append(("KI3-unit-config", _FAILED, f"unit WorkingDirectory is {evidence.get('working_directory')!r}, not {AD.DEPLOY_DIR}"))
    for key, label in (("exec_start", "ExecStart"), ("user", "User")):
        if not evidence.get(key):
            out.append(("KI3-unit-config", _FAILED, f"unit {label} is missing"))
    head, sha = (observed.get("checkout") or {}).get("head"), deploy.get("sha")
    if not sha:
        out.append(("KI4-deployed-current", _DEGRADED, "deployed SHA is unknown"))
    elif sha != head:
        out.append(("KI4-deployed-current", _DEGRADED, f"deployed {sha} is not the checkout HEAD {head}"))
    elif deploy.get("tree") != sha:
        out.append(("KI4-deployed-current", _DEGRADED, f"deployed tree {deploy.get('tree')} does not match the recorded SHA {sha}"))
    attested = observed.get("attestation")
    if attested is not None:
        drifted = sorted(k for k in EVIDENCE_KEYS if evidence.get(k) != attested.get(k))
        if drifted:
            out.append(("KI5-attestation-current", _DEGRADED, f"drift from the attested evidence: {', '.join(drifted)}"))
    return out


def VERIFY(list_doc, observed, scope):  # noqa: N802 -- the engine's registration name (components.py)
    """Evaluate org.pantheon.kino/v1 (KI1-KI5) over the observed kino state.

    Any FAILED finding makes the state unhealthy; DEGRADED-only findings make it degraded."""

    observation = (observed or {}).get(KinoOrganSim.name)
    if not isinstance(observation, dict) or "evidence" not in observation:
        raise ValueError("no kino observation: could not ask")
    findings = _findings(observation)
    results, severities = [], set()
    for entry in list_doc.get("invariants") or []:
        iid = entry.get("id") if isinstance(entry, dict) else None
        if iid not in _PASS_DETAIL:
            results.append({"id": str(iid), "status": "alarm", "detail": "no evaluator for this invariant"})
            severities.add(_FAILED)
            continue
        mine = [(sev, msg) for fid, sev, msg in findings if fid == iid]
        severities.update(sev for sev, _m in mine)
        if mine:
            results.append({"id": iid, "status": "fail", "detail": "; ".join(m for _s, m in mine)})
        else:
            results.append({"id": iid, "status": "pass", "detail": _PASS_DETAIL[iid]})
    state = "unhealthy" if _FAILED in severities else "degraded" if severities else "ready"
    return {"results": results, "state": state}


HANDLERS = [KinoOrganSim()]
