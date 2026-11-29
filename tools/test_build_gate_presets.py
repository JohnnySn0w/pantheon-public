"""build_gate presets (presmoke/release/demo-installer) and the script lane: parse side."""
from __future__ import annotations

import json
import unittest

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import BASE, SEAT, make_cfg, parse, run_cmd


def bad(tc, cmd, needle=None, cfg=None, seat=SEAT):
    with tc.assertRaises(bg.Refusal) as cm:
        parse(cmd, cfg, seat)
    if needle:
        tc.assertIn(needle, str(cm.exception))


class DemoInstallerTest(unittest.TestCase):
    def test_argv_built_by_the_gate(self):
        job = parse(run_cmd("demo-installer 123"))
        self.assertEqual(job.argv, ["cargo", "tauri", "build", "--runner", "cargo-xwin", "--target",
                                    "x86_64-pc-windows-msvc", "--bundles", "nsis", "--config",
                                    json.dumps({"version": "0.0.123"})])
        self.assertEqual(job.cwd_rel, "crates/echo-demo-app")
        self.assertEqual((job.klass, job.demo_n, job.allow_stdin), ("demo-installer", 123, False))

    def test_n_bounds(self):
        self.assertEqual(parse(run_cmd("demo-installer 1")).demo_n, 1)
        self.assertEqual(parse(run_cmd("demo-installer 65535")).demo_n, 65535)
        for n in ("0", "65536", "-1", "+5", "01", "00", "1e3", "5.0", "0x10", "", "999999", "abc"):
            bad(self, f"run echo-prismatic --base {BASE} -- demo-installer {n}".rstrip())

    def test_n_whitespace_and_nonascii(self):
        bad(self, run_cmd("demo-installer ' 5'"))
        bad(self, run_cmd("demo-installer '5 '"))
        with self.assertRaises(bg.Refusal):
            bg.split_command(run_cmd("demo-installer ٥"))  # arabic-indic digit: not printable ASCII
        with self.assertRaises(bg.Refusal):
            bg.split_command(run_cmd("demo-installer ５"))  # fullwidth 5

    def test_arity_exactly_one(self):
        bad(self, run_cmd("demo-installer"))
        bad(self, run_cmd("demo-installer 5 6"))
        bad(self, run_cmd("demo-installer 5 --config x"))
        bad(self, run_cmd("demo-installer 5 -- x"))

    def test_lane_refused_and_fixed(self):
        bad(self, run_cmd("demo-installer 5", "--lane gate-x"), "fixed lane")
        self.assertEqual(parse(run_cmd("demo-installer 5")).lane_key, "demo-installer")


class PresetRulesTest(unittest.TestCase):
    def test_release_takes_no_args_or_lane(self):
        bad(self, run_cmd("release -p echo"))
        bad(self, run_cmd("release --release"))
        bad(self, run_cmd("release", "--lane gate-a"), "fixed lane")

    def test_presmoke_is_a_gate_job_with_lane(self):
        job = parse(run_cmd("presmoke", "--lane gate-smoke"))
        self.assertEqual((job.klass, job.lane, job.lane_key, job.allow_stdin), ("gate", "gate-smoke", "gate-smoke", True))
        self.assertEqual(parse(run_cmd("presmoke")).lane, "gate-default")
        bad(self, run_cmd("presmoke -p echo"))
        bad(self, run_cmd("presmoke now"))

    def test_preset_must_be_enabled_for_repo(self):
        for p in ("presmoke", "release", "demo-installer 5"):
            bad(self, f"run plain --base {BASE} -- {p}", "not enabled")

    def test_ship_presets_need_release_seat(self):
        cfg = make_cfg(release_seats=["b-other"])
        bad(self, run_cmd("release"), "seat not allowed", cfg)
        bad(self, run_cmd("demo-installer 5"), "seat not allowed", cfg)
        parse(run_cmd("presmoke"), cfg)  # presmoke is open to every seat

    def test_only_presmoke_and_gate_jobs_take_a_bundle(self):
        for p in ("release", "demo-installer 5"):
            self.assertFalse(parse(run_cmd(p)).allow_stdin)
        self.assertTrue(parse(run_cmd("presmoke")).allow_stdin)
        self.assertTrue(parse(run_cmd("test")).allow_stdin)


class ScriptLaneTest(unittest.TestCase):
    P = "tools/broker-acl-proof/run_proof.py"

    def test_listed_script_runs_via_configured_interpreter(self):
        job = parse(run_cmd(f"script {self.P} --check --x=1"))
        self.assertEqual(job.argv, ["python3", self.P, "--check", "--x=1"])
        self.assertEqual(job.script_rel, self.P)
        job = parse(run_cmd("script tools/setup-models.sh"))
        self.assertEqual(job.argv, ["bash", "--noprofile", "--norc", "tools/setup-models.sh"])

    def test_unlisted_and_malformed_paths(self):
        for p in ("tools/other.py", "tools/setup-models.sh/", "TOOLS/setup-models.sh", "/tools/setup-models.sh",
                  "./tools/setup-models.sh", "tools//setup-models.sh", "tools/../tools/setup-models.sh",
                  "../tools/setup-models.sh", "tools/setup-models.sh/..", ".", "..", "tools/./setup-models.sh",
                  "/etc/passwd", "~/x", "tools/setup-models.sh ", "-x"):
            bad(self, run_cmd(f"script '{p}'"), "not allowlisted")

    def test_script_requires_path(self):
        bad(self, run_cmd("script"))

    def test_script_args_strict(self):
        for a in ("'a b'", "'$(id)'", "'a;b'", "'a|b'", "'`x`'", "'a\\\\b'", "''"):
            bad(self, run_cmd(f"script {self.P} {a}"))
        bad(self, run_cmd(f"script {self.P} " + " ".join(["x"] * 33)))

    def test_pytest_paths_and_options(self):
        job = parse(run_cmd("script pytest tools/tests/test_a.py tools/tests/sub -q -x -k 'a and not b'"))
        self.assertEqual(job.argv, ["python3", "-m", "pytest", "tools/tests/test_a.py", "tools/tests/sub", "-q", "-x",
                                    "-k", "a and not b"])
        self.assertEqual(parse(run_cmd("script pytest tools/tests/test_a.py::TestX::test_y -v")).argv[3],
                         "tools/tests/test_a.py::TestX::test_y")
        self.assertEqual(parse(run_cmd("script pytest tools/tests")).argv[3], "tools/tests")

    def test_pytest_traversal_and_escapes(self):
        for p in ("tools/tests/../../etc", "../x", "/etc/x", "tools/tests/./x", "tools//tests", "tools/testsx",
                  "tools", "tools/test", ".", "tools/tests/..", "-q", "tools/tests/x::", "tools/tests/x::a-b",
                  "tools/tests/x y", "tools/tests/$X"):
            bad(self, run_cmd(f"script pytest '{p}'"))

    def test_pytest_options_allowlist(self):
        for o in ("-p no:cacheprovider", "-c x", "--rootdir=/", "--pyargs x", "-n 4", "-k", "-k '$(x)'", "-q -q",
                  "--co", "-o x=y", "-W error", "--import-mode=x", "-x -x", "-k a -k b", "--confcutdir=/"):
            bad(self, run_cmd(f"script pytest tools/tests/a.py {o}"))
        bad(self, run_cmd("script pytest -q"))

    def test_pytest_needs_config(self):
        bad(self, f"run plain --base {BASE} -- script pytest tools/tests", "not enabled")


if __name__ == "__main__":
    unittest.main()
