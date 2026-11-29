"""T-5106 T4: the germination-engine update path (staged candidate, operator-gated cutover, D-Y any-component refusal).

Every test runs on a tmp_path stand-in: a temporary checkout holding COPIES of the component files, a second
declared framework revision (rev-2, appended to the COPIED planner's table at its REVISIONS-END marker; the real
table holds only rev-1) and a simulated host. Only ``test_real_*`` read the real repo (read-only). Nothing here
touches a live host: the handler binds only to the simulated backend.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tools.germinate.cli import main
from tools.germinate.engine import bootstrap as B
from tools.germinate.engine import context as CTX
from tools.germinate.engine.backend import KILL_POINTS, SimulatedKill
from tools.germinate.engine.contract import load_contract
from tools.germinate.engine.context import InvocationContext
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.op_registry import ENGINE_KINDS, load_op_registry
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
CID = "germination-engine"
OTHER = "comp-a"
BOOT_A = "00000000-0000-4000-8000-00000000000a"
GATE = "engine-update-cutover"
STAGED2 = "/var/lib/germinate/engine/staging/rev-2/germinate-postboot.service"
REV2_ROW = (
    '{"id": "rev-2", "unit_source": "%s", "unit_sha256": "%s", "state_schema_version": 2},\n    # REVISIONS-END' % (REV2_REL, REV2_SHA)
)
SEATS = {"role-a": ("alice", 1000), "role-b": ("bob", 1001)}
UPDATE_OPS = frozenset({"atomic-write", "engine.config-record.write"})


# --- fixtures ------------------------------------------------------------------------------------------


def _other_ops():
    """comp-a: three ops, the third opted into rollback-on-halt (the natural ROLLBACK_INCOMPLETE recipe)."""

    return [
        H.dir_op("op-1", "/srv/k", owner="sim"),
        H.file_op("op-2", "/srv/k/a.conf", "x\n"),
        H.file_op("op-3", "/srv/k/b.conf", "y\n", rollback_on_halt=True),
    ]


def fixture_repo(tmp_path, *, rev2=True):
    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    unit_dir = repo / "tools" / "systemd" / "system"
    unit_dir.mkdir(parents=True)
    shutil.copy(REPO_ROOT / UNIT_REL, repo / UNIT_REL)
    if rev2:
        (repo / REV2_REL).write_text(REV2_TEXT, encoding="utf-8")
        planner = comp / "germination-engine.py"
        planner.write_text(planner.read_text(encoding="utf-8").replace("# REVISIONS-END", REV2_ROW), encoding="utf-8")
    engine_digest = H.repin_contract(repo, CID)
    _p, other_digest = H.write_contract(repo, OTHER, ops={"install": _other_ops()})
    H.make_checkout(repo, [H.row(CID, engine_digest), H.row(OTHER, other_digest)])
    roles = {role: {"account": acct, "identity": {"uid": uid}} for role, (acct, uid) in SEATS.items()}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": "inst-0"}, "roles": roles}), encoding="utf-8")
    return repo


def warm(tmp_path, repo=None, **kwargs):
    """A bootstrapped host (C3 met by the engine's own install), at the baseline revision."""

    repo = repo or fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo, **kwargs)
    eng.backend.simulate_boot(BOOT_A)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    return eng


def _ops(plan):
    return plan.nodes[0].operations


def plan_update(eng, frm="rev-1", to="rev-2", desired=None):
    return eng.plan("update", "system", CID, desired=desired, source_revs=(frm, to))


def run_update(eng, frm="rev-1", to="rev-2", *, desired=None, accept=None):
    plan = plan_update(eng, frm, to, desired)
    out = eng.apply("update", "system", CID, plan_digest=plan.digest, desired=desired, source_revs=(frm, to), accept_gates=accept)
    return plan, out


def stage(eng, desired=None):
    return run_update(eng, desired=desired)


def observed(eng):
    return eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS) | {"atomic-write"})


def revision(eng):
    return observed(eng)[CID]["revision"]


def staged_entry(eng, path=STAGED2):
    return eng.backend.entry(path)


def load_planner(repo=None):
    path = (repo / "tools" / "germinate" / "components" if repo else COMPONENTS) / "germination-engine.py"
    spec = importlib.util.spec_from_file_location("_t4_planner_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hold_claim(eng, component=OTHER, run_id="0" * 26):
    coordinator.bootstrap_component(eng.backend.gates_root, "sim", component)
    coordinator.claim(eng.backend.gates_root, "sim", component, run_id=run_id, scope="system", uid=os.getuid(), verb="apply")
    return run_id


def stuck_other(eng):
    """Natural recipe (test_remove_takeover): comp-a's install HALTs at op-3 and its auto-rollback cannot undo op-1."""

    eng.backend.faults.fail = {"op-3"}
    eng.backend.faults.rollback_fail = {"op-1"}
    plan = eng.plan("install", "system", OTHER)
    with pytest.raises(EngineRefusal) as info:
        eng.apply("install", "system", OTHER, plan_digest=plan.digest)
    assert info.value.code == "halted"
    eng.backend.faults.fail = set()
    eng.backend.faults.rollback_fail = set()
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", OTHER)["run_id"]
    return run_id


def _run_record(eng, run_id):
    store, tup = eng._find_run(run_id)
    return store, tup


def req(*, revision=None, files=None, holds=(), stuck=(), error=None, config=None, desired=None, frm="rev-1", to="rev-2"):
    """A synthetic planner request over a healthy, bootstrapped engine observation."""

    return {
        "desired": desired or {},
        "source_rev_from": frm,
        "source_rev_to": to,
        "observed": {
            CID: {
                "boot_id": BOOT_A, "marker": {"state": "current", "boot_id": BOOT_A}, "locks": {"dir": True, "components": [CID]},
                "gates_tree": True, "config": config, "revision": revision,
                "component_holds": list(holds), "rollback_incomplete": list(stuck), "holds_error": error,
            },
            "installer-files": {"entries": files or {}},
        },
    }


def file_entry(text):
    raw = text.encode()
    return {"state": "file", "content_b64": base64.b64encode(raw).decode(), "fingerprint": hashlib.sha256(raw).hexdigest(), "mode": "0644"}


REC1 = {"id": "rev-1", "unit_sha256": "b2f43f1ca5c20400d07e26deec9c477f0ed779a598bd01c2d3df659a8dd5d733", "state_schema_version": 1}
REC2 = {"id": "rev-2", "unit_sha256": REV2_SHA, "state_schema_version": 2}


# --- requirement 1: the revision model and the convergence ------------------------------------------------


def test_real_rev1_matches_the_host_substrate_unit_pin_and_the_source_bytes():
    planner = load_planner()
    [row] = planner.REVISIONS
    assert row["id"] == "rev-1" and row["state_schema_version"] == 1 and row["unit_source"] == UNIT_REL
    manifest = yaml.safe_load((COMPONENTS / "host-substrate.manifest.yaml").read_text(encoding="utf-8"))
    pins = [v for k, v in _walk(manifest) if k == "germinate-postboot.service"]
    assert pins and all(p.get("sha256") == row["unit_sha256"] for p in pins if isinstance(p, dict) and "sha256" in p)
    assert hashlib.sha256((REPO_ROOT / UNIT_REL).read_bytes()).hexdigest() == row["unit_sha256"]
    for r in planner.REVISIONS:
        assert re.match(r"^[a-z0-9][a-z0-9.-]{0,31}$", r["id"])
    assert "# REVISIONS-END" in (COMPONENTS / "germination-engine.py").read_text(encoding="utf-8")


def _walk(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_stage_then_cutover_converges_then_the_rerun_is_empty(tmp_path):
    eng = warm(tmp_path)
    assert revision(eng) is None  # unrecorded = baseline rev-1
    plan, [outcome] = stage(eng)
    [op] = _ops(plan)
    assert op.kind == "atomic-write" and op.privilege == "seat" and op.target == STAGED2 and op.gate is None
    assert outcome.state == "SATISFIED" and revision(eng) is None  # staging moves no revision
    assert base64.b64decode(staged_entry(eng)["content_b64"]).decode() == REV2_TEXT
    plan, [outcome] = run_update(eng, accept=frozenset())
    [op] = _ops(plan)
    assert op.kind == "engine.config-record.write" and op.privilege == "root" and op.gate == GATE
    assert outcome.state == "SATISFIED" and revision(eng) == REC2
    plan, [outcome] = run_update(eng)  # converged: nothing to plan, nothing to answer
    assert _ops(plan) == () and outcome.state == "SATISFIED"
    assert plan_update(eng, "rev-2", "rev-2").nodes[0].operations == ()


def test_the_update_plan_never_mixes_stage_and_cutover(tmp_path):
    eng = warm(tmp_path)
    [op] = _ops(plan_update(eng))
    assert op.kind == "atomic-write"
    stage(eng)
    [op] = _ops(plan_update(eng))
    assert op.kind == "engine.config-record.write"


def test_an_unknown_future_target_revision_is_refused_before_any_mutation(tmp_path):
    eng = warm(tmp_path)
    before = (revision(eng), staged_entry(eng))
    with pytest.raises(EngineRefusal, match="plan-refused.*rev-9.*known framework revision"):
        plan_update(eng, "rev-1", "rev-9")
    with pytest.raises(EngineRefusal, match="plan-refused.*rev-0.*known framework revision"):
        plan_update(eng, "rev-0", "rev-2")
    assert (revision(eng), staged_entry(eng)) == before
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None


def test_the_real_table_refuses_rev2_it_does_not_know(tmp_path):
    repo = fixture_repo(tmp_path, rev2=False)
    eng = warm(tmp_path, repo)
    with pytest.raises(EngineRefusal, match="plan-refused.*rev-2.*known framework revision"):
        plan_update(eng)
    assert _ops(plan_update(eng, "rev-1", "rev-1")) == ()


def test_both_revisions_are_required_and_from_must_match_the_observed_one(tmp_path):
    planner = load_planner(fixture_repo(tmp_path))
    for frm, to in ((None, "rev-2"), ("rev-1", None), ("", "rev-2"), ("rev-1", "")):
        with pytest.raises(planner.PlanRefused, match="both source_rev_from and source_rev_to"):
            planner.plan_update(req(frm=frm, to=to))
    with pytest.raises(planner.PlanRefused, match="not the observed revision 'rev-1'"):
        planner.plan_update(req(frm="rev-2", to="rev-2"))
    with pytest.raises(planner.PlanRefused, match="not the observed revision 'rev-2'"):
        planner.plan_update(req(revision=REC2, frm="rev-1", to="rev-1"))
    assert planner.plan_update(req(revision=REC2, frm="rev-1", to="rev-2")) == []  # converged: an identical rerun is empty


def test_an_unknown_or_forged_observed_revision_is_refused(tmp_path):
    planner = load_planner(fixture_repo(tmp_path))
    for record in (
        dict(REC1, id="rev-7"), dict(REC1, unit_sha256="0" * 64), dict(REC1, state_schema_version=9),
    ):
        with pytest.raises(planner.PlanRefused, match="not a known revision"):
            planner.plan_update(req(revision=record))
    for record in ({"id": "rev-1"}, "rev-1", dict(REC1, extra="x"), dict(REC1, state_schema_version=True)):
        with pytest.raises(planner.PlanRefused, match="revision record observation refused"):
            planner.plan_update(req(revision=record))


def test_a_downgrade_is_refused(tmp_path):
    eng = warm(tmp_path)
    stage(eng)
    run_update(eng, accept=frozenset())
    with pytest.raises(EngineRefusal, match="plan-refused.*downgrade 'rev-2' -> 'rev-1'"):
        plan_update(eng, "rev-2", "rev-1")
    assert revision(eng) == REC2


def test_a_lower_schema_target_is_a_downgrade_even_if_listed_later(tmp_path):
    repo = fixture_repo(tmp_path)
    planner_path = repo / "tools" / "germinate" / "components" / "germination-engine.py"
    row = '{"id": "rev-3", "unit_source": "%s", "unit_sha256": "%s", "state_schema_version": 1},\n    # REVISIONS-END' % (REV2_REL, REV2_SHA)
    planner_path.write_text(planner_path.read_text(encoding="utf-8").replace("# REVISIONS-END", row), encoding="utf-8")
    planner = load_planner(repo)
    with pytest.raises(planner.PlanRefused, match="downgrade 'rev-2' -> 'rev-3'"):
        planner.plan_update(req(revision=REC2, frm="rev-2", to="rev-3"))


def test_a_unit_source_that_does_not_match_the_table_is_refused(tmp_path):
    repo = fixture_repo(tmp_path)
    (repo / REV2_REL).write_text(REV2_TEXT + "# drift\n", encoding="utf-8")
    eng = warm(tmp_path, repo)
    with pytest.raises(EngineRefusal, match="plan-refused.*does not match the declared sha256"):
        plan_update(eng)
    (repo / REV2_REL).unlink()
    with pytest.raises(EngineRefusal, match="plan-refused.*unreadable"):
        plan_update(eng)


def test_a_candidate_staged_with_other_bytes_is_refused_and_never_overwritten(tmp_path):
    eng = warm(tmp_path)
    eng.backend.seed_file(STAGED2, "attacker bytes\n")
    with pytest.raises(EngineRefusal, match="plan-refused.*not the declared unit"):
        plan_update(eng)
    with pytest.raises(EngineRefusal, match="plan-refused.*not the declared unit"):
        plan_update(eng, desired={"update_trigger": "scheduled"})
    assert base64.b64decode(staged_entry(eng)["content_b64"]).decode() == "attacker bytes\n"
    assert revision(eng) is None


def test_a_forged_fingerprint_does_not_hide_wrong_bytes(tmp_path):
    planner = load_planner(fixture_repo(tmp_path))
    entry = file_entry("other bytes\n")
    entry["fingerprint"] = REV2_SHA  # the recorded fingerprint lies; the bytes decide
    with pytest.raises(planner.PlanRefused, match="not the declared unit"):
        planner.plan_update(req(files={STAGED2: entry}))
    with pytest.raises(planner.PlanRefused, match="not a regular staged file"):
        planner.plan_update(req(files={STAGED2: {"state": "directory"}}))
    with pytest.raises(planner.PlanRefused, match="no installer-files observation"):
        bad = req()
        del bad["observed"]["installer-files"]
        planner.plan_update(bad)


def test_tampered_staged_bytes_after_the_cutover_plan_never_move_the_revision(tmp_path):
    """E2: the root side re-checks the staged fingerprint at preflight, so bytes swapped after planning refuse the cutover."""

    eng = warm(tmp_path)
    stage(eng)
    plan = plan_update(eng)
    real_preflight = eng.backend.preflight

    def tamper_then_preflight(op):
        eng.backend.seed_file(STAGED2, "tampered after the plan\n")
        return real_preflight(op)

    eng.backend.preflight = tamper_then_preflight
    with pytest.raises(EngineRefusal, match="halted.*staged candidate"):
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"), accept_gates=frozenset())
    assert revision(eng) is None


def test_the_handler_rechecks_the_staged_bytes_at_preflight_and_at_execute(tmp_path):
    eng = warm(tmp_path)
    stage(eng)
    [op] = _ops(plan_update(eng))
    inst = op.to_install_operation()
    handler = eng.backend.handler("engine.config-record.write")
    assert eng.backend.preflight(inst).ok
    eng.backend.seed_file(STAGED2, "tampered\n")
    pre = eng.backend.preflight(inst)
    assert not pre.ok and pre.classification == "refused" and "does not match the declared unit sha256" in pre.detail
    from tools.persona_installer import OperationFailed

    with pytest.raises(OperationFailed, match="does not match the declared unit sha256"):
        eng.backend.execute(inst)  # execute re-checks too: the window between preflight and execute is closed
    assert handler._revision is None
    eng.backend.seed_file(STAGED2, REV2_TEXT)
    assert eng.backend.preflight(inst).ok


def test_a_removed_staged_file_refuses_the_cutover_preflight(tmp_path):
    eng = warm(tmp_path)
    stage(eng)
    [op] = _ops(plan_update(eng))
    inst = op.to_install_operation()
    entries = eng.backend.handler("atomic-write")._sim.entries
    del entries[STAGED2]
    pre = eng.backend.preflight(inst)
    assert not pre.ok and "is not a staged file" in pre.detail


# --- requirement 2: D-Y, any component ------------------------------------------------------------------


def test_any_components_claim_refuses_the_update_naming_it(tmp_path):
    eng = warm(tmp_path)
    run_id = hold_claim(eng)
    with pytest.raises(EngineRefusal, match=rf"plan-refused.*D-Y.*component {OTHER} holds a claim \(run {run_id}\)"):
        plan_update(eng)
    assert staged_entry(eng) is None and revision(eng) is None


def test_an_unreadable_claim_counts_as_a_hold(tmp_path):
    eng = warm(tmp_path)
    coordinator.bootstrap_component(eng.backend.gates_root, "sim", OTHER)
    claim = eng.backend.gates_root / "sim" / OTHER / "_component_gate.claim"
    claim.write_text("not json", encoding="utf-8")
    with pytest.raises(EngineRefusal, match=rf"plan-refused.*component {OTHER} holds an unreadable claim"):
        plan_update(eng)
    claim.write_text("null", encoding="utf-8")
    with pytest.raises(EngineRefusal, match="plan-refused.*unreadable claim"):
        plan_update(eng)


def test_a_rollback_incomplete_run_of_any_component_refuses_the_update(tmp_path):
    eng = warm(tmp_path)
    run_id = stuck_other(eng)
    with pytest.raises(EngineRefusal, match=rf"plan-refused.*D-Y"):
        plan_update(eng)
    obs = observed(eng)[CID]
    assert [(r["component"], r["run_id"]) for r in obs["rollback_incomplete"]] == [(OTHER, run_id)]
    assert [h["component"] for h in obs["component_holds"]] == [OTHER]
    # release the claim: the record alone (a rollback_incomplete run without a claim) still refuses
    coordinator.release(eng.backend.gates_root, "sim", OTHER, expected_run_id=run_id)
    obs = observed(eng)[CID]
    assert obs["component_holds"] == [] and len(obs["rollback_incomplete"]) == 1
    with pytest.raises(EngineRefusal, match=rf"plan-refused.*component {OTHER} has rollback_incomplete run {run_id}"):
        plan_update(eng)


def test_a_superseded_rollback_incomplete_run_is_not_counted(tmp_path):
    eng = warm(tmp_path)
    run_id = stuck_other(eng)
    coordinator.release(eng.backend.gates_root, "sim", OTHER, expected_run_id=run_id)
    store, tup = _run_record(eng, run_id)
    with store.open(tup) as handle:
        marker = dict(handle.read_record()["rollback_incomplete"])
        marker.update(superseded_by="1" * 26, supersession_state="pending", superseded_at="2026-11-10T00:00:00Z")
        handle.update(rollback_incomplete=marker)
    assert observed(eng)[CID]["rollback_incomplete"] == []
    assert _ops(plan_update(eng))[0].kind == "atomic-write"


def test_a_record_only_rollback_incomplete_run_in_a_seat_store_refuses(tmp_path):
    eng = warm(tmp_path)
    planner = load_planner(fixture_repo(tmp_path / "p"))
    stuck = [{"component": "harness-manager", "run_id": "R" * 26, "scope": "seat-alice"}]
    with pytest.raises(planner.PlanRefused, match="component harness-manager has rollback_incomplete run"):
        planner.plan_update(req(stuck=stuck))
    assert observed(eng)[CID]["holds_error"] is None


def test_an_unlistable_hold_view_fails_closed(tmp_path):
    planner = load_planner(fixture_repo(tmp_path))
    with pytest.raises(planner.PlanRefused, match="could not be enumerated"):
        planner.plan_update(req(error="run record X unreadable"))
    bad = req()
    del bad["observed"][CID]["component_holds"]
    with pytest.raises(planner.PlanRefused, match="component-hold observation refused"):
        planner.plan_update(bad)
    with pytest.raises(planner.PlanRefused, match="component-hold observation refused"):
        planner.plan_update(req(holds=["nope"]))


def test_the_engines_own_claim_is_no_false_positive_and_a_converged_rerun_ignores_holds(tmp_path):
    eng = warm(tmp_path)
    # while the engine's own stage run is mid-flight its claim exists; the cutover preflight must not read it as a hold
    stage(eng)
    [op] = _ops(plan_update(eng))
    hold_claim(eng, component=CID)  # a claim on the engine's own leaf
    obs = observed(eng)[CID]
    assert obs["component_holds"] == [] and obs["holds_error"] is None
    assert eng.backend.preflight(op.to_install_operation()).ok
    coordinator.release(eng.backend.gates_root, "sim", CID, expected_run_id="0" * 26)


def test_the_cutover_preflight_is_no_go_when_a_hold_appears_after_the_plan(tmp_path):
    eng = warm(tmp_path)
    stage(eng)
    [op] = _ops(plan_update(eng))
    inst = op.to_install_operation()
    assert eng.backend.preflight(inst).ok
    hold_claim(eng)
    pre = eng.backend.preflight(inst)
    assert not pre.ok and pre.classification == "refused" and f"{OTHER} holds a claim" in pre.detail
    with pytest.raises(EngineRefusal, match="plan-refused.*D-Y"):
        plan_update(eng)


def test_observe_with_holds_is_read_only(tmp_path):
    eng = warm(tmp_path)
    run_id = stuck_other(eng)
    before = H.tree_snapshot(eng.backend.root)
    first = observed(eng)[CID]
    second = observed(eng)[CID]
    assert first["component_holds"] == second["component_holds"] and first["rollback_incomplete"] == second["rollback_incomplete"]
    after = H.tree_snapshot(eng.backend.root)
    assert before == after
    assert coordinator.read_claim(eng.backend.gates_root, "sim", OTHER)["run_id"] == run_id


# --- requirement 3: scheduled stages only; the cutover is operator + gate ----------------------------------


def test_scheduled_trigger_stages_only_and_then_plans_nothing(tmp_path):
    eng = warm(tmp_path)
    sched = {"update_trigger": "scheduled"}
    [op] = _ops(plan_update(eng, desired=sched))
    assert op.kind == "atomic-write" and op.privilege == "seat" and op.gate is None
    stage(eng, desired=sched)
    assert staged_entry(eng) is not None
    assert _ops(plan_update(eng, desired=sched)) == ()  # staged: a scheduled run never plans the cutover
    assert revision(eng) is None


def test_a_scheduled_context_stage_is_admitted_and_its_cutover_is_context_refused(tmp_path):
    repo = fixture_repo(tmp_path)
    warm(tmp_path, repo)
    sched = Engine.from_checkout(tmp_path / "sim", repo_root=repo, context=InvocationContext("scheduled", "alice"))
    run_update(sched, desired={"update_trigger": "scheduled"})  # stage ops are non-root: admitted
    assert staged_entry(sched) is not None
    # the planner has no context (E4): an operator-trigger plan under the scheduled context carries the root cutover
    with pytest.raises(EngineRefusal, match="context-refused.*privilege root.*scheduled invocation context"):
        plan_update(sched)
    with pytest.raises(EngineRefusal, match="context-refused"):
        run_update(sched, accept=frozenset())
    assert revision(sched) is None
    assert (CTX.SCHEDULED, "staged-cutover", "root") not in CTX.ADMITTED
    assert (CTX.SCHEDULED, "staged-cutover", "seat") in CTX.ADMITTED


def test_an_operator_cutover_without_accepting_the_gate_is_refused_before_mutation(tmp_path):
    eng = warm(tmp_path)
    stage(eng)
    plan = plan_update(eng)
    snapshot = H.tree_snapshot(eng.backend.root)
    with pytest.raises(EngineRefusal) as info:
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"))
    assert info.value.code == "gate-unanswered" and GATE in info.value.message
    with pytest.raises(EngineRefusal) as info:  # naming some other gate does not answer this one
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"), accept_gates=frozenset({"other-gate"}))
    assert info.value.code == "gate-unanswered"
    assert revision(eng) is None and H.tree_snapshot(eng.backend.root) == snapshot  # no claim, no run, no write
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None


@pytest.mark.parametrize("accept", [frozenset(), frozenset({GATE})], ids=["accept-all", "accept-named"])
def test_an_operator_cutover_with_the_gate_accepted_converges(tmp_path, accept):
    eng = warm(tmp_path)
    stage(eng)
    plan, [outcome] = run_update(eng, accept=accept)
    assert outcome.state == "SATISFIED" and revision(eng) == REC2
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None


def test_the_cutover_is_the_only_root_and_the_only_gated_op_and_the_gate_is_operator_class(tmp_path):
    eng = warm(tmp_path)
    [stage_op] = _ops(plan_update(eng))
    assert stage_op.privilege == "seat" and stage_op.gate is None and stage_op.owner == CID
    assert stage_op.execution_scope == "staged-cutover"
    stage(eng)
    [cut] = _ops(plan_update(eng))
    assert cut.privilege == "root" and cut.gate == GATE and cut.execution_scope == "staged-cutover"
    contract = load_contract(COMPONENTS / "germination-engine.yaml", load_op_registry())
    assert contract.gates[GATE].approval_class == "operator" and not contract.gates[GATE].irreversible
    assert contract.reserved_authority == frozenset()


def test_update_policy_manual_refuses_the_scheduled_trigger_and_allows_the_operator(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm(tmp_path, repo)
    plan = eng.plan("configure", "system", CID, desired={"update_policy": "manual"})
    eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"update_policy": "manual"})
    with pytest.raises(EngineRefusal, match="plan-refused.*update_policy manual forbids a scheduled"):
        plan_update(eng, desired={"update_trigger": "scheduled"})
    assert _ops(plan_update(eng))[0].kind == "atomic-write"  # the operator may still stage under manual
    stage(eng)
    run_update(eng, accept=frozenset())
    assert revision(eng) == REC2


def test_update_policy_auto_allows_the_scheduled_trigger_and_a_bad_trigger_is_refused(tmp_path):
    eng = warm(tmp_path)
    plan = eng.plan("configure", "system", CID)
    eng.apply("configure", "system", CID, plan_digest=plan.digest)
    assert observed(eng)[CID]["config"]["update_policy"] == "auto"
    assert _ops(plan_update(eng, desired={"update_trigger": "scheduled"}))[0].kind == "atomic-write"
    with pytest.raises(EngineRefusal, match="inputs-refused.*update_trigger"):
        plan_update(eng, desired={"update_trigger": "whenever"})


# --- requirement 4: the engine never moves its own checkout -----------------------------------------------


FORBIDDEN_IMPORTS = {"subprocess", "git", "repo_reconciler", "pantheon_config_git", "os.system", "shutil"}


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            names |= {f"{node.module}.{a.name}" for a in node.names}
    return names


def test_static_no_checkout_kind_class_or_import_in_the_engine_component():
    contract = yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))["component"]
    kinds = {k for lst in contract["privilege"].values() for k in lst}
    assert kinds == set(ENGINE_KINDS) | {"atomic-write"}
    assert not any(k.startswith(("repo.", "pantheon-config.", "git.")) for k in kinds)
    for name in (
        "germination-engine.py", "germination-engine_handlers.py", "germination_engine_model.py",
        "germination_engine_marker.py", "germination_engine_observation.py", "germination_engine_operations.py",
    ):
        imported = _imports(COMPONENTS / name)
        leaks = {i for i in imported if i.split(".")[0] in FORBIDDEN_IMPORTS or "reconciler" in i or "pantheon_config" in i or "git_utils" in i}
        assert not leaks, (name, leaks)


def test_property_every_planned_kind_is_in_the_update_vocabulary_for_every_observation(tmp_path):
    planner = load_planner(fixture_repo(tmp_path))
    staged_ok = {STAGED2: file_entry(REV2_TEXT)}
    seen = set()
    for revision_rec in (None, REC1):
        for files in ({}, staged_ok):
            for trigger in ("operator", "scheduled"):
                for config in (None, {"update_policy": "auto"}, {"update_policy": "manual"}):
                    try:
                        ops = planner.plan_update(req(revision=revision_rec, files=files, desired={"update_trigger": trigger}, config=config))
                    except planner.PlanRefused:
                        continue
                    for op in ops:
                        seen.add(op["kind"])
                        assert op["kind"] in UPDATE_OPS
                        assert op["target"] == STAGED2 or op["target"] == "revision:record"
                        assert not op["target"].startswith(("/home", "/srv", "repo", "git"))
    assert seen == UPDATE_OPS  # both kinds are reachable; nothing else is


def test_behavioural_a_full_update_leaves_the_checkout_head_and_worktree_untouched(tmp_path):
    repo = fixture_repo(tmp_path)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    for argv in (
        ["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fixture"],
    ):
        subprocess.run(["git", "-C", str(repo), *argv], check=True, env=env)
    eng = warm(tmp_path, repo)
    plan_update(eng)  # the planner's own import caches exist before the snapshot

    def git(*argv):
        return subprocess.run(["git", "-C", str(repo), *argv], check=True, env=env, capture_output=True, text=True).stdout

    head, status = git("rev-parse", "HEAD"), git("status", "--porcelain", "--ignored")
    stage(eng)
    plan, _ = run_update(eng, accept=frozenset())
    assert revision(eng) == REC2
    assert git("rev-parse", "HEAD") == head and git("status", "--porcelain", "--ignored") == status
    kinds = set()
    for node in plan.nodes:
        kinds |= {op.kind for op in node.operations}
    assert kinds <= UPDATE_OPS
    receipts = json.dumps([p.read_text() for p in eng.backend.root.rglob("*") if p.is_file() and p.suffix in {".json", ".jsonl"}])
    assert "repo." not in receipts and "pantheon-config." not in receipts


# --- requirement 5: dark -----------------------------------------------------------------------------------


def test_a_cold_host_refuses_the_update_postboot_unmet(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.backend.simulate_boot(BOOT_A)  # no postboot marker: C3 unmet
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        plan_update(eng)


def test_the_bootstrap_flag_is_refused_for_update_and_the_exemption_stays_one_tuple(tmp_path):
    eng = warm(tmp_path)
    with pytest.raises(EngineRefusal):
        eng.plan("update", "system", CID, source_revs=("rev-1", "rev-2"), bootstrap=True)
    assert len(B.BOOTSTRAP_EXEMPTIONS) == 1
    assert not B.is_exempt("update", "system", CID, "operator") and B.is_exempt("install", "system", CID, "operator")


def test_the_handler_binds_only_to_the_simulated_backend():
    spec = importlib.util.spec_from_file_location("_t4_handlers_probe", COMPONENTS / "germination-engine_handlers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(ValueError, match="binds only to the simulated backend"):
        module.EngineBootstrapSim().bind_backend(object())


def _cli(repo, root, *argv):
    return main([*argv, "--simulated-host-root", str(root), "--repo-root", str(repo)])


def _result(out):
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return [line["result"] for line in lines if "result" in line][-1]


def test_cli_smoke_stage_cutover_and_the_live_refusal(tmp_path, capsys):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "clisim"
    assert main(["sim", "init", "--simulated-host-root", str(root), "--no-postboot"]) == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", "install", "--bootstrap", "--system", CID) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest) == 0
    capsys.readouterr()
    upd = ("update", "--system", CID, "--from-rev", "rev-1", "--to-rev", "rev-2")
    assert _cli(repo, root, "plan", *upd) == 0
    stage_digest = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", *upd, "--plan-digest", stage_digest) == 0
    [outcome] = _result(capsys.readouterr().out)
    assert outcome["state"] == "SATISFIED"
    assert _cli(repo, root, "plan", *upd) == 0
    cut_digest = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", *upd, "--plan-digest", cut_digest) == 1  # the operator gate is unanswered
    assert "gate-unanswered" in capsys.readouterr().err
    assert _cli(repo, root, "apply", *upd, "--plan-digest", cut_digest, "--accept-gates") == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", *upd) == 0  # converged
    ops = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"event": "plan.computed"' in line]
    assert ops[0]["nodes"] == [{"component": CID, "operations": []}]
    # a scheduled context refuses the cutover whole (an operator-trigger plan); --live is a usage error for update
    assert main(["apply", "update", "--system", CID, "--live", "--plan-digest", cut_digest]) != 0


def test_cli_scheduled_context_stages_and_refuses_the_cutover(tmp_path, capsys):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "clisim"
    assert main(["sim", "init", "--simulated-host-root", str(root)]) == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", "install", "--bootstrap", "--system", CID) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest) == 0
    capsys.readouterr()
    upd = ("update", "--system", CID, "--from-rev", "rev-1", "--to-rev", "rev-2", "--context", "scheduled", "--set", "update_trigger=scheduled")
    assert _cli(repo, root, "plan", *upd) == 0
    d = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", *upd, "--plan-digest", d) == 0
    capsys.readouterr()
    cut = ("update", "--system", CID, "--from-rev", "rev-1", "--to-rev", "rev-2", "--context", "scheduled")
    assert _cli(repo, root, "plan", *cut) == 1
    assert "context-refused" in capsys.readouterr().err


# --- crash and rollback ------------------------------------------------------------------------------------


@pytest.mark.parametrize("point", KILL_POINTS)
def test_stage_kill_then_reconcile_then_rollback_restores_the_absent_file(tmp_path, point):
    repo = fixture_repo(tmp_path)
    eng = warm(tmp_path, repo)
    plan = plan_update(eng)
    [op] = _ops(plan)
    eng.backend.faults.kill = (op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"))
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    settled = eng2.reconcile_run(run_id, executor_dead=True)
    if settled.state == "SATISFIED":
        assert staged_entry(eng2) is not None  # the kill came after the effect was recorded; nothing to undo
        return
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    entry = staged_entry(eng2)
    assert entry is None or entry.get("state") == "absent"
    assert revision(eng2) is None


@pytest.mark.parametrize("point", KILL_POINTS)
def test_cutover_kill_then_reconcile_then_rollback_restores_the_baseline_revision(tmp_path, point):
    repo = fixture_repo(tmp_path)
    eng = warm(tmp_path, repo)
    stage(eng)
    plan = plan_update(eng)
    [op] = _ops(plan)
    eng.backend.faults.kill = (op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"), accept_gates=frozenset())
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    settled = eng2.reconcile_run(run_id, executor_dead=True)
    if settled.state == "SATISFIED":
        with pytest.raises(EngineRefusal, match="rollback-refused"):
            eng2.rollback(run_id)
        assert revision(eng2) == REC2
        return
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    assert revision(eng2) is None  # the baseline
    assert staged_entry(eng2) is not None  # the staged candidate is not the cutover's to remove


def test_a_failed_cutover_halts_and_rolls_back_to_the_baseline(tmp_path):
    eng = warm(tmp_path)
    stage(eng)
    plan = plan_update(eng)
    [op] = _ops(plan)
    eng.backend.faults.fail = {op.operation_id}
    with pytest.raises(EngineRefusal) as info:
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"), accept_gates=frozenset())
    assert info.value.code == "halted" and revision(eng) is None


def test_revision_record_survives_a_reload_of_the_state_document(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm(tmp_path, repo)
    stage(eng)
    run_update(eng, accept=frozenset())
    fresh = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    assert revision(fresh) == REC2
    handler = fresh.backend.handler("engine.config-record.write")
    handler.load_state({"locks": None, "gates_tree": False})  # a T1..T3-shaped document has no revision
    assert handler._revision is None


# --- self-health -------------------------------------------------------------------------------------------


def test_verify_is_all_pass_after_an_update(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm(tmp_path, repo)
    plan = eng.plan("configure", "system", CID)
    eng.apply("configure", "system", CID, plan_digest=plan.digest)
    stage(eng)
    run_update(eng, accept=frozenset())
    assert revision(eng) == REC2
    [result] = eng.verify("system", CID)
    inv = result["invariants"]
    assert inv["state"] == "ready" and inv["ok"] is True and result["ok"] is True
    assert {r["status"] for r in inv["results"]} == {"pass"} and len(inv["results"]) == 12
