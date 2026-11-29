"""Effect-incapable observation adapters for component Health1 providers."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import subprocess
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from tools import mailbox_onboard
from tools._organ_lifecycle import CommandResult
from tools.germinate.components import mailbox_legacy
from tools.germinate.components import watch as watch_component
from tools.germinate.components.health1_provider import ObservationDeadline, ObservationTimedOut
from tools.germinate.host_substrate import ports as host_ports


class TimedCommandRunner(Protocol):
    def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult: ...


class DeadlineCommandRunner:
    def __init__(self, runner: TimedCommandRunner, deadline: ObservationDeadline) -> None:
        self._runner = runner
        self._deadline = deadline
        self.records: list[tuple[tuple[str, ...], CommandResult]] = []

    def run(self, argv: Sequence[str]) -> CommandResult:
        self._deadline.checkpoint()
        result = self._runner.run(tuple(argv), timeout=self._deadline.remaining())
        self._deadline.checkpoint()
        if not isinstance(result, CommandResult):
            raise TypeError("timed command runner returned an invalid result")
        self.records.append((tuple(argv), result))
        return result


class SubprocessTimedCommandRunner:
    """Read-only subprocess runner whose every invocation is deadline bounded."""

    def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ObservationTimedOut("no observation time remains")
        try:
            completed = subprocess.run(
                list(argv), capture_output=True, text=True, check=False, timeout=timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise ObservationTimedOut(f"observation command timed out: {argv[0]}") from exc
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)


class HostSubstrateObservationAdapter:
    def __init__(self, manifest, runner: TimedCommandRunner) -> None:
        self._manifest = manifest
        self._runner = runner

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        runner = DeadlineCommandRunner(self._runner, deadline)
        subjects = {}
        for subject in sorted(host_ports.manifest_subjects(self._manifest)):
            deadline.checkpoint()
            results = [runner.run(argv) for argv in host_ports.observe_argv(subject)]
            subjects[subject] = host_ports.parse_observation(subject, results)
            deadline.checkpoint()
        return {"host-substrate": {"subjects": subjects}}


class MailboxObservationStateReader(Protocol):
    def load(self) -> Mapping[str, object]: ...


class JsonMailboxObservationStateReader:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def load(self) -> Mapping[str, object]:
        try:
            if self._path.is_symlink() or not self._path.is_file() or self._path.stat().st_size > (1 << 20):
                raise ValueError("durable mailbox state is missing, not regular, or oversized")
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"durable mailbox state is unreadable: {exc}") from None
        if not isinstance(value, dict) or value.get("schema") != 1:
            raise ValueError("durable mailbox state has an unsupported schema")
        installed, managed = value.get("installed"), value.get("managed_wake")
        if not isinstance(installed, list) or not all(isinstance(item, str) for item in installed):
            raise ValueError("durable mailbox installed targets are malformed")
        if not isinstance(managed, list) or not all(isinstance(item, str) for item in managed):
            raise ValueError("durable mailbox managed wake attestations are malformed")
        attestation = value.get("attestation")
        if attestation is not None and not isinstance(attestation, dict):
            raise ValueError("durable mailbox attestation is malformed")
        return {
            "schema": 1,
            "installed": sorted(set(installed)),
            "managed_wake": sorted(set(managed)),
            "attestation": attestation,
        }


class MailboxObservationAdapter:
    def __init__(self, ctx, bindings, runner: TimedCommandRunner, host_identity,
                 state_reader: MailboxObservationStateReader, *, euid: Callable[[], int]) -> None:
        self._ctx = ctx
        self._bindings = tuple(bindings)
        self._runner = runner
        self._host_identity = host_identity
        self._state_reader = state_reader
        self._euid = euid

    @staticmethod
    def _sha(value: object) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _ordinary_directory(path: Path) -> tuple[bool, os.stat_result | None]:
        try:
            result = path.lstat()
        except FileNotFoundError:
            return False, None
        return stat.S_ISDIR(result.st_mode) and not stat.S_ISLNK(result.st_mode), result

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        deadline.checkpoint()
        state = self._state_reader.load()
        deadline.checkpoint()
        runner = DeadlineCommandRunner(self._runner, deadline)

        group_exists = bool(self._host_identity.group_exists(self._ctx.mailbox_group))
        hub_owner_exists = bool(self._host_identity.user_exists(self._ctx.hub_owner))
        hub_root_exists, _hub_stat = self._ordinary_directory(self._ctx.mailbox_hub)
        deadline.checkpoint()

        checks = mailbox_legacy.verify_bindings(
            self._ctx, self._bindings, runner, self._host_identity
        )
        deadline.checkpoint()
        report = [
            {"persona": row.persona, "name": row.name, "ok": row.ok, "detail": row.detail}
            for row in checks
        ]
        managed = frozenset(state["managed_wake"])
        maildirs: dict[str, object] = {}
        units: dict[str, object] = {}
        acl_text: dict[str, str] = {}
        record_by_argv = {argv: result for argv, result in runner.records}
        for binding in self._bindings:
            deadline.checkpoint()
            path = self._ctx.mailbox_hub / binding.persona
            present, result = self._ordinary_directory(path)
            if result is None:
                maildirs[binding.persona] = {"present": False, "kind": "absent", "owned": True}
            else:
                maildirs[binding.persona] = {
                    "present": present,
                    "mode": format(stat.S_IMODE(result.st_mode), "o"),
                    "kind": "directory" if present else "hostile",
                    "owned": result.st_uid == self._euid(),
                }
            timer = f"{mailbox_onboard.WAKE_UNIT_STEM}@{binding.persona}.timer"
            enabled_result = record_by_argv.get(("systemctl", "--user", "is-enabled", timer))
            enabled = bool(
                enabled_result
                and enabled_result.returncode == 0
                and enabled_result.stdout.strip() == "enabled"
            )
            units[binding.persona] = {
                "file": binding.persona in managed,
                "managed": binding.persona in managed,
                "enabled": enabled,
            }
            argv = ("getfacl", "-p", str(path), str(path / "new"), str(path / "tmp"))
            acl_result = record_by_argv.get(argv)
            if acl_result is not None:
                acl_text[binding.persona] = acl_result.stdout
            deadline.checkpoint()

        substrate = {
            "group": group_exists,
            "hub_owner": hub_owner_exists,
            "hub_root": hub_root_exists,
        }
        facts = {
            "substrate": substrate,
            "maildir_modes": {
                persona: value.get("mode")
                for persona, value in sorted(maildirs.items())
                if isinstance(value, dict) and value.get("present")
            },
            "maildir_acls": {
                persona: self._sha(acl_text.get(persona))
                for persona, value in sorted(maildirs.items())
                if isinstance(value, dict) and value.get("present")
            },
            "unit_markers": {
                persona: bool(value.get("managed"))
                for persona, value in sorted(units.items())
                if isinstance(value, dict) and value.get("file")
            },
        }
        evidence = {
            "verify_rc": "0" if all(row["ok"] is True for row in report) else "1",
            "report_sha256": self._sha(report),
            "facts_sha256": self._sha(facts),
            "hub": str(self._ctx.mailbox_hub),
            "group": self._ctx.mailbox_group,
            "hub_owner": self._ctx.hub_owner,
            "personas": ",".join(sorted(binding.persona for binding in self._bindings)),
        }

        def wake(persona: str) -> str:
            if persona in self._ctx.wake_timer_personas:
                return "sole"
            if persona in self._ctx.wake_timer_secondary_personas:
                return "secondary"
            return "none"

        observation = {
            "context": {
                "hub": str(self._ctx.mailbox_hub),
                "group": self._ctx.mailbox_group,
                "hub_owner": self._ctx.hub_owner,
                "maildir_mode": format(mailbox_onboard.MAILBOX_DIR_MODE, "o"),
                "personas": {
                    binding.persona: {"account": binding.account, "wake": wake(binding.persona)}
                    for binding in self._bindings
                },
            },
            "substrate": substrate,
            "verify": {"rc": int(evidence["verify_rc"]), "report": report},
            "evidence": evidence,
            "attestation": state["attestation"],
            "maildirs": maildirs,
            "units": units,
            "installed": state["installed"],
        }
        deadline.checkpoint()
        return {"mailbox-organ": observation}


class WatchObservationAdapter:
    def __init__(self, reader, context_factory: Callable[[float], object]) -> None:
        self._reader = reader
        self._context_factory = context_factory

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        deadline.checkpoint()
        context = self._context_factory(deadline.expires_at)
        deadline.checkpoint()
        value = self._reader.observe_with_deadline(context, "system", deadline)
        deadline.checkpoint()
        if not isinstance(value, Mapping):
            raise TypeError("watch evidence reader returned a non-mapping observation")
        return {
            watch_component.HANDLER: dict(value),
            self._reader.name: dict(value),
        }
