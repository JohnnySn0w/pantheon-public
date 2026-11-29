#!/usr/bin/env python3
"""Relay credential-proxy notify records to the operator through Orchestrator's brokered Telegram path.

The proxy account only writes value-free spool JSON.  This tool is installed separately
under Orchestrator's account; it never reads a bot token.  Successful sends consume their source
files.  Failed sends remain for retry.

Design contract (cadence SOP sop/standard/cadence-fired-remediation-design.md):
* effectiveness signal: a Telegram send succeeded;
* bound: two consecutive ineffective fires suppress further attempts, with ONE escalation
  (non-zero exit -> OnFailure) on the transition into suppression;
* state gate: while suppressed the relay re-probes (new spool entries, or 60 minutes since the
  last attempt).  A re-probe success ends the episode; a re-probe failure stays quiet (exit 0);
* every other failure (corrupt state, unreadable spool or audit, lock, state write) escalates
  once per condition, tracked by per-condition markers in the state file (a condition clears only
  after CLEAR_AFTER consecutive clean cycles, so a flapping fault does not page on every flip),
  then logs quietly;
* the relay degrades per record: a spool entry that fails read, validation or render is
  quarantined (renamed ``<name>.rejected`` inside the spool), reported once by name and reason,
  and never blocks the rest.  A rejection is not a send failure.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import stat
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


SCHEMA_NOTIFY = "pantheon-credproxy-notify/v1"
SCHEMA_STATE = "pantheon-credential-notify-relay-state/v1"
DEFAULT_SPOOL = Path("/var/lib/pantheon-credential-proxy/notify")
DEFAULT_AUDIT = Path("/var/log/pantheon-credential-proxy/audit.jsonl")
DEFAULT_STATE = Path.home() / ".local/state/pantheon/credential-notify-relay/state.json"
MAX_FILE_BYTES = 16 * 1024
MAX_AUDIT_SCAN = 8 * 1024 * 1024
MAX_FILES = 100
MAX_MESSAGE_CHARS = 3500
FAILURE_BOUND = 2
DELAYED_S = 15 * 60
REPROBE_S = 60 * 60
CLEAR_AFTER = 3          # clean cycles before an escalated condition may escalate again
MAX_LISTED = 15
REJECTED_SUFFIX = ".rejected"
# Mirrors of the producer (tools/credential_proxy.py).  The relay is not a policy gate: it must
# accept everything the proxy can emit.  tools/test_credential_notify_relay.py pins these to the
# producer's source (every plane= emit site, ASK_CAP_S, the _notify event names).
PLANES = frozenset({"data", "runs", "telegram", "github", "acquisition"})
MAX_TTL_S = 72 * 3600

_SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_REF_RE = re.compile(r"^(?:cred|tmpl):[a-z0-9][a-z0-9-]{0,47}/[a-z0-9][a-z0-9-]{0,47}\Z")
_REQ_RE = re.compile(r"^r_[0-9a-f]{32}\Z")
_GRANT_RE = re.compile(r"^g_[0-9a-f]{24}\Z")
_BASE_KEYS = {"schema", "event", "seat", "cred", "decision", "ttl_s", "reason", "ts"}
_REFLECTION_KEYS = {
    "schema", "event", "seat", "cred", "grant_id", "above_bar", "side", "plane",
    "voided_request_ids", "template", "ts",
}
_EVENT_KEYS = {
    "grant_issued": _BASE_KEYS | {"grant_id"},
    "approval_pending": _BASE_KEYS | {"request_id", "quarantined"},
    "approval_granted": _BASE_KEYS | {"request_id", "grant_id"},
    "approval_denied": _BASE_KEYS | {"request_id"},
    "value_reflected": _REFLECTION_KEYS,
}


class SourceError(Exception):
    """A failure outside one record.  ``cond`` names the condition for episode de-duplication."""

    def __init__(self, message: str, cond: str = "source") -> None:
        super().__init__(message)
        self.cond = cond


@dataclass(frozen=True)
class Entry:
    path: Path
    device: int
    inode: int
    doc: dict


@dataclass(frozen=True)
class Rejection:
    path: Path
    reason: str
    ident: tuple[int, int] | None = None


@dataclass(frozen=True)
class Delivery:
    message: str
    entries: tuple[Entry, ...] = ()
    audit_offset: int | None = None
    rejected: tuple[Rejection, ...] = ()
    notes_delivered: bool = False


def _fresh_state(audit_path: Path) -> dict:
    """First run or reset: start the audit tail at end of file, never replay history."""
    offset, identity = 0, None
    try:
        st = os.lstat(audit_path)
        if stat.S_ISREG(st.st_mode):
            offset, identity = st.st_size, f"{st.st_dev}:{st.st_ino}"
    except OSError:
        pass
    return {
        "schema": SCHEMA_STATE,
        "consecutive_failures": 0,
        "suppressed": False,
        "audit_offset": offset,
        "audit_identity": identity,
        "escalated": {},
        "notes": [f"relay started; audit tail from offset {offset}"],
        "suppressed_at": None,
        "last_attempt": None,
        "suppressed_seen": [],
        "suppressed_audit_end": 0,
        "stuck_rejected": [],
    }


def _is_num(value: object) -> bool:
    return value is None or (type(value) in (int, float))


def _load_state(path: Path) -> dict | None:
    """The state, or None when absent.  Raises SourceError for a state that cannot be trusted."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError) as exc:
        raise SourceError(f"invalid relay state: {exc}", "state_corrupt") from None
    expected = set(_fresh_state(Path("/nonexistent")))
    if (not isinstance(data, dict) or set(data) != expected or data.get("schema") != SCHEMA_STATE
            or type(data.get("consecutive_failures")) is not int or data["consecutive_failures"] < 0
            or not isinstance(data.get("suppressed"), bool)
            or type(data.get("audit_offset")) is not int or data["audit_offset"] < 0
            or (data.get("audit_identity") is not None and not isinstance(data["audit_identity"], str))
            or not isinstance(data.get("escalated"), dict)
            or not all(isinstance(k, str) and type(v) is int for k, v in data["escalated"].items())
            or not isinstance(data.get("stuck_rejected"), list)
            or not all(isinstance(n, str) for n in data["stuck_rejected"])
            or not isinstance(data.get("notes"), list)
            or not all(isinstance(n, str) for n in data["notes"])
            or not _is_num(data.get("suppressed_at")) or not _is_num(data.get("last_attempt"))
            or not isinstance(data.get("suppressed_seen"), list)
            or not all(isinstance(n, str) for n in data["suppressed_seen"])
            or type(data.get("suppressed_audit_end")) is not int):
        raise SourceError("invalid relay state schema", "state_corrupt")
    return data


def _save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        raw = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _parse_ts(value: object) -> float:
    if not isinstance(value, str) or len(value) > 40:
        raise SourceError("bad notify timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise SourceError("bad notify timestamp") from None


def _valid_doc(doc: object) -> dict:
    if not isinstance(doc, dict) or doc.get("event") not in _EVENT_KEYS:
        raise SourceError("unsupported notify event")
    event = doc["event"]
    allowed = _EVENT_KEYS[event]
    optional = {
        "approval_pending": {"quarantined"},
        "value_reflected": {"template"},
    }.get(event, set())
    required = allowed - optional
    if not required <= set(doc) or set(doc) - allowed or doc.get("schema") != SCHEMA_NOTIFY:
        raise SourceError("bad notify schema")
    if event == "value_reflected":
        grant_id = doc.get("grant_id")
        voided = doc.get("voided_request_ids")
        if (not isinstance(doc.get("seat"), str) or not _SEAT_RE.match(doc["seat"])
                or not isinstance(doc.get("cred"), str) or not _REF_RE.match(doc["cred"])
                or grant_id is not None
                and (not isinstance(grant_id, str) or not _GRANT_RE.match(grant_id))
                or doc.get("above_bar") is not True
                or doc.get("side") not in ("request", "response")
                or doc.get("plane") not in PLANES
                or not isinstance(voided, list) or len(voided) > 100
                or any(not isinstance(rid, str) or not _REQ_RE.match(rid) for rid in voided)
                or ("template" in doc
                    and (not isinstance(doc["template"], str)
                         or not _REF_RE.match(doc["template"])))):
            raise SourceError("bad reflection fields")
        _parse_ts(doc.get("ts"))
        return doc
    if (not isinstance(doc.get("seat"), str) or not _SEAT_RE.match(doc["seat"])
            or not isinstance(doc.get("cred"), str) or not _REF_RE.match(doc["cred"])
            or not isinstance(doc.get("decision"), str)
            or type(doc.get("ttl_s")) is not int or not 0 < doc["ttl_s"] <= MAX_TTL_S
            or not isinstance(doc.get("reason"), str) or not doc["reason"]
            or len(doc["reason"]) > 200
            or ("quarantined" in doc and not isinstance(doc["quarantined"], bool))):
        raise SourceError("bad notify fields")
    expected_decision = "auto" if event == "grant_issued" else "ask" if event == "approval_pending" else "operator"
    if doc["decision"] != expected_decision:
        raise SourceError("bad notify decision")
    if "request_id" in doc and (not isinstance(doc["request_id"], str) or not _REQ_RE.match(doc["request_id"])):
        raise SourceError("bad request id")
    if "grant_id" in doc and (not isinstance(doc["grant_id"], str) or not _GRANT_RE.match(doc["grant_id"])):
        raise SourceError("bad grant id")
    _parse_ts(doc.get("ts"))
    return doc


def _read_entry(path: Path) -> Entry:
    try:
        lst = os.lstat(path)
        if not stat.S_ISREG(lst.st_mode) or lst.st_size > MAX_FILE_BYTES:
            raise SourceError(f"unsafe spool entry: {path.name}")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            current = os.fstat(fd)
            if not stat.S_ISREG(current.st_mode) or current.st_size > MAX_FILE_BYTES:
                raise SourceError(f"unsafe spool entry: {path.name}")
            raw = os.read(fd, MAX_FILE_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) != current.st_size:
            raise SourceError(f"raced spool entry: {path.name}")
        doc = _valid_doc(json.loads(raw.decode("utf-8")))
    except SourceError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise SourceError(f"unreadable spool entry {path.name}: {type(exc).__name__}") from None
    return Entry(path, current.st_dev, current.st_ino, doc)


def _read_entries(spool_dir: Path) -> tuple[list[Entry], list[Rejection], list[str]]:
    """Valid entries, per-entry rejections, and every *.json name seen.  One bad entry never aborts."""
    # os.scandir raises on a missing, non-directory or unreadable spool; Path.glob swallows those
    # (Python 3.12), which would leave the relay silently blind.
    try:
        with os.scandir(spool_dir) as listing:
            paths = sorted(spool_dir / item.name for item in listing if item.name.endswith(".json"))
    except OSError as exc:
        raise SourceError(f"unreadable spool: {type(exc).__name__}: {exc}", "spool_unreadable") from None
    entries, rejections = [], []
    for path in paths[:MAX_FILES]:
        try:
            lst = os.lstat(path)
            ident: tuple[int, int] | None = (lst.st_dev, lst.st_ino)
        except FileNotFoundError:
            continue
        except OSError:
            ident = None
        try:
            entries.append(_read_entry(path))
        except SourceError as exc:
            rejections.append(Rejection(path, _safe(exc, 100), ident))
        except Exception as exc:  # noqa: BLE001 - nothing one record does may abort the cycle
            rejections.append(Rejection(path, f"read failed: {type(exc).__name__}", ident))
    return entries, rejections, [path.name for path in paths[:MAX_FILES]]


def _safe(value: object, limit: int = 200) -> str:
    """Printable, valid-UTF-8 text for any input (lone surrogates become backslash escapes)."""
    text = str(value)[:limit].encode("utf-8", "backslashreplace").decode("utf-8")
    # Cc/Cf cover C0, DEL, C1 (U+0085, U+009B) and format characters (bidi overrides and isolates,
    # zero-width): none may reach the operator's Telegram client.
    clean = "".join("" if unicodedata.category(char) in ("Cc", "Cf") else char for char in text)
    return " ".join(clean.split())


def _delay(doc: dict, now: float) -> str:
    age = max(0, int(now - _parse_ts(doc["ts"])))
    return f" [DELAYED {age // 60}m]" if age >= DELAYED_S else ""


def _pending_message(entry: Entry, now: float) -> str:
    doc = entry.doc
    rid = doc["request_id"]
    flag = ("quarantined: true (asked after a value-reflection hit; nothing is automatic until you decide)\n"
            if doc.get("quarantined") else "")
    return (
        f"CREDENTIAL APPROVAL NEEDED{_delay(doc, now)}\n"
        f"seat: {doc['seat']}\ncredential: {doc['cred']}\nTTL: {doc['ttl_s']}s\n"
        f"{flag}reason: {_safe(doc['reason'])}\nrequest: {rid}\n"
        f"OpenBao UI path: pantheon-credproxy-approvals/{rid} (set decision=approve or deny)"
    )


def _outcome_message(entry: Entry, now: float) -> str:
    doc = entry.doc
    result = "granted" if doc["event"] == "approval_granted" else "denied"
    return (f"Credential approval {result}{_delay(doc, now)}\nseat: {doc['seat']}\n"
            f"credential: {doc['cred']}\nrequest: {doc['request_id']}\nreason: {_safe(doc['reason'])}")


def _auto_message(entries: list[Entry], now: float) -> str:
    lines = [f"Credential proxy FYI: {len(entries)} automatic grants"]
    for entry in entries:
        doc = entry.doc
        lines.append(f"- {doc['seat']}: {doc['cred']}, TTL {doc['ttl_s']}s, {doc['grant_id']}"
                     f"{_delay(doc, now)} — {_safe(doc['reason'], 100)}")
    return "\n".join(lines)


def _telegram_units(message: str) -> int:
    """Telegram's text bound is measured in UTF-16 code units, not Python code points."""
    return len(message.encode("utf-16-le", "surrogatepass")) // 2


def _reflection_message(entry: Entry, now: float) -> str:
    doc = entry.doc
    grant = doc["grant_id"] or "none"
    voided = len(doc["voided_request_ids"])
    tmpl = f"\ntemplate: {doc['template']}" if doc.get("template") else ""
    return (
        f"CREDENTIAL VALUE REFLECTION{_delay(doc, now)}\n"
        f"seat: {doc['seat']}\ncredential: {doc['cred']}{tmpl}\n"
        f"plane/side: {doc['plane']}/{doc['side']}\ngrant: {grant}\n"
        f"voided pending requests: {voided}"
    )


def _audit_failures(path: Path, state: dict) -> tuple[list[dict], int, str | None, int, bool]:
    """(notify_failed rows, new offset, identity, malformed lines skipped, more to scan).

    One bounded chunk per fire.  A torn or malformed line is skipped and the offset advances,
    so no line can wedge the tail."""
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return [], state["audit_offset"], state["audit_identity"], 0, False
    except OSError as exc:
        raise SourceError(f"unreadable audit: {exc}", "audit_unreadable") from None
    try:
        if not stat.S_ISREG(lst.st_mode):
            raise SourceError("audit path is not regular", "audit_unreadable")
        identity = f"{lst.st_dev}:{lst.st_ino}"
        offset = state["audit_offset"] if state["audit_identity"] == identity else 0
        if offset > lst.st_size:
            offset = 0
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            raw = os.read(fd, MAX_AUDIT_SCAN)
        finally:
            os.close(fd)
    except SourceError:
        raise
    except OSError as exc:
        raise SourceError(f"unreadable audit: {exc}", "audit_unreadable") from None
    complete = raw.rfind(b"\n") + 1
    skipped = 0
    if complete == 0 and len(raw) >= MAX_AUDIT_SCAN:
        complete, skipped = len(raw), 1          # one line longer than the bound: skip it, never wedge
        lines: list[bytes] = []
    else:
        lines = raw[:complete].splitlines()
    failures = []
    for line in lines:
        try:
            doc = json.loads(line)
        except (UnicodeError, ValueError, RecursionError):
            skipped += 1
            continue
        if isinstance(doc, dict) and doc.get("event") == "notify_failed":
            failures.append(doc)
    return failures, offset + complete, identity, skipped, offset + complete < lst.st_size


def _rejection_message(rejections: list[Rejection]) -> str:
    lines = [f"CREDENTIAL NOTIFY RELAY: {len(rejections)} spool entries rejected and quarantined "
             f"(renamed *{REJECTED_SUFFIX} in the spool)"]
    for item in rejections[:MAX_LISTED]:
        lines.append(f"- {_safe(item.path.name, 80)}: {_safe(item.reason, 80)}")
    if len(rejections) > MAX_LISTED:
        lines.append(f"(+{len(rejections) - MAX_LISTED} more)")
    return "\n".join(lines)


def _deliveries(entries: list[Entry], failures: list[dict], audit_offset: int, skipped: int,
                now: float) -> tuple[list[Delivery], list[Rejection]]:
    """Render every record; a record that cannot be rendered is rejected, never fatal."""
    out: list[Delivery] = []
    rejects: list[Rejection] = []

    def render(entry: Entry, fn: Callable[[Entry, float], str]) -> None:
        try:
            out.append(Delivery(fn(entry, now), (entry,)))
        except Exception as exc:  # noqa: BLE001
            rejects.append(Rejection(entry.path, f"render failed: {type(exc).__name__}",
                                     (entry.device, entry.inode)))

    for entry in entries:
        if entry.doc["event"] == "value_reflected":
            render(entry, _reflection_message)
    for entry in entries:
        if entry.doc["event"] == "approval_pending":
            render(entry, _pending_message)
    for entry in entries:
        if entry.doc["event"] in ("approval_granted", "approval_denied"):
            render(entry, _outcome_message)
    batch: list[Entry] = []
    for entry in (e for e in entries if e.doc["event"] == "grant_issued"):
        try:
            candidate = batch + [entry]
            if batch and _telegram_units(_auto_message(candidate, now)) > MAX_MESSAGE_CHARS:
                out.append(Delivery(_auto_message(batch, now), tuple(batch)))
                batch = [entry]
            else:
                _auto_message([entry], now)
                batch = candidate
        except Exception as exc:  # noqa: BLE001
            rejects.append(Rejection(entry.path, f"render failed: {type(exc).__name__}",
                                     (entry.device, entry.inode)))
    if batch:
        out.append(Delivery(_auto_message(batch, now), tuple(batch)))
    skip_line = f"\naudit: {skipped} malformed line(s) skipped" if skipped else ""
    if failures:
        kinds = ", ".join(_safe(doc.get("reason", "unknown"), 40) for doc in failures[:20])
        more = f" (+{len(failures) - 20} more)" if len(failures) > 20 else ""
        out.insert(0, Delivery(f"CREDENTIAL NOTIFY SPOOL FAILURE\nfailed events: {kinds}{more}{skip_line}",
                               audit_offset=audit_offset))
    elif skipped:
        out.insert(0, Delivery(f"CREDENTIAL NOTIFY RELAY NOTICE{skip_line}", audit_offset=audit_offset))
    return out, rejects


def _consume(entry: Entry) -> None:
    try:
        current = os.lstat(entry.path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (entry.device, entry.inode):
        raise SourceError(f"spool entry changed before consume: {entry.path.name}", "consume_failed")
    entry.path.unlink()


def _quarantine(rej: Rejection) -> None:
    """Rename a rejected spool entry in place.

    Chosen over a move into the relay's state dir: the relay already needs rename/unlink rights on
    the 2770 notify-group spool to consume entries, a same-directory rename is atomic and never
    copies seat-adjacent bytes across filesystems, and the proxy owner can still see the evidence.
    Like _consume, it renames only the inode that was judged: an entry swapped since the read is
    left for the next fire to judge afresh (it may now be valid)."""
    path = rej.path
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SourceError(f"cannot quarantine {path.name}: {exc}", "quarantine_failed") from None
    if rej.ident is not None and (current.st_dev, current.st_ino) != rej.ident:
        return
    dest = path.with_name(path.name + REJECTED_SUFFIX)
    if os.path.lexists(dest):
        dest = path.with_name(f"{path.name}{REJECTED_SUFFIX}.{secrets.token_hex(3)}")
    try:
        os.rename(path, dest)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SourceError(f"cannot quarantine {path.name}: {exc}", "quarantine_failed") from None


def _episode(state: dict, state_path: Path, cond: str, message: str) -> int:
    """Escalate (exit 1) when a failure condition first appears; repeats log and exit 0.

    The markers live in the state file.  If a marker cannot be persisted (state dir unwritable)
    the relay cannot remember it escalated: that case is unrecoverable without an operator."""
    print(f"credential-notify-relay: {message}", file=sys.stderr)
    if cond in state["escalated"]:
        state["escalated"][cond] = 0
        return 0
    state["escalated"][cond] = 0
    try:
        _save_state(state_path, state)
    except OSError as exc:
        print(f"credential-notify-relay: cannot persist escalation marker: {exc}", file=sys.stderr)
    return 1


def _attach_notes(out: list[Delivery], notes: list[str]) -> list[Delivery]:
    """Notes ride the first message of the batch when they fit, else go as their own message."""
    if not out or not notes:
        return out
    block = "\n".join(f"relay: {_safe(note, 160)}" for note in notes)
    first = out[0]
    joined = f"{first.message}\n\n{block}"
    if _telegram_units(joined) <= MAX_MESSAGE_CHARS:
        return [Delivery(joined, first.entries, first.audit_offset, first.rejected, True)] + out[1:]
    return [Delivery(f"CREDENTIAL NOTIFY RELAY NOTICE\n{block}", notes_delivered=True)] + out


def _finish(state: dict, persist: Callable[[], None], problems: dict[str, str]) -> int:
    """Settle the per-condition markers for a cycle that ended without a send transition.

    A condition escalates when it first appears (exit 1).  It is forgotten only after CLEAR_AFTER
    consecutive clean cycles, so two faults that alternate escalate once each, not on every flip."""
    marks = state["escalated"]
    prior = dict(marks)
    for message in problems.values():
        print(f"credential-notify-relay: {message}", file=sys.stderr)
    for cond in list(marks):
        if cond == "send_suppressed":            # cleared only by a successful send
            continue
        if cond in problems:
            marks[cond] = 0
        else:
            marks[cond] += 1
            if marks[cond] >= CLEAR_AFTER:
                del marks[cond]
    new = []
    if not state["suppressed"]:                  # inside a suppression episode problems only log
        new = [cond for cond in problems if cond not in marks]
        for cond in new:
            marks[cond] = 0
    try:
        persist()
    except OSError:
        state["escalated"] = prior               # keep the markers so a repeat write failure stays quiet
        raise
    return 1 if new else 0


def _cycle(*, spool_dir: Path, audit_path: Path, state_path: Path, send: Callable[[str], bool],
           now: float, state: dict, writable: bool = True) -> int:
    def persist() -> None:
        if writable:
            _save_state(state_path, state)

    problems: dict[str, str] = {}
    entries: list[Entry] = []
    rejections: list[Rejection] = []
    names: list[str] = []
    try:
        entries, rejections, names = _read_entries(spool_dir)
    except SourceError as exc:
        problems[exc.cond] = str(exc)
    failures: list[dict] = []
    audit_offset, audit_identity, skipped = state["audit_offset"], state["audit_identity"], 0
    if writable:
        # With an unwritable state the offset cannot advance, so an audit alert would repeat on every
        # fire: audit-derived notices wait until the state can be written again.
        try:
            failures, audit_offset, audit_identity, skipped, _more = _audit_failures(audit_path, state)
        except SourceError as exc:
            problems.setdefault(exc.cond, str(exc))
    stuck = set(state["stuck_rejected"]) & set(names)
    state["stuck_rejected"] = sorted(stuck)
    rejections = [item for item in rejections if item.path.name not in stuck]
    deliveries, render_rejects = _deliveries(entries, failures, audit_offset, skipped, now)
    rejections += [item for item in render_rejects if item.path.name not in stuck]
    notes = list(state["notes"]) if writable else []
    if state["suppressed"]:
        if not deliveries and not rejections:
            # Nothing is left to send, so the condition that suppressed the relay is moot.
            state["escalated"].pop("send_suppressed", None)
            state.update(suppressed=False, consecutive_failures=0, suppressed_at=None,
                         suppressed_seen=[], audit_offset=audit_offset, audit_identity=audit_identity)
            return _finish(state, persist, _with_stuck(problems, stuck))
        fresh = bool(set(names) - set(state["suppressed_seen"]))
        fresh_audit = bool(failures) and audit_offset > state["suppressed_audit_end"]
        due = now - (state["last_attempt"] or 0) >= REPROBE_S
        if not (fresh or fresh_audit or due):
            return _finish(state, persist, _with_stuck(problems, stuck))
        minutes = int(max(0, now - (state["suppressed_at"] or now)) // 60)
        if os.access(spool_dir, os.W_OK | os.X_OK):
            notes.append(f"relay recovered after {minutes} min suppressed")
        else:   # the consume (unlink) will fail, so this re-probe cannot end the episode
            notes.append("send path recovered; entry consume failed, still suppressed")
        # Every attempt, successful or not, resets the freshness baseline: only entries that arrive
        # AFTER this attempt, or the hourly clock, can trigger the next one.
        state.update(last_attempt=now, suppressed_seen=list(names)[:MAX_FILES],
                     suppressed_audit_end=audit_offset)
    out = list(deliveries)
    if rejections:
        out.insert(0, Delivery(_rejection_message(rejections), rejected=tuple(rejections)))
    out = _attach_notes(out, notes)
    if not out:
        state.update(consecutive_failures=0, audit_offset=audit_offset, audit_identity=audit_identity)
        return _finish(state, persist, _with_stuck(problems, stuck))
    for delivery in out:
        try:
            effective = bool(send(_safe_message(delivery.message)))
        except Exception as exc:  # noqa: BLE001
            print(f"credential-notify-relay: send failed: {type(exc).__name__}", file=sys.stderr)
            effective = False
        if not effective:
            state["last_attempt"] = now
            state["consecutive_failures"] += 1
            if state["suppressed"]:              # a failed re-probe: same episode, no new escalation
                persist()
                return 0
            transition = state["consecutive_failures"] >= FAILURE_BOUND
            if transition:
                _enter_suppressed(state, now, names, audit_offset)
            persist()
            return 1 if transition else 0
        try:
            for entry in delivery.entries:
                _consume(entry)
        except (OSError, SourceError) as exc:
            print(f"credential-notify-relay: post-send consume failed: {exc}", file=sys.stderr)
            if state["suppressed"]:
                # Sent but not consumed during a re-probe: stay suppressed and send nothing more this
                # fire, so a stuck entry costs at most one duplicate per re-probe interval.
                persist()
                return 0
            _enter_suppressed(state, now, names, audit_offset)
            persist()
            return 1
        for rej in delivery.rejected:
            try:
                _quarantine(rej)
            except SourceError as exc:
                # Cannot rename it: remember the name so it is reported once, never re-sent, and
                # keep delivering the rest.
                stuck.add(rej.path.name)
                state["stuck_rejected"] = sorted(stuck)
                problems["quarantine_stuck"] = str(exc)
        if state["suppressed"]:                  # first success after suppression: the episode is over
            state["escalated"].pop("send_suppressed", None)
            state.update(suppressed=False, suppressed_at=None, suppressed_seen=[])
        if delivery.audit_offset is not None:
            state["audit_offset"] = delivery.audit_offset
            state["audit_identity"] = audit_identity
        if delivery.notes_delivered:
            state["notes"] = []
        state["consecutive_failures"] = 0
        persist()
    state.update(consecutive_failures=0, audit_offset=audit_offset, audit_identity=audit_identity)
    if writable:
        state["notes"] = []
    return _finish(state, persist, _with_stuck(problems, stuck))


def _with_stuck(problems: dict[str, str], stuck: set[str]) -> dict[str, str]:
    if stuck:
        problems.setdefault("quarantine_stuck",
                            f"{len(stuck)} rejected spool entries cannot be quarantined")
    return problems


def _enter_suppressed(state: dict, now: float, names: list[str], audit_end: int) -> None:
    state["escalated"]["send_suppressed"] = 0
    state.update(suppressed=True, suppressed_at=now, last_attempt=now,
                 consecutive_failures=max(state["consecutive_failures"], FAILURE_BOUND),
                 suppressed_seen=list(names)[:MAX_FILES], suppressed_audit_end=audit_end)


def _safe_message(message: str) -> str:
    return message.encode("utf-8", "backslashreplace").decode("utf-8")


def _run_cycle(*, spool_dir: Path, audit_path: Path, state_path: Path,
               send: Callable[[str], bool], now: float) -> int:
    state: dict | None = None
    try:
        try:
            state = _load_state(state_path)
        except SourceError as exc:
            aside = state_path.with_name(f"{state_path.name}.corrupt-{int(now)}")
            os.replace(state_path, aside)
            state = _fresh_state(audit_path)
            state["notes"].append(f"state was corrupt and moved aside to {aside.name}")
            return _episode(state, state_path, "state_corrupt",
                            f"{exc}; state reset, audit tail from offset {state['audit_offset']}")
        if state is None:
            state = _fresh_state(audit_path)
        write_error: OSError | None = None
        try:                                     # probe: can this fire remember anything at all?
            _save_state(state_path, state)
        except OSError as exc:
            write_error = exc
        rc = _cycle(spool_dir=spool_dir, audit_path=audit_path, state_path=state_path,
                    send=send, now=now, state=state, writable=write_error is None)
        if write_error is not None:
            # No marker can persist, so the relay cannot remember it escalated: it keeps exiting 1
            # every fire.  That is the operator-staring case.  It sends no state-write Telegram
            # (audit-derived notices are held), and valid spool entries still go out once each.
            print(f"credential-notify-relay: state write failed: {write_error}", file=sys.stderr)
            return 1
        return rc
    except OSError as exc:
        if state is None:
            print(f"credential-notify-relay: state unavailable: {exc}", file=sys.stderr)
            return 1
        return _episode(state, state_path, "state_write", f"state write failed: {exc}")


def run_once(*, spool_dir: Path, audit_path: Path, state_path: Path,
             send: Callable[[str], bool], now: float) -> int:
    """Run one serialized, bounded relay cycle; overlapping timer fires defer."""
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = state_path.with_name(f".{state_path.name}.lock")
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600)
    except OSError as exc:
        try:
            state = _load_state(state_path)
        except (OSError, SourceError):
            state = None
        if state is None:        # nowhere to hold a marker: unrecoverable without an operator
            print(f"credential-notify-relay: lock unavailable: {exc}", file=sys.stderr)
            return 1
        return _episode(state, state_path, "lock_unavailable", f"lock unavailable: {exc}")
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        return _run_cycle(spool_dir=spool_dir, audit_path=audit_path, state_path=state_path,
                          send=send, now=now)
    finally:
        os.close(lock_fd)


def _send_production(message: str) -> bool:
    try:
        from tools import usage_monitor
    except ImportError:  # direct `python3 tools/credential_notify_relay.py`
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import usage_monitor  # type: ignore[no-redef]
    return bool(usage_monitor.send_telegram(message, "credential-proxy"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deliver", action="store_true", help="perform brokered Telegram delivery")
    parser.add_argument("--spool-dir", type=Path, default=DEFAULT_SPOOL)
    parser.add_argument("--audit-path", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--state-path", type=Path, default=DEFAULT_STATE)
    args = parser.parse_args(argv)
    if not args.deliver:
        print("credential-notify-relay: refusing unflagged run; pass --deliver", file=sys.stderr)
        return 64
    return run_once(spool_dir=args.spool_dir, audit_path=args.audit_path, state_path=args.state_path,
                    send=_send_production, now=datetime.now(timezone.utc).timestamp())


if __name__ == "__main__":
    raise SystemExit(main())
