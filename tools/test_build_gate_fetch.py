"""build_gate fetch-helper (runs as build-fetch): exact arity, independent validation, mirror, keys, pinned."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from unittest import mock

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import RemoteCase, git


class HelperProcessMixin:
    def helper(self, *args):
        p = subprocess.run([sys.executable, self.stub, *args], capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr


class ArityAndValidationTest(HelperProcessMixin, RemoteCase):
    def test_extra_argument_refused_by_the_helper_itself(self):
        for args in (("fetch", "r", self.sha, "extra"), ("fetch", "r", self.sha, "--config", "x"),
                     ("fetch", "r"), ("fetch",), ("pinned", "x"), ("pinned", "r", self.sha), (),
                     ("--config", "/tmp/x", "fetch", "r", self.sha), ("fetch", "r", self.sha + " extra"),
                     ("other", "r", self.sha)):
            rc, out, err = self.helper(*args)
            self.assertEqual(rc, bg.EXIT_REFUSED, args)
            self.assertIn("refused:", err)
            self.assertFalse(os.path.exists(self.cfg["mirror_root"]), "nothing may be created on refusal")

    def test_repo_and_sha_validated_independently(self):
        for repo in ("nope", "../r", "R", "r/../r", "-r", ""):
            self.assertEqual(self.helper("fetch", repo, self.sha)[0], bg.EXIT_REFUSED, repo)
        for sha in ("abc", "A" * 40, self.sha[:39], self.sha + "a", "--upload-pack=x", "HEAD", "-" + "a" * 39):
            self.assertEqual(self.helper("fetch", "r", sha)[0], bg.EXIT_REFUSED, sha)

    def test_helper_mirror_is_group_readable_never_group_writable(self):
        from tools.test_build_gate_support import ROOT
        code = (f"import os,sys;sys.path.insert(0,{ROOT!r});from tools.build_gate import build_gate as g;"
                f"sys.exit(g.main(['fetch-helper','fetch','r',{self.sha!r}],{{}},config_path={self.cfg_path!r},"
                f"owner_uid=os.getuid()))")
        p = subprocess.run([sys.executable, "-c", code], preexec_fn=lambda: os.umask(0), capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        mirror = bg.mirror_path(self.cfg, "r")
        checked = 0
        for root, dirs, files in os.walk(mirror):
            for n in dirs + files:
                st = os.lstat(os.path.join(root, n))
                if not os.path.islink(os.path.join(root, n)):
                    self.assertEqual(st.st_mode & 0o022, 0, os.path.join(root, n))
                    checked += 1
        self.assertGreater(checked, 5)

    def test_unknown_sha_clear_refusal(self):
        rc, out, err = self.helper("fetch", "r", "f" * 40)
        self.assertEqual(rc, bg.EXIT_REFUSED)
        self.assertIn("unknown-sha", err)

    def test_success_creates_mirror_keepalive_and_prints_path(self):
        rc, out, err = self.helper("fetch", "r", self.sha)
        self.assertEqual(rc, 0, err)
        mirror = bg.mirror_path(self.cfg, "r")
        self.assertIn(mirror, out)
        self.assertEqual(git("rev-parse", f"refs/gate/{self.sha}", cwd=mirror), self.sha)
        self.assertEqual(git("config", "uploadpack.allowAnySHA1InWant", cwd=mirror), "true")

    def test_cached_sha_needs_no_remote(self):
        self.assertEqual(self.helper("fetch", "r", self.sha)[0], 0)
        os.rename(self.origin, self.origin + ".gone")
        self.assertEqual(self.helper("fetch", "r", self.sha)[0], 0)

    def test_config_must_be_root_owned_and_not_writable(self):
        os.chmod(self.cfg_path, 0o666)
        with self.assertRaises(bg.Refusal) as cm:
            bg.load_config(self.cfg_path, os.getuid())
        self.assertIn("config-untrusted", str(cm.exception))
        os.chmod(self.cfg_path, 0o644)
        with self.assertRaises(bg.Refusal):
            bg.load_config(self.cfg_path, os.getuid() + 1)
        with self.assertRaises(bg.Refusal):
            bg.load_config(self.path("missing.json"), os.getuid())

    def test_config_rejects_unknown_keys(self):
        with open(self.cfg_path, "w") as fh:
            fh.write('{"seats": [], "bogus": 1}')
        with self.assertRaises(bg.Refusal) as cm:
            bg.load_config(self.cfg_path, os.getuid())
        self.assertIn("unknown key", str(cm.exception))


class KeyAndPinnedTest(HelperProcessMixin, RemoteCase):
    def test_deploy_key_goes_into_ssh_command_with_pinned_known_hosts(self):
        cfg = {**self.cfg, "repos": {"r": {**self.cfg["repos"]["r"], "key": "/etc/build-gate/keys/r"}}}
        seen = {}
        real = bg.run_git

        def spy(cfg_, args, **kw):
            if args and args[0] == "fetch":
                seen["env"] = kw.get("env") or {}
            return real(cfg_, args, **kw)

        with mock.patch.object(bg, "run_git", spy):
            bg._helper_fetch(cfg, "r", self.sha)
        cmd = seen["env"]["GIT_SSH_COMMAND"]
        for needle in ("-i /etc/build-gate/keys/r", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes",
                       "UserKnownHostsFile=/etc/build-gate/known_hosts", "BatchMode=yes"):
            self.assertIn(needle, cmd)

    def test_no_key_means_no_ssh_command(self):
        seen = {}
        real = bg.run_git

        def spy(cfg_, args, **kw):
            if args and args[0] == "fetch":
                seen["env"] = kw.get("env") or {}
            return real(cfg_, args, **kw)

        with mock.patch.object(bg, "run_git", spy):
            bg._helper_fetch(self.cfg, "r", self.sha)
        self.assertNotIn("GIT_SSH_COMMAND", seen["env"])

    def test_pinned_checkout_is_read_only_and_idempotent(self):
        self.cfg = self.build_cfg(pinned={"repo": "r", "sha": self.sha})
        rc, out, err = self.helper("pinned")
        self.assertEqual(rc, 0, err)
        dest = os.path.join(self.cfg["pinned_dir"], self.sha)
        self.assertIn(dest, out)
        f = os.path.join(dest, "tools", "a.py")
        self.assertEqual(open(f).read(), "print(1)\n")
        self.assertEqual(os.stat(f).st_mode & 0o222, 0)
        self.assertEqual(self.helper("pinned")[0], 0)

    def test_pinned_not_configured(self):
        rc, out, err = self.helper("pinned")
        self.assertEqual(rc, bg.EXIT_REFUSED)
        self.assertIn("pinned-not-configured", err)

    def test_call_helper_returns_path_and_surfaces_refusal(self):
        self.assertTrue(bg.call_helper(self.cfg, ["fetch", "r", self.sha]).endswith("r.git"))
        with self.assertRaises(bg.Refusal) as cm:
            bg.call_helper(self.cfg, ["fetch", "r", "e" * 40])
        self.assertIn("unknown-sha", str(cm.exception))
        with self.assertRaises(bg.Refusal):
            bg.call_helper({**self.cfg, "fetch_helper_argv": ["/nonexistent/helper"]}, ["fetch", "r", self.sha])


class PinnedRaceTest(RemoteCase):
    def test_existing_dest_after_rename_collision_is_success(self):
        cfg = self.build_cfg(pinned={"repo": "r", "sha": self.sha})
        dest = os.path.join(cfg["pinned_dir"], self.sha)
        real_rename = os.rename

        def racing(src, dst, *a, **k):
            if dst == dest:  # another helper finished first: same content, dest now exists and is non-empty
                os.makedirs(dest)
                open(os.path.join(dest, "README"), "w").write("x\n")
            return real_rename(src, dst, *a, **k)

        with mock.patch.object(bg.os, "rename", racing):
            got = bg._helper_pinned(cfg)
        self.assertEqual(got, dest)
        self.assertEqual([n for n in os.listdir(cfg["pinned_dir"]) if n.startswith(".tmp")], [])

    def test_a_real_rename_failure_is_still_an_error(self):
        cfg = self.build_cfg(pinned={"repo": "r", "sha": self.sha})
        with mock.patch.object(bg.os, "rename", side_effect=PermissionError("no")):
            with self.assertRaises(PermissionError):
                bg._helper_pinned(cfg)


class ExampleConfigTest(RemoteCase):
    def test_example_config_loads_and_parses_a_run(self):
        import shutil
        from tools.test_build_gate_support import ROOT
        dst = self.path("example.json")
        shutil.copy(os.path.join(ROOT, "tools", "build_gate", "config.example.json"), dst)
        os.chmod(dst, 0o644)
        cfg = bg.load_config(dst, os.getuid())
        job = bg.parse_run(bg.split_command("run echo-prismatic --base " + "a" * 40 + " -- release"), cfg, "b-orchestrator")
        self.assertEqual(job.klass, "release")
        with self.assertRaises(bg.Refusal):  # b-artisan is not a release seat in the example
            bg.parse_run(bg.split_command("run echo-prismatic --base " + "a" * 40 + " -- release"), cfg, "b-artisan")


if __name__ == "__main__":
    unittest.main()
