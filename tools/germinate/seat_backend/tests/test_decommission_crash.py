"""T-6254 crash windows: a staged receipt is a barrier until a fresh-observation commit retry,
and a record root is published only after its identity and manifest are durable."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tools.germinate.seat_backend import decommission_receipt as RC
from tools.persona_installer import OperationFailed
from tools.germinate.seat_backend.tests.test_decommission_support import Env, SESSION, no_subprocess  # noqa: F401


@pytest.fixture
def crashed(tmp_path):
    env = Env(tmp_path)
    ops = env.plan()
    mutations = env.run_all(ops[:-1])
    real = env.port.rewrite_manifest

    def crash(path, data):
        raise RuntimeError("simulated crash after the receipt write, before the manifest flip")

    env.port.rewrite_manifest = crash
    with pytest.raises(RuntimeError):
        env.handler.execute(ops[-1])
    env.port.rewrite_manifest = real
    return env, ops, mutations


def test_the_crash_leaves_a_receipt_and_a_staged_manifest(crashed):
    env, ops, _ = crashed
    assert os.path.exists(RC.receipt_path(env.root)) and env.read_manifest()["status"] == "staged"


def test_only_the_commit_retry_can_cross_the_receipt_barrier(crashed):
    env, ops, _ = crashed
    for op in ops[:-1]:
        pre = env.handler.preflight(op)
        assert not pre.ok and pre.detail.startswith("[receipt-barrier]"), (op.operation_id, pre.detail)
        with pytest.raises(OperationFailed, match=r"\[receipt-barrier\]"):
            env.handler.execute(op)
    assert env.handler.preflight(ops[-1]).ok


def test_verify_is_idempotent_and_read_only(crashed):
    env, ops, _ = crashed
    tree = sorted(os.listdir(env.root))
    receipt = Path(RC.receipt_path(env.root)).read_bytes()
    first = [(e.ok, e.detail) for e in (env.handler.verify_operation(o) for o in ops)]
    calls = len(env.systemd.calls)
    second = [(e.ok, e.detail) for e in (env.handler.verify_operation(o) for o in ops)]
    assert first == second
    assert all(c[0] == "/usr/bin/tmux" or c[4] == "show" for c in env.systemd.calls[calls:])  # reads only
    assert sorted(os.listdir(env.root)) == tree and Path(RC.receipt_path(env.root)).read_bytes() == receipt
    assert env.read_manifest()["status"] == "staged"  # verify never flipped it


def test_every_rollback_refuses_including_the_move_rename_back(crashed):
    env, ops, mutations = crashed
    for _op, _intent, m in mutations:
        res = env.handler.can_rollback(m)
        assert not res.ok and "[receipt-barrier]" in res.detail, m.operation_id
        with pytest.raises(OperationFailed, match=r"\[receipt-barrier\]"):
            env.handler.rollback_mutation(m)
    for move in env.moves:
        assert not os.path.lexists(move["source"]) and os.path.exists(move["destination"])  # nothing came back


def test_a_re_run_revalidates_and_commits_without_a_second_receipt(crashed):
    env, ops, _ = crashed
    receipt = Path(RC.receipt_path(env.root)).read_bytes()
    names = sorted(os.listdir(env.root))
    env.handler.execute(ops[-1])
    assert Path(RC.receipt_path(env.root)).read_bytes() == receipt and sorted(os.listdir(env.root)) == names
    assert env.read_manifest()["status"] == "committed"


def test_commit_retry_rejects_a_receipt_that_disagrees_with_fresh_presence(crashed):
    env, ops, _ = crashed
    env.systemd.sessions.append(SESSION)
    with pytest.raises(OperationFailed, match=r"\[receipt-invalid\]"):
        env.handler.execute(ops[-1])
    assert env.read_manifest()["status"] == "staged"


def test_record_crash_before_publication_is_replayable_and_rollback_safe(tmp_path):
    env = Env(tmp_path)
    record = env.plan()[0]
    intent = env.handler.rollback_intent(record)
    real = env.port._write_new_at

    def crash(parent, name, data, **kw):
        if name == "manifest.json":
            raise RuntimeError("kill before final-root publication")
        return real(parent, name, data, **kw)

    env.port._write_new_at = crash
    with pytest.raises(RuntimeError, match="kill before"):
        env.handler.execute(record)
    assert not os.path.lexists(env.root)
    assert env.handler.can_rollback(intent).classification == "not-applied"
    env.handler.rollback_mutation(intent)
    env.port._write_new_at = real
    env.handler.execute(record)
    assert json.loads(Path(env.manifest_path).read_text())["status"] == "staged"
