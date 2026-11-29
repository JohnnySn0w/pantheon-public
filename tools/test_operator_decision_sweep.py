"""Tests for tools/operator_decision_sweep.py (T-5015 phase 2). Fixtures only; no live data."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import operator_decision_sweep as sweep  # noqa: E402

CHAT = "424242424"
NOW = datetime(2026, 10, 16, 11, 0, tzinfo=timezone.utc)


def tag(mid, body, chat=CHAT, ts=None):
    ts = ts or (NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return (f'<channel source="plugin:telegram:telegram" chat_id="{chat}" message_id="{mid}" '
            f'user="u" user_id="{chat}" ts="{ts}">\n{body}\n</channel>')


def user_entry(text):
    return {"type": "user", "message": {"content": text}}


def queue_entry(text):
    return {"type": "queue-operation", "operation": "enqueue", "content": text}


def attach_entry(text):
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}


def reply_entry(text):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "mcp__plugin_telegram_telegram__reply",
         "input": {"chat_id": CHAT, "text": text}}]}}


class Fixture:
    def __init__(self, test, provision_seats=("orchestrator", "recovery")):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        (self.projects / "proj").mkdir(parents=True)
        self.state = self.root / "state"
        self.hub = self.root / "mailbox"
        self.sent_ledger = self.root / "sent.jsonl"
        self.register = self.root / "register.md"
        self.register.write_text("| 2026-10-14 | T-1 | x | y (TG 11782/11787) | z |\n| a | TG11800 | b | TG 11801 |\n")
        for seat in provision_seats:
            self.provision(seat)

    def provision(self, seat):
        return sweep.pantheon_mailbox.provision(self.hub / seat)

    def session(self, entries, name="s.jsonl"):
        p = self.projects / "proj" / name
        p.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        return p

    def run(self, *extra):
        argv = ["--projects-root", str(self.projects), "--state-dir", str(self.state),
                "--register", str(self.register), *extra]
        with mock.patch.object(sweep.agent_role_map, "mailbox_hub", return_value=str(self.hub)), \
                mock.patch.dict(os.environ, {"PANTHEON_SENT_LEDGER": str(self.sent_ledger)}):
            return sweep.main(argv, now=NOW.timestamp())

    def pending(self, seat):
        new = self.hub / seat / "new"
        return [json.loads(path.read_text()) for path in sorted(new.iterdir())]


class HeuristicTests(unittest.TestCase):
    def test_positives(self):
        for text in ["ratified", "go ahead", "yes", "Yeah do that", "nope", "don't do that",
                     "sounds good", "ship it", "hold off on that", "from now on use X",
                     "let's swap the model", "never again", "I prefer B"]:
            ok, reason = sweep.is_decision_shaped(text, "")
            self.assertTrue(ok, text)
            self.assertTrue(reason)

    def test_short_answer_to_question(self):
        ok, reason = sweep.is_decision_shaped("the blue one", "Which colour do you want?")
        self.assertTrue(ok)
        self.assertIn("answer", reason)

    def test_long_reply_to_question_without_vocab_not_flagged(self):
        ok, _ = sweep.is_decision_shaped("the weather is nice today " * 10, "Which colour?")
        self.assertFalse(ok)

    def test_ack_negatives(self):
        for text in ["gotcha", "ok", "kk", "Thanks!", "ty", "nice", "lol", "👍", "🙏🙏", "ok."]:
            self.assertFalse(sweep.is_decision_shaped(text, "Shall I proceed?")[0], text)

    def test_statement_without_question_not_flagged(self):
        self.assertFalse(sweep.is_decision_shaped("it is raining outside", "status update.")[0])


class CoveredTests(unittest.TestCase):
    def test_forms(self):
        text = "x (TG 11782/11787) y TG11800 z TG 11801 and TG 8313 and TG 5, 6"
        ids = sweep.covered_ids(text)
        self.assertEqual(ids, {"11782", "11787", "11800", "11801", "8313", "5", "6"})

    def test_no_false_cover(self):
        self.assertEqual(sweep.covered_ids("ticket T-11782 and 11783"), set())


class ExtractTests(unittest.TestCase):
    def test_shapes_dedupe_chat_filter_and_prior_ask(self):
        fx = Fixture(self)
        fx.session([
            reply_entry("Should I swap the model? " + "x" * 400),
            queue_entry(tag(100, "yes swap it")),
            user_entry(tag(100, "yes swap it")),          # dup of queue entry
            attach_entry(tag(101, "interesting")),
            user_entry(tag(102, "ratified", chat="999")),  # wrong chat
            user_entry("quoted: " + tag(103, "no")),       # not starts-with-tag
        ])
        msgs = sweep.extract_messages(fx.projects, NOW.timestamp() - 26 * 3600, NOW.timestamp())
        self.assertEqual(sorted(m["id"] for m in msgs), ["100", "101"])
        m100 = next(m for m in msgs if m["id"] == "100")
        self.assertEqual(m100["text"], "yes swap it")
        self.assertTrue(m100["prior_ask"].startswith("Should I swap the model?"))
        self.assertLessEqual(len(m100["prior_ask"]), 300)

    def test_window_excludes_old_message(self):
        fx = Fixture(self)
        old = (NOW - timedelta(hours=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        fx.session([user_entry(tag(7, "ratified", ts=old))])
        self.assertEqual(sweep.extract_messages(fx.projects, NOW.timestamp() - 26 * 3600, NOW.timestamp()), [])

    def test_prior_ask_is_most_recent(self):
        fx = Fixture(self)
        fx.session([reply_entry("first?"), reply_entry("second?"), user_entry(tag(5, "yes"))])
        (m,) = sweep.extract_messages(fx.projects, 0, NOW.timestamp())
        self.assertEqual(m["prior_ask"], "second?")

    def test_unreadable_root_raises(self):
        with self.assertRaises(OSError):
            sweep.extract_messages(Path("/nonexistent-root-xyz"), 0, NOW.timestamp())


class MainTests(unittest.TestCase):
    def _entries(self):
        return [reply_entry("Proceed?"), user_entry(tag(11782, "yes")), user_entry(tag(200, "go ahead")),
                user_entry(tag(201, "ok"))]

    def _ok_run(self):
        return subprocess.CompletedProcess([], 0, stdout="filed T-9999", stderr="")

    def test_once_only_across_two_runs_and_digest_mode(self):
        fx = Fixture(self)
        fx.session(self._entries())
        with mock.patch.object(sweep.subprocess, "run", return_value=self._ok_run()) as run:
            self.assertEqual(fx.run(), 0)
            self.assertEqual(run.call_count, 1)
            args = run.call_args[0][0]
            self.assertIn("file", args)
            self.assertIn("orchestrator", args)
            joined = " ".join(args)
            self.assertIn("1 uncovered", joined)
            self.assertIn("200", joined)
            self.assertNotIn("go ahead", joined)       # privacy: no text in ticket
            self.assertEqual(fx.run(), 0)
            self.assertEqual(run.call_count, 1)        # nothing new, no second ticket
        digest = fx.state / "2026-10-16.md"
        self.assertTrue(digest.exists())
        self.assertEqual(stat.S_IMODE(digest.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(fx.state.stat().st_mode), 0o700)
        self.assertIn("go ahead", digest.read_text())
        st = json.loads((fx.state / "state.json").read_text())
        self.assertIn("200", st["flagged"])
        self.assertIn("11782", st["covered"])

    def test_covered_not_flagged(self):
        fx = Fixture(self)
        fx.session([user_entry(tag(11782, "yes"))])
        with mock.patch.object(sweep.subprocess, "run") as run:
            self.assertEqual(fx.run(), 0)
            run.assert_not_called()

    def test_no_file_and_dry_run_never_call_ticket(self):
        for flag in ("--no-file", "--dry-run"):
            fx = Fixture(self)
            fx.session(self._entries())
            with mock.patch.object(sweep.subprocess, "run") as run:
                self.assertEqual(fx.run(flag), 0)
                run.assert_not_called()
            if flag == "--dry-run":
                self.assertFalse(fx.state.exists())
            else:
                self.assertTrue((fx.state / "state.json").exists())

    def test_ticket_failure_nonzero_and_not_marked(self):
        fx = Fixture(self)
        fx.session(self._entries())
        bad = subprocess.CompletedProcess([], 1, stdout="", stderr="boom")
        with mock.patch.object(sweep.subprocess, "run", return_value=bad):
            self.assertNotEqual(fx.run(), 0)
        with mock.patch.object(sweep.subprocess, "run", return_value=self._ok_run()) as run:
            self.assertEqual(fx.run(), 0)
            self.assertEqual(run.call_count, 1)

    def test_unreadable_projects_root_nonzero(self):
        fx = Fixture(self)
        argv = ["--projects-root", "/nonexistent-root-xyz", "--state-dir", str(fx.state),
                "--register", str(fx.register), "--dry-run"]
        self.assertNotEqual(sweep.main(argv, now=NOW.timestamp()), 0)


class MailboxDeliveryTests(unittest.TestCase):
    def _decision_session(self, fx, *messages):
        entries = [reply_entry("Proceed?")]
        entries.extend(user_entry(tag(mid, body)) for mid, body in messages)
        fx.session(entries)

    def test_digest_recipients_non_orchestrator_are_seat_then_orchestrator(self):
        hub = Path("/tmp/decision-sweep-routing")
        with mock.patch.object(sweep.agent_role_map, "mailbox_hub", return_value=str(hub)):
            recipients = sweep._digest_recipients("recovery")
        self.assertEqual(recipients, (hub / "recovery", hub / "orchestrator"))
        self.assertEqual(len(recipients), len(set(recipients)))
        self.assertTrue(all(path.parent == hub for path in recipients))

    def test_digest_recipients_orchestrator_collapses_to_one(self):
        hub = Path("/tmp/decision-sweep-routing")
        with mock.patch.object(sweep.agent_role_map, "mailbox_hub", return_value=str(hub)):
            self.assertEqual(sweep._digest_recipients("orchestrator"), (hub / "orchestrator",))

    def test_digest_recipients_reject_unregistered_or_path_shaped_seat(self):
        with mock.patch.object(sweep.pantheon_mailbox, "send") as send:
            for seat in ("unknown-seat", "/tmp/recovery", "../recovery"):
                with self.subTest(seat=seat), self.assertRaises(ValueError):
                    sweep._digest_recipients(seat)
        send.assert_not_called()

    def test_mailbox_envelope_contains_current_batch_only(self):
        fx = Fixture(self)
        self._decision_session(fx, (200, "go ahead with neutral option"))
        fx.state.mkdir(mode=0o700)
        (fx.state / "2026-10-16.md").write_text(
            "# Decision-register sweep digest 2026-10-16 (private; never commit)\n\n"
            "## TG 199 — 2026-10-16 08:00:00Z\n- text: earlier-neutral-batch\n"
        )
        with mock.patch.object(sweep.pantheon_mailbox, "send", return_value="mid") as send:
            self.assertEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        self.assertEqual(send.call_count, 2)
        payloads = [call.args[1] for call in send.call_args_list]
        self.assertEqual(payloads[0], payloads[1])
        self.assertIn("neutral option", payloads[0])
        self.assertNotIn("earlier-neutral-batch", payloads[0])
        for call in send.call_args_list:
            self.assertEqual(call.kwargs["sender"], "operator_decision_sweep")
            self.assertEqual(call.kwargs["severity"], "normal")
            self.assertEqual(call.kwargs["subject"],
                             "decision-register sweep digest recovery 2026-10-16")
            self.assertNotIn("dedupe_pending", call.kwargs)

    def test_dry_run_and_empty_run_send_no_mail(self):
        dry = Fixture(self)
        self._decision_session(dry, (200, "go ahead"))
        empty = Fixture(self)
        empty.session([user_entry(tag(201, "ordinary neutral statement"))])
        with mock.patch.object(sweep.pantheon_mailbox, "send") as send, \
                mock.patch.object(sweep.subprocess, "run") as ticket:
            self.assertEqual(dry.run("--seat", "recovery", "--dry-run"), 0)
            self.assertEqual(empty.run("--seat", "recovery"), 0)
        send.assert_not_called()
        ticket.assert_not_called()
        self.assertFalse(dry.state.exists())
        self.assertFalse(empty.state.exists())

    def test_covered_only_persists_state_without_digest_mail_or_ticket(self):
        fx = Fixture(self)
        fx.session([user_entry(tag(11782, "yes"))])
        with mock.patch.object(sweep.pantheon_mailbox, "send") as send, \
                mock.patch.object(sweep.subprocess, "run") as ticket:
            self.assertEqual(fx.run(), 0)
            first_bytes = (fx.state / "state.json").read_bytes()
            first_mtime = (fx.state / "state.json").stat().st_mtime_ns
            self.assertEqual(fx.run(), 0)
        saved = json.loads(first_bytes)
        self.assertIn("11782", saved["covered"])
        self.assertEqual(stat.S_IMODE(fx.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((fx.state / "state.json").stat().st_mode), 0o600)
        self.assertFalse((fx.state / "2026-10-16.md").exists())
        self.assertEqual((fx.state / "state.json").read_bytes(), first_bytes)
        self.assertEqual((fx.state / "state.json").stat().st_mtime_ns, first_mtime)
        send.assert_not_called()
        ticket.assert_not_called()

    def test_mailbox_failure_is_nonzero_without_ticket_or_flagged_state(self):
        fx = Fixture(self)
        private = "neutral-private-mailbox-sentinel"
        self._decision_session(fx, (200, f"go ahead {private}"))
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sweep.pantheon_mailbox, "send",
                               side_effect=RuntimeError(private)), \
                mock.patch.object(sweep.subprocess, "run") as ticket, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertNotEqual(fx.run("--seat", "recovery"), 0)
        ticket.assert_not_called()
        self.assertFalse((fx.state / "state.json").exists())
        self.assertNotIn(private, stdout.getvalue())
        self.assertNotIn(private, stderr.getvalue())

    def test_partial_delivery_retry_dedupes_pending_copy_and_reaches_both(self):
        fx = Fixture(self, provision_seats=("recovery",))
        self._decision_session(fx, (200, "go ahead with neutral retry"))
        self.assertNotEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        self.assertEqual(len(fx.pending("recovery")), 1)
        fx.provision("orchestrator")
        self.assertEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        recovery, orchestrator = fx.pending("recovery"), fx.pending("orchestrator")
        self.assertEqual(len(recovery), 1)
        self.assertEqual(len(orchestrator), 1)
        self.assertEqual(recovery[0]["payload"], orchestrator[0]["payload"])

    def test_partial_delivery_retry_does_not_duplicate_local_digest_entries(self):
        fx = Fixture(self, provision_seats=("recovery",))
        self._decision_session(fx, (200, "go ahead with neutral retry"))
        self.assertNotEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        fx.provision("orchestrator")
        self.assertEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        digest = (fx.state / "2026-10-16.md").read_text()
        self.assertEqual(digest.count(sweep._digest_marker({
            "id": "recovery:200", "unix": (NOW - timedelta(hours=2)).timestamp()})), 1)
        self.assertEqual(digest.count("## TG recovery:200"), 1)

    def test_retry_with_new_candidate_appends_only_the_new_local_entry(self):
        fx = Fixture(self, provision_seats=("recovery",))
        self._decision_session(fx, (200, "go ahead with neutral retry"))
        self.assertNotEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        self._decision_session(fx, (200, "go ahead with neutral retry"),
                               (202, "yes use neutral addition"))
        fx.provision("orchestrator")
        self.assertEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        digest = (fx.state / "2026-10-16.md").read_text()
        self.assertEqual(digest.count("## TG recovery:200"), 1)
        self.assertEqual(digest.count("## TG recovery:202"), 1)

    def test_non_orchestrator_main_delivers_to_seat_and_orchestrator_tmp_maildirs_only(self):
        fx = Fixture(self)
        self._decision_session(fx, (200, "go ahead with neutral integration"))
        before_head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=sweep.REPO, text=True)
        before_status = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=sweep.REPO, text=True)
        self.assertEqual(fx.run("--seat", "recovery", "--no-file"), 0)
        recovery, orchestrator = fx.pending("recovery"), fx.pending("orchestrator")
        self.assertEqual(len(recovery), 1)
        self.assertEqual(len(orchestrator), 1)
        self.assertEqual(recovery[0]["payload"], orchestrator[0]["payload"])
        self.assertTrue(fx.sent_ledger.exists())
        for path in (fx.state / "state.json", fx.state / "2026-10-16.md",
                     fx.sent_ledger, *(fx.hub.rglob("*"))):
            path.resolve().relative_to(fx.root.resolve())
        self.assertEqual(subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=sweep.REPO, text=True), before_head)
        self.assertEqual(subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=sweep.REPO, text=True), before_status)

    def test_ticket_and_error_surfaces_exclude_digest_content(self):
        private_text = "neutral-private-text-sentinel"
        private_ask = "neutral-private-prior-ask-sentinel?"

        filed = Fixture(self)
        filed.session([reply_entry(private_ask), user_entry(tag(200, f"yes {private_text}"))])
        ok = subprocess.CompletedProcess([], 0, stdout="filed", stderr="")
        with mock.patch.object(sweep.pantheon_mailbox, "send", return_value="mid"), \
                mock.patch.object(sweep.subprocess, "run", return_value=ok) as ticket:
            self.assertEqual(filed.run("--seat", "recovery"), 0)
        ticket_argv = " ".join(ticket.call_args.args[0])
        self.assertNotIn(private_text, ticket_argv)
        self.assertNotIn(private_ask, ticket_argv)

        failed_mail = Fixture(self)
        failed_mail.session([reply_entry(private_ask),
                             user_entry(tag(201, f"yes {private_text}"))])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sweep.pantheon_mailbox, "send",
                               side_effect=RuntimeError(private_text)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertNotEqual(failed_mail.run("--seat", "recovery", "--no-file"), 0)
        self.assertNotIn(private_text, out.getvalue() + err.getvalue())
        self.assertNotIn(private_ask, out.getvalue() + err.getvalue())

        failed_ticket = Fixture(self)
        failed_ticket.session([reply_entry(private_ask),
                               user_entry(tag(202, f"yes {private_text}"))])
        bad = subprocess.CompletedProcess([], 1, stdout="", stderr=private_text)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sweep.pantheon_mailbox, "send", return_value="mid"), \
                mock.patch.object(sweep.subprocess, "run", return_value=bad), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertNotEqual(failed_ticket.run("--seat", "recovery"), 0)
        self.assertNotIn(private_text, out.getvalue() + err.getvalue())
        self.assertNotIn(private_ask, out.getvalue() + err.getvalue())


POLLER = Path(__file__).resolve().parents[1] / "harness/codex/codex_telegram/poller.py"


def live_poller_suffix(chat=CHAT, mid=300):
    """Render wrap()'s source-owned suffix without importing the poller package."""
    tree = ast.parse(POLLER.read_text())
    wrap = next(node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "wrap")
    assignment = next(
        node for node in wrap.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "suffix" for target in node.targets)
    )
    values = {"uid": chat, "mid": mid}

    def render(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(render(part) for part in node.values)
        if (isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Name)
                and node.value.id in values):
            return str(values[node.value.id])
        raise AssertionError(f"unsupported poller suffix expression: {ast.dump(node)}")

    return render(assignment.value)


def codex_dm(mid, body, chat=CHAT, ts=None):
    """Fixture re-derived from a real DM-bearing record in ~/.codex/sessions (rollout of
    2026-11-05, message_id 13063): record keys, header and the poller's reply-instructions
    suffix are exact (suffix also matches poller.py wrap()); message text is redacted to
    neutral. T-5054."""
    ts = ts or (NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"timestamp": ts, "ordinal": 614, "type": "response_item", "payload": {
        "type": "message", "id": "msg_x", "role": "user", "content": [{"type": "input_text", "text":
            f"[inbound Telegram DM from the operator | chat_id={chat} | message_id={mid}] {body}"
            + live_poller_suffix(chat, mid)}],
        "internal_chat_message_metadata_passthrough": {"turn_id": "t"}}}


def codex_assistant(text):
    return {"timestamp": "2026-10-16T08:00:00.000Z", "type": "response_item", "payload": {
        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}}


class SeatTests(unittest.TestCase):
    def _codex_fx(self):
        fx = Fixture(self)
        d = fx.root / "sessions" / "2026" / "10" / "16"
        d.mkdir(parents=True)
        return fx, d

    def test_codex_parse(self):
        fx, d = self._codex_fx()
        entries = [codex_assistant("Proceed with the swap? " + "x" * 400), codex_dm(300, "yes swap it"),
                   codex_dm(301, "ratified", chat="999"),
                   {"timestamp": "2026-10-16T08:00:00.000Z", "type": "response_item", "payload": {
                       "type": "message", "role": "user", "content": [{"type": "input_text",
                       "text": "quote: [inbound Telegram DM from the operator | chat_id=%s | message_id=302] no" % CHAT}]}}]
        (d / "rollout-x.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        msgs = sweep.extract_messages(fx.root / "sessions", 0, NOW.timestamp(), harness="codex", seat="watchman")
        self.assertEqual([m["id"] for m in msgs], ["watchman:300"])
        self.assertEqual(msgs[0]["text"], "yes swap it")
        self.assertTrue(msgs[0]["prior_ask"].startswith("Proceed with the swap?"))
        self.assertLessEqual(len(msgs[0]["prior_ask"]), 300)

    def test_codex_suffix_contract_tracks_live_poller(self):
        suffix = live_poller_suffix(CHAT, 300)
        self.assertEqual(sweep._CODEX_SUFFIX.sub("", "yes swap it" + suffix), "yes swap it")

    def test_codex_suffix_stripped_and_short_answer_flagged(self):
        fx, d = self._codex_fx()
        entries = [codex_assistant("Option A or option B?"), codex_dm(400, "B")]
        (d / "rollout-y.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        (m,) = sweep.extract_messages(fx.root / "sessions", 0, NOW.timestamp(), harness="codex", seat="watchman")
        self.assertEqual(m["text"], "B")
        self.assertTrue(sweep.is_decision_shaped(m["text"], m["prior_ask"])[0])

    def test_codex_missing_root_raises(self):
        with self.assertRaises(OSError):
            sweep.extract_messages(Path("/nonexistent-root-xyz"), 0, NOW.timestamp(), harness="codex")

    def test_seat_key_and_orchestrator_bare(self):
        fx = Fixture(self)
        fx.session([user_entry(tag(5, "yes"))])
        a = sweep.extract_messages(fx.projects, 0, NOW.timestamp())
        b = sweep.extract_messages(fx.projects, 0, NOW.timestamp(), seat="recovery")
        self.assertEqual(a[0]["id"], "5")
        self.assertEqual(b[0]["id"], "recovery:5")

    def test_covered_ids_seat_forms(self):
        self.assertEqual(sweep.covered_ids("(TG recovery:123) and TG 5 and TGs specialist:7/specialist:8"),
                         {"recovery:123", "5", "specialist:7", "specialist:8"})
        self.assertNotIn("123", sweep.covered_ids("TG recovery:123"))

    def test_seat_run_files_to_head_role_as_seat_and_dedups_by_key(self):
        fx = Fixture(self)
        fx.session([reply_entry("Proceed?"), user_entry(tag(11782, "yes")), user_entry(tag(200, "go ahead"))])
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(sweep.subprocess, "run", return_value=ok) as run:
            self.assertEqual(fx.run("--seat", "recovery"), 0)
            args = run.call_args[0][0]
            self.assertEqual(args[args.index("--requester") + 1], "recovery")
            self.assertEqual(args[args.index("--target") + 1], "role:head_engineering_orchestrator")
            joined = " ".join(args)
            self.assertIn("TG recovery:200", joined)
            self.assertIn("TG recovery:11782", joined)   # bare register row 11782 is orchestrator's, not recovery's
            self.assertNotIn("go ahead", joined)
            self.assertEqual(fx.run("--seat", "recovery"), 0)
            self.assertEqual(run.call_count, 1)
        st = json.loads((fx.state / "state.json").read_text())
        self.assertIn("recovery:200", st["flagged"])

    def test_default_run_still_orchestrator(self):
        fx = Fixture(self)
        fx.session([user_entry(tag(200, "go ahead"))])
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(sweep.subprocess, "run", return_value=ok) as run:
            fx.run()
            args = run.call_args[0][0]
            self.assertEqual(args[args.index("--requester") + 1], "orchestrator")
            self.assertEqual(args[args.index("--target") + 1], "role:engineering_orchestrator")

    def test_sessions_root_alias_and_codex_main(self):
        fx, d = self._codex_fx()
        (d / "rollout-x.jsonl").write_text(json.dumps(codex_dm(9, "ratified")) + "\n")
        argv = ["--sessions-root", str(fx.root / "sessions"), "--harness", "codex", "--seat", "watchman",
                "--state-dir", str(fx.state), "--register", str(fx.register), "--dry-run"]
        self.assertEqual(sweep.main(argv, now=NOW.timestamp()), 0)

    def test_dry_run_summary_exposes_nonzero_message_count(self):
        fx, d = self._codex_fx()
        (d / "rollout-gate.jsonl").write_text(
            json.dumps(codex_dm(9, "ratified neutral fixture")) + "\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fx.run("--harness", "codex", "--seat", "watchman",
                                    "--sessions-root", str(fx.root / "sessions"),
                                    "--dry-run"), 0)
        self.assertIn("messages=1", out.getvalue())
        self.assertFalse(fx.state.exists())


class UnitTemplateTests(unittest.TestCase):
    D = Path(__file__).resolve().parent / "systemd"

    def test_template_is_instanced_and_dry_run(self):
        svc = (self.D / "pantheon-decision-sweep@.service").read_text()
        self.assertIn("--seat %i", svc)
        self.assertIn("--dry-run", svc)
        self.assertIn("OnFailure=pantheon-unit-failure-alert@%n.service", svc)
        tim = (self.D / "pantheon-decision-sweep@.timer").read_text()
        self.assertIn("pantheon-decision-sweep@%i.service", tim)

    def test_template_wraps_execstart_in_mailbox_group_and_retains_dry_run(self):
        svc = (self.D / "pantheon-decision-sweep@.service").read_text()
        expected = ('ExecStart=/usr/bin/sg pantheon-mailbox -c "'
                    '/usr/bin/python3 %h/pantheon-config/tools/operator_decision_sweep.py '
                    '--seat %i --dry-run"')
        self.assertIn(expected, svc)
        self.assertIn("T-1015", svc)
        self.assertIn("supplementary group", svc)

    def test_template_remains_instanced_and_routes_unit_failures(self):
        svc = (self.D / "pantheon-decision-sweep@.service").read_text()
        self.assertIn("--seat %i", svc)
        self.assertIn("OnFailure=pantheon-unit-failure-alert@%n.service", svc)
        tim = (self.D / "pantheon-decision-sweep@.timer").read_text()
        self.assertIn("pantheon-decision-sweep@%i.service", tim)


if __name__ == "__main__":
    unittest.main()
