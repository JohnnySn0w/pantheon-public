"""germination-engine self-health: the pure HealthSnapshot provider (T-5106 T3; ORG-081 D-11 b).

Turns the engine verify leg's invariants result (the ``invariants`` dict of ``Engine.verify``, produced by
``germination-engine_handlers.VERIFY`` over the SIMULATED observation) into the repo's existing health
vocabulary: a ``tools.host_control.health.HealthSnapshot`` (one ``SubcomponentHealth`` per GE invariant) and
the ``org.pantheon.Health1`` property dict an emitter would publish. It REUSES ``health.py`` (HealthSnapshot,
SubcomponentHealth, derive_overall, CONTRACT_REVISION, HEALTH_PROPERTIES) and edits nothing there.

Pure: stdlib, ``tools.host_control.health`` and the engine's digest oracle only. It imports no monitor, no
D-Bus, no clock and opens no host path; it only reads the contract and list files through
``invariant_digest.compute`` to name ``invariant_list_id@digest`` (the same recompute the verify leg does, S4).
There is NO emitter and NO live collector attachment here (T-6385): the Health1 property dict is what that
follow-up will publish, and the tests drive it through a fake reader at the simulated tier.

Mapping (ORG-099: an alarm is never a pass): pass -> ready, fail+degraded -> degraded, fail+failed -> unhealthy,
alarm -> unhealthy, vacuous -> not_configured; anything malformed -> one unhealthy ``evaluation`` subcomponent.
``health.py``'s ROSTERS are closed to broker/approval, so ``serialize_health`` is not used (widening it is out
of scope); ``health1_properties`` applies the same ASCII/length rules itself.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from tools.germinate.engine import invariant_digest
from tools.host_control.health import (
    CONTRACT_REVISION,
    HEALTH_PROPERTIES,
    HealthSnapshot,
    SubcomponentHealth,
    derive_overall,
)

COMPONENT_ID = "germination-engine"
LIST_ID = "org.pantheon.germination-engine/v1"
CONTRACT_PATH = Path(__file__).resolve().parent / "germination-engine.yaml"
EVALUATION = "evaluation"  # the one subcomponent a malformed or empty result collapses to
INVARIANT_LIST_REF_PROPERTY = "InvariantListRef"
PROPERTIES = (*HEALTH_PROPERTIES, INVARIANT_LIST_REF_PROPERTY)

_REASON_MAX, _REVISION_MAX, _NAME_MAX = 200, 128, 64
_MALFORMED_REASON = "invariant evaluation result missing or malformed: could not evaluate"


def invariant_list_ref(contract_path: Path | None = None) -> str:
    """``id@digest`` of the engine's invariant list, recomputed from the contract exactly as the verify leg does."""

    digest, list_id = invariant_digest.compute(contract_path or CONTRACT_PATH)
    return f"{list_id}@{digest}"


def _ascii(value: object, limit: int, fallback: str) -> str:
    """Printable ASCII, at most ``limit`` bytes; anything else is replaced, never raised on."""

    text = value if isinstance(value, str) else ""
    text = "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in text).strip()
    return (text or fallback)[:limit]


def _status(result: Mapping[str, Any], canonical_state: str | None = None) -> str:
    status = result.get("status")
    if status == "pass":
        return "ready"
    if status == "vacuous":
        return "not_configured"
    if status == "fail" and (result.get("severity") == "degraded" or canonical_state == "degraded"):
        return "degraded"
    return "unhealthy"  # failed, alarm, an unknown status or a missing severity: never a pass


def _malformed(ref: str, component_id: str = COMPONENT_ID) -> HealthSnapshot:
    sub = SubcomponentHealth(name=EVALUATION, status="unhealthy", reason=_MALFORMED_REASON, revision=_ascii(ref, _REVISION_MAX, "unknown"))
    return HealthSnapshot(service=component_id, contract_revision=CONTRACT_REVISION, status="unhealthy", subcomponents=(sub,))  # type: ignore[arg-type]


def snapshot_from_verify(
    invariants: object,
    ref: str | None = None,
    *,
    component_id: str = COMPONENT_ID,
    canonical_state: str | None = None,
) -> HealthSnapshot:
    """The HealthSnapshot of one verify ``invariants`` result. Never raises, never turns a doubt into a pass."""

    ref = ref or invariant_list_ref()
    results = invariants.get("results") if isinstance(invariants, Mapping) else None
    if not isinstance(results, list) or not results or not all(isinstance(r, Mapping) and isinstance(r.get("id"), str) and r["id"] for r in results):
        return _malformed(ref, component_id)
    subs = []
    for result in results:
        status = _status(result, canonical_state)
        reason = "" if status == "ready" else _ascii(result.get("detail"), _REASON_MAX, "no detail recorded")
        subs.append(SubcomponentHealth(name=_ascii(result["id"], _NAME_MAX, "unnamed"), status=status, reason=reason, revision=_ascii(ref, _REVISION_MAX, "unknown")))  # type: ignore[arg-type]
    return HealthSnapshot(service=component_id, contract_revision=CONTRACT_REVISION, status=derive_overall(subs), subcomponents=tuple(subs))  # type: ignore[arg-type]


def health1_properties(snapshot: HealthSnapshot, ref: str | None = None) -> dict[str, object]:
    """The ``org.pantheon.Health1`` properties plus ``InvariantListRef`` for ``snapshot``."""

    ref = ref or invariant_list_ref()
    subcomponents = {c.name: c.status for c in snapshot.subcomponents}
    reasons = {c.name: ("" if c.status == "ready" else _ascii(c.reason, _REASON_MAX, "no detail recorded")) for c in snapshot.subcomponents}
    revisions = {c.name: _ascii(c.revision, _REVISION_MAX, "unknown") for c in snapshot.subcomponents}
    return {
        "ContractRevision": snapshot.contract_revision,
        "Status": snapshot.status,
        "Subcomponents": subcomponents,
        "Reasons": reasons,
        "Revisions": revisions,
        INVARIANT_LIST_REF_PROPERTY: _ascii(ref, _REVISION_MAX, "unknown"),
    }
