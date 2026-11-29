"""kino component planner (ORG-080 §2; T-5966, Recovery D15 ruling K1-K7).

The planner reads only the executor-side observation
(``request["observed"]["kino-organ"]``); it runs no tool, git or filesystem call
(the planner guard refuses subprocess), so the deploy lock, the reconcile
authorization and the organ's health arrive as observed facts.

* ``plan_install`` / ``plan_configure`` (K5): observe-and-attest ONLY. A healthy,
  already-running kino (service active, deploy dir present, unit readable) gets
  one ``kino.adopt-attest`` op whose ``desired`` is the observed evidence. The
  engine never provisions kino (the repair leg below redeploys a receipt's previous revision, which
  is not provisioning), and an unhealthy organ is refused (never
  attested, never re-attested).
* ``plan_update`` (K1-K3, K7): ``kino.update-advance`` (checkout moves only through
  the T-3936 reconcile channel, exact SHA, no pull fallback),
  ``kino.update-gate`` (build + smoke at the checkout) and ``kino.update-deploy``
  (rsync without --delete, restart, is-active; opts into ``rollback_on_halt``).
  Splitting gate from deploy makes the smoke gate structural: a failed gate halts
  the run before the deploy op executes. The planner refuses when the deploy lock
  is held (K2), when no reconcile authorization exists or it is for another SHA
  (K3), or when the organ is unhealthy. The autodeploy timer's enable flag is the
  operator's and governs the timer only; this leg never reads it (K7). It also refuses
  when ``--to-rev`` is the observed rolled-back-from hold (T-6587): a rollback leaves the
  checkout at the bad revision and the timer holds on it, so the typed leg may not redeploy it.
* ``plan_repair`` (T-6588): an operator-invoked leg that redeploys the previous revision of a
  COMPLETED update (a SATISFIED run is final to the engine, so ``engine.rollback`` cannot undo
  it). The previous SHA is read from the update receipt in the observation, never from the
  caller. Two ops: ``kino.repair-gate`` (read-only archive rebuild of the previous SHA, dependency
  install, build, smoke) then ``kino.repair-deploy`` (rsync without --delete, restart, is-active,
  with the rolled-back-from hold written first). The checkout is never advanced or rewound and
  the reconcile channel is not used. It takes the shared deploy flock like every deployer (K2).
  DIFFERS FROM THE UPDATE LEG ON HEALTH: update refuses any failed finding because it never
  repairs kino; repair exists to undo a bad update, which can leave the service down
  (KI1), so it tolerates KI1 (and the degraded KI4/KI5) and refuses only the structural
  failures KI2 (deploy copy absent) and KI3 (unit config), which a redeploy cannot be trusted to fix.
* ``plan_remove`` (K4): a typed refusal. Retiring kino needs a ``systemctl
  disable`` token, which is a new sudo surface; the KINO_SVC alias has none.
"""

from __future__ import annotations

HANDLER = "kino-organ"
ATTEST_TARGET = "attestation:kino"
OWNER = "agent-recovery"
EVIDENCE_KEYS = ("service", "deploy_dir", "unit_sha256", "working_directory", "exec_start", "user", "environment_sha256")
CONFIG_KEYS = ("unit_sha256", "working_directory", "exec_start", "user", "environment_sha256")
RECEIPT_SCHEMA = "kino-update-receipt/v1"
_HEX = frozenset("0123456789abcdef")


class PlanRefused(RuntimeError):
    """The observed kino organ cannot be planned for."""


def _observed(request):
    observed = (request.get("observed") or {}).get(HANDLER)
    if not isinstance(observed, dict) or "evidence" not in observed:
        raise PlanRefused(f"request carries no {HANDLER} observation")
    return observed


def _require_healthy(obs, what):
    problems = obs.get("problems") or []
    if problems:
        raise PlanRefused(
            f"kino is unhealthy ({'; '.join(problems)}); {what} refuses: the engine never provisions or repairs kino "
            "(observe-and-attest only), so an unhealthy organ is never attested or updated; converge it by hand first"
        )


def _op(op_id, layer, kind, target, precondition, desired, inverse, provenance, gate=None, rollback_on_halt=False):
    op = {
        "operation_id": op_id[:64],
        "layer": layer,
        "kind": kind,
        "target": target,
        "precondition": precondition,
        "desired": desired,
        "inverse": inverse,
        "privilege": "seat",
        "owner": OWNER,
        "provenance": dict(provenance, planner="tools.kino_pwa_autodeploy stage order (wrapped, unchanged)"),
        "crash_contract": "write-ahead-inverse-durable",
        "side_effect_free": False,
    }
    if gate is not None:
        op["gate"] = gate
    if rollback_on_halt:
        op["rollback_on_halt"] = True
    return op


def _attest_op(obs, *, leg):
    prior = obs.get("attestation")
    evidence = {k: obs["evidence"][k] for k in EVIDENCE_KEYS}
    marker = {"attested_unit_sha256": (prior or {}).get("unit_sha256", "none")}
    return _op(
        "adopt-attest-kino", 1, "kino.adopt-attest", ATTEST_TARGET, marker, evidence, marker,
        {"basis": "observed-legacy", "re_attest": "true" if prior else "false", "leg": leg}, gate="kino-adopt",
    )


def _drifted(obs, keys):
    prior = obs.get("attestation") or {}
    return [k for k in keys if prior.get(k) != obs["evidence"].get(k)]


def plan_install(request):
    obs = _observed(request)
    _require_healthy(obs, "install")
    if obs.get("attestation") is None or _drifted(obs, EVIDENCE_KEYS):
        return [_attest_op(obs, leg="install")]
    return []


def plan_configure(request):
    obs = _observed(request)
    _require_healthy(obs, "configure")
    if obs.get("attestation") is None:
        raise PlanRefused("kino has no attestation: install (attest) first; configure re-attests config-key drift only")
    if _drifted(obs, CONFIG_KEYS):
        return [_attest_op(obs, leg="configure")]
    return []


def _is_sha(value):
    return isinstance(value, str) and len(value) == 40 and set(value) <= _HEX


def plan_update(request):
    from_rev, to_rev = request.get("source_rev_from"), request.get("source_rev_to")
    if not from_rev or not to_rev:
        raise PlanRefused("the update leg needs --from-rev and --to-rev")
    if not (_is_sha(from_rev) and _is_sha(to_rev)):
        raise PlanRefused("the update revisions must be full 40-hex SHAs (exact-SHA authority, K3)")
    obs = _observed(request)
    _require_healthy(obs, "update")
    deployed = (obs.get("deploy") or {}).get("sha")
    if from_rev != deployed:
        raise PlanRefused(f"--from-rev {from_rev} is not the deployed SHA ({deployed}); re-plan from the observed revision")
    if from_rev == to_rev:
        return []
    hold = obs.get("rollback_hold") or {}
    if hold.get("from") == to_rev:
        raise PlanRefused(
            f"--to-rev {to_rev} is the rolled-back-from hold (a rollback from it to {hold.get('to')} is in force); "
            "the autodeploy timer is holding on it too. Update to a newer revision, or have the operator release the "
            "hold deliberately (kino_pwa_autodeploy --clear-hold --confirm <sha>) first"
        )
    lock = obs.get("lock") or {}
    if lock.get("held"):
        raise PlanRefused(
            f"the deploy lock {lock.get('lockfile')} is held by another deployer (the autodeploy timer or a typed leg); "
            "one deployer at a time (K2); retry when it is released"
        )
    authorized = (obs.get("reconcile") or {}).get("authorized_sha")
    if not authorized:
        raise PlanRefused(
            "no supervisor reconcile authorization (T-3936) is present; the leg advances the checkout only through the "
            "reconcile channel, with no legacy pull fallback (K3)"
        )
    if authorized != to_rev:
        raise PlanRefused(f"the reconcile authorization is for {authorized}, not --to-rev {to_rev}; exact-SHA authority (K3)")
    if (obs.get("reconcile") or {}).get("consumed"):
        raise PlanRefused("the one-shot reconcile receipt for this authorization is already consumed; a fresh supervisor authorization is required (K3)")
    if to_rev not in (obs.get("known_shas") or []):
        raise PlanRefused(f"--to-rev {to_rev} is not among the fetched revisions of the kino checkout")
    head = (obs.get("checkout") or {}).get("head")
    short = to_rev[:12]
    provenance = {"from_rev": from_rev, "to_rev": to_rev}
    advance = _op(
        f"update-advance-{short}", 0, "kino.update-advance", "checkout:pantheon-pwa",
        {"checkout_head": str(head)},
        {"target_sha": to_rev, "via": "repo_reconciler ff-advance", "authorized_sha": authorized},
        {"checkout_head": str(head), "rewind": "never (K3): the checkout is not rewound; rollback rebuilds the previous SHA from a read-only archive"},
        provenance,
    )
    gate = _op(
        f"update-gate-{short}", 1, "kino.update-gate", "build:pantheon-pwa",
        {"deployed_sha": from_rev}, {"target_sha": to_rev, "stages": "build,smoke"},
        {"build": "discarded: the deployment copy is not touched by this op"},
        provenance,
    )
    deploy = _op(
        f"update-deploy-{short}", 2, "kino.update-deploy", "deploy:pantheon-pwa",
        {"deployed_sha": from_rev},
        {
            "receipt_schema": RECEIPT_SCHEMA, "prev_sha": from_rev, "new_sha": to_rev,
            "advance_via": "repo_reconciler ff-advance", "authorized_sha": authorized,
            "gate": "smoke:build", "rsync": "no --delete",
        },
        {"deployed_sha": from_rev, "rollback": "rebuild prev_sha from a read-only archive through the same smoke gate; the checkout is never rewound"},
        provenance, gate="kino-redeploy", rollback_on_halt=True,
    )
    return [advance, gate, deploy]


STRUCTURAL_INVARIANTS = ("KI2-deploy-dir-present", "KI3-unit-config")


def repair_hold_ok(hold, expected):
    """The rolled-back-from marker has ONE slot: a repair may proceed only over no hold or exactly the one it would write."""

    return hold is None or hold == expected


def repair_hold_refusal(hold):
    well_formed = isinstance(hold, dict) and "from" in hold and "to" in hold and "invalid" not in hold
    head = (
        "kino repair refuses: a hold for another revision is in force "
        f"({hold['from']} -> {hold['to']})" if well_formed else
        "kino repair refuses: a hold for another revision is in force (the marker is invalid)"
    )
    body = (
        ". The rolled-back-from marker has one slot, so a repair would overwrite that hold, or lose it if the repair "
        "halts, and the autodeploy timer could then redeploy the held revision. The operator must resolve that hold first. "
    )
    if well_formed:
        tail = "Releasing it (kino_pwa_autodeploy --clear-hold --confirm <sha>) is not routine: it re-arms the timer for the held sha"
    else:  # --clear-hold refuses a malformed marker (tools/kino_pwa_autodeploy.py clear_hold), so it is not offered here
        tail = (
            "The timer's --clear-hold refuses a malformed marker; inspect the marker file "
            "(kino_pwa_autodeploy_rolled_back_from.txt in the timer's state directory) and remove it by hand only once you know "
            "which revision it was holding, because removing it re-arms the timer for that sha"
        )
    return head + body + tail


def _repair_receipt(obs):
    """The completed update's receipt, validated; (prev, new). Raises PlanRefused on anything short of a clean one."""

    receipt = obs.get("last_update")
    if not isinstance(receipt, dict) or receipt.get("receipt_schema") != RECEIPT_SCHEMA:
        raise PlanRefused("kino repair refuses: no completed kino update receipt is recorded (nothing to repair)")
    prev, new = receipt.get("prev_sha"), receipt.get("new_sha")
    if not (_is_sha(prev) and _is_sha(new)):
        raise PlanRefused("kino repair refuses: the receipt's prev_sha and new_sha must be full 40-hex SHAs (exact-SHA authority)")
    txn = obs.get("txn")
    # NECESSARY BUT NOT SUFFICIENT. The simulated organ leaves the completed update's own transaction record
    # (prev, new) in place, so a different one is a deploy in flight or unreversed. But a ROLLBACK_INCOMPLETE
    # run after a post-apply halt can leave component state that looks identical to a completed update, and
    # the observation carries no run state to tell them apart. This component does not and cannot close that
    # gap: it relies on the ENGINE's claim-held refusal (a ROLLBACK_INCOMPLETE run holds the component's claim
    # and only a remove carrying a decommission gate is admitted; executor.py, the takeover_candidates check),
    # which test_kino_repair.py pins for exactly that state. No engine change is made here.
    if txn and (txn.get("prev"), txn.get("new")) != (prev, new):
        raise PlanRefused("kino repair refuses: the last update is not completed (another deploy transaction is in flight or unreversed); finish or roll back that run first")
    if prev == new:
        raise PlanRefused("kino repair refuses: the receipt's prev_sha equals new_sha; there is nothing to go back to")
    return prev, new


def plan_repair(request):
    obs = _observed(request)
    structural = [i for i in obs.get("failed_invariants") or [] if i in STRUCTURAL_INVARIANTS]
    if structural:  # NOT _require_healthy: a down service (KI1) is the case this leg exists for
        raise PlanRefused(
            f"kino repair refuses a structurally unhealthy organ ({', '.join(structural)}: {'; '.join(obs.get('problems') or [])}); "
            "a redeploy does not fix the deploy copy or the unit config, so converge those by hand first"
        )
    prev, new = _repair_receipt(obs)
    deployed = (obs.get("deploy") or {}).get("sha")
    if deployed == prev:
        raise PlanRefused(f"kino repair refuses: the deployment is already at the receipt's prev_sha {prev} (this receipt was repaired, or the update never took)")
    if deployed != new:
        raise PlanRefused(f"kino repair refuses: the deployed SHA {deployed} is not the receipt's new_sha {new}; the receipt is superseded, re-plan from the observed revision")
    tree = (obs.get("deploy") or {}).get("tree")
    if tree != new:  # a half-copied deployment (sha recorded, tree not) is not a completed update
        raise PlanRefused(f"kino repair refuses: the deployed tree {tree} is not the receipt's new_sha {new}; the last update is not completed")
    if prev not in (obs.get("known_shas") or []):
        raise PlanRefused(f"kino repair refuses: the receipt's prev_sha {prev} is not among the fetched revisions and cannot be archived")
    expected_hold = {"from": new, "to": prev}
    if not repair_hold_ok(obs.get("rollback_hold"), expected_hold):
        raise PlanRefused(repair_hold_refusal(obs.get("rollback_hold")))
    lock = obs.get("lock") or {}
    if lock.get("held"):
        raise PlanRefused(
            f"the deploy lock {lock.get('lockfile')} is held by another deployer (the autodeploy timer or a typed leg); "
            "one deployer at a time (K2); retry when it is released"
        )
    short = prev[:12]
    provenance = {"receipt_prev_sha": prev, "receipt_new_sha": new}
    gate = _op(
        f"repair-gate-{short}", 0, "kino.repair-gate", "archive:pantheon-pwa",
        {"deployed_sha": new},
        {"target_sha": prev, "from_sha": new, "stages": "archive,deps,build,smoke"},
        {"archive": "discarded: the deployment copy and the checkout are not touched by this op"},
        provenance,
    )
    deploy = _op(
        f"repair-deploy-{short}", 1, "kino.repair-deploy", "deploy:pantheon-pwa",
        {"deployed_sha": new},
        {
            "receipt_schema": RECEIPT_SCHEMA, "receipt_prev_sha": prev, "receipt_new_sha": new, "target_sha": prev,
            "materialized": "git archive (checkout untouched)", "gate": "smoke:build", "rsync": "no --delete",
            "hold": f"rolled-back-from={new}",
        },
        {"deployed_sha": new, "rollback": "restore the pre-repair revision from a read-only archive through the same smoke gate; the rolled-back-from hold is restored to exactly its pre-repair state"},
        provenance, gate="kino-redeploy", rollback_on_halt=True,
    )
    return [gate, deploy]


def plan_remove(request):
    raise PlanRefused(
        "kino remove is refused: retiring the kino unit needs a systemctl disable token (a stop alone leaves it enabled "
        "across reboot), which is a new sudo surface. The KINO_SVC alias lists restart, start, stop, reload, status, "
        "is-active, daemon-reload and journalctl but no disable (notes/2026-06-03-bringup-substrate-ground-truth.md:93-99; "
        "a 2026-06-03 snapshot, the live sudoers file was not read), and tools/sudoers.d/ carries no kino file. "
        "Adding a disable token is a separate privilege decision; it stays a registry gap (K4)"
    )
