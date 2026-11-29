"""T-6568: dark harness-manager launch-update protocol over the simulated tier."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from tools.germinate.components import harness_manager_update as U
from tools.germinate.components.tests import test_harness_manager_component as GF1
from tools.germinate.components.tests import test_harness_manager_install as HMI
from tools.germinate.engine.backend import KILL_POINTS, SimulatedKill
from tools.germinate.engine.contract import load_contract
from tools.germinate.engine.escalation import EscalatingHalt
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.registry.contract_digest import compute_contract_digest
from tools.germinate.engine.handlers_digest import compute as compute_handlers_digest
from tools.germinate.engine.components import load_repo_op_registry
from tools.harness_adapter.diagnostics import resolve_launch_config
from tools.harness_launch_spec import canonical_launch_spec, launch_spec_digest
from tools.persona_installer import ACTIVATION_OPERATION_KINDS, InstallOperation, OperationFailed

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
CONTRACT = COMPONENTS / "harness-manager.yaml"
HANDLERS = COMPONENTS / "harness-manager_handlers.py"
HELPER = COMPONENTS / "harness_manager_update.py"
INSTANCE = REPO_ROOT / "instance.yaml"
HM = HMI.HM
HMH = HMI.HMH
REV1 = "1" * 40
REV2 = "2" * 40


def _resolved(persona: str, harness: str) -> tuple[str, dict[str, str | None], str]:
    document = yaml.safe_load(INSTANCE.read_text(encoding="utf-8"))
    role, binding = next(
        (str(role), body)
        for role, body in document["roles"].items()
        if body.get("persona") == persona
    )
    account = binding["account"]
    hub = Path(document["persona_installer"]["mailbox"]["hub"])
    launch = resolve_launch_config(
        document,
        role=role,
        account_home=Path("/home") / account,
        selected_harness=harness,
        bound_persona=persona,
        bound_mailbox=hub / persona,
        mailbox_hub=hub,
    )
    spec = canonical_launch_spec(launch)
    return account, spec, f"{launch.harness}/{launch.profile}"


def _seat(
    persona: str = "mason",
    harness: str = "claude",
    *,
    current: bool = False,
    transition=None,
    ready=True,
    **overrides,
):
    account, desired_spec, runtime = _resolved(persona, harness)
    live_spec = dict(desired_spec)
    if not current:
        live_spec["model"] = "old-model"
    seat = {
        "persona": persona,
        "runtime": {
            "selected": runtime,
            "launch_spec": live_spec,
            "launch_spec_digest": launch_spec_digest(live_spec),
        },
        "readiness": {runtime: ready},
        "transition": transition,
        "seat_state": None,
        "target_manifest_sha256": hashlib.sha256(INSTANCE.read_bytes()).hexdigest(),
        "update_faults": {},
        "update_trace": [],
    }
    seat.update(overrides)
    return account, seat, desired_spec, runtime


def _request(account: str, seat: dict, *, trigger="operator", frm=REV1, to=REV2, extra_desired=None):
    desired = {"update_trigger": trigger}
    desired.update(extra_desired or {})
    return {
        "scope": f"seat-{account}",
        "desired": desired,
        "source_rev_from": frm,
        "source_rev_to": to,
        "observed": {U.HANDLER: {"account": account, "seat": copy.deepcopy(seat)}},
    }


def _plan(account: str, seat: dict, **kwargs):
    return HM.plan_update(_request(account, seat, **kwargs))


def _checkpoint(account: str, seat: dict):
    ops = _plan(account, seat)
    stage = ops[-1]
    assert stage["kind"] == "harness.transition-stage"
    return stage["desired"], ops


def _runtime_op(account: str, checkpoint: dict) -> InstallOperation:
    return InstallOperation(
        operation_id=f"update-relaunch-{account}",
        layer=0,
        kind=U.KIND,
        target=f"{account}:runtime",
        precondition={
            "selected": checkpoint["source_runtime"],
            "launch_spec_digest": checkpoint["outgoing"],
            "transition_id": checkpoint["transition_id"],
        },
        desired={
            **checkpoint,
            "actions": "handoff,marker-write,marker-readback,kill",
            "launch_spec_json": json.dumps({
                "model": "new-model", "effort": "high", "channels": None,
                "permission_mode": "bypassPermissions", "executable": "/bin/claude",
            }, sort_keys=True, separators=(",", ":")),
        },
        inverse={"forward_fix": checkpoint["incoming"]},
        privilege="unprivileged",
        owner=account,
        provenance={},
        execution_scope="staged-cutover",
    )


def _transition_op(raw: dict) -> InstallOperation:
    return InstallOperation(
        operation_id=raw["operation_id"],
        layer=raw["layer"],
        kind=raw["kind"],
        target=raw["target"],
        precondition=raw["precondition"],
        desired=raw["desired"],
        inverse=raw.get("inverse"),
        privilege=raw["privilege"],
        owner=raw["owner"],
        provenance=raw["provenance"],
        execution_scope=raw["execution_scope"],
    )


def test_update_contract_declares_leg_operator_gate_existing_family_and_digest_closure():
    body = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))["component"]
    assert body["legs"]["update"] == "plan_update"
    assert body["desired_schema"]["update_trigger"] == {"enum": ["operator", "scheduled"]}
    gate = next(g for g in body["gates"] if g["id"] == U.GATE)
    assert gate["approval"] == {"class": "operator"} and gate["irreversible"] is False
    assert U.KIND in body["privilege"]["seat"]
    kinds = load_contract(CONTRACT, load_repo_op_registry(REPO_ROOT)).body["privilege"]["seat"]
    assert U.KIND in kinds
    module = ast.parse(HANDLERS.read_text(encoding="utf-8"))
    literal = next(node.value for node in module.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "OP_KINDS" for t in node.targets))
    mapping = ast.literal_eval(literal)
    assert mapping[U.KIND] == ("harness.runtime", "seat")
    digest = compute_handlers_digest(HANDLERS)
    assert "harness_manager_update.py" in digest.files
    assert body["handlers_digest"] == digest.digest
    assert body["contract_digest"] == compute_contract_digest(CONTRACT)


@pytest.mark.parametrize("persona,harness", [("mason", "claude"), ("codex", "codex")])
def test_update_exact_current_is_validated_empty_for_claude_and_codex(persona, harness):
    account, seat, _spec, _runtime = _seat(persona, harness, current=True)
    assert _plan(account, seat) == []


def test_update_optional_run_state_observation_allows_absent_seat_but_refuses_foreign_account():
    account, seat, _spec, _runtime = _seat(current=True)
    request = _request(account, seat)
    request["observed"][U.RUN_STATE_HANDLER] = {"account": account, "seat": None}
    assert HM.plan_update(request) == []
    request["observed"][U.RUN_STATE_HANDLER]["account"] = "foreign-account"
    with pytest.raises(HM.PlanRefused, match="run-state observation.*foreign-account"):
        HM.plan_update(request)


def _legacy_committed():
    return {
        "transition_id": "t-legacy-configure",
        "outgoing": "claude/interactive-subscription",
        "incoming": "codex/interactive-chatgpt",
        "phase": "committed",
    }


def test_update_exact_current_noop_accepts_legacy_configure_committed_checkpoint():
    account, seat, _spec, _runtime = _seat(current=True, transition=_legacy_committed())
    assert _plan(account, seat) == []


def test_update_stages_over_exact_legacy_configure_committed_checkpoint():
    legacy = _legacy_committed()
    account, seat, _spec, _runtime = _seat(transition=legacy)
    ops = _plan(account, seat)
    stage = ops[-1]
    assert stage["kind"] == "harness.transition-stage"
    assert stage["precondition"] == legacy
    assert stage["desired"]["kind"] == "relaunch"


def test_update_refuses_malformed_legacy_committed_checkpoint():
    malformed = _legacy_committed() | {"unexpected": "field"}
    account, seat, _spec, _runtime = _seat(current=True, transition=malformed)
    with pytest.raises(HM.PlanRefused, match="wrong fields"):
        _plan(account, seat)


@pytest.mark.parametrize("field", ["model", "effort"])
@pytest.mark.parametrize("value", ["-x", "a b", "a;b", ""], ids=["leading-dash", "space", "semicolon", "empty"])
def test_update_token_guard_refuses_exact_adversarial_values(field, value):
    spec = {"model": "ok", "effort": "high", "channels": "plugin:telegram@official", "permission_mode": "bypassPermissions", "executable": "/bin/claude"}
    spec[field] = value
    with pytest.raises(U.UpdatePlanRefused, match=field):
        U.validate_launch_tokens(spec)


def test_update_token_guard_allows_null_and_does_not_apply_to_channels_executable_or_permission_mode():
    U.validate_launch_tokens({
        "model": None,
        "effort": None,
        "channels": "plugin:telegram@claude-plugins-official",
        "permission_mode": "value with spaces",
        "executable": "/home/claude/.local/bin/claude",
    })


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda s: s.update(transition={"phase": "compensation-failed"}), "compensation failed"),
        (lambda s: s.update(transition={"phase": "preparing", "transition_id": "foreign"}), "already preparing"),
        (lambda s: s.update(seat_state={"schema": "pantheon-seat-state/v1", "state": "deep-sleep", "reason": "test"}), "vetoes activation"),
        (
            lambda s: s.update(
                run_state="paused",
                seat_state=HMI._u5_pause("agent_sub1"),
                observed_at=HMI.OBSERVED_AT,
            ),
            "vetoes activation",
        ),
        (lambda s: s.update(target_manifest_sha256="0" * 64), "instance.yaml"),
    ],
)
def test_update_current_noop_still_refuses_r1_r5_sleep_and_clone_drift(mutate, match):
    account, seat, _spec, _runtime = _seat(current=True)
    mutate(seat)
    if seat["seat_state"] is not None:
        seat["observed_at"] = "2026-11-23T00:00:00Z"
    with pytest.raises(HM.PlanRefused, match=match):
        _plan(account, seat)


def test_update_refuses_system_scope_request_harness_and_malformed_revisions():
    account, seat, _spec, _runtime = _seat()
    req = _request(account, seat)
    req["scope"] = "system"
    with pytest.raises(HM.PlanRefused, match="seat scope"):
        HM.plan_update(req)
    with pytest.raises(HM.PlanRefused, match="must not name.*harness"):
        _plan(account, seat, extra_desired={"harness": "claude"})
    for frm, to in (("short", REV2), (REV1, "short"), ("A" * 40, REV2)):
        with pytest.raises(HM.PlanRefused, match="40-hex"):
            _plan(account, seat, frm=frm, to=to)


def test_update_stage_is_u1_pre_activation_prefix_then_one_transition_stage():
    account, seat, _spec, _runtime = _seat()
    checkpoint, ops = _checkpoint(account, seat)
    assert ops[-1]["kind"] == "harness.transition-stage"
    assert checkpoint["kind"] == "relaunch" and checkpoint["phase"] == U.PHASE_PREPARING
    assert checkpoint["outgoing"] == seat["runtime"]["launch_spec_digest"]
    assert all(op["execution_scope"] == "staged-cutover" for op in ops)
    assert not ({op["kind"] for op in ops[:-1]} & set(ACTIVATION_OPERATION_KINDS))
    assert ops[-1]["layer"] > max((op["layer"] for op in ops[:-1]), default=-1)


def test_update_scheduled_stages_only_then_never_emits_relaunch_or_commit():
    account, seat, _spec, _runtime = _seat()
    checkpoint, ops = _checkpoint(account, seat)
    assert not {U.KIND, "harness.transition-commit"} & {op["kind"] for op in ops}
    seat["transition"] = checkpoint
    assert _plan(account, seat, trigger="scheduled") == []


def test_update_a1_live_digest_drift_refuses_cutover():
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    seat["runtime"]["launch_spec"]["model"] = "drifted-model"
    seat["runtime"]["launch_spec_digest"] = launch_spec_digest(seat["runtime"]["launch_spec"])
    with pytest.raises(HM.PlanRefused, match="live launch digest drifted"):
        _plan(account, seat)


def test_update_a1_changed_desired_atomically_supersedes_one_checkpoint(monkeypatch):
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    real = U._target_launch

    def changed(*args, **kwargs):
        result = real(*args, **kwargs)
        result["spec"]["model"] = "newer-model"
        result["digest"] = launch_spec_digest(result["spec"])
        return result

    monkeypatch.setattr(U, "_target_launch", changed)
    ops = _plan(account, seat)
    stages = [op for op in ops if op["kind"] == "harness.transition-stage"]
    assert len(stages) == 1
    assert stages[0]["precondition"] == checkpoint
    assert stages[0]["desired"]["outgoing"] == checkpoint["outgoing"]
    assert stages[0]["desired"]["incoming"] != checkpoint["incoming"]


@pytest.mark.parametrize("trigger", ["operator", "scheduled"])
def test_update_a1_changed_desired_after_old_effect_supersedes_from_current_live(
    monkeypatch, trigger
):
    account, seat, desired_spec, runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    seat["runtime"] = {
        "selected": runtime,
        "launch_spec": desired_spec,
        "launch_spec_digest": checkpoint["incoming"],
    }
    seat["readiness"] = {runtime: True}
    real = U._target_launch

    def changed(*args, **kwargs):
        result = real(*args, **kwargs)
        result["spec"]["model"] = "newer-model"
        result["digest"] = launch_spec_digest(result["spec"])
        return result

    monkeypatch.setattr(U, "_target_launch", changed)
    ops = _plan(account, seat, trigger=trigger)
    [stage] = [op for op in ops if op["kind"] == "harness.transition-stage"]
    assert stage is ops[-1]
    assert stage["precondition"] == checkpoint
    assert stage["desired"]["outgoing"] == checkpoint["incoming"]
    assert stage["desired"]["incoming"] != checkpoint["incoming"]
    assert not {U.KIND, "harness.transition-commit"} & {op["kind"] for op in ops}


def test_update_e2_relaunch_plan_excludes_commit_then_forward_fix_commits():
    account, seat, desired_spec, runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    [relaunch] = _plan(account, seat)
    assert relaunch["kind"] == U.KIND and relaunch["gate"] == U.GATE
    assert relaunch["execution_scope"] == "staged-cutover"
    seat["runtime"] = {"selected": runtime, "launch_spec": desired_spec, "launch_spec_digest": checkpoint["incoming"]}
    seat["readiness"][runtime] = True
    [commit] = _plan(account, seat)
    assert commit["kind"] == "harness.transition-commit"
    assert commit["desired"]["phase"] == U.PHASE_COMMITTED
    seat["transition"] = commit["desired"]
    assert _plan(account, seat) == []


def test_update_c1_scheduled_state_gate_precedes_effectiveness_and_noop():
    account, seat, desired_spec, runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    seat["runtime"] = {"selected": "codex/foreign", "launch_spec": desired_spec, "launch_spec_digest": checkpoint["incoming"]}
    seat["readiness"] = {runtime: False}
    [mark] = _plan(account, seat, trigger="scheduled")
    assert mark["kind"] == "harness.transition-stage"
    assert mark["desired"]["phase"] == U.PHASE_NEEDS_REPAIR
    assert mark["desired"]["reason"] == "source-runtime-changed"
    seat["transition"] = mark["desired"]
    assert _plan(account, seat, trigger="scheduled") == []
    with pytest.raises(HM.PlanRefused, match="needs repair"):
        _plan(account, seat)


@pytest.mark.parametrize("trigger", ["operator", "scheduled"])
@pytest.mark.parametrize("fault", ["not-ready", "source-runtime-changed"])
def test_update_c1_effect_applied_ineffective_observation_marks_and_escalates_once(
    tmp_path, trigger, fault
):
    account, seat, desired_spec, runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    selected = runtime if fault == "not-ready" else "codex/fallback"
    seat["runtime"] = {
        "selected": selected,
        "launch_spec": desired_spec,
        "launch_spec_digest": checkpoint["incoming"],
    }
    seat["readiness"] = {runtime: fault != "not-ready", selected: fault != "not-ready"}
    eng = _update_engine(tmp_path, seat)
    plan = _engine_plan(eng, trigger)
    [mark] = plan.nodes[0].operations
    assert mark.kind == "harness.transition-stage"
    assert mark.desired["phase"] == U.PHASE_NEEDS_REPAIR
    assert mark.desired["escalation_count"] == "1"
    assert mark.desired["reason"] == fault
    assert U.KIND not in {op.kind for op in plan.nodes[0].operations}
    with pytest.raises(EngineRefusal, match="EscalatingHalt"):
        _engine_apply(eng, plan, trigger)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", GF1.CID)["run_id"]
    store, run_tuple = eng._find_run(run_id)
    with store.open(run_tuple) as handle:
        record = handle.read_record()
        events = [json.loads(line) for line in handle.read_transcript()]
    [marker] = record["halted"]["escalations"]
    assert marker["recipient"] == "recovery" and marker["op_id"] == mark.operation_id
    assert [e["op_id"] for e in events if e["event"] == "escalation.page"] == [mark.operation_id]
    persisted = eng.backend.handler(U.KIND).dump_state()["seats"][account]
    assert persisted["transition"] == dict(mark.desired)
    assert _plan(account, persisted, trigger="scheduled") == []
    assert _plan(account, persisted, trigger="scheduled") == []
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    with store.open(run_tuple) as handle:
        rolled = handle.read_record()
        rolled_events = [json.loads(line) for line in handle.read_transcript()]
    assert rolled["rollback_incomplete"]["outstanding_inverses"] == [mark.operation_id]
    assert [e["op_id"] for e in rolled_events if e["event"] == "escalation.page"] == [mark.operation_id]
    assert eng.backend.handler(U.KIND).dump_state()["seats"][account]["transition"] == dict(mark.desired)


@pytest.mark.parametrize("fault", ["marker_write", "marker_readback"])
def test_runtime_relaunch_marker_failures_never_kill_or_change_runtime(fault):
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    seat["update_faults"] = {fault: True}
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    op = _runtime_op(account, checkpoint)
    before = copy.deepcopy(seat["runtime"])
    assert sim.preflight(op).ok
    with pytest.raises(OperationFailed, match="marker"):
        sim.execute(op)
    after = sim.dump_state()["seats"][account]
    assert after["runtime"] == before
    assert "kill" not in after["update_trace"]
    assert sim.can_rollback(sim.rollback_intent(op)).classification == "not-applied"


def test_runtime_relaunch_trace_is_handoff_marker_write_readback_kill_and_no_launch():
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    op = _runtime_op(account, checkpoint)
    mutation, evidence = sim.execute(op)
    after = sim.dump_state()["seats"][account]
    assert evidence.ok and mutation.changed
    assert after["update_trace"] == ["handoff", "marker-write", "marker-readback", "kill", "controller-runtime-record"]
    assert not any("launch" in event for event in after["update_trace"])
    assert after["runtime"]["selected"] == checkpoint["source_runtime"]


def test_runtime_relaunch_preflight_refuses_checkpoint_extra_field_drift():
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint | {"foreign": "drift"}
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    assert not sim.preflight(_runtime_op(account, checkpoint)).ok


def test_update_initial_stage_preflight_requires_exact_none_transition():
    account, seat, _spec, _runtime = _seat()
    stage = _transition_op(_plan(account, seat)[-1])
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    assert sim.preflight(stage).ok
    raced = copy.deepcopy(seat)
    raced["transition"] = {"foreign": "post-plan-race"}
    sim.load_state({"seats": {account: raced}})
    before = sim.dump_state()
    assert not sim.preflight(stage).ok
    with pytest.raises(OperationFailed, match="transition moved"):
        sim.execute(stage)
    assert sim.dump_state() == before


def test_update_supersession_preflight_refuses_checkpoint_extra_field_race(monkeypatch):
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    real = U._target_launch

    def changed(*args, **kwargs):
        result = real(*args, **kwargs)
        result["spec"]["model"] = "newer-model"
        result["digest"] = launch_spec_digest(result["spec"])
        return result

    monkeypatch.setattr(U, "_target_launch", changed)
    stage = _transition_op(_plan(account, seat)[-1])
    seat["transition"] = checkpoint | {"foreign": "post-plan-race"}
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    before = sim.dump_state()
    assert not sim.preflight(stage).ok
    with pytest.raises(OperationFailed, match="transition moved"):
        sim.execute(stage)
    assert sim.dump_state() == before


def test_update_commit_preflight_refuses_checkpoint_extra_field_race():
    account, seat, desired_spec, runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    seat["runtime"] = {
        "selected": runtime,
        "launch_spec": desired_spec,
        "launch_spec_digest": checkpoint["incoming"],
    }
    commit = _transition_op(_plan(account, seat)[0])
    seat["transition"] = checkpoint | {"foreign": "post-plan-race"}
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    before = sim.dump_state()
    assert not sim.preflight(commit).ok
    with pytest.raises(OperationFailed, match="transition moved"):
        sim.execute(commit)
    assert sim.dump_state() == before


@pytest.mark.parametrize(
    "fault,reason",
    [
        ({"result_digest": "f" * 64}, "wrong-digest"),
        ({"result_ready": False}, "not-ready"),
        ({"result_selected": "codex/fallback"}, "source-runtime-changed"),
    ],
)
def test_runtime_relaunch_ineffective_result_needs_repair_once(fault, reason):
    account, seat, _spec, _runtime = _seat()
    checkpoint, _ops = _checkpoint(account, seat)
    seat["transition"] = checkpoint
    seat["update_faults"] = fault
    sim = HMH.HarnessUpdateSim()
    sim.load_state({"seats": {account: seat}})
    op = _runtime_op(account, checkpoint)
    with pytest.raises(EscalatingHalt):
        sim.execute(op)
    after = sim.dump_state()["seats"][account]
    assert after["transition"]["phase"] == U.PHASE_NEEDS_REPAIR
    assert after["transition"]["escalation_count"] == "1"
    assert reason in after["transition"]["reason"]
    assert not sim.preflight(op).ok
    with pytest.raises(OperationFailed, match="runtime or checkpoint moved"):
        sim.execute(op)
    assert sim.dump_state()["seats"][account]["transition"]["escalation_count"] == "1"
    assert not sim.verify_operation(op).ok


def test_update_planner_and_handler_have_no_live_launch_import_or_call():
    banned = {"subprocess", "tools.runtime_controller", "tools.persona_bringup", "tools.harness"}
    for path in (COMPONENTS / "harness-manager.py", HELPER, HANDLERS):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = set()
        calls = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module or "")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.add(node.func.id)
        assert not {name for name in imports if name in banned or name.startswith("tools.runtime_controller")}
        assert not {"Popen", "run", "execv", "system", "start_runtime", "launch_runtime"} & calls


def _update_engine(tmp_path, seat):
    repo = GF1._repo(tmp_path)
    eng = GF1._engine(tmp_path, repo, seat)
    install = eng.backend.handler("unit-fire")
    install.add_seat(GF1.ACCT)
    eng.backend.save()
    return eng


def _seed_run_state(eng, account, run_state):
    eng.backend.handler("harness.run-state-commit").load_state(
        {"seats": {account: {"run_state": run_state}}}
    )
    eng.backend.save()


def _engine_plan(eng, trigger="operator"):
    return eng.plan("update", GF1.SCOPE, GF1.CID, desired={"update_trigger": trigger}, source_revs=(REV1, REV2))


def _engine_apply(eng, plan, trigger="operator"):
    return eng.apply(
        "update", GF1.SCOPE, GF1.CID,
        desired={"update_trigger": trigger}, source_revs=(REV1, REV2),
        plan_digest=plan.digest, accept_gates=frozenset(),
    )


def test_update_same_process_three_run_convergence_then_exact_noop(tmp_path):
    account, seat, _spec, _runtime = _seat()
    assert account == GF1.ACCT
    eng = _update_engine(tmp_path, seat)
    stage = _engine_plan(eng)
    assert stage.nodes[0].operations[-1].kind == "harness.transition-stage"
    assert _engine_apply(eng, stage)[0].state == "SATISFIED"
    relaunch = _engine_plan(eng)
    assert [op.kind for op in relaunch.nodes[0].operations] == [U.KIND]
    assert _engine_apply(eng, relaunch)[0].state == "SATISFIED"
    commit = _engine_plan(eng)
    assert [op.kind for op in commit.nodes[0].operations] == ["harness.transition-commit"]
    assert _engine_apply(eng, commit)[0].state == "SATISFIED"
    assert _engine_plan(eng).nodes[0].operations == ()


@pytest.mark.parametrize("current", [True, False], ids=["exact-current", "drifted"])
@pytest.mark.parametrize("trigger", ["operator", "scheduled"])
def test_update_same_process_separate_run_state_pause_refuses_before_any_plan(
    tmp_path, current, trigger
):
    account, seat, _spec, _runtime = _seat(current=current)
    eng = _update_engine(tmp_path, seat)
    _seed_run_state(eng, account, "paused")
    with pytest.raises(EngineRefusal, match="run_state.*paused"):
        _engine_plan(eng, trigger)


@pytest.mark.parametrize("point", KILL_POINTS)
def test_update_stage_kill_points_restore_preimages_or_leave_one_preparing_stage(tmp_path, point):
    _account, seat, _spec, _runtime = _seat()
    eng = _update_engine(tmp_path, seat)
    before = json.loads(eng.backend._state_path().read_text(encoding="utf-8"))
    runtime_before = copy.deepcopy(seat["runtime"])
    stage = _engine_plan(eng)
    checkpoint_op = stage.nodes[0].operations[-1]
    eng.backend.faults.kill = (checkpoint_op.operation_id, point)
    with pytest.raises(SimulatedKill):
        _engine_apply(eng, stage)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", GF1.CID)["run_id"]
    outcome = eng.reconcile_run(run_id, executor_dead=True)
    if point in ("after-manifest", "after-record"):
        assert outcome.state == "SATISFIED"
        transition = eng.backend.handler(U.KIND).dump_state()["seats"][GF1.ACCT]["transition"]
        assert transition == dict(checkpoint_op.desired)
    else:
        assert outcome.state == "HALTED"
        assert eng.rollback(run_id).state == "ROLLED_BACK"
        after_state = json.loads(eng.backend._state_path().read_text(encoding="utf-8"))
        assert after_state["handlers"]["installer-files"]["entries"] == before["handlers"]["installer-files"]["entries"]
        after_state["handlers"]["installer-files"]["events"] = []
        assert after_state == before
    runtime_after = eng.backend.handler(U.KIND).dump_state()["seats"][GF1.ACCT]["runtime"]
    assert runtime_after == runtime_before


@pytest.mark.parametrize("point", KILL_POINTS)
def test_update_commit_kill_points_restore_preparing_or_finish_committed(tmp_path, point):
    _account, seat, _spec, _runtime = _seat()
    eng = _update_engine(tmp_path, seat)
    stage = _engine_plan(eng)
    _engine_apply(eng, stage)
    relaunch = _engine_plan(eng)
    _engine_apply(eng, relaunch)
    commit = _engine_plan(eng)
    [commit_op] = commit.nodes[0].operations
    preparing = copy.deepcopy(
        eng.backend.handler(U.KIND).dump_state()["seats"][GF1.ACCT]["transition"]
    )
    runtime_before = copy.deepcopy(
        eng.backend.handler(U.KIND).dump_state()["seats"][GF1.ACCT]["runtime"]
    )
    eng.backend.faults.kill = (commit_op.operation_id, point)
    with pytest.raises(SimulatedKill):
        _engine_apply(eng, commit)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", GF1.CID)["run_id"]
    outcome = eng.reconcile_run(run_id, executor_dead=True)
    if point in ("after-manifest", "after-record"):
        assert outcome.state == "SATISFIED"
        expected = dict(commit_op.desired)
    else:
        assert outcome.state == "HALTED"
        assert eng.rollback(run_id).state == "ROLLED_BACK"
        expected = preparing
    after = eng.backend.handler(U.KIND).dump_state()["seats"][GF1.ACCT]
    assert after["transition"] == expected
    assert after["runtime"] == runtime_before


@pytest.mark.parametrize("point", KILL_POINTS)
def test_update_relaunch_kill_points_never_restore_outgoing_pin(tmp_path, point):
    _account, seat, _spec, _runtime = _seat()
    eng = _update_engine(tmp_path, seat)
    stage = _engine_plan(eng)
    checkpoint = stage.nodes[0].operations[-1].desired
    _engine_apply(eng, stage)
    relaunch = _engine_plan(eng)
    [op] = relaunch.nodes[0].operations
    eng.backend.faults.kill = (op.operation_id, point)
    with pytest.raises(SimulatedKill):
        _engine_apply(eng, relaunch)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", GF1.CID)["run_id"]
    restarted = eng
    outcome = restarted.reconcile_run(run_id, executor_dead=True)
    if point in ("after-manifest", "after-record"):
        assert outcome.state == "SATISFIED"
    else:
        assert outcome.state == "HALTED"
        assert restarted.rollback(run_id).state == "ROLLED_BACK"
    live = restarted.backend.handler(U.KIND).dump_state()["seats"][GF1.ACCT]["runtime"]["launch_spec_digest"]
    expected = checkpoint["outgoing"] if point == "after-intent" else checkpoint["incoming"]
    assert live == expected


def test_update_all_control_plane_personas_resolve_including_codex_sources():
    document = yaml.safe_load(INSTANCE.read_text(encoding="utf-8"))
    seen = set()
    for body in document["roles"].values():
        persona, harness = body["persona"], body["harness"].removesuffix("-code")
        if harness not in {"claude", "codex"}:
            continue
        _account, spec, runtime = _resolved(persona, harness)
        U.validate_launch_tokens(spec)
        assert runtime.startswith(harness + "/")
        seen.add(harness)
    assert seen == {"claude", "codex"}
