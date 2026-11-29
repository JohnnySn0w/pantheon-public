"""T-6494 F3 (T-6511): the controller closes or abandons an open transition record at a real relaunch.

The hook runs at the ONE controller start site, only on a real start (never an attach), and is
write-free under an explicit shadow override. Record shapes come from the same builders the consume-side
reconciles use (C2)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tools import persona_bringup, runtime_controller as rc
from tools.test_runtime_controller import _binding
try:
    from tools import _seat_state_isolation
except ImportError:  # pragma: no cover
    import _seat_state_isolation  # type: ignore[no-redef]


# T-6118: this module drives runtime_controller lifecycle paths; isolate the Chronicle /
# persona state so plain unittest never writes the real seat state. See tools/_seat_state_isolation.py.
def setUpModule() -> None:
    _seat_state_isolation.start()


def tearDownModule() -> None:
    _seat_state_isolation.stop()


PERSONA = "recovery"
RECORD_START = timedelta(hours=1)


class Rig:
    """Seat "recovery": claude/primary (the seat's primary), codex/fallback, plus a third runtime."""

    def __init__(self, tc: unittest.TestCase):
        tmp = tempfile.TemporaryDirectory(prefix="t6511-")
        tc.addCleanup(tmp.cleanup)
        self.tc = tc
        self.root = Path(tmp.name)
        self.primary = _binding(self.root, harness="claude", profile="primary")
        self.fallback = _binding(self.root, harness="codex", profile="fallback")
        self.third = _binding(self.root, harness="codex", profile="third")
        self.candidates = [self.primary, self.fallback, self.third]
        self.pane: dict[str, str] = {}  # runtime ref -> absent | present | error
        patcher = mock.patch.object(rc, "_match_live_binding", side_effect=self._match)
        patcher.start()
        tc.addCleanup(patcher.stop)

    # fixtures -----------------------------------------------------------------
    def _match(self, bindings, **_kw):
        ref = rc._binding_runtime_ref(bindings[0])
        mode = self.pane.get(ref, "absent")
        if mode == "present":
            return bindings[0], 1234, ["x"]
        if mode == "error":
            raise rc._ReconcileRefused("pid unreadable")
        raise rc._ReconcileNoMatch("matched 0")

    def seed(self, *, trigger: str, outgoing: str, incoming: str, **extra) -> dict:
        oh, _, op = outgoing.partition("/")
        ih, _, ip = incoming.partition("/")
        record = {
            "schema": "pantheon-runtime-transition/v1", "transition_id": "tid-1", "persona": PERSONA,
            "trigger": trigger, "phase": "preparing", "outgoing_harness": oh, "outgoing_profile": op,
            "incoming_harness": ih, "incoming_profile": ip, "runtime_swapped": False,
            "successor_read_ack": False, "started_at": rc._iso(datetime.now(timezone.utc) - RECORD_START),
        }
        if trigger == "quota-reset":
            record["prior_fallback_record"] = {"phase": "completed", "fallback_active": True}
        record.update(extra)
        rc._atomic_json(rc._transition_path(PERSONA, self.root), record)
        return record

    def cap(self, binding, *, expired: bool = False) -> None:
        now = datetime.now(timezone.utc)
        rc.record_last_attempt(
            PERSONA, binding, outcome="failed", failure_class="subscription_cap", state_root=self.root,
            now=now, cooldown_until_override=now + (timedelta(minutes=-5) if expired else timedelta(hours=5)),
        )

    def set_mode(self, mode) -> None:
        path = rc._controller_record_close_mode_path(PERSONA, self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(mode if isinstance(mode, str) else json.dumps(mode), encoding="utf-8")

    def enforce(self) -> None:
        self.set_mode({"mode": "enforce"})

    def shadow(self) -> None:
        self.set_mode({"mode": "shadow"})

    def handle(self, binding, *, started_at: datetime | None = None):
        return rc.RuntimeHandle(binding.launch, binding.controller.tmux, None, started_at or datetime.now(timezone.utc))

    def run(self, binding, **kw) -> str:
        return rc._controller_record_close_on_start(
            PERSONA, binding, self.candidates, self.handle(binding, **kw), state_root=self.root)

    def state(self) -> dict:
        return rc.transition_state(PERSONA, state_root=self.root)

    def evidence(self, event: str | None = None) -> list[dict]:
        path = rc._evidence_log_path(PERSONA, self.root)
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        return [r for r in rows if event is None or r.get("event") == event]

    def snapshot(self) -> dict[str, bytes]:
        evidence = rc._evidence_log_path(PERSONA, self.root)
        return {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in sorted(self.root.rglob("*")) if p.is_file() and p != evidence
        }


P, F, T3 = "claude/primary", "codex/fallback", "codex/third"


class CloseShapeTests(unittest.TestCase):
    """Positive shapes (enforce mode) and C2: the records come from the shared builders."""

    def test_quota_reset_return_closes_completed_fallback_inactive(self):
        r = Rig(self)
        r.enforce()
        seeded = r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        self.assertEqual(r.run(r.primary), "closed")
        state = r.state()
        self.assertEqual(state["phase"], "completed")
        self.assertIs(state["fallback_active"], False)
        self.assertIs(state["runtime_reconciled"], True)
        self.assertEqual(state["reconciliation_reason"], rc.CONTROLLER_CLOSE_REASON_RETURN)
        self.assertEqual(state["reconciled_from_phase"], "preparing")
        self.assertNotIn("prior_fallback_record", state)
        self.assertEqual(state["transition_id"], seeded["transition_id"])
        self.assertEqual(r.evidence("controller_record_close_evaluated")[-1]["outcome"], "closed")

    def test_planned_quota_fallback_relaunch_closes_completed_fallback_active(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        r.cap(r.primary)
        self.assertEqual(r.run(r.fallback), "closed")
        state = r.state()
        self.assertEqual((state["phase"], state["fallback_active"]), ("completed", True))
        self.assertEqual(state["reconciliation_reason"], rc.CONTROLLER_CLOSE_REASON_PLANNED)

    def test_planned_quota_close_accepts_an_expired_cap_too(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        r.cap(r.primary, expired=True)
        self.assertEqual(r.run(r.fallback), "closed")

    def test_primary_relaunch_abandons_the_stale_planned_barrier(self):
        """The 2026-11-01 shape: planned-quota O=primary I=fallback, controller relaunches the primary."""
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F, primary_resets_at="2026-11-01T17:00:00Z")
        self.assertEqual(r.run(r.primary), "abandoned")
        state = r.state()
        self.assertEqual(state["phase"], "abandoned")
        self.assertEqual(state["abandon_reason"], rc.CONTROLLER_ABANDON_REASON)
        self.assertIs(state["runtime_swapped"], False)
        self.assertEqual(state["abandon_evidence"]["live_runtime"], P)
        self.assertEqual(state["abandon_evidence"]["primary_resets_at"], "2026-11-01T17:00:00Z")

    def test_abandon_with_a_handoff_needs_the_incoming_pane_proven_absent(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F, handoff_requested=True)
        r.pane[F] = "present"
        self.assertEqual(r.run(r.primary), "skipped:incoming_absence_unproven")
        self.assertEqual(r.state()["phase"], "preparing")
        r.pane[F] = "error"
        self.assertEqual(r.run(r.primary), "skipped:incoming_absence_unproven")
        r.pane[F] = "absent"
        self.assertEqual(r.run(r.primary), "abandoned")

    def test_c1_abandon_mirrors_arm_b_outgoing_must_be_the_primary(self):
        """fallback A -> fallback B planned-quota, controller relaunches A: out of scope (C1)."""
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=F, incoming=T3)
        before = r.snapshot()
        self.assertEqual(r.run(r.fallback), "skipped:outgoing_not_primary")
        self.assertEqual(r.snapshot(), before)
        self.assertEqual(r.state()["phase"], "preparing")

    def test_c2_close_and_abandon_use_the_shared_builders(self):
        r = Rig(self)
        r.enforce()
        for trigger, out, inc, run_as, builder in (
            ("quota-reset", F, P, r.primary, "_reconciled_completed_record"),
            ("planned-quota", P, F, r.fallback, "_reconciled_completed_record"),
            ("planned-quota", P, F, r.primary, "_stale_abandoned_record"),
        ):
            with self.subTest(builder=builder, run_as=rc._binding_runtime_ref(run_as)):
                r.seed(trigger=trigger, outgoing=out, incoming=inc)
                if trigger == "planned-quota":
                    r.cap(r.primary)
                with mock.patch.object(rc, builder, wraps=getattr(rc, builder)) as spy:
                    self.assertIn(r.run(run_as), {"closed", "abandoned"})
                self.assertEqual(spy.call_count, 1)

    def test_c2_the_consume_side_reconciles_call_the_same_builders(self):
        """Structural parity: persona_bringup's reconcile bodies build their record through rc's builders."""
        source = Path(persona_bringup.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("runtime_controller._reconciled_completed_record("), 3)
        self.assertEqual(source.count("runtime_controller._stale_abandoned_record("), 1)

    def test_builders_keep_the_consume_side_record_shape(self):
        state = {"phase": "preparing", "trigger": "quota-reset", "prior_fallback_record": {"x": 1}, "k": "v",
                 "primary_resets_at": "T"}
        done = rc._reconciled_completed_record(
            state, fallback_active=False, live_reference=P, reason="why", now_iso="N", drop_prior_fallback_record=True)
        self.assertEqual(done, {
            "phase": "completed", "trigger": "quota-reset", "k": "v", "primary_resets_at": "T",
            "fallback_active": False, "runtime_reconciled": True, "reconciled_live_runtime": P,
            "reconciliation_reason": "why", "reconciled_from_phase": "preparing", "reconciled_at": "N",
            "completed_at": "N"})
        kept = rc._reconciled_completed_record(state, fallback_active=True, live_reference=P, reason="w", now_iso="N")
        self.assertIn("prior_fallback_record", kept)
        gone = rc._stale_abandoned_record(state, reason="why", live_reference=P, now_iso="N")
        self.assertEqual(gone["phase"], "abandoned")
        self.assertEqual(gone["abandon_evidence"], {"live_runtime": P, "primary_resets_at": "T"})
        self.assertEqual((gone["abandoned_at"], gone["abandon_reason"], gone["runtime_swapped"]), ("N", "why", False))


class NegativeTests(unittest.TestCase):
    def _skip(self, r: Rig, binding, reason: str) -> None:
        before = r.snapshot()
        self.assertEqual(r.run(binding), f"skipped:{reason}")
        self.assertEqual(r.snapshot(), before, "a skip must write nothing")
        self.assertEqual(r.state()["phase"], "preparing")

    def test_outgoing_pane_alive_or_unreadable_is_not_absence(self):
        for mode in ("present", "error"):
            with self.subTest(mode=mode):
                r = Rig(self)
                r.enforce()
                r.seed(trigger="quota-reset", outgoing=F, incoming=P)
                r.pane[F] = mode
                self._skip(r, r.primary, "outgoing_absence_unproven")

    def test_incoming_and_outgoing_both_differ_from_the_runtime(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        self._skip(r, r.third, "runtime_matches_neither")

    def test_runtime_not_started_after_the_record(self):
        r = Rig(self)
        r.enforce()
        record = r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        started = rc._parse_iso_or_none(record["started_at"])
        before = r.snapshot()
        for label, when in (("equal", started), ("earlier", started - timedelta(seconds=1)),
                            ("naive", started.replace(tzinfo=None) + timedelta(hours=2))):
            with self.subTest(label):
                self.assertEqual(r.run(r.primary, started_at=when), "skipped:runtime_not_after_record")
                self.assertEqual(r.snapshot(), before)

    def test_record_started_at_unusable(self):
        for value in (None, "garbage", "2026-11-01T00:00:00"):
            with self.subTest(value=value):
                r = Rig(self)
                r.enforce()
                r.seed(trigger="quota-reset", outgoing=F, incoming=P, started_at=value)
                self._skip(r, r.primary, "runtime_not_after_record")

    def test_swap_intent_is_left_for_adopt(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F, swap_intent={"schema": rc.SWAP_INTENT_SCHEMA})
        self._skip(r, r.primary, "swap_intent_present")

    def test_not_adoptable_records(self):
        for extra in ({"runtime_swapped": True},
                      {"runtime_mutation": {"status": "started-unverified", "pane_may_be_mutated": True}}):
            with self.subTest(extra=extra):
                r = Rig(self)
                r.enforce()
                r.seed(trigger="quota-reset", outgoing=F, incoming=P, **extra)
                self._skip(r, r.primary, "record_not_adoptable")

    def test_other_phases_are_never_touched(self):
        for phase in ("awaiting-successor-read", "compensation-failed", "completed", "abandoned", "recovered"):
            with self.subTest(phase=phase):
                r = Rig(self)
                r.enforce()
                r.seed(trigger="quota-reset", outgoing=F, incoming=P, phase=phase)
                before = r.snapshot()
                self.assertEqual(r.run(r.primary), "no_open_record")
                self.assertEqual(r.snapshot(), before)

    def test_unhandled_triggers(self):
        for trigger in ("forced-cap", "operator", "fallback-return", None):
            with self.subTest(trigger=trigger):
                r = Rig(self)
                r.enforce()
                r.seed(trigger=trigger, outgoing=F, incoming=P)
                self._skip(r, r.primary, "trigger_not_handled")

    def test_quota_reset_with_the_fallback_relaunched_has_no_rule(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        self._skip(r, r.fallback, "no_rule")

    def test_planned_incoming_relaunch_needs_a_recorded_cap_on_the_primary(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        self._skip(r, r.fallback, "outgoing_cap_not_recorded")

    def test_planned_incoming_relaunch_for_a_non_primary_outgoing(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=T3, incoming=F)
        r.cap(r.third)
        self._skip(r, r.fallback, "outgoing_not_primary")

    def test_return_whose_incoming_is_not_the_primary(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=P, incoming=F)
        self._skip(r, r.fallback, "no_rule")

    def test_unresolvable_outgoing_binding(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing="codex/gone", incoming=P)
        self._skip(r, r.primary, "outgoing_absence_unproven")

    def test_quota_reset_with_a_capped_incoming_primary_is_skipped(self):
        """T-6284 refuses a return whose primary is not viable (an operator pin can reach a capped one)."""
        for label in ("future cap", "naive cooldown", "unparseable cooldown"):
            with self.subTest(label):
                r = Rig(self)
                r.enforce()
                r.seed(trigger="quota-reset", outgoing=F, incoming=P)
                r.cap(r.primary)
                if label != "future cap":
                    path = rc._last_attempt_path(PERSONA, "claude--primary", state_root=r.root)
                    data = json.loads(path.read_text())
                    data["cooldown_until"] = "2099-01-01T00:00:00" if label == "naive cooldown" else "garbage"
                    path.write_text(json.dumps(data))
                before = r.snapshot()
                self.assertEqual(r.run(r.primary), "skipped:incoming_capped")
                self.assertEqual(r.snapshot(), before, "bytes unchanged in enforce mode")
                self.assertEqual(r.state()["phase"], "preparing")

    def test_quota_reset_with_an_expired_cap_on_the_incoming_still_closes(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        r.cap(r.primary, expired=True)
        self.assertEqual(r.run(r.primary), "closed")

    def test_planned_close_is_limited_to_shapes_t5773_or_t6496_would_close(self):
        """(cap, handoff) -> outcome. T-5773 needs the cap in force and NO handoff; T-6496 needs it expired
        (c1 is the runtime-after-record guard, c2 the outgoing-absence the controller always requires)."""
        table = (
            ("future", False, "closed"),                       # T-5773
            ("future", True, "skipped:handoff_with_active_cap"),  # refused by both
            ("expired", False, "closed"),                      # T-6496 without a handoff
            ("expired", True, "closed"),                       # T-6496 with a handoff (c2 absent)
            ("naive", False, "skipped:outgoing_cap_unusable"),  # neither
            ("naive", True, "skipped:outgoing_cap_unusable"),
            ("none", False, "skipped:outgoing_cap_not_recorded"),
        )
        for cap, handoff, expected in table:
            with self.subTest(cap=cap, handoff=handoff):
                r = Rig(self)
                r.enforce()
                r.seed(trigger="planned-quota", outgoing=P, incoming=F, handoff_requested=handoff)
                if cap in ("future", "expired"):
                    r.cap(r.primary, expired=cap == "expired")
                elif cap == "naive":
                    r.cap(r.primary)
                    path = rc._last_attempt_path(PERSONA, "claude--primary", state_root=r.root)
                    data = json.loads(path.read_text())
                    data["cooldown_until"] = "2099-01-01T00:00:00"
                    path.write_text(json.dumps(data))
                before = r.snapshot()
                self.assertEqual(r.run(r.fallback), expected)
                if expected != "closed":
                    self.assertEqual(r.snapshot(), before)

    def test_the_primary_cooldown_check_is_shared_with_the_consume_side(self):
        with mock.patch.object(rc, "_runtime_cooldown_clear", wraps=rc._runtime_cooldown_clear) as spy:
            r = Rig(self)
            persona_bringup._primary_cooldown_clear(r.primary, state_dir=r.root)
            self.assertEqual(spy.call_count, 1)

    def test_identity_changed_between_evaluate_and_write(self):
        """Compare-and-swap: a record that moved on (new id) between the decision and the write is kept."""
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        with mock.patch.object(rc, "_transition_identity_unchanged", side_effect=lambda *a, **k: False):
            self.assertEqual(r.run(r.primary), "skipped:record_changed")
        self.assertEqual(r.state()["phase"], "preparing")


class ShadowTests(unittest.TestCase):
    """C4: shadow is write-free by construction."""

    SHAPES = (
        ("close-return", "quota-reset", F, P, "primary", "would_close"),
        ("close-planned", "planned-quota", P, F, "fallback", "would_close"),
        ("abandon", "planned-quota", P, F, "primary", "would_abandon"),
    )

    def _shape(self, r: Rig, trigger, outgoing, incoming) -> None:
        r.seed(trigger=trigger, outgoing=outgoing, incoming=incoming)
        if trigger == "planned-quota":
            r.cap(r.primary)

    def test_shadow_evaluation_of_every_would_shape_changes_only_the_evidence_log(self):
        for label, trigger, outgoing, incoming, run_as, outcome in self.SHAPES:
            for mode in ({"mode": "shadow"},):
                with self.subTest(shape=label, mode=mode):
                    r = Rig(self)
                    r.set_mode(mode)
                    self._shape(r, trigger, outgoing, incoming)
                    before = r.snapshot()
                    transition_bytes = rc._transition_path(PERSONA, r.root).read_bytes()
                    got = r.run(getattr(r, run_as))
                    self.assertEqual(got, outcome)
                    self.assertEqual(rc._transition_path(PERSONA, r.root).read_bytes(), transition_bytes)
                    self.assertEqual(r.snapshot(), before)
                    rows = r.evidence("controller_record_close_evaluated")
                    self.assertEqual(len(rows), 1)
                    self.assertEqual((rows[0]["mode"], rows[0]["outcome"]), ("shadow", outcome))
                    self.assertEqual(rows[0]["would_write"]["phase"],
                                     "abandoned" if outcome == "would_abandon" else "completed")
                    self.assertEqual(rows[0]["before_phase"], "preparing")
                    self.assertEqual(rows[0]["mode_source"], "override")

    def test_default_mode_is_enforce_and_off_is_silent(self):
        r = Rig(self)
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        self.assertEqual(rc.CONTROLLER_RECORD_CLOSE_DEFAULT_MODE, "enforce")
        self.assertEqual(rc._controller_record_close_mode(PERSONA, state_root=r.root), "enforce")
        self.assertEqual(r.run(r.primary), "closed")
        row = r.evidence("controller_record_close_evaluated")[-1]
        self.assertEqual((row["mode"], row["mode_source"], row["outcome"]),
                         ("enforce", "default", "closed"))

        r = Rig(self)
        r.set_mode({"mode": "off"})
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        before = r.snapshot()
        self.assertEqual(r.run(r.primary), "off")
        self.assertEqual(r.snapshot(), before)
        self.assertEqual(r.evidence(), [])

    def test_enforce_flag_flips_the_same_shape_to_a_write(self):
        r = Rig(self)
        r.shadow()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        self.assertEqual(r.run(r.primary), "would_close")
        self.assertEqual(r.state()["phase"], "preparing")
        r.enforce()
        self.assertEqual(r.run(r.primary), "closed")
        self.assertEqual(r.state()["phase"], "completed")

    def test_every_real_start_leaves_one_evaluated_row(self):
        r = Rig(self)
        self.assertEqual(r.run(r.primary), "no_open_record")
        row = r.evidence("controller_record_close_evaluated")[0]
        self.assertEqual((row["mode"], row["mode_source"], row["outcome"], row["runtime"]),
                         ("enforce", "default", "no_open_record", P))

    def test_present_but_invalid_overrides_are_visible_write_free_shadow(self):
        invalid = ("", "shadow", "{not json", {"mode": "ENFORCE"}, {"mode": "bogus"},
                   {"mode": None}, [1], {"nomode": 1})
        for mode in invalid:
            with self.subTest(mode=mode):
                r = Rig(self)
                r.set_mode(mode)
                r.seed(trigger="quota-reset", outgoing=F, incoming=P)
                before = rc._transition_path(PERSONA, r.root).read_bytes()
                self.assertEqual(r.run(r.primary), "would_close")
                self.assertEqual(rc._transition_path(PERSONA, r.root).read_bytes(), before)
                row = r.evidence("controller_record_close_evaluated")[-1]
                self.assertEqual((row["mode"], row["mode_source"]), ("shadow", "invalid-override"))

    def test_mode_file_error_classes_distinguish_missing_from_invalid_present(self):
        missing_directory = Rig(self)
        self.assertEqual(rc._controller_record_close_mode_and_source(PERSONA, state_root=missing_directory.root),
                         ("enforce", "default"))

        missing_file = Rig(self)
        rc._controller_record_close_mode_path(PERSONA, missing_file.root).parent.mkdir(parents=True)
        self.assertEqual(rc._controller_record_close_mode_and_source(PERSONA, state_root=missing_file.root),
                         ("enforce", "default"))

        parent_is_file = Rig(self)
        mode_path = rc._controller_record_close_mode_path(PERSONA, parent_is_file.root)
        mode_path.parent.parent.mkdir(parents=True, exist_ok=True)
        mode_path.parent.write_text("not a directory", encoding="utf-8")
        self.assertEqual(rc._controller_record_close_mode_and_source(PERSONA, state_root=parent_is_file.root),
                         ("shadow", "invalid-override"))

        path_is_directory = Rig(self)
        mode_path = rc._controller_record_close_mode_path(PERSONA, path_is_directory.root)
        mode_path.mkdir(parents=True)
        self.assertEqual(rc._controller_record_close_mode_and_source(PERSONA, state_root=path_is_directory.root),
                         ("shadow", "invalid-override"))

        unreadable = Rig(self)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            self.assertEqual(rc._controller_record_close_mode_and_source(PERSONA, state_root=unreadable.root),
                             ("shadow", "invalid-override"))

    def test_default_enforce_writes_the_explicit_enforce_record_shape(self):
        now = datetime(2026, 11, 23, 2, 30, tzinfo=timezone.utc)
        started = rc._iso(now - timedelta(minutes=1))
        default, explicit = Rig(self), Rig(self)
        explicit.enforce()
        for rig in (default, explicit):
            rig.seed(trigger="quota-reset", outgoing=F, incoming=P, started_at=started)
        with mock.patch.object(rc, "_utc_now", return_value=now):
            self.assertEqual(default.run(default.primary), "closed")
            self.assertEqual(explicit.run(explicit.primary), "closed")
        self.assertEqual(default.state(), explicit.state())

    def test_enforce_row_carries_the_before_record_for_rollback(self):
        r = Rig(self)
        r.enforce()
        seeded = r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        r.run(r.primary)
        self.assertEqual(r.evidence("controller_record_close_evaluated")[-1]["before"], seeded)

    def test_preparing_row_keeps_decision_time_id_without_clobbering_reserved_key(self):
        """H-11: the row's own ``transition_id`` is stamped by the evidence writer; the id the
        decision was made against rides in ``record_transition_id``."""
        r = Rig(self)
        r.enforce()
        seeded = r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        r.run(r.primary)
        rows = r.evidence("controller_record_close_evaluated")
        self.assertEqual(len(rows), 1)
        self.assertEqual(r.evidence("controller_record_close_error"), [])
        self.assertEqual(rows[0]["record_transition_id"], seeded["transition_id"])
        self.assertEqual(rows[0]["trigger"], "quota-reset")


class MatrixExclusivityTests(unittest.TestCase):
    """A record the controller wrote is never handled again by adopt or any consume-side reconcile."""

    def test_no_consume_side_reconcile_fires_on_a_controller_written_record(self):
        for trigger, out, inc, run_as in (
            ("quota-reset", F, P, "primary"), ("planned-quota", P, F, "fallback"), ("planned-quota", P, F, "primary"),
        ):
            with self.subTest(trigger=trigger, run_as=run_as):
                r = Rig(self)
                r.enforce()
                r.seed(trigger=trigger, outgoing=out, incoming=inc)
                if trigger == "planned-quota":
                    r.cap(r.primary)
                self.assertIn(r.run(getattr(r, run_as)), {"closed", "abandoned"})
                after = rc._transition_path(PERSONA, r.root).read_bytes()
                manifest = r.root / "no-manifest.yaml"
                for fn in (
                    persona_bringup._reconcile_stale_planned_runtime_selection,
                    persona_bringup._reconcile_stale_planned_swapped_selection,
                    persona_bringup._reconcile_stale_return_runtime_selection,
                    persona_bringup._reconcile_stale_planned_abandon_selection,
                    persona_bringup._adopt_swap_intent_selection,
                ):
                    self.assertIsNone(fn(manifest, r.primary, state_dir=r.root), fn.__name__)
                self.assertEqual(rc._transition_path(PERSONA, r.root).read_bytes(), after)

    def test_a_record_a_reconcile_already_closed_is_not_touched(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P, phase="completed", runtime_reconciled=True)
        before = r.snapshot()
        self.assertEqual(r.run(r.primary), "no_open_record")
        self.assertEqual(r.snapshot(), before)


class ControllerMainTests(unittest.TestCase):
    """The hook at the real start site: every relaunch path, attach, foreign pane, fault isolation."""

    def _controller(self, r: Rig, *, start=None, block=None, **kw):
        def fake_start(binding):
            return (rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False),
                    rc.RuntimeHandle(binding.launch, binding.controller.tmux, None, datetime.now(timezone.utc)))

        return rc.controller_main(
            PERSONA, candidates=r.candidates[:2], state_root=r.root, sleep=lambda s: None,
            start_runtime_fn=start or fake_start, block_until_death_fn=block or (lambda b: None),
            persist_record_fn=kw.pop("persist_record_fn", lambda *a, **k: "persisted"), **kw)

    def setUp(self):
        for patcher in (mock.patch.object(rc, "_notify_runtime_swap"),
                        mock.patch.object(rc, "_session_chronicle_end")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reboot_start_closes_a_return_record_for_the_primary(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        self.assertEqual(self._controller(r), 0)
        self.assertEqual(r.state()["phase"], "completed")

    def test_dead_pane_respawn_abandons_a_stale_planned_barrier(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        self.assertEqual(self._controller(r, block=lambda b: None), 0)  # the primary died; next process respawns it
        self.assertEqual(self._controller(r), 0)
        self.assertEqual(r.state()["phase"], "abandoned")

    def test_fallback_return_relaunch_abandons_the_stale_barrier_the_11_01_shape(self):
        """The archivist 2026-11-01 sequence: the seat runs the fallback, a planned-quota barrier (outgoing =
        primary) is left in preparing, the controller's REAL fallback-return skips that record (T-5794) and
        its next process relaunches the primary: the hook must abandon the barrier instead of letting
        consume resume the swap back to the fallback."""
        r = Rig(self)
        r.enforce()

        def fallback_runs_then_returns(_binding):
            r.seed(trigger="planned-quota", outgoing=P, incoming=F, primary_resets_at="2026-11-01T17:00:00Z")
            return rc.FallbackReturnOutcome(target_ref=P)

        with mock.patch.object(rc, "_select_viable_runtime", return_value=(r.fallback, {})):
            self.assertEqual(self._controller(r, block=fallback_runs_then_returns), 0)
        self.assertEqual(len(r.evidence("fallback_return_transition_skipped")), 1)
        self.assertEqual(r.state()["phase"], "preparing", "the fallback-return itself leaves the open record")
        with mock.patch.object(rc, "_select_viable_runtime", return_value=(r.primary, {})):
            self.assertEqual(self._controller(r), 0)
        state = r.state()
        self.assertEqual((state["phase"], state["abandon_reason"]), ("abandoned", rc.CONTROLLER_ABANDON_REASON))
        self.assertEqual(r.evidence("controller_record_close_evaluated")[-1]["outcome"], "abandoned")

    def test_cap_swap_relaunch_of_the_fallback_closes_the_planned_barrier(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        r.cap(r.primary)
        self.assertEqual(self._controller(r), 0)  # primary capped -> priority selects the fallback
        self.assertEqual(r.state()["phase"], "completed")
        self.assertIs(r.state()["fallback_active"], True)

    def test_auth_loss_swap_relaunch_of_the_fallback_closes_the_planned_barrier(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        r.cap(r.primary)
        self.assertEqual(self._controller(r, block=lambda b: rc.AuthenticationLossSwapOutcome(pattern_id="p")), 0)
        self.assertEqual(r.state()["phase"], "completed")

    def test_hold_on_the_primary_relaunches_the_fallback_through_the_same_start_site(self):
        """An operator hold on the primary makes the controller start the fallback. A hold alone is not a
        recorded cap, so the planned barrier is left alone (Q7); with the cap recorded it closes."""
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        holds = rc._holds_path(PERSONA, state_root=r.root)
        rc._atomic_json(holds, {"holds": {P: {"reason": "operator hold", "held_at": "2026-11-10T00:00:00Z"}}})
        self.assertEqual(self._controller(r, max_reselect_cycles=1), 0)
        self.assertEqual(r.state()["phase"], "preparing")
        self.assertEqual(r.evidence("controller_record_close_evaluated")[-1]["outcome"],
                         "skipped:outgoing_cap_not_recorded")
        # the same shape with the cap recorded closes (a fresh seat: cycle 1 left the fallback in cooldown)
        r2 = Rig(self)
        r2.enforce()
        r2.seed(trigger="planned-quota", outgoing=P, incoming=F)
        rc._atomic_json(rc._holds_path(PERSONA, state_root=r2.root),
                        {"holds": {P: {"reason": "operator hold", "held_at": "2026-11-10T00:00:00Z"}}})
        r2.cap(r2.primary)
        self.assertEqual(self._controller(r2, max_reselect_cycles=1), 0)
        self.assertEqual(r2.state()["phase"], "completed")

    def test_attach_never_triggers_the_hook(self):
        """Q2: the real attach branch rewrites runtime.json with a fresh started_at; it must not close anything."""
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        before = r.state()
        tmux_calls: list[tuple] = []

        def fake_run_tmux(*args, **kwargs):
            tmux_calls.append(args)
            return subprocess.CompletedProcess(list(args), 0, "", "")

        with mock.patch.object(rc, "_run_tmux", side_effect=fake_run_tmux), \
                mock.patch.object(rc, "pane_exists", return_value=True), \
                mock.patch.object(rc, "_target_known", return_value=True), \
                mock.patch.object(rc, "_runtime_alive", return_value=True), \
                mock.patch.object(rc, "_pane_process_pid", return_value=4242), \
                mock.patch.object(rc, "_read_pane_cmdline", return_value=[str(r.primary.launch.executable)]):
            result = rc.controller_main(
                PERSONA, candidates=r.candidates[:2], state_root=r.root, sleep=lambda s: None,
                block_until_death_fn=lambda b: None, persist_record_fn=lambda *a, **k: "persisted")
        self.assertEqual(result, 0)
        self.assertEqual([c for c in tmux_calls if c and c[0] == "respawn-pane"], [])
        self.assertEqual(r.state(), before)
        self.assertEqual(r.evidence("controller_record_close_evaluated"), [])
        self.assertTrue(r.evidence("controller_start_attached_live_runtime"))

    def test_foreign_pane_respawn_is_a_real_start_and_counts(self):
        """Q2: respawn over a wrong-harness pane (NOT an attach) is a real start, so the hook evaluates."""
        r = Rig(self)
        r.enforce()
        r.seed(trigger="planned-quota", outgoing=P, incoming=F)
        starts: list[bool] = []

        def fake_start_runtime(binding, adapter, *, replace, **kw):
            starts.append(replace)
            return rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False)

        with mock.patch.object(persona_bringup, "build_adapter", return_value=object()), \
                mock.patch.object(rc, "_start_runtime", side_effect=fake_start_runtime), \
                mock.patch.object(rc, "_verify_started_runtime", return_value=None), \
                mock.patch.object(rc, "_verify_runtime_input_ready", return_value=None), \
                mock.patch.object(rc, "pane_exists", return_value=True), \
                mock.patch.object(rc, "_target_known", return_value=True), \
                mock.patch.object(rc, "_runtime_alive", return_value=True), \
                mock.patch.object(rc, "_pane_process_pid", side_effect=[5555, 7777]), \
                mock.patch.object(rc, "_read_pane_cmdline",
                                  return_value=[str(r.fallback.launch.executable)]):
            result = rc.controller_main(
                PERSONA, candidates=r.candidates[:2], state_root=r.root, sleep=lambda s: None,
                block_until_death_fn=lambda b: None, persist_record_fn=lambda *a, **k: "persisted")
        self.assertEqual(result, 0)
        self.assertEqual(starts, [True])
        self.assertTrue(r.evidence("controller_start_respawn_over_foreign_pane"))
        self.assertEqual(r.state()["phase"], "abandoned")

    def test_attached_flag_is_set_only_by_the_attach_branch(self):
        self.assertIs(rc.RuntimeStart("u", False).attached, False)
        self.assertIs(rc.RuntimeStart("u", True).attached, False)

    def test_persist_not_persisted_means_no_hook_activity(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        self.assertEqual(self._controller(r, persist_record_fn=lambda *a, **k: "skipped: dirty"), 0)
        self.assertEqual(r.state()["phase"], "preparing")
        row = r.evidence("controller_record_close_evaluated")[0]
        self.assertEqual(row["outcome"], "skipped:runtime_record_not_persisted")

    def test_a_raising_hook_cannot_stop_the_controller(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        calls = {"block": 0}

        def block(b):
            calls["block"] += 1

        with mock.patch.object(rc, "_controller_record_close_on_start", side_effect=RuntimeError("boom")):
            self.assertEqual(self._controller(r, block=block), 0)
        self.assertEqual(calls["block"], 1, "the supervise loop must still run")
        self.assertEqual(r.state()["phase"], "preparing")
        errors = r.evidence("controller_record_close_error")
        self.assertEqual(len(errors), 1)
        self.assertIn("boom", errors[0]["error"])
        attempt = rc.load_last_attempt(PERSONA, "claude--primary", state_root=r.root)
        self.assertIsNotNone(attempt)

    def test_a_fault_inside_the_write_leaves_the_record_and_the_controller_alive(self):
        r = Rig(self)
        r.enforce()
        seeded = r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        real = rc._atomic_json

        def failing(path, payload):
            if payload.get("phase") == "completed":
                raise OSError("disk full")
            return real(path, payload)

        with mock.patch.object(rc, "_atomic_json", side_effect=failing):
            self.assertEqual(self._controller(r), 0)
        self.assertEqual(r.state(), seeded)
        self.assertEqual(len(r.evidence("controller_record_close_error")), 1)

    def test_the_hook_takes_no_lock_and_lock_contention_still_defers(self):
        r = Rig(self)
        r.enforce()
        r.seed(trigger="quota-reset", outgoing=F, incoming=P)
        with mock.patch.object(rc, "persona_operation_lock", side_effect=rc.OperationLockBusy("busy")), \
                mock.patch.object(rc, "_controller_record_close_on_start") as hook:
            self._controller(r, max_reselect_cycles=1)
        hook.assert_not_called()
        # called directly under a held lease the hook does not self-contend
        with rc.persona_operation_lock(PERSONA, state_root=r.root, blocking=False):
            self.assertEqual(r.run(r.primary), "closed")


class PreparingAlertCasTests(unittest.TestCase):
    """C3: alert_if_preparing_too_long runs under the caller's lease, so its marker write is a CAS."""

    def _old_barrier(self, r: Rig, *, minutes: int = 40) -> None:
        r.seed(trigger="planned-quota", outgoing=P, incoming=F,
               started_at=rc._iso(datetime.now(timezone.utc) - timedelta(minutes=minutes)))

    def _alert(self, r: Rig):
        alerts: list[tuple] = []
        with mock.patch.object(rc, "_route_failure_alert", side_effect=lambda *a, **k: alerts.append(a)):
            rc.alert_if_preparing_too_long(PERSONA, state_root=r.root)
        return alerts

    def test_fires_while_the_caller_holds_the_lease(self):
        r = Rig(self)
        self._old_barrier(r)
        with rc.persona_operation_lock(PERSONA, state_root=r.root, blocking=False):
            alerts = self._alert(r)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(r.state().get("preparing_age_alerted_at"))

    def test_a_concurrent_field_change_is_kept(self):
        r = Rig(self)
        self._old_barrier(r)
        real = rc.transition_state
        reads = {"n": 0}

        def reading(persona, **kw):
            state = real(persona, **kw)
            reads["n"] += 1
            if reads["n"] == 1:  # between the first read and the CAS re-read another writer adds a field
                rc._atomic_json(rc._transition_path(persona, kw.get("state_root")), {**state, "handoff_requested": True})
            return state

        with mock.patch.object(rc, "transition_state", side_effect=reading):
            self.assertEqual(len(self._alert(r)), 1)
        final = r.state()
        self.assertIs(final["handoff_requested"], True)
        self.assertTrue(final["preparing_age_alerted_at"])

    def test_a_record_that_moved_on_is_not_overwritten(self):
        r = Rig(self)
        self._old_barrier(r)
        real = rc.transition_state
        reads = {"n": 0}

        def reading(persona, **kw):
            state = real(persona, **kw)
            reads["n"] += 1
            if reads["n"] == 1:
                rc._atomic_json(rc._transition_path(persona, kw.get("state_root")),
                                {**state, "phase": "completed", "transition_id": "next"})
            return state

        with mock.patch.object(rc, "transition_state", side_effect=reading):
            self.assertEqual(self._alert(r), [])
        self.assertEqual((r.state()["phase"], r.state()["transition_id"]), ("completed", "next"))
        self.assertNotIn("preparing_age_alerted_at", r.state())

    def test_a_different_record_with_the_same_phase_is_not_alerted_on(self):
        r = Rig(self)
        self._old_barrier(r)
        real = rc.transition_state
        reads = {"n": 0}

        def reading(persona, **kw):
            state = real(persona, **kw)
            reads["n"] += 1
            if reads["n"] == 1:
                rc._atomic_json(rc._transition_path(persona, kw.get("state_root")),
                                {**state, "transition_id": "newer", "started_at": rc._iso(datetime.now(timezone.utc))})
            return state

        with mock.patch.object(rc, "transition_state", side_effect=reading):
            self.assertEqual(self._alert(r), [])
        self.assertNotIn("preparing_age_alerted_at", r.state())


class AlertCallSiteTests(unittest.TestCase):
    """C3: the alert still FIRES from each of its three call sites, all of which hold the persona lease."""

    def test_planned_swap_site_fires_under_the_lease(self):
        from tools.test_t6494_handoff_wait import Rig as SwapRig

        sr = SwapRig(self)
        rc.begin_planned_transition(
            sr.persona, outgoing_harness="claude", outgoing_profile="primary", incoming_harness="codex",
            incoming_profile="fallback", message_id=None, primary_resets_at=None, quota_evidence=None,
            state_root=sr.root)
        sr.advance(45)
        held: list[bool] = []
        real = rc.alert_if_preparing_too_long

        def spy(persona, **kw):
            try:
                with rc.persona_operation_lock(persona, state_root=kw.get("state_root"), blocking=False):
                    held.append(False)
            except rc.OperationLockBusy:
                held.append(True)
            return real(persona, **kw)

        with mock.patch.object(rc, "alert_if_preparing_too_long", side_effect=spy):
            with rc.persona_operation_lock(sr.persona, state_root=sr.root, blocking=False):
                try:
                    sr.swap()
                except Exception:  # noqa: BLE001 -- only the alert site matters here
                    pass
        self.assertTrue(held and all(held), "the caller holds the lease at the call site")
        self.assertEqual(len(sr.alerts), 1)

    @staticmethod
    def _lease_spy(held: list[bool]):
        real = rc.alert_if_preparing_too_long

        def spy(persona, **kw):
            try:
                with rc.persona_operation_lock(persona, state_root=kw.get("state_root"), blocking=False):
                    held.append(False)
            except rc.OperationLockBusy:
                held.append(True)
            return real(persona, **kw)

        return spy

    @staticmethod
    def _seed_old_barrier(state_dir: Path) -> None:
        rc._atomic_json(rc._transition_path("recovery", state_dir), {
            "schema": "pantheon-runtime-transition/v1", "transition_id": "tid-old", "persona": "recovery",
            "trigger": "planned-quota", "phase": "preparing", "outgoing_harness": "claude",
            "outgoing_profile": "primary", "incoming_harness": "codex", "incoming_profile": "fallback",
            "runtime_swapped": False, "successor_read_ack": False,
            "started_at": rc._iso(datetime.now(timezone.utc) - timedelta(minutes=45)),
        })

    def test_quota_check_site_fires_under_the_lease(self):
        from tools.test_persona_bringup_quota_detector import Rig as QuotaRig

        qr = QuotaRig(self)
        qr.state.mkdir(parents=True, exist_ok=True)
        self._seed_old_barrier(qr.state)
        held: list[bool] = []
        alerts: list[tuple] = []
        with mock.patch.object(rc, "alert_if_preparing_too_long", side_effect=self._lease_spy(held)), \
                mock.patch.object(rc, "_route_failure_alert", side_effect=lambda *a, **k: alerts.append(a)):
            result = qr.check(lambda **_: qr.probe())
        self.assertEqual(result.decision, "transition-active-noop")
        self.assertEqual(held, [True], "quota_check holds the lease at its call site")
        self.assertEqual(len(alerts), 1)
        self.assertTrue(rc.transition_state("recovery", state_root=qr.state).get("preparing_age_alerted_at"))

    def test_consume_site_fires_under_the_lease(self):
        from tools.test_persona_bringup_consume_e2e import _Rig as ConsumeRig

        tmp = tempfile.TemporaryDirectory(prefix="t6511-consume-")
        self.addCleanup(tmp.cleanup)
        cr = ConsumeRig(Path(tmp.name))
        self._seed_old_barrier(cr.state)
        held: list[bool] = []
        alerts: list[tuple] = []
        with mock.patch.object(rc, "alert_if_preparing_too_long", side_effect=self._lease_spy(held)), \
                mock.patch.object(rc, "_route_failure_alert", side_effect=lambda *a, **k: alerts.append(a)):
            try:
                cr.run()
            except BaseException:  # noqa: BLE001 -- the pending-transition raise after the alert is expected
                pass
        self.assertTrue(held and all(held), "the consume fire holds the lease at its call site")
        self.assertEqual(len(alerts), 1)
        self.assertTrue(rc.transition_state("recovery", state_root=cr.state).get("preparing_age_alerted_at"))


if __name__ == "__main__":
    unittest.main()
