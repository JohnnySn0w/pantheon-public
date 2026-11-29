"""credential-broker component planner (ORG-107, ORG-080 §2; T-5092 tranche GG, retargeted by T-6597).

An ADAPTER over the ORG-107 credential proxy (tools/credential_proxy.py) and OpenBao, which it
does not change. The planner reads only the executor-side observation
(``request["observed"]["credential-proxy-observation"]``): a metadata-only report of the proxy
unit and sockets, OpenBao's unit, listener and health, and the result of parsing the two
non-secret policy documents (never a credential value).

ADOPT-ONLY. No leg plans an op that touches credential material:

* ``plan_install`` is observe-and-attest (T-5947). Healthy, never attested -> ONE
  ``credential-broker.adopt-attest`` op whose ``desired`` is the evidence; attested and
  unchanged -> ``[]`` (closes SATISFIED); healthy drift (for example a changed credentials JSON)
  -> re-attest with the new digests; UNHEALTHY (any check failed) -> REFUSE, naming each failed
  check and the supervised install recipe, never attested or re-attested. An observation with
  ZERO credential references (an empty credentials set) also refuses: there is nothing to attest.
* ``plan_remove`` retires the engine's attestation record only.
* configure / update / repair are not declared (leg-not-declared).

The attestation op's ``owner`` is this component's own id (the component-label owner of
engine/privilege.py C5): the op touches no account, only the engine's attestation record.

Health follows Recovery's ORG-107 steward ruling: an idle socket-activated host (the proxy service
inactive, both socket units enabled and active) is healthy by design; a failed service refuses.

On a real host this refuses today: only the simulated handler exists, and nothing observes the
live proxy or OpenBao. Dependency satisfaction comes from run history, not the live host
(``_dependency_standing`` / ``select_install_standing``, T-5954): an attestation is point-in-time,
so dependency standing does not see later drift; ``verify`` reports it and a re-planned install
re-attests healthy drift.
"""

from __future__ import annotations

HANDLER = "credential-proxy-observation"
COMPONENT = "credential-broker"
OWNER = "credential-broker"  # the component-label owner (engine/privilege.py C5); equals COMPONENT, pinned in test_privilege_check
ATTEST_TARGET = "attestation:credential-broker"
EVIDENCE_KEYS = ("verify_rc", "report_sha256", "refs", "creds_sha256", "seats_sha256")
SUPERVISED = "the supervised D15 root leg: tools/credential_proxy.install-recipe.md"


class PlanRefused(RuntimeError):
    """The observed credential proxy and OpenBao state cannot be planned for."""


def _observed(request):
    observed = (request.get("observed") or {}).get(HANDLER)
    if not isinstance(observed, dict) or "verify" not in observed:
        raise PlanRefused(f"request carries no {HANDLER} observation")
    return observed


def _op(op_id, kind, precondition, desired, inverse, provenance):
    return {
        "operation_id": op_id,
        "layer": 1,
        "kind": kind,
        "target": ATTEST_TARGET,
        "precondition": precondition,
        "desired": desired,
        "inverse": inverse,
        "privilege": "seat",
        "owner": OWNER,
        "provenance": dict(provenance, planner="tools.credential_proxy.load_credentials + load_seats (wrapped, unchanged)"),
        "crash_contract": "write-ahead-inverse-durable",
        "side_effect_free": False,
    }


def _prior(obs):
    return {"attested_report_sha256": (obs["attestation"] or {}).get("report_sha256", "none")}


def plan_install(request):
    obs = _observed(request)
    if obs["verify"]["rc"] != 0:
        failed = [f"{c['check']}: {c['detail']}" for c in obs["verify"]["report"]["checks"] if not c["ok"]]
        raise PlanRefused(
            f"credential proxy / OpenBao not healthy ({' | '.join(failed)}); unhealthy evidence is never attested; "
            f"install is adopt-only: {SUPERVISED}"
        )
    if not obs["evidence"]["refs"]:
        raise PlanRefused(f"no credential references in the observed credentials JSON: nothing to attest; install is adopt-only: {SUPERVISED}")
    attested = obs["attestation"]
    evidence = {k: obs["evidence"][k] for k in EVIDENCE_KEYS}
    if attested is not None and all(attested.get(k) == evidence[k] for k in EVIDENCE_KEYS):
        return []
    return [_op(
        "adopt-attest-credential-broker", "credential-broker.adopt-attest", _prior(obs), evidence, _prior(obs),
        {"basis": "observed-legacy", "re_attest": "true" if attested else "false", "verify_report_sha256": evidence["report_sha256"]},
    )]


def plan_remove(request):
    obs = _observed(request)
    if obs["attestation"] is None:
        return []
    return [_op(
        "attest-retire-credential-broker", "credential-broker.attest-retire", _prior(obs),
        {"attested": "false"}, _prior(obs), {"basis": "engine attestation record only"},
    )]
