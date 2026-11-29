"""T-6949: mutating operator swaps run detached from their caller (systemd-run --user --wait)."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import proactive_swap_init as psi  # noqa: E402

FRESH = ["--persona", "recovery", "--source", "codex/interactive-chatgpt",
         "--destination", "claude/interactive-subscription", "--trigger", "operator"]


def _flag_value(cmd: list[str], flag: str, prefix: str) -> str:
    for i, item in enumerate(cmd):
        if item == flag and cmd[i + 1].startswith(prefix):
            return cmd[i + 1][len(prefix):]
    raise AssertionError(f"{flag} {prefix} not in {cmd}")


class NeedsDetach(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(psi.DETACHED_ENV, None)

    def test_fresh_swap_and_every_recovery_mode_detach(self):
        self.assertTrue(psi._needs_detach(FRESH))
        for mode in ("--recover-started-unverified", "--recover-compensation-failed",
                     "--recover-compensation-failed-target-live"):
            self.assertTrue(psi._needs_detach([mode, "--persona", "recovery"]), mode)

    def test_read_only_modes_stay_inline(self):
        self.assertFalse(psi._needs_detach(["--completion-gate", "--expect-correlation-id", "x"]))
        self.assertFalse(psi._needs_detach(["--completion", "--expect-correlation-id", "x"]))
        self.assertFalse(psi._needs_detach(["--help"]))

    def test_inside_the_unit_it_runs_inline(self):
        os.environ[psi.DETACHED_ENV] = "1"
        self.assertFalse(psi._needs_detach(FRESH))


class DetachCommand(unittest.TestCase):
    def test_shape(self):
        env = {"PANTHEON_PERSONA_STATE_DIR": "/s-secretish", "HOME": "/h", "PATH": "/p",
               "SOME_TOKEN": "must-not-pass", "XDG_RUNTIME_DIR": "/run/user/9", psi.DETACHED_ENV: "1"}
        cmd = psi._detach_command(FRESH, "u1", Path("/o"), Path("/e"), env)
        self.assertEqual(cmd[:6], ["systemd-run", "--user", "--collect", "--wait", "--quiet", "--unit"])
        self.assertNotIn("--pipe", cmd)      # piped stdio would die with the caller
        self.assertIn("StandardOutput=file:/o", cmd)
        self.assertIn("StandardError=file:/e", cmd)
        self.assertIn(f"--setenv={psi.DETACHED_ENV}", cmd)
        self.assertIn("--setenv=PANTHEON_PERSONA_STATE_DIR", cmd)
        self.assertIn("--setenv=PATH", cmd)
        self.assertFalse([c for c in cmd if "SOME_TOKEN" in c])
        # values never reach argv (world-readable cmdline, journal "Started" line)
        self.assertFalse([c for c in cmd if "/s-secretish" in c or c == "/p"])
        self.assertEqual(cmd[-len(FRESH):], FRESH)
        self.assertEqual(cmd[-len(FRESH) - 1], str(Path(psi.__file__).resolve()))


class RunDetached(unittest.TestCase):
    def test_marker_is_set_in_the_env_handed_to_systemd_run(self):
        seen = {}
        def fake(cmd, **kw):
            seen["env"] = kw["env"]
            return subprocess.CompletedProcess(cmd, 1, "", "x")
        psi.run_detached(FRESH, run=fake, stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(seen["env"][psi.DETACHED_ENV], "1")
        self.assertNotEqual(os.environ.get(psi.DETACHED_ENV), "1")   # caller env untouched

    def test_interrupt_keeps_the_receipt_files_and_says_the_swap_continues(self):
        seen = {}
        def fake(cmd, **kw):
            seen["out"] = Path(_flag_value(cmd, "-p", "StandardOutput=file:"))
            raise KeyboardInterrupt
        out, err = io.StringIO(), io.StringIO()
        rc = psi.run_detached(FRESH, run=fake, stdout=out, stderr=err)
        self.assertEqual(rc, 130)
        self.assertTrue(seen["out"].parent.exists())
        self.assertIn("swap continues", err.getvalue())
        import shutil
        shutil.rmtree(seen["out"].parent)

    def test_unusable_runtime_dir_fails_closed_as_json(self):
        with mock.patch.object(psi, "_user_bus_env", return_value={"XDG_RUNTIME_DIR": "/proc/1/nope"}):
            out = io.StringIO()
            rc = psi.run_detached(FRESH, run=lambda *a, **k: None, stdout=out, stderr=io.StringIO())
        self.assertEqual(rc, 1)
        self.assertIn("detach failed", out.getvalue())

    def _run(self, fake):
        out, err = io.StringIO(), io.StringIO()
        rc = psi.run_detached(FRESH, run=fake, stdout=out, stderr=err)
        return rc, out.getvalue(), err.getvalue()

    def test_relays_unit_output_and_exit_code(self):
        def fake(cmd, **kw):
            Path(_flag_value(cmd, "-p", "StandardOutput=file:")).write_text('{"ok": true}\n')
            Path(_flag_value(cmd, "-p", "StandardError=file:")).write_text("warn\n")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        rc, out, err = self._run(fake)
        self.assertEqual((rc, out, err), (0, '{"ok": true}\n', "warn\n"))

    def test_unit_failure_exit_code_passes_through(self):
        def fake(cmd, **kw):
            Path(_flag_value(cmd, "-p", "StandardOutput=file:")).write_text('{"ok": false}\n')
            return subprocess.CompletedProcess(cmd, 1, "", "")
        rc, out, _ = self._run(fake)
        self.assertEqual((rc, out), (1, '{"ok": false}\n'))

    def test_systemd_run_failure_fails_closed_never_inline(self):
        with mock.patch.object(psi, "main") as inline:
            rc, out, _ = self._run(lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 1, "", "Failed to connect to bus: No medium found"))
            inline.assert_not_called()
        self.assertEqual(rc, 1)
        self.assertIn("detach failed", out)
        self.assertIn("No medium found", out)

    def test_missing_systemd_run_fails_closed(self):
        def fake(cmd, **kw):
            raise FileNotFoundError("systemd-run")
        rc, out, _ = self._run(fake)
        self.assertEqual(rc, 1)
        self.assertIn("detach failed", out)

    def test_work_dir_is_removed(self):
        seen = {}
        def fake(cmd, **kw):
            seen["out"] = Path(_flag_value(cmd, "-p", "StandardOutput=file:"))
            seen["out"].write_text("x")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        self._run(fake)
        self.assertFalse(seen["out"].parent.exists())


class UserBusEnv(unittest.TestCase):
    def test_fills_xdg_runtime_dir_dropped_by_sudo(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(psi.Path, "is_dir", return_value=True):
            env = psi._user_bus_env()
        self.assertEqual(env["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")

    def test_keeps_an_existing_value_and_never_invents_a_missing_dir(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/x"}, clear=True):
            self.assertEqual(psi._user_bus_env()["XDG_RUNTIME_DIR"], "/x")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(psi.Path, "is_dir", return_value=False):
            self.assertNotIn("XDG_RUNTIME_DIR", psi._user_bus_env())

    def test_systemd_run_gets_the_filled_env(self):
        seen = {}
        def fake(cmd, **kw):
            seen["env"] = kw.get("env")
            return subprocess.CompletedProcess(cmd, 1, "", "no bus")
        with mock.patch.object(psi, "_user_bus_env", return_value={"XDG_RUNTIME_DIR": "/tmp", "A": "b"}):
            psi.run_detached(FRESH, run=fake, stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(seen["env"], {"XDG_RUNTIME_DIR": "/tmp", "A": "b", psi.DETACHED_ENV: "1"})


class Entry(unittest.TestCase):
    def test_entry_detaches_a_fresh_swap(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(psi.DETACHED_ENV, None)
            with mock.patch.object(psi, "run_detached", return_value=7) as det, \
                 mock.patch.object(psi, "main") as inline:
                self.assertEqual(psi._entry(FRESH), 7)
                det.assert_called_once_with(FRESH)
                inline.assert_not_called()

    def test_entry_inside_unit_runs_main_with_the_marker_removed(self):
        # Review finding (T-6949): a runtime launched from inside the unit inherits its env; a leaked
        # marker would make that seat's next self-swap run inline again.
        seen = {}
        def inline(argv):
            seen["marker"] = os.environ.get(psi.DETACHED_ENV)
            return 0
        with mock.patch.dict(os.environ, {psi.DETACHED_ENV: "1"}):
            with mock.patch.object(psi, "run_detached") as det, \
                 mock.patch.object(psi, "main", side_effect=inline):
                self.assertEqual(psi._entry(FRESH), 0)
                det.assert_not_called()
        self.assertIsNone(seen["marker"])

    def test_script_entrypoint_goes_through_entry(self):
        src = Path(psi.__file__).read_text(encoding="utf-8")
        self.assertIn('if __name__ == "__main__":\n    sys.exit(_entry())', src)


if __name__ == "__main__":
    unittest.main()
