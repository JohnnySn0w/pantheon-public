"""T-6571: verify walks back to the run whose ops define the installed state.

A converged (zero-op) forward run must not leave verify with nothing to check while an earlier
run carries the real ops. A SATISFIED remove for the SAME (instance, component, scope) bounds the walk.
"""

from __future__ import annotations

import os

import pytest

from tools.germinate.engine import executor as EX
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.run_state import RunStore
from tools.germinate.engine.tests import helpers as H
from tools.persona_installer import MutationRecord, OperationEvidence, PreflightResult

SEAT = "seat-orchestrator"
OTHER_SEAT = "seat-mason"
INSTALL_OPS = [H.file_op("op-1", "/srv/a.conf", "a\n"), H.file_op("op-2", "/srv/b.conf", "b\n")]
LEGS = {"install": "plan_install", "configure": "plan_configure", "remove": "plan_remove", "repair": "plan_repair"}


def _rig(tmp_path, **ops):
    ops.setdefault("install", INSTALL_OPS)
    ops.setdefault("configure", [])
    ops.setdefault("remove", [])
    return H.simple_setup(tmp_path, ops=ops, legs=LEGS)


def _do(eng, leg, scope=SEAT):
    plan = eng.plan(leg, scope, "comp-a")
    [outcome] = eng.apply(leg, scope, "comp-a", plan_digest=plan.digest)
    assert outcome.state == "SATISFIED"
    return outcome.run_id


def _run_dir(eng, run_id, scope=SEAT):
    store = RunStore(eng.backend.run_state_root(scope))
    return store.open(store.find(run_id)).path


def _verify(eng):
    [result] = eng.verify(SEAT, "comp-a")
    return result


def test_normal_install_verifies_its_own_ops(tmp_path):
    _repo, eng = _rig(tmp_path)
    run = _do(eng, "install")
    result = _verify(eng)
    assert result["run_id"] == run and result["defined_by"] == run and result["vacuous"] is False
    assert [c["op_id"] for c in result["checks"]] == ["op-1", "op-2"] and result["ok"]


def test_zero_op_configure_after_install_still_checks_install_ops(tmp_path):
    _repo, eng = _rig(tmp_path)
    install = _do(eng, "install")
    configure = _do(eng, "configure")
    result = _verify(eng)
    assert result["run_id"] == configure and result["defined_by"] == install and result["vacuous"] is False
    assert [c["op_id"] for c in result["checks"]] == ["op-1", "op-2"] and result["ok"]


def test_zero_op_configure_after_install_reports_drift(tmp_path):
    _repo, eng = _rig(tmp_path)
    _do(eng, "install")
    _do(eng, "configure")
    eng.backend.seed_file("/srv/b.conf", "hand edit\n")
    result = _verify(eng)
    assert not result["ok"] and [c["op_id"] for c in result["checks"] if not c["ok"]] == ["op-2"]


def test_satisfied_remove_after_install_verifies_as_removed(tmp_path):
    _repo, eng = _rig(tmp_path)
    _do(eng, "install")
    removed = _do(eng, "remove")
    result = _verify(eng)
    assert result["run_id"] is None and result["defined_by"] is None and result["checks"] == []
    assert result["ok"] and result["vacuous"] is False and removed in result["detail"]


def test_reinstall_after_remove_uses_the_reinstall(tmp_path):
    _repo, eng = _rig(tmp_path)
    _do(eng, "install")
    _do(eng, "remove")
    reinstall = _do(eng, "install")
    _do(eng, "configure")
    result = _verify(eng)
    assert result["defined_by"] == reinstall and len(result["checks"]) == 2


def test_a_remove_in_another_scope_does_not_bound_the_walk(tmp_path):
    _repo, eng = _rig(tmp_path)
    install = _do(eng, "install")
    _do(eng, "remove", scope=OTHER_SEAT)
    assert _verify(eng)["defined_by"] == install


def test_failed_forward_runs_are_never_candidates(tmp_path):
    repo, eng = _rig(tmp_path, configure=[H.file_op("cfg-1", "/srv/c.conf", "c\n")])
    install = _do(eng, "install")
    eng.backend.faults.fail.add("cfg-1")
    plan = eng.plan("configure", SEAT, "comp-a")
    with pytest.raises(EngineRefusal):
        eng.apply("configure", SEAT, "comp-a", plan_digest=plan.digest)
    assert _verify(eng)["defined_by"] == install  # HALTED
    run_id = EX.coordinator.read_claim(eng.backend.gates_root, "sim", "comp-a")["run_id"]
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert _verify(eng)["defined_by"] == install  # ROLLED_BACK


def test_a_halted_remove_does_not_bound_the_walk(tmp_path):
    _repo, eng = _rig(tmp_path, remove=[H.file_op("rm-1", "/srv/gone", "x\n")])
    install = _do(eng, "install")
    eng.backend.faults.fail.add("rm-1")
    plan = eng.plan("remove", SEAT, "comp-a")
    with pytest.raises(EngineRefusal):
        eng.apply("remove", SEAT, "comp-a", plan_digest=plan.digest)
    assert _verify(eng)["defined_by"] == install


def test_only_zero_op_history_is_vacuous_and_machine_distinguishable(tmp_path):
    _repo, eng = _rig(tmp_path, install=[])
    install = _do(eng, "install")
    result = _verify(eng)
    assert result["ok"] and result["checks"] == [] and result["vacuous"] is True
    assert result["defined_by"] is None and result["run_id"] == install


def test_corrupt_record_refuses_naming_the_run(tmp_path):
    _repo, eng = _rig(tmp_path)
    _do(eng, "install")
    configure = _do(eng, "configure")
    (_run_dir(eng, configure) / "record.json").write_bytes(b"not json")
    with pytest.raises(EngineRefusal) as info:
        _verify(eng)
    assert info.value.code == "run-state-refused" and configure in info.value.message


def test_corrupt_plan_of_the_defining_run_refuses_naming_the_run(tmp_path):
    _repo, eng = _rig(tmp_path)
    install = _do(eng, "install")
    _do(eng, "configure")
    (_run_dir(eng, install) / "plan.json").write_bytes(b"not json")
    with pytest.raises(EngineRefusal) as info:
        _verify(eng)
    assert info.value.code == "run-state-refused" and install in info.value.message


SEF_CONFIGURE = [H.file_op("sef-1", "seat", "", kind="identity-check", privilege="none", crash_contract=None, side_effect_free=True)]


class _IdentityCheckHandler:
    """A read-only handler: its runs are receipted but carry nothing verify can check."""

    name = "identity-check-sim"
    kinds = frozenset({"identity-check"})

    def observe(self, component, scope):
        return {}

    def preflight(self, op):
        return PreflightResult(True, "ok", "read-only")

    def execute(self, op):
        mutation = MutationRecord(op.operation_id, op.kind, op.target, op.owner, False, {}, {})
        return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, "checked")

    def verify_operation(self, op):
        return OperationEvidence(op.operation_id, op.layer, op.kind, True, "checked")

    def dump_state(self):
        return {}

    def load_state(self, state):
        pass


def _sef_rig(tmp_path):
    repo, eng = _rig(tmp_path, configure=SEF_CONFIGURE)
    eng.backend.register_handler(_IdentityCheckHandler())
    return repo, eng


def test_walk_bound_fails_closed_never_vacuously_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(EX, "VERIFY_WALK_CAP", 3, raising=False)
    _repo, eng = _sef_rig(tmp_path)
    _do(eng, "install")
    for _ in range(4):  # the install is past the bound of 3 opened plans
        _do(eng, "configure")
    result = _verify(eng)
    assert result["ok"] is False and "walk bound" in result["detail"] and result["defined_by"] is None


def test_a_defining_run_inside_the_walk_bound_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(EX, "VERIFY_WALK_CAP", 3, raising=False)
    _repo, eng = _sef_rig(tmp_path)
    install = _do(eng, "install")
    _do(eng, "configure")
    _do(eng, "configure")
    assert _verify(eng)["defined_by"] == install


def test_many_zero_receipt_runs_do_not_trip_the_cap(tmp_path):
    """R1 finding 1(a): converged zero-op re-applies open no plan, so 100 of them still reach the install."""

    _repo, eng = _rig(tmp_path)
    install = _do(eng, "install")
    for _ in range(100):
        _do(eng, "configure")
    result = _verify(eng)
    assert result["defined_by"] == install and result["ok"] is True and not result.get("capped")


def test_cap_counts_opened_receipted_uncheckable_plans(tmp_path):
    """R1 finding 1(b): 65 receipted-but-side-effect-free runs hit the real 64 cap, fail closed, naming it."""

    _repo, eng = _sef_rig(tmp_path)
    _do(eng, "install")
    for _ in range(EX.VERIFY_WALK_CAP + 1):
        _do(eng, "configure")
    result = _verify(eng)
    assert result["ok"] is False and result["defined_by"] is None and result["capped"] is True
    assert str(EX.VERIFY_WALK_CAP) in result["detail"] and "walk bound" in result["detail"]


def test_repair_reads_a_capped_verify_as_no_evidence(tmp_path, monkeypatch):
    """R1 finding 1(c): a cap hit gives repair None, exactly as vacuous does."""

    monkeypatch.setattr(EX, "VERIFY_WALK_CAP", 2, raising=False)
    _repo, eng = _sef_rig(tmp_path)
    _do(eng, "install")
    for _ in range(3):
        _do(eng, "configure")
    assert _verify(eng)["capped"] is True
    assert eng._repair_verify_result("comp-a", SEAT) is None


def test_ordering_is_by_run_id_not_mtime(tmp_path):
    _repo, eng = _rig(tmp_path)
    first = _do(eng, "install")
    second = _do(eng, "install")
    third = _do(eng, "configure")
    assert first < second < third
    for run, stamp in ((first, 4_000_000_000), (second, 1_000_000_000), (third, 2_000_000_000)):
        base = _run_dir(eng, run)
        for path in [base, *base.rglob("*")]:
            os.utime(path, (stamp, stamp), follow_symlinks=False)
    result = _verify(eng)
    assert result["run_id"] == third and result["defined_by"] == second


def test_repair_reads_a_vacuous_verify_as_no_evidence_not_healthy(tmp_path):
    planner = (
        "def plan_install(request):\n    return []\n"
        "def plan_remove(request):\n    return []\n"
        "def plan_configure(request):\n    return []\n"
        "def plan_repair(request):\n"
        "    seen = 'no-evidence' if request['verify_result'] is None else 'verify-' + str(request['verify_result']['ok'])\n"
        "    return [{'operation_id': seen, 'layer': 1, 'kind': 'mkdir', 'target': '/srv/r',"
        " 'precondition': {}, 'desired': {'mode': '0755'}, 'inverse': None, 'privilege': 'seat', 'owner': 'sim',"
        " 'provenance': {}, 'crash_contract': 'stageable', 'side_effect_free': False}]\n"
    )
    _repo, eng = H.simple_setup(tmp_path, planner_src=planner, legs=LEGS)
    _do(eng, "install")
    [op] = eng.plan("repair", SEAT, "comp-a").nodes[0].operations
    assert op.operation_id == "no-evidence"


def test_verify_receipt_binds_the_newest_forward_run_after_a_walk_back(tmp_path):
    import datetime as dt
    import json

    repo = tmp_path / "repo"
    repo.mkdir()
    legs = {"install": "plan_install", "configure": "plan_configure", "remove": "plan_remove"}
    ops = {"install": [H.dir_op("d-1", "/srv/root-thing")], "configure": [], "remove": []}
    _p, dep_digest = H.write_contract(repo, "dep-root", ops=ops, scopes=["system"], legs=legs)
    _p, user_digest = H.write_contract(
        repo, "user-seat", ops={"install": [H.dir_op("u-1", "/srv/seat-thing")]}, scopes=["seat"], depends_on=["dep-root"]
    )
    H.make_checkout(repo, [H.row("dep-root", dep_digest), H.row("user-seat", user_digest)])
    eng = H.engine(tmp_path, repo, dependency_verify_max_age_s=300)
    eng.clock = lambda: dt.datetime(2026, 11, 24, 12, 0, tzinfo=dt.timezone.utc)

    def do(leg):
        plan = eng.plan(leg, "system", "dep-root")
        [outcome] = eng.apply(leg, "system", "dep-root", plan_digest=plan.digest)
        return outcome.run_id

    install, configure = do("install"), do("configure")
    [result] = eng.verify("system", "dep-root")
    assert result["ok"] is True and result["run_id"] == configure and result["defined_by"] == install
    store = RunStore(eng.backend.run_state_root("system"), uid=eng.uid)
    receipt_of = lambda run: store.root / store.find(run).relpath() / "verify.json"  # noqa: E731
    assert not receipt_of(install).exists()
    receipt = json.loads(receipt_of(configure).read_text(encoding="utf-8"))
    assert receipt["tuple"]["run_id"] == configure and receipt["ok"] is True and receipt["contract_digest"] == dep_digest
    assert eng.plan("install", "seat-alice", "user-seat") is not None  # _dependency_standing reads it fresh


def test_dependency_standing_reads_its_own_instances_receipt(tmp_path):
    """R1 finding 2: another instance's newer forward run neither masks nor stales this instance's receipt."""

    import datetime as dt

    repo = tmp_path / "repo"
    repo.mkdir()
    legs = {"install": "plan_install", "configure": "plan_configure", "remove": "plan_remove"}
    ops = {"install": [H.dir_op("d-1", "/srv/root-thing")], "configure": [], "remove": []}
    _p, dep_digest = H.write_contract(repo, "dep-root", ops=ops, scopes=["system"], legs=legs)
    H.make_checkout(repo, [H.row("dep-root", dep_digest)])
    clock = lambda: dt.datetime(2026, 11, 24, 12, 0, tzinfo=dt.timezone.utc)  # noqa: E731
    mine = H.engine(tmp_path, repo, dependency_verify_max_age_s=300)
    mine.clock = clock
    other = H.engine(tmp_path, repo, backend=mine.backend, instance="other", dependency_verify_max_age_s=300)
    other.clock = clock

    def do(eng, leg):
        plan = eng.plan(leg, "system", "dep-root")
        [outcome] = eng.apply(leg, "system", "dep-root", plan_digest=plan.digest)
        return outcome.run_id

    mine_install = do(mine, "install")
    [result] = mine.verify("system", "dep-root")
    assert result["ok"] is True and result["run_id"] == mine_install
    assert mine._dependency_standing("dep-root", "system", dep_digest) == ("ok", "")
    other_run = do(other, "install")  # newer ULID, a different instance, no verify receipt of its own
    assert other_run > mine_install
    assert mine._dependency_standing("dep-root", "system", dep_digest) == ("ok", "")
