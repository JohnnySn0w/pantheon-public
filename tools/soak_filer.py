#!/usr/bin/env python3
"""Pantheon suite-health soak filer (T-0991 option b / T-0992).

Monthly timer entrypoint that files ONE per-account suite-health soak ticket to
each Pantheon agent (specialist, orchestrator, recovery). Each filed ticket instructs that
agent's OWN session to run its tools-suite leg with tools/soak_leg.py (T-3393) and
resolve with its SOAK LEG summary line — decentralizing execution so no cross-account sudo
is needed (T-0991 item-2 decision: option (b), per-account self-run; the
all-accounts soak grew out of the T-0884 / ORG-025 watch-dispatch cutover).

This file is the due-detector + ticket-filer ONLY: it runs NO test suite itself.
The receiving agent's in-session run + resolve is the execution leg.

Design notes (from the T-0992 pre-implementation review):
  - Files via subprocess to `tools/ticket.py file` (reusing watch_runner's
    transient-retry kernel `_invoke_ticket_file`) — NEVER re-implements ID
    allocation, commit, push, or the HERMES byte-sequence guard; those all live
    inside `ticket.py file` and run for us. One file-invocation = one commit+push.
  - Idempotency scans inbox/ AND active/ (NOT done/; `blocked/` was retired per
    ORG-019). A claimed-but-unresolved soak ticket lives in active/, so an
    inbox-only scan would refile a duplicate every cycle — the failure this
    guards against. Match on the frontmatter LABEL (not a free-text substring).
  - No `--intent` (it is target=operator-specific; ticket.py hard-errors otherwise).

CLI:
    python3 tools/soak_filer.py --file-soak-tickets   # monthly timer entrypoint
    python3 tools/soak_filer.py --dry-run             # print decisions; no side effects
    python3 tools/soak_filer.py --force               # bypass idempotency (supervised first-fire)
    python3 tools/soak_filer.py --repo-root <path>    # tmp-target for integration smoke

Default-safe contract (T-0261, sop/standard/auto-commit-cron-default-safe-contract.md):
refuses to run without an explicit mode.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Reuse the proven ticket-file invoker (transient-retry kernel) + the frontmatter
# parser rather than re-implementing them — one source of truth.
from tools.ticket import parse_ticket  # noqa: E402
from tools.watch_runner import _invoke_ticket_file  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
TICKET_BIN = REPO_ROOT / "tools" / "ticket.py"

# The three always-on agent accounts each run their own suite leg.
SOAK_AGENTS = ("specialist", "orchestrator", "recovery")

# Idempotency marker: a frontmatter label unique to auto-filed soak legs. The
# scan matches on label membership (robust), NOT a free-text body substring (a
# comment mentioning the token would falsely suppress filing).
SOAK_LABEL = "suite-health-soak-auto"
SOAK_LABELS_CSV = "suite-health,soak,suite-health-soak-auto,infra"

# The leg runner the receiving agent runs (T-3393). tools/soak_leg.py builds or
# reuses a venv on CI's exact pins (parsed from ci.yml), runs `pytest tools/` the
# way CI does, with PANTHEON_DISABLE_LIVE_TELEGRAM=1 set for it (MANDATORY:
# without it the full suite leaks alerts via the send-keys-to-pane path), then
# CI's shell-suite outcome check, and prints one SOAK LEG summary line. It
# replaced the bare system-python unittest discover, whose pytest-absent red on
# some accounts was the last structural class.
SOAK_INVOCATION = "python3 tools/soak_leg.py"

# States whose presence means a prior soak leg is still UNRESOLVED. done/ is
# excluded (resolved); blocked/ does not exist (ORG-019 retired it).
UNRESOLVED_STATES = ("inbox", "active")


# ---------------------------------------------------------------------------
# Idempotency scan.
# ---------------------------------------------------------------------------


def unresolved_soak_for(agent: str, repo_root: Path | None = None) -> str | None:
    """Return the filename of an unresolved auto-soak ticket targeting `agent`,
    else None. "Unresolved" = present in tickets/inbox/ or tickets/active/ (NOT
    done/). Matches SOAK_LABEL in labels AND the subject seat: `subject:<agent>`
    label (T-5239), or — legacy — frontmatter target == agent / the leg title.

    Mirrors inbox_consumer._list_auto_delivered_unresolved_for_agent's
    inbox+active scan model — deliberately NOT knowledge_sweep's inbox-only
    pending check, which would miss a claimed (active/) soak leg and refile a
    duplicate. Per-agent: filing for specialist is not suppressed by recovery's unresolved
    leg. Fail-open: an unparseable ticket file is skipped, not fatal.
    """
    root = repo_root or REPO_ROOT
    tickets = root / "tickets"
    for state in UNRESOLVED_STATES:
        d = tickets / state
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            try:
                t = parse_ticket(p)
            except Exception:
                continue
            labels = t.fields.get("labels") or []
            if SOAK_LABEL not in labels:
                continue
            # T-5239: the leg's SUBJECT seat is the `subject:<agent>` label (a target is
            # now a role pool shared by several seats). Also match the legacy persona
            # target and the title for legs filed/re-pooled before the label existed.
            if (
                f"subject:{agent}" in labels
                or t.fields.get("target") == agent
                or f"soak leg \u2014 {agent} (" in str(getattr(t, "title", "") or "")
            ):
                return p.name
    return None


# ---------------------------------------------------------------------------
# Per-account ticket body.
# ---------------------------------------------------------------------------


def soak_target(agent: str) -> str:
    """Pool-role `--target` for `agent`'s soak leg (T-5239; see file_soak_tickets)."""
    from tools.agent_role_map import persona_pool_role
    role = persona_pool_role(agent)
    if not role:
        raise ValueError(f"no pool role for soak agent {agent!r}")
    return f"role:{role}"


def _build_ask(agent: str) -> str:
    return (
        f"SUBJECT SEAT: `{agent}` (label `subject:{agent}` - descriptive only; this "
        f"ticket is routed to a role pool, so run the leg on the `{agent}` account/"
        f"checkout it measures).\n\n"
        f"Suite-health soak leg for the `{agent}` account — standing all-accounts "
        f"soak (T-0991/T-0992 option b: each account runs its OWN leg, no "
        f"cross-account sudo).\n\n"
        f"From the repo root, run the leg runner:\n"
        f"    {SOAK_INVOCATION}\n\n"
        f"It fetches origin and soaks a fresh detached worktree of origin/main (not "
        f"your live checkout, whose seat state can redden canonical-path tests), "
        f"builds or reuses a venv at ~/.cache/pantheon/soak-venv on CI's exact "
        f"test pins (the FIRST run builds it and needs network for pip), runs the "
        f"full tools suite under pytest the way CI does (it sets the MANDATORY "
        f"PANTHEON_DISABLE_LIVE_TELEGRAM=1 itself) inside its own PID namespace "
        f"(bwrap --unshare-pid, so a mocked pid reaching kill(-1) cannot reach the "
        f"host; the leg exits 2 if bwrap is missing), and runs both pytest passes "
        f"inside fail-closed transient user scopes with MemoryMax=2G and "
        f"MemorySwapMax=512M (missing/unreachable systemd-run is setup error 2, "
        f"never an unbounded fallback), with the tests marked "
        f"nested_namespace (they build their own namespaces) run in a second, "
        f"un-namespaced pass, so the summary line carries both exit codes "
        f"(pytest_rc, nested_rc) and GREEN needs both, then CI's shell-suite outcome "
        f"check, and prints one summary line, e.g. `SOAK LEG: sha=<commit> py=X.Y executed=N skipped=S "
        f"failed=0 pytest_rc=0 nested_rc=0 shell_outcomes_rc=0 -> GREEN`. Full output lands in "
        f"the log dir it names. Exit 0 means GREEN, 1 RED, 2 a setup error (git "
        f"fetch/worktree, ci.yml pins, venv or pip: fix the setup, it is not a "
        f"suite result). A full leg runs for HOURS: start it in the background "
        f"with its output sent to a file and read the summary line from that file "
        f"when it exits. Resolve THIS ticket with that "
        f"summary line, e.g. `python3 tools/ticket.py resolve <id> --with \"SOAK "
        f"LEG: sha=<commit> py=X.Y executed=N skipped=S failed=0 ... -> GREEN\"`.\n\n"
        f"If RED: a SINGLE red run is NOT conclusive — the suite has a rare flake "
        f"(T-0993, ~1 in 30+ runs, test unidentified). Re-run up to 2 more times. "
        f"A genuine account-dependent regression fails DETERMINISTICALLY (every "
        f"run); only treat it as real if it is RED on a majority of runs. If "
        f"consistently RED: do NOT resolve — investigate the regression (exactly "
        f"what this soak exists to catch) and surface it, naming the failing tests "
        f"the runner lists. If it was a one-off flake: resolve noting the flake AND "
        f"the failing test name (so T-0993 can finally pin it). Expected structural "
        f"red is 0 (T-3393: the runner's venv removes the pytest-absent class), so "
        f"any deterministic red is real."
    )


def _build_context(agent: str, today: date) -> str:
    return (
        f"suite-health-soak-auto: {agent} {today.isoformat()}\n\n"
        f"Filed by soak_filer.py --file-soak-tickets (T-0992), the monthly standing "
        f"per-account suite-health soak (T-0991 item-2 decision: option b). The "
        f"filer runs NO suite itself; each account runs its own leg in-session. "
        f"Parent soak: T-0884 (ORG-025 watch-dispatch cutover)."
    )


# ---------------------------------------------------------------------------
# Timer entrypoint.
# ---------------------------------------------------------------------------


def file_soak_tickets(
    today: date,
    *,
    agents: tuple[str, ...] = SOAK_AGENTS,
    force: bool = False,
    ticket_bin: Path | None = None,
    env: dict | None = None,
    repo_root: Path | None = None,
) -> int:
    """Monthly entrypoint: file ONE soak ticket per agent, idempotently.

    Per agent: skip if an unresolved auto-soak ticket already targets it (unless
    --force). Each filing is an independent `ticket.py file` subprocess (its own
    id/commit/push). Processes all agents even if one fails (the next run retries
    the failed one while skipping the already-filed). Returns 0 if every agent
    was filed-or-skipped, 1 if any agent errored.
    """
    root = repo_root or REPO_ROOT
    tb = ticket_bin or TICKET_BIN
    subprocess_env = env if env is not None else (os.environ.copy() | {"PANTHEON_ACTOR": "recovery"})
    rc = 0
    for agent in agents:
        if not force:
            existing = unresolved_soak_for(agent, root)
            if existing:
                print(f"[soak_filer] {agent}: unresolved soak ticket exists ({existing}); skipping")
                continue
        title = f"Suite-health soak leg — {agent} ({today.isoformat()})"
        argv = [
            sys.executable,
            str(tb),
            "file",
            "--automated-filer", "soak_filer",  # T-5678: ORG-105 gate, non-interactive
            "--requester", "recovery",
            # T-5239 / ORG-088 (the operator TG 12076/12077): role-only routing. The leg is
            # routed to the seat's POOL role; whichever member pulls it runs it. The
            # seat the leg MEASURES rides as the `subject:<agent>` label + a body line.
            # A label DESCRIBES, it never routes: no delivery path reads `subject:`.
            "--target", soak_target(agent),
            # NB: no --intent — ticket.py rejects it for non-operator targets.
            "--title", title,
            "--labels", f"{SOAK_LABELS_CSV},subject:{agent}",
            "--project-id", "null",
            "--nearest-intent-ref", "maintenance:test-suite-soak",
            "--ask", _build_ask(agent),
            "--context", _build_context(agent, today),
            # T-3328: connect via the goal/arc-intent edge rather than filing
            # an orphan — the monthly soak leg is infra maintenance.
            "--serves", "the monthly suite-health soak leg keeps running per "
                        "agent (no missed regression window)",
        ]
        outcome, tid, detail = _invoke_ticket_file(
            argv, f"soak_filer {agent} {today.isoformat()}", subprocess_env
        )
        if outcome == "filed":
            print(f"[soak_filer] {agent}: filed {tid or '(id?)'}")
        else:
            print(f"[soak_filer] {agent}: FAILED to file: {detail}", file=sys.stderr)
            rc = 1
    return rc


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------


def _dry_run(today: date) -> int:
    """Print the would-file / would-skip decision per agent; no side effects."""
    for agent in SOAK_AGENTS:
        existing = unresolved_soak_for(agent)
        if existing:
            print(f"[soak_filer] DRY-RUN {agent}: would SKIP (unresolved soak {existing})")
        else:
            print(f"[soak_filer] DRY-RUN {agent}: would FILE soak ticket")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Pantheon suite-health soak filer (T-0992). Default-safe "
                    "contract (T-0261): must pass --file-soak-tickets or --dry-run.",
    )
    p.add_argument(
        "--file-soak-tickets", action="store_true",
        help="MONTHLY TIMER ENTRYPOINT: file one per-account suite-health soak "
             "ticket to specialist/orchestrator/recovery, skipping any account with an unresolved "
             "prior leg. Files NO suite itself. Prod-mutating mode.",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="print the per-agent would-file/would-skip decision; file nothing. Safe-mode.",
    )
    p.add_argument(
        "--force", action="store_true",
        help="bypass the idempotency skip; file for every agent regardless (for "
             "the supervised first-fire). Modifier for --file-soak-tickets.",
    )
    p.add_argument(
        "--repo-root", type=Path, default=None,
        help="override REPO_ROOT (tmp pantheon-config equivalent) for integration smoke. Modifier.",
    )
    return p.parse_args(argv)


def _enforce_default_safe(args: argparse.Namespace) -> int | None:
    """Refuse to run without an explicit action mode (T-0261). --file-soak-tickets
    (prod) and --dry-run (safe) are mutually exclusive. Returns 64 to reject."""
    if not (args.file_soak_tickets or args.dry_run):
        print(
            "ERROR: refusing to run without explicit mode. Pass one of:\n"
            "  --file-soak-tickets  file per-account soak tickets (monthly timer)\n"
            "  --dry-run            print per-agent file/skip decisions; no side effects\n"
            "Per sop/standard/auto-commit-cron-default-safe-contract.md (T-0261).",
            file=sys.stderr,
        )
        return 64
    if args.file_soak_tickets and args.dry_run:
        print(
            "ERROR: --file-soak-tickets and --dry-run are mutually exclusive.",
            file=sys.stderr,
        )
        return 64
    return None


def main(argv: list[str] | None = None) -> int:
    global REPO_ROOT, TICKET_BIN
    args = parse_args(argv)

    gate = _enforce_default_safe(args)
    if gate is not None:
        return gate

    if args.repo_root is not None:
        REPO_ROOT = args.repo_root.resolve()
        TICKET_BIN = REPO_ROOT / "tools" / "ticket.py"

    if args.dry_run:
        return _dry_run(_today())

    if args.file_soak_tickets:
        return file_soak_tickets(_today(), force=args.force)

    return 0


def _today() -> date:
    """Today's date. Isolated so tests can monkeypatch without touching stdlib."""
    import datetime as _dt

    return _dt.date.today()


if __name__ == "__main__":
    raise SystemExit(main())
