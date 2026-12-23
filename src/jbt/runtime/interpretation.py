"""Fold the selected decisions and project their financial interpretation."""

from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import TYPE_CHECKING

from jbt.artifacts.review_targets import write_target
from jbt.contracts.schemas.review import (
    REVIEW_CONTEXT_TABLES,
    REVIEW_PROVENANCE_KINDS,
)
from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.journal import DecisionStage, encode_entry, entry_digest
from jbt.domain.numbers import ExactDecimal
from jbt.model.booking.engine import book
from jbt.model.corrections import fold
from jbt.model.decision_merge import fold as merge_fold
from jbt.model.enrichment import enrich
from jbt.model.links import fold as link_fold
from jbt.model.proposals import proposals
from jbt.runtime.derivations import applied_derivations
from jbt.runtime.inventory import inventory_issues
from jbt.runtime.projection import project_resolution
from jbt.runtime.resolution import prepare

if TYPE_CHECKING:
    from jbt.domain.guards import GuardTarget
    from jbt.domain.ids import RecordId
    from jbt.domain.journal import JournalSelection
    from jbt.domain.rules import MatchValue
    from jbt.model.booking.engine import Book
    from jbt.model.findings import Finding
    from jbt.model.resolution import Resolution
    from jbt.model.review import Decision, Receipt
    from jbt.runtime.project import ExtractInput, Project


def _match_wire(value: MatchValue) -> object:
    match value:
        case ExactDecimal():
            return asdict(value)
        case date():
            return value.isoformat()
        case SemanticKey():
            return value.value
        case tuple():
            return list(value)
        case _:
            return value


def rule_evidence(resolution: Resolution) -> list[dict[str, object]]:
    """Project the actual fold, without re-evaluating predicates or policy."""
    postings: dict[RecordId, list[str]] = {}
    for event in resolution.events:
        for leg in event.legs:
            if leg.rule_basis is not None:
                postings.setdefault(leg.rule_basis, []).append(
                    child_id(event.identity, RecordKind.LEG, leg.key).value
                )
    return [
        {
            "txn_id": evaluation.event.value,
            "posting_id": evaluation.leg.value,
            "target_posting_ids": sorted(postings.get(evaluation.leg, ())),
            "rule_id": evaluation.rule.declaration.value,
            "rule_key": evaluation.rule.key.value,
            "eligible": evaluation.eligible,
            "matched": evaluation.matched,
            "predicates": [
                {
                    "field": result.predicate.field.value,
                    "operator": result.predicate.operator.value,
                    "value_type": result.predicate.kind.value,
                    "expected": [
                        _match_wire(value) for value in result.predicate.operands
                    ],
                    "observed": _match_wire(result.observed),
                    "matches": result.matches,
                }
                for result in evaluation.predicates
            ],
            "assignments": [
                {
                    "field": result.field.value,
                    "mode": result.field.mode.value,
                    "value": _match_wire(result.value),
                    "outcome": result.outcome.value,
                    "selected": result.selected,
                }
                for result in evaluation.assignments
            ],
        }
        for evaluation in resolution.rules
    ]


@dataclass(frozen=True, slots=True)
class Interpretation:
    """Projected rows and the native state needed by review and replay."""

    tables: dict[str, list[dict[str, object]]]
    book: Book
    tail: tuple[GuardTarget, ...]
    receipts: tuple[Receipt, ...]
    derivations: tuple[str, ...]

    def replay_outcomes(self) -> dict[str, object]:
        """Project just the financial diagnostics replay compares."""
        return {
            "schema_version": 1,
            "findings": [_finding(item) for item in self.book.resolution.findings],
            "guards": [_guard_outcome(receipt) for receipt in self.receipts],
        }

    def review_document(self, *, provisional: bool) -> dict[str, object]:
        """Render explanations and native boundaries only for retained review."""
        context = None
        if provisional:
            context = {name: self.tables[name] for name in REVIEW_CONTEXT_TABLES}
            context["provenance"] = [
                row
                for row in context["provenance"]
                if row["record_kind"] in REVIEW_PROVENANCE_KINDS
            ]
        resolution = self.book.resolution
        return {
            "schema_version": 1,
            "context": context,
            "findings": [_finding(item) for item in resolution.findings],
            "determinations": [
                {"record_id": item.identity.value, "status": item.status.value}
                for item in resolution.determinations
            ],
            "inventory_issues": inventory_issues(self.book),
            "review": {
                "tail": [write_target(target) for target in self.tail],
                "receipts": [_review_receipt(receipt) for receipt in self.receipts],
                "rules": rule_evidence(resolution),
                "proposals": [
                    proposal.document() for proposal in proposals(resolution)
                ],
            },
        }


def _finding(finding: Finding) -> dict[str, object]:
    return {
        "code": finding.code.value,
        "scope": finding.scope.value,
        "blocking": finding.blocking,
        "severity": finding.severity,
    }


def _guard_outcome(receipt: Receipt) -> dict[str, object]:
    evaluation = receipt.evaluation
    return {
        "entry_digest": entry_digest(receipt.entry),
        "outcome": evaluation.outcome.value,
        "expected_digest": evaluation.guard.expected_digest,
        "observed_digest": evaluation.observed_digest,
    }


def _review_receipt(receipt: Receipt) -> dict[str, object]:
    return {
        **_guard_outcome(receipt),
        "decision_key": receipt.entry.key.value,
        "expected": write_target(receipt.expected),
        "candidates": [write_target(target) for target in receipt.candidates],
        "restore": [
            {
                "entity_id": reference.entity.value,
                "table": reference.table.value,
                "key": list(reference.key),
                "candidates": [write_target(target) for target in candidates],
            }
            for reference, candidates in receipt.restore
        ],
    }


def interpret(
    project: Project,
    extracts: tuple[ExtractInput, ...],
    decisions: tuple[Decision, ...],
    journal: JournalSelection,
    documents: tuple[str, ...],
) -> Interpretation:
    """Fold in owning-stage order, preserving each decision's original position."""
    prepared = prepare(project, extracts)
    stages: dict[DecisionStage, list[Decision]] = {stage: [] for stage in DecisionStage}
    for decision in decisions:
        stages[decision.entry.kind.stage].append(decision)
    merged = merge_fold(prepared.inputs, tuple(stages[DecisionStage.MERGE]))
    enriched = fold(
        merged.inputs,
        enrich(merged.inputs, merged.resolution),
        tuple(stages[DecisionStage.ENRICH]),
    )
    linked = link_fold(
        merged.inputs,
        enriched.resolution,
        tuple(stages[DecisionStage.LINK]),
        documents,
    )
    booked = book(
        prepared.booking, linked.resolution, tuple(stages[DecisionStage.BOOK])
    )
    for entry in journal.committed_entries:
        prepared.rows.add(
            "declarations",
            {
                "declaration_id": entry.revision_id,
                "declaration_key": entry.key,
                "declaration_kind": entry.kind,
                "revision_digest": entry.revision_id,
                "document_path": f"journal/entries/{entry.sequence:019d}.json",
                "document_locator": f"journal:{entry.sequence}",
                "payload_json": encode_entry(entry).decode().strip(),
                "valid_from": None,
                "valid_to": None,
            },
            evidence=None,
        )
    return Interpretation(
        tables=project_resolution(replace(prepared, inputs=merged.inputs), booked),
        book=booked,
        tail=(*merged.tail, *linked.tail, *booked.review_targets),
        receipts=(
            *merged.receipts,
            *enriched.receipts,
            *linked.receipts,
            *booked.receipts,
        ),
        derivations=applied_derivations(pooled=bool(prepared.booking.pools)),
    )
