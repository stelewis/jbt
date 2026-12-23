"""Journal custody records and the closed reviewed decision bodies."""

from jbt.contracts.schemas.fragments import (
    DRAFT,
    INT64_MAX,
    array,
    closed,
    common_definitions,
    conditional,
    decision_kind,
    document,
    enum,
    fields,
    isolated,
    nullable,
    ref,
    shape,
)


def _sealed_digest() -> dict:
    return {**common_definitions()["Digest"], "minLength": 64, "maxLength": 64}


@isolated
def journal_entry_schema() -> dict:
    """Describe immutable custody metadata for a retained decision body."""
    definitions = common_definitions()
    digest = ref("Digest")
    schema = document(
        {
            "ID": definitions["ID"],
            "S": definitions["S"],
            "Digest": _sealed_digest(),
        },
        {
            "schema_version": {"type": "integer", "const": 1},
            "sequence": {"type": "integer", "minimum": 1, "maximum": INT64_MAX},
            "previous_entry_digest": nullable(digest),
            "entity_id": ref("ID"),
            "declaration_key": ref("ID"),
            "kind": decision_kind(),
            "operation": enum("record/supersede/retract"),
            "prior_entry_digest": nullable(digest),
            "reviewed_attempt_digest": digest,
            "reason": {**ref("S"), "minLength": 1},
            "payload_digest": nullable(digest),
        },
    )
    null = {"type": "null"}
    schema["allOf"] = [
        conditional(
            {"sequence": {"const": 1}},
            {"previous_entry_digest": null},
            {"previous_entry_digest": digest},
        ),
        conditional(
            {"operation": {"const": "record"}},
            {"prior_entry_digest": null},
            {"prior_entry_digest": digest},
        ),
        conditional(
            {"operation": {"const": "retract"}},
            {"payload_digest": null},
            {"payload_digest": digest},
        ),
    ]
    return schema


@isolated
def journal_head_schema() -> dict:
    """Describe an empty journal or its exact committed sequence and digest."""
    digest = _sealed_digest()
    return {
        "$schema": DRAFT,
        **closed(
            {
                "schema_version": {"type": "integer", "const": 1},
                "sequence": {"type": "integer", "minimum": 0, "maximum": INT64_MAX},
                "entry_digest": nullable(digest),
            }
        ),
        **conditional(
            {"sequence": {"const": 0}},
            {"entry_digest": {"type": "null"}},
            {"entry_digest": digest},
        ),
    }


def _assignment(kind: str, properties: dict) -> dict:
    return closed({"kind": {"const": kind}, **properties})


def _body(kind: str, properties: dict) -> dict:
    return closed(
        {
            "schema_version": {"type": "integer", "const": 1},
            "kind": {"const": kind},
            **fields("entity_id:ID review:ReviewBasisRef"),
            **properties,
        }
    )


def _digests(*, minimum: int = 0, unique: bool) -> dict:
    schema = array(ref("Digest"), minimum=minimum)
    if unique:
        schema["uniqueItems"] = True
    return schema


def _assign(event_assignments: list[dict], leg_assignments: list[dict]) -> dict:
    """Event targets take event assignments; leg targets take leg ones."""
    return {
        **_body(
            "assign",
            {
                "target": ref("TargetRef"),
                "assignments": array(ref("Assignment"), minimum=1),
            },
        ),
        "if": {"properties": {"target": {"required": ["event_id"]}}},
        "then": {
            "properties": {"assignments": {"items": {"oneOf": event_assignments}}}
        },
        "else": {"properties": {"assignments": {"items": {"oneOf": leg_assignments}}}},
    }


def _decision_definitions(assignments: list[dict]) -> dict:
    common = common_definitions()
    return {
        **{name: common[name] for name in ("S", "ID", "D", "L", "Digest", "N", "TL")},
        "ReviewBasisRef": shape("attempt_digest:Digest basis_digest:Digest"),
        "EventRef": shape("entity_id:ID event_id:Digest"),
        "LegRef": shape("entity_id:ID leg_id:Digest"),
        "TargetRef": {"oneOf": [ref("EventRef"), ref("LegRef")]},
        "DateRole": enum("authorized/traded/posted/settled/value"),
        "LegDate": {
            **closed(
                {
                    "mode": enum("inherit/value/unknown"),
                    "value": nullable(ref("D")),
                }
            ),
            **conditional(
                {"mode": {"const": "value"}},
                {"value": ref("D")},
                {"value": {"type": "null"}},
            ),
        },
        "Assignment": {"oneOf": assignments},
        "SplitChild": shape("child_key:ID amount:N"),
        "LotSlice": shape("position_id:ID lot_id:Digest units:N"),
    }


@isolated
def decision_body_schema() -> dict:
    """Describe closed reviewed operations, without caller-selected guards."""
    event_assignments = [
        _assignment(
            "event_text",
            {"field": enum("payee/narration"), "value": nullable(ref("S"))},
        ),
        _assignment("event_tags", {"tags": ref("TL")}),
        _assignment("event_review", {"state": enum("reviewed/unreviewed/ignored")}),
        _assignment("event_state", {"state": {"const": "cancelled"}}),
        _assignment(
            "event_date", {"role": ref("DateRole"), "value": nullable(ref("D"))}
        ),
    ]
    leg_assignments = [
        _assignment("leg_category", {"category_id": nullable(ref("ID"))}),
        _assignment("leg_date", {"role": ref("DateRole"), "date": ref("LegDate")}),
    ]
    return {
        "$schema": DRAFT,
        "$defs": _decision_definitions([*event_assignments, *leg_assignments]),
        "oneOf": [
            _assign(event_assignments, leg_assignments),
            _body(
                "split",
                {
                    "parent": ref("LegRef"),
                    "children": array(ref("SplitChild"), minimum=2),
                },
            ),
            _body("order", fields("before:Digest after:Digest")),
            _body(
                "lot_selection",
                {
                    "target": ref("Digest"),
                    "slices": array(ref("LotSlice"), minimum=1),
                },
            ),
            _body(
                "identity",
                {
                    "mode": enum("key_family/occurrence"),
                    "canonical": ref("Digest"),
                    "members": _digests(minimum=1, unique=False),
                },
            ),
            _body(
                "statement_revision",
                {
                    "replaced": _digests(minimum=1, unique=False),
                    "replacement": _digests(minimum=1, unique=False),
                    **fields(
                        "account:ID fact_kind:movement/balance basis:ID start:D end:D"
                    ),
                },
            ),
            {
                **_body(
                    "transfer",
                    {
                        "outgoing": _digests(unique=True),
                        "incoming": _digests(unique=True),
                        "commodity": ref("ID"),
                    },
                ),
                "anyOf": [
                    {"properties": {"outgoing": {"minItems": 1}}},
                    {"properties": {"incoming": {"minItems": 1}}},
                ],
            },
            _body(
                "link",
                {
                    "link_kind": {"const": "document"},
                    "target": ref("TargetRef"),
                    "documents": _digests(minimum=1, unique=True),
                },
            ),
            _body(
                "link",
                {
                    "link_kind": {"const": "lifecycle"},
                    "attempt": ref("EventRef"),
                    "fee": ref("EventRef"),
                },
            ),
            _body(
                "link",
                {
                    "link_kind": {"const": "action_settlement"},
                    "action": ref("EventRef"),
                    "cash": ref("LegRef"),
                },
            ),
        ],
    }
