#!/usr/bin/env python3
"""Ticket claim gate: Stop hook, both runtimes (T-7249).

THE FAILURE THIS EXISTS FOR (T-7242): the operator tells a seat on Telegram to close a
ticket, the seat answers "should be closed" / "I'll leave it closed out" and never runs
ticket.py. Twice. A memory pin failed both times; this is the mechanism.

RULE: block the stop ONCE when, in the current turn, (1) an inbound OPERATOR Telegram
message names a ticket, (2) an outbound Telegram reply claims/promises a closure of it,
and (3) no state-ending ticket.py transition naming that ticket ran in a shell call.

ONE core (`detect`, pure over a normalized Turn) + two thin adapters selected by
`--runtime claude|codex`. Single file on purpose: hooks deploy as plain copies/symlinks,
so sibling imports are unsafe (see telegram-reply-gate.py).

Satisfying transitions: drop, resolve, close-action, close-noodle, retarget,
supersede-ask. claim/unclaim/block/reopen/await-merge/annotate do NOT satisfy a closure
claim. A transition that ran but FAILED still counts as ran (known follow-up).

ADVISORY => FAIL OPEN (rulebook/policies/hook-failure-direction.md): any error exits 0 and
is logged to ~/.local/state/pantheon/ticket-claim-gate/errors.jsonl, with the payload KEYS
so a live install can confirm the Codex Stop payload shape. Blocks at most once per
turn (marker + stop_hook_active). Questions and negations are not claims: a false negative
is cheap on an advisory hook, a false block on a reply that asks the operator is not.
"""
import glob
import hashlib
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

TAIL_BYTES = 512 * 1024
MARKER_TTL = 600
# the operator's chat id (instance.yaml operator_chat_id; a test pins equality).
ALLOWED_SENDERS = frozenset({"424242424"})
SATISFYING = ("close-action", "close-noodle", "drop", "resolve", "retarget", "supersede-ask")


@dataclass
class Inbound:
    text: str
    message_id: str = ""
    operator: bool = False


@dataclass
class Turn:
    inbound: list = field(default_factory=list)
    outbound: list = field(default_factory=list)
    shell: list = field(default_factory=list)


@dataclass
class Violation:
    ticket: str
    verb: str


# ------------------------------------------------------------------ core

_TID_RE = re.compile(r"(?<![\w.-])T-(\d{4})(?!\d)")
_BARE_RE = re.compile(r"(?<![\w.:/-])(\d{4})(?![\w.:%/-])")
_BARE_CTX_RE = re.compile(r"\b(?:ticket|tkt|close[ds]?|drop(?:ped)?|retire[ds]?|kill(?:ed)?|resolve[ds]?)\W+(?:\w+\W+){0,2}$", re.I)
_CLAIM_RE = re.compile(r"\b(clos(?:e|ed|es|ing)|drop(?:s|ped|ping)?|retir(?:e|ed|es|ing)|obsolete|"
                       r"supersed(?:e|ed|es|ing)|resolv(?:e|ed|es|ing))\b", re.I)
_QUESTION_RE = re.compile(r"^\W*(?:should i|shall i|want me to|do you want|would you like|can i|could i)\b", re.I)
_NEG_RE = re.compile(r"\b(?:not|never|no longer|cannot|without)\b|n't", re.I)
# A ticket referent in an id-less sentence: it / that one / this one / the [adj] ticket|item.
_REFERENT_RE = re.compile(r"\b(?:it|that one|this one|the (?:[\w-]+ ){0,2}(?:ticket|item))\b", re.I)
# Referent adjacency (referent path only; the id-proximity path is separate). A bare referent
# must sit right next to the verb: verb + it ("close it", "closed it out"), or it + copula
# (+ adverb / "should be") + verb ("it's closed", "it should be closed"), or "the [adj]
# item/ticket" within 2 tokens of the verb. A verb followed by determiner + noun
# ("dropped the lock") governs that noun, not the ticket, unless the noun is the ticket.
_VERB_THEN_IT_RE = re.compile(r"^\s+(?:it|that one|this one)\b", re.I)
_ADV = r"(?:now|already|just|also|really|probably|definitely|finally|simply)"
_IT_COPULA_RE = re.compile(
    r"\b(?:it|that one|this one)(?:['\u2019]s|\s+(?:is|was)|\s+(?:should|will|can|could|must|has|had)(?:\s+" + _ADV + r")*"
    r"(?:\s+(?:be|been|got))?)(?:\s+(?:" + _ADV + r"|be|been|got))*\s+$", re.I)
_ITEM_RE = re.compile(r"\bthe (?:[\w-]+ ){0,2}(?:ticket|item)\b", re.I)
_DET_OBJECT_RE = re.compile(r"^\s+(?:the|a|an|this|that|these|those|my|your|our|its|his|her|their|some|any)\b", re.I)
# A sentence reporting an external fact ("resolved upstream by #55", "merged") is not a closure claim.
_EXTERNAL_RE = re.compile(r"\bupstream\b|\bmerged\b|#\d+", re.I)
# Objects a closure verb commonly governs that are NOT a ticket.
_NONTICKET = frozenset("pr prs pull request requests conflict conflicts port ports socket sockets branch "
                       "branches worktree worktrees frame frames script scripts connection connections".split())
MAX_GAP = 6                      # claim verb must sit within ~6 tokens of the id/referent
_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_SEG_SPLIT_RE = re.compile(r"[;&|\n]+")
_TICKET_PY_RE = re.compile(r"ticket\.py\b(.*)", re.S)
_ID_TOKEN_RE = re.compile(r"^(?:T-)?(\d{4})$")
_QUOTE_CHARS = "\"'`\\"
_KNOWN_VERBS = frozenset(SATISFYING) | {"claim", "unclaim", "block", "reopen", "await-merge", "annotate",
                                        "addendum", "attach", "label", "file", "list", "ready", "validate"}


def id_spans(text, ticket_exists, bare_ok=True):
    """[(T-NNNN, start, end)] named in `text`. Bare 4-digit ids need an existing ticket AND
    (a leading zero OR a ticket/close word just before): years, ports, ids elsewhere pass."""
    spans = [("T-" + m.group(1), m.start(), m.end()) for m in _TID_RE.finditer(text)]
    if bare_ok:
        for m in _BARE_RE.finditer(text):
            n = m.group(1)
            if ticket_exists(n) and (n.startswith("0") or _BARE_CTX_RE.search(text[max(0, m.start() - 40):m.start()])):
                spans.append(("T-" + n, m.start(), m.end()))
    return spans


def ticket_ids(text, ticket_exists, bare_ok=True):
    return {t for t, _, _ in id_spans(text, ticket_exists, bare_ok)}


def _verb(word):
    w = word.lower()
    for stem, name in (("clos", "closed"), ("drop", "dropped"), ("retir", "retired"),
                       ("obsolete", "obsolete"), ("supersed", "superseded"), ("resolv", "resolved")):
        if w.startswith(stem):
            return name
    return w


def _skip_flags(toks, i):
    """Index of the first non-flag token; a flag's value is consumed unless it is a verb or an id."""
    while i < len(toks) and toks[i].startswith("-"):
        i += 1
        if i < len(toks) and "=" not in toks[i - 1] and not toks[i].startswith("-") \
                and toks[i] not in _KNOWN_VERBS and not _ID_TOKEN_RE.match(toks[i]):
            i += 1
    return i


def transitioned(shell):
    """Tickets named by a satisfying ticket.py transition: only the FIRST positional id after
    the verb is credited (a number inside a quoted reason or a second id is not)."""
    done = set()
    for cmd in shell:
        for seg in _SEG_SPLIT_RE.split(cmd or ""):
            m = _TICKET_PY_RE.search(seg)
            if not m:
                continue
            toks = m.group(1).split()
            i = _skip_flags([t.strip(_QUOTE_CHARS + ",;(){}[]") for t in toks], 0)
            clean = [t.strip(_QUOTE_CHARS + ",;(){}[]") for t in toks]
            if i >= len(clean) or clean[i] not in SATISFYING:
                continue
            j = _skip_flags(clean, i + 1)
            while j < len(toks):
                idm = _ID_TOKEN_RE.match(clean[j])
                if idm:
                    done.add("T-" + idm.group(1))
                    break
                if toks[j][0] in _QUOTE_CHARS:      # opening a quoted value: stop looking
                    break
                j = _skip_flags(clean, j + 1) if clean[j].startswith("-") else j + 1
    return done


def _gap(text, a, b):
    """Token count between two (start, end) spans (0 when they overlap)."""
    if a[1] <= b[0]:
        return len(text[a[1]:b[0]].split())
    if b[1] <= a[0]:
        return len(text[b[1]:a[0]].split())
    return 0


def _governs_nonticket(sent, vm):
    after = re.findall(r"[\w-]+", sent[vm.end():])[:2]
    before = re.findall(r"[\w-]+", sent[:vm.start()])[-2:]
    return any(w.lower() in _NONTICKET for w in after + before)


def _referent_adjacent(sent, vm):
    """Is a ticket referent adjacent to the claim verb `vm` in id-less `sent`? See _VERB_THEN_IT_RE."""
    after, before = sent[vm.end():], sent[:vm.start()]
    if _VERB_THEN_IT_RE.match(after):
        return True
    if _IT_COPULA_RE.search(before) and not (_DET_OBJECT_RE.match(after) and not _ITEM_RE.match(after.lstrip())):
        return True
    for im in _ITEM_RE.finditer(sent):
        if _gap(sent, (vm.start(), vm.end()), im.span()) <= 2:
            return True
    return False


def claims(outbound, named, ticket_exists):
    """{ticket: verb} for operator-named tickets that a reply sentence claims closed.

    A claim attributes to a ticket id within MAX_GAP tokens of the verb, or (id-less
    sentence) through a referent near the verb: to the ids of an earlier sentence of the
    same reply, else to the turn's operator-named ticket when there is exactly one."""
    out = {}
    for text in outbound:
        carry = set()
        for sent in _SPLIT_RE.split(text or ""):
            if not sent.strip():
                continue
            spans = id_spans(sent, ticket_exists)
            skip_sentence = sent.rstrip().endswith("?") or _QUESTION_RE.match(sent) or _EXTERNAL_RE.search(sent)
            for vm in ([] if skip_sentence else _CLAIM_RE.finditer(sent)):
                if _NEG_RE.search(sent[:vm.start()]) or _governs_nonticket(sent, vm):
                    continue
                v = (vm.start(), vm.end())
                if spans:
                    targets = {t for t, s_, e_ in spans if _gap(sent, v, (s_, e_)) <= MAX_GAP}
                else:
                    near = _referent_adjacent(sent, vm)
                    targets = (carry or (named if len(named) == 1 else set())) if near else set()
                for t in targets:
                    if t in named:
                        out.setdefault(t, _verb(vm.group(1)))
            if spans:
                carry = {t for t, _, _ in spans}
    return out


def detect(turn, ticket_exists, is_done=None):
    named = set()
    for ib in turn.inbound:
        if ib.operator:
            named |= ticket_ids(ib.text, ticket_exists)
    if not named:
        return []
    claimed = claims(turn.outbound, named, ticket_exists)
    done = transitioned(turn.shell)
    return [Violation(t, v) for t, v in sorted(claimed.items())
            if t not in done and not (is_done and is_done(t[2:]))]


# ------------------------------------------------------------- plumbing

def state_dir():
    return Path(os.path.expanduser("~/.local/state/pantheon/ticket-claim-gate"))


def log(name, **rec):
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(d / name, "a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except Exception:
        pass


def _ticket_base():
    root = os.environ.get("PANTHEON_CONFIG_ROOT")
    cands = [Path(root)] if root else []
    cands += [Path(__file__).resolve().parents[2], Path(os.path.expanduser("~/pantheon-config"))]
    return next((c for c in cands if (c / "tickets").is_dir()), None)


def make_ticket_exists():
    base = _ticket_base()

    def exists(num):
        return base is not None and bool(glob.glob(str(base / "tickets" / "*" / f"T-{num}.md")))
    return exists


def make_is_done():
    """A ticket already in tickets/done/ makes a closure claim true: no violation."""
    base = _ticket_base()

    def is_done(num):
        return base is not None and (base / "tickets" / "done" / f"T-{num}.md").is_file()
    return is_done


def iter_tail_records(path):
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > TAIL_BYTES:
            fh.seek(size - TAIL_BYTES)
            fh.readline()
        raw = fh.read()
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line:
            try:
                yield json.loads(line)
            except Exception:
                continue


def already_blocked(key):
    """True if this turn was already blocked; ANY failure returns True (=> allow)."""
    try:
        d = state_dir() / "markers"
        d.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for f in d.iterdir():
            try:
                if now - f.stat().st_mtime > MARKER_TTL:
                    f.unlink()
            except OSError:
                pass
        mark = d / hashlib.sha1(key.encode("utf-8")).hexdigest()
        if mark.exists():
            return True
        mark.touch()
        return False
    except Exception:
        return True


# ------------------------------------------------------- claude adapter

_STRICT_OPEN_RE = re.compile(r'^<channel source="plugin:telegram:telegram"([^>]*)>(.*?)(?:</channel>\s*)?$', re.S)
_ATTR_RE = re.compile(r'([A-Za-z_][\w-]*)="([^"]*)"')


def _parts(rec):
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def _text(rec):
    return "\n".join(p.get("text") or "" for p in _parts(rec) if isinstance(p, dict) and p.get("type") == "text")


def _real_user(rec):
    if rec.get("type") != "user":
        return False
    parts = _parts(rec)
    return not (parts and all(isinstance(p, dict) and p.get("type") == "tool_result" for p in parts))


def _tg_inbound(prompt):
    m = _STRICT_OPEN_RE.match((prompt or "").lstrip())
    if not m:
        return None
    attrs = dict(_ATTR_RE.findall(m.group(1)))
    return Inbound(m.group(2), attrs.get("message_id", ""), attrs.get("user_id") in ALLOWED_SENDERS)


def _is_tg_tool(name, suffixes):
    n = (name or "").lower()
    return "telegram" in n and n.endswith(suffixes)


def claude_turn(records):
    last = None
    for i, rec in enumerate(records):
        if isinstance(rec, dict) and _real_user(rec):
            last = i
    # No real user record in the tail: the turn began before the tail window (a long turn),
    # so the whole tail is the current turn. Mid-turn queued_command inbounds still count.
    start = 0 if last is None else last
    turn = Turn()
    for rec in records[start:]:
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == "user":
            ib = _tg_inbound(_text(rec)) if last is not None and rec is records[last] else None
            if ib:
                turn.inbound.append(ib)
        elif rec.get("type") == "attachment":
            att = rec.get("attachment")
            org = att.get("origin") if isinstance(att, dict) else None
            if isinstance(att, dict) and att.get("type") == "queued_command" and isinstance(org, dict) \
                    and org.get("kind") == "channel" and org.get("server") == "plugin:telegram:telegram":
                ib = _tg_inbound(att.get("prompt"))
                if ib:
                    turn.inbound.append(ib)
        elif rec.get("type") == "assistant":
            for p in _parts(rec):
                if not (isinstance(p, dict) and p.get("type") == "tool_use"):
                    continue
                inp = p.get("input") if isinstance(p.get("input"), dict) else {}
                if _is_tg_tool(p.get("name"), ("__reply", "__edit_message")):
                    turn.outbound.append(str(inp.get("text") or ""))
                elif p.get("name") == "Bash":
                    turn.shell.append(str(inp.get("command") or ""))
    return turn


# -------------------------------------------------------- codex adapter

_CODEX_IN_RE = re.compile(r"^\[inbound Telegram DM from the operator \| chat_id=(\d+) \| message_id=(\d+|\?)\]\s*(.*)", re.S)


_CODEX_SHELL_FUNCS = frozenset({"exec_command", "shell", "shell_command", "local_shell", "bash"})


def _function_call_command(arguments):
    """The shell command inside a shell-ish function_call's JSON arguments, else ''."""
    try:
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
    except Exception:
        return ""
    if not isinstance(args, dict):
        return ""
    cmd = args.get("cmd") if args.get("cmd") is not None else args.get("command")
    return " ".join(map(str, cmd)) if isinstance(cmd, list) else str(cmd or "")


def codex_turn(records):
    start = None
    for i, rec in enumerate(records):
        p = rec.get("payload") if isinstance(rec, dict) else None
        if rec.get("type") == "event_msg" and isinstance(p, dict) and p.get("type") == "task_started":
            start = i
    # No task_started in the tail: the turn began before the tail window (real rollouts keep it
    # megabytes before EOF), so the whole tail is the current turn.
    start = 0 if start is None else start
    turn = Turn()
    for rec in records[start:]:
        p = rec.get("payload") if isinstance(rec, dict) else None
        if not isinstance(p, dict):
            continue
        kind, ptype = rec.get("type"), p.get("type")
        if kind == "response_item" and ptype == "message" and p.get("role") == "user":
            for c in p.get("content") or []:
                m = _CODEX_IN_RE.match((c.get("text") or "").lstrip()) if isinstance(c, dict) else None
                if m:
                    turn.inbound.append(Inbound(m.group(3), m.group(2), m.group(1) in ALLOWED_SENDERS))
        elif kind == "response_item" and ptype == "custom_tool_call":
            turn.shell.append(str(p.get("input") or ""))
        elif kind == "response_item" and ptype == "function_call" and p.get("name") in _CODEX_SHELL_FUNCS:
            cmd = _function_call_command(p.get("arguments"))
            if cmd:
                turn.shell.append(cmd)
        elif kind == "event_msg" and ptype == "item_completed" and isinstance(p.get("item"), dict):
            item = p["item"]
            if item.get("type") == "McpToolCall" and item.get("server") == "telegram" \
                    and item.get("tool") in ("reply", "edit_message"):
                args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                turn.outbound.append(str(args.get("text") or ""))
            elif item.get("type") == "CommandExecution":
                cmd = item.get("command")
                turn.shell.append(str(cmd[-1]) if isinstance(cmd, list) and cmd else str(cmd or ""))
    return turn


def codex_path(data):
    path = data.get("transcript_path") or ""
    if path:
        return os.path.expanduser(path)
    sid = data.get("session_id")
    if sid and re.fullmatch(r"[\w-]+", str(sid)):
        hits = sorted(glob.glob(os.path.expanduser(f"~/.codex/sessions/*/*/*/rollout-*-{sid}.jsonl")))
        if hits:
            return hits[-1]
    return ""


def claude_path(data):
    path = data.get("transcript_path") or ""
    if not path and data.get("session_id") and data.get("cwd"):
        path = f"~/.claude/projects/{data['cwd'].replace('/', '-')}/{data['session_id']}.jsonl"
    return os.path.expanduser(path) if path else ""


# ------------------------------------------------------------------ main

def run(runtime, data):
    """Returns the block reason or None. Raises on internal error (main fails open)."""
    if data.get("stop_hook_active"):
        return None
    path = (codex_path if runtime == "codex" else claude_path)(data)
    if not path or not os.path.isfile(path):
        log("errors.jsonl", event="no_transcript", runtime=runtime, payload_keys=sorted(data))
        return None
    records = list(iter_tail_records(path))
    turn = (codex_turn if runtime == "codex" else claude_turn)(records)
    if turn is None or not turn.inbound:
        return None
    found = detect(turn, make_ticket_exists(), make_is_done())
    if not found:
        return None
    first = next((ib for ib in turn.inbound if ib.operator), turn.inbound[0])
    # Keyed on session + anchor inbound only (never the ticket set): one turn cannot block twice.
    key = "|".join([str(data.get("session_id") or ""), runtime, first.message_id or first.text[:200]])
    if already_blocked(key):
        return None
    v = found[0]
    reason = f"you claimed {v.verb} on {v.ticket} but no ticket.py transition ran this turn"
    log("decisions.jsonl", event="block", runtime=runtime, tickets=[x.ticket for x in found], message_id=first.message_id)
    return reason


def _print_allow(runtime):
    """The allow output: Codex expects {"continue": true}; Claude takes silence."""
    if runtime == "codex":
        print(json.dumps({"continue": True}))


def main(argv=None, stdin_text=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    runtime = argv[argv.index("--runtime") + 1] if "--runtime" in argv and argv.index("--runtime") + 1 < len(argv) else "claude"
    data = {}
    try:
        raw = sys.stdin.read() if stdin_text is None else stdin_text
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
        reason = run(runtime, data)
        if reason:
            print(json.dumps({"decision": "block", "reason": reason}))
        else:
            _print_allow(runtime)
    except Exception as exc:
        log("errors.jsonl", event="exception", runtime=runtime, error=repr(exc),
            tb=traceback.format_exc()[-800:], payload_keys=sorted(data) if isinstance(data, dict) else [])
        try:
            _print_allow(runtime)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        sys.exit(0)
