#!/usr/bin/env python3
"""Functional tests for tools/credential_templates.py + the runner (ORG-107 B3, T-6403).

The security contract is tools/test_credential_templates_adversarial.py. This file covers the
working behaviour: happy paths, the thin client helpers against a seat clone (real fetch and push
through the socket), the loader and the shipped examples, restart behaviour and one dev-store
integration test. Real git, real ssh, a real non-root sshd on loopback.
"""
import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import credential_proxy as cp  # noqa: E402
from tools import credential_template_runner as ctr  # noqa: E402
from tools import credential_templates as ct  # noqa: E402
from tools import _credential_proxy_testkit as pk  # noqa: E402
from tools import _credential_templates_testkit as kit  # noqa: E402
from tools._credential_templates_testkit import (  # noqa: E402
    FETCH, LS, PUSH, PUSH_NEW, REMOTE_ID, SSH_CRED, TemplateTestCase,
)

TOOLS = Path(__file__).resolve().parent


def run_cli(argv):
    """cp.main(argv) -> (rc, stdout text)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = cp.main(argv)
    return rc, out.getvalue()


class Case(TemplateTestCase):
    def rig(self, *templates, who="alpha", ttl_s=3600, **kw):
        rig = self.make_trig(branches={"main": 2, "agent/x": 1, "release/1": 1}, **kw)
        for t in templates:
            rig.grant_template_ok(who, t, ttl_s)
        return rig

    def new_push(self, branch="main"):
        clone = self.clone(f"c{len(list(self.tmp.iterdir()))}")
        base = kit.rev_parse(clone, "HEAD")
        new = kit.commit(clone)
        p = {"branch": branch, "new": new, "old": kit.remote_refs(self.bare)[f"refs/heads/{branch}"],
             "bundle": kit.b64(kit.make_bundle(clone, "HEAD", exclude=[base]))}
        return p, new

    def landed(self, branch="main"):
        return kit.remote_refs(self.bare).get(f"refs/heads/{branch}")


class HappyPathTests(Case):
    def test_ls_fetch_push_round_trip_and_run_dirs_are_gone(self):
        rig = self.rig(LS, FETCH, PUSH)
        ls = rig.run("alpha", LS, {})
        self.assertEqual(ls.status, 200, ls.raw[:300])
        self.assertEqual(ls.json()["refs"], {"refs/heads/main": self.shas["main"],
                                             "refs/heads/agent/x": self.shas["agent/x"]})
        p, new = self.new_push()
        r = rig.run("alpha", PUSH, p)
        self.assertEqual((r.status, r.json()["refs"]), (200, {"refs/heads/main": new}), r.raw[:300])
        self.assertEqual(self.landed(), new)
        f = rig.run("alpha", FETCH, {"branches": ["main"], "haves": [self.shas["main"]]})
        self.assertEqual(f.status, 200, f.raw[:300])
        self.assertEqual(f.json()["refs"], {"refs/heads/main": new})
        self.assertEqual(rig.run_dirs(), [])
        self.assertEqual(rig.stray_processes(), [])

    def test_fetch_when_the_caller_is_up_to_date_returns_refs_and_no_bundle(self):
        rig = self.rig(FETCH)
        f = rig.run("alpha", FETCH, {"branches": ["main"], "haves": [self.shas["main"]]})
        self.assertEqual(f.status, 200)
        self.assertEqual(f.json()["refs"], {"refs/heads/main": self.shas["main"]})
        self.assertNotIn("bundle_b64", f.json())

    def test_fetch_of_a_branch_missing_upstream_returns_no_ref(self):
        rig = self.rig(FETCH)
        f = rig.run("alpha", FETCH, {"branches": ["agent/nope"], "haves": []})
        self.assertEqual((f.status, f.json()["refs"]), (200, {}))

    def test_push_creates_a_branch_when_allowed_and_audit_pushed_is_confirmed(self):
        rig = self.rig(PUSH_NEW)
        clone = self.clone("seatc")
        base = kit.rev_parse(clone, "HEAD")
        new = kit.commit(clone)
        p = {"branch": "agent/new1", "new": new, "bundle": kit.b64(kit.make_bundle(clone, "HEAD", exclude=[base]))}
        r = rig.run("alpha", PUSH_NEW, p)
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(self.landed("agent/new1"), new)
        (fin,) = rig.audit("run_finished")
        self.assertEqual((fin["pushed"], fin["pushed_confirmed"]), ({"old": None, "new": new}, True))

    def test_a_refused_push_is_not_reported_as_pushed(self):
        rig = self.rig(PUSH)
        p, _ = self.new_push()
        p["old"] = "b" * 40
        self.assertEqual(rig.run("alpha", PUSH, p).status, 409)
        (fin,) = rig.audit("run_finished")
        self.assertNotIn("pushed", fin)

    def test_templates_listing_shows_only_eligible_templates(self):
        rig = self.rig()
        j = rig.templates_list("alpha").json()
        self.assertEqual({t["id"] for t in j["templates"]}, {LS, FETCH, PUSH, PUSH_NEW, kit.PUSH_PUB})

    def test_lease_expiry_between_runs_is_lease_expired(self):
        rig = self.rig(LS, ttl_s=60)
        self.assertEqual(rig.run("alpha", LS, {}).status, 200)
        rig.clock.advance(61)
        r = rig.run("alpha", LS, {})
        self.assertEqual((r.status, r.json()["error"]), (403, "lease_expired"))


class ClientHelperTests(Case):
    """The thin client against a real seat clone, through the real socket."""

    def sock(self, rig):
        return rig.data("alpha")

    def test_git_fetch_applies_the_returned_bundle_into_remote_tracking_refs(self):
        rig = self.rig(FETCH)
        clone = self.clone("seat")
        other = self.clone("other")
        tip = kit.commit(other)
        kit.git("push", "-q", str(self.bare), "HEAD:refs/heads/main", cwd=other)
        rc, out = run_cli(["git-fetch", "--socket", self.sock(rig), "--template", FETCH, "--repo", str(clone),
                           "--branch", "main", "--remote-name", "up"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(kit.rev_parse(clone, "refs/remotes/up/main"), tip)
        self.assertEqual(json.loads(out)["refs"], {"refs/heads/main": tip})

    def test_git_push_pushes_head_and_the_remote_receives_it(self):
        rig = self.rig(LS, PUSH)
        clone = self.clone("seat")
        new = kit.commit(clone)
        rc, out = run_cli(["git-push", "--socket", self.sock(rig), "--template", PUSH, "--ls-template", LS,
                           "--repo", str(clone), "--branch", "main"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.landed(), new)

    def test_git_push_runs_the_repos_own_pre_push_hook_seat_side_and_it_can_block(self):
        rig = self.rig(LS, PUSH)
        clone = self.clone("seat")
        new = kit.commit(clone)
        hook = clone / ".git" / "hooks" / "pre-push"
        log = self.tmp / "hook.log"
        hook.write_text(f"#!/bin/sh\necho \"$1 $2\" >> {log}\ncat >> {log}\nexit 1\n")
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        before = self.landed()
        rc, _ = run_cli(["git-push", "--socket", self.sock(rig), "--template", PUSH, "--ls-template", LS,
                         "--repo", str(clone), "--branch", "main"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.landed(), before, "a blocked push reached the remote")
        text = log.read_text()
        self.assertIn(f"refs/heads/main {new} refs/heads/main {before}", text)
        hook.write_text("#!/bin/sh\nexit 0\n")
        rc, out = run_cli(["git-push", "--socket", self.sock(rig), "--template", PUSH, "--ls-template", LS,
                           "--repo", str(clone), "--branch", "main"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.landed(), new)

    def test_templates_and_run_subcommands(self):
        rig = self.rig(LS)
        rc, out = run_cli(["templates", "--socket", self.sock(rig)])
        self.assertEqual(rc, 0)
        self.assertIn(LS, out)
        rc, out = run_cli(["run", LS, "--socket", self.sock(rig), "--params", "{}"])
        self.assertEqual(rc, 0, out)
        self.assertIn("refs/heads/main", out)
        rc, out = run_cli(["run", LS, "--socket", self.sock(rig), "--params", '{"x": 1}'])
        self.assertEqual(rc, 1)
        self.assertIn("bad_param", out)


class LoaderTests(unittest.TestCase):
    def test_shipped_examples_load_together_and_the_ssh_credential_has_no_inject_or_destinations(self):
        creds = cp.load_credentials(TOOLS / "credential_proxy.credentials.example.json")
        ts = ct.load_templates(TOOLS / "credential_proxy.templates.example.json", creds)
        self.assertEqual(ts.refs(), ["tmpl:pantheon-config/fetch", "tmpl:pantheon-config/ls",
                                     "tmpl:pantheon-config/push"])
        c = creds.get("cred:github/pantheon-config-deploy")
        self.assertEqual((c.kind, c.destinations, c.header), ("ssh-private-key", (), ""))
        t = ts.get("tmpl:pantheon-config/push")
        self.assertEqual((t.cell, t.remote.host, t.remote.port, t.remote.path),
                         ("auto", "github.com", 22, "example-org/pantheon-config.git"))
        self.assertEqual(t.remote.known_hosts.split(" ")[0], "github.com")        # port 22: a bare host

    def test_known_hosts_names_a_non_default_port_in_brackets(self):
        r = ct.Remote("r", "example.test", 2222, "git", "x/y.git", ("ssh-ed25519 AAAA",))
        self.assertEqual(r.known_hosts, "[example.test]:2222 ssh-ed25519 AAAA\n")
        self.assertEqual(r.url, "ssh://git@example.test:2222/x/y.git")

    def test_empty_template_set_loads(self):
        d = Path(tempfile.mkdtemp(prefix="cpt-l-"))
        self.addCleanup(shutil.rmtree, d, True)
        (d / "t.json").write_text(json.dumps({"schema": ct.SCHEMA_TEMPLATES, "remotes": {}, "templates": {}}))
        ts = ct.load_templates(d / "t.json", cp.load_credentials(TOOLS / "credential_proxy.credentials.example.json"))
        self.assertEqual(ts.refs(), [])

    def test_bundle_header_parser_is_strict_and_bounded(self):
        sha, sha2 = "a" * 40, "b" * 40
        ok = b"# v2 git bundle\n-" + sha.encode() + b" subject\n" + sha2.encode() + b" refs/heads/x\n\nPACK"
        self.assertEqual(ctr.parse_bundle(ok), ([sha], [sha2], b"PACK"))
        bad = [b"# v3 git bundle\n" + sha2.encode() + b" refs/heads/x\n\nPACK",
               b"# v2 git bundle\n" + sha2.encode() + b" refs/heads/x\nPACK",                 # no blank line
               b"# v2 git bundle\n" + sha2.encode() + b" refs/heads/x\n\n",                   # no pack
               b"# v2 git bundle\n\nPACK",                                                    # no heads
               b"# v2 git bundle\n" + sha2.encode() + b" refs/heads/x\n-" + sha.encode() + b"\n\nPACK",
               b"# v2 git bundle\n-" + sha.upper().encode() + b"\n" + sha2.encode() + b" r\n\nPACK",
               b"# v2 git bundle\n" + sha2[:39].encode() + b" refs/heads/x\n\nPACK",
               b"# v2 git bundle\n" + sha2.encode() + b" refs/heads/x\x00\n\nPACK",
               b"# v2 git bundle\n" + sha2.encode() + b" " + b"x" * 2000 + b"\n\nPACK",
               b"# v2 git bundle\n" + (sha2.encode() + b" r\n") * 2000 + b"\nPACK",
               b"# v2 git bundle\n@object-format=sha1\n" + sha2.encode() + b" r\n\nPACK"]
        for blob in bad:
            with self.assertRaises(ValueError, msg=blob[:60]):
                ctr.parse_bundle(blob)

    def test_branch_grammar_helpers(self):
        for good in ("main", "agent/x", "release/1.2", "a-b_c"):
            self.assertTrue(ct.valid_branch(good), good)
        for bad in ("", "-x", "a..b", "a//b", "a/", "a.", "x.lock", "a/.b", "a b", "a@{1}", "é"):
            self.assertFalse(ct.valid_branch(bad), bad)
        self.assertTrue(ct.pattern_matches("agent/*", "agent/x"))
        self.assertFalse(ct.pattern_matches("agent/*", "agent/x/y"))


class SiblingLayoutTests(unittest.TestCase):
    """The /opt install stages five modules side by side under isolated Python mode."""

    def test_serve_under_isolated_mode_finds_the_sibling_modules_and_rejects_a_bad_templates_file(self):
        import subprocess
        d = Path(tempfile.mkdtemp(prefix="cpt-opt-"))
        self.addCleanup(shutil.rmtree, d, True)
        for name in ("credential_proxy.py", "credential_templates.py", "credential_template_ipc.py",
                     "credential_template_runner.py", "credential_template_runner_service.py"):
            shutil.copy(TOOLS / name, d / name)
        help_run = subprocess.run([sys.executable, "-I", str(d / "credential_template_runner_service.py"),
                                   "--help"], capture_output=True, timeout=60)
        self.assertEqual(help_run.returncode, 0, help_run.stderr[-400:])
        self.assertIn(b"--proxy-user", help_run.stdout)
        pk.write_creds_file(d / "credentials.json", {SSH_CRED: kit.ssh_cred_entry()})
        pk.write_seats_file(d / "seats.json")
        (d / "templates.json").write_text("not json")
        (d / "role_id").write_text("x")
        (d / "secret_id").write_text("y")
        for sub in ("state", "notify"):
            (d / sub).mkdir()
        cfg = {"credentials": str(d / "credentials.json"), "seats": str(d / "seats.json"),
               "templates": str(d / "templates.json"), "state_dir": str(d / "state"), "notify": str(d / "notify"),
               "audit": str(d / "audit.jsonl"), "role_id_file": str(d / "role_id"),
               "secret_id_file": str(d / "secret_id"), "dev_insecure_http": True, "bao_addr": "http://127.0.0.1:9",
               "proxy_socket": str(d / "p.sock"), "runner_socket": str(d / "runner.sock"),
               "runner_peer_uid": os.getuid()}
        (d / "config.json").write_text(json.dumps(cfg))
        p = subprocess.run([sys.executable, "-I", str(d / "credential_proxy.py"), "serve", "--config",
                            str(d / "config.json")], capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 2, p.stderr[-400:])
        self.assertIn(b"templates file is not valid JSON", p.stderr)
        self.assertNotIn(b"Traceback", p.stderr)


class ClearIncomingTests(unittest.TestCase):
    def test_failed_incoming_ref_listing_fails_closed(self):
        run = object.__new__(ctr.Run)
        run._git = lambda *args, **kwargs: (1, b"", b"listing failed")
        run._failed = lambda _err: ctr.RunFailure("run_failed")

        with self.assertRaisesRegex(ctr.RunFailure, "run_failed"):
            run._clear_incoming()


class MirrorHygieneTests(Case):
    """S1 / R13: at import time the mirror holds nothing that no upstream tip reaches."""

    def mirror(self, rig):
        return Path(rig.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"

    def unreachable(self, mirror):
        p = kit.git("fsck", "--unreachable", "--no-reflogs", cwd=mirror, check=False)
        return [ln for ln in (p.stdout + p.stderr).decode().splitlines() if ln.startswith("unreachable")]

    def commit_bundle(self, clone, base, tree_entries="", extra_objects=(), header_prereq=None):
        """A bundle for a hand-built commit on `base`; its tree may name objects the pack omits."""
        tree = kit.git("mktree", "--missing", cwd=clone, input=tree_entries.encode()).stdout.decode().strip()
        raw = (f"tree {tree}\nparent {base}\nauthor a <a@x> 1700000000 +0000\n"
               f"committer a <a@x> 1700000000 +0000\n\nhand built\n").encode()
        commit = kit.git("hash-object", "-t", "commit", "-w", "--stdin", cwd=clone, input=raw).stdout.decode().strip()
        listed = "\n".join([commit, tree, *extra_objects]) + "\n"
        pack = kit.git("pack-objects", "--stdout", cwd=clone, input=listed.encode()).stdout
        head = b"# v2 git bundle\n-" + (header_prereq or base).encode() + b" x\n" + commit.encode() + b" refs/heads/x\n\n"
        return commit, head + pack

    def test_a_landed_push_leaves_the_mirror_branch_at_new_with_no_residue(self):
        rig = self.rig(PUSH, FETCH)
        p, new = self.new_push()
        self.assertEqual(rig.run("alpha", PUSH, p).status, 200)
        m = self.mirror(rig)
        self.assertEqual(kit.remote_refs(m).get("refs/heads/main"), new)
        self.assertEqual([r for r in kit.remote_refs(m) if r.startswith("refs/incoming/")], [])
        self.assertFalse((m / ctr.DIRTY_MARKER).exists())
        self.assertEqual(self.unreachable(m), [])

    def test_extra_objects_in_a_landed_push_pack_are_pruned_but_the_pushed_ones_stay(self):
        rig = self.rig(PUSH)
        clone = self.clone("seatx")
        base = kit.rev_parse(clone, "HEAD")
        extra = kit.git("hash-object", "-w", "--stdin", cwd=clone, input=b"attached but never referenced\n"
                        ).stdout.decode().strip()
        new, data = self.commit_bundle(clone, base, extra_objects=[extra])
        r = rig.run("alpha", PUSH, {"branch": "main", "new": new, "old": self.shas["main"], "bundle": kit.b64(data)})
        self.assertEqual(r.status, 200, r.raw[:300])
        m = self.mirror(rig)
        self.assertTrue(kit.has_object(m, new))
        self.assertFalse(kit.has_object(m, extra), "an object no ref reaches stayed in the mirror")
        self.assertEqual(self.unreachable(m), [])

    def test_a_crash_marker_makes_the_next_run_prune_before_import_so_a_link_to_residue_is_refused(self):
        rig = self.rig(FETCH, PUSH_NEW)
        self.assertEqual(rig.run("alpha", FETCH, {"branches": ["main"], "haves": []}).status, 200)
        m = self.mirror(rig)
        planted = kit.git("hash-object", "-w", "--stdin", cwd=m, input=b"residue from a crashed run\n"
                          ).stdout.decode().strip()
        (m / ctr.DIRTY_MARKER).write_text("")
        self.assertTrue(kit.has_object(m, planted))
        # the crashed run also left its refs/incoming/<run_id> pointing at seat bytes: the prune must not be
        # kept from dropping them by that ref (delete incoming refs FIRST, then prune)
        crashed = kit.commit(self.clone("crashseat"), "seat bytes of a crashed run", fname="crashfile")
        crashed_blob = kit.git("rev-parse", f"{crashed}:crashfile", cwd=self.tmp / "crashseat").stdout.decode().strip()
        kit.git("fetch", "-q", str(self.tmp / "crashseat"), "HEAD", cwd=m)
        kit.git("update-ref", "refs/incoming/x_" + "0" * 24, crashed, cwd=m)
        self.assertTrue(kit.has_object(m, crashed))
        clone = self.clone("seatc")
        base = kit.rev_parse(clone, "HEAD")
        # the child's tree links ONLY to a blob that the crashed run's refs/incoming ref was keeping alive
        child, data = self.commit_bundle(clone, base, tree_entries=f"100644 blob {crashed_blob}\tlinked\n")
        r = rig.run("alpha", PUSH_NEW, {"branch": "agent/link", "new": child, "bundle": kit.b64(data)})
        self.assertEqual(r.status, 400, r.raw[:300])
        self.assertEqual(r.json()["error"], "bundle_invalid")
        self.assertFalse(kit.has_object(m, planted), "the residue survived into the import")
        self.assertFalse(kit.has_object(m, crashed), "a crashed run's incoming ref kept its objects through the prune")
        self.assertFalse(kit.has_object(m, crashed_blob))
        self.assertEqual([x for x in kit.remote_refs(m) if x.startswith("refs/incoming/")], [])
        self.assertEqual(self.unreachable(m), [])
        self.assertFalse((m / ctr.DIRTY_MARKER).exists())
        self.assertIsNone(self.landed("agent/link"))
        self.assertFalse(kit.has_object(self.bare, crashed_blob), "a crashed run's seat bytes were published")

    def test_a_prerequisite_must_be_reachable_from_an_upstream_tip(self):
        rig = self.rig(FETCH, PUSH_NEW)
        self.assertEqual(rig.run("alpha", FETCH, {"branches": ["main"], "haves": []}).status, 200)
        m = self.mirror(rig)
        clone = self.clone("seatr")
        stray = kit.commit(clone, "unreachable from every tip")
        kit.git("fetch", "-q", str(clone), "HEAD", cwd=m)                  # the commit is now in the mirror, unreferenced
        self.assertTrue(kit.has_object(m, stray))
        child, data = self.commit_bundle(clone, stray)
        r = rig.run("alpha", PUSH_NEW, {"branch": "agent/stray", "new": child, "bundle": kit.b64(data)})
        self.assertEqual((r.status, r.json()["error"]), (409, "bundle_prereq_missing"), r.raw[:300])


class RevokeCredentialPersistTests(Case):
    def test_template_grants_removed_by_revoke_credential_stay_gone_after_a_restart(self):
        rig = self.rig(LS, FETCH)
        self.assertEqual(rig.admin("POST", "/v1/revoke-credential", {"cred": SSH_CRED}).status, 200)
        rig.restart()
        self.assertEqual(rig.ctl("alpha", "GET", "/v1/grants").json()["grants"], [])
        r = rig.run("alpha", LS, {})
        self.assertEqual(r.status, 403, r.raw[:300])
        self.assertEqual(r.json()["error"], "no_grant")


class RestartTests(Case):
    def test_a_template_grant_survives_a_restart_and_still_runs(self):
        rig = self.rig(LS)
        rig.restart()
        j = rig.ctl("alpha", "GET", "/v1/grants").json()
        self.assertEqual([g["cred"] for g in j["grants"]], [LS])
        self.assertEqual(rig.run("alpha", LS, {}).status, 200)

    def test_a_grant_for_a_template_that_is_gone_is_revoked_on_restart(self):
        rig = self.rig(LS, FETCH)
        rig.tweak_templates = lambda doc: doc["templates"].pop(LS)
        rig.restart()
        j = rig.ctl("alpha", "GET", "/v1/grants").json()
        self.assertEqual([g["cred"] for g in j["grants"]], [FETCH])
        revoked = rig.audit("lease_revoked")
        self.assertEqual([(r["cred"], r["error"]) for r in revoked], [(LS, "credential_no_longer_configured")])
        self.assertEqual(rig.run("alpha", LS, {}).json()["error"], "unknown_template")

    def test_stale_run_dirs_from_a_crash_are_removed_at_startup(self):
        rig = self.rig(LS)
        stale = Path(rig.runner_state_dir) / "runs" / ("x_" + "0" * 24)
        (stale / "home").mkdir(parents=True)
        (stale / "home" / "leftover").write_text("x")
        foreign = Path(rig.runner_state_dir) / "runs" / "not-a-run-dir"
        foreign.mkdir()
        rig.runner_service.close()
        from tools import credential_template_runner_service as runner_service
        rig.runner_service = runner_service.RunnerService(
            kit.listener_copy(rig.runner_activator), rig.runner_state_dir,
            proxy_uid=os.getuid(), bins=rig.runner_bins)
        rig.runner_service.start()
        self.assertFalse(stale.exists())
        self.assertTrue(foreign.exists(), "only runner-named dirs are ever removed")

    def test_restart_with_templates_disabled_revokes_template_grants_and_keeps_b2_working(self):
        rig = self.rig(LS)
        rig.proxy.close()
        proxy = cp.CredentialProxy(
            rig.cp.load_credentials(rig.creds_path), rig.cp.load_seats(rig.seats_path), rig.store,
            state_dir=rig.state_dir, audit_path=rig.audit_path, notify_dir=rig.notify_dir, clock=rig.clock,
            resolver=rig.resolver, upstream_ssl_context=rig.pki.client_context(), peer_cred=rig._peer, templates=None)
        self.addCleanup(proxy.close)
        self.assertEqual(proxy._grants, {})
        self.assertEqual(rig.audit("lease_revoked")[-1]["error"], "credential_no_longer_configured")


@unittest.skipUnless(shutil.which("bao"), "bao CLI not installed")
class DevStoreTests(Case):
    """The test key lives in a throwaway `bao server -dev`; a push runs end to end through BaoStore."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bao = pk.DevBao().start()
        cls.w = pk.configure_credproxy(cls.bao)
        st, _ = cls.bao.kv_put("pantheon-creds", "reserved/" + SSH_CRED[len("cred:"):], {"value": cls.key.text})
        assert st == 200, st

    @classmethod
    def tearDownClass(cls):
        cls.bao.stop()
        super().tearDownClass()

    def test_push_end_to_end_with_the_key_read_from_the_dev_store(self):
        rig = self.rig(PUSH)
        rig.proxy.store = cp.BaoStore(self.bao.addr, role_id=self.w["role_id"], secret_id=self.w["secret_id"],
                                      dev_insecure_http=True)
        p, new = self.new_push()
        r = rig.run("alpha", PUSH, p)
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(self.landed(), new)
        self.assertEqual(kit.hits_in(rig.scan_blobs(), self.patterns), [])


if __name__ == "__main__":
    unittest.main()
