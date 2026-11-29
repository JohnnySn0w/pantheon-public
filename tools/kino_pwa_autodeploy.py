#!/usr/bin/env python3
"""kino-pwa auto-redeploy poller (T-0316, the "kino-pull-cron variant").

Detects when `pantheon-pwa` `origin/main` has advanced beyond what is currently
deployed to the live kino server and runs the redeploy procedure automatically,
replacing the manual post-merge redeploy (SOP `sop/standard/redeploy-pantheon-pwa.md`).

Designed to run as a systemd timer on the Recovery (`agent-recovery`) account with a
~5-minute cadence. Recovery owns the kino-pwa repair-sudo path; the build + rsync touch
`claude`-owned dirs (wrapped in `sudo -u claude`), and the `kino.service` restart /
is-active use Recovery's NOPASSWD sudo tokens (`systemctl restart kino`,
`systemctl is-active kino`).

Mechanism (one fire):
  1. Check the feature flag (PANTHEON_PWA_AUTODEPLOY_ENABLED=1). Disabled → log one
     line and exit 0. Mirrors restart_drain's in-script flag (auditable in the
     journal, unlike a systemd ConditionEnvironment= which would silently skip).
  2. Acquire a non-blocking flock so two timer fires can't deploy concurrently.
  3. fetch origin/main on the source checkout; read `git rev-parse origin/main`.
  4. Compare against the recorded last-deployed SHA in the state file. If equal,
     nothing to do → exit 0 (idempotent: the state file gates re-deploy).
  5. ff-only advance the source checkout to origin/main (`git pull --ff-only`); a
     non-fast-forward (divergence) ABORTS — never `git reset --hard`.
  6. Build at source (`bun run build:web`) → smoke (`bun run smoke:build`). The
     smoke is the GATE: only if it passes do we proceed. A failed build/smoke must
     NEVER touch /opt or restart kino — log to stderr, exit non-zero, leave the
     state file unchanged.
  7. rsync source → deployment copy (NO --delete, per the SOP; exclude deps/vcs).
  8. `sudo systemctl restart kino`; then `sudo systemctl is-active kino` until
     active or timeout.
  9. Only after the whole sequence verifies → write the new SHA to the state file.

Rollback hold (T-6587): a typed rollback of a halted deploy leaves the source checkout
at the bad revision B, which the timer would redeploy. The rollback therefore writes a
marker ``<state dir>/kino_pwa_autodeploy_rolled_back_from.txt`` (one line,
``rolled-back-from=<40hex> to=<40hex> at=<epoch>``) write-ahead, before any rsync. While
origin/main == the held sha the timer logs and exits 0 doing nothing. When origin moves
to another sha the timer deploys normally and clears the marker only after that deploy
verified. A deploy that fails keeps the marker. A malformed marker (garbage, empty,
unreadable, symlink, not a regular file) HOLDS too: exit 0, ERROR in the journal, ONE
mail to recovery per distinct marker (exit 0 bypasses OnFailure). A manual redeploy of B
leaves the marker harmlessly (origin == held == deployed, so the timer keeps holding).
``--clear-hold --confirm <held sha>`` releases a hold deliberately without a new commit.

Safety posture (this restarts a production service):
  - Default-OFF kill-switch (step 1).
  - Smoke-gated, fail-soft ordering (step 6): a broken bundle never reaches /opt
    and never leaves kino restarted on bad code.
  - Idempotent via the state file (steps 4 + 9): only deploy on SHA change; only
    advance the recorded SHA after a fully-verified deploy.
  - No force / no destructive flags: ff-only source advance, rsync without --delete.
  - Bounded + structured logging: every external call has a subprocess timeout;
    log lines mirror restart_drain's `[<name> ts=...]` style for journal capture.
  - Concurrency guard: a flock (mirrors handoff_and_restart.sh's lockfile pattern).

Environment overrides:
  PANTHEON_PWA_AUTODEPLOY_ENABLED — must be "1" to enable; any other value
                                    (including absent) is treated as disabled.
  PANTHEON_STATE_DIR              — override state dir (default ~/.local/state/pantheon).
  PANTHEON_PWA_AUTODEPLOY_LOCKFILE — override the flock path (default
                                    /tmp/kino_pwa_autodeploy.lock).
  PANTHEON_REPO_RECONCILE_AUTHORIZATION — supervisor-issued exact-checkout
                                    authorization; only active when paired with
                                    PANTHEON_REPO_RECONCILE_RECEIPT_OUT.
  PANTHEON_REPO_RECONCILE_RECEIPT_OUT — exclusive one-shot receipt output. A
                                    pre-existing path refuses before checkout
                                    mutation.

Exit codes:
  0  — clean (disabled, up-to-date, or a fully-verified deploy).
  1  — generic / unexpected failure.
  2  — could not acquire the lock (another fire is in progress).
  3  — git fetch / rev-parse failed (could not determine origin/main).
  4  — source advance (ff-only pull) failed or non-fast-forward (divergence).
  5  — build failed.
  6  — smoke GATE failed (build artifacts missing) — /opt untouched, kino untouched.
  7  — rsync failed.
  8  — kino restart failed.
  9  — kino is-active verification failed after restart.
  10 — --clear-hold refused (wrong/missing --confirm, or a malformed marker).
  11 — malformed rollback-hold marker whose one-shot alert record is unwritable (held, no mail).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import os
import posixpath
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Callable, Iterator, Mapping

ScopedSourceAdapter = Callable[[Path, str], tuple[bool, str]]


# Duplicated from tools.repo_reconciler so the legacy path never imports it
# (drift-tested against CHANNEL_*_ENV).
_CHANNEL_ENV_NAMES = (
    "PANTHEON_REPO_RECONCILE_AUTHORIZATION",
    "PANTHEON_REPO_RECONCILE_RECEIPT_OUT",
)

def _production_reconcile_adapter() -> ScopedSourceAdapter | None:
    """Return the exact scoped binding only for an explicit supervisor channel."""

    if not any(name in os.environ for name in _CHANNEL_ENV_NAMES):
        return None

    from tools.repo_reconciler import ACTION_FF_ADVANCE, SupervisorReconcileChannel

    channel = SupervisorReconcileChannel.from_environment(repo_root=_REPO_ROOT)
    if channel is None:
        return None

    def reconcile(target: Path, target_sha: str) -> tuple[bool, str]:
        result = channel.consume(
            logical_repo="pantheon-pwa",
            target_path=target,
            update_policy="ff-only",
            allowed_actions={ACTION_FF_ADVANCE},
            expected_desired_sha=target_sha,
        )
        return result.ok, result.detail

    return reconcile

class DeployRefused(RuntimeError):
    """A typed deploy leg refused: no supervisor reconcile authorization (T-5966 K3)."""


def reconcile_adapter_or_refuse() -> ScopedSourceAdapter:
    """The STRICT form of ``_production_reconcile_adapter`` for the typed kino leg.

    T-5966 K3: the leg advances the checkout only through the T-3936 reconcile
    channel, so an absent authorization is a refusal, never the timer's legacy
    ``git pull --ff-only`` fallback (which ``_deploy`` keeps, unchanged).
    """

    try:
        adapter = _production_reconcile_adapter()
    except Exception as exc:  # noqa: BLE001 — half-set / invalid channel env is a refusal too
        raise DeployRefused(f"supervisor reconcile channel refused: {exc}") from exc
    if adapter is None:
        raise DeployRefused(
            "no supervisor reconcile authorization in the environment; "
            "no legacy git pull --ff-only fallback in the typed leg"
        )
    return adapter


# Make `from tools.X import Y` work whether invoked as `python3 tools/foo.py`
# or `python3 -m tools.foo`.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# ---------------------------------------------------------------------------
# Constants — production layout (verified 2026-05-21, per the redeploy SOP)
# ---------------------------------------------------------------------------

# Source checkout (claude-owned); build happens here.
SOURCE_DIR = "/home/claude/pantheon-pwa"
# Deployment copy (claude-owned); kino's WorkingDirectory.
DEPLOY_DIR = "/opt/pantheon-pwa"
# Account that owns SOURCE_DIR + DEPLOY_DIR — Recovery sudo's into it for build+rsync.
DEPLOY_USER = "claude"
# bun is NOT on the default PATH; export it explicitly inside the sudo'd shell.
BUN_PATH = "/home/claude/.bun/bin"
# kino is a System unit → restart needs root. Recovery has NOPASSWD for the bare
# `kino` form (NOT `kino.service`). Tokens: `systemctl restart kino`,
# `systemctl is-active kino`.
KINO_UNIT = "kino"

_DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "pantheon"
_STATE_FILENAME = "kino_pwa_autodeploy_last_sha.txt"
_DEFAULT_LOCKFILE = "/tmp/kino_pwa_autodeploy.lock"
_HOLD_FILENAME = "kino_pwa_autodeploy_rolled_back_from.txt"
_ALERT_PREFIX = "kino_pwa_autodeploy_alerted-for-"
_HOLD_RE = re.compile(r"^rolled-back-from=([0-9a-f]{40}) to=([0-9a-f]{40}) at=([0-9]+)$")

# Subprocess timeouts (seconds). The build is the long pole (bun install + build).
GIT_TIMEOUT = 60
BUILD_TIMEOUT = 600
SMOKE_TIMEOUT = 120
RSYNC_TIMEOUT = 300
RESTART_TIMEOUT = 60
ISACTIVE_TIMEOUT = 60
ISACTIVE_POLL_INTERVAL = 2

# Exit codes (see module docstring).
EXIT_OK = 0
EXIT_GENERIC = 1
EXIT_LOCK = 2
EXIT_FETCH = 3
EXIT_ADVANCE = 4
EXIT_BUILD = 5
EXIT_SMOKE = 6
EXIT_RSYNC = 7
EXIT_RESTART = 8
EXIT_ISACTIVE = 9
EXIT_CLEAR_HOLD_REFUSED = 10  # --clear-hold refused (wrong/missing --confirm, or a malformed marker)
EXIT_HOLD_ALERT_UNRECORDABLE = 11  # malformed marker AND the alert record is unwritable: held, no mail, fail loud (OnFailure)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _log(msg: str) -> None:
    """Emit a structured log line to stdout (captured by the systemd journal)."""
    ts = int(time.time())
    print(f"[kino_pwa_autodeploy ts={ts}] {msg}", flush=True)


def _err(msg: str) -> None:
    """Emit a structured ERROR line to stderr."""
    ts = int(time.time())
    print(f"[kino_pwa_autodeploy ts={ts}] ERROR: {msg}", file=sys.stderr, flush=True)


def _state_dir() -> Path:
    """Return the state dir, honouring PANTHEON_STATE_DIR env override."""
    env = os.environ.get("PANTHEON_STATE_DIR")
    return Path(env) if env else _DEFAULT_STATE_DIR


def _state_file() -> Path:
    """Path to the last-deployed-SHA state file."""
    return _state_dir() / _STATE_FILENAME


def _lockfile() -> str:
    """Flock path, honouring PANTHEON_PWA_AUTODEPLOY_LOCKFILE env override."""
    return os.environ.get("PANTHEON_PWA_AUTODEPLOY_LOCKFILE") or _DEFAULT_LOCKFILE


class DeployLockHeld(RuntimeError):
    """The deploy flock is held by another deployer (the timer or a typed leg)."""

    def __init__(self, lockfile: str) -> None:
        super().__init__(f"lock {lockfile} held by another instance; another fire is in progress")
        self.lockfile = lockfile


class DeployLockUnavailable(RuntimeError):
    """The deploy lockfile could not be opened at all."""

    def __init__(self, lockfile: str, cause: OSError) -> None:
        super().__init__(f"could not open lockfile {lockfile}: {cause!r}")
        self.lockfile = lockfile


def acquire_deploy_lock(lockfile: str | None = None) -> IO[str]:
    """Take the one deploy flock (non-blocking) and return the held file object.

    T-5966 K2 (one deployer at a time): the timer's ``main()`` and the typed kino
    component leg both take THIS lock, at ``_lockfile()`` (so the
    PANTHEON_PWA_AUTODEPLOY_LOCKFILE override applies to both). The lock is held
    while the returned file stays open. Raises DeployLockUnavailable when the file
    cannot be opened and DeployLockHeld on contention.
    """

    path = lockfile or _lockfile()
    if os.environ.get("PYTEST_CURRENT_TEST") and os.path.realpath(path) == os.path.realpath(_DEFAULT_LOCKFILE):
        # T-6587: a test must never take the production deploy lock (it would stall the real timer).
        raise DeployLockUnavailable(path, OSError("refusing the default lockfile under pytest; set PANTHEON_PWA_AUTODEPLOY_LOCKFILE"))
    try:
        fd = open(path, "w")  # noqa: SIM115 — the caller holds it for the critical section
    except OSError as exc:
        raise DeployLockUnavailable(path, exc) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        raise DeployLockHeld(path) from None
    return fd


@contextlib.contextmanager
def deploy_lock(lockfile: str | None = None) -> Iterator[IO[str]]:
    """Context-manager form of ``acquire_deploy_lock`` (released on exit)."""

    fd = acquire_deploy_lock(lockfile)
    try:
        yield fd
    finally:
        fd.close()


def _is_enabled() -> bool:
    """Return True iff PANTHEON_PWA_AUTODEPLOY_ENABLED=1."""
    return os.environ.get("PANTHEON_PWA_AUTODEPLOY_ENABLED") == "1"


def _read_last_sha() -> str | None:
    """Read the recorded last-deployed SHA; None if no state file / unreadable."""
    path = _state_file()
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except (OSError, ValueError):
        return None


def _write_last_sha(sha: str) -> None:
    """Record the last-deployed SHA atomically (write temp + rename)."""
    state_dir = _state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    path = _state_file()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(sha + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Rollback hold (T-6587; Recovery D15 Q2/K1/K2)
# ---------------------------------------------------------------------------


def _hold_file() -> Path:
    """Path to the rolled-back-from marker (same dir as the last-sha file, from one env)."""
    return _state_dir() / _HOLD_FILENAME


def format_rollback_hold(bad_sha: str, to_sha: str, at: int) -> str:
    """The marker's one line (pure; the sim shares it with the live writer)."""
    return f"rolled-back-from={bad_sha} to={to_sha} at={int(at)}\n"


def parse_rollback_hold(text: str) -> tuple[str, str, int]:
    """Parse the marker's one line. Raises ValueError on anything but the exact form."""
    match = _HOLD_RE.match(text.rstrip("\n"))
    if match is None or text.count("\n") > 1:
        raise ValueError(f"not a rolled-back-from marker: {text[:80]!r}")
    return match.group(1), match.group(2), int(match.group(3))


def hold_survives_deploy(held_sha: str, deployed_sha: str) -> bool:
    """Pure rule: a deploy of the held sha itself (a manual redeploy) leaves the hold in place."""
    return held_sha == deployed_sha


class RollbackHold:
    """The marker's state: status 'none' | 'held' | 'invalid'; digest keys the one-shot alert."""

    __slots__ = ("status", "bad_sha", "to_sha", "at", "detail", "digest")

    def __init__(self, status, bad_sha=None, to_sha=None, at=None, detail="", digest=""):
        self.status, self.bad_sha, self.to_sha, self.at = status, bad_sha, to_sha, at
        self.detail, self.digest = detail, digest


def _invalid(detail: str, material: bytes) -> RollbackHold:
    return RollbackHold("invalid", detail=detail, digest=hashlib.sha256(material).hexdigest())


def read_rollback_hold() -> RollbackHold:
    """Read the marker without trusting it. Only a clean ENOENT is 'none'.

    Every other surprise (a symlink even a dangling one, a directory, EACCES on the
    file or its directory, an empty or garbled file) is 'invalid' = HOLD. Uses lstat/open
    with explicit error handling; Path.exists() would report False on EACCES.
    """
    path = _hold_file()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return RollbackHold("none")
    except OSError as exc:
        return _invalid(f"cannot stat {path}: {exc}", f"stat-error:{exc.errno}".encode())
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(path)
        except OSError:
            target = "?"
        return _invalid(f"{path} is a symlink -> {target}", b"symlink:" + target.encode("utf-8", "replace"))
    if not stat.S_ISREG(st.st_mode):
        return _invalid(f"{path} is not a regular file", f"nonregular:{st.st_mode:o}".encode())
    try:
        with open(path, "rb") as handle:
            raw = handle.read(4096)
    except OSError as exc:
        return _invalid(f"cannot read {path}: {exc}", f"read-error:{exc.errno}".encode())
    try:
        bad, to, at = parse_rollback_hold(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return _invalid(f"{path} is malformed: {exc}", raw)
    return RollbackHold("held", bad, to, at, digest=hashlib.sha256(raw).hexdigest())


def write_rollback_hold(bad_sha: str, to_sha: str, at: int | None = None) -> None:
    """Write the marker atomically (tmp + replace). Called write-ahead, inside the deploy flock."""
    state_dir = _state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    path = _hold_file()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(format_rollback_hold(bad_sha, to_sha, int(time.time()) if at is None else at), encoding="utf-8")
    tmp.replace(path)


def clear_rollback_hold_after_deploy(deployed_sha: str) -> bool:
    """After a VERIFIED deploy of ``deployed_sha``: drop a valid marker for a different sha.

    Returns True iff it removed the marker. A marker held for ``deployed_sha`` itself, a
    malformed marker or no marker are left alone (never guess at removal).
    """
    hold = read_rollback_hold()
    if hold.status != "held" or hold_survives_deploy(hold.bad_sha, deployed_sha):
        return False
    try:
        _hold_file().unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:  # a stuck marker must not turn a verified deploy into a failure
        _err(f"could not remove the rolled-back-from marker {_hold_file()} after a verified deploy: {exc!r}")
        return False
    _log(f"rolled-back-from marker cleared after a verified deploy of {deployed_sha} (held was {hold.bad_sha})")
    return True


def clear_hold(confirm_sha: str | None) -> int:
    """Operator release (K2): ``--clear-hold --confirm <held sha>``. Logged; refuses a wrong sha."""
    hold = read_rollback_hold()
    if hold.status == "none":
        _log(
            f"no rolled-back-from marker at {_hold_file()}; nothing to clear "
            f"(run as the timer's account with PANTHEON_STATE_DIR unset, or this checks a different state dir)"
        )
        return EXIT_OK
    if hold.status == "invalid":
        _err(f"refusing --clear-hold: the marker is malformed ({hold.detail}); inspect and remove {_hold_file()} by hand")
        return EXIT_CLEAR_HOLD_REFUSED
    if confirm_sha != hold.bad_sha:
        _err(f"refusing --clear-hold: --confirm {confirm_sha!r} is not the held sha {hold.bad_sha}")
        return EXIT_CLEAR_HOLD_REFUSED
    try:
        _hold_file().unlink()
    except OSError as exc:
        _err(f"--clear-hold could not remove {_hold_file()}: {exc!r}")
        return EXIT_CLEAR_HOLD_REFUSED
    last = _read_last_sha()
    if last == hold.bad_sha:
        nxt = (f"the last-deployed sha is the held sha {last} itself, so the timer deploys nothing until "
               "origin/main moves to another sha")
    else:
        nxt = (f"the timer deploys origin/main on its next fire only if origin/main differs from the "
               f"last-deployed sha {last or '(none recorded)'}")
    _log(f"hold cleared by operator: rolled-back-from {hold.bad_sha} (to {hold.to_sha}, at {hold.at}); {nxt}")
    return EXIT_OK


def _mail_recovery(subject: str, body: str) -> None:
    """Default alert sender: one mailbox message to recovery. Never reachable from a test."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("refusing to send real mail under pytest; inject alert_sender")
    from tools import mailbox
    from tools.agent_role_map import mailbox_hub

    mailbox.send(f"{mailbox_hub()}/recovery", body, "recovery", subject=subject, severity="normal")


def _alert_invalid_hold(hold: RollbackHold, sender: Callable[[str, str], None] | None) -> bool:
    """ONE alert per distinct malformed marker (exit 0 bypasses systemd OnFailure).

    Write-record-then-send: the ``alerted-for-<sha256 of the marker bytes>`` record is written
    BEFORE the mail and deleted if the send fails. A failure therefore costs at most one lost
    alert (a failed send that also cannot delete its record), never a mail per fire. If the
    record cannot be written (state dir unwritable) there is no dedupe, so nothing is sent and
    this returns False: the caller still holds but exits non-zero (EXIT_HOLD_ALERT_UNRECORDABLE)
    so systemd OnFailure (a storm-proof, cooldown-limited alerter) reports it. True otherwise.
    """
    record = _state_dir() / f"{_ALERT_PREFIX}{hold.digest}"
    if os.path.lexists(record):
        return True
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(f"alerted at {int(time.time())}\n", encoding="utf-8")
    except OSError as exc:
        try:
            record.unlink()  # a partial (empty) record would dedupe every later fire into silence
        except OSError:
            pass
        _err(
            f"malformed-marker alert NOT sent: cannot write the alert record in {record.parent} ({exc!r}); "
            "without a record every fire would mail again. The hold continues; this ERROR repeats each fire "
            "until the state dir is fixed"
        )
        return False
    subject = "kino autodeploy: malformed rolled-back-from marker; timer is HOLDING"
    body = (
        f"The kino-pwa autodeploy timer found a malformed rollback-hold marker and is holding every fire "
        f"(exit 0, nothing deployed).\n\nmarker: {_hold_file()}\nproblem: {hold.detail}\n\n"
        f"Inspect it. If the rollback is over, remove the file by hand (or fix its single line "
        f"'rolled-back-from=<40hex> to=<40hex> at=<epoch>'); the timer resumes on the next fire. "
        f"This alert is sent once per distinct marker content."
    )
    try:
        (sender or _mail_recovery)(subject, body)
    except Exception as exc:  # noqa: BLE001 -- an alert failure must not turn a hold into a deploy
        _err(f"could not SEND the malformed-marker alert (record removed; will retry next fire): {exc!r}")
        try:
            record.unlink()
        except OSError as unlink_exc:
            _err(f"could not remove the alert record {record} ({unlink_exc!r}); that alert will not be retried")
    return True


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Thin subprocess.run wrapper: capture, text, never raises on non-zero exit.

    Raises subprocess.TimeoutExpired / OSError on launch failure (callers handle).
    """
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _sudo_claude(inner: str) -> list[str]:
    """Build the argv for running `inner` (a shell snippet) as the deploy user.

    Build + rsync touch claude-owned dirs, so Recovery sudo's into `claude`. The bun
    PATH export is prepended for build/smoke steps that need it. Single-purpose
    helper so every claude-side call goes through the same sudo shape.
    """
    return ["sudo", "-nu", DEPLOY_USER, "bash", "-c", inner]


def _last_line(result: subprocess.CompletedProcess) -> str:
    """Best-effort short failure detail from a completed process."""
    text = (result.stderr or result.stdout or "").strip()
    if not text:
        return ""
    return text.splitlines()[-1]


# ---------------------------------------------------------------------------
# Pure argv builders (T-6587 PR-2). The timer's steps below and the live kino handler
# (tools/germinate/kino_live.py, which runs them through an injected CommandRunner and
# imports no subprocess) build their commands HERE, so the two cannot drift. Every default
# reproduces the timer's argv byte for byte; tools/test_kino_pwa_autodeploy_argv.py pins that.
# ---------------------------------------------------------------------------

CallRunner = Callable[[list, int], "subprocess.CompletedProcess"]


def fetch_argv(source_dir: str = SOURCE_DIR) -> list[str]:
    return _sudo_claude(f"git -C {source_dir} fetch origin main")


def rev_parse_origin_argv(source_dir: str = SOURCE_DIR) -> list[str]:
    return _sudo_claude(f"git -C {source_dir} rev-parse origin/main")


def pull_argv(source_dir: str = SOURCE_DIR) -> list[str]:
    return _sudo_claude(f"git -C {source_dir} pull --ff-only origin main")


def head_argv(source_dir: str = SOURCE_DIR) -> list[str]:
    return _sudo_claude(f"git -C {source_dir} rev-parse HEAD")


def rev_list_argv(source_dir: str = SOURCE_DIR, limit: int = 500) -> list[str]:
    """Fetched history, oldest first (the live observation's ``known_shas``)."""
    return _sudo_claude(f"git -C {source_dir} rev-list --topo-order --reverse -n {int(limit)} --all")


def build_argv(source_dir: str = SOURCE_DIR, bun_path: str = BUN_PATH) -> list[str]:
    return _sudo_claude(f"export PATH={bun_path}:$PATH; cd {source_dir} && bun run build:web")


def smoke_argv(source_dir: str = SOURCE_DIR, bun_path: str = BUN_PATH) -> list[str]:
    return _sudo_claude(f"export PATH={bun_path}:$PATH; cd {source_dir} && bun run smoke:build")


def install_deps_argv(directory: str, bun_path: str = BUN_PATH) -> list[str]:
    """``bun install --frozen-lockfile`` in an ARCHIVE tree (the rollback stage). Refuses the
    source checkout (and anything under it) outright: the timer path can never install."""

    if not _SAFE_PATH_RE.fullmatch(directory or "") or ".." in directory.split("/"):
        raise ValueError(f"refusing to install dependencies in {directory!r}: not a safe absolute path")
    # '//' and '/./' collapse (".." is already refused); normpath keeps a leading '//' (POSIX), so strip it to one slash.
    norm = "/" + posixpath.normpath(directory).lstrip("/")
    if norm == SOURCE_DIR or norm.startswith(SOURCE_DIR + "/"):
        raise ValueError(f"refusing to install dependencies in the source checkout {SOURCE_DIR}")
    return _sudo_claude(f"export PATH={bun_path}:$PATH; cd {norm} && bun install --frozen-lockfile")


def rsync_argv(source_dir: str = SOURCE_DIR, deploy_dir: str = DEPLOY_DIR) -> list[str]:
    # T-4027: --chmod=g-w (see rsync_to_deploy). T-6587 Q3/K3: no --delay-updates.
    return _sudo_claude(
        "rsync -a --chmod=g-w "
        "--exclude node_modules --exclude .git --exclude web/node_modules "
        f"{source_dir}/ {deploy_dir}/"
    )


def archive_argv(sha: str, scratch_dir: str, source_dir: str = SOURCE_DIR) -> list[str]:
    return _sudo_claude(
        "set -o pipefail; "
        f"mkdir -p {scratch_dir} && git -C {source_dir} archive {sha} | tar -x -C {scratch_dir}"
    )


def restart_argv() -> list[str]:
    return ["sudo", "systemctl", "restart", KINO_UNIT]


def is_active_argv() -> list[str]:
    return ["sudo", "systemctl", "is-active", KINO_UNIT]


# ---------------------------------------------------------------------------
# Pipeline steps. Each returns (ok, detail); the orchestrator maps to exit codes.
# ---------------------------------------------------------------------------


def fetch_origin_sha() -> tuple[bool, str]:
    """fetch origin/main on the source checkout and return its tip SHA.

    Returns (True, sha) or (False, error_detail). git ops run on the claude-owned
    checkout → wrapped with sudo -u claude.
    """
    try:
        res = _run(fetch_argv(), GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git fetch errored: {exc!r}"
    if res.returncode != 0:
        return False, f"git fetch failed (rc={res.returncode}): {_last_line(res)}"

    try:
        res = _run(rev_parse_origin_argv(), GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git rev-parse errored: {exc!r}"
    if res.returncode != 0:
        return False, f"git rev-parse failed (rc={res.returncode}): {_last_line(res)}"
    sha = res.stdout.strip()
    if not sha:
        return False, "git rev-parse returned empty SHA"
    return True, sha


def advance_source(
    reconcile_adapter: ScopedSourceAdapter | None = None,
    target_sha: str | None = None,
) -> tuple[bool, str]:
    """ff-only advance the source checkout to origin/main.

    Uses `git pull --ff-only origin main`. A non-fast-forward (the source checkout
    has diverged from origin/main) ABORTS — we never `git reset --hard`. Returns
    (True, "") or (False, error_detail).
    """
    if reconcile_adapter is not None:
        if not target_sha:
            return False, "scoped repo reconcile requires an exact target SHA"
        try:
            return reconcile_adapter(Path(SOURCE_DIR), target_sha)
        except Exception as exc:  # noqa: BLE001 — pipeline reports a bounded refusal
            return False, f"scoped repo reconcile errored: {exc}"

    try:
        res = _run(pull_argv(), GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git pull --ff-only errored: {exc!r}"
    if res.returncode != 0:
        return False, (
            f"git pull --ff-only failed (rc={res.returncode}) — possible divergence; "
            f"NOT force-resetting: {_last_line(res)}"
        )
    return True, ""


def verify_source_head(
    target_sha: str, source_dir: str = SOURCE_DIR, *, run: CallRunner | None = None
) -> tuple[bool, str]:
    """Independently bind adapter success to the exact deploy target."""
    try:
        res = (run or _run)(head_argv(source_dir), GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"source HEAD verification errored: {exc!r}"
    if res.returncode != 0:
        return False, f"source HEAD verification failed (rc={res.returncode}): {_last_line(res)}"
    observed = res.stdout.strip()
    if observed != target_sha:
        return False, f"source HEAD {observed!r} != deploy target {target_sha!r}"
    return True, ""


def build(source_dir: str = SOURCE_DIR, *, bun_path: str = BUN_PATH, run: CallRunner | None = None) -> tuple[bool, str]:
    """Build at source: `bun run build:web` with the bun PATH exported."""
    try:
        res = (run or _run)(build_argv(source_dir, bun_path), BUILD_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"build errored: {exc!r}"
    if res.returncode != 0:
        return False, f"build failed (rc={res.returncode}): {_last_line(res)}"
    return True, ""


def smoke(source_dir: str = SOURCE_DIR, *, bun_path: str = BUN_PATH, run: CallRunner | None = None) -> tuple[bool, str]:
    """Smoke GATE: `bun run smoke:build` — asserts build/web/{index.html,
    manifest.webmanifest, sw.js}. If this fails the caller must NOT rsync/restart.
    """
    try:
        res = (run or _run)(smoke_argv(source_dir, bun_path), SMOKE_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"smoke errored: {exc!r}"
    if res.returncode != 0:
        return False, f"smoke:build failed (rc={res.returncode}): {_last_line(res)}"
    return True, ""


def rsync_to_deploy(
    source_dir: str = SOURCE_DIR, deploy_dir: str = DEPLOY_DIR, *, run: CallRunner | None = None
) -> tuple[bool, str]:
    """rsync source → deployment copy. NO --delete (per the SOP); exclude deps/vcs.

    Runs as claude (both dirs are claude-owned). Trailing slash on the source so
    contents (not the dir itself) are mirrored, matching the SOP command exactly.
    """
    # T-4027: --chmod=g-w. The source checkout's files are claude:pantheon-shared
    # rw-rw-r--, and `-a` copied that group-write into /opt, which let any
    # pantheon-shared seat edit the code kino executes (src/daemon/main.ts) and
    # the served bundles. Dirs too: nothing but this rsync (as the owner, claude)
    # writes /opt, so no group needs write there.
    try:
        res = (run or _run)(rsync_argv(source_dir, deploy_dir), RSYNC_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"rsync errored: {exc!r}"
    if res.returncode != 0:
        return False, f"rsync failed (rc={res.returncode}): {_last_line(res)}"
    return True, ""


_SHA_RE = re.compile(r"[0-9a-f]{40}")
_SAFE_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]+")


def materialize_revision(
    sha: str, scratch_dir: str, source_dir: str = SOURCE_DIR, *, run: CallRunner | None = None
) -> tuple[bool, str]:
    """Export ``sha`` from the source checkout into ``scratch_dir`` (read-only `git archive`).

    T-5966 K3 rollback building block: the previous revision is rebuilt from an
    archive of it, so the source checkout's HEAD never moves (no second ff or
    rewind path). Runs as claude like every other source-side call. The timer
    never calls it; the dark live kino leg's rollback does (T-6587 PR-2, through
    an injected ``run`` and a ``source_dir``; K1: live use is a separate operator step).

    DEFERRED (T-5966 flag 3, unverified live): an archive tree has no
    node_modules, so a live rollback build needs them linked from the checkout
    or installed; until then the build or smoke fails closed, never silently.
    """

    if not _SHA_RE.fullmatch(sha or ""):
        return False, f"refusing to materialize {sha!r}: not a full 40-hex SHA"
    if not _SAFE_PATH_RE.fullmatch(scratch_dir or "") or ".." in scratch_dir.split("/"):
        return False, f"refusing to materialize into {scratch_dir!r}: not a safe absolute path"
    try:
        res = (run or _run)(archive_argv(sha, scratch_dir, source_dir), GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git archive errored: {exc!r}"
    if res.returncode != 0:
        return False, f"git archive failed (rc={res.returncode}): {_last_line(res)}"
    return True, ""


def restart_kino(*, run: CallRunner | None = None) -> tuple[bool, str]:
    """`sudo systemctl restart kino` (bare `kino` form — Recovery's NOPASSWD token)."""
    try:
        res = (run or _run)(restart_argv(), RESTART_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"systemctl restart errored: {exc!r}"
    if res.returncode != 0:
        return False, f"systemctl restart kino failed (rc={res.returncode}): {_last_line(res)}"
    return True, ""


def verify_active(
    *,
    run: CallRunner | None = None,
    now: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[bool, str]:
    """Poll `sudo systemctl is-active kino` until 'active' or timeout.

    ``now``/``sleep`` default to ``time.time``/``time.sleep`` resolved at call time; the live
    handler injects a fake clock so no test ever really sleeps (T-6587 G4)."""
    cmd = is_active_argv()
    clock = now or time.time
    nap = sleep or time.sleep
    deadline = clock() + ISACTIVE_TIMEOUT
    last_state = "unknown"
    while clock() < deadline:
        try:
            res = (run or _run)(cmd, RESTART_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, f"systemctl is-active errored: {exc!r}"
        last_state = (res.stdout or "").strip() or "unknown"
        if last_state == "active":
            return True, "active"
        if last_state == "failed":
            return False, "kino is-active: failed"
        nap(ISACTIVE_POLL_INTERVAL)
    return False, f"is-active timeout after {ISACTIVE_TIMEOUT}s; last state: {last_state}"


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


# T-5966: the one stage order, shared by the timer pipeline (`_deploy`) and the typed
# kino component leg. Each entry is (stage, exit code on failure); the failure and
# success texts live in the table below so the journal lines stay byte-identical.
GATED_STAGES: tuple[tuple[str, int], ...] = (
    ("build", EXIT_BUILD),
    ("smoke", EXIT_SMOKE),
    ("rsync", EXIT_RSYNC),
    ("restart", EXIT_RESTART),
    ("verify_active", EXIT_ISACTIVE),
)

# stage -> (failure text with {deploy_dir}/{detail}, success log line with {deploy_dir})
_STAGE_TEXT: dict[str, tuple[str, str]] = {
    "build": (
        "build failed; NOT touching {deploy_dir}, NOT restarting kino: {detail}",
        "build:web succeeded",
    ),
    "smoke": (
        "smoke:build GATE failed; ABORTING before rsync/restart "
        "(live PWA + kino untouched, state file unchanged): {detail}",
        "smoke:build GATE passed — proceeding to rsync + restart",
    ),
    "rsync": (
        "rsync failed; NOT restarting kino, state file unchanged: {detail}",
        "rsync to {deploy_dir} succeeded",
    ),
    "restart": (
        "kino restart failed; state file unchanged: {detail}",
        "kino restart issued",
    ),
    "verify_active": (
        "kino is-active verification failed; state file unchanged: {detail}",
        "kino is-active: active",
    ),
}


def run_gated_stages(
    steps: Mapping[str, Callable[[], tuple[bool, str]]],
    *,
    stages: tuple[tuple[str, int], ...] | None = None,
    log: Callable[[str], None] | None = None,
    err: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """Run ``steps`` in GATED_STAGES order; stop at the first failure.

    Returns (EXIT_OK, "") or (the failed stage's exit code, its detail). Smoke is
    the gate: a build/smoke failure returns before rsync/restart ever run.
    ``log``/``err`` default to the module loggers, resolved at call time.
    """

    emit_log = log or _log
    emit_err = err or _err
    for stage, exit_code in GATED_STAGES if stages is None else stages:
        fail_text, ok_text = _STAGE_TEXT[stage]
        ok, detail = steps[stage]()
        if not ok:
            emit_err(fail_text.format(deploy_dir=DEPLOY_DIR, detail=detail))
            return exit_code, detail
        emit_log(ok_text.format(deploy_dir=DEPLOY_DIR))
    return EXIT_OK, ""


def _deploy(
    target_sha: str,
    reconcile_adapter: ScopedSourceAdapter | None = None,
) -> int:
    """Run the smoke-gated deploy pipeline for target_sha. Returns an exit code.

    Ordering is fail-soft + smoke-gated: build → smoke (GATE) → rsync → restart →
    verify. A build/smoke failure returns BEFORE rsync/restart, so a broken bundle
    never reaches /opt and kino is never restarted on bad code. The state file is
    advanced ONLY after verify passes.
    """
    if reconcile_adapter is None:
        try:
            reconcile_adapter = _production_reconcile_adapter()
        except Exception as exc:  # noqa: BLE001 — bounded pipeline refusal
            _err(f"supervisor reconcile channel refused: {exc}")
            return EXIT_ADVANCE

    # 1. Advance the source checkout to the target tip (ff-only; abort on divergence).
    ok, detail = (
        advance_source()
        if reconcile_adapter is None
        else advance_source(reconcile_adapter, target_sha)
    )
    if not ok:
        _err(f"source advance failed: {detail}")
        return EXIT_ADVANCE
    _log("source checkout advanced to origin/main (ff-only)")

    if reconcile_adapter is not None:
        ok, detail = verify_source_head(target_sha)
        if not ok:
            _err(f"source advance verification failed: {detail}")
            return EXIT_ADVANCE
        _log(f"source HEAD independently verified at deploy target {target_sha}")

    # 2-6. build -> smoke (GATE) -> rsync -> restart -> is-active (see GATED_STAGES).
    code, _detail = run_gated_stages(
        {
            "build": lambda: build(),
            "smoke": lambda: smoke(),
            "rsync": lambda: rsync_to_deploy(),
            "restart": lambda: restart_kino(),
            "verify_active": lambda: verify_active(),
        }
    )
    if code != EXIT_OK:
        return code

    # 7. Fully verified → advance the state file. Only now.
    _write_last_sha(target_sha)
    _log(f"deploy verified end-to-end; recorded last-deployed SHA {target_sha}")
    clear_rollback_hold_after_deploy(target_sha)  # T-6587: only after success, only for a different sha
    return EXIT_OK


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="kino_pwa_autodeploy", description=__doc__.splitlines()[0])
    parser.add_argument("--clear-hold", action="store_true", help="release the rolled-back-from hold (needs --confirm)")
    parser.add_argument("--confirm", default=None, help="the held sha, to confirm --clear-hold")
    return parser.parse_args([] if argv is None else argv)


def main(
    argv: list[str] | None = None,
    *,
    reconcile_adapter: ScopedSourceAdapter | None = None,
    alert_sender: Callable[[str, str], None] | None = None,
) -> int:
    """Run one poll/deploy cycle. See module docstring for exit codes."""

    args = _parse_args(argv)
    if args.clear_hold:
        # An operator release: independent of the timer's enable flag, but one deployer at a time.
        try:
            with deploy_lock():
                return clear_hold(args.confirm)
        except DeployLockUnavailable as exc:
            _err(str(exc))
            return EXIT_GENERIC
        except DeployLockHeld as exc:
            _err(str(exc))
            return EXIT_LOCK

    if not _is_enabled():
        _log("autodeploy disabled; PANTHEON_PWA_AUTODEPLOY_ENABLED not set to '1'; exiting")
        return EXIT_OK

    # Concurrency guard: non-blocking flock so two timer fires can't deploy
    # concurrently. Mirrors handoff_and_restart.sh — hold the fd for the whole
    # process lifetime (implicit release on exit). Keep a module-level reference
    # so the fd is not garbage-collected (which would release the lock).
    try:
        lock_fd = acquire_deploy_lock()
    except DeployLockUnavailable as exc:
        _err(str(exc))
        return EXIT_GENERIC
    except DeployLockHeld as exc:
        _err(str(exc))
        return EXIT_LOCK
    # Keep the fd alive for the rest of main(); released when the process exits.
    main._lock_fd = lock_fd  # type: ignore[attr-defined]

    # T-6587: a malformed marker holds BEFORE any fetch (it needs no origin knowledge). Exit 0 plus
    # one mail, because exit 0 bypasses OnFailure; if the one-shot record cannot be persisted, hold
    # and send nothing but exit non-zero so OnFailure reports it (Recovery D15).
    hold = read_rollback_hold()
    if hold.status == "invalid":
        _err(f"rolled-back-from marker invalid; holding all deploys: {hold.detail}")
        return EXIT_OK if _alert_invalid_hold(hold, alert_sender) else EXIT_HOLD_ALERT_UNRECORDABLE

    # Determine origin/main's current tip.
    ok, sha_or_detail = fetch_origin_sha()
    if not ok:
        _err(f"could not determine origin/main SHA: {sha_or_detail}")
        return EXIT_FETCH
    origin_sha = sha_or_detail

    # T-6587 rollback hold: after a rollback the checkout sits at the bad revision, so origin/main
    # == held must not redeploy it. A malformed marker holds too (never deploy on a marker we
    # cannot read) and alerts once, because exit 0 bypasses OnFailure.
    if hold.status == "held" and origin_sha == hold.bad_sha:
        _log(f"origin/main {origin_sha} is the rolled-back revision; holding (rolled-back-from marker)")
        return EXIT_OK

    # Idempotency gate: only deploy when origin/main has advanced beyond the
    # recorded last-deployed SHA.
    last_sha = _read_last_sha()
    if last_sha == origin_sha:
        _log(f"origin/main ({origin_sha}) matches last-deployed SHA; nothing to do")
        return EXIT_OK

    if last_sha is None:
        _log(
            f"no recorded last-deployed SHA; origin/main is {origin_sha}; "
            f"treating as a deploy-needed first run"
        )
    else:
        _log(f"origin/main advanced: {last_sha} -> {origin_sha}; deploying")

    if reconcile_adapter is None:
        return _deploy(origin_sha)
    return _deploy(origin_sha, reconcile_adapter)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
