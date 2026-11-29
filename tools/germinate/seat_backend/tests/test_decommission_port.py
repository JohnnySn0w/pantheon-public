"""T-6254: the decommission port primitives, against a tmp home and a fake runner (no real
systemctl, tmux or seat; nothing outside tmp_path is touched)."""

from __future__ import annotations

import builtins
import errno
import os
from pathlib import Path

import pytest

from tools._organ_lifecycle import CommandResult
from tools.germinate.components import harness_manager_remove as R
from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend.tests.test_decommission_support import (  # noqa: F401  (autouse fixture)
    ACCOUNT, STAMP, UID, FakeSystemd, Port, no_subprocess, show_text, unit_props,
)


@pytest.fixture
def home(tmp_path):
    root = Path(os.path.realpath(tmp_path)) / "home"
    (root / ACCOUNT).mkdir(parents=True)
    return root


@pytest.fixture
def port(home):
    return Port(FakeSystemd(str(home / ACCOUNT)), home)


def h(home, rel=""):
    return f"{home}/{ACCOUNT}" + (f"/{rel}" if rel else "")


# --- observation: fixed argv, strict parsers -----------------------------------------------


def test_show_argv_is_fixed_and_exact(port):
    port._runner.units = {"a.service": unit_props("a.service")}
    port.show_units(["a.service", "p.path"])
    assert port._runner.calls[0] == (
        "/usr/bin/env", f"XDG_RUNTIME_DIR=/run/user/{UID}", "/usr/bin/systemctl", "--user", "show",
        "--property=Id,LoadState,ActiveState,SubState,UnitFileState,ExecStart,WorkingDirectory,Unit,FragmentPath",
        "--", "a.service", "p.path")


@pytest.mark.parametrize("bad", ["a b.service", "-x.service", "a.service;rm", "*.service", "a.mount", "", "a/b.service"])
def test_show_refuses_inexact_unit_names(port, bad):
    with pytest.raises(P.SeatPortError):
        port.show_units([bad])
    assert port._runner.calls == []


def test_show_refuses_duplicate_asked_units(port):
    with pytest.raises(P.SeatPortError):
        port.show_units(["a.service", "a.service"])


@pytest.mark.parametrize("stdout", [
    "Id=a.service\nLoadState=loaded\nActiveState=active\nSubState=running\n",                      # missing prop
    "Id=a.service\nLoadState=loaded\nLoadState=loaded\nActiveState=a\nSubState=s\nUnitFileState=\n",  # duplicate prop
    "Id=a.service\nBogus=1\nLoadState=loaded\nActiveState=a\nSubState=s\nUnitFileState=\n",          # unknown prop
    "Id=a.service\nLoadState=loaded\nActiveState=a\nSubState=s\nUnitFileState=\ngarbage\n",         # no '='
    "Id=b.service\nLoadState=loaded\nActiveState=a\nSubState=s\nUnitFileState=\n",                  # unasked unit
    "",                                                                                             # missing unit
    ("Id=a.service\nLoadState=loaded\nActiveState=a\nSubState=s\nUnitFileState=\n\n"
     "Id=a.service\nLoadState=loaded\nActiveState=a\nSubState=s\nUnitFileState=\n"),               # duplicate unit
])
def test_parse_show_fails_closed(stdout):
    with pytest.raises(P.AmbiguousObservation):
        P.parse_show(stdout, ["a.service"])


def test_parse_show_keeps_the_extra_properties():
    out = P.parse_show(show_text([unit_props("a.service", ExecStart="{ path=/x ; }", WorkingDirectory="/w",
                                             FragmentPath="/f", Unit="u")]), ["a.service"])
    assert out["a.service"]["ExecStart"] == "{ path=/x ; }" and out["a.service"]["FragmentPath"] == "/f"


def test_nonzero_show_is_could_not_ask(port):
    port._runner.run = lambda argv, **k: CommandResult(1, "", "Failed to connect to bus")
    with pytest.raises(P.SeatPortError):
        port.show_units(["a.service"])


def test_tmux_sessions_and_panes_parse(port):
    port._runner.sessions = ["s1", "s2"]
    port._runner.panes = [("s1", 10, "/x/y"), ("s2", 11, "/z")]
    sessions, panes = port.tmux_state()
    assert sessions == ["s1", "s2"] and panes == [("s1", 10, "/x/y"), ("s2", 11, "/z")]
    assert port._runner.calls[0] == ("/usr/bin/tmux", "-N", "list-sessions", "-F", "#{session_name}")
    assert port._runner.calls[1] == ("/usr/bin/tmux", "-N", "list-panes", "-a", "-F",
                                     "#{session_name}\t#{pane_pid}\t#{pane_current_path}")


def test_tmux_socket_is_addressed_like_the_runtime_controller(home):
    runner = FakeSystemd(h(home))
    runner.sessions = ["s"]
    port = Port(runner, home, tmux_socket="sock")
    port.tmux_state()
    assert runner.calls[0] == ("/usr/bin/tmux", "-L", "sock", "-N", "list-sessions", "-F", "#{session_name}")


@pytest.mark.parametrize("stderr", ["no server running on /tmp/tmux-1/default",
                                    "error connecting to /tmp/tmux-1/default (No such file or directory)"])
def test_tmux_no_server_is_zero_sessions_only_on_the_exact_text(port, stderr):
    port._runner.tmux_error = CommandResult(1, "", stderr)
    assert port.tmux_state() == ([], [])


@pytest.mark.parametrize("stderr", ["error connecting to /tmp/tmux-1/default (Permission denied)", "", "boom",
                                    "no server"])
def test_any_other_tmux_failure_is_could_not_ask(port, stderr):
    port._runner.tmux_error = CommandResult(1, "", stderr)
    with pytest.raises(P.SeatPortError):
        port.tmux_state()


@pytest.mark.parametrize("panes", ["s\tnotpid\t/x\n", "s\t1\trel\n", "s\t1\n", "s\t1\t/x\textra\n"])
def test_malformed_pane_lines_raise(panes):
    with pytest.raises(P.SeatPortError):
        P.parse_panes(panes)


def test_duplicate_sessions_raise():
    with pytest.raises(P.SeatPortError):
        P.parse_sessions("a\na\n")


# --- confinement and classification -------------------------------------------------------


@pytest.mark.parametrize("path", ["rel/x", "/etc/passwd", "/home/other/x", "../x", "/", "/tmp"])
def test_confine_refuses_outside_paths(port, path):
    with pytest.raises(P.SeatPortError):
        port.confine(path)


def test_confine_refuses_the_home_itself_and_unnormalized(port, home):
    for bad in (h(home), h(home) + "/", h(home, "a/../b"), h(home, "a//b"), h(home, "./a")):
        with pytest.raises(P.SeatPortError):
            port.confine(bad)
    assert port.confine(h(home, "a/b")) == h(home, "a/b")


def test_observe_tree_has_the_planners_files_shape(port, home):
    (home / ACCOUNT / "d" / "sub").mkdir(parents=True)
    (home / ACCOUNT / "d" / "f.txt").write_text("hello")
    (home / ACCOUNT / "d" / "sub" / "g.txt").write_text("x")
    files = port.observe_tree(h(home, "d"))
    assert files[h(home, "d")] == {"kind": "dir"}
    assert files[h(home, "d/f.txt")]["kind"] == "file" and files[h(home, "d/f.txt")]["size"] == 5
    import hashlib
    assert files[h(home, "d/f.txt")]["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert set(files) == {h(home, p) for p in ("d", "d/f.txt", "d/sub", "d/sub/g.txt")}
    assert R.tree_digest(files, h(home, "d")) is not None
    assert port.observe_tree(h(home, "nothing")) == {}
    assert port.observe_tree(h(home, "no/such/parent/x")) == {}


def test_observe_tree_reproduces_the_planned_digest_over_the_same_shape(port, home):
    (home / ACCOUNT / "u.service").write_text("[Unit]\n")
    files = port.observe_tree(h(home, "u.service"))
    assert R.tree_digest(files, h(home, "u.service")) == files[h(home, "u.service")]["sha256"]


def test_a_symlink_source_is_refused(port, home):
    (home / ACCOUNT / "real").write_text("x")
    os.symlink(home / ACCOUNT / "real", home / ACCOUNT / "lnk")
    with pytest.raises(P.SymlinkRefused):
        port.observe_tree(h(home, "lnk"))
    assert port.entry_kind(h(home, "lnk")) == "symlink"


def test_a_symlink_at_depth_is_refused(port, home):
    (home / ACCOUNT / "d" / "e").mkdir(parents=True)
    os.symlink("/etc", home / ACCOUNT / "d" / "e" / "evil")
    with pytest.raises(P.SymlinkRefused):
        port.observe_tree(h(home, "d"))


def test_a_symlinked_ancestor_is_refused_and_never_followed(port, home, tmp_path):
    outside = Path(os.path.realpath(tmp_path)) / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope")
    os.symlink(outside, home / ACCOUNT / "escape")
    for call in (lambda: port.observe_tree(h(home, "escape/secret.txt")), lambda: port.entry_kind(h(home, "escape/secret.txt"))):
        with pytest.raises(P.SymlinkRefused):
            call()


def test_a_fifo_is_unclassified(port, home):
    (home / ACCOUNT / "d").mkdir()
    os.mkfifo(home / ACCOUNT / "d" / "pipe")
    with pytest.raises(P.UnclassifiedRefused):
        port.observe_tree(h(home, "d"))
    assert port.entry_kind(h(home, "d/pipe")) == "other"


def test_a_socket_is_unclassified(port, home, monkeypatch):
    import socket
    (home / ACCOUNT / "d").mkdir()
    sock = socket.socket(socket.AF_UNIX)
    try:
        # AF_UNIX limits the encoded address to roughly 108 bytes on Linux;
        # CI checkout and pytest basetemp paths can exceed that before the
        # socket's own name is added. A relative bind creates the same entry
        # under the observed tree without coupling this test to path length.
        monkeypatch.chdir(home / ACCOUNT / "d")
        sock.bind("s")
        with pytest.raises(P.UnclassifiedRefused):
            port.observe_tree(h(home, "d"))
    finally:
        sock.close()


# --- secrets are never opened -------------------------------------------------------------


SECRET_NAMES = [".env", ".env.local", ".credentials.json", "x.credentials.json", "auth.json", "id_ed25519", "id_rsa",
                "tls.key", "cert.pem"]


@pytest.mark.parametrize("name", SECRET_NAMES)
def test_secret_name_pattern(name):
    assert P.is_secret_name(f"/home/x/{name}")


@pytest.mark.parametrize("name", ["id_ed25519.pub", "notes.txt", "env", "keyring.txt", "auth.json.bak"])
def test_non_secret_names(name):
    assert not P.is_secret_name(f"/home/x/{name}")


def test_no_secret_file_is_ever_opened_and_the_digest_is_metadata_only(port, home, monkeypatch):
    d = home / ACCOUNT / "d"
    d.mkdir()
    exact = d / "custom-token"  # not matched by name: only the exact-path set protects it
    for name in SECRET_NAMES:
        (d / name).write_text("SECRET-BYTES")
    exact.write_text("SECRET-BYTES")
    (d / "plain.txt").write_text("fine")
    port._secret_paths = frozenset({str(exact)})
    opened, real_os_open, real_open = [], os.open, builtins.open
    monkeypatch.setattr(os, "open", lambda p, flags, *a, **k: (opened.append(str(p)), real_os_open(p, flags, *a, **k))[1])
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    files = port.observe_tree(str(d))
    secret_basenames = set(SECRET_NAMES) | {"custom-token"}
    assert not [p for p in opened if os.path.basename(p) in secret_basenames]  # never opened by any means
    assert any(os.path.basename(p) == "plain.txt" for p in opened)  # the harness did see ordinary opens
    for name in secret_basenames:
        entry = files[f"{d}/{name}"]
        assert entry["digest"] == "metadata-only" and entry["kind"] == "file"
        import hashlib
        assert entry["sha256"] != hashlib.sha256(b"SECRET-BYTES").hexdigest()
    assert "digest" not in files[f"{d}/plain.txt"]


def test_the_metadata_digest_survives_a_rename_and_changes_with_the_file(port, home):
    d = home / ACCOUNT / "d"
    d.mkdir()
    (d / "auth.json").write_text("v1")
    before = port.observe_tree(str(d))[f"{d}/auth.json"]["sha256"]
    os.rename(d, home / ACCOUNT / "d2")
    assert port.observe_tree(h(home, "d2"))[h(home, "d2/auth.json")]["sha256"] == before
    (home / ACCOUNT / "d2" / "auth.json").write_text("v2 longer")
    assert port.observe_tree(h(home, "d2"))[h(home, "d2/auth.json")]["sha256"] != before


def test_a_caller_supplied_secret_set_is_honored_per_call(port, home):
    (home / ACCOUNT / "t").write_text("x")
    assert "digest" not in port.observe_tree(h(home, "t"))[h(home, "t")]
    assert port.observe_tree(h(home, "t"), secrets={h(home, "t")})[h(home, "t")]["digest"] == "metadata-only"


# --- quarantine: same-filesystem renameat2, no fallback ------------------------------------


def dest(home, rel):
    return f"{h(home)}/{P.QUARANTINE_BASE_REL}/{STAMP}/tree/{rel}"


def test_a_real_rename_into_the_quarantine_and_back(port, home):
    src = home / ACCOUNT / "a" / "unit.service"
    src.parent.mkdir()
    src.write_text("payload")
    d = dest(home, "a/unit.service")
    port.quarantine(str(src), d)
    assert not src.exists() and Path(d).read_text() == "payload"
    mode = os.stat(os.path.dirname(d)).st_mode & 0o777
    assert mode == 0o700  # the parents were made mkdir-only, 0700
    port.restore(d, str(src))
    assert src.read_text() == "payload" and not os.path.lexists(d)


def test_a_directory_moves_whole(port, home):
    (home / ACCOUNT / "dd" / "sub").mkdir(parents=True)
    (home / ACCOUNT / "dd" / "sub" / "f").write_text("1")
    port.quarantine(h(home, "dd"), dest(home, "dd"))
    assert Path(dest(home, "dd"), "sub", "f").read_text() == "1" and not (home / ACCOUNT / "dd").exists()


def test_an_existing_destination_is_refused_and_nothing_changes(port, home):
    (home / ACCOUNT / "a").write_text("new")
    os.makedirs(os.path.dirname(dest(home, "a")))
    Path(dest(home, "a")).write_text("old")
    with pytest.raises(P.DestinationExists):
        port.quarantine(h(home, "a"), dest(home, "a"))
    assert (home / ACCOUNT / "a").read_text() == "new" and Path(dest(home, "a")).read_text() == "old"


class _Calls:
    def __init__(self, exc=None):
        self.exc, self.calls = exc, 0

    def __call__(self, *a):
        self.calls += 1
        if self.exc:
            raise self.exc


@pytest.mark.parametrize("code,typed", [(errno.EXDEV, P.CrossDeviceRefused), (errno.ENOSYS, P.NoReplaceUnsupported),
                                        (errno.EINVAL, P.NoReplaceUnsupported), (errno.EEXIST, P.DestinationExists),
                                        (errno.ENOTEMPTY, P.DestinationExists), (errno.EISDIR, P.DestinationExists)])
def test_rename_errors_are_typed_refusals_with_no_fallback(home, code, typed, monkeypatch):
    sim = _Calls(OSError(code, os.strerror(code)))
    port = Port(FakeSystemd(h(home)), home, rename=sim)
    (home / ACCOUNT / "a").write_text("keep")
    forbidden = []
    for name in ("rename", "replace", "link", "symlink"):
        monkeypatch.setattr(os, name, lambda *a, _n=name, **k: forbidden.append(_n))
    with pytest.raises(typed):
        port.quarantine(h(home, "a"), dest(home, "a"))
    assert sim.calls == 1 and forbidden == []  # one attempt, then no os.rename / copy / link of any kind
    monkeypatch.undo()
    assert (home / ACCOUNT / "a").read_text() == "keep" and not os.path.lexists(dest(home, "a"))


def test_a_cross_device_precheck_refuses_before_any_rename(home):
    sim = _Calls()

    class Cross(Port):
        def _st_dev_entry(self, dir_fd, name):
            return 1

        def _st_dev_dir(self, dir_fd):
            return 2

    port = Cross(FakeSystemd(h(home)), home, rename=sim)
    (home / ACCOUNT / "a").write_text("keep")
    with pytest.raises(P.CrossDeviceRefused):
        port.quarantine(h(home, "a"), dest(home, "a"))
    assert sim.calls == 0 and (home / ACCOUNT / "a").read_text() == "keep"


def test_quarantine_refuses_a_symlink_source_and_a_symlinked_destination_ancestor(port, home, tmp_path):
    os.symlink("/etc/hostname", home / ACCOUNT / "lnk")
    with pytest.raises(P.SymlinkRefused):
        port.quarantine(h(home, "lnk"), dest(home, "lnk"))
    (home / ACCOUNT / "a").write_text("x")
    base = Path(h(home)) / P.QUARANTINE_BASE_REL
    base.mkdir(parents=True)
    outside = Path(os.path.realpath(tmp_path)) / "out"
    outside.mkdir()
    os.symlink(outside, base / STAMP)
    with pytest.raises(P.SymlinkRefused):
        port.quarantine(h(home, "a"), dest(home, "a"))
    assert list(outside.iterdir()) == [] and (home / ACCOUNT / "a").exists()


@pytest.mark.parametrize("src,dst", [
    ("a", "elsewhere/a"),                                    # destination not in the quarantine tree
    ("a", f"{P.QUARANTINE_BASE_REL}/{STAMP}/manifest.json"),  # not under tree/
    ("a", f"{P.QUARANTINE_BASE_REL}/baddate/tree/a"),
    (f"{P.QUARANTINE_BASE_REL}/{STAMP}/tree/a", f"{P.QUARANTINE_BASE_REL}/{STAMP}/tree/b"),  # source inside it
])
def test_quarantine_destinations_are_confined(port, home, src, dst):
    (home / ACCOUNT / "a").write_text("x")
    with pytest.raises(P.SeatPortError):
        port.quarantine(h(home, src), h(home, dst))
    assert (home / ACCOUNT / "a").exists()


def test_a_missing_source_is_a_refusal(port, home):
    with pytest.raises(P.SeatPortError):
        port.quarantine(h(home, "absent"), dest(home, "absent"))


# --- writes inside the quarantine ----------------------------------------------------------


def test_write_new_is_exclusive_and_0600(port, home):
    root = f"{h(home)}/{P.QUARANTINE_BASE_REL}/{STAMP}"
    port.create_quarantine_root(root)
    port.write_new(f"{root}/manifest.json", b'{"a":1}')
    assert Path(root, "manifest.json").read_bytes() == b'{"a":1}'
    assert os.stat(f"{root}/manifest.json").st_mode & 0o777 == 0o600
    with pytest.raises(P.DestinationExists):
        port.write_new(f"{root}/manifest.json", b"other")
    assert Path(root, "manifest.json").read_bytes() == b'{"a":1}'
    assert port.read_quarantine_file(f"{root}/manifest.json") == b'{"a":1}'
    assert port.read_quarantine_file(f"{root}/none.json") is None


def test_write_new_refuses_outside_the_quarantine(port, home):
    for bad in (h(home, "x.json"), h(home, f"{P.QUARANTINE_BASE_REL}/x.json"), "/etc/x"):
        with pytest.raises(P.SeatPortError):
            port.write_new(bad, b"x")


def test_rewrite_manifest_replaces_in_place_atomically(port, home):
    root = f"{h(home)}/{P.QUARANTINE_BASE_REL}/{STAMP}"
    port.create_quarantine_root(root)
    port.write_new(f"{root}/manifest.json", b"v1")
    port.rewrite_manifest(f"{root}/manifest.json", b"v2")
    assert Path(root, "manifest.json").read_bytes() == b"v2"
    assert sorted(os.listdir(root)) == ["manifest.json"]  # no temp left behind on success
    with pytest.raises(P.SeatPortError):
        port.rewrite_manifest(f"{root}/other.json", b"x")  # the manifest path only


def test_rewrite_manifest_refuses_a_missing_or_symlinked_manifest(port, home):
    root = f"{h(home)}/{P.QUARANTINE_BASE_REL}/{STAMP}"
    port.create_quarantine_root(root)
    with pytest.raises(P.SeatPortError):
        port.rewrite_manifest(f"{root}/manifest.json", b"x")
    os.symlink("/etc/hostname", f"{root}/manifest.json")
    with pytest.raises(P.SeatPortError):
        port.rewrite_manifest(f"{root}/manifest.json", b"x")
    with pytest.raises(P.SymlinkRefused):
        port.read_quarantine_file(f"{root}/manifest.json")


def test_a_failed_rewrite_leaves_the_manifest_intact_and_the_temp_as_evidence(port, home, monkeypatch):
    root = f"{h(home)}/{P.QUARANTINE_BASE_REL}/{STAMP}"
    port.create_quarantine_root(root)
    port.write_new(f"{root}/manifest.json", b"v1")

    def boom(*a, **k):
        raise OSError(errno.EIO, "disk")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        port.rewrite_manifest(f"{root}/manifest.json", b"v2")
    monkeypatch.undo()
    assert Path(root, "manifest.json").read_bytes() == b"v1"
    assert [n for n in os.listdir(root) if n.startswith(".manifest.json.tmp-")]  # left in place, never cleaned up


def test_systemd_actuation_argv_is_fixed(port):
    port._runner.units = {"a.service": unit_props("a.service", "loaded", "active", file_state="enabled")}
    port.disable_now("a.service")
    port.enable_now("a.service")
    port.reset_failed(["a.service"])
    port.daemon_reload()
    prefix = ("/usr/bin/env", f"XDG_RUNTIME_DIR=/run/user/{UID}", "/usr/bin/systemctl", "--user")
    assert port._runner.calls == [prefix + ("disable", "--now", "--", "a.service"),
                                  prefix + ("enable", "--now", "--", "a.service"),
                                  prefix + ("reset-failed", "--", "a.service"), prefix + ("daemon-reload",)]
    with pytest.raises(P.SeatPortError):
        port.disable_now("a.path")  # actuation stays .service/.timer
