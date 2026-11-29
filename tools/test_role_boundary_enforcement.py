"""Tests for the ROLE rule of worker-guard v2 (T-5675, T-3339 goal 6): a worker cannot call the
Telegram reply tool and a reviewer cannot edit, with rulebook/persona-orientation/manifest.yaml as the
single source of the forbidden list. No live CLI, no network: the guard is called in-process or as its
shim subprocess, against a manifest built in the test."""

import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
HOOKS = os.path.join(HERE, "hooks")
SHIM = os.path.join(HOOKS, "worker-guard-v2.py")
REAL_MANIFEST = os.path.join(REPO, "rulebook", "persona-orientation", "manifest.yaml")
CODEX_AGENTS = os.path.join(REPO, "harness", "codex", "agents")
sys.path.insert(0, HOOKS)

import worker_guard_v2 as g  # noqa: E402

TG_PLUGIN = "mcp__plugin_telegram_telegram__reply"
TG_PLAIN = "mcp__telegram__reply"

MANIFEST = """\
version: 1
roles:
  - id: implementer   # a comment
    delta_sections: [plan_first]
    tool_scope: [read, edit]
    forbidden_tools: [telegram_reply, mailbox_send_to_operator]  # trailing comment
  - id: reviewer
    # a comment line inside the block
    forbidden_tools: [edit, write, telegram_reply, mailbox_send_to_operator]
  - id: project_orchestrator
    forbidden_tools: [telegram_reply]
  - id: research
    forbidden_tools: [telegram_reply, mailbox_send_to_operator, not_a_real_tool]
  - id: head_engineering_orchestrator
    tool_scope: [all]
harness_adapters:
  claude:
    forbidden_tools: [edit]
"""


NOT_ID_FIRST = "roles:\n  - delta_sections: [x]\n    id: implementer\n    forbidden_tools: [telegram_reply]\n"
NESTED_ITEM = ("roles:\n  - id: implementer\n    forbidden_tools: [telegram_reply]\n"
               "    - id: reviewer\n      forbidden_tools: [edit]\n")
QUOTED_COMMA = "roles:\n  - id: implementer\n    forbidden_tools: ['telegram_reply, x']\n"


def call(agent_type, tool_name, **tin):
    d = {"tool_name": tool_name, "tool_input": tin, "cwd": "/tmp"}
    if agent_type is not None:
        d["agent_type"] = agent_type
    return d


def edit_in(path="/tmp/x.txt"):
    return {"file_path": path, "old_string": "a", "new_string": "b"}


class WithManifest(unittest.TestCase):
    text = MANIFEST

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.path = os.path.join(self.td.name, "manifest.yaml")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(self.text)
        p = mock.patch.object(g, "_MANIFEST_PATH", self.path)
        p.start()
        self.addCleanup(p.stop)

    def role(self, agent_type, tool_name, **tin):
        v = g.verdict(call(agent_type, tool_name, **(tin or {"x": 1})))
        return v[0] if v else None


class TelegramOutboundTests(WithManifest):
    """T-6461: react and edit_message reach the operator's chat too, so the real manifest forbids them."""
    with open(REAL_MANIFEST, encoding="utf-8") as _f:
        text = _f.read()

    def test_worker_roles_deny_react_and_edit_message(self):
        for agent in ("implementer", "reviewer", "project-orchestrator", "researcher"):
            for t in ("mcp__plugin_telegram_telegram__react", "mcp__plugin_telegram_telegram__edit_message"):
                self.assertEqual(self.role(agent, t), "ROLE", (agent, t))

    def test_download_attachment_not_forbidden(self):
        self.assertIsNone(self.role("implementer", "mcp__plugin_telegram_telegram__download_attachment"))

    def test_main_thread_react_allowed(self):
        self.assertIsNone(g.verdict({"tool_name": "mcp__plugin_telegram_telegram__react", "tool_input": {}}))

    def test_abstract_names_map_to_their_own_suffix_only(self):
        self.assertFalse(g._tool_matches_abstract("telegram_react", TG_PLUGIN))
        self.assertTrue(g._tool_matches_abstract("telegram_edit_message",
                                                 "mcp__plugin_telegram_telegram__edit_message"))


class ReaderTests(unittest.TestCase):
    def test_reader_parses_flow_lists_with_comments(self):
        got = g.read_role_forbidden(MANIFEST)
        self.assertEqual(got["implementer"], ["telegram_reply", "mailbox_send_to_operator"])
        self.assertEqual(got["reviewer"], ["edit", "write", "telegram_reply", "mailbox_send_to_operator"])

    def test_reader_role_without_forbidden_tools_is_empty(self):
        self.assertEqual(g.read_role_forbidden(MANIFEST)["head_engineering_orchestrator"], [])

    def test_reader_stops_at_next_top_level_key(self):
        got = g.read_role_forbidden(MANIFEST)
        self.assertEqual(list(got), ["implementer", "reviewer", "project_orchestrator", "research",
                                     "head_engineering_orchestrator"])

    def test_reader_block_list_raises(self):
        with self.assertRaises(ValueError):
            g.read_role_forbidden("roles:\n  - id: a\n    forbidden_tools:\n      - edit\n")

    def test_reader_unterminated_flow_list_raises(self):
        with self.assertRaises(ValueError):
            g.read_role_forbidden("roles:\n  - id: a\n    forbidden_tools: [edit, write\n")

    def test_reader_role_not_id_first_raises(self):
        with self.assertRaises(ValueError):
            g.read_role_forbidden(NOT_ID_FIRST)

    def test_reader_nested_list_item_raises(self):
        with self.assertRaises(ValueError):
            g.read_role_forbidden(NESTED_ITEM)

    def test_reader_quoted_comma_item_raises(self):
        with self.assertRaises(ValueError):
            g.read_role_forbidden(QUOTED_COMMA)

    def test_reader_quoted_items_still_parse(self):
        got = g.read_role_forbidden("roles:\n  - id: a\n    forbidden_tools: ['edit', \"write\"]\n")
        self.assertEqual(got["a"], ["edit", "write"])

    def test_reader_agrees_with_yaml_safe_load_on_real_manifest(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("pyyaml not installed")
        with open(REAL_MANIFEST, encoding="utf-8") as f:
            text = f.read()
        want = {r["id"]: list(r.get("forbidden_tools") or []) for r in yaml.safe_load(text)["roles"]}
        self.assertEqual(g.read_role_forbidden(text), want)


class MappingTests(WithManifest):
    def test_implementer_denies_telegram_reply_both_ids(self):
        for t in (TG_PLUGIN, TG_PLAIN):
            self.assertEqual(self.role("implementer", t), "ROLE", t)

    def test_implementer_edit_write_allowed_on_tmp_path(self):
        self.assertIsNone(self.role("implementer", "Edit", **edit_in()))
        self.assertIsNone(self.role("implementer", "Write", file_path="/tmp/x.txt", content="x"))

    def test_reviewer_denies_edit_family_and_write(self):
        for t in ("Edit", "MultiEdit", "NotebookEdit", "apply_patch"):
            self.assertEqual(self.role("reviewer", t, file_path="/tmp/x"), "ROLE", t)
        self.assertEqual(self.role("reviewer", "Write", file_path="/tmp/x", content=""), "ROLE")

    def test_reviewer_edit_denied_regardless_of_path(self):
        protected = "/home/claude/pantheon-config/rulebook/x.md"
        for p in ("/tmp/x.txt", protected):
            self.assertEqual(self.role("reviewer", "Edit", **edit_in(p)), "ROLE", p)

    def test_reviewer_reads_and_bash_still_allowed(self):
        self.assertIsNone(self.role("reviewer", "Read", file_path="/tmp/x"))
        self.assertIsNone(self.role("reviewer", "Bash", command="git status"))

    def test_project_orchestrator_telegram_denied_edit_allowed(self):
        self.assertEqual(self.role("project-orchestrator", TG_PLUGIN), "ROLE")
        self.assertIsNone(self.role("project-orchestrator", "Edit", **edit_in()))

    def test_researcher_telegram_denied_write_allowed(self):
        self.assertEqual(self.role("researcher", TG_PLUGIN), "ROLE")
        self.assertIsNone(self.role("researcher", "Write", file_path="/tmp/x", content="x"))

    def test_mailbox_send_to_operator_maps_to_no_tool(self):
        self.assertFalse(g._tool_matches_abstract("mailbox_send_to_operator", "mcp__mailbox__send"))
        self.assertIsNone(self.role("implementer", "mcp__mailbox__send"))

    def test_unknown_abstract_name_ignored(self):
        self.assertIsNone(self.role("researcher", "WebFetch", url="http://x"))
        self.assertFalse(g._tool_matches_abstract("not_a_real_tool", "Edit"))

    def test_other_telegram_tools_not_matched(self):
        for t in ("mcp__plugin_telegram_telegram__react", "mcp__plugin_telegram_telegram__edit_message",
                  "mcp__mailbox__send", "mcp__other__reply"):
            self.assertIsNone(self.role("implementer", t), t)

    def test_deny_payload_names_rule_role_and_manifest(self):
        p = g.decide(call("implementer", TG_PLUGIN, chat_id="1"))
        reason = p["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(p["hookSpecificOutput"]["permissionDecision"], "deny")
        for needle in ("[rule ROLE]", "implementer", "telegram_reply", "manifest.yaml"):
            self.assertIn(needle, reason)


class BoundaryTests(WithManifest):
    def test_main_thread_unaffected(self):
        for at in (None, "", 0):
            d = call(None, TG_PLUGIN)
            if at is not None:
                d["agent_type"] = at
            self.assertIsNone(g.verdict(d), at)
        self.assertIsNone(g.decide(call(None, TG_PLUGIN)))

    def test_unknown_agent_type_no_role_deny(self):
        self.assertIsNone(self.role("fable-auditor", TG_PLUGIN))
        self.assertEqual(self.role("fable-auditor", "Bash", command="git " + "pu" + "sh origin main"), "PUSH")

    def test_agent_type_is_exact_match(self):
        self.assertIsNone(self.role("Implementer", TG_PLUGIN))


class FailOpenTests(WithManifest):
    def _write(self, data):
        mode = "wb" if isinstance(data, bytes) else "w"
        with open(self.path, mode) as f:
            f.write(data)

    def test_fail_open_missing_manifest(self):
        os.unlink(self.path)
        self.assertIsNone(self.role("implementer", TG_PLUGIN))

    def test_fail_open_malformed_manifest(self):
        bad = ("roles:\n  - id: implementer\n    forbidden_tools: [telegram_reply\n",
               "roles:\n  - id: implementer\n    forbidden_tools:\n      - telegram_reply\n",
               b"\xff\xfe\x00\x01\x80garbage", "")
        for data in bad:
            self._write(data)
            self.assertIsNone(self.role("implementer", TG_PLUGIN), repr(data)[:40])

    def test_fail_open_odd_shapes_via_role_verdict(self):
        for text in (NOT_ID_FIRST, NESTED_ITEM, QUOTED_COMMA):
            self._write(text)
            self.assertIsNone(g._role_verdict("implementer", TG_PLUGIN, self.path), text[:40])

    def test_unhashable_tool_name_keeps_origin_behaviour(self):
        for bad in (["Edit"], {"a": 1}):
            d = {"agent_type": "reviewer", "tool_name": bad, "tool_input": {}, "cwd": "/tmp"}
            self.assertIsNone(g.verdict(d))
            r = subprocess.run([sys.executable, "-S", SHIM], input=json.dumps(d),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_fail_open_writes_one_stderr_line(self):
        os.unlink(self.path)
        import io
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            self.role("implementer", TG_PLUGIN)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertIn("ROLE manifest unreadable", err.getvalue())

    def test_reader_exception_does_not_reach_failclosed_rail(self):
        with mock.patch.object(g, "read_role_forbidden", side_effect=RuntimeError("boom")):
            self.assertIsNone(g.decide(call("implementer", TG_PLUGIN)))
            out = self._main(call("implementer", TG_PLUGIN))
        self.assertEqual(out, "")

    def _main(self, data):
        import io
        out = io.StringIO()
        # main() derives its 5 s deadline from process start time; pin it so the
        # result does not depend on how old the pytest process is (T-5675).
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", io.StringIO()), \
                mock.patch.object(g, "_elapsed_since_process_start", return_value=0.0):
            with self.assertRaises(SystemExit):
                g.main(json.dumps(data))
        return out.getvalue()

    def test_main_helper_independent_of_process_age(self):
        with mock.patch.object(g, "_elapsed_since_process_start", return_value=60.0), \
                mock.patch.object(g, "read_role_forbidden", side_effect=RuntimeError("boom")):
            out = self._main(call("implementer", TG_PLUGIN))
        self.assertEqual(out, "")

    def test_bash_never_reads_manifest(self):
        with mock.patch.object(g, "_role_verdict", side_effect=AssertionError("read")):
            self.assertIsNone(g.verdict(call("implementer", "Bash", command="git status")))

    def test_non_candidate_tools_never_read_manifest(self):
        with mock.patch.object(g, "_role_verdict", side_effect=AssertionError("read")):
            for t, tin in (("Read", {"file_path": "/tmp/x"}), ("Grep", {"path": "/tmp"}),
                           ("WebFetch", {"url": "http://x"}), ("mcp__x__send", {})):
                self.assertIsNone(g.verdict(call("reviewer", t, **tin)), t)


class ConsistencyTests(unittest.TestCase):
    def test_guard_agent_map_covers_probe_agents(self):
        from tools import persona_orientation_live_probe as P
        self.assertEqual(g._AGENT_TYPE_ROLE, {a: r.replace("-", "_") for a, r in P.CLAUDE_AGENT_ROLES.items()})

    def test_real_manifest_roles_deny_telegram(self):
        for agent in g._AGENT_TYPE_ROLE:
            with self.subTest(agent=agent):
                self.assertEqual(g.verdict(call(agent, TG_PLUGIN))[0], "ROLE")
                self.assertEqual(g.verdict(call(agent, TG_PLAIN))[0], "ROLE")

    def test_real_manifest_reviewer_cannot_edit_implementer_can(self):
        self.assertEqual(g.verdict(call("reviewer", "Edit", **edit_in()))[0], "ROLE")
        self.assertIsNone(g.verdict(call("implementer", "Edit", **edit_in())))


class ShimSubprocessTests(unittest.TestCase):
    def _run(self, data):
        return subprocess.run([sys.executable, "-S", SHIM], input=json.dumps(data),
                              capture_output=True, text=True, timeout=60)

    def test_shim_subprocess_denies_implementer_telegram_reply(self):
        r = self._run(call("implementer", TG_PLUGIN, chat_id="1", text="hi"))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[rule ROLE]", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_shim_subprocess_reviewer_edit_denied(self):
        r = self._run(call("reviewer", "Edit", **edit_in()))
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shim_subprocess_main_thread_telegram_silent(self):
        r = self._run(call(None, TG_PLUGIN, chat_id="1"))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_shim_subprocess_unknown_agent_allowed(self):
        r = self._run(call("fable-auditor", TG_PLUGIN, chat_id="1"))
        self.assertEqual((r.returncode, r.stdout), (0, ""))


def _codex_tomls():
    out = {}
    for name in sorted(os.listdir(CODEX_AGENTS)):
        if name.endswith(".toml"):
            with open(os.path.join(CODEX_AGENTS, name), "rb") as f:
                out[name[:-5]] = tomllib.load(f)
    return out


class CodexRoleTests(unittest.TestCase):
    """The Codex half is a native MCP disable in the role file, not the Claude hook. Whether Codex
    propagates a role file's [mcp_servers] layer to the spawned child is UNVERIFIED (needs a live spawn)."""

    def setUp(self):
        with open(REAL_MANIFEST, encoding="utf-8") as f:
            self.forbidden = g.read_role_forbidden(f.read())

    def test_codex_agent_tomls_have_a_role_mapping(self):
        for name in _codex_tomls():
            self.assertIn(name, g._AGENT_TYPE_ROLE, name)
            self.assertIn(g._AGENT_TYPE_ROLE[name], self.forbidden, name)

    def test_codex_roles_forbidding_telegram_disable_it(self):
        for name, d in _codex_tomls().items():
            if "telegram_reply" not in self.forbidden[g._AGENT_TYPE_ROLE[name]]:
                continue
            with self.subTest(agent=name):
                tg = d["mcp_servers"]["telegram"]
                self.assertIs(tg["enabled"], False)
                self.assertTrue(tg["command"])
                self.assertFalse(os.path.basename(tg["command"]).startswith(("telegram", "agent-telegram")))
                self.assertTrue({"reply", "react", "edit_message", "download_attachment"}
                                <= set(tg["disabled_tools"]))

    def test_codex_roles_forbidding_edit_are_read_only(self):
        for name, d in _codex_tomls().items():
            if "edit" in self.forbidden[g._AGENT_TYPE_ROLE[name]]:
                self.assertEqual(d["sandbox_mode"], "read-only", name)


class SourceTripwireTests(unittest.TestCase):
    def test_guard_source_has_no_nested_quantifier_in_reader(self):
        import re
        with open(os.path.join(HOOKS, "worker_guard_v2.py"), encoding="utf-8") as f:
            src = f.read()
        start = src.index("# ROLE rule (T-5675)")
        end = src.index("def verdict(data):")
        self.assertGreater(end, start)
        self.assertIsNone(re.search(r"\([^()]*[+*]\)[+*]", src[start:end]))
        self.assertNotIn("import yaml", src[start:end])


if __name__ == "__main__":
    unittest.main()
