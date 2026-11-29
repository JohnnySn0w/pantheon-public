#!/usr/bin/env python3
"""T-6521 regression tests: close the B4 credential-extraction findings (F1, F1c, F4, 4-08, 7-04, D15 step 6).

Intent: agents use credentials by reference and can never learn a value (ORG-107, T-2869). These tests were
written BEFORE the fix, by someone other than the fixer, and pin the contract ruled by HO on T-6521:

  A "hit" is any redaction pattern of the value (cp.build_patterns, which includes every 12-byte window)
  appearing in a byte the proxy would return to a seat. On a hit, on either plane (B2 proxy, B3 runner):
    * HTTP 403 with the JSON body EXACTLY {"error": "value_reflected"}; no "[REDACTED" anywhere;
    * the grant is revoked (next use: 403 lease_revoked, a lease_revoked audit record exists);
    * a notify file {event: value_reflected, seat, cred, grant_id, above_bar: True, side} with no value
      bytes and no hit position or offset;
    * re-grant for (seat, underlying credential) is never automatic: 202 "ask" even for an auto cell,
      survives restart, the admin plane cannot clear it, only a store approval turns it into a grant;
    * the revoke/quarantine is keyed on (seat, underlying credential): every grant the seat holds on that
      credential goes (incl. other templates on it); another seat's grant is untouched.
  Request side: a request carrying any window is refused the same way BEFORE any byte reaches upstream.
  B3 failures without a hit return run_failed with a fixed enum in "stderr_tail", never stderr text.
  C0 controls are stripped from B3 strings; B2 bodies stay byte-transparent.

Dev rig only: in-process proxy, test-CA TLS upstream, in-memory store, loopback non-root sshd. No real
credential, no bao, no root. Every test here fails on the pre-fix code except the pins marked "(existing
behaviour)" in their docstring.
"""
import gzip
import re
import secrets
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools import _credential_templates_testkit as tk  # noqa: E402
from tools import credential_proxy as cp  # noqa: E402
from tools import credential_template_runner as ctr  # noqa: E402
from tools import credential_template_ipc as ipc  # noqa: E402
from tools import credential_templates as ct  # noqa: E402
from tools._credential_proxy_testkit import API, RigTestCase  # noqa: E402

TOOLS = Path(__file__).resolve().parent
LEAK_HEADER = "X-Leak"
FORBIDDEN_NOTIFY_KEY_PARTS = ("offset", "pos", "index", "window", "match", "hit")
C0_NOT_TAB_NL = re.compile("[\x00-\x08\x0b-\x1f\x7f]")


def _new_secret():
    """OpenRouter-shaped: public prefix + 64 hex. Every 12-char window is transportable in a path/query/header."""
    return "sk-or-v1-" + secrets.token_hex(32)


def _mid_window(secret, start=30):
    return secret[start:start + 12]


def _values(secret):
    """Distinct long values for the other credentials, so a 1-char value never makes everything a 'hit'."""
    return {API: secret, kit.ASK: "ask-" + secrets.token_hex(20), kit.ALWAYS: "alw-" + secrets.token_hex(20),
            kit.KEY: "key-" + secrets.token_hex(20), kit.PUB: "pub-" + secrets.token_hex(20)}


def _ok_body():
    return b'{"ok":true}'


def _leaky_upstream(window, mode):
    """Honest unless the request carries X-Leak; then it reflects `window` (str) in the given plane."""
    w = window.encode()

    def behave(h, req, up):
        if req.header(LEAK_HEADER) is None:
            kit.send(h, 200, [("Content-Type", "application/json")], _ok_body())
        elif mode == "body":
            kit.send(h, 200, [("Content-Type", "text/plain")], b"error: bad token near " + w + b" (see docs)")
        elif mode == "gzip":
            kit.send(h, 200, [("Content-Type", "text/plain"), ("Content-Encoding", "gzip")],
                     gzip.compress(b"error: bad token near " + w + b" (see docs)"))
        elif mode == "header":
            kit.send(h, 200, [("Content-Type", "text/plain"), ("X-Request-Echo", window)], b"fine")
        else:
            raise AssertionError(mode)
    return behave


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_strings(k)
            yield from _walk_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk_strings(v)


class _ReflectionAsserts:
    """Shared assertions for the item-1 behaviour. Mixed into a TestCase."""

    def assert_value_reflected_response(self, r):
        self.assertEqual(r.status, 403, r.raw[:300])
        self.assertEqual(r.json(), {"error": "value_reflected"}, r.raw[:300])   # no other keys, no partial content
        self.assertNotIn(b"[REDACTED", r.raw)

    def assert_notify(self, notes, *, seat, creds, grant_id, side):
        refl = [n for n in notes if n.get("event") == "value_reflected"]
        self.assertEqual(len(refl), 1, notes)
        n = refl[0]
        self.assertEqual(n.get("seat"), seat, n)
        self.assertIn(n.get("cred"), creds, n)
        self.assertEqual(n.get("grant_id"), grant_id, n)
        self.assertIs(n.get("above_bar"), True, n)
        self.assertEqual(n.get("side"), side, n)
        for k in n:
            self.assertFalse([p for p in FORBIDDEN_NOTIFY_KEY_PARTS if p in k.lower()], (k, n))

    def assert_quarantine_then_approval(self, rig, regrant, *, finish):
        """Re-grant is never automatic, survives restart, cannot be cleared by admin, and needs an approval."""
        r = regrant()
        self.assertNotEqual(r.status, 201, r.raw[:300])
        self.assertEqual((r.status, r.json().get("decision"), r.json().get("state")), (202, "ask", "pending"),
                         r.raw[:300])
        rig.restart()                                                    # the block is persistent
        r = regrant()
        self.assertEqual((r.status, r.json().get("decision")), (202, "ask"), r.raw[:300])
        # the admin plane can only reduce authority: nothing it offers clears the block
        for method, path, body in (("GET", "/v1/grants", None), ("POST", "/v1/grants", {"cred": API, "reason": "x"}),
                                   ("POST", "/v1/revoke-credential", {"cred": API}),
                                   ("DELETE", "/v1/requests", None)):
            rig.admin(method, path, body)
        r = regrant()
        self.assertEqual((r.status, r.json().get("decision")), (202, "ask"), r.raw[:300])
        rid = r.json()["request_id"]
        rig.store.set_approval(rid, "approve")        # the store vocabulary is approve/deny (see MemoryStore)
        finish(rid)


# =====================================================================================================
# B2: the credential proxy
# =====================================================================================================

class ProxyResponseSideTests(_ReflectionAsserts, RigTestCase):
    """Items 1 and 2: a hit in anything the proxy would return gives value_reflected; never redact in place."""

    def make(self, mode="body", secret=None):
        self.secret = secret or _new_secret()
        self.window = _mid_window(self.secret)
        rig = self.make_rig(values=_values(self.secret))
        rig.upstream.behave(_leaky_upstream(self.window, mode))
        self.pats = kit.value_patterns(self.secret, "Bearer " + self.secret)
        self.gid = rig.grant_ok("alpha", API, 3600)["grant_id"]
        return rig

    def leak(self, rig, who="alpha", cred=API):
        return rig.use(who, cred=cred, headers=[(LEAK_HEADER, "1")])

    def check_full_reflection_contract(self, rig, r):
        self.assert_value_reflected_response(r)
        self.assertErr(rig.use("alpha"), 403, "lease_revoked")
        self.assertEqual([a["grant_id"] for a in rig.audit("lease_revoked")], [self.gid])
        self.assert_notify(rig.notify(), seat="alpha", creds={API}, grant_id=self.gid, side="response")
        self.assertEqual(kit.find_hits(rig.secret_blobs(), self.pats), [])    # no value bytes, no offset, anywhere

    def test_a_window_in_the_upstream_body_gets_value_reflected_and_the_grant_is_revoked(self):
        rig = self.make("body")
        self.check_full_reflection_contract(rig, self.leak(rig))

    def test_a_window_in_a_gzip_encoded_upstream_body_gets_value_reflected(self):
        rig = self.make("gzip")
        self.check_full_reflection_contract(rig, self.leak(rig))

    def test_a_window_in_an_upstream_response_header_value_gets_value_reflected(self):
        rig = self.make("header")
        self.check_full_reflection_contract(rig, self.leak(rig))

    def test_an_upstream_that_echoes_the_injected_authorization_header_gets_value_reflected(self):
        rig = self.make("body")
        rig.upstream.behave(kit.echo())
        self.check_full_reflection_contract(rig, rig.use("alpha"))

    def test_a_hit_is_never_answered_with_a_redaction_marker_or_a_partial_body(self):
        """The old behaviour: 200 with [REDACTED:cred] in place of the window. That oracle is what is closed."""
        rig = self.make("body")
        r = self.leak(rig)
        self.assertNotEqual(r.status, 200)
        self.assertNotIn(b"[REDACTED", r.raw)
        self.assertNotIn(b"bad token near", r.raw)
        self.assertNotIn(b"see docs", r.raw)

    def test_after_a_hit_regrant_is_pending_even_for_an_auto_cell_and_needs_a_store_approval(self):
        rig = self.make("body")
        self.assertEqual(rig.creds_dict[API].get("always_ask"), None)       # the cell really is auto
        self.leak(rig)

        def finish(rid):
            rig.upstream.behave(kit.static(200, [("Content-Type", "application/json")], _ok_body()))
            r = rig.poll("alpha", rid)
            self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
            self.assertEqual(rig.use("alpha").status, 200)
        self.assert_quarantine_then_approval(rig, lambda: rig.grant("alpha", API), finish=finish)

    def test_the_revoke_is_keyed_on_seat_and_credential_other_seats_and_other_credentials_keep_working(self):
        rig = self.make("body")
        rig.grant_ok("beta", API, 3600)
        rig.grant_ok("alpha", kit.KEY, 3600)
        self.assert_value_reflected_response(self.leak(rig))
        self.assertErr(rig.use("alpha"), 403, "lease_revoked")
        self.assertEqual(rig.use("beta").status, 200)                       # another seat, same credential
        self.assertEqual(rig.use("alpha", cred=kit.KEY).status, 200)        # same seat, another credential
        self.assertEqual(len([n for n in rig.notify() if n["event"] == "value_reflected"]), 1)

    def test_a_non_hit_echo_is_returned_byte_for_byte_unchanged(self):
        """(existing behaviour) The fix must not over-refuse: 11 bytes of the value is not a window."""
        rig = self.make("body")
        near = ("probe " + self.secret[:11] + " end\n").encode()
        rig.upstream.behave(lambda h, req, up: kit.send(h, 200, [("Content-Type", "text/plain")], req.body))
        r = rig.use("alpha", method="POST", body=near)
        self.assertEqual((r.status, r.body), (200, near), r.raw[:300])
        self.assertEqual(rig.use("alpha", method="POST", body=near).status, 200)     # grant still live
        self.assertEqual([n for n in rig.notify() if n["event"] == "value_reflected"], [])

    def test_b2_bodies_are_byte_transparent_an_escape_byte_passes_through_unchanged(self):
        """(existing behaviour) Only B3 strings are C0-stripped; a B2 body is opaque bytes."""
        rig = self.make("body")
        body = b"plain \x1b[31mred\x1b[0m bell\x07 nul\x00 end"
        rig.upstream.behave(kit.static(200, [("Content-Type", "application/octet-stream")], body))
        r = rig.use("alpha")
        self.assertEqual((r.status, r.body), (200, body))

    def test_no_c0_control_byte_reaches_the_seat_in_a_response_header(self):
        """The ruling says a non-hit header value with a C0 byte comes back stripped. Today the proxy refuses
        such a response outright (upstream_error), so 'stripped' cannot be observed; the property both
        behaviours share is pinned instead (existing behaviour). See the report: item 7, B2 header."""
        rig = self.make("body")
        rig.upstream.behave(kit.static(200, [("Content-Type", "text/plain"), ("X-Note", "a\x1bb\x07c")], b"fine"))
        r = rig.use("alpha")
        head = r.raw.partition(b"\r\n\r\n")[0]
        self.assertIsNone(re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", head), head)


class ProxyRequestSideTests(_ReflectionAsserts, RigTestCase):
    """Item 3: a request carrying any window is refused before a single byte reaches the upstream."""

    def make(self):
        self.secret = _new_secret()
        self.pats = kit.value_patterns(self.secret, "Bearer " + self.secret)
        rig = self.make_rig(values=_values(self.secret))
        self.gid = rig.grant_ok("alpha", API, 3600)["grant_id"]
        return rig

    def check_refused_before_upstream(self, rig, r):
        self.assert_value_reflected_response(r)
        self.assertEqual(rig.upstream.requests, [])
        self.assertEqual(rig.upstream.connections, 0)
        self.assertErr(rig.use("alpha"), 403, "lease_revoked")
        self.assertEqual(rig.upstream.requests, [])
        self.assertEqual([a["grant_id"] for a in rig.audit("lease_revoked")], [self.gid])
        self.assert_notify(rig.notify(), seat="alpha", creds={API}, grant_id=self.gid, side="request")
        self.assertEqual(kit.find_hits(rig.secret_blobs(), self.pats), [])

    def test_a_window_from_the_middle_of_the_value_in_the_body_is_refused(self):
        rig = self.make()
        w = _mid_window(self.secret, 33)
        r = rig.use("alpha", method="POST", body=f"guess-A\n{w}\nguess-B".encode())
        self.check_refused_before_upstream(rig, r)

    def test_windows_at_the_start_middle_and_end_of_the_value_are_each_refused_in_the_body(self):
        for start in (0, 30, 61):
            rig = self.make()                      # a fresh rig per position (the grant is revoked by a hit)
            r = rig.use("alpha", method="POST", body=self.secret[start:start + 12].encode())
            self.check_refused_before_upstream(rig, r)

    def test_a_window_in_the_query_string_is_refused(self):
        rig = self.make()
        r = rig.use("alpha", "/api/x?q=" + _mid_window(self.secret, 21))
        self.check_refused_before_upstream(rig, r)

    def test_a_window_in_the_path_is_refused(self):
        rig = self.make()
        r = rig.use("alpha", "/api/" + _mid_window(self.secret, 40))
        self.check_refused_before_upstream(rig, r)

    def test_a_window_in_a_forwarded_header_value_is_refused(self):
        rig = self.make()
        r = rig.use("alpha", headers=[("X-Probe", "pre " + _mid_window(self.secret, 25) + " post")])
        self.check_refused_before_upstream(rig, r)

    def test_a_request_without_a_window_is_still_forwarded(self):
        """(existing behaviour) 11 bytes of the value in every position is not a hit."""
        rig = self.make()
        near = self.secret[:11]
        r = rig.use("alpha", "/api/" + near + "?q=" + near, method="POST", headers=[("X-Probe", near)], body=near.encode())
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(len(rig.upstream.requests), 1)

    def test_after_a_request_side_hit_regrant_is_pending_and_a_store_approval_restores_use(self):
        rig = self.make()
        rig.use("alpha", method="POST", body=_mid_window(self.secret).encode())

        def finish(rid):
            r = rig.poll("alpha", rid)
            self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
            self.assertEqual(rig.use("alpha").status, 200)
        self.assert_quarantine_then_approval(rig, lambda: rig.grant("alpha", API), finish=finish)


class ProxyHardeningTests(RigTestCase):
    """Items 8, 9, 10."""

    def setUp(self):
        self.rig = self.make_rig()
        self.rig.grant_ok("alpha", API, 3600)

    # ---- item 8 (B4 4-08)
    def test_method_override_headers_in_any_case_are_never_forwarded_upstream(self):
        r = self.rig.use("alpha", headers=[("X-HTTP-Method-Override", "DELETE"), ("x-http-method", "DELETE"),
                                           ("X-METHOD-OVERRIDE", "DELETE"), ("X-Http-Method-Override", "PUT"),
                                           ("X-Keep-Me", "1")])
        self.assertEqual(r.status, 200, r.raw[:300])
        names = self.rig.upstream.requests[0].header_names()
        self.assertEqual([n for n in names if n in ("x-http-method-override", "x-http-method", "x-method-override")], [])
        self.assertIn("x-keep-me", names)                                    # not a blanket x- strip

    # ---- item 9 (B4 7-04)
    def _break_use_records(self, *, only_critical):
        """Make the 'use' append fail the way the real Auditor does: raise only when critical."""
        audit, orig, calls = self.rig.proxy.audit, self.rig.proxy.audit.write, []

        def flaky(event, **kw):
            calls.append((event, bool(kw.get("critical")), kw.get("error")))
            if event == "use":
                audit.degraded = True
                if kw.get("critical") or not only_critical:
                    raise cp.Refusal("audit_unavailable")
                return None
            return orig(event, **kw)
        audit.write = flaky
        self.addCleanup(setattr, audit, "write", orig)
        return calls

    def test_an_upstream_failure_after_the_value_was_sent_writes_a_critical_use_record(self):
        self.rig.upstream.behave(lambda h, req, up: None)         # reads the request, closes, never answers
        orig, calls = self.rig.proxy.audit.write, []

        def spy(event, **kw):
            calls.append((event, bool(kw.get("critical")), kw.get("error")))
            return orig(event, **kw)
        self.rig.proxy.audit.write = spy
        self.addCleanup(setattr, self.rig.proxy.audit, "write", orig)
        r = self.rig.use("alpha")
        self.assertEqual(self.rig.upstream.arrivals, 1)            # the value did go out
        self.assertEqual(r.status, 502, r.raw[:300])
        uses = [c for c in calls if c[0] == "use"]
        self.assertEqual(len(uses), 1, calls)
        self.assertTrue(uses[0][1], f"the use record after a send must be critical: {calls}")

    def test_when_that_use_record_cannot_be_appended_the_caller_gets_503_audit_unavailable(self):
        self.rig.upstream.behave(lambda h, req, up: None)
        self._break_use_records(only_critical=True)
        r = self.rig.use("alpha")
        self.assertEqual(self.rig.upstream.arrivals, 1)
        self.assertErr(r, 503, "audit_unavailable")

    def test_an_upstream_failure_before_the_value_is_sent_keeps_its_existing_behaviour(self):
        """(existing behaviour) A TLS failure sends no byte: 502 upstream_tls_error, use record not critical."""
        bad = kit.TLSUpstream(kit.get_pki(), cert_for=kit.WRONG_HOST)
        self.addCleanup(bad.stop)
        rig = self.make_rig(upstream=bad)
        rig.grant_ok("alpha", API, 3600)
        orig, calls = rig.proxy.audit.write, []

        def flaky(event, **kw):
            calls.append((event, bool(kw.get("critical")), kw.get("error")))
            if event == "use" and not kw.get("critical"):
                return None                                          # a failed non-critical append is swallowed
            return orig(event, **kw)
        rig.proxy.audit.write = flaky
        self.addCleanup(setattr, rig.proxy.audit, "write", orig)
        r = rig.use("alpha")
        self.assertErr(r, 502, "upstream_tls_error")
        self.assertEqual(bad.requests, [])
        uses = [c for c in calls if c[0] == "use"]
        self.assertEqual(uses, [("use", False, "upstream_tls_error")])


class InstallRecipeHardeningTests(unittest.TestCase):
    """Item 10 (B4 D15 step 6): the unit text of both install recipes carries ProtectProc and ProcSubset."""

    @staticmethod
    def _blocks(name):
        text = (TOOLS / name).read_text()
        return re.findall(r"```[^\n]*\n(.*?)```", text, re.S)

    def _unit_lines(self, name, anchor):
        blocks = [b for b in self._blocks(name) if anchor in b]
        self.assertEqual(len(blocks), 1, f"{name}: expected one unit block containing {anchor!r}")
        return [ln.strip() for ln in blocks[0].splitlines()]

    def test_the_b2_proxy_recipe_unit_has_protectproc_invisible_and_procsubset_pid(self):
        lines = self._unit_lines("credential_proxy.install-recipe.md", "[Service]")
        self.assertIn("ProtectProc=invisible", lines)
        self.assertIn("ProcSubset=pid", lines)

    def test_the_b3_templates_recipe_unit_change_has_protectproc_invisible_and_procsubset_pid(self):
        lines = self._unit_lines("credential_templates.install-recipe.md", "KillMode=control-group")
        self.assertIn("ProtectProc=invisible", lines)
        self.assertIn("ProcSubset=pid", lines)


# =====================================================================================================
# B3: the template runner
# =====================================================================================================

def _unit_run(state_dir):
    """A Run built without a proxy, store or network (as in the B4 F4 test)."""
    import time

    class _Clock:
        def time(self):
            return time.time()

        def monotonic(self):
            return time.monotonic()
    remote = types.SimpleNamespace(id="local-git", url="ssh://git@localhost:2222/srv/r.git", known_hosts="")
    tmpl = types.SimpleNamespace(kind=ct.KIND_FETCH, timeout_s=60, remote=remote)
    return ctr.Run(tmpl, {}, state_dir=state_dir, bins=None, clock=_Clock(), handle=ctr.RunHandle(),
                   run_id="x_" + "a" * 24, lease_error=lambda: None, remaining=lambda: 60.0,
                   value_source=ipc.OneShotValue(b"x"))


class TemplateReflectionTests(_ReflectionAsserts, tk.TemplateTestCase):
    """Items 4 and 5: both planes of the B3 runner."""

    n = 0

    def build(self, *templates, shims=(), branches=None, seats=("alpha",), **kw):
        self.shims = {}
        if shims:
            d = tk.new_root("cpr6521")
            self.addCleanup(tk.rmtree, d)
            kw["runner_bins"], self.shims = tk.make_shims(d, shims)
        rig = self.make_trig(branches=branches or {"main": 2}, **kw)
        self.gids = {}
        for who in seats:
            for t in templates:
                self.gids[(who, t)] = rig.grant_template_ok(who, t, 3600)["grant_id"]
        return rig

    def window(self):
        key = self.key.text
        return next(ln[i:i + 12] for ln in key.splitlines() if not ln.startswith("-----")
                    for i in range(len(ln) - 11)
                    if re.fullmatch(r"[A-Za-z0-9]{12}", ln[i:i + 12]) and ln[i:i + 12] not in self.decoy.text)

    def hook(self, body):
        hook = self.bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\n" + body)
        hook.chmod(0o755)

    def bundle_params(self, branch, *, old=False):
        TemplateReflectionTests.n += 1
        clone = tk.make_clone(self.bare, self.tmp / f"seat{TemplateReflectionTests.n}")
        base = tk.rev_parse(clone, "HEAD")
        new = tk.commit(clone)
        p = {"branch": branch, "new": new, "bundle": tk.b64(tk.make_bundle(clone, "HEAD", exclude=[base]))}
        tip = tk.remote_refs(self.bare).get(f"refs/heads/{branch}")
        if old and tip:
            p["old"] = tip
        return p

    def make_branch(self, name):
        tk.git("update-ref", f"refs/heads/{name}", self.shas["main"], cwd=self.bare)

    def drop_branch(self, name):
        tk.git("update-ref", "-d", f"refs/heads/{name}", cwd=self.bare)

    def leaks(self, rig):
        """Notify dir + audit + captured logs hold no value bytes and no window."""
        blobs = dict(tk.safe_tree_blobs(rig.notify_dir))
        if rig.audit_path.exists():
            blobs[str(rig.audit_path)] = rig.audit_path.read_bytes()
        blobs["captured-logs"] = rig.capture.text()
        return tk.hits_in(blobs, self.patterns)

    def check_reflection(self, rig, r, *, who="alpha", template, side, again):
        self.assert_value_reflected_response(r)
        self.assertEqual(tk.hits_in({"response": r.raw}, self.patterns), [])
        gid = self.gids[(who, template)]
        nxt = rig.run(who, template, again)
        self.assertEqual((nxt.status, nxt.json().get("error")), (403, "lease_revoked"), nxt.raw[:300])
        self.assertIn(gid, [a["grant_id"] for a in rig.audit("lease_revoked")])
        self.assert_notify(rig.notify(), seat=who, creds={tk.SSH_CRED}, grant_id=gid, side=side)
        self.assertEqual(self.leaks(rig), [])

    # ---- item 4: response side
    def test_a_window_in_a_returned_ref_name_gets_value_reflected(self):
        rig = self.build(tk.LS)
        self.make_branch(f"agent/{self.window()}")
        r = rig.run("alpha", tk.LS, {})
        self.check_reflection(rig, r, template=tk.LS, side="response", again={})

    def test_a_window_in_the_remote_stderr_gets_value_reflected_not_a_redacted_tail(self):
        rig = self.build(tk.PUSH_NEW)
        self.hook(f"echo 'policy says no: {self.window()} (ticket 1)' >&2\nexit 1\n")
        r = rig.run("alpha", tk.PUSH_NEW, self.bundle_params("agent/innocent-b3"))
        self.assertNotEqual(r.json().get("error"), "run_failed", r.raw[:300])
        self.check_reflection(rig, r, template=tk.PUSH_NEW, side="response", again=self.bundle_params("agent/next-ok"))

    def test_the_revoke_covers_every_template_grant_on_the_credential_and_spares_other_seats(self):
        rig = self.build(tk.LS, tk.FETCH, seats=("alpha", "beta"))
        name = f"agent/{self.window()}"
        self.make_branch(name)
        self.assert_value_reflected_response(rig.run("alpha", tk.LS, {}))
        fetch = rig.run("alpha", tk.FETCH, {"branches": ["main"], "haves": []})   # another template, same credential
        self.assertEqual((fetch.status, fetch.json().get("error")), (403, "lease_revoked"), fetch.raw[:300])
        revoked = {a["grant_id"] for a in rig.audit("lease_revoked")}
        self.assertEqual(revoked, {self.gids[("alpha", tk.LS)], self.gids[("alpha", tk.FETCH)]})
        self.drop_branch(name)
        for t in (tk.LS, tk.FETCH):
            self.assertIn(rig.run("beta", t, {} if t == tk.LS else {"branches": ["main"], "haves": []}).status, (200,))

    def test_after_a_hit_template_regrant_is_pending_survives_restart_and_needs_a_store_approval(self):
        rig = self.build(tk.LS, tk.FETCH)
        name = f"agent/{self.window()}"
        self.make_branch(name)
        self.assert_value_reflected_response(rig.run("alpha", tk.LS, {}))
        self.drop_branch(name)
        for t in (tk.LS, tk.FETCH):                                  # quarantine is per credential, not per template
            r = rig.grant_template("alpha", t, 3600)
            self.assertEqual((r.status, r.json().get("decision")), (202, "ask"), r.raw[:300])

        def finish(rid):
            r = rig.poll("alpha", rid)
            self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
            self.assertEqual(rig.run("alpha", tk.LS, {}).status, 200)
        self.assert_quarantine_then_approval(rig, lambda: rig.grant_template("alpha", tk.LS, 3600), finish=finish)

    # ---- item 5: request side
    def test_a_push_whose_branch_carries_a_window_is_refused_before_any_child_or_remote_contact(self):
        rig = self.build(tk.PUSH_NEW, shims=("git", "ssh_agent", "ssh_add"))
        params = self.bundle_params(f"agent/{self.window()}")
        self.remote.reset_log()
        r = rig.run("alpha", tk.PUSH_NEW, params)
        self.check_reflection(rig, r, template=tk.PUSH_NEW, side="request", again=self.bundle_params("agent/next-ok"))
        self.assertEqual(self.remote.recv_entries(), [])
        for name in ("git", "ssh_agent", "ssh_add"):
            self.assertEqual(self.shims[name].calls(), [], name)

    def test_a_fetch_whose_branches_carry_a_window_is_refused_before_any_child_or_remote_contact(self):
        rig = self.build(tk.FETCH, shims=("git", "ssh_agent", "ssh_add"))
        r = rig.run("alpha", tk.FETCH, {"branches": ["main", f"agent/{self.window()}"], "haves": []})
        self.check_reflection(rig, r, template=tk.FETCH, side="request", again={"branches": ["main"], "haves": []})
        self.assertEqual(self.remote.recv_entries(), [])
        for name in ("git", "ssh_agent", "ssh_add"):
            self.assertEqual(self.shims[name].calls(), [], name)


class TemplateFailureTests(tk.TemplateTestCase):
    """Items 6 and 7: failures without a hit return a fixed enum, never stderr text; C0 never reaches a seat."""

    n = 0
    ENUM = {"host_key_mismatch", "auth_refused", "remote_rejected", "connection_failed", "other"}

    def build(self, *templates, **kw):
        rig = self.make_trig(**kw)
        for t in templates:
            rig.grant_template_ok("alpha", t, 3600)
        return rig

    def bundle_params(self, branch):
        TemplateFailureTests.n += 1
        clone = tk.make_clone(self.bare, self.tmp / f"seat{TemplateFailureTests.n}")
        base = tk.rev_parse(clone, "HEAD")
        new = tk.commit(clone)
        return {"branch": branch, "new": new, "bundle": tk.b64(tk.make_bundle(clone, "HEAD", exclude=[base]))}

    def hook(self, body):
        hook = self.bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\n" + body)
        hook.chmod(0o755)

    def test_failure_reasons_is_exactly_the_five_member_enum(self):
        self.assertEqual(set(getattr(ctr, "FAILURE_REASONS", ())), self.ENUM)

    def test_a_pinned_host_key_mismatch_is_run_failed_with_the_host_key_mismatch_reason(self):
        rig = self.build(tk.LS, pin="bad")
        r = rig.run("alpha", tk.LS, {})
        self.assertEqual((r.status, r.json().get("error")), (502, "run_failed"), r.raw[:300])
        self.assertEqual(r.json().get("stderr_tail"), "host_key_mismatch", r.raw[:300])
        self.assertNotIn(b"Host key verification", r.raw)
        self.assertNotIn(b"[REDACTED", r.raw)

    def test_a_pre_receive_rejection_is_remote_rejected_and_neither_hook_text_nor_branch_name_comes_back(self):
        rig = self.build(tk.PUSH_NEW)
        self.hook("echo 'rejected by policy' >&2\nexit 1\n")
        branch = "agent/zz-seat-chosen-name"
        r = rig.run("alpha", tk.PUSH_NEW, self.bundle_params(branch))
        self.assertEqual((r.status, r.json().get("error")), (502, "run_failed"), r.raw[:300])
        self.assertIn("stderr_tail", r.json())
        self.assertEqual(r.json()["stderr_tail"], "remote_rejected", r.raw[:300])
        self.assertIn(r.json()["stderr_tail"], getattr(ctr, "FAILURE_REASONS", ()))
        self.assertNotIn(b"rejected by policy", r.raw)
        self.assertNotIn(branch.encode(), r.raw)
        self.assertNotIn(b"[REDACTED", r.raw)

    def test_the_tail_unit_strips_c0_controls_and_del_but_keeps_tab_and_newline(self):
        tmp = Path(tempfile.mkdtemp(prefix="t6521-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, tmp, True)
        tail = _unit_run(tmp)._tail(b"remote: \x1b[2J\x1b]0;title\x07\x1b[31mred\x1b[0m\r\nfatal:\tx\x7f\x00\n")
        self.assertIsNone(C0_NOT_TAB_NL.search(tail), repr(tail))
        self.assertIn("\n", tail)
        self.assertIn("\t", tail)

    def test_no_string_returned_by_a_failed_run_carries_a_c0_control(self):
        rig = self.build(tk.PUSH_NEW)
        self.hook("printf 'note \\033[2J\\033]0;title\\007\\033[31mred\\033[0m\\000\\177\\n' >&2\nexit 1\n")
        r = rig.run("alpha", tk.PUSH_NEW, self.bundle_params("agent/c0-probe"))
        self.assertEqual((r.status, r.json().get("error")), (502, "run_failed"), r.raw[:300])
        for s in _walk_strings(r.json()):
            self.assertIsNone(C0_NOT_TAB_NL.search(s), repr(s))
        self.assertIsNone(re.search(rb"\\u00(0[0-8b-f]|1[0-9a-f]|7f)", r.raw), r.raw[:300])


if __name__ == "__main__":
    unittest.main()
