"""Pure unit tests of the germination-engine HealthSnapshot provider (T-5106 T3). No simulated host needed:
the sim-driven D-11 (b)/(c) tests live in test_germination_engine_component.py."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

from tools.germinate.components import germination_engine_health as GH
from tools.host_control.health import CONTRACT_REVISION, HEALTH_PROPERTIES, HealthSnapshot, SubcomponentHealth, derive_overall

REF = "org.pantheon.germination-engine/v1@sha256:" + "a" * 64
LIST_FILE = GH.CONTRACT_PATH.with_name("germination-engine.invariants.yaml")


def ids():
    return [i["id"] for i in yaml.safe_load(LIST_FILE.read_text(encoding="utf-8"))["invariants"]]


def passing():
    return {"results": [{"id": i, "status": "pass", "detail": "ok"} for i in ids()]}


def with_result(inv, iid, **fields):
    inv["results"] = [{**r, **fields} if r["id"] == iid else r for r in inv["results"]]
    return inv


def test_all_pass_is_ready_with_empty_reasons_and_one_subcomponent_per_invariant():
    snap = GH.snapshot_from_verify(passing(), REF)
    assert isinstance(snap, HealthSnapshot) and snap.status == "ready" and snap.contract_revision == CONTRACT_REVISION
    assert [c.name for c in snap.subcomponents] == ids() and len(ids()) == 12
    assert {c.status for c in snap.subcomponents} == {"ready"} and {c.reason for c in snap.subcomponents} == {""}
    assert {c.revision for c in snap.subcomponents} == {REF}


@pytest.mark.parametrize("fields, status, overall", [
    ({"status": "fail", "severity": "degraded"}, "degraded", "degraded"),
    ({"status": "fail", "severity": "failed"}, "unhealthy", "unhealthy"),
    ({"status": "alarm"}, "unhealthy", "unhealthy"),
    ({"status": "fail"}, "unhealthy", "unhealthy"),  # no severity recorded: never softer than failed
    ({"status": "mystery"}, "unhealthy", "unhealthy"),
    ({"status": "vacuous"}, "not_configured", "degraded"),
])
def test_severity_maps_to_status_and_overall(fields, status, overall):
    first = ids()[2]
    snap = GH.snapshot_from_verify(with_result(passing(), first, detail="boom", **fields), REF)
    got = {c.name: c for c in snap.subcomponents}[first]
    assert got.status == status and snap.status == overall == derive_overall(snap.subcomponents)
    assert got.reason  # a non-ready subcomponent always says why
    assert {c.status for c in snap.subcomponents if c.name != first} == {"ready"}


def test_reasons_are_printable_ascii_bounded_and_non_empty():
    detail = "café \n\t" + "x" * 500
    snap = GH.snapshot_from_verify(with_result(passing(), ids()[0], status="fail", severity="failed", detail=detail), REF)
    reason = {c.name: c for c in snap.subcomponents}[ids()[0]].reason
    assert reason and len(reason.encode("ascii")) <= 200 and all(32 <= ord(ch) <= 126 for ch in reason)
    blank = GH.snapshot_from_verify(with_result(passing(), ids()[0], status="fail", severity="failed", detail=""), REF)
    assert {c.name: c for c in blank.subcomponents}[ids()[0]].reason == "no detail recorded"


@pytest.mark.parametrize("bad", [None, {}, [], "x", {"results": []}, {"results": "x"}, {"results": [None]}, {"results": [{"status": "pass"}]},
                                 {"results": [{"id": "", "status": "pass"}]}])
def test_malformed_or_empty_input_is_one_unhealthy_evaluation_subcomponent(bad):
    snap = GH.snapshot_from_verify(bad, REF)
    assert snap.status == "unhealthy" and [c.name for c in snap.subcomponents] == [GH.EVALUATION]
    assert snap.subcomponents[0].status == "unhealthy" and "could not evaluate" in snap.subcomponents[0].reason


def test_health1_properties_keys_are_the_health_contract_plus_the_list_ref():
    props = GH.health1_properties(GH.snapshot_from_verify(passing(), REF), REF)
    assert tuple(props) == (*HEALTH_PROPERTIES, "InvariantListRef") == GH.PROPERTIES
    assert props["ContractRevision"] == CONTRACT_REVISION and props["Status"] == "ready" and props["InvariantListRef"] == REF
    assert props["Subcomponents"] == {i: "ready" for i in ids()} and props["Reasons"] == {i: "" for i in ids()}
    assert props["Revisions"] == {i: REF for i in ids()}


def test_health1_properties_reasons_follow_status():
    inv = with_result(passing(), ids()[6], status="fail", severity="degraded", detail="stale digest")
    props = GH.health1_properties(GH.snapshot_from_verify(inv, REF), REF)
    assert props["Status"] == "degraded" and props["Subcomponents"][ids()[6]] == "degraded"
    assert props["Reasons"][ids()[6]] == "stale digest" and [k for k, v in props["Reasons"].items() if v] == [ids()[6]]


def test_invariant_list_ref_is_id_at_the_contract_pinned_digest():
    body = yaml.safe_load(GH.CONTRACT_PATH.read_text(encoding="utf-8"))["component"]
    assert GH.invariant_list_ref() == f"{GH.LIST_ID}@{body['invariant_list_digest']}" == body["legs"]["verify"]["invariant_list_ref"]


def test_provider_has_no_monitor_dbus_or_clock_imports():
    tree = ast.parse(Path(GH.__file__).read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    allowed = ("__future__", "pathlib", "typing", "tools.germinate.engine", "tools.host_control.health")
    assert all(m.startswith(allowed) for m in mods), mods
    tops = {m.split(".")[0] for m in mods}
    assert not tops & {"gi", "dbus", "time", "datetime", "socket", "subprocess", "os"} and not any("monitor" in m for m in mods)


def test_health_py_is_not_edited_by_this_tranche():
    health = Path(GH.__file__).resolve().parents[2] / "host_control" / "health.py"
    text = health.read_text(encoding="utf-8")
    assert 'ServiceName = Literal["broker", "approval"]' in text and "germination" not in text
    assert SubcomponentHealth.__dataclass_fields__.keys() == {"name", "status", "reason", "revision"}
