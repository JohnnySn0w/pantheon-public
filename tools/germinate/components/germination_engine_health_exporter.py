"""Dark simulated germination-engine Health1 exporter seam (T-6385).

This module composes the existing read-only provider, D-Bus core/object, and
the simulated engine observation.  It deliberately has no live backend path:
the systemd template remains disabled until T-6376/T-3296 clear the A-5 gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Mapping

from tools.germinate.components import germination_engine_health as health
from tools.germinate.components import health1_dbus
from tools.germinate.components.health1_provider import ComponentHealthProvider, ObservationDeadline
from tools.germinate.op_registry import ENGINE_KINDS

COMPONENT_ID = "germination-engine"
OBJECT_PATH = "/org/pantheon/GerminationEngine1/Health"
BUS_NAME = "org.pantheon.GerminationEngine1"


class SimulatedEngineObservationAdapter:
    """Effect-incapable adapter over a simulated backend's observation API."""

    def __init__(self, backend) -> None:
        self._backend = backend

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        deadline.checkpoint()
        observed = self._backend.observe(COMPONENT_ID, "system", frozenset(ENGINE_KINDS))
        deadline.checkpoint()
        if not isinstance(observed, Mapping) or not isinstance(observed.get(COMPONENT_ID), Mapping):
            raise ValueError("simulated engine observation is unavailable")
        return observed


def provider(backend, verify: Callable[[Mapping[str, object], Mapping[str, object], str], Mapping[str, object]],
             *, contract_path: Path | None = None) -> ComponentHealthProvider:
    """Build the canonical provider from a simulated backend and VERIFY callable."""

    return ComponentHealthProvider(
        COMPONENT_ID,
        contract_path or health.CONTRACT_PATH,
        SimulatedEngineObservationAdapter(backend),
        verify,
    )


def object_for_simulated(connection, backend, verify, *, monitor_uids: frozenset[int]) -> object:
    """Construct the D-Bus object; caller owns the private bus and name lease."""

    # ComponentHealth1Object exists only when python-dbus is importable; resolve it at call time.
    return health1_dbus.ComponentHealth1Object(
        connection,
        object_path=OBJECT_PATH,
        provider=provider(backend, verify),
        monitor_uids=monitor_uids,
    )


def main() -> int:
    """Fail closed when a host unit is invoked before the live gate is ratified."""

    raise SystemExit("germination-engine Health1 live exporter is gated by T-6376/T-3296; use the simulated seam")


if __name__ == "__main__":
    main()
