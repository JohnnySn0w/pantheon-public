"""Security-hardening tests for echo_deploy_agent (Fable review of 7be9080a32).

Covers: sparse members, cumulative size cap, free-disk floor before receipt, member/path limits,
sha fullmatch, state.json validation, first-activate failure, and root-owned file config.
"""
from __future__ import annotations

import io
import json
import os
import tarfile
import unittest
from unittest import mock

from tools.echo_deploy import build_bundle
from tools.echo_deploy import echo_deploy_agent as agent
from tools.test_echo_deploy import GIB, VFS, AgentCase, make_tar, sha
from tools.test_echo_deploy_activate import FlowCase


def old_gnu_sparse(name="big", realsize=64 * 2**20, stored=512) -> bytes:
    """Old-GNU sparse member (type 'S'); tarfile expands the 64 MiB hole on extractfile."""
    ti = tarfile.TarInfo(name)
    ti.size, ti.mode = stored, 0o644
    hdr = bytearray(ti.tobuf(tarfile.GNU_FORMAT))
    hdr[156:157] = b"S"
    hdr[386:398] = b"%011o\0" % 0
    hdr[398:410] = b"%011o\0" % stored
    hdr[482] = 0
    hdr[483:495] = b"%011o\0" % realsize
    hdr[148:156] = b"        "
    hdr[148:156] = b"%06o\0 " % sum(hdr)
    return bytes(hdr) + b"x" * stored + b"\0" * 1024


def pax_sparse(name="big", realsize=64 * 2**20) -> bytes:
    """PAX GNU.sparse 1.0 member: typeflag is a regular file but tarfile sets .sparse."""
    data = b"1\n0\n1\n" + b"512\n" + b"\0" * (512 - 8) + b"y" * 512
    ti = tarfile.TarInfo("GNUSparseFile.0/" + name)
    ti.size = len(data)
    ti.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0",
                      "GNU.sparse.realsize": str(realsize), "GNU.sparse.name": name}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class SparseAndSizeTest(AgentCase):
    def test_old_gnu_sparse_refused_and_nothing_written(self):
        self.refused(old_gnu_sparse(), "sparse-member", max_bytes=10 * 2**20)

    def test_pax_sparse_refused(self):
        self.refused(pax_sparse(), "sparse-member", max_bytes=10 * 2**20)

    def test_non_regular_types_refused(self):
        for typ, reason in ((b"V", "unsupported-member"), (tarfile.CONTTYPE, "unsupported-member"),
                            (b"x", "bad-tar")):
            ti = tarfile.TarInfo("odd")
            ti.type = typ
            with self.subTest(typ=typ):
                data = make_tar(members=[(ti, None)])
                with self.assertRaises(agent.AgentError) as cm:
                    self.agent().install(sha(data), io.BytesIO(data))
                self.assertIn(reason, str(cm.exception))

    def test_cumulative_extracted_bytes_capped(self):
        data = make_tar(files={"a": b"x" * 600, "b": b"y" * 600})
        path = os.path.join(self.tmp, "t.tar")
        with open(path, "wb") as fh:
            fh.write(data)
        os.makedirs(os.path.join(self.tmp, "dest"))
        ag = self.agent(max_bytes=1000)  # each file fits; together they do not
        with self.assertRaises(agent.AgentError) as cm:
            ag._extract(path, os.path.join(self.tmp, "dest"))
        self.assertIn("oversize-extracted", str(cm.exception))


class _NoRead:
    def read(self, n=-1):
        raise AssertionError("stream must not be read when the free-disk floor already fails")


class FreeDiskTest(AgentCase):
    def test_low_disk_checked_before_receiving_stream(self):
        with self.assertRaises(agent.AgentError) as cm:
            self.agent(statvfs=lambda p: VFS(1 * GIB, 1)).install("a" * 64, _NoRead())
        self.assertEqual(str(cm.exception), "low-disk")
        self.assertEqual([n for n in os.listdir(self.root) if n == ".incoming"], [])

    def test_low_disk_checked_after_temp_file_written(self):
        data = make_tar()
        inc = os.path.join(self.root, ".incoming", sha(data) + ".tar")
        seen = []

        def vfs(path):
            exists = os.path.exists(inc)
            seen.append(exists)
            return VFS(1 * GIB if exists else 10 * GIB, 1)  # ok before, low once the temp file exists

        with self.assertRaises(agent.AgentError) as cm:
            self.agent(statvfs=vfs).install(sha(data), io.BytesIO(data))
        self.assertEqual(str(cm.exception), "low-disk")
        self.assertEqual(seen, [False, True])


class LimitsTest(AgentCase):
    def test_member_count_capped(self):
        files = {f"f{i}": b"x" for i in range(6)}
        self.refused(make_tar(files=files), "too-many-members", max_members=5)

    def test_path_length_capped(self):
        self.refused(make_tar(files={"d/" + "a" * 600: b"x"}, fmt=tarfile.GNU_FORMAT), "path-too-long-or-deep")

    def test_depth_capped(self):
        self.refused(make_tar(files={"/".join(["d"] * 17) + "/f": b"x"}), "path-too-long-or-deep")

    def test_limits_allow_boundary(self):
        data = make_tar(files={"/".join(["d"] * 15) + "/f": b"x"})  # depth 16
        self.assertTrue(self.install(data, max_members=3)["ok"])

    def test_members_not_retained(self):
        data = make_tar(files={f"f{i}": b"x" for i in range(5)})
        path = os.path.join(self.tmp, "t.tar")
        with open(path, "wb") as fh:
            fh.write(data)
        os.makedirs(os.path.join(self.tmp, "dest"))
        opened = []
        real_open = tarfile.open

        def spy(*a, **k):
            opened.append(real_open(*a, **k))
            return opened[-1]

        with mock.patch("tarfile.open", spy):
            self.agent()._extract(path, os.path.join(self.tmp, "dest"))
        self.assertLessEqual(len(opened[0].members), 1)  # not the whole archive


class ShaMatchTest(AgentCase):
    def test_trailing_newline_sha_refused(self):
        for cmd in ("install \"" + "a" * 64 + "\n\"", "activate '" + "a" * 64 + "\n'"):
            with self.subTest(cmd=cmd):
                with self.assertRaises(agent.AgentError):
                    agent.parse_command(cmd)

    def test_valid_sha_accepted(self):
        self.assertEqual(agent.parse_command("activate " + "a" * 64), ("activate", ["a" * 64]))


class StateValidationTest(FlowCase):
    def write_state(self, obj):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, "state.json"), "w") as fh:
            json.dump(obj, fh)

    def test_non_sha_state_values_treated_as_none(self):
        for bad in ("/etc", "../x", "a" * 63, "A" * 64, "a" * 64 + "\n", 5, ["x"], None):
            with self.subTest(bad=bad):
                self.write_state({"current": bad, "previous": bad})
                self.assertEqual(self.mk()._state(), {"current": None, "previous": None})

    def test_non_dict_state_is_empty(self):
        for obj in ([], "str", 3, None):
            with self.subTest(obj=obj):
                self.write_state(obj)
                self.assertEqual(self.mk()._state(), {"current": None, "previous": None})

    def test_poisoned_previous_cannot_redirect_current_outside_releases(self):
        a = self.live("a")
        self.write_state({"current": a, "previous": "/etc"})
        before = os.readlink(os.path.join(self.root, "current"))
        with self.assertRaises(agent.AgentError) as cm:
            self.mk().rollback()
        self.assertEqual(str(cm.exception), "no-previous-release")
        self.assertEqual(os.readlink(os.path.join(self.root, "current")), before)
        self.assertEqual(self.sys.restarts, [])  # no restart on first activation or refusal


class FirstActivateFailureTest(FlowCase):
    def test_failed_first_activate_deactivates_and_never_becomes_previous(self):
        bad = self.release("bad")
        self.sys.bad[bad] = "ERROR boom\n"
        res = self.mk().activate(bad)
        self.assertFalse(res["ok"])
        self.assertFalse(res["rolled_back"])
        self.assertIsNone(res["current"])
        self.assertTrue(res["unit_disabled"])
        self.assertIn("no previous release", res["message"])
        self.assertEqual(self.sys.disables, [bad])
        self.assertFalse(os.path.lexists(os.path.join(self.root, "current")))
        self.assertEqual(self.mk()._state(), {"current": None, "previous": None})
        good = self.release("good")
        res = self.mk().activate(good)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["previous"])
        self.assertNotIn(bad, (res["current"], res["previous"]))

    def test_failed_rollback_says_it_did_not_revert(self):
        a, b = self.live("a"), self.live("b")
        self.sys.bad[a] = "ERROR still bad\n"
        res = self.mk().rollback()
        self.assertFalse(res["ok"])
        self.assertIs(res["reverted"], False)
        self.assertIn("nothing further was reverted", res["message"])
        self.assertEqual(res["current"], a)
        self.assertNotEqual(res["current"], b)


class JournalFailOpenTest(FlowCase):
    """journalctl exit code must not be ignored (Recovery D15: unreadable journal made the ERROR gate pass)."""

    def test_unreadable_journal_fails_verify_and_reverts(self):
        a, b = self.live("a"), self.release("b")
        self.sys.bad_rc[b] = 1
        res = self.mk().activate(b)
        self.assertFalse(res["ok"])
        self.assertTrue(res["reason"].startswith("journal-unreadable: No journal files were opened"))
        self.assertTrue(res["rolled_back"])
        self.assertTrue(res["rollback_verified"])
        self.assertEqual(self.sys.current(), a)

    def test_unreadable_journal_fails_first_activate_too(self):
        a = self.release("a")
        self.sys.journal_rc = 1
        res = self.mk().activate(a)
        self.assertFalse(res["ok"])
        self.assertIn("journal-unreadable", res["reason"])
        self.assertFalse(res["rolled_back"])

    def test_status_reports_unreadable_journal(self):
        self.live("a")
        self.sys.journal_rc = 1
        res = self.mk().status()
        self.assertTrue(res["journal"].startswith("unreadable: No journal files were opened"))
        self.assertEqual(res["warn_error_lines"], [])

    def test_status_reports_readable_journal(self):
        self.live("a")
        self.sys.journal = "WARN w1\n"
        res = self.mk().status()
        self.assertEqual((res["journal"], res["warn_error_lines"]), ("ok", ["WARN w1"]))


class RunnerEnvTest(unittest.TestCase):
    def capture(self, caller_env, uid=1234):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.dict(os.environ, caller_env, clear=False), \
                mock.patch("subprocess.run", fake_run), mock.patch("os.getuid", return_value=uid):
            agent.default_run(["systemctl", "--user", "is-active", "echo.service"])
        return seen["env"]

    def test_user_bus_env_derived_from_uid_not_caller(self):
        env = self.capture({"XDG_RUNTIME_DIR": "/evil", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/evil/bus"})
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1234")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1234/bus")

    def test_user_bus_env_set_when_caller_has_none(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
            env = self.capture({})
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1234")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1234/bus")

    def test_explicit_env_param_still_gets_user_bus(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("subprocess.run", fake_run), mock.patch("os.getuid", return_value=77):
            agent.default_run(["mosquitto_pub"], 5.0, {"XDG_CONFIG_HOME": "/t", "XDG_RUNTIME_DIR": "/evil"})
        self.assertEqual(seen["env"]["XDG_CONFIG_HOME"], "/t")
        self.assertEqual(seen["env"]["XDG_RUNTIME_DIR"], "/run/user/77")


class ConfigFileTest(AgentCase):
    def cfg(self, text, mode=0o600):
        path = os.path.join(self.tmp, "deploy.env")
        with open(path, "w") as fh:
            fh.write(text)
        os.chmod(path, mode)
        return path

    def run_main(self, text, cmd="status", env_extra=None, mode=0o600, **kw):
        env = {"SSH_ORIGINAL_COMMAND": cmd, **(env_extra or {})}
        out = io.StringIO()
        rc = agent.main(env=env, stdin=io.BytesIO(), stdout=out, config_path=self.cfg(text, mode),
                        config_owner_uid=os.getuid(), run=lambda c, t=30.0, e=None: (0, "active\n"), **kw)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        return rc, json.loads(lines[0])

    def test_config_file_supplies_root(self):
        rc, res = self.run_main(f"# comment\nROOT={self.root}\nMAX_BYTES=5\n")
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertTrue(os.path.isdir(self.root))

    def test_environment_is_ignored(self):
        evil = os.path.join(self.tmp, "evil-root")
        env_extra = {"ECHO_DEPLOY_ROOT": evil, "ECHO_DEPLOY_MAX_BYTES": "1", "ECHO_DEPLOY_MIN_FREE": "1",
                     "ECHO_DEPLOY_PROBE_CMD": "id", "ECHO_DEPLOY_PROBE_USER": "u", "ROOT": evil}
        rc, res = self.run_main(f"ROOT={self.root}\n", env_extra=env_extra)
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(evil))
        self.assertTrue(os.path.isdir(self.root))

    def test_probe_ignores_environment(self):
        calls = []

        class Sub:
            def communicate(self, timeout=None):
                return "", ""

        with mock.patch.dict(os.environ, {"ECHO_DEPLOY_PROBE_CMD": "false", "PROBE_CMD": "false"}):
            agent.default_probe(lambda c, t=0, e=None: calls.append(c) or (0, ""), lambda s: None,
                                popen=lambda *a, **k: Sub(), cfg={})
        self.assertEqual([c[0] for c in calls], ["mosquitto_pub"])  # the env override was not used

    def test_parse_errors_give_json_error_not_traceback(self):
        for text in ("MAX_BYTES=abc\n", "MAX_BYTES=0\n", "BOGUS=1\n", "no equals sign\n", "ROOT=relative/p\n",
                     "MAX_MEMBERS=-3\n"):
            with self.subTest(text=text):
                rc, res = self.run_main(text)
                self.assertEqual(rc, 1)
                self.assertIn("config-invalid", res["error"])

    def test_untrusted_config_refused(self):
        rc, res = self.run_main(f"ROOT={self.root}\n", mode=0o666)
        self.assertEqual(rc, 1)
        self.assertIn("config-untrusted", res["error"])
        out = io.StringIO()
        rc = agent.main(env={"SSH_ORIGINAL_COMMAND": "status"}, stdin=io.BytesIO(), stdout=out,
                        config_path=self.cfg("ROOT=/x\n"), config_owner_uid=os.getuid() + 1)
        self.assertEqual(rc, 1)
        self.assertIn("config-untrusted", out.getvalue())

    def test_missing_config_uses_defaults(self):
        self.assertEqual(agent.load_config(os.path.join(self.tmp, "absent"), os.getuid()), {})

    def test_probe_keys_reach_default_probe(self):
        cfg = agent.load_config(self.cfg("PROBE_USER=svc\nPROBE_PASSWORD_FILE=/nope\nPROBE_CMD=true\n"),
                                os.getuid())
        self.assertEqual(cfg["PROBE_CMD"], "true")
        self.assertEqual(cfg["PROBE_USER"], "svc")

    def test_main_never_calls_int_outside_error_handling(self):
        rc, res = self.run_main("MAX_MEMBERS=1.5\n")
        self.assertEqual((rc, "config-invalid" in res["error"]), (1, True))


class BuildBundleSymlinkTest(AgentCase):
    def setUp(self):
        super().setUp()
        self.d = os.path.join(self.tmp, "in")
        os.makedirs(os.path.join(self.d, "models"))
        for rel in ("echo", "libort.so", "models/m.bin"):
            with open(os.path.join(self.d, rel), "wb") as fh:
                fh.write(b"x")

    def collect(self):
        return build_bundle.collect(os.path.join(self.d, "echo"), os.path.join(self.d, "libort.so"),
                                    os.path.join(self.d, "models"))

    def test_symlinked_dir_under_models_refused(self):
        os.makedirs(os.path.join(self.tmp, "elsewhere"))
        os.symlink(os.path.join(self.tmp, "elsewhere"), os.path.join(self.d, "models", "linkdir"))
        with self.assertRaises(SystemExit):
            self.collect()

    def test_symlinked_file_under_models_refused(self):
        os.symlink(os.path.join(self.d, "echo"), os.path.join(self.d, "models", "linkfile"))
        with self.assertRaises(SystemExit):
            self.collect()

    def test_clean_tree_collects(self):
        self.assertIn("models/m.bin", self.collect())


if __name__ == "__main__":
    unittest.main()
