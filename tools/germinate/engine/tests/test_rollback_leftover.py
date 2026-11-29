"""T-6805: a rollback that deliberately leaves an effect behind states it (P4: no hidden deviation).

A handler's rollback_intent may carry a ``leftover`` marker in ``before`` (a canonical-JSON string,
like every other ``before`` value): the declared effect its no-op inverse leaves on the host. The
engine, generically, validates the marker BEFORE actuating the inverse (malformed fails closed to
ROLLBACK_INCOMPLETE), and after the inverse succeeds states it in the transcript:
``op.rolled_back`` carries ``preimage_restored: false`` + the leftover, and ``rollback.complete``
carries ``leftovers``. A run with no marker emits exactly the events it always did. The terminal
state stays ROLLED_BACK (a never-delete inverse can never be finished by a retry)."""

from __future__ import annotations

import json

import pytest

from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.admission import coordinator

HANDLERS_SRC = '''
import json
from tools.persona_installer import MutationRecord, OperationEvidence, OperationFailed, PreflightResult

LEFTOVER = {"path": "/p", "owner": "o", "group": "g", "mode": "0750", "reason": "persistent, E34"}
VARIANTS = {
    "valid": json.dumps(LEFTOVER, sort_keys=True),
    "nonstr-value": LEFTOVER,
    "bad-json": "{not json",
    "non-dict": json.dumps(["a", "b"]),
    "missing-key": json.dumps({k: v for k, v in LEFTOVER.items() if k != "reason"}),
    "extra-key": json.dumps({**LEFTOVER, "x": "y"}),
    "nonstr-field": json.dumps({**LEFTOVER, "mode": 750}),
}


class FlagHandler:
    name = "flag-sim"
    kinds = frozenset({"flag.set"})

    def __init__(self):
        self.flag = "off"

    def observe(self, component, scope):
        return {"flag": self.flag}

    def preflight(self, op):
        return PreflightResult(True, "ok", "simulated flag")

    def rollback_intent(self, op):
        before = {"flag": self.flag}
        variant = op.desired["variant"]
        if variant != "none":
            before["leftover"] = VARIANTS[variant.removesuffix("@idle")]
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, "on")

    def execute(self, op):
        mutation = self.rollback_intent(op)
        if not op.desired["variant"].endswith("@idle"):
            self.flag = "on"
        raise OperationFailed("flag stuck")

    def verify_operation(self, op):
        return OperationEvidence(op.operation_id, op.layer, op.kind, self.flag == "on", "flag check")

    def can_rollback(self, m):
        if self.flag == m.before["flag"]:
            return PreflightResult(True, "not-applied", "at preimage")
        return PreflightResult(True, "owned", "")

    def rollback_mutation(self, m):
        self.flag = m.before["flag"]

    def dump_state(self):
        return {"flag": self.flag}

    def load_state(self, state):
        self.flag = state.get("flag", "off")


HANDLERS = [FlagHandler()]
OP_KINDS = {"flag.set": ("repo.local", "seat")}
'''

PLANNER_SRC = '''
def plan_install(request):
    return [{
        "operation_id": "flag-1", "layer": 1, "kind": "flag.set", "target": "flag",
        "precondition": {}, "desired": {"variant": request["desired"].get("variant", "none")},
        "inverse": None, "privilege": "seat", "owner": "owner-1", "provenance": {},
        "crash_contract": "write-ahead-inverse-durable", "side_effect_free": False,
    }]
'''

CID = "comp-l"
LEFTOVER = {"path": "/p", "owner": "o", "group": "g", "mode": "0750", "reason": "persistent, E34"}
BAD = ["nonstr-value", "bad-json", "non-dict", "missing-key", "extra-key", "nonstr-field"]
STANDARD_KEYS = {"event", "op_id"}  # plus whatever the Transcript stamps (checked as a subset below)


def _engine(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    H.write_contract(repo, CID, planner_src=PLANNER_SRC, privilege={"seat": ["flag.set"]}, legs={"install": "plan_install"},
                     desired_schema={"variant": {"enum": ["none", "valid", "valid@idle", "bad-json@idle", *BAD], "default": "none"}})
    digest = H.write_handlers(repo, CID, HANDLERS_SRC)
    H.make_checkout(repo, [H.row(CID, digest)])
    return H.engine(tmp_path, repo)


def _halt(eng, variant):
    desired = {"variant": variant}
    plan = eng.plan("install", "system", CID, desired=desired)
    with pytest.raises(EngineRefusal) as info:
        eng.apply("install", "system", CID, plan_digest=plan.digest, desired=desired)
    assert info.value.code == "halted"
    return coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def _events(eng, run_id):
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        return [e for e in (json.loads(line) for line in handle.read_transcript()) if isinstance(e, dict)]


def _flag(eng):
    return eng.backend.handler("flag.set").flag


def test_rollback_states_a_declared_leftover_in_the_transcript(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert rolled["op_id"] == "flag-1" and rolled["preimage_restored"] is False and rolled["leftover"] == LEFTOVER
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert done["leftovers"] == [{"op_id": "flag-1", **LEFTOVER}]
    assert _flag(eng) == "off"  # the inverse itself still ran


def test_a_rollback_with_no_leftover_emits_exactly_the_events_it_always_did(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "none")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert "leftover" not in rolled and "preimage_restored" not in rolled
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert "leftovers" not in done


@pytest.mark.parametrize("variant", BAD)
def test_malformed_leftover_fails_closed(tmp_path, variant):
    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    events = _events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.failed"]
    assert not [e for e in events if e["event"] == "op.rolled_back"]
    assert not [e for e in events if e["event"] == "rollback.complete"]
    assert _flag(eng) == "on"  # validated BEFORE actuation: the inverse never ran
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        assert handle.read_record()["state"] == "ROLLBACK_INCOMPLETE"


def test_a_malformed_marker_on_an_op_still_at_its_preimage_is_skipped_not_failed(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "bad-json@idle")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.skipped"]
    assert not [e for e in events if e["event"] in ("op.rollback.failed", "op.rolled_back")]


def test_a_not_applied_op_does_not_claim_its_leftover(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid@idle")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.skipped"]
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert "leftovers" not in done
