#!/usr/bin/env python3
"""Telegram reply gate — Stop hook enforcing "answer the channel you were asked on".

THE FAILURE THIS EXISTS FOR (T-2188, operator-directed via archivist, TG 206/211/212):
a turn arrives from Telegram, the agent does the work and writes the answer to its
TRANSCRIPT, and the turn ends. The transcript is invisible to the sender, so from
The operator's side the agent simply went dark. archivist did this twice in three days
WITH a hard-rule pin in its CLAUDE.md. A pin is a reminder; this is a mechanism.

CONTRACT (verified against code.claude.com/docs/en/hooks 2026-07-28, not assumed):
  stdin  : {"session_id", "transcript_path", "cwd", "hook_event_name": "Stop", ...}
           NOTE: no `stop_hook_active` field exists in the current contract, so a
           Stop hook CANNOT rely on the harness to break a block loop. We bound it
           ourselves with the marker dir below. This is load-bearing.
  block  : {"decision": "block", "reason": "..."}   <- TOP-LEVEL, not the PreToolUse
           hookSpecificOutput/permissionDecision shape. Getting this wrong fails OPEN
           (unknown keys are ignored), which is the safe direction but silently
           disables the gate — test_telegram_reply_gate.py pins the exact shape.
  allow  : exit 0 with no stdout.

DESIGN INVARIANTS:
  - FAIL-OPEN, ALWAYS. Any error, missing field, unreadable/short transcript, parse
    failure -> allow the stop. A Stop hook that fails closed wedges the session with
    nobody at the keyboard, and this one runs on EVERY turn end on EVERY daemon.
  - BOUNDED: blocks at most ONCE per distinct inbound message (sha1 marker, 10-min
    prune). An agent that genuinely cannot reply (telegram down, tool unavailable)
    must be able to end its turn on the second attempt.
    Ref: feedback_bounded_repeating_remediation.
  - CHEAP: reads only the TAIL of the transcript (TAIL_BYTES). These files reach tens
    of MB (38MB measured on agent_secondhead 2026-07-28); re-reading that on every turn end
    across seven daemons is not acceptable. If the answer is not in the tail window we
    fail open rather than escalate the read.
  - NARROW: only fires when the latest obliging inbound came from Telegram: a real
    user turn opening with the channel tag, or (T-5822) a mid-turn delivery. Mailbox-,
    cron- and CLI-driven turns are untouched.

MID-TURN INBOUNDS (T-5822): a Telegram message that lands while a turn is running is
recorded as {"type": "attachment", "attachment": {"type": "queued_command", "prompt":
"<channel ...>", "origin": {"kind": "channel", "server": "plugin:telegram:telegram"}}},
not as type=user. It obliges a reply only if ALL hold: origin kind/server match
(extra keys ignored), the prompt OPENS with the strict telegram tag, and its user_id is
in ALLOWED_SENDERS (a missing/unparseable user_id does not oblige = fail open).
queue-operation enqueue/remove records never oblige: an enqueue may never reach the
model; it either arrives as the attachment above or becomes the next type=user turn.
The anchor is the LATEST obliging inbound across both shapes, so a reply sent before a
mid-turn message does not satisfy it. The gate covers only the CURRENT turn: a mid-turn
message still unanswered when the next user turn starts is dropped at the turn boundary
(fail-open), and the type=user path decides alone from there. The tag parse is INLINED (hooks deploy as plain
copies, so importing tools/telegram_inbound.py is unsafe); a parity test pins it.
"""
import sys, os, json, glob, time, hashlib, re

TAIL_BYTES = 512 * 1024          # transcript tail window; see CHEAP invariant
MARKER_DIR = "~/.claude/hooks/.telegram_reply_markers"
MARKER_TTL = 600                 # 10 min, matching act-vs-ask-gate.py
# Mid-turn sender allowlist = the operator's chat id (instance.yaml operator_chat_id; a test pins
# equality). The telegram plugin's access.json is not readable by seat accounts.
ALLOWED_SENDERS = frozenset({"424242424"})
_TG_SOURCE = "plugin:telegram:telegram"
_STRICT_OPEN_RE = re.compile(r'^<channel source="plugin:telegram:telegram"([^>]*)>', re.S)
_ATTR_RE = re.compile(r'([A-Za-z_][\w-]*)="([^"]*)"')
CHANNEL_RE = re.compile(r"<channel\b[^>]*\bsource\s*=\s*[\"'][^\"']*telegram", re.I)


def allow():
    """Exit 0, no stdout = defer to normal flow (the turn ends)."""
    sys.exit(0)


def _is_reply_tool(name):
    """Match the telegram reply tool by SUFFIX, not exact id.

    Plugin-qualified ids differ per persona/install
    (mcp__plugin_telegram_telegram__reply, mcp__telegram__reply, ...), so an exact
    match would silently disable the gate on any daemon whose id differs — the
    failure mode being that the gate looks installed and enforces nothing.
    """
    n = (name or "").lower()
    return "telegram" in n and n.endswith("__reply")


def _iter_tail_records(path):
    """Yield parsed JSONL records from the tail window, oldest-first.

    Drops the first physical line: a byte-offset seek almost always lands
    mid-record, and a partial line is not valid JSON.
    """
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > TAIL_BYTES:
            fh.seek(size - TAIL_BYTES)
            fh.readline()          # discard partial record
        raw = fh.read()
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except Exception:
            continue               # tolerate any single malformed record


def _content_parts(rec):
    msg = rec.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def _is_real_user_turn(rec):
    """True only for an actual human/channel turn.

    tool_result records ALSO carry role="user" (verified on a live transcript
    2026-07-28). Treating one as the latest user turn would compare against the
    wrong point in the conversation and let a genuinely-dropped reply through.

    The record TYPE must be "user" (T-5808): `api-request-blob` records also carry
    role="user" but hold the whole API request, including injected CLAUDE.md text
    that quotes a telegram channel tag, so keying on role alone made every
    session-opening turn on a seat with such a CLAUDE.md look Telegram-inbound.
    """
    if rec.get("type") == "user":
        parts = _content_parts(rec)
        if parts and all(p.get("type") == "tool_result" for p in parts if isinstance(p, dict)):
            return False
        return True
    return False


def _text_of(rec):
    out = []
    for p in _content_parts(rec):
        if isinstance(p, dict) and p.get("type") == "text":
            out.append(p.get("text") or "")
        elif isinstance(p, str):
            out.append(p)
    return "\n".join(out)


def _replied_after(records, idx):
    """Did any assistant turn after `idx` call the telegram reply tool?"""
    for rec in records[idx + 1:]:
        if rec.get("type") == "assistant" or (rec.get("message") or {}).get("role") == "assistant":
            for p in _content_parts(rec):
                if isinstance(p, dict) and p.get("type") == "tool_use" and _is_reply_tool(p.get("name")):
                    return True
    return False


def parse_midturn_inbound(text):
    """Inline mirror of telegram_inbound.parse_inbound_text -> {"attrs": {...}} or None."""
    if not isinstance(text, str):
        return None
    m = _STRICT_OPEN_RE.match(text.lstrip())
    if not m:
        return None
    return {"attrs": dict(_ATTR_RE.findall(m.group(1)))}


def _midturn_inbound(rec):
    """attrs of an OBLIGING mid-turn telegram delivery in `rec`, else None."""
    if rec.get("type") != "attachment":
        return None
    att = rec.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return None
    origin = att.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "channel" or origin.get("server") != _TG_SOURCE:
        return None
    parsed = parse_midturn_inbound(att.get("prompt"))
    if parsed is None:
        return None
    if parsed["attrs"].get("user_id") not in ALLOWED_SENDERS:
        return None
    return parsed["attrs"]


def _already_blocked_once(key):
    """Marker bounding. Returns True if we've already blocked this message.

    Any failure here returns True (=> allow), because the bounding mechanism
    failing must not become a way to block forever.
    """
    try:
        mdir = os.path.expanduser(MARKER_DIR)
        os.makedirs(mdir, exist_ok=True)
        now = time.time()
        for f in glob.glob(os.path.join(mdir, "*")):
            try:
                if now - os.path.getmtime(f) > MARKER_TTL:
                    os.remove(f)
            except OSError:
                pass
        mark = os.path.join(mdir, hashlib.sha1(key.encode("utf-8")).hexdigest())
        if os.path.exists(mark):
            try:
                os.remove(mark)     # deliberate re-stop -> let it through
            except OSError:
                pass
            return True
        open(mark, "w").close()
        return False
    except Exception:
        return True


REASON = (
    "TELEGRAM REPLY GATE — this turn was triggered by a Telegram message and is "
    "ending without calling the telegram reply tool. Your transcript is NOT visible "
    "to the sender; from their side you went silent. Send the substantive answer via "
    "the reply tool with the inbound chat_id, then end the turn. If you genuinely "
    "cannot reply (tool unavailable, or the turn truly needed no response), just end "
    "the turn again — this gate blocks only once per message and will not fire twice."
)

REASON_MIDTURN = (
    "TELEGRAM REPLY GATE — a Telegram message arrived while you were working and this "
    "turn is ending without calling the telegram reply tool after it. Your transcript "
    "is NOT visible to the sender; from their side you went silent. Send the "
    "substantive answer via the reply tool with the inbound chat_id, then end the "
    "turn. If you genuinely cannot reply (tool unavailable, or the message truly needed "
    "no response), just end the turn again — this gate blocks only once per message "
    "and will not fire twice."
)


def main():
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        allow()

    path = data.get("transcript_path") or ""
    if not path:
        # Fall back to the documented layout; fail open if we cannot construct it.
        sid, cwd = data.get("session_id"), data.get("cwd")
        if not sid or not cwd:
            allow()
        mangled = cwd.replace("/", "-")
        path = os.path.expanduser(f"~/.claude/projects/{mangled}/{sid}.jsonl")

    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        allow()

    try:
        records = list(_iter_tail_records(path))
    except Exception:
        allow()

    last_user = None
    last_mid = None
    mid_attrs = None
    for i, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        if _is_real_user_turn(rec):
            last_user = i
        else:
            attrs = _midturn_inbound(rec)
            if attrs is not None:
                last_mid, mid_attrs = i, attrs

    # type=user obliges only when anchored at the turn's START (T-5808): a real delivery
    # opens with the channel tag (129/129 live inbounds, 2026-11-01). A prompt that merely
    # QUOTES the tag mid-text (a ticket body, a rule, a pasted log) is not a telegram turn.
    user_obliges = (last_user is not None
                    and CHANNEL_RE.match(_text_of(records[last_user]).lstrip()) is not None)
    # A mid-turn record counts only in the CURRENT turn (after the last real user turn).
    # One still unanswered when the next user turn starts is dropped at the boundary
    # (fail-open); otherwise it would be re-chosen on every later unrelated Stop.
    if last_mid is not None and (last_user is None or last_mid > last_user):
        anchor, midturn = last_mid, True
    elif user_obliges:
        anchor, midturn = last_user, False
    else:
        allow()                     # no obliging telegram inbound in the tail window

    if _replied_after(records, anchor):
        allow()                     # reply already sent after the latest inbound

    if midturn:
        ident = mid_attrs.get("message_id") or hashlib.sha1(
            json.dumps(records[anchor], sort_keys=True, default=str).encode("utf-8")).hexdigest()
        key = (data.get("session_id") or "") + "|queued|" + ident + "|" + (mid_attrs.get("chat_id") or "")
        reason = REASON_MIDTURN
    else:
        key = (data.get("session_id") or "") + "|" + _text_of(records[anchor])[:2000]
        reason = REASON
    if _already_blocked_once(key):
        allow()

    print(json.dumps({"decision": "block", "reason": reason}))
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        allow()
