"""T-6516: _runs_core must release its run slot on ANY failure and accept every policy-valid seat.

Stub proxy built with object.__new__: no socket, no store, no runner, no sudo."""
from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from tools import credential_proxy as cp
from tools import credential_template_ipc as ipc
from tools import credential_templates as ct

SEATS = ("Orchestrator", "seat_1", "a.b", "9lives", "plain-seat")


class _Audit:
    def __init__(self):
        self.records = []

    def gate(self):
        pass

    def write(self, event, **fields):
        self.records.append((event, fields))


def _proxy(connect):
    p = object.__new__(cp.CredentialProxy)
    tmpl = SimpleNamespace(ref="tmpl:a/b", kind=ct.KIND_PUSH, cred="c", eligible_seats=frozenset(SEATS),
                           remote=SimpleNamespace(id="r"))
    grant = SimpleNamespace(grant_id="g_" + "0" * 24, inflight=set())
    p.audit = _Audit()
    p.templates = SimpleNamespace(get=lambda name: tmpl)
    p._lock = threading.Lock()
    p._runs_inflight = {}
    p._pending_withdrawals = {}  # T-6503: _runs_core now runs _audit_gate, which flushes this queue
    p._runner_socket, p._runner_peer_uid = "unused", 0
    p._require_grant = lambda seat, ref: grant
    return p, tmpl, grant


def _req():
    return cp.Req("POST", "/v1/runs", "HTTP/1.1", [], {}, b'{"template": "a", "params": {}}')


class RunsSlotTests(unittest.TestCase):
    def _call(self, proxy, seat):
        with mock.patch.object(ct, "parse_params", return_value={}):
            return proxy._runs_core(cp.Caller(seat, 1000, 1), _req(), {})

    def test_policy_valid_seats_are_accepted_by_the_binding(self):
        for seat in SEATS:
            self.assertTrue(cp._SEAT_RE.match(seat))
            ipc.Binding("x_" + "0" * 24, seat, 1000, "g_" + "0" * 24, "tmpl:a/b", ct.KIND_PUSH)

    def test_every_policy_valid_seat_leaves_no_leaked_slot(self):
        for seat in SEATS:
            proxy, _t, _g = _proxy(None)
            with mock.patch.object(ipc.RunnerClient, "connect", side_effect=OSError("down")):
                with self.assertRaises(cp.Refusal) as cm:
                    self._call(proxy, seat)
            self.assertEqual(cm.exception.code, "runner_unavailable", seat)
            self.assertEqual(proxy._runs_inflight.get(seat, 0), 0, seat)

    def test_unexpected_exception_after_slot_releases_it_and_audits(self):
        proxy, _t, _g = _proxy(None)
        for _ in range(cp.RUNS_PER_SEAT + 2):      # a leak would turn these into run_busy
            with mock.patch.object(ipc.RunnerClient, "connect", side_effect=RuntimeError("boom")):
                with self.assertRaises(cp.Refusal) as cm:
                    self._call(proxy, "Orchestrator")
            self.assertEqual(cm.exception.code, "internal_error")
            self.assertEqual(proxy._runs_inflight.get("Orchestrator", 0), 0)
        denied = [f for e, f in proxy.audit.records if e == "run_denied"]
        self.assertEqual(len(denied), cp.RUNS_PER_SEAT + 2)
        self.assertTrue(all(f["error"] == "internal_error" and f["seat"] == "Orchestrator" for f in denied))

    def test_unexpected_exception_closes_the_connected_client(self):
        proxy, tmpl, _g = _proxy(None)
        client = mock.Mock(handle=object())
        with mock.patch.object(ipc.RunnerClient, "connect", return_value=client), \
                mock.patch.object(cp.CredentialProxy, "_read_value", side_effect=RuntimeError("boom"), create=True):
            proxy.creds = SimpleNamespace(get=lambda name: object())
            with self.assertRaises(cp.Refusal) as cm:
                self._call(proxy, "seat_1")
        self.assertEqual(cm.exception.code, "internal_error")
        client.close.assert_called_once()
        self.assertEqual(proxy._runs_inflight.get("seat_1", 0), 0)


if __name__ == "__main__":
    unittest.main()
