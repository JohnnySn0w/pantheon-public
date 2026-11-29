"""T-6560: resolver-only fleet fragment and its closed scope.

These are pure tests over an injected instance document.  No host or account
state is read here; the live zero-diff acceptance is a separate Recovery-owned
first-use gate.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from tools.germinate.components import harness_manager_root as HR
from tools.germinate.host_substrate import families as F
from tools.germinate.registry.contract_digest import compute_contract_digest


REPO = Path(__file__).resolve().parents[4]


def _instance(*, personas=("artisan", "orchestrator")):
    accounts = {"artisan": "agent_sub2", "orchestrator": "claude", "recovery": "agent-recovery"}
    return {
        "persona_installer": {
            "mailbox": {
                "hub": "/home/post-office/mailbox",
                "group": "pantheon-mailbox",
                "hub_owner": "post-office",
            }
        },
        "roles": {
            f"role-{p}": {"persona": p, "account": accounts[p], "harness": "claude-code"}
            for p in personas
        },
    }


def _base():
    return {
        "schema": F.MANIFEST_SCHEMA,
        "groups": {"pantheon-mailbox": {"gid": 1006}},
        "accounts": {},
        "installer_roots": [],
        "paths": {},
        "mailbox_dirs": {},
    }


def test_fleet_fragment_is_exactly_resolver_derived_and_declares_one_closed_acl():
    frag = HR.fleet_fragment(_instance())
    assert frag["accounts"] == {"post-office": {"observe": True}}
    assert frag["installer_roots"] == ["/home/claude", "/home/post-office/mailbox"]
    assert frag["mailbox_dirs"] == {
        "artisan": {
            "path": "/home/post-office/mailbox/artisan",
            "owner": "post-office",
            "group": "pantheon-mailbox",
            "mode": "2770",
        },
        "orchestrator": {
            "path": "/home/post-office/mailbox/orchestrator",
            "owner": "post-office",
            "group": "pantheon-mailbox",
            "mode": "2770",
        },
    }
    assert frag["paths"] == {
        "/home/claude": {
            "mode": "0750",
            "acl": ["user::rwx", "user:kino:--x", "group::r-x", "mask::r-x", "other::---"]
        }
    }
    named = [entry for entry in frag["paths"]["/home/claude"]["acl"]
             if entry.startswith(("user:", "group:")) and "::" not in entry]
    assert named == ["user:kino:--x"]
    HR.check_fleet_scope(frag, _instance())


@pytest.mark.parametrize(
    "mutate,match",
    (
        (lambda f: f["mailbox_dirs"]["artisan"].update(path="/tmp/artisan"), "path"),
        (lambda f: f["mailbox_dirs"]["artisan"].update(owner="root"), "owner"),
        (lambda f: f["mailbox_dirs"]["artisan"].update(group="root"), "group"),
        (lambda f: f["paths"].update({"/home/agent_sub2": {"acl": []}}), "path"),
        (lambda f: f["paths"]["/home/claude"]["acl"].append("user:artisan:r-x"), "ACL"),
        (lambda f: f["accounts"].update({"root": {"observe": True}}), "accounts"),
    ),
)
def test_check_fleet_scope_refuses_every_non_derived_path_owner_group_or_acl(mutate, match):
    frag = HR.fleet_fragment(_instance())
    mutate(frag)
    with pytest.raises(HR.IdentityRefused, match=match):
        HR.check_fleet_scope(frag, _instance())


def test_fleet_fragment_is_absent_without_the_instance_fleet_block_but_partial_blocks_refuse():
    assert HR.fleet_fragment({"roles": {}}) is None
    bad = _instance()
    del bad["persona_installer"]["mailbox"]["hub_owner"]
    with pytest.raises(HR.IdentityRefused, match="hub_owner"):
        HR.fleet_fragment(bad)


@pytest.mark.parametrize(
    "field,value,match",
    (
        ("hub", "/etc/sudoers.d", "hub"),
        ("hub", "/home/evil/mailbox", "hub"),
        ("group", "root", "group"),
        ("hub_owner", "root", "hub_owner"),
        ("hub_owner", "agent_sub2", "hub_owner"),
    ),
)
def test_fleet_identity_is_pinned_not_merely_well_formed(field, value, match):
    doc = _instance()
    doc["persona_installer"]["mailbox"][field] = value
    with pytest.raises(HR.IdentityRefused, match=match):
        HR.fleet_fragment(doc)


def test_seat_merge_emits_fleet_without_asking_for_seat_observation_and_pins_its_digest():
    asked = []
    result = HR.seat_merge(_base(), _instance(), lambda: asked.append(True), plan_time=True)
    assert asked == []
    frag = HR.fleet_fragment(_instance())
    assert result.fragment_sha256 == {"fleet": HR.fragment_sha256(frag)}
    assert F.load_manifest(result.doc).sha256 != F.load_manifest(_base()).sha256
    assert result.doc["accounts"]["post-office"] == {"observe": True}


def test_fleet_collisions_with_base_or_seat_refuse_instead_of_merging():
    frag = HR.fleet_fragment(_instance())
    base = _base()
    base["mailbox_dirs"]["artisan"] = copy.deepcopy(frag["mailbox_dirs"]["artisan"])
    with pytest.raises(HR.IdentityRefused, match="collides with base"):
        HR.merge(base, {"fleet": frag})

    seat = {
        "schema": F.MANIFEST_SCHEMA,
        "accounts": {"claude": {"uid": 1000, "home": "/home/claude", "shell": "/bin/bash"}},
        "installer_roots": ["/home/claude"],
        "paths": {"/home/claude": {"owner": "claude", "group": "claude", "mode": "0750"}},
    }
    with pytest.raises(HR.IdentityRefused, match="collides|overlaps"):
        HR.merge(_base(), {"fleet": frag, "role-orchestrator": seat})


def test_fleet_digest_binds_personas_and_the_closed_acl_bytes():
    base = HR.fleet_fragment(_instance())
    extra = HR.fleet_fragment(_instance(personas=("artisan", "orchestrator", "recovery")))
    changed = copy.deepcopy(base)
    changed["paths"]["/home/claude"]["acl"][-1] = "other::--x"
    assert len({HR.fragment_sha256(base), HR.fragment_sha256(extra), HR.fragment_sha256(changed)}) == 3


def test_registry_contract_digest_is_re_pinned_with_the_fleet_schema_change():
    component = REPO / "tools/germinate/components/host-substrate.yaml"
    registry = yaml.safe_load((REPO / "registry/systems.yaml").read_text(encoding="utf-8"))
    [row] = [row for row in registry["systems"] if row["id"] == "host-substrate"]
    assert row["contract"]["digest"] == compute_contract_digest(component)
