"""harness-manager forward RESTORE of a decommissioned seat: shared pure data (T-5874, T-5091).

UNTESTED-LIVE. Built dark: nothing here actuates, and no op here needs argv or a port verb
beyond what U3 (``harness_manager_remove``) and U5 already pin. If a live handler ever needs
root or another account it is reclassified, never widened in place (Recovery D15 (T-5859)).

ORG-080: a SATISFIED run is absorbing, so a finished decommission is never rolled back. This
is a FORWARD plan, the configure desired state ``restore_from: <stamp>`` (the explicit
stamp, never "latest"), reading U3's quarantine manifest. Each quarantined item is renamed
back (same filesystem, never a copy) and the manifest is marked ``restored`` LAST. Nothing is
deleted: the manifest and every quarantined tree stay where they are or move back.

This leaf is imported by BOTH the planner (harness-manager.py) and the simulated handler
(harness-manager_handlers.py). It is pure: no I/O. Contents: the op kinds (a component-local
class ``harness.restore``, seat privilege; Recovery D15 (T-5874) APPROVE), the per-move
refusals, and Recovery D15 (T-5874) C1 (no duplicate identity) as pure functions over
instance.yaml's roles and the observed runtime.
"""

from __future__ import annotations

import posixpath

from tools.germinate.components import harness_manager_remove as R

#: Recovery D15 (T-5874): the operator gate; every restore needs an operator:<ref> anchor.
GATE = "seat-restore"
#: The component-local class, in plan order (moves, then reload and units, then the mark).
KINDS = ("harness.restore-move", "harness.restore-unit", "harness.restore-commit")
BY_NAME = {"move": KINDS[0], "unit": KINDS[1], "commit": KINDS[2]}
#: The manifest statuses U3 and this leg write.
COMMITTED, RESTORED = "committed", "restored"
DESIRED_KEYS = ("restore_from", "anchor", "source_revision")


class Refusal(ValueError):
    """A typed refusal: ``code`` is the planner's ``[code]`` prefix."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def manifest_problems(doc, *, account: str, stamp: str) -> list[str]:
    """The document must be this stamp's, this account's, and U3's schema."""

    if not isinstance(doc, dict):
        return ["the manifest is not a JSON object"]
    root = R.quarantine_root(account, stamp)
    want = {"schema": R.RECORD_SCHEMA, "account": account, "stamp": stamp, "quarantine_root": root}
    out = [f"{k} is {doc.get(k)!r}, not {v!r}" for k, v in want.items() if doc.get(k) != v]
    for key in ("persona", "role"):
        if not isinstance(doc.get(key), str) or not doc.get(key):
            out.append(f"{key} is missing")
    if doc.get("root_half") not in ("managed", "observe-only"):
        out.append(f"root_half is {doc.get('root_half')!r}, not 'managed' or 'observe-only'")
    for key in ("moves", "units"):
        if not isinstance(doc.get(key), list):
            out.append(f"{key} is not a list")
    return out


def check_move(files, entry, *, account: str, root: str):
    """One manifest move against the observed files. Returns ``"todo"`` (rename it back) or
    ``"done"`` (already back with the recorded digest and the quarantined copy gone: a re-run
    after a halt); raises ``Refusal`` otherwise. Only the manifest's own paths, inside the
    seat's home (source) and this run's quarantine tree (destination), are ever acted on."""

    if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) for k in ("source", "destination", "sha256")):
        raise Refusal("manifest-mismatch", f"malformed move entry {entry!r}")
    source, dest, sha = entry["source"], entry["destination"], entry["sha256"]
    home = R.home_of(account)
    if posixpath.normpath(source) != source or not R.under(source, home) or source == home:
        raise Refusal("path-escape", f"{source} is not a normalized path inside the seat's home {home}")
    if posixpath.normpath(dest) != dest or not R.under(dest, root + "/tree"):
        raise Refusal("path-escape", f"{dest} is not inside this run's quarantine tree {root}/tree")
    if dest != R.destination(root, account, source):
        raise Refusal("manifest-mismatch", f"{dest} is not where {source} was quarantined to")
    at_source, at_dest = R.subtree(files, source), R.subtree(files, dest)
    for where, tree in ((source, at_source), (dest, at_dest)):
        top = tree.get("")
        if tree and (not isinstance(top, dict) or top.get("kind") not in ("file", "dir")):
            raise Refusal("symlink-refused", f"{where} is a symlink or not a regular file/dir; never followed")
    if at_source and not at_dest and R.tree_digest(files, source) == sha:
        return "done"
    if at_source:
        raise Refusal("source-present", f"{source} already exists; nothing is overwritten")
    if not at_dest:
        raise Refusal("quarantine-missing", f"the quarantined copy {dest} is absent")
    got = R.tree_digest(files, dest)
    if got != sha:
        raise Refusal("digest-mismatch", f"{dest} digest {str(got)[:12]} != the manifest's {sha[:12]} for {source}")
    return "todo"


# --- Recovery D15 (T-5874) C1: no duplicate identity -------------------------------------


def _bot_refs(role, bridge, account: str) -> tuple[set, list[str]]:
    """The seat's Telegram bot-token PATHS from instance.yaml (declaration only; a secret is
    never read), and what could not be derived."""

    home = R.home_of(account)
    refs, unknown = set(), []
    text = (role or {}).get("telegram_bot_token_ref")
    if isinstance(text, str):
        paths = R._PATH_TOKEN.findall(text)
        refs.update(posixpath.normpath(home + p[1:] if p.startswith("~/") else p) for p in paths)
        if not paths:
            unknown.append(f"telegram_bot_token_ref {text.strip()!r} names no path")
    env = (bridge or {}).get("credential_env")
    if isinstance(env, str):
        refs.add(posixpath.normpath(f"{home}/{env}"))
    return refs, unknown


def identity_conflicts(roles, bridge_personas, *, persona: str, account: str) -> list[str]:
    """C1, instance.yaml half: the persona, the account, or the bot binding now belongs to
    ANOTHER seat. ``roles`` is instance.yaml's ``roles`` mapping."""

    out, mine = [], None
    for key, role in sorted((roles or {}).items()):
        if not isinstance(role, dict):
            continue
        who, acct = role.get("persona"), role.get("account")
        if who == persona and acct != account:
            out.append(f"persona {persona} is now bound to account {acct!r} (roles.{key})")
        elif acct == account and who != persona:
            out.append(f"account {account} is now bound to persona {who!r} (roles.{key})")
        if who == persona and acct == account:
            mine = role
    refs, unknown = _bot_refs(mine, (bridge_personas or {}).get(persona), account)
    out.extend(f"bot binding not derivable: {u}; failing closed" for u in unknown)
    for key, role in sorted((roles or {}).items()):
        if not isinstance(role, dict) or role.get("persona") == persona:
            continue
        theirs, _ = _bot_refs(role, (bridge_personas or {}).get(role.get("persona")), str(role.get("account")))
        if refs & theirs:
            out.append(f"the bot token binding {sorted(refs & theirs)} is also used by {role.get('persona')} (roles.{key})")
    return out


def runtime_running(units, sessions, *, persona: str) -> list[str]:
    """C1, observed half: a running runtime for the persona. Fails closed when the units or
    the sessions were not observed."""

    if not isinstance(units, dict) or not isinstance(sessions, dict):
        return ["the seat's units and sessions were not observed (could not ask)"]
    out = [f"tmux session {name!r} is up" for name in sorted(sessions)]
    for name in sorted(units):
        unit = units[name]
        if name in (f"{R.CONTROLLER_STEM}@{persona}.service", R.RUNTIME_SCOPE_UNIT) and isinstance(unit, dict) \
                and unit.get("ActiveState") in R.IN_FLIGHT:
            out.append(f"{name} is {unit.get('ActiveState')}")
    return out
