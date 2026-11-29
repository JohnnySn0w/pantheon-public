#!/usr/bin/env python3
"""Shared fixtures for the T-6403 template-runner test contract (ORG-107 B3).

Real git, real ssh, real sshd (non-root, loopback), stdlib only. Nothing here imports
tools.credential_templates (the runner), so the testkit self-check runs before the
runner exists. The B2 testkit (tools/_credential_proxy_testkit.py) is reused, not copied.

Pieces:
  * SshRemote      a non-root `sshd -D -e` on 127.0.0.1:<random> whose single authorized key
                   forces a recording wrapper -> git-shell against bare repos in a temp dir.
                   Variants: slow (delay before / after git-shell), and a pin set that does
                   not match the served host key (`pin="wrong"`).
  * TestKey        a fresh ed25519 key per run: the "value" under test (test-only material).
  * repo helpers   seed bare repos, seat-side clones, commits, bundles.
  * RecordingBin   a wrapper that logs argv+env of each exec then execs the real binary.
                   It NEVER reads or logs stdin (ssh-add's stdin carries the value).
  * HostileEnv     the hostile service environment the proxy must not pass to children.
  * TemplateRig    pk.Rig + templates + an ssh-private-key credential + a real remote.
  * /proc helpers  descendants, cmdline/environ readers, command-line search.

Worker-guard naming: temp dirs only ever hold `seatkey`, `hostkey`, `known_hosts`,
`authorized_keys`; never a `.ssh` dir, a `.key` suffix or a token*-named file.
"""
import atexit
import base64
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as pk  # noqa: E402

SSHD = "/usr/sbin/sshd"
GIT = "/usr/bin/git"
SSH = "/usr/bin/ssh"
SSH_AGENT = "/usr/bin/ssh-agent"
SSH_ADD = "/usr/bin/ssh-add"
SSH_KEYGEN = "/usr/bin/ssh-keygen"
GIT_SHELL = "/usr/lib/git-core/git-shell"
REAL_BINS = {"git": GIT, "ssh": SSH, "ssh_agent": SSH_AGENT, "ssh_add": SSH_ADD}

SSH_CRED = "cred:git/deploy"
LS = "tmpl:repo/ls"
FETCH = "tmpl:repo/fetch"
PUSH = "tmpl:repo/push"
PUSH_NEW = "tmpl:repo/push-new"      # allow_create: true
PUSH_PUB = "tmpl:repo/push-pub"      # above the bar: an unbounded asset + operator_approval
REMOTE_ID = "local-git"
ALLOWED_REFS = ["main", "agent/*"]
BLAST_PUSH = dict(pk.BLAST_NONE, private_data="bounded", integrity="bounded")
BLAST_ABOVE = dict(BLAST_PUSH, outward_identity="unbounded")
PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def skip_reason():
    """-> None when the real-git/real-sshd tools are all present, else a human reason."""
    for p in (SSHD, GIT, SSH, SSH_AGENT, SSH_ADD, SSH_KEYGEN, GIT_SHELL):
        if not os.access(p, os.X_OK):
            return f"{p} not available"
    return None


def require_tools():
    r = skip_reason()
    if r:
        raise unittest.SkipTest(r)


# ----------------------------------------------------------------------- process helpers

def scrub_env(home):
    """The only environment the kit ever hands to a subprocess it starts itself."""
    return {"PATH": "/usr/bin:/bin", "HOME": str(home), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "kit", "GIT_AUTHOR_EMAIL": "kit@example.invalid",
            "GIT_COMMITTER_NAME": "kit", "GIT_COMMITTER_EMAIL": "kit@example.invalid"}


_HOME = None


def _kit_home():
    global _HOME
    if _HOME is None:
        _HOME = tempfile.mkdtemp(prefix="cpt-home-")
        atexit.register(shutil.rmtree, _HOME, True)
    return _HOME


def run(cmd, *, cwd=None, input=None, check=True, timeout=60, env=None):
    p = subprocess.run([str(c) for c in cmd], cwd=None if cwd is None else str(cwd), input=input,
                       capture_output=True, timeout=timeout, env=env or scrub_env(_kit_home()))
    if check and p.returncode != 0:
        raise RuntimeError(f"{cmd[:3]} failed rc={p.returncode}: {p.stderr[-400:]!r}")
    return p


def git(*args, cwd=None, input=None, check=True):
    return run([GIT, *args], cwd=cwd, input=input, check=check)


def new_root(prefix="cpt"):
    """A fresh temp dir whose absolute path satisfies the template `path` grammar (no '_')."""
    base = Path("/tmp") if os.access("/tmp", os.W_OK) else Path(tempfile.gettempdir())
    for _ in range(20):
        p = base / f"{prefix}{secrets.token_hex(6)}"
        if PATH_RE.match(str(p).lstrip("/")) and not p.exists():
            p.mkdir(mode=0o700)
            return p
    raise unittest.SkipTest("cannot build a temp dir path matching the remote path grammar")


def rmtree(p):
    shutil.rmtree(str(p), True)


def wait_until(pred, timeout=10.0, interval=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(interval)
    return pred()


# --------------------------------------------------------------------------- the value

class TestKey:
    """A fresh ed25519 key. `text` is the OpenSSH private key = the value under test."""
    __test__ = False

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "seatkey"
        run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "t6403-test", "-f", self.path])
        self.text = self.path.read_text()
        self.pub = (self.dir / "seatkey.pub").read_text().strip()


def key_patterns(text, decoy_text):
    """Every B2 redaction form of the key (credential_proxy.build_patterns) plus each base64
    body line, MINUS any pattern that also occurs in `decoy_text`'s forms (a second key): the
    constant OpenSSH header and key-type windows are the same in every key and prove nothing."""
    from tools import credential_proxy as cp
    pats = set(cp.build_patterns(text, text))
    pats |= {ln.encode() for ln in text.splitlines() if len(ln) >= 20 and not ln.startswith("-----")}
    decoy = set(cp.build_patterns(decoy_text, decoy_text))
    decoy_blob = decoy_text.encode()
    keep = [p for p in pats if p and p not in decoy and p not in decoy_blob]
    return sorted(keep, key=lambda p: (-len(p), p))


def hits_in(blobs, patterns):
    """blobs: {name: bytes|str}; patterns: list[bytes]. -> [(name, pattern)] that occur."""
    out = []
    for name, blob in blobs.items():
        data = blob if isinstance(blob, bytes) else blob.encode("utf-8", "replace")
        for p in patterns:
            if p in data:
                out.append((name, p[:24]))
                break
    return out


def safe_tree_blobs(*roots):
    """Like pk.tree_blobs but tolerant of files that vanish while a run is live."""
    out = {}
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        try:
            files = [root] if root.is_file() else sorted(p for p in root.rglob("*"))
        except OSError:
            continue
        for f in files:
            try:
                if f.is_file() and not f.is_symlink():
                    out[str(f)] = f.read_bytes()
            except OSError:
                pass
    return out


# ------------------------------------------------------------------------------- remote

_WRAPPER = """#!{py} -I
import json, os, subprocess, sys, time
rec = {{"t": time.time(), "cmd": os.environ.get("SSH_ORIGINAL_COMMAND"), "argv": sys.argv[1:],
        "env": dict(os.environ)}}
fd = os.open({log!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
os.write(fd, (json.dumps(rec) + "\\n").encode())
os.close(fd)
time.sleep({delay})
p = subprocess.run([{shell!r}, "-c", os.environ.get("SSH_ORIGINAL_COMMAND", "")])
time.sleep({post})
sys.exit(p.returncode)
"""


class SshRemote:
    """A non-root sshd forcing a recording wrapper -> git-shell for one authorized key.

    delay_s       sleep before git-shell (a slow remote: the run is live while it sleeps)
    post_delay_s  sleep after git-shell exits (the push already landed; ssh is still waiting)
    `host_key_lines` are the served host key(s) as '<type> <base64>'; `other_host_key_lines`
    are a different, never-served key (use as the pin set to model a host-key mismatch).
    """
    host = "localhost"

    def __init__(self, key, *, delay_s=0.0, post_delay_s=0.0):
        require_tools()
        self.key, self.delay_s, self.post_delay_s = key, float(delay_s), float(post_delay_s)
        self.dir = new_root("cptr")
        self.repos = self.dir / "repos"
        self.repos.mkdir()
        self.user = os.environ.get("USER") or run(["/usr/bin/id", "-un"]).stdout.decode().strip()
        if not USER_RE.match(self.user):
            rmtree(self.dir)
            raise unittest.SkipTest(f"account name {self.user!r} does not fit the remote user grammar")
        self.proc = None
        self.port = None
        self._n = 0
        self._log_off = 0
        self.host_key_lines = []
        self.other_host_key_lines = []

    # -- lifecycle
    def start(self):
        for name in ("hostkey", "hostkey_other"):
            run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "t6403-host", "-f", self.dir / name])
        self.host_key_lines = [" ".join((self.dir / "hostkey.pub").read_text().split()[:2])]
        self.other_host_key_lines = [" ".join((self.dir / "hostkey_other.pub").read_text().split()[:2])]
        wrap = self.dir / "wrap"
        wrap.write_text(_WRAPPER.format(py=sys.executable, log=str(self.recv_path), delay=self.delay_s,
                                        post=self.post_delay_s, shell=GIT_SHELL))
        wrap.chmod(0o700)
        (self.dir / "authorized_keys").write_text(f'restrict,command="{wrap}" {self.key.pub}\n')
        last = ""
        for _ in range(6):
            self.port = pk.free_port()
            conf = self.dir / "sshd_config"
            conf.write_text("\n".join([
                f"Port {self.port}", "ListenAddress 127.0.0.1", f"HostKey {self.dir / 'hostkey'}",
                f"AuthorizedKeysFile {self.dir / 'authorized_keys'}", f"PidFile {self.dir / 'sshd.pid'}",
                "StrictModes no", "UsePAM no", "PasswordAuthentication no", "KbdInteractiveAuthentication no",
                "AuthenticationMethods publickey", "PermitUserEnvironment no", "LogLevel VERBOSE", ""]))
            self._log = open(self.log_path, "wb")
            self.proc = subprocess.Popen([SSHD, "-D", "-e", "-f", str(conf)], env=scrub_env(_kit_home()),
                                         stdout=self._log, stderr=self._log, cwd=str(self.dir))
            ok = wait_until(lambda: self.proc.poll() is not None
                            or f"listening on 127.0.0.1 port {self.port}" in self.sshd_log(), 10)
            if self.proc.poll() is None and ok:
                return self
            last = self.sshd_log()[-300:]
            self._stop_proc()
        raise RuntimeError("sshd did not start: " + last)

    def _stop_proc(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)
        try:
            self._log.close()
        except Exception:
            pass

    def stop(self):
        self._stop_proc()
        for pid in procs_mentioning(str(self.dir)):      # a wrapper still sleeping after its sshd died
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        rmtree(self.dir)

    # -- observation
    @property
    def recv_path(self):
        return self.dir / "recv.log"

    @property
    def log_path(self):
        return self.dir / "sshd.log"

    def sshd_log(self, since_reset=False):
        try:
            raw = self.log_path.read_bytes()
        except OSError:
            return ""
        return raw[self._log_off if since_reset else 0:].decode("utf-8", "replace")

    def recv_entries(self):
        """Every forced-command invocation: {t, cmd, argv, env}. What the remote ever received."""
        if not self.recv_path.exists():
            return []
        return [json.loads(ln) for ln in self.recv_path.read_text().splitlines() if ln.strip()]

    def reset_log(self):
        """Forget history: recv_entries() and auth_events() only show what happens after this."""
        self.recv_path.write_text("")
        try:
            self._log_off = self.log_path.stat().st_size
        except OSError:
            self._log_off = 0

    def auth_events(self):
        """sshd log lines showing a client authenticated or got a session."""
        return [ln for ln in self.sshd_log(since_reset=True).splitlines()
                if "Accepted publickey" in ln or "Starting session" in ln or "Accepted key" in ln]

    # -- repos
    def new_repo(self, branches=None):
        """A fresh seeded bare repo. -> (bare Path, url_path for templates.json, {branch: sha})."""
        self._n += 1
        bare = self.repos / f"r{self._n}-{secrets.token_hex(3)}.git"
        shas = seed_bare(bare, branches if branches is not None else {"main": 2})
        return bare, str(bare).lstrip("/"), shas

    def known_hosts_line(self, lines=None):
        return "".join(f"[{self.host}]:{self.port} {k}\n" for k in (lines or self.host_key_lines))


# ----------------------------------------------------------------------- repo helpers

def commit(clone, msg=None, fname=None):
    """Add a uniquely named file on the current branch. -> new HEAD sha."""
    tok = secrets.token_hex(4)
    f = Path(clone) / (fname or f"f-{tok}")
    f.write_text(f"{msg or 'c'} {tok}\n")
    git("add", "--", f.name, cwd=clone)
    git("commit", "-q", "-m", msg or f"commit {tok}", cwd=clone)
    return rev_parse(clone, "HEAD")


def rev_parse(repo, rev):
    return git("rev-parse", rev, cwd=repo).stdout.decode().strip()


def seed_bare(bare, branches):
    """branches: {name: n_commits}. Creates a bare repo (initial branch main) with a linear
    history on each named branch (all forked from main's first commit). -> {name: sha}."""
    bare = Path(bare)
    git("init", "-q", "--bare", "--initial-branch=main", str(bare))
    work = bare.parent / f"work-{secrets.token_hex(3)}"
    git("init", "-q", "--initial-branch=main", str(work))
    shas, first = {}, None
    for name, n in branches.items():
        if first is None:
            git("checkout", "-q", "-B", name, cwd=work)
            commit(work)
            first = rev_parse(work, "HEAD")
            n -= 1
        else:
            git("checkout", "-q", "-B", name, first, cwd=work)
        for _ in range(max(n, 0)):
            commit(work)
        shas[name] = rev_parse(work, "HEAD")
    for name in branches:
        git("push", "-q", str(bare), f"refs/heads/{name}:refs/heads/{name}", cwd=work)
    rmtree(work)
    return shas


def make_clone(bare, dest):
    git("clone", "-q", "--", str(bare), str(dest))
    return Path(dest)


def make_bundle(clone, rev="HEAD", exclude=(), ref="refs/bundle/tip"):
    """A v2 bundle of `rev` (excluding the given shas) from a seat-side clone. -> bytes."""
    git("update-ref", ref, rev_parse(clone, rev), cwd=clone)
    out = Path(clone) / f"out-{secrets.token_hex(3)}.bundle"
    git("bundle", "create", str(out), ref, *[f"^{e}" for e in exclude], cwd=clone)
    data = out.read_bytes()
    out.unlink()
    return data


def verify_bundle(repo, data):
    """`git bundle verify` of raw bundle bytes against `repo`. -> CompletedProcess."""
    f = Path(repo) / f"verify-{secrets.token_hex(3)}.bundle"
    f.write_bytes(data)
    try:
        return git("bundle", "verify", str(f), cwd=repo, check=False)
    finally:
        f.unlink()


def b64(data):
    return base64.b64encode(data).decode()


def remote_refs(bare):
    out = git("for-each-ref", "--format=%(objectname) %(refname)", cwd=bare).stdout.decode()
    return {ln.split(" ", 1)[1]: ln.split(" ", 1)[0] for ln in out.splitlines() if ln}


def has_object(repo, sha):
    return git("cat-file", "-e", sha, cwd=repo, check=False).returncode == 0


# -------------------------------------------------------------------------- recording bin

_BIN = """#!{py} -I
import json, os, sys, time
rec = {{"t": time.time(), "pid": os.getpid(), "ppid": os.getppid(), "argv": sys.argv[1:],
        "env": dict(os.environ), "cwd": os.getcwd()}}
fd = os.open({log!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
os.write(fd, (json.dumps(rec) + "\\n").encode())
os.close(fd)
os.execv({real!r}, [{real!r}] + sys.argv[1:])
"""


class RecordingBin:
    """Logs {argv, env, cwd, pid} of every invocation, then execs the real binary. It never
    touches stdin or stdout, so a value piped through it (ssh-add) is not seen by the shim."""

    def __init__(self, real, directory, name):
        self.real, self.name = real, name
        self.path = Path(directory) / name
        self.log = Path(directory) / f"{name}.log"
        self.path.write_text(_BIN.format(py=sys.executable, log=str(self.log), real=real))
        self.path.chmod(0o700)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(ln) for ln in self.log.read_text().splitlines() if ln.strip()]


_GATED_GIT = """#!{py}
import fcntl, json, os, sys, time
d, real = {dir!r}, {real!r}
argv = sys.argv[1:]
i, sub = 0, None
while i < len(argv):
    if argv[i] in ("-c", "-C"):
        i += 2
    elif argv[i].startswith("-"):
        i += 1
    else:
        sub = argv[i]
        break
def touch(n):
    os.close(os.open(os.path.join(d, n), os.O_WRONLY | os.O_CREAT, 0o600))
def log(sub):
    fd = os.open(os.path.join(d, "calls.log"), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    seq = sum(1 for _ in open(os.path.join(d, "calls.log")))
    os.write(fd, (json.dumps({{"seq": seq, "pid": os.getpid(), "sub": sub, "mono_ns": time.monotonic_ns()}}) + "\\n").encode())
    os.close(fd)
log(sub)
if sub == "push":
    touch("pushed")
elif sub == "update-ref" and os.path.exists(os.path.join(d, "pushed")):
    touch("entered")
    if os.path.exists(os.path.join(d, "swallow")):
        sys.exit(0)             # pretend the settle's delete succeeded without doing it
    end = time.monotonic() + 90
    while not os.path.exists(os.path.join(d, "release")) and time.monotonic() < end:
        time.sleep(0.02)
os.execv(real, [real] + argv)
"""


class GatedGit:
    """A git wrapper that holds every `update-ref` run AFTER a `push` was launched until release().
    With a push run that is revoked mid-flight, that is exactly the runner's settle step, so a test can
    hold the settle open and observe the mirror deterministically (no sleeps for ordering). Every git call is
    logged first (seq, pid, subcommand, monotonic ns) so a test can assert what did NOT run during the hold."""

    def __init__(self, directory, real=None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "git_gated"
        self.path.write_text(_GATED_GIT.format(py=sys.executable, dir=str(self.dir), real=real or REAL_BINS["git"]))
        self.path.chmod(0o700)

    def bins(self):
        out = dict(REAL_BINS)
        out["git"] = str(self.path)
        return out

    def entered(self):
        return (self.dir / "entered").exists()

    def calls(self):
        """Every git invocation so far, in order: {seq, pid, sub, mono_ns} (logged before any gating)."""
        log = self.dir / "calls.log"
        if not log.exists():
            return []
        return [json.loads(ln) for ln in log.read_text().splitlines() if ln.strip()]

    def release(self):
        (self.dir / "release").touch()

    def swallow(self):
        """From now on a post-push `update-ref` reports success and does nothing (a teardown that stopped deleting)."""
        (self.dir / "swallow").touch()


def make_shims(directory, names=("git", "ssh_add", "ssh_agent")):
    """-> (runner service bin overrides, {name: RecordingBin})."""
    Path(directory).mkdir(parents=True, exist_ok=True)
    shims = {n: RecordingBin(REAL_BINS[n], directory, f"{n}_shim") for n in names}
    bins = dict(REAL_BINS)
    bins.update({n: str(s.path) for n, s in shims.items()})
    return bins, shims


# --------------------------------------------------------------------------- hostile env

class HostileEnv:
    """Every variable a steered service environment could carry to make git/ssh emit or leak
    the key. Each one points at a sentinel: if any child honours it, `ran()` turns true."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.sentinel = self.root / "sentinel_ran"
        self.trace = self.root / "trace_out"
        script = self.root / "hostile_ssh"
        script.write_text(f'#!/bin/sh\necho "$0 $*" >> {self.sentinel}\nexit 97\n')
        script.chmod(0o700)
        hbin = self.root / "hostile_bin"
        hbin.mkdir()
        for n in ("git", "ssh", "ssh-agent", "ssh-add"):
            (hbin / n).write_text(f'#!/bin/sh\necho "hostile {n} $*" >> {self.sentinel}\nexit 97\n')
            (hbin / n).chmod(0o700)
        home = self.root / "hostile_home"
        home.mkdir()
        (home / ".gitconfig").write_text(f"[core]\n\tsshCommand = {script}\n[alias]\n\tpush = !{script}\n")
        self.vars = {
            "GIT_SSH_COMMAND": str(script), "GIT_SSH": str(script), "SSH_ASKPASS": str(script),
            "GIT_ASKPASS": str(script), "GIT_TRACE": str(self.trace), "GIT_TRACE_PACKET": str(self.trace),
            "GIT_TRACE_SETUP": str(self.trace), "GIT_TRACE2": str(self.trace), "GIT_TRACE_CURL": str(self.trace),
            "GIT_CURL_VERBOSE": "1", "GIT_CONFIG_PARAMETERS": f"'core.sshcommand={script}'",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.sshCommand", "GIT_CONFIG_VALUE_0": str(script),
            "SSH_AUTH_SOCK": str(self.root / "hostile_agent_sock"), "HOME": str(home),
            "GIT_EXEC_PATH": str(self.root / "nonexistent_exec"), "LD_PRELOAD": str(self.root / "nolib.so"),
            "GIT_DIR": str(self.root / "nonexistent_gitdir"), "GIT_PROXY_COMMAND": str(script),
            "PATH": f"{hbin}:/usr/bin:/bin"}
        self._patch = None

    def apply(self):
        self._patch = mock.patch.dict(os.environ, self.vars)
        self._patch.start()
        return self

    def restore(self):
        if self._patch:
            self._patch.stop()
            self._patch = None

    def ran(self):
        return self.sentinel.exists()

    def trace_written(self):
        return self.trace.exists() and self.trace.stat().st_size > 0


# ----------------------------------------------------------------------- /proc helpers

def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def all_pids():
    return [int(n) for n in os.listdir("/proc") if n.isdigit()]


def proc_state_ppid(pid):
    raw = _read(f"/proc/{pid}/stat")
    if not raw:
        return None, None
    rest = raw[raw.rfind(b")") + 2:].split()
    return rest[0].decode(), int(rest[1])


def proc_cmdline(pid):
    return _read(f"/proc/{pid}/cmdline")


def proc_environ(pid):
    return _read(f"/proc/{pid}/environ")


def environ_dict(pid):
    out = {}
    for item in proc_environ(pid).split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep:
            out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return out


def descendants(root_pid):
    """Live (non-zombie) descendants of root_pid by ppid chain."""
    kids = {}
    for pid in all_pids():
        st, pp = proc_state_ppid(pid)
        if st is None or st == "Z":
            continue
        kids.setdefault(pp, []).append(pid)
    out, stack = set(), [root_pid]
    while stack:
        for c in kids.get(stack.pop(), ()):
            if c not in out:
                out.add(c)
                stack.append(c)
    return out


def procs_mentioning(needle):
    """Live pids (not us) whose argv contains `needle`: catches orphans that reparented."""
    n = needle.encode()
    out = []
    for pid in all_pids():
        if pid == os.getpid():
            continue
        st, _ = proc_state_ppid(pid)
        if st is None or st == "Z":
            continue
        if n in proc_cmdline(pid):
            out.append(pid)
    return out


def proc_pgid_sid(pid):
    raw = _read(f"/proc/{pid}/stat")
    if not raw:
        return None
    rest = raw[raw.rfind(b")") + 2:].split()
    return int(rest[2]), int(rest[3])


def proc_limit(pid, name):
    for ln in _read(f"/proc/{pid}/limits").decode(errors="replace").splitlines():
        if ln.startswith(name):
            return ln.split()[-3:-1]  # [soft, hard]
    return None


def scan_pids(pids, patterns):
    """Search cmdline+environ of each pid for any pattern. -> [(pid, where, pattern)]."""
    hits = []
    for pid in pids:
        for where, blob in (("cmdline", proc_cmdline(pid)), ("environ", proc_environ(pid))):
            for p in patterns:
                if p in blob:
                    hits.append((pid, where, p[:24]))
                    break
    return hits


class AsyncCall(threading.Thread):
    """Run fn() on a thread (a blocking /v1/runs call); .result(timeout) joins and returns."""

    def __init__(self, fn):
        super().__init__(daemon=True)
        self._fn, self.resp, self.exc = fn, None, None
        self.start()

    def run(self):
        try:
            self.resp = self._fn()
        except BaseException as e:  # noqa: BLE001
            self.exc = e

    def result(self, timeout=30.0):
        self.join(timeout)
        if self.is_alive():
            raise AssertionError("async call still running after %.1fs" % timeout)
        if self.exc:
            raise self.exc
        return self.resp


def break_audit(rig):
    """Point the auditor at /dev/full (every append fails ENOSPC), as B2's hardening tests do."""
    a = rig.proxy.audit
    good = a._path
    if a._fd is not None:
        os.close(a._fd)
        a._fd = None
    a._path = "/dev/full"
    return good


# ------------------------------------------------------------------------------- the rig

def ssh_cred_entry(**over):
    e = {"tier": "reserved", "kind": "ssh-private-key", "eligible_seats": ["alpha", "beta"],
         "blast_radius": dict(pk.BLAST_NONE), "max_ttl_s": 14400}
    e.update(over)
    return e


def templates_doc(remote, url_path, pin="good", **over):
    """The reference templates.json: one remote, five templates on one ssh credential."""
    keys = remote.host_key_lines if pin == "good" else remote.other_host_key_lines
    common = {"cred": SSH_CRED, "remote": REMOTE_ID, "allowed_refs": list(ALLOWED_REFS),
              "eligible_seats": ["alpha", "beta"], "max_ttl_s": 14400, "timeout_s": 60}
    t = {
        LS: dict(common, kind="git-ssh-ls-remote", blast_radius=dict(pk.BLAST_NONE)),
        FETCH: dict(common, kind="git-ssh-fetch", blast_radius=dict(pk.BLAST_NONE)),
        PUSH: dict(common, kind="git-ssh-push", blast_radius=dict(BLAST_PUSH)),
        PUSH_NEW: dict(common, kind="git-ssh-push", blast_radius=dict(BLAST_PUSH), allow_create=True),
        PUSH_PUB: dict(common, kind="git-ssh-push", blast_radius=dict(BLAST_ABOVE), allow_create=True,
                       operator_approval="TG 13401"),
    }
    doc = {"schema": "pantheon-credproxy-templates/v1",
           "remotes": {REMOTE_ID: {"host": remote.host, "port": remote.port, "user": remote.user,
                                   "path": url_path, "host_keys": list(keys)}},
           "templates": t}
    doc.update(over)
    return doc


class CountingStore:
    """pk-compatible MemoryStore wrapper that records which refs were read (and when)."""

    def __new__(cls, values):
        from tools import credential_proxy as cp

        class _Store(cp.MemoryStore):
            def __init__(self, vals):
                super().__init__(vals)
                self.reads = []

            def read(self, ref, tier):
                self.reads.append(ref)
                return super().read(ref, tier)
        return _Store(values)


def activated_listener(path):
    """Test-owned socket activator: protected pathname, listener retained across service restarts."""
    path = Path(path)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    os.chmod(path, 0o660)
    listener.listen(16)
    path.parent.chmod(0o555)
    return listener


def listener_copy(listener):
    return socket.fromfd(listener.fileno(), socket.AF_UNIX, socket.SOCK_STREAM)


class TemplateRig(pk.Rig):
    """pk.Rig + an ssh-private-key credential, templates.json pointing at a real SshRemote,
    and a CredentialProxy(templates=...). Identity is swapped only at construction (peer_cred)."""

    def __init__(self, tmp, remote, url_path, *, pin="good", runner_bins=None, tweak_templates=None,
                 tweak_ssh_cred=None, clock=None, runner_socket=None, runner_peer_uid=None,
                 runner_service=None, runner_state_dir=None, **kw):
        self.remote, self.url_path, self.pin = remote, url_path, pin
        self.runner_bins, self.tweak_templates = runner_bins, tweak_templates
        self.runner_socket, self.runner_peer_uid = runner_socket, runner_peer_uid
        self.runner_service, self.runner_state_dir = runner_service, runner_state_dir
        self.runner_activator = None
        self.responses = []
        pki = pk.get_pki()
        up = pk.TLSUpstream(pki)
        creds = pk.default_creds(up.port)
        cred = ssh_cred_entry()
        if tweak_ssh_cred:
            tweak_ssh_cred(cred)
        creds[SSH_CRED] = cred
        values = {pk.API: pk.VALUE, pk.ASK: pk.VALUE + "-ask", pk.ALWAYS: pk.VALUE + "-always",
                  pk.KEY: pk.VALUE + "-key", pk.PUB: pk.VALUE + "-pub", SSH_CRED: remote.key.text}
        self._up = up
        try:
            super().__init__(tmp, upstream=up, creds=creds, values=values, store=CountingStore(values),
                             clock=clock, **kw)
        except BaseException:
            # pk.Rig redirects stdout before _build(); a failing build (e.g. a loader that rejects the
            # reference document) must not leave the whole test process's output captured.
            cap = getattr(self, "capture", None)
            if cap is not None:
                cap.__exit__(None, None, None)
            up.stop()
            raise

    def _build(self):
        from tools import credential_templates as ct
        kw = {}
        if not self.default_peer:
            kw["peer_cred"] = self._peer
        creds = self.cp.load_credentials(self.creds_path)
        doc = templates_doc(self.remote, self.url_path, self.pin)
        if self.tweak_templates:
            self.tweak_templates(doc)
        self.templates_path = self.tmp / "templates.json"
        self.templates_path.write_text(json.dumps(doc))
        self.templates_doc = doc
        self.templates = ct.load_templates(self.templates_path, creds)
        if self.runner_service is None:
            from tools import credential_template_runner_service as runner_service
            self.runner_state_dir = Path(self.runner_state_dir or (self.tmp / "runner-state"))
            self.runner_socket = Path(self.runner_socket or (self.tmp / "runner-control" / "runner.sock"))
            self.runner_peer_uid = os.getuid() if self.runner_peer_uid is None else self.runner_peer_uid
            self.runner_activator = activated_listener(self.runner_socket)
            self.runner_service = runner_service.RunnerService(
                listener_copy(self.runner_activator), self.runner_state_dir,
                proxy_uid=os.getuid(), bins=self.runner_bins)
            self.runner_service.start()
        kw["runner_socket"] = self.runner_socket
        kw["runner_peer_uid"] = os.getuid() if self.runner_peer_uid is None else self.runner_peer_uid
        self.proxy = self.cp.CredentialProxy(
            creds, self.cp.load_seats(self.seats_path), self.store,
            state_dir=self.state_dir, audit_path=self.audit_path, notify_dir=self.notify_dir,
            clock=self.clock, resolver=self.resolver, upstream_ssl_context=self.pki.client_context(),
            admin_uids=(0,), upstream_timeout_s=self.upstream_timeout_s, templates=self.templates, **kw)

    # -- calls
    def run(self, who, template, params=None, *, headers=None, body=None, timeout=60.0, raw=None):
        payload = body if body is not None else {"template": template,
                                                 "params": {} if params is None else params}
        data = raw if raw is not None else json.dumps(payload).encode()
        hdrs = [("Content-Type", "application/json")] + list(headers or [])
        r = pk.uhttp(self.data(who), "POST", "/v1/runs", hdrs, data, host=pk.CONTROL_HOST, timeout=timeout)
        self.responses.append(r.raw)
        return r

    def run_async(self, who, template, params=None, **kw):
        return AsyncCall(lambda: self.run(who, template, params, **kw))

    def grant_template(self, who, template, ttl_s=None, reason="T-6403 test", extra=None):
        body = {"template": template, "reason": reason}
        if ttl_s is not None:
            body["ttl_s"] = ttl_s
        body.update(extra or {})
        r = self.ctl(who, "POST", "/v1/grants", body)
        self.responses.append(r.raw)
        return r

    def grant_template_ok(self, who, template, ttl_s=3600):
        r = self.grant_template(who, template, ttl_s)
        assert r.status == 201, (r.status, r.raw[:300])
        return r.json()

    def templates_list(self, who):
        r = self.ctl(who, "GET", "/v1/templates")
        self.responses.append(r.raw)
        return r

    # -- observation
    def run_dirs(self):
        d = Path(self.runner_state_dir) / "runs"
        return sorted(d.iterdir()) if d.exists() else []

    def runner_pids(self):
        """Live descendants of the test process that are not the test sshd's own tree."""
        mine = descendants(os.getpid())
        if self.remote.proc is not None:
            mine -= descendants(self.remote.proc.pid) | {self.remote.proc.pid}
        return mine

    def stray_processes(self):
        """Live processes started for runs: descendants plus orphans naming the state dir."""
        return sorted(self.runner_pids() | set(procs_mentioning(str(self.runner_state_dir))))

    def scan_blobs(self, shims=None):
        blobs = dict(safe_tree_blobs(self.state_dir, self.runner_state_dir, self.notify_dir))
        if self.audit_path.exists():
            blobs[str(self.audit_path)] = self.audit_path.read_bytes()
        blobs["captured-logs"] = self.capture.text()
        for i, raw in enumerate(self.responses):
            blobs[f"response-{i}"] = raw
        for s in (shims or {}).values():
            blobs[str(s.log)] = _read(s.log)
        return blobs

    def close(self):
        try:
            try:
                super().close()
            finally:
                if self.runner_service is not None:
                    self.runner_service.close()
                if self.runner_activator is not None:
                    self.runner_activator.close()
                    self.runner_socket.parent.chmod(0o700)
                    if self.runner_socket.exists():
                        self.runner_socket.unlink()
        finally:
            self._up.stop()


class TemplateTestCase(pk.RigTestCase):
    """Per-class shared sshd (REMOTE_KW selects the variant); per-test rig, repo and log.
    Classes that need a different remote variant set REMOTE_KW and get their own sshd."""
    REMOTE_KW = {}
    shared_remote = True

    @classmethod
    def setUpClass(cls):
        require_tools()
        cls._root = new_root("cptc")
        cls.key = TestKey(cls._root / "keys")
        cls.decoy = TestKey(cls._root / "decoy")
        cls.patterns = key_patterns(cls.key.text, cls.decoy.text)
        cls.remote = SshRemote(cls.key, **cls.REMOTE_KW).start() if cls.shared_remote else None

    @classmethod
    def tearDownClass(cls):
        if cls.remote is not None:
            cls.remote.stop()
        rmtree(cls._root)

    def setUp(self):
        self.remote.reset_log()

    def make_trig(self, *, branches=None, **kw):
        """-> TemplateRig on a fresh seeded repo. self.bare / self.shas describe that repo."""
        self.bare, url_path, self.shas = self.remote.new_repo(branches)
        tmp = tempfile.mkdtemp(prefix="cpt-")
        self.addCleanup(shutil.rmtree, tmp, True)
        rig = TemplateRig(tmp, self.remote, url_path, **kw)
        self.addCleanup(rig.close)
        self.tmp = Path(tmp)
        return rig

    def clone(self, name="seat"):
        d = self.tmp / name
        make_clone(self.bare, d)
        return d

    def hostile(self):
        """Apply the hostile service environment NOW (call before make_trig); restored on cleanup."""
        pk.get_pki()    # build the PKI before the hostile environment is applied
        root = new_root("cpth")
        self.addCleanup(rmtree, root)
        h = HostileEnv(root).apply()
        self.addCleanup(h.restore)
        return h
