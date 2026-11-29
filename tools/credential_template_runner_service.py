#!/usr/bin/env python3
"""Unprivileged, cross-UID service for credential-template child processes.

The privileged proxy remains the sole authority.  This process accepts one
already-authorised, fully-bound run at a time per connection, consumes exactly
one credential VALUE in memory, and owns only operational mirror/run/replay
state.  Peer identity is checked with SO_PEERCRED before any frame is read.
"""
from __future__ import annotations

import argparse
import os
import pwd
import re
import resource
import secrets
import select
import signal
import socket
import threading
import time
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

try:
    from tools import credential_template_ipc as ipc
    from tools import credential_template_runner as runner
except ImportError:  # pragma: no cover - staged /opt sibling layout
    here = os.path.dirname(os.path.realpath(__file__))
    if here not in sys.path:
        sys.path.append(here)
    import credential_template_ipc as ipc
    import credential_template_runner as runner


MAX_CONNECTIONS = 16
REPLAY_RETENTION_S = 24 * 3600
REPLAY_MAX = 4096
RUN_RE = re.compile(r"x_[0-9a-f]{24}")


class _Clock:
    @staticmethod
    def time():
        return time.time()

    @staticmethod
    def monotonic():
        return time.monotonic()


@dataclass(frozen=True)
class ExecutionRequest:
    binding: ipc.Binding
    template: object
    params: dict
    remaining_s: float

    @staticmethod
    def run_failure(code: str, info: Optional[dict] = None, **extra):
        return runner.RunFailure(code, info or {}, **extra)


class _ReplayStore:
    """Bounded, runner-operational anti-replay markers; never authority or secret data."""

    def __init__(self, root: Path):
        self.root = root
        self._lock = threading.Lock()

    def count(self) -> int:
        try:
            return sum(1 for p in self.root.iterdir() if RUN_RE.fullmatch(p.name) and p.is_file())
        except OSError:
            return 0

    def _prune(self) -> None:
        now = time.time()
        try:
            entries = sorted((p for p in self.root.iterdir() if RUN_RE.fullmatch(p.name) and p.is_file()),
                             key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        survivors = []
        for p in entries:
            try:
                if now - p.stat().st_mtime > REPLAY_RETENTION_S:
                    p.unlink()
                else:
                    survivors.append(p)
            except OSError:
                pass
        # Leave one slot for the reservation that immediately follows this prune.
        for p in survivors[:max(0, len(survivors) - (REPLAY_MAX - 1))]:
            try:
                p.unlink()
            except OSError:
                pass

    def reserve(self, binding: ipc.Binding) -> None:
        with self._lock:
            self._prune()
            try:
                fd = os.open(str(self.root / binding.run_id),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileExistsError as exc:
                raise ipc.ProtocolError("replayed run") from exc
            with os.fdopen(fd, "wb") as stream:
                stream.write(b"used\n")


class RunnerService:
    def __init__(self, listener: socket.socket, state_dir, *, proxy_uid: int, executor: Optional[Callable] = None,
                 bins: Optional[dict] = None):
        # Popen.preexec_fn is unsafe once the service has threads.  Lock the process-wide
        # limit before any accept/connection thread exists; every later child inherits it.
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        self._listener, self.state_dir = listener, Path(state_dir)
        self.proxy_uid, self.executor, self.bins = int(proxy_uid), executor, bins
        self.runs_dir, self.replay_dir = self.state_dir / "runs", self.state_dir / "replay"
        self._stop = threading.Event()
        self._accept_thread: Optional[threading.Thread] = None
        self._threads: set[threading.Thread] = set()
        self._connections: set[socket.socket] = set()
        self._handles: set[runner.RunHandle] = set()
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.completed_connections = 0
        self.live_children = 0
        self._prepare_state()
        self._replay = _ReplayStore(self.replay_dir)
        self._validate_listener()

    @property
    def replay_count(self) -> int:
        return self._replay.count()

    def _prepare_state(self) -> None:
        for directory in (self.state_dir, self.runs_dir, self.replay_dir, self.state_dir / "mirrors"):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory.chmod(0o700)

    def _clean_stale_runs(self) -> None:
        for entry in list(self.runs_dir.iterdir()):
            runner.remove_run_dir(self.runs_dir, entry)

    def _validate_listener(self) -> None:
        if (not isinstance(self._listener, socket.socket)
                or self._listener.family != socket.AF_UNIX
                or not (self._listener.type & socket.SOCK_STREAM)
                or not self._listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise RuntimeError("runner requires one activated AF_UNIX stream listener")
        name = self._listener.getsockname()
        if not isinstance(name, str) or not name:
            raise RuntimeError("runner activated listener has no pathname")
        self._listener.settimeout(0.25)

    def start(self) -> None:
        if self._accept_thread is not None:
            return
        self._clean_stale_runs()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="credential-runner-accept", daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._slots.acquire(blocking=False):
                conn.close()
                continue
            thread = threading.Thread(target=self._serve_connection, args=(conn,), daemon=True)
            with self._lock:
                self._threads.add(thread)
            thread.start()

    def serve_until_one(self) -> None:
        """Foreground one-connection lane used by the cross-UID integration test."""
        self._clean_stale_runs()
        self._listener.settimeout(None)
        try:
            conn, _ = self._listener.accept()
            self._slots.acquire()
            self._serve_connection(conn)
        finally:
            self.close()

    def _error(self, conn: socket.socket, code: str = "protocol") -> None:
        try:
            ipc.send_frame(conn, ipc.ERROR, {"code": code})
        except (OSError, ipc.ProtocolError):
            pass

    @staticmethod
    def _binding(raw) -> ipc.Binding:
        if not isinstance(raw, dict):
            raise ipc.BindingRefused("binding")
        try:
            return ipc.Binding(**raw)
        except (TypeError, ValueError) as exc:
            raise ipc.BindingRefused("binding") from exc

    def _receive_request(self, conn: socket.socket, nonce: str):
        first = ipc.recv_frame(conn)
        if first.kind != ipc.BEGIN or first.payload:
            raise ipc.ProtocolError("begin")
        binding = self._binding(first.meta.get("binding"))
        ipc.validate_bound(first.meta, binding, nonce, 0)
        template = ipc.template_from_wire(first.meta.get("template"))
        if template.ref != binding.template_id or template.kind != binding.kind:
            raise ipc.BindingRefused("template binding")
        bundle_len, value_len, remaining_ms = (first.meta.get("bundle_len"), first.meta.get("value_len"),
                                                first.meta.get("remaining_ms"))
        if (not isinstance(bundle_len, int) or isinstance(bundle_len, bool) or bundle_len < 0
                or bundle_len > template.max_bundle_bytes
                or not isinstance(value_len, int) or isinstance(value_len, bool) or not 1 <= value_len <= ipc.MAX_VALUE
                or not isinstance(remaining_ms, int) or isinstance(remaining_ms, bool)
                or not 1 <= remaining_ms <= 600_000):
            raise ipc.ProtocolError("length")
        bundle, seq = bytearray(), 1
        while len(bundle) < bundle_len:
            frame = ipc.recv_frame(conn)
            ipc.validate_bound(frame.meta, binding, nonce, seq)
            if frame.kind != ipc.BUNDLE_CHUNK or not frame.payload or len(bundle) + len(frame.payload) > bundle_len:
                raise ipc.ProtocolError("bundle")
            bundle.extend(frame.payload)
            seq += 1
        value_frame = ipc.recv_frame(conn)
        ipc.validate_bound(value_frame.meta, binding, nonce, seq)
        if value_frame.kind != ipc.VALUE or len(value_frame.payload) != value_len:
            raise ipc.ProtocolError("value")
        seq += 1
        end = ipc.recv_frame(conn)
        ipc.validate_bound(end.meta, binding, nonce, seq)
        if (end.kind != ipc.END or end.payload or end.meta.get("bundle_bytes") != bundle_len
                or end.meta.get("value_bytes") != value_len
                or end.meta.get("digest") != ipc.request_digest(first.meta, bytes(bundle), value_frame.payload)):
            raise ipc.ProtocolError("end")
        # Reject bytes already queued after END.  A connection is one complete request, never a stream of requests.
        readable, _, _ = select.select([conn], [], [], 0.02)
        if readable:
            extra = conn.recv(1, socket.MSG_PEEK)
            if extra:
                raise ipc.ProtocolError("extra frame")
            raise ipc.ProtocolError("disconnect")
        params = ipc.params_from_wire(template, first.meta.get("params"), bytes(bundle))
        self._replay.reserve(binding)
        request = ExecutionRequest(binding, template, params, remaining_ms / 1000.0)
        return request, ipc.OneShotValue(value_frame.payload), seq + 1

    def _watch(self, conn: socket.socket, request: ExecutionRequest, nonce: str, seq: int,
               handle: runner.RunHandle, done: threading.Event, terminal_sent: threading.Event,
               terminal_lock: threading.Lock) -> None:
        while not done.wait(0.25):
            try:
                readable, _, _ = select.select([conn], [], [], 0)
                if not readable:
                    continue
                frame = ipc.recv_frame(conn)
                ipc.validate_bound(frame.meta, request.binding, nonce, seq)
                if frame.kind != ipc.CANCEL or frame.payload:
                    raise ipc.ProtocolError("control")
                handle.kill()
                # Return a fixed authenticated snapshot before bounded cleanup.  This preserves
                # push-launched audit truth even when process/pipe teardown takes longer than the
                # client's cancellation grace; the killed process groups cannot do more work.
                with terminal_lock:
                    if not terminal_sent.is_set():
                        try:
                            self._send_result(conn, request, nonce, {}, handle.snapshot_info(),
                                              runner.RunFailure("internal_error", {}))
                        finally:
                            terminal_sent.set()
                return
            except (EOFError, OSError, ipc.ProtocolError):
                handle.kill()
                return

    def _execute(self, request: ExecutionRequest, value: ipc.OneShotValue, handle: runner.RunHandle):
        if self.executor is not None:
            return self.executor(request, value, handle)
        run = runner.Run(request.template, request.params, state_dir=self.state_dir, bins=self.bins,
                         clock=_Clock(), handle=handle, run_id=request.binding.run_id,
                         lease_error=lambda: "internal_error" if handle.killed.is_set() else None,
                         remaining=lambda: request.remaining_s, value_source=value)
        result = run.run()
        return result, run.info()

    def _send_result(self, conn: socket.socket, request: ExecutionRequest, nonce: str, result: dict,
                     info: dict, failure: Optional[runner.RunFailure]) -> None:
        result = dict(result or {})
        if failure is not None and not result:
            result = {"refs": {}}
        bundle = result.pop("bundle", b"")
        if not isinstance(bundle, (bytes, bytearray)) or len(bundle) > request.template.max_bundle_bytes:
            raise ipc.ProtocolError("result bundle")
        refs = result.get("refs", {})
        if set(result) != {"refs"} or not isinstance(refs, dict):
            raise ipc.ProtocolError("result")
        meta = ipc.bound(request.binding, nonce, 1, failure=None if failure is None else failure.code,
                         info=dict(info or {}), extra={} if failure is None else dict(failure.extra),
                         result=result, bundle_len=len(bundle))
        ipc.send_frame(conn, ipc.RESULT_BEGIN, meta)
        seq = 2
        for off in range(0, len(bundle), ipc.MAX_PAYLOAD):
            ipc.send_frame(conn, ipc.RESULT_CHUNK, ipc.bound(request.binding, nonce, seq),
                           bundle[off:off + ipc.MAX_PAYLOAD])
            seq += 1
        ipc.send_frame(conn, ipc.RESULT_END,
                       ipc.bound(request.binding, nonce, seq, bundle_bytes=len(bundle),
                                 digest=ipc.result_digest(meta, bytes(bundle))))

    def _serve_connection(self, conn: socket.socket) -> None:
        handle = runner.RunHandle()
        done = threading.Event()
        terminal_sent = threading.Event()
        terminal_lock = threading.Lock()
        watcher = None
        with self._lock:
            self._connections.add(conn)
        try:
            # Load-bearing order: authenticate peer before reading even a frame header.
            if ipc.peer_uid(conn) != self.proxy_uid:
                return
            nonce = secrets.token_hex(16)
            ipc.send_frame(conn, ipc.CHALLENGE, {"nonce": nonce})
            request, value, control_seq = self._receive_request(conn, nonce)
            with self._lock:
                self._handles.add(handle)
                self.live_children += 1
            ipc.send_frame(conn, ipc.READY, ipc.bound(request.binding, nonce, 0))
            watcher = threading.Thread(target=self._watch,
                                       args=(conn, request, nonce, control_seq, handle, done,
                                             terminal_sent, terminal_lock), daemon=True)
            watcher.start()
            deadline_hit = threading.Event()

            def expire():
                deadline_hit.set()
                handle.kill()

            budget = min(float(request.template.timeout_s), request.remaining_s)
            deadline = threading.Timer(budget, expire)
            deadline.daemon = True
            deadline.start()
            result, info, failure = {}, {}, None
            try:
                result, info = self._execute(request, value, handle)
                if not value.taken:
                    raise ipc.ProtocolError("value not taken")
            except runner.RunFailure as exc:
                if deadline_hit.is_set() and request.template.timeout_s <= request.remaining_s:
                    failure = runner.RunFailure("run_timeout", exc.info)
                else:
                    failure = exc
                info = failure.info
            except runner.cp.ValueReflected as exc:
                # Fixed metadata only.  The proxy remains the sole authority that revokes,
                # quarantines, audits and notifies on this signal.
                failure = runner.RunFailure("value_reflected", {}, side=exc.side)
            except ipc.ProtocolError:
                failure = runner.RunFailure("internal_error", {})
            except Exception:
                # Never let executor exception text reach stderr, the wire, audit or a caller.
                failure = runner.RunFailure("internal_error", {})
            finally:
                deadline.cancel()
            if handle.killed.is_set() and failure is None:
                failure = runner.RunFailure("internal_error", info)
            with terminal_lock:
                if not terminal_sent.is_set():
                    self._send_result(conn, request, nonce, result, info, failure)
                    terminal_sent.set()
        except ipc.BindingRefused:
            self._error(conn, "binding")
        except (EOFError, OSError, ipc.ProtocolError, ValueError, TypeError):
            handle.kill()
            self._error(conn)
        finally:
            done.set()
            handle.kill_groups()
            if watcher is not None:
                watcher.join(0.5)
            with self._lock:
                self._connections.discard(conn)
                if handle in self._handles:
                    self._handles.discard(handle)
                    self.live_children = max(0, self.live_children - 1)
                self.completed_connections += 1
                self._threads.discard(threading.current_thread())
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
            self._slots.release()

    def close(self) -> None:
        self._stop.set()
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        with self._lock:
            connections, handles, threads = list(self._connections), list(self._handles), list(self._threads)
        for handle in handles:
            handle.kill()
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._accept_thread is not None and self._accept_thread is not threading.current_thread():
            self._accept_thread.join(1)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(1)


def _activated_listener() -> socket.socket:
    """Take exactly one systemd listener; production has no direct-bind fallback."""
    try:
        listen_pid = int(os.environ.get("LISTEN_PID", "-1"))
        listen_fds = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError as exc:
        raise RuntimeError("invalid socket activation environment") from exc
    names = os.environ.get("LISTEN_FDNAMES", "")
    if listen_pid != os.getpid() or listen_fds != 1 or names != "credential-template-runner":
        raise RuntimeError("exactly one named systemd listener is required")
    listener = socket.socket(fileno=3)
    for key in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(key, None)
    return listener


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    peer = parser.add_mutually_exclusive_group(required=True)
    peer.add_argument("--proxy-uid", type=int)
    peer.add_argument("--proxy-user")
    args = parser.parse_args(argv)
    proxy_uid = args.proxy_uid if args.proxy_uid is not None else pwd.getpwnam(args.proxy_user).pw_uid
    try:
        listener = _activated_listener()
    except RuntimeError as exc:
        parser.error(str(exc))
    service = RunnerService(listener, args.state_dir, proxy_uid=proxy_uid)
    service.start()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        while not stop.wait(1):
            pass
    finally:
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
