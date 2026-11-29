"""Shared immutable vocabulary for the simulated germination-engine handler."""

from __future__ import annotations

import hashlib
import json
import re

from tools.germinate.op_registry import ENGINE_KINDS

OP_KINDS = {}

NAME = "germination-engine"
LOCKS_KIND = "engine.component-locks.ensure"
GATES_KIND = "engine.gates-tree.ensure"
MARKER_KIND = "engine.postboot-marker.write"
LOCKS_DIR_TARGET = "locks:dir"
LOCKS_COMPONENT_PREFIX = "locks:component:"
GATES_TARGET = "gates:tree"
GATES_SUBTREE_PREFIX = "gates:subtree:"
MARKER_TARGET = "postboot:marker"
CONFIG_KIND = "engine.config-record.write"
CONFIG_TARGET = "config:record"
CONFIG_SCHEMA = "pantheon-germinate-engine-config/v1"
_CONFIG_KEYS = frozenset({"schema", "update_policy", "instance_id", "roster_sha256", "components_sha256"})
# Always retain health-relevant runs outside _RUNS_CAP. ROLLING_BACK is not a
# terminal problem state, but a stuck one is GE-12's subject and must never be
# truncated behind newer healthy runs.
_PROBLEM_STATES = frozenset({"HALTED", "PARKING_FAILED", "ROLLING_BACK", "ROLLBACK_INCOMPLETE"})
_RUNS_CAP = 64  # healthy runs reported (latest by run_id); every problem-state run is always reported
_BLOCKING_CAP = 16  # blocking other-component runs listed by observe (blocking_count is the true total)
_MODES_CAP = 2000  # run-state tree entries walked before the modes fact is marked truncated
REVISION_TARGET = "revision:record"
RETIRED = "retired"  # T5: the desired state of every remove-path op (same kinds, retire subjects)
_REVISION_DESIRED_KEYS = frozenset({"id", "unit_sha256", "state_schema_version", "staged_path"})
_STAGING_PREFIX = "/var/lib/germinate/engine/staging/"
_TARGET_KIND = {
    LOCKS_DIR_TARGET: LOCKS_KIND, GATES_TARGET: GATES_KIND, MARKER_TARGET: MARKER_KIND, CONFIG_TARGET: CONFIG_KIND,
    REVISION_TARGET: CONFIG_KIND,
}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


_HEX64 = re.compile(r"^[0-9a-f]{64}$")
