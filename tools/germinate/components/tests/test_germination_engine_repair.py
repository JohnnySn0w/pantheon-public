"""T-6466 Unit 1: the germination-engine repair leg (``plan_repair``; simulated backend only).

Every test runs on a tmp_path stand-in: a temporary checkout holding COPIES of the component files and a simulated host.
Only ``test_the_contract_declares_repair_and_the_registry_gap_is_gone`` reads the real repo (read-only). Nothing here
touches a live host: the handler binds only to the simulated backend. Repair re-converges the engine's own footprint from
the observation; it never plans the postboot marker, the revision record or a retire, and it is not C3-exempt.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import shutil
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine.backend import KILL_POINTS, SimulatedKill
from tools.germinate.engine.context import InvocationContext
from tools.germinate.engine.contract import load_contract
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.op_registry import ENGINE_KINDS, load_op_registry
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.planner_sandbox.postboot import marker as MK
from tools.germinate.registry.contract_digest import compute_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = (
    "germination-engine.yaml", "germination-engine.py", "germination-engine_handlers.py",
    "germination_engine_model.py", "germination_engine_marker.py", "germination_engine_observation.py",
    "germination_engine_operations.py", "germination-engine.invariants.yaml",
)
CID = "germination-engine"
OTHER = "comp-a"
BOOT_A = "00000000-0000-4000-8000-00000000000a"
BOOT_B = "00000000-0000-4000-8000-00000000000b"
SEATS = {"role-a": ("alice", 1000), "role-b": ("bob", 1001)}


# --- fixtures ------------------------------------------------------------------------------------------


def _write_other(repo, cid, op_id, target):
    _p, digest = H.write_contract(repo, cid, ops={"install": [H.dir_op(op_id, target, owner="sim")]})
    return digest


def fixture_repo(tmp_path):
    """A tmp checkout: the real engine component files, one ordinary component and a registry over both."""

    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    other = _write_other(repo, OTHER, "op-1", "/srv/k")
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(comp / "germination-engine.yaml")), H.row(OTHER, other)])
    roles = {role: {"account": acct, "identity": {"uid": uid}} for role, (acct, uid) in SEATS.items()}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": "inst-0"}, "roles": roles}), encoding="utf-8")
    return repo


def add_component(repo, cid="comp-b"):
    """Register one more ordinary component in the fixture registry (a post-configure addition)."""

    digest = _write_other(repo, cid, "op-2", "/srv/k2")
    comp = repo / "tools/germinate/components/germination-engine.yaml"
    doc = yaml.safe_load((repo / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    other = next(r for r in doc["systems"] if r["id"] == OTHER)["contract"]["digest"]
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(comp)), H.row(OTHER, other), H.row(cid, digest)])


def warm(tmp_path, repo=None, *, boot=BOOT_A):
    """A bootstrapped host (the engine's own install met C3): where configure starts."""

    repo = repo or fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.backend.simulate_boot(boot)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    return eng


def configure(eng, **desired):
    plan = eng.plan("configure", "system", CID, desired=desired or None)
    return eng.apply("configure", "system", CID, plan_digest=plan.digest, desired=desired or None)


def configured(tmp_path, repo=None, **desired):
    eng = warm(tmp_path, repo)
    configure(eng, **desired)
    return eng


def repair_plan(eng):
    return eng.plan("repair", "system", CID)


def repair(eng):
    plan = repair_plan(eng)
    return plan, eng.apply("repair", "system", CID, plan_digest=plan.digest)


def _ops(plan):
    return plan.nodes[0].operations


def observed(eng):
    return eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS) | {"atomic-write"})[CID]


STATE_KEYS = ("locks", "gates_tree", "gates_subtrees", "config", "revision")


def footprint(eng):
    """The engine handler's whole state document plus the marker bytes: what 'byte-identical' means for these tests."""

    path = eng.backend.postboot_marker_path
    marker = path.read_bytes() if path.exists() else None
    return json.dumps(eng.backend.handler("engine.config-record.write").dump_state(), sort_keys=True), marker


def poke(eng, **changes):
    """Overwrite parts of the engine handler's simulated state (a forged or damaged host), persisted."""

    handler = eng.backend.handler("engine.config-record.write")
    state = copy.deepcopy(handler.dump_state())
    state.update(changes)
    handler.load_state(state)
    eng.backend.save()


def load_planner(repo):
    path = repo / "tools" / "germinate" / "components" / "germination-engine.py"
    spec = importlib.util.spec_from_file_location("_t6466_planner_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_status(eng):
    [result] = eng.verify("system", CID)
    return {r["id"]: r["status"] for r in result["invariants"]["results"]}


# --- Unit-1 brief-named tests ------------------------------------------------------------------------------


def test_repair_on_a_converged_host_plans_nothing(tmp_path):
    eng = configured(tmp_path)
    before = footprint(eng)
    assert _ops(repair_plan(eng)) == ()
    assert footprint(eng) == before
    bare = warm(tmp_path / "bare")  # an unconfigured but bootstrapped host also has nothing to re-lay
    assert _ops(repair_plan(bare)) == ()


def test_repair_after_a_reboot_relays_the_locks_and_never_plans_the_marker(tmp_path):
    eng = configured(tmp_path)
    eng.backend.simulate_boot(BOOT_B)  # a reboot: the tmpfs lock tree is gone, the marker is stale
    eng.backend.simulate_postboot()  # what the postboot unit does at boot: the marker for THIS boot
    assert observed(eng)["locks"] is None and observed(eng)["marker"]["state"] == "current"
    plan, [outcome] = repair(eng)
    ops = _ops(plan)
    assert ops and {op.kind for op in ops} == {"engine.component-locks.ensure"}  # lock ops only
    assert not [op for op in ops if op.kind == "engine.postboot-marker.write" or op.target == "postboot:marker"]
    assert [op.target for op in ops] == ["locks:dir", f"locks:component:{OTHER}", f"locks:component:{CID}"]
    assert outcome.state == "SATISFIED"
    assert MK.read_marker(eng.backend.postboot_marker_path) == MK.MarkerPresent(BOOT_B)  # untouched by the repair
    got = verify_status(eng)
    assert got["GE-2-lock-dir"] == "pass" and got["GE-3-lock-leaves"] == "pass"
    assert set(got.values()) == {"pass"}
    assert _ops(repair_plan(eng)) == ()


def test_repair_relays_a_missing_subtree_leaf_add_only(tmp_path):
    eng = configured(tmp_path)
    eng.backend.handler("engine.gates-tree.ensure")._subtrees["seat-1000"]["components"].remove(OTHER)
    eng.backend.handler("engine.gates-tree.ensure")._subtrees["system"]["components"].append("zz-extra")
    eng.backend.save()
    plan, [outcome] = repair(eng)
    assert [op.target for op in _ops(plan)] == ["gates:subtree:seat-1000"]  # the extra leaf is neither pruned nor replanned
    assert dict(_ops(plan)[0].desired)["components"] == f"{OTHER},{CID}"
    assert outcome.state == "SATISFIED"
    subtrees = observed(eng)["gates_subtrees"]
    assert subtrees["seat-1000"] == [OTHER, CID] and "zz-extra" in subtrees["system"]
    assert _ops(repair_plan(eng)) == ()


def test_repair_keeps_the_observed_update_policy(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = configured(tmp_path, repo, update_policy="manual")
    assert observed(eng)["config"]["update_policy"] == "manual"
    add_component(repo)  # the component set moved: the recorded components digest is stale
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    plan, [outcome] = repair(eng2)
    [record_op] = [op for op in _ops(plan) if op.kind == "engine.config-record.write"]
    assert dict(record_op.desired)["update_policy"] == "manual"  # the observed policy, not the contract default
    assert outcome.state == "SATISFIED"
    assert observed(eng2)["config"]["update_policy"] == "manual"
    assert _ops(repair_plan(eng2)) == ()


BAD_CONFIGS = [
    ("a missing key", lambda c: {k: v for k, v in c.items() if k != "instance_id"}, "exactly the five keys"),
    ("an extra key", lambda c: dict(c, extra="x"), "exactly the five keys"),
    ("a wrong schema", lambda c: dict(c, schema="other/v1"), "schema is wrong"),
    ("a bad policy", lambda c: dict(c, update_policy="sometimes"), "update_policy is not auto or manual"),
    ("an empty instance id", lambda c: dict(c, instance_id=""), "instance_id is not a non-empty string"),
    ("a bad roster digest", lambda c: dict(c, roster_sha256="XYZ"), "roster_sha256 is not 64 lowercase hex"),
    ("a bad components digest", lambda c: dict(c, components_sha256="A" * 64), "components_sha256 is not 64 lowercase hex"),
]


@pytest.mark.parametrize("label, mutate, match", BAD_CONFIGS, ids=[b[0] for b in BAD_CONFIGS])
def test_repair_refuses_a_malformed_config_record(tmp_path, label, mutate, match):
    eng = configured(tmp_path)
    poke(eng, config=mutate(observed(eng)["config"]))
    before = footprint(eng)
    with pytest.raises(EngineRefusal, match=f"plan-refused.*{match}"):
        repair_plan(eng)
    poke(eng, config="not-an-object")
    with pytest.raises(EngineRefusal, match="plan-refused.*config-record observation refused"):
        repair_plan(eng)
    assert footprint(eng) != before  # (the second poke is ours) and nothing was claimed by the refusals
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None


def test_repair_refuses_subtrees_without_a_config_record(tmp_path):
    eng = configured(tmp_path)
    poke(eng, config=None)
    with pytest.raises(EngineRefusal, match="plan-refused.*run configure"):
        repair_plan(eng)
    poke(eng, config=None, gates_subtrees={"system": {"components": [], "instance": "inst-0"}})  # even an empty observed subtree is an observed subtree
    with pytest.raises(EngineRefusal, match="plan-refused.*run configure"):
        repair_plan(eng)
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None


def test_repair_on_an_unconfigured_engine_plans_the_bootstrap_footprint_only(tmp_path):
    eng = warm(tmp_path)
    eng.backend.simulate_boot(BOOT_B)
    eng.backend.simulate_postboot()
    plan, [outcome] = repair(eng)
    assert {op.kind for op in _ops(plan)} == {"engine.component-locks.ensure"}  # no subtree, no config record: configure is the operator's
    assert outcome.state == "SATISFIED"
    assert observed(eng)["config"] is None and observed(eng)["gates_subtrees"] == {}


def test_repair_refuses_an_unknown_revision_record(tmp_path):
    eng = configured(tmp_path)
    planner = load_planner(fixture_repo(tmp_path / "p"))
    good = {"id": planner.REVISIONS[0]["id"], "unit_sha256": planner.REVISIONS[0]["unit_sha256"], "state_schema_version": 1}
    for record, match in (
        (dict(good, id="rev-7"), "not a known revision"),
        (dict(good, unit_sha256="0" * 64), "not a known revision"),
        (dict(good, state_schema_version=9), "not a known revision"),
        ({"id": "rev-1"}, "revision record observation refused"),
        (dict(good, extra="x"), "revision record observation refused"),
        ("rev-1", "revision record observation refused"),
    ):
        poke(eng, revision=record)
        with pytest.raises(EngineRefusal, match=f"plan-refused.*{match}"):
            repair_plan(eng)
    poke(eng, revision=good)  # a known one validates and is never planned
    assert _ops(repair_plan(eng)) == ()


def test_repair_is_postboot_unmet_on_a_cold_host_and_the_bootstrap_flag_refuses_it(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.backend.simulate_boot(BOOT_A)  # cold: no marker
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        repair_plan(eng)
    with pytest.raises(EngineRefusal, match="bootstrap-refused"):
        eng.plan("repair", "system", CID, bootstrap=True)
    warm_eng = warm(tmp_path / "w")
    warm_eng.backend.simulate_boot(BOOT_B)  # a stale marker is unmet too
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        repair_plan(warm_eng)


def test_repair_refuses_while_a_run_holds_the_engine_claim(tmp_path):
    eng = configured(tmp_path)
    coordinator.claim(eng.backend.gates_root, "sim", CID, run_id="0" * 26, scope="system", uid=0, verb="apply")
    with pytest.raises(EngineRefusal) as info:
        repair_plan(eng)
    assert info.value.code == "claim-held"


def _request(planner, *, marker="current", locks=None, gates=True, subtrees=None, config=None, revision=None, verify_result=None):
    state = {"state": marker} if marker == "absent" else {"state": marker, "boot_id": BOOT_A}
    return {
        "desired": {"update_policy": "auto"}, "verify_result": verify_result,
        "observed": {CID: {
            "boot_id": BOOT_A, "marker": state, "locks": locks, "gates_tree": gates,
            "gates_subtrees": {} if subtrees is None else subtrees, "config": config, "revision": revision,
        }},
    }


def test_repair_never_plans_the_marker_the_revision_record_or_a_retire(tmp_path):
    """Property over a grid of observations (and hostile verify results): whatever is planned is never the marker, the
    revision record, a retire, or gated. The plan comes from the observation alone."""

    planner = load_planner(fixture_repo(tmp_path))
    components = planner._components()
    base = [{"update_policy": "auto"}, {"update_policy": "manual"}]
    records = {}
    for desired in base:
        ops = planner.plan_configure(dict(_request(planner), desired=desired))
        records[desired["update_policy"]] = next(o["desired"] for o in ops if o["kind"] == planner.CONFIG_KIND)
    revision = {k: planner.REVISIONS[0][k] for k in ("id", "unit_sha256", "state_schema_version")}
    full_locks = {"dir": True, "components": components}
    full_subtrees = {name: list(components) for name in ("system", "seat-1000", "seat-1001")}
    hostile = [None, {"ok": False}, {"state": "retired"}, "retire everything", {"invariants": {"state": "failed", "results": []}}]
    planned = refused = 0
    for marker in ("absent", "current", "stale"):
        for locks in (None, {"dir": True, "components": []}, full_locks):
            for gates in (False, True):
                for subtrees, config in (
                    ({}, None), ({}, records["auto"]), ({"system": []}, records["manual"]),
                    (full_subtrees, records["auto"]), ({"system": ["zz"]}, None), (full_subtrees, dict(records["auto"], schema="x")),
                ):
                    for rev in (None, revision, dict(revision, id="rev-9")):
                        for verify_result in hostile:
                            request = _request(planner, marker=marker, locks=locks, gates=gates, subtrees=subtrees,
                                               config=config, revision=rev, verify_result=verify_result)
                            try:
                                ops = planner.plan_repair(request)
                            except planner.PlanRefused:
                                refused += 1
                                continue
                            planned += 1
                            if marker == "absent":
                                assert ops == []
                            for op in ops:
                                assert op["kind"] in (planner.LOCKS_KIND, planner.GATES_KIND, planner.CONFIG_KIND)
                                assert op["kind"] != planner.MARKER_KIND and op["target"] not in (planner.MARKER_TARGET, planner.REVISION_TARGET)
                                assert "state" not in op["desired"] and "gate" not in op
                                assert op["provenance"]["leg"] == "repair" and op["privilege"] == "root"
                            if marker == "current" and config is not None:
                                for op in ops:
                                    if op["kind"] == planner.CONFIG_KIND:
                                        assert op["desired"]["update_policy"] == config["update_policy"]
    assert planned > 100 and refused > 100  # both branches of the grid were exercised
    # the observation decides: a failed verify result does not buy an extra op on a converged engine
    converged = _request(planner, locks=full_locks, subtrees=full_subtrees, config=records["auto"])
    assert planner.plan_repair(dict(converged, verify_result={"ok": False})) == planner.plan_repair(converged) == []


def test_a_failed_repair_halts_and_rolls_back_byte_identical(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = configured(tmp_path, repo)
    add_component(repo)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    before = footprint(eng2)
    plan = repair_plan(eng2)
    record_op = _ops(plan)[-1]
    assert record_op.kind == "engine.config-record.write" and len(_ops(plan)) == 5  # leaf, system, seat-1000, seat-1001, record
    eng2.backend.faults.fail = {record_op.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng2.apply("repair", "system", CID, plan_digest=plan.digest)
    assert footprint(eng2) != before  # the earlier ops landed
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    assert footprint(eng2) == before
    assert coordinator.read_claim(eng2.backend.gates_root, "sim", CID) is None


@pytest.mark.parametrize("point", KILL_POINTS)
def test_repair_kill_then_reconcile_then_rollback_restores_the_preimage(tmp_path, point):
    repo = fixture_repo(tmp_path)
    eng = configured(tmp_path, repo)
    add_component(repo)
    eng1 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    before = footprint(eng1)
    plan = repair_plan(eng1)
    mid = next(op for op in _ops(plan) if op.target == "gates:subtree:system")  # a mid-plan op: later ops remain
    assert _ops(plan)[-1].target == "config:record" and mid is not _ops(plan)[-1]
    eng1.backend.faults.kill = (mid.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng1.apply("repair", "system", CID, plan_digest=plan.digest)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    settled = eng2.reconcile_run(run_id, executor_dead=True)
    assert settled.state == "HALTED"  # the plan was not finished, whichever side of the mid op the kill fell
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    assert footprint(eng2) == before
    assert coordinator.read_claim(eng2.backend.gates_root, "sim", CID) is None
    assert MK.read_marker(eng2.backend.postboot_marker_path) == MK.MarkerPresent(BOOT_A)


def test_repair_root_ops_are_refused_in_the_scheduled_context(tmp_path):
    repo = fixture_repo(tmp_path)
    configured(tmp_path, repo)
    add_component(repo)  # a non-empty plan: root engine ops
    assert _ops(repair_plan(Engine.from_checkout(tmp_path / "sim", repo_root=repo)))
    for kind in ("scheduled", "daemon"):
        eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo, context=InvocationContext(kind))
        with pytest.raises(EngineRefusal, match="context-refused"):
            repair_plan(eng)


def test_the_contract_declares_repair_and_the_registry_gap_is_gone():
    path = COMPONENTS / "germination-engine.yaml"
    contract = load_contract(path, load_op_registry())
    assert set(contract.legs) == {"install", "configure", "update", "remove", "repair", "verify"}
    assert contract.legs["repair"] is not None and "plan_repair" in str(contract.legs["repair"])
    body = yaml.safe_load(path.read_text(encoding="utf-8"))["component"]
    assert body["legs"]["repair"] == "plan_repair" and body["contract_digest"] == compute_contract_digest(path)
    doc = yaml.safe_load((REPO_ROOT / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    [row] = [r for r in doc["systems"] if r.get("id") == CID]
    assert "plan_repair" not in row["adoption_gaps"] and set(row["adoption_gaps"]) == {"adoption_evidence.emitter"}
    assert row["contract"]["digest"] == compute_contract_digest(path)
    text = " ".join(path.read_text(encoding="utf-8").replace("#", " ").split())
    assert "GE-11 stays degraded after a repair-only recovery" in text
    from tools.germinate.registry.validate import EXTERNAL_UNRESOLVED_WARN, errors, validate_repo

    # The echo row is an external pin with no resolver here: warn mode downgrades ONLY that
    # unresolved finding (pin checks stay errors), so this asserts this row, not the fetch (T-6577).
    assert errors(validate_repo(REPO_ROOT, external_unresolved=EXTERNAL_UNRESOLVED_WARN)) == []
