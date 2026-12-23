from copy import deepcopy

import pytest

from jbt.contracts.extraction import validate_extraction
from jbt.domain.identity import AcquiredAnchor, source_record_digest
from jbt.domain.ids import SemanticKey


def test_extraction_unknowns_are_not_fabricated_zeroes() -> None:
    extract: dict = {
        "schema_version": 3,
        "source_scope_id": "scope",
        "source_blob_digest": "a" * 64,
        "importer_id": "synthetic",
        "source_scope": {
            "sections": [
                {
                    "section_id": "account",
                    "source_class": "document",
                    "input_kind": "document",
                    "institution": None,
                    "source_account_identifier": None,
                    "stated_currency": None,
                    "cash_currencies": [],
                    "account_context": [],
                    "evidence_parts": [],
                    "revisions": [],
                }
            ]
        },
        "status_mappings": [],
        "records": [
            {
                "kind": "observation",
                "source_record_id": source_record_digest(
                    AcquiredAnchor(
                        "a" * 64,
                        SemanticKey("scope"),
                        SemanticKey("account"),
                        SemanticKey("row:1"),
                    )
                ),
                "source_section": "account",
                "record_locator": "row:1",
                "external_record_id": None,
                "event_key": "event",
                "source_account_identifier": None,
                "source_key_domain": None,
                "source_key": None,
                "source_correction": None,
                "payload": {
                    "subject_source_record_id": None,
                    "field_name": "source.status",
                    "observation_kind": "source_status",
                    "value_type": "text",
                    "decimal_value": None,
                    "text_value": "unmapped-token",
                    "date_value": None,
                    "commodity_token": None,
                },
            }
        ],
        "unsupported_content": [],
    }
    validate_extraction(extract)
    invalid = deepcopy(extract)
    invalid["records"][0]["payload"]["decimal_value"] = {
        "coefficient": "0",
        "scale": 0,
        "source_scale": None,
    }
    with pytest.raises(ValueError, match="observation_value"):
        validate_extraction(invalid)
