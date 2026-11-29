"""T-5955: TEST-ONLY fixture-manifest seam for the harness-manager planner tests.

The planner binds the manifest by sha: it reads ``tools.persona_installer.REPO_ROOT /
"instance.yaml"`` at call time (Recovery D15 (h)). Tests that need a companion unit must not
pin the production ``instance.yaml`` (which declares a retired bridge, or none), so they
point ``REPO_ROOT`` at a tmp tree whose ``instance.yaml`` is a generated copy of the real
one carrying one clearly-labelled SYNTHETIC companion on the specialist role.

Reachability: this is a pytest ``monkeypatch`` of one module attribute, applied only by
tests that opt in. No env var, no CLI flag, no production parameter; a structural test
asserts no production module names this seam or the synthetic unit.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

REAL_REPO_ROOT = Path(__file__).resolve().parents[4]
SYNTHETIC_UNIT = "pantheon-fixture-companion-SYNTHETIC@specialist.service"
SYNTHETIC_SESSION = "fixture-companion-SYNTHETIC-specialist"
HEADER = "# SYNTHETIC TEST FIXTURE (T-5955): generated copy of instance.yaml; never a production manifest.\n"


WITH_COMPANION = [{"unit": SYNTHETIC_UNIT, "tmux_session": SYNTHETIC_SESSION}]


def synthetic_manifest_text(real_text: str, companions=WITH_COMPANION) -> str:
    """specialist's companion_units is OVERWRITTEN (never inherited), so the result is the same
    whatever the production manifest declares: the synthetic companion, or none (the retired
    bridge modelled as absent, matching T-5946)."""

    doc = yaml.safe_load(real_text)
    for role in doc["roles"].values():
        if role.get("persona") == "specialist":
            if companions:
                role["companion_units"] = [dict(c) for c in companions]
            else:
                role.pop("companion_units", None)
            break
    else:  # pragma: no cover - the real manifest always binds specialist
        raise AssertionError("no specialist role in the real instance.yaml")
    return HEADER + yaml.safe_dump(doc, sort_keys=False)


def _input_roots() -> list[str]:
    """Top-level entries the installer plan reads, derived from the installer itself."""

    from tools import persona_installer as PI
    from tools.appserver_seats import APPSERVER_SEATS

    roots = {"tools", "schedules"}
    for item in (*PI.FRAMEWORK_CODE_ARTIFACTS, APPSERVER_SEATS, PI._SYSTEMD_TEMPLATE_DIR):
        roots.add(Path(item).parts[0])
    doc = yaml.safe_load((REAL_REPO_ROOT / "instance.yaml").read_text(encoding="utf-8"))
    for persona in ((doc.get("persona_installer") or {}).get("codex_standing_instructions") or {}).get("personas", {}).values():
        roots.add(Path(persona["source"]).parts[0])
    return sorted(roots)


def synthetic_repo(tmp_path: Path, companions=WITH_COMPANION) -> Path:
    """A tmp tree of REAL files (the installer's ``resolve()``/``is_relative_to`` escape check
    refuses symlinks out of the root): a copy of every input the plan reads, plus the generated
    instance.yaml. The CANARY test fails loudly (ManifestError) if the plan reads a file the copy lacks."""

    root = tmp_path / "synthetic-repo"
    root.mkdir()
    ignore = shutil.ignore_patterns("__pycache__", ".git", "*.pyc")
    for name in _input_roots():
        src = REAL_REPO_ROOT / name
        if src.is_dir():
            shutil.copytree(src, root / name, ignore=ignore)
        else:
            shutil.copy2(src, root / name)
    (root / "instance.yaml").write_text(
        synthetic_manifest_text((REAL_REPO_ROOT / "instance.yaml").read_text(encoding="utf-8"), companions), encoding="utf-8")
    return root


@pytest.fixture(scope="session")
def synthetic_repo_root(tmp_path_factory) -> Path:
    """Built ONCE per session (the copy is tools/ sized)."""

    return synthetic_repo(tmp_path_factory.mktemp("t5955-synthetic"))


@pytest.fixture(scope="session")
def no_companion_repo_root(tmp_path_factory) -> Path:
    """Same tree, specialist with NO companion: the retired bridge modelled as absent (T-5946)."""

    return synthetic_repo(tmp_path_factory.mktemp("t5955-no-companion"), companions=())


def point_planner_at(monkeypatch, root: Path, *modules) -> Path:
    """Opt-in, per test: the planner reads ``persona_installer.REPO_ROOT`` at call time; each
    given test module's own ``MANIFEST_PATH`` is rebound too. Returns the synthetic manifest path."""

    from tools import agent_role_map, persona_installer as PI

    monkeypatch.setattr(PI, "REPO_ROOT", root)
    # persona_cutover_resolve reads companion_units from agent_role_map's IMPORT-TIME binding cache
    # (loaded from the real instance.yaml), not from its manifest_path argument: rebind it too.
    monkeypatch.setattr(agent_role_map, "_PERSONA_TO_BINDING", agent_role_map._load_instance_bindings(root / "instance.yaml"))
    for module in modules:
        monkeypatch.setattr(module, "MANIFEST_PATH", root / "instance.yaml")
    return root / "instance.yaml"
