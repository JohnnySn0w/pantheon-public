"""build_gate argv parsing: allowlist, canonical re-emission, and the adversarial refusals."""
from __future__ import annotations

import unittest

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import BASE, make_cfg, parse, run_cmd


def refused(tc: unittest.TestCase, cmd: str, needle: str | None = None, cfg=None):
    with tc.assertRaises(bg.Refusal) as cm:
        parse(cmd, cfg)
    if needle:
        tc.assertIn(needle, str(cm.exception))
    return str(cm.exception)


class CommandTextTest(unittest.TestCase):
    def test_nul_cr_lf_tab_unicode_refused(self):
        for bad in ("run x\x00y", "run x\ny", "run x\ry", "run x\ty", "run xéy", "run   x"):
            with self.assertRaises(bg.Refusal):
                bg.split_command(bad)

    def test_overlong_refused(self):
        with self.assertRaises(bg.Refusal):
            bg.split_command("run " + "a" * bg.MAX_COMMAND_BYTES)

    def test_unbalanced_quote_refused(self):
        with self.assertRaises(bg.Refusal):
            bg.split_command("run 'abc")

    def test_empty_refused(self):
        with self.assertRaises(bg.Refusal):
            bg.split_command("   ")

    def test_no_shell_metacharacters_become_argv(self):
        toks = bg.split_command("run a ; rm -rf / && echo $(id)")
        self.assertIn(";", toks)  # plain tokens; refused later by the grammar, never executed
        refused(self, run_cmd("test -p echo ; id"))


class CargoAllowlistTest(unittest.TestCase):
    def test_canonical_reemission_order(self):
        job = parse(run_cmd("test --workspace --release --all-targets -p b -p a --features x,y --lib"))
        self.assertEqual(job.argv, ["cargo", "test", "-p", "b", "-p", "a", "--lib", "--features", "x,y",
                                    "--all-targets", "--release", "--workspace"])
        self.assertEqual(job.klass, "gate")
        self.assertEqual(job.lane, "gate-default")

    def test_test_trailing_passthrough_unparsed(self):
        job = parse(run_cmd("test -p echo -- --exact foo::bar --nocapture --test-threads=2 --config=x"))
        self.assertEqual(job.argv[-6:], ["--", "--exact", "foo::bar", "--nocapture", "--test-threads=2",
                                         "--config=x"])

    def test_clippy_dwarnings_only(self):
        job = parse(run_cmd("clippy --all-targets -- -D warnings"))
        self.assertEqual(job.argv[-3:], ["--", "-D", "warnings"])
        refused(self, run_cmd("clippy -- -A warnings"))
        refused(self, run_cmd("clippy -- -D warnings -D x"))
        refused(self, run_cmd("clippy -- -D warnings --config=x"))

    def test_trailing_refused_for_check_build_fmt_xwin(self):
        for body in ("check -- --x", "build -- --x", "fmt --check -- --x", "xwin build -- x"):
            refused(self, run_cmd(body), "trailing")

    def test_fmt_requires_check_and_only_p(self):
        self.assertEqual(parse(run_cmd("fmt --check -p echo")).argv, ["cargo", "fmt", "-p", "echo", "--check"])
        refused(self, run_cmd("fmt"), "--check")
        refused(self, run_cmd("fmt --check --release"))
        refused(self, run_cmd("fmt --check --all"))

    def test_no_fail_fast_only_for_test(self):
        parse(run_cmd("test --no-fail-fast"))
        refused(self, run_cmd("build --no-fail-fast"))

    def test_xwin_supplies_fixed_target(self):
        for sub in ("check", "clippy", "build"):
            job = parse(run_cmd(f"xwin {sub} -p echo"))
            self.assertEqual(job.argv[:5], ["cargo", "xwin", sub, "--target", "x86_64-pc-windows-msvc"])
        refused(self, run_cmd("xwin test"))
        refused(self, run_cmd("xwin"))
        refused(self, run_cmd("xwin build --target x86_64-pc-windows-msvc"))

    def test_disallowed_subcommands(self):
        for body in ("run", "install", "tauri build", "publish", "doc", "bench", "fix", "clean", "metadata",
                     "+nightly test", "rustc", "TEST", "test2"):
            refused(self, run_cmd(body))


class RefusedOptionTest(unittest.TestCase):
    def test_named_refusals_before_and_after_dashdash(self):
        for bad in ("--config x", "--config=x", "--target-dir x", "--target-dir=x", "--manifest-path x",
                    "--manifest-path=Cargo.toml", "-Zfoo", "-Z foo", "-Z", "+nightly", "--target x",
                    "--offline", "--frozen", "--locked", "--jobs 1", "-j1", "--profile dev", "--bin x",
                    "--all", "--exclude x", "--package x", "--package=--config"):
            refused(self, run_cmd(f"test {bad}"))
            refused(self, run_cmd(f"build -p echo {bad}"))

    def test_gate_option_smuggling(self):
        for extra in ("--config x", "--target-dir x", "-Zfoo", "--manifest-path x", "+nightly"):
            refused(self, run_cmd("test", extra), "unknown option")

    def test_abbreviations_and_equals_forms(self):
        for bad in ("--conf x", "--rel", "--rele", "--work", "--lib=true", "--release=1", "--feat x",
                    "--features=a", "-p=echo", "-pecho", "--test=x", "--example=x", "--no-fail"):
            refused(self, run_cmd(f"test {bad}"))
        for opt in ("--bas x", "--base=" + BASE, "--lane=gate-x", "--env=A=B", "--timeout=5", "--tim 5"):
            with self.assertRaises(bg.Refusal):
                parse(f"run echo-prismatic --base {BASE} {opt} -- test")

    def test_repeated_flags(self):
        for bad in ("--release --release", "--lib --lib", "--features a --features b",
                    "--all-targets --all-targets", "--workspace --workspace"):
            refused(self, run_cmd(f"test {bad}"), "repeated")
        with self.assertRaises(bg.Refusal):
            parse(f"run echo-prismatic --base {BASE} --base {BASE} -- test")
        with self.assertRaises(bg.Refusal):
            parse(f"run echo-prismatic --base {BASE} --lane gate-a --lane gate-b -- test")

    def test_repeatable_values_are_capped(self):
        parse(run_cmd("test " + " ".join(f"-p c{i}" for i in range(8))))
        refused(self, run_cmd("test " + " ".join(f"-p c{i}" for i in range(9))), "too many")

    def test_values_may_not_start_with_dash_or_be_odd(self):
        for bad in ("-p --config", "-p -x", "--test --release", "--example -x", "--features -x",
                    "--features a,,b", "--features ,a", "-p a/b", "-p a.b", "-p ''", "-p " + "a" * 65,
                    "-p $(id)", "-p a;b", "-p a`b`"):
            refused(self, run_cmd(f"test {bad}"))

    def test_option_without_value(self):
        refused(self, run_cmd("test -p"), "needs a value")
        refused(self, run_cmd("test --features"), "needs a value")

    def test_dashdash_structure(self):
        with self.assertRaises(bg.Refusal):
            parse(f"run echo-prismatic --base {BASE} test -p echo")  # no --
        with self.assertRaises(bg.Refusal):
            parse(f"run echo-prismatic --base {BASE} --")  # empty body
        job = parse(f"run echo-prismatic --base {BASE} -- test -- -- --x")
        self.assertEqual(job.argv, ["cargo", "test", "--", "--", "--x"])

    def test_quoted_tokens_cannot_hide_an_option(self):
        refused(self, run_cmd("test '--config' x"))
        refused(self, run_cmd('test "-Z" foo'))
        refused(self, run_cmd("test -p 'echo --config x'"))


class GateOptionTest(unittest.TestCase):
    def test_base_must_be_full_lowercase_sha(self):
        for bad in ("abc", "A" * 40, "a" * 39, "a" * 41, "g" * 40, "HEAD", "main", "-" + "a" * 39):
            with self.assertRaises(bg.Refusal):
                parse(f"run echo-prismatic --base {bad} -- test")
        with self.assertRaises(bg.Refusal):
            parse("run echo-prismatic -- test")  # --base required

    def test_repo_allowlist(self):
        for repo in ("nope", "../x", "ECHO", "echo prismatic", "-x"):
            with self.assertRaises(bg.Refusal):
                parse(f"run {repo} --base {BASE} -- test")

    def test_lane_names(self):
        self.assertEqual(parse(run_cmd("test", "--lane gate-abc-1")).lane, "gate-abc-1")
        for bad in ("release", "demo-installer", "gate-", "gate-A", "gate-" + "a" * 25, "x", "../gate-a",
                    "gate-a/b", "gate-a.b"):
            with self.assertRaises(bg.Refusal):
                parse(run_cmd("test", f"--lane {bad}"))

    def test_timeout_overridable_down_only(self):
        self.assertEqual(parse(run_cmd("test")).timeout_min, 60)
        self.assertEqual(parse(run_cmd("test", "--timeout 5")).timeout_min, 5)
        self.assertEqual(parse(run_cmd("presmoke")).timeout_min, 90)
        self.assertEqual(parse(run_cmd("presmoke", "--timeout 90")).timeout_min, 90)
        for bad in ("0", "61", "-1", "05", "1e1", "x", "99999"):
            with self.assertRaises(bg.Refusal):
                parse(run_cmd("test", f"--timeout {bad}"))
        with self.assertRaises(bg.Refusal):
            parse(run_cmd("presmoke", "--timeout 91"))
        self.assertEqual(parse(run_cmd("release")).timeout_min, 60)
        self.assertEqual(parse(run_cmd("demo-installer 5")).timeout_min, 90)


class ArtifactSpecTest(unittest.TestCase):
    def test_build_example_artifacts(self):
        job = parse(run_cmd("build --example demo --release"))
        self.assertEqual(job.artifacts, [("demo", "{target}/release/examples/demo")])
        job = parse(run_cmd("build --example demo"))
        self.assertEqual(job.artifacts, [("demo", "{target}/debug/examples/demo")])

    def test_xwin_example_artifact_has_exe_and_triple(self):
        job = parse(run_cmd("xwin build --example demo --release"))
        self.assertEqual(job.artifacts, [("demo.exe", "{target}/x86_64-pc-windows-msvc/release/examples/demo.exe")])

    def test_no_example_no_artifact(self):
        self.assertEqual(parse(run_cmd("build -p echo")).artifacts, [])
        self.assertEqual(parse(run_cmd("test --example x")).artifacts, [])

    def test_release_artifact_and_argv(self):
        job = parse(run_cmd("release"))
        self.assertEqual(job.argv, ["cargo", "build", "--release", "-p", "echo", "--bin", "echo"])
        self.assertEqual(job.artifacts, [("echo", "{target}/release/echo")])
        self.assertEqual(job.klass, "release")


if __name__ == "__main__":
    unittest.main()
