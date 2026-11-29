"""Tests for the Codex per-role orientation render path (T-6269).

Intent: a Codex seat loads the same per-role orientation (pantheon-role-* skills) a
Claude seat gets, so work routes by role and never by harness. Every output goes to a
temp HOME / CODEX_HOME; the real tree is only read (stamp=False, so no bindings write).
"""
from __future__ import annotations

import contextlib
import io
import re
import tomllib
import unittest
from pathlib import Path
from unittest import mock
import tempfile

import yaml

from tools.persona_orientation import render

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS_DIR = REPO_ROOT / "harness" / "codex" / "agents"


_PATCHES: list = []


def setUpModule():
    # Git provenance is not under test here and costs ~20s a render on a loaded host
    # (one `git log` per source file); the stamps are covered by the pipeline tests.
    for name in ("last_commit_touching", "blob_at"):
        patcher = mock.patch.object(render, name, lambda *a, **k: "0" * 40)
        patcher.start()
        _PATCHES.append(patcher)


def tearDownModule():
    for patcher in _PATCHES:
        patcher.stop()


def skill_name(role_id: str) -> str:
    return "pantheon-role-" + role_id.replace("_", "-")


def populated_roles() -> list[str]:
    deltas = render.load_role_deltas(REPO_ROOT)["roles"]
    return [r["id"] for r in render.load_manifest(REPO_ROOT)["roles"] if r["id"] in deltas]


def split_frontmatter(text: str) -> tuple[dict, str]:
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert m, "no front matter"
    return yaml.safe_load(m.group(1)), text[m.end():]


class CodexRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.artifacts, cls.bindings = render.render_persona(REPO_ROOT, ("claude", "codex"))

    def test_role_gate_equals_populated_roles(self):
        # A role with delta content must never be silently skipped by a hard-coded gate.
        self.assertEqual(set(populated_roles()), set(render.CLAUDE_ROLES))
        self.assertEqual(len(populated_roles()), 7)

    def test_every_populated_role_renders_for_both_harnesses(self):
        for role in populated_roles():
            self.assertIn(f"role:{role}", self.artifacts, role)
            self.assertIn(f"codex:role:{role}", self.artifacts, role)
        self.assertIn("base", self.artifacts)
        self.assertIn("codex:base", self.artifacts)

    def test_unpopulated_consultant_roles_do_not_render(self):
        self.assertFalse([k for k in self.artifacts if "consultant" in k])

    def test_codex_body_equals_claude_body(self):
        for key in [k for k in self.artifacts if not k.startswith("codex:")]:
            _, claude_body = split_frontmatter(self.artifacts[key])
            _, codex_body = split_frontmatter(self.artifacts["codex:" + key])
            self.assertEqual(claude_body, codex_body, key)

    def test_codex_frontmatter_names_and_stamp(self):
        manifest = render.load_manifest(REPO_ROOT)
        digests = set()
        for role in populated_roles():
            fm, _ = split_frontmatter(self.artifacts[f"codex:role:{role}"])
            self.assertEqual(fm["name"], skill_name(role))
            self.assertIn(role, fm["description"])
            self.assertTrue(fm["description"].startswith("Use when"))
            meta = fm["metadata"]
            self.assertEqual(meta["orientation-version"], manifest["schema_version"])
            self.assertRegex(meta["orientation-digest"], r"^[0-9a-f]{64}$")
            digests.add(meta["orientation-digest"])
        fm, _ = split_frontmatter(self.artifacts["codex:base"])
        self.assertEqual(fm["name"], "pantheon-persona-orientation")
        digests.add(fm["metadata"]["orientation-digest"])
        self.assertEqual(len(digests), 1)

    def test_claude_output_unchanged_by_codex_path(self):
        claude_only, _ = render.render_all(REPO_ROOT)
        for key, text in claude_only.items():
            self.assertEqual(self.artifacts[key], text, key)
            self.assertNotIn("orientation-digest", text)

    def test_codex_output_is_byte_stable(self):
        again, _ = render.render_persona(REPO_ROOT, ("claude", "codex"))
        self.assertEqual(again, self.artifacts)

    def test_digest_moves_with_inputs(self):
        base = split_frontmatter(self.artifacts["codex:base"])[0]["metadata"]["orientation-digest"]
        real = render.load_role_deltas(REPO_ROOT)
        edited = {**real, "roles": {**real["roles"], "implementer": {**real["roles"]["implementer"],
                  "five_phase_signatures_first": {"extract": "inline", "body": "changed"}}}}
        with mock.patch.object(render, "load_role_deltas", return_value=edited):
            artifacts, _ = render.render_persona(REPO_ROOT, ("codex",))
        moved = split_frontmatter(artifacts["codex:base"])[0]["metadata"]["orientation-digest"]
        self.assertNotEqual(base, moved)


class CodexCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.codex = Path(self._tmp.name) / "codex"
        self.home.mkdir()
        self.codex.mkdir()

    def run_render(self, mode: str, harness: str = "all") -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = render.run(REPO_ROOT, self.home, mode, harness, self.codex, stamp=False)
        return rc, err.getvalue()

    def codex_skill(self, role: str) -> Path:
        return self.codex / "skills" / skill_name(role) / "SKILL.md"

    def test_write_lays_down_every_role_for_both_harnesses(self):
        self.assertEqual(self.run_render("write")[0], 0)
        for role in populated_roles():
            self.assertTrue(self.codex_skill(role).is_file(), role)
            self.assertTrue((self.home / ".claude" / "skills" / skill_name(role) / "SKILL.md").is_file(), role)
        self.assertTrue((self.codex / "skills" / "pantheon-persona-orientation" / "SKILL.md").is_file())
        self.assertEqual(self.run_render("check")[0], 0)

    def test_check_fails_on_codex_drift(self):
        self.run_render("write")
        path = self.codex_skill("implementer")
        path.write_text(path.read_text(encoding="utf-8") + "\ndrift\n", encoding="utf-8")
        rc, err = self.run_render("check")
        self.assertEqual(rc, 2)
        self.assertIn(str(path), err)

    def test_check_fails_on_missing_codex_role(self):
        self.run_render("write")
        self.codex_skill("reviewer").unlink()
        rc, err = self.run_render("check")
        self.assertEqual(rc, 2)
        self.assertIn(skill_name("reviewer"), err)

    def test_check_fails_on_never_rendered_codex(self):
        self.assertEqual(self.run_render("check", "claude")[0], 2)  # claude side absent too
        self.run_render("write", "claude")
        self.assertEqual(self.run_render("check", "claude")[0], 0)
        self.assertEqual(self.run_render("check", "all")[0], 2)  # codex roles absent

    def test_claude_only_check_ignores_codex_drift(self):
        self.run_render("write")
        self.codex_skill("implementer").write_text("junk", encoding="utf-8")
        self.assertEqual(self.run_render("check", "claude")[0], 0)
        self.assertEqual(self.run_render("check", "codex")[0], 2)

    def test_codex_orphan_role_skill_is_flagged_and_pruned(self):
        self.run_render("write")
        orphan = self.codex / "skills" / "pantheon-role-retired"
        orphan.mkdir()
        (orphan / "SKILL.md").write_text(render.GENERATED_HEADER + "\n", encoding="utf-8")
        hand = self.codex / "skills" / "pantheon-role-handmade"
        hand.mkdir()
        (hand / "SKILL.md").write_text("hand written\n", encoding="utf-8")
        rc, err = self.run_render("check")
        self.assertEqual(rc, 2)
        self.assertIn("pantheon-role-retired", err)
        self.assertNotIn("pantheon-role-handmade", err)
        self.run_render("write")
        self.assertFalse(orphan.exists())
        self.assertTrue(hand.exists())

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_render("dry-run")[0], 0)
        self.assertFalse(any(self.codex.iterdir()))


class OverlaySeam(unittest.TestCase):
    OVERLAY = {
        "project": "demo",
        "description": "Use when working in the demo project.",
        "base": [{"extract": "inline", "body": "Demo project base rule."}],
        "roles": {"implementer": [{"extract": "inline", "body": "Demo implementer rule."}]},
    }

    def render_with(self, overlays):
        with mock.patch.object(render, "load_overlays", return_value=overlays):
            return render.render_persona(REPO_ROOT, ("claude", "codex"))[0]

    def test_no_overlay_files_shipped_means_no_overlay_skills(self):
        self.assertEqual(render.load_overlays(REPO_ROOT), [])

    def test_overlay_renders_one_skill_per_project_on_both_harnesses(self):
        artifacts = self.render_with([self.OVERLAY])
        for key in ("overlay:demo", "codex:overlay:demo"):
            fm, body = split_frontmatter(artifacts[key])
            self.assertEqual(fm["name"], "pantheon-overlay-demo")
            self.assertIn("Demo project base rule.", body)
            self.assertIn("Demo implementer rule.", body)
            self.assertIn("implementer", body)
        # role skills themselves are untouched by an overlay
        plain = self.render_with([])
        for role in populated_roles():
            self.assertEqual(artifacts[f"role:{role}"], plain[f"role:{role}"])

    def test_overlay_moves_the_codex_digest(self):
        plain = split_frontmatter(self.render_with([])["codex:base"])[0]["metadata"]["orientation-digest"]
        with_overlay = split_frontmatter(self.render_with([self.OVERLAY])["codex:base"])[0]["metadata"]["orientation-digest"]
        self.assertNotEqual(plain, with_overlay)

    def test_overlay_for_unknown_role_is_rejected(self):
        bad = {**self.OVERLAY, "roles": {"nonesuch": [{"extract": "inline", "body": "x"}]}}
        with self.assertRaises(ValueError):
            self.render_with([bad])

    def test_load_overlays_reads_yaml_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "tools" / "persona_orientation" / "overlays"
            d.mkdir(parents=True)
            (d / "demo.yaml").write_text(yaml.safe_dump(self.OVERLAY), encoding="utf-8")
            self.assertEqual(render.load_overlays(Path(tmp))[0]["project"], "demo")


class AgentTomlPointers(unittest.TestCase):
    """The explicit load pointer: description matching alone is too weak for a fresh-spawn proof."""

    def test_each_agent_toml_points_at_a_skill_that_renders(self):
        artifacts, _ = render.render_persona(REPO_ROOT, ("codex",))
        rendered = {split_frontmatter(t)[0]["name"] for t in artifacts.values()}
        for role in ("implementer", "reviewer"):
            data = tomllib.loads((AGENTS_DIR / f"{role}.toml").read_text(encoding="utf-8"))
            pointers = re.findall(r"pantheon-role-[a-z-]+", data["developer_instructions"])
            self.assertEqual(pointers, [skill_name(role)], role)
            self.assertIn(pointers[0], rendered)


if __name__ == "__main__":
    unittest.main()
