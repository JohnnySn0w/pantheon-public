"""T-6587 PR-2: the autodeploy argv builders, pinned as golden literals.

The literals below were captured from the timer's step functions BEFORE the argv was
factored into pure builders (``fetch_argv`` ... ``is_active_argv``). They pin that the
timer's argv (and timeouts) are byte-identical (Recovery Q3/K3: the K3 rsync argv, no
``--delay-updates``), and that the new ``source_dir``/``deploy_dir``/``run=`` parameters
change nothing at their defaults. Hermetic: every call goes through a recording stub.
"""

from __future__ import annotations

import subprocess

import pytest

import tools.kino_pwa_autodeploy as ad

SRC = "/home/claude/pantheon-pwa"
SHA = "a" * 40
PREFIX = ["sudo", "-nu", "claude", "bash", "-c"]

GOLDEN = {
    "fetch": (PREFIX + [f"git -C {SRC} fetch origin main"], 60),
    "rev_parse_origin": (PREFIX + [f"git -C {SRC} rev-parse origin/main"], 60),
    "pull": (PREFIX + [f"git -C {SRC} pull --ff-only origin main"], 60),
    "head": (PREFIX + [f"git -C {SRC} rev-parse HEAD"], 60),
    "build": (PREFIX + [f"export PATH=/home/claude/.bun/bin:$PATH; cd {SRC} && bun run build:web"], 600),
    "smoke": (PREFIX + [f"export PATH=/home/claude/.bun/bin:$PATH; cd {SRC} && bun run smoke:build"], 120),
    "rsync": (
        PREFIX
        + [
            "rsync -a --chmod=g-w --exclude node_modules --exclude .git --exclude web/node_modules "
            f"{SRC}/ /opt/pantheon-pwa/"
        ],
        300,
    ),
    "archive": (
        PREFIX + [f"set -o pipefail; mkdir -p /tmp/x/y && git -C {SRC} archive {SHA} | tar -x -C /tmp/x/y"],
        60,
    ),
    "restart": (["sudo", "systemctl", "restart", "kino"], 60),
    "is_active": (["sudo", "systemctl", "is-active", "kino"], 60),
}


class _Recorder:
    def __init__(self, stdout="active\n"):
        self.calls: list[tuple[list[str], int]] = []
        self.stdout = stdout

    def __call__(self, cmd, timeout):
        self.calls.append((list(cmd), timeout))
        return subprocess.CompletedProcess(cmd, 0, self.stdout, "")


def test_timer_step_argv_and_timeouts_are_byte_identical(monkeypatch):
    rec = _Recorder()  # "active" answers the is-active poll at once; the other steps ignore stdout
    monkeypatch.setattr(ad, "_run", rec)
    ad.fetch_origin_sha()
    ad.advance_source()
    ad.verify_source_head("x")
    ad.build()
    ad.smoke()
    ad.rsync_to_deploy()
    ad.materialize_revision(SHA, "/tmp/x/y")
    ad.restart_kino()
    ad.verify_active()
    names = ["fetch", "rev_parse_origin", "pull", "head", "build", "smoke", "rsync", "archive", "restart", "is_active"]
    assert rec.calls == [GOLDEN[n] for n in names]


def test_builders_at_their_defaults_equal_the_golden_argv():
    assert ad.fetch_argv() == GOLDEN["fetch"][0]
    assert ad.rev_parse_origin_argv() == GOLDEN["rev_parse_origin"][0]
    assert ad.pull_argv() == GOLDEN["pull"][0]
    assert ad.head_argv() == GOLDEN["head"][0]
    assert ad.build_argv() == GOLDEN["build"][0]
    assert ad.smoke_argv() == GOLDEN["smoke"][0]
    assert ad.rsync_argv() == GOLDEN["rsync"][0]
    assert ad.archive_argv(SHA, "/tmp/x/y") == GOLDEN["archive"][0]
    assert ad.restart_argv() == GOLDEN["restart"][0]
    assert ad.is_active_argv() == GOLDEN["is_active"][0]


def test_the_rsync_argv_keeps_the_k3_flags_and_has_no_delay_updates():
    inner = ad.rsync_argv("/s", "/d")[-1]
    assert inner == "rsync -a --chmod=g-w --exclude node_modules --exclude .git --exclude web/node_modules /s/ /d/"
    assert "--delay-updates" not in inner and "--delete" not in inner


def test_parameters_substitute_only_their_own_path():
    assert ad.rsync_argv("/s", "/d")[-1].endswith(" /s/ /d/")
    assert ad.archive_argv(SHA, "/stage", "/repo")[-1] == (
        f"set -o pipefail; mkdir -p /stage && git -C /repo archive {SHA} | tar -x -C /stage"
    )
    assert ad.build_argv("/b", "/shim")[-1] == "export PATH=/shim:$PATH; cd /b && bun run build:web"
    assert ad.smoke_argv("/b", "/shim")[-1] == "export PATH=/shim:$PATH; cd /b && bun run smoke:build"
    assert ad.head_argv("/repo")[-1] == "git -C /repo rev-parse HEAD"
    assert ad.rev_list_argv("/repo", 7)[-1] == "git -C /repo rev-list --topo-order --reverse -n 7 --all"


def test_the_run_parameter_replaces_the_subprocess_wrapper(monkeypatch):
    monkeypatch.setattr(ad, "_run", lambda *_a, **_k: pytest.fail("the timer's _run must not be used when run= is given"))
    rec = _Recorder()
    assert ad.build("/b", bun_path="/shim", run=rec) == (True, "")
    assert ad.smoke("/b", bun_path="/shim", run=rec) == (True, "")
    assert ad.rsync_to_deploy("/s", "/d", run=rec) == (True, "")
    assert ad.materialize_revision(SHA, "/stage", "/repo", run=rec) == (True, "")
    assert ad.restart_kino(run=rec) == (True, "")
    assert ad.verify_active(run=rec) == (True, "active")
    assert [c for c, _t in rec.calls][2] == ad.rsync_argv("/s", "/d")
    assert [c for c, _t in rec.calls][3] == ad.archive_argv(SHA, "/stage", "/repo")


def test_install_deps_argv_refuses_the_source_checkout_and_anything_under_it():
    for refused in (ad.SOURCE_DIR, ad.SOURCE_DIR + "/", ad.SOURCE_DIR + "/web", ad.SOURCE_DIR + "/a/b"):
        with pytest.raises(ValueError, match="source checkout"):
            ad.install_deps_argv(refused)
    for aliased in ("/home/claude//pantheon-pwa", "/home/claude/./pantheon-pwa/web", "/home/claude/pantheon-pwa//", "//home/claude/pantheon-pwa/web"):
        with pytest.raises(ValueError, match="source checkout"):  # pure argv test: nothing runs
            ad.install_deps_argv(aliased)
    for unsafe in ("", "relative/dir", "/a/../b", "/a b", "/a;rm"):
        with pytest.raises(ValueError, match="not a safe absolute path"):
            ad.install_deps_argv(unsafe)


def test_install_deps_argv_is_frozen_and_runs_as_claude_in_the_given_dir():
    argv = ad.install_deps_argv("/stage/abc-1/web", "/shim")
    assert argv == PREFIX + ["export PATH=/shim:$PATH; cd /stage/abc-1/web && bun install --frozen-lockfile"]
    assert "--frozen-lockfile" in argv[-1]


def test_materialize_still_refuses_a_bad_sha_or_path():
    rec = _Recorder()
    assert not ad.materialize_revision("abc", "/s/x", run=rec)[0]
    assert not ad.materialize_revision(SHA, "../x", run=rec)[0]
    assert rec.calls == []


def test_verify_active_polls_on_the_injected_clock_and_never_really_sleeps():
    clock = {"t": 0.0}
    naps: list[float] = []

    def sleep(seconds):
        naps.append(seconds)
        clock["t"] += seconds

    rec = _Recorder(stdout="activating\n")
    ok, detail = ad.verify_active(run=rec, now=lambda: clock["t"], sleep=sleep)
    assert not ok and "is-active timeout" in detail and "activating" in detail
    assert naps and all(n == ad.ISACTIVE_POLL_INTERVAL for n in naps)
    assert len(rec.calls) == len(naps) == ad.ISACTIVE_TIMEOUT // ad.ISACTIVE_POLL_INTERVAL
