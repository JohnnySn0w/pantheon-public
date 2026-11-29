"""T-6588: the kino repair leg: redeploy a COMPLETED update's receipt prev SHA (simulation only).

Same isolation as test_kino_update.py: an autouse fixture points the deploy flock and the state
dir at tmp_path and clears the reconcile channel and the autodeploy flag, so nothing here takes
/tmp/kino_pwa_autodeploy.lock or touches production kino. Failures are injected through the
simulated organ's ``faults`` counters.
"""

from __future__ import annotations

import ast
import fcntl
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import kino_pwa_autodeploy as AD
from tools.germinate.engine.tests import helpers as H
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.registry.contract_digest import compute_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = ("kino.yaml", "kino.py", "kino_handlers.py", "kino.invariants.yaml")
CID, SCOPE = "kino", "system"
GATES = frozenset({"kino-adopt", "kino-redeploy"})
A, B, C = "a" * 40, "b" * 40, "c" * 40
UNIT = (
    "[Service]\nWorkingDirectory=/opt/pantheon-pwa\n"
    "ExecStart=/home/claude/.bun/bin/bun run src/daemon/main.ts\nUser=claude\n"
)
REPAIR_KINDS = ["kino.repair-gate", "kino.repair-deploy"]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "deploy.lock"))
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT", "PANTHEON_PWA_AUTODEPLOY_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    directory = repo / "tools" / "germinate" / "components"
    directory.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, directory / name)
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(directory / "kino.yaml"))])
    return repo


def _handler(eng):
    return eng.backend.handler("kino.adopt-attest")


def _state(eng):
    return _handler(eng).dump_state()


def _write(eng, mutate) -> None:
    state = _state(eng)
    mutate(state)
    _handler(eng).load_state(state)
    eng.backend.save()


def _seed_running(state) -> None:
    state["service"].update(active=True, unit_text=UNIT)
    state["deploy"].update(present=True, sha=A, tree=A)
    state["checkout"]["head"] = A
    state["known_shas"] = [A, B, C]
    state["timer_state_sha"] = A
    state["reconcile"].update(authorized_sha=B, consumed=False)


@pytest.fixture
def eng(tmp_path):
    engine = H.engine(tmp_path, _repo(tmp_path))
    _write(engine, _seed_running)
    return engine


def _ops(plan):
    [node] = plan.nodes
    return node.operations


def _faults(eng, **faults):
    _write(eng, lambda s: s["faults"].update(faults))


def _update(eng, revs=(A, B)):
    plan = eng.plan("update", SCOPE, CID, source_revs=revs)
    eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=revs, accept_gates=GATES)


def _completed(eng):
    """A completed update A -> B: the receipt this leg is keyed on."""

    _update(eng)
    assert _state(eng)["deploy"]["sha"] == B


def _plan(eng):
    return eng.plan("repair", SCOPE, CID)


def _repair(eng):
    plan = _plan(eng)
    return plan, eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)


def _run_id(eng):
    return coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def _hold_lock(path):
    fd = open(path, "w")  # noqa: SIM115 -- the test holds another deployer's flock
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


# --- the plan: keyed on the receipt, never on the caller ---------------------------------------


def test_repair_is_declared_and_plans_gate_then_deploy_with_no_advance(eng):
    _completed(eng)
    ops = _ops(_plan(eng))
    assert [o.kind for o in ops] == REPAIR_KINDS
    assert [o.layer for o in ops] == [0, 1] or [o.layer for o in ops] == sorted(o.layer for o in ops)
    assert ops[0].desired["target_sha"] == A and ops[1].desired["target_sha"] == A
    assert ops[1].desired["receipt_new_sha"] == B and ops[1].gate == "kino-redeploy"
    assert ops[1].rollback_on_halt is True and ops[0].gate is None
    assert all(o.privilege == "seat" for o in ops)


def test_the_previous_sha_is_the_receipts_not_the_callers(eng):
    _completed(eng)
    with pytest.raises(EngineRefusal) as info:
        eng.plan("repair", SCOPE, CID, source_revs=(B, C))
    assert info.value.code == "inputs-refused"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("repair", SCOPE, CID, desired={"prev_sha": C})
    assert info.value.code == "inputs-refused"
    assert _ops(_plan(eng))[0].desired["target_sha"] == A


def test_repair_apply_redeploys_prev_and_never_moves_the_checkout(eng):
    _completed(eng)
    before = _state(eng)
    _plan_, [outcome] = _repair(eng)
    assert outcome.state == "SATISFIED"
    state = _state(eng)
    assert state["deploy"] == {"present": True, "sha": A, "tree": A}
    assert state["timer_state_sha"] == A and state["service"]["active"] is True and state["txn"] is None
    assert state["checkout"] == before["checkout"] == {"head": B}  # K3: never moved
    assert state["reconcile"] == before["reconcile"]  # no reconcile receipt consumed: no advance path
    assert state["service"]["restarts"] == before["service"]["restarts"] + 1
    assert state["last_repair"]["rolled_back_to"] == A and state["last_repair"]["receipt_new_sha"] == B
    assert state["last_repair"]["materialized"] == "git archive (checkout untouched)"
    assert state["last_update"]["new_sha"] == B  # the receipt itself is never edited


def test_repair_stage_order_is_the_shared_gated_stages(eng, monkeypatch):
    _completed(eng)
    seen = []
    real = AD.run_gated_stages

    def spy(steps, stages=None, **kw):
        seen.append([s for s, _c in (AD.GATED_STAGES if stages is None else stages)])
        return real(steps, stages=stages, **kw)

    monkeypatch.setattr(AD, "run_gated_stages", spy)
    _repair(eng)
    assert seen == [["build", "smoke"], ["rsync", "restart", "verify_active"]]
    assert [s for s, _c in AD.GATED_STAGES] == ["build", "smoke", "rsync", "restart", "verify_active"]
    # T-6587 PR-2 factored the rsync command into the pure ``rsync_argv`` builder (the timer and the live leg share it);
    # the no-``--delete`` property is pinned on the argv itself rather than by scanning the old inline source.
    assert AD.rsync_argv()[-1].startswith("rsync -a ") and "--delete" not in AD.rsync_argv()[-1]


def test_the_leg_ignores_the_autodeploy_flag(eng, monkeypatch):
    _completed(eng)
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_ENABLED", "0")
    _plan_, [outcome] = _repair(eng)
    assert outcome.state == "SATISFIED"


# --- refusals --------------------------------------------------------------------------------


def test_no_receipt_refuses(eng):
    with pytest.raises(EngineRefusal, match="no completed kino update receipt") as info:
        _plan(eng)
    assert info.value.code == "plan-refused"


def test_a_halted_or_rolled_back_update_leaves_no_receipt(eng):
    _faults(eng, restart=1)
    plan = eng.plan("update", SCOPE, CID, source_revs=(A, B))
    with pytest.raises(EngineRefusal):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    with pytest.raises(EngineRefusal, match="no completed kino update receipt"):
        _plan(eng)


def test_an_unreversed_transaction_is_not_completed(eng):
    _completed(eng)
    _write(eng, lambda s: s.__setitem__("txn", {"op": "x", "prev": B, "new": C}))
    with pytest.raises(EngineRefusal, match="not completed.*in flight"):
        _plan(eng)


@pytest.mark.parametrize("bad", [None, "", "abc", "B" * 40, "g" * 40, "a" * 39])
def test_a_missing_or_invalid_prev_sha_refuses(eng, bad):
    _completed(eng)
    _write(eng, lambda s: s["last_update"].__setitem__("prev_sha", bad))
    with pytest.raises(EngineRefusal, match="40-hex"):
        _plan(eng)


def test_a_wrong_receipt_schema_refuses(eng):
    _completed(eng)
    _write(eng, lambda s: s["last_update"].__setitem__("receipt_schema", "other/v9"))
    with pytest.raises(EngineRefusal, match="no completed kino update receipt"):
        _plan(eng)


def test_prev_equal_to_new_refuses(eng):
    _completed(eng)
    _write(eng, lambda s: (s["last_update"].__setitem__("prev_sha", B), s["txn"].__setitem__("prev", B)))
    with pytest.raises(EngineRefusal, match="prev_sha equals new_sha"):
        _plan(eng)


def test_prev_not_among_the_fetched_revisions_refuses(eng):
    _completed(eng)
    _write(eng, lambda s: s["known_shas"].remove(A))
    with pytest.raises(EngineRefusal, match="cannot be archived"):
        _plan(eng)


def test_a_deployment_that_moved_on_refuses(eng):
    _completed(eng)
    _write(eng, lambda s: s["deploy"].update(sha=C, tree=C))
    with pytest.raises(EngineRefusal, match="is not the receipt's new_sha"):
        _plan(eng)


def test_a_repeat_repair_of_the_same_receipt_refuses(eng):
    _completed(eng)
    _repair(eng)
    with pytest.raises(EngineRefusal, match="already at the receipt's prev_sha"):
        _plan(eng)


def test_update_repair_update_repair_is_legal(eng):
    _completed(eng)
    _repair(eng)
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _update(eng, (A, C))  # a different sha: clears the hold
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _repair(eng)
    assert _state(eng)["deploy"]["sha"] == A and _state(eng)["last_repair"]["receipt_new_sha"] == C


def test_held_flock_refuses_plan_and_touches_nothing(eng, tmp_path):
    _completed(eng)
    fd = _hold_lock(tmp_path / "deploy.lock")
    try:
        before = _state(eng)
        with pytest.raises(EngineRefusal, match="deploy lock .* is held by another deployer"):
            _plan(eng)
        assert _state(eng) == before
    finally:
        fd.close()


def test_apply_refuses_a_lock_taken_after_the_plan(eng, tmp_path):
    _completed(eng)
    plan = _plan(eng)
    fd = _hold_lock(tmp_path / "deploy.lock")
    try:
        with pytest.raises(EngineRefusal):
            eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    finally:
        fd.close()
    assert _state(eng)["deploy"]["sha"] == B and _state(eng)["rollback_hold"] is None


@pytest.mark.parametrize("index", [0, 1])
def test_every_repair_op_preflight_refuses_a_held_lock(eng, tmp_path, index):
    _completed(eng)
    op = _ops(_plan(eng))[index]
    fd = _hold_lock(tmp_path / "deploy.lock")
    try:
        result = _handler(eng).preflight(op.to_install_operation() if hasattr(op, "to_install_operation") else op)
        assert not result.ok and "held" in result.detail
    finally:
        fd.close()


@pytest.mark.parametrize("edit,named", [
    (lambda s: s["deploy"].update(present=False), "deployment copy /opt/pantheon-pwa is absent"),
    (lambda s: s["service"].update(unit_text="[Service]\nWorkingDirectory=/elsewhere\nExecStart=x\nUser=y\n"), "WorkingDirectory"),
])
def test_structural_unhealth_refuses_and_names_the_invariant(eng, edit, named):
    _completed(eng)
    _write(eng, edit)
    with pytest.raises(EngineRefusal, match="structural") as info:
        _plan(eng)
    assert named.split()[0] in str(info.value) or "KI" in str(info.value)


def test_a_down_service_does_not_refuse_the_repair(eng):
    """Differs from the update leg on purpose: repairing a bad update is for a state that may be down."""

    _completed(eng)
    _write(eng, lambda s: s["service"].update(active=False))
    _plan_, [outcome] = _repair(eng)
    assert outcome.state == "SATISFIED" and _state(eng)["service"]["active"] is True


# --- the gate: archive, dependency install, build, smoke ---------------------------------------


@pytest.mark.parametrize("fault", ["archive", "deps_install", "repair_build", "repair_smoke"])
def test_a_gate_failure_halts_before_the_deploy_op_and_leaves_kino_untouched(eng, fault):
    _completed(eng)
    before = _state(eng)
    _faults(eng, **{fault: 1})
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at repair-gate"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    state = _state(eng)
    assert state["deploy"] == before["deploy"] and state["service"]["restarts"] == before["service"]["restarts"]
    assert state["timer_state_sha"] == B and state["rollback_hold"] is None and state["checkout"] == {"head": B}


def test_dependency_install_failure_stops_before_build(eng):
    _completed(eng)
    _faults(eng, deps_install=1, repair_build=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at repair-gate.*dependency install"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    assert _state(eng)["faults"]["repair_build"] == 1  # the build never ran


# --- a deploy-phase failure restores the pre-repair deployment ----------------------------------


@pytest.mark.parametrize("fault", ["rsync", "restart", "is_active"])
def test_a_deploy_phase_failure_restores_the_pre_repair_deployment(eng, fault):
    _completed(eng)
    _faults(eng, **{fault: 1})
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at repair-deploy.*rollback_on_halt: ROLLED_BACK"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    state = _state(eng)
    assert state["deploy"] == {"present": True, "sha": B, "tree": B} and state["timer_state_sha"] == B
    assert state["txn"] is None and state["service"]["active"] is True and state["checkout"] == {"head": B}
    assert state["rollback_hold"] is None  # nothing was rolled back, so the hold this repair wrote is withdrawn
    assert state["last_repair"] is None


# --- the rolled-back-from hold (T-6587 PR-1 parity) ------------------------------------------


def test_the_repair_writes_the_hold_the_update_rollback_writes(eng):
    _completed(eng)
    _repair(eng)
    assert _state(eng)["rollback_hold"] == {"from": B, "to": A}
    assert _handler(eng).observe("kino", SCOPE)["rollback_hold"] == {"from": B, "to": A}


def test_the_hold_is_written_before_the_repair_rsync(eng):
    _completed(eng)
    _faults(eng, rsync=2)  # the repair's rsync trips, then the restore's rsync trips
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    assert _state(eng)["rollback_hold"] == {"from": B, "to": A}  # write-ahead: durable before the failed rsync


def test_after_a_repair_the_timer_holds_on_the_receipts_new_sha(eng, tmp_path):
    _completed(eng)
    _repair(eng)
    hold = _state(eng)["rollback_hold"]
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "kino_pwa_autodeploy_last_sha.txt").write_text(A + "\n")
    (state_dir / "kino_pwa_autodeploy_rolled_back_from.txt").write_text(AD.format_rollback_hold(hold["from"], hold["to"], 1))
    os.environ["PANTHEON_PWA_AUTODEPLOY_ENABLED"] = "1"
    try:
        with patch.object(AD, "fetch_origin_sha", return_value=(True, B)), patch.object(AD, "_deploy") as deploy:
            assert AD.main([]) == AD.EXIT_OK
            deploy.assert_not_called()  # origin still at receipt.new_sha: held, not re-deployed
        AD.main._lock_fd.close()
        with patch.object(AD, "fetch_origin_sha", return_value=(True, C)), patch.object(AD, "_deploy", return_value=0) as deploy:
            assert AD.main([]) == AD.EXIT_OK
            deploy.assert_called_once()
    finally:
        os.environ.pop("PANTHEON_PWA_AUTODEPLOY_ENABLED", None)
        AD.main._lock_fd.close()
        del AD.main._lock_fd


def test_a_forward_update_to_another_sha_clears_the_repair_hold(eng):
    _completed(eng)
    _repair(eng)
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _update(eng, (A, C))
    state = _state(eng)
    assert state["rollback_hold"] is None and state["deploy"]["sha"] == C and state["timer_state_sha"] == C


def test_the_update_leg_still_refuses_to_redeploy_the_repaired_from_sha(eng):
    _completed(eng)
    _repair(eng)
    with pytest.raises(EngineRefusal, match="rolled-back-from hold"):
        eng.plan("update", SCOPE, CID, source_revs=(A, B))


# --- registration ----------------------------------------------------------------------------


def test_the_repair_kinds_are_seat_privilege_in_the_kino_class(eng):
    for kind in REPAIR_KINDS:
        entry = eng.backend.op_registry.get(kind)
        assert (entry.capability_class, entry.privilege, entry.read_only) == ("kino.organ", "seat", False)


# --- B1: a repair never loses or replaces another rollback's hold -------------------------------


def _set_hold(eng, hold):
    _write(eng, lambda s: s.__setitem__("rollback_hold", hold))


def test_a_pre_existing_hold_for_another_sha_refuses_the_plan_in_plain_words(eng):
    _completed(eng)
    _set_hold(eng, {"from": C, "to": B})
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    text = str(info.value)
    assert "hold for another revision is in force" in text and "one slot" in text and "resolve that hold first" in text
    assert "re-arms the timer" in text
    assert _state(eng)["rollback_hold"] == {"from": C, "to": B}


@pytest.mark.parametrize("marker", [{"invalid": "not the exact one-line form"}, {"from": B}, {"to": A}, {}])
def test_a_malformed_marker_refuses_the_plan(eng, marker):
    _completed(eng)
    _set_hold(eng, marker)
    with pytest.raises(EngineRefusal, match="hold for another revision is in force"):
        _plan(eng)


def test_a_hold_that_appears_after_the_plan_refuses_at_preflight(eng):
    _completed(eng)
    ops = _ops(_plan(eng))
    _set_hold(eng, {"from": C, "to": B})
    for op in ops:
        result = _handler(eng).preflight(op.to_install_operation())
        assert not result.ok and "hold for another revision is in force" in result.detail
    assert _state(eng)["deploy"]["sha"] == B and _state(eng)["rollback_hold"] == {"from": C, "to": B}


def test_an_identical_existing_hold_survives_a_halted_repair_unchanged(eng):
    _completed(eng)
    mine = {"from": B, "to": A}
    _set_hold(eng, mine)
    _faults(eng, restart=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="rollback_on_halt: ROLLED_BACK"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    assert _state(eng)["rollback_hold"] == mine


def test_a_halted_repair_restores_an_absent_hold_to_absent(eng):
    _completed(eng)
    assert _state(eng)["rollback_hold"] is None
    _faults(eng, restart=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="ROLLED_BACK"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    assert _state(eng)["rollback_hold"] is None


def test_the_reviewers_sequence_keeps_the_other_rollbacks_hold_intact(eng):
    """A->B completes; B->C halts and rolls back (hold {C,B}); a repair then refuses and the hold is still {C,B}."""

    _completed(eng)
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _faults(eng, restart=1)
    plan = eng.plan("update", SCOPE, CID, source_revs=(B, C))
    with pytest.raises(EngineRefusal):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(B, C), accept_gates=GATES)
    state = _state(eng)
    assert state["deploy"]["sha"] == B and state["rollback_hold"] == {"from": C, "to": B}
    with pytest.raises(EngineRefusal, match="hold for another revision is in force"):
        _plan(eng)
    assert _state(eng)["rollback_hold"] == {"from": C, "to": B}


def test_the_repair_txn_snapshots_the_pre_repair_hold_write_ahead(eng):
    _completed(eng)
    mine = {"from": B, "to": A}
    _set_hold(eng, mine)
    _faults(eng, rsync=2)  # the repair's rsync and the restore's rsync both trip: rollback-incomplete, txn kept
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    assert _state(eng)["txn"]["hold_before"] == mine


# --- S2 / S3 / N5 ----------------------------------------------------------------------------


def test_the_no_receipt_text_claims_nothing_false(eng):
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    assert "receipt is recorded" in str(info.value) and "leaves none" not in str(info.value)


def test_a_partially_deployed_tree_is_not_a_completed_update(eng):
    """Component-side hardening: the deployed tree must be the receipt's new SHA too (a half-rsynced deploy fails this)."""

    _completed(eng)
    _write(eng, lambda s: s["deploy"].update(tree=C))
    with pytest.raises(EngineRefusal, match="deployed tree"):
        _plan(eng)


def test_a_rollback_incomplete_run_that_looks_completed_is_stopped_by_the_engine_claim(eng):
    """The component check is necessary but not sufficient: a ROLLBACK_INCOMPLETE post-apply halt can leave
    state identical to a completed update. Only the engine's claim-held refusal blocks it; this pins that."""

    _completed(eng)
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _faults(eng, restart=1, rollback_smoke=1)
    plan = eng.plan("update", SCOPE, CID, source_revs=(B, C))
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(B, C), accept_gates=GATES)
    # make the component-visible state look exactly like the completed A->B update
    _write(eng, lambda s: (
        s["deploy"].update(sha=B, tree=B), s.__setitem__("txn", {"op": "x", "prev": A, "new": B}),
        s.__setitem__("rollback_hold", None), s["service"].update(active=True),
    ))
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    assert info.value.code == "claim-held"


def test_the_verify_message_names_which_revision_is_which(eng):
    _completed(eng)
    plan = _plan(eng)
    ops = _ops(plan)
    eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    detail = _handler(eng).verify_operation(ops[1].to_install_operation()).detail
    assert f"{A} (the receipt's previous revision)" in detail and f"{B} (the receipt's new revision)" in detail


# --- re-review items: in-flock hold re-check, per-branch instruction, message text --------------


def test_a_foreign_hold_written_between_preflight_and_apply_halts_the_deploy_untouched(eng, monkeypatch):
    """A deployer that runs wholly in the gap between the preflight's lock probe and the apply's lock take
    writes a foreign hold; the repair deploy re-checks INSIDE the flock and halts before mutating anything."""

    _completed(eng)
    foreign = {"from": C, "to": B}
    handler = _handler(eng)
    restarts_before, txn_before = _state(eng)["service"]["restarts"], _state(eng)["txn"]  # the completed update's own txn
    original = handler._repair_apply

    def apply(op):
        if op.kind == "kino.repair-deploy":
            handler.state["rollback_hold"] = dict(foreign)  # the gap deployer's write, after the preflight passed
        return original(op)

    monkeypatch.setattr(handler, "_repair_apply", apply)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at repair-deploy.*hold for another revision is in force"):
        eng.apply("repair", SCOPE, CID, plan_digest=plan.digest, accept_gates=GATES)
    state = _state(eng)
    assert state["rollback_hold"] == foreign  # intact: not replaced, not cleared
    assert state["deploy"] == {"present": True, "sha": B, "tree": B} and state["timer_state_sha"] == B
    assert state["txn"] == txn_before and "hold_before" not in state["txn"] and state["last_repair"] is None  # no repair txn or hold was written
    assert state["service"]["restarts"] == restarts_before  # nothing restarted by the refused repair

@pytest.mark.parametrize("marker,must,must_not", [
    ({"invalid": "bad"}, ["inspect", "by hand", "kino_pwa_autodeploy_rolled_back_from"], ["--clear-hold --confirm"]),
    ({"from": C, "to": B}, ["--clear-hold --confirm <sha>", "not routine", "re-arms the timer"], ["by hand"]),
])
def test_each_hold_branch_gives_its_own_true_instruction(eng, marker, must, must_not):
    _completed(eng)
    _set_hold(eng, marker)
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    text = str(info.value)
    assert all(m in text for m in must) and not any(m in text for m in must_not)


def test_the_preflight_message_never_points_at_clear_hold(eng):
    _completed(eng)
    ops = _ops(_plan(eng))
    _set_hold(eng, {"invalid": "bad"})
    result = _handler(eng).preflight(ops[1].to_install_operation())
    assert not result.ok and "--clear-hold" not in result.detail


def test_the_no_receipt_message_does_not_repeat_itself(eng):
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    assert str(info.value).count("no receipt is recorded") + str(info.value).count("receipt is recorded") == 1


def test_the_repair_code_adds_no_subprocess_sudo_or_flag_read():
    for name in ("kino.py", "kino_handlers.py"):
        text = (COMPONENTS / name).read_text(encoding="utf-8")
        tree = ast.parse(text)
        imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert "subprocess" not in imports and "AUTODEPLOY_ENABLED" not in text and "git pull" not in text, name
