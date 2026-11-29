import json
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tools" / "exact_tree_unittest_runner.py"


def _runner_module():
    spec = importlib.util.spec_from_file_location("exact_tree_unittest_runner", RUNNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "seed").write_text("one\n")
    subprocess.run(["git", "-C", str(repo), "add", "seed"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    return repo, head, tree


def _fake_python(tmp_path: Path, rc: int) -> Path:
    fake = tmp_path / "python"
    fake.write_text(
        "#!/bin/sh\n"
        "echo 'Ran 12 tests in 1.250s'\n"
        "echo 'FAILED (failures=2, errors=1, skipped=3, expected failures=1)'\n"
        f"exit {rc}\n"
    )
    fake.chmod(0o755)
    return fake


def _run(repo: Path, head: str, tree: str, python: Path, tmp_path: Path, *extra: str):
    log = tmp_path / "run.log"
    receipt = tmp_path / "receipt.json"
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--repo", str(repo), "--base", head,
         "--head", head, "--tree", tree, "--pinned-sha", head,
         "--python", str(python), "--log", str(log), "--receipt", str(receipt), *extra],
        text=True, capture_output=True,
    )
    return proc, log, receipt


def test_failed_unittest_rc_survives_output_capture_and_receipt(tmp_path):
    repo, head, tree = _repo(tmp_path)
    proc, log, receipt = _run(repo, head, tree, _fake_python(tmp_path, 1), tmp_path)
    assert proc.returncode == 1
    assert "FAILED (failures=2" in log.read_text()
    data = json.loads(receipt.read_text())
    assert data["verdict"] == "RED"
    assert data["unittest_rc"] == 1
    assert data["counts"] == {"run": 12, "failures": 2, "errors": 1,
                               "skipped": 3, "expected_failures": 1,
                               "unexpected_successes": 0}
    assert data["head"] == head and data["tree"] == tree
    assert data["command"][-5:] == ["-m", "unittest", "discover", "-v", "tools"]


def test_missing_pinned_object_refuses_before_python_runs(tmp_path):
    repo, head, tree = _repo(tmp_path)
    marker = tmp_path / "ran"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\n")
    fake.chmod(0o755)
    missing = "f" * 40
    proc, _, receipt = _run(repo, head, tree, fake, tmp_path,
                            "--pinned-sha", missing)
    assert proc.returncode == 64
    assert not marker.exists()
    assert not receipt.exists()
    assert missing in proc.stderr


def test_dirty_or_wrong_tree_refuses_before_python_runs(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = _fake_python(tmp_path, 0)
    (repo / "seed").write_text("dirty\n")
    proc, _, receipt = _run(repo, head, tree, fake, tmp_path)
    assert proc.returncode == 64
    assert not receipt.exists()
    assert "clean" in proc.stderr.lower()


def test_output_paths_inside_checkout_or_symlinked_into_it_are_refused(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = _fake_python(tmp_path, 0)
    receipt = tmp_path / "receipt.json"
    inside = repo / "tracked.log"
    inside.write_text("preserve\n")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.log"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "tracked"], check=True)
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    receipt.write_text('{"verdict":"GREEN"}\n')
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--repo", str(repo), "--base", head,
         "--head", head, "--tree", tree, "--pinned-sha", head,
         "--python", str(fake), "--log", str(inside), "--receipt", str(receipt)],
        text=True, capture_output=True,
    )
    assert proc.returncode == 64
    assert inside.read_text() == "preserve\n"
    assert not receipt.exists()
    alias = tmp_path / "alias.log"
    alias.symlink_to(inside)
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--repo", str(repo), "--base", head,
         "--head", head, "--tree", tree, "--pinned-sha", head,
         "--python", str(fake), "--log", str(alias), "--receipt", str(receipt)],
        text=True, capture_output=True,
    )
    assert proc.returncode == 64
    assert inside.read_text() == "preserve\n"


def test_symbolic_identity_and_zero_test_false_green_are_refused(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = tmp_path / "python"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    symbolic, _, symbolic_receipt = _run(repo, "HEAD", tree, fake, tmp_path)
    assert symbolic.returncode == 64
    assert not symbolic_receipt.exists()
    proc, _, receipt = _run(repo, head, tree, fake, tmp_path)
    assert proc.returncode != 0
    data = json.loads(receipt.read_text())
    assert data["unittest_rc"] == 0
    assert data["verdict"] == "INVALID"
    assert data["counts"]["run"] == 0


def test_refused_attempt_invalidates_preexisting_green_receipt(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = _fake_python(tmp_path, 0)
    receipt = tmp_path / "receipt.json"
    receipt.write_text('{"verdict":"GREEN"}\n')
    proc, _, got_receipt = _run(repo, head, tree, fake, tmp_path,
                                "--pinned-sha", "f" * 40)
    assert proc.returncode == 64
    assert got_receipt == receipt
    assert not receipt.exists()


def test_symbolic_identity_refusal_invalidates_preexisting_green_receipt(tmp_path):
    repo, _, tree = _repo(tmp_path)
    fake = _fake_python(tmp_path, 0)
    receipt = tmp_path / "receipt.json"
    receipt.write_text('{"verdict":"GREEN"}\n')
    proc, _, got_receipt = _run(repo, "HEAD", tree, fake, tmp_path)
    assert proc.returncode == 64
    assert got_receipt == receipt
    assert not receipt.exists()


def test_receipt_write_does_not_follow_predictable_temp_symlink(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = tmp_path / "python"
    fake.write_text("#!/bin/sh\necho 'Ran 1 test in 0.010s'\necho OK\n")
    fake.chmod(0o755)
    target = tmp_path / "target"
    target.write_text("preserve\n")
    (tmp_path / "receipt.json.tmp").symlink_to(target)
    proc, _, receipt = _run(repo, head, tree, fake, tmp_path)
    assert proc.returncode == 0
    assert json.loads(receipt.read_text())["verdict"] == "GREEN"
    assert target.read_text() == "preserve\n"


def test_ok_before_final_summary_is_not_green(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = tmp_path / "python"
    fake.write_text("#!/bin/sh\necho OK\necho 'Ran 1 test in 0.010s'\n")
    fake.chmod(0o755)
    proc, _, receipt = _run(repo, head, tree, fake, tmp_path)
    assert proc.returncode == 65
    assert json.loads(receipt.read_text())["verdict"] == "INVALID"


def test_unexpected_success_is_counted_and_not_green(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = tmp_path / "python"
    fake.write_text(
        "#!/bin/sh\necho 'Ran 1 test in 0.010s'\n"
        "echo 'OK (unexpected successes=1)'\n"
    )
    fake.chmod(0o755)
    proc, _, receipt = _run(repo, head, tree, fake, tmp_path)
    assert proc.returncode == 65
    data = json.loads(receipt.read_text())
    assert data["counts"]["unexpected_successes"] == 1
    assert data["verdict"] == "INVALID"


def test_existing_hardlink_log_is_refused_without_mutating_inode(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = _fake_python(tmp_path, 0)
    victim = tmp_path / "victim"
    victim.write_text("preserve\n")
    log = tmp_path / "run.log"
    os.link(victim, log)
    receipt = tmp_path / "receipt.json"
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--repo", str(repo), "--base", head,
         "--head", head, "--tree", tree, "--pinned-sha", head,
         "--python", str(fake), "--log", str(log), "--receipt", str(receipt)],
        text=True, capture_output=True,
    )
    assert proc.returncode == 64
    assert victim.read_text() == "preserve\n"
    assert not receipt.exists()


def test_existing_symlink_log_is_refused_without_mutating_target(tmp_path):
    repo, head, tree = _repo(tmp_path)
    fake = _fake_python(tmp_path, 0)
    victim = tmp_path / "victim"
    victim.write_text("preserve\n")
    log = tmp_path / "run.log"
    log.symlink_to(victim)
    receipt = tmp_path / "receipt.json"
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--repo", str(repo), "--base", head,
         "--head", head, "--tree", tree, "--pinned-sha", head,
         "--python", str(fake), "--log", str(log), "--receipt", str(receipt)],
        text=True, capture_output=True,
    )
    assert proc.returncode == 64
    assert victim.read_text() == "preserve\n"
    assert not receipt.exists()


def test_parent_path_substitution_cannot_redirect_log_or_emit_green(tmp_path):
    repo, head, tree = _repo(tmp_path)
    safe = tmp_path / "safe"
    victim = tmp_path / "victim"
    safe.mkdir()
    victim.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(safe, target_is_directory=True)
    marker = tmp_path / "started"
    release = tmp_path / "release"
    fake = tmp_path / "python"
    fake.write_text(
        "#!/bin/sh\n"
        f"touch {marker}\n"
        f"while test ! -e {release}; do sleep 0.02; done\n"
        "echo 'Ran 1 test in 0.010s'\n"
        "echo OK\n"
    )
    fake.chmod(0o755)
    receipt = tmp_path / "receipt.json"
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), "--repo", str(repo), "--base", head,
         "--head", head, "--tree", tree, "--pinned-sha", head,
         "--python", str(fake), "--log", str(alias / "run.log"),
         "--receipt", str(receipt)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()
    alias.unlink()
    alias.symlink_to(victim, target_is_directory=True)
    release.touch()
    stdout, stderr = proc.communicate(timeout=5)
    assert proc.returncode != 0, (stdout, stderr)
    assert not (victim / "run.log").exists()
    assert "Ran 1 test" in (safe / "run.log").read_text()
    assert json.loads(receipt.read_text())["verdict"] != "GREEN"


def test_receipt_publish_fsyncs_directory_and_blocks_termination(tmp_path):
    runner = _runner_module()
    repo, _, _ = _repo(tmp_path)
    binding = runner.open_output_binding(repo, tmp_path / "receipt.json", "receipt")
    fsync_calls = []
    mask_calls = []
    original_fsync = runner.os.fsync
    original_mask = runner.signal.pthread_sigmask
    runner.os.fsync = lambda fd: fsync_calls.append(fd)

    def fake_mask(how, mask):
        mask_calls.append((how, set(mask)))
        return set()

    runner.signal.pthread_sigmask = fake_mask
    try:
        runner.write_receipt(binding, {"verdict": "GREEN"})
    finally:
        runner.os.fsync = original_fsync
        runner.signal.pthread_sigmask = original_mask
        binding.close()
    assert len(fsync_calls) == 2
    assert fsync_calls[-1] == binding.dir_fd
    assert mask_calls[0] == (
        runner.signal.SIG_BLOCK, {runner.signal.SIGTERM, runner.signal.SIGINT}
    )
    assert mask_calls[-1][0] == runner.signal.SIG_SETMASK
    assert json.loads((tmp_path / "receipt.json").read_text())["verdict"] == "GREEN"
    assert not list(tmp_path.glob(".receipt.json.*"))


def test_receipt_parent_substitution_during_publish_cannot_return_green(tmp_path):
    runner = _runner_module()
    repo, head, tree = _repo(tmp_path)
    safe = tmp_path / "safe"
    victim = tmp_path / "victim"
    safe.mkdir()
    victim.mkdir()
    alias = tmp_path / "receipt-parent"
    alias.symlink_to(safe, target_is_directory=True)
    fake = tmp_path / "python"
    fake.write_text(
        "#!/bin/sh\n"
        "echo 'Ran 1 test in 0.010s'\n"
        "echo OK\n"
    )
    fake.chmod(0o755)
    original_replace = runner.os.replace

    def substitute_parent(src, dst, **kwargs):
        original_replace(src, dst, **kwargs)
        alias.unlink()
        alias.symlink_to(victim, target_is_directory=True)

    runner.os.replace = substitute_parent
    try:
        rc = runner.main([
            "--repo", str(repo), "--base", head, "--head", head,
            "--tree", tree, "--pinned-sha", head, "--python", str(fake),
            "--log", str(tmp_path / "run.log"),
            "--receipt", str(alias / "receipt.json"),
        ])
    finally:
        runner.os.replace = original_replace
    assert rc == runner.INVALID_RESULT
    assert not (alias / "receipt.json").exists()
    assert not (safe / "receipt.json").exists()
    assert not (victim / "receipt.json").exists()
