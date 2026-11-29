"""T-5804: exact tmux targets. Pure unit tests; no tmux is touched."""

from __future__ import annotations

import ast
import io
import shutil
import subprocess
import uuid
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from tools import tmux_target as tt
from tools.germinate.components import harness_manager_supervisor as hms

TOOLS = Path(__file__).resolve().parent


class SessionTargetTests(unittest.TestCase):
    def test_session_target_prefixes_equals(self):
        self.assertEqual(tt.session_target("X"), "=X")

    def test_session_target_idempotent(self):
        self.assertEqual(tt.session_target("=X"), "=X")

    def test_session_target_refuses_empty(self):
        for bad in ("", "="):
            with self.assertRaises(ValueError):
                tt.session_target(bad)

    def test_session_target_refuses_ids(self):
        for bad in ("$3", "%5", "@2"):
            with self.assertRaises(ValueError):
                tt.session_target(bad)

    def test_live_x_fallback_is_not_session_x(self):
        # The T-5804 hazard, via the model of tmux's own resolution rule.
        sessions = {"X-fallback"}
        self.assertEqual(hms.tmux_resolve("X", sessions), "X-fallback")  # the bug
        self.assertIsNone(hms.tmux_resolve(tt.session_target("X"), sessions))
        self.assertEqual(hms.tmux_resolve(tt.session_target("X-fallback"), sessions), "X-fallback")


class PaneTargetTests(unittest.TestCase):
    def test_session_window_index(self):
        self.assertEqual(tt.pane_target("S:0"), "=S:0")

    def test_named_window(self):
        self.assertEqual(tt.pane_target("S:harness"), "=S:harness")

    def test_session_window_pane(self):
        self.assertEqual(tt.pane_target("S:0.0"), "=S:0.0")

    def test_bare_session_gets_trailing_colon(self):
        self.assertEqual(tt.pane_target("S"), "=S:")

    def test_ids_pass_through(self):
        for ident in ("%5", "$3", "@2"):
            self.assertEqual(tt.pane_target(ident), ident)

    def test_existing_equals_pane_passes_through(self):
        for t in ("=S:", "=S:0.0"):
            self.assertEqual(tt.pane_target(t), t)

    def test_exact_bare_session_gets_a_pane_separator(self):
        self.assertEqual(tt.pane_target("=S"), "=S:")

    def test_empty_refused(self):
        with self.assertRaises(ValueError):
            tt.pane_target("")


class ExactArgsTests(unittest.TestCase):
    def test_session_class(self):
        self.assertEqual(tt.exact_args(["has-session", "-t", "X"]), (["has-session", "-t", "=X"], None))
        self.assertEqual(tt.exact_args(["kill-session", "-t", "X"])[0], ["kill-session", "-t", "=X"])

    def test_pane_class(self):
        self.assertEqual(tt.exact_args(["display-message", "-p", "-t", "X", "#{pane_id}"])[0],
                         ["display-message", "-p", "-t", "=X:", "#{pane_id}"])
        self.assertEqual(tt.exact_args(["send-keys", "-t", "X:0.0", "Enter"])[0],
                         ["send-keys", "-t", "=X:0.0", "Enter"])
        self.assertEqual(tt.exact_args(["new-window", "-d", "-t", "X", "-n", "w"])[0],
                         ["new-window", "-d", "-t", "=X:", "-n", "w"])

    def test_id_target_untouched(self):
        self.assertEqual(tt.exact_args(["capture-pane", "-p", "-t", "%7"])[0], ["capture-pane", "-p", "-t", "%7"])

    def test_leading_global_flag_and_no_t(self):
        self.assertEqual(tt.exact_args(["-N", "list-sessions", "-F", "#{pid}"]),
                         (["-N", "list-sessions", "-F", "#{pid}"], None))
        self.assertEqual(tt.exact_args(["new-session", "-d", "-s", "X"])[0], ["new-session", "-d", "-s", "X"])

    def test_unknown_subcommand_unchanged_and_reported(self):
        args = ["frobnicate", "-t", "X"]
        self.assertEqual(tt.exact_args(args), (args, "frobnicate"))


def _run_tmux_subcommands() -> set[str]:
    """Every subcommand any non-test tools/**/*.py passes to ``_run_tmux``."""
    found: set[str] = set()
    for path in TOOLS.rglob("*.py"):
        if path.name.startswith("test_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            if name != "_run_tmux":
                continue
            words = [a.value for a in node.args
                     if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            sub = tt.subcommand_of(words)
            if sub is not None:
                found.add(sub)
            elif node.args and not isinstance(node.args[0], ast.Starred):
                found.add("<non-constant>")
    return found


class RunTmuxClosedTableTests(unittest.TestCase):
    def test_every_subcommand_passed_to_run_tmux_is_in_the_table(self):
        subs = _run_tmux_subcommands()
        self.assertGreaterEqual(len(subs), 5, "AST walk found too few call sites; walker broke")
        self.assertNotIn("<non-constant>", subs)
        missing = sorted(subs - set(tt.SUBCOMMAND_CLASS))
        self.assertEqual(missing, [], f"_run_tmux subcommands missing from tmux_target.SUBCOMMAND_CLASS: {missing}")

    def test_table_values_are_closed_vocabulary(self):
        self.assertLessEqual(set(tt.SUBCOMMAND_CLASS.values()), {tt.SESSION, tt.PANE, tt.NONE})


class RunTmuxIntegrationTests(unittest.TestCase):
    def _argv(self, *args):
        from tools import runtime_controller as rc
        with mock.patch.object(rc.subprocess, "run") as run:
            rc._run_tmux(*args)
        return run.call_args.args[0]

    def test_has_session_exact(self):
        self.assertEqual(self._argv("has-session", "-t", "X"), ["tmux", "has-session", "-t", "=X"])

    def test_pane_command_exact(self):
        self.assertEqual(self._argv("capture-pane", "-p", "-t", "X:0.0"),
                         ["tmux", "capture-pane", "-p", "-t", "=X:0.0"])

    def test_unknown_subcommand_unchanged_with_evidence_and_no_crash(self):
        from tools import runtime_controller as rc
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(rc.subprocess, "run") as run:
            rc._run_tmux("frobnicate", "-t", "X")
        self.assertEqual(run.call_args.args[0], ["tmux", "frobnicate", "-t", "X"])
        self.assertIn("frobnicate", err.getvalue())
        self.assertIn("T-5804", err.getvalue())


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmuxIsolatedSocketTests(unittest.TestCase):
    """The builders against a REAL tmux, on a private socket (never the default server)."""

    def test_live_x_fallback_is_not_session_x(self):
        sock = f"t5804-{uuid.uuid4().hex[:12]}"
        base = ["tmux", "-L", sock, "-f", "/dev/null"]
        try:
            subprocess.run([*base, "new-session", "-d", "-s", "X-fallback", "-x", "80", "-y", "24"],
                           check=True, capture_output=True, timeout=20)

            def rc(*args):
                argv, unknown = tt.exact_args(list(args))
                self.assertIsNone(unknown)
                return subprocess.run([*base, *argv], capture_output=True, timeout=20).returncode

            # The bug, for contrast: the bare name resolves to the fallback session.
            self.assertEqual(subprocess.run([*base, "has-session", "-t", "X"], capture_output=True,
                                            timeout=20).returncode, 0)
            self.assertNotEqual(rc("has-session", "-t", "X"), 0)
            self.assertNotEqual(rc("capture-pane", "-p", "-t", "X"), 0)
            # display-message exits 0 with EMPTY output for an unresolvable exact target
            # (tmux 3.4); the bare name would have answered with the fallback's pane id.
            argv, _ = tt.exact_args(["display-message", "-p", "-t", "X", "#{pane_id}"])
            self.assertEqual(subprocess.run([*base, *argv], capture_output=True, text=True,
                                            timeout=20).stdout.strip(), "")
            self.assertEqual(rc("has-session", "-t", "X-fallback"), 0)
            self.assertEqual(rc("display-message", "-p", "-t", "X-fallback", "#{pane_id}"), 0)
            self.assertEqual(rc("display-message", "-p", "-t", "X-fallback:0.0", "#{pane_id}"), 0)
            self.assertNotEqual(rc("kill-session", "-t", "X"), 0)
            self.assertEqual(rc("has-session", "-t", "X-fallback"), 0)  # still alive
        finally:
            subprocess.run([*base, "kill-server"], capture_output=True, timeout=20)



class CodexRecoveryInlineParityTests(unittest.TestCase):
    """T-5804 (Recovery D15 condition on deviation c): codex_recovery inlines the exact-target
    rule (stdlib-only root broker). Both copies must give identical output -- or both
    refuse -- over the same inputs, so a change to one fails CI."""

    INPUTS = ("S", "agent_sub2-main", "S:0", "S:harness", "S:0.0", "=S", "=S:0.0",
              "%5", "$3", "@2", "{last}", ":0", "", "=")

    def _result_of(self, fn, value):
        try:
            return ("ok", fn(value))
        except ValueError:
            return ("refused", None)

    def test_session_helpers_agree(self) -> None:
        from tools import codex_recovery
        for value in self.INPUTS:
            with self.subTest(value=value):
                self.assertEqual(self._result_of(codex_recovery._exact_session, value),
                                 self._result_of(tt.session_target, value))

    def test_pane_helpers_agree(self) -> None:
        from tools import codex_recovery
        for value in self.INPUTS:
            with self.subTest(value=value):
                self.assertEqual(self._result_of(codex_recovery._exact_pane, value),
                                 self._result_of(tt.pane_target, value))

if __name__ == "__main__":
    unittest.main()
