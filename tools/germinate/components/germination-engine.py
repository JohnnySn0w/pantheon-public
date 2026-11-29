"""germination-engine component planner (ORG-080 §2 / A-5; T-5106 tranches T1: ``install --bootstrap``, T2: ``configure``).

Data-only. The engine's own install lays down what every other component's lifecycle
stands on: the per-component admission lock directory, one lock leaf per registered
component, the gates tree, and LAST the postboot-complete marker (ORG-080 C3). The
marker is last so a run that halts part-way never leaves a met C3 precondition over a
half-built engine. Every op is privilege root, ``write-ahead-inverse-durable``, and
one of the three engine-owned kinds (``op_registry.ENGINE_KINDS``).

The observation (``request["observed"]["germination-engine"]``, produced by the
executor-side handler) names what is already in place; an identical rerun plans
nothing (verify, not mutate). The marker op is planned only when the marker is
absent or stale (a new boot): that is how ``--reboot-recover`` is folded into an
idempotent ``install --bootstrap`` (T-5106 DECISION, ORG-080 A-5 no-new-verb ceiling).
Locks are boot-bound (a tmpfs on a real host), so after a reboot the plan re-lays the
locks and the marker and leaves a still-present gates tree alone.

The component set is read from this checkout's ``registry/systems.yaml``: every
``component`` row with a pinned internal contract, plus this component itself.

``plan_configure`` (T2) is the engine's configure leg. It is NOT bootstrap and never plans the
postboot marker: C3 stays met-or-refused at the executor, and a halted bootstrap run's rollback
keeps C3 (T-5106 Recovery residual; unchanged). It (0-1) re-converges the lock dir and the missing
component lock leaves, (2) the gates tree, (3) one gates subtree per scope, ``system`` then
``seat-<uid>`` in uid order from ``instance.yaml`` roles.*.identity.uid, each planned when the
registry's component set is not a subset of its observed leaves (ADD-ONLY: an extra leaf is never
pruned and never replanned), and (4) the engine config record
(``update_policy`` from the declared desired state, the instance id, and digests of the sorted
(account, uid) roster and the component set), planned when the observed body differs. A malformed
roster (no roles, a non-integer or non-positive uid, a duplicate uid, an unreadable
``instance.yaml``) refuses the plan. ``instance.yaml`` is planner input read from this checkout.

``plan_update(from, to)`` (T4) converges the engine's OWN footprint to a declared framework revision (see
``REVISIONS``: id, unit source and sha256, state-schema version). It never touches a checkout: only two op kinds
are ever planned, ``atomic-write`` (seat, the staged unit candidate) and ``engine.config-record.write`` (root, the
modelled revision record). Planning is state driven and never mixes the two: no staged candidate plans the stage op;
a staged candidate whose bytes equal the table plans the gated cutover (operator-class gate
``engine-update-cutover``); a converged host plans nothing. See ``plan_update`` for every typed refusal.

``plan_remove`` (T5) retires the engine's footprint behind the INDEPENDENT-AGENT-class ``decommission`` gate
(``--accept-gates`` can never answer it; only a matching pre-issued grant consumed through the engine grant
seam). It plans only the four engine-owned kinds, with a ``state: retired`` desired value and the reverse of the
install/configure/update order: the revision record, the config record, one op per gates subtree, the gates
tree, one op per lock leaf, the lock dir, and LAST the postboot marker. The first op carries the gate (one
grant binds the plan digest). The engine plans NO unit op: host-substrate is the single owner of the unit
(its remove retires ``germinate-postboot.service``). The engine's own run-state subtree is never touched: it
stays as the audit tombstone. The remove REFUSES, before any gate, grant or mutation, while any other
component could still need the engine (``_remove_blockers``): a claim, an unfenced ``rollback_incomplete``
(the engine's own included: there is NO takeover), an unreadable store, or a LATEST run that is not a
SATISFIED remove. That last rule is the softer reading of the tranche-plan "any run record" wording (Orchestrator
ruling 2026-11-10, P1 / D10): the literal reading could never pass on a real host.

``plan_repair`` (T-6466; simulated tier) re-converges the bootstrap footprint (locks, gates tree) and, when configured,
the configure footprint with the OBSERVED update_policy. It never plans the marker, the revision record or a retire.

The other legs are in ``plan_install``, ``plan_configure`` and ``plan_update`` above.
An unreadable boot id refuses the plan (fail closed: C4).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path

import yaml

HANDLER = "germination-engine"
REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY = REPO_ROOT / "registry" / "systems.yaml"
INTERNAL_REPO = "pantheon-config"
_PINNED = re.compile(r"^sha256:[0-9a-f]{64}$")

LOCKS_KIND = "engine.component-locks.ensure"
GATES_KIND = "engine.gates-tree.ensure"
MARKER_KIND = "engine.postboot-marker.write"

LOCKS_DIR_TARGET = "locks:dir"
LOCKS_COMPONENT_PREFIX = "locks:component:"
GATES_TARGET = "gates:tree"
GATES_SUBTREE_PREFIX = "gates:subtree:"
MARKER_TARGET = "postboot:marker"
CONFIG_KIND = "engine.config-record.write"
CONFIG_TARGET = "config:record"
CONFIG_SCHEMA = "pantheon-germinate-engine-config/v1"
INSTANCE = REPO_ROOT / "instance.yaml"

# --- T-5106 T5: the remove path ---------------------------------------------------------------------------
DECOMMISSION_GATE = "decommission"
RETIRED = "retired"

# --- T-5106 T4: the update path -------------------------------------------------------------------------
REVISION_TARGET = "revision:record"
UPDATE_GATE = "engine-update-cutover"
STAGING_ROOT = "/var/lib/germinate/engine/staging"
UNIT_NAME = "germinate-postboot.service"
FILES_HANDLER = "installer-files"  # the engine's own file handler: where the staged candidate is observed
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_REV_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{0,31}$")
#: The declared framework revisions, oldest first. A revision is the engine's OWN footprint: the postboot unit
#: bytes (source path + sha256) and the engine state-schema version. A host with no recorded revision is rev-1
#: (the baseline). An id not in this table, including any future one, is refused before any mutation. Tests
#: append later revisions at the marker line (the real table holds only rev-1). The unit_sha256 of rev-1 is
#: pinned to the host-substrate manifest's germinate-postboot.service pin by a test.
REVISIONS = [
    {
        "id": "rev-1",
        "unit_source": "tools/systemd/system/germinate-postboot.service",
        "unit_sha256": "b2f43f1ca5c20400d07e26deec9c477f0ed779a598bd01c2d3df659a8dd5d733",
        "state_schema_version": 1,
    },
    # REVISIONS-END
]


class PlanRefused(RuntimeError):
    """The observation or the registry is refused."""


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _components():
    """Ids of every registry component with a pinned internal contract, plus the engine itself."""

    try:
        doc = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PlanRefused(f"registry unreadable: {exc}") from None
    rows = doc.get("systems") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise PlanRefused("registry has no systems list")
    ids = {HANDLER}
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") != "component" or not isinstance(row.get("id"), str):
            continue
        contract = row.get("contract")
        if isinstance(contract, dict) and contract.get("repo") == INTERNAL_REPO and _PINNED.match(str(contract.get("digest"))):
            ids.add(row["id"])
    return sorted(ids)


def _observed(request):
    observed = (request.get("observed") or {}).get(HANDLER)
    if not isinstance(observed, dict):
        raise PlanRefused(f"request carries no {HANDLER} observation")
    boot_id = observed.get("boot_id")
    if not isinstance(boot_id, str) or not boot_id:
        raise PlanRefused("boot id unreadable: cannot bind the locks or the postboot marker to a boot (C4)")
    marker = observed.get("marker")
    if not isinstance(marker, dict) or marker.get("state") not in ("absent", "current", "stale"):
        raise PlanRefused(f"postboot marker observation refused: {marker!r}")
    locks = observed.get("locks")
    if locks is not None and not (
        isinstance(locks, dict) and isinstance(locks.get("dir"), bool) and isinstance(locks.get("components"), list)
    ):
        raise PlanRefused(f"lock observation refused: {locks!r}")
    gates = observed.get("gates_tree")
    if not isinstance(gates, bool):
        raise PlanRefused(f"gates-tree observation refused: {gates!r}")
    return boot_id, marker, locks, gates


def _op(kind, layer, target, desired, current, provenance):
    tag = _sha(target)[:10]
    return {
        "operation_id": f"{kind.replace('.', '-')}-{tag}",
        "layer": layer,
        "kind": kind,
        "target": target,
        "precondition": {"observed_sha256": _sha(current)},
        "desired": desired,
        "inverse": {"restore": "preimage"},
        "privilege": "root",
        "owner": "root",
        "provenance": provenance,
        "crash_contract": "write-ahead-inverse-durable",
        "side_effect_free": False,
    }


def _lock_ops(locks, components, provenance):
    """Layers 0-1: the lock dir (if absent) and one leaf per component not yet present."""

    have_dir = bool(locks and locks["dir"])
    have = set(locks["components"]) if locks else set()
    ops = []
    if not have_dir:
        ops.append(_op(LOCKS_KIND, 0, LOCKS_DIR_TARGET, {"lock": "dir"}, have_dir, provenance))
    for cid in components:
        if cid not in have:
            ops.append(_op(LOCKS_KIND, 1, LOCKS_COMPONENT_PREFIX + cid, {"lock": "component", "component": cid}, False, provenance))
    return ops


def _gates_ops(gates, provenance):
    """Layer 2: the gates tree (if absent)."""

    if gates:
        return []
    return [_op(GATES_KIND, 2, GATES_TARGET, {"tree": "gates"}, False, provenance)]


def plan_install(request):
    boot_id, marker, locks, gates = _observed(request)
    components = _components()
    provenance = {"planner": HANDLER, "components_sha256": _sha(components)}
    # layers ascend with the order below; the marker is last so a halt never leaves C3 met over a half-built engine
    ops = _lock_ops(locks, components, provenance) + _gates_ops(gates, provenance)
    if marker["state"] != "current":
        current = {"boot_id": marker.get("boot_id"), "state": marker["state"]}
        ops.append(_op(MARKER_KIND, 3, MARKER_TARGET, {"boot_id": boot_id}, current, provenance))
    return ops


def _roster():
    """``(instance_id, [(account, uid), ...])`` from this checkout's instance.yaml, sorted; malformed refuses."""

    try:
        doc = yaml.safe_load(INSTANCE.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PlanRefused(f"instance.yaml unreadable: {exc}") from None
    if not isinstance(doc, dict):
        raise PlanRefused("instance.yaml is not a mapping")
    instance = doc.get("instance")
    instance_id = instance.get("id") if isinstance(instance, dict) else None
    if not isinstance(instance_id, str) or not instance_id:
        raise PlanRefused("instance.yaml has no instance.id")
    roles = doc.get("roles")
    if not isinstance(roles, dict) or not roles:
        raise PlanRefused("instance.yaml has no roles")
    pairs = []
    seen = set()
    for role, body in roles.items():
        account = body.get("account") if isinstance(body, dict) else None
        identity = body.get("identity") if isinstance(body, dict) else None
        uid = identity.get("uid") if isinstance(identity, dict) else None
        if not isinstance(account, str) or not account:
            raise PlanRefused(f"role {role!r} has no account")
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            raise PlanRefused(f"role {role!r} has no positive integer identity.uid: {uid!r}")
        if uid in seen:
            raise PlanRefused(f"duplicate uid {uid} in the roster (role {role!r})")
        seen.add(uid)
        pairs.append((account, uid))
    return instance_id, sorted(pairs, key=lambda pair: (pair[1], pair[0]))


def _configure_observed(request):
    boot_id, _marker, locks, gates = _observed(request)  # the marker observation is validated, never planned from
    observed = request["observed"][HANDLER]
    subtrees = observed.get("gates_subtrees")
    if not (
        isinstance(subtrees, dict)
        and all(isinstance(k, str) and isinstance(v, list) and all(isinstance(c, str) for c in v) for k, v in subtrees.items())
    ):
        raise PlanRefused(f"gates-subtree observation refused: {subtrees!r}")
    config = observed.get("config")
    if config is not None and not isinstance(config, dict):
        raise PlanRefused(f"config-record observation refused: {config!r}")
    return locks, gates, subtrees, config


def plan_configure(request):
    locks, gates, subtrees, config = _configure_observed(request)
    policy = (request.get("desired") or {}).get("update_policy")
    if policy not in ("auto", "manual"):
        raise PlanRefused(f"update_policy {policy!r} is not one of auto, manual")
    components = _components()
    provenance = {"planner": HANDLER, "components_sha256": _sha(components)}
    return _configure_ops(locks, gates, subtrees, config, policy, components, provenance)


def _configure_ops(locks, gates, subtrees, config, policy, components, provenance):
    """Configure's convergence (lock dir and leaves, gates tree, one add-only subtree per scope, the config record).

    Shared by ``plan_configure`` (the declared policy) and ``plan_repair`` (the OBSERVED policy)."""

    instance_id, roster = _roster()
    ops = _lock_ops(locks, components, provenance) + _gates_ops(gates, provenance)
    wanted = ",".join(components)
    for name in ["system"] + [f"seat-{uid}" for _account, uid in roster]:
        have = subtrees.get(name)
        if have is None or not set(components) <= set(have):  # add-only: extra leaves neither prune nor replan
            desired = {"tree": "subtree", "name": name, "instance": instance_id, "components": wanted}
            ops.append(_op(GATES_KIND, 3, GATES_SUBTREE_PREFIX + name, desired, None if have is None else sorted(have), provenance))
    record = {
        "schema": CONFIG_SCHEMA,
        "update_policy": policy,
        "instance_id": instance_id,
        "roster_sha256": _sha([[account, uid] for account, uid in roster]),
        "components_sha256": provenance["components_sha256"],
    }
    if config != record:
        ops.append(_op(CONFIG_KIND, 4, CONFIG_TARGET, record, config, provenance))
    return ops


def _config_error(config):
    """Why an observed config record is malformed (None = well-formed); the same rule as the handler's GE-6 check."""

    if not isinstance(config, dict) or set(config) != {"schema", "update_policy", "instance_id", "roster_sha256", "components_sha256"}:
        return "config record is not an object with exactly the five keys"
    if config["schema"] != CONFIG_SCHEMA:
        return "config record schema is wrong"
    if config["update_policy"] not in ("auto", "manual"):
        return "config record update_policy is not auto or manual"
    if not isinstance(config["instance_id"], str) or not config["instance_id"]:
        return "config record instance_id is not a non-empty string"
    for key in ("roster_sha256", "components_sha256"):
        if not isinstance(config[key], str) or not _HEX64.match(config[key]):
            return f"config record {key} is not 64 lowercase hex"
    return None


def plan_repair(request):
    """Re-converge the engine's own bootstrap footprint, never the postboot marker (T-6466; simulated tier only).

    Plans only from the observation (``request["verify_result"]`` is never trusted). The marker must be ``current``:
    ``absent`` plans nothing (the executor refuses postboot-unmet first) and ``stale`` refuses; the marker is never
    planned, and neither is the revision record (an observed one is validated and left alone) or any ``state: retired``
    op, and no gate is carried. It re-lays the lock dir and missing lock leaves and the gates tree. An unconfigured engine
    (no config record, no subtree) stops there. A configured one also re-lays the add-only gate subtrees and the config
    record, using the OBSERVED ``update_policy``. A malformed config record, or subtrees with no config record (run
    configure), refuse."""

    _boot_id, marker, _locks, _gates = _observed(request)
    observed = request["observed"][HANDLER]
    if marker["state"] == "absent":
        return []
    if marker["state"] != "current":
        raise PlanRefused(f"postboot marker is {marker['state']!r}, not current for this boot; refusing to repair")
    _revision_index(observed.get("revision"))  # validates only: the revision record is never planned
    locks, gates, subtrees, config = _configure_observed(request)
    components = _components()
    provenance = {"planner": HANDLER, "leg": "repair", "components_sha256": _sha(components)}
    if config is None:
        if subtrees:
            raise PlanRefused("gate subtrees exist but there is no engine config record; run configure, repair will not invent one")
        return _lock_ops(locks, components, provenance) + _gates_ops(gates, provenance)
    why = _config_error(config)
    if why is not None:
        raise PlanRefused(f"{why}; refusing to repair over it")
    return _configure_ops(locks, gates, subtrees, config, config["update_policy"], components, provenance)


def _revision_index(record):
    """Index into ``REVISIONS`` of an observed revision record (None = unrecorded = the baseline, rev-1); else refuses."""

    if record is None:
        return 0
    if not (
        isinstance(record, dict)
        and set(record) == {"id", "unit_sha256", "state_schema_version"}
        and isinstance(record["id"], str)
        and isinstance(record["unit_sha256"], str)
        and isinstance(record["state_schema_version"], int)
        and not isinstance(record["state_schema_version"], bool)
    ):
        raise PlanRefused(f"revision record observation refused: {record!r}")
    for index, row in enumerate(REVISIONS):
        if (row["id"], row["unit_sha256"], row["state_schema_version"]) == (
            record["id"], record["unit_sha256"], record["state_schema_version"],
        ):
            return index
    raise PlanRefused(f"observed revision {record['id']!r} (schema {record['state_schema_version']}) is not a known revision; refusing")


def _holds(observed):
    """The D-Y structural refusal reasons from the handler's read-only observation (empty = none)."""

    holds = observed.get("component_holds")
    stuck = observed.get("rollback_incomplete")
    error = observed.get("holds_error")
    if not (isinstance(holds, list) and isinstance(stuck, list) and (error is None or isinstance(error, str))):
        raise PlanRefused("component-hold observation refused: the engine cannot tell whether any component holds a claim")
    reasons = []
    if error is not None:
        reasons.append(f"claims and runs could not be enumerated ({error})")
    for hold in holds:
        if not (isinstance(hold, dict) and isinstance(hold.get("component"), str)):
            raise PlanRefused(f"component-hold observation refused: {hold!r}")
        what = "an unreadable claim" if hold.get("unreadable") else f"a claim (run {hold.get('run_id')})"
        reasons.append(f"component {hold['component']} holds {what}")
    for run in stuck:
        if not (isinstance(run, dict) and isinstance(run.get("component"), str)):
            raise PlanRefused(f"rollback-incomplete observation refused: {run!r}")
        reasons.append(f"component {run['component']} has rollback_incomplete run {run.get('run_id')}")
    return reasons


def _staged_state(request, staged_path, expected_sha):
    """``"absent"`` or ``"staged"`` for the candidate at ``staged_path``; wrong bytes or a non-file refuse (never overwritten)."""

    files = (request.get("observed") or {}).get(FILES_HANDLER)
    entries = files.get("entries") if isinstance(files, dict) else None
    if not isinstance(entries, dict):
        raise PlanRefused(f"request carries no {FILES_HANDLER} observation: cannot tell whether the candidate is staged")
    entry = entries.get(staged_path)
    if entry is None or (isinstance(entry, dict) and entry.get("state") == "absent"):
        return "absent"
    if not (isinstance(entry, dict) and entry.get("state") == "file" and isinstance(entry.get("content_b64"), str)):
        raise PlanRefused(f"{staged_path} exists and is not a regular staged file; refusing to overwrite it")
    try:
        actual = hashlib.sha256(base64.b64decode(entry["content_b64"], validate=True)).hexdigest()
    except ValueError:
        actual = None
    if actual != expected_sha:  # never trust the recorded fingerprint alone: the bytes decide
        raise PlanRefused(f"{staged_path} holds bytes that are not the declared unit (sha256 {actual}); refusing to overwrite or cut over")
    return "staged"


def plan_update(request):
    """Converge the engine's own footprint from revision ``source_rev_from`` to ``source_rev_to``.

    NEVER moves a checkout (the engine is not the pantheon-config reconciler): only the two kinds below are planned.
    Typed refusals, all before any mutation or claim: a missing/unknown (including future) revision; a from-revision
    that is not the observed one; a downgrade; unit source bytes that differ from the table; a candidate staged with
    other bytes; a D-Y hold (any component holds a claim or has a rollback_incomplete run); policy manual with the
    scheduled trigger (honor-system: the invocation-context table is the structural backstop for scheduled runs).
    """

    _observed(request)  # validates the base observation (boot id, marker, locks, gates tree)
    observed = request["observed"][HANDLER]
    frm, to = request.get("source_rev_from"), request.get("source_rev_to")
    if not (isinstance(frm, str) and frm and isinstance(to, str) and to):
        raise PlanRefused("update needs both source_rev_from and source_rev_to")
    ids = {row["id"]: index for index, row in enumerate(REVISIONS)}
    for label, rev in (("from", frm), ("to", to)):
        if rev not in ids:
            raise PlanRefused(f"{label} revision {rev!r} is not a known framework revision (known: {', '.join(ids)}); refusing")
    current = _revision_index(observed.get("revision"))
    if ids[to] == current:
        return []  # converged: an identical rerun plans nothing (verify, not mutate)
    if ids[frm] != current:
        raise PlanRefused(f"from revision {frm!r} is not the observed revision {REVISIONS[current]['id']!r}")
    target = REVISIONS[ids[to]]
    if ids[to] < current or target["state_schema_version"] < REVISIONS[current]["state_schema_version"]:
        raise PlanRefused(f"downgrade {REVISIONS[current]['id']!r} -> {to!r} refused")
    try:
        source = (REPO_ROOT / target["unit_source"]).read_bytes()
        text = source.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanRefused(f"unit source {target['unit_source']} unreadable: {exc}") from None
    if hashlib.sha256(source).hexdigest() != target["unit_sha256"]:
        raise PlanRefused(f"unit source {target['unit_source']} does not match the declared sha256 of {to!r}; refusing")
    config = observed.get("config")
    policy = config.get("update_policy", "auto") if isinstance(config, dict) else "auto"  # unconfigured = the contract default
    trigger = (request.get("desired") or {}).get("update_trigger", "operator")
    if trigger not in ("operator", "scheduled"):
        raise PlanRefused(f"update_trigger {trigger!r} is not one of operator, scheduled")
    if policy == "manual" and trigger == "scheduled":
        raise PlanRefused("update_policy manual forbids a scheduled (unattended) update")
    reasons = _holds(observed)
    if reasons:
        raise PlanRefused("update refused (D-Y: no update while any component holds a claim or a rollback is incomplete): " + "; ".join(reasons))
    staged_path = f"{STAGING_ROOT}/{to}/{UNIT_NAME}"
    staged = _staged_state(request, staged_path, target["unit_sha256"])
    provenance = {"planner": HANDLER, "revision": to, "unit_sha256": target["unit_sha256"]}
    if staged == "absent":
        # stage only: a non-root seat write, admitted to a scheduled run (the context table backs it)
        return [{
            "operation_id": f"engine-update-stage-{_sha(staged_path)[:10]}",
            "layer": 0,
            "kind": "atomic-write",
            "target": staged_path,
            "precondition": {"staged": "absent"},
            "desired": {"content": text, "sha256": target["unit_sha256"], "mode": "0644"},
            "inverse": {"restore": "preimage"},
            "privilege": "seat",
            "owner": "germination-engine",
            "provenance": provenance,
            "crash_contract": "write-ahead-inverse-durable",
            "side_effect_free": False,
            "execution_scope": "staged-cutover",
        }]
    if trigger == "scheduled":
        return []  # a scheduled run only stages; the cutover is the operator's
    cutover = _op(
        CONFIG_KIND, 0, REVISION_TARGET,
        {"id": to, "unit_sha256": target["unit_sha256"], "state_schema_version": str(target["state_schema_version"]), "staged_path": staged_path},
        observed.get("revision"), provenance,
    )
    cutover["gate"] = UPDATE_GATE
    cutover["execution_scope"] = "staged-cutover"
    return [cutover]


def _remove_blockers(observed):
    """Why the engine may not be removed yet (empty = nothing blocks), from the handler's read-only observation.

    The engine must be the LAST thing removed. It refuses while any other component could still need it:
      * a claim of another component (readable or not);
      * a rollback_incomplete run that is not fenced by ``superseded_by``, INCLUDING the engine's own (there is
        NO takeover of it: the T-5875 takeover is the executor's, for a component's own gated remove, and this
        planner refuses before the executor ever reaches it);
      * holds_error: a claim or run store that could not be enumerated or read is a hold (fail closed);
      * an orphan run directory of another component (admission died before record.json);
      * a LATEST run (per run-state tuple component/scope/instance; ordered by the store-minted monotonic ULID run_id (the run dir name; ORG-080 §4); never by a record-body field such as created_at (Recovery D15 condition 2026-11-10)) in any state other than a SATISFIED remove: a SATISFIED install, a HALTED run
        and a ROLLED_BACK run all block (ROLLED_BACK deliberately, to stay conservative).
    A component with NO run records does not block (a registered but never-run component). This is the softer
    reading of the tranche-plan "any run record" wording (Orchestrator ruling 2026-11-10, P1 / D10): the literal
    reading could never pass on a real host. The engine's own history and its own claim are not counted.
    """

    holds = observed.get("component_holds")
    stuck = observed.get("rollback_incomplete")
    error = observed.get("holds_error")
    runs = observed.get("other_runs_blocking")
    count = observed.get("other_runs_blocking_count")
    if not (
        isinstance(holds, list) and isinstance(stuck, list) and isinstance(runs, list)
        and (error is None or isinstance(error, str)) and isinstance(count, int) and not isinstance(count, bool)
    ):
        raise PlanRefused("component-hold observation refused: the engine cannot tell whether any component still needs it")
    reasons = _holds(observed)
    for run in runs:
        if not (isinstance(run, dict) and isinstance(run.get("component"), str)):
            raise PlanRefused(f"other-run observation refused: {run!r}")
        reasons.append(
            f"component {run['component']} (scope {run.get('scope')}) latest run is {run.get('state')} {run.get('leg')}, not a SATISFIED remove"
            + (f" (run {run.get('run_id')})" if run.get("run_id") else "")
        )
    if count > len(runs):
        reasons.append(f"{count - len(runs)} more component run tuple(s) are not removed")
    return reasons


def plan_remove(request):
    """Retire the engine's own footprint behind the independent-agent ``decommission`` gate (T-5106 T5).

    Typed refusals (all before any gate, grant, claim or mutation): the postboot marker is stale or unreadable;
    any ``_remove_blockers`` reason (another component's claim, any unfenced rollback_incomplete including the
    engine's own, an unreadable store, an orphan, or another component whose LATEST run is not a SATISFIED
    remove: the softer reading of the tranche-plan "any run record" wording, Orchestrator ruling 2026-11-10, P1 / D10:
    the literal reading could never pass on a real host). "Latest" is per run-state tuple, ordered by the
    store-minted monotonic ULID run_id (the run dir name; ORG-080 §4); never by a record-body field such as
    created_at (Recovery D15 condition 2026-11-10). An absent marker plans nothing (the executor refuses
    postboot-unmet first). Plans no unit op and never touches the engine's run-state subtree (the tombstone)."""

    boot_id, marker, locks, gates = _observed(request)
    observed = request["observed"][HANDLER]
    if marker["state"] == "absent":
        return []
    if marker["state"] != "current":
        raise PlanRefused(f"postboot marker is {marker['state']!r}, not current for this boot; refusing to retire anything")
    reasons = _remove_blockers(observed)
    if reasons:
        raise PlanRefused(
            "remove refused (the engine is removed last: no remove while any component could still need it): " + "; ".join(reasons)
        )
    _locks, _gates, subtrees, config = _configure_observed(request)
    revision = observed.get("revision")
    if revision is not None and not isinstance(revision, dict):
        raise PlanRefused(f"revision record observation refused: {revision!r}")
    provenance = {"planner": HANDLER, "leg": "remove"}
    ops = []
    if revision is not None:
        ops.append(_op(CONFIG_KIND, 0, REVISION_TARGET, {"state": RETIRED}, revision, provenance))
    if config is not None:
        ops.append(_op(CONFIG_KIND, 1, CONFIG_TARGET, {"state": RETIRED}, config, provenance))
    for name in sorted(subtrees):
        desired = {"tree": "subtree", "name": name, "state": RETIRED}
        ops.append(_op(GATES_KIND, 2, GATES_SUBTREE_PREFIX + name, desired, sorted(subtrees[name]), provenance))
    if gates:
        ops.append(_op(GATES_KIND, 3, GATES_TARGET, {"tree": "gates", "state": RETIRED}, True, provenance))
    if locks:
        for cid in sorted(locks["components"]):
            ops.append(_op(LOCKS_KIND, 4, LOCKS_COMPONENT_PREFIX + cid, {"lock": "component", "component": cid, "state": RETIRED}, True, provenance))
        if locks["dir"]:
            ops.append(_op(LOCKS_KIND, 5, LOCKS_DIR_TARGET, {"lock": "dir", "state": RETIRED}, True, provenance))
    # the marker is last and the one honest irreversible step (T-5106 T5 residual E5, see the contract header)
    ops.append(_op(MARKER_KIND, 6, MARKER_TARGET, {"state": RETIRED, "boot_id": boot_id}, {"boot_id": marker.get("boot_id"), "state": "current"}, provenance))
    ops[0]["gate"] = DECOMMISSION_GATE  # one grant binds the plan digest; whichever op is first carries the gate
    return ops
