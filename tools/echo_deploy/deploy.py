#!/usr/bin/env python3
"""deploy: HO-side client for the echo-deploy-agent (build, install, activate, deactivate, status, rollback, config-restart).

Intent: ship a verified Echo bundle to the hvnode container through the one forced-command
key and roll it back (ADR-251 B6, T-6393). The remote verb is the ssh command string;
the container's authorized_keys forced command reads it from SSH_ORIGINAL_COMMAND.

    deploy.py ship --key K --host H --echo-bin B --ort-lib L --models-dir M --out bundle.tar
    deploy.py install|activate|deactivate|status|rollback ...
        (activate takes --sha, install --bundle --sha)
    deploy.py config-restart --subsystem speechmatics-stt ...
        (T-7134: the agent holds the allowlist and builds the request; this only names the subsystem)
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

try:
    from tools.echo_deploy import build_bundle
except ImportError:  # run as a script from this directory
    import build_bundle  # type: ignore


#: A subsystem name is one shell-inert token. The agent's allowlist decides what is
#: restartable; this only keeps the forced-command string to exactly two words (same
#: shape and length the agent accepts).
SUBSYSTEM_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def ssh_cmd(key: str, host: str, user: str, remote_verb: str) -> list[str]:
    return ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            f"{user}@{host}", remote_verb]


def default_runner(cmd, stdin_path=None):
    fh = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    try:
        p = subprocess.run(cmd, stdin=fh, capture_output=True, text=True)
    finally:
        if stdin_path:
            fh.close()
    return p.returncode, p.stdout


def remote(args, verb: str, stdin_path=None, runner=default_runner) -> dict:
    rc, out = runner(ssh_cmd(args.key, args.host, args.user, verb), stdin_path)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    try:
        res = json.loads(lines[-1])
    except (IndexError, ValueError):
        res = {"ok": False, "error": "no-json-from-agent"}
    if rc != 0:
        res["ok"] = False
    return res


def ship(args, runner=default_runner) -> list[dict]:
    """build -> install -> activate. Stops at the first failure."""
    commit = args.source_commit or build_bundle.git(args.repo, "rev-parse", "HEAD")
    created = args.created_at or build_bundle.commit_time(args.repo, commit)
    sha = build_bundle.build(args.echo_bin, args.ort_lib, args.models_dir, args.out, commit, created)
    results = [{"ok": True, "op": "build", "sha": sha, "bundle": args.out}]
    for verb, stdin in ((f"install {sha}", args.out), (f"activate {sha}", None)):
        results.append(remote(args, verb, stdin, runner))
        if not results[-1]["ok"]:
            break
    return results


def main(argv=None, runner=default_runner) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("op", choices=["ship", "install", "activate", "deactivate", "status", "rollback",
                                   "config-restart"])
    ap.add_argument("--key", required=True)
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="echo")
    ap.add_argument("--sha")
    ap.add_argument("--bundle")
    ap.add_argument("--subsystem")
    ap.add_argument("--echo-bin")
    ap.add_argument("--ort-lib")
    ap.add_argument("--models-dir")
    ap.add_argument("--out", default="echo-bundle.tar")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--source-commit")
    ap.add_argument("--created-at")
    a = ap.parse_args(argv)
    if a.op == "ship":
        if not (a.echo_bin and a.ort_lib and a.models_dir):
            ap.error("ship needs --echo-bin --ort-lib --models-dir")
        results = ship(a, runner)
    elif a.op == "install":
        if not (a.sha and a.bundle):
            ap.error("install needs --sha and --bundle")
        results = [remote(a, f"install {a.sha}", a.bundle, runner)]
    elif a.op == "activate":
        if not a.sha:
            ap.error("activate needs --sha")
        results = [remote(a, f"activate {a.sha}", None, runner)]
    elif a.op == "config-restart":
        if not (a.subsystem and SUBSYSTEM_RE.fullmatch(a.subsystem)):
            ap.error("config-restart needs --subsystem <name> (lowercase letters, digits, hyphens)")
        results = [remote(a, f"config-restart {a.subsystem}", None, runner)]
    else:
        results = [remote(a, a.op, None, runner)]
    for r in results:
        print(json.dumps(r, sort_keys=True))
    return 0 if all(r.get("ok") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
