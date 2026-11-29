"""T-6577 E1: `registry validate --external-unresolved=warn`, the CI-only downgrade of ONE finding.

Only "external pinned row cannot be resolved: no resolver configured" may become a warning. A pin
mismatch, a missing pin and every other finding stay errors; the default stays fail-closed.
"""

from __future__ import annotations

import yaml

from tools.germinate import cli
from tools.germinate.registry import validate as V
from tools.germinate.registry.tests import fixtures as F

DIGEST = "sha256:" + "a" * 64


def _doc(revision: str = F.REVISION) -> dict:
    return F.doc(
        F.component(
            id="comp-a",
            contract={"repo": "echo-prismatic", "module": "pantheon-component.yaml", "digest": DIGEST, "repo_revision": revision},
        )
    )


def _pin(root, revision: str | None = F.REVISION) -> None:
    row = {"name": "echo-prismatic"}
    if revision is not None:
        row["revision"] = revision
    (root / "repos.yaml").write_text(yaml.safe_dump({"repos": [row]}), encoding="utf-8")


def _msgs(findings, level=V.ERROR) -> str:
    return "\n".join(str(f) for f in findings if f.level == level)


def test_default_stays_fail_closed(tmp_path):
    _pin(tmp_path)
    assert "no resolver is configured" in _msgs(V.check_contracts(_doc(), tmp_path))


def test_warn_mode_downgrades_only_the_unresolved_finding(tmp_path):
    _pin(tmp_path)
    findings = V.check_contracts(_doc(), tmp_path, None, external_unresolved="warn")
    assert _msgs(findings) == ""
    warned = _msgs(findings, V.WARNING)
    assert "comp-a" in warned and V.UNRESOLVED_MARK in warned


def test_warn_mode_keeps_a_pin_mismatch_an_error(tmp_path):
    _pin(tmp_path, "c" * 40)
    assert "!= repos.yaml pin" in _msgs(V.check_contracts(_doc(), tmp_path, None, external_unresolved="warn"))


def test_warn_mode_keeps_a_missing_pin_an_error(tmp_path):
    _pin(tmp_path, None)
    assert "no revision pin" in _msgs(V.check_contracts(_doc(), tmp_path, None, external_unresolved="warn"))


def test_warn_mode_keeps_a_malformed_revision_an_error(tmp_path):
    _pin(tmp_path)
    findings = V.validate_document(_doc("not-a-sha"))
    assert "40-hex" in _msgs(findings)


def _run(argv, capsys):
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def _repo(tmp_path):
    root = F.make_repo(tmp_path, _doc())
    _pin(root)
    return root


def test_flag_refuses_outside_github_actions(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    rc, _, err = _run(["registry", "validate", "--repo-root", str(_repo(tmp_path)), "--external-unresolved=warn"], capsys)
    assert rc != 0 and "GITHUB_ACTIONS" in err


def test_flag_refuses_when_github_actions_is_not_true(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    rc, _, err = _run(["registry", "validate", "--repo-root", str(_repo(tmp_path)), "--external-unresolved=warn"], capsys)
    assert rc != 0 and "GITHUB_ACTIONS" in err


def test_flag_in_ci_exits_0_and_emits_warning_and_notice(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    rc, out, _ = _run(["registry", "validate", "--repo-root", str(_repo(tmp_path)), "--external-unresolved=warn"], capsys)
    assert rc == 0
    lines = out.splitlines()
    warnings = [x for x in lines if x.startswith("::warning")]
    assert len(warnings) == 1
    assert "comp-a" in warnings[0] and "unverified in CI: seat --resolve-external is the proof" in warnings[0]
    notices = [x for x in lines if x.startswith("::notice")]
    assert len(notices) == 1 and "--resolve-external" in notices[0] and "PR body" in notices[0]


def test_default_cli_still_fails_closed_in_ci(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    rc, _, err = _run(["registry", "validate", "--repo-root", str(_repo(tmp_path))], capsys)
    assert rc == 1 and "no resolver is configured" in err


def test_flag_in_ci_with_mismatched_pin_still_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    root = _repo(tmp_path)
    _pin(root, "c" * 40)
    rc, _, err = _run(["registry", "validate", "--repo-root", str(root), "--external-unresolved=warn"], capsys)
    assert rc == 1 and "!= repos.yaml pin" in err
