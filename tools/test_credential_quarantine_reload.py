#!/usr/bin/env python3
"""T-6540 regression tests: a restart never revives a pre-hit grant on a quarantined (seat, credential).

Intent: agents never learn a credential value (ORG-107, T-2869). Revokes in _on_reflection used to persist one
at a time, so a crash between two of them left the quarantine on disk beside a still-live grant. Two layers:
  * source: _on_reflection ends every matching grant in memory and persists ONCE (the quarantine, the voids
    and the revokes land in one snapshot);
  * backstop: _load_state revokes every live grant of a quarantined (seat, underlying credential) issued
    BEFORE the hit epoch (audit lease_revoked, reason value_reflected_reload). A grant issued at or after the
    epoch came from a post-hit approval and survives; equal epochs count as post-hit, the same rule as the
    resolve and lift tests in _try_resolve.

Dev rig only: in-process proxy, in-memory store, loopback non-root sshd for the template plane.
"""
import json
import sys
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools import _credential_templates_testkit as tk  # noqa: E402
from tools._credential_proxy_testkit import RigTestCase  # noqa: E402

UID = kit.UIDS


def _hit(rig, seat, under):
    rig.clock.advance(5)
    rig.proxy._on_reflection(seat=seat, uid=UID[seat], pid=None, under=under, grant=None, side="response",
                             plane="b2")
    rig.clock.advance(5)


def _quarantine_only(rig, seat, under):
    """The crash window: the quarantine is on disk, the grants are not revoked."""
    rig.clock.advance(5)
    with rig.proxy._lock:
        rig.proxy._quarantine[(seat, under)] = rig.clock.time()
        rig.proxy._persist()
    rig.clock.advance(5)


def _grant(rig, seat, cred):
    return rig.proxy._new_grant(seat, UID[seat], cred, 600, "operator", None, "T-6540")


def _persisted_grants(rig):
    return json.loads((rig.state_dir / "grants.json").read_text())


class CredPlaneReloadTests(RigTestCase):
    def live_ids(self, rig, seat=None):
        return sorted(g["grant_id"] for g in rig.admin("GET", "/v1/grants").json().get("grants", [])
                      if seat is None or g.get("seat") == seat)

    def test_a_pre_hit_grant_is_revoked_on_restart_and_audited(self):
        rig = self.make_rig()
        g = _grant(rig, "alpha", kit.ALWAYS)
        _quarantine_only(rig, "alpha", kit.ALWAYS)
        rig.restart()
        self.assertEqual(self.live_ids(rig), [])
        self.assertNotEqual(rig.use("alpha", cred=kit.ALWAYS).status, 200)
        rec = [a for a in rig.audit("lease_revoked") if a.get("grant_id") == g.grant_id]
        self.assertEqual([a.get("reason") for a in rec], ["value_reflected_reload"], rec)
        self.assertIn(("alpha", kit.ALWAYS), rig.proxy._quarantine)
        pats = kit.value_patterns(kit.VALUE + "-always", "Bearer " + kit.VALUE + "-always")
        self.assertEqual(kit.find_hits(rig.secret_blobs(), pats), [])

    def test_the_revoke_is_persisted_so_a_second_restart_stays_revoked_and_quiet(self):
        rig = self.make_rig()
        g = _grant(rig, "alpha", kit.ALWAYS)
        _quarantine_only(rig, "alpha", kit.ALWAYS)
        rig.restart()
        rows = [r for r in _persisted_grants(rig)["grants"] if r["grant_id"] == g.grant_id]
        self.assertTrue(all(r.get("revoked_at") for r in rows), rows)    # persisted revoked (or pruned), never live
        rig.restart()
        self.assertEqual(self.live_ids(rig), [])
        self.assertEqual(len([a for a in rig.audit("lease_revoked") if a.get("grant_id") == g.grant_id]), 1)

    def test_a_post_hit_operator_grant_survives_restart(self):
        rig = self.make_rig()
        _grant(rig, "alpha", kit.ALWAYS)
        _hit(rig, "alpha", kit.ALWAYS)
        new = _grant(rig, "alpha", kit.ALWAYS)       # issued after the hit epoch
        rig.restart()
        self.assertEqual(self.live_ids(rig, "alpha"), [new.grant_id])

    def test_a_grant_issued_at_the_hit_epoch_counts_as_post_hit(self):
        rig = self.make_rig()
        rig.clock.advance(5)
        with rig.proxy._lock:
            rig.proxy._quarantine[("alpha", kit.ALWAYS)] = rig.clock.time()
        g = _grant(rig, "alpha", kit.ALWAYS)         # same clock reading
        rig.restart()
        self.assertEqual(self.live_ids(rig, "alpha"), [g.grant_id])

    def test_other_seats_and_other_credentials_survive(self):
        rig = self.make_rig()
        _grant(rig, "alpha", kit.ALWAYS)
        beta = _grant(rig, "beta", kit.ALWAYS)
        other = _grant(rig, "alpha", kit.ASK)
        _quarantine_only(rig, "alpha", kit.ALWAYS)
        rig.restart()
        self.assertEqual(self.live_ids(rig), sorted([beta.grant_id, other.grant_id]))

    def test_a_hit_persists_the_quarantine_only_with_every_matching_grant_already_revoked(self):
        rig = self.make_rig()
        p = rig.proxy
        mine = [_grant(rig, "alpha", kit.ALWAYS), _grant(rig, "alpha", kit.ALWAYS)]   # two on one credential
        theirs = _grant(rig, "beta", kit.ALWAYS)
        snaps, orig = [], p._persist

        def spy():
            with p._lock:
                snaps.append((("alpha", kit.ALWAYS) in p._quarantine,
                              [g.grant_id for g in p._grants.values()
                               if g.seat == "alpha" and g.cred == kit.ALWAYS and g.ended is None]))
            orig()
        p._persist = spy
        _hit(rig, "alpha", kit.ALWAYS)
        p._persist = orig
        self.assertTrue(snaps)
        for quarantined, live in snaps:
            self.assertFalse(quarantined and live, snaps)
        rig.restart()
        self.assertEqual(self.live_ids(rig), [theirs.grant_id])
        self.assertEqual({g.grant_id for g in mine} & set(self.live_ids(rig)), set())


class TemplatePlaneReloadTests(tk.TemplateTestCase):
    def test_two_template_grants_on_the_credential_are_both_revoked_on_restart(self):
        rig = self.make_trig(branches={"main": 2})
        rig.grant_template_ok("alpha", tk.LS, 3600)
        rig.grant_template_ok("alpha", tk.FETCH, 3600)
        _quarantine_only(rig, "alpha", tk.SSH_CRED)
        rig.restart()
        for t in (tk.LS, tk.FETCH):
            r = rig.run("alpha", t, {})
            self.assertNotEqual(r.status, 200, r.raw[:300])
        self.assertEqual(len([a for a in rig.audit("lease_revoked")
                              if a.get("reason") == "value_reflected_reload"]), 2)

    def test_an_orphaned_template_grant_is_unusable_after_restart(self):
        """The template is removed from templates.json before the restart: _under(ref) no longer maps it to the
        quarantined credential, so the backstop skips it; it must still be refused (unknown subject)."""
        rig = self.make_trig(branches={"main": 2})
        rig.grant_template_ok("alpha", tk.LS, 3600)
        rig.grant_template_ok("alpha", tk.FETCH, 3600)
        _quarantine_only(rig, "alpha", tk.SSH_CRED)
        rig.tweak_templates = lambda doc: doc["templates"].pop(tk.FETCH)
        rig.restart()
        r = rig.run("alpha", tk.FETCH, {})
        self.assertNotEqual(r.status, 200, r.raw[:300])
        live = [g for g in rig.admin("GET", "/v1/grants").json().get("grants", []) if g.get("cred") == tk.FETCH]
        self.assertEqual(live, [])


if __name__ == "__main__":
    unittest.main()
