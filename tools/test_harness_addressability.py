#!/usr/bin/env python3
"""Harness-level cross-agent addressability acceptance (T-6462).

Ordinary test discovery is hermetic.  The explicit ``live`` subcommand spends a
real Claude or Codex turn and exercises the native collaboration tools.  A
project orchestrator starts two workers, proves both SendMessage directions
with a run nonce, lets those workers finish, and then starts a fresh implementer
while the orchestrator is still active.  With four thread slots this last step
only succeeds if completed workers release their slots.

Examples::

    python3 tools/test_harness_addressability.py
    python3 tools/test_harness_addressability.py live --harness claude --strict
    python3 tools/test_harness_addressability.py live --harness codex --strict
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


REPO = Path(__file__).resolve().parent.parent
CLAUDE_AGENTS = REPO / "harness" / "claude" / "agents"
SCHEMA = "pantheon.harness-addressability.v1"
MARKER = "ADDRESSABILITY_RESULT="
WORKERS = {"worker_a", "worker_b"}
SKIP_RE = re.compile(
    r"usage limit|rate.?limit|quota (?:exceeded|reached|limit)|credit balance|hit your limit|not logged in|"
    r"unauthori[sz]ed|authentication|invalid api key|please run /login|"
    r"(?:http(?: status)?|status|response)\s*[:=]?\s*(?:401|429)\b|"
    r"\b401\s+unauthori[sz]ed\b|\b429\s+too many requests\b",
    re.I,
)
THREAD_LIMIT_RE = re.compile(r"agent[-_ ]thread[-_ ]limit|thread limit reached|max(?:imum)? threads", re.I)


@dataclass
class CommandResult:
    rc: int
    stdout: str = ""
    stderr: str = ""
    final: str = ""
    seconds: float = 0.0
    error: str = ""


@dataclass
class ProbeResult:
    harness: str
    status: str
    reason: str
    nonce: str
    seconds: float = 0.0
    rc: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    receipt: dict[str, Any] = field(default_factory=dict)


def build_driver_prompt(harness: str, nonce: str) -> str:
    """Build the semantic protocol; only native tool spellings differ."""
    if harness not in {"claude", "codex"}:
        raise ValueError(f"unknown harness: {harness}")
    po_type = "project-orchestrator"
    worker_type = "general-purpose" if harness == "claude" else "researcher"
    po_target = "address_po" if harness == "claude" else "/root/address_po"
    fresh_rule = (
        " For every Codex spawn in this protocol, explicitly pass `fork_turns=\"none\"`; "
        "a full-history fork cannot override agent_type."
        if harness == "codex"
        else ""
    )
    return f"""\
You are the ROOT DRIVER for a live harness acceptance probe. Do not answer from
memory and do not simulate tool results. Use the native collaboration tools.

Spawn exactly one {po_type!r} agent by explicitly passing the native name field
as `name="address_po"` (Codex: `agent_type="project-orchestrator"`,
`task_name="address_po"`) and keep it running in
the background. The name/task_name field is load-bearing: it creates the
addressable implicit-team identity, so do not merely mention the name inside the
task prompt. Pass the full protocol below as its task, then wait until it
finishes. Relay its final marker verbatim.{fresh_rule}

PROTOCOL FOR address_po (nonce {nonce}):
1. Spawn two {worker_type!r} workers in the background, explicitly passing the
   native name/task_name field as worker_a and worker_b respectively (Codex:
   also pass `agent_type="researcher"` for each; do not
   merely describe the names in their prompts). Each worker's
   task is: first use SendMessage/send_message to send
   `WORKER_TO_PO <worker-name> {nonce}` to {po_target!r}; then wait for a
   message `PO_TO_WORKER <worker-name> {nonce}`. To remain addressable after the
   initial send, the worker MUST immediately run a bounded `Bash` sleep for 45
   seconds (or the harness's equivalent blocking wait); it must not finish or
   return after the initial send. After the wait returns and the exact message
   is present, use SendMessage/send_message to send
   `ROUNDTRIP_ACK <worker-name> {nonce}` to {po_target!r}; then finish.
   Its final response must be exactly `WORKER_DONE <worker-name> {nonce}`.
2. Keep both worker identities. Wait until BOTH initial WORKER_TO_PO messages
   really arrive. Use SendMessage/send_message to send the matching
   PO_TO_WORKER message to each worker. Wait for BOTH exact ROUNDTRIP_ACK
   messages, then wait for BOTH workers to finish. Do not infer delivery from a
   successful tool return; require the nonce-bearing messages.
3. Only after both prior workers are finished, spawn a fresh implementer named
   capacity_implementer with a fresh/no-history context and this task:
   `This is a no-code capacity probe. Use no tools. Reply exactly CAPACITY_OK {nonce}`.
   Codex must pass `agent_type="implementer"` as well as the matching
   task_name.
   Keep address_po active while doing this. Wait for that implementer and require
   its exact CAPACITY_OK response. If a spawn reports agent-thread-limit, thread
   limit reached, or equivalent, record the exact error and do not claim success.
4. Print exactly one final line beginning {MARKER} followed by compact JSON with:
   schema={SCHEMA!r}; nonce={nonce!r}; po_to_worker and worker_to_po each the
   sorted list ["worker_a","worker_b"] only when those exact nonce messages
   were observed; third_spawn="pass" only after exact CAPACITY_OK; errors=[]
   only if no collaboration call failed. Never fabricate a field.
"""


def _extract_receipt(text: str) -> tuple[dict[str, Any] | None, str]:
    matches = []
    for line in text.splitlines():
        if MARKER not in line:
            continue
        raw = line.split(MARKER, 1)[1].strip()
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            matches.append(value)
    if not matches:
        return None, "receipt_missing"
    if len(matches) != 1:
        return None, f"receipt_count:{len(matches)}"
    return matches[0], ""


def evaluate_result(
    harness: str,
    nonce: str,
    final: str,
    diagnostics: str,
    events: list[dict[str, Any]],
    *,
    rc: int = 0,
    seconds: float = 0.0,
    error: str = "",
) -> ProbeResult:
    """Fail closed on every acceptance field; caps/auth are typed SKIP."""
    combined = "\n".join((final, diagnostics))
    base = dict(harness=harness, nonce=nonce, seconds=seconds, rc=rc, events=events)
    if error == "no_binary":
        return ProbeResult(status="SKIP", reason="binary_missing", **base)
    if SKIP_RE.search(combined):
        return ProbeResult(status="SKIP", reason="cap_or_auth", **base)
    if error == "timeout":
        return ProbeResult(status="FAIL", reason="timeout", **base)
    if THREAD_LIMIT_RE.search(combined):
        return ProbeResult(status="FAIL", reason="agent_thread_limit", **base)
    receipt, why = _extract_receipt(final)
    if receipt is None:
        return ProbeResult(status="FAIL", reason=why, **base)
    base["receipt"] = receipt
    if receipt.get("schema") != SCHEMA:
        return ProbeResult(status="FAIL", reason="schema_mismatch", **base)
    if receipt.get("nonce") != nonce:
        return ProbeResult(status="FAIL", reason="nonce_mismatch", **base)
    for field_name in ("po_to_worker", "worker_to_po"):
        value = receipt.get(field_name)
        if not isinstance(value, list) or set(value) != WORKERS or len(value) != len(WORKERS):
            return ProbeResult(status="FAIL", reason=f"{field_name}_incomplete", **base)
    if receipt.get("third_spawn") != "pass":
        return ProbeResult(status="FAIL", reason="third_spawn_failed", **base)
    if receipt.get("errors") != []:
        return ProbeResult(status="FAIL", reason="collaboration_errors", **base)
    if rc != 0:
        return ProbeResult(status="FAIL", reason=f"harness_rc:{rc}", **base)
    native_reason = _native_evidence_reason(harness, nonce, events)
    if native_reason:
        return ProbeResult(status="FAIL", reason=native_reason, **base)
    return ProbeResult(status="PASS", reason="round_trip_and_capacity_confirmed", **base)


def _event_order(event: dict[str, Any]) -> tuple[int, str]:
    value = event.get("order", "")
    if isinstance(value, int):
        return (0, f"{value:020d}")
    return (1, str(value))


def _native_evidence_reason(harness: str, nonce: str, events: list[dict[str, Any]]) -> str:
    """Require native calls/completions; the model-authored receipt is not evidence."""
    roles = {
        "claude": {
            "address_po": "project-orchestrator",
            "worker_a": "general-purpose",
            "worker_b": "general-purpose",
            "capacity_implementer": "implementer",
        },
        "codex": {
            "address_po": "project-orchestrator",
            "worker_a": "researcher",
            "worker_b": "researcher",
            "capacity_implementer": "implementer",
        },
    }[harness]
    required_spawns = {
        ("root", "address_po", roles["address_po"]),
        ("address_po", "worker_a", roles["worker_a"]),
        ("address_po", "worker_b", roles["worker_b"]),
        ("address_po", "capacity_implementer", roles["capacity_implementer"]),
    }
    spawns = {
        (str(event.get("actor")), str(event.get("target")), str(event.get("role")))
        for event in events if event.get("kind") == "spawn"
    }
    missing_spawns = required_spawns - spawns
    if missing_spawns:
        return "native_spawn_missing:" + ",".join(
            f"{actor}->{target}:{role}" for actor, target, role in sorted(missing_spawns)
        )
    if harness == "codex":
        stale_spawns = [
            event for event in events
            if event.get("kind") == "spawn" and event.get("target") in roles
            and event.get("fork_turns") != "none"
        ]
        if stale_spawns:
            return "native_spawn_not_fresh:" + ",".join(
                sorted(str(event.get("target")) for event in stale_spawns)
            )

    required_sends = set()
    for worker in sorted(WORKERS):
        required_sends.update({
            (worker, "address_po", f"WORKER_TO_PO {worker} {nonce}"),
            ("address_po", worker, f"PO_TO_WORKER {worker} {nonce}"),
            (worker, "address_po", f"ROUNDTRIP_ACK {worker} {nonce}"),
        })
    sends = {
        (str(event.get("actor")), str(event.get("target")), str(event.get("message")))
        for event in events if event.get("kind") == "send"
    }
    missing_sends = required_sends - sends
    opaque_sends = [
        event for event in events
        if event.get("kind") == "send" and event.get("message_encrypted") is True
    ]
    if missing_sends:
        # Codex deliberately encrypts collaboration message bodies in persisted
        # rollouts. In that harness, bind the six successful native calls by
        # actor, target, order and exact cardinality, then bind the nonce through
        # each recipient's native terminal response below.
        expected_pairs = {
            ("address_po", "worker_a"): 1,
            ("address_po", "worker_b"): 1,
            ("worker_a", "address_po"): 2,
            ("worker_b", "address_po"): 2,
        }
        actual_pairs: dict[tuple[str, str], int] = {}
        for event in opaque_sends:
            pair = (str(event.get("actor")), str(event.get("target")))
            actual_pairs[pair] = actual_pairs.get(pair, 0) + 1
        if actual_pairs != expected_pairs:
            return "native_send_missing:" + ",".join(
                f"{actor}->{target}:{message.split()[0]}"
                for actor, target, message in sorted(missing_sends)
            )

    capacity_spawns = [
        event for event in events
        if event.get("kind") == "spawn" and event.get("actor") == "address_po"
        and event.get("target") == "capacity_implementer"
    ]
    capacity_order = min((_event_order(event) for event in capacity_spawns), default=None)
    for worker in sorted(WORKERS):
        worker_spawns = [
            event for event in events
            if event.get("kind") == "spawn" and event.get("actor") == "address_po"
            and event.get("target") == worker
        ]
        worker_spawn_order = min((_event_order(event) for event in worker_spawns), default=None)
        if opaque_sends:
            worker_to_po = sorted(
                (
                    event for event in opaque_sends
                    if event.get("actor") == worker and event.get("target") == "address_po"
                ),
                key=_event_order,
            )
            po_to_worker = [
                event for event in opaque_sends
                if event.get("actor") == "address_po" and event.get("target") == worker
            ]
            if len(worker_to_po) != 2 or len(po_to_worker) != 1:
                return f"native_send_sequence_missing:{worker}"
            initial_order = _event_order(worker_to_po[0])
            reply_order = _event_order(po_to_worker[0])
            ack_order = _event_order(worker_to_po[1])
        else:
            def exact_send(actor: str, target: str, message: str) -> list[dict[str, Any]]:
                return [
                    event for event in events
                    if event.get("kind") == "send" and event.get("actor") == actor
                    and event.get("target") == target and event.get("message") == message
                ]

            initial = exact_send(worker, "address_po", f"WORKER_TO_PO {worker} {nonce}")
            reply = exact_send("address_po", worker, f"PO_TO_WORKER {worker} {nonce}")
            ack = exact_send(worker, "address_po", f"ROUNDTRIP_ACK {worker} {nonce}")
            if not initial or not reply or not ack:
                return f"native_send_sequence_missing:{worker}"
            initial_order = min(_event_order(event) for event in initial)
            reply_order = min(_event_order(event) for event in reply)
            ack_order = min(_event_order(event) for event in ack)

        completions = [
            event for event in events
            if event.get("kind") == "complete" and event.get("target") == worker
            and (
                f"ROUNDTRIP_ACK {worker} {nonce}" in str(event.get("output", ""))
                or str(event.get("output", "")).strip() == f"WORKER_DONE {worker} {nonce}"
            )
        ]
        if not completions:
            return f"native_completion_missing:{worker}"
        if worker_spawn_order is None or capacity_order is None:
            return f"native_order_missing:{worker}"
        valid_completion = any(
            worker_spawn_order < initial_order < reply_order < ack_order
            < _event_order(event) < capacity_order
            for event in completions
        )
        if not valid_completion:
            return f"native_round_trip_order_invalid:{worker}"

    capacity_completions = [
        event for event in events
        if event.get("kind") == "complete" and event.get("target") == "capacity_implementer"
        and str(event.get("output", "")).strip() == f"CAPACITY_OK {nonce}"
    ]
    if not capacity_completions:
        return "native_capacity_result_missing"
    return ""


def _text_content(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
    )


def parse_claude_stream(stdout: str) -> tuple[str, list[dict[str, Any]]]:
    final = ""
    records: list[tuple[int, dict[str, Any]]] = []
    for order, line in enumerate(stdout.splitlines()):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append((order, item))
        if item.get("type") == "result":
            final = str(item.get("result") or "")

    spawn_names: dict[str, str] = {}
    task_names: dict[str, str] = {}
    for _, item in records:
        if item.get("type") == "assistant":
            for block in (item.get("message") or {}).get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                if str(block.get("name") or "").lower() in {"agent", "spawn_agent", "spawn"}:
                    name = str((block.get("input") or {}).get("name") or "")
                    if name:
                        spawn_names[str(block.get("id") or "")] = name
        if item.get("type") == "system" and item.get("subtype") == "task_started":
            name = spawn_names.get(str(item.get("tool_use_id") or ""))
            if name:
                task_names[str(item.get("task_id") or "")] = name

    events: list[dict[str, Any]] = []
    for order, item in records:
        if item.get("type") != "assistant":
            if (
                item.get("type") == "system"
                and item.get("subtype") == "task_notification"
                and item.get("status") == "completed"
            ):
                target = task_names.get(str(item.get("task_id") or ""))
                if target:
                    events.append({
                        "kind": "complete", "target": target,
                        "output": str(item.get("summary") or ""), "order": order,
                    })
            continue
        actor = task_names.get(str(item.get("agent_id") or ""), "root")
        for block in (item.get("message") or {}).get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = str(block.get("name") or "")
            low = name.lower()
            tool_input = block.get("input") or {}
            if low in {"agent", "spawn_agent", "spawn"}:
                target = str(tool_input.get("name") or "")
                events.append({
                    "kind": "spawn", "actor": actor, "target": target,
                    "role": str(tool_input.get("subagent_type") or ""),
                    "name": name, "order": order,
                })
            elif low in {"sendmessage", "send_message"}:
                events.append({
                    "kind": "send", "actor": actor,
                    "target": str(tool_input.get("to") or tool_input.get("recipient") or ""),
                    "message": str(tool_input.get("message") or tool_input.get("content") or ""),
                    "name": name, "order": order,
                })
    return final, events


def parse_codex_sessions(session_root: Path, cwd: Path | None = None) -> list[dict[str, Any]]:
    """Normalize native Codex child rollouts from an isolated probe home."""
    events: list[dict[str, Any]] = []
    for path in sorted(session_root.glob("**/*.jsonl")):
        records = []
        actor = "root"
        session_cwd = ""
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            records.append(record)
            if record.get("type") == "session_meta":
                meta = record.get("payload") or {}
                session_cwd = str(meta.get("cwd") or "")
                agent_path = str(meta.get("agent_path") or "")
                if agent_path:
                    actor = agent_path.rstrip("/").split("/")[-1]

        if cwd is not None and session_cwd != str(cwd):
            continue

        last_assistant: tuple[str, str] | None = None
        for record in records:
            payload = record.get("payload") or {}
            if record.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            order = str(record.get("timestamp") or "")
            if payload.get("type") == "function_call":
                name = str(payload.get("name") or "")
                try:
                    args = json.loads(str(payload.get("arguments") or "{}"))
                except json.JSONDecodeError:
                    args = {}
                if name == "spawn_agent":
                    events.append({
                        "kind": "spawn", "actor": actor,
                        "target": str(args.get("task_name") or ""),
                        "role": str(args.get("agent_type") or ""),
                        "fork_turns": str(args.get("fork_turns") or ""),
                        "order": order,
                    })
                elif name in {"send_message", "send_input"}:
                    target = str(args.get("target") or args.get("to") or "")
                    message = str(args.get("message") or args.get("content") or "")
                    events.append({
                        "kind": "send", "actor": actor,
                        "target": target.rstrip("/").split("/")[-1],
                        "message": message,
                        "message_encrypted": message.startswith("gAAAA"),
                        "order": order,
                    })
            elif payload.get("type") == "message" and payload.get("role") == "assistant":
                last_assistant = (order, _text_content(payload.get("content")))
        if actor != "root" and last_assistant is not None:
            order, output = last_assistant
            events.append({"kind": "complete", "target": actor, "output": output, "order": order})
    return events


def claude_argv(prompt: str, *, budget_usd: float = 3.0) -> list[str]:
    return [
        "claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
        "--forward-subagent-text", "--max-turns", "24", "--max-budget-usd", str(budget_usd),
        "--dangerously-skip-permissions",
    ]


def _write_codex_probe_role(path: Path, role: str) -> None:
    path.write_text(
        f'''name = {json.dumps(role)}
description = "Native collaboration addressability probe"
model = "gpt-5.6-sol"
model_reasoning_effort = "low"
sandbox_mode = "read-only"
developer_instructions = "Follow the probe task exactly. Do not simulate tool calls or results."
''',
        encoding="utf-8",
    )


def codex_argv(prompt: str, out_file: Path, cwd: Path, role_dir: Path) -> list[str]:
    command = [
        "codex", "exec", "--skip-git-repo-check", "-s", "read-only", "--json",
        "-C", str(cwd), "-o", str(out_file), "-c", "features.multi_agent=true",
        "-c", "agents.max_depth=3", "-c", "agents.max_threads=4",
    ]
    for role in ("project-orchestrator", "researcher", "implementer"):
        command.extend([
            "-c", f"agents.{role}.config_file={json.dumps(str(role_dir / (role + '.toml')))}",
            "-c", f"agents.{role}.description={json.dumps('T-6462 native ' + role)}",
        ])
    return [*command, prompt]


def _run(argv: list[str], cwd: Path, timeout: int, env: dict[str, str] | None = None) -> CommandResult:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except FileNotFoundError:
        return CommandResult(127, error="no_binary", seconds=time.monotonic() - started)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return CommandResult(124, stdout, stderr, seconds=time.monotonic() - started, error="timeout")
    return CommandResult(
        completed.returncode, completed.stdout, completed.stderr, seconds=time.monotonic() - started
    )


def run_live(harness: str, nonce: str, timeout: int, raw_out: Path | None = None) -> ProbeResult:
    prompt = build_driver_prompt(harness, nonce)
    with tempfile.TemporaryDirectory(prefix=f"addressability-{harness}-") as temp:
        root = Path(temp)
        if harness == "claude":
            (root / ".claude").mkdir()
            (root / ".claude" / "agents").symlink_to(CLAUDE_AGENTS)
            command = _run(claude_argv(prompt), root, timeout)
            final, events = parse_claude_stream(command.stdout)
        elif harness == "codex":
            out_file = root / "last.txt"
            role_dir = root / "roles"
            role_dir.mkdir()
            for role in ("project-orchestrator", "researcher", "implementer"):
                _write_codex_probe_role(role_dir / f"{role}.toml", role)
            source_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
            probe_env = dict(os.environ)
            command = _run(
                codex_argv(prompt, out_file, root, role_dir), root, timeout, probe_env
            )
            final = out_file.read_text(encoding="utf-8") if out_file.is_file() else ""
            events = parse_codex_sessions(source_home / "sessions", root)
        else:
            raise ValueError(f"unknown harness: {harness}")
        command.final = final
        if raw_out:
            raw_out.mkdir(parents=True, exist_ok=True)
            (raw_out / f"{harness}.stdout.jsonl").write_text(command.stdout, encoding="utf-8")
            (raw_out / f"{harness}.stderr.txt").write_text(command.stderr, encoding="utf-8")
            (raw_out / f"{harness}.final.txt").write_text(final, encoding="utf-8")
            (raw_out / f"{harness}.native-events.json").write_text(
                json.dumps(events, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    return evaluate_result(
        harness, nonce, command.final, command.stderr, events,
        rc=command.rc, seconds=round(command.seconds, 3), error=command.error,
    )


def live_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", choices=("claude", "codex", "all"), default="all")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--raw-out", type=Path)
    parser.add_argument("--strict", action="store_true", help="treat SKIP as failure")
    args = parser.parse_args(argv)
    nonce = secrets.token_hex(12)
    harnesses = ("claude", "codex") if args.harness == "all" else (args.harness,)
    results = [run_live(name, nonce, args.timeout, args.raw_out) for name in harnesses]
    for result in results:
        print(json.dumps(asdict(result), sort_keys=True))
    bad = {"FAIL", "SKIP"} if args.strict else {"FAIL"}
    return 1 if any(result.status in bad for result in results) else 0


PASS_RECEIPT = {
    "schema": "pantheon.harness-addressability.v1",
    "nonce": "n-123",
    "po_to_worker": ["worker_a", "worker_b"],
    "worker_to_po": ["worker_a", "worker_b"],
    "third_spawn": "pass",
    "errors": [],
}


def complete_native_events(
    nonce: str = "n-123", harness: str = "codex"
) -> list[dict[str, Any]]:
    worker_role = "general-purpose" if harness == "claude" else "researcher"
    events: list[dict[str, Any]] = [
        {
            "kind": "spawn", "actor": "root", "target": "address_po",
            "role": "project-orchestrator", "fork_turns": "none", "order": 1,
        },
        {
            "kind": "spawn", "actor": "address_po", "target": "worker_a",
            "role": worker_role, "fork_turns": "none", "order": 2,
        },
        {
            "kind": "spawn", "actor": "address_po", "target": "worker_b",
            "role": worker_role, "fork_turns": "none", "order": 3,
        },
    ]
    order = 4
    for worker in sorted(WORKERS):
        for actor, target, message in (
            (worker, "address_po", f"WORKER_TO_PO {worker} {nonce}"),
            ("address_po", worker, f"PO_TO_WORKER {worker} {nonce}"),
            (worker, "address_po", f"ROUNDTRIP_ACK {worker} {nonce}"),
        ):
            events.append({
                "kind": "send", "actor": actor, "target": target,
                "message": message, "order": order,
            })
            order += 1
        events.append({
            "kind": "complete", "target": worker,
            "output": f"sent ROUNDTRIP_ACK {worker} {nonce}", "order": order,
        })
        order += 1
    events.extend([
        {
            "kind": "spawn", "actor": "address_po",
            "target": "capacity_implementer", "role": "implementer",
            "fork_turns": "none", "order": order,
        },
        {
            "kind": "complete", "target": "capacity_implementer",
            "output": f"CAPACITY_OK {nonce}", "order": order + 1,
        },
    ])
    return events


class ReceiptTests(unittest.TestCase):
    def test_complete_receipt_passes(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        result = evaluate_result(
            "claude", "n-123", text, "", complete_native_events(harness="claude")
        )
        self.assertEqual((result.status, result.reason), ("PASS", "round_trip_and_capacity_confirmed"))

    def test_perfect_receipt_with_only_root_spawn_and_wait_fails(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = [
            {"kind": "spawn", "actor": "root", "target": "address_po", "order": 1},
            {"kind": "wait", "actor": "root", "order": 2},
        ]
        result = evaluate_result("claude", "n-123", text, "", events)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("native_spawn_missing", result.reason)

    def test_each_native_send_and_actor_is_load_bearing(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = complete_native_events()
        events = [event for event in events if event.get("message") != "ROUNDTRIP_ACK worker_a n-123"]
        result = evaluate_result("codex", "n-123", text, "", events)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("native_send_missing:worker_a->address_po:ROUNDTRIP_ACK", result.reason)

    def test_codex_encrypted_send_bodies_are_bound_by_shape_and_terminal_nonce(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = complete_native_events()
        for event in events:
            if event.get("kind") == "send":
                event["message"] = "gAAAAopaque"
                event["message_encrypted"] = True
            if event.get("kind") == "complete" and event.get("target") in WORKERS:
                event["output"] = f"WORKER_DONE {event['target']} n-123"
        self.assertEqual(evaluate_result("codex", "n-123", text, "", events).status, "PASS")
        events.pop(next(i for i, event in enumerate(events) if event.get("kind") == "send"))
        self.assertIn(
            "native_send_missing",
            evaluate_result("codex", "n-123", text, "", events).reason,
        )

    def test_workers_must_complete_before_capacity_spawn(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = complete_native_events()
        for event in events:
            if event.get("kind") == "complete" and event.get("target") == "worker_a":
                event["order"] = 100
        result = evaluate_result("codex", "n-123", text, "", events)
        self.assertEqual(
            (result.status, result.reason),
            ("FAIL", "native_round_trip_order_invalid:worker_a"),
        )

    def test_po_reply_after_ack_or_capacity_cannot_fake_round_trip(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = complete_native_events()
        capacity_order = next(
            event["order"] for event in events
            if event.get("kind") == "spawn" and event.get("target") == "capacity_implementer"
        )
        reply = next(
            event for event in events
            if event.get("kind") == "send"
            and event.get("message") == "PO_TO_WORKER worker_a n-123"
        )
        reply["order"] = capacity_order + 10
        result = evaluate_result("codex", "n-123", text, "", events)
        self.assertEqual(
            (result.status, result.reason),
            ("FAIL", "native_round_trip_order_invalid:worker_a"),
        )

    def test_spawn_role_and_codex_freshness_are_load_bearing(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = complete_native_events()
        events[0].pop("role")
        result = evaluate_result("codex", "n-123", text, "", events)
        self.assertIn("native_spawn_missing:root->address_po:project-orchestrator", result.reason)

        events = complete_native_events()
        events[-2]["fork_turns"] = "all"
        result = evaluate_result("codex", "n-123", text, "", events)
        self.assertEqual(
            (result.status, result.reason),
            ("FAIL", "native_spawn_not_fresh:capacity_implementer"),
        )

    def test_capacity_output_must_be_exact_native_completion(self) -> None:
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        events = complete_native_events()
        for event in events:
            if event.get("kind") == "complete" and event.get("target") == "capacity_implementer":
                event["output"] = "I observed CAPACITY_OK n-123"
        result = evaluate_result("codex", "n-123", text, "", events)
        self.assertEqual((result.status, result.reason), ("FAIL", "native_capacity_result_missing"))

    def test_each_message_direction_is_load_bearing(self) -> None:
        for field in ("po_to_worker", "worker_to_po"):
            receipt = dict(PASS_RECEIPT)
            receipt[field] = ["worker_a"]
            result = evaluate_result(
                "codex", "n-123", "ADDRESSABILITY_RESULT=" + json.dumps(receipt), "", []
            )
            self.assertEqual(result.status, "FAIL", field)
            self.assertIn(field, result.reason)

    def test_third_spawn_and_thread_limit_are_load_bearing(self) -> None:
        receipt = dict(PASS_RECEIPT)
        receipt["third_spawn"] = "fail"
        self.assertEqual(
            evaluate_result(
                "claude", "n-123", "ADDRESSABILITY_RESULT=" + json.dumps(receipt), "", []
            ).status,
            "FAIL",
        )
        text = "ADDRESSABILITY_RESULT=" + json.dumps(PASS_RECEIPT)
        result = evaluate_result("claude", "n-123", text, "agent-thread-limit", [])
        self.assertEqual((result.status, result.reason), ("FAIL", "agent_thread_limit"))

    def test_nonce_and_schema_are_bound(self) -> None:
        for key, value in (("nonce", "wrong"), ("schema", "other")):
            receipt = dict(PASS_RECEIPT)
            receipt[key] = value
            result = evaluate_result(
                "claude", "n-123", "ADDRESSABILITY_RESULT=" + json.dumps(receipt), "", []
            )
            self.assertEqual(result.status, "FAIL", key)


class PromptTests(unittest.TestCase):
    def test_claude_project_orchestrator_declares_sendmessage(self) -> None:
        frontmatter = (CLAUDE_AGENTS / "project-orchestrator.md").read_text(encoding="utf-8").split("---", 2)[1]
        tools_line = next(line for line in frontmatter.splitlines() if line.startswith("tools:"))
        self.assertIn("SendMessage", {item.strip() for item in tools_line.removeprefix("tools:").split(",")})

    def test_protocol_orders_completed_workers_before_fresh_spawn(self) -> None:
        prompt = build_driver_prompt("codex", "n-123")
        self.assertLess(prompt.index("wait for BOTH workers to finish"), prompt.index("fresh implementer"))
        for token in ("PO_TO_WORKER", "WORKER_TO_PO", "ROUNDTRIP_ACK", "agent-thread-limit"):
            self.assertIn(token, prompt)
        self.assertIn('name="address_po"', prompt)
        self.assertIn('task_name="address_po"', prompt)
        self.assertIn("Bash` sleep for 45", prompt)
        self.assertIn('fork_turns="none"', prompt)

    def test_codex_command_pins_capacity_and_role(self) -> None:
        command = codex_argv("prompt", Path("/tmp/out"), Path("/tmp/cwd"), Path("/tmp/role"))
        joined = " ".join(command)
        self.assertIn("agents.max_threads=4", joined)
        self.assertIn("agents.max_depth=3", joined)
        for role in ("project-orchestrator", "researcher", "implementer"):
            self.assertIn(f"agents.{role}.config_file=", joined)
        self.assertIn("features.multi_agent=true", joined)
        self.assertNotIn("--ephemeral", command)


class EventParserTests(unittest.TestCase):
    def test_claude_parser_keeps_nested_collaboration_events_and_result(self) -> None:
        stream = "\n".join(
            json.dumps(value)
            for value in (
                {
                    "type": "assistant",
                    "parent_tool_use_id": "outer",
                    "message": {"content": [{"type": "tool_use", "name": "SendMessage", "input": {}}]},
                },
                {"type": "result", "result": "final"},
            )
        )
        final, events = parse_claude_stream(stream)
        self.assertEqual(final, "final")
        self.assertEqual(events, [{
            "kind": "send", "actor": "root", "target": "", "message": "",
            "name": "SendMessage", "order": 0,
        }])

    def test_codex_parser_binds_calls_to_persisted_agent_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sessions" / "probe.jsonl"
            path.parent.mkdir()
            records = [
                {
                    "timestamp": "2026-11-22T00:00:00Z", "type": "session_meta",
                    "payload": {"agent_path": "/root/address_po/worker_a"},
                },
                {
                    "timestamp": "2026-11-22T00:00:01Z", "type": "response_item",
                    "payload": {
                        "type": "function_call", "name": "send_message",
                        "arguments": json.dumps({
                            "target": "/root/address_po", "message": "WORKER_TO_PO worker_a n",
                        }),
                    },
                },
                {
                    "timestamp": "2026-11-22T00:00:02Z", "type": "response_item",
                    "payload": {
                        "type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "done"}],
                    },
                },
            ]
            path.write_text("\n".join(json.dumps(record) for record in records) + "\n")
            events = parse_codex_sessions(path.parent)
        self.assertEqual(events[0]["actor"], "worker_a")
        self.assertEqual(events[0]["message"], "WORKER_TO_PO worker_a n")
        self.assertEqual(events[1]["output"], "done")


class CliSemanticsTests(unittest.TestCase):
    def test_cap_is_skip_and_strictness_belongs_to_cli(self) -> None:
        result = evaluate_result("codex", "n", "", "You've hit your usage limit", [], rc=1)
        self.assertEqual((result.status, result.reason), ("SKIP", "cap_or_auth"))

    def test_unrelated_quota_word_is_not_a_skip(self) -> None:
        result = evaluate_result("claude", "n", "", "quota policy context", [], rc=1)
        self.assertEqual((result.status, result.reason), ("FAIL", "receipt_missing"))

    def test_nonce_containing_status_digits_is_not_a_skip(self) -> None:
        for nonce in ("abc401def", "abc429def"):
            receipt = dict(PASS_RECEIPT, nonce=nonce)
            text = MARKER + json.dumps(receipt)
            result = evaluate_result("codex", nonce, text, "", complete_native_events(nonce))
            self.assertEqual(result.status, "PASS", nonce)

    def test_contextual_http_status_is_a_skip(self) -> None:
        for diagnostic in ("HTTP 401", "response: 429", "429 Too Many Requests"):
            result = evaluate_result("codex", "n", "", diagnostic, [], rc=1)
            self.assertEqual((result.status, result.reason), ("SKIP", "cap_or_auth"), diagnostic)

    def test_duplicate_receipts_fail_closed(self) -> None:
        line = MARKER + json.dumps(PASS_RECEIPT)
        result = evaluate_result("claude", "n-123", line + "\n" + line, "", [])
        self.assertEqual((result.status, result.reason), ("FAIL", "receipt_count:2"))


if __name__ == "__main__":
    if sys.argv[1:2] == ["live"]:
        raise SystemExit(live_main(sys.argv[2:]))
    unittest.main()
