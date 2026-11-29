"""T-4934/T-6214: the suite-wide guard (tools/_test_real_state_guard.py) fires on
real-repo git mutation, real-hub mailbox writes, and real Chronicle/persona-state writes,
while letting temp fixtures through.

SAFETY: no test here targets the live hub, real state roots, or a real repo, even when the
guard under test is broken. "Real" repos/state roots are stand-ins built under tmp_path;
the temp-roots set is passed (or installed) as a narrow subdir, so the tests are
location-independent (they pass from /tmp worktrees too). A mutating git call that slipped
through would hit a remote-less tmp repo and fail harmlessly.
"""

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from tools import _test_real_state_guard as guard

_ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def _git(*args, cwd):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r


@pytest.fixture
def world(tmp_path):
    """real = stand-in 'real repo' OUTSIDE the allowed roots; allowed/ = the stand-in
    temp root. wt = a worktree of real placed INSIDE allowed/ (the /tmp worktree shape);
    clone = a genuine independent repo inside allowed/."""
    real = tmp_path / "real"
    real.mkdir()
    _git("init", "-q", cwd=real)
    _git(*_ID, "commit", "--allow-empty", "-q", "-m", "x", cwd=real)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    wt = allowed / "wt"
    _git("worktree", "add", "-q", "--detach", str(wt), cwd=real)
    clone = allowed / "clone"
    clone.mkdir()
    _git("init", "-q", cwd=clone)
    return type("W", (), dict(real=real, allowed=str(allowed), wt=wt, clone=clone,
                              roots=[str(allowed)]))


# ---- pure predicate -------------------------------------------------------
MUTATING = [
    ["git", "pull"], ["git", "push", "origin", "main"], ["git", "rebase", "x"],
    ["git", "merge", "x"], ["git", "commit", "-m", "x"], ["git", "reset", "--hard"],
    ["git", "reset", "--soft", "HEAD~1"], ["git", "reset"], ["git", "fetch", "origin", "a:b"],
    ["/usr/bin/git", "-c", "a=b", "pull"], ["git", "cherry-pick", "x"],
    ["git", "worktree", "add", "x"], ["git", "worktree", "remove", "x"],
    ["git", "stash"], ["git", "stash", "pop"], ["git", "branch", "-D", "x"],
    ["git", "branch", "-m", "a", "b"], ["git", "branch", "newbranch"],
    ["git", "tag", "v1"], ["git", "tag", "-d", "v1"], ["git", "update-ref", "a", "b"],
    ["git", "clean", "-fd"], ["git", "gc"], ["git", "checkout", "x"], ["git", "switch", "x"],
    ["git", "restore", "f"], ["git", "add", "f"], ["git", "rm", "f"],
]


@pytest.mark.parametrize("argv", MUTATING)
def test_predicate_refuses_mutations_in_worktree_of_outside_repo(world, argv):
    with pytest.raises(guard.RealStateAccessError, match="T-4934"):
        guard.check_git_call(argv, cwd=str(world.wt), allowed_roots=world.roots)


@pytest.mark.parametrize("argv", [
    ["git", "status"], ["git", "log", "-1"], ["git", "fetch", "origin", "main"],
    ["git", "diff"], ["echo", "pull"], ["git", "worktree", "list"], ["git", "stash", "list"],
    ["git", "branch"], ["git", "branch", "--show-current"], ["git", "branch", "--list"],
    ["git", "tag"], ["git", "tag", "-l"], ["git", "rev-parse", "HEAD"],
])
def test_predicate_allows_readonly_and_nongit(world, argv):
    guard.check_git_call(argv, cwd=str(world.wt), allowed_roots=world.roots)


@pytest.mark.parametrize("argv", MUTATING)
def test_predicate_allows_mutations_in_genuine_temp_repo(world, argv):
    guard.check_git_call(argv, cwd=str(world.clone), allowed_roots=world.roots)


def test_dash_C_is_the_target(world):
    guard.check_git_call(["git", "-C", str(world.clone), "pull"], cwd=str(world.wt),
                         allowed_roots=world.roots)
    with pytest.raises(guard.RealStateAccessError):
        guard.check_git_call(["git", "-C", str(world.wt), "pull"], cwd=str(world.clone),
                             allowed_roots=world.roots)
    with pytest.raises(guard.RealStateAccessError):  # relative -C joined onto cwd
        guard.check_git_call(["git", "-C", "wt", "pull"], cwd=world.allowed,
                             allowed_roots=world.roots)


def test_git_dir_and_work_tree_are_the_target(world):
    gd = str(world.real / ".git")
    for argv in (["git", f"--git-dir={gd}", "--work-tree", str(world.clone), "pull"],
                 ["git", "--git-dir", gd, "pull"]):
        with pytest.raises(guard.RealStateAccessError):
            guard.check_git_call(argv, cwd=str(world.clone), allowed_roots=world.roots)


def test_probe_failure_fails_closed(world):
    bad = Path(world.allowed) / "broken"
    bad.mkdir()
    (bad / ".git").write_text("gitdir: /nonexistent-t4934\n")  # unusable gitfile
    with pytest.raises(guard.RealStateAccessError):
        guard.check_git_call(["git", "pull"], cwd=str(bad), allowed_roots=world.roots)
    with pytest.raises(guard.RealStateAccessError):  # target dir does not exist
        guard.check_git_call(["git", "pull"], cwd=world.allowed + "/missing",
                             allowed_roots=world.roots)


def test_plain_non_repo_dir_under_temp_is_allowed(world):
    plain = Path(world.allowed) / "plain"
    plain.mkdir()
    guard.check_git_call(["git", "pull"], cwd=str(plain), allowed_roots=world.roots)


def test_non_repo_at_filesystem_boundary_is_allowed(world, monkeypatch):
    """CI runner /tmp is a tmpfs mount: git stops discovery at the boundary and says
    '(or any parent up to mount point /tmp)'. That is still 'not a repo', not a probe
    failure (PR #921 CI run 38352793259)."""
    plain = Path(world.allowed) / "plain"
    plain.mkdir()

    class BoundaryPopen:
        returncode = 128

        def __init__(self, *a, **k):
            pass

        def communicate(self, timeout=None):
            return "", ("fatal: not a git repository (or any parent up to mount point /tmp)\n"
                        "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM "
                        "not set).\n")

    monkeypatch.setattr(guard, "_REAL_POPEN", BoundaryPopen)
    guard.check_git_call(["git", "pull"], cwd=str(plain), allowed_roots=world.roots)


# ---- installed guard ------------------------------------------------------
def test_installed_guard_refuses_run_call_check_output(world, monkeypatch):
    guard.install(monkeypatch, world.roots, git=True, mailbox=False)
    with pytest.raises(guard.RealStateAccessError, match="allows_real_git"):
        subprocess.run(["git", "pull"], cwd=world.wt, capture_output=True)
    with pytest.raises(guard.RealStateAccessError):  # also proves the probe does not recurse
        subprocess.run(["git", "-C", str(world.wt), "push", "origin", "HEAD"])
    with pytest.raises(guard.RealStateAccessError):
        subprocess.check_output(["git", "pull"], cwd=world.wt)
    with pytest.raises(guard.RealStateAccessError):
        subprocess.call(["git", "rebase", "x"], cwd=world.wt)


def test_shell_true_string_compound_and_bash_c(world, monkeypatch):
    guard.install(monkeypatch, world.roots, git=True, mailbox=False)
    for cmd in ("git pull", "echo hi && git pull", "echo hi; git push origin HEAD",
                "bash -c 'git pull'"):
        with pytest.raises(guard.RealStateAccessError):
            subprocess.run(cmd, shell=True, cwd=world.wt, capture_output=True)
    with pytest.raises(guard.RealStateAccessError):
        subprocess.run(["bash", "-c", "git pull"], cwd=world.wt, capture_output=True)
    subprocess.run("git pull", shell=True, cwd=world.clone, capture_output=True)  # allowed


@pytest.mark.parametrize("cmd", [
    "true\ngit pull",
    "if git pull; then :; fi",
    "if true; then git pull; else :; fi",
    "while git pull; do :; done",
    "until git pull; do :; done",
    "! git pull",
    "{ git pull; }",
])
def test_shell_newlines_and_keyword_prefixes_are_segmented(world, cmd):
    got = [argv for argv, _cwd, _env in guard.commands_in(cmd, True, str(world.wt))]
    assert ["git", "pull"] in got
    with pytest.raises(guard.RealStateAccessError):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)
    _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


def test_installed_guard_allows_genuine_temp_repo(world, monkeypatch):
    guard.install(monkeypatch, world.roots, git=True, mailbox=False)
    r = subprocess.run(["git", "-C", str(world.clone), *_ID, "commit", "--allow-empty", "-q",
                        "-m", "x"], capture_output=True)
    assert r.returncode == 0


def test_popen_is_still_a_class():
    assert subprocess.Popen is not guard._REAL_POPEN  # conftest installed the guard
    assert isinstance(subprocess.Popen, type)
    assert issubclass(subprocess.Popen, guard._REAL_POPEN)


def test_default_guard_allows_tmp_path_repo(tmp_path):
    _git("init", "-q", cwd=tmp_path)
    r = subprocess.run(["git", "-C", str(tmp_path), *_ID, "commit", "--allow-empty", "-q",
                        "-m", "x"], capture_output=True)
    assert r.returncode == 0


@pytest.mark.allows_real_git
def test_marker_opts_out_of_git_guard():
    assert subprocess.Popen is guard._REAL_POPEN


# ---- mailbox --------------------------------------------------------------
# SAFETY (T-4934 incident): no test here may write to, or even attempt a delivery into,
# the real hub. Refusal tests use a FAKE hub path that does not exist and is not under a
# temp root; if the guard failed, the op would die with ENOENT/MailboxNotFound instead
# of delivering. The real hub is only ever touched by the pure (no-I/O) predicate and a
# read-only listing.
FAKE_HUB = "/nonexistent-t4934-fake-hub"


def _real_hub():
    from tools.agent_role_map import mailbox_hub
    return mailbox_hub()


def _count_new(inbox_dir):
    try:
        return len(os.listdir(inbox_dir))
    except OSError:
        return None


def test_predicate_refuses_paths_under_the_real_hub_without_io():
    hub = _real_hub()
    for p in (hub + "/orchestrator/new/x", hub + "/orchestrator", hub):
        with pytest.raises(guard.RealStateAccessError, match="allows_real_mailbox"):
            guard.check_hub_write(p, [hub], ["/tmp"], "write-open")
    guard.check_hub_write(hub + "-sibling/x", [hub], ["/tmp"], "write-open")  # not under it


def test_predicate_allows_hub_that_is_itself_temp(tmp_path):
    guard.check_hub_write(str(tmp_path / "hub" / "x"), [str(tmp_path / "hub")],
                          [str(tmp_path)], "mkdir")


def test_real_hub_untouched_by_this_module():
    # Read-only canary around the pure predicate.
    new = _real_hub() + "/orchestrator/new"
    before = _count_new(new)
    test_predicate_refuses_paths_under_the_real_hub_without_io()
    assert _count_new(new) == before


def test_fake_hub_write_primitives_refused(monkeypatch):
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", FAKE_HUB)
    for fn in (lambda: os.open(FAKE_HUB + "/orchestrator/tmp/x", os.O_WRONLY | os.O_CREAT),
               lambda: os.rename(FAKE_HUB + "/orchestrator/new/a", FAKE_HUB + "/orchestrator/cur/a"),
               lambda: os.mkdir(FAKE_HUB + "/zzz"),
               lambda: os.unlink(FAKE_HUB + "/orchestrator/new/a")):
        with pytest.raises(guard.RealStateAccessError, match="allows_real_mailbox"):
            fn()


def test_mailbox_send_into_fake_hub_refused(monkeypatch):
    from tools import mailbox
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", FAKE_HUB)
    with pytest.raises(guard.RealStateAccessError):
        mailbox.send(Path(FAKE_HUB) / "orchestrator", "guard-test", "test-harness",
                     dedupe_pending=False, provision_if_missing=True)


def test_mailbox_provision_in_fake_hub_refused(monkeypatch):
    from tools import mailbox
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", FAKE_HUB)
    with pytest.raises(guard.RealStateAccessError):
        mailbox.provision(Path(FAKE_HUB) / "orchestrator")


def test_read_only_open_in_fake_hub_not_refused(monkeypatch):
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", FAKE_HUB)
    with pytest.raises(OSError) as ei:  # reaches the OS, not the guard
        os.open(FAKE_HUB + "/no-such", os.O_RDONLY)
    assert not isinstance(ei.value, guard.RealStateAccessError)


def test_send_to_tmp_inbox_allowed(tmp_path):
    from tools import mailbox
    inbox = mailbox.provision(tmp_path / "inbox")
    assert mailbox.send(inbox, "ok", "test-harness", dedupe_pending=False)


def test_tmp_hub_override_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", str(tmp_path / "hub"))
    (tmp_path / "hub").mkdir()
    os.mkdir(tmp_path / "hub" / "x")


# ---- real Chronicle/persona state -----------------------------------------
def test_state_predicate_refuses_only_the_configured_real_roots(tmp_path):
    live = tmp_path / "stand-in-live-state"
    sibling = tmp_path / "stand-in-live-state-sibling"
    with pytest.raises(guard.RealStateAccessError, match="real Chronicle/persona state"):
        guard.check_state_write(live / "personas/artisan.policyskip.json", [live], [],
                                "write-open")
    guard.check_state_write(sibling / "x", [live], [], "write-open")


def test_installed_guard_catches_test_owned_rewrite_of_volatile_own_counter(
        tmp_path, monkeypatch):
    """The session snapshot may ignore controller churn only because the in-process
    guard still makes a test-owned write to that exact file fail immediately."""
    live = tmp_path / "stand-in-live-state"
    counter = live / "personas/artisan.policyskip.json"
    counter.parent.mkdir(parents=True)
    counter.write_text("before")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setattr(guard, "real_state_roots", lambda: [str(live)])
    guard.install(monkeypatch, [str(allowed)], git=False, mailbox=False, state=True)

    with pytest.raises(guard.RealStateAccessError, match="real Chronicle/persona state"):
        counter.write_text("test-owned rewrite")
    (allowed / "fixture.json").write_text("allowed")


def test_installed_guard_catches_test_owned_export_prune_shape_removal(
        tmp_path, monkeypatch):
    """Tripwire normalization is safe only while direct test-process deletes fail first."""
    live = tmp_path / "stand-in-live-export"
    record = live / "recovery/2026-11-04/2026-11-04T123456Z-session.session.json"
    record.parent.mkdir(parents=True)
    record.write_text("before")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setattr(guard, "real_state_roots", lambda: [str(live)])
    guard.install(monkeypatch, [str(allowed)], git=False, mailbox=False, state=True)

    with pytest.raises(guard.RealStateAccessError, match="real Chronicle/persona state"):
        record.unlink()
    assert record.exists()


@pytest.mark.allows_real_mailbox
def test_mailbox_marker_opts_out(monkeypatch):
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", FAKE_HUB)
    with pytest.raises(OSError) as ei:  # ENOENT from the OS, not RealStateAccessError
        os.unlink(FAKE_HUB + "/zz-no-such-dir/x")
    assert not isinstance(ei.value, guard.RealStateAccessError)


# ---- builtin open() / Path.write_text into the hub (reviewer item 3) -------
@pytest.fixture
def fake_hub(monkeypatch):
    monkeypatch.setenv("PANTHEON_MAILBOX_HUB", FAKE_HUB)
    return Path(FAKE_HUB)


def test_open_write_modes_refused_read_allowed(fake_hub):
    for mode in ("w", "a", "x", "r+", "wb", "ab"):
        with pytest.raises(guard.RealStateAccessError, match="allows_real_mailbox"):
            open(FAKE_HUB + "/f", mode)
    with pytest.raises(FileNotFoundError):  # read passes through to the OS
        open(FAKE_HUB + "/f")
    with pytest.raises(FileNotFoundError):
        open(FAKE_HUB + "/f", "rb")


def test_path_write_text_and_io_open_refused(fake_hub):
    import io
    with pytest.raises(guard.RealStateAccessError):
        (fake_hub / "x").write_text("a")
    with pytest.raises(guard.RealStateAccessError):
        (fake_hub / "x").write_bytes(b"a")
    with pytest.raises(guard.RealStateAccessError):
        io.open(FAKE_HUB + "/x", "w")
    with pytest.raises(guard.RealStateAccessError):
        (fake_hub / "x").open("a")


def test_symlink_from_tmp_into_hub_is_resolved(fake_hub, tmp_path):
    link = tmp_path / "lnk"
    link.symlink_to(FAKE_HUB)  # dangling by design
    with pytest.raises(guard.RealStateAccessError):
        (link / "x").write_text("a")
    with pytest.raises(guard.RealStateAccessError):
        os.mkdir(str(link / "d"))


def test_open_write_to_tmp_allowed(tmp_path):
    (tmp_path / "ok").write_text("a")
    with open(tmp_path / "ok", "a") as fh:
        fh.write("b")


@pytest.fixture
def refusals(monkeypatch):
    """Record every refusal raised by check_hub_write: mailbox swallows OSError /
    Exception around several of its sidecar writes, so a raised-and-swallowed refusal
    is only observable here."""
    seen = []
    real = guard.check_hub_write

    def rec(path, hubs, roots, what):
        try:
            return real(path, hubs, roots, what)
        except guard.RealStateAccessError:
            seen.append((what, str(path)))
            raise
    monkeypatch.setattr(guard, "check_hub_write", rec)
    return seen


@pytest.mark.parametrize("name", [
    "_check_urgent_rate_limit", "_log_urgent_downgrade", "_write_urgent_marker",
    "_record_sent", "_record_backoff", "_record_dlq_failure", "_record_ack"])
def test_each_mailbox_sidecar_write_path_is_refused(name, fake_hub, refusals, monkeypatch):
    """mailbox.py :198 :215 :231 :720 :798 :855 :1183 -- each driven against a fake hub
    configured as 'the hub'. _ensure_dir is neutralised so the FIRST write op reached is
    the open()/write_text itself, proving the open hook (not the mkdir hook)."""
    from tools import mailbox
    monkeypatch.setattr(mailbox, "_ensure_dir", lambda p, *a, **k: p)
    monkeypatch.setenv("PANTHEON_SENT_LEDGER", FAKE_HUB + "/sent.jsonl")  # for _record_sent
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: None)  # _record_sent mkdirs the parent
    inbox = fake_hub / "orchestrator"
    calls = {
        "_check_urgent_rate_limit": lambda: mailbox._check_urgent_rate_limit(inbox, "s"),
        "_log_urgent_downgrade": lambda: mailbox._log_urgent_downgrade(inbox, "s", "subj"),
        "_write_urgent_marker": lambda: mailbox._write_urgent_marker(inbox, "n"),
        "_record_sent": lambda: mailbox._record_sent(
            inbox, {"ts_ns": 1, "sender": "s", "digest": "d"}, "n"),
        "_record_backoff": lambda: mailbox._record_backoff(inbox, "n"),
        "_record_dlq_failure": lambda: mailbox._record_dlq_failure(inbox, "n"),
        "_record_ack": lambda: mailbox._record_ack(inbox, "n", "lbl"),
    }
    try:
        calls[name]()
    except guard.RealStateAccessError:
        pass  # propagating is fine too (not every path swallows)
    assert any(w == "write-open" for w, _ in refusals), (name, refusals)


# ---- T-4949: prefix commands, VAR=val, -c clusters, work tree, env= --------
# SAFETY: same stand-ins as above (world.real is a tmp_path repo playing "real"). No
# test names the real repo, a remote or the hub. Most go through the pure classifiers.
def _check_all(args, *, shell, cwd, roots, env=None):
    for argv, c, e in guard.commands_in(args, shell, cwd, env):
        guard.check_git_call(argv, c, roots, env=e)


PREFIXED = [
    "FOO=1 git pull", "env git pull", "env -i A=b git pull", "env -u HOME git pull",
    "env -- git pull", "command git pull", "command -p git pull", "time git pull",
    "time -p git pull", "nice git pull", "nice -n 5 git pull", "nice -5 git pull",
    "nohup git pull", "exec git pull", "exec -a x git pull", "timeout 5 git pull",
    "timeout -s KILL -k 2 5 git pull", "timeout --signal=TERM --preserve-status 5s git pull",
    "A=1 B=2 env C=3 nice -n 1 timeout 5 git pull",
]


@pytest.mark.parametrize("cmd", PREFIXED)
def test_commands_in_unwraps_prefixes(cmd, tmp_path):
    shell_argvs = [a for a, _c, _e in guard.commands_in(cmd, True, str(tmp_path))]
    list_argvs = [a for a, _c, _e in guard.commands_in(cmd.split(), False, str(tmp_path))]
    for got in (shell_argvs, list_argvs):
        assert ["git", "pull"] in got, got


def test_escaped_newline_continuation_keeps_git_tokens_together(world):
    """A shell backslash-newline is lexical continuation, not a safe separator."""
    cmd = "git " + "\\" + "\n" + "pull"
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.wt))]
    assert ["git", "pull"] in got, got
    with pytest.raises(guard.RealStateAccessError):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)


BS = "\\"
CONT_CASES = [
    # (id, cmd, exact segments from commands_in)
    ("even-run-then-newline", "echo " + BS + BS + "\ngit pull", [["echo", BS], ["git", "pull"]]),
    ("even-run-then-crlf", "echo " + BS + BS + "\r\ngit pull", [["echo", BS], ["git", "pull"]]),
    ("odd-run-continuation", "echo " + BS * 3 + "\npull", [["echo", BS + "pull"]]),
    ("odd-run-continuation-crlf", "echo " + BS * 3 + "\r\npull", [["echo", BS + "pull"]]),
    ("comment-ends-at-newline", "echo hi # foo " + BS + "\ngit pull", [["echo", "hi"], ["git", "pull"]]),
    ("comment-crlf", "echo hi # foo " + BS + "\r\ngit pull", [["echo", "hi"], ["git", "pull"]]),
    ("single-quote-literal", "git 'pu" + BS + "\nll'", [["git", "pu" + BS + "\nll"]]),
    ("single-quote-literal-crlf", "git 'pu" + BS + "\r\nll'", [["git", "pu" + BS + "\r\nll"]]),
    ("double-quote-continuation", 'git "pu' + BS + '\nll"', [["git", "pull"]]),
    ("double-quote-continuation-crlf", 'git "pu' + BS + '\r\nll"', [["git", "pull"]]),
    ("word-split-continuation", "git " + BS + "\npull", [["git", "pull"]]),
    ("word-split-continuation-crlf", "git " + BS + "\r\npull", [["git", "pull"]]),
    ("mid-word-continuation", "git pu" + BS + "\nll", [["git", "pull"]]),
    ("mid-word-continuation-crlf", "git pu" + BS + "\r\nll", [["git", "pull"]]),
    ("midword-hash-hides-nothing", "echo a#b; git pull", [["echo", "a#b"], ["git", "pull"]]),
    ("joined-midword-hash", "echo x" + BS + "\n#a; git pull", [["echo", "x#a"], ["git", "pull"]]),
    ("joined-midword-hash-crlf", "echo x" + BS + "\r\n#a; git pull", [["echo", "x#a"], ["git", "pull"]]),
    ("joined-midword-hash-double", "echo a" + BS + "\n" + BS + "\n#x; git pull", [["echo", "a#x"], ["git", "pull"]]),
    ("joined-midword-hash-double-crlf", "echo a" + BS + "\r\n" + BS + "\r\n#x; git pull", [["echo", "a#x"], ["git", "pull"]]),
    ("space-continuation-hash-is-comment", "echo " + BS + "\n#c; git pull", [["echo"]]),
    ("space-continuation-hash-is-comment-crlf", "echo " + BS + "\r\n#c; git pull", [["echo"]]),
    ("escaped-space-hash-midword", "echo " + BS + " #c; git pull", [["echo", " #c"], ["git", "pull"]]),
    ("midword-hash-not-comment", "git pu#x" + BS + "\nll", [["git", "pu#xll"]]),
]


@pytest.mark.parametrize("cmd,want", [c[1:] for c in CONT_CASES], ids=[c[0] for c in CONT_CASES])
def test_continuation_scanner_exact_segments(cmd, want, tmp_path):
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(tmp_path))]
    assert got == want, got


@pytest.mark.parametrize("cmd", [
    "echo x" + BS + "\n#a; git pull", "echo x" + BS + "\r\n#a; git pull",
    "echo a" + BS + "\n" + BS + "\n#x; git pull", "echo a" + BS + "\r\n" + BS + "\r\n#x; git pull",
    "echo " + BS + BS + "\ngit pull", "echo " + BS + BS + "\r\ngit pull",
    "echo hi # foo " + BS + "\ngit pull", "echo hi # foo " + BS + "\r\ngit pull",
    'git "pu' + BS + '\nll"', 'git "pu' + BS + '\r\nll"',
    "git " + BS + "\npull", "git pu" + BS + "\nll", "git pu" + BS + "\r\nll",
])
def test_continuation_scanner_guard_detects_pull(world, cmd):
    with pytest.raises(guard.RealStateAccessError):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)


@pytest.mark.parametrize("cmd", [
    "echo " + BS * 3 + "\npull", "git 'pu" + BS + "\nll'", "git 'pu" + BS + "\r\nll'",
])
def test_continuation_scanner_guard_no_false_pull(world, cmd):
    _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)


def test_strip_continuations_direct():
    f = guard._strip_continuations
    assert f("a" + BS + "\nb") == "ab"
    assert f("a" + BS + "\r\nb") == "ab"
    assert f("a" + BS + BS + "\nb") == "a" + BS + BS + "\nb"
    assert f("a" + BS * 3 + "\nb") == "a" + BS + BS + "b"
    assert f("'a" + BS + "\nb'") == "'a" + BS + "\nb'"
    assert f('"a' + BS + '\nb"') == '"ab"'
    assert f("x # c " + BS + "\ny") == "x \ny"


ANSI_C_REPRO = "echo $'a\\'b' ; git pull"
HEREDOC_REPRO = "cat <<EOF\nit's\nEOF\ngit pull"
UNPARSEABLE_SENTINEL = ["git", "__pantheon_unparseable_shell__"]


@pytest.mark.parametrize("cmd", [ANSI_C_REPRO, HEREDOC_REPRO], ids=["ansi-c", "heredoc"])
@pytest.mark.parametrize("nested", [False, True], ids=["shell-true", "nested-bash-c"])
def test_t6384_original_unparseable_repros_fail_closed(world, monkeypatch, cmd, nested):
    args, shell = (["bash", "-c", cmd], False) if nested else (cmd, True)
    got = [a for a, _c, _e in guard.commands_in(args, shell, str(world.wt))]
    assert UNPARSEABLE_SENTINEL in got, got
    with pytest.raises(guard.RealStateAccessError):
        _check_all(args, shell=shell, cwd=str(world.wt), roots=world.roots)
    with pytest.raises(guard.RealStateAccessError, match="target resolution is unknowable"):
        _check_all(args, shell=shell, cwd=str(world.clone), roots=world.roots)

    guard.install(monkeypatch, world.roots, git=True, mailbox=False)
    for cwd in (world.wt, world.clone):
        with pytest.raises(guard.RealStateAccessError):
            subprocess.run(args, shell=shell, cwd=cwd, capture_output=True, text=True)


@pytest.mark.parametrize("cmd", [
    "echo 'unterminated git pull",
    'echo "unterminated /usr/bin/git pull',
    "git pull; echo 'unterminated",
])
def test_t6384_residual_parse_failure_with_git_token_is_refused(world, cmd):
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.wt))]
    assert got == [UNPARSEABLE_SENTINEL]
    with pytest.raises(
            guard.RealStateAccessError,
            match="Use parseable shell syntax against a tmp_path repo or stub the call"):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)
    with pytest.raises(guard.RealStateAccessError, match="unparseable shell command"):
        _check_all(cmd, shell=True, cwd=world.allowed + "/missing", roots=world.roots)
    with pytest.raises(guard.RealStateAccessError, match="target resolution is unknowable"):
        _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


@pytest.mark.parametrize("cmd", [
    "printf '%s\\n' $'a\\'b'",
    "cat <<EOF\nit's\nEOF",
    "echo legitimate; echo 'unterminated",
], ids=["ansi-c", "heredoc", "git-substring"])
def test_t6384_unparseable_without_git_token_stays_out_of_scope(world, cmd):
    assert list(guard.commands_in(cmd, True, str(world.wt))) == []
    _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)


@pytest.mark.parametrize("cmd", [
    "cat <<< data\ngit pull",
    "(( 1 << 2 ))\ngit pull",
    "echo $(( 1 << 2 ))\ngit pull",
], ids=["here-string", "arithmetic-command", "arithmetic-expansion"])
def test_t6384_parseable_reviewer_tails_stay_visible(world, cmd):
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.wt))]
    assert ["git", "pull"] in got, got
    with pytest.raises(guard.RealStateAccessError):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)
    _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


@pytest.mark.parametrize("cmd", [
    "cat <<EO\\\nF\nit's\nEOF\ngit pull",
    "cat <<$'EOF'\nit's\nEOF\ngit pull",
], ids=["continued-delimiter", "ansi-c-delimiter"])
def test_t6384_unparseable_heredoc_delimiters_fail_closed(world, cmd):
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.wt))]
    assert got == [UNPARSEABLE_SENTINEL]
    with pytest.raises(guard.RealStateAccessError, match="unparseable shell command"):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)
    with pytest.raises(guard.RealStateAccessError, match="target resolution is unknowable"):
        _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


INITIAL_TEMP_CONTEXT_SWITCHES = [
    ("ansi-git-dash-C", "echo $'a\\'b'; git -C {wt} pull"),
    ("cd-ansi-git", "cd {wt}; echo $'a\\'b'; git pull"),
    ("git-dir-ansi", "GIT_DIR={gitdir} git pull; echo $'a\\'b'"),
    ("heredoc-git-dash-C", "cat <<EOF\nit's\nEOF\ngit -C {wt} pull"),
]


@pytest.mark.parametrize("_case,template", INITIAL_TEMP_CONTEXT_SWITCHES,
                         ids=[case[0] for case in INITIAL_TEMP_CONTEXT_SWITCHES])
def test_t6384_initial_temp_context_switches_are_unconditionally_refused(
        world, _case, template):
    cmd = template.format(wt=world.wt, gitdir=world.real / ".git")
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.clone))]
    assert got == [UNPARSEABLE_SENTINEL]
    with pytest.raises(guard.RealStateAccessError, match="target resolution is unknowable"):
        _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


@pytest.mark.parametrize("cmd", [
    "true\ngit pull",
    "if true; then git pull; else :; fi",
    "git " + BS + "\npull",
], ids=["newline", "compound-keywords", "continuation"])
def test_t6384_existing_t4986_parseable_shapes_still_work(world, cmd):
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.wt))]
    assert ["git", "pull"] in got, got
    with pytest.raises(guard.RealStateAccessError):
        _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)
    _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


@pytest.mark.parametrize("cmd", [
    "echo 'git pull'",
    'echo "git pull"',
    "echo ok # git pull",
])
def test_t6384_parseable_quoted_and_commented_git_text_stays_data(world, cmd):
    got = [a for a, _c, _e in guard.commands_in(cmd, True, str(world.wt))]
    assert ["git", "pull"] not in got, got
    _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)


@pytest.mark.parametrize("cmd", PREFIXED)
def test_predicate_refuses_prefixed_git_in_worktree(world, cmd):
    for args, shell in ((cmd, True), (cmd.split(), False)):
        with pytest.raises(guard.RealStateAccessError):
            _check_all(args, shell=shell, cwd=str(world.wt), roots=world.roots)
        _check_all(args, shell=shell, cwd=str(world.clone), roots=world.roots)


def test_unknown_prefix_option_fails_closed(world):
    for cmd in ("env --frobnicate git pull", "nice --weird=3 git pull",
                "timeout --bogus 5 git pull"):
        with pytest.raises(guard.RealStateAccessError):
            _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots)


def test_env_chdir_feeds_cwd(world):
    with pytest.raises(guard.RealStateAccessError):
        _check_all(f"env -C {world.wt} git pull", shell=True, cwd=str(world.clone),
                   roots=world.roots)
    with pytest.raises(guard.RealStateAccessError):
        _check_all(["env", f"--chdir={world.wt}", "git", "pull"], shell=False,
                   cwd=str(world.clone), roots=world.roots)
    _check_all(f"env -C {world.clone} git pull", shell=True, cwd=str(world.wt),
               roots=world.roots)


def test_var_assignment_git_dir_feeds_resolution(world):
    real_gd = str(world.real / ".git")
    for cmd in (f"GIT_DIR={real_gd} git pull", f"env GIT_DIR={real_gd} git pull",
                f"GIT_COMMON_DIR={real_gd} git pull"):
        with pytest.raises(guard.RealStateAccessError):
            _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)
    with pytest.raises(guard.RealStateAccessError, match="implicit work tree"):
        _check_all(f"GIT_DIR={world.clone}/.git git pull", shell=True, cwd=str(world.wt),
                   roots=world.roots)


def test_env_i_and_u_clear_inherited_git_dir(world):
    env = {**os.environ, "GIT_DIR": str(world.real / ".git")}
    with pytest.raises(guard.RealStateAccessError):
        _check_all("git pull", shell=True, cwd=str(world.clone), roots=world.roots, env=env)
    _check_all("env -i PATH=/usr/bin:/bin git pull", shell=True, cwd=str(world.clone),
               roots=world.roots, env=env)
    _check_all("env -u GIT_DIR git pull", shell=True, cwd=str(world.clone),
               roots=world.roots, env=env)


@pytest.mark.parametrize("argv", [
    ["bash", "-lc", "git pull"], ["sh", "-ec", "git pull"], ["bash", "-l", "-c", "git pull"],
    ["bash", "-o", "pipefail", "-c", "git pull"], ["bash", "-cl", "git pull"],
    ["env", "bash", "-lc", "git pull"], ["bash", "--norc", "-c", "git pull"],
])
def test_shell_flag_clusters(argv, world):
    assert ["git", "pull"] in [a for a, _c, _e in guard.commands_in(argv, False, None)]
    with pytest.raises(guard.RealStateAccessError):
        _check_all(argv, shell=False, cwd=str(world.wt), roots=world.roots)


def test_shell_without_c_is_not_a_command_string():
    got = [a for a, _c, _e in guard.commands_in(["bash", "-l", "git pull"], False, None)]
    assert got == [["bash", "-l", "git pull"]]
    got = [a for a, _c, _e in guard.commands_in(["bash", "-o", "c", "x"], False, None)]
    assert got == [["bash", "-o", "c", "x"]]


def test_installed_guard_refuses_bash_lc_and_timeout(world, monkeypatch):
    guard.install(monkeypatch, world.roots, git=True, mailbox=False)
    with pytest.raises(guard.RealStateAccessError):
        subprocess.run(["bash", "-lc", "git pull"], cwd=world.wt, capture_output=True)
    with pytest.raises(guard.RealStateAccessError):
        subprocess.run("timeout 5 git pull", shell=True, cwd=world.wt, capture_output=True)


def test_work_tree_outside_roots_or_in_real_repo_refused(world):
    gd = f"{world.clone}/.git"
    plain = Path(world.allowed) / "plain"
    plain.mkdir()
    for argv in (["git", f"--git-dir={gd}", f"--work-tree={world.real}", "checkout", "."],
                 ["git", "--git-dir", gd, "--work-tree", str(world.wt), "checkout", "."],
                 ["git", f"--git-dir={gd}", "--work-tree", str(world.real), "reset", "--hard"]):
        with pytest.raises(guard.RealStateAccessError, match="work tree"):
            guard.check_git_call(argv, cwd=str(world.clone), allowed_roots=world.roots)
    guard.check_git_call(["git", f"--git-dir={gd}", f"--work-tree={plain}", "checkout", "."],
                         cwd=str(world.clone), allowed_roots=world.roots)
    guard.check_git_call(["git", f"--git-dir={gd}", f"--work-tree={world.real}", "status"],
                         cwd=str(world.clone), allowed_roots=world.roots)  # read-only


def test_git_work_tree_env_and_prefix_refused(world):
    gd = f"{world.clone}/.git"
    env = {**os.environ, "GIT_DIR": gd, "GIT_WORK_TREE": str(world.real)}
    with pytest.raises(guard.RealStateAccessError, match="work tree"):
        guard.check_git_call(["git", "checkout", "."], cwd=str(world.clone),
                             allowed_roots=world.roots, env=env)
    with pytest.raises(guard.RealStateAccessError, match="work tree"):
        _check_all(f"GIT_DIR={gd} GIT_WORK_TREE={world.real} git checkout .", shell=True,
                   cwd=str(world.clone), roots=world.roots)


@pytest.mark.parametrize(("name", "outside", "inside"), [
    ("GIT_INDEX_FILE", ".git/index", ".git/index"),
    ("GIT_OBJECT_DIRECTORY", ".git/objects", ".git/objects"),
])
def test_git_state_path_env_must_stay_under_temp_roots(world, name, outside, inside):
    with pytest.raises(guard.RealStateAccessError, match=name):
        _check_all(f"{name}={world.real / outside} git add f", shell=True,
                   cwd=str(world.clone), roots=world.roots)
    _check_all(f"{name}={world.clone / inside} git add f", shell=True,
               cwd=str(world.clone), roots=world.roots)


def test_git_state_path_from_popen_env_is_checked(world):
    env = {**os.environ, "GIT_INDEX_FILE": str(world.real / ".git" / "index")}
    with pytest.raises(guard.RealStateAccessError, match="GIT_INDEX_FILE"):
        guard.check_git_call(["git", "add", "f"], cwd=str(world.clone),
                             allowed_roots=world.roots, env=env)


def test_non_bare_git_dir_uses_cwd_as_implicit_work_tree(world):
    gd = str(world.clone / ".git")
    with pytest.raises(guard.RealStateAccessError, match="work tree"):
        guard.check_git_call(["git", f"--git-dir={gd}", "checkout", "."],
                             cwd=str(world.wt), allowed_roots=world.roots)
    with pytest.raises(guard.RealStateAccessError, match="work tree"):
        guard.check_git_call(["git", "checkout", "."], cwd=str(world.wt),
                             allowed_roots=world.roots,
                             env={**os.environ, "GIT_DIR": gd})
    plain = Path(world.allowed) / "plain-implicit-work-tree"
    plain.mkdir()
    guard.check_git_call(["git", f"--git-dir={gd}", "checkout", "."], cwd=str(plain),
                         allowed_roots=world.roots)


def test_bare_git_dir_has_no_implicit_work_tree(world):
    bare = Path(world.allowed) / "bare.git"
    bare.mkdir()
    _git("init", "--bare", "-q", cwd=bare)
    guard.check_git_call(["git", f"--git-dir={bare}", "gc"], cwd=str(world.wt),
                         allowed_roots=world.roots)


def test_env_kwarg_git_dir_seen(world, monkeypatch):
    real_gd = str(world.real / ".git")
    with pytest.raises(guard.RealStateAccessError):
        guard.check_git_call(["git", "pull"], cwd=str(world.clone), allowed_roots=world.roots,
                             env={**os.environ, "GIT_DIR": real_gd})
    child = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    # inherited (env=None) GIT_DIR is honored...
    monkeypatch.setenv("GIT_DIR", real_gd)
    with pytest.raises(guard.RealStateAccessError):
        guard.check_git_call(["git", "pull"], cwd=str(world.clone), allowed_roots=world.roots)
    # ...but an explicit child env without it wins
    guard.check_git_call(["git", "pull"], cwd=str(world.clone), allowed_roots=world.roots,
                         env=child)


def test_git_dir_env_disables_not_a_repo_exemption(world):
    plain = Path(world.allowed) / "plain2"
    plain.mkdir()
    with pytest.raises(guard.RealStateAccessError):
        guard.check_git_call(["git", "pull"], cwd=str(plain), allowed_roots=world.roots,
                             env={**os.environ, "GIT_DIR": str(plain / "nope")})


def test_installed_guard_sees_popen_env_kwarg(world, monkeypatch):
    guard.install(monkeypatch, world.roots, git=True, mailbox=False)
    with pytest.raises(guard.RealStateAccessError):
        subprocess.run(["git", "pull"], cwd=world.clone, capture_output=True,
                       env={**os.environ, "GIT_DIR": str(world.real / ".git")})


def test_pushd_is_untracked_documented_gap(tmp_path):
    got = [(a, c) for a, c, _e in guard.commands_in("pushd /elsewhere && git pull", True,
                                                     str(tmp_path))]
    assert (["git", "pull"], str(tmp_path)) in got


# ---- T-4949 REBOUND 1: o/O inside short clusters; clustered env options ----
O_CLUSTERS = [
    ["bash", "-eo", "pipefail", "-c", "git pull"],
    ["bash", "-co", "pipefail", "git pull"],
    ["bash", "-cO", "extglob", "git pull"],
    ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", "git pull"],
]


@pytest.mark.parametrize("argv", O_CLUSTERS)
def test_shell_o_value_inside_cluster(argv, world):
    as_string = " ".join(shlex.quote(a) for a in argv)
    for args, shell in ((argv, False), (as_string, True)):
        got = [a for a, _c, _e in guard.commands_in(args, shell, None)]
        assert ["git", "pull"] in got, got
        with pytest.raises(guard.RealStateAccessError):
            _check_all(args, shell=shell, cwd=str(world.wt), roots=world.roots)
        _check_all(args, shell=shell, cwd=str(world.clone), roots=world.roots)


def test_gha_default_shell_script_is_not_a_command_string():
    argv = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "/x/script.sh"]
    assert [a for a, _c, _e in guard.commands_in(argv, False, None)] == [argv]


def test_ambiguous_shell_options_fail_closed(world):
    # `-e9` is not a shell option cluster we understand: every non-option word is a
    # candidate command string.
    argv = ["bash", "-e9", "x", "-c", "git pull"]
    with pytest.raises(guard.RealStateAccessError):
        _check_all(argv, shell=False, cwd=str(world.wt), roots=world.roots)


def test_env_clustered_options_apply_their_effects(world):
    inherited = {**os.environ, "GIT_DIR": f"{world.clone}/.git"}
    for cmd in ("env -i git pull", "env -iv git pull", "env -0i git pull"):
        with pytest.raises(guard.RealStateAccessError):
            _check_all(cmd, shell=True, cwd=str(world.wt), roots=world.roots, env=inherited)
    with pytest.raises(guard.RealStateAccessError, match="implicit work tree"):
        _check_all("env -v git pull", shell=True, cwd=str(world.wt), roots=world.roots,
                   env=inherited)  # temp GIT_DIR still uses the non-temp cwd as its work tree
    for cmd in (f"env -vC {world.wt} git pull", f"env -vC{world.wt} git pull"):
        with pytest.raises(guard.RealStateAccessError):  # clustered -C feeds the cwd
            _check_all(cmd, shell=True, cwd=str(world.clone), roots=world.roots)


def test_env_unknown_option_probes_inherited_and_cleared(world):
    inherited = {**os.environ, "GIT_DIR": f"{world.clone}/.git"}
    with pytest.raises(guard.RealStateAccessError):  # cleared env -> world.wt -> real
        _check_all("env -iZ git pull", shell=True, cwd=str(world.wt), roots=world.roots,
                   env=inherited)
    with pytest.raises(guard.RealStateAccessError):  # inherited env -> real
        _check_all("env --frob git pull", shell=True, cwd=str(world.clone),
                   roots=world.roots, env={**os.environ, "GIT_DIR": str(world.real / ".git")})


@pytest.mark.parametrize("option", [
    "--block-signal", "--block-signal=INT", "--default-signal",
    "--default-signal=TERM", "--ignore-signal", "--ignore-signal=PIPE",
    "--list-signal-handling",
])
def test_env_signal_options_keep_the_chdir_effect(world, option):
    with pytest.raises(guard.RealStateAccessError):
        _check_all(f"env -C {world.wt} {option} git pull", shell=True,
                   cwd=str(world.clone), roots=world.roots)
    _check_all(f"env -C {world.clone} {option} git pull", shell=True,
               cwd=str(world.wt), roots=world.roots)


def test_env_unknown_option_fallback_probes_prior_chdir(world):
    with pytest.raises(guard.RealStateAccessError):
        _check_all(f"env -C {world.wt} --frobnicate git pull", shell=True,
                   cwd=str(world.clone), roots=world.roots)


@pytest.mark.parametrize("argv", MUTATING)
def test_existing_shapes_unchanged_through_commands_in(world, argv):
    with pytest.raises(guard.RealStateAccessError):
        _check_all(argv, shell=False, cwd=str(world.wt), roots=world.roots)
    _check_all(argv, shell=False, cwd=str(world.clone), roots=world.roots)


# ---- T-6214 CI: passwd identity resolved once, immune to pwd patching -------
class _FakePw:
    pw_name = "fake"


def _raise_keyerror(uid):
    raise KeyError(f"getpwuid(): uid not found: {uid}")


@pytest.mark.parametrize("fake", [lambda uid: _FakePw(), _raise_keyerror],
                         ids=["no-pw_dir", "KeyError"])
def test_state_roots_survive_patched_getpwuid(fake, monkeypatch, tmp_path):
    import pwd

    before = guard.real_state_roots()
    monkeypatch.setattr(pwd, "getpwuid", fake)
    assert guard.real_state_roots() == before
    from tools import _real_state_tripwire as tw
    assert tw.real_home() is not None and tw.own_export_seats()
    tw.own_persona()
    # protection intact: a write under a real root is still refused, others allowed
    with pytest.raises(guard.RealStateAccessError):
        guard.check_state_write(before[0] + "/x", guard.real_state_roots, [], "write-open")
    guard.check_state_write(str(tmp_path / "x"), guard.real_state_roots, [], "write-open")


def test_real_sender_ledger_exact_path_is_write_guarded(tmp_path):
    """The tripwire tolerates valid live appends, so the per-test guard must cover the file.

    Tested: the exact real ``sent.jsonl`` is refused; a sibling ``sent.jsonl.tmp`` and a
    tmp-home ledger (what legitimate mailbox tests use) are not.
    """
    ledger = [r for r in guard.real_state_roots() if r.endswith("/.local/state/pantheon/sent.jsonl")]
    assert len(ledger) == 1
    with pytest.raises(guard.RealStateAccessError):
        guard.check_state_write(ledger[0], guard.real_state_roots, [], "write-open")
    guard.check_state_write(ledger[0] + ".tmp", guard.real_state_roots, [], "write-open")
    tmp_ledger = tmp_path / ".local/state/pantheon/sent.jsonl"
    guard.check_state_write(str(tmp_ledger), guard.real_state_roots, [], "write-open")


def test_no_passwd_entry_degrades_without_crash(monkeypatch):
    import importlib
    import pwd

    from tools import _real_state_tripwire as tw
    try:
        monkeypatch.setattr(pwd, "getpwuid", _raise_keyerror)
        importlib.reload(tw)
        assert tw.passwd_home() is None and tw.passwd_name() is None
        assert tw.own_persona() is None
        assert str(tw.real_home()) == tw._NO_PASSWD_HOME
        roots = guard.real_state_roots()
        assert "/var/lib/pantheon/chronicle-export" in roots  # fixed export root stays guarded
        with pytest.raises(guard.RealStateAccessError):
            guard.check_state_write("/var/lib/pantheon/chronicle-export/x",
                                    guard.real_state_roots, [], "write-open")
    finally:
        monkeypatch.undo()  # restore the real getpwuid, then rebuild the cache
        importlib.reload(tw)
    assert tw.passwd_home() is not None  # cache restored for later tests / xdist workers
