"""Tests for the `config-restart <subsystem>` verb of echo_deploy_agent (T-7134).

mosquitto clients are faked behind injected run (pub) / popen (sub); no broker, network or processes.
"""
from __future__ import annotations

import fcntl
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest

from tools.echo_deploy import echo_deploy_agent as agent

SECRET = "c0nf1g-pw-7q1"
USER = "svc-config-operator"


class Rig:
    """Fake mosquitto_pub (run) and mosquitto_sub (popen). `replies` build the sub's stdout lines;
    each entry is a dict (or str), with request_id filled in from the published request when
    the dict lacks one and `fill` is true."""

    def __init__(self, replies="ok", sub_raises=None):
        self.replies, self.sub_raises = replies, sub_raises
        self.events, self.argvs, self.opts_seen = [], [], []
        self.rid = self.request = None

    def _snap(self, env):
        d = (env or {}).get("XDG_CONFIG_HOME")
        if d and os.path.isdir(d):
            snap = {"dir": d, "dir_mode": stat.S_IMODE(os.stat(d).st_mode), "files": {}}
            for n in os.listdir(d):
                p = os.path.join(d, n)
                snap["files"][n] = (stat.S_IMODE(os.stat(p).st_mode), open(p).read())
            self.opts_seen.append(snap)

    def run(self, cmd, timeout=30.0, env=None):
        self.events.append("pub")
        self.argvs.append(cmd)
        self.request = json.loads(cmd[cmd.index("-m") + 1])
        self.rid = self.request["request_id"]
        self._snap(env)
        return 0, ""

    def popen(self, cmd, **kw):
        self.events.append("sub")
        self.argvs.append(cmd)
        self._snap(kw.get("env"))
        rig = self

        class Sub:
            def communicate(self, timeout=None):
                if rig.sub_raises:
                    raise rig.sub_raises
                lines = []
                for r in rig.replies_for(rig.rid):
                    lines.append(r if isinstance(r, str) else json.dumps(r))
                return "\n".join(lines) + "\n", ""

            def kill(self):
                pass

        return Sub()

    def replies_for(self, rid):
        if self.replies == "ok":
            return [{"request_id": rid, "ok": True, "data": {"ok": True, "subsystem": "speechmatics-stt"}}]
        if self.replies == "notok":
            return [{"request_id": rid, "ok": False, "error": "denied"}]
        if self.replies == "other":
            return [{"request_id": "someone-else", "ok": True}]
        if self.replies == "garbage":
            return ["not json", "[1,2]", ""]
        return self.replies


class ConfigRestartBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.pwfile = os.path.join(self.tmp, "pw")
        with open(self.pwfile, "w") as fh:
            fh.write(SECRET + "\n")

    def cfg(self, **over):
        c = {"CONFIG_USER": USER, "CONFIG_PASSWORD_FILE": self.pwfile}
        c.update(over)
        return {k: v for k, v in c.items() if v is not None}

    def go(self, rig, cfg=None, sub="speechmatics-stt"):
        a = agent.Agent(root=os.path.join(self.tmp, "root"), run=rig.run, popen=rig.popen,
                        sleep=lambda s: None, probe_cfg=self.cfg() if cfg is None else cfg)
        try:
            return a.config_restart(sub)
        except agent.AgentError as exc:  # main() renders refusals as {"ok": false, "error": ...}
            return {"ok": False, "error": str(exc)}


class ParseTest(unittest.TestCase):
    def test_accepts_allowlisted(self):
        self.assertEqual(agent.parse_command("config-restart speechmatics-stt"),
                         ("config-restart", ["speechmatics-stt"]))

    def test_allowlist_is_exactly_one_entry(self):
        self.assertEqual(agent.CONFIG_RESTART_ALLOWLIST, frozenset({"speechmatics-stt"}))

    def test_refuses_bad_shapes(self):
        for raw in ("config-restart", "config-restart speechmatics-stt extra", "config-restart other-stt",
                    "config-restart speechmatics-stt;id", "config-restart '$(id)'", "config-restart 'a|b'",
                    "config-restart `id`", "config-restart speechmatics-stt&&id", "config-restart ''",
                    "config-restart '{\"op\":\"x\"}'", "config-restart ../x", "config-restart SPEECHMATICS-STT"):
            with self.assertRaises(agent.AgentError, msg=raw):
                agent.parse_command(raw)

    def test_other_verbs_unchanged(self):
        self.assertEqual(agent.parse_command("status"), ("status", []))
        with self.assertRaises(agent.AgentError):
            agent.parse_command("install speechmatics-stt")


class RefusalTest(ConfigRestartBase):
    def assertRefused(self, res, rig, frag):
        self.assertFalse(res["ok"])
        self.assertIn(frag, res["error"])
        self.assertEqual((rig.events, rig.argvs), ([], []))  # nothing spawned

    def test_non_allowlisted_subsystem_publishes_nothing(self):
        rig = Rig()
        self.assertRefused(self.go(rig, sub="other-stt"), rig, "subsystem-not-allowed")

    def test_unset_credentials_refuse_never_anonymous(self):
        rig = Rig()
        self.assertRefused(self.go(rig, cfg={}), rig, "credentials")

    def test_half_set_credentials_refuse(self):
        for c in ({"CONFIG_USER": USER}, {"CONFIG_PASSWORD_FILE": self.pwfile}):
            rig = Rig()
            self.assertRefused(self.go(rig, cfg=c), rig, "credentials")

    def test_probe_credentials_do_not_satisfy_config(self):
        rig = Rig()
        c = {"PROBE_USER": "svc-status-reader", "PROBE_PASSWORD_FILE": self.pwfile}
        self.assertRefused(self.go(rig, cfg=c), rig, "credentials")

    def test_unreadable_empty_and_whitespace_password_refuse(self):
        for body in (None, "", "\n", "has space\n"):
            if body is None:
                c = self.cfg(CONFIG_PASSWORD_FILE=os.path.join(self.tmp, "nope"))
            else:
                with open(self.pwfile, "w") as fh:
                    fh.write(body)
                c = self.cfg()
            rig = Rig()
            self.assertRefused(self.go(rig, cfg=c), rig, "config ")

    def test_whitespace_user_refuses(self):
        rig = Rig()
        self.assertRefused(self.go(rig, cfg=self.cfg(CONFIG_USER="a b")), rig, "credential")


class HappyPathTest(ConfigRestartBase):
    def test_happy_path_parses_matching_reply(self):
        rig = Rig()
        res = self.go(rig)
        self.assertTrue(res["ok"])
        self.assertEqual((res["op"], res["subsystem"]), ("config-restart", "speechmatics-stt"))
        self.assertEqual(res["request_id"], rig.rid)
        self.assertEqual(res["reply"], {"request_id": rig.rid, "ok": True,
                                        "data": {"ok": True, "subsystem": "speechmatics-stt"}})

    def test_request_is_built_server_side_and_sub_precedes_pub(self):
        rig = Rig()
        self.go(rig)
        self.assertEqual(rig.events, ["sub", "pub"])
        self.assertRegex(rig.rid, r"^agent-\d+-\d+$")
        self.assertEqual(rig.request, {"request_id": rig.rid, "op": "apply_restart", "resource": "setting",
                                       "payload": {"subsystem": "speechmatics-stt"}})
        sub, pub = rig.argvs
        self.assertEqual(sub[0], "mosquitto_sub")
        self.assertEqual(sub[sub.index("-t") + 1], "echo/config/reply")
        self.assertEqual(pub[0], "mosquitto_pub")
        self.assertEqual(pub[pub.index("-t") + 1], "echo/config/request")
        self.assertEqual(pub[pub.index("-q") + 1], "1")
        self.assertEqual(sub[sub.index("-h") + 1], "127.0.0.1")

    def test_no_credentials_in_argv_only_in_0600_options_file(self):
        rig = Rig()
        self.go(rig)
        for argv in rig.argvs:
            self.assertFalse(any(SECRET in p or USER in p for p in argv), argv)
            self.assertNotIn("-P", argv)
            self.assertNotIn("-u", argv)
        self.assertEqual(len(rig.opts_seen), 2)
        for snap in rig.opts_seen:
            self.assertEqual(snap["dir_mode"], 0o700)
            self.assertEqual(set(snap["files"]), {"mosquitto_pub", "mosquitto_sub"})
            for mode, body in snap["files"].values():
                self.assertEqual((mode, body), (0o600, f"-u {USER}\n-P {SECRET}\n"))

    def test_options_dir_removed_success_and_failure(self):
        for rig in (Rig(), Rig(sub_raises=subprocess.TimeoutExpired("x", 1))):
            self.go(rig)
            self.assertFalse(os.path.exists(rig.opts_seen[0]["dir"]))


class ReplyHandlingTest(ConfigRestartBase):
    def test_other_request_id_ignored_gives_timeout(self):
        res = self.go(Rig("other"))
        self.assertFalse(res["ok"])
        self.assertIn("timeout", res["error"])
        self.assertNotIn("reply", res)
        self.assertEqual(res["op"], "config-restart")

    def test_ok_false_propagated_with_reply(self):
        rig = Rig("notok")
        res = self.go(rig)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reply"]["error"], "denied")
        self.assertEqual(res["request_id"], rig.rid)

    def test_matching_reply_found_among_noise(self):
        def many(rid):
            return [{"request_id": "x", "ok": False}, "junk", {"request_id": rid, "ok": True}]
        rig = Rig()
        rig.replies_for = many
        self.assertTrue(self.go(rig)["ok"])

    def test_unparseable_output_is_not_ok(self):
        res = self.go(Rig("garbage"))
        self.assertFalse(res["ok"])
        self.assertIn("error", res)

    def test_ok_must_be_literal_true(self):
        rig = Rig()
        rig.replies_for = lambda rid: [{"request_id": rid, "ok": "yes"}]
        self.assertFalse(self.go(rig)["ok"])

    def test_sub_timeout_exception_is_not_ok(self):
        res = self.go(Rig(sub_raises=subprocess.TimeoutExpired("x", 1)))
        self.assertFalse(res["ok"])
        self.assertIn("error", res)


class MainTest(ConfigRestartBase):
    def conf(self, extra=""):
        path = os.path.join(self.tmp, "deploy.env")
        with open(path, "w") as fh:
            fh.write(f"ROOT={self.tmp}/root\nCONFIG_USER={USER}\nCONFIG_PASSWORD_FILE={self.pwfile}\n{extra}")
        os.chmod(path, 0o600)
        return path

    def run_main(self, cmd, rig):
        out = io.StringIO()
        rc = agent.main(env={"SSH_ORIGINAL_COMMAND": cmd}, stdin=io.BytesIO(), stdout=out,
                        config_path=self.conf(), config_owner_uid=os.getuid(), run=rig.run,
                        popen=rig.popen, sleep=lambda s: None)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        return rc, json.loads(lines[0])

    def test_main_one_json_line_exit_0(self):
        rig = Rig()
        rc, res = self.run_main("config-restart speechmatics-stt", rig)
        self.assertEqual((rc, res["ok"], res["op"]), (0, True, "config-restart"))

    def test_main_refused_exits_1_without_spawning(self):
        rig = Rig()
        rc, res = self.run_main("config-restart nope", rig)
        self.assertEqual((rc, res["ok"], rig.events), (1, False, []))

    def test_main_not_ok_reply_exits_1(self):
        rc, res = self.run_main("config-restart speechmatics-stt", Rig("notok"))
        self.assertEqual((rc, res["ok"]), (1, False))

    def test_serialised_with_deploy_lock(self):
        os.makedirs(os.path.join(self.tmp, "root"))
        rig = Rig()
        with open(os.path.join(self.tmp, "root", ".lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            rc, res = self.run_main("config-restart speechmatics-stt", rig)
        self.assertEqual((rc, res), (1, {"ok": False, "error": "busy"}))
        self.assertEqual(rig.events, [])

    def test_config_file_accepts_new_keys(self):
        cfg = agent.load_config(self.conf(), os.getuid())
        self.assertEqual((cfg["CONFIG_USER"], cfg["CONFIG_PASSWORD_FILE"]), (USER, self.pwfile))


if __name__ == "__main__":
    unittest.main()
