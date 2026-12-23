from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.model_checks import projected_model_checks
from tests.jbt.runtime.test_table_checks import transfer_tables

from jbt.artifacts.integrity import byte_digest
from jbt.checks.results import CheckKind
from jbt.contracts.primitives import ContractError
from jbt.contracts.schemas.engine import validate_document
from jbt.contracts.schemas.publication import checks_artifact_schema
from jbt.domain.canonical import encode_json
from jbt.domain.decisions import (
    DecisionKind,
    OrderBody,
    ReviewBasisRef,
    structural_references,
)
from jbt.domain.guards import GuardTarget
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.journal import (
    JournalEntry,
    JournalOperation,
    entry_digest,
)
from jbt.domain.review import compound_target
from jbt.extraction import ExtractionContext
from jbt.importers.ofx import importer
from jbt.model.review import Decision
from jbt.runtime.build import _validate_order_edges
from jbt.runtime.gating import authorize_outputs, check_findings, check_policy
from jbt.runtime.project import (
    ExtractInput,
    SourceSelection,
    read_project,
    selected_extracts,
)

if TYPE_CHECKING:
    from jbt.observations.wire import BoundExtraction


def test_order_edges_cannot_swap_authenticated_declaration_ids() -> None:
    entity = EntityId("invented-owner")
    review = ReviewBasisRef("a" * 64, "b" * 64)
    target = RecordId(entity, RecordKind.STEP, "c" * 64)
    decisions: list[Decision] = []
    edges: list[dict[str, object]] = []
    for sequence, key in enumerate(("1", "2"), start=1):
        body = OrderBody(
            entity, review, RecordId(entity, RecordKind.STEP, key * 64), target
        )
        entry = JournalEntry(
            sequence,
            entry_digest(decisions[-1].entry) if decisions else None,
            entity,
            SemanticKey(f"order-{key}"),
            DecisionKind.ORDER,
            JournalOperation.RECORD,
            None,
            review.attempt_digest,
            "Synthetic ordering evidence",
            key * 64,
        )
        decisions.append(
            Decision(
                entry,
                body,
                compound_target(
                    tuple(
                        GuardTarget(ref, (), active=True)
                        for ref in structural_references(body)
                    )
                ),
            )
        )
        edges.append(
            {
                "before_step_id": body.before.value,
                "after_step_id": body.after.value,
                "constraint_kind": "decision",
                "declaration_id": entry.revision_id.value,
            }
        )
    _validate_order_edges(edges, tuple(decisions))
    edges[0]["declaration_id"], edges[1]["declaration_id"] = (
        edges[1]["declaration_id"],
        edges[0]["declaration_id"],
    )
    with pytest.raises(ContractError, match="ordering_decision_endpoints"):
        _validate_order_edges(edges, tuple(decisions))


def test_configured_check_requires_actual_pass_not_stage_execution(
    project_document: dict,
) -> None:
    project_document["configuration"]["outputs"] = [
        {"sink": "tabular", "required_checks": ["coverage"]}
    ]
    project = read_project(project_document)
    configuration = project.configuration
    with pytest.raises(ContractError, match="required_check_missing"):
        authorize_outputs(project, configuration, [])
    checks: list[dict[str, object]] = [
        {"check_id": kind, "check_kind": kind, "status": "not_evaluable"}
        for kind in check_policy(configuration)
    ]
    with pytest.raises(ContractError, match="required_check_failed"):
        authorize_outputs(project, configuration, checks)
    checks[0]["status"] = "pass"
    authorize_outputs(project, configuration, checks)


def test_receipt_sections_filter_before_union() -> None:
    raw = (
        Path(__file__).parents[1] / "importers" / "fixtures_synthetic" / "bank-card.ofx"
    ).read_bytes()
    first = importer.extract(raw, ExtractionContext("feed", byte_digest(raw), "ofx"))
    bank, card = (row["section_id"] for row in first["source_scope"]["sections"])
    card_record = next(row for row in first["records"] if row["source_section"] == card)
    other = b"\n".join((raw, b""))
    second = importer.extract(
        other, ExtractionContext("feed", byte_digest(other), "ofx")
    )
    first["unsupported_content"] = [
        {
            "source_section": card,
            "record_locator": card_record["record_locator"],
            "event_family": "test",
            "reason": "unqualified",
        }
    ]
    first, second = (
        encode_json(extract, integer_strings=False) for extract in (first, second)
    )
    a = SourceSelection("first", (bank,))
    b = SourceSelection("second", (card,))
    bank_extract = ExtractInput.from_bytes(a, first)
    selected_a, selected_b = selected_extracts(
        (bank_extract, ExtractInput.from_bytes(b, second))
    )
    assert [_sections(d) for d in (selected_a, selected_b)] == [{bank}, {card}]
    assert not selected_a.extraction.unsupported
    assert not selected_b.extraction.unsupported
    (union,) = selected_extracts((bank_extract, ExtractInput.from_bytes(b, first)))
    assert _sections(union) == {bank, card}
    assert union.extraction.unsupported
    assert not bank_extract.selected().extraction.unsupported
    with pytest.raises(ContractError, match="source_section_missing"):
        ExtractInput.from_bytes(SourceSelection("missing", ("unknown",)), first)


def _sections(bound: BoundExtraction) -> set[str]:
    return {record.section.section_id for record in bound.extraction.records}


def test_transfer_findings_preserve_posting_scope_not_source_evidence(
    project_document: dict,
) -> None:
    project = read_project(project_document)
    check = projected_model_checks(transfer_tables(), frozenset(), {})[0]
    (result,) = check_findings(project, (check,))
    assert result["evidence"] == []
    assert result["scope"] == [
        {"table": "postings", "key": [key.value]} for key in check.evidence
    ]
    validate_document(
        {"schema_version": 1, "checks": [result]}, checks_artifact_schema()
    )


@pytest.mark.parametrize("status", ["fail", "not_evaluable"])
@pytest.mark.parametrize(
    ("kind", "code"),
    [
        (CheckKind.TRANSFER, "transfer_conservation_failed"),
        (CheckKind.LIFECYCLE, "account_lifecycle_failed"),
        (CheckKind.COMMUTATIVITY, "commutativity_failed"),
    ],
)
def test_financial_invariants_cannot_be_waived_by_output_policy(
    project_document: dict,
    status: str,
    kind: CheckKind,
    code: str,
) -> None:
    project_document["configuration"]["outputs"] = [
        {"sink": "tabular", "required_checks": []}
    ]
    project = read_project(project_document)
    with pytest.raises(ContractError, match=code):
        authorize_outputs(
            project,
            project.configuration,
            [
                {
                    "check_id": "transfer",
                    "check_kind": kind.value,
                    "status": status,
                }
            ],
        )
