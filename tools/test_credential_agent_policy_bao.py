#!/usr/bin/env python3
"""Credential write-policy boundary against a THROWAWAY dev OpenBao (T-6590/T-6591).

Proves tools/credential_proxy.agent-writer-policy.hcl closes direct agent store access,
including under stacked accidental grants, while the proxy policy alone reads both prefixes
and writes agent-managed values. Every assertion is a real API call.

SAFETY: only `bao server -dev` on a random loopback port (see DevBao); never the live
vault. Skips when `bao` is not on PATH.
"""
import json
import shutil
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import _credential_proxy_testkit as kit  # noqa: E402

M = "pantheon-creds"
RES = "reserved/svc/key"
AGM = "agent-managed/svc/key"
LEGACY = "svc/legacy"


def patch(bao, mount, path, token, data):
    """KV v2 PATCH (merge-patch). -> status."""
    req = urllib.request.Request(f"{bao.addr}/v1/{mount}/data/{path}", method="PATCH",
                                 data=json.dumps({"data": data}).encode())
    req.add_header("X-Vault-Token", token)
    req.add_header("Content-Type", "application/merge-patch+json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


@unittest.skipUnless(shutil.which("bao"), "bao CLI not installed")
class AgentBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bao = kit.DevBao().start()
        cls.t = kit.configure_agent_writer(cls.bao)
        cls.agent, cls.proxy = cls.t["agent_token"], cls.t["proxy_token"]
        for path in (RES, LEGACY):
            assert cls.bao.kv_put(M, path, {"value": "operator-" + path})[0] == 200
        assert cls.bao.kv_put(M, AGM, {"value": "seed"})[0] == 200

    @classmethod
    def tearDownClass(cls):
        cls.bao.stop()

    def reserved_intact(self):
        for path in (RES, LEGACY):
            st, d = self.bao.kv_get(M, path)
            self.assertEqual((st, d["data"]["data"]["value"], d["data"]["metadata"]["version"]),
                             (200, "operator-" + path, 1))

    def test_agent_cannot_create_or_update_agent_managed_directly(self):
        b, a = self.bao, self.agent
        self.assertEqual(b.kv_put(M, "agent-managed/svc/new", {"value": "v1"}, a)[0], 403)
        self.assertEqual(b.kv_put(M, AGM, {"value": "v2"}, a)[0], 403)
        body = {"options": {"cas": 0}, "data": {"value": "v3"}}
        self.assertEqual(b.api("POST", f"{M}/data/agent-managed/svc/cas", a, body)[0], 403)

    def test_agent_cannot_read_patch_list_delete_or_destroy_agent_managed(self):
        b, a = self.bao, self.agent
        self.assertEqual(b.kv_get(M, AGM, a)[0], 403)
        self.assertEqual(b.api("GET", f"{M}/metadata/{AGM}", a)[0], 403)   # no metadata/ grant
        self.assertEqual(patch(b, M, AGM, a, {"value": "patched"}), 403)
        for path in (f"{M}/metadata/agent-managed/?list=true", f"{M}/metadata/agent-managed/svc/?list=true",
                     f"{M}/metadata/?list=true"):
            self.assertEqual(b.api("GET", path, a)[0], 403, path)
        self.assertEqual(b.api("DELETE", f"{M}/data/{AGM}", a)[0], 403)
        for verb in ("delete", "undelete", "destroy"):
            self.assertEqual(b.api("POST", f"{M}/{verb}/{AGM}", a, {"versions": [1]})[0], 403, verb)
        self.assertEqual(b.api("DELETE", f"{M}/metadata/{AGM}", a)[0], 403)
        d = b.kv_get(M, AGM)[1]["data"]
        self.assertEqual((d["data"]["value"], d["metadata"]["version"]), ("seed", 1))

    def test_agent_has_no_access_at_all_to_reserved_or_legacy_paths(self):
        b, a = self.bao, self.agent
        for path in (RES, "reserved/svc/brand-new", LEGACY, "svc/brand-new"):
            self.assertEqual(b.kv_get(M, path, a)[0], 403, path)
            self.assertEqual(b.kv_put(M, path, {"value": "evil"}, a)[0], 403, path)
            self.assertEqual(b.api("DELETE", f"{M}/data/{path}", a)[0], 403, path)
            self.assertEqual(patch(b, M, path, a, {"value": "evil"}), 403, path)
            self.assertEqual(b.api("GET", f"{M}/metadata/{path}", a)[0], 403, path)
        for verb in ("delete", "undelete", "destroy"):
            self.assertEqual(b.api("POST", f"{M}/{verb}/{RES}", a, {"versions": [1]})[0], 403, verb)
        self.assertEqual(b.api("GET", f"{M}/metadata/reserved/?list=true", a)[0], 403)
        # a path-traversal attempt out of the writable prefix must not reach reserved/
        st, _ = b.kv_put(M, "agent-managed/../reserved/svc/key", {"value": "evil"}, a)
        self.assertNotIn(st, (200, 204))
        self.assertEqual(b.api("GET", f"{M}/data/other/x", a)[0], 403)   # nothing else on the mount
        self.reserved_intact()

    def test_deny_stanza_wins_over_a_later_accidental_grant_on_reserved(self):
        b = self.bao
        pol = (f'path "{M}/data/*" {{ capabilities = ["create","read","update","delete"] }}\n'
               f'path "{M}/subkeys/*" {{ capabilities = ["read"] }}')
        self.assertIn(b.api("PUT", "sys/policies/acl/t6590-oops", body={"policy": pol})[0], (200, 204))
        st, d = b.api("POST", "auth/token/create", body={
            "policies": ["pantheon-agent-credential-writer", "t6590-oops"], "no_default_policy": True})
        tok = d["auth"]["client_token"]
        self.assertEqual(b.kv_get(M, RES, tok)[0], 403)
        self.assertEqual(b.kv_put(M, RES, {"value": "evil"}, tok)[0], 403)
        self.assertEqual(b.kv_put(M, AGM, {"value": "evil"}, tok)[0], 403)
        self.assertEqual(b.api("GET", f"{M}/subkeys/{RES}", tok)[0], 403)   # key names leak otherwise
        self.assertEqual(b.api("GET", f"{M}/subkeys/{AGM}", tok)[0], 403)
        self.reserved_intact()

    def test_proxy_token_reads_both_prefixes_and_writes_only_agent_managed(self):
        b, p = self.bao, self.proxy
        for path in (RES, AGM, LEGACY):
            self.assertEqual(b.kv_get(M, path, p)[0], 200, path)
        self.assertEqual(b.kv_get(M, RES, p)[1]["data"]["data"]["value"], "operator-" + RES)
        self.assertEqual(b.kv_put(M, AGM, {"value": "proxy-update"}, p)[0], 200)
        self.assertEqual(b.kv_put(M, RES, {"value": "evil"}, p)[0], 403)
        for path in (RES, AGM):
            self.assertEqual(b.api("DELETE", f"{M}/data/{path}", p)[0], 403, path)
        self.reserved_intact()

    def test_patch_is_gated_by_its_own_capability_not_by_read(self):
        """Pins the T-6590 probe: the ticket title assumed KV v2 patch needs `read`. It does
        not, so the agent policy must withhold `patch` itself."""
        b = self.bao
        self.assertEqual(b.kv_put(M, "agent-managed/svc/p", {"value": "v1"})[0], 200)

        def token_with(caps):
            name = "t6590-" + "-".join(caps)
            pol = f'path "{M}/data/agent-managed/*" {{ capabilities = {json.dumps(caps)} }}'
            self.assertIn(b.api("PUT", f"sys/policies/acl/{name}", body={"policy": pol})[0], (200, 204))
            _, d = b.api("POST", "auth/token/create", body={"policies": [name], "no_default_policy": True})
            return d["auth"]["client_token"]

        self.assertEqual(patch(b, M, "agent-managed/svc/p", token_with(["create", "update"]), {"value": "x"}), 403)
        no_read = token_with(["create", "update", "patch"])
        self.assertEqual(b.kv_get(M, "agent-managed/svc/p", no_read)[0], 403)        # really has no read
        self.assertEqual(patch(b, M, "agent-managed/svc/p", no_read, {"value": "x"}), 200)  # yet patch works
        self.assertEqual(patch(b, M, "agent-managed/svc/p", self.agent, {"value": "y"}), 403)  # shipped policy


if __name__ == "__main__":
    unittest.main()
