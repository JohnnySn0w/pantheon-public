"""Tests for the default status probe in echo_deploy_agent (status topic pair, credentials, cleanup).

mosquitto clients are faked behind injected run/popen; no broker, network or real processes.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest

from tools.echo_deploy import echo_deploy_agent as agent

SECRET = "s3cr3t-pw-9f2"


class Rig:
    """Records argv/env of the fake mosquitto_pub (run) and mosquitto_sub (popen)."""

    def __init__(self, test, reply_ok=True, sub_raises=None):
        self.test, self.reply_ok, self.sub_raises = test, reply_ok, sub_raises
        self.argvs, self.envs, self.opts_seen, self.rid = [], [], [], None
        self.popen_calls = 0

    def _snap_opts(self, env):
        d = (env or {}).get("XDG_CONFIG_HOME")
        if d and os.path.isdir(d) and "echo-probe-" in d:
            snap = {"dir": d, "dir_mode": stat.S_IMODE(os.stat(d).st_mode), "files": {}}
            for n in os.listdir(d):
                p = os.path.join(d, n)
                snap["files"][n] = (stat.S_IMODE(os.stat(p).st_mode), open(p).read())
            self.opts_seen.append(snap)

    def run(self, cmd, timeout=30.0, env=None):
        self.argvs.append(cmd)
        self.envs.append(env)
        self.rid = json.loads(cmd[cmd.index("-m") + 1])["request_id"]
        self._snap_opts(env)
        return 0, ""

    def popen(self, cmd, **kw):
        self.popen_calls += 1
        self.argvs.append(cmd)
        self.envs.append(kw.get("env"))
        self._snap_opts(kw.get("env"))
        rig = self

        class Sub:
            def communicate(self, timeout=None):
                if rig.sub_raises:
                    raise rig.sub_raises
                return json.dumps({"request_id": rig.rid, "ok": rig.reply_ok}) + "\n", ""

            def kill(self):
                pass

        return Sub()

    def probe(self, cfg):
        return agent.default_probe(self.run, lambda s: None, popen=self.popen, cfg=cfg)


class ProbeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.pwfile = os.path.join(self.tmp, "pw")
        with open(self.pwfile, "w") as fh:
            fh.write(SECRET + "\n")

    def creds(self, **over):
        env = {"PROBE_USER": "svc-status-reader", "PROBE_PASSWORD_FILE": self.pwfile}
        env.update(over)
        return env

    def test_default_argv_uses_status_topic_pair(self):
        rig = Rig(self)
        ok, _ = rig.probe({})
        self.assertTrue(ok)
        sub = next(a for a in rig.argvs if a[0] == "mosquitto_sub")
        pub = next(a for a in rig.argvs if a[0] == "mosquitto_pub")
        self.assertEqual(sub[sub.index("-t") + 1], "echo/config/status/reply")
        self.assertEqual(pub[pub.index("-t") + 1], "echo/config/status/request")
        self.assertEqual(json.loads(pub[pub.index("-m") + 1])["op"], "get")
        self.assertEqual(json.loads(pub[pub.index("-m") + 1])["resource"], "status")

    def test_anonymous_when_no_credentials_configured(self):
        rig = Rig(self)
        rig.probe({})
        self.assertFalse(any("-u" in a or "-P" in a for a in rig.argvs))
        self.assertEqual(rig.opts_seen, [])

    def test_password_never_in_any_argv_and_lives_in_0600_options(self):
        rig = Rig(self)
        ok, _ = rig.probe(self.creds())
        self.assertTrue(ok)
        for argv in rig.argvs:
            self.assertFalse(any(SECRET in part for part in argv), argv)
            self.assertNotIn("-P", argv)
        self.assertEqual(len(rig.opts_seen), 2)  # both clients ran with XDG_CONFIG_HOME set
        for snap in rig.opts_seen:
            self.assertEqual(snap["dir_mode"], 0o700)
            self.assertEqual(set(snap["files"]), {"mosquitto_pub", "mosquitto_sub"})
            for mode, body in snap["files"].values():
                self.assertEqual(mode, 0o600)
                self.assertEqual(body, f"-u svc-status-reader\n-P {SECRET}\n")

    def test_options_dir_removed_on_success(self):
        rig = Rig(self)
        rig.probe(self.creds())
        self.assertFalse(os.path.exists(rig.opts_seen[0]["dir"]))

    def test_options_dir_removed_on_failure(self):
        rig = Rig(self, sub_raises=subprocess.TimeoutExpired("x", 1))
        ok, why = rig.probe(self.creds())
        self.assertFalse(ok)
        self.assertIn("probe error", why)
        self.assertFalse(os.path.exists(rig.opts_seen[0]["dir"]))

    def test_missing_password_file_fails_without_anonymous_fallback(self):
        rig = Rig(self)
        ok, why = rig.probe(self.creds(PROBE_PASSWORD_FILE=os.path.join(self.tmp, "nope")))
        self.assertFalse(ok)
        self.assertIn("unreadable", why)
        self.assertEqual((rig.popen_calls, rig.argvs), (0, []))

    def test_half_configured_fails(self):
        for env in ({"PROBE_USER": "u"}, {"PROBE_PASSWORD_FILE": self.pwfile}):
            rig = Rig(self)
            ok, why = rig.probe(env)
            self.assertFalse(ok)
            self.assertEqual(rig.popen_calls, 0)

    def test_whitespace_password_fails(self):
        with open(self.pwfile, "w") as fh:
            fh.write("has space\n")
        rig = Rig(self)
        self.assertFalse(rig.probe(self.creds())[0])
        self.assertEqual(rig.popen_calls, 0)

    def test_reply_not_ok_fails(self):
        self.assertFalse(Rig(self, reply_ok=False).probe({})[0])

    def test_override_command(self):
        rig = Rig(self)
        ok, _ = agent.default_probe(lambda c, t=0, e=None: (0, "fine"), lambda s: None, popen=rig.popen,
                                    cfg={"PROBE_CMD": "true"})
        self.assertTrue(ok)
        self.assertEqual(rig.popen_calls, 0)


if __name__ == "__main__":
    unittest.main()
