#!/usr/bin/env python3
"""Behavior contract for the T-6504 credential-proxy Telegram relay.

Fixtures are emitted by the real credential_proxy.Notifier/Auditor classes rather than
hand-built guesses at their on-disk schemas.
"""
from __future__ import annotations

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import credential_proxy as cp
from tools import credential_notify_relay as relay
from tools import _credential_proxy_testkit as kit


class Sender:
    def __init__(self, outcomes=()):
        self.messages: list[str] = []
        self._outcomes = iter(outcomes)

    def __call__(self, message: str) -> bool:
        self.messages.append(message)
        return next(self._outcomes, True)


class CredentialNotifyRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.spool = self.root / "notify"
        self.spool.mkdir()
        self.state = self.root / "relay-state.json"
        self.audit = self.root / "audit.jsonl"
        self.clock = kit.FakeClock()
        self.notifier = cp.Notifier(self.spool, self.clock)

    def emit(self, event: str, **fields) -> None:
        self.notifier.emit(event, **fields)

    def run_cycle(self, sender: Sender, *, now: float | None = None,
                  spool: Path | None = None) -> int:
        return relay.run_once(
            spool_dir=spool or self.spool,
            audit_path=self.audit,
            state_path=self.state,
            send=sender,
            now=self.clock.time() if now is None else now,
        )

    def test_empty_spool_is_a_noop(self) -> None:
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(sender.messages, [])

    def test_unflagged_cli_refuses_without_reaching_production_sender(self) -> None:
        with mock.patch.object(relay, "_send_production",
                               side_effect=AssertionError("must not send")):
            self.assertEqual(relay.main([]), 64)

    def test_production_sender_uses_brokered_credential_proxy_path(self) -> None:
        with mock.patch("tools.usage_monitor.send_telegram", return_value=True) as send:
            self.assertTrue(relay._send_production("bounded text"))
        send.assert_called_once_with("bounded text", "credential-proxy")

    def test_isolated_direct_entrypoint_imports_sender_and_retains_failed_source(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "9" * 32)
        result = subprocess.run(
            [sys.executable, "-I", str(Path(relay.__file__)), "--deliver",
             "--spool-dir", str(self.spool), "--audit-path", str(self.audit),
             "--state-path", str(self.state)],
            env={"PATH": "/usr/bin:/bin", "PANTHEON_CREDPROXY_SOCKET": str(self.root / "missing.sock")},
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage_monitor: credential-proxy send failed", result.stderr)
        self.assertTrue(list(self.spool.glob("*.json")))

    def test_real_pending_record_is_urgent_and_auto_grants_are_one_fyi_batch(self) -> None:
        rid = "r_" + "1" * 32
        self.emit("grant_issued", seat="alpha", cred="cred:svc/api", decision="auto",
                  ttl_s=600, reason="routine one", grant_id="g_" + "a" * 24)
        self.emit("approval_pending", seat="beta", cred="cred:svc/ask", decision="ask",
                  ttl_s=900, reason="operator review", request_id=rid)
        self.emit("grant_issued", seat="gamma", cred="cred:svc/pub", decision="auto",
                  ttl_s=60, reason="routine two", grant_id="g_" + "b" * 24)
        sender = Sender()

        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertTrue(sender.messages[0].startswith("CREDENTIAL APPROVAL NEEDED\n"))
        self.assertIn(f"request: {rid}", sender.messages[0])
        self.assertIn(f"pantheon-credproxy-approvals/{rid}", sender.messages[0])
        self.assertTrue(sender.messages[1].startswith("Credential proxy FYI: 2 automatic grants\n"))
        self.assertIn("alpha: cred:svc/api", sender.messages[1])
        self.assertIn("gamma: cred:svc/pub", sender.messages[1])
        self.assertEqual(list(self.spool.glob("*.json")), [])

        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 2, "a successful repeat fire must not duplicate Telegram")

    def test_large_auto_backlog_is_split_into_bounded_batches(self) -> None:
        for index in range(40):
            self.emit("grant_issued", seat=f"seat-{index}", cred="cred:service/credential",
                      decision="auto", ttl_s=600, reason="\U0001f9ea" * 200,
                      grant_id="g_" + f"{index:024x}")
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertGreater(len(sender.messages), 1)
        self.assertTrue(all(len(message.encode("utf-16-le")) // 2 <= 3500
                            for message in sender.messages))
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_stale_event_is_visibly_delayed(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="old request", request_id="r_" + "2" * 32)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=self.clock.time() + 3600), 0)
        self.assertIn("DELAYED 60m", sender.messages[0])

    def test_approval_outcomes_are_delivered_with_request_identity(self) -> None:
        for event, digit in (("approval_granted", "6"), ("approval_denied", "7")):
            fields = {
                "seat": "alpha", "cred": "cred:svc/ask", "decision": "operator",
                "ttl_s": 600, "reason": "operator decision", "request_id": "r_" + digit * 32,
            }
            if event == "approval_granted":
                fields["grant_id"] = "g_" + digit * 24
            self.emit(event, **fields)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertIn("approval granted", sender.messages[0])
        self.assertIn("r_" + "6" * 32, sender.messages[0])
        self.assertIn("approval denied", sender.messages[1])
        self.assertIn("r_" + "7" * 32, sender.messages[1])

    def test_existing_value_reflected_spool_event_is_delivered_not_blocking(self) -> None:
        self.emit("value_reflected", seat="alpha", cred="cred:svc/api",
                  grant_id="g_" + "d" * 24, above_bar=True, side="response", plane="data",
                  voided_request_ids=[])
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("CREDENTIAL VALUE REFLECTION", sender.messages[0])
        self.assertIn("alpha", sender.messages[0])
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_partial_failure_removes_only_the_successful_message_inputs(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "3" * 32)
        self.emit("grant_issued", seat="beta", cred="cred:svc/api", decision="auto",
                  ttl_s=60, reason="routine", grant_id="g_" + "c" * 24)
        sender = Sender((True, False))

        self.assertEqual(self.run_cycle(sender), 0)
        left = [json.loads(path.read_text())["event"] for path in self.spool.glob("*.json")]
        self.assertEqual(left, ["grant_issued"])

    def test_two_ineffective_fires_escalate_once_then_suppress(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "4" * 32)
        sender = Sender((False, False, True))

        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(self.run_cycle(sender), 1, "the transition to bounded-out is the one escalation")
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 2, "bounded-out state must not keep retrying")
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"]), (2, True))
        self.assertTrue(list(self.spool.glob("*.json")), "failed delivery must retain its source")

    def test_overlapping_timer_fire_defers_without_sending(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "8" * 32)
        sender = Sender()
        with mock.patch.object(relay.fcntl, "flock", side_effect=BlockingIOError):
            self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(sender.messages, [])
        self.assertTrue(list(self.spool.glob("*.json")))

    def test_notify_spool_failure_audit_record_is_surfaced_once(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)     # first run: the tail starts at end of file
        auditor = cp.Auditor(self.audit, self.clock)
        auditor.write("notify_failed", reason="grant_issued", error="notify_spool_write_failed")
        auditor.close()
        sender = Sender()

        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("CREDENTIAL NOTIFY SPOOL FAILURE", sender.messages[0])
        self.assertIn("grant_issued", sender.messages[0])
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)

    def test_symlink_or_malformed_spool_entry_is_quarantined_not_sent_or_followed(self) -> None:
        outside = self.root / "outside.json"
        outside.write_text("{}")
        (self.spool / "0001-grant_issued.json").symlink_to(outside)
        (self.spool / "0002-grant_issued.json").write_text("not-json")
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("2 spool entries rejected", sender.messages[0])
        self.assertTrue(outside.exists(), "a symlink target must never be touched")
        self.assertEqual(sorted(p.name for p in self.spool.iterdir()),
                         ["0001-grant_issued.json.rejected", "0002-grant_issued.json.rejected"])

    def test_notifier_files_are_group_relayable_without_exposing_state(self) -> None:
        self.emit("grant_issued", seat="alpha", cred="cred:svc/api", decision="auto",
                  ttl_s=60, reason="routine", grant_id="g_" + "e" * 24)
        (path,) = self.spool.glob("*.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o660)

    def test_unit_timer_and_install_recipe_are_default_dark_and_bounded(self) -> None:
        tools = Path(__file__).resolve().parent
        service = (tools / "systemd/pantheon-credential-notify-relay.service").read_text()
        timer = (tools / "systemd/pantheon-credential-notify-relay.timer").read_text()
        dropin = (tools / "systemd/pantheon-credential-proxy.service.d/20-notify-relay.conf").read_text()
        recipe = (tools / "credential_notify_relay.install-recipe.md").read_text()
        self.assertIn("OnFailure=pantheon-unit-failure-alert@%n.service", service)
        self.assertIn("sg pantheon-credproxy-notify", service)
        self.assertIn("sg pantheon-credproxy-clients", service)
        self.assertIn("credential_notify_relay.py --deliver", service)
        self.assertIn("OnUnitActiveSec=2min", timer)
        self.assertNotIn("Persistent=", timer)   # no OnCalendar, so it would be a no-op
        self.assertNotIn("[Install]", service)    # only the timer is ever enabled
        self.assertNotIn("enable --now", service + timer)
        self.assertIn("ExecStartPre=\n", dropin)
        self.assertIn("StateDirectoryMode=0710", dropin)
        self.assertIn("SupplementaryGroups=pantheon-credproxy-notify", dropin)
        self.assertIn("getent group pantheon-credproxy-notify", recipe)
        self.assertIn("**Existing install migration.**", recipe)
        migration = recipe[recipe.index("**Existing install migration.**"):]
        self.assertIn("groupadd --system pantheon-credproxy-notify", migration)
        self.assertIn("usermod -aG pantheon-credproxy-notify claude", migration)
        self.assertIn("usermod -aG pantheon-credproxy-notify pantheon-credproxy", migration)
        install_spool = migration.index("install -d -m 2770 -o pantheon-credproxy -g pantheon-credproxy-notify")
        mode_check = migration.index("stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy/notify")
        self.assertLess(install_spool, mode_check, "the mode check must come after install -d")
        self.assertLess(migration.index("ls -la /var/lib/pantheon-credential-proxy"), install_spool)
        probe = "pantheon-unit-failure-alert@t6504-onfailure-probe.service.service"
        self.assertIn(f"-p OnFailure={probe} /bin/false", recipe)
        self.assertNotIn("%n.service /bin/false", recipe)     # systemd-run does not expand specifiers
        self.assertNotIn("/bin/false || true", recipe)
        self.assertIn("forced failure did not fail", recipe)  # the probe must exit non-zero
        self.assertIn(f"journalctl --user -u '{probe}'", recipe)
        self.assertLess(recipe.index("systemd-run --user --unit=t6504-onfailure-probe"),
                        recipe.index("systemctl --user enable --now pantheon-credential-notify-relay.timer"))
        self.assertIn("reviews them, then deletes them", recipe)
        self.assertIn("pantheon-unit-failure-alert@.service", recipe)
        self.assertIn("systemctl --user cat pantheon-unit-failure-alert@.service", recipe)
        self.assertIn("ls -la /var/lib/pantheon-credential-proxy", recipe)
        self.assertNotIn("&& exit 1", recipe)     # preflight no longer demands the group be absent
        self.assertIn("install -d -m 2770", recipe)
        self.assertIn("disabled", recipe)
        self.assertIn("Rollback", recipe)

    # ---------------------------------------------------------------- fix round 1
    def audit_append(self, *rows: dict, raw: bytes = b"") -> None:
        with open(self.audit, "ab") as handle:
            for row in rows:
                handle.write(json.dumps(row).encode() + b"\n")
            handle.write(raw)

    def failure_row(self, reason: str = "grant_issued") -> dict:
        return {"event": "notify_failed", "reason": reason, "error": "notify_spool_write_failed"}

    def grant_doc(self, idx: int) -> None:
        self.emit("grant_issued", seat=f"s{idx}", cred="cred:svc/api", decision="auto", ttl_s=60,
                  reason=f"routine {idx}", grant_id="g_" + f"{idx:024x}")

    def test_unreadable_record_is_quarantined_reported_once_and_rest_delivered(self) -> None:
        self.grant_doc(1)
        (self.spool / "0000-bad.json").write_text('{"SECRET-MARKER": 1')
        (self.spool / "0001-bad.json").write_text(json.dumps({"schema": relay.SCHEMA_NOTIFY,
            "event": "grant_issued", "seat": "x", "cred": "cred:svc/api", "decision": "auto",
            "ttl_s": 10 ** 12, "reason": "SECRET-MARKER", "ts": "2026-01-01T00:00:00Z",
            "grant_id": "g_" + "a" * 24}))
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        joined = "\n".join(sender.messages)
        self.assertIn("2 spool entries rejected", joined)
        self.assertIn("0000-bad.json", joined)
        self.assertIn("Credential proxy FYI: 1 automatic grants", joined)
        self.assertNotIn("SECRET-MARKER", joined, "rejections name file and reason, never content")
        self.assertEqual(list(self.spool.glob("*.json")), [])
        self.assertEqual(len(list(self.spool.glob("*.rejected"))), 2)
        n = len(sender.messages)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), n, "a rejection is reported once, not every fire")
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"]), (0, False))

    def test_render_failure_of_one_record_rejects_only_that_record(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "5" * 32)
        self.grant_doc(2)
        sender = Sender()
        with mock.patch.object(relay, "_pending_message", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_cycle(sender), 0)
        joined = "\n".join(sender.messages)
        self.assertIn("render failed: RuntimeError", joined)
        self.assertIn("Credential proxy FYI: 1 automatic grants", joined)

    def test_rejected_entries_do_not_count_toward_the_ineffective_fire_bound(self) -> None:
        (self.spool / "0000-bad.json").write_text("nope")
        sender = Sender()
        for _ in range(4):
            self.assertEqual(self.run_cycle(sender), 0)
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"]), (0, False))

    def test_safe_is_valid_utf8_for_any_input(self) -> None:
        for raw in ("\ud800 lone", "\udfff", "a𐀀b", "x" * 5):
            out = relay._safe(raw)
            out.encode("utf-8")
            out.encode("utf-16-le")
        self.assertEqual(relay._safe("\ud800 lone"), "\\ud800 lone")

    def test_audit_failure_reason_with_lone_surrogate_is_surfaced(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.audit_append({"event": "notify_failed", "reason": "\ud800x"})
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertIn("\\ud800x", sender.messages[0])

    def test_outage_then_healthy_sender_and_new_grants_recovers_delivery(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False, False))
        self.assertEqual(self.run_cycle(sender, now=base), 0)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        self.assertEqual(self.run_cycle(sender, now=base + 240), 0)
        self.assertEqual(len(sender.messages), 2, "suppressed, no new entries, <60 min: no attempt")
        self.grant_doc(2)
        self.assertEqual(self.run_cycle(sender, now=base + 360), 0)
        self.assertEqual(len(sender.messages), 3)
        self.assertIn("relay recovered after 4 min suppressed", sender.messages[-1])
        self.assertIn("s2", sender.messages[-1])
        self.assertEqual(list(self.spool.glob("*.json")), [])
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"], state["escalated"]),
                         (0, False, {}))

    def test_suppressed_relay_reprobes_after_sixty_minutes_without_new_entries(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False, False, True))
        self.run_cycle(sender, now=base)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        self.assertEqual(self.run_cycle(sender, now=base + 120 + 59 * 60), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertEqual(self.run_cycle(sender, now=base + 120 + 60 * 60), 0)
        self.assertEqual(len(sender.messages), 3)
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_failed_reprobe_stays_suppressed_and_does_not_escalate_again(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False,) * 6)
        self.run_cycle(sender, now=base)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        for hour in (1, 2, 3):
            before = len(sender.messages)
            self.assertEqual(self.run_cycle(sender, now=base + 120 + hour * 3601), 0)
            self.assertEqual(len(sender.messages), before + 1, "the re-probe must actually attempt a send")
        state = json.loads(self.state.read_text())
        self.assertTrue(state["suppressed"])
        self.assertTrue(list(self.spool.glob("*.json")))

    def test_corrupt_state_escalates_once_is_moved_aside_and_starts_at_audit_eof(self) -> None:
        self.audit_append(self.failure_row())
        self.state.write_text("{")
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 1)
        self.assertEqual(len(list(self.root.glob("relay-state.json.corrupt-*"))), 1)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(sender.messages, [], "a reset must not replay audit history")
        state = json.loads(self.state.read_text())
        self.assertEqual(state["audit_offset"], self.audit.stat().st_size)

    def test_unreadable_audit_parent_escalates_once_and_still_delivers_the_spool(self) -> None:
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "audit.jsonl").write_text("")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        try:
            (locked / "audit.jsonl").stat()
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        self.grant_doc(1)
        sender = Sender()
        rcs = [relay.run_once(spool_dir=self.spool, audit_path=locked / "audit.jsonl",
                              state_path=self.state, send=sender, now=self.clock.time())
               for _ in range(3)]
        self.assertEqual(rcs, [1, 0, 0])
        self.assertEqual(len(sender.messages), 1)

    def test_lock_open_failure_escalates_once_with_state_and_always_without(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)           # state now exists
        real_open = relay.os.open

        def deny_lock(path, *a, **k):
            if str(path).endswith(".lock"):
                raise PermissionError("denied")
            return real_open(path, *a, **k)

        with mock.patch.object(relay.os, "open", side_effect=deny_lock):
            self.assertEqual([self.run_cycle(Sender()) for _ in range(3)], [1, 0, 0])
        self.state.unlink()
        with mock.patch.object(relay.os, "open", side_effect=deny_lock):
            self.assertEqual([self.run_cycle(Sender()) for _ in range(2)], [1, 1],
                             "no state to hold the marker: unrecoverable without an operator")

    def test_persistent_state_write_failure_exits_1_each_fire_and_never_resends_audit_alerts(self) -> None:
        stdir = self.root / "st"
        self.state = stdir / "state.json"
        self.assertEqual(self.run_cycle(Sender()), 0)
        stdir.chmod(0o500)
        self.addCleanup(stdir.chmod, 0o700)
        try:
            (stdir / "probe").write_text("x")
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        self.audit_append(self.failure_row())
        self.grant_doc(1)
        sender = Sender()
        rcs = [self.run_cycle(sender) for _ in range(4)]
        self.assertEqual(rcs, [1, 1, 1, 1], "the marker cannot persist, so every fire escalates")
        joined = "\n".join(sender.messages)
        self.assertNotIn("SPOOL FAILURE", joined, "an audit alert would repeat: the offset cannot advance")
        self.assertEqual(joined.count("Credential proxy FYI"), 1, "a spool entry is delivered once")
        stdir.chmod(0o700)
        after = Sender()
        self.assertEqual(self.run_cycle(after), 0)
        self.assertEqual(len(after.messages), 1)
        self.assertIn("SPOOL FAILURE", after.messages[0])
        self.assertEqual(self.run_cycle(after), 0)
        self.assertEqual(len(after.messages), 1)

    def test_one_new_entry_during_an_outage_costs_one_attempt_not_one_per_fire(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False,) * 200)
        self.assertEqual(self.run_cycle(sender, now=base), 0)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        before = len(sender.messages)
        self.grant_doc(2)
        rcs = [self.run_cycle(sender, now=base + 120 * k) for k in range(2, 22)]
        self.assertEqual(rcs, [0] * 20, "no second escalation")
        self.assertEqual(len(sender.messages) - before, 1, "one attempt for the new entry, then quiet")
        last = base + 240
        self.assertEqual(self.run_cycle(sender, now=last + 3599), 0)
        self.assertEqual(len(sender.messages) - before, 1)
        self.assertEqual(self.run_cycle(sender, now=last + 3600), 0)
        self.assertEqual(len(sender.messages) - before, 2, "plus one per 60 minutes")

    def test_consume_failure_during_a_reprobe_stays_suppressed_and_bounds_duplicates(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "6" * 32)
        self.grant_doc(1)
        self.spool.chmod(0o555)
        self.addCleanup(self.spool.chmod, 0o755)
        try:
            (self.spool / "probe").write_text("x")
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        base = self.clock.time()
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=base), 1, "outside suppression: one escalation")
        self.assertEqual(len(sender.messages), 1)
        for k in (1, 2, 3):
            self.assertEqual(self.run_cycle(sender, now=base + 120 * k), 0)
        self.assertEqual(len(sender.messages), 1)
        for hour in (1, 2, 3):
            before = len(sender.messages)
            self.assertEqual(self.run_cycle(sender, now=base + hour * 3600 + 600), 0)
            self.assertEqual(len(sender.messages) - before, 1, "one duplicate per re-probe, nothing more")
            self.assertIn("still suppressed", sender.messages[-1])
            self.assertNotIn("relay recovered", sender.messages[-1], "must not claim recovery")
        self.assertTrue(json.loads(self.state.read_text())["suppressed"])

    def test_unrenamable_bad_entry_is_reported_once_and_valid_entries_still_deliver(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "7" * 32)
        (self.spool / "0000-bad.json").write_text("nope")
        real_rename = relay.os.rename

        def deny(src, dst, *a, **k):
            if ".rejected" in str(dst):
                raise PermissionError(13, "denied")
            return real_rename(src, dst, *a, **k)

        sender = Sender()
        base = self.clock.time()
        with mock.patch.object(relay.os, "rename", side_effect=deny):
            rcs = [self.run_cycle(sender, now=base + 120 * k) for k in range(65)]
        joined = "\n".join(sender.messages)
        self.assertIn("CREDENTIAL APPROVAL NEEDED", joined, "the valid entry goes out on the same fire")
        self.assertEqual(joined.count("spool entries rejected"), 1, "reported once")
        self.assertEqual((rcs[0], sum(rcs)), (1, 1), "one condition, escalated once")
        self.assertEqual(json.loads(self.state.read_text())["stuck_rejected"], ["0000-bad.json"])

    def deny_modes(self) -> None:
        probe = self.root / "modeprobe"
        probe.mkdir()
        (probe / "f").write_text("x")
        probe.chmod(0)
        try:
            (probe / "f").stat()
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        finally:
            probe.chmod(0o700)

    def test_two_alternating_conditions_escalate_once_each_not_on_every_flip(self) -> None:
        self.deny_modes()
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "audit.jsonl").write_text("")
        self.addCleanup(locked.chmod, 0o700)
        self.addCleanup(self.spool.chmod, 0o700)
        rcs = []
        for k in range(1, 11):
            odd = bool(k % 2)
            locked.chmod(0 if odd else 0o700)            # odd fires: audit unreadable
            self.spool.chmod(0o700 if odd else 0)        # even fires: spool unreadable (real modes)
            rcs.append(relay.run_once(spool_dir=self.spool, audit_path=locked / "audit.jsonl",
                                      state_path=self.state, send=Sender(), now=self.clock.time()))
        self.assertEqual(rcs[:2], [1, 1])
        self.assertEqual(sum(rcs), 2, rcs)

    def test_unreadable_spool_dir_escalates_once_then_delivers_after_repair_and_clears(self) -> None:
        self.deny_modes()
        self.grant_doc(1)
        self.spool.chmod(0)
        self.addCleanup(self.spool.chmod, 0o700)
        sender = Sender()
        self.assertEqual([self.run_cycle(sender) for _ in range(3)], [1, 0, 0])
        self.assertEqual(sender.messages, [])
        self.assertIn("spool_unreadable", json.loads(self.state.read_text())["escalated"])
        self.spool.chmod(0o700)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1, "the entry delivers once the mode is restored")
        for _ in range(4):
            self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(json.loads(self.state.read_text())["escalated"], {}, "the condition clears")

    def test_missing_spool_dir_and_non_directory_spool_each_escalate_once(self) -> None:
        sender = Sender()
        missing = self.root / "missing"
        self.assertEqual([self.run_cycle(sender, spool=missing) for _ in range(3)], [1, 0, 0])
        self.state.unlink()
        not_dir = self.root / "spool-is-a-file"
        not_dir.write_text("x")
        self.assertEqual([self.run_cycle(sender, spool=not_dir) for _ in range(3)], [1, 0, 0])
        self.assertEqual(sender.messages, [])

    def test_hostile_format_and_control_characters_never_reach_the_message(self) -> None:
        for char in ("\u202e", "\u2066", "\u2069", "\u200b", "\ufeff", "\x9b", "\x85", "\x1b", "\x7f"):
            self.assertEqual(relay._safe(f"a{char}b"), "ab", repr(char))
        evil = "ok\u202egnp.exe\u2066\u200b\x9b31m\x85NEW"
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason=evil, request_id="r_" + "8" * 32)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        for char in ("\u202e", "\u2066", "\u200b", "\x9b", "\x85"):
            self.assertNotIn(char, sender.messages[0])

    def test_quarantine_renames_only_the_inode_that_was_judged(self) -> None:
        target = self.spool / "0000-x.json"
        target.write_text("bad")
        swapped = []

        def swap(message: str) -> bool:
            if not swapped:
                swapped.append(True)
                (self.root / "swap").mkdir(exist_ok=True)
                cp.Notifier(self.root / "swap", self.clock).emit(
                    "approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                    ttl_s=600, reason="REAL", request_id="r_" + "2" * 32)
                (src,) = list((self.root / "swap").glob("*.json"))
                relay.os.replace(src, target)
            return True

        sender = Sender()
        sender_fn = lambda message: (swap(message), sender(message))[1]  # noqa: E731
        self.assertEqual(self.run_cycle(sender_fn), 0)
        self.assertTrue(target.exists(), "a swapped-in entry must not be renamed away")
        self.assertEqual(self.run_cycle(sender_fn), 0)
        self.assertTrue(any("REAL" in m for m in sender.messages), "the new entry is judged afresh")

    def test_first_run_does_not_scan_a_huge_audit_history_and_notes_the_offset(self) -> None:
        line = (json.dumps({"event": "use", "pad": "p" * 400}) + "\n").encode()
        with open(self.audit, "wb") as handle:
            handle.write((json.dumps(self.failure_row()) + "\n").encode())
            handle.write(line * (9 * 1024 * 1024 // len(line)))
        size = self.audit.stat().st_size
        self.grant_doc(1)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn(f"relay started; audit tail from offset {size}", sender.messages[0])
        self.assertNotIn("SPOOL FAILURE", sender.messages[0])
        self.assertEqual(json.loads(self.state.read_text())["audit_offset"], size)

    def test_deleting_state_does_not_replay_historical_notify_failed(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        sender = Sender()
        self.audit_append(self.failure_row())
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.state.unlink()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)

    def test_audit_scan_is_chunked_and_never_wedges_on_an_oversize_line(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        rows = [self.failure_row(f"k{i}") for i in range(6)]
        for row in rows:
            self.audit_append(row, {"event": "use", "pad": "p" * 700})
        self.audit_append(raw=b'{"pad": "' + b"z" * 6000 + b'"}\n')
        sender = Sender()
        with mock.patch.object(relay, "MAX_AUDIT_SCAN", 2048):
            for _ in range(30):
                self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(json.loads(self.state.read_text())["audit_offset"], self.audit.stat().st_size)
        joined = "\n".join(sender.messages)
        for i in range(6):
            self.assertIn(f"k{i}", joined)
        self.assertIn("malformed line(s) skipped", joined)

    def test_torn_audit_line_is_skipped_with_one_note_and_offset_advances(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.audit_append(raw=b'{"event":"us{"event":"use"}\n')
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("1 malformed line(s) skipped", sender.messages[0])
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertEqual(json.loads(self.state.read_text())["audit_offset"], self.audit.stat().st_size)

    def test_failure_list_truncation_says_how_many_more(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.audit_append(*[self.failure_row(f"k{i}") for i in range(25)])
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertIn("(+5 more)", sender.messages[0])


class ProducerContractTests(kit.RigTestCase):
    """Drive the REAL proxy into a tmp spool, then the real relay with only the sender faked."""

    def relay_fire(self, rig, sender, state_name="rs/state.json"):
        return relay.run_once(spool_dir=rig.notify_dir, audit_path=rig.tmp / "none.jsonl",
                              state_path=rig.tmp / state_name, send=sender, now=rig.clock.time())

    def test_lone_surrogate_reason_through_the_real_grant_handler_is_delivered_escaped(self) -> None:
        rig = self.make_rig()
        poisoned = rig.grant("alpha", kit.API, 60, reason="\ud800 lone")
        normal = rig.grant("beta", kit.PUB, 60, reason="routine")
        self.assertEqual((poisoned.status, normal.status), (201, 201), (poisoned.raw, normal.raw))
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertEqual(len(sender.messages), 1, sender.messages)
        self.assertIn("2 automatic grants", sender.messages[0])
        self.assertIn("\\ud800 lone", sender.messages[0])
        self.assertIn("beta", sender.messages[0])
        sender.messages[0].encode("utf-8")
        self.assertEqual(list(rig.notify_dir.glob("*")), [])

    def test_lone_surrogate_ask_reason_is_delivered_escaped(self) -> None:
        rig = self.make_rig()
        self.assertEqual(rig.grant("alpha", kit.ASK, 600, reason="\udfff ask").status, 202)
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertIn("\\udfff ask", sender.messages[0])

    def test_every_producer_emit_site_is_accepted_by_the_relay(self) -> None:
        rig = self.make_rig()
        cp = rig.cp
        self.assertEqual(rig.grant("alpha", kit.API, 60).status, 201)                     # grant_issued
        rid_ok = rig.grant("beta", kit.ASK, 600).json()["request_id"]                      # approval_pending
        rid_no = rig.grant("alpha", kit.ASK, 600).json()["request_id"]
        rig.store.set_approval(rid_ok, "approve")
        rig.store.set_approval(rid_no, "deny")
        rig.poll("beta", rid_ok)                                                           # approval_granted
        rig.poll("alpha", rid_no)                                                          # approval_denied
        big = rig.grant("alpha", kit.ASK, cp.ASK_CAP_S)                                    # ttl above 24h
        self.assertEqual(big.status, 202)
        # a reflection hit quarantines (alpha, ASK); the next ask is flagged quarantined
        rig.proxy._on_reflection(seat="alpha", uid=5001, pid=1, under=kit.ASK, grant=None, side="request",
                                 plane="data", method="GET", host="h.test")
        self.assertEqual(rig.grant("alpha", kit.ASK, cp.ASK_CAP_S).status, 202)
        for plane in sorted(relay.PLANES):
            extra = {"template": "tmpl:svc/run"} if plane == "runs" else {}
            for side in ("request", "response"):
                rig.proxy._on_reflection(seat="gamma", uid=5003, pid=1, under=kit.PUB, grant=None, side=side,
                                         plane=plane, **extra)
        docs = rig.notify()
        self.assertEqual({d["event"] for d in docs}, set(relay._EVENT_KEYS))
        self.assertEqual({d["plane"] for d in docs if d["event"] == "value_reflected"}, set(relay.PLANES))
        self.assertTrue(any(d.get("quarantined") for d in docs))
        self.assertTrue(any(d.get("template") for d in docs))
        self.assertTrue(any(d.get("ttl_s") == cp.ASK_CAP_S for d in docs))
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertEqual(list(rig.notify_dir.glob("*")), [], "every producer record must be delivered")
        joined = "\n".join(sender.messages)
        self.assertNotIn("rejected", joined)
        self.assertIn("quarantined: true", joined)
        self.assertIn("template: tmpl:svc/run", joined)
        self.assertEqual(self.relay_fire(rig, sender), 0)

    def test_relay_mirrors_the_producers_sources_of_truth(self) -> None:
        import ast
        tree = ast.parse(Path(cp.__file__).read_text())
        planes, events = set(), set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr == "_on_reflection":
                planes |= {kw.value.value for kw in node.keywords
                           if kw.arg == "plane" and isinstance(kw.value, ast.Constant)}
            if node.func.attr == "_notify" and node.args and isinstance(node.args[0], ast.Constant):
                events.add(node.args[0].value)
        self.assertEqual(planes, set(relay.PLANES), "a new producer plane must fail here, not in production")
        self.assertEqual(events, set(relay._EVENT_KEYS))
        self.assertEqual(relay.MAX_TTL_S, max(cp.ASK_CAP_S, cp.AUTO_CAP_S))
        self.assertEqual(relay._SEAT_RE.pattern, cp._SEAT_RE.pattern)
        self.assertEqual(relay._REQ_RE.pattern, cp._REQ_ID_RE.pattern)
        self.assertEqual(relay._GRANT_RE.pattern, cp._GRANT_ID_RE.pattern)


if __name__ == "__main__":
    unittest.main()
