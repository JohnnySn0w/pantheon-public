"""T-5873 S1: the per-seat root-half retire seam in host-substrate (dark).

``plan_remove`` with ``desired.seat_scope = seat-<account>`` retires ONE managed seat fragment's
ids: ``linger.disable`` then ``account.retire`` (lock; uid and home kept). Nothing is deleted
(ORG-052 gate 34). Without ``seat_scope`` the whole-manifest retire is unchanged. Recovery D15
conditions: C1 (fail closed while the account is live), C2 (never a system-orchestrator seat).

Every observation is injected into the simulated host; nothing reads a live host.
"""

from __future__ import annotations

import pytest

from tools.germinate.components import harness_manager_root as HR
from tools.germinate.components.tests import test_harness_manager_root as TR
from tools.germinate.components.tests import test_host_substrate_component as HS
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H

CID = "host-substrate"
SEAT = "seat-newseat"


def _doc(role="role-newseat", account="newseat", **ident):
    return {"roles": {role: {"persona": f"p-{account}", "account": account, "harness": "claude-code",
                             "identity": TR._ident(**ident)}}}


def _eng(tmp_path, doc, *, active=False, extra=None):
    repo = TR._seat_repo(tmp_path, doc)
    eng = TR._seat_engine(tmp_path, repo)
    subjects = HS._converged() | TR.ROOT | TR._existing("newseat", 3500)
    subjects["linger:newseat"] = True
    if active is not None:
        subjects["active:newseat"] = active
    HS._seed(eng, subjects | (extra or {}))
    return eng


def _plan(eng, seat=SEAT):
    return eng.plan("remove", "system", CID, desired={"seat_scope": seat})


def test_the_per_seat_retire_plans_exactly_linger_disable_then_account_retire(tmp_path):
    eng = _eng(tmp_path, _doc())
    ops = _plan(eng).nodes[0].operations
    assert [(op.kind, op.target) for op in ops] == [("linger.disable", "linger:newseat"), ("account.retire", "passwd:newseat")]
    assert all(op.gate == "substrate-retire" and op.privilege == "root" for op in ops)
    assert [dict(op.desired) for op in ops] == [{"account": "newseat"}, {"account": "newseat"}]
    assert all("fragment_sha256:role-newseat" in op.provenance for op in ops)  # ruling (1)(f) still applies


def test_the_per_seat_retire_applies_as_lock_with_uid_and_home_kept(tmp_path):
    eng = _eng(tmp_path, _doc())
    plan = _plan(eng)
    [outcome] = eng.apply("remove", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
                          accept_gates=frozenset())
    assert outcome.state == "SATISFIED"
    subjects = HS._subjects(eng)
    assert subjects["passwd:newseat"] == {"uid": 3500, "gid": 3500, "home": "/home/newseat", "shell": "/bin/bash", "locked": True}
    assert subjects.get("linger:newseat") in (None, False)
    assert subjects["owner_mode:/home/newseat"]  # the home is untouched: nothing was deleted
    base = HS._converged()
    assert {k: v for k, v in subjects.items() if k in base} == base  # no other subject moved


def test_without_seat_scope_the_whole_manifest_retire_is_unchanged(tmp_path):
    eng = _eng(tmp_path, _doc())
    kinds = {op.kind for op in eng.plan("remove", "system", CID).nodes[0].operations}
    assert "mailbox_dir.retire" in kinds and "dbus_policy.retire" in kinds  # the base retire, untouched


@pytest.mark.parametrize("scope", ["newseat", "seat-", "seat-New Seat", "system", "seat-../x"])
def test_a_malformed_seat_scope_refuses(tmp_path, scope):
    eng = _eng(tmp_path, _doc())
    with pytest.raises(EngineRefusal) as info:
        _plan(eng, scope)
    assert "seat-scope-malformed" in info.value.message


def test_an_unknown_account_refuses(tmp_path):
    eng = _eng(tmp_path, _doc())
    with pytest.raises(EngineRefusal) as info:
        _plan(eng, "seat-nobody")
    assert "seat-not-managed" in info.value.message


def test_an_observe_only_seat_gets_no_root_op(tmp_path):
    doc = _doc() | {}
    doc["roles"]["role-newseat"]["identity"]["root_half"] = "observe-only"
    eng = _eng(tmp_path, doc)
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    assert "seat-not-managed" in info.value.message


@pytest.mark.parametrize("role", ["head-system-orchestrator", "system-orchestrator-1", "system-orchestrator-12"])
def test_c2_a_system_orchestrator_seat_is_never_retired(tmp_path, role):
    eng = _eng(tmp_path, _doc(role=role))
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    assert "seat-is-recovery-seat" in info.value.message


def test_c2_an_observe_only_recovery_seat_gets_the_recovery_refusal_first(tmp_path):
    doc = _doc(role="head-system-orchestrator", root_half="observe-only")
    eng = _eng(tmp_path, doc)
    with pytest.raises(EngineRefusal) as info:
        _plan(eng)
    assert "seat-is-recovery-seat" in info.value.message


def test_c2_the_pattern_is_the_shared_constant_not_a_copy():
    src = (HS.COMPONENTS / "host-substrate.py").read_text(encoding="utf-8")
    assert "sysorch_restart.SYSORCH_ROLE.match(" in src and "(head-)?" not in src  # no copied regex


def test_c1_a_live_account_plans_since_the_guard_waits_and_a_quiet_one_plans(tmp_path):
    """T-6622 ruling E: LIVE at plan is allowed (the plan is linger.disable then account.retire; the handler's
    guard waits between them). Only an unobservable account refuses at plan."""

    for name, active in (("live", True), ("quiet", False)):
        ops = _plan(_eng(tmp_path / name, _doc(), active=active)).nodes[0].operations
        assert [op.kind for op in ops] == ["linger.disable", "account.retire"]
        assert all(op.provenance["root_half_mode"] == "retire" for op in ops)


def test_c1_an_unobserved_account_refuses_could_not_ask(tmp_path):
    with pytest.raises(EngineRefusal) as info:
        _plan(_eng(tmp_path, _doc(), active=None))
    assert "seat-account-still-active" in info.value.message and "could not ask" in info.value.message


def test_an_already_retired_seat_plans_nothing(tmp_path):
    eng = _eng(tmp_path, _doc())
    plan = _plan(eng)
    eng.apply("remove", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT}, accept_gates=frozenset())
    assert not _plan(eng).nodes[0].operations


def test_the_resolver_helpers():
    doc = _doc()
    ident = HR.identities(doc)["role-newseat"]
    assert HR.fragment_retire_steps(HR.fragment_for(ident)) == [("linger.disable", {"account": "newseat"}),
                                                                ("account.retire", {"account": "newseat"})]
    assert HR.fragment_unretire_steps(HR.fragment_for(ident)) == [("account.ensure", {"account": "newseat"}),
                                                                  ("linger.enable", {"account": "newseat"})]
    assert HR.role_for_account(doc, "newseat") == "role-newseat"
    assert HR.role_for_account(doc, "other") is None
    # a role binding with no identity block is still found (the recovery check must see it)
    bare = {"roles": {"head-system-orchestrator": {"persona": "recovery", "account": "agent-recovery"}}}
    assert HR.role_for_account(bare, "agent-recovery") == "head-system-orchestrator"
