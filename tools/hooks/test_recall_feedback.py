#!/usr/bin/env python3
"""Hermetic tests for the recall-feedback PreToolUse hook (T-1090)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HOOK = Path(__file__).resolve().parent / "recall-feedback.py"
_spec = importlib.util.spec_from_file_location("recall_feedback", _HOOK)
recall = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = recall
_spec.loader.exec_module(recall)


def _write_mem(
    d: Path, name: str, mem_type: str, description: str, body: str,
    *, triggers: tuple[str, ...] = (),
) -> None:
    trigger_lines = "".join(f"  - {trigger}\n" for trigger in triggers)
    trigger_block = f"triggers:\n{trigger_lines}" if triggers else ""
    (d / name).write_text(
        f"---\nname: {name}\ndescription: {description}\n{trigger_block}metadata:\n"
        f"  node_type: memory\n  type: {mem_type}\n---\n\n{body}\n",
        encoding="utf-8",
    )


class TestCommandArgv(unittest.TestCase):
    def test_script_command_normalizes_to_script_and_risky_verb(self) -> None:
        surface = recall.build_surface(
            "Bash", {"command": "python3 tools/ticket.py resolve T-1088"}
        )
        [invocation] = surface.invocations
        self.assertEqual(invocation.argv, ("ticket.py", "resolve", "T-1088"))
        self.assertEqual(invocation.risky_verb, "ticket.py:resolve")

    def test_heredoc_bodies_are_data_not_commands(self) -> None:
        surface = recall.build_surface("Bash", {"command": (
            "python3 - <<'PY'\n"
            "git merge dangerous-branch\n"
            "tools/ticket.py resolve T-9999\n"
            "PY\n"
            "git status\n"
        )})
        argvs = [inv.argv for inv in surface.invocations]
        self.assertIn(("python3", "-", "<<'PY'"), argvs)
        self.assertFalse(any("merge" in inv.argv or "T-9999" in inv.argv for inv in surface.invocations))

    def test_quoted_prose_is_not_argv_trigger_material(self) -> None:
        surface = recall.build_surface(
            "Bash", {"command": 'git commit -m "then git merge the next branch"'}
        )
        [invocation] = surface.invocations
        self.assertEqual(
            invocation.argv,
            ("git", "commit", "-m", "then git merge the next branch"),
        )
        self.assertEqual(invocation.quoted, (False, False, False, True))
        self.assertEqual(invocation.risky_verb, "git:commit")

    def test_chained_commands_drop_reads_and_keep_the_risky_verb(self) -> None:
        surface = recall.build_surface(
            "Bash", {"command": "git log -1 && git branch -D stale"}
        )
        self.assertEqual(
            [inv.risky_verb for inv in surface.invocations],
            ["git:branch"],
        )

    def test_edit_surface_keeps_exact_path(self) -> None:
        surface = recall.build_surface("Edit", {"file_path": "/repo/sop/standard/x.md"})
        [invocation] = surface.invocations
        self.assertEqual(invocation.paths, ("/repo/sop/standard/x.md",))
        self.assertEqual(invocation.risky_verb, "edit")

    def test_readonly_bash_is_not_an_about_to_act_surface(self) -> None:
        self.assertEqual(
            recall.build_surface("Bash", {"command": "cat sop/standard/x.md"}).invocations,
            (),
        )
        self.assertEqual(
            recall.build_surface("Bash", {"command": "gh pr view 123"}).invocations,
            (),
        )
        [merge] = recall.build_surface("Bash", {"command": "gh pr merge 123"}).invocations
        self.assertEqual(merge.risky_verb, "gh:pr:merge")


class TestExplicitTriggers(unittest.TestCase):
    def test_accepts_specific_command_path_and_id_patterns(self) -> None:
        self.assertIsNotNone(recall.parse_trigger("command: git branch -D"))
        self.assertIsNotNone(recall.parse_trigger("path: sop/standard/*.md"))
        self.assertIsNotNone(recall.parse_trigger("id: T-1088"))

    def test_rejects_common_or_broad_patterns(self) -> None:
        for raw in (
            "command: git log", "command: git diff", "command: git add",
            "command: gh pr", "path: /home/claude",
            "path: /home/claude/pantheon-config", "path: .claude",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(recall.parse_trigger(raw))


class TestQuotedTriggerValues(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _names(self, tool: str, tool_input: dict) -> list[str]:
        surface = recall.build_surface(tool, tool_input)
        return [m[0] for m in recall.match_memories(surface, self.d)]

    def test_quoted_path_values_match_double_and_single(self) -> None:
        _write_mem(self.d, "feedback_dq.md", "feedback", "dq", "b",
                   triggers=('path: "**/watch_runner.py"',))
        _write_mem(self.d, "feedback_sq.md", "feedback", "sq", "b",
                   triggers=("path: '**/watch_runner.py'",))
        names = self._names("Edit", {"file_path": "/repo/tools/watch_runner.py"})
        self.assertIn("feedback_dq", names)
        self.assertIn("feedback_sq", names)

    def test_quoted_command_value_matches(self) -> None:
        _write_mem(self.d, "feedback_cmd.md", "feedback", "cmd", "b",
                   triggers=('command: "git branch -D"',))
        self.assertIn("feedback_cmd", self._names("Bash", {"command": "git branch -D foo"}))

    def test_unquoted_forms_still_match(self) -> None:
        _write_mem(self.d, "feedback_uq.md", "feedback", "uq", "b",
                   triggers=("path: tools/watch_runner.py", "command: git branch -D"))
        self.assertIn("feedback_uq", self._names("Edit", {"file_path": "/repo/tools/watch_runner.py"}))
        self.assertIn("feedback_uq", self._names("Bash", {"command": "git branch -D foo"}))

    def test_unpaired_quote_left_as_is_and_does_not_crash(self) -> None:
        self.assertIsNone(recall.parse_trigger('command: "git branch -D'))
        _write_mem(self.d, "feedback_bad.md", "feedback", "bad", "b",
                   triggers=('command: "git branch -D', 'path: "**/watch_runner.py'))
        self.assertEqual(self._names("Bash", {"command": "git branch -D foo"}), [])
        self.assertEqual(self._names("Edit", {"file_path": "/repo/tools/watch_runner.py"}), [])

    def test_quoted_glob_frontmatter_is_valid_yaml(self) -> None:
        _write_mem(self.d, "feedback_yaml.md", "feedback", "yaml", "b",
                   triggers=('path: "**/watch_runner.py"', 'command: "git branch -D"'))
        text = (self.d / "feedback_yaml.md").read_text(encoding="utf-8")
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml is not None:
            front = text.split("---\n")[1]
            self.assertEqual(
                yaml.safe_load(front)["triggers"],
                [{"path": "**/watch_runner.py"}, {"command": "git branch -D"}],
            )
        self.assertIn("feedback_yaml", self._names("Edit", {"file_path": "/repo/tools/watch_runner.py"}))


class TestMatchMemories(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)
        _write_mem(self.d, "feedback_ticket.md", "feedback",
                   "ticket lifecycle footgun", "Use tools/ticket.py.",
                   triggers=("command: ticket.py resolve",))
        _write_mem(self.d, "project_watch.md", "project",
                   "Specialist actuation cron", "Some body text.",
                   triggers=("path: tools/watch_runner.py",))
        _write_mem(self.d, "reference_other.md", "reference",
                   "a reference about ticket.py", "ticket.py is referenced here too.",
                   triggers=("command: ticket.py resolve",))
        _write_mem(self.d, "feedback_unrelated.md", "feedback",
                   "the next a new home/claude", "Nothing relevant.")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_feedback_match(self) -> None:
        surface = recall.build_surface("Bash", {"command": "tools/ticket.py resolve T-1"})
        res = recall.match_memories(surface, self.d)
        names = [m[0] for m in res]
        self.assertIn("feedback_ticket", names)
        # reference type is excluded even though it contains the token.
        self.assertNotIn("reference_other", names)
        # unrelated feedback (no token) excluded.
        self.assertNotIn("feedback_unrelated", names)

    def test_project_type_included(self) -> None:
        surface = recall.build_surface("Edit", {"file_path": "/repo/tools/watch_runner.py"})
        res = recall.match_memories(surface, self.d)
        self.assertIn("project_watch", [m[0] for m in res])

    def test_id_trigger_ranks_above_command(self) -> None:
        _write_mem(
            self.d, "feedback_id.md", "feedback", "ticket-specific guard", "body",
            triggers=("id: T-1088",),
        )
        surface = recall.build_surface(
            "Bash", {"command": "tools/ticket.py resolve T-1088"}
        )
        res = recall.match_memories(surface, self.d)
        self.assertEqual(res[0][0], "feedback_id")

    def test_description_and_slug_never_act_as_implicit_triggers(self) -> None:
        surface = recall.build_surface(
            "Bash", {"command": "rm /home/claude/pantheon-config/the-next"}
        )
        self.assertNotIn("feedback_unrelated", [m[0] for m in recall.match_memories(surface, self.d)])

    def test_path_glob_matches_the_edited_file(self) -> None:
        _write_mem(
            self.d, "feedback_sop.md", "feedback", "restamp bindings", "body",
            triggers=("path: sop/standard/*.md",),
        )
        surface = recall.build_surface("Edit", {"file_path": "/repo/sop/standard/dispatch.md"})
        [match] = [m for m in recall.match_memories(surface, self.d) if m[0] == "feedback_sop"]
        self.assertEqual(match[1:], ("path:sop/standard/*.md", "restamp bindings", "edit"))

        quoted = recall.build_surface(
            "Bash", {"command": 'rm "sop/standard/dispatch.md"'}
        )
        self.assertIn("feedback_sop", [m[0] for m in recall.match_memories(quoted, self.d)])

    def test_empty_surface_no_match(self) -> None:
        self.assertEqual(recall.match_memories(recall.build_surface("Bash", {"command": ""}), self.d), [])


class TestReadmeTriggerSchemaClauses(unittest.TestCase):
    """Pin each clause of the README "Recall trigger schema" paragraph (T-6430)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _hit(self, trigger: str, command: str) -> bool:
        _write_mem(self.d, "feedback_pin.md", "feedback", "pin", "body", triggers=(trigger,))
        surface = recall.build_surface("Bash", {"command": command})
        return "feedback_pin" in [m[0] for m in recall.match_memories(surface, self.d)]

    # Clause 1: a command pattern needs at least two argv words.
    def test_single_word_command_pattern_is_rejected(self) -> None:
        self.assertIsNone(recall.parse_trigger("command: gated_merge.py"))
        self.assertIsNotNone(recall.parse_trigger("command: gated_merge.py --repo"))
        self.assertTrue(self._hit(
            "command: gated_merge.py --repo",
            "python3 tools/gated_merge.py --repo pantheon-config --pr 1",
        ))

    # README "shell globs per argv word" (fnmatchcase per word).
    def test_command_pattern_words_may_be_shell_globs(self) -> None:
        self.assertTrue(self._hit("command: git branch -*", "git branch -D x"))
        self.assertTrue(self._hit("command: git br*nch -D", "git branch -D x"))
        self.assertFalse(self._hit("command: git branch -*", "git branch x"))

    # Clause 2: path matches path-like argv words, quoted or not.
    def test_path_matches_quoted_and_unquoted_path_like_argv_words(self) -> None:
        for command in (
            "sed -i s/a/b/ 'tools/x.py'",
            'sed -i s/a/b/ "tools/x.py"',
            "sed -i s/a/b/ tools/x.py",
        ):
            with self.subTest(command=command):
                self.assertTrue(self._hit("path: tools/x.py", command))

    def test_non_path_like_word_does_not_count_as_path(self) -> None:
        self.assertIsNotNone(recall.parse_trigger("path: setup.py"))
        self.assertFalse(self._hit("path: setup.py", "rm setup.py"))

    def test_dot_tilde_and_home_prefixed_words_are_path_like_without_slash(self) -> None:
        # No `/` in any word: only the startswith arm of `_paths` admits them.
        self.assertTrue(self._hit("path: .env", "rm .env"))
        self.assertTrue(self._hit('path: "~foo*"', "rm ~foo.txt"))
        self.assertTrue(self._hit('path: "$HOME*x"', "rm $HOMEx"))

    # Clause 3: literal path inside a longer quoted string does not match;
    # a leading `**/` glob does, since `*` also matches spaces. Current
    # documented behaviour (README caveat), pinned deliberately.
    def test_literal_path_inside_longer_quoted_string_does_not_match(self) -> None:
        command = 'git commit -m "edit tools/x.py"'
        self.assertFalse(self._hit("path: tools/x.py", command))

    def test_leading_double_star_glob_matches_inside_quoted_string(self) -> None:
        command = 'git commit -m "edit tools/x.py"'
        self.assertTrue(self._hit('path: "**/x.py"', command))

    # Clause 4: IDs match exactly apart from case, and only as unquoted argv.
    def test_id_trigger_matches_exact_unquoted_case_insensitive_only(self) -> None:
        self.assertFalse(self._hit("id: T-1088", "ticket.py resolve 'T-1088'"))
        self.assertFalse(self._hit("id: T-1088", "ticket.py resolve T-10880"))
        self.assertTrue(self._hit("id: T-1088", "ticket.py resolve t-1088"))
        self.assertTrue(self._hit("id: T-1088", "ticket.py resolve T-1088"))


class TestEndToEndSubprocess(unittest.TestCase):
    """Drive the hook as a real subprocess (the actual stdin/stdout contract)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name) / "memory"
        self.d.mkdir()
        self._seen = tempfile.TemporaryDirectory()
        _write_mem(self.d, "feedback_ticket.md", "feedback",
                   "ticket lifecycle discipline", "Use tools/ticket.py, enforces frontmatter.",
                   triggers=("command: ticket.py file", "command: ticket.py resolve"))

    def tearDown(self) -> None:
        self._tmp.cleanup()
        self._seen.cleanup()

    def _run(self, payload: dict) -> tuple[int, str]:
        env = {"RECALL_MEMORY_DIR": str(self.d), "HOME": self._seen.name,
               "PATH": "/usr/bin:/bin",
               "RECALL_TELEMETRY_PATH": str(Path(self._seen.name) / "recall.jsonl")}
        # setup-python tool-cache interpreters need the loader path or
        # sys.executable exits 127 before the hook runs (self-hosted CI).
        if "LD_LIBRARY_PATH" in os.environ:
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        p = subprocess.run(
            [sys.executable, str(_HOOK)],
            input=json.dumps(payload), capture_output=True, text=True, env=env,
        )
        return p.returncode, p.stdout

    def test_injects_additional_context(self) -> None:
        rc, out = self._run({
            "tool_name": "Bash",
            "tool_input": {"command": "python3 tools/ticket.py file ..."},
            "session_id": "sess-1",
        })
        self.assertEqual(rc, 0)
        obj = json.loads(out)
        hso = obj["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertNotIn("permissionDecision", hso)  # T-4650: context only, no approval
        self.assertIn("feedback_ticket", hso["additionalContext"])
        self.assertIn("verify it still applies", hso["additionalContext"])

    def test_non_mutating_tool_no_output(self) -> None:
        rc, out = self._run({"tool_name": "Read", "tool_input": {"file_path": "tools/ticket.py"}})
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")

    def test_no_match_no_output(self) -> None:
        rc, out = self._run({
            "tool_name": "Edit",
            "tool_input": {"file_path": "/repo/totally/unrelated_xyz.md"},
            "session_id": "s",
        })
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")

    def test_dedup_is_per_pin_and_risky_verb(self) -> None:
        harmless = {
            "tool_name": "Bash",
            "tool_input": {"command": "tools/ticket.py list"},
            "session_id": "dedup-sess",
        }
        self.assertEqual(self._run(harmless)[1].strip(), "")

        file_payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "tools/ticket.py file --title x"},
            "session_id": "dedup-sess",
        }
        rc1, out1 = self._run(file_payload)
        self.assertIn("feedback_ticket", out1)
        rc2, out2 = self._run(file_payload)
        self.assertEqual(out2.strip(), "")

        # The same pin re-arms for a different risky verb in the same session.
        resolve_payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "tools/ticket.py resolve T-1088"},
            "session_id": "dedup-sess",
        }
        self.assertIn("feedback_ticket", self._run(resolve_payload)[1])

    def test_heredoc_and_quoted_prose_do_not_inject(self) -> None:
        cases = (
            "python3 - <<'PY'\ntools/ticket.py resolve T-1088\nPY\n",
            'git commit -m "remember to run tools/ticket.py resolve"',
        )
        for i, command in enumerate(cases):
            with self.subTest(command=command):
                _rc, out = self._run({
                    "tool_name": "Bash", "tool_input": {"command": command},
                    "session_id": f"prose-{i}",
                })
                self.assertEqual(out.strip(), "")

    def test_injection_writes_content_free_measurement_row(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "tools/ticket.py resolve T-1088"},
            "session_id": "telemetry",
        }
        self.assertIn("feedback_ticket", self._run(payload)[1])
        [row] = [json.loads(line) for line in (Path(self._seen.name) / "recall.jsonl").read_text().splitlines()]
        self.assertEqual(row["pin"], "feedback_ticket")
        self.assertEqual(row["trigger"], "command:ticket.py resolve")
        self.assertEqual(row["risky_verb"], "ticket.py:resolve")
        self.assertEqual(row["tool"], "Bash")
        self.assertNotIn("description", row)

    def test_malformed_input_fails_open(self) -> None:
        env = {"RECALL_MEMORY_DIR": str(self.d), "HOME": self._seen.name,
               "PATH": "/usr/bin:/bin",
               "RECALL_TELEMETRY_PATH": str(Path(self._seen.name) / "recall.jsonl")}
        # setup-python tool-cache interpreters need the loader path or
        # sys.executable exits 127 before the hook runs (self-hosted CI).
        if "LD_LIBRARY_PATH" in os.environ:
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        p = subprocess.run(
            [sys.executable, str(_HOOK)],
            input="{not json", capture_output=True, text=True, env=env,
        )
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout.strip(), "")


class TestPrecisionCap(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)
        for i in range(5):
            _write_mem(self.d, f"feedback_{i}.md", "feedback",
                       f"settings guard {i}", "Careful with settings.json here.",
                       triggers=("path: **/settings.json",))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cap_applied_in_main_flow(self) -> None:
        # match_memories returns all 5; the MAX_SURFACED cap is applied in main.
        surface = recall.build_surface("Edit", {"file_path": "/repo/.claude/settings.json"})
        res = recall.match_memories(surface, self.d)
        self.assertEqual(len(res), 5)
        self.assertEqual(recall.MAX_SURFACED, 2)


class TestMeasuredPrecision(unittest.TestCase):
    """T-6430: pin the audit baseline and an adversarial after-corpus."""

    def test_before_after_precision_bar(self) -> None:
        self.assertEqual(recall.AUDIT_BASELINE_PRECISE, 24)
        self.assertEqual(recall.AUDIT_BASELINE_MATCHES, 58)
        self.assertAlmostEqual(
            recall.AUDIT_BASELINE_PRECISE / recall.AUDIT_BASELINE_MATCHES,
            0.4138,
            places=4,
        )

        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp)
            _write_mem(
                memory, "feedback_branch.md", "feedback", "branch deletion", "body",
                triggers=("command: git branch -D",),
            )
            _write_mem(
                memory, "feedback_sop.md", "feedback", "restamp SOP", "body",
                triggers=("path: sop/standard/*.md",),
            )
            positives = (
                ("Bash", {"command": "git branch -D stale"}),
                ("Edit", {"file_path": "/repo/sop/standard/testing.md"}),
            )
            negatives = (
                ("Bash", {"command": "git log --oneline"}),
                ("Bash", {"command": 'git commit -m "git branch -D stale"'}),
                ("Bash", {"command": "python3 - <<'PY'\ngit branch -D stale\nPY\n"}),
                ("Edit", {"file_path": "/home/claude/pantheon-config"}),
            )
            tp = sum(bool(recall.match_memories(recall.build_surface(t, i), memory)) for t, i in positives)
            fp = sum(bool(recall.match_memories(recall.build_surface(t, i), memory)) for t, i in negatives)
        self.assertEqual((tp, fp), (2, 0))
        self.assertEqual(tp / (tp + fp), 1.0)


if __name__ == "__main__":
    unittest.main()
