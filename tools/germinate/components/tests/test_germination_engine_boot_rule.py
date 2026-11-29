"""T-6466 Change A: the boot-aware marker rule in ``EngineBootstrapSim.can_rollback`` (Recovery D15 2026-11-10, conditions a-e).

A marker the postboot service (or an operator) re-made for the CURRENT boot is left in place by a rollback when the marker op
recorded a DIFFERENT boot id: classified "not-applied". Everything else stays "drifted": same boot, a missing recorded boot id,
a marker whose bytes are not exactly what ``write_marker`` writes for the current boot, a symlink, an unreadable boot id.
Every test runs on a tmp_path stand-in (simulated backend only; nothing touches a live host).
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine.backend import SimulatedKill
from tools.germinate.engine.executor import Engine
from tools.germinate.engine.operation import operation_from_json_obj
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.postboot import marker as MK
from tools.germinate.registry.contract_digest import compute_contract_digest
from tools.germinate.planner_sandbox.postboot.exceptions import PrimitiveUnavailable

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = (
    "germination-engine.yaml", "germination-engine.py", "germination-engine_handlers.py",
    "germination_engine_model.py", "germination_engine_marker.py", "germination_engine_observation.py",
    "germination_engine_operations.py", "germination-engine.invariants.yaml",
)
CID = "germination-engine"
BOOT_A = "00000000-0000-4000-8000-00000000000a"
BOOT_B = "00000000-0000-4000-8000-00000000000b"
KIND = "engine.postboot-marker.write"


def fixture_repo(tmp_path):
    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(comp / "germination-engine.yaml"))])
    roles = {"role-a": {"account": "alice", "identity": {"uid": 1000}}}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": "inst-0"}, "roles": roles}), encoding="utf-8")
    return repo


def cold(tmp_path, boot=BOOT_A):
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=fixture_repo(tmp_path))
    eng.backend.simulate_boot(boot)
    return eng


def marker_op(eng):
    plan = eng.plan("install", "system", CID, bootstrap=True)
    op = plan.nodes[0].operations[-1]
    assert op.kind == KIND
    return plan, op


def rig(tmp_path):
    """(handler, mutation of the bootstrap marker op, marker path, backend) on a cold host at BOOT_A."""

    eng = cold(tmp_path)
    _plan, op = marker_op(eng)
    handler = eng.backend.handler(KIND)
    mutation = handler.rollback_intent(op.to_install_operation())
    return handler, mutation, eng.backend.postboot_marker_path, eng.backend


def body(boot, **over):
    doc = {"marker_version": MK.CURRENT_MARKER_VERSION, "boot_id": boot}
    doc.update(over)
    return json.dumps(doc)


def put(path, text):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_the_recorded_boot_id_rides_in_the_mutation_before_mapping(tmp_path):
    _handler, mutation, _path, _backend = rig(tmp_path)
    assert mutation.before["boot_id"] == BOOT_A and "snapshot" in mutation.before


def test_the_recorded_boot_id_round_trips_through_the_wal_intent_and_the_receipt(tmp_path):
    eng = cold(tmp_path)
    plan, op = marker_op(eng)
    # intent only: a kill after the intent was written, before the effect and receipt
    eng.backend.faults.kill = (op.operation_id, "after-intent")
    with pytest.raises(SimulatedKill):
        eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=tmp_path / "repo")
    from tools.germinate.planner_sandbox.admission import coordinator

    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    store, tup = eng2._find_run(run_id)
    with store.open(tup) as handle:
        wal = handle.wal()
        [raw] = [o for o in handle.read_plan()["node"]["operations"] if o["kind"] == KIND]
        from_intent = eng2._mutation_for_rollback(wal, operation_from_json_obj(raw))
    assert from_intent is not None and from_intent.before["boot_id"] == BOOT_A
    # receipt: a clean run (a fresh host)
    eng3 = cold(tmp_path / "second")
    plan3, op3 = marker_op(eng3)
    [outcome] = eng3.apply("install", "system", CID, plan_digest=plan3.digest, bootstrap=True)
    store, tup = eng3._find_run(outcome.run_id)
    with store.open(tup) as handle:
        wal = handle.wal()
        [raw] = [o for o in handle.read_plan()["node"]["operations"] if o["kind"] == KIND]
        from_receipt = eng3._mutation_for_rollback(wal, operation_from_json_obj(raw))
    assert from_receipt.before["boot_id"] == BOOT_A


def test_boot_aware_rule_positive_control_and_detail_string(tmp_path):
    handler, mutation, path, backend = rig(tmp_path)
    backend.simulate_boot(BOOT_B)  # a reboot: the postboot service re-made the marker for the new boot
    put(path, body(BOOT_B))
    result = handler.can_rollback(mutation)
    assert (result.ok, result.classification) == (True, "not-applied")


def test_boot_aware_rule_detail_string(tmp_path):
    handler, mutation, path, backend = rig(tmp_path)
    backend.simulate_boot(BOOT_B)
    put(path, body(BOOT_B))
    assert handler.can_rollback(mutation).detail == (
        f"marker current for boot {BOOT_B}, op recorded under boot {BOOT_A}; left in place (written by postboot service or operator)"
    )


def test_boot_aware_rule_runs_after_the_preimage_and_owned_checks(tmp_path):
    handler, mutation, path, backend = rig(tmp_path)
    assert handler.can_rollback(mutation).classification == "not-applied"  # absent marker: the preimage
    assert handler.can_rollback(mutation).detail == "marker still at its preimage"
    put(path, body(BOOT_A))
    assert (handler.can_rollback(mutation).classification, handler.can_rollback(mutation).detail) == ("owned", "marker at this op's value")
    backend.simulate_boot(BOOT_B)  # the op's own value, but the boot moved on: still "owned" (the earlier check wins, rule never shadows it)
    assert handler.can_rollback(mutation).classification == "owned"


def test_boot_aware_rule_same_boot_drift_stays_drifted(tmp_path):
    handler, mutation, path, _backend = rig(tmp_path)
    for text in (body(BOOT_A, extra="x"), body(BOOT_B), body(BOOT_B, extra="x"), "{}", "garbage"):
        put(path, text)  # same boot (BOOT_A): even a perfectly formed marker for ANOTHER boot is drift, not "re-made for this boot"
        result = handler.can_rollback(mutation)
        assert (result.ok, result.classification) == (False, "drifted"), text


def _variants(path):
    def extra_key():
        put(path, body(BOOT_B, extra="x"))

    def whitespace():
        put(path, json.dumps({"marker_version": MK.CURRENT_MARKER_VERSION, "boot_id": BOOT_B}, indent=1))

    def older_version():
        put(path, json.dumps({"marker_version": MK.CURRENT_MARKER_VERSION - 1, "boot_id": BOOT_B}))

    def trailing_newline():
        put(path, body(BOOT_B) + "\n")

    def symlink():
        target = path.parent / "elsewhere"
        target.write_text(body(BOOT_B), encoding="utf-8")
        os.symlink(target, path)

    def directory():
        path.mkdir()

    return {"extra-key": extra_key, "whitespace": whitespace, "older-version": older_version, "trailing-newline": trailing_newline,
            "symlink": symlink, "directory": directory}


@pytest.mark.parametrize("variant", ["extra-key", "whitespace", "older-version", "trailing-newline", "symlink", "directory"])
def test_boot_aware_rule_cross_boot_tampered_body_is_drifted(tmp_path, variant):
    handler, mutation, path, backend = rig(tmp_path)
    backend.simulate_boot(BOOT_B)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _variants(path)[variant]()
    try:
        result = handler.can_rollback(mutation)
    except Exception:  # noqa: BLE001 -- the preimage read of a non-regular file refuses outright: also not "not-applied"
        return
    assert (result.ok, result.classification) == (False, "drifted")


def test_boot_aware_rule_missing_recorded_boot_id_is_drifted(tmp_path):
    handler, mutation, path, backend = rig(tmp_path)
    backend.simulate_boot(BOOT_B)
    put(path, body(BOOT_B))
    older = replace(mutation, before={"snapshot": mutation.before["snapshot"]})  # a record written before this rule existed
    assert handler.can_rollback(older).classification == "drifted"
    empty = replace(mutation, before={"snapshot": mutation.before["snapshot"], "boot_id": ""})
    assert handler.can_rollback(empty).classification == "drifted"
    assert handler.can_rollback(mutation).classification == "not-applied"  # and the control still passes


@pytest.mark.parametrize("failure", ["primitive-unavailable", "oserror", "valueerror", "missing-file"])
def test_boot_aware_rule_unreadable_boot_id_is_drifted(tmp_path, monkeypatch, failure):
    handler, mutation, path, backend = rig(tmp_path)
    backend.simulate_boot(BOOT_B)
    put(path, body(BOOT_B))
    assert handler.can_rollback(mutation).classification == "not-applied"
    if failure == "missing-file":
        backend.boot_id_path.unlink()
    else:
        exc = {"primitive-unavailable": PrimitiveUnavailable("boot-id", "boom"), "oserror": OSError("boom"), "valueerror": ValueError("boom")}[failure]

        def broken(*_a, **_k):
            raise exc

        monkeypatch.setattr(MK, "current_boot_id", broken)
    result = handler.can_rollback(mutation)
    assert (result.ok, result.classification) == (False, "drifted")


def test_boot_aware_rule_retire_shape_leaves_a_remade_marker_and_keeps_the_same_boot_drift(tmp_path):
    handler, mutation, path, backend = rig(tmp_path)
    was = {"state": "present", "body": body(BOOT_A)}
    snap = json.dumps({"retire": True, "was": was}, sort_keys=True, separators=(",", ":"))
    retire = replace(mutation, before={"snapshot": snap, "boot_id": BOOT_A}, after_fingerprint=json.dumps({"retired": True}))
    put(path, body(BOOT_A, extra="x"))  # drift on the same boot
    assert handler.can_rollback(retire).classification == "drifted"
    backend.simulate_boot(BOOT_B)
    put(path, body(BOOT_B))
    result = handler.can_rollback(retire)
    assert (result.ok, result.classification) == (True, "not-applied")
    put(path, body(BOOT_B, extra="x"))
    assert handler.can_rollback(retire).classification == "drifted"
