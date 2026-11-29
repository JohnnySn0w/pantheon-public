"""pantheon-health/v1 leg for the PersonaController1 emitter (T-5137, ORG-068 E10).

Reports one seat against the harness-manager invariant list
(`tools.germinate.components.harness_manager_verify`, ORG-080 A-6) in the
five-state shape (ready / degraded / unhealthy / not_configured / suppressed).
Pure leaf: never imports `tools.runtime_controller`; `tools.germinate` is imported
lazily so a controller with the flag off never loads it.

The verifier import is deliberately the canonical shared module, not a synthesized pinned-loader
scope: runtime_controller owns this standalone health leaf and does not load a germinate component
registration here. If that caller later moves behind component discovery, pass the discovered
pinned verifier through that boundary rather than constructing a second loader in this leaf.

DARK until provisioned, honestly: the direct registration fact is always sourced.
Defined ORG-099 HARD recorded probes can additionally come from a bounded,
Recovery-owned ``pantheon-persona-parity-facts/v1`` envelope. The envelope binds the
seat identity, current invariant list, current HARD axes, and carve-outs; every
outcome is timestamped and digest-bound. Raw evidence never crosses into the
controller. Missing, stale, malformed, mismatched, unmeasurable, or untrusted
evidence remains ``alarm`` ("could not ask").

Sources:
  * ORG-099/ticket-persona-registered -- the axis check is literally
    ``persona in AGENT_ROLE_MAP``; we evaluate the same expression.
  * The dynamic intersection of current HARD axes and ``machine_check: defined``
    ORG-099 recorded probes -- only from the authenticated envelope. Ambiguous
    probes, ORG-079, and ORG-080 remain deliberately alarming.

Evaluation failure yields Status ``degraded`` with reason "health leg evaluation
failed" and ``SecurityDrift=true``: absence of a successful security evaluation is
not evidence that drift is false. The nine base properties are computed elsewhere
and are unaffected. Provisioning the envelope directory and activating the leg are
separate operations.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
from typing import Any, Callable, Mapping

import yaml

#: Mirrors `tools.host_control.health.CONTRACT_REVISION`. Mirrored, not imported:
#: that module pulls persona_installer and friends into the controller. A test pins
#: the two together.
CONTRACT_REVISION = "pantheon-health/v1"
FAILED_REASON = "health leg evaluation failed"
_SOURCED_PERSONA_REGISTERED = "ORG-099/ticket-persona-registered"
PARITY_ENVELOPE_SCHEMA = "pantheon-persona-parity-facts/v1"
PARITY_ENVELOPE_PRODUCER = "recovery"
DEFAULT_FACTS_ROOT = Path("/var/lib/pantheon-health-facts/parity/v1")
AXES_PATH = Path(__file__).resolve().parent.parent / "sop/standard/seat-parity/axes.yaml"
CARVE_OUTS_PATH = AXES_PATH.with_name("carve-outs.yaml")
MAX_ENVELOPE_BYTES = 256 * 1024
MAX_ENVELOPE_OUTCOMES = 64
MAX_ENVELOPE_AGE = timedelta(hours=8)
MAX_FUTURE_SKEW = timedelta(minutes=5)
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ENVELOPE_KEYS = {
    "schema",
    "producer",
    "persona",
    "account",
    "role",
    "harness",
    "hard_axes_digest",
    "carve_outs_digest",
    "invariant_list_ref",
    "generated_at",
    "outcomes",
    "envelope_digest",
}
_OUTCOME_KEYS = {"axis_id", "verdict", "timestamp", "evidence_digest"}
_PARITY_VERDICTS = {
    "PASS",
    "FAIL",
    "UNMEASURABLE",
    "CARVE_OUT_VERIFIED",
    "CARVE_OUT_BROKEN",
}


class ParityEnvelopeError(ValueError):
    """An envelope cannot honestly source a parity fact."""


def _canonical_json_bytes(value: Any) -> bytes:
    def jsonable(item: Any) -> Any:
        if isinstance(item, (date, datetime)):
            return item.isoformat()
        if isinstance(item, dict):
            return {str(key): jsonable(child) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [jsonable(child) for child in item]
        return item

    return json.dumps(
        jsonable(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _load_yaml(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ParityEnvelopeError(f"{path}: expected a mapping")
    return value


def _hard_axes_document(axes_doc: Mapping[str, Any] | None = None) -> dict[str, Any]:
    doc = _load_yaml(AXES_PATH) if axes_doc is None else dict(axes_doc)
    axes = doc.get("axes")
    if not isinstance(axes, list):
        raise ParityEnvelopeError("axes manifest has no axes list")
    hard = [axis for axis in axes if isinstance(axis, dict) and axis.get("tier") == "HARD"]
    return {"axes": hard}


def eligible_parity_probe_ids(
    invariant_doc: Mapping[str, Any] | None = None,
    axes_doc: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Defined HARD ORG-099 probes eligible for the authenticated envelope."""
    if invariant_doc is None:
        from tools.germinate.components import harness_manager_verify as v

        invariant_doc = v.load_list()
    entries = invariant_doc.get("invariant_list", {}).get("invariants")
    if not isinstance(entries, list):
        raise ParityEnvelopeError("invariant list has no invariants")
    hard_ids = {
        f"ORG-099/{axis['axis_id']}"
        for axis in _hard_axes_document(axes_doc)["axes"]
        if isinstance(axis.get("axis_id"), str)
    }
    eligible = {
        entry["id"]
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("id") in hard_ids
        and entry.get("class") == "recorded-probe"
        and entry.get("machine_check") == "defined"
        and entry.get("id") != _SOURCED_PERSONA_REGISTERED
    }
    return tuple(sorted(eligible))


def parity_envelope_binding(persona: str, binding: Any) -> dict[str, str]:
    """The exact identity and contract fields both producer and reader bind."""
    hard_axes_digest = _digest(_hard_axes_document())
    carve_outs_digest = _digest(_load_yaml(CARVE_OUTS_PATH))
    return {
        "schema": PARITY_ENVELOPE_SCHEMA,
        "producer": PARITY_ENVELOPE_PRODUCER,
        "persona": persona,
        "account": str(binding.account),
        "role": str(binding.role),
        "harness": str(binding.selected_harness),
        "hard_axes_digest": hard_axes_digest,
        "carve_outs_digest": carve_outs_digest,
        "invariant_list_ref": invariant_list_ref(),
    }


def parity_envelope_digest(envelope: Mapping[str, Any]) -> str:
    """Digest of every envelope field except the digest field itself."""
    return _digest({key: value for key, value in envelope.items() if key != "envelope_digest"})


def parity_evidence_digest(evidence: str) -> str:
    """Bind a probe's evidence without exposing its text to a seat controller."""
    return _digest({"evidence": evidence})


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ParityEnvelopeError("timestamp must be a string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ParityEnvelopeError("timestamp is not ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ParityEnvelopeError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _trusted_producer_uid() -> int:
    try:
        return pwd.getpwnam("agent-recovery").pw_uid
    except KeyError as exc:
        raise ParityEnvelopeError("trusted parity producer account is absent") from exc


def _read_envelope_file(path: Path, trusted_uid: int) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ParityEnvelopeError("envelope must be a regular non-symlink file")
        if info.st_uid != trusted_uid:
            raise ParityEnvelopeError("envelope owner is not the trusted producer")
        if info.st_mode & 0o022:
            raise ParityEnvelopeError("envelope is group/other writable")
        if not 0 < info.st_size <= MAX_ENVELOPE_BYTES:
            raise ParityEnvelopeError("envelope size is outside the bound")
        chunks: list[bytes] = []
        remaining = MAX_ENVELOPE_BYTES + 1
        while remaining:
            chunk = os.read(fd, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise ParityEnvelopeError("envelope exceeds the read bound")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ParityEnvelopeError("envelope must be a JSON object")
    return value


def _validate_parity_envelope(
    envelope: Mapping[str, Any],
    *,
    persona: str,
    binding: Any,
    now: datetime,
) -> list[Mapping[str, Any]]:
    if set(envelope) != _ENVELOPE_KEYS:
        raise ParityEnvelopeError("envelope fields do not match the v1 schema")
    expected = parity_envelope_binding(persona, binding)
    if any(envelope.get(key) != value for key, value in expected.items()):
        raise ParityEnvelopeError("envelope binding does not match the current seat contract")
    digest = envelope.get("envelope_digest")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ParityEnvelopeError("envelope digest has the wrong shape")
    if digest != parity_envelope_digest(envelope):
        raise ParityEnvelopeError("envelope digest mismatch")
    if now.tzinfo is None:
        raise ParityEnvelopeError("reader clock must include a timezone")
    now = now.astimezone(timezone.utc)
    generated_at = _parse_timestamp(envelope.get("generated_at"))
    if generated_at > now + MAX_FUTURE_SKEW or now - generated_at > MAX_ENVELOPE_AGE:
        raise ParityEnvelopeError("envelope generation time is stale or in the future")
    outcomes = envelope.get("outcomes")
    if not isinstance(outcomes, list) or len(outcomes) > MAX_ENVELOPE_OUTCOMES:
        raise ParityEnvelopeError("outcome list is not bounded")
    eligible = set(eligible_parity_probe_ids())
    axis_ids: list[str] = []
    for outcome in outcomes:
        if not isinstance(outcome, dict) or set(outcome) != _OUTCOME_KEYS:
            raise ParityEnvelopeError("outcome fields do not match the v1 schema")
        axis_id = outcome.get("axis_id")
        if axis_id not in eligible:
            raise ParityEnvelopeError("outcome is not an eligible defined HARD probe")
        axis_ids.append(axis_id)
        if outcome.get("verdict") not in _PARITY_VERDICTS:
            raise ParityEnvelopeError("outcome verdict is outside parity vocabulary")
        evidence_digest = outcome.get("evidence_digest")
        if not isinstance(evidence_digest, str) or not _SHA256_RE.fullmatch(evidence_digest):
            raise ParityEnvelopeError("outcome evidence digest has the wrong shape")
        observed_at = _parse_timestamp(outcome.get("timestamp"))
        if observed_at > now + MAX_FUTURE_SKEW or now - observed_at > MAX_ENVELOPE_AGE:
            raise ParityEnvelopeError("oldest outcome is stale or an outcome is in the future")
    if axis_ids != sorted(set(axis_ids)):
        raise ParityEnvelopeError("outcomes must be unique and sorted by axis_id")
    return outcomes


def _envelope_facts(
    persona: str,
    binding: Any,
    *,
    facts_root: Path,
    now: datetime,
    trusted_uid: int | None,
) -> dict[str, dict[str, str]]:
    if binding is None or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", persona):
        return {}
    path = facts_root / f"{persona}.json"
    try:
        envelope = _read_envelope_file(path, _trusted_producer_uid() if trusted_uid is None else trusted_uid)
        outcomes = _validate_parity_envelope(envelope, persona=persona, binding=binding, now=now)
    except (FileNotFoundError, OSError, json.JSONDecodeError, ParityEnvelopeError):
        return {}
    verdict_map = {
        "PASS": "PASS",
        "FAIL": "FAIL",
        "CARVE_OUT_VERIFIED": "PASS",
        "CARVE_OUT_BROKEN": "FAIL",
    }
    return {
        outcome["axis_id"]: {"verdict": verdict_map[outcome["verdict"]]}
        for outcome in outcomes
        if outcome["verdict"] in verdict_map
    }


def invariant_list_ref() -> str:
    from tools.germinate.components import harness_manager_verify as v

    return f"{v.LIST_ID}@{v.list_digest()}"


def _load_binding(persona: str, manifest_path: Path | None = None) -> Any:
    """Primary PersonaBinding, or None when it cannot be loaded (no seat context)."""
    try:
        from tools import persona_bringup

        return persona_bringup.load_binding(manifest_path or persona_bringup.DEFAULT_MANIFEST, persona)
    except Exception:
        return None


def _is_muted(persona: str) -> bool:
    from tools import notify_policy

    return notify_policy.is_muted(persona)


def _default_role_map() -> Mapping[str, str]:
    from tools.agent_role_map import AGENT_ROLE_MAP

    return AGENT_ROLE_MAP


def _source_facts(
    persona: str,
    role_map: Mapping[str, str],
    binding: Any,
    *,
    facts_root: Path,
    now: datetime,
    trusted_uid: int | None,
) -> dict[str, dict[str, Any]]:
    facts: dict[str, dict[str, Any]] = {
        _SOURCED_PERSONA_REGISTERED: {"verdict": "PASS" if persona in role_map else "FAIL"},
    }
    facts.update(
        _envelope_facts(
            persona,
            binding,
            facts_root=facts_root,
            now=now,
            trusted_uid=trusted_uid,
        )
    )
    return facts


def build_observation(
    persona: str,
    binding: Any,
    *,
    role_map: Mapping[str, str] | None = None,
    muted_fn: Callable[[str], bool] | None = None,
    facts_root: Path = DEFAULT_FACTS_ROOT,
    now: datetime | None = None,
    trusted_uid: int | None = None,
) -> dict[str, Any]:
    """harness_manager_verify observation for this seat (see that module's docstring)."""
    observation: dict[str, Any] = {
        "facts": _source_facts(
            persona,
            _default_role_map() if role_map is None else role_map,
            binding,
            facts_root=facts_root,
            now=now or datetime.now(timezone.utc),
            trusted_uid=trusted_uid,
        ),
        "suppressed": (muted_fn or _is_muted)(persona) is True,
    }
    if binding is not None:
        observation["context"] = {
            "adapter": binding.selected_harness,
            "role": binding.role,
            "systemd_runtime": bool(os.environ.get("INVOCATION_ID")),
        }
    return observation


def _evaluate(observation: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from tools.germinate.components import harness_manager_verify as v

    results = v.evaluate(v.load_list(), observation)
    return results, v.rollup(results, observation)


def project(results: list[Mapping[str, Any]], rolled: Mapping[str, Any], ref: str) -> dict[str, Any]:
    subs: dict[str, str] = {}
    for r in results:
        if r["status"] == "pass":
            subs[r["id"]] = "ready"
        elif r["status"] == "vacuous":
            subs[r["id"]] = "not_configured"
        else:  # fail | alarm
            subs[r["id"]] = r["on_fail"]
    return {
        "ContractRevision": CONTRACT_REVISION,
        "Status": rolled["state"],
        "Subcomponents": subs,
        "Reasons": {str(k): str(v) for k, v in rolled["reasons"].items()},
        "Revisions": {"invariant_list": ref},
        "InvariantListRef": ref,
        "SecurityDrift": bool(rolled["security_drift"]),
    }


def _failed(ref: str) -> dict[str, Any]:
    return {
        "ContractRevision": CONTRACT_REVISION,
        "Status": "degraded",
        "Subcomponents": {},
        "Reasons": {"health-leg": FAILED_REASON},
        "Revisions": {},
        "InvariantListRef": ref,
        "SecurityDrift": True,
    }


def snapshot(
    persona: str,
    *,
    binding: Any = None,
    manifest_path: Path | None = None,
    role_map: Mapping[str, str] | None = None,
    muted_fn: Callable[[str], bool] | None = None,
    facts_root: Path = DEFAULT_FACTS_ROOT,
    now: datetime | None = None,
    trusted_uid: int | None = None,
) -> dict[str, Any]:
    """The seven appended PersonaController1 properties. Fresh on every call, never raises."""
    ref = ""
    try:
        ref = invariant_list_ref()
        if binding is None:
            binding = _load_binding(persona, manifest_path)
        observation = build_observation(
            persona,
            binding,
            role_map=role_map,
            muted_fn=muted_fn,
            facts_root=facts_root,
            now=now,
            trusted_uid=trusted_uid,
        )
        results, rolled = _evaluate(observation)
        return project(results, rolled, ref)
    except Exception:
        return _failed(ref)
