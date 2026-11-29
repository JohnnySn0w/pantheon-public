from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import quant_calls_collect as qc
from tools import quant_delivery_collect as qd
from tools import quant_outcomes_collect as qo
from tools import quant_weekly_digest as qw
from tools import systemd_drift_sweep as sweep


ROOT = Path(__file__).resolve().parent.parent
SYSTEMD = ROOT / "tools" / "systemd"
CALLS_SERVICE = SYSTEMD / "pantheon-quant-calls.service"
CALLS_TIMER = SYSTEMD / "pantheon-quant-calls.timer"
DELIVERY_SERVICE = SYSTEMD / "pantheon-quant-delivery.service"
EXPECTED_UNITS = SYSTEMD / "expected-units.yaml"
LOCK_PATH = "/var/lib/pantheon/quant/.collect.lock"
LOCK_PREFIX = [
    "/usr/bin/flock",
    "--exclusive",
    "--wait",
    "60",
    "--close",
    LOCK_PATH,
]


def unit_directives(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "[")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out.setdefault(key, []).append(value)
    return out


def write_config(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "pantheon.quant.delivery.repos/v1",
                "repos": [
                    {
                        "name": "fixture",
                        "github": "example/fixture",
                        "local_path": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def github_pr() -> dict:
    return {
        "number": 7,
        "title": "Ship T-6300",
        "body": "DECISION: collect calls daily | serves: observable judgment calls | via: P4, D1 | ref: T-6300",
        "user": {"login": "mason"},
        "html_url": "https://example.invalid/pull/7",
        "created_at": "2026-11-21T05:00:00Z",
        "updated_at": "2026-11-21T06:00:00Z",
        "merged_at": "2026-11-21T06:00:00Z",
        "closed_at": "2026-11-21T06:00:00Z",
        "head": {"ref": "agent/T-6300"},
        "base": {"ref": "main"},
        "merge_commit_sha": "a" * 40,
        "labels": [],
        "additions": 1,
        "deletions": 0,
        "changed_files": 1,
    }


class StateOps:
    def __init__(self, files: dict[str, str], wants: set[str]):
        self.files = files
        self.wants = wants

    def read_installed_state(self, account: str):
        return "", self.files, self.wants

    def read_installed_dir(self, account: str):
        return "", self.files


class QuantCallsUnitTests(unittest.TestCase):
    def test_calls_service_has_exact_command_workdir_network_and_onfailure(self):
        unit = unit_directives(CALLS_SERVICE)
        self.assertEqual(unit["Type"], ["oneshot"])
        self.assertEqual(unit["WorkingDirectory"], ["%h/pantheon-config"])
        self.assertEqual(unit["After"], ["network-online.target"])
        self.assertEqual(unit["Wants"], ["network-online.target"])
        self.assertEqual(unit["OnFailure"], ["pantheon-unit-failure-alert@%n.service"])
        self.assertEqual(unit["TimeoutStartSec"], ["15min"])
        command = shlex.split(unit["ExecStart"][0])
        self.assertEqual(command[: len(LOCK_PREFIX)], LOCK_PREFIX)
        self.assertEqual(
            command[len(LOCK_PREFIX) :],
            [
                "/usr/bin/python3",
                "%h/pantheon-config/tools/quant_calls_collect.py",
                "collect",
                "--days",
                "1",
                "--out",
                "/var/lib/pantheon/quant",
                "--config",
                "%h/pantheon-config/tools/quant_delivery_repos.json",
            ],
        )

    def test_delivery_and_calls_services_share_exact_lock_path_mode_wait_and_close(self):
        for path in (DELIVERY_SERVICE, CALLS_SERVICE):
            with self.subTest(path=path.name):
                command = shlex.split(unit_directives(path)["ExecStart"][0])
                self.assertEqual(command[: len(LOCK_PREFIX)], LOCK_PREFIX)

    def test_calls_timer_binds_exact_service_and_has_delivery_to_digest_margin(self):
        timer = unit_directives(CALLS_TIMER)
        delivery = unit_directives(SYSTEMD / "pantheon-quant-delivery.timer")
        weekly = unit_directives(SYSTEMD / "pantheon-quant-weekly-digest.timer")
        self.assertEqual(timer["Unit"], ["pantheon-quant-calls.service"])
        self.assertEqual(timer["OnCalendar"], ["*-*-* 06:50:00"])
        self.assertEqual(timer["Persistent"], ["true"])
        self.assertEqual(timer["RandomizedDelaySec"], ["300"])
        self.assertEqual(delivery["OnCalendar"], ["*-*-* 06:23:00"])
        self.assertEqual(weekly["OnCalendar"], ["Mon *-*-* 13:30:00"])

    def test_common_flock_excludes_a_second_writer_and_releases_after_exit(self):
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "collect.lock"
            ready = Path(td) / "ready"
            holder_prefix = [*LOCK_PREFIX[:-1], str(lock)]
            self.assertEqual(holder_prefix[:-1], LOCK_PREFIX[:-1])
            holder = subprocess.Popen(
                [
                    *holder_prefix,
                    sys.executable,
                    "-c",
                    (
                        "import os,pathlib,time,sys; "
                        "lock=pathlib.Path(sys.argv[1]).resolve(); "
                        "targets=[pathlib.Path(os.readlink(fd)).resolve() for fd in pathlib.Path('/proc/self/fd').iterdir() "
                        "if fd.is_symlink()]; "
                        "raise_code=2 if lock in targets else 0; "
                        "pathlib.Path(sys.argv[2]).touch(); time.sleep(.4); raise SystemExit(raise_code)"
                    ),
                    str(lock),
                    str(ready),
                ]
            )
            try:
                deadline = time.monotonic() + 2
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), "holder never acquired the test lock")
                blocked = subprocess.run(
                    ["/usr/bin/flock", "--exclusive", "--nonblock", str(lock), "/usr/bin/true"],
                    check=False,
                )
                self.assertNotEqual(blocked.returncode, 0)
            finally:
                self.assertEqual(holder.wait(timeout=3), 0, "--close must keep the lock fd out of the child")
            released = subprocess.run(
                ["/usr/bin/flock", "--exclusive", "--nonblock", str(lock), "/usr/bin/true"],
                check=False,
            )
            self.assertEqual(released.returncode, 0)


class QuantCallsCollectorJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = self.root / "repos.json"
        write_config(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def _local_sources(self):
        return (
            patch.object(qc, "collect_ticket_records", return_value=[]),
            patch.object(qc, "collect_ledger_records", return_value=[]),
        )

    def test_token_present_reaches_online_fetch_writes_pr_row_and_never_leaks_token(self):
        secret = "t6300-secret-must-not-appear"
        out = self.root / "online"
        fixed = dt.datetime(2026, 11, 21, 6, 50, tzinfo=dt.timezone.utc)
        tickets, ledger = self._local_sources()
        stdout = io.StringIO()
        stderr = io.StringIO()
        seen_tokens: list[str] = []

        def fake_get(url: str, token: str, timeout: int = 30):
            seen_tokens.append(token)
            return [github_pr()]

        with tickets, ledger, patch.dict(os.environ, {"GH_TOKEN": secret}, clear=True), patch.object(
            qd, "now_utc", return_value=fixed
        ), patch.object(qd, "github_get_json", side_effect=fake_get), contextlib.redirect_stdout(
            stdout
        ), contextlib.redirect_stderr(stderr):
            rc = qc.main(["collect", "--days", "1", "--out", str(out), "--config", str(self.config)])

        self.assertEqual(rc, 0)
        self.assertEqual(seen_tokens, [secret])
        calls = [json.loads(line) for line in (out / "calls.jsonl").read_text().splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source_type"], "pr")
        self.assertEqual(calls[0]["source_ref"], "fixture#7")
        run_path = next((out / "runs").glob("quant-calls-*.jsonl"))
        run = json.loads(run_path.read_text())
        self.assertEqual(run["source_status_by_repo"], {"fixture": "ok"})
        evidence = stdout.getvalue() + stderr.getvalue()
        evidence += "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(out.rglob("*"))
            if path.is_file()
        )
        self.assertNotIn(secret, evidence)

    def test_missing_token_writes_truthful_insufficient_source_without_failure(self):
        out = self.root / "missing"
        tickets, ledger = self._local_sources()
        with tickets, ledger, patch.dict(os.environ, {}, clear=True), patch.object(
            qd, "github_get_json", side_effect=AssertionError("network must not run without token")
        ):
            run = qc.collect(1, self.config, out)
        self.assertEqual(run["source_status_by_repo"], {"fixture": "insufficient-source"})
        self.assertEqual(run["source_notes_by_repo"], {"fixture": "missing GitHub token"})
        self.assertTrue((out / "calls.jsonl").exists())

    def test_offline_collect_ignores_present_token_and_never_fetches(self):
        out = self.root / "offline"
        tickets, ledger = self._local_sources()
        with tickets, ledger, patch.dict(os.environ, {"GH_TOKEN": "present-but-unused"}, clear=True), patch.object(
            qd, "auth_token", side_effect=AssertionError("offline must not inspect auth")
        ), patch.object(qd, "github_get_json", side_effect=AssertionError("offline must not fetch")):
            run = qc.collect(1, self.config, out, offline=True)
        self.assertEqual(run["source_status_by_repo"], {"fixture": "insufficient-source"})

    def test_two_tmp_output_fires_rebuild_calls_and_keep_distinct_run_rows(self):
        out = self.root / "repeat"
        times = [
            dt.datetime(2026, 11, 21, 6, 50, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 11, 22, 6, 50, tzinfo=dt.timezone.utc),
        ]

        def ticket_rows(run_id: str, generated_at: str):
            return qc.records_from_text(
                "DECISION: retain one snapshot | serves: repeatable feed | via: P4 | ref: T-6300",
                run_id=run_id,
                generated_at=generated_at,
                source_type="ticket",
                source_ref="tickets/active/T-6300.md",
            )

        with patch.object(qd, "now_utc", side_effect=times), patch.object(
            qc, "collect_ticket_records", side_effect=ticket_rows
        ), patch.object(qc, "collect_ledger_records", return_value=[]), patch.dict(os.environ, {}, clear=True):
            qc.collect(1, self.config, out)
            qc.collect(1, self.config, out)

        calls = (out / "calls.jsonl").read_text().splitlines()
        self.assertEqual(len(calls), 1, "calls.jsonl is rebuilt, not appended")
        run_files = sorted((out / "runs").glob("quant-calls-*.jsonl"))
        self.assertEqual(len(run_files), 2)
        self.assertNotEqual(run_files[0].name, run_files[1].name)

    def test_calls_and_run_files_are_valid_jsonl_with_required_schema_and_source_status(self):
        out = self.root / "schema"
        tickets, ledger = self._local_sources()
        with tickets, ledger, patch.dict(os.environ, {}, clear=True):
            run = qc.collect(1, self.config, out)
        for line in (out / "calls.jsonl").read_text().splitlines():
            row = json.loads(line)
            self.assertEqual(row["schema"], "pantheon.quant.call/v1")
            for key in ("source_type", "source_ref", "source_status", "parse_status", "via_ids", "via_classes"):
                self.assertIn(key, row)
        run_path = next((out / "runs").glob("quant-calls-*.jsonl"))
        rows = [json.loads(line) for line in run_path.read_text().splitlines()]
        self.assertEqual(rows, [run])
        self.assertEqual(run["schema"], "pantheon.quant.run/v1")
        self.assertEqual(run["collector"], "calls")
        self.assertEqual(run["days"], 1)
        self.assertIn("source_status_by_repo", run)

    def test_weekly_digest_does_not_consume_calls_and_outcomes_recollects_calls(self):
        digest_out = self.root / "digest-boundary"
        digest_out.mkdir()
        (digest_out / "calls.jsonl").write_text("forbidden raw calls input\n", encoding="utf-8")
        real_load = qw.load_jsonl
        requested: list[Path] = []

        def recording_load(path: Path):
            requested.append(Path(path))
            return real_load(path)

        args = argparse.Namespace(out=digest_out, week_start="2026-11-16", days=60)
        with patch.object(
            qw,
            "ensure_h2_outbox",
            return_value={"created": False, "offered": 0, "outbox": None, "sample_id": None},
        ), patch.object(qw.h2, "recompute_weekly", return_value=[]), patch.object(
            qw, "load_jsonl", side_effect=recording_load
        ):
            run = qw.build_digest(args)

        self.assertTrue(Path(run["digest_file"]).is_file())
        self.assertNotIn(digest_out / "calls.jsonl", requested)
        self.assertIn(digest_out / "call_h1.jsonl", requested)
        self.assertIn(digest_out / "call_outcomes.jsonl", requested)

        outcomes_out = self.root / "outcomes-boundary"
        with patch.object(qo.qc, "collect_ticket_records", return_value=[]) as ticket_calls, patch.object(
            qo.qc, "collect_ledger_records", return_value=[]
        ) as ledger_calls, patch.object(
            qo.qc,
            "collect_pr_records",
            return_value=([], {"fixture": "insufficient-source"}, {"fixture": "sentinel"}),
        ) as pr_calls, patch.object(qo, "load_ticket_docs", return_value={}), patch.object(
            qo, "load_ledger_lines", return_value=[]
        ), patch.object(qd, "load_tickets", return_value={}), patch.object(
            qd,
            "fetch_github_prs",
            return_value=([], "insufficient-source", "sentinel"),
        ), patch.object(
            qd,
            "local_git_prs",
            return_value=([], "insufficient-source", "sentinel"),
        ), patch.dict(os.environ, {}, clear=True):
            outcome_run = qo.collect(1, self.config, outcomes_out, offline=True)

        ticket_calls.assert_called_once()
        ledger_calls.assert_called_once()
        pr_calls.assert_called_once()
        self.assertEqual(outcome_run["collector"], "outcomes")
        self.assertTrue((outcomes_out / "call_outcomes.jsonl").is_file())


class QuantCallsLivenessTests(unittest.TestCase):
    def test_mason_missing_or_disabled_calls_timer_is_missing_expected(self):
        supplement = sweep.load_expected_units(EXPECTED_UNITS, unit_dir=SYSTEMD)
        expected = sweep.merge_expected(sweep.render_expected_from_installer(), supplement)
        self.assertIn(
            {"unit": "pantheon-quant-calls.timer", "enabled": True},
            expected["mason"],
        )
        service_text = CALLS_SERVICE.read_text(encoding="utf-8")
        timer_text = CALLS_TIMER.read_text(encoding="utf-8")

        absent = sweep.sweep_account(
            "agent_sub1",
            ops=StateOps({"pantheon-quant-calls.service": service_text}, set()),
            unit_dir=SYSTEMD,
            expected=expected,
        )
        self.assertEqual(absent["status"], sweep.MISSING_EXPECTED)
        self.assertIn("pantheon-quant-calls.timer", {m["unit"] for m in absent["missing_expected"]})

        disabled = sweep.sweep_account(
            "agent_sub1",
            ops=StateOps(
                {
                    "pantheon-quant-calls.service": service_text,
                    "pantheon-quant-calls.timer": timer_text,
                },
                set(),
            ),
            unit_dir=SYSTEMD,
            expected=expected,
        )
        details = {m["unit"]: m["detail"] for m in disabled["missing_expected"]}
        self.assertTrue(details["pantheon-quant-calls.timer"].startswith("disabled"))

        enabled = sweep.sweep_account(
            "agent_sub1",
            ops=StateOps(
                {
                    "pantheon-quant-calls.service": service_text,
                    "pantheon-quant-calls.timer": timer_text,
                },
                {"pantheon-quant-calls.timer"},
            ),
            unit_dir=SYSTEMD,
            expected=expected,
        )
        self.assertNotIn("pantheon-quant-calls.timer", {m["unit"] for m in enabled["missing_expected"]})


if __name__ == "__main__":
    unittest.main()
