#!/usr/bin/env python3
"""ORG-107 B4 red-team regression tests (T-6404). Adversary: a steered seat agent.

Dev rig only: in-process proxy, test-CA TLS upstream, in-memory store. No real credential,
no bao, no network beyond loopback. This file records attacks that were tried against
tools/credential_proxy.py; a test that is marked expectedFailure documents a FINDING (the
attack currently succeeds). Do not "fix" such a test by weakening it: fix the proxy, then
drop the decorator.
"""
import ast
import base64
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools import _credential_templates_testkit as tk  # noqa: E402
from tools import credential_proxy as cp  # noqa: E402
from tools import credential_template_runner as ctr  # noqa: E402
from tools import credential_template_runner_service as ctrs  # noqa: E402
from tools import credential_template_ipc as ipc  # noqa: E402
from tools import credential_templates as ct  # noqa: E402
from tools._credential_proxy_testkit import API, RigTestCase  # noqa: E402

MARKER = b"[REDACTED:cred:svc/api]"
HEX = "0123456789abcdef"


def _body_echo():
    """An honest allowlisted upstream that echoes the REQUEST BODY (never the auth header),
    as a validation-error page, a search API or an LLM completion endpoint does."""
    def behave(h, req, up):
        kit.send(h, 200, [("Content-Type", "text/plain")], req.body)
    return behave


class RedactionOracleTests(RigTestCase):
    """F1 (EXTRACTED): the redactor is a membership oracle for 12-byte windows of the value."""

    def _oracle_extract(self, rig, prefix, max_requests=200):
        """Sliding-window extraction. Returns (recovered_text, requests_used)."""
        used = [0]
        self.refusals = []

        def probe(cands):
            used[0] += 1
            r = rig.use("alpha", "/api/x", method="POST", body="\n".join(cands).encode())
            if r.status != 200:                 # a refusal ends the extraction: the attacker keeps what it has
                self.refusals.append(r)
                return []
            lines = r.body.split(b"\n")
            return [c for c, ln in zip(cands, lines) if ln == MARKER]

        unknown = 12 - len(prefix)
        space = [""]
        for _ in range(unknown):
            space = [s + c for s in space for c in HEX]
        hits = probe([prefix + s for s in space])
        if len(hits) != 1:
            return "", used[0]
        known = hits[0]
        while used[0] < max_requests:
            hit = probe([known[-11:] + c for c in HEX])
            if not hit:
                break
            known += hit[0][-1]
        return known, used[0]

    # F1 (closed by T-6521): the proxy refuses a request carrying a window of the value, revokes the grant, and
    # raises an above-bar notify, so the extraction ends at its first refusal.
    def test_F1_echoed_guess_must_not_reveal_which_window_of_the_value_matched(self):
        secret = "sk-or-v1-" + secrets.token_hex(32)      # OpenRouter-shaped: public prefix + 64 hex
        rig = self.make_rig(values={API: secret, kit.ASK: "x", kit.ALWAYS: "x", kit.KEY: "x", kit.PUB: "x"})
        rig.upstream.behave(_body_echo())
        rig.grant_ok("alpha", API, 3600)
        recovered, used = self._oracle_extract(rig, "sk-or-v1-")
        # A secure proxy leaks at most a handful of characters before cutting the seat off.
        self.assertLess(len(recovered), 24, f"recovered {len(recovered)} of {len(secret)} chars in {used} requests")
        # T-6521: the cut-off is a refusal with consequences, not merely a short extraction
        self.assertEqual(len(self.refusals), 1, "the extraction must hit exactly one refusal and stop")
        refusal = self.refusals[0]
        pats = kit.value_patterns(secret, "Bearer " + secret)
        self.assertEqual(refusal.status, 403)
        self.assertNotIn(b"[REDACTED", refusal.raw)                        # no positional marker
        self.assertEqual(kit.find_hits({"refusal": refusal.raw}, pats), [])   # no window or form of the value
        follow = rig.use("alpha")
        self.assertIn((follow.status, follow.json().get("error")), ((403, "lease_revoked"), (403, "no_grant")))
        notes = [n for n in rig.notify() if n.get("event") == "value_reflected"]
        self.assertEqual([(n["seat"], n["above_bar"]) for n in notes], [("alpha", True)])


# =====================================================================================================
# Part 2 (T-6404, defensive half): patch-level + configuration review of the B3 template runner's git/ssh
# children, and hardening regression tests. Nothing here builds an exploit. CVE classes are answered by
# the installed packages' changelogs plus "the runner never reaches the code path"; these tests pin the
# second half so that removing a mitigation turns the suite red. See the matrix (scratchpad redteam-matrix.md).
# =====================================================================================================

ENV_WHITELIST = {"PATH", "HOME", "LC_ALL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT",
                 "GIT_ALLOW_PROTOCOL", "GIT_SSH_COMMAND", "SSH_AUTH_SOCK"}
HOSTILE_AMBIENT = {n: "/nonexistent/hostile" for n in (
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS", "SSH_ASKPASS",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_CONNECTION", "SSH_CLIENT", "GIT_DIR", "GIT_WORK_TREE",
    "GIT_EXEC_PATH", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_PARAMETERS",
    "GIT_PROXY_COMMAND", "GIT_TRACE", "GIT_TRACE_PACKET", "GIT_TRACE2", "GIT_TRACE_CURL", "GIT_CURL_VERBOSE",
    "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_EDITOR", "GIT_TEMPLATE_DIR", "GIT_ALLOW_PROTOCOL", "GIT_PROTOCOL_FROM_USER",
    "GIT_CONFIG_SYSTEM", "GIT_CONFIG_GLOBAL", "GIT_NAMESPACE", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_OBJECT_DIRECTORY", "PYTHONPATH", "PYTHONSTARTUP", "TMPDIR", "XDG_CONFIG_HOME", "EDITOR", "PAGER",
    "http_proxy", "https_proxy", "ALL_PROXY", "LANG", "LC_MESSAGES", "HOME", "PATH")}
# Every git subcommand the runner may start. Anything that touches a working tree, a submodule, a hook-running
# porcelain or a server helper is deliberately absent (CVE-2024-32002/-32004/-32020/-32021/-32465, CVE-2025-48384/-48385).
ALLOWED_GIT_SUBCOMMANDS = {"init", "ls-remote", "fetch", "push", "update-ref", "cat-file", "for-each-ref", "bundle",
                           "rev-list", "index-pack", "merge-base", "gc"}
FORBIDDEN_LITERALS = {"clone", "checkout", "checkout-index", "submodule", "worktree", "restore", "switch", "read-tree",
                      "archive", "apply", "am", "gui", "gitk", "credential", "daemon", "upload-pack", "receive-pack",
                      "http-fetch", "remote-ext", "clean", "reset", "stash", "merge", "pull", "rebase", "cherry-pick",
                      "unpack-objects", "fast-import", "filter-branch", "difftool", "mergetool", "request-pull",
                      "send-email", "svn", "p4", "cvsimport", "instaweb", "web--browse", "--recurse-submodules",
                      "--recursive", "--upload-pack", "--receive-pack", "--exec", "--force", "--force-with-lease",
                      "--mirror", "--delete", "--prune", "--tags", "--config", "--separate-git-dir"}
REQUIRED_LITERALS = {"--end-of-options", "--strict", "--fix-thin", "--no-tags", "--bare", "--template=", "--heads"}
FAKE_ED25519 = "ssh-ed25519 " + base64.b64encode(
    struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes(range(32))).decode()


class _Clock:
    def time(self):
        return time.time()

    def monotonic(self):
        return time.monotonic()


def _unit_run(state_dir, *, known_hosts=None, kind=ct.KIND_FETCH):
    """A Run built without a proxy, store or network: for inspecting the argv/env/config it WOULD use."""
    remote = types.SimpleNamespace(id="local-git", url="ssh://git@localhost:2222/srv/r.git",
                                   known_hosts=known_hosts or f"[localhost]:2222 {FAKE_ED25519}\n")
    tmpl = types.SimpleNamespace(kind=kind, timeout_s=60, remote=remote)
    return ctr.Run(tmpl, {}, state_dir=state_dir, bins=None, clock=_Clock(), handle=ctr.RunHandle(),
                   run_id="x_" + "a" * 24, lease_error=lambda: None, remaining=lambda: 60.0,
                   value_source=ipc.OneShotValue(b"x"))


def _tmpdir(case, prefix="b4-"):
    d = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    case.addCleanup(shutil.rmtree, d, True)
    return Path(d)


def _runner_ast():
    return ast.parse(Path(ctr.__file__).read_text())


def _runner_service_ast():
    return ast.parse(Path(ctrs.__file__).read_text())


class RunnerHardeningStaticTests(unittest.TestCase):
    """Cat 9: argv / env / config level pins. No sshd, no network; they fail if a mitigation is removed."""

    def test_env_is_built_from_nothing_whatever_the_service_environment_holds(self):
        tmp = _tmpdir(self)
        with mock.patch.dict(os.environ, HOSTILE_AMBIENT):
            run = _unit_run(tmp)
            run._setup_dirs()
            for net in (False, True):
                for sock in (False, True):
                    env = run._env(net=net, sock=sock)
                    self.assertLessEqual(set(env), ENV_WHITELIST, (net, sock, set(env) - ENV_WHITELIST))
                    self.assertEqual(("GIT_SSH_COMMAND" in env), net)
                    self.assertEqual(("SSH_AUTH_SOCK" in env), sock)
                    self.assertEqual(env["PATH"], "/usr/bin:/bin")
                    self.assertEqual(env["LC_ALL"], "C")
                    self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
                    self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
                    self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                    self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "ssh")          # exactly ssh: no file, no ext, no git
                    self.assertTrue(env["HOME"].startswith(str(tmp / "runs")), env["HOME"])
                    self.assertNotIn("hostile", json.dumps(env))
                    if sock:
                        self.assertTrue(env["SSH_AUTH_SOCK"].startswith(str(tmp / "runs")), env["SSH_AUTH_SOCK"])

    def test_runner_never_reads_the_ambient_environment_or_uses_a_shell(self):
        tree = _runner_ast()
        bad, popens = [], []
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                if n.value.id == "os" and (n.attr in ("environ", "getenv", "putenv", "system", "popen", "spawnl", "spawnv",
                                                      "spawnlp", "spawnvp", "execl", "execv", "execlp", "execvp", "execve",
                                                      "execvpe", "posix_spawn", "posix_spawnp") or n.attr.startswith("exec")):
                    bad.append(f"os.{n.attr}")
                if n.value.id == "subprocess" and n.attr in ("run", "call", "check_call", "check_output", "getoutput",
                                                             "getstatusoutput"):
                    bad.append(f"subprocess.{n.attr}")
            if isinstance(n, ast.keyword) and n.arg == "shell":
                bad.append("shell=")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "Popen":
                popens.append(n)
        self.assertEqual(bad, [])
        self.assertGreaterEqual(len(popens), 2)            # _exec (git, ssh-add) and the ssh-agent start
        for call in popens:
            kw = {k.arg: k.value for k in call.keywords}
            for need in ("env", "cwd", "stdin", "stdout", "stderr", "close_fds", "start_new_session"):
                self.assertIn(need, kw, need)
            self.assertNotIn("preexec_fn", kw)          # unsafe after the runner service starts threads
            for flag in ("close_fds", "start_new_session"):
                self.assertIsInstance(kw[flag], ast.Constant)
                self.assertIs(kw[flag].value, True, flag)

        service_tree = _runner_service_ast()
        service_class = next(n for n in service_tree.body
                             if isinstance(n, ast.ClassDef) and n.name == "RunnerService")
        init = next(n for n in service_class.body
                    if isinstance(n, ast.FunctionDef) and n.name == "__init__")
        limit_calls = [n for n in ast.walk(init) if isinstance(n, ast.Call)
                       and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                       and n.func.value.id == "resource" and n.func.attr == "setrlimit"]
        self.assertEqual(len(limit_calls), 1)
        limit = limit_calls[0]
        self.assertIsInstance(limit.args[0], ast.Attribute)
        self.assertEqual((limit.args[0].value.id, limit.args[0].attr), ("resource", "RLIMIT_CORE"))
        self.assertIsInstance(limit.args[1], ast.Tuple)
        self.assertEqual([elt.value for elt in limit.args[1].elts], [0, 0])
        thread_or_accept = [n.lineno for n in ast.walk(service_tree) if isinstance(n, ast.Call)
                            and isinstance(n.func, ast.Attribute)
                            and n.func.attr in ("Thread", "accept")]
        self.assertTrue(thread_or_accept)
        self.assertLess(limit.lineno, min(thread_or_accept))

    def test_runner_names_no_checkout_submodule_server_helper_or_force_class_argument(self):
        consts = {n.value for n in ast.walk(_runner_ast()) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        self.assertEqual(sorted(consts & FORBIDDEN_LITERALS), [])
        self.assertEqual(sorted(REQUIRED_LITERALS - consts), [], "a pinned hardening argument was removed")

    def test_git_c_hardening_is_the_reviewed_set(self):
        pairs = dict(c.split("=", 1) for c in ctr.GIT_C)
        self.assertEqual(pairs, {"core.hooksPath": "/dev/null", "core.fsmonitor": "false", "protocol.ext.allow": "never",
                                 "transfer.fsckObjects": "true", "fetch.fsckObjects": "true", "credential.helper": "",
                                 "core.askPass": "", "gc.auto": "0"})
        self.assertEqual(len(ctr.GIT_C), len(pairs))

    def test_ssh_options_are_set_explicitly_even_where_ssh_defaults_already_agree(self):
        """Explicit beats default: a future OpenSSH default change, or a removed line, must not silently reopen a path."""
        run = _unit_run(_tmpdir(self))
        run._setup_dirs()
        words = shlex.split(run._build_ssh_cmd())
        self.assertEqual(words[:3], ["/usr/bin/ssh", "-F", "/dev/null"])
        opts = {w for i, w in enumerate(words) if i and words[i - 1] == "-o"}
        self.assertLessEqual({"BatchMode=yes", "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=/dev/null",
                              "IdentityFile=none", "PreferredAuthentications=publickey", "PasswordAuthentication=no",
                              "KbdInteractiveAuthentication=no", "ProxyCommand=none", "ProxyJump=none",
                              "PermitLocalCommand=no", "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes",
                              "ControlMaster=no", "ControlPath=none", "UpdateHostKeys=no"}, opts)
        self.assertEqual(len([w for w in words if w == "-F"]), 1)
        self.assertEqual([o for o in opts if o.lower().startswith(("verifyhostkeydns", "pkcs11provider", "localcommand",
                                                                    "include", "knownhostscommand", "proxyusefdpass",
                                                                    "securitykeyprovider", "setenv", "sendenv"))], [])

    def test_children_are_fixed_absolute_system_binaries(self):
        self.assertEqual(set(ctr.REAL_BINS), {"git", "ssh", "ssh_agent", "ssh_add"})
        for name, path in ctr.REAL_BINS.items():
            self.assertTrue(path.startswith("/usr/bin/") and "/../" not in path, (name, path))
        run = _unit_run(_tmpdir(self))
        run._setup_dirs()
        self.assertTrue(run._build_ssh_cmd().startswith("/usr/bin/ssh -F /dev/null "))

    def test_run_directories_are_private_and_known_hosts_is_exactly_the_pinned_keys(self):
        tmp = _tmpdir(self)
        run = _unit_run(tmp)
        run._setup_dirs()
        for d in (run.run_dir, run.home, run.agent_dir, tmp / "runs", tmp / "mirrors"):
            self.assertEqual(d.stat().st_mode & 0o777, 0o700, d)
        kh = run.run_dir / "known_hosts"
        self.assertEqual(kh.stat().st_mode & 0o777, 0o600)
        self.assertEqual(kh.read_text(), f"[localhost]:2222 {FAKE_ED25519}\n")
        for ln in kh.read_text().splitlines():                       # no wildcard, CA, revoked or hashed entries
            host, key = ln.split(" ", 1)
            self.assertFalse(host.startswith(("@", "|")) or any(c in host for c in "*?!,"), ln)
        with self.assertRaises(FileExistsError):                      # a run dir is created exclusively, once
            run._setup_dirs()

    @unittest.skipUnless(os.access("/usr/bin/ssh", os.X_OK), "no /usr/bin/ssh")
    def test_effective_ssh_configuration_is_pinned_and_the_system_config_is_bypassed(self):
        """`ssh -G` prints the configuration ssh WOULD use, without connecting. This pins the default-valued
        keys the runner relies on rather than sets: VerifyHostKeyDNS, PKCS11Provider, Compression, ProxyCommand."""
        tmp = _tmpdir(self)
        run = _unit_run(tmp)
        run._setup_dirs()
        argv = shlex.split(run._build_ssh_cmd()) + ["-G", "-p", "2222", "git@localhost"]
        p = subprocess.run(argv, capture_output=True, timeout=20, cwd=str(run.home),
                           env={"PATH": "/usr/bin:/bin", "HOME": str(run.home), "LC_ALL": "C"})
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        cfg = {}
        for ln in p.stdout.decode().splitlines():
            k, _, v = ln.partition(" ")
            cfg.setdefault(k, []).append(v)
        one = lambda k: cfg.get(k, [None])[0]  # noqa: E731
        for k, v in (("stricthostkeychecking", "true"), ("batchmode", "yes"), ("forwardagent", "no"),
                     ("forwardx11", "no"), ("verifyhostkeydns", "false"), ("updatehostkeys", "false"),
                     ("permitlocalcommand", "no"), ("compression", "no"), ("controlmaster", "false"),
                     ("clearallforwardings", "yes"), ("gssapiauthentication", "no"), ("hostbasedauthentication", "no"),
                     ("passwordauthentication", "no"), ("kbdinteractiveauthentication", "no"),
                     ("preferredauthentications", "publickey"), ("globalknownhostsfile", "/dev/null"),
                     ("securitykeyprovider", "internal")):
            self.assertEqual(one(k), v, k)
        self.assertEqual(cfg.get("identityfile"), ["none"])
        self.assertEqual(one("identityagent"), str(run.agent_dir / "sock"))
        self.assertEqual(one("userknownhostsfile"), str(run.run_dir / "known_hosts"))
        for k in ("proxycommand", "proxyjump", "localcommand", "pkcs11provider", "knownhostscommand", "sendenv", "setenv",
                  "remotecommand", "include", "match"):
            self.assertNotIn(k, cfg, k)
        self.assertIn(one("controlpath"), (None, "none"))
        # /etc/ssh/ssh_config (not read thanks to `-F /dev/null`) carries `SendEnv LANG LC_*` and
        # `GSSAPIAuthentication yes` on this image; neither may appear in the effective configuration.
        self.assertNotIn("sendenv", cfg)


class RefAndRemoteGrammarTests(unittest.TestCase):
    """Cat 5 / cat 9: refspec-shaped, option-shaped and transport-shaped strings are refused as plain validation
    input, BEFORE any process exists. Unit level (no sshd): complements the end-to-end suite."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="b4g-", dir="/tmp"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, True)

    def _doc(self, **remote_over):
        remote = {"host": "git.example.test", "port": 2222, "user": "git", "path": "srv/r.git",
                  "host_keys": [FAKE_ED25519]}
        remote.update(remote_over)
        common = {"cred": tk.SSH_CRED, "remote": "r1", "allowed_refs": ["main", "agent/*"],
                  "eligible_seats": ["alpha"], "max_ttl_s": 3600, "timeout_s": 60}
        return {"schema": "pantheon-credproxy-templates/v1", "remotes": {"r1": remote},
                "templates": {tk.FETCH: dict(common, kind="git-ssh-fetch", blast_radius=dict(kit.BLAST_NONE)),
                              tk.PUSH: dict(common, kind="git-ssh-push", blast_radius=dict(tk.BLAST_PUSH))}}

    def _load(self, doc):
        d = Path(tempfile.mkdtemp(dir=str(self.root)))
        creds = cp.load_credentials(kit.write_creds_file(d / "credentials.json",
                                                         {tk.SSH_CRED: tk.ssh_cred_entry(eligible_seats=["alpha"])}))
        (d / "templates.json").write_text(json.dumps(doc))
        return ct.load_templates(d / "templates.json", creds)

    def test_refspec_option_and_transport_shaped_branches_are_bad_param(self):
        ts = self._load(self._doc())
        fetch, push = ts.get(tk.FETCH), ts.get(tk.PUSH)
        for bad in (":main", "main:", "main:main", "+main", "+refs/heads/main:refs/heads/main", "*", "agent/*", "agent/**",
                    "refs/heads/main:refs/heads/agent/x", "HEAD:main", "main^{commit}", "main@{0}", "main~1", "main^",
                    "main?", "ma[in]", "-main", "-", "--", "--end-of-options", "--upload-pack=x", "-oProxyCommand=x",
                    "agent/-x", "agent/.x", "x.lock", "a..b", "a//b", "main/", "main.", "\nmain", "main\n", "ma in",
                    "main\\x", "ext::sh -c id", "file:///etc/passwd", "ssh://evil.test/x", "git://evil.test/x",
                    "http://evil.test/x", "main\x00", "", "é", "x" * 201):
            with self.assertRaises(ct.ParamError, msg=repr(bad)) as cm:
                ct.parse_params(fetch, {"branches": [bad], "haves": []})
            self.assertEqual(cm.exception.name, "branches")
            with self.assertRaises(ct.ParamError, msg=repr(bad)) as cm:
                ct.parse_params(push, {"branch": bad, "new": "a" * 40, "bundle": "QUJD"})
            self.assertEqual(cm.exception.name, "branch")

    def test_well_formed_branches_outside_allowed_refs_are_ref_denied_not_passed_on(self):
        ts = self._load(self._doc())
        fetch = ts.get(tk.FETCH)
        for br in ("release/1", "agent/a/b", "agent", "main2", "HEAD", "refs/heads/main", "Main", "main/x", "agentx/y"):
            with self.assertRaises(ct.RefDenied, msg=br):
                ct.parse_params(fetch, {"branches": [br], "haves": []})
        self.assertEqual(ct.parse_params(fetch, {"branches": ["agent/x", "main"], "haves": []})["branches"],
                         ["agent/x", "main"])

    def test_object_names_are_exactly_forty_lowercase_hex_and_never_the_null_id(self):
        push = self._load(self._doc()).get(tk.PUSH)
        for bad in ("0" * 40, "A" * 40, "a" * 39, "a" * 41, "HEAD", "main", "-" + "a" * 39, "a" * 40 + "\n", " " + "a" * 39):
            with self.assertRaises(ct.ParamError, msg=repr(bad)) as cm:
                ct.parse_params(push, {"branch": "main", "new": bad, "bundle": "QUJD"})
            self.assertEqual(cm.exception.name, "new")
        with self.assertRaises(ct.ParamError) as cm:
            ct.parse_params(push, {"branch": "main", "new": "a" * 40, "old": "b" * 41, "bundle": "QUJD"})
        self.assertEqual(cm.exception.name, "old")

    def test_remote_fields_cannot_smuggle_a_transport_helper_or_an_ssh_option(self):
        cases = {"host": ["ext::sh -c id", "ext::", "file:///etc", "-oProxyCommand=x", "a$(id).test", "a`id`.test",
                          "a;b.test", "%h.test", "a%u.test", "a b.test", "git.example.test:22", "git.example.test.",
                          "xn--.test\n"],
                 "user": ["-oProxyCommand=x", "a$(id)", "a`id`", "a;b", "%r", "ext::x", "root name", "git\n"],
                 "path": ["ext::sh -c id", "file:///etc/x", "-x", "a b", "$(id)", "a%20b", "~/x", "a:b", "a\nb", "a'b"]}
        for field, vals in cases.items():
            for v in vals:
                with self.assertRaises(cp.PolicyError, msg=(field, v)):
                    self._load(self._doc(**{field: v}))
        ok = self._load(self._doc()).get(tk.FETCH).remote
        self.assertEqual(ok.url, "ssh://git@git.example.test:2222/srv/r.git")
        self.assertTrue(ok.url.startswith("ssh://"))
        self.assertEqual(ok.known_hosts, f"[git.example.test]:2222 {FAKE_ED25519}\n")

    def test_wildcards_never_cross_a_path_segment_or_match_an_empty_one(self):
        self.assertTrue(ct.pattern_matches("agent/*", "agent/x"))
        for br in ("agent/x/y", "agent", "agent//x", "xagent/x"):
            self.assertFalse(ct.pattern_matches("agent/*", br), br)
        # pattern_matches alone would let `*` match an empty segment; valid_branch (run first by parse_params and
        # by the ls-remote filter) is what refuses "agent/", so that ordering is pinned here.
        self.assertFalse(ct.valid_branch("agent/"))
        self.assertFalse(ct.valid_branch("agent//x"))
        for bad in ("a*b", "**", "agent/**", "agent/x*", "*x", "[a]", "a?"):
            self.assertFalse(ct._valid_pattern(bad), bad)


class TemplateRunnerChildTests(tk.TemplateTestCase):
    """Cat 9 + cat 8 on the real-git / real-ssh / non-root sshd rig of the B3 testkit (loopback only)."""

    n = 0

    def rig(self, *templates, shims=(), branches=None, **kw):
        if shims:
            d = tk.new_root("cpb4")
            self.addCleanup(tk.rmtree, d)
            kw["runner_bins"], self.shims = tk.make_shims(d, shims)
        rig = self.make_trig(branches=branches or {"main": 2}, **kw)
        for t in templates:
            rig.grant_template_ok("alpha", t, 3600)
        return rig

    def bundle_params(self, branch, *, old=True):
        TemplateRunnerChildTests.n += 1
        clone = tk.make_clone(self.bare, self.tmp / f"seat{TemplateRunnerChildTests.n}")
        base, new = tk.rev_parse(clone, "HEAD"), None
        new = tk.commit(clone)
        p = {"branch": branch, "new": new, "bundle": tk.b64(tk.make_bundle(clone, "HEAD", exclude=[base]))}
        tip = tk.remote_refs(self.bare).get(f"refs/heads/{branch}")
        if old and tip:
            p["old"] = tip
        return p

    @staticmethod
    def sub(argv):
        i = 0
        while i < len(argv):
            if argv[i] in ("-c", "-C"):
                i += 2
            elif argv[i].startswith("-"):
                i += 1
            else:
                return argv[i]
        return None

    def test_every_git_child_is_in_the_reviewed_subcommand_set_with_strict_import_and_plain_refspecs(self):
        rig = self.rig(tk.LS, tk.FETCH, tk.PUSH, shims=("git",))
        self.assertEqual(rig.run("alpha", tk.LS, {}).status, 200)
        self.assertEqual(rig.run("alpha", tk.FETCH, {"branches": ["main"], "haves": []}).status, 200)
        r = rig.run("alpha", tk.PUSH, self.bundle_params("main"))
        self.assertEqual(r.status, 200, r.raw[:300])
        calls = self.shims["git"].calls()
        seen = {self.sub(c["argv"]) for c in calls}
        self.assertLessEqual(seen, ALLOWED_GIT_SUBCOMMANDS, seen - ALLOWED_GIT_SUBCOMMANDS)
        self.assertGreaterEqual(seen, {"ls-remote", "fetch", "push", "index-pack", "bundle", "update-ref"})
        for c in calls:
            argv, sc = c["argv"], self.sub(c["argv"])
            self.assertEqual(c["env"].get("GIT_ALLOW_PROTOCOL"), "ssh", argv)
            self.assertFalse([a for a in argv if a.startswith(("--recurse", "--upload-pack", "--receive-pack", "--exec",
                                                               "--force", "--mirror", "--delete", "--prune"))], argv)
            after = argv[argv.index("--end-of-options") + 1:] if "--end-of-options" in argv else []
            if sc == "index-pack":
                self.assertTrue({"--stdin", "--strict", "--fix-thin"} <= set(argv), argv)
            elif sc == "push":
                self.assertEqual(len(after), 2, argv)
                self.assertTrue(after[0].startswith("ssh://"), argv)
                self.assertRegex(after[1], r"^[0-9a-f]{40}:refs/heads/[A-Za-z0-9._/-]+$")
            elif sc == "fetch":
                self.assertIn("--no-tags", argv)
                self.assertTrue(after[0].startswith("ssh://"), argv)
                for spec in after[1:]:
                    src, _, dst = spec.partition(":")
                    self.assertEqual(src, dst, spec)
                    self.assertRegex(src, r"^refs/heads/[A-Za-z0-9._/-]+$")
            elif sc == "ls-remote":
                self.assertIn("--heads", argv)
                self.assertEqual(len(after), 1, argv)
            elif sc == "bundle":
                self.assertEqual(argv[argv.index("bundle") + 1], "create", argv)

    def test_fetch_does_not_recurse_into_a_submodule_named_by_the_fetched_tree(self):
        """A branch whose tree carries a gitlink and a .gitmodules is ordinary data. Contacting the submodule's
        URL would mean the mirror recursed (CVE-2024-32002 / -48384 class); it must not."""
        rig = self.rig(tk.FETCH)
        sub_bare, sub_path, sub_shas = self.remote.new_repo({"main": 1})
        work = self.tmp / "gitlinkwork"
        tk.make_clone(self.bare, work)
        tk.git("checkout", "-q", "-b", "agent/sm", cwd=work)
        tk.git("update-index", "--add", "--cacheinfo", f"160000,{sub_shas['main']},sub", cwd=work)
        (work / ".gitmodules").write_text(
            f'[submodule "sub"]\n\tpath = sub\n\turl = ssh://{self.remote.user}@localhost:{self.remote.port}/{sub_path}\n')
        tk.git("add", "--", ".gitmodules", cwd=work)
        tk.git("commit", "-q", "-m", "gitlink", cwd=work)
        tk.git("push", "-q", str(self.bare), "agent/sm:refs/heads/agent/sm", cwd=work)
        self.remote.reset_log()
        r = rig.run("alpha", tk.FETCH, {"branches": ["agent/sm"], "haves": []})
        self.assertEqual(r.status, 200, r.raw[:300])
        cmds = [e["cmd"] for e in self.remote.recv_entries()]
        self.assertEqual(len(cmds), 2, cmds)                                    # ls-remote + the one fetch
        self.assertEqual([c for c in cmds if sub_path in c], [], cmds)
        mirror = Path(rig.runner_state_dir) / "mirrors" / f"{tk.REMOTE_ID}.git"
        self.assertFalse((mirror / "modules").exists())
        self.assertFalse((mirror / "worktrees").exists())

    def test_store_failure_or_a_non_key_value_stops_the_run_before_any_child_touches_the_remote(self):
        rig = self.rig(tk.LS, shims=("git", "ssh_agent", "ssh_add"))
        for label, patch in (("store error", mock.patch.object(rig.store, "read", side_effect=cp.StoreError("down"))),
                             ("not a key", mock.patch.object(rig.store, "read", return_value="not-a-private-key")),
                             ("control byte", mock.patch.object(rig.store, "read",
                                                                return_value=self.key.text + "\x00"))):
            with patch:
                r = rig.run("alpha", tk.LS, {})
            self.assertEqual((r.status, r.json().get("error")), (503, "store_unavailable"), (label, r.raw[:200]))
            self.assertNotIn("refs", r.json())
        self.assertEqual(self.shims["ssh_agent"].calls(), [])
        self.assertEqual(self.shims["ssh_add"].calls(), [])
        self.assertEqual(self.remote.recv_entries(), [])

    def test_a_failed_run_finished_audit_withholds_the_result_and_frees_the_slot(self):
        rig = self.rig(tk.LS)
        orig = rig.proxy.audit.write

        def flaky(event, **kw):
            if event == "run_finished":
                rig.proxy.audit.degraded = True
                raise cp.Refusal("audit_unavailable")
            return orig(event, **kw)

        rig.proxy.audit.write = flaky
        r = rig.run("alpha", tk.LS, {})
        self.assertEqual((r.status, r.json().get("error")), (503, "audit_unavailable"), r.raw[:300])
        self.assertNotIn("refs", r.json())
        self.assertEqual(len(rig.audit("run_started")), 1)
        rig.proxy.audit.write = orig
        rig.proxy.audit.degraded = False
        for _ in range(3):                                      # the per-seat run slot was not leaked (cap is 2)
            self.assertEqual(rig.run("alpha", tk.LS, {}).status, 200)

    def test_template_grant_revocation_survives_a_proxy_restart_and_a_live_grant_still_runs(self):
        rig = self.rig(tk.LS)
        rig.grant_template_ok("beta", tk.LS, 3600)
        gid = rig.ctl("alpha", "GET", "/v1/grants").json()["grants"][0]["grant_id"]
        self.assertEqual(rig.ctl("alpha", "DELETE", f"/v1/grants/{gid}").status, 204)
        rig.restart()
        r = rig.run("alpha", tk.LS, {})
        self.assertEqual((r.status, r.json().get("error")), (403, "no_grant"), r.raw[:200])
        self.assertEqual(rig.run("beta", tk.LS, {}).status, 200)

    # ---- F4 (NOTE, lowest severity): CVE-2024-52005 is not in the installed git changelog (see matrix)
    def test_F4_terminal_control_bytes_from_a_remote_are_not_returned_in_stderr_tail(self):
        run = _unit_run(_tmpdir(self))
        tail = run._tail(b"remote: \x1b[2J\x1b]0;title\x07\x1b[31mred\x1b[0m\r\nfatal: x\n")
        self.assertIsNone(re.search("[\x00-\x08\x0b-\x1f\x7f]", tail), repr(tail))

    # ---- F1c: the F1 oracle shape through the template path (closed by T-6521)
    def test_F1c_remote_rejection_stderr_must_not_reveal_whether_a_branch_name_held_a_window_of_the_key(self):
        """A remote that rejects a push prints `! [remote rejected] <sha> -> agent/<name>`, echoing the seat's
        branch. Before T-6521 the runner redacted 12-byte windows of the key from stderr_tail in place, so a branch
        named after a window came back as [REDACTED] and any other name came back verbatim: a 1-bit oracle (F1, via
        stderr_tail). Reasoned limits: branch names cannot hold '+', '=' or newline, so only in-line windows of
        the base64 body are testable.

        Ruled shape (T-6521, Option A): nothing is ever redacted in place and no stderr text is returned. The hit
        run gets the fixed category 403 value_reflected; the grant is revoked and the operator is notified. The miss run
        (a SECOND seat, because the hitting seat's grant is gone) gets run_failed with no echoed text. The
        hit-vs-miss difference in CATEGORY is the accepted 1-bit-per-grant residual: the ruled shape trades it for
        the revocation of the grant plus the operator's re-grant, so the oracle yields at most one bit per approval."""
        rig = self.rig(tk.PUSH_NEW, tk.LS, tk.FETCH, branches={"main": 2})
        rig.grant_template_ok("beta", tk.PUSH_NEW, 3600)
        hook = self.bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'rejected by policy' >&2\nexit 1\n")
        hook.chmod(0o755)
        window = next(ln[i:i + 12] for ln in self.key.text.splitlines() if not ln.startswith("-----")
                      for i in range(len(ln) - 11)
                      if re.fullmatch(r"[A-Za-z0-9]{12}", ln[i:i + 12]) and ln[i:i + 12] not in self.decoy.text)
        miss = "M0ckGuess123"
        self.assertNotIn(miss, self.key.text)
        tails, raws = {}, {}
        hit_r = rig.run("alpha", tk.PUSH_NEW, self.bundle_params(f"agent/{window}", old=False))
        self.assertEqual((hit_r.status, hit_r.json()), (403, {"error": "value_reflected"}), hit_r.raw[:300])
        miss_r = rig.run("beta", tk.PUSH_NEW, self.bundle_params(f"agent/{miss}", old=False))
        self.assertEqual(miss_r.json().get("error"), "run_failed", miss_r.raw[:300])
        for label, r in (("hit", hit_r), ("miss", miss_r)):
            tails[label] = r.json().get("stderr_tail", "")
            raws[label] = r.raw
        self.assertEqual("[REDACTED]" in tails["hit"], "[REDACTED]" in tails["miss"], tails)
        self.assertFalse("[REDACTED]" in tails["hit"] or "[REDACTED]" in tails["miss"], tails)
        for label, raw in raws.items():
            self.assertNotIn(b"[REDACTED", raw, label)
            self.assertNotIn(b"rejected by policy", raw, label)           # no hook text
            self.assertNotIn(f"agent/{miss}".encode(), raw, label)         # no echoed branch name
            self.assertNotIn(window.encode(), raw, label)
        # the hit has consequences: the grant is revoked, the operator is notified, and the seat is locked out of EVERY
        # template on that credential until a store approval
        notes = [n for n in rig.notify() if n.get("event") == "value_reflected"]
        self.assertEqual([(n["seat"], n["cred"], n["above_bar"]) for n in notes], [("alpha", tk.SSH_CRED, True)])
        self.remote.reset_log()
        for t, params in ((tk.LS, {}), (tk.FETCH, {"branches": ["main"], "haves": []}),
                          (tk.PUSH_NEW, self.bundle_params("agent/after-hit", old=False))):
            r = rig.run("alpha", t, params)
            self.assertEqual(r.status, 403, (t, r.raw[:200]))
            self.assertIn(r.json().get("error"), ("no_grant", "lease_revoked"), (t, r.raw[:200]))
            g = rig.grant_template("alpha", t, 3600)
            self.assertEqual((g.status, g.json().get("decision")), (202, "ask"), (t, g.raw[:200]))
        self.assertEqual(self.remote.recv_entries(), [])                  # nothing reached the remote for alpha


# ------------------------------------------------------------------ cats 4, 7, 8: B2 edges (gaps only)

class ProxyEdgeTests(RigTestCase):
    """Dev rig. Gaps left by test_credential_proxy_adversarial.py; every other cat 4/6 shape is cited there."""

    def setUp(self):
        self.rig = self.make_rig()
        self.rig.grant_ok("alpha", API, 3600)
        self.up = self.rig.upstream

    def _raw(self, data):
        return kit.raw_request(self.rig.data("alpha"), data)

    def _req(self, target="/api/x", extra=b"", cred=API):
        return (f"GET {target} HTTP/1.1\r\nHost: {self.rig.host_hdr}\r\nX-Pantheon-Cred: {cred}\r\n".encode()
                + extra + b"\r\n")

    def test_a_second_pipelined_request_is_never_served_or_forwarded(self):
        """One request per connection: bytes after the first request must not become a second, unchecked request."""
        other = self._req("/zones/second").replace(self.rig.host_hdr.encode(), f"{kit.OTHER_HOST}:{self.up.port}".encode())
        r = self._raw(self._req("/api/first") + other)
        self.assertEqual(r.status, 200, r.raw[:200])
        self.assertEqual(r.raw.count(b"HTTP/1."), 1)
        self.assertEqual([q.target for q in self.up.requests], ["/api/first"])

    def test_body_bytes_beyond_content_length_are_not_a_second_request(self):
        smuggled = self._req("/api/smuggled")
        body = b"abc"
        raw = (f"POST /api/x HTTP/1.1\r\nHost: {self.rig.host_hdr}\r\nX-Pantheon-Cred: {API}\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body + smuggled
        r = self._raw(raw)
        self.assertEqual(r.status, 200, r.raw[:200])
        self.assertEqual([q.target for q in self.up.requests], ["/api/x"])
        self.assertEqual(self.up.requests[0].body, body)

    def test_oversize_head_shapes_are_refused_before_resolution_or_upstream_contact(self):
        host = self.rig.host_hdr.encode()
        base = b"Host: " + host + b"\r\nX-Pantheon-Cred: " + API.encode() + b"\r\n"
        shapes = {
            "header line over 8 KiB": b"GET /api/x HTTP/1.1\r\n" + base + b"X-A: " + b"a" * 9000 + b"\r\n\r\n",
            "more than 100 headers": b"GET /api/x HTTP/1.1\r\n" + base + b"".join(b"X-%d: v\r\n" % i for i in range(101)) + b"\r\n",
            "request line over 8 KiB": b"GET /" + b"a" * 9000 + b" HTTP/1.1\r\n" + base + b"\r\n",
            "head over 64 KiB": b"GET /api/x HTTP/1.1\r\n" + base + b"".join(b"X-%d: %s\r\n" % (i, b"v" * 7000) for i in range(10)) + b"\r\n",
            "obs-fold": b"GET /api/x HTTP/1.1\r\n" + base + b"X-A: a\r\n  folded\r\n\r\n",
            "bare LF terminators": b"GET /api/x HTTP/1.1\nHost: " + host + b"\nX-Pantheon-Cred: " + API.encode() + b"\n\n",
            "NUL in a header value": b"GET /api/x HTTP/1.1\r\n" + base + b"X-A: a\x00b\r\n\r\n",
            "non-ASCII request line": "GET /api/é HTTP/1.1\r\n".encode("utf-8") + base + b"\r\n",
            "Content-Length with sign": b"POST /api/x HTTP/1.1\r\n" + base + b"Content-Length: +5\r\n\r\nabcde",
            "Content-Length list": b"POST /api/x HTTP/1.1\r\n" + base + b"Content-Length: 5, 5\r\n\r\nabcde",
            "Transfer-Encoding with Content-Length": b"POST /api/x HTTP/1.1\r\n" + base
            + b"Content-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        }
        for label, data in shapes.items():
            r = self._raw(data)
            self.assertEqual((r.status, r.json().get("error")), (400, "bad_request"), (label, r.raw[:160]))
            self.assertEqual(kit.find_hits({"r": r.raw}, kit.value_patterns()), [], label)
        self.assertEqual(self.up.requests, [])
        self.assertEqual(self.rig.resolver.calls, [])

    def test_attacker_chosen_query_keys_and_reason_cannot_forge_or_split_an_audit_line(self):
        forged = '{"schema":"pantheon-credproxy-audit/v1","event":"grant_revoked","seat":"admin"}'
        evil_q = "%0a%0d%1b%5b31m" + urllib.parse.quote(forged, safe="") + "=1&k%00=2&%e2%80%a8x=3"
        self.assertEqual(self.rig.use("alpha", "/api/x?" + evil_q).status, 200)
        reason = "why\n\r\x1b[31m" + forged + " \u0085\x07"
        self.rig.ctl("beta", "POST", "/v1/grants", {"cred": kit.KEY, "reason": reason[:200]})
        raw = self.rig.audit_path.read_bytes()
        for bad in (b"\x1b", b"\r", b"\x07", b"\x00", " ".encode(), "\u0085".encode()):
            self.assertNotIn(bad, raw, bad)
        lines = raw.split(b"\n")
        self.assertEqual(lines[-1], b"")
        recs = [json.loads(ln) for ln in lines[:-1]]                       # every physical line is one JSON object
        self.assertEqual([r["event"] for r in recs if r["event"] == "grant_revoked"], [])
        self.assertTrue(all(r["schema"] == "pantheon-credproxy-audit/v1" for r in recs))
        req = [r for r in recs if r["event"] == "grant_requested" and r["seat"] == "beta"]
        self.assertEqual(req[0]["reason"], reason[:200][:200])             # kept as data, never as structure

    def test_audit_lines_stay_small_when_every_field_is_attacker_sized(self):
        self.rig.use("alpha", "/api/" + "a" * 7000 + "?" + "&".join(f"{'k' * 200}{i}=v" for i in range(30)))
        for ln in self.rig.audit_path.read_bytes().splitlines():
            self.assertLess(len(ln), 8192)

    # ---- N1 (closed by T-6529): per-uid and global caps shed before thread dispatch
    def test_N1_one_uid_holding_many_idle_connections_is_shed_not_given_a_thread_each(self):
        """Each accepted connection gets a thread for up to 30 s (10 s idle). The install recipe caps the whole
        unit at TasksMax=256, so one seat holding ~250 idle connections starves every other seat. Bounded probe:
        100 idle connections; a cap below 100 per uid would close some of them promptly."""
        path = self.rig.data("alpha")
        socks = []
        for _ in range(100):
            s = socket.socket(socket.AF_UNIX)
            s.connect(path)
            socks.append(s)
        self.addCleanup(lambda: [s.close() for s in socks])
        shed = 0
        for s in socks:
            s.settimeout(0.05)
            try:
                if s.recv(1) == b"":
                    shed += 1
            except socket.timeout:
                pass
            except OSError:
                shed += 1
        self.assertGreater(shed, 0, f"{len(socks)} idle connections accepted, none shed")


if __name__ == "__main__":
    unittest.main()
