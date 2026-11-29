"""T-6614: the worker-guard-v2 entry shim fails CLOSED on unreadable / unparsable input
(rulebook/policies/hook-failure-direction.md rules 1/3/4). Run as a subprocess, as the harness does.

The shim fires on every tool call of every seat, main thread included, so the well-formed
main-thread case (silent exit 0) is pinned here as hard as the denies.
"""

import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SHIM = os.path.join(HERE, "hooks", "worker-guard-v2.py")
PUSH = "pu" + "sh"


def run_shim(raw, *flags):
    return subprocess.run([sys.executable, *flags, SHIM], input=raw, capture_output=True,
                          text=True, timeout=60)


def bash(cmd, **extra):
    return dict({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/tmp"}, **extra)


class TestMalformedInputDenies(unittest.TestCase):
    def assertBlocked(self, r):
        self.assertEqual(r.returncode, 2, (r.stdout, r.stderr))
        self.assertEqual(r.stdout, "")
        lines = r.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, r.stderr)
        self.assertIn("BLOCKED (worker-guard, fail-closed", lines[0])

    def test_invalid_json(self):
        self.assertBlocked(run_shim("not-json"))

    def test_truncated_json(self):
        self.assertBlocked(run_shim('{"tool_name": "Bash"'))

    def test_empty_stdin(self):
        self.assertBlocked(run_shim(""))

    def test_whitespace_only_stdin(self):
        self.assertBlocked(run_shim("  \n"))

    def test_json_array(self):
        self.assertBlocked(run_shim("[]"))

    def test_json_scalar_and_null(self):
        for raw in ("null", "123", '"x"'):
            with self.subTest(raw=raw):
                self.assertBlocked(run_shim(raw))

    def test_invalid_json_mentioning_agent_type(self):
        self.assertBlocked(run_shim('agent_type {'))

    def test_unreadable_stdin(self):
        # stdin closed: read() raises, which must deny rather than allow
        r = subprocess.run([sys.executable, SHIM], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=60, close_fds=True,
                           preexec_fn=lambda: os.close(0))
        self.assertEqual(r.returncode, 2, (r.stdout, r.stderr))
        self.assertIn("BLOCKED (worker-guard, fail-closed", r.stderr)


class TestWellFormedUnchanged(unittest.TestCase):
    def test_main_thread_bash_is_silent_allow(self):
        r = run_shim(json.dumps(bash(f"git {PUSH} origin main")))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_main_thread_empty_object_allows(self):
        r = run_shim("{}")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_main_thread_does_not_import_the_guard(self):
        r = run_shim(json.dumps(bash("ls")), "-X", "importtime")
        self.assertEqual(r.returncode, 0)
        imported = {ln.rsplit("|", 1)[-1].strip() for ln in r.stderr.splitlines() if "|" in ln}
        self.assertFalse(imported & {"worker_guard_v2", "_failclosed", "json", "re"}, imported)

    def test_subagent_denied_command_still_denied(self):
        r = run_shim(json.dumps(bash(f"git {PUSH} origin main", agent_type="implementer")))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_subagent_harmless_command_still_allowed(self):
        r = run_shim(json.dumps(bash("git status", agent_type="implementer")))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_unicode_escaped_agent_type_is_still_a_subagent(self):
        raw = json.dumps(bash(f"git {PUSH} origin main", agent_type="implementer"))
        raw = raw.replace('"agent_type"', '"\\u0061gent_type"')
        r = run_shim(raw)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class TestObjectPredicateMatchesJson(unittest.TestCase):
    """The shim's `_json`-based object check must agree with json.loads on what is one object."""

    def test_parity_with_json_loads(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("wg_entry_t6614", SHIM)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cases = ["{}", " {} ", '\n{"a": [1, 2.5, null, true, "x\\u00e9"]}\r\n', '{"a": NaN}',
                 '{"a": -Infinity}', "", " ", "{", "{}}", "{} {}", "{}x", "[]", "null", "1", '"s"',
                 "﻿{}", '{"a": "\x01"}', "{'a': 1}", '{"a": 1,}', "[" * 5000 + "]" * 5000,
                 '{"a":' * 5000 + "1" + "}" * 5000, "\x0b{}", " {}"]
        for raw in cases:
            try:
                expected = isinstance(json.loads(raw), dict)
            except Exception:
                expected = False
            with self.subTest(raw=raw[:30]):
                self.assertEqual(mod._is_json_object(raw), expected)


class TestEntryRoutesThroughFailclosed(unittest.TestCase):
    def test_entry_calls_failclosed_run(self):
        import ast

        with open(SHIM) as f:
            tree = ast.parse(f.read())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "run"
                 and isinstance(n.func.value, ast.Name) and n.func.value.id == "_failclosed"]
        self.assertTrue(calls)


if __name__ == "__main__":
    unittest.main()
