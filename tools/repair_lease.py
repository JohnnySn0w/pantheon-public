#!/usr/bin/env python3
"""repair_lease — hold the codex-recovery repair lease around a Recovery-side repair (T-6457).

WHY. The broker (/usr/local/sbin/codex-recovery) arbitrates repairs on a seat between Recovery
(REPAIR_WITHOUT_LEASE). This module is the ONE wrapper every Recovery-side automated repair of another
seat goes through: Recovery takes `lease acquire <target>` BEFORE the act (so before any
`sudo -u <target>` hop, which the target cannot take for itself) and releases after.

SEMANTICS (exit-code contract for the CLI / run()):
  target account not in the broker manifest  -> run the act, no broker call.
  acquire executed                           -> run the act, ALWAYS release, return the act's rc.
  refused "lease on X held by U until T"     -> DO NOT run the act; log LEASE_HELD_BY_OTHER with
                                                holder + until; return HELD_BY_OTHER_RC (75,
                                                EX_TEMPFAIL). Another repair is in flight; the
                                                caller's normal retry/cadence handles it.
  any other refusal, broker missing, sudo    -> fail OPEN: run the act, log LEASE_FAIL_OPEN.
  failure, timeout, unparseable reply
  The act's own rc is passed through, and handoff_and_restart.sh itself exits 75 by design (ORG-106
  deep-sleep, nothing touched), so an rc of 75 is NOT by itself "held by another". The discriminator
  is the LEASE_HELD_BY_OTHER line this module logs (journal / OnFailure mail) -- it is only ever
  written when the act was not run. A caller that must tell the two apart reads that line.

SIGNALS. The CLI (main) maps SIGTERM and SIGHUP to SystemExit(143), so `finally` releases the lease
when a detached unit is stopped or hits RuntimeMaxSec. The act is spawned with Popen and waited on;
this module never signals or kills it (systemd's stop signals the whole cgroup, so the child gets
the signal itself). The library entry points (run/leased) install no handlers: the in-process
monitors own their own signal disposition.

AUDIT PAIRING. lease_audit pairs a Recovery `sudo -u <target>` event with a lease interval
[acquire_ts, release_ts + 1) held by agent-recovery; renewals extend it. The act (and so its sudo
hop) always runs strictly inside acquire..release here.

TTL AND THE HOLD CAP. The broker TTL is 900s. A long act (handoff_and_restart.sh: up to a 600s ack
wait plus restart, its own wall-clock watchdog is 1800s) is covered by a heartbeat that re-acquires
(= renews) every HEARTBEAT_S. Renewal is BOUNDED: past `max_hold` the heartbeat stops renewing,
logs a loud LEASE_HOLD_CAP line, and the lease lapses at its TTL. The child is NEVER killed. A hung
act must not be able to keep a lease alive forever (it would lock the recovery seat out of
recovering a dark Recovery). Caps:
  DEFAULT_MAX_HOLD_S = 1860  the wrapped script's wall-clock watchdog (1800) + 60s margin.
  SELF_MAX_HOLD_S    = 600   Recovery's OWN account (agent-recovery): the sudo-less hop through the kill
                             is the graceful ack wait (ACK_TIMEOUT 600s) or 1-3 min on the
                             force/skip-ack path, so renew no longer than that; a hung self restart
                             lets the lease lapse within one TTL of the last renewal.
  SHORT_MAX_HOLD_S   = 120   single keystroke sends (in-process leased()).

Never calls anything but `sudo -n /usr/local/sbin/codex-recovery lease {acquire,release} <key>`.
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

BROKER_BIN = "/usr/local/sbin/codex-recovery"
MANIFEST_PATH = Path("/etc/codex-recovery/manifest.json")
RECOVERY_ACCOUNT = "agent-recovery"

HELD_BY_OTHER_RC = 75
BROKER_TIMEOUT_S = 20
HEARTBEAT_JOIN_S = BROKER_TIMEOUT_S + 1  # outlasts a renew already in flight (N3)
HEARTBEAT_S = 300
DEFAULT_MAX_HOLD_S = 1860
SELF_MAX_HOLD_S = 600
SHORT_MAX_HOLD_S = 120

NOT_TARGET = "NOT_TARGET"
ACQUIRED = "ACQUIRED"
HELD_BY_OTHER = "HELD_BY_OTHER"
FAIL_OPEN = "FAIL_OPEN"

_HELD_RE = re.compile(r"held by (\S+) until (\S+)")


def _log(msg: str) -> None:
    print(f"repair_lease: {msg}", file=sys.stderr, flush=True)


def manifest_keys(path: Path | None = None) -> dict[str, str]:
    """account -> broker target key, read fresh on every call (never cached or hardcoded).
    Unreadable/invalid manifest -> {} (every account is then a non-target: no broker call)."""
    try:
        raw = json.loads(Path(path or MANIFEST_PATH).read_text())
        return {spec["account"]: key for key, spec in raw["targets"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def default_max_hold(account: str, own_account: str | None = None) -> int:
    own = own_account if own_account is not None else getpass.getuser()
    return SELF_MAX_HOLD_S if account == own else DEFAULT_MAX_HOLD_S


@dataclass
class BrokerReply:
    kind: str  # "executed" | "held" | "error"
    detail: str = ""
    holder: str = ""
    until: str = ""


def _broker(op: str, key: str) -> BrokerReply:
    argv = ["sudo", "-n", BROKER_BIN, "lease", op, key]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=BROKER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        return BrokerReply("error", f"broker unavailable: {exc!r}")
    out = (r.stdout or "").strip().splitlines()
    try:
        reply = json.loads(out[-1]) if out else None
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or "outcome" not in reply:
        return BrokerReply("error", f"no parseable broker reply (rc={r.returncode})")
    detail = str(reply.get("detail", ""))
    if reply["outcome"] == "executed":
        return BrokerReply("executed", detail)
    m = _HELD_RE.search(detail)
    if m:
        return BrokerReply("held", detail, m.group(1), m.group(2))
    return BrokerReply("error", f"refused: {detail}")


@dataclass
class Lease:
    status: str
    account: str
    key: str = ""
    holder: str = ""
    until: str = ""
    detail: str = ""


def _heartbeat_loop(stop: threading.Event, key: str, account: str, interval: float, max_hold: float,
                    clock: Callable[[], float], wait: Callable[[threading.Event, float], bool],
                    started: float) -> None:
    while not wait(stop, interval):
        elapsed = clock() - started
        if elapsed >= max_hold:
            _log(f"LEASE_HOLD_CAP account={account} target={key} held={int(elapsed)}s cap={int(max_hold)}s "
                 "-- no longer renewing; lease lapses at its TTL; child NOT killed")
            return
        r = _broker("acquire", key)
        if r.kind == "held":  # someone else took it after a lapse: stop, do not fight
            _log(f"LEASE_RENEW_LOST account={account} target={key} holder={r.holder} until={r.until}")
            return
        if r.kind != "executed":
            _log(f"LEASE_RENEW_FAILED account={account} target={key} {r.detail}")


def _default_wait(stop: threading.Event, timeout: float) -> bool:
    return stop.wait(timeout)


@contextlib.contextmanager
def leased(account: str, *, max_hold: float | None = None, heartbeat: float | None = HEARTBEAT_S,
           clock: Callable[[], float] = time.monotonic,
           wait: Callable[[threading.Event, float], bool] = _default_wait) -> Iterator[Lease]:
    """Hold the repair lease on `account` (if it is a broker target) for the with-block. The block
    must check `lease.status`: on HELD_BY_OTHER it must NOT perform the act."""
    key = manifest_keys().get(account)
    if key is None:
        yield Lease(NOT_TARGET, account)
        return
    r = _broker("acquire", key)
    if r.kind == "held":
        _log(f"LEASE_HELD_BY_OTHER account={account} target={key} holder={r.holder} until={r.until} "
             f"act_not_run rc={HELD_BY_OTHER_RC} (another repair is in flight)")
        yield Lease(HELD_BY_OTHER, account, key, r.holder, r.until, r.detail)
        return
    if r.kind != "executed":
        _log(f"LEASE_FAIL_OPEN account={account} target={key} running act without lease: {r.detail}")
        yield Lease(FAIL_OPEN, account, key, detail=r.detail)
        return
    _log(f"LEASE_ACQUIRED account={account} target={key} {r.detail}")
    cap = default_max_hold(account) if max_hold is None else max_hold
    stop = threading.Event()
    thread = None
    if heartbeat:
        thread = threading.Thread(
            target=_heartbeat_loop, daemon=True,
            args=(stop, key, account, heartbeat, cap, clock, wait, clock()))
        thread.start()
    try:
        yield Lease(ACQUIRED, account, key, detail=r.detail)
    finally:
        stop.set()
        if thread is not None:
            # Join for longer than one broker call: a renew already in flight must finish BEFORE the
            # release, or it would re-take the lease after we let go.
            thread.join(timeout=HEARTBEAT_JOIN_S)
        rel = _broker("release", key)
        if rel.kind == "executed":
            _log(f"LEASE_RELEASED account={account} target={key}")
        else:
            _log(f"LEASE_RELEASE_FAILED account={account} target={key} {rel.detail} (lapses at TTL)")


def run(account: str, argv: list[str], *, max_hold: float | None = None,
        heartbeat: float | None = HEARTBEAT_S, clock: Callable[[], float] = time.monotonic,
        wait: Callable[[threading.Event, float], bool] = _default_wait) -> int:
    """Run `argv` under the repair lease on `account`. Returns the act's rc, or HELD_BY_OTHER_RC
    (act not run). The child is waited on, never killed, even past the hold cap."""
    with leased(account, max_hold=max_hold, heartbeat=heartbeat, clock=clock, wait=wait) as lease:
        if lease.status == HELD_BY_OTHER:
            return HELD_BY_OTHER_RC
        try:
            proc = subprocess.Popen(argv)
        except OSError as exc:
            _log(f"act failed to start: {exc!r}")
            return 127
        # Waited on, never killed here: a SystemExit from the signal handler propagates out of
        # wait(), `leased` releases, and the child is left to the signal systemd sends the cgroup.
        return proc.wait()


def wrap_argv(account: str, argv: list[str], *, max_hold: int | None = None) -> list[str]:
    """`argv` prefixed with the CLI wrapper, for argv-based dispatch (incl. `systemd-run -- ...`).
    The lease is taken by whoever runs the wrapper (Recovery) BEFORE `argv` (e.g. `sudo -u X ...`) runs."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "run", "--account", account]
    if max_hold is not None:
        cmd += ["--max-hold", str(int(max_hold))]
    return cmd + ["--"] + list(argv)


def _exit_on_signal(signum: int, frame) -> None:
    raise SystemExit(128 + signum)  # 143 for SIGTERM; unwinds through `finally` -> release


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="run a command under the codex-recovery repair lease")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("--account", required=True)
    p.add_argument("--max-hold", type=int, default=None, help="seconds; default per account (see module doc)")
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("no command given after --")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)
    return run(args.account, command, max_hold=args.max_hold)


if __name__ == "__main__":
    sys.exit(main())
