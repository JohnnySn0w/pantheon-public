#!/usr/bin/env python3
"""Tests for tools/oom/pantheon-shell-box.sh (T-5222).

The wrapper is a thin shell script, so these run it for real. The boxed cases need a
reachable systemd user manager and are skipped without one (CI); the fail-open and
contract cases run everywhere.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import shutil
import unittest
from pathlib import Path

WRAPPER = Path(__file__).resolve().parent / "pantheon-shell-box.sh"

from test_heavy_build_guard import ENVELOPE_VARIANTS, harness_envelope  # noqa: E402


def _user_manager() -> bool:
    rt = os.environ.get("XDG_RUNTIME_DIR")
    return bool(rt) and Path(rt, "systemd", "private").is_socket()


def run(*args: str, env: dict | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([str(WRAPPER), *args], capture_output=True, text=True, timeout=60,
                          env={**os.environ, **(env or {})}, input=stdin)


class ContractTests(unittest.TestCase):
    """claude.exe passes the whole joined command as ONE argument (function lce)."""

    def test_single_argument_runs_as_a_shell_command_string(self):
        r = run("echo 'a b' && printf '%s\\n' \"$((2+3))\"; exit 7")
        self.assertEqual(r.returncode, 7)
        self.assertEqual(r.stdout, "a b\n5\n")

    def test_several_arguments_run_as_argv(self):
        r = run("printf", "%s|", "x y", "z")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "x y|z|")

    def test_stdin_and_stderr_pass_through(self):
        r = run("cat; echo err >&2", stdin="hello\n")
        self.assertEqual(r.stdout, "hello\n")
        self.assertEqual(r.stderr, "err\n")

    def test_no_command_is_a_usage_error(self):
        self.assertEqual(run().returncode, 2)

    def test_heavy_build_is_refused(self):
        r = run("cargo test --workspace")
        self.assertEqual(r.returncode, 64)
        self.assertIn("prohibited in seat panes", r.stderr)

    def test_parallel_pytest_is_refused(self):
        self.assertEqual(run("python3 -m pytest -n 4").returncode, 64)

    def test_interpreter_payload_arguments_are_not_reparsed_as_options(self):
        python = run("python3 -c 'import sys; print(sys.argv)' -m pytest -n 4")
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(python.stdout.strip(), "['-c', '-m', 'pytest', '-n', '4']")

        shell = run("bash /dev/null -c 'cargo test --workspace'")
        self.assertEqual(shell.returncode, 0, shell.stderr)

    def test_serial_pytest_gets_high_oom_preference_even_unboxed(self):
        r = run("python3 -m pytest --version >/dev/null; cat /proc/self/oom_score_adj",
                env={"PANTHEON_SHELL_BOX": "off"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "500")

    def test_the_session_shield_is_not_inherited(self):
        """The wrapper writes 0 to its own oom_score_adj. The kernel lets an unprivileged
        process move its adj anywhere at or above its oom_score_adj_min, which /proc does
        not expose: 0 normally, but a runner whose floor was set by a privileged writer
        (e.g. a unit with OOMScoreAdjust=200) cannot go below it (T-6198). So assert the
        contract that holds for every runner: the child is never shielded (adj >= 0) and
        the wrapper never raises it above what it would otherwise inherit."""
        own = int(Path("/proc/self/oom_score_adj").read_text(encoding="utf-8").strip())
        r = run("cat /proc/self/oom_score_adj")
        child = int(r.stdout.strip())
        self.assertGreaterEqual(child, 0, "the session shield leaked into the command")
        self.assertLessEqual(child, max(0, own))


def _own_cgroup() -> str:
    return Path("/proc/self/cgroup").read_text(encoding="utf-8").strip()


class HarnessEnvelopeTests(unittest.TestCase):
    """The Claude Code harness shape (production main path), driven end to end.

    The harness passes ONE argument: a snapshot-source/unalias prelude, then
    `eval '<user command>' < /dev/null`, then `pwd -P >| <cwd file>`. The user
    command is only visible inside the eval operand (T-6417 Fable review).
    """

    def envelope(self, user_command: str, cwd_file: str, **variant) -> str:
        # The live string shapes (both preludes, both quote escapings, both tails),
        # built by the helper that is pinned to captured /proc cmdlines.
        return harness_envelope(user_command, cwd_file=cwd_file, **variant)

    def run_envelope(self, user_command: str, variant: dict | None = None,
                     **env: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as d:
            return run(self.envelope(user_command, f"{d}/claude-cwd", **(variant or {})),
                       env={"PANTHEON_SHELL_BOX": "off", **env})

    def test_prohibited_commands_are_refused_inside_the_envelope(self):
        for variant in ENVELOPE_VARIANTS:
            for command in ("pytest -n 4 --version", "python3 -m pytest -n auto --version",
                            "cargo test --workspace", "echo \"it's\"; cargo build"):
                r = self.run_envelope(command, variant)
                self.assertEqual(r.returncode, 64, (variant, command, r.stderr))
                self.assertIn("prohibited in seat panes", r.stderr)

    def test_commit_heredoc_form_with_quoted_heavy_text_runs(self):
        command = ("echo \"$(cat <<'EOF'\nT-6417: refuse \"x; pytest -n 4\" in panes\nEOF\n)\" | wc -l")
        for variant in ENVELOPE_VARIANTS:
            r = self.run_envelope(command, variant)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "1"), (variant, r.stderr))

    def test_allowed_commands_run_normally_and_unshielded(self):
        r = self.run_envelope("echo \"it's fine\"; cat /proc/self/oom_score_adj")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split("\n")[0], "it's fine")
        self.assertEqual(r.stdout.split("\n")[1], "0")

    def test_allowed_pytest_in_the_envelope_gets_the_high_oom_preference(self):
        r = self.run_envelope("python3 -m pytest --version >/dev/null; cat /proc/self/oom_score_adj")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "500")

    def test_package_scoped_cargo_runs_with_the_high_oom_preference(self):
        # A stub `cargo` first on PATH prints its own oom_score_adj; real cargo is never run.
        with tempfile.TemporaryDirectory() as d:
            stub = Path(d, "cargo")
            stub.write_text("#!/bin/sh\ncat /proc/self/oom_score_adj\n", encoding="utf-8")
            stub.chmod(0o755)
            env = {"PATH": f"{d}:{os.environ['PATH']}"}
            probe = "cargo test -p stand-in"
            for variant in ENVELOPE_VARIANTS:
                r = self.run_envelope(probe, variant, **env)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, "500"), (variant, r.stderr))
            r = run(probe, env={"PANTHEON_SHELL_BOX": "off", **env})
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "500"), r.stderr)

    def test_workspace_wide_cargo_and_wide_pytest_are_refused_in_both_shapes(self):
        for command in ("cargo test --workspace", "pytest -n 3 --version"):
            self.assertEqual(run(command, env={"PANTHEON_SHELL_BOX": "off"}).returncode, 64, command)
            self.assertEqual(self.run_envelope(command).returncode, 64, command)

    def test_serial_pytest_and_heredoc_text_are_not_false_positives(self):
        r = self.run_envelope("python3 -m pytest -n0 --version >/dev/null && echo ran")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ran"), r.stderr)
        r = self.run_envelope("cat <<'EOF' > /dev/null\nnote; cargo test\nEOF\necho ran")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ran"), r.stderr)


class HeavyOomAdjClampTests(unittest.TestCase):
    def adj(self, value: str) -> str:
        r = run("python3 -m pytest --version >/dev/null; cat /proc/self/oom_score_adj",
                env={"PANTHEON_SHELL_BOX": "off", "PANTHEON_SHELL_BOX_HEAVY_OOM_SCORE_ADJ": value})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_value_is_clamped_to_0_1000(self):
        self.assertEqual(self.adj("700"), "700")
        self.assertEqual(self.adj("0900"), "900")  # not octal
        self.assertEqual(self.adj("5000"), "1000")
        self.assertEqual(self.adj("99999999999999999999"), "1000")
        self.assertEqual(self.adj("-300"), "0")

    def test_non_numeric_falls_back_to_the_default(self):
        for value in ("abc", "50x", "", "1e3", "$(id)", "5 0"):
            self.assertEqual(self.adj(value), "500", value)


class GuardFailureIsFailOpenTests(unittest.TestCase):
    """A crashing or hanging guard must neither block the command nor leak output."""

    def wrapper_with_guard(self, d: str, guard_source: str) -> str:
        shutil.copy(WRAPPER, Path(d, "pantheon-shell-box.sh"))
        Path(d, "heavy_build_guard.py").write_text(guard_source, encoding="utf-8")
        return str(Path(d, "pantheon-shell-box.sh"))

    def test_a_crashing_guard_is_silent_and_the_command_runs(self):
        with tempfile.TemporaryDirectory() as d:
            wrapper = self.wrapper_with_guard(d, "raise RuntimeError('boom')\n")
            r = subprocess.run([wrapper, "echo ran"], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "PANTHEON_SHELL_BOX": "off"})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "ran\n", ""))

    def test_a_hanging_guard_is_cut_off_and_the_command_runs(self):
        with tempfile.TemporaryDirectory() as d:
            wrapper = self.wrapper_with_guard(d, "import time\ntime.sleep(60)\n")
            r = subprocess.run([wrapper, "echo ran"], capture_output=True, text=True, timeout=30,
                               env={**os.environ, "PANTHEON_SHELL_BOX": "off"})
        self.assertEqual((r.returncode, r.stdout), (0, "ran\n"))


class FailOpenTests(unittest.TestCase):
    """Unboxed means no NEW scope: the child stays in the test process's own cgroup. Not
    "no run-*.scope at all", which fails when the suite itself runs from a seat shell the
    wrapper already boxed (T-5802)."""

    def test_no_user_manager_runs_the_command_unboxed(self):
        r = run("cat /proc/self/cgroup; exit 3", env={"XDG_RUNTIME_DIR": "/nonexistent"})
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout.strip(), _own_cgroup())

    def test_kill_switch_runs_unboxed(self):
        r = run("cat /proc/self/cgroup", env={"PANTHEON_SHELL_BOX": "off"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), _own_cgroup())


class ScopeStartFailureTests(unittest.TestCase):
    """orchestrator review: a user manager that LOOKS reachable but cannot start the scope must not
    break the command. A stub systemd-run and a fake manager socket make this run anywhere."""

    def setUp(self):
        import socket
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "rt" / "systemd").mkdir(parents=True)
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(str(root / "rt" / "systemd" / "private"))
        self.addCleanup(self.sock.close)
        (root / "bin").mkdir()
        (root / "home").mkdir()
        self.root = root

    def _stub(self, body: str) -> dict:
        stub = self.root / "bin" / "systemd-run"
        stub.write_text("#!/bin/bash\n" + body + "\n")
        stub.chmod(0o755)
        return {"XDG_RUNTIME_DIR": str(self.root / "rt"), "HOME": str(self.root / "home"),
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"}

    def test_a_failed_scope_start_runs_the_command_unboxed_and_logs_it(self):
        env = self._stub('echo "Failed to start transient scope unit" >&2; exit 1')
        r = run("echo ran; exit 4", env=env)
        self.assertEqual(r.returncode, 4)
        self.assertEqual(r.stdout, "ran\n")
        self.assertIn("scope start failed (systemd-run rc 1)", r.stderr)
        log = (self.root / "home" / ".local/state/pantheon/shell-box-fallback.log").read_text()
        self.assertIn("UNBOXED", log)
        self.assertEqual(list((self.root / "rt").glob("pantheon-shell-box.*")), [])

    def test_a_command_that_fails_inside_the_scope_is_not_rerun(self):
        # The stub runs the command the way systemd-run does (exec after "scope start").
        env = self._stub('while [ "$1" != -- ]; do shift; done; shift; exec "$@"')
        counter = self.root / "count"
        r = run(f"echo x >> {counter}; exit 1", env=env)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(counter.read_text(), "x\n")  # ran exactly once
        self.assertNotIn("UNBOXED", r.stderr)


@unittest.skipUnless(_user_manager(), "needs a reachable systemd user manager")
class BoxedTests(unittest.TestCase):
    def test_the_command_runs_in_its_own_transient_scope(self):
        r = run("grep -o 'run-[^/]*\\.scope' /proc/self/cgroup")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^run-.*\.scope$")

    def test_a_runaway_is_killed_inside_its_scope_and_the_caller_survives(self):
        # 300 MB against a 64M cap with no swap: the kernel kills it inside the scope.
        r = run("python3 -c 'b=bytearray(300*1024*1024); print(len(b))'",
                env={"PANTHEON_SHELL_BOX_MEMORY_MAX": "64M", "PANTHEON_SHELL_BOX_SWAP_MAX": "0"})
        # SIGKILL: -9 when the killed process is the one we waited on (bash -c execs a lone
        # command), 137 when a shell above it reports it (the Claude Code case).
        self.assertIn(r.returncode, (-9, 137), (r.stdout, r.stderr))
        self.assertNotIn(str(300 * 1024 * 1024), r.stdout)
        self.assertEqual(run("echo alive").stdout, "alive\n")

    def test_the_memory_cap_is_applied(self):
        r = run("cat /sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/memory.max",
                env={"PANTHEON_SHELL_BOX_MEMORY_MAX": "96M"})
        self.assertEqual(r.stdout.strip(), str(96 * 1024 * 1024))


if __name__ == "__main__":
    unittest.main()
