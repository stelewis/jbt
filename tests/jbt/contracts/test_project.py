import pytest

from jbt.contracts.project import validate_configuration, validate_registries


def test_registry_status_tokens_are_closed_by_evidenced_mapping() -> None:
    registries = {
        "schema_version": 1,
        "observation_fields": [
            {
                "field_name": "source.status",
                "value_type": "text",
                "units": "none",
                "payload_schema": None,
            },
            {
                "field_name": "source.sequence",
                "value_type": "decimal",
                "units": "ordinal",
                "payload_schema": None,
            },
        ],
        "status_mappings": [
            {
                "source_scope_id": "scope",
                "source_field": "source.status",
                "source_token": " PENDING ",
                "event_key": "event",
                "candidate_state": "pending",
            }
        ],
        "source_sequences": [],
        "coverage_bases": [],
        "field_registry": [],
    }
    validate_registries(registries)
    assert registries["status_mappings"][0]["source_token"] == " PENDING "  # noqa: S105
    registries["status_mappings"][0]["candidate_state"] = "unknown-default"
    with pytest.raises(ValueError, match="registries_schema"):
        validate_registries(registries)


def test_json_observation_registry_requires_closed_schema_id() -> None:
    registries = {
        "schema_version": 1,
        "observation_fields": [
            {
                "field_name": "broker.match",
                "value_type": "json_text",
                "units": "none",
                "payload_schema": None,
            }
        ],
        "status_mappings": [],
        "source_sequences": [],
        "coverage_bases": [],
        "field_registry": [],
    }
    with pytest.raises(ValueError, match="observation_payload_schema"):
        validate_registries(registries)
    registries["observation_fields"][0]["payload_schema"] = "broker-match-v1"
    validate_registries(registries)


def test_configuration_is_closed_and_commits_horizon() -> None:
    config = {
        "schema_version": 1,
        "as_of": "2026-01-01",
        "source_authority": [],
        "rendering": [],
        "outputs": [],
        "declaration_source_order": [],
    }
    validate_configuration(config, {})
    with pytest.raises(ValueError, match="configuration_schema"):
        validate_configuration({**config, "today": True}, {})


def test_source_authority_conflicts_only_within_overlapping_fact_scope() -> None:
    tables = {
        "accounts": [
            {"entity_id": "e", "account_id": "A"},
            {"entity_id": "e", "account_id": "B"},
        ],
        "source_records": [
            {"entity_id": "e", "source_record_id": "first"},
            {"entity_id": "e", "source_record_id": "second"},
        ],
    }

    def authority(account: str, source: str, start: str, end: str) -> dict:
        return {
            "account_id": account,
            "source_scope_id": source,
            "period_start": start,
            "period_end": end,
            "fact_kind": "movement",
            "coverage_basis_id": "settled-units",
            "mode": "confirming",
        }

    first = authority("A", "first", "2026-01-01", "2026-01-15")
    different_scope = authority("B", "second", "2026-01-15", "2026-01-31")
    config = {
        "schema_version": 1,
        "as_of": "2026-12-31",
        "source_authority": [first, different_scope],
        "rendering": [],
        "outputs": [],
        "declaration_source_order": [],
    }
    validate_configuration(config, tables)

    conflicting = authority("A", "second", "2026-01-14", "2026-01-31")
    with pytest.raises(ValueError, match="authority_conflict"):
        validate_configuration(
            {**config, "source_authority": [first, conflicting]}, tables
        )
    with pytest.raises(ValueError, match="authority_conflict"):
        validate_configuration(
            {**config, "source_authority": [first, {**first}]}, tables
        )

    contiguous = authority("A", "second", "2026-01-15", "2026-01-31")
    validate_configuration({**config, "source_authority": [first, contiguous]}, tables)
    parallel = {**first, "fact_kind": "balance", "coverage_basis_id": "available-units"}
    validate_configuration({**config, "source_authority": [first, parallel]}, tables)
