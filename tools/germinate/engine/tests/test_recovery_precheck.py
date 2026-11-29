"""T-6466 Change B: the read-only recovery precheck (``tools.germinate.engine.recovery_precheck``).

Each test builds a simulated host under tmp_path with the REAL engine component files copied into a tmp checkout (nothing touches a
live host) and a residual run: R1 = a bootstrap halted before the marker (HALTED); the ACTIVE case = a configure killed mid-run
(the E5-shaped state; the real E5 kill points are driven through the precheck in the recovery tests).
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine import recovery_precheck as RP
from tools.germinate.engine.backend import SimulatedKill
from tools.germinate.engine.executor import Engine
from tools.germinate.engine.run_state import RunStore
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.registry.contract_digest import compute_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = (
    "germination-engine.yaml", "germination-engine.py", "germination-engine_handlers.py",
    "germination_engine_model.py", "germination_engine_marker.py", "germination_engine_observation.py",
    "germination_engine_operations.py", "germination-engine.invariants.yaml",
)
CID = "germination-engine"
OTHER = "comp-a"
BOOT_A = "00000000-0000-4000-8000-00000000000a"


def fixture_repo(tmp_path):
    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    _p, other = H.write_contract(repo, OTHER, ops={"install": [H.dir_op("op-1", "/srv/k", owner="sim")]})
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(comp / "germination-engine.yaml")), H.row(OTHER, other)])
    roles = {"role-a": {"account": "alice", "identity": {"uid": 1000}}}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": "inst-0"}, "roles": roles}), encoding="utf-8")
    return repo


def cold(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    eng.backend.simulate_boot(BOOT_A)
    return eng, repo


def _ops(plan):
    return plan.nodes[0].operations


def r1(tmp_path):
    """A bootstrap halted at the gates-tree op: HALTED, marker absent, the engine claim still held."""

    eng, repo = cold(tmp_path)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    gates = next(o for o in _ops(plan) if o.kind == "engine.gates-tree.ensure")
    eng.backend.faults.fail = {gates.operation_id}
    with pytest.raises(Exception, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    eng.backend.faults.fail = set()
    return eng, coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def active(tmp_path):
    """A configure killed after its first op's intent: an ACTIVE engine run holding the claim (a bootstrapped host)."""

    eng, repo = cold(tmp_path)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    plan = eng.plan("configure", "system", CID)
    eng.backend.faults.kill = (_ops(plan)[0].operation_id, "after-intent")
    with pytest.raises(SimulatedKill):
        eng.apply("configure", "system", CID, plan_digest=plan.digest)
    eng.backend.faults.kill = None
    return eng, coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def run(eng, run_id, capsys, *extra):
    code = RP.main(["--simulated-host-root", str(eng.backend.root), "--run", run_id, *extra])
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


def tree_fp(root):
    """Every path with mode, size, mtime_ns (and file sha): any write, chmod, create or unlink changes it."""

    out = {}
    for path in [Path(root), *sorted(Path(root).rglob("*"))]:
        st = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else None
        out[str(path)] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
    return out


def test_precheck_passes_when_idle_on_the_halted_bootstrap_residual(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    code, doc = run(eng, run_id, capsys)
    assert code == 0 and doc["ok"] is True and doc["state"] == "HALTED" and doc["component"] == CID and doc["run_id"] == run_id


def test_precheck_passes_when_idle_on_the_active_residual(tmp_path, capsys):
    eng, run_id = active(tmp_path)
    code, doc = run(eng, run_id, capsys)
    assert code == 0 and doc["ok"] is True and doc["state"] in {"ACTIVE", "PENDING"}


def test_precheck_refuses_a_foreign_claim(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    coordinator.bootstrap_component(eng.backend.gates_root, "sim", OTHER)
    coordinator.claim(eng.backend.gates_root, "sim", OTHER, run_id="1" * 26, scope="system", uid=os.getuid(), verb="install")
    code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["ok"] is False and doc["reason"] == "foreign-claim"


def test_precheck_refuses_when_the_run_does_not_hold_the_engine_claim(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    code, doc = run(eng, "1" * 26, capsys)  # the claim is held by another run id: foreign
    assert code == 1 and doc["reason"] == "foreign-claim"
    coordinator.release(eng.backend.gates_root, "sim", CID, expected_run_id=run_id)
    code, doc = run(eng, run_id, capsys)  # no claim at all: nothing to recover
    assert code == 1 and doc["reason"] == "not-the-engine-claim"


def test_precheck_refuses_a_held_lock(tmp_path, capsys, monkeypatch):
    eng, run_id = r1(tmp_path)
    monkeypatch.setattr(coordinator, "_RELEASE_LOCK_WAIT_S", 0.05)
    with coordinator.claim_lock(eng.backend.gates_root, "sim", CID):
        code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["reason"] == "held-lock"
    code, doc = run(eng, run_id, capsys)  # released: passes again
    assert code == 0


def test_precheck_refuses_a_lock_held_from_another_thread(tmp_path, capsys, monkeypatch):
    eng, run_id = r1(tmp_path)
    monkeypatch.setattr(coordinator, "_RELEASE_LOCK_WAIT_S", 0.05)
    held, release = threading.Event(), threading.Event()

    def holder():
        with coordinator.claim_lock(eng.backend.gates_root, "sim", CID):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(10)
        code, doc = run(eng, run_id, capsys)
    finally:
        release.set()
        thread.join(10)
    assert code == 1 and doc["reason"] == "held-lock"


def _claim_file(eng):
    leaf = eng.backend.gates_root / "sim" / CID
    [name] = os.listdir(leaf)  # the leaf holds exactly the one claim file while the run holds the claim
    return leaf / name


def test_precheck_fails_closed_on_a_malformed_claim(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    for body in (b"not json", b"null", b"[1]", b"\xff\xfe"):
        _claim_file(eng).write_bytes(body)
        code, doc = run(eng, run_id, capsys)
        assert code == 1 and doc["reason"] == "claim-unreadable", body


def test_precheck_fails_closed_on_an_unlistable_gates_root(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    gates = eng.backend.gates_root
    gates.rename(gates.with_name("gates-away"))
    code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["reason"] == "unlistable"
    gates.with_name("gates-away").rename(gates)
    (gates / "sim" / "stray-file").write_text("x", encoding="utf-8")  # a non-directory where a component leaf should be
    code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["reason"] == "unlistable"
    (gates / "sim" / "stray-file").unlink()
    gates.chmod(0)
    try:
        code, doc = run(eng, run_id, capsys)
    finally:
        gates.chmod(0o755)
    assert code == 1 and doc["reason"] == "unlistable"


def test_precheck_fails_closed_on_an_unreadable_run_record(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    store = RunStore(eng.backend.run_state_root("system"))
    tup = store.find(run_id)
    record = store.root / tup.relpath() / "record.json"
    good = record.read_bytes()
    record.write_bytes(b"{not json")
    code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["reason"] == "run-unreadable"
    record.write_bytes(good)
    record.chmod(0o644)  # a wrong mode is tampering
    code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["reason"] == "run-unreadable"
    record.chmod(0o600)
    code, doc = run(eng, run_id, capsys)
    assert code == 0
    code, doc = run(eng, "not-a-ulid", capsys)
    assert code == 1 and doc["reason"] in {"foreign-claim", "run-unreadable"}


def test_precheck_refuses_a_run_that_is_not_in_a_residual_state(tmp_path, capsys):
    eng, run_id = r1(tmp_path)
    store = RunStore(eng.backend.run_state_root("system"))
    with store.open(store.find(run_id)) as handle:
        record = handle.read_record()
        record["state"], record["halted"] = "SATISFIED", None
        handle._write(record)
    code, doc = run(eng, run_id, capsys)
    assert code == 1 and doc["reason"] == "run-not-residual"


def test_precheck_refuses_a_host_that_is_not_an_initialised_simulated_host(tmp_path, capsys):
    missing = tmp_path / "nowhere"
    assert RP.main(["--simulated-host-root", str(missing), "--run", "1" * 26]) == 1
    assert not missing.exists()  # a refusal never creates the root
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    assert RP.main(["--simulated-host-root", str(empty), "--run", "1" * 26]) == 1
    assert os.listdir(empty) == []  # and never initialises one
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["reason"] == "sim-root"


def test_precheck_writes_nothing(tmp_path, capsys):
    for build in (r1, active):
        eng, run_id = build(tmp_path / build.__name__)
        before = tree_fp(eng.backend.root)
        code, _doc = run(eng, run_id, capsys)
        assert code == 0
        assert tree_fp(eng.backend.root) == before
        code, _doc = run(eng, "1" * 26, capsys)  # a refusal writes nothing either
        assert code == 1 and tree_fp(eng.backend.root) == before


def test_precheck_runs_while_postboot_is_unmet(tmp_path, capsys, monkeypatch):
    eng, run_id = r1(tmp_path)
    assert not eng.backend.postboot_marker_path.exists()  # C3 is unmet: every engine verb refuses postboot-unmet
    monkeypatch.setattr(Engine, "require_postboot", lambda *a, **k: pytest.fail("the precheck must not consult C3"))
    code, doc = run(eng, run_id, capsys)
    assert code == 0 and doc["ok"] is True
    calls = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(ast.parse(Path(RP.__file__).read_text(encoding="utf-8"))) if isinstance(n, (ast.Attribute, ast.Name))}
    assert "require_postboot" not in calls


def test_the_module_form_runs_the_precheck_and_usage_errors_exit_two(tmp_path):
    eng, run_id = r1(tmp_path)
    cmd = [sys.executable, "-m", "tools.germinate.engine.recovery_precheck", "--simulated-host-root", str(eng.backend.root), "--run", run_id]
    done = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0 and json.loads(done.stdout)["ok"] is True
    done = subprocess.run(cmd[:-2], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 2


# --- --idle: the gate for the next operation once no run is in flight ---------------------------------------------


def idle(eng, capsys, *extra):
    code = RP.main(["--simulated-host-root", str(eng.backend.root), "--idle", *extra])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def bootstrapped(tmp_path):
    eng, _repo = cold(tmp_path)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    return eng


def test_idle_passes_on_a_clean_bootstrapped_host(tmp_path, capsys):
    eng = bootstrapped(tmp_path)
    code, doc = idle(eng, capsys)
    assert code == 0 and doc["ok"] is True and doc["mode"] == "idle" and CID in doc["leaves_checked"], doc


def test_idle_refuses_a_held_claim(tmp_path, capsys):
    eng, _run_id = r1(tmp_path)  # a halted bootstrap still holds the engine claim
    code, doc = idle(eng, capsys)
    assert code == 1 and doc["ok"] is False and doc["reason"] == "claim-held", doc
    eng2, _ = active(tmp_path / "second")
    code, doc = idle(eng2, capsys)
    assert code == 1 and doc["reason"] == "claim-held"


def test_idle_refuses_a_held_lock(tmp_path, capsys, monkeypatch):
    eng = bootstrapped(tmp_path)
    monkeypatch.setattr(coordinator, "_RELEASE_LOCK_WAIT_S", 0.05)
    with coordinator.claim_lock(eng.backend.gates_root, "sim", CID):
        code, doc = idle(eng, capsys)
    assert code == 1 and doc["reason"] == "held-lock", doc
    code, _doc = idle(eng, capsys)  # released: passes again
    assert code == 0


def test_idle_fails_closed_on_unreadable_state(tmp_path, capsys):
    eng, _run_id = r1(tmp_path)
    for body in (b"not json", b"null", b"[1]", b"\xff\xfe"):
        _claim_file(eng).write_bytes(body)
        code, doc = idle(eng, capsys)
        assert code == 1 and doc["reason"] == "claim-unreadable", body
    eng = bootstrapped(tmp_path / "second")
    gates = eng.backend.gates_root
    gates.rename(gates.with_name("gates-away"))
    code, doc = idle(eng, capsys)
    assert code == 1 and doc["reason"] == "unlistable"
    gates.with_name("gates-away").rename(gates)
    (gates / "sim" / "stray-file").write_text("x", encoding="utf-8")
    code, doc = idle(eng, capsys)
    assert code == 1 and doc["reason"] == "unlistable"
    (gates / "sim" / "stray-file").unlink()
    missing = tmp_path / "nowhere"
    assert RP.main(["--simulated-host-root", str(missing), "--idle"]) == 1
    assert not missing.exists()
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["reason"] == "sim-root"


def test_idle_usage_errors_on_both_flags_and_on_neither(tmp_path, capsys):
    eng = bootstrapped(tmp_path)
    root = str(eng.backend.root)
    for argv in (["--simulated-host-root", root, "--idle", "--run", "1" * 26], ["--simulated-host-root", root]):
        with pytest.raises(SystemExit) as info:
            RP.main(argv)
        assert info.value.code == 2, argv
    capsys.readouterr()
    cmd = [sys.executable, "-m", "tools.germinate.engine.recovery_precheck", "--simulated-host-root", root]
    for extra in (["--idle", "--run", "1" * 26], []):
        assert subprocess.run(cmd + extra, cwd=REPO_ROOT, capture_output=True, text=True, check=False).returncode == 2
    done = subprocess.run(cmd + ["--idle"], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0 and json.loads(done.stdout)["mode"] == "idle"


def test_idle_writes_nothing_and_does_not_consult_the_marker(tmp_path, capsys, monkeypatch):
    for build, want in ((bootstrapped, 0), (lambda p: r1(p)[0], 1)):
        eng = build(tmp_path / f"h{want}")
        before = tree_fp(eng.backend.root)
        with monkeypatch.context() as m:  # patched only around the idle call: building the host legitimately uses C3
            m.setattr(Engine, "require_postboot", lambda *a, **k: pytest.fail("idle must not consult C3"))
            code, _doc = idle(eng, capsys)
        assert code == want and tree_fp(eng.backend.root) == before
