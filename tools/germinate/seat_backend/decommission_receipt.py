"""The verify-absent receipt of a seat decommission (T-6254, ORG-068 E4). PURE: no I/O.

The commit op of the live decommission handler re-observes the seat (units, tmux sessions,
quarantine sources and destinations), builds this receipt, and writes it only when the
verdict is ``absent``. A receipt is self-attested, not authenticated: ``validate`` therefore
requires fresh raw observations and re-derives every absence/value row before trusting it.

The receipt names paths only: the retained secrets are copied from the manifest as paths,
never read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from tools.germinate.components import harness_manager_remove as R

SCHEMA = "pantheon-decommission-verify-absent/v1"
FILE_NAME = "verify-absent.json"
VERDICT_ABSENT = "absent"
VERDICT_NOT_ABSENT = "not-absent"
_ISO_Z = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

FIELDS = (
    "schema", "persona", "account", "uid", "stamp", "quarantine_root", "host", "manifest_body_sha256",
    "plan_revision", "observed_at", "units", "sessions", "sources", "quarantined", "secrets_retained",
    "residue", "verdict", "receipt_sha256",
)


@dataclass(frozen=True)
class HostBinding:
    """The trusted host a decommission is bound to: who the host is and which placement revision."""

    host_id: str
    placement_revision: str


def receipt_path(root: str) -> str:
    return f"{root}/{FILE_NAME}"


def seal(body: Mapping[str, Any]) -> str:
    """The digest of the receipt body (every field except ``receipt_sha256``)."""

    return R.digest({k: v for k, v in body.items() if k != "receipt_sha256"})


def unit_absent(spec: Mapping[str, Any] | None) -> tuple[bool, str]:
    """No observation entry, or LoadState exactly not-found AND ActiveState exactly inactive."""

    if spec is None:
        return True, "not listed"
    load, active = spec.get("LoadState"), spec.get("ActiveState")
    return (load == "not-found" and active == "inactive"), f"LoadState {load!r} ActiveState {active!r}"


def build(
    *, manifest: Mapping[str, Any], binding: HostBinding, uid: int, observed_at: str,
    units: Mapping[str, Mapping[str, Any] | None], sessions_checked: Sequence[str],
    sessions_present: Sequence[str], sources_present: Mapping[str, bool],
    destinations: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """The receipt over RAW observations. ``destinations`` maps a destination path to its
    observed ``{"sha256", "bytes"}`` (sha256 None when nothing was there)."""

    unit_rows = []
    for name in sorted(units):
        absent, detail = unit_absent(units[name])
        unit_rows.append({"unit": name, "absent": absent, "detail": detail})
    session_rows = [{"session": s, "absent": s not in set(sessions_present)} for s in sorted(set(sessions_checked))]
    source_rows = [{"path": p, "absent": not sources_present.get(p, True)} for p in sorted(sources_present)]
    moved = []
    for entry in manifest.get("moves") or []:
        seen = destinations.get(entry["destination"]) or {}
        verified = seen.get("sha256") == entry["sha256"] and seen.get("bytes") == entry["bytes"]
        moved.append({"source": entry["source"], "destination": entry["destination"],
                      "sha256": seen.get("sha256"), "bytes": seen.get("bytes"), "verified": verified})
    absent = (all(r["absent"] for r in unit_rows + session_rows + source_rows)
              and all(r["verified"] for r in moved))
    body = {
        "schema": SCHEMA, "persona": manifest["persona"], "account": manifest["account"], "uid": uid,
        "stamp": manifest["stamp"], "quarantine_root": manifest["quarantine_root"],
        "host": {"host_id": binding.host_id, "placement_revision": binding.placement_revision},
        "manifest_body_sha256": R.digest(R.record_body(manifest)), "plan_revision": manifest["plan_revision"],
        "observed_at": observed_at, "units": unit_rows, "sessions": session_rows, "sources": source_rows,
        "quarantined": moved, "secrets_retained": list(manifest.get("secrets_retained") or []),
        "residue": {"routing": list(manifest.get("routing_residue") or []),
                    "cross_seat": list(manifest.get("cross_seat_residue") or []),
                    "root": list(manifest.get("root_residue") or [])},
        "verdict": VERDICT_ABSENT if absent else VERDICT_NOT_ABSENT,
    }
    body["receipt_sha256"] = seal(body)
    return body


def _rows_ok(rows, keys) -> bool:
    return isinstance(rows, list) and all(isinstance(r, dict) and set(r) == set(keys) for r in rows)


def validate(
    receipt: Any, manifest: Mapping[str, Any], binding: HostBinding, *, extra_units: Sequence[str],
    sessions: Sequence[str], uid: int, units: Mapping[str, Mapping[str, Any] | None],
    sessions_present: Sequence[str], sources_present: Mapping[str, bool],
    destinations: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Every problem found (an empty list means the receipt is the one the manifest and the
    binding and fresh observations call for). Nothing is trusted from the receipt itself. ``extra_units`` is the planned
    unit-gone set beyond the manifest's units and ``sessions`` the planned session-absent set (both
    from the commit op's postconditions): the rows must cover exactly those, so a dropped row cannot hide."""

    if not isinstance(receipt, dict):
        return ["receipt is not an object"]
    problems = []
    if set(receipt) != set(FIELDS):
        problems.append(f"fields differ: extra {sorted(set(receipt) - set(FIELDS))} missing {sorted(set(FIELDS) - set(receipt))}")
        return problems
    if receipt["schema"] != SCHEMA:
        problems.append(f"schema {receipt['schema']!r}")
    if receipt["receipt_sha256"] != seal(receipt):
        problems.append("receipt_sha256 does not match the body")
    for key in ("persona", "account", "stamp", "quarantine_root", "plan_revision"):
        if receipt[key] != manifest.get(key):
            problems.append(f"{key} differs from the manifest")
    if not isinstance(receipt["uid"], int) or isinstance(receipt["uid"], bool) or receipt["uid"] <= 0:
        problems.append("uid is not a positive integer")
    if receipt["host"] != {"host_id": binding.host_id, "placement_revision": binding.placement_revision}:
        problems.append("host differs from the trusted binding")
    if receipt["manifest_body_sha256"] != R.digest(R.record_body(manifest)):
        problems.append("manifest_body_sha256 differs from the manifest")
    if not (isinstance(receipt["observed_at"], str) and _ISO_Z.fullmatch(receipt["observed_at"])):
        problems.append("observed_at is not an ISO Z time")
    if not (_rows_ok(receipt["units"], ("unit", "absent", "detail")) and _rows_ok(receipt["sessions"], ("session", "absent"))
            and _rows_ok(receipt["sources"], ("path", "absent"))
            and _rows_ok(receipt["quarantined"], ("source", "destination", "sha256", "bytes", "verified"))):
        problems.append("a row list is malformed")
        return problems
    for rows, key in ((receipt["units"], "unit"), (receipt["sessions"], "session"), (receipt["sources"], "path")):
        if len({r[key] for r in rows}) != len(rows):
            problems.append(f"duplicate {key} row")
    want_units = {u.get("unit") for u in manifest.get("units") or [] if isinstance(u, dict)} | set(extra_units)
    if {r["unit"] for r in receipt["units"]} != want_units:
        problems.append("unit rows do not cover exactly the manifest units and the planned unit-gone set")
    if {r["session"] for r in receipt["sessions"]} != set(sessions):
        problems.append("session rows do not cover exactly the planned sessions")
    moves = manifest.get("moves") or []
    if sorted(r["path"] for r in receipt["sources"]) != sorted(m["source"] for m in moves):
        problems.append("sources differ from the manifest moves")
    by_source = {m["source"]: m for m in moves}
    for row in receipt["quarantined"]:
        planned = by_source.get(row["source"])
        if planned is None or planned["destination"] != row["destination"]:
            problems.append(f"quarantined {row['source']} is not a manifest move")
            continue
        if row["verified"] is not (row["sha256"] == planned["sha256"] and row["bytes"] == planned["bytes"]):
            problems.append(f"verified of {row['source']} contradicts its digest")
    if sorted(r["source"] for r in receipt["quarantined"]) != sorted(by_source):
        problems.append("quarantined differs from the manifest moves")
    if receipt["secrets_retained"] != list(manifest.get("secrets_retained") or []):
        problems.append("secrets_retained differs from the manifest")
    if receipt["residue"] != {"routing": list(manifest.get("routing_residue") or []),
                              "cross_seat": list(manifest.get("cross_seat_residue") or []),
                              "root": list(manifest.get("root_residue") or [])}:
        problems.append("residue differs from the manifest")
    rows_absent = (all(r["absent"] is True for r in receipt["units"] + receipt["sessions"] + receipt["sources"])
                   and all(r["verified"] is True for r in receipt["quarantined"]))
    want = VERDICT_ABSENT if rows_absent else VERDICT_NOT_ABSENT
    if receipt["verdict"] != want:
        problems.append(f"verdict {receipt['verdict']!r} contradicts the rows (want {want!r})")
    # A public digest detects corruption, not a same-seat rewrite. Rebuild every presence/value
    # row from fresh observations; a resealed forged ABSENT receipt must fail.
    expected = build(
        manifest=manifest, binding=binding, uid=uid,
        observed_at=receipt["observed_at"] if isinstance(receipt["observed_at"], str) else "",
        units=units, sessions_checked=sessions, sessions_present=sessions_present,
        sources_present=sources_present, destinations=destinations,
    )
    for key in ("uid", "units", "sessions", "sources", "quarantined", "verdict"):
        if receipt[key] != expected[key]:
            problems.append(f"{key} differs from the fresh observations")
    return problems
