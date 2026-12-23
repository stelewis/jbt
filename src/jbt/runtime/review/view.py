"""Show a sealed attempt, or one of its records with lineage and receipts."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING

from jbt.artifacts.integrity import decode_document
from jbt.artifacts.review_targets import review_boundary, write_target
from jbt.contracts.schemas.review import (
    REVIEW_CONTEXT_TABLES,
    REVIEW_PROVENANCE_KINDS,
)
from jbt.contracts.values import document, nullable_text, objects, strings, text
from jbt.domain.canonical import encode_json
from jbt.runtime.inputs import read_selection
from jbt.runtime.review.boundary import BOOKING_TABLES, ReviewTable, select_target
from jbt.runtime.review.identity import (
    IDENTITY_FINDINGS,
    SourceOrigin,
    identity_candidates,
    source_claims,
)
from jbt.runtime.review.retained import load_review, selected_journal
from jbt.storage.retained import read_retained

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Set as AbstractSet
    from pathlib import Path

    from jbt.domain.canonical import JsonValue
    from jbt.domain.guards import GuardTarget
    from jbt.model.findings import FindingCode
    from jbt.runtime.review.identity import IdentityCandidate
    from jbt.runtime.review.retained import RetainedReview

type _Rows = tuple[dict[str, JsonValue], ...]


def show(root: Path, *, attempt: str, identifier: str | None) -> dict[str, object]:
    """Expose complete findings, lineage and receipts even for failed builds."""
    retained = load_review(root, attempt)
    if identifier is None:
        result = retained.report.document()
        del result["evidence_digest"]
        overview: dict[str, object] = {**result, "evidence": retained.evidence}
        candidates = _identity_review(root, retained)
        if candidates:
            overview["identity_candidates"] = [asdict(item) for item in candidates]
        return overview
    return _record(root, retained, attempt, identifier)


def _identity_review(
    root: Path, retained: RetainedReview
) -> tuple[IdentityCandidate, ...]:
    """Derive identity candidates from sealed evidence at read time."""
    evidence = retained.evidence
    if evidence is None:
        return ()
    codes = {code.value: code for code in IDENTITY_FINDINGS}
    findings: dict[str, FindingCode] = {
        text(item["scope"], "scope"): codes[text(item["code"], "code")]
        for item in objects(evidence["findings"], "findings")
        if item["blocking"] and item["code"] in codes
    }
    if not findings:
        return ()
    claims = source_claims(review_boundary(document(evidence["review"]), None))
    tables = retained.context(root, frozenset({"source_records", "declarations"}))
    account_names, commodity_names = _names(
        objects(tables["declarations"], "declarations")
    )
    return identity_candidates(
        claims,
        findings=findings,
        origins=_origins(root, retained, objects(tables["source_records"], "rows")),
        account_names=account_names,
        commodity_names=commodity_names,
    )


def _origins(
    root: Path, retained: RetainedReview, records: _Rows
) -> dict[str, SourceOrigin]:
    selection = read_selection(root, retained.report.input_digest)
    receipts: dict[tuple[str, str], list[str]] = {}
    for item in objects(selection["acquisitions"], "acquisitions"):
        if item["source_scope_id"] is not None:
            download = (
                text(item["source_scope_id"], "source_scope"),
                text(item["object_digest"], "object_digest"),
            )
            receipts.setdefault(download, []).append(
                text(item["retry_key"], "retry_key")
            )
    origins = {}
    for row in records:
        download = (
            text(row["source_scope_id"], "source_scope"),
            text(row["source_blob_digest"], "source_blob_digest"),
        )
        origins[text(row["source_record_id"], "source_record")] = SourceOrigin(
            download,
            nullable_text(row["source_key"], "source_key"),
            text(row["record_locator"], "record_locator"),
            tuple(sorted(receipts.get(download, ()))),
        )
    return origins


def _names(declarations: _Rows) -> tuple[dict[str, str], dict[str, str]]:
    payloads = [
        (
            text(row["declaration_kind"], "declaration_kind"),
            text(row["declaration_key"], "declaration_key"),
            document(
                decode_document(
                    text(row["payload_json"], "payload").encode(), "declaration"
                )
            ),
        )
        for row in declarations
        if row["declaration_kind"] in {"counterparty", "commodity"}
    ]
    # A working account is named by the issuer declared for it.
    accounts = {
        key.removesuffix(":issuer"): text(payload["name"], "name")
        for kind, key, payload in payloads
        if kind == "counterparty" and key.endswith(":issuer")
    }
    commodities = {
        text(payload["commodity_id"], "commodity"): text(payload["name"], "name")
        for kind, _, payload in payloads
        if kind == "commodity"
    }
    return accounts, commodities


def _record(
    root: Path, retained: RetainedReview, attempt: str, identifier: str
) -> dict[str, object]:
    evidence = retained.require_evidence()
    review = document(evidence["review"])
    boundary = review_boundary(review, None)
    candidates = select_target(
        tuple(
            target
            for target in boundary
            if target.reference.table.value != ReviewTable.LOT_SELECTIONS
        ),
        identifier,
    )
    identifier = str(candidates[0].reference.key[0])
    view: dict[str, object] = {
        "attempt_digest": attempt,
        "targets": [write_target(item) for item in candidates],
        "findings": evidence["findings"],
    }
    table = candidates[0].reference.table.value
    if table == ReviewTable.DOCUMENTS:
        return {**view, "review": review}
    if table in {ReviewTable.SOURCES, ReviewTable.STATEMENTS}:
        tables = retained.context(root, frozenset({"source_records", "statements"}))
        return {
            **view,
            "review": review,
            "source_records": _where(
                tables, "source_records", "source_record_id", {identifier}
            ),
            "statements": _where(tables, "statements", "statement_id", {identifier}),
        }
    return {
        **view,
        **_transaction(root, retained, evidence, boundary, candidates[0]),
    }


def _where(
    tables: Mapping[str, object],
    name: str,
    column: str,
    values: AbstractSet[object],
) -> list[dict[str, JsonValue]]:
    return [row for row in objects(tables[name], name) if row[column] in values]


def _transaction(
    root: Path,
    retained: RetainedReview,
    evidence: dict[str, object],
    boundary: tuple[GuardTarget, ...],
    target: GuardTarget,
) -> dict[str, object]:
    review = document(evidence["review"])
    identifier = str(target.reference.key[0])
    is_event = target.reference.table.value == ReviewTable.EVENTS
    tables = retained.context(
        root, REVIEW_CONTEXT_TABLES - {"categories", "statements"}
    )
    event = (
        identifier
        if is_event
        else next(str(field.value) for field in target.fields if field.name == "parent")
    )
    support = _where(tables, "event_support", "txn_id", {event})
    source_ids = {row["source_record_id"] for row in support}
    postings = _where(tables, "postings", "txn_id", {event})
    related = {event, *(text(row["posting_id"], "posting_id") for row in postings)}
    provenance = [
        row
        for row in _where(tables, "provenance", "record_id", _record_keys(related))
        if row["record_kind"] in REVIEW_PROVENANCE_KINDS
    ]
    source_keys = _record_keys(source_ids)
    declaration_ids = {
        row["evidence_id"]
        for row in provenance
        if row["evidence_kind"] == "declaration"
    }
    return {
        "inventory_issues": [
            row
            for row in objects(evidence["inventory_issues"], "inventory_issues")
            if row["event_id"] == event
        ],
        "booking_targets": [
            write_target(item)
            for item in boundary
            if item.reference.table.value in BOOKING_TABLES
            and any(
                field.name == "parent" and field.value == event for field in item.fields
            )
        ],
        "review": {
            **review,
            "rules": [
                row
                for row in objects(review["rules"], "rules")
                if row["txn_id"] == event
                and (
                    is_event
                    or identifier in strings(row["target_posting_ids"], "rule_targets")
                )
            ],
        },
        "event_support": support,
        "source_records": _where(
            tables, "source_records", "source_record_id", source_ids
        ),
        "observations": [
            row
            for row in objects(tables["observations"], "observations")
            if row["source_record_id"] in source_ids or row["record_id"] in source_keys
        ],
        "transactions": _where(tables, "transactions", "txn_id", {event}),
        "postings": postings,
        "event_times": _where(tables, "event_times", "record_id", related),
        **_journal(root, retained),
        "provenance": provenance,
        "declarations": _where(
            tables, "declarations", "declaration_id", declaration_ids
        ),
    }


def _record_keys(identifiers: AbstractSet[object]) -> set[object]:
    return {
        encode_json([key], integer_strings=False).decode().strip()
        for key in identifiers
    }


def _journal(root: Path, retained: RetainedReview) -> dict[str, object]:
    selected = selected_journal(root, retained.report)
    entries = [
        (digest, decode_document(read_retained(root, digest), "journal.entry"))
        for digest in strings(selected.get("headers"), "headers")
    ]
    return {
        "journal_entries": [entry for _, entry in entries],
        "journal_bodies": {
            digest: decode_document(
                read_retained(root, text(entry["payload_digest"], "payload_digest")),
                "decision.body",
            )
            for digest, entry in entries
            if entry["payload_digest"] is not None
        },
    }
