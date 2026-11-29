#!/usr/bin/env python3
"""tools/credential_template_runner.py - ORG-107 B3 template runner (T-6403).

Runs one validated template (tools/credential_templates.py) under the runner account. The value
goes to exactly one process, `ssh-agent`, on the stdin of `ssh-add`. It never appears in any argv,
environment, file or git process; `ssh` asks the agent to sign and never holds the key.

Design (authoritative): notes/2026-11-10-org-107-b3-templates-design.md. Rulings from po-6403 on
the plan: mirror upstream tips under refs/heads/<b> (written only by the runner's own upstream
fetch); seat bytes land only in refs/incoming/<run_id>, deleted every run; bundles are imported
through `git index-pack --strict` after a strict bounded header parse (no `git fetch <bundle>`);
`pushed_confirmed` is false when a lease dies after the push process launched (never use the
credential after revoke or expiry to confirm).

refs/incoming/<run_id> and the cancel window (T-7214): on a revoke the service sends the terminal frame (so the
proxy writes run_finished) BEFORE the run's bounded cleanup (credential_template_runner_service._watch). In that
window the ref may still exist, and what holds is: (1) only the runner account can see it, because it lives in
the runner's mirror under state_dir/mirrors, a 0700 directory of the runner account (the proxy and the seat can
not read it); (2) the mirror flock (_lock_mirror) stays held until _teardown has run _settle_mirror, which deletes
the ref, and only then closes the lock fd, so no next LOCKED run (fetch or push) can use the mirror first.
ls-remote runs take no lock (run() skips _lock_mirror for KIND_LS); they still scrub the mirror's config and
run git against it, but ls-remote never reads mirror refs or objects, so it cannot see or act on the incoming
ref; (3) if a run crashes before that, the next locked run's _clear_incoming (in _lock_mirror) deletes every
runner-created refs/incoming/x_<run_id> before any other mirror use, when its ref listing succeeds (a failed
listing deletes nothing and the run proceeds). A teardown that cannot delete the ref leaves the dirty marker, so
the next locked run prunes first.

Stdlib only. Every child: scrubbed from-nothing env, fixed -c hardening, --git-dir=<mirror>,
new session, stdin /dev/null (except runner-built pipes), RLIMIT_CORE=0, close_fds.
"""
from __future__ import annotations

import base64
import fcntl
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

try:                                    # as tools.* (tests, repo) or as sibling scripts (/opt install)
    from tools import credential_proxy as cp
    from tools import credential_templates as ct
except ImportError:                     # pragma: no cover - the /opt layout
    import credential_proxy as cp
    import credential_templates as ct

RUN_ID_RE = re.compile(r"x_[0-9a-f]{24}")
SAFE_PATH_RE = re.compile(r"[A-Za-z0-9/._-]+")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
TAIL_BYTES = 256 * 1024
STDERR_TAIL = 8192
DIRTY_MARKER = "credproxy-dirty"      # runner-owned, written under the mirror lock (see _op_push)
PRUNE_S = 900
MAX_PREREQS = 64
RESIDUE_SCAN_BYTES = 64 * 1024 * 1024
POLL_S = 0.25
AGENT_START_S = 5.0
CLEANUP_S = 30.0
BUNDLE_SIG = b"# v2 git bundle\n"
BUNDLE_MAX_LINES = 1024
BUNDLE_MAX_LINE = 1024

# B3 failure reasons returned in "stderr_tail" (T-6521): an enum derived from fixed message patterns, never text.
FAILURE_REASONS = frozenset({"host_key_mismatch", "auth_refused", "remote_rejected", "connection_failed", "other"})
_REASON_PATTERNS = (
    ("host_key_mismatch", ("Host key verification failed", "REMOTE HOST IDENTIFICATION HAS CHANGED")),
    ("auth_refused", ("Permission denied", "Authentication failed", "no mutual signature", "agent refused")),
    ("remote_rejected", ("[remote rejected]", "[rejected]", "hook declined", "failed to push some refs")),
    ("connection_failed", ("Could not resolve hostname", "Connection refused", "timed out", "Connection closed",
                           "Connection reset", "No route to host", "Network is unreachable",
                           "kex_exchange_identification")),
)
_C0_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f]")


def classify_failure(text: str) -> str:
    """stderr text -> one member of FAILURE_REASONS. The text itself is never returned."""
    for reason, needles in _REASON_PATTERNS:
        if any(n in text for n in needles):
            return reason
    return "other"


GIT_C = ("core.hooksPath=/dev/null", "core.fsmonitor=false", "protocol.ext.allow=never",
         "transfer.fsckObjects=true", "fetch.fsckObjects=true", "credential.helper=", "core.askPass=",
         "gc.auto=0")
MIRROR_CONFIG = "[core]\n\trepositoryformatversion = 0\n\tbare = true\n"
REAL_BINS = {"git": "/usr/bin/git", "ssh": "/usr/bin/ssh", "ssh_agent": "/usr/bin/ssh-agent",
             "ssh_add": "/usr/bin/ssh-add"}


class RunFailure(Exception):
    """A run ended in an error. `code` is a credential_proxy STATUS code; `info` feeds the audit."""

    def __init__(self, code: str, info: Optional[dict] = None, **extra):
        super().__init__(code)
        self.code, self.info, self.extra = code, info or {}, extra


# ------------------------------------------------------------------------------ bundle

def parse_bundle(data: bytes) -> tuple:
    """Strict, bounded v2 header parse -> (prerequisite shas, head shas, pack bytes).

    Exactly the v2 signature line (no v3, no capabilities); prerequisite lines `-<40hex>[ comment]`,
    then head lines `<40hex> <printable ascii ref>`, then a REQUIRED blank line, then a pack.
    Ref names are used only to find `new` among the heads, never as refnames. Anything else raises
    ValueError (the caller maps it to bundle_invalid)."""
    if not data.startswith(BUNDLE_SIG):
        raise ValueError("signature")
    pos, lines, prereqs, heads = len(BUNDLE_SIG), 0, [], []
    while True:
        nl = data.find(b"\n", pos, pos + BUNDLE_MAX_LINE + 1)
        if nl < 0:
            raise ValueError("header")
        line, pos, lines = data[pos:nl], nl + 1, lines + 1
        if lines > BUNDLE_MAX_LINES:
            raise ValueError("header too long")
        if line == b"":
            break
        if b"\0" in line:
            raise ValueError("nul")
        if line[:1] == b"-":
            if heads:
                raise ValueError("order")
            sha, rest = line[1:41], line[41:]
            if not _SHA_RE.fullmatch(sha.decode("latin-1")) or (rest and rest[:1] != b" "):
                raise ValueError("prerequisite")
            prereqs.append(sha.decode())
        else:
            sha, rest = line[:40], line[40:]
            if (not _SHA_RE.fullmatch(sha.decode("latin-1")) or rest[:1] != b" " or len(rest) < 2
                    or any(c < 0x20 or c > 0x7e for c in rest)):
                raise ValueError("head")
            heads.append(sha.decode())
    pack = data[pos:]
    if not heads or not pack:
        raise ValueError("empty")
    return prereqs, heads, pack


# ------------------------------------------------------------------------------ handle

def _killpg(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


class RunHandle:
    """Registered in Grant.inflight; revoke, expiry and close() call kill()."""

    def __init__(self):
        self.killed = threading.Event()
        self._lock = threading.Lock()
        self._pgids: list = []
        self._info_supplier: Optional[Callable[[], dict]] = None
        self.push_launched = False

    def set_info_supplier(self, supplier: Callable[[], dict]) -> None:
        with self._lock:
            self._info_supplier = supplier

    def snapshot_info(self) -> dict:
        with self._lock:
            supplier = self._info_supplier
        if supplier is None:
            return {}
        try:
            return dict(supplier())
        except Exception:
            return {}

    def track(self, pgid: int) -> None:
        with self._lock:
            self._pgids.append(pgid)
            dead = self.killed.is_set()
        if dead:
            _killpg(pgid)

    def kill(self) -> None:
        self.killed.set()
        self.kill_groups()

    def kill_groups(self) -> None:
        with self._lock:
            groups = list(self._pgids)
        for g in groups:
            _killpg(g)


class _Buf:
    """Bounded capture: tail mode keeps the last TAIL_BYTES; head mode keeps the first cap+1 bytes."""

    def __init__(self, head_cap: Optional[int] = None):
        self.data = bytearray()
        self.head_cap = head_cap
        self.overflow = False

    def add(self, chunk: bytes) -> None:
        if self.head_cap is not None:
            room = self.head_cap + 1 - len(self.data)
            if room > 0:
                self.data += chunk[:room]
            if len(self.data) > self.head_cap:
                self.overflow = True
            return
        self.data += chunk
        if len(self.data) > 2 * TAIL_BYTES:
            del self.data[:-TAIL_BYTES]


def _drain(stream, buf: _Buf) -> None:
    try:
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            buf.add(chunk)
    except (OSError, ValueError):
        pass


def _feed(stream, data: bytes) -> None:
    try:
        stream.write(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


class Run:
    def __init__(self, tmpl: ct.Template, params: dict, *, state_dir, bins: Optional[dict], clock,
                 handle: RunHandle, run_id: str, lease_error: Callable, remaining: Callable,
                 value_source):
        if not RUN_ID_RE.fullmatch(run_id):
            raise ValueError("run id")
        self.t, self.params, self.clock, self.handle, self.run_id = tmpl, params, clock, handle, run_id
        self.bins = dict(REAL_BINS)
        self.bins.update(bins or {})
        self.lease_error, self.remaining, self.value_source = lease_error, remaining, value_source
        self.state = Path(state_dir)
        self.runs_dir = self.state / "runs"
        self.run_dir = self.runs_dir / run_id
        self.home, self.agent_dir = self.run_dir / "home", self.run_dir / "agent"
        self.mirror = self.state / "mirrors" / f"{tmpl.remote.id}.git"
        self.start_mono = clock.monotonic()
        self.deadline = self.start_mono + tmpl.timeout_s
        self.patterns: list = []
        self.agent: Optional[subprocess.Popen] = None
        self.lock_fd: Optional[int] = None
        self.ssh_cmd = ""
        self.incoming = False
        self.marker_set = False
        self.residue = False
        self.git_exit: Optional[int] = None
        self.redactions = 0
        self.bytes_in = 0
        self.bytes_out = 0
        self.pushed: Optional[dict] = None
        self.pushed_confirmed: Optional[bool] = None
        self.push_old: Optional[str] = None
        self.handle.set_info_supplier(self.info)

    # ------------------------------------------------------------------ info
    def info(self) -> dict:
        i = {"git_exit": self.git_exit, "bytes_in": self.bytes_in, "bytes_out": self.bytes_out,
             "redactions": self.redactions,
             "duration_ms": int((self.clock.monotonic() - self.start_mono) * 1000)}
        pushed, confirmed = self.pushed, self.pushed_confirmed
        if pushed is None and self.handle.push_launched and self.t.kind == ct.KIND_PUSH:
            pushed, confirmed = {"old": self.push_old, "new": self.params["new"]}, False
        if pushed is not None:
            i["pushed"], i["pushed_confirmed"] = pushed, confirmed
        return i

    # ------------------------------------------------------------- supervision
    def _fail(self, code: str, **extra) -> RunFailure:
        return RunFailure(code, self.info(), **extra)

    def _check(self, budget: bool = True) -> None:
        """R3: polled on the INJECTED clock. Lease death first, then the run's own timeout."""
        err = self.lease_error()
        if err:
            self.handle.kill()
            raise self._fail(err)
        if self.handle.killed.is_set():
            self.handle.kill()
            raise self._fail("internal_error")
        if budget and self.clock.monotonic() >= self.deadline:
            self.handle.kill()
            raise self._fail("run_timeout")

    def _sleep(self, s: float) -> None:
        self.handle.killed.wait(s)

    # ----------------------------------------------------------------- env
    def _env(self, *, net: bool = False, sock: bool = False) -> dict:
        e = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "ssh"}
        if net:
            e["GIT_SSH_COMMAND"] = self.ssh_cmd
        if sock:
            e["SSH_AUTH_SOCK"] = str(self.agent_dir / "sock")
        return e

    def _build_ssh_cmd(self) -> str:
        kh, sock = str(self.run_dir / "known_hosts"), str(self.agent_dir / "sock")
        for p in (kh, sock):
            if not SAFE_PATH_RE.fullmatch(p):
                raise RunFailure("internal_error")
        opts = ["BatchMode=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile={kh}",
                "GlobalKnownHostsFile=/dev/null", f"IdentityAgent={sock}", "IdentityFile=none",
                "PreferredAuthentications=publickey", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
                "ProxyCommand=none", "ProxyJump=none", "PermitLocalCommand=no", "ForwardAgent=no", "ForwardX11=no",
                "ClearAllForwardings=yes", "ControlMaster=no", "ControlPath=none", "UpdateHostKeys=no",
                "LogLevel=ERROR", "ConnectTimeout=15"]
        words = ["/usr/bin/ssh", "-F", "/dev/null"]
        for o in opts:
            words += ["-o", o]
        return " ".join(shlex.quote(w) for w in words)

    # ----------------------------------------------------------------- exec
    def _exec(self, argv: list, env: dict, *, stdin: Optional[bytes] = None, head_cap: Optional[int] = None,
              supervised: bool = True, track: bool = True, timeout: Optional[float] = None, budget: bool = True):
        """-> (rc, stdout bytes, stderr bytes, overflow). Raises RunFailure on lease death/timeout/kill.
        `budget=False` keeps lease/kill supervision but not the run's own timeout (mirror pruning)."""
        if supervised:
            self._check(budget)
        p = subprocess.Popen(argv, env=env, cwd=str(self.home), stdin=subprocess.PIPE if stdin is not None
                             else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             close_fds=True, start_new_session=True)
        if track:
            self.handle.track(p.pid)
        out, err = _Buf(head_cap), _Buf()
        threads = [threading.Thread(target=_drain, args=(p.stdout, out), daemon=True),
                   threading.Thread(target=_drain, args=(p.stderr, err), daemon=True)]
        if stdin is not None:
            threads.append(threading.Thread(target=_feed, args=(p.stdin, stdin), daemon=True))
        for th in threads:
            th.start()
        stop_at = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                try:
                    rc = p.wait(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if supervised:
                    self._check(budget)
                if out.overflow:
                    _killpg(p.pid)
                    p.wait(timeout=10)
                    raise self._fail("output_too_large")
                if stop_at is not None and time.monotonic() > stop_at:
                    _killpg(p.pid)
                    p.wait(timeout=10)
                    raise self._fail("run_failed")
            if supervised and self.handle.killed.is_set():
                self._check(budget)
        finally:
            _killpg(p.pid)                      # stragglers holding a pipe open
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            for th in threads:
                th.join(5)
        if out.overflow:
            raise self._fail("output_too_large")
        if self.patterns and cp.has_hit([bytes(err.data)], self.patterns):
            raise cp.ValueReflected("response")     # defence in depth: stderr is not returned, but a window is a hit
        return rc, bytes(out.data), bytes(err.data), out.overflow

    def _git(self, args: list, *, net: bool = False, stdin: Optional[bytes] = None, head_cap: Optional[int] = None,
             supervised: bool = True, track: bool = True, budget: bool = True, timeout: Optional[float] = None,
             extra_c: tuple = ()):
        argv = [self.bins["git"]]
        for c in GIT_C + tuple(extra_c):
            argv += ["-c", c]
        argv.append(f"--git-dir={self.mirror}")
        argv += args
        rc, out, err, _ = self._exec(argv, self._env(net=net), stdin=stdin, head_cap=head_cap,
                                     supervised=supervised, track=track, budget=budget,
                                     timeout=timeout if timeout is not None else (None if supervised else CLEANUP_S))
        if net:
            self.git_exit = rc
        return rc, out, err

    def _tail(self, err: bytes) -> str:
        """Bounded, C0-clean text (only \t and \n survive). Used to classify; never returned to a seat."""
        text = err[-TAIL_BYTES:][-STDERR_TAIL:].decode("utf-8", "ignore")
        return _C0_RE.sub("", text)

    def _failed(self, err: bytes, code: str = "run_failed") -> RunFailure:
        """A failed child: "stderr_tail" is a FAILURE_REASONS enum, never stderr text (raw or redacted)."""
        return self._fail(code, stderr_tail=classify_failure(self._tail(err)))

    # --------------------------------------------------------------- dirs
    def _setup_dirs(self) -> None:
        self.runs_dir.mkdir(mode=0o700, exist_ok=True)
        (self.state / "mirrors").mkdir(mode=0o700, exist_ok=True)
        for d in (self.run_dir, self.home, self.agent_dir):
            d.mkdir(mode=0o700)
            d.chmod(0o700)
        kh = self.run_dir / "known_hosts"
        fd = os.open(str(kh), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(self.t.remote.known_hosts)
        self.ssh_cmd = self._build_ssh_cmd()

    def _prepare_mirror(self) -> None:
        mirrors = self.state / "mirrors"
        init_lock = os.open(str(mirrors / f"{self.t.remote.id}.init"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(init_lock, fcntl.LOCK_EX)
            if not (self.mirror / "HEAD").is_file():
                self.mirror.mkdir(mode=0o700, exist_ok=True)
                argv = [self.bins["git"], "-c", "core.hooksPath=/dev/null", "init", "-q", "--bare", "--template=",
                        str(self.mirror)]
                rc, _, err, _ = self._exec(argv, self._env(), supervised=True)
                if rc != 0:
                    raise self._failed(err)
        finally:
            os.close(init_lock)
        self._scrub_mirror()

    def _scrub_mirror(self) -> None:
        """Every run rewrites the mirror's config atomically and removes anything a past run left."""
        m = self.mirror
        tmp = m / f"config.{self.run_id}"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(MIRROR_CONFIG)
        os.replace(tmp, m / "config")
        # NOTE: this also runs for ls-remote, which takes no mirror lock, so it can race a locked run's git. That is
        # harmless: git does read info/ (info/exclude and info/attributes, and info/refs for dumb-HTTP servers), but
        # only for working-tree work or a dumb server, which a bare mirror under these hardened, hook-less,
        # network-only commands never does. hooks/ is not read (core.hooksPath is /dev/null), and alternates,
        # shallow and grafts are never legitimately present. The config rewrite is an atomic rename of identical
        # content.
        for sub in ("hooks", "info"):
            p = m / sub
            if p.is_symlink() or p.is_file():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        for rel in ("objects/info/alternates", "shallow", "grafts", "config.worktree", "commondir"):
            try:
                (m / rel).unlink()
            except FileNotFoundError:
                pass

    def _lock_mirror(self) -> None:
        fd = os.open(str(self.state / "mirrors" / f"{self.t.remote.id}.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                     0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                try:
                    self._check()
                except BaseException:
                    os.close(fd)
                    raise
                self._sleep(0.1)
        self.lock_fd = fd
        self._scrub_mirror()
        # Crash recovery order matters: delete EVERY refs/incoming/* BEFORE pruning, or a crashed run's ref keeps
        # its seat objects alive through the prune and they turn into unreachable residue when the ref goes
        # afterwards. Invariant: whenever the marker is cleared, no refs/incoming/* exists and nothing
        # unreachable remains (the same order as _settle_mirror: delete, then prune).
        self._clear_incoming()
        if (self.mirror / DIRTY_MARKER).exists():     # a crash left seat bytes in the object store: prune FIRST
            t0 = self.clock.monotonic()
            self._prune(supervised=True)
            self.deadline += self.clock.monotonic() - t0      # pruning is not the template's own work
            self._clear_marker()

    # ------------------------------------------------- S1: nothing unreachable at import time
    def _set_marker(self) -> None:
        fd = os.open(str(self.mirror / DIRTY_MARKER), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.marker_set = True

    def _clear_marker(self) -> None:
        try:
            (self.mirror / DIRTY_MARKER).unlink()
        except FileNotFoundError:
            pass
        self.marker_set = False

    def _prune(self, *, supervised: bool) -> None:
        """Drop every object not reachable from a ref: `gc --prune=now` repacks with -a (unreachable packed
        objects are discarded) and prunes the loose ones. Failure raises; the marker then stays set."""
        # gc.writeCommitGraph=false: no derived commit-graph file is written (nothing may outlive the run that
        # was not built from upstream refs). gc.packRefs=false: the mirror has a handful of refs, and keeping
        # them loose means the settle step's `update refs/heads/<b>` and `delete refs/incoming/*` never
        # race a packed-refs rewrite; harmless for a bare mirror.
        rc, _, err = self._git(["gc", "--prune=now", "--quiet"], supervised=supervised, track=supervised,
                               budget=False, timeout=PRUNE_S,
                               extra_c=("gc.writeCommitGraph=false", "gc.packRefs=false"))
        if rc != 0:
            raise self._failed(err)

    # -------------------------------------------------------------- agent
    def _start_agent(self) -> None:
        self._check()
        try:
            value = self.value_source.take()
        except Exception:
            raise self._fail("internal_error") from None
        self._check()
        sock = self.agent_dir / "sock"
        self.agent = subprocess.Popen([self.bins["ssh_agent"], "-D", "-a", str(sock)], env=self._env(),
                                      cwd=str(self.home), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
        self.handle.track(self.agent.pid)
        end = time.monotonic() + AGENT_START_S
        while not sock.exists():
            if self.agent.poll() is not None or time.monotonic() > end:
                raise self._fail("run_failed")
            self._check()
            self._sleep(0.02)
        budget = min(self.remaining(), self.deadline - self.clock.monotonic())
        # ssh-agent stores a whole-second monotonic death time, so `-t N` gives a life in (N-1, N] seconds. N is
        # floored to stay inside the budget, but never below 2 so a short budget still leaves the key ~1 s to
        # sign with. The supervise loop (poll <= 0.25 s) is what ends a run at the budget and kills the agent.
        n = max(2, int(budget)) if budget >= 1 else 0
        if n < 1:
            raise self._fail(self.lease_error() or "lease_expired")
        data = value.encode("utf-8")
        if not self.patterns:
            self.patterns = cp.build_patterns(value, value)
        del value
        rc, _, err, _ = self._exec([self.bins["ssh_add"], "-t", str(n), "-"], self._env(sock=True), stdin=data)
        del data
        if rc != 0:
            raise self._fail("run_failed")

    # --------------------------------------------------------- operations
    def _ls(self) -> dict:
        rc, out, err = self._git(["ls-remote", "--heads", "--end-of-options", self.t.remote.url], net=True)
        if rc != 0:
            raise self._failed(err)
        tips = {}
        for line in out.decode("utf-8", "replace").splitlines():
            sha, sep, ref = line.partition("\t")
            if sep and _SHA_RE.fullmatch(sha) and ref.startswith("refs/heads/"):
                b = ref[len("refs/heads/"):]
                if ct.valid_branch(b) and self.t.ref_allowed(b):
                    tips[b] = sha
        return tips

    def _update_refs(self, lines: list, *, supervised: bool = True, track: bool = True) -> None:
        """`git update-ref --stdin`; every line is built only from runner-constructed names."""
        data = "".join(l + "\n" for l in lines).encode()
        rc, _, err = self._git(["update-ref", "--stdin"], stdin=data, supervised=supervised, track=track)
        if rc != 0:
            raise self._failed(err)

    def _types(self, shas: list) -> dict:
        """sha -> object type or 'missing' for the shas the mirror knows."""
        if not shas:
            return {}
        rc, out, err = self._git(["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                                 stdin=("\n".join(shas) + "\n").encode())
        if rc != 0:
            raise self._failed(err)
        res = {}
        for line in out.decode("ascii", "replace").splitlines():
            parts = line.split(" ")
            if len(parts) >= 2:
                res[parts[0]] = parts[1]
        return res

    def _fetch_branches(self, branches: list) -> None:
        if not branches:
            return
        self._update_refs([f"delete refs/heads/{b}" for b in branches])
        specs = [f"refs/heads/{b}:refs/heads/{b}" for b in branches]
        rc, _, err = self._git(["fetch", "--no-tags", "--end-of-options", self.t.remote.url, *specs], net=True)
        if rc != 0:
            raise self._failed(err)

    def _clear_incoming(self, *, supervised: bool = True, track: bool = True) -> None:
        rc, out, err = self._git(["for-each-ref", "--format=%(refname)", "refs/incoming/"], supervised=supervised,
                                 track=track)
        if rc != 0:
            raise self._failed(err)
        names = [l for l in out.decode("utf-8", "replace").splitlines() if l.startswith("refs/incoming/x_")]
        names = [n for n in names if RUN_ID_RE.fullmatch(n[len("refs/incoming/"):])]
        if names:
            self._update_refs([f"delete {n}" for n in names], supervised=supervised, track=track)

    def _op_ls(self) -> dict:
        tips = self._ls()
        return {"refs": {f"refs/heads/{b}": s for b, s in sorted(tips.items())}}

    def _op_fetch(self) -> dict:
        tips = self._ls()
        present = [b for b in self.params["branches"] if b in tips]
        self._fetch_branches(present)
        if not present:
            return {"refs": {}}
        types = self._types(self.params["haves"])
        haves = [h for h in self.params["haves"] if types.get(h) == "commit"]
        rc, out, err = self._git(["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/"])
        have_refs = {}
        for line in out.decode("utf-8", "replace").splitlines():
            sha, _, ref = line.partition(" ")
            if ref.startswith("refs/heads/") and ref[len("refs/heads/"):] in present:
                have_refs[ref] = sha
        args = ["bundle", "create", "--end-of-options", "-", *sorted(have_refs), *[f"^{h}" for h in haves]]
        rc, data, err = self._git(args, head_cap=self.t.max_bundle_bytes)
        refs = dict(sorted(have_refs.items()))
        if rc != 0:
            if b"empty bundle" in err:
                return {"refs": refs}
            raise self._failed(err)
        self.bytes_out = len(data)
        return {"refs": refs, "bundle": data}

    def _has_residue(self, index_pack_out: bytes, new: str) -> bool:
        """True unless EVERY object the import stored is reachable from upstream tips plus `new`. A pack may
        carry extra objects no ref reaches; those must not outlive the run. Any doubt means residue."""
        try:
            name = index_pack_out.decode("ascii", "replace").strip().split("\t")[-1]
            if not _SHA_RE.fullmatch(name):
                return True
            idx = (self.mirror / "objects" / "pack" / f"pack-{name}.idx").read_bytes()
            if idx[:8] != b"\xfftOc\x00\x00\x00\x02":
                return True
            total = int.from_bytes(idx[8 + 255 * 4:8 + 256 * 4], "big")
            base = 8 + 1024
            stored = {idx[base + 20 * i:base + 20 * (i + 1)].hex() for i in range(total)}
            rc, out, _ = self._git(["rev-list", "--objects", "--no-object-names", "--branches", "--end-of-options",
                                    new], head_cap=RESIDUE_SCAN_BYTES)
            if rc != 0:
                return True
            reachable = set(out.decode("ascii", "replace").split())
            return not stored <= reachable
        except (OSError, RunFailure, ValueError):
            return True

    def _settle_mirror(self) -> None:
        """Under the lock, last thing: restore the invariant that the mirror holds nothing unreachable.
        Landed push: the pushed objects ARE upstream now, so refs/heads/<branch> := new makes them reachable
        (then prune only if the pack carried extras). Anything else: drop refs/incoming/<run_id> and prune."""
        if not self.marker_set:
            if self.incoming:
                self._clear_incoming(supervised=False, track=False)
            return
        branch, new = self.params["branch"], self.params["new"]
        landed = self.pushed_confirmed is True
        lines = [f"delete refs/incoming/{self.run_id}"]
        if landed:
            lines.insert(0, f"update refs/heads/{branch} {new}")
        self._update_refs(lines, supervised=False, track=False)
        self.incoming = False
        if not landed or self.residue:
            self._prune(supervised=False)
        self._clear_marker()

    def _op_push(self) -> dict:
        t, p = self.t, self.params
        branch, new, old = p["branch"], p["new"], p.get("old")
        prereqs, heads, pack = self.bundle
        tips = self._ls()
        remote_tip = tips.get(branch)
        self.push_old = remote_tip
        if remote_tip is None:
            if old:
                raise self._fail("non_fast_forward")
            if not t.allow_create:
                raise self._fail("ref_denied")
        elif old and old != remote_tip:
            raise self._fail("non_fast_forward")
        names = ([branch] if remote_tip else []) + [b for b in t.exact_refs() if b in tips and b != branch]
        self._fetch_branches(names)
        if len(prereqs) > MAX_PREREQS:
            raise self._fail("bundle_invalid")
        types = self._types(prereqs)
        if any(types.get(s) != "commit" for s in prereqs):
            raise self._fail("bundle_prereq_missing")
        for s in prereqs:        # S1: a prerequisite must be reachable from an UPSTREAM tip (mirror refs/heads/*)
            rc, out, err = self._git(["for-each-ref", "--contains", s, "--format=%(refname)", "refs/heads/"])
            if rc != 0 or not out.strip():
                raise self._fail("bundle_prereq_missing")
        self._set_marker()       # from here until settle, seat bytes may sit in the object store
        rc, out, err = self._git(["index-pack", "--stdin", "--fix-thin", "--strict"], stdin=pack)
        if rc != 0:
            raise self._fail("bundle_invalid")
        if self._types([new]).get(new) != "commit":
            raise self._fail("bundle_invalid")
        self.residue = self._has_residue(out, new)
        self.incoming = True
        self._update_refs([f"update refs/incoming/{self.run_id} {new}"])
        if remote_tip:
            rc, _, err = self._git(["merge-base", "--is-ancestor", remote_tip, new])
            if rc == 1:
                raise self._fail("non_fast_forward")
            if rc != 0:
                raise self._fail("bundle_invalid")
        self.handle.push_launched = True
        rc, _, err = self._git(["push", "--end-of-options", t.remote.url, f"{new}:refs/heads/{branch}"], net=True)
        if rc != 0:
            self.handle.push_launched = False          # a push that exited non-zero did not land
            raise self._failed(err)
        self.pushed, self.pushed_confirmed = {"old": remote_tip, "new": new}, True
        return {"refs": {f"refs/heads/{branch}": new}}

    # ---------------------------------------------------------------- run
    def run(self) -> dict:
        """-> result dict (refs, optional bundle bytes). Raises RunFailure. Always tears down."""
        try:
            self._setup_dirs()
            if self.t.kind == ct.KIND_PUSH:
                try:
                    self.bundle = parse_bundle(self.params["bundle"])
                except ValueError:
                    raise self._fail("bundle_invalid") from None
                if self.params["new"] not in self.bundle[1]:
                    raise self._fail("bundle_invalid")
                self.bytes_in = len(self.params["bundle"])
            self._prepare_mirror()
            if self.t.kind != ct.KIND_LS:
                self._lock_mirror()
            self._start_agent()
            result = {ct.KIND_LS: self._op_ls, ct.KIND_FETCH: self._op_fetch, ct.KIND_PUSH: self._op_push}[self.t.kind]()
            self._scan_result(result)                  # a window in any returned byte: refuse, never redact
            err = self.lease_error()                   # check 3: before any byte goes back
            if err:
                raise self._fail(err)
            return result
        except RunFailure:
            raise
        finally:
            self._teardown()

    def _scan_result(self, result: dict) -> None:
        blobs = []
        for ref, sha in result.get("refs", {}).items():
            blobs += [str(ref).encode("utf-8", "replace"), str(sha).encode("utf-8", "replace")]
        bundle = result.get("bundle")
        if bundle:
            blobs += [bundle, base64.b64encode(bundle)]
        if cp.has_hit(blobs, self.patterns):
            raise cp.ValueReflected("response")

    def _teardown(self) -> None:
        self.handle.kill_groups()               # nothing may still be writing before the mirror is settled
        try:
            if (self.incoming or self.marker_set) and self.mirror.is_dir():
                try:
                    self._settle_mirror()       # on failure the marker stays: the next locked run prunes first
                except (RunFailure, OSError, cp.ValueReflected):
                    pass
        finally:
            self.handle.kill_groups()
            if self.agent is not None:
                try:
                    self.agent.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if self.lock_fd is not None:
                try:
                    os.close(self.lock_fd)
                except OSError:
                    pass
                self.lock_fd = None
            remove_run_dir(self.runs_dir, self.run_dir)


def remove_run_dir(runs_dir: Path, run_dir: Path) -> None:
    """rmtree only a runner-created run dir directly under state_dir/runs."""
    if (run_dir.parent == runs_dir and RUN_ID_RE.fullmatch(run_dir.name) and run_dir.is_dir()
            and not run_dir.is_symlink()):
        shutil.rmtree(run_dir, ignore_errors=True)
