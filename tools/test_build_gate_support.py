"""Shared fixtures for the build_gate tests (no tests here)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from tools.build_gate import build_gate as bg

SEAT = "b-test"
BASE = "a" * 40
REPO = "echo-prismatic"
SCRIPTS = [{"path": "tools/broker-acl-proof/run_proof.py", "interp": "python3"},
           {"path": "tools/setup-models.sh", "interp": "bash"}]


def make_cfg(**over) -> dict:
    cfg = {**bg.DEFAULTS, "seats": [SEAT], "release_seats": [SEAT],
           "repos": {REPO: {"url": "file:///nonexistent", "presets": ["presmoke", "release", "demo-installer"],
                            "scripts": SCRIPTS, "pytest_dirs": ["tools/tests"]},
                     "plain": {"url": "file:///nonexistent", "presets": []}},
           "demo_update_base_url": "https://updates.example.test/"}
    cfg.update(over)
    return cfg


def parse(cmd: str, cfg: dict | None = None, seat: str = SEAT):
    return bg.parse_run(bg.split_command(cmd), cfg or make_cfg(), seat)


def run_cmd(body: str, extra: str = "", base: str = BASE, repo: str = REPO) -> str:
    return f"run {repo} --base {base} {extra} -- {body}"


def git(*args, cwd, env=None, check=True) -> str:
    e = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
         "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
         "GIT_COMMITTER_EMAIL": "t@t", **(env or {})}
    p = subprocess.run(["git", *args], cwd=cwd, env=e, capture_output=True, text=True)
    if check and p.returncode:
        raise AssertionError(f"git {args} failed: {p.stderr}")
    return p.stdout.strip()


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="bgtest-")
        self.addCleanup(self._td.cleanup)
        self.tmp = self._td.name

    def path(self, *p) -> str:
        return os.path.join(self.tmp, *p)

    def make_repo(self, name="origin", files=None) -> tuple[str, str]:
        """A real git repo with one commit; returns (path, sha)."""
        d = self.path(name)
        os.makedirs(d)
        git("init", "-q", "-b", "main", cwd=d)
        for rel, body in (files or {"README": "x\n"}).items():
            fp = os.path.join(d, rel)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w") as fh:
                fh.write(body)
        git("add", "-A", cwd=d)
        git("commit", "-q", "-m", "c1", cwd=d)
        return d, git("rev-parse", "HEAD", cwd=d)

    def commit(self, repo, rel, body, msg="c") -> str:
        fp = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w") as fh:
            fh.write(body)
        git("add", "-A", cwd=repo)
        git("commit", "-q", "-m", msg, cwd=repo)
        return git("rev-parse", "HEAD", cwd=repo)

    def bundle(self, repo, base, tip_ref="HEAD", ref="refs/heads/snap") -> bytes:
        git("update-ref", ref, tip_ref, cwd=repo)
        out = self.path("b.bundle")
        git("bundle", "create", out, f"^{base}", ref, cwd=repo)
        with open(out, "rb") as fh:
            return fh.read()

    def private_dirs(self, path) -> str:
        """Create nested dirs under the tmp root, each 0700 (what the gate itself would create)."""
        cur = self.tmp
        for part in os.path.relpath(path, self.tmp).split(os.sep):
            cur = os.path.join(cur, part)
            if not os.path.isdir(cur):
                os.mkdir(cur, 0o700)
            os.chmod(cur, 0o700)
        return path

    def write_exec(self, name, body) -> str:
        p = self.path(name)
        with open(p, "w") as fh:
            fh.write(body)
        os.chmod(p, 0o755)
        return p


HELPER_STUB = '''import os, sys
sys.path.insert(0, {root!r})
from tools.build_gate import build_gate as g
cfg = g.load_config({cfg!r}, os.getuid())
sys.exit(g.fetch_helper_main(sys.argv[1:], cfg))
'''
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RemoteCase(TmpCase):
    """A real origin repo, a mirror root, and a fetch-helper stub (direct invocation, no sudo)."""

    def setUp(self):
        super().setUp()
        self.origin, self.sha = self.make_repo("origin", {"README": "x\n", "tools/a.py": "print(1)\n"})
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.origin)
        self.cfg_path = self.path("config.json")
        self.stub = self.path("helper_stub.py")
        self.cfg = self.build_cfg()

    def build_cfg(self, **over) -> dict:
        cfg = make_cfg(**{
            "repos": {"r": {"url": "file://" + self.origin, "presets": ["presmoke"],
                            "scripts": SCRIPTS, "pytest_dirs": ["tools/tests"]}},
            "mirror_root": self.path("mirrors"), "pinned_dir": self.path("pinned"),
            "build_root": self.path("build"), "state_dir": self.path("state"),
            "fetch_helper_argv": [sys.executable, self.stub],
            "timeout_unit_s": 0.05, "stdin_idle_s": 5.0, **over})
        os.makedirs(cfg["build_root"], exist_ok=True)
        os.chmod(cfg["build_root"], 0o755)  # stands in for root-owned /srv/build
        for sub in ("queue", "slots"):  # Recovery pre-creates these: root-owned (here: us), sticky
            d = os.path.join(cfg["state_dir"], sub)
            os.makedirs(d, exist_ok=True)
            os.chmod(d, 0o1770)
        slim = {k: v for k, v in cfg.items() if k in bg.DEFAULTS}
        with open(self.cfg_path, "w") as fh:
            json.dump(slim, fh)
        os.chmod(self.cfg_path, 0o644)
        with open(self.stub, "w") as fh:
            fh.write(HELPER_STUB.format(root=ROOT, cfg=self.cfg_path))
        return slim

    def job(self, base=None, body="test", repo="r"):
        return bg.parse_run(bg.split_command(f"run {repo} --base {base or self.sha} -- {body}"), self.cfg, SEAT)


# RULE (all tools/test_build_gate_*.py): no wait, bound or cancel_wait_s may be as long as the stand-in job it
# waits on. Stand-in "long" jobs live 600 s (the forked sleep, spawn mode, ECHO_STANDIN=sleep600); every wait in
# these tests is <= 180 s (gate() 180, wait_for/p.wait/communicate 90, cancel_wait_s 60, cleanup 60) and the
# default wall deadline is 300 s. So a kill/cancel test only passes if the kill REALLY happened: with killpg a
# no-op or leader-only, the job (or its forked child) is still alive when the wait expires and the test fails.
STANDIN = r'''#!/usr/bin/env python3
"""Stand-in for cargo/steps: records argv+env, behaviour chosen by ECHO_STANDIN (allowed gate env prefix)."""
import hashlib, json, os, subprocess, sys, time
a = sys.argv[1:]
tgt = os.environ.get("CARGO_TARGET_DIR", "/nonexistent")
rec = os.path.join(os.path.dirname(tgt), "records.jsonl")
if a == ["--version"]:
    print("cargo 0.0-standin (test)")
    sys.exit(0)
nnp = [l for l in open("/proc/self/status") if l.startswith("NoNewPrivs")]
os.makedirs(os.path.dirname(rec), exist_ok=True)
with open(rec, "a") as f:
    f.write(json.dumps({"argv": a, "env": dict(os.environ), "cwd": os.getcwd(), "pid": os.getpid(),
                        "nnp": nnp[0].split()[1] if nnp else None,
                        "files": sorted(os.listdir("."))}) + "\n")
def put(path, data=b"bin"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").write(data)
mode = os.environ.get("ECHO_STANDIN", "")
if mode.startswith("big"):
    put(os.path.join(tgt, "big.bin"), b"x" * int(mode[3:]))
if mode == "spawn":
    p = subprocess.Popen(["sleep", "600"])  # RULE below
    open(os.path.join(os.path.dirname(tgt), "gc.pid"), "w").write(str(p.pid))
    time.sleep(600)  # RULE below
if mode.startswith("sleep"):
    time.sleep(float(mode[5:]))
if mode == "noart":
    sys.exit(0)
if "tauri" in a:
    put(os.path.join(tgt, "x86_64-pc-windows-msvc/release/bundle/nsis/echo-demo-app_0.0.%s_x64-setup.exe" % os.environ["ECHO_BUILD_NUMBER"]),
        b"NSIS" + os.environ["ECHO_BUILD_NUMBER"].encode())
elif "build" in a:
    prof = "release" if "--release" in a else "debug"
    if "-p" in a and "echo" in a and "--bin" in a:
        put(os.path.join(tgt, "release", "echo"), b"ECHO-BINARY")
    for i, x in enumerate(a):
        if x == "--example":
            if "xwin" in a:
                put(os.path.join(tgt, "x86_64-pc-windows-msvc", prof, "examples", a[i + 1] + ".exe"), b"EXE")
            else:
                put(os.path.join(tgt, prof, "examples", a[i + 1]), b"EXAMPLE")
if mode.startswith("exit"):
    sys.exit(int(mode[4:]))
'''

GATE_STUB = '''import json, os, sys
sys.path.insert(0, {root!r})
from tools.build_gate import build_gate as g
g.GIT_ENV_EXTRA.update(json.loads(os.environ.get("BG_TEST_GIT_ENV", "{{}}")))  # test hook: extra env for the gate's git
sys.exit(g.main([], {{"SSH_ORIGINAL_COMMAND": sys.argv[1]}}, config_path={cfg!r}, owner_uid=os.getuid(), seat=sys.argv[2]))
'''


def parse_verdict(text: str) -> dict:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError("no verdict line in output: " + text[-500:])


class GateCase(RemoteCase):
    """Real subprocess invocations of the agent (like a forced command), stand-in cargo, real detached jobs."""

    def setUp(self):
        # bg.main() sets the process umask (007, or 027 in helper mode) and, as a process entry
        # point, never restores it. Tests that call it in-process would leak that umask into every
        # later test in the same worker (it turned an unrelated mkdir(mode=0o755) into 0750 in CI).
        _old_umask = os.umask(0)
        os.umask(_old_umask)
        self.addCleanup(os.umask, _old_umask)
        super().setUp()
        self.standin = self.write_exec("cargo-standin", STANDIN)
        os.makedirs(os.path.join(self.origin, "crates", "echo-demo-app"), exist_ok=True)
        self.sha = self.commit(self.origin, "crates/echo-demo-app/Cargo.toml", "[package]\n", "demo")
        self.sha = self.commit(self.origin, "tools/setup-models.sh", "#!/bin/bash\necho SETUP-RAN\n", "script")
        self.sha = self.commit(self.origin, "tools/tests/test_ok.py", "def test_a():\n    assert True\n", "tests")
        self.configure()
        self.addCleanup(self._cancel_all)  # runs before the tmp dir is removed (LIFO)

    def _cancel_all(self):
        root = self.cfg["build_root"]
        dirs = []
        for seat in (os.listdir(root) if os.path.isdir(root) else []):
            rd = os.path.join(root, seat, "runs")
            if os.path.isdir(rd):
                dirs += [os.path.join(rd, r) for r in os.listdir(rd)]
        for d in dirs:
            if not os.path.exists(os.path.join(d, "verdict.json")):
                open(os.path.join(d, "cancel"), "a").close()
        end = time.time() + 60
        while time.time() < end and not all(bg.lock_is_free(os.path.join(d, "run.lock")) for d in dirs):
            time.sleep(0.1)

    def configure(self, **over):
        repos = {"r": {"url": "file://" + self.origin, "presets": ["presmoke", "release", "demo-installer"],
                       "scripts": SCRIPTS, "pytest_dirs": ["tools/tests"]}}
        base = dict(repos=repos, cargo=self.standin, path="/usr/bin:/bin", poll_s=0.02, timeout_unit_s=5.0,
                    kill_grace_s=1.0, cancel_wait_s=60.0, seats=[SEAT, "b-other"],
                    interpreters={"python3": sys.executable, "bash": "/bin/bash"},
                    pinned={"repo": "r", "sha": self.sha}, presmoke_steps=[[self.standin, "smoke", "{pinned}", "{src}"]],
                    demo_update_base_url="https://updates.example.test/")
        base.update(over)
        self.cfg = self.build_cfg(**base)
        self.gstub = self.path("gate_stub.py")
        with open(self.gstub, "w") as fh:
            fh.write(GATE_STUB.format(root=ROOT, cfg=self.cfg_path))

    def start(self, cmd, seat=SEAT, stdin=b"", extra_env=None):
        p = subprocess.Popen([sys.executable, self.gstub, cmd, seat], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env={**os.environ, **(extra_env or {})})
        p.stdin.write(stdin)
        p.stdin.close()
        p.stdin = None
        self.addCleanup(self._reap, p)
        return p

    @staticmethod
    def _reap(p):
        for stream in (p.stdout, p.stderr):
            try:
                stream.close()
            except OSError:
                pass
        if p.poll() is None:
            p.kill()
        p.wait()

    def gate(self, cmd, seat=SEAT, stdin=b"", timeout=180, extra_env=None):
        p = self.start(cmd, seat, stdin, extra_env)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        return p.returncode, out.decode(), err.decode()

    def run_gate(self, body, extra="", base=None, repo="r", **kw):
        rc, out, err = self.gate(f"run {repo} --base {base or self.sha} {extra} -- {body}", **kw)
        return rc, out, err

    def runs_dir(self, seat=SEAT):
        return os.path.join(self.cfg["build_root"], seat, "runs")

    def wait_for(self, pred, what="condition", timeout=90.0):
        end = time.time() + timeout
        while time.time() < end:
            v = pred()
            if v:
                return v
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {what}")

    def first_line(self, p) -> str:
        return p.stdout.readline().decode().strip()

    def records(self, lane, repo="r"):
        path = os.path.join(self.cfg["build_root"], SEAT, *lane.split("/"), repo, "records.jsonl")
        with open(path) as fh:
            return [json.loads(x) for x in fh if x.strip()]

    def log_has(self, run_id, needle, seat=SEAT):
        try:
            with open(os.path.join(self.runs_dir(seat), run_id, "run.log")) as fh:
                return needle in fh.read()
        except OSError:
            return False

    def start_running(self, body, extra="", **kw):
        """Start a job and wait until its build step is actually running; returns (proc, run_id)."""
        p = self.start(f"run r --base {self.sha} {extra} -- {body}", **kw)
        first = self.first_line(p)
        self.assertTrue(first.startswith("RUN_ID "), first)
        rid = first.split()[1]
        self.wait_for(lambda: self.log_has(rid, "run: "), "job to start running")
        return p, rid
