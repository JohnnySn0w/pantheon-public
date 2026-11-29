#!/usr/bin/env python3
"""Self-check for tools/_credential_templates_testkit.py (T-6403).

The adversarial contract is only as good as its fixtures, so these prove the fixtures work
on their own (real git, real non-root sshd, real ssh-agent) before tools/credential_templates.py
exists. Plain unittest; skips cleanly when sshd / git / ssh-agent are absent.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_templates_testkit as kit  # noqa: E402

SKIP = kit.skip_reason()


def ssh_env(remote, tmp, identity, lines=None):
    kh = Path(tmp) / "known_hosts"
    kh.write_text(remote.known_hosts_line(lines))
    env = kit.scrub_env(kit._kit_home())
    env["GIT_ALLOW_PROTOCOL"] = "ssh"
    env["GIT_SSH_COMMAND"] = (f"{kit.SSH} -F /dev/null -o BatchMode=yes -o UserKnownHostsFile={kh} "
                              f"-o GlobalKnownHostsFile=/dev/null -o IdentitiesOnly=yes "
                              f"-o IdentityFile={identity} -o LogLevel=ERROR -o ConnectTimeout=10")
    return env


def ssh_url(remote, bare):
    return f"ssh://{remote.user}@{remote.host}:{remote.port}/{str(bare).lstrip('/')}"


@unittest.skipIf(SKIP, SKIP or "")
class RemoteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = kit.new_root("cptt")
        cls.key = kit.TestKey(cls.root / "k1")
        cls.other = kit.TestKey(cls.root / "k2")
        cls.remote = kit.SshRemote(cls.key).start()

    @classmethod
    def tearDownClass(cls):
        cls.remote.stop()
        kit.rmtree(cls.root)

    def setUp(self):
        self.remote.reset_log()
        self.tmp = Path(tempfile.mkdtemp(prefix="cpt-t-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bare, self.url_path, self.shas = self.remote.new_repo({"main": 2, "agent/x": 1})

    def ls_remote(self, identity=None, lines=None):
        env = ssh_env(self.remote, self.tmp, identity or self.key.path, lines)
        return kit.run([kit.GIT, "ls-remote", "--heads", ssh_url(self.remote, self.bare)], env=env, check=False)

    def test_ls_remote_over_real_ssh_with_pinned_host_key(self):
        p = self.ls_remote()
        self.assertEqual(p.returncode, 0, p.stderr)
        got = {ln.split("\t")[1]: ln.split("\t")[0] for ln in p.stdout.decode().splitlines()}
        self.assertEqual(got, {"refs/heads/main": self.shas["main"], "refs/heads/agent/x": self.shas["agent/x"]})
        self.assertEqual(len(self.remote.recv_entries()), 1)

    def test_push_over_real_ssh_lands_in_the_bare_repo(self):
        clone = kit.make_clone(self.bare, self.tmp / "c")
        new = kit.commit(clone)
        env = ssh_env(self.remote, self.tmp, self.key.path)
        p = kit.run([kit.GIT, "push", ssh_url(self.remote, self.bare), "HEAD:refs/heads/main"], cwd=clone,
                    env=env, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(kit.remote_refs(self.bare)["refs/heads/main"], new)

    def test_forced_command_is_git_shell_only(self):
        env = ssh_env(self.remote, self.tmp, self.key.path)
        p = kit.run([kit.SSH, "-F", "/dev/null", "-o", "BatchMode=yes", "-o", f"UserKnownHostsFile={self.tmp / 'known_hosts'}",
                     "-o", "GlobalKnownHostsFile=/dev/null", "-o", "IdentitiesOnly=yes", "-o", f"IdentityFile={self.key.path}",
                     "-p", str(self.remote.port), f"{self.remote.user}@{self.remote.host}", "id"], env=env, check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn(b"uid=", p.stdout + p.stderr)
        self.assertEqual([e["cmd"] for e in self.remote.recv_entries()], ["id"])

    def test_recorder_captures_original_command_and_environment(self):
        self.ls_remote()
        (e,) = self.remote.recv_entries()
        self.assertIn("git-upload-pack", e["cmd"])
        self.assertEqual(e["env"]["SSH_ORIGINAL_COMMAND"], e["cmd"])
        self.assertNotIn("GIT_SSH_COMMAND", e["env"])     # the client env is not forwarded

    def test_wrong_pinned_host_key_is_refused_before_any_auth(self):
        p = self.ls_remote(lines=self.remote.other_host_key_lines)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b"Host key verification failed", p.stderr)
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(self.remote.auth_events(), [])

    def test_a_different_key_is_not_authorized(self):
        p = self.ls_remote(identity=self.other.path)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.remote.recv_entries(), [])

    def test_temp_trees_obey_worker_guard_naming(self):
        names = [p.name for p in self.remote.dir.rglob("*")] + [p.name for p in self.key.dir.rglob("*")]
        for n in names:
            self.assertNotEqual(n, ".ssh")
            self.assertFalse(n.endswith(".key"), n)
            self.assertFalse(re.match(r"^token.*\.(json|txt|env)$", n), n)

    def test_remote_path_grammar(self):
        self.assertRegex(self.url_path, kit.PATH_RE)
        self.assertRegex(self.remote.user, kit.USER_RE)
        self.assertFalse(self.url_path.startswith("/"))


@unittest.skipIf(SKIP, SKIP or "")
class SlowRemoteTests(unittest.TestCase):
    def test_delay_holds_the_session_open_before_git_shell(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        key = kit.TestKey(root / "k")
        remote = kit.SshRemote(key, delay_s=1.5).start()
        self.addCleanup(remote.stop)
        bare, _, _ = remote.new_repo()
        env = ssh_env(remote, root, key.path)
        t0 = time.monotonic()
        p = kit.run([kit.GIT, "ls-remote", ssh_url(remote, bare)], env=env, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertGreaterEqual(time.monotonic() - t0, 1.4)

    def test_post_delay_keeps_ssh_waiting_after_the_push_landed(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        key = kit.TestKey(root / "k")
        remote = kit.SshRemote(key, post_delay_s=2.0).start()
        self.addCleanup(remote.stop)
        bare, _, _ = remote.new_repo()
        clone = kit.make_clone(bare, root / "c")
        new = kit.commit(clone)
        env = ssh_env(remote, root, key.path)
        proc = subprocess.Popen([kit.GIT, "push", ssh_url(remote, bare), "HEAD:refs/heads/main"], cwd=str(clone),
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(kit.wait_until(lambda: kit.remote_refs(bare).get("refs/heads/main") == new, 8))
        self.assertIsNone(proc.poll(), "ssh should still be waiting out the post delay")
        proc.wait(timeout=15)

    def test_stop_kills_a_sleeping_wrapper(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        key = kit.TestKey(root / "k")
        remote = kit.SshRemote(key, delay_s=30).start()
        bare, _, _ = remote.new_repo()
        env = ssh_env(remote, root, key.path)
        p = subprocess.Popen([kit.GIT, "ls-remote", ssh_url(remote, bare)], env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.assertTrue(kit.wait_until(lambda: kit.procs_mentioning(str(remote.dir)), 8))
        remote.stop()
        p.kill()
        p.wait()
        # T-6267: git's ssh client child carries remote.dir in its argv (the repo path) and exits only
        # once it sees the killed sshd's connection drop; under load that lags the SIGKILL. Allow a
        # bounded drain; any process still mentioning the remote after it is a real leak.
        kit.wait_until(lambda: not kit.procs_mentioning(str(remote.dir)), 5)
        self.assertEqual(kit.procs_mentioning(str(remote.dir)), [])


@unittest.skipIf(SKIP, SKIP or "")
class RepoHelperTests(unittest.TestCase):
    def setUp(self):
        self.root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, self.root)

    def test_seed_clone_commit_bundle_roundtrip(self):
        bare = self.root / "a.git"
        shas = kit.seed_bare(bare, {"main": 3, "agent/y": 2})
        self.assertEqual(kit.remote_refs(bare), {"refs/heads/main": shas["main"], "refs/heads/agent/y": shas["agent/y"]})
        clone = kit.make_clone(bare, self.root / "c")
        new = kit.commit(clone)
        data = kit.make_bundle(clone, "HEAD", exclude=[shas["main"]])
        self.assertTrue(data.startswith(b"# v2 git bundle\n"))
        v = kit.verify_bundle(bare, data)
        self.assertEqual(v.returncode, 0, v.stderr)
        self.assertFalse(kit.has_object(bare, new))

    def test_bundle_with_missing_prerequisite_fails_verify_elsewhere(self):
        a = kit.seed_bare(self.root / "a.git", {"main": 2})
        clone = kit.make_clone(self.root / "a.git", self.root / "c")
        kit.commit(clone)
        data = kit.make_bundle(clone, "HEAD", exclude=[a["main"]])
        other = self.root / "o.git"
        kit.seed_bare(other, {"main": 1})
        v = kit.verify_bundle(other, data)
        self.assertNotEqual(v.returncode, 0)

    def test_full_bundle_has_no_prerequisites_and_verifies_anywhere(self):
        kit.seed_bare(self.root / "a.git", {"main": 2})
        clone = kit.make_clone(self.root / "a.git", self.root / "c")
        kit.commit(clone)
        data = kit.make_bundle(clone, "HEAD")
        other = self.root / "o.git"
        kit.git("init", "-q", "--bare", str(other))
        self.assertEqual(kit.verify_bundle(other, data).returncode, 0)

    def test_scrubbed_env_is_what_helpers_use(self):
        env = kit.scrub_env(self.root)
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        for k in ("GIT_SSH_COMMAND", "SSH_AUTH_SOCK", "LD_PRELOAD", "GIT_DIR"):
            self.assertNotIn(k, env)

    def test_new_root_matches_the_path_grammar(self):
        self.assertRegex(str(self.root).lstrip("/"), kit.PATH_RE)


@unittest.skipIf(SKIP, SKIP or "")
class KeyPatternTests(unittest.TestCase):
    def setUp(self):
        self.root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, self.root)
        self.k, self.d = kit.TestKey(self.root / "a"), kit.TestKey(self.root / "b")
        self.pats = kit.key_patterns(self.k.text, self.d.text)

    def test_key_is_a_real_openssh_private_key_and_pub_matches(self):
        self.assertTrue(self.k.text.startswith("-----BEGIN OPENSSH PRIVATE KEY-----"))
        p = kit.run([kit.SSH_KEYGEN, "-y", "-f", self.k.path]).stdout.decode().split()
        self.assertEqual(p[:2], self.k.pub.split()[:2])

    def test_patterns_cover_raw_body_lines_and_encodings(self):
        import base64
        self.assertIn(self.k.text.encode(), self.pats)
        body = [ln for ln in self.k.text.splitlines() if len(ln) >= 20 and not ln.startswith("-----")]
        unique = [ln for ln in body if ln.encode() not in self.d.text.encode()]
        self.assertGreaterEqual(len(unique), 2)       # the constant first line is rightly excluded
        for ln in unique:
            self.assertIn(ln.encode(), self.pats)
        self.assertIn(base64.b64encode(self.k.text.encode()), self.pats)

    def test_constant_header_windows_are_excluded(self):
        self.assertEqual(kit.hits_in({"decoy": self.d.text}, self.pats), [])
        self.assertNotIn(b"-----BEGIN O", self.pats)

    def test_hits_in_finds_a_leak_in_any_blob(self):
        line = [ln for ln in self.k.text.splitlines()
                if len(ln) >= 20 and ln.encode() in self.pats and not ln.startswith("-----")][0]
        blobs = {"clean": b"nothing here", "leaky": b"x" + line.encode() + b"y"}
        self.assertEqual([n for n, _ in kit.hits_in(blobs, self.pats)], ["leaky"])


@unittest.skipIf(SKIP, SKIP or "")
class RecordingBinTests(unittest.TestCase):
    def setUp(self):
        self.root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, self.root)
        self.key = kit.TestKey(self.root / "k")
        self.decoy = kit.TestKey(self.root / "d")
        self.pats = kit.key_patterns(self.key.text, self.decoy.text)

    def test_logs_argv_env_and_preserves_exit_code_and_output(self):
        s = kit.RecordingBin("/bin/sh", self.root, "sh_shim")
        env = dict(kit.scrub_env(self.root), MARKER="m1")
        p = subprocess.run([str(s.path), "-c", "echo hi; exit 3"], env=env, capture_output=True)
        self.assertEqual((p.returncode, p.stdout), (3, b"hi\n"))
        (c,) = s.calls()
        self.assertEqual(c["argv"], ["-c", "echo hi; exit 3"])
        self.assertEqual(c["env"]["MARKER"], "m1")

    def test_shim_passes_stdin_through_and_never_logs_it(self):
        s = kit.RecordingBin("/bin/cat", self.root, "cat_shim")
        p = subprocess.run([str(s.path)], input=self.key.text.encode(), capture_output=True,
                           env=kit.scrub_env(self.root))
        self.assertEqual(p.stdout, self.key.text.encode())
        self.assertEqual(kit.hits_in({"log": s.log.read_bytes()}, self.pats), [])

    def test_ssh_add_shim_loads_a_key_into_an_agent_from_stdin_without_logging_it(self):
        agent_dir = self.root / "agent"
        agent_dir.mkdir(mode=0o700)
        sock = agent_dir / "sock"
        env = kit.scrub_env(self.root)
        agent = subprocess.Popen([kit.SSH_AGENT, "-D", "-a", str(sock)], env=env, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: (agent.kill(), agent.wait()))
        self.assertTrue(kit.wait_until(sock.exists, 5))
        bins, shims = kit.make_shims(self.root / "shims", ("ssh_add",))
        aenv = dict(env, SSH_AUTH_SOCK=str(sock))
        p = subprocess.run([bins["ssh_add"], "-t", "60", "-"], input=self.key.text.encode(), env=aenv,
                           capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        listed = subprocess.run([kit.SSH_ADD, "-L"], env=aenv, capture_output=True).stdout.decode()
        self.assertEqual(listed.split()[:2], self.key.pub.split()[:2])
        (c,) = shims["ssh_add"].calls()
        self.assertEqual(c["argv"], ["-t", "60", "-"])
        self.assertEqual(kit.hits_in({"shim-log": shims["ssh_add"].log.read_bytes()}, self.pats), [])
        self.assertEqual(kit.hits_in({"agent-cmdline": kit.proc_cmdline(agent.pid),
                                      "agent-environ": kit.proc_environ(agent.pid)}, self.pats), [])

    def test_make_shims_defaults_the_rest_to_real_binaries(self):
        bins, _ = kit.make_shims(self.root / "s2", ("git",))
        self.assertEqual(bins["ssh"], kit.SSH)
        self.assertTrue(bins["git"].endswith("git_shim"))


@unittest.skipIf(SKIP, SKIP or "")
class ProcHelperTests(unittest.TestCase):
    def test_descendants_sees_children_and_ignores_the_dead(self):
        p = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertIn(p.pid, kit.descendants(os.getpid()))
        p.kill()
        p.wait()
        self.assertNotIn(p.pid, kit.descendants(os.getpid()))

    def test_scan_pids_finds_patterns_in_environ_and_cmdline(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "ARGV-NEEDLE"],
                             env={"PATH": "/bin", "ENV_X": "ENV-NEEDLE"})
        self.addCleanup(lambda: (p.kill(), p.wait()))
        time.sleep(0.2)
        hits = kit.scan_pids([p.pid], [b"ARGV-NEEDLE", b"ENV-NEEDLE", b"ABSENT"])
        self.assertEqual(sorted(h[1] for h in hits), ["cmdline", "environ"])
        self.assertEqual(kit.environ_dict(p.pid)["ENV_X"], "ENV-NEEDLE")

    def test_procs_mentioning_finds_by_argv_and_limits_and_sessions_are_readable(self):
        tag = "/tmp/cpt-mention-" + os.urandom(4).hex()
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", tag], start_new_session=True)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertTrue(kit.wait_until(lambda: kit.procs_mentioning(tag), 3))
        pgid, sid = kit.proc_pgid_sid(p.pid)
        self.assertEqual((pgid, sid), (p.pid, p.pid))
        self.assertIsNotNone(kit.proc_limit(p.pid, "Max core file size"))

    def test_async_call_returns_value_and_reraises(self):
        self.assertEqual(kit.AsyncCall(lambda: 7).result(2), 7)
        def boom():
            raise ValueError("x")
        with self.assertRaises(ValueError):
            kit.AsyncCall(boom).result(2)


@unittest.skipIf(SKIP, SKIP or "")
class HostileEnvTests(unittest.TestCase):
    def test_apply_sets_and_restore_unsets_everything(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        before = dict(os.environ)
        h = kit.HostileEnv(root).apply()
        try:
            for k in ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0",
                      "GIT_CONFIG_VALUE_0", "SSH_AUTH_SOCK", "HOME", "GIT_EXEC_PATH", "LD_PRELOAD", "GIT_TRACE"):
                self.assertIn(k, os.environ, k)
        finally:
            h.restore()
        self.assertEqual(dict(os.environ), before)

    def test_sentinel_trips_when_a_child_honours_a_hostile_variable(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        h = kit.HostileEnv(root)
        self.assertFalse(h.ran())
        subprocess.run(["/bin/sh", "-c", h.vars["GIT_SSH_COMMAND"]], capture_output=True)
        self.assertTrue(h.ran())

    def test_kit_helpers_ignore_the_hostile_environment(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        h = kit.HostileEnv(root).apply()
        self.addCleanup(h.restore)
        bare = root / "x.git"
        kit.seed_bare(bare, {"main": 1})          # runs real git with the scrubbed env
        self.assertFalse(h.ran())
        self.assertFalse(h.trace_written())


@unittest.skipIf(SKIP, SKIP or "")
class RigDocTests(unittest.TestCase):
    def test_templates_doc_shape_and_pin_selection(self):
        root = kit.new_root("cptt")
        self.addCleanup(kit.rmtree, root)
        key = kit.TestKey(root / "k")
        remote = kit.SshRemote(key).start()
        self.addCleanup(remote.stop)
        _, url_path, _ = remote.new_repo()
        doc = kit.templates_doc(remote, url_path)
        json.dumps(doc)
        self.assertEqual(doc["schema"], "pantheon-credproxy-templates/v1")
        r = doc["remotes"][kit.REMOTE_ID]
        self.assertEqual((r["host"], r["port"], r["user"], r["path"]), ("localhost", remote.port, remote.user, url_path))
        self.assertEqual(r["host_keys"], remote.host_key_lines)
        self.assertEqual(kit.templates_doc(remote, url_path, "wrong")["remotes"][kit.REMOTE_ID]["host_keys"],
                         remote.other_host_key_lines)
        self.assertNotEqual(remote.host_key_lines, remote.other_host_key_lines)
        ids = set(doc["templates"])
        self.assertEqual(ids, {kit.LS, kit.FETCH, kit.PUSH, kit.PUSH_NEW, kit.PUSH_PUB})
        self.assertTrue(all(t["cred"] == kit.SSH_CRED for t in doc["templates"].values()))
        above = doc["templates"][kit.PUSH_PUB]
        self.assertEqual(above["blast_radius"]["outward_identity"], "unbounded")
        self.assertTrue(above["operator_approval"])
        for tid in ids - {kit.PUSH_PUB}:
            self.assertNotIn("unbounded", doc["templates"][tid]["blast_radius"].values())
            self.assertNotIn("operator_approval", doc["templates"][tid])
        self.assertTrue(doc["templates"][kit.PUSH_NEW]["allow_create"])
        self.assertNotIn("allow_create", doc["templates"][kit.PUSH])
        e = kit.ssh_cred_entry()
        self.assertEqual(e["kind"], "ssh-private-key")
        self.assertNotIn("inject", e)
        self.assertNotIn("destinations", e)

    def test_counting_store_records_reads(self):
        s = kit.CountingStore({"cred:a/b": "v"})
        self.assertEqual(s.read("cred:a/b", "reserved"), "v")
        self.assertEqual(s.reads, ["cred:a/b"])


if __name__ == "__main__":
    unittest.main()
