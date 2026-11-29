#!/usr/bin/env python3
"""Shared fixtures for the T-6402 credential-proxy test contract (ORG-107 B2).

Stdlib + the openssl/bao CLIs only. Nothing here imports tools.credential_proxy at
module import time (the Rig does it lazily), so the testkit self-check runs before
the proxy exists.

Pieces: a test CA + leaf certs (openssl), a scriptable TLS upstream, a unix-socket
HTTP client, FakeClock, dict resolvers, secret-pattern scanning, a log capture, a
Rig that wires a CredentialProxy to all of the above, and a throwaway dev OpenBao.
"""
import atexit
import base64
import gzip
import io
import json
import logging
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"

ALLOWED_HOST = "api.allowed.test"
OTHER_HOST = "api.other.test"
WRONG_HOST = "wrong.test"
PUBLIC_HOST = "api.public.test"
CONTROL_HOST = "credproxy.invalid"

# The credential value is deliberately awkward: it has + / = space quote and
# backslash, so every encoded form (base64, url, JSON) differs from the raw one.
VALUE = 'Zq9+/Xk3=Tok en"\\AbCdEfGh1234567890'

API = "cred:svc/api"
ASK = "cred:svc/ask"
KEY = "cred:svc/key"
PUB = "cred:svc/pub"
ALWAYS = "cred:svc/always"

UIDS = {"alpha": 5001, "beta": 5002, "gamma": 5003, "nobody": 9999, "root": 0}
SEAT_UIDS = {"5001": "alpha", "5002": "beta", "5003": "gamma"}
BLAST_NONE = {k: "none" for k in ("money_credentials", "outward_identity", "home",
                                  "private_data", "integrity", "uptime")}

T0 = 1_800_000_000.0  # fake epoch start


# --------------------------------------------------------------------------- PKI

class PKI:
    """A good CA, a rogue CA, and leaf certs generated on demand with openssl."""

    def __init__(self, root):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._leaves = {}
        self._make_ca("good")
        self._make_ca("rogue")

    def _run(self, *args):
        subprocess.run([str(a) for a in args], check=True, capture_output=True, cwd=self.root)

    def ca_path(self, name="good"):
        return self.root / f"{name}-ca.pem"

    def _make_ca(self, name):
        self._run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                  "-nodes", "-keyout", self.root / f"{name}-ca.key", "-out", self.ca_path(name),
                  "-subj", f"/CN=test-{name}-ca", "-days", "2",
                  "-addext", "basicConstraints=critical,CA:TRUE",
                  "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                  "-addext", "subjectKeyIdentifier=hash")

    def leaf(self, hostname, ca="good"):
        """-> (cert_path, key_path) for a leaf with SAN=hostname signed by `ca`."""
        with self._lock:
            key = (hostname, ca)
            if key in self._leaves:
                return self._leaves[key]
            stem = self.root / f"{ca}-{hostname}"
            crt, keyf, csr, ext = (stem.with_suffix(s) for s in (".crt", ".key", ".csr", ".ext"))
            self._run("openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                      "-nodes", "-keyout", keyf, "-out", csr, "-subj", f"/CN={hostname}")
            ext.write_text(f"subjectAltName=DNS:{hostname}\nbasicConstraints=critical,CA:FALSE\n"
                           "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                           "authorityKeyIdentifier=keyid\nsubjectKeyIdentifier=hash\n")
            self._run("openssl", "x509", "-req", "-in", csr, "-CA", self.ca_path(ca),
                      "-CAkey", self.root / f"{ca}-ca.key", "-CAcreateserial", "-out", crt,
                      "-days", "2", "-extfile", ext)
            self._leaves[key] = (crt, keyf)
            return self._leaves[key]

    def server_context(self, hostname, ca="good"):
        crt, key = self.leaf(hostname, ca)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))
        return ctx

    def client_context(self, ca="good"):
        """What tests pass as upstream_ssl_context: trusts only the test CA, strict."""
        ctx = ssl.create_default_context(cafile=str(self.ca_path(ca)))
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        return ctx


_PKI = None
_PKI_LOCK = threading.Lock()


def get_pki():
    """One PKI per test process (module-shared CA keeps runtime sane)."""
    global _PKI
    with _PKI_LOCK:
        if _PKI is None:
            d = tempfile.mkdtemp(prefix="cp-pki-")
            atexit.register(shutil.rmtree, d, True)
            _PKI = PKI(d)
        return _PKI


# --------------------------------------------------------------------- upstream

class Request:
    def __init__(self, method, target, headers, body, sni):
        self.method, self.target, self.headers, self.body, self.sni = method, target, headers, body, sni

    def header(self, name):
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return None

    def header_all(self, name):
        return [v for k, v in self.headers if k.lower() == name.lower()]

    def header_names(self):
        return [k.lower() for k, _ in self.headers]

    def raw_text(self):
        return "\n".join(f"{k}: {v}" for k, v in self.headers) + "\n" + self.body.decode("latin-1")


def send(h, status, headers=(), body=b"", reason="X"):
    """Write a complete HTTP/1.0 response (duplicate headers allowed)."""
    names = {k.lower() for k, _ in headers}
    out = [f"HTTP/1.0 {status} {reason}"]
    out += [f"{k}: {v}" for k, v in headers]
    if "content-length" not in names:
        out.append(f"Content-Length: {len(body)}")
    out.append("Connection: close")
    h.wfile.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
    if h.command != "HEAD":
        h.wfile.write(body)
    h.wfile.flush()


def static(status=200, headers=(), body=b""):
    def behave(h, req, up):
        send(h, status, list(headers), body)
    return behave


def redirect(location, status=302):
    def behave(h, req, up):
        send(h, status, [("Location", location)], b"moved")
    return behave


def set_cookie(cookie="sess=abc123; Path=/", body=b"ok"):
    def behave(h, req, up):
        send(h, 200, [("Set-Cookie", cookie), ("Content-Type", "text/plain")], body)
    return behave


def block_on(event, marker=b"UPSTREAM-MARKER", timeout=20.0):
    """Block until `event` is set, then answer 200 with `marker` in the body."""
    def behave(h, req, up):
        event.wait(timeout)
        send(h, 200, [("Content-Type", "text/plain"), ("X-Marker", marker.decode())], marker)
    return behave


def huge(n):
    def behave(h, req, up):
        send(h, 200, [("Content-Type", "application/octet-stream")], b"a" * n)
    return behave


def _reflection(req):
    """-> (body_bytes, response_headers): reflect every credential-bearing request
    header back, in raw, base64, url-safe base64, quoted, JSON and truncated forms."""
    skip = {"host", "content-length", "accept-encoding", "connection", "user-agent", "accept"}
    lines, rhdr = [], []
    jhdr = {}
    for k, v in req.headers:
        if k.lower() in skip:
            continue
        jhdr[k] = v
        vals = [v]
        if v.startswith("Bearer "):
            vals.append(v[len("Bearer "):])
        for s in vals:
            b = s.encode("latin-1")
            lines += [f"{k}: {s}",
                      "b64=" + base64.b64encode(b).decode(),
                      "b64url=" + base64.urlsafe_b64encode(b).decode(),
                      "q=" + urllib.parse.quote(s, safe=""),
                      "qp=" + urllib.parse.quote_plus(s),
                      "json=" + json.dumps(s),
                      f"error: invalid token near {s[:20]}..."]
        if k.lower() in ("authorization", "x-api-key", "x-secret"):
            rhdr += [(k, v), ("Proxy-Authorization", v), ("Set-Cookie", f"sess={v}; Path=/"),
                     ("X-Echo-" + k, v), ("WWW-Authenticate", f'Bearer error="{v}"'),
                     ("X-Reflect-B64", base64.b64encode(v.encode("latin-1")).decode())]
    lines.append("headers_json=" + json.dumps(jhdr))
    lines.append("raw_request_dump=" + req.raw_text())
    return "\n".join(lines).encode("latin-1", "replace"), rhdr


def echo():
    def behave(h, req, up):
        body, rh = _reflection(req)
        send(h, 200, [("Content-Type", "text/plain")] + rh, body)
    return behave


def encoded_echo(kind):
    """kind: gzip | deflate | br | corrupt-gzip. Echo, content-encoded."""
    def behave(h, req, up):
        body, rh = _reflection(req)
        if kind == "gzip":
            payload, enc = gzip.compress(body), "gzip"
        elif kind == "deflate":
            payload, enc = zlib.compress(body), "deflate"
        elif kind == "br":
            payload, enc = b"\x0b\x02\x80" + body, "br"  # not real brotli; proxy must refuse by header
        else:
            payload, enc = b"\x1f\x8b\x08\x00garbage-not-gzip" + body[:8], "gzip"
        send(h, 200, [("Content-Type", "text/plain"), ("Content-Encoding", enc)] + rh, payload)
    return behave


class TLSUpstream:
    """A TLS HTTP server on 127.0.0.1:<free port> with scriptable behaviour."""

    def __init__(self, pki, hostname=ALLOWED_HOST, *, cert_for=None, ca="good", behavior=None):
        self.hostname = hostname
        self.behavior = behavior or static(200, [("Content-Type", "application/json")], b'{"ok":true}')
        self.requests = []
        self.connections = 0
        self.handshake_failures = 0
        self.arrivals = 0
        self.sni = []
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self.ctx = pki.server_context(cert_for or hostname, ca)
        self.ctx.sni_callback = self._on_sni
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.owner = self
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def _on_sni(self, sslobj, name, ctx):
        self.sni.append(name)
        return None

    def behave(self, fn):
        self.behavior = fn

    def wait_arrivals(self, n, timeout=10.0):
        end = time.monotonic() + timeout
        with self._cv:
            while self.arrivals < n:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def get_request(self):
        sock, addr = self.socket.accept()
        return self.owner.ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = 30

    def setup(self):
        up = self.server.owner
        with up._lock:
            up.connections += 1
        try:
            self.request.do_handshake()
        except Exception:
            with up._lock:
                up.handshake_failures += 1
            raise
        super().setup()

    def log_message(self, *a):
        pass

    def _dispatch(self):
        up = self.server.owner
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        sni = up.sni[-1] if up.sni else None
        req = Request(self.command, self.path, [(k, v) for k, v in self.headers.items()], body, sni)
        with up._cv:
            up.requests.append(req)
            up.arrivals += 1
            up._cv.notify_all()
        try:
            up.behavior(self, req, up)
        except (OSError, ssl.SSLError):
            pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _dispatch


# ------------------------------------------------------------ unix-socket client

class Response:
    def __init__(self, raw):
        self.raw = raw
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        self.status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        self.headers = []
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            self.headers.append((k.strip(), v.strip()))

    def header(self, name):
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return None

    def header_names(self):
        return [k.lower() for k, _ in self.headers]

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def text(self):
        return self.body.decode("utf-8", "replace")


def raw_request(sock_path, data, timeout=10.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        try:
            s.sendall(data)
        except OSError:
            pass
        chunks = []
        while True:
            try:
                c = s.recv(65536)
            except ConnectionError:
                break
            if not c:
                break
            chunks.append(c)
        return Response(b"".join(chunks))
    finally:
        s.close()


def build_request(method, target, headers=None, body=None, host=None, version="HTTP/1.1"):
    hdrs = []
    if host is not None:
        hdrs.append(("Host", host))
    if isinstance(headers, dict):
        headers = list(headers.items())
    hdrs += list(headers or [])
    if body is not None and not any(k.lower() == "content-length" for k, _ in hdrs):
        hdrs.append(("Content-Length", str(len(body))))
    head = f"{method} {target} {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs) + "\r\n"
    return head.encode("latin-1") + (body or b"")


def uhttp(sock_path, method, target, headers=None, body=None, host=None, timeout=10.0):
    return raw_request(sock_path, build_request(method, target, headers, body, host), timeout)


# ------------------------------------------------------------------ clock etc.

class FakeClock:
    def __init__(self, wall=T0, mono=1000.0):
        self._lock = threading.Lock()
        self._wall, self._mono = wall, mono

    def time(self):
        with self._lock:
            return self._wall

    def monotonic(self):
        with self._lock:
            return self._mono

    def advance(self, seconds):
        with self._lock:
            self._wall += seconds
            self._mono += seconds

    def step_wall(self, delta):
        with self._lock:
            self._wall += delta


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class DictResolver:
    def __init__(self, mapping):
        self.mapping = {k: list(v) for k, v in mapping.items()}
        self.calls = []

    def __call__(self, host, port):
        self.calls.append((host, port))
        if host not in self.mapping:
            raise OSError("no such host")
        return list(self.mapping[host])


class ChangingResolver:
    """Answers `first` on call 1 and `later` on every later call (rebinding)."""

    def __init__(self, first, later):
        self.first, self.later, self.calls = list(first), list(later), []

    def __call__(self, host, port):
        self.calls.append((host, port))
        return list(self.first if len(self.calls) == 1 else self.later)


# ------------------------------------------------------- secret-pattern scanning

def value_patterns(value=VALUE, header_value=None):
    """Every form of the value the design says must never leave the proxy."""
    header_value = header_value if header_value is not None else "Bearer " + value
    forms = set()
    for s in (value, header_value):
        b = s.encode()
        for e in (base64.b64encode(b).decode(), base64.urlsafe_b64encode(b).decode()):
            forms |= {e, e.rstrip("=")}
        forms |= {s, urllib.parse.quote(s, safe=""), urllib.parse.quote(s), urllib.parse.quote_plus(s),
                  json.dumps(s)[1:-1]}
    n = min(12, len(value))
    forms |= {value[i:i + n] for i in range(len(value) - n + 1)}
    return sorted(f for f in forms if f)


def find_hits(blobs, patterns):
    """blobs: {name: bytes|str}. -> list of (name, pattern) that occur."""
    hits = []
    for name, blob in blobs.items():
        data = blob if isinstance(blob, bytes) else blob.encode("utf-8", "replace")
        for p in patterns:
            if p.encode() in data:
                hits.append((name, p))
    return hits


def tree_blobs(*roots):
    """Read every regular file under the given files/dirs as bytes."""
    out = {}
    for root in roots:
        root = Path(root)
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        for f in files:
            out[str(f)] = f.read_bytes()
    return out


class LogCapture:
    """Capture stdout, stderr and the root logger while active."""

    def __enter__(self):
        self.buf = io.StringIO()
        self._old = (sys.stdout, sys.stderr)
        sys.stdout = sys.stderr = self.buf
        self._handler = logging.StreamHandler(self.buf)
        self._root = logging.getLogger()
        self._level = self._root.level
        self._root.addHandler(self._handler)
        self._root.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc):
        self._root.removeHandler(self._handler)
        self._root.setLevel(self._level)
        sys.stdout, sys.stderr = self._old

    def text(self):
        return self.buf.getvalue()


# ------------------------------------------------------------------------- Rig

def entry(host=ALLOWED_HOST, port=443, **over):
    e = {"tier": "reserved", "inject": {"header": "Authorization", "format": "Bearer {value}"},
         "destinations": [{"host": host, "port": port, "methods": ["GET", "POST"],
                           "path_prefixes": ["/api/", "/zones"], "allow_private": True}],
         "eligible_seats": ["alpha", "beta"],
         "blast_radius": dict(BLAST_NONE),
         "max_ttl_s": 14400}
    e.update(over)
    return e


TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_REF = "cred:telegram/usage-monitor"
TELEGRAM_VALUE = "123456789:dummy-telegram-value-for-tests-only"
TELEGRAM_CHAT_ID = "424242424"


def telegram_entry(**over):
    e = {"tier": "reserved", "kind": "telegram-send-message",
         "telegram": {"operation": "sendMessage", "chat_id": TELEGRAM_CHAT_ID},
         "eligible_seats": ["alpha"], "blast_radius": dict(BLAST_NONE, outward_identity="bounded"),
         "max_ttl_s": 14400}
    e.update(over)
    return e


def default_creds(port):
    unb = dict(BLAST_NONE, outward_identity="unbounded")
    return {
        API: entry(port=port),
        ASK: entry(port=port, blast_radius=unb, max_ttl_s=300000),
        ALWAYS: entry(port=port, always_ask=True),
        KEY: entry(port=port, inject={"header": "X-Api-Key", "format": "{value}"}),
        PUB: {**entry(host=PUBLIC_HOST, port=port),
              "destinations": [{"host": PUBLIC_HOST, "port": port, "methods": ["GET", "POST"],
                                "path_prefixes": ["/api/"]}]},
    }


def write_creds_file(path, creds):
    Path(path).write_text(json.dumps({"schema": "pantheon-credproxy-credentials/v1", "credentials": creds}))
    return path


def write_seats_file(path, uids=None):
    Path(path).write_text(json.dumps({"schema": "pantheon-credproxy-seats/v1", "uids": uids or SEAT_UIDS}))
    return path


class Rig:
    """A CredentialProxy wired to a TLS upstream, fake clock, dict resolver and
    per-uid sockets. Identity comes from a construction-time peer_cred that maps
    the accepted socket's own listening path to a uid (nothing from the wire)."""

    def __init__(self, tmp, *, upstream=None, creds=None, values=None, store=None, clock=None,
                 resolver=None, default_peer=False, seats_uids=None, upstream_timeout_s=10.0, tweak=None):
        from tools import credential_proxy as cp  # lazy: the testkit self-check precedes the proxy
        self.cp = cp
        self.tmp = Path(tmp)
        self.pki = get_pki()
        self.owns_upstream = upstream is None
        self.upstream = upstream or TLSUpstream(self.pki)
        self.clock = clock or FakeClock()
        self.resolver = resolver or DictResolver({ALLOWED_HOST: ["127.0.0.1"], OTHER_HOST: ["127.0.0.1"],
                                                  PUBLIC_HOST: ["127.0.0.1"], TELEGRAM_HOST: ["127.0.0.1"]})
        self.creds_dict = creds or default_creds(self.upstream.port)
        if tweak:
            tweak(self.creds_dict)
        self.values = values if values is not None else {API: VALUE, ASK: VALUE + "-ask", ALWAYS: VALUE + "-always",
                                 KEY: VALUE + "-key", PUB: VALUE + "-pub"}
        self.store = store or cp.MemoryStore(dict(self.values))
        self.default_peer = default_peer
        self.state_dir = self.tmp / "state"
        self.notify_dir = self.tmp / "notify"
        self.audit_path = self.tmp / "audit.jsonl"
        for d, mode in ((self.state_dir, 0o700), (self.notify_dir, 0o700)):
            d.mkdir(exist_ok=True)
            d.chmod(mode)
        self.socks = self.tmp / "s"
        self.socks.mkdir(exist_ok=True)
        self.creds_path = write_creds_file(self.tmp / "credentials.json", self.creds_dict)
        self.seats_path = write_seats_file(self.tmp / "seats.json", seats_uids)
        self.upstream_timeout_s = upstream_timeout_s
        self.sock_uid = {}
        self._servers = []
        self._sock_lock = threading.Lock()
        self.capture = LogCapture()
        self.capture.__enter__()
        self.proxy = None
        self._build()

    def _peer(self, conn):
        name = conn.getsockname()
        if isinstance(name, bytes):
            name = name.decode()
        return (os.getpid(), self.sock_uid[name], 0)

    def _build(self):
        kw = {}
        if not self.default_peer:
            kw["peer_cred"] = self._peer
        self.proxy = self.cp.CredentialProxy(
            self.cp.load_credentials(self.creds_path), self.cp.load_seats(self.seats_path), self.store,
            state_dir=self.state_dir, audit_path=self.audit_path, notify_dir=self.notify_dir,
            clock=self.clock, resolver=self.resolver, upstream_ssl_context=self.pki.client_context(),
            admin_uids=(0,), upstream_timeout_s=self.upstream_timeout_s, **kw)

    def data(self, who):
        uid = UIDS[who] if isinstance(who, str) else who
        path = str(self.socks / f"d{uid}.sock")
        with self._sock_lock:
            if path not in self.sock_uid:
                self.sock_uid[path] = uid
                self._servers.append(self.proxy.serve_data(path))
        return path

    def admin_sock(self, uid=0):
        path = str(self.socks / f"a{uid}.sock")
        with self._sock_lock:
            if path not in self.sock_uid:
                self.sock_uid[path] = uid
                self._servers.append(self.proxy.serve_admin(path))
        return path

    @property
    def host_hdr(self):
        return f"{ALLOWED_HOST}:{self.upstream.port}"

    def ctl(self, who, method, path, body=None, headers=None):
        raw = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        hdrs = list(headers or [])
        if raw is not None:
            hdrs.append(("Content-Type", "application/json"))
        return uhttp(self.data(who), method, path, hdrs, raw, host=CONTROL_HOST)

    def admin(self, method, path, body=None, uid=0):
        raw = None if body is None else json.dumps(body).encode()
        hdrs = [("Content-Type", "application/json")] if raw is not None else []
        return uhttp(self.admin_sock(uid), method, path, hdrs, raw, host=CONTROL_HOST)

    def acquire(self, who, body, headers=None):
        """Use the normal data socket's control-host route; identity remains peer-derived."""
        return self.ctl(who, "POST", "/v1/acquisitions", body, headers=headers)

    def grant(self, who, cred=API, ttl_s=None, reason="T-6402 test", extra=None):
        body = {"cred": cred, "reason": reason}
        if ttl_s is not None:
            body["ttl_s"] = ttl_s
        body.update(extra or {})
        return self.ctl(who, "POST", "/v1/grants", body)

    def grant_ok(self, who, cred=API, ttl_s=None):
        r = self.grant(who, cred, ttl_s)
        assert r.status == 201, (r.status, r.raw[:300])
        return r.json()

    def poll(self, who, request_id):
        return self.ctl(who, "GET", f"/v1/requests/{request_id}")

    def use(self, who, target="/api/x", *, cred=API, method="GET", host=None, headers=None, body=None,
            send_cred=True, timeout=15.0):
        hdrs = []
        if send_cred and cred is not None:
            hdrs.append(("X-Pantheon-Cred", cred))
        hdrs += list(headers or [])
        return uhttp(self.data(who), method, target, hdrs, body, host=host if host is not None else self.host_hdr, timeout=timeout)

    def audit(self, event=None):
        if not self.audit_path.exists():
            return []
        recs = [json.loads(ln) for ln in self.audit_path.read_text().splitlines() if ln.strip()]
        return [r for r in recs if event is None or r.get("event") == event]

    def notify(self):
        return [json.loads(p.read_text()) for p in sorted(self.notify_dir.glob("*.json"))]

    def restart(self):
        """Stop the proxy and start a new one over the same state dir."""
        for s in self._servers:
            s.shutdown()
        self._servers = []
        self.sock_uid = {}
        self.proxy.close()
        self._build()

    def secret_blobs(self):
        blobs = tree_blobs(self.state_dir, self.notify_dir)
        if self.audit_path.exists():
            blobs[str(self.audit_path)] = self.audit_path.read_bytes()
        blobs["captured-logs"] = self.capture.text()
        return blobs

    def close(self):
        for s in self._servers:
            try:
                s.shutdown()
            except Exception:
                pass
        try:
            self.proxy.close()
        finally:
            self.capture.__exit__(None, None, None)
            if self.owns_upstream:
                self.upstream.stop()


class RigTestCase(unittest.TestCase):
    """Base: self.make_rig(**kw) builds a Rig in a fresh short tempdir, cleaned up."""

    def make_rig(self, **kw):
        tmp = tempfile.mkdtemp(prefix="cp-")
        self.addCleanup(shutil.rmtree, tmp, True)
        rig = Rig(tmp, **kw)
        self.addCleanup(rig.close)
        return rig

    def assertErr(self, resp, status, code):
        self.assertEqual(resp.status, status, resp.raw[:400])
        self.assertEqual(resp.json().get("error"), code, resp.raw[:400])


# --------------------------------------------------------------------- dev bao

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    assert p != 8200
    return p


class DevBao:
    """A throwaway `bao server -dev` on a random loopback port. Env is scrubbed of
    BAO_*/VAULT_*; HOME is a tempdir. Never touches /etc/openbao or port 8200."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cp-bao-"))
        self.port = free_port()
        self.token = "root-" + secrets.token_hex(16)
        self.proc = None

    @property
    def addr(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        (self.dir / "home").mkdir()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.dir / "home")}
        assert not [k for k in env if k.startswith(("BAO_", "VAULT_"))]
        self.log = open(self.dir / "bao.log", "wb")
        self.proc = subprocess.Popen(
            ["bao", "server", "-dev", f"-dev-listen-address=127.0.0.1:{self.port}",
             f"-dev-root-token-id={self.token}", "-dev-no-store-token"],
            env=env, stdout=self.log, stderr=self.log, cwd=str(self.dir))
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("bao exited: " + (self.dir / "bao.log").read_text()[-500:])
            try:
                st, _ = self.api("GET", "sys/health", token=None)
                if st == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.1)
        self.stop()
        raise RuntimeError("bao did not become healthy")

    def api(self, method, path, token="root", body=None):
        tok = self.token if token == "root" else token
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"{self.addr}/v1/{path}", data=data, method=method)
        if tok:
            req.add_header("X-Vault-Token", tok)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, (json.loads(raw) if raw else None)
            except ValueError:
                return e.code, None

    def kv_put(self, mount, path, data, token="root"):
        return self.api("POST", f"{mount}/data/{path}", token, {"data": data})

    def kv_get(self, mount, path, token="root"):
        return self.api("GET", f"{mount}/data/{path}", token)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)
        try:
            self.log.close()
        except Exception:
            pass
        shutil.rmtree(self.dir, True)


def configure_credproxy(bao):
    """Recipe wiring from the design's OpenBao naming table, policies loaded from
    the shipped HCL files. -> dict(role_id, secret_id, proxy_token, approver_token)."""
    ok = (200, 204)
    for mount in ("pantheon-creds", "pantheon-credproxy-approvals", "pantheon-other"):
        st, _ = bao.api("POST", f"sys/mounts/{mount}", body={"type": "kv", "options": {"version": "2"}})
        assert st in ok, (mount, st)
    st, _ = bao.api("POST", "sys/auth/approle", body={"type": "approle"})
    assert st in ok, st
    for name, fname in (("pantheon-credential-proxy", "credential_proxy.policy.hcl"),
                        ("pantheon-credproxy-approver", "credential_proxy.approver-policy.hcl")):
        st, _ = bao.api("PUT", f"sys/policies/acl/{name}", body={"policy": (TOOLS_DIR / fname).read_text()})
        assert st in ok, (name, st)
    st, _ = bao.api("POST", "auth/approle/role/pantheon-credential-proxy", body={
        "token_policies": "pantheon-credential-proxy", "secret_id_bound_cidrs": "127.0.0.1/32",
        "token_bound_cidrs": "127.0.0.1/32", "token_ttl": "1h", "token_max_ttl": "4h"})
    assert st in ok, st
    _, d = bao.api("GET", "auth/approle/role/pantheon-credential-proxy/role-id")
    role_id = d["data"]["role_id"]
    _, d = bao.api("POST", "auth/approle/role/pantheon-credential-proxy/secret-id", body={})
    secret_id = d["data"]["secret_id"]
    _, d = bao.api("POST", "auth/approle/login", token=None, body={"role_id": role_id, "secret_id": secret_id})
    proxy_token = d["auth"]["client_token"]
    _, d = bao.api("POST", "auth/token/create", body={"policies": ["pantheon-credproxy-approver"],
                                                       "no_default_policy": True, "ttl": "1h"})
    return {"role_id": role_id, "secret_id": secret_id, "proxy_token": proxy_token,
            "approver_token": d["auth"]["client_token"]}


def configure_agent_writer(bao):
    """T-6590 wiring: the `pantheon-creds` KV v2 mount, the shipped agent-writer and proxy
    policies, and one token for each. -> dict(agent_token, proxy_token). Idempotent on the
    mount (400 when it already exists)."""
    ok = (200, 204)
    st, _ = bao.api("POST", "sys/mounts/pantheon-creds", body={"type": "kv", "options": {"version": "2"}})
    assert st in ok or st == 400, st
    toks = {}
    for key, name, fname in (("agent_token", "pantheon-agent-credential-writer",
                              "credential_proxy.agent-writer-policy.hcl"),
                             ("proxy_token", "pantheon-credential-proxy", "credential_proxy.policy.hcl")):
        st, _ = bao.api("PUT", f"sys/policies/acl/{name}", body={"policy": (TOOLS_DIR / fname).read_text()})
        assert st in ok, (name, st)
        st, d = bao.api("POST", "auth/token/create", body={"policies": [name], "no_default_policy": True,
                                                            "ttl": "1h"})
        assert st == 200, st
        toks[key] = d["auth"]["client_token"]
    return toks
