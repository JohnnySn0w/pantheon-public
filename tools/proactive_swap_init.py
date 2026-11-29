#!/usr/bin/env python3
"""Initiate an operator-directed harness swap for one persona."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from tools import harness_state as hs
except ImportError:  # pragma: no cover - direct script execution
    import harness_state as hs  # type: ignore[no-redef]
import persona_bringup


COMPLETION_GATE_SCHEMA = "pantheon-operator-completion-gate/v1"
OPERATOR_RECEIPT_LIMIT_BYTES = 65536


@dataclass(frozen=True)
class OperatorCompletionGateReceipt:
    schema: str
    ok: bool
    status: str | None
    correlation_id: str | None
    destination: str | None
    error: str | None = None


def _default_manifest() -> Path:
    return Path(os.environ.get("PANTHEON_INSTANCE_MANIFEST", str(Path(__file__).resolve().parent.parent / "instance.yaml")))


def _default_state_root() -> Path:
    """Resolve the personas dir through the canonical T-5028 state-root guard."""
    return hs.state_root_from_env() / "personas"


def _bounded_error(value: str, *, limit: int = 240) -> str:
    cleaned = " ".join(value.replace("\x00", "").split())
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def parse_operator_receipt(raw: str) -> Mapping[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("operator receipt is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("operator receipt must be a JSON object")
    return payload


def operator_completion_gate(
    payload: Mapping[str, Any],
    *,
    expected_correlation_id: str,
    expected_destination: str,
) -> OperatorCompletionGateReceipt:
    receipt = payload.get("receipt")
    if not expected_correlation_id or not expected_destination:
        return OperatorCompletionGateReceipt(
            schema=COMPLETION_GATE_SCHEMA,
            ok=False,
            status=None,
            correlation_id=None,
            destination=None,
            error="completion gate expectations must be nonempty",
        )
    if not isinstance(payload.get("ok"), bool) or payload.get("ok") is not True or not isinstance(receipt, Mapping):
        return OperatorCompletionGateReceipt(
            schema=COMPLETION_GATE_SCHEMA,
            ok=False,
            status=None,
            correlation_id=None,
            destination=None,
            error="operator receipt is not ok:true with receipt object",
        )
    status = receipt.get("status")
    correlation_id = receipt.get("correlation_id")
    destination = receipt.get("destination")
    if not isinstance(status, str) or not isinstance(correlation_id, str) or not isinstance(destination, str):
        return OperatorCompletionGateReceipt(
            schema=COMPLETION_GATE_SCHEMA,
            ok=False,
            status=status if isinstance(status, str) else None,
            correlation_id=correlation_id if isinstance(correlation_id, str) else None,
            destination=destination if isinstance(destination, str) else None,
            error="operator completion receipt missing required identity fields",
        )
    if correlation_id != expected_correlation_id or destination != expected_destination:
        return OperatorCompletionGateReceipt(
            schema=COMPLETION_GATE_SCHEMA,
            ok=False,
            status=status,
            correlation_id=correlation_id,
            destination=destination,
            error="operator completion receipt identity mismatch",
        )
    if status == "completed":
        return OperatorCompletionGateReceipt(
            schema=COMPLETION_GATE_SCHEMA,
            ok=True,
            status=status,
            correlation_id=correlation_id,
            destination=destination,
        )
    return OperatorCompletionGateReceipt(
        schema=COMPLETION_GATE_SCHEMA,
        ok=False,
        status=status,
        correlation_id=correlation_id,
        destination=destination,
        error=f"operator receipt status is not completed: {status!r}",
    )


def completion_gate_main(
    *,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
    expected_correlation_id: str,
    expected_destination: str,
) -> int:
    del stderr
    try:
        raw = stdin.read(OPERATOR_RECEIPT_LIMIT_BYTES + 1)
        if len(raw) > OPERATOR_RECEIPT_LIMIT_BYTES:
            raise ValueError("operator receipt exceeds bounded completion-gate limit")
        payload = parse_operator_receipt(raw)
        receipt = operator_completion_gate(
            payload,
            expected_correlation_id=expected_correlation_id,
            expected_destination=expected_destination,
        )
    except Exception as exc:
        receipt = OperatorCompletionGateReceipt(
            schema=COMPLETION_GATE_SCHEMA,
            ok=False,
            status=None,
            correlation_id=None,
            destination=None,
            error=_bounded_error(f"{type(exc).__name__}: {exc}"),
        )
    print(json.dumps(dataclasses.asdict(receipt), sort_keys=True), file=stdout)
    return 0 if receipt.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--completion-gate", action="store_true")
    parser.add_argument("--recover-compensation-failed", action="store_true")
    parser.add_argument("--recover-compensation-failed-target-live", action="store_true")
    parser.add_argument("--recover-started-unverified", action="store_true")
    parser.add_argument("--expect-correlation-id")
    parser.add_argument("--expect-destination")
    parser.add_argument("--expect-transition-id")
    parser.add_argument("--expect-transition-sha256")
    parser.add_argument("--expect-predecessor-sha256")
    parser.add_argument("legacy_persona", nargs="?")
    parser.add_argument("--manifest", type=Path, default=_default_manifest())
    parser.add_argument("--persona")
    parser.add_argument("--source")
    parser.add_argument("--destination")
    parser.add_argument("--trigger", choices=("operator",), default="operator")
    parser.add_argument("--correlation-id")
    parser.add_argument("--recovery-id")
    parser.add_argument("--reason")
    parser.add_argument(
        "--override-hold",
        action="store_true",
        help="T-5028: if the destination is operator-held, clear the hold (ledgered via the "
        "harness CLI), alert Recovery, then swap. Requires --reason. Fresh initiations only.",
    )
    parser.add_argument("--state-root", type=Path, default=_default_state_root())
    args = parser.parse_args(argv)

    modes = [
        args.completion_gate,
        args.recover_compensation_failed,
        args.recover_compensation_failed_target_live,
        args.recover_started_unverified,
    ]
    if sum(1 for item in modes if item) > 1:
        parser.error(
            "--completion-gate, --recover-compensation-failed, "
            "--recover-compensation-failed-target-live, and --recover-started-unverified "
            "are mutually exclusive"
        )
    if args.override_hold and any(modes):
        parser.error("--override-hold applies to a fresh operator swap only, not to a gate or recovery mode")
    if args.completion_gate:
        if not args.expect_correlation_id or not args.expect_destination:
            parser.error("--completion-gate requires --expect-correlation-id and --expect-destination")
        return completion_gate_main(
            expected_correlation_id=args.expect_correlation_id,
            expected_destination=args.expect_destination,
        )

    persona = args.persona or args.legacy_persona
    if not persona:
        parser.error("--persona or legacy <persona> is required")
    if args.persona and args.legacy_persona and args.persona != args.legacy_persona:
        parser.error("legacy <persona> must match --persona")
    if args.recover_compensation_failed:
        missing = [
            option
            for option, value in (
                ("--source", args.source),
                ("--destination", args.destination),
                ("--recovery-id", args.recovery_id),
                ("--expect-transition-id", args.expect_transition_id),
                ("--expect-transition-sha256", args.expect_transition_sha256),
                ("--reason", args.reason),
            )
            if not value
        ]
        if missing:
            parser.error("--recover-compensation-failed requires " + ", ".join(missing))
        try:
            receipt = persona_bringup.operator_compensation_recovery(
                manifest_path=args.manifest,
                persona=persona,
                source=args.source,
                destination=args.destination,
                recovery_id=args.recovery_id,
                expected_transition_id=args.expect_transition_id,
                expected_transition_sha256=args.expect_transition_sha256,
                reason=args.reason,
                state_root=args.state_root,
            )
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, sort_keys=True))
            return 1
        print(json.dumps({"ok": True, "receipt": dataclasses.asdict(receipt)}, sort_keys=True))
        return 0
    if args.recover_compensation_failed_target_live:
        missing = [
            option
            for option, value in (
                ("--source", args.source),
                ("--destination", args.destination),
                ("--recovery-id", args.recovery_id),
                ("--expect-transition-id", args.expect_transition_id),
                ("--expect-transition-sha256", args.expect_transition_sha256),
                ("--expect-predecessor-sha256", args.expect_predecessor_sha256),
                ("--correlation-id", args.correlation_id),
                ("--reason", args.reason),
            )
            if not value
        ]
        if missing:
            parser.error("--recover-compensation-failed-target-live requires " + ", ".join(missing))
        try:
            receipt = persona_bringup.operator_compensation_failed_target_live_recovery(
                manifest_path=args.manifest,
                persona=persona,
                source=args.source,
                destination=args.destination,
                recovery_id=args.recovery_id,
                expected_transition_id=args.expect_transition_id,
                expected_transition_sha256=args.expect_transition_sha256,
                expected_predecessor_sha256=args.expect_predecessor_sha256,
                correlation_id=args.correlation_id,
                reason=args.reason,
                state_root=args.state_root,
            )
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, sort_keys=True))
            return 1
        print(json.dumps({"ok": True, "receipt": dataclasses.asdict(receipt)}, sort_keys=True))
        return 0
    if args.recover_started_unverified:
        missing = [
            option
            for option, value in (
                ("--source", args.source),
                ("--destination", args.destination),
                ("--recovery-id", args.recovery_id),
                ("--expect-transition-id", args.expect_transition_id),
                ("--expect-transition-sha256", args.expect_transition_sha256),
                ("--correlation-id", args.correlation_id),
                ("--reason", args.reason),
            )
            if not value
        ]
        if missing:
            parser.error("--recover-started-unverified requires " + ", ".join(missing))
        try:
            receipt = persona_bringup.operator_started_unverified_recovery(
                manifest_path=args.manifest,
                persona=persona,
                source=args.source,
                destination=args.destination,
                recovery_id=args.recovery_id,
                expected_transition_id=args.expect_transition_id,
                expected_transition_sha256=args.expect_transition_sha256,
                correlation_id=args.correlation_id,
                reason=args.reason,
                state_root=args.state_root,
            )
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, sort_keys=True))
            return 1
        print(json.dumps({"ok": True, "receipt": dataclasses.asdict(receipt)}, sort_keys=True))
        return 0
    destination = args.destination
    if destination is None:
        current = persona_bringup.load_binding(args.manifest, persona)
        fallback = persona_bringup.first_fallback_binding(args.manifest, current)
        if fallback is None:
            parser.error(f"{persona} has no configured fallback in {args.manifest}")
        destination = persona_bringup.runtime_reference(fallback)
    correlation_id = args.correlation_id or f"operator-{uuid.uuid4().hex}"
    try:
        receipt = persona_bringup.operator_target_swap(
            manifest_path=args.manifest,
            persona=persona,
            destination=destination,
            trigger=args.trigger,
            correlation_id=correlation_id,
            state_root=args.state_root,
            override_hold=args.override_hold,
            override_reason=args.reason,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, "receipt": dataclasses.asdict(receipt)}, sort_keys=True))
    return 0


# T-6949: a mutating swap must not run inline in its caller. On 2026-11-18 the outgoing codex Recovery
# session ran this tool on ITSELF; replacing that runtime killed the driver right after the launch
# boundary and left the transition started-unverified for 35 minutes. Every mode that mutates a
# runtime re-runs itself as a transient user service, outside any persona runtime scope, so caller
# death cannot strand it. The caller still waits and gets the same stdout and exit code.
# Ctrl-C on the waiting caller does not stop the swap (the unit runs on; files are kept).
DETACHED_ENV = "PANTHEON_OPERATOR_SWAP_DETACHED"
_PASSTHROUGH_ENV = ("HOME", "PATH", "LANG")


def _needs_detach(argv: list[str]) -> bool:
    if os.environ.get(DETACHED_ENV) == "1":
        return False                       # already inside the transient unit
    for a in argv:
        if a in ("-h", "--help") or (len(a) > 6 and "--completion-gate".startswith(a.split("=")[0])):
            return False                   # read-only (argparse also accepts --completion abbreviations)
    return True


def _detach_command(argv: list[str], unit: str, out: Path, err: Path, env: Mapping[str, str]) -> list[str]:
    # --setenv=KEY (no value) copies KEY from systemd-run's own environment, so values never appear
    # in argv (/proc/<pid>/cmdline is world-readable) or in the journal's "Started ..." line.
    cmd = ["systemd-run", "--user", "--collect", "--wait", "--quiet", "--unit", unit,
           "--working-directory", os.getcwd(),
           "-p", f"StandardOutput=file:{out}", "-p", f"StandardError=file:{err}"]
    for key in sorted(env):
        if key.startswith("PANTHEON_") or key in _PASSTHROUGH_ENV:
            cmd.append(f"--setenv={key}")
    return cmd + [sys.executable, str(Path(__file__).resolve()), *argv]


def _user_bus_env() -> dict[str, str]:
    """`sudo -u <acct> bash -c ...` (the relogin SOP's path) drops XDG_RUNTIME_DIR, and
    systemd-run --user cannot find the user bus without it. Fill it from the uid when the
    runtime dir exists; never invent one that does not."""
    env = dict(os.environ)
    if not env.get("XDG_RUNTIME_DIR"):
        candidate = Path(f"/run/user/{os.getuid()}")
        if candidate.is_dir():
            env["XDG_RUNTIME_DIR"] = str(candidate)
    return env


def _fail(stdout: TextIO, error: str) -> int:
    print(json.dumps({"ok": False, "error": error}, sort_keys=True), file=stdout)
    return 1


def run_detached(argv: list[str], *, run=subprocess.run,
                 stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    """Re-run this tool under systemd-run --user --wait and relay its output and exit code.

    Fails closed: if the transient unit cannot be started there is no inline fallback, because
    inline is exactly the mode that strands a self-swap."""
    unit = f"pantheon-operator-swap-{uuid.uuid4().hex[:12]}"
    env = _user_bus_env()
    env[DETACHED_ENV] = "1"
    try:
        work = Path(tempfile.mkdtemp(prefix="operator-swap-", dir=env.get("XDG_RUNTIME_DIR") or None))
    except OSError as exc:
        return _fail(stdout, f"detach failed: {type(exc).__name__}: {exc}")
    out, err = work / "stdout", work / "stderr"
    keep = False
    try:
        try:
            proc = run(_detach_command(argv, unit, out, err, env), capture_output=True, text=True, env=env)
        except KeyboardInterrupt:
            # Interrupting the wait does NOT stop the swap: the unit keeps running and still writes
            # its receipt. Keep the files and say where they are.
            keep = True
            print(f"[proactive_swap_init] interrupted; the swap continues in {unit}.service. "
                  f"Receipt will be in {out} (stderr {err}); check transition.json.", file=stderr)
            return 130
        except OSError as exc:
            return _fail(stdout, f"detach failed: {type(exc).__name__}: {exc}")
        if not out.exists() and proc.returncode != 0:
            # systemd-run itself failed (no user bus, unit-name collision, unstartable program)
            detail = _bounded_error((proc.stderr or proc.stdout or "").strip() or f"rc {proc.returncode}")
            return _fail(stdout, f"detach failed (systemd-run --user): {detail}")
        for path, stream in ((out, stdout), (err, stderr)):
            try:
                stream.write(path.read_text(encoding="utf-8", errors="replace"))
            except FileNotFoundError:
                pass
        return proc.returncode
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def _entry(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if _needs_detach(argv):
        return run_detached(argv)
    # Inside the unit: drop the marker before anything launches a runtime. A tmux server started
    # from here inherits this environment, and a leaked marker would make that seat's next
    # self-swap run inline again (the T-6949 bug).
    os.environ.pop(DETACHED_ENV, None)
    return main(argv)


if __name__ == "__main__":
    sys.exit(_entry())
