#!/usr/bin/env python3
"""halted_seat_ticketer — file ONE ticket when a seat stays HALTED past 15 minutes (T-5977).

ORG-106 Decision 9: a HALTED seat (a U5 pause that halted partway) is cleared only by an
operator. Nobody is paged for a halt by design, so a seat could sit halted unnoticed. This
unattended timer tool (every 5 min, Recovery) reads the same sanitized fleet health export as
recovery_watcher (/run/pantheon-health, via recovery_watcher.load_health: no new
cross-account read) and files a ticket to role:system_orchestrator when a persona's row
says seat_state == "halted" with seat_set_age_s >= 900.

Rules
  - ONE ticket per halt episode. The open ticket per persona is tracked in
    <state-dir>/halted-seat-tickets.json ({persona: {ticket, filed_at}}). A lost state file
    cannot double-file: an open repo ticket labelled halted-seat + seat:<persona> is adopted.
  - When the persona is no longer halted in a FRESH export, its ticket is resolved
    ("halt cleared at <ts>") and dropped from state. A ticket still in inbox cannot be
    resolved (resolve is active-only), so it is `ticket.py drop`ped (lands in done/, never
    left open for the inbox consumer to deliver as stale work). A halt whose
    set time is later than the ticket's filing is a NEW episode (the old one cleared and
    re-halted between two fires).
  - An export that is stale/missing its heartbeat, an unparseable persona row, or a stale
    persona row is UNKNOWN, never "cleared": no file, no resolve, state kept.
    recovery_watcher already pages on a stale export, so that case exits 0 here.
  - One run at a time: a non-blocking flock on <state-dir>/halted-seat-tickets.lock is held
    for the whole (non-dry) run; a busy lock logs and exits 0.
  - Never pages or messages anyone; ticket.py is the only side effect.

Auto-commit cron contract (sop/standard/auto-commit-cron-default-safe-contract.md):
    python3 tools/halted_seat_ticketer.py --commit-prod         # real run (the systemd unit)
    python3 tools/halted_seat_ticketer.py --dry-run             # report only
    python3 tools/halted_seat_ticketer.py --repo-root /tmp/x    # real work, tmp target
  No mode flag (or --commit-prod with a safe flag) refuses with exit 64.

Exit codes: 0 ok (incl. stale export skipped), 1 run failure (ticket.py / state write; the
unit's OnFailure pages Recovery), 2 config fault (health dir unreadable, persona set
unloadable), 64 contract refusal.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Make `from tools.X import Y` work whether invoked as `python3 tools/foo.py`
# or `python3 -m tools.foo`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import recovery_watcher as rw  # noqa: E402
from tools import seat_state  # noqa: E402

HALTED_MIN_AGE_S = 900  # ORG-106 / T-5977: 15 minutes
STATE_NAME = "halted-seat-tickets.json"
LOCK_NAME = "halted-seat-tickets.lock"
HALTED_LABEL = "halted-seat"
FILER_NAME = "halted_seat_ticketer"
CLEARED_MARK = "halt cleared at"
TICKET_TIMEOUT_S = 120
_TICKET_ID_RE = re.compile(r"\bT-\d{4,}\b")


class TicketCliError(RuntimeError):
    pass


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_state_file() -> Path:
    base = os.environ.get("PANTHEON_STATE_DIR")
    root = Path(base) if base else Path.home() / ".local/state/pantheon"
    return root / STATE_NAME


def load_state(path: Path) -> dict:
    """{persona: {ticket, filed_at}}; a missing/corrupt file is the empty state (the repo
    scan then adopts any open ticket, so a lost file never double-files)."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    return {p: v for p, v in doc.items()
            if isinstance(p, str) and isinstance(v, dict) and isinstance(v.get("ticket"), str)
            and isinstance(v.get("filed_at"), int)}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _ticket_files(repo_root: Path, states=("inbox", "active")):
    for state in states:
        d = repo_root / "tickets" / state
        if d.is_dir():
            for path in sorted(d.glob("T-*.md")):
                yield state, path


def locate_ticket(tid: str, repo_root: Path) -> str | None:
    """'inbox' | 'active' | None (done, or not found)."""
    for state, path in _ticket_files(repo_root):
        if path.stem == tid:
            return state
    return None


def open_repo_ticket(persona: str, repo_root: Path) -> str | None:
    """An OPEN halted-seat ticket for `persona` from the repo (the lost-state guard). A
    ticket already annotated as cleared belongs to a past episode and is not adopted."""
    from tools.ticket import TicketError, parse_ticket

    want = {HALTED_LABEL, f"seat:{persona}"}
    for _state, path in _ticket_files(repo_root):
        try:
            ticket = parse_ticket(path)
        except TicketError:
            continue
        labels = ticket.fields.get("labels") or []
        if isinstance(labels, list) and want <= set(labels) and CLEARED_MARK not in ticket.body:
            return str(ticket.fields.get("id", path.stem))
    return None


def _ticket_cmd(repo_root: Path, *args: str) -> str:
    """Run tools/ticket.py in `repo_root`; stdout on success, TicketCliError otherwise."""
    cmd = [sys.executable, str(repo_root / "tools" / "ticket.py"), *args]
    try:
        res = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True,
                             timeout=TICKET_TIMEOUT_S)
    except (subprocess.SubprocessError, OSError) as exc:
        raise TicketCliError(f"ticket.py {args[0]} failed: {exc}") from exc
    if res.returncode != 0:
        raise TicketCliError(f"ticket.py {args[0]} exited {res.returncode}: "
                             f"{(res.stderr or res.stdout).strip()}")
    return res.stdout + res.stderr


_ROLLBACK_PREFIX = "python3 -m tools.germinate rollback --run "


def _rollback_line(rec: dict) -> str:
    """T-6707 N4: the explicit rollback command, ONLY if it is exactly the one derived from a valid run id
    (the export already derives it; this re-checks), and BEFORE any record text. Else a fixed line."""
    cmd = rec.get("rollback_cmd")
    if (type(cmd) is str and cmd.startswith(_ROLLBACK_PREFIX)
            and seat_state.is_valid_run_id(cmd[len(_ROLLBACK_PREFIX):])):
        return f"Roll the run back with: {seat_state.halted_rollback_cmd(cmd[len(_ROLLBACK_PREFIX):])}\n\n"
    return "Rollback command: see the seat-state record (`harness <persona> status`).\n\n"


def _ask(persona: str, rec: dict, now: float) -> str:
    age = rec["seat_set_age_s"]
    return (
        f"Seat {persona} has been HALTED for {age}s (~{age // 60} min; halted since "
        f"{_iso(now - age)}), past the {HALTED_MIN_AGE_S // 60}-minute line.\n\n"
        f"{_rollback_line(rec)}"
        f"- {seat_state.holder_text(rec.get('seat_owner'), rec.get('seat_reason') or 'none recorded')}\n"
        f"- age: {age}s\n\n"
        "A HALTED record (a U5 pause that halted partway) is cleared only by an operator "
        "(ORG-106 Decision 9). Roll the run back, then:\n"
        f"  harness {persona} wake --clear-halted --reason \"<why>\"\n"
        "which is refused unless the run is ROLLED_BACK (or --force). "
        "This ticket resolves itself when the export shows the halt cleared."
    )


def file_ticket(persona: str, rec: dict, now: float, repo_root: Path) -> str:
    cmd = [
        "file",
        "--automated-filer", FILER_NAME,  # T-5678: ORG-105 gate, non-interactive
        "--requester", "recovery",
        "--target", "role:system_orchestrator",
        "--title", f"Seat {persona} HALTED for over {HALTED_MIN_AGE_S // 60} min",
        "--labels", f"org-106,{HALTED_LABEL},seat:{persona}",
        "--project-id", "null",
        "--nearest-intent-ref", "maintenance:harness/halted-seat",
        "--ask", _ask(persona, rec, now),
        "--serves", "a halted seat does not sit unnoticed until someone happens to look",
    ]
    out = _ticket_cmd(repo_root, *cmd)
    m = _TICKET_ID_RE.search(out)
    if not m:
        raise TicketCliError(f"ticket.py file printed no ticket id: {out.strip()!r}")
    return m.group(0)


def clear_ticket(tid: str, persona: str, now: float, repo_root: Path) -> str:
    """Close the ticket for a cleared halt. Returns what happened: "resolved" (active),
    "dropped" (still in inbox: resolve is active-only, and an open inbox ticket would be
    delivered as stale work) or "already closed" (done/ or gone: nothing to do)."""
    note = f"{CLEARED_MARK} {_iso(now)} (seat {persona} is no longer halted in the health export)"
    where = locate_ticket(tid, repo_root)
    if where == "active":
        _ticket_cmd(repo_root, "resolve", tid, "--with", note)
        return "resolved"
    if where == "inbox":
        _ticket_cmd(repo_root, "drop", tid, "--dropped-reason", note)
        return "dropped"
    return "already closed"


def _stale(at: int | None, now: float) -> bool:
    return at is None or now - at > rw.EXPORT_STALE_S or at - now > rw.EXPORT_FUTURE_SKEW_S


def run(*, health_dir: Path, state_file: Path, repo_root: Path, now: float,
        personas: frozenset[str], out, dry_run: bool = False) -> int:
    """One pass. A real run holds a non-blocking flock for its whole length (the state file
    is read-modify-write and ticket.py is slow); a dry run writes nothing, so takes none."""
    if dry_run:
        return _run(health_dir=health_dir, state_file=state_file, repo_root=repo_root, now=now,
                    personas=personas, out=out, dry_run=True)
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        lock = open(state_file.with_name(LOCK_NAME), "a")
    except OSError as exc:
        print(f"halted_seat_ticketer: cannot open run lock: {exc}", file=sys.stderr)
        return 1
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("halted_seat_ticketer: another run is in progress; skipped", file=out)
            return 0
        return _run(health_dir=health_dir, state_file=state_file, repo_root=repo_root, now=now,
                    personas=personas, out=out, dry_run=False)


def _run(*, health_dir: Path, state_file: Path, repo_root: Path, now: float,
         personas: frozenset[str], out, dry_run: bool) -> int:
    def log(msg: str) -> None:
        print(f"halted_seat_ticketer: {msg}", file=out)

    try:
        os.listdir(health_dir)
    except OSError as exc:
        print(f"halted_seat_ticketer: health dir unreadable: {exc}", file=sys.stderr)
        return 2
    records, _invalid, exporter_at = rw.load_health(health_dir, personas)
    if _stale(exporter_at, now):
        log("export stale; skipped (recovery_watcher owns that alert)")
        return 0
    fresh = {p: r for p, r in records.items() if not _stale(r["exported_at"], now)}

    state = load_state(state_file)
    failed = False
    changed = False

    # 1. Clear: only a FRESH, parseable row (or a persona absent with no file) is evidence.
    for persona in sorted(state):
        entry = state[persona]
        rec = fresh.get(persona)
        if rec is None and persona in records:
            log(f"{persona}: row stale; ticket {entry['ticket']} kept")
            continue
        if rec is None and (health_dir / f"{persona}.json").exists():
            log(f"{persona}: row unparseable; ticket {entry['ticket']} kept")
            continue
        age = rec["seat_set_age_s"] if rec else None
        still_halted = rec is not None and rec["seat_state"] == "halted"
        new_episode = still_halted and age is not None and now - age > entry["filed_at"]
        if still_halted and not new_episode:
            continue
        if dry_run:
            log(f"would clear {entry['ticket']} for {persona}")
            continue
        try:
            outcome = clear_ticket(entry["ticket"], persona, now, repo_root)
        except TicketCliError as exc:
            print(f"halted_seat_ticketer: {exc}", file=sys.stderr)
            failed = True
            continue
        log(f"{persona}: cleared; {outcome} {entry['ticket']}")
        del state[persona]
        changed = True

    # 2. File: halted >= 15 min with no ticket for this episode.
    for persona in sorted(fresh):
        rec = fresh[persona]
        if rec["seat_state"] != "halted" or persona in state:
            continue
        age = rec["seat_set_age_s"]
        if age is None:
            log(f"{persona}: halted but seat_set_age_s is null; not eligible")
            continue
        if age < HALTED_MIN_AGE_S:
            log(f"{persona}: halted {age}s < {HALTED_MIN_AGE_S}s; waiting")
            continue
        if dry_run:
            log(f"would file a ticket for {persona} (halted {age}s)")
            continue
        try:
            tid = open_repo_ticket(persona, repo_root)
            if tid:
                log(f"{persona}: adopted open ticket {tid}")
            else:
                tid = file_ticket(persona, rec, now, repo_root)
                log(f"{persona}: filed {tid} (halted {age}s)")
        except TicketCliError as exc:
            print(f"halted_seat_ticketer: {exc}", file=sys.stderr)
            failed = True
            continue
        state[persona] = {"ticket": tid, "filed_at": int(now)}
        changed = True

    if changed and not dry_run:
        try:
            save_state(state_file, state)
        except OSError as exc:
            print(f"halted_seat_ticketer: state write failed: {exc}", file=sys.stderr)
            return 1
    return 1 if failed else 0


def _enforce_default_safe(args: argparse.Namespace) -> int | None:
    safe_explicit = args.dry_run or args.repo_root is not None
    if args.commit_prod and safe_explicit:
        print("ERROR: --commit-prod conflicts with a safe-mode flag (--dry-run / --repo-root).",
              file=sys.stderr)
        return 64
    if not args.commit_prod and not safe_explicit:
        print("ERROR: refusing to run without explicit mode. Pass one of:\n"
              "  --commit-prod         file/resolve tickets in the real repo (systemd unit)\n"
              "  --dry-run             report only, no side effects\n"
              "  --repo-root <dir>     real work against a tmp repo",
              file=sys.stderr)
        return 64
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--commit-prod", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--repo-root", type=Path, default=None, help="tmp-target: repo to file tickets in")
    ap.add_argument("--health-dir", type=Path, default=rw.DEFAULT_HEALTH_DIR)
    ap.add_argument("--state-dir", type=Path, default=None)
    args = ap.parse_args(argv)
    refusal = _enforce_default_safe(args)
    if refusal is not None:
        return refusal
    try:
        personas = rw.known_personas()
    except Exception as exc:  # noqa: BLE001 - fail-closed: an unloadable set is a config fault
        print(f"halted_seat_ticketer: persona set unloadable: {exc}", file=sys.stderr)
        return 2
    state_file = args.state_dir / STATE_NAME if args.state_dir else default_state_file()
    return run(health_dir=args.health_dir, state_file=state_file,
               repo_root=args.repo_root or REPO_ROOT, now=time.time(), personas=personas,
               out=sys.stdout, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
