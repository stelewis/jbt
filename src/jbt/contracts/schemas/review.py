"""Review evidence and reports, available with or without publication."""

from jbt.contracts.catalog import tabular_schema
from jbt.contracts.schemas.fragments import (
    DRAFT,
    array,
    closed,
    document,
    enum,
    fields,
    isolated,
    list_of,
    nullable,
    ref,
    shape,
)
from jbt.contracts.schemas.journal import journal_head_schema
from jbt.contracts.schemas.publication import publication_definitions

REVIEW_CONTEXT_TABLES = frozenset(
    {
        "categories",
        "declarations",
        "event_support",
        "event_times",
        "observations",
        "postings",
        "provenance",
        "source_records",
        "statements",
        "transactions",
    }
)
REVIEW_PROVENANCE_KINDS = frozenset({"transactions", "postings"})
REVIEW_REPORT_VERSION = 4
_GUARD_OUTCOME = "applied/missing/ambiguous/inactive/changed"
_REVIEW_TABLES = (
    "review_events/review_legs/review_sources/review_statements/"
    "review_merge/review_documents/review_steps/review_lot_selections"
)


def _findings() -> dict:
    return array(shape("code:ID scope:ID blocking:B severity:info/warning/error"))


@isolated
def outcomes_artifact_schema() -> dict:
    """Describe the findings and guard results compared in financial replay."""
    return document(
        publication_definitions(),
        {
            "schema_version": {"const": 1},
            "findings": _findings(),
            "guards": array(
                shape(
                    f"entry_digest:Digest outcome:{_GUARD_OUTCOME} "
                    "expected_digest:Digest observed_digest:Digest?"
                )
            ),
        },
    )


def _column(column: dict) -> dict:
    kind = column["kind"]
    if kind in {"string", "list"}:
        meaning = column["text_semantics"]
        text = {"type": "string", "text_semantics": meaning}
        if meaning == "identifier":
            text.update(format="identifier", minLength=1)
        definition = {**list_of(text), "uniqueItems": True} if kind == "list" else text
    elif kind == "date":
        definition = {"type": "string", "format": "date"}
    else:
        definition = {"type": kind}
    if "enum" in column:
        definition["enum"] = column["enum"]
    return nullable(definition) if column["nullable"] else definition


def _context() -> dict:
    """The complete rows of the tables a reviewer can inspect."""
    tables = {
        table["name"]: list_of(
            closed({column["name"]: _column(column) for column in table["columns"]})
        )
        for table in tabular_schema()["tables"]
        if table["name"] in REVIEW_CONTEXT_TABLES
    }
    provenance = tables["provenance"]["items"]["properties"]["record_kind"]
    provenance["enum"] = sorted(REVIEW_PROVENANCE_KINDS)
    return closed(tables)


@isolated
def review_artifact_schema() -> dict:
    """Describe review evidence and the context available without publication."""
    inventory_issue = closed(
        {
            **fields(
                "code:ID event_id:ID posting_id:ID position_id:ID "
                "requested_units:N policy_declaration_id:ID blocking:B"
            ),
            "candidates": array(
                {
                    "oneOf": [
                        shape(
                            "lot_id:ID available_units:N "
                            "acquisition_date:D? broker_lot_id:S?"
                        ),
                        shape("pool_id:ID available_units:N"),
                    ]
                }
            ),
        }
    )
    return document(
        publication_definitions(),
        {
            "schema_version": {"const": 1},
            "context": nullable(_context()),
            "findings": _findings(),
            "determinations": list_of(shape("record_id:ID status:resolved/blocked")),
            "inventory_issues": list_of(inventory_issue),
            "review": _review_details(),
        },
    )


def _review_target(**extra: dict) -> dict:
    """A native review row identified by table and single-part key."""
    return {
        "entity_id": ref("ID"),
        "table": enum(_REVIEW_TABLES),
        "key": {"type": "array", "items": ref("ID"), "minItems": 1, "maxItems": 1},
        **extra,
    }


def _target() -> dict:
    value = {
        "type": ["string", "integer", "boolean", "array", "null"],
        "items": {"type": "string"},
    }
    return closed(
        _review_target(
            active={"type": "boolean"},
            fields=array(
                closed(
                    {
                        "name": ref("ID"),
                        "kind": enum("string/integer/boolean/date/list"),
                        "nullable": {"type": "boolean"},
                        "value": value,
                    }
                )
            ),
        )
    )


def _proposals() -> dict:
    return {
        "oneOf": [
            closed(
                {
                    **fields(
                        "proposal_id:Digest mode:key_family/occurrence "
                        "canonical:Digest members:L reason:S"
                    ),
                    "kind": {"const": "identity"},
                }
            ),
            closed(
                {
                    **fields("proposal_id:Digest commodity:ID reason:S"),
                    "kind": {"const": "transfer"},
                    **{
                        side: {
                            **array(ref("Digest"), minimum=1),
                            "uniqueItems": True,
                        }
                        for side in ("outgoing", "incoming")
                    },
                }
            ),
        ]
    }


def _rule_observation() -> dict:
    """What each standing rule compared and assigned on one posting."""
    value = nullable(
        {
            "anyOf": [
                {"type": "string"},
                {"type": "integer"},
                {"type": "boolean"},
                closed(
                    {
                        "coefficient": {"type": "string"},
                        "scale": {"type": "integer"},
                        "source_scale": nullable({"type": "integer"}),
                    }
                ),
                array({"type": "string"}),
            ]
        }
    )
    predicate = closed(
        {
            "field": ref("ID"),
            "operator": enum("equals/in/contains"),
            "value_type": enum("string/identifier/date/decimal/integer/boolean/list"),
            "expected": array(value, minimum=1),
            "observed": value,
            "matches": {"type": "boolean"},
        }
    )
    assignment = closed(
        {
            "field": ref("ID"),
            "mode": enum("first/union"),
            "value": value,
            "outcome": enum("applied/shadowed/redundant"),
            "selected": {"type": "boolean"},
        }
    )
    return closed(
        {
            "txn_id": ref("ID"),
            "posting_id": ref("ID"),
            "target_posting_ids": {**array(ref("ID")), "uniqueItems": True},
            "rule_id": ref("ID"),
            "rule_key": ref("ID"),
            "eligible": {"type": "boolean"},
            "matched": {"type": "boolean"},
            "predicates": array(predicate),
            "assignments": array(assignment),
        }
    )


def _review_details() -> dict:
    """Describe native boundaries, applicability and rule observations."""
    target = _target()
    receipt = closed(
        {
            "decision_key": ref("ID"),
            "entry_digest": ref("Digest"),
            "expected": target,
            "candidates": array(target),
            "restore": array(closed(_review_target(candidates=array(target)))),
            "outcome": enum(_GUARD_OUTCOME),
            "expected_digest": ref("Digest"),
            "observed_digest": nullable(ref("Digest")),
        }
    )
    return closed(
        {
            "tail": array(target),
            "proposals": array(_proposals()),
            "receipts": array(receipt),
            "rules": array(_rule_observation()),
        }
    )


@isolated
def review_report_schema() -> dict:
    """Seal attempt lineage independently of financial output publication."""
    head = journal_head_schema()
    definitions = publication_definitions()
    names = "Check CheckValue RecordRef EvidenceRef ID S I B D L N Digest"
    selection = closed(
        {
            "input_digest": ref("Digest"),
            "journal_head": nullable(
                {k: v for k, v in head.items() if k not in {"$defs", "$schema"}}
            ),
            "uncommitted_sequences": array({"type": "integer", "minimum": 1}),
        }
    )
    return {
        "$schema": DRAFT,
        "$defs": {name: definitions[name] for name in names.split()},
        **closed(
            {
                "schema_version": {"type": "integer", "const": REVIEW_REPORT_VERSION},
                "attempt_digest": ref("Digest"),
                "selection": selection,
                "evidence_digest": nullable(ref("Digest")),
                "generation_digest": nullable(ref("Digest")),
                "checks": array(ref("Check")),
                "failure": nullable(shape("code:ID location:S")),
            }
        ),
        "if": {"properties": {"failure": {"type": "null"}}},
        "then": {
            "properties": {
                "evidence_digest": ref("Digest"),
                "generation_digest": ref("Digest"),
            }
        },
        "else": {"properties": {"generation_digest": {"type": "null"}}},
    }
