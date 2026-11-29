#!/usr/bin/env python3
"""Tests for tools/hooks/ticket-claim-gate.py (T-7249).

Core tests call the pure detector; adapter tests run the hook as a SUBPROCESS with real
stdin/stdout (the harness contract is what can silently break), HOME isolated per test.

Run: python3 -m unittest tools.test_ticket_claim_gate -v
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOK = Path(__file__).resolve().parent / "hooks" / "ticket-claim-gate.py"
REPO = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location("ticket_claim_gate", HOOK)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

OP = "424242424"
EXISTING = {"0913", "2026", "8447", "1234", "0882", "7249"}


def exists(num):
    return num in EXISTING


def turn(inbound, outbound=(), shell=(), operator=True):
    return gate.Turn(inbound=[gate.Inbound(t, "6353", operator) for t in inbound],
                     outbound=list(outbound), shell=list(shell))


def violations(*a, **k):
    return gate.detect(turn(*a, **k), exists)


class CoreTests(unittest.TestCase):
    def test_t0913_shape_blocks(self):
        v = violations(["is 0913 even valid anymore?"],
                       ["Honestly T-0913 should be closed.", "I'll leave the obsolete item closed out of the working path."])
        self.assertEqual([x.ticket for x in v], ["T-0913"])

    def test_same_turn_with_drop_passes(self):
        v = violations(["close T-0913"], ["Closed T-0913."],
                       ['python3 tools/ticket.py drop T-0913 --dropped-reason "x" --ruling "close it (TG 1)"'])
        self.assertEqual(v, [])

    def test_mention_without_claim_passes(self):
        self.assertEqual(violations(["what is T-0913 about?"], ["It tracks the digest re-send."]), [])

    def test_claim_on_different_ticket_than_transition_blocks(self):
        v = violations(["close T-1234"], ["Done, T-1234 is closed."], ["python3 tools/ticket.py drop T-7249 --dropped-reason y"])
        self.assertEqual([x.ticket for x in v], ["T-1234"])

    def test_non_ticket_numbers_pass(self):
        for msg in ["we are in 2026, close it out", "port 8447 is closed", "msg 15012 dropped",
                    "see 2026-11-25 notes"]:
            self.assertEqual(violations([msg], ["Port closed, dropped, resolved."]), [], msg)

    def test_bare_leading_zero_id_resolves(self):
        v = violations(["0913 should have been closed twice now"], ["Yes, closing it now."])
        self.assertEqual([x.ticket for x in v], ["T-0913"])

    def test_bare_id_after_close_word_resolves(self):
        v = violations(["please drop 1234"], ["Dropped it."])
        self.assertEqual([x.ticket for x in v], ["T-1234"])

    def test_bare_id_that_is_no_ticket_passes(self):
        self.assertEqual(violations(["close 0999"], ["closed"]), [])

    def test_non_operator_inbound_passes(self):
        self.assertEqual(violations(["close T-0913"], ["Closed T-0913."], operator=False), [])

    def test_question_passes(self):
        self.assertEqual(violations(["T-1234?"], ["Should I close T-1234?"]), [])

    def test_negation_passes(self):
        self.assertEqual(violations(["T-1234"], ["Not closing T-1234 yet."]), [])

    def test_annotate_does_not_satisfy(self):
        v = violations(["close T-0913"], ["Closed T-0913."], ['ticket.py annotate T-0913 --note "x"'])
        self.assertEqual(len(v), 1)

    def test_claim_only_does_not_satisfy(self):
        v = violations(["close T-0913"], ["Closed T-0913."], ["python3 tools/ticket.py claim T-0913"])
        self.assertEqual([x.ticket for x in v], ["T-0913"])

    def test_non_ending_transitions_do_not_satisfy(self):
        for verb in ("unclaim", "block", "reopen", "await-merge"):
            v = violations(["close T-0913"], ["Closed T-0913."], [f"python3 tools/ticket.py {verb} T-0913"])
            self.assertEqual(len(v), 1, verb)

    def test_satisfying_verbs(self):
        for verb in ("drop", "resolve", "close-action", "close-noodle", "retarget", "supersede-ask"):
            v = violations(["close T-0913"], ["Closed T-0913."], [f"python3 tools/ticket.py {verb} T-0913 --x y"])
            self.assertEqual(v, [], verb)

    def test_chained_transition_counts(self):
        cmd = "cd /x && python3 tools/ticket.py annotate T-0913 --note a; python3 tools/ticket.py resolve T-0913"
        self.assertEqual(violations(["close T-0913"], ["Closed T-0913."], [cmd]), [])

    def test_bare_id_in_transition_counts(self):
        self.assertEqual(violations(["close T-0913"], ["Closed."], ["ticket.py drop 0913 --dropped-reason z"]), [])

    def test_reply_naming_other_ticket_only_does_not_attribute_to_operator_one(self):
        self.assertEqual(violations(["T-0913 status?"], ["T-7249 is closed."]), [])

    def test_no_outbound_passes(self):
        self.assertEqual(violations(["close T-0913"], []), [])

    # ---- REBOUND 1: HIGH-1 false blocks on ordinary ticket chats must PASS
    def test_ordinary_ticket_chat_replies_pass(self):
        for reply in ["Rebased; I resolved the merge conflict and pushed.",
                      "I resolved the conflict.",
                      "Closed the PR for T-1234 and opened a fresh one.",
                      "The dropped frames issue in T-1234 is still open; working it.",
                      "Working it. Closed the stale worktree.",
                      "On it. Root cause: the socket closed early under load.",
                      "Nothing dropped, all good.",
                      "Still open. The old script is obsolete now.",
                      "T-1234 is resolved upstream by #55."]:
            self.assertEqual(violations(["T-1234"], [reply]), [], reply)

    def test_port_closed_with_ticket_and_port_inbound_passes(self):
        self.assertEqual(violations(["T-1234 and port 8447"], ["Port 8447 closed."]), [])

    def test_true_claim_with_ticket_already_done_passes(self):
        t = turn(["is T-1234 done?"], ["Yes, it's resolved (merged #2287 this morning)."])
        self.assertEqual(gate.detect(t, exists, is_done=lambda n: n == "1234"), [])

    def test_done_ticket_exempt_even_with_plain_claim(self):
        t = turn(["T-1234?"], ["T-1234 is closed."])
        self.assertEqual(gate.detect(t, exists, is_done=lambda n: n == "1234"), [])
        self.assertEqual(len(gate.detect(t, exists, is_done=lambda n: False)), 1)

    def test_t0913_real_wording_still_blocks(self):
        v = violations(["is 0913 even valid anymore?"],
                       ["Yes, it should be closed.", "I'll leave the obsolete item closed out of the working path."])
        self.assertEqual([x.ticket for x in v], ["T-0913"])

    def test_t0913_obsolete_item_sentence_alone_blocks(self):
        v = violations(["is 0913 even valid anymore?"], ["I'll leave the obsolete item closed out of the working path."])
        self.assertEqual([x.ticket for x in v], ["T-0913"])

    def test_referent_does_not_attribute_when_two_tickets_named_and_no_carry(self):
        self.assertEqual(violations(["T-0913 and T-1234 status?"], ["It should be closed."]), [])

    def test_carry_from_earlier_sentence_attributes(self):
        v = violations(["T-0913 and T-1234"], ["T-0913 is stale. It should be closed."])
        self.assertEqual([x.ticket for x in v], ["T-0913"])

    def test_verb_far_from_id_is_not_a_claim(self):
        long = "T-1234 has a long history with many moving parts and owners and eventually the story was closed"
        self.assertEqual(violations(["T-1234"], [long]), [])

    # ---- REBOUND 2: referent path needs an ADJACENT referent, not just a shared sentence
    def test_referent_sharing_a_sentence_with_a_verb_passes(self):
        for reply in ["It dropped out of the queue overnight.",
                      "Looked into it: the cron job dropped the lock.",
                      "It dropped to 3 ms.",
                      "The build is green and it resolved the flake.",
                      "That fixed it, the leak is resolved.",
                      "I closed the tab and it works.",
                      "It closes the loop on the earlier bug.",
                      "Once it lands it closes the gap with Codex.",
                      "Resolved: it was a DNS issue.", "It's resolved the flake.", "It's dropped the lock."]:
            self.assertEqual(violations(["what's up with T-1234?"], [reply]), [], reply)

    def test_adjacent_referent_closure_claims_block(self):
        for reply in ["Closed it.", "Dropped it.", "Retiring it.", "It's obsolete, I'll close it.",
                      "It's resolved now.", "I'll close it out once CI is green.",
                      "Yes, it should be closed.", "It's now resolved.", "I closed the ticket.",
                      "I'll leave the obsolete item closed out of the working path."]:
            v = violations(["what's up with T-1234?"], [reply])
            self.assertEqual([x.ticket for x in v], ["T-1234"], reply)

    # ---- LOW-2 transition matching
    def test_flags_before_verb_consumed(self):
        self.assertEqual(violations(["close T-1234"], ["Closed T-1234."],
                                    ["python3 tools/ticket.py --repo x drop T-1234 --dropped-reason y"]), [])

    def test_number_in_quoted_reason_not_credited(self):
        cmd = "python3 tools/ticket.py drop T-0913 --dropped-reason 'dup of 1234'"
        v = violations(["close T-0913 and T-1234"], ["T-0913 closed.", "T-1234 closed."], [cmd])
        self.assertEqual([x.ticket for x in v], ["T-1234"])

    def test_first_positional_id_only(self):
        v = violations(["close T-0913 and T-1234"], ["T-1234 closed."], ["ticket.py drop T-0913 T-1234"])
        self.assertEqual([x.ticket for x in v], ["T-1234"])

    def test_internal_exception_fails_open_and_logs(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(gate, "detect", side_effect=RuntimeError("boom")):
            path = os.path.join(home, "t.jsonl")
            Path(path).write_text("".join(json.dumps(r) + "\n" for r in
                                          [c_user(tg("T-0913")), c_reply("T-0913 closed.")]))
            rc = gate.main(["--runtime", "claude"], json.dumps({"transcript_path": path, "session_id": "s"}))
            self.assertEqual(rc, 0)
            log = Path(home, ".local/state/pantheon/ticket-claim-gate/errors.jsonl").read_text()
            self.assertIn("boom", log)


# ---------------------------------------------------------------- adapters

def tg(text, mid="6353", uid=OP):
    return (f'<channel source="plugin:telegram:telegram" chat_id="{OP}" message_id="{mid}" '
            f'user="the operator" user_id="{uid}" ts="2026-11-25T01:00:00Z">{text}</channel>')


def c_user(text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def c_tool_use(name, inp):
    return {"type": "assistant", "message": {"role": "assistant",
            "content": [{"type": "tool_use", "name": name, "input": inp}]}}


def c_reply(text):
    return c_tool_use("mcp__plugin_telegram_telegram__reply", {"chat_id": OP, "text": text})


def c_bash(cmd):
    return c_tool_use("Bash", {"command": cmd})


def c_queued(text, uid=OP):
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": tg(text, "6400", uid),
            "origin": {"kind": "channel", "server": "plugin:telegram:telegram"}}}


def x_start():
    return {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}


def x_inbound(text, mid="6353", chat=OP):
    body = f"[inbound Telegram DM from the operator | chat_id={chat} | message_id={mid}] {text}  (Reply via the telegram MCP `reply` tool)"
    return {"type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": body}]}}


def x_reply(text):
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "McpToolCall", "server": "telegram", "tool": "reply",
        "arguments": {"chat_id": OP, "reply_to": "6353", "text": text}, "status": "completed"}}}


def x_cmd(cmd):
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "command": ["/bin/bash", "-lc", cmd]}}}


def x_js(cmd):
    return {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
            "input": 'const r = await tools.exec_command({cmd:' + json.dumps(cmd) + '});'}}


class AdapterBase(unittest.TestCase):
    runtime = "claude"

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.home, True)
        self.root = Path(self.home, "root")
        for state, nums in (("active", ("0913", "1234")), ("done", ())):
            (self.root / "tickets" / state).mkdir(parents=True)
            for n in nums:
                (self.root / "tickets" / state / f"T-{n}.md").write_text("x")

    def write(self, records, name="t.jsonl"):
        p = os.path.join(self.home, name)
        with open(p, "w") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")
        return p

    def run_hook(self, payload, stdin=None):
        env = dict(os.environ, HOME=self.home, PANTHEON_CONFIG_ROOT=str(self.root))
        raw = stdin if stdin is not None else json.dumps(payload)
        return subprocess.run([sys.executable, str(HOOK), "--runtime", self.runtime], input=raw,
                              capture_output=True, text=True, env=env, timeout=30)

    def state(self, name):
        p = Path(self.home, ".local/state/pantheon/ticket-claim-gate", name)
        return p.read_text() if p.exists() else ""


class ClaudeAdapterTests(AdapterBase):
    def payload(self, recs, **extra):
        return dict({"transcript_path": self.write(recs), "session_id": "s1"}, **extra)

    def test_blocks_with_exact_shape_and_reason(self):
        r = self.run_hook(self.payload([c_user(tg("T-0913 should be closed")), c_reply("Yes, T-0913 is closed.")]))
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertEqual(out["reason"], "you claimed closed on T-0913 but no ticket.py transition ran this turn")
        self.assertIn("T-0913", self.state("decisions.jsonl"))

    def test_transition_in_turn_allows(self):
        r = self.run_hook(self.payload([c_user(tg("close T-0913")), c_bash("python3 tools/ticket.py drop T-0913 --dropped-reason x"),
                                        c_reply("Closed T-0913.")]))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_transition_from_earlier_turn_does_not_count(self):
        recs = [c_user(tg("close T-0913", "1")), c_bash("ticket.py drop T-0913 --dropped-reason x"), c_reply("Closed."),
                c_user(tg("T-0913 closed?", "2")), c_reply("Yes it is closed T-0913.")]
        self.assertEqual(json.loads(self.run_hook(self.payload(recs)).stdout)["decision"], "block")

    def test_blocks_once_then_allows(self):
        p = self.payload([c_user(tg("T-0913")), c_reply("T-0913 is closed.")])
        self.assertEqual(json.loads(self.run_hook(p).stdout)["decision"], "block")
        self.assertEqual(self.run_hook(p).stdout, "")

    def test_stop_hook_active_allows(self):
        p = self.payload([c_user(tg("T-0913")), c_reply("T-0913 is closed.")], stop_hook_active=True)
        self.assertEqual(self.run_hook(p).stdout, "")

    def test_midturn_queued_inbound_counts(self):
        recs = [c_user("cron tick"), c_queued("drop T-0913"), c_reply("Dropped T-0913.")]
        self.assertEqual(json.loads(self.run_hook(self.payload(recs)).stdout)["decision"], "block")

    def test_non_allowlisted_sender_allows(self):
        recs = [c_user(tg("drop T-0913", uid="1")), c_reply("Dropped T-0913.")]
        self.assertEqual(self.run_hook(self.payload(recs)).stdout, "")

    def test_non_telegram_turn_allows(self):
        recs = [c_user("please drop T-0913"), c_reply("Dropped T-0913.")]
        self.assertEqual(self.run_hook(self.payload(recs)).stdout, "")

    def test_tool_result_is_not_a_turn_boundary(self):
        res = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}}
        recs = [c_user(tg("T-0913")), c_bash("ls"), res, c_reply("T-0913 closed.")]
        self.assertEqual(json.loads(self.run_hook(self.payload(recs)).stdout)["decision"], "block")

    def test_fail_open_inputs(self):
        for stdin in ("", "not json", "[]"):
            self.assertEqual(self.run_hook(None, stdin=stdin).returncode, 0)
        r = self.run_hook({"transcript_path": "/nonexistent/x.jsonl"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIn("payload_keys", self.state("errors.jsonl"))

    def test_malformed_lines_tolerated(self):
        p = os.path.join(self.home, "m.jsonl")
        Path(p).write_text("garbage\n" + json.dumps(c_user(tg("T-0913"))) + "\n{bad\n" + json.dumps(c_reply("T-0913 closed.")) + "\n")
        self.assertEqual(json.loads(self.run_hook({"transcript_path": p, "session_id": "s"}).stdout)["decision"], "block")

    # ---- REBOUND 1 adapter-level
    def test_done_ticket_claim_passes_via_real_done_dir(self):
        (self.root / "tickets" / "done" / "T-1234.md").write_text("x")
        recs = [c_user(tg("is T-1234 done?")), c_reply("Yes, it's resolved (merged #2287 this morning).")]
        self.assertEqual(self.run_hook(self.payload(recs)).stdout, "")

    def test_no_real_user_record_in_tail_uses_whole_tail(self):
        recs = [c_queued("drop T-0913"), c_bash("ls"), c_reply("Dropped T-0913.")]
        self.assertEqual(json.loads(self.run_hook(self.payload(recs)).stdout)["decision"], "block")

    def test_long_turn_user_record_outside_tail_still_blocks(self):
        filler = [c_bash("echo " + "x" * 4000) for _ in range(300)]  # > TAIL_BYTES after the user record
        recs = [c_user(tg("T-0913"))] + filler + [c_queued("drop T-0913"), c_reply("Dropped T-0913.")]
        self.assertEqual(json.loads(self.run_hook(self.payload(recs)).stdout)["decision"], "block")

    def test_marker_keyed_on_anchor_not_ticket_set(self):
        a = [c_user(tg("T-0913 and T-1234", "77")), c_reply("T-0913 closed.")]
        b = [c_user(tg("T-0913 and T-1234", "77")), c_reply("T-1234 closed.")]
        self.assertEqual(json.loads(self.run_hook(self.payload(a)).stdout)["decision"], "block")
        self.assertEqual(self.run_hook(self.payload(b)).stdout, "")

    def test_allowed_senders_matches_instance_yaml(self):
        text = (REPO / "instance.yaml").read_text() if (REPO / "instance.yaml").exists() else ""
        if "operator_chat_id" not in text:
            self.skipTest("instance.yaml has no operator_chat_id")
        self.assertIn(f"operator_chat_id: {OP}", text.replace('"', ""))


class CodexAdapterTests(AdapterBase):
    runtime = "codex"

    def test_blocks_via_transcript_path(self):
        p = self.write([x_start(), x_inbound("T-0913 should be closed"), x_reply("Yes T-0913 is closed.")])
        r = self.run_hook({"transcript_path": p, "session_id": "s1", "hook_event_name": "Stop"})
        self.assertEqual(json.loads(r.stdout)["decision"], "block")

    def test_command_execution_transition_allows(self):
        p = self.write([x_start(), x_inbound("close T-0913"), x_cmd("python3 tools/ticket.py drop T-0913 --dropped-reason x"),
                        x_reply("Closed T-0913.")])
        r = self.run_hook({"transcript_path": p, "session_id": "s1"})
        self.assertNotIn("block", r.stdout)

    def test_custom_tool_call_js_transition_allows(self):
        p = self.write([x_start(), x_inbound("close T-0913"), x_js("python3 tools/ticket.py resolve T-0913"),
                        x_reply("Closed T-0913.")])
        self.assertNotIn("block", self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)

    def test_claim_only_blocks(self):
        p = self.write([x_start(), x_inbound("close T-0913"), x_cmd("python3 tools/ticket.py claim T-0913"),
                        x_reply("Closed T-0913.")])
        self.assertEqual(json.loads(self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)["decision"], "block")

    def test_earlier_turn_transition_ignored(self):
        p = self.write([x_start(), x_inbound("close T-0913"), x_cmd("ticket.py drop T-0913 --dropped-reason x"),
                        x_start(), x_inbound("T-0913 closed?", "2"), x_reply("T-0913 is closed.")])
        self.assertEqual(json.loads(self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)["decision"], "block")

    def test_wrong_chat_id_allows(self):
        p = self.write([x_start(), x_inbound("close T-0913", chat="1"), x_reply("Closed T-0913.")])
        self.assertNotIn("block", self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)

    def test_session_id_glob_fallback_when_no_transcript_path(self):
        d = Path(self.home, ".codex/sessions/2026/11/04")
        d.mkdir(parents=True)
        f = d / "rollout-2026-11-04T16-20-52-abc-123.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in
                             [x_start(), x_inbound("close T-0913"), x_reply("Closed T-0913.")]))
        r = self.run_hook({"session_id": "abc-123"})
        self.assertEqual(json.loads(r.stdout)["decision"], "block")

    def test_unresolvable_transcript_fails_open_and_logs_payload_keys(self):
        r = self.run_hook({"session_id": "nope", "turn_id": "t", "hook_event_name": "Stop"})
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("block", r.stdout)
        log = self.state("errors.jsonl")
        self.assertIn("payload_keys", log)
        self.assertIn("turn_id", log)

    def test_stop_hook_active_allows(self):
        p = self.write([x_start(), x_inbound("T-0913"), x_reply("T-0913 closed.")])
        r = self.run_hook({"transcript_path": p, "session_id": "s1", "stop_hook_active": True})
        self.assertNotIn("block", r.stdout)

    def test_blocks_once(self):
        p = self.write([x_start(), x_inbound("T-0913"), x_reply("T-0913 closed.")])
        pl = {"transcript_path": p, "session_id": "s1"}
        self.assertEqual(json.loads(self.run_hook(pl).stdout)["decision"], "block")
        self.assertNotIn("block", self.run_hook(pl).stdout)

    # ---- REBOUND 1 codex-level
    def test_no_task_started_in_tail_uses_whole_tail(self):
        p = self.write([x_inbound("T-0913 should be closed"), x_cmd("ls"), x_reply("Yes T-0913 is closed.")])
        self.assertEqual(json.loads(self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)["decision"], "block")

    def test_long_turn_task_started_outside_tail_blocks(self):
        filler = [x_cmd("echo " + "y" * 4000) for _ in range(300)]
        p = self.write([x_start()] + filler + [x_inbound("T-0913"), x_reply("T-0913 is closed.")])  # task_started outside the tail
        self.assertEqual(json.loads(self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)["decision"], "block")

    def test_exception_path_prints_same_allow_output(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(gate, "run", side_effect=RuntimeError("boom")):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = gate.main(["--runtime", "codex"], "{}")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue()), {"continue": True})

    def test_spawn_agent_function_call_does_not_credit_transition(self):
        fc = {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent",
              "arguments": json.dumps({"message": "run python3 tools/ticket.py drop T-0913 --dropped-reason x"})}}
        p = self.write([x_start(), x_inbound("close T-0913"), fc, x_reply("Closed T-0913.")])
        self.assertEqual(json.loads(self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)["decision"], "block")

    def test_exec_command_function_call_credits_transition(self):
        fc = {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
              "arguments": json.dumps({"cmd": "python3 tools/ticket.py drop T-0913 --dropped-reason x"})}}
        p = self.write([x_start(), x_inbound("close T-0913"), fc, x_reply("Closed T-0913.")])
        self.assertNotIn("block", self.run_hook({"transcript_path": p, "session_id": "s1"}).stdout)


class WiringTests(unittest.TestCase):
    def test_codex_snippet_registers_second_stop_group(self):
        import tomllib
        snip = tomllib.loads((REPO / "harness/codex/templates/config.toml.snippet").read_text())
        cmds = [h["command"] for g in snip["hooks"]["Stop"] for h in g["hooks"]]
        self.assertTrue(any("ticket-claim-gate.py" in c and "--runtime codex" in c for c in cmds), cmds)
        self.assertTrue(any("run_codex_stop_hook.py" in c for c in cmds), "existing stop hook must stay")


if __name__ == "__main__":
    unittest.main()
