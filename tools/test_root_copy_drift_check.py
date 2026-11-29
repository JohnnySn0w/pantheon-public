"""Tests for tools/root_copy_drift_check.py (T-6424). Run: python3 -m unittest tools.test_root_copy_drift_check"""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools import root_copy_drift_check as m  # noqa: E402

ME = os.getuid()


class Env:
    """A fake root (installed copies) and a fake repo, both owned by the test uid."""

    def __init__(self, tc):
        self._t = tempfile.TemporaryDirectory()
        tc.addCleanup(self._t.cleanup)
        base = Path(self._t.name)
        self.root, self.repo, self.state = base / "root", base / "repo", base / "state"
        for d in (self.root / "usr/local/sbin", self.root / "usr/local/lib", self.repo / "tools", self.state):
            d.mkdir(parents=True)
        self.alerts = []
        self.entries = [
            m.Entry("/usr/local/sbin/a.py", "tools/a.py"),
            m.Entry("/usr/local/sbin/b.sh", "tools/b.sh"),
        ]
        for e, body in zip(self.entries, (b"A\n", b"B\n")):
            (self.repo / e.source).write_bytes(body)
            self.install(e.installed, body)

    def install(self, path, body, mode=0o755):
        p = self.root / path.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
        p.chmod(mode)
        return p

    def run(self, dry_run=False):
        return m.check(entries=self.entries, root=self.root, repo=self.repo, state_dir=self.state,
                       owner_uid=ME, alert=lambda msg: self.alerts.append(msg), dry_run=dry_run,
                       scan_dirs=("usr/local/sbin", "usr/local/lib"))


class CheckTests(unittest.TestCase):
    def test_all_match_is_clean_and_silent(self):
        env = Env(self)
        r = env.run()
        self.assertEqual((r["drift"], r["unmapped"], env.alerts), ({}, [], []))

    def test_drift_alerts_once_on_the_transition_then_rearms(self):
        env = Env(self)
        env.install("/usr/local/sbin/a.py", b"OLD\n")
        r = env.run()
        self.assertIn("/usr/local/sbin/a.py", r["drift"])
        self.assertEqual(len(env.alerts), 1)
        self.assertIn("/usr/local/sbin/a.py", env.alerts[0])
        self.assertIn("install -o root -g root", env.alerts[0])  # the reinstall hint travels with it
        env.alerts.clear()
        env.run()
        self.assertEqual(env.alerts, [])                            # still drifted: no repeat
        env.install("/usr/local/sbin/a.py", b"A\n")
        self.assertEqual(env.run()["drift"], {})                    # reinstalled: clears
        env.install("/usr/local/sbin/a.py", b"OLDER\n")
        env.run()
        self.assertEqual(len(env.alerts), 1)                        # a new drift speaks again

    def test_two_new_drifts_are_one_alert(self):
        env = Env(self)
        env.install("/usr/local/sbin/a.py", b"x\n")
        env.install("/usr/local/sbin/b.sh", b"y\n")
        env.run()
        self.assertEqual(len(env.alerts), 1)
        self.assertIn("a.py", env.alerts[0])
        self.assertIn("b.sh", env.alerts[0])

    def test_writable_or_missing_or_symlink_is_drift(self):
        env = Env(self)
        env.install("/usr/local/sbin/a.py", b"A\n", mode=0o775)
        (env.root / "usr/local/sbin/b.sh").unlink()
        os.symlink("/etc/hostname", env.root / "usr/local/sbin/b.sh")
        r = env.run()
        self.assertIn("writable", r["drift"]["/usr/local/sbin/a.py"])
        self.assertIn("symlink", r["drift"]["/usr/local/sbin/b.sh"])
        (env.root / "usr/local/sbin/b.sh").unlink()
        self.assertIn("cannot read", env.run()["drift"]["/usr/local/sbin/b.sh"])

    def test_unmapped_pantheon_files_are_reported_but_backups_and_caches_are_not(self):
        env = Env(self)
        env.install("/usr/local/sbin/pantheon-mystery", b"#!/bin/sh\n")
        env.install("/usr/local/sbin/a.py.bak-pre-T1", b"old\n")
        env.install("/usr/local/sbin/__pycache__/a.cpython-312.pyc", b"\0")
        env.install("/usr/local/lib/python3.12/dist-packages/x.py", b"\n")
        r = env.run()
        self.assertEqual(r["unmapped"], ["/usr/local/sbin/pantheon-mystery"])
        self.assertEqual(len(env.alerts), 1)
        self.assertIn("pantheon-mystery", env.alerts[0])
        env.alerts.clear()
        env.run()
        self.assertEqual(env.alerts, [])                            # unmapped is transition-only too

    def test_dry_run_neither_alerts_nor_writes_state(self):
        env = Env(self)
        env.install("/usr/local/sbin/a.py", b"x\n")
        r = env.run(dry_run=True)
        self.assertIn("/usr/local/sbin/a.py", r["drift"])
        self.assertEqual((env.alerts, list(env.state.iterdir())), ([], []))

    def test_sop_sourced_entry_compares_the_extracted_block(self):
        env = Env(self)
        sop = env.repo / "sop/standard/x.md"
        sop.parent.mkdir(parents=True)
        sop.write_text("intro\n### `/usr/local/sbin/serve-restore`\n\n```bash\n#!/bin/bash\necho hi\n```\nmore\n")
        env.entries.append(m.Entry("/usr/local/sbin/serve-restore", "sop/standard/x.md",
                                   sop_heading="/usr/local/sbin/serve-restore"))
        env.install("/usr/local/sbin/serve-restore", b"#!/bin/bash\necho hi\n")
        self.assertNotIn("/usr/local/sbin/serve-restore", env.run()["drift"])
        env.install("/usr/local/sbin/serve-restore", b"#!/bin/bash\necho bye\n")
        self.assertIn("/usr/local/sbin/serve-restore", env.run()["drift"])

    def test_alert_failure_keeps_the_finding_unheld(self):
        env = Env(self)
        env.install("/usr/local/sbin/a.py", b"x\n")

        def boom(msg):
            raise OSError("mailbox down")
        m.check(entries=env.entries, root=env.root, repo=env.repo, state_dir=env.state, owner_uid=ME,
                alert=boom, scan_dirs=("usr/local/sbin",))
        env.run()
        self.assertEqual(len(env.alerts), 1)                        # not marked held: retried next run


class VocabTests(unittest.TestCase):
    def test_vocab_differs_per_finding_set_and_ignores_order(self):
        a, b = m.alert_vocab(["/x", "/y"]), m.alert_vocab(["/y", "/x"])
        self.assertEqual(a, b)
        self.assertNotEqual(a, m.alert_vocab(["/x"]))
        self.assertTrue(a.startswith("root-copy-drift (DRIFT "))

    def test_default_route_passes_the_set_vocab(self):
        env = Env(self)
        env.install("/usr/local/sbin/a.py", b"x\n")
        seen = []
        import tools.inbox_consumer as ic
        with unittest.mock.patch.object(ic, "route_failure_alert",
                                        side_effect=lambda agent, msg, vocab: seen.append((agent, vocab))):
            m.check(entries=env.entries, root=env.root, repo=env.repo, state_dir=env.state,
                    owner_uid=ME, scan_dirs=("usr/local/sbin",))
        self.assertEqual(seen, [("recovery", m.alert_vocab(["/usr/local/sbin/a.py"]))])


class ManifestTests(unittest.TestCase):
    def test_every_manifest_source_exists_in_the_repo(self):
        repo = Path(__file__).resolve().parent.parent
        for e in m.MANIFEST:
            with self.subTest(installed=e.installed):
                self.assertTrue((repo / e.source).is_file(), e.source)
                if e.sop_heading:
                    self.assertIsNotNone(m.source_bytes(e, repo))

    def test_sysorch_watch_root_copy_is_mapped(self):
        # T-6544: the T-6418 root install alerted UNMAPPED until this entry existed
        got = {e.installed: e.source for e in m.MANIFEST}
        self.assertEqual(got.get("/usr/local/sbin/pantheon_sysorch_watch.py"), "tools/oom/sysorch_watch.py")

    def test_manifest_pin_root_copy_is_mapped_with_the_group_hint(self):
        # T-6617: root re-pins with the installed copy, never the checkout's
        got = {e.installed: e for e in m.MANIFEST}
        e = got["/usr/local/lib/pantheon-vps-backup/tools/manifest_pin.py"]
        self.assertEqual(e.source, "tools/manifest_pin.py")
        self.assertIn("root_copy_reinstall.py --group backup-lib", m.reinstall_hint(e))

    def test_manifest_paths_are_absolute_and_unique(self):
        paths = [e.installed for e in m.MANIFEST]
        self.assertEqual(len(paths), len(set(paths)))
        # T-7261: the credential proxy's root copy lives under /opt, not /usr/local
        self.assertTrue(all(p.startswith(("/usr/local/", "/opt/pantheon-credential-proxy/")) for p in paths), paths)

    def test_credential_proxy_root_copy_and_policies_are_mapped(self):
        # T-7261: /opt ran an 11-21 proxy while three reviewed merges sat on main, and nothing paged
        got = {e.installed: e.source for e in m.MANIFEST}
        base = "/opt/pantheon-credential-proxy/"
        self.assertEqual(got.get(base + "credential_proxy.py"), "tools/credential_proxy.py")
        for pol in ("credential_proxy.policy.hcl", "credential_proxy.approver-policy.hcl",
                    "credential_proxy.agent-writer-policy.hcl"):
            self.assertEqual(got.get(base + "policy/" + pol), "tools/" + pol)

    def test_credential_proxy_hint_is_the_batched_deploy_not_a_bare_install(self):
        # a root-installed security component: named sha + backup + SHA + verify, never a one-line install
        e = next(x for x in m.MANIFEST if x.installed == "/opt/pantheon-credential-proxy/credential_proxy.py")
        hint = m.reinstall_hint(e)
        self.assertNotIn("sudo install", hint)
        self.assertIn("T-7261", hint)
        self.assertIn("credential_proxy.install-recipe.md", hint)
        self.assertIn("grants persist", hint)   # T-7261: a restart does NOT drop grants; keep that fact here


if __name__ == "__main__":
    unittest.main()
