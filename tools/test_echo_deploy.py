"""Tests for tools/echo_deploy: agent install path, whitelist, build_bundle, deploy client.

No network, no real ssh, no systemd. Activate/rollback live in test_echo_deploy_activate.py.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from collections import namedtuple

from tools.echo_deploy import build_bundle, deploy
from tools.echo_deploy import echo_deploy_agent as agent

GIB = 1024**3
VFS = namedtuple("VFS", "f_bavail f_frsize")


def roomy(_path):
    return VFS(100 * GIB, 1)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def make_tar(members=None, files=None, manifest=True, manifest_files=None, fmt=tarfile.USTAR_FORMAT) -> bytes:
    """files: {name: bytes}. members: extra raw (TarInfo, data|None) pairs."""
    files = {"echo": b"BIN"} if files is None else files
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(data), 0o755
            tf.addfile(ti, io.BytesIO(data))
        if manifest:
            mf = manifest_files if manifest_files is not None else {n: sha(d) for n, d in files.items()}
            mb = json.dumps({"files": mf, "source_commit": "c", "created_at": "t"}).encode()
            ti = tarfile.TarInfo("MANIFEST.json")
            ti.size = len(mb)
            tf.addfile(ti, io.BytesIO(mb))
        for ti, data in members or []:
            tf.addfile(ti, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


class AgentCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "echo")
        self.tmp = tmp.name

    def agent(self, **kw):
        kw.setdefault("statvfs", roomy)
        return agent.Agent(root=self.root, **kw)

    def config_file(self, text=None) -> str:
        path = os.path.join(self.tmp, "deploy.env")
        with open(path, "w") as fh:
            fh.write(text if text is not None else f"ROOT={self.root}\n")
        os.chmod(path, 0o600)
        return path

    def install(self, data: bytes, claim: str | None = None, **kw):
        return self.agent(**kw).install(claim or sha(data), io.BytesIO(data))

    def refused(self, data, reason, claim=None, **kw):
        with self.assertRaises(agent.AgentError) as cm:
            self.install(data, claim, **kw)
        self.assertIn(reason, str(cm.exception))
        # failed install leaves no .incoming, no .tmp-*, no release
        left = os.listdir(self.root)
        self.assertEqual([n for n in left if n.startswith(".tmp-") or n == ".incoming"], [])
        self.assertEqual(os.listdir(os.path.join(self.root, "releases")), [])

    def raw(self, name, typ, **kw):
        ti = tarfile.TarInfo(name)
        ti.type = typ
        for k, v in kw.items():
            setattr(ti, k, v)
        return ti, None


class InstallTest(AgentCase):
    def test_install_ok_modes_and_layout(self):
        data = make_tar(files={"echo": b"BIN", "models/a.onnx": b"M"})
        res = self.install(data)
        self.assertTrue(res["ok"])
        rel = os.path.join(self.root, "releases", sha(data))
        self.assertEqual(open(os.path.join(rel, "echo"), "rb").read(), b"BIN")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(rel, "echo")).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(rel, "models")).st_mode), 0o755)
        self.assertEqual(os.listdir(self.root).count(".incoming"), 0)

    def test_setuid_and_group_write_dropped(self):
        ti = tarfile.TarInfo("echo")
        ti.size, ti.mode = 1, 0o6777
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            tf.addfile(ti, io.BytesIO(b"x"))
            mb = json.dumps({"files": {"echo": sha(b"x")}}).encode()
            m = tarfile.TarInfo("MANIFEST.json")
            m.size, m.mode = len(mb), 0o666
            tf.addfile(m, io.BytesIO(mb))
        data = buf.getvalue()
        self.install(data)
        rel = os.path.join(self.root, "releases", sha(data))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(rel, "echo")).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(rel, "MANIFEST.json")).st_mode), 0o644)

    def test_traversal_refused(self):
        self.refused(make_tar(files={"../evil": b"x"}), "unsafe-path")

    def test_nested_traversal_refused(self):
        self.refused(make_tar(files={"a/../../evil": b"x"}), "unsafe-path")

    def test_absolute_path_refused(self):
        self.refused(make_tar(files={"/etc/evil": b"x"}), "unsafe-path")

    def test_symlink_refused(self):
        self.refused(make_tar(members=[self.raw("lnk", tarfile.SYMTYPE, linkname="/etc/passwd")]), "symlink-member")

    def test_hardlink_refused(self):
        self.refused(make_tar(members=[self.raw("hl", tarfile.LNKTYPE, linkname="echo")]), "hardlink-member")

    def test_device_refused(self):
        self.refused(make_tar(members=[self.raw("dev", tarfile.CHRTYPE, devmajor=1, devminor=3)]), "device-member")

    def test_fifo_refused(self):
        self.refused(make_tar(members=[self.raw("ff", tarfile.FIFOTYPE)]), "device-member")

    def test_duplicate_member_refused(self):
        dup = tarfile.TarInfo("echo")
        dup.size = 1
        self.refused(make_tar(members=[(dup, b"Z")]), "duplicate-member")

    def test_oversize_refused(self):
        self.refused(make_tar(files={"echo": b"x" * 5000}), "oversize", max_bytes=1000)

    def test_low_disk_refused_via_injected_statvfs(self):
        self.refused(make_tar(), "low-disk", statvfs=lambda p: VFS(2 * GIB, 1))

    def test_bundle_sha_mismatch_refused(self):
        self.refused(make_tar(), "bundle-sha-mismatch", claim="0" * 64)

    def test_manifest_hash_mismatch_refused(self):
        self.refused(make_tar(manifest_files={"echo": "0" * 64}), "manifest-mismatch")

    def test_manifest_extra_file_refused(self):
        self.refused(make_tar(files={"echo": b"B", "extra": b"E"}, manifest_files={"echo": sha(b"B")}),
                     "manifest-mismatch")

    def test_manifest_missing_file_refused(self):
        self.refused(make_tar(manifest_files={"echo": sha(b"BIN"), "gone": sha(b"g")}), "manifest-mismatch")

    def test_manifest_absent_refused(self):
        self.refused(make_tar(manifest=False), "manifest-missing")

    def test_not_a_tar_refused(self):
        self.refused(b"not a tar" * 100, "bad-tar")

    def test_failed_install_cleans_incoming_and_tmp(self):
        # explicit: stale .tmp-<sha> and .incoming from a crashed run are cleaned by a failing run
        data = make_tar(manifest_files={"echo": "0" * 64})
        os.makedirs(os.path.join(self.root, ".tmp-" + sha(data)))
        self.refused(data, "manifest-mismatch")

    def test_existing_identical_release_is_idempotent(self):
        data = make_tar()
        self.install(data)
        res = self.install(data)
        self.assertTrue(res["already_installed"])

    def test_existing_different_release_refused(self):
        data = make_tar()
        self.install(data)
        with open(os.path.join(self.root, "releases", sha(data), "echo"), "wb") as fh:
            fh.write(b"TAMPERED")
        with self.assertRaises(agent.AgentError) as cm:
            self.install(data)
        self.assertIn("existing-different-release", str(cm.exception))
        # the pre-existing release is untouched by the refused install
        self.assertEqual(open(os.path.join(self.root, "releases", sha(data), "echo"), "rb").read(), b"TAMPERED")

    def test_writes_stay_under_root(self):
        before = set(os.listdir(self.tmp))
        self.install(make_tar())
        self.assertEqual(set(os.listdir(self.tmp)) - before, {"echo"} - before)


class WhitelistTest(AgentCase):
    def run_main(self, cmd, stdin=b""):
        env = {}
        if cmd is not None:
            env["SSH_ORIGINAL_COMMAND"] = cmd
        out = io.StringIO()
        rc = agent.main(env=env, stdin=io.BytesIO(stdin), stdout=out, statvfs=roomy,
                        config_path=self.config_file(), config_owner_uid=os.getuid())
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        return rc, json.loads(lines[0])

    def test_rejected_commands(self):
        good = "a" * 64
        for cmd in [None, "", "bash", "sh -c id", "install", f"install {good} extra", "install ../x",
                    f"install {good}; id", "activate nothex", "rollback now", "status -v",
                    "cat /etc/passwd", "scp -t /tmp", "install " + "A" * 64]:
            with self.subTest(cmd=cmd):
                rc, res = self.run_main(cmd)
                self.assertEqual(rc, 1)
                self.assertFalse(res["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "releases")))

    def test_install_via_main_one_json_line(self):
        data = make_tar()
        rc, res = self.run_main(f"install {sha(data)}", data)
        self.assertEqual((rc, res["ok"]), (0, True))

    def test_refusal_via_main_exits_nonzero_with_reason(self):
        data = make_tar(files={"../x": b"1"})
        rc, res = self.run_main(f"install {sha(data)}", data)
        self.assertEqual(rc, 1)
        self.assertIn("unsafe-path", res["error"])


class BuildBundleTest(AgentCase):
    def inputs(self):
        d = os.path.join(self.tmp, "in")
        os.makedirs(os.path.join(d, "models", "sub"))
        for rel, data in {"echo": b"BIN", "libonnxruntime.so.1.22.0": b"ORT",
                          "models/b.onnx": b"B", "models/sub/a.bin": b"A"}.items():
            with open(os.path.join(d, rel), "wb") as fh:
                fh.write(data)
        return d

    def build(self, d, out, created="2026-01-01T00:00:00+00:00"):
        return build_bundle.build(os.path.join(d, "echo"), os.path.join(d, "libonnxruntime.so.1.22.0"),
                                  os.path.join(d, "models"), out, "abc123", created)

    def test_deterministic_and_normalised(self):
        d = self.inputs()
        s1 = self.build(d, os.path.join(self.tmp, "1.tar"))
        os.utime(os.path.join(d, "echo"), (12345, 12345))
        s2 = self.build(d, os.path.join(self.tmp, "2.tar"))
        self.assertEqual(s1, s2)
        with tarfile.open(os.path.join(self.tmp, "1.tar")) as tf:
            names = tf.getnames()
            self.assertEqual(names, sorted(names))
            self.assertTrue(all(m.mtime == 0 and m.uid == 0 and m.gid == 0 for m in tf))

    def test_created_at_changes_sha(self):
        d = self.inputs()
        self.assertNotEqual(self.build(d, os.path.join(self.tmp, "1.tar")),
                            self.build(d, os.path.join(self.tmp, "2.tar"), "2027-01-01T00:00:00+00:00"))

    def test_symlink_input_refused(self):
        d = self.inputs()
        os.symlink(os.path.join(d, "echo"), os.path.join(d, "models", "lnk"))
        with self.assertRaises(SystemExit):
            self.build(d, os.path.join(self.tmp, "1.tar"))

    def test_round_trip_build_then_install(self):
        d = self.inputs()
        out = os.path.join(self.tmp, "b.tar")
        s = self.build(d, out)
        self.assertEqual(s, sha(open(out, "rb").read()))
        res = self.agent().install(s, open(out, "rb"))
        self.assertTrue(res["ok"])
        rel = os.path.join(self.root, "releases", s)
        self.assertEqual(open(os.path.join(rel, "models/sub/a.bin"), "rb").read(), b"A")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(rel, "echo")).st_mode), 0o755)
        manifest = json.load(open(os.path.join(rel, "MANIFEST.json")))
        self.assertEqual(manifest["source_commit"], "abc123")
        self.assertEqual(manifest["files"]["echo"], sha(b"BIN"))

    def test_default_created_at_is_commit_time(self):
        import subprocess
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        env = {**os.environ, "GIT_COMMITTER_DATE": "2026-02-03T04:05:06+00:00",
               "GIT_AUTHOR_DATE": "2026-02-03T04:05:06+00:00", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_SYSTEM": "/dev/null"}
        for cmd in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                                      "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", repo, *cmd], env=env, check=True, capture_output=True)
        commit = build_bundle.git(repo, "rev-parse", "HEAD")
        d = self.inputs()
        argv = ["--echo-bin", os.path.join(d, "echo"), "--ort-lib", os.path.join(d, "libonnxruntime.so.1.22.0"),
                "--models-dir", os.path.join(d, "models"), "--repo", repo]
        build_bundle.main(argv + ["--out", os.path.join(self.tmp, "x.tar")])
        with tarfile.open(os.path.join(self.tmp, "x.tar")) as tf:
            m = json.load(tf.extractfile("MANIFEST.json"))
        self.assertEqual(m["source_commit"], commit)
        self.assertEqual(m["created_at"], "2026-02-03T04:05:06Z")


class ClientTest(AgentCase):
    def test_ssh_command_shape_and_ship(self):
        d = BuildBundleTest.inputs(self)
        calls = []

        def runner(cmd, stdin_path=None):
            calls.append((cmd, stdin_path))
            return 0, json.dumps({"ok": True}) + "\n"

        out = os.path.join(self.tmp, "b.tar")
        rc = deploy.main(["ship", "--key", "/k", "--host", "h", "--echo-bin", os.path.join(d, "echo"),
                          "--ort-lib", os.path.join(d, "libonnxruntime.so.1.22.0"),
                          "--models-dir", os.path.join(d, "models"), "--out", out,
                          "--source-commit", "c1", "--created-at", "t"], runner=runner)
        self.assertEqual(rc, 0)
        s = sha(open(out, "rb").read())
        self.assertEqual(calls[0][0][:5], ["ssh", "-i", "/k", "-o", "BatchMode=yes"])
        self.assertEqual([c[0][-1] for c in calls], [f"install {s}", f"activate {s}"])
        self.assertEqual(calls[0][0][-2], "echo@h")
        self.assertEqual((calls[0][1], calls[1][1]), (out, None))

    def test_failure_stops_and_nonzero(self):
        calls = []

        def runner(cmd, stdin_path=None):
            calls.append(cmd)
            return 1, json.dumps({"ok": False, "error": "x"}) + "\n"

        self.assertEqual(deploy.main(["rollback", "--key", "/k", "--host", "h"], runner=runner), 1)
        self.assertEqual(calls[0][-1], "rollback")

    def test_config_restart_sends_exactly_the_named_subsystem(self):
        seen = []

        def runner(cmd, stdin_path=None):
            seen.append((cmd[-1], stdin_path))
            return 0, json.dumps({"ok": True, "op": "config-restart", "subsystem": "speechmatics-stt"})

        with contextlib.redirect_stdout(io.StringIO()):
            rc = deploy.main(["config-restart", "--key", "/k", "--host", "h",
                              "--subsystem", "speechmatics-stt"], runner=runner)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [("config-restart speechmatics-stt", None)])

    def test_config_restart_agent_refusal_exits_nonzero(self):
        def runner(cmd, stdin_path=None):
            return 1, json.dumps({"ok": False, "error": "subsystem-not-allowed"})

        with contextlib.redirect_stdout(io.StringIO()):
            rc = deploy.main(["config-restart", "--key", "/k", "--host", "h",
                              "--subsystem", "foo"], runner=runner)
        self.assertEqual(rc, 1)

    def test_config_restart_refuses_missing_or_multiword_subsystem_before_ssh(self):
        called = []

        def runner(cmd, stdin_path=None):
            called.append(cmd)
            return 0, "{}"

        for extra in ([], ["--subsystem", "stt; id"], ["--subsystem", "a b"], ["--subsystem", "-x"],
                      ["--subsystem", "STT"]):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    deploy.main(["config-restart", "--key", "/k", "--host", "h", *extra], runner=runner)
                self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
