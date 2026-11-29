#!/usr/bin/env python3
"""Run the literal tools unittest gate from a bound, object-complete checkout."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import resource
import secrets
import signal
import stat
import subprocess
import sys
import time


REFUSAL = 64
INVALID_RESULT = 65
OID_RE = re.compile(r"[0-9a-f]{40}\Z")
SUMMARY_RE = re.compile(r"Ran (\d+) tests? in ([0-9.]+)s")
COUNT_RE = re.compile(
    r"(failures|errors|skipped|expected failures|unexpected successes)=(\d+)"
)


@dataclass
class OutputBinding:
    requested_parent: Path
    resolved_parent: Path
    name: str
    dir_fd: int

    def stable(self) -> bool:
        try:
            requested = self.requested_parent.resolve(strict=True)
            anchored = Path(f"/proc/self/fd/{self.dir_fd}").resolve(strict=True)
        except (FileNotFoundError, OSError):
            return False
        return requested == anchored == self.resolved_parent

    def close(self) -> None:
        os.close(self.dir_fd)


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode:
        raise ValueError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()


def preflight(repo: Path, base: str, head: str, tree: str,
              pinned: list[str]) -> dict[str, str]:
    if git(repo, "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("checkout is shallow; full history/object closure is required")
    if git(repo, "status", "--porcelain"):
        raise ValueError("checkout must be clean")
    for label, oid, kind in (("base", base, "commit"), ("head", head, "commit"),
                             ("tree", tree, "tree")):
        try:
            git(repo, "cat-file", "-e", f"{oid}^{{{kind}}}")
        except ValueError as exc:
            raise ValueError(f"missing {label} object {oid}: {exc}") from exc
    for oid in pinned:
        try:
            git(repo, "cat-file", "-e", f"{oid}^{{commit}}")
        except ValueError as exc:
            raise ValueError(f"missing pinned object {oid}: {exc}") from exc
    actual_head = git(repo, "rev-parse", "HEAD")
    actual_tree = git(repo, "rev-parse", "HEAD^{tree}")
    if actual_tree != tree:
        raise ValueError(f"checkout tree mismatch: expected {tree}, got {actual_tree}")
    return {"checkout_head": actual_head, "head": head, "base": base, "tree": tree}


def open_output_binding(repo: Path, path: Path, label: str) -> OutputBinding:
    root = repo.resolve()
    if path.name in ("", ".", "..") or Path(path.name).name != path.name:
        raise ValueError(f"{label} must have a simple basename: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    requested_parent = path.parent
    resolved_parent = requested_parent.resolve(strict=True)
    if resolved_parent == root or resolved_parent.is_relative_to(root):
        raise ValueError(f"{label} must be outside checkout: {path}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        dir_fd = os.open(resolved_parent, flags)
    except OSError as exc:
        raise ValueError(f"cannot anchor {label} parent {resolved_parent}: {exc}") from exc
    binding = OutputBinding(requested_parent, resolved_parent, path.name, dir_fd)
    if not binding.stable():
        binding.close()
        raise ValueError(f"{label} parent changed while anchoring: {path.parent}")
    return binding


def validate_inputs(identities: list[str]) -> None:
    for value in identities:
        if not OID_RE.fullmatch(value):
            raise ValueError(f"identity must be an exact lowercase 40-hex oid: {value}")


def counts_from(output: str) -> tuple[dict[str, int], float | None, str]:
    summary = list(SUMMARY_RE.finditer(output))
    run = int(summary[-1].group(1)) if summary else 0
    duration = float(summary[-1].group(2)) if summary else None
    counts = {"run": run, "failures": 0, "errors": 0,
              "skipped": 0, "expected_failures": 0,
              "unexpected_successes": 0}
    tail = output[summary[-1].end():] if summary else output
    for name, value in COUNT_RE.findall(tail):
        counts[name.replace(" ", "_")] = int(value)
    return counts, duration, tail


def invalidate_receipt(binding: OutputBinding) -> None:
    try:
        os.unlink(binding.name, dir_fd=binding.dir_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"cannot invalidate stale receipt {binding.name}: {exc}") from exc


def create_log(binding: OutputBinding):
    if not binding.stable():
        raise ValueError("log parent changed before creation")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(binding.name, flags, 0o600, dir_fd=binding.dir_fd)
    except FileExistsError as exc:
        raise ValueError(f"log target already exists: {binding.name}") from exc
    mode = os.fstat(fd).st_mode
    if not stat.S_ISREG(mode):
        os.close(fd)
        raise ValueError(f"created log is not a regular file: {binding.name}")
    return os.fdopen(fd, "w", encoding="utf-8")


@contextmanager
def block_publish_termination():
    blocked = {signal.SIGTERM, signal.SIGINT}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def write_receipt(binding: OutputBinding, data: dict) -> None:
    tmp_name = ""
    with block_publish_termination():
        for _ in range(100):
            tmp_name = f".{binding.name}.{secrets.token_hex(12)}"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
            try:
                fd = os.open(tmp_name, flags, 0o600, dir_fd=binding.dir_fd)
                break
            except FileExistsError:
                continue
        else:
            raise OSError("could not allocate exclusive receipt temporary")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, sort_keys=True, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, binding.name,
                       src_dir_fd=binding.dir_fd, dst_dir_fd=binding.dir_fd)
            tmp_name = ""
            os.fsync(binding.dir_fd)
            if not binding.stable():
                try:
                    os.unlink(binding.name, dir_fd=binding.dir_fd)
                except FileNotFoundError:
                    pass
                os.fsync(binding.dir_fd)
                raise ValueError("receipt parent changed during publish")
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name, dir_fd=binding.dir_fd)
                except FileNotFoundError:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--pinned-sha", action="append", default=[], required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args(argv)

    receipt_binding = None
    log_binding = None
    try:
        receipt_binding = open_output_binding(args.repo, args.receipt, "receipt")
        invalidate_receipt(receipt_binding)
        log_binding = open_output_binding(args.repo, args.log, "log")
        if (log_binding.resolved_parent == receipt_binding.resolved_parent
                and log_binding.name == receipt_binding.name):
            raise ValueError("log and receipt must be distinct paths")
        validate_inputs([args.base, args.head, args.tree, *args.pinned_sha])
        identity = preflight(args.repo, args.base, args.head, args.tree, args.pinned_sha)
        log_handle = create_log(log_binding)
    except ValueError as exc:
        if log_binding is not None:
            log_binding.close()
        if receipt_binding is not None:
            receipt_binding.close()
        print(f"REFUSED: {exc}", file=sys.stderr)
        return REFUSAL

    command = [str(args.python), "-m", "unittest", "discover", "-v", "tools"]
    started = time.monotonic()
    captured: list[str] = []
    with log_handle as log:
        proc = subprocess.Popen(command, cwd=args.repo, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                bufsize=1)
        assert proc.stdout is not None
        for line in proc.stdout:
            captured.append(line)
            log.write(line)
            log.flush()
            sys.stdout.write(line)
            sys.stdout.flush()
        rc = proc.wait()
    wall_seconds = time.monotonic() - started
    output = "".join(captured)
    counts, suite_seconds, result_tail = counts_from(output)
    terminal_ok = bool(re.search(r"^OK(?: \(|$)", result_tail, re.MULTILINE))
    log_binding_stable = log_binding.stable()
    valid_green = (rc == 0 and counts["run"] > 0 and suite_seconds is not None
                   and terminal_ok and counts["failures"] == 0 and counts["errors"] == 0
                   and counts["unexpected_successes"] == 0 and log_binding_stable)
    runner_rc = rc if rc != 0 else (0 if valid_green else INVALID_RESULT)
    receipt = {
        **identity,
        "pinned_shas": args.pinned_sha,
        "command": command,
        "unittest_rc": rc,
        "runner_rc": runner_rc,
        "verdict": "GREEN" if valid_green else ("RED" if rc != 0 else "INVALID"),
        "counts": counts,
        "suite_seconds": suite_seconds,
        "wall_seconds": round(wall_seconds, 3),
        "peak_child_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
        "log": str(log_binding.resolved_parent / log_binding.name),
        "log_binding_stable": log_binding_stable,
    }
    try:
        if not receipt_binding.stable():
            print("INVALID: receipt parent changed before publish", file=sys.stderr)
            return INVALID_RESULT
        try:
            write_receipt(receipt_binding, receipt)
        except (OSError, ValueError) as exc:
            print(f"INVALID: receipt publication failed: {exc}", file=sys.stderr)
            return INVALID_RESULT
    finally:
        log_binding.close()
        receipt_binding.close()
    return runner_rc


if __name__ == "__main__":
    raise SystemExit(main())
