"""T-6254 review r1 pins: absorbing by manifest alone, the two drift checks apart, port refusals,
malformed mutation records, and the uncovered-secret refusal at record."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend import decommission_receipt as RC
from tools.persona_installer import MutationRecord, OperationFailed
from tools.germinate.seat_backend.tests.test_decommission_support import (  # noqa: F401  (autouse fixture)
    ACCOUNT, STAMP, Env, no_subprocess,
)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def plain(op):
    return dataclasses.replace(op, desired={k: v for k, v in op.desired.items() if k != "escalate_on_halt"})


def first_move(env):
    ops = env.plan()
    idx = next(i for i, o in enumerate(ops) if o.kind == "harness.decommission-move" and "x@" in o.target)
    env.run_all(ops[:idx])
    return ops, ops[idx]


# --- B1: committed manifest, receipt missing -----------------------------------------------------------


def test_a_committed_manifest_absorbs_even_when_the_receipt_is_missing(env):
    ops = env.plan()
    mutations = env.run_all(ops)
    os.rename(RC.receipt_path(env.root), RC.receipt_path(env.root) + ".aside")  # moved aside, not deleted
    assert not os.path.exists(RC.receipt_path(env.root))
    for op in ops:
        pre = env.handler.preflight(op)
        assert not pre.ok and pre.detail.startswith("[satisfied-absorbing]"), op.operation_id
        with pytest.raises(OperationFailed, match=r"\[satisfied-absorbing\]"):
            env.handler.execute(op)
    for _op, _i, m in mutations:
        res = env.handler.can_rollback(m)
        assert not res.ok and "[satisfied-absorbing]" in res.detail
        with pytest.raises(OperationFailed, match=r"\[satisfied-absorbing\]"):
            env.handler.rollback_mutation(m)
    calls = len(env.systemd.calls)
    for op in ops[:-1]:
        assert env.handler.verify_operation(op).ok  # read-only and allowed
    assert all(c[0] == "/usr/bin/tmux" or c[4] == "show" for c in env.systemd.calls[calls:])
    assert env.read_manifest()["status"] == "committed" and not os.path.exists(RC.receipt_path(env.root))


# --- B2: each drift check on its own ---------------------------------------------------------------------


def test_the_port_re_digest_before_the_rename_refuses_and_never_renames(env):
    ops, move = first_move(env)
    called = []
    real = env.port._rename_prim
    env.port._rename_prim = lambda *a: (called.append(a), real(*a))[1]
    with pytest.raises(P.DriftRefused):
        env.port.quarantine(move.desired["source"], move.desired["destination"], expected_digest="0" * 64)
    assert called == [] and os.path.exists(move.desired["source"]) and not os.path.lexists(move.desired["destination"])
    # and the right digest is allowed through to the primitive
    env.port.quarantine(move.desired["source"], move.desired["destination"], expected_digest=move.desired["sha256"])
    assert len(called) == 1


def test_destination_created_after_the_check_is_never_overwritten(env):
    _ops, move = first_move(env)
    source, destination = move.desired["source"], move.desired["destination"]
    real = env.port._rename_prim

    def race(src_fd, src_name, dst_fd, dst_name):
        fd = os.open(dst_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dst_fd)
        os.write(fd, b"raced-in victim")
        os.close(fd)
        real(src_fd, src_name, dst_fd, dst_name)

    env.port._rename_prim = race
    with pytest.raises(P.DestinationExists):
        env.port.quarantine(source, destination, expected_digest=move.desired["sha256"])
    assert Path(source).exists()
    assert Path(destination).read_bytes() == b"raced-in victim"


def test_a_successful_move_fsyncs_both_changed_parent_directories(env, monkeypatch):
    _ops, move = first_move(env)
    source, destination = move.desired["source"], move.desired["destination"]
    source_parent = os.stat(os.path.dirname(source), follow_symlinks=False)
    seen = []
    real = os.fsync

    def record(fd):
        st = os.fstat(fd)
        seen.append((st.st_dev, st.st_ino))
        real(fd)

    monkeypatch.setattr(P.os, "fsync", record)
    env.port.quarantine(source, destination, expected_digest=move.desired["sha256"])
    destination_parent = os.stat(os.path.dirname(destination), follow_symlinks=False)
    assert (source_parent.st_dev, source_parent.st_ino) in seen
    assert (destination_parent.st_dev, destination_parent.st_ino) in seen


def test_the_handler_preflight_refuses_drift_on_a_non_escalating_move_and_renames_nothing(env):
    ops, move = first_move(env)
    move = plain(move)
    called = []
    real = env.port._rename_prim
    env.port._rename_prim = lambda *a: (called.append(a), real(*a))
    Path(move.desired["source"]).write_text("changed after planning")
    pre = env.handler.preflight(move)
    assert not pre.ok and pre.detail.startswith("[drift]")
    assert called == [] and not os.path.lexists(move.desired["destination"])


# --- N2a / N2b: port refusals -------------------------------------------------------------------------------


def test_a_fifo_source_passed_straight_to_the_port_refuses(env):
    ops, move = first_move(env)
    fifo = f"{env.home}/pipe"
    os.mkfifo(fifo)
    called = []
    env.port._rename_prim = lambda *a: called.append(a)
    with pytest.raises(P.UnclassifiedRefused):
        env.port.quarantine(fifo, f"{env.root}/tree/pipe")
    assert called == [] and os.path.exists(fifo)


def test_a_symlinked_destination_ancestor_whose_target_already_holds_the_path_refuses(env):
    ops, move = first_move(env)
    outside = env.root_dir / "outside"
    rel = move.desired["destination"][len(env.root) + len("/tree/"):]
    os.makedirs(outside / os.path.dirname(rel))  # the target already holds the parent path
    os.symlink(outside, f"{env.root}/tree")
    called = []
    env.port._rename_prim = lambda *a: called.append(a)
    with pytest.raises(P.SymlinkRefused):
        env.port.quarantine(move.desired["source"], move.desired["destination"])
    assert called == [] and os.path.exists(move.desired["source"]) and os.listdir(outside / os.path.dirname(rel)) == []


# --- N2c: a malformed mutation record is a typed refusal ------------------------------------------------------


def test_a_malformed_mutation_record_is_a_typed_refusal_not_a_key_error(env):
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    for _op, _i, m in mutations:
        for broken in ({}, {k: v for k, v in m.before.items() if k != "undo"}, {**m.before, "undo": "rename-back"} if
                       m.before["undo"] != "rename-back" else {k: v for k, v in m.before.items() if k != "source"},
                       {**m.before, "undo": "enable-now"} if m.before["undo"] != "enable-now" else
                       {k: v for k, v in m.before.items() if k != "unit"}):
            bad = dataclasses.replace(m, before=broken)
            res = env.handler.can_rollback(bad)
            assert not res.ok and res.detail.startswith("[")
            with pytest.raises(OperationFailed) as exc:
                env.handler.rollback_mutation(bad)
            assert str(exc.value).startswith("[")
    assert env.read_manifest()["status"] == "staged"
    bad = MutationRecord("x", "harness.decommission-move", "t", ACCOUNT, True, None, None)  # type: ignore[arg-type]
    assert not env.handler.can_rollback(bad).ok


# --- N1-partial: a retained secret the port would digest by content refuses at record -------------------------


def test_an_uncovered_retained_secret_refuses_at_record(env):
    ops = env.plan()
    token = f"{env.state_dir}/github-token"  # not matched by the name pattern
    body = env.body()
    body["secrets_retained"] = [{"path": token, "source": "x"}]
    from tools.germinate.components import harness_manager_remove as R
    rec = dataclasses.replace(ops[0], desired={**ops[0].desired, "document": R.canonical(body), "sha256": R.digest(body)})
    pre = env.handler.preflight(rec)
    assert not pre.ok and pre.detail.startswith("[secret-uncovered]")
    with pytest.raises(OperationFailed, match=r"\[secret-uncovered\]"):
        env.handler.execute(rec)
    assert not os.path.exists(env.root)
    env.port._secret_paths = frozenset({token})  # the construction contract met: it is covered
    assert env.handler.preflight(rec).ok
    assert env.handler.preflight(ops[0]).ok  # a pattern-matched secret (auth.json) was always covered


def test_an_out_of_home_retained_secret_refuses_even_when_its_name_matches(env):
    ops = env.plan()
    body = env.body()
    body["secrets_retained"] = [{"path": "/etc/.env", "source": "forged"}]
    from tools.germinate.components import harness_manager_remove as R
    rec = dataclasses.replace(ops[0], desired={**ops[0].desired, "document": R.canonical(body), "sha256": R.digest(body)})
    pre = env.handler.preflight(rec)
    assert not pre.ok and pre.detail.startswith("[scope]")
    with pytest.raises(OperationFailed, match=r"\[scope\]"):
        env.handler.execute(rec)
    assert not os.path.exists(env.root)
