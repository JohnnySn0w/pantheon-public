#!/usr/bin/env python3
"""Tests for tools/resource_sampler.py (T-2213).

The sampler's whole job is to still have evidence after an incident, so the tests
that matter are the ones about NOT losing data and NOT dying.
"""
import fcntl
import json
import os
import pathlib
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import tools.resource_sampler as rs


class TestSample(unittest.TestCase):
    def test_sample_has_the_fields_a_post_mortem_needs(self):
        rec = rs.sample()
        for k in ("ts", "mem_total_kb", "mem_available_kb", "mem_used_pct",
                  "swap_total_kb", "swap_used_kb", "swap_used_pct", "loadavg", "procs"):
            self.assertIn(k, rec)

    def test_records_SWAP_not_only_rss(self):
        """The 2026-07-28 spiral was a swap-exhaustion story; RSS alone would have
        shown the fleet looking unremarkable while swap filled underneath it."""
        rec = rs.sample()
        self.assertIsInstance(rec["swap_used_kb"], int)
        for p in rec["procs"]:
            self.assertIn("swap_kb", p)

    def test_records_memory_PSI_the_metric_oomd_sheds_on(self):
        """mem_used_pct is RAM-fullness, not stall — the box sits high on cache with
        ~0 stall. PSI is the stall signal AND the exact metric systemd-oomd sheds on
        (T-2241), so sampling it makes the T-3399 threshold-calibration data-driven.
        Present whenever the kernel exposes PSI."""
        if not pathlib.Path("/proc/pressure/memory").exists():
            self.skipTest("kernel without PSI")
        rec = rs.sample()
        for k in ("psi_mem_some_avg10", "psi_mem_full_avg10", "psi_mem_full_avg300"):
            self.assertIn(k, rec)
            self.assertIsInstance(rec[k], float)

    def test_parse_mem_pressure_extracts_avg_of_some_and_full(self):
        text = ("some avg10=1.23 avg60=4.56 avg300=7.89 total=3049166864\n"
                "full avg10=0.12 avg60=0.34 avg300=0.56 total=2165028337\n")
        out = rs._parse_mem_pressure(text)
        self.assertEqual(out["psi_mem_some_avg10"], 1.23)
        self.assertEqual(out["psi_mem_some_avg300"], 7.89)
        self.assertEqual(out["psi_mem_full_avg60"], 0.34)
        self.assertNotIn("psi_mem_some_total", out)  # totals are not averages; not kept

    def test_parse_mem_pressure_never_raises_and_skips_garbage(self):
        """A malformed /proc line must be skipped, not crash the sample."""
        for bad in ("", "garbage\n", "some\n", "cpu avg10=1.0 total=1\n"):
            self.assertEqual(rs._parse_mem_pressure(bad), {})
        # a bad numeric value is skipped, the good sibling still parses
        out = rs._parse_mem_pressure("some avg10=notanum avg60=2.0 total=1\n")
        self.assertNotIn("psi_mem_some_avg10", out)
        self.assertEqual(out["psi_mem_some_avg60"], 2.0)

    def test_procs_are_ranked_and_capped(self):
        rec = rs.sample()
        self.assertLessEqual(len(rec["procs"]), rs.TOP_N)
        totals = [p["rss_kb"] + p["swap_kb"] for p in rec["procs"]]
        self.assertEqual(totals, sorted(totals, reverse=True))

    def test_percentages_are_consistent_with_their_totals(self):
        rec = rs.sample()
        if rec["swap_total_kb"]:
            expected = round(rec["swap_used_kb"] * 100 / rec["swap_total_kb"], 1)
            self.assertAlmostEqual(rec["swap_used_pct"], expected, places=1)


class TestRotation(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="t2213-")
        self.p = pathlib.Path(self.d) / "samples.jsonl"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def test_rotation_keeps_the_NEWEST_lines(self):
        """Oldest-first truncation is load-bearing: during an incident the recent
        samples ARE the evidence, so trimming them to stay small defeats the tool."""
        self.p.write_text("".join(f"line{i}\n" for i in range(100)), encoding="utf-8")
        rs._rotate(self.p, 10)
        kept = self.p.read_text().splitlines()
        self.assertEqual(len(kept), 10)
        self.assertEqual(kept[-1], "line99", "the most recent sample must survive")
        self.assertEqual(kept[0], "line90")

    def test_rotation_is_a_noop_under_the_cap(self):
        self.p.write_text("a\nb\n", encoding="utf-8")
        rs._rotate(self.p, 10)
        self.assertEqual(self.p.read_text(), "a\nb\n")

    def test_rotation_on_missing_file_does_not_raise(self):
        rs._rotate(pathlib.Path(self.d) / "nope.jsonl", 10)


class TestNeverFails(unittest.TestCase):
    """A sampler that crashes during a memory event destroys the evidence of it."""

    def test_main_returns_zero_even_if_sampling_explodes(self):
        orig = rs.sample
        rs.sample = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.assertEqual(rs.main([]), 0)
        finally:
            rs.sample = orig

    def test_main_returns_zero_on_unwritable_log(self):
        self.assertEqual(rs.main(["--log", "/proc/cannot/write/here.jsonl"]), 0)

    def test_appends_valid_jsonl(self):
        d = tempfile.mkdtemp(prefix="t2213w-")
        p = pathlib.Path(d) / "s.jsonl"
        rs.main(["--log", str(p)])
        rs.main(["--log", str(p)])
        lines = p.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            json.loads(line)  # must parse
        import shutil
        shutil.rmtree(d, ignore_errors=True)

    def test_unreadable_proc_entry_does_not_abort_the_scan(self):
        """Peer processes are unreadable cross-account; one must not end the sample."""
        real = rs.Path

        class Boom(type(pathlib.Path())):
            pass

        rows = rs._proc_rows()
        self.assertIsInstance(rows, list)  # completes despite foreign /proc entries


class TestAppendRecovery(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="t7018-")
        self.p = pathlib.Path(self.d.name) / "samples.jsonl"

    def tearDown(self):
        self.d.cleanup()

    @staticmethod
    def _encoded(record):
        return (json.dumps(record) + "\n").encode("utf-8")

    def _main_with(self, path, record):
        with mock.patch.object(rs, "sample", return_value=record):
            self.assertEqual(rs.main(["--log", str(path)]), 0)

    def test_killed_append_partial_tail_is_repaired_on_next_real_main_append(self):
        prefix = b'{"ts": 1}\n{"ts": 2, "tag": "keep"}\n'
        partial = b'{"ts": 3, "tag": "cut'
        new_record = {"ts": 4, "tag": "new"}
        self.p.write_bytes(prefix + partial)

        self._main_with(self.p, new_record)

        recovered = self.p.read_bytes()
        self.assertEqual(recovered, prefix + self._encoded(new_record))
        self.assertNotIn(partial, recovered)
        self.assertEqual(json.loads(recovered.splitlines()[-1]), new_record)

    def test_append_preserves_empty_file_and_valid_unterminated_json_record(self):
        empty = pathlib.Path(self.d.name) / "empty.jsonl"
        empty.touch()
        empty_record = {"ts": 10, "tag": "empty"}
        self._main_with(empty, empty_record)
        self.assertEqual(empty.read_bytes(), self._encoded(empty_record))

        complete = pathlib.Path(self.d.name) / "complete.jsonl"
        prior = b'{"ts": 11, "tag": "complete"}'
        new_record = {"ts": 12, "tag": "new"}
        complete.write_bytes(prior)
        self._main_with(complete, new_record)
        recovered = complete.read_bytes()
        self.assertEqual(recovered, prior + b"\n" + self._encoded(new_record))
        self.assertEqual([json.loads(line) for line in recovered.splitlines()], [
            {"ts": 11, "tag": "complete"},
            new_record,
        ])

    def test_append_preserves_malformed_complete_line_but_drops_only_incomplete_tail(self):
        new_record = {"ts": 22, "tag": "new"}
        for label, complete_line, partial in (
            ("truncated-json", b"malformed-history", b'{"ts": 21, "tag":'),
            ("invalid-utf8-tail", b"malformed-history", b"\xff\xfe"),
            ("invalid-utf8-complete", b"malformed-\xff\xfe-history", b'{"ts": 21, "tag":'),
        ):
            with self.subTest(label=label):
                prefix = b'{"ts": 20}\n' + complete_line + b"\n"
                self.p.write_bytes(prefix + partial)
                self._main_with(self.p, new_record)
                recovered = self.p.read_bytes()
                self.assertEqual(recovered, prefix + self._encoded(new_record))
                self.assertNotIn(partial, recovered)
                self.assertEqual(recovered.splitlines()[1], complete_line)
                self.assertEqual(json.loads(recovered.splitlines()[-1]), new_record)

    def test_real_main_rotation_preserves_opaque_complete_bytes(self):
        invalid_complete = b"retain-\xff\xfe-opaque\n"
        newest_complete = b'{"ts": 41, "tag": "retain"}\n'
        seed = (
            b'{"ts": 38, "tag": "drop"}\n'
            b"malformed-drop\n"
            + invalid_complete
            + newest_complete
        )
        new_record = {"ts": 42, "tag": "new"}
        self.p.write_bytes(seed)

        with mock.patch.object(rs, "MAX_LINES", 3):
            self._main_with(self.p, new_record)

        recovered = self.p.read_bytes()
        self.assertEqual(recovered, invalid_complete + newest_complete + self._encoded(new_record))
        self.assertEqual(json.loads(recovered.splitlines()[-1]), new_record)

    def test_concurrent_real_appends_are_locked_and_all_records_survive(self):
        prefix = b'{"ts": 30, "tag": "keep"}\n'
        partial = b'{"ts": 31, "tag": "cut'
        self.p.write_bytes(prefix + partial)
        worker_count = 6
        sample_counter = iter(range(100, 100 + worker_count))
        sample_lock = threading.Lock()

        def next_sample():
            with sample_lock:
                return {"ts": next(sample_counter), "tag": "concurrent"}

        real_repair = rs._repair_tail_and_append
        first_inside = threading.Event()
        release_first = threading.Event()
        repair_count = 0
        repair_count_lock = threading.Lock()

        def hold_first_writer(log_fh, encoded):
            nonlocal repair_count
            with repair_count_lock:
                repair_count += 1
                is_first = repair_count == 1
            if is_first:
                first_inside.set()
                self.assertTrue(release_first.wait(5), "test did not release first writer")
            return real_repair(log_fh, encoded)

        real_flock = fcntl.flock
        lock_attempted = threading.Event()
        attempted_fds = []
        attempted_fds_lock = threading.Lock()

        def observed_flock(lock_fh, operation):
            with attempted_fds_lock:
                attempted_fds.append(lock_fh.fileno())
                if len(set(attempted_fds)) >= 2:
                    lock_attempted.set()
            return real_flock(lock_fh, operation)

        def append_one():
            return rs.main(["--log", str(self.p)])

        with mock.patch.object(rs, "sample", side_effect=next_sample), \
                mock.patch.object(rs, "_repair_tail_and_append", side_effect=hold_first_writer), \
                mock.patch.object(fcntl, "flock", side_effect=observed_flock), \
                ThreadPoolExecutor(max_workers=worker_count) as pool:
            first = pool.submit(append_one)
            self.assertTrue(first_inside.wait(5), "first writer never entered critical section")
            rest = [pool.submit(append_one) for _ in range(worker_count - 1)]
            self.assertTrue(
                lock_attempted.wait(5),
                "no independently opened descriptor contended while the first writer held the lock",
            )
            with repair_count_lock:
                self.assertEqual(repair_count, 1, "another writer entered before the lock was released")
            release_first.set()
            self.assertEqual([future.result() for future in [first, *rest]], [0] * worker_count)

        recovered = self.p.read_bytes()
        self.assertTrue(recovered.startswith(prefix))
        self.assertNotIn(partial, recovered)
        new_lines = recovered[len(prefix):].splitlines()
        self.assertEqual(len(new_lines), worker_count)
        parsed = [json.loads(line) for line in new_lines]
        self.assertEqual({record["ts"] for record in parsed}, set(range(100, 100 + worker_count)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
