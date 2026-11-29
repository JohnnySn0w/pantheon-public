"""build_gate lane assignment vs eviction (review exp3/race.py as unit tests)."""
from __future__ import annotations

import os
import threading
import time
import unittest

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import TmpCase

SEAT = "b-x"


def job(lane):
    return bg.Job(repo="r", base="a" * 40, lane=lane, klass="gate", kind="cargo", subcmd="test")


class LaneRaceTest(TmpCase):
    def setUp(self):
        super().setUp()
        os.makedirs(self.path("build"))
        os.chmod(self.path("build"), 0o755)  # stands in for root-owned /srv/build
        self.cfg = {**bg.DEFAULTS, "build_root": self.path("build"), "seat_cap_bytes": 0, "poll_s": 0.01,
                    "_state_uid": os.getuid()}
        self.logs = []

    def acquire(self, lane, cancelled=lambda: False):
        return bg.acquire_lane(self.cfg, SEAT, job(lane), cancelled, self.logs.append)

    def test_eviction_cannot_slip_between_isdir_and_flock(self):
        """B has passed the isdir() check for idle lane gate-b; A's maintenance (seat cap 0 = evict
        everything idle) starts exactly then. It must wait for .lanes.lock and then skip B's lane."""
        fa, la = self.acquire("gate-a")
        fb, lb = self.acquire("gate-b")
        os.close(fb)  # gate-b is now idle but present
        with open(os.path.join(lb, "big"), "w") as fh:
            fh.write("x" * 10)
        real_open, fired, th, errors = bg.os.open, [], [], []

        def maint():
            try:
                bg.lane_maintenance(self.cfg, SEAT, job("gate-a"), la, self.logs.append)
            except BaseException as exc:  # pragma: no cover - the assertion below reports it
                errors.append(exc)

        def hooked(path, *a, **k):
            if path == os.path.join(lb, ".lock") and not fired:
                fired.append(1)
                t = threading.Thread(target=maint)
                t.start()
                th.append(t)
                time.sleep(0.3)  # old code: maintenance deleted gate-b right here
                self.assertTrue(t.is_alive(), "maintenance must block on .lanes.lock while B is being assigned")
            return real_open(path, *a, **k)

        bg.os.open = hooked
        try:
            fd, lane = self.acquire("gate-b")
        finally:
            bg.os.open = real_open
        th[0].join(60)
        self.assertEqual(errors, [])
        self.assertEqual(lane, lb)
        self.assertTrue(os.path.isdir(lb), "an assigned lane must survive eviction")
        self.assertGreater(os.fstat(fd).st_nlink, 0, "the held lock file must not be unlinked")
        self.assertEqual(os.stat(os.path.join(lb, ".lock")).st_ino, os.fstat(fd).st_ino)
        self.assertFalse(bg.lock_is_free(os.path.join(lb, ".lock")))
        os.close(fd)
        os.close(fa)

    def test_assigned_lane_is_skipped_but_idle_ones_are_evicted(self):
        fa, la = self.acquire("gate-a")
        fb, lb = self.acquire("gate-b")
        os.close(fa)
        for lane in (la, lb):
            with open(os.path.join(lane, "big"), "w") as fh:
                fh.write("x" * 10)
        bg.lane_maintenance(self.cfg, SEAT, job("gate-b"), lb, self.logs.append)
        self.assertFalse(os.path.exists(la))
        self.assertTrue(os.path.isdir(lb))
        os.close(fb)

    def test_busy_lane_waits_and_is_cancel_aware_without_raising_other_exceptions(self):
        fa, la = self.acquire("gate-a")
        flag = []
        t = threading.Timer(0.2, flag.append, [1])
        t.start()
        with self.assertRaises(bg.Cancelled):
            self.acquire("gate-a", cancelled=lambda: bool(flag))
        t.join()
        self.assertTrue(any("busy" in m for m in self.logs))
        os.close(fa)
        fd, lane = self.acquire("gate-a")  # free again
        os.close(fd)

    def test_waiter_gets_the_lane_when_it_frees(self):
        fa, la = self.acquire("gate-a")
        got = []
        t = threading.Thread(target=lambda: got.append(self.acquire("gate-a")))
        t.start()
        time.sleep(0.2)
        self.assertEqual(got, [])
        os.close(fa)
        t.join(60)
        self.assertEqual(len(got), 1)
        os.close(got[0][0])


if __name__ == "__main__":
    unittest.main()
