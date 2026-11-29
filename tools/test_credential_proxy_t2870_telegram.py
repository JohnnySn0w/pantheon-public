#!/usr/bin/env python3
"""T-2870 Telegram phase: static and precheck properties of the per-seat batch script.

No test here needs OpenBao (DevBao), reads a seat home or /tmp path, or touches the network:
every fixture is built in a TemporaryDirectory and the script runs in --check-only mode,
which stops before any token, store or snapshot access.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "credential_proxy.t2870-telegram-batch.sh"
RECIPE = Path(__file__).resolve().parent / "credential_proxy.install-recipe.md"
SHA = "a" * 40
CANARY = "999999:CANARY-bot-token-value-must-never-print"
PAIRS = {"orchestrator": "claude", "specialist": "agent-specialist", "recovery": "agent-recovery"}
UIDS = {"orchestrator": "1001", "specialist": "1002", "recovery": "1003"}


def entry(seat):
    return {"tier": "reserved", "kind": "telegram-send-message",
            "telegram": {"operation": "sendMessage", "chat_id": "424242424"},
            "eligible_seats": [seat]}


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class TelegramBatchPrecheckTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        (self.root / "opt").mkdir()
        (self.root / "opt" / "SHA").write_text(SHA + "\n")
        self.seats = self.root / "seats.json"
        self.creds = self.root / "credentials.json"
        self.home = self.root / "home"
        self.tgdir = self.home / ".claude" / "channels" / "telegram"
        self.tgdir.mkdir(parents=True)
        self.env = self.tgdir / ".env"
        self.seats.write_text(json.dumps({"schema": "x", "uids": {v: k for k, v in UIDS.items()}}))
        self.creds.write_text(json.dumps({"credentials": {
            f"cred:telegram/usage-monitor-{s}": entry(s) for s in PAIRS}}))
        self.env.write_text(f"OTHER=1\nTELEGRAM_BOT_TOKEN={CANARY}\n")

    def run_script(self, seat="orchestrator", *, env_extra=None, sha=SHA, check=True, account=None):
        env = {"PATH": os.environ["PATH"], "T2870T_OPT_DIR": str(self.root / "opt"),
               "T2870T_SEATS_JSON": str(self.seats), "T2870T_CREDS_JSON": str(self.creds),
               "T2870T_UID": UIDS[seat], "T2870T_HOME": str(self.home),
               "T2870T_OWNER_UID": str(os.getuid()), "T2870T_NO_RUNUSER": "1"}
        env.update(env_extra or {})
        argv = ["bash", str(SCRIPT), "--seat", seat, "--account", account or PAIRS[seat],
                "--env-file", str(self.env), "--sha", sha]
        if check:
            argv.append("--check-only")
        p = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
        self.assertNotIn(CANARY, p.stdout + p.stderr)
        return p

    def test_script_is_valid_bash(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(SCRIPT)]).returncode, 0)

    def test_each_seat_leg_passes_the_precheck_and_changes_nothing(self):
        before = self.env.read_text()
        for seat in PAIRS:
            with self.subTest(seat=seat):
                p = self.run_script(seat)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("check-only: preconditions hold", p.stdout)
        self.assertEqual(self.env.read_text(), before)

    def test_bad_arguments_exit_2(self):
        self.assertEqual(self.run_script("orchestrator", account="agent-specialist").returncode, 2)
        self.assertEqual(self.run_script("orchestrator", sha="xyz").returncode, 2)
        p = subprocess.run(["bash", str(SCRIPT), "--seat", "orchestrator"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)

    def test_sha_marker_mismatch_exits_16(self):
        self.assertEqual(self.run_script("orchestrator", sha="b" * 40).returncode, 16)

    def test_seat_uid_mapping_mismatch_exits_18(self):
        self.seats.write_text(json.dumps({"uids": {UIDS["orchestrator"]: "specialist"}}))
        self.assertEqual(self.run_script("orchestrator").returncode, 18)
        self.seats.write_text(json.dumps({"uids": {}}))
        self.assertEqual(self.run_script("orchestrator").returncode, 18)

    def test_credentials_must_carry_exactly_this_seat_exit_19(self):
        cases = (
            ("missing", {}),
            ("wrong seat", {"cred:telegram/usage-monitor-orchestrator": entry("specialist")}),
            ("two seats", {"cred:telegram/usage-monitor-orchestrator":
                           {**entry("orchestrator"), "eligible_seats": ["orchestrator", "specialist"]}}),
            ("wrong tier", {"cred:telegram/usage-monitor-orchestrator": {**entry("orchestrator"), "tier": "agent-managed"}}),
            ("old shared ref", {"cred:telegram/usage-monitor": entry("orchestrator")}),
            ("second cred for seat", {"cred:telegram/usage-monitor-orchestrator": entry("orchestrator"),
                                      "cred:telegram/other": entry("orchestrator")}),
        )
        for label, body in cases:
            with self.subTest(label):
                self.creds.write_text(json.dumps({"credentials": body}))
                self.assertEqual(self.run_script("orchestrator").returncode, 19)

    def test_source_must_have_exactly_one_nonempty_token_line_exit_13(self):
        for label, text in (("none", "OTHER=1\n"), ("two", "TELEGRAM_BOT_TOKEN=a\nTELEGRAM_BOT_TOKEN=b\n"),
                            ("empty", "TELEGRAM_BOT_TOKEN=\n"), ("blank", "TELEGRAM_BOT_TOKEN=   \n"),
                            ("export prefix", "export TELEGRAM_BOT_TOKEN=a\n")):
            with self.subTest(label):
                self.env.write_text(text)
                self.assertEqual(self.run_script("orchestrator").returncode, 13)

    def test_overrides_are_refused_outside_check_only_and_unknown_names_always(self):
        self.assertEqual(self.run_script("orchestrator", check=False).returncode, 17)
        self.assertEqual(self.run_script("orchestrator", env_extra={"T2870T_BOGUS": "1"}).returncode, 17)

    def test_symlinked_env_file_is_refused_exit_20(self):
        other = self.root / "other-seat.env"
        other.write_text(f"TELEGRAM_BOT_TOKEN={CANARY}-other\n")
        self.env.unlink()
        self.env.symlink_to(other)
        self.assertEqual(self.run_script("orchestrator").returncode, 20)

    def test_symlinked_parent_directory_is_refused_exit_21(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / ".env").write_text(f"TELEGRAM_BOT_TOKEN={CANARY}-other\n")
        shutil.rmtree(self.tgdir)
        self.tgdir.symlink_to(elsewhere)
        self.assertEqual(self.run_script("orchestrator").returncode, 21)

    def test_symlinked_home_component_above_telegram_is_refused_exit_21(self):
        moved = self.root / "moved-claude"
        (self.home / ".claude").rename(moved)
        (self.home / ".claude").symlink_to(moved)
        self.assertEqual(self.run_script("orchestrator").returncode, 21)

    def test_wrong_owner_or_non_regular_file_is_refused_exit_22(self):
        self.assertEqual(self.run_script("orchestrator", env_extra={"T2870T_OWNER_UID": str(os.getuid() + 1)}).returncode, 22)
        self.env.unlink()
        self.env.mkdir()
        self.assertEqual(self.run_script("orchestrator").returncode, 22)

    def test_env_path_other_than_the_accounts_own_is_refused_exit_2(self):
        other = self.root / "x.env"
        other.write_text(f"TELEGRAM_BOT_TOKEN={CANARY}\n")
        self.env = other
        self.assertEqual(self.run_script("orchestrator").returncode, 2)

    def test_acceptance_and_value_equal_the_legacy_reader_byte_for_byte(self):
        from unittest import mock
        from tools import usage_monitor as um
        cases = (
            f"TELEGRAM_BOT_TOKEN={CANARY}\n",
            f"  TELEGRAM_BOT_TOKEN=  {CANARY}  \r\n",
            f"A=1\n\tTELEGRAM_BOT_TOKEN={CANARY}\t\nB=2\n",
            f'TELEGRAM_BOT_TOKEN="{CANARY}"\n',          # quotes are NOT stripped by either
            f"TELEGRAM_BOT_TOKEN='{CANARY}'\n",
            f"export TELEGRAM_BOT_TOKEN={CANARY}\n",     # not accepted by either
            "TELEGRAM_BOT_TOKEN=\n",                      # empty: refused by the batch, falsy for the reader
            "NOTHING=1\n",
        )
        import hashlib
        for text in cases:
            with self.subTest(text=text[:30]):
                self.env.write_text(text)
                with mock.patch.object(um, "TELEGRAM_ENV", self.env):
                    legacy = um.read_telegram_token()
                p = self.run_script("orchestrator", env_extra={"T2870T_PRINT_SRC_SHA": "1"})
                if legacy:
                    self.assertEqual(p.returncode, 0, p.stdout)
                    want = hashlib.sha256(legacy.encode()).hexdigest()
                    self.assertIn(f"source sha256: {want}", p.stdout)
                else:
                    self.assertEqual(p.returncode, 13)

    def test_a_failing_run_prints_no_value_either(self):
        self.env.write_text(f"TELEGRAM_BOT_TOKEN={CANARY}\nTELEGRAM_BOT_TOKEN={CANARY}\n")
        self.assertEqual(self.run_script("orchestrator").returncode, 13)   # canary absence asserted in run_script


class TelegramBatchStaticTests(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text()

    def test_source_env_is_only_read_through_pipes_never_moved_or_deleted(self):
        allowed = ('ENVF="${2:-}"', '[ -z "$ENVF" ]', "--env-file", '[ "$ENVF" =', '[ -L "$ENVF"', '[ -f "$ENVF"',
                   'realpath -e "$ENVF"', 'stat -c %u "$ENVF"', 'sed -n -E "/^')
        for line in self.text.splitlines():
            if "$ENVF" in line or "${ENVF}" in line:
                self.assertTrue(any(k in line for k in allowed), line)
        # ONE read of the source: a single assignment (as the account in live mode, plain only under the test knob)
        reads = [l for l in self.text.splitlines() if 'sed -n -E "/^' in l]
        self.assertEqual(len(reads), 2)
        self.assertEqual(len([l for l in reads if 'runuser -u "$ACCT" --' in l]), 1)
        self.assertEqual(len([l for l in reads if "T2870T_NO_RUNUSER" in l]), 0)
        self.assertIsNone(re.search(r"\b(rm|mv|shred|unlink|truncate)\b[^\n]*(ENVF|channels/telegram)", self.text))

    def test_value_only_moves_by_pipe_into_create_only_put(self):
        self.assertIn("extract | tr -d '\\n' | bao kv put -cas=0", self.text)
        self.assertNotRegex(self.text, r"echo[^\n]*\$\(extract")
        self.assertNotRegex(self.text, r"bao kv put[^\n]*value=\$")

    def test_import_path_is_the_per_seat_reserved_entry_and_never_deletes_the_store(self):
        self.assertIn('DEST="$M/reserved/telegram/usage-monitor-$SEAT"', self.text)
        self.assertNotIn("metadata delete", self.text)
        self.assertNotIn("kv delete", self.text)

    SPECIALS = {"LINES", "COLUMNS", "RANDOM", "SECONDS", "PWD", "OLDPWD", "IFS", "UID", "EUID", "PPID", "HOSTNAME",
                "HOME", "PATH", "SHELL", "BASHPID", "LINENO", "REPLY", "OPTIND", "OPTARG", "OPTERR", "HISTSIZE",
                "TMOUT", "SHLVL", "GROUPS", "HOSTTYPE", "OSTYPE", "MACHTYPE", "FUNCNAME", "PIPESTATUS", "SRANDOM",
                "EPOCHSECONDS", "EPOCHREALTIME", "BASH", "BASHOPTS", "SHELLOPTS", "MAPFILE", "COMP_WORDS"}

    def test_script_assigns_no_bash_special_variable(self):
        names = set()
        for line in self.text.splitlines():
            code = line.split("#", 1)[0]
            names.update(re.findall(r"(?:^|[\s;{(&|])([A-Za-z_][A-Za-z0-9_]*)\+?=", code))
            for m in re.finditer(r"\b(?:local|declare|typeset|readonly|export)\s+(?:-\w+\s+)*([^;&|]+)", code):
                names.update(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)", m.group(1).split("=")[0]))
            names.update(re.findall(r"\bread\s+(?:-\w+\s+)*([A-Za-z_][A-Za-z0-9_]*)", code))
            names.update(re.findall(r"\bfor\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\b", code))
        self.assertIn("SRC_LINES", names)          # the parser sees the value-bearing variable
        bad = {n for n in names if n in self.SPECIALS or n.startswith("BASH_") or n.startswith("COMP_")}
        self.assertEqual(bad, set())
        self.assertNotRegex(self.text, r"(?<![A-Za-z_])LINES=")

    def test_checkwinsize_is_disabled_right_after_strict_mode(self):
        lines = self.text.splitlines()
        i = lines.index("set -euo pipefail")
        self.assertTrue(lines[i + 1].startswith("shopt -u checkwinsize"))

    def test_last_leg_revokes_token_other_legs_keep_it_via_flag(self):
        self.assertIn("--keep-token", self.text)
        self.assertIn("bao token revoke -self", self.text)
        self.assertIn('rm -f "$TOKEN_FILE"', self.text)


@unittest.skipUnless(hasattr(os, "openpty") and shutil.which("bash"), "needs a pty (os.openpty) and bash")
class TelegramBatchTtyGuardTests(unittest.TestCase):
    """Live mode must refuse when stdout OR stderr is a terminal (a tty can rewrite LINES/COLUMNS)."""

    def run_live(self, *, stdout_tty, stderr_tty):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with tempfile.TemporaryFile() as out:
            argv = ["bash", str(SCRIPT), "--seat", "orchestrator", "--account", "claude",
                    "--env-file", "/nonexistent/.env", "--sha", SHA]
            p = subprocess.run(argv, env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL,
                               stdout=slave if stdout_tty else out, stderr=slave if stderr_tty else out,
                               timeout=30)
            out.seek(0)
            return p.returncode, out.read().decode()

    def test_live_mode_refuses_when_stderr_is_a_tty(self):
        rc, text = self.run_live(stdout_tty=False, stderr_tty=True)
        self.assertEqual(rc, 2)
        self.assertIn("is a terminal", text)

    def test_live_mode_refuses_when_stdout_is_a_tty(self):
        rc, _ = self.run_live(stdout_tty=True, stderr_tty=False)
        self.assertEqual(rc, 2)


class TelegramRecipeSectionTests(unittest.TestCase):
    def setUp(self):
        text = RECIPE.read_text()
        self.section = text[text.index("## r3: Telegram phase"):]

    def leg(self, seat):
        s = self.section
        starts = [m.start() for m in re.finditer(r"^### Leg \d+: ", s, re.M)]
        starts.append(s.index("### Legacy retirement"))
        for i, st in enumerate(starts[:-1]):
            if s[st:].startswith(f"### Leg {i + 1}: {seat} "):
                return s[st:starts[i + 1]]
        self.fail(f"no leg for {seat}")

    def test_three_legs_in_order_each_with_every_step_and_a_rollback(self):
        order = [m.group(1) for m in re.finditer(r"^### Leg \d+: (\w+) ", self.section, re.M)]
        self.assertEqual(order, ["orchestrator", "specialist", "recovery"])
        for seat, acct in PAIRS.items():
            leg = self.leg(seat)
            for step in ("**L0 precheck", "**L2 value-blind import", "**L3 smoke", "**L4 crontab flip",
                         "**L5 verification", "Rollback L2", "Rollback L3",
                         f"crontab -u {acct} /root/crontab-{acct}.t2870.bak-$TS",
                         f"cred:telegram/usage-monitor-{seat}", "\"redactions\":0", "--check-only"):
                self.assertIn(step, leg, (seat, step))
            self.assertIn("--seat " + seat + " --account " + acct, leg)

    def test_keep_token_on_all_but_the_last_leg(self):
        self.assertIn("--keep-token", self.leg("orchestrator"))
        self.assertIn("--keep-token", self.leg("specialist"))
        self.assertNotIn("--keep-token >", self.leg("recovery"))
        self.assertNotRegex(self.leg("recovery"), r'--sha "\$CODE_SHA" --keep-token')

    def test_code_sha_is_a_parameter_and_the_security_gate_is_flagged(self):
        self.assertIn("`CODE_SHA`", self.section)
        self.assertIn("security_gate", self.section)
        self.assertIn("Fable", self.section)
        self.assertNotIn("c7825c15c9996027b3adeead8fba56b644f67840\n", self.section.split("### Step A")[1])

    def test_env_file_is_never_a_target_of_a_destructive_command(self):
        for line in self.section.splitlines():
            if line.lstrip().startswith(("-", "|", "#", "*", ">")) or "never" in line:
                continue
            if "channels/telegram/.env" in line:
                self.assertNotRegex(line, r"\b(rm|mv|shred|unlink|truncate|sed -i)\b", line)

    def test_fable_review_notes_are_in_the_recipe(self):
        self.assertIn("revoking the grant does NOT stop sends", self.section)
        self.assertIn("quarantine", self.section)
        self.assertIn("policy-admin kind", self.section)
        self.assertIn("do NOT add a `safe.directory` wildcard", self.section)
        self.assertIn("no executed coverage", self.section)
        self.assertIn("T-6682", self.section)
        self.assertIn("runuser -u <acct> --", self.section)
        for seat, acct in PAIRS.items():
            self.assertIn("sudo -u $ACCT -H " + "gi" + "t -C", self.leg(seat))
        self.assertNotIn("\ngit -C \"$CHECKOUT\"", self.section)

    def test_default_flip_is_deferred_and_tg9478_is_addressed(self):
        self.assertIn("flipping the default", self.section)
        self.assertIn("TG 9478", self.section)
        self.assertIn("--telegram-credential-source credential-proxy", self.section)


if __name__ == "__main__":
    unittest.main()
