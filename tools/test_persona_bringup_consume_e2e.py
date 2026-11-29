"""T-4888: drive ``persona_bringup.main(["consume", ...])`` through the interactive-wake branch
with the REAL public ``wake_persistent_runtime`` wrapper and the REAL ``_wake_persistent_runtime_locked``
worker. Only IO edges are faked (binding load / diagnostics, tmux + systemd runtime controller calls,
pane probes); all state lives under ``tmp_path``.

Why: #894 added ``gate_on_usability``/``probe_deps`` to the worker only. ``main()`` passes
``gate_on_usability=True`` to the wrapper, so every persona-consume fire raised TypeError in
production, while every existing test mocked ``wake_persistent_runtime`` itself and stayed green.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from tools import persona_bringup, runtime_controller


def _binding(root: Path):
    mailbox = root / "mailbox"
    (mailbox / "new").mkdir(parents=True)
    policy = SimpleNamespace(weekly_remaining_percent=10, fallbacks=())
    return SimpleNamespace(
        persona="recovery",
        mailbox=mailbox,
        account_home=root / "home",
        launch=SimpleNamespace(mode="interactive", harness="claude", profile="interactive", model=None),
        controller=SimpleNamespace(policy=policy, tmux=None),
    )


class _Rig:
    def __init__(self, tmp_path: Path):
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.binding = _binding(tmp_path)
        snapshot = SimpleNamespace(freshness="fresh", windows=())
        self.adapter = mock.Mock()
        self.adapter.quota_observer.return_value.read.return_value = snapshot
        self.handle = SimpleNamespace(tmux="%fake-pane", session_id="s1", profile=self.binding.launch)
        self.selection = SimpleNamespace(
            binding=self.binding, adapter=self.adapter, handle=self.handle, receipt={"selected": "fake"})
        self.fallback = None
        self.on_swap = None  # called with planned_swap kwargs while patches are live
        self.real_select = False  # T-6284: run the real select_recorded_runtime_binding
        self.fakes: dict[str, mock.Mock] = {}

    def run(self, extra=()):
        report = SimpleNamespace(observations=[SimpleNamespace(status="ok")])
        out = io.StringIO()
        printed: list = []  # stdout JSON edge: binding is a stand-in, not serializable
        rc = runtime_controller
        edges = [
            mock.patch.object(persona_bringup, "load_binding", return_value=self.binding),
            *([] if self.real_select else [
                mock.patch.object(persona_bringup, "select_recorded_runtime_binding", return_value=self.binding)]),
            mock.patch.object(persona_bringup, "diagnose_persona", return_value=report),
            mock.patch.object(persona_bringup, "build_adapter", return_value=self.adapter),
            mock.patch.object(persona_bringup, "first_fallback_binding", return_value=self.fallback),
            mock.patch.object(persona_bringup, "configured_runtime_bindings", return_value=[]),
            mock.patch.object(rc, "ensure_viable_runtime", return_value=self.selection),
            mock.patch.object(rc, "ensure_runtime", return_value=self.handle),
            mock.patch.object(rc, "planned_swap", side_effect=self.on_swap),
            mock.patch.object(rc, "assert_drain_allowed"),
            mock.patch.object(rc, "runtime_target_text", return_value="%fake-pane"),
            mock.patch.object(rc, "submit_to_runtime"),
            mock.patch.object(persona_bringup, "_print_json", side_effect=printed.append),
            mock.patch("tools.mailbox_wake.pane_is_idle", return_value=True),
            mock.patch("tools.mailbox_wake.session_key", return_value="sess"),
            *extra,
        ]
        with contextlib.ExitStack() as st:
            mocks = [st.enter_context(p) for p in edges]
            shift = 0 if self.real_select else 1
            self.fakes = {"planned_swap": mocks[7 + shift], "submit": mocks[10 + shift]}
            st.enter_context(contextlib.redirect_stdout(out))
            code = persona_bringup.main([
                "consume", "--persona", "recovery", "--state-dir", str(self.state),
                "--cwd", str(self.state), "--manifest", str(self.state / "no-manifest.yaml"),
                "--mailbox-hub", str(self.state / "hub"), "--reply-hub", str(self.state / "hub"),
            ])
        return code, printed


def test_consume_interactive_wake_runs_real_wrapper_and_worker(tmp_path, capsys):
    rig = _Rig(tmp_path)
    code, out = rig.run()
    assert code == 0, out
    consume = out[-1]["consume"]
    assert consume["mode"] == "interactive-wake"
    assert consume["mailbox_claimed"] is False
    assert consume["action"] == "empty"
    assert consume["unread"] == 0
    persona_bringup._print_json(out[-1])
    assert len(capsys.readouterr().out.splitlines()) == 1


def _consume_output(*, action="empty", unread=0, outcomes=None, errors=None):
    consume = {
        "action": action,
        "reason": "no unread" if action == "empty" else "test action",
        "unread": unread,
        "mode": "interactive-wake",
        "harness": "claude",
        "profile": "interactive",
        "tmux_target": "%fake-pane",
        "runtime_viability": {"large": "diagnostic payload"},
    }
    if errors is not None:
        consume["errors"] = errors
    return {
        "binding": {"persona": "recovery", "account_home": "/home/recovery"},
        "diagnostics": {"observations": ["large diagnostic payload"]},
        "consume": consume,
        "outcomes": [] if outcomes is None else outcomes,
    }


def test_t6447_empty_consume_output_is_one_compact_summary_line(capsys):
    persona_bringup._print_json(_consume_output())

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "persona": "recovery",
        "consume": {
            "action": "empty",
            "reason": "no unread",
            "unread": 0,
            "mode": "interactive-wake",
            "harness": "claude",
            "profile": "interactive",
            "tmux_target": "%fake-pane",
        },
    }


@pytest.mark.parametrize("payload", [
    _consume_output(action="wake", unread=1),
    _consume_output(errors=["consume failed"]),
    _consume_output(outcomes=[{"message": "processed"}]),
])
def test_t6447_nonempty_or_failed_consume_output_keeps_full_json(payload, capsys):
    persona_bringup._print_json(payload)

    output = capsys.readouterr().out
    assert len(output.splitlines()) > 1
    assert json.loads(output) == payload


def test_gate_on_usability_reaches_worker_and_probe_deps_reach_gate(tmp_path):
    """Seed a cooperative planned-quota transition so the worker builds and passes the usability gate
    to the (faked) controller edge; prove the gate is live, i.e. gate_on_usability=True survived the
    wrapper."""
    rig = _Rig(tmp_path)
    target = SimpleNamespace(persona="recovery", launch=SimpleNamespace(harness="codex", profile="fb"))
    decision = SimpleNamespace(chosen=object(), per_candidate={"codex/fb": "usable"})
    select = mock.Mock(return_value=(decision, {}))
    rig.fallback = target
    gates: list = []

    def on_swap(*args, **kwargs):
        gate = kwargs.get("pre_replace_gate")
        if gate is not None:
            gates.append(gate(target))

    rig.on_swap = on_swap
    with mock.patch.object(runtime_controller, "transition_state",
                           return_value={"phase": "preparing", "trigger": "planned-quota"}):
        code, out = rig.run(extra=[
            mock.patch.object(persona_bringup.subscription_usability, "select_usable_fallback", select),
            mock.patch.object(persona_bringup.subscription_usability, "runtime_ref", return_value="codex/fb"),
        ])
    assert code == 0, out
    assert gates, "planned_swap never received a pre_replace_gate (gate_on_usability dropped)"
    assert gates[0] == (True, {"codex/fb": "usable"})
    assert select.call_args.kwargs["force"] is True


def test_stale_quota_reset_return_closes_and_consume_proceeds_T6284(tmp_path):
    """A quota-reset return left in preparing (codex -> claude, handoff requested) while the live
    pane is already the incoming claude primary. The REAL select closes it as completed, so consume
    never calls ensure_runtime with the outgoing codex binding (which, like production, refuses a
    binding that does not match the live pane). Transition shape is archivist's captured befc925f."""
    rig = _Rig(tmp_path)
    rig.real_select = True
    primary = rig.binding
    primary.launch.profile = "interactive"
    fallback = SimpleNamespace(
        persona="recovery", mailbox=primary.mailbox, account_home=primary.account_home,
        launch=SimpleNamespace(mode="interactive", harness="codex", profile="fallback", model=None),
        controller=primary.controller,
    )
    primary.controller.policy.fallbacks = ("codex/fallback",)
    rc = runtime_controller
    rc._atomic_json(rc._transition_path("recovery", rig.state), {
        "schema": "pantheon-runtime-transition/v1", "transition_id": "befc925f9d5d481e846fc88200c62a17",
        "persona": "recovery", "phase": "preparing", "trigger": "quota-reset",
        "outgoing_harness": "codex", "outgoing_profile": "fallback",
        "incoming_harness": "claude", "incoming_profile": "interactive",
        "handoff_requested": True, "runtime_swapped": False, "successor_read_ack": False,
        "started_at": "2026-11-08T17:00:54Z",
    })
    rc._atomic_json(rc._persona_state("recovery", rig.state) / "runtime.json", {
        "schema": "pantheon-runtime-state/v1", "harness": "claude", "profile": "interactive",
        "started_at": "2026-11-08T22:33:56Z",
    })
    ensure_calls: list[str] = []

    def strict_ensure_runtime(binding, *args, **kwargs):
        ref = f"{binding.launch.harness}/{binding.launch.profile}"
        ensure_calls.append(ref)
        if ref != "claude/interactive":
            raise RuntimeError("live tmux pane does not match the selected persona runtime profile")
        return rig.handle

    def match(candidates, **_kw):
        refs = [f"{c.launch.harness}/{c.launch.profile}" for c in candidates]
        if refs == ["codex/fallback"]:
            raise rc._ReconcileNoMatch("no codex pane")
        return primary, 1234, ["/usr/bin/claude"]

    code, out = rig.run(extra=[
        mock.patch.object(persona_bringup, "configured_runtime_bindings", return_value=[primary, fallback]),
        mock.patch.object(persona_bringup, "load_runtime_reference", return_value=fallback),
        mock.patch.object(rc, "_match_live_binding", side_effect=match),
        mock.patch.object(rc, "ensure_runtime", side_effect=strict_ensure_runtime),
    ])
    assert code == 0, out
    assert "codex/fallback" not in ensure_calls
    state = rc.transition_state("recovery", state_root=rig.state)
    assert state["phase"] == "completed" and state["fallback_active"] is False
    assert state["reconciliation_reason"] == "stale-preparing-return-live-primary-post-handoff"
    assert out[-1]["consume"]["mode"] == "interactive-wake"


def test_stale_planned_quota_after_reset_is_abandoned_not_resumed_T5796(tmp_path):
    """Regression for the 2026-11-01 archivist incident: a planned-quota barrier left in preparing,
    its primary_resets_at long past, the live pane already the primary. Consume must abandon it
    with evidence and must NOT call planned_swap toward the fallback."""
    from datetime import datetime, timedelta, timezone

    rig = _Rig(tmp_path)
    rig.real_select = True
    primary = rig.binding
    primary.controller.policy.fallbacks = ("codex/fallback",)
    fallback = SimpleNamespace(
        persona="recovery", mailbox=primary.mailbox, account_home=primary.account_home,
        launch=SimpleNamespace(mode="interactive", harness="codex", profile="fallback", model=None),
        controller=primary.controller,
    )
    rig.fallback = fallback
    rc = runtime_controller
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rc._atomic_json(rc._transition_path("recovery", rig.state), {
        "schema": "pantheon-runtime-transition/v1", "transition_id": "stale-barrier", "persona": "recovery",
        "phase": "preparing", "trigger": "planned-quota",
        "outgoing_harness": "claude", "outgoing_profile": "interactive",
        "incoming_harness": "codex", "incoming_profile": "fallback",
        "runtime_swapped": False, "successor_read_ack": False,
        "started_at": "2026-11-01T00:25:40Z", "primary_resets_at": past,
    })

    def match(candidates, **_kw):
        if len(candidates) == 1:
            raise rc._ReconcileNoMatch("no match")
        return primary, 1234, ["/usr/bin/claude"]

    code, out = rig.run(extra=[
        mock.patch.object(persona_bringup, "configured_runtime_bindings", return_value=[primary, fallback]),
        mock.patch.object(persona_bringup, "load_runtime_reference", return_value=fallback),
        mock.patch.object(rc, "_match_live_binding", side_effect=match),
    ])
    assert code == 0, out
    assert rig.fakes["planned_swap"].call_count == 0, "stale barrier resumed: swapped toward the fallback"
    state = rc.transition_state("recovery", state_root=rig.state)
    assert state["phase"] == "abandoned"
    assert state["abandon_reason"] == "stale-planned-quota-primary-reset"


# --------------------------------------------------------------------------------------------
# T-5792: the T-5744 fallback topology through main(["consume"]).
#
# Claude primary under an ACTIVE subscription-cap cooldown, the seat legitimately running its Codex
# fallback, and a stale planned-quota barrier left in ``preparing`` (outgoing=claude, incoming=codex).
# The REAL select_recorded_runtime_binding (T-5773 reconcile), the REAL wake worker and the REAL
# runtime_controller.ensure_runtime mismatch check run. Only IO edges are faked: tmux pane
# probes, the live-binding matcher (which honours the candidate list it is handed), the Claude quota
# probe and viability selection for the positive case. State lives under tmp_path; no seat-home reads.
# --------------------------------------------------------------------------------------------

from datetime import datetime, timezone

from tools.test_runtime_controller import _Adapter as _RcAdapter
from tools.test_runtime_controller import _binding as _rc_binding

FAR = "2099-11-03T00:00:00Z"
PAST = "2000-01-01T00:00:00Z"


class _Topology:
    """Claude primary (capped) + Codex fallback (live), driven through consume."""

    def __init__(self, root: Path, *, cooldown_until: str | None = FAR):
        self.root = root
        self.primary = _rc_binding(root, harness="claude", profile="primary", fallbacks=("codex/fallback",))
        self.fallback = _rc_binding(root, harness="codex", profile="fallback")
        self.third = _rc_binding(root, harness="codex", profile="third")
        self.persona = self.primary.persona
        self.manifest = (self.primary, self.fallback)
        self.live = self.fallback  # what the pane actually runs
        self.pane_exists = True
        if cooldown_until is not None:
            self.record_cap(self.primary, cooldown_until)

    def record_cap(self, binding, until: str) -> None:
        runtime_controller.record_last_attempt(
            self.persona, binding, outcome="failed", failure_class="subscription_cap",
            state_root=self.root, now=datetime(2099, 11, 1, tzinfo=timezone.utc),
            cooldown_until_override=datetime.fromisoformat(until.replace("Z", "+00:00")),
        )

    def rewrite_cap(self, binding, until: str) -> None:
        path = runtime_controller._last_attempt_path(
            self.persona,
            runtime_controller._binding_runtime_slug(binding),
            state_root=self.root,
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["failure_class"] = "subscription_cap"
        payload["cooldown_until"] = until
        path.write_text(json.dumps(payload), encoding="utf-8")

    def open_planned_quota_barrier(self) -> None:
        # The barrier exactly as quota-check opens it (real writer).
        runtime_controller.begin_planned_transition(
            self.persona, outgoing_harness="claude", outgoing_profile="primary",
            incoming_harness="codex", incoming_profile="fallback", message_id="msg-1",
            primary_resets_at=FAR, quota_evidence={"source": "test"}, state_root=self.root,
        )

    def write_runtime_json(self, binding, *, started_at: str | None = None) -> None:
        runtime_controller._atomic_json(
            runtime_controller._persona_state(self.persona, self.root) / "runtime.json",
            {
                **({"started_at": started_at} if started_at is not None else {}),
                "persona": self.persona, "role": binding.role, "harness": binding.launch.harness,
                "profile": binding.launch.profile, "executable": str(binding.launch.executable),
                "model": binding.launch.model,
                "tmux_target": runtime_controller._target_text(binding.controller.tmux),
                "runtime_scope_unit": runtime_controller.TMUX_RUNTIME_SCOPE_UNIT,
            },
        )

    def transition_bytes(self) -> bytes:
        return runtime_controller._transition_path(self.persona, self.root).read_bytes()

    def consume(self, *, viable=None, recovery=None, extra_patches=()):
        """Run main(["consume"]); returns (rc, printed, ensure_runtime_bindings).

        ``recovery`` replaces the primary_recovery_evidence stand-in (default: no evidence)."""
        rc = runtime_controller
        topo = self
        printed: list = []
        ensured: list = []
        real_ensure = rc.ensure_runtime

        def spy_ensure(binding, adapter, **kwargs):
            ensured.append(rc._runtime_ref(binding))
            return real_ensure(binding, adapter, **kwargs)

        def match_live(candidates, **_kw):
            for candidate in candidates:
                if rc._runtime_ref(candidate) == rc._runtime_ref(topo.live):
                    return candidate, 4242, [str(candidate.launch.executable)]
            raise rc._ReconcileRefused("no unique live pane match")

        report = SimpleNamespace(observations=[SimpleNamespace(status="ok")])
        patches = [
            mock.patch.object(persona_bringup, "load_binding", return_value=self.primary),
            mock.patch.object(persona_bringup, "diagnose_persona", return_value=report),
            mock.patch.object(persona_bringup, "build_adapter", side_effect=lambda b, **k: _RcAdapter(b)),
            mock.patch.object(persona_bringup, "first_fallback_binding", return_value=self.fallback),
            mock.patch.object(persona_bringup, "configured_runtime_bindings", side_effect=lambda *a, **k: self.manifest),
            mock.patch.object(persona_bringup, "load_runtime_reference", return_value=self.fallback),
            mock.patch.object(persona_bringup, "primary_recovery_evidence", side_effect=recovery or (lambda *a, **k: None)),
            mock.patch.object(persona_bringup, "_seat_in_maintenance", return_value=False),
            mock.patch.object(persona_bringup, "_seat_deep_sleeping", return_value=False),
            mock.patch.object(persona_bringup, "relaunch_in_progress", return_value=None),
            mock.patch.object(persona_bringup, "_print_json", side_effect=printed.append),
            mock.patch.object(rc, "_match_live_binding", side_effect=match_live),
            mock.patch.object(rc, "pane_exists", side_effect=lambda *a, **k: topo.pane_exists),
            mock.patch.object(rc, "_default_tmux_server_pid", return_value=1),
            mock.patch.object(rc, "_pid_in_scope", return_value=True),
            mock.patch.object(rc, "ensure_runtime", side_effect=spy_ensure),
            mock.patch.object(rc, "submit_to_runtime"),
            mock.patch("tools.mailbox_wake.pane_is_idle", return_value=True),
            mock.patch("tools.mailbox_wake.session_key", return_value="sess"),
        ]
        if viable is not None:
            patches.append(mock.patch.object(rc, "ensure_viable_runtime", side_effect=viable))
        patches.extend(extra_patches)
        with contextlib.ExitStack() as st:
            for p in patches:
                st.enter_context(p)
            code = persona_bringup.main([
                "consume", "--persona", self.persona, "--state-dir", str(self.root),
                "--cwd", str(self.root), "--manifest", str(self.root / "instance.yaml"),
                "--mailbox-hub", str(self.root / "hub"), "--reply-hub", str(self.root / "hub"),
            ])
        return code, printed, ensured


def _selecting(topo: _Topology, seen: list):
    """ensure_viable_runtime stand-in: select whatever consume handed it as the working binding."""

    def viable(candidates, *, adapter_factory, **kwargs):
        seen.append([runtime_controller._runtime_ref(c) for c in candidates])
        chosen = topo.live
        return SimpleNamespace(
            binding=chosen, adapter=_RcAdapter(chosen),
            handle=SimpleNamespace(tmux=chosen.controller.tmux, session_id="s1", profile=chosen.launch),
            receipt={"selected": runtime_controller._runtime_ref(chosen)},
        )

    return viable


def test_t5792_capped_claude_live_codex_consume_succeeds(tmp_path):
    topo = _Topology(tmp_path)
    topo.write_runtime_json(topo.fallback)
    topo.open_planned_quota_barrier()
    seen: list = []
    code, out, ensured = topo.consume(viable=_selecting(topo, seen))
    assert code == 0, out
    assert out[-1]["consume"]["mode"] == "interactive-wake"
    assert "claude/primary" not in ensured  # the capped primary is never ensure_runtime'd
    assert out[-1]["binding"] is topo.fallback
    state = runtime_controller.transition_state(topo.persona, state_root=tmp_path)
    assert (state["phase"], state["fallback_active"], state["runtime_reconciled"]) == ("completed", True, True)
    assert state["reconciled_live_runtime"] == "codex/fallback"


def _assert_refused_unchanged(topo: _Topology):
    before = topo.transition_bytes()
    with pytest.raises(RuntimeError, match="live tmux pane does not match the selected persona runtime profile"):
        topo.consume(viable=_selecting(topo, []))
    assert topo.transition_bytes() == before
    evidence = runtime_controller._evidence_log_path(topo.persona, topo.root)
    assert not evidence.exists() or b"stale_preparing_transition_reconciled" not in evidence.read_bytes()


def test_t5792_pane_matching_neither_fallback_nor_primary_refuses(tmp_path):
    topo = _Topology(tmp_path)
    topo.live = topo.third  # live pane runs a runtime that is in neither the selection nor manifest
    topo.write_runtime_json(topo.third)
    topo.open_planned_quota_barrier()
    _assert_refused_unchanged(topo)


def test_t5792_expired_cooldown_with_codex_pane_is_not_trusted(tmp_path):
    topo = _Topology(tmp_path, cooldown_until=PAST)
    topo.write_runtime_json(topo.fallback)
    topo.open_planned_quota_barrier()
    _assert_refused_unchanged(topo)


def test_t5792_fallback_not_in_manifest_refuses(tmp_path):
    topo = _Topology(tmp_path)
    topo.manifest = (topo.primary,)  # codex/fallback is no longer manifest-authorized
    topo.write_runtime_json(topo.fallback)
    topo.open_planned_quota_barrier()
    _assert_refused_unchanged(topo)


@pytest.mark.parametrize("reverse", [False, True])
def test_t6296_all_controller_capped_soft_skips_rc5_once_with_earliest_cooldown_order_independent(
    tmp_path, reverse
):
    topo = _Topology(tmp_path)
    topo.rewrite_cap(topo.primary, "2099-11-03T02:00:00+02:00")
    topo.record_cap(topo.fallback, "2099-11-04T00:00:00Z")
    topo.manifest = tuple(reversed(topo.manifest)) if reverse else topo.manifest
    topo.pane_exists = False  # nothing live: both runtimes are cap-held, nothing to ensure
    bump = mock.Mock(wraps=persona_bringup.bump_policy_skip)
    classifier = mock.Mock(wraps=persona_bringup.all_runtimes_controller_capped)
    wake = mock.Mock(side_effect=AssertionError("exact caps must skip before wake"))
    code, out, ensured = topo.consume(extra_patches=(
        mock.patch.object(persona_bringup, "bump_policy_skip", bump),
        mock.patch.object(persona_bringup, "all_runtimes_controller_capped", classifier),
        mock.patch.object(persona_bringup, "wake_persistent_runtime", wake),
    ))
    assert code == 5, out
    consume = out[-1]["consume"]
    assert consume["skipped"] == "all_runtimes_capped"
    assert consume["cooldown_until"] == "2099-11-03T00:00:00Z"
    assert consume["until"] == consume["cooldown_until"]
    assert ensured == []
    wake.assert_not_called()
    classifier.assert_called_once_with(topo.manifest, tmp_path)
    bump.assert_called_once()
    skip = persona_bringup.load_policy_skip(tmp_path, topo.persona)
    assert (skip["reason"], skip["count"], skip["until"]) == ("all_runtimes_capped", 1, "2099-11-03T00:00:00Z")
    evidence = runtime_controller._evidence_log_path(topo.persona, tmp_path)
    event = json.loads(evidence.read_text(encoding="utf-8").splitlines()[-1])
    assert event["event"] == "expected_policy_skip"
    assert event["until"] == "2099-11-03T00:00:00Z"


@pytest.mark.parametrize(
    ("shape", "cooldown"),
    [
        ("expired", PAST),
        ("malformed", "soon"),
        ("naive", "2099-11-04T00:00:00"),
        ("boundary", "now"),
        ("read-fault", "2099-11-04T00:00:00Z"),
        ("empty", None),
    ],
)
def test_t6296_expired_malformed_naive_and_empty_cap_sets_remain_hard_failure(
    tmp_path, shape, cooldown
):
    topo = _Topology(tmp_path)
    if shape == "empty":
        topo.manifest = ()
    else:
        if cooldown == "now":
            cooldown = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        topo.record_cap(topo.fallback, FAR)
        for binding in topo.manifest:
            topo.rewrite_cap(binding, cooldown)
    exhausted = runtime_controller.RuntimeViabilityExhausted(
        f"no viable runtime candidates for {topo.persona}"
    )
    real_classifier = persona_bringup.all_runtimes_controller_capped
    classifier = mock.Mock(wraps=real_classifier)
    read_fault = (
        mock.patch.object(
            runtime_controller,
            "load_last_attempt",
            side_effect=OSError("controller snapshot unreadable"),
        )
        if shape == "read-fault"
        else contextlib.nullcontext()
    )
    with read_fault, mock.patch.object(
        persona_bringup, "all_runtimes_controller_capped", classifier
    ), pytest.raises(runtime_controller.RuntimeViabilityExhausted):
        topo.consume(viable=exhausted)
    classifier.assert_called_once_with(topo.manifest, tmp_path)
    assert persona_bringup.load_policy_skip(tmp_path, topo.persona) == {}


def test_t6296_mixed_cap_and_ordinary_failure_remains_hard_failure(tmp_path):
    topo = _Topology(tmp_path)
    topo.pane_exists = False
    ordinary = runtime_controller.RuntimeOperationalFailure(
        "fallback readiness failed",
        failure_class="operational-readiness",
        cause="test-ordinary-failure",
        binding_runtime="codex/fallback",
    )
    with pytest.raises(runtime_controller.RuntimeViabilityExhausted):
        topo.consume(extra_patches=(
            mock.patch.object(
                runtime_controller,
                "_controller_source_provenance",
                side_effect=lambda **kw: runtime_controller.RuntimeSourceProvenance(
                    revision="test",
                    source_hashes={},
                    source_manifest_sha256="test",
                    runtime_start_boundary_at=kw["runtime_start_boundary_at"],
                    runtime_start_observed_at=kw["runtime_start_observed_at"],
                ),
            ),
            mock.patch.object(runtime_controller, "ensure_runtime", side_effect=ordinary),
            mock.patch.object(
                runtime_controller,
                "compensate_failed_initial_candidate",
                return_value={"runtime_state_cleared": "true"},
            ),
        ))
    attempts = runtime_controller.initial_viability_state(
        topo.persona, state_root=tmp_path
    )["attempts"]
    assert [(a["status"], a["cause"]) for a in attempts] == [
        ("skipped-cooldown", "controller-subscription-cap"),
        ("failed", "test-ordinary-failure"),
    ]
    assert persona_bringup.load_policy_skip(tmp_path, topo.persona) == {}


def test_t6296_existing_held_and_restart_soft_paths_are_unchanged(tmp_path):
    exhausted = runtime_controller.RuntimeViabilityExhausted("no viable runtime candidates")

    held_root = tmp_path / "held"
    held_root.mkdir()
    held = _Topology(held_root)
    holds = {
        runtime_controller._runtime_ref(binding): {"reason": "test"}
        for binding in held.manifest
    }
    code, out, _ = held.consume(
        viable=exhausted,
        extra_patches=(mock.patch.object(runtime_controller, "load_holds", return_value=holds),),
    )
    assert code == 5
    assert out[-1]["consume"]["skipped"] == "all_runtimes_held"
    assert persona_bringup.load_policy_skip(held_root, held.persona)["count"] == 1

    mixed_root = tmp_path / "mixed-held-cap"
    mixed_root.mkdir()
    mixed = _Topology(mixed_root)
    mixed.record_cap(mixed.fallback, "2099-11-04T00:00:00Z")
    mixed.pane_exists = False
    mixed_holds = {
        runtime_controller._runtime_ref(mixed.primary): {"reason": "test"}
    }
    code, out, _ = mixed.consume(extra_patches=(
        mock.patch.object(runtime_controller, "load_holds", return_value=mixed_holds),
    ))
    assert code == 0
    assert out[-1]["consume"]["skipped"] == "all_runtimes_capped"
    assert out[-1]["consume"]["until"] == "2099-11-04T00:00:00Z"

    restart_root = tmp_path / "restart"
    restart_root.mkdir()
    restart = _Topology(restart_root)
    relaunch = {"lock_path": "/tmp/test.lock", "lock_age_seconds": "1"}
    code, out, _ = restart.consume(
        viable=exhausted,
        extra_patches=(
            mock.patch.object(runtime_controller, "load_holds", return_value={}),
            mock.patch.object(persona_bringup, "relaunch_in_progress", return_value=relaunch),
        ),
    )
    assert code == 5
    assert out[-1]["consume"]["skipped"] == "relaunch_window_exhausted"
    assert out[-1]["consume"]["relaunch"] == relaunch
    assert persona_bringup.load_policy_skip(restart_root, restart.persona)["count"] == 1

    loud_root = tmp_path / "loud"
    loud_root.mkdir()
    loud = _Topology(loud_root)
    with pytest.raises(runtime_controller.RuntimeViabilityExhausted):
        loud.consume(
            viable=exhausted,
            extra_patches=(mock.patch.object(runtime_controller, "load_holds", return_value={}),),
        )


# ---- T-6496: planned-quota preparing, codex swap LANDED, primary cap cooldown EXPIRED ----

SWAP_STARTED = "2099-11-02T00:00:00Z"  # codex runtime.json started_at, strictly after the barrier


def _expired_cap_swapped_topology(tmp_path) -> _Topology:
    topo = _Topology(tmp_path, cooldown_until=PAST)
    topo.write_runtime_json(topo.fallback, started_at=SWAP_STARTED)
    topo.open_planned_quota_barrier()
    return topo


def test_t6496_expired_cap_with_codex_started_after_barrier_closes_and_consume_succeeds(tmp_path):
    topo = _expired_cap_swapped_topology(tmp_path)
    code, out, ensured = topo.consume(viable=_selecting(topo, []))
    assert code == 0, out
    assert "claude/primary" not in ensured  # the outgoing primary is never ensure_runtime'd
    assert out[-1]["binding"] is topo.fallback
    state = runtime_controller.transition_state(topo.persona, state_root=tmp_path)
    assert (state["phase"], state["fallback_active"], state["runtime_reconciled"]) == ("completed", True, True)
    assert state["reconciliation_reason"] == "stale-planned-swap-landed-after-cap-expiry"
    assert state["reconciled_live_runtime"] == "codex/fallback"


def _second_fire_swap_spy():
    return mock.patch.object(runtime_controller, "planned_swap")


def test_t6496_next_fire_usable_primary_reaches_quota_reset_return(tmp_path):
    """The close hands off to the probe-gated return: a USABLE primary probe on the next fire makes
    consume call planned_swap toward the primary with trigger=quota-reset."""
    topo = _expired_cap_swapped_topology(tmp_path)
    code, out, _ = topo.consume(viable=_selecting(topo, []))
    assert code == 0, out
    closed = topo.transition_bytes()
    evidence = {"usability_verdict": "usable", "primary_profile": "claude/primary"}
    probed: list = []

    def usable(primary, **kwargs):
        probed.append(runtime_controller._runtime_ref(primary))
        return evidence

    with _second_fire_swap_spy() as swap:
        code, out, _ = topo.consume(viable=_selecting(topo, []), recovery=usable)
    assert code == 0, out
    assert probed == ["claude/primary"]
    assert swap.call_count == 1
    assert swap.call_args.args[1] is topo.primary
    assert swap.call_args.kwargs["trigger"] == "quota-reset"
    assert swap.call_args.kwargs["quota_evidence"] == evidence
    assert topo.transition_bytes() == closed  # planned_swap is the only writer, and it is stubbed


def test_t6496_next_fire_unusable_primary_probe_stays_on_codex(tmp_path):
    """A late provider reset: the REAL primary_recovery_evidence reads an unusable probe verdict, so
    the seat stays on codex with no swap and no failure."""
    topo = _expired_cap_swapped_topology(tmp_path)
    code, out, _ = topo.consume(viable=_selecting(topo, []))
    assert code == 0, out
    closed = topo.transition_bytes()
    probes: list = []

    def unusable(binding, **kwargs):
        probes.append(runtime_controller._runtime_ref(binding))
        return SimpleNamespace(verdict="unusable", source="test", observed_at=None, evidence={})

    def real_recovery(primary, **kwargs):
        return real_primary_recovery_evidence(primary, **kwargs)

    real_primary_recovery_evidence = persona_bringup.primary_recovery_evidence
    with _second_fire_swap_spy() as swap, mock.patch.object(
        persona_bringup.subscription_usability, "probe_usability", side_effect=unusable
    ):
        code, out, ensured = topo.consume(viable=_selecting(topo, []), recovery=real_recovery)
    assert code == 0, out
    assert probes == ["claude/primary"]  # the gate really consulted the primary
    swap.assert_not_called()
    assert out[-1]["binding"] is topo.fallback
    assert out[-1]["consume"]["mode"] == "interactive-wake"
    assert topo.transition_bytes() == closed
    state = runtime_controller.transition_state(topo.persona, state_root=tmp_path)
    assert (state["phase"], state["fallback_active"]) == ("completed", True)
