"""T-6560: ``observe: true`` accounts are references, never mutation targets."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tools.germinate.host_substrate import families as F


REPO = Path(__file__).resolve().parents[4]


def _planner():
    path = REPO / "tools/germinate/components/host-substrate.py"
    spec = importlib.util.spec_from_file_location("_t6560_host_substrate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _doc():
    return {
        "schema": F.MANIFEST_SCHEMA,
        "groups": {"pantheon-mailbox": {"gid": 1006}},
        "accounts": {
            "post-office": {"observe": True},
            "alice": {"uid": 3101, "home": "/home/alice", "shell": "/bin/bash"},
        },
        "installer_roots": ["/home/alice", "/home/claude", "/home/post-office"],
        "paths": {
            "/home/alice": {"owner": "alice", "group": "alice", "mode": "0750"},
            "/home/claude": {
                "mode": "0750",
                "acl": ["user::rwx", "user:kino:--x", "group::r-x", "mask::r-x", "other::---"]
            },
            "/home/post-office": {"owner": "post-office", "group": "pantheon-mailbox", "mode": "0710"},
        },
        "mailbox_dirs": {
            "alice": {
                "path": "/home/post-office/mailbox/alice",
                "owner": "post-office",
                "group": "pantheon-mailbox",
                "mode": "2770",
            }
        },
    }


def test_observe_account_and_acl_only_path_are_closed_valid_reference_shapes():
    manifest = F.load_manifest(_doc())
    assert manifest.section("accounts")["post-office"] == {"observe": True}
    acl = F.resolve("acl.converge", {"path": "/home/claude"}, manifest)
    assert acl.subject == "acl:/home/claude"
    with pytest.raises(F.ParamError, match="ACL-only"):
        F.resolve("owner_mode.set", {"path": "/home/claude"}, manifest)


@pytest.mark.parametrize(
    "account",
    (
        {"observe": False},
        {"observe": 1},
        {"observe": 1.0},
        {"observe": "true"},
        {"observe": True, "uid": 1010},
        {"observe": True, "home": "/home/post-office"},
    ),
)
def test_observe_account_shape_is_exact(account):
    doc = _doc()
    doc["accounts"]["post-office"] = account
    with pytest.raises(F.ManifestError, match="observe"):
        F.load_manifest(doc)


@pytest.mark.parametrize(
    "family,params",
    (
        ("account.ensure", {"account": "post-office"}),
        ("account.retire", {"account": "post-office"}),
        ("group.member", {"group": "pantheon-mailbox", "account": "post-office", "state": "present"}),
        ("group.member", {"group": "pantheon-mailbox", "account": "post-office", "state": "absent"}),
        ("linger.enable", {"account": "post-office"}),
        ("linger.disable", {"account": "post-office"}),
        ("owner_mode.set", {"path": "/home/post-office"}),
        ("mailbox_dir.retire", {"mailbox": "alice"}),
    ),
)
def test_every_direct_mutating_family_targeting_an_observe_account_refuses(family, params):
    with pytest.raises(F.ParamError, match="observe"):
        F.resolve(family, params, F.load_manifest(_doc()))


def test_acl_entry_targeting_an_observe_account_refuses():
    doc = _doc()
    doc["paths"]["/home/alice"]["acl"] = [
        "user::rwx", "user:post-office:--x", "group::r-x", "mask::r-x", "other::---",
    ]
    with pytest.raises(F.ManifestError, match="observe account"):
        F.load_manifest(doc)


def test_observe_account_cannot_be_an_engine_owned_group_or_sudoers_grantee():
    group_doc = _doc()
    group_doc["groups"]["post-office"] = {"gid": 4010}
    with pytest.raises(F.ManifestError, match="observe account collides"):
        F.load_manifest(group_doc)

    sudoers_doc = _doc()
    sudoers_doc["sudoers_templates"] = {
        "post-office-probe": {
            "id": "post-office-probe",
            "path": "/etc/sudoers.d/pantheon-post-office-probe",
            "grantee": "post-office",
            "runas": "root",
            "commands": ["/usr/local/sbin/pantheon-probe status"],
            "ticket": "T-6560",
            "expiry": "2026-12-31",
        }
    }
    with pytest.raises(F.ManifestError, match="observe account.*sudoers"):
        F.load_manifest(sudoers_doc)

    runas_doc = _doc()
    runas_doc["sudoers_templates"] = {
        "alice-probe": {
            "id": "alice-probe",
            "path": "/etc/sudoers.d/pantheon-alice-probe",
            "grantee": "alice",
            "runas": "post-office",
            "commands": ["/usr/local/sbin/pantheon-probe status"],
            "ticket": "T-6560",
            "expiry": "2026-12-31",
        }
    }
    with pytest.raises(F.ManifestError, match="observe account.*sudoers"):
        F.load_manifest(runas_doc)


def test_mailbox_ensure_may_reference_observe_owner_but_remove_and_account_ops_are_absent():
    manifest = F.load_manifest(_doc())
    resolved = F.resolve("mailbox_dir.ensure", {"mailbox": "alice"}, manifest)
    assert resolved.after == {"owner": "post-office", "group": "pantheon-mailbox", "mode": "2770"}

    planner = _planner()
    forward = planner.converge_steps(manifest)
    remove = planner.retire_steps(manifest)
    assert ("account.ensure", {"account": "alice"}) in forward
    assert ("account.retire", {"account": "alice"}) in remove
    assert ("mailbox_dir.ensure", {"mailbox": "alice"}) in forward
    assert not any(params.get("account") == "post-office" for _family, params in forward + remove)
    assert not any(family == "mailbox_dir.retire" and params == {"mailbox": "alice"}
                   for family, params in remove)


def test_an_observe_account_can_never_supply_or_receive_a_membership_in_a_plan():
    manifest = F.load_manifest(_doc())
    for state in ("present", "absent"):
        with pytest.raises(F.ParamError, match="observe"):
            F.resolve("group.member", {
                "group": "pantheon-mailbox", "account": "post-office", "state": state,
            }, manifest)
