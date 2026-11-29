#!/usr/bin/env python3
"""build_bundle: deterministic Echo deploy bundle (runs on the VPS as the HO).

Intent: produce a bundle whose sha256 is reproducible from its inputs, so the HO can
verify what ships to the hvnode container (ADR-251 B6, T-6393).

Layout: echo (0755), lib/<ort basename> (0644), models/** (0644), MANIFEST.json.
Tar: sorted names, mtime 0, uid/gid 0, empty uname/gname, USTAR. created_at defaults to
the source commit's committer time, so identical inputs give an identical bundle sha.
Prints the bundle sha256 on stdout.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from datetime import datetime, timezone


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def commit_time(repo: str, commit: str) -> str:
    """The commit's committer time as UTC 'YYYY-MM-DDTHH:MM:SSZ'. Built from %ct (epoch) rather than
    %cI, whose UTC suffix differs by git version ('+00:00' vs 'Z') and would make the bundle sha
    depend on the build host's git."""
    ts = int(git(repo, "show", "-s", "--format=%ct", commit))
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect(echo_bin: str, ort_lib: str, models_dir: str) -> dict[str, str]:
    """Map archive name -> source path. Symlinks are refused (the agent would refuse them too)."""
    files = {"echo": echo_bin, "lib/" + os.path.basename(ort_lib): ort_lib}
    for dp, dn, fns in os.walk(models_dir):
        dn.sort()
        for d in dn:  # os.walk lists symlinked dirs but never descends: refuse, don't silently skip
            if os.path.islink(os.path.join(dp, d)):
                raise SystemExit(f"build_bundle: symlinked directory under models: {os.path.join(dp, d)}")
        for fn in fns:
            p = os.path.join(dp, fn)
            files["models/" + os.path.relpath(p, models_dir).replace(os.sep, "/")] = p
    for name, p in files.items():
        if os.path.islink(p) or not os.path.isfile(p):
            raise SystemExit(f"build_bundle: {name}: {p} is not a regular file")
    return files


def sha256_file(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def build(echo_bin, ort_lib, models_dir, out_path, source_commit, created_at) -> str:
    files = collect(echo_bin, ort_lib, models_dir)
    manifest = {"files": {n: sha256_file(p) for n, p in sorted(files.items())},
                "source_commit": source_commit, "created_at": created_at}
    mbytes = (json.dumps(manifest, sort_keys=True, indent=1) + "\n").encode()
    with tarfile.open(out_path, "w", format=tarfile.USTAR_FORMAT) as tf:
        for name in sorted(list(files) + ["MANIFEST.json"]):
            ti = tarfile.TarInfo(name)
            ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = 0, 0, 0, "", ""
            if name == "MANIFEST.json":
                ti.size, ti.mode = len(mbytes), 0o644
                tf.addfile(ti, io.BytesIO(mbytes))
                continue
            ti.size = os.path.getsize(files[name])
            ti.mode = 0o755 if name == "echo" else 0o644
            with open(files[name], "rb") as fh:
                tf.addfile(ti, fh)
    return sha256_file(out_path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--echo-bin", required=True)
    ap.add_argument("--ort-lib", required=True)
    ap.add_argument("--models-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--repo", default=".", help="git repo of the source commit")
    ap.add_argument("--source-commit", help="default: git rev-parse HEAD in --repo")
    ap.add_argument("--created-at", help="override; default: source commit committer time, UTC Z")
    a = ap.parse_args(argv)
    commit = a.source_commit or git(a.repo, "rev-parse", "HEAD")
    created = a.created_at or commit_time(a.repo, commit)
    print(build(a.echo_bin, a.ort_lib, a.models_dir, a.out, commit, created))
    return 0


if __name__ == "__main__":
    sys.exit(main())
