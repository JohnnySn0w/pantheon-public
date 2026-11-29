"""germination-engine component: executor-side registration (ORG-080 A-5; T-5106 tranches T1, T2, T3, T4, T5).

``OP_KINDS`` is empty: the four kinds this handler serves are the engine's own root
vocabulary (``op_registry.ENGINE_KINDS``), not a component declaration (components may add
seat-privilege kinds only). ``HANDLERS`` serves exactly those kinds over the SIMULATED
backend and nothing else; ``bind_backend`` (called by ``SimulatedHostBackend.register_handler``)
raises for any other backend, so this handler can never be attached to a live one. There is
no live handler anywhere in this arc (A-5 dark condition).

Effects. The component lock state (the lock dir and one leaf per component) and the gates
tree are a JSON MODEL kept in the simulated-host state document. The lock state is
BOUND TO THE BOOT it was laid down on (a tmpfs on a real host): ``observe`` reports ``locks``
as None once the boot id has changed, which is what makes a reboot re-plan the locks and the
marker. The postboot marker is the ONE real-file effect: it is written at
``backend.postboot_marker_path`` with the engine's own ``marker.write_marker``, and a rollback
restores its preimage (the previous bytes, or no file at all).

FIDELITY GAPS (this is a simulation; nothing below is proven for a real host):
  1. Locks and the gates tree are modelled, not real: no flock files, directories, modes or
     ownership are created. The engine's coordinator creates its own leaf directories on demand
     (``coordinator.bootstrap_component``), so this model is read by the planner and the tests,
     never by the coordinator.
  2. The marker is written in-process by the engine as the invoking sim user. On a real host
     ``germinate-postboot.service`` writes it as root onto tmpfs through a wrapper authored in
     T-6376; owner, mode and tmpfs semantics, and the unit itself, are not exercised here.

T2 (configure) adds two modelled subjects, both in the simulated-host state document: the gates
SUBTREES (one per scope, each a set of component leaves; add-only, so a rollback restores the
preimage leaf set and an execute never removes a leaf) and the engine CONFIG RECORD (update_policy,
instance id, roster and component digests). Neither is boot-bound (the gates tree is persistent).
The configure leg never touches the postboot marker.

  3. Instance id gap (for T-6376): the manifest's instance.id (instance.yaml, e.g. pantheon-vps-0) is
     what the config record and each subtree carry, but the simulated engine's own ``--instance``
     default is "sim" and the plan request carries no instance. The two are not reconciled here
     (executor.py is out of scope for T2); a live path must bind them.
  4. The config record and subtrees are modelled, not files: no path, owner, mode or atomic-replace
     semantics are exercised.

T3 (self-health) adds ``VERIFY``: the invariant list org.pantheon.germination-engine/v1 (GE-1..GE-12,
germination-engine.invariants.yaml) evaluated over this handler's SIMULATED observation alone. It is pure:
it reads nothing from a host, a registry or a roster, so it checks the engine's observed state for
internal coherence (lock leaves vs gate subtrees vs the config record), not currency against the checkout
(configure replanning owns that; a checkout-reading observation is T-6376). ``observe`` gained the one
read-only facts: ``gates_subtree_instances`` (GE-7), the engine's own run records and the op-registry
digests and rollback age (GE-9..GE-12; read through the bound backend's run store, lstat/fd-held reads only) and the run-state
tree's real on-disk modes (GE-8). ``VERIFY`` itself stays pure: the clock is read once in ``observe``
(``observed_at``), never in the evaluators. Modes of the locks, gates and config are NOT modelled at the
simulated tier (FIDELITY GAPS 1 and 4); only the run-state tree is real on disk, so GE-8 is a labelled
proxy for the live modes (T-6376). There is NO emitter block (T-6385 is the follow-up).

T4 (update) adds one modelled subject, the framework REVISION RECORD (``revision:record``, served by the existing
``engine.config-record.write`` kind: same kind, new subject; no new engine kind). The staged unit candidate is an
ordinary seat ``atomic-write`` served by the backend's file handler, not by this handler. The cutover op is the
only op this handler serves for the update leg, and it re-checks, at preflight and again at execute, that the
staged candidate's bytes hash to the declared unit sha256 (the root side never trusts seat-written bytes; this
closes the plan-to-apply window). It also refuses while ANY other component holds a claim or has a
rollback_incomplete run (ORG-080 D-Y; ``observe`` reports ``component_holds``, ``rollback_incomplete`` and
``holds_error``, read-only: claims through ``coordinator.read_claim``, runs through the fd-held record reads;
an unreadable claim or record counts as a hold). The engine's own claim is excluded (the executor's own
claim-held check covers it). The engine NEVER moves a git checkout: no handler here touches one.

  5. The revision record is modelled, not a file; the cutover does not install the staged unit on a real host
     (host-substrate owns unit install) and the staged bytes are not cleaned up afterwards. A live path is T-6376.
  6. No state migration runs between state-schema versions: the record only moves. Live path T-6376.

T5 (remove) adds NO new kind or subject: the same four engine kinds serve the remove path with a ``state: retired`` desired
value ("same kinds, retire subjects"; no op_registry.py change). A retire op removes its subject from the model (the revision
and config records, a gates subtree, the gates tree, a lock leaf, the lock dir) or unlinks the postboot marker, and records
``{"retire": True, "was": <preimage>}`` as its rollback snapshot so a halt restores the preimage. Every retire op re-checks the
whole blocker set at preflight and at execute (any other component's claim, any unfenced rollback_incomplete, an unreadable
store, or any other component whose LATEST run, per tuple component/scope/instance ordered by the store-minted monotonic ULID run_id (the run dir name; ORG-080 §4); never by a record-body field such as created_at (Recovery D15 condition 2026-11-10),
is not a SATISFIED remove; components with no run records do not block: the softer reading of the
tranche-plan "any run record" wording, Orchestrator ruling 2026-11-10, P1 / D10: the literal reading could never pass on a real host).
This handler NEVER writes, unlinks, renames or chmods the engine's own run-state subtree: it is the audit tombstone. The marker
unlink is the one honest irreversible step: a kill after it and before its record write leaves a run that cannot be rolled back
or reconciled (postboot-unmet; residual E5, pinned beside Recovery's binding residual below). Unit retirement is host-substrate's,
not planned here; the staged-candidate residue and the unit ordering hazard are live gaps for T-6376.

  7. Retired subjects are modelled, not files (FIDELITY GAPS 1 and 4 apply). Live remove (unit ordering, staged residue, real
     unlink on tmpfs) is T-6376.

RESIDUAL (see engine/bootstrap.py): ``rollback`` is not covered by the C3 exemption, so a HALTED
bootstrap run on a host whose marker is still unmet cannot be rolled back through the engine.
T-6466 manual recovery: write the marker for the current boot, then roll back. The boot-aware rule in ``can_rollback``
(``_cross_boot_marker``) keeps that recovery convergent across a reboot: a marker the postboot service or operator re-made for
the current boot is left in place when the op recorded a different boot id (fail-closed; see its docstring).
"""

from __future__ import annotations

import datetime as _dt
import re

from tools.germinate.components.germination_engine_marker import MarkerBootMixin
from tools.germinate.components.germination_engine_model import (
    CONFIG_KIND,
    CONFIG_SCHEMA,
    CONFIG_TARGET,
    ENGINE_KINDS,
    GATES_KIND,
    GATES_SUBTREE_PREFIX,
    GATES_TARGET,
    LOCKS_COMPONENT_PREFIX,
    LOCKS_DIR_TARGET,
    LOCKS_KIND,
    MARKER_KIND,
    MARKER_TARGET,
    NAME,
    OP_KINDS,
    RETIRED,
    REVISION_TARGET,
    _BLOCKING_CAP,
    _CONFIG_KEYS,
    _HEX64,
    _MODES_CAP,
    _PROBLEM_STATES,
    _REVISION_DESIRED_KEYS,
    _RUNS_CAP,
    _STAGING_PREFIX,
    _TARGET_KIND,
    _canonical,
    _sha,
)
from tools.germinate.components.germination_engine_observation import ObservationMixin, run_state_modes
from tools.germinate.components.germination_engine_operations import OperationMixin
from tools.germinate.engine.run_state import DIR_MODE, FILE_MODE
from tools.persona_installer import OperationFailed


class EngineBootstrapSim(MarkerBootMixin, ObservationMixin, OperationMixin):
    name = NAME
    kinds = frozenset(ENGINE_KINDS)

    def __init__(self):
        self._backend = None
        self._locks = None  # {"boot_id": str, "dir": bool, "components": [str]} or None
        self._gates_tree = False
        self._subtrees = {}  # name -> {"instance": str, "components": [str]}
        self._config = None  # the engine config record or None
        self._revision = None  # the framework revision record {id, unit_sha256, state_schema_version} or None (= the baseline)
        self._clock = lambda: _dt.datetime.now(_dt.timezone.utc)  # injectable: observed_at only, never read by VERIFY

    def bind_backend(self, backend):
        from tools.germinate.engine.backend import EVIDENCE_SCOPE, SimulatedHostBackend

        if not isinstance(backend, SimulatedHostBackend) or getattr(backend, "evidence_scope", None) != EVIDENCE_SCOPE:
            raise ValueError(f"{NAME} handler binds only to the simulated backend, not {type(backend).__name__} (T-5106 dark bootstrap)")
        self._backend = backend

    def _bound(self):
        if self._backend is None:
            raise OperationFailed(f"{NAME} handler is not bound to a simulated backend")
        return self._backend

    @staticmethod
    def _run_state_modes(root):
        """Compatibility wrapper: keep the entry module's monkeypatchable walk cap."""

        return run_state_modes(root, _MODES_CAP)

    def dump_state(self):
        return {"locks": self._locks, "gates_tree": self._gates_tree, "gates_subtrees": self._subtrees, "config": self._config, "revision": self._revision}

    def load_state(self, state):
        self._locks = state.get("locks")
        self._gates_tree = bool(state.get("gates_tree", False))
        self._subtrees = dict(state.get("gates_subtrees") or {})  # tolerant of T1-shaped state documents
        self._config = state.get("config")
        self._revision = state.get("revision")  # tolerant of T1..T3-shaped state documents


HANDLERS = [EngineBootstrapSim()]


# --- org.pantheon.germination-engine/v1 invariant list (GE-1..GE-12), evaluated by VERIFY -----------------

_FAILED, _DEGRADED = "failed", "degraded"
_GE1, _GE2, _GE3, _GE4, _GE5, _GE6, _GE7, _GE8, _GE9, _GE10, _GE11, _GE12 = (
    "GE-1-postboot-current", "GE-2-lock-dir", "GE-3-lock-leaves", "GE-4-gates-tree",
    "GE-5-gate-subtrees", "GE-6-config-record", "GE-7-config-coherent", "GE-8-run-state-modes",
    "GE-9-no-rollback-incomplete", "GE-10-no-stale-halt", "GE-11-op-registry-digest",
    "GE-12-no-stuck-rolling-back",
)
#: A HALTED or PARKING_FAILED run older than this (vs the observation time) is failed, younger is degraded
#: (an operator rollback is owed). Recovery review point; pinned by a test.
STALE_HALT_SECONDS = 3600
#: A live rollback gets a short normal window. Beyond five minutes it is
#: degraded; beyond the one-hour simulated-tier incident horizon it is failed.
#: Exact values are surfaced for Recovery's T-6437 D15 content review.
ROLLING_BACK_DEGRADED_SECONDS = 300
ROLLING_BACK_FAILED_SECONDS = 3600
_SUBTREE_NAME = re.compile(r"^(system|seat-[1-9][0-9]*)$")
_PASS_DETAIL = {
    _GE1: "the postboot marker is current for this boot",
    _GE2: "the component lock directory exists on this boot",
    _GE3: "every required component has a lock leaf",
    _GE4: "the gates tree exists",
    _GE5: "the system and seat gate subtrees exist and hold every lock-leaf component",
    _GE6: "the config record is well-formed",
    _GE7: "the config record matches the lock leaves and every gate subtree's instance",
    _GE8: "the run-state tree holds only 0700 directories and 0600 regular files owned by the engine uid",
    _GE9: "no engine run is in ROLLBACK_INCOMPLETE",
    _GE10: "no engine run is HALTED or PARKING_FAILED",
    _GE11: "the loaded op-registry digest equals the one recorded by the bootstrap install run",
    _GE12: "no engine run is stuck in ROLLING_BACK",
}


def _str(value):
    return isinstance(value, str) and bool(value)


def _leaves(value):
    """A list of strings, or None when it is anything else."""

    return value if isinstance(value, list) and all(isinstance(c, str) for c in value) else None


def _lock_components(obs):
    """The observed lock leaves as a list, or None (locks gone / mistyped)."""

    locks = obs.get("locks")
    return _leaves(locks.get("components")) if isinstance(locks, dict) else None


def _subtrees(obs):
    """name -> leaf list when the subtree fact is well-typed, else None."""

    subtrees = obs.get("gates_subtrees")
    if not isinstance(subtrees, dict) or not all(isinstance(k, str) and _leaves(v) is not None for k, v in subtrees.items()):
        return None
    return subtrees


def _ge1(obs):
    marker, boot_id = obs.get("marker"), obs.get("boot_id")
    if not isinstance(marker, dict) or not _str(boot_id):
        return [(_FAILED, "postboot marker or boot id not observed")]
    if marker.get("state") != "current" or marker.get("boot_id") != boot_id:
        return [(_FAILED, f"postboot marker is {marker.get('state')!r}, not current for this boot")]
    return []


def _ge2(obs):
    locks = obs.get("locks")
    if not isinstance(locks, dict):
        return [(_FAILED, "locks not observed (gone after a reboot, or never laid)")]
    return [] if locks.get("dir") is True else [(_FAILED, "the lock directory does not exist")]


def _ge3(obs):
    have = _lock_components(obs)
    if not have:
        return [(_FAILED, "lock leaves not observed, empty or mistyped")]
    subtrees = _subtrees(obs) or {}
    need = {NAME}.union(*[set(v) for v in subtrees.values()])
    missing = sorted(need - set(have))
    return [(_FAILED, f"missing lock leaf for: {', '.join(missing)}")] if missing else []


def _ge4(obs):
    return [] if obs.get("gates_tree") is True else [(_FAILED, "the gates tree does not exist")]


def _ge5(obs):
    subtrees = _subtrees(obs)
    if subtrees is None:
        return [(_FAILED, "gate subtree observation is mistyped")]
    if not subtrees:
        if obs.get("config") is None:
            # DEGRADED today; flips to FAILED in the same change that makes configure mandatory after
            # bootstrap (Recovery D15 ruling 2026-11-10, T-5106). Do not flip it anywhere else.
            return [(_DEGRADED, "configure has not run: no gate subtrees and no config record")]
        return [(_FAILED, "no system gate subtree")]
    out = []
    if "system" not in subtrees:
        out.append((_FAILED, "no system gate subtree"))
    bad = sorted(name for name in subtrees if not _SUBTREE_NAME.match(name))
    if bad:
        out.append((_FAILED, f"bad gate subtree name: {', '.join(bad)}"))
    have = _lock_components(obs)
    if have is None:
        out.append((_DEGRADED, "lock leaves not observed: could not compare the subtree leaves"))
        return out
    for name in sorted(subtrees):
        missing = sorted(set(have) - set(subtrees[name]))
        if missing:
            out.append((_FAILED, f"{name}: missing leaf for {', '.join(missing)}"))
    return out


def _config_error(config):
    """Why a config record is malformed (None = well-formed)."""

    if not isinstance(config, dict) or set(config) != _CONFIG_KEYS:
        return "config record is not an object with exactly the five keys"
    if config["schema"] != CONFIG_SCHEMA:
        return "config record schema is wrong"
    if config["update_policy"] not in ("auto", "manual"):
        return "config record update_policy is not auto or manual"
    if not _str(config["instance_id"]):
        return "config record instance_id is not a non-empty string"
    for key in ("roster_sha256", "components_sha256"):
        if not isinstance(config[key], str) or not _HEX64.match(config[key]):
            return f"config record {key} is not 64 lowercase hex"
    return None


def _ge6(obs):
    config = obs.get("config")
    if config is None:
        subtrees = _subtrees(obs)
        if subtrees == {}:
            # DEGRADED today; flips to FAILED in the same change that makes configure mandatory after
            # bootstrap (Recovery D15 ruling 2026-11-10, T-5106). Do not flip it anywhere else.
            return [(_DEGRADED, "configure has not run: no config record")]
        return [(_FAILED, "no config record while gate subtrees exist")]
    why = _config_error(config)
    return [(_FAILED, why)] if why else []


def _ge7(obs):
    config = obs.get("config")
    if config is None or _config_error(config) is not None:
        return [(_DEGRADED, "no usable config record: could not evaluate")]
    have = _lock_components(obs)
    if have is None:
        return [(_DEGRADED, "lock leaves not observed: could not evaluate")]
    out = []
    if config["components_sha256"] != _sha(sorted(have)):
        out.append((_DEGRADED, "config record components_sha256 is stale against the lock leaves"))
    subtrees = _subtrees(obs) or {}
    instances = obs.get("gates_subtree_instances")
    if not isinstance(instances, dict):
        return out + [(_DEGRADED, "subtree instances not observed: could not evaluate")]
    for name in sorted(subtrees):
        if not _str(instances.get(name)):
            out.append((_DEGRADED, f"{name}: instance not observed: could not evaluate"))
        elif instances[name] != config["instance_id"]:
            out.append((_DEGRADED, f"{name}: instance {instances[name]!r} differs from the config record's {config['instance_id']!r}"))
    return out


def _ge8(obs):
    modes = obs.get("run_state_modes")
    if not isinstance(modes, dict):
        return [(_DEGRADED, "run-state modes not observed: could not evaluate")]
    try:
        root = modes["root"]
        if modes.get("error"):
            return [(_DEGRADED, f"run-state tree unreadable ({modes['error']}): could not evaluate")]
        if root["exists"] is not True:
            return [(_DEGRADED, "run-state root does not exist: could not evaluate")]
        want_dir, want_file = oct(DIR_MODE), oct(FILE_MODE)
        out = []
        if root["mode"] != want_dir:
            out.append((_FAILED, f"run-state root mode is {root['mode']}, not {want_dir}"))
        if root["uid"] != modes["expected_uid"]:
            out.append((_FAILED, f"run-state root owner uid {root['uid']} is not the engine uid"))
        for kind, want in (("dirs", want_dir), ("files", want_file)):
            for mode, info in sorted(modes[kind].items()):
                if mode != want:
                    out.append((_FAILED, f"{info['count']} {kind[:-1]}(s) with mode {mode}, expected {want}: first {info['first']}"))
        if modes["other"]:
            out.append((_FAILED, f"symlink or special file in the run-state tree: {', '.join(str(x) for x in modes['other'])}"))
        if modes["foreign_uid"]["count"]:
            out.append((_FAILED, f"{modes['foreign_uid']['count']} entries not owned by the engine uid: first {modes['foreign_uid']['first']}"))
        if modes["truncated"]:
            out.append((_DEGRADED, "run-state tree walk truncated: could not evaluate the rest"))
        return out
    except (KeyError, TypeError, AttributeError):
        return [(_DEGRADED, "run-state modes mistyped: could not evaluate")]


def _runs(obs):
    """(runs, early findings): the run facts when well-typed and the store was listable, else why not."""

    runs, unreadable = obs.get("engine_runs"), obs.get("unreadable_runs")
    if "run_store_error" not in obs or not isinstance(runs, list) or not isinstance(unreadable, list):
        return None, [(_DEGRADED, "run facts not observed or mistyped: could not evaluate")]
    if obs["run_store_error"] is not None:
        return None, [(_DEGRADED, f"run store unreadable ({obs['run_store_error']}): could not evaluate")]
    if not all(isinstance(r, dict) and _str(r.get("run_id")) and _str(r.get("state")) for r in runs):
        return None, [(_DEGRADED, "run facts mistyped: could not evaluate")]
    early = [(_DEGRADED, f"run record unreadable: {', '.join(str(r) for r in unreadable)}")] if unreadable else []
    return runs, early


def _ge9(obs):
    runs, early = _runs(obs)
    if runs is None:
        return early
    stuck = sorted(r["run_id"] for r in runs if r["state"] == "ROLLBACK_INCOMPLETE")
    return early + [(_FAILED, f"run {rid} is ROLLBACK_INCOMPLETE") for rid in stuck]


def _parse_ts(value):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return _dt.datetime.strptime(value, fmt).replace(tzinfo=_dt.timezone.utc)
        except (ValueError, TypeError):
            continue
    return None


def _ge10(obs):
    runs, early = _runs(obs)
    if runs is None:
        return early
    now = _parse_ts(obs.get("observed_at"))
    if now is None:
        return early + [(_DEGRADED, "observed_at not observed or unparseable: could not evaluate run ages")]
    out = list(early)
    for run in sorted((r for r in runs if r["state"] in ("HALTED", "PARKING_FAILED")), key=lambda r: r["run_id"]):
        then = _parse_ts(run.get("updated_at"))
        if then is None:
            out.append((_DEGRADED, f"run {run['run_id']} is {run['state']}: age not computable, could not evaluate"))
        elif (now - then).total_seconds() > STALE_HALT_SECONDS:
            out.append((_FAILED, f"run {run['run_id']} has been {run['state']} for over {STALE_HALT_SECONDS}s: operator rollback overdue"))
        else:
            out.append((_DEGRADED, f"run {run['run_id']} is {run['state']}: operator rollback owed"))
    return out


def _ge11(obs):
    if "bootstrap_op_registry_digest_error" not in obs or "bootstrap_op_registry_digest" not in obs:
        return [(_DEGRADED, "bootstrap op-registry digest not observed: could not evaluate")]
    loaded, recorded = obs.get("loaded_op_registry_digest"), obs["bootstrap_op_registry_digest"]
    if obs["bootstrap_op_registry_digest_error"] is not None:
        return [(_DEGRADED, f"bootstrap run digest unreadable ({obs['bootstrap_op_registry_digest_error']}): could not evaluate")]
    if not _str(loaded):
        return [(_DEGRADED, "loaded op-registry digest not observed: could not evaluate")]
    if not _str(recorded):
        return [(_DEGRADED, "no satisfied bootstrap install run observed: could not evaluate")]
    return [] if loaded == recorded else [(_FAILED, f"loaded op-registry digest {loaded} differs from the bootstrap-recorded {recorded}")]


def _ge12(obs):
    runs, early = _runs(obs)
    if runs is None:
        return early
    rolling = sorted((r for r in runs if r["state"] == "ROLLING_BACK"), key=lambda r: r["run_id"])
    if not rolling:
        return early
    now = _parse_ts(obs.get("observed_at"))
    if now is None:
        return early + [(_DEGRADED, "observed_at not observed or unparseable: could not evaluate rollback ages")]
    out = list(early)
    for run in rolling:
        then = _parse_ts(run.get("updated_at"))
        if then is None:
            out.append((_DEGRADED, f"run {run['run_id']} is ROLLING_BACK: age not computable, could not evaluate"))
            continue
        age = (now - then).total_seconds()
        if age < 0:
            out.append((_DEGRADED, f"run {run['run_id']} is ROLLING_BACK with updated_at after observed_at: age not computable, could not evaluate"))
        elif age > ROLLING_BACK_FAILED_SECONDS:
            out.append((_FAILED, f"run {run['run_id']} has been ROLLING_BACK for over {ROLLING_BACK_FAILED_SECONDS}s: rollback completion overdue"))
        elif age > ROLLING_BACK_DEGRADED_SECONDS:
            out.append((_DEGRADED, f"run {run['run_id']} has been ROLLING_BACK for over {ROLLING_BACK_DEGRADED_SECONDS}s: rollback appears stuck"))
    return out


#: invariant id -> evaluator over the observation; pinned 1:1 to the list file by a test.
GE_EVALUATORS = {_GE1: _ge1, _GE2: _ge2, _GE3: _ge3, _GE4: _ge4, _GE5: _ge5, _GE6: _ge6, _GE7: _ge7,
                 _GE8: _ge8, _GE9: _ge9, _GE10: _ge10, _GE11: _ge11, _GE12: _ge12}


def VERIFY(list_doc, observed, scope):  # noqa: N802 -- the engine's registration name (components.py)
    """Evaluate org.pantheon.germination-engine/v1 (GE-1..GE-12) over this handler's observed state.

    Any FAILED finding makes the state unhealthy; DEGRADED-only findings make it degraded. An observation
    that cannot be asked raises (the engine turns that into an alarm, never a pass)."""

    obs = observed.get(NAME) if isinstance(observed, dict) else None
    if not isinstance(obs, dict):
        raise ValueError(f"no {NAME} observation: could not ask")
    results, severities = [], set()
    for entry in list_doc.get("invariants") or []:
        iid = entry.get("id") if isinstance(entry, dict) else None
        evaluator = GE_EVALUATORS.get(iid)
        if evaluator is None:
            results.append({"id": str(iid), "status": "alarm", "severity": _FAILED, "detail": "no evaluator for this invariant"})
            severities.add(_FAILED)
            continue
        mine = evaluator(obs)
        severities.update(sev for sev, _msg in mine)
        if mine:
            severity = _FAILED if any(sev == _FAILED for sev, _msg in mine) else _DEGRADED  # the worst finding of this invariant
            results.append({"id": iid, "status": "fail", "severity": severity, "detail": "; ".join(msg for _sev, msg in mine)})
        else:
            results.append({"id": iid, "status": "pass", "detail": _PASS_DETAIL[iid]})
    state = "unhealthy" if _FAILED in severities else "degraded" if severities else "ready"
    return {"results": results, "state": state}
