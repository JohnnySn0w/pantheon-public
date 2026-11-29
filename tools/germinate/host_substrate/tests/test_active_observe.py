"""T-6563: the read-only ``active:<account>`` observe kind (Recovery ruling on the ticket).

QUIET (False) iff BOTH (a) loginctl State is lingering/offline or the user is unknown to
logind, AND (b) ``ps -u A -U A`` (effective OR real uid; Recovery 2026-11-12) lists only ``systemd`` / ``(sd-pam)`` (or nothing). Anything else
is LIVE (True). A failed read or an unpinned shape raises ObservationError (no value =
the seat-retire plan refuses). Shapes are the C-locale outputs verified on the host
(systemd 255 loginctl, Ubuntu noble procps). Pure tests over a fake runner; nothing live.
"""

from __future__ import annotations

import pytest

from tools._organ_lifecycle import CommandResult, FakeCommandRunner
from tools.germinate.host_substrate import ports as P

LOGINCTL_ARGV = [P.LOGINCTL, "show-user", "--property=State", "--value", "--", "alice"]
PS_ARGV = [P.PS, "-u", "alice", "-U", "alice", "-o", "pid=,comm="]
NOT_LOGGED_IN = "Failed to get user: User ID 1234 is not logged in or lingering\n"
NO_SUCH_ACCOUNT = "Failed to look up user alice: No such process\n"
PS_NO_USER = "error: user name does not exist\n\nUsage:\n ps [options]\n"
QUIET_PS = "   1365 systemd\n   1381 (sd-pam)\n"


def r(rc=0, out="", err=""):
    return CommandResult(rc, out, err)


def state(s):
    return r(0, s + "\n")


def obs(login, ps):
    return P.parse_observation("active:alice", [login, ps])


def test_argv_is_exactly_the_two_pinned_commands_in_order():
    assert P.observe_argv("active:alice") == [LOGINCTL_ARGV, PS_ARGV]
    assert "active" in P.OBSERVE_KINDS


@pytest.mark.parametrize("subject", ["active:", "active:-x", "active:a b", "active:/etc", "active:a;b"])
def test_the_account_operand_is_shape_checked(subject):
    with pytest.raises(P.ObservationError):
        P.observe_argv(subject)


@pytest.mark.parametrize("s", ["active", "online", "closing"])
def test_a_live_logind_state_is_live_even_with_no_processes(s):
    assert obs(state(s), r(1)) is True


@pytest.mark.parametrize("s", ["lingering", "offline"])
def test_quiet_state_and_only_manager_processes_is_quiet(s):
    assert obs(state(s), r(0, QUIET_PS)) is False


def test_a_real_uid_sudo_child_makes_the_seat_live():
    # Recovery 2026-11-12: `ps -u` (euid) misses a seat's sudo children (ruid=seat, euid=root);
    # the -U operand lists them, and any comm other than the user manager pair is live.
    assert obs(state("lingering"), r(0, QUIET_PS + "   3000 sudo\n")) is True


def test_lingering_with_a_tmux_process_is_live():
    assert obs(state("lingering"), r(0, QUIET_PS + "   2000 tmux: server\n")) is True


@pytest.mark.parametrize("comm", ["claude", "node", "python3", "codex", "bun", "systemd-x", "(sd-pam) "])
def test_any_other_process_comm_is_live(comm):
    assert obs(state("lingering"), r(0, f"  77 {comm}\n")) is True


def test_unknown_to_logind_with_no_processes_is_quiet():
    assert obs(r(1, "", NOT_LOGGED_IN), r(1)) is False


def test_unknown_to_logind_but_a_stray_process_is_live():
    assert obs(r(1, "", NOT_LOGGED_IN), r(0, "  9 sleep\n")) is True


def test_ps_empty_rc0_is_no_processes():
    assert obs(state("offline"), r(0, "")) is False


def test_comm_with_spaces_is_kept_whole():
    assert obs(state("lingering"), r(0, "  5 tmux: client\n")) is True


@pytest.mark.parametrize("login", [
    r(1, "", NO_SUCH_ACCOUNT),            # nonexistent ACCOUNT is not a quiet seat
    r(0, "weird\n"),                      # garbage state
    r(0, ""),                             # empty
    r(0, "lingering\nactive\n"),          # multi-line
    r(0, "lingering"),                    # no trailing newline
    r(0, "Active\n"),                     # case drift
    r(1, "", "Failed to connect to bus\n"),
    r(2, "lingering\n", ""),
    r(1, "lingering\n", NOT_LOGGED_IN),   # stdout on the error shape
])
def test_unpinned_loginctl_results_are_refused(login):
    with pytest.raises(P.ObservationError):
        obs(login, r(0, QUIET_PS))


@pytest.mark.parametrize("ps", [
    r(1, "", PS_NO_USER),
    r(1, "", "something else\n"),
    r(1, "  1 systemd\n", ""),            # rc 1 with output
    r(2, "", ""),
    r(0, "garbage line\n"),
    r(0, "  1 systemd\n  x systemd\n"),
    r(0, "  1\n"),
    r(0, "  1 systemd\n\n"),              # blank line is malformed
    r(0, "  1 systemd", "warn\n"),        # stderr noise on success
])
def test_unpinned_ps_results_are_refused(ps):
    with pytest.raises(P.ObservationError):
        obs(state("lingering"), ps)


def test_a_failed_ps_read_is_refused_even_when_logind_says_live():
    with pytest.raises(P.ObservationError):
        obs(state("active"), r(1, "", PS_NO_USER))


@pytest.mark.parametrize("n", [0, 1, 3])
def test_result_count_mismatch_is_refused(n):
    with pytest.raises(P.ObservationError, match="expected 2 results"):
        P.parse_observation("active:alice", [state("offline")] * n)


def test_observe_runs_exactly_the_two_argv_through_the_runner():
    runner = FakeCommandRunner(default=r(0, QUIET_PS))
    runner.scripted[tuple(LOGINCTL_ARGV)] = state("lingering")
    assert P.observe(runner, "active:alice") is False
    assert [list(c) for c in runner.calls] == [LOGINCTL_ARGV, PS_ARGV]


def test_the_table_rows_are_read_only_observe_reach_and_name_the_ticket():
    rows = {row[0]: row for row in P.OBSERVE_ARGV_TABLE}
    for template in ((P.LOGINCTL, "show-user", "--property=State", "--value", "--", "<A>"),
                     (P.PS, "-u", "<A>", "-U", "<A>", "-o", "pid=,comm=")):
        _t, cls, purpose, kinds, reach = rows[template]
        assert cls.startswith("read-only") and kinds == ("active",) and reach == "observe()"
        assert "T-6563" in purpose
