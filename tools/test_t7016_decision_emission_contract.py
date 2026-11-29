"""T-7016: emission guidance must produce ORG-102-countable DECISIONS.

The load-bearing seam is source guidance -> persona renderer -> decision-line
parser/checker.  The parser and checker are deliberately unchanged: this suite
proves the emitting contracts agree with their already-ratified grammar while
the rollout remains warning-only.
"""

from __future__ import annotations

import contextlib
import io
import re
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tools import check_decision_lines
from tools import decision_lines
from tools.persona_orientation import render


REPO_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SHAPE = "DECISION: <call> | serves: <intent> | via: <ids> | ref: <refs>"
EXAMPLE_LINES = (
    "DECISION: keep parser grammar unchanged | serves: make disclosed judgment calls "
    "machine-countable | via: P4, ORG-102 | ref: T-7016",
    "DECISION: keep rollout warning-only until remeasurement | serves: avoid penalizing "
    "agents for conflicting guidance | via: D6, ORG-102 | ref: T-7016",
)


def _heading_region(text: str, heading: str) -> str:
    """Return one Markdown heading region, including its heading."""
    lines = text.splitlines()
    start = lines.index(heading)
    level = len(heading) - len(heading.lstrip("#"))
    end = len(lines)
    in_fence = False
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and line.startswith("#"):
            other_level = len(line) - len(line.lstrip("#"))
            if other_level <= level:
                end = index
                break
    return "\n".join(lines[start:end])


def _numbered_heading_region(text: str, title: str) -> str:
    match = re.search(rf"(?m)^## \d+\. {re.escape(title)}$", text)
    if match is None:
        raise AssertionError(f"rendered heading not found: {title}")
    tail = text[match.start():]
    next_heading = re.search(r"(?m)^## \d+\. ", tail[match.end() - match.start():])
    if next_heading is None:
        return tail
    return tail[: match.end() - match.start() + next_heading.start()]


def _frontmatter_body(text: str) -> str:
    match = re.match(r"---\n.*?\n---\n", text, re.DOTALL)
    if match is None:
        raise AssertionError("rendered skill has no frontmatter")
    return text[match.end():]


def _paragraph_containing(text: str, needle: str) -> str:
    for paragraph in re.split(r"\n\s*\n", text):
        if needle in paragraph:
            return paragraph
    raise AssertionError(f"paragraph not found: {needle}")


def _single_line(text: str) -> str:
    """Normalize prose wrapping without weakening any token or field check."""
    return " ".join(text.split())


def _manifest_contract() -> str:
    manifest = yaml.safe_load(
        (REPO_ROOT / "rulebook/persona-orientation/manifest.yaml").read_text(encoding="utf-8")
    )
    for section in manifest["base_layer"]["sections"]:
        if section["id"] == "smoke_report_contract":
            return section["body"]
    raise AssertionError("smoke_report_contract not found")


def _active_emission_regions() -> dict[str, str]:
    def read(relative: str) -> str:
        return (REPO_ROOT / relative).read_text(encoding="utf-8")

    org_skill = read("harness/claude/skills/pantheon-org-discipline/SKILL.md")
    implementer_skill = read("harness/claude/skills/implementer-methodology/SKILL.md")
    reviewer_skill = read("harness/claude/skills/reviewer-methodology/SKILL.md")
    implementer = read("harness/claude/agents/implementer.md")
    reviewer = read("harness/claude/agents/reviewer.md")
    project_orchestrator = read("harness/claude/agents/project-orchestrator.md")
    fable = read("harness/claude/agents/fable-auditor.md")

    regions = {
        "rulebook/persona-orientation/manifest.yaml:smoke_report_contract": _manifest_contract(),
        "harness/claude/skills/pantheon-org-discipline/SKILL.md:section-2": _heading_region(
            org_skill, "## 2. DECISIONS section format (required in worker reports)"
        ),
        "harness/claude/skills/implementer-methodology/SKILL.md:section-2": _heading_region(
            implementer_skill, "## 2. Emit `DECISIONS` in your report — justifies-via P/D ids"
        ),
        "harness/claude/skills/reviewer-methodology/SKILL.md:section-3": _heading_region(
            reviewer_skill, "## 3. Emit `DECISIONS` at the report boundary — read yours before you write"
        ),
        "harness/claude/agents/implementer.md:phase-3-report": _paragraph_containing(
            implementer, "- **DECISIONS**"
        ),
        "harness/claude/agents/reviewer.md:check-2": _paragraph_containing(
            reviewer, "2. **DECISIONS section present"
        ),
        "harness/claude/agents/project-orchestrator.md:own-decisions": _heading_region(
            project_orchestrator, "## Your DECISIONS section in the synthesis to the Head"
        ),
        "harness/claude/agents/fable-auditor.md:final-report": _paragraph_containing(
            fable, "Write your full report as plain text"
        ),
    }
    for role in ("implementer", "reviewer"):
        relative = f"harness/codex/agents/{role}.toml"
        instructions = tomllib.loads(read(relative))["developer_instructions"]
        regions[f"{relative}:report"] = _paragraph_containing(instructions, "REPORT:")
    return regions


class DecisionEmissionContractTests(unittest.TestCase):
    def test_rendered_orientation_examples_parse_as_two_complete_calls(self) -> None:
        # Git provenance is orthogonal to this contract and has its own pipeline tests.
        with (
            mock.patch.object(render, "last_commit_touching", return_value="0" * 40),
            mock.patch.object(render, "blob_at", return_value="0" * 40),
        ):
            artifacts, _bindings = render.render_persona(REPO_ROOT, ("claude", "codex"))

        claude_body = _frontmatter_body(artifacts["base"])
        codex_body = _frontmatter_body(artifacts["codex:base"])
        self.assertEqual(codex_body, claude_body)

        contract = _numbered_heading_region(claude_body, "Smoke / report contract")
        actual_examples = tuple(
            line for line in contract.splitlines() if line.startswith("DECISION:")
        )
        self.assertEqual(actual_examples, EXAMPLE_LINES)

        scan = decision_lines.scan_decisions("\n".join(actual_examples))
        self.assertEqual(scan.problems, ())
        self.assertEqual(len(scan.decisions), 2)
        first, second = scan.decisions
        self.assertEqual(
            (first.call, first.serves, first.via_ids, first.refs),
            (
                "keep parser grammar unchanged",
                "make disclosed judgment calls machine-countable",
                ("P4", "ORG-102"),
                ("T-7016",),
            ),
        )
        self.assertEqual(
            (second.call, second.serves, second.via_ids, second.refs),
            (
                "keep rollout warning-only until remeasurement",
                "avoid penalizing agents for conflicting guidance",
                ("D6", "ORG-102"),
                ("T-7016",),
            ),
        )
        self.assertIn(CANONICAL_SHAPE, _single_line(contract))
        self.assertIn("intent-first", contract)
        self.assertIn("Multiple calls", contract)
        self.assertNotIn("shape `<choice> — justifies via", contract)

    def test_active_emission_sources_prescribe_only_canonical_shape(self) -> None:
        old_shapes = (
            "shape `<choice> — justifies via",
            "- DEC 1",
            "one bullet of the form",
            "gets a bullet of",
            "<choice in 5–10 words> — justifies via",
            "Include a DECISIONS section (each non-obvious call justified-via a P#/D# id)",
        )
        for source, region in _active_emission_regions().items():
            with self.subTest(source=source):
                normalized = _single_line(region)
                for old_shape in old_shapes:
                    self.assertNotIn(old_shape, normalized)
                self.assertIn(CANONICAL_SHAPE, normalized)

    def test_realistic_pr_body_with_multiple_calls_is_silent_and_zero(self) -> None:
        body = "Summary of the reviewed change.\n\n## DECISIONS\n" + "\n".join(EXAMPLE_LINES)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = check_decision_lines.check_text(body, surface="pantheon-config#7016 body")
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(), "")

    def test_malformed_and_unstructured_pr_bodies_warn_but_remain_zero(self) -> None:
        cases = (
            "## DECISIONS\nDECISION: missing fields",
            "## DECISIONS\n- keep the old dash-only report shape — justifies via P4 — observable",
        )
        for body in cases:
            with self.subTest(body=body):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    result = check_decision_lines.check_text(body, surface="fixture")
                self.assertEqual(result, 0)
                self.assertIn("::warning", output.getvalue())

    def test_no_marker_prose_is_silent(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = check_decision_lines.check_text(
                "The team discussed several ordinary decisions.", surface="fixture"
            )
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
