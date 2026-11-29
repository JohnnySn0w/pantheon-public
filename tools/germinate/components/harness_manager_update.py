"""Pure planner/handler helpers for the dark harness-manager update leg (T-6568)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

import yaml

from tools.harness_adapter.diagnostics import resolve_launch_config
from tools.harness_launch_spec import (
    LaunchSpecError,
    canonical_launch_spec,
    launch_spec_digest,
    validate_launch_spec,
)
from tools.persona_installer import (
    ACTIVATION_OPERATION_KINDS,
    REPO_ROOT,
    Manifest,
    ManifestError,
    PersonaInstaller,
)
from tools.seat_launch_config import _TOKEN


HANDLER = "harness-manager-seat"
RUN_STATE_HANDLER = "harness-manager-run-state"
GATE = "launch-update"
KIND = "harness.runtime-relaunch"
PHASE_PREPARING = "preparing"
PHASE_COMMITTED = "committed"
PHASE_NEEDS_REPAIR = "needs-repair"
_FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
_CHECKPOINT_KEYS = frozenset(
    {
        "transition_id",
        "kind",
        "source_runtime",
        "outgoing",
        "incoming",
        "phase",
        "escalation_count",
    }
)
_LEGACY_TERMINAL_KEYS = frozenset(
    {"transition_id", "outgoing", "incoming", "phase"}
)


class UpdatePlanRefused(ValueError):
    """The launch update cannot be planned from the supplied observation."""


def validate_launch_tokens(spec: dict[str, str | None]) -> None:
    """Validate the model/effort values spliced into launch argv."""

    for key in ("model", "effort"):
        value = spec.get(key)
        if value is not None and (
            not isinstance(value, str) or _TOKEN.fullmatch(value) is None
        ):
            raise UpdatePlanRefused(
                f"resolved launch {key}={value!r} is not a plain CLI token"
            )


def effective_runtime(seat: dict[str, Any], *, digest: str, source_runtime: str) -> tuple[bool, str]:
    """Return whether the simulated/live observation proves the update effective."""

    runtime = seat.get("runtime")
    if not isinstance(runtime, dict):
        return False, "runtime-record-missing"
    if runtime.get("launch_spec_digest") != digest:
        return False, "wrong-digest"
    if runtime.get("selected") != source_runtime:
        return False, "source-runtime-changed"
    readiness = seat.get("readiness")
    if not isinstance(readiness, dict) or readiness.get(source_runtime) is not True:
        return False, "not-ready"
    return True, "effective"


def _manifest_document() -> tuple[Manifest, dict[str, Any], str]:
    path = REPO_ROOT / "instance.yaml"
    try:
        raw = path.read_bytes()
        document = yaml.safe_load(raw.decode("utf-8"))
        manifest = Manifest.from_bytes(path, raw, strict_flip_keys=False)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ManifestError) as exc:
        raise UpdatePlanRefused(f"instance.yaml refused: {exc}") from None
    if not isinstance(document, dict):
        raise UpdatePlanRefused("instance.yaml is not a mapping")
    return manifest, document, hashlib.sha256(raw).hexdigest()


def _target_launch(
    account: str,
    source_runtime: str,
    revision: str,
    persona_for_account: Callable[..., str],
) -> dict[str, Any]:
    manifest, document, manifest_sha = _manifest_document()
    try:
        persona = persona_for_account(manifest, account)
        binding = manifest.binding(persona)
        source_harness, separator, _profile = source_runtime.partition("/")
        if not separator:
            raise ValueError("selected runtime is not <harness>/<profile>")
        mailbox = manifest.installer.get("mailbox")
        hub_value = mailbox.get("hub") if isinstance(mailbox, dict) else None
        if not isinstance(hub_value, str) or not Path(hub_value).is_absolute():
            raise ValueError("persona_installer.mailbox.hub is not absolute")
        hub = Path(hub_value)
        launch = resolve_launch_config(
            document,
            role=binding.role,
            account_home=Path("/home") / account,
            selected_harness=source_harness,
            bound_persona=persona,
            bound_mailbox=hub / persona,
            mailbox_hub=hub,
        )
        spec = canonical_launch_spec(launch)
        validate_launch_tokens(spec)
        installer_plan = PersonaInstaller(repo_root=REPO_ROOT).plan(
            manifest,
            persona,
            harness_override=source_harness,
            source_revision=revision,
        )
    except UpdatePlanRefused:
        raise
    except (KeyError, ValueError, ManifestError, LaunchSpecError) as exc:
        raise UpdatePlanRefused(f"{account}: target launch refused: {exc}") from None
    return {
        "manifest": manifest,
        "manifest_sha256": manifest_sha,
        "persona": persona,
        "spec": spec,
        "digest": launch_spec_digest(spec),
        "installer_plan": installer_plan,
    }


def _live_runtime(seat: dict[str, Any]) -> tuple[str, dict[str, str | None], str]:
    runtime = seat.get("runtime")
    if not isinstance(runtime, dict):
        raise UpdatePlanRefused("runtime.json observation is missing")
    selected = runtime.get("selected")
    if not isinstance(selected, str) or "/" not in selected:
        raise UpdatePlanRefused("runtime.json selected runtime is not <harness>/<profile>")
    try:
        spec = validate_launch_spec(runtime.get("launch_spec"))
    except LaunchSpecError as exc:
        raise UpdatePlanRefused(f"runtime.json launch_spec refused: {exc}") from None
    recorded = runtime.get("launch_spec_digest")
    computed = launch_spec_digest(spec)
    if not isinstance(recorded, str) or recorded != computed:
        raise UpdatePlanRefused("runtime.json launch_spec_digest does not match launch_spec")
    return selected, spec, recorded


def _checkpoint(value: Any, *, allow_terminal: bool = False) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise UpdatePlanRefused("runtime transition checkpoint is malformed")
    phase = value.get("phase")
    if phase == PHASE_NEEDS_REPAIR:
        required = _CHECKPOINT_KEYS | {"reason"}
    else:
        required = _CHECKPOINT_KEYS
    if set(value) != required:
        raise UpdatePlanRefused("runtime transition checkpoint has the wrong fields")
    if value.get("kind") != "relaunch":
        raise UpdatePlanRefused("runtime transition checkpoint is not a relaunch")
    phases = {PHASE_PREPARING, PHASE_NEEDS_REPAIR}
    if allow_terminal:
        phases.add(PHASE_COMMITTED)
    if phase not in phases or value.get("escalation_count") not in ("0", "1"):
        raise UpdatePlanRefused("runtime transition checkpoint phase/count is invalid")
    return dict(value)


def _terminal_checkpoint(value: Any) -> dict[str, str]:
    """Accept only an exact legacy configure commit or an exact relaunch commit."""

    if (
        isinstance(value, dict)
        and set(value) == _LEGACY_TERMINAL_KEYS
        and all(isinstance(key, str) and isinstance(item, str) for key, item in value.items())
    ):
        if value.get("phase") != PHASE_COMMITTED:
            raise UpdatePlanRefused("legacy runtime transition checkpoint is not committed")
        return dict(value)
    checkpoint = _checkpoint(value, allow_terminal=True)
    if checkpoint is None or checkpoint["phase"] != PHASE_COMMITTED:
        phase = None if checkpoint is None else checkpoint["phase"]
        raise UpdatePlanRefused(
            f"runtime transition phase {phase!r} is not terminal"
        )
    return checkpoint


def _record(account: str, source_runtime: str, outgoing: str, incoming: str) -> dict[str, str]:
    seed = json.dumps(
        {
            "account": account,
            "source_runtime": source_runtime,
            "outgoing": outgoing,
            "incoming": incoming,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "transition_id": "u-" + hashlib.sha256(seed.encode("ascii")).hexdigest()[:16],
        "kind": "relaunch",
        "source_runtime": source_runtime,
        "outgoing": outgoing,
        "incoming": incoming,
        "phase": PHASE_PREPARING,
        "escalation_count": "0",
    }


def _stage(
    *,
    account: str,
    transition: dict[str, str] | None,
    source_runtime: str,
    live_digest: str,
    target: dict[str, Any],
    revision: str,
    op_factory: Callable[..., dict[str, Any]],
    install_ops_factory: Callable[..., list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    plan = target["installer_plan"]
    activation_index = next(
        (
            index
            for index, operation in enumerate(plan.operations)
            if operation.kind in ACTIVATION_OPERATION_KINDS
        ),
        len(plan.operations),
    )
    prefix_plan = dataclasses.replace(plan, operations=plan.operations[:activation_index])
    prefix = []
    for raw in install_ops_factory(prefix_plan, revision):
        op = dict(raw)
        op["execution_scope"] = "staged-cutover"
        prefix.append(op)
    record = _record(account, source_runtime, live_digest, target["digest"])
    precondition = {"phase": "none"} if transition is None else dict(transition)
    provenance = {
        "adapter_of": "tools.persona_installer.PersonaInstaller.plan staged prefix",
        "source_revision_to": revision,
        "source_runtime": source_runtime,
        "outgoing_launch_digest": live_digest,
        "incoming_launch_digest": target["digest"],
    }
    layer = max((int(op["layer"]) for op in prefix), default=-1) + 1
    prefix.append(
        op_factory(
            f"update-stage-{account}",
            "harness.transition-stage",
            f"{account}:transition",
            account,
            precondition,
            record,
            crash_contract="stageable",
            provenance=provenance,
            layer=layer,
            execution_scope="staged-cutover",
        )
    )
    return prefix


def _relaunch(
    account: str,
    checkpoint: dict[str, str],
    spec: dict[str, str | None],
    op_factory: Callable[..., dict[str, Any]],
) -> list[dict[str, Any]]:
    provenance = {
        "adapter_of": "tools.harness._do_restart semantics; simulated only",
        "transition_id": checkpoint["transition_id"],
        "source_runtime": checkpoint["source_runtime"],
        "marker_policy": "write-and-readback-before-kill",
        "launches": "never",
    }
    desired = dict(checkpoint) | {
        "actions": "handoff,marker-write,marker-readback,kill",
        "launch_spec_json": json.dumps(
            spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ),
    }
    return [
        op_factory(
            f"update-relaunch-{account}",
            KIND,
            f"{account}:runtime",
            account,
            {
                "selected": checkpoint["source_runtime"],
                "launch_spec_digest": checkpoint["outgoing"],
                "transition_id": checkpoint["transition_id"],
            },
            desired,
            inverse={
                "forward_fix": checkpoint["incoming"],
                "source_runtime": checkpoint["source_runtime"],
            },
            crash_contract="write-ahead-inverse-durable",
            provenance=provenance,
            gate=GATE,
            layer=0,
            execution_scope="staged-cutover",
        )
    ]


def _commit(
    account: str,
    checkpoint: dict[str, str],
    op_factory: Callable[..., dict[str, Any]],
) -> list[dict[str, Any]]:
    committed = dict(checkpoint)
    committed["phase"] = PHASE_COMMITTED
    return [
        op_factory(
            f"update-commit-{account}",
            "harness.transition-commit",
            f"{account}:transition",
            account,
            dict(checkpoint),
            committed,
            crash_contract="stageable",
            provenance={
                "adapter_of": "runtime.json forward-fix observation after self-relaunch",
                "transition_id": checkpoint["transition_id"],
            },
            layer=0,
            execution_scope="staged-cutover",
        )
    ]


def _needs_repair(
    account: str,
    checkpoint: dict[str, str],
    reason: str,
    op_factory: Callable[..., dict[str, Any]],
) -> list[dict[str, Any]]:
    marked = dict(checkpoint)
    marked.update(
        phase=PHASE_NEEDS_REPAIR,
        escalation_count="1",
        reason=reason,
    )
    return [
        op_factory(
            f"update-needs-repair-{account}",
            "harness.transition-stage",
            f"{account}:transition",
            account,
            dict(checkpoint),
            marked,
            crash_contract="stageable",
            provenance={
                "adapter_of": "runtime.json ineffective relaunch observation",
                "transition_id": checkpoint["transition_id"],
                "escalates_once": "recovery",
            },
            layer=0,
            execution_scope="staged-cutover",
        )
    ]


def plan_update(
    request: dict[str, Any],
    *,
    op_factory: Callable[..., dict[str, Any]],
    install_ops_factory: Callable[..., list[dict[str, Any]]],
    persona_for_account: Callable[..., str],
    require_repair_allowed: Callable[..., None],
) -> list[dict[str, Any]]:
    """Return one state-machine step of the dark launch-update protocol."""

    scope = request.get("scope") or ""
    if not scope.startswith("seat-"):
        raise UpdatePlanRefused("update requires a seat scope")
    account = scope[len("seat-") :]
    frm, to = request.get("source_rev_from"), request.get("source_rev_to")
    if not (
        isinstance(frm, str)
        and _FULL_COMMIT.fullmatch(frm)
        and isinstance(to, str)
        and _FULL_COMMIT.fullmatch(to)
    ):
        raise UpdatePlanRefused(
            "update needs source_rev_from/source_rev_to as full lowercase 40-hex commit ids"
        )
    desired = request.get("desired") or {}
    if "harness" in desired:
        raise UpdatePlanRefused(
            "update must not name desired.harness; selecting a harness is configure (b)"
        )
    trigger = desired.get("update_trigger", "operator")
    if trigger not in ("operator", "scheduled"):
        raise UpdatePlanRefused("update_trigger must be operator or scheduled")
    observations = request.get("observed") or {}
    observed = observations.get(HANDLER)
    if not isinstance(observed, dict) or observed.get("account") != account:
        raise UpdatePlanRefused(
            f"request carries no {HANDLER} observation for seat {account!r}"
        )
    seat = observed.get("seat")
    if not isinstance(seat, dict):
        raise UpdatePlanRefused(f"request carries no {HANDLER} seat observation")
    run_observed = observations.get(RUN_STATE_HANDLER)
    if run_observed is not None:
        if not isinstance(run_observed, dict) or run_observed.get("account") != account:
            run_account = (
                run_observed.get("account")
                if isinstance(run_observed, dict)
                else None
            )
            raise UpdatePlanRefused(
                f"request carries {RUN_STATE_HANDLER} observation for {run_account!r}, not seat {account!r}"
            )
        run_seat = run_observed.get("seat")
        if run_seat is not None and not isinstance(run_seat, dict):
            raise UpdatePlanRefused(
                f"request carries malformed {RUN_STATE_HANDLER} seat observation"
            )
        if isinstance(run_seat, dict) and run_seat.get("run_state") == "paused":
            raise UpdatePlanRefused(
                f"{account}: observed run_state 'paused' vetoes launch update"
            )
    source_runtime, _live_spec, live_digest = _live_runtime(seat)
    target = _target_launch(account, source_runtime, to, persona_for_account)
    if seat.get("target_manifest_sha256") != target["manifest_sha256"]:
        raise UpdatePlanRefused(
            f"{target['persona']}: the seat clone's instance.yaml is not the planner's target revision"
        )
    record = seat.get("seat_state")
    if isinstance(record, dict) and record.get("state") in {
        "deep-sleep",
        "paused",
        "halted",
    }:
        raise UpdatePlanRefused(
            f"{target['persona']}: observed seat state {record.get('state')!r} vetoes activation"
        )
    try:
        require_repair_allowed(request, account, target["persona"])
    except Exception as exc:
        raise UpdatePlanRefused(str(exc)) from None

    transition_value = seat.get("transition")
    phase = transition_value.get("phase") if isinstance(transition_value, dict) else "none"
    if phase == "compensation-failed":
        raise UpdatePlanRefused(
            f"{account}: runtime transition compensation failed; manual recovery required"
        )
    if phase == PHASE_NEEDS_REPAIR:
        checkpoint = _checkpoint(transition_value)
        if trigger == "scheduled":
            return []
        raise UpdatePlanRefused(
            f"{account}: launch update needs repair ({checkpoint['reason']}); manual recovery required"
        )
    if phase in {"preparing", "awaiting-successor-read"}:
        try:
            checkpoint = _checkpoint(transition_value)
        except UpdatePlanRefused:
            raise UpdatePlanRefused(
                f"{account}: a runtime transition is already {phase}"
            ) from None
        if checkpoint["phase"] != PHASE_PREPARING:
            raise UpdatePlanRefused(f"{account}: a runtime transition is already {phase}")
        if checkpoint["source_runtime"] != source_runtime:
            if live_digest == checkpoint["incoming"]:
                return _needs_repair(
                    account, checkpoint, "source-runtime-changed", op_factory
                )
            raise UpdatePlanRefused(
                f"{account}: source runtime drifted from the staged checkpoint"
            )
        if target["digest"] != checkpoint["incoming"]:
            if live_digest not in {checkpoint["outgoing"], checkpoint["incoming"]}:
                raise UpdatePlanRefused(
                    f"{account}: live launch digest drifted from the staged checkpoint"
                )
            ok, detail = effective_runtime(
                seat,
                digest=live_digest,
                source_runtime=checkpoint["source_runtime"],
            )
            if not ok:
                if live_digest == checkpoint["incoming"]:
                    return _needs_repair(account, checkpoint, detail, op_factory)
                raise UpdatePlanRefused(
                    f"{account}: outgoing runtime is not ready for supersession ({detail})"
                )
            return _stage(
                account=account,
                transition=checkpoint,
                source_runtime=source_runtime,
                live_digest=live_digest,
                target=target,
                revision=to,
                op_factory=op_factory,
                install_ops_factory=install_ops_factory,
            )
        if live_digest == checkpoint["incoming"]:
            ok, detail = effective_runtime(
                seat,
                digest=checkpoint["incoming"],
                source_runtime=checkpoint["source_runtime"],
            )
            if not ok:
                return _needs_repair(account, checkpoint, detail, op_factory)
            if trigger == "scheduled":
                return []
            return _commit(account, checkpoint, op_factory)
        if live_digest != checkpoint["outgoing"]:
            raise UpdatePlanRefused(
                f"{account}: live launch digest drifted from the staged checkpoint"
            )
        if trigger == "scheduled":
            return []
        ok, detail = effective_runtime(
            seat, digest=checkpoint["outgoing"], source_runtime=checkpoint["source_runtime"]
        )
        if not ok:
            raise UpdatePlanRefused(
                f"{account}: outgoing runtime is not ready for relaunch ({detail})"
            )
        return _relaunch(account, checkpoint, target["spec"], op_factory)

    terminal = None
    if transition_value is not None:
        terminal = _terminal_checkpoint(transition_value)
    if live_digest == target["digest"]:
        ok, detail = effective_runtime(
            seat, digest=target["digest"], source_runtime=source_runtime
        )
        if not ok:
            raise UpdatePlanRefused(
                f"{account}: current launch digest lacks effectiveness proof ({detail})"
            )
        return []
    ok, detail = effective_runtime(
        seat, digest=live_digest, source_runtime=source_runtime
    )
    if not ok:
        raise UpdatePlanRefused(
            f"{account}: outgoing runtime is not ready for staging ({detail})"
        )
    return _stage(
        account=account,
        transition=terminal,
        source_runtime=source_runtime,
        live_digest=live_digest,
        target=target,
        revision=to,
        op_factory=op_factory,
        install_ops_factory=install_ops_factory,
    )
