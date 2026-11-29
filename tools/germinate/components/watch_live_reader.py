"""Observation-only committed-tree and run-state reader for the watch component."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from tools.germinate.components import watch_evidence as E
from tools.germinate.components import watch_identity as I
from tools.germinate.engine.run_state import validate_ulid


class EvidenceRefused(RuntimeError):
    pass


def _checkpoint(deadline) -> None:
    if deadline is not None:
        deadline.checkpoint()


def _git(repo: Path, *args: str, binary: bool = False, deadline=None) -> bytes | str:
    timeout = None if deadline is None else deadline.remaining()
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise EvidenceRefused(f"git {' '.join(args)} exceeded the observation deadline") from exc
    _checkpoint(deadline)
    if result.returncode:
        raise EvidenceRefused(result.stderr.decode("utf-8", "replace").strip() or f"git {' '.join(args)} failed")
    return result.stdout if binary else result.stdout.decode("utf-8", "strict").strip()


def _forbidden() -> bytes:
    return ("HERME" + "S.md").encode("ascii")


def _snapshot(repo: Path, deadline=None) -> tuple[Path, tempfile.TemporaryDirectory[str], dict[str, bytes], str]:
    head = str(_git(repo, "rev-parse", "HEAD^{commit}", deadline=deadline))
    names = [f"tools/systemd/{name}" for name in E.unit_names()]
    names += ["knowledge/watch/topics.md", "knowledge/watch/reports"]
    archive = _git(repo, "archive", "--format=tar", head, "--", *names, binary=True, deadline=deadline)
    blobs: dict[str, bytes] = {}
    dirs: set[str] = set()
    needle = _forbidden()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        for member in tf.getmembers():
            _checkpoint(deadline)
            pure = PurePosixPath(member.name)
            if pure.is_absolute() or ".." in pure.parts:
                raise EvidenceRefused(f"unsafe committed path {member.name!r}")
            if any(needle in part.encode("utf-8") for part in pure.parts):
                raise EvidenceRefused(f"forbidden byte sequence in committed path {member.name!r}")
            if member.isdir():
                dirs.add(member.name.rstrip("/"))
                continue
            if not member.isfile():
                raise EvidenceRefused(f"committed path {member.name!r} is a symlink or special entry; refusing non-descent")
            opened = tf.extractfile(member)
            if opened is None:
                raise EvidenceRefused(f"cannot read committed blob {member.name!r}")
            data = opened.read()
            _checkpoint(deadline)
            if needle in data:
                raise EvidenceRefused(f"forbidden byte sequence in committed content {member.name!r}")
            blobs[member.name] = data
    temp = tempfile.TemporaryDirectory(prefix="watch-head-")
    root = Path(temp.name)
    for name in sorted(dirs):
        _checkpoint(deadline)
        (root / name).mkdir(parents=True, exist_ok=True)
    for name, data in sorted(blobs.items()):
        _checkpoint(deadline)
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        _checkpoint(deadline)
    return root, temp, blobs, head


def _report(root: Path, deadline=None) -> dict[str, Any] | None:
    _checkpoint(deadline)
    path = I.report_path(root)
    if not path.exists():
        return None
    if path.is_symlink():
        raise EvidenceRefused("decommission report is a symlink; refusing escape")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EvidenceRefused(f"decommission report is unreadable: {exc}") from None
    _checkpoint(deadline)
    keys = {
        "schema", "observed_at", "install_run_id", "install_attestation_sha256",
        "dry_run", "planned", "changed", "manifest", "warnings",
    }
    if not isinstance(doc, dict) or set(doc) != keys or doc.get("schema") != I.REPORT_SCHEMA:
        raise EvidenceRefused("decommission report has the wrong schema")
    strings = ("observed_at", "install_run_id", "install_attestation_sha256")
    lists = ("planned", "changed", "manifest", "warnings")
    if not all(isinstance(doc.get(key), str) and doc[key] for key in strings):
        raise EvidenceRefused("decommission report binding fields are malformed")
    try:
        datetime.strptime(doc["observed_at"], "%Y-%m-%dT%H:%M:%SZ")
        validate_ulid(doc["install_run_id"])
    except ValueError as exc:
        raise EvidenceRefused(f"decommission report binding fields are malformed: {exc}") from None
    digest = doc["install_attestation_sha256"]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise EvidenceRefused("decommission report binding fields are malformed: digest is not lowercase sha256")
    if not isinstance(doc.get("dry_run"), bool) or not all(
        isinstance(doc.get(key), list) and all(isinstance(value, str) for value in doc[key]) for key in lists
    ):
        raise EvidenceRefused("decommission report outcome fields are malformed")
    return doc


class WatchLiveReader:
    name = "watch-live-reader"
    component = "watch"
    tier = "planning"
    steward = "specialist"
    account = "agent-specialist"

    def observe(self, context, scope):
        return self.observe_with_deadline(context, scope, None)

    def observe_with_deadline(self, context, scope, deadline):
        _checkpoint(deadline)
        if scope != "system":
            raise EvidenceRefused(f"watch evidence reader serves system scope, not {scope!r}")
        evidence = None
        if (context.repo_root / ".git").exists():
            root, temp, _blobs, head = _snapshot(context.repo_root, deadline)
            try:
                _checkpoint(deadline)
                reports = root / "knowledge/watch/reports"
                index = E.newest_day_index(reports)
                rel = index.relative_to(root).as_posix() if index is not None else None
                author = str(_git(context.repo_root, "log", "-1", "--format=%an", head, "--", rel, deadline=deadline)) if rel else None
                subject = str(_git(context.repo_root, "log", "-1", "--format=%s", head, "--", rel, deadline=deadline)) if rel else None
                evidence = E.collect(
                    templates_dir=root / "tools/systemd",
                    topics_path=root / "knowledge/watch/topics.md",
                    reports_root=reports,
                    day_index_path=index,
                    landing_author=author,
                    landing_subject=subject,
                    repo_head=head,
                    observed_at=context.observed_at,
                )
                _checkpoint(deadline)
            finally:
                temp.cleanup()
        identity = None
        identity_error = None
        try:
            _checkpoint(deadline)
            identity = I.current_install_identity(
                context.run_state_root,
                instance=context.instance,
                scope=scope,
                applying_remove_op_id=context.operation_id,
            ).to_json()
            _checkpoint(deadline)
        except I.IdentityRefused as exc:
            identity_error = str(exc)
        return {
            "evidence": evidence,
            "decommission": _report(context.run_state_root, deadline),
            "install_identity": identity,
            "identity_error": identity_error,
        }


READER = WatchLiveReader()
