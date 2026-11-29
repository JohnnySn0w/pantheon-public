"""T-6254: the exclusive, fresh, identity-pinned quarantine root; pre-existing destinations; the post-rename
inode identity. Every refusal leaves the source untouched."""

from __future__ import annotations

import dataclasses
import os
import shutil
from pathlib import Path

import pytest

from tools.germinate.components import harness_manager_remove as R
from tools.germinate.engine.escalation import EscalatingHalt
from tools.germinate.seat_backend import decommission_handlers as H
from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend import decommission_receipt as RC
from tools.persona_installer import OperationFailed
from tools.germinate.seat_backend.tests.test_decommission_support import (  # noqa: F401  (autouse fixture)
    ACCOUNT, STAMP, Env, FakeSystemd, Port, no_subprocess,
)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def root_of(home):
    return f"{home}/{ACCOUNT}/{P.QUARANTINE_BASE_REL}/{STAMP}"


@pytest.fixture
def port(tmp_path):
    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / ACCOUNT).mkdir(parents=True)
    return Port(FakeSystemd(str(home / ACCOUNT)), home)


# --- the root is created exclusively ----------------------------------------------------------------


def test_the_root_is_created_exclusively_with_0700_and_its_identity_returned(port):
    root = root_of(port._home.rsplit("/", 1)[0])
    ident = port.create_quarantine_root(root)
    st = os.lstat(root)
    assert (st.st_dev, st.st_ino) == ident and st.st_mode & 0o777 == 0o700
    assert port.verify_root(root, ident) == ident


@pytest.mark.parametrize("form", ["dir", "file", "symlink", "dangling-symlink"])
def test_a_stamp_that_exists_in_any_form_is_quarantine_exists(port, tmp_path, form):
    root = root_of(port._home.rsplit("/", 1)[0])
    os.makedirs(os.path.dirname(root))
    {"dir": lambda: os.mkdir(root), "file": lambda: Path(root).write_text("x"),
     "symlink": lambda: os.symlink(str(tmp_path), root), "dangling-symlink": lambda: os.symlink("/nowhere/x", root)}[form]()
    before = os.lstat(root)
    with pytest.raises(P.QuarantineExists):
        port.create_quarantine_root(root)
    assert os.lstat(root).st_ino == before.st_ino  # nothing changed


def test_the_shared_ancestors_may_pre_exist_and_are_not_followed(port, tmp_path):
    root = root_of(port._home.rsplit("/", 1)[0])
    os.makedirs(os.path.dirname(root))
    assert port.create_quarantine_root(root)
    other = root.replace(STAMP, "20261118T130000Z")
    os.symlink(tmp_path, os.path.dirname(root) + "/evil")
    port.create_quarantine_root(other)  # a sibling stamp is fine


def test_verify_root_refuses_a_wrong_mode_identity_owner_or_kind(port, tmp_path):
    root = root_of(port._home.rsplit("/", 1)[0])
    ident = port.create_quarantine_root(root)
    os.chmod(root, 0o755)
    with pytest.raises(P.QuarantineMismatch):
        port.verify_root(root, ident)
    os.chmod(root, 0o700)
    port._owner_uid += 1
    with pytest.raises(P.QuarantineMismatch):
        port.verify_root(root, ident)
    port._owner_uid -= 1
    with pytest.raises(P.QuarantineMismatch):
        port.verify_root(root, (ident[0], ident[1] + 1))
    os.rename(root, root + ".moved")
    os.symlink(root + ".moved", root)
    with pytest.raises(P.QuarantineMismatch):
        port.verify_root(root, ident)


# --- at record: the root pre-exists ------------------------------------------------------------------


@pytest.mark.parametrize("form", ["dir", "file", "symlink"])
def test_a_root_that_pre_exists_refuses_at_record(env, form, tmp_path):
    ops = env.plan()
    os.makedirs(os.path.dirname(env.root))
    {"dir": lambda: os.mkdir(env.root), "file": lambda: Path(env.root).write_text("x"),
     "symlink": lambda: os.symlink(env.root_dir, env.root)}[form]()
    pre = env.handler.preflight(ops[0])
    assert not pre.ok and pre.detail.startswith("[quarantine-exists]"), pre.detail
    with pytest.raises(OperationFailed):
        env.handler.execute(ops[0])
    assert os.path.exists(env.unit_file) and not os.path.exists(env.manifest_path)


def test_a_pre_existing_root_is_also_refused_by_the_port_when_the_handler_check_is_bypassed(env):
    env.plan()
    os.makedirs(env.root)
    with pytest.raises(P.QuarantineExists):
        env.port.create_quarantine_root(env.root)


# --- later ops re-verify the root ---------------------------------------------------------------------


def test_the_record_op_pins_the_roots_identity(env):
    env.run_all(env.plan()[:1])
    ident = Path(f"{env.root}/{H.ROOT_IDENTITY_FILE}").read_text()
    st = os.lstat(env.root)
    assert f'"dev":{st.st_dev}' in ident and f'"ino":{st.st_ino}' in ident


@pytest.mark.parametrize("tamper", ["mode", "swapped", "symlinked"])
def test_every_later_op_refuses_when_the_root_is_not_the_one_the_record_created(env, tamper):
    ops = env.plan()
    env.run_all(ops[:1])
    if tamper == "mode":
        os.chmod(env.root, 0o755)
    else:
        os.rename(env.root, env.root + ".aside")
        if tamper == "swapped":
            shutil.copytree(env.root + ".aside", env.root)  # same bytes, different inode
        else:
            os.symlink(env.root + ".aside", env.root)
    for op in ops[1:]:
        pre = env.handler.preflight(op)
        if op.desired.get("escalate_on_halt") == "true":
            with pytest.raises(OperationFailed, match=r"\[(quarantine-identity|symlink)\]"):
                env.handler.execute(op)
        else:
            assert not pre.ok and pre.detail.split("]")[0] in ("[quarantine-identity", "[symlink"), pre.detail
    assert os.path.exists(env.unit_file)


# --- destinations -------------------------------------------------------------------------------------


def test_destinations_are_derived_from_the_move_entries_and_unique(env):
    moves = env.moves
    assert len({m["destination"] for m in moves}) == len(moves)
    for m in moves:
        rel = R.destination(R.quarantine_root(ACCOUNT, STAMP), ACCOUNT, m["source"].replace(env.home, f"/home/{ACCOUNT}"))
        assert m["destination"].replace(env.home, f"/home/{ACCOUNT}") == rel
        assert m["destination"].startswith(f"{env.root}/tree/")


def test_two_moves_sharing_a_destination_are_refused_at_record(env):
    ops = env.plan()
    body = env.body()
    body["moves"] = [dict(env.moves[0]), dict(env.moves[0])]
    op = ops[0]
    bad = dataclasses.replace(op, desired={**op.desired, "document": R.canonical(body), "sha256": R.digest(body)})
    pre = env.handler.preflight(bad)
    assert not pre.ok and pre.detail.startswith("[scope]")


def moves_ready(env):
    ops = env.plan()
    idx = next(i for i, o in enumerate(ops) if o.kind == "harness.decommission-move" and "x@" in o.target)
    env.run_all(ops[:idx])
    return ops[idx]


@pytest.mark.parametrize("form", ["file", "empty-dir", "nonempty-dir", "symlink"])
def test_a_destination_that_pre_exists_refuses_and_the_source_is_untouched(env, form, tmp_path):
    move = moves_ready(env)
    dest, src = move.desired["destination"], move.desired["source"]
    before = Path(src).read_bytes()
    os.makedirs(os.path.dirname(dest))
    if form == "file":
        Path(dest).write_text("squatter")
    elif form == "symlink":
        os.symlink(tmp_path, dest)
    else:
        os.mkdir(dest)
        if form == "nonempty-dir":
            Path(dest, "junk").write_text("j")
    with pytest.raises(EscalatingHalt, match=r"\[(destination-exists|symlink)\]"):
        env.handler.execute(move)
    assert Path(src).read_bytes() == before and os.path.lexists(dest)


@pytest.mark.parametrize("form", ["file", "empty-dir", "nonempty-dir", "symlink"])
def test_the_port_refuses_each_pre_existing_destination_form(env, form, tmp_path):
    move = moves_ready(env)
    dest, src = move.desired["destination"], move.desired["source"]
    os.makedirs(os.path.dirname(dest))
    if form == "file":
        Path(dest).write_text("squatter")
    elif form == "symlink":
        os.symlink(tmp_path, dest)
    else:
        os.mkdir(dest)
        if form == "nonempty-dir":
            Path(dest, "junk").write_text("j")
    with pytest.raises(P.DestinationExists):
        env.port.quarantine(src, dest)
    assert os.path.exists(src)


# --- inode identity across the rename ------------------------------------------------------------------


def test_an_inode_identity_mismatch_after_the_rename_halts_and_no_receipt_is_written(env):
    def swapping(src_fd, src_name, dst_fd, dst_name):
        P._default_rename(src_fd, src_name, dst_fd, dst_name)
        data = Path(f"/proc/self/fd/{dst_fd}", dst_name).read_bytes()  # the moved file, read by the test
        fd = os.open("swap.tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dst_fd)
        os.write(fd, data)  # same bytes, created while the original lives: a DIFFERENT inode
        os.close(fd)
        os.replace("swap.tmp", dst_name, src_dir_fd=dst_fd, dst_dir_fd=dst_fd)

    env.port._rename_prim = swapping
    ops = env.plan()
    idx = next(i for i, o in enumerate(ops) if o.kind == "harness.decommission-move" and "x@" in o.target)
    env.run_all(ops[:idx])
    with pytest.raises(EscalatingHalt, match=r"\[drift\].*inode identity"):
        env.handler.execute(ops[idx])
    assert not os.path.exists(RC.receipt_path(env.root))
    assert env.read_manifest()["status"] == "staged"


def test_the_one_rename_primitive_is_the_injected_default(port):
    assert port._rename_prim is P._default_rename
