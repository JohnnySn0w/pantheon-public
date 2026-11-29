"""Read-only component Health1 provider seam."""

from __future__ import annotations

import time
import math
from pathlib import Path
from typing import Callable, Mapping, Protocol

import yaml

from tools.germinate.components import germination_engine_health as health_mapping
from tools.germinate.engine import invariant_digest


HEALTH1_PROPERTY_SIGNATURES = {
    "ContractRevision": "s",
    "Status": "s",
    "Subcomponents": "a{ss}",
    "Reasons": "a{ss}",
    "Revisions": "a{ss}",
    "InvariantListRef": "s",
}
HEALTH1_PROPERTIES = tuple(HEALTH1_PROPERTY_SIGNATURES)


class ObservationTimedOut(RuntimeError):
    pass


class ObservationDeadline:
    def __init__(self, timeout_s: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("observation timeout must be a finite positive number")
        self._clock = clock
        self._expires = clock() + timeout_s

    @property
    def expires_at(self) -> float:
        return self._expires

    def remaining(self) -> float:
        remaining = self._expires - self._clock()
        if remaining <= 0:
            raise ObservationTimedOut("component observation deadline expired")
        return remaining

    def checkpoint(self) -> None:
        self.remaining()


class HealthObservationAdapter(Protocol):
    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]: ...


class ComponentHealthProvider:
    def __init__(
        self,
        component_id: str,
        contract_path: Path,
        adapter: HealthObservationAdapter,
        verify: Callable[[Mapping[str, object], Mapping[str, object], str], Mapping[str, object]],
        *,
        timeout_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(component_id, str) or not component_id:
            raise ValueError("component id must be a non-empty string")
        if not callable(verify):
            raise TypeError("canonical verifier must be callable")
        try:
            body = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise ValueError(f"cannot read component contract: {exc}") from None
        component = body.get("component") if isinstance(body, dict) else None
        verify_leg = (component.get("legs") or {}).get("verify") if isinstance(component, dict) else None
        list_doc = invariant_digest.load_list(invariant_digest.list_path_for(contract_path))
        digest = invariant_digest.digest_of(list_doc)
        list_id = invariant_digest.list_id_of(list_doc)
        expected_ref = f"{list_id}@{digest}"
        if (
            not isinstance(component, dict)
            or component.get("id") != component_id
            or component.get("invariant_list_id") != list_id
            or component.get("invariant_list_digest") != digest
            or not isinstance(verify_leg, dict)
            or verify_leg.get("invariant_list_ref") != expected_ref
        ):
            raise ValueError("component contract verify binding does not match the invariant list")
        invariants = list_doc.get("invariants")
        if not isinstance(invariants, list) or not invariants:
            raise ValueError("component invariant list has no invariants")
        ids = [entry.get("id") if isinstance(entry, dict) else None for entry in invariants]
        if not all(isinstance(value, str) and value for value in ids) or len(ids) != len(set(ids)):
            raise ValueError("component invariant identifiers are malformed or duplicated")
        self._component_id = component_id
        self._list_doc = list_doc
        self._expected_ids = tuple(ids)
        self._invariant_list_ref = expected_ref
        self._adapter = adapter
        self._verify = verify
        self._timeout_s = timeout_s
        self._clock = clock

    @property
    def invariant_list_ref(self) -> str:
        return self._invariant_list_ref

    def _closed_unhealthy(self) -> dict[str, object]:
        ref = self._invariant_list_ref
        return {
            "ContractRevision": "pantheon-health/v1",
            "Status": "unhealthy",
            "Subcomponents": {"evaluation": "unhealthy"},
            "Reasons": {"evaluation": "invariant evaluation unavailable"},
            "Revisions": {"evaluation": ref},
            "InvariantListRef": ref,
        }

    def _validate_result(self, result: object) -> Mapping[str, object]:
        if not isinstance(result, Mapping) or not isinstance(result.get("results"), list):
            raise ValueError("canonical verifier result is malformed")
        rows = result["results"]
        state = result.get("state")
        if state not in {"ready", "degraded", "unhealthy"}:
            raise ValueError("canonical verifier state is malformed")
        ids = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("canonical verifier row is malformed")
            iid, status, detail = row.get("id"), row.get("status"), row.get("detail")
            if not isinstance(iid, str) or status not in {"pass", "fail", "vacuous", "alarm"} or not isinstance(detail, str):
                raise ValueError("canonical verifier row is malformed")
            ids.append(iid)
        if tuple(ids) != self._expected_ids or len(ids) != len(set(ids)):
            raise ValueError("canonical verifier result is incomplete, duplicated, unknown, or reordered")
        statuses = {row["status"] for row in rows}
        if state == "ready" and statuses - {"pass", "vacuous"}:
            raise ValueError("canonical verifier state contradicts its rows")
        if state == "degraded" and "fail" not in statuses:
            raise ValueError("canonical verifier state contradicts its rows")
        if state == "unhealthy" and not statuses & {"fail", "alarm"}:
            raise ValueError("canonical verifier state contradicts its rows")
        return result

    def properties(self) -> dict[str, object]:
        deadline = ObservationDeadline(self._timeout_s, clock=self._clock)
        try:
            observed = self._adapter.observe(deadline)
            deadline.checkpoint()
            result = self._validate_result(self._verify(self._list_doc, observed, "system"))
            deadline.checkpoint()
            snapshot = health_mapping.snapshot_from_verify(
                result,
                self._invariant_list_ref,
                component_id=self._component_id,
                canonical_state=result.get("state") if isinstance(result.get("state"), str) else None,
            )
            properties = health_mapping.health1_properties(snapshot, self._invariant_list_ref)
            if tuple(properties) != HEALTH1_PROPERTIES:
                raise ValueError("Health1 mapping returned an unexpected property set")
            return properties
        except Exception:
            return self._closed_unhealthy()
