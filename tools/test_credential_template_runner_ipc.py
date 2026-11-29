#!/usr/bin/env python3
"""Adversarial contract for the T-6516 cross-UID credential-template runner.

The tests deliberately import the new production modules inside each test.  That
keeps the tests-first RED stage as ten independently reported failures instead
of one collection error while the modules do not yet exist.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pwd
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock


if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_templates_testkit as tk  # noqa: E402
from tools import credential_proxy as cp  # noqa: E402


TOOLS = Path(__file__).resolve().parent
UNIT = TOOLS / "systemd" / "pantheon-credential-template-runner.service"
SOCKET_UNIT = TOOLS / "systemd" / "pantheon-credential-template-runner.socket"
VALUE = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "t6516-sentinel-" * 8 + "\n-----END OPENSSH PRIVATE KEY-----\n"
TEST_TEMPLATE = "tmpl:pantheon-config/ls"


def _mods():
    from tools import credential_template_ipc as ipc
    from tools import credential_template_runner_service as service
    return ipc, service


def _wait(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _binding(ipc, suffix="0", **changes):
    values = dict(run_id="x_" + suffix * 24, seat="alpha", caller_uid=os.getuid(),
                  grant_id="g_" + suffix * 24, template_id=TEST_TEMPLATE, kind="git-ssh-ls-remote")
    values.update(changes)
    return ipc.Binding(**values)


def _template():
    """A real loader-produced immutable Template, never a production test seam."""
    from tools import credential_templates as ct
    creds = cp.load_credentials(TOOLS / "credential_proxy.credentials.example.json")
    return ct.load_templates(TOOLS / "credential_proxy.templates.example.json", creds).get(
        "tmpl:pantheon-config/ls")


def _fake_remote():
    """TemplateRig-compatible remote using the shipped, loader-validated example key."""
    doc = json.loads((TOOLS / "credential_proxy.templates.example.json").read_text())
    remote = next(iter(doc["remotes"].values()))
    return SimpleNamespace(
        key=SimpleNamespace(text=VALUE), host=remote["host"], port=remote.get("port", 22),
        user=remote["user"], host_key_lines=list(remote["host_keys"]),
        other_host_key_lines=list(remote["host_keys"]), proc=None,
        known_hosts_line=lambda lines=None: "".join(
            f"{remote['host']} {key}\n" for key in (lines or remote["host_keys"])),
    )


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _wire_template(template):
    return {
        "ref": template.ref, "kind": template.kind, "allowed_refs": list(template.allowed_refs),
        "timeout_s": template.timeout_s, "max_bundle_bytes": template.max_bundle_bytes,
        "allow_create": template.allow_create,
        "remote": {"id": template.remote.id, "host": template.remote.host, "port": template.remote.port,
                   "user": template.remote.user, "path": template.remote.path,
                   "host_keys": list(template.remote.host_keys)},
    }


def _request_digest(begin, bundle, value):
    h = hashlib.sha256()
    h.update(_canonical(begin))
    h.update(bundle)
    h.update(value)
    return h.hexdigest()


def _bound(binding, nonce, seq, **extra):
    out = {"nonce": nonce, "binding": binding.as_dict(), "seq": seq}
    out.update(extra)
    return out


def _raw_exchange(ipc, path, expected_uid, binding, value, *, mutation=None, field=None):
    """Adversarial wire driver.  Malformed-frame construction stays test-local."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2)
    sock.connect(str(path))
    try:
        peer = ipc.peer_uid(sock)
        if peer != expected_uid:
            raise ipc.PeerRefused("runner")
        challenge = ipc.recv_frame(sock)
        if challenge.kind != ipc.CHALLENGE:
            raise ipc.ProtocolError("challenge")
        nonce = challenge.meta["nonce"]
        begin = _bound(binding, nonce, 0, template=_wire_template(_template()), params={}, bundle_len=0,
                       value_len=len(value.encode()), remaining_ms=30_000)
        if mutation == "wrong-binding":
            if field == "nonce":
                begin["nonce"] = "0" * len(nonce)
            elif field == "run_id":
                begin["binding"][field] = "x_" + "f" * 24
            elif field == "grant_id":
                begin["binding"][field] = "g_" + "f" * 24
            else:
                begin["binding"][field] = ((begin["binding"][field] + "x")
                                             if isinstance(begin["binding"][field], str)
                                             else begin["binding"][field] + 1)
        end = _bound(binding, nonce, 2, digest=_request_digest(begin, b"", value.encode()),
                     bundle_bytes=0, value_bytes=len(value.encode()))
        value_meta = _bound(binding, nonce, 1)
        if mutation == "end-first":
            ipc.send_frame(sock, ipc.END, end)
        elif mutation == "unknown-type":
            ipc.send_frame(sock, 255, begin)
        elif mutation in ("oversize-meta", "oversize-payload", "truncated", "partial"):
            meta_len = ipc.MAX_META + 1 if mutation == "oversize-meta" else 0
            payload_len = ipc.MAX_PAYLOAD + 1 if mutation == "oversize-payload" else 0
            raw = ipc.FRAME_HEADER.pack(ipc.MAGIC, ipc.PROTOCOL_VERSION, ipc.BEGIN, 0, meta_len, payload_len)
            if mutation == "truncated":
                raw = raw[:-1]
            elif mutation == "partial":
                raw = raw[:3]
            sock.sendall(raw)
            if mutation == "partial":
                time.sleep(ipc.FRAME_IDLE_S + 0.1)
        else:
            ipc.send_frame(sock, ipc.BEGIN, begin)
            ipc.send_frame(sock, ipc.VALUE, value_meta, value.encode())
            if mutation == "duplicate-value":
                ipc.send_frame(sock, ipc.VALUE, _bound(binding, nonce, 2), value.encode())
                end["seq"] = 3
            if mutation == "length-mismatch":
                end["value_bytes"] += 1
            ipc.send_frame(sock, ipc.END, end)
            if mutation == "extra-value":
                ipc.send_frame(sock, ipc.VALUE, _bound(binding, nonce, end["seq"] + 1), value.encode())
        frame = ipc.recv_frame(sock)
        if frame.kind == ipc.ERROR:
            if frame.meta.get("code") == "binding":
                raise ipc.BindingRefused("binding")
            raise ipc.ProtocolError(frame.meta.get("code", "protocol"))
        if mutation is not None:
            raise AssertionError(f"malformed exchange was accepted: {mutation}")
        return frame
    except (EOFError, OSError) as exc:
        if mutation == "wrong-binding":
            raise ipc.BindingRefused("binding") from exc
        raise ipc.ProtocolError("closed") from exc
    finally:
        sock.close()


def _malicious_result(ipc, binding, template, value, *, unknown_failure=False):
    """A fake authenticated runner that substitutes the terminal result binding."""
    root = Path(tempfile.mkdtemp(prefix="t6516-result-", dir="/tmp"))
    path = root / "runner.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)
    errors = []

    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                nonce = "f" * 32
                ipc.send_frame(conn, ipc.CHALLENGE, {"nonce": nonce})
                while True:
                    frame = ipc.recv_frame(conn)
                    if frame.kind == ipc.END:
                        break
                ipc.send_frame(conn, ipc.READY, _bound(binding, nonce, 0))
                wire_binding = binding.as_dict() if unknown_failure else _binding(ipc, "d").as_dict()
                ipc.send_frame(conn, ipc.RESULT_BEGIN,
                               {"nonce": nonce, "binding": wire_binding, "seq": 1,
                                "failure": "attacker-defined" if unknown_failure else None,
                                "result": {"refs": {}}, "info": {}, "extra": {}, "bundle_len": 0})
        except Exception as exc:  # test-owned fake
            errors.append(exc)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    try:
        client = ipc.RunnerClient.connect(path, os.getuid(), binding)
        expected = ipc.ProtocolError if unknown_failure else ipc.BindingRefused
        with unittest.TestCase().assertRaises(expected):
            client.execute(template, {}, value, remaining_s=30)
    finally:
        listener.close()
        th.join(2)
        shutil.rmtree(root, True)
    if errors:
        raise errors[0]


def _executor(result=None, entered=None, release=None, facts=None, spawn_child=False, kill_info=None,
              kill_delay=0.0):
    """A runner-side executor with the same value/handle contract as the real runner."""
    def run(request, value_source, handle):
        value = value_source.take()
        if kill_info is not None:
            handle.set_info_supplier(lambda: kill_info)
        child = None
        if facts is not None:
            facts.update(value=value, argv=list(sys.argv), env=dict(os.environ))
        if spawn_child:
            child_env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
            child_argv = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
            child = subprocess.Popen(
                child_argv, env=child_env, cwd=str(TOOLS),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, start_new_session=True)
            handle.track(child.pid)
            if facts is not None:
                facts.update(child_pid=child.pid, child_argv=child_argv, child_env=child_env)
        if entered is not None:
            entered.set()
        try:
            while release is not None and not release.is_set() and not handle.killed.wait(0.02):
                pass
            if handle.killed.is_set():
                if kill_delay:
                    time.sleep(kill_delay)
                raise request.run_failure("internal_error", kill_info or {})
            return (result or {"refs": {"refs/heads/main": "a" * 40}},
                    {"git_exit": 0, "bytes_in": 0, "bytes_out": 0, "redactions": 0, "duration_ms": 1})
        finally:
            if child is not None:
                handle.kill_groups()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=2)
    return run


class CredentialTemplateRunnerIPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t6516-ipc-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def service(self, ipc, service, *, expected_proxy_uid=None, executor=None, suffix=""):
        path = self.tmp / f"control{suffix}" / "runner.sock"
        state = self.tmp / f"runner-state{suffix}"
        state.mkdir(mode=0o700)
        activator = tk.activated_listener(path)

        def close_activator():
            activator.close()
            path.parent.chmod(0o700)
            with contextlib.suppress(FileNotFoundError):
                path.unlink()

        self.addCleanup(close_activator)
        srv = service.RunnerService(tk.listener_copy(activator), state,
                                    proxy_uid=(os.getuid() if expected_proxy_uid is None
                                               else expected_proxy_uid),
                                    executor=executor or _executor())
        srv._test_activator = activator
        srv.start()
        self.addCleanup(srv.close)
        self.assertTrue(_wait(path.exists), path)
        return srv, path, state

    def client(self, ipc, path, binding=None, *, expected_uid=None):
        return ipc.RunnerClient.connect(path, os.getuid() if expected_uid is None else expected_uid,
                                        binding or _binding(ipc))

    def test_production_service_requires_a_systemd_activated_listener(self):
        ipc, service = _mods()
        self.assertTrue(SOCKET_UNIT.is_file(), "the root-owned socket unit is absent")
        service_text, socket_text = UNIT.read_text(), SOCKET_UNIT.read_text()
        self.assertNotIn("--socket", service_text)
        self.assertIn("ListenStream=/run/pantheon-credential-template-control/runner.sock", socket_text)
        self.assertIn("SocketUser=root", socket_text)
        self.assertIn("SocketGroup=pantheon-cred-runner", socket_text)
        self.assertIn("SocketMode=0660", socket_text)
        self.assertIn("DirectoryMode=0755", socket_text)
        self.assertIn("FileDescriptorName=credential-template-runner", socket_text)
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                service.main(["--state-dir", str(self.tmp / "state"), "--proxy-uid", str(os.getuid())])

    def test_same_runner_uid_cannot_rebind_the_control_path_or_receive_a_later_value(self):
        ipc, service = _mods()
        srv, path, _ = self.service(ipc, service, suffix="-rebind")
        # The socket activator keeps the protected endpoint alive while the service is down.
        srv.close()
        captured = []
        fake = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(fake.close)
        try:
            path.unlink()
        except PermissionError:
            fake_path = self.tmp / "attacker-owned.sock"
        else:
            fake_path = path
        fake.bind(str(fake_path))
        fake.listen(1)
        fake.settimeout(1)
        replacement = service.RunnerService(
            tk.listener_copy(srv._test_activator), srv.state_dir,
            proxy_uid=os.getuid(), executor=_executor())
        replacement.start()
        self.addCleanup(replacement.close)

        def attacker():
            try:
                conn, _ = fake.accept()
            except socket.timeout:
                return
            with conn:
                ipc.send_frame(conn, ipc.CHALLENGE, {"nonce": "f" * 32})
                while True:
                    frame = ipc.recv_frame(conn)
                    if frame.kind == ipc.VALUE:
                        captured.append(frame.payload)
                    if frame.kind == ipc.END:
                        return

        thread = threading.Thread(target=attacker, daemon=True)
        thread.start()
        try:
            reply = self.client(ipc, path, _binding(ipc, "f")).execute(
                _template(), {}, VALUE, remaining_s=30)
        except (OSError, EOFError, ipc.ProtocolError):
            reply = None
        thread.join(2)
        self.assertEqual(captured, [], "a same-runner-uid replacement listener received VALUE")
        self.assertIsNotNone(reply)
        self.assertIsNone(reply.failure)
        self.assertEqual(replacement.completed_connections, 1)

    def test_runner_children_do_not_inherit_the_control_listener(self):
        ipc, service = _mods()
        import resource
        observed = []

        def executor(request, source, handle):
            source.take()
            listener_fd = srv._listener.fileno()
            code = ("import os,resource,sys; fd=int(sys.argv[1]); "
                    "print('core=%s' % (resource.getrlimit(resource.RLIMIT_CORE),)); "
                    "\ntry: os.fstat(fd); print('inherited')"
                    "\nexcept OSError: print('closed')")
            child = subprocess.Popen(
                [sys.executable, "-I", "-c", code, str(listener_fd)],
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, cwd=str(TOOLS),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                close_fds=True, start_new_session=True)
            handle.track(child.pid)
            out, _ = child.communicate(timeout=5)
            observed.append(out.strip())
            return {"refs": {}}, {"duration_ms": 0}

        srv, path, _ = self.service(ipc, service, executor=executor, suffix="-fd")
        self.assertEqual(resource.getrlimit(resource.RLIMIT_CORE), (0, 0))
        self.assertNotIn("preexec_fn", (TOOLS / "credential_template_runner.py").read_text())
        reply = self.client(ipc, path, _binding(ipc, "9")).execute(
            _template(), {}, VALUE, remaining_s=30)
        self.assertIsNone(reply.failure)
        self.assertEqual(observed, [b"core=(0, 0)\nclosed"])

    def test_runner_refuses_a_non_proxy_peer_before_reading_a_frame(self):
        ipc, service = _mods()
        with mock.patch.object(ipc, "recv_frame", wraps=ipc.recv_frame) as receive:
            _, path, _ = self.service(ipc, service, expected_proxy_uid=os.getuid() + 1)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(s.close)
            s.connect(str(path))
            with contextlib.suppress(OSError):
                s.sendall(b"attacker-controlled-first-frame")
            try:
                received = s.recv(1)
            except ConnectionResetError:
                received = b""
            self.assertEqual(received, b"")
            self.assertEqual(receive.call_count, 0, "the runner read bytes before authenticating SO_PEERCRED")

    def test_proxy_refuses_a_non_runner_peer_before_sending_the_value(self):
        ipc, _ = _mods()
        path = self.tmp / "wrong-runner.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen(1)
        self.addCleanup(listener.close)
        seen = []

        def accept():
            conn, _ = listener.accept()
            with conn:
                seen.append(conn.recv(1))

        th = threading.Thread(target=accept, daemon=True)
        th.start()
        with self.assertRaises(ipc.PeerRefused):
            ipc.RunnerClient.connect(path, os.getuid() + 1, _binding(ipc))
        th.join(2)
        self.assertEqual(seen, [b""], "the proxy sent bytes to a non-runner peer")

        # The real /v1/runs route authenticates the runner before fetching the value.
        srv, real_path, state = self.service(ipc, _mods()[1], suffix="-fetch-order")
        with tempfile.TemporaryDirectory(prefix="t6516-fetch-order-", dir="/tmp") as raw:
            rig = tk.TemplateRig(raw, _fake_remote(), "unused.git", runner_socket=real_path,
                                 runner_peer_uid=os.getuid() + 1, runner_service=srv,
                                 runner_state_dir=state)
            self.addCleanup(rig.close)
            rig.grant_template_ok("alpha", tk.LS, 3600)
            response = rig.run("alpha", tk.LS, {})
            self.assertEqual(response.status, cp.STATUS["runner_unavailable"])
            self.assertEqual(rig.store.reads, [], "proxy fetched the value before runner authentication")

    def test_one_connection_accepts_one_bound_value_and_one_terminal_result(self):
        """Required same-process integration: real proxy route -> AF_UNIX runner -> audit/response."""
        ipc, service = _mods()
        entered = threading.Event()
        srv, path, state = self.service(ipc, service, executor=_executor(entered=entered))
        remote = _fake_remote()
        with tempfile.TemporaryDirectory(prefix="t6516-route-", dir="/tmp") as raw:
            # TemplateRig supplies the real CredentialProxy /v1/runs route, in-memory store and audit.
            rig = tk.TemplateRig(raw, remote, "unused.git", runner_socket=path,
                                 runner_peer_uid=os.getuid(),
                                 runner_service=srv, runner_state_dir=state)
            self.addCleanup(rig.close)
            rig.grant_template_ok("alpha", tk.LS, 3600)
            response = rig.run("alpha", tk.LS, {})
            self.assertEqual(response.status, 200, response.raw[:400])
            self.assertTrue(entered.is_set())
            self.assertEqual(response.json()["refs"], {"refs/heads/main": "a" * 40})
            started, finished = rig.audit("run_started"), rig.audit("run_finished")
            self.assertEqual((len(started), len(finished)), (1, 1))
            self.assertEqual((started[0]["run_id"], finished[0]["run_id"]),
                             (response.json()["run_id"], response.json()["run_id"]))
            self.assertTrue(_wait(lambda: srv.completed_connections == 1), srv.completed_connections)

        # Once authority cancels, ordinary sends are barred even while the short terminal
        # lane remains open: no BEGIN/VALUE can race past CANCEL.
        canceled_calls = []
        srv2, path2, _ = self.service(
            ipc, service, suffix="-pre-value-cancel",
            executor=lambda *args: canceled_calls.append(args))
        canceled = self.client(ipc, path2, _binding(ipc, "f"))
        canceled.handle.kill()
        with self.assertRaises(ipc.ProtocolError):
            canceled.execute(_template(), {}, VALUE, remaining_s=30)
        self.assertTrue(_wait(lambda: srv2.completed_connections == 1))
        self.assertEqual(canceled_calls, [])

    def test_duplicate_replayed_or_extra_value_frame_fails_closed(self):
        ipc, service = _mods()
        calls = []

        def executed(request, value_source, handle):
            calls.append(1)
            value_source.take()
            return {"refs": {}}, {"duration_ms": 0}

        srv, path, _ = self.service(ipc, service, executor=executed)
        binding = _binding(ipc, "1")
        for mutation in ("duplicate-value", "extra-value"):
            with self.subTest(mutation=mutation):
                with self.assertRaises(ipc.ProtocolError):
                    _raw_exchange(ipc, path, os.getuid(), binding, VALUE, mutation=mutation)
        client = self.client(ipc, path, binding)
        reply = client.execute(_template(), {}, VALUE, remaining_s=30)
        self.assertIsNone(reply.failure)
        with self.assertRaises(ipc.ProtocolError):
            self.client(ipc, path, binding).execute(_template(), {}, VALUE, remaining_s=30)
        def take_twice(request, source, handle):
            source.take()
            source.take()
            return {"refs": {}}, {"duration_ms": 0}

        _, second_path, _ = self.service(
            ipc, service, suffix="-take", executor=take_twice)
        with self.assertRaises((ipc.ProtocolError, ipc.RemoteFailure)):
            self.client(ipc, second_path, _binding(ipc, "2")).execute(_template(), {}, VALUE, remaining_s=30)
        self.assertEqual(calls, [1], "a malformed or replayed exchange reached the executor")
        self.assertEqual(srv.replay_count, 1)

        # Runner-owned replay state is operational and strictly bounded, including the new reservation.
        with mock.patch.object(service, "REPLAY_MAX", 3):
            bounded, bounded_path, _ = self.service(ipc, service, suffix="-bounded-replay")
            for suffix in ("a", "b", "c", "d", "e"):
                self.client(ipc, bounded_path, _binding(ipc, suffix)).execute(
                    _template(), {}, VALUE, remaining_s=30)
            self.assertEqual(bounded.replay_count, 3)

    def test_executor_must_consume_exactly_one_value_before_success(self):
        ipc, service = _mods()

        def returns_without_taking_value(request, source, handle):
            return ({"refs": {"refs/heads/main": "a" * 40}},
                    {"git_exit": 0, "bytes_in": 0, "bytes_out": 0,
                     "redactions": 0, "duration_ms": 1})

        srv, path, state = self.service(
            ipc, service, suffix="-value-not-taken", executor=returns_without_taking_value)
        with tempfile.TemporaryDirectory(prefix="t6516-value-not-taken-", dir="/tmp") as raw:
            rig = tk.TemplateRig(raw, _fake_remote(), "unused.git", runner_socket=path,
                                 runner_peer_uid=os.getuid(), runner_service=srv,
                                 runner_state_dir=state)
            self.addCleanup(rig.close)
            rig.grant_template_ok("alpha", tk.LS, 3600)
            response = rig.run("alpha", tk.LS, {})
            public = response.json()
            self.assertEqual(response.status, cp.STATUS["internal_error"])
            self.assertEqual(public, {"error": "internal_error", "run_id": public["run_id"]})
            self.assertNotIn(VALUE.encode(), response.raw)
            self.assertNotIn(b"refs/heads/main", response.raw)
            finished = rig.audit("run_finished")
            self.assertEqual((len(finished), finished[0]["error"]), (1, "internal_error"))

    def test_out_of_order_unknown_oversize_truncated_and_partial_frames_fail_closed(self):
        ipc, service = _mods()
        calls = []
        srv, path, state = self.service(ipc, service, executor=lambda *a: calls.append(1))
        for mutation in ("end-first", "unknown-type", "oversize-meta", "oversize-payload", "truncated",
                         "partial", "length-mismatch"):
            with self.subTest(mutation=mutation):
                with self.assertRaises((ipc.ProtocolError, ipc.ProtocolTimeout)):
                    _raw_exchange(ipc, path, os.getuid(), _binding(ipc, str(len(mutation) % 10)), VALUE,
                                  mutation=mutation)
        self.assertEqual(calls, [])
        # An absolute frame deadline defeats a peer that trickles each byte just under the old
        # per-recv timeout.  Patch the bound short so the falsifier stays fast.
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)

        def trickle():
            for byte in ipc.FRAME_HEADER.pack(ipc.MAGIC, ipc.PROTOCOL_VERSION, ipc.BEGIN, 0, 2, 0):
                try:
                    right.send(bytes([byte]))
                except OSError:
                    return
                time.sleep(0.04)

        trickler = threading.Thread(target=trickle, daemon=True)
        trickler.start()
        started = time.monotonic()
        with mock.patch.object(ipc, "FRAME_IDLE_S", 0.12):
            with self.assertRaises(ipc.ProtocolTimeout):
                ipc.recv_frame(left)
        self.assertLess(time.monotonic() - started, 0.3)
        right.close()
        trickler.join(1)
        for raw_meta in (b'{"n":' + b"9" * 5000 + b"}", b'{"n":NaN}'):
            with self.subTest(metadata=raw_meta[:12]):
                reader, writer = socket.socketpair()
                try:
                    writer.sendall(ipc.FRAME_HEADER.pack(
                        ipc.MAGIC, ipc.PROTOCOL_VERSION, ipc.BEGIN, 0, len(raw_meta), 0) + raw_meta)
                    with self.assertRaises(ipc.ProtocolError):
                        ipc.recv_frame(reader)
                finally:
                    reader.close()
                    writer.close()
        stale = state / "runs" / ("x_" + "e" * 24)
        stale.mkdir(parents=True)
        foreign = state / "runs" / "foreign"
        foreign.mkdir()
        srv.close()
        again = service.RunnerService(tk.listener_copy(srv._test_activator), state,
                                      proxy_uid=os.getuid(), executor=_executor())
        again.start()
        self.addCleanup(again.close)
        self.assertTrue(_wait(path.exists))
        self.assertFalse(stale.exists())
        self.assertTrue(foreign.exists())

    def test_wrong_nonce_run_seat_uid_grant_or_template_binding_fails_closed(self):
        ipc, service = _mods()
        calls = []
        _, path, _ = self.service(ipc, service, executor=lambda *a: calls.append(1))
        fields = ("nonce", "run_id", "seat", "caller_uid", "grant_id", "template_id", "kind")
        for i, field in enumerate(fields):
            with self.subTest(field=field):
                with self.assertRaises(ipc.BindingRefused):
                    _raw_exchange(ipc, path, os.getuid(), _binding(ipc, str(i)), VALUE,
                                  mutation="wrong-binding", field=field)
        _malicious_result(ipc, _binding(ipc, "c"), _template(), VALUE)
        _malicious_result(ipc, _binding(ipc, "e"), _template(), VALUE, unknown_failure=True)
        self.assertEqual(calls, [])

    def test_disconnect_and_timeout_kill_every_child_and_remove_the_run_dir(self):
        ipc, service = _mods()
        entered = threading.Event()
        release = threading.Event()
        child_facts = {}
        srv, path, state = self.service(
            ipc, service, executor=_executor(entered=entered, release=release,
                                             facts=child_facts, spawn_child=True))
        client = self.client(ipc, path, _binding(ipc, "6"))
        errors = []
        call = threading.Thread(target=_capture, args=(errors, client.execute, _template(), {}, VALUE, 30),
                                daemon=True)
        call.start()
        self.assertTrue(entered.wait(3), "executor never reached steady state")
        client.close()
        self.assertTrue(_wait(lambda: srv.live_children == 0), srv.live_children)
        self.assertFalse(Path(f"/proc/{child_facts['child_pid']}").exists(), child_facts)
        self.assertTrue(_wait(lambda: not list((state / "runs").glob("x_*"))))
        timeout_client = self.client(ipc, path, _binding(ipc, "7"))
        with self.assertRaises(ipc.RemoteFailure) as got:
            short = _template()
            object.__setattr__(short, "timeout_s", 1)
            timeout_client.execute(short, {}, VALUE, remaining_s=1)
        self.assertEqual(got.exception.code, "run_timeout")
        self.assertTrue(_wait(lambda: srv.live_children == 0))
        release.set()

    def test_revocation_closes_the_control_channel_and_kills_the_runner_process_group(self):
        ipc, service = _mods()
        entered = threading.Event()
        release = threading.Event()
        child_facts = {}
        killed_info = {"git_exit": -9, "bytes_in": 1, "bytes_out": 0, "redactions": 0,
                       "duration_ms": 1,
                       "pushed": {"old": "a" * 40, "new": "b" * 40},
                       "pushed_confirmed": False}
        srv, path, _ = self.service(
            ipc, service, executor=_executor(entered=entered, release=release,
                                             facts=child_facts, spawn_child=True,
                                             kill_info=killed_info, kill_delay=3.0))
        client = self.client(ipc, path, _binding(ipc, "8"))
        errors = []
        th = threading.Thread(target=lambda: _capture(errors, client.execute, _template(), {}, VALUE, 30),
                              daemon=True)
        th.start()
        self.assertTrue(entered.wait(3), "executor never reached steady state")
        client.handle.kill()
        self.assertTrue(_wait(lambda: srv.live_children == 0))
        self.assertFalse(Path(f"/proc/{child_facts['child_pid']}").exists(), child_facts)
        th.join(3)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ipc.RemoteFailure)
        self.assertEqual(errors[0].info, killed_info)
        self.assertTrue(client.closed)
        release.set()

        # Through the authority boundary, CANCEL caused by grant revocation remains lease_revoked.
        proxy_entered, proxy_release = threading.Event(), threading.Event()
        srv2, path2, state2 = self.service(
            ipc, service, suffix="-proxy-revoke",
            executor=_executor(entered=proxy_entered, release=proxy_release))
        with tempfile.TemporaryDirectory(prefix="t6516-revoke-route-", dir="/tmp") as raw:
            rig = tk.TemplateRig(raw, _fake_remote(), "unused.git", runner_socket=path2,
                                 runner_peer_uid=os.getuid(), runner_service=srv2,
                                 runner_state_dir=state2)
            self.addCleanup(rig.close)
            grant = rig.grant_template_ok("alpha", tk.LS, 3600)
            call = rig.run_async("alpha", tk.LS, {})
            self.assertTrue(proxy_entered.wait(3), "proxy run never reached runner")
            self.assertLess(rig.admin("DELETE", f"/v1/grants/{grant['grant_id']}").status, 300)
            response = call.result(5)
            self.assertEqual(response.status, cp.STATUS["lease_revoked"])
            self.assertEqual(response.json(), {"error": "lease_revoked", "run_id": response.json()["run_id"]})
            self.assertEqual(rig.audit("run_finished")[0]["error"], "lease_revoked")
            proxy_release.set()

    def test_value_is_absent_from_argv_env_files_logs_audit_and_result(self):
        ipc, service = _mods()
        facts = {}
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            srv, path, state = self.service(ipc, service, executor=_executor(facts=facts, spawn_child=True))
            remote = _fake_remote()
            with tempfile.TemporaryDirectory(prefix="t6516-leak-", dir="/tmp") as raw:
                rig = tk.TemplateRig(raw, remote, "unused.git", runner_socket=path,
                                     runner_peer_uid=os.getuid(),
                                     runner_service=srv, runner_state_dir=state)
                self.addCleanup(rig.close)
                rig.grant_template_ok("alpha", tk.LS, 3600)
                response = rig.run("alpha", tk.LS, {})
                self.assertEqual(response.status, 200, response.raw[:400])
                audit = rig.audit()
                proxy_state = rig.state_dir
                blobs = {"audit": json.dumps(audit, sort_keys=True).encode(), "public-result": response.raw}
                for p in proxy_state.rglob("*"):
                    if p.is_file() and not p.is_symlink():
                        blobs[f"proxy:{p}"] = p.read_bytes()
        self.assertEqual(facts.pop("value"), VALUE)
        blobs.update({"argv": json.dumps(facts["argv"]).encode(), "env": json.dumps(facts["env"]).encode(),
                      "child-argv": json.dumps(facts["child_argv"]).encode(),
                      "child-env": json.dumps(facts["child_env"]).encode(),
                      "stderr": stderr.getvalue().encode()})
        for p in state.rglob("*"):
            if p.is_file() and not p.is_symlink():
                blobs[str(p)] = p.read_bytes()
        for name, blob in blobs.items():
            self.assertNotIn(VALUE.encode(), blob, name)
        self.assertNotIn("value", response.json())

        # Runner-side reflection is a fixed bound signal; only the proxy performs the existing
        # revoke/quarantine/notify reaction and returns the byte-exact public refusal.
        def reflect(request, source, handle):
            source.take()
            raise cp.ValueReflected("response")

        srv2, path2, state2 = self.service(ipc, service, suffix="-reflection", executor=reflect)
        with tempfile.TemporaryDirectory(prefix="t6516-reflection-route-", dir="/tmp") as raw:
            rig2 = tk.TemplateRig(raw, _fake_remote(), "unused.git", runner_socket=path2,
                                  runner_peer_uid=os.getuid(), runner_service=srv2,
                                  runner_state_dir=state2)
            self.addCleanup(rig2.close)
            rig2.grant_template_ok("alpha", tk.LS, 3600)
            reflected = rig2.run("alpha", tk.LS, {})
            self.assertEqual(reflected.status, cp.STATUS["value_reflected"])
            self.assertEqual(reflected.raw.split(b"\r\n\r\n", 1)[1], b'{"error":"value_reflected"}')
            self.assertEqual(len([n for n in rig2.notify() if n["event"] == "value_reflected"]), 1)

        # A compromised runner cannot bypass the proxy authority-boundary rescan by returning a hit
        # without raising its own reflection signal.
        leaked_window = VALUE.encode()[32:44].decode("ascii")

        def malicious_result(request, source, handle):
            source.take()
            return ({"refs": {f"refs/heads/{leaked_window}": "a" * 40}},
                    {"git_exit": 0, "bytes_in": 0, "bytes_out": 0,
                     "redactions": 0, "duration_ms": 1})

        srv3, path3, state3 = self.service(ipc, service, suffix="-malicious-result", executor=malicious_result)
        with tempfile.TemporaryDirectory(prefix="t6516-malicious-result-", dir="/tmp") as raw:
            rig3 = tk.TemplateRig(raw, _fake_remote(), "unused.git", runner_socket=path3,
                                  runner_peer_uid=os.getuid(), runner_service=srv3,
                                  runner_state_dir=state3)
            self.addCleanup(rig3.close)
            rig3.grant_template_ok("alpha", tk.LS, 3600)
            rescanned = rig3.run("alpha", tk.LS, {})
            self.assertEqual(rescanned.status, cp.STATUS["value_reflected"])
            self.assertNotIn(leaked_window.encode(), rescanned.raw)

    def test_runner_uid_cannot_read_proxy_approle_or_authority_state(self):
        ipc, service = _mods()
        text = UNIT.read_text()
        self.assertIn("InaccessiblePaths=/etc/pantheon/credential-proxy", text)
        self.assertIn("/var/lib/pantheon-credential-proxy", text)
        self.assertNotIn("LoadCredential=", text)
        self.assertIn("User=pantheon-cred-runner", text)
        self.assertIn("Group=pantheon-cred-runner", text)
        self.assertNotIn("RuntimeDirectory=", text)
        self.assertIn("StateDirectoryMode=0700", text)
        self.assertIn("StartLimitIntervalSec=300", text)
        self.assertIn("StartLimitBurst=3", text)
        self.assertIn("--proxy-user pantheon-credproxy", text)
        socket_text = SOCKET_UNIT.read_text()
        self.assertIn("SocketUser=root", socket_text)
        self.assertIn("SocketGroup=pantheon-cred-runner", socket_text)
        self.assertIn("DirectoryMode=0755", socket_text)
        exec_line = next(line.removeprefix("ExecStart=") for line in text.splitlines()
                         if line.startswith("ExecStart="))
        exec_argv = shlex.split(exec_line)
        service_argv = exec_argv[3:]
        fake_service = mock.Mock()
        fake_listener = mock.Mock()
        with (mock.patch.object(service.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=4242)),
              mock.patch.object(service, "_activated_listener", return_value=fake_listener),
              mock.patch.object(service, "RunnerService", return_value=fake_service) as constructor,
              mock.patch.object(service.signal, "signal"),
              mock.patch.object(service.threading.Event, "wait", return_value=True)):
            self.assertEqual(service.main(service_argv), 0)
        constructor.assert_called_once_with(
            fake_listener, "/var/lib/pantheon-credential-template-runner", proxy_uid=4242)
        fake_service.start.assert_called_once_with()
        fake_service.close.assert_called_once_with()
        required = os.environ.get("PANTHEON_CROSS_UID_REQUIRED") == "1"
        podman = shutil.which("podman")
        subuid = _subid_available("/etc/subuid") and _subid_available("/etc/subgid")
        if not podman or not subuid:
            if required:
                self.fail("authoritative podman-unshare lane unavailable")
            self.skipTest("podman/subuid unavailable")
        argv = [podman, "unshare", sys.executable, "-I", str(Path(__file__).resolve()),
                "--cross-uid-helper", str(self.tmp)]
        env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(Path.home()),
               "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")}
        p = subprocess.Popen(argv, env=env, cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
                             start_new_session=True, preexec_fn=_no_core)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, (out + err)[-2000:])
        result = json.loads(out)
        self.assertEqual(result, {"ipc": "ok", "proxy_approle": "readable", "proxy_state": "readable",
                                  "runner_approle": "denied", "runner_authority_state": "denied",
                                  "runner_operational_state": "writable", "runner_rebind": "denied",
                                  "client_observed_peer_uid": 0})
        self.assertEqual(ipc.PROTOCOL_VERSION, 1)


def _capture(errors, func, *args):
    try:
        func(*args)
    except Exception as exc:  # test-side collector
        errors.append(exc)


def _subid_available(path):
    try:
        return any(line.startswith(f"{pwd.getpwuid(os.getuid()).pw_name}:") for line in Path(path).read_text().splitlines())
    except OSError:
        return False


def _no_core():
    import resource
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _cross_uid_helper(root):
    """Runs as namespace uid 0.  It proves the real UID/filesystem/AF_UNIX boundary."""
    ipc, service = _mods()
    root = Path(root)
    root.chmod(0o755)
    proxy_config, proxy_state = root / "proxy-config", root / "proxy-state"
    runner_state, control = root / "runner-state", root / "control"
    for p in (proxy_config, proxy_state):
        p.mkdir(mode=0o700, exist_ok=True)
        p.chmod(0o700)
    approle, authority = proxy_config / "secret_id", proxy_state / "authority.json"
    approle.write_text("synthetic-approle")
    authority.write_text("synthetic-authority")
    for p in (approle, authority):
        p.chmod(0o400)
    runner_state.mkdir(mode=0o700, exist_ok=True)
    os.chown(runner_state, 1001, 1001)
    control.mkdir(mode=0o755, exist_ok=True)
    control.chmod(0o755)
    sock = control / "runner.sock"
    activator = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    activator.bind(str(sock))
    os.chmod(sock, 0o666)
    activator.listen(16)
    status_r, status_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(status_r)
        os.setgroups([])
        os.setgid(1001)
        os.setuid(1001)
        denied = []
        for p in (approle, authority):
            try:
                p.read_bytes()
                denied.append(False)
            except PermissionError:
                denied.append(True)
        (runner_state / "runner-can-write").write_text("operational")
        try:
            sock.unlink()
            rebind_denied = False
        except PermissionError:
            rebind_denied = True
        os.write(status_w, json.dumps({"denied": denied, "rebind_denied": rebind_denied}).encode())
        os.close(status_w)
        inherited = socket.fromfd(activator.fileno(), socket.AF_UNIX, socket.SOCK_STREAM)
        activator.close()
        srv = service.RunnerService(inherited, runner_state, proxy_uid=0, executor=_executor())
        try:
            srv.serve_until_one()
        finally:
            srv.close()
        os._exit(0)
    os.close(status_w)
    try:
        status_doc = json.loads(os.read(status_r, 256))
        os.close(status_r)
        if not _wait(sock.exists, 5):
            raise RuntimeError("runner socket absent")
        client = ipc.RunnerClient.connect(sock, 0, _binding(ipc, "a", caller_uid=0))
        observed_peer = client.peer_uid
        reply = client.execute(_template(), {}, VALUE, remaining_s=30)
        _, status = os.waitpid(pid, 0)
        if (status != 0 or reply.failure is not None or status_doc.get("denied") != [True, True]
                or not status_doc.get("rebind_denied") or observed_peer != 0):
            raise RuntimeError("cross uid contract failed")
        operational = runner_state / "runner-can-write"
        # The dropped-UID service created its replay/run state and can still write its own state root.
        runner_operational = operational.exists() or os.access(runner_state, os.W_OK)
        result = {"ipc": "ok", "proxy_approle": "readable" if approle.read_text() else "bad",
                  "proxy_state": "readable" if authority.read_text() else "bad",
                  "runner_approle": "denied", "runner_authority_state": "denied",
                  "runner_operational_state": "writable" if runner_operational else "denied",
                  "runner_rebind": "denied", "client_observed_peer_uid": observed_peer}
        print(json.dumps(result, sort_keys=True))
        return 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, 0)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--cross-uid-helper":
        raise SystemExit(_cross_uid_helper(sys.argv[2]))
    unittest.main()
