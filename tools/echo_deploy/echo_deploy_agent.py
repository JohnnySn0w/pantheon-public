#!/usr/bin/env python3
"""echo-deploy-agent: forced-command deploy agent for the Echo hvnode container.

Intent: let the HO ship a verified Echo bundle into the container through one
forced-command SSH key with no shell, and roll it back (ADR-251 B6, T-6393).
Design: knowledge/episodic/2026-11-10-echo-hvnode-scoping/b6-cutover-deploy-path.md.

Installed by Recovery as /usr/local/sbin/echo-deploy-agent, run as the `echo` user via
    command="/usr/local/sbin/echo-deploy-agent",restrict
The subcommand arrives in SSH_ORIGINAL_COMMAND. Whitelist (anything else refused):
    install <bundle-sha256>   (tar stream on stdin)
    activate <sha>
    deactivate
    rollback
    status
    config-restart <subsystem>   (subsystem must be in CONFIG_RESTART_ALLOWLIST; no free-form JSON)
Every outcome is exactly one JSON line on stdout; exit 0 on success, 1 otherwise.
Single file, stdlib only, so Recovery installs and reviews one artifact.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import PurePosixPath
from typing import Callable

CONFIG_PATH = "/etc/echo/deploy.env"  # root-owned KEY=VALUE file; the only config source
DEFAULT_ROOT = "/opt/echo"
DEFAULT_MAX_BYTES = 2 * 1024**3
DEFAULT_MIN_FREE = 3 * 1024**3
DEFAULT_MAX_MEMBERS = 10_000
MAX_PATH_LEN = 512
MAX_DEPTH = 16
VERIFY_TIMEOUT = 60.0
UNIT = "echo.service"
SHA_RE = re.compile(r"[0-9a-f]{64}")  # always .fullmatch
MANIFEST = "MANIFEST.json"
LOG_RE = re.compile(r"\b(WARN|ERROR)\b")
ERR_RE = re.compile(r"\bERROR\b")


class AgentError(Exception):
    """A refusal; str(exc) is the machine-readable reason."""


def user_bus_env() -> dict:
    """Env so `systemctl --user` / `journalctl --user` reach the user bus from a forced-command
    session. Derived from our uid, never taken from the caller's environment."""
    rt = f"/run/user/{os.getuid()}"
    return {"XDG_RUNTIME_DIR": rt, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={rt}/bus"}


def default_run(cmd: list[str], timeout: float = 30.0, env: dict | None = None) -> tuple[int, str]:
    env = {**(os.environ if env is None else env), **user_bus_env()}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"
    return p.returncode, p.stdout + p.stderr


STATUS_REQUEST_TOPIC = "echo/config/status/request"  # echo-prismatic config_control.rs:141-152
STATUS_REPLY_TOPIC = "echo/config/status/reply"      # read-only pair: accepts only op:get resource:status


def _write_client_options(tmpdir: str, user: str, password: str) -> None:
    """mosquitto clients read $XDG_CONFIG_HOME/mosquitto_{pub,sub}; keeps the password out of argv."""
    for name in ("mosquitto_pub", "mosquitto_sub"):
        fd = os.open(os.path.join(tmpdir, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(f"-u {user}\n-P {password}\n")


def default_probe(run: Callable, sleep: Callable, popen: Callable = subprocess.Popen,
                  cfg: dict | None = None) -> tuple[bool, str]:
    """Publish config-control `get status` on loopback (status pair) and require ok:true.

    cfg comes from the root-owned config file, never the environment:
    PROBE_CMD overrides (a command whose exit 0 means healthy);
    PROBE_USER + PROBE_PASSWORD_FILE: credentialed (svc-status-reader); both unset = anonymous.
    A half-configured or unreadable setup is a failure, never anonymous.
    """
    cfg = cfg or {}
    override = cfg.get("PROBE_CMD")
    if override:
        rc, out = run(shlex.split(override), 30.0)
        return rc == 0, f"probe rc={rc} {out.strip()[:200]}"
    user, pwfile = cfg.get("PROBE_USER"), cfg.get("PROBE_PASSWORD_FILE")
    tmpdir, child_env = None, dict(os.environ)
    try:
        if user or pwfile:
            if not (user and pwfile):
                return False, "probe credentials half-configured (need user and password file)"
            try:
                with open(pwfile) as fh:
                    password = fh.read().rstrip("\r\n")
            except OSError as exc:
                return False, f"probe password file unreadable: {type(exc).__name__}"
            if not password or any(c.isspace() for c in password + user):
                return False, "probe credential empty or contains whitespace"
            tmpdir = tempfile.mkdtemp(prefix="echo-probe-")  # 0700
            _write_client_options(tmpdir, user, password)
            child_env["XDG_CONFIG_HOME"] = tmpdir
        rid = f"deploy-{os.getpid()}-{int(time.time())}"
        sub = popen(["mosquitto_sub", "-h", "127.0.0.1", "-p", "1883", "-t", STATUS_REPLY_TOPIC,
                     "-C", "5", "-W", "8"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, env=child_env)
        try:
            sleep(0.5)
            req = json.dumps({"request_id": rid, "op": "get", "resource": "status"})
            run(["mosquitto_pub", "-h", "127.0.0.1", "-p", "1883", "-q", "1", "-t", STATUS_REQUEST_TOPIC,
                 "-m", req], 10.0, child_env)
            out, _ = sub.communicate(timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            sub.kill()
            return False, f"probe error: {exc}"
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    for line in out.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("request_id") == rid:
            return bool(msg.get("ok")), f"status reply ok={msg.get('ok')}"
    return False, "no status reply"


CONFIG_REQUEST_TOPIC = "echo/config/request"  # svc-config-operator: write here, read the reply topic only
CONFIG_REPLY_TOPIC = "echo/config/reply"
# Adding a subsystem is a reviewed code change, never configuration (T-7134).
CONFIG_RESTART_ALLOWLIST = frozenset({"speechmatics-stt"})
SUBSYSTEM_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")  # always .fullmatch
CONFIG_REPLY_WAIT = 10  # seconds mosquitto_sub waits for the reply


def _read_credentials(user: str | None, pwfile: str | None) -> tuple[str, str]:
    """Credentials for the config-operator principal. Same rules as the probe's, except that
    unset is a refusal: this verb is never anonymous."""
    if not (user and pwfile):
        raise AgentError("config credentials not configured (need CONFIG_USER and CONFIG_PASSWORD_FILE)")
    try:
        with open(pwfile) as fh:
            password = fh.read().rstrip("\r\n")
    except OSError as exc:
        raise AgentError(f"config password file unreadable: {type(exc).__name__}")
    if not password or any(c.isspace() for c in password + user):
        raise AgentError("config credential empty or contains whitespace")
    return user, password


def config_restart(run: Callable, sleep: Callable, popen: Callable, cfg: dict, subsystem: str) -> dict:
    """Publish a fixed-shape apply_restart on the config request topic and wait for the matching reply.

    The request is built here from an allowlisted token; the caller supplies nothing else.
    Subscribes to the reply topic BEFORE publishing. ok is true only for a matching reply with ok:true.
    """
    if subsystem not in CONFIG_RESTART_ALLOWLIST:
        raise AgentError("subsystem-not-allowed")
    user, password = _read_credentials(cfg.get("CONFIG_USER"), cfg.get("CONFIG_PASSWORD_FILE"))
    rid = f"agent-{os.getpid()}-{int(time.time())}"
    result = {"ok": False, "op": "config-restart", "subsystem": subsystem, "request_id": rid}
    tmpdir = tempfile.mkdtemp(prefix="echo-config-")  # 0700
    try:
        _write_client_options(tmpdir, user, password)
        child_env = {**os.environ, "XDG_CONFIG_HOME": tmpdir}
        sub = popen(["mosquitto_sub", "-h", "127.0.0.1", "-p", "1883", "-t", CONFIG_REPLY_TOPIC,
                     "-C", "5", "-W", str(CONFIG_REPLY_WAIT)], stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, env=child_env)
        try:
            sleep(0.5)
            req = json.dumps({"request_id": rid, "op": "apply_restart", "resource": "setting",
                              "payload": {"subsystem": subsystem}})
            run(["mosquitto_pub", "-h", "127.0.0.1", "-p", "1883", "-q", "1", "-t", CONFIG_REQUEST_TOPIC,
                 "-m", req], 10.0, child_env)
            out, _ = sub.communicate(timeout=CONFIG_REPLY_WAIT + 5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            sub.kill()
            result["error"] = f"config-restart error: {type(exc).__name__}"
            return result
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    for line in (out or "").splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("request_id") == rid:
            result["reply"] = msg
            result["ok"] = msg.get("ok") is True
            if not result["ok"]:
                result["error"] = "config reply ok=false"
            return result
    result["error"] = "no matching reply (timeout)"
    return result


CONFIG_KEYS = {"ROOT", "MAX_BYTES", "MIN_FREE", "MAX_MEMBERS", "PROBE_USER", "PROBE_PASSWORD_FILE", "PROBE_CMD",
               "CONFIG_USER", "CONFIG_PASSWORD_FILE"}
INT_KEYS = {"MAX_BYTES", "MIN_FREE", "MAX_MEMBERS"}


def load_config(path: str = CONFIG_PATH, owner_uid: int = 0) -> dict:
    """Parse the KEY=VALUE config. Missing file = defaults. The file must be owned by owner_uid
    (root) and not group/other-writable, or nothing is read (PROBE_CMD runs a command)."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise AgentError(f"config-unreadable: {type(exc).__name__}")
    if st.st_uid != owner_uid or st.st_mode & 0o022:
        raise AgentError("config-untrusted: must be root-owned and not group/other-writable")
    cfg: dict = {}
    try:
        with open(path) as fh:
            for n, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                key, sep, val = line.partition("=")
                key, val = key.strip(), val.strip()
                if not sep or key not in CONFIG_KEYS:
                    raise AgentError(f"config-invalid: line {n}")
                if key in INT_KEYS:
                    try:
                        cfg[key] = int(val)
                    except ValueError:
                        raise AgentError(f"config-invalid: {key} not an integer")
                    if cfg[key] <= 0:
                        raise AgentError(f"config-invalid: {key} must be positive")
                else:
                    cfg[key] = val
    except (OSError, UnicodeDecodeError) as exc:
        raise AgentError(f"config-unreadable: {type(exc).__name__}")
    if "ROOT" in cfg and not os.path.isabs(cfg["ROOT"]):
        raise AgentError("config-invalid: ROOT must be absolute")
    return cfg


@contextlib.contextmanager
def _bad_tar():
    """A malformed or truncated archive is a refusal, not a traceback."""
    try:
        yield
    except (tarfile.TarError, EOFError) as exc:
        raise AgentError(f"bad-tar: {exc}")


class Agent:
    def __init__(self, root=DEFAULT_ROOT, max_bytes=DEFAULT_MAX_BYTES, min_free=DEFAULT_MIN_FREE,
                 statvfs=os.statvfs, run=default_run, probe=None, clock=time.monotonic,
                 sleep=time.sleep, now=time.time, verify_timeout=VERIFY_TIMEOUT,
                 max_members=DEFAULT_MAX_MEMBERS, probe_cfg=None, popen=subprocess.Popen):
        self.root, self.max_bytes, self.min_free = root, max_bytes, min_free
        self.max_members, self.probe_cfg = max_members, probe_cfg or {}
        self.statvfs, self.run, self.clock, self.sleep, self.now = statvfs, run, clock, sleep, now
        self.probe = probe or (lambda: default_probe(self.run, self.sleep, cfg=self.probe_cfg))
        self.verify_timeout, self.popen = verify_timeout, popen
        self.releases = os.path.join(root, "releases")
        self.current_link = os.path.join(root, "current")
        self.state_path = os.path.join(root, "state.json")

    def config_restart(self, subsystem: str) -> dict:
        return config_restart(self.run, self.sleep, self.popen, self.probe_cfg, subsystem)

    # ---- state -----------------------------------------------------------
    def _state(self) -> dict:
        empty = {"current": None, "previous": None}
        try:
            with open(self.state_path) as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            return empty
        if not isinstance(st, dict):
            return empty

        def ok(v):  # only a valid sha can name a release; nothing else may escape releases/
            return v if isinstance(v, str) and SHA_RE.fullmatch(v) else None

        return {"current": ok(st.get("current")), "previous": ok(st.get("previous"))}

    def _write_state(self, current, previous) -> None:
        tmp = self.state_path + ".new"
        with open(tmp, "w") as fh:
            json.dump({"current": current, "previous": previous}, fh)
        os.replace(tmp, self.state_path)

    def _point(self, sha: str) -> None:
        tmp = self.current_link + ".new"
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(os.path.join(self.releases, sha), tmp)
        os.replace(tmp, self.current_link)

    # ---- install ---------------------------------------------------------
    def install(self, sha: str, stream) -> dict:
        os.makedirs(self.releases, exist_ok=True)
        incoming_dir = os.path.join(self.root, ".incoming")
        os.makedirs(incoming_dir, exist_ok=True)
        incoming = os.path.join(incoming_dir, sha + ".tar")
        tmp_dir = os.path.join(self.root, ".tmp-" + sha)
        try:
            self._check_free()  # before: refuse without reading the stream
            self._receive(stream, incoming, sha)
            self._check_free()  # after: the incoming temp file now counts against the floor
            if os.path.lexists(tmp_dir):
                shutil.rmtree(tmp_dir)
            os.mkdir(tmp_dir, 0o755)
            hashes = self._extract(incoming, tmp_dir)
            self._verify_manifest(tmp_dir, hashes)
            final = os.path.join(self.releases, sha)
            if os.path.lexists(final):
                if tree_hashes(final) != hashes:
                    raise AgentError("existing-different-release")
                return {"ok": True, "op": "install", "sha": sha, "already_installed": True}
            os.rename(tmp_dir, final)
            return {"ok": True, "op": "install", "sha": sha, "files": len(hashes)}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            shutil.rmtree(incoming_dir, ignore_errors=True)

    def _check_free(self) -> None:
        vfs = self.statvfs(self.root)
        if vfs.f_bavail * vfs.f_frsize < self.min_free:
            raise AgentError("low-disk")

    def _receive(self, stream, path: str, sha: str) -> None:
        h, total = hashlib.sha256(), 0
        with open(path, "wb") as fh:
            while True:
                chunk = stream.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > self.max_bytes:
                    raise AgentError("oversize")
                h.update(chunk)
                fh.write(chunk)
        if h.hexdigest() != sha:
            raise AgentError("bundle-sha-mismatch")

    def _extract(self, tar_path: str, dest: str) -> dict:
        """Validate and write members one at a time (no tarfile extract). Any refusal aborts the
        whole install; the caller removes the temp dir. Cumulative extracted bytes are capped."""
        hashes: dict[str, str] = {}
        seen: set[str] = set()
        total = count = 0
        try:
            tf = tarfile.open(tar_path, "r:")
        except tarfile.TarError as exc:
            raise AgentError(f"bad-tar: {exc}")
        with tf, _bad_tar():
            while (m := tf.next()) is not None:
                tf.members.clear()  # don't retain TarInfo objects for the whole archive
                count += 1
                if count > self.max_members:
                    raise AgentError("too-many-members")
                name = check_member(m)
                if name in seen:
                    raise AgentError(f"duplicate-member: {name}")
                seen.add(name)
                target = os.path.join(dest, *PurePosixPath(name).parts)
                if m.isdir():
                    os.makedirs(target, mode=0o755, exist_ok=True)
                    continue
                total += m.size
                if total > self.max_bytes:
                    raise AgentError("oversize-extracted")
                os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
                src, h, written = tf.extractfile(m), hashlib.sha256(), 0
                with open(target, "xb") as out:
                    for blk in iter(lambda: src.read(1 << 20), b""):
                        written += len(blk)
                        if written > m.size:
                            raise AgentError("oversize-extracted")
                        h.update(blk)
                        out.write(blk)
                os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)  # drops setuid/setgid/sticky
                hashes[name] = h.hexdigest()
        return hashes

    def _verify_manifest(self, tmp_dir: str, hashes: dict) -> None:
        mpath = os.path.join(tmp_dir, MANIFEST)
        if MANIFEST not in hashes:
            raise AgentError("manifest-missing")
        try:
            with open(mpath) as fh:
                files = json.load(fh)["files"]
        except (OSError, ValueError, KeyError, TypeError):
            raise AgentError("manifest-invalid")
        actual = {k: v for k, v in hashes.items() if k != MANIFEST}
        if not isinstance(files, dict) or files != actual:
            bad = sorted(set(files) ^ set(actual) if isinstance(files, dict) else [])
            raise AgentError(f"manifest-mismatch: {bad[:5]}" if bad else "manifest-mismatch")

    # ---- activate / rollback --------------------------------------------
    def activate(self, sha: str) -> dict:
        if not os.path.isdir(os.path.join(self.releases, sha)):
            raise AgentError("release-not-installed")
        st = self._state()
        old = st["current"]
        was_active = self._is_active()
        started = self.now()
        self._point(sha)
        self._write_state(sha, old if old != sha else st["previous"])
        self._enable_now()
        if was_active and not self._restart_error:
            self._restart()
        ok, why = self._verify(started)
        if ok:
            self._prune()
            return {"ok": True, "op": "activate", "current": sha, "previous": self._state()["previous"]}
        fail = {"ok": False, "op": "activate", "error": "verify-failed", "reason": why}
        if old and os.path.isdir(os.path.join(self.releases, old)):
            started = self.now()
            self._point(old)
            self._write_state(old, st["previous"])
            self._enable_now()
            if not self._restart_error:
                self._restart()
            fail.update(rolled_back=True, rollback_verified=self._verify(started)[0], current=old)
            return fail
        # Nothing to go back to: disable the bad release before forgetting it. If disabling fails,
        # retain the state and symlink so an active bad release is never hidden by cleared state.
        disable_rc, disable_out = self.run(["systemctl", "--user", "disable", "--now", UNIT], 60.0)
        if disable_rc != 0:
            fail.update(rolled_back=False, current=sha, unit_disabled=False,
                        disable_error=f"systemctl disable --now rc={disable_rc}: {disable_out.strip()[:200]}",
                        message="no previous release; disable failed, so current state was retained")
            return fail
        if os.path.lexists(self.current_link):
            os.unlink(self.current_link)
        self._write_state(None, st["previous"])
        fail.update(rolled_back=False, current=None, unit_disabled=True,
                    message="no previous release to revert to; the failed release was deactivated")
        return fail

    def deactivate(self) -> dict:
        st = self._state()
        rc, out = self.run(["systemctl", "--user", "disable", "--now", UNIT], 60.0)
        if rc != 0:
            return {"ok": False, "op": "deactivate", "error": "systemctl-disable-failed",
                    "reason": f"rc={rc}: {out.strip()[:200]}",
                    "current": st["current"], "previous": st["previous"]}
        return {"ok": True, "op": "deactivate", "current": st["current"],
                "previous": st["previous"]}

    def rollback(self) -> dict:
        st = self._state()
        prev = st["previous"]
        if not prev or not os.path.isdir(os.path.join(self.releases, prev)):
            raise AgentError("no-previous-release")
        started = self.now()
        self._point(prev)
        self._write_state(prev, st["current"])
        self._enable_now()
        if not self._restart_error:
            self._restart()
        ok, why = self._verify(started)
        if ok:
            self._prune()
            return {"ok": True, "op": "rollback", "current": prev, "previous": st["current"]}
        return {"ok": False, "op": "rollback", "error": "verify-failed", "reason": why, "current": prev,
                "reverted": False,
                "message": "rollback target failed verification; it is left active and nothing further was reverted"}

    def _restart(self) -> None:
        rc, out = self.run(["systemctl", "--user", "restart", UNIT], 60.0)
        if rc != 0:
            self._restart_error = f"systemctl restart rc={rc}: {out.strip()[:200]}"
        else:
            self._restart_error = None

    def _enable_now(self) -> None:
        rc, out = self.run(["systemctl", "--user", "enable", "--now", UNIT], 60.0)
        if rc != 0:
            self._restart_error = f"systemctl enable --now rc={rc}: {out.strip()[:200]}"
        else:
            self._restart_error = None

    def _is_active(self) -> bool:
        rc, out = self.run(["systemctl", "--user", "is-active", UNIT], 10.0)
        return rc == 0 and out.strip() == "active"

    def _journal(self, since_epoch: float) -> tuple[int, str]:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(since_epoch)) + " UTC"
        return self.run(["journalctl", "--user", "-u", UNIT, "--since", stamp, "--no-pager", "-o", "cat"], 30.0)

    def _verify(self, since_epoch: float) -> tuple[bool, str]:
        if getattr(self, "_restart_error", None):
            return False, self._restart_error
        deadline, why = self.clock() + self.verify_timeout, "timeout"
        while True:
            rc, out = self._journal(since_epoch)
            if rc != 0:  # an unreadable journal must fail the gate, never pass it silently
                return False, "journal-unreadable: " + (out.strip().splitlines() or ["rc=%d" % rc])[0][:200]
            errs = [ln for ln in out.splitlines() if ERR_RE.search(ln)]
            if errs:
                return False, "journal ERROR: " + errs[0][:200]
            rc, out = self.run(["systemctl", "--user", "is-active", UNIT], 10.0)
            if rc == 0 and out.strip() == "active":
                ok, detail = self.probe()
                if ok:
                    return True, "ok"
                why = "probe failed: " + detail
            else:
                why = f"unit not active: {out.strip()[:80]}"
            if self.clock() >= deadline:
                return False, why
            self.sleep(2.0)

    def _prune(self) -> None:
        st = self._state()
        keep = {st["current"], st["previous"]}
        for name in os.listdir(self.releases):
            if not name.startswith(".") and name not in keep:
                shutil.rmtree(os.path.join(self.releases, name), ignore_errors=True)

    # ---- status ----------------------------------------------------------
    def status(self) -> dict:
        st = self._state()
        _, unit = self.run(["systemctl", "--user", "is-active", UNIT], 10.0)
        _, enabled = self.run(["systemctl", "--user", "is-enabled", UNIT], 10.0)
        rc, log = self.run(["journalctl", "--user", "-u", UNIT, "-n", "1000", "--no-pager", "-o", "cat"], 30.0)
        if rc != 0:
            journal, lines = "unreadable: " + (log.strip().splitlines() or ["rc=%d" % rc])[0][:200], []
        else:
            journal, lines = "ok", [ln for ln in log.splitlines() if LOG_RE.search(ln)][-20:]
        return {"ok": True, "op": "status", "current": st["current"], "previous": st["previous"],
                "unit": unit.strip()[:80] or "unknown", "enabled": enabled.strip()[:80] or "unknown",
                "journal": journal, "warn_error_lines": lines}


def check_member(m: tarfile.TarInfo) -> str:
    """Return the normalised member name or raise AgentError."""
    name = m.name
    if not name or name.startswith("/") or "\\" in name or "\0" in name:
        raise AgentError(f"unsafe-path: {name!r}")
    parts = [p for p in PurePosixPath(name).parts if p != "."]
    if not parts or ".." in parts:
        raise AgentError(f"unsafe-path: {name!r}")
    if m.issym():
        raise AgentError(f"symlink-member: {name}")
    if m.islnk():
        raise AgentError(f"hardlink-member: {name}")
    if m.isdev():
        raise AgentError(f"device-member: {name}")
    if m.type == tarfile.GNUTYPE_SPARSE or getattr(m, "sparse", None) is not None:
        raise AgentError(f"sparse-member: {name}")  # holes expand past the size cap
    if m.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
        raise AgentError(f"unsupported-member: {name}")
    if len(name) > MAX_PATH_LEN or len(parts) > MAX_DEPTH:
        raise AgentError(f"path-too-long-or-deep: {name[:40]!r}")
    return "/".join(parts)


def tree_hashes(root: str) -> dict:
    """sha256 per file under root (symlinks are never followed or counted as files)."""
    out = {}
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p):
                out[os.path.relpath(p, root)] = "symlink"
                continue
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = hashlib.file_digest(fh, "sha256").hexdigest()
    return out


def parse_command(raw: str | None) -> tuple[str, list[str]]:
    """Whitelist the forced-command line; raise AgentError on anything else."""
    if not raw or not raw.strip():
        raise AgentError("no-command")
    try:
        argv = shlex.split(raw)
    except ValueError:
        raise AgentError("unparseable-command")
    verb, args = argv[0], argv[1:]
    arity = {"install": 1, "activate": 1, "deactivate": 0, "rollback": 0, "status": 0,
             "config-restart": 1}
    if verb not in arity:
        raise AgentError(f"command-not-allowed: {verb[:40]}")
    if len(args) != arity[verb]:
        raise AgentError(f"bad-arguments: {verb}")
    if verb == "config-restart":
        if not SUBSYSTEM_RE.fullmatch(args[0]) or args[0] not in CONFIG_RESTART_ALLOWLIST:
            raise AgentError("subsystem-not-allowed")
    elif args and not SHA_RE.fullmatch(args[0]):
        raise AgentError("bad-sha")
    return verb, args


def main(env=None, stdin=None, stdout=None, config_path: str = CONFIG_PATH, config_owner_uid: int = 0,
         **agent_kw) -> int:
    """Only SSH_ORIGINAL_COMMAND is read from env; all other config is the root-owned file."""
    env = os.environ if env is None else env
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout
    try:
        cfg = load_config(config_path, config_owner_uid)
        agent = Agent(root=cfg.get("ROOT", DEFAULT_ROOT), max_bytes=cfg.get("MAX_BYTES", DEFAULT_MAX_BYTES),
                      min_free=cfg.get("MIN_FREE", DEFAULT_MIN_FREE),
                      max_members=cfg.get("MAX_MEMBERS", DEFAULT_MAX_MEMBERS), probe_cfg=cfg, **agent_kw)
        verb, args = parse_command(env.get("SSH_ORIGINAL_COMMAND"))
        os.makedirs(agent.root, exist_ok=True)
        with open(os.path.join(agent.root, ".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if verb == "install":
                result = agent.install(args[0], stdin)
            elif verb == "activate":
                result = agent.activate(args[0])
            elif verb == "deactivate":
                result = agent.deactivate()
            elif verb == "rollback":
                result = agent.rollback()
            elif verb == "config-restart":
                result = agent.config_restart(args[0])
            else:
                result = agent.status()
    except BlockingIOError:
        result = {"ok": False, "error": "busy"}
    except AgentError as exc:
        result = {"ok": False, "error": str(exc)}
    except Exception as exc:  # last resort: still one JSON line, nonzero
        result = {"ok": False, "error": f"internal: {type(exc).__name__}: {exc}"}
    stdout.write(json.dumps(result, sort_keys=True) + "\n")
    stdout.flush()
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
