"""T-6254: structural darkness. The production port and handler refuse BEFORE any argv is built or any
runner method is touched; no real binary can be resolved; every recorded argv is a fixed absolute binary;
nothing any test touched lies outside its tmp_path."""

from __future__ import annotations

import os
import shutil

import pytest

from tools.germinate.seat_backend import decommission_handlers as H
from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend import decommission_receipt as RC
from tools.germinate.seat_backend import ports
from tools.germinate.seat_backend.tests.test_decommission_support import Env, no_subprocess  # noqa: F401


class ExplodingRunner:
    """Every method (and every attribute) raises; ``touched`` records any use."""

    touched = 0

    def __getattribute__(self, name):
        if name == "touched":
            return object.__getattribute__(self, name)
        type(self).touched += 1
        raise AssertionError(f"the runner was touched ({name})")


BUILDERS = [(P, n) for n in ("show_argv", "tmux_argv", "daemon_reload_argv", "_check_units")] + [
    (ports, n) for n in ("user_manager_prefix", "show_argv", "list_units_argv", "list_unit_files_argv",
                         "disable_now_argv", "enable_now_argv", "reset_failed_argv")]


@pytest.mark.parametrize("persona", sorted(ports.LIVE_ACTUATION_ENABLED) + ["unlisted-persona"])
def test_construction_refuses_before_any_argv_is_built_or_runner_touched(persona, monkeypatch):
    built = []
    for mod, name in BUILDERS:
        monkeypatch.setattr(mod, name, lambda *a, _n=name, **k: built.append(_n))
    ExplodingRunner.touched = 0
    runner = ExplodingRunner()
    with pytest.raises(ports.LiveActuationDisabled):
        P.LiveDecommissionPort(persona, runner, account="seat", uid=1009)
    with pytest.raises(ports.LiveActuationDisabled):
        H.LiveDecommissionHandler(persona, object(), RC.HostBinding("h", "r"), lambda: ("h", "r"), dict, lambda: "")
    assert built == [] and ExplodingRunner.touched == 0


def test_the_autouse_scrub_makes_a_real_binary_unresolvable():
    assert os.listdir(os.environ["PATH"]) == []
    with pytest.raises(AssertionError):
        shutil.which("systemctl")
    with pytest.raises(AssertionError):
        os.execv("/usr/bin/systemctl", ["systemctl"])
    import subprocess
    with pytest.raises(AssertionError):
        subprocess.run(["/usr/bin/tmux", "ls"])
    with pytest.raises(AssertionError):
        subprocess.Popen(["/usr/bin/systemctl"])


def test_every_recorded_argv_starts_with_a_fixed_absolute_binary_and_no_path_leaves_tmp(tmp_path):
    env = Env(tmp_path)
    env.run_all()
    assert env.systemd.calls
    for argv in env.systemd.calls:
        if argv[0] == "/usr/bin/tmux":
            assert argv[1] == "-N" or argv[1] == "-L"
        else:
            assert argv[:4] == ("/usr/bin/env", "XDG_RUNTIME_DIR=/run/user/1009", "/usr/bin/systemctl", "--user")
        assert all(os.path.isabs(a) for a in argv[:1])
    assert env.port.touched
    for path in env.port.touched:
        assert path.startswith(str(env.root_dir) + "/"), path
