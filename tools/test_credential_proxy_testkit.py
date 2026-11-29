#!/usr/bin/env python3
"""Self-check for tools/_credential_proxy_testkit.py (T-6402).

A contract suite is only as good as its fixtures, so these prove the fixtures work
on their own, before tools/credential_proxy.py exists. Plain unittest.
"""
import gzip
import http.client
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as kit  # noqa: E402


def _https_get(up, host, path="/x", headers=None, ctx=None):
    ctx = ctx or kit.get_pki().client_context()
    raw = socket.create_connection(("127.0.0.1", up.port), timeout=10)
    tls = ctx.wrap_socket(raw, server_hostname=host)
    c = http.client.HTTPConnection("x")
    c.sock = tls
    c.request("GET", path, headers=headers or {})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


class PKITests(unittest.TestCase):
    def test_leaf_verifies_against_good_ca_only(self):
        pki = kit.get_pki()
        up = kit.TLSUpstream(pki)
        self.addCleanup(up.stop)
        st, _, body = _https_get(up, kit.ALLOWED_HOST)
        self.assertEqual((st, body), (200, b'{"ok":true}'))
        with self.assertRaises(ssl.SSLCertVerificationError):
            _https_get(up, kit.ALLOWED_HOST, ctx=pki.client_context("rogue"))

    def test_hostname_mismatch_fails_and_upstream_sees_no_request(self):
        up = kit.TLSUpstream(kit.get_pki(), cert_for=kit.WRONG_HOST)
        self.addCleanup(up.stop)
        with self.assertRaises(ssl.SSLCertVerificationError):
            _https_get(up, kit.ALLOWED_HOST)
        self.assertEqual(up.requests, [])

    def test_client_context_is_strict(self):
        ctx = kit.get_pki().client_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


class UpstreamTests(unittest.TestCase):
    def setUp(self):
        self.up = kit.TLSUpstream(kit.get_pki())
        self.addCleanup(self.up.stop)

    def test_records_requests_and_sni(self):
        _https_get(self.up, kit.ALLOWED_HOST, "/p?q=1", {"X-A": "1"})
        r = self.up.requests[0]
        self.assertEqual((r.method, r.target, r.header("x-a")), ("GET", "/p?q=1", "1"))
        self.assertEqual(self.up.sni[-1], kit.ALLOWED_HOST)

    def test_echo_reflects_in_body_and_headers(self):
        self.up.behave(kit.echo())
        _, hdrs, body = _https_get(self.up, kit.ALLOWED_HOST, headers={"Authorization": "Bearer " + kit.VALUE})
        self.assertIn(kit.VALUE.encode(), body)
        self.assertIn("Set-Cookie", hdrs)
        self.assertIn("Proxy-Authorization", hdrs)

    def test_compressed_variants(self):
        for kind, dec in (("gzip", gzip.decompress), ("deflate", zlib.decompress)):
            self.up.behave(kit.encoded_echo(kind))
            _, hdrs, body = _https_get(self.up, kit.ALLOWED_HOST, headers={"Authorization": "Bearer v"})
            self.assertEqual(hdrs["Content-Encoding"], kind)
            self.assertIn(b"Authorization: Bearer v", dec(body))
        self.up.behave(kit.encoded_echo("br"))
        _, hdrs, _ = _https_get(self.up, kit.ALLOWED_HOST)
        self.assertEqual(hdrs["Content-Encoding"], "br")

    def test_redirect_and_set_cookie(self):
        self.up.behave(kit.redirect("https://elsewhere.test/x"))
        st, hdrs, _ = _https_get(self.up, kit.ALLOWED_HOST)
        self.assertEqual((st, hdrs["Location"]), (302, "https://elsewhere.test/x"))

    def test_block_on_releases(self):
        ev = threading.Event()
        self.up.behave(kit.block_on(ev, b"MARK"))
        out = []
        t = threading.Thread(target=lambda: out.append(_https_get(self.up, kit.ALLOWED_HOST)))
        t.start()
        self.assertTrue(self.up.wait_arrivals(1, 5))
        self.assertEqual(out, [])
        ev.set()
        t.join(10)
        self.assertEqual(out[0][2], b"MARK")


class ClientTests(unittest.TestCase):
    def test_uhttp_roundtrip_over_unix_socket(self):
        d = tempfile.mkdtemp(prefix="cp-kit-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "s.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(1)
        self.addCleanup(srv.close)
        seen = []

        def serve():
            c, _ = srv.accept()
            seen.append(c.recv(65536))
            c.sendall(b'HTTP/1.1 201 Created\r\nX-A: b\r\nConnection: close\r\n\r\n{"error":"x"}')
            c.close()
        threading.Thread(target=serve, daemon=True).start()
        r = kit.uhttp(path, "POST", "/v1/x", [("X-K", "v")], b"hi", host="h.test")
        self.assertEqual((r.status, r.header("x-a"), r.json()), (201, "b", {"error": "x"}))
        self.assertTrue(seen[0].startswith(b"POST /v1/x HTTP/1.1\r\nHost: h.test\r\nX-K: v\r\nContent-Length: 2\r\n"))


class SmallPiecesTests(unittest.TestCase):
    def test_fake_clock_wall_step_leaves_monotonic(self):
        c = kit.FakeClock()
        c.advance(10)
        c.step_wall(-100)
        self.assertEqual((c.time(), c.monotonic()), (kit.T0 - 90, 1010.0))

    def test_iso_roundtrip(self):
        self.assertEqual(kit.parse_iso(kit.iso(kit.T0)), kit.T0)
        self.assertRegex(kit.iso(kit.T0), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_resolvers(self):
        r = kit.DictResolver({"a.test": ["1.2.3.4"]})
        self.assertEqual(r("a.test", 443), ["1.2.3.4"])
        self.assertEqual(r.calls, [("a.test", 443)])
        ch = kit.ChangingResolver(["127.0.0.1"], ["127.0.0.2"])
        self.assertEqual((ch("h", 1), ch("h", 1)), (["127.0.0.1"], ["127.0.0.2"]))

    def test_value_patterns_cover_forms_and_find_hits(self):
        pats = kit.value_patterns()
        self.assertIn(kit.VALUE, pats)
        self.assertIn("Bearer " + kit.VALUE, pats)
        self.assertTrue(any(len(p) == 12 for p in pats))
        self.assertEqual(kit.find_hits({"a": b"nothing here"}, pats), [])
        self.assertTrue(kit.find_hits({"a": ("x" + kit.VALUE[2:14]).encode()}, pats))

    def test_log_capture_sees_stderr_and_logging(self):
        import logging
        with kit.LogCapture() as cap:
            print("to-stderr", file=sys.stderr)
            logging.getLogger("x").warning("via-logging")
        self.assertIn("to-stderr", cap.text())
        self.assertIn("via-logging", cap.text())


@unittest.skipUnless(shutil.which("bao"), "bao CLI not installed")
class DevBaoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bao = kit.DevBao().start()
        cls.wiring = kit.configure_credproxy(cls.bao)

    @classmethod
    def tearDownClass(cls):
        cls.bao.stop()

    def test_not_the_system_instance(self):
        self.assertNotEqual(self.bao.port, 8200)

    def test_proxy_token_reads_but_cannot_write_or_list(self):
        b, w = self.bao, self.wiring
        self.assertEqual(b.kv_put("pantheon-creds", "svc/api", {"value": "v1"})[0], 200)
        st, d = b.kv_get("pantheon-creds", "svc/api", w["proxy_token"])
        self.assertEqual((st, d["data"]["data"]["value"]), (200, "v1"))
        self.assertEqual(b.kv_put("pantheon-credproxy-approvals", "r_1", {"decision": "approve"},
                                  w["proxy_token"])[0], 403)
        self.assertEqual(b.api("GET", "pantheon-creds/metadata/?list=true", w["proxy_token"])[0], 403)

    def test_approver_token_can_write_approvals(self):
        st, _ = self.bao.kv_put("pantheon-credproxy-approvals", "r_2", {"decision": "deny"},
                                self.wiring["approver_token"])
        self.assertEqual(st, 200)


if __name__ == "__main__":
    unittest.main()
