#!/usr/bin/env python3
"""Contract tests for the Orchestrator Claude/Codex runtime parity table (T-6445)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import sys
import tomllib
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "harness" / "runtime-parity" / "orchestrator.yaml"
CLAUDE = ROOT / "harness" / "claude" / "mirror" / "overlay" / "settings.json.template"
CODEX = ROOT / "harness" / "codex" / "templates" / "config.toml.snippet"
ORCHESTRATOR_CODEX = ROOT / "pinned-rules" / "orchestrator-codex.md"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools import context_fill_monitor  # noqa: E402
from tools.harness_adapter import codex as codex_adapter  # noqa: E402

ALLOWED = {"equivalent", "not_applicable", "not_possible", "gap", "gap_with_ticket"}


def _proof_problems(proof: str) -> list[str]:
    """A proof is "path::Name": the file exists and defines a class/function Name."""
    path, _, name = str(proof).partition("::")
    target = ROOT / path
    if not name or not target.is_file():
        return [f"proof {proof!r}: file missing or no ::Name"]
    tree = ast.parse(target.read_text(encoding="utf-8"))
    defined = {n.name for n in ast.walk(tree)
               if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))}
    return [] if name in defined else [f"proof {proof!r}: {name} not defined in {path}"]


def row_problems(row: dict) -> list[str]:
    """The honesty rule for one parity row; [] when it holds."""
    problems: list[str] = []
    disposition = row.get("disposition")
    if disposition not in ALLOWED:
        return [f"disposition {disposition!r} not allowed"]
    if disposition == "equivalent":
        proofs = row.get("proof") or []
        if not proofs:
            problems.append("equivalent row names no proof test")
        for proof in proofs:
            problems += _proof_problems(proof)
        if (row.get("codex") or {}).get("installer_mechanism") == "ensure_head_parity_hooks":
            fire = str(row.get("live_first_fire", ""))
            if fire != "pending" and not re.fullmatch(r"done: \S.*", fire):
                problems.append("adapter-wired equivalent row needs live_first_fire: "
                                "pending | done: <ref>")
    else:
        if not row.get("reason"):
            problems.append(f"{disposition} row needs a reason")
        if disposition == "gap_with_ticket":
            ticket = str(row.get("ticket", ""))
            if not re.fullmatch(r"T-\d{4,}", ticket):
                problems.append("gap_with_ticket needs a ticket id")
            elif list(ROOT.glob(f"tickets/done/{ticket}.md")):
                problems.append(f"ticket {ticket} is done; a gap needs an OPEN ticket (or `gap`)")
            elif not list(ROOT.glob(f"tickets/*/{ticket}.md")):
                problems.append(f"ticket {ticket} not found under tickets/")
    return problems


def _pretool_groups(document: dict) -> list[dict]:
    return list((document.get("hooks") or {}).get("PreToolUse") or [])


def _configured_commands(groups: list[dict]) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for group in groups:
        matcher = str(group.get("matcher") or "")
        for hook in group.get("hooks") or []:
            command = str(hook.get("command") or "")
            name = Path(command.split()[-1]).name if command else ""
            if name:
                found[name] = (matcher, command)
    return found


class HeadRuntimeParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.table = yaml.safe_load(TABLE.read_text(encoding="utf-8"))
        cls.rows = cls.table["mechanisms"]
        cls.claude = _configured_commands(
            _pretool_groups(json.loads(CLAUDE.read_text(encoding="utf-8"))))
        cls.codex = _configured_commands(
            _pretool_groups(tomllib.loads(CODEX.read_text(encoding="utf-8"))))

    def test_table_has_one_decision_per_mechanism(self) -> None:
        ids = [row["id"] for row in self.rows]
        self.assertEqual(len(ids), len(set(ids)))
        for row in self.rows:
            with self.subTest(row=row["id"]):
                self.assertEqual(row_problems(row), [])

    def test_equivalent_without_a_real_proof_is_rejected(self) -> None:
        self.assertTrue(row_problems({"disposition": "equivalent"}))
        self.assertTrue(row_problems({"disposition": "equivalent", "proof": [
            "tools/test_head_runtime_parity.py::NoSuchTest"]}))
        self.assertTrue(row_problems({"disposition": "equivalent", "proof": [
            "tools/no_such_file.py::X"]}))
        self.assertTrue(row_problems({"disposition": "gap_with_ticket", "ticket": "T-9999999",
                                      "reason": "x"}))
        self.assertTrue(row_problems({"disposition": "gap"}))
        done_ticket = sorted(p.stem for p in (ROOT / "tickets" / "done").glob("T-*.md"))[0]
        self.assertTrue(any("is done" in p for p in row_problems(
            {"disposition": "gap_with_ticket", "ticket": done_ticket, "reason": "x"})))
        self.assertTrue(any("live_first_fire" in p for p in row_problems({
            "disposition": "equivalent",
            "proof": ["tools/test_head_runtime_parity.py::HeadRuntimeParityTest"],
            "codex": {"installer_mechanism": "ensure_head_parity_hooks"}})))
        self.assertEqual(row_problems({
            "disposition": "equivalent", "live_first_fire": "pending",
            "proof": ["tools/test_head_runtime_parity.py::HeadRuntimeParityTest"],
            "codex": {"installer_mechanism": "ensure_head_parity_hooks"}}), [])
        self.assertEqual(row_problems({"disposition": "equivalent", "proof": [
            "tools/test_head_runtime_parity.py::HeadRuntimeParityTest"]}), [])

    def test_adapter_wired_rows_match_head_parity_hooks_and_stay_off_the_shared_snippet(self) -> None:
        wired = {row["codex"]["hook_id"]: row for row in self.rows
                 if row["codex"].get("installer_mechanism") == "ensure_head_parity_hooks"}
        self.assertEqual(set(wired), {hid for hid, _s, _i in codex_adapter.HEAD_PARITY_HOOKS})
        matcher = codex_adapter.HEAD_PARITY_MATCHER
        for hid, script, _isolated in codex_adapter.HEAD_PARITY_HOOKS:
            side = wired[hid]["codex"]
            with self.subTest(hook=hid):
                self.assertEqual(side["command_basename"], script)
                for tool in side["tools"]:
                    self.assertIsNotNone(re.fullmatch(matcher, tool))
                # Orchestrator-only: never in the snippet every codex-primary seat renders (T-7201).
                self.assertNotIn(script, CODEX.read_text(encoding="utf-8"))

    def test_claude_live_hooks_are_allowlisted_for_orchestrator(self) -> None:
        allow = set(context_fill_monitor.HOOK_ALLOWLIST["orchestrator"])
        for row in self.rows:
            live = (row.get("claude") or {}).get("live_hook")
            if live:
                with self.subTest(row=row["id"]):
                    self.assertIn(live, allow)

    def test_every_rendered_pretool_hook_has_a_parity_decision(self) -> None:
        declared = {
            side["command_basename"]
            for row in self.rows
            for side in (row.get("claude") or {}, row.get("codex") or {})
            if side.get("rendered") and side.get("command_basename")
        }
        self.assertEqual(set(self.claude) | set(self.codex), declared)

    def test_rendered_hook_matchers_and_commands_match_the_table(self) -> None:
        configs = {"claude": self.claude, "codex": self.codex}
        for row in self.rows:
            for runtime in configs:
                side = row.get(runtime) or {}
                if not side.get("rendered"):
                    continue
                basename = side["command_basename"]
                matcher, command = configs[runtime][basename]
                with self.subTest(row=row["id"], runtime=runtime):
                    self.assertIn(side["command_fragment"], command)
                    if "${" in matcher:
                        self.assertEqual(side["tools"], [matcher])
                    else:
                        for tool in side["tools"]:
                            self.assertIsNotNone(re.fullmatch(matcher, tool), (matcher, tool))

    def test_memory_index_and_skills_have_explicit_codex_dispositions(self) -> None:
        rows = {row["id"]: row for row in self.rows}
        self.assertIn(
            "~/.claude/projects/-home-claude/memory/MEMORY.md",
            ORCHESTRATOR_CODEX.read_text(encoding="utf-8"),
        )
        # A read instruction is not a loader: nothing loads the index on Codex.
        self.assertEqual(rows["memory-index"]["disposition"], "gap")
        self.assertIn("instruction to read the index", rows["memory-index"]["reason"])
        self.assertEqual(rows["skills-catalog"]["disposition"], "gap_with_ticket")
        self.assertEqual(rows["skills-catalog"]["ticket"], "T-4750")

    def test_urgent_mail_preempt_is_not_pinned_to_a_done_ticket(self) -> None:
        row = {r["id"]: r for r in self.rows}["urgent-mail-preempt"]
        self.assertEqual(row["disposition"], "gap")
        self.assertTrue(list(ROOT.glob("tickets/done/T-6434.md")))

    def test_known_gaps_cite_their_refiled_tickets(self) -> None:
        rows = {row["id"]: row for row in self.rows}
        self.assertEqual((rows["background-pipe-guard"]["disposition"],
                          rows["background-pipe-guard"]["ticket"]), ("gap_with_ticket", "T-7189"))
        self.assertEqual((rows["second-opinion"]["disposition"],
                          rows["second-opinion"]["ticket"]), ("gap_with_ticket", "T-7190"))


if __name__ == "__main__":
    unittest.main()
