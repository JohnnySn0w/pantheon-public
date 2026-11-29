#!/usr/bin/env python3
"""A-2(2) write-only interactive credential acquisition contract (T-6591)."""
import json
import contextlib
import io
import os
import threading
import unittest
from unittest import mock

from tools import credential_proxy as cp
from tools import _credential_proxy_testkit as kit

AGENT = "cred:svc/acquired"
OTHER = "cred:svc/other-acquired"
V1 = "dummy-acquisition-value-one"
V2 = "dummy-acquisition-value-two"


def _agent_creds(port):
    creds = kit.default_creds(port)
    creds[AGENT] = kit.entry(port=port, tier="agent-managed")
    creds[OTHER] = kit.entry(port=port, tier="agent-managed")
    return creds


def _cmd(operation="create", cred=AGENT, expected=0, key="i_" + "1" * 32, value=V1, **extra):
    out = {"operation": operation, "cred": cred, "expected_version": expected,
           "idempotency_key": key}
    if operation != "revert":
        out["value"] = value
    out.update(extra)
    return out


class AcquisitionCase(kit.RigTestCase):
    def make_acq_rig(self, **kw):
        def tweak(creds):
            creds.update({AGENT: kit.entry(port=443, tier="agent-managed"),
                          OTHER: kit.entry(port=443, tier="agent-managed")})
        kw.setdefault("tweak", tweak)
        return self.make_rig(**kw)

    def ok(self, rig, who, body, status=201):
        r = rig.acquire(who, body)
        self.assertEqual(r.status, status, r.raw[:300])
        return r.json()


class AcquisitionSuccessTests(AcquisitionCase):
    def test_create_returns_only_version_bound_receipt_metadata(self):
        rig = self.make_acq_rig()
        got = self.ok(rig, "alpha", _cmd())
        self.assertEqual(set(got), {"acquisition_receipt_id", "operation", "cred", "version",
                                   "prior_version", "source_version", "seat", "uid", "pid",
                                   "exposed_at_acquisition", "rotation_needed",
                                   "rotation_by_brokered_minting", "replayed"})
        self.assertEqual((got["operation"], got["cred"], got["version"], got["prior_version"],
                          got["source_version"], got["seat"], got["uid"], got["pid"], got["replayed"]),
                         ("create", AGENT, 1, None, None, "alpha", kit.UIDS["alpha"], os.getpid(), False))
        self.assertRegex(got["acquisition_receipt_id"], r"^a_[0-9a-f]{48}$")
        self.assertNotIn("value", got)

    def test_replace_preserves_prior_version_and_explicit_revert_creates_bound_version(self):
        rig = self.make_acq_rig()
        self.ok(rig, "alpha", _cmd())
        rep = self.ok(rig, "alpha", _cmd("replace", expected=1, key="i_" + "2" * 32, value=V2))
        self.assertEqual((rep["version"], rep["prior_version"]), (2, 1))
        rev = self.ok(rig, "alpha", _cmd("revert", expected=2, key="i_" + "3" * 32,
                                         replacement_receipt_id=rep["acquisition_receipt_id"]))
        self.assertEqual((rev["version"], rev["prior_version"], rev["source_version"]), (3, 2, 1))
        self.assertEqual((rev["exposed_at_acquisition"], rev["rotation_needed"],
                          rev["rotation_by_brokered_minting"]), (True, True, True))
        self.assertEqual(rig.store.read_version(AGENT, "agent-managed", 1)["value"], V1)
        self.assertEqual(rig.store.read_version(AGENT, "agent-managed", 2)["value"], V2)
        self.assertEqual(rig.store.read_version(AGENT, "agent-managed", 3)["value"], V1)


class AcquisitionAuthorizationTests(AcquisitionCase):
    def test_reserved_ref_path_and_tier_spoofs_are_refused_before_store_touch(self):
        rig = self.make_acq_rig()
        before = getattr(rig.store, "write_count", 0)
        for body in (_cmd(cred=kit.API), _cmd(cred="cred:reserved/../svc/key"),
                     _cmd(tier="agent-managed"), _cmd(path="agent-managed/svc/acquired")):
            self.assertIn(rig.acquire("alpha", body).status, (400, 403))
        self.assertEqual(getattr(rig.store, "write_count", 0), before)

    def test_kernel_uid_selects_seat_and_pid_is_attribution_only(self):
        rig = self.make_acq_rig()
        got = self.ok(rig, "beta", _cmd(key="i_" + "4" * 32))
        self.assertEqual((got["seat"], got["uid"], got["pid"]), ("beta", kit.UIDS["beta"], os.getpid()))
        self.assertErr(rig.acquire("nobody", _cmd(key="i_" + "5" * 32)), 403, "unknown_caller")
        self.assertErr(rig.admin("POST", "/v1/acquisitions", _cmd(key="i_" + "6" * 32)),
                       404, "not_found")

    def test_caller_supplied_identity_and_session_fields_are_refused(self):
        rig = self.make_acq_rig()
        for name in ("seat", "uid", "pid", "session", "session_id", "harness_session_id"):
            body = _cmd(key="i_" + ("7" * 31) + hex(len(name))[-1])
            body[name] = "alpha"
            self.assertErr(rig.acquire("beta", body), 400, "bad_request")


class AcquisitionBindingTests(AcquisitionCase):
    def test_receipt_is_unguessable_unique_and_bound_to_exact_ref_version_and_peer(self):
        rig = self.make_acq_rig()
        a = self.ok(rig, "alpha", _cmd())
        b = self.ok(rig, "beta", _cmd(cred=OTHER, key="i_" + "8" * 32))
        self.assertNotEqual(a["acquisition_receipt_id"], b["acquisition_receipt_id"])
        for rec, ref, seat, version in ((a, AGENT, "alpha", 1), (b, OTHER, "beta", 1)):
            marker = rig.store.read_version(ref, "agent-managed", version)["marker"]
            self.assertEqual((marker["acquisition_receipt_id"], marker["cred"], marker["version"],
                              marker["seat"], marker["uid"], marker["pid"]),
                             (rec["acquisition_receipt_id"], ref, version, seat, kit.UIDS[seat], os.getpid()))

    def test_exposure_and_rotation_markers_are_version_specific_across_replacements(self):
        rig = self.make_acq_rig()
        self.ok(rig, "alpha", _cmd())
        self.ok(rig, "alpha", _cmd("replace", expected=1, key="i_" + "9" * 32, value=V2))
        one = rig.store.read_version(AGENT, "agent-managed", 1)["marker"]
        two = rig.store.read_version(AGENT, "agent-managed", 2)["marker"]
        self.assertNotEqual(one["acquisition_receipt_id"], two["acquisition_receipt_id"])
        for marker in (one, two):
            self.assertTrue(marker["exposed_at_acquisition"] and marker["rotation_needed"])
            # Required future disposition, not a claim of present provider minting capability.
            self.assertTrue(marker["rotation_by_brokered_minting"])
        self.assertEqual((one["version"], two["version"]), (1, 2))
        legacy = cp.MemoryStore()
        legacy.write_version(OTHER, "agent-managed", "legacy-dummy", cas=0, marker={})
        old = self.make_acq_rig(store=legacy)
        rep = self.ok(old, "alpha", _cmd("replace", cred=OTHER, expected=1,
                                         key="i_" + "e" * 32, value="new-dummy"))
        rev = self.ok(old, "alpha", _cmd("revert", cred=OTHER, expected=2,
                                         key="i_" + "f" * 32,
                                         replacement_receipt_id=rep["acquisition_receipt_id"]))
        self.assertEqual((rev["exposed_at_acquisition"], rev["rotation_needed"],
                          rev["rotation_by_brokered_minting"]), (False, True, True))


class AcquisitionFailureTests(AcquisitionCase):
    def test_audit_write_ahead_failure_prevents_store_mutation(self):
        rig = self.make_acq_rig()
        original = rig.proxy.audit.write
        def fail(event, **fields):
            if event == "acquisition_intent":
                raise cp.Refusal("audit_unavailable")
            return original(event, **fields)
        rig.proxy.audit.write = fail
        self.assertErr(rig.acquire("alpha", _cmd()), 503, "audit_unavailable")
        with self.assertRaises(cp.StoreError):
            rig.store.read_version(AGENT, "agent-managed", 1)

    def test_store_version_mismatch_and_partial_failure_never_report_success(self):
        class WrongResultStore(cp.MemoryStore):
            def write_version(self, *args, **kwargs):
                return super().write_version(*args, **kwargs) + 1
        wrong = self.make_acq_rig(store=WrongResultStore())
        mismatch = wrong.acquire("alpha", _cmd(key="i_" + "0" * 32))
        self.assertEqual((mismatch.status, mismatch.json().get("error")), (503, "acquisition_partial"))
        self.assertNotIn("acquisition_receipt_id", mismatch.json())
        rig = self.make_acq_rig()
        self.ok(rig, "alpha", _cmd())
        self.assertErr(rig.acquire("alpha", _cmd("replace", expected=2, key="i_" + "a" * 32, value=V2)),
                       409, "version_conflict")
        original = rig.proxy.audit.write
        def fail_complete(event, **fields):
            if event == "acquisition_complete":
                raise cp.Refusal("audit_unavailable")
            return original(event, **fields)
        rig.proxy.audit.write = fail_complete
        r = rig.acquire("alpha", _cmd("replace", expected=1, key="i_" + "b" * 32, value=V2))
        self.assertEqual((r.status, r.json().get("error")), (503, "acquisition_partial"))
        self.assertNotIn("acquisition_receipt_id", r.json())
        rig.proxy.audit.write = original
        writes = rig.store.write_count
        recovered = self.ok(rig, "alpha", _cmd("replace", expected=1, key="i_" + "b" * 32,
                                                value="ignored-on-recovery"), status=200)
        self.assertTrue(recovered["replayed"])
        self.assertEqual(rig.store.write_count, writes)

    def test_final_state_persist_failure_never_replays_as_success(self):
        rig = self.make_acq_rig()
        body = _cmd(key="i_" + "6" * 32)
        original = rig.proxy._persist_acquisitions
        failing = True

        def fail_complete():
            if failing and any(rec.state == "complete" for rec in rig.proxy._acquisitions.values()):
                raise OSError("fixed-test-failure")
            return original()

        rig.proxy._persist_acquisitions = fail_complete
        first = rig.acquire("alpha", body)
        self.assertEqual((first.status, first.json().get("error")), (503, "acquisition_partial"))
        self.assertNotIn("acquisition_receipt_id", first.json())
        marker = rig.store.read_version(AGENT, "agent-managed", 1)["marker"]
        writes = rig.store.write_count
        replay = rig.acquire("alpha", {**body, "value": V2})
        self.assertEqual((replay.status, replay.json().get("error")), (503, "acquisition_partial"))
        self.assertNotIn("acquisition_receipt_id", replay.json())
        self.assertEqual(rig.store.write_count, writes)
        failing = False
        recovered = self.ok(rig, "alpha", {**body, "value": "ignored-after-partial"}, status=200)
        self.assertEqual((recovered["acquisition_receipt_id"], recovered["version"]),
                         (marker["acquisition_receipt_id"], 1))
        self.assertEqual(rig.store.write_count, writes)
        self.assertEqual([first.status, replay.status, 200], [503, 503, 200])
        self.assertEqual(len(rig.audit("acquisition_intent")), 1)
        self.assertEqual(len(rig.audit("acquisition_complete")), 1)
        rig.restart()
        restarted = self.ok(rig, "alpha", {**body, "value": "ignored-after-restart"}, status=200)
        self.assertEqual(restarted["acquisition_receipt_id"], marker["acquisition_receipt_id"])
        self.assertEqual(rig.store.write_count, writes)
        self.assertEqual(len(rig.audit("acquisition_intent")), 1)
        self.assertEqual(len(rig.audit("acquisition_complete")), 1)


class AcquisitionPersistenceTests(AcquisitionCase):
    def test_restart_preserves_receipt_marker_and_replay_state(self):
        rig = self.make_acq_rig()
        body = _cmd()
        first = self.ok(rig, "alpha", body)
        rig.restart()
        replay = self.ok(rig, "alpha", {**body, "value": V2}, status=200)
        self.assertEqual(replay["acquisition_receipt_id"], first["acquisition_receipt_id"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(rig.store.read_version(AGENT, "agent-managed", 1)["value"], V1)


class AcquisitionConcurrencyTests(AcquisitionCase):
    def test_concurrent_replace_has_single_cas_winner_and_no_marker_cross_binding(self):
        rig = self.make_acq_rig()
        self.ok(rig, "alpha", _cmd())
        barrier = threading.Barrier(3)
        out = []
        def replace(n):
            barrier.wait()
            out.append(rig.acquire("alpha", _cmd("replace", expected=1, key="i_" + n * 32,
                                                   value="dummy-" + n)))
        ts = [threading.Thread(target=replace, args=(n,)) for n in ("c", "d")]
        for t in ts:
            t.start()
        barrier.wait()
        for t in ts:
            t.join()
        self.assertEqual(sorted(r.status for r in out), [201, 409])
        winner = next(r.json() for r in out if r.status == 201)
        marker = rig.store.read_version(AGENT, "agent-managed", 2)["marker"]
        self.assertEqual((marker["acquisition_receipt_id"], marker["version"]),
                         (winner["acquisition_receipt_id"], 2))
        before = rig.store.write_count
        same_barrier, same = threading.Barrier(3), []
        def replay(n):
            same_barrier.wait()
            same.append(rig.acquire("alpha", _cmd(cred=OTHER, key="i_" + "e" * 32,
                                                   value="same-key-dummy-" + n)))
        same_threads = [threading.Thread(target=replay, args=(n,)) for n in ("one", "two")]
        for t in same_threads:
            t.start()
        same_barrier.wait()
        for t in same_threads:
            t.join()
        self.assertEqual(sorted(r.status for r in same), [200, 201])
        self.assertEqual(rig.store.write_count, before + 1)
        self.assertEqual(len({r.json()["acquisition_receipt_id"] for r in same}), 1)


class AcquisitionProtocolTests(AcquisitionCase):
    def test_unknown_duplicate_and_malformed_fields_are_refused(self):
        rig = self.make_acq_rig()
        for body in (_cmd(unknown=True), _cmd(expected="0"), _cmd(key="not-an-idempotency-key"),
                     _cmd(value=""), _cmd(operation="delete")):
            self.assertErr(rig.acquire("alpha", body), 400, "bad_request")
        raw = (b'{"operation":"create","operation":"replace","cred":"' + AGENT.encode() +
               b'","expected_version":0,"idempotency_key":"i_' + b'e' * 32 + b'","value":"x"}')
        self.assertErr(rig.acquire("alpha", raw), 400, "bad_request")

    def test_idempotence_and_replay_policy_prevents_duplicate_mutation(self):
        rig = self.make_acq_rig()
        body = _cmd()
        first = self.ok(rig, "alpha", body)
        count = rig.store.write_count
        replay = self.ok(rig, "alpha", {**body, "value": V2}, status=200)
        self.assertEqual((replay["acquisition_receipt_id"], rig.store.write_count),
                         (first["acquisition_receipt_id"], count))
        self.assertEqual(rig.store.read_version(AGENT, "agent-managed", 1)["value"], V1)
        changed = {**body, "cred": OTHER, "value": "dummy-third"}
        self.assertErr(rig.acquire("alpha", changed), 409, "idempotency_conflict")
        self.assertErr(rig.acquire("beta", {**body, "value": "dummy-fourth"}), 409, "idempotency_conflict")


class AcquisitionNonExposureTests(AcquisitionCase):
    def test_value_canary_absent_from_every_outward_surface(self):
        canary = "dummy-outward-canary-" + "Q7z"
        rig = self.make_acq_rig()
        body = _cmd(value=canary)
        command = cp.AcquisitionCommand("create", AGENT, 0, body["idempotency_key"], canary)
        response = rig.acquire("alpha", body)
        blobs = [response.raw, repr(command).encode(), str(command).encode(),
                 json.dumps(rig.audit()).encode(), json.dumps(rig.notify()).encode(), rig.capture.text().encode()]
        blobs.extend(v for k, v in kit.tree_blobs(rig.state_dir, rig.notify_dir).items()
                     if not k.endswith("intended-store-value"))
        stdout, stderr = io.StringIO(), io.StringIO()
        inbound = io.TextIOWrapper(io.BytesIO((canary + "-cli").encode()))
        with mock.patch.object(cp, "_client_call", return_value=(201, b'{"version":1}')):
            with mock.patch("sys.stdin", inbound), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = cp.main(["acquire", "create", AGENT, "--expected-version", "0",
                              "--idempotency-key", "i_" + "f" * 32])
        self.assertEqual(rc, 0)
        blobs.extend((stdout.getvalue().encode(), stderr.getvalue().encode()))
        self.assertFalse(any(canary.encode() in blob for blob in blobs),
                         "an outward acquisition surface contained inbound value bytes")


if __name__ == "__main__":
    unittest.main()
