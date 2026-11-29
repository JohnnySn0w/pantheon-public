#!/usr/bin/env python3
"""checkout_sync -- T-6356: a per-seat pantheon-config checkout sync that does not depend on
seat state or consume health.

WHY. The seat's own clone is what its units, parity axes and the recovery watcher run from, and
until now only the consume cycle synced it. Consume does not run when the seat is in ORG-106
deep sleep (the pause disables the wake timers) or when its consume unit is FAILED
(RuntimeViabilityExhausted), so the clone drifted and stale tools ran from it.

WHAT. One fire, as the seat's own account (the unit instance is the persona):
  1. clone missing / not a git dir          -> soft (3).
  2. seat in maintenance or an OOM hold     -> skip, exit 0, no streak change. T-4362: a seat
     mid-move keeps its clone where the move left it. Deep sleep / pause do NOT hold the sync;
     that is the point.
  3. under the clone's git_mutation_lock (every other writer takes it; busy -> soft, the next
     fire retries), refuse -- never reset, clean, stash or rebase -- when:
       HEAD is not on `main`                  -> off_main
       a rebase is in progress                -> rebase_in_progress
       a tracked file is modified or staged   -> dirty   (untracked files are ignored)
  4. `_git_utils.pull_repo_strict(cwd=clone)`: fetch origin main + `merge --ff-only`. The one
     ff code path. A failed fetch is soft; a refused merge is non_ff (local commits) or
     merge_refused (e.g. an untracked file in the way, or a merge in progress: MERGE_HEAD makes
     git itself refuse). Both are refusals, never a traceback. A clean main that is AHEAD of
     origin (unpushed commits, e.g. a failed ticket.py push) is refused as `ahead`: drift worth
     surfacing, and it feeds the streak. ticket.py commits and pushes under the same
     git_mutation_lock, so a transient mid-push state is never observed.
  5. If a manifest pin exists and the clone's repos.yaml no longer verifies against it (the
     pulled range changed repos.yaml, or a hand pull left the pin stale), `manifest_pin refresh`
     in-process. No pin -> nothing (bootstrap is a provisioning act). Skipped on any refusal.

EXIT CODES. 0 current / advanced / held; 3 soft (missing, lock busy, fetch failed, pin refresh
failed, crashed); 4 refused (dirty, off_main, rebase_in_progress, non_ff, merge_refused, ahead); 6 escalated:
the 3rd consecutive soft-or-refused fire (a seat that can never fetch is drift too), which the
unit does NOT list in SuccessExitStatus so OnFailure pages Recovery; 64 usage. The streak lives in
~/.local/state/pantheon/checkout_sync.json (atomic write; a corrupt file reads as empty).

Default-safe like the auto-commit contract (this tool commits nothing, so the contract does not
bind it; the invariant is cheap): no mode flag refuses with 64. `--apply` is the real run,
`--dry-run` reports what would happen and changes nothing.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

EXIT_OK = 0
EXIT_SOFT = 3
EXIT_REFUSED = 4
EXIT_ESCALATED = 6
EXIT_USAGE = 64

#: Bound on each git call the manifest-pin leg makes (its default runner has none, so a hung
#: fetch would run into TimeoutStartSec and page on the first hang instead of counting a streak).
PIN_GIT_TIMEOUT = 60

#: Consecutive soft-or-refused fires before the exit becomes 6 (T-2586 pattern).
STREAK_ESCALATE = 3

STATE_PATH_DEFAULT = Path.home() / ".local" / "state" / "pantheon" / "checkout_sync.json"

_SOFT_KINDS = frozenset({"missing", "lock_busy", "fetch_failed", "pin_failed", "crashed"})
_REFUSED_KINDS = frozenset({"dirty", "off_main", "rebase_in_progress", "non_ff", "merge_refused", "ahead"})
_HOLD_SOURCES = ("maintenance", "oom-hold")  # seat_state.SRC_MAINTENANCE / SRC_OOM


@dataclass(frozen=True)
class Result:
    code: int
    kind: str
    detail: str = ""
    pin_refreshed: bool = False


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------------------
# streak state
# ---------------------------------------------------------------------------


def load_state(path: Path) -> dict:
    """The streak record. Anything unreadable or of the wrong shape reads as empty."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        streak = data["streak"]
        if isinstance(streak, int) and not isinstance(streak, bool) and streak >= 0:
            return {"streak": streak}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"streak": 0}


def save_state(path: Path, streak: int, kind: str) -> None:
    """Atomic (temp file in the same dir + rename), 0600. Best effort: the sync outcome never
    depends on being able to record it."""
    path = Path(path)
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".checkout_sync.", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"streak": streak, "last_kind": kind, "last_ts": int(time.time())}, fh)
            fh.write("\n")
        os.replace(tmp, path)
        tmp = None
    except OSError as exc:
        print(f"checkout-sync: could not record state ({exc})", file=sys.stderr)
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _record(result: Result, state_path: Path) -> Result:
    """Fold a raw outcome into the streak and return the (possibly escalated) result."""
    if result.kind == "held":
        return result  # neutral: a deliberate hold neither counts nor clears
    if result.code == EXIT_OK:
        save_state(state_path, 0, result.kind)
        return result
    streak = load_state(state_path)["streak"] + 1
    save_state(state_path, streak, result.kind)
    if streak >= STREAK_ESCALATE:
        return Result(EXIT_ESCALATED, result.kind,
                      f"{streak} consecutive failed fires; last: {result.detail}", result.pin_refreshed)
    return result


# ---------------------------------------------------------------------------
# guards
# ---------------------------------------------------------------------------


def held_reason(persona: str) -> str | None:
    """Maintenance / OOM hold sources, else None. Deep sleep, pause and autonomy_off do not
    hold the sync. Fail-open: an unreadable seat state is not a hold."""
    try:
        from tools import seat_state
        e = seat_state.effective_for(persona)
    except Exception:  # noqa: BLE001
        return None
    held = [s for s in e.sources if s in _HOLD_SOURCES]
    return ",".join(held) or None


def _rebase_in_progress(repo: Path) -> bool:
    for kind in ("rebase-merge", "rebase-apply"):
        res = _git(repo, "rev-parse", "--git-path", kind)
        rel = res.stdout.strip() if res.returncode == 0 else ""
        if rel and (Path(rel) if os.path.isabs(rel) else repo / rel).exists():
            return True
    return False


def _guard(repo: Path) -> Result | None:
    """A refusal Result, or None when the clone is safe to fast-forward."""
    branch = _git(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
    if branch != "main":
        return Result(EXIT_REFUSED, "off_main", f"HEAD is {branch or 'detached'}, not main")
    if _rebase_in_progress(repo):
        return Result(EXIT_REFUSED, "rebase_in_progress", "a rebase is in progress; not touching it")
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0:
        return Result(EXIT_SOFT, "missing", f"git status failed: {status.stderr.strip()}")
    if status.stdout.strip():
        n = len(status.stdout.strip().splitlines())
        return Result(EXIT_REFUSED, "dirty", f"{n} tracked file(s) modified or staged")
    return None


@contextlib.contextmanager
def _lock_env(repo: Path):
    """git_mutation_lock anchors on the importing process's REPO_ROOT; point it at THIS
    clone's lockfile unless the caller already chose one."""
    from tools import _git_utils
    name = _git_utils._GIT_MUTATION_LOCK_ENV
    if os.environ.get(name):
        yield
        return
    res = _git(repo, "rev-parse", "--git-common-dir")
    common = Path(res.stdout.strip()) if res.returncode == 0 and res.stdout.strip() else repo / ".git"
    if not common.is_absolute():
        common = repo / common
    os.environ[name] = str(common / _git_utils._GIT_MUTATION_LOCK_FILENAME)
    try:
        yield
    finally:
        os.environ.pop(name, None)


# ---------------------------------------------------------------------------
# the sync
# ---------------------------------------------------------------------------


def _bounded_pin_runner(argv: list[str], timeout: float | None = None) -> tuple[int, bytes]:
    """remote_resolve's PinWriterRunner shape, with a timeout. Raises TimeoutExpired."""
    proc = subprocess.run(argv, capture_output=True, timeout=PIN_GIT_TIMEOUT if timeout is None else timeout)
    return proc.returncode, proc.stdout


def _pin_step(repo: Path, pin_path: Path | None) -> tuple[bool, Result | None]:
    from tools import manifest_pin
    try:
        st = manifest_pin.pin_status(repo_root=repo, pin_path=pin_path)
        if not st["pin_present"] or st["worktree_verifies"]:
            return False, None
        manifest_pin.refresh_pin(repo_root=repo, pin_path=pin_path, runner=_bounded_pin_runner)
        return True, None
    except (manifest_pin.remote_resolve.ManifestIntegrityError, OSError, subprocess.TimeoutExpired) as exc:
        return False, Result(EXIT_SOFT, "pin_failed", f"manifest pin refresh failed: {exc}")


def _advance(repo: Path, pin_path: Path | None) -> Result:
    from tools import _git_utils
    refusal = _guard(repo)
    if refusal is not None:
        return refusal
    old = _git(repo, "rev-parse", "HEAD").stdout.strip()
    ok, msg = _git_utils.pull_repo_strict(repo)
    if not ok:
        if msg.startswith("git fetch failed"):
            return Result(EXIT_SOFT, "fetch_failed", msg)
        ancestor = _git(repo, "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main")
        kind = "merge_refused" if ancestor.returncode == 0 else "non_ff"
        return Result(EXIT_REFUSED, kind, msg)
    new = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if _git(repo, "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main").returncode != 0:
        return Result(EXIT_REFUSED, "ahead", f"local main {new[:10]} carries commits origin/main does not")
    refreshed, pin_err = _pin_step(repo, pin_path)
    if pin_err is not None:
        return pin_err
    if new != old:
        return Result(EXIT_OK, "advanced", f"{old[:10]}..{new[:10]}", refreshed)
    return Result(EXIT_OK, "current", new[:10], refreshed)


def run_sync(
    repo: Path,
    *,
    persona: str,
    state_path: Path = STATE_PATH_DEFAULT,
    pin_path: Path | None = None,
    held_fn: Callable[[str], str | None] | None = None,
    lock_timeout: float = 20.0,
) -> Result:
    """One real fire against `repo`. Never raises for an expected condition."""
    from tools._git_utils import GitMutationLockTimeout, git_mutation_lock
    repo = Path(repo)
    if not (repo / ".git").exists():
        return _record(Result(EXIT_SOFT, "missing", f"{repo} is not a git checkout"), state_path)
    held = (held_fn or held_reason)(persona)
    if held:
        return Result(EXIT_OK, "held", f"seat held ({held}); clone left where it is")
    try:
        with _lock_env(repo):
            with git_mutation_lock(timeout_secs=lock_timeout, label="checkout-sync"):
                result = _advance(repo, pin_path)
    except GitMutationLockTimeout as exc:
        result = Result(EXIT_SOFT, "lock_busy", f"git mutation lock busy; next fire retries: {exc}")
    return _record(result, state_path)


def dry_run(repo: Path, *, persona: str, held_fn: Callable[[str], str | None] | None = None) -> Result:
    """Report what a fire would do. No fetch, no merge, no state, no pin."""
    repo = Path(repo)
    if not (repo / ".git").exists():
        return Result(EXIT_OK, "dry_run", f"would report missing: {repo} is not a git checkout")
    held = (held_fn or held_reason)(persona)
    if held:
        return Result(EXIT_OK, "dry_run", f"would skip: seat held ({held})")
    refusal = _guard(repo)
    if refusal is not None:
        return Result(EXIT_OK, "dry_run", f"would refuse ({refusal.kind}): {refusal.detail}")
    behind = _git(repo, "rev-list", "--count", "HEAD..refs/remotes/origin/main").stdout.strip() or "?"
    return Result(EXIT_OK, "dry_run", f"would fetch and fast-forward ({behind} commit(s) behind the last-fetched origin/main)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None, *, held_fn: Callable[[str], str | None] | None = None) -> int:
    p = argparse.ArgumentParser(prog="checkout_sync.py", description="per-seat ff-only pantheon-config sync (T-6356)")
    p.add_argument("--persona", required=True, help="the seat persona (the unit instance)")
    p.add_argument("--apply", action="store_true", help="the real run (the unit passes this)")
    p.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    p.add_argument("--repo-root", type=Path, default=_REPO_ROOT, help="clone to sync (default: this one)")
    p.add_argument("--state-path", type=Path, default=STATE_PATH_DEFAULT)
    p.add_argument("--pin-path", type=Path, default=None, help="manifest pin store (default: the account's)")
    args = p.parse_args(argv)
    if args.apply == args.dry_run:
        print("ERROR: pass exactly one of --apply / --dry-run (no mode flag refuses; "
              "sop/standard/auto-commit-cron-default-safe-contract.md shape)", file=sys.stderr)
        return EXIT_USAGE
    try:
        if args.dry_run:
            res = dry_run(args.repo_root, persona=args.persona, held_fn=held_fn)
        else:
            res = run_sync(args.repo_root, persona=args.persona, state_path=args.state_path,
                           pin_path=args.pin_path, held_fn=held_fn)
    except Exception as exc:  # noqa: BLE001 -- a timer fire must end in an exit code, not a traceback
        print(f"checkout-sync[{args.persona}]: crashed: {type(exc).__name__}: {exc}", file=sys.stderr)
        if args.apply:
            # a persistent crash must build the streak and escalate like any other bad fire
            try:
                return _record(Result(EXIT_SOFT, "crashed", f"{type(exc).__name__}: {exc}"),
                               args.state_path).code
            except Exception:  # noqa: BLE001 -- recording is best effort; still a soft exit
                pass
        return EXIT_SOFT
    line = f"checkout-sync[{args.persona}]: {res.kind}: {res.detail}"
    print(line, file=sys.stderr if res.code else sys.stdout)
    if res.code == EXIT_OK:
        return EXIT_OK
    return res.code


if __name__ == "__main__":
    sys.exit(main())
