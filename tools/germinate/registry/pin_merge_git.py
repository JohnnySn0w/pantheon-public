"""Git-object plumbing for the pin-merge verifier (T-6837 U1).

Reads git objects: ``rev-parse``, ``cat-file``, ``ls-tree``, ``merge-base``, ``diff``,
``merge-tree --write-tree`` (which writes loose objects, as gated_merge's gate (c) already does)
and ``archive``; the one other write is loose objects via a temp index (``_write_tree`` in
pin_merge.py). Nothing here moves a ref, checks out, or writes a worktree. Scratch dirs are
``mkdtemp`` dirs removed by a guarded ``shutil.rmtree`` of that exact path.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Iterator

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TIMEOUT = 300
SCRATCH_PREFIX = "pin-merge-"

NO_REPLACE = {"GIT_NO_REPLACE_OBJECTS": "1"}  # a refs/replace object must not change what V reads

TreeMap = dict[str, tuple[str, str, str]]  # path -> (mode, type, oid)


class GitError(Exception):
    """A git command failed or printed something unexpected (fail-closed)."""


class DuplicateEntry(GitError):
    """A tree lists the same path twice (git reads one entry; a dict view would read the other)."""


def run(clone: str | Path, *args: str, env: dict | None = None, input: bytes | None = None, ok: tuple = (0,)) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(clone), *args]
    proc = subprocess.run(cmd, capture_output=True, input=input, timeout=TIMEOUT, env={**(os.environ if env is None else env), **NO_REPLACE})
    if proc.returncode not in ok:
        raise GitError(f"git {' '.join(args[:3])} rc={proc.returncode}: {proc.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return proc


def commit_of(clone: str | Path, sha: str) -> str:
    """``sha`` must be a full 40-hex id of a commit object in the clone (no ref names, no abbreviations)."""

    if not SHA_RE.match(sha):
        raise GitError(f"{sha!r} is not a 40-hex lowercase commit id")
    got = run(clone, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", ok=(0, 1)).stdout.decode().strip()
    if got != sha:
        raise GitError(f"{sha} is not a commit in the clone")
    return got


def parents(clone: str | Path, commit: str) -> list[str]:
    out = run(clone, "cat-file", "commit", commit).stdout.decode("utf-8", "replace")
    header = out.split("\n\n", 1)[0]
    return [line[7:] for line in header.split("\n") if line.startswith("parent ")]


def merge_bases(clone: str | Path, a: str, b: str) -> list[str]:
    return run(clone, "merge-base", "--all", a, b, ok=(0, 1)).stdout.decode().split()


def ls_tree(clone: str | Path, treeish: str) -> TreeMap:
    out = run(clone, "ls-tree", "-r", "-z", "--full-tree", treeish).stdout
    tree: TreeMap = {}
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        parts = meta.decode().split(" ")
        if len(parts) != 3:
            raise GitError("unexpected ls-tree record")
        key = path.decode("utf-8", "surrogateescape")
        if key in tree:
            raise DuplicateEntry(f"{treeish}: the tree lists {key!r} more than once")
        tree[key] = (parts[0], parts[1], parts[2])
    return tree


def commit_object(clone: str | Path, commit: str) -> bytes:
    """The raw commit object bytes (headers, blank line, message), exactly as stored."""

    return run(clone, "cat-file", "commit", commit).stdout


def tree_oid(clone: str | Path, commit: str) -> str:
    out = run(clone, "rev-parse", "--verify", f"{commit}^{{tree}}").stdout.decode().strip()
    if not SHA_RE.match(out):
        raise GitError("rev-parse printed no tree oid")
    return out


def blob(clone: str | Path, oid: str) -> bytes:
    return run(clone, "cat-file", "blob", oid).stdout


def name_status(clone: str | Path, a: str, b: str) -> dict[str, str]:
    """``git diff --no-renames --name-status`` between two commits: path -> status letter(s)."""

    out = run(clone, "diff", "--no-renames", "--name-status", "-z", a, b).stdout.split(b"\0")
    return {out[i + 1].decode("utf-8", "surrogateescape"): out[i].decode() for i in range(0, len(out) - 1, 2)}


def merge_tree(clone: str | Path, ours: str, theirs: str) -> tuple[str, dict[str, dict[int, tuple[str, str]]]]:
    """``git merge-tree --write-tree -z <ours> <theirs>``: (tree oid, {conflicted path: {stage: (mode, oid)}}).

    rc 0 = clean, rc 1 = conflicts listed as ``<mode> <oid> <stage>\\t<path>`` NUL records after the tree
    oid (stage 2 is ``ours``, 3 is ``theirs``); anything else is an error.
    """

    proc = run(clone, "merge-tree", "--write-tree", "-z", ours, theirs, ok=(0, 1))
    fields = proc.stdout.split(b"\0")
    tree = fields[0].decode()
    if not SHA_RE.match(tree):
        raise GitError("merge-tree printed no tree oid")
    conflicts: dict[str, dict[int, tuple[str, str]]] = {}
    for rec in fields[1:]:
        if not rec:
            break  # the empty field ends the conflicted-file list; messages follow
        meta, tab, path = rec.partition(b"\t")
        parts = meta.decode().split(" ")
        if not tab or len(parts) != 3 or not parts[2].isdigit():
            raise GitError("unexpected merge-tree record")
        conflicts.setdefault(path.decode("utf-8", "surrogateescape"), {})[int(parts[2])] = (parts[0], parts[1])
    if (proc.returncode == 1) != bool(conflicts):
        raise GitError("merge-tree rc and conflict list disagree")
    return tree, conflicts


def merge_file(base: str, ours: str, theirs: str) -> tuple[int, str]:
    """``git merge-file -p ours base theirs`` over three texts (mkdtemp files); rc 0 = clean."""

    with scratch() as tmp:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = Path(tmp) / name
            p.write_bytes(text.encode("utf-8"))
            paths.append(str(p))
        proc = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True, timeout=TIMEOUT, env={**os.environ, **NO_REPLACE})
        if proc.returncode < 0 or proc.returncode > 127:
            raise GitError("git merge-file failed")
        return proc.returncode, proc.stdout.decode("utf-8")


@contextlib.contextmanager
def scratch() -> Iterator[str]:
    """A fresh mkdtemp dir, removed by a guarded rmtree of exactly that path."""

    path = tempfile.mkdtemp(prefix=SCRATCH_PREFIX)
    try:
        yield path
    finally:
        _rmtree(path)


def _rmtree(path: str) -> None:
    real = os.path.realpath(path)
    if not (os.path.basename(real).startswith(SCRATCH_PREFIX) and os.path.dirname(real) == os.path.realpath(tempfile.gettempdir())):
        raise GitError(f"refusing to remove {path!r}: not a pin-merge scratch dir")
    shutil.rmtree(real)


def extract(clone: str | Path, treeish: str, dest: str, paths: tuple[str, ...]) -> None:
    """``git archive`` the named top-level ``paths`` of ``treeish`` into the empty dir ``dest``."""

    proc = run(clone, "archive", "--format=tar", treeish, "--", *paths)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dest, filter="data")
