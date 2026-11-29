#!/usr/bin/env python3
"""Bounded AF_UNIX protocol for ORG-107 credential-template runs (T-6516).

The proxy is the sole authority.  This module only transports one already-authorised
execution to the unprivileged runner and returns one bound result.  Every frame after
the runner's challenge carries the complete run binding; bundles are streamed in
bounded chunks and the credential appears in exactly one VALUE frame.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

try:
    from tools import credential_templates as ct
except ImportError:  # pragma: no cover - staged /opt sibling layout
    import credential_templates as ct


PROTOCOL_VERSION = 1
MAGIC = b"CTIP"
FRAME_HEADER = struct.Struct("!4sBBHII")
MAX_META = 64 * 1024
MAX_PAYLOAD = 64 * 1024
MAX_VALUE = 32 * 1024
FRAME_IDLE_S = 5.0
CONNECT_S = 5.0
CANCEL_GRACE_S = 2.0

CHALLENGE = 1
BEGIN = 2
BUNDLE_CHUNK = 3
VALUE = 4
END = 5
READY = 6
CANCEL = 7
RESULT_BEGIN = 8
RESULT_CHUNK = 9
RESULT_END = 10
ERROR = 11

_KNOWN_TYPES = frozenset({CHALLENGE, BEGIN, BUNDLE_CHUNK, VALUE, END, READY, CANCEL,
                          RESULT_BEGIN, RESULT_CHUNK, RESULT_END, ERROR})
_RUN_RE = re.compile(r"x_[0-9a-f]{24}")
_GRANT_RE = re.compile(r"g_[0-9a-f]{24}")
_SEAT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # == credential_proxy._SEAT_RE: accept every policy-valid seat
_NONCE_RE = re.compile(r"[0-9a-f]{32}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_FAILURES = frozenset({"lease_expired", "lease_revoked", "run_timeout", "run_failed", "output_too_large",
                       "bundle_invalid", "bundle_prereq_missing", "non_fast_forward", "ref_denied",
                       "internal_error", "value_reflected", "runner_unavailable"})
_FAILURE_REASONS = frozenset({"host_key_mismatch", "auth_refused", "remote_rejected",
                              "connection_failed", "other"})


class ProtocolError(Exception):
    """Malformed, out-of-order, replayed or unbound protocol input."""


class ProtocolTimeout(ProtocolError):
    """A bounded protocol read did not complete before its idle timeout."""


class PeerRefused(ProtocolError):
    """SO_PEERCRED did not name the configured peer UID."""


class BindingRefused(ProtocolError):
    """A post-challenge frame did not carry the exact connection binding."""


class RemoteFailure(Exception):
    """The runner returned one fixed failure code and bounded runner metadata."""

    def __init__(self, code: str, info: Optional[dict] = None, extra: Optional[dict] = None):
        super().__init__(code)
        self.code, self.info, self.extra = code, dict(info or {}), dict(extra or {})


@dataclass(frozen=True)
class Binding:
    run_id: str
    seat: str
    caller_uid: int
    grant_id: str
    template_id: str
    kind: str

    def __post_init__(self):
        if not _RUN_RE.fullmatch(self.run_id):
            raise ValueError("run_id")
        if not _SEAT_RE.fullmatch(self.seat):
            raise ValueError("seat")
        if not isinstance(self.caller_uid, int) or isinstance(self.caller_uid, bool) or self.caller_uid < 0:
            raise ValueError("caller_uid")
        if not _GRANT_RE.fullmatch(self.grant_id):
            raise ValueError("grant_id")
        if not ct.is_template_ref(self.template_id):
            raise ValueError("template_id")
        if self.kind not in ct.KINDS:
            raise ValueError("kind")

    def as_dict(self) -> dict:
        return {"run_id": self.run_id, "seat": self.seat, "caller_uid": self.caller_uid,
                "grant_id": self.grant_id, "template_id": self.template_id, "kind": self.kind}


@dataclass(frozen=True)
class Frame:
    kind: int
    meta: dict
    payload: bytes


@dataclass(frozen=True)
class RemoteReply:
    result: dict
    info: dict
    failure: Optional[str] = None

    def public(self) -> dict:
        out = dict(self.result)
        if isinstance(out.get("bundle"), (bytes, bytearray)):
            out["bundle_bytes"] = len(out.pop("bundle"))
        return out


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                          allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError("metadata") from exc


def _bad_constant(_value):
    raise ValueError("constant")


def _read_exact(conn: socket.socket, size: int, deadline: float) -> bytes:
    out = bytearray()
    old = conn.gettimeout()
    conn.settimeout(FRAME_IDLE_S)
    try:
        while len(out) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProtocolTimeout("partial frame")
            conn.settimeout(remaining)
            try:
                chunk = conn.recv(size - len(out))
            except socket.timeout as exc:
                raise ProtocolTimeout("partial frame") from exc
            if not chunk:
                raise EOFError("frame eof")
            out.extend(chunk)
        return bytes(out)
    finally:
        conn.settimeout(old)


def send_frame(conn: socket.socket, kind: int, meta: dict, payload: bytes = b"") -> None:
    if not isinstance(kind, int) or isinstance(kind, bool) or not 0 <= kind <= 255:
        raise ProtocolError("frame type")
    if not isinstance(meta, dict):
        raise ProtocolError("metadata")
    raw_meta = _canonical(meta)
    raw_payload = bytes(payload)
    if len(raw_meta) > MAX_META or len(raw_payload) > MAX_PAYLOAD:
        raise ProtocolError("frame too large")
    conn.sendall(FRAME_HEADER.pack(MAGIC, PROTOCOL_VERSION, kind, 0, len(raw_meta), len(raw_payload))
                 + raw_meta + raw_payload)


def recv_frame(conn: socket.socket) -> Frame:
    deadline = time.monotonic() + FRAME_IDLE_S
    raw = _read_exact(conn, FRAME_HEADER.size, deadline)
    magic, version, kind, flags, meta_len, payload_len = FRAME_HEADER.unpack(raw)
    if magic != MAGIC or version != PROTOCOL_VERSION or flags != 0:
        raise ProtocolError("frame header")
    if meta_len > MAX_META or payload_len > MAX_PAYLOAD:
        raise ProtocolError("frame too large")
    try:
        meta = json.loads(_read_exact(conn, meta_len, deadline).decode("ascii"), parse_constant=_bad_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ProtocolError("metadata") from exc
    if not isinstance(meta, dict):
        raise ProtocolError("metadata")
    return Frame(kind, meta, _read_exact(conn, payload_len, deadline))


def peer_uid(conn: socket.socket) -> int:
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    _pid, uid, _gid = struct.unpack("iII", raw)
    return int(uid)


def bound(binding: Binding, nonce: str, seq: int, **extra) -> dict:
    out = {"nonce": nonce, "binding": binding.as_dict(), "seq": seq}
    out.update(extra)
    return out


def validate_bound(meta: dict, binding: Binding, nonce: str, seq: int) -> None:
    if (not isinstance(meta, dict) or meta.get("nonce") != nonce or meta.get("binding") != binding.as_dict()
            or meta.get("seq") != seq):
        raise BindingRefused("binding")


def request_digest(begin: dict, bundle: bytes, value: bytes) -> str:
    h = hashlib.sha256()
    h.update(_canonical(begin))
    h.update(bundle)
    h.update(value)
    return h.hexdigest()


def result_digest(begin: dict, bundle: bytes) -> str:
    h = hashlib.sha256()
    h.update(_canonical(begin))
    h.update(bundle)
    return h.hexdigest()


def _validate_terminal(failure, info, extra, result) -> None:
    if failure is not None and failure not in _FAILURES:
        raise ProtocolError("failure")
    if not isinstance(info, dict) or set(info) - {
            "git_exit", "bytes_in", "bytes_out", "redactions", "duration_ms", "pushed", "pushed_confirmed"}:
        raise ProtocolError("info")
    for key in ("git_exit", "bytes_in", "bytes_out", "redactions", "duration_ms"):
        value = info.get(key)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            raise ProtocolError("info")
    if "pushed" in info:
        pushed = info["pushed"]
        if (not isinstance(pushed, dict) or set(pushed) != {"old", "new"}
                or (pushed["old"] is not None and
                    (not isinstance(pushed["old"], str) or not _SHA_RE.fullmatch(pushed["old"])))
                or not isinstance(pushed["new"], str) or not _SHA_RE.fullmatch(pushed["new"])
                or not isinstance(info.get("pushed_confirmed"), bool)):
            raise ProtocolError("info")
    elif "pushed_confirmed" in info:
        raise ProtocolError("info")
    if not isinstance(extra, dict):
        raise ProtocolError("extra")
    if failure == "value_reflected":
        if set(extra) != {"side"} or extra.get("side") not in ("request", "response"):
            raise ProtocolError("extra")
    elif extra:
        if set(extra) != {"stderr_tail"} or extra.get("stderr_tail") not in _FAILURE_REASONS:
            raise ProtocolError("extra")
    if not isinstance(result, dict) or set(result) != {"refs"} or not isinstance(result["refs"], dict):
        raise ProtocolError("result")
    for ref, sha in result["refs"].items():
        if (not isinstance(ref, str) or not 1 <= len(ref) <= 512 or not isinstance(sha, str)
                or not _SHA_RE.fullmatch(sha)):
            raise ProtocolError("result")


def template_to_wire(template: ct.Template) -> dict:
    return {"ref": template.ref, "kind": template.kind, "allowed_refs": list(template.allowed_refs),
            "timeout_s": template.timeout_s, "max_bundle_bytes": template.max_bundle_bytes,
            "allow_create": template.allow_create,
            "remote": {"id": template.remote.id, "host": template.remote.host,
                       "port": template.remote.port, "user": template.remote.user,
                       "path": template.remote.path, "host_keys": list(template.remote.host_keys)}}


def template_from_wire(raw: Any) -> ct.Template:
    keys = {"ref", "kind", "allowed_refs", "timeout_s", "max_bundle_bytes", "allow_create", "remote"}
    if not isinstance(raw, dict) or set(raw) != keys:
        raise ProtocolError("template")
    ref, kind = raw.get("ref"), raw.get("kind")
    if not ct.is_template_ref(ref) or kind not in ct.KINDS:
        raise ProtocolError("template")
    try:
        remote = ct._remote(raw["remote"].get("id"), {k: v for k, v in raw["remote"].items() if k != "id"})
    except Exception as exc:
        raise ProtocolError("template") from exc
    refs = raw.get("allowed_refs")
    timeout = raw.get("timeout_s")
    maximum = raw.get("max_bundle_bytes")
    create = raw.get("allow_create")
    if (not isinstance(refs, list) or not 1 <= len(refs) <= ct.MAX_ALLOWED_REFS
            or not all(ct._valid_pattern(p) for p in refs)):
        raise ProtocolError("template")
    if (not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= ct.MAX_TIMEOUT_S
            or not isinstance(maximum, int) or isinstance(maximum, bool)
            or not 1 <= maximum <= ct.MAX_BUNDLE_BYTES or not isinstance(create, bool)
            or (create and kind != ct.KIND_PUSH)):
        raise ProtocolError("template")
    return ct.Template(ref, kind, "ipc", remote, tuple(refs), frozenset(), {}, 1, timeout, maximum, create,
                       False, None)


def params_to_wire(template: ct.Template, params: dict) -> tuple[dict, bytes]:
    if template.kind != ct.KIND_PUSH:
        return dict(params), b""
    bundle = params.get("bundle")
    if not isinstance(bundle, (bytes, bytearray)):
        raise ProtocolError("bundle")
    small = {k: v for k, v in params.items() if k != "bundle"}
    return small, bytes(bundle)


def params_from_wire(template: ct.Template, raw: Any, bundle: bytes) -> dict:
    if not isinstance(raw, dict):
        raise ProtocolError("params")
    if template.kind != ct.KIND_PUSH:
        if bundle:
            raise ProtocolError("bundle")
        try:
            return ct.parse_params(template, raw)
        except (ct.ParamError, ct.RefDenied) as exc:
            raise ProtocolError("params") from exc
    if set(raw) - {"branch", "new", "old"} or not isinstance(bundle, bytes) or not bundle:
        raise ProtocolError("params")
    branch, new, old = raw.get("branch"), raw.get("new"), raw.get("old")
    if (not ct.valid_branch(branch) or not isinstance(new, str) or not ct._SHA_RE.fullmatch(new)
            or new == "0" * 40 or ("old" in raw and (not isinstance(old, str) or not ct._SHA_RE.fullmatch(old)))
            or not template.ref_allowed(branch) or len(bundle) > template.max_bundle_bytes):
        raise ProtocolError("params")
    out = {"branch": branch, "new": new, "bundle": bundle}
    if "old" in raw:
        out["old"] = old
    return out


class OneShotValue:
    """Runner-side credential holder.  The backing buffer is zeroed on its only take."""

    def __init__(self, raw: bytes):
        if not raw or len(raw) > MAX_VALUE:
            raise ProtocolError("value")
        self._raw = bytearray(raw)
        self._taken = False
        self._lock = threading.Lock()

    def take(self) -> str:
        with self._lock:
            if self._taken:
                raise ProtocolError("value already taken")
            self._taken = True
            raw = bytes(self._raw)
            self._raw[:] = b"\0" * len(self._raw)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError("value") from exc

    @property
    def taken(self) -> bool:
        return self._taken


class RemoteRunHandle:
    """Grant.inflight member: CANCEL keeps one bounded, authenticated terminal-result lane."""

    def __init__(self, owner: "RunnerClient"):
        self._owner = owner
        self._killed = threading.Event()

    @property
    def killed(self):
        return self._killed

    def kill(self) -> None:
        if not self._killed.is_set():
            self._killed.set()
            self._owner._cancel()

    def kill_groups(self) -> None:
        """Grant.inflight compatibility: cancellation is the remote process-group kill."""
        self.kill()


class RunnerClient:
    def __init__(self, conn: socket.socket, binding: Binding, nonce: str, observed_peer_uid: int):
        self._conn, self.binding, self.nonce = conn, binding, nonce
        self.peer_uid = int(observed_peer_uid)
        self._send_lock = threading.Lock()
        self._next_send = 0
        self._closed = False
        self._cancel_timer: Optional[threading.Timer] = None
        self.handle = RemoteRunHandle(self)

    @classmethod
    def connect(cls, path, expected_peer_uid: int, binding: Binding) -> "RunnerClient":
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(CONNECT_S)
        try:
            conn.connect(str(path))
            observed_peer_uid = peer_uid(conn)
            if observed_peer_uid != int(expected_peer_uid):
                raise PeerRefused("runner socket peer uid")
            challenge = recv_frame(conn)
            nonce = challenge.meta.get("nonce") if challenge.kind == CHALLENGE else None
            if challenge.payload or not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
                raise ProtocolError("challenge")
            conn.settimeout(None)
            return cls(conn, binding, nonce, observed_peer_uid)
        except Exception:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
            raise

    @property
    def closed(self) -> bool:
        return self._closed

    def _send(self, kind: int, meta: dict, payload: bytes = b"") -> None:
        with self._send_lock:
            if self._closed or self.handle.killed.is_set():
                raise ProtocolError("cancelled" if self.handle.killed.is_set() else "closed")
            send_frame(self._conn, kind, meta, payload)

    def _next(self, kind: int, **extra) -> dict:
        meta = bound(self.binding, self.nonce, self._next_send, **extra)
        self._next_send += 1
        return meta

    def _wait_frame(self, timeout: float = FRAME_IDLE_S) -> Frame:
        try:
            ready, _, _ = select.select([self._conn], [], [], timeout)
        except (OSError, ValueError) as exc:
            raise ProtocolError("runner unavailable") from exc
        if not ready:
            raise ProtocolTimeout("runner idle")
        return recv_frame(self._conn)

    def execute(self, template: ct.Template, params: dict, value: str, remaining_s: float = 600.0) -> RemoteReply:
        """Run once; every terminal path (including malformed peer input) closes the channel."""
        try:
            return self._execute(template, params, value, remaining_s)
        finally:
            self.close()

    def _execute(self, template: ct.Template, params: dict, value: str,
                 remaining_s: float = 600.0) -> RemoteReply:
        if not isinstance(value, str):
            raise ProtocolError("value")
        raw_value = value.encode("utf-8")
        if not raw_value or len(raw_value) > MAX_VALUE:
            raise ProtocolError("value")
        small, bundle = params_to_wire(template, params)
        if len(bundle) > template.max_bundle_bytes:
            raise ProtocolError("bundle")
        remaining_ms = max(1, min(int(float(remaining_s) * 1000), ct.MAX_TIMEOUT_S * 1000))
        begin = self._next(BEGIN, template=template_to_wire(template), params=small, bundle_len=len(bundle),
                           value_len=len(raw_value), remaining_ms=remaining_ms)
        self._send(BEGIN, begin)
        for off in range(0, len(bundle), MAX_PAYLOAD):
            self._send(BUNDLE_CHUNK, self._next(BUNDLE_CHUNK), bundle[off:off + MAX_PAYLOAD])
        self._send(VALUE, self._next(VALUE), raw_value)
        self._send(END, self._next(END, digest=request_digest(begin, bundle, raw_value),
                                   bundle_bytes=len(bundle), value_bytes=len(raw_value)))
        ready = self._wait_frame()
        if ready.kind == ERROR:
            self.close()
            raise ProtocolError(ready.meta.get("code", "runner protocol"))
        validate_bound(ready.meta, self.binding, self.nonce, 0)
        if ready.kind != READY or ready.payload:
            self.close()
            raise ProtocolError("ready")
        first = self._wait_frame(max(FRAME_IDLE_S, remaining_ms / 1000 + 1))
        if first.kind == ERROR:
            self.close()
            raise ProtocolError(first.meta.get("code", "runner protocol"))
        validate_bound(first.meta, self.binding, self.nonce, 1)
        if first.kind != RESULT_BEGIN or first.payload:
            self.close()
            raise ProtocolError("result")
        failure, info, extra, result = (first.meta.get("failure"), first.meta.get("info"),
                                        first.meta.get("extra"), first.meta.get("result"))
        bundle_len = first.meta.get("bundle_len")
        if not isinstance(bundle_len, int) or isinstance(bundle_len, bool) \
                or not 0 <= bundle_len <= template.max_bundle_bytes:
            self.close()
            raise ProtocolError("result")
        _validate_terminal(failure, info, extra, result)
        seq, chunks = 2, bytearray()
        while len(chunks) < bundle_len:
            frame = self._wait_frame()
            validate_bound(frame.meta, self.binding, self.nonce, seq)
            if frame.kind != RESULT_CHUNK or not frame.payload or len(chunks) + len(frame.payload) > bundle_len:
                self.close()
                raise ProtocolError("result chunk")
            chunks.extend(frame.payload)
            seq += 1
        end = self._wait_frame()
        validate_bound(end.meta, self.binding, self.nonce, seq)
        if (end.kind != RESULT_END or end.payload or end.meta.get("bundle_bytes") != bundle_len
                or end.meta.get("digest") != result_digest(first.meta, bytes(chunks))):
            self.close()
            raise ProtocolError("result end")
        if chunks:
            result = dict(result)
            result["bundle"] = bytes(chunks)
        if failure is not None:
            raise RemoteFailure(failure, info, extra)
        return RemoteReply(result, info)

    def _cancel(self) -> None:
        with self._send_lock:
            if self._closed:
                return
            try:
                send_frame(self._conn, CANCEL, self._next(CANCEL))
            except (OSError, ProtocolError):
                self._close_locked()
                return
            # Keep only a short terminal-result lane open.  The runner can now return fixed
            # cleanup/audit metadata (notably an unconfirmed launched push); a wedged runner
            # loses the channel when this deadline fires.
            if self._cancel_timer is None:
                self._cancel_timer = threading.Timer(CANCEL_GRACE_S, self.close)
                self._cancel_timer.daemon = True
                self._cancel_timer.start()

    def _close_locked(self) -> None:
        if self._closed:
            return
        self._closed = True
        timer, self._cancel_timer = self._cancel_timer, None
        if timer is not None:
            timer.cancel()
        try:
            self._conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._conn.close()

    def close(self) -> None:
        with self._send_lock:
            self._close_locked()
