"""T-5847: the U2 identity drift check over a LIVE-SHAPED observation, and its report-only VERIFY surface.

Subjects come from the committed fixture through ``ports.observe_seat_identity``; no host,
/etc or seat-home read. HARD condition (coordinator): the report NEVER changes VERIFY's
results, state or verdict, because observe-only seats with gid != uid would report drift
forever. The VERIFY hook has no non-failing status, so findings ride a separate
``identity_report`` key that the engine ignores.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
import yaml

from tools._organ_lifecycle import CommandResult, FakeCommandRunner
from tools.germinate.components import harness_manager_root as HR
from tools.germinate.components.tests import test_host_substrate_component as HS
from tools.germinate.components.tests.test_harness_manager_root import _load
from tools.germinate.engine.invariant_digest import load_list
from tools.germinate.engine import cli as engine_cli
from tools.germinate.engine.tests import helpers as H
from tools.germinate.host_substrate import ports as P

FIX = json.loads((Path(__file__).resolve().parents[2] / "host_substrate" / "tests" / "fixtures"
                  / "seat_identity_live.json").read_text(encoding="utf-8"))
ACL = ["user::rwx", "group::r-x", "other::---"]
NSS = "group: files systemd\n"
SEATS = {"erin": "/home/erin", "bob": "/home/bob", "carol": "/home/carol", "dave": "/home/dave"}


def _ident(uid, groups, acl=()):
    return {"uid": uid, "shell": "/bin/bash", "home_mode": "0750", "groups": list(groups), "acl": list(acl),
            "root_half": "observe-only"}


def _instance():
    seats = {"erin": _ident(3105, ["pantheon-mailbox", "users"], ACL),  # clean
             "bob": _ident(3102, ["pantheon-mailbox", "users"]),          # extra docker + home mode 0755
             "carol": _ident(3103, ["pantheon-mailbox"]),                 # not a member + absent home (gid != uid is fine)
             "dave": _ident(3104, ["pantheon-mailbox", "sudo"])}          # clean
    roles = {f"role-{a}": {"persona": f"p-{a}", "account": a, "harness": "claude-code", "identity": i} for a, i in seats.items()}
    return {"roles": roles}


def _live_subjects():
    scripted = {}
    for rows in (FIX["snapshot"], *FIX["stat"].values(), *FIX["getfacl"].values()):
        for r in rows:
            scripted[tuple(r["argv"])] = CommandResult(r["returncode"], r["stdout"], r["stderr"])
    return P.observe_seat_identity(FakeCommandRunner(scripted), SEATS, frozenset({"/home/erin"}), NSS)


def _by_account(findings):
    out = {}
    for f in findings:
        out.setdefault(f.account, []).append(f)
    return out


def test_drift_check_over_a_live_shaped_snapshot_never_answers_could_not_ask():
    findings = HR.drift_check(_instance(), _live_subjects())
    assert findings and "could-not-ask" not in {f.code for f in findings}


def test_clean_seats_report_nothing_and_drifting_seats_report_what_drifted():
    by = _by_account(HR.drift_check(_instance(), _live_subjects()))
    assert "erin" not in by and "dave" not in by
    assert {(f.code, f.field) for f in by["bob"]} == {("drift", "groups"), ("drift", "home_mode")}
    assert any("docker" in f.detail for f in by["bob"] if f.field == "groups")  # the EXTRA membership
    assert {(f.code, f.field) for f in by["carol"]} == {
        ("drift", "gid"), ("drift", "groups"), ("drift", "home_mode")}


def test_an_absent_home_reads_as_observed_drift_not_unobserved():
    by = _by_account(HR.drift_check(_instance(), _live_subjects()))
    [home] = [f for f in by["carol"] if f.field == "home_mode"]
    assert home.code == "drift" and "None" in home.detail


def test_observe_only_gid_ne_uid_seat_reports_gid_drift_over_the_live_shape():
    by = _by_account(HR.drift_check(_instance(), _live_subjects()))
    [gid] = [f for f in by["carol"] if f.field == "gid"]  # carol: uid 3103, gid 3199
    assert gid.code == "drift" and "report-only" in gid.detail


# --- VERIFY: report-only, verdict unchanged (HARD condition) ---------------------------------


@pytest.fixture
def verify_env(tmp_path):
    repo = HS._repo(tmp_path)
    (repo / "instance.yaml").write_text(yaml.safe_dump(_instance(), sort_keys=False), encoding="utf-8")
    eng = H.engine(tmp_path, repo)
    HS._install(eng)
    comp = repo / "tools" / "germinate" / "components"
    handlers = _load(comp / "host-substrate_handlers.py", "_t5847_hsh")
    return handlers, load_list(comp / "host-substrate.invariants.yaml"), HS._subjects(eng)


def _verify(env, extra):
    handlers, doc, base = env
    merged = {**base, **extra}
    return handlers.VERIFY(doc, {"host-substrate": {"subjects": merged}}, "system")


def test_verify_verdict_is_unchanged_with_live_shaped_drifting_observe_only_seats(verify_env):
    baseline = _verify(verify_env, {})
    with_seats = _verify(verify_env, _live_subjects())
    assert with_seats["results"] == baseline["results"]
    assert with_seats["state"] == baseline["state"] == "ready"
    assert all(r["status"] == "pass" for r in with_seats["results"])


def test_verify_carries_drift_and_could_not_ask_as_distinct_lists_with_a_per_seat_count(verify_env):
    report = _verify(verify_env, _live_subjects())["identity_report"]
    assert {(r["account"], r["code"], r["field"]) for r in report["drift"]} == {
        ("bob", "drift", "groups"), ("bob", "drift", "home_mode"),
        ("carol", "drift", "gid"), ("carol", "drift", "groups"),
        ("carol", "drift", "home_mode")}
    assert report["informational"] == []
    assert report["could_not_ask"] == []
    assert report["could_not_ask_count"] == {"erin": 0, "bob": 0, "carol": 0, "dave": 0}


def test_a_seat_that_goes_dark_is_visible_in_the_count_and_the_verdict_stays_green(verify_env):
    dark = {k: v for k, v in _live_subjects().items() if not k.endswith(":dave") and k not in ("passwd:dave", "owner_mode:/home/dave")}
    out = _verify(verify_env, dark)
    report = out["identity_report"]
    assert {(r["account"], r["code"]) for r in report["could_not_ask"]} == {("dave", "could-not-ask")}
    assert report["could_not_ask_count"]["dave"] == 1 and report["could_not_ask_count"]["erin"] == 0
    assert not [r for r in report["drift"] if r["code"] == "could-not-ask"]  # DISTINCT
    assert out["state"] == "ready" and all(r["status"] == "pass" for r in out["results"])


def test_an_incomplete_nss_group_source_reads_could_not_ask_for_every_seat_never_none():
    scripted = {}
    for rows in (FIX["snapshot"], *FIX["stat"].values(), *FIX["getfacl"].values()):
        for r in rows:
            scripted[tuple(r["argv"])] = CommandResult(r["returncode"], r["stdout"], r["stderr"])
    sss = P.observe_seat_identity(FakeCommandRunner(scripted), SEATS, frozenset({"/home/erin"}), "group: files sss\n")
    report = HR.identity_report(_instance(), sss)
    assert report["could_not_ask_count"] == {"erin": 2, "bob": 2, "carol": 1, "dave": 2}  # one per listed group, nothing else
    assert not [r for r in report["drift"] if r["field"] == "groups"]  # no member drift claimed from no member data


def test_the_primary_group_is_no_extra_membership_and_no_drift_for_a_private_group():
    subjects = _live_subjects()
    assert subjects["member:erin:erin"] is True and subjects["member:carol:carol"] is True
    by = _by_account(HR.drift_check(_instance(), subjects))
    assert not [f for f in by.get("erin", []) if "'erin'" in f.detail]
    assert not [f for f in by["carol"] if f.field == "groups" and "'carol'" in f.detail]


def test_shared_primary_gid_exemption_is_separate_information_not_drift():
    doc = {"roles": {"role-seat": {"persona": "p-seat", "account": "seat", "harness": "claude-code",
                                      "identity": _ident(3600, [])}}}
    subjects = {
        "passwd:seat": {"uid": 3600, "gid": 3600, "home": "/home/seat", "shell": "/bin/bash"},
        "group:seat": {"gid": 3600}, "member:seat:seat": True,
        "group:shared": {"gid": 3600}, "member:shared:seat": True,
        "owner_mode:/home/seat": {"owner": "seat", "group": "seat", "mode": "0750"},
    }
    report = HR.identity_report(doc, subjects)
    assert report["drift"] == [] and report["could_not_ask"] == []
    [row] = report["informational"]
    assert (row["code"], row["field"]) == ("exempt-by-design", "groups")
    assert "access is real" in row["detail"] and "primary gid" in row["detail"]


def test_informational_only_report_cannot_change_verify_authority_fields(verify_env, monkeypatch):
    baseline = _verify(verify_env, {})
    info = {"drift": [], "could_not_ask": [], "could_not_ask_count": {"seat": 0},
            "informational": [{"role": "role-seat", "account": "seat", "code": "exempt-by-design",
                               "field": "groups", "detail": "access is real through the primary gid"}]}
    monkeypatch.setattr(verify_env[0].HR, "identity_report", lambda *_a: info)
    with_info = _verify(verify_env, _live_subjects())
    assert {k: with_info[k] for k in ("results", "state")} == {
        k: baseline[k] for k in ("results", "state")}
    assert with_info["identity_report"] == info


def test_the_report_cannot_change_a_verdict_even_when_the_instance_is_unreadable(verify_env, monkeypatch):
    handlers = verify_env[0]
    monkeypatch.setattr(handlers.HR, "identity_report", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    out = _verify(verify_env, _live_subjects())
    assert out["state"] == "ready" and out["identity_report"] == {"error": "RuntimeError: boom"}


def test_verify_without_any_seat_observation_is_byte_identical_and_has_no_report_key(verify_env):
    """Mason amendment 2: a seat the observation does not carry causes no refusal and no noise."""

    out = _verify(verify_env, {})
    assert "identity_report" not in out and set(out) == {"results", "state"}


def test_verify_with_seats_in_the_block_but_none_observed_does_not_raise(verify_env):
    assert _verify(verify_env, {})["state"] == "ready"


def test_engine_and_cli_surface_the_live_shaped_report_without_changing_verify(tmp_path, capsys):
    repo = HS._repo(tmp_path)
    (repo / "instance.yaml").write_text(
        yaml.safe_dump(_instance(), sort_keys=False), encoding="utf-8")
    eng = H.engine(tmp_path, repo)
    HS._install(eng)
    HS._seed(eng, {**HS._subjects(eng), **_live_subjects()})

    args = argparse.Namespace(seat=None, system="host-substrate")
    assert engine_cli._verify(eng, args) == 0
    captured = capsys.readouterr()
    assert captured.err == "HS-identity: drift=5 could_not_ask=0 seats=4\n"
    [result] = json.loads(captured.out)["result"]
    report = result["invariants"]["identity_report"]
    assert result["ok"] is True and result["invariants"]["state"] == "ready"
    assert len(report["drift"]) == 5 and report["could_not_ask"] == []
    assert report["informational"] == []
    assert report["could_not_ask_count"] == {"erin": 0, "bob": 0, "carol": 0, "dave": 0}
