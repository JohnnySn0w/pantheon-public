"""T-6254: the live decommission handler, over a tmp "home" and a fake systemd (never a real seat)."""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from tools._organ_lifecycle import CommandResult
from tools.germinate.components import harness_manager_remove as R
from tools.germinate.engine.escalation import EscalatingHalt, EscalatingRollbackStop
from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend import decommission_receipt as RC
from tools.persona_installer import OperationFailed
from tools.germinate.seat_backend.tests.test_decommission_support import (  # noqa: F401  (autouse fixture)
    ACCOUNT, BINDING, CONTROLLER, SCOPE, SESSION, STAMP, TIMER, UID, Env, Handler, Port, clean_peer, no_subprocess,
    show_text, unit_props,
)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def plain(op):
    """The op without its escalate_on_halt marker (so its preflight really checks, and a halt is plain)."""
    return dataclasses.replace(op, desired={k: v for k, v in op.desired.items() if k != "escalate_on_halt"})


def run_upto(env, ops, kind, contains=""):
    """Execute every op before the first match (and return that op)."""
    idx = next(i for i, o in enumerate(ops) if o.kind == kind and contains in o.target + o.operation_id)
    mutations = env.run_all(ops[:idx])
    return ops[idx], mutations


def refusal_text(env, op):
    """The typed refusal an op gets at preflight, or at execute for an escalating op."""
    pre = env.handler.preflight(op)
    if not pre.ok:
        return pre.detail
    with pytest.raises(OperationFailed) as exc:  # EscalatingHalt is an OperationFailed
        env.handler.execute(op)
    return str(exc.value)


def verbs(env):
    return env.systemd.verbs()


# --- the happy path ------------------------------------------------------------------------


def test_end_to_end_record_units_moves_reload_commit_with_a_receipt(env):
    ops = env.plan()
    mutations = env.run_all(ops)
    manifest = env.read_manifest()
    assert manifest["status"] == "committed"
    receipt = json.loads(Path(RC.receipt_path(env.root)).read_text())
    assert receipt["verdict"] == "absent" and receipt["schema"] == RC.SCHEMA
    units = env.handler._show([CONTROLLER, SCOPE, TIMER])
    sources = {move["source"]: env.handler._kind(move["source"]) is not None for move in manifest["moves"]}
    destinations = {}
    for move in manifest["moves"]:
        files = env.handler._tree(move["destination"], manifest)
        destinations[move["destination"]] = {
            "sha256": R.tree_digest(files, move["destination"]),
            "bytes": R.tree_bytes(files, move["destination"]),
        }
    assert RC.validate(
        receipt, manifest, BINDING, extra_units=[SCOPE], sessions=[SESSION], uid=UID, units=units,
        sessions_present=env.port.tmux_state()[0], sources_present=sources, destinations=destinations,
    ) == []
    assert receipt["host"] == {"host_id": "host-a", "placement_revision": "rev-1"}
    for m in env.moves:
        assert not os.path.lexists(m["source"]) and os.path.lexists(m["destination"])
    assert Path(env.moves[0]["destination"]).read_text() == "[Timer]\nOnCalendar=daily\n"
    assert verbs(env).count("disable") == 2 and verbs(env).count("daemon-reload") == 1
    assert [r["unit"] for r in receipt["units"]] == sorted({TIMER, CONTROLLER, SCOPE})
    assert all(m.changed for _op, _i, m in mutations)
    for _op, _i, m in mutations:  # every mutation carries the stamp, the manifest body digest and the host binding
        assert m.before["stamp"] == STAMP and m.before["host_id"] == "host-a" and m.before["placement_revision"] == "rev-1"
        assert len(m.before["manifest_body_sha256"]) == 64


def test_every_argv_is_fixed_and_nothing_is_a_delete(env):
    env.run_all()
    for argv in env.systemd.calls:
        assert argv[0] in ("/usr/bin/env", "/usr/bin/tmux")
        assert not ({"rm", "userdel", "loginctl", "purge", "revoke", "unlink"} & set(argv))


def test_the_quarantine_tree_keeps_the_manifest_and_the_receipt(env):
    env.run_all()
    names = sorted(os.listdir(env.root))
    assert "manifest.json" in names and "verify-absent.json" in names and "tree" in names


def test_verify_is_read_only(env):
    ops = env.plan()
    env.run_all(ops)
    before = len(env.systemd.calls)
    for op in ops:
        assert env.handler.verify_operation(op).ok
    new = env.systemd.calls[before:]
    assert all(c[0] == "/usr/bin/tmux" or c[4] == "show" for c in new)  # reads only


def test_the_handler_registers_the_four_kinds_at_the_live_tier(env):
    from tools.germinate.seat_backend import backend
    assert env.handler.tier == backend.HANDLER_TIER == "live-seat"
    assert env.handler.kinds == frozenset(R.KINDS)


# --- idempotent re-entry -----------------------------------------------------------------------


def test_idempotent_re_entry_of_every_op_is_a_no_op(env):
    ops = env.plan()
    commit = ops.pop()
    env.run_all(ops)
    calls = list(env.systemd.calls)
    moved = [m["destination"] for m in env.moves]
    for op in ops:
        if op.desired.get("action") == "daemon-reload":
            continue  # a reload is naturally repeatable
        assert env.handler.preflight(op).ok, op.operation_id
        mutation, evidence = env.handler.execute(op)
        assert evidence.ok and mutation.changed is False, op.operation_id
    muting = [c for c in env.systemd.calls[len(calls):] if c[0] != "/usr/bin/tmux" and c[4] in ("disable", "enable", "reset-failed")]
    assert muting == []  # no unit action ran again
    assert all(os.path.lexists(d) for d in moved)
    assert env.read_manifest()["status"] == "staged"
    env.run_all([commit])
    assert env.read_manifest()["status"] == "committed"


# --- scope refusals mirrored from the sim --------------------------------------------------------


@pytest.mark.parametrize("field,value", [("systemd_manager", "system"), ("account", "other"),
                                         ("xdg_runtime_dir", "/run/user/0")])
def test_ops_must_address_the_seats_own_user_manager(env, field, value):
    op = env.of(env.plan(), "harness.decommission-record")
    bad = dataclasses.replace(op, desired={**op.desired, field: value})
    pre = env.handler.preflight(bad)
    assert not pre.ok and pre.detail.startswith("[scope]")


def test_paths_outside_the_seat_home_are_refused(env):
    op = env.of(env.plan(), "harness.decommission-move", "systemd")
    bad = dataclasses.replace(op, desired={**op.desired, "source": "/etc/passwd"})
    assert "[scope]" in refusal_text(env, plain(bad))


def test_a_forged_quarantine_root_is_refused(env):
    op = env.of(env.plan(), "harness.decommission-record")
    bad = dataclasses.replace(op, provenance={"quarantine_root": "/etc/evil/20261118T120000Z"})
    assert env.handler.preflight(bad).detail.startswith("[scope]")


def test_a_record_that_exists_with_another_body_is_refused(env):
    ops = env.plan()
    env.run_all(ops[:1])
    doc = env.read_manifest()
    doc["plan_revision"] = "tampered"
    Path(env.manifest_path).write_text(R.canonical(doc))
    pre = env.handler.preflight(ops[0])
    assert not pre.ok and pre.detail.startswith("[record-exists]")


def test_manifest_status_precondition_on_commit(env):
    ops = env.plan()
    env.run_all(ops[:1])
    doc = env.read_manifest()
    Path(env.manifest_path).write_text(R.canonical(dict(doc, status="undone")))
    assert "[manifest-status]" in refusal_text(env, ops[-1])


def test_unit_ops_need_the_record_first(env):
    ops = env.plan()
    assert env.handler.preflight(env.of(ops, "harness.decommission-unit", "x@")).detail.startswith("[manifest-status]")


def test_unit_fields_must_equal_the_precondition(env):
    ops = env.plan()
    env.run_all(ops[:1])
    env.systemd.units[TIMER]["UnitFileState"] = "static"
    pre = env.handler.preflight(env.of(ops, "harness.decommission-unit", "x@"))
    assert not pre.ok and pre.detail.startswith("[drift]")


def test_a_unit_the_manifest_does_not_record_is_refused(env):
    ops = env.plan()
    env.run_all(ops[:1])
    op = env.of(ops, "harness.decommission-unit", "x@")
    bad = dataclasses.replace(op, target="other@artisan.timer", desired={**op.desired, "unit": "other@artisan.timer"})
    assert env.handler.preflight(bad).detail.startswith("[scope]")


# --- drift, symlink, unclassified-artifact, exdev -----------------------------------------------


def moves_ready(env):
    ops = env.plan()
    move, _ = run_upto(env, ops, "harness.decommission-move")
    return ops, move


def test_drift_the_source_digest_moved_since_the_plan(env):
    ops, move = moves_ready(env)
    Path(move.desired["source"]).write_text("changed after the plan")
    text = refusal_text(env, move)
    assert text.startswith("[drift]")
    assert os.path.exists(move.desired["source"]) and not os.path.lexists(move.desired["destination"])


def test_drift_between_preflight_and_execute(env):
    ops, move = moves_ready(env)
    move = plain(move)
    assert env.handler.preflight(move).ok
    Path(move.desired["source"]).write_text("changed in the gap")
    with pytest.raises(OperationFailed, match=r"^\[drift\]"):
        env.handler.execute(move)
    assert not os.path.lexists(move.desired["destination"])


def test_drift_after_the_rename_halts_and_rollback_can_rename_back(env, tmp_path):
    def noisy(src_fd, src_name, dst_fd, dst_name):
        P._default_rename(src_fd, src_name, dst_fd, dst_name)
        fd = os.open(dst_name, os.O_WRONLY | os.O_APPEND, dir_fd=dst_fd)  # the tree changes right after the move
        os.write(fd, b"racing writer")
        os.close(fd)

    env.port._rename_prim = noisy
    ops, move = moves_ready(env)
    intent = env.handler.rollback_intent(move)
    with pytest.raises(EscalatingHalt, match=r"\[drift\]"):
        env.handler.execute(move)
    assert not os.path.lexists(move.desired["source"]) and os.path.exists(move.desired["destination"])
    assert env.handler.can_rollback(intent).ok  # the halted digest is durable evidence: rename-back is allowed
    env.port._rename_prim = P._default_rename  # the racing writer is gone
    env.handler.rollback_mutation(intent)
    assert os.path.exists(move.desired["source"]) and not os.path.lexists(move.desired["destination"])
    assert Path(move.desired["source"]).read_text().endswith("racing writer")


def test_symlink_at_depth_in_a_source_is_refused(env):
    ops = env.plan()
    os.symlink("/etc/hostname", f"{env.state_dir}/runtime-controller/lnk")
    move, _ = run_upto(env, ops, "harness.decommission-move", "runtime-controller")
    assert refusal_text(env, move).startswith("[symlink]")
    assert os.path.exists(move.desired["source"])


def test_a_symlinked_ancestor_of_a_source_is_refused(env, tmp_path):
    ops = env.plan()
    move, _ = run_upto(env, ops, "harness.decommission-move", "runtime-controller")
    outside = env.root_dir / "outside"
    outside.mkdir()
    shutil.move(f"{env.home}/.local/state/pantheon/personas", outside / "personas")
    os.symlink(outside / "personas", f"{env.home}/.local/state/pantheon/personas")
    assert refusal_text(env, move).startswith("[symlink]")
    assert (outside / "personas").exists()


def test_a_symlinked_ancestor_of_the_destination_is_refused(env):
    ops = env.plan()
    move, _ = run_upto(env, ops, "harness.decommission-move", "x@")
    tree = f"{env.root}/tree"
    os.makedirs(env.root_dir / "elsewhere")
    os.symlink(env.root_dir / "elsewhere", tree)
    assert refusal_text(env, move).startswith("[symlink]")
    assert list((env.root_dir / "elsewhere").iterdir()) == []


@pytest.mark.parametrize("maker", ["fifo", "socket"])
def test_special_files_in_a_source_are_unclassified(env, maker):
    ops = env.plan()
    target = f"{env.state_dir}/runtime-controller/special"
    if maker == "fifo":
        os.mkfifo(target)
        sock = None
    else:
        import socket
        sock = socket.socket(socket.AF_UNIX)
        here = os.getcwd()
        os.chdir(os.path.dirname(target))  # a relative name: the absolute path is too long for AF_UNIX
        try:
            sock.bind("special")
        finally:
            os.chdir(here)
    try:
        move, _ = run_upto(env, ops, "harness.decommission-move", "runtime-controller")
        assert refusal_text(env, move).startswith("[unclassified-artifact]")
    finally:
        if sock:
            sock.close()


def test_the_destination_must_be_absent(env):
    ops, move = moves_ready(env)
    os.makedirs(os.path.dirname(move.desired["destination"]))
    Path(move.desired["destination"]).write_text("already here")
    text = refusal_text(env, move)
    assert text.startswith("[destination-exists]")
    assert os.path.exists(move.desired["source"]) and Path(move.desired["destination"]).read_text() == "already here"


@pytest.mark.parametrize("via", ["primitive", "precheck"])
def test_exdev_never_falls_back_to_copy_then_remove(env, monkeypatch, via):
    ops, move = moves_ready(env)
    forbidden = []
    for mod, names in ((os, ("rename", "renames", "link", "symlink", "unlink", "remove", "rmdir")),
                       (shutil, ("copy", "copy2", "copyfile", "copytree", "move", "rmtree"))):
        for name in names:
            monkeypatch.setattr(mod, name, lambda *a, _n=name, **k: forbidden.append(_n))
    if via == "primitive":
        def exdev(*a):
            raise OSError(errno.EXDEV, "cross-device")
        env.port._rename_prim = exdev
    else:
        env.port._st_dev_entry = lambda fd, name: 1
        env.port._st_dev_dir = lambda fd: 2
    with pytest.raises(EscalatingHalt, match=r"\[exdev\]"):
        env.handler.execute(move)
    monkeypatch.undo()
    assert forbidden == []
    assert os.path.exists(move.desired["source"])  # still in place
    assert not os.path.lexists(move.desired["destination"])  # nothing at the destination


def test_an_unavailable_noreplace_primitive_is_a_typed_halt(env):
    def enosys(*a):
        raise OSError(errno.ENOSYS, "no")
    env.port._rename_prim = enosys
    ops, move = moves_ready(env)
    with pytest.raises(EscalatingHalt, match=r"\[noreplace-unsupported\]"):
        env.handler.execute(move)
    assert os.path.exists(move.desired["source"])


def test_a_secret_in_a_moved_tree_is_never_opened(tmp_path, monkeypatch):
    import builtins
    env = Env(tmp_path, with_state_secret=True)
    ops = env.plan()
    secret = f"{env.state_dir}/auth.json"
    env.of(ops, "harness.decommission-move", "runtime-controller")
    # extend the plan: move the whole state dir, secret included
    tree = env.port.observe_tree(env.state_dir)
    body_move = {"source": env.state_dir, "destination": f"{env.root}/tree/{env.state_dir[len(env.home) + 1:]}",
                 "kind": "dir", "sha256": R.tree_digest(tree, env.state_dir), "bytes": R.tree_bytes(tree, env.state_dir)}
    env.moves = [env.moves[0], body_move]
    ops = env.plan()
    opened = []
    real_os_open, real_open = os.open, builtins.open
    monkeypatch.setattr(os, "open", lambda p, f, *a, **k: (opened.append(str(p)), real_os_open(p, f, *a, **k))[1])
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    env.run_all([o for o in ops if o.kind != "harness.decommission-commit"])
    assert "auth.json" not in {os.path.basename(p) for p in opened}
    assert os.path.exists(f"{body_move['destination']}/auth.json") and not os.path.exists(secret)


# --- unit-state-ambiguous -------------------------------------------------------------------------


@pytest.mark.parametrize("patch", [
    {"ActiveState": "activating"}, {"ActiveState": "deactivating"}, {"ActiveState": "reloading"},
    {"ActiveState": "weird"}, {"LoadState": "masked"}, {"LoadState": "error"}, {"UnitFileState": ""},
    {"UnitFileState": "mystery"},
])
def test_ambiguous_unit_states_are_refused(env, patch):
    ops = env.plan()
    env.run_all(ops[:1])
    env.systemd.units[TIMER].update(patch)
    pre = env.handler.preflight(env.of(ops, "harness.decommission-unit", "x@"))
    assert not pre.ok and pre.detail.startswith("[unit-state-ambiguous]"), pre.detail


@pytest.mark.parametrize("answer", [
    "",  # a missing observation
    show_text([unit_props(TIMER), unit_props(TIMER)]),  # a duplicate observation
    show_text([unit_props("other.service")]),  # a unit nobody asked for
    "Id=" + TIMER + "\nLoadState=loaded\n",  # a missing property
])
def test_missing_duplicate_or_unasked_observations_are_ambiguous(env, answer):
    ops = env.plan()
    env.run_all(ops[:1])
    real = env.systemd.run
    env.systemd.run = lambda argv, **k: CommandResult(0, answer, "") if argv[4:5] == ["show"] else real(argv, **k)
    pre = env.handler.preflight(env.of(ops, "harness.decommission-unit", "x@"))
    assert not pre.ok and pre.detail.startswith("[unit-state-ambiguous]"), pre.detail


def test_an_unobservable_manager_is_could_not_ask(env):
    ops = env.plan()
    env.run_all(ops[:1])
    env.systemd.run = lambda argv, **k: CommandResult(1, "", "Failed to connect to bus")
    assert not env.handler.preflight(env.of(ops, "harness.decommission-unit", "x@")).ok


def test_a_not_found_unit_with_no_file_state_is_definite():
    assert R and __import__("tools.germinate.seat_backend.decommission_handlers", fromlist=["x"]).unit_ambiguity(
        "x.service", unit_props("x.service", "not-found", "inactive", file_state="")) is None


# --- peer-path-active -------------------------------------------------------------------------


def armed(**over):
    return {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "disabled", **over}


def test_in_flight_remediation_refuses(env):
    ops = env.plan()
    for state in ("active", "activating"):
        env.peer = clean_peer(remediation_unit=armed(ActiveState=state))
        pre = env.handler.preflight(ops[0])
        assert not pre.ok and pre.detail.startswith("[peer-path-active]") and "in flight" in pre.detail


def test_remediation_must_be_vetoed(env):
    ops = env.plan()
    env.peer = clean_peer(remediation={"observed_at": "2026-11-18T12:00:00Z", "maintenance": None, "seat_state": None})
    assert env.handler.preflight(ops[0]).detail.startswith("[peer-path-active]")
    env.peer = clean_peer(remediation={"observed_at": "2026-11-18T12:00:00Z",
                                       "maintenance": {"expires": "2026-11-18T11:00:00Z"}, "seat_state": None})
    assert env.handler.preflight(ops[0]).detail.startswith("[peer-path-active]")  # an expired window vetoes nothing


@pytest.mark.parametrize("peer", [None, {}, {"peer_units": {}}, "nope"])
def test_missing_peer_observation_is_could_not_ask(env, peer):
    env.peer = peer
    pre = env.handler.preflight(env.plan()[0])
    assert not pre.ok and pre.detail.startswith("[peer-path-active]")


def test_a_peer_observer_that_raises_is_could_not_ask(env):
    def boom():
        raise RuntimeError("no mailbox hub")
    env.handler._peer_observer = boom
    assert env.handler.preflight(env.plan()[0]).detail.startswith("[peer-path-active]")


def test_armed_peer_coverage_refuses_the_record(env):
    ops = env.plan()
    op = ops[0]
    cov = "pantheon-context-fill-monitor@artisan.timer"
    bad = dataclasses.replace(op, desired={**op.desired, "peer_coverage": cov})
    env.peer = clean_peer(peer_units={cov: {"account": "recovery", "LoadState": "loaded", "UnitFileState": "enabled",
                                            "ActiveState": "active"}})
    assert env.handler.preflight(bad).detail.startswith("[peer-path-active]")
    env.peer = clean_peer()  # unobserved coverage is could-not-ask
    assert env.handler.preflight(bad).detail.startswith("[peer-path-active]")


@pytest.mark.parametrize("spec", [
    armed(UnitFileState="enabled"), armed(ActiveState="active"), armed(ActiveState="activating"), armed(ActiveState="failed"),
])
def test_an_armed_or_in_flight_receiver_refuses_a_move(env, spec):
    ops, move = moves_ready(env)
    env.peer = clean_peer(receivers={"pantheon-mailbox-wake@artisan.path": spec})
    text = refusal_text(env, move)
    assert text.startswith("[peer-path-active]") and "armed or in flight" in text
    assert os.path.exists(move.desired["source"])


def test_a_receiver_whose_paths_resolve_inside_a_quarantined_tree_refuses(env):
    ops, move = moves_ready(env)
    for field in ("ExecStart", "WorkingDirectory", "Watched"):
        inside = f"{move.desired['source']}/x" if field != "ExecStart" else f"{{ path={move.desired['source']}/run ; }}"
        env.peer = clean_peer(receivers={"tg-poller@artisan.service": armed(**{field: inside})})
        assert "resolves inside" in refusal_text(env, plain(move)), field


def test_a_poller_provably_absent_or_elsewhere_does_not_refuse(env):
    ops, move = moves_ready(env)
    env.peer = clean_peer(receivers={
        "a.path": {"LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": ""},
        "b.service": armed(ExecStart="{ path=/usr/bin/elsewhere ; }")})
    assert env.handler.preflight(plain(move)).ok


def test_receivers_that_cannot_be_asked_refuse(env):
    ops, move = moves_ready(env)
    env.peer = clean_peer(receivers={"a.path": {"LoadState": "loaded"}})
    assert refusal_text(env, plain(move)).startswith("[peer-path-active]")


def test_a_live_peer_unit_inside_a_source_refuses(env):
    ops, move = moves_ready(env)
    env.peer = clean_peer(peer_units={"x@w.service": {"account": "recovery", "LoadState": "loaded",
                                                      "UnitFileState": "enabled", "ActiveState": "active",
                                                      "ExecStart": f"{{ path={move.desired['source']}/bin ; }}"}})
    assert "live peer unit" in refusal_text(env, plain(move))


def test_a_pane_inside_a_source_that_is_not_the_runtime_session_refuses_the_controller_stop(env):
    ops = env.plan()
    env.systemd.sessions.append("someone-elses")
    env.systemd.panes.append(("someone-elses", 99, f"{env.state_dir}/runtime-controller/deep"))
    ctrl, _ = run_upto(env, ops, "harness.decommission-unit", "runtime-controller")
    text = refusal_text(env, plain(ctrl))
    assert text.startswith("[peer-path-active]") and "someone-elses" in text
    assert env.systemd.units[CONTROLLER]["ActiveState"] == "active"  # nothing was stopped


def test_the_runtime_scopes_own_session_is_exempt_on_the_controller_stop(env):
    ops = env.plan()
    ctrl, _ = run_upto(env, ops, "harness.decommission-unit", "runtime-controller")
    assert env.handler.preflight(plain(ctrl)).ok  # SESSION has a pane inside the tree, and it is the one the stop ends


def test_a_pane_inside_a_source_refuses_a_move(env):
    ops, move = moves_ready(env)
    env.systemd.sessions.append("other")
    env.systemd.panes.append(("other", 5, f"{move.desired['source']}"))
    assert refusal_text(env, move).startswith("[peer-path-active]")


def test_an_unobservable_tmux_is_could_not_ask(env):
    ops, move = moves_ready(env)
    env.systemd.tmux_error = CommandResult(1, "", "error connecting to /tmp/x (Permission denied)")
    assert refusal_text(env, move).startswith("[peer-path-active]")


# --- host-mismatch ----------------------------------------------------------------------------


@pytest.mark.parametrize("host", [("host-b", "rev-1"), ("host-a", "rev-2"), ("", "rev-1"), None])
def test_a_wrong_or_unobservable_host_refuses_every_op_at_preflight_and_execute(env, host):
    ops = env.plan()
    env.host = host
    if host is None:
        env.handler._host_observer = lambda: (_ for _ in ()).throw(RuntimeError("no machine-id"))
    for op in ops:
        pre = env.handler.preflight(op)
        assert not pre.ok and pre.detail.startswith("[host-mismatch]"), (op.operation_id, pre.detail)
    for op in ops[:1] + ops[-1:]:
        with pytest.raises(OperationFailed, match=r"\[host-mismatch\]"):
            env.handler.execute(op)
    assert not os.path.exists(env.root)  # nothing was written


def test_a_host_change_after_execution_refuses_can_rollback_and_rollback(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    env.host = ("host-b", "rev-1")
    for _op, _i, m in mutations:
        res = env.handler.can_rollback(m)
        assert not res.ok and "[host-mismatch]" in res.detail
        with pytest.raises(OperationFailed, match=r"\[host-mismatch\]"):
            env.handler.rollback_mutation(m)
    assert env.read_manifest()["status"] == "staged"


def test_a_mutation_recorded_under_another_binding_is_refused(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    _op, _i, m = mutations[0]
    forged = dataclasses.replace(m, before={**m.before, "placement_revision": "rev-0"})
    assert not env.handler.can_rollback(forged).ok
    with pytest.raises(OperationFailed, match=r"\[host-mismatch\]"):
        env.handler.rollback_mutation(forged)


def test_the_binding_must_be_trusted_data():
    with pytest.raises(ValueError):
        Handler(None, ("host-a", "rev-1"), lambda: ("a", "b"), lambda: {}, lambda: "")


# --- satisfied-absorbing ----------------------------------------------------------------------


def test_committed_absorbs_every_mutating_op_and_every_rollback(env):
    ops = env.plan()
    mutations = env.run_all(ops)
    for op in ops:
        pre = env.handler.preflight(op)
        assert not pre.ok and pre.detail.startswith("[satisfied-absorbing]"), (op.operation_id, pre.detail)
        with pytest.raises(OperationFailed, match=r"\[satisfied-absorbing\]"):
            env.handler.execute(op)
    for _op, _i, m in mutations:
        res = env.handler.can_rollback(m)
        assert not res.ok and "[satisfied-absorbing]" in res.detail
        with pytest.raises(OperationFailed, match=r"\[satisfied-absorbing\]"):
            env.handler.rollback_mutation(m)
    for op in ops:  # verification stays read-only and allowed
        assert env.handler.verify_operation(op).ok
    assert env.read_manifest()["status"] == "committed"


def test_a_malformed_receipt_blocks_every_operation_including_commit(env):
    ops = env.plan()
    env.run_all(ops[:-1])
    Path(RC.receipt_path(env.root)).write_text("{}")
    assert env.handler.preflight(ops[-1]).ok  # the retry performs the fresh observations at the attempt
    with pytest.raises(EscalatingHalt, match=r"\[receipt-invalid\]"):
        env.handler.execute(ops[-1])
    assert env.handler.preflight(ops[1]).detail.startswith("[receipt-barrier]")


# --- the commit op -------------------------------------------------------------------------------


def test_commit_halts_without_a_receipt_when_something_is_still_there(env):
    ops = env.plan()
    env.run_all(ops[:-1])
    env.systemd.sessions.append(SESSION)  # the runtime session came back
    commit = ops[-1]
    with pytest.raises(EscalatingHalt, match=r"\[not-absent\]"):
        env.handler.execute(commit)
    assert not os.path.exists(RC.receipt_path(env.root))
    assert env.read_manifest()["status"] == "staged"


def test_commit_without_escalation_marker_halts_plain(env):
    ops = env.plan()
    env.run_all(ops[:-1])
    env.systemd.units[TIMER].update(LoadState="loaded", UnitFileState="disabled")
    with pytest.raises(OperationFailed) as exc:
        env.handler.execute(plain(ops[-1]))
    assert not isinstance(exc.value, EscalatingHalt) and "[not-absent]" in str(exc.value)


def test_commit_writes_the_receipt_first_then_the_status(env, monkeypatch):
    ops = env.plan()
    env.run_all(ops[:-1])
    order = []
    real_new, real_rewrite = env.port.write_new, env.port.rewrite_manifest
    env.port.write_new = lambda p, d: (order.append(("receipt", os.path.basename(p))), real_new(p, d))[1]
    env.port.rewrite_manifest = lambda p, d: (order.append(("status", json.loads(d)["status"])), real_rewrite(p, d))[1]
    env.handler.execute(ops[-1])
    assert order == [("receipt", "verify-absent.json"), ("status", "committed")]


def test_commit_refuses_a_second_receipt_and_leaves_the_first(env):
    ops = env.plan()
    env.run_all(ops)
    first = Path(RC.receipt_path(env.root)).read_bytes()
    with pytest.raises(OperationFailed):
        env.handler.execute(ops[-1])
    assert Path(RC.receipt_path(env.root)).read_bytes() == first


def test_commit_rollback_refuses_after_commit_but_is_a_no_op_before(env):
    ops = env.plan()
    env.run_all(ops[:-1])
    intent = env.handler.rollback_intent(ops[-1])
    assert env.handler.can_rollback(intent).ok
    env.handler.rollback_mutation(intent)  # nothing ran, nothing to undo
    env.run_all(ops[-1:])
    assert not env.handler.can_rollback(intent).ok
    with pytest.raises(OperationFailed, match=r"\[satisfied-absorbing\]"):
        env.handler.rollback_mutation(intent)


# --- rollback: receipt-bound, before commit only -----------------------------------------------


def test_rollback_before_commit_renames_back_and_restores_the_bytes(env):
    ops = env.plan()
    originals = {m["source"]: env.port.observe_tree(m["source"]) for m in env.moves}
    mutations = env.run_all(ops[:-1])
    for m in env.moves:
        assert not os.path.lexists(m["source"])
    for _op, _i, m in reversed(mutations):
        res = env.handler.can_rollback(m)
        assert res.ok and res.classification in ("owned", "not-applied"), (m.operation_id, res)
        env.handler.rollback_mutation(m)
    for m in env.moves:
        assert env.port.observe_tree(m["source"]) == originals[m["source"]]  # byte-identical (same digests)
        assert not os.path.lexists(m["destination"])
    assert env.systemd.units[TIMER]["ActiveState"] == "active" and env.systemd.units[CONTROLLER]["UnitFileState"] == "enabled"
    manifest = env.read_manifest()
    assert manifest["status"] == "undone" and os.path.exists(env.manifest_path)  # kept, only marked undone
    assert not os.path.exists(RC.receipt_path(env.root))


def test_rollback_of_an_unexecuted_op_is_not_applied(env):
    ops = env.plan()
    env.run_all(ops[:1])
    intent = env.handler.rollback_intent(env.of(ops, "harness.decommission-move", "x@"))
    res = env.handler.can_rollback(intent)
    assert res.ok and res.classification == "not-applied"
    env.handler.rollback_mutation(intent)
    assert os.path.exists(env.unit_file)


def test_rollback_is_refused_when_the_manifest_body_changed(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    doc = env.read_manifest()
    Path(env.manifest_path).write_text(R.canonical(dict(doc, plan_revision="other")))
    _op, _i, m = mutations[1]
    res = env.handler.can_rollback(m)
    assert not res.ok and "[drift]" in res.detail
    with pytest.raises(OperationFailed, match=r"\[drift\]"):
        env.handler.rollback_mutation(m)


def test_rollback_is_refused_for_a_different_stamp(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    _op, _i, m = mutations[1]
    forged = dataclasses.replace(m, before={**m.before, "stamp": "20260101T000000Z"})
    assert not env.handler.can_rollback(forged).ok


def test_a_move_rollback_refuses_when_the_quarantined_copy_changed(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    _op, _i, m = next(t for t in mutations if t[0].kind == "harness.decommission-move")
    Path(m.before["destination"]).write_text("edited in quarantine")
    res = env.handler.can_rollback(m)
    assert not res.ok and res.classification == "drifted"
    with pytest.raises(OperationFailed, match=r"\[drift\]"):
        env.handler.rollback_mutation(m)
    assert not os.path.lexists(m.before["source"])


def test_a_move_rollback_never_overwrites_a_source_that_came_back(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    _op, _i, m = next(t for t in mutations if t[0].kind == "harness.decommission-move")
    Path(m.before["source"]).parent.mkdir(parents=True, exist_ok=True)
    Path(m.before["source"]).write_text("someone recreated it")
    assert not env.handler.can_rollback(m).ok
    with pytest.raises(OperationFailed):
        env.handler.rollback_mutation(m)
    assert Path(m.before["source"]).read_text() == "someone recreated it"


def test_the_composite_controller_undo_stops_and_escalates_when_sources_are_not_back(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    ctrl = next(m for op, _i, m in mutations if op.target == CONTROLLER)
    with pytest.raises(EscalatingRollbackStop) as exc:
        env.handler.rollback_mutation(ctrl)
    assert exc.value.recipient == "recovery" and exc.value.subject == ACCOUNT
    assert "enable" not in verbs(env)  # nothing was re-enabled


def test_the_composite_controller_undo_escalates_when_the_re_enable_does_not_take(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    for _op, _i, m in reversed(mutations):
        if m.kind == "harness.decommission-move":
            env.handler.rollback_mutation(m)
    env.systemd.stuck.add(CONTROLLER)
    ctrl = next(m for op, _i, m in mutations if op.target == CONTROLLER)
    with pytest.raises(EscalatingRollbackStop, match="did not take"):
        env.handler.rollback_mutation(ctrl)


def test_a_plain_unit_undo_that_does_not_take_is_a_plain_failure(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    for _op, _i, m in reversed(mutations):
        if m.kind == "harness.decommission-move":
            env.handler.rollback_mutation(m)
    env.systemd.stuck.add(TIMER)
    timer = next(m for op, _i, m in mutations if op.target == TIMER)
    with pytest.raises(OperationFailed) as exc:
        env.handler.rollback_mutation(timer)
    assert not isinstance(exc.value, EscalatingRollbackStop)


# --- escalation of forward halts ---------------------------------------------------------------


def test_a_stuck_controller_stop_halts_with_an_escalation(env):
    ops = env.plan()
    ctrl, _ = run_upto(env, ops, "harness.decommission-unit", "runtime-controller")
    env.systemd.stuck.add(CONTROLLER)
    env.handler.execute(ctrl)
    with pytest.raises(EscalatingHalt) as exc:
        env.handler.verify_operation(ctrl)  # the postcondition is unmet right after the attempt
    assert exc.value.recipient == "recovery" and exc.value.subject == ACCOUNT


def test_a_non_escalating_failure_is_a_plain_operation_failure(env):
    ops = env.plan()
    env.run_all(ops[:1])
    env.systemd.units[TIMER]["UnitFileState"] = "static"
    with pytest.raises(OperationFailed) as exc:
        env.handler.execute(env.of(ops, "harness.decommission-unit", "x@"))
    assert not isinstance(exc.value, EscalatingHalt)


def test_escalating_ops_defer_their_checks_to_the_attempt(env):
    ops = env.plan()
    ctrl, _ = run_upto(env, ops, "harness.decommission-unit", "runtime-controller")
    env.systemd.units[CONTROLLER]["ActiveState"] = "deactivating"
    pre = env.handler.preflight(ctrl)
    assert pre.ok and "escalating" in pre.detail
    with pytest.raises(EscalatingHalt, match=r"\[unit-state-ambiguous\]"):
        env.handler.execute(ctrl)


# --- observe ---------------------------------------------------------------------------------------


def test_observe_gives_the_planners_seat_shape(env):
    handler = Handler(env.port, BINDING, lambda: env.host, lambda: env.peer, lambda: env.now,
                      observe_paths=[env.state_dir], observe_units=[TIMER], target_manifest_sha256="a" * 64)
    out = handler.observe("harness-manager", f"seat-{ACCOUNT}")
    seat = out["seat"]
    assert out["account"] == ACCOUNT and seat["uid"] == UID and seat["user_bus"] is True
    assert seat["target_manifest_sha256"] == "a" * 64
    assert set(seat["units"]) == {TIMER, SCOPE} and SESSION in seat["sessions"]
    assert env.state_dir in seat["files"] and "peer_units" in seat and "remediation" in seat
    assert handler.observe("harness-manager", "seat-someone-else") == {"account": None, "seat": None}


def test_the_handler_name_is_the_planners_observation_key():
    import importlib.util
    spec = importlib.util.spec_from_file_location("hm_planner", Path(R.__file__).with_name("harness-manager.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert Handler.name == mod.DECOMMISSION_HANDLER


def test_the_quarantine_root_is_the_contracts_root(tmp_path):
    env = Env(tmp_path)
    assert env.root == f"{env.home}/.local/state/pantheon/quarantine/decommission/{STAMP}"
    assert R.quarantine_root(ACCOUNT, STAMP) == f"/home/{ACCOUNT}/.local/state/pantheon/quarantine/decommission/{STAMP}"
    assert env.root.replace(env.home, f"/home/{ACCOUNT}") == R.quarantine_root(ACCOUNT, STAMP)
    move = env.moves[0]
    assert move["destination"].replace(env.home, f"/home/{ACCOUNT}") == R.destination(
        R.quarantine_root(ACCOUNT, STAMP), ACCOUNT, move["source"].replace(env.home, f"/home/{ACCOUNT}"))


def test_read_machine_id_is_no_follow(tmp_path):
    from tools.germinate.seat_backend.decommission_handlers import read_machine_id
    real = tmp_path / "machine-id"
    real.write_text("abc123\n")
    assert read_machine_id(str(real)) == "abc123"
    os.symlink(real, tmp_path / "link")
    with pytest.raises(OSError):
        read_machine_id(str(tmp_path / "link"))
    (tmp_path / "empty").write_text("")
    with pytest.raises(P.SeatPortError):
        read_machine_id(str(tmp_path / "empty"))
