#!/usr/bin/env python3
"""Age out each pantheon account's own pytest scratch dirs in /tmp (T-7243).

The manual /tmp sweep rule (T-7235, T-6958), made a timer. Two modes:

  tmp_reaper.py self  [--root /tmp] [--proc-root /proc] [--max-age-hours 48] [--dry-run]
      Run AS the owning account. Removes that uid's own top-level /tmp entries named
      ``pytest-*`` (which covers pytest-of-* and pytest-basetemp*) or
      ``pantheon-codex-config-fixture-*`` when they are:
        - a real directory (lstat; a symlink or file is never followed or removed),
        - owned by this uid,
        - older than --max-age-hours by the NEWEST mtime of the entry and its children
          two levels down (a pytest-of-<acct> root keeps an old top mtime while a live
          run writes pytest-N/ under it),
        - not busy: no process this uid can inspect has an fd or cwd under it, and no
          process's cmdline names it (a running pytest with --basetemp=<dir>).
      The 48h newest-mtime age is the primary guard; the busy check is a backstop and is
      blind to processes whose /proc fd/cwd this uid cannot read (other uids, non-dumpable
      setgid `sg` children). Age and busy state are re-sampled per candidate just before
      its delete. Read-only (0o500) subdirs this uid owns are chmodded u+rwx and retried.
      Prints one JSON summary on stdout. Exit 0 unless the scan itself failed.

  tmp_reaper.py fleet [--accounts a,b,...] [--max-age-hours 48] (--commit-prod | --dry-run)
      Run as Recovery (the timer). For each account (default: agent_role_map.fleet_accounts()),
      pipes THIS file to ``sudo -n -u <acct> python3 -I - self ...`` under
      ``repair_lease.py run --account <acct>``, so each pass runs as the owner, with no root
      and no dependency on that account's clone. Prints ONE summary line for the journal.
      Exit 1 if any account's pass failed or had removal errors (OnFailure then alerts).
      An account whose repair lease is held by a real repair (rc 75) is skipped, not failed.

A bare invocation refuses with exit 64 (auto-commit-cron-contract shape: no silent default).
Nothing outside the named patterns is ever considered, so /tmp/recovery-T-* and /tmp/echo-*
worktrees are out of reach by construction.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

PREFIXES = ("pytest-", "pantheon-codex-config-fixture-")
DEFAULT_MAX_AGE_H = 48
EXIT_USAGE = 64
LEASE_HELD_RC = 75  # repair_lease HELD_BY_OTHER_RC: a real repair owns the seat; skip, don't page
LEASE_MAX_HOLD_S = 300
EXIT_PYTHON = 70
MIN_PYTHON = (3, 12)


def python_supported(version) -> bool:
    return tuple(version[:2]) >= MIN_PYTHON


def _matches(name: str) -> bool:
    return name.startswith(PREFIXES)


def _newest_mtime(path: Path, depth: int = 2) -> float:
    """Newest lstat mtime of ``path`` and its descendants down to ``depth`` levels."""
    newest = os.lstat(path).st_mtime
    if depth <= 0:
        return newest
    try:
        it = os.scandir(path)
    except OSError:
        return newest
    with it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            newest = max(newest, st.st_mtime)
            if stat.S_ISDIR(st.st_mode):
                newest = max(newest, _newest_mtime(Path(e.path), depth - 1))
    return newest


def _tree_bytes(path: Path) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for n in filenames + dirnames:
            try:
                st = os.lstat(os.path.join(dirpath, n))
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                total += st.st_size
    return total


def _proc_holds(proc_root: Path) -> tuple[list[str], list[str]]:
    """(paths held open or used as cwd, cmdline strings) from every readable pid."""
    held: list[str] = []
    cmdlines: list[str] = []
    try:
        pids = [e for e in os.scandir(proc_root) if e.name.isdigit()]
    except OSError:
        return held, cmdlines
    for e in pids:
        base = Path(e.path)
        try:
            raw = (base / "cmdline").read_bytes()
            if raw:
                cmdlines.append(raw.replace(b"\0", b" ").decode("utf-8", "replace"))
        except OSError:
            pass
        try:
            held.append(os.readlink(base / "cwd"))
        except OSError:
            pass
        try:
            fds = list(os.scandir(base / "fd"))
        except OSError:
            continue
        for fd in fds:
            try:
                held.append(os.readlink(fd.path))
            except OSError:
                pass
    return held, cmdlines


def _under(held: str, path: str) -> bool:
    return held == path or held.startswith(path + "/")


def _is_busy(path: Path, held: list[str], cmdlines: list[str]) -> bool:
    p = str(path)
    if any(_under(h, p) for h in held):
        return True
    for c in cmdlines:
        i = c.find(p)
        while i != -1:
            end = i + len(p)
            if end == len(c) or c[end] in " /\"'=":
                return True
            i = c.find(p, i + 1)
    return False


def _onexc(func, path, exc) -> None:
    """Retry once after making the parent (and a dir itself) writable, like pytest's rm_rf.

    Tests leave 0o500 dirs behind; without this a partial delete refreshes the mtime and the
    entry fails again every few days. Only chmods paths this uid owns (lstat, no follow).
    """
    if isinstance(exc, FileNotFoundError):
        return
    if not isinstance(exc, PermissionError):
        raise exc
    uid = os.getuid()
    changed = set()
    for target in (os.path.dirname(path), path):
        try:
            st = os.lstat(target)
        except OSError:
            continue
        if st.st_uid == uid and stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) & stat.S_IRWXU != stat.S_IRWXU:
            os.chmod(target, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
            changed.add(target)
    if not changed:
        raise exc  # nothing we may fix: fail this entry loudly, never loop
    if func in (os.rmdir, os.unlink, os.remove):
        func(path)
    elif path in changed:
        # os.open / os.scandir on a dir we could not enter: now that it is u+rwx, remove it
        # (the outer rmtree has already given up on this subtree).
        shutil.rmtree(path, onexc=_onexc)
    else:
        raise exc


def _rmtree(path: Path) -> None:
    # shutil.rmtree never follows symlinks inside the tree (it unlinks them); with the
    # fd-based implementation (avoids_symlink_attacks) it is also safe against symlink
    # races, and it refuses a top-level symlink outright.
    shutil.rmtree(path, onexc=_onexc)


def reap(*, root: Path, proc_root: Path, uid: int, now: float, max_age_s: float, dry_run: bool,
         now_fn=None) -> dict:
    """One owner's pass. ``now_fn`` gives the time for the per-candidate re-check (default: ``now``)."""
    if now_fn is None:
        now_fn = lambda: now  # noqa: E731
    summary = {"account": None, "removed": [], "bytes_freed": 0, "skipped_busy": [], "skipped_young": 0,
               "errors": 0, "dry_run": dry_run}
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except FileNotFoundError:
        return summary
    candidates: list[Path] = []
    for e in entries:
        if not _matches(e.name):
            continue
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            continue
        p = Path(e.path)
        try:
            age = now - _newest_mtime(p)
        except FileNotFoundError:
            continue
        if age < max_age_s:
            summary["skipped_young"] += 1
            continue
        candidates.append(p)
    if not candidates:
        return summary
    for p in candidates:
        # Re-sample age and holders per candidate, right before its delete: the loop can
        # take minutes, and a run that started meanwhile must not lose its basetemp.
        try:
            if now_fn() - _newest_mtime(p) < max_age_s:
                summary["skipped_young"] += 1
                continue
        except FileNotFoundError:
            continue
        size = _tree_bytes(p)  # measured BEFORE the holder re-check, to keep that window short
        held, cmdlines = _proc_holds(proc_root)
        if _is_busy(p, held, cmdlines):
            summary["skipped_busy"].append(p.name)
            continue
        if not dry_run:
            try:
                _rmtree(p)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    summary["errors"] += 1
                    print(f"tmp_reaper: remove failed: {p.name}: {exc.strerror}", file=sys.stderr)
                    continue
        summary["removed"].append(p.name)
        summary["bytes_freed"] += size
    return summary


def summary_line(summaries: list[dict], failed: list[str] = ()) -> str:
    removed = sum(len(s["removed"]) for s in summaries)
    freed = sum(s["bytes_freed"] for s in summaries)
    busy = sum(len(s["skipped_busy"]) for s in summaries)
    errors = sum(s["errors"] for s in summaries) + len(failed)
    dry = any(s.get("dry_run") for s in summaries)
    per = [f"{s['account']}:{len(s['removed'])}/{s['bytes_freed']}/{len(s['skipped_busy'])}" for s in summaries]
    per += [f"{a}:ERROR" for a in failed]
    busy_names = [f"{s['account']}/{n}" for s in summaries for n in s["skipped_busy"]]
    line = (f"tmp_reaper: removed={removed} bytes_freed={freed} skipped_busy={busy} errors={errors}"
            f"{' dry_run=1' if dry else ''} per_account(removed/bytes/busy)=[{' '.join(per)}]")
    if busy_names:
        line += f" busy=[{' '.join(busy_names)}]"
    return line


def _build_cmd(account: str, argv: list[str], me: str) -> list[str]:
    """The command that runs ``self`` as ``account``, reading this script on stdin.

    Own account: run directly (sudo -u <self> is not in sudoers, and no lease is needed for
    one's own files). Any other account: sudo -n -u under repair_lease (cross-account rule).
    """
    inner = ["/usr/bin/python3", "-I", "-", *argv]
    if account == me:
        return inner
    here = Path(__file__).resolve().parent
    return [sys.executable, str(here / "repair_lease.py"), "run", "--account", account,
            "--max-hold", str(LEASE_MAX_HOLD_S), "--",
            "sudo", "-n", "-u", account, *inner]


def _current_user() -> str:
    import pwd  # noqa: PLC0415

    return pwd.getpwuid(os.getuid()).pw_name


def _sudo_runner(account: str, script_text: str, argv: list[str]) -> tuple[int, str, str]:
    cmd = _build_cmd(account, argv, _current_user())
    p = subprocess.run(cmd, input=script_text, capture_output=True, text=True, timeout=600, cwd="/")
    return p.returncode, p.stdout, p.stderr


def fleet(accounts: list[str], *, runner=_sudo_runner, dry_run: bool, max_age_h: float) -> tuple[int, str]:
    script_text = Path(__file__).read_text()
    argv = ["self", "--max-age-hours", str(max_age_h)] + (["--dry-run"] if dry_run else [])
    summaries, failed, held = [], [], []
    for a in accounts:
        try:
            rc, out, err = runner(a, script_text, argv)
        except (OSError, subprocess.SubprocessError) as exc:
            rc, out, err = 1, "", str(exc)
        data = None
        for ln in reversed(out.strip().splitlines()):
            if ln.startswith("{"):
                try:
                    data = json.loads(ln)
                except ValueError:
                    pass
                break
        if rc == LEASE_HELD_RC:
            held.append(a)
            print(f"tmp_reaper: account {a} skipped: repair lease held by another holder", file=sys.stderr)
            continue
        if rc != 0 or data is None:
            failed.append(a)
            print(f"tmp_reaper: account {a} failed rc={rc}: {err.strip()[-300:]}", file=sys.stderr)
            continue
        data["account"] = a
        summaries.append(data)
        if data.get("errors"):
            print(f"tmp_reaper: account {a} had {data['errors']} removal error(s)", file=sys.stderr)
    line = summary_line(summaries, failed)
    if held:
        line += f" lease_held=[{' '.join(held)}]"
    bad = bool(failed) or any(s.get("errors") for s in summaries)
    return (1 if bad else 0), line


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tmp_reaper.py")
    sub = ap.add_subparsers(dest="mode")
    s = sub.add_parser("self")
    s.add_argument("--root", default="/tmp")
    s.add_argument("--proc-root", default="/proc")
    s.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_H)
    s.add_argument("--dry-run", action="store_true")
    f = sub.add_parser("fleet")
    f.add_argument("--accounts", default="")
    f.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_H)
    g = f.add_mutually_exclusive_group()
    g.add_argument("--commit-prod", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if args.mode is None:
        ap.print_usage(sys.stderr)
        return EXIT_USAGE
    if args.max_age_hours < 24:
        print("tmp_reaper: --max-age-hours below 24 refused", file=sys.stderr)
        return EXIT_USAGE
    if args.mode == "self":
        if not python_supported(sys.version_info):
            # rmtree(onexc=) is 3.12+; an older interpreter must fail this pass loudly,
            # never silently fall back to a delete without the read-only retry.
            print(f"tmp_reaper: python {sys.version_info[0]}.{sys.version_info[1]} < 3.12 refused", file=sys.stderr)
            return EXIT_PYTHON
        summary = reap(root=Path(args.root), proc_root=Path(args.proc_root), uid=os.getuid(), now=time.time(),
                       max_age_s=args.max_age_hours * 3600, dry_run=args.dry_run, now_fn=time.time)
        summary["account"] = _current_user()
        print(json.dumps(summary, sort_keys=True))
        return 0
    if not (args.commit_prod or args.dry_run):
        print("tmp_reaper: fleet needs --commit-prod or --dry-run", file=sys.stderr)
        return EXIT_USAGE
    if args.accounts:
        accounts = [a for a in args.accounts.split(",") if a]
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import agent_role_map  # noqa: PLC0415

        accounts = list(agent_role_map.fleet_accounts())
    rc, line = fleet(accounts, dry_run=args.dry_run, max_age_h=args.max_age_hours)
    print(line, flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
