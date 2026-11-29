"""T-6565: forward root-half un-retire for one managed seat (dark).

The configure desired state ``seat_scope=seat-<account>`` restores only the
manifest-bound account lock and linger subjects retired by T-5873.  It never
creates an account and never broadens ordinary configure.
"""

from __future__ import annotations

import copy

import pytest

from tools.germinate.components.tests import test_harness_manager_root as TR
from tools.germinate.components.tests import test_host_substrate_component as HS
from tools.germinate.components.tests import test_host_substrate_seat_retire as RETIRE
from tools.germinate.engine.backend import SimulatedKill
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.admission import coordinator


CID = "host-substrate"
SEAT = "seat-newseat"
GATE = "substrate-unretire"


def _engine(tmp_path, *, subjects=None, active=False, doc=None):
    doc = copy.deepcopy(doc if doc is not None else RETIRE._doc())
    repo = TR._seat_repo(tmp_path, doc)
    eng = TR._seat_engine(tmp_path, repo)
    current = HS._converged() | TR.ROOT | TR._existing("newseat", 3500)
    current["linger:newseat"] = None
    current["passwd:newseat"] = {
        "uid": 3500, "gid": 3500, "home": "/home/newseat", "shell": "/bin/bash", "locked": True,
    }
    current["active:newseat"] = active
    HS._seed(eng, current if subjects is None else subjects)
    return eng


def _plan(eng):
    return eng.plan("configure", "system", CID, desired={"seat_scope": SEAT})


def test_unretire_plans_exactly_unlock_then_forward_canonical_linger_enable(tmp_path):
    ops = _plan(_engine(tmp_path)).nodes[0].operations
    assert [(op.kind, op.target) for op in ops] == [
        ("account.ensure", "passwd:newseat"),
        ("linger.enable", "linger:newseat"),
    ]
    assert all(op.gate == GATE and op.privilege == "root" for op in ops)
    assert all(op.provenance["root_half_mode"] == "unretire" for op in ops)
    assert [dict(op.desired) for op in ops] == [{"account": "newseat"}, {"account": "newseat"}]


def test_linger_off_before_retire_is_still_enabled_as_the_fragment_desired_state(tmp_path):
    """Recovery C3: this is forward-canonical, not a claim about historical pre-state."""

    eng = _engine(tmp_path)
    ops = _plan(eng).nodes[0].operations
    assert ops[-1].kind == "linger.enable" and ops[-1].target == "linger:newseat"


def test_missing_account_refuses_instead_of_turning_account_ensure_into_create(tmp_path):
    eng = _engine(tmp_path)
    subjects = HS._subjects(eng)
    subjects.pop("passwd:newseat")
    eng = _engine(tmp_path / "missing", subjects=subjects)
    with pytest.raises(EngineRefusal, match="seat-account-missing"):
        _plan(eng)
    assert "passwd:newseat" not in HS._subjects(eng)


def test_locked_must_be_observed_as_a_bool_never_guessed(tmp_path):
    eng = _engine(tmp_path)
    subjects = HS._subjects(eng)
    subjects["passwd:newseat"].pop("locked")
    eng = _engine(tmp_path / "blind", subjects=subjects)
    with pytest.raises(EngineRefusal, match="seat-account-lock-unobserved"):
        _plan(eng)


def test_identity_drift_refuses_before_any_unlock(tmp_path):
    eng = _engine(tmp_path)
    subjects = HS._subjects(eng)
    subjects["passwd:newseat"]["home"] = "/home/other"
    eng = _engine(tmp_path / "drift", subjects=subjects)
    with pytest.raises(EngineRefusal, match="seat-account-identity-drift"):
        _plan(eng)


def test_missing_private_group_refuses_before_any_unlock(tmp_path):
    eng = _engine(tmp_path)
    subjects = HS._subjects(eng)
    subjects.pop("group:newseat")
    with pytest.raises(EngineRefusal, match="seat-account-identity-drift"):
        _plan(_engine(tmp_path / "group", subjects=subjects))


def test_an_active_account_refuses_while_a_mutation_remains(tmp_path):
    with pytest.raises(EngineRefusal, match="seat-account-still-active"):
        _plan(_engine(tmp_path, active=True))


def test_an_unobserved_activity_bit_refuses_while_a_mutation_remains(tmp_path):
    eng = _engine(tmp_path)
    subjects = HS._subjects(eng)
    subjects.pop("active:newseat")
    with pytest.raises(EngineRefusal, match="seat-account-still-active.*could not ask"):
        _plan(_engine(tmp_path / "unknown", subjects=subjects))


def test_active_state_is_rechecked_at_apply_before_unlock(tmp_path):
    eng = _engine(tmp_path)
    plan = _plan(eng)
    moved = HS._subjects(eng)
    moved["active:newseat"] = True
    HS._seed(eng, moved)
    with pytest.raises(EngineRefusal, match="seat-account-still-active"):
        eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
                  accept_gates=frozenset({GATE}))
    assert HS._subjects(eng)["passwd:newseat"]["locked"] is True


def test_already_restored_is_an_empty_idempotent_plan_even_when_user_manager_is_active(tmp_path):
    eng = _engine(tmp_path, active=True)
    subjects = HS._subjects(eng)
    subjects["passwd:newseat"]["locked"] = False
    subjects["linger:newseat"] = True
    eng = _engine(tmp_path / "done", subjects=subjects, active=True)
    assert not _plan(eng).nodes[0].operations


def test_apply_changes_only_the_two_root_half_subjects_and_gate_is_required(tmp_path):
    eng = _engine(tmp_path)
    before = HS._subjects(eng)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="gate-unanswered"):
        eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT})
    [outcome] = eng.apply(
        "configure", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
        accept_gates=frozenset({GATE}),
    )
    assert outcome.state == "SATISFIED"
    after = HS._subjects(eng)
    assert after["passwd:newseat"]["locked"] is False and after["linger:newseat"] is True
    assert {k: v for k, v in after.items() if k not in {"passwd:newseat", "linger:newseat"}} == {
        k: v for k, v in before.items() if k not in {"passwd:newseat", "linger:newseat"}
    }


def test_observe_only_and_recovery_seats_keep_the_existing_refusals(tmp_path):
    observe = RETIRE._doc()
    observe["roles"]["role-newseat"]["identity"]["root_half"] = "observe-only"
    with pytest.raises(EngineRefusal, match="seat-not-managed"):
        _plan(_engine(tmp_path / "observe", doc=observe))
    with pytest.raises(EngineRefusal, match="seat-is-recovery-seat"):
        _plan(_engine(tmp_path / "recovery", doc=RETIRE._doc(role="head-system-orchestrator")))


def test_kill_after_unlock_then_rollback_restores_lock_and_linger_exactly(tmp_path):
    doc = RETIRE._doc()
    repo = TR._seat_repo(tmp_path, doc)
    eng = TR._seat_engine(tmp_path, repo)
    seed = HS._converged() | TR.ROOT | TR._existing("newseat", 3500)
    seed["passwd:newseat"] = {
        "uid": 3500, "gid": 3500, "home": "/home/newseat", "shell": "/bin/bash", "locked": True,
    }
    seed["linger:newseat"] = None
    seed["active:newseat"] = False
    HS._seed(eng, seed)
    plan = _plan(eng)
    first = plan.nodes[0].operations[0]
    eng.backend.faults.kill = (first.operation_id, "after-execute")
    with pytest.raises(SimulatedKill):
        eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
                  accept_gates=frozenset({GATE}))
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    restarted = H.engine(tmp_path, repo)
    assert restarted.reconcile_run(run_id, executor_dead=True).state == "HALTED"
    assert restarted.rollback(run_id).state == "ROLLED_BACK"
    assert HS._subjects(restarted) == seed


def test_ordinary_configure_is_unchanged_and_never_gets_the_unretire_gate(tmp_path):
    eng = _engine(tmp_path)
    ops = eng.plan("configure", "system", CID).nodes[0].operations
    assert [(op.kind, op.gate) for op in ops if op.kind in {"account.ensure", "linger.enable"}] == [
        ("account.ensure", None), ("linger.enable", None)
    ]
    with pytest.raises(EngineRefusal, match="private group CONFLICT"):
        eng.apply("configure", "system", CID, plan_digest=eng.plan("configure", "system", CID).digest)
