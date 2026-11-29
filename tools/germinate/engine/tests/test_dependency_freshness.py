"""T-5954: a dependency's install only satisfies a dependant while it still stands under the dependency's CURRENT
contract digest and no later remove has (even half) undone it (ORG-080 D-AA; P1)."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat

import pytest

from tools.germinate.engine import executor as EX
from tools.germinate.engine import run_state as RSM
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H

DEP_OPS = {
    "install": [H.dir_op("d-1", "/srv/root-thing")],
    "configure": [H.dir_op("d-c", "/srv/root-config")],
    "remove": [H.dir_op("d-r", "/srv/root-thing")],
}
DEP_OPS_V2 = {"install": [H.dir_op("d-1", "/srv/root-thing-v2")], "remove": [H.dir_op("d-r", "/srv/root-thing-v2")]}
DEP_LEGS = {"install": "plan_install", "configure": "plan_configure", "remove": "plan_remove"}
USER_OPS = {"install": [H.dir_op("u-1", "/srv/seat-thing")]}
SEAT = "seat-alice"


def _rig(tmp_path, *, pinned=True, **engine_kwargs):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, dep_digest = H.write_contract(
        repo,
        "dep-root",
        ops=DEP_OPS,
        scopes=["system"],
        legs=DEP_LEGS,
    )
    _p, user_digest = H.write_contract(repo, "user-seat", ops=USER_OPS, scopes=["seat"], depends_on=["dep-root"])
    H.make_checkout(repo, [H.row("dep-root", dep_digest), H.row("user-seat", user_digest)])
    return repo, H.engine(tmp_path, repo, **engine_kwargs), dep_digest


def _do(eng, leg, scope, cid):
    plan = eng.plan(leg, scope, cid)
    [outcome] = eng.apply(leg, scope, cid, plan_digest=plan.digest)
    return outcome


def _bump_dep(repo):
    """Change the dependency's contract (version 2; the digest covers the YAML only, not planner ops) and re-pin its registry row: a new CURRENT digest."""
    _p, new_digest = H.write_contract(repo, "dep-root", ops=DEP_OPS_V2, scopes=["system"], version=2)
    _p, user_digest = H.write_contract(repo, "user-seat", ops=USER_OPS, scopes=["seat"], depends_on=["dep-root"])
    H.make_checkout(repo, [H.row("dep-root", new_digest), H.row("user-seat", user_digest)])
    return new_digest


def _refusal(eng):
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", SEAT, "user-seat")
    return info.value


def _newest_forward_run(eng):
    candidates = [
        tup
        for tup, record in eng._runs("dep-root")
        if tup.scope == "system"
        and tup.leg in EX.FORWARD_LEGS
        and record["state"] == EX.State.SATISFIED.value
    ]
    return max(candidates, key=lambda tup: tup.run_id)


def _verify_path(eng):
    store = RSM.RunStore(eng.backend.run_state_root("system"), uid=eng.uid)
    return store.root / _newest_forward_run(eng).relpath() / "verify.json"


def _force_remove(eng, monkeypatch, state):
    """Rewrite what the engine READS for dep-root's remove run at system scope to ``state``."""
    real = eng._runs

    def runs(component=None):
        return [(t, {**r, "state": state} if t.component == "dep-root" and t.leg == "remove" else r) for t, r in real(component)]

    monkeypatch.setattr(eng, "_runs", runs)


def test_fresh_install_still_satisfies(tmp_path):
    _repo, eng, _d = _rig(tmp_path)
    assert _do(eng, "install", "system", "dep-root").state == "SATISFIED"
    assert eng.plan("install", SEAT, "user-seat") is not None


def test_a_stale_contract_digest_refuses_dependency_stale(tmp_path):
    repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _bump_dep(repo)
    err = _refusal(eng)
    assert err.code == "dependency-stale" and "dep-root" in err.message


def test_reinstall_under_the_new_digest_satisfies_again(tmp_path):
    repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _bump_dep(repo)
    _do(eng, "install", "system", "dep-root")
    assert eng.plan("install", SEAT, "user-seat") is not None


def test_newest_install_binds_not_any_matching_old_one(tmp_path):
    """C2: install A (digest X), install B (digest Y); the current digest is X again -> stale."""
    repo, eng, x = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")  # under X
    _bump_dep(repo)
    _do(eng, "install", "system", "dep-root")  # under Y
    _p, back = H.write_contract(repo, "dep-root", ops=DEP_OPS, scopes=["system"], legs=DEP_LEGS)
    assert back == x
    _p, user_digest = H.write_contract(repo, "user-seat", ops=USER_OPS, scopes=["seat"], depends_on=["dep-root"])
    H.make_checkout(repo, [H.row("dep-root", x), H.row("user-seat", user_digest)])
    assert _refusal(eng).code == "dependency-stale"


def test_a_later_satisfied_remove_makes_the_dependency_stale(tmp_path):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "remove", "system", "dep-root")
    assert _refusal(eng).code == "dependency-stale"


@pytest.mark.parametrize("state", ["SATISFIED", "HALTED", "ROLLBACK_INCOMPLETE", "ACTIVE", "PENDING", "ROLLING_BACK"])
def test_any_later_remove_not_rolled_back_is_stale(tmp_path, monkeypatch, state):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "remove", "system", "dep-root")
    _force_remove(eng, monkeypatch, state)
    assert _refusal(eng).code == "dependency-stale"


def test_a_rolled_back_remove_is_not_stale(tmp_path, monkeypatch):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "remove", "system", "dep-root")
    _force_remove(eng, monkeypatch, "ROLLED_BACK")
    assert eng.plan("install", SEAT, "user-seat") is not None


def test_a_reinstall_after_the_remove_satisfies(tmp_path):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "remove", "system", "dep-root")
    _do(eng, "install", "system", "dep-root")
    assert eng.plan("install", SEAT, "user-seat") is not None


def test_a_record_lacking_a_digest_does_not_satisfy(tmp_path, monkeypatch):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    real = RSM.RunHandle.read_plan

    def no_digest(self):
        plan = real(self)
        plan["node"] = {k: v for k, v in plan["node"].items() if k != "contract_digest"}
        return plan

    monkeypatch.setattr(RSM.RunHandle, "read_plan", no_digest)
    assert _refusal(eng).code == "dependency-stale"


def test_never_installed_keeps_the_existing_code(tmp_path):
    _repo, eng, _d = _rig(tmp_path)
    assert _refusal(eng).code == "dependency-not-installed"


def test_an_unpinned_dependency_binds_ordering_only(tmp_path):
    """Q1: no current digest to bind to, so only the (b) remove-ordering applies."""
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    assert eng._satisfied_install("dep-root", "system", None) is True
    _do(eng, "remove", "system", "dep-root")
    assert eng._satisfied_install("dep-root", "system", None) is False


def _old_satisfied_install(eng, component, scope):
    """The pre-T-5954 predicate, verbatim: any SATISFIED install record in scope."""
    return any(t.leg == "install" and t.scope == scope and rec["state"] == "SATISFIED" for t, rec in eng._runs(component))


def test_differential_fresh_records_agree_with_the_old_predicate(tmp_path):
    repo, eng, dep_digest = _rig(tmp_path)
    assert _old_satisfied_install(eng, "dep-root", "system") is False
    assert eng._satisfied_install("dep-root", "system", dep_digest) is False
    _do(eng, "install", "system", "dep-root")
    assert _old_satisfied_install(eng, "dep-root", "system") is True
    assert eng._satisfied_install("dep-root", "system", dep_digest) is True
    # fresh reinstall: still agree
    _do(eng, "install", "system", "dep-root")
    assert _old_satisfied_install(eng, "dep-root", "system") is eng._satisfied_install("dep-root", "system", dep_digest) is True
    assert EX.State.ROLLED_BACK.value == "ROLLED_BACK"


def _force_newest_install(eng, monkeypatch, state):
    """Rewrite what the engine READS for the NEWEST dep-root install run at system scope."""
    real = eng._runs
    newest = max(t.run_id for t, _r in real("dep-root") if t.leg == "install")

    def runs(component=None):
        return [(t, {**r, "state": state} if t.component == "dep-root" and t.leg == "install" and t.run_id == newest else r) for t, r in real(component)]

    monkeypatch.setattr(eng, "_runs", runs)


@pytest.mark.parametrize("state", [s.value for s in EX.State if s.value not in ("SATISFIED", "ROLLED_BACK")])
def test_a_newer_install_in_any_other_state_is_stale(tmp_path, monkeypatch, state):
    """C4: every State except SATISFIED / ROLLED_BACK (HALTED, ROLLBACK_INCOMPLETE, PARKED, ...)."""
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "install", "system", "dep-root")
    _force_newest_install(eng, monkeypatch, state)
    err = _refusal(eng)
    assert err.code == "dependency-stale" and state in err.message


def test_a_newer_rolled_back_install_leaves_the_dependency_ok(tmp_path, monkeypatch):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "install", "system", "dep-root")
    _force_newest_install(eng, monkeypatch, "ROLLED_BACK")
    assert eng.plan("install", SEAT, "user-seat") is not None


def test_a_later_remove_still_applies_alongside_a_half_install(tmp_path, monkeypatch):
    _repo, eng, _d = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    _do(eng, "install", "system", "dep-root")
    _force_newest_install(eng, monkeypatch, "ROLLED_BACK")  # install side alone would be fine
    _do(eng, "remove", "system", "dep-root")
    err = _refusal(eng)
    assert err.code == "dependency-stale" and "later remove" in err.message


def test_default_off_verify_is_stateless_and_dependency_output_is_unchanged(tmp_path):
    _repo, eng, dep_digest = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")
    before = eng._dependency_standing("dep-root", "system", dep_digest)

    [result] = eng.verify("system", "dep-root")

    assert result["ok"] is True
    assert not _verify_path(eng).exists()
    assert eng._dependency_standing("dep-root", "system", dep_digest) == before


def test_enabled_bound_requires_a_fresh_passing_verify_receipt(tmp_path):
    _repo, eng, dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    now = dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    eng.clock = lambda: now
    _do(eng, "install", "system", "dep-root")

    assert _refusal(eng).code == "dependency-stale"
    [result] = eng.verify("system", "dep-root")
    assert result["ok"] is True
    receipt = json.loads(_verify_path(eng).read_text(encoding="utf-8"))
    assert stat.S_IMODE(_verify_path(eng).stat().st_mode) == 0o600
    assert receipt == {
        "schema": "pantheon-verify-receipt/v1",
        "tuple": _newest_forward_run(eng).to_json_obj(),
        "contract_digest": dep_digest,
        "verified_at": "2026-11-23T12:00:00Z",
        "ok": True,
    }
    assert eng.plan("install", SEAT, "user-seat") is not None


def test_verify_freshness_boundary_is_inclusive_then_expires(tmp_path):
    _repo, eng, _dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    base = dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    eng.clock = lambda: base
    _do(eng, "install", "system", "dep-root")
    eng.verify("system", "dep-root")

    eng.clock = lambda: base + dt.timedelta(seconds=300)
    assert eng.plan("install", SEAT, "user-seat") is not None
    eng.clock = lambda: base + dt.timedelta(seconds=301)
    assert _refusal(eng).code == "dependency-stale"


def test_failed_verify_replaces_a_prior_pass_and_refuses_dependency(tmp_path):
    _repo, eng, _dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    eng.clock = lambda: dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    _do(eng, "install", "system", "dep-root")
    assert eng.verify("system", "dep-root")[0]["ok"] is True

    eng.backend.seed_file("/srv/root-thing", "drift")
    assert eng.verify("system", "dep-root")[0]["ok"] is False
    assert json.loads(_verify_path(eng).read_text(encoding="utf-8"))["ok"] is False
    assert _refusal(eng).code == "dependency-stale"


def test_later_satisfied_forward_run_needs_its_own_verify(tmp_path):
    _repo, eng, _dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    eng.clock = lambda: dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    _do(eng, "install", "system", "dep-root")
    eng.verify("system", "dep-root")
    _do(eng, "configure", "system", "dep-root")

    assert _refusal(eng).code == "dependency-stale"
    eng.verify("system", "dep-root")
    assert eng.plan("install", SEAT, "user-seat") is not None


@pytest.mark.parametrize("bound", [0, -1, True, 1.5, "300"])
def test_verify_freshness_bound_refuses_non_positive_or_non_integer_values(tmp_path, bound):
    repo, _eng, _dep_digest = _rig(tmp_path)
    bad_root = tmp_path / f"bad-{bound!s}"
    bad_root.mkdir()
    with pytest.raises(ValueError, match="dependency_verify_max_age_s"):
        H.engine(bad_root, repo, dependency_verify_max_age_s=bound)


@pytest.mark.parametrize("tamper", ["mode", "symlink"])
def test_verify_receipt_authority_tampering_fails_closed(tmp_path, tamper):
    _repo, eng, _dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    eng.clock = lambda: dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    _do(eng, "install", "system", "dep-root")
    eng.verify("system", "dep-root")
    receipt = _verify_path(eng)
    if tamper == "mode":
        receipt.chmod(0o644)
    else:
        outside = tmp_path / "outside.json"
        outside.write_bytes(receipt.read_bytes())
        receipt.unlink()
        os.symlink(outside, receipt)

    err = _refusal(eng)
    assert err.code == "dependency-stale" and "verify receipt" in err.message


@pytest.mark.parametrize("tamper", ["digest", "future", "tuple", "unknown-field", "non-bool-ok"])
def test_verify_receipt_content_tampering_fails_closed(tmp_path, tamper):
    _repo, eng, _dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    now = dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    eng.clock = lambda: now
    _do(eng, "install", "system", "dep-root")
    eng.verify("system", "dep-root")
    receipt_path = _verify_path(eng)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if tamper == "digest":
        receipt["contract_digest"] = "sha256:" + "f" * 64
    elif tamper == "future":
        receipt["verified_at"] = "2026-11-23T12:00:01Z"
    elif tamper == "tuple":
        receipt["tuple"]["component"] = "other"
    elif tamper == "unknown-field":
        receipt["extra"] = "authority"
    else:
        receipt["ok"] = 1
    receipt_path.write_bytes(RSM.canonical_json_bytes(receipt, max_bytes=RSM.MAX_VERIFY_RECEIPT_BYTES))

    err = _refusal(eng)
    expected = {
        "digest": "different contract digest",
        "future": "from the future",
        "tuple": "tuple disagrees",
        "unknown-field": "fields differ",
        "non-bool-ok": "ok is not boolean",
    }
    assert err.code == "dependency-stale" and expected[tamper] in err.message


def test_noncanonical_verify_receipt_bytes_fail_closed_as_unreadable(tmp_path):
    _repo, eng, _dep_digest = _rig(tmp_path, dependency_verify_max_age_s=300)
    eng.clock = lambda: dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
    _do(eng, "install", "system", "dep-root")
    eng.verify("system", "dep-root")
    receipt_path = _verify_path(eng)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt_path.write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")

    err = _refusal(eng)
    assert err.code == "dependency-stale" and "unreadable" in err.message


def test_verify_receipt_write_failure_only_refuses_when_bound_is_enabled(tmp_path, monkeypatch):
    _repo, eng, _dep_digest = _rig(tmp_path)
    _do(eng, "install", "system", "dep-root")

    def refuse_write(*_args, **_kwargs):
        raise RSM.RunStateError("injected verify receipt write failure")

    monkeypatch.setattr(RSM.RunHandle, "write_verify_receipt", refuse_write, raising=False)
    assert eng.verify("system", "dep-root")[0]["ok"] is True
    eng.dependency_verify_max_age_s = 300
    with pytest.raises(EngineRefusal, match="verify-receipt-refused"):
        eng.verify("system", "dep-root")
