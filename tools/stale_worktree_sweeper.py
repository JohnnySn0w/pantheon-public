#!/usr/bin/env python3
"""Stale git-worktree sweeper (T-1324 part b / 2026-06-25 VPS disk-full).

The recurring disk consumer: agents spawn throwaway build worktrees (e.g.
/tmp/echo-T-1312) during arcs, each carrying a 10-20G Rust `target/`. If the arc
closes without removing them, they accumulate until the root FS fills — which on
2026-06-25 hit 100% and silently failed cargo/git writes across every account. The
disk monitor (T-1324 part a) alerts after the fact; this sweeps the cause.

It is CONSERVATIVE by construction — it removes a worktree only when ALL hold:
  1. it is NOT the repo's main/canonical checkout;
  2. its path is a throwaway location (default: under /tmp);
  3. its working tree is CLEAN: no uncommitted tracked changes AND no untracked,
     non-ignored files (`git status --porcelain --untracked-files=normal` empty;
     build artifacts under a gitignored `target/` don't count, but notes or a
     half-written new file do — T-4675);
  4. its HEAD is an ANCESTOR of origin/main (i.e. fully merged), OR (T-4674, squash
     merges) merging HEAD into origin/main would change nothing, so its content is
     already in main — so removing it can never lose unmerged work;
  5. no installed or loaded system/user service names the worktree (or a child)
     in WorkingDirectory or ExecStart. The systemd inventory is all-or-nothing:
     any unreadable manager keeps every worktree (T-5764).

T-2616 (2026-08-06): a worktree younger than PANTHEON_WORKTREE_MIN_AGE_MIN minutes
(default 60) is EXEMPT even when 3+4 both hold — a freshly pre-staged agent
worktree (HO dispatch discipline: `git worktree add` on `agent/<task>` before an
implementer writes any code) is empty, clean, and sits on origin/main HEAD,
otherwise indistinguishable from an abandoned merged worktree. See
`_worktree_age_minutes` for the age signal and its fail-safe-toward-sweeping
direction when unmeasurable.

Cross-account: each repo and user manager is read as its owning unix user via
`sudo -n`. Dry-run by DEFAULT (lists what would go + reclaimable size); pass --clean
to actually remove via `git worktree remove --force` (force only discards the
gitignored build cache, never tracked/unmerged work — guards 3–5 proved those safe).
Exit 0 always.

T-6670: standalone full clones under /tmp (invisible to `git worktree list`) are
REPORT-ONLY. They are classified and listed (`STANDALONE <path> owner=<u>
verdict=<removable-candidate|keep> reason=<...>`), in dry-run and --clean alike,
but NEVER removed: deletion needs a privileged cross-user process probe that is a
separate decision.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import getpass
import json
import os
import pwd
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import agent_role_map

# (owner_unix_user, main_checkout_path) repos that spawn throwaway worktrees.
REPOS = [
    ("claude", "/home/claude/echo-prismatic"),
    ("claude", "/home/claude/pantheon-config"),
    ("agent-specialist", "/home/agent-specialist/pantheon-config"),
    ("agent-recovery", "/home/agent-recovery/pantheon-config"),
    # T-4674: pantheon-pwa clones spawn /tmp agent and review worktrees too.
    ("claude", "/home/claude/pantheon-pwa"),
    ("agent-recovery", "/home/agent-recovery/work/pantheon-pwa"),
]

# Where standalone clones are scanned for (report-only; T-6670).
STANDALONE_ROOT = "/tmp"

# A worktree is "throwaway" (eligible) only if its path starts with one of these.
THROWAWAY_PREFIXES = tuple(
    os.environ.get("PANTHEON_WORKTREE_THROWAWAY_PREFIXES", "/tmp/").split(",")
)

# Don't alert/sweep worktrees smaller than this (GiB) in the size summary — tiny
# ones aren't worth the churn (still removed if eligible; this is just reporting).
MIN_REPORT_GIB = float(os.environ.get("PANTHEON_WORKTREE_MIN_REPORT_GIB", "1"))

# T-2616: a worktree younger than this (minutes) is EXEMPT from removal even when
# guards 3+4 both pass — see `_worktree_age_minutes` / `classify`.
MIN_AGE_MIN = float(os.environ.get("PANTHEON_WORKTREE_MIN_AGE_MIN", "60"))


@dataclass(frozen=True)
class UnitReference:
    """One installed or loaded systemd service's path-bearing directives."""

    manager: str
    unit: str
    working_directory: str
    exec_start: str


def _run(user: str, args: list[str], *, cwd: str | None = None, timeout: int = 60):
    """Run a command as `user` (self → direct, sibling → sudo -n). Returns CompletedProcess."""
    me = getpass.getuser()
    cmd = args if user == me else ["sudo", "-n", "-u", user, *args]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)


def _git(user: str, repo: str, *args: str, timeout: int = 60):
    return _run(user, ["git", "-C", repo, *args], timeout=timeout)


def _systemctl(user: str | None, user_manager: bool, args: list[str]):
    """Read one systemd manager, including sibling user managers.

    The bash wrapper expands only ``id -u`` after sudo has changed identity;
    every systemctl argument remains an argv item, so a unit name is never shell
    text.  System-manager reads run directly under the sweeper account.
    """
    if not user_manager:
        return _run(getpass.getuser(), ["systemctl", *args])
    assert user is not None
    return _run(
        user,
        [
            "bash", "-c",
            'XDG_RUNTIME_DIR=/run/user/$(id -u) exec systemctl --user "$@"',
            "systemctl", *args,
        ],
    )


def _unit_names(text: str) -> set[str]:
    """First-column service names from list-unit-files/list-units output."""
    names: set[str] = set()
    for raw in text.splitlines():
        fields = raw.strip().split()
        if not fields:
            continue
        if fields[0] in {"●", "*"}:
            fields = fields[1:]
        if fields and fields[0].endswith(".service"):
            names.add(fields[0])
    return names


def _parse_show_references(
    text: str, manager: str, account: str | None, requested: list[str],
) -> tuple[list[UnitReference], str | None]:
    """Parse a complete ``systemctl show`` batch or return a fail-closed error."""
    refs: list[UnitReference] = []
    blocks = re.split(r"\n\s*\n", text.strip()) if text.strip() else []
    if len(blocks) != len(requested):
        return [], f"show returned {len(blocks)}/{len(requested)} unit blocks"

    required = {
        "Id", "Names", "LoadState", "ActiveState", "WorkingDirectory",
    }
    returned_names: set[str] = set()
    home = f"/home/{account}" if account else ""
    for block_number, block in enumerate(blocks, start=1):
        values: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if not sep or not key:
                return [], f"show block {block_number} has malformed property output"
            if key in values:
                if key == "ExecStart":
                    values[key] += "\n" + value
                    continue
                return [], f"show block {block_number} repeats property {key}"
            values[key] = value
        missing = sorted(required - values.keys())
        if missing:
            return [], (
                f"show block {block_number} missing properties: {', '.join(missing)}"
            )
        unit = values["Id"]
        if not unit:
            return [], f"show block {block_number} has empty Id"
        try:
            names = set(shlex.split(values["Names"]))
        except ValueError as exc:
            return [], f"show block {block_number} has malformed Names: {exc}"
        if unit not in names:
            return [], f"show block {block_number} Id {unit} absent from Names"
        returned_names.update(names)
        working = values["WorkingDirectory"]
        # systemd legitimately omits ExecStart for services with only ExecStop
        # (for example blk-availability.service) and for not-found/masked unit
        # file entries.  Absence is therefore semantically empty, not evidence
        # of a truncated response; the identity/state/path keys above are the
        # required response envelope.
        exec_start = values.get("ExecStart", "")
        if account:
            working = working.replace("%h", home).replace("%u", account)
            exec_start = exec_start.replace("%h", home).replace("%u", account)
        refs.append(UnitReference(manager, unit, working, exec_start))
    missing_units = sorted(set(requested) - returned_names)
    if missing_units:
        return [], f"show omitted requested units: {', '.join(missing_units)}"
    return refs, None


def _parse_cat_reference(
    text: str, manager: str, unit: str, account: str | None,
) -> tuple[UnitReference | None, str | None]:
    """Conservative path directives from an installed template's merged files."""
    logical_lines: list[str] = []
    pending: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if pending and (not line or line.startswith(("#", ";"))):
            # systemd.syntax: comments/blank lines between continued physical
            # lines do not terminate the logical line.
            continue
        if not pending and (not line or line.startswith(("#", ";"))):
            continue
        continued = line.endswith("\\")
        segment = line[:-1].rstrip() if continued else line
        pending.append(segment)
        if not continued:
            logical_lines.append(" ".join(pending))
            pending = []
    if pending:
        return None, "dangling continuation in merged unit definition"

    working: list[str] = []
    exec_start: list[str] = []
    for line in logical_lines:
        if line.startswith("WorkingDirectory="):
            working.append(line.partition("=")[2])
        elif line.startswith("ExecStart="):
            exec_start.append(line.partition("=")[2])
        elif not (line.startswith("[") and line.endswith("]")) and "=" not in line:
            return None, f"malformed logical line in merged unit definition: {line[:80]}"
    home = f"/home/{account}" if account else ""
    working_text = "\n".join(working)
    exec_text = "\n".join(exec_start)
    if account:
        working_text = working_text.replace("%h", home).replace("%u", account)
        exec_text = exec_text.replace("%h", home).replace("%u", account)
    # Keeping reset/overridden directives over-approximates references.  That
    # can retain an extra worktree; discarding one from an imperfect parser is
    # the unsafe direction.
    return UnitReference(manager, unit, working_text, exec_text), None


def systemd_unit_references(
    *, accounts: tuple[str, ...] | None = None, include_system: bool = True,
) -> tuple[tuple[UnitReference, ...], str | None]:
    """Inventory installed OR loaded service paths across the fleet.

    Returns ``(references, None)`` only after every selected manager answered
    both inventory probes and every batched ``show``.  Any missing manager or
    command failure returns an error; ``sweep`` then keeps every worktree.  A
    partial inventory must never authorize deletion.
    """
    accounts = accounts if accounts is not None else agent_role_map.fleet_accounts()
    scopes: list[tuple[str | None, bool, str]] = []
    if include_system:
        scopes.append((None, False, "system"))
    scopes.extend((account, True, f"user:{account}") for account in accounts)
    refs: list[UnitReference] = []
    for account, user_manager, label in scopes:
        names: set[str] = set()
        inventories = (
            ["list-unit-files", "--type=service", "--no-legend", "--no-pager", "--full"],
            ["list-units", "--type=service", "--all", "--no-legend", "--no-pager",
             "--plain", "--full"],
        )
        for args in inventories:
            result = _systemctl(account, user_manager, args)
            if result.returncode != 0:
                return (), f"{label} {args[0]} rc={result.returncode}"
            names.update(_unit_names(result.stdout))
        # An uninstantiated template (foo@.service) cannot be passed to `show`;
        # systemd rejects the entire batch.  `cat` is the authoritative merged
        # installed definition for those.  Instantiated/ordinary units use show,
        # which also includes generated/transient active services.
        templates = sorted(name for name in names if "@." in name)
        for unit in templates:
            result = _systemctl(account, user_manager, ["cat", "--", unit])
            if result.returncode != 0:
                return (), f"{label} cat {unit} rc={result.returncode}"
            ref, parse_error = _parse_cat_reference(result.stdout, label, unit, account)
            if parse_error is not None:
                return (), f"{label} cat {unit}: {parse_error}"
            assert ref is not None
            refs.append(ref)
        ordered = sorted(name for name in names if "@." not in name)
        for start in range(0, len(ordered), 64):
            chunk = ordered[start:start + 64]
            args = [
                "show", "--all",
                "--property=Id", "--property=Names",
                "--property=LoadState", "--property=ActiveState",
                "--property=WorkingDirectory", "--property=ExecStart", "--",
                *chunk,
            ]
            result = _systemctl(account, user_manager, args)
            if result.returncode != 0:
                return (), f"{label} show rc={result.returncode}"
            parsed, parse_error = _parse_show_references(
                result.stdout, label, account, chunk
            )
            if parse_error is not None:
                return (), f"{label} {parse_error}"
            refs.extend(parsed)
    return tuple(refs), None


def _reference_for_path(path: str, references: tuple[UnitReference, ...]) -> UnitReference | None:
    """First unit whose WorkingDirectory/ExecStart names path or a child of it."""
    needle = os.path.realpath(path).rstrip("/")
    # Boundary after the path rejects a sibling prefix such as /tmp/wt-other.
    pattern = re.compile(re.escape(needle) + r"(?=$|[/\s;,}\"'])")
    for ref in references:
        if pattern.search(ref.working_directory) or pattern.search(ref.exec_start):
            return ref
    return None


def _du_bytes(user: str, path: str) -> int:
    """Apparent size via `du -s -B1` (report-only); 0 when unmeasurable."""
    try:
        res = _run(user, ["du", "-s", "-B1", path], timeout=120)
        if res.stdout.strip():
            return int(res.stdout.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0


def _du_gib(user: str, path: str) -> float:
    try:
        res = _run(user, ["du", "-sb", path], timeout=120)
        # du prints a valid grand total even when it exits NONZERO from an
        # unreadable subdir; use the total rather than discarding it for rc!=0
        # (same du semantics fixed in disk_usage_monitor per T-3441). This is
        # report-only (size never gates removal), so the effect is just a more
        # honest reclaim-size summary when a worktree has an unreadable subdir.
        if res.stdout.strip():
            return int(res.stdout.split()[0]) / (1024 ** 3)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0.0


def list_worktrees(user: str, repo: str) -> list[dict]:
    """Parse `git worktree list --porcelain` into dicts: {path, head, branch, bare, main}."""
    res = _git(user, repo, "worktree", "list", "--porcelain")
    if res.returncode != 0:
        return []
    trees, cur = [], {}
    for line in res.stdout.splitlines():
        if not line.strip():
            if cur:
                trees.append(cur)
                cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur = {"path": val, "head": None, "branch": None, "detached": False}
        elif key == "HEAD":
            cur["head"] = val
        elif key == "branch":
            cur["branch"] = val
        elif key == "detached":
            cur["detached"] = True
    if cur:
        trees.append(cur)
    # First entry is the main checkout.
    for i, t in enumerate(trees):
        t["main"] = (i == 0) or (os.path.realpath(t["path"]) == os.path.realpath(repo))
    return trees


def _standalone_candidates(root: str = "/tmp", *, registered: set[str] = ()) -> list[str]:
    """Find direct child git checkouts that are not registered worktrees.

    Only real directories are considered.  A linked worktree whose ``.git``
    file points at a vanished administrative directory is returned as an
    orphan candidate so the caller can report it, but it is never implicitly
    treated as removable without provenance.
    """
    out: list[str] = []
    base = Path(root)
    try:
        children = list(base.iterdir())
    except OSError:
        return []
    registered_real = {os.path.realpath(p) for p in registered}
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            real = os.path.realpath(str(child))
            if real in registered_real:
                continue
            git = child / ".git"
            if git.is_dir():
                out.append(str(child))
            elif git.is_file():
                out.append(str(child))  # classify reports orphaned provenance
        except OSError:
            continue
    return sorted(out)


def _under(target: str, needle: str) -> bool:
    if target.endswith(" (deleted)"):
        target = target[: -len(" (deleted)")]
    return target == needle or target.startswith(needle + "/")


def _process_references(path: str, proc_root: str = "/proc") -> tuple[bool, str | None]:
    """Return (referenced, reason); anything unreadable fails closed (referenced).

    Per process it inspects the cwd and root links, every /proc/<pid>/fd target
    and a CARGO_TARGET_DIR in environ that points into the candidate.  Only a
    process that vanished mid-scan (ENOENT/ESRCH) is skipped; a permission error
    on another account's process means "cannot prove it is free" -> keep.
    os.readlink keeps the fail-closed behaviour explicit: an unreadable link
    raises here and is reported, rather than relying on how realpath handles it.
    """
    needle = os.path.realpath(path).rstrip("/")
    try:
        entries = list(Path(proc_root).iterdir())
    except OSError as exc:
        return True, f"cannot inspect {proc_root}: {exc}"
    gone = (FileNotFoundError, ProcessLookupError)
    for entry in entries:
        if not entry.name.isdigit():
            continue
        for field in ("cwd", "root"):
            try:
                target = os.readlink(str(entry / field))
            except gone:
                break
            except OSError as exc:
                return True, f"cannot inspect {entry}/{field}: {exc.strerror or exc}"
            if _under(target, needle):
                return True, f"process {entry.name} {field} references path"
        try:
            fds = os.listdir(str(entry / "fd"))
        except gone:
            continue
        except OSError as exc:
            return True, f"cannot inspect {entry}/fd: {exc.strerror or exc}"
        for fd in fds:
            try:
                target = os.readlink(str(entry / "fd" / fd))
            except gone:
                continue
            except OSError as exc:
                return True, f"cannot inspect {entry}/fd/{fd}: {exc.strerror or exc}"
            if _under(target, needle):
                return True, f"process {entry.name} has fd open under path"
        try:
            environ = (entry / "environ").read_bytes()
        except gone:
            continue
        except OSError as exc:
            return True, f"cannot inspect {entry}/environ: {exc.strerror or exc}"
        for item in environ.split(b"\0"):
            if item.startswith(b"CARGO_TARGET_DIR="):
                value = os.fsdecode(item.split(b"=", 1)[1])
                if _under(os.path.realpath(value), needle):
                    return True, f"process {entry.name} CARGO_TARGET_DIR points into path"
    return False, None


def _owner_name(path: str) -> tuple[str | None, str | None]:
    try:
        return pwd.getpwuid(os.stat(path).st_uid).pw_name, None
    except (OSError, KeyError) as exc:
        return None, f"ownership unreadable: {exc}"


def _git_out(user: str, path: str, *args: str):
    # --no-optional-locks == GIT_OPTIONAL_LOCKS=0 and survives `sudo -n -u`, which
    # would drop an env var: a report must not race a live user's index.lock.
    return _run(user, ["git", "--no-optional-locks", "-C", path, *args])


def classify_standalone(
    user: str, path: str, *, unit_references: tuple[UnitReference, ...] = (),
) -> tuple[bool, str]:
    """Verdict for an unregistered standalone checkout: (removable-candidate, reason).

    REPORT-ONLY (T-6670): nothing here authorises deletion.  True means "every
    guard below passed", False carries the first specific reason it must be kept.

    Known limit: another repo may borrow objects from this clone through its own
    objects/info/alternates.  That is not detectable from here without scanning
    every repo on the host, so a removable-candidate verdict cannot rule it out.
    (The reverse direction, this clone borrowing from another, is guard (e).)
    """
    if not any(os.path.realpath(path).startswith(os.path.realpath(p).rstrip("/") + "/")
               for p in THROWAWAY_PREFIXES):
        return False, "not a throwaway path"
    owner, owner_error = _owner_name(path)
    if owner_error:
        return False, owner_error
    if owner != user:
        return False, f"OWNER-MISMATCH ({owner or 'unknown'} != {user})"
    ref = _reference_for_path(path, unit_references)
    if ref is not None:
        return False, f"SYSTEMD-REFERENCED by {ref.manager} {ref.unit}"
    busy, busy_reason = _process_references(path)  # (h) fail-closed probe
    if busy:
        return False, f"PROCESS-REFERENCED ({busy_reason})"
    age = _worktree_age_minutes(user, path)
    if age is None:
        return False, "PROVENANCE-UNKNOWN (age unreadable)"
    if age < MIN_AGE_MIN:
        return False, f"too young ({age:.1f}m < {MIN_AGE_MIN:.0f}m threshold)"
    gitfile = Path(path) / ".git"
    if gitfile.is_file():  # (f) a linked worktree, whatever its parent is
        try:
            text = gitfile.read_text(encoding="utf-8").strip()
        except OSError:
            return False, "PROVENANCE-UNKNOWN (gitdir unreadable)"
        if not text.startswith("gitdir:") or not Path(text.split(":", 1)[1].strip()).exists():
            return False, "ORPHANED-LINKED (parent repository missing)"
        return False, "LINKED-WORKTREE (.git is a file; its parent repository owns the data)"
    if not gitfile.is_dir():
        return False, "PROVENANCE-UNKNOWN (no .git)"
    st = _git_out(user, path, "status", "--porcelain", "--ignored", "--untracked-files=normal")
    if st.returncode != 0:
        return False, f"status failed (rc={st.returncode})"
    lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
    dirty = [ln for ln in lines if not ln.startswith("!!")]
    ignored = [ln for ln in lines if ln.startswith("!!")]
    if dirty:
        return False, "dirty (uncommitted changes or untracked files)"
    remote = _git_out(user, path, "remote", "get-url", "origin")
    if remote.returncode != 0 or not remote.stdout.strip():
        return False, "REMOTE-UNKNOWN (origin unavailable)"
    branch = _git_out(user, path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:  # (b)
        return False, "HEAD-DETACHED (no branch records what this checkout is for)"
    refs = _git_out(user, path, "for-each-ref", "--format=%(refname)", "refs/heads")
    if refs.returncode != 0:
        return False, f"REFS-UNREADABLE (for-each-ref rc={refs.returncode})"
    heads = [r.strip() for r in refs.stdout.splitlines() if r.strip()]
    for name in heads:  # (c) any agent/T-NNN[-suffix] branch, checked out or not
        if re.fullmatch(r"refs/heads/agent/T-\d+(-.+)?", name):
            return False, f"OPEN-BRANCH ({name[len('refs/heads/'):]})"
    wts = _git_out(user, path, "worktree", "list", "--porcelain")  # (d)
    if wts.returncode != 0:
        return False, f"WORKTREES-UNREADABLE (rc={wts.returncode})"
    linked = sum(1 for ln in wts.stdout.splitlines() if ln.startswith("worktree ")) - 1
    if linked > 0:
        return False, f"HAS-LINKED-WORKTREES ({linked})"
    if (gitfile / "objects" / "info" / "alternates").exists():  # (e)
        return False, "ALTERNATES (objects/info/alternates borrows from another repo)"
    stash = _git_out(user, path, "rev-parse", "--quiet", "--verify", "refs/stash")
    to_check = list(heads) + (["refs/stash"] if stash.returncode == 0 else [])
    unpushed = []
    for name in to_check:  # (a) every local ref must be inside some origin ref
        sha = _git_out(user, path, "rev-parse", "--verify", name)
        if sha.returncode != 0:
            return False, f"REFS-UNREADABLE ({name})"
        cont = _git_out(user, path, "for-each-ref", "--format=%(refname)",
                        "--contains", sha.stdout.strip(), "refs/remotes/origin")
        if cont.returncode != 0:
            return False, f"REFS-UNREADABLE (--contains {name})"
        if not cont.stdout.strip():
            unpushed.append(name)
    if unpushed:
        return False, "UNPUSHED-REFS (not contained in any origin ref: " + ", ".join(unpushed) + ")"
    if ignored:  # (g) build caches and notes git cannot restore
        return False, f"IGNORED-CONTENT ({len(ignored)} gitignored entr{'y' if len(ignored) == 1 else 'ies'})"
    return True, "standalone clone clean, aged, process-free, origin-preserved"


def _worktree_age_minutes(user: str, path: str) -> float | None:
    """Age of the worktree at `path`, in minutes, or None if unmeasurable.

    Uses the birth time of `<path>/.git` — the gitlink file `git worktree add`
    writes once and never rewrites afterward. That rules out two signals the
    T-2616 incident showed are unstable: the `.git/worktrees/<name>/` admin-dir
    mtime (bumped by a sweep run itself) and its `index` file (rewritten by
    every `git add`/`commit`). Birth time isn't exposed by Python's os.stat()
    on Linux, so this shells out via the existing cross-account `_run()` path,
    same as the git status/merge-base calls below.

    Returns None — "unknown", never "young" — when birth time can't be read
    (stat failure) or the filesystem/kernel doesn't expose it (`%W` == 0).
    Callers must treat None as falling through to the pre-T-2616 behavior.
    """
    res = _run(user, ["stat", "-c", "%W", f"{path}/.git"])
    if res.returncode != 0:
        return None
    try:
        birth = int(res.stdout.strip())
    except ValueError:
        return None
    if birth <= 0:
        return None
    return (time.time() - birth) / 60.0


def classify(
    user: str, repo: str, wt: dict, *,
    unit_references: tuple[UnitReference, ...] = (),
) -> tuple[bool, str]:
    """Return (removable, reason). Conservative — removable only if every guard passes."""
    path = wt["path"]
    if wt.get("main"):
        return False, "main checkout"
    if not path.startswith(THROWAWAY_PREFIXES):
        return False, f"not a throwaway path ({path})"
    ref = _reference_for_path(path, unit_references)
    if ref is not None:
        return False, f"SYSTEMD-REFERENCED by {ref.manager} {ref.unit}"
    # T-2616 age guard: a freshly pre-staged agent worktree is empty+clean with
    # HEAD == origin/main, satisfying guards 3+4 below — indistinguishable from
    # an abandoned merged worktree without age as a discriminator. Exempt only
    # when age is KNOWN and below threshold; unmeasurable age falls through to
    # guards 3+4 unchanged (never grants exemption on missing data), but warns
    # loudly — a silently-unmeasurable signal would make this guard a no-op.
    age_min = _worktree_age_minutes(user, path)
    if age_min is None:
        print(
            f"[WARN] {path}: worktree age unmeasurable (stat -c %W of .git "
            f"failed or unsupported) — NOT exempting from sweep guards; if "
            f"this fires broadly the T-2616 age guard is a silent no-op.",
            file=sys.stderr, flush=True,
        )
    elif age_min < MIN_AGE_MIN:
        return False, f"too young ({age_min:.1f}m < {MIN_AGE_MIN:.0f}m threshold)"
    # Guard 3: working tree must be clean (run git IN the worktree path). Untracked
    # non-ignored files count as dirty; ask for them explicitly (T-4675) so a
    # `status.showUntrackedFiles=no` config can't silently make scratch sweepable.
    st = _run(user, ["git", "-C", path, "status", "--porcelain", "--untracked-files=normal"])
    if st.returncode != 0:
        return False, f"status failed (rc={st.returncode})"
    if st.stdout.strip():
        return False, "dirty (uncommitted changes or untracked files)"
    # Guard 4: HEAD merged into origin/main (ancestor) OR branch gone.
    head = wt.get("head")
    if not head:
        return False, "no HEAD"
    anc = _run(user, ["git", "-C", path, "merge-base", "--is-ancestor", head, "origin/main"])
    if anc.returncode == 0:
        return True, "merged (HEAD is ancestor of origin/main)"
    # T-4674: a SQUASH-merged branch is never an ancestor of main, so the test above kept
    # every post-squash agent/<ticket> worktree forever (pantheon-config squash-merges by
    # default). Squash-safe test: merging HEAD into origin/main changes nothing, i.e. the
    # clean merge result IS origin/main's own tree, so all of HEAD's content is already in
    # main. Extra work after the squash yields a different tree; a conflict (main later
    # rewrote the same lines) exits non-zero. Both keep the worktree: fail toward keeping.
    if _content_in_origin_main(user, path, head):
        return True, "merged (squash: merging HEAD into origin/main changes nothing)"
    # Has content not in main → could lose work. Conservative: keep, surface for review.
    return False, "UNMERGED (HEAD's content not in origin/main) — keep for review"


def _content_in_origin_main(user: str, path: str, head: str) -> bool:
    """True iff `git merge-tree --write-tree origin/main <head>` merges cleanly to exactly
    origin/main's tree (git >= 2.38). Any error or conflict → False (keep)."""
    mt = _run(user, ["git", "-C", path, "merge-tree", "--write-tree", "origin/main", head])
    if mt.returncode != 0 or not mt.stdout.strip():
        return False
    merged_tree = mt.stdout.split()[0]
    main_tree = _run(user, ["git", "-C", path, "rev-parse", "origin/main^{tree}"])
    return main_tree.returncode == 0 and merged_tree == main_tree.stdout.strip()


def heal_stale_gc_log(user: str, repo: str, *, clean: bool) -> str | None:
    """Clear a stale .git/gc.log that blocks all future auto-gc (T-1691).

    A worktree dying mid-gc leaves a corrupt HEAD; git's failed gc writes
    .git/gc.log ('bad object … / failed to run repack') which then BLOCKS every
    subsequent auto-gc until removed — silent repo-maintenance degradation. This
    heals it, but ONLY when the underlying cause is proven resolved:
      1. in clean mode, `git worktree prune` has run before calling us;
      2. `git fsck --connectivity-only` PASSES — so we never clear a log that
         reflects REAL ongoing corruption (that must stay loud for a human).
    Returns a status string when it acts/would-act, else None. Best-effort:
    any probe error → None (leave the log; a backstop must not mask problems)."""
    gc_log = f"{repo}/.git/gc.log"
    if _run(user, ["test", "-f", gc_log]).returncode != 0:
        return None  # no stale log — nothing to heal
    # Gate: fsck must pass (connectivity-only is fast; --no-progress keeps output clean).
    fsck = _git(user, repo, "fsck", "--connectivity-only", "--no-progress", timeout=120)
    if fsck.returncode != 0:
        return (f"[gc.log KEPT] {repo}: fsck FAILED (rc={fsck.returncode}) — "
                f"real corruption, leaving gc.log for a human")
    if not clean:
        return f"[gc.log would-clear] {repo}: stale (fsck clean) — pass --clean to remove"
    rm = _run(user, ["rm", "-f", gc_log])
    if rm.returncode != 0:
        return f"[gc.log FAILED] {repo}: rm rc={rm.returncode} {rm.stderr.strip()[:80]}"
    return f"[gc.log cleared] {repo}: stale log removed (fsck clean); auto-gc can resume"


def sweep(*, clean: bool) -> int:
    """Scan all repos; report (and with --clean, remove) eligible stale worktrees."""
    unit_references, scan_error = systemd_unit_references()
    if scan_error is not None:
        print(
            f"[stale_worktree_sweeper] FAIL-CLOSED: systemd reference inventory "
            f"incomplete ({scan_error}); keeping every worktree.",
            flush=True,
        )
        return 0
    eligible, reclaim_gib = [], 0.0
    registered: set[str] = set()
    for user, repo in REPOS:
        # list_worktrees runs `git -C repo` as the owner; a missing repo → rc!=0 → [].
        for wt in list_worktrees(user, repo):
            registered.add(wt["path"])
            removable, reason = classify(
                user, repo, wt, unit_references=unit_references
            )
            tag = "REMOVABLE" if removable else "keep"
            if removable:
                sz = _du_gib(user, wt["path"])
                reclaim_gib += sz
                eligible.append((user, repo, wt["path"], sz))
                print(f"[{tag}] {wt['path']} ({sz:.1f}G) — {reason}", flush=True)
            else:
                # Only print kept non-main worktrees (skip noise from the main checkout).
                if not wt.get("main"):
                    print(f"[{tag}] {wt['path']} — {reason}", flush=True)
    n = _remove_eligible(eligible, reclaim_gib, clean=clean)
    # Standalone clones are invisible to `git worktree list`.  REPORT-ONLY
    # (T-6670): classified and listed, never added to `eligible`, never removed.
    # Runs AFTER the reclaim above and is exception-safe, so a report failure can
    # never abort the existing worktree removal.
    try:
        _report_standalone(registered, {user for user, _ in REPOS}, unit_references)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"STANDALONE report error: {exc!r}", flush=True)
    return n


def _remove_eligible(eligible: list, reclaim_gib: float, *, clean: bool) -> int:
    if not eligible:
        print("[stale_worktree_sweeper] no stale worktrees found.", flush=True)
        return 0
    print(f"[stale_worktree_sweeper] {len(eligible)} stale worktree(s), ~{reclaim_gib:.1f}G reclaimable.", flush=True)
    if not clean:
        print("[stale_worktree_sweeper] dry-run (default) — pass --clean to remove.", flush=True)
        return len(eligible)
    removed = 0
    for user, repo, path, sz in eligible:
        res = _git(user, repo, "worktree", "remove", "--force", path)
        if res.returncode == 0:
            removed += 1
            print(f"[removed] {path} (~{sz:.1f}G)", flush=True)
        else:
            print(f"[FAILED] {path}: rc={res.returncode} {res.stderr.strip()[:80]}", flush=True)
    print(f"[stale_worktree_sweeper] removed {removed}/{len(eligible)}; pruning refs.", flush=True)
    for user, repo in REPOS:
        _git(user, repo, "worktree", "prune")
    return len(eligible)


def _report_standalone(
    registered: set[str], users: set[str], unit_references: tuple[UnitReference, ...],
) -> None:
    """Print one STANDALONE line per candidate clone plus a summary.  Never deletes."""
    candidates = _standalone_candidates(STANDALONE_ROOT, registered=registered)
    n_cand = 0
    cand_bytes = 0
    for path in candidates:
        owner, owner_error = _owner_name(path)
        if owner_error or owner not in users:
            ok, reason = False, owner_error or f"OWNER-NOT-SWEPT ({owner} not in REPOS owners)"
        else:
            ok, reason = classify_standalone(owner, path, unit_references=unit_references)
        if ok:
            n_cand += 1
            cand_bytes += _du_bytes(owner, path)
        verdict = "removable-candidate" if ok else "keep"
        print(f"STANDALONE {path} owner={owner or 'unknown'} verdict={verdict} reason={reason}",
              flush=True)
    print(f"[stale_worktree_sweeper] STANDALONE summary: {n_cand} removable-candidate(s) "
          f"of {len(candidates)}, {cand_bytes / (1024 ** 2):.1f} MiB (du -s); "
          f"REPORT-ONLY, standalone clones are never removed.", flush=True)


def sweep_gc_logs(*, clean: bool) -> None:
    """Inspect stale gc.logs across all repos (T-1691), and heal in clean mode.

    A clean sweep prunes stale worktree refs before healing because a dead
    worktree can be the cause of the gc.log.  The default dry-run is strictly
    observational: it inspects and reports gc.log state without pruning refs.
    Best-effort per repo.
    """
    for user, repo in REPOS:
        if clean:
            _git(user, repo, "worktree", "prune")  # ensure cause is pruned before healing
        try:
            msg = heal_stale_gc_log(user, repo, clean=clean)
        except (OSError, subprocess.SubprocessError) as exc:
            msg = f"[gc.log probe error] {repo}: {exc!r} (non-fatal)"
        if msg:
            print(msg, flush=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--clean", action="store_true", help="actually remove (default: dry-run report)")
    args = p.parse_args(argv)
    sweep(clean=args.clean)
    sweep_gc_logs(clean=args.clean)  # T-1691: heal gc-blocking stale logs too
    return 0  # Exit 0 always: a backstop sweeper must not fail its own timer.


if __name__ == "__main__":
    raise SystemExit(main())
