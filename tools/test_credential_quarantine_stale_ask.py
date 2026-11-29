#!/usr/bin/env python3
"""T-6537 regression tests: a reflection hit voids the seat's pending asks on that credential.

Intent: agents never learn a credential value (ORG-107, T-2869). After a hit, a seat may regain a grant on
that credential ONLY through the operator's approval of an ask filed AFTER the hit. A pre-hit ask, for the
credential itself or for any template backed by it, must never turn into a grant:
  * layer 1: _on_reflection moves every pending ask of (seat, underlying credential) to the terminal state
    "expired", audits request_expired with reason value_reflected, and names the ids in the value_reflected
    audit record and notify (ids only, no value bytes);
  * layer 2 (backstop): _try_resolve refuses to mint for a pre-hit ask of a quarantined (seat, credential),
    whatever the decision.

Dev rig only: in-process proxy, in-memory store, loopback non-root sshd for the template plane.
"""
import json
import re
import sys
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools import credential_proxy as cp  # noqa: E402
from tools import _credential_templates_testkit as tk  # noqa: E402
from tools._credential_proxy_testkit import RigTestCase  # noqa: E402

UID = kit.UIDS


def _reflect(rig, seat, under):
    """Drive the single reflection reaction directly (a pending ask and a live grant on one credential cannot
    coexist through the API for the cred plane, so the hit is injected here)."""
    rig.clock.advance(5)
    rig.proxy._on_reflection(seat=seat, uid=UID[seat], pid=None, under=under, grant=None, side="response",
                             plane="b2")
    rig.clock.advance(5)


class _Asserts:
    def ask(self, rig, who, cred):
        r = rig.grant(who, cred, 600)
        self.assertEqual((r.status, r.json().get("decision"), r.json().get("state")), (202, "ask", "pending"),
                         r.raw[:300])
        return r.json()["request_id"]

    def assert_voided(self, rig, who, rid):
        r = rig.poll(who, rid)
        self.assertEqual((r.status, r.json().get("state")), (200, "expired"), r.raw[:300])
        self.assertNotIn("grant_id", r.json())

    def assert_no_grant_minted_for(self, rig, rid):
        self.assertEqual([a for a in rig.audit("grant_issued") if a.get("request_id") == rid], [])
        self.assertEqual([a for a in rig.audit("approval_granted") if a.get("request_id") == rid], [])


class CredPlaneStaleAskTests(_Asserts, RigTestCase):
    def test_a_pre_hit_cred_ask_approved_after_the_hit_mints_no_grant(self):
        rig = self.make_rig()
        rid = self.ask(rig, "alpha", kit.ALWAYS)
        _reflect(rig, "alpha", kit.ALWAYS)
        rig.store.set_approval(rid, "approve")
        self.assert_voided(rig, "alpha", rid)
        self.assert_no_grant_minted_for(rig, rid)
        self.assertEqual(rig.admin("GET", "/v1/grants").json().get("grants", []), [])
        self.assertIn(("alpha", kit.ALWAYS), rig.proxy._quarantine)
        r = rig.use("alpha", cred=kit.ALWAYS)
        self.assertNotEqual(r.status, 200, r.raw[:300])

    def test_the_void_is_audited_with_a_reason_and_the_ids_ride_the_audit_and_notify_without_value_bytes(self):
        rig = self.make_rig()
        rid = self.ask(rig, "alpha", kit.ALWAYS)
        _reflect(rig, "alpha", kit.ALWAYS)
        exp = [a for a in rig.audit("request_expired") if a.get("request_id") == rid]
        self.assertEqual([a.get("reason") for a in exp], ["value_reflected"], exp)
        refl = rig.audit("value_reflected")
        self.assertEqual(len(refl), 1)
        self.assertEqual(refl[0].get("voided_request_ids"), [rid], refl[0])
        notes = [n for n in rig.notify() if n.get("event") == "value_reflected"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].get("voided_request_ids"), [rid], notes[0])
        pats = kit.value_patterns(kit.VALUE + "-always", "Bearer " + kit.VALUE + "-always")
        self.assertEqual(kit.find_hits(rig.secret_blobs(), pats), [])

    def test_a_post_hit_ask_gets_a_fresh_request_id_and_operators_approval_lifts_and_grants(self):
        rig = self.make_rig()
        old = self.ask(rig, "alpha", kit.ALWAYS)
        _reflect(rig, "alpha", kit.ALWAYS)
        new = self.ask(rig, "alpha", kit.ALWAYS)
        self.assertNotEqual(new, old)                                   # the voided id is never reused
        rig.store.set_approval(new, "approve")
        r = rig.poll("alpha", new)
        self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
        self.assertTrue(r.json().get("grant_id"))
        self.assertNotIn(("alpha", kit.ALWAYS), rig.proxy._quarantine)
        self.assert_voided(rig, "alpha", old)

    def test_another_seats_pending_ask_on_the_same_credential_is_untouched(self):
        rig = self.make_rig()
        mine = self.ask(rig, "alpha", kit.ALWAYS)
        theirs = self.ask(rig, "beta", kit.ALWAYS)
        _reflect(rig, "alpha", kit.ALWAYS)
        r = rig.poll("beta", theirs)
        self.assertEqual((r.status, r.json().get("state")), (200, "pending"), r.raw[:300])
        rig.store.set_approval(theirs, "approve")
        r = rig.poll("beta", theirs)
        self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
        self.assert_voided(rig, "alpha", mine)
        self.assertEqual(rig.audit("value_reflected")[0].get("voided_request_ids"), [mine])

    def test_the_same_seats_pending_ask_on_a_different_credential_is_untouched(self):
        rig = self.make_rig()
        mine = self.ask(rig, "alpha", kit.ALWAYS)
        other = self.ask(rig, "alpha", kit.ASK)
        _reflect(rig, "alpha", kit.ALWAYS)
        r = rig.poll("alpha", other)
        self.assertEqual((r.status, r.json().get("state")), (200, "pending"), r.raw[:300])
        rig.store.set_approval(other, "approve")
        r = rig.poll("alpha", other)
        self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
        self.assert_voided(rig, "alpha", mine)

    def test_backstop_a_pre_hit_pending_that_bypassed_the_void_is_refused_at_resolve_after_restart(self):
        rig = self.make_rig()
        rid = self.ask(rig, "alpha", kit.ALWAYS)
        rig.clock.advance(5)
        with rig.proxy._lock:                       # a quarantine without the void: restart / race window
            rig.proxy._quarantine[("alpha", kit.ALWAYS)] = rig.clock.time()
            rig.proxy._persist()
        rig.clock.advance(5)
        rig.restart()
        rig.store.set_approval(rid, "approve")
        self.assert_voided(rig, "alpha", rid)
        self.assert_no_grant_minted_for(rig, rid)
        self.assertIn(("alpha", kit.ALWAYS), rig.proxy._quarantine)     # a stale approval lifts nothing
        self.assertEqual([a.get("reason") for a in rig.audit("request_expired")], ["value_reflected"])

    def test_backstop_refuses_a_stale_deny_too_and_is_terminal(self):
        rig = self.make_rig()
        rid = self.ask(rig, "alpha", kit.ALWAYS)
        rig.clock.advance(5)
        with rig.proxy._lock:
            rig.proxy._quarantine[("alpha", kit.ALWAYS)] = rig.clock.time()
        rig.clock.advance(5)
        rig.store.set_approval(rid, "deny")
        self.assert_voided(rig, "alpha", rid)
        self.assert_voided(rig, "alpha", rid)                           # stays terminal on re-poll


    def test_the_quarantine_and_the_voids_are_persisted_together(self):
        """Atomicity pin: no persist during the hit holds the quarantine with a still-pending ask on the pair,
        and the files on disk after it carry both."""
        rig = self.make_rig()
        rid = self.ask(rig, "alpha", kit.ALWAYS)
        p = rig.proxy
        p._new_grant("alpha", UID["alpha"], kit.ALWAYS, 600, "operator", None, "pin")   # so the hit revokes (persists)
        snaps, orig = [], p._persist

        def spy():
            with p._lock:
                snaps.append((("alpha", kit.ALWAYS) in p._quarantine,
                              [r.request_id for r in p._requests.values() if r.state == "pending"]))
            orig()
        p._persist = spy
        _reflect(rig, "alpha", kit.ALWAYS)
        p._persist = orig
        self.assertTrue(snaps)
        for quarantined, pending in snaps:
            self.assertFalse(quarantined and rid in pending, snaps)
        grants = json.loads((rig.state_dir / "grants.json").read_text())
        reqs = json.loads((rig.state_dir / "requests.json").read_text())
        self.assertIn(["alpha", kit.ALWAYS], [[q["seat"], q["cred"]] for q in grants["quarantine"]])
        self.assertEqual([r["state"] for r in reqs["requests"] if r["request_id"] == rid], ["expired"])

    def test_an_expired_unswept_grant_and_a_live_grant_land_in_one_reflection_snapshot(self):
        """T-6540: expiry detection inside the batch must not persist before the live sibling is revoked."""
        rig = self.make_rig()
        p = rig.proxy
        expired = p._new_grant("alpha", UID["alpha"], kit.ALWAYS, 1, "operator", None, "expired")
        rig.clock.advance(2)
        live = p._new_grant("alpha", UID["alpha"], kit.ALWAYS, 600, "operator", None, "live")
        snapshots, original = [], p._persist

        def spy():
            with p._lock:
                snapshots.append({g.grant_id: g.ended for g in p._grants.values()
                                  if g.seat == "alpha" and g.cred == kit.ALWAYS})
            original()

        p._persist = spy
        _reflect(rig, "alpha", kit.ALWAYS)
        p._persist = original
        self.assertEqual(len(snapshots), 1, snapshots)
        self.assertEqual(snapshots[0], {expired.grant_id: "expired", live.grant_id: "revoked"})

    def test_hit_path_audit_programming_errors_are_not_swallowed(self):
        for event in ("request_expired", "value_reflected"):
            with self.subTest(event=event):
                rig = self.make_rig()
                if event == "request_expired":
                    self.ask(rig, "alpha", kit.ALWAYS)
                original = rig.proxy.audit.write

                def unknown_field(name, **fields):
                    if name == event:
                        fields["t6539_unknown_field"] = True
                    return original(name, **fields)

                rig.proxy.audit.write = unknown_field
                with self.assertRaisesRegex(TypeError, "unknown audit field"):
                    _reflect(rig, "alpha", kit.ALWAYS)
                self.assertIn(("alpha", kit.ALWAYS), rig.proxy._quarantine)
                state = json.loads((rig.state_dir / "grants.json").read_text())
                self.assertIn(["alpha", kit.ALWAYS],
                              [[q["seat"], q["cred"]] for q in state["quarantine"]])
                if event == "request_expired":
                    requests = json.loads((rig.state_dir / "requests.json").read_text())["requests"]
                    self.assertEqual([r["state"] for r in requests], ["expired"])
                # P1: the above-bar notify still reaches the human while the error propagates.
                notes = [n for n in rig.notify() if n.get("event") == "value_reflected"]
                self.assertEqual(len(notes), 1, rig.notify())

    def test_revoking_a_wall_expired_unswept_grant_persists_its_expiry(self):
        """T-6539: _revoke on a grant that expired but was never swept ends it as expired; that must reach disk
        (not_found for the caller, but a restart must not restore the grant live), on both routes."""
        for route in ("seat", "admin"):
            with self.subTest(route=route):
                rig = self.make_rig()
                p = rig.proxy
                g = p._new_grant("alpha", UID["alpha"], kit.ALWAYS, 1, "operator", None, "expiring")
                on_disk = lambda: json.loads((rig.state_dir / "grants.json").read_text())
                self.assertIn(g.grant_id, json.dumps(on_disk()))
                rig.clock.advance(5)
                if route == "seat":
                    r = rig.ctl("alpha", "DELETE", f"/v1/grants/{g.grant_id}")
                else:
                    r = rig.admin("DELETE", f"/v1/grants/{g.grant_id}")
                self.assertEqual(r.status, 404, r.raw[:300])
                self.assertEqual(g.ended, "expired")
                self.assertNotIn(g.grant_id, json.dumps(on_disk()))

    def test_hit_path_audit_refusals_remain_best_effort(self):
        for event in ("request_expired", "value_reflected"):
            with self.subTest(event=event):
                rig = self.make_rig()
                rid = self.ask(rig, "alpha", kit.ALWAYS) if event == "request_expired" else None
                original = rig.proxy.audit.write

                def unavailable(name, **fields):
                    if name == event:
                        raise cp.Refusal("audit_unavailable")
                    return original(name, **fields)

                rig.proxy.audit.write = unavailable
                _reflect(rig, "alpha", kit.ALWAYS)
                self.assertIn(("alpha", kit.ALWAYS), rig.proxy._quarantine)
                if rid is not None:
                    self.assertEqual(rig.proxy._requests[rid].state, "expired")

    def test_a_hit_landing_inside_grant_create_never_leaves_a_live_auto_grant(self):
        """The quarantine read and the mint are one critical section. A hit fired from another thread while
        grant-create is between its checks (on the credential's max_ttl_s read) must end with the pair
        quarantined and NO live grant: before T-6537 the stale 'auto' cell minted a live grant after the hit."""
        import threading
        rig = self.make_rig()
        r = rig.grant("alpha", kit.API, 600)
        self.assertEqual((r.status, r.json().get("decision")), (201, "auto"), r.raw[:200])
        p = rig.proxy
        orig_subject, hits = p._subject, []

        class _Cred:
            def __init__(self, c):
                self._c = c

            def __getattr__(self, name):
                return getattr(self._c, name)

            @property
            def max_ttl_s(self):
                if not hits:
                    t = threading.Thread(target=lambda: p._on_reflection(
                        seat="alpha", uid=UID["alpha"], pid=None, under=kit.API, grant=None,
                        side="response", plane="b2"))
                    hits.append(t)
                    t.start()
                    t.join(1.0)          # the old code released its lock here, so the hit completes in the gap
                return self._c.max_ttl_s
        p._subject = lambda ref: (lambda c: _Cred(c) if c is not None else None)(orig_subject(ref))
        rig.grant("alpha", kit.API, 600)
        p._subject = orig_subject
        for t in hits:
            t.join(10)
        self.assertIn(("alpha", kit.API), p._quarantine)
        self.assertEqual(rig.admin("GET", "/v1/grants").json().get("grants", []), [])


class TemplatePlaneStaleAskTests(_Asserts, tk.TemplateTestCase):
    """The ask that goes stale is for a different template (PUSH_PUB, an ask cell) on the hit's credential."""

    def window(self):
        key = self.key.text
        return next(ln[i:i + 12] for ln in key.splitlines() if not ln.startswith("-----")
                    for i in range(len(ln) - 11)
                    if re.fullmatch(r"[A-Za-z0-9]{12}", ln[i:i + 12]) and ln[i:i + 12] not in self.decoy.text)

    def hit(self, rig):
        """A real response-side hit through the LS template grant."""
        rig.clock.advance(5)
        name = f"agent/{self.window()}"
        tk.git("update-ref", f"refs/heads/{name}", self.shas["main"], cwd=self.bare)
        r = rig.run("alpha", tk.LS, {})
        tk.git("update-ref", "-d", f"refs/heads/{name}", cwd=self.bare)
        self.assertEqual((r.status, r.json()), (403, {"error": "value_reflected"}), r.raw[:300])
        rig.clock.advance(5)

    def setup_rig(self):
        rig = self.make_trig(branches={"main": 2})
        rig.grant_template_ok("alpha", tk.LS, 3600)
        r = rig.grant_template("alpha", tk.PUSH_PUB, 600)
        self.assertEqual((r.status, r.json().get("state")), (202, "pending"), r.raw[:300])
        return rig, r.json()["request_id"]

    def test_a_pre_hit_ask_for_a_second_template_on_the_credential_mints_no_grant(self):
        rig, rid = self.setup_rig()
        self.hit(rig)
        rig.store.set_approval(rid, "approve")
        self.assert_voided(rig, "alpha", rid)
        self.assert_no_grant_minted_for(rig, rid)
        r = rig.run("alpha", tk.PUSH_PUB, {"branch": "agent/x", "new": "0" * 40, "bundle": ""})
        self.assertNotEqual(r.status, 200, r.raw[:300])
        self.assertEqual(rig.run("alpha", tk.LS, {}).json().get("error"), "lease_revoked")
        self.assertIn(rid, rig.audit("value_reflected")[0].get("voided_request_ids"))
        notes = [n for n in rig.notify() if n.get("event") == "value_reflected"]
        self.assertEqual(notes[0].get("voided_request_ids"), [rid], notes)
        blobs = dict(tk.safe_tree_blobs(rig.notify_dir))
        blobs[str(rig.audit_path)] = rig.audit_path.read_bytes()
        self.assertEqual(tk.hits_in(blobs, self.patterns), [])

    def test_a_post_hit_template_ask_gets_a_fresh_id_and_operators_approval_lifts_and_grants(self):
        rig, old = self.setup_rig()
        self.hit(rig)
        r = rig.grant_template("alpha", tk.PUSH_PUB, 600)
        self.assertEqual((r.status, r.json().get("state")), (202, "pending"), r.raw[:300])
        new = r.json()["request_id"]
        self.assertNotEqual(new, old)
        rig.store.set_approval(new, "approve")
        r = rig.poll("alpha", new)
        self.assertEqual((r.status, r.json().get("state")), (200, "approved"), r.raw[:300])
        self.assertNotIn(("alpha", tk.SSH_CRED), rig.proxy._quarantine)
        self.assert_voided(rig, "alpha", old)


if __name__ == "__main__":
    unittest.main()
