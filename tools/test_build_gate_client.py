"""build_gate_client: snapshot commits with real git, source planning, ssh args; only ssh is replaced."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import unittest

from tools.build_gate import build_gate_client as cl
from tools.test_build_gate_support import ROOT, SEAT, GateCase, git, parse_verdict

FAKE_SSH = '''#!{py}
import json, os, sys
sys.path.insert(0, {root!r})
from tools.build_gate import build_gate as g
mode = os.environ.get("FAKE_SSH_MODE", "")
data = sys.stdin.buffer.read()
with open({rec!r}, "a") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "stdin_len": len(data)}}) + "\\n")
if mode in ("match", "mismatch", "missing"):
    rid = "20261124T000000Z-abcdef12"
    v = {{"run_id": rid, "reason": "completed", "exit": 5}}
    if mode == "mismatch":
        v["run_id"] = "20261124T000000Z-00000000"
    if mode == "missing":
        del v["run_id"]
    sys.stdout.write("RUN_ID " + rid + "\\n" + json.dumps(v) + "\\n")
    sys.exit(0)
if mode == "drop":
    sys.stdout.write("RUN_ID 20261124T000000Z-abcdef12\\n[gate] fetching\\n")
    sys.stdout.flush()
    sys.exit(255)
tmp = {tmpin!r}
with open(tmp, "wb") as fh:
    fh.write(data)
fd = os.open(tmp, os.O_RDONLY)
sys.exit(g.main([], {{"SSH_ORIGINAL_COMMAND": sys.argv[-1]}}, config_path={cfg!r}, owner_uid=os.getuid(),
                seat={seat!r}, stdin_fd=fd))
'''


class ClientCase(GateCase):
    def setUp(self):
        super().setUp()
        self.rec = self.path("ssh_calls.jsonl")
        self.ssh = self.write_exec("fake_ssh", FAKE_SSH.format(py=sys.executable, root=ROOT, rec=self.rec,
                                                                tmpin=self.path("stdin.bin"), cfg=self.cfg_path, seat=SEAT))
        self.work = self.path("work")
        git("clone", "-q", self.origin, self.work, cwd=self.tmp)
        self.env = {"BUILD_GATE_HOST": "builder.test", "BUILD_GATE_USER": "b-test", "BUILD_GATE_PORT": "2222",
                    "BUILD_GATE_KEY": "/k/id", "BUILD_GATE_SSH": self.ssh, "FAKE_SSH_MODE": ""}
        self.head = git("rev-parse", "HEAD", cwd=self.work)

    def client(self, *argv, env=None, cwd=None):
        out, errbuf = io.BytesIO(), io.StringIO()
        old, saved = sys.stderr, dict(os.environ)
        sys.stderr = errbuf
        try:
            os.environ.update({**self.env, **(env or {})})  # the fake ssh child inherits these
            rc = cl.main(list(argv), dict(os.environ), out, cwd or self.work)
        finally:
            sys.stderr = old
            os.environ.clear()
            os.environ.update(saved)
        return rc, out.getvalue().decode(), errbuf.getvalue()

    def calls(self):
        with open(self.rec) as fh:
            return [json.loads(x) for x in fh if x.strip()]

    def write(self, rel, body="x\n"):
        fp = os.path.join(self.work, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w") as fh:
            fh.write(body)

    def wt_tree(self):
        return cl.worktree_tree(self.work)


class SnapshotPlanTest(ClientCase):
    def test_clean_at_base_sends_no_bundle(self):
        rc, out, err = self.client("run", "r", "--", "test")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.calls()[0]["stdin_len"], 0)
        v = parse_verdict(out)
        self.assertEqual((v["source"], v["head"]), ("remote", self.head))

    def test_dirty_worktree_becomes_a_snapshot_commit_with_every_kind_of_change(self):
        self.write("tracked_new.txt")                       # untracked, not ignored
        self.write(".gitignore", "ignored.txt\n")
        self.write("ignored.txt", "never sent\n")
        self.write("README", "modified\n")                   # modification
        os.remove(os.path.join(self.work, "tools", "setup-models.sh"))  # deletion
        os.rename(os.path.join(self.work, "tools", "a.py"), os.path.join(self.work, "tools", "renamed.py"))  # rename
        os.chmod(os.path.join(self.work, "crates", "echo-demo-app", "Cargo.toml"), 0o755)  # mode change
        status_before = git("status", "--porcelain", cwd=self.work)
        index_before = open(os.path.join(self.work, ".git", "index"), "rb").read()
        tree = self.wt_tree()
        rc, out, err = self.client("run", "r", "--", "test")
        self.assertEqual(rc, 0, out + err)
        v = parse_verdict(out)
        self.assertEqual((v["source"], v["tree"]), ("bundle", tree))
        self.assertNotEqual(v["head"], self.head)
        self.assertEqual(v["base"], self.head)
        src = os.path.join(self.cfg["build_root"], SEAT, "lanes", "gate-default", "r", "src")
        self.assertEqual(open(os.path.join(src, "README")).read(), "modified\n")
        for gone in ("tools/setup-models.sh", "tools/a.py", "ignored.txt"):
            self.assertFalse(os.path.exists(os.path.join(src, gone)), gone)
        self.assertTrue(os.path.exists(os.path.join(src, "tools", "renamed.py")))
        self.assertTrue(os.path.exists(os.path.join(src, "tracked_new.txt")))
        self.assertTrue(os.stat(os.path.join(src, "crates", "echo-demo-app", "Cargo.toml")).st_mode & 0o100)
        self.assertEqual(git("status", "--porcelain", cwd=self.work), status_before)
        self.assertEqual(open(os.path.join(self.work, ".git", "index"), "rb").read(), index_before)
        self.assertEqual(git("for-each-ref", "refs/heads", cwd=self.work).count("build-gate"), 0)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.work), self.head)

    def test_presmoke_on_a_dirty_worktree_warns_but_still_runs(self):
        self.write("n.txt")
        rc, out, err = self.client("run", "r", "--", "presmoke")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("will not match any pushed sha", err)
        self.assertEqual(parse_verdict(out)["source"], "bundle")
        os.remove(os.path.join(self.work, "n.txt"))
        rc, out, err = self.client("run", "r", "--", "presmoke")  # clean: no warning
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("pushed sha", err)
        self.write("n2.txt")
        rc, out, err = self.client("run", "r", "--", "test")  # other commands: no presmoke warning
        self.assertNotIn("pushed sha", err)

    def test_snapshot_commit_has_head_as_parent(self):
        self.write("n.txt")
        tree = self.wt_tree()
        snap = cl.snapshot_commit(self.work, self.head, tree)
        self.assertEqual(git("rev-parse", f"{snap}^", cwd=self.work), self.head)
        self.assertEqual(git("rev-parse", f"{snap}^{{tree}}", cwd=self.work), tree)

    def test_clean_but_head_ahead_of_base_bundles_head_without_a_synthetic_commit(self):
        git("config", "user.name", "t", cwd=self.work)
        git("config", "user.email", "t@t", cwd=self.work)
        self.write("n.txt")
        git("add", "-A", cwd=self.work)
        git("commit", "-q", "-m", "local", cwd=self.work)
        head = git("rev-parse", "HEAD", cwd=self.work)
        rc, out, err = self.client("run", "r", "--", "test")
        v = parse_verdict(out)
        self.assertEqual((rc, v["source"], v["head"], v["base"]), (0, "bundle", head, self.head))
        self.assertGreater(self.calls()[0]["stdin_len"], 0)

    def test_no_upstream_and_no_base_is_refused_clearly(self):
        git("branch", "--unset-upstream", cwd=self.work)
        rc, out, err = self.client("run", "r", "--", "test")
        self.assertEqual(rc, 2)
        self.assertIn("no upstream", err)
        self.assertFalse(os.path.exists(self.rec), "nothing was sent")
        rc, out, err = self.client("run", "r", "--base", self.head, "--", "test")  # explicit base works
        self.assertEqual(rc, 0, out + err)

    def test_no_snapshot_refused_when_head_differs_and_warns_when_dirty(self):
        self.write("n.txt")
        rc, out, err = self.client("run", "r", "--no-snapshot", "--", "test")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("NOT included", err)
        self.assertEqual(self.calls()[0]["stdin_len"], 0)
        v = parse_verdict(out)
        self.assertEqual(v["head"], self.head)
        os.remove(os.path.join(self.work, "n.txt"))
        old_base = git("rev-parse", "HEAD~1", cwd=self.work)
        rc, out, err = self.client("run", "r", "--base", old_base, "--no-snapshot", "--", "test")
        self.assertEqual(rc, 2)
        self.assertIn("HEAD != base", err)

    def test_release_and_demo_installer_never_send_a_bundle_and_need_head_at_base(self):
        self.write("n.txt")  # dirty worktree is irrelevant to a remote-sha build
        for body in (["release"], ["demo-installer", "5"]):
            rc, out, err = self.client("run", "r", "--", *body)
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(self.calls()[-1]["stdin_len"], 0)
        old_base = git("rev-parse", "HEAD~1", cwd=self.work)
        rc, out, err = self.client("run", "r", "--base", old_base, "--", "release")
        self.assertEqual(rc, 2)
        self.assertIn("remote sha only", err)

    def test_bad_base_forms_refused_locally(self):
        for base in ("HEAD", "abc", "A" * 40, "main"):
            rc, out, err = self.client("run", "r", "--base", base, "--", "test")
            self.assertEqual(rc, 2, base)


class TransportTest(ClientCase):
    def test_ssh_args_batchmode_target_and_single_quoted_command(self):
        self.client("run", "r", "--lane", "gate-x", "--env", "ECHO_A=a b", "--timeout", "5", "--", "test", "-p", "echo")
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("-o") + 1], "BatchMode=yes")
        for pair in (("-p", "2222"), ("-i", "/k/id")):
            self.assertEqual(argv[argv.index(pair[0]) + 1], pair[1])
        self.assertIn("b-test@builder.test", argv)
        self.assertEqual(argv[-2], "--")
        import shlex
        self.assertEqual(shlex.split(argv[-1]), ["run", "r", "--base", self.head, "--lane", "gate-x", "--env", "ECHO_A=a b",
                                                 "--timeout", "5", "--", "test", "-p", "echo"])

    def test_target_from_flags_overrides_env_and_missing_target_is_an_error(self):
        rc, out, err = self.client("--host", "other.test", "--user", "b-test", "status")
        self.assertIn("b-test@other.test", self.calls()[0]["argv"])
        rc, out, err = self.client("status", env={"BUILD_GATE_HOST": ""})
        self.assertEqual(rc, 2)
        self.assertIn("no target", err)
        for host in ("a b", "-oProxyCommand=x", "a;b", "$(id)"):
            rc, out, err = self.client("--host", host, "status")
            self.assertEqual(rc, 2, host)

    def test_no_hardcoded_addresses_in_the_client(self):
        src = open(os.path.join(ROOT, "tools", "build_gate", "build_gate_client.py")).read()
        import re
        self.assertIsNone(re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", src))

    def test_run_id_is_passed_through_first_and_exit_is_the_verdicts(self):
        rc, out, err = self.client("run", "r", "--env", "ECHO_STANDIN=exit3", "--", "test")
        self.assertEqual(rc, 3)
        self.assertTrue(out.splitlines()[0].startswith("RUN_ID "))

    def test_verdict_run_id_must_match_the_printed_run_id(self):
        rc, out, err = self.client("run", "r", "--", "test", env={"FAKE_SSH_MODE": "match"})
        self.assertEqual((rc, err), (5, ""))
        for mode, needle in (("mismatch", "'20261124T000000Z-00000000'"), ("missing", "None")):
            rc, out, err = self.client("run", "r", "--", "test", env={"FAKE_SSH_MODE": mode})
            self.assertEqual(rc, cl.EXIT_NO_VALID_VERDICT, mode)
            self.assertEqual(cl.EXIT_NO_VALID_VERDICT, 76)
            self.assertIn("no valid verdict", err)
            self.assertIn(needle, err)

    def test_logs_follow_checks_the_verdict_against_the_requested_id(self):
        rc, out, err = self.client("logs", "20261124T000000Z-abcdef12", "--follow", env={"FAKE_SSH_MODE": "match"})
        self.assertEqual(rc, 5)
        rc, out, err = self.client("logs", "--follow", "20261124T000000Z-11111111", env={"FAKE_SSH_MODE": "match"})
        self.assertEqual(rc, 76)
        self.assertIn("no valid verdict", err)

    def test_connection_drop_prints_the_reattach_command_and_exits_75(self):
        rc, out, err = self.client("run", "r", "--", "test", env={"FAKE_SSH_MODE": "drop"})
        self.assertEqual(rc, 75)
        self.assertIn("logs --follow 20261124T000000Z-abcdef12", err)
        self.assertTrue(out.startswith("RUN_ID 20261124T000000Z-abcdef12"))

    def test_logs_follow_and_status_and_cancel_pass_through(self):
        rc, out, err = self.client("run", "r", "--", "test")
        rid = parse_verdict(out)["run_id"]
        rc, out, err = self.client("logs", "--follow", rid)
        self.assertEqual((rc, parse_verdict(out)["run_id"]), (0, rid))
        self.assertEqual(json.loads(self.client("status")[1])["seat"], SEAT)
        rc, out, err = self.client("cancel", rid)
        self.assertEqual(parse_verdict(out)["reason"], "completed")
        self.assertEqual(self.client("logs", "20261124T000000Z-00000000")[0], 64)

    def test_bad_usage(self):
        for argv in ([], ["run"], ["run", "r"], ["run", "r", "--"], ["run", "r", "--bogus", "x", "--", "test"],
                     ["bogus"], ["fetch", "x"], ["fetch", "20261124T000000Z-00000000", "../x"]):
            rc, out, err = self.client(*argv)
            self.assertEqual(rc, 2, argv)


class FetchTest(ClientCase):
    def release(self):
        rc, out, err = self.client("run", "r", "--", "release")
        self.assertEqual(rc, 0, out + err)
        return parse_verdict(out)["run_id"]

    def test_fetch_verifies_sha256(self):
        rid = self.release()
        dest = self.path("got", "echo")
        os.makedirs(os.path.dirname(dest))
        rc, out, err = self.client("fetch", rid, "echo", "--out", dest)
        self.assertEqual(rc, 0, err)
        self.assertEqual(open(dest, "rb").read(), b"ECHO-BINARY")
        self.assertIn(hashlib.sha256(b"ECHO-BINARY").hexdigest(), out)

    def test_fetch_mismatch_removes_the_file(self):
        rid = self.release()
        with open(os.path.join(self.runs_dir(), rid, "artifacts", "echo"), "wb") as fh:
            fh.write(b"TAMPERED")
        dest = self.path("got-echo")
        rc, out, err = self.client("fetch", rid, "echo", "--out", dest)
        self.assertEqual(rc, 1)
        self.assertIn("mismatch", err)
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_fetch_unknown_artifact_or_run(self):
        rid = self.release()
        self.assertEqual(self.client("fetch", rid, "nothing", "--out", self.path("x"))[0], 1)
        self.assertEqual(self.client("fetch", "20261124T000000Z-00000000", "echo", "--out", self.path("y"))[0], 1)
        self.assertFalse(os.path.exists(self.path("x")))


if __name__ == "__main__":
    unittest.main()
