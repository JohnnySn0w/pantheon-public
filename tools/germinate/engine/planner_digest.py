"""The planner-digest oracle (T-6566): pin planner code separately from handlers.

Canonical form is ``pantheon-planner-digest/v1`` over the planner entry file and
the same transitive component-local import closure used by ``handlers_digest``.
The shared closure engine lives there so the two domains cannot silently drift.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from tools.germinate.engine.handlers_digest import compute_component_sources

VERSION = "pantheon-planner-digest/v1"


class PlannerDigestError(ValueError):
    """The planner module (or a helper it imports) cannot be pinned."""


@dataclass(frozen=True)
class PlannerDigest:
    digest: str
    entry_source: bytes
    files: tuple[str, ...]
    sources: Mapping[str, bytes] = field(default_factory=dict, compare=False)


def compute(planner_path: Path) -> PlannerDigest:
    """Digest ``planner_path`` and its component-local import closure."""

    result = compute_component_sources(
        planner_path,
        version=VERSION,
        noun="planner",
        error_type=PlannerDigestError,
    )
    return PlannerDigest(result.digest, result.entry_source, result.files, result.sources)
