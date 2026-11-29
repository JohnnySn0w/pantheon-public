"""T-6566: planner source closure is a distinct, load-time-verified pin."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tools.germinate.engine import handlers_digest as HD
from tools.germinate.engine import planner_digest as PD

PKG = "tools.germinate.components"


def _write(directory: Path, name: str, source: str) -> Path:
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(source, encoding="utf-8")
    return path


def _canonical(version: str, sources: dict[str, bytes]) -> str:
    lines = [version] + [f"{hashlib.sha256(sources[name]).hexdigest()}  {name}" for name in sorted(sources)]
    return "sha256:" + hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


def test_planner_digest_has_its_own_domain_and_shared_transitive_closure(tmp_path):
    directory = tmp_path / "components"
    planner = _write(directory, "comp-a.py", f"from {PKG} import comp_a_helper\n")
    helper = _write(directory, "comp_a_helper.py", f"from {PKG}.comp_a_leaf import VALUE\n")
    leaf = _write(directory, "comp_a_leaf.py", "VALUE = 1\n")
    pinned = PD.compute(planner)
    sources = {p.name: p.read_bytes() for p in (planner, helper, leaf)}
    assert pinned.files == tuple(sorted(sources))
    assert pinned.digest == _canonical("pantheon-planner-digest/v1", sources)
    assert pinned.entry_source == planner.read_bytes()

    # The closure engine is shared, but domain separation makes the same bytes a different pin.
    handlers = _write(directory, "comp-a_handlers.py", planner.read_text(encoding="utf-8"))
    assert HD.compute(handlers).digest != pinned.digest


def test_planner_edit_and_component_local_helper_edit_both_move_the_pin(tmp_path):
    directory = tmp_path / "components"
    planner = _write(directory, "comp-a.py", f"from {PKG} import comp_a_helper\nX = 1\n")
    helper = _write(directory, "comp_a_helper.py", "VALUE = 1\n")
    first = PD.compute(planner).digest
    planner.write_text(planner.read_text() + "Y = 2\n", encoding="utf-8")
    second = PD.compute(planner).digest
    helper.write_text("VALUE = 2\n", encoding="utf-8")
    assert len({first, second, PD.compute(planner).digest}) == 3


def test_planner_refusals_name_the_planner_domain_without_changing_handlers_errors(tmp_path):
    directory = tmp_path / "components"
    planner = _write(directory, "comp-a.py", "import importlib\n")
    handlers = _write(directory, "comp-a_handlers.py", "import importlib\n")
    with pytest.raises(PD.PlannerDigestError, match="planner pin refuses"):
        PD.compute(planner)
    with pytest.raises(HD.HandlersDigestError, match="handlers pin refuses"):
        HD.compute(handlers)


def test_handlers_v1_bytes_remain_byte_identical_after_the_shared_engine_refactor(tmp_path):
    directory = tmp_path / "components"
    entry = _write(directory, "comp-a_handlers.py", f"from {PKG} import comp_a_helper\n")
    helper = _write(directory, "comp_a_helper.py", "VALUE = 1\n")
    sources = {p.name: p.read_bytes() for p in (entry, helper)}
    assert HD.compute(entry).digest == _canonical("pantheon-handlers-digest/v1", sources)
