"""The C3 bootstrap exemption (T-5106 T1; Orchestrator ruling Q1, 2026-11-09): dark, narrow, simulated only.

ORG-080 C3 makes the postboot marker the precondition of every verb. A cold host has no
marker, and the engine's own install is what lays down the lock dir, the gates tree and
the marker, so that one install needs a way past C3. This module is that way, and it is
deliberately the smallest thing that can work:

* ``BOOTSTRAP_EXEMPTIONS`` is a closed set holding exactly ONE tuple
  ``(leg, scope, component, context kind)`` = ``("install", "system", "germination-engine",
  "operator")``. Any other leg, scope, component or context (``--all`` included, since it
  names no component) is not in the set and is refused.
* The backend must be a ``SimulatedHostBackend``. There is no live flag, constant or handler
  anywhere: the CLI refuses ``--bootstrap`` under ``--live`` as a usage error, and a live
  bootstrap needs an operator-ratified ORG-080 amendment first (T-5106 Q1).
* The exemption forgives ONE C3 outcome: "postboot marker absent or stale"
  (``PostbootPreconditionUnmet``). A malformed marker, a compat-warning marker or an
  unreadable boot id (C4 ``PrimitiveUnavailable``) still refuses (``Engine.require_postboot``
  ``exempt_unmet``).
* Only ``plan`` and ``apply`` take the flag. ``rollback``, ``reconcile``, ``verify`` and
  ``status`` keep C3 unconditionally.

RESIDUAL (needs a ratified rollback path before any live use; T-6376 territory): because
``rollback`` is not exempt, a bootstrap run that HALTS on a host whose marker is still
unmet cannot be rolled back through the engine (``postboot-unmet``); it stays HALTED with
the claim held until postboot is met some other way. Widening the exemption to rollback
was refused (orchestrator ruling Q1, option A) because a rollback exemption is a second
C3 bypass with its own scope question. ``test_halted_bootstrap_rollback_is_postboot_unmet``
pins the behaviour.

Module globals are read at CALL time so the mutation tests can widen them and watch the
refusal matrix turn red.
"""

from __future__ import annotations

from typing import Any, Final

from tools.germinate.engine.backend import EVIDENCE_SCOPE, SimulatedHostBackend

ENGINE_COMPONENT: Final = "germination-engine"

#: (leg, scope, component, invocation-context kind): the whole exemption.
BOOTSTRAP_EXEMPTIONS: frozenset[tuple[str, str, str, str]] = frozenset(
    {("install", "system", ENGINE_COMPONENT, "operator")}
)


def backend_is_simulated(backend: Any) -> bool:
    """True only for the engine's own simulated backend (never a live or seat one)."""

    return isinstance(backend, SimulatedHostBackend) and getattr(backend, "evidence_scope", None) == EVIDENCE_SCOPE


def is_exempt(leg: str, scope: str, system: str | None, context_kind: str) -> bool:
    return (leg, scope, system, context_kind) in BOOTSTRAP_EXEMPTIONS


def refusal(*, leg: str, scope: str, system: str | None, context: Any, backend: Any) -> str | None:
    """None when this exact (leg, scope, component, context, backend) may use the exemption, else why not."""

    if not backend_is_simulated(backend):
        return "--bootstrap runs only against the simulated backend; there is no live bootstrap (T-5106 Q1)"
    kind = getattr(context, "kind", None)
    if not is_exempt(leg, scope, system, kind):
        want = sorted(BOOTSTRAP_EXEMPTIONS)
        return (
            f"--bootstrap admits only {want} (leg, scope, component, context); "
            f"got ({leg!r}, {scope!r}, {system!r}, {kind!r})"
        )
    return None
