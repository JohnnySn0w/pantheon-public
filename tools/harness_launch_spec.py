"""Canonical per-seat launch provenance shared by controller and status."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from tools.harness_adapter.types import HarnessLaunchConfig
from tools.harness_permission_posture import (
    CODEX_FULL_AUTO_APPROVAL_POLICY,
    codex_permission_native_overrides,
)


LAUNCH_SPEC_FIELDS = frozenset(
    {"model", "effort", "channels", "permission_mode", "executable"}
)
LaunchSpec = dict[str, str | None]


class LaunchSpecError(ValueError):
    """A launch config or persisted launch-spec record is not canonical."""


@dataclass(frozen=True)
class LaunchSpecDelta:
    desired: str | None
    live: str | None


@dataclass(frozen=True)
class LaunchSpecComparison:
    status: Literal["current", "drift", "unknown"]
    desired_digest: str | None = None
    live_digest: str | None = None
    differences: Mapping[str, LaunchSpecDelta] = field(default_factory=dict)
    reason: str | None = None


def canonical_launch_spec(launch: HarnessLaunchConfig) -> LaunchSpec:
    """Return the exact five-field effective launch contract."""
    if type(launch) is not HarnessLaunchConfig:
        raise LaunchSpecError(
            "launch must be exactly a resolved HarnessLaunchConfig"
        )
    if not isinstance(launch.native, Mapping):
        raise LaunchSpecError("launch native config must be a mapping")

    effort: Any = None
    channels: Any = None
    permission_mode: Any = None
    if launch.harness == "claude":
        effort = launch.native.get("effort")
        channels = launch.native.get("channels")
        permission_mode = launch.native.get(
            "permission_mode", "bypassPermissions"
        )
    elif launch.harness == "codex":
        # The shared schema calls this field permission_mode, but for Codex it
        # deliberately carries the effective approval_policy. The adapter's
        # unattended default is never; a compiled full-auto posture produces
        # the same value through codex_permission_native_overrides.
        overrides = dict(codex_permission_native_overrides(launch.native))
        raw_overrides = launch.native.get("config_overrides")
        if raw_overrides is not None:
            if not isinstance(raw_overrides, Mapping):
                raise LaunchSpecError(
                    "codex config_overrides must be a mapping"
                )
            overrides.update(raw_overrides)
        effort = overrides.get("model_reasoning_effort")
        permission_mode = overrides.get(
            "approval_policy", CODEX_FULL_AUTO_APPROVAL_POLICY
        )

    return validate_launch_spec(
        {
            "model": launch.model,
            "effort": effort,
            "channels": channels,
            "permission_mode": permission_mode,
            "executable": str(launch.executable),
        }
    )


def validate_launch_spec(value: Any) -> LaunchSpec:
    """Validate and copy an exact canonical launch-spec mapping."""
    if not isinstance(value, Mapping):
        raise LaunchSpecError("launch_spec must be a mapping")
    if any(type(key) is not str for key in value):
        raise LaunchSpecError("launch_spec keys must be strings")
    keys = set(value)
    if keys != LAUNCH_SPEC_FIELDS:
        missing = sorted(LAUNCH_SPEC_FIELDS - keys)
        extra = sorted(keys - LAUNCH_SPEC_FIELDS)
        raise LaunchSpecError(
            f"launch_spec keys mismatch (missing={missing}, extra={extra})"
        )
    result: LaunchSpec = {}
    for key in ("model", "effort", "channels", "permission_mode"):
        item = value[key]
        if item is not None and type(item) is not str:
            raise LaunchSpecError(f"launch_spec.{key} must be string or null")
        result[key] = item
    executable = value["executable"]
    if type(executable) is not str or not executable:
        raise LaunchSpecError(
            "launch_spec.executable must be a non-empty string"
        )
    result["executable"] = executable
    return result


def launch_spec_digest(value: Any) -> str:
    """Return SHA-256 over validated compact, sorted, ASCII JSON."""
    canonical = validate_launch_spec(value)
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def compare_launch_spec_record(
    desired: HarnessLaunchConfig,
    recorded_spec: Any,
    recorded_digest: Any,
) -> LaunchSpecComparison:
    """Compare one desired resolved launch with one persisted record."""
    desired_spec = canonical_launch_spec(desired)
    desired_digest = launch_spec_digest(desired_spec)
    try:
        live_spec = validate_launch_spec(recorded_spec)
    except LaunchSpecError as exc:
        return LaunchSpecComparison(
            status="unknown",
            desired_digest=desired_digest,
            reason=str(exc),
        )
    if (
        type(recorded_digest) is not str
        or len(recorded_digest) != 64
        or any(char not in "0123456789abcdef" for char in recorded_digest)
    ):
        return LaunchSpecComparison(
            status="unknown",
            desired_digest=desired_digest,
            reason="launch_spec_digest must be lowercase SHA-256",
        )
    computed_digest = launch_spec_digest(live_spec)
    if computed_digest != recorded_digest:
        return LaunchSpecComparison(
            status="unknown",
            desired_digest=desired_digest,
            live_digest=recorded_digest,
            reason="launch_spec_digest does not match launch_spec",
        )
    differences = {
        key: LaunchSpecDelta(desired=desired_spec[key], live=live_spec[key])
        for key in sorted(LAUNCH_SPEC_FIELDS)
        if desired_spec[key] != live_spec[key]
    }
    if differences:
        return LaunchSpecComparison(
            status="drift",
            desired_digest=desired_digest,
            live_digest=recorded_digest,
            differences=differences,
        )
    return LaunchSpecComparison(
        status="current",
        desired_digest=desired_digest,
        live_digest=recorded_digest,
    )
