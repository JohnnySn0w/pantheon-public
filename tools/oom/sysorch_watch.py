#!/usr/bin/env python3
"""tools/oom/sysorch_watch.py — root-side, ALERT-ONLY watch on the system orchestrators (T-6418).

WHY: nothing root-side noticed when the recovery seats (recovery, watchman) were down; the operator
found out by noticing silence (Fable audit 1 F-03). Restart is NOT this tool: sysorch_restart
(T-5226, ORG-104 rule 3) owns restarts. This only detects and pages. It never restarts, kills
or starts anything.

Per system orchestrator (REUSES sysorch_restart.system_orchestrators; roles are not re-derived):
  * `systemctl is-active user@<uid>.service`;
  * the persona's tmux session exists on the account's default socket, EXACT target
    `=<session>` (a bare name prefix-matches, T-5804), session from instance.yaml
    harness_runtime roles <role>.tmux.session;
  * HELD (never alerts, counter reset) when /var/lib/pantheon/oom-hold/<persona> exists, or the
    seat is in ORG-106 deep-sleep / an OOM hold (tools/seat_state.effective_for, the shared
    predicate persona_bringup uses).

State (root-owned JSON, atomic write): consecutive failures + whether we already alerted.
ONE alert at N consecutive failures (default 3 at a 5-min timer = ~15 min, longer than
sysorch_restart's back-off so a self-healed blip never pages); ONE recovery notice on the next
pass; never re-alert while still down (one escalation per transition,
sop/standard/cadence-remediation-design.md). A missing or corrupt state file reads as EMPTY:
a fresh transition still alerts, and the worst case is one duplicate page.

Exit 0 for every check outcome, including seats down. Non-zero only on an unexpected internal
exception, so a broken watcher shows in `systemctl --failed` rather than going quiet.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

try:
    import sysorch_restart as sr
except ImportError:  # installed copy: /usr/local/sbin/pantheon_sysorch_restart.py
    import pantheon_sysorch_restart as sr  # type: ignore[no-redef]

OK, FAIL, HELD = "ok", "fail", "held"
DEFAULT_STATE = Path("/var/lib/pantheon/sysorch-watch/state.json")
DEFAULT_TOKEN_ENV = Path("/home/claude/.claude/channels/telegram/.env")
FALLBACK_CHAT_ID = 424242424  # the operator; same constant as inbox_consumer / codex_telegram_bridge
DEFAULT_THRESHOLD = 3


def _log(msg: str) -> None:
    print(f"[sysorch_watch] {msg}", file=sys.stderr, flush=True)


# --- probes ------------------------------------------------------------------

def _role_of(seat, instance: dict) -> str | None:
    for role, spec in (instance.get("roles") or {}).items():
        if sr.SYSORCH_ROLE.match(role) and isinstance(spec, dict) and spec.get("persona") == seat.persona:
            return role
    return None


def _session_of(seat, instance: dict) -> str | None:
    role = _role_of(seat, instance)
    spec = ((instance.get("harness_runtime") or {}).get("roles") or {}).get(role) or {}
    return (spec.get("tmux") or {}).get("session")


def default_held_probe(persona: str) -> bool:
    """ORG-106 deep-sleep or OOM hold, via the shared seat_state predicate. Fails open (not held)."""
    try:
        repo = os.environ.get("PANTHEON_CONFIG_DIR") or str(_default_instance().parent)
        if repo not in sys.path:
            sys.path.insert(0, repo)
        from tools import seat_state

        eff = seat_state.effective_for(persona)
        return eff.state == seat_state.STATE_DEEP_SLEEP or seat_state.SRC_OOM in eff.sources
    except Exception as exc:  # noqa: BLE001
        _log(f"seat-sleep check failed open for {persona}: {type(exc).__name__}: {exc}")
        return False


def check_seat(seat, instance, run, hold_dir: Path, held_probe) -> tuple[str, str]:
    if (Path(hold_dir) / seat.persona).exists() or held_probe(seat.persona):
        return HELD, "held on purpose"
    try:
        if run(["systemctl", "is-active", "--quiet", f"user@{seat.uid}.service"],
               capture_output=True, timeout=30).returncode != 0:
            return FAIL, f"user@{seat.uid} inactive"
        session = _session_of(seat, instance)
        if not session:
            _log(f"{seat.persona}: no tmux session in instance.yaml; session check skipped")
            return OK, ""
        if run(["runuser", "-u", seat.account, "--", "tmux", "has-session", "-t", f"={session}"],
               capture_output=True, timeout=30).returncode != 0:
            return FAIL, f"tmux session {session} missing"
    except (OSError, subprocess.SubprocessError) as exc:
        missing = getattr(exc, "filename", None)
        return FAIL, f"probe error: {type(exc).__name__}" + (f" ({missing})" if missing else "")
    return OK, ""


# --- state -------------------------------------------------------------------

def load_state(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        _log(f"state unreadable ({type(exc).__name__}); treating as empty")
        return {}


def save_state(path: Path, st: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def step(rec: dict, status: str, threshold: int) -> tuple[dict, str | None]:
    """Pure transition. Returns (new record, None | 'alert' | 'recover')."""
    fails, alerted = int(rec.get("fails", 0)), bool(rec.get("alerted", False))
    if status == FAIL:
        fails += 1
        if fails >= threshold and not alerted:
            return {"fails": fails, "alerted": alerted}, "alert"
        return {"fails": fails, "alerted": alerted}, None
    if status == HELD:
        return {"fails": 0, "alerted": False}, None  # deliberate hold: no recovery notice
    return {"fails": 0, "alerted": False}, ("recover" if alerted else None)


# --- Telegram ----------------------------------------------------------------

def _live_telegram_suppressed() -> bool:
    """Mirror of inbox_consumer._live_telegram_suppressed: tests can never hit the live API."""
    override = os.environ.get("PANTHEON_DISABLE_LIVE_TELEGRAM", "").strip().lower()
    if override in ("1", "true", "yes"):
        return True
    if override in ("0", "false", "no"):
        return False
    return "unittest" in sys.modules or "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def operator_chat_id(instance: dict) -> int:
    def find(node):
        if isinstance(node, dict):
            if "operator_chat_id" in node:
                return node["operator_chat_id"]
            for v in node.values():
                r = find(v)
                if r is not None:
                    return r
        return None
    found = find(instance)
    return int(found) if isinstance(found, int) else FALLBACK_CHAT_ID


def send_telegram(text: str, token_env: Path, chat_id: int, opener=urllib.request.urlopen) -> bool:
    if _live_telegram_suppressed():
        _log(f"test context: live telegram suppressed: {text[:60]!r}")
        return False
    token = None
    try:
        for line in Path(token_env).read_text().splitlines():
            if line.strip().startswith("TELEGRAM_BOT_TOKEN="):
                token = line.split("=", 1)[1].strip()
    except OSError:
        pass
    if not token:
        _log(f"no telegram token at {token_env}; message NOT sent")
        return False
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": text}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True
            _log(f"telegram returned {resp.status}")
    except Exception as exc:  # noqa: BLE001 -- never include str(exc): URLError text can carry the URL
        _log(f"telegram send failed: {type(exc).__name__}")
    return False


# --- orchestration -----------------------------------------------------------

def _messages(seat, reason: str, fails: int, threshold: int) -> tuple[str, str]:
    down = (f"{seat.persona.capitalize()} ({seat.account}) has been down ~{fails * 5} min: {reason}. "
            "Root watch, no auto-action; sysorch_restart owns restarts.")
    up = f"{seat.persona.capitalize()} ({seat.account}) recovered: user@{seat.uid} and its tmux session are back."
    return down, up


def run_once(*, instance, seats, run, hold_dir, state_path, threshold, dry_run, send, held_probe) -> int:
    state = load_state(state_path)
    for seat in seats:
        status, reason = check_seat(seat, instance, run, hold_dir, held_probe)
        old = state.get(seat.persona) or {}
        rec, action = step(old, status, threshold)
        down, up = _messages(seat, reason, rec["fails"], threshold)
        print(f"{seat.persona}: {status} fails={rec['fails']} {reason}".rstrip())
        if action and not dry_run:
            delivered = send(down if action == "alert" else up)
            if action == "alert":
                rec["alerted"] = bool(delivered)  # failed send: retry next tick
            else:
                rec["alerted"] = not delivered    # failed recovery notice: retry next tick
        elif action:
            print(f"  (dry-run) would send {action}")
        state[seat.persona] = rec
    if not dry_run:
        save_state(state_path, state)
    return 0


def _scrub(text: str, token_env: Path) -> str:
    """Remove the bot token from text bound for the log, whatever raised."""
    try:
        for line in Path(token_env).read_text().splitlines():
            if line.strip().startswith("TELEGRAM_BOT_TOKEN="):
                tok = line.split("=", 1)[1].strip()
                text = text.replace(tok, "<token>") if tok else text
    except OSError:
        pass
    return text


def _default_instance() -> Path:
    env = os.environ.get("PANTHEON_CONFIG_DIR")
    if env:
        return Path(env) / "instance.yaml"
    return sr.INSTANCE_YAML if sr.INSTANCE_YAML.exists() else Path("/home/claude/pantheon-config/instance.yaml")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="evaluate and print; no send, no state write")
    ap.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    ap.add_argument("--token-env", type=Path, default=DEFAULT_TOKEN_ENV)
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--instance", type=Path, default=None)
    ap.add_argument("--hold-dir", type=Path, default=sr.HOLD_DIR)
    a = ap.parse_args(argv)
    try:
        instance = sr.load_instance(a.instance or _default_instance())
        chat = operator_chat_id(instance)
        return run_once(
            instance=instance, seats=sr.system_orchestrators(instance), run=subprocess.run,
            hold_dir=a.hold_dir, state_path=a.state, threshold=a.threshold, dry_run=a.dry_run,
            send=lambda t: send_telegram(t, a.token_env, chat), held_probe=default_held_probe)
    except Exception as exc:  # noqa: BLE001 -- loud via systemctl --failed; never log the token
        _log(f"internal error: {type(exc).__name__}: {_scrub(str(exc), a.token_env)[:200]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
