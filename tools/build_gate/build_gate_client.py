#!/usr/bin/env python3
"""build-gate client (VPS side): talks to the forced-command build gate agent over ssh.

Intent: seats run builds on the hvnode builder CT instead of the shared VPS (T-6911/T-6912).
Verbs mirror the agent's: run, logs, cancel, fetch, status. Target from flags or environment, no
hardcoded hosts:  --host/BUILD_GATE_HOST  --port/BUILD_GATE_PORT  --user/BUILD_GATE_USER
                  --identity/BUILD_GATE_KEY   (ssh binary: BUILD_GATE_SSH, default `ssh`).
ssh always runs with BatchMode=yes; the remote command is one shlex-quoted line (the agent never
runs a shell).

run <repo> [--base SHA] [--lane L] [--env K=V]... [--timeout MIN] [--no-snapshot] -- <body...>
  Snapshot = a commit, never a diff: a temp GIT_INDEX_FILE seeded from HEAD, `git add -A`,
  write-tree, commit-tree with parent HEAD; the bundle <base>..<snapshot> goes to ssh stdin.
  --base defaults to `git merge-base HEAD @{upstream}` (refused clearly with no upstream).
  Clean worktree, HEAD != base: bundle base..HEAD (no synthetic commit). No bundle only when the
  worktree tree equals HEAD's tree AND HEAD == base. --no-snapshot sends none and is REFUSED when
  HEAD != base (the gate would build base, not HEAD). release and demo-installer never take a
  bundle (they build a fetchable sha): refused when HEAD != base.
  The run_id (first line of agent output) is passed through first; the exit status is the
  verdict's exit (75 if the connection dropped: re-attach with `logs --follow <run_id>`; 76 "no valid
  verdict" if the verdict's run_id is missing or differs from the RUN_ID printed first).
fetch <run_id> <artifact> [--out PATH]: verifies the sha256 from the verdict, removes the file on mismatch.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading

PRESETS_NO_BUNDLE = ("release", "demo-installer")
ARTIFACT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
RUN_ID_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
EXIT_LOST = 75
EXIT_NO_VALID_VERDICT = 76  # a verdict whose run_id is missing or differs from the RUN_ID the gate printed first


class ClientError(Exception):
    pass


# ---------------------------------------------------------------- git (real git, local)

def git(args, cwd, env=None, check=True) -> str:
    e = {**os.environ, **(env or {})}
    p = subprocess.run(["git", *args], cwd=cwd, env=e, capture_output=True)
    if check and p.returncode:
        raise ClientError(f"git {' '.join(args[:3])} failed: {p.stderr.decode(errors='replace').strip()[:300]}")
    return p.stdout.decode(errors="replace").strip()


def worktree_tree(root: str) -> str:
    """Tree of the whole worktree: temp index seeded from HEAD, `git add -A` (untracked non-ignored files,
    deletions, renames, mode changes all count). The real index is never touched."""
    with tempfile.TemporaryDirectory(prefix="build-gate-idx-") as td:
        env = {"GIT_INDEX_FILE": os.path.join(td, "index")}
        git(["read-tree", "HEAD"], root, env)
        git(["add", "-A"], root, env)
        return git(["write-tree"], root, env)


def snapshot_commit(root: str, head: str, tree: str) -> str:
    env = {"GIT_AUTHOR_NAME": "build-gate-snapshot", "GIT_AUTHOR_EMAIL": "build-gate@localhost",
           "GIT_COMMITTER_NAME": "build-gate-snapshot", "GIT_COMMITTER_EMAIL": "build-gate@localhost"}
    return git(["-c", "commit.gpgsign=false", "commit-tree", tree, "-p", head, "-m", "build-gate snapshot"], root, env)


def make_bundle(root: str, base: str, tip: str) -> bytes:
    """Bundle base..tip with one ref. The ref is a temporary refs/heads name (the agent accepts only
    refs/heads/*); it is removed again even on failure."""
    ref = f"refs/heads/build-gate-snap-{os.getpid()}"
    git(["update-ref", ref, tip], root)
    try:
        with tempfile.TemporaryDirectory(prefix="build-gate-b-") as td:
            out = os.path.join(td, "snap.bundle")
            git(["bundle", "create", out, f"^{base}", ref], root)
            with open(out, "rb") as fh:
                return fh.read()
    finally:
        git(["update-ref", "-d", ref], root, check=False)


def plan_source(root: str, base: str | None, body0: str, no_snapshot: bool, note) -> tuple[str, bytes]:
    """Returns (base, bundle bytes or b''). Raises ClientError with a clear refusal."""
    head = git(["rev-parse", "HEAD"], root)
    if base is None:
        p = subprocess.run(["git", "merge-base", "HEAD", "@{upstream}"], cwd=root, capture_output=True, text=True)
        if p.returncode or not p.stdout.strip():
            raise ClientError("no upstream branch to default --base from: pass --base <sha> or set an upstream")
        base = p.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ClientError("--base must be a full 40-hex sha")
    if body0 in PRESETS_NO_BUNDLE:
        if head != base:
            raise ClientError(f"{body0} builds a remote sha only: HEAD ({head[:12]}) != base ({base[:12]}); "
                              f"pass --base {head} after pushing it")
        return base, b""
    if no_snapshot:
        if head != base:
            raise ClientError("--no-snapshot refused: HEAD != base, so the gate would build base, not HEAD")
        if worktree_tree(root) != git(["rev-parse", "HEAD^{tree}"], root):
            note("warning: --no-snapshot: local worktree changes are NOT included in this build")
        return base, b""
    tree, head_tree = worktree_tree(root), git(["rev-parse", "HEAD^{tree}"], root)
    if tree == head_tree:
        if head == base:
            return base, b""
        return base, make_bundle(root, base, head)
    if subprocess.run(["git", "merge-base", "--is-ancestor", base, head], cwd=root).returncode:
        raise ClientError("--base is not an ancestor of HEAD")
    if body0 == "presmoke":
        note("warning: dirty worktree: this presmoke verdict is for a synthetic snapshot commit and will "
             "not match any pushed sha (a pre-push binding on head/tree will not accept it)")
    return base, make_bundle(root, base, snapshot_commit(root, head, tree))


# ---------------------------------------------------------------- ssh transport

def target_from(args: dict, environ) -> dict:
    t = {"host": args.get("host") or environ.get("BUILD_GATE_HOST"), "port": args.get("port") or environ.get("BUILD_GATE_PORT"),
         "user": args.get("user") or environ.get("BUILD_GATE_USER"), "key": args.get("identity") or environ.get("BUILD_GATE_KEY"),
         "ssh": environ.get("BUILD_GATE_SSH", "ssh")}
    if not t["host"] or not t["user"]:
        raise ClientError("no target: set --host/--user or BUILD_GATE_HOST/BUILD_GATE_USER")
    if t["port"] and not re.fullmatch(r"[0-9]{1,5}", str(t["port"])):
        raise ClientError("bad port")
    for k in ("host", "user"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", t[k]):
            raise ClientError(f"bad {k}")
    return t


def ssh_argv(t: dict, remote_tokens: list[str]) -> list[str]:
    argv = [t["ssh"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30"]
    if t["key"]:
        argv += ["-i", t["key"], "-o", "IdentitiesOnly=yes"]
    if t["port"]:
        argv += ["-p", str(t["port"])]
    return argv + [f"{t['user']}@{t['host']}", "--", shlex.join(remote_tokens)]


def run_remote(t: dict, tokens: list[str], stdin: bytes, out, capture: list | None = None) -> tuple[int, list[str]]:
    """Run one agent verb. Streams stdout to `out` line by line; returns (ssh rc, all lines)."""
    p = subprocess.Popen(ssh_argv(t, tokens), stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def feed():
        try:
            p.stdin.write(stdin)
        except OSError:
            pass
        finally:
            try:
                p.stdin.close()
            except OSError:
                pass

    th = threading.Thread(target=feed, daemon=True)
    th.start()
    lines = []
    for raw in p.stdout:
        out.write(raw)
        out.flush()
        lines.append(raw.decode(errors="replace").rstrip("\n"))
    th.join(timeout=5)
    return p.wait(), lines


def last_verdict(lines: list[str]) -> dict | None:
    for ln in reversed(lines):
        if ln.strip().startswith("{"):
            try:
                v = json.loads(ln)
            except ValueError:
                continue
            if isinstance(v, dict) and "exit" in v and "reason" in v:
                return v
    return None


def finish(rc: int, lines: list[str], err, expected_id: str | None = None) -> int:
    """Exit status from the verdict, but only a verdict for THIS run: its run_id must equal the RUN_ID the
    gate printed first (`run`) or the id asked for (`logs --follow`). Otherwise: "no valid verdict",
    exit 76. This guards against accidents (crossed or stale streams, a wrong log), NOT against hostile
    build code: code running as the seat uid can print any run_id it likes (see the agent's residuals)."""
    first = next((ln.split()[1] for ln in lines if ln.startswith("RUN_ID ") and len(ln.split()) == 2), None)
    expected = expected_id or first
    v = last_verdict(lines)
    if v is not None:
        if expected and v.get("run_id") == expected:
            return int(v["exit"])
        err(f"no valid verdict: its run_id is {v.get('run_id')!r}, expected {expected!r}")
        return EXIT_NO_VALID_VERDICT
    if first:
        err(f"connection lost before the verdict (ssh rc {rc}); the job keeps running. "
            f"Re-attach: build_gate_client.py logs --follow {first}")
    else:
        err(f"no run_id received (ssh rc {rc})")
    return EXIT_LOST


# ---------------------------------------------------------------- CLI

def split_global(argv: list[str]) -> tuple[dict, list[str]]:
    g, i = {}, 0
    while i < len(argv) and argv[i] in ("--host", "--port", "--user", "--identity"):
        if i + 1 >= len(argv):
            raise ClientError(f"{argv[i]} needs a value")
        g[argv[i][2:]] = argv[i + 1]
        i += 2
    return g, argv[i:]


def parse_run_args(args: list[str]) -> dict:
    if len(args) < 1 or "--" not in args:
        raise ClientError("usage: run <repo> [--base SHA] [--lane L] [--env K=V]... [--timeout MIN] [--no-snapshot] -- <body...>")
    cut = args.index("--")
    head, body = args[:cut], args[cut + 1:]
    if not head or not body:
        raise ClientError("usage: run <repo> [options] -- <body...>")
    o = {"repo": head[0], "base": None, "lane": None, "env": [], "timeout": None, "no_snapshot": False, "body": body}
    i = 1
    while i < len(head):
        t = head[i]
        if t == "--no-snapshot":
            o["no_snapshot"] = True
            i += 1
        elif t in ("--base", "--lane", "--timeout", "--env"):
            if i + 1 >= len(head):
                raise ClientError(f"{t} needs a value")
            if t == "--env":
                o["env"].append(head[i + 1])
            else:
                o[t[2:]] = head[i + 1]
            i += 2
        else:
            raise ClientError(f"unknown option {t}")
    return o


def cmd_run(t, args, out, err, cwd) -> int:
    o = parse_run_args(args)
    root = git(["rev-parse", "--show-toplevel"], cwd)
    base, bundle = plan_source(root, o["base"], o["body"][0], o["no_snapshot"], err)
    tokens = ["run", o["repo"], "--base", base]
    if o["lane"]:
        tokens += ["--lane", o["lane"]]
    for kv in o["env"]:
        tokens += ["--env", kv]
    if o["timeout"]:
        tokens += ["--timeout", o["timeout"]]
    tokens += ["--", *o["body"]]
    rc, lines = run_remote(t, tokens, bundle, out)
    return finish(rc, lines, err)


def cmd_fetch(t, args, out, err) -> int:
    dest = None
    if len(args) == 4 and args[2] == "--out":
        dest, args = args[3], args[:2]
    if len(args) != 2 or not RUN_ID_RE.fullmatch(args[0]) or not ARTIFACT_RE.fullmatch(args[1]):
        raise ClientError("usage: fetch <run_id> <artifact> [--out PATH]")
    rid, name = args
    sink = type("Sink", (), {"write": lambda s, b: None, "flush": lambda s: None})()
    rc, lines = run_remote(t, ["logs", rid], b"", sink)
    v = last_verdict(lines)
    if v is not None and v.get("run_id") != rid:
        err(f"no valid verdict: its run_id is {v.get('run_id')!r}, expected {rid!r}")
        return EXIT_NO_VALID_VERDICT
    want = (v or {}).get("artifacts", {}).get(name)
    if not want:
        err(f"no artifact {name!r} in the verdict of {rid}")
        return 1
    dest = dest or os.path.join(os.getcwd(), name)
    tmp = dest + ".part"
    h = hashlib.sha256()
    with open(tmp, "wb") as fh:
        p = subprocess.Popen(ssh_argv(t, ["fetch", rid, name]), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        for chunk in iter(lambda: p.stdout.read(1 << 20), b""):
            h.update(chunk)
            fh.write(chunk)
        prc = p.wait()
    if prc != 0 or h.hexdigest() != want:
        os.unlink(tmp)
        err(f"fetch failed: ssh rc {prc}, sha256 {'mismatch' if prc == 0 else 'n/a'} (expected {want})")
        return 1
    os.replace(tmp, dest)
    out.write(f"{dest} sha256={want}\n".encode())
    return 0


def main(argv=None, environ=None, out=None, cwd=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if environ is None else environ
    out = out or sys.stdout.buffer
    cwd = cwd or os.getcwd()

    def err(msg):
        sys.stderr.write(msg + "\n")

    try:
        g, rest = split_global(argv)
        if not rest:
            raise ClientError("usage: build_gate_client.py [--host H --port P --user U --identity K] run|logs|cancel|fetch|status ...")
        t = target_from(g, environ)
        verb, args = rest[0], rest[1:]
        if verb == "run":
            return cmd_run(t, args, out, err, cwd)
        if verb == "fetch":
            return cmd_fetch(t, args, out, err)
        if verb in ("logs", "cancel", "status"):
            follow = verb == "logs" and "--follow" in args
            if verb == "logs":  # the agent grammar is `logs <run_id> [--follow]`; accept either order here
                args = [a for a in args if a != "--follow"] + (["--follow"] if follow else [])
            rc, lines = run_remote(t, [verb, *args], b"", out)
            if follow:
                return finish(rc, lines, err, expected_id=next((a for a in args if a != "--follow"), None))
            return rc
        raise ClientError(f"unknown verb {verb!r}")
    except ClientError as exc:
        err(f"error: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
