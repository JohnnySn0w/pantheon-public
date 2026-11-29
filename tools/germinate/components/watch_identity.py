"""Authoritative watch install identity from durable germinate run state."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from tools.germinate.engine.run_state import RunStore, select_install_standing

COMPONENT = "watch"
KIND = "watch.adopt-attest"
TARGET = "watch:legacy-install"
REPORT_SCHEMA = "org.pantheon.watch-decommission/v1"
REPORT_NAME = "watch-decommission-report.json"


class IdentityRefused(RuntimeError):
    pass


def _sha(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def _attestation(plan: Mapping[str, Any], record: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        operations = plan["node"]["operations"]
        receipts = {row["op_id"] for row in record["receipts"]}
    except (KeyError, TypeError):
        raise IdentityRefused("install plan/record has no readable operations or receipts") from None
    if not isinstance(operations, list):
        raise IdentityRefused("install plan operations are not a list")
    matches = [op for op in operations if isinstance(op, dict) and op.get("kind") == KIND and op.get("target") == TARGET]
    if len(matches) != 1:
        return None
    op = matches[0]
    if op.get("operation_id") not in receipts or not isinstance(op.get("desired"), dict):
        return None
    return dict(op["desired"])


@dataclass(frozen=True)
class InstallIdentity:
    run_id: str
    attestation_sha256: str
    attestation: Mapping[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "attestation_sha256": self.attestation_sha256,
            "attestation": dict(self.attestation),
        }


def current_install_identity(
    run_state_root: Path,
    *,
    instance: str,
    scope: str = "system",
    current_attestation: Mapping[str, Any] | None = None,
    applying_remove_op_id: str | None = None,
) -> InstallIdentity:
    """Return the newest real attesting install, or refuse closed."""

    store = RunStore(Path(run_state_root))
    selected: dict[str, Any] = {}

    def attests(plan: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
        value = _attestation(plan, record)
        if value is None:
            return False
        selected.clear()
        selected.update(value)
        return True

    try:
        standing = select_install_standing(
            store, instance=instance, component=COMPONENT, scope=scope, attests=attests,
            applying_remove_op_id=applying_remove_op_id,
        )
    except Exception as exc:
        raise IdentityRefused(f"watch install run state is unreadable: {exc}") from None
    if standing.status != "ok" or standing.run is None or standing.plan is None or standing.record is None:
        raise IdentityRefused(standing.detail or "no current watch install identity")
    exact = _attestation(standing.plan, standing.record)
    if exact is None:
        raise IdentityRefused("selected install does not contain one receipted watch install attestation")
    if current_attestation is not None and dict(current_attestation) != exact:
        raise IdentityRefused("current install attestation differs from the attesting install plan")
    return InstallIdentity(standing.run.run_id, _sha(exact), exact)


def report_path(run_state_root: Path) -> Path:
    return Path(run_state_root) / REPORT_NAME
