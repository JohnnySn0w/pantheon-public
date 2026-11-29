"""Tests for `tools.persona_controller_health_leg` (T-5137)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from tools import persona_controller_health_leg as leg

REPO = Path(__file__).resolve().parent.parent
LEG_KEYS = {
    "ContractRevision", "Status", "Subcomponents", "Reasons",
    "Revisions", "InvariantListRef", "SecurityDrift",
}
SOURCED = "ORG-099/ticket-persona-registered"


def _binding(role="head-engineering-orchestrator", harness="claude"):
    return SimpleNamespace(
        role=role,
        selected_harness=harness,
        persona="orchestrator",
        account="claude",
    )


def _snap(**kw):
    kw.setdefault("binding", _binding())
    kw.setdefault("role_map", {"orchestrator": "x"})
    kw.setdefault("muted_fn", lambda persona: False)
    return leg.snapshot("orchestrator", **kw)


class ContractTests(unittest.TestCase):
    def test_ref_equals_harness_manager_emitter_ref(self) -> None:
        # ORG-080 D-11(b): the computed ref must equal the yaml-pinned one.
        text = (REPO / "tools/germinate/components/harness-manager.yaml").read_text()
        pinned = re.search(r"invariant_list_ref:\s*(\S+)", text).group(1)
        self.assertEqual(leg.invariant_list_ref(), pinned)

    def test_contract_revision_mirrors_health_contract(self) -> None:
        from tools.host_control import health

        self.assertEqual(leg.CONTRACT_REVISION, health.CONTRACT_REVISION)

    def test_keys_and_types(self) -> None:
        out = _snap()
        self.assertEqual(set(out), LEG_KEYS)
        self.assertIsInstance(out["SecurityDrift"], bool)
        for k in ("Subcomponents", "Reasons", "Revisions"):
            self.assertIsInstance(out[k], dict)
            self.assertTrue(all(isinstance(a, str) and isinstance(b, str) for a, b in out[k].items()))
        self.assertEqual(out["Revisions"]["invariant_list"], out["InvariantListRef"])
        self.assertEqual(out["ContractRevision"], "pantheon-health/v1")


class ProjectionTests(unittest.TestCase):
    def test_status_mapping(self) -> None:
        results = [
            {"id": "a", "status": "pass", "on_fail": "unhealthy", "detail": "ok"},
            {"id": "b", "status": "vacuous", "on_fail": "degraded", "detail": "n/a"},
            {"id": "c", "status": "fail", "on_fail": "degraded", "detail": "bad"},
            {"id": "d", "status": "alarm", "on_fail": "unhealthy", "detail": "no obs"},
        ]
        rolled = {"state": "unhealthy", "reasons": {"c": "bad", "d": "no obs"}, "security_drift": False}
        out = leg.project(results, rolled, "ref@x")
        self.assertEqual(
            out["Subcomponents"],
            {"a": "ready", "b": "not_configured", "c": "degraded", "d": "unhealthy"},
        )
        self.assertEqual(out["Reasons"], {"c": "bad", "d": "no obs"})
        self.assertEqual(out["Status"], "unhealthy")

    def test_dark_state_all_unsourced_reads_unhealthy(self) -> None:
        # Pins the accepted dark state: unsourced HARD axes alarm, rollup => unhealthy.
        out = _snap()
        self.assertEqual(out["Status"], "unhealthy")
        self.assertIn("ORG-099/permissions-allow-populated", out["Reasons"])
        self.assertIn("could not ask", out["Reasons"]["ORG-099/permissions-allow-populated"])

    def test_muted_is_suppressed_but_reasons_kept(self) -> None:
        out = _snap(muted_fn=lambda persona: True)
        self.assertEqual(out["Status"], "suppressed")
        self.assertTrue(out["Reasons"])

    def test_no_binding_is_not_configured(self) -> None:
        with mock.patch.object(leg, "_load_binding", return_value=None):
            out = leg.snapshot("orchestrator", binding=None, role_map={}, muted_fn=lambda p: False)
        self.assertEqual(out["Status"], "not_configured")


class SourcedFactTests(unittest.TestCase):
    def test_registered_persona_passes(self) -> None:
        self.assertEqual(_snap(role_map={"orchestrator": "r"})["Subcomponents"][SOURCED], "ready")
        self.assertNotIn(SOURCED, _snap(role_map={"orchestrator": "r"})["Reasons"])

    def test_unregistered_persona_fails_with_on_fail(self) -> None:
        out = _snap(role_map={"other": "r"})
        self.assertEqual(out["Subcomponents"][SOURCED], "unhealthy")
        self.assertIn(SOURCED, out["Reasons"])

    def test_unsourced_mailbox_stays_alarm(self) -> None:
        # axis needs hub dir AND a getfacl grant; a bare stat is not the same claim.
        out = _snap()
        self.assertIn("ORG-099/mailbox-inbox-exists", out["Reasons"])


class ParityEnvelopeTests(unittest.TestCase):
    NOW = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc)

    def _probe(self, axis_id: str, verdict: str = "PASS", *, age: timedelta = timedelta()) -> dict:
        return {
            "axis_id": axis_id,
            "verdict": verdict,
            "timestamp": (self.NOW - age).isoformat(),
            "evidence_digest": "sha256:" + "ab" * 32,
        }

    def _envelope(self, outcomes: list[dict], **changes) -> dict:
        env = {
            **leg.parity_envelope_binding("orchestrator", _binding()),
            "generated_at": self.NOW.isoformat(),
            "outcomes": outcomes,
        }
        env.update(changes)
        env["envelope_digest"] = leg.parity_envelope_digest(env)
        return env

    def _write(self, root: Path, envelope: dict, *, mode: int = 0o644) -> None:
        path = root / "orchestrator.json"
        path.write_text(json.dumps(envelope), encoding="utf-8")
        path.chmod(mode)

    def _snapshot(self, root: Path) -> dict:
        return _snap(
            facts_root=root,
            now=self.NOW,
            trusted_uid=os.getuid(),
        )

    def test_eligible_set_is_dynamic_defined_hard_intersection(self) -> None:
        eligible = leg.eligible_parity_probe_ids()
        self.assertEqual(
            eligible,
            (
                "ORG-099/chronicle-archive-after-last-restart",
                "ORG-099/codex-lifecycle-hooks-trusted",
                "ORG-099/codex-worker-guard-hook-trusted",
                "ORG-099/harness-cli-installed-authed",
                "ORG-099/inbox-consumer-timer-present",
                "ORG-099/mailbox-can-send-to-peers",
                "ORG-099/mailbox-inbox-exists",
                "ORG-099/mcp-python-package-pinned",
                "ORG-099/permissions-allow-populated",
                "ORG-099/unix-account-linger-enabled",
            ),
        )

    def test_valid_envelope_sources_pass_fail_and_keeps_unmeasurable_alarming(self) -> None:
        outcomes = [
            self._probe("ORG-099/mailbox-inbox-exists", "PASS"),
            self._probe("ORG-099/mcp-python-package-pinned", "FAIL"),
            self._probe("ORG-099/unix-account-linger-enabled", "UNMEASURABLE"),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, self._envelope(outcomes))
            out = self._snapshot(root)
        self.assertEqual(out["Subcomponents"]["ORG-099/mailbox-inbox-exists"], "ready")
        self.assertEqual(out["Subcomponents"]["ORG-099/mcp-python-package-pinned"], "unhealthy")
        self.assertIn("ORG-099/unix-account-linger-enabled", out["Reasons"])

    def test_verified_and_broken_carve_out_verdicts_map_honestly(self) -> None:
        outcomes = [
            self._probe("ORG-099/mailbox-can-send-to-peers", "CARVE_OUT_BROKEN"),
            self._probe("ORG-099/mailbox-inbox-exists", "CARVE_OUT_VERIFIED"),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, self._envelope(outcomes))
            out = self._snapshot(root)
        self.assertEqual(out["Subcomponents"]["ORG-099/mailbox-inbox-exists"], "ready")
        self.assertEqual(out["Subcomponents"]["ORG-099/mailbox-can-send-to-peers"], "unhealthy")

    def test_binding_mismatch_or_digest_tamper_rejects_whole_envelope(self) -> None:
        axis = "ORG-099/mailbox-inbox-exists"
        cases = (
            ({"account": "root"}, True),
            ({"role": "other-role"}, True),
            ({"harness": "codex"}, True),
            ({"hard_axes_digest": "sha256:" + "01" * 32}, True),
            ({"carve_outs_digest": "sha256:" + "02" * 32}, True),
            ({"invariant_list_ref": "wrong@sha256:" + "03" * 32}, True),
            ({"account": "root"}, False),
        )
        for change, reseal in cases:
            with self.subTest(change=change, reseal=reseal), tempfile.TemporaryDirectory() as td:
                env = self._envelope([self._probe(axis)])
                env.update(change)
                if reseal:
                    env["envelope_digest"] = leg.parity_envelope_digest(env)
                root = Path(td)
                self._write(root, env)
                self.assertIn(axis, self._snapshot(root)["Reasons"])

    def test_stale_oldest_outcome_and_future_timestamp_reject_envelope(self) -> None:
        axis = "ORG-099/mailbox-inbox-exists"
        cases = (
            [self._probe(axis), self._probe("ORG-099/mcp-python-package-pinned", age=timedelta(hours=8, seconds=1))],
            [{**self._probe(axis), "timestamp": (self.NOW + timedelta(minutes=5, seconds=1)).isoformat()}],
        )
        for outcomes in cases:
            with self.subTest(outcomes=outcomes), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                self._write(root, self._envelope(outcomes))
                self.assertIn(axis, self._snapshot(root)["Reasons"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._envelope(
                [self._probe(axis)],
                generated_at=(self.NOW - timedelta(hours=8, seconds=1)).isoformat(),
            )
            self._write(root, env)
            self.assertIn(axis, self._snapshot(root)["Reasons"])

    def test_untrusted_owner_or_writable_file_rejects_envelope(self) -> None:
        axis = "ORG-099/mailbox-inbox-exists"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, self._envelope([self._probe(axis)]), mode=0o666)
            self.assertIn(axis, self._snapshot(root)["Reasons"])
            (root / "orchestrator.json").chmod(0o644)
            out = _snap(facts_root=root, now=self.NOW, trusted_uid=os.getuid() + 1)
            self.assertIn(axis, out["Reasons"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "actual.json"
            target.write_text(json.dumps(self._envelope([self._probe(axis)])), encoding="utf-8")
            (root / "orchestrator.json").symlink_to(target)
            self.assertIn(axis, self._snapshot(root)["Reasons"])

    def test_duplicate_unsorted_unknown_or_raw_evidence_is_rejected(self) -> None:
        axis = "ORG-099/mailbox-inbox-exists"
        other = "ORG-099/harness-cli-installed-authed"
        cases = (
            [self._probe(axis), self._probe(axis)],
            [self._probe(axis), self._probe(other)],
            [{**self._probe(axis), "evidence": "must not cross the isolation boundary"}],
            [self._probe("ORG-099/permissions-allow-covers-mcp-tools")],
        )
        for outcomes in cases:
            with self.subTest(outcomes=outcomes), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                self._write(root, self._envelope(outcomes))
                self.assertIn(axis, self._snapshot(root)["Reasons"])

    def test_payload_and_outcome_count_are_bounded(self) -> None:
        axis = "ORG-099/mailbox-inbox-exists"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, self._envelope([self._probe(axis)]))
            with (root / "orchestrator.json").open("a", encoding="utf-8") as f:
                f.write(" " * (leg.MAX_ENVELOPE_BYTES + 1))
            self.assertIn(axis, self._snapshot(root)["Reasons"])

        contract = leg.parity_envelope_binding("orchestrator", _binding())
        bogus = [self._probe(axis) for _ in range(leg.MAX_ENVELOPE_OUTCOMES + 1)]
        env = {**contract, "generated_at": self.NOW.isoformat(), "outcomes": bogus}
        env["envelope_digest"] = leg.parity_envelope_digest(env)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, env)
            self.assertIn(axis, self._snapshot(root)["Reasons"])


class AxisExactnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        doc = yaml.safe_load((REPO / "sop/standard/seat-parity/axes.yaml").read_text())
        cls.axes = {axis["axis_id"]: axis for axis in doc["axes"]}

    def test_permissions_axis_has_claude_and_codex_branches(self) -> None:
        ref = self.axes["permissions-allow-populated"]["check_ref"]
        self.assertIn("tomllib", ref)
        self.assertIn("approval_policy", ref)
        self.assertIn("permissions", ref)
        self.assertIn("selected", ref)
        carve_doc = yaml.safe_load(
            (REPO / "sop/standard/seat-parity/carve-outs.yaml").read_text()
        )
        stale = [
            item
            for item in carve_doc["carve_outs"]
            if item["axis"] == "permissions-allow-populated"
        ]
        self.assertEqual(stale, [])

    def test_mailbox_axis_requires_effective_rwx_after_acl_mask(self) -> None:
        ref = self.axes["mailbox-inbox-exists"]["check_ref"]
        self.assertIn("mask::", ref)
        self.assertIn("set('rwx')", ref)
        self.assertIn("intersection", ref)


class FailOpenTests(unittest.TestCase):
    def test_evaluation_exception_yields_degraded_shape(self) -> None:
        with mock.patch.object(leg, "_evaluate", side_effect=RuntimeError("boom")):
            out = _snap()
        self.assertEqual(set(out), LEG_KEYS)
        self.assertEqual(out["Status"], "degraded")
        self.assertEqual(out["Reasons"], {"health-leg": "health leg evaluation failed"})
        self.assertEqual(out["Subcomponents"], {})
        self.assertIs(out["SecurityDrift"], True)


if __name__ == "__main__":
    unittest.main()
