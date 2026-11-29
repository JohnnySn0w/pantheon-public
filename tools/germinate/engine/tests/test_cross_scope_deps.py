"""S3 (T-5135): a seat-scope step may rest on a system-scope install (ORG-080 §2 depends_on)."""

from __future__ import annotations

import signal
from types import SimpleNamespace

import pytest

from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H

SEAT = "seat-alice"
DEP_OPS = {"install": [H.dir_op("d-1", "/srv/root-thing")]}
USER_OPS = {"install": [H.dir_op("u-1", "/srv/seat-thing")]}


def _setup(tmp_path, *, dep_scopes, user_scopes=("seat",)):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, dep_digest = H.write_contract(repo, "dep-root", ops=DEP_OPS, scopes=list(dep_scopes))
    _p, user_digest = H.write_contract(repo, "user-seat", ops=USER_OPS, scopes=list(user_scopes), depends_on=["dep-root"])
    H.make_checkout(repo, [H.row("dep-root", dep_digest), H.row("user-seat", user_digest)])
    return H.engine(tmp_path, repo)


def _install(eng, scope, cid):
    plan = eng.plan("install", scope, cid)
    [outcome] = eng.apply("install", scope, cid, plan_digest=plan.digest)
    return outcome


def test_seat_install_refuses_until_the_system_dependency_is_satisfied(tmp_path):
    eng = _setup(tmp_path, dep_scopes=("system",))
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", SEAT, "user-seat")
    assert info.value.code == "dependency-not-installed" and "scope system (resolved from seat-alice)" in info.value.message


def test_seat_install_proceeds_once_the_system_dependency_is_satisfied(tmp_path):
    eng = _setup(tmp_path, dep_scopes=("system",))
    assert _install(eng, "system", "dep-root").state == "SATISFIED"
    assert _install(eng, SEAT, "user-seat").state == "SATISFIED"


def test_a_seat_scope_install_of_a_system_only_dependency_is_not_a_substitute(tmp_path):
    eng = _setup(tmp_path, dep_scopes=("system",))
    # the dependency declares only system, so it cannot even be installed at a seat scope
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", SEAT, "dep-root")
    assert info.value.code == "scope-refused"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", SEAT, "user-seat")
    assert info.value.code == "dependency-not-installed"


def test_a_system_dependent_never_resolves_to_a_seat_only_dependency(tmp_path):
    eng = _setup(tmp_path, dep_scopes=("seat",), user_scopes=("system", "seat"))
    assert _install(eng, SEAT, "dep-root").state == "SATISFIED"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", "system", "user-seat")
    assert info.value.code == "dependency-not-installed"


def test_a_dependency_declaring_both_scopes_keeps_the_same_scope_rule(tmp_path):
    eng = _setup(tmp_path, dep_scopes=("system", "seat"))
    assert _install(eng, "system", "dep-root").state == "SATISFIED"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", SEAT, "user-seat")
    assert info.value.code == "dependency-not-installed" and "resolved from" not in info.value.message
    assert _install(eng, SEAT, "dep-root").state == "SATISFIED"
    assert _install(eng, SEAT, "user-seat").state == "SATISFIED"


def test_remove_leg_does_not_require_the_dependency(tmp_path):
    eng = _setup(tmp_path, dep_scopes=("system",))
    assert eng.plan("remove", SEAT, "user-seat") is not None


# ---------------------------------------------------------------------------
# T-5873 S2: the reverse twin. A system-scope REMOVE of a dependency refuses while a
# dependent has an un-removed seat install (an allowlist of clearing states).
# ---------------------------------------------------------------------------

from tools.germinate.engine import executor as EX  # noqa: E402

SEAT_A, SEAT_B = "seat-alice", "seat-bob"


def _remove(eng, scope, cid, desired=None):
    plan = eng.plan("remove", scope, cid, desired=desired) if desired else eng.plan("remove", scope, cid)
    [outcome] = eng.apply("remove", scope, cid, plan_digest=plan.digest)
    return outcome


def _rig(tmp_path):
    """dep-root (system, desired seat_scope) installed; user-seat is the seat-scope dependent."""

    repo = tmp_path / "repo"
    repo.mkdir()
    _p, dep_digest = H.write_contract(repo, "dep-root", ops=DEP_OPS, scopes=["system"], desired_schema={"seat_scope": {}})
    _p, user_digest = H.write_contract(repo, "user-seat", ops=USER_OPS, scopes=["seat"], depends_on=["dep-root"])
    H.make_checkout(repo, [H.row("dep-root", dep_digest), H.row("user-seat", user_digest)])
    eng = H.engine(tmp_path, repo)
    assert _install(eng, "system", "dep-root").state == "SATISFIED"
    return eng


def _force_state(eng, monkeypatch, scope, state, *, component="user-seat"):
    """Rewrite what the engine READS for user-seat's install at ``scope`` (a legal record cannot be
    walked to every state cheaply); the records on disk stay as they are."""

    real = eng._runs
    target_component = component

    def runs(component=None):
        out = []
        for tup, rec in real(component):
            if tup.component == target_component and tup.scope == scope and tup.leg == "install":
                rec = {**rec, "state": state}
            out.append((tup, rec))
        return out

    monkeypatch.setattr(eng, "_runs", runs)


def test_system_remove_refuses_while_a_seat_install_is_satisfied(tmp_path):
    eng = _rig(tmp_path)
    assert _install(eng, SEAT_A, "user-seat").state == "SATISFIED"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root")
    assert info.value.code == "dependent-not-removed"
    assert "user-seat" in info.value.message and SEAT_A in info.value.message and "SATISFIED" in info.value.message


def test_system_remove_clears_after_the_seat_remove(tmp_path):
    eng = _rig(tmp_path)
    assert _install(eng, SEAT_A, "user-seat").state == "SATISFIED"
    assert _remove(eng, SEAT_A, "user-seat").state == "SATISFIED"
    assert eng.plan("remove", "system", "dep-root") is not None


def test_a_reinstall_after_the_seat_remove_blocks_again(tmp_path):
    eng = _rig(tmp_path)
    _install(eng, SEAT_A, "user-seat")
    _remove(eng, SEAT_A, "user-seat")
    assert _install(eng, SEAT_A, "user-seat").state == "SATISFIED"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root")
    assert info.value.code == "dependent-not-removed"


@pytest.mark.parametrize("state", ["HALTED", "ROLLBACK_INCOMPLETE", "ACTIVE", "PENDING", "ROLLING_BACK"])
def test_a_broken_or_in_flight_seat_install_blocks(tmp_path, monkeypatch, state):
    eng = _rig(tmp_path)
    _install(eng, SEAT_A, "user-seat")
    _force_state(eng, monkeypatch, SEAT_A, state)
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root")
    assert info.value.code == "dependent-not-removed" and state in info.value.message


def test_a_rolled_back_seat_install_does_not_block(tmp_path, monkeypatch):
    eng = _rig(tmp_path)
    _install(eng, SEAT_A, "user-seat")
    _force_state(eng, monkeypatch, SEAT_A, "ROLLED_BACK")
    assert eng.plan("remove", "system", "dep-root") is not None


def test_the_clearing_states_are_an_allowlist_and_an_unknown_state_blocks():
    assert EX.SEAT_INSTALL_CLEARING_STATES == frozenset({"ROLLED_BACK"})
    assert EX.blocking_installs([("01A", "install", "SOME_FUTURE_STATE")]) == [("01A", "SOME_FUTURE_STATE")]
    assert EX.blocking_installs([("01A", "install", "ROLLED_BACK")]) == []
    # a later non-SATISFIED remove does not clear; only a later SATISFIED one does
    assert EX.blocking_installs([("01A", "install", "SATISFIED"), ("01B", "remove", "HALTED")]) == [("01A", "SATISFIED")]
    assert EX.blocking_installs([("01A", "install", "SATISFIED"), ("01B", "remove", "SATISFIED")]) == []
    # an install after the remove blocks; a rolled-back later install does not undo an earlier live one
    assert EX.blocking_installs([("01A", "install", "SATISFIED"), ("01B", "remove", "SATISFIED"), ("01C", "install", "SATISFIED")]) == [("01C", "SATISFIED")]
    assert EX.blocking_installs([("01A", "install", "SATISFIED"), ("01B", "install", "ROLLED_BACK")]) == [("01A", "SATISFIED")]


def test_c3_the_seat_scope_narrowing(tmp_path, monkeypatch):
    """Seat A HALTED, seat B installed then SATISFIED-removed: B proceeds, A refuses, the whole system refuses."""

    eng = _rig(tmp_path)
    _install(eng, SEAT_A, "user-seat")
    _install(eng, SEAT_B, "user-seat")
    _remove(eng, SEAT_B, "user-seat")
    _force_state(eng, monkeypatch, SEAT_A, "HALTED")
    assert eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_B}) is not None
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_A})
    assert info.value.code == "dependent-not-removed" and SEAT_A in info.value.message
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root")
    assert info.value.code == "dependent-not-removed"


def test_a_seat_install_elsewhere_does_not_block_a_narrowed_remove(tmp_path):
    eng = _rig(tmp_path)
    _install(eng, SEAT_A, "user-seat")
    assert eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_B}) is not None


# ---------------------------------------------------------------------------
# T-6564: the reverse check follows every dependency hop. Removing a direct
# seat dependent cannot hide a still-live transitive seat install.
# ---------------------------------------------------------------------------

MID_OPS = {"install": [H.dir_op("m-1", "/srv/middle-thing")]}
LEAF_OPS = {"install": [H.dir_op("x-1", "/srv/leaf-thing")]}


def _transitive_rig(tmp_path, *, middle_scopes=("seat",)):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, root_digest = H.write_contract(
        repo, "dep-root", ops=DEP_OPS, scopes=["system"], desired_schema={"seat_scope": {}})
    _p, middle_digest = H.write_contract(
        repo, "middle", ops=MID_OPS, scopes=list(middle_scopes), depends_on=["dep-root"])
    _p, leaf_digest = H.write_contract(
        repo, "leaf", ops=LEAF_OPS, scopes=["seat"], depends_on=["middle"])
    H.make_checkout(repo, [
        H.row("dep-root", root_digest), H.row("middle", middle_digest), H.row("leaf", leaf_digest),
    ])
    eng = H.engine(tmp_path, repo)
    assert _install(eng, "system", "dep-root").state == "SATISFIED"
    middle_scope = "system" if middle_scopes == ("system",) else SEAT_A
    assert _install(eng, middle_scope, "middle").state == "SATISFIED"
    assert _install(eng, SEAT_A, "leaf").state == "SATISFIED"
    return eng, middle_scope


def test_transitive_live_seat_install_blocks_after_direct_seat_remove(tmp_path):
    eng, middle_scope = _transitive_rig(tmp_path)
    assert _remove(eng, middle_scope, "middle").state == "SATISFIED"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_A})
    assert info.value.code == "dependent-not-removed"
    assert "leaf" in info.value.message and SEAT_A in info.value.message
    assert "middle" not in info.value.message


@pytest.mark.parametrize("state,blocks", [("ROLLED_BACK", False), ("SOME_FUTURE_STATE", True)])
def test_transitive_hop_uses_the_same_fail_closed_state_allowlist(tmp_path, monkeypatch, state, blocks):
    eng, middle_scope = _transitive_rig(tmp_path)
    assert _remove(eng, middle_scope, "middle").state == "SATISFIED"
    _force_state(eng, monkeypatch, SEAT_A, state, component="leaf")
    if blocks:
        with pytest.raises(EngineRefusal) as info:
            eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_A})
        assert info.value.code == "dependent-not-removed" and state in info.value.message
    else:
        assert eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_A}) is not None


def test_transitive_walk_crosses_a_system_only_intermediate(tmp_path):
    eng, _middle_scope = _transitive_rig(tmp_path, middle_scopes=("system",))
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_A})
    assert info.value.code == "dependent-not-removed"
    assert "leaf" in info.value.message and SEAT_A in info.value.message


def _graph_rig(tmp_path, edges, scopes):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, root_digest = H.write_contract(
        repo, "dep-root", ops=DEP_OPS, scopes=["system"], desired_schema={"seat_scope": {}})
    rows = [H.row("dep-root", root_digest)]
    for name, dependencies in edges.items():
        _p, digest = H.write_contract(
            repo, name, ops={"install": [H.dir_op(f"{name}-1", f"/srv/{name}")]},
            scopes=scopes[name], depends_on=dependencies)
        rows.append(H.row(name, digest))
    H.make_checkout(repo, rows)
    return H.engine(tmp_path, repo)


def test_transitive_diamond_reports_a_live_leaf_once(tmp_path):
    eng = _graph_rig(
        tmp_path,
        {"bridge-a": ["dep-root"], "bridge-b": ["dep-root"], "leaf": ["bridge-a", "bridge-b"]},
        {"bridge-a": ["system"], "bridge-b": ["system"], "leaf": ["seat"]},
    )
    _install(eng, "system", "dep-root")
    _install(eng, "system", "bridge-a")
    _install(eng, "system", "bridge-b")
    assert _install(eng, SEAT_A, "leaf").state == "SATISFIED"
    with pytest.raises(EngineRefusal) as info:
        eng.plan("remove", "system", "dep-root", desired={"seat_scope": SEAT_A})
    assert info.value.message.count("leaf @") == 1


def test_transitive_cycle_terminates(tmp_path):
    eng = _rig(tmp_path)
    registered = {
        "dep-root": SimpleNamespace(depends_on=(), scopes=frozenset({"system"})),
        "cycle-a": SimpleNamespace(depends_on=("dep-root", "cycle-b"), scopes=frozenset({"system"})),
        "cycle-b": SimpleNamespace(depends_on=("cycle-a",), scopes=frozenset({"system"})),
        "self-cycle": SimpleNamespace(depends_on=("cycle-b", "self-cycle"), scopes=frozenset({"system"})),
    }

    def timeout(_signum, _frame):
        raise TimeoutError("reverse dependency cycle did not terminate")

    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(5)
    try:
        assert eng._unremoved_dependents("dep-root", registered, SEAT_A) == []
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
