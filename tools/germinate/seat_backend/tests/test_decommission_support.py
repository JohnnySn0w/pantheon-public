"""T-6254 shared test support: a fake systemd/tmux runner, a tmp "home", op builders, and the
test-wide subprocess guard. Contains no tests of its own."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tools._organ_lifecycle import CommandResult
from tools.germinate.components import harness_manager_remove as R
from tools.germinate.seat_backend import decommission_handlers as H
from tools.germinate.seat_backend import decommission_port as P
from tools.germinate.seat_backend import decommission_receipt as RC
from tools.persona_installer import InstallOperation

ACCOUNT, PERSONA, UID = "seat", "artisan", 1009
STAMP = "20261118T120000Z"
BINDING = RC.HostBinding("host-a", "rev-1")
CONTROLLER = f"pantheon-runtime-controller@{PERSONA}.service"
TIMER = f"pantheon-x@{PERSONA}.timer"
SCOPE = R.RUNTIME_SCOPE_UNIT
SESSION = "seat-tmux"
BANNED_ARGV = {"userdel", "deluser", "loginctl", "revoke", "purge", "rm", "rmdir", "unlink", "shred"}


@pytest.fixture(autouse=True)
def no_subprocess(monkeypatch, tmp_path_factory):
    """No test here may shell out or resolve a real binary: every command goes through the fake runner.
    PATH is an empty dir, and which / exec* / spawn* / subprocess / os.system all raise."""

    def boom(*a, **k):
        raise AssertionError("a real process or binary lookup was attempted by a decommission test or module")

    monkeypatch.setenv("PATH", str(tmp_path_factory.mktemp("empty-path")))
    monkeypatch.setattr(shutil, "which", boom)
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, boom)
    for name in ("system", "popen", "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe",
                 "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe", "posix_spawn",
                 "posix_spawnp", "fork"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, boom)


def unit_props(unit, load="loaded", active="inactive", sub="dead", file_state="disabled", **extra):
    props = {"Id": unit, "LoadState": load, "ActiveState": active, "SubState": sub, "UnitFileState": file_state}
    props.update(extra)
    return props


def show_text(props_list):
    return "\n\n".join("\n".join(f"{k}={v}" for k, v in props.items()) for props in props_list) + "\n"


class FakeSystemd:
    """A CommandRunner over a unit model and a tmux model. Records every argv; refuses
    anything that is not one of the fixed shapes."""

    def __init__(self, home):
        self.home = home
        self.units: dict[str, dict] = {}
        self.sessions: list[str] = []
        self.panes: list[tuple[str, int, str]] = []
        self.calls: list[tuple[str, ...]] = []
        self.tmux_error: CommandResult | None = None
        self.stuck: set[str] = set()  # units whose disable --now does not take
        self.fragments: dict[str, str] = {}  # unit -> unit-file path (daemon-reload drops the unit when it is gone)

    def run(self, argv, *, env=None, timeout=None, pass_fds=()):
        argv = list(argv)
        self.calls.append(tuple(argv))
        assert not (BANNED_ARGV & set(argv)), argv
        assert env is None and timeout is None and not pass_fds
        if argv[0] == "/usr/bin/tmux":
            return self._tmux(argv)
        assert argv[:4] == ["/usr/bin/env", f"XDG_RUNTIME_DIR=/run/user/{UID}", "/usr/bin/systemctl", "--user"], argv
        verb, rest = argv[4], argv[5:]
        if verb == "show":
            assert rest[0].startswith("--property=") and rest[1] == "--"
            blocks = []
            for unit in rest[2:]:
                blocks.append(self.units.get(unit) or unit_props(unit, load="not-found", file_state=""))
            return CommandResult(0, show_text(blocks), "")
        if verb == "disable":
            assert rest[0] == "--now" and rest[1] == "--"
            unit = rest[2]
            if unit not in self.stuck and unit in self.units:
                self.units[unit].update(UnitFileState="disabled", ActiveState="inactive", SubState="dead")
                if unit.startswith(R.CONTROLLER_STEM):
                    self.units.pop(SCOPE, None)
                    self.sessions = [s for s in self.sessions if s != SESSION]
                    self.panes = [p for p in self.panes if p[0] != SESSION]
            return CommandResult(0, "", "")
        if verb == "enable":
            assert rest[0] == "--now" and rest[1] == "--"
            unit = rest[2]
            if unit not in self.stuck and unit in self.units and self.units[unit]["LoadState"] == "loaded":
                self.units[unit].update(UnitFileState="enabled", ActiveState="active", SubState="running")
            return CommandResult(0, "", "")
        if verb == "reset-failed":
            assert rest[0] == "--"
            return CommandResult(0, "", "")
        if verb == "daemon-reload":
            for unit, path in self.fragments.items():
                spec = self.units.get(unit)
                if spec and spec["ActiveState"] == "inactive" and not os.path.lexists(path):
                    spec.update(LoadState="not-found", UnitFileState="")
                if spec and spec["LoadState"] == "not-found" and os.path.lexists(path):
                    spec.update(LoadState="loaded", UnitFileState="disabled")
            return CommandResult(0, "", "")
        raise AssertionError(f"unexpected systemctl verb {argv}")

    def _tmux(self, argv):
        assert argv[0] == "/usr/bin/tmux"
        rest = argv[1:]
        if rest[:2] == ["-L", "sock"]:
            rest = rest[2:]
        assert rest[0] == "-N", argv
        if self.tmux_error is not None:
            return self.tmux_error
        if not self.sessions and not self.panes:
            return CommandResult(1, "", "no server running on /tmp/tmux-1009/default")
        if rest[1] == "list-sessions":
            return CommandResult(0, "".join(f"{s}\n" for s in self.sessions), "")
        assert rest[1] == "list-panes" and rest[2] == "-a"
        return CommandResult(0, "".join(f"{s}\t{pid}\t{cwd}\n" for s, pid, cwd in self.panes), "")

    def verbs(self):
        return [c[4] for c in self.calls if c[0] != "/usr/bin/tmux"]


class Port(P._DecommissionOps):
    """Test-only: the port's operations with a fake runner and a tmp home, no dark gate."""

    touched: list

    def confine(self, path):
        out = super().confine(path)
        self.touched.append(out)  # every path any port operation touches goes through confine
        return out

    def __init__(self, runner, home_root, *, secrets=(), rename=None, tmux_socket=None):
        self.touched = []
        self._wire(runner, uid=UID, account=ACCOUNT, home_root=str(home_root), tmux_socket=tmux_socket,
                   secret_paths=secrets, rename=rename, owner_uid=os.getuid())


class Handler(H._LiveDecommissionHandlerOps):
    """Test-only handler: wired without the dark gate."""

    def __init__(self, port, binding, host, peer, clock, **kw):
        self._wire(port, binding, host, peer, clock, **kw)


def clean_peer(**over):
    peer = {
        "peer_units": {},
        "remediation": {"observed_at": "2026-11-18T12:00:00Z",
                        "maintenance": {"expires": "2026-11-18T14:00:00Z"}, "seat_state": None},
        "remediation_unit": {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "static"},
        "receivers": {},
    }
    peer.update(over)
    return peer


class Env:
    """A tmp home, a seat with a unit file and a state dir, a fake systemd and a handler."""

    def __init__(self, tmp_path, *, with_state_secret=False):
        self.root_dir = Path(os.path.realpath(tmp_path))
        self.home_root = self.root_dir / "home"
        self.home = f"{self.home_root}/{ACCOUNT}"
        os.makedirs(self.home)
        self.systemd = FakeSystemd(self.home)
        self.unit_file = f"{self.home}/.config/systemd/user/pantheon-x@.timer"
        self.state_dir = f"{self.home}/.local/state/pantheon/personas/{PERSONA}"
        os.makedirs(os.path.dirname(self.unit_file))
        os.makedirs(f"{self.state_dir}/runtime-controller")
        Path(self.unit_file).write_text("[Timer]\nOnCalendar=daily\n")
        Path(f"{self.state_dir}/runtime-controller/state.json").write_text('{"a": 1}')
        if with_state_secret:
            Path(f"{self.state_dir}/auth.json").write_text('{"token": "SECRET-BYTES"}')
        self.root = f"{self.home}/{P.QUARANTINE_BASE_REL}/{STAMP}"
        self.manifest_path = f"{self.root}/manifest.json"
        self.host = (BINDING.host_id, BINDING.placement_revision)
        self.peer = clean_peer()
        self.now = "2026-11-18T12:00:00Z"
        self.systemd.units = {
            TIMER: unit_props(TIMER, "loaded", "active", "waiting", "enabled"),
            CONTROLLER: unit_props(CONTROLLER, "loaded", "active", "running", "enabled"),
            SCOPE: unit_props(SCOPE, "loaded", "active", "running", ""),
        }
        self.systemd.fragments = {TIMER: self.unit_file, CONTROLLER: self.unit_file}
        self.systemd.sessions = [SESSION]
        self.systemd.panes = [(SESSION, 4242, f"{self.state_dir}/runtime-controller")]
        self.port = Port(self.systemd, self.home_root)
        self.handler = Handler(self.port, BINDING, lambda: self.host, lambda: self.peer, lambda: self.now)
        self.moves = self._digest_moves()

    # --- the plan, hand-built in the planner's op shape ---------------------------------

    def _digest_moves(self):
        out = []
        for source in (self.unit_file, f"{self.state_dir}/runtime-controller"):
            files = self.port.observe_tree(source)
            out.append({"source": source, "destination": f"{self.root}/tree/{source[len(self.home) + 1:]}",
                        "kind": files[source]["kind"], "sha256": R.tree_digest(files, source),
                        "bytes": R.tree_bytes(files, source)})
        return out

    def body(self):
        return {
            "schema": R.RECORD_SCHEMA, "persona": PERSONA, "account": ACCOUNT, "role": "x", "stamp": STAMP,
            "anchor": "operator:T-1", "plan_revision": "rev-abc", "instance_yaml_sha256": "0" * 64,
            "quarantine_root": self.root, "pause_id": "p1",
            "units": [{"unit": TIMER, "pre": dict(R.UP)}, {"unit": CONTROLLER, "pre": dict(R.UP)}],
            "moves": self.moves, "absent": [], "retained": [],
            "secrets_retained": [{"path": f"{self.state_dir}/auth.json", "source": "harness"}],
            "secrets_underivable": [], "routing_residue": ["instance.yaml: roles.x"], "cross_seat_residue": [],
            "outcome": "decommissioned-with-residue", "peer_coverage": [], "root_half": "observe-only",
            "root_ops": "none",
        }

    def op(self, op_id, kind, target, precondition, desired, **prov):
        pinned = {"systemd_manager": "user", "account": ACCOUNT, "xdg_runtime_dir": f"/run/user/{UID}"}
        return InstallOperation(op_id, 2, kind, target, {"user_bus": "reachable"} | precondition, pinned | desired,
                                {}, "seat", ACCOUNT, {"quarantine_root": self.root, **prov})

    def plan(self):
        body = self.body()
        ops = [self.op("rm-record", "harness.decommission-record", self.manifest_path, {"record_sha256": "absent"},
                       {"action": "record", "document": R.canonical(body), "sha256": R.digest(body),
                        "status": "staged", "write": "atomic-fsync", "anchor": "operator:T-1", "peer_coverage": "",
                        "remediation_veto": "required",
                        "postconditions": R.encode([R.check("record", sha256=R.digest(body), status="staged")])})]
        for name in (TIMER, CONTROLLER):
            ctrl = name == CONTROLLER
            checks = [R.check("unit-fields", unit=name, **R.DOWN)]
            extra = {}
            if ctrl:
                checks += [R.check("unit-gone", unit=SCOPE), R.check("session-absent", session=SESSION)]
                extra = {"undo": "daemon-reload-then-enable", "requires_restored": ",".join(m["source"] for m in self.moves),
                         "escalation_recipient": "recovery", "scope_unit": SCOPE, "session": SESSION,
                         "peer_coverage": "", "remediation_veto": "required"}
            ops.append(self.op(f"rm-unit-{name[:12]}", "harness.decommission-unit", name, dict(R.UP),
                               {"action": "disable-now", "unit": name, "reset_failed": "true",
                                "postconditions": R.encode(checks)} | extra))
        for m in self.moves:
            ops.append(self.op(f"rm-move-{m['source'][-12:]}", "harness.decommission-move", m["source"],
                               {"source_sha256": m["sha256"], "destination": "absent"},
                               {"action": "quarantine", "source": m["source"], "destination": m["destination"],
                                "entry_kind": m["kind"], "sha256": m["sha256"], "bytes": str(m["bytes"]),
                                "rename": "same-filesystem", "follow_symlinks": "never",
                                "postconditions": R.encode([R.check("path-absent", path=m["source"]),
                                                            R.check("path-digest", path=m["destination"], sha256=m["sha256"])])}))
        gone = [TIMER, CONTROLLER]
        ops.append(self.op("rm-reload", "harness.decommission-unit", f"{ACCOUNT}:daemon-reload", {},
                           {"action": "daemon-reload", "postconditions": R.encode([R.check("unit-gone", unit=u) for u in gone])}))
        checks = [R.check("unit-gone", unit=u) for u in gone + [SCOPE]]
        checks += [R.check("path-absent", path=m["source"]) for m in self.moves]
        checks += [R.check("path-digest", path=m["destination"], sha256=m["sha256"]) for m in self.moves]
        checks += [R.check("session-absent", session=SESSION), R.check("record", sha256=R.digest(body), status="committed")]
        ops.append(self.op("rm-commit", "harness.decommission-commit", f"{ACCOUNT}:decommission", {"record_status": "staged"},
                           {"status": "committed", "record_path": self.manifest_path, "outcome": "x", "residue": "r",
                            "postconditions": R.encode(checks)}))
        first = next(i for i, o in enumerate(ops) if o.target == CONTROLLER)
        return [self._escalating(o) if i >= first else o for i, o in enumerate(ops)]

    @staticmethod
    def _escalating(op):
        import dataclasses
        return dataclasses.replace(op, desired={**op.desired, "escalate_on_halt": "true"})

    def of(self, ops, kind, contains=""):
        return next(o for o in ops if o.kind == kind and contains in (o.target + o.operation_id))

    def run_all(self, ops=None):
        """Execute the whole plan through preflight/execute/verify; returns the mutations."""
        ops = ops or self.plan()
        mutations = []
        for op in ops:
            pre = self.handler.preflight(op)
            assert pre.ok, (op.operation_id, pre.detail)
            intent = self.handler.rollback_intent(op)
            mutation, evidence = self.handler.execute(op)
            assert evidence.ok, evidence
            ver = self.handler.verify_operation(op)
            assert ver.ok, (op.operation_id, ver.detail)
            mutations.append((op, intent, mutation))
        return mutations

    def read_manifest(self):
        return json.loads(Path(self.manifest_path).read_text())
