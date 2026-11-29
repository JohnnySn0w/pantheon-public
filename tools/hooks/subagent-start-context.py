#!/usr/bin/env python3
"""SubagentStart hook (T-6398): dispatch-time state for typed subagents.

Static orientation already reaches a typed subagent through CLAUDE.md and its `skills:`
preloads. This injects only what no static file can carry, under 1,500 chars:
the dispatching seat (persona), the live fleet pace line, and the top of the
recent-policy digest (anything ratified since the skills were last rendered).

Probe support: when PANTHEON_ORIENTATION_PROBE_NONCE is set (live probe only), the block ends
with `Probe nonce: <value>` so the probe can prove THIS hook fired. Unset = no change.

Delivery is JSON additionalContext: plain stdout is not documented as context for
SubagentStart. FAIL SILENT: any error means no output and exit 0 — a hook bug must
never block a dispatch.
"""
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path

MAX_CHARS = 1500
DIGEST_LINES = 5
ENTRY_CHARS = 200


def _seat(cfg_tools: Path) -> str:
    account = os.environ.get("USER") or getpass.getuser()
    try:
        sys.path.insert(0, str(cfg_tools.parent))
        from tools.agent_role_map import account_persona
        return account_persona(account) or account
    except Exception:
        return account


def _pace(cfg_tools: Path) -> str:
    try:
        r = subprocess.run(["python3", str(cfg_tools / "fleet_usage_gate.py"), "orientation-line"],
                           capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _digest(cfg: Path) -> list[str]:
    try:
        lines = (cfg / "notes" / "recent-policy-changes.md").read_text().splitlines()
    except Exception:
        return []
    # entry lines only (the file opens with a title + generated-by comment), each clipped
    entries = [l for l in lines if l.startswith("- ")][:DIGEST_LINES]
    return [l if len(l) <= ENTRY_CHARS else l[:ENTRY_CHARS - 1] + "…" for l in entries]


def build(cfg: Path) -> str:
    parts = [f"Dispatched by seat: {_seat(cfg / 'tools')}."]
    pace = _pace(cfg / "tools")
    if pace:
        parts.append(pace)
    digest = _digest(cfg)
    if digest:
        parts.append("Recent policy (head of notes/recent-policy-changes.md):\n" + "\n".join(digest))
    nonce = os.environ.get("PANTHEON_ORIENTATION_PROBE_NONCE")
    text = "\n".join(parts)
    if len(text) > MAX_CHARS - 80 and nonce:   # nonce is probe-only; never let it push past the cap
        text = text[:MAX_CHARS - 80 - 1].rstrip() + "…"
    if nonce:
        text += f"\nProbe nonce: {nonce}"
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS - 1].rstrip() + "…"
    return text


def main() -> int:
    try:
        try:
            sys.stdin.read()
        except Exception:
            pass
        cfg = Path(os.environ.get("PANTHEON_CONFIG_DIR") or Path.home() / "pantheon-config")
        text = build(cfg)
        if text:
            sys.stdout.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "SubagentStart", "additionalContext": text}}))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
