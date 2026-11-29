"""T-5847: the live snapshot observes seat group members and seat homes (dark, read-only).

Zero new argv: members come from the ``getent group`` field ``parse_snapshot`` already
receives, homes from the pinned stat (row 4) and getfacl (row 7) templates. Every output
is a committed real-shaped fixture (``fixtures/seat_identity_live.json``); nothing here
reads the host, /etc, or a seat home.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools._organ_lifecycle import CommandResult, FakeCommandRunner
from tools.germinate.host_substrate import ports as P

FIX = json.loads((Path(__file__).parent / "fixtures" / "seat_identity_live.json").read_text(encoding="utf-8"))
SEATS = {"erin": "/home/erin", "bob": "/home/bob", "carol": "/home/carol", "dave": "/home/dave"}
ACL_HOMES = frozenset({"/home/erin"})
NSS = "# /etc/nsswitch.conf\npasswd: files systemd\ngroup: files systemd\nshadow: files\n"


def _res(rows):
    return [CommandResult(r["returncode"], r["stdout"], r["stderr"]) for r in rows]


def _runner():
    scripted = {}
    for rows in (FIX["snapshot"], *FIX["stat"].values(), *FIX["getfacl"].values()):
        for r in rows:
            scripted[tuple(r["argv"])] = CommandResult(r["returncode"], r["stdout"], r["stderr"])
    return FakeCommandRunner(scripted, default=CommandResult(127, "", "unscripted argv"))


def test_snapshot_without_seat_accounts_is_byte_identical_to_today():
    snap = P.parse_snapshot(_res(FIX["snapshot"]))
    assert not [k for k in snap if k.startswith("member:")]
    assert snap["group:docker"] == {"gid": 998}


def test_members_are_observed_for_seat_accounts_only():
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)
    assert snap["member:pantheon-mailbox:erin"] is True
    assert snap["member:users:bob"] is True
    assert snap["member:sudo:dave"] is True
    assert not [k for k in snap if k.endswith(":mallory")]  # a non-seat member has no reader: not emitted


def test_an_extra_membership_is_observed_true_for_the_seat_that_holds_it():
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)
    assert snap["member:docker:bob"] is True
    assert snap["member:docker:erin"] is None  # asked and not a member: a positive observation, not could-not-ask


def test_every_group_and_seat_pair_is_a_subject_so_not_a_member_is_never_could_not_ask():
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)
    groups = {k[len("group:"):] for k in snap if k.startswith("group:")}
    assert {k for k in snap if k.startswith("member:")} == {f"member:{g}:{a}" for g in groups for a in SEATS}


def test_the_passwd_and_group_subjects_are_unchanged_by_seat_accounts():
    plain = P.parse_snapshot(_res(FIX["snapshot"]))
    seated = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)
    assert {k: v for k, v in seated.items() if not k.startswith("member:")} == plain


def test_a_malformed_group_line_still_fails_closed_with_seat_accounts():
    bad = [FIX["snapshot"][0], {**FIX["snapshot"][1], "stdout": "docker:x:998\n"}]
    with pytest.raises(P.ObservationError, match="malformed"):
        P.parse_snapshot(_res(bad), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)


def test_observe_seat_identity_runs_only_pinned_argv_and_returns_live_shaped_subjects():
    runner = _runner()
    subjects = P.observe_seat_identity(runner, SEATS, ACL_HOMES, NSS)
    assert subjects["owner_mode:/home/erin"] == {"owner": "erin", "group": "erin", "mode": "0750"}
    assert subjects["owner_mode:/home/bob"] == {"owner": "bob", "group": "bob", "mode": "0755"}
    assert subjects["acl:/home/erin"] == {"entries": ["group::r-x", "other::---", "user::rwx"]}
    assert "acl:/home/bob" not in subjects  # getfacl runs only for homes whose block manages an ACL
    stat = lambda h: (P.STAT, P.STAT_FORMAT, "--", h)  # noqa: E731 -- the row-4 template, not a new argv
    assert [c for c in runner.calls if c[0] == P.STAT] == [stat(h) for h in sorted(SEATS.values())]
    assert [c for c in runner.calls if c[0] == P.GETFACL] == [(P.GETFACL, *P.GETFACL_FLAGS, "--", "/home/erin")]
    assert {c[:2] if c[0] == P.GETENT else (c[0],) for c in runner.calls} == {(P.GETENT, "passwd"), (P.GETENT, "group"), (P.STAT,), (P.GETFACL,)}


def test_a_missing_home_is_observed_absent_not_dropped():
    subjects = P.observe_seat_identity(_runner(), SEATS, ACL_HOMES, NSS)
    assert "owner_mode:/home/carol" in subjects and subjects["owner_mode:/home/carol"] is None


def test_observe_seat_identity_carries_members_passwd_and_group_for_the_drift_check():
    subjects = P.observe_seat_identity(_runner(), SEATS, ACL_HOMES, NSS)
    assert subjects["passwd:carol"] == {"uid": 3103, "gid": 3199, "home": "/home/carol", "shell": "/bin/bash"}
    assert subjects["member:docker:bob"] is True and subjects["member:docker:erin"] is None
    assert "locked" not in subjects["passwd:erin"]  # no shadow enumeration (Recovery D15)


def test_a_home_that_is_a_symlink_is_refused_not_trusted():
    runner = _runner()
    runner.scripted[(P.STAT, P.STAT_FORMAT, "--", "/home/dave")] = CommandResult(0, "symbolic link:dave:dave:777\n", "")
    with pytest.raises(P.ObservationError, match="symbolic link"):
        P.observe_seat_identity(runner, SEATS, ACL_HOMES, NSS)


def test_the_argv_table_gains_no_row_for_seat_identity():
    """Recovery D15: zero new argv. The seat observation composes existing rows 3, 4, 7 and the snapshot pair."""

    # 12 rows pre-T-6563; the two T-6563 ``active:`` rows (loginctl show-user, ps -u) are a separate ruling.
    assert len([row for row in P.OBSERVE_ARGV_TABLE if row[3] != ("active",)]) == 12
    assert len(P.OBSERVE_ARGV_TABLE) == 15  # +1: T-6622 read-only survivor-detail row (ps with cgroup)


# --- Recovery C1: NSS completeness is a checked precondition -----------------------------------


def _members(nss):
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=nss)
    return [k for k in snap if k.startswith("member:")]


def test_c1_group_files_systemd_emits_members():
    assert _members("group: files systemd\n")


@pytest.mark.parametrize("nss", [
    "group: files sss\n", "group: files ldap\n", "group: sss files\n", "group: compat\n",
    "group: files winbind systemd\n", "group: files [NOTFOUND=return] sss\n", "passwd: files\n", "", None])
def test_c1_any_other_source_or_no_proof_emits_no_member_key_at_all(nss):
    assert _members(nss) == []
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=nss)
    assert snap["group:docker"] == {"gid": 998}  # group: and passwd: subjects are unaffected


@pytest.mark.parametrize("nss", ["group:   files   systemd   # local\n", "group: files [SUCCESS=continue] systemd\n",
                                 "# group: sss\ngroup: files\n"])
def test_c1_comments_and_action_brackets_do_not_hide_a_local_only_line(nss):
    assert _members(nss)


def test_c1_two_group_lines_are_not_a_proof():
    assert _members("group: files\ngroup: sss\n") == []


def test_c1_observe_seat_identity_with_sss_emits_no_member_but_still_observes_homes():
    subjects = P.observe_seat_identity(_runner(), SEATS, ACL_HOMES, "group: files sss\n")
    assert not [k for k in subjects if k.startswith("member:")]
    assert subjects["owner_mode:/home/erin"]["mode"] == "0750"


def test_c1_the_port_reads_nsswitch_with_a_plain_open_not_an_argv():
    """Recovery asked how: the dark port opens ``NSSWITCH_PATH`` itself, so the argv table is untouched."""

    import inspect
    src = inspect.getsource(P.HostSubstratePort.seat_identity)
    assert "open(NSSWITCH_PATH" in src and P.NSSWITCH_PATH == "/etc/nsswitch.conf"


# --- Recovery C2: primary-gid membership comes from passwd -------------------------------------


def test_c2_the_primary_group_is_true_from_passwd_even_with_no_supplementary_members():
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)
    assert "carol:x:3199:\n" in FIX["snapshot"][1]["stdout"]  # the primary group lists nobody
    assert snap["member:carol:carol"] is True  # passwd gid 3199
    assert snap["member:erin:erin"] is True
    assert snap["member:erin:bob"] is None  # another seat's private group is not bob's primary


def test_c2_the_primary_group_is_never_none_for_any_seat():
    snap = P.parse_snapshot(_res(FIX["snapshot"]), seat_accounts=frozenset(SEATS), nsswitch_text=NSS)
    for account in SEATS:
        gid = snap[f"passwd:{account}"]["gid"]
        primaries = [g[len("group:"):] for g, v in snap.items() if g.startswith("group:") and v["gid"] == gid]
        assert primaries and all(snap[f"member:{g}:{account}"] is True for g in primaries)
