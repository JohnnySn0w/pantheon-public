"""T-6399 regression coverage for required, deliverable ticket Ask bodies."""

from __future__ import annotations

import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import ticket


def _ticket_text(tid: str, state: str, ask: str) -> str:
    return (
        "---\n"
        f"id: {tid}\n"
        "created: 2026-11-10T00:00:00Z\n"
        "requester: orchestrator\n"
        "target: role:engineering_orchestrator\n"
        f"state: {state}\n"
        "parent_ticket: null\n"
        "depends_on: []\n"
        "---\n\n"
        f"# {tid} title\n\n"
        "## Ask\n\n"
        f"{ask}\n\n"
        "## Context\n\n"
        "context\n\n"
        "## Transition log\n\n"
        "- 2026-11-10T00:00:00Z [orchestrator] filed in inbox\n"
    )


class TestResolveFilingAsk(unittest.TestCase):
    def test_inline_and_file_sources_are_accepted(self) -> None:
        self.assertEqual(
            ticket._resolve_filing_ask(
                argparse.Namespace(ask="  do the work  ", ask_file=None)
            ),
            "do the work",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ask.md"
            path.write_text("  do the work from a file\n", encoding="utf-8")
            self.assertEqual(
                ticket._resolve_filing_ask(
                    argparse.Namespace(ask=None, ask_file=str(path))
                ),
                "do the work from a file",
            )

    def test_missing_blank_conflicting_and_unreadable_sources_are_refused(self) -> None:
        cases = [
            (argparse.Namespace(ask=None, ask_file=None), "requires --ask TEXT or --ask-file PATH"),
            (argparse.Namespace(ask=" \n ", ask_file=None), "non-whitespace"),
            (argparse.Namespace(ask="do it", ask_file="ask.md"), "mutually exclusive"),
            (argparse.Namespace(ask=None, ask_file="/definitely/missing/ask.md"), "cannot read --ask-file"),
        ]
        for args, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(
                ticket.TicketRefusal, message
            ):
                ticket._resolve_filing_ask(args)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.md"
            path.write_text(" \n\t", encoding="utf-8")
            with self.assertRaisesRegex(ticket.TicketRefusal, "no non-whitespace text"):
                ticket._resolve_filing_ask(
                    argparse.Namespace(ask=None, ask_file=str(path))
                )


class TestFileAskIntegration(unittest.TestCase):
    def _argv(self, *ask_args: str) -> list[str]:
        return [
            "file",
            "--requester", "mason",
            "--target", "role:engineering_orchestrator",
            "--title", "Ask integration fixture",
            "--labels", "hygiene",
            "--project-id", "null",
            "--nearest-intent-ref", "maintenance:ticket-flow",
            *ask_args,
            "--no-push",
        ]

    def test_ask_file_reaches_the_filed_delivery_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tickets_root = root / "tickets"
            (tickets_root / "inbox").mkdir(parents=True)
            ask_path = root / "ask.md"
            ask_path.write_text("Backfill the empty Ask tickets.", encoding="utf-8")
            args = ticket._build_parser().parse_args(
                self._argv("--ask-file", str(ask_path))
            )
            with (
                patch.object(ticket, "TICKETS_ROOT", tickets_root),
                patch.object(ticket, "_next_ticket_id", return_value="T-9000"),
                patch.object(ticket, "_pull_if_needed"),
                patch.object(ticket, "_commit_and_push"),
            ):
                self.assertEqual(ticket.cmd_file(args), 0)

            text = (tickets_root / "inbox" / "T-9000.md").read_text(encoding="utf-8")
            self.assertIn("## Ask\n\nBackfill the empty Ask tickets.\n", text)

    def test_missing_ask_refuses_before_pull_or_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tickets_root = Path(tmp) / "tickets"
            (tickets_root / "inbox").mkdir(parents=True)
            args = ticket._build_parser().parse_args(self._argv())
            with (
                patch.object(ticket, "TICKETS_ROOT", tickets_root),
                patch.object(ticket, "_pull_if_needed") as pull,
                self.assertRaisesRegex(ticket.TicketRefusal, "empty ## Ask is undeliverable"),
            ):
                ticket.cmd_file(args)
            pull.assert_not_called()
            self.assertEqual(list((tickets_root / "inbox").iterdir()), [])

    def test_ask_file_content_reaches_the_security_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ask_path = Path(tmp) / "security-shaped.md"
            ask_path.write_text(
                "An attacker can read the protected file.", encoding="utf-8"
            )
            args = ticket._build_parser().parse_args(
                self._argv("--ask-file", str(ask_path))
            )
            with self.assertRaisesRegex(ticket.TicketRefusal, "Security-shaped"):
                ticket.cmd_file(args)


class TestLintEmptyAsks(unittest.TestCase):
    def test_lists_only_open_empty_delivery_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tickets_root = Path(tmp) / "tickets"
            for state in ticket.STATES:
                (tickets_root / state).mkdir(parents=True)
            (tickets_root / "inbox" / "T-1001.md").write_text(
                _ticket_text("T-1001", "inbox", ""), encoding="utf-8"
            )
            (tickets_root / "active" / "T-1002.md").write_text(
                _ticket_text("T-1002", "active", "Do the work."), encoding="utf-8"
            )
            (tickets_root / "active" / "T-1004.md").write_text(
                _ticket_text(
                    "T-1004",
                    "active",
                    "### Record only\n\nThis lower-level material is not delivered.",
                ),
                encoding="utf-8",
            )
            (tickets_root / "done" / "T-1003.md").write_text(
                _ticket_text("T-1003", "done", ""), encoding="utf-8"
            )

            stdout = io.StringIO()
            with patch.object(ticket, "TICKETS_ROOT", tickets_root), contextlib.redirect_stdout(stdout):
                rc = ticket.cmd_lint_empty_asks(argparse.Namespace(strict=False))
            self.assertEqual(rc, 0)
            report = stdout.getvalue()
            self.assertIn("scanned 3 open tickets; 2 empty Ask(s)", report)
            self.assertIn("T-1001  inbox", report)
            self.assertIn("T-1004  active", report)
            self.assertNotIn("T-1002  active", report)
            self.assertNotIn("T-1003", report)

            with patch.object(ticket, "TICKETS_ROOT", tickets_root), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    ticket.cmd_lint_empty_asks(argparse.Namespace(strict=True)), 1
                )


if __name__ == "__main__":
    unittest.main()
