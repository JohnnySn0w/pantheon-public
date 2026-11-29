"""T-5844 (T-5831 decision): owner units for the shared /run health dirs.

Pins the two sha-pinned owner units, their ordering, and that owner/group/mode/ACL
equal what the hand-installed tmpfiles conf produces (repo source) AND the recorded
live getfacl BEFORE snapshot in the cutover runbook. Read-only against the repo.
"""

from __future__ import annotations

import configparser
import hashlib
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
SYSTEM = REPO_ROOT / "tools" / "systemd" / "system"
USER = REPO_ROOT / "tools" / "systemd"
MANIFEST = REPO_ROOT / "tools" / "germinate" / "components" / "host-substrate.manifest.yaml"
RUNBOOK = REPO_ROOT / "tools" / "germinate" / "components" / "host-substrate.t5844-cutover-runbook.md"
TMPFILES = SYSTEM / "pantheon-health.tmpfiles.conf"

OWNERS = {
    "pantheon-health-rundir.service": ("pantheon-health", "agent-recovery"),
    "recovery-seat-rundir.service": ("recovery-seat-health", "codex-fallback"),
}


def _unit(path: Path) -> dict:
    cp = configparser.ConfigParser(strict=False, interpolation=None, delimiters=("=",))
    cp.optionxform = str
    cp.read_string(path.read_text())
    return {s: dict(cp[s]) for s in cp.sections()}


def _tmpfiles() -> dict:
    rows = {}
    for line in TMPFILES.read_text().splitlines():
        parts = line.split()
        if parts and parts[0] in ("d", "a+"):
            rows.setdefault(parts[1], {})[parts[0]] = parts[2:]
    return rows


def test_owner_units_exist_with_pinned_ordering_and_shape():
    for name, (rd, user) in OWNERS.items():
        u = _unit(SYSTEM / name)
        assert u["Unit"]["Before"] == "systemd-user-sessions.service"
        assert "Requires" not in u["Unit"] and "After" not in u["Unit"]
        s = u["Service"]
        assert (s["Type"], s["RemainAfterExit"]) == ("oneshot", "yes")
        assert (s["User"], s["Group"], s["RuntimeDirectory"]) == (user, "pantheon-health", rd)
        assert s["RuntimeDirectoryPreserve"] == "yes"
        assert u["Install"]["WantedBy"] == "multi-user.target"


def test_dir_owner_group_mode_match_tmpfiles_source():
    rows = _tmpfiles()
    for name, (rd, user) in OWNERS.items():
        mode, tuser, tgroup = rows[f"/run/{rd}"]["d"][:3]
        s = _unit(SYSTEM / name)["Service"]
        assert (s["RuntimeDirectoryMode"], s["User"], s["Group"]) == (mode, tuser, tgroup)
        assert mode == "2750"


def test_health_acl_matches_tmpfiles_source():
    acl = _tmpfiles()["/run/pantheon-health"]["a+"][-1]
    exec_start = _unit(SYSTEM / "pantheon-health-rundir.service")["Service"]["ExecStart"]
    prefix, _, target = exec_start.rpartition(" ")
    assert prefix.startswith("/usr/bin/setfacl -m ") and target == "/run/pantheon-health"
    entries = prefix.removeprefix("/usr/bin/setfacl -m ").split(",")
    assert set(acl.split(",")) <= set(entries)  # tmpfiles ACL is a subset of the unit ACL
    assert acl == "user:kino:r-x,default:user:kino:r--"
    assert _unit(SYSTEM / "recovery-seat-rundir.service")["Service"]["ExecStart"] == "/usr/bin/true"
    assert "/run/recovery-seat-health" not in _tmpfiles() or "a+" not in _tmpfiles()["/run/recovery-seat-health"]


def test_health_unit_default_mask_equals_runbook_before_snapshot():
    """setfacl -m recomputes the default mask (r-- -> r-x); the unit must pin the live value explicitly."""
    text = RUNBOOK.read_text()
    block = re.search(r"<!-- BEGIN BEFORE_GETFACL -->\n```\n(.*?)```\n<!-- END BEFORE_GETFACL -->", text, re.S).group(1)
    live_mask = re.search(r"^default:mask::(\S+)$", block, re.M).group(1)
    exec_start = _unit(SYSTEM / "pantheon-health-rundir.service")["Service"]["ExecStart"]
    assert f"default:mask::{live_mask}" in exec_start.split(" ")[2].split(",")


def test_runbook_before_snapshot_matches_units():
    text = RUNBOOK.read_text()
    block = re.search(r"<!-- BEGIN BEFORE_GETFACL -->\n```\n(.*?)```\n<!-- END BEFORE_GETFACL -->", text, re.S).group(1)
    assert "# file: run/pantheon-health\n# owner: agent-recovery\n# group: pantheon-health\n# flags: -s-" in block
    assert "# file: run/recovery-seat-health\n# owner: codex-fallback\n# group: pantheon-health\n# flags: -s-" in block
    assert "user:kino:r-x\n" in block and "default:user:kino:r--\n" in block
    for step in ("getfacl", "systemd-user-sessions", "pantheon-health.conf.bak", "Rollback", "legacy_requirements",
                 "reboot", "D15"):
        assert step in text, step


def test_manifest_pins_owner_units_by_sha_and_enables_them():
    doc = yaml.safe_load(MANIFEST.read_text())
    for name in OWNERS:
        row = doc["units"][name]
        src = REPO_ROOT / row["source"]
        assert row["path"] == f"/etc/systemd/system/{name}"
        assert row["source"] == f"tools/systemd/system/{name}"
        assert row["sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
        assert row["enable"] is True


def test_tmpfiles_conf_retired_after_cutover_and_its_persistent_dir_is_a_paths_entry():
    """T-6548: the cutover retired the tmpfiles conf; the owner units make the /run dirs.
    /var/lib/codex-recovery-public (the conf's third entry, not owned by the units) is a
    host-substrate `paths` entry since T-6011, no longer a legacy requirement."""
    doc = yaml.safe_load(MANIFEST.read_text())
    paths = {r["path"] for r in doc["legacy_requirements"]}
    assert "/etc/tmpfiles.d/pantheon-health.conf" not in paths
    assert "/var/lib/codex-recovery-public" not in paths
    assert doc["paths"]["/var/lib/codex-recovery-public"] == {"owner": "root", "group": "pantheon-health", "mode": "2750"}


def test_user_units_skip_quietly_until_their_dirs_exist():
    want = {
        "pantheon-health-export.service": ["/run/pantheon-health"],
        "pantheon-health-collector.service": ["/run/pantheon-health"],
        "pantheon-recovery-watcher.service": ["/run/pantheon-health", "/run/recovery-seat-health"],
    }
    for name, dirs in want.items():
        text = (USER / name).read_text()
        unit_block = text.split("[Service]")[0]
        conds = re.findall(r"^ConditionPathIsDirectory=(.*)$", unit_block, re.M)
        assert conds == dirs, name
        assert not re.search(r"^(Requires|After)=.*rundir", text, re.M)


def test_runbook_reinstalls_user_units_and_names_hc1():
    text = RUNBOOK.read_text()
    assert text.index("## 4a.") < text.index("## 4. Verify")
    for needle in ("~/.config/systemd/user/", "daemon-reload", "HC1-unit-templates", "Merge-to-cutover window",
                   "agent-recovery", "codex-fallback"):
        assert needle in text, needle
