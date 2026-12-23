import pytest

from jbt.artifacts.attempt import (
    AttemptFailure,
    AttemptReport,
    decode_review_report,
)
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json


def test_safe_failure_report_has_distinct_attempt_and_input_lineage() -> None:
    value = {
        "schema_version": 4,
        "attempt_digest": "a" * 64,
        "selection": {
            "input_digest": "b" * 64,
            "journal_head": None,
            "uncommitted_sequences": [],
        },
        "evidence_digest": None,
        "generation_digest": None,
        "checks": [],
        "failure": {"code": "malformed", "location": "project"},
    }
    payload = encode_json(value, integer_strings=False)
    report = AttemptReport(
        "a" * 64,
        "b" * 64,
        None,
        (),
        [],
        None,
        None,
        AttemptFailure("malformed", "project"),
    )
    assert decode_review_report(payload) == report
    assert report.document() == value
    with pytest.raises(ContractError, match="artifact_document_encoding"):
        decode_review_report(payload + b"\n")
    for fields in (
        {"schema_version": 3},
        {"generation_digest": "c" * 64},
        {"failure": None},
    ):
        with pytest.raises(ContractError, match="artifact_schema"):
            decode_review_report(
                encode_json({**value, **fields}, integer_strings=False)
            )
