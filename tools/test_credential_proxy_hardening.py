#!/usr/bin/env python3
"""REBOUND-1 additions for tools/credential_proxy.py (ORG-107 B2, T-6402).

Pins, in a separate file so the original contract (6ba0eafe02) stays untouched:
  - audit fail-closed: a failed append of use / grant_issued / approval_granted withholds
    the response and the grant, the auditor degrades (503 audit_unavailable on data-plane
    and grant requests) and recovers on the next successful append;
  - discarded grants receive a durable closing record after audit recovery, and an
    approval_pending request is not persisted when its audit record cannot be appended;
  - the audit file is 0640 even under UMask=0077;
  - a gzip that inflates past 16 MiB is upstream_error (decompression bomb);
  - pending requests have a monotonic bound, so a backwards wall step cannot prolong one.
"""
import gzip
import json
import os
import stat
import sys
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import credential_proxy as cp  # noqa: E402,F401
from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools._credential_proxy_testkit import API, ASK, RigTestCase  # noqa: E402

H = 3600
MARKER = b"UPSTREAM-RESPONSE-MARKER-4471"


def _grants(resp):
    j = resp.json()
    return j if isinstance(j, list) else j["grants"]


def break_audit(rig):
    """Point the auditor at /dev/full (every append fails ENOSPC) without touching its API."""
    a = rig.proxy.audit
    good = a._path
    if a._fd is not None:
        os.close(a._fd)
        a._fd = None
    a._path = "/dev/full"
    return good


def fix_audit(rig, good):
    a = rig.proxy.audit
    if a._fd is not None:
        os.close(a._fd)
        a._fd = None
    a._path = good


class AuditFailClosedTests(RigTestCase):
    def test_grant_is_not_issued_when_the_audit_append_fails(self):
        rig = self.make_rig()
        good = break_audit(rig)
        self.assertErr(rig.grant("alpha", API, 60), 503, "audit_unavailable")
        fix_audit(rig, good)
        self.assertEqual(_grants(rig.ctl("alpha", "GET", "/v1/grants")), [])  # nothing leaked out
        self.assertEqual(rig.grant("alpha", API, 60).status, 201)             # and it recovers

    def test_use_response_is_withheld_when_the_use_record_cannot_be_appended(self):
        rig = self.make_rig()
        rig.upstream.behave(kit.static(200, [("X-Marker", MARKER.decode())], MARKER))
        rig.grant_ok("alpha", API, 600)
        break_audit(rig)
        r = rig.use("alpha")
        self.assertErr(r, 503, "audit_unavailable")
        self.assertNotIn(MARKER, r.raw)
        self.assertNotIn("x-marker", r.header_names())

    def test_degraded_auditor_refuses_data_plane_and_grants_before_touching_upstream(self):
        rig = self.make_rig()
        rig.grant_ok("alpha", API, 600)
        good = break_audit(rig)
        rig.use("alpha")                                  # trips the degraded state
        seen = len(rig.upstream.requests)
        self.assertErr(rig.use("alpha"), 503, "audit_unavailable")
        self.assertEqual(len(rig.upstream.requests), seen)
        self.assertErr(rig.grant("beta", API, 60), 503, "audit_unavailable")
        # reducing authority stays available while degraded
        self.assertEqual(rig.ctl("alpha", "GET", "/v1/whoami").status, 200)
        gid = _grants(rig.ctl("alpha", "GET", "/v1/grants"))[0]["grant_id"]
        self.assertEqual(rig.ctl("alpha", "DELETE", f"/v1/grants/{gid}").status, 204)
        fix_audit(rig, good)

    def test_recovery_once_the_audit_path_is_writable_again(self):
        rig = self.make_rig()
        rig.grant_ok("alpha", API, 600)
        good = break_audit(rig)
        rig.use("alpha")
        self.assertErr(rig.use("alpha"), 503, "audit_unavailable")
        fix_audit(rig, good)
        r = rig.use("alpha")
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertTrue(rig.audit("audit_recovered"))
        self.assertTrue(rig.audit("use"))

    def test_approval_is_not_consumed_when_approval_granted_cannot_be_appended(self):
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        good = break_audit(rig)
        self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        fix_audit(rig, good)
        self.assertEqual(_grants(rig.ctl("alpha", "GET", "/v1/grants")), [])   # no grant leaked
        j = rig.poll("alpha", rid).json()                                      # approval still usable
        self.assertEqual(j["state"], "approved")
        self.assertEqual(len(_grants(rig.ctl("alpha", "GET", "/v1/grants"))), 1)
        self.assertEqual(len(rig.audit("approval_granted")), 1)

    def test_discard_closes_a_grant_issued_before_approval_audit_failure(self):
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        real_write = rig.proxy.audit.write

        def fail_approval(event, *, critical=False, **fields):
            if event == "approval_granted":
                rig.proxy.audit.degraded = True
                if critical:
                    raise cp.Refusal("audit_unavailable")
                return None
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_approval
        self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        (issued,) = [e for e in rig.audit("grant_issued") if e["request_id"] == rid]
        ended = [e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]
        self.assertEqual(len(ended), 1, "a visible grant_issued must have a closing record")
        self.assertEqual(ended[0]["reason"], "withdrawn before delivery: audit_unavailable")

    def test_failed_discard_close_is_retried_after_auditor_recovery_and_restart(self):
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        real_write = rig.proxy.audit.write

        def fail_approval_and_close(event, *, critical=False, **fields):
            if event in ("approval_granted", "lease_revoked"):
                rig.proxy.audit.degraded = True
                if critical:
                    raise cp.Refusal("audit_unavailable")
                return None
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_approval_and_close
        self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        (issued,) = [e for e in rig.audit("grant_issued") if e["request_id"] == rid]
        self.assertEqual(rig.audit("lease_revoked"), [])
        state = json.loads((rig.state_dir / "grants.json").read_text())
        self.assertEqual([r["grant_id"] for r in state["withdrawals"]], [issued["grant_id"]])

        rig.proxy.audit.write = real_write
        rig.restart()
        # the startup flush closes it BEFORE any request reaches a recovery gate
        pre = [e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]
        self.assertEqual(len(pre), 1, "startup must flush the durable withdrawals queue")
        self.assertEqual(rig.grant("beta", API, 60).status, 201)
        ended = [e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["reason"], "withdrawn before delivery: audit_unavailable")
        state = json.loads((rig.state_dir / "grants.json").read_text())
        self.assertEqual(state["withdrawals"], [])

    def test_failed_discard_close_is_retried_by_same_process_recovery_gate(self):
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        real_write = rig.proxy.audit.write

        def fail_approval_and_close(event, *, critical=False, **fields):
            if event in ("approval_granted", "lease_revoked"):
                rig.proxy.audit.degraded = True
                if critical:
                    raise cp.Refusal("audit_unavailable")
                return None
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_approval_and_close
        self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        (issued,) = [e for e in rig.audit("grant_issued") if e["request_id"] == rid]
        rig.proxy.audit.write = real_write

        self.assertEqual(rig.grant("beta", API, 60).status, 201)
        ended = [e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]
        self.assertEqual(len(ended), 1)
        self.assertTrue(rig.audit("audit_recovered"))

    def test_fetch_acquisition_gate_also_retries_withdrawn_closes(self):
        # T-6593 route: its gate must be the recovering one, like every other route (merge fix)
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        real_write = rig.proxy.audit.write

        def fail_approval_and_close(event, *, critical=False, **fields):
            if event in ("approval_granted", "lease_revoked"):
                rig.proxy.audit.degraded = True
                if critical:
                    raise cp.Refusal("audit_unavailable")
                return None
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_approval_and_close
        self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        (issued,) = [e for e in rig.audit("grant_issued") if e["request_id"] == rid]
        rig.proxy.audit.write = real_write
        rig.ctl("alpha", "POST", "/v1/acquisitions/fetch", {})
        self.assertEqual(len([e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]), 1)

    def _queue_withdrawal(self, rig):
        """Approve with the auditor failing approval_granted and lease_revoked; returns (issued, real_write)."""
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        real_write = rig.proxy.audit.write

        def fail_approval_and_close(event, *, critical=False, **fields):
            if event in ("approval_granted", "lease_revoked"):
                rig.proxy.audit.degraded = True
                if critical:
                    raise cp.Refusal("audit_unavailable")
                return None
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_approval_and_close
        self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        (issued,) = [e for e in rig.audit("grant_issued") if e["request_id"] == rid]
        rig.proxy.audit.write = real_write
        return issued, real_write

    def test_concurrent_recovery_gates_close_a_withdrawal_exactly_once(self):
        import threading
        rig = self.make_rig()
        issued, real_write = self._queue_withdrawal(rig)
        barrier = threading.Barrier(2)

        def barrier_write(event, *, critical=False, **fields):
            if event == "lease_revoked":
                try:
                    barrier.wait(timeout=1.0)    # both threads reach the write together if the lock allows it
                except threading.BrokenBarrierError:
                    pass
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = barrier_write
        errors = []

        def run():
            try:
                rig.proxy._audit_gate()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        ended = [e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]
        self.assertEqual(len(ended), 1, "one close per withdrawn grant under concurrent gates")
        self.assertEqual(rig.proxy._pending_withdrawals, {})

    def test_failed_close_write_leaves_the_withdrawal_queued(self):
        rig = self.make_rig()
        issued, real_write = self._queue_withdrawal(rig)

        def fail_close(event, *, critical=False, **fields):
            if event == "lease_revoked":
                raise cp.Refusal("audit_unavailable")
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_close
        with self.assertRaises(cp.Refusal):
            rig.proxy._flush_pending_withdrawals(best_effort=False)
        self.assertEqual(list(rig.proxy._pending_withdrawals), [issued["grant_id"]])
        rig.proxy.audit.write = real_write
        rig.proxy._flush_pending_withdrawals(best_effort=False)
        self.assertEqual(len([e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]), 1)

    def test_sweep_closes_a_queued_withdrawal_without_a_gated_request(self):
        rig = self.make_rig()
        issued, _real = self._queue_withdrawal(rig)
        self.assertEqual(rig.audit("lease_revoked"), [])
        rig.proxy.sweep()
        ended = [e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]
        self.assertEqual(len(ended), 1, "a poll-path recovery must close promptly via sweep")

    def test_discard_persist_never_captures_approved_with_a_dead_grant(self):
        rig = self.make_rig()
        proxy = rig.proxy
        snaps = []
        real_persist = proxy._persist

        def spy():
            for rec in list(proxy._requests.values()):
                if rec.state == "approved" and rec.grant_id is not None:
                    snaps.append((rec.grant_id, rec.grant_id in proxy._grants))
            return real_persist()

        proxy._persist = spy
        self._queue_withdrawal(rig)
        dead = [gid for gid, live in snaps if not live]
        self.assertEqual(dead, [], "crash window: approved request pointing at a discarded grant was persisted")

    def test_outage_polls_and_sweeps_queue_no_withdrawal_for_an_unissued_grant(self):
        # real /dev/full outage, no write stub: grant_issued never lands, so nothing needs closing
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.store.set_approval(rid, "approve")
        good = break_audit(rig)
        for _ in range(50):
            self.assertErr(rig.poll("alpha", rid), 503, "audit_unavailable")
        for _ in range(3):
            rig.proxy.sweep()
        self.assertEqual(rig.proxy._pending_withdrawals, {})
        state = json.loads((rig.state_dir / "grants.json").read_text())
        self.assertEqual(state["withdrawals"], [])
        fix_audit(rig, good)
        self.assertEqual(rig.grant("beta", API, 60).status, 201)    # recovery gate fires
        self.assertEqual(rig.audit("lease_revoked"), [], "no close for a grant that was never issued")
        self.assertEqual(rig.proxy._pending_withdrawals, {})
        # the approved ask then settles: one live grant, its grant_issued audited, none leaked by the outage
        j = rig.poll("alpha", rid).json()
        self.assertEqual(j["state"], "approved")
        rig.proxy.sweep()
        alpha = [g for g in _grants(rig.ctl("alpha", "GET", "/v1/grants")) if g["grant_id"] == j["grant_id"]]
        self.assertEqual(len(alpha), 1)
        issued = [e for e in rig.audit("grant_issued") if e["request_id"] == rid]
        self.assertEqual([e["grant_id"] for e in issued], [j["grant_id"]])
        live = [g for g in rig.proxy._grants.values() if g.seat == "alpha" and g.cred == ASK and not g.ended]
        self.assertEqual([g.grant_id for g in live], [j["grant_id"]])
        self.assertEqual(rig.audit("lease_revoked"), [])

    def test_sweep_with_a_failing_close_does_not_raise_and_keeps_the_entry_queued(self):
        rig = self.make_rig()
        issued, real_write = self._queue_withdrawal(rig)

        def fail_close(event, *, critical=False, **fields):
            if event == "lease_revoked":
                raise cp.Refusal("audit_unavailable")
            return real_write(event, critical=critical, **fields)

        rig.proxy.audit.write = fail_close
        rig.proxy.sweep()    # must not raise
        self.assertEqual(list(rig.proxy._pending_withdrawals), [issued["grant_id"]])
        state = json.loads((rig.state_dir / "grants.json").read_text())
        self.assertEqual([r["grant_id"] for r in state["withdrawals"]], [issued["grant_id"]])

    def test_grants_json_is_cleared_right_after_a_successful_flush(self):
        rig = self.make_rig()
        issued, _real = self._queue_withdrawal(rig)
        state = json.loads((rig.state_dir / "grants.json").read_text())
        self.assertEqual(len(state["withdrawals"]), 1)
        rig.proxy._flush_pending_withdrawals(best_effort=False)    # no other persist follows
        state = json.loads((rig.state_dir / "grants.json").read_text())
        self.assertEqual(state["withdrawals"], [])
        self.assertEqual(len([e for e in rig.audit("lease_revoked") if e["grant_id"] == issued["grant_id"]]), 1)

    def test_recovery_state_cannot_make_one_grant_live_and_withdrawn(self):
        rig = self.make_rig()
        grant = rig.grant_ok("alpha", API, 60)
        state_path = rig.state_dir / "grants.json"
        state = json.loads(state_path.read_text())
        state["withdrawals"] = [{
            "grant_id": grant["grant_id"],
            "seat": "alpha",
            "uid": 5001,
            "cred": API,
            "request_id": None,
        }]
        state_path.write_text(json.dumps(state))
        with self.assertRaises(cp.PolicyError):
            rig.restart()

    def test_approval_pending_audit_failure_removes_the_request_and_fails_closed(self):
        rig = self.make_rig()
        good = break_audit(rig)
        self.assertErr(rig.grant("alpha", ASK, 600), 503, "audit_unavailable")
        state_path = rig.state_dir / "requests.json"
        self.assertFalse(state_path.exists(), "an unaudited ask must never become durable")
        self.assertEqual(rig.proxy._requests, {})
        self.assertEqual(rig.notify(), [])
        fix_audit(rig, good)
        self.assertEqual(rig.grant("alpha", ASK, 600).status, 202)


class AuditModeTests(RigTestCase):
    def test_audit_file_is_0640_even_under_umask_0077(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        rig = self.make_rig()
        rig.grant_ok("alpha", API, 60)
        self.assertEqual(stat.S_IMODE(rig.audit_path.stat().st_mode), 0o640)
        # Grant/request state stays proxy-private. Notify records are value-free and
        # group-rw so only the dedicated T-6504 relay group can consume them.
        for f in rig.state_dir.iterdir():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode) & 0o077, 0, f.name)
        for f in rig.notify_dir.iterdir():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o660, f.name)


class BombTests(RigTestCase):
    def test_gzip_inflating_past_16mib_is_upstream_error(self):
        rig = self.make_rig()
        bomb = gzip.compress(b"\0" * (16 * 1024 * 1024 + 1), 9)
        self.assertLess(len(bomb), 64 * 1024)
        rig.upstream.behave(kit.static(200, [("Content-Encoding", "gzip")], bomb))
        rig.grant_ok("alpha", API, 600)
        self.assertErr(rig.use("alpha", timeout=30), 502, "upstream_error")


class PendingMonotonicBoundTests(RigTestCase):
    def test_backwards_wall_step_cannot_prolong_a_pending_request(self):
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.clock.step_wall(-10 * 24 * H)
        rig.clock.advance(24 * H + 1)         # monotonic says 24h passed; wall is still far earlier
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "expired")
        rig.store.set_approval(rid, "approve")
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "expired")
        self.assertEqual(_grants(rig.ctl("alpha", "GET", "/v1/grants")), [])

    def test_duplicate_ask_does_not_reuse_a_request_dead_by_the_monotonic_clock(self):
        rig = self.make_rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        rig.clock.step_wall(-10 * 24 * H)
        rig.clock.advance(24 * H + 1)
        again = rig.grant("alpha", ASK, 600)
        self.assertEqual(again.status, 202)
        self.assertNotEqual(again.json()["request_id"], rid)


if __name__ == "__main__":
    unittest.main()
