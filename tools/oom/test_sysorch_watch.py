#!/usr/bin/env python3
"""Tests for tools/oom/sysorch_watch.py (T-6418, F-03): alert-only system-orchestrator watch.

Every systemctl / runuser / urllib call is a fake. No real network, no real systemctl.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sysorch_watch as w  # noqa: E402
from sysorch_restart import Seat  # noqa: E402

TOKEN = "123456:SECRET-TOKEN-VALUE"
RECOVERY = Seat("recovery", "agent-recovery", 1001, 1001, Path("/home/agent-recovery"))
HEIM = Seat("watchman", "codex-fallback", 1005, 1005, Path("/home/codex-fallback"))
INSTANCE = {
    "roles": {
        "head-system-orchestrator": {"persona": "recovery", "account": "agent-recovery"},
        "system-orchestrator-1": {"persona": "watchman", "account": "codex-fallback"},
        "head-engineering-orchestrator": {"persona": "orchestrator", "account": "claude"},
    },
    "harness_runtime": {"roles": {
        "head-system-orchestrator": {"tmux": {"session": "agent-telegram-bot-fallback"}},
        "system-orchestrator-1": {"tmux": {"session": "codex-fallback-main"}},
    }},
    "host_services": {"codex_telegram_bridge": {"operator_chat_id": 424242424}},
}


class Proc:
    def __init__(self, rc=0):
        self.returncode = rc
        self.stdout = ""
        self.stderr = ""


class Fake:
    """Fake subprocess.run: per-uid user@ state and per-account tmux state."""

    def __init__(self, user_up=True, tmux_up=True):
        self.user_up = user_up
        self.tmux_up = tmux_up
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0] == "systemctl":
            return Proc(0 if self.user_up else 3)
        if argv[0] == "runuser":
            return Proc(0 if self.tmux_up else 1)
        raise AssertionError(f"unexpected argv {argv}")


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.state = self.tmp / "sw" / "state.json"
        self.holds = self.tmp / "holds"
        self.holds.mkdir()
        self.token = self.tmp / "tg.env"
        self.token.write_text(f"OTHER=1\nTELEGRAM_BOT_TOKEN={TOKEN}\n")
        self.sent = []
        self.fake = Fake()
        self.seats = [RECOVERY]

    def tick(self, fake=None, seats=None, dry=False, token=None, held=None, send_ok=True):
        def sender(text):
            self.sent.append(text)
            return send_ok
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = w.run_once(
                instance=INSTANCE, seats=self.seats if seats is None else seats,
                run=fake or self.fake, hold_dir=self.holds, state_path=self.state,
                threshold=3, dry_run=dry, send=sender,
                held_probe=held or (lambda persona: False))
        self.out, self.err = out.getvalue(), err.getvalue()
        return rc

    def st(self):
        return json.loads(self.state.read_text())


class StateMachine(Case):
    def test_all_healthy_no_send(self):
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.st()["recovery"]["fails"], 0)

    def test_user_inactive_alerts_exactly_once_on_third(self):
        down = Fake(user_up=False)
        self.tick(down)
        self.tick(down)
        self.assertEqual(self.sent, [])
        self.tick(down)
        self.assertEqual(len(self.sent), 1)
        for _ in range(3):
            self.tick(down)
        self.assertEqual(len(self.sent), 1)

    def test_alert_text_is_plain_and_names_cause(self):
        down = Fake(user_up=False)
        for _ in range(3):
            self.tick(down)
        t = self.sent[0]
        self.assertIn("recovery", t.lower())
        self.assertIn("agent-recovery", t)
        self.assertIn("user@1001", t)
        self.assertIn("sysorch_restart owns restarts", t)

    def test_tmux_missing_counts_as_failure(self):
        down = Fake(user_up=True, tmux_up=False)
        for _ in range(3):
            self.tick(down)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("tmux", self.sent[0])

    def test_recovery_sends_one_notice_then_nothing(self):
        down = Fake(user_up=False)
        for _ in range(3):
            self.tick(down)
        self.tick(Fake())
        self.assertEqual(len(self.sent), 2)
        self.assertIn("recover", self.sent[1].lower())
        self.tick(Fake())
        self.assertEqual(len(self.sent), 2)

    def test_blip_that_heals_before_threshold_never_pages(self):
        self.tick(Fake(user_up=False))
        self.tick(Fake(user_up=False))
        self.tick(Fake())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.st()["recovery"]["fails"], 0)

    def test_held_never_alerts_and_resets_counter(self):
        down = Fake(user_up=False)
        self.tick(down)
        self.tick(down)
        (self.holds / "recovery").write_text("held")
        for _ in range(5):
            self.tick(down)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.st()["recovery"]["fails"], 0)

    def test_held_after_alert_clears_silently_and_can_alert_again(self):
        down = Fake(user_up=False)
        for _ in range(3):
            self.tick(down)
        (self.holds / "recovery").write_text("held")
        self.tick(down)
        self.assertEqual(len(self.sent), 1)  # no recovery notice for a deliberate hold
        (self.holds / "recovery").unlink()
        for _ in range(3):
            self.tick(down)
        self.assertEqual(len(self.sent), 2)

    def test_deep_sleep_probe_counts_as_held(self):
        down = Fake(user_up=False)
        for _ in range(5):
            self.tick(down, held=lambda persona: persona == "recovery")
        self.assertEqual(self.sent, [])
        self.assertEqual(down.calls, [])  # a held seat is not even probed

    def test_failed_alert_send_retries_next_tick(self):
        down = Fake(user_up=False)
        for _ in range(3):
            self.tick(down, send_ok=False)
        self.assertFalse(self.st()["recovery"]["alerted"])
        self.tick(down, send_ok=True)
        self.assertTrue(self.st()["recovery"]["alerted"])
        self.assertEqual(len(self.sent), 2)  # the failed attempt + the retry

    def test_seats_are_independent(self):
        down = Fake(user_up=False)
        self.seats = [RECOVERY, HEIM]
        for _ in range(3):
            self.tick(down)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual({k for k in self.st()}, {"recovery", "watchman"})


class Probes(Case):
    def test_tmux_argv_is_exact_target_run_as_account(self):
        self.tick()
        self.assertIn(
            ["runuser", "-u", "agent-recovery", "--", "tmux", "has-session", "-t",
             "=agent-telegram-bot-fallback"], self.fake.calls)
        self.assertIn(["systemctl", "is-active", "--quiet", "user@1001.service"], self.fake.calls)

    def test_session_comes_from_the_seats_own_role(self):
        self.seats = [HEIM]
        self.tick()
        self.assertIn("=codex-fallback-main", self.fake.calls[-1])

    def test_role_without_session_skips_tmux_with_log(self):
        inst = json.loads(json.dumps(INSTANCE))
        inst["harness_runtime"]["roles"]["head-system-orchestrator"] = {}
        fake = Fake()
        with redirect_stderr(io.StringIO()) as err:
            res = w.check_seat(RECOVERY, inst, fake, self.holds, lambda p: False)
        self.assertEqual(res[0], w.OK)
        self.assertFalse(any(c[0] == "runuser" for c in fake.calls))
        self.assertIn("no tmux session", err.getvalue())

    def test_exec_error_is_a_failure_not_a_crash(self):
        def boom(argv, **kw):
            raise FileNotFoundError("systemctl")
        self.assertEqual(w.check_seat(RECOVERY, INSTANCE, boom, self.holds, lambda p: False)[0], w.FAIL)


class StateFile(Case):
    def test_missing_state_file_is_empty(self):
        self.assertFalse(self.state.exists())
        self.tick()
        self.assertTrue(self.state.exists())

    def test_corrupt_state_is_treated_as_empty_and_still_alerts_on_fresh_transition(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text("{not json")
        down = Fake(user_up=False)
        for _ in range(3):
            self.tick(down)
        self.assertEqual(len(self.sent), 1)

    def test_write_is_atomic_and_leaves_no_tmp(self):
        self.tick()
        self.assertEqual([p.name for p in self.state.parent.iterdir()], ["state.json"])
        self.assertEqual(oct(self.state.stat().st_mode & 0o777), "0o600")

    def test_dry_run_writes_nothing_and_sends_nothing(self):
        down = Fake(user_up=False)
        for _ in range(4):
            self.tick(down, dry=True)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.sent, [])
        self.assertIn("recovery", self.out)


class Telegram(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.tok = self.tmp / "env"
        self.tok.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")

    def test_test_context_suppresses_live_send(self):
        opener = mock.Mock()
        with mock.patch.dict(os.environ, {}, clear=False), redirect_stderr(io.StringIO()):
            os.environ.pop("PANTHEON_DISABLE_LIVE_TELEGRAM", None)
            self.assertFalse(w.send_telegram("hi", self.tok, 1, opener=opener))
        opener.assert_not_called()

    def test_force_send_override_posts_to_chat_without_logging_token(self):
        resp = mock.MagicMock()
        resp.status = 200
        resp.__enter__.return_value = resp
        opener = mock.Mock(return_value=resp)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"PANTHEON_DISABLE_LIVE_TELEGRAM": "0"}), redirect_stderr(err):
            self.assertTrue(w.send_telegram("hi", self.tok, 424242424, opener=opener))
        req = opener.call_args[0][0]
        self.assertEqual(json.loads(req.data)["chat_id"], 424242424)
        self.assertNotIn(TOKEN, err.getvalue())

    def test_missing_token_does_not_crash_and_is_logged(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"PANTHEON_DISABLE_LIVE_TELEGRAM": "0"}), redirect_stderr(err):
            ok = w.send_telegram("hi", self.tmp / "absent", 1, opener=mock.Mock())
        self.assertFalse(ok)
        self.assertIn("no telegram token", err.getvalue())

    def test_network_error_returns_false_without_token_in_log(self):
        import urllib.error
        opener = mock.Mock(side_effect=urllib.error.URLError(f"boom {TOKEN}"))
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"PANTHEON_DISABLE_LIVE_TELEGRAM": "0"}), redirect_stderr(err):
            self.assertFalse(w.send_telegram("hi", self.tok, 1, opener=opener))
        self.assertNotIn(TOKEN, err.getvalue())

    def test_chat_id_from_instance_then_constant(self):
        self.assertEqual(w.operator_chat_id(INSTANCE), 424242424)
        self.assertEqual(w.operator_chat_id({}), w.FALLBACK_CHAT_ID)


class Main(Case):
    def test_internal_exception_exits_nonzero_and_never_logs_token(self):
        err = io.StringIO()
        with mock.patch.object(w, "run_once", side_effect=RuntimeError(f"bad {TOKEN}")), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = w.main(["--dry-run", "--token-env", str(self.token)])
        self.assertEqual(rc, 1)
        self.assertIn("RuntimeError", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())

    def test_seat_down_is_still_exit_zero(self):
        self.assertEqual(self.tick(Fake(user_up=False)), 0)


if __name__ == "__main__":
    unittest.main()
