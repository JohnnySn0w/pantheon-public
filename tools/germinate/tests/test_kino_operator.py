"""T-6587 PR-2: the operator-only entry ``tools/germinate/kino_operator.py`` (L10). DARK.

Usage rules are checked with no engine, runner or I/O (each usage test makes the factories fail if reached);
the dark refusal goes through the REAL engine and factory with a recording runner that must see zero calls; the
plan-then-apply flow is checked against a recording fake engine and once end to end over the sandboxed world.
"""

from __future__ import annotations

import io
import json
import re
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.germinate import kino_operator as OP
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.tests.kino_live_harness import World

A, B = "a" * 40, "b" * 40
DIGEST = "sha256:" + "0123456789abcdef" * 4


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "deploy.lock"))
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT", "PANTHEON_PWA_AUTODEPLOY_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def _unreachable(*_a, **_k):
    raise AssertionError("a usage error must be reported before any runner or engine is built")


def _run(argv, **kw):
    out = io.StringIO()
    kw.setdefault("runner_factory", _unreachable)
    kw.setdefault("engine_factory", _unreachable)
    return OP.main(argv, out=out, **kw), out.getvalue()


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["update", "--from-rev", A, "--to-rev", B], "--live is required"),
        (["observe"], "--live is required"),
        (["rollback", "--run", "R1", "--accept-gates"], "--live is required"),
        (["update", "--live"], "40-hex"),
        (["update", "--live", "--from-rev", A], "40-hex"),
        (["update", "--live", "--from-rev", A[:10], "--to-rev", B], "40-hex"),
        (["update", "--live", "--from-rev", A, "--to-rev", B, "--confirm-plan", DIGEST], "explicit --accept-gates"),
        (["update", "--live", "--from-rev", A, "--to-rev", B, "--accept-gates"], "only applies with --confirm-plan"),
        (["update", "--live", "--from-rev", A, "--to-rev", B, "--confirm-plan", "sha256:abc", "--accept-gates"], "sha256:<64 hex>"),
        (["update", "--live", "--from-rev", A, "--to-rev", B, "--confirm-plan", "x" * 71, "--accept-gates"], "sha256:<64 hex>"),
        (["attest", "--live", "--from-rev", A], "attest takes no"),
        (["attest", "--live", "--run", "R1"], "takes no --run"),
        (["observe", "--live", "--confirm-plan", DIGEST], "observe takes no"),
        (["observe", "--live", "--accept-gates"], "observe takes no"),
        (["rollback", "--live", "--accept-gates"], "rollback needs --run"),
        (["rollback", "--live", "--run", "bad run!", "--accept-gates"], "rollback needs --run"),
        (["rollback", "--live", "--run", "R1"], "explicit --accept-gates"),
        (["rollback", "--live", "--run", "R1", "--accept-gates", "--from-rev", A], "rollback takes no"),
    ],
)
def test_usage_errors_exit_2_before_anything_is_built(argv, why, capsys):
    rc, out = _run(argv)
    assert rc == 2 and out == ""
    assert why in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["remove", "--live"], ["destroy", "--live"], ["update", "--live", "--bogus"]])
def test_unknown_legs_and_flags_are_argparse_usage_errors(argv, capsys):
    rc, _out = _run(argv)
    assert rc == 2 and "usage:" in capsys.readouterr().err


def test_there_is_no_remove_leg_and_no_hold_release_here():
    assert OP.LEGS == ("observe", "attest", "update", "rollback")
    text = Path(OP.__file__).read_text(encoding="utf-8")
    assert "--clear-hold" not in text.replace("``--clear-hold", "")  # K2 stays AD's own flag; this module only mentions it in prose


class _Runner:
    def __init__(self):
        self.calls = []

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        raise AssertionError(f"the dark gate must refuse before any command: {argv}")


@pytest.mark.parametrize(
    "argv",
    [
        ["observe", "--live"],
        ["attest", "--live"],
        ["update", "--live", "--from-rev", A, "--to-rev", B],
        ["update", "--live", "--from-rev", A, "--to-rev", B, "--confirm-plan", DIGEST, "--accept-gates"],
        ["rollback", "--live", "--run", "R1", "--accept-gates"],
    ],
)
def test_while_dark_every_leg_refuses_with_the_pin_code_and_runs_nothing(argv, capsys):
    runner = _Runner()
    out = io.StringIO()
    rc = OP.main(argv, out=out, runner_factory=lambda: runner, engine_factory=lambda a, r, o: OP._default_engine(SimpleNamespace(repo_root=None), r, o))
    err = capsys.readouterr().err
    assert rc == 1 and out.getvalue() == "" and re.search(r"^refused: kino-pin-disabled: .*disabled", err, re.M)
    assert runner.calls == []


# --- plan, then apply ----------------------------------------------------------------------------------------


class _FakeEngine:
    def __init__(self):
        self.calls = []
        self.backend = SimpleNamespace(observe=self._observe)
        self.refuse = None

    def _observe(self, component, scope, kinds):
        self.calls.append(("observe", component, scope, tuple(sorted(kinds))))
        return {"kino-organ": {"service": {"active": True}}}

    def plan(self, leg, scope, system, *, source_revs=None):
        self.calls.append(("plan", leg, scope, system, source_revs))
        op = SimpleNamespace(operation_id="op-1", kind="kino.update-deploy", gate="kino-redeploy")
        return SimpleNamespace(digest=DIGEST, nodes=[SimpleNamespace(operations=[op])])

    def apply(self, leg, scope, system, *, plan_digest, accept_gates, source_revs=None):
        self.calls.append(("apply", leg, scope, system, plan_digest, accept_gates, source_revs))
        if self.refuse:
            raise EngineRefusal(*self.refuse)
        return [SimpleNamespace(state="SATISFIED")]

    def rollback(self, run_id):
        self.calls.append(("rollback", run_id))
        return SimpleNamespace(state="ROLLED_BACK", run_id=run_id)


def _with_engine(argv, engine=None):
    engine = engine or _FakeEngine()
    rc, out = _run(argv, runner_factory=lambda: "runner", engine_factory=lambda a, r, o: engine)
    return rc, out, engine


def test_observe_prints_the_live_observation_and_changes_nothing():
    rc, out, eng = _with_engine(["observe", "--live"])
    assert rc == 0 and json.loads(out) == {"result": {"kino-organ": {"service": {"active": True}}}}
    assert eng.calls == [("observe", "kino", "system", ("kino.adopt-attest", "kino.update-advance", "kino.update-deploy", "kino.update-gate"))]


def test_update_without_a_confirm_prints_the_plan_and_applies_nothing():
    rc, out, eng = _with_engine(["update", "--live", "--from-rev", A, "--to-rev", B])
    result = json.loads(out)["result"]
    assert rc == 0 and result["plan_digest"] == DIGEST and result["operations"] == [{"id": "op-1", "kind": "kino.update-deploy", "gate": "kino-redeploy"}]
    assert "--confirm-plan" in result["next"]
    assert eng.calls == [("plan", "update", "system", "kino", (A, B))]


def test_update_apply_passes_the_digest_through_to_the_engine_check_and_accepts_all_gates_when_bare():
    rc, out, eng = _with_engine(["update", "--live", "--from-rev", A, "--to-rev", B, "--confirm-plan", DIGEST, "--accept-gates"])
    assert rc == 0 and json.loads(out) == {"result": [{"state": "SATISFIED"}]}
    assert eng.calls == [("apply", "update", "system", "kino", DIGEST, frozenset(), (A, B))]  # the engine re-plans and compares


def test_named_gates_are_passed_as_a_set_and_attest_maps_to_the_install_leg():
    rc, _out, eng = _with_engine(["attest", "--live", "--confirm-plan", DIGEST, "--accept-gates", "kino-adopt"])
    assert rc == 0 and eng.calls == [("apply", "install", "system", "kino", DIGEST, frozenset({"kino-adopt"}), None)]
    rc, _out, eng = _with_engine(["attest", "--live"])
    assert rc == 0 and eng.calls == [("plan", "install", "system", "kino", None)]


def test_rollback_runs_the_engines_receipt_anchored_undo_for_the_named_run():
    rc, out, eng = _with_engine(["rollback", "--live", "--run", "R1", "--accept-gates"])
    assert rc == 0 and json.loads(out)["result"] == {"state": "ROLLED_BACK", "run_id": "R1"} and eng.calls == [("rollback", "R1")]


def test_an_engine_refusal_is_a_typed_exit_1(capsys):
    eng = _FakeEngine()
    eng.refuse = ("gate-unanswered", "operator gate kino-redeploy needs --accept-gates")
    rc, out, _eng = _with_engine(["update", "--live", "--from-rev", A, "--to-rev", B, "--confirm-plan", DIGEST, "--accept-gates"], eng)
    assert rc == 1 and out == "" and "refused: gate-unanswered: operator gate kino-redeploy" in capsys.readouterr().err


def test_running_the_file_as_main_refuses_unless_the_interpreter_is_isolated(monkeypatch, capsys):
    real = sys.flags

    class _NotIsolated:  # everything real except the one flag the guard reads
        def __getattr__(self, name):
            return 0 if name == "isolated" else getattr(real, name)

    monkeypatch.setattr(sys, "flags", _NotIsolated())
    monkeypatch.setattr(sys, "argv", ["kino_operator.py", "observe", "--live"])
    with pytest.raises(SystemExit) as info:
        runpy.run_path(OP.__file__, run_name="__main__")
    assert info.value.code == 2 and "not-isolated" in capsys.readouterr().err


# --- end to end over the sandboxed world ----------------------------------------------------------------------


def test_operator_plan_then_apply_end_to_end_over_the_sandbox(tmp_path, monkeypatch):
    world = World(tmp_path / "w", monkeypatch)
    a, b, _c = world.shas
    world.adapter.authorized = b
    kw = dict(runner_factory=lambda: world.runner, engine_factory=lambda args, runner, out: world.live_engine(monkeypatch, echo=out))
    out = io.StringIO()
    assert OP.main(["update", "--live", "--from-rev", a, "--to-rev", b], out=out, **kw) == 0
    digest = json.loads(out.getvalue().strip().splitlines()[-1])["result"]["plan_digest"]
    assert world.head() == a and world.last_sha() == a  # the plan step changed nothing
    out = io.StringIO()
    assert OP.main(["update", "--live", "--from-rev", a, "--to-rev", b, "--confirm-plan", digest, "--accept-gates"], out=out, **kw) == 0
    assert world.deployed_version() == "B" and world.last_sha() == b and world.marker() is None
    out = io.StringIO()
    assert OP.main(["observe", "--live"], out=out, **kw) == 0
    observed = json.loads(out.getvalue())["result"]["kino-organ"]
    assert observed["deploy"]["sha"] == b and observed["checkout"]["head"] == b and observed["rollback_hold"] is None
    world.assert_clean()


def test_operator_rollback_of_a_halted_run_end_to_end(tmp_path, monkeypatch, capsys):
    """A halt with rollback_on_halt already rolled back; the operator's `rollback --run` then reports it is terminal."""

    world = World(tmp_path / "w", monkeypatch)
    a, b, _c = world.shas
    world.adapter.authorized = b
    kw = dict(runner_factory=lambda: world.runner, engine_factory=lambda args, runner, out: world.live_engine(monkeypatch, echo=out))
    out = io.StringIO()
    OP.main(["update", "--live", "--from-rev", a, "--to-rev", b], out=out, **kw)
    digest = json.loads(out.getvalue().strip().splitlines()[-1])["result"]["plan_digest"]
    world.service.restart_fails = {1}
    out = io.StringIO()
    rc = OP.main(["update", "--live", "--from-rev", a, "--to-rev", b, "--confirm-plan", digest, "--accept-gates"], out=out, **kw)
    err = capsys.readouterr().err
    assert rc == 1 and "refused: halted:" in err and "ROLLED_BACK" in err
    assert world.marker().startswith(f"rolled-back-from={b} to={a} at=") and world.deployed_version() == "A"
    world.assert_clean()
