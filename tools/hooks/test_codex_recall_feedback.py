#!/usr/bin/env python3
"""Hermetic Codex compatibility tests for recall-feedback (T-6445)."""

from __future__ import annotations

import json
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HOOK = Path(__file__).with_name("codex-recall-feedback.py")
_SPEC = importlib.util.spec_from_file_location("codex_recall_feedback", HOOK)
assert _SPEC and _SPEC.loader
adapter = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(adapter)


def _memory(directory: Path) -> None:
    pins = {
        "feedback_ticket": ("ticket.py must use the typed lifecycle",
                            ("command: ticket.py claim", "path: tools/ticket.py")),
        "feedback_merge": ("merges go through the gate", ("path: tools/gated_merge.py",)),
        "feedback_third": ("third pin", ("path: tools/third.py",)),
        "feedback_fourth": ("fourth pin", ("path: tools/fourth.py",)),
    }
    for name, (description, triggers) in pins.items():
        trigger_lines = "".join(f"  - {t}\n" for t in triggers)
        (directory / f"{name}.md").write_text(
            "---\n"
            f"name: {name}\n"
            f"description: {description}\n"
            "metadata:\n"
            "  node_type: memory\n"
            "  type: feedback\n"
            f"triggers:\n{trigger_lines}"
            "---\n",
            encoding="utf-8",
        )


class CodexRecallAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.memory = self.root / "memory"
        self.memory.mkdir()
        _memory(self.memory)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, payload: dict) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.root),
            "PATH": "/usr/bin:/bin",
            "RECALL_MEMORY_DIR": str(self.memory),
        }
        if "LD_LIBRARY_PATH" in os.environ:
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )

    def test_apply_patch_target_path_reaches_canonical_recall_hook(self) -> None:
        result = self._run({
            "tool_name": "apply_patch",
            "tool_input": {"command": (
                "*** Begin Patch\n"
                "*** Update File: tools/ticket.py\n"
                "@@\n-old\n+new\n"
                "*** End Patch"
            )},
            "session_id": "codex-patch",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("feedback_ticket", context)

    def test_untriggered_pin_stays_silent(self) -> None:
        (self.memory / "feedback_ticket.md").write_text(
            "---\nname: feedback_ticket\ndescription: tools/ticket.py ticket.py\n"
            "metadata:\n  node_type: memory\n  type: feedback\n---\n", encoding="utf-8")
        result = self._run({
            "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Update File: tools/ticket.py\n"
                                      "@@\n-a\n+b\n*** End Patch"},
            "session_id": "codex-untriggered",
        })
        self.assertEqual(result.stdout, "")

    def _patch(self, *headers: str) -> dict:
        body = "".join(f"{h}\n@@\n-a\n+b\n" for h in headers)
        return {"tool_name": "apply_patch",
                "tool_input": {"command": f"*** Begin Patch\n{body}*** End Patch"}}

    def test_multi_file_patch_recalls_for_every_file(self) -> None:
        payload = self._patch("*** Update File: docs/a.md",
                              "*** Update File: tools/gated_merge.py")
        payload["session_id"] = "codex-multi-second"
        result = self._run(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("feedback_merge", result.stdout)
        payload = self._patch("*** Update File: tools/ticket.py",
                              "*** Update File: tools/gated_merge.py")
        payload["session_id"] = "codex-multi-both"
        context = json.loads(self._run(payload).stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("feedback_ticket", context)
        self.assertIn("feedback_merge", context)

    def test_move_to_target_is_a_recall_surface(self) -> None:
        payload = self._patch("*** Update File: docs/a.md\n*** Move to: tools/gated_merge.py")
        payload["session_id"] = "codex-move"
        self.assertIn("feedback_merge", self._run(payload).stdout)

    def test_indented_headers_are_recall_surfaces(self) -> None:
        # Real codex trims hunk-header lines, so indented headers are applied (T-6445 r2).
        for pad in ("  ", "\t"):
            for tail in ("Update File: tools/gated_merge.py",):
                with self.subTest(pad=repr(pad)):
                    payload = self._patch("*** Update File: docs/a.md", f"{pad}*** {tail}")
                    payload["session_id"] = f"codex-indent-{ord(pad[0])}"
                    self.assertIn("feedback_merge", self._run(payload).stdout)
            with self.subTest(pad=repr(pad), header="Move to"):
                payload = self._patch(f"*** Update File: docs/a.md\n{pad}*** Move to: tools/gated_merge.py")
                payload["session_id"] = f"codex-indent-move-{ord(pad[0])}"
                self.assertIn("feedback_merge", self._run(payload).stdout)

    def test_cap_of_two_per_call_holds_across_files(self) -> None:
        payload = self._patch(*(f"*** Update File: tools/{n}.py"
                                for n in ("ticket", "gated_merge", "third", "fourth")))
        payload["session_id"] = "codex-cap"
        context = json.loads(self._run(payload).stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(sum(f"feedback_{n}" in context
                             for n in ("ticket", "merge", "third", "fourth")), 2)

    def test_canonical_module_is_registered_before_execution(self) -> None:
        module = adapter._canonical_module()
        self.assertIs(sys.modules[module.__name__], module)

    def test_patch_body_is_not_mined_as_a_target_path(self) -> None:
        result = self._run({
            "tool_name": "apply_patch",
            "tool_input": {"command": (
                "*** Begin Patch\n"
                "*** Update File: notes/example.md\n"
                "@@\n-old\n"
                "+prose merely mentions tools/ticket.py\n"
                "*** End Patch"
            )},
            "session_id": "codex-body",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_bash_payload_passes_through_unchanged(self) -> None:
        result = self._run({
            "tool_name": "Bash",
            "tool_input": {"command": "python3 tools/ticket.py claim T-6445"},
            "session_id": "codex-bash",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("feedback_ticket", result.stdout)


if __name__ == "__main__":
    unittest.main()
