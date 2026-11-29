"""T-6622 (Recovery D15 ruling E): the read-only per-seat ``active:`` observer and the survivor detail.

Fake runner only; nothing touches a real account, unit, linger flag or bus.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tools._organ_lifecycle import CommandResult, FakeCommandRunner
from tools.germinate.host_substrate import ports as P
from tools.germinate.host_substrate import seat_active as S

ACCT = "alice"
LOGIN, PS = P.observe_argv(f"active:{ACCT}")
SURV = P.survivors_argv(ACCT)
GROUP = "0::/user.slice/user-3500.slice/session-3.scope"


def r(rc=0, out="", err=""):
    return CommandResult(rc, out, err)


def test_survivor_argv_is_read_only_and_is_its_table_row():
    assert SURV == [P.PS, "-u", ACCT, "-U", ACCT, "-o", "pid=,comm=,cgroup="]
    row = next(x for x in P.OBSERVE_ARGV_TABLE if x[4] == "survivors()")
    assert row[1].startswith("read-only") and tuple(SURV) == tuple(ACCT if t == "<A>" else t for t in row[0])


def test_the_observer_reads_fresh_every_call_and_issues_only_the_observe_pair():
    seq = [r(0, "offline\n"), r(0, "  1 systemd\n"), r(0, "offline\n"), r(0, "  1 systemd\n  9 python3\n")]
    runner = FakeCommandRunner()
    runner.run = lambda argv, **_k: (runner.calls.append(tuple(argv)), seq.pop(0))[1]
    read = S.observer(runner, ACCT)
    assert dict(read()) == {f"active:{ACCT}": False}
    assert dict(read()) == {f"active:{ACCT}": True}  # a second, different answer: nothing was stored
    assert list(runner.calls) == [tuple(LOGIN), tuple(PS)] * 2


@pytest.mark.parametrize("login,ps", [(r(3, "", "bus down"), r(0, "")), (r(0, "offline\n"), r(2, "", "ps broke")),
                                       (r(0, "weird\n"), r(0, ""))])
def test_an_observe_or_parse_failure_raises(login, ps):
    runner = FakeCommandRunner(scripted={tuple(LOGIN): login, tuple(PS): ps})
    with pytest.raises(P.ObservationError):
        S.observer(runner, ACCT)()


@pytest.mark.parametrize("account", ["-x", "a b", "", "a;b"])
def test_a_bad_account_refuses_before_any_command_runs(account):
    runner = FakeCommandRunner()
    with pytest.raises(P.ObservationError):
        S.observer(runner, account)
    assert not runner.calls


def test_survivors_name_pid_comm_and_cgroup_bounded_and_truncated():
    out = "".join(f" {100 + i} tmux: server 0::/{'x' * 200}/session-{i}.scope\n" for i in range(20))
    text = S.describe_survivors(FakeCommandRunner(scripted={tuple(SURV): r(0, out)}), ACCT)
    assert text.startswith("survivors (pid comm cgroup): 100 tmux: server 0::/xxx")
    assert text.count(";") == 7  # capped at 8 processes
    assert "x" * 81 not in text  # every field truncated
    one = S.describe_survivors(FakeCommandRunner(scripted={tuple(SURV): r(0, f"  9 python3 {GROUP}\n")}), ACCT)
    assert f"9 python3 {GROUP}" in one


def test_a_failing_detail_read_never_raises_and_never_decides():
    assert S.describe_survivors(FakeCommandRunner(scripted={tuple(SURV): r(1)}), ACCT) == "survivors: none listed"

    class Boom:
        def run(self, argv, **_k):
            raise OSError("gone")

    assert S.describe_survivors(Boom(), ACCT) == "survivors: could not be listed"


def test_the_module_issues_no_mutating_argv_and_imports_no_subprocess():
    tree = ast.parse(Path(S.__file__).read_text(encoding="utf-8"))
    imported = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "subprocess" not in imported and "os" not in imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {"LOGINCTL", "SYSTEMCTL", "apply_argv", "put_argv", "SubprocessCommandRunner"} & names
