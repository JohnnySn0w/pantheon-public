"""T-5949 LOW-3: the pantheon-receipt/v1 ``authority`` key arrived under an unchanged schema (T-5233).

A receipt written before that has no ``authority`` key; it is read as legacy-null, explicitly. The
schema is NOT bumped: adding a key a reader may default is backward compatible, and the only
consumer (validate_body) is tolerant here.
"""

from __future__ import annotations

import pytest

from tools.germinate.engine import receipts as R
from tools.persona_installer import MutationRecord, OperationEvidence


def _body(**kw):
    sig = dict(
        run_id="r", op_id="op-a", component="comp-a", leg="install", crash_contract=None, plan_digest="sha256:p",
        contract_digest="sha256:c", op_registry_digest="sha256:o", evidence_scope="sim",
        mutation=MutationRecord(operation_id="op-a", kind="mkdir", target="/x", before={}, after_fingerprint="f", changed=True, owner="o"),
        evidence=OperationEvidence(operation_id="op-a", layer=1, kind="mkdir", ok=True, detail="d"),
    )
    sig.update(kw)
    return R.build_body(**sig)


AUTH = {"gate_id": "g", "scope": "system", "authority_record_id": "a" * 64}


def test_a_current_body_validates_with_null_or_a_populated_authority():
    for authority in (None, AUTH):
        body = _body(authority=authority)
        R.validate_body(body)
        assert R.body_authority(body) == authority


def test_a_legacy_body_without_the_authority_key_validates_and_reads_as_null():
    legacy = _body()
    del legacy["authority"]
    R.validate_body(legacy)
    assert R.body_authority(legacy) is None
    assert legacy["schema"] == R.SCHEMA == "pantheon-receipt/v1"  # not bumped


@pytest.mark.parametrize("drop", ["run_id", "mutation", "evidence", "schema"])
def test_any_other_missing_key_still_refuses(drop):
    body = _body()
    del body[drop]
    with pytest.raises(R.ReceiptError):
        R.validate_body(body)


def test_an_unknown_extra_key_or_a_malformed_authority_still_refuses():
    body = _body()
    body["surprise"] = 1
    with pytest.raises(R.ReceiptError):
        R.validate_body(body)
    bad = _body()
    bad["authority"] = {"gate_id": "g"}
    with pytest.raises(R.ReceiptError):
        R.validate_body(bad)
    with pytest.raises(R.ReceiptError):
        R.body_authority(bad)
