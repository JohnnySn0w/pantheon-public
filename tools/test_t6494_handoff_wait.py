"""T-6494 F1: bounded handoff wait, serialization, loop bound and capped-outgoing short-circuit in planned_swap."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tools import handoff_first, runtime_controller as rc
from tools.test_runtime_controller import _binding

T0 = datetime(2026, 11, 8, 17, 0, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


class Rig:
    """One seat ("recovery") with a controllable clock and the swap side effects stubbed."""

    def __init__(self, tc: unittest.TestCase, *, trigger: str = "planned-quota", session_age_min: int = 120):
        tmp = tempfile.TemporaryDirectory(prefix="t6494-f1-")
        tc.addCleanup(tmp.cleanup)
        self.tc = tc
        self.root = Path(tmp.name)
        self.trigger = trigger
        self.now = T0
        if trigger == "planned-quota":
            self.out_b = _binding(self.root, harness="claude", profile="primary")
            self.in_b = _binding(self.root, harness="codex", profile="fallback")
        else:  # quota-reset return: codex fallback -> claude primary (the befc925f shape)
            self.out_b = _binding(self.root, harness="codex", profile="fallback")
            self.in_b = _binding(self.root, harness="claude", profile="primary")
        self.persona = self.out_b.persona
        self.handoff = self.root / "HANDOFF.md"
        self.handoff.write_text("# old handoff\n", encoding="utf-8")
        self.session_start = T0 - timedelta(minutes=session_age_min)
        self.set_old(self.handoff, self.session_start - timedelta(minutes=30))  # older than the session by default
        self.current = rc.RuntimeHandle(self.out_b.launch, self.out_b.controller.tmux, "s1", self.session_start)
        self.write_runtime_json()
        self.replacement = rc.RuntimeHandle(self.in_b.launch, self.in_b.controller.tmux, None, T0)
        self.prompts: list[str] = []
        self.alerts: list[tuple] = []
        self.replaced = 0
        self.gate_ok = True
        self.gate_calls = 0
        archive = self.root / "archive.md"
        archive.write_text("a", encoding="utf-8")

        def submit(handle, request, **kw):
            self.prompts.append(request.prompt)

        def replace(*a, **kw):
            self.replaced += 1
            return self.replacement

        for patcher in (
            mock.patch.object(rc, "_utc_now", side_effect=lambda: self.now),
            mock.patch.object(rc, "submit_to_runtime", side_effect=submit),
            mock.patch.object(rc.chronicle, "archive_required", return_value=archive),
            mock.patch.object(rc, "_replace_runtime", side_effect=replace),
            mock.patch.object(rc, "_prompt_successor"),
            mock.patch.object(rc, "_route_failure_alert", side_effect=lambda *a, **k: self.alerts.append(a)),
        ):
            patcher.start()
            tc.addCleanup(patcher.stop)

    # fixtures -----------------------------------------------------------------
    def set_old(self, path: Path, when: datetime) -> None:
        os.utime(path, (when.timestamp(), when.timestamp()))

    def write_runtime_json(self, **over) -> None:
        payload = {"harness": self.out_b.launch.harness, "profile": self.out_b.launch.profile,
                   "started_at": rc._iso(self.session_start)}
        payload.update(over)
        rc._atomic_json(rc._persona_state(self.persona, self.root) / "runtime.json", payload)

    def write_handoff(self, text: str = "# fresh\n", *, mtime: datetime | None = None) -> None:
        self.handoff.write_text(text, encoding="utf-8")
        when = mtime or self.now
        os.utime(self.handoff, (when.timestamp(), when.timestamp()))

    def cap_outgoing(self, *, until_min: int = 300) -> None:
        rc.record_last_attempt(
            self.persona, self.out_b, outcome="failed", failure_class="subscription_cap",
            state_root=self.root, now=self.now, cooldown_until_override=self.now + timedelta(minutes=until_min),
        )

    def seed_fallback_record(self) -> None:
        """The completed/fallback-active record a quota-reset return starts from."""
        rc._atomic_json(rc._transition_path(self.persona, self.root), {
            "schema": "pantheon-runtime-transition/v1", "phase": "completed", "fallback_active": True,
            "trigger": "planned-quota", "transition_id": "prior", "outgoing_harness": "claude",
            "outgoing_profile": "primary", "incoming_harness": "codex", "incoming_profile": "fallback",
        })

    # driving ------------------------------------------------------------------
    def swap(self):
        gate = (lambda target: (self._gate(), {"gate": "x"}))
        return rc.planned_swap(
            self.current, self.in_b, message_id="m1", drain_id="d1", handoff_path=self.handoff,
            trigger=self.trigger, state_root=self.root, pre_replace_gate=gate,
        )

    def _gate(self) -> bool:
        self.gate_calls += 1
        return self.gate_ok

    def fire(self):
        """One consume fire; returns the exception class name (or None)."""
        try:
            self.swap()
        except rc.RuntimeCapHeld:
            return "RuntimeCapHeld"
        except rc.RuntimeTransitionAbandoned:
            return "Abandoned"
        except rc.RuntimeTransitionPending as exc:
            return f"Pending:{exc}"
        return None

    def state(self) -> dict:
        return rc.transition_state(self.persona, state_root=self.root)

    def advance(self, minutes: float) -> None:
        self.now = self.now + timedelta(minutes=minutes)

    def events(self) -> list[dict]:
        path = rc._evidence_log_path(self.persona, self.root)
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class PromptAndDeadlineTests(unittest.TestCase):
    def test_prompt_says_rewrite_even_if_unchanged(self):  # F1 prompt wording
        r = Rig(self)
        r.fire()
        self.assertEqual(len(r.prompts), 1)
        self.assertIn("Rewrite the file even if nothing changed", r.prompts[0])
        self.assertIn(str(r.handoff), r.prompts[0])

    def test_deadline_persisted_once_and_one_rerequest(self):  # conditions (2), then the expiry
        r = Rig(self)
        r.fire()
        requested_at = r.state()["handoff_requested_at"]
        self.assertEqual(requested_at, rc._iso(T0))
        self.assertEqual(r.state()["handoff_rerequest_count"], 0)
        r.advance(9)
        self.assertIn("has not changed", r.fire())
        self.assertEqual(len(r.prompts), 1)  # inside the window: no re-prompt
        self.assertEqual(r.state()["handoff_requested_at"], requested_at)  # never refreshed
        r.advance(1.5)
        self.assertIn("re-requested", r.fire())
        self.assertEqual(len(r.prompts), 2)
        self.assertEqual(r.state()["handoff_rerequest_count"], 1)
        for _ in range(8):  # many fires inside the second window: no third prompt
            r.advance(1)
            r.fire()
        self.assertEqual(len(r.prompts), 2)
        self.assertEqual(r.state()["handoff_rerequest_count"], 1)

    def test_deadline_survives_restart_uses_persisted_timestamp(self):
        r = Rig(self)
        r.fire()
        # "restart": nothing in memory; only the record. Jump past the first window.
        r.advance(11)
        self.assertIn("re-requested", r.fire())
        self.assertEqual(len(r.prompts), 2)


class ExpiryPolicyTests(unittest.TestCase):
    def _expire(self, r: Rig):
        r.fire()
        r.advance(11)
        r.fire()  # re-request
        r.advance(11)
        return r.fire()

    def test_expiry_abandons_when_handoff_older_than_session(self):  # (3) negative
        r = Rig(self)
        self.assertEqual(self._expire(r), "Abandoned")
        self.assertEqual(r.replaced, 0)
        self.assertEqual(r.state()["abandon_reason"], "handoff-timeout")

    def test_expiry_proceeds_when_handoff_strictly_newer_than_session(self):  # (3) positive
        r = Rig(self)
        r.fire()
        r.write_handoff("# written long ago but after session start\n", mtime=r.session_start + timedelta(minutes=5))
        # make the baseline equal to the current file so it reads as "unchanged"
        st = r.state()
        st["handoff_baseline_sha256"] = __import__("hashlib").sha256(r.handoff.read_bytes()).hexdigest()
        st["handoff_baseline_mtime_ns"] = r.handoff.stat().st_mtime_ns
        rc._atomic_json(rc._transition_path(r.persona, r.root), st)
        r.advance(11)
        r.fire()
        r.advance(11)
        self.assertIn("successor has not acknowledged", r.fire())
        self.assertEqual(r.replaced, 1)

    def test_expiry_equal_mtime_is_not_fresh(self):  # strictness
        r = Rig(self)
        r.fire()
        r.write_handoff("# same instant\n", mtime=r.session_start)
        st = r.state()
        st["handoff_baseline_sha256"] = __import__("hashlib").sha256(r.handoff.read_bytes()).hexdigest()
        st["handoff_baseline_mtime_ns"] = r.handoff.stat().st_mtime_ns
        rc._atomic_json(rc._transition_path(r.persona, r.root), st)
        r.advance(11)
        r.fire()
        r.advance(11)
        self.assertEqual(r.fire(), "Abandoned")
        self.assertEqual(r.replaced, 0)

    def test_expiry_with_unreadable_session_start_abandons(self):  # (3) unreadable
        for label, over in (("naive", {"started_at": "2026-11-08T15:00:00"}), ("missing", {"started_at": None}),
                            ("wrong-profile", {"profile": "other"})):
            with self.subTest(label):
                r = Rig(self)
                r.fire()
                r.write_handoff("# fresh enough\n", mtime=T0 - MIN)
                st = r.state()
                st["handoff_baseline_sha256"] = __import__("hashlib").sha256(r.handoff.read_bytes()).hexdigest()
                st["handoff_baseline_mtime_ns"] = r.handoff.stat().st_mtime_ns
                rc._atomic_json(rc._transition_path(r.persona, r.root), st)
                r.write_runtime_json(**over)
                r.advance(11)
                r.fire()
                r.advance(11)
                self.assertEqual(r.fire(), "Abandoned")
                self.assertEqual(r.replaced, 0)

    def test_abandon_restore_is_trigger_specific(self):  # (4)
        r = Rig(self, trigger="quota-reset")
        r.seed_fallback_record()
        self._expire(r)
        st = r.state()
        self.assertEqual(st["phase"], "completed")  # prior fallback record restored
        self.assertTrue(st["fallback_active"])
        self.assertEqual(st["last_abandon_reason"], "handoff-timeout")
        p = Rig(self, trigger="planned-quota")
        p.seed_fallback_record()  # even with a completed record present, planned-quota restores nothing
        p.fire()
        st = p.state()
        st["prior_fallback_record"] = {"phase": "completed", "fallback_active": True}  # must be ignored
        rc._atomic_json(rc._transition_path(p.persona, p.root), st)
        p.advance(11)
        p.fire()
        p.advance(11)
        self.assertEqual(p.fire(), "Abandoned")
        st = p.state()
        self.assertEqual(st["phase"], "abandoned")  # not the injected completed/fallback_active record
        self.assertNotIn("last_abandon_reason", st)
        self.assertEqual(st["abandon_reason"], "handoff-timeout")


class SerializationTests(unittest.TestCase):
    def test_consume_does_not_reprompt_when_controller_holds_the_request(self):  # (5)
        r = Rig(self)
        # the controller's fallback-return path asks first (shared claim)
        acquired, _ = rc.claim_handoff_request(
            r.persona, requester="controller-fallback-return", handoff_path=r.handoff, state_root=r.root)
        self.assertTrue(acquired)
        r.fire()
        self.assertEqual(r.prompts, [])  # consume adopted the open request: no prompt
        self.assertEqual(r.state()["handoff_requested_at"], rc._iso(T0))
        # the model answers the controller's prompt: consume proceeds without ever prompting
        r.advance(1)
        r.write_handoff("# answered\n")
        self.assertIn("successor has not acknowledged", r.fire())
        self.assertEqual(r.prompts, [])

    def test_controller_does_not_reprompt_when_consume_holds_the_request(self):  # (5)
        r = Rig(self)
        r.fire()
        self.assertEqual(len(r.prompts), 1)
        sent: list[str] = []
        with mock.patch.object(rc, "recorded_runtime_handle", return_value=r.current):
            outcome = handoff_first.request_handoff_for_binding(
                r.out_b, state_root=r.root, timeout_seconds=0.0, poll_interval_seconds=0.0,
                sleep=lambda s: None, monotonic=iter([0.0, 1.0, 2.0, 3.0]).__next__)
        self.assertEqual(len(r.prompts), 1, "controller must not add a second prompt")
        self.assertFalse(outcome.confirmed)
        del sent

    def test_controller_confirms_on_mtime_move_after_consume_request(self):  # (5)
        r = Rig(self)
        r.fire()
        r.write_handoff("# answered\n", mtime=T0 + MIN)
        with mock.patch.object(rc, "recorded_runtime_handle", return_value=r.current):
            outcome = handoff_first.request_handoff_for_binding(
                r.out_b, state_root=r.root, timeout_seconds=5.0, poll_interval_seconds=0.0,
                sleep=lambda s: None)
        self.assertTrue(outcome.confirmed)
        self.assertEqual(len(r.prompts), 1)

    def test_claim_expires_after_window(self):
        r = Rig(self)
        self.assertTrue(rc.claim_handoff_request(r.persona, requester="a", handoff_path=r.handoff, state_root=r.root)[0])
        self.assertFalse(rc.claim_handoff_request(r.persona, requester="b", handoff_path=r.handoff, state_root=r.root)[0])
        r.advance(11)
        self.assertTrue(rc.claim_handoff_request(r.persona, requester="b", handoff_path=r.handoff, state_root=r.root)[0])


class PreparingAgeAlertTests(unittest.TestCase):
    def _barrier(self, r: Rig) -> None:
        rc.begin_planned_transition(
            r.persona, outgoing_harness="claude", outgoing_profile="primary", incoming_harness="codex",
            incoming_profile="fallback", message_id=None, primary_resets_at=None, quota_evidence=None,
            state_root=r.root)

    def test_alert_once_on_crossing_threshold(self):  # (6)
        r = Rig(self)
        self._barrier(r)
        for _ in range(5):
            r.advance(5)  # 25 min: below the threshold
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(r.alerts, [])
        r.advance(10)  # 35 min: crossed
        rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(len(r.alerts), 1)
        self.assertIn("preparing", r.alerts[0][1])
        for _ in range(5):
            r.advance(1)
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(len(r.alerts), 1, "silent until the record leaves preparing")
        self.assertTrue(r.state().get("preparing_age_alerted_at"))

    def test_new_record_alerts_again(self):
        r = Rig(self)
        self._barrier(r)
        r.advance(31)
        rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        rc._atomic_json(rc._transition_path(r.persona, r.root), {"phase": "completed"})
        self._barrier(r)
        r.advance(31)
        rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(len(r.alerts), 2)

    def test_not_alerted_when_not_preparing(self):
        r = Rig(self)
        rc._atomic_json(rc._transition_path(r.persona, r.root), {"phase": "awaiting-successor-read",
                                                                 "started_at": rc._iso(T0 - timedelta(days=1))})
        rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(r.alerts, [])


class OperatorStrandedAlertTests(unittest.TestCase):
    """T-6995: an operator swap stranded in started-unverified pages at ~5 min, not 30, when no
    pantheon-operator-swap unit is alive (normal swaps prompt the successor in 8-27s)."""

    def _stranded(self, r: Rig, *, trigger="operator", status="started-unverified") -> None:
        rc._atomic_json(rc._transition_path(r.persona, r.root), {
            "phase": "preparing", "trigger": trigger, "transition_id": "t1",
            "started_at": rc._iso(r.now),
            "runtime_mutation": {"status": status, "target": "claude/interactive-subscription"}})

    def test_early_alert_when_no_swap_unit_is_alive(self):
        r = Rig(self)
        self._stranded(r)
        with mock.patch.object(rc, "_operator_swap_unit_alive", return_value=False):
            r.advance(4)
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
            self.assertEqual(r.alerts, [])
            r.advance(2)  # 6 min
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
            self.assertEqual(len(r.alerts), 1)
            self.assertIn("started-unverified", r.alerts[0][1])
            self.assertIn("--recover-started-unverified", r.alerts[0][1])
            ev = [json.loads(l) for l in (rc._persona_state(r.persona, r.root) / "controller-evidence.jsonl")
                  .read_text(encoding="utf-8").splitlines()]
            self.assertTrue([e for e in ev if e.get("event") == "preparing_transition_age_alert"
                             and e.get("operator_stranded") is True])
            r.advance(30)  # the 30-min alert must not fire a second time
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(len(r.alerts), 1)

    def test_live_swap_unit_waits_for_the_normal_threshold(self):
        r = Rig(self)
        self._stranded(r)
        with mock.patch.object(rc, "_operator_swap_unit_alive", return_value=True):
            r.advance(10)
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
            self.assertEqual(r.alerts, [])
            r.advance(25)
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(len(r.alerts), 1)

    def test_unknown_unit_state_never_pages_early(self):
        r = Rig(self)
        self._stranded(r)
        with mock.patch.object(rc, "_operator_swap_unit_alive", return_value=None):
            r.advance(10)
            rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
        self.assertEqual(r.alerts, [])

    def test_only_operator_started_unverified_is_early(self):
        for trigger, status in (("planned-quota", "started-unverified"), ("operator", "started")):
            r = Rig(self)
            self._stranded(r, trigger=trigger, status=status)
            with mock.patch.object(rc, "_operator_swap_unit_alive", return_value=False):
                r.advance(10)
                rc.alert_if_preparing_too_long(r.persona, state_root=r.root)
            self.assertEqual(r.alerts, [], (trigger, status))

    def test_unit_probe_reads_systemctl(self):
        ok = subprocess.CompletedProcess([], 0, "pantheon-operator-swap-abc.service loaded active running x\n", "")
        empty = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(rc.subprocess, "run", return_value=ok):
            self.assertIs(rc._operator_swap_unit_alive(), True)
        with mock.patch.object(rc.subprocess, "run", return_value=empty):
            self.assertIs(rc._operator_swap_unit_alive(), False)
        with mock.patch.object(rc.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "no bus")):
            self.assertIsNone(rc._operator_swap_unit_alive())
        with mock.patch.object(rc.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(rc._operator_swap_unit_alive())


class LoopBoundTests(unittest.TestCase):
    def test_busy_seat_e2e_abandon_backoff_single_escalation_no_storm(self):  # (1)
        r = Rig(self)
        submits_at_abandon: list[int] = []
        abandons = 0
        blocked_ticks = 0
        for _ in range(8 * 60):  # 8 hours, one consume fire a minute
            r.advance(1)
            block = rc.handoff_timeout_reopen_block(r.persona, state_root=r.root)
            if block is not None:
                blocked_ticks += 1
                continue
            if r.fire() == "Abandoned":
                abandons += 1
                submits_at_abandon.append(len(r.prompts))
        self.assertEqual(abandons, 2, "after 2 consecutive timeout abandons the seat is held")
        self.assertEqual(len(r.prompts), 4, "2 requests per barrier, never a storm")
        escal = [a for a in r.alerts if "handoff-timeout" in a[1] and "HELD" in a[1]]
        self.assertEqual(len(escal), 1, "escalate once")
        hold = rc.handoff_timeout_hold_state(r.persona, state_root=r.root)
        self.assertTrue(hold["held"])
        self.assertEqual(hold["consecutive"], 2)
        self.assertGreater(blocked_ticks, 100)
        self.assertEqual(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root), "held")

    def test_backoff_window_then_reopens(self):
        r = Rig(self)
        r.fire(); r.advance(11); r.fire(); r.advance(11)
        self.assertEqual(r.fire(), "Abandoned")
        self.assertEqual(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root), "backoff")
        r.advance(29)
        self.assertEqual(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root), "backoff")
        r.advance(2)
        self.assertIsNone(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root))

    def test_operator_clear_lifts_hold_and_resets_counter(self):
        r = Rig(self)
        rc.record_handoff_timeout_abandon(r.persona, state_root=r.root, outgoing="x", incoming="y")
        rc.record_handoff_timeout_abandon(r.persona, state_root=r.root, outgoing="x", incoming="y")
        self.assertEqual(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root), "held")
        self.assertTrue(rc.clear_handoff_timeout_hold(r.persona, state_root=r.root))
        self.assertIsNone(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root))
        self.assertFalse(rc.clear_handoff_timeout_hold(r.persona, state_root=r.root))

    def test_successful_swap_resets_counter(self):
        r = Rig(self)
        rc.record_handoff_timeout_abandon(r.persona, state_root=r.root, outgoing="x", incoming="y")
        r.advance(31)
        r.fire()
        r.write_handoff("# fresh\n", mtime=r.now + MIN)
        r.advance(1)
        self.assertIn("successor has not acknowledged", r.fire())
        self.assertEqual(rc.handoff_timeout_hold_state(r.persona, state_root=r.root), {})

    def test_cli_clear_handoff_hold(self):
        from tools import persona_bringup
        r = Rig(self)
        rc.record_handoff_timeout_abandon(r.persona, state_root=r.root, outgoing="x", incoming="y")
        rc.record_handoff_timeout_abandon(r.persona, state_root=r.root, outgoing="x", incoming="y")
        code = persona_bringup.clear_handoff_hold_command(r.persona, state_dir=r.root)
        self.assertEqual(code, 0)
        self.assertIsNone(rc.handoff_timeout_reopen_block(r.persona, state_root=r.root))


class CappedOutgoingTests(unittest.TestCase):
    def test_capped_at_request_time_skips_wait_and_proceeds(self):  # (7)
        r = Rig(self)
        r.cap_outgoing()
        self.assertIn("successor has not acknowledged", r.fire())
        self.assertEqual(r.prompts, [], "a capped outgoing is never prompted")
        self.assertEqual(r.replaced, 1)
        st = r.state()
        self.assertEqual(st["phase"], "awaiting-successor-read")
        self.assertTrue(st["handoff_unavailable_outgoing_capped"])
        self.assertIs(st["handoff_fresh"], False)  # recorded, not gating
        ev = [e for e in r.events() if e.get("event") == "planned_swap_handoff_unavailable_outgoing_capped"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(rc.handoff_timeout_hold_state(r.persona, state_root=r.root), {})  # does not count

    def test_capped_records_fresh_true_when_handoff_newer_than_session(self):
        r = Rig(self)
        r.write_handoff("# recent\n", mtime=r.session_start + timedelta(minutes=10))
        r.cap_outgoing()
        r.fire()
        self.assertIs(r.state()["handoff_fresh"], True)
        self.assertEqual(r.replaced, 1)

    def test_capped_mid_wait_short_circuits_on_next_fire(self):  # (7) later fire + (8)
        r = Rig(self)
        r.fire()
        self.assertEqual(len(r.prompts), 1)
        r.advance(2)
        r.cap_outgoing()
        self.assertIn("successor has not acknowledged", r.fire())
        self.assertEqual(r.replaced, 1)
        self.assertEqual(len(r.prompts), 1, "no re-request to a capped outgoing")  # (8)

    def test_capped_never_gets_the_rerequest_even_past_deadline(self):  # (8)
        r = Rig(self)
        r.fire()
        r.advance(11)
        r.cap_outgoing()
        r.fire()
        self.assertEqual(len(r.prompts), 1)
        self.assertEqual(r.replaced, 1)

    def test_uncapped_outgoing_gets_normal_deadline(self):
        r = Rig(self)
        r.fire()
        r.advance(5)
        self.assertIn("has not changed", r.fire())
        self.assertEqual(r.replaced, 0)

    def test_expired_cap_record_is_not_capped(self):
        r = Rig(self)
        r.cap_outgoing(until_min=-5)
        self.assertIn("fresh model-authored", r.fire())
        self.assertEqual(len(r.prompts), 1)

    def test_naive_cooldown_is_not_capped(self):
        r = Rig(self)
        r.cap_outgoing()
        path = rc._last_attempt_path(r.persona, rc._runtime_slug(r.out_b.launch.harness, r.out_b.launch.profile),
                                     state_root=r.root)
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["cooldown_until"] = "2099-01-01T00:00:00"
        path.write_text(json.dumps(rec), encoding="utf-8")
        self.assertIn("fresh model-authored", r.fire())

    def test_befc925f_shape_resolves_in_one_fire(self):  # e2e: quota-reset, capped codex, usable claude
        r = Rig(self, trigger="quota-reset")
        r.seed_fallback_record()
        r.cap_outgoing()
        self.assertIn("successor has not acknowledged", r.fire())  # ONE fire reaches the swap
        self.assertEqual(r.replaced, 1)
        self.assertEqual(r.prompts, [])
        self.assertEqual(r.state()["phase"], "awaiting-successor-read")
        self.assertEqual(r.state()["incoming_harness"], "claude")

    def test_capped_outgoing_with_unusable_incoming_is_cap_held_no_swap(self):  # sibling e2e
        r = Rig(self, trigger="quota-reset")
        r.seed_fallback_record()
        r.cap_outgoing()
        r.gate_ok = False
        self.assertEqual(r.fire(), "RuntimeCapHeld")
        self.assertEqual(r.replaced, 0)
        self.assertEqual(r.alerts, [], "an expected cap hold does not page")
        st = r.state()
        self.assertEqual(st["phase"], "completed")  # prior fallback restored (quota-reset)
        self.assertTrue(st["fallback_active"])
        self.assertEqual(rc.handoff_timeout_hold_state(r.persona, state_root=r.root), {})


class ReopenGateIntegrationTests(unittest.TestCase):
    def test_wake_skips_quota_reset_return_during_backoff_and_hold(self):  # (1) consume side
        from tools import mailbox, persona_bringup
        from tools import test_runtime_controller as trc
        for held in (False, True):
            with self.subTest(held=held), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fallback = trc._binding(root, harness="codex", profile="fallback")
                primary = trc._binding(root, harness="claude", profile="primary")
                mailbox.provision(fallback.mailbox)
                rc.record_handoff_timeout_abandon(primary.persona, state_root=root)
                if held:
                    rc.record_handoff_timeout_abandon(primary.persona, state_root=root)
                current = rc.RuntimeHandle(fallback.launch, fallback.controller.tmux, "s", rc._utc_now())
                recovery = {"primary_profile": "claude/primary", "reset_passed_at": "2026-08-03T12:00:00Z",
                            "probe_observed_at": "2026-08-03T12:01:00Z"}
                selection = rc.RuntimeViabilitySelection(fallback, trc._Adapter(fallback), current, None)
                with mock.patch.object(rc, "ensure_viable_runtime", return_value=selection), \
                        mock.patch.object(rc, "planned_swap") as planned, \
                        mock.patch.object(persona_bringup, "_kick_persistent_runtime", return_value={"action": "x"}):
                    persona_bringup.wake_persistent_runtime(
                        fallback, adapter=trc._Adapter(fallback), primary_binding=primary,
                        recovery_evidence=recovery, state_dir=root, cwd=root)
                planned.assert_not_called()


if __name__ == "__main__":
    unittest.main()
