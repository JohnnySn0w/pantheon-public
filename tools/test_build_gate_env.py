"""build_gate env allowlist, denied keys, prefix edges and preset overrides."""
from __future__ import annotations

import unittest

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import BASE, parse, run_cmd


def env(*pairs):
    return " ".join(f"--env '{p}'" for p in pairs)


def ok(body, *pairs):
    return parse(run_cmd(body, env(*pairs)))


class EnvTest(unittest.TestCase):
    def bad(self, body, *pairs, needle=None):
        with self.assertRaises(bg.Refusal) as cm:
            parse(run_cmd(body, env(*pairs)))
        if needle:
            self.assertIn(needle, str(cm.exception))

    def test_allowlisted_keys_and_prefixes(self):
        job = ok("test", "RUST_LOG=debug", "RUST_BACKTRACE=1", "PANTHEON_DISABLE_LIVE_TELEGRAM=1",
                 "ECHO_PROOF_BINARY=/x/y", "ECHO_FOO=1", "PANTHEON_DISABLE_X=1", "ECHO_=1")
        self.assertEqual(sorted(job.env), sorted(["RUST_LOG", "RUST_BACKTRACE", "PANTHEON_DISABLE_LIVE_TELEGRAM",
                                                  "ECHO_PROOF_BINARY", "ECHO_FOO", "PANTHEON_DISABLE_X", "ECHO_"]))

    def test_denied_keys(self):
        for k in ("CARGO_HOME", "CARGO_TARGET_DIR", "CARGO_BUILD_RUSTFLAGS", "CARGO_", "RUSTFLAGS", "RUSTC_WRAPPER",
                  "RUSTC", "RUSTDOCFLAGS", "RUSTDOC", "RUSTUP_TOOLCHAIN", "RUSTUP_HOME", "LD_PRELOAD",
                  "LD_LIBRARY_PATH", "PATH"):
            self.bad("test", f"{k}=x", needle="denied")

    def test_not_allowlisted(self):
        for k in ("HOME", "GIT_SSH_COMMAND", "BASH_ENV", "PYTHONPATH", "SHELL", "IFS", "FOO", "ECHO", "ECHOX_A",
                  "ECHOX", "XECHO_A", "PANTHEON_DISABLE", "PANTHEON_DISABLEX", "PANTHEON_ENABLE_X", "HTTPS_PROXY"):
            self.bad("test", f"{k}=x", needle="not allowlisted")

    def test_prefix_edges_case_and_shape(self):
        for pair in ("echo_foo=1", "Echo_FOO=1", "rust_log=1", "1ECHO_A=1", "ECHO-A=1", "ECHO_A =1", "=x", "ECHO_A",
                     "E" * 65 + "=1", "ECHO_é=1"):
            with self.assertRaises(bg.Refusal):
                parse(run_cmd("test", env(pair)))

    def test_value_length_cap_and_shape(self):
        ok("test", "ECHO_A=" + "x" * 1024)
        self.bad("test", "ECHO_A=" + "x" * 1025, needle="too long")
        self.assertEqual(ok("test", "ECHO_A=a=b=c").env["ECHO_A"], "a=b=c")
        self.assertEqual(ok("test", "ECHO_A=").env["ECHO_A"], "")

    def test_duplicates_refused(self):
        self.bad("test", "ECHO_A=1", "ECHO_A=2", needle="duplicate")

    def test_env_flag_without_value(self):
        with self.assertRaises(bg.Refusal):
            parse(f"run echo-prismatic --base {BASE} --env -- test")

    def test_model_overrides_refused_for_presets(self):
        keys = ("ECHO_SMART_TURN_URL", "ECHO_SMART_TURN_SHA256", "ECHO_SILERO_URL", "ECHO_SILERO_SHA256")
        for k in keys:
            self.bad("presmoke", f"{k}=x", needle="model override")
            self.bad("release", f"{k}=x")
            self.bad("demo-installer 5", f"{k}=x")
            ok("test", f"{k}=x")  # ordinary gate jobs may set them; the verdict records the key
            ok("script tools/setup-models.sh", f"{k}=x")

    def test_presmoke_keeps_general_allowlist(self):
        ok("presmoke", "ECHO_FOO=1", "RUST_LOG=x", "PANTHEON_DISABLE_LIVE_TELEGRAM=1")

    def test_ship_presets_narrowed(self):
        for body in ("release", "demo-installer 7"):
            ok(body, "RUST_LOG=x", "RUST_BACKTRACE=1")
            for k in ("ECHO_FOO", "ECHO_PROOF_BINARY", "PANTHEON_DISABLE_LIVE_TELEGRAM", "PANTHEON_DISABLE_X"):
                self.bad(body, f"{k}=1", needle="not allowed")

    def test_demo_installer_gate_owned_keys(self):
        for k in ("ECHO_BUILD_NUMBER", "ECHO_BUILD_COMMIT", "ECHO_UPDATE_BASE_URL"):
            self.bad("demo-installer 7", f"{k}=1", needle="owned by the gate")
        ok("test", "ECHO_BUILD_NUMBER=1")  # only the demo preset owns them


if __name__ == "__main__":
    unittest.main()
