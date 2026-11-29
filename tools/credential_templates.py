#!/usr/bin/env python3
"""tools/credential_templates.py - ORG-107 B3 template loader, typed params and kinds (T-6403).

A template binds one reviewed KIND (code, in this repo) to one ssh-private-key credential, one
typed remote and parameter constraints. The seat supplies typed parameters only, never a command.
There is no kind and no field that runs a caller-supplied or config-supplied command.

Design (authoritative): notes/2026-11-10-org-107-b3-templates-design.md.
The runner (processes, mirror, agent) lives in tools/credential_template_runner.py.

Stdlib only. Nothing here ever sees a credential value.
"""
from __future__ import annotations

import base64
import binascii
import re
import struct
from dataclasses import dataclass
from typing import Any, Optional

try:                                    # as tools.* (tests, repo) or as a sibling script (/opt install)
    from tools import credential_proxy as cp
except ImportError:                     # pragma: no cover - the /opt layout
    import credential_proxy as cp
PolicyError = cp.PolicyError

SCHEMA_TEMPLATES = "pantheon-credproxy-templates/v1"

KIND_LS = "git-ssh-ls-remote"
KIND_FETCH = "git-ssh-fetch"
KIND_PUSH = "git-ssh-push"
KINDS = (KIND_LS, KIND_FETCH, KIND_PUSH)

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600
DEFAULT_BUNDLE_BYTES = 32 * 1024 * 1024
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_FETCH_BRANCHES = 16
MAX_HAVES = 256
MAX_ALLOWED_REFS = 32
MAX_HOST_KEYS = 8
MAX_BRANCH_LEN = 200

_SEG = r"[a-z0-9][a-z0-9-]{0,47}"
_TMPL_RE = re.compile(rf"tmpl:({_SEG})/({_SEG})")
_REMOTE_ID_RE = re.compile(_SEG)
_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_PATH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_B64_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_HOSTKEY_TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
                  "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")

_TEMPLATE_KEYS = frozenset({"kind", "cred", "remote", "allowed_refs", "eligible_seats", "blast_radius", "max_ttl_s",
                            "timeout_s", "max_bundle_bytes", "allow_create", "always_ask", "operator_approval"})
_REMOTE_KEYS = frozenset({"host", "port", "user", "path", "host_keys"})


# ----------------------------------------------------------------------------- branches

def valid_branch(s: Any) -> bool:
    """A branch name this runner will ever pass to git (the full refname is built by the runner)."""
    if not isinstance(s, str) or not _BRANCH_RE.fullmatch(s):
        return False
    if ".." in s or "//" in s or s.endswith("/") or s.endswith("."):
        return False
    for seg in s.split("/"):
        if seg.startswith((".", "-")) or seg.endswith(".lock"):
            return False
    return True


def _valid_pattern(p: Any) -> bool:
    if not isinstance(p, str):
        return False
    probe = "/".join("x" if seg == "*" else seg for seg in p.split("/"))
    return valid_branch(probe) and len(p) <= MAX_BRANCH_LEN


def pattern_matches(pattern: str, branch: str) -> bool:
    ps, bs = pattern.split("/"), branch.split("/")
    return len(ps) == len(bs) and all(p == "*" or p == b for p, b in zip(ps, bs))


# ----------------------------------------------------------------------------- model

@dataclass(frozen=True, eq=False)
class Remote:
    id: str
    host: str
    port: int
    user: str
    path: str
    host_keys: tuple

    @property
    def url(self) -> str:
        return f"ssh://{self.user}@{self.host}:{self.port}/{self.path}"

    @property
    def known_hosts(self) -> str:
        """OpenSSH form: a bare host for port 22, `[host]:port` otherwise."""
        name = self.host if self.port == 22 else f"[{self.host}]:{self.port}"
        return "".join(f"{name} {k}\n" for k in self.host_keys)


@dataclass(frozen=True, eq=False)
class Template:
    ref: str
    kind: str
    cred: str
    remote: Remote
    allowed_refs: tuple
    eligible_seats: frozenset
    blast_radius: dict
    max_ttl_s: int
    timeout_s: int
    max_bundle_bytes: int
    allow_create: bool
    always_ask: bool
    operator_approval: Optional[str]

    @property
    def cell(self) -> str:
        if self.always_ask or "unbounded" in self.blast_radius.values():
            return "ask"
        return "auto"

    def ref_allowed(self, branch: str) -> bool:
        return any(pattern_matches(p, branch) for p in self.allowed_refs)

    def exact_refs(self) -> list:
        return [p for p in self.allowed_refs if "*" not in p.split("/")]

    def public(self) -> dict:
        return {"id": self.ref, "kind": self.kind, "remote": self.remote.id,
                "allowed_refs": list(self.allowed_refs), "cell": self.cell}


class TemplateSet:
    def __init__(self, templates: dict):
        self._t = templates

    def get(self, ref: Any) -> Optional[Template]:
        return self._t.get(ref) if isinstance(ref, str) else None

    def refs(self) -> list:
        return sorted(self._t)

    def list_for(self, seat: Optional[str]) -> list:
        return [t.public() for r, t in sorted(self._t.items()) if seat in t.eligible_seats]

    def for_credential(self, cred_ref: str) -> list:
        return [t for t in self._t.values() if t.cred == cred_ref]


def is_template_ref(ref: Any) -> bool:
    return isinstance(ref, str) and _TMPL_RE.fullmatch(ref) is not None


# ----------------------------------------------------------------------------- loader

def _hostkey_ok(line: Any) -> bool:
    if not isinstance(line, str) or len(line) > 1024:
        return False
    parts = line.split(" ")
    if len(parts) != 2 or parts[0] not in _HOSTKEY_TYPES or not _B64_RE.fullmatch(parts[1]):
        return False
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(blob) < 12:
        return False
    (n,) = struct.unpack(">I", blob[:4])
    return blob[4:4 + n] == parts[0].encode() and len(blob) > 4 + n


def _remote(rid: Any, e: Any) -> Remote:
    if not isinstance(rid, str) or not _REMOTE_ID_RE.fullmatch(rid):
        raise PolicyError("bad remote id")
    where = f"remote {rid}"
    if not isinstance(e, dict) or set(e) - _REMOTE_KEYS:
        raise PolicyError(f"{where}: bad shape")
    host = e.get("host")
    if (not isinstance(host, str) or len(host) > 253 or not _HOST_RE.fullmatch(host) or cp._ip_like(host)
            or host.endswith(".invalid") or host.rsplit(".", 1)[-1].isdigit()):
        raise PolicyError(f"{where}: bad host")
    port = e.get("port", 22)
    if not cp._is_int(port) or not 1 <= port <= 65535:
        raise PolicyError(f"{where}: bad port")
    user = e.get("user")
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        raise PolicyError(f"{where}: bad user")
    path = e.get("path")
    if (not isinstance(path, str) or not _PATH_RE.fullmatch(path) or ".." in path or "//" in path
            or any(seg in (".", "..") for seg in path.split("/"))):
        raise PolicyError(f"{where}: bad path")
    keys = e.get("host_keys")
    if (not isinstance(keys, list) or not 1 <= len(keys) <= MAX_HOST_KEYS or not all(_hostkey_ok(k) for k in keys)):
        raise PolicyError(f"{where}: bad host_keys")
    return Remote(rid, host, port, user, path, tuple(keys))


def _template(ref: Any, e: Any, creds, remotes: dict) -> Template:
    if not isinstance(ref, str) or not _TMPL_RE.fullmatch(ref):
        raise PolicyError("bad template id")
    where = ref
    if not isinstance(e, dict):
        raise PolicyError(f"{where}: not an object")
    if set(e) - _TEMPLATE_KEYS:
        raise PolicyError(f"{where}: unknown keys")
    kind = e.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise PolicyError(f"{where}: unknown kind")
    cref = e.get("cred")
    cred = creds.get(cref) if isinstance(cref, str) else None
    if cred is None or cred.ref != cref or cred.kind != "ssh-private-key":
        raise PolicyError(f"{where}: cred must name a loaded ssh-private-key credential")
    rid = e.get("remote")
    remote = remotes.get(rid) if isinstance(rid, str) else None
    if remote is None:
        raise PolicyError(f"{where}: unknown remote")
    refs = e.get("allowed_refs")
    if (not isinstance(refs, list) or not 1 <= len(refs) <= MAX_ALLOWED_REFS
            or not all(_valid_pattern(p) for p in refs)):
        raise PolicyError(f"{where}: bad allowed_refs")
    seats = e.get("eligible_seats")
    if (not isinstance(seats, list) or not all(isinstance(s, str) and cp._SEAT_RE.match(s) for s in seats)
            or not set(seats) <= cred.eligible_seats):
        raise PolicyError(f"{where}: bad eligible_seats")
    br = e.get("blast_radius")
    if not isinstance(br, dict) or set(br) != set(cp.ASSETS) or not all(v in cp.LEVELS for v in br.values()):
        raise PolicyError(f"{where}: blast_radius must declare all six assets as none|bounded|unbounded")
    mx = e.get("max_ttl_s")
    if not cp._is_int(mx) or not 0 < mx <= cred.max_ttl_s:
        raise PolicyError(f"{where}: bad max_ttl_s")
    timeout = e.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not cp._is_int(timeout) or not 1 <= timeout <= MAX_TIMEOUT_S:
        raise PolicyError(f"{where}: bad timeout_s")
    mb = e.get("max_bundle_bytes", DEFAULT_BUNDLE_BYTES)
    if kind == KIND_LS and "max_bundle_bytes" in e:
        raise PolicyError(f"{where}: max_bundle_bytes does not apply to this kind")
    if not cp._is_int(mb) or not 1 <= mb <= MAX_BUNDLE_BYTES:
        raise PolicyError(f"{where}: bad max_bundle_bytes")
    create = e.get("allow_create", False)
    if not isinstance(create, bool) or (create and kind != KIND_PUSH):
        raise PolicyError(f"{where}: bad allow_create")
    always = e.get("always_ask", False)
    if not isinstance(always, bool):
        raise PolicyError(f"{where}: always_ask not bool")
    approval = e.get("operator_approval")
    if "operator_approval" in e and (not isinstance(approval, str) or len(approval) > 200):
        raise PolicyError(f"{where}: bad operator_approval")
    t = Template(ref, kind, cref, remote, tuple(refs), frozenset(seats), dict(br), mx, timeout, mb, create, always,
                 approval.strip() if isinstance(approval, str) else None)
    if t.cell == "ask" and not t.operator_approval:
        raise PolicyError(f"{where}: an above-the-bar template needs operator_approval citing the operator's approval")
    return t


def load_templates(path, credentials) -> TemplateSet:
    """Fail-closed loader: any violation raises PolicyError; there is no partial load."""
    raw = cp._read_file(path)
    try:
        doc = cp._loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise PolicyError("templates file is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_TEMPLATES:
        raise PolicyError("templates file: wrong schema")
    remotes_in, templates_in = doc.get("remotes"), doc.get("templates")
    if (not isinstance(remotes_in, dict) or not isinstance(templates_in, dict)
            or set(doc) - {"schema", "remotes", "templates"}):
        raise PolicyError("templates file: bad shape")
    remotes = {rid: _remote(rid, e) for rid, e in remotes_in.items()}
    return TemplateSet({ref: _template(ref, e, credentials, remotes) for ref, e in templates_in.items()})


# ----------------------------------------------------------------------------- params

class ParamError(Exception):
    """A parameter failed its type or rule. `name` is a declared parameter name, never a value."""

    def __init__(self, name: str):
        super().__init__("bad_param")
        self.name = name


class RefDenied(Exception):
    """A well-formed branch outside the template's allowed_refs."""


def _sha(v: Any) -> bool:
    return isinstance(v, str) and _SHA_RE.fullmatch(v) is not None


def _branch_list(v: Any, lo: int, hi: int) -> list:
    if not isinstance(v, list) or not lo <= len(v) <= hi or not all(valid_branch(b) for b in v):
        raise ParamError("branches")
    return list(dict.fromkeys(v))


def parse_params(t: Template, params: Any) -> dict:
    """Typed parameters for `t`; ParamError(name) / RefDenied. Checks types, then rules, then allowed_refs."""
    if not isinstance(params, dict):
        raise ParamError("params")
    if t.kind == KIND_LS:
        if params:
            raise ParamError("params")
        return {}
    if t.kind == KIND_FETCH:
        if set(params) - {"branches", "haves"}:
            raise ParamError("params")
        if "branches" not in params:
            raise ParamError("branches")
        branches = _branch_list(params["branches"], 1, MAX_FETCH_BRANCHES)
        haves = params.get("haves", [])
        if not isinstance(haves, list) or len(haves) > MAX_HAVES or not all(_sha(h) for h in haves):
            raise ParamError("haves")
        if not all(t.ref_allowed(b) for b in branches):
            raise RefDenied()
        return {"branches": branches, "haves": list(dict.fromkeys(haves))}
    # git-ssh-push
    if set(params) - {"branch", "new", "old", "bundle"}:
        raise ParamError("params")
    for name in ("branch", "new", "bundle"):
        if name not in params:
            raise ParamError(name)
    branch, new, old, bundle = params["branch"], params["new"], params.get("old"), params["bundle"]
    if not valid_branch(branch):
        raise ParamError("branch")
    if not _sha(new) or new == "0" * 40:
        raise ParamError("new")
    if "old" in params and not _sha(old):
        raise ParamError("old")
    if not isinstance(bundle, str) or not bundle or not _B64_RE.fullmatch(bundle) or len(bundle) % 4:
        raise ParamError("bundle")
    if len(bundle) // 4 * 3 > t.max_bundle_bytes + 3:
        raise ParamError("bundle")
    if not t.ref_allowed(branch):
        raise RefDenied()
    try:
        data = base64.b64decode(bundle, validate=True)
    except (binascii.Error, ValueError):
        raise ParamError("bundle") from None
    if len(data) > t.max_bundle_bytes:
        raise ParamError("bundle")
    out = {"branch": branch, "new": new, "bundle": data}
    if "old" in params:
        out["old"] = old
    return out


def audit_params(t: Template, p: dict) -> dict:
    """Typed values for the audit record: the bundle's SIZE, never its content."""
    if t.kind == KIND_PUSH:
        d = {"branch": p["branch"], "new": p["new"], "bundle_bytes": len(p["bundle"])}
        if "old" in p:
            d["old"] = p["old"]
        return d
    return dict(p)
