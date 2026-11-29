"""T-6433 (ORG-105, Fable audit 2 M-06): the narrow, JSON-safe transcript scrub and its use in
chronicle.archive_native_transcript.

Every key below is an obviously fake, key-SHAPED string assembled at run time. No real secret.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from tools import chronicle

FAKE_OR = "sk-" + "or-v1-" + "0123456789abcdef" * 4          # OpenRouter shape
FAKE_ANT = "sk-" + "ant-api03-" + "AbCdEf0123456789" * 3
FAKE_GH = "ghp" + "_" + "A1b2C3d4E5" * 4
FAKE_SLACK = "xox" + "b-" + "1234567890-abcdefghij"
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_GOOG = "AIza" + "Sy" + "A" * 33
FAKE_TG = "12345678" + ":" + "AAH" + "x" * 32
FAKE_JWT = "eyJ" + "hbGciOiJIUzI1" + "." + "eyJ" + "zdWIiOiIxMjM0NTY3" + "." + "sig" + "nature12345"
FAKE_BEARER = "Bearer " + "abcd1234" * 4
PEM_BODY = "MIIBOgIBAAJBAKj34GkxFhD90vcNLYLInFEX6Ppy1tPf9Cnzj4p4WGeKLs1Pt8Qu"
PEM = ("-----BEGIN " + "RSA PRIVATE KEY-----\n" + PEM_BODY + "\n"
       "KUpRKfFLfRYC9AIKjbJTWit+CqvjWYzvQwECAwEAAQJAIJLixBy2qpFoS4DSmoEsKKyJ\n-----END " + "RSA PRIVATE KEY-----")
ALL_FAKES = [FAKE_OR, FAKE_ANT, FAKE_GH, FAKE_SLACK, FAKE_AWS, FAKE_GOOG, FAKE_TG, FAKE_JWT,
             FAKE_BEARER.split(" ", 1)[1], PEM_BODY]

# Non-secret text that must survive untouched.
DECOYS = [
    "risk-assessment-framework-document-2026", "task-runner-with-a-very-long-name-123456",
    "set max_tokens to 4096 and use the tokenizer.py helper", "Bearer authentication is used here",
    "the commit 9fceb02d0ae598e95dc970b74767f19372d61af4 and sha256 " + "ab" * 32,
    "base64 aGVsbG8gd29ybGQgdGhpcyBpcyBub3QgYSBrZXkgYXQgYWxs", "https://example.com/a/b?c=1",
    "2026-11-10T07:19:32Z", "ghost_in_the_shell", "sk-short", "AKIAshort",
]


def jsonl_with_secrets() -> bytes:
    lines = [
        {"type": "user", "message": {"content": f"Use it as Authorization: {FAKE_BEARER}"}},
        {"type": "tool_result", "content": f"key {FAKE_OR} and {FAKE_ANT}, gh {FAKE_GH}, {FAKE_SLACK}"},
        {"type": "tool_result", "content": f"{FAKE_AWS} {FAKE_GOOG} {FAKE_TG} {FAKE_JWT}"},
        {"type": "tool_result", "content": "file:\n" + PEM + "\nend"},
        {"type": "assistant", "content": " | ".join(DECOYS), "n": 1, "path": "C:\\x\\y"},
    ]
    return ("\n".join(json.dumps(x) for x in lines) + "\n").encode()


class ScrubLineTests(unittest.TestCase):
    def test_every_fake_is_redacted_and_every_line_still_parses(self) -> None:
        out = b""
        total = 0
        for line in jsonl_with_secrets().splitlines(keepends=True):
            scrubbed, n = chronicle.scrub_transcript_line(line)
            out += scrubbed
            total += n
            json.loads(scrubbed)  # JSON-safe
        text = out.decode()
        for fake in ALL_FAKES:
            self.assertNotIn(fake, text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertGreaterEqual(total, 10)
        self.assertIn("Bearer <redacted-cred>", text)

    def test_decoys_are_untouched(self) -> None:
        line = json.dumps({"c": " | ".join(DECOYS)}).encode() + b"\n"
        out, n = chronicle.scrub_transcript_line(line)
        self.assertEqual((out, n), (line, 0))

    def test_key_value_heuristics_are_not_applied(self) -> None:
        # The pane-log scrub would mangle these; the transcript scrub must not.
        line = b'{"c": "password=hunter2 token: abc api_key=zzz sshpass -p foo"}\n'
        self.assertEqual(chronicle.scrub_transcript_line(line), (line, 0))

    def test_non_utf8_bytes_pass_through(self) -> None:
        line = b'{"c": "\xff\xfe ' + FAKE_OR.encode() + b'"}\n'
        out, n = chronicle.scrub_transcript_line(line)
        self.assertEqual(n, 1)
        self.assertIn(b"\xff\xfe", out)
        self.assertNotIn(FAKE_OR.encode(), out)


class ArchiveScrubTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "chronicle"
        self.src = Path(self.tmp.name) / "session.jsonl"

    def archive(self):
        return chronicle.archive_native_transcript(
            "orchestrator", self.src, jsonl_uuid="f3ba6866-ed4b-4e8d-8f35-4981c6213418",
            ts="2026-11-10T08:00:00Z", root=self.root, group=None)

    def test_archive_is_scrubbed_json_safe_and_pointer_pins_raw_vs_archived(self) -> None:
        raw = jsonl_with_secrets()
        self.src.write_bytes(raw)
        out = self.archive()
        data = Path(out["path"]).read_bytes()
        content = gzip.decompress(data)
        for fake in ALL_FAKES:
            self.assertNotIn(fake.encode(), content)
        for line in content.splitlines():
            json.loads(line)
        self.assertGreaterEqual(out["scrubbed"], 10)
        # source_* describe the RAW bytes (chronicle_prune's equality proof) even when scrubbed > 0
        self.assertEqual(out["source_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(out["source_bytes"], len(raw))
        # archived_content_* describe the decompressed scrubbed bytes; sha256/bytes the gz itself
        self.assertEqual(out["archived_content_sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(out["archived_content_bytes"], len(content))
        self.assertNotEqual(content, raw)
        self.assertEqual(out["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(out["bytes"], len(data))
        self.assertEqual(self.src.read_bytes(), raw)  # source untouched

    def test_clean_transcript_is_byte_identical_and_scrubbed_zero(self) -> None:
        raw = (json.dumps({"c": " | ".join(DECOYS)}) + "\n").encode()
        self.src.write_bytes(raw)
        out = self.archive()
        self.assertEqual(out["scrubbed"], 0)
        self.assertEqual(gzip.decompress(Path(out["path"]).read_bytes()), raw)
        self.assertEqual(out["archived_content_sha256"], out["source_sha256"])


if __name__ == "__main__":
    unittest.main()
