#!/usr/bin/env python3
"""Tests for tools/operator_message_search.py (T-7249 part 3).

Run: python3 -m unittest tools.test_operator_message_search -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import operator_message_search as oms  # noqa: E402

TOOL = Path(__file__).resolve().parent / "operator_message_search.py"
OP = "424242424"


def claude_rec(ts, mid, text, queued=False, uid=OP):
    tag = (f'<channel source="plugin:telegram:telegram" chat_id="{OP}" message_id="{mid}" '
           f'user="the operator" user_id="{uid}" ts="{ts}">{text}</channel>')
    if queued:
        return {"type": "attachment", "timestamp": ts, "attachment": {"type": "queued_command", "prompt": tag,
                "origin": {"kind": "channel", "server": "plugin:telegram:telegram"}}}
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [{"type": "text", "text": tag}]}}


def codex_rec(ts, mid, text, chat=OP):
    body = f"[inbound Telegram DM from the operator | chat_id={chat} | message_id={mid}] {text}  (Reply via the telegram MCP `reply` tool)"
    return {"timestamp": ts, "type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": body}]}}


def noise(ts):
    return {"timestamp": ts, "type": "response_item", "payload": {"type": "reasoning"}}


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        cdir = self.home / ".claude/projects/-home-claude"
        cdir.mkdir(parents=True)
        self.cfile = cdir / "sess.jsonl"
        self._write(self.cfile, [claude_rec("2026-11-12T10:00:00Z", "6300", "park T-0882"),
                                 noise("2026-11-12T10:00:01Z"),
                                 claude_rec("2026-11-12T10:05:00Z", "6301", "mid-turn drop T-1234", queued=True),
                                 claude_rec("2026-11-12T10:06:00Z", "6302", "stranger says drop T-1234", uid="99")])
        os.utime(self.cfile, (1, 1))  # ancient mtime: must not matter
        xdir = self.home / ".codex/sessions/2026/11/04"
        xdir.mkdir(parents=True)
        # resumed thread: file dated 11-04, events on 11-22
        self.xfile = xdir / "rollout-2026-11-04T16-20-52-abc.jsonl"
        self._write(self.xfile, [noise("2026-11-04T16:21:00Z"),
                                 codex_rec("2026-11-22T20:32:00Z", "6370", "0913 should have been closed"),
                                 codex_rec("2026-11-22T20:46:00Z", "6376", "word"),
                                 codex_rec("2026-11-22T20:47:00Z", "6377", "stranger word", chat="99")])

    def _write(self, path, recs):
        path.write_text("".join(json.dumps(r) + "\n" for r in recs))

    def find(self, **kw):
        return list(oms.search(claude_home=self.home, codex_home=self.home, **kw))

    def test_resumed_codex_thread_found_by_event_date_not_file_date(self):
        hits = self.find(since="2026-11-22T00:00:00Z", until="2026-11-23T00:00:00Z")
        self.assertEqual([(h["runtime"], h["message_id"]) for h in hits], [("codex", "6370"), ("codex", "6376")])
        self.assertTrue(hits[0]["file"].endswith("rollout-2026-11-04T16-20-52-abc.jsonl"))

    def test_file_date_window_does_not_match_resumed_events(self):
        self.assertEqual(self.find(since="2026-11-04T00:00:00Z", until="2026-11-05T00:00:00Z"), [])

    def test_claude_store_by_window_ignores_mtime(self):
        hits = self.find(since="2026-11-12T00:00:00Z", until="2026-11-13T00:00:00Z")
        self.assertEqual([h["message_id"] for h in hits], ["6300", "6301"])
        self.assertEqual({h["runtime"] for h in hits}, {"claude"})

    def test_message_id_across_both_stores(self):
        self.assertEqual([h["runtime"] for h in self.find(message_id="6376")], ["codex"])
        self.assertEqual([h["runtime"] for h in self.find(message_id="6301")], ["claude"])

    def test_regex_across_both_stores(self):
        hits = self.find(regex=r"\b0913\b|T-0882")
        self.assertEqual(sorted(h["message_id"] for h in hits), ["6300", "6370"])

    def test_text_is_the_message_body(self):
        h = self.find(message_id="6300")[0]
        self.assertEqual(h["text"], "park T-0882")
        self.assertEqual(h["ts"], "2026-11-12T10:00:00Z")

    def test_malformed_lines_and_unreadable_files_skipped(self):
        (self.home / ".codex/sessions/2026/11/04/rollout-bad.jsonl").write_text("garbage\n{\n")
        self.assertEqual(len(self.find(message_id="6370")), 1)

    def test_default_filters_to_operator_sender(self):
        self.assertEqual(self.find(message_id="6302"), [])
        self.assertEqual(self.find(message_id="6377"), [])
        self.assertEqual(self.find(regex="stranger"), [])

    def test_all_senders_flag_includes_others(self):
        hits = self.find(regex="stranger", all_senders=True)
        self.assertEqual(sorted((h["runtime"], h["message_id"], h["sender"]) for h in hits),
                         [("claude", "6302", "99"), ("codex", "6377", "99")])

    def test_cli_all_senders_flag(self):
        base = [sys.executable, str(TOOL), "--claude-home", str(self.home), "--codex-home", str(self.home),
                "--message-id", "6302"]
        self.assertEqual(subprocess.run(base, capture_output=True, text=True, timeout=30).stdout, "")
        out = subprocess.run(base + ["--all-senders"], capture_output=True, text=True, timeout=30).stdout
        self.assertEqual(json.loads(out)["message_id"], "6302")

    def test_read_only(self):
        before = (self.cfile.stat().st_mtime, self.xfile.stat().st_mtime)
        self.find(regex="drop")
        self.assertEqual(before, (self.cfile.stat().st_mtime, self.xfile.stat().st_mtime))

    def test_cli_emits_jsonl(self):
        r = subprocess.run([sys.executable, str(TOOL), "--claude-home", str(self.home), "--codex-home", str(self.home),
                            "--message-id", "6370"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout.strip())["message_id"], "6370")

    def test_cli_requires_a_filter(self):
        r = subprocess.run([sys.executable, str(TOOL), "--claude-home", str(self.home), "--codex-home", str(self.home)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
