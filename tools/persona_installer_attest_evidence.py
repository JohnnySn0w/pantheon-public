"""T-6736 (T-6167 F3): typed, value-free live-attest evidence and the pure judgement of it.

Pure: stdlib only, no I/O, no pin, no reader import. The READERS that observe a seat's real
credential-proxy grant and mailbox ACL live in ``tools/persona_installer_live_attest.py`` (DARK,
pinned per seat). This module is what ``persona_installer`` imports so it can interpret evidence
without importing the readers; a test forbids any production module importing the readers.

Evidence never carries a secret or seat free text. Per credential grant only
{cred, decision, issued_at, expires_at} is kept; the grant ``reason`` and ``request_id`` are dropped.

``judge_action`` maps evidence onto the two operator actions the installer used to settle by
operator self-attestation (a held capability):

  operator.mailbox-acl          attested -> satisfied (capability not needed)
                                gap / not-member / unobservable / wrong persona, account or hub -> refused
                                (ground truth outranks a held capability)
  operator.credential.<ref>     granted -> satisfied
                                not-granted / unmapped / absent -> capability-fallback (ORG-107 s4: leases
                                are just-in-time, so absence at install time is normal)
                                reader seat-mismatch / unobservable / wrong persona or account -> refused

Every other action, and an unconfigured reader, returns ``None``: the capability check is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

MAILBOX_STATUSES = ("attested", "gap", "not-member", "unobservable")
CRED_WIDE_STATUSES = ("observed", "seat-mismatch", "unobservable")
CRED_REF_STATUSES = ("granted", "not-granted", "unmapped")
#: Verified at source (credential_proxy.py: ``_new_grant(..., "auto"|"operator", ...)``).
GRANTING_DECISIONS = frozenset({"auto", "operator"})

MAILBOX_ACTION_ID = "operator.mailbox-acl"
CREDENTIAL_ACTION_PREFIX = "operator.credential."

VERDICT_SATISFIED = "satisfied"
VERDICT_REFUSED = "refused"
VERDICT_FALLBACK = "capability-fallback"

_MAX_TEXT = 200
_MAX_GAPS = 16
_DETAIL_GAPS = 8
_DETAIL_CHARS = 600


def _clip(text: str, limit: int = _MAX_TEXT) -> str:
    return text if len(text) <= limit else text[:limit]


@dataclass(frozen=True)
class MailboxAclEvidence:
    persona: str
    account: str
    hub: str
    status: str
    gaps: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona": self.persona,
            "account": self.account,
            "hub": self.hub,
            "status": self.status,
            "gaps": [_clip(g) for g in self.gaps[:_MAX_GAPS]],
            "detail": _clip(self.detail),
        }


@dataclass(frozen=True)
class GrantEvidence:
    """The ONLY grant fields kept. ``reason`` (seat free text) and ``request_id`` are dropped."""

    cred: str
    decision: str
    issued_at: str
    expires_at: str

    def to_dict(self) -> dict[str, str]:
        return {
            "cred": self.cred,
            "decision": self.decision,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class CredentialRefEvidence:
    ref_id: str
    status: str
    cred: str | None = None
    grants: tuple[GrantEvidence, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "status": self.status,
            "cred": self.cred,
            "grants": [g.to_dict() for g in self.grants],
        }


@dataclass(frozen=True)
class CredentialEvidence:
    persona: str
    account: str
    status: str
    refs: tuple[CredentialRefEvidence, ...] = ()
    detail: str = ""

    def ref(self, ref_id: str) -> CredentialRefEvidence | None:
        for item in self.refs:
            if item.ref_id == ref_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona": self.persona,
            "account": self.account,
            "status": self.status,
            "refs": [r.to_dict() for r in self.refs],
            "detail": _clip(self.detail),
        }


@dataclass(frozen=True)
class LiveAttestEvidence:
    mailbox: MailboxAclEvidence | None = None
    credential: CredentialEvidence | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mailbox": None if self.mailbox is None else self.mailbox.to_dict(),
            "credential": None if self.credential is None else self.credential.to_dict(),
        }


@dataclass(frozen=True)
class AttestVerdict:
    action_id: str
    target: str
    source: str
    status: str
    verdict: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "action_id": self.action_id,
            "source": self.source,
            "status": self.status,
            "verdict": self.verdict,
            "detail": _clip(self.detail, _DETAIL_CHARS),
        }


# --- credential classification (pure) ------------------------------------------------------------


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _grant_from(raw: Any) -> tuple[GrantEvidence, datetime, datetime] | None:
    """(evidence, issued_at, expires_at); a malformed grant entry is None and the caller fails the whole
    observation closed. A naive or unparseable issued_at/expires_at is malformed (``_parse_ts``)."""
    if not isinstance(raw, Mapping):
        return None
    cred, decision = raw.get("cred"), raw.get("decision")
    issued, expires = raw.get("issued_at"), raw.get("expires_at")
    if not all(isinstance(v, str) and 0 < len(v) <= _MAX_TEXT for v in (cred, decision, issued, expires)):
        return None
    issued_at, expires_at = _parse_ts(issued), _parse_ts(expires)
    if expires_at is None or issued_at is None:
        return None
    return GrantEvidence(cred, decision, issued, expires), issued_at, expires_at


def _unobservable_credentials(persona: str, account: str, detail: str) -> CredentialEvidence:
    return CredentialEvidence(persona, account, "unobservable", (), detail)


def whoami_refusal(
    *, persona: str, account: str, expected_seat: str, expected_uid: int, whoami: Any
) -> CredentialEvidence | None:
    """None when the proxy's whoami body names the expected seat AND the expected uid; otherwise the
    refusing evidence. Pure; shared by the classifier and the reader (which must not fetch grants on a refusal).

    A malformed body, a uid that is absent or not an int (bool is not an int here), or a malformed
    ``expected_uid`` (T-6793: the caller's own lookup must be a real int too), is ``unobservable`` (fail closed). A different seat or a different uid is ``seat-mismatch`` with no per-ref claims."""
    if not isinstance(expected_uid, int) or isinstance(expected_uid, bool):
        return _unobservable_credentials(persona, account, "expected uid malformed")
    if not isinstance(whoami, Mapping) or not isinstance(whoami.get("seat"), str):
        return _unobservable_credentials(persona, account, "whoami body malformed")
    if whoami["seat"] != expected_seat:
        return CredentialEvidence(persona, account, "seat-mismatch", (), "proxy seat differs from the expected seat")
    uid = whoami.get("uid")
    if not isinstance(uid, int) or isinstance(uid, bool):
        return _unobservable_credentials(persona, account, "whoami body malformed")
    if uid != expected_uid:
        return CredentialEvidence(persona, account, "seat-mismatch", (), "proxy uid differs from the account uid")
    return None


def classify_credentials(
    *,
    persona: str,
    account: str,
    expected_seat: str,
    expected_uid: int,
    whoami: Any,
    grants_doc: Any,
    ref_map: Mapping[str, str],
    ref_ids: Sequence[str],
    now: datetime,
) -> CredentialEvidence:
    """Classify per declared ref from the proxy's ``/v1/whoami`` and ``/v1/grants`` bodies. Pure.

    A malformed whoami or grants body (or any malformed grant entry) is ``unobservable``: fail closed.
    A whoami seat other than ``expected_seat``, or uid other than ``expected_uid`` (the account's real uid,
    looked up by the caller: this module does no I/O), is ``seat-mismatch`` with no per-ref claims.
    A grant is live only when its decision grants AND ``issued_at <= now < expires_at``: a grant issued
    in the future is not yet granted.
    """
    refusal = whoami_refusal(
        persona=persona, account=account, expected_seat=expected_seat, expected_uid=expected_uid, whoami=whoami
    )
    if refusal is not None:
        return refusal
    if now.tzinfo is None or now.utcoffset() is None:  # T-6793: never astimezone() a naive clock
        return _unobservable_credentials(persona, account, "clock not tz-aware")
    entries = grants_doc.get("grants") if isinstance(grants_doc, Mapping) else None
    if not isinstance(entries, list):
        return _unobservable_credentials(persona, account, "grants body malformed")
    grants: list[tuple[GrantEvidence, datetime, datetime]] = []
    for raw in entries:
        # T-6793 (D11): the real Grant.public() emits NO ``seat`` (the proxy filters per caller server-side), so an
        # absent key is accepted; a present key must be a str equal to the expected seat, else the whole
        # observation is unobservable (a contradicting entry is never trusted).
        if isinstance(raw, Mapping) and "seat" in raw and (
            not isinstance(raw["seat"], str) or raw["seat"] != expected_seat
        ):
            return _unobservable_credentials(persona, account, "grants body has an entry for a different seat")
        parsed = _grant_from(raw)
        if parsed is None:
            return _unobservable_credentials(persona, account, "grants body has a malformed entry")
        grants.append(parsed)
    now_utc = now.astimezone(timezone.utc)
    refs: list[CredentialRefEvidence] = []
    for ref_id in ref_ids:
        cred = ref_map.get(ref_id)
        if cred is None:
            refs.append(CredentialRefEvidence(ref_id, "unmapped"))
            continue
        matching = tuple((g, iss, exp) for g, iss, exp in grants if g.cred == cred)
        live = any(g.decision in GRANTING_DECISIONS and iss <= now_utc < exp for g, iss, exp in matching)
        refs.append(
            CredentialRefEvidence(
                ref_id, "granted" if live else "not-granted", cred, tuple(g for g, _i, _e in matching)
            )
        )
    return CredentialEvidence(persona, account, "observed", tuple(refs), "")


# --- judgement (pure) ------------------------------------------------------------------------------


def _mailbox_verdict(
    action_id: str, target: str, mailbox: MailboxAclEvidence, persona: str, account: str
) -> AttestVerdict:
    def verdict(kind: str, detail: str) -> AttestVerdict:
        return AttestVerdict(action_id, target, "mailbox-acl", mailbox.status, kind, detail)

    if (mailbox.persona, mailbox.account) != (persona, account):
        return verdict(VERDICT_REFUSED, "evidence is for a different persona or account")
    if mailbox.hub != target:
        return verdict(VERDICT_REFUSED, "evidence is for a different mailbox hub")
    if mailbox.status == "attested":
        return verdict(VERDICT_SATISFIED, "both ACL directions observed at effective rwx")
    detail = "; ".join(mailbox.gaps[:_DETAIL_GAPS]) or mailbox.detail
    return verdict(VERDICT_REFUSED, detail)


def _credential_verdict(
    action_id: str, target: str, cred: CredentialEvidence, persona: str, account: str
) -> AttestVerdict:
    def verdict(status: str, kind: str, detail: str) -> AttestVerdict:
        return AttestVerdict(action_id, target, "credential-proxy", status, kind, detail)

    if (cred.persona, cred.account) != (persona, account):
        return verdict(cred.status, VERDICT_REFUSED, "evidence is for a different persona or account")
    if cred.status != "observed":
        return verdict(cred.status, VERDICT_REFUSED, cred.detail or cred.status)
    ref = cred.ref(target)
    if ref is None:
        return verdict("not-observed", VERDICT_FALLBACK, "ref absent from the observation")
    if ref.status == "granted":
        return verdict("granted", VERDICT_SATISFIED, "an unexpired granting lease is live for the mapped cred")
    return verdict(ref.status, VERDICT_FALLBACK, "no live lease at install time; capability attestation applies")


def judge_action(
    action_id: str, target: str, evidence: LiveAttestEvidence, *, persona: str, account: str
) -> AttestVerdict | None:
    """The attest verdict for one operator action, or None when the action is not attest-governed
    (or its reader is not configured): the capability check is then unchanged."""
    if action_id == MAILBOX_ACTION_ID:
        if evidence.mailbox is None:
            return None
        return _mailbox_verdict(action_id, target, evidence.mailbox, persona, account)
    if action_id.startswith(CREDENTIAL_ACTION_PREFIX) and action_id == f"{CREDENTIAL_ACTION_PREFIX}{target}":
        if evidence.credential is None:
            return None
        return _credential_verdict(action_id, target, evidence.credential, persona, account)
    return None
