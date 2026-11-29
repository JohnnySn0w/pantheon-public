#!/usr/bin/env python3
"""Search a seat's operator Telegram messages across BOTH runtime stores (T-7249 part 3).

Claude: <claude-home>/.claude/projects/**/*.jsonl. Codex: <codex-home>/.codex/sessions/**/rollout-*.jsonl.

Keyed ONLY on data inside the files: each record's own `timestamp` and the inbound
`message_id`. Never on file path, name or mtime: a resumed Codex thread appends to its
ORIGINAL dated rollout file, so a date-named search misses its later turns (T-7242).
Every file is read; the raw-line prefilter is a speed-up on content, not a file filter.
Read-only.

    operator_message_search.py [--since ISO] [--until ISO] [--message-id N] [--regex R]
                               [--claude-home DIR] [--codex-home DIR] [--all-senders]

Operator messages only unless --all-senders. Output: one JSON object per line: runtime, file, ts,
message_id, sender, text. Exit 2 with no filter.
"""
import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# Operator = the operator's chat id (same set as tools/hooks/ticket-claim-gate.py ALLOWED_SENDERS).
ALLOWED_SENDERS = frozenset({"424242424"})
_CLAUDE_TAG_RE = re.compile(r'^<channel source="plugin:telegram:telegram"([^>]*)>(.*?)(?:</channel>\s*)?$', re.S)
_ATTR_RE = re.compile(r'([A-Za-z_][\w-]*)="([^"]*)"')
_CODEX_RE = re.compile(r"^\[inbound Telegram DM from [^|\]]*\| chat_id=(\d+) \| message_id=(\d+|\?)\]\s*(.*?)(?:\s+\(Reply via the telegram MCP.*)?$", re.S)


def parse_ts(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _claude_texts(rec):
    if rec.get("type") == "user":
        content = (rec.get("message") or {}).get("content")
        if isinstance(content, str):
            yield content
        elif isinstance(content, list):
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text":
                    yield p.get("text") or ""
    elif rec.get("type") == "attachment":
        att = rec.get("attachment")
        if isinstance(att, dict) and att.get("type") == "queued_command":
            yield att.get("prompt") or ""


def claude_events(rec):
    for text in _claude_texts(rec):
        m = _CLAUDE_TAG_RE.match(text.lstrip())
        if m:
            attrs = dict(_ATTR_RE.findall(m.group(1)))
            yield attrs.get("message_id", ""), m.group(2), attrs.get("ts"), attrs.get("user_id", "")


def codex_events(rec):
    p = rec.get("payload")
    if rec.get("type") == "response_item" and isinstance(p, dict) and p.get("type") == "message" \
            and p.get("role") == "user":
        for c in p.get("content") or []:
            m = _CODEX_RE.match((c.get("text") or "").lstrip()) if isinstance(c, dict) else None
            if m:
                yield m.group(2), m.group(3), None, m.group(1)


def _scan(path, runtime, events, since, until, message_id, rx, all_senders):
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            low = line.lower()
            if "telegram" not in low or (message_id and message_id not in line):
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            for mid, text, tag_ts, sender in events(rec):
                if not all_senders and sender not in ALLOWED_SENDERS:
                    continue
                ts = rec.get("timestamp") or tag_ts
                dt = parse_ts(ts)
                if (since or until) and dt is None:
                    continue
                if (since and dt < since) or (until and dt >= until):
                    continue
                if message_id and mid != message_id:
                    continue
                if rx and not rx.search(text):
                    continue
                yield {"runtime": runtime, "file": str(path), "ts": ts, "message_id": mid, "sender": sender, "text": text}


def search(claude_home=None, codex_home=None, since=None, until=None, message_id=None, regex=None, all_senders=False):
    since, until = parse_ts(since) if isinstance(since, str) else since, parse_ts(until) if isinstance(until, str) else until
    rx = re.compile(regex) if regex else None
    claude_home = Path(os.path.expanduser(str(claude_home or "~")))
    codex_home = Path(os.path.expanduser(str(codex_home or "~")))
    stores = (("claude", claude_home / ".claude" / "projects", "**/*.jsonl", claude_events),
              ("codex", codex_home / ".codex" / "sessions", "**/rollout-*.jsonl", codex_events))
    hits = []
    for runtime, root, pattern, events in stores:
        for path in sorted(glob.glob(str(root / pattern), recursive=True)):
            hits.extend(_scan(path, runtime, events, since, until, message_id, rx, all_senders))
    hits.sort(key=lambda h: (parse_ts(h["ts"]) or datetime.min.replace(tzinfo=timezone.utc), h["runtime"]))
    return iter(hits)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--message-id")
    ap.add_argument("--regex")
    ap.add_argument("--claude-home")
    ap.add_argument("--codex-home")
    ap.add_argument("--all-senders", action="store_true",
                    help="include non-operator senders (default: operator only)")
    a = ap.parse_args(argv)
    if not (a.since or a.until or a.message_id or a.regex):
        ap.error("give at least one of --since/--until/--message-id/--regex")
    for hit in search(a.claude_home, a.codex_home, a.since, a.until, a.message_id, a.regex, a.all_senders):
        print(json.dumps(hit, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
