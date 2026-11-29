"""T-5874 (T-5091, germination GF2): forward RESTORE of a decommissioned seat from its
quarantine manifest, built DARK (UNTESTED-LIVE).

ORG-080: SATISFIED is absorbing, so a finished decommission is never rolled back; this is a
FORWARD plan, the configure desired state ``restore_from: <stamp>`` on harness-manager. It
reads ``<home>/.local/state/pantheon/quarantine/decommission/<stamp>/manifest.json`` (U3,
T-5859) and moves each quarantined item back (source absent, quarantined digest equal to the
manifest), re-enables units to their RECORDED pre-state, and marks the manifest ``restored``
last. Nothing is deleted. Ops run only through the SIMULATED ``HarnessRestoreSim``.

WIP (red): written before the implementation, per the plan Recovery is reviewing (D15). The names
asserted here that Recovery's verdict may still change are routed through ``HM.RESTORE_GATE`` and
``HM.RESTORE_KINDS`` rather than literals. Manifests are built by running U3's own
``plan_remove`` through ``HarnessDecommissionSim``, never hand-copied. Committed fixtures and
temp state only; no seat-home or /tmp reads.
"""

from __future__ import annotations

import ast
import copy
import json
import types

import pytest

from tools.germinate.engine.escalation import EscalatingHalt

from tools.germinate.components import harness_manager_remove as R
from tools.germinate.components.tests import test_harness_manager_remove as T

HM, HMH = T.HM, T.HMH
PERSONA, ACCOUNT = "mason", "agent_sub1"
RESTORE_STAMP = "20261103T060000Z"
ROOT = R.quarantine_root(ACCOUNT, T.STAMP)
RECORD = R.record_path(ROOT)


def _decommissioned():
    """The seat state a SATISFIED U3 decommission leaves behind (the sim's own output)."""

    sim = T._sim(PERSONA)
    T._run(sim, T._plan(PERSONA))
    return T._state(sim, PERSONA)


def _request(seat=None, **desired):
    desired = {"restore_from": T.STAMP, "anchor": T.ANCHOR, "source_revision": T.REV} | desired
    desired = {k: v for k, v in desired.items() if v is not None}
    return {
        "scope": f"seat-{ACCOUNT}", "desired": desired,
        "observed": {HM.RESTORE_HANDLER: {"account": ACCOUNT, "seat": seat if seat is not None else _decommissioned()}},
    }


def _plan(seat=None, **desired):
    return HM.plan_configure(_request(seat, **desired))


def _sim(seat=None):
    sim = HMH.HarnessRestoreSim()
    sim.load_state({"seats": {ACCOUNT: seat if seat is not None else _decommissioned()}})
    return sim


def _state(sim):
    return T._state(sim, PERSONA)


def _kinds(ops):
    return [op["kind"] for op in ops]


def _manifest(seat):
    return seat["files"][RECORD]["document"]


def _tampered(mutate):
    seat = _decommissioned()
    mutate(seat)
    return seat


# --- the plan: shape, order, scope ----------------------------------------------------------


def test_plan_is_moves_then_units_then_the_manifest_mark_last():
    ops = _plan()
    kinds = _kinds(ops)
    assert set(kinds) <= set(HM.RESTORE_KINDS)
    doc = _manifest(_decommissioned())
    moves = [op for op in ops if op["kind"] == HM.RESTORE_KINDS_BY_NAME["move"]]
    assert sorted(op["desired"]["source"] for op in moves) == sorted(m["source"] for m in doc["moves"])
    for op in moves:  # each move is its own same-filesystem rename, destination = the quarantine copy
        d = op["desired"]
        assert d["destination"] == R.destination(ROOT, ACCOUNT, d["source"])
        assert (d["rename"], d["follow_symlinks"]) == ("same-filesystem", "never")
    first_unit = next(i for i, k in enumerate(kinds) if k == HM.RESTORE_KINDS_BY_NAME["unit"])
    last_move = max(i for i, op in enumerate(ops) if op in moves)
    assert last_move < first_unit  # unit files are back before any unit is enabled
    assert kinds[-1] == HM.RESTORE_KINDS_BY_NAME["commit"]
    assert ops[-1]["desired"]["status"] == "restored"
    for op in ops:
        assert op["owner"] == ACCOUNT and op["privilege"] == "seat"
        assert op["desired"]["systemd_manager"] == "user"


def test_every_move_pins_replace_never_beside_rename_and_follow_symlinks():
    """N1: the renameat2 RENAME_NOREPLACE contract, pinned as data before any live verb exists."""

    for op in _moves(_plan()):
        d = op["desired"]
        assert (d["rename"], d["follow_symlinks"], d["replace"]) == ("same-filesystem", "never", "never")


def test_the_gate_requires_the_operator_anchor_and_sits_on_the_first_op():
    ops = _plan()
    assert ops[0]["gate"] == HM.RESTORE_GATE
    assert ops[0]["desired"]["anchor"] == T.ANCHOR
    with pytest.raises(HM.PlanRefused, match=r"\[operator-anchor-required\]"):
        _plan(anchor="mason:T-1")


@pytest.mark.parametrize("desired,code", [
    ({"restore_from": ""}, "inputs-refused"),            # explicit stamp, never "latest"
    ({"restore_from": "latest"}, "inputs-refused"),
    ({"restore_from": "20261103*"}, "inputs-refused"),     # never a glob of the quarantine dir
    ({"run_state": "running"}, "inputs-refused"),          # its own run, never rides another (ORG-080 D-L)
    ({"harness": "codex"}, "inputs-refused"),
])
def test_desired_refusals(desired, code):
    with pytest.raises(HM.PlanRefused, match=rf"\[{code}\]"):
        _plan(**desired)


def test_a_seat_scope_is_required():
    request = _request()
    request["scope"] = "system"
    with pytest.raises(HM.PlanRefused, match=r"\[scope-refused\]"):
        HM.plan_configure(request)


# --- per-item preconditions -----------------------------------------------------------------


def test_missing_manifest_refuses_never_inferred():
    seat = _tampered(lambda s: s["files"].pop(RECORD))
    with pytest.raises(HM.PlanRefused, match=r"\[manifest-missing\]"):
        _plan(seat)


def test_a_manifest_not_committed_refuses():
    seat = _tampered(lambda s: s["files"][RECORD]["document"].update(status="undone"))
    with pytest.raises(HM.PlanRefused, match=r"\[manifest-not-committed\]"):
        _plan(seat)


def test_a_manifest_naming_another_stamp_or_account_refuses():
    for field, value in (("stamp", "20250101T000000Z"), ("account", "agent_sub2")):
        seat = _tampered(lambda s: s["files"][RECORD]["document"].update({field: value}))
        with pytest.raises(HM.PlanRefused, match=r"\[manifest-mismatch\]"):
            _plan(seat)


def test_digest_mismatch_refuses():
    def corrupt(seat):
        dest = R.destination(ROOT, ACCOUNT, f"{T.MASON_UNIT_DIR}/pantheon-persona-consume@.timer")
        seat["files"][dest] = dict(seat["files"][dest], sha256="0" * 64)

    with pytest.raises(HM.PlanRefused, match=r"\[digest-mismatch\].*pantheon-persona-consume@\.timer"):
        _plan(_tampered(corrupt))


def test_a_present_source_refuses_never_overwritten():
    src = f"{T.MASON_UNIT_DIR}/pantheon-persona-consume@.timer"
    seat = _tampered(lambda s: s["files"].__setitem__(src, T._file(src)))
    with pytest.raises(HM.PlanRefused, match=r"\[source-present\]"):
        _plan(seat)


def test_a_manifest_path_outside_the_seat_home_is_refused():
    def escape(seat):
        move = _manifest_move(seat, 0)
        move["source"] = "/home/claude/.ssh/authorized_keys"
        move["destination"] = R.destination(ROOT, ACCOUNT, f"{T.MASON_HOME}/x")

    with pytest.raises(HM.PlanRefused, match=r"\[path-escape\]"):
        _plan(_tampered(escape))


def test_a_dotdot_escape_is_refused():
    def escape(seat):
        _manifest_move(seat, 0)["source"] = f"{T.MASON_HOME}/../claude/.env"

    with pytest.raises(HM.PlanRefused, match=r"\[path-escape\]"):
        _plan(_tampered(escape))


def test_a_destination_outside_the_quarantine_tree_is_refused():
    def escape(seat):
        _manifest_move(seat, 0)["destination"] = "/home/claude/stolen"

    with pytest.raises(HM.PlanRefused, match=r"\[(path-escape|manifest-mismatch)\]"):
        _plan(_tampered(escape))


def test_a_symlink_at_either_end_is_refused_never_followed():
    move = None

    def link_dest(seat):
        nonlocal move
        move = _manifest_move(seat, 0)
        seat["files"][move["destination"]] = {"kind": "symlink", "target": "/etc/shadow"}

    with pytest.raises(HM.PlanRefused, match=r"\[symlink-refused\]"):
        _plan(_tampered(link_dest))

    def link_source(seat):
        m = _manifest_move(seat, 0)
        seat["files"][m["source"]] = {"kind": "symlink", "target": "/etc/shadow"}

    with pytest.raises(HM.PlanRefused, match=r"\[(symlink-refused|source-present)\]"):
        _plan(_tampered(link_source))


def _manifest_move(seat, index):
    return seat["files"][RECORD]["document"]["moves"][index]


# --- T-5873 interaction: a managed seat's root half may be retired --------------------------


def test_a_managed_seat_manifest_plans_after_the_root_unretire_user_bus_proof(monkeypatch):
    T._managed(monkeypatch)  # the T-5873 path: plan_remove on a root_half: managed seat
    seat = _decommissioned()
    doc = _manifest(seat)
    assert doc["root_half"] == "managed" and doc["root_residue"]  # the real plan_remove wrote both
    assert _plan(seat)


def test_a_managed_record_with_missing_or_tampered_root_residue_refuses(monkeypatch):
    T._managed(monkeypatch)
    for mutate in (
        lambda d: d.pop("root_residue"),
        lambda d: d.update(root_residue=["root half pending: account other locked"]),
        lambda d: d.update(root_residue=[d["root_residue"][0].replace("uid 1007", "uid 9999")]),
        lambda d: d.update(root_residue=[d["root_residue"][0].replace("/home/agent_sub1", "/home/other")]),
    ):
        seat = _decommissioned()
        mutate(_manifest(seat))
        with pytest.raises(HM.PlanRefused, match=r"\[root-residue-mismatch\]"):
            _plan(seat)


def test_root_half_shape_and_observe_only_residue_fail_closed():
    seat = _tampered(lambda s: s["files"][RECORD]["document"].update(root_half="unknown"))
    with pytest.raises(HM.PlanRefused, match=r"\[manifest-mismatch\].*root_half"):
        _plan(seat)
    seat = _tampered(lambda s: s["files"][RECORD]["document"].update(root_residue=["managed root residue"]))
    with pytest.raises(HM.PlanRefused, match=r"\[root-residue-mismatch\]"):
        _plan(seat)


def test_root_unretire_composition_still_requires_the_reachable_user_bus(monkeypatch):
    T._managed(monkeypatch)
    seat = _decommissioned()
    seat["user_bus"] = False
    with pytest.raises(HM.PlanRefused, match=r"\[user-bus-unreachable\]"):
        _plan(seat)


def test_a_managed_record_completes_the_same_forward_seat_restore(monkeypatch):
    T._managed(monkeypatch)
    before = _decommissioned()
    sim = _sim(copy.deepcopy(before))
    T._run(sim, _plan(before))
    assert _state(sim)["files"][RECORD]["document"]["status"] == "restored"


def test_an_observe_only_manifest_is_unchanged_by_the_root_half_refusal():
    doc = _manifest(_decommissioned())
    assert doc["root_half"] == "observe-only" and "root_residue" not in doc
    assert _plan()  # plans exactly as before


# --- happy path, unit pre-state, double restore ---------------------------------------------


def test_sim_restore_returns_every_item_and_marks_the_manifest_last():
    before = _decommissioned()
    sim = _sim(copy.deepcopy(before))
    T._run(sim, _plan(before))
    state = _state(sim)
    doc = _manifest(before)
    for m in doc["moves"]:
        assert R.tree_digest(state["files"], m["source"]) == m["sha256"]
        assert not R.subtree(state["files"], m["destination"])  # renamed out of quarantine
    assert state["files"][RECORD]["document"]["status"] == "restored"
    assert state["files"][RECORD]["document"]["stamp"] == T.STAMP  # the manifest is kept, never deleted


def test_units_come_back_to_their_recorded_pre_state_only():
    before = _decommissioned()
    sim = _sim(copy.deepcopy(before))
    T._run(sim, _plan(before))
    state = _state(sim)
    for entry in _manifest(before)["units"]:
        got = state["units"][entry["unit"]]
        assert {k: got[k] for k in entry["pre"]} == entry["pre"]
    recorded = {e["unit"] for e in _manifest(before)["units"]}
    for name, unit in before["units"].items():  # a unit the manifest never named is never enabled
        if name not in recorded:  # (a reload may load its file again, but its enablement stays)
            got = state["units"].get(name)
            if (unit["UnitFileState"], unit["ActiveState"]) == ("enabled", "active"):
                assert got == unit, name
            else:
                assert got["UnitFileState"] != "enabled" and got["ActiveState"] != "active", name


def test_a_second_restore_of_the_same_stamp_is_refused():
    before = _decommissioned()
    sim = _sim(copy.deepcopy(before))
    T._run(sim, _plan(before))
    with pytest.raises(HM.PlanRefused, match=r"\[already-restored\]"):
        _plan(_state(sim))


# --- partial failure: individually reversible, retryable ------------------------------------


@pytest.mark.parametrize("cut", [1, 3, 7, -2, -1])
def test_a_partial_restore_rolls_back_to_the_decommissioned_state(cut):
    before = _decommissioned()
    ops = _plan(before)
    cut = cut if cut > 0 else len(ops) + cut
    sim = _sim(copy.deepcopy(before))
    mutations = T._run(sim, ops[:cut])
    for mutation in reversed(mutations):
        assert sim.can_rollback(mutation).ok
        sim.rollback_mutation(mutation)
    assert _state(sim) == {k: v for k, v in before.items() if k not in ("writers", "verdicts")}
    assert _manifest(_state(sim)) == _manifest(before)  # still committed: a retry is possible
    assert _manifest(_state(sim))["status"] == "committed"


def test_a_failing_move_halts_with_one_escalation_and_leaves_the_manifest_committed():
    before = _decommissioned()
    victim = _manifest_move(before, 1)["source"]
    seat = copy.deepcopy(before)
    seat["move_fail"] = [victim]
    ops = _plan(seat)
    sim = _sim(seat)
    with pytest.raises(EscalatingHalt) as halted:
        T._run(sim, ops)
    assert halted.value.recipient == R.ESCALATION_RECIPIENT and halted.value.subject == ACCOUNT
    assert "half-restored" in str(halted.value)
    assert _state(sim)["files"][RECORD]["document"]["status"] == "committed"


def test_a_rerun_after_a_halt_plans_only_what_is_left():
    before = _decommissioned()
    ops = _plan(before)
    sim = _sim(copy.deepcopy(before))
    done = [op for op in ops if op["kind"] == HM.RESTORE_KINDS_BY_NAME["move"]][:2]
    T._run(sim, done)
    again = _plan(_state(sim))
    redone = {op["desired"]["source"] for op in again if op["kind"] == HM.RESTORE_KINDS_BY_NAME["move"]}
    assert not redone & {op["desired"]["source"] for op in done}
    T._run(sim, again)
    assert _state(sim)["files"][RECORD]["document"]["status"] == "restored"


# --- Recovery C1: no duplicate identity -----------------------------------------------------------


def _rehomed(monkeypatch, mutate):
    real = HM._instance_manifest()
    roles = copy.deepcopy(dict(real.roles))
    mutate(roles)
    fake = types.SimpleNamespace(roles=roles, installer=getattr(real, "installer", {}))
    monkeypatch.setattr(HM, "_instance_manifest", lambda: fake)


def _mason_role(roles):
    return next(r for r in roles.values() if isinstance(r, dict) and r.get("persona") == PERSONA)


def test_the_real_instance_yaml_does_not_trip_identity():
    _plan()  # mason is still bound to agent_sub1 in the committed instance.yaml


def test_a_persona_re_homed_to_another_seat_refuses_identity_in_use(monkeypatch):
    _rehomed(monkeypatch, lambda roles: _mason_role(roles).update(account="agent_sub2"))
    with pytest.raises(HM.PlanRefused, match=r"\[identity-in-use\].*persona mason is now bound to account 'agent_sub2'"):
        _plan()


def test_an_account_now_bound_to_another_persona_refuses_identity_in_use(monkeypatch):
    def rebind(roles):
        _mason_role(roles).update(persona="someone-else")
        next(r for r in roles.values() if isinstance(r, dict) and r.get("persona") == "artisan")
        roles["x-new"] = {"persona": PERSONA, "account": "agent_sub2"}

    _rehomed(monkeypatch, rebind)
    with pytest.raises(HM.PlanRefused, match=r"\[identity-in-use\]"):
        _plan()


def test_a_persona_with_no_role_left_refuses_identity_missing(monkeypatch):
    _rehomed(monkeypatch, lambda roles: _mason_role(roles).update(persona="someone-else"))
    with pytest.raises(HM.PlanRefused, match=r"\[identity-missing\]"):
        _plan()


def test_a_replan_after_a_late_halt_refuses_identity_in_use_and_rollback_recovers():
    """N2: once the controller unit has started, the seat's own controller reads as a running
    runtime, so a re-plan refuses; the named recovery is the rollback."""

    before = _decommissioned()
    ops = _plan(before)
    controller = next(i for i, op in enumerate(ops) if op["target"].startswith(R.CONTROLLER_STEM + "@"))
    sim = _sim(copy.deepcopy(before))
    mutations = T._run(sim, ops[:controller + 1])  # halted right after the controller started
    with pytest.raises(HM.PlanRefused, match=r"\[identity-in-use\].*pantheon-runtime-controller@mason"):
        _plan(_state(sim))
    for mutation in reversed(mutations):
        sim.rollback_mutation(mutation)
    _plan(_state(sim))  # rolled back: the seat is decommissioned again and a fresh plan is admitted


def test_a_running_runtime_for_the_persona_refuses_identity_in_use():
    for mutate in (
        lambda s: s["sessions"].__setitem__("mason-main", {"scope": R.RUNTIME_SCOPE_UNIT}),
        lambda s: s["units"].__setitem__("pantheon-runtime-controller@mason.service", dict(T.UP)),
    ):
        with pytest.raises(HM.PlanRefused, match=r"\[identity-in-use\]"):
            _plan(_tampered(mutate))


def test_an_unobserved_runtime_fails_closed():
    with pytest.raises(HM.PlanRefused, match=r"\[(identity-in-use|observation-missing)\]"):
        _plan(_tampered(lambda s: s.pop("sessions")))


def test_a_bot_token_binding_shared_with_another_seat_refuses_identity_in_use(monkeypatch):
    def share(roles):
        _mason_role(roles)["telegram_bot_token_ref"] = "/home/agent_sub1/.config/bot/.env"
        roles["other"] = {"persona": "other", "account": "otheracct", "telegram_bot_token_ref": "/home/agent_sub1/.config/bot/.env"}

    _rehomed(monkeypatch, share)
    with pytest.raises(HM.PlanRefused, match=r"\[identity-in-use\].*bot token binding"):
        _plan()


def test_an_underivable_bot_binding_fails_closed(monkeypatch):
    _rehomed(monkeypatch, lambda roles: _mason_role(roles).update(telegram_bot_token_ref="ask the operator"))
    with pytest.raises(HM.PlanRefused, match=r"\[identity-in-use\].*not derivable"):
        _plan()


def test_the_first_op_re_checks_the_runtime_at_apply():
    before = _decommissioned()
    ops = _plan(before)
    seat = copy.deepcopy(before)
    seat["sessions"]["mason-main"] = {"scope": R.RUNTIME_SCOPE_UNIT}  # a runtime came up after the plan
    sim = _sim(seat)
    assert not sim.preflight(T._inst(ops[0])).ok
    assert "identity-in-use" in sim.preflight(T._inst(ops[0])).detail


def test_the_peer_coverage_and_remediation_checks_apply_to_restore():
    peer = _tampered(lambda s: s["peer_units"].__setitem__("pantheon-activity-monitor@mason.timer", dict(
        T.UP, account="agent-recovery")))
    with pytest.raises(HM.PlanRefused, match=r"\[peer-coverage-armed\]"):
        _plan(peer)
    with pytest.raises(HM.PlanRefused, match=r"\[remediation-not-vetoed\]"):
        _plan(_tampered(lambda s: s.pop("remediation")))


# --- Recovery C2: re-verified at EXECUTE, immediately before each move ---------------------------


def _moves(ops):
    return [op for op in ops if op["kind"] == HM.RESTORE_KINDS_BY_NAME["move"]]


def test_a_quarantined_copy_mutated_between_plan_and_execute_refuses():
    before = _decommissioned()
    ops = _plan(before)
    moves = _moves(ops)
    assert len(moves) >= 3
    sim = _sim(copy.deepcopy(before))
    T._run(sim, ops[:2])  # the first moves land
    seat = sim.dump_state()["seats"][ACCOUNT]
    victim = moves[2]["desired"]["destination"]
    seat["files"][victim] = dict(seat["files"][victim], sha256="f" * 64)  # the copy changes after the plan
    sim.load_state({"seats": {ACCOUNT: seat}})
    op = T._inst(ops[2])
    assert sim.preflight(op).ok  # an escalating op defers its checks to the attempt
    with pytest.raises(EscalatingHalt, match="digest"):
        sim.execute(op)
    after = sim.dump_state()["seats"][ACCOUNT]
    assert not R.subtree(after["files"], moves[2]["desired"]["source"])  # not moved
    assert after["files"][victim]["sha256"] == "f" * 64


def test_a_source_created_between_plan_and_execute_refuses():
    before = _decommissioned()
    ops = _plan(before)
    moves = _moves(ops)
    sim = _sim(copy.deepcopy(before))
    T._run(sim, ops[:2])
    seat = sim.dump_state()["seats"][ACCOUNT]
    source = moves[2]["desired"]["source"]
    seat["files"][source] = T._file(source)  # something took the source's place after the plan
    sim.load_state({"seats": {ACCOUNT: seat}})
    with pytest.raises(EscalatingHalt, match="exists; nothing is overwritten"):
        sim.execute(T._inst(ops[2]))
    after = sim.dump_state()["seats"][ACCOUNT]
    assert after["files"][source] == T._file(source)  # never overwritten
    assert R.subtree(after["files"], moves[2]["desired"]["destination"])  # the quarantined copy is intact


def test_the_first_move_refuses_cleanly_without_an_escalation():
    before = _decommissioned()
    ops = _plan(before)
    first = _moves(ops)[0]["desired"]
    seat = copy.deepcopy(before)
    seat["files"][first["source"]] = T._file(first["source"])
    assert not _sim(seat).preflight(T._inst(ops[0])).ok


# --- dark pins ------------------------------------------------------------------------------

LEAF = T.COMPONENTS / "harness_manager_restore.py"
_DELETE = {"unlink", "remove", "rmdir", "rmtree", "removedirs", "truncate", "shred", "purge", "write_text",
           "write_bytes", "__import__"}


def _restore_sources():
    handlers = T.HANDLERS.read_text(encoding="utf-8")
    planner = T.PLANNER.read_text(encoding="utf-8")
    sim = next(n for n in ast.parse(handlers).body if isinstance(n, ast.ClassDef) and n.name == "HarnessRestoreSim")
    funcs = [n for n in ast.parse(planner).body if isinstance(n, ast.FunctionDef) and n.name.startswith("plan_restore")]
    assert funcs
    return [LEAF.read_text(encoding="utf-8"), ast.get_source_segment(handlers, sim),
            *(ast.get_source_segment(planner, f) for f in funcs)]


def test_restore_code_carries_no_delete_call_and_no_live_actuation_name():
    for text in _restore_sources():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                assert name not in _DELETE, name
            assert not isinstance(node, ast.Delete)
            if isinstance(node, ast.Name):
                assert not node.id.startswith("LIVE_ACTUATION"), node.id
    for path in (LEAF, T.HANDLERS, T.PLANNER):
        names = {t.id for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 for t in (n.targets if isinstance(n, ast.Assign) else []) if isinstance(t, ast.Name)}
        assert not any(n.startswith("LIVE_ACTUATION") for n in names), path


def test_restore_kinds_are_a_component_local_class_distinct_from_decommission():
    from tools.germinate.components import harness_manager_restore as RR

    assert set(HM.RESTORE_KINDS) == set(RR.KINDS)
    assert not set(RR.KINDS) & set(T.KINDS)
    classes = {HMH.OP_KINDS[k][0] for k in RR.KINDS}
    assert classes == {"harness.restore"}
    assert {HMH.OP_KINDS[k][1] for k in RR.KINDS} == {"seat"}
