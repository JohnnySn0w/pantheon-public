"""Unit tests for the canonical per-seat harness launch specification."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from tools.harness_adapter.types import HarnessLaunchConfig
from tools.harness_launch_spec import (
    LAUNCH_SPEC_FIELDS,
    canonical_launch_spec,
    compare_launch_spec_record,
    launch_spec_digest,
)


def _launch(
    harness: str,
    *,
    model: str | None = "model-a",
    native: dict | None = None,
) -> HarnessLaunchConfig:
    return HarnessLaunchConfig(
        harness=harness,  # type: ignore[arg-type]
        profile="interactive",
        executable=Path(f"/opt/pantheon/{harness}"),
        model=model,
        mode="interactive",
        meter="subscription",
        quota_source="app-server" if harness == "codex" else "statusline",
        native={} if native is None else native,
        sources=("test",),
    )


def _unchecked_digest(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


class HarnessLaunchSpecTests(unittest.TestCase):
    def test_exact_field_set_and_digest_is_stable(self) -> None:
        spec = canonical_launch_spec(
            _launch(
                "claude",
                native={"effort": "medium", "channels": "plugin:test"},
            )
        )
        self.assertEqual(set(spec), LAUNCH_SPEC_FIELDS)
        reordered = {key: spec[key] for key in reversed(tuple(spec))}
        digest = launch_spec_digest(spec)
        self.assertEqual(digest, launch_spec_digest(reordered))
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_claude_defaults_are_normalized_from_resolved_binding(self) -> None:
        spec = canonical_launch_spec(
            _launch(
                "claude",
                model="claude-opus",
                native={"effort": "medium", "channels": "plugin:telegram"},
            )
        )
        self.assertEqual(
            spec,
            {
                "model": "claude-opus",
                "effort": "medium",
                "channels": "plugin:telegram",
                "permission_mode": "bypassPermissions",
                "executable": "/opt/pantheon/claude",
            },
        )

    def test_codex_effective_effort_and_permission_are_normalized(self) -> None:
        compiled = canonical_launch_spec(
            _launch(
                "codex",
                model="gpt-test",
                native={
                    "permission_posture": "full-auto",
                    "execution_boundary": "unrestricted",
                    "config_overrides": {"model_reasoning_effort": "high"},
                },
            )
        )
        self.assertEqual(compiled["effort"], "high")
        self.assertEqual(compiled["permission_mode"], "never")
        self.assertIsNone(compiled["channels"])

        explicit = canonical_launch_spec(
            _launch(
                "codex",
                native={
                    "config_overrides": {
                        "approval_policy": "on-request",
                        "model_reasoning_effort": "medium",
                    }
                },
            )
        )
        self.assertEqual(explicit["effort"], "medium")
        self.assertEqual(explicit["permission_mode"], "on-request")

        defaulted = canonical_launch_spec(_launch("codex", native={}))
        self.assertIsNone(defaulted["effort"])
        self.assertEqual(defaulted["permission_mode"], "never")

    def test_changed_single_field_reports_field_level_drift(self) -> None:
        desired = _launch(
            "claude",
            native={"effort": "medium", "permission_mode": "bypassPermissions"},
        )
        live = canonical_launch_spec(desired)
        live["effort"] = "high"
        result = compare_launch_spec_record(
            desired, live, launch_spec_digest(live)
        )
        self.assertEqual(result.status, "drift")
        self.assertEqual(set(result.differences), {"effort"})
        self.assertEqual(result.differences["effort"].desired, "medium")
        self.assertEqual(result.differences["effort"].live, "high")

    def test_missing_or_malformed_record_is_unknown(self) -> None:
        desired = _launch("claude")
        malformed = (
            (None, None),
            ({}, ""),
            (["not", "a", "mapping"], "0" * 64),
            (
                {
                    "model": 7,
                    "effort": None,
                    "channels": None,
                    "permission_mode": "bypassPermissions",
                    "executable": "/opt/pantheon/claude",
                },
                "0" * 64,
            ),
            ({1: "non-string-key"}, "0" * 64),
        )
        for spec, digest in malformed:
            with self.subTest(spec=spec, digest=digest):
                self.assertEqual(
                    compare_launch_spec_record(desired, spec, digest).status,
                    "unknown",
                )

    def test_digest_content_mismatch_is_unknown(self) -> None:
        desired = _launch("claude", native={"effort": "medium"})
        live = canonical_launch_spec(desired)
        other = dict(live)
        other["effort"] = "high"
        result = compare_launch_spec_record(
            desired, live, launch_spec_digest(other)
        )
        self.assertEqual(result.status, "unknown")

    def test_digest_valid_extra_or_missing_keys_is_unknown(self) -> None:
        desired = _launch("claude")
        canonical = canonical_launch_spec(desired)
        extra = {**canonical, "profile": "interactive"}
        missing = dict(canonical)
        del missing["channels"]
        for malformed in (extra, missing):
            with self.subTest(keys=sorted(malformed)):
                result = compare_launch_spec_record(
                    desired, malformed, _unchecked_digest(malformed)
                )
                self.assertEqual(result.status, "unknown")


if __name__ == "__main__":
    unittest.main()
