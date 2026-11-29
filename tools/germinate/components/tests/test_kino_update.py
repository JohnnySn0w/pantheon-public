"""T-5966: the kino update leg (Recovery D15 K1-K3, K7): lock, reconcile authority, smoke gate, receipt, rollback.

Sim-only, on a tmp checkout over a simulated host. An autouse fixture points the deploy
flock and the state dir at tmp_path and clears the reconcile channel and the autodeploy
flag, so no test takes /tmp/kino_pwa_autodeploy.lock or touches production kino,
systemctl, sudo, /opt or /home/claude. Failures are injected through the simulated organ's
``faults`` counters (fail N times), never through a live step.
"""

from __future__ import annotations

import ast
import fcntl
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tools import kino_pwa_autodeploy as AD
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.run_state import RunStore
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.registry.contract_digest import compute_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = ("kino.yaml", "kino.py", "kino_handlers.py", "kino.invariants.yaml")
CID = "kino"
SCOPE = "system"
KIND = "kino.adopt-attest"
GATES = frozenset({"kino-adopt", "kino-redeploy"})
A, B, C = "a" * 40, "b" * 40, "c" * 40
UNIT = (
    "[Service]\nWorkingDirectory=/opt/pantheon-pwa\n"
    "ExecStart=/home/claude/.bun/bin/bun run src/daemon/main.ts\nUser=claude\n"
)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """No test may take the real /tmp lock, write the real state dir or read a live reconcile channel."""

    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "deploy.lock"))
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT", "PANTHEON_PWA_AUTODEPLOY_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def test_the_isolation_fixture_is_active(tmp_path):
    assert AD._lockfile() == str(tmp_path / "deploy.lock") != AD._DEFAULT_LOCKFILE


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    directory = repo / "tools" / "germinate" / "components"
    directory.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, directory / name)
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(directory / "kino.yaml"))])
    return repo


def _handler(eng):
    return eng.backend.handler(KIND)


def _state(eng):
    return _handler(eng).dump_state()


def _write(eng, mutate) -> None:
    """TEST HELPER: edit the simulated organ in place and persist it."""

    state = _state(eng)
    mutate(state)
    _handler(eng).load_state(state)
    eng.backend.save()


def _seed_running(state) -> None:
    """TEST HELPER (labelled): a running kino at A, a fetched B and C, and a supervisor authorization for B."""

    state["service"].update(active=True, unit_text=UNIT)
    state["deploy"].update(present=True, sha=A, tree=A)
    state["checkout"]["head"] = A
    state["known_shas"] = [A, B, C]
    state["timer_state_sha"] = A
    state["reconcile"].update(authorized_sha=B, consumed=False)


@pytest.fixture
def eng(tmp_path):
    engine = H.engine(tmp_path, _repo(tmp_path))
    _write(engine, _seed_running)
    return engine


def _ops(plan):
    [node] = plan.nodes
    return node.operations


def _plan(eng, revs=(A, B)):
    return eng.plan("update", SCOPE, CID, source_revs=revs)


def _update(eng, revs=(A, B), **kwargs):
    plan = _plan(eng, revs)
    [outcome] = eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=revs, accept_gates=kwargs.pop("gates", GATES), **kwargs)
    return plan, outcome


def _run_id(eng):
    return coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def _hold(path):
    fd = open(path, "w")  # noqa: SIM115 -- the test holds another deployer's flock
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _set_faults(eng, **faults):
    _write(eng, lambda s: s["faults"].update(faults))


# --- the plan and the apply --------------------------------------------------------------


def test_update_plans_advance_gate_deploy_in_order(eng):
    ops = _ops(_plan(eng))
    assert [(o.layer, o.kind) for o in ops] == [
        (0, "kino.update-advance"), (1, "kino.update-gate"), (2, "kino.update-deploy"),
    ]
    assert [o.rollback_on_halt for o in ops] == [False, False, True]
    assert [o.gate for o in ops] == [None, None, "kino-redeploy"]
    assert {o.privilege for o in ops} == {"seat"}


def test_update_without_the_redeploy_gate_moves_nothing(eng):
    plan = _plan(eng)
    with pytest.raises(EngineRefusal) as info:
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B))
    assert info.value.code == "gate-unanswered"
    state = _state(eng)
    assert state["checkout"]["head"] == A and state["reconcile"]["consumed"] is False


def test_update_applies_and_records_receipt_prev_new_sha(eng):
    plan, outcome = _update(eng)
    assert outcome.state == "SATISFIED"
    state = _state(eng)
    assert state["deploy"] == {"present": True, "sha": B, "tree": B}
    assert state["timer_state_sha"] == B and state["checkout"]["head"] == B
    assert state["service"]["restarts"] == 1 and state["service"]["active"] and state["reconcile"]["consumed"] is True
    assert state["last_update"] == {
        "receipt_schema": "kino-update-receipt/v1", "prev_sha": A, "new_sha": B, "advance_via": "repo_reconciler ff-advance",
        "authorized_sha": B, "gate": "smoke:build", "rsync": "no --delete",
    }
    deploy = _ops(plan)[2]
    store = RunStore(eng.backend.run_state_root(SCOPE))
    with store.open(store.find(outcome.run_id)) as handle:
        wal = handle.wal()
        receipt, _ = wal.read_receipt_by_ref(wal.classify_prefix(op_id=deploy.operation_id).receipt_ref)
        assert [r["op_id"] for r in handle.read_record()["receipts"]] == [o.operation_id for o in _ops(plan)]
    assert f"{A} -> {B}" in str(receipt.receipt_payload) and deploy.desired["prev_sha"] == A


def test_rerun_with_from_equal_to_plans_nothing(eng):
    _update(eng)
    assert _ops(_plan(eng, (B, B))) == ()


def test_from_rev_must_match_deployed(eng):
    with pytest.raises(EngineRefusal, match="not the deployed SHA") as info:
        _plan(eng, (B, C))
    assert info.value.code == "plan-refused"


def test_update_needs_both_revs_as_full_shas(eng):
    with pytest.raises(EngineRefusal, match="40-hex"):
        _plan(eng, ("abc", B))


def test_unhealthy_organ_refuses_update(eng):
    _write(eng, lambda s: s["service"].update(active=False))
    with pytest.raises(EngineRefusal, match="not active"):
        _plan(eng)


def test_unfetched_to_rev_refuses(eng):
    _write(eng, lambda s: s["reconcile"].update(authorized_sha="d" * 40))
    with pytest.raises(EngineRefusal, match="not among the fetched"):
        _plan(eng, (A, "d" * 40))


# --- K2: one deployer at a time ----------------------------------------------------------------


def test_held_flock_refuses_plan_and_touches_nothing(eng, tmp_path):
    before = _state(eng)
    fd = _hold(tmp_path / "deploy.lock")
    try:
        with pytest.raises(EngineRefusal, match="deploy lock .* is held by another deployer") as info:
            _plan(eng)
    finally:
        fd.close()
    assert info.value.code == "plan-refused" and _state(eng) == before


def test_apply_replans_and_refuses_a_lock_taken_after_the_plan(eng, tmp_path):
    plan = _plan(eng)
    fd = _hold(tmp_path / "deploy.lock")
    try:
        with pytest.raises(EngineRefusal, match="deploy lock .* is held") as info:
            eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    finally:
        fd.close()
    assert info.value.code == "plan-refused"
    state = _state(eng)
    assert state["checkout"]["head"] == A and state["reconcile"]["consumed"] is False and state["deploy"]["sha"] == A


@pytest.mark.parametrize("index", [0, 1, 2])
def test_every_actuating_op_preflight_refuses_a_held_lock(eng, tmp_path, index):
    """Defence in depth under the planner check: the handler's own preflight re-probes the one flock."""

    op = _ops(_plan(eng))[index]
    if index == 2:  # the deploy op also needs the gate to have passed
        _write(eng, lambda s: s.update(gate_passed_sha=B) or s["checkout"].update(head=B))
    elif index == 1:
        _write(eng, lambda s: s["checkout"].update(head=B))
    assert _handler(eng).preflight(op.to_install_operation()).ok
    fd = _hold(tmp_path / "deploy.lock")
    try:
        result = _handler(eng).preflight(op.to_install_operation())
    finally:
        fd.close()
    assert not result.ok and "deploy lock" in result.detail and "K2" in result.detail


def test_the_leg_and_the_timer_main_share_one_lock(eng, tmp_path, monkeypatch):
    # (1) a leg-held lock makes the timer's main() exit EXIT_LOCK before any fetch
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_ENABLED", "1")
    monkeypatch.setattr(AD, "fetch_origin_sha", lambda: pytest.fail("main must not fetch while the lock is held"))
    with AD.deploy_lock():
        assert AD.main() == AD.EXIT_LOCK
    # (2) the timer's main() holding the lock makes the leg refuse
    monkeypatch.setattr(AD, "fetch_origin_sha", lambda: (False, "stubbed: no network"))
    assert AD.main() == AD.EXIT_FETCH
    held = AD.main._lock_fd
    try:
        with pytest.raises(EngineRefusal, match="deploy lock .* is held"):
            _plan(eng)
    finally:
        held.close()
    assert _ops(_plan(eng))  # released: plannable again


def test_acquire_deploy_lock_raises_typed_errors(tmp_path):
    path = str(tmp_path / "x.lock")
    first = AD.acquire_deploy_lock(path)
    try:
        with pytest.raises(AD.DeployLockHeld) as held:
            AD.acquire_deploy_lock(path)
        assert held.value.lockfile == path
    finally:
        first.close()
    with pytest.raises(AD.DeployLockUnavailable) as gone:
        AD.acquire_deploy_lock(str(tmp_path / "no-such-dir" / "x.lock"))
    assert gone.value.lockfile.endswith("x.lock")


def test_timer_lock_messages_and_exit_codes_are_unchanged(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_ENABLED", "1")
    monkeypatch.setattr(AD, "fetch_origin_sha", lambda: (False, "stubbed"))
    fd = _hold(tmp_path / "deploy.lock")
    try:
        assert AD.main() == AD.EXIT_LOCK
    finally:
        fd.close()
    assert f"lock {tmp_path / 'deploy.lock'} held by another instance; another fire is in progress" in capsys.readouterr().err
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "missing" / "d.lock"))
    assert AD.main() == AD.EXIT_GENERIC
    assert "could not open lockfile" in capsys.readouterr().err


def _constants(name):
    path = name if isinstance(name, Path) else COMPONENTS / name
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_lock_path_is_imported_not_retyped():
    # T-6587 PR-2: the live kino modules (outside components/) are covered too; they take the lockfile as an argument
    live = [REPO_ROOT / "tools" / "germinate" / "kino_live.py", REPO_ROOT / "tools" / "germinate" / "kino_operator.py"]
    for name in ("kino.py", "kino_handlers.py", *live):
        for value in _constants(name):
            assert "kino_pwa_autodeploy.lock" not in value and not value.startswith("/tmp/"), (name, value)
    assert "AD._lockfile()" in (COMPONENTS / "kino_handlers.py").read_text(encoding="utf-8")


# --- K3: the reconcile authority -----------------------------------------------------------------


def test_no_authorization_refuses_with_no_pull_fallback(eng):
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=None))
    with pytest.raises(EngineRefusal, match="no supervisor reconcile authorization.*no legacy pull fallback") as info:
        _plan(eng)
    assert info.value.code == "plan-refused"


def test_authorization_for_another_sha_refuses(eng):
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C))
    with pytest.raises(EngineRefusal, match="exact-SHA authority"):
        _plan(eng)


def test_authorization_is_one_shot(eng):
    plan = _plan(eng)
    op = _ops(plan)[0]
    _write(eng, lambda s: s["reconcile"].update(consumed=True))  # consumed after the plan
    result = _handler(eng).preflight(op.to_install_operation())
    assert not result.ok and "already consumed" in result.detail
    with pytest.raises(EngineRefusal, match="already consumed") as info:
        _plan(eng)
    assert info.value.code == "plan-refused" and _state(eng)["checkout"]["head"] == A


def test_a_non_fast_forward_target_is_refused_and_never_rewound(eng):
    _write(eng, lambda s: s["checkout"].update(head=C))  # checkout is ahead: B is an ancestor
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED .*not a fast-forward"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    assert _state(eng)["checkout"]["head"] == C


def test_reconcile_adapter_or_refuse_without_env_is_deployrefused():
    with pytest.raises(AD.DeployRefused, match="no legacy git pull --ff-only fallback"):
        AD.reconcile_adapter_or_refuse()


def test_a_half_set_channel_env_is_deployrefused(monkeypatch, tmp_path):
    monkeypatch.setenv("PANTHEON_REPO_RECONCILE_AUTHORIZATION", str(tmp_path / "auth.json"))
    with pytest.raises(AD.DeployRefused):
        AD.reconcile_adapter_or_refuse()


def test_the_timer_keeps_its_legacy_fallback_unchanged():
    assert AD._production_reconcile_adapter() is None  # no channel env: _deploy still takes the pull path


def test_leg_never_calls_pull_ff_only():
    for name in ("kino.py", "kino_handlers.py"):
        text = (COMPONENTS / name).read_text(encoding="utf-8")
        assert "pull --ff-only" not in text and "git pull" not in text, name


# --- K7: the autodeploy flag governs the timer only ------------------------------------------------


@pytest.mark.parametrize("flag", [None, "0", "1"])
def test_flag_is_ignored_by_the_leg(eng, monkeypatch, flag):
    if flag is not None:
        monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_ENABLED", flag)
    plan, outcome = _update(eng)
    assert [o.kind for o in _ops(plan)] == ["kino.update-advance", "kino.update-gate", "kino.update-deploy"]
    assert outcome.state == "SATISFIED" and _state(eng)["deploy"]["sha"] == B


def test_leg_code_never_reads_the_flag():
    for name in ("kino.py", "kino_handlers.py"):
        text = (COMPONENTS / name).read_text(encoding="utf-8")
        assert "_is_enabled" not in text and "AUTODEPLOY_ENABLED" not in text, name


def test_timer_main_still_respects_the_flag(monkeypatch, capsys):
    monkeypatch.setattr(AD, "acquire_deploy_lock", lambda *a, **k: pytest.fail("a disabled timer must not take the lock"))
    assert AD.main() == AD.EXIT_OK
    assert "autodeploy disabled" in capsys.readouterr().out


# --- the smoke gate -----------------------------------------------------------------------------------


def _untouched_deployment(eng):
    state = _state(eng)
    assert state["deploy"] == {"present": True, "sha": A, "tree": A}
    assert state["service"]["restarts"] == 0 and state["timer_state_sha"] == A


def test_smoke_failure_halts_before_the_deploy_op(eng):
    _set_faults(eng, smoke=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at update-gate.*smoke:build GATE failed.*untouched"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    _untouched_deployment(eng)
    store = RunStore(eng.backend.run_state_root(SCOPE))
    with store.open(store.find(_run_id(eng))) as handle:
        assert handle.read_record()["state"] == "HALTED"
        assert [r["op_id"] for r in handle.read_record()["receipts"]] == [_ops(plan)[0].operation_id]


def test_build_failure_halts_before_smoke(eng):
    _set_faults(eng, build=1, smoke=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at update-gate.*build failed; NOT touching"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    assert _state(eng)["faults"]["smoke"] == 1  # smoke never ran
    _untouched_deployment(eng)


def test_gate_halt_rolls_back_without_rewinding_the_checkout(eng):
    _set_faults(eng, smoke=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    assert eng.rollback(_run_id(eng)).state == "ROLLED_BACK"
    state = _state(eng)
    assert state["checkout"]["head"] == B  # K3: no rewind path
    assert state["build_sha"] is None and state["gate_passed_sha"] is None
    _untouched_deployment(eng)


# --- deploy-phase failures and rollback -------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["rsync", "restart", "is_active"])
def test_a_deploy_phase_failure_rolls_back_automatically(eng, fault):
    _set_faults(eng, **{fault: 1})
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="HALTED at update-deploy.*rollback_on_halt: ROLLED_BACK"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    state = _state(eng)
    assert state["deploy"] == {"present": True, "sha": A, "tree": A} and state["timer_state_sha"] == A
    assert state["checkout"]["head"] == B  # K3: the checkout is never rewound
    assert state["service"]["active"] is True and state["txn"] is None and state["last_update"] is None


def test_rollback_passes_the_same_smoke_gate_and_records_prev_new(eng):
    _set_faults(eng, restart=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="rollback_on_halt: ROLLED_BACK"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    last = _state(eng)["last_rollback"]
    assert last["rolled_back_to"] == A and last["from_sha"] == B and last["checkout_head"] == B
    assert last["materialized"] == "git archive (checkout untouched)" and last["gate"] == "smoke:build passed"


def test_rollback_smoke_failure_leaves_it_incomplete_not_silent(eng):
    _set_faults(eng, restart=1, rollback_smoke=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="rollback_on_halt: rollback-incomplete"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    state = _state(eng)
    assert state["deploy"]["sha"] == A and state["deploy"]["tree"] == B  # half-way: visible, never claimed good
    assert state["service"]["active"] is False and state["txn"] is not None and state["last_rollback"] is None
    run_id = _run_id(eng)  # the claim is held; an operator retry finishes it
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    state = _state(eng)
    assert state["deploy"] == {"present": True, "sha": A, "tree": A} and state["service"]["active"] is True
    assert state["checkout"]["head"] == B


def test_rollback_refuses_when_the_lock_is_held(eng, tmp_path, monkeypatch):
    _set_faults(eng, restart=1)
    plan = _plan(eng)
    handler, held = _handler(eng), []
    original = handler.can_rollback

    def can_rollback(mutation):  # another deployer takes the flock just before the undo
        if mutation.kind == "kino.update-deploy" and not held:
            held.append(_hold(tmp_path / "deploy.lock"))
        return original(mutation)

    monkeypatch.setattr(handler, "can_rollback", can_rollback)
    with pytest.raises(EngineRefusal, match="rollback_on_halt: rollback-incomplete"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    assert _state(eng)["deploy"]["tree"] == B and _state(eng)["last_rollback"] is None
    held[0].close()
    assert eng.rollback(_run_id(eng)).state == "ROLLED_BACK"
    assert _state(eng)["deploy"]["tree"] == A


def test_rollback_records_the_truthful_timer_state_and_note(eng):
    _set_faults(eng, is_active=1)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="ROLLED_BACK"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    state = _state(eng)
    assert state["timer_state_sha"] == A  # the timer's last-deployed file says what is actually deployed
    note = state["last_rollback"]["note"]
    assert "never rewound" in note and "rolled-back-from" in note and "holds" in note and "enable flag" not in note


# --- T-6587: the rolled-back-from hold (Recovery D15 K5) -----------------------------------------------------------


def _rolled_back_from_b(eng, **faults):
    _set_faults(eng, restart=1, **faults)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)


def test_rollback_writes_the_hold_and_the_observation_carries_it(eng):
    _rolled_back_from_b(eng)
    assert _state(eng)["rollback_hold"] == {"from": B, "to": A}
    assert _handler(eng).observe("kino", SCOPE)["rollback_hold"] == {"from": B, "to": A}


def test_the_hold_is_written_before_the_rollback_rsync(eng):
    """Write-ahead: the rollback's own rsync fails (count 2: the deploy's rsync trips first) and the hold is already durable."""

    _set_faults(eng, rsync=2)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, B), accept_gates=GATES)
    state = _state(eng)
    assert state["rollback_hold"] == {"from": B, "to": A}
    assert state["faults"]["rsync"] == 0  # both the deploy's and the rollback's rsync ran and tripped


def test_a_rollback_with_an_unknown_new_sha_writes_no_hold(eng):
    _write(eng, lambda s: s.__setitem__("txn", None))
    handler = _handler(eng)
    handler._rollback_deploy(
        type("M", (), {"operation_id": "x", "kind": "kino.update-deploy"})(),
        {"sha": A, "tree": A, "timer_state_sha": A},
    )
    assert handler.state["rollback_hold"] is None


def test_the_sim_hold_round_trips_through_the_timers_marker_format_and_gates_a_timer_fire(eng, tmp_path):
    """Parity: the sim's hold, rendered in the timer's own marker format, holds origin == B and lets origin == C through."""

    from unittest.mock import patch

    _rolled_back_from_b(eng)
    hold = _state(eng)["rollback_hold"]
    text = AD.format_rollback_hold(hold["from"], hold["to"], 1)
    assert AD.parse_rollback_hold(text)[:2] == (B, A)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "kino_pwa_autodeploy_last_sha.txt").write_text(A + "\n")
    (state_dir / "kino_pwa_autodeploy_rolled_back_from.txt").write_text(text)
    os.environ["PANTHEON_PWA_AUTODEPLOY_ENABLED"] = "1"
    try:
        with patch.object(AD, "fetch_origin_sha", return_value=(True, B)), patch.object(AD, "_deploy") as deploy:
            assert AD.main([]) == AD.EXIT_OK
            deploy.assert_not_called()
        AD.main._lock_fd.close()
        with patch.object(AD, "fetch_origin_sha", return_value=(True, C)), patch.object(AD, "_deploy", return_value=0) as deploy:
            assert AD.main([]) == AD.EXIT_OK
            deploy.assert_called_once()
    finally:
        os.environ.pop("PANTHEON_PWA_AUTODEPLOY_ENABLED", None)
        AD.main._lock_fd.close()
        del AD.main._lock_fd


def test_plan_update_to_the_held_sha_is_a_typed_refusal(eng):
    _rolled_back_from_b(eng)
    with pytest.raises(Exception, match="--to-rev " + B + " is the rolled-back-from hold"):
        _plan(eng, (A, B))


def test_a_forward_update_to_another_sha_deploys_and_clears_the_hold(eng):
    _rolled_back_from_b(eng)
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _plan_, _outcome = _update(eng, (A, C))
    state = _state(eng)
    assert state["rollback_hold"] is None and state["deploy"]["sha"] == C and state["timer_state_sha"] == C


def test_a_failed_forward_update_rolls_back_and_the_hold_moves_to_the_new_bad_sha(eng):
    _rolled_back_from_b(eng)
    _write(eng, lambda s: s["reconcile"].update(authorized_sha=C, consumed=False))
    _set_faults(eng, restart=1)
    plan = _plan(eng, (A, C))
    with pytest.raises(EngineRefusal):
        eng.apply("update", SCOPE, CID, plan_digest=plan.digest, source_revs=(A, C), accept_gates=GATES)
    assert _state(eng)["rollback_hold"] == {"from": C, "to": A}


def test_a_completed_update_is_not_engine_rollbackable(eng):
    """The disclosed limit (flag 1): a SATISFIED run is absorbing, so there is no engine rollback of it."""

    _plan_, outcome = _update(eng)
    with pytest.raises(EngineRefusal) as info:
        eng.rollback(outcome.run_id)
    assert info.value.code == "rollback-refused"


# --- the shared autodeploy helpers ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, timeout):
        self.calls.append((cmd, timeout))
        return subprocess.CompletedProcess(cmd, 0, "", "")


def test_materialize_revision_argv_and_sha_validation(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(AD, "_run", rec)  # no sudo is ever executed
    assert AD.materialize_revision(B, "/tmp/kino-rollback-scratch") == (True, "")
    [(argv, timeout)] = rec.calls
    assert argv[:5] == ["sudo", "-nu", "claude", "bash", "-c"] and timeout == AD.GIT_TIMEOUT
    assert argv[5] == (
        "set -o pipefail; mkdir -p /tmp/kino-rollback-scratch && "
        f"git -C {AD.SOURCE_DIR} archive {B} | tar -x -C /tmp/kino-rollback-scratch"
    )
    for sha in ("", "abc", "B" * 40, f"{B}; rm -rf /", "$(id)" + "a" * 35):
        ok, detail = AD.materialize_revision(sha, "/tmp/x")
        assert not ok and "40-hex" in detail
    for path in ("relative/dir", "/tmp/a b", "/tmp/x;id", "/tmp/../etc", ""):
        ok, detail = AD.materialize_revision(B, path)
        assert not ok and "safe absolute path" in detail
    assert len(rec.calls) == 1  # every refused call returned before the runner


def test_materialize_revision_reports_a_failed_archive(monkeypatch):
    monkeypatch.setattr(AD, "_run", lambda cmd, timeout: subprocess.CompletedProcess(cmd, 128, "", "fatal: bad object\n"))
    ok, detail = AD.materialize_revision(B, "/tmp/x")
    assert not ok and "rc=128" in detail and "bad object" in detail


def test_build_smoke_rsync_default_argv_unchanged(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(AD, "_run", rec)
    AD.build(), AD.smoke(), AD.rsync_to_deploy()
    AD.build("/tmp/s"), AD.smoke("/tmp/s"), AD.rsync_to_deploy("/tmp/s")
    inner = [argv[5] for argv, _t in rec.calls]
    bun = f"export PATH={AD.BUN_PATH}:$PATH; cd "
    assert inner[0] == f"{bun}{AD.SOURCE_DIR} && bun run build:web"
    assert inner[1] == f"{bun}{AD.SOURCE_DIR} && bun run smoke:build"
    assert inner[2] == (
        "rsync -a --chmod=g-w --exclude node_modules --exclude .git --exclude web/node_modules "
        f"{AD.SOURCE_DIR}/ {AD.DEPLOY_DIR}/"
    )
    assert inner[3:5] == [f"{bun}/tmp/s && bun run build:web", f"{bun}/tmp/s && bun run smoke:build"]
    assert inner[5].endswith(f"/tmp/s/ {AD.DEPLOY_DIR}/") and "--delete" not in inner[5]


def test_run_gated_stages_order_and_exit_codes():
    assert [s for s, _c in AD.GATED_STAGES] == ["build", "smoke", "rsync", "restart", "verify_active"]
    codes = dict(AD.GATED_STAGES)
    assert codes == {
        "build": AD.EXIT_BUILD, "smoke": AD.EXIT_SMOKE, "rsync": AD.EXIT_RSYNC, "restart": AD.EXIT_RESTART, "verify_active": AD.EXIT_ISACTIVE,
    }
    for failing in codes:
        seen, logs, errs = [], [], []

        def step(name):
            def run():
                seen.append(name)
                return (name != failing), f"{name} detail"
            return run

        code, detail = AD.run_gated_stages({n: step(n) for n in codes}, log=logs.append, err=errs.append)
        order = [s for s, _c in AD.GATED_STAGES]
        assert code == codes[failing] and detail == f"{failing} detail"
        assert seen == order[: order.index(failing) + 1]  # nothing after the failure ran
        assert len(errs) == 1 and f"{failing} detail" in errs[0] and len(logs) == order.index(failing)
    seen, logs = [], []
    ok = {n: (lambda n=n: (seen.append(n) or True, "")) for n in codes}
    assert AD.run_gated_stages(ok, log=logs.append, err=pytest.fail) == (AD.EXIT_OK, "") and len(logs) == 5
    assert os.environ["PANTHEON_PWA_AUTODEPLOY_LOCKFILE"].endswith("deploy.lock")
