"""T-6466: same-boot and reboot manual recovery of Recovery's two binding residuals (simulated backend only).

R1 = a bootstrap that HALTED before the postboot marker (pinned by ``test_halted_bootstrap_rollback_is_postboot_unmet`` in
test_germination_engine_component.py). E5 = a remove killed after the marker unlink and before its record write (pinned by
``test_e5_residual_a_kill_around_the_marker_unlink_is_postboot_unmet`` in test_germination_engine_remove.py). Those pins stay as
they are: through the engine, with the marker gone, C3 is unmet and neither reconcile nor rollback can run.

The documented manual recovery (the runbook) is: (1) run the recovery precheck; (2) write the postboot marker for the CURRENT boot
(what the postboot service does: ``SimulatedHostBackend.simulate_postboot``); (3) roll the run back, or reconcile it; (4) remove a
leftover manual marker if the host is to be returned to its pre-state; (5) for R1, re-run ``install --bootstrap``.
The reboot variants change the boot id before step 2: the boot-aware marker rule (Change A, test_germination_engine_boot_rule.py)
lets the rollback leave the re-made marker alone, so recovery converges across a reboot.

Every test runs on a tmp_path stand-in: a temporary checkout holding COPIES of the component files and a simulated host. Nothing here
touches a live host. Each recovery calls the read-only precheck first and asserts it passes.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine import recovery_precheck as RP
from tools.germinate.engine.backend import SimulatedKill
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.op_registry import ENGINE_KINDS
from tools.germinate.planner_sandbox.admission import coordinator

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = (
    "germination-engine.yaml", "germination-engine.py", "germination-engine_handlers.py",
    "germination_engine_model.py", "germination_engine_marker.py", "germination_engine_observation.py",
    "germination_engine_operations.py", "germination-engine.invariants.yaml",
)
UNIT_REL = "tools/systemd/system/germinate-postboot.service"
REV2_REL = "tools/systemd/system/germinate-postboot.rev2.service"
REV2_TEXT = "[Unit]\nDescription=germinate postboot (rev-2 test candidate)\n"
REV2_SHA = hashlib.sha256(REV2_TEXT.encode()).hexdigest()
REV2_ROW = '{"id": "rev-2", "unit_source": "%s", "unit_sha256": "%s", "state_schema_version": 2},\n    # REVISIONS-END' % (REV2_REL, REV2_SHA)
CID = "germination-engine"
OTHER = "comp-a"
BOOT_A = "00000000-0000-4000-8000-00000000000a"
BOOT_B = "00000000-0000-4000-8000-00000000000b"
SEATS = {"role-a": ("alice", 1000), "role-b": ("bob", 1001)}
HALTS = ("locks-dir", "lock-leaf", "gates-tree", "marker")
E5_POINTS = ("after-execute", "after-receipt", "after-manifest", "after-record")
GE_MUST_PASS = ("GE-1-", "GE-2-", "GE-3-", "GE-4-", "GE-9-", "GE-10-", "GE-11-", "GE-12-")


# --- fixtures (local copies of the remove/component test helpers: rootdir import mode) --------------------


def fixture_repo(tmp_path):
    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    (repo / "tools" / "systemd" / "system").mkdir(parents=True)
    shutil.copy(REPO_ROOT / UNIT_REL, repo / UNIT_REL)
    (repo / REV2_REL).write_text(REV2_TEXT, encoding="utf-8")
    planner = comp / "germination-engine.py"
    planner.write_text(planner.read_text(encoding="utf-8").replace("# REVISIONS-END", REV2_ROW), encoding="utf-8")
    engine_digest = H.repin_contract(repo, CID)
    ops = {"install": [H.dir_op("op-1", "/srv/k", owner="sim")], "remove": [H.dir_op("rm-1", "/srv/k2", owner="sim")]}
    _p, other_digest = H.write_contract(repo, OTHER, ops=ops)
    H.make_checkout(repo, [H.row(CID, engine_digest), H.row(OTHER, other_digest)])
    roles = {role: {"account": acct, "identity": {"uid": uid}} for role, (acct, uid) in SEATS.items()}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": "inst-0"}, "roles": roles}), encoding="utf-8")
    return repo


def _ops(plan):
    return plan.nodes[0].operations


def fresh(tmp_path, repo):
    """A new Engine over the same host: what a new CLI process sees (all state read back from disk)."""

    return Engine.from_checkout(tmp_path / "sim", repo_root=repo)


def cold(tmp_path, repo):
    eng = fresh(tmp_path, repo)
    eng.backend.simulate_boot(BOOT_A)
    return eng


def bootstrap_plan(eng):
    return eng.plan("install", "system", CID, bootstrap=True)


def full(tmp_path, repo):
    """Bootstrapped, configured, cut over to rev-2: every conditional retire op is present."""

    eng = cold(tmp_path, repo)
    plan = bootstrap_plan(eng)
    eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    plan = eng.plan("configure", "system", CID)
    eng.apply("configure", "system", CID, plan_digest=plan.digest)
    for _ in range(2):  # stage, then cutover
        plan = eng.plan("update", "system", CID, source_revs=("rev-1", "rev-2"))
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"), accept_gates=frozenset())
    return eng


class _Bound:
    state = "bound"
    authority_record_id = "a" * 64
    reason_code = "bound"


class AlwaysBound:
    def validate_and_bind(self, *args):
        return _Bound()


def remove_apply(eng):
    plan = eng.plan("remove", "system", CID)
    eng.grant_consumer = AlwaysBound()
    return plan, lambda: eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/{_ops(plan)[0].operation_id}": "d" * 64})


def observed(eng):
    return eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS) | {"atomic-write"})[CID]


def marker_bytes(eng):
    path = eng.backend.postboot_marker_path
    return path.read_bytes() if path.exists() else None


def handler_state(eng):
    return copy.deepcopy(eng.backend.handler("engine.config-record.write").dump_state())


def current_boot(eng):
    return eng.backend.boot_id_path.read_text(encoding="utf-8").strip()


def stale_locks_boot(eng):
    """The boot a leftover lock record is bound to when it is NOT the current boot (invisible to the engine: observe reads it as absent), else None."""

    locks = handler_state(eng)["locks"]
    return locks["boot_id"] if locks and locks["boot_id"] != current_boot(eng) else None


def snapshot(eng):
    doc = handler_state(eng)
    if stale_locks_boot(eng):  # a previous boot's lock record is not part of this boot's host: the engine observes it as absent
        doc["locks"] = None
    state = json.dumps(doc, sort_keys=True)
    return {"state": state, "marker": marker_bytes(eng), "observed": {k: observed(eng)[k] for k in ("locks", "gates_tree", "gates_subtrees", "config", "revision", "marker")}}


def norm(snap):
    """The snapshot with the second boot id read as the first: the boot id the locks and the marker are bound to is the only difference a reboot may leave."""

    text = json.dumps(snap, sort_keys=True, default=lambda b: b.decode("utf-8")).replace(BOOT_B, BOOT_A)
    return json.loads(text)


def load_handlers():
    spec = importlib.util.spec_from_file_location("_t6466_recovery_handlers_probe", COMPONENTS / "germination-engine_handlers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HV = load_handlers()


def ge_results(eng):
    inv = yaml.safe_load((COMPONENTS / "germination-engine.invariants.yaml").read_text(encoding="utf-8"))
    out = HV.VERIFY(inv, {CID: observed(eng)}, "system")
    return {r["id"]: r["status"] for r in out["results"]}


def assert_ge_pass(eng):
    status = ge_results(eng)
    for prefix in GE_MUST_PASS:
        [got] = [v for k, v in status.items() if k.startswith(prefix)]
        assert got == "pass", (prefix, status)


def run_precheck(eng, run_id, capsys):
    code = RP.main(["--simulated-host-root", str(eng.backend.root), "--run", run_id])
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and doc["ok"] is True, doc
    return doc


def claim_run_id(eng):
    return coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def assert_claim_released(eng):
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None


def manual_postboot(tmp_path, repo, *, reboot):
    """The host-side half before the marker step: (a reboot first); the marker is still gone."""

    eng = fresh(tmp_path, repo)
    if reboot:
        eng.backend.simulate_boot(BOOT_B)
    assert not eng.backend.postboot_marker_path.exists()
    return eng


def write_marker_for_current_boot(eng):
    eng.backend.simulate_postboot()
    assert marker_bytes(eng) is not None


# --- R1: a bootstrap halted before the marker -------------------------------------------------------------------


def _halt_op(plan, halt):
    pick = {
        "locks-dir": lambda o: o.target == "locks:dir",
        "lock-leaf": lambda o: o.target.startswith("locks:component:"),
        "gates-tree": lambda o: o.kind == "engine.gates-tree.ensure",
        "marker": lambda o: o.kind == "engine.postboot-marker.write",
    }[halt]
    return next(o for o in _ops(plan) if pick(o))


def r1_halted(tmp_path, halt):
    repo = fixture_repo(tmp_path)
    eng = cold(tmp_path, repo)
    before = snapshot(eng)
    plan = bootstrap_plan(eng)
    eng.backend.faults.fail = {_halt_op(plan, halt).operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    assert marker_bytes(eng) is None  # the marker op never landed
    return repo, before, claim_run_id(eng)


#: Reboot R1 halts that leave the OLD boot's lock record behind: the rollback observes the lock ops as absent (boot-bound) and skips them.
RESIDUE_HALTS = ("lock-leaf", "gates-tree", "marker")


def expected_residue(halt, reboot):
    return BOOT_A if reboot and halt in RESIDUE_HALTS else None


def r1_rolled_back(tmp_path, halt, capsys, *, reboot):
    """R1 up to (and including) the rollback and the manual-marker unlink; returns (repo, before, run_id, eng)."""

    repo, before, run_id = r1_halted(tmp_path, halt)
    eng = manual_postboot(tmp_path, repo, reboot=reboot)
    run_precheck(eng, run_id, capsys)
    with pytest.raises(EngineRefusal, match="postboot-unmet"):  # reproduce the pinned dead end
        eng.rollback(run_id)
    write_marker_for_current_boot(eng)
    eng = fresh(tmp_path, repo)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert_claim_released(eng)
    leftover = marker_bytes(eng)
    if halt == "marker" and not reboot:
        assert leftover is None  # same boot: the manual marker is exactly this op's value ("owned"), so rollback unlinks it
    else:
        assert leftover is not None  # before-marker halts never reached the marker op; cross-boot: left in place by the boot-aware rule
        eng.backend.postboot_marker_path.unlink()
    assert stale_locks_boot(eng) == expected_residue(halt, reboot)  # exact: only the reboot lock-leaf / gates-tree / marker-op halts leave the old-boot record
    assert norm(snapshot(eng)) == norm(before)  # the host equals the never-bootstrapped host
    return repo, before, run_id, eng


def recover_r1(tmp_path, halt, capsys, *, reboot):
    repo, _before, _run_id, _eng = r1_rolled_back(tmp_path, halt, capsys, reboot=reboot)
    eng = fresh(tmp_path, repo)
    plan = bootstrap_plan(eng)
    [outcome] = eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    assert outcome.state == "SATISFIED"
    assert observed(eng)["marker"]["state"] == "current"
    assert_ge_pass(eng)


@pytest.mark.parametrize("halt", HALTS)
def test_r1_halted_pre_marker_bootstrap_recovers_via_postboot_then_rollback_then_rebootstrap(tmp_path, capsys, halt):
    recover_r1(tmp_path, halt, capsys, reboot=False)


@pytest.mark.parametrize("halt", HALTS)
def test_r1_reboot_variant_recovers(tmp_path, capsys, halt):
    """Not a residual any more (Recovery D15 2026-11-10): with the boot-aware marker rule the reboot variant converges too."""

    recover_r1(tmp_path, halt, capsys, reboot=True)


@pytest.mark.parametrize("halt", RESIDUE_HALTS)
def test_r1_reboot_old_boot_lock_record_cannot_block_the_next_operation(tmp_path, capsys, halt):
    """With the old-boot lock record still present (after rollback + marker unlink, before the re-bootstrap) nothing blocks the next op.

    The precheck itself takes a residual ``--run`` (HALTED/ACTIVE/PENDING claim holder), so it cannot express "no run in flight, ready
    for a new operation": against the rolled-back run it refuses. We pin that refusal, and check the run-independent halves
    in-process: every leaf is listable, no claim of any run is held, and every leaf's claim lock is takeable.
    """

    repo, _before, run_id, eng = r1_rolled_back(tmp_path, halt, capsys, reboot=True)
    assert stale_locks_boot(eng) == BOOT_A  # the residue is present
    gates = eng.backend.gates_root
    code = RP.main(["--simulated-host-root", str(eng.backend.root), "--run", run_id])
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 1 and doc["ok"] is False and doc["reason"] == "not-the-engine-claim", doc  # no residual run: the gate is for a run, not for a fresh op
    leaves = RP._leaves(gates, "sim")
    assert leaves
    for component in leaves:
        assert coordinator.read_claim(gates, "sim", component) is None  # no foreign (or any) claim
        with coordinator.claim_lock(gates, "sim", component):  # takeable: acquire and release, no error
            pass
    RP._locks(gates, "sim", leaves)  # the precheck's own lock probe passes on every leaf
    code = RP.main(["--simulated-host-root", str(eng.backend.root), "--idle"])  # Recovery's condition (2): the idle gate passes with the residue present
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and doc["ok"] is True and doc["mode"] == "idle", doc
    assert stale_locks_boot(eng) == BOOT_A  # and it left the residue untouched
    eng = fresh(tmp_path, repo)
    plan = bootstrap_plan(eng)
    [outcome] = eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    assert outcome.state == "SATISFIED"
    assert stale_locks_boot(eng) is None  # the re-bootstrap overwrote the old-boot record with this boot's
    assert_claim_released(eng)
    assert_ge_pass(eng)


# --- E5: a remove killed after the marker unlink -----------------------------------------------------------------


def e5_killed(tmp_path, point):
    repo = fixture_repo(tmp_path)
    eng = full(tmp_path, repo)
    before = snapshot(eng)
    plan, apply = remove_apply(eng)
    eng.backend.faults.kill = (_ops(plan)[-1].operation_id, point)
    with pytest.raises(SimulatedKill):
        apply()
    eng = fresh(tmp_path, repo)
    assert marker_bytes(eng) is None  # the unlink landed
    return repo, before, claim_run_id(eng)


def clean_remove_snapshot(tmp_path):
    ref = tmp_path / "reference"
    ref.mkdir()
    repo = fixture_repo(ref)
    eng = full(ref, repo)
    _plan, apply = remove_apply(eng)
    apply()
    return snapshot(eng)


def recover_e5(tmp_path, point, capsys, *, reboot):
    repo, before, run_id = e5_killed(tmp_path, point)
    eng = manual_postboot(tmp_path, repo, reboot=reboot)
    run_precheck(eng, run_id, capsys)
    for call in (lambda: eng.reconcile_run(run_id, executor_dead=True), lambda: eng.rollback(run_id)):  # reproduce the pinned dead end
        with pytest.raises(EngineRefusal, match="postboot-unmet"):
            call()
    write_marker_for_current_boot(eng)
    eng = fresh(tmp_path, repo)
    outcome = eng.reconcile_run(run_id, executor_dead=True)
    if point in ("after-execute", "after-receipt"):  # the unlink's effect is not recorded as done: the run halts, then rolls back
        assert outcome.state == "HALTED"
        assert eng.rollback(run_id).state == "ROLLED_BACK"
        assert_claim_released(eng)
        assert stale_locks_boot(eng) is None  # E5 leaves no old-boot lock record
        assert norm(snapshot(eng)) == norm(before)
    else:  # the unlink is recorded: reconcile finishes the remove
        assert outcome.state == "SATISFIED"
        assert_claim_released(eng)
        assert marker_bytes(eng) is not None  # the manual marker: the engine is removed, the operator's marker stays until unlinked
        eng.backend.postboot_marker_path.unlink()
        assert stale_locks_boot(eng) is None  # E5 leaves no old-boot lock record
        assert norm(snapshot(eng)) == norm(clean_remove_snapshot(tmp_path))


@pytest.mark.parametrize("point", E5_POINTS)
def test_e5_kill_after_the_marker_unlink_recovers_via_postboot_then_reconcile(tmp_path, capsys, point):
    recover_e5(tmp_path, point, capsys, reboot=False)


@pytest.mark.parametrize("point", E5_POINTS)
def test_e5_reboot_variant_recovers(tmp_path, capsys, point):
    """Not a residual any more (Recovery D15 2026-11-10): with the boot-aware marker rule the reboot variant converges too."""

    recover_e5(tmp_path, point, capsys, reboot=True)
