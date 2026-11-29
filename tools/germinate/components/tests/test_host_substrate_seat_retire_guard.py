"""T-6622 (Recovery D15 ruling E): the per-seat retire is fed a real, freshly re-read ``active:`` observation.

The plan stays ``[linger.disable, account.retire]`` and issues NO mutating argv; the handler's
``_retire_guard`` waits (injected clock and sleep, no real sleeping) between the two at execute only.
Everything runs over the simulated port and a scripted runner: no real account, unit, linger flag or bus.
"""

from __future__ import annotations

import pytest

from tools._organ_lifecycle import CommandResult
from tools.germinate.components.tests import test_host_substrate_component as HS
from tools.germinate.components.tests import test_host_substrate_seat_retire as RETIRE
from tools.germinate.components.tests import test_host_substrate_seat_unretire as UNRETIRE
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.host_substrate import ports as P
from tools.germinate.host_substrate import seat_active as S

CID, SEAT, ACCT = "host-substrate", "seat-newseat", "newseat"
LOGIN, PS = P.observe_argv(f"active:{ACCT}")
SURV = P.survivors_argv(ACCT)
GROUP = "0::/user.slice/user-3500.slice/session-3.scope"
READ_ONLY = {tuple(LOGIN), tuple(PS), tuple(SURV)}


class Clock:
    def __init__(self):
        self.now, self.slept = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class SeatRunner:
    """A scripted read-only host. ``states``: one of live/quiet/error per observation (the last one repeats).
    Every call is recorded in the shared ``events`` list next to the port writes, so ordering is provable."""

    def __init__(self, states, events, *, survivors_fail=False):
        self.states, self.events, self.calls, self.survivors_fail = list(states), events, [], survivors_fail
        self.cur = "quiet"

    def run(self, argv, **_kw):
        argv = list(argv)
        self.calls.append(tuple(argv))
        if argv == LOGIN:
            self.cur = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            self.events.append(f"observe:{self.cur}")
            return CommandResult(3, "", "bus down") if self.cur == "error" else CommandResult(0, "offline\n", "")
        if argv == PS:
            return CommandResult(0, "  1 systemd\n" + ("  9 python3\n" if self.cur == "live" else ""), "")
        if argv == SURV:
            if self.survivors_fail:
                raise OSError("ps gone")
            return CommandResult(0, f"  1 systemd 0::/user.slice/user-3500.slice/user@3500.service/init.scope\n"
                                    f"  9 python3 {GROUP}\n", "")
        raise AssertionError(f"unexpected (possibly mutating) argv: {argv}")


def _mutating(calls):
    return [c for c in calls if c not in READ_ONLY]


def _setup(tmp_path, states, *, linger=True, doc=None, survivors_fail=False):
    """An engine over the simulated host with the seat's observer installed; port writes are logged."""

    eng = RETIRE._eng(tmp_path, doc or RETIRE._doc(), active=None)
    if not linger:
        subjects = HS._subjects(eng)
        subjects.pop("linger:newseat")
        HS._seed(eng, subjects)
    handler = eng.backend.handler("account.ensure")
    events, clock = [], Clock()
    runner = SeatRunner(states, events, survivors_fail=survivors_fail)
    S.install(handler, runner, ACCT)
    handler.guard_clock, handler.guard_sleep = clock, clock.sleep
    real_put = handler.port.put
    handler.port.put = lambda subject, value: (events.append(f"put:{subject}"), real_put(subject, value))[1]
    return eng, handler, runner, clock, events


def _plan(eng):
    return eng.plan("remove", "system", CID, desired={"seat_scope": SEAT})


def _apply(eng, plan):
    return eng.apply("remove", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
                     accept_gates=frozenset())


def test_plan_issues_zero_mutating_argv_and_writes_nothing_whatever_the_observation_says(tmp_path):
    for name, state in (("live", "live"), ("quiet", "quiet")):
        eng, handler, runner, _clock, events = _setup(tmp_path / name, [state])
        before = HS._subjects(eng)
        ops = _plan(eng).nodes[0].operations
        assert [op.kind for op in ops] == ["linger.disable", "account.retire"]
        assert runner.calls and _mutating(runner.calls) == []  # observation only
        assert not [e for e in events if e.startswith("put:")]
        assert HS._subjects(eng) == before
        assert handler.last_seat_observation == {"active:newseat": state == "live"}  # the plan-time record


def test_the_purity_detector_catches_a_mutating_observer():
    """The negative control for the zero-mutation test, as a test: a runner call outside the read-only set shows up."""

    assert _mutating([tuple(LOGIN), (P.LOGINCTL, "disable-linger", ACCT)]) == [(P.LOGINCTL, "disable-linger", ACCT)]


@pytest.mark.parametrize("states", [["error"]])
def test_plan_refuses_when_the_account_cannot_be_observed(tmp_path, states):
    eng, *_ = _setup(tmp_path, states)
    with pytest.raises(EngineRefusal, match="seat-account-still-active.*could not ask"):
        _plan(eng)


def test_plan_refuses_with_no_observation_at_all(tmp_path):
    eng = RETIRE._eng(tmp_path, RETIRE._doc(), active=None)
    with pytest.raises(EngineRefusal, match="could not ask"):
        _plan(eng)


def test_guard_ordering_linger_disable_then_observe_polls_then_account_retire(tmp_path):
    eng, _h, runner, clock, events = _setup(tmp_path, ["live", "live", "live", "quiet"])
    plan = _plan(eng)
    events.clear()
    [outcome] = _apply(eng, plan)
    assert outcome.state == "SATISFIED"
    writes = [e for e in events if e.startswith("put:")]
    assert writes == ["put:linger:newseat", "put:passwd:newseat"]
    first_retire, linger = events.index("put:passwd:newseat"), events.index("put:linger:newseat")
    between = [i for i, e in enumerate(events) if e.startswith("observe:") and linger < i < first_retire]
    assert len(between) == 2 and events[first_retire - 1] == "observe:quiet"  # guard polls: live, then quiet
    assert _mutating(runner.calls) == []


def test_guard_returns_on_the_first_poll_when_already_quiet(tmp_path):
    eng, _h, _r, clock, events = _setup(tmp_path, ["live", "quiet"])  # live at plan, quiet at the guard
    plan = _plan(eng)
    [outcome] = _apply(eng, plan)
    assert outcome.state == "SATISFIED" and clock.slept == []


def test_guard_waits_in_five_second_steps_and_returns_on_a_later_quiet(tmp_path):
    # plan read, apply replan read, then the guard: live, live, quiet
    eng, _h, _r, clock, _events = _setup(tmp_path, ["live", "live", "live", "live", "quiet"])
    plan = _plan(eng)
    [outcome] = _apply(eng, plan)
    assert outcome.state == "SATISFIED" and clock.slept == [5, 5] and clock.now == 10


def _claim(eng):
    from tools.germinate.planner_sandbox.admission import coordinator

    return coordinator.read_claim(eng.backend.gates_root, "sim", CID)


def test_the_retire_plan_ops_opt_in_to_rollback_on_halt(tmp_path):
    eng, *_ = _setup(tmp_path, ["live"])
    ops = _plan(eng).nodes[0].operations
    assert [op.kind for op in ops] == ["linger.disable", "account.retire"]
    assert all(op.rollback_on_halt is True for op in ops)
    # Un-retire checks quiet at each op, so a refusal after account.ensure must also roll back.
    unretire_eng, _runner = _unretire(tmp_path / "u", "quiet")
    assert all(op.rollback_on_halt for op in unretire_eng.plan("configure", "system", CID,
                                                                desired={"seat_scope": SEAT}).nodes[0].operations)


def test_guard_refuses_at_the_sixty_second_bound_naming_survivors_and_the_run_rolls_back_by_itself(tmp_path):
    eng, handler, runner, clock, _events = _setup(tmp_path, ["live"])
    before = HS._subjects(eng)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal) as info:
        _apply(eng, plan)
    msg = info.value.message
    assert "seat-account-still-active" in msg and "still live after 60s" in msg
    assert "9 python3 " + GROUP in msg  # pid comm cgroup of the survivor
    assert "rolled back automatically" in msg and "stays applied" not in msg
    assert "python3 -m tools.germinate rollback --run" in msg  # the manual fallback is named
    assert "rollback_on_halt: ROLLED_BACK" in msg  # the engine's own outcome text
    assert clock.slept == [5] * 12 and clock.now == 60
    assert HS._subjects(eng) == before  # linger restored by enable-linger; nothing else moved; no hand rollback
    assert _claim(eng) is None  # the auto-rolled-back run no longer holds the component claim
    assert _mutating(runner.calls) == []


def test_guard_refuses_at_once_on_could_not_ask_mid_wait(tmp_path):
    eng, _h, _r, clock, _events = _setup(tmp_path, ["live", "live", "live", "error"])
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="could not ask"):
        _apply(eng, plan)
    assert clock.slept == [5]  # one wait, then the failed read ended it; never "keep waiting"
    assert HS._subjects(eng)["passwd:newseat"]["locked"] is False


def test_a_failing_survivor_read_neither_masks_nor_flips_the_refusal(tmp_path):
    eng, *_ = _setup(tmp_path, ["live"], survivors_fail=True)
    plan = _plan(eng)
    with pytest.raises(EngineRefusal) as info:
        _apply(eng, plan)
    assert "still live after 60s" in info.value.message and "could not be listed" in info.value.message
    assert HS._subjects(eng)["passwd:newseat"]["locked"] is False


def test_a_fragment_without_linger_is_still_guarded_before_account_retire(tmp_path):
    eng, _h, _r, clock, events = _setup(tmp_path, ["live"], linger=False)
    plan = _plan(eng)
    assert [op.kind for op in plan.nodes[0].operations] == ["account.retire"]
    with pytest.raises(EngineRefusal, match="still live after 60s"):
        _apply(eng, plan)
    assert clock.now == 60 and HS._subjects(eng)["passwd:newseat"]["locked"] is False


def test_the_observation_is_re_read_not_stored_quiet_at_plan_live_at_actuation_refuses(tmp_path):
    eng, _h, runner, clock, _events = _setup(tmp_path, ["quiet", "quiet", "live"])
    plan = _plan(eng)
    with pytest.raises(EngineRefusal, match="still live after 60s"):
        _apply(eng, plan)
    assert HS._subjects(eng)["passwd:newseat"]["locked"] is False and clock.now == 60


def test_an_observer_that_raises_inside_the_guard_refuses(tmp_path):
    """The observer fails only once linger.disable has run, i.e. from the call that lands inside _retire_guard."""

    eng, handler, _r, _clock, _events = _setup(tmp_path, ["quiet"])
    before = HS._subjects(eng)
    plan = _plan(eng)
    real, entered = handler.seat_observer, []

    def observer():
        if handler.port.get("linger:newseat") is None:  # linger.disable has executed: we are inside the guard
            entered.append(True)
            raise RuntimeError("runner died")
        return real()

    handler.seat_observer = observer
    with pytest.raises(EngineRefusal, match="could not ask"):
        _apply(eng, plan)
    assert entered  # the guard really called it
    assert HS._subjects(eng) == before  # refused before account.retire; linger restored automatically


def test_the_guard_does_not_run_in_preflight(tmp_path):
    """The standalone preflight verb must never wait: it runs before linger.disable could have taken effect."""

    eng, _h, _r, clock, _events = _setup(tmp_path, ["live"])
    plan = _plan(eng)
    eng.preflight("remove", "system", CID, desired={"seat_scope": SEAT}, plan_digest=plan.digest)
    assert clock.slept == []


# --- un-retire: the same seam, observe only (no prep, no wait) -----------------------------------------


def _unretire(tmp_path, state):
    eng = UNRETIRE._engine(tmp_path, active=None)
    handler = eng.backend.handler("account.ensure")
    events = []
    runner = SeatRunner([state], events)
    S.install(handler, runner, ACCT)
    return eng, runner


def test_unretire_refuses_on_an_observed_live_seat_through_the_real_engine(tmp_path):
    eng, runner = _unretire(tmp_path, "live")
    with pytest.raises(EngineRefusal, match="seat-account-still-active"):
        eng.plan("configure", "system", CID, desired={"seat_scope": SEAT})
    assert _mutating(runner.calls) == []


def test_unretire_plans_on_an_observed_quiet_seat_and_the_guard_rereads(tmp_path):
    eng, runner = _unretire(tmp_path, "quiet")
    plan = eng.plan("configure", "system", CID, desired={"seat_scope": SEAT})
    assert [op.kind for op in plan.nodes[0].operations] == ["account.ensure", "linger.enable"]
    runner.states = ["live"]  # the seat came back between plan and apply
    with pytest.raises(EngineRefusal, match="seat-account-still-active"):
        eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
                  accept_gates=frozenset({UNRETIRE.GATE}))
    assert HS._subjects(eng)["passwd:newseat"]["locked"] is True


def test_unretire_live_after_unlock_rolls_back_to_the_exact_pre_run_state(tmp_path):
    eng, _runner = _unretire(tmp_path, "quiet")
    handler = eng.backend.handler("account.ensure")
    before = HS._subjects(eng)
    plan = eng.plan("configure", "system", CID, desired={"seat_scope": SEAT})

    def live_only_after_unlock():
        unlocked = handler.port.get("passwd:newseat")["locked"] is False
        return {"active:newseat": unlocked}

    handler.seat_observer = live_only_after_unlock
    with pytest.raises(EngineRefusal) as info:
        eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"seat_scope": SEAT},
                  accept_gates=frozenset({UNRETIRE.GATE}))

    assert "seat-account-still-active" in info.value.message
    assert info.value.message.endswith("; rollback_on_halt: ROLLED_BACK")
    assert HS._subjects(eng) == before
    assert _claim(eng) is None
