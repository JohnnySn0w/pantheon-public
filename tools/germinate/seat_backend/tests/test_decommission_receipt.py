"""T-6254: the verify-absent receipt is pure, round-trips, and any tampering breaks validation."""

from __future__ import annotations

import copy
import json

import pytest

from tools.germinate.components import harness_manager_remove as R
from tools.germinate.seat_backend import decommission_receipt as RC

BINDING = RC.HostBinding("host-a", "rev-1")
ROOT = "/home/seat/.local/state/pantheon/quarantine/decommission/20261118T120000Z"


def _observations(**over):
    args = dict(
        uid=1009,
        units={"x.service": {"LoadState": "not-found", "ActiveState": "inactive"}, "y.timer": None},
        sessions_present=[], sources_present={"/home/seat/a": False},
        destinations={f"{ROOT}/tree/a": {"sha256": "1" * 64, "bytes": 5}},
    )
    args.update(over)
    return args


def V(receipt, manifest, binding, **observed):
    return RC.validate(
        receipt, manifest, binding, extra_units=(), sessions=["seat-tmux"],
        **_observations(**observed),
    )


def _manifest():
    return {
        "units": [{"unit": "x.service", "pre": {}}, {"unit": "y.timer", "pre": {}}],
        "schema": R.RECORD_SCHEMA, "persona": "artisan", "account": "seat", "stamp": "20261118T120000Z",
        "quarantine_root": ROOT, "plan_revision": "abc123", "status": "staged",
        "moves": [{"source": "/home/seat/a", "destination": f"{ROOT}/tree/a", "kind": "file",
                   "sha256": "1" * 64, "bytes": 5}],
        "secrets_retained": [{"path": "/home/seat/.codex/auth.json", "source": "harness"}],
        "routing_residue": ["instance.yaml: roles.x"], "cross_seat_residue": ["tools/x.py: names artisan"],
        "root_residue": ["root half pending"],
    }


def _receipt(manifest=None, **over):
    manifest = manifest or _manifest()
    return RC.build(
        manifest=manifest, binding=BINDING, observed_at="2026-11-18T12:00:00Z",
        sessions_checked=["seat-tmux"], **_observations(**over),
    )


def test_round_trip_is_valid_and_json_stable():
    receipt = _receipt()
    assert receipt["schema"] == "pantheon-decommission-verify-absent/v1"
    assert receipt["verdict"] == "absent"
    assert set(receipt) == set(RC.FIELDS)
    assert V(receipt, _manifest(), BINDING) == []
    assert V(json.loads(json.dumps(receipt)), _manifest(), BINDING) == []
    assert receipt["manifest_body_sha256"] == R.digest(R.record_body(_manifest()))
    assert receipt["host"] == {"host_id": "host-a", "placement_revision": "rev-1"}
    assert receipt["secrets_retained"] == _manifest()["secrets_retained"]  # paths only, from the manifest
    assert receipt["residue"]["root"] == ["root half pending"]


@pytest.mark.parametrize("over", [
    {"units": {"x.service": {"LoadState": "loaded", "ActiveState": "inactive"}, "y.timer": None}},
    {"units": {"x.service": {"LoadState": "not-found", "ActiveState": "active"}, "y.timer": None}},
    {"sessions_present": ["seat-tmux"]},
    {"sources_present": {"/home/seat/a": True}},
    {"destinations": {f"{ROOT}/tree/a": {"sha256": "2" * 64, "bytes": 5}}},
    {"destinations": {f"{ROOT}/tree/a": {"sha256": "1" * 64, "bytes": 6}}},
    {"destinations": {}},
])
def test_any_remaining_presence_is_not_absent(over):
    receipt = _receipt(**over)
    assert receipt["verdict"] == "not-absent"
    assert V(receipt, _manifest(), BINDING, **over) == []  # honest, still a well-formed receipt


def _tamper(receipt, key):
    bad = copy.deepcopy(receipt)
    value = bad[key]
    if key == "uid":
        bad[key] = value + 1
    elif key == "verdict":
        bad[key] = "not-absent"
    elif key == "observed_at":
        bad[key] = "yesterday"
    elif isinstance(value, str):
        bad[key] = value + "x"
    elif isinstance(value, dict):
        bad[key] = dict(value, extra="x")
    else:
        bad[key] = value + [value[0]] if value else ["x"]
    return bad


@pytest.mark.parametrize("key", [k for k in RC.FIELDS if k != "receipt_sha256"])
def test_tampering_with_any_field_breaks_validation(key):
    receipt = _receipt()
    assert V(_tamper(receipt, key), _manifest(), BINDING)
    if key == "uid":  # the uid is the one field no manifest or binding can re-derive; the seal covers it
        return
    resealed = _tamper(receipt, key)
    resealed["receipt_sha256"] = RC.seal(resealed)  # a forger who fixes the seal is still caught by the cross-checks
    assert V(resealed, _manifest(), BINDING)


def test_tampering_with_the_seal_and_the_shape_breaks_validation():
    receipt = _receipt()
    assert V(dict(receipt, receipt_sha256="0" * 64), _manifest(), BINDING)
    assert V({k: v for k, v in receipt.items() if k != "units"}, _manifest(), BINDING)
    assert V(dict(receipt, surprise=1), _manifest(), BINDING)
    assert V("nope", _manifest(), BINDING)


def test_a_different_binding_or_manifest_breaks_validation():
    receipt = _receipt()
    assert V(receipt, _manifest(), RC.HostBinding("host-b", "rev-1"))
    assert V(receipt, _manifest(), RC.HostBinding("host-a", "rev-2"))
    other = _manifest()
    other["plan_revision"] = "zzz"
    assert V(receipt, other, BINDING)
    other = _manifest()
    other["moves"][0]["sha256"] = "3" * 64
    assert V(receipt, other, BINDING)


def test_validate_catches_a_dishonest_verdict_row_pair():
    receipt = _receipt(sessions_present=["seat-tmux"])
    forged = dict(receipt, verdict="absent")
    forged["receipt_sha256"] = RC.seal(forged)
    assert any("verdict" in p for p in V(forged, _manifest(), BINDING))


def test_the_status_of_the_manifest_does_not_change_the_body_digest():
    staged, committed = _manifest(), dict(_manifest(), status="committed")
    assert V(_receipt(staged), committed, BINDING) == []


def _forge(receipt, **changes):
    forged = copy.deepcopy(receipt)
    forged.update(changes)
    forged["receipt_sha256"] = RC.seal(forged)  # the forger re-seals
    return forged


def _dishonest():
    """An honest not-absent receipt: a live unit and a live session."""
    return _receipt(units={"x.service": {"LoadState": "loaded", "ActiveState": "active"}, "y.timer": None},
                    sessions_present=["seat-tmux"])


def test_forgery_dropping_the_live_unit_row_is_caught():
    honest = _dishonest()
    assert honest["verdict"] == "not-absent"
    rows = [r for r in honest["units"] if r["unit"] != "x.service"]
    forged = _forge(honest, units=rows, sessions=[], verdict="absent")
    problems = V(forged, _manifest(), BINDING)
    assert any("unit rows" in p for p in problems)


def test_forgery_dropping_only_the_session_row_is_caught():
    honest = _dishonest()
    forged = _forge(honest, sessions=[], units=[dict(r, absent=True) for r in honest["units"]], verdict="absent")
    assert any("session rows" in p for p in V(forged, _manifest(), BINDING))


def test_forgery_dropping_a_source_row_is_caught():
    honest = _receipt(sources_present={"/home/seat/a": True})
    forged = _forge(honest, sources=[], verdict="absent")
    assert any("sources differ" in p for p in V(forged, _manifest(), BINDING))


def test_forgery_dropping_a_quarantined_row_is_caught():
    honest = _receipt(destinations={})
    forged = _forge(honest, quarantined=[], verdict="absent")
    assert any("quarantined differs" in p for p in V(forged, _manifest(), BINDING))


def test_forgery_flipping_the_verdict_with_all_rows_intact_is_caught():
    honest = _dishonest()
    forged = _forge(honest, verdict="absent")
    assert any("verdict" in p for p in V(forged, _manifest(), BINDING))


def test_the_planned_unit_gone_set_and_sessions_are_part_of_the_coverage():
    units = {"x.service": None, "y.timer": None, "scope.scope": None}
    receipt = _receipt(units=units)
    observed = _observations(units=units)
    assert RC.validate(receipt, _manifest(), BINDING, extra_units=["scope.scope"], sessions=["seat-tmux"],
                       **observed) == []
    assert RC.validate(receipt, _manifest(), BINDING, extra_units=[], sessions=["seat-tmux"],
                       **observed)  # an unplanned extra row
    assert RC.validate(_receipt(), _manifest(), BINDING, extra_units=["scope.scope"], sessions=["seat-tmux"],
                       **_observations())  # a missing one
    assert RC.validate(_receipt(), _manifest(), BINDING, extra_units=[], sessions=["seat-tmux", "other"],
                       **_observations())


def test_resealed_absence_rows_are_rejected_by_fresh_observations():
    live = _dishonest()
    forged = _forge(
        live,
        units=[dict(row, absent=True, detail="not listed") for row in live["units"]],
        sessions=[dict(row, absent=True) for row in live["sessions"]],
        sources=[dict(row, absent=True) for row in live["sources"]],
        quarantined=[dict(row, sha256="1" * 64, bytes=5, verified=True) for row in live["quarantined"]],
        verdict="absent",
    )
    problems = V(
        forged, _manifest(), BINDING,
        units={"x.service": {"LoadState": "loaded", "ActiveState": "active"}, "y.timer": None},
        sessions_present=["seat-tmux"],
    )
    assert any("fresh observations" in problem for problem in problems)
