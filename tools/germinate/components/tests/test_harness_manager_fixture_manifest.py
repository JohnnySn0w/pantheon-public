"""T-5955: hygiene tests for the TEST-ONLY fixture-manifest seam (fixture_manifest.py).

The seam lets harness-manager planner tests use a synthetic companion unit without pinning
the production instance.yaml. These tests pin its contract: the copy is complete (canary),
the manifest is sha-bound exactly like the real one, and no production code can reach it.
"""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import pytest
import yaml

from tools import persona_cutover_resolve as R
from tools import persona_installer as PI
from tools.germinate.components.tests import fixture_manifest as FM
from tools.germinate.components.tests.fixture_manifest import synthetic_repo_root  # noqa: F401  (session fixture)
from tools.test_persona_cutover_resolve import SPECIALIST_UNIT_TEXT

COMPONENTS = FM.REAL_REPO_ROOT / "tools" / "germinate" / "components"
REV = "0123456789abcdef0123456789abcdef01234567"


def _load(name):
    spec = importlib.util.spec_from_file_location("_t5955_" + name.replace("-", "_"), COMPONENTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_canary_installer_plan_succeeds_on_the_synthetic_tree(synthetic_repo_root):
    """If the installer starts reading a file the copy lacks, this fails loudly (ManifestError)."""

    manifest = PI.Manifest.load(synthetic_repo_root / "instance.yaml")
    plan = PI.PersonaInstaller(repo_root=synthetic_repo_root).plan(manifest, "specialist", harness_override="claude", source_revision=REV)
    assert plan.digest


def test_synthetic_tree_is_real_files_not_symlinks(synthetic_repo_root):
    assert not any(p.is_symlink() for p in synthetic_repo_root.rglob("*"))


def test_the_synthetic_manifest_is_labelled_and_carries_exactly_the_synthetic_companion(synthetic_repo_root, monkeypatch):
    text = (synthetic_repo_root / "instance.yaml").read_text(encoding="utf-8")
    assert text.startswith("# SYNTHETIC TEST FIXTURE")
    specialist = [r for r in yaml.safe_load(text)["roles"].values() if r.get("persona") == "specialist"][0]
    assert specialist["companion_units"] == [{"unit": FM.SYNTHETIC_UNIT, "tmux_session": FM.SYNTHETIC_SESSION}]
    assert "SYNTHETIC" in FM.SYNTHETIC_UNIT and "SYNTHETIC" in FM.SYNTHETIC_SESSION
    FM.point_planner_at(monkeypatch, synthetic_repo_root)
    identity = R.resolve_persona("specialist", manifest_path=synthetic_repo_root / "instance.yaml", unit_text=SPECIALIST_UNIT_TEXT)
    assert identity.companion_units == f"{FM.SYNTHETIC_UNIT}={FM.SYNTHETIC_SESSION}"


def test_the_planner_binds_the_synthetic_manifest_by_sha_and_refuses_the_real_one(synthetic_repo_root, monkeypatch):
    from tools.germinate.components.tests import test_harness_manager_supervisor as T

    FM.point_planner_at(monkeypatch, synthetic_repo_root, T)
    real_sha = hashlib.sha256((FM.REAL_REPO_ROOT / "instance.yaml").read_bytes()).hexdigest()
    synth_sha = hashlib.sha256((synthetic_repo_root / "instance.yaml").read_bytes()).hexdigest()
    assert real_sha != synth_sha
    ok = T._cutover("specialist")
    assert any(op["kind"] == "harness.companion-unit" and op["desired"]["session_unit"] == FM.SYNTHETIC_UNIT for op in ok)
    seat = T._seat("specialist", target_manifest_sha256=real_sha)
    with pytest.raises(T.HM.PlanRefused, match="instance.yaml"):
        T._cutover("specialist", seat=seat)


@pytest.mark.parametrize("path", sorted((COMPONENTS).glob("harness*manager*.py")) + sorted((COMPONENTS).glob("harness-manager*.py")),
                         ids=lambda p: p.name)
def test_no_production_module_reaches_the_seam(path):
    text = path.read_text(encoding="utf-8")
    for needle in ("fixture_manifest", "SYNTHETIC", "synthetic_repo", "point_planner_at"):
        assert needle not in text, f"{path.name} references the test-only seam ({needle})"


def test_no_production_environment_or_cli_switch_names_the_seam():
    for rel in ("tools/persona_installer.py", "tools/persona_cutover_resolve.py"):
        text = (FM.REAL_REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "fixture_manifest" not in text and "SYNTHETIC TEST FIXTURE" not in text
