"""T-5106 T1: ``op_registry.ENGINE_KINDS`` -- the engine-owned root vocabulary (Orchestrator Q2 + Recovery D15).

(i)   ORG-082 gate 32a passes with the kinds present and the daemon-visible runtime subset is unchanged;
(ii)  broker-admitting an engine kind turns gate 32a red (the daemon-side tests are in
      tools/test_host_control_runtime_table.py, where the daemon loader lives);
(iii) only the germination-engine contract may list them, only in bootstrap_root;
(iv)  a run or rollback whose receipts carry the PRE-change op_registry_digest still behaves.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.germinate.engine import bootstrap as B
from tools.germinate.engine.backend import SimulatedHostBackend
from tools.germinate.engine.components import ComponentLoadError, ComponentRegistration, discover, merged_kinds
from tools.germinate.engine.contract import ContractError, load_contract
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.run_state import RunStore
from tools.germinate.engine.tests import helpers as H
from tools.germinate.host_substrate import gate32a
from tools.germinate.op_registry import ENGINE_KINDS, SUBSTRATE_CLASS, load_op_registry
from tools.germinate.planner_sandbox.admission import coordinator

KINDS = sorted(ENGINE_KINDS)
EXPECTED = ["engine.component-locks.ensure", "engine.config-record.write", "engine.gates-tree.ensure", "engine.postboot-marker.write"]


def test_the_engine_kinds_are_exactly_four_root_substrate_class_kinds():
    assert KINDS == EXPECTED
    assert set(ENGINE_KINDS.values()) == {(SUBSTRATE_CLASS, "root")}
    reg = load_op_registry()
    for kind in KINDS:
        entry = reg.get(kind)
        assert (entry.privilege, entry.substrate, entry.broker_admitted, entry.read_only) == ("root", True, False, False)


# --- (i) gate 32a binds only the daemon-visible runtime subset ---------------------------


def test_registry_digest_moves_but_the_runtime_subset_does_not():
    with_kinds, without = load_op_registry(), load_op_registry({})
    assert with_kinds.digest != without.digest  # the full blob digest includes the kinds, in every context alike
    assert gate32a.daemon_projection(with_kinds) == gate32a.daemon_projection(without)
    projection = gate32a.daemon_projection(with_kinds)
    assert gate32a.runtime_subset_digest(projection) == gate32a.runtime_subset_digest(gate32a.daemon_projection(without))
    assert not projection & set(ENGINE_KINDS)


def test_gate32a_passes_when_both_contexts_load_the_engine_kinds():
    root, daemon = load_op_registry(), load_op_registry()
    projection = gate32a.daemon_projection(daemon)
    assert gate32a.check(root_registry=root, daemon_registry=daemon, projection=projection, expected_union=projection,
                         expected_digest=gate32a.runtime_subset_digest(projection)) == []


def test_gate32a_digest_equality_is_between_contexts_not_a_pinned_value():
    """A context that loads the registry WITHOUT the kinds disagrees with one that has them (and vice versa)."""

    new, old = load_op_registry(), load_op_registry({})
    projection = gate32a.daemon_projection(new)
    failures = gate32a.check(root_registry=new, daemon_registry=old, projection=projection, expected_union=projection,
                             expected_digest=gate32a.runtime_subset_digest(projection))
    assert [f for f in failures if f.startswith("REGISTRY_DIGEST_MISMATCH")] and len(failures) == 1


# --- (iii) who may list them -------------------------------------------------------------------


def _load(tmp_path, cid, **privilege):
    path, _digest = H.write_contract(tmp_path, cid, privilege=privilege)
    return load_contract(path, load_op_registry())


def test_the_germination_engine_contract_may_list_them_in_bootstrap_root(tmp_path):
    contract = _load(tmp_path, "germination-engine", bootstrap_root=KINDS)
    assert contract.privilege["bootstrap_root"] == frozenset(KINDS)


@pytest.mark.parametrize("cid, where", [
    ("germination-engine", "seat"),
    ("germination-engine", "broker_runtime"),
    ("some-component", "bootstrap_root"),
    ("some-component", "seat"),
    ("some-component", "broker_runtime"),
])
def test_nobody_else_and_no_other_list_may_name_an_engine_kind(tmp_path, cid, where):
    with pytest.raises(ContractError, match="engine kinds .* only in the germination-engine contract's bootstrap_root"):
        _load(tmp_path, cid, **{where: [KINDS[0]]})


def test_a_component_op_kinds_declaration_cannot_redeclare_an_engine_kind():
    reg = ComponentRegistration("some-component", Path("x"), (), {KINDS[1]: ("fixture.x", "seat")})
    with pytest.raises(ComponentLoadError, match="declared by both ENGINE_KINDS and some-component"):
        merged_kinds([reg])


def test_the_exemption_owner_and_the_contract_owner_are_the_same_component():
    from tools.germinate.engine import contract as C

    assert C.ENGINE_KINDS_OWNER == B.ENGINE_COMPONENT


# --- (iv) receipts carrying the PRE-change op_registry_digest -------------------------------------


def _old_registry():
    """The registry as it was before T-5106: the merged kinds minus the engine kinds."""

    repo = Path(__file__).resolve().parents[4]
    kinds = merged_kinds(discover(repo, repo / "registry" / "systems.yaml", import_handlers=False))
    return load_op_registry({k: v for k, v in kinds.items() if k not in ENGINE_KINDS})


def _old_engine(tmp_path, repo):
    old = _old_registry()

    def factory(_registry, handlers):
        return SimulatedHostBackend(tmp_path / "sim", op_registry=old, handlers=handlers)

    eng = Engine.from_checkout(None, repo_root=repo, backend_factory=factory)
    eng.backend.simulate_postboot()
    return eng


def _repo(tmp_path, ops):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, digest = H.write_contract(repo, "comp-a", ops=ops)
    H.make_checkout(repo, [H.row("comp-a", digest)])
    return repo


OPS = {"install": [H.dir_op("op-1", "/srv/k"), H.file_op("op-2", "/srv/k/a.conf", "x\n"), H.file_op("op-3", "/srv/k/b.conf", "y\n")]}


def test_the_pre_change_registry_really_differs_from_the_current_one():
    assert _old_registry().digest != load_op_registry().digest


def test_a_halted_run_under_the_old_registry_rolls_back_cleanly_under_the_new_one(tmp_path):
    repo = _repo(tmp_path, OPS)
    old = _old_engine(tmp_path, repo)
    plan = old.plan("install", "system", "comp-a")
    assert plan.op_registry_digest == old.backend.loaded_op_registry_digest != load_op_registry().digest
    old.backend.faults.fail = {"op-3"}
    with pytest.raises(EngineRefusal, match="HALTED"):
        old.apply("install", "system", "comp-a", plan_digest=plan.digest)
    run_id = coordinator.read_claim(old.backend.gates_root, "sim", "comp-a")["run_id"]
    new = Engine.from_checkout(tmp_path / "sim", repo_root=repo)  # the current registry, same host, same run-state
    assert new.backend.loaded_op_registry_digest == load_op_registry().digest != old.backend.loaded_op_registry_digest
    store, tup = new._find_run(run_id)
    with store.open(tup) as handle:
        assert handle.read_plan()["op_registry_digest"] == old.backend.loaded_op_registry_digest  # the receipt-side pre-change digest
    assert new.rollback(run_id).state == "ROLLED_BACK"
    assert new.backend.entry("/srv/k") is None and new.backend.entry("/srv/k/a.conf") is None
    assert coordinator.read_claim(new.backend.gates_root, "sim", "comp-a") is None


def test_an_old_registry_plan_digest_is_refused_by_the_new_registry(tmp_path):
    repo = _repo(tmp_path, OPS)
    old = _old_engine(tmp_path, repo)
    stale = old.plan("install", "system", "comp-a")
    new = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    fresh = new.plan("install", "system", "comp-a")
    assert fresh.digest != stale.digest and fresh.nodes == stale.nodes  # only the registry digest moved
    with pytest.raises(EngineRefusal, match="plan-digest-mismatch"):
        new.apply("install", "system", "comp-a", plan_digest=stale.digest)
    assert new.backend.entry("/srv/k") is None  # refused before any claim or run
    [outcome] = new.apply("install", "system", "comp-a", plan_digest=fresh.digest)
    assert outcome.state == "SATISFIED"


def test_a_satisfied_old_registry_run_stays_readable_after_the_registry_changes(tmp_path):
    repo = _repo(tmp_path, OPS)
    old = _old_engine(tmp_path, repo)
    plan = old.plan("install", "system", "comp-a")
    [outcome] = old.apply("install", "system", "comp-a", plan_digest=plan.digest)
    new = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    new.backend.simulate_postboot()
    store = RunStore(new.backend.run_state_root("system"))
    with store.open(store.find(outcome.run_id)) as handle:
        assert handle.read_record()["state"] == "SATISFIED"
    status = {row["component"]: row for row in new.status()}
    assert status["comp-a"]["runs"]["system/install"]["run_id"] == outcome.run_id
