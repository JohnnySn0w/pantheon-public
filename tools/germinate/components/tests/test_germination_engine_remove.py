"""T-5106 T5: the germination-engine remove path (independent-agent decommission gate, no takeover, run-state tombstone).

Every test runs on a tmp_path stand-in: a temporary checkout holding COPIES of the component files and a simulated host.
Only ``test_real_*`` read the real repo (read-only). Nothing here touches a live host: the handler binds only to the
simulated backend. The grant source is the REAL ``ApprovalService`` over a tmp sqlite journal (in-process, no bus) with
the real ``PolicyApproverAuthorizer``; a trivial always-bound consumer is used only where a valid grant is a given (the
no-takeover proof). Option B counting (Orchestrator ruling 2026-11-10, P1 / D10): the remove blocks unless every other
component's LATEST run is a SATISFIED remove.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from tools.germinate.cli import main
from tools.germinate.engine import bootstrap as B
from tools.germinate.engine.backend import KILL_POINTS, SimulatedKill
from tools.germinate.engine.contract import load_contract
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.run_state import RunStore, RunTuple, encode_plan, new_ulid
from tools.germinate.engine.tests import helpers as H
from tools.germinate.op_registry import ENGINE_KINDS, load_op_registry
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.planner_sandbox.postboot import marker as MK
from tools.germinate.registry.repin import repin
from tools.host_control.approval.contracts import ApproverDenied, PlanMetadata
from tools.host_control.approval.journal import ApprovalJournal
from tools.host_control.approval.policy import PolicyApproverAuthorizer, parse_approver_policy
from tools.host_control.approval.service import ApprovalService
from tools.host_control.contracts import UnknownHandle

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
REV2_ROW = (
    '{"id": "rev-2", "unit_source": "%s", "unit_sha256": "%s", "state_schema_version": 2},\n    # REVISIONS-END' % (REV2_REL, REV2_SHA)
)
CID = "germination-engine"
OTHER = "comp-a"
BOOT_A = "00000000-0000-4000-8000-00000000000a"
GATE = "decommission"
SEATS = {"role-a": ("alice", 1000), "role-b": ("bob", 1001)}
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
CONSUMER_UID = 4242
SOFTER = "softer reading of the tranche-plan"
RULING = "Orchestrator ruling 2026-11-10"
NEVER = "could never pass on a real host"


# --- fixtures ------------------------------------------------------------------------------------------


def _other_ops():
    """comp-a install: three ops, the third opted into rollback-on-halt (the natural ROLLBACK_INCOMPLETE recipe)."""

    return [
        H.dir_op("op-1", "/srv/k", owner="sim"),
        H.file_op("op-2", "/srv/k/a.conf", "x\n"),
        H.file_op("op-3", "/srv/k/b.conf", "y\n", rollback_on_halt=True),
    ]


def fixture_repo(tmp_path):
    """A tmp checkout: the real engine files, a second framework revision, one ordinary component with an install and a remove leg."""

    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    unit_dir = repo / "tools" / "systemd" / "system"
    unit_dir.mkdir(parents=True)
    shutil.copy(REPO_ROOT / UNIT_REL, repo / UNIT_REL)
    (repo / REV2_REL).write_text(REV2_TEXT, encoding="utf-8")
    planner = comp / "germination-engine.py"
    planner.write_text(planner.read_text(encoding="utf-8").replace("# REVISIONS-END", REV2_ROW), encoding="utf-8")
    engine_digest = H.repin_contract(repo, CID)
    _p, other_digest = H.write_contract(repo, OTHER, ops={"install": _other_ops(), "remove": [H.dir_op("rm-1", "/srv/k2", owner="sim")]})
    H.make_checkout(repo, [H.row(CID, engine_digest), H.row(OTHER, other_digest)])
    roles = {role: {"account": acct, "identity": {"uid": uid}} for role, (acct, uid) in SEATS.items()}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": "inst-0"}, "roles": roles}), encoding="utf-8")
    return repo


def warm(tmp_path, repo=None):
    """A bootstrapped host (C3 met by the engine's own install), engine only; comp-a is registered and has never run."""

    repo = repo or fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.backend.simulate_boot(BOOT_A)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    return eng


def configure(eng):
    plan = eng.plan("configure", "system", CID)
    return eng.apply("configure", "system", CID, plan_digest=plan.digest)


def configured(tmp_path, repo=None):
    eng = warm(tmp_path, repo)
    configure(eng)
    return eng


def full(tmp_path, repo=None):
    """Bootstrapped, configured, and cut over to rev-2: every conditional retire op is present."""

    eng = configured(tmp_path, repo)
    for _ in range(2):  # stage, then cutover
        plan = eng.plan("update", "system", CID, source_revs=("rev-1", "rev-2"))
        eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("rev-1", "rev-2"), accept_gates=frozenset())
    return eng


def leg_other(eng, leg):
    plan = eng.plan(leg, "system", OTHER)
    return eng.apply(leg, "system", OTHER, plan_digest=plan.digest)


def observed(eng):
    return eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS) | {"atomic-write"})[CID]


def _ops(plan):
    return plan.nodes[0].operations


def remove_plan(eng):
    return eng.plan("remove", "system", CID)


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
    return coordinator.read_claim(eng.backend.gates_root, "sim", OTHER)["run_id"]


def stuck_engine(tmp_path, repo):
    """NATURAL engine-own ROLLBACK_INCOMPLETE: a configure halts at its second op and its rollback cannot undo the first."""

    eng = configured(tmp_path, repo)
    doc = yaml.safe_load((repo / "instance.yaml").read_text(encoding="utf-8"))
    doc["roles"]["role-c"] = {"account": "carol", "identity": {"uid": 1002}}
    (repo / "instance.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    plan = eng.plan("configure", "system", CID)
    first, second = _ops(plan)[:2]
    eng.backend.faults.fail = {second.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("configure", "system", CID, plan_digest=plan.digest)
    eng.backend.faults.fail = set()
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    eng.backend.faults.rollback_fail = {first.operation_id}
    with pytest.raises(EngineRefusal) as info:
        eng.rollback(run_id)
    assert info.value.code == "rollback-incomplete"
    eng.backend.faults.rollback_fail = set()
    return run_id


def run_record(eng, run_id):
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        return handle.read_record()


def tree_fp(root):
    """Every path under ``root`` with its mode and, for files, its sha256: a write, chmod or unlink anywhere changes it."""

    out = {}
    root = Path(root)
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        rel = str(path.relative_to(root))
        if stat.S_ISLNK(st.st_mode):
            out[rel] = ("link", os.readlink(path))
        elif stat.S_ISDIR(st.st_mode):
            out[rel] = ("dir", stat.S_IMODE(st.st_mode))
        else:
            out[rel] = ("file", stat.S_IMODE(st.st_mode), hashlib.sha256(path.read_bytes()).hexdigest())
    return out


def host_fp(eng):
    return tree_fp(eng.backend.root)


def marker_bytes(eng):
    path = eng.backend.postboot_marker_path
    return path.read_bytes() if path.exists() else None


def handler_state(eng):
    return json.dumps(eng.backend.handler("engine.config-record.write").dump_state(), sort_keys=True)


def load_planner(repo=None):
    path = (repo / "tools" / "germinate" / "components" if repo else COMPONENTS) / "germination-engine.py"
    spec = importlib.util.spec_from_file_location("_t5_planner_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_handlers():
    spec = importlib.util.spec_from_file_location("_t5_handlers_probe", COMPONENTS / "germination-engine_handlers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HV = load_handlers()


def ge_verify(obs):
    return HV.VERIFY(yaml.safe_load((COMPONENTS / "germination-engine.invariants.yaml").read_text(encoding="utf-8")), {CID: obs}, "system")


# --- the grant source: the REAL approval service ------------------------------------------------------------


class _Bound:
    state = "bound"
    authority_record_id = "a" * 64
    reason_code = "bound"


class AlwaysBound:
    """A trivial valid grant source: only for proofs where a VALID grant is a given (the no-takeover proof)."""

    def validate_and_bind(self, *args):
        return _Bound()


def _policy():
    grants = lambda: [{"family": kind, "seat_classes": ["persona_seat"], "max_ttl_seconds": 600} for kind in sorted(ENGINE_KINDS)]  # noqa: E731
    return {
        "schema": "pantheon-approval-policy/v1",
        "revision": "approver-policy-r1",
        "seat_classes": {"system": "persona_seat"},
        "subjects": {"operator": 1001, "germinate-engine": 1002, "reviewer": 1003, "reviewer-twin": 1003, "other": 1004},
        "family_categories": {kind: "seat_apply_reversible" for kind in sorted(ENGINE_KINDS)},
        "approvers": {name: {"decision_source": "agent", "grants": grants()} for name in ("reviewer", "reviewer-twin", "operator", "germinate-engine", "other")},
        "revokers": ["reviewer"],
    }


class LiveSource:
    """Plan-metadata seam: recomputed from the engine's CURRENT remove plan on every call (never cached)."""

    def __init__(self, eng):
        self.eng = eng
        self.policy_revision = "broker-policy-r1"

    def _find(self, plan_handle):
        for req in self.eng.grant_requests("remove", "system", CID):
            if req.plan_handle == plan_handle:
                return req
        raise UnknownHandle("unknown plan")

    def plan_metadata(self, plan_handle):
        return PlanMetadata(**self._find(plan_handle).metadata_fields(self.policy_revision))

    def plan_summary(self, plan_handle, expected_digest):
        req = self._find(plan_handle)
        return req.plan_digest, req.summary()


class Rig:
    def __init__(self, tmp_path, eng):
        self.eng = eng
        eng.echo = io.StringIO()
        eng.grant_actor = "operator"
        eng.grant_performer = "germinate-engine"
        self.now = NOW
        self.journal = ApprovalJournal.open(tmp_path / "approval.sqlite3")
        self.service = ApprovalService(
            journal=self.journal,
            metadata_source=LiveSource(eng),
            clock=lambda: self.now,
            authorizer=PolicyApproverAuthorizer(parse_approver_policy(_policy())),
            registered_consumer_uids=frozenset((CONSUMER_UID,)),
        )
        eng.grant_consumer = self.service.as_binder(CONSUMER_UID)
        self._key = 0

    def request(self):
        [req] = self.eng.grant_requests("remove", "system", CID)  # exactly one gated op: the first
        return req

    def issue(self, req, approver="reviewer"):
        review = self.service.review(approver, req.plan_handle, req.plan_digest, None)
        self._key += 1
        result = self.service.decide(approver, review.record.review_handle, req.plan_digest, "granted", "approved", "anchor", f"key-{self._key}")
        return result.approval_handle

    def status(self, handle):
        return self.service.approval_status(CONSUMER_UID, handle).state

    def apply(self, grants, **kw):
        plan = remove_plan(self.eng)
        return self.eng.apply("remove", "system", CID, plan_digest=plan.digest, grants=grants, **kw)

    def close(self):
        self.journal.close()


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path, full(tmp_path))
    yield r
    r.close()


@contextlib.contextmanager
def refuses_leaving_the_host_untouched(eng, code, match=None):
    before = host_fp(eng)
    with pytest.raises(EngineRefusal) as info:
        yield
    assert info.value.code == code, str(info.value)
    if match:
        assert re.search(match, str(info.value)), str(info.value)
    assert host_fp(eng) == before  # nothing claimed, admitted, written or unlinked


# --- R1: the decommission gate ----------------------------------------------------------------------------------


def test_real_contract_declares_the_decommission_gate_verbatim_from_org_080():
    contract = load_contract(COMPONENTS / "germination-engine.yaml", load_op_registry())
    gate = contract.gates[GATE]
    assert gate.approval_class == "independent-agent"
    raw = yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))["component"]["gates"]
    [declared] = [g for g in raw if g["id"] == GATE]
    assert declared == {
        "id": "decommission", "irreversible": True,
        "approval": {"class": "independent-agent", "grant_source": "action-broker-approval-registry",
                     "binds": ["actor", "performer", "target", "operation", "plan_digest", "scope", "policy_revision", "expiry"]},
    }
    assert {g.id: g.approval_class for g in contract.gates.values()} == {"engine-update-cutover": "operator", GATE: "independent-agent"}
    assert not (contract.reserved_authority & {GATE})


def test_the_plan_carries_one_gate_on_the_first_op_only(tmp_path):
    eng = full(tmp_path)
    ops = _ops(remove_plan(eng))
    assert ops[0].gate == GATE and [op.gate for op in ops[1:]] == [None] * (len(ops) - 1)
    assert [op.target for op in ops][:2] == ["revision:record", "config:record"]


def test_accept_gates_cannot_answer_the_decommission_gate(rig):
    for accept in (None, frozenset(), frozenset({GATE})):
        with refuses_leaving_the_host_untouched(rig.eng, "grant-required"):
            rig.apply(None, accept_gates=accept)
    with refuses_leaving_the_host_untouched(rig.eng, "grant-required"):  # a consumer wired but no handle supplied
        rig.apply({}, accept_gates=frozenset({GATE}))


def test_no_consumer_wired_refuses_before_any_mutation(rig):
    handle = rig.issue(rig.request())
    rig.eng.grant_consumer = None
    for accept in (None, frozenset(), frozenset({GATE})):
        with refuses_leaving_the_host_untouched(rig.eng, "grant-required", "no grant consumer is wired"):
            rig.apply({rig.request().key: handle}, accept_gates=accept)
    assert rig.status(handle) == "issued"


def test_a_missing_grant_refuses_before_any_mutation(rig):
    with refuses_leaving_the_host_untouched(rig.eng, "grant-required", "none was supplied"):
        rig.apply({})
    with refuses_leaving_the_host_untouched(rig.eng, "grant-refused", "match no independent-agent gated op"):
        rig.apply({"some-other-op": "b" * 64})  # T-5949: a stray entry refuses the whole set


def test_an_unknown_handle_is_denied(rig):
    with refuses_leaving_the_host_untouched(rig.eng, "grant-refused", "unknown_approval"):
        rig.apply({rig.request().key: "b" * 64})


def test_a_grant_issued_for_another_plan_is_a_mismatch(rig):
    req = rig.request()
    handle = rig.issue(req)
    plan = configure_manual(rig.eng)  # the host moves on: the remove plan's digest (and so its handles) change
    assert plan.digest != req.plan_digest
    with refuses_leaving_the_host_untouched(rig.eng, "grant-refused", "plan_mismatch"):
        rig.apply({rig.request().key: handle})
    assert rig.status(handle) == "issued"  # refused, not burned
    fresh = rig.issue(rig.request())  # a grant for the CURRENT plan converges
    [outcome] = rig.apply({rig.request().key: fresh})
    assert outcome.state == "SATISFIED"


def configure_manual(eng):
    plan = eng.plan("configure", "system", CID, desired={"update_policy": "manual"})
    eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"update_policy": "manual"})
    return remove_plan(eng)


def test_the_actor_and_the_performer_cannot_approve_their_own_remove(rig):
    req = rig.request()
    for approver in ("operator", "germinate-engine"):  # the plan owner (actor) and the performer
        with pytest.raises(ApproverDenied):
            rig.issue(req, approver)
    rig.eng.grant_actor = "reviewer"
    req2 = rig.request()
    with pytest.raises(ApproverDenied):
        rig.issue(req2, "reviewer")  # same actor
    with pytest.raises(ApproverDenied):
        rig.issue(req2, "reviewer-twin")  # shares the actor's uid: same trust domain
    with refuses_leaving_the_host_untouched(rig.eng, "grant-required"):
        rig.apply(None)


def test_an_expired_grant_is_denied(rig):
    handle = rig.issue(rig.request())
    rig.now = NOW.replace(hour=14)
    with refuses_leaving_the_host_untouched(rig.eng, "grant-refused", "expired"):
        rig.apply({rig.request().key: handle})


def test_a_revoked_grant_is_denied(rig):
    handle = rig.issue(rig.request())
    rig.service.revoke("reviewer", handle, "revoked_by_admin")
    with refuses_leaving_the_host_untouched(rig.eng, "grant-refused", "revoked"):
        rig.apply({rig.request().key: handle})


def test_a_matching_grant_converges_and_is_single_use(rig):
    req = rig.request()
    handle = rig.issue(req)
    before_ops = _ops(remove_plan(rig.eng))
    [outcome] = rig.apply({req.key: handle})
    assert outcome.state == "SATISFIED" and before_ops[0].gate == GATE
    assert rig.status(handle) == "bound"
    log = rig.eng.echo.getvalue()
    assert '"event": "grant.bound"' in log and '"authority_record_id"' in log and handle not in log
    consumer = rig.eng.grant_consumer
    denied = consumer.validate_and_bind(handle, req.plan_handle, req.plan_digest, "c" * 64)  # another operation
    assert (denied.state, denied.reason_code) == ("denied", "already_bound")
    replay = consumer.validate_and_bind(handle, req.plan_handle, req.plan_digest, req.operation_handle)  # the same operation
    assert (replay.state, replay.reason_code) == ("bound", "bound_replay")
    # the engine is gone: a second remove cannot even be planned (C3 is unmet), so the grant cannot be spent again
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        remove_plan(rig.eng)


def test_the_receipt_of_the_gated_op_carries_the_authority_never_the_handle(rig):
    req = rig.request()
    handle = rig.issue(req)
    [outcome] = rig.apply({req.key: handle})
    store, tup = rig.eng._find_run(outcome.run_id)
    with store.open(tup) as run:
        wal = run.wal()
        bodies = {e.op_id: wal.read_receipt_by_ref(e.receipt_ref)[0].receipt_payload for e in wal.read_manifest().receipts}
    first = bodies[req.op_id]["authority"]
    assert first["gate_id"] == GATE and first["scope"] == "system" and len(first["authority_record_id"]) == 64
    assert all(body["authority"] is None for op, body in bodies.items() if op != req.op_id)
    assert handle not in json.dumps(bodies)


# --- R2: the option B blocker matrix ----------------------------------------------------------------------------------


def remove_applies(eng):
    plan = remove_plan(eng)
    eng.grant_consumer = AlwaysBound()
    return eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/{_ops(plan)[0].operation_id}": "d" * 64})


def assert_engine_removed(eng):
    assert not eng.backend.postboot_marker_path.exists()
    obs = eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS))[CID]
    assert obs["marker"]["state"] == "absent" and obs["locks"] is None and obs["gates_tree"] is False
    assert obs["gates_subtrees"] == {} and obs["config"] is None and obs["revision"] is None


def test_happy_path_a_engine_only_host_with_a_registered_but_never_run_component(tmp_path):
    eng = full(tmp_path)
    assert observed(eng)["other_runs_blocking_count"] == 0 and observed(eng)["other_runs_cleared_count"] == 0
    [outcome] = remove_applies(eng)
    assert outcome.state == "SATISFIED"
    assert_engine_removed(eng)


def test_happy_path_b_a_component_installed_then_removed_does_not_block(tmp_path):
    eng = full(tmp_path)
    assert leg_other(eng, "install")[0].state == "SATISFIED"
    with pytest.raises(EngineRefusal, match=rf"plan-refused.*component {OTHER} \(scope system\) latest run is SATISFIED install"):
        remove_plan(eng)  # a SATISFIED install as the latest run blocks
    assert leg_other(eng, "remove")[0].state == "SATISFIED"
    obs = observed(eng)
    assert obs["other_runs_blocking"] == [] and obs["other_runs_blocking_count"] == 0 and obs["other_runs_cleared_count"] == 1
    [outcome] = remove_applies(eng)
    assert outcome.state == "SATISFIED"
    assert_engine_removed(eng)


def test_remove_then_reinstall_blocks_the_ordering_key_is_the_store_ulid_run_id(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    leg_other(eng, "remove")
    remove_plan(eng)  # the older SATISFIED remove alone clears (happy path B)
    leg_other(eng, "install")  # ... and a NEWER install makes the latest run an install again
    with refuses_leaving_the_host_untouched(eng, "plan-refused", rf"component {OTHER} \(scope system\) latest run is SATISFIED install"):
        remove_plan(eng)
    [blocked] = observed(eng)["other_runs_blocking"]
    assert (blocked["leg"], blocked["state"], blocked["component"]) == ("install", "SATISFIED", OTHER)


FORGED_FUTURE, FORGED_PAST = "2099-01-01T00:00:00.000000Z", "2000-01-01T00:00:00.000000Z"


def forge_timestamps(eng, run_id, stamp):
    """Rewrite one run's record with a forged created_at/updated_at, straight through the store handle.

    The record body is seat-writable in a seat-state store, so a forged body is a real input; the fixture mirrors that by
    writing the record file directly (no engine edit: RunHandle._write only validates, it does not stamp)."""

    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        record = handle.read_record()
        record.update(created_at=stamp, updated_at=stamp)
        handle._write(record)
    assert run_record(eng, run_id)["created_at"] == stamp


def test_recovery_pin_a_forged_future_created_at_on_an_older_remove_cannot_mask_a_newer_install(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    [old_remove] = leg_other(eng, "remove")
    [newer_install] = leg_other(eng, "install")
    assert old_remove.run_id < newer_install.run_id
    forge_timestamps(eng, old_remove.run_id, FORGED_FUTURE)  # by created_at the old remove would now look newest
    with refuses_leaving_the_host_untouched(eng, "plan-refused", rf"component {OTHER} \(scope system\) latest run is SATISFIED install"):
        remove_plan(eng)
    [blocked] = observed(eng)["other_runs_blocking"]
    assert (blocked["run_id"], blocked["leg"], blocked["state"]) == (newer_install.run_id, "install", "SATISFIED")


def test_recovery_pin_converse_a_newer_remove_with_a_forged_past_created_at_is_still_the_latest(tmp_path):
    eng = full(tmp_path)
    [old_install] = leg_other(eng, "install")
    [newer_remove] = leg_other(eng, "remove")
    assert old_install.run_id < newer_remove.run_id
    forge_timestamps(eng, newer_remove.run_id, FORGED_PAST)  # by created_at the install would now look newest
    forge_timestamps(eng, old_install.run_id, FORGED_FUTURE)
    remove_plan(eng)  # the newer-ULID remove is the latest: nothing blocks
    assert observed(eng)["other_runs_blocking"] == []
    [outcome] = remove_applies(eng)
    assert outcome.state == "SATISFIED"
    assert_engine_removed(eng)


def test_a_record_whose_tuple_run_id_disagrees_with_its_dir_name_is_unreadable_and_a_hold(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    [removed] = leg_other(eng, "remove")
    remove_plan(eng)  # clears while the records agree with their paths
    store, tup = eng._find_run(removed.run_id)
    with store.open(tup) as handle:
        record = handle.read_record()
        record["tuple"]["run_id"] = new_ulid()  # a body run_id other than the store's dir name
        # bypass RunHandle._write (it validates against the path): write the canonical bytes at the same mode, as a tamperer would
        path = handle.path / "record.json"
        mode = path.stat().st_mode & 0o777
        path.write_bytes(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
        os.chmod(path, mode)
    assert observed(eng)["holds_error"] == f"run record {removed.run_id} unreadable"
    with refuses_leaving_the_host_untouched(eng, "plan-refused", "could not be enumerated"):
        remove_plan(eng)


class _FakeHandle:
    def __init__(self, record):
        self.record = record

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read_record(self):
        return self.record


class _FakeStore:
    """A canned run store: `tuples` maps a store root to [(RunTuple, record)]; ordering must come from the records."""

    tuples = {}
    orphans = {}

    def __init__(self, root, uid=None):
        self.root = Path(root)

    def all_tuples(self):
        return [t for t, _r in self.tuples.get(self.root, [])]

    def orphan_tuples(self):
        return list(self.orphans.get(self.root, []))

    def open(self, tup):
        return _FakeHandle(next(r for t, r in self.tuples[self.root] if t == tup))


def _rec(state, created_at):
    return {"state": state, "created_at": created_at, "updated_at": created_at, "rollback_incomplete": None}


T_OLD, T_NEW = "2026-11-10T10:00:00.000000Z", "2026-11-10T11:00:00.000000Z"


def holds_view(eng, monkeypatch, runs, *, orphans=()):
    """The handler's `_holds` over canned runs: runs = [(scope, component, leg, run_id, state, created_at)]."""

    handler = eng.backend.handler("engine.config-record.write")
    store = {}
    for scope, component, leg, run_id, state, created_at in runs:
        root = eng.backend.run_state_root(scope)
        store.setdefault(root, []).append((RunTuple("sim", component, scope, leg, run_id), _rec(state, created_at)))
    monkeypatch.setattr(_FakeStore, "tuples", store)
    monkeypatch.setattr(_FakeStore, "orphans", {eng.backend.run_state_root("system"): list(orphans)})
    monkeypatch.setitem(handler._holds.__func__.__globals__, "RunStore", _FakeStore)
    seat_state = eng.backend.root / "seat-state"
    for scope in {r[0] for r in runs if r[0] != "system"}:
        (seat_state / scope).mkdir(parents=True, exist_ok=True)
    return handler._holds(eng.backend)[3]


def test_latest_is_ordered_by_the_run_id_alone_never_by_the_records_created_at(tmp_path, monkeypatch):
    eng = warm(tmp_path)
    # the run id (the store-minted ULID) decides, whatever created_at says: here the LARGER id is the install and is the latest
    runs = [("system", OTHER, "remove", "A" * 26, "SATISFIED", T_NEW), ("system", OTHER, "install", "Z" * 26, "SATISFIED", T_OLD)]
    view = holds_view(eng, monkeypatch, runs)
    assert [(r["leg"], r["state"]) for r in view["blocking"]] == [("install", "SATISFIED")] and view["cleared_count"] == 0
    # the reverse: the larger id is the remove (and carries the OLDER created_at): it is the latest and clears
    runs = [("system", OTHER, "install", "A" * 26, "SATISFIED", T_NEW), ("system", OTHER, "remove", "Z" * 26, "SATISFIED", T_OLD)]
    view = holds_view(eng, monkeypatch, runs)
    assert view["blocking"] == [] and view["blocking_count"] == 0 and view["cleared_count"] == 1


def test_identical_created_at_values_change_nothing_the_run_id_orders(tmp_path, monkeypatch):
    eng = warm(tmp_path)
    runs = [("system", OTHER, "install", "A" * 26, "SATISFIED", T_NEW), ("system", OTHER, "remove", "B" * 26, "SATISFIED", T_NEW)]
    assert holds_view(eng, monkeypatch, runs)["blocking"] == []
    runs = [("system", OTHER, "remove", "A" * 26, "SATISFIED", T_NEW), ("system", OTHER, "install", "B" * 26, "SATISFIED", T_NEW)]
    assert [r["leg"] for r in holds_view(eng, monkeypatch, runs)["blocking"]] == ["install"]


def test_latest_is_per_tuple_component_scope_instance_and_the_engines_own_history_is_ignored(tmp_path, monkeypatch):
    eng = warm(tmp_path)
    runs = [
        ("system", OTHER, "remove", "A" * 26, "SATISFIED", T_NEW),
        ("seat-alice", OTHER, "install", "B" * 26, "SATISFIED", T_OLD),  # another scope: its own tuple, its latest is an install
        ("system", "comp-b", "remove", "C" * 26, "SATISFIED", T_OLD),
        ("system", CID, "install", "D" * 26, "SATISFIED", T_NEW),  # the engine's own history is the tombstone, never counted
        ("system", CID, "update", "E" * 26, "HALTED", T_NEW),
    ]
    view = holds_view(eng, monkeypatch, runs)
    assert [(r["component"], r["scope"]) for r in view["blocking"]] == [(OTHER, "seat-alice")]
    assert view["blocking_count"] == 1 and view["cleared_count"] == 2


def test_the_blocking_list_is_capped_but_the_count_is_true(tmp_path, monkeypatch):
    eng = warm(tmp_path)
    runs = [("system", f"comp-{i:02d}", "install", f"{i:026d}", "SATISFIED", T_NEW) for i in range(20)]
    view = holds_view(eng, monkeypatch, runs)
    assert len(view["blocking"]) == 16 and view["blocking_count"] == 20
    planner = load_planner()
    obs = observed(eng)
    obs.update(other_runs_blocking=view["blocking"], other_runs_blocking_count=view["blocking_count"])
    with pytest.raises(planner.PlanRefused, match="4 more component run tuple"):
        planner.plan_remove({"desired": {}, "observed": {CID: obs}})


@pytest.mark.parametrize("state_dirty", ["satisfied-install", "rolled-back", "halted-with-claim", "stuck", "claim"])
def test_option_b_refusals_on_a_real_host(tmp_path, state_dirty):
    eng = full(tmp_path)
    if state_dirty == "satisfied-install":
        leg_other(eng, "install")
        match = rf"component {OTHER} \(scope system\) latest run is SATISFIED install"
    elif state_dirty == "rolled-back":
        eng.backend.faults.fail = {"op-3"}  # the opted-in op halts and the auto-rollback succeeds
        plan = eng.plan("install", "system", OTHER)
        with pytest.raises(EngineRefusal, match="halted"):
            eng.apply("install", "system", OTHER, plan_digest=plan.digest)
        eng.backend.faults.fail = set()
        assert [r["state"] for r in observed(eng)["other_runs_blocking"]] == ["ROLLED_BACK"]
        match = rf"component {OTHER} \(scope system\) latest run is ROLLED_BACK install"  # conservative on purpose (follow-on)
    elif state_dirty == "halted-with-claim":
        eng.backend.faults.fail = {"op-2"}  # no rollback opt-in: HALTED, claim held
        plan = eng.plan("install", "system", OTHER)
        with pytest.raises(EngineRefusal, match="HALTED"):
            eng.apply("install", "system", OTHER, plan_digest=plan.digest)
        eng.backend.faults.fail = set()
        match = rf"component {OTHER} holds a claim.*latest run is HALTED"
    elif state_dirty == "stuck":
        run_id = stuck_other(eng)
        match = rf"component {OTHER} has rollback_incomplete run {run_id}"
    else:
        run_id = hold_claim(eng)
        match = rf"component {OTHER} holds a claim \(run {run_id}\)"
    with refuses_leaving_the_host_untouched(eng, "plan-refused", match):
        remove_plan(eng)


def test_the_blocked_remove_is_named_in_the_message_and_says_the_engine_goes_last(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    with pytest.raises(EngineRefusal, match="the engine is removed last"):
        remove_plan(eng)


def test_an_orphan_run_dir_of_another_component_blocks(tmp_path):
    eng = full(tmp_path)
    store = RunStore(eng.backend.run_state_root("system"))
    tup = RunTuple("sim", OTHER, "system", "install", new_ulid())
    os.makedirs(eng.backend.run_state_root("system") / tup.relpath(), mode=0o700)  # admission died before record.json
    assert [t.run_id for t in store.orphan_tuples()] == [tup.run_id]
    [blocked] = observed(eng)["other_runs_blocking"]
    assert (blocked["component"], blocked["state"], blocked["run_id"]) == (OTHER, "orphan", tup.run_id)
    with refuses_leaving_the_host_untouched(eng, "plan-refused", rf"component {OTHER} \(scope system\) latest run is orphan"):
        remove_plan(eng)


def test_an_orphan_of_the_engine_itself_is_not_counted(tmp_path):
    eng = full(tmp_path)
    tup = RunTuple("sim", CID, "system", "update", new_ulid())
    os.makedirs(eng.backend.run_state_root("system") / tup.relpath(), mode=0o700)
    assert observed(eng)["other_runs_blocking_count"] == 0


def test_a_claim_appearing_later_unreadable_or_not_is_a_hold(tmp_path):
    eng = full(tmp_path)
    coordinator.bootstrap_component(eng.backend.gates_root, "sim", OTHER)
    claim = eng.backend.gates_root / "sim" / OTHER / "_component_gate.claim"
    claim.write_text("not json", encoding="utf-8")
    with refuses_leaving_the_host_untouched(eng, "plan-refused", rf"component {OTHER} holds an unreadable claim"):
        remove_plan(eng)
    claim.write_text("null", encoding="utf-8")
    with refuses_leaving_the_host_untouched(eng, "plan-refused", "unreadable claim"):
        remove_plan(eng)


def test_an_unreadable_run_record_fails_closed(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    leg_other(eng, "remove")
    remove_plan(eng)  # clears while the records are readable
    store = RunStore(eng.backend.run_state_root("system"))
    tup = next(t for t in store.all_tuples() if t.component == OTHER and t.leg == "remove")
    os.chmod(eng.backend.run_state_root("system") / tup.relpath() / "record.json", 0o644)  # the store refuses a wrong-mode record
    assert observed(eng)["holds_error"] == f"run record {tup.run_id} unreadable"
    with refuses_leaving_the_host_untouched(eng, "plan-refused", "could not be enumerated"):
        remove_plan(eng)


def test_a_seat_store_tuple_whose_latest_run_is_not_a_remove_blocks(tmp_path):
    eng = full(tmp_path)
    scope = "seat-alice"
    seat_store = RunStore(eng.backend.ensure_run_state_root(scope))
    plan_bytes = encode_plan({"schema": "t5-proxy", "node": {"operations": []}})
    seat_tup = RunTuple("sim", OTHER, scope, "install", new_ulid())
    seat_store.create(seat_tup, operations=[], plan=plan_bytes)  # a record-only run in a seat store (PROXY: no seat backend here)
    [blocked] = observed(eng)["other_runs_blocking"]
    assert (blocked["component"], blocked["scope"], blocked["leg"]) == (OTHER, scope, "install")
    with refuses_leaving_the_host_untouched(eng, "plan-refused", rf"component {OTHER} \(scope {scope}\) latest run is"):
        remove_plan(eng)


# --- R2 at the planner (synthetic observations) -----------------------------------------------------------------------


def synthetic(**over):
    obs = {
        "boot_id": BOOT_A, "marker": {"state": "current", "boot_id": BOOT_A}, "locks": {"dir": True, "components": [CID, OTHER]},
        "gates_tree": True, "gates_subtrees": {"system": [CID, OTHER]}, "config": {"k": "v"}, "revision": None,
        "component_holds": [], "rollback_incomplete": [], "holds_error": None,
        "other_runs_blocking": [], "other_runs_blocking_count": 0, "other_runs_cleared_count": 0,
    }
    obs.update(over)
    return {"desired": {}, "observed": {CID: obs}}


def test_the_planner_refuses_each_blocker_and_names_it():
    planner = load_planner()
    cases = [
        ({"component_holds": [{"component": OTHER, "run_id": "R" * 26, "unreadable": False}]}, rf"component {OTHER} holds a claim"),
        ({"component_holds": [{"component": OTHER, "run_id": None, "unreadable": True}]}, "an unreadable claim"),
        ({"rollback_incomplete": [{"component": CID, "run_id": "S" * 26, "scope": "system"}]}, f"component {CID} has rollback_incomplete run"),
        ({"rollback_incomplete": [{"component": OTHER, "run_id": "S" * 26, "scope": "seat-alice"}]}, f"component {OTHER} has rollback_incomplete"),
        ({"holds_error": "run store system unlistable: OSError"}, "could not be enumerated"),
        ({"other_runs_blocking": [{"component": OTHER, "scope": "system", "run_id": "R" * 26, "leg": "install", "state": "SATISFIED"}],
          "other_runs_blocking_count": 1}, "latest run is SATISFIED install, not a SATISFIED remove"),
        ({"other_runs_blocking": [{"component": OTHER, "scope": "system", "run_id": "R" * 26, "leg": "remove", "state": "ROLLED_BACK"}],
          "other_runs_blocking_count": 1}, "latest run is ROLLED_BACK remove"),
        ({"other_runs_blocking": [{"component": OTHER, "scope": "system", "run_id": "R" * 26, "leg": "install", "state": "orphan"}],
          "other_runs_blocking_count": 1}, "latest run is orphan"),
    ]
    for over, text in cases:
        with pytest.raises(planner.PlanRefused, match=text):
            planner.plan_remove(synthetic(**over))


@pytest.mark.parametrize("key", ["component_holds", "rollback_incomplete", "other_runs_blocking", "other_runs_blocking_count"])
def test_a_missing_or_mistyped_observation_key_fails_closed(key):
    planner = load_planner()
    bad = synthetic()
    del bad["observed"][CID][key]
    with pytest.raises(planner.PlanRefused, match="component-hold observation refused"):
        planner.plan_remove(bad)
    bad = synthetic()
    bad["observed"][CID][key] = "nope"
    with pytest.raises(planner.PlanRefused, match="component-hold observation refused"):
        planner.plan_remove(bad)
    for rows in ({"component_holds": ["x"]}, {"rollback_incomplete": ["x"]}, {"other_runs_blocking": ["x"], "other_runs_blocking_count": 1}):
        with pytest.raises(planner.PlanRefused, match="observation refused"):
            planner.plan_remove(synthetic(**rows))


def test_the_planner_marker_cases_and_a_clean_synthetic_plan():
    planner = load_planner()
    assert planner.plan_remove(synthetic(marker={"state": "absent", "boot_id": None})) == []  # the executor refuses postboot-unmet first
    with pytest.raises(planner.PlanRefused, match="marker is 'stale'"):
        planner.plan_remove(synthetic(marker={"state": "stale", "boot_id": "other"}))
    with pytest.raises(planner.PlanRefused, match="postboot marker observation refused"):
        planner.plan_remove(synthetic(marker={"state": "malformed", "boot_id": None}))
    ops = planner.plan_remove(synthetic())
    assert ops[-1]["target"] == "postboot:marker" and ops[0].get("gate") == GATE


def test_the_docstring_contract_comment_and_registry_gap_carry_the_option_b_wording():
    planner = load_planner()
    for text in (planner.plan_remove.__doc__, planner._remove_blockers.__doc__, planner.__doc__):
        flat = " ".join(text.split())
        assert SOFTER in flat and RULING in flat and NEVER in flat and "P1 / D10" in flat
    contract = " ".join(re.sub(r"^#\s?", "", ln) for ln in (COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8").splitlines() if ln.startswith("#"))
    flat = " ".join(contract.split())
    assert SOFTER in flat and RULING in flat and NEVER in flat and "P1 / D10" in flat
    doc = yaml.safe_load((REPO_ROOT / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    [row] = [r for r in doc["systems"] if r.get("id") == CID]
    for cell in (row["legs"]["remove"], row["legacy_coverage"]["remove"]):
        gap = " ".join(cell["gap"].split())
        assert SOFTER in gap and RULING in gap and NEVER in gap and "P1 / D10" in gap


# --- preflight / execute re-check -----------------------------------------------------------------------------------------


def test_a_claim_appearing_after_the_plan_is_no_go_on_the_gated_first_op_and_the_marker_op(tmp_path):
    eng = full(tmp_path)
    ops = _ops(remove_plan(eng))
    first, marker = ops[0].to_install_operation(), ops[-1].to_install_operation()
    assert eng.backend.preflight(first).ok and eng.backend.preflight(marker).ok
    hold_claim(eng)
    from tools.persona_installer import OperationFailed

    for inst in (first, marker):
        pre = eng.backend.preflight(inst)
        assert not pre.ok and pre.classification == "refused" and f"{OTHER} holds a claim" in pre.detail and "removed last" in pre.detail
        with pytest.raises(OperationFailed, match="removed last"):  # execute re-checks too: the window is closed
            eng.backend.execute(inst)
    assert observed(eng)["config"] is not None and eng.backend.postboot_marker_path.exists()
    receipt = eng.preflight("remove", "system", CID)
    assert receipt["verdict"] == "NO-GO"  # the read-only receipt is NO-GO too (the plan itself is refused)


def test_the_engines_own_claim_and_history_are_no_false_positive_mid_run(tmp_path):
    eng = full(tmp_path)
    ops = _ops(remove_plan(eng))
    hold_claim(eng, component=CID)  # the remove run's own claim on the engine's leaf
    assert observed(eng)["component_holds"] == []
    assert all(eng.backend.preflight(op.to_install_operation()).ok for op in ops)
    coordinator.release(eng.backend.gates_root, "sim", CID, expected_run_id="0" * 26)


# --- R3: no takeover ---------------------------------------------------------------------------------------------------


def test_an_engine_own_rollback_incomplete_holder_is_refused_not_taken_over_even_with_a_valid_grant(tmp_path):
    repo = fixture_repo(tmp_path)
    run_id = stuck_engine(tmp_path, repo)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.grant_consumer = AlwaysBound()
    record_before = run_record(eng, run_id)
    holder_before = coordinator.read_claim(eng.backend.gates_root, "sim", CID)
    assert record_before["state"] == "ROLLBACK_INCOMPLETE" and holder_before["run_id"] == run_id
    store = RunStore(eng.backend.run_state_root("system"))
    runs_before = [t.run_id for t in store.all_tuples()]
    before = host_fp(eng)
    for _ in range(2):  # plan, and apply with a valid grant for every candidate op id
        with pytest.raises(EngineRefusal) as info:
            plan = eng.plan("remove", "system", CID)
            eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/x": "d" * 64})
        assert info.value.code == "plan-refused" and run_id in str(info.value) and "rollback_incomplete" in str(info.value)
    assert run_record(eng, run_id) == record_before and "superseded_by" not in record_before["rollback_incomplete"]
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID) == holder_before
    assert [t.run_id for t in store.all_tuples()] == runs_before  # no new run dir
    assert host_fp(eng) == before  # the sim dump and the marker bytes are untouched


def test_another_components_rollback_incomplete_holder_is_refused_not_taken_over(tmp_path):
    eng = full(tmp_path)
    run_id = stuck_other(eng)
    eng.grant_consumer = AlwaysBound()
    record_before = run_record(eng, run_id)
    before = host_fp(eng)
    with pytest.raises(EngineRefusal, match="plan-refused"):
        plan = eng.plan("remove", "system", CID)
        eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/x": "d" * 64})
    assert run_record(eng, run_id) == record_before
    assert coordinator.read_claim(eng.backend.gates_root, "sim", OTHER)["run_id"] == run_id
    assert host_fp(eng) == before


def test_the_planner_refusal_is_the_barrier_a_neutralised_copy_would_supersede(tmp_path):
    """MUTATION proof: with the planner's refusal removed in a COPY, the executor's takeover (T-5875) WOULD supersede the
    stuck engine run for a gated remove, so the refusal in plan_remove is load-bearing, not decoration."""

    repo = fixture_repo(tmp_path)
    planner = repo / "tools" / "germinate" / "components" / "germination-engine.py"
    text = planner.read_text(encoding="utf-8")
    assert "    if reasons:\n        raise PlanRefused(\n            \"remove refused" in text
    planner.write_text(text.replace("    reasons = _remove_blockers(observed)\n", "    reasons = []\n"), encoding="utf-8")
    repin(repo, repo / "registry" / "systems.yaml", CID).write()
    run_id = stuck_engine(tmp_path, repo)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.grant_consumer = AlwaysBound()
    plan = eng.plan("remove", "system", CID)  # neutralised: planned
    try:
        eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/{_ops(plan)[0].operation_id}": "d" * 64})
    except EngineRefusal:
        pass  # the handler's own re-check may still refuse; the takeover is what this asserts
    assert "superseded_by" in run_record(eng, run_id)["rollback_incomplete"]


# --- R4: the op table ----------------------------------------------------------------------------------------------------


def test_the_op_table_is_the_reverse_of_install_with_the_marker_last(tmp_path):
    eng = full(tmp_path)
    ops = _ops(remove_plan(eng))
    assert [op.target for op in ops] == [
        "revision:record", "config:record", "gates:subtree:seat-1000", "gates:subtree:seat-1001", "gates:subtree:system", "gates:tree",
        f"locks:component:{OTHER}", f"locks:component:{CID}", "locks:dir", "postboot:marker",
    ]
    assert [op.layer for op in ops] == sorted(op.layer for op in ops) and ops[-1].layer == 6
    assert {op.kind for op in ops} <= set(ENGINE_KINDS) and ops[-1].kind == "engine.postboot-marker.write"
    assert {op.privilege for op in ops} == {"root"} and {op.owner for op in ops} == {"root"}
    assert {op.crash_contract for op in ops} == {"write-ahead-inverse-durable"} and {op.inverse["restore"] for op in ops} == {"preimage"}
    assert {op.provenance["planner"] for op in ops} == {CID} and not any(op.side_effect_free for op in ops)
    assert {op.execution_scope for op in ops} == {"all"}
    assert all(dict(op.desired)["state"] == "retired" for op in ops)
    assert not any(op.kind.startswith(("unit.", "repo.")) or op.kind == "atomic-write" for op in ops)  # NO unit op, NO seat kind


def test_conditional_ops_follow_what_is_observed(tmp_path):
    eng = warm(tmp_path)  # bootstrapped only: no subtrees, no config, no revision
    targets = [op.target for op in _ops(remove_plan(eng))]
    assert targets == ["gates:tree", f"locks:component:{OTHER}", f"locks:component:{CID}", "locks:dir", "postboot:marker"]
    assert _ops(remove_plan(eng))[0].gate == GATE  # whichever op is first carries the gate: here the gates tree
    configure(eng)
    targets = [op.target for op in _ops(remove_plan(eng))]
    assert "config:record" in targets and "revision:record" not in targets
    assert [op.target for op in _ops(remove_plan(full(tmp_path / "again")))][0] == "revision:record"


def test_a_marker_only_host_plans_one_gated_marker_op():
    planner = load_planner()
    ops = planner.plan_remove(synthetic(locks=None, gates_tree=False, gates_subtrees={}, config=None))
    assert [op["target"] for op in ops] == ["postboot:marker"] and ops[0]["gate"] == GATE


def test_the_engine_plans_no_unit_op_and_the_manifest_still_pins_the_unit(tmp_path):
    eng = full(tmp_path)
    before = eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS) | {"atomic-write"})["installer-files"]
    ops = _ops(remove_plan(eng))
    assert not [op for op in ops if "unit" in op.kind or "service" in op.target]
    contract = yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))["component"]
    assert not any("unit" in kind for kind in contract["privilege"].get("bootstrap_root", []) + contract["privilege"].get("seat", []))
    manifest = (COMPONENTS / "host-substrate.manifest.yaml").read_text(encoding="utf-8")
    assert "germinate-postboot.service" in manifest and "b2f43f1ca5c20400d07e26deec9c477f0ed779a598bd01c2d3df659a8dd5d733" in manifest
    remove_applies(eng)
    assert eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS) | {"atomic-write"})["installer-files"] == before


def test_the_op_registry_digest_is_unchanged_and_no_kind_was_added(tmp_path):
    assert set(ENGINE_KINDS) == frozenset({"engine.component-locks.ensure", "engine.gates-tree.ensure", "engine.postboot-marker.write", "engine.config-record.write"})
    eng = full(tmp_path)
    assert eng.backend.op_registry.digest == load_op_registry().digest == eng.backend.loaded_op_registry_digest
    recorded = observed(eng)["bootstrap_op_registry_digest"]
    remove_applies(eng)
    assert eng.backend.op_registry.digest == load_op_registry().digest == recorded  # same kinds, retire subjects


def test_a_malformed_retire_op_is_refused_by_the_handler(tmp_path):
    eng = full(tmp_path)
    handler = eng.backend.handler("engine.config-record.write")
    ops = _ops(remove_plan(eng))
    good = ops[1].to_install_operation()
    assert handler.preflight(good).ok
    import dataclasses

    for bad in (
        dataclasses.replace(good, desired={"state": "present"}),
        dataclasses.replace(good, desired={"state": "retired", "extra": "x"}),
        dataclasses.replace(good, target="bogus:target"),
        dataclasses.replace(ops[-1].to_install_operation(), desired={"state": "retired"}),  # the marker needs its boot id
        dataclasses.replace(ops[2].to_install_operation(), desired={"tree": "subtree", "name": "other", "state": "retired"}),
    ):
        pre = handler.preflight(bad)
        assert not pre.ok and pre.classification == "refused", bad


# --- R5: the run-state tombstone ------------------------------------------------------------------------------------------


def test_the_run_state_tree_is_byte_identical_after_remove_and_gains_only_the_remove_run(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    leg_other(eng, "remove")
    root = eng.backend.run_state_root("system")
    before = tree_fp(root)
    store = RunStore(root)
    records_before = {t.run_id: run_record(eng, t.run_id) for t in store.all_tuples()}
    plans_before = {}
    for t in store.all_tuples():
        with store.open(t) as handle:
            plans_before[t.run_id] = handle.read_plan()
    [outcome] = remove_applies(eng)
    after = tree_fp(root)
    assert all(after[path] == value for path, value in before.items())  # every prior path: same mode, same sha256
    added = sorted(set(after) - set(before))
    assert added and all(re.match(rf"schema-v1/sim/{CID}/system/remove(/{outcome.run_id}(/|$)|$)", p) for p in added)
    for run_id, record in records_before.items():  # still readable, byte-equal
        assert run_record(eng, run_id) == record
    for t in store.all_tuples():
        if t.run_id in plans_before:
            with store.open(t) as handle:
                assert handle.read_plan() == plans_before[t.run_id]
    assert run_record(eng, outcome.run_id)["state"] == "SATISFIED"


def test_ge8_modes_still_hold_after_remove(tmp_path):
    eng = full(tmp_path)
    remove_applies(eng)
    modes = observed(eng)["run_state_modes"]
    assert modes["root"] == {"exists": True, "mode": "0o700", "uid": os.getuid()} and set(modes["dirs"]) == {"0o700"} and set(modes["files"]) == {"0o600"}
    assert modes["other"] == [] and modes["foreign_uid"]["count"] == 0
    assert HV._ge8({"run_state_modes": modes}) == []


def test_other_components_gate_leaves_are_untouched_by_remove(tmp_path):
    eng = full(tmp_path)
    leg_other(eng, "install")
    leg_other(eng, "remove")
    leaf = eng.backend.gates_root / "sim" / OTHER
    before = tree_fp(leaf)
    remove_applies(eng)
    assert tree_fp(leaf) == before


def _function(tree, name):
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def test_the_retire_path_never_touches_run_state_structurally():
    tree = ast.parse((COMPONENTS / "germination_engine_operations.py").read_text(encoding="utf-8"))
    forbidden = {"run_state_root", "RunStore", "rmtree", "rename", "chmod", "unlink", "replace", "write_text", "mkdir", "ensure_run_state_root"}
    for name in ("_retire", "_remove_error", "_retire_view", "_retired_view", "_retire_snapshot", "_retire_desired_error"):
        names = {n.attr for n in ast.walk(_function(tree, name)) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(_function(tree, name)) if isinstance(n, ast.Name)}
        hits = names & forbidden
        if name == "_retire":
            hits -= {"unlink"}  # the one marker unlink
            calls = [n for n in ast.walk(_function(tree, name)) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "unlink"]
            assert len(calls) == 1 and ast.unparse(calls[0].func.value) == "path"
            assert "postboot_marker_path" in ast.unparse(_function(tree, name))
        assert not hits, (name, hits)
    planner = (COMPONENTS / "germination-engine.py").read_text(encoding="utf-8")
    body = planner[planner.index("def plan_remove"):]
    assert "run_state" not in body.replace("run-state", "") and "run-state" not in body.split('"""')[2]


# --- R6: dark / simulated only ------------------------------------------------------------------------------------------


def _cli(repo, root, *argv):
    return main([*argv, "--simulated-host-root", str(root), "--repo-root", str(repo)])


def _result(out):
    return [json.loads(line)["result"] for line in out.splitlines() if line.startswith("{") and '"result"' in line][-1]


def test_cli_remove_has_no_grant_consumer_and_live_is_a_usage_error(tmp_path, capsys):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "clisim"
    assert main(["sim", "init", "--simulated-host-root", str(root), "--no-postboot"]) == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", "remove", "--system", CID) == 1
    assert "postboot-unmet" in capsys.readouterr().err  # a cold host: remove is NOT covered by the bootstrap exemption
    assert _cli(repo, root, "plan", "install", "--bootstrap", "--system", CID) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest) == 0
    capsys.readouterr()
    before = tree_fp(root)
    assert _cli(repo, root, "plan", "remove", "--system", CID) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    for extra in ((), ("--accept-gates",), ("--accept-gates", GATE)):
        assert _cli(repo, root, "apply", "remove", "--system", CID, "--plan-digest", digest, *extra) == 1
        assert "grant-required" in capsys.readouterr().err
    assert tree_fp(root) == before  # nothing moved
    assert main(["apply", "remove", "--system", CID, "--live", "--plan-digest", digest]) != 0
    assert "usage error" in capsys.readouterr().err


def test_bootstrap_is_refused_for_remove_and_the_exemption_is_still_one_tuple(tmp_path, capsys):
    assert B.BOOTSTRAP_EXEMPTIONS == frozenset({("install", "system", CID, "operator")})
    assert not B.is_exempt("remove", "system", CID, "operator")
    eng = warm(tmp_path)
    with pytest.raises(EngineRefusal, match="bootstrap-refused"):
        eng.plan("remove", "system", CID, bootstrap=True)
    repo = fixture_repo(tmp_path / "cli")
    root = tmp_path / "clisim"
    assert main(["sim", "init", "--simulated-host-root", str(root), "--no-postboot"]) == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", "remove", "--bootstrap", "--system", CID) == 1
    assert "bootstrap-refused" in capsys.readouterr().err


def test_a_cold_host_refuses_remove_postboot_unmet(tmp_path):
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=fixture_repo(tmp_path))
    eng.backend.simulate_boot(BOOT_A)
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.plan("remove", "system", CID)


def test_scheduled_context_and_seat_scope_refuse_remove(tmp_path, capsys):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "clisim"
    assert main(["sim", "init", "--simulated-host-root", str(root)]) == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", "install", "--bootstrap", "--system", CID) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert _cli(repo, root, "apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest) == 0
    capsys.readouterr()
    assert _cli(repo, root, "plan", "remove", "--system", CID, "--context", "scheduled") == 1
    assert "context-refused" in capsys.readouterr().err  # root ops are refused under scheduled (the structural table)
    eng = warm(tmp_path / "e")
    with pytest.raises(EngineRefusal, match="scope-refused"):
        eng.plan("remove", "seat-alice", CID)


def test_the_handler_still_binds_only_to_the_simulated_backend(tmp_path):
    eng = warm(tmp_path)
    handler = eng.backend.handler("engine.config-record.write")
    spoof = type("Live", (), {"evidence_scope": "live"})()
    with pytest.raises(ValueError, match="binds only to the simulated backend"):
        handler.bind_backend(spoof)


# --- R9: self-health after remove -------------------------------------------------------------------------------------------


def test_after_remove_verify_status_and_plan_all_refuse_postboot_unmet_and_ge_verify_is_pinned(tmp_path):
    eng = full(tmp_path)
    assert ge_verify(observed(eng))["state"] == "ready"
    remove_applies(eng)
    for call in (lambda: eng.verify("system", CID), lambda: remove_plan(eng), lambda: eng.plan("configure", "system", CID),
                 lambda: eng.plan("update", "system", CID, source_revs=("rev-1", "rev-2"))):
        with pytest.raises(EngineRefusal, match="postboot-unmet"):
            call()
    out = ge_verify(observed(eng))
    assert out["state"] == "unhealthy"
    summary = {r["id"]: (r["status"], r.get("severity")) for r in out["results"]}
    assert summary == {
        "GE-1-postboot-current": ("fail", "failed"),
        "GE-2-lock-dir": ("fail", "failed"),
        "GE-3-lock-leaves": ("fail", "failed"),
        "GE-4-gates-tree": ("fail", "failed"),
        "GE-5-gate-subtrees": ("fail", "degraded"),
        "GE-6-config-record": ("fail", "degraded"),
        "GE-7-config-coherent": ("fail", "degraded"),
        "GE-8-run-state-modes": ("pass", None),
        "GE-9-no-rollback-incomplete": ("pass", None),
        "GE-10-no-stale-halt": ("pass", None),
        "GE-11-op-registry-digest": ("pass", None),
        "GE-12-no-stuck-rolling-back": ("pass", None),
    }
    details = {r["id"]: r["detail"] for r in out["results"]}
    assert details["GE-1-postboot-current"] == "postboot marker is 'absent', not current for this boot"
    assert details["GE-5-gate-subtrees"] == "configure has not run: no gate subtrees and no config record"  # DEGRADED (Recovery D15 ruling), not a new failure
    assert details["GE-11-op-registry-digest"].startswith("the loaded op-registry digest equals")  # reads the RETAINED bootstrap plan.json


# --- rollback, kill points, the new residual (E5) ---------------------------------------------------------------------------


def snapshot(eng):
    return {"state": handler_state(eng), "marker": marker_bytes(eng), "observed": {k: observed(eng)[k] for k in ("locks", "gates_tree", "gates_subtrees", "config", "revision", "marker")}}


@pytest.mark.parametrize("target", ["config:record", "gates:subtree:system", "gates:tree", f"locks:component:{CID}", "locks:dir"])
def test_a_failed_retire_halts_and_rolls_back_to_a_byte_identical_host(tmp_path, target):
    eng = full(tmp_path)
    before = snapshot(eng)
    plan = remove_plan(eng)
    op = next(o for o in _ops(plan) if o.target == target)
    eng.grant_consumer = AlwaysBound()
    eng.backend.faults.fail = {op.operation_id}
    with pytest.raises(EngineRefusal) as info:
        eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/{_ops(plan)[0].operation_id}": "d" * 64})
    assert info.value.code == "halted"
    assert snapshot(eng) != before  # earlier ops of the run had already retired their subjects
    eng.backend.faults.fail = set()
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert snapshot(eng) == before and coordinator.read_claim(eng.backend.gates_root, "sim", CID) is None
    remove_plan(eng)  # and the host is removable again


@pytest.mark.parametrize("point", KILL_POINTS)
def test_a_kill_on_a_mid_retire_then_reconcile_then_rollback_restores_the_host(tmp_path, point):
    repo = fixture_repo(tmp_path)
    eng = full(tmp_path, repo)
    before = snapshot(eng)
    plan = remove_plan(eng)
    op = next(o for o in _ops(plan) if o.target == "gates:tree")
    eng.grant_consumer = AlwaysBound()
    eng.backend.faults.kill = (op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/{_ops(plan)[0].operation_id}": "d" * 64})
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    assert marker_bytes(eng2) == before["marker"]  # the marker op is last: C3 is still met, so reconcile and rollback are open
    eng2.reconcile_run(run_id, executor_dead=True)
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    assert snapshot(eng2) == before


@pytest.mark.parametrize("point", KILL_POINTS)
def test_e5_residual_a_kill_around_the_marker_unlink_is_postboot_unmet(tmp_path, point):
    """NEW residual E5, pinned beside Recovery's binding residual (a halted pre-marker bootstrap cannot roll back): a kill
    after the marker unlink and before its record write leaves a claimed run that can be neither reconciled nor rolled back
    (C3 is unmet because the marker is gone). The engine builds NO recovery path for it in T5. A kill BEFORE the unlink
    (after-intent) is still recoverable."""

    repo = fixture_repo(tmp_path)
    eng = full(tmp_path, repo)
    before = snapshot(eng)
    plan = remove_plan(eng)
    marker_op = _ops(plan)[-1]
    assert marker_op.kind == "engine.postboot-marker.write" and dict(marker_op.desired)["state"] == "retired"
    eng.grant_consumer = AlwaysBound()
    eng.backend.faults.kill = (marker_op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply("remove", "system", CID, plan_digest=plan.digest, grants={f"{CID}/{_ops(plan)[0].operation_id}": "d" * 64})
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    if point == "after-intent":
        assert marker_bytes(eng2) == before["marker"]  # the unlink never happened
        eng2.reconcile_run(run_id, executor_dead=True)
        assert eng2.rollback(run_id).state == "ROLLED_BACK"
        assert snapshot(eng2) == before
        return
    assert marker_bytes(eng2) is None  # the unlink landed
    for call in (lambda: eng2.reconcile_run(run_id, executor_dead=True), lambda: eng2.rollback(run_id), lambda: eng2.verify("system", CID)):
        with pytest.raises(EngineRefusal, match="postboot-unmet"):
            call()
    assert coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"] == run_id  # still held: pinned, not recovered


def test_the_recoveries_binding_residual_is_still_pinned_in_the_contract_beside_e5():
    text = " ".join((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8").replace("#", " ").split())
    # Recovery signed off the simulated-tier binding 2026-11-10 (T-6466 @6ba21879a5): the pin now carries the discharged wording.
    phrase = ("documented and tested manual recovery (same-boot + reboot) \u2014 T-6466; "
              "simulated-tier binding discharged by Recovery sign-off 2026-11-10")
    discharge = ("DISCHARGE: simulated-tier binding discharged by T-6466 (Recovery sign-off 2026-11-10); "
                 "live remove/update still gated on T-6376")
    assert "Recovery's binding residual" in text and "NEW, E5" in text and "postboot-unmet" in text and phrase in text
    assert discharge in text and "binding pending Recovery sign-off" not in text
    assert "builds no recovery path" not in text and "no recovery path is built" not in text
    doc = yaml.safe_load((REPO_ROOT / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    [row] = [r for r in doc["systems"] if r.get("id") == CID]
    for cell in (row["legs"]["remove"], row["legacy_coverage"]["remove"]):
        gap = " ".join(cell["gap"].split())
        assert "E5" in gap and "Recovery" in gap and "T-6376" in gap and "unit" in gap and "staged" in gap
        assert phrase in gap and "no recovery path is built" not in gap
        assert discharge in gap and "binding pending Recovery sign-off" not in gap
    # Recovery D15 2026-11-10 W2: the binding pre-live condition sits beside BOTH residuals, in the contract comment and in both gaps
    cond = ("BINDING PRE-LIVE CONDITION (Recovery D15 2026-11-10): both residuals are covered by it: no live engine remove or update "
            "until a ratified recovery path exists, or at minimum a documented and tested manual recovery, for both")
    assert cond in text
    for cell in (row["legs"]["remove"], row["legacy_coverage"]["remove"]):
        gap = " ".join(cell["gap"].split())
        assert cond in gap and gap.index("Recovery's binding residual") < gap.index("NEW E5 residual") < gap.index(cond) < gap.index("Live gaps")
    assert text.index("Recovery's binding residual") < text.index("NEW, E5") < text.index(cond) < text.index("Live gaps")


def test_the_ordering_key_is_named_in_the_docstrings_the_contract_comment_and_stays_off_created_at():
    key = ("ordered by the store-minted monotonic ULID run_id (the run dir name; ORG-080 \u00a74); never by a record-body field "
           "such as created_at (Recovery D15 condition 2026-11-10)")
    planner, handlers = load_planner(), load_handlers()
    for text in (planner.plan_remove.__doc__, handlers.__doc__, handlers.EngineBootstrapSim._holds.__doc__):
        assert key in " ".join(text.split())
    contract = " ".join((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8").replace("#", " ").split())
    assert "ordered by the store-minted monotonic ULID run_id (the run dir name; ORG-080 \u00a74); never by a record-body field such as created_at" in contract
    src = (COMPONENTS / "germination_engine_observation.py").read_text(encoding="utf-8")
    assert 'record["created_at"]' not in src
